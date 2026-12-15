"""Claude's way in (app/mcp_server.py, app/mcp_bridge.py). No network, no
real FreeAgent or Gmail, no real Claude: JSON-RPC sent as a client would.

Guards: it's off until turned on; it needs the key and can't be driven by a
web page; read-only access changes nothing; tools answer with what the
window would show; the bridge relays a stdio client to the app.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from app import mcp_server  # noqa: E402
from app.api import create_app  # noqa: E402
from app.config import Config  # noqa: E402
from app.service import ReceiptService  # noqa: E402

def _pdf(text: str) -> bytes:
    """A one-page PDF whose text layer says `text`, with a proper xref."""
    stream = f"BT /F1 12 Tf 20 150 Td ({text}) Tj ET".encode()
    objects = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
               b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 200]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
               b"<</Length %d>>stream\n" % len(stream) + stream + b"\nendstream",
               b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj" % i + body + b"endobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(out)


PDF = _pdf("Flat white 3.50 VAT 0.58")

# 1x1 PNG
PNG = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")


def _service(tmp: Path) -> ReceiptService:
    return ReceiptService(Config(raw={
        "data_dir": str(tmp / "data"), "export_dir": str(tmp / "exports"),
        "watchers_dir": str(ROOT / "watchers"), "photo_inbox": str(tmp / "inbox"),
        "freeagent": {"credentials_file": str(tmp / "freeagent_credentials.json")},
    }))


def _stage(service: ReceiptService, vendor: str = "Bean There", total: float = 3.5, data: bytes = PDF,
           suffix: str = ".pdf", **extra) -> int:
    folder = service.config.pdf_dir
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{vendor}-{time.time_ns()}{suffix}"
    path.write_bytes(data)
    return service.db.insert_receipt({
        "watcher_id": "manual", "gmail_message_id": f"m-{time.time_ns()}", "vendor": vendor,
        "reference": f"R{time.time_ns()}", "purchased_on": "2026-11-03", "total": total, "currency": "GBP",
        "filename": path.name, "pdf_path": str(path), "pdf_source": "supplier", **extra})


class Client:
    def __init__(self, service: ReceiptService, mode: str = "admin"):
        self.service = service
        if mode != "off":
            service.set_mcp_mode(mode)
        self.app = create_app(service)
        self.app.state.mcp.job_wait = 2
        self.http = TestClient(self.app, base_url="http://127.0.0.1")
        self.n = 0

    def post(self, message, key: str | None = None, **headers):
        key = key if key is not None else mcp_server.read_settings(self.service.config.data_dir).get("key", "")
        return self.http.post("/mcp", content=json.dumps(message),
                              headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", **headers})

    def rpc(self, method: str, params: dict | None = None):
        self.n += 1
        response = self.post({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}})
        assert response.status_code == 200, response.text
        return response.json()

    def tool(self, name: str, /, **arguments):
        answer = self.rpc("tools/call", {"name": name, "arguments": arguments})
        assert "result" in answer, answer
        return answer["result"]

    def data(self, name: str, /, **arguments):
        result = self.tool(name, **arguments)
        assert not result.get("isError"), result
        return json.loads(result["content"][0]["text"])


# ---- access ---------------------------------------------------------------


def test_off_until_turned_on() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        c = Client(_service(Path(tmp)), mode="off")
        assert c.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, key="anything").status_code == 403
        assert c.service.snapshot()["claude"]["mode"] == "off"


def test_needs_the_key() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        c = Client(_service(Path(tmp)), mode="accountant")
        assert c.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, key="wrong").status_code == 401
        assert c.http.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 401
        assert c.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}).json()["result"] == {}
        settings = mcp_server.settings_file(c.service.config.data_dir)
        assert settings.stat().st_mode & 0o777 == 0o600, "the key is for this Mac's user only"


def test_a_web_page_cant_drive_it() -> None:
    """A page can post text/plain without a preflight, and it can't hide its Origin."""
    with tempfile.TemporaryDirectory() as tmp:
        c = Client(_service(Path(tmp)))
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        assert c.post(ping, **{"Content-Type": "text/plain"}).status_code == 415
        assert c.post(ping, Origin="https://evil.example").status_code == 403
        assert c.post(ping, Origin="http://127.0.0.1:8765").status_code == 200
        evil = TestClient(c.app, base_url="http://evil.example")
        assert evil.post("/mcp", json=ping).status_code == 403, "DNS rebinding"


def test_a_new_key_locks_out_the_old_one() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        c = Client(_service(Path(tmp)))
        old = mcp_server.read_settings(c.service.config.data_dir)["key"]
        assert c.http.post("/api/settings/mcp/new-key", headers={"x-receipt-bridge": c.app.state.token}).status_code == 200
        assert c.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, key=old).status_code == 401
        assert c.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 200


def test_claude_cant_change_its_own_access() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        c = Client(_service(Path(tmp)), mode="admin")
        for path in ("/api/settings/mcp", "/api/settings/mcp/new-key", "/api/reset", "/api/licence"):
            result = c.tool("call_api", method="POST", path=path, body={"mode": "admin", "confirm": "reset"})
            assert result.get("isError") and "kept from Claude" in result["content"][0]["text"], path
        assert c.service.mcp_mode == "admin"


