"""
emailer.py - Personalize and send outreach emails over SMTP.

Responsibilities:
    * Pick the latest contacts CSV in ./output/
    * Skip rows already in ./output/sent_log.csv (dedupe by email address)
    * Render a plain-text template with {first_name}, {job_title}, {company_name}
    * Send via SMTP (STARTTLS by default; works with Gmail App Passwords)
    * Random delay between sends, daily cap, DRY_RUN mode
    * Log every attempt (success / failure / skipped) to sent_log.csv
"""

from __future__ import annotations

import csv
import logging
import random
import re
import smtplib
import ssl
import time
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pandas as pd

log = logging.getLogger("outreach.emailer")

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

SENT_LOG_COLUMNS = [
    "timestamp", "email", "first_name", "company_name",
    "job_title", "subject", "status", "error",
]


class EmailSender:
    def __init__(self, cfg: dict[str, Any], project_root: Path):
        self.cfg = cfg
        self.project_root = project_root
        self.output_dir = project_root / cfg.get("output_dir", "output")
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.sent_log_path = self.output_dir / cfg.get("sent_log_filename", "sent_log.csv")
        self.template_path = project_root / cfg.get("template_path", "templates/outreach.txt")

        self.delay_range = tuple(cfg.get("delay_between_emails_seconds", [30, 90]))  # type: ignore[assignment]
        self.daily_cap = int(cfg.get("max_emails_per_day", 50))
        self.dry_run = bool(cfg.get("dry_run", True))

        self.smtp_host = cfg.get("smtp_host", "smtp.gmail.com")
        self.smtp_port = int(cfg.get("smtp_port", 587))
        self.smtp_use_tls = bool(cfg.get("smtp_use_tls", True))
        self.sender_email = cfg.get("sender_email", "")
        self.sender_password = cfg.get("sender_password", "")
        self.sender_name = cfg.get("sender_name") or self.sender_email
        self.subject_template = cfg.get(
            "subject_template",
            "Experienced Engineer Open to New Opportunities — {company_name}",
        )

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------
    def run(self, contacts_csv: Path | None = None) -> None:
        csv_path = contacts_csv or self._latest_contacts_csv()
        if not csv_path or not csv_path.exists():
            log.warning("No contacts CSV found in %s. Nothing to send.", self.output_dir)
            return

        log.info("Reading contacts from %s", csv_path)
        df = pd.read_csv(csv_path).fillna("")
        if df.empty:
            log.info("Contacts file is empty.")
            return

        already_sent = self._load_sent_emails()
        sent_today = self._count_sent_today()
        budget = max(0, self.daily_cap - sent_today)
        log.info("Daily cap=%d, already sent today=%d, remaining budget=%d",
                 self.daily_cap, sent_today, budget)
        if budget <= 0:
            log.info("Daily cap reached; nothing to do.")
            return

        template_body = self._load_template()

        # Connect once for the whole batch (skipped in dry-run).
        smtp = self._connect_smtp() if not self.dry_run else None
        try:
            sent_count = 0
            for _, row in df.iterrows():
                if sent_count >= budget:
                    log.info("Hit daily budget; stopping.")
                    break

                email_addr = (row.get("email") or "").strip().lower()
                first_name = (row.get("first_name") or "").strip() or "there"
                job_title = (row.get("job_title") or "").strip() or "your role"
                company = (row.get("company_name") or "").strip() or "your company"

                if not email_addr or not EMAIL_RE.match(email_addr):
                    self._log_attempt(email_addr, first_name, company, job_title,
                                      "", "skipped", "invalid_or_missing_email")
                    continue

                if email_addr in already_sent:
                    self._log_attempt(email_addr, first_name, company, job_title,
                                      "", "skipped", "duplicate")
                    continue

                subject = self._render(self.subject_template, first_name, job_title, company)
                body = self._render(template_body, first_name, job_title, company)

                if self.dry_run:
                    log.info("[DRY-RUN] -> %s | %s", email_addr, subject)
                    self._log_attempt(email_addr, first_name, company, job_title,
                                      subject, "dry_run", "")
                    already_sent.add(email_addr)
                else:
                    ok, err = self._send_one(smtp, email_addr, subject, body)
                    status = "sent" if ok else "failed"
                    self._log_attempt(email_addr, first_name, company, job_title,
                                      subject, status, err)
                    if ok:
                        already_sent.add(email_addr)

                sent_count += 1

                # Throttle if we still have more to send.
                if sent_count < budget:
                    delay = random.uniform(*self.delay_range)
                    log.debug("Sleeping %.1fs before next send.", delay)
                    time.sleep(delay)
        finally:
            if smtp is not None:
                try:
                    smtp.quit()
                except Exception:  # noqa: BLE001
                    pass

        log.info("Email run complete. Attempted %d this cycle.", sent_count)

    # ------------------------------------------------------------------
    # SMTP
    # ------------------------------------------------------------------
    def _connect_smtp(self) -> smtplib.SMTP:
        if not self.sender_email or not self.sender_password:
            raise RuntimeError("sender_email or sender_password not configured.")
        log.info("Connecting to SMTP %s:%d", self.smtp_host, self.smtp_port)
        if self.smtp_port == 465:
            smtp: smtplib.SMTP = smtplib.SMTP_SSL(
                self.smtp_host, self.smtp_port, timeout=30,
                context=ssl.create_default_context(),
            )
        else:
            smtp = smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=30)
            smtp.ehlo()
            if self.smtp_use_tls:
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
        smtp.login(self.sender_email, self.sender_password)
        return smtp

    def _send_one(self, smtp: smtplib.SMTP | None, to_addr: str,
                  subject: str, body: str) -> tuple[bool, str]:
        assert smtp is not None  # checked by caller
        msg = EmailMessage()
        msg["From"] = f"{self.sender_name} <{self.sender_email}>"
        msg["To"] = to_addr
        msg["Subject"] = subject
        msg.set_content(body)
        try:
            smtp.send_message(msg)
            return True, ""
        except smtplib.SMTPServerDisconnected:
            log.warning("SMTP disconnected; reconnecting and retrying once.")
            try:
                smtp2 = self._connect_smtp()
                smtp2.send_message(msg)
                smtp2.quit()
                return True, ""
            except Exception as e:  # noqa: BLE001
                return False, repr(e)
        except Exception as e:  # noqa: BLE001
            return False, repr(e)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _latest_contacts_csv(self) -> Path | None:
        candidates = sorted(self.output_dir.glob("contacts_*.csv"))
        return candidates[-1] if candidates else None

    def _load_sent_emails(self) -> set[str]:
        if not self.sent_log_path.exists() or self.sent_log_path.stat().st_size == 0:
            return set()
        try:
            df = pd.read_csv(self.sent_log_path)
        except pd.errors.EmptyDataError:
            return set()
        except Exception:
            log.exception("Failed reading %s; treating as empty.", self.sent_log_path)
            return set()
        if "email" not in df.columns or df.empty:
            return set()
        return {
            str(e).strip().lower()
            for e, status in zip(df["email"], df.get("status", []))
            if str(status).strip() in {"sent", "dry_run"}
        }

    def _count_sent_today(self) -> int:
        if not self.sent_log_path.exists() or self.sent_log_path.stat().st_size == 0:
            return 0
        try:
            df = pd.read_csv(self.sent_log_path)
        except pd.errors.EmptyDataError:
            return 0
        except Exception:
            return 0
        if df.empty or "timestamp" not in df.columns:
            return 0
        today = datetime.now().strftime("%Y-%m-%d")
        mask = df["timestamp"].astype(str).str.startswith(today) & \
               df["status"].astype(str).isin(["sent", "dry_run"])
        return int(mask.sum())

    def _load_template(self) -> str:
        if not self.template_path.exists():
            log.warning("Template %s missing; using built-in fallback.", self.template_path)
            return ("Hi {first_name},\n\n"
                    "I came across your profile and wanted to reach out about "
                    "opportunities at {company_name}.\n\nBest regards.\n")
        return self.template_path.read_text(encoding="utf-8")

    @staticmethod
    def _render(template: str, first_name: str, job_title: str, company: str) -> str:
        # Use a defensive .format that ignores unknown keys.
        class SafeDict(dict):  # type: ignore[type-arg]
            def __missing__(self, key: str) -> str:  # noqa: D401
                return "{" + key + "}"
        return template.format_map(SafeDict(
            first_name=first_name, job_title=job_title, company_name=company,
        ))

    def _log_attempt(self, email_addr: str, first_name: str, company: str,
                     job_title: str, subject: str, status: str, error: str) -> None:
        # Treat both "doesn't exist" and "exists-but-empty" as needing a header.
        needs_header = (not self.sent_log_path.exists()
                        or self.sent_log_path.stat().st_size == 0)
        with self.sent_log_path.open("a", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            if needs_header:
                writer.writerow(SENT_LOG_COLUMNS)
            writer.writerow([
                datetime.now().isoformat(timespec="seconds"),
                email_addr, first_name, company, job_title,
                subject, status, error,
            ])
