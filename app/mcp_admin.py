"""Claude's Admin tools (app/mcp_server.py, the slider's top level): every
setting, the connections, the FreeAgent bank accounts, the email rules and the
receipt folder, and checks that say what's wrong and how to put it right.

Made for first-run setup and for helping someone who's stuck. Like every other
tool that changes something, these go through the app's own `/api/` routes.
Sign-ins happen in the user's browser; no password or bank account number
passes through here.
"""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import time
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import setup_guide
from .mcp_server import (_DATE, ToolError, _business, _company, _compact, _drop, _fa, _queued, _s, tool)

if TYPE_CHECKING:
    from .mcp_server import McpServer

# FreeAgent's permission levels (dev.freeagent.com/docs/users)
FA_LEVELS = {0: "No Access", 1: "Time", 2: "My Money", 3: "Contacts & Projects", 4: "Invoices, Estimates & Files",
             5: "Bills", 6: "Banking", 7: "Tax, Accounting & Users", 8: "Full"}
QUIET_DAYS = 14               # a bank feed with nothing newer than this is worth a look
SLOW_DRIVE = 15               # seconds to wait on a cloud drive's folder

CLOUD_STORAGE = Path.home() / "Library" / "CloudStorage"
# folder name in ~/Library/CloudStorage → (what it's called, its app, how to keep files on the Mac)
DRIVES = {
    "GoogleDrive": ("Google Drive", "Google Drive", "right-click the folder in Finder → Offline access → Available offline"),
    "Dropbox": ("Dropbox", "Dropbox", "right-click the folder in Finder → Make available offline"),
    "OneDrive": ("OneDrive", "OneDrive", "right-click the folder in Finder → Always Keep on This Device"),
}
SF_DATALESS = 0x40000000      # st_flags: listed here, but its contents are still in the cloud


def _ago(iso: str | None) -> int | None:
    try:
        return (date.today() - date.fromisoformat((iso or "")[:10])).days
    except ValueError:
        return None


class _Report:
    """Checks, the ones needing something first."""

    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def add(self, what: str, state: str, detail: str = "", fix: str = "") -> None:
        self.items.append(_compact({"check": what, "state": state, "detail": detail, "fix": fix}))

    def result(self) -> dict[str, Any]:
        order = {"problem": 0, "look": 1, "ok": 2}
        items = sorted(self.items, key=lambda i: order[i["state"]])
        return {"problems": sum(i["state"] == "problem" for i in items),
                "worth_a_look": sum(i["state"] == "look" for i in items), "checks": items}


# ---- what's wrong -------------------------------------------------------------


@tool("check_setup",
      "Checks the whole setup and says what's wrong and how to fix each thing: the app and its keys, "
      "Gmail sign-ins, FreeAgent's connection and the login's permission level there, the business's type "
      "and VAT scheme, each bank account (chosen here? any payments arriving?), the receipt folder, and "
      "recent errors. Start here when something isn't working or a new company or bank account is being "
      "set up. Changes nothing.", read_only=True, level="admin")
async def _check_setup(server: "McpServer", args: dict[str, Any]) -> Any:
    s = await server.api.call("GET", "/api/state")
    report = _Report()
    out: dict[str, Any] = {}

    update = s.get("update") or {}
    if update.get("available"):
        report.add("Receipt Bridge", "look", f"{update.get('current')} is running; {update.get('latest')} is out",
                   "update_app installs it")
    else:
        report.add("Receipt Bridge", "ok", f"Version {update.get('current')}")
    if s.get("needs_licence"):
        report.add("App keys", "problem", "This copy is missing its Google or FreeAgent key",
                   "The user drops the licence file they were given onto the Receipt Bridge window")

    _check_gmail(report, s)
    if await _check_freeagent(server, report, s, out):
        await _check_banks(server, report, s)
    folder = await _folder_report(server, s)
    for item in folder.items:
        if item["state"] != "ok":
            report.items.append(item)
    if all(i["state"] == "ok" for i in folder.items):
        report.add("Receipt folder", "ok", s["photo_inbox"]["path"])

    outcome = s.get("outcome") or {}
    if outcome and outcome.get("ok") is False:
        report.add("Last job", "problem", str(outcome.get("message") or outcome), "get_app_log may say more")
    if (s.get("notifications") or "") == "denied":
        report.add("Notifications", "look", "macOS is blocking them",
                   "System Settings → Notifications → Receipt Bridge")
    return {**out, **report.result()}