# ---- the protocol ---------------------------------------------------------


def test_initialize_and_notifications() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        c = Client(_service(Path(tmp)))
        init = c.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "test", "version": "1"}})["result"]
        assert init["protocolVersion"] == "2025-06-18"
        assert init["serverInfo"]["name"] == "receipt-bridge" and "tools" in init["capabilities"]
        assert "get_receipt_text" in init["instructions"]
        later = c.rpc("initialize", {"protocolVersion": "2099-01-01"})["result"]["protocolVersion"]
        assert later in mcp_server.PROTOCOL_VERSIONS, "an unknown version gets one we speak"
        note = c.post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert note.status_code == 202 and not note.content
        assert c.rpc("nope")["error"]["code"] == -32601
        batch = c.post([{"jsonrpc": "2.0", "id": "a", "method": "ping"},
                        {"jsonrpc": "2.0", "method": "notifications/initialized"}]).json()
        assert batch == [{"jsonrpc": "2.0", "id": "a", "result": {}}]
        assert c.http.get("/mcp").status_code == 405


def test_every_tool_has_a_sound_schema() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        c = Client(_service(Path(tmp)))
        tools = c.rpc("tools/list")["result"]["tools"]
        assert len(tools) == len(mcp_server.TOOLS)
        for t in tools:
            schema = t["inputSchema"]
            assert schema["type"] == "object" and t["description"], t["name"]
            assert set(schema.get("required", [])) <= set(schema["properties"]), t["name"]
            assert t["annotations"]["readOnlyHint"] == mcp_server.TOOLS[t["name"]].read_only


def _explains(result, level: str) -> None:
    """Not an error: what the user has to change, and to try again."""
    assert not result.get("isError"), result
    told = json.loads(result["content"][0]["text"])
    assert told["needs_permission"] == level and told["nothing_was_done"], told
    assert "Settings → Claude" in told["tell_the_user"] and level in told["tell_the_user"]


def test_each_level_has_the_ones_before_it() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        service = _service(Path(tmp))
        receipt = _stage(service)
        fake = _with_freeagent(service, SOLE_TRADER)
        c = Client(service, mode="bookkeeper")
        everything = {t["name"] for t in c.rpc("tools/list")["result"]["tools"]}
        assert everything == set(mcp_server.TOOLS), "always all listed, so Claude can say what to allow"

        # bookkeeper: the day's work, and no accounts or settings
        assert c.data("update_receipt", id=receipt, supplier="Changed") is not None
        assert service.db.get_receipt(receipt)["vendor"] == "Changed"
        fake.asked.clear()
        for name, args in (("freeagent_get", {"path": "company"}), ("get_tax_returns", {}), ("get_tax_year", {}),
                           ("compare_tax_years", {})):
            _explains(c.tool(name, **args), "Accountant")
        assert fake.asked == [], "FreeAgent wasn't even asked"
        _explains(c.tool("update_settings", waiting_days=30), "Admin")
        _explains(c.tool("call_api", method="POST", path="/api/settings", body={"waiting_days": 30}), "Admin")
        assert service.waiting_days != 30

        # accountant: FreeAgent too, still no settings. The same call works at once
        service.set_mcp_mode("accountant")
        assert c.data("freeagent_get", path="company")["company"]["name"] == "Example Lighting"
        _explains(c.tool("get_settings"), "Admin")
        service.set_mcp_mode("admin")
        assert c.data("update_settings", waiting_days=30)["changed"]["waiting_days"]["now"] == 30

        # off: connected, but nothing is read
        service.set_mcp_mode("off")
        for name in mcp_server.TOOLS:
            result = c.rpc("tools/call", {"name": name, "arguments": {}})["result"]
            assert "needs_permission" in result["content"][0]["text"], name


def test_every_route_has_a_level() -> None:
    """call_api: a route nobody gave a level needs Admin, never less."""
    with tempfile.TemporaryDirectory() as tmp:
        c = Client(_service(Path(tmp)), mode="off")
        routes = [(m, re.sub(r"{\w+}", "12", r.path)) for r in c.app.routes if r.path.startswith("/api/")
                  for m in r.methods if m in ("GET", "POST")]
        assert len(routes) > 80
        low = {(m, p) for m, p in routes if mcp_server.api_level(m, p) == "bookkeeper"}
        for m, p in low:
            assert not re.search(r"settings|setup|accounts|disconnect|connect$|vat-scheme|licence$|api/reset|updates|import"
                                 r"|archived|bank-accounts", p) or (m, p) == ("GET", "/api/about/licence"), (m, p)
        assert mcp_server.api_level("POST", "/api/suppliers/12/delete") == "admin"
        assert mcp_server.api_level("POST", "/api/something-new") == "admin"
        assert mcp_server.api_level("GET", "/api/state\n") == "admin"
        assert ("POST", "/api/receipts/file") in low and ("POST", "/api/statement/approve") in low


