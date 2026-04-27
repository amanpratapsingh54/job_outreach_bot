"""
scraper.py - Contact discovery for the outreach bot.

Pulls contacts from (any subset of):
    * Apollo.io   - via official REST API (recommended)
    * Hunter.io   - domain email discovery (optional)
    * LinkedIn    - via Playwright browser automation (LAST RESORT)
    * JobRight.ai - via Playwright (login-gated, no public API)

Outputs one CSV per run to ./output/contacts_<YYYY-MM-DD>.csv with columns:
    full_name, first_name, last_name, job_title, company_name,
    company_domain, email, linkedin_url, location, source, scraped_at

NOTE on LinkedIn: scraping LinkedIn violates their Terms of Service and risks
account suspension. The Playwright path is included because the spec asks for
it, but it is OFF unless `linkedin_email` and `linkedin_password` are set in
config.yaml. Use a dedicated burner account at your own risk and respect rate
limits — the random delay between requests is enforced.
"""

from __future__ import annotations

import logging
import random
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import quote_plus, urlparse

import pandas as pd
import requests

log = logging.getLogger("outreach.scraper")


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class Contact:
    full_name: str = ""
    first_name: str = ""
    last_name: str = ""
    job_title: str = ""
    company_name: str = ""
    company_domain: str = ""
    email: str = ""
    linkedin_url: str = ""
    location: str = ""
    source: str = ""
    scraped_at: str = field(default_factory=lambda: datetime.utcnow().isoformat(timespec="seconds"))

    @staticmethod
    def split_name(full_name: str) -> tuple[str, str]:
        parts = [p for p in re.split(r"\s+", full_name.strip()) if p]
        if not parts:
            return "", ""
        if len(parts) == 1:
            return parts[0], ""
        return parts[0], parts[-1]

    def fill_name_parts(self) -> None:
        if not self.first_name or not self.last_name:
            f, l = self.split_name(self.full_name)
            self.first_name = self.first_name or f
            self.last_name = self.last_name or l


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _sleep_jitter(rng: tuple[float, float]) -> None:
    lo, hi = rng if rng else (1.0, 3.0)
    time.sleep(random.uniform(float(lo), float(hi)))


def _domain_from_url(url: str) -> str:
    if not url:
        return ""
    if "://" not in url:
        url = "https://" + url
    try:
        host = urlparse(url).hostname or ""
    except ValueError:
        return ""
    return host.lower().lstrip("www.")


def _slug(s: str) -> str:
    return re.sub(r"[^a-z]", "", s.lower())


def infer_email(first: str, last: str, domain: str, patterns: list[str]) -> str:
    """Guess an email address from name + domain using configured patterns.

    Returns the FIRST guess. Note: this is a guess, not a verified address.
    Hunter.io is the right tool to verify.
    """
    if not domain or not patterns:
        return ""
    f = _slug(first)
    l = _slug(last)
    if not f:
        return ""
    for tmpl in patterns:
        try:
            email = tmpl.format(
                first=f, last=l, f=f[:1] if f else "",
                l=l[:1] if l else "", domain=domain,
            )
        except (KeyError, IndexError):
            continue
        if "@" in email and "{" not in email:
            return email
    return ""


# ---------------------------------------------------------------------------
# Apollo.io
# ---------------------------------------------------------------------------