def _check_gmail(report: _Report, s: dict[str, Any]) -> None:
    accounts = s.get("accounts") or []
    if not accounts:
        report.add("Gmail", "look", "No account connected, so emailed receipts aren't collected", "connect_gmail")
    for a in accounts:
        if a.get("state") in ("expired", "signed_out"):
            report.add(f"Gmail {a['email']}", "problem", "Its sign-in has expired",
                       f"connect_gmail with email {a['email']}; the user signs in in their browser")
        elif a.get("state") in ("error", "offline"):
            report.add(f"Gmail {a['email']}", "problem" if a["state"] == "error" else "look",
                       a.get("detail") or a["state"], "check_now tries again")
        else:
            report.add(f"Gmail {a['email']}", "ok", f"Last looked at {a.get('last_scan_at') or 'not yet'}; "
                                                    f"{a.get('receipts', 0)} receipts")
    if accounts and not s.get("auto_scan"):
        report.add("Automatic checks", "look", "Switched off: receipts are only looked for when asked",
                   "update_settings with auto_scan: true")


async def _check_freeagent(server: "McpServer", report: _Report, s: dict[str, Any], out: dict[str, Any]) -> bool:
    """False when there's no point looking at its bank accounts."""
    fa = s.get("freeagent") or {}
    if not fa.get("connected"):
        report.add("FreeAgent", "problem", fa.get("error") or "Not connected",
                   "connect_freeagent opens the sign-in page; the user signs in, choosing the right company")
        return False
    try:
        company = await _company(server)
        me = (await _fa(server, "users/me")).get("user") or {}
    except ToolError as exc:
        report.add("FreeAgent", "problem", str(exc), "If it says the sign-in expired: connect_freeagent")
        return False
    out["business"] = _business(company)
    report.add("FreeAgent", "ok", f"Connected to {company.get('name')} ({fa.get('environment')}), "
                                  f"last read {fa.get('last_sync') or 'not yet'}")
    if fa.get("error"):
        report.add("FreeAgent's last read", "problem", fa["error"], "sync_freeagent tries again")
    if fa.get("environment") == "sandbox":
        report.add("FreeAgent company", "look", "This is FreeAgent's sandbox (test company), not real books")
    level = me.get("permission_level")
    if isinstance(level, int) and level < 8:
        name = FA_LEVELS.get(level, str(level))
        if level < 6:
            report.add("FreeAgent permission", "problem",
                       f"The signed-in person has {name}: bank payments can't be read or explained",
                       "A Full-access user changes it in FreeAgent → Settings → Users, to Banking or higher "
                       "(Full is simplest)")
        elif level < 7:
            report.add("FreeAgent permission", "look", f"The signed-in person has {name}: tax returns, reports and "
                       "the list of people can't be read", "FreeAgent → Settings → Users: Tax, Accounting & Users, or Full")
    vat = fa.get("vat") or {}
    if vat.get("scheme") == "flat rate":
        report.add("VAT scheme", "look", "Flat Rate isn't supported yet: VAT is filed as printed on each receipt",
                   "If they've since left the Flat Rate Scheme, update_settings with vat_scheme")
    elif vat:
        report.add("VAT scheme", "ok", f"{vat.get('scheme')}"
                   + (" (chosen here, overriding FreeAgent)" if vat.get("chosen") else " (from FreeAgent)"))
    return True


async def _bank_accounts(server: "McpServer") -> list[dict[str, Any]]:
    """FreeAgent's bank accounts now, without their numbers."""
    data = await _fa(server, "bank_accounts", {"per_page": 100})
    return [_compact({k: a.get(k) for k in ("url", "name", "type", "currency", "status", "is_personal", "is_primary",
                                            "bank_name", "current_balance", "latest_activity_date")})
            for a in data.get("bank_accounts") or []]


async def _check_banks(server: "McpServer", report: _Report, s: dict[str, Any]) -> None:
    chosen = {a["url"] for a in (s.get("freeagent") or {}).get("bank_accounts") or [] if a.get("chosen")}
    try:
        accounts = await _bank_accounts(server)
    except ToolError as exc:
        report.add("Bank accounts", "problem", str(exc))
        return
    if not chosen:
        report.add("Bank accounts", "problem", "None chosen, so no payments are matched to receipts",
                   "choose_bank_accounts with the business account(s)")
    for a in accounts:
        name = f"Bank account {a.get('name')}"
        if a["url"] not in chosen:
            if a.get("status") != "hidden" and not a.get("is_personal"):
                report.add(name, "look", "In FreeAgent but not used here",
                           "If the business pays from it: choose_bank_accounts")
            continue
        rows = server.service.db.bank_transactions([a["url"]])
        newest = max((r["dated_on"] for r in rows if r["dated_on"]), default=None)
        activity = a.get("latest_activity_date")
        if a.get("status") == "hidden":
            report.add(name, "look", "Used here, but hidden in FreeAgent", "update_bank_account, or choose another")
        elif not rows and not activity:
            report.add(name, "problem", "It has no payments in FreeAgent at all",
                       "Payments come from a bank feed or an uploaded statement, set up in FreeAgent itself: "
                       "Banking → the account → connect the bank feed, or Upload a statement. Then sync_freeagent")
        elif not rows:
            report.add(name, "problem", "FreeAgent has payments for it but none are here yet", "sync_freeagent")
        elif activity and newest and activity > newest and (_ago(newest) or 0) > 2:
            report.add(name, "look", f"FreeAgent has activity up to {activity}; the newest payment here is {newest}",
                       "sync_freeagent")
        elif (_ago(newest) or 0) > QUIET_DAYS:
            report.add(name, "look", f"No payments since {newest}",
                       "If there should be, its bank feed has probably stopped: reconnect it in FreeAgent → Banking "
                       "(banks ask for that every 90 days or so)")
        else:
            report.add(name, "ok", f"{len(rows)} payments, the newest {newest}")