def test_the_old_settings_never_gain_anything() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        service = _service(Path(tmp))
        service.db.set_state("pref:mcp", "read")
        assert service.mcp_mode == "off" and service.mcp_snapshot()["was_read_only"], "read only could change nothing"
        service.db.set_state("pref:mcp", "full")
        assert service.mcp_mode == "accountant", "Admin is only ever chosen"
        for bad in ("full", "setup", ""):
            try:
                service.set_mcp_mode(bad)
                raise AssertionError(bad)
            except ValueError:
                pass


# ---- tools ----------------------------------------------------------------


def test_overview_and_receipts() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        service = _service(Path(tmp))
        a = _stage(service, "Bean There", 3.5)
        b = _stage(service, "Paper Co", 42.0, purchased_on="2026-10-01")
        c = Client(service)
        overview = c.data("get_overview")
        assert overview["counts"]["pending"] == 2 and overview["claude_access"] == "Admin"
        listed = c.data("list_receipts")
        assert listed["total"] == 2 and [r["id"] for r in listed["receipts"]] == [a, b], "newest first"
        assert c.data("list_receipts", supplier="paper")["receipts"][0]["id"] == b
        assert c.data("list_receipts", min_total=10)["total"] == 1
        assert c.data("list_receipts", date_from="2026-11-01")["receipts"][0]["id"] == a
        assert c.data("list_receipts", status="filed")["total"] == 0
        detail = c.data("get_receipt", id=a)
        assert detail["supplier"] == "Bean There" and detail["total"] == 3.5
        assert "highlights" not in detail, "what's only there to draw the window is left out"
        missing = c.tool("get_receipt", id=999)
        assert missing["isError"] and "no receipt 999" in missing["content"][0]["text"]


def test_receipt_text_before_pictures() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        service = _service(Path(tmp))
        pdf = _stage(service)
        photo = _stage(service, "Corner Cafe", 4.2, data=PNG, suffix=".png", source="photo",
                       extra_json=json.dumps({"rows": ["CORNER CAFE", "Latte 4.20", "TOTAL 4.20"],
                                              "vat_lines": [{"rate": 20, "vat": 0.70}]}))
        c = Client(service)
        text = c.data("get_receipt_text", id=pdf)
        assert "Flat white 3.50" in text["text_from_pdf"] and text["pages"] == 1
        text = c.data("get_receipt_text", id=photo)
        assert text["text_from_photo"] == "CORNER CAFE\nLatte 4.20\nTOTAL 4.20"
        assert text["picked_out"]["vat_lines"] == [{"rate": 20, "vat": 0.70}]

        image = c.tool("get_receipt_image", id=photo)["content"]
        assert image[-1]["type"] == "image" and image[-1]["mimeType"] in ("image/jpeg", "image/png")
        assert len(image[-1]["data"]) > 10
        original = mcp_server._draw_pages
        mcp_server._draw_pages = lambda *a: 0          # the Swift reader isn't built in a test
        try:
            document = c.tool("get_receipt_image", id=pdf)["content"]
        finally:
            mcp_server._draw_pages = original
        assert document[-1]["type"] == "image", "a PDF comes back as a picture of its page, not a file"
        assert document[0]["text"].endswith("page 1")


def test_changes_go_through_the_apps_own_checks() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        service = _service(Path(tmp))
        receipt = _stage(service)
        c = Client(service)
        updated = c.data("update_receipt", id=receipt, supplier="Bean There Ltd", date="2026-11-04", total=3.75)
        assert (updated["supplier"], updated["date"], updated["total"]) == ("Bean There Ltd", "2026-11-04", 3.75)
        row = service.db.get_receipt(receipt)
        assert (row["vendor"], row["purchased_on"], row["total"]) == ("Bean There Ltd", "2026-11-04", 3.75)
        bad = c.tool("update_receipt", id=receipt, paid_by="someone")
        assert bad["isError"], "the API's validation answers, in its own words"
        assert c.tool("update_receipt", id=receipt)["isError"], "nothing to change"
        assert c.data("set_receipt_status", ids=[receipt], status="ignored") == {"ok": True}
        assert service.db.get_receipt(receipt)["status"] == "ignored"
        assert c.data("list_receipts", status="ignored")["receipts"][0]["id"] == receipt


def test_queued_work_is_waited_for() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        service = _service(Path(tmp))
        service.start()
        try:
            c = Client(service)
            result = c.data("sync_freeagent")
            assert "done" in result or result.get("queued") is False
            activity = c.data("get_activity", wait_seconds=5)
            assert activity.get("busy") is False
        finally:
            service.stop()


def test_add_a_file_from_this_mac() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        service = _service(Path(tmp))
        c = Client(service)
        (Path(tmp) / "inbox").mkdir()
        photo = Path(tmp) / "lunch.png"
        photo.write_bytes(PNG)
        added = c.data("add_receipt_file", path=str(photo), paid_by="personal")["added"]
        assert "lunch" in added and list((Path(tmp) / "inbox").rglob(added)), added
        assert c.tool("add_receipt_file", path=str(Path(tmp) / "nope.png"))["isError"]
        notes = Path(tmp) / "notes.txt"
        notes.write_text("hi")
        assert c.tool("add_receipt_file", path=str(notes))["isError"]