class ApolloClient:
    """Thin wrapper around Apollo's people-search endpoint.

    Docs: https://apolloio.github.io/apollo-api-docs/
    """

    BASE = "https://api.apollo.io/v1"

    def __init__(self, api_key: str, delay_range: tuple[float, float]):
        self.api_key = api_key
        self.delay_range = delay_range
        self.session = requests.Session()
        self.session.headers.update({
            "Cache-Control": "no-cache",
            "Content-Type": "application/json",
            "X-Api-Key": api_key,
        })

    def search_people(self, filters: dict[str, Any], max_results: int) -> list[Contact]:
        results: list[Contact] = []
        page = 1
        per_page = int(filters.get("per_page", 25))
        while len(results) < max_results:
            payload = {
                "page": page,
                "per_page": per_page,
                "person_titles": filters.get("person_titles", []),
                "person_locations": filters.get("person_locations", []),
            }
            try:
                resp = self.session.post(f"{self.BASE}/mixed_people/search",
                                         json=payload, timeout=30)
            except requests.RequestException as e:
                log.warning("Apollo request failed: %s", e)
                break

            if resp.status_code == 401:
                log.error("Apollo: invalid API key.")
                break
            if resp.status_code == 429:
                log.warning("Apollo: rate-limited, backing off 60s.")
                time.sleep(60)
                continue
            if not resp.ok:
                log.warning("Apollo HTTP %s: %s", resp.status_code, resp.text[:200])
                break

            data = resp.json() or {}
            people = data.get("people") or data.get("contacts") or []
            if not people:
                break

            for p in people:
                c = self._person_to_contact(p)
                if c:
                    results.append(c)
                if len(results) >= max_results:
                    break

            if len(people) < per_page:
                break
            page += 1
            _sleep_jitter(self.delay_range)
        return results

    @staticmethod
    def _person_to_contact(p: dict[str, Any]) -> Contact | None:
        name = p.get("name") or f"{p.get('first_name','')} {p.get('last_name','')}".strip()
        if not name:
            return None
        org = p.get("organization") or {}
        c = Contact(
            full_name=name,
            first_name=p.get("first_name") or "",
            last_name=p.get("last_name") or "",
            job_title=p.get("title") or "",
            company_name=org.get("name") or p.get("organization_name") or "",
            company_domain=org.get("primary_domain") or _domain_from_url(org.get("website_url", "")),
            email=p.get("email") or "",
            linkedin_url=p.get("linkedin_url") or "",
            location=", ".join(filter(None, [p.get("city"), p.get("state"), p.get("country")])),
            source="apollo",
        )
        c.fill_name_parts()
        return c


# ---------------------------------------------------------------------------
# Hunter.io
# ---------------------------------------------------------------------------

class HunterClient:
    """Hunter.io domain-search: returns emails associated with a company domain."""

    BASE = "https://api.hunter.io/v2"

    def __init__(self, api_key: str):
        self.api_key = api_key

    def domain_search(self, domain: str, limit: int = 10) -> list[Contact]:
        if not domain:
            return []
        try:
            resp = requests.get(
                f"{self.BASE}/domain-search",
                params={"domain": domain, "api_key": self.api_key, "limit": limit},
                timeout=30,
            )
        except requests.RequestException as e:
            log.warning("Hunter request failed: %s", e)
            return []
        if not resp.ok:
            log.warning("Hunter HTTP %s: %s", resp.status_code, resp.text[:200])
            return []

        data = (resp.json() or {}).get("data", {})
        company = data.get("organization") or ""
        out: list[Contact] = []
        for e in data.get("emails", []):
            c = Contact(
                full_name=f"{e.get('first_name','')} {e.get('last_name','')}".strip(),
                first_name=e.get("first_name") or "",
                last_name=e.get("last_name") or "",
                job_title=e.get("position") or "",
                company_name=company,
                company_domain=domain,
                email=e.get("value") or "",
                linkedin_url=e.get("linkedin") or "",
                source="hunter",
            )
            c.fill_name_parts()
            out.append(c)
        return out

    def email_finder(self, first: str, last: str, domain: str) -> str:
        try:
            resp = requests.get(
                f"{self.BASE}/email-finder",
                params={"domain": domain, "first_name": first,
                        "last_name": last, "api_key": self.api_key},
                timeout=30,
            )
        except requests.RequestException:
            return ""
        if not resp.ok:
            return ""
        return ((resp.json() or {}).get("data") or {}).get("email") or ""


# ---------------------------------------------------------------------------
# LinkedIn (Playwright)
# ---------------------------------------------------------------------------