# ---- the receipt folder and its sync ---------------------------------------


def _provider(path: Path) -> tuple[str, str, str]:
    """(name, its app, how to keep files on the Mac) of the drive a folder is in."""
    if setup_guide.icloud_relative(path) is not None:
        return "iCloud Drive", "", "right-click the folder in Finder → Keep Downloaded"
    try:
        top = path.resolve().relative_to(CLOUD_STORAGE.resolve()).parts[0]
    except (ValueError, IndexError, OSError):
        return ("Dropbox", "Dropbox", DRIVES["Dropbox"][2]) if "Dropbox" in path.parts else ("", "", "")
    return DRIVES.get(top.split("-")[0], (top, "", ""))


def _running(app: str) -> bool:
    return subprocess.run(["pgrep", "-x", app], capture_output=True).returncode == 0


def _drives() -> list[dict[str, Any]]:
    """Synced drives on this Mac, and where a Receipt Inbox could go in each."""
    found = []
    if setup_guide.icloud_available():
        inbox = setup_guide.ICLOUD_DRIVE / setup_guide.INBOX_NAME
        found.append({"drive": "iCloud Drive", "use": "icloud", "has_receipt_inbox": inbox.is_dir()})
    try:
        tops = sorted(p for p in CLOUD_STORAGE.iterdir() if p.is_dir() and not p.name.startswith("."))
    except OSError:
        tops = []
    for top in tops:
        kind, _, account = top.name.partition("-")
        # Google Drive's top folder is only a container: files go in My Drive
        base = top / "My Drive" if kind == "GoogleDrive" else top
        found.append(_compact({"drive": DRIVES.get(kind, (kind,))[0], "account": account, "use": str(base),
                               "has_receipt_inbox": (base / setup_guide.INBOX_NAME).is_dir()}))
    return found


def _waiting(inbox: Path) -> dict[str, Any]:
    """What's sitting in the folder now. Looks, never downloads or moves."""
    out: dict[str, Any] = {"ready": 0, "still_in_the_cloud": 0, "subfolders_not_read": []}
    oldest = None
    folders = [inbox]
    for child in inbox.iterdir():
        if child.is_dir() and not child.name.startswith("."):
            if child.name.lower() in ("bank", "expense"):
                folders.append(child)
            else:
                out["subfolders_not_read"].append(child.name)
    for folder in folders:
        for path in folder.iterdir():
            if path.is_dir():
                continue
            cloud = path.name.startswith(".") and path.name.endswith(".icloud")
            if path.name.startswith(".") and not cloud:
                continue
            st = path.stat()
            if cloud or getattr(st, "st_flags", 0) & SF_DATALESS:
                out["still_in_the_cloud"] += 1
            else:
                out["ready"] += 1
            oldest = min(oldest or st.st_mtime, st.st_mtime)
    out["oldest"] = datetime.fromtimestamp(oldest).isoformat(timespec="minutes") if oldest else None
    return out


async def _slow(fn: Any, *args: Any) -> Any:
    """A look at a cloud drive, which can hang when its app is stuck."""
    return await asyncio.wait_for(asyncio.to_thread(fn, *args), SLOW_DRIVE)