def test_freeagent_reads_only_from_freeagent() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        c = Client(_service(Path(tmp)))
        for path in ("https://evil.example/v2/company", "../token", "token_endpoint"):
            assert c.tool("freeagent_get", path=path)["isError"], path
        result = c.tool("freeagent_get", path="company")
        assert result["isError"] and "isn't connected" in result["content"][0]["text"]


def test_prompts() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        c = Client(_service(Path(tmp)))
        names = [p["name"] for p in c.rpc("prompts/list")["result"]["prompts"]]
        assert "audit_period" in names
        got = c.rpc("prompts/get", {"name": "audit_period", "arguments": {"period": "2026-11"}})["result"]
        assert "2026-11" in got["messages"][0]["content"]["text"]


def test_unsure_receipts_point_at_the_picture() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        service = _service(Path(tmp))
        sure = _stage(service, "Bean There", 3.5, total_status="confirmed")
        unsure = _stage(service, "Ruays Pizza", None, data=PNG, suffix=".png", source="photo",
                        extra_json=json.dumps({"rows": ["Rudy's", "To Pay: £54.34"],
                                               "flags": ["Several totals (54.34 or 49.40). A split bill? Enter what you paid."]}))
        c = Client(service)
        listed = c.data("list_unsure_receipts")
        ids = [r["id"] for r in listed["receipts"]]
        assert unsure in ids and sure not in ids, listed
        doubts = next(r for r in listed["receipts"] if r["id"] == unsure)["unsure"]
        assert "No total" in doubts and "Split bill?" in doubts and len(doubts) == len(set(d.lower() for d in doubts))
        text = c.data("get_receipt_text", id=unsure)
        assert text["unsure"] == doubts and "get_receipt_image" in text["advice"]
        assert "Several totals (54.34 or 49.40)" in text["picked_out"]["flags"][0], "the full wording is there too"
        assert "unsure" not in c.data("get_receipt_text", id=sure)


class FakeFreeAgent:
    """Answers FreeAgent GETs from a dict of path → JSON. Made-up figures."""
    connected = True
    credentials = type("Credentials", (), {"environment": "production"})()

    def __init__(self, pages: dict[str, dict]):
        self.pages = pages
        self.asked: list[tuple[str, dict | None]] = []

    def get(self, path, params=None):
        from app.freeagent import FreeAgentError
        self.asked.append((path, params))
        if path not in self.pages:
            raise FreeAgentError(f"FreeAgent GET {path} failed (404): not found")
        body = json.dumps(self.pages[path]).encode()

        class Response:
            content = body
            links: dict = {}

            def json(self):
                return json.loads(body)
        return Response()


YEARS = [{"starts_on": "2025-04-06", "ends_on": "2026-04-05"}, {"starts_on": "2026-04-06", "ends_on": "2027-04-05"}]
SOLE_TRADER = {
    "company": {"company": {"name": "Example Lighting", "type": "UkSoleTrader", "annual_accounting_periods": YEARS,
                            "sales_tax_registration_status": "Registered", "sales_tax_effective_date": "2026-07-04"}},
    "users": {"users": [
        {"url": "https://api.freeagent.com/v2/users/11", "first_name": "Sam", "last_name": "Example", "role": "Owner",
         "ni_number": "AB123456C", "unique_tax_reference": "1234567890", "email": "sam@example.com"},
        {"url": "https://api.freeagent.com/v2/users/12", "first_name": "Al", "last_name": "Counts", "role": "Accountant"}]},
    "users/11/self_assessment_returns": {"self_assessment_returns": [
        {"period_starts_on": "2025-04-06", "period_ends_on": "2026-04-05", "filing_status": "unfiled",
         "payments": [{"label": "Balancing Payment", "amount_due": "1000.00", "due_on": "2027-01-31", "status": "unpaid"}]},
        {"period_starts_on": "2026-04-06", "period_ends_on": "2027-04-05", "filing_status": "unfiled", "payments": []}]},
    "company/tax_timeline": {"timeline_items": [{"description": "VAT Return 11 26", "nature": "Payment Due",
                                                 "dated_on": "2027-01-07", "amount_due": "400.00"}]},
    "vat_returns": {"vat_returns": [
        {"period_starts_on": "2026-07-04", "period_ends_on": "2026-08-31", "filing_status": "filed"},
        {"period_starts_on": "2026-09-01", "period_ends_on": "2026-11-30", "filing_status": "unfiled"}]},
    "vat_returns/2026-08-31": {"vat_return": {"period_ends_on": "2026-08-31", "filing_status": "filed",
                                              "breakdown": {"rows": [{"box_number": 1, "value": "100.00"}]}}},
    "vat_returns/2026-11-30": {"vat_return": {"period_ends_on": "2026-11-30", "filing_status": "unfiled",
                                              "breakdown": {"rows": [{"box_number": 1, "value": "500.00"}]}}},
    "accounting/profit_and_loss/summary": {"profit_and_loss_summary": {"income": "50000", "expenses": "5000",
                                                                       "operating_profit": "45000"}},
    "accounting/trial_balance/summary": {"trial_balance_summary": [
        {"display_nominal_code": "001", "name": "Sales", "total": "-50000"},
        {"display_nominal_code": "285", "name": "Accommodation and Meals", "total": "300.5"},
        {"display_nominal_code": "365", "name": "Office Equipment", "total": "0"},
        {"display_nominal_code": "750", "name": "Bank account", "total": "12000"}]},
    "accounting/balance_sheet": {"balance_sheet": {"total_assets": "12000"}},
    "capital_assets": {"capital_assets": [
        {"description": "Laptop", "purchased_on": "2026-05-01", "asset_type": "Computer Equipment",
         "capital_asset_history": [{"type": "purchase", "date": "2026-05-01", "value": "2000", "tax_value": "2000"}]},
        {"description": "Old van", "purchased_on": "2020-01-01", "disposed_on": "2024-01-01"}]},
}


