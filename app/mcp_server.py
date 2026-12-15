"""Claude's way in: the app as an MCP server (Settings → Claude).

Optional and off until you turn it on. Then the app answers the Model Context
Protocol on `POST /mcp` (JSON-RPC 2.0, the "streamable HTTP" transport in
plain-JSON mode), and `app/mcp_bridge.py` relays a stdio client — Claude
Desktop, Claude Code — to it. Claude can then look through receipts, the bank
statement and FreeAgent to audit, check and answer questions about the books,
keep them, and (at the top level) set the app up.

How it stays honest with the UI. Every tool that changes something calls the
app's own `/api/` routes in-process (see `_Api`), so it gets exactly the
validation, queueing and error messages the window gets, and anything the
window can do is reachable (`call_api` covers what has no tool of its own).
Reading tools shape the answers for a model: the cheap text read on this Mac
first (`get_receipt_text`), the picture only when it's worth it
(`get_receipt_image`).

Access. A slider, each level including the ones before it (`LEVELS`):

- off: nothing is read or done.
- bookkeeper: the day's work. Receipts, the bank feed, emails; filing,
  linking, approving, undoing. No accounts, tax or anything else read
  straight from FreeAgent, and no settings.
- accountant: also reads anything in FreeAgent (profit, tax returns, past
  years). It changes nothing more than a bookkeeper.
- admin: also every setting, the connections, the bank accounts and a check
  of what's wrong, for first-run setup and troubleshooting.

Each tool needs one level. Every tool is always listed, saying which; calling
one that's above the slider runs nothing and answers with what to tell the
user (`_needs_permission`), so Claude explains instead of giving up, and the
same call works as soon as they move it, with no reconnecting. `call_api`
would be a way round that, so each route has a level too, and one that isn't
listed (`BOOKKEEPER_API`) needs admin: a new route is never exposed lower
down by being forgotten. Nothing here can change the level.
Requests need the key in `data/mcp.json`, which only this Mac's user can
read, and a JSON content type, so a web page can't drive it.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlencode

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
BRIDGE = Path(__file__).resolve().parent / "mcp_bridge.py"

LEVELS = ("off", "bookkeeper", "accountant", "admin")        # the slider, in order
LEVEL_NAMES = {"off": "Off", "bookkeeper": "Bookkeeper", "accountant": "Accountant", "admin": "Admin"}
LEVEL_ABOUT = {
    "bookkeeper": "receipts, the bank feed and emails, and filing them",
    "accountant": "reading anything in FreeAgent: profit, tax returns, past years",
    "admin": "Receipt Bridge's settings, connections, bank accounts and email rules",
}
# 1.2.48 and 1.2.49 had read / full. Nobody gets more than they chose: read
# only could change nothing and every level now can, so it's chosen again;
# full becomes Accountant (Admin is new, so turned on by hand).
OLD_LEVELS = {"read": "off", "full": "accountant"}
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SERVER_NAME = "receipt-bridge"

# Never reachable through call_api, at any level: what would wipe the app,
# change Claude's own access, swap the app's keys, or open a dialog on the Mac
# that nobody is looking at (the request would hang until it was answered).
BLOCKED_API = (
    re.compile(r"^/api/reset"),
    re.compile(r"^/api/licence"),
    re.compile(r"^/api/settings/mcp"),
    re.compile(r"/choose(-folder)?$"),
    re.compile(r"^/api/statement/add-file$"),
)

# What call_api may use as a bookkeeper (and an accountant: FreeAgent's
# accounts aren't behind any /api/ route). Everything else needs admin.
BOOKKEEPER_API = tuple((method, re.compile(path)) for method, path in (
    ("GET", r"/api/state"),
    ("GET", r"/api/about(/licence)?"),
    ("GET", r"/api/receipts"),
    ("GET", r"/api/receipts/\d+/(page/\d+|original|pdf)"),
    ("POST", r"/api/receipts/\d+/(fields|payment|remove-from-payment|retry|download|tidy|unfile|update-claim)"),
    ("POST", r"/api/receipts/(status|file|unfile)"),
    ("GET", r"/api/supplier-names"),
    ("GET", r"/api/suppliers(/[\w-]+)?"),
    ("GET", r"/api/emails(/[\w-]+(/pdf|/supplier-receipt)?)?"),
    ("POST", r"/api/emails/(known|rules|ignore)"),
    ("POST", r"/api/emails/[\w-]+/(add|supplier-receipt)"),
    ("GET", r"/api/statement(/tfl-preview)?"),
    ("POST", r"/api/statement/(payment|explain|payment-reset|update-explanation|approve|remove-explanation"
             r"|unexplain|no-receipt|use-suggestion|tfl-receipt|find-emails)"),
    ("GET", r"/api/tfl/stations"),
    ("GET", r"/api/freeagent/categories"),
    ("POST", r"/api/freeagent/sync"),
    ("POST", r"/api/(check-now|scan|export|reveal)"),
))


def api_level(method: str, path: str) -> str:
    """The lowest level that may call this route through call_api."""
    return ("bookkeeper" if any(m == method and p.fullmatch(path) for m, p in BOOKKEEPER_API) else "admin")


def allows(level: str, needed: str) -> bool:
    return LEVELS.index(level) >= LEVELS.index(needed) > 0


class NeedsPermission(Exception):
    """Something above the slider: explained to the user, not an error."""

    def __init__(self, needed: str):
        super().__init__(needed)
        self.needed = needed


def _needs_permission(needed: str, level: str) -> dict[str, Any]:
    name = LEVEL_NAMES[needed]
    return {
        "needs_permission": name,
        "permission_now": LEVEL_NAMES[level],
        "nothing_was_done": True,
        "tell_the_user": (f"This needs the {name} permission ({LEVEL_ABOUT[needed]}). To allow it, open Receipt "
                          f"Bridge → Settings → Claude and move the slider to {name}."),
        "then": ("Explain that in your own words and offer to carry on. Once they've moved it, make the same call "
                 "again: it works straight away, with nothing to reconnect. Meanwhile, help with whatever their "
                 "current permission covers."),
    }


MAX_TEXT = 60_000          # characters of JSON or text in one answer
IMAGE_EDGE = 1568          # longest side of a picture sent to Claude (its own limit)

INSTRUCTIONS = """\
Receipt Bridge is the user's bookkeeping helper for a UK business on \
FreeAgent (a sole trader or a limited company: get_overview says which; tax \
works very differently for each). It collects receipts (iPhone photos and \
Gmail), reads them on this Mac, matches each to a bank payment in FreeAgent \
and files it there.

Words: a *receipt* (id: a number) is a document in the app. A *payment* is a \
FreeAgent bank transaction (id: its FreeAgent URL). *Filing* links a receipt \
to its payment in FreeAgent (a bank explanation with the receipt attached) or \
claims it as an expense (paid personally). The *statement* (Bank Feed) lists \
the business account's payments and whether each has a receipt.

Working well:
- Start with get_overview. Use get_statement for "what's missing / not \
explained", list_receipts / get_receipt for the receipts themselves.
- For what a receipt says, call get_receipt_text first: the text already read \
on this Mac, free and quick. When it comes back with `unsure` (the Mac \
doubted the total, date, supplier or VAT), or the text is missing or garbled, \
look at the receipt with get_receipt_image and decide from the picture. \
list_unsure_receipts lists every receipt the Mac wasn't sure about. With the \
user's go-ahead, update_receipt fixes what you found (and `checked: true` \
settles the doubts).
- Amounts are in the receipt's currency; payments are in the bank account's \
(GBP). Money out is negative on the statement.
- Changes (filing, explaining, editing a receipt) are real accounting entries \
in FreeAgent. Say what you'll change and get the user's go-ahead first, \
unless they asked for exactly that. Most have an undo (unfile_receipts, \
undo_payment_explanation). Slow work is queued; tools that queue wait for it \
and report how it went.
- Permissions: the user sets a slider in Receipt Bridge → Settings → Claude. \
Bookkeeper: receipts, the bank feed, emails and filing. Accountant: also \
reading anything in FreeAgent. Admin: also the app's settings, connections, \
bank accounts and email rules. get_overview's `claude_access` says where it \
is. Every tool is listed whatever the slider says. When something needs more \
you get `needs_permission`: don't just refuse. Explain what moving the slider \
would allow and how to do it, then try again when they have. Only the user \
can move it. Don't work round it, e.g. by estimating a year's profit from \
receipts.