async def _folder_report(server: "McpServer", s: dict[str, Any]) -> _Report:
    report = _Report()
    inbox = Path(s["photo_inbox"]["path"])
    name, app, keep = _provider(inbox)
    try:
        exists = await _slow(inbox.is_dir)
        if not exists:
            report.add("Receipt folder", "problem", f"There's no folder at {inbox}",
                       "set_receipt_folder, or bring the folder back"
                       + (f" ({name}'s app may be signed out)" if name else ""))
            return report
        waiting = await _slow(_waiting, inbox)
    except (asyncio.TimeoutError, TimeoutError):
        report.add("Receipt folder", "problem", f"{name or 'The folder'} isn't answering",
                   f"Open {app or 'Finder'} and check it's signed in and syncing")
        return report
    except PermissionError:
        report.add("Receipt folder", "problem", "macOS isn't letting Receipt Bridge read it",
                   "System Settings → Privacy & Security → Files & Folders → Receipt Bridge: allow the folder")
        return report
    except OSError as exc:
        report.add("Receipt folder", "problem", f"It can't be read: {exc}")
        return report

    if not name:
        report.add("Receipt folder", "look", f"{inbox} is only on this Mac, so photos from a phone can't reach it",
                   "set_receipt_folder with a synced drive, unless files are only added on this Mac")
    else:
        report.add("Receipt folder", "ok", f"{inbox} (in {name})")
    if app and not await asyncio.to_thread(_running, app):
        report.add(f"{name} app", "problem", "It isn't running, so nothing new arrives", f"Open {app} and sign in")
    if not await asyncio.to_thread(os.access, inbox, os.W_OK):
        report.add("Receipt folder", "problem", "It can't be written to, so read photos can't be moved out")
    if not s["photo_inbox"].get("has_subfolders"):
        report.add("Bank and Expense folders", "look", "Missing: they say who paid for what's put in them",
                   "set_receipt_folder with make_subfolders: true")
    if waiting["still_in_the_cloud"]:
        report.add("Waiting to download", "look", f"{waiting['still_in_the_cloud']} file(s) are listed but still in "
                   f"{name or 'the cloud'}", f"Keep the folder on this Mac: {keep}" if keep else "")
    if waiting["ready"]:
        old = waiting["oldest"] and (time.time() - datetime.fromisoformat(waiting["oldest"]).timestamp()) > 600
        report.add("Waiting to be read", "look" if old else "ok",
                   f"{waiting['ready']} file(s), the oldest from {waiting['oldest']}", "check_now reads them" if old else "")
    if waiting["subfolders_not_read"]:
        report.add("Other folders inside", "look", "Not looked in: " + ", ".join(waiting["subfolders_not_read"][:10]),
                   "Only the folder itself, Bank and Expense are read")

    setup = s.get("setup") or {}
    fixed = setup.get("shortcut_saves_to")
    if setup.get("shortcut_url") and fixed and setup.get("icloud_inbox") != fixed:
        stray = 0
        try:
            stray_folder = setup_guide.ICLOUD_DRIVE / fixed
            if await _slow(stray_folder.is_dir):
                w = await _slow(_waiting, stray_folder)
                stray = w["ready"] + w["still_in_the_cloud"]
        except (OSError, asyncio.TimeoutError, TimeoutError):
            pass
        report.add("iPhone Shortcut", "problem" if stray else "look",
                   f"The Receipt Bridge Shortcut always saves to iCloud Drive › {fixed}, and this Mac is watching "
                   "somewhere else" + (f". {stray} file(s) are sitting there unread" if stray else ""),
                   "Either set_receipt_folder with location icloud, or on the iPhone save photos into the watched "
                   "folder with that drive's own app")
    return report


@tool("check_receipt_folder",
      "Why photos aren't arriving (the sync): whether the watched folder exists and is in iCloud Drive, "
      "Google Drive, Dropbox or OneDrive, whether that drive's app is running, what's waiting or still "
      "in the cloud, whether the iPhone Shortcut saves to the same place, and the last photo that came in. "
      "Also lists the synced drives on this Mac (`use` is what set_receipt_folder takes). Changes nothing.",
      read_only=True, level="admin")
async def _check_folder(server: "McpServer", args: dict[str, Any]) -> Any:
    s = await server.api.call("GET", "/api/state")
    report = await _folder_report(server, s)
    photos = [r for r in server.service.db.list_receipts() if r["source"] == "photo"]
    last = max(photos, key=lambda r: r["id"], default=None)
    try:
        drives: Any = await _slow(_drives)
    except (asyncio.TimeoutError, TimeoutError):
        drives = "A cloud drive isn't answering, so they couldn't be listed"
    return _compact({
        "watching": s["photo_inbox"]["path"], "archive": s["photo_inbox"]["archive"],
        "iphone_shortcut": (s.get("setup") or {}).get("shortcut_url"),
        "last_photo_received": {"receipt_id": last["id"], "supplier": last["vendor"],
                                "added": last["created_at"]} if last else None,
        "drives_on_this_mac": drives, **report.result()})


@tool("set_receipt_folder",
      "Changes which folder is watched for receipt photos and files. `location`: icloud, or a full folder "
      "path such as a synced drive from check_receipt_folder; a Receipt Inbox with Bank and Expense in it is "
      "made there, or used if there already. `exact: true` watches that very folder instead. `archive` "
      "moves where read receipts are kept. `make_subfolders` only adds Bank and Expense to the folder in "
      "use. Files in the old folder stay where they are.",
      {"location": _s("icloud, or a full folder path"), "exact": {"type": "boolean"},
       "archive": _s("A full folder path"), "make_subfolders": {"type": "boolean"}},
      read_only=False, level="admin")
async def _set_folder(server: "McpServer", args: dict[str, Any]) -> Any:
    if not any(args.get(k) for k in ("location", "archive", "make_subfolders")):
        raise ToolError("Say what to change: location, archive or make_subfolders")
    before = (await server.api.call("GET", "/api/state"))["photo_inbox"]
    location = args.get("location")
    if location and args.get("exact") and location != "icloud":
        await server.api.call("POST", "/api/settings/folders", body={"inbox": location})
    elif location:
        await server.api.call("POST", "/api/setup/inbox", body={"location": location})
    if args.get("archive"):
        await server.api.call("POST", "/api/settings/folders", body={"archive": args["archive"]})
    if args.get("make_subfolders"):
        await server.api.call("POST", "/api/settings/folders/create-subfolders")
    s = await server.api.call("GET", "/api/state")
    now = s["photo_inbox"]
    return {"watching": now["path"], "archive": now["archive"],
            "before": {"watching": before["path"], "archive": before["archive"]},
            **(await _folder_report(server, s)).result()}


