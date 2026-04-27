"""
Job Outreach Bot - Entry point and daily scheduler.

Phases:
    1. Scrape contact info (LinkedIn / Apollo / Hunter) -> output/contacts_<date>.csv
    2. Send personalized outreach emails    -> output/sent_log.csv
    3. Daily automation loop via `schedule`

Usage:
    python main.py                  # start the daily scheduler
    python main.py --once           # run a single scrape+send cycle and exit
    python main.py --send-only      # skip scraping, just send from latest CSV
    python main.py --scrape-only    # just scrape, do not send
    python main.py --dry-run        # force DRY_RUN regardless of config
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import schedule  # type: ignore
import yaml

from emailer import EmailSender
from scraper import ContactScraper

PROJECT_ROOT = Path(__file__).resolve().parent
CONFIG_PATH = PROJECT_ROOT / "config.yaml"


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------

def load_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    """Load YAML config and apply environment-variable overrides."""
    if not path.exists():
        raise FileNotFoundError(
            f"Config file not found at {path}. Copy config.yaml.example "
            "and fill in your settings."
        )
    with path.open("r", encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh) or {}

    # Apply env overrides for secrets.
    overrides = cfg.get("env_overrides", {}) or {}
    for cfg_key, env_var in overrides.items():
        env_val = os.environ.get(env_var)
        if env_val:
            cfg[cfg_key] = env_val

    # Ensure paths exist.
    (PROJECT_ROOT / cfg.get("output_dir", "output")).mkdir(parents=True, exist_ok=True)
    (PROJECT_ROOT / cfg.get("logs_dir", "logs")).mkdir(parents=True, exist_ok=True)
    return cfg


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

def setup_logging(cfg: dict[str, Any]) -> logging.Logger:
    """Configure a daily rotating log file plus stdout."""
    logs_dir = PROJECT_ROOT / cfg.get("logs_dir", "logs")
    logs_dir.mkdir(parents=True, exist_ok=True)

    today = datetime.now().strftime("%Y-%m-%d")
    log_path = logs_dir / f"run_{today}.log"

    fmt = logging.Formatter(
        "%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        "%Y-%m-%d %H:%M:%S",
    )

    root = logging.getLogger()
    # Wipe existing handlers so re-runs don't duplicate.
    for h in list(root.handlers):
        root.removeHandler(h)
    root.setLevel(logging.INFO)

    file_handler = RotatingFileHandler(
        log_path, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)
    root.addHandler(file_handler)

    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(fmt)
    root.addHandler(stream)

    return logging.getLogger("outreach")


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------

def run_pipeline(
    cfg: dict[str, Any],
    *,
    do_scrape: bool = True,
    do_send: bool = True,
    force_dry_run: bool = False,
) -> None:
    """Execute one full scrape + send cycle."""
    log = logging.getLogger("outreach.pipeline")
    log.info("=" * 70)
    log.info("Starting outreach run at %s", datetime.now().isoformat(timespec="seconds"))
    log.info("=" * 70)

    if force_dry_run:
        cfg["dry_run"] = True

    csv_path: Path | None = None

    if do_scrape:
        try:
            log.info("[Phase 1] Scraping contacts...")
            scraper = ContactScraper(cfg, project_root=PROJECT_ROOT)
            csv_path = scraper.run()
            log.info("[Phase 1] Done. Output: %s", csv_path)
        except Exception:  # noqa: BLE001 - top-level safety net
            log.exception("[Phase 1] Scraping failed; continuing to email phase if possible.")

    if do_send:
        try:
            log.info("[Phase 2] Sending emails...")
            sender = EmailSender(cfg, project_root=PROJECT_ROOT)
            sender.run(contacts_csv=csv_path)  # None -> picks latest in output/
            log.info("[Phase 2] Done.")
        except Exception:
            log.exception("[Phase 2] Email sending failed.")

    log.info("Run finished at %s", datetime.now().isoformat(timespec="seconds"))


# ---------------------------------------------------------------------------
# Scheduler
# ---------------------------------------------------------------------------

def start_scheduler(cfg: dict[str, Any]) -> None:
    """Block forever, running the pipeline once per day at the configured time."""
    log = logging.getLogger("outreach.scheduler")
    run_time = cfg.get("daily_run_time", "07:00")

    def _job() -> None:
        # Re-load config each run so edits take effect without restart.
        try:
            fresh_cfg = load_config()
        except Exception:
            log.exception("Failed to reload config; using last-known config.")
            fresh_cfg = cfg
        setup_logging(fresh_cfg)  # rotate log file by date
        run_pipeline(fresh_cfg)

    schedule.every().day.at(run_time).do(_job)
    log.info("Scheduler started. Next run at %s daily. Ctrl-C to stop.", run_time)

    try:
        while True:
            schedule.run_pending()
            time.sleep(30)
    except KeyboardInterrupt:
        log.info("Scheduler stopped by user.")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Job outreach bot")
    p.add_argument("--once", action="store_true",
                   help="Run a single scrape+send cycle, then exit.")
    p.add_argument("--scrape-only", action="store_true",
                   help="Run only the scraping phase.")
    p.add_argument("--send-only", action="store_true",
                   help="Run only the email-sending phase (uses latest CSV).")
    p.add_argument("--dry-run", action="store_true",
                   help="Force dry-run mode (no real emails sent).")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    cfg = load_config()
    log = setup_logging(cfg)

    log.info("Loaded config from %s (dry_run=%s)", CONFIG_PATH, cfg.get("dry_run"))

    if args.once or args.scrape_only or args.send_only:
        run_pipeline(
            cfg,
            do_scrape=not args.send_only,
            do_send=not args.scrape_only,
            force_dry_run=args.dry_run,
        )
        return 0

    if args.dry_run:
        cfg["dry_run"] = True
    start_scheduler(cfg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