def _with_freeagent(service: ReceiptService, pages: dict) -> FakeFreeAgent:
    fake = FakeFreeAgent(pages)
    service._freeagent = lambda: fake
    return fake


def test_a_sole_traders_tax_returns() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        service = _service(Path(tmp))
        _with_freeagent(service, SOLE_TRADER)
        c = Client(service, mode="accountant")
        got = c.data("get_tax_returns")
        assert got["business"]["type"] == "sole trader"
        assert "corporation_tax" not in got and "final_accounts" not in got
        sa = got["self_assessment"]
        assert [p["person"] for p in sa] == ["Sam Example"], "only owners, directors and partners file"
        text = json.dumps(got)
        assert "AB123456C" not in text and "1234567890" not in text and "sam@example.com" not in text
        assert [r["breakdown"]["rows"][0]["value"] for r in got["vat"]] == ["100.00", "500.00"], \
            "box figures for the last filed and the unfiled"
        assert got["coming_up"][0]["amount_due"] == "400.00"
        refused = c.tool("get_tax_returns", kind="corporation_tax")
        assert refused["isError"] and "sole trader" in refused["content"][0]["text"]
        one = c.data("get_tax_returns", kind="vat", period_ends_on="2026-11-30")
        assert one["vat"][0]["breakdown"]["rows"][0]["value"] == "500.00"


def test_a_sole_traders_tax_year() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        service = _service(Path(tmp))
        fake = _with_freeagent(service, SOLE_TRADER)
        c = Client(service, mode="accountant")
        got = c.data("get_tax_year", year="2026/27", by_month=True)
        assert got["year"]["starts_on"] == "2026-04-06" and got["year"]["ends_on"] == "2027-04-05"
        assert got["profit_and_loss"]["operating_profit"] == "45000"
        assert got["by_category"]["income"] == [{"code": "001", "name": "Sales", "total": -50000.0}]
        assert got["by_category"]["expenses"] == [{"code": "285", "name": "Accommodation and Meals", "total": 300.5}]
        assert [a["description"] for a in got["capital_assets"]] == ["Laptop"], "an asset sold years ago is left out"
        assert got["capital_assets"][0]["this_year"][0]["tax_value"] == "2000"
        assert [r["period_ends_on"] for r in got["tax_returns"]] == ["2027-04-05"]
        assert "payroll" not in got and "self assessment" in got["note"]
        assert len(got["by_month"]) >= 1 and got["by_month"][0]["month"] == "2026-04"
        assert all(p != "corporation_tax_returns" for p, _ in fake.asked)
        span = next(params for p, params in fake.asked if p == "accounting/trial_balance/summary")
        assert span["from_date"] == "2026-04-06"
        last = c.data("get_tax_year", year="2025/26")
        assert last["year"]["complete"] and last["tax_returns"][0]["payments"][0]["amount_due"] == "1000.00"
        assert c.tool("get_tax_year", year="1999/00")["isError"]


def test_a_companys_tax_adds_corporation_tax_and_payroll() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        service = _service(Path(tmp))
        pages = {**SOLE_TRADER,
                 "company": {"company": {**SOLE_TRADER["company"]["company"], "type": "UkLimitedCompany"}},
                 "corporation_tax_returns": {"corporation_tax_returns": [
                     {"period_ends_on": "2027-04-05", "amount_due": "9000", "filing_status": "draft"}]},
                 "final_accounts_reports": {"final_accounts_reports": []},
                 "payroll/2027": {"periods": [{"period": 0, "status": "filed"}], "payments": []}}
        _with_freeagent(service, pages)
        c = Client(service, mode="accountant")
        got = c.data("get_tax_returns")
        assert got["business"]["type"] == "limited company" and got["corporation_tax"][0]["amount_due"] == "9000"
        year = c.data("get_tax_year", year="2026/27")
        assert year["payroll"]["periods"][0]["status"] == "filed"
        assert any(r["kind"] == "corporation_tax" for r in year["tax_returns"])
        assert "note" not in year