class LinkedInScraper:
    """Optional Playwright-based LinkedIn people-search scraper.

    Heads up: this WILL violate LinkedIn ToS if used at any meaningful scale.
    Run only on a burner account, with low volume. Stops on CAPTCHA.
    """

    def __init__(self, email: str, password: str, delay_range: tuple[float, float]):
        self.email = email
        self.password = password
        self.delay_range = delay_range

    def search(self, keywords: Iterable[str], max_results: int) -> list[Contact]:
        try:
            from playwright.sync_api import sync_playwright  # type: ignore
        except ImportError:
            log.error("Playwright not installed. Run: pip install playwright && "
                      "python -m playwright install chromium")
            return []

        contacts: list[Contact] = []
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            context = browser.new_context(
                user_agent=("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/124.0.0.0 Safari/537.36"),
                viewport={"width": 1280, "height": 800},
            )
            page = context.new_page()

            try:
                if not self._login(page):
                    log.error("LinkedIn login failed; aborting.")
                    return []

                for keyword in keywords:
                    if len(contacts) >= max_results:
                        break
                    log.info("LinkedIn search: %r", keyword)
                    contacts.extend(self._search_keyword(page, keyword,
                                                         max_results - len(contacts)))
                    _sleep_jitter(self.delay_range)
            finally:
                context.close()
                browser.close()
        return contacts

    def _login(self, page: Any) -> bool:
        page.goto("https://www.linkedin.com/login", wait_until="domcontentloaded")
        try:
            page.fill("input#username", self.email)
            page.fill("input#password", self.password)
            page.click("button[type=submit]")
            page.wait_for_load_state("networkidle", timeout=20000)
        except Exception as e:  # noqa: BLE001
            log.warning("LinkedIn login error: %s", e)
            return False

        url = page.url.lower()
        if "checkpoint" in url or "captcha" in url:
            log.error("LinkedIn CAPTCHA / 2FA challenge detected. "
                      "Solve manually or pause this run.")
            return False
        return "feed" in url or "linkedin.com" in url

    def _search_keyword(self, page: Any, keyword: str, limit: int) -> list[Contact]:
        out: list[Contact] = []
        url = (f"https://www.linkedin.com/search/results/people/"
               f"?keywords={quote_plus(keyword)}&origin=SWITCH_SEARCH_VERTICAL")
        page.goto(url, wait_until="domcontentloaded")

        # Pagination loop. Cap pages defensively.
        for _page_num in range(1, 6):
            if len(out) >= limit:
                break
            try:
                page.wait_for_selector("li.reusable-search__result-container", timeout=15000)
            except Exception:  # noqa: BLE001
                if "captcha" in page.url.lower():
                    log.error("CAPTCHA on results page; aborting LinkedIn search.")
                    break
                log.info("No results selector found; ending pagination.")
                break

            cards = page.query_selector_all("li.reusable-search__result-container")
            for card in cards:
                if len(out) >= limit:
                    break
                contact = self._parse_card(card)
                if contact:
                    out.append(contact)

            # Try to advance to the next page.
            next_btn = page.query_selector("button[aria-label='Next']")
            if not next_btn or next_btn.is_disabled():
                break
            next_btn.click()
            _sleep_jitter(self.delay_range)
        return out

    @staticmethod
    def _parse_card(card: Any) -> Contact | None:
        try:
            name_el = card.query_selector("span.entity-result__title-text a span[aria-hidden='true']")
            link_el = card.query_selector("span.entity-result__title-text a")
            title_el = card.query_selector("div.entity-result__primary-subtitle")
            sub_el = card.query_selector("div.entity-result__secondary-subtitle")

            full_name = (name_el.inner_text() if name_el else "").strip()
            linkedin_url = (link_el.get_attribute("href") if link_el else "") or ""
            title_company = (title_el.inner_text() if title_el else "").strip()
            location = (sub_el.inner_text() if sub_el else "").strip()
            if not full_name:
                return None

            # Title at <Company> ...
            job_title, company = title_company, ""
            m = re.search(r"\s+at\s+(.+)$", title_company, flags=re.I)
            if m:
                job_title = title_company[:m.start()].strip()
                company = m.group(1).strip()

            c = Contact(
                full_name=full_name,
                job_title=job_title,
                company_name=company,
                linkedin_url=linkedin_url.split("?")[0],
                location=location,
                source="linkedin",
            )
            c.fill_name_parts()
            return c
        except Exception as e:  # noqa: BLE001
            log.debug("Card parse failed: %s", e)
            return None


