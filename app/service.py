"""The one long-lived owner of everything slow.

The rule this module exists to enforce: **nothing the UI asks for ever waits
on the network.** The previous design called Gmail while rendering pages, so
every click paid a round-trip to Google and the first window took sixteen
seconds to draw. Here, anything slow — scanning, retrying a receipt, checking
whether an account still works — runs on a single background worker, and the
UI only ever reads a snapshot of in-memory state plus a local database.

One worker, not several, because the slow jobs share resources that do not
like company: a headless browser, Gmail clients that are not thread-safe, and
a supplier website that rate-limits when it is hit in parallel. Jobs queue and
run in order; the UI shows which one is current.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import secrets
import shutil
import subprocess
import threading
import time
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import requests

from . import login_item, setup_guide, tfl, updates
from .accounts import AccountStore, adopt_legacy_scan_state
from .config import Config
from .db import DELETED, EXPORTED, FAILED, FILED, IGNORED, PENDING, Database
from .filer import FilingError, file_receipt, plan_for, removed_in_freeagent, unfile
from .export import ExportResult, export_receipts
from .freeagent import Credentials, FreeAgent, FreeAgentError, NotConnected, TokenStore, VAT_SCHEMES, vat_settings
from .gmail_client import SignInCancelled
from .matcher import match_receipts, needs_receipt, supplier_token, why_not_open
from .review import Context, explained_for_good, is_undated, review
IMAGE_TYPES = {'.jpg', '.jpeg', '.png', '.webp', '.heic', '.heif'}
from .photo_inbox import pending_files, process_inbox, reread
from .watchers import build_filename, load_watchers_safe

log = logging.getLogger(__name__)

# How often account health is re-checked in the background, and how often an
# automatic scan runs. Both are cheap enough to be generous.
HEALTH_INTERVAL = timedelta(minutes=30)
DEFAULT_AUTO_SCAN = timedelta(hours=6)
AUTO_RETRY_GAP = timedelta(hours=12)
AUTO_RETRY_LIMIT = 3
# Which review flags a correction to each field settles (app/photo_inbox.py
# writes them). Matched on wording, so keep the two in step.
FLAG_WORDS = {
    "total": ("Total", "totals"),
    "currency": ("currency",),
    "purchased_on": ("date", "Date", "18 months", "photo was taken"),
    "vendor": ("Supplier name",),
    "paid_by": ("personally?",),
}
# An undated receipt's date, borrowed from the payment you chose for it.
# Contains "Date", so typing the date in clears it (FLAG_WORDS).
DATE_FROM_PAYMENT = "Date taken from the payment you chose. Check it against the receipt."
# The same for a receipt whose total couldn't be read. Contains "Total", so
# typing the total in clears it; review shows it as "Check the total".
TOTAL_FROM_PAYMENT = "Total taken from the payment you chose. Check it against the receipt."
INBOX_WARN_BYTES = 500 * 1024 * 1024   # warn if this much is stuck in the inbox
FREEAGENT_SYNC_SECONDS = 3600      # re-read FreeAgent hourly while connected
FREEAGENT_RETRY_SECONDS = 120      # sooner while it couldn't be reached
OPEN_SYNC_SECONDS = 300            # opening the app again within this doesn't re-sync
# "Use that email": payments this recent are looked for in Gmail, each once a
# day for up to two weeks, and at most this many searches per run.
EMAIL_HINT_DAYS = 60
EMAIL_HINT_RECHECK_DAYS = 14
EMAIL_HINT_SEARCHES = 25
# The Emails view: emails per page of the list, and whole emails kept in
# memory so opening one again (or adding it) doesn't download it twice.
EMAIL_PAGE = 50
# The recurring receipts Receipt Bridge ships with: all Reset app keeps.
SHIPPED_RULES = {"trainline.yaml"}
EMAIL_RECEIPT_PAGES = 4          # "Likely receipts": Gmail pages read for one page of the list
EMAILS_CACHED = 12
# Waiting for a supplier's own receipt (Trainline's) in Convert to receipt:
# the preview falls back to the email after this many seconds, while the
# download carries on, so trying again picks it up. Add to Files waits longer.
SUPPLIER_RECEIPT_WAIT = 30
SUPPLIER_RECEIPT_ADD_WAIT = 180
# HMRC's monthly exchange rates (currency units per £1), for showing a
# receipt in another currency in pounds when FreeAgent has no figure for it.
HMRC_RATES_URL = "https://www.trade-tariff.service.gov.uk/uk/api/exchange_rates/files/monthly_csv_{month}.csv"
HMRC_RATES_RETRY = 3600            # seconds before a month that couldn't be fetched is asked for again
# Category suggestions asked of the on-device model per run.
CATEGORY_GUESSES = 20
FREEAGENT_HISTORY_DAYS = 730       # how far back the first read of an account goes (two years)
BACKUPS_KEPT = 7
UPDATE_CHECK_INTERVAL = timedelta(days=1)   # GitHub is asked at most this often unprompted
# The Gmail label a filed receipt's email gets, by how it was filed
EXPENSE_LABEL = "Receipt Bridge/Filed as Expense"
BANK_LABEL = "Receipt Bridge/Filed as bank transaction"


def _freeagent_failure(exc: Exception) -> tuple[str, str]:
    """A failed FreeAgent read, in words for the person (the detail is in the
    log), and its kind: "offline" and "unavailable" fix themselves."""
    text = str(exc)
    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return ("Check this Mac is online. It tries again by itself.", "offline")
    if re.search(r"failed \(5\d\d\)", text) or "rate limiting" in text:
        return ("FreeAgent is having problems at its end. It tries again by itself.", "unavailable")
    return (f"Couldn't read FreeAgent: {text}", "error")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Health:
    """The last known state of one Gmail account. Never computed on demand."""

    state: str = "unknown"  # ok | expired | signed_out | offline | error | unknown
    detail: str = ""
    checked_at: str | None = None


@dataclass
class Activity:
    """What the background worker is doing, in words a person can read."""

    busy: bool = False
    kind: str = ""  # scan | retry | connect | health | photos
    label: str = ""  # "Checking Trainline"
    current: int = 0
    total: int = 0
    started_at: str | None = None
    log: list[str] = field(default_factory=list)


@dataclass
class Outcome:
    """How the most recent job ended."""

    kind: str
    ok: bool
    message: str
    finished_at: str
    found: int = 0


class ReceiptService:
    def __init__(self, config: Config, notifier: Any = None):
        self.config = config
        config.ensure_dirs()
        if any(config.setup_folders):
            setup_guide.use_folders(*config.setup_folders)
        self.db = Database(config.db_path)
        self._apply_label_filed()
        self.accounts = AccountStore(config)
        adopt_legacy_scan_state(self.db, self.accounts)
        self._forget_dry_runs()
        if not self.db.get_state("tidied:split_explanations"):
            # payments split across explanations were stored without their
            # attachments: read the whole history again on the next sync
            self.db.delete_state("freeagent:last_sync")
            self.db.set_state("tidied:split_explanations", "1")
        if not self.db.get_state("tidied:history_two_years"):
            # older installs read only 120 days back: read two years once
            self.db.delete_state("freeagent:last_sync")
            self.db.set_state("tidied:history_two_years", "1")

        # Posts system notifications. The macOS shell supplies one (with a
        # `status` and `send`); the CLI and tests run without.
        self.notifier = notifier
        self.notify = notifier.send if notifier is not None else None

        self._lock = threading.RLock()
        self._jobs: queue.Queue[tuple[str, Callable[[], None]]] = queue.Queue()
        self._queued: set[str] = set()
        self._activity = Activity()
        self._outcome: Outcome | None = None
        self._health: dict[str, Health] = {}
        self._connecting = False
        self._email_cache: dict[tuple[str, str], Any] = {}   # the Emails view, most recent last
        # Suppliers' own receipts downloaded for Convert to receipt, by message
        # id: each a Future of (path, source). One download at a time, as each
        # drives a browser.
        self._fetched: dict[str, Future[tuple[Path, str]]] = {}
        self._fetching = threading.Lock()
        self._last_log: list[str] = []
        self._rates_tried: dict[str, float] = {}     # HMRC months asked for: when
        self._local_notes: tuple[str, str] | None = None   # (version, What's new from git), read once
        # Bumped on every change, so the UI can skip redrawing when nothing
        # happened since it last looked.
        self._version = 0
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        # OAuth `state` values handed out for FreeAgent sign-in: value → expiry.
        self._freeagent_states: dict[str, float] = {}
        self._inbox_bytes = 0          # measured by the scheduler, not on every UI poll
        self._file_results: dict[str, Any] | None = None   # the last File / File all, for its result list
        self._freeagent_error = ""
        # what kind of failure it is: "offline" and "unavailable" fix
        # themselves (retried every couple of minutes); "error" needs looking at
        self._freeagent_problem = ""
        self._freeagent_synced_at = 0.0    # monotonic: when a FreeAgent sync was last queued
        self._opened_at: float | None = None   # monotonic: the last sync_on_open that ran
        self._review_counts_cache: tuple[Any, dict[str, int]] | None = None
        self._checking_updates = False
        # Quits and reopens the app after an update; the macOS shell sets it.
        # Returns False when it can't (not running as the app).
        self.restart: Callable[[], bool] | None = None

    # ---- lifecycle ------------------------------------------------------

    def _forget_dry_runs(self) -> None:
        """Dry run is gone: drop its switch and the requests it kept, so
        those receipts and payments read as not filed yet."""
        if self.db.get_state("tidied:dry_run"):
            return
        self.db.delete_state("freeagent:dry_run")
        for key, value in self.db.list_state("explained:").items():
            if json.loads(value or "{}").get("state") == "dry_run":
                self.db.delete_state(key)
        for row in self.db.list_receipts():
            state = json.loads(row["freeagent_json"] or "{}")
            if state.get("state") == "dry_run":
                self.db.update_receipt(row["id"], {"freeagent_json": None})
            elif (state.get("update") or {}).get("state") == "dry_run":
                state.pop("update")
                self.db.update_receipt(row["id"], {"freeagent_json": json.dumps(state)})
        self.db.set_state("tidied:dry_run", "1")

    def start(self) -> None:
        self._backup_database()
        for target, name in ((self._work, "worker"), (self._schedule, "scheduler")):
            thread = threading.Thread(target=target, name=f"receipt-{name}", daemon=True)
            thread.start()
            self._threads.append(thread)
        self._adopt_setup_state()
        setup_guide.write_shortcut_settings(self.photo_inbox)
        self.check_accounts()
        self.reread_partly_read_emails()
        self.fill_totals_from_names()
        self.backfill_layouts()
        self.backfill_tidy()

    def _backup_database(self) -> None:
        """Keep a week of daily copies of the database.

        It is the record of what has been filed. The PDFs survive in the
        export folders regardless, but losing this would mean losing track
        of which receipts went to FreeAgent and when.
        """
        try:
            folder = self.config.data_dir / "backups"
            today = folder / f"receipts-{datetime.now():%Y-%m-%d}.sqlite3"
            if not today.exists():
                self.db.backup_to(today)
            for old in sorted(folder.glob("receipts-*.sqlite3"))[:-BACKUPS_KEPT]:
                old.unlink()
        except Exception:
            log.exception("database backup failed")

    def stop(self) -> None:
        self._stop.set()
        self._jobs.put(("stop", lambda: None))

    def _bump(self) -> None:
        with self._lock:
            self._version += 1

    # ---- the worker -----------------------------------------------------

    def _enqueue(self, key: str, job: Callable[[], None]) -> bool:
        """Queue a job unless an identical one is already waiting or running."""
        with self._lock:
            if key in self._queued:
                return False
            self._queued.add(key)
        self._jobs.put((key, job))
        self._bump()
        return True

    def _work(self) -> None:
        while not self._stop.is_set():
            key, job = self._jobs.get()
            if self._stop.is_set():
                return
            try:
                job()
            except Exception:
                # A job blowing up must never take the worker with it, or the
                # app silently stops scanning forever.
                log.exception("background job %s failed", key)
            finally:
                with self._lock:
                    self._queued.discard(key)
                    # Keep the finished job's log for the Settings screen;
                    # health checks are too routine to be worth showing.
                    if self._activity.log and self._activity.kind != "health":
                        self._last_log = list(self._activity.log)
                    self._activity = Activity()
                self._bump()

    def _schedule(self) -> None:
        """Periodic health checks, automatic scans, and the photo inbox."""
        last_health = time.monotonic()
        last_purge = 0.0
        while not self._stop.wait(60):
            self.check_photos()
            size = self.inbox_size()
            if size > INBOX_WARN_BYTES >= self._inbox_bytes:
                self.notify_about("problems", f"{size // (1024 * 1024)} MB is waiting in the receipt inbox. "
                                  "Something may be stuck: check Settings → Receipt inbox.")
            self._inbox_bytes = size
            wait = FREEAGENT_RETRY_SECONDS if self._freeagent_problem in ("offline", "unavailable") \
                else FREEAGENT_SYNC_SECONDS
            if time.monotonic() - self._freeagent_synced_at >= wait and self._freeagent_connected():
                self.sync_freeagent()
            with self._lock:
                offline = any(h.state == "offline" for h in self._health.values())
            # sooner while Google couldn't be reached, so "Offline" clears once it's back
            health_every = FREEAGENT_RETRY_SECONDS if offline else HEALTH_INTERVAL.total_seconds()
            if time.monotonic() - last_health >= health_every:
                self.check_accounts()
                last_health = time.monotonic()

            self.flush_notifications()
            if self._update_check_due():
                self.check_for_updates()
            self._auto_update()
            if time.monotonic() - last_purge >= 3600:
                self.purge_archived()
                last_purge = time.monotonic()

            due = self._auto_scan_due()
            if due:
                self.scan(reason="automatic")

    def _auto_scan_due(self) -> bool:
        if not self.db.get_state("pref:auto_scan", "1") == "1":
            return False
        last = self.db.get_state("last_scan_finished_at")
        if not last:
            return True
        try:
            when = datetime.fromisoformat(last)
        except ValueError:
            return True
        hours = float(self.config.raw.get("auto_scan_hours", 6) or 6)
        return datetime.now(timezone.utc) - when >= timedelta(hours=hours)

    def _set_activity(self, **changes: Any) -> None:
        with self._lock:
            for key, value in changes.items():
                setattr(self._activity, key, value)
        self._bump()

    def _note(self, line: str) -> None:
        with self._lock:
            self._activity.log.append(line)
            del self._activity.log[:-200]
        self._bump()

    def _finish(self, kind: str, ok: bool, message: str, found: int = 0) -> None:
        with self._lock:
            self._outcome = Outcome(kind, ok, message, _now(), found)
        self._bump()

    # ---- scanning -------------------------------------------------------

    def scan(self, reason: str = "manual") -> bool:
        return self._enqueue("scan", lambda: self._run_scan(reason))

    def check_now(self) -> list[str]:
        """"Check now": the photo inbox, FreeAgent and (when connected) email,
        each queued as usual. Returns what was queued."""
        queued = []
        if self.check_photos():
            queued.append("photos")
        if self._freeagent_connected() and self.sync_freeagent():
            queued.append("freeagent")
        if self.accounts.list() and self.scan():
            queued.append("email")
        return queued

    def sync_on_open(self) -> list[str]:
        """The app was opened (launched, or its window brought back): read
        FreeAgent and check email, as "Check now" does. Email only while
        "Check Gmail automatically" is on. Opening it again within a few
        minutes does nothing. Returns what was queued."""
        now = time.monotonic()
        with self._lock:
            if self._opened_at is not None and now - self._opened_at < OPEN_SYNC_SECONDS:
                return []
            self._opened_at = now
        queued = []
        if self._freeagent_connected() and self.sync_freeagent():
            queued.append("freeagent")
        if self.db.get_state("pref:auto_scan", "1") == "1" and self.accounts.list() \
                and self.scan(reason="opened"):
            queued.append("email")
        if queued:
            log.info("opened: syncing %s", " and ".join(queued))
        return queued

    def _run_scan(self, reason: str) -> None:
        from .pipeline import scan as run_pipeline

        self._set_activity(
            busy=True, kind="scan", label="Checking your inbox", started_at=_now(), log=[]
        )
        watchers, problems = load_watchers_safe(self.config.watchers_dir)
        for problem in problems:
            self._note(f"supplier problem: {problem}")

        usable = [
            (account, client)
            for account, client in self.accounts.clients()
            if self._health.get(account.email, Health()).state not in ("expired", "signed_out")
        ]
        if not usable:
            self._finish(
                "scan",
                False,
                "No working Gmail account. Reconnect one in Settings.",
            )
            return

        def on_event(event: dict[str, Any]) -> None:
            if event["type"] == "supplier":
                self._set_activity(
                    label=f"Checking {event['supplier']}",
                    current=0,
                    total=event["total"],
                )
            elif event["type"] == "item":
                self._set_activity(current=event["position"], total=event["total"])

        report = run_pipeline(
            self.config,
            self.db,
            watchers,
            progress=self._note,
            accounts=[(a.email, c) for a, c in usable],
            on_event=on_event,
        )
        self.db.set_state("last_scan_finished_at", _now())

        if report.staged:
            message = f"Found {report.staged} new receipt{'s' if report.staged != 1 else ''}"
        else:
            message = "No new receipts"
        if report.failed:
            message += f" · {report.failed} couldn't be read"

        self._finish("scan", report.failed == 0, message, found=report.staged)
        if report.staged:
            self.notify_about("new", f"{message}. Ready to review.")

        # A scan is also the best evidence of whether an account works.
        self.check_accounts()
        self.backfill_layouts()
        self.guess_categories()
        self.auto_link()
        self.find_emails()
        queued = self._queue_automatic_retries()
        if queued:
            log.info("queued %d automatic retr%s", queued, "y" if queued == 1 else "ies")

    # ---- phone photos -----------------------------------------------------

    # Where to look for receipts and where read originals go: per-user
    # settings (PLAN.md §12), stored in the app's data, never in code.

    @property
    def photo_inbox(self) -> Path:
        chosen = self.db.get_state("pref:photo_inbox")
        return Path(chosen) if chosen else self.config.photo_inbox

    @property
    def photo_archive(self) -> Path:
        chosen = self.db.get_state("pref:photo_archive")
        return Path(chosen) if chosen else self.config.photos_dir

    def set_folders(self, inbox: str | None = None, archive: str | None = None) -> None:
        """Validate and save folder choices. The inbox must exist; the archive
        is created if needed. Neither may sit inside the other, or the app
        would read its own archive as new receipts."""
        new_inbox = Path(os.path.expanduser(inbox)).resolve() if inbox else self.photo_inbox
        new_archive = Path(os.path.expanduser(archive)).resolve() if archive else self.photo_archive
        for path in (new_inbox, new_archive):
            if not path.is_absolute():
                raise ValueError("Choose a full folder path")
        if inbox and not new_inbox.is_dir():
            raise ValueError(f"No folder at {new_inbox}")
        if new_inbox == new_archive or new_inbox in new_archive.parents or new_archive in new_inbox.parents:
            raise ValueError("The inbox and the archive must be separate folders, neither inside the other")
        if archive:
            new_archive.mkdir(parents=True, exist_ok=True)
            self.db.set_state("pref:photo_archive", str(new_archive))
        if inbox:
            previous = self.photo_inbox
            self.db.set_state("pref:photo_inbox", str(new_inbox))
            setup_guide.write_shortcut_settings(new_inbox, previous)
        self._bump()
        self.check_photos()

    def reset_folder(self, which: str) -> None:
        if which not in ("inbox", "archive"):
            raise ValueError("which must be inbox or archive")
        previous = self.photo_inbox
        self.db.delete_state(f"pref:photo_{which}")
        if which == "inbox":
            setup_guide.write_shortcut_settings(self.photo_inbox, previous)
        self._bump()

    def create_inbox_folders(self) -> None:
        """Bank/ and Expense/ inside the inbox: the Shortcut's two answers."""
        for sub in setup_guide.SUBFOLDERS:
            (self.photo_inbox / sub).mkdir(parents=True, exist_ok=True)
        setup_guide.write_shortcut_settings(self.photo_inbox)
        self._bump()

    def setup_inbox(self, location: str) -> Path:
        """The setup guide's "where are photos saved?": "icloud" or a folder
        from the picker. Makes the inbox with Bank/ and Expense/ in it, and
        points the app (and the iPhone Shortcut) at it."""
        inbox = setup_guide.inbox_for(location).resolve()
        archive = self.photo_archive.resolve()
        if inbox == archive or inbox in archive.parents or archive in inbox.parents:
            raise ValueError("That's where read receipts are archived. Choose another folder.")
        for sub in setup_guide.SUBFOLDERS:
            (inbox / sub).mkdir(parents=True, exist_ok=True)
        previous = self.photo_inbox
        if inbox == self.config.photo_inbox.resolve():
            self.db.delete_state("pref:photo_inbox")
        else:
            self.db.set_state("pref:photo_inbox", str(inbox))
        setup_guide.write_shortcut_settings(inbox, previous)
        self._bump()
        self.check_photos()
        return inbox

    # ---- first-run setup guide -------------------------------------------

    def _adopt_setup_state(self) -> None:
        """Copies set up before the guide existed never see it: FreeAgent
        already connected means someone has been through setup."""
        if self.db.get_state("pref:setup_done") is None and self.config.freeagent_token_file.exists():
            self.db.set_state("pref:setup_done", "1")

    def set_setup_done(self, done: bool) -> None:
        self.db.set_state("pref:setup_done", "1" if done else "0")
        self._bump()

    def setup_snapshot(self) -> dict[str, Any]:
        inbox = self.photo_inbox
        return {
            "done": self.db.get_state("pref:setup_done") == "1",
            "icloud": setup_guide.icloud_available(),
            "icloud_inbox": setup_guide.icloud_relative(inbox),     # None: not in iCloud Drive
            # the shared Shortcut's fixed folder in iCloud Drive
            "shortcut_saves_to": setup_guide.SHORTCUT_SAVES_TO,
            "shortcut_url": self.config.shortcut_url,
        }

    def inbox_size(self) -> int:
        """Bytes waiting in the receipt inbox. It should stay near zero: files
        are moved out as soon as they're read. A big number means something
        is stuck, and on iCloud's free 5 GB that matters (PLAN.md §4.2)."""
        total = 0
        try:
            for path in self.photo_inbox.rglob("*"):
                if path.is_file():
                    total += path.stat().st_size
        except OSError:
            pass
        return total

    def check_photos(self) -> bool:
        """Queue a pass over the iCloud photo inbox, if anything is in it.

        Listing the folder is cheap, so this runs every minute; the reading
        happens on the worker like everything else slow.
        """
        try:
            waiting = pending_files(self.photo_inbox)
        except OSError:
            log.debug("photo inbox not readable", exc_info=True)
            return False
        if not waiting:
            return False
        return self._enqueue("photos", self._run_photos)

    def _run_photos(self) -> None:
        self._set_activity(busy=True, kind="photos", label="Reading receipt photos", started_at=_now(), log=[])
        report = process_inbox(self.config, self.db, note=self._note,
                               inbox=self.photo_inbox, archive_dir=self.photo_archive)
        if not (report.staged or report.failed):
            return
        n = report.found
        message = f"{n} photo{'s' if n != 1 else ''} added" if n else "No photos added"
        if report.failed:
            message += f" · {len(report.failed)} couldn't be read"
        self._finish("photos", not report.failed, message, found=n)
        self.backfill_layouts()
        self.guess_categories()
        self.auto_link()
        if n:
            self.notify_about("new", f"{message}. Ready to review.")

    # ---- FreeAgent (read-only in Phase 2) ---------------------------------

    def _freeagent(self) -> FreeAgent | None:
        try:
            credentials = Credentials.load(self.config.freeagent_credentials_file,
                                           self.config.freeagent_redirect_uri)
        except (FreeAgentError, ValueError) as exc:
            self._freeagent_error = str(exc)
            return None
        if credentials is None:
            return None
        return FreeAgent(credentials, TokenStore(self.config.freeagent_token_file))

    def _freeagent_connected(self) -> bool:
        client = self._freeagent()
        return bool(client and client.connected)

    def connect_freeagent(self) -> str:
        """Start sign-in: a one-time `state`, and FreeAgent's approval page
        opened in the user's own browser. Returns the URL too."""
        client = self._freeagent()
        if client is None:
            raise FreeAgentError("This copy is missing its FreeAgent key (freeagent_credentials.json). "
                                 "Update from Settings → General, or run the installer again.")
        state = secrets.token_urlsafe(24)
        with self._lock:
            now = time.monotonic()
            self._freeagent_states = {k: v for k, v in self._freeagent_states.items() if v > now}
            self._freeagent_states[state] = now + 600          # ten minutes to sign in
        url = client.authorize_url(state)
        subprocess.run(["open", url], check=False)
        return url

    def freeagent_callback(self, code: str, state: str) -> bool:
        """FreeAgent sent the browser back. Accept only a state we issued, once.
        The code is exchanged on the worker: request handlers never call out."""
        with self._lock:
            expiry = self._freeagent_states.pop(state, None)
        if not code or expiry is None or expiry < time.monotonic():
            return False
        return self._enqueue("freeagent-connect", lambda: self._finish_freeagent_connect(code))

    def _finish_freeagent_connect(self, code: str) -> None:
        self._set_activity(busy=True, kind="connect", label="Connecting FreeAgent", started_at=_now(), log=[])
        client = self._freeagent()
        try:
            client.exchange_code(code)
            self._freeagent_error = ""
        except FreeAgentError as exc:
            self._freeagent_error = str(exc)
            self._finish("connect", False, f"FreeAgent sign-in didn't complete: {exc}")
            return
        self._run_freeagent_sync()
        self._finish("connect", True, "Connected FreeAgent")

    # ---- Reset app: back to a fresh install ---------------------------------

    def reset_app(self) -> bool:
        """Settings → General → Reset app (queued, so no scan writes as it
        goes). Signs out of Gmail and FreeAgent, removes the licence keys,
        deletes every receipt, the database (so every setting) and the
        recurring receipts made in the app. Original photos are kept, and so
        are exports and the log."""
        self.cancel_connect()
        return self._enqueue("reset", self._run_reset)

    def _run_reset(self) -> None:
        self._set_activity(busy=True, kind="reset", label="Resetting Receipt Bridge", started_at=_now(), log=[])
        data = self.config.data_dir.resolve()
        if data in (Path("/"), Path.home().resolve()) or len(data.parts) < 3:
            self._finish("reset", False, f"Not resetting: the data folder ({data}) looks wrong.")
            return
        archive = self.photo_archive.resolve()
        inbox = self.photo_inbox

        # 1. connections, while their keys are still here to sign out with
        for account in self.accounts.list():
            try:
                self.accounts.remove(account.email, revoke=True)
            except Exception as exc:                 # one account's trouble isn't the rest's
                log.warning("reset: signing out %s: %s", account.email, exc)
        try:
            client = self._freeagent()
            if client:
                client.disconnect()
        except Exception as exc:
            log.warning("reset: FreeAgent: %s", exc)
        try:
            if login_item.is_enabled():
                login_item.set_enabled(False)
        except Exception as exc:
            log.warning("reset: open at login: %s", exc)
        try:                                         # the iPhone Shortcut: back to the default inbox
            setup_guide.write_shortcut_settings(self.config.photo_inbox, inbox)
        except Exception as exc:
            log.info("reset: shortcut settings: %s", exc)

        # 2. the licence keys
        for key in (self.config.credentials_file, self.config.freeagent_credentials_file):
            key.unlink(missing_ok=True)

        # 3. recurring receipts: all but the ones the app ships with (and the
        # "_example" template). Rules shipped by older versions (Yesim, Uber…)
        # are left by updates, so this is where they go too.
        for rule in self.config.watchers_dir.glob("*.y*ml"):
            if rule.name in SHIPPED_RULES or rule.name.startswith("_"):
                continue
            try:
                rule.unlink()
            except OSError as exc:
                log.warning("reset: %s: %s", rule.name, exc)

        # 4. the database emptied in place (every receipt and setting), then
        # everything else in the data folder but the original photos, the
        # compiled receipt reader, the bank icons and the log
        self.db.wipe()
        db_name = self.config.db_path.name
        for child in data.iterdir():
            keep = (child == archive or child in archive.parents or child.name in ("bin", "bank-logos")
                    or child.name.startswith("app.log") or child.name.startswith(db_name))
            if keep:
                continue
            try:
                shutil.rmtree(child) if child.is_dir() and not child.is_symlink() else child.unlink()
            except OSError as exc:
                log.warning("reset: %s: %s", child.name, exc)
        with self._lock:
            self._health.clear()
            self._email_cache.clear()
            self._freeagent_states.clear()
            self._file_results = None
            self._freeagent_error = self._freeagent_problem = ""
            self._review_counts_cache = None
            self._last_log = []
        log.info("reset: done")
        self._finish("reset", True, "Receipt Bridge is reset.")

    def disconnect_freeagent(self) -> None:
        client = self._freeagent()
        if client:
            client.disconnect()
        self.db.clear_bank_transactions()
        for key in ("freeagent:reference", "freeagent:last_sync", "freeagent:accounts"):
            self.db.delete_state(key)
        self._bump()

    # Remembered per FreeAgent company: their URLs mean nothing in another.
    COMPANY_STATE = ("category_for:", "auto_link:", "no_receipt:", "email_hint:", "payment:", "explained:")

    def _check_company(self, company: str) -> None:
        """Switching company (sandbox → your real books, say): forget
        everything that points into the old one, so nothing made in one is
        sent to the other. Receipts stay; their category, chosen payment,
        re-billing and bank account are cleared. Filed ones keep
        their record."""
        before = self.db.get_state("freeagent:company")
        if before == company:
            return
        self.db.set_state("freeagent:company", company)
        if before is None:
            return
        log.info("FreeAgent company changed (%s → %s): clearing the old company's links", before, company)
        self.db.clear_bank_transactions()
        for key in ("freeagent:accounts", "freeagent:reference"):
            self.db.delete_state(key)
        for prefix in self.COMPANY_STATE:
            for key in self.db.list_state(prefix):
                self.db.delete_state(key)
        for status in (PENDING, IGNORED, FAILED):
            for row in self.db.list_receipts(status):
                extra = json.loads(row["extra_json"] or "{}")
                dropped = [k for k in ("rebill", "bank_account", "category_guess") if extra.pop(k, None) is not None]
                if row["category"] or row["transaction_url"] or row["freeagent_json"] or dropped:
                    self.db.update_receipt(row["id"], {"category": None, "transaction_url": None,
                                                       "freeagent_json": None, "extra_json": extra})

    def set_freeagent_accounts(self, urls: list[str]) -> None:
        """The business bank accounts to match against, picked from FreeAgent's
        list (never assumed: PLAN.md §12)."""
        known = {a["url"] for a in self._freeagent_reference().get("bank_accounts", [])}
        chosen = [u for u in urls if u in known]
        self.db.set_state("freeagent:accounts", json.dumps(chosen))
        self.db.delete_state("freeagent:last_sync")          # fetch the new ones in full
        self._bump()
        self.sync_freeagent()

    # What a new FreeAgent bank account may be; the rest (feeds, account
    # numbers) is set up in FreeAgent itself.
    BANK_TYPES = {"bank": "StandardBankAccount", "credit card": "CreditCardAccount"}

    @staticmethod
    def _bank_line(a: dict[str, Any]) -> dict[str, Any]:
        """An account as the reference keeps it: never its number."""
        return {"url": a["url"], "name": a.get("name", ""), "currency": a.get("currency", "GBP"),
                "type": a.get("type", ""), "status": a.get("status", "active"),
                "is_personal": bool(a.get("is_personal"))}

    def _write_bank_account(self, write: Callable[[FreeAgent], dict[str, Any]]) -> dict[str, Any]:
        client = self._freeagent()
        if client is None or not client.connected:
            raise ValueError("Connect FreeAgent first")
        client.writes_allowed = True
        try:
            return self._bank_line(write(client))
        finally:
            client.writes_allowed = False

    def add_bank_account(self, name: str, opening_balance: float, kind: str = "bank", currency: str = "GBP",
                         bank_name: str = "", last_four: str = "", is_personal: bool = False,
                         use_here: bool = False) -> dict[str, Any]:
        """Add a bank account to the company in FreeAgent, and (`use_here`)
        match receipts to it. Waits for FreeAgent: it's asked for one at a time."""
        name, currency = name.strip(), (currency or "GBP").strip().upper()
        if not name:
            raise ValueError("The account needs a name")
        if kind not in self.BANK_TYPES:
            raise ValueError("type is bank or credit card")
        if not re.fullmatch(r"[A-Z]{3}", currency):
            raise ValueError("currency is three letters, like GBP")
        account: dict[str, Any] = {"type": self.BANK_TYPES[kind], "name": name, "currency": currency,
                                   "opening_balance": f"{float(opening_balance):.2f}", "is_personal": bool(is_personal)}
        if bank_name.strip():
            account["bank_name"] = bank_name.strip()
        if kind == "credit card":
            if not re.fullmatch(r"\d{4}", last_four or ""):
                raise ValueError("A credit card needs its last four digits")
            account["account_number"] = last_four
        added = self._write_bank_account(lambda client: client.create_bank_account(account))
        log.info("added bank account to FreeAgent: %s", name)
        self._remember_bank_account(added)
        if use_here:
            self.set_freeagent_accounts([*self._freeagent_accounts(), added["url"]])
        else:
            self.sync_freeagent()
        return added

    def update_bank_account(self, url: str, changes: dict[str, Any]) -> dict[str, Any]:
        """Rename, hide, bring back or mark personal one of FreeAgent's bank accounts."""
        if url not in {a["url"] for a in self._freeagent_reference().get("bank_accounts", [])}:
            raise ValueError("Not a bank account in this FreeAgent company")
        changes = {k: v for k, v in changes.items() if k in ("name", "status", "bank_name", "is_personal")}
        if not changes:
            raise ValueError("Nothing to change")
        if "name" in changes and not str(changes["name"]).strip():
            raise ValueError("The account needs a name")
        if changes.get("status", "active") not in ("active", "hidden"):
            raise ValueError("status is active or hidden")
        now = self._write_bank_account(lambda client: client.update_bank_account(url, changes))
        log.info("changed bank account in FreeAgent: %s (%s)", now["name"], ", ".join(changes))
        self._remember_bank_account(now)
        self.sync_freeagent()
        return now

    def _remember_bank_account(self, account: dict[str, Any]) -> None:
        """Into the list now, rather than when the next sync gets there."""
        reference = json.loads(self.db.get_state("freeagent:reference") or "{}")
        accounts = reference.setdefault("bank_accounts", [])
        kept = [a for a in accounts if a["url"] != account["url"]]
        reference["bank_accounts"] = [*kept, account]
        self.db.set_state("freeagent:reference", json.dumps(reference))
        self._bump()

    def _freeagent_accounts(self) -> list[str]:
        try:
            return json.loads(self.db.get_state("freeagent:accounts") or "[]")
        except ValueError:
            return []

    def _freeagent_reference(self) -> dict[str, Any]:
        try:
            reference = json.loads(self.db.get_state("freeagent:reference") or "{}")
        except ValueError:
            return {}
        # FreeAgent only reports the scheme registered with; a correction
        # made in Settings wins, everywhere VAT is decided
        vat = reference.get("vat")
        if vat:
            vat["freeagent_scheme"] = vat.get("scheme")
            scheme = self.db.get_state("freeagent:vat_scheme")
            if scheme in VAT_SCHEMES:
                vat.update(scheme=scheme, registered=scheme != "not registered", chosen=True)
        return reference

    def set_vat_scheme(self, scheme: str) -> None:
        """Correct the VAT scheme FreeAgent reports; "" goes back to FreeAgent's.
        Only Receipt Bridge uses it: FreeAgent's own setting is unchanged."""
        if scheme:
            self.db.set_state("freeagent:vat_scheme", scheme)
        else:
            self.db.delete_state("freeagent:vat_scheme")
        self._bump()

    def sync_freeagent(self) -> bool:
        if not self._enqueue("freeagent-sync", self._run_freeagent_sync):
            return False
        # however it was asked for, the hourly re-read counts from now
        self._freeagent_synced_at = time.monotonic()
        return True

    def _run_freeagent_sync(self) -> None:
        """Refresh the company, categories, bank accounts and the chosen
        accounts' transactions. Read-only."""
        client = self._freeagent()
        if client is None or not client.connected:
            return
        self._set_activity(busy=True, kind="freeagent", label="Reading FreeAgent", started_at=_now(), log=[])
        try:
            company = client.company()
            self._check_company(f"{client.credentials.environment}:{company.get('url') or company.get('subdomain', '')}")
            accounts = client.bank_accounts()
            categories = client.categories()
            user = client.me()
            projects = self._read_projects(client)
            reference = {
                "projects": projects,
                "users": self._read_users(client, user),
                "user_url": user.get("url"),
                "subdomain": company.get("subdomain", ""),
                # the first accounting year's last day: Bank Feed's "Accounting Year 2025/26"
                "year_end": company.get("first_accounting_year_end") or "",
                "vat": vat_settings(company),
                "environment": client.credentials.environment,
                "bank_accounts": [self._bank_line(a) for a in accounts],
                "categories": [
                    {"url": c["url"], "description": c.get("description", ""),
                     "nominal_code": c.get("nominal_code", ""), "group": c["group"]}
                    for c in categories
                ],
                "fetched_at": _now(),
            }
            self.db.set_state("freeagent:reference", json.dumps(reference))
            # never taken for a supplier's: invoices to you print it as the customer's
            own = re.sub(r"\D", "", company.get("sales_tax_registration_number") or "")[:9]
            self.db.set_state("own_vat_number", f"GB{own}" if len(own) == 9 else "")

            since = self.db.get_state("freeagent:last_sync")
            started = _now()
            fetched = 0
            for url in self._freeagent_accounts():
                if since:
                    rows = client.bank_transactions(url, updated_since=since)
                else:
                    start = (datetime.now() - timedelta(days=FREEAGENT_HISTORY_DAYS)).date().isoformat()
                    rows = client.bank_transactions(url, from_date=start)
                for row in rows:
                    row.setdefault("bank_account", url)
                fetched += self.db.save_bank_transactions(rows)
            self.db.set_state("freeagent:last_sync", started)
            reopened = removed_in_freeagent(self.db, self.db.bank_transactions(self._freeagent_accounts()))
            if reopened:
                self._label_emails(reopened)     # back in To file: the "Filed" label comes off
                self._note(f"{len(reopened)} filed receipt(s) back in To file: "
                           "their explanation was removed in FreeAgent")
            self._copy_freeagent_receipts(client)
            self.guess_categories()
            if self.tfl_receipts:
                self.make_tfl_receipts()          # before auto-link, which may then link them
            self.auto_link()
            self.find_emails()
            self._freeagent_error = self._freeagent_problem = ""
            self._note(f"FreeAgent: {len(accounts)} bank account(s), {len(categories)} categories, "
                       f"{fetched} transaction(s) updated")
        except NotConnected as exc:
            self._freeagent_error, self._freeagent_problem = str(exc), "error"
        except (FreeAgentError, OSError, ValueError) as exc:
            log.warning("FreeAgent sync failed: %s", exc)
            self._freeagent_error, self._freeagent_problem = _freeagent_failure(exc)

    @staticmethod
    def _read_projects(client: FreeAgent) -> list[dict[str, Any]]:
        """Active projects with their client's name, for "Re-bill to client".
        A company without projects (or without access) just has none."""
        try:
            projects = client.projects()
            if not projects:
                return []
            names = {}
            for c in client.contacts():
                person = " ".join(x for x in (c.get("first_name"), c.get("last_name")) if x)
                names[c["url"]] = c.get("organisation_name") or person or "Client"
        except FreeAgentError as exc:
            log.info("projects not read: %s", exc)
            return []
        return [{"url": p["url"], "name": p.get("name", ""), "client": names.get(p.get("contact"), ""),
                 "currency": p.get("currency", "GBP")} for p in projects]

    @staticmethod
    def _read_users(client: FreeAgent, me: dict[str, Any]) -> list[dict[str, Any]]:
        """The people a payment can be "Money paid to user" to. A login
        FreeAgent won't list users to still has itself."""
        try:
            users = client.users()
        except FreeAgentError as exc:
            log.info("users not read: %s", exc)
            users = []
        if me.get("url") and not any(u.get("url") == me["url"] for u in users):
            users.insert(0, me)
        named = []
        for u in users:
            name = " ".join(x for x in (u.get("first_name"), u.get("last_name")) if x) or u.get("email") or "User"
            named.append({"url": u["url"], "name": name, "role": u.get("role", "")})
        return named

    def freeagent_snapshot(self) -> dict[str, Any]:
        client = self._freeagent()
        reference = self._freeagent_reference()
        chosen = set(self._freeagent_accounts())
        return {
            "has_credentials": client is not None,
            "environment": client.credentials.environment if client else "",
            "connected": bool(client and client.connected),
            "error": self._freeagent_error,
            "problem": self._freeagent_problem if self._freeagent_error else "",
            "vat": reference.get("vat"),
            "year_end": reference.get("year_end") or "",     # Expenses' "Accounting Year" periods
            "bank_accounts": [{**a, "chosen": a["url"] in chosen}
                              for a in reference.get("bank_accounts", [])
                              if a.get("status") != "hidden"],
            "categories": len(reference.get("categories", [])),
            "projects": reference.get("projects", []),
            "users": reference.get("users", []),
            "user_url": reference.get("user_url"),     # you: "Money paid to user" starts with you
            "last_sync": self.db.get_state("freeagent:last_sync"),
            "transactions": len(self.db.bank_transactions(sorted(chosen))),
            # FreeAgent's website for this company ("View in FreeAgent"). Deep
            # links to one explanation aren't documented, so this is the home page.
            "web": (f"https://{reference['subdomain']}."
                    f"{'sandbox.' if client and client.credentials.environment == 'sandbox' else ''}freeagent.com"
                    if reference.get("subdomain") else None),
            "waiting_days": self.waiting_days,
        }

    # ---- filing (Phase 3) ----------------------------------------------------

    @staticmethod
    def _supplier_key(vendor: str | None) -> str:
        return (vendor or "").strip().lower()

    def _category_for(self, row: Any, guess: bool = True) -> str | None:
        """The receipt's own category, else the one last used for this
        supplier, else (with `guess`) the on-device suggestion."""
        if row["category"]:
            return row["category"]
        key = self._supplier_key(row["vendor"])
        remembered = self.db.get_state(f"category_for:{key}") if key else None
        if remembered or not guess:
            return remembered
        return self._category_guess(row)

    @staticmethod
    def _bank_account(row: Any) -> str | None:
        """The one bank account this receipt was paid from, if its supplier
        rule says so (Settings → Email → Paid with)."""
        try:
            return (json.loads(row["extra_json"] or "{}") if row["extra_json"] else {}).get("bank_account") or None
        except ValueError:
            return None

    def apply_paid_with(self, watcher_id: str, paid_with: str) -> int:
        """A supplier rule's "Paid with" changed: its emails still waiting in
        Files or Expenses that you haven't decided on follow it."""
        changed = 0
        for row in self.db.list_receipts(PENDING):
            if row["watcher_id"] != watcher_id or row["paid_by"] not in (None, "business", "personal"):
                continue
            extra = json.loads(row["extra_json"] or "{}") if row["extra_json"] else {}
            if extra.get("paid_by_you"):
                continue                       # you chose for this one: leave it
            extra.pop("bank_account", None)
            if paid_with.startswith("https://"):
                extra["bank_account"] = paid_with
            self.db.update_receipt(row["id"], {"paid_by": "personal" if paid_with == "personal" else
                                               ("business" if paid_with.startswith("https://") else None),
                                               "extra_json": json.dumps(extra)})
            changed += 1
        self._bump()
        return changed

    REBILL_TYPES = ("none", "cost", "markup", "price")

    def _valid_rebill(self, value: Any) -> dict[str, Any] | None:
        """{project, type, factor}: link to a client's project and re-bill it
        not at all ("none"), at cost, with a markup (factor = percent), or at
        a set price (factor = £)."""
        if not value:
            return None
        if not isinstance(value, dict):
            raise ValueError("rebill must be {project, type, factor} or null")
        projects = {p["url"] for p in self._freeagent_reference().get("projects", [])}
        if value.get("project") not in projects:
            raise ValueError("unknown project")
        kind = value.get("type") or "cost"
        if kind not in self.REBILL_TYPES:
            raise ValueError("type must be none, cost, markup or price")
        factor = None
        if kind in ("markup", "price"):
            try:
                factor = round(float(value.get("factor")), 2)
            except (TypeError, ValueError):
                factor = None
            if factor is None or factor <= 0 or (kind == "markup" and factor > 1000):
                # not saved as a mistake: kept with no factor until it's given
                factor = None
        return {"project": value["project"], "type": kind, "factor": factor}

    @staticmethod
    def _rebill(row: Any) -> dict[str, Any] | None:
        try:
            return (json.loads(row["extra_json"] or "{}") if row["extra_json"] else {}).get("rebill") or None
        except ValueError:
            return None

    def _category_guess(self, row: Any) -> str | None:
        """The suggested category ("Guess"), if it's still one of yours."""
        try:
            found = (json.loads(row["extra_json"] or "{}") if row["extra_json"] else {}).get("category_guess") or {}
        except ValueError:
            return None
        known = {c["url"] for c in self._freeagent_reference().get("categories", [])}
        return found.get("url") if found.get("url") in known else None

    def _category_is_guess(self, row: Any) -> bool:
        return self._category_for(row, guess=False) is None and self._category_guess(row) is not None

    # ---- category suggestions ("Guess") --------------------------------

    def guess_categories(self) -> bool:
        """Suggest categories for receipts that have none (queued)."""
        if not self._guess_candidates(limit=1):
            return False
        return self._enqueue("category-guess", self._run_guess_categories)

    def _guess_candidates(self, limit: int = CATEGORY_GUESSES) -> list[Any]:
        if not self._freeagent_reference().get("categories"):
            return []
        out = []
        for row in self.db.list_receipts(PENDING):
            extra = json.loads(row["extra_json"] or "{}") if row["extra_json"] else {}
            if "category_guess" in extra or extra.get("not_a_receipt") or self._category_for(row, guess=False):
                continue
            out.append(row)
            if len(out) >= limit:
                break
        return out

    def _run_guess_categories(self) -> None:
        from . import category_guess

        rows = self._guess_candidates()
        if not rows:
            return
        items = []
        for row in rows:
            extra = json.loads(row["extra_json"] or "{}") if row["extra_json"] else {}
            text = "\n".join(extra.get("rows") or []) or "\n".join(
                str(v) for v in (row["subject"], row["description"], extra.get("description")) if v)
            items.append({"id": row["id"], "supplier": row["vendor"] or "", "text": text[:2000]})
        guesses = category_guess.guess(items, self._freeagent_reference(), self.config.data_dir)
        for row in rows:
            extra = json.loads(row["extra_json"] or "{}") if row["extra_json"] else {}
            # an empty guess is recorded too, so it isn't asked again
            extra["category_guess"] = guesses.get(row["id"]) or {}
            self.db.update_receipt(row["id"], {"extra_json": json.dumps(extra)})
        if guesses:
            self._bump()

    EDITABLE = {"category", "paid_by", "total", "currency", "purchased_on", "vendor", "vat_treatment",
                "native_gross", "checked", "rebill", "auto_file", "vat_choice", "vat_amount"}
    VAT_TREATMENTS = ("printed", "reverse_charge")

    def _vat_treatment(self, row: Any) -> str:
        key = self._supplier_key(row["vendor"])
        return (self.db.get_state(f"vat_treatment_for:{key}") if key else None) or "printed"

    def set_receipt_fields(self, receipt_id: int, changes: dict[str, Any]) -> None:
        """Corrections from review. A category or a supplier name is
        remembered, so the next receipt from that supplier needs nothing."""
        unknown = set(changes) - self.EDITABLE
        if unknown:
            raise ValueError(f"can't change {sorted(unknown)}")
        row = self.db.get_receipt(receipt_id)
        if row is None:
            raise ValueError("no such receipt")
        if "vat_treatment" in changes:
            # a supplier setting, not a receipt field
            treatment = changes.pop("vat_treatment") or "printed"
            if treatment not in self.VAT_TREATMENTS:
                raise ValueError("vat_treatment must be printed or reverse_charge")
            key = self._supplier_key(changes.get("vendor") or row["vendor"])
            if not key:
                raise ValueError("name the supplier first")
            self.db.set_state(f"vat_treatment_for:{key}", treatment)
            if not changes:
                self._bump()
                return
        if "paid_by" in changes and changes["paid_by"] not in ("business", "personal", None):
            raise ValueError("paid_by must be business or personal")
        if "paid_by" in changes:
            mine = json.loads(row["extra_json"] or "{}") if row["extra_json"] else {}
            mine["paid_by_you"] = True
            mine.pop("bank_account", None)      # your choice replaces the rule's account
            row_extra_override = mine
        else:
            row_extra_override = None
        if "total" in changes and changes["total"] is not None:
            total = round(float(changes["total"]), 2)
            if total <= 0:
                raise ValueError("the total must be more than zero")
            changes["total"] = total
        if "native_gross" in changes and changes["native_gross"] not in (None, ""):
            native = round(float(changes["native_gross"]), 2)
            if native <= 0:
                raise ValueError("£ charged must be more than zero")
            changes["native_gross"] = native
        elif "native_gross" in changes:
            changes["native_gross"] = None
        if "vat_choice" in changes or "vat_amount" in changes:
            # FreeAgent's VAT menu, per receipt: Auto (as printed), an amount
            # typed in, 20%, 5%, 0%, Exempt or Out of Scope
            from .filer import AMOUNT, AUTO, VAT_CHOICES

            choice = changes.pop("vat_choice", None) or (AMOUNT if "vat_amount" in changes else AUTO)
            if choice not in VAT_CHOICES:
                raise ValueError(f"VAT must be one of {', '.join(VAT_CHOICES)}")
            mine = row_extra_override if row_extra_override is not None else (
                json.loads(row["extra_json"] or "{}") if row["extra_json"] else {})
            if "vat_amount" in changes:
                raw = changes.pop("vat_amount")
                amount = None if raw in (None, "") else round(float(str(raw).replace("£", "").strip()), 2)
                if amount is not None and amount < 0:
                    raise ValueError("VAT can't be negative")
                total = changes.get("total") or row["total"]
                if amount and total and amount > round(float(total) * 20 / 120, 2) + 0.01:
                    raise ValueError(f"£{amount:.2f} is more than 20% VAT on £{float(total):.2f}")
                mine["vat_amount"] = amount
            mine["vat_choice"] = choice
            if choice != AUTO:
                mine["flags"] = [f for f in mine.get("flags", []) if "VAT" not in f]   # your call settles it
            row_extra_override = mine
        if changes.get("currency"):
            currency = str(changes["currency"]).strip().upper()
            if not (len(currency) == 3 and currency.isalpha()):
                raise ValueError("currency must be a three-letter code, like GBP or EUR")
            changes["currency"] = currency
        if changes.get("purchased_on"):
            try:
                changes["purchased_on"] = datetime.strptime(str(changes["purchased_on"]), "%Y-%m-%d").date().isoformat()
            except ValueError as exc:
                raise ValueError("date must be YYYY-MM-DD") from exc
        if changes.get("vendor") is not None:
            changes["vendor"] = str(changes["vendor"]).strip()[:80] or None
        if "category" in changes and changes["category"]:
            known = {c["url"] for c in self._freeagent_reference().get("categories", [])}
            if changes["category"] not in known:
                raise ValueError("unknown category")
        # A correction settles the doubts about that field: clear its flags.
        extra = row_extra_override if row_extra_override is not None else (
            json.loads(row["extra_json"] or "{}") if row["extra_json"] else {})
        if row_extra_override is not None:
            changes["extra_json"] = extra
        if "auto_file" in changes:
            # "Link {supplier} automatically from now on": your approval for
            # this supplier. Nothing else ever turns it on.
            key = self._supplier_key(changes.get("vendor") or row["vendor"])
            if not key:
                raise ValueError("name the supplier first")
            if changes.pop("auto_file"):
                self.db.set_state(f"auto_link:{key}", "1")
            else:
                self.db.delete_state(f"auto_link:{key}")
            self.auto_link()
            if not changes:
                self._bump()
                return
        if "rebill" in changes:
            extra["rebill"] = self._valid_rebill(changes.pop("rebill"))
            changes["extra_json"] = extra
        checked = bool(changes.pop("checked", False))
        if checked or changes.get("total") or changes.get("vendor"):
            # "Looks right" in Files, or details typed in: it is a receipt
            if extra.pop("not_a_receipt", None) is not None:
                changes["extra_json"] = extra
        if checked and extra.get("flags"):
            # every doubt is settled, except a blank that's still blank
            still = {"total": row["total"] is None and changes.get("total") is None,
                     "currency": not (row["currency"] or changes.get("currency")),
                     "paid_by": "paid_by" not in changes and row["paid_by"] is None}
            extra["flags"] = [f for f in extra["flags"]
                              if any(still[k] and any(w in f for w in FLAG_WORDS[k]) for k in still)]
            changes["extra_json"] = extra
        if extra.get("flags") and not checked:
            settled = [w for field, words in FLAG_WORDS.items() if field in changes for w in words]
            extra["flags"] = [f for f in extra["flags"] if not any(w in f for w in settled)]
            if "total" in changes:
                changes["total_status"] = "confirmed by you"
            changes["extra_json"] = extra
        if ("vendor" in changes or checked) and extra.get("supplier_source") in ("model", "first line"):
            extra["supplier_source"] = "you"            # a name you've checked is no longer a guess
            changes["extra_json"] = extra
        if changes:
            self.db.update_receipt(receipt_id, changes)
        vendor = changes.get("vendor") or row["vendor"]
        if changes.get("category") and self._supplier_key(vendor):
            self.db.set_state(f"category_for:{self._supplier_key(vendor)}", changes["category"])
        if changes.get("vendor") and row["vat_number"]:
            self.db.set_state(f"supplier_by_vat:{row['vat_number']}", changes["vendor"])
        self._bump()

    # ---- settings ----------------------------------------------------------

    @property
    def waiting_days(self) -> int:
        """How long a receipt may wait for its bank payment before it's
        flagged (PLAN.md §8.2, §12). Bank feeds and card statements differ."""
        try:
            return max(1, int(self.db.get_state("pref:waiting_days", "10") or 10))
        except ValueError:
            return 10

    def set_waiting_days(self, days: int) -> None:
        if not 1 <= int(days) <= 90:
            raise ValueError("waiting days must be between 1 and 90")
        self.db.set_state("pref:waiting_days", str(int(days)))
        self._bump()

    @property
    def archive_delete_days(self) -> int:
        """Delete archived receipts this many days after they were archived;
        0 keeps them for ever. 30 unless changed in Settings."""
        try:
            return max(0, int(self.db.get_state("pref:archive_delete_days", "30") or 0))
        except ValueError:
            return 0

    def set_archive_delete_days(self, days: int) -> None:
        if not 0 <= int(days) <= 3650:
            raise ValueError("days must be between 0 (never) and 3650")
        self.db.set_state("pref:archive_delete_days", str(int(days)))
        self._bump()
        self.purge_archived()

    def delete_archived(self, receipt_ids: list[int] | None = None) -> int:
        """Delete ignored and unreadable receipts for good: every one when no
        ids are given. Returns how many went."""
        archived = set(self.db.archived_ids())
        targets = archived if receipt_ids is None else archived & set(receipt_ids)
        for receipt_id in targets:
            self._delete_receipt(receipt_id)
        if targets:
            log.info("deleted %d archived receipt(s)", len(targets))
            self._bump()
        return len(targets)

    def purge_archived(self) -> int:
        """Delete receipts archived longer ago than the Settings choice."""
        days = self.archive_delete_days
        if not days:
            return 0
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        ids = self.db.archived_ids(before=cutoff)
        return self.delete_archived(ids) if ids else 0

    def _delete_receipt(self, receipt_id: int) -> None:
        """Remove a receipt's files and hide it. The row stays, marked
        deleted, so a later scan knows the email was already seen."""
        row = self.db.get_receipt(receipt_id)
        if row is None:
            return
        # Only files the app made or moved: never anything outside its own
        # data or the photo archive, nor a file another receipt still uses.
        roots = [self.config.data_dir.resolve(), self.photo_archive.resolve()]
        for key in ("pdf_path", "original_path"):
            if not row[key]:
                continue
            path = Path(row[key]).resolve()
            if not any(root == path.parent or root in path.parents for root in roots):
                continue
            if self.db.path_in_use(row[key], receipt_id):
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                log.info("couldn't delete %s: %s", path, exc)
        self.db.update_receipt(receipt_id, {"status": DELETED, "pdf_path": None, "original_path": None,
                                            "extra_json": None, "error": None})

    def _auto_link_on(self, row: Any) -> bool:
        """You ticked "Link {supplier} automatically from now on"."""
        key = self._supplier_key(row["vendor"])
        return bool(key) and self.db.get_state(f"auto_link:{key}") == "1"

    def auto_link_candidates(self) -> list[int]:
        """Receipts from suppliers you approved that can link themselves: an
        exact payment (amount, date window, the supplier's name on the
        statement), nothing to check, a category that isn't a guess, paid
        from the business."""
        if not self._freeagent_connected():
            return []
        reference = self._freeagent_reference()
        names = {c["url"]: c["description"] for c in reference.get("categories", [])}
        registered = bool(reference.get("vat", {}).get("registered"))
        # not FreeAgent's own receipts: they were copied in to be checked and approved by you
        rows = [r for r in self.db.list_receipts(PENDING)
                if self._auto_link_on(r) and r["paid_by"] != "personal" and r["source"] != "freeagent"]
        if not rows:
            return []
        matches = self._matches(self.db.list_receipts(PENDING))
        ready = []
        for row in rows:
            m = matches.get(row["id"])
            if m is None or m.status != "matched" or not m.exact or not m.alias_hit or self._category_is_guess(row):
                continue
            r = review(row, m, self._context(row, names, registered, m), overdue=False)
            if r["group"] == "ready" and r["stage"] == "link":
                ready.append(row["id"])
        return ready

    def auto_link(self) -> bool:
        if not self.auto_link_candidates():
            return False
        return self._enqueue("auto-link", self._run_auto_link)

    def _run_auto_link(self) -> None:
        ids = self.auto_link_candidates()          # recheck on the worker: things may have changed
        if ids:
            self._run_file(ids)
            if self._outcome and self._outcome.found:
                self.notify_about("filed", f"{self._outcome.message}: suppliers you set to link automatically.")

    @staticmethod
    def _freeagent_category(match: Any) -> str | None:
        """The category of FreeAgent's own explanation, when the matched
        payment is already explained (a bank rule, an accepted guess)."""
        t = match.transaction if match is not None else None
        if t and t.get("explanation_url") and not t.get("unexplained_amount"):
            return t.get("explanation_category") or None
        return None

    def _shown_category(self, row: Any, match: Any) -> str | None:
        """For a payment FreeAgent already explained, its category unless
        you chose another; otherwise the usual (yours, remembered, guessed)."""
        return row["category"] or self._freeagent_category(match) or self._category_for(row)

    def _context(self, row: Any, names: dict[str, str], registered: bool, match: Any = None) -> Context:
        category = self._shown_category(row, match)
        return Context(vat_registered=registered, vat_treatment=self._vat_treatment(row),
                       category_name=names.get(category or "", ""), waiting_days=self.waiting_days,
                       today=datetime.now().date())

    def _overdue(self, row: Any, match: Any) -> bool:
        if match is None or match.status != "waiting" or not row["purchased_on"]:
            return False
        try:
            waited = (datetime.now().date() - datetime.strptime(row["purchased_on"][:10], "%Y-%m-%d").date()).days
        except ValueError:
            return False
        return waited > self.waiting_days

    def file(self, receipt_ids: list[int]) -> bool:
        ids = sorted(set(receipt_ids))
        return self._enqueue(f"file:{','.join(map(str, ids))}", lambda: self._run_file(ids))

    def _run_file(self, ids: list[int], only_single_part: bool = False) -> None:
        self._set_activity(busy=True, kind="file", label="Filing to FreeAgent", started_at=_now(), log=[])
        client = self._freeagent()
        if client is None or not client.connected:
            with self._lock:               # the File all dialog waits for a result
                self._file_results = {"at": _now(), "results": [],
                                      "message": "FreeAgent isn't connected: reconnect in Settings, then try again."}
            self._finish("file", False, "Connect FreeAgent first")
            return
        reference = self._freeagent_reference()
        registered = bool(reference.get("vat", {}).get("registered"))
        pending = self.db.list_receipts(PENDING)
        matches = self._matches(pending)          # all pending, so pairing is the same as shown
        done = failed = 0
        results: list[dict[str, Any]] = []
        for receipt_id in ids:
            row = self.db.get_receipt(receipt_id)
            if row is None or row["status"] != PENDING:
                continue
            match = matches.get(receipt_id)
            transaction = match.transaction if match and match.status == "matched" else None
            # FreeAgent's guess on the payment: filed as a new explanation in
            # its place, so it's approved, not just attached to (_replace_guess)
            guess = transaction is not None and (self._freeagent_explanation(transaction) or {}).get("guess")
            plan_tx = ({**transaction, "explanation_url": None, "unexplained_amount": transaction["amount"]}
                       if guess else transaction)
            plan = plan_for(row, transaction=plan_tx, category_url=self._shown_category(row, match),
                            user_url=reference.get("user_url"), vat_registered=registered,
                            vat_treatment=self._vat_treatment(row),
                            allow_difference=bool(match and match.pinned and not match.exact),
                            rebill=self._rebill(row))
            if only_single_part and len(plan.parts) > 1:
                self._note(f"{row['vendor']}: two VAT rates, left for you to file")
                continue
            try:
                if guess and not plan.problems:
                    line = self._replace_guess(
                        client, transaction,
                        lambda _guess: file_receipt(client, self.db, receipt_id, plan),
                        with_receipt=True,
                        copy=row if self._is_freeagent_copy(row, transaction["url"]) else None,
                    ).replace("Filed", "Approved and linked", 1)
                else:
                    line = file_receipt(client, self.db, receipt_id, plan)
                self._note(line)
                done += 1
                results.append({"id": receipt_id, "vendor": row["vendor"], "total": row["total"],
                                "ok": True, "note": line})
                if plan.body.get("category") and row["vendor"]:
                    self.db.set_state(f"category_for:{self._supplier_key(row['vendor'])}", plan.body["category"])
            except (FilingError, FreeAgentError, OSError) as exc:
                failed += 1
                self._note(f"{row['vendor'] or 'Receipt'}: {exc}")
                note = str(exc)
                if "already (partly) explained" in note:
                    note = ("This payment was explained in FreeAgent since the last check, so it was "
                            "left alone. The receipt is back in Match.")
                results.append({"id": receipt_id, "vendor": row["vendor"], "total": row["total"],
                                "ok": False, "note": note})
                previous = json.loads(self.db.get_receipt(receipt_id)["freeagent_json"] or "{}")
                if previous.get("state") not in ("filing", "explained"):   # never hide an interrupted filing
                    self.db.update_receipt(receipt_id, {"freeagent_json": json.dumps(
                        {"state": "problem", "message": str(exc), "at": _now()})})
        if done:
            self._label_emails([r["id"] for r in results if r["ok"]])
            self.sync_freeagent()                 # the payments just explained
        with self._lock:
            self._file_results = {"at": _now(), "results": results}
        message = f"Filed {done} receipt{'s' if done != 1 else ''}"
        if failed:
            message += f" · {failed} need attention"
        self._finish("file", not failed, message, found=done)

    def _label_emails(self, receipt_ids: list[int]) -> None:
        """Label each receipt's email in Gmail with how it was filed, or take
        the label off once it's back in To file. Labelling never stops
        filing: a mailbox that can't be labelled is skipped, and a failure is
        only noted."""
        if not self.config.label_filed:
            return
        accounts = self.accounts.list()
        clients: dict[str, Any] = {}            # one per mailbox, so labels are listed once
        for receipt_id in receipt_ids:
            row = self.db.get_receipt(receipt_id)
            if row is None or not row["gmail_message_id"]:
                continue                        # a photo
            # rows from before multi-account have no account: only one mailbox can be theirs
            account = (self.accounts.get(row["account"]) if row["account"]
                       else accounts[0] if len(accounts) == 1 else None)
            if account is None or not account.can_label:
                continue
            if account.email not in clients:
                clients[account.email] = account.client(self.config.credentials_file, self.config.scopes)
            add = []
            if row["status"] == FILED:
                kind = json.loads(row["freeagent_json"] or "{}").get("kind")
                add = [EXPENSE_LABEL if kind == "expense" else BANK_LABEL]
            remove = [label for label in (EXPENSE_LABEL, BANK_LABEL) if label not in add]
            try:
                clients[account.email].relabel(row["gmail_message_id"], add, remove)
            except Exception as exc:
                log.warning("couldn't label the email of receipt %s: %s", receipt_id, exc)
                self._note(f"{row['vendor'] or 'Receipt'}: couldn't label its email in Gmail ({str(exc)[:120]})")

    def unfile_many(self, receipt_ids: list[int]) -> bool:
        """Undo a whole File all ("Undo all 4")."""
        ids = sorted(set(receipt_ids))
        return self._enqueue(f"unfile:{','.join(map(str, ids))}", lambda: [self._run_unfile(i) for i in ids])

    def set_payment(self, receipt_id: int, transaction_url: str | None) -> None:
        """Pin the bank payment for a receipt ("This one", "Use this", Change
        payment), or None to go back to automatic matching."""
        row = self.db.get_receipt(receipt_id)
        if row is None:
            raise ValueError("no such receipt")
        t = None
        if transaction_url:
            known = {t["url"]: dict(t) for t in self.db.bank_transactions(self._freeagent_accounts())}
            t = known.get(transaction_url)
            if t is None:
                raise ValueError("that payment isn't in the bank accounts being matched")
            why = why_not_open(t)
            if why:
                log.info("payment %s can't take a receipt: unexplained=%s explanation=%s locked=%s attachments=%s",
                         transaction_url, t.get("unexplained_amount"), t.get("explanation_url"),
                         t.get("explanation_locked"), t.get("explanation_attachments"))
                raise ValueError(f"Can't use that payment: {why}.")
        changes: dict[str, Any] = {"transaction_url": transaction_url or None}
        # A receipt with no date can't be matched, so choosing its payment
        # did nothing ("Use this" on an undated photo). It takes the payment's
        # date instead, which is the date filed against the bank, and says so.
        # Choosing another payment moves the date with it; going back to
        # automatic matching takes it away. A date you typed is never touched.
        extra = json.loads(row["extra_json"] or "{}") if row["extra_json"] else {}
        before = json.dumps(extra, sort_keys=True)
        flags = list(extra.get("flags") or [])
        if transaction_url and transaction_url in (extra.get("not_payments") or []):
            extra["not_payments"].remove(transaction_url)     # you chose it after all
        borrowed = DATE_FROM_PAYMENT in flags
        if t is not None and (borrowed or not row["purchased_on"]):
            if not borrowed:
                extra["no_date_flags"] = [f for f in flags if "No date" in f]
                flags = [f for f in flags if "No date" not in f] + [DATE_FROM_PAYMENT]
            changes["purchased_on"] = t["dated_on"][:10]
        elif t is None and borrowed:
            flags = [f for f in flags if f != DATE_FROM_PAYMENT] + extra.pop("no_date_flags", [])
            changes["purchased_on"] = None
        # A receipt with no total can't be matched either, so "Use this" on a
        # photo whose total wasn't read did nothing. It takes the payment's
        # amount (and its account's currency, if it had none), flagged to
        # check, and gives them back as the date does. A total you typed
        # clears the flag, so it's never touched again.
        borrowed = TOTAL_FROM_PAYMENT in flags
        if t is not None and (borrowed or row["total"] is None):
            if not borrowed:
                extra["no_total_flags"] = [f for f in flags if f.startswith("Total couldn't be read")]
                flags = [f for f in flags if f not in extra["no_total_flags"]] + [TOTAL_FROM_PAYMENT]
                if not row["currency"]:
                    extra["currency_from_payment"] = True
            changes["total"] = round(-float(t["amount"]), 2)
            if extra.get("currency_from_payment"):
                accounts = {a["url"]: a for a in self._freeagent_reference().get("bank_accounts", [])}
                changes["currency"] = accounts.get(t["bank_account"], {}).get("currency", "GBP")
        elif t is None and borrowed:
            flags = [f for f in flags if f != TOTAL_FROM_PAYMENT] + extra.pop("no_total_flags", [])
            changes["total"] = None
            if extra.pop("currency_from_payment", None):
                changes["currency"] = None
        # A supplier name the Mac guessed is confirmed when the payment you
        # chose names it on the statement ("SAINSBURY'S // CARD_PURCHASE").
        # Another payment, or none, puts the doubt back, unless you've since
        # named the supplier yourself.
        token = supplier_token(row["vendor"])
        named = t is not None and bool(token) and token in (t["description"] or "").upper()
        guessed = [f for f in flags if f.startswith("Supplier name guessed")]
        stashed = extra.get("supplier_flags") or {}
        if named and guessed:
            extra["supplier_flags"] = {"vendor": row["vendor"], "flags": guessed}
            flags = [f for f in flags if f not in guessed]
        elif not named and stashed:
            extra.pop("supplier_flags")
            if stashed.get("vendor") == row["vendor"]:
                flags += stashed.get("flags", [])
        if flags != list(extra.get("flags") or []):
            extra["flags"] = flags
        if json.dumps(extra, sort_keys=True) != before:
            changes["extra_json"] = extra
        self.db.update_receipt(receipt_id, changes)
        self._bump()

    def remove_file_from_payment(self, receipt_id: int, transaction_url: str) -> None:
        """"Remove file": this file isn't that payment's receipt. Whether you
        chose it or it was suggested, it's never suggested there again."""
        row = self.db.get_receipt(receipt_id)
        if row is None:
            raise ValueError("no such receipt")
        if row["transaction_url"] == transaction_url:
            self.set_payment(receipt_id, None)          # also gives back a borrowed date
            row = self.db.get_receipt(receipt_id)
        extra = json.loads(row["extra_json"] or "{}") if row["extra_json"] else {}
        refused = extra.setdefault("not_payments", [])
        if transaction_url not in refused:
            refused.append(transaction_url)
        self.db.update_receipt(receipt_id, {"extra_json": extra})
        self._bump()

    def update_claim(self, receipt_id: int) -> bool:
        """"Update FreeAgent" on a claimed expense: send its edited details."""
        return self._enqueue(f"file:update:{receipt_id}", lambda: self._run_update_claim(receipt_id))

    def _run_update_claim(self, receipt_id: int) -> None:
        from .filer import update_claim
        self._set_activity(busy=True, kind="file", label="Updating FreeAgent", started_at=_now(), log=[])
        client = self._freeagent()
        if client is None or not client.connected:
            self._finish("file", False, "Connect FreeAgent first")
            return
        row = self.db.get_receipt(receipt_id)
        if row is None:
            self._finish("file", False, "That receipt has gone")
            return
        reference = self._freeagent_reference()
        plan = plan_for(row, transaction=None, category_url=self._shown_category(row, None),
                        user_url=reference.get("user_url"),
                        vat_registered=bool(reference.get("vat", {}).get("registered")),
                        vat_treatment=self._vat_treatment(row), rebill=self._rebill(row))
        try:
            self._finish("file", True, update_claim(client, self.db, receipt_id, plan))
        except (FilingError, FreeAgentError) as exc:
            self._finish("file", False, f"Not changed: {exc}")

    def unfile(self, receipt_id: int) -> bool:
        return self._enqueue(f"unfile:{receipt_id}", lambda: self._run_unfile(receipt_id))

    def _run_unfile(self, receipt_id: int) -> None:
        self._set_activity(busy=True, kind="file", label="Unfiling", started_at=_now(), log=[])
        client = self._freeagent()
        if client is None or not client.connected:
            self._finish("file", False, "Connect FreeAgent first")
            return
        try:
            line = unfile(client, self.db, receipt_id)
            self._label_emails([receipt_id])
            self._finish("file", True, line)
            self.sync_freeagent()
        except (FilingError, FreeAgentError) as exc:
            self._finish("file", False, f"Couldn't unfile: {exc}")

    def _matches(self, rows: list[Any]) -> dict[int, Any]:
        """Read-only proposals: which bank transaction each receipt fits."""
        chosen = self._freeagent_accounts()
        if not chosen:
            return {}
        accounts = {a["url"]: a for a in self._freeagent_reference().get("bank_accounts", [])}
        transactions = [
            {**dict(t), "currency": accounts.get(t["bank_account"], {}).get("currency", "GBP")}
            for t in self.db.bank_transactions(chosen)
        ]
        currencies = {accounts[u].get("currency", "GBP") for u in chosen if u in accounts}
        # A receipt FreeAgent attached to its own guess, brought into Match:
        # that payment is open to it, though FreeAgent already has a receipt
        copies = {r["transaction_url"] for r in rows if self._is_freeagent_copy(r, r["transaction_url"])}
        for t in transactions:
            if t["url"] in copies and (self._freeagent_explanation(t) or {}).get("guess"):
                t["explanation_attachments"] = 0
        receipts = [
            {"id": r["id"], "date": r["purchased_on"], "total": r["total"], "currency": r["currency"],
             "vendor": r["vendor"], "paid_by": r["paid_by"], "pinned": r["transaction_url"],
             "undated": is_undated(r), "account": self._bank_account(r),
             "refused": (json.loads(r["extra_json"] or "{}") if r["extra_json"] else {}).get("not_payments")}
            for r in rows
        ]
        return match_receipts(receipts, transactions, currencies)

    # ---- retrying one receipt -------------------------------------------

    def retry(self, receipt_id: int, quiet: bool = False) -> bool:
        record = self.db.get_receipt(receipt_id)
        if record is not None and record["source"] == "photo":
            return self._enqueue(f"retry:{receipt_id}", lambda: self._reread_photo(receipt_id))
        return self._enqueue(
            f"retry:{receipt_id}", lambda: self._run_retry(receipt_id, quiet)
        )

    def reread_partly_read_emails(self) -> int:
        """Emails once set aside as "couldn't read" because the supplier rule
        missed a field: read them again, now staged like a photo with what was
        found and the rest flagged (app/pipeline.py)."""
        ids = [r["id"] for r in self.db.list_receipts(FAILED)
               if r["gmail_message_id"] and "could not find required field" in (r["error"] or "")]
        for receipt_id in ids:
            self.retry(receipt_id, quiet=True)
        return len(ids)

    def fill_totals_from_names(self) -> int:
        """Photos waiting in Files with no total, whose supplier name carries
        a price in pounds ("Hackney Central to North Greenwich £2.30"): that
        price becomes the total, as it would for a new photo. Only the total
        is filled; nothing typed by hand is changed."""
        from .photo_inbox import FROM_NAME, price_in_name, total_from_name_flags
        from .receipt_text import UNCONFIRMED

        filled = 0
        for row in self.db.list_receipts(PENDING):
            price = price_in_name(row["vendor"])
            if row["source"] != "photo" or row["total"] is not None or price is None \
                    or row["currency"] not in (None, "", "GBP"):
                continue
            extra = json.loads(row["extra_json"] or "{}") if row["extra_json"] else {}
            extra["flags"] = total_from_name_flags(extra.get("flags") or [])
            extra["total_note"] = FROM_NAME
            self.db.update_receipt(row["id"], {"total": float(price), "currency": "GBP",
                                               "total_status": UNCONFIRMED, "extra_json": extra})
            filled += 1
        if filled:
            self._bump()
        return filled

    def _reread_photo(self, receipt_id: int) -> None:
        self._set_activity(busy=True, kind="retry", label="Reading the photo again", started_at=_now())
        ok = reread(self.config, self.db, receipt_id)
        self._finish("retry", ok, "Photo read again" if ok else "The photo still couldn't be read")

    def _run_retry(self, receipt_id: int, quiet: bool = False) -> None:
        """Try again for one receipt.

        For an email-copy receipt: fetch the supplier's own document. For one
        that failed to parse: run it through the whole pipeline again — the
        supplier rule may have been fixed since. Without this, a failure was
        permanent, because the message id was already recorded.

        `quiet` is for automatic retries: a success is announced, a failure
        is not — the receipt simply stays as it was.
        """
        from .browser import BrowserPool
        from .pipeline import ScanReport, _safe_stem, process_email, resolve_pdf

        record = self.db.get_receipt(receipt_id)
        if record is None:
            return
        vendor = record["vendor"] or record["watcher_id"]
        self._set_activity(
            busy=True, kind="retry", label=f"Fetching {vendor} receipt",
            started_at=_now(), log=[],
        )
        self.db.note_fetch_attempt(receipt_id, _now())

        watchers, _ = load_watchers_safe(self.config.watchers_dir)
        watcher = next((w for w in watchers if w.id == record["watcher_id"]), None)
        account = self.accounts.get(record["account"]) if record["account"] else None
        account = account or next(iter(self.accounts.list()), None)
        if watcher is None or account is None:
            if not quiet:
                self._finish("retry", False, "That supplier or account is no longer set up.")
            return

        def fail(message: str) -> None:
            log.info("retry of receipt %s: %s", receipt_id, message)
            if not quiet:
                self._finish("retry", False, message)

        try:
            client = account.client(self.config.credentials_file, self.config.scopes)
            message = client.fetch(record["gmail_message_id"], record["gmail_thread_id"] or "")
        except Exception as exc:
            return fail(f"Couldn't read that email from Gmail: {exc}")

        pool = BrowserPool(
            headless=self.config.headless,
            block_trackers=bool(self.config.pdf.get("block_trackers", True)),
        )
        try:
            if record["status"] == FAILED:
                self.db.delete_receipt(receipt_id)
                report = ScanReport()
                new_id = process_email(
                    self.config, self.db, watcher, message, pool, report, record["account"] or ""
                )
                if new_id:
                    self._finish("retry", True, f"{vendor} receipt read successfully.")
                else:
                    fail(f"Still couldn't read it. {' '.join(report.notes[-1:])}")
                return

            values = watcher.extract(message)
            out = self.config.pdf_dir / f"{_safe_stem(message.message_id)}.pdf"
            path, source, _ = resolve_pdf(self.config, pool, watcher, message, values, out)
        except Exception as exc:
            return fail(f"Couldn't fetch it: {exc}")
        finally:
            pool.close()

        self.db.update_pdf(receipt_id, str(path), source)
        if source == "rendered_email":
            fail(f"{vendor} still isn't offering the receipt — kept the email copy.")
        else:
            self._finish("retry", True, f"Got {vendor}'s own receipt.")
            if quiet:
                self.notify_about("filed", f"Got {vendor}'s own receipt for one that only had an email copy.")

    def _queue_automatic_retries(self) -> int:
        """Give missed supplier documents another chance, a few times.

        Suppliers' sites have bad hours — Trainline rate-limits, tokens are
        briefly unavailable — so a receipt that fell back to the email is
        retried automatically, at most every 12 hours and three times in all,
        rather than staying an email copy until someone notices.
        """
        cutoff = (datetime.now(timezone.utc) - AUTO_RETRY_GAP).isoformat(timespec="seconds")
        ids = self.db.retry_candidates(
            self._suppliers_with_better_documents(), AUTO_RETRY_LIMIT, cutoff
        )
        for receipt_id in ids:
            self.retry(receipt_id, quiet=True)
        return len(ids)

    # ---- accounts -------------------------------------------------------

    def check_accounts(self) -> bool:
        return self._enqueue("health", self._run_health)

    def _run_health(self) -> None:
        self._set_activity(busy=True, kind="health", label="Checking Gmail", started_at=_now())
        for account in self.accounts.list():
            state, detail = account.check(self.config.credentials_file, self.config.scopes)
            with self._lock:
                previous = self._health.get(account.email, Health()).state
                self._health[account.email] = Health(state, detail, _now())
            # Say so once, when it changes — otherwise a lapsed sign-in goes
            # unnoticed until someone opens the app and wonders why nothing
            # new has arrived.
            if previous in ("ok", "offline") and state in ("expired", "signed_out"):
                self.notify_about(
                    "problems",
                    f"Gmail access for {account.email} has lapsed. Open Receipt Bridge to reconnect.",
                )
        # Forget accounts that have since been removed.
        known = {a.email for a in self.accounts.list()}
        with self._lock:
            for email in list(self._health):
                if email not in known:
                    del self._health[email]

    def connect_account(self, scan_from: date | None = None, reconnect: str = "") -> bool:
        """Sign in to Google in the user's real browser.

        `scan_from`: how far back to look for receipts in this mailbox (asked
        before sign-in); its first scan starts there. `reconnect`: the address
        being signed in again, which Google pre-selects. Runs on its own thread,
        not the worker: sign-in waits on a person, for up to five minutes, and
        nothing else should queue behind that.
        """
        with self._lock:
            if self._connecting:
                return False
            self._connecting = True
        self._bump()

        def run() -> None:
            known = {a.email for a in self.accounts.list()}
            try:
                account = self.accounts.add_interactive(reconnect)
            except SignInCancelled:
                self._finish("connect", False, "Gmail sign-in cancelled.")
            except Exception as exc:
                self._finish("connect", False, f"Sign-in didn't complete: {exc}")
            else:
                again = account.email in known
                if scan_from and not again:
                    self.db.set_state(f"scan_from:{account.email}", scan_from.isoformat())
                if again and not reconnect:
                    # "Add account", but Google was given one already here
                    self._finish("connect", True, f"{account.email} was already connected, so it was "
                                 "signed in again. To add another, choose Use another account in Google.")
                else:
                    self._finish("connect", True, f"{'Reconnected' if again else 'Connected'} {account.email}")
                self.check_accounts()
                self.scan("connected")          # its receipts, from the date chosen
            finally:
                with self._lock:
                    self._connecting = False
                self._bump()

        threading.Thread(target=run, name="receipt-connect", daemon=True).start()
        return True

    def cancel_connect(self) -> bool:
        """Give up on a Gmail sign-in still waiting on the browser."""
        return self.accounts.cancel_interactive()

    def disconnect_account(self, email: str) -> bool:
        removed = self.accounts.remove(email)
        with self._lock:
            self._health.pop(email, None)
            for key in [k for k in self._email_cache if k[0] == email]:
                del self._email_cache[key]
        self._bump()
        return removed

    # ---- receipts -------------------------------------------------------

    def set_status(self, receipt_ids: list[int], status: str) -> None:
        if status not in (PENDING, IGNORED):
            raise ValueError(f"cannot set status to {status!r} directly")
        for receipt_id in receipt_ids:
            self.db.set_status(receipt_id, status)
        self._bump()

    def export(self, receipt_ids: list[int]) -> ExportResult:
        result = export_receipts(self.config, self.db, receipt_ids)
        self._bump()
        return result

    def receipts(self, status: str) -> list[dict[str, Any]]:
        if status not in (PENDING, EXPORTED, IGNORED, FAILED):
            raise ValueError(f"unknown status {status!r}")
        better = self._suppliers_with_better_documents()
        rows = self.db.list_receipts(status)
        if status == EXPORTED:                 # "Filed": exported folders and filed into FreeAgent
            rows = sorted(rows + self.db.list_receipts(FILED),
                          key=lambda r: (r["purchased_on"] or r["email_date"] or "", r["id"]), reverse=True)
        reference = self._freeagent_reference()
        names = {c["url"]: c["description"] for c in reference.get("categories", [])}
        registered = bool(reference.get("vat", {}).get("registered"))
        matches = self._matches(rows) if status == PENDING else {}
        today = datetime.now().date().isoformat()
        payments = (self._payments_by_url() if any(r["currency"] not in (None, "", "GBP") for r in rows) else {})
        out = []
        for row in rows:
            item = _receipt_json(row, better)
            m = matches.get(row["id"])
            item["in_pounds"] = self._in_pounds(row, m, payments)
            fa_category = self._freeagent_category(m)
            category = self._shown_category(row, m)
            item["category"] = category or ""
            item["category_name"] = names.get(category or "", "")
            # FreeAgent's own explanation already has this category
            item["category_from_freeagent"] = bool(fa_category and category == fa_category)
            item["freeagent_category"] = fa_category
            item["vat_treatment"] = self._vat_treatment(row)
            extra_vat = json.loads(row["extra_json"] or "{}") if row["extra_json"] else {}
            item["vat_choice"] = extra_vat.get("vat_choice") or "auto"
            item["vat_amount"] = extra_vat.get("vat_amount")
            try:
                item["filing"] = json.loads(row["freeagent_json"] or "null")
            except ValueError:
                item["filing"] = None
            overdue = self._overdue(row, m)
            item["native_gross"] = row["native_gross"]
            # when the photo was taken: "Use photo date" for a receipt with no date
            item["photo_taken"] = (row["photo_taken"] or "")[:10] or None
            item["rebill"] = self._rebill(row)
            item["auto_file"] = self._auto_link_on(row)
            item["bank_account"] = self._bank_account(row)
            pages = self._page_count(row)
            item["page_count"] = pages
            item["highlights"] = self._highlights(row, all_pages=bool(pages)) if (item.get("is_image") or pages) else []
            item["tidy"] = self._tidy_json(row)
            item["pinned_payment"] = row["transaction_url"]
            item["filed_today"] = bool(row["filed_at"] and self._local_day(row["filed_at"]) == today)
            if status == PENDING or row["status"] == FILED:
                item.update(review(row, m, self._context(row, names, registered, m), overdue=overdue))
                item["ai_guess"]["category"] = self._category_is_guess(row) and not fa_category
            item["match"] = None if m is None else {
                "status": m.status,
                "reason": m.reason,
                # waiting longer than the setting: no payment is coming by itself
                # (wrong amount, a different card, a refund): needs attention
                "overdue": overdue,
                "candidates": m.candidates,
                "transaction": None if m.transaction is None else {
                    "date": m.transaction["dated_on"],
                    "amount": m.transaction["amount"],
                    # statement imports read "ANTHROPIC//OTHER/": show the name part
                    "description": (m.transaction.get("description") or "").split("//")[0],
                    # already explained in FreeAgent: filing only attaches the receipt
                    # (a guess is replaced instead: service._replace_guess)
                    "explained": explained_for_good(m.transaction),
                },
            }
            out.append(item)
        return out

    @staticmethod
    def _page_count(row: Any) -> int:
        """Pages of a PDF receipt rendered as images (for highlights), or 0."""
        try:
            return int((json.loads(row["extra_json"] or "{}") if row["extra_json"] else {}).get("pages") or 0)
        except (ValueError, TypeError):
            return 0

    def page_image(self, receipt_id: int, page: int) -> Path | None:
        path = self.config.data_dir / "pages" / str(int(receipt_id)) / f"page-{int(page)}.jpg"
        return path if path.is_file() else None

    @staticmethod
    def _highlights(row: Any, all_pages: bool = False) -> list[dict[str, Any]]:
        """Boxes on the photo around what was read, from its current values."""
        from .highlights import locate
        try:
            layout = (json.loads(row["extra_json"] or "{}") if row["extra_json"] else {}).get("layout") or []
        except ValueError:
            return []
        if not layout:
            return []
        return [h for h in locate(layout, supplier=row["vendor"], total=row["total"], when=row["purchased_on"],
                                  vat_number=row["vat_number"], currency=row["currency"]) if all_pages or h["page"] == 0]

    def backfill_layouts(self) -> bool:
        """Photos read before positions were recorded: read their layout once
        (OCR only; their details stay exactly as they are)."""
        if not self._layout_candidates():
            return False
        return self._enqueue("layouts", self._run_backfill_layouts)

    def _layout_candidates(self) -> list[Any]:
        """Pending receipts with no recorded layout: photos read before
        positions were kept, and PDFs (emails, dropped files), whose pages
        are also rendered so the highlights can be drawn on them."""
        out = []
        for row in self.db.list_receipts(PENDING):
            extra = json.loads(row["extra_json"] or "{}") if row["extra_json"] else {}
            document = Path(row["pdf_path"]) if row["pdf_path"] else None
            if document and document.suffix.lower() == ".pdf":
                if "pages" not in extra and document.exists():
                    out.append(row)
            elif row["source"] == "photo" and row["original_path"]:
                if "layout" not in extra and Path(row["original_path"]).exists():
                    out.append(row)
        return out

    def backfill_tidy(self) -> bool:
        """Photos waiting to be filed that arrived before tidying existed:
        offer them a tidied copy. Only the picture (and where highlights
        sit) can change; supplier, total, date and the rest stay exactly as
        they are, including anything corrected by hand."""
        if not self._tidy_candidates():
            return False
        return self._enqueue("tidy", self._run_backfill_tidy)

    def _tidy_candidates(self) -> list[Any]:
        out = []
        for row in self.db.list_receipts(PENDING):
            if row["source"] != "photo" or not row["original_path"] or not row["pdf_path"]:
                continue
            extra = json.loads(row["extra_json"] or "{}") if row["extra_json"] else {}
            if "tidy" not in extra and Path(row["original_path"]).exists() \
                    and Path(row["pdf_path"]).suffix.lower() in IMAGE_TYPES:
                out.append(row)
        return out

    def _run_backfill_tidy(self) -> None:
        from .photo_inbox import tidy
        from .receipt_reader import ReaderError, read_file
        for row in self._tidy_candidates()[:50]:
            plain = Path(row["pdf_path"])
            try:
                reading = read_file(Path(row["original_path"]), self.config.data_dir,
                                    jpeg_out=plain, clean_prefix=plain.with_suffix(""))
            except ReaderError as exc:
                log.info("tidy for receipt %s: %s", row["id"], exc)
                reading, record = None, None
            else:
                reading, record = tidy(reading)
            fresh = self.db.get_receipt(row["id"])          # it may have changed meanwhile
            if fresh is None or fresh["status"] != PENDING:
                continue
            extra = json.loads(fresh["extra_json"] or "{}") if fresh["extra_json"] else {}
            # recorded even when nothing came of it, so it isn't tried again
            extra["tidy"] = record or {"used": False, "notes": ["Couldn't be tidied."]}
            changes: dict[str, Any] = {"extra_json": json.dumps(extra)}
            if record and record["used"]:
                extra["layout"] = record["tidied_layout"]
                changes = {"extra_json": json.dumps(extra), "pdf_path": record["tidied_path"]}
            self.db.update_receipt(row["id"], changes)
        self._bump()

    def _run_backfill_layouts(self) -> None:
        from .receipt_reader import ReaderError, read_file
        for row in self._layout_candidates()[:50]:
            document = Path(row["pdf_path"]) if row["pdf_path"] else None
            pdf = bool(document and document.suffix.lower() == ".pdf")
            pages_dir = self.config.data_dir / "pages" / str(row["id"])
            try:
                reading = (read_file(document, self.config.data_dir, pages_out=pages_dir) if pdf
                           else read_file(Path(row["original_path"]), self.config.data_dir))
            except ReaderError as exc:
                log.info("layout for receipt %s: %s", row["id"], exc)
                reading = None
            fresh = self.db.get_receipt(row["id"])          # it may have changed meanwhile
            extra = json.loads(fresh["extra_json"] or "{}") if fresh["extra_json"] else {}
            extra["layout"] = reading.layout if reading else []
            if pdf:
                extra["pages"] = len(reading.page_images) if reading else 0
            self.db.update_receipt(row["id"], {"extra_json": json.dumps(extra)})
        self._bump()

    @staticmethod
    def _local_day(stamp: str) -> str:
        try:
            return datetime.fromisoformat(stamp).astimezone().date().isoformat()
        except ValueError:
            return ""

    # ---- Statement (PLAN.md §11): one month of a bank account ---------------

    def statement(self, account: str | None, month: str | None, limit: int | None = None,
                  offset: int = 0, show: str = "all", search: str = "", order: str = "") -> dict[str, Any]:
        """Every payment in a month of the cached statement, and whether it
        has a receipt: filed, in Match, missing, or no receipt needed.
        `month="all"`: every month, newest first, a page of `limit` of them
        from `offset` (all when None). `month="YYYY-MM-DD..YYYY-MM-DD"`: the
        same, between those days (an accounting year). `show`: Bank Feed's
        pill, "todo" (needs approval), "done" or "all"; `shown` counts each
        across the whole period, and the page is cut from those shown.
        `search`: only payments matching it (_payment_matches), before
        anything is counted. `order`: "newest" or "oldest" first, Bank
        Feed's Date arrow; "" as before, a month oldest first, else newest."""
        chosen = self._freeagent_accounts()
        accounts = {a["url"]: a for a in self._freeagent_reference().get("bank_accounts", [])}
        account = account or (chosen[0] if chosen else None)
        if account is None:
            return {"account": None, "rows": [], "summary": {}}
        month = month or datetime.now().strftime("%Y-%m")
        # Outgoing payments only: money in (a client paying an invoice) never
        # needs a receipt, and listing it buried the payments that do.
        outgoing = [dict(t) for t in self.db.bank_transactions([account]) if float(t["amount"]) < 0]
        span = month.split("..") if ".." in month else None
        every = month == "all" or span is not None
        transactions = [t for t in outgoing
                        if (span and span[0] <= t["dated_on"][:10] <= span[1])
                        or (not span and (month == "all" or t["dated_on"].startswith(month)))]
        pending = self.db.list_receipts(PENDING)
        matches = self._matches(pending)
        in_match = {}
        for row in pending:
            m = matches.get(row["id"])
            if m is not None and m.transaction is not None:
                in_match[m.transaction["url"]] = (row, m)
        filed_by_app = {}
        for row in self.db.list_receipts(FILED):
            state = json.loads(row["freeagent_json"] or "{}") if row["freeagent_json"] else {}
            if state.get("transaction"):
                filed_by_app[state["transaction"]] = row

        if search.strip():
            transactions = [t for t in transactions if _payment_matches(
                t, search, (filed_by_app.get(t["url"]) or (in_match.get(t["url"]) or (None,))[0]))]
        # Every payment in the period is sorted first, so the pills count
        # them all and `show` filters before a page is cut, not after.
        sorted_as: dict[str, tuple[str, bool, str | None]] = {}
        for t in transactions:
            marked = self.db.get_state(f"no_receipt:{t['url']}")
            explanation = self._freeagent_explanation(t)
            approved = bool(explanation and explanation["approved"])
            if t["url"] not in filed_by_app and t["url"] in in_match:
                # paired in Match: FreeAgent's own receipt, copied in, counts too
                kind = "in_match"
            elif t["url"] not in filed_by_app and explanation and explanation["guess"] \
                    and (t.get("explanation_attachments") or 0) > 0:
                # FreeAgent attached a receipt itself (Smart Capture) and guessed
                # the rest, and it couldn't be copied into Match
                # (_copy_freeagent_receipts) or you took the copy away. Approve there.
                kind = "review"
            elif t["url"] in filed_by_app or (t.get("explanation_attachments") or 0) > 0:
                kind = "filed"
            elif marked:
                kind = "not_needed"
            elif approved:
                kind = "approved"           # approved in FreeAgent, no receipt: done
            else:
                kind = "missing"
            sorted_as[t["url"]] = (kind, approved, marked)
        counts = {"filed": 0, "review": 0, "in_match": 0, "missing": 0, "not_needed": 0, "approved": 0}
        for kind, _, _ in sorted_as.values():
            counts[kind] += 1
        # Bank Feed's pills (match.js stKind): done, or still needing approval
        done = {u for u, (kind, approved, _) in sorted_as.items()
                if kind in ("filed", "not_needed", "approved") or approved}
        shown = {"all": len(transactions), "done": len(done), "todo": len(transactions) - len(done)}
        if show == "done":
            transactions = [t for t in transactions if t["url"] in done]
        elif show == "todo":
            transactions = [t for t in transactions if t["url"] not in done]
        total_payments = len(transactions)
        order = order if order in ("newest", "oldest") else "newest" if every else "oldest"
        transactions.sort(key=lambda t: (t["dated_on"], t["url"]), reverse=order == "newest")
        if every:
            transactions = transactions[offset:offset + limit] if limit else transactions

        rows = []
        out_total = 0.0
        for t in transactions:
            amount = float(t["amount"])
            out_total += -amount
            kind, approved, marked = sorted_as[t["url"]]
            receipt = filed_by_app.get(t["url"]) if kind == "filed" else in_match[t["url"]][0] if kind == "in_match" else None
            suggestion = None
            if kind == "missing":
                suggestion = self.email_suggestion(t["url"]) or self._ignored_suggestion(t)
            rows.append({
                "url": t["url"], "date": t["dated_on"], "description": (t["description"] or "").split("//")[0],
                "amount": amount, "status": kind, "approved": approved,
                "detail": (marked or "") if kind == "not_needed" else "",
                "receipt": None if receipt is None else {"id": receipt["id"], "vendor": receipt["vendor"],
                                                         "date": receipt["purchased_on"],
                                                         # shown as Files shows it: a photo scaled, a PDF as its pages
                                                         "is_image": bool(receipt["pdf_path"]) and Path(receipt["pdf_path"]).suffix.lower() in IMAGE_TYPES,
                                                         "page_count": self._page_count(receipt),
                                                         "source": receipt["source"] if "source" in receipt.keys() else "gmail",
                                                         "tidy": self._tidy_json(receipt),
                                                         **(self._review_line(*in_match[t["url"]])
                                                            if kind == "in_match" else {})},
                "suggestion": suggestion,
                # a TfL fare with no receipt: "Make TfL receipt" (TfL sends none)
                "tfl": kind == "missing" and tfl.is_tfl(t["description"]) and not why_not_open(t),
                # no receipt, but FreeAgent won't take one through here: why
                "blocked": why_not_open(t) if kind == "missing" else None,
                # the payment's own FreeAgent settings, and FreeAgent's explanation if it has one
                "settings": self.payment_settings(t["url"]),
                "freeagent": {**(self._freeagent_explanation(t) or {}),
                              "explained": self._freeagent_explanation(t) is not None,
                              # you changed something that isn't in FreeAgent yet
                              "changes": self._explanation_changes(t, self.payment_settings(t["url"]))},
                "explained_here": json.loads(self.db.get_state(f"explained:{t['url']}") or "null"),
            })
        payments = counts["filed"] + counts["review"] + counts["in_match"] + counts["missing"] + counts["approved"]
        return {
            "account": account,
            "account_name": accounts.get(account, {}).get("name", ""),
            "month": month,
            "limit": limit if every else None,
            "offset": offset if every and limit else 0,
            "total_payments": total_payments,       # all of them shown by `show`, however many are on this page
            "show": show,
            "order": order,                         # newest or oldest first, as sorted
            "search": search.strip(),
            "shown": shown,                         # the pills: all, todo, done, in the whole period
            # Bank Feed's period menu: every month with payments, and every accounting year
            "periods": _periods([t["dated_on"][:10] for t in outgoing], self._freeagent_reference().get("year_end")),
            "last_sync": self.db.get_state("freeagent:last_sync"),
            "rows": rows,
            "summary": {**counts, "payments": payments, "with_receipt": counts["filed"] + counts["review"] + counts["in_match"],
                        "out": round(out_total, 2)},
        }

    # ---- a receipt in another currency, in pounds ----------------------

    def _payments_by_url(self) -> dict[str, dict[str, Any]]:
        """The cached bank payments, with their account's currency."""
        accounts = {a["url"]: a for a in self._freeagent_reference().get("bank_accounts", [])}
        return {t["url"]: {**dict(t), "currency": accounts.get(t["bank_account"], {}).get("currency", "GBP")}
                for t in self.db.bank_transactions(self._freeagent_accounts())}

    def _in_pounds(self, row: Any, match: Any, payments: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
        """A receipt in another currency, in pounds, for the ⓘ by its
        amount: FreeAgent's figure where it has one (the bank payment it's
        paired with or filed against, or the expense as FreeAgent converted
        it), the £ charged you entered, else HMRC's rate for its month.
        None for pounds, no total, or a month whose rates aren't here yet
        (they're fetched in the background)."""
        currency, total = row["currency"], row["total"]
        if not currency or currency == "GBP" or total is None:
            return None
        if row["native_gross"] is not None:
            return {"amount": round(float(row["native_gross"]), 2), "source": "charged"}
        filing = json.loads(row["freeagent_json"] or "{}") if row["freeagent_json"] else {}
        t = (match.transaction if match is not None and match.status == "matched" and match.transaction else None) \
            or payments.get(filing.get("transaction") or "")
        if t is not None and t.get("currency", "GBP") == "GBP":
            return {"amount": round(abs(float(t["amount"])), 2), "source": "bank", "date": t["dated_on"]}
        if filing.get("native_gross") is not None:
            return {"amount": round(float(filing["native_gross"]), 2), "source": "freeagent"}
        day = row["purchased_on"] or row["email_date"] or ""
        month = day[:7]
        if not re.fullmatch(r"\d{4}-\d{2}", month):
            return None
        rates = self._hmrc_rates(month)
        if rates is None:
            self._want_hmrc_rates(month)
            return None
        rate = rates.get(currency.upper())
        if not rate:
            return None                                   # HMRC doesn't list it
        return {"amount": round(float(total) / rate, 2), "source": "hmrc", "rate": rate, "month": month}

    def _hmrc_rates(self, month: str) -> dict[str, float] | None:
        try:
            found = json.loads(self.db.get_state(f"hmrc_rates:{month}") or "null")
        except ValueError:
            return None
        return found if isinstance(found, dict) else None

    def _want_hmrc_rates(self, month: str) -> None:
        """Fetch a month's rates on the worker (request handlers never call
        out): once, and again an hour after a failure. Months to come
        aren't published yet."""
        if month > datetime.now().strftime("%Y-%m"):
            return
        now = time.monotonic()
        with self._lock:
            if now - self._rates_tried.get(month, -HMRC_RATES_RETRY) < HMRC_RATES_RETRY:
                return
            self._rates_tried[month] = now
        self._enqueue(f"hmrc-rates:{month}", lambda: self._fetch_hmrc_rates(month))

    def _fetch_hmrc_rates(self, month: str) -> None:
        import csv
        import io

        try:
            response = requests.get(HMRC_RATES_URL.format(month=month), timeout=20)
            response.raise_for_status()
            rates: dict[str, float] = {}
            for line in csv.DictReader(io.StringIO(response.text)):
                code = (line.get("Currency Code") or "").strip().upper()
                try:
                    rate = float((line.get("Currency Units per £1") or "").replace(",", ""))
                except ValueError:
                    continue
                if re.fullmatch(r"[A-Z]{3}", code) and rate > 0:
                    rates.setdefault(code, rate)              # a currency used in several countries: one rate
        except (requests.RequestException, csv.Error) as exc:
            log.info("HMRC exchange rates for %s: %s", month, exc)
            return
        if rates:
            self.db.set_state(f"hmrc_rates:{month}", json.dumps(rates))
            self._bump()

    def _bank_feed_left(self) -> int:
        """Bank Feed's "Needs approval", in every period and chosen account:
        payments missing a receipt or paired with a file, and not approved
        in FreeAgent yet. The number on the Dock icon."""
        return sum(self.statement(account, "all", limit=1, show="todo").get("shown", {}).get("todo", 0)
                   for account in self._freeagent_accounts())

    def _review_line(self, row: Any, match: Any) -> dict[str, str]:
        """A paired receipt's group and reason, for its Statement line."""
        reference = self._freeagent_reference()
        names = {c["url"]: c["description"] for c in reference.get("categories", [])}
        registered = bool(reference.get("vat", {}).get("registered"))
        r = review(row, match, self._context(row, names, registered, match), overdue=self._overdue(row, match))
        return {"group": r["group"], "reason": r["reason"]}

    # ---- a payment's own FreeAgent settings (Statement) -------------------
    # Category, VAT and re-billing belong to the payment: set them on its
    # Statement line, then "No receipt needed" explains it in FreeAgent.

    PAYMENT_VAT_RATES = ("20.0", "5.0", "0.0")

    def payment_settings(self, transaction_url: str) -> dict[str, Any]:
        try:
            return json.loads(self.db.get_state(f"payment:{transaction_url}") or "{}")
        except ValueError:
            return {}

    def _user_categories(self) -> list[str]:
        """The categories a "Money paid to user" goes to: FreeAgent's
        accounts for its users, nominal codes 900 to 910 (Capital Account,
        Salary and Bonuses, Expense Account…). FreeAgent turns a money-out
        user payment away without one."""
        found = []
        for c in self._freeagent_reference().get("categories", []):
            code = str(c.get("nominal_code") or "").split("-")[0]
            if code.isdigit() and 900 <= int(code) <= 910:
                found.append(c["url"])
        return found

    def _default_user_category(self) -> str | None:
        """Capital Account (901): what FreeAgent itself explains a payment
        to a user as."""
        accounts = self._user_categories()
        return next((u for u in accounts if u.rstrip("/").endswith("/901")), accounts[0] if accounts else None)

    def set_payment_settings(self, transaction_url: str, changes: dict[str, Any]) -> dict[str, Any]:
        unknown = set(changes) - {"category", "vat_rate", "rebill", "paid_user"}
        if unknown:
            raise ValueError(f"can't change {sorted(unknown)}")
        settings = self.payment_settings(transaction_url)
        if changes.get("paid_user"):
            # "Money paid to user": the user, and one of their accounts as the
            # category (Capital Account unless you choose); no VAT or re-billing
            known = {u["url"] for u in self._freeagent_reference().get("users", [])}
            if changes["paid_user"] not in known:
                raise ValueError("unknown user")
            accounts = self._user_categories()
            category = changes.get("category") or (settings.get("category") if settings.get("category") in accounts
                                                   else None) or self._default_user_category()
            if category not in accounts:
                raise ValueError("FreeAgent has no account for payments to users")
            settings.update(paid_user=changes["paid_user"], category=category)
            settings.pop("vat_rate", None)
            settings.pop("rebill", None)
            changes = {k: v for k, v in changes.items() if k not in ("category", "vat_rate", "rebill")}
        elif "category" in changes:
            known = {c["url"] for c in self._freeagent_reference().get("categories", [])}
            if changes["category"] and changes["category"] not in known:
                raise ValueError("unknown category")
            settings["category"] = changes["category"] or None
            # a category instead: not money paid to a user (kept as None, so
            # one FreeAgent explained that way is changed back)
            settings["paid_user"] = None
        elif "paid_user" in changes:
            settings["paid_user"] = None
        if "vat_rate" in changes:
            if changes["vat_rate"] not in (None, "", *self.PAYMENT_VAT_RATES):
                raise ValueError("vat_rate must be 20.0, 5.0 or 0.0")
            settings["vat_rate"] = changes["vat_rate"] or None
        if "rebill" in changes:
            settings["rebill"] = self._valid_rebill(changes["rebill"])
        # a value set to nothing is kept: on a payment FreeAgent explained it
        # means "take that off" (stop re-billing), not "as it was"
        if settings:
            self.db.set_state(f"payment:{transaction_url}", json.dumps(settings))
        else:
            self.db.delete_state(f"payment:{transaction_url}")
        self._bump()
        return settings

    @staticmethod
    def _freeagent_explanation(t: dict[str, Any]) -> dict[str, Any] | None:
        """FreeAgent's own explanation of a payment, in the Statement's terms
        (VAT rate as "20.0"; markup as a percent), or None."""
        if not (t.get("explanation_url") and not t.get("unexplained_amount")):
            return None
        try:
            raw = json.loads(t.get("explanation_json") or "{}")
        except ValueError:
            raw = {}
        rate = raw.get("sales_tax_rate")
        rebill = None
        if raw.get("project"):
            # a project with no rebill_type is linked but not re-billed
            kind = raw.get("rebill_type") or "none"
            factor = raw.get("rebill_factor")
            if factor not in (None, ""):
                factor = round(float(factor) * 100, 2) if kind == "markup" else round(float(factor), 2)
            rebill = {"project": raw["project"], "type": kind, "factor": factor if kind in ("markup", "price") else None}
        return {"category": raw.get("category") or t.get("explanation_category"),
                # "Money paid to user": the user it was paid to
                "paid_user": raw.get("paid_user") or None,
                "vat_rate": f"{float(rate):.1f}" if rate not in (None, "") else None,
                "rebill": rebill,
                # what FreeAgent calls it (Smart Capture's reading of a receipt, say)
                "description": raw.get("description") or None,
                # approved in FreeAgent (not a guess waiting for review)
                "approved": raw.get("marked_for_review") is False,
                # a guess waiting for approval: filing replaces it (_replace_guess)
                "guess": raw.get("marked_for_review") is True}

    def _explanation_changes(self, t: dict[str, Any], settings: dict[str, Any]) -> dict[str, Any]:
        """What you changed on a payment FreeAgent explained, as FreeAgent fields."""
        from .filer import _apply_rebill
        fa = self._freeagent_explanation(t)
        if fa is None:
            return {}
        changes: dict[str, Any] = {}
        if settings.get("paid_user"):
            # to "Money paid to user": the user, and their account as the category
            if settings["paid_user"] != fa.get("paid_user"):
                changes["paid_user"] = settings["paid_user"]
            account = settings.get("category") or self._default_user_category()
            if account and account != fa["category"]:
                changes["category"] = account
            return changes
        if fa.get("paid_user") and "paid_user" in settings and settings.get("category"):
            changes["paid_user"] = None      # from "Money paid to user" to a category
        if settings.get("category") and settings["category"] != fa["category"]:
            changes["category"] = settings["category"]
        if settings.get("vat_rate") and settings["vat_rate"] != fa["vat_rate"]:
            changes["sales_tax_rate"] = settings["vat_rate"]
        if "rebill" in settings and settings["rebill"] != fa["rebill"]:
            fields: dict[str, Any] = {"project": None, "rebill_type": None, "rebill_factor": None}
            if settings["rebill"]:
                _apply_rebill([fields], settings["rebill"])
            changes.update(fields)
        return changes

    def update_payment_explanation(self, transaction_url: str) -> bool:
        return self._enqueue(f"file:{transaction_url}", lambda: self._run_update_payment_explanation(transaction_url))

    def _run_update_payment_explanation(self, transaction_url: str) -> None:
        from .filer import FilingError as _FilingError, update_existing_explanation
        t = next((dict(x) for x in self.db.bank_transactions(self._freeagent_accounts()) if x["url"] == transaction_url), None)
        if t is None or self._freeagent_explanation(t) is None:
            self._finish("file", False, "That payment isn't explained in FreeAgent any more: refresh")
            return
        changes = self._explanation_changes(t, self.payment_settings(transaction_url))
        if not changes:
            self._finish("file", True, "Nothing to change")
            return
        client = self._freeagent()
        if client is None or not client.connected:
            self._finish("file", False, "Connect FreeAgent first")
            return
        try:
            before = update_existing_explanation(client, transaction_url, t["explanation_url"], changes)
        except (_FilingError, FreeAgentError) as exc:
            self._finish("file", False, f"Not changed: {exc}")
            return
        self.db.set_state(f"explained:{transaction_url}", json.dumps(
            {"state": "updated", "url": t["explanation_url"], "before": before, "body": changes, "at": _now()}))
        self.db.delete_state(f"payment:{transaction_url}")       # FreeAgent now has them
        if changes.get("category"):
            # a linked receipt's category corrected: kept on it, and for its supplier from now on
            for row in self.db.list_receipts(FILED):
                state = json.loads(row["freeagent_json"] or "{}") if row["freeagent_json"] else {}
                if state.get("transaction") == transaction_url:
                    self.db.update_receipt(row["id"], {"category": changes["category"]})
                    if row["vendor"]:
                        self.db.set_state(f"category_for:{self._supplier_key(row['vendor'])}", changes["category"])
        self._finish("file", True, f"Updated FreeAgent's explanation of the {t['dated_on']} payment")
        self._run_freeagent_sync()

    def reset_payment_settings(self, transaction_url: str) -> None:
        self.db.delete_state(f"payment:{transaction_url}")
        self._bump()

    def _payment_explanation(self, t: dict[str, Any], settings: dict[str, Any],
                             reason: str | None) -> tuple[dict[str, Any], list[str]]:
        """The explanation "No receipt needed" would create, and what stops it."""
        from .filer import _apply_rebill
        description = (t.get("description") or "").split("//")[0].strip() or "Payment"
        if settings.get("paid_user"):
            # "Money paid to user" (money moved to your own account, say): the
            # user, and their account as the category, as FreeAgent does it
            account = settings.get("category") or self._default_user_category()
            return {"bank_transaction": t["url"], "dated_on": t["dated_on"],
                    "gross_value": f"{float(t['amount']):.2f}", "category": account,
                    "paid_user": settings["paid_user"], "description": description[:200]}, \
                [] if account else ["FreeAgent has no account for payments to users: sync FreeAgent"]
        problems = [] if settings.get("category") else ["Choose a category"]
        body: dict[str, Any] = {
            "bank_transaction": t["url"], "dated_on": t["dated_on"], "gross_value": f"{float(t['amount']):.2f}",
            "category": settings.get("category"),
            "description": f"{description} (no receipt{': ' + reason if reason else ''})"[:200],
        }
        if self._freeagent_reference().get("vat", {}).get("registered") and settings.get("vat_rate"):
            body["sales_tax_rate"] = settings["vat_rate"]
        problems += _apply_rebill([body], settings.get("rebill"))
        return body, problems

    # ---- approving and removing explanations ------------------------------

    def _cached_transaction(self, transaction_url: str) -> dict[str, Any] | None:
        return next((dict(x) for x in self.db.bank_transactions(self._freeagent_accounts())
                     if x["url"] == transaction_url), None)

    def approve_payment(self, transaction_url: str, receipt_id: int | None = None) -> bool:
        """"Approve": the payment explained and approved in FreeAgent, with
        its receipt attached when there is one."""
        return self._enqueue(f"file:{transaction_url}", lambda: self._run_approve(transaction_url, receipt_id))

    def _run_approve(self, transaction_url: str, receipt_id: int | None) -> None:
        t = self._cached_transaction(transaction_url)
        if t is None:
            self._finish("file", False, "That payment isn't in the statement any more")
            return
        fa = self._freeagent_explanation(t)
        if receipt_id is not None:
            row = self.db.get_receipt(receipt_id)
            if row is not None and row["status"] == FILED and fa and fa["guess"]:
                # linked to a guess before Link approved: take it off, then file it properly
                client = self._freeagent()
                if client is None or not client.connected:
                    self._finish("file", False, "Connect FreeAgent first")
                    return
                try:
                    self._note(unfile(client, self.db, receipt_id))
                except (FilingError, FreeAgentError) as exc:
                    self._finish("file", False, f"Not approved: {exc}")
                    return
                self._label_emails([receipt_id])
                self._run_freeagent_sync()
            self._run_file([receipt_id])      # replaces a guess (see _replace_guess)
            return
        if fa is None:
            self._run_explain_payment(transaction_url, None)
            return
        if not fa["guess"]:
            # already approved: Approve sends what you changed, if anything
            if self._explanation_changes(t, self.payment_settings(transaction_url)):
                self._run_update_payment_explanation(transaction_url)
            else:
                self._finish("file", True, "Already approved in FreeAgent")
            return
        self._set_activity(busy=True, kind="file", label="Approving in FreeAgent", started_at=_now(), log=[])
        client = self._freeagent()
        if client is None or not client.connected:
            self._finish("file", False, "Connect FreeAgent first")
            return
        from .filer import create_explanation, restore_body
        changes = self._explanation_changes(t, self.payment_settings(transaction_url))

        def make(guess: dict[str, Any]) -> str:
            body = {**restore_body(guess), **changes, "bank_transaction": transaction_url}
            if body.get("paid_user"):
                # "Money paid to user": none of the guess's VAT or re-billing
                body["category"] = body.get("category") or self._default_user_category()
                for k in ("sales_tax_rate", "second_sales_tax_rate", "sales_tax_status",
                          "project", "rebill_type", "rebill_factor"):
                    body.pop(k, None)
            body = {k: v for k, v in body.items() if v is not None}
            url = create_explanation(client, body)
            self.db.set_state(f"explained:{transaction_url}",
                              json.dumps({"state": "filed", "url": url, "body": body, "at": _now()}))
            self.db.set_state(f"no_receipt:{transaction_url}", "Approved without a receipt")
            return f"Approved the {t['dated_on']} payment in FreeAgent"

        try:
            line = self._replace_guess(client, t, make, with_receipt=False)
        except (FilingError, FreeAgentError) as exc:
            self._finish("file", False, f"Not approved: {exc}")
            return
        self.db.delete_state(f"payment:{transaction_url}")       # FreeAgent now has them
        self._finish("file", True, line)
        self._run_freeagent_sync()

    def _replace_guess(self, client: Any, t: dict[str, Any], make: Callable[[dict[str, Any]], str],
                       with_receipt: bool, copy: Any = None) -> str:
        """Approve a payment FreeAgent guessed. Its API can't approve one
        (`marked_for_review` is read only), and linking a receipt to a guess
        only attached it and left it waiting. So the guess is checked,
        removed, and `make(guess)` explains the payment again: FreeAgent
        doesn't mark the app's own explanations for approval. If `make`
        fails, the guess is put back. `copy`: the receipt FreeAgent had
        attached to the guess, brought into Match (_copy_freeagent_receipt);
        it goes with the guess, and back with it on a failure."""
        from .filer import (NOT_SPENDING, _attachment, _encoded, create_explanation, removable_explanation,
                            remove_explanation, restore_body)
        copied = None
        if copy is not None:
            extra = json.loads(copy["extra_json"] or "{}") if copy["extra_json"] else {}
            copied = extra.get("freeagent_attachments") or None
        guess = removable_explanation(client, t["url"], t["explanation_url"], copied=copied)
        if with_receipt and any(guess.get(k) for k in NOT_SPENDING):
            raise FilingError("FreeAgent explained this as a transfer or a payment of an invoice, not "
                              "spending. Approve it in FreeAgent.")
        # what's about to go, in case the app stops between the two steps
        self.db.set_state(f"replacing:{t['url']}", json.dumps({"guess": guess, "at": _now()}))
        remove_explanation(client, guess)
        try:
            line = make(guess)
        except (FilingError, FreeAgentError, OSError) as exc:
            try:
                url = create_explanation(client, restore_body(guess))
                put_back = "FreeAgent's explanation was put back."
                attachment = _attachment(copy)[0] if copied else None
                if attachment:
                    client.writes_allowed = True
                    try:
                        added = client.add_explanation_attachments(url, [_encoded(attachment)])
                    finally:
                        client.writes_allowed = False
                    # the copy now matches what FreeAgent has, for another try
                    extra = json.loads(copy["extra_json"] or "{}") if copy["extra_json"] else {}
                    extra["freeagent_attachments"] = [a.get("url") for a in added]
                    self.db.update_receipt(copy["id"], {"extra_json": json.dumps(extra)})
                    put_back = "FreeAgent's explanation and its receipt were put back."
            except FreeAgentError:
                put_back = "Putting FreeAgent's explanation back failed too: explain it in FreeAgent."
            raise FilingError(f"{exc}. {put_back}") from exc
        self.db.delete_state(f"replacing:{t['url']}")
        return line

    def remove_payment_explanation(self, transaction_url: str) -> bool:
        return self._enqueue(f"file:{transaction_url}", lambda: self._run_remove_explanation(transaction_url))

    def _run_remove_explanation(self, transaction_url: str) -> None:
        """"Remove explanation": FreeAgent's explanation of a payment deleted,
        so it's unexplained again. What it said is kept (removed:<url>)."""
        from .filer import removable_explanation, remove_explanation
        t = self._cached_transaction(transaction_url)
        if t is None or not t.get("explanation_url"):
            self._finish("file", False, "That payment has no explanation in FreeAgent")
            return
        client = self._freeagent()
        if client is None or not client.connected:
            self._finish("file", False, "Connect FreeAgent first")
            return
        try:
            current = removable_explanation(client, transaction_url, t["explanation_url"])
            self.db.set_state(f"removed:{transaction_url}", json.dumps({"explanation": current, "at": _now()}))
            remove_explanation(client, current)
        except (FilingError, FreeAgentError) as exc:
            self._finish("file", False, f"Not removed: {exc}")
            return
        for key in ("explained", "no_receipt", "payment"):
            self.db.delete_state(f"{key}:{transaction_url}")
        self._finish("file", True, f"Removed FreeAgent's explanation of the {t['dated_on']} payment")
        self._run_freeagent_sync()

    def explain_payment(self, transaction_url: str, reason: str | None) -> bool:
        return self._enqueue(f"file:{transaction_url}", lambda: self._run_explain_payment(transaction_url, reason))

    def _run_explain_payment(self, transaction_url: str, reason: str | None) -> None:
        from .filer import FilingError as _FilingError, explain_without_receipt
        t = next((dict(x) for x in self.db.bank_transactions(self._freeagent_accounts()) if x["url"] == transaction_url), None)
        if t is None:
            self._finish("file", False, "That payment isn't in the statement any more")
            return
        body, problems = self._payment_explanation(t, self.payment_settings(transaction_url), reason)
        if problems:
            self._finish("file", False, "; ".join(problems))
            return
        client = self._freeagent()
        if client is None or not client.connected:
            self._finish("file", False, "Connect FreeAgent first")
            return
        try:
            url = explain_without_receipt(client, transaction_url, body)
        except (_FilingError, FreeAgentError) as exc:
            self._finish("file", False, f"Not explained: {exc}")
            return
        self.db.set_state(f"explained:{transaction_url}", json.dumps({"state": "filed", "url": url, "body": body, "at": _now()}))
        self.db.set_state(f"no_receipt:{transaction_url}", (reason or "Explained without a receipt")[:80])
        self._finish("file", True, f"Explained the {t['dated_on']} payment in FreeAgent, no receipt")
        self._run_freeagent_sync()

    def unexplain_payment(self, transaction_url: str) -> bool:
        return self._enqueue(f"unfile:{transaction_url}", lambda: self._run_unexplain_payment(transaction_url))

    def _run_unexplain_payment(self, transaction_url: str) -> None:
        state = json.loads(self.db.get_state(f"explained:{transaction_url}") or "{}")
        if state.get("state") == "updated" and state.get("url"):
            # we changed FreeAgent's own explanation: put back what it had
            client = self._freeagent()
            if client is None or not client.connected:
                self._finish("unfile", False, "Connect FreeAgent first")
                return
            client.writes_allowed = True
            try:
                client.update_explanation(state["url"], state.get("before") or {})
            except FreeAgentError as exc:
                self._finish("unfile", False, f"Not undone: {exc}")
                return
            finally:
                client.writes_allowed = False
            self.db.delete_state(f"explained:{transaction_url}")
            self._finish("unfile", True, "Put FreeAgent's explanation back as it was")
            self._run_freeagent_sync()
            return
        if state.get("state") == "filed" and state.get("url"):
            client = self._freeagent()
            if client is None or not client.connected:
                self._finish("unfile", False, "Connect FreeAgent first")
                return
            client.writes_allowed = True
            try:
                client.delete(state["url"])
            except FreeAgentError as exc:
                if "(404)" not in str(exc):
                    self._finish("unfile", False, f"Not undone: {exc}")
                    return
            finally:
                client.writes_allowed = False
        self.db.delete_state(f"explained:{transaction_url}")
        self.db.delete_state(f"no_receipt:{transaction_url}")
        self._finish("unfile", True, "Removed the explanation from FreeAgent")
        self._run_freeagent_sync()

    def mark_no_receipt(self, transaction_url: str, reason: str | None) -> None:
        """"No receipt needed" on a statement line (a tax payment, a
        transfer), or None to undo."""
        if reason:
            self.db.set_state(f"no_receipt:{transaction_url}", str(reason)[:80])
        else:
            self.db.delete_state(f"no_receipt:{transaction_url}")
        self._bump()

    UPLOAD_TYPES = (".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".pdf")
    UPLOAD_MAX_BYTES = 30 * 1024 * 1024

    def upload_file(self, name: str, data: bytes, paid_by: str | None = "business") -> str:
        """A file dropped on the window: into the receipt inbox, read straight
        away like a phone photo. `paid_by` "business" / "personal" puts it in
        Bank/ or Expense/; anything else ("unsorted") in the inbox itself, so
        Files asks which."""
        suffix = Path(name or "").suffix.lower()
        if suffix not in self.UPLOAD_TYPES:
            raise ValueError("Only photos (JPEG, PNG, HEIC, WebP) and PDFs can be added")
        if not data:
            raise ValueError("That file is empty")
        if len(data) > self.UPLOAD_MAX_BYTES:
            raise ValueError("That file is over 30 MB")
        folder = self.photo_inbox / {"personal": "Expense", "business": "Bank"}.get(paid_by or "", "")
        folder.mkdir(parents=True, exist_ok=True)
        stem = "".join(ch for ch in Path(name).stem if ch.isalnum() or ch in " -_")[:60].strip() or "receipt"
        target = folder / f"{datetime.now():%Y-%m-%d %H%M%S} {stem}{suffix}"
        partial = target.with_name("." + target.name + ".part")
        partial.write_bytes(data)
        # written whole, so no need to wait for it to "settle" like a synced file
        settled = time.time() - 60
        os.utime(partial, (settled, settled))
        partial.rename(target)
        self.check_photos()
        self._bump()
        return str(target)

    def add_receipt_file(self, path: str, paid_by: str = "business") -> str:
        """Copy a chosen file into the receipt inbox ("Add photo" on a
        statement line); the inbox reads it like any other."""
        source = Path(path)
        if not source.is_file():
            raise ValueError("no such file")
        folder = self.photo_inbox / ("Expense" if paid_by == "personal" else "Bank")
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"{datetime.now():%Y-%m-%d %H%M%S} shared{source.suffix.lower()}"
        import shutil
        shutil.copy2(source, target)
        self._bump()
        return str(target)

    # ---- "Use that email" (PLAN.md §11): a receipt for a payment without one

    def _missing_payments(self, days: int = EMAIL_HINT_DAYS) -> list[dict[str, Any]]:
        """Payments out, in the chosen accounts, over the last `days`, with no
        receipt anywhere: not filed, not paired in Match, not marked "no
        receipt needed"."""
        chosen = self._freeagent_accounts()
        if not chosen:
            return []
        since = (datetime.now() - timedelta(days=days)).date().isoformat()
        pending = self.db.list_receipts(PENDING)
        paired = {m.transaction["url"] for m in self._matches(pending).values() if m.transaction is not None}
        filed = set()
        for row in self.db.list_receipts(FILED):
            state = json.loads(row["freeagent_json"] or "{}") if row["freeagent_json"] else {}
            if state.get("transaction"):
                filed.add(state["transaction"])
        accounts = {a["url"]: a for a in self._freeagent_reference().get("bank_accounts", [])}
        out = []
        for t in self.db.bank_transactions(chosen):
            t = dict(t)
            if (t["dated_on"] < since or float(t["amount"]) >= 0 or t["url"] in paired or t["url"] in filed
                    or (t.get("explanation_attachments") or 0) > 0
                    or self.db.get_state(f"no_receipt:{t['url']}")):
                continue
            t["currency"] = accounts.get(t["bank_account"], {}).get("currency", "GBP")
            out.append(t)
        return out

    def _ignored_suggestion(self, t: dict[str, Any]) -> dict[str, Any] | None:
        """A receipt you ignored with this payment's exact amount, near its date."""
        day = date.fromisoformat(t["dated_on"][:10])
        for row in self.db.list_receipts(IGNORED):
            if row["total"] is None or round(float(row["total"]), 2) != round(-float(t["amount"]), 2):
                continue
            when = row["purchased_on"] or row["email_date"]
            try:
                gap = (day - date.fromisoformat(when[:10])).days if when else 99
            except ValueError:
                continue
            if -2 <= gap <= 7:
                return {"kind": "ignored", "id": row["id"], "vendor": row["vendor"], "date": when[:10],
                        "label": f"You ignored a {row['vendor'] or 'receipt'} receipt for "
                                 f"{_money_text(row['total'], row['currency'])} on {_day_text(when)}."}
        return None

    def email_suggestion(self, transaction_url: str) -> dict[str, Any] | None:
        try:
            found = json.loads(self.db.get_state(f"email_hint:{transaction_url}") or "null")
        except ValueError:
            return None
        if not found or not found.get("message_id"):
            return None
        if self.db.get_state(f"email_ignored:{found['message_id']}"):
            return None                                  # you said it isn't a receipt (Emails → Ignore)
        return {"kind": "email", **found,
                "label": f"Found {_a_or_an(found['supplier'])} {found['supplier']} email for "
                         f"{_money_text(found['amount'], found.get('currency', 'GBP'))} on {_day_text(found['day'])}."}

    def find_emails(self) -> bool:
        """Look in Gmail for receipts for payments that have none (queued)."""
        if not self.accounts.list() or not self._freeagent_accounts():
            return False
        return self._enqueue("email-hints", self._run_find_emails)

    def _run_find_emails(self) -> None:
        from . import email_finder

        accounts = self.accounts.list()
        today = datetime.now().date()
        searched = found = 0
        for t in sorted(self._missing_payments(), key=lambda t: t["dated_on"], reverse=True):
            key = f"email_hint:{t['url']}"
            previous = json.loads(self.db.get_state(key) or "{}") if self.db.get_state(key) else {}
            if previous.get("message_id"):
                continue
            # one look a day, while an email might still turn up
            age = (today - date.fromisoformat(t["dated_on"][:10])).days
            if previous.get("checked") == today.isoformat() or (previous and age > EMAIL_HINT_RECHECK_DAYS):
                continue
            if searched >= EMAIL_HINT_SEARCHES:
                break
            searched += 1
            hits = []
            for account in accounts:
                try:
                    client = account.client(self.config.credentials_file, self.config.scopes)
                    for stub in client.search(email_finder.query(float(t["amount"]), t["dated_on"]), max_results=5):
                        if self.db.has_message(stub["id"]) and not self._is_ignored_message(stub["id"]):
                            continue                  # already a receipt (in Match, Filed…)
                        message = client.fetch(stub["id"], stub.get("threadId", ""))
                        hit = email_finder.judge(message, float(t["amount"]), account.email, t["currency"])
                        if hit:
                            hits.append(hit)
                except Exception as exc:              # one account's trouble isn't the others'
                    log.info("email search in %s: %s", account.email, exc)
            chosen = email_finder.best(hits, t["dated_on"])
            if chosen:
                found += 1
                self.db.set_state(key, json.dumps({**chosen.as_dict(), "currency": t["currency"]}))
            else:
                self.db.set_state(key, json.dumps({"checked": today.isoformat()}))
        if searched:
            log.info("email search: %d payment(s) looked for, %d email(s) found", searched, found)
        if found:
            self._bump()

    def _payment_for_email(self, message: Any, account: str) -> dict[str, Any] | None:
        """The bank payment this email is likely the receipt for, as Bank
        Feed finds an email for a payment, the other way round: a payment
        with no receipt yet, in the days around the email, whose amount the
        email shows. A payment Bank Feed already found this email for comes
        first; then an amount shown as the total, then the nearest date.
        With its category and project, as Bank Feed would show them."""
        from . import email_finder

        if message.date is None:
            return None
        day = message.date.date()
        hits = []
        for t in self._missing_payments():
            if why_not_open(t):
                continue                                  # can't take a receipt here
            paid = date.fromisoformat(t["dated_on"][:10])
            # the email up to a week before the payment settles, or a couple of days after
            if not -email_finder.DAYS_BEFORE <= (day - paid).days <= email_finder.DAYS_AFTER:
                continue
            hint = self.email_suggestion(t["url"]) or {}
            found = email_finder.judge(message, float(t["amount"]), account, t["currency"])
            if found or hint.get("message_id") == message.message_id:
                hits.append((hint.get("message_id") != message.message_id, not (found and found.as_total),
                             abs((day - paid).days), t["dated_on"], t))
        if not hits:
            return None
        t = min(hits, key=lambda h: h[:4])[4]
        settings = self.payment_settings(t["url"])
        own = self._freeagent_explanation(t) or {}        # what FreeAgent explained it as already
        rebill = settings.get("rebill") or own.get("rebill") or {}
        return {"url": t["url"], "description": t.get("description") or "", "date": t["dated_on"],
                "amount": float(t["amount"]), "category": settings.get("category") or own.get("category"),
                "project": rebill.get("project")}

    def _is_ignored_message(self, message_id: str) -> bool:
        with self.db.connect() as conn:
            row = conn.execute("SELECT status FROM receipts WHERE gmail_message_id = ?", (message_id,)).fetchone()
        return bool(row and row["status"] == IGNORED)

    def use_suggestion(self, transaction_url: str) -> bool:
        """"Use that email" / "Use that receipt" on a Statement line."""
        return self._enqueue(f"use-email:{transaction_url}", lambda: self._run_use_suggestion(transaction_url))

    def _run_use_suggestion(self, url: str) -> None:
        t = next((dict(t) for t in self.db.bank_transactions(self._freeagent_accounts()) if t["url"] == url), None)
        if t is None:
            self._finish("use-email", False, "That payment is no longer in the statement.")
            return
        ignored = self._ignored_suggestion(t)
        hint = self.email_suggestion(url)
        if hint and self._is_ignored_message(hint["message_id"]):
            with self.db.connect() as conn:
                row = conn.execute("SELECT id FROM receipts WHERE gmail_message_id = ?",
                                   (hint["message_id"],)).fetchone()
            ignored = {"id": row["id"]} if row else ignored
            hint = None
        if ignored and not hint:
            self.db.set_status(ignored["id"], PENDING)
            self.db.update_receipt(ignored["id"], {"transaction_url": url})
            self._finish("use-email", True, "The receipt is back in Match, paired with this payment.")
            return
        if not hint:
            self._finish("use-email", False, "No email found for this payment.")
            return
        self._set_activity(busy=True, kind="retry", label=f"Fetching the {hint['supplier']} email",
                           started_at=_now(), log=[])
        account = self.accounts.get(hint["account"])
        if account is None:
            self._finish("use-email", False, f"{hint['account']} is no longer connected.")
            return
        try:
            client = account.client(self.config.credentials_file, self.config.scopes)
            message = client.fetch(hint["message_id"], hint.get("thread_id", ""))
            path, source = self._email_document(message, hint)
        except Exception as exc:
            log.exception("use email")
            self._finish("use-email", False, f"Couldn't fetch that email: {exc}")
            return
        receipt_id = self.db.insert_receipt({
            "watcher_id": "email", "account": account.email,
            "gmail_message_id": message.message_id, "gmail_thread_id": message.thread_id,
            "vendor": hint["supplier"], "purchased_on": hint["day"] or t["dated_on"],
            "total": hint["amount"], "currency": hint.get("currency", "GBP"),
            "subject": message.subject, "email_date": message.date_iso,
            "pdf_path": str(path), "pdf_source": source,
            "filename": f"{hint['day']} {hint['supplier']} {hint.get('currency', 'GBP')}{hint['amount']:.2f}.pdf",
            "transaction_url": url, "status": PENDING,
            "extra_json": {"found_for_payment": url, "supplier_source": "sender"},
        })
        self.db.delete_state(f"email_hint:{url}")
        if receipt_id:
            self._finish("use-email", True, f"Added the {hint['supplier']} email to Match, paired with this payment.")
        else:
            self._finish("use-email", False, "That email is already a receipt.")

    # ---- TfL: a receipt made from the bank payment ------------------------
    #
    # TfL sends no receipt for contactless travel, so "Make TfL receipt" on a
    # Statement line (or, with the setting on, every TfL payment as it
    # arrives) prints one from the payment itself (app/tfl.py) and puts it in
    # Match, paired with that payment.

    @property
    def tfl_receipts(self) -> bool:
        """Settings → FreeAgent → "Generate travel records automatically"."""
        return self.db.get_state("pref:tfl_receipts") == "1"

    def set_tfl_receipts(self, enabled: bool) -> None:
        self.db.set_state("pref:tfl_receipts", "1" if enabled else "0")
        self._bump()
        if enabled:
            self.make_tfl_receipts()

    @property
    def tfl_journey(self) -> dict[str, Any]:
        """Settings → "Usual journey": put on receipts made by themselves,
        and offered when you make one."""
        usual: dict[str, Any] = {key: self.db.get_state(f"pref:tfl_{key}") or "" for key in ("from", "to", "reason")}
        usual["return"] = self.db.get_state("pref:tfl_return") == "1"
        return usual

    def set_tfl_journey(self, start: str | None = None, end: str | None = None, reason: str | None = None,
                        there_and_back: bool | None = None) -> None:
        if there_and_back is not None:
            self.db.set_state("pref:tfl_return", "1" if there_and_back else "0")
        for key, value in (("from", start), ("to", end), ("reason", reason)):
            if value is None:
                continue
            key, value = f"pref:tfl_{key}", tfl.place(value, tfl.FIELD_LENGTH[key])
            if value:
                self.db.set_state(key, value)
            else:
                self.db.delete_state(key)
        self._bump()

    def make_tfl_receipt(self, transaction_url: str, journey: dict[str, str] | None = None,
                         link: bool = False) -> bool:
        """"Make TfL receipt" on one Statement line (queued; read `outcome`).
        `journey`: {from, to, date, reason, return} to show on it (blank: none); None: the usual one.
        `link`: then link it, as Approve does (the dialog: you've seen the record)."""
        return self._enqueue(f"tfl:{transaction_url}",
                             lambda: self._run_make_tfl_receipts([transaction_url], journey, link))

    def tfl_preview(self, transaction_url: str, journey: dict[str, Any] | None = None) -> bytes:
        """The travel record "Make TfL receipt" would make for this payment,
        printed now, for the preview beside its fields. Nothing is kept."""
        from .browser import BrowserPool

        t = next((dict(t) for t in self.db.bank_transactions(self._freeagent_accounts())
                  if t["url"] == transaction_url), None)
        if t is None:
            raise ValueError("That payment is no longer in the statement.")
        reference = self._freeagent_reference()
        accounts = {a["url"]: a for a in reference.get("bank_accounts", [])}
        t["currency"] = accounts.get(t["bank_account"], {}).get("currency", "GBP")
        out = self.config.pdf_dir / "previews" / f"tfl-preview-{secrets.token_hex(6)}.pdf"
        pool = BrowserPool(headless=self.config.headless)
        try:
            tfl.render(pool, t, out, accounts.get(t["bank_account"], {}).get("name", ""), self.config.pdf,
                       company=(reference.get("vat") or {}).get("company") or "", journey=tfl.journey(journey))
            return out.read_bytes()
        finally:
            pool.close()
            out.unlink(missing_ok=True)

    def make_tfl_receipts(self) -> bool:
        """One for every TfL payment with no receipt (queued, quietly)."""
        return self._enqueue("tfl-receipts", lambda: self._run_make_tfl_receipts(None))

    def _run_make_tfl_receipts(self, urls: list[str] | None, journey: dict[str, str] | None = None,
                               link: bool = False) -> None:
        """`urls`: the payments asked for, each reported; None: every TfL
        payment still missing its receipt, reported only when some were made.
        `journey`: where, when and why you travelled ({from, to, date, reason, return}); None:
        the usual journey (Settings)."""
        journey = tfl.journey(journey if journey is not None else self.tfl_journey)
        # asked for: any payment in the statement; by itself: the last weeks, as Gmail is searched
        payments = {t["url"]: t for t in self._missing_payments(days=FREEAGENT_HISTORY_DAYS if urls else EMAIL_HINT_DAYS)}
        if urls is None:
            chosen = [t for t in payments.values() if tfl.is_tfl(t["description"]) and not why_not_open(t)]
        else:
            chosen = [payments[u] for u in urls if u in payments]
            if not chosen:
                self._finish("tfl", False, "That payment already has a receipt, or is no longer in the statement.")
                return
            blocked = why_not_open(chosen[0])
            if blocked:
                self._finish("tfl", False, f"Can't add a receipt to it: {blocked}.")
                return
        if not chosen:
            return
        self._set_activity(busy=True, kind="tfl", label="Generating travel records", started_at=_now(), log=[])
        from .browser import BrowserPool

        accounts = {a["url"]: a for a in self._freeagent_reference().get("bank_accounts", [])}
        made: list[int] = []
        pool = BrowserPool(headless=self.config.headless)
        try:
            for t in sorted(chosen, key=lambda t: t["dated_on"]):
                receipt_id = self._make_tfl_receipt(pool, t, accounts.get(t["bank_account"], {}).get("name", ""),
                                                    asked=urls is not None, journey=journey)
                if receipt_id:
                    made.append(receipt_id)
        except Exception as exc:
            log.exception("TfL receipt")
            self._finish("tfl", False, f"Couldn't generate the travel record: {exc}")
            return
        finally:
            pool.close()
        if made and link and urls is not None:
            if self._freeagent_connected():
                self._run_file(made)                 # as Approve: its own outcome says how it went
            else:
                self._finish("tfl", False, "Generated the travel record, but FreeAgent isn't connected to link it: "
                             "it's in Match, paired with this payment.")
        elif made:
            self._finish("tfl", True, "Generated the travel record and put it in Match, paired with this payment."
                         if urls is not None else f"Generated {len(made)} travel record{'s' if len(made) > 1 else ''} for Match.")
        elif urls is not None:
            self._finish("tfl", False, "That payment already has a travel record.")

    def _make_tfl_receipt(self, pool: Any, t: dict[str, Any], account_name: str, asked: bool = False,
                          journey: dict[str, str] | None = None) -> int:
        """Print the receipt for one payment and stage it. Its id, or 0 when
        it has one already. One made before and since removed from the
        payment, ignored or deleted: by itself, left alone (you didn't want
        it); `asked` ("Make TfL receipt"), replaced by a new one."""
        from .pipeline import _safe_stem

        source_id = f"tfl:{t['url']}"
        with self.db.connect() as conn:
            before = conn.execute("SELECT id, status, transaction_url FROM receipts WHERE source_id = ?",
                                  (source_id,)).fetchone()
        if before is not None:
            if not asked or before["status"] in (FILED, EXPORTED) or (
                    before["status"] == PENDING and before["transaction_url"] == t["url"]):
                return 0
            # the old one goes, as Delete does, and gives up its place
            self._delete_receipt(before["id"])
            self.db.update_receipt(before["id"], {"source_id": f"{source_id}#replaced-{before['id']}"})
        day = t["dated_on"][:10]
        amount = round(-float(t["amount"]), 2)
        out = self.config.pdf_dir / f"tfl-{_safe_stem(t['url'].rstrip('/').rsplit('/', 1)[-1])}.pdf"
        company = (self._freeagent_reference().get("vat") or {}).get("company") or ""
        tfl.render(pool, t, out, account_name, self.config.pdf, company=company, journey=journey)
        travel = next((c["url"] for c in self._freeagent_reference().get("categories", [])
                       if c.get("description", "").strip().lower() == tfl.CATEGORY.lower()), None)
        remembered = self.db.get_state(f"category_for:{self._supplier_key(tfl.SUPPLIER)}")
        return self.db.insert_receipt({
            "watcher_id": "tfl", "source": "tfl", "source_id": source_id,
            "vendor": tfl.SUPPLIER, "purchased_on": day, "total": amount, "currency": t.get("currency") or "GBP",
            "vat": 0.0, "description": tfl.describe(journey), "paid_by": "business",
            "category": None if remembered else travel,
            "pdf_path": str(out), "pdf_source": "generated",
            "filename": f"{day} {tfl.SUPPLIER} {t.get('currency') or 'GBP'}{amount:.2f}.pdf",
            "transaction_url": t["url"], "status": PENDING,
            # fares are zero-rated: 0% VAT, not "none shown"
            "extra_json": {"made_for_payment": t["url"], "vat_choice": "0.0",
                           **({"journey": journey} if journey else {})},
        })

    # ---- receipts FreeAgent attached itself --------------------------------
    # One uploaded on FreeAgent's website or caught by its Smart Capture sits
    # on a guess waiting for approval. A copy comes into Match, paired with
    # its payment, to be checked and approved here like any other receipt;
    # approving replaces the guess (_replace_guess) with the copy attached.

    @staticmethod
    def _is_freeagent_copy(row: Any, transaction_url: str | None) -> bool:
        return bool(transaction_url) and row["source"] == "freeagent" \
            and row["source_id"] == f"freeagent:{transaction_url}" and row["transaction_url"] == transaction_url

    def _copy_freeagent_receipts(self, client: FreeAgent) -> int:
        """Each payment whose guess carries a receipt FreeAgent attached, once:
        a copy you removed, ignored or deleted isn't made again. One that
        couldn't be copied (several receipts, a file FreeAgent can't take
        back) stays "Approve in FreeAgent"."""
        filed = set()
        for row in self.db.list_receipts(FILED):
            state = json.loads(row["freeagent_json"] or "{}") if row["freeagent_json"] else {}
            if state.get("transaction"):
                filed.add(state["transaction"])
        accounts = {a["url"]: a for a in self._freeagent_reference().get("bank_accounts", [])}
        made = 0
        for t in self.db.bank_transactions(self._freeagent_accounts()):
            t = dict(t)
            guess = (self._freeagent_explanation(t) or {}).get("guess")
            if (float(t["amount"]) >= 0 or not guess or t.get("explanation_attachments") != 1
                    or t.get("explanation_locked") or t["url"] in filed
                    or self.db.has_source(f"freeagent:{t['url']}")
                    or self.db.get_state(f"freeagent_copy_skipped:{t['url']}") == (t.get("updated_at") or "")):
                continue
            currency = accounts.get(t["bank_account"], {}).get("currency", "GBP")
            try:
                copied = self._copy_freeagent_receipt(client, t, currency)
                made += bool(copied)
                if not copied:                           # not asked again until the payment changes
                    self.db.set_state(f"freeagent_copy_skipped:{t['url']}", t.get("updated_at") or "")
            except (FreeAgentError, requests.RequestException, OSError, KeyError, ValueError) as exc:
                log.info("FreeAgent's receipt on %s not copied: %s", t["url"], exc)
        if made:
            self._note(f"FreeAgent: {made} receipt{'s' if made > 1 else ''} attached there brought into Match")
        return made

    def _copy_freeagent_receipt(self, client: FreeAgent, t: dict[str, Any], currency: str) -> int:
        """Download the receipt on one guess and stage it. Its id, or 0."""
        from .filer import CONTENT_TYPES, FIXED_RATES
        from .pipeline import _safe_stem

        explanations = [e for e in client.get_url(t["url"])["bank_transaction"].get("bank_transaction_explanations")
                        or [] if isinstance(e, dict)]
        if len(explanations) != 1 or explanations[0].get("marked_for_review") is not True:
            return 0                                     # changed since the last read
        e = explanations[0]
        found = list(e.get("attachments") or []) + ([e["attachment"]] if e.get("attachment") else [])
        if len(found) != 1:
            return 0
        attachment = found[0] if isinstance(found[0], dict) else {"url": str(found[0])}
        if not attachment.get("content_src"):
            attachment = client.get_url(attachment["url"])["attachment"]
        name = attachment.get("file_name") or ""
        suffix = Path(name).suffix.lower() or next(
            (s for s, kind in CONTENT_TYPES.items() if kind == attachment.get("content_type")), "")
        if suffix not in CONTENT_TYPES:
            return 0                                     # it couldn't go back on the payment
        data = client.download(attachment["content_src"])
        # approving replaces FreeAgent's receipt with this copy: only a real document
        if not data.startswith((b"%PDF", b"\xff\xd8\xff", b"\x89PNG", b"GIF8")):
            return 0
        out = self.config.pdf_dir / f"freeagent-{_safe_stem(t['url'].rstrip('/').rsplit('/', 1)[-1])}{suffix}"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
        day = t["dated_on"][:10]
        amount = round(-float(t["amount"]), 2)
        supplier = ((e.get("description") or t["description"] or "").split("//")[0].strip() or "Receipt")[:80]
        rate = e.get("sales_tax_rate")
        rate = f"{float(rate):.1f}" if rate not in (None, "") else None
        vat = e.get("sales_tax_value")
        extra: dict[str, Any] = {"made_for_payment": t["url"], "freeagent_attachments": [attachment["url"]]}
        if rate in FIXED_RATES:
            extra["vat_choice"] = rate                   # FreeAgent's guess, until you change it
        return self.db.insert_receipt({
            "watcher_id": "freeagent", "source": "freeagent", "source_id": f"freeagent:{t['url']}",
            "vendor": supplier, "purchased_on": day, "total": amount, "currency": currency,
            "vat": abs(float(vat)) if vat not in (None, "") else None, "paid_by": "business",
            "pdf_path": str(out), "pdf_source": "freeagent",
            "filename": name or f"{day} {supplier}{suffix}",
            "transaction_url": t["url"], "status": PENDING, "extra_json": extra,
        })

    def _email_document(self, message: Any, hint: dict[str, Any], document: str = "") -> tuple[Path, str]:
        """What becomes the receipt. `document`: "email" (the email printed),
        "att:N" (that attachment, a PDF or a picture), "supplier" (the
        supplier's own receipt, downloaded), or "" for the email's own PDF if
        it has one, else the email printed."""
        from .browser import BrowserPool
        from .pdf import render_email_to_pdf
        from .pipeline import _safe_stem

        out = self.config.pdf_dir / f"{_safe_stem(message.message_id)}.pdf"
        out.parent.mkdir(parents=True, exist_ok=True)
        if document == "supplier":
            fetched, source = self._supplier_receipt(message, SUPPLIER_RECEIPT_ADD_WAIT)
            with self._lock:
                self._fetched.pop(message.message_id, None)
            shutil.move(fetched, out)
            return out, source
        if document.startswith("att:"):
            found = _receipt_attachment(message, document)
            if found is None:
                raise ValueError("That attachment can't be a receipt (a PDF or a picture only).")
            attachment, suffix = found
            out = out.with_suffix(suffix)
            out.write_bytes(attachment["data"])
            return out, "attachment"
        attached = [a for a in message.pdf_attachments() if a.get("data")]
        if attached and document != "email":
            out.write_bytes(attached[0]["data"])
            return out, "attachment"
        import html as html_lib
        body = message.html_with_images() or f"<pre>{html_lib.escape(message.plain or '')}</pre>"
        pool = BrowserPool(headless=self.config.headless,
                           block_trackers=bool(self.config.pdf.get("block_trackers", True)))
        try:
            render_email_to_pdf(pool, body, {"vendor": hint["supplier"], "total": hint["amount"],
                                             "purchased_on": hint["day"]}, out, self.config.pdf)
        finally:
            pool.close()
        return out, "rendered_email"

    # ---- the Emails view: any one email into Files ------------------------
    #
    # Unlike the rest of the UI these talk to Gmail while you wait, like the
    # supplier search: you're looking through your mail, so there is nothing
    # to show until Gmail answers. Each request has its own client (they
    # aren't safe across threads) and gives up after REQUEST_TIMEOUT.

    def _mail_client(self, account: str = "") -> tuple[Any, Any]:
        chosen = self.accounts.get(account) if account else None
        chosen = chosen or next(iter(self.accounts.list()), None)
        if chosen is None:
            raise ValueError("Connect a Gmail account first.")
        return chosen, chosen.client(self.config.credentials_file, self.config.scopes)

    def list_emails(self, account: str = "", search: str = "", receipts_only: bool = False,
                    page_token: str = "") -> dict[str, Any]:
        """One page of the mailbox, newest first, each email judged for how
        much it looks like a receipt."""
        from . import email_inbox

        chosen, client = self._mail_client(account)
        query = email_inbox.list_query(search, receipts_only)
        rows: list[dict[str, Any]] = []
        next_token, pages = page_token, 0
        while True:
            stubs, next_token = client.search_page(query, next_token, EMAIL_PAGE)
            page = [email_inbox.list_row(h, chosen.email) for h in client.headers([s["id"] for s in stubs])] \
                if stubs else []
            if receipts_only:
                # Gmail's word search finds "receipt" in "receipt-bridge" and
                # anywhere in a body: only what the app also judges a receipt
                page = [r for r in page if r["receipt"]]
            rows += page
            pages += 1
            # a thinned-out page reads on, so the list isn't nearly empty
            if not receipts_only or not next_token or len(rows) >= EMAIL_PAGE // 2 or pages >= EMAIL_RECEIPT_PAGES:
                break
        known = self.emails_in_files([r["id"] for r in rows])
        ignored = self.ignored_emails()
        rules = self._email_rules(chosen.email)
        for row in rows:
            row["in_files"] = known.get(row["id"])
            row["ignored"] = row["id"] in ignored          # "Ignore": flagged as a receipt, but it isn't one
            row["rule"] = _rule_for_email(row, rules)
        return {"account": chosen.email, "emails": rows, "next": next_token}

    def email_rules(self, account: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
        """The Emails list asking again, after a scan, which of its lines a
        rule will still collect."""
        rules = self._email_rules(account)
        return {str(r.get("id")): _rule_for_email(r, rules) for r in rows}

    def _email_rules(self, account: str) -> list[tuple[Any, str, str]]:
        """The supplier rules that collect email by themselves, each with the
        first day its scan reaches (the date chosen when the account was
        connected, else the rule's first look back from today) and the day
        it last scanned."""
        from .pipeline import _parse_iso

        watchers, _ = load_watchers_safe(self.config.watchers_dir)
        scan_from = _parse_iso(self.db.get_state(f"scan_from:{account}"))
        return [(w, (scan_from or date.today() - timedelta(days=w.lookback_days or self.config.initial_lookback_days))
                 .isoformat(), str(self.db.get_state(f"last_scan:{account}:{w.id}") or "")[:10])
                for w in watchers if not (w.path and w.path.name.startswith("_"))]      # "_name.yaml": a template

    def ignored_emails(self) -> set[str]:
        return {key.split(":", 1)[1] for key in self.db.list_state("email_ignored:")}

    def ignore_emails(self, message_ids: list[str], ignored: bool = True) -> None:
        for message_id in message_ids:
            if ignored:
                self.db.set_state(f"email_ignored:{message_id}", _now())
            else:
                self.db.delete_state(f"email_ignored:{message_id}")
        self._bump()

    def supplier_names(self, limit: int = 500) -> list[str]:
        """Suppliers you've had before, most used first, for the supplier box
        to suggest. Spelled as most recently written; local only."""
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT vendor, COUNT(*) AS n, MAX(COALESCE(purchased_on, email_date, created_at)) AS last "
                "FROM receipts WHERE vendor IS NOT NULL AND TRIM(vendor) != '' AND status != 'deleted' "
                "GROUP BY vendor ORDER BY n DESC, last DESC").fetchall()
        # One suggestion per supplier: "Boot", "Boots" and "Boots Ltd" are one,
        # offered as the spelling you've used most, ranked by all of them
        groups: dict[str, dict[str, Any]] = {}
        for row in rows:
            name = " ".join(str(row["vendor"]).split())
            group = groups.setdefault(_supplier_key_for_names(name), {"spellings": [], "n": 0, "last": ""})
            group["n"] += row["n"]
            group["last"] = max(group["last"], row["last"] or "")
            # the spelling offered: the most used, then the latest, then one
            # without "Ltd", then the fuller ("Boots", not "Boot")
            bare = _LEGAL_WORDS.sub("", name).strip(" .,&")
            group["spellings"].append(((row["n"], row["last"] or "", bare == name, len(bare)), name))
        ranked = sorted(groups.values(), key=lambda g: (g["n"], g["last"]), reverse=True)
        return [max(g["spellings"])[1] for g in ranked][:limit]

    def emails_in_files(self, message_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Which of these emails are already receipts, and where they are.
        Local only: the list asks again after each change, without Gmail."""
        ids = [m for m in message_ids if m][:500]
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        with self.db.connect() as conn:
            rows = conn.execute(f"SELECT id, gmail_message_id, status, vendor FROM receipts "
                                f"WHERE gmail_message_id IN ({marks})", ids).fetchall()
        return {r["gmail_message_id"]: {"id": r["id"], "status": r["status"], "vendor": r["vendor"]}
                for r in rows}

    def _cached_email(self, account: Any, client: Any, message_id: str) -> Any:
        key = (account.email, message_id)
        with self._lock:
            cache = self._email_cache
            if key in cache:
                cache[key] = cache.pop(key)          # most recently used last
                return cache[key]
        message = client.fetch(message_id)
        with self._lock:
            cache[key] = message
            while len(cache) > EMAILS_CACHED:
                cache.pop(next(iter(cache)))
        return message

    def open_email(self, account: str, message_id: str) -> dict[str, Any]:
        """One whole email for the Emails view, with what it would become."""
        from email.utils import parseaddr

        from . import email_inbox

        chosen, client = self._mail_client(account)
        message = self._cached_email(chosen, client, message_id)
        display, address = parseaddr(message.sender or "")
        attachments = [{"filename": a.get("filename") or "attachment", "content_type": a.get("content_type", ""),
                        "size": a.get("size", 0),
                        # can be the receipt: "Receipt" in Convert to receipt offers it
                        "receipt": _receipt_attachment(message, f"att:{i}") is not None}
                       for i, a in enumerate(message.attachments)]
        return {
            "id": message_id,
            "thread_id": message.thread_id,
            "account": chosen.email,
            "subject": message.subject,
            "from_name": display or address,
            "from_address": address,
            "to": message.recipient,
            "date": message.date.isoformat() if message.date else "",
            "html": message.html_with_images(),
            "text": message.text,
            "attachments": attachments,
            "draft": (draft := email_inbox.draft(message)),
            # the category last used for its supplier, for an expense claimed from here
            "category": (self.db.get_state(f"category_for:{key}")
                         if (key := self._supplier_key(draft.get("supplier"))) else None),
            "in_files": self.emails_in_files([message_id]).get(message_id),
            # the bank payment it's likely the receipt for: Bank Feed's "Use that email" the other way round
            "payment": self._payment_for_email(message, chosen.email),
            # the supplier's own receipt, downloadable as a scan would (Trainline's)
            "supplier_receipt": {"name": found[0].name} if (found := self._supplier_fetch(message)) else None,
        }

    def email_pdf(self, account: str, message_id: str, index: int | None = None) -> tuple[str, bytes, str] | None:
        """The attachment that would become the receipt: (filename, bytes,
        media type), or None. `index`: that attachment (a PDF or a picture);
        else the first PDF. Shown beside "Convert to receipt"; the email is
        in memory already, from being opened."""
        chosen, client = self._mail_client(account)
        message = self._cached_email(chosen, client, message_id)
        if index is not None:
            found = _receipt_attachment(message, f"att:{index}")
            if found is None:
                return None
            a, suffix = found
            kind = "application/pdf" if suffix == ".pdf" else RECEIPT_PICTURES[suffix]
            return a.get("filename") or f"receipt{suffix}", a["data"], kind
        attached = [a for a in message.pdf_attachments() if a.get("data")]
        return (attached[0].get("filename") or "receipt.pdf", attached[0]["data"], "application/pdf") if attached else None

    def _supplier_fetch(self, message: Any) -> tuple[Any, dict[str, Any]] | None:
        """The supplier rule whose code downloads the supplier's own receipt
        for this email (Trainline's, from the booking), narrowed to that
        step, and what it reads from the email; None when there's none. The
        same rule and step a scan uses, so Convert to receipt can offer the
        same document."""
        from dataclasses import replace

        if not self.config.fetchers_enabled:
            return None
        watchers, _ = load_watchers_safe(self.config.watchers_dir)
        for watcher in watchers:
            steps = [s for s in watcher.pdf if isinstance(s, dict) and s.get("fetcher")]
            if not steps or not watcher.matches(message):
                continue
            values = watcher.extract(message, strict=False)
            for step in steps:
                if not step.get("url_field") or values.get(step["url_field"]):     # its link is in this email
                    return replace(watcher, pdf=[step]), values
        return None

    def email_supplier_receipt(self, account: str, message_id: str) -> tuple[Path, str]:
        """The supplier's own receipt for this email, for the preview in
        Convert to receipt: (path, source). ValueError in words when it
        can't be had."""
        chosen, client = self._mail_client(account)
        return self._supplier_receipt(self._cached_email(chosen, client, message_id), SUPPLIER_RECEIPT_WAIT)

    def _supplier_receipt(self, message: Any, wait: float) -> tuple[Path, str]:
        """Downloaded once, as a scan would, then kept: the preview and Add
        to Files share it. Waits `wait` seconds for it; past that, says so,
        while the download carries on in the background for the next ask.
        A failure isn't kept, so trying again tries."""
        found = self._supplier_fetch(message)
        if found is None:
            raise ValueError("There's no supplier receipt to download for this email.")
        with self._lock:
            job = self._fetched.get(message.message_id)
            if job is None or (job.done() and (job.exception() is not None or not job.result()[0].exists())):
                job = self._fetched[message.message_id] = Future()
                threading.Thread(target=self._download_supplier_receipt, args=(message, *found, job),
                                 name="supplier-receipt", daemon=True).start()
        try:
            return job.result(timeout=wait)
        except FutureTimeout:
            raise ValueError(f"{found[0].name} is taking too long, so the email will be used. "
                             "Try again in a minute.") from None

    def _download_supplier_receipt(self, message: Any, watcher: Any, values: dict[str, Any],
                                   job: Future[tuple[Path, str]]) -> None:
        from .browser import BrowserPool
        from .pipeline import _safe_stem, resolve_pdf

        # always settles the job, or it would count as still downloading for good
        pool = None
        try:
            with self._fetching:
                out = self.config.pdf_dir / "fetched" / f"{_safe_stem(message.message_id)}.pdf"
                out.parent.mkdir(parents=True, exist_ok=True)
                pool = BrowserPool(headless=self.config.headless,
                                   block_trackers=bool(self.config.pdf.get("block_trackers", True)))
                path, source, _ = resolve_pdf(self.config, pool, watcher, message, values, out)
            job.set_result((path, source))
        except Exception as exc:
            log.info("supplier receipt for %s: %s", message.message_id, exc)
            job.set_exception(ValueError(f"Couldn't get {watcher.name}'s own receipt. Use the email "
                                         "instead, or try again in a minute."))
        finally:
            if pool is not None:
                pool.close()

    def add_email(self, account: str, message_id: str, fields: dict[str, Any]) -> bool:
        """"Add to Files" on an email: queued, as printing it takes a browser.
        `fields` is what the form shows (supplier, date, total, currency,
        vat, paid_by), checked here so a mistake is said at once."""
        clean = _email_fields(fields)
        known = self.emails_in_files([message_id]).get(message_id)
        if known and known["status"] in (PENDING, EXPORTED, FILED):
            raise ValueError("That email is already a receipt.")
        clean["payment_url"] = None
        if fields.get("payment_url"):
            t = self._cached_transaction(str(fields["payment_url"]))
            if t is None:
                raise ValueError("That payment isn't in the statement any more.")
            why = why_not_open(t)
            if why:
                raise ValueError(f"Can't use that payment: {why}.")
            clean["payment_url"] = t["url"]
        if clean["payment_url"] or clean["paid_by"] == "personal":
            # its FreeAgent category and project: for the payment it's paired
            # with, or for the expense claim it's filed as straight away
            reference = self._freeagent_reference()
            clean["category"] = str(fields.get("category") or "") or None
            if clean["category"] and clean["category"] not in {c["url"] for c in reference.get("categories", [])}:
                raise ValueError("Choose a category from the list.")
            clean["project"] = str(fields.get("project") or "") or None
            if clean["project"] and clean["project"] not in {p["url"] for p in reference.get("projects", [])}:
                raise ValueError("Choose a project from the list.")
        chosen, _ = self._mail_client(account)
        return self._enqueue(f"email-add:{message_id}",
                             lambda: self._run_add_email(chosen.email, message_id, clean))

    def _run_add_email(self, account: str, message_id: str, fields: dict[str, Any]) -> None:
        supplier = fields["supplier"] or "Email"
        self._set_activity(busy=True, kind="retry", label=f"Adding the {supplier} email",
                           started_at=_now(), log=[])
        try:
            chosen, client = self._mail_client(account)
            message = self._cached_email(chosen, client, message_id)
            path, source = self._email_document(message, {"supplier": supplier, "amount": fields["total"],
                                                          "day": fields["date"]}, fields.get("document") or "")
        except Exception as exc:
            log.exception("add email")
            self._finish("email-add", False, f"Couldn't add that email: {exc}")
            return
        money = f" {fields['currency']}{fields['total']:.2f}" if fields["total"] is not None else ""
        day = fields["date"] or message.date_iso
        data = {
            "watcher_id": "email", "account": chosen.email,
            "gmail_message_id": message_id, "gmail_thread_id": message.thread_id,
            "vendor": supplier, "purchased_on": day or None,
            "total": fields["total"], "currency": fields["currency"], "vat": fields["vat"],
            "subject": message.subject, "email_date": message.date_iso,
            "pdf_path": str(path), "pdf_source": source,
            # typed, or from the sender's name: made safe, as exports are written by it
            "filename": build_filename("{day} {supplier}{money}", {"day": day, "supplier": supplier, "money": money}),
            "paid_by": fields["paid_by"], "status": PENDING,
            "extra_json": {"added_from": "emails", "supplier_source": "sender", "vat_choice": fields["vat_choice"],
                           **({"vat_amount": fields["vat"]} if fields["vat_choice"] == "amount" else {}),
                           **({"found_for_payment": fields["payment_url"]} if fields.get("payment_url") else {})},
        }
        if path.suffix != ".pdf":                                 # a picture chosen as the receipt
            data["filename"] = data["filename"][:-4] + path.suffix
        if fields.get("payment_url"):
            data["transaction_url"] = fields["payment_url"]       # "Use that email": paired with its payment
        known = self.emails_in_files([message_id]).get(message_id)
        if known and known["status"] in (IGNORED, FAILED, DELETED):
            # chosen by hand now: what was ignored or couldn't be read comes back
            data.pop("status")
            self.db.update_receipt(known["id"], {**data, "error": None})
            self.db.set_status(known["id"], PENDING)
            receipt_id = known["id"]
        else:
            receipt_id = self.db.insert_receipt(data)
        if not receipt_id:
            self._finish("email-add", False, "That email is already a receipt.")
            return
        if fields.get("payment_url"):
            # "Use that email": approved and linked straight away, with the
            # category set on the payment (else FreeAgent's, remembered, guessed)
            url = fields["payment_url"]
            self.db.delete_state(f"email_hint:{url}")
            chosen_category = fields.get("category") or self.payment_settings(url).get("category")
            if chosen_category:
                self.db.update_receipt(receipt_id, {"category": chosen_category})
            if fields.get("project"):                             # linked to the project, not re-billed
                extra = json.loads(self.db.get_receipt(receipt_id)["extra_json"] or "{}")
                extra["rebill"] = {"project": fields["project"], "type": "none", "factor": None}
                self.db.update_receipt(receipt_id, {"extra_json": extra})
            self._run_approve(url, receipt_id)
            return
        if fields["paid_by"] == "personal" and fields.get("category") and fields["total"] is not None:
            # an expense with its category: claimed in FreeAgent straight
            # away; if that fails it waits in Files, saying why
            self.db.update_receipt(receipt_id, {"category": fields["category"]})
            if fields.get("project"):                             # linked to the project, not re-billed
                extra = json.loads(self.db.get_receipt(receipt_id)["extra_json"] or "{}")
                extra["rebill"] = {"project": fields["project"], "type": "none", "factor": None}
                self.db.update_receipt(receipt_id, {"extra_json": extra})
            self._run_file([receipt_id])
            return
        where = "an expense" if fields["paid_by"] == "personal" else "a receipt"
        self._finish("email-add", True, f"Added the {supplier} email to Files as {where}.")

    def _suppliers_with_better_documents(self) -> set[str]:
        """Suppliers whose rule can get something better than the email.

        For those, an email printout means the better document was missed —
        worth flagging and retrying. For the rest (Yesim, say) the email *is*
        the receipt, and flagging it as a problem would be crying wolf.
        """
        watchers, _ = load_watchers_safe(self.config.watchers_dir)
        return {w.id for w in watchers if _has_better_source(w)}

    @staticmethod
    def _tidy_json(row: Any) -> dict[str, Any] | None:
        """How the photo shown was tidied, for the note under it and its
        "Show plain photo" switch. None for anything that wasn't offered."""
        try:
            tidy = (json.loads(row["extra_json"] or "{}") if row["extra_json"] else {}).get("tidy")
        except ValueError:
            return None
        if not tidy:
            return None
        return {"on": bool(row["pdf_path"]) and row["pdf_path"] == tidy.get("tidied_path"),
                "available": bool(tidy.get("tidied_path")) and Path(tidy["tidied_path"]).exists(),
                "steps": tidy.get("steps") or [], "dropped": tidy.get("dropped") or [],
                "notes": tidy.get("notes") or []}

    def set_tidy(self, receipt_id: int, on: bool) -> None:
        """Show (and file) the tidied copy of a photo, or the plain one.
        Only the picture and where the highlights sit change: the tidied
        copy was only kept because it read the same."""
        row = self.db.get_receipt(receipt_id)
        if row is None:
            raise ValueError("no such receipt")
        if row["status"] == FILED:
            raise ValueError("already filed to FreeAgent")
        extra = json.loads(row["extra_json"] or "{}") if row["extra_json"] else {}
        tidy = extra.get("tidy") or {}
        path = tidy.get("tidied_path") if on else tidy.get("plain_path")
        if not path or not Path(path).exists():
            raise ValueError("that copy of the photo isn't there")
        extra["layout"] = tidy.get("tidied_layout" if on else "plain_layout") or []
        self.db.update_receipt(receipt_id, {"pdf_path": path, "extra_json": json.dumps(extra)})
        self._bump()

    def original_path(self, receipt_id: int) -> Path | None:
        """The photo exactly as it arrived (data/photos/), untouched."""
        record = self.db.get_receipt(receipt_id)
        if record is None or record["source"] != "photo" or not record["original_path"]:
            return None
        path = Path(record["original_path"])
        return path if path.exists() else None

    def pdf_path(self, receipt_id: int) -> Path | None:
        record = self.db.get_receipt(receipt_id)
        if record is None or not record["pdf_path"]:
            return None
        path = Path(record["pdf_path"])
        return path if path.exists() else None

    def download_original(self, receipt_id: int, folder: Path | None = None) -> Path | None:
        """"Download original": a copy of the receipt's file in Downloads,
        shown in Finder. A photo as it arrived, before any tidying; anything
        else its PDF. Named by what the receipt says now (date, supplier,
        total), never over another file."""
        source = self.original_path(receipt_id) or self.pdf_path(receipt_id)
        if source is None:
            return None
        record = self.db.get_receipt(receipt_id)
        money = f" {record['currency'] or ''}{record['total']:.2f}" if record["total"] is not None else ""
        stem = Path(build_filename("{day} {supplier}{money}", {
            "day": record["purchased_on"] or "", "supplier": record["vendor"] or "Receipt", "money": money})).stem
        folder = folder or Path.home() / "Downloads"
        folder.mkdir(parents=True, exist_ok=True)
        dest = folder / f"{stem}{source.suffix}"
        n = 2
        while dest.exists():
            dest = folder / f"{stem} ({n}){source.suffix}"
            n += 1
        shutil.copy2(source, dest)
        subprocess.run(["open", "-R", str(dest)], check=False)
        return dest

    # ---- the snapshot the UI polls --------------------------------------

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    def review_counts(self) -> dict[str, int]:
        """The sidebar numbers: receipts that need you (Match) and payments
        this month missing a receipt (Statement). Worked out once per change
        (and once a day, as waiting receipts become overdue)."""
        key = (self.version, datetime.now().date())
        cached = self._review_counts_cache
        if cached and cached[0] == key:
            return cached[1]
        counts = {"needs": 0, "missing": 0, "files": 0, "bank_left": 0}
        try:
            pending = self.receipts(PENDING)
            counts["needs"] = sum(1 for r in pending if r.get("group") == "needs")
            counts["files"] = len(pending)          # everything not filed yet, expenses included
            counts["missing"] = self.statement(None, None).get("summary", {}).get("missing", 0)
            counts["bank_left"] = self._bank_feed_left()   # the number on the Dock icon
        except Exception as exc:          # the sidebar must never break the snapshot
            log.warning("sidebar counts: %s", exc)
        self._review_counts_cache = (key, counts)
        return counts

    def snapshot(self) -> dict[str, Any]:
        """Everything the UI needs, from memory and the local database only."""
        with self._lock:
            activity = self._activity
            outcome = self._outcome
            health = dict(self._health)
            version = self._version
            queued = sorted(self._queued)

        counts = self.db.counts_by_status()
        accounts = []
        for account in self.accounts.list():
            h = health.get(account.email, Health())
            accounts.append(
                {
                    "email": account.email,
                    "state": h.state,
                    "detail": h.detail,
                    "checked_at": h.checked_at,
                    "read_only": account.read_only,
                    "can_label": account.can_label,
                    "receipts": self.db.count_for_account(account.email),
                    "last_scan_at": self.db.get_state(f"last_scan_at:{account.email}"),
                }
            )

        return {
            "version": version,
            "activity": {
                "busy": activity.busy,
                "kind": activity.kind,
                "label": activity.label,
                "current": activity.current,
                "total": activity.total,
                "started_at": activity.started_at,
                "log": activity.log[-60:],
            },
            "queued": queued,
            "outcome": outcome.__dict__ if outcome else None,
            "counts": {
                "pending": counts.get(PENDING, 0),
                "exported": counts.get(EXPORTED, 0) + counts.get(FILED, 0),
                "ignored": counts.get(IGNORED, 0),
                "failed": counts.get(FAILED, 0),
                **self.review_counts(),
            },
            "totals": {"pending": self.db.totals(PENDING)},
            "accounts": accounts,
            "needs_attention": [a for a in accounts if a["state"] in ("expired", "signed_out", "error")],
            "connecting": self._connecting,
            "notifications": self._notification_status(),
            "notification_prefs": self.notification_prefs(),
            "last_log": self._last_log[-200:],
            "last_scan_at": self._last_scan_at(),
            "auto_scan": self.db.get_state("pref:auto_scan", "1") == "1",
            "archive_delete_days": self.archive_delete_days,
            "open_at_login": {"enabled": login_item.is_enabled(), "available": login_item.bundle_path() is not None},
            "theme": self.theme,
            "export_dir": str(self.config.export_dir),
            "has_credentials": self.config.credentials_file.exists(),
            "label_filed": self.config.label_filed,
            "tfl_receipts": self.tfl_receipts,
            "tfl_journey": self.tfl_journey,
            # the app keys come in a licence file dropped on the app (app/licence.py)
            "needs_licence": not (self.config.credentials_file.exists()
                                  and self.config.freeagent_credentials_file.exists()),
            "freeagent": self.freeagent_snapshot(),
            "update": self.update_snapshot(),
            "updated": self.just_updated(),
            "file_results": self._file_results,     # the last File / File all (docs/API.md)
            "photo_inbox": {
                "path": str(self.photo_inbox),
                "exists": self.photo_inbox.is_dir(),
                "has_subfolders": all((self.photo_inbox / s).is_dir() for s in ("Bank", "Expense")),
                "is_default": self.db.get_state("pref:photo_inbox") is None,
                "archive": str(self.photo_archive),
                "archive_is_default": self.db.get_state("pref:photo_archive") is None,
                "waiting_bytes": self._inbox_bytes,
                "too_big": self._inbox_bytes > INBOX_WARN_BYTES,
            },
            "setup": self.setup_snapshot(),
            "claude": self.mcp_snapshot(),
        }

    def _last_scan_at(self) -> str | None:
        """When the inbox was last checked.

        Falls back to the per-account times recorded before this key
        existed, so an upgrade doesn't claim the inbox was never checked.
        """
        latest = self.db.get_state("last_scan_finished_at")
        if latest:
            return latest
        stamps = list(self.db.list_state("last_scan_at:").values())
        return max(stamps) if stamps else None

    # ---- updates --------------------------------------------------------
    #
    # The check has its own short thread rather than the worker: a scan can
    # hold the worker for minutes, and "Check for updates" should answer in a
    # second or two. Installing does queue on the worker, so it never lands
    # in the middle of filing, and the app restarts straight after.

    def check_for_updates(self) -> bool:
        """Ask GitHub for the latest version, in the background. False if a
        check is already running."""
        with self._lock:
            if self._checking_updates:
                return False
            self._checking_updates = True
        self._bump()

        def run() -> None:
            result: dict[str, Any] = {"checked_at": _now()}
            try:
                result.update(updates.latest(self.config.update_repo))
            except updates.UpdateError as exc:
                result["error"] = str(exc)
            except Exception as exc:          # a bad answer must never stick the spinner
                log.exception("update check failed")
                result["error"] = f"Couldn't check for updates: {exc}"
            finally:
                self.db.set_state("update:last", json.dumps(result))
                with self._lock:
                    self._checking_updates = False
                self._bump()
            self._announce_update()

        threading.Thread(target=run, name="receipt-updates", daemon=True).start()
        return True

    @property
    def auto_update(self) -> bool:
        """Settings → Updates: install new versions by themselves. On unless
        you switched it off."""
        return self.db.get_state("pref:auto_update", "1") == "1"

    def set_auto_update(self, enabled: bool) -> None:
        self.db.set_state("pref:auto_update", "1" if enabled else "0")
        self._bump()

    def _auto_update(self) -> bool:
        """With automatic updates on, install a version the check found once
        the app is idle (no scan or filing running or waiting), then restart.
        Each version is tried once: one that fails waits for Update now."""
        if not self.auto_update or self.restart is None:
            return False
        snap = self.update_snapshot()
        if not snap["can_install"] or snap["installing"]:
            return False
        with self._lock:
            if self._queued or self._activity.busy:
                return False
        target = snap["latest"] or snap["installed"]
        if self.db.get_state("update:auto_tried") == target:
            return False
        self.db.set_state("update:auto_tried", target)
        return self.install_update()

    def _announce_update(self) -> None:
        """One notification per new version, however often it's checked.
        None with automatic updates on: it installs by itself."""
        snap = self.update_snapshot()
        if not snap["available"] or self.db.get_state("update:notified") == snap["latest"] \
                or (self.auto_update and self.restart is not None and snap["can_install"]):
            return
        self.db.set_state("update:notified", snap["latest"])
        self.notify_about("updates", f"Version {snap['latest'].lstrip('vV')} is available. "
                                     "Open Receipt Bridge and click Update now.")

    def _last_update_check(self) -> dict[str, Any]:
        try:
            last = json.loads(self.db.get_state("update:last") or "{}")
        except ValueError:
            return {}
        return last if isinstance(last, dict) else {}

    def just_updated(self) -> dict[str, Any] | None:
        """This version is newer than the last one you saw: "Receipt Bridge
        has updated", with What's new, until you say Got it. A first run
        only notes the version."""
        seen = self.db.get_state("update:seen")
        if not seen:
            self.db.set_state("update:seen", updates.VERSION)
            return None
        if not updates.is_newer(updates.VERSION, seen):
            return None
        last = self._last_update_check()
        same = updates.parse(last.get("version")) == updates.parse(updates.VERSION)
        notes = (last.get("notes") or "") if same else ""
        if not notes:
            # checked before this version came out: a checkout has the notes in its history
            if self._local_notes is None or self._local_notes[0] != updates.VERSION:
                self._local_notes = (updates.VERSION, updates.local_notes(updates.VERSION))
            notes = self._local_notes[1]
        return {"version": updates.VERSION, "notes": notes}

    def update_seen(self) -> None:
        """Got it: "Receipt Bridge has updated" goes until the next version."""
        self.db.set_state("update:seen", updates.VERSION)
        self._bump()

    def _update_check_due(self) -> bool:
        try:
            when = datetime.fromisoformat(self._last_update_check()["checked_at"])
        except (KeyError, TypeError, ValueError):
            return True
        return datetime.now(timezone.utc) - when >= UPDATE_CHECK_INTERVAL

    def update_snapshot(self) -> dict[str, Any]:
        last = self._last_update_check()
        latest = last.get("version") or ""
        installed = updates.on_disk_version() or updates.VERSION
        git = (updates.ROOT / ".git").exists()
        # GitHub has something newer than the files here: download or pull it
        behind = bool(latest) and updates.is_newer(latest, installed)
        # the files here are newer than what's running: only a restart is needed
        restart_needed = updates.is_newer(installed) and not behind
        with self._lock:
            installing = "update" in self._queued
        shown = latest if behind or not restart_needed else installed
        return {
            "current": updates.VERSION,
            "installed": installed,
            "latest": shown,
            "available": behind or restart_needed,
            "restart_needed": restart_needed,
            "url": last.get("url") or "",
            # What's new: the last check's notes, when they're for the version shown
            "notes": (last.get("notes") or "") if latest and updates.parse(latest) == updates.parse(shown) else "",
            "error": last.get("error") or "",
            "checked_at": last.get("checked_at"),
            "checking": self._checking_updates,
            "installing": installing,
            # a git checkout pulls; any other copy downloads and copies over
            "can_install": restart_needed or (behind and (git or bool(last.get("download")))),
            "git_checkout": git,
            "restarts": self.restart is not None,
            "repo": self.config.update_repo,
            "auto": self.auto_update,
        }

    def install_update(self) -> bool:
        """Download (or pull) the latest version and restart, or only
        restart when the files here are already newer than what's running."""
        if not self.update_snapshot()["can_install"]:
            raise ValueError("There's no update to install. Check for updates first.")
        return self._enqueue("update", self._run_update)

    def _run_update(self) -> None:
        snap = self.update_snapshot()
        last = self._last_update_check()
        if not snap["restart_needed"]:
            target = snap["latest"].lstrip("vV")
            self._set_activity(busy=True, kind="update", label=f"Updating to {target}", started_at=_now(), log=[])
            try:
                if snap["git_checkout"]:
                    result = updates.pull(log=self._note)
                else:
                    result = updates.install(last["download"], last["version"], self.config.update_repo,
                                             log=self._note)
                # Only the copy in Applications rebuilds it: another copy (a test
                # build in dist/) would replace the real app with itself.
                if result["app"] and login_item.running_bundle() == str(login_item.INSTALLED):
                    self._note("Rebuilding the app")
                    login_item.install_app()
            except (updates.UpdateError, RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
                log.warning("update failed: %s", exc)
                self._finish("update", False, f"Couldn't update: {exc}")
                return
        version = (updates.on_disk_version() or snap["latest"]).lstrip("vV")
        if self.restart is not None and self.restart():
            self._finish("update", True, f"Updated to {version}. Restarting…")
        else:
            self._finish("update", True, f"Updated to {version}. Quit and reopen Receipt Bridge to use it.")

    def install_licence(self, data: bytes) -> list[str]:
        """Save the keys in a dropped licence file. Raises LicenceError."""
        from .licence import install

        installed = install(data, self.config.credentials_file, self.config.freeagent_credentials_file)
        self._freeagent_error = self._freeagent_problem = ""
        self._bump()
        return installed

    def open_update_page(self) -> bool:
        """Open the latest version on GitHub in the browser. Only ever the
        address GitHub itself gave, never one the page supplies."""
        url = self.update_snapshot()["url"]
        if not url.startswith("https://github.com/"):
            return False
        subprocess.run(["open", url], check=False)
        return True

    THEMES = ("system", "light", "dark")

    def set_theme(self, theme: str) -> None:
        if theme not in self.THEMES:
            raise ValueError(f"theme must be one of {self.THEMES}")
        self.db.set_state("pref:theme", theme)
        self._bump()

    @property
    def theme(self) -> str:
        return self.db.get_state("pref:theme", "system") or "system"

    def touch(self) -> None:
        """Something changed on disk (a supplier rule); redraw."""
        self._bump()

    def _notification_status(self) -> str:
        if self.notifier is None:
            return "unavailable"
        self.notifier.refresh()
        return self.notifier.status

    # ---- what to notify about, and how often ------------------------------
    #
    # One switch turns everything off; each message also belongs to a
    # category you can switch off on its own. "instant" posts
    # it as it happens; "hourly" and "daily" hold messages back and post one
    # summary. Problems (a lapsed sign-in, a stuck inbox) are never held:
    # waiting a day to hear that nothing is arriving defeats the point.
    # Nor is a new version: it's posted once, when it's first seen.

    NOTIFY_CATEGORIES = ("new", "filed", "problems", "updates")
    NOTIFY_FREQUENCIES = ("instant", "hourly", "daily")
    NOTIFY_DAILY_HOUR = 9

    def notification_prefs(self) -> dict[str, Any]:
        freq = self.db.get_state("pref:notify_frequency", "instant")
        return {
            "enabled": self.db.get_state("pref:notify_enabled", "1") == "1",
            "frequency": freq if freq in self.NOTIFY_FREQUENCIES else "instant",
            "categories": {c: self.db.get_state(f"pref:notify_{c}", "1") == "1"
                           for c in self.NOTIFY_CATEGORIES},
            "waiting": len(self._pending_notifications()),
        }

    def set_notification_prefs(self, frequency: str | None = None,
                               categories: dict[str, bool] | None = None,
                               enabled: bool | None = None) -> None:
        if frequency is not None and frequency not in self.NOTIFY_FREQUENCIES:
            raise ValueError(f"frequency must be one of {self.NOTIFY_FREQUENCIES}")
        unknown = set(categories or {}) - set(self.NOTIFY_CATEGORIES)
        if unknown:
            raise ValueError(f"unknown notification type: {', '.join(sorted(unknown))}")
        if enabled is not None:
            self.db.set_state("pref:notify_enabled", "1" if enabled else "0")
            if not enabled:
                self.db.set_state("notify:pending", "[]")
        if frequency is not None:
            self.db.set_state("pref:notify_frequency", frequency)
        for category, on in (categories or {}).items():
            self.db.set_state(f"pref:notify_{category}", "1" if on else "0")
            if not on:
                self._drop_pending(category)
        if frequency == "instant" and self.notification_prefs()["enabled"]:
            self.flush_notifications(force=True)
        self._bump()

    def notify_about(self, category: str, message: str) -> None:
        """Post, hold for the next summary, or drop, per the preferences."""
        if self.notify is None:
            return
        prefs = self.notification_prefs()
        if not prefs["enabled"] or not prefs["categories"].get(category, True):
            return
        if category in ("problems", "updates") or prefs["frequency"] == "instant":
            self.notify("Receipt Bridge", message)
            return
        with self._lock:
            pending = self._pending_notifications()
            pending.append({"category": category, "message": message})
            self.db.set_state("notify:pending", json.dumps(pending))
        self._bump()

    def flush_notifications(self, force: bool = False) -> None:
        """Post the held messages as one, when the hour or the day is up."""
        if self.notify is None:
            return
        with self._lock:
            pending = self._pending_notifications()
            if not pending:
                return
            if not force and not self._summary_due(self.notification_prefs()["frequency"]):
                return
            self.db.set_state("notify:pending", "[]")
            self.db.set_state("notify:last_summary", _now())
        lines = [p["message"].removesuffix(" Ready to review.").rstrip(".") for p in pending]
        self.notify("Receipt Bridge", lines[0] + "." if len(lines) == 1
                    else f"{len(lines)} updates:\n" + "\n".join(lines))
        self._bump()

    def _summary_due(self, frequency: str) -> bool:
        last = self.db.get_state("notify:last_summary")
        try:
            last_at = datetime.fromisoformat(last) if last else None
        except ValueError:
            last_at = None
        now = datetime.now(timezone.utc)
        if frequency == "hourly":
            return last_at is None or now - last_at >= timedelta(hours=1)
        if frequency == "daily":
            local = datetime.now().astimezone()
            today_at = local.replace(hour=self.NOTIFY_DAILY_HOUR, minute=0, second=0, microsecond=0)
            return local >= today_at and (last_at is None or last_at < today_at)
        return True

    def _pending_notifications(self) -> list[dict[str, str]]:
        try:
            pending = json.loads(self.db.get_state("notify:pending", "[]") or "[]")
        except ValueError:
            return []
        return pending if isinstance(pending, list) else []

    def _drop_pending(self, category: str) -> None:
        with self._lock:
            kept = [p for p in self._pending_notifications() if p.get("category") != category]
            self.db.set_state("notify:pending", json.dumps(kept))

    def test_notification(self) -> bool:
        if self.notify is None:
            return False
        self.notify("Receipt Bridge", "Notifications are working.")
        return True

    def set_open_at_login(self, enabled: bool) -> None:
        """Turning it on without the app in /Applications installs it first,
        in the background: nothing to do by hand."""
        if enabled and login_item.bundle_path() is None:
            self._enqueue("install-app", self._run_install_and_open_at_login)
            return
        login_item.set_enabled(enabled)
        self._bump()

    def _run_install_and_open_at_login(self) -> None:
        self._set_activity(busy=True, kind="install", label="Installing Receipt Bridge", started_at=_now(), log=[])
        try:
            login_item.install_app()
            login_item.set_enabled(True)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            log.warning("install failed: %s", exc)
            self._finish("install", False, f"Couldn't install Receipt Bridge: {exc}")
            return
        self._finish("install", True, "Installed in Applications. It will open when you log in.")

    def _apply_label_filed(self) -> None:
        """Settings → Email's "Label filed emails" wins over config.yaml, so
        labelling and what a Gmail sign-in asks for follow it."""
        pref = self.db.get_state("pref:label_filed")
        if pref in ("0", "1"):
            self.config.raw.setdefault("gmail", {})["label_filed"] = pref == "1"

    def set_label_filed(self, enabled: bool) -> None:
        self.db.set_state("pref:label_filed", "1" if enabled else "0")
        self._apply_label_filed()
        self._bump()

    # ---- Claude (MCP), app/mcp_server.py -------------------------------

    @property
    def mcp_mode(self) -> str:
        """How far Claude's slider is up: one of mcp_server.LEVELS."""
        from . import mcp_server
        mode = self.db.get_state("pref:mcp", "off")
        mode = mcp_server.OLD_LEVELS.get(mode, mode)
        return mode if mode in mcp_server.LEVELS else "off"

    def set_mcp_mode(self, mode: str) -> None:
        """Settings → Claude: off, bookkeeper, accountant or admin."""
        from . import mcp_server
        if mode not in mcp_server.LEVELS:
            raise ValueError("mode must be one of " + ", ".join(mcp_server.LEVELS))
        if mode != "off":
            mcp_server.ensure_key(self.config.data_dir)
        self.db.set_state("pref:mcp", mode)
        log.info("claude access: %s", mode)
        self._bump()

    def mcp_snapshot(self) -> dict[str, Any]:
        from . import mcp_server
        return {"mode": self.mcp_mode,
                # "Read only" went when the slider came: say so, rather than a silent Off
                "was_read_only": self.db.get_state("pref:mcp") == "read",
                "claude_desktop": mcp_server.claude_desktop_status(),
                "claude_code": mcp_server.claude_code_command()}

    def set_auto_scan(self, enabled: bool) -> None:
        self.db.set_state("pref:auto_scan", "1" if enabled else "0")
        self._bump()

    def all_suppliers(self) -> tuple[list[Any], list[str]]:
        """Every rule, switched-off ones included.

        The scan only wants enabled rules, but Settings must list the rest
        too — otherwise switching a supplier off made it vanish, with no way
        to switch it back on.
        """
        from .watchers import WatcherError, load_watchers

        def real(watchers):
            # "_name.yaml" files are templates (watchers/_example.yaml), not
            # suppliers; listing them once disabled rules became visible put a
            # phantom "Example Supplier" in Settings.
            return [w for w in watchers if not (w.path and w.path.name.startswith("_"))]

        try:
            return real(load_watchers(self.config.watchers_dir, include_disabled=True)), []
        except WatcherError as exc:
            enabled, problems = load_watchers_safe(self.config.watchers_dir)
            return real(enabled), problems or [str(exc)]

    def supplier_built_in(self, watcher_id: str) -> bool:
        return any(_built_in(w) for w in self.all_suppliers()[0] if w.id == watcher_id)

    def rescan_supplier(self, watcher_id: str) -> None:
        """Look through a rule's whole window again, from the date chosen
        when each account was connected. Scans otherwise resume where the
        last one stopped, so a rule added again under an old id, or edited to
        match different emails, only ever saw the last few days."""
        for key in self.db.list_state("last_scan:"):
            if key == f"last_scan:{watcher_id}" or key.endswith(f":{watcher_id}"):
                self.db.delete_state(key)
        self.scan("supplier changed")

    def supplier_path(self, watcher_id: str) -> Path | None:
        watchers, _ = self.all_suppliers()
        found = next((w for w in watchers if w.id == watcher_id), None)
        return found.path if found else None

    def export_rules(self, ids: list[str]) -> tuple[bytes, int]:
        """The chosen recurring receipts as one .rbrules file, each rule's
        YAML exactly as it is. Returns (file, how many)."""
        from . import rules_io

        wanted = set(ids)
        rules = [(w.path.name, w.path.read_text(encoding="utf-8")) for w in self.all_suppliers()[0]
                 if w.id in wanted and w.path]
        if not rules:
            raise ValueError("Tick at least one recurring receipt to export.")
        return rules_io.bundle(rules), len(rules)

    def import_rules(self, data: bytes, name: str = "") -> dict[str, Any]:
        """Add the recurring receipts in an export (or one rule's .yaml) that
        aren't here already, and look for their receipts straight away."""
        from . import rules_io

        rules = rules_io.read(data, name)
        have = {w.id for w in self.all_suppliers()[0]}
        result = rules_io.install(rules, self.config.watchers_dir, have)
        for rule in result["added"]:
            self.rescan_supplier(rule["id"])
        self.touch()
        return result

    def suppliers(self) -> list[dict[str, Any]]:
        watchers, problems = self.all_suppliers()
        found: dict[str, int] = {}
        for row in self.db.list_receipts():
            found[row["watcher_id"]] = found.get(row["watcher_id"], 0) + 1
        result = [
            {
                "id": w.id,
                "name": w.name,
                "receipts": found.get(w.id, 0),
                "gets_supplier_document": _has_better_source(w),
                "file": w.path.name if w.path else "",
                "enabled": w.enabled,
                "built_in": _built_in(w),
            }
            for w in watchers
        ]
        return result + [{"problem": p} for p in problems]


def _built_in(watcher: Any) -> bool:
    """Its receipt comes through code in the app (a fetcher, like
    Trainline's): the rule can be switched off and edited, not deleted."""
    return any(isinstance(step, dict) and step.get("fetcher") for step in watcher.pdf)


def _has_better_source(watcher: Any) -> bool:
    return any(
        isinstance(step, dict) and (step.get("fetcher") or step.get("step") == "attachment")
        or step == "attachment"
        for step in watcher.pdf
    )


def _payment_matches(t: dict[str, Any], search: str, receipt: Any = None) -> bool:
    """Bank Feed's search: every word typed is somewhere in the statement
    line, the receipt's supplier, the amount (10.5, 10.50, £10.50) or the
    date (2026-10-14)."""
    amount = abs(float(t["amount"]))
    seen = " ".join([t.get("description") or "", (receipt["vendor"] if receipt is not None else "") or "",
                     f"{amount:.2f}", f"{amount:,.2f}", t.get("dated_on") or ""]).lower()
    words = [w.lstrip("£-+").lower() for w in search.split()]
    return all(w in seen for w in words if w)


# A row as the UI wants it: plain types, and the document's provenance in
# words rather than internal source codes:
#   supplier  — the supplier's own receipt (downloaded or attached)
#   email     — the email itself, and that is all this supplier provides
#   fallback  — the email, because getting the supplier's receipt failed
#   photo     — photographed on the phone and read on this Mac
#   generated — made here from the bank payment (TfL, which sends none)
#   freeagent — attached to the payment in FreeAgent, copied here to approve
def _receipt_json(row: Any, better: set[str] | frozenset[str] = frozenset()) -> dict[str, Any]:
    source = row["pdf_source"] or ""
    keys = row.keys()
    extra: dict[str, Any] = {}
    if "extra_json" in keys and row["extra_json"]:
        try:
            extra = json.loads(row["extra_json"])
        except ValueError:
            extra = {}
    is_photo = "source" in keys and row["source"] == "photo"
    if is_photo:
        document = "photo"
    elif not source:
        document = "none"
    elif source == "rendered_email":
        document = "fallback" if row["watcher_id"] in better else "email"
    elif source == "generated":
        document = "generated"
    elif source == "freeagent":
        document = "freeagent"
    else:
        document = "supplier"
    return {
        "id": row["id"],
        "supplier": row["vendor"] or row["watcher_id"],
        "watcher": row["watcher_id"],
        "date": row["purchased_on"] or row["email_date"],
        "total": row["total"],
        "currency": row["currency"] or "",
        "description": row["description"] or row["subject"] or "",
        "reference": row["reference"] or "",
        "filename": row["filename"] or "",
        "document": document,
        "has_pdf": bool(row["pdf_path"]),
        "status": row["status"],
        "error": row["error"] or "",
        "account": row["account"] or "",
        "exported_at": row["exported_at"],
        "export_folder": Path(row["export_path"]).parent.name if row["export_path"] else "",
        "source": row["source"] if "source" in keys else "gmail",
        "paid_by": row["paid_by"] if "paid_by" in keys else None,
        "vat": row["vat"] if "vat" in keys else None,
        "vat_number": (row["vat_number"] if "vat_number" in keys else None) or "",
        "total_status": (row["total_status"] if "total_status" in keys else None) or "",
        "flags": extra.get("flags", []) if is_photo else [],
        "is_image": bool(row["pdf_path"]) and Path(row["pdf_path"]).suffix.lower() in IMAGE_TYPES,
    }


_LEGAL_WORDS = re.compile(r"\b(?:ltd|limited|plc|inc|llc|llp|gmbh|co|company|uk)\b\.?", re.IGNORECASE)


def _supplier_key_for_names(name: str) -> str:
    """What makes two supplier names the same supplier, for suggestions:
    "Boots Ltd", "BOOTS" and "Boot" all come to "boot"."""
    key = re.sub(r"[^a-z0-9]+", "", _LEGAL_WORDS.sub(" ", name.lower().replace("&", " ")))
    return key[:-1] if len(key) > 3 and key.endswith("s") else key or name.lower()


def _rule_for_email(row: dict[str, Any], rules: list[tuple[Any, str, str]]) -> dict[str, str] | None:
    """The supplier rule that will collect this line of the Emails list by
    itself, as {id, name}: it matches, it's new enough for the rule's scan to
    reach, and that scan hasn't been past it yet (once it has, the email is
    in Files, or the rule didn't take it and it's yours to check). None
    otherwise."""
    day = str(row.get("date") or "")[:10]
    sender = f"{row.get('from_name', '')} <{row.get('from_address', '')}>"
    for watcher, start, scanned in rules:
        if day and start <= day and not (scanned and scanned > day) \
                and watcher.matches_headers(sender, row.get("subject", ""), row.get("snippet", "")):
            return {"id": watcher.id, "name": watcher.name}
    return None


def _periods(days: list[str], year_end: str | None) -> dict[str, list[dict[str, str]]]:
    """Bank Feed's period menu, as FreeAgent's: the months with payments,
    newest first, and the accounting years (from the first year's end) they
    fall in, as {label, period} ("YYYY-MM", or "start..end")."""
    today = datetime.now().date().isoformat()
    months = sorted({d[:7] for d in days} | {today[:7]}, reverse=True)
    out = {"months": [{"period": m, "label": datetime.strptime(m, "%Y-%m").strftime("%B %Y")} for m in months],
           "years": []}
    try:
        first_end = date.fromisoformat(str(year_end)[:10])
    except ValueError:
        return out
    if not days:
        return out

    def year_ending(year: int) -> date:
        try:
            return first_end.replace(year=year)
        except ValueError:                       # 29 February in a short year
            return first_end.replace(year=year, day=28)

    earliest, latest = min(days + [today]), max(days + [today])
    end = year_ending(first_end.year)
    while end.isoformat() < earliest:
        end = year_ending(end.year + 1)
    while True:
        start = year_ending(end.year - 1) + timedelta(days=1)
        if start.isoformat() > latest:
            break
        label = str(start.year) if start.year == end.year else f"{start.year}/{str(end.year)[2:]}"
        out["years"].append({"period": f"{start.isoformat()}..{end.isoformat()}", "label": f"Accounting Year {label}"})
        end = year_ending(end.year + 1)
    out["years"].reverse()                       # newest first
    return out


# Pictures an email can carry as its receipt (never SVG: it can hold script).
RECEIPT_PICTURES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                    ".webp": "image/webp", ".heic": "image/heic", ".heif": "image/heif"}


def _receipt_attachment(message: Any, document: str) -> tuple[dict[str, Any], str] | None:
    """"att:N": that attachment and its file suffix, if it's a PDF or a
    picture with something in it; else None."""
    try:
        attachment = message.attachments[int(document.split(":", 1)[1])]
    except (ValueError, IndexError):
        return None
    if not attachment.get("data"):
        return None
    kind = str(attachment.get("content_type") or "").lower()
    suffix = Path(str(attachment.get("filename") or "")).suffix.lower()
    if kind == "application/pdf" or suffix == ".pdf":
        return attachment, ".pdf"
    if suffix in RECEIPT_PICTURES:
        return attachment, suffix
    for known, media in RECEIPT_PICTURES.items():
        if kind == media:
            return attachment, known
    return None


def _email_fields(fields: dict[str, Any]) -> dict[str, Any]:
    """The Emails view's form, checked: a mistake is a ValueError in words."""
    supplier = " ".join(str(fields.get("supplier") or "").split())[:80]
    day = str(fields.get("date") or "").strip()[:10]
    if day:
        try:
            date.fromisoformat(day)
        except ValueError:
            raise ValueError("The date should look like 2026-10-08.") from None

    def amount(key: str, name: str) -> float | None:
        value = fields.get(key)
        if value in (None, ""):
            return None
        try:
            number = round(float(str(value).replace(",", "").replace("£", "").strip()), 2)
        except ValueError:
            raise ValueError(f"The {name} should be a number.") from None
        if number < 0:
            raise ValueError(f"The {name} can't be negative.")
        return number

    from .filer import AMOUNT, AUTO, VAT_CHOICES

    total, vat = amount("total", "total"), amount("vat", "VAT")
    if vat is not None and total is not None and vat >= total:
        raise ValueError("The VAT should be less than the total.")
    # FreeAgent's VAT menu, as in Files: Auto (as printed), Amount…, 20%, 5%,
    # 0%, Exempt or Out of Scope. The figure only matters for Auto and Amount.
    vat_choice = str(fields.get("vat_choice") or AUTO)
    if vat_choice not in VAT_CHOICES:
        raise ValueError("Choose a VAT rate from the list.")
    if vat_choice not in (AUTO, AMOUNT):
        vat = None
    elif vat_choice == AMOUNT and vat and total and vat > round(total * 20 / 120, 2) + 0.01:
        raise ValueError(f"£{vat:.2f} is more than 20% VAT on £{total:.2f}.")
    currency = str(fields.get("currency") or "GBP").strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError("The currency should be three letters, like GBP.")
    paid_by = fields.get("paid_by") or "business"
    if paid_by not in ("business", "personal"):
        raise ValueError("Paid by should be business or personal.")
    # what becomes the receipt: "" (its PDF, else the email), "email", "supplier" or "att:N"
    document = str(fields.get("document") or "")
    if document and document not in ("email", "supplier") and not re.fullmatch(r"att:\d{1,3}", document):
        raise ValueError("Choose the receipt from the list.")
    return {"supplier": supplier, "date": day, "total": total, "vat": vat, "vat_choice": vat_choice,
            "currency": currency, "paid_by": paid_by, "document": document}


def _money_text(value: Any, currency: str | None) -> str:
    symbol = {"GBP": "£", "EUR": "€", "USD": "$"}.get(currency or "GBP", "")
    amount = f"{float(value):,.2f}"
    return f"{symbol}{amount}" if symbol else f"{amount} {currency}"


def _day_text(iso: str | None) -> str:
    try:
        day = date.fromisoformat((iso or "")[:10])
    except ValueError:
        return "an unknown date"
    return f"{day.day} {day:%b}"


def _a_or_an(word: str) -> str:
    return "an" if (word or "x")[0].lower() in "aeiou" else "a"