SECRETS = re.compile(r"(?i)\b(code|state|token|t|key|secret|access_token|refresh_token|client_secret)=[^\s&\"']+")
LONG_SECRET = re.compile(r"\b(Bearer\s+|ya29\.|1//)[\w.\-/+=]+")


def _scrub(line: str) -> str:
    """Sign-in codes and keys out of a log line (Google's redirect is logged)."""
    return LONG_SECRET.sub("<hidden>", SECRETS.sub(lambda m: f"{m.group(1)}=<hidden>", line))


@tool("get_app_log",
      "The end of the app's own log, for the detail behind an error. `search` keeps only lines with those "
      "words (e.g. error, freeagent, an account's name). Sign-in codes and keys are hidden.",
      {"lines": {"type": "integer", "minimum": 1, "maximum": 500, "description": "Default 80"},
       "search": _s("Words to look for")}, read_only=True, level="admin")
async def _app_log(server: "McpServer", args: dict[str, Any]) -> Any:
    path = server.service.config.data_dir / "app.log"

    def read() -> list[str]:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 2_000_000))
            return f.read().decode("utf-8", "replace").splitlines()

    try:
        lines = await asyncio.to_thread(read)
    except OSError:
        raise ToolError("There's no log yet") from None
    search = (args.get("search") or "").lower()
    if search:
        lines = [line for line in lines if search in line.lower()]
    return "\n".join(_scrub(line)[:600] for line in lines[-int(args.get("lines") or 80):]) or "Nothing found"


# ---- settings -----------------------------------------------------------------


async def _settings_now(server: "McpServer") -> dict[str, Any]:
    s = await server.api.call("GET", "/api/state")
    fa = s.get("freeagent") or {}
    prefs = s.get("notification_prefs") or {}
    journey = s.get("tfl_journey") or {}
    return {
        "auto_scan": s.get("auto_scan"), "auto_update": (s.get("update") or {}).get("auto"),
        "label_filed": s.get("label_filed"), "theme": s.get("theme"),
        "open_at_login": (s.get("open_at_login") or {}).get("enabled"),
        "waiting_days": fa.get("waiting_days"), "archive_delete_days": s.get("archive_delete_days"),
        "vat_scheme": (fa.get("vat") or {}).get("scheme"),
        "vat_scheme_in_freeagent": (fa.get("vat") or {}).get("freeagent_scheme"),
        "notify_enabled": prefs.get("enabled"), "notify_frequency": prefs.get("frequency"),
        "notify_categories": prefs.get("categories"), "notifications_allowed_by_macos": s.get("notifications"),
        "tfl_receipts": s.get("tfl_receipts"), "tfl_usual_journey": journey,
        "receipt_folder": s["photo_inbox"]["path"], "archive_folder": s["photo_inbox"]["archive"],
        "export_folder": s.get("export_dir"),
        "gmail_accounts": [a["email"] for a in s.get("accounts") or []],
        "freeagent_connected": fa.get("connected"), "freeagent_environment": fa.get("environment"),
        "bank_accounts": [{"name": a.get("name"), "url": a["url"], "used_here": a.get("chosen")}
                          for a in fa.get("bank_accounts") or []],
        "setup_guide_done": (s.get("setup") or {}).get("done"),
    }


@tool("get_settings", "Every Receipt Bridge setting as it is now, with the folders, connected accounts and bank "
      "accounts in use.", read_only=True, level="admin")
async def _get_settings(server: "McpServer", args: dict[str, Any]) -> Any:
    return await _settings_now(server)


_SIMPLE = ("auto_scan", "auto_update", "label_filed", "theme", "open_at_login", "waiting_days", "archive_delete_days",
           "notify_enabled", "notify_frequency", "notify_categories", "tfl_receipts", "tfl_from", "tfl_to",
           "tfl_reason", "tfl_return")