# ---------------------------------------------------------------------------
# JobRight.ai (Playwright)
# ---------------------------------------------------------------------------

class JobRightScraper:
    """Scrape JobRight.ai's job-listing pages for hiring-manager / recruiter info.

    JobRight has no public API. The site is fully JS-rendered and login-gated,
    so we drive a real browser. Selectors are not documented anywhere — they
    are best-effort and labeled SELECTOR (TUNE-ME) below. After your first
    login, run with PWDEBUG=1 and update the selectors that don't match.

    What we extract per job listing (when the listing exposes them):
        * Company name
        * Hiring-manager / recruiter name + LinkedIn URL
        * Job title (for context, used as the contact's role at that company)
    Email is filled in later by Hunter / pattern inference (JobRight typically
    does not show emails directly).
    """

    LOGIN_URL = "https://jobright.ai/login"
    JOBS_URL = "https://jobright.ai/jobs"

    # Selectors that the user will probably need to update after first login.
    # Keep them in one place so tuning is a one-file edit.
    SELECTORS = {
        "email_input":    "input[type='email'], input[name='email']",
        "password_input": "input[type='password'], input[name='password']",
        "submit_btn":     "button[type='submit']",
        "job_card":       "div[class*='job-card'], li[class*='job-card'], article",
        "company_name":   "[class*='company']",
        "job_title":      "[class*='title'], h2, h3",
        "hm_section":     "[class*='hiring-manager'], [class*='recruiter'], [class*='contacts']",
        "hm_card":        "[class*='person'], [class*='contact-card']",
        "hm_name":        "[class*='name']",
        "hm_role":        "[class*='role'], [class*='title']",
        "hm_linkedin":    "a[href*='linkedin.com/in/']",
    }

    def __init__(self, email: str, password: str, delay_range: tuple[float, float],
                 keywords: list[str], max_jobs: int = 50,
                 headless: bool = True):
        self.email = email
        self.password = password
        self.delay_range = delay_range
        self.keywords = keywords or [""]
        self.max_jobs = max_jobs
        self.headless = headless

    # -- public ------------------------------------------------------------
    def search(self, max_results: int) -> list[Contact]:
        try:
            from playwright.sync_api import sync_playwright  # type: ignore
        except ImportError:
            log.error("Playwright not installed. Run: pip install playwright && "
                      "python -m playwright install chromium")
            return []

        contacts: list[Contact] = []
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=self.headless)
            context = browser.new_context(
                user_agent=("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/124.0.0.0 Safari/537.36"),
                viewport={"width": 1280, "height": 900},
            )
            page = context.new_page()

            try:
                if not self._login(page):
                    log.error("JobRight login failed; aborting.")
                    return []

                for kw in self.keywords:
                    if len(contacts) >= max_results:
                        break
                    log.info("JobRight search: %r", kw or "(default feed)")
                    contacts.extend(self._search_keyword(
                        page, kw, max_results - len(contacts)
                    ))
                    _sleep_jitter(self.delay_range)
            finally:
                context.close()
                browser.close()
        return contacts

    # -- internals ---------------------------------------------------------
    def _login(self, page: Any) -> bool:
        s = self.SELECTORS
        try:
            page.goto(self.LOGIN_URL, wait_until="domcontentloaded", timeout=30000)
        except Exception as e:  # noqa: BLE001
            log.warning("JobRight: failed to load login page: %s", e)
            return False

        try:
            page.fill(s["email_input"], self.email, timeout=15000)
            page.fill(s["password_input"], self.password, timeout=15000)
            page.click(s["submit_btn"], timeout=15000)
            page.wait_for_load_state("networkidle", timeout=20000)
        except Exception as e:  # noqa: BLE001
            log.warning("JobRight login error: %s "
                        "(selectors may need tuning — check SELECTORS dict)", e)
            return False

        url = page.url.lower()
        if "captcha" in url or "challenge" in url:
            log.error("JobRight CAPTCHA / challenge detected; aborting.")
            return False
        # Heuristic: if we left /login, assume success.
        return "/login" not in url

    def _search_keyword(self, page: Any, keyword: str, limit: int) -> list[Contact]:
        s = self.SELECTORS
        out: list[Contact] = []

        url = self.JOBS_URL
        if keyword:
            url = f"{self.JOBS_URL}?q={quote_plus(keyword)}"
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_selector(s["job_card"], timeout=15000)
        except Exception as e:  # noqa: BLE001
            log.warning("JobRight: no job cards visible (%s). "
                        "Tune SELECTORS['job_card'] for current DOM.", e)
            return out

        # Scroll-to-load (JobRight uses infinite-scroll style listings).
        seen_jobs = 0
        for _scroll in range(10):
            cards = page.query_selector_all(s["job_card"])
            if len(cards) <= seen_jobs:
                break
            for card in cards[seen_jobs:]:
                if len(out) >= limit:
                    break
                out.extend(self._extract_card(page, card))
            seen_jobs = len(cards)

            if len(out) >= limit or seen_jobs >= self.max_jobs:
                break
            page.mouse.wheel(0, 2000)
            _sleep_jitter(self.delay_range)
        return out

    def _extract_card(self, page: Any, card: Any) -> list[Contact]:
        s = self.SELECTORS
        try:
            company_el = card.query_selector(s["company_name"])
            title_el = card.query_selector(s["job_title"])
            company = (company_el.inner_text().strip() if company_el else "")
            job_title = (title_el.inner_text().strip() if title_el else "")
        except Exception:  # noqa: BLE001
            return []

        if not company:
            return []

        # Look for hiring-manager / recruiter section directly inside the card.
        hm_cards = card.query_selector_all(s["hm_card"]) or []
        contacts: list[Contact] = []
        for hm in hm_cards:
            try:
                name_el = hm.query_selector(s["hm_name"])
                role_el = hm.query_selector(s["hm_role"])
                li_el = hm.query_selector(s["hm_linkedin"])
                full_name = (name_el.inner_text().strip() if name_el else "")
                role = (role_el.inner_text().strip() if role_el else job_title)
                li_url = (li_el.get_attribute("href") if li_el else "") or ""
            except Exception:  # noqa: BLE001
                continue
            if not full_name:
                continue

            c = Contact(
                full_name=full_name,
                job_title=role,
                company_name=company,
                linkedin_url=li_url.split("?")[0],
                source="jobright",
            )
            c.fill_name_parts()
            contacts.append(c)

        # If the card itself doesn't show contacts, still record the company
        # so downstream Hunter/pattern-inference can try the domain.
        if not contacts:
            c = Contact(
                full_name="",
                job_title=job_title,
                company_name=company,
                source="jobright",
            )
            contacts.append(c)
        return contacts


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