def test_tax_without_freeagent_says_so() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        c = Client(_service(Path(tmp)), mode="accountant")
        result = c.tool("get_tax_year")
        assert result["isError"] and "isn't connected" in result["content"][0]["text"]


def test_comparing_years() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        service = _service(Path(tmp))
        _with_freeagent(service, SOLE_TRADER)
        c = Client(service, mode="accountant")
        got = c.data("compare_tax_years", years=["2025/26", "2026/27"])
        assert [y["year"] for y in got["years"]] == ["2025/26", "2026/27"] and got["years"][0]["complete"]
        sales = next(r for r in got["by_category"] if r["code"] == "001")
        assert sales["totals"] == {"2025/26": -50000.0, "2026/27": -50000.0}
        assert all(r["code"] != "750" for r in got["by_category"]), "the bank account isn't income or an expense"
        assert c.tool("compare_tax_years", years=["2026/27", "current"])["isError"], "the same year twice"


# ---- Admin ----------------------------------------------------------------


BANK = "https://api.freeagent.com/v2/bank_accounts/1"
COMPANY_SETUP = {
    "company": {"company": {"name": "Example Ltd", "type": "UkLimitedCompany", "annual_accounting_periods": YEARS,
                            "url": "https://api.freeagent.com/v2/company"}},
    "users/me": {"user": {"url": "https://api.freeagent.com/v2/users/11", "permission_level": 5}},
    "bank_accounts": {"bank_accounts": [
        {"url": BANK, "name": "Main", "type": "StandardBankAccount", "status": "active", "currency": "GBP",
         "account_number": "12345678", "sort_code": "010203"}]},
}


def test_check_setup_says_whats_wrong() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        service = _service(Path(tmp))
        c = Client(service)
        checks = {i["check"]: i for i in c.data("check_setup")["checks"]}
        assert checks["FreeAgent"]["state"] == "problem" and "connect_freeagent" in checks["FreeAgent"]["fix"]
        assert checks["Gmail"]["state"] == "look"
        assert checks["Receipt folder"]["state"] == "problem", "the folder isn't there"

        _with_freeagent(service, COMPANY_SETUP)
        service.db.set_state("freeagent:reference", json.dumps({"bank_accounts": [{"url": BANK, "name": "Main"}]}))
        got = c.data("check_setup")
        checks = {i["check"]: i for i in got["checks"]}
        assert got["business"]["type"] == "limited company"
        assert "Bills" in checks["FreeAgent permission"]["detail"], "this login can't read the bank"
        assert "None chosen" in checks["Bank accounts"]["detail"]
        assert "12345678" not in json.dumps(got) and "010203" not in json.dumps(got)
        service.db.set_state("freeagent:accounts", json.dumps([BANK]))
        checks = {i["check"]: i for i in c.data("check_setup")["checks"]}
        assert "bank feed" in checks["Bank account Main"]["fix"], "a new account with no payments: no feed yet"


def test_settings_change_and_say_what_they_were() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        service = _service(Path(tmp))
        service.db.set_state("freeagent:reference", json.dumps({"vat": {"scheme": "flat rate", "registered": True}}))
        _with_freeagent(service, COMPANY_SETUP)
        c = Client(service)
        changed = c.data("update_settings", vat_scheme="standard", notify_categories={"new": False}, tfl_from="Bank")["changed"]
        assert changed["vat_scheme"] == {"before": "flat rate", "now": "standard"}
        assert changed["notify_categories"]["now"]["new"] is False and changed["tfl_usual_journey"]["now"]["from"] == "Bank"
        back = c.data("update_settings", vat_scheme="from freeagent")["changed"]
        assert back["vat_scheme"]["now"] == "flat rate"
        assert c.tool("update_settings", waiting_days=400)["isError"]
        assert c.tool("update_settings", mode="admin")["isError"], "Claude's own access isn't a setting here"
        assert "mode" not in c.data("get_settings") and "claude" not in json.dumps(c.data("get_settings")).lower()