@tool("update_settings",
      "Changes Receipt Bridge's settings; only the ones given. Answers with each one's value before and "
      "after. `vat_scheme` corrects what FreeAgent reports (it only says the scheme first registered with) "
      "and changes nothing in FreeAgent; \"from freeagent\" goes back to FreeAgent's. Careful: a shorter "
      "`archive_delete_days` straight away deletes, for good, ignored and unreadable receipts older than that.",
      {"vat_scheme": _s("How VAT is handled when filing", enum=["standard", "cash accounting", "flat rate",
                                                               "not registered", "from freeagent"]),
       "auto_scan": {"type": "boolean", "description": "Look for receipts automatically"},
       "auto_update": {"type": "boolean", "description": "Install updates automatically"},
       "label_filed": {"type": "boolean", "description": "Label emails in Gmail when their receipt is filed"},
       "waiting_days": {"type": "integer", "minimum": 1, "maximum": 90,
                        "description": "Days a receipt waits for its bank payment before it's flagged"},
       "archive_delete_days": {"type": "integer", "minimum": 0, "maximum": 3650,
                               "description": "Delete archived receipts after this many days; 0 never"},
       "open_at_login": {"type": "boolean"},
       "theme": _s("Appearance", enum=["system", "light", "dark"]),
       "notify_enabled": {"type": "boolean"},
       "notify_frequency": _s("", enum=["instant", "hourly", "daily"]),
       "notify_categories": {"type": "object", "additionalProperties": {"type": "boolean"},
                             "description": "new, filed, problems, updates: true or false"},
       "tfl_receipts": {"type": "boolean", "description": "Make travel records for TfL payments"},
       "tfl_from": _s("Usual journey start"), "tfl_to": _s("Usual journey end"),
       "tfl_reason": _s("Usual reason for travel"), "tfl_return": {"type": "boolean"},
       "setup_guide_done": {"type": "boolean", "description": "false shows the first-run guide again"}},
      read_only=False, level="admin")
async def _update_settings(server: "McpServer", args: dict[str, Any]) -> Any:
    if not args:
        raise ToolError("Say which settings to change")
    unknown = set(args) - {*_SIMPLE, "vat_scheme", "setup_guide_done"}
    if unknown:
        raise ToolError("Not settings: " + ", ".join(sorted(unknown)))
    before = await _settings_now(server)
    simple = {k: args[k] for k in _SIMPLE if k in args}
    if simple:
        await server.api.call("POST", "/api/settings", body=simple)
    if "vat_scheme" in args:
        scheme = "" if args["vat_scheme"] == "from freeagent" else args["vat_scheme"]
        await server.api.call("POST", "/api/freeagent/vat-scheme", body={"scheme": scheme})
    if "setup_guide_done" in args:
        await server.api.call("POST", "/api/setup/done", body={"done": args["setup_guide_done"]})
    after = await _settings_now(server)
    changed = {k: {"before": before[k], "now": v} for k, v in after.items() if before[k] != v}
    return {"changed": changed} if changed else {"changed": {}, "note": "Those were already set that way"}


# ---- connections ----------------------------------------------------------------


@tool("connect_freeagent",
      "Opens FreeAgent's sign-in page in the user's browser, to connect a company or sign in again. The "
      "user signs in and approves there (with a login for the right company); then use check_setup. "
      "Connecting a different company clears the old one's categories and chosen payments here.",
      read_only=False, level="admin")
async def _connect_freeagent(server: "McpServer", args: dict[str, Any]) -> Any:
    await server.api.call("POST", "/api/freeagent/connect")
    return {"opened": "FreeAgent's sign-in page, in the user's browser on this Mac",
            "next": "Ask the user to sign in and approve within ten minutes and say when it's done, then check_setup. "
                    "For a new company: choose_bank_accounts after that."}


@tool("disconnect_freeagent",
      "Disconnects FreeAgent from Receipt Bridge: forgets the sign-in, the payments read and which bank "
      "accounts were chosen. Nothing in FreeAgent changes. Not needed just to sign in again "
      "(connect_freeagent does that).", read_only=False, destructive=True, level="admin")
async def _disconnect_freeagent(server: "McpServer", args: dict[str, Any]) -> Any:
    return await server.api.call("POST", "/api/freeagent/disconnect")


@tool("connect_gmail",
      "Opens Google's sign-in page in the user's browser, to add a Gmail account, or with `email` to sign "
      "an existing one in again. `scan_from`: for a new account, how far back to look for receipts. The "
      "user has five minutes to sign in; then use check_setup.",
      {"email": _s("The account to sign in again"), "scan_from": _DATE}, read_only=False, level="admin")
async def _connect_gmail(server: "McpServer", args: dict[str, Any]) -> Any:
    answer = await server.api.call("POST", "/api/accounts/connect", body={
        "email": args.get("email"), "scan_from": args.get("scan_from")})
    if not answer.get("started"):
        return {"note": "A Google sign-in is already open in the browser: finish that one first"}
    return {"opened": "Google's sign-in page, in the user's browser on this Mac",
            "next": "Ask the user to sign in, choosing the account, and say when it's done; then check_setup"}


@tool("disconnect_gmail", "Removes a Gmail account from Receipt Bridge. Receipts already collected stay.",
      {"email": _s("The account")}, ["email"], read_only=False, destructive=True, level="admin")
async def _disconnect_gmail(server: "McpServer", args: dict[str, Any]) -> Any:
    answer = await server.api.call("POST", "/api/accounts/disconnect", body={"email": args["email"]})
    if not answer.get("removed"):
        raise ToolError(f"{args['email']} isn't connected")
    return answer


# ---- bank accounts ----------------------------------------------------------------