class ContactScraper:
    def __init__(self, cfg: dict[str, Any], project_root: Path):
        self.cfg = cfg
        self.project_root = project_root
        self.output_dir = project_root / cfg.get("output_dir", "output")
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.delay_range = tuple(cfg.get("delay_between_scrape_requests_seconds",
                                         [5, 15]))  # type: ignore[assignment]
        self.max_total = int(cfg.get("max_contacts_per_run", 100))
        self.email_patterns = cfg.get("email_patterns", []) or []

    # -- main entry --------------------------------------------------------
    def run(self) -> Path:
        contacts: list[Contact] = []

        # 1) Apollo
        apollo_key = (self.cfg.get("apollo_api_key") or "").strip()
        if apollo_key:
            log.info("Source: Apollo.io")
            try:
                client = ApolloClient(apollo_key, self.delay_range)
                budget = self.max_total - len(contacts)
                contacts.extend(
                    client.search_people(self.cfg.get("apollo_filters", {}) or {}, budget)
                )
            except Exception:
                log.exception("Apollo failed.")
        else:
            log.info("Apollo skipped (no api key).")

        # 2) LinkedIn
        li_email = (self.cfg.get("linkedin_email") or "").strip()
        li_pwd = (self.cfg.get("linkedin_password") or "").strip()
        if li_email and li_pwd and len(contacts) < self.max_total:
            log.info("Source: LinkedIn (Playwright)")
            try:
                li = LinkedInScraper(li_email, li_pwd, self.delay_range)
                budget = self.max_total - len(contacts)
                contacts.extend(
                    li.search(self.cfg.get("linkedin_search_keywords", []), budget)
                )
            except Exception:
                log.exception("LinkedIn scrape failed.")
        else:
            log.info("LinkedIn skipped (no credentials or budget filled).")

        # 3) JobRight.ai
        jr_email = (self.cfg.get("jobright_email") or "").strip()
        jr_pwd = (self.cfg.get("jobright_password") or "").strip()
        if jr_email and jr_pwd and len(contacts) < self.max_total:
            log.info("Source: JobRight.ai (Playwright)")
            try:
                jr = JobRightScraper(
                    email=jr_email,
                    password=jr_pwd,
                    delay_range=self.delay_range,
                    keywords=self.cfg.get("jobright_search_keywords",
                                          self.cfg.get("linkedin_search_keywords", [])),
                    max_jobs=int(self.cfg.get("jobright_max_jobs", 50)),
                    headless=bool(self.cfg.get("jobright_headless", True)),
                )
                budget = self.max_total - len(contacts)
                contacts.extend(jr.search(budget))
            except Exception:
                log.exception("JobRight scrape failed.")
        else:
            log.info("JobRight skipped (no credentials or budget filled).")

        # 4) Email enrichment via Hunter / pattern inference
        hunter_key = (self.cfg.get("hunter_api_key") or "").strip()
        hunter = HunterClient(hunter_key) if hunter_key else None
        for c in contacts:
            if c.email:
                continue
            if hunter and c.first_name and c.last_name and c.company_domain:
                guessed = hunter.email_finder(c.first_name, c.last_name, c.company_domain)
                if guessed:
                    c.email = guessed
                    continue
            if c.company_domain and c.first_name:
                c.email = infer_email(c.first_name, c.last_name,
                                      c.company_domain, self.email_patterns)

        # 5) Dedupe (prefer rows with an email).
        contacts = self._dedupe(contacts)
        log.info("Collected %d unique contacts.", len(contacts))

        # 6) Save CSV
        return self._save_csv(contacts)

    # -- helpers -----------------------------------------------------------
    @staticmethod
    def _dedupe(contacts: list[Contact]) -> list[Contact]:
        by_key: dict[str, Contact] = {}
        for c in contacts:
            key = (c.email or
                   c.linkedin_url or
                   f"{c.full_name.lower()}|{c.company_name.lower()}")
            existing = by_key.get(key)
            if not existing:
                by_key[key] = c
            elif not existing.email and c.email:
                by_key[key] = c
        return list(by_key.values())

    def _save_csv(self, contacts: list[Contact]) -> Path:
        today = datetime.now().strftime("%Y-%m-%d")
        path = self.output_dir / f"contacts_{today}.csv"

        rows = [asdict(c) for c in contacts]
        df = pd.DataFrame(rows, columns=[
            "full_name", "first_name", "last_name", "job_title",
            "company_name", "company_domain", "email", "linkedin_url",
            "location", "source", "scraped_at",
        ])

        # If a CSV for today already exists, merge to avoid losing earlier rows.
        if path.exists():
            try:
                existing = pd.read_csv(path)
                df = pd.concat([existing, df], ignore_index=True)
                df = df.drop_duplicates(subset=["email", "linkedin_url"], keep="first")
            except Exception:
                log.exception("Failed to merge with existing CSV; overwriting.")

        df.to_csv(path, index=False)
        log.info("Wrote %d rows to %s", len(df), path)
        return path