def test_receipt_folder_and_its_sync() -> None:
    from app import mcp_admin, setup_guide

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp).resolve()
        service = _service(tmp)
        cloud = tmp / "CloudStorage"
        drive = cloud / "GoogleDrive-someone@example.com" / "My Drive"
        drive.mkdir(parents=True)
        icloud = tmp / "iCloud"
        (icloud / "Receipt Inbox").mkdir(parents=True)
        (icloud / "Receipt Inbox" / "IMG_1.jpg").write_bytes(b"x")
        saved = (mcp_admin.CLOUD_STORAGE, mcp_admin._running, setup_guide.ICLOUD_DRIVE, setup_guide.SHORTCUTS_FOLDER)
        mcp_admin.CLOUD_STORAGE, mcp_admin._running = cloud, lambda app: False
        setup_guide.ICLOUD_DRIVE, setup_guide.SHORTCUTS_FOLDER = icloud, tmp / "no-shortcuts"
        try:
            c = Client(service)
            drives = {d["drive"]: d for d in c.data("check_receipt_folder")["drives_on_this_mac"]}
            assert drives["Google Drive"]["use"] == str(drive) and drives["iCloud Drive"]["has_receipt_inbox"]
            got = c.data("set_receipt_folder", location=str(drive))
            assert got["watching"] == str(drive / "Receipt Inbox") and (drive / "Receipt Inbox" / "Bank").is_dir()
            (drive / "Receipt Inbox" / "Holiday").mkdir()
            checks = {i["check"]: i for i in c.data("check_receipt_folder")["checks"]}
            assert checks["Google Drive app"]["state"] == "problem", "it isn't running"
            assert "Holiday" in checks["Other folders inside"]["detail"]
            assert checks["iPhone Shortcut"]["state"] == "problem" and "1 file(s)" in checks["iPhone Shortcut"]["detail"], \
                "the Shortcut saves to iCloud while the Mac watches Google Drive"
            assert (icloud / "Receipt Inbox" / "IMG_1.jpg").exists(), "checking only looks"
            assert c.tool("set_receipt_folder", location=str(tmp / "nowhere"))["isError"]
        finally:
            (mcp_admin.CLOUD_STORAGE, mcp_admin._running, setup_guide.ICLOUD_DRIVE, setup_guide.SHORTCUTS_FOLDER) = saved


class WritableFreeAgent(FakeFreeAgent):
    writes_allowed = False

    def create_bank_account(self, account):
        assert self.writes_allowed
        self.created = account
        made = {**account, "url": "https://api.freeagent.com/v2/bank_accounts/2", "status": "active"}
        self.pages["bank_accounts"] = {"bank_accounts": [*self.pages["bank_accounts"]["bank_accounts"], made]}
        return made

    def update_bank_account(self, url, changes):
        assert self.writes_allowed
        self.changed = changes
        old = next(a for a in self.pages["bank_accounts"]["bank_accounts"] if a["url"] == url)
        return {**old, **changes}


def test_adding_and_choosing_bank_accounts() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        service = _service(Path(tmp))
        fake = WritableFreeAgent(json.loads(json.dumps(COMPANY_SETUP)))
        service._freeagent = lambda: fake
        service._run_freeagent_sync = lambda: None
        service.db.set_state("freeagent:reference", json.dumps({"bank_accounts": [{"url": BANK, "name": "Main"}]}))
        service.db.set_state("freeagent:accounts", json.dumps([BANK]))
        c = Client(service)
        assert c.tool("add_bank_account", name="main", opening_balance=0)["isError"], "there's one called that"
        got = c.data("add_bank_account", name="Savings", opening_balance=12.5, use_here=True)
        assert got["added"]["name"] == "Savings" and not fake.writes_allowed, "writing is switched off again"
        assert fake.created == {"type": "StandardBankAccount", "name": "Savings", "currency": "GBP",
                                "opening_balance": "12.50", "is_personal": False}
        assert service._freeagent_accounts() == [BANK, got["added"]["url"]], "the one in use stays in use"
        assert c.tool("add_bank_account", name="Card", opening_balance=0, type="credit card")["isError"], "last four digits"
        assert c.data("choose_bank_accounts", urls=[got["added"]["url"]])["before"] == ["Main", "Savings"]
        c.data("update_bank_account", url=BANK, name="Old main", status="hidden")
        assert fake.changed == {"name": "Old main", "status": "hidden"}
        assert c.tool("choose_bank_accounts", urls=["https://api.freeagent.com/v2/bank_accounts/99"])["isError"]
        assert c.data("get_settings")["bank_accounts"] == [
            {"name": "Savings", "url": got["added"]["url"], "used_here": True}], "a hidden one isn't offered"


def test_the_log_hides_sign_in_codes() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        service = _service(Path(tmp))
        service.config.data_dir.mkdir(parents=True, exist_ok=True)
        (service.config.data_dir / "app.log").write_text(
            '07:47 "GET /?state=abcSTATE&iss=https://accounts.google.com&code=4/0SECRETcode&scope=x HTTP/1.1" 200\n'
            "07:48 Authorization: Bearer ya29.TOKENTOKEN\n07:49 FreeAgent sync failed: offline\n")
        c = Client(service)
        text = c.tool("get_app_log")["content"][0]["text"]
        assert "sync failed" in text and not re.search("STATE|SECRET|TOKEN", text), text
        assert c.tool("get_app_log", search="sync")["content"][0]["text"].count("\n") == 0


def test_email_rules() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        service = _service(tmp)
        rules = tmp / "rules"
        rules.mkdir()
        service.config.raw["watchers_dir"] = str(rules)
        (rules / "acme.yaml").write_text(
            "id: acme\nname: Acme\nvendor: Acme\nenabled: true\ngmail_query: 'from:(acme.com)'\n"
            "match: {from_contains: acme.com}\nfields:\n  total: {type: money, required: true, patterns: ['Total (.+)']}\n"
            "pdf: [render_email]\nfilename: '{vendor}.pdf'\n")
        c = Client(service)
        assert c.data("get_email_rule", id="acme")["domain"] == "acme.com"
        got = c.data("update_email_rule", id="acme", enabled=False)
        assert got["before"]["enabled"] and not got["now"]["enabled"]
        undo = c.data("delete_email_rule", id="acme")["undo"]
        assert not (rules / "acme.yaml").exists()
        assert c.data("delete_email_rule", undo=undo)["id"] == "acme" and (rules / "acme.yaml").exists()
        assert c.tool("get_email_rule", id="../x")["isError"]
        _explains(Client(service, mode="accountant").tool("update_email_rule", id="acme", enabled=True), "Admin")