With the Accountant permission:
- Tax: get_tax_returns for returns, what's due and when (self assessment, \
VAT with its box figures, corporation tax and final accounts for a company); \
get_tax_year for a year's figures (profit, every category's total, capital \
assets, balance sheet, VAT, payroll); compare_tax_years puts years side by \
side. freeagent_get reads anything else in FreeAgent and never changes it. \
You aren't the user's accountant: give reasoning and figures, say what to \
confirm with them, and don't present estimates as FreeAgent's figures.

With the Admin permission (first-run setup, or finding out what's wrong, \
perhaps for someone who isn't technical):
- Start with check_setup: what's wrong and how to fix it. check_receipt_folder \
is for photos that don't arrive (iCloud Drive, Google Drive…); get_app_log \
has the detail behind an error; get_settings shows every setting.
- Say what you'll change and what it was before, and get a go-ahead. Go one \
step at a time, then check again. Disconnecting FreeAgent forgets which bank \
accounts were chosen.
- Signing in to FreeAgent or Google, and any password or code, is the \
user's to do in their browser: the connect tools only open the page. Never \
ask for a password, a bank account number or a sort code.
- FreeAgent can't change the company's own details, VAT registration or bank \
feeds from here: say where they are in FreeAgent instead.
- When setup is done, suggest moving the slider back down.
"""


# ---- in-process calls to the app's own API ----------------------------------


class ApiError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


class _Api:
    """Calls the FastAPI app's own routes without a socket: an ASGI request
    straight into the app, with the per-launch token, as the UI would."""

    def __init__(self, app: Any, token: str):
        self.app = app
        self.token = token

    async def call(self, method: str, path: str, query: dict[str, Any] | None = None,
                   body: Any = None, raw: bytes | None = None) -> Any:
        status, headers, data = await self.request(method, path, query, body, raw)
        kind = headers.get("content-type", "")
        if status >= 400:
            detail = data.decode("utf-8", "replace")
            try:
                parsed = json.loads(detail)
                detail = parsed.get("detail") or parsed.get("error") or detail
            except ValueError:
                pass
            raise ApiError(status, str(detail))
        if "json" in kind:
            return json.loads(data or b"null")
        return {"content_type": kind, "bytes": len(data)}

    async def request(self, method: str, path: str, query: dict[str, Any] | None = None,
                      body: Any = None, raw: bytes | None = None) -> tuple[int, dict[str, str], bytes]:
        payload = raw if raw is not None else (b"" if body is None else json.dumps(body).encode())
        query = {k: ("true" if v is True else "false" if v is False else v)
                 for k, v in (query or {}).items() if v is not None}
        headers = [(b"host", b"127.0.0.1"), (b"x-receipt-bridge", self.token.encode())]
        if body is not None:
            headers.append((b"content-type", b"application/json"))
        headers.append((b"content-length", str(len(payload)).encode()))
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "method": method.upper(), "scheme": "http", "path": path,
            "raw_path": path.encode(), "query_string": urlencode(query, doseq=True).encode(),
            "root_path": "", "headers": headers, "client": ("127.0.0.1", 0),
            "server": ("127.0.0.1", 80), "state": {},
        }
        sent = False

        async def receive() -> dict[str, Any]:
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": payload, "more_body": False}
            await asyncio.sleep(3600)
            return {"type": "http.disconnect"}

        status = 500
        out_headers: dict[str, str] = {}
        chunks: list[bytes] = []

        async def send(message: dict[str, Any]) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                out_headers.update({k.decode().lower(): v.decode() for k, v in message.get("headers", [])})
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))

        await self.app(scope, receive, send)
        return status, out_headers, b"".join(chunks)


# ---- settings and the key ---------------------------------------------------


def settings_file(data_dir: Path) -> Path:
    return data_dir / "mcp.json"


def read_settings(data_dir: Path) -> dict[str, Any]:
    try:
        return json.loads(settings_file(data_dir).read_text())
    except (OSError, ValueError):
        return {}


def write_settings(data_dir: Path, **changes: Any) -> dict[str, Any]:
    """data/mcp.json: {key, url}, readable by this Mac's user only. The
    bridge reads it to find the app and prove it may talk to it."""
    current = read_settings(data_dir)
    current.update(changes)
    path = settings_file(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(current, f, indent=2)
    os.replace(tmp, path)
    return current


def ensure_key(data_dir: Path, fresh: bool = False) -> str:
    key = read_settings(data_dir).get("key")
    if fresh or not key:
        key = secrets.token_urlsafe(32)
        write_settings(data_dir, key=key)
    return key


def publish_url(data_dir: Path, url: str) -> None:
    """Where this launch is listening (the port can differ when 8765 is taken)."""
    try:
        write_settings(data_dir, url=url.rstrip("/") + "/mcp")
    except OSError as exc:
        log.warning("couldn't write %s: %s", settings_file(data_dir), exc)


def bridge_command() -> list[str]:
    """How a client starts the bridge: this folder's Python and the script."""
    venv = ROOT / ".venv" / "bin" / "python"
    return [str(venv if venv.exists() else Path(sys.executable)), str(BRIDGE)]


CLAUDE_DESKTOP_CONFIG = Path.home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"


def claude_desktop_status(config_path: Path = CLAUDE_DESKTOP_CONFIG) -> dict[str, Any]:
    installed = config_path.parent.is_dir()
    entry = None
    if config_path.exists():
        try:
            entry = (json.loads(config_path.read_text() or "{}").get("mcpServers") or {}).get(SERVER_NAME)
        except ValueError:
            entry = None
    command = bridge_command()
    return {
        "installed": installed,
        "added": bool(entry),
        "current": bool(entry and [entry.get("command"), *(entry.get("args") or [])] == command),
    }


def add_to_claude_desktop(config_path: Path = CLAUDE_DESKTOP_CONFIG) -> None:
    """Adds (or updates) Receipt Bridge in Claude Desktop's own config,
    leaving every other entry as it was. The old file is kept as .bak."""
    data: dict[str, Any] = {}
    if config_path.exists():
        text = config_path.read_text()
        try:
            data = json.loads(text or "{}")
        except ValueError as exc:
            raise ValueError(f"Claude Desktop's settings file isn't valid JSON, so it was left alone: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("Claude Desktop's settings file isn't what was expected, so it was left alone")
        config_path.with_suffix(".json.bak").write_text(text)
    command = bridge_command()
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError("Claude Desktop's mcpServers setting isn't what was expected, so it was left alone")
    servers[SERVER_NAME] = {"command": command[0], "args": command[1:]}
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(data, indent=2) + "\n")


def claude_code_command() -> str:
    import shlex
    return "claude mcp add --scope user receipt-bridge -- " + " ".join(shlex.quote(p) for p in bridge_command())


# ---- tools ------------------------------------------------------------------


Handler = Callable[["McpServer", dict[str, Any]], Awaitable[Any]]


class Tool:
    def __init__(self, name: str, description: str, properties: dict[str, Any] | None = None,
                 required: list[str] | None = None, *, read_only: bool, destructive: bool = False,
                 level: str = "bookkeeper", handler: Handler):
        assert level in LEVELS[1:]
        self.level = level
        self.name = name
        self.description = description
        self.schema = {"type": "object", "properties": properties or {}, "additionalProperties": False}
        if required:
            self.schema["required"] = required
        self.read_only = read_only
        self.destructive = destructive
        self.handler = handler

    def listing(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "title": self.name.replace("_", " ").capitalize(),
            "description": self.description + (
                "" if self.level == "bookkeeper" else f" Needs the {LEVEL_NAMES[self.level]} permission."),
            "inputSchema": self.schema,
            "annotations": {
                "readOnlyHint": self.read_only,
                "destructiveHint": self.destructive,
                "idempotentHint": self.read_only,
                "openWorldHint": False,
            },
        }


class ToolError(Exception):
    """A problem to show Claude, in words a person would use."""


class Image:
    def __init__(self, data: bytes, mime: str, note: str = ""):
        self.data, self.mime, self.note = data, mime, note


class Blob:
    def __init__(self, data: bytes, mime: str, uri: str, note: str = ""):
        self.data, self.mime, self.uri, self.note = data, mime, uri, note


# JSON-schema pieces used more than once
_ID = {"type": "integer", "description": "The receipt's id"}
_IDS = {"type": "array", "items": {"type": "integer"}, "minItems": 1, "description": "Receipt ids"}
_URL = {"type": "string", "description": "The payment's FreeAgent URL (`url` in get_statement)"}
_DATE = {"type": "string", "description": "YYYY-MM-DD"}


def _s(description: str, **extra: Any) -> dict[str, Any]:
    return {"type": "string", "description": description, **extra}


TOOLS: dict[str, Tool] = {}


def tool(name: str, description: str, properties: dict[str, Any] | None = None,
         required: list[str] | None = None, *, read_only: bool, destructive: bool = False,
         level: str = "bookkeeper"):
    """Registers a tool. `level`: the lowest level that has it."""
    def register(fn: Handler) -> Handler:
        TOOLS[name] = Tool(name, description, properties, required, level=level,
                           read_only=read_only, destructive=destructive, handler=fn)
        return fn
    return register


def _drop(d: dict[str, Any], *keys: str) -> dict[str, Any]:
    return {k: v for k, v in d.items() if k not in keys}


def _compact(value: Any) -> Any:
    """Leaves out empty values, so answers spend tokens on what's there."""
    if isinstance(value, dict):
        return {k: _compact(v) for k, v in value.items() if v not in (None, "", [], {})}
    if isinstance(value, list):
        return [_compact(v) for v in value]
    return value


# receipts --------------------------------------------------------------------

STATUSES = {"pending": ["pending"], "filed": ["exported"], "ignored": ["ignored"],
            "failed": ["failed"], "all": ["pending", "exported", "ignored", "failed"]}

# what the window shows, without what's only there to draw it
_RECEIPT_UI_ONLY = ("highlights", "tidy", "checks", "watcher", "filename", "has_pdf", "is_image",
                    "page_count", "export_folder", "exported_at", "account", "category_from_freeagent")


def _receipt_line(r: dict[str, Any]) -> dict[str, Any]:
    m = r.get("match") or {}
    t = m.get("transaction") or {}
    filing = r.get("filing") or {}
    return _compact({
        "id": r["id"], "supplier": r.get("supplier"), "date": r.get("date"),
        "total": r.get("total"), "currency": r.get("currency"), "vat": r.get("vat"),
        "paid_by": r.get("paid_by"), "status": r.get("status"), "source": r.get("source"),
        "category": r.get("category_name"), "stage": r.get("stage"), "needs": r.get("reason"),
        "payment": {"date": t.get("date"), "amount": t.get("amount"), "description": t.get("description")} if t else None,
        "filed_as": filing.get("kind") if filing.get("state") == "filed" else None,
    })


async def _receipts(server: "McpServer", statuses: list[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for status in statuses:
        out.extend(await server.api.call("GET", "/api/receipts", {"status": status}))
    return out


async def _receipt(server: "McpServer", receipt_id: int) -> dict[str, Any]:
    row = server.service.db.get_receipt(int(receipt_id))
    if row is None or row["status"] == "deleted":
        raise ToolError(f"There's no receipt {receipt_id}")
    status = {"filed": "exported"}.get(row["status"], row["status"])
    for r in await server.api.call("GET", "/api/receipts", {"status": status}):
        if r["id"] == int(receipt_id):
            return r
    raise ToolError(f"There's no receipt {receipt_id}")


# FreeAgent, read live ---------------------------------------------------------

COMPANY_TTL = 3600          # the business's type and years hardly change


async def _fa(server: "McpServer", path: str, params: dict[str, Any] | None = None) -> Any:
    """One FreeAgent GET, off the event loop. ToolError when it can't be had."""
    from .freeagent import FreeAgentError
    client = server.service._freeagent()
    if client is None or not client.connected:
        raise ToolError("FreeAgent isn't connected (Receipt Bridge → Settings → FreeAgent)")
    try:
        response = await asyncio.to_thread(client.get, path, params)
    except FreeAgentError as exc:
        raise ToolError(str(exc)) from exc
    return response.json() if response.content else {}


async def _fa_or_note(server: "McpServer", notes: list[str], label: str, path: str,
                      params: dict[str, Any] | None = None) -> Any:
    """The same, but a section FreeAgent won't give is noted, not fatal."""
    try:
        return await _fa(server, path, params)
    except ToolError as exc:
        notes.append(f"{label}: {exc}")
        return None


async def _company(server: "McpServer") -> dict[str, Any]:
    cached = getattr(server, "_company_cache", None)
    now = asyncio.get_running_loop().time()
    which = server.service.db.get_state("freeagent:company")     # another one may have been connected
    if cached and now - cached[0] < COMPANY_TTL and cached[2] == which:
        return cached[1]
    company = (await _fa(server, "company")).get("company") or {}
    server._company_cache = (now, company, which)
    return company


BUSINESS_TYPES = {"UkSoleTrader": "sole trader", "UkLimitedCompany": "limited company",
                  "UkPartnership": "partnership", "UkLimitedLiabilityPartnership": "LLP"}


def _business(company: dict[str, Any]) -> dict[str, Any]:
    kind = company.get("type") or ""
    return _compact({
        "name": company.get("name"), "type": BUSINESS_TYPES.get(kind, kind),
        "business_category": company.get("business_category"),
        "started": company.get("trading_start_date") or company.get("company_start_date"),
        "accounting_years": company.get("annual_accounting_periods"),
        "vat": {"status": company.get("sales_tax_registration_status"),
                "registered_from": company.get("sales_tax_effective_date"),
                "basis": company.get("initial_vat_basis"),
                "flat_rate_at_start": company.get("initially_on_frs"),
                "rates": company.get("sales_tax_rates")} if company.get("sales_tax_registration_status") else None,
        "cis": company.get("cis_enabled") or None,
    })


@tool("get_overview",
      "Where things stand: the business (sole trader or limited company, its accounting years, VAT), "
      "how many receipts need attention, FreeAgent's connection, the bank accounts in use, the last sync, "
      "Gmail accounts, and any job running now. Start here.", read_only=True)
async def _overview(server: "McpServer", args: dict[str, Any]) -> Any:
    s = await server.api.call("GET", "/api/state")
    fa = s.get("freeagent") or {}
    business = None
    if fa.get("connected"):
        try:
            business = _business(await _company(server))
        except ToolError:
            business = None
    return _compact({
        "business": business,
        "counts": s.get("counts"), "pending_totals": (s.get("totals") or {}).get("pending"),
        "freeagent": {
            "connected": fa.get("connected"), "environment": fa.get("environment"), "error": fa.get("error"),
            "company_and_vat": fa.get("vat"), "last_sync": fa.get("last_sync"),
            "bank_accounts": [_drop(a, "logo") for a in fa.get("bank_accounts") or []],
            "projects": fa.get("projects"), "year_end": fa.get("year_end"), "waiting_days": fa.get("waiting_days"),
        },
        "gmail_accounts": [{k: a.get(k) for k in ("email", "state", "detail", "receipts", "last_scan_at")}
                           for a in s.get("accounts") or []],
        "activity": s.get("activity", {}) if (s.get("activity") or {}).get("busy") else None,
        "queued": s.get("queued"), "last_outcome": s.get("outcome"),
        "tfl_receipts": s.get("tfl_receipts"), "auto_scan": s.get("auto_scan"),
        "version": (s.get("update") or {}).get("current"),
        "claude_access": LEVEL_NAMES[server.mode],
    })


@tool("list_receipts",
      "Receipts in the app, newest first, one short line each. `status`: pending (not filed yet: in Files "
      "or waiting for their bank payment; the default), filed (in FreeAgent, or exported), ignored, "
      "failed, or all. Filter by supplier (any part of the name), date range, amount, or who paid. "
      "`needs` says what each pending one is waiting on.",
      {"status": _s("pending, filed, ignored, failed or all", enum=list(STATUSES)),
       "supplier": _s("Part of the supplier's name"),
       "date_from": _DATE, "date_to": _DATE,
       "min_total": {"type": "number"}, "max_total": {"type": "number"},
       "paid_by": _s("business or personal", enum=["business", "personal"]),
       "limit": {"type": "integer", "minimum": 1, "maximum": 500, "description": "Default 100"},
       "offset": {"type": "integer", "minimum": 0}},
      read_only=True)
async def _list_receipts(server: "McpServer", args: dict[str, Any]) -> Any:
    rows = await _receipts(server, STATUSES[args.get("status") or "pending"])
    supplier = (args.get("supplier") or "").lower()
    lo, hi = args.get("min_total"), args.get("max_total")

    def keep(r: dict[str, Any]) -> bool:
        day = (r.get("date") or "")[:10]
        total = r.get("total")
        return ((not supplier or supplier in (r.get("supplier") or "").lower())
                and (not args.get("date_from") or (day and day >= args["date_from"]))
                and (not args.get("date_to") or (day and day <= args["date_to"]))
                and (lo is None or (total is not None and total >= lo))
                and (hi is None or (total is not None and total <= hi))
                and (not args.get("paid_by") or r.get("paid_by") == args["paid_by"]))

    rows = sorted((r for r in rows if keep(r)), key=lambda r: ((r.get("date") or ""), r["id"]), reverse=True)
    offset, limit = int(args.get("offset") or 0), int(args.get("limit") or 100)
    return {"total": len(rows), "offset": offset,
            "receipts": [_receipt_line(r) for r in rows[offset:offset + limit]]}


@tool("get_receipt",
      "Everything about one receipt: what was read from it, what still needs checking (`issues`, "
      "`reasons`, `flags`), its suggested or chosen bank payment and the near misses (`options`), what it "
      "will be filed as (`will_file`), and how filing went (`filing`).",
      {"id": _ID}, ["id"], read_only=True)
async def _get_receipt(server: "McpServer", args: dict[str, Any]) -> Any:
    return _compact(_drop(await _receipt(server, args["id"]), *_RECEIPT_UI_ONLY))


def _pdf_text(path: Path, pages: int = 20) -> tuple[str, int]:
    from pypdf import PdfReader
    reader = PdfReader(str(path))
    parts = []
    for i, page in enumerate(reader.pages[:pages]):
        try:
            parts.append(f"--- page {i + 1} ---\n{(page.extract_text() or '').strip()}")
        except Exception as exc:          # a damaged page shouldn't hide the rest
            parts.append(f"--- page {i + 1} --- (couldn't read: {exc})")
    return "\n".join(parts), len(reader.pages)


def _doubts(r: dict[str, Any]) -> list[str]:
    """What the Mac wasn't sure of in a receipt (the API's view of it)."""
    out: list[str] = []
    for item in [*(r.get("issues") or []), *(r.get("flags") or [])]:
        out.append(str(item))
    said = " ".join(out).lower()
    if r.get("total") is None and "total" not in said:
        out.append("No total read")
    elif r.get("total") is not None and r.get("total_status") in ("unconfirmed", "missing") and "total" not in said:
        out.append(f"Total {r['total_status']}")
    if not r.get("date") and "date" not in said:
        out.append("No date read")
    if (r.get("ai_guess") or {}).get("supplier") and "supplier" not in said:
        out.append("Supplier name guessed")
    seen: set[str] = set()
    return [d for d in out if not (d in seen or seen.add(d))]


LOOK = ("The Mac wasn't sure of this one: look at it with get_receipt_image and decide from the picture. "
        "With the user's go-ahead, update_receipt sets what you found (checked: true settles the doubts).")


@tool("get_receipt_text",
      "The receipt's text as already read on this Mac: the lines Apple's on-device text recognition "
      "found in a photo, or the text inside a PDF / printed email, plus what was picked out of it (VAT "
      "lines, candidate totals, card, reference). Quick and free: use this before get_receipt_image. "
      "`unsure` lists what the Mac doubted: then look at the picture.",
      {"id": _ID}, ["id"], read_only=True)
async def _receipt_text(server: "McpServer", args: dict[str, Any]) -> Any:
    row = server.service.db.get_receipt(int(args["id"]))
    if row is None or row["status"] == "deleted":
        raise ToolError(f"There's no receipt {args['id']}")
    try:
        extra = json.loads(row["extra_json"] or "{}") if row["extra_json"] else {}
    except ValueError:
        extra = {}
    out: dict[str, Any] = {
        "id": row["id"], "source": row["source"], "supplier": row["vendor"], "date": row["purchased_on"],
        "total": row["total"], "currency": row["currency"], "vat": row["vat"], "vat_number": row["vat_number"],
        "reference": row["reference"], "email_subject": row["subject"],
        "picked_out": {k: extra.get(k) for k in (
            "vat_lines", "candidate_totals", "other_dates", "total_note", "flags", "net", "vat_amount",
            "card", "card_type", "payment_method", "order_id", "period", "plan", "journey", "origin",
            "destination", "travel_date", "not_a_receipt", "duplicate_of") if extra.get(k) not in (None, "", [])},
    }
    if extra.get("rows"):
        out["text_from_photo"] = "\n".join(extra["rows"])
    path = server.service.pdf_path(int(args["id"]))
    if path is not None and path.suffix.lower() == ".pdf" and path.exists():
        try:
            text, pages = await asyncio.to_thread(_pdf_text, path)
            out["pages"] = pages
            out["text_from_pdf"] = text if text.strip(" -\n0123456789page") else "(no text layer: a scan; use get_receipt_image)"
        except Exception as exc:
            out["text_from_pdf"] = f"(couldn't read the PDF: {exc})"
    try:
        unsure = _doubts(await _receipt(server, int(args["id"])))
    except ToolError:
        unsure = []
    if unsure:
        out["unsure"] = unsure
        out["advice"] = LOOK
    if not out.get("text_from_photo") and not out.get("text_from_pdf"):
        out["note"] = "No text was kept for this one: use get_receipt_image to see it."
    return _compact(out)


def _shrink(path: Path) -> tuple[bytes, str]:
    """A JPEG no bigger than Claude reads anyway (macOS sips). HEIC too."""
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "receipt.jpg"
        result = subprocess.run(["sips", "-Z", str(IMAGE_EDGE), "-s", "format", "jpeg",
                                 "-s", "formatOptions", "80", str(path), "--out", str(out)],
                                capture_output=True, timeout=60)
        if result.returncode == 0 and out.exists():
            return out.read_bytes(), "image/jpeg"
    mime = {".png": "image/png", ".webp": "image/webp", ".gif": "image/gif"}.get(path.suffix.lower(), "image/jpeg")
    return path.read_bytes(), mime


def _draw_pages(service: Any, receipt_id: int, pdf: Path) -> int:
    """A PDF's pages as pictures, drawn by the app's own reader into the
    folder the window uses (data/pages/<id>/). Returns how many."""
    from .receipt_reader import ReaderError, read_file
    folder = service.config.data_dir / "pages" / str(int(receipt_id))
    try:
        reading = read_file(pdf, service.config.data_dir, pages_out=folder)
    except (ReaderError, OSError) as exc:
        log.info("pages for receipt %s: %s", receipt_id, exc)
        return 0
    return len(reading.page_images)


def _pages_drawn(service: Any, receipt_id: int) -> int:
    folder = service.config.data_dir / "pages" / str(int(receipt_id))
    return len(list(folder.glob("page-*.jpg"))) if folder.is_dir() else 0


@tool("get_receipt_image",
      "The receipt itself, as a picture, for when the text isn't enough or the Mac wasn't sure "
      "(get_receipt_text's `unsure`): a misread supplier, a total among several, a tip or service "
      "charge, a handwritten note, a VAT number. The photo (as tidied for filing, or `original: true` "
      "exactly as taken, which helps when tidying cut something off), or one page of a PDF.",
      {"id": _ID, "page": {"type": "integer", "minimum": 1, "description": "PDF page, from 1 (default 1)"},
       "original": {"type": "boolean", "description": "A photo exactly as it arrived, before tidying"}},
      ["id"], read_only=True)
async def _receipt_image(server: "McpServer", args: dict[str, Any]) -> Any:
    receipt_id, page = int(args["id"]), int(args.get("page") or 1)
    service = server.service
    if service.db.get_receipt(receipt_id) is None:
        raise ToolError(f"There's no receipt {receipt_id}")
    path = service.original_path(receipt_id) if args.get("original") else None
    path = path or service.pdf_path(receipt_id)
    if path is None or not path.exists():
        raise ToolError("This receipt has no document")
    if path.suffix.lower() != ".pdf":
        data, mime = await asyncio.to_thread(_shrink, path)
        return Image(data, mime, f"Receipt {receipt_id}" + (" (original photo)" if args.get("original") else ""))
    rendered = service.page_image(receipt_id, page)
    if rendered is None:
        await asyncio.to_thread(_draw_pages, service, receipt_id, path)
        rendered = service.page_image(receipt_id, page)
    pages = _pages_drawn(service, receipt_id)
    if rendered is not None:
        data, mime = await asyncio.to_thread(_shrink, rendered)
        return Image(data, mime, f"Receipt {receipt_id}, page {page}" + (f" of {pages}" if pages else ""))
    if pages and page > pages:
        raise ToolError(f"It has {pages} page{'s' if pages != 1 else ''}")
    if page == 1:
        data, mime = await asyncio.to_thread(_shrink, path)     # sips draws a PDF's first page
        if mime == "image/jpeg":
            return Image(data, mime, f"Receipt {receipt_id}, page 1")
    return Blob(path.read_bytes(), "application/pdf", f"receipt-bridge://receipts/{receipt_id}/document.pdf",
                f"Receipt {receipt_id} (the PDF itself: its pages couldn't be drawn as pictures)")


@tool("list_unsure_receipts",
      "Receipts the Mac wasn't sure about, each with what it doubted (no total, several totals, a "
      "guessed supplier, no date, a possible duplicate…). Work through them: get_receipt_text, then "
      "get_receipt_image to settle it from the picture, then (with the user's go-ahead) update_receipt. "
      "`status`: pending (default) or all, to audit filed ones too.",
      {"status": _s("pending or all", enum=["pending", "all"]),
       "limit": {"type": "integer", "minimum": 1, "maximum": 200, "description": "Default 50"}},
      read_only=True)
async def _unsure(server: "McpServer", args: dict[str, Any]) -> Any:
    rows = await _receipts(server, STATUSES[args.get("status") or "pending"])
    found = []
    for r in sorted(rows, key=lambda r: ((r.get("date") or ""), r["id"]), reverse=True):
        doubts = _doubts(r)
        if doubts:
            found.append(_compact({"id": r["id"], "supplier": r.get("supplier"), "date": r.get("date"),
                                   "total": r.get("total"), "currency": r.get("currency"),
                                   "status": r.get("status"), "source": r.get("source"), "unsure": doubts}))
    limit = int(args.get("limit") or 50)
    return {"count": len(found), "receipts": found[:limit]}


# statement -------------------------------------------------------------------


def _statement_row(r: dict[str, Any]) -> dict[str, Any]:
    fa = r.get("freeagent") or {}
    receipt = r.get("receipt") or {}
    return _compact({
        "url": r.get("url"), "date": r.get("date"), "description": r.get("description"),
        "amount": r.get("amount"), "status": r.get("status"), "approved": r.get("approved"),
        "detail": r.get("detail"),
        "receipt": {k: receipt.get(k) for k in ("id", "vendor", "date", "reason")} if receipt else None,
        "suggestion": (r.get("suggestion") or {}).get("label"),
        "blocked": r.get("blocked"), "tfl": r.get("tfl") or None,
        "freeagent_explanation": _drop(fa, "changes") if fa.get("explained") else None,
        "unsent_changes": fa.get("changes"),
        "your_settings": r.get("settings"),
        "explained_by_app": (r.get("explained_here") or {}).get("state"),
    })


@tool("get_statement",
      "The business bank account's payments out (Bank Feed) and whether each has a receipt: `status` is "
      "filed, in_match (a receipt is waiting to be linked), missing, or not_needed; `approved` is "
      "FreeAgent's own approval; `freeagent_explanation` is how FreeAgent explains it (category, VAT). "
      "`period`: a month YYYY-MM (default this month), an accounting year or any range "
      "YYYY-MM-DD..YYYY-MM-DD, or all. `show`: all, todo (needs approving) or done. `search` matches the "
      "statement line, supplier, amount or date. Money in isn't listed (freeagent_get has it, as an Accountant).",
      {"period": _s("YYYY-MM, YYYY-MM-DD..YYYY-MM-DD or all"),
       "account": _s("A bank account's FreeAgent URL (default: the first one chosen in the app)"),
       "show": _s("all, todo or done", enum=["all", "todo", "done"]),
       "search": _s("Words to match"),
       "limit": {"type": "integer", "minimum": 1, "maximum": 500, "description": "Default 200"},
       "offset": {"type": "integer", "minimum": 0}},
      read_only=True)
async def _statement(server: "McpServer", args: dict[str, Any]) -> Any:
    period = args.get("period") or ""
    limit = int(args.get("limit") or 200)
    data = await server.api.call("GET", "/api/statement", {
        "account": args.get("account") or "", "month": period, "show": args.get("show") or "all",
        "q": args.get("search") or "", "limit": limit, "offset": int(args.get("offset") or 0)})
    rows = data.get("rows") or []
    # a single month comes back whole: page it here too
    if not (period == "all" or ".." in period):
        offset = int(args.get("offset") or 0)
        total = len(rows)
        rows = rows[offset:offset + limit]
    else:
        total = data.get("total_payments")
    return _compact({
        "account": data.get("account_name") or data.get("account"), "account_url": data.get("account"),
        "period": data.get("month"), "payments_in_period": total, "summary": data.get("summary"),
        "last_sync": data.get("last_sync"), "periods": data.get("periods"),
        "rows": [_statement_row(r) for r in rows],
    })


@tool("list_categories",
      "FreeAgent's accounting categories (url, name, nominal code, group) and the active projects, for "
      "update_receipt and update_payment.", read_only=True)
async def _categories(server: "McpServer", args: dict[str, Any]) -> Any:
    state = await server.api.call("GET", "/api/state")
    return {"categories": await server.api.call("GET", "/api/freeagent/categories"),
            "projects": (state.get("freeagent") or {}).get("projects") or []}


@tool("freeagent_get",
      "Read anything from the FreeAgent API (v2), never changing it: e.g. `company`, `accounting/profit_and_loss/summary` "
      "(params from_date, to_date), `accounting/trial_balance/summary`, `accounting/balance_sheet`, "
      "`invoices` (view=all), `bills`, `expenses`, `bank_transactions` (bank_account=URL, from_date, "
      "to_date), `bank_transaction_explanations`, `journal_sets`, `vat_returns`, `contacts`, "
      "`categories`, `users`, `transactions` (nominal_code, from_date, to_date). A full FreeAgent URL works "
      "too. `all_pages` follows every page of a list.",
      {"path": _s("API path after /v2/, or a full https://api.freeagent.com/v2/… URL"),
       "params": {"type": "object", "description": "Query parameters", "additionalProperties": True},
       "all_pages": {"type": "boolean", "description": "Follow every page of a list (up to 5,000 items)"}},
      ["path"], read_only=True, level="accountant")
async def _freeagent_get(server: "McpServer", args: dict[str, Any]) -> Any:
    path = str(args["path"]).strip()
    if path.startswith("http"):
        if not re.match(r"^https://api(\.sandbox)?\.freeagent\.com/v2/", path):
            raise ToolError("Only FreeAgent's own API addresses (https://api.freeagent.com/v2/…)")
    else:
        path = path.lstrip("/")
        if path.startswith("v2/"):
            path = path[3:]
        if not re.fullmatch(r"[A-Za-z0-9_/\-.]+", path) or ".." in path:
            raise ToolError("That isn't a FreeAgent API path")
    if "token_endpoint" in path or "approve_app" in path:
        raise ToolError("Not that one")
    client = server.service._freeagent()
    if client is None or not client.connected:
        raise ToolError("FreeAgent isn't connected (Receipt Bridge → Settings → FreeAgent)")
    params = {str(k): v for k, v in (args.get("params") or {}).items()}

    def fetch() -> Any:
        response = client.get(path, params)
        data = response.json() if response.content else {}
        if not args.get("all_pages") or not isinstance(data, dict):
            return data
        key = next((k for k, v in data.items() if isinstance(v, list)), None)
        if key is None:
            return data
        items = list(data[key])
        while response.links.get("next") and len(items) < 5000:
            response = client.get(response.links["next"]["url"])
            items.extend(response.json().get(key, []))
        return {key: items, "count": len(items)}

    from .freeagent import FreeAgentError
    try:
        return await asyncio.to_thread(fetch)
    except FreeAgentError as exc:
        raise ToolError(str(exc)) from exc


# tax -------------------------------------------------------------------------

TAX_KINDS = ("self_assessment", "vat", "corporation_tax", "final_accounts")
# who files a self assessment return through FreeAgent
SA_ROLES = ("Owner", "Director", "Partner")


def _is_company(company: dict[str, Any]) -> bool:
    return company.get("type") in ("UkLimitedCompany",)


def _people(users: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Owners, directors and partners: no NI numbers, tax references or emails."""
    return [{"url": u["url"], "id": u["url"].rstrip("/").rsplit("/", 1)[-1],
             "name": f"{u.get('first_name', '')} {u.get('last_name', '')}".strip(), "role": u.get("role")}
            for u in users if u.get("role") in SA_ROLES]


async def _vat_with_boxes(server: "McpServer", notes: list[str], returns: list[dict[str, Any]],
                          which: Callable[[dict[str, Any]], bool]) -> list[dict[str, Any]]:
    """VAT returns, the chosen ones fetched singly for their box-by-box breakdown."""
    async def one(r: dict[str, Any]) -> dict[str, Any]:
        if not which(r):
            return r
        full = await _fa_or_note(server, notes, f"VAT return {r.get('period_ends_on')}",
                                 f"vat_returns/{r['period_ends_on']}")
        return (full or {}).get("vat_return") or r
    return list(await asyncio.gather(*(one(r) for r in returns)))


@tool("get_tax_returns",
      "The business's tax returns in FreeAgent and what's due: for a sole trader (or partner) each "
      "self assessment return with its payments on account and balancing payment; VAT returns with "
      "their box 1–9 figures; for a limited company, corporation tax returns and final accounts "
      "(directors' self assessment too). Each with filing and payment status and due dates, plus "
      "FreeAgent's tax timeline of what's coming up. `kind` narrows it; `period_ends_on` (YYYY-MM-DD, a "
      "return's period end) gets one return. FreeAgent's own figures: say so when you estimate beyond them.",
      {"kind": _s("all (default), self_assessment, vat, corporation_tax or final_accounts",
                  enum=["all", *TAX_KINDS]),
       "period_ends_on": _DATE},
      read_only=True, level="accountant")
async def _tax_returns(server: "McpServer", args: dict[str, Any]) -> Any:
    company = await _company(server)
    kind = args.get("kind") or "all"
    end = args.get("period_ends_on") or ""
    if end and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", end):
        raise ToolError("period_ends_on is a date, YYYY-MM-DD")
    company_kinds = ("corporation_tax", "final_accounts")
    if kind in company_kinds and not _is_company(company):
        raise ToolError(f"This business is a {_business(company).get('type')}: FreeAgent only has "
                        f"{kind.replace('_', ' ')} for limited companies.")
    wanted = [k for k in TAX_KINDS if kind in ("all", k)
              and (k not in company_kinds or _is_company(company))
              and (k != "vat" or company.get("sales_tax_registration_status") == "Registered" or kind == "vat")]
    notes: list[str] = []
    out: dict[str, Any] = {"business": _business(company)}
    tail = f"/{end}" if end else ""

    async def timeline() -> None:
        if not end:
            data = await _fa_or_note(server, notes, "Tax timeline", "company/tax_timeline")
            out["coming_up"] = (data or {}).get("timeline_items")

    async def self_assessment() -> None:
        users = await _fa_or_note(server, notes, "People", "users")
        found = []
        for person in _people((users or {}).get("users") or []):
            data = await _fa_or_note(server, notes, f"Self assessment for {person['name']}",
                                     f"users/{person['id']}/self_assessment_returns{tail}")
            if data is not None:
                returns = data.get("self_assessment_returns") or [data.get("self_assessment_return")]
                found.append({"person": person["name"], "role": person["role"], "returns": [r for r in returns if r]})
        out["self_assessment"] = found

    async def vat() -> None:
        data = await _fa_or_note(server, notes, "VAT returns", f"vat_returns{tail}")
        if data is None:
            return
        if end:
            out["vat"] = [data.get("vat_return")]
            return
        returns = data.get("vat_returns") or []
        # the box figures for the returns that matter now: not filed yet, and the last filed
        filed = [r for r in returns if r.get("filing_status") in ("filed", "marked_as_filed")]
        last = filed[-1]["period_ends_on"] if filed else None
        out["vat"] = await _vat_with_boxes(server, notes, returns,
                                           lambda r: r.get("filing_status") not in ("filed", "marked_as_filed")
                                           or r["period_ends_on"] == last)

    async def corporation_tax() -> None:
        data = await _fa_or_note(server, notes, "Corporation tax", f"corporation_tax_returns{tail}")
        if data is not None:
            out["corporation_tax"] = data.get("corporation_tax_returns") or [data.get("corporation_tax_return")]

    async def final_accounts() -> None:
        data = await _fa_or_note(server, notes, "Final accounts", f"final_accounts_reports{tail}")
        if data is not None:
            out["final_accounts"] = data.get("final_accounts_reports") or [data.get("final_accounts_report")]

    jobs = {"self_assessment": self_assessment, "vat": vat, "corporation_tax": corporation_tax,
            "final_accounts": final_accounts}
    await asyncio.gather(timeline(), *(jobs[k]() for k in wanted))
    if notes:
        out["not_available"] = notes
    return _compact(out)


def _year(company: dict[str, Any], asked: str) -> dict[str, str]:
    """The accounting year asked for: "2026/27", a date inside it, "last", or (default) this one."""
    years = sorted(company.get("annual_accounting_periods") or [], key=lambda p: p["starts_on"])
    if not years:
        raise ToolError("FreeAgent doesn't list this business's accounting years yet")
    today = date.today().isoformat()
    asked = (asked or "").strip().lower()
    current = next((p for p in years if p["starts_on"] <= today <= p["ends_on"]), years[-1])
    if asked in ("", "current", "this"):
        return current
    if asked in ("last", "previous"):
        i = years.index(current)
        if i == 0:
            raise ToolError("There's no year before this one in FreeAgent")
        return years[i - 1]
    m = re.fullmatch(r"(\d{4})\s*[/-]\s*(\d{2}|\d{4})", asked)
    if m:
        found = [p for p in years if p["starts_on"][:4] == m.group(1)]
        if found:
            return found[0]
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", asked):
        found = [p for p in years if p["starts_on"] <= asked <= p["ends_on"]]
        if found:
            return found[0]
    raise ToolError("Which year? e.g. 2026/27, a date inside it, last or current. FreeAgent has: "
                    + ", ".join(f"{p['starts_on']}..{p['ends_on']}" for p in years))


def _section(code: str) -> str:
    """FreeAgent's nominal code ranges."""
    head = (code or "9")[0]
    return {"0": "income", "1": "cost_of_sales"}.get(head, "expenses" if head in "2345" else "balance_sheet")


def _months(start: str, end: str) -> list[tuple[str, str]]:
    out = []
    first = date.fromisoformat(start)
    last = date.fromisoformat(end)
    while first <= last:
        nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
        out.append((first.isoformat(), min(nxt - timedelta(days=1), last).isoformat()))
        first = nxt
    return out


@tool("get_tax_year",
      "A year's figures from FreeAgent, for tax questions (how much tax, what's allowable, when to buy "
      "equipment, drawings or salary and dividends…): the profit and loss; every income and expense "
      "category's total for the year (trial balance, by nominal code: debits positive, credits negative); "
      "capital assets with their tax values (capital allowances); the balance sheet; the year's VAT "
      "returns with box figures; payroll (a limited company's); and the tax returns for the year. "
      "`year`: 2026/27, a date inside it, last or current (default; to date). `by_month: true` adds "
      "income and expenses month by month.",
      {"year": _s("e.g. 2026/27, last, current"), "by_month": {"type": "boolean"}},
      read_only=True, level="accountant")
async def _tax_year(server: "McpServer", args: dict[str, Any]) -> Any:
    company = await _company(server)
    period = _year(company, args.get("year") or "")
    today = date.today().isoformat()
    to = min(period["ends_on"], today)
    span = {"from_date": period["starts_on"], "to_date": to}
    notes: list[str] = []
    out: dict[str, Any] = {
        "business": _business(company),
        "year": {**period, "figures_to": to, "complete": to == period["ends_on"]},
    }

    async def pnl() -> None:
        data = await _fa_or_note(server, notes, "Profit and loss", "accounting/profit_and_loss/summary", span)
        out["profit_and_loss"] = (data or {}).get("profit_and_loss_summary")

    async def categories() -> None:
        data = await _fa_or_note(server, notes, "Trial balance", "accounting/trial_balance/summary", span)
        sections: dict[str, list[dict[str, Any]]] = {}
        for line in (data or {}).get("trial_balance_summary") or []:
            total = float(line.get("total") or 0)
            if not total:
                continue
            code = str(line.get("display_nominal_code") or line.get("nominal_code") or "")
            sections.setdefault(_section(code), []).append(
                {"code": code, "name": line.get("name"), "total": round(total, 2)})
        out["by_category"] = sections

    async def balance_sheet() -> None:
        data = await _fa_or_note(server, notes, "Balance sheet", "accounting/balance_sheet", {"as_at_date": to})
        out["balance_sheet"] = (data or {}).get("balance_sheet")

    async def assets() -> None:
        data = await _fa_or_note(server, notes, "Capital assets", "capital_assets",
                                 {"view": "all", "include_history": "true"})
        kept = []
        for a in (data or {}).get("capital_assets") or []:
            if a.get("purchased_on", "") > to or (a.get("disposed_on") and a["disposed_on"] < period["starts_on"]):
                continue
            history = [h for h in a.get("capital_asset_history") or []
                       if period["starts_on"] <= (h.get("date") or "") <= period["ends_on"]]
            kept.append(_compact({**_drop(a, "capital_asset_history", "created_at", "updated_at"),
                                  "this_year": history}))
        out["capital_assets"] = kept

    async def vat() -> None:
        if company.get("sales_tax_registration_status") != "Registered":
            return
        data = await _fa_or_note(server, notes, "VAT returns", "vat_returns")
        returns = [r for r in (data or {}).get("vat_returns") or []
                   if r.get("period_ends_on", "") >= period["starts_on"] and r.get("period_starts_on", "") <= period["ends_on"]]
        out["vat_returns"] = await _vat_with_boxes(server, notes, returns, lambda r: True)

    async def payroll() -> None:
        if not _is_company(company):
            return
        tax_year_end = int(period["ends_on"][:4]) + (1 if period["ends_on"][5:] > "04-05" else 0)
        data = await _fa_or_note(server, notes, "Payroll", f"payroll/{tax_year_end}")
        if data is not None:
            out["payroll"] = data

    async def returns() -> None:
        found = []
        if _is_company(company):
            data = await _fa_or_note(server, notes, "Corporation tax", "corporation_tax_returns")
            found += [{"kind": "corporation_tax", **r} for r in (data or {}).get("corporation_tax_returns") or []
                      if r.get("period_ends_on") == period["ends_on"]]
        users = await _fa_or_note(server, notes, "People", "users")
        for person in _people((users or {}).get("users") or []):
            data = await _fa_or_note(server, notes, f"Self assessment for {person['name']}",
                                     f"users/{person['id']}/self_assessment_returns")
            # the tax year (to 5 April) the accounting year ends in
            found += [{"kind": "self_assessment", "person": person["name"], **r}
                      for r in (data or {}).get("self_assessment_returns") or []
                      if r.get("period_starts_on", "") <= period["ends_on"] <= r.get("period_ends_on", "")]
        out["tax_returns"] = found

    async def monthly() -> None:
        if not args.get("by_month"):
            return
        async def one(a: str, b: str) -> dict[str, Any]:
            data = await _fa_or_note(server, notes, f"Profit and loss {a[:7]}", "accounting/profit_and_loss/summary",
                                     {"from_date": a, "to_date": b})
            p = (data or {}).get("profit_and_loss_summary") or {}
            return {"month": a[:7], "income": p.get("income"), "expenses": p.get("expenses"),
                    "operating_profit": p.get("operating_profit")}
        out["by_month"] = list(await asyncio.gather(*(one(a, b) for a, b in _months(period["starts_on"], to))))

    await asyncio.gather(pnl(), categories(), balance_sheet(), assets(), vat(), payroll(), returns(), monthly())
    if not _is_company(company):
        out["note"] = ("A sole trader pays income tax and Class 4 National Insurance on the year's profit "
                       "through self assessment; drawings aren't an expense. Figures are FreeAgent's.")
    if notes:
        out["not_available"] = notes
    return _compact(out)


@tool("compare_tax_years",
      "Accounting years side by side from FreeAgent: each one's profit and loss, and every income and "
      "expense category's total per year, to see what changed. `years`: e.g. [\"2025/26\", \"2026/27\"]; left "
      "out, last year and this one. The current year is only up to today, and says so.",
      {"years": {"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 6}},
      read_only=True, level="accountant")
async def _compare_years(server: "McpServer", args: dict[str, Any]) -> Any:
    company = await _company(server)
    periods = {p["starts_on"]: p for p in (_year(company, y) for y in args.get("years") or ["last", "current"])}
    if len(periods) < 2:
        raise ToolError("Name two or more different years")
    today, notes = date.today().isoformat(), []
    years: list[dict[str, Any]] = []
    categories: dict[tuple[str, str], dict[str, Any]] = {}

    async def one(p: dict[str, str]) -> None:
        to = min(p["ends_on"], today)
        label = f"{p['starts_on'][:4]}/{p['ends_on'][2:4]}"
        span = {"from_date": p["starts_on"], "to_date": to}
        pnl, trial = await asyncio.gather(
            _fa_or_note(server, notes, f"Profit and loss {label}", "accounting/profit_and_loss/summary", span),
            _fa_or_note(server, notes, f"Trial balance {label}", "accounting/trial_balance/summary", span))
        years.append({"year": label, "from": p["starts_on"], "figures_to": to, "complete": to == p["ends_on"],
                      "profit_and_loss": (pnl or {}).get("profit_and_loss_summary")})
        for line in (trial or {}).get("trial_balance_summary") or []:
            code = str(line.get("display_nominal_code") or line.get("nominal_code") or "")
            total = round(float(line.get("total") or 0), 2)
            if total and _section(code) != "balance_sheet":
                row = categories.setdefault((code, line.get("name") or ""), {
                    "code": code, "name": line.get("name"), "kind": _section(code), "totals": {}})
                row["totals"][label] = total

    await asyncio.gather(*(one(p) for p in periods.values()))
    return _compact({"years": sorted(years, key=lambda y: y["from"]),
                     "by_category": [categories[k] for k in sorted(categories)],
                     "note": "Category totals: debits (costs) positive, credits (income) negative.",
                     "not_available": notes})


# email -----------------------------------------------------------------------


@tool("search_emails",
      "Search the connected Gmail, newest first, 50 a page. `query` uses Gmail's own syntax "
      "(from:, after:2025/04/06, has:attachment, \"exact words\"). `receipts_only` narrows to likely "
      "receipts. Each line says whether it's already a receipt in the app (`in_files`).",
      {"query": _s("Gmail search"), "receipts_only": {"type": "boolean"},
       "account": _s("Which Gmail address (default: the first)"),
       "page": _s("`next` from the last answer")}, read_only=True)
async def _search_emails(server: "McpServer", args: dict[str, Any]) -> Any:
    data = await server.api.call("GET", "/api/emails", {
        "account": args.get("account") or "", "q": args.get("query") or "",
        "receipts": bool(args.get("receipts_only")), "page": args.get("page") or ""})
    return _compact({"account": data.get("account"), "next": data.get("next"),
                     "emails": [_drop(e, "thread_id", "unread", "account") for e in data.get("emails") or []]})


@tool("read_email",
      "One whole email: sender, date, text, attachments, and `draft`, what Add to Files would make of it "
      "(supplier, date, total, VAT) read from the email and any PDF.",
      {"message_id": _s("The email's id from search_emails"), "account": _s("Gmail address")},
      ["message_id"], read_only=True)
async def _read_email(server: "McpServer", args: dict[str, Any]) -> Any:
    data = await server.api.call("GET", f"/api/emails/{args['message_id']}", {"account": args.get("account") or ""})
    text = data.get("text") or ""
    if not text and data.get("html"):
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", re.sub(r"(?is)<(style|script).*?</\1>", " ", data["html"])))
    out = _drop(data, "html", "text")
    out["text"] = text[:30_000]
    return _compact(out)


@tool("list_recurring_suppliers",
      "The suppliers whose emailed receipts are collected automatically (rules in Settings → Email), with "
      "how many receipts each has found.", read_only=True)
async def _suppliers(server: "McpServer", args: dict[str, Any]) -> Any:
    return [_compact(s) for s in await server.api.call("GET", "/api/suppliers")]


@tool("get_activity",
      "What the app is doing now (a scan, a FreeAgent read, filing), what's queued, how the last job "
      "went, and the results of the last filing. `wait_seconds` waits for queued work to finish first "
      "(up to 120).",
      {"wait_seconds": {"type": "integer", "minimum": 0, "maximum": 120}}, read_only=True)
async def _activity(server: "McpServer", args: dict[str, Any]) -> Any:
    if args.get("wait_seconds"):
        await server.wait(float(args["wait_seconds"]))
    s = server.service.snapshot()
    return _compact({"busy": s["activity"]["busy"], "activity": s["activity"] if s["activity"]["busy"] else None,
                     "queued": s["queued"], "last_outcome": s["outcome"], "last_filing": s.get("file_results")})


# changing things ---------------------------------------------------------------


async def _queued(server: "McpServer", answer: Any, what: str) -> Any:
    """After queuing work: wait for it, then say how it went."""
    if isinstance(answer, dict) and answer.get("queued") is False:
        return {"queued": False, "note": f"{what} was already waiting or running; get_activity shows how it goes."}
    finished = await server.wait(server.job_wait)
    s = server.service.snapshot()
    result = {"done": finished, "outcome": s["outcome"]}
    if not finished:
        result["note"] = "Still running: call get_activity with wait_seconds to see how it ends."
    return _compact(result)


@tool("check_now",
      "Check for new receipts now: the receipt inbox (iPhone photos), a fresh read of FreeAgent's bank "
      "payments, and Gmail. Waits for it to finish.", read_only=False)
async def _check_now(server: "McpServer", args: dict[str, Any]) -> Any:
    await server.api.call("POST", "/api/check-now")
    return await _queued(server, {}, "A check")


@tool("sync_freeagent", "Read FreeAgent's bank payments, categories and explanations again now.", read_only=False)
async def _sync(server: "McpServer", args: dict[str, Any]) -> Any:
    return await _queued(server, await server.api.call("POST", "/api/freeagent/sync"), "A FreeAgent read")


_FIELD_NAMES = {"supplier": "vendor", "date": "purchased_on", "total": "total", "currency": "currency",
                "category": "category", "paid_by": "paid_by", "vat_treatment": "vat_treatment",
                "vat_choice": "vat_choice", "vat_amount": "vat_amount", "native_gross": "native_gross",
                "auto_file": "auto_file", "rebill": "rebill", "checked": "checked"}


@tool("update_receipt",
      "Correct what was read from a receipt, or decide something about it, as the Files screen does. "
      "Give only what changes. `category` is a FreeAgent category URL (list_categories). `checked: true` "
      "is \"Looks right\": settles the doubts flagged about it. `vat_amount` with `vat_choice: \"amount\"` "
      "sets the VAT by hand. `auto_file` means future receipts from this supplier link themselves. "
      "`rebill`: {project: URL, type: cost|markup|price, factor} or null.",
      {"id": _ID, "supplier": _s("Supplier name"), "date": _DATE, "total": {"type": "number"},
       "currency": _s("3 letters, e.g. GBP"), "category": _s("FreeAgent category URL"),
       "paid_by": _s("business (from the bank account) or personal (an expense claim)",
                     enum=["business", "personal"]),
       "vat_treatment": _s("printed or reverse_charge", enum=["printed", "reverse_charge"]),
       "vat_choice": _s("auto, amount, none …"), "vat_amount": {"type": ["number", "null"]},
       "native_gross": {"type": ["number", "null"], "description": "£ charged, for a foreign-currency expense"},
       "auto_file": {"type": "boolean"}, "rebill": {"type": ["object", "null"]},
       "checked": {"type": "boolean"}},
      ["id"], read_only=False)
async def _update_receipt(server: "McpServer", args: dict[str, Any]) -> Any:
    changes = {_FIELD_NAMES[k]: v for k, v in args.items() if k in _FIELD_NAMES}
    if not changes:
        raise ToolError("Say what to change")
    await server.api.call("POST", f"/api/receipts/{int(args['id'])}/fields", body=changes)
    return _compact(_drop(await _receipt(server, args["id"]), *_RECEIPT_UI_ONLY))


@tool("file_receipts",
      "File receipts into FreeAgent, as Link / File does: each is linked to its bank payment (explained "
      "with the receipt attached), or claimed as an expense when paid personally. Writes to FreeAgent. "
      "Waits, then reports each one.",
      {"ids": _IDS}, ["ids"], read_only=False)
async def _file(server: "McpServer", args: dict[str, Any]) -> Any:
    answer = await server.api.call("POST", "/api/receipts/file", body={"ids": args["ids"]})
    result = await _queued(server, answer, "Filing")
    result["results"] = (server.service.snapshot().get("file_results") or {}).get("results")
    return _compact(result)


@tool("unfile_receipts",
      "Undo filing: removes from FreeAgent only what the app made (or only the attachment it added) and "
      "puts the receipts back in Files.", {"ids": _IDS}, ["ids"], read_only=False, destructive=True)
async def _unfile(server: "McpServer", args: dict[str, Any]) -> Any:
    return await _queued(server, await server.api.call("POST", "/api/receipts/unfile", body={"ids": args["ids"]}),
                         "Undoing")


@tool("set_receipt_status", "Ignore receipts (not business, a duplicate…) or bring ignored ones back.",
      {"ids": _IDS, "status": _s("ignored or pending", enum=["ignored", "pending"])},
      ["ids", "status"], read_only=False)
async def _status(server: "McpServer", args: dict[str, Any]) -> Any:
    return await server.api.call("POST", "/api/receipts/status", body={"ids": args["ids"], "status": args["status"]})


@tool("set_receipt_payment",
      "Choose which bank payment a receipt belongs to (a `url` from get_statement or the receipt's "
      "`options`), or null to let the app match it again. `not_this_one: true` instead says this payment "
      "is never this receipt's.",
      {"id": _ID, "payment_url": {"type": ["string", "null"], "description": "Payment URL, or null"},
       "not_this_one": {"type": "boolean"}},
      ["id", "payment_url"], read_only=False)
async def _payment(server: "McpServer", args: dict[str, Any]) -> Any:
    receipt_id = int(args["id"])
    if args.get("not_this_one"):
        if not args.get("payment_url"):
            raise ToolError("Say which payment it isn't")
        await server.api.call("POST", f"/api/receipts/{receipt_id}/remove-from-payment", body={"url": args["payment_url"]})
    else:
        await server.api.call("POST", f"/api/receipts/{receipt_id}/payment", body={"url": args.get("payment_url")})
    return _receipt_line(await _receipt(server, receipt_id))


@tool("retry_receipt",
      "Read a receipt again: an email receipt fetches the supplier's document again; a photo is read again "
      "from its original.", {"id": _ID}, ["id"], read_only=False)
async def _retry(server: "McpServer", args: dict[str, Any]) -> Any:
    return await _queued(server, await server.api.call("POST", f"/api/receipts/{int(args['id'])}/retry"), "That")


@tool("update_expense_claim", "Send a claimed expense's edited details to FreeAgent (Update FreeAgent).",
      {"id": _ID}, ["id"], read_only=False)
async def _update_claim(server: "McpServer", args: dict[str, Any]) -> Any:
    return await _queued(server, await server.api.call("POST", f"/api/receipts/{int(args['id'])}/update-claim"),
                         "That update")


@tool("add_receipt_file",
      "Add a photo or PDF on this Mac as a receipt (as if dropped on the window); it's read and appears in "
      "Files. `paid_by`: business, personal, or unsorted (asks in Files).",
      {"path": _s("Absolute path of a JPEG, PNG, HEIC, WebP or PDF"),
       "paid_by": _s("business, personal or unsorted", enum=["business", "personal", "unsorted"])},
      ["path"], read_only=False)
async def _add_file(server: "McpServer", args: dict[str, Any]) -> Any:
    path = Path(os.path.expanduser(args["path"]))
    if not path.is_absolute() or not path.is_file():
        raise ToolError("No file at that path")
    if path.suffix.lower() not in (".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".pdf"):
        raise ToolError("Only photos (JPEG, PNG, HEIC, WebP) and PDFs")
    if path.stat().st_size > 30 * 1024 * 1024:
        raise ToolError("That file is over 30 MB")
    answer = await server.api.call("POST", "/api/files/upload", {"name": path.name, "paid_by": args.get("paid_by") or "business"},
                                   raw=path.read_bytes())
    await server.wait(server.job_wait)
    return {**answer, "note": "Added to the receipt inbox; list_receipts shows it once read."}


@tool("update_payment",
      "Set a bank payment's own category, VAT rate or re-billing in the app (sent to FreeAgent when it's "
      "approved, or with send_payment_changes for one FreeAgent already explained). `reset: true` forgets "
      "them (\"Keep FreeAgent's\").",
      {"payment_url": _URL, "category": _s("FreeAgent category URL"),
       "vat_rate": _s("20.0, 5.0 or 0.0", enum=["20.0", "5.0", "0.0"]),
       "rebill": {"type": ["object", "null"]}, "reset": {"type": "boolean"}},
      ["payment_url"], read_only=False)
async def _update_payment(server: "McpServer", args: dict[str, Any]) -> Any:
    if args.get("reset"):
        return await server.api.call("POST", "/api/statement/payment-reset", body={"url": args["payment_url"]})
    changes = {k: args[k] for k in ("category", "vat_rate", "rebill") if k in args}
    if not changes:
        raise ToolError("Say what to change")
    return await server.api.call("POST", "/api/statement/payment", body={"url": args["payment_url"], "changes": changes})


@tool("approve_payment",
      "Explain and approve a bank payment in FreeAgent, with its receipt attached when `receipt_id` is "
      "given (or the one already paired). Writes to FreeAgent.",
      {"payment_url": _URL, "receipt_id": {"type": "integer"}}, ["payment_url"], read_only=False)
async def _approve(server: "McpServer", args: dict[str, Any]) -> Any:
    body: dict[str, Any] = {"url": args["payment_url"]}
    if args.get("receipt_id") is not None:
        body["receipt_id"] = int(args["receipt_id"])
    return await _queued(server, await server.api.call("POST", "/api/statement/approve", body=body), "Approving")


@tool("explain_payment_without_receipt",
      "Explain a payment in FreeAgent with no receipt (a tax payment, transfer, bank fee), using the "
      "category set with update_payment. Writes to FreeAgent.",
      {"payment_url": _URL, "reason": _s("Why there's no receipt, e.g. Tax payment")},
      ["payment_url"], read_only=False)
async def _explain(server: "McpServer", args: dict[str, Any]) -> Any:
    return await _queued(server, await server.api.call(
        "POST", "/api/statement/explain", body={"url": args["payment_url"], "reason": args.get("reason")}), "Explaining")


@tool("send_payment_changes",
      "For a payment FreeAgent already explained: send the category / VAT / re-billing changed with "
      "update_payment to its explanation. Writes to FreeAgent.",
      {"payment_url": _URL}, ["payment_url"], read_only=False)
async def _send_changes(server: "McpServer", args: dict[str, Any]) -> Any:
    return await _queued(server, await server.api.call(
        "POST", "/api/statement/update-explanation", body={"url": args["payment_url"]}), "Updating")


@tool("undo_payment_explanation",
      "`undo`: take back what the app did to a payment's explanation (deletes the one it made, or puts "
      "FreeAgent's own back as it was). `remove`: delete FreeAgent's explanation so the payment is "
      "unexplained again (what it said is kept in the app). Writes to FreeAgent.",
      {"payment_url": _URL, "how": _s("undo or remove", enum=["undo", "remove"])},
      ["payment_url", "how"], read_only=False, destructive=True)
async def _unexplain(server: "McpServer", args: dict[str, Any]) -> Any:
    path = "/api/statement/unexplain" if args["how"] == "undo" else "/api/statement/remove-explanation"
    return await _queued(server, await server.api.call("POST", path, body={"url": args["payment_url"]}), "That")


@tool("mark_no_receipt_needed",
      "Mark a payment as needing no receipt (only in the app: FreeAgent is unchanged), with the reason; "
      "`reason: null` undoes it.",
      {"payment_url": _URL, "reason": {"type": ["string", "null"]}}, ["payment_url", "reason"], read_only=False)
async def _no_receipt(server: "McpServer", args: dict[str, Any]) -> Any:
    return await server.api.call("POST", "/api/statement/no-receipt",
                                 body={"url": args["payment_url"], "reason": args.get("reason")})


@tool("use_suggested_receipt",
      "For a payment with a `suggestion` in get_statement (an email found in Gmail for that amount, or an "
      "ignored receipt): make it the payment's receipt, paired and waiting to link.",
      {"payment_url": _URL}, ["payment_url"], read_only=False)
async def _use_suggestion(server: "McpServer", args: dict[str, Any]) -> Any:
    return await _queued(server, await server.api.call(
        "POST", "/api/statement/use-suggestion", body={"url": args["payment_url"]}), "That")


@tool("find_receipt_emails", "Look in Gmail now for receipts for payments that have none.", read_only=False)
async def _find_emails(server: "McpServer", args: dict[str, Any]) -> Any:
    return await _queued(server, await server.api.call("POST", "/api/statement/find-emails"), "The search")


@tool("make_tfl_travel_record",
      "For a TfL payment (`tfl` in get_statement): make the travel record TfL never sends, with the journey "
      "(all optional: left out, the usual journey from Settings), paired with the payment. `link: true` "
      "also links it in FreeAgent.",
      {"payment_url": _URL, "from": _s("Start station"), "to": _s("End station"), "date": _DATE,
       "reason": _s("Why you travelled"), "return": {"type": "boolean"}, "link": {"type": "boolean"}},
      ["payment_url"], read_only=False)
async def _tfl(server: "McpServer", args: dict[str, Any]) -> Any:
    body = {"url": args["payment_url"], **{k: args[k] for k in ("from", "to", "date", "reason", "return", "link") if k in args}}
    return await _queued(server, await server.api.call("POST", "/api/statement/tfl-receipt", body=body), "That")


@tool("add_email_receipt",
      "Turn one email into a receipt in Files (its PDF attachment, or the email printed). Fields as "
      "read_email's `draft`, corrected as needed. `payment_url` pairs it with that payment and approves it "
      "in FreeAgent straight away. `document`: email (printed) or att:N.",
      {"message_id": _s("From search_emails"), "account": _s("Gmail address"),
       "supplier": _s("Supplier"), "date": _DATE, "total": {"type": "number"},
       "currency": _s("Default GBP"), "vat": {"type": ["number", "null"]},
       "paid_by": _s("business or personal", enum=["business", "personal"]),
       "payment_url": _s("Optional payment URL"), "category": _s("FreeAgent category URL"),
       "project": _s("FreeAgent project URL"), "document": _s("email or att:N")},
      ["message_id", "supplier", "date", "total"], read_only=False)
async def _add_email(server: "McpServer", args: dict[str, Any]) -> Any:
    body = {k: v for k, v in args.items() if k != "message_id"}
    return await _queued(server, await server.api.call("POST", f"/api/emails/{args['message_id']}/add", body=body),
                         "Adding it")


@tool("ignore_emails", "Mark emails as not receipts (so they're never suggested), or `ignored: false` to undo.",
      {"ids": {"type": "array", "items": {"type": "string"}, "minItems": 1}, "ignored": {"type": "boolean"}},
      ["ids"], read_only=False)
async def _ignore_emails(server: "McpServer", args: dict[str, Any]) -> Any:
    return await server.api.call("POST", "/api/emails/ignore", body={"ids": args["ids"], "ignored": args.get("ignored", True)})


@tool("export_receipts",
      "Export receipts to a dated folder of PDFs with manifest.csv, for an accountant.",
      {"ids": _IDS}, ["ids"], read_only=False)
async def _export(server: "McpServer", args: dict[str, Any]) -> Any:
    return await server.api.call("POST", "/api/export", body={"ids": args["ids"]})


@tool("call_api",
      "Anything else the app's window can do, through its local API (documented in the app's "
      "docs/API.md): e.g. GET /api/statement/tfl-preview, POST /api/receipts/12/tidy. Use a tool of its "
      "own when there is one. Settings, connections, folders and supplier rules need the Admin level. A "
      "few routes are never Claude's: reset, the licence, Claude's own access, and Mac file pickers.",
      {"method": _s("GET or POST", enum=["GET", "POST"]), "path": _s("e.g. /api/state"),
       "query": {"type": "object", "additionalProperties": True}, "body": {}},
      ["method", "path"], read_only=False)
async def _call_api(server: "McpServer", args: dict[str, Any]) -> Any:
    method, path = args["method"].upper(), str(args["path"]).split("?", 1)[0]
    if not path.startswith("/api/") or ".." in path:
        raise ToolError("Only the app's /api/ routes")
    if any(p.search(path) for p in BLOCKED_API):
        raise ToolError("That one is kept from Claude: do it in the app's window")
    needed = api_level(method, path)
    if not allows(server.mode, needed):
        raise NeedsPermission(needed)
    status, headers, data = await server.api.request(method, path, args.get("query"), args.get("body"))
    kind = headers.get("content-type", "")
    if status >= 400:
        raise ToolError(f"{status}: {data.decode('utf-8', 'replace')[:2000]}")
    if "json" in kind:
        return json.loads(data or b"null")
    if kind.startswith("image/"):
        return Image(data, kind.split(";")[0], path)
    if kind.startswith("application/pdf"):
        return Blob(data, "application/pdf", f"receipt-bridge://{path.strip('/')}", path)
    if kind.startswith("text/"):
        return data.decode("utf-8", "replace")
    return {"content_type": kind, "bytes": len(data)}


# ---- prompts ----------------------------------------------------------------

PROMPTS = {
    "set_up_receipt_bridge": {
        "description": "Set Receipt Bridge up from the start, or for a new company or bank account, step by step.",
        "arguments": [],
        "text": ("Help me set up Receipt Bridge. Run check_setup, tell me in plain words what's done and what isn't, "
                 "then take me through what's left one step at a time: FreeAgent and the right company, the bank "
                 "accounts, the VAT scheme, the folder my receipt photos sync to, Gmail and email rules. Check each "
                 "step worked before the next, and ask before changing anything."),
    },
    "fix_a_problem": {
        "description": "Something in Receipt Bridge isn't working (photos, payments or emails not arriving…): find out why.",
        "arguments": [{"name": "problem", "description": "What's going wrong", "required": False}],
        "text": ("Something isn't right with Receipt Bridge: {problem}. Use check_setup, then check_receipt_folder if "
                 "photos aren't arriving, test_email_rule if a supplier's emails aren't, and get_app_log for the "
                 "detail. Tell me what's wrong and the fix in plain words, and ask before changing anything."),
    },
    "check_unsure_receipts": {
        "description": "Go through the receipts the Mac wasn't sure about, checking each against its picture.",
        "arguments": [],
        "text": ("Use list_unsure_receipts, then for each one read get_receipt_text and look at "
                 "get_receipt_image. Tell me what each receipt really says where it differs from what "
                 "was read (supplier, date, total, VAT, VAT number, a tip or service charge), in a short "
                 "table. Don't change anything until I say which to fix; then use update_receipt."),
    },
    "tax_review": {
        "description": "Where the business stands on tax for a year, and legitimate ways to pay less.",
        "arguments": [{"name": "year", "description": "e.g. 2026/27, or current", "required": False}],
        "text": ("Review my tax position for {year} with Receipt Bridge. Use get_overview (is it a sole "
                 "trader or a company?), get_tax_year and get_tax_returns. Tell me: the profit so far and "
                 "a rough estimate of the tax and NI on it (say it's an estimate and show the working), "
                 "what's due and when, expenses that look miscategorised or missing (compare with "
                 "get_statement's missing receipts), capital purchases and allowances, VAT points, and "
                 "legitimate ways to reduce tax I should ask my accountant about. Change nothing."),
    },
    "audit_period": {
        "description": "Audit a month or accounting year: missing receipts, unexplained or unapproved "
                       "payments, odd categories and VAT.",
        "arguments": [{"name": "period", "description": "YYYY-MM, or YYYY-MM-DD..YYYY-MM-DD", "required": True}],
        "text": ("Audit my books for {period} using Receipt Bridge. Start with get_overview, then "
                 "get_statement for the period. List: payments with no receipt (and whether a suggestion "
                 "exists), payments not approved or not explained in FreeAgent, receipts whose total, date "
                 "or VAT disagree with their payment or FreeAgent's explanation, categories that look "
                 "wrong for the supplier, VAT claimed without a VAT number, and possible duplicates. Read "
                 "receipt text before images. Change nothing: end with a short list of fixes for me to "
                 "approve."),
    },
    "vat_check": {
        "description": "Check the VAT claimed in a VAT quarter against the receipts.",
        "arguments": [{"name": "period", "description": "YYYY-MM-DD..YYYY-MM-DD", "required": True}],
        "text": ("Check the VAT I'm reclaiming for {period}. Use get_statement and freeagent_get "
                 "(bank_transaction_explanations, expenses, vat_returns) and compare each explanation's VAT "
                 "with what its receipt shows (get_receipt_text). Flag VAT claimed without a valid UK VAT "
                 "number, VAT on zero-rated items (train fares, food), foreign VAT, and amounts that don't "
                 "match. Change nothing."),
    },
}


# ---- the protocol -----------------------------------------------------------


class McpServer:
    def __init__(self, service: Any, app: Any, token: str, job_wait: float = 90.0):
        self.service = service
        self.api = _Api(app, token)
        self.job_wait = job_wait

    @property
    def mode(self) -> str:
        return self.service.mcp_mode

    def key(self) -> str | None:
        return read_settings(self.service.config.data_dir).get("key")

    async def wait(self, seconds: float) -> bool:
        """Until the worker has nothing queued or running; False if it still has."""
        loop = asyncio.get_running_loop()
        end = loop.time() + seconds
        await asyncio.sleep(0.2)
        while True:
            with self.service._lock:
                busy = bool(self.service._queued) or self.service._activity.busy
            if not busy:
                return True
            if loop.time() >= end:
                return False
            await asyncio.sleep(0.5)

    async def handle(self, message: Any) -> Any:
        """One JSON-RPC message (or a batch); None when nothing is owed back."""
        if isinstance(message, list):
            answers = [a for a in [await self.handle(m) for m in message] if a is not None]
            return answers or None
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _error(None, -32600, "Not a JSON-RPC 2.0 message")
        method, msg_id = message.get("method"), message.get("id")
        if method is None:
            return None                                  # a response to us: we never ask anything
        is_notification = "id" not in message
        try:
            result = await self._dispatch(method, message.get("params") or {})
        except _RpcError as exc:
            return None if is_notification else _error(msg_id, exc.code, exc.message)
        except Exception as exc:                          # never leave a client hanging
            log.exception("mcp %s failed", method)
            return None if is_notification else _error(msg_id, -32603, f"Receipt Bridge hit a problem: {exc}")
        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    async def _dispatch(self, method: str, params: dict[str, Any]) -> Any:
        if method == "initialize":
            from .updates import VERSION
            asked = params.get("protocolVersion")
            return {
                "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}, "prompts": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "title": "Receipt Bridge", "version": VERSION},
                "instructions": INSTRUCTIONS,
            }
        if method.startswith("notifications/"):
            return None
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": [t.listing() for t in TOOLS.values()]}
        if method == "tools/call":
            return await self.call_tool(params.get("name", ""), params.get("arguments") or {})
        if method == "prompts/list":
            return {"prompts": [{"name": k, "description": v["description"], "arguments": v["arguments"]}
                                for k, v in PROMPTS.items()]}
        if method == "prompts/get":
            prompt = PROMPTS.get(params.get("name", ""))
            if prompt is None:
                raise _RpcError(-32602, "No such prompt")
            args = params.get("arguments") or {}
            return {"description": prompt["description"], "messages": [{
                "role": "user", "content": {"type": "text", "text": prompt["text"].format(
                    period=args.get("period") or "this month", year=args.get("year") or "this year",
                    problem=args.get("problem") or "(ask me what's happening)")}}]}
        if method in ("resources/list", "resources/templates/list"):
            return {"resources": []} if method == "resources/list" else {"resourceTemplates": []}
        raise _RpcError(-32601, f"Method not found: {method}")

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        found = TOOLS.get(name)
        if found is None:
            raise _RpcError(-32602, f"Unknown tool: {name}")
        if not allows(self.mode, found.level):
            return _text_result(json.dumps(_needs_permission(found.level, self.mode), ensure_ascii=False))
        missing = [k for k in found.schema.get("required", []) if k not in arguments]
        if missing:
            return _text_result(f"Missing: {', '.join(missing)}", error=True)
        if not found.read_only or name == "call_api":
            log.info("claude: %s %s", name, json.dumps(arguments)[:300])
        try:
            value = await found.handler(self, arguments)
        except NeedsPermission as exc:
            return _text_result(json.dumps(_needs_permission(exc.needed, self.mode), ensure_ascii=False))
        except ToolError as exc:
            return _text_result(str(exc), error=True)
        except ApiError as exc:
            return _text_result(exc.detail, error=True)
        except (ValueError, TypeError, KeyError) as exc:
            return _text_result(f"That didn't work: {exc}", error=True)
        if isinstance(value, Image):
            content: list[dict[str, Any]] = [{"type": "image", "data": base64.b64encode(value.data).decode(),
                                              "mimeType": value.mime}]
            if value.note:
                content.insert(0, {"type": "text", "text": value.note})
            return {"content": content}
        if isinstance(value, Blob):
            return {"content": [{"type": "text", "text": value.note},
                                {"type": "resource", "resource": {"uri": value.uri, "mimeType": value.mime,
                                                                  "blob": base64.b64encode(value.data).decode()}}]}
        if isinstance(value, str):
            return _text_result(value)
        text = json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))
        if len(text) > MAX_TEXT:
            text = text[:MAX_TEXT] + ("\n…(cut short: ask for less, e.g. a smaller limit or period)")
        result: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
        return result


class _RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def _error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _text_result(text: str, error: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if error:
        out["isError"] = True
    return out


from . import mcp_admin  # noqa: E402,F401  (registers the Admin tools)


def tool_names(level: str = "admin") -> list[str]:
    return [t.name for t in TOOLS.values() if allows(level, t.level)]


__all__ = ["McpServer", "LEVELS", "TOOLS", "ensure_key", "publish_url", "read_settings",
           "bridge_command", "claude_code_command", "claude_desktop_status", "add_to_claude_desktop"]