@tool("choose_bank_accounts",
      "Which FreeAgent bank accounts Receipt Bridge matches receipts to: the whole list, replacing the one "
      "in use (get_settings shows it). Reads their payments afterwards.",
      {"urls": {"type": "array", "items": {"type": "string"},
                "description": "FreeAgent URLs of every account to use, including ones to keep"}},
      ["urls"], read_only=False, level="admin")
async def _choose_banks(server: "McpServer", args: dict[str, Any]) -> Any:
    now = await _settings_now(server)
    known = {a["url"]: a["name"] for a in now["bank_accounts"]}
    unknown = [u for u in args["urls"] if u not in known]
    if unknown:
        raise ToolError(f"Not a bank account Receipt Bridge knows: {', '.join(unknown)}. If it's new in FreeAgent, "
                        "sync_freeagent first. Known: " + "; ".join(f"{n} {u}" for u, n in known.items()))
    await server.api.call("POST", "/api/freeagent/accounts", body={"urls": args["urls"]})
    result = await _queued(server, {}, "Reading the payments")
    return {"using": [known[u] for u in args["urls"]],
            "before": [a["name"] for a in now["bank_accounts"] if a["used_here"]], **result}


@tool("add_bank_account",
      "Adds a bank account to the company in FreeAgent itself (a real change to the books: confirm the "
      "name, type and opening balance first). `opening_balance` is what was in it on FreeAgent's start date, "
      "or 0 if opened since. `use_here` also matches receipts to it. The account number, sort code and the "
      "bank feed are added by the user in FreeAgent → Banking afterwards; without a feed or an uploaded "
      "statement no payments arrive.",
      {"name": _s("e.g. Starling current account"),
       "type": _s("Default bank", enum=["bank", "credit card"]),
       "opening_balance": {"type": "number"}, "currency": _s("Default GBP"),
       "bank_name": _s("e.g. Starling"), "last_four": _s("A credit card's last four digits (needed for a card)"),
       "is_personal": {"type": "boolean", "description": "Default false: the business's own account"},
       "use_here": {"type": "boolean", "description": "Default false"}},
      ["name", "opening_balance"], read_only=False, level="admin")
async def _add_bank(server: "McpServer", args: dict[str, Any]) -> Any:
    same = [a for a in await _bank_accounts(server)
            if (a.get("name") or "").strip().lower() == args["name"].strip().lower()]
    if same:
        raise ToolError(f"FreeAgent already has a bank account called {same[0]['name']} ({same[0]['url']}, "
                        f"{same[0].get('status')}). Use that one, or choose another name.")
    added = await server.api.call("POST", "/api/freeagent/bank-accounts", body=args)
    result = await _queued(server, {}, "Reading FreeAgent")
    return {"added": added, **result,
            "next": "The user connects its bank feed (or uploads a statement) in FreeAgent → Banking, then "
                    "sync_freeagent and check_setup"}


@tool("update_bank_account",
      "Changes a bank account in FreeAgent itself: rename it, hide it or bring it back, or mark it "
      "personal. An account can't be deleted from here.",
      {"url": _s("The account's FreeAgent URL"), "name": _s("New name"),
       "status": _s("", enum=["active", "hidden"]), "bank_name": _s(""), "is_personal": {"type": "boolean"}},
      ["url"], read_only=False, level="admin")
async def _update_bank(server: "McpServer", args: dict[str, Any]) -> Any:
    before = next((a for a in await _bank_accounts(server) if a["url"] == args["url"]), None)
    if before is None:
        raise ToolError("FreeAgent has no bank account with that URL")
    now = await server.api.call("POST", "/api/freeagent/bank-accounts/update", body=args)
    return {"before": before, "now": now, **await _queued(server, {}, "Reading FreeAgent")}


# ---- email rules -------------------------------------------------------------------


_RULE_FIELDS = {
    "name": _s("The supplier's name"), "enabled": {"type": "boolean"},
    "domain": _s("Who the emails come from, e.g. openai.com"),
    "subject": _s("Words the subject must have; empty for any"),
    "mentions": _s("Words the email must have, when many suppliers share a sender; empty for none"),
    "paid_with": _s("business, personal, or a bank account's FreeAgent URL"),
    "vat_treatment": _s("", enum=["printed", "reverse_charge"]),
}


@tool("get_email_rule", "One email rule (a recurring supplier in Settings → Email) and its settings. "
      "list_recurring_suppliers has the ids.", {"id": _s("The rule's id")}, ["id"], read_only=True, level="admin")
async def _get_rule(server: "McpServer", args: dict[str, Any]) -> Any:
    return await server.api.call("GET", _rule_path(args["id"]))


def _rule_path(rule_id: str, action: str = "") -> str:
    if not re.fullmatch(r"[\w-]+", str(rule_id)):
        raise ToolError("That isn't a rule's id")
    return f"/api/suppliers/{rule_id}" + (f"/{action}" if action else "")