# ---- connecting Claude ----------------------------------------------------


def test_adding_to_claude_desktop_keeps_its_other_servers() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "Claude" / "claude_desktop_config.json"
        config.parent.mkdir()
        config.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "theme": "dark"}))
        assert mcp_server.claude_desktop_status(config) == {"installed": True, "added": False, "current": False}
        mcp_server.add_to_claude_desktop(config)
        data = json.loads(config.read_text())
        assert data["theme"] == "dark" and data["mcpServers"]["other"] == {"command": "x"}
        entry = data["mcpServers"]["receipt-bridge"]
        assert [entry["command"], *entry["args"]] == mcp_server.bridge_command()
        assert mcp_server.claude_desktop_status(config)["current"]
        assert config.with_suffix(".json.bak").exists()
        config.write_text("{not json")
        try:
            mcp_server.add_to_claude_desktop(config)
            raise AssertionError("a broken file must be left alone")
        except ValueError:
            assert config.read_text() == "{not json"


def test_the_bridge_relays_a_stdio_client() -> None:
    """The bridge as Claude starts it, against the app on a real socket."""
    import uvicorn

    with tempfile.TemporaryDirectory() as tmp:
        service = _service(Path(tmp))
        _stage(service)
        service.set_mcp_mode("bookkeeper")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(create_app(service), host="127.0.0.1", port=port, log_level="warning"))
        threading.Thread(target=server.run, daemon=True).start()
        while not server.started:
            time.sleep(0.05)
        mcp_server.publish_url(service.config.data_dir, f"http://127.0.0.1:{port}/")
        try:
            messages = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list_receipts", "arguments": {}}},
            ]
            bridge = subprocess.run(
                [sys.executable, str(ROOT / "app" / "mcp_bridge.py")],
                input="\n".join(json.dumps(m) for m in messages) + "\n",
                capture_output=True, text=True, timeout=60,
                env={**os.environ, "RECEIPT_BRIDGE_DATA": str(service.config.data_dir)})
            answers = {a["id"]: a for a in map(json.loads, bridge.stdout.splitlines())}
            assert set(answers) == {1, 2}, bridge.stdout + bridge.stderr
            assert answers[1]["result"]["serverInfo"]["name"] == "receipt-bridge"
            assert json.loads(answers[2]["result"]["content"][0]["text"])["total"] == 1

            service.set_mcp_mode("off")
            off = subprocess.run(
                [sys.executable, str(ROOT / "app" / "mcp_bridge.py")], input=json.dumps(messages[2]) + "\n",
                capture_output=True, text=True, timeout=60,
                env={**os.environ, "RECEIPT_BRIDGE_DATA": str(service.config.data_dir)})
            _explains(json.loads(off.stdout)["result"], "Bookkeeper")
        finally:
            server.should_exit = True


# ---- FreeAgent sign-in, shared by the worker and Claude -------------------


def test_one_token_refresh_at_a_time() -> None:
    """FreeAgent replaces the refresh token each time: two refreshes at once
    would send a spent one and sign the app out."""
    from app.freeagent import Credentials, FreeAgent, TokenStore

    with tempfile.TemporaryDirectory() as tmp:
        store = TokenStore(Path(tmp) / "token.json")
        store.save({"environment": "sandbox", "access_token": "old", "refresh_token": "R1", "expires_at": 0})
        creds = Credentials(client_id="id", client_secret="s", environment="sandbox", redirect_uri="http://x")
        refreshes = []

        def refresh(self, body):
            refreshes.append(body["refresh_token"])
            time.sleep(0.2)
            self.store.save({"environment": "sandbox", "access_token": "new", "refresh_token": "R2",
                             "expires_at": time.time() + 3600})

        original = FreeAgent._token_request
        FreeAgent._token_request = refresh
        try:
            got = []
            threads = [threading.Thread(target=lambda: got.append(FreeAgent(creds, store)._access_token()))
                       for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        finally:
            FreeAgent._token_request = original
        assert refreshes == ["R1"] and got == ["new"] * 4


if __name__ == "__main__":
    failures = 0
    for name, func in sorted(globals().items()):
        if not name.startswith("test_") or not callable(func):
            continue
        try:
            func()
            print(f"  PASS  {name}")
        except AssertionError as exc:
            failures += 1
            print(f"  FAIL  {name}: {exc}")
        except Exception as exc:
            failures += 1
            print(f"  ERROR {name}: {type(exc).__name__}: {exc}")
    print("\nAll tests passed." if not failures else f"\n{failures} test(s) failed.")
    sys.exit(1 if failures else 0)