@tool("test_email_rule",
      "Tries an email rule against Gmail without saving: how many emails it matches in the last year, and "
      "what it reads from the newest. Give changed settings to try them first, or just the id to see why a "
      "supplier's receipts aren't arriving.",
      {"id": _s("The rule's id"), **{k: v for k, v in _RULE_FIELDS.items() if k != "vat_treatment"}}, ["id"],
      read_only=True, level="admin")
async def _test_rule(server: "McpServer", args: dict[str, Any]) -> Any:
    return await server.api.call("POST", _rule_path(args["id"], "check"), body=_drop(args, "id"))


@tool("update_email_rule",
      "Changes an email rule: switch it on or off (`enabled`), or which emails it matches and how it's "
      "paid. Only what's given changes; test_email_rule first when the matching changes. Emails it now "
      "matches are collected straight away.",
      {"id": _s("The rule's id"), **_RULE_FIELDS}, ["id"], read_only=False, level="admin")
async def _update_rule(server: "McpServer", args: dict[str, Any]) -> Any:
    changes = _drop(args, "id")
    if not changes:
        raise ToolError("Say what to change")
    before = await server.api.call("GET", _rule_path(args["id"]))
    after = await server.api.call("POST", _rule_path(args["id"], "edit"), body=changes)
    return {"before": before, "now": after}


_CHOICES = {
    "type": "object", "additionalProperties": True,
    "description": "name, domain, subject (the fixed words), mentions, currency, paid_with (business, personal or a bank "
                   "account URL), use_attachment (its PDF is the receipt), vat_treatment (printed or reverse_charge); "
                   "and from the candidates: amount_pattern + amount_source (the total), vat_pattern + vat_source, "
                   "reference_pattern + reference_source (each candidate's `pattern` and `source`)"}


@tool("try_new_email_rule",
      "Works out a rule for a new recurring supplier from one of its emails (search_emails finds the id). "
      "First without `choices`: lists the sender, subject words and the amounts, VAT figures and references "
      "found, each with its pattern. Then with `choices`: shows what the rule would read and how many "
      "emails it matches. Saves nothing.",
      {"message_id": _s("The example email"), "account": _s("The Gmail account it's in"), "choices": _CHOICES},
      ["message_id"], read_only=True, level="admin")
async def _try_rule(server: "McpServer", args: dict[str, Any]) -> Any:
    body = {"message_id": args["message_id"], "account": args.get("account") or "", "choices": args.get("choices") or {}}
    return await server.api.call("POST", "/api/suppliers/" + ("preview" if args.get("choices") else "analyse"), body=body)


@tool("add_email_rule",
      "Saves a new recurring supplier, whose emailed receipts are then collected automatically (and past "
      "ones straight away). Try the same `choices` with try_new_email_rule first.",
      {"message_id": _s("The example email"), "account": _s("The Gmail account it's in"), "choices": _CHOICES},
      ["message_id", "choices"], read_only=False, level="admin")
async def _add_rule(server: "McpServer", args: dict[str, Any]) -> Any:
    have = {str(r.get("name") or "").lower(): r.get("id") for r in await server.api.call("GET", "/api/suppliers")}
    name = str(args["choices"].get("name") or "").strip().lower()
    if name in have:
        raise ToolError(f"There's already a rule called that ({have[name]}): update_email_rule changes it")
    return await server.api.call("POST", "/api/suppliers", body={
        "message_id": args["message_id"], "account": args.get("account") or "", "choices": args["choices"]})


@tool("delete_email_rule",
      "Deletes an email rule. Receipts it collected stay. Answers with `undo`: give that back as `undo` to "
      "restore it. To pause one, use update_email_rule with enabled: false.",
      {"id": _s("The rule's id"), "undo": _s("From an earlier delete, to bring that rule back")},
      read_only=False, destructive=True, level="admin")
async def _delete_rule(server: "McpServer", args: dict[str, Any]) -> Any:
    if args.get("undo"):
        return await server.api.call("POST", "/api/suppliers/restore", body={"undo": args["undo"]})
    if not args.get("id"):
        raise ToolError("Say which rule: id")
    return await server.api.call("POST", _rule_path(args["id"], "delete"))


# ---- updating the app ----------------------------------------------------------------


@tool("update_app",
      "Looks for a new version of Receipt Bridge; with `install: true`, installs it and restarts the app "
      "(this connection comes back by itself).",
      {"install": {"type": "boolean"}}, read_only=False, level="admin")
async def _update_app(server: "McpServer", args: dict[str, Any]) -> Any:
    await server.api.call("POST", "/api/updates/check")
    for _ in range(40):
        update = (await server.api.call("GET", "/api/state"))["update"]
        if not update.get("checking"):
            break
        await asyncio.sleep(0.5)
    if not args.get("install") or not update.get("available"):
        return _compact({k: update.get(k) for k in ("current", "latest", "available", "notes", "error")})
    await server.api.call("POST", "/api/updates/install")
    return {"installing": update.get("latest"), "note": "The app restarts when it's done, in a minute or two"}
