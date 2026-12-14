"""Corrections made in review: validated, settle the matching warnings, and
are remembered (category per supplier, supplier name per VAT number).
Made-up values; no network.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app.filer as filer  # noqa: E402
from app.config import Config  # noqa: E402
from app.service import ReceiptService  # noqa: E402

CATEGORY = "https://fa.test/v2/categories/269"
FLAGS = ["Total couldn't be read. Type it in from the photo.",
         "No currency shown. Which currency?",
         "No date found. Enter it from the receipt.",
         "Supplier name guessed by the Mac. Check it.",
         "Paid from the business account, or personally?",
         "Looks like the same purchase as Example #3 (same amount and card authorisation code 123456)."]


def make() -> tuple[ReceiptService, int, tempfile.TemporaryDirectory]:
    tmp = tempfile.TemporaryDirectory()
    base = Path(tmp.name)
    service = ReceiptService(Config(raw={
        "data_dir": str(base / "data"), "export_dir": str(base / "export"),
        "photo_inbox": str(base / "inbox"), "freeagent": {"credentials_file": str(base / "none.json")}}))
    service.db.set_state("freeagent:reference", json.dumps(
        {"categories": [{"url": CATEGORY, "description": "Computer Software", "nominal_code": "269",
                         "group": "admin_expenses_categories"}]}))
    rid = service.db.insert_receipt({
        "watcher_id": "photo", "source": "photo", "source_id": "sha256:abc", "vendor": "EXAMPLE CAFE LTD",
        "vat_number": "GB123456789", "extra_json": {"flags": list(FLAGS)}})
    return service, rid, tmp


def flags(service: ReceiptService, rid: int) -> list[str]:
    return json.loads(service.db.get_receipt(rid)["extra_json"])["flags"]


def test_correcting_a_field_clears_only_its_warnings() -> None:
    service, rid, tmp = make()
    with tmp:
        service.set_receipt_fields(rid, {"total": "12.5", "currency": "eur"})
        row = service.db.get_receipt(rid)
        assert row["total"] == 12.5 and row["currency"] == "EUR"
        left = flags(service, rid)
        assert not any("Total" in f or "currency" in f for f in left), left
        assert any("same purchase" in f for f in left), "a duplicate warning isn't settled by a total"
        service.set_receipt_fields(rid, {"purchased_on": "2026-03-04", "vendor": "Example Cafe",
                                         "paid_by": "business"})
        assert flags(service, rid) == [FLAGS[-1]]


def test_a_guessed_supplier_you_checked_is_no_longer_a_guess() -> None:
    service, rid, tmp = make()
    with tmp:
        extra = json.loads(service.db.get_receipt(rid)["extra_json"])
        service.db.update_receipt(rid, {"extra_json": {**extra, "supplier_source": "model"}})
        same = service.db.get_receipt(rid)["vendor"]
        service.set_receipt_fields(rid, {"vendor": same})            # left as it was, but checked
        assert json.loads(service.db.get_receipt(rid)["extra_json"])["supplier_source"] == "you"
        assert not any("Supplier name" in f for f in flags(service, rid))


def test_suppliers_you_have_had_are_suggested_most_used_first() -> None:
    service, rid, tmp = make()
    with tmp:
        for i, name in enumerate(["Greggs", "greggs ", "Pret", "Greggs", ""]):
            service.db.insert_receipt({"watcher_id": "photo", "source": "photo", "source_id": f"sha256:n{i}",
                                       "vendor": name, "total": 1.0, "currency": "GBP"})
        for i, name in enumerate(["Boots", "Boots Ltd", "Boot", "Boots", "BOOTS UK Limited"]):
            service.db.insert_receipt({"watcher_id": "photo", "source": "photo", "source_id": f"sha256:b{i}",
                                       "vendor": name, "total": 1.0, "currency": "GBP"})
        names = service.supplier_names()
        assert names[0] == "Boots", names                 # five of them, most often spelt "Boots"
        assert names[1] == "Greggs" and "Pret" in names and "" not in names
        assert not any(n.lower().startswith("boot") for n in names[1:]), "one suggestion per supplier"
        assert sum(n.lower().strip() == "greggs" for n in names) == 1


def test_looks_right_settles_doubts_but_not_blanks() -> None:
    """Files' "Looks right": guessed supplier, possible duplicate… settled;
    a total, currency or payer that's still missing is not."""
    service, rid, tmp = make()
    with tmp:
        service.set_receipt_fields(rid, {"checked": True})
        left = flags(service, rid)
        assert any("Total" in f for f in left) and any("currency" in f for f in left)
        assert any("personally?" in f for f in left)
        assert not any("Supplier name" in f or "same purchase" in f for f in left), left
        service.set_receipt_fields(rid, {"total": 4.5, "currency": "GBP", "paid_by": "business"})
        service.set_receipt_fields(rid, {"checked": True})
        assert flags(service, rid) == [] or all("date" in f.lower() for f in flags(service, rid))


def test_an_expense_is_checked_in_files_like_any_file() -> None:
    """Paid personally doesn't skip the checks: missing details keep it in
    "To check"; once complete it's an expense to claim, still in Files."""
    service, rid, tmp = make()
    with tmp:
        service.set_receipt_fields(rid, {"paid_by": "personal"})
        item = next(r for r in service.receipts("pending") if r["id"] == rid)
        assert item["stage"] == "check" and "No total" in item["issues"], item["issues"]
        service.set_receipt_fields(rid, {"total": 4.5, "currency": "GBP", "purchased_on": "2026-03-04",
                                         "vendor": "Example Cafe"})
        service.set_receipt_fields(rid, {"checked": True})
        item = next(r for r in service.receipts("pending") if r["id"] == rid)
        assert item["stage"] == "expense", item["issues"]
        assert service.review_counts()["files"] == 1 and "expenses" not in service.review_counts()


def test_requests_kept_by_the_old_dry_run_are_forgotten() -> None:
    """Dry run is gone: what it prepared reads as not filed yet."""
    service, rid, tmp = make()
    with tmp:
        filed = service.db.insert_receipt({"watcher_id": "photo", "source": "photo", "source_id": "sha256:def"})
        service.db.update_receipt(rid, {"freeagent_json": json.dumps({"state": "dry_run", "body": {}})})
        service.db.update_receipt(filed, {"freeagent_json": json.dumps(
            {"state": "filed", "url": "e/1", "update": {"state": "dry_run", "parts": []}})})
        service.db.set_state("explained:t/1", json.dumps({"state": "dry_run", "body": {}}))
        service.db.set_state("explained:t/2", json.dumps({"state": "filed", "url": "e/2"}))
        service.db.set_state("freeagent:dry_run", "0")
        service.db.delete_state("tidied:dry_run")
        again = ReceiptService(service.config)
        assert again.db.get_receipt(rid)["freeagent_json"] is None
        assert json.loads(again.db.get_receipt(filed)["freeagent_json"]) == {"state": "filed", "url": "e/1"}
        assert again.db.get_state("explained:t/1") is None and again.db.get_state("explained:t/2")
        assert again.db.get_state("freeagent:dry_run") is None


def test_older_installs_read_two_years_of_payments_once() -> None:
    """They read only 120 days back: the next sync reads from the start."""
    service, _rid, tmp = make()
    with tmp:
        service.db.set_state("freeagent:last_sync", "2026-10-01T00:00:00+00:00")
        service.db.delete_state("tidied:history_two_years")
        again = ReceiptService(service.config)
        assert again.db.get_state("freeagent:last_sync") is None
        again.db.set_state("freeagent:last_sync", "2026-10-02T00:00:00+00:00")
        assert ReceiptService(service.config).db.get_state("freeagent:last_sync")


def test_switching_freeagent_company_forgets_the_old_ones_links() -> None:
    """Sandbox → your real books: nothing that points into the sandbox
    (categories, chosen payments, re-billing) is kept."""
    service, rid, tmp = make()
    with tmp:
        service.db.update_receipt(rid, {"category": CATEGORY, "transaction_url": "https://fa.test/v2/bank_transactions/1",
                                        "freeagent_json": "{}", "extra_json": {"rebill": {"project": "p"}, "flags": []}})
        service.db.set_state("category_for:example cafe", CATEGORY)
        service._check_company("sandbox:https://fa.test/v2/company")       # the first company: nothing to forget
        service._check_company("sandbox:https://fa.test/v2/company")
        assert service.db.get_receipt(rid)["category"] == CATEGORY
        service._check_company("production:https://api.freeagent.com/v2/company")
        row = service.db.get_receipt(rid)
        assert row["category"] is None and row["transaction_url"] is None and row["freeagent_json"] is None
        assert "rebill" not in json.loads(row["extra_json"])
        assert service.db.get_state("category_for:example cafe") is None
        assert row["vendor"] == "EXAMPLE CAFE LTD", "the receipt itself is kept"


def test_no_receipt_needed_explains_the_payment_with_its_own_settings() -> None:
    """A payment's category, VAT and re-billing are set on its Statement
    line; "No receipt needed" builds the explanation from them."""
    service, rid, tmp = make()
    with tmp:
        acct, url = "https://fa.test/v2/bank_accounts/1", "https://fa.test/v2/bank_transactions/9"
        ref = json.loads(service.db.get_state("freeagent:reference"))
        ref.update({"bank_accounts": [{"url": acct, "name": "Example Bank", "currency": "GBP"}],
                    "vat": {"registered": True}, "projects": [{"url": "https://fa.test/v2/projects/1", "name": "P"}]})
        service.db.set_state("freeagent:reference", json.dumps(ref))
        service.db.set_state("freeagent:accounts", json.dumps([acct]))
        service.db.save_bank_transactions([{"url": url, "bank_account": acct, "dated_on": "2026-03-04",
                                            "amount": "-3.30", "unexplained_amount": "-3.30", "description": "EXAMPLE TRAVEL"}])
        try:
            service.set_payment_settings(url, {"vat_rate": "17.5"})
            raise AssertionError("a made-up VAT rate was accepted")
        except ValueError:
            pass
        service.set_payment_settings(url, {"category": CATEGORY, "vat_rate": "0.0",
                                           "rebill": {"project": "https://fa.test/v2/projects/1", "type": "cost"}})
        sent = []
        service._freeagent = lambda: SimpleNamespace(connected=True)
        service._run_freeagent_sync = lambda: None
        original = filer.explain_without_receipt
        filer.explain_without_receipt = lambda c, u, body: sent.append(body) or "e/new"
        try:
            service._run_explain_payment(url, None)
        finally:
            filer.explain_without_receipt = original
        assert json.loads(service.db.get_state(f"explained:{url}"))["state"] == "filed"
        assert sent == [{"bank_transaction": url, "dated_on": "2026-03-04", "gross_value": "-3.30",
                                 "category": CATEGORY, "description": "EXAMPLE TRAVEL (no receipt)",
                                 "sales_tax_rate": "0.0", "project": "https://fa.test/v2/projects/1",
                                 "rebill_type": "cost"}]
        row = next(r for r in service.statement(acct, "2026-03")["rows"] if r["url"] == url)
        assert row["settings"]["category"] == CATEGORY and row["explained_here"]["state"] == "filed"


CAPITAL = "https://fa.test/v2/categories/901"
SALARY = "https://fa.test/v2/categories/902"
USER_ACCOUNTS = [{"url": CAPITAL, "description": "Capital Account", "nominal_code": "901", "group": "general_categories"},
                 {"url": SALARY, "description": "Salary and Bonuses", "nominal_code": "902", "group": "general_categories"}]


def test_money_paid_to_user_explains_with_the_user_and_their_account() -> None:
    """Money moved to your own account: "Money paid to user" on its Bank
    Feed line sends FreeAgent the user and their Capital Account (901) as
    the category, as FreeAgent does itself (with no category it refuses a
    money-out one: 422), and no VAT or re-billing."""
    service, _rid, tmp = make()
    with tmp:
        acct, url = "https://fa.test/v2/bank_accounts/1", "https://fa.test/v2/bank_transactions/11"
        me = "https://fa.test/v2/users/1"
        ref = json.loads(service.db.get_state("freeagent:reference"))
        ref.update({"bank_accounts": [{"url": acct, "name": "Example Bank", "currency": "GBP"}],
                    "vat": {"registered": True}, "users": [{"url": me, "name": "Example Director", "role": "Director"}]})
        ref["categories"] += USER_ACCOUNTS
        service.db.set_state("freeagent:reference", json.dumps(ref))
        service.db.set_state("freeagent:accounts", json.dumps([acct]))
        service.db.save_bank_transactions([{"url": url, "bank_account": acct, "dated_on": "2026-03-05",
                                            "amount": "-500.00", "unexplained_amount": "-500.00",
                                            "description": "TO EXAMPLE PERSONAL // ref"}])
        try:
            service.set_payment_settings(url, {"paid_user": "https://fa.test/v2/users/99"})
            raise AssertionError("a user FreeAgent didn't list was accepted")
        except ValueError:
            pass
        service.set_payment_settings(url, {"category": CATEGORY, "vat_rate": "20.0"})
        settings = service.set_payment_settings(url, {"paid_user": me})
        assert settings == {"category": CAPITAL, "paid_user": me}, "Capital Account, and no VAT"
        try:
            service.set_payment_settings(url, {"paid_user": me, "category": CATEGORY})
            raise AssertionError("a user payment to an expense category was accepted")
        except ValueError:
            pass
        sent = []
        service._freeagent = lambda: SimpleNamespace(connected=True)
        service._run_freeagent_sync = lambda: None
        original = filer.explain_without_receipt
        filer.explain_without_receipt = lambda c, u, body: sent.append(body) or "e/new"
        try:
            service._run_explain_payment(url, None)
        finally:
            filer.explain_without_receipt = original
        assert sent == [{"bank_transaction": url, "dated_on": "2026-03-05", "gross_value": "-500.00",
                         "category": CAPITAL, "paid_user": me, "description": "TO EXAMPLE PERSONAL"}]
        assert service.set_payment_settings(url, {"paid_user": me, "category": SALARY})["category"] == SALARY
        assert service.set_payment_settings(url, {"paid_user": me})["category"] == SALARY, "another user: same account"
        service.db.set_state(f"payment:{url}", json.dumps({"paid_user": me, "category": None}))   # saved by 1.2.45
        assert service._payment_explanation(dict(service._cached_transaction(url)),
                                            service.payment_settings(url), None)[0]["category"] == CAPITAL
        # a category again: no longer paid to a user
        assert service.set_payment_settings(url, {"category": CATEGORY})["paid_user"] is None


def test_changing_freeagent_explanation_to_and_from_money_paid_to_user() -> None:
    service, _rid, tmp = make()
    with tmp:
        acct, url = "https://fa.test/v2/bank_accounts/1", "https://fa.test/v2/bank_transactions/12"
        me = "https://fa.test/v2/users/1"
        ref = json.loads(service.db.get_state("freeagent:reference"))
        ref.update({"bank_accounts": [{"url": acct, "name": "Example Bank", "currency": "GBP"}],
                    "vat": {"registered": True}, "users": [{"url": me, "name": "Example Director"}]})
        ref["categories"] += USER_ACCOUNTS
        service.db.set_state("freeagent:reference", json.dumps(ref))
        service.db.set_state("freeagent:accounts", json.dumps([acct]))

        def explained(explanation: dict) -> None:
            service.db.save_bank_transactions([{"url": url, "bank_account": acct, "dated_on": "2026-03-06",
                "amount": "-200.00", "unexplained_amount": "0", "description": "TRANSFER",
                "bank_transaction_explanations": [{"url": "e/12", "marked_for_review": False, **explanation}]}])

        row = lambda: next(r for r in service.statement(acct, "2026-03")["rows"] if r["url"] == url)
        explained({"category": "c/general", "sales_tax_rate": "20.0"})
        service.set_payment_settings(url, {"paid_user": me})
        assert row()["freeagent"]["changes"] == {"paid_user": me, "category": CAPITAL}
        service.reset_payment_settings(url)

        explained({"category": CAPITAL, "paid_user": me})
        assert row()["freeagent"]["paid_user"] == me and row()["freeagent"]["changes"] == {}
        service.set_payment_settings(url, {"paid_user": me})
        assert row()["freeagent"]["changes"] == {}, "the same user: nothing to send"
        service.set_payment_settings(url, {"paid_user": me, "category": SALARY})
        assert row()["freeagent"]["changes"] == {"category": SALARY}
        service.set_payment_settings(url, {"category": CATEGORY})
        assert row()["freeagent"]["changes"] == {"paid_user": None, "category": CATEGORY}


def test_users_read_from_freeagent_always_include_you() -> None:
    me = {"url": "u/1", "first_name": "Example", "last_name": "Director", "role": "Director"}
    listed = SimpleNamespace(users=lambda: [me, {"url": "u/2", "first_name": "Example", "last_name": "Employee",
                                                  "role": "Employee"}])
    assert ReceiptService._read_users(listed, me) == [{"url": "u/1", "name": "Example Director", "role": "Director"},
                                                      {"url": "u/2", "name": "Example Employee", "role": "Employee"}]

    def refused():
        raise filer.FreeAgentError("FreeAgent GET users failed (403): no access")
    assert ReceiptService._read_users(SimpleNamespace(users=refused), me) == [
        {"url": "u/1", "name": "Example Director", "role": "Director"}]


def test_a_payment_freeagent_explained_starts_from_its_explanation() -> None:
    """The Statement shows FreeAgent's own category, VAT and re-billing; only
    what you change is sent, and "Keep FreeAgent's" forgets it."""
    service, rid, tmp = make()
    with tmp:
        acct, url = "https://fa.test/v2/bank_accounts/1", "https://fa.test/v2/bank_transactions/7"
        project = "https://fa.test/v2/projects/1"
        ref = json.loads(service.db.get_state("freeagent:reference"))
        ref.update({"bank_accounts": [{"url": acct, "name": "Example Bank", "currency": "GBP"}],
                    "vat": {"registered": True}, "projects": [{"url": project, "name": "P"}]})
        service.db.set_state("freeagent:reference", json.dumps(ref))
        service.db.set_state("freeagent:accounts", json.dumps([acct]))
        service.db.save_bank_transactions([{"url": url, "bank_account": acct, "dated_on": "2026-03-03",
            "amount": "-3.30", "unexplained_amount": "0", "description": "EXAMPLE TRANSPORT",
            "bank_transaction_explanations": [{"url": "https://fa.test/e/1", "category": "c/travel",
                                               "sales_tax_rate": "20.0", "project": project,
                                               "rebill_type": "markup", "rebill_factor": "0.25"}]}])
        row = lambda: next(r for r in service.statement(acct, "2026-03")["rows"] if r["url"] == url)
        fa = row()["freeagent"]
        assert fa["explained"] and fa["category"] == "c/travel" and fa["vat_rate"] == "20.0"
        assert fa["rebill"] == {"project": project, "type": "markup", "factor": 25.0} and fa["changes"] == {}
        service.set_payment_settings(url, {"category": CATEGORY, "vat_rate": "0.0"})
        assert row()["freeagent"]["changes"] == {"category": CATEGORY, "sales_tax_rate": "0.0"}
        service.set_payment_settings(url, {"rebill": None})                  # stop re-billing
        assert row()["freeagent"]["changes"]["project"] is None
        sent = []
        service._freeagent = lambda: SimpleNamespace(connected=True)
        service._run_freeagent_sync = lambda: None
        original = filer.update_existing_explanation
        filer.update_existing_explanation = lambda c, u, exp, changes: sent.append(changes) or {}
        try:
            service._run_update_payment_explanation(url)
        finally:
            filer.update_existing_explanation = original
        assert sent[0]["category"] == CATEGORY and sent[0]["project"] is None
        service.set_payment_settings(url, {"category": CATEGORY})
        service.reset_payment_settings(url)
        assert row()["freeagent"]["changes"] == {}


def test_correcting_a_linked_payments_category_sticks() -> None:
    """Linked, then the category was wrong: changed in Bank Feed, sent to
    FreeAgent's explanation, kept on the receipt and for the supplier."""
    service, rid, tmp = make()
    with tmp:
        acct, url = "https://fa.test/v2/bank_accounts/1", "https://fa.test/v2/bank_transactions/5"
        other = "https://fa.test/v2/categories/285"
        ref = json.loads(service.db.get_state("freeagent:reference"))
        ref["bank_accounts"] = [{"url": acct, "name": "Example Bank", "currency": "GBP"}]
        ref["categories"].append({"url": other, "description": "Internet & Telephone", "nominal_code": "285",
                                  "group": "admin_expenses_categories"})
        service.db.set_state("freeagent:reference", json.dumps(ref))
        service.db.set_state("freeagent:accounts", json.dumps([acct]))
        service.db.save_bank_transactions([{"url": url, "bank_account": acct, "dated_on": "2026-09-16", "amount": "-16.94",
            "unexplained_amount": "0", "description": "Adobe",
            "bank_transaction_explanations": [{"url": "e/9", "category": CATEGORY, "sales_tax_rate": "20.0",
                                               "marked_for_review": False, "attachment": {"url": "a/1"}}]}])
        service.db.update_receipt(rid, {"category": CATEGORY, "freeagent_json": json.dumps(
            {"state": "filed", "transaction": url, "url": "e/9"})})
        service.db.set_status(rid, "filed")
        row = lambda: next(r for r in service.statement(acct, "2026-09")["rows"] if r["url"] == url)
        assert row()["status"] == "filed" and row()["freeagent"]["explained"]
        service.set_payment_settings(url, {"category": other})
        assert row()["freeagent"]["changes"] == {"category": other}
        sent = []
        service._freeagent = lambda: SimpleNamespace(connected=True)
        service._run_freeagent_sync = lambda: None
        original = filer.update_existing_explanation
        filer.update_existing_explanation = lambda c, u, exp, changes: sent.append(changes) or {}
        try:
            service._run_approve(url, None)
        finally:
            filer.update_existing_explanation = original
        assert sent == [{"category": other}]
        assert service.db.get_receipt(rid)["category"] == other
        assert service.db.get_state("category_for:example cafe ltd") == other


def test_an_email_for_a_payment_must_be_for_one_that_can_take_it() -> None:
    service, _rid, tmp = make()
    with tmp:
        try:
            service.add_email("", "m1", {"supplier": "Adobe", "total": "16.94", "payment_url": "tx/gone"})
            raise AssertionError("added for a payment that isn't there")
        except ValueError as exc:
            assert "isn't in the statement" in str(exc)


def test_the_receipt_can_be_any_pdf_or_picture_the_email_carries() -> None:
    """An insurer attaches its policy as a PDF: the receipt is what you pick,
    the policy, a photo, or the email itself. Never an SVG (it can hold script)."""
    from app.service import _email_fields, _receipt_attachment

    pdf = {"filename": "policy.pdf", "content_type": "application/pdf", "data": b"%PDF-1.4 policy"}
    photo = {"filename": "image0.jpeg", "content_type": "image/jpeg", "data": b"\xff\xd8 jpeg"}
    svg = {"filename": "logo.svg", "content_type": "image/svg+xml", "data": b"<svg/>"}
    message = SimpleNamespace(message_id="m1", attachments=[pdf, photo, svg],
                              pdf_attachments=lambda: [pdf])
    assert _receipt_attachment(message, "att:0")[1] == ".pdf" and _receipt_attachment(message, "att:1")[1] == ".jpeg"
    assert _receipt_attachment(message, "att:2") is None and _receipt_attachment(message, "att:9") is None
    service, _rid, tmp = make()
    with tmp:
        path, source = service._email_document(message, {"supplier": "X", "amount": 1, "day": ""}, "att:1")
        assert path.suffix == ".jpeg" and path.read_bytes() == photo["data"] and source == "attachment"
        path, _ = service._email_document(message, {"supplier": "X", "amount": 1, "day": ""}, "")
        assert path.read_bytes() == pdf["data"], "no choice: its PDF, as before"
    assert _email_fields({"document": "att:1"})["document"] == "att:1"
    try:
        _email_fields({"document": "../etc"})
        raise AssertionError("a made-up choice was accepted")
    except ValueError:
        pass


def test_an_email_added_for_a_payment_is_approved_straight_away() -> None:
    """Bank Feed's "Use that email" → Add and approve: linked in one go,
    with the category set on the payment."""
    service, _rid, tmp = make()
    with tmp:
        url = "tx/u"
        service.db.set_state(f"email_hint:{url}", json.dumps({"message_id": "m1"}))
        service.db.set_state(f"payment:{url}", json.dumps({"category": CATEGORY}))
        pdf = Path(tmp.name) / "r.pdf"
        pdf.write_bytes(b"%PDF-1.4")
        service._mail_client = lambda account="": (SimpleNamespace(email="me@example.test"), None)
        service._cached_email = lambda chosen, client, mid: SimpleNamespace(thread_id="t", subject="Receipt",
                                                                            date_iso="2026-09-15")
        service._email_document = lambda message, hint, document="": (pdf, "rendered_email")
        approved = []
        service._run_approve = lambda u, rid: approved.append((u, rid))
        service._run_add_email("me@example.test", "m1", {"supplier": "Adobe", "date": "2026-09-15", "total": 16.94,
            "currency": "GBP", "vat": None, "vat_choice": "auto", "paid_by": "business", "payment_url": url})
        rid = approved[0][1]
        row = service.db.get_receipt(rid)
        assert approved == [(url, rid)] and row["transaction_url"] == url and row["category"] == CATEGORY
        assert service.db.get_state(f"email_hint:{url}") is None
        # chosen in the dialog: its category and project win
        other, project = "https://fa.test/v2/categories/285", "https://fa.test/v2/projects/1"
        service._run_add_email("me@example.test", "m2", {"supplier": "JustPark", "date": "2026-08-24", "total": 14.99,
            "currency": "GBP", "vat": None, "vat_choice": "auto", "paid_by": "business", "payment_url": "tx/j",
            "category": other, "project": project})
        row = service.db.get_receipt(approved[1][1])
        assert row["category"] == other and json.loads(row["extra_json"])["rebill"] == {"project": project, "type": "none",
                                                                                       "factor": None}


def test_an_ignored_email_is_remembered_and_not_suggested_for_a_payment() -> None:
    """Emails → right-click → Ignore: kept, undone by Don't ignore, and a
    payment's "An email may be the receipt" doesn't offer it."""
    service, _rid, tmp = make()
    with tmp:
        service.db.set_state("email_hint:tx/1", json.dumps({"message_id": "m1", "supplier": "Hotel", "amount": 9.0,
                                                             "day": "2026-09-01"}))
        assert service.email_suggestion("tx/1")["message_id"] == "m1"
        service.ignore_emails(["m1"])
        assert service.ignored_emails() == {"m1"} and service.email_suggestion("tx/1") is None
        service.ignore_emails(["m1"], ignored=False)
        assert service.ignored_emails() == set() and service.email_suggestion("tx/1") is not None


def test_a_payment_approved_in_freeagent_is_done() -> None:
    """Approved there (not a guess awaiting review): done in the Statement,
    with or without a receipt. A guess waiting for review still needs one."""
    service, rid, tmp = make()
    with tmp:
        acct = "https://fa.test/v2/bank_accounts/1"
        ref = json.loads(service.db.get_state("freeagent:reference"))
        ref["bank_accounts"] = [{"url": acct, "name": "Example Bank", "currency": "GBP"}]
        service.db.set_state("freeagent:reference", json.dumps(ref))
        service.db.set_state("freeagent:accounts", json.dumps([acct]))
        def tx(n, review):
            return {"url": f"t/{n}", "bank_account": acct, "dated_on": f"2026-03-0{n}", "amount": f"-{n}.00",
                    "unexplained_amount": "0", "description": "EXAMPLE",
                    "bank_transaction_explanations": [{"url": f"e/{n}", "category": "c", "marked_for_review": review}]}
        service.db.save_bank_transactions([tx(1, False), tx(2, True)])
        rows = {r["url"]: r for r in service.statement(acct, "2026-03")["rows"]}
        assert rows["t/1"]["status"] == "approved" and rows["t/1"]["approved"]
        assert rows["t/2"]["status"] == "missing" and not rows["t/2"]["approved"]
        summary = service.statement(acct, "2026-03")["summary"]
        assert summary["missing"] == 1 and summary["payments"] == 2


def test_a_receipt_freeagent_attached_to_its_own_guess_still_needs_approval() -> None:
    """Smart Capture attached a receipt and guessed the explanation: not
    done, and not shown as linked or approved, until approved in FreeAgent.
    What FreeAgent called it is shown, so a wrong reading can be fixed."""
    service, rid, tmp = make()
    with tmp:
        acct = "https://fa.test/v2/bank_accounts/1"
        ref = json.loads(service.db.get_state("freeagent:reference"))
        ref["bank_accounts"] = [{"url": acct, "name": "Example Bank", "currency": "GBP"}]
        service.db.set_state("freeagent:reference", json.dumps(ref))
        service.db.set_state("freeagent:accounts", json.dumps([acct]))
        def tx(n, review):
            return {"url": f"t/{n}", "bank_account": acct, "dated_on": f"2026-03-0{n}", "amount": f"-{n}.00",
                    "unexplained_amount": "0", "description": "TRAINLINE",
                    "bank_transaction_explanations": [{"url": f"e/{n}", "category": "c", "marked_for_review": review,
                                                       "description": "Travel - Train - A → B",
                                                       "attachment": {"url": f"a/{n}"}}]}
        service.db.save_bank_transactions([tx(1, True), tx(2, False)])
        st = service.statement(acct, "2026-03")
        rows = {r["url"]: r for r in st["rows"]}
        assert rows["t/1"]["status"] == "review" and not rows["t/1"]["approved"]
        assert rows["t/1"]["freeagent"]["description"] == "Travel - Train - A → B"
        assert rows["t/2"]["status"] == "filed" and rows["t/2"]["approved"]
        assert st["shown"] == {"all": 2, "done": 1, "todo": 1}
        assert st["summary"]["review"] == 1 and st["summary"]["payments"] == 2
        assert service._bank_feed_left() == 1


def test_download_original_saves_a_copy_named_as_the_receipt() -> None:
    """A photo as it arrived, else the PDF; never over a file already there."""
    from unittest import mock

    service, rid, tmp = make()
    with tmp:
        base = Path(tmp.name)
        pdf, photo = base / "r.pdf", base / "IMG_1.HEIC"
        pdf.write_bytes(b"%PDF"); photo.write_bytes(b"heic")
        service.db.update_receipt(rid, {"pdf_path": str(pdf), "filename": "2026-03-04 Old Name GBP4.50.pdf",
                                        "vendor": "Cafe", "purchased_on": "2026-03-04", "total": 4.5, "currency": "GBP"})
        downloads = base / "Downloads"
        with mock.patch("app.service.subprocess.run") as run:
            first = service.download_original(rid, downloads)
            second = service.download_original(rid, downloads)
            service.db.update_receipt(rid, {"original_path": str(photo)})
            third = service.download_original(rid, downloads)
        assert first.name == "2026-03-04 Cafe GBP4.50.pdf" and first.read_bytes() == b"%PDF"
        assert second.name == "2026-03-04 Cafe GBP4.50 (2).pdf"
        assert third.name == "2026-03-04 Cafe GBP4.50.HEIC" and third.read_bytes() == b"heic"
        assert run.call_args.args[0] == ["open", "-R", str(third)]
        service.db.update_receipt(rid, {"pdf_path": None, "original_path": None})
        assert service.download_original(rid, downloads) is None


def test_rebill_to_a_client_is_validated_and_kept_per_receipt() -> None:
    service, rid, tmp = make()
    with tmp:
        ref = json.loads(service.db.get_state("freeagent:reference"))
        ref["projects"] = [{"url": "https://fa.test/v2/projects/7", "name": "Website", "client": "Example Client Ltd"}]
        service.db.set_state("freeagent:reference", json.dumps(ref))
        for bad in ({"project": "https://elsewhere/p/1"}, {"project": "https://fa.test/v2/projects/7", "type": "free"}, "yes"):
            try:
                service.set_receipt_fields(rid, {"rebill": bad})
            except ValueError:
                pass
            else:
                raise AssertionError(f"accepted {bad!r}")
        service.set_receipt_fields(rid, {"rebill": {"project": "https://fa.test/v2/projects/7", "type": "markup", "factor": "12.5"}})
        assert service._rebill(service.db.get_receipt(rid)) == {"project": "https://fa.test/v2/projects/7", "type": "markup", "factor": 12.5}
        assert flags(service, rid), "re-billing doesn't settle the receipt's doubts"
        service.set_receipt_fields(rid, {"rebill": None})
        assert service._rebill(service.db.get_receipt(rid)) is None


def test_bad_corrections_are_refused() -> None:
    service, rid, tmp = make()
    with tmp:
        for bad in ({"total": "-3"}, {"currency": "pounds"}, {"purchased_on": "4/3/2026"},
                    {"paid_by": "someone"}, {"category": "https://elsewhere/1"}, {"status": "filed"}):
            try:
                service.set_receipt_fields(rid, bad)
            except ValueError:
                continue
            raise AssertionError(f"accepted {bad}")
        assert len(flags(service, rid)) == len(FLAGS)


def test_names_and_categories_are_remembered() -> None:
    service, rid, tmp = make()
    with tmp:
        service.set_receipt_fields(rid, {"vendor": "Example Cafe", "category": CATEGORY})
        assert service.db.get_state("supplier_by_vat:GB123456789") == "Example Cafe"
        assert service.db.get_state("category_for:example cafe") == CATEGORY
        other = service.db.insert_receipt({"watcher_id": "photo", "source": "photo", "source_id": "sha256:def",
                                           "vendor": "Example Cafe"})
        assert service._category_for(service.db.get_receipt(other)) == CATEGORY


def test_an_invoice_that_says_reverse_charge_asks_about_it() -> None:
    from datetime import date

    from app.review import Context, review
    from tests.test_filer import env as filer_env
    layout = [{"pieces": [{"t": "[1] Tax to be paid on reverse charge basis"}]}]
    db, rid, tmp = filer_env(total=15.00, extra_json=json.dumps({"layout": layout}))
    with tmp:
        row = db.get_receipt(rid)
        ctx = Context(vat_registered=True, vat_treatment="printed", category_name="Software",
                      waiting_days=7, today=date(2026, 3, 10))
        assert "Reverse charge?" in review(row, None, ctx, overdue=False)["reasons"]
        ctx.vat_treatment = "reverse_charge"
        got = review(row, None, ctx, overdue=False)
        assert "Reverse charge?" not in got["reasons"]
        assert got["will_file"]["vat"] == "Reverse charge (£3.00 due and reclaimed)"


def test_vat_treatment_is_a_supplier_setting() -> None:
    service, rid, tmp = make()
    with tmp:
        service.set_receipt_fields(rid, {"vat_treatment": "reverse_charge"})
        assert service._vat_treatment(service.db.get_receipt(rid)) == "reverse_charge"
        try:
            service.set_receipt_fields(rid, {"vat_treatment": "guess"})
        except ValueError:
            pass
        else:
            raise AssertionError("accepted an unknown VAT treatment")


def connected(service: ReceiptService, base: Path) -> None:
    """A made-up FreeAgent connection: credentials, a token, one account, two payments."""
    import time
    from app.freeagent import TokenStore
    creds = base / "fa.json"
    creds.write_text(json.dumps({"client_id": "x", "client_secret": "y", "environment": "sandbox"}))
    service.config.raw["freeagent"] = {"credentials_file": str(creds)}
    TokenStore(service.config.freeagent_token_file).save(
        {"environment": "sandbox", "access_token": "a", "refresh_token": "r", "expires_at": time.time() + 3600})
    account = "https://fa.test/v2/bank_accounts/1"
    ref = json.loads(service.db.get_state("freeagent:reference"))
    ref.update({"vat": {"registered": True}, "bank_accounts": [{"url": account, "currency": "GBP", "name": "Business"}]})
    service.db.set_state("freeagent:reference", json.dumps(ref))
    service.db.set_state("freeagent:accounts", json.dumps([account]))
    service.db.save_bank_transactions([
        {"url": "tx/1", "bank_account": account, "dated_on": "2026-03-05", "amount": -21.5,
         "unexplained_amount": -21.5, "description": "RAILCO"},
        {"url": "tx/2", "bank_account": account, "dated_on": "2026-03-06", "amount": -9.0,
         "unexplained_amount": -9.0, "description": "CAFE"},
        {"url": "tx/3", "bank_account": account, "dated_on": "2026-03-07", "amount": -9.0,
         "unexplained_amount": -9.0, "description": "CAFE"},
    ])


def email_receipt(service: ReceiptService, n: int, vendor: str, day: str, total: float) -> int:
    return service.db.insert_receipt({"watcher_id": vendor.lower(), "gmail_message_id": f"m{n}", "vendor": vendor,
                                      "purchased_on": day, "total": total, "currency": "GBP",
                                      "pdf_path": __file__, "pdf_source": "attachment"})


def by_id(service: ReceiptService) -> dict[int, dict]:
    return {r["id"]: r for r in service.receipts("pending")}


def test_only_suppliers_you_approved_link_themselves() -> None:
    """No auto-linking unless you ticked "Link {supplier} automatically from
    now on"; filing one by hand never turns it on. Then: an exact named
    match, nothing to check."""
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        rail = email_receipt(service, 1, "Railco", "2026-03-04", 21.5)
        cafe = email_receipt(service, 2, "Cafe", "2026-03-05", 9.0)
        for rid in (rail, cafe):
            service.set_receipt_fields(rid, {"category": CATEGORY})
        item = by_id(service)[rail]
        assert item["group"] == "ready" and item["stage"] == "link" and item["auto_file"] is False
        assert service.auto_link_candidates() == [], "nobody approved these suppliers"
        service.set_receipt_fields(rail, {"auto_file": True})
        service.set_receipt_fields(cafe, {"auto_file": True})
        # Cafe: two identical £9 payments, nearest taken, never asked (§11)
        assert sorted(service.auto_link_candidates()) == sorted([rail, cafe])
        service.set_receipt_fields(cafe, {"auto_file": False})
        assert service.auto_link_candidates() == [rail]
        assert item["payment"]["chips"] == ["Amount", "Name", "Date"]
        assert item["will_file"] == {"type": "Bank explanation", "category": "Computer Software",
                                     "vat": "£0 (none shown)", "attachment": "Supplier PDF"}


def test_a_payment_you_chose_far_from_the_receipt_date_is_marked() -> None:
    """Choosing a payment 3 weeks away is allowed, but its date chip must
    not look like a same-day match."""
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        rail = email_receipt(service, 5, "Railco", "2026-02-12", 21.5)
        service.set_receipt_fields(rail, {"category": CATEGORY})
        assert by_id(service)[rail]["payment"] is None                     # 21 days: not offered
        service.set_payment(rail, "tx/1")
        payment = by_id(service)[rail]["payment"]
        assert payment["pinned"] and payment["far"] and payment["chips"][-1] == "+21 days"


def test_a_smaller_payment_you_chose_files_as_your_share() -> None:
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        dinner = email_receipt(service, 6, "White Kitchen", "2026-03-05", 43.0)
        service.set_receipt_fields(dinner, {"category": CATEGORY})
        service.set_payment(dinner, "tx/1")                                # £21.50: half the bill
        item = by_id(service)[dinner]
        assert item["will_file"]["type"].endswith("your share, £21.50 of £43.00"), item["will_file"]
        assert item["will_file"]["vat"] == "£0 (none shown)"


def test_groups_and_reasons() -> None:
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        for v in ("railco", "cafe", "nowhere", "tipco"):
            service.db.set_state(f"confirmed_supplier:{v}", "1")
        waiting = email_receipt(service, 3, "Nowhere", "2099-01-01", 42.0)
        tip = email_receipt(service, 4, "Cafe", "2026-03-06", 7.5)         # £9 payment exists: a tip?
        for rid in (waiting, tip):
            service.set_receipt_fields(rid, {"category": CATEGORY})
        items = by_id(service)
        assert items[waiting]["group"] == "waiting" and items[waiting]["waiting_until"] == "2099-01-11"
        assert items[tip]["group"] == "needs" and items[tip]["reason"] == "No £7.50 payment"
        assert items[tip]["options"][0]["difference"] == 1.5
        service.set_payment(tip, items[tip]["options"][0]["url"])          # "Use this"
        item = by_id(service)[tip]
        assert item["payment"]["pinned"] and item["payment"]["chips"][0] == "+£1.50"
        assert item["payment"]["far"] is False                              # within the usual days
        assert item["will_file"]["vat"] == "£0 (none shown) + £1.50 tip (0%)"
        try:
            service.set_payment(tip, "https://elsewhere/tx/1")
        except ValueError:
            pass
        else:
            raise AssertionError("pinned a payment that isn't in the cache")


def test_the_statement_shows_which_payments_have_receipts() -> None:
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        email_receipt(service, 1, "Railco", "2026-03-04", 21.5)          # in Match
        service.mark_no_receipt("tx/3", "Tax payment")
        st = service.statement(None, "2026-03")
        status = {r["url"]: r["status"] for r in st["rows"]}
        assert status == {"tx/1": "in_match", "tx/2": "missing", "tx/3": "not_needed"}, status
        assert st["summary"]["with_receipt"] == 1 and st["summary"]["payments"] == 2
        assert st["summary"]["out"] == 39.5
        service.mark_no_receipt("tx/3", None)
        assert {r["url"]: r["status"] for r in service.statement(None, "2026-03")["rows"]}["tx/3"] == "missing"


def test_the_dock_icon_counts_bank_feed_payments_left_to_match_and_approve() -> None:
    """The number on the Dock icon: Bank Feed's "Needs approval" in every
    month, payments missing a receipt or paired with a file, not approved."""
    def left_in_bank_feed() -> int:                # Bank Feed's "Needs approval" (match.js stKind)
        return sum(1 for r in service.statement(None, "all")["rows"]
                   if r["status"] in ("missing", "in_match") and not r["approved"])

    service, _flagged, tmp = make()
    with tmp:
        assert service._bank_feed_left() == 0, "no FreeAgent yet"
        connected(service, Path(tmp.name))
        assert service._bank_feed_left() == left_in_bank_feed() == 3
        email_receipt(service, 1, "Railco", "2026-03-04", 21.5)          # paired in Match: still to approve
        assert service._bank_feed_left() == left_in_bank_feed() == 3
        service.mark_no_receipt("tx/3", "Tax payment")
        assert service._bank_feed_left() == left_in_bank_feed() == 2
        service.db.save_bank_transactions([{                                # approved in FreeAgent: done
            "url": "tx/2", "bank_account": "https://fa.test/v2/bank_accounts/1", "dated_on": "2026-03-06",
            "amount": -9.0, "unexplained_amount": 0, "description": "CAFE",
            "bank_transaction_explanations": [{"url": "e/2", "bank_transaction": "tx/2", "dated_on": "2026-03-06",
                                               "gross_value": "-9.0", "category": CATEGORY,
                                               "marked_for_review": False}]}])
        assert service._bank_feed_left() == left_in_bank_feed() == 1
        assert service.review_counts()["bank_left"] == 1


def test_a_receipt_in_another_currency_is_shown_in_pounds() -> None:
    """The ⓘ by a foreign amount: the £ charged you entered, else what the
    bank payment took (FreeAgent's), else FreeAgent's own conversion of a
    filed expense, else HMRC's rate for the month, fetched once in the
    background."""
    from unittest import mock

    import app.service as service_module

    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        rid = email_receipt(service, 1, "Railco", "2026-03-04", 30.0)
        service.db.update_receipt(rid, {"currency": "EUR"})
        assert by_id(service)[rid]["in_pounds"] is None, "no rates for March yet"
        assert any(k.startswith("hmrc-rates:2026-03") for k in service._queued)
        csv = ("Country/Territories,Currency,Currency Code,Currency Units per £1,Start date,End date\n"
               "Eurozone,Euro,EUR,1.2,01/03/2026,31/03/2026\nFrance,Euro,EUR,1.3,01/03/2026,31/03/2026\n")
        with mock.patch.object(service_module.requests, "get",
                               return_value=SimpleNamespace(text=csv, raise_for_status=lambda: None)) as get:
            key, job = service._jobs.get_nowait()
            job()
            service._queued.discard(key)
        assert "monthly_csv_2026-03.csv" in get.call_args.args[0]
        assert by_id(service)[rid]["in_pounds"] == {"amount": 25.0, "source": "hmrc", "rate": 1.2, "month": "2026-03"}
        assert not service._queued, "fetched once"

        service.set_receipt_fields(rid, {"native_gross": "26.10"})          # the £ charged, entered
        assert by_id(service)[rid]["in_pounds"] == {"amount": 26.1, "source": "charged"}

        gbp = email_receipt(service, 2, "Cafe", "2026-03-06", 9.0)
        assert by_id(service)[gbp]["in_pounds"] is None, "pounds already"

        filed = email_receipt(service, 3, "Hotel", "2026-03-07", 50.0)    # an expense FreeAgent converted
        service.db.update_receipt(filed, {"currency": "EUR", "status": "filed", "freeagent_json": json.dumps(
            {"state": "filed", "kind": "expense", "url": "x/1", "native_gross": 42.3})})
        attached = email_receipt(service, 4, "Railco", "2026-03-04", 25.0)   # filed against a payment: what it took
        service.db.update_receipt(attached, {"currency": "EUR", "status": "filed", "freeagent_json": json.dumps(
            {"state": "filed", "kind": "attach", "url": "e/1", "transaction": "tx/1"})})
        shown = {r["id"]: r["in_pounds"] for r in service.receipts("exported")}
        assert shown[filed] == {"amount": 42.3, "source": "freeagent"}
        assert shown[attached] == {"amount": 21.5, "source": "bank", "date": "2026-03-05"}


def test_filing_an_expense_in_another_currency_keeps_freeagents_pounds() -> None:
    from tests.test_filer import env as filer_env

    db, rid, tmp = filer_env()
    with tmp:
        db.update_receipt(rid, {"currency": "EUR", "paid_by": "personal"})
        client = SimpleNamespace(writes_allowed=False, calls=[],
                                 create_expense=lambda body: {"url": "https://fa.test/v2/expenses/3",
                                                              "native_gross_value": "-18.40"})
        plan = filer.plan_for(db.get_receipt(rid), transaction=None, category_url=CATEGORY,
                              user_url="https://fa.test/v2/users/1", vat_registered=True)
        filer.file_receipt(client, db, rid, plan)
        assert json.loads(db.get_receipt(rid)["freeagent_json"])["native_gross"] == 18.4


def test_labelling_filed_emails_is_a_setting() -> None:
    """Settings → Email: "Label filed emails" wins over config.yaml, and
    while it's off a Gmail sign-in doesn't ask to change email."""
    service, _flagged, tmp = make()
    with tmp:
        assert service.config.label_filed
        service.set_label_filed(False)
        assert not service.config.label_filed and service.snapshot()["label_filed"] is False
        assert "https://www.googleapis.com/auth/gmail.modify" not in service.config.scopes
        again = ReceiptService(Config(raw=dict(service.config.raw, gmail={})))   # kept for next time
        assert not again.config.label_filed
        service.set_label_filed(True)
        assert service.config.label_filed


def test_bank_feed_pills_filter_before_the_page_is_cut() -> None:
    """Needs approval with one payment is one payment on one page, however
    many payments the period has; the pills count the whole period."""
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        service.mark_no_receipt("tx/1", "Tax payment")
        service.mark_no_receipt("tx/3", "Tax payment")
        todo = service.statement(None, "all", limit=1, show="todo")
        assert [r["url"] for r in todo["rows"]] == ["tx/2"] and todo["total_payments"] == 1
        assert todo["shown"] == {"all": 3, "done": 2, "todo": 1}
        done = service.statement(None, "all", limit=1, show="done")
        assert done["total_payments"] == 2 and len(done["rows"]) == 1, "paged within the filter"
        assert service.statement(None, "all", limit=1)["total_payments"] == 3


def test_bank_feed_search_finds_payments_before_counting_and_paging() -> None:
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        email_receipt(service, 1, "Railco Tickets", "2026-03-04", 21.5)    # in Match: its supplier is searched too
        urls = lambda q, **kw: [r["url"] for r in service.statement(None, "2026-03", search=q, **kw)["rows"]]  # noqa: E731
        assert urls("cafe") == ["tx/2", "tx/3"]
        assert urls("tickets") == ["tx/1"]                                 # the receipt's supplier
        assert urls("£21.50") == urls("21.5") == urls("-21.50") == ["tx/1"]
        assert urls("2026-03-07") == ["tx/3"] and urls("cafe 03-06") == ["tx/2"]   # every word must match
        assert urls("nothing like it") == [] and urls("  ") == ["tx/1", "tx/2", "tx/3"]
        found = service.statement(None, "all", limit=1, search="cafe")
        assert found["total_payments"] == 2 and len(found["rows"]) == 1 and found["shown"]["all"] == 2
        assert found["search"] == "cafe"


def test_the_statement_can_show_every_month_newest_first() -> None:
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        month = service.statement(None, "2026-03")
        every = service.statement(None, "all")
        dates = [r["date"] for r in every["rows"]]
        assert dates == sorted(dates, reverse=True), "newest first"
        assert len(every["rows"]) == every["total_payments"] >= len(month["rows"]) == 3
        latest = service.statement(None, "all", limit=2)
        assert [r["url"] for r in latest["rows"]] == [r["url"] for r in every["rows"]][:2]
        assert latest["limit"] == 2 and latest["total_payments"] == every["total_payments"]
        page2 = service.statement(None, "all", limit=2, offset=2)               # Older ›
        assert [r["url"] for r in page2["rows"]] == [r["url"] for r in every["rows"]][2:4] and page2["offset"] == 2
        assert [r["date"] for r in month["rows"]] == sorted(r["date"] for r in month["rows"]), "a month: oldest first, as before"
        assert month["order"] == "oldest" and every["order"] == "newest"
        # the Date arrow swaps them, and pages are cut after sorting
        oldest = service.statement(None, "all", limit=2, order="oldest")
        assert [r["url"] for r in oldest["rows"]] == [r["url"] for r in every["rows"]][::-1][:2] and oldest["order"] == "oldest"
        newest = service.statement(None, "2026-03", order="newest")
        assert [r["url"] for r in newest["rows"]] == [r["url"] for r in month["rows"]][::-1]


def test_bank_feed_periods_are_months_and_accounting_years() -> None:
    """FreeAgent's menu: the months with payments, and the accounting years
    from the first year's end, newest first; a year shows its payments."""
    from app.service import _periods

    days = ["2024-05-02", "2025-03-30", "2025-04-02", "2026-02-10"]
    p = _periods(days, "2024-03-31")
    assert p["months"][-1] == {"period": "2024-05", "label": "May 2024"}
    # from the year with the first payment up to this one, newest first
    assert [y["label"] for y in p["years"]][-2:] == ["Accounting Year 2025/26", "Accounting Year 2024/25"]
    assert p["years"][-2]["period"] == "2025-04-01..2026-03-31"
    start, end = p["years"][0]["period"].split("..")
    assert start <= __import__("datetime").date.today().isoformat() <= end, "the newest is this year"
    assert _periods(days, "")["years"] == [], "no year end yet: months only"
    leap = _periods(["2024-02-29"], "2024-02-29")["years"]                     # a 29 February year end
    assert leap[-1]["period"] == "2023-03-01..2024-02-29" and leap[-2]["period"] == "2024-03-01..2025-02-28"
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        every = service.statement(None, "all")
        first = min(r["date"] for r in every["rows"])
        year = service.statement(None, f"{first}..{first}", limit=50)
        assert year["rows"] and all(r["date"] == first for r in year["rows"])


def test_a_linked_photo_on_the_statement_says_it_is_a_photo() -> None:
    """The panel showed a linked photo in a frame at full size: it didn't
    know it was a photo, so it couldn't scale it as Files does."""
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        photo = Path(tmp.name) / "receipt.jpg"
        photo.write_bytes(b"\xff\xd8\xff")
        rid = service.db.insert_receipt({
            "watcher_id": "photo", "source": "photo", "source_id": "p1", "vendor": "Sainsbury's",
            "purchased_on": "2026-03-06", "total": 9.0, "currency": "GBP", "pdf_path": str(photo)})
        service.db.update_receipt(rid, {"freeagent_json": json.dumps({"transaction": "tx/2"})})
        service.db.set_status(rid, "filed")
        row = next(r for r in service.statement(None, "2026-03")["rows"] if r["url"] == "tx/2")
        assert row["status"] == "filed"
        assert row["receipt"]["is_image"] is True and row["receipt"]["source"] == "photo"
        assert row["receipt"]["page_count"] == 0


def test_the_statement_lists_only_money_going_out() -> None:
    """A client paying an invoice needs no receipt; it only buried the
    payments that do."""
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        account = service.statement(None, "2026-03")["account"]
        service.db.save_bank_transactions([
            {"url": "tx/in", "bank_account": account, "dated_on": "2026-03-08", "amount": 1200.0,
             "unexplained_amount": 1200.0, "description": "CLIENT LTD INV 1042"}])
        st = service.statement(None, "2026-03")
        assert "tx/in" not in {r["url"] for r in st["rows"]}
        assert "in" not in st["summary"] and st["summary"]["out"] == 39.5


def test_use_this_on_an_undated_photo_links_it() -> None:
    """"Use this" did nothing on a photo with no date: the match needs one.
    It borrows the chosen payment's date, and gives it back on undo."""
    import json as _json
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        rid = service.db.insert_receipt({
            "watcher_id": "photo", "source": "photo", "source_id": "p1", "vendor": "Sainsbury's",
            "total": 8.5, "currency": "GBP", "paid_by": "business", "pdf_path": __file__,
            "extra_json": {"flags": ["No date found. Enter it from the receipt.", "Supplier name guessed by the Mac. Check it."]}})
        flags = lambda: _json.loads(service.db.get_receipt(rid)["extra_json"])["flags"]
        status = lambda: {r["url"]: r["status"] for r in service.statement(None, "2026-03")["rows"]}

        service.set_payment(rid, "tx/2")                          # £9.00 on 6 March
        assert service.db.get_receipt(rid)["purchased_on"] == "2026-03-06"
        assert status()["tx/2"] == "in_match"
        assert not any("No date" in f for f in flags()) and any("payment you chose" in f for f in flags())

        service.set_payment(rid, "tx/3")                          # changed your mind: 7 March
        assert service.db.get_receipt(rid)["purchased_on"] == "2026-03-07"

        service.set_payment(rid, None)                            # back to automatic
        assert service.db.get_receipt(rid)["purchased_on"] is None
        assert any("No date found" in f for f in flags()) and not any("payment you chose" in f for f in flags())

        service.set_receipt_fields(rid, {"purchased_on": "2026-03-05"})   # a date you typed stays
        service.set_payment(rid, "tx/2")
        assert service.db.get_receipt(rid)["purchased_on"] == "2026-03-05"


def test_use_this_on_a_photo_with_no_total_links_it() -> None:
    """"Use this" did nothing on a photo whose total wasn't read: the match
    needs one. It borrows the payment's amount (and currency), flagged to
    check, and gives them back on undo. A total you typed stays."""
    import json as _json
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        rid = service.db.insert_receipt({
            "watcher_id": "photo", "source": "photo", "source_id": "p1", "vendor": "Sainsbury's",
            "purchased_on": "2026-03-06", "paid_by": "business", "pdf_path": __file__,
            "extra_json": {"flags": ["Total couldn't be read. Type it in from the photo."]}})
        flags = lambda: _json.loads(service.db.get_receipt(rid)["extra_json"])["flags"]
        status = lambda: {r["url"]: r["status"] for r in service.statement(None, "2026-03")["rows"]}

        service.set_payment(rid, "tx/2")                          # £9.00 on 6 March
        row = service.db.get_receipt(rid)
        assert (row["total"], row["currency"]) == (9.0, "GBP")
        assert status()["tx/2"] == "in_match"
        assert not any("couldn't be read" in f for f in flags()) and any("payment you chose" in f for f in flags())

        service.set_payment(rid, "tx/3")                          # changed your mind
        assert service.db.get_receipt(rid)["total"] == -float(
            next(t["amount"] for t in service.db.bank_transactions(service._freeagent_accounts()) if t["url"] == "tx/3"))

        service.set_payment(rid, None)                            # back to automatic
        row = service.db.get_receipt(rid)
        assert (row["total"], row["currency"]) == (None, None)
        assert any("couldn't be read" in f for f in flags()) and not any("payment you chose" in f for f in flags())

        service.set_receipt_fields(rid, {"total": 8.5})           # a total you typed stays
        service.set_payment(rid, "tx/2")
        assert service.db.get_receipt(rid)["total"] == 8.5


def test_a_payment_naming_the_guessed_supplier_confirms_it() -> None:
    """The Mac guessed "Sainsbury's"; the payment you chose says SAINSBURY'S.
    That settles "Check supplier", which otherwise kept Link hidden."""
    import json as _json
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        service.db.save_bank_transactions([
            {"url": "tx/s", "bank_account": "https://fa.test/v2/bank_accounts/1", "dated_on": "2026-03-09",
             "amount": -4.07, "unexplained_amount": -4.07, "description": "SAINSBURY'S // CARD_PURCHASE"}])
        rid = service.db.insert_receipt({
            "watcher_id": "photo", "source": "photo", "source_id": "p2", "vendor": "Sainsbury's",
            "purchased_on": "2026-03-09", "total": 4.07, "currency": "GBP", "paid_by": "business",
            "pdf_path": __file__, "extra_json": {"flags": ["Supplier name guessed by the Mac. Check it."]}})
        flags = lambda: _json.loads(service.db.get_receipt(rid)["extra_json"])["flags"]
        service.set_payment(rid, "tx/s")
        assert flags() == []
        service.set_payment(rid, "tx/2")                          # CAFE: doesn't name it
        assert flags() == ["Supplier name guessed by the Mac. Check it."]
        service.set_payment(rid, "tx/s")
        service.set_payment(rid, None)
        assert flags() == ["Supplier name guessed by the Mac. Check it."]


class GuessingFreeAgent:
    """FreeAgent with one payment it guessed (marked for approval). The API
    can't approve; deleting the guess leaves the payment unexplained."""
    connected = True

    def __init__(self, url, amount, guess, fail_create=False):
        from app.freeagent import WritesOff
        self.WritesOff = WritesOff
        self.writes_allowed = False
        self.url, self.amount, self.fail_create = url, amount, fail_create
        self.explanations = [guess]
        self.created, self.deleted = [], []

    def _write(self):
        if not self.writes_allowed:
            raise self.WritesOff("write")

    def get_url(self, url):
        explained = sum(float(e["gross_value"]) for e in self.explanations)
        return {"bank_transaction": {"url": self.url, "dated_on": "2026-03-10", "amount": str(self.amount),
                                     "unexplained_amount": str(self.amount - explained),
                                     "bank_transaction_explanations": list(self.explanations)}}

    def delete(self, url):
        self._write()
        self.deleted.append(url)
        self.explanations = [e for e in self.explanations if e["url"] != url]

    def create_explanation(self, body):
        self._write()
        if self.fail_create and "receipt_reference" in body:
            from app.freeagent import FreeAgentError
            raise FreeAgentError("FreeAgent said no (422)")
        made = {**body, "url": f"https://fa.test/v2/bank_transaction_explanations/{len(self.created) + 100}"}
        self.created.append(made)
        self.explanations.append(made)
        return made

    def add_explanation_attachments(self, url, attachments):
        self._write()
        return [{"url": "https://fa.test/v2/attachments/1"}]


def _toolco_receipt(service, base: Path) -> int:
    pdf = base / "toolco.pdf"
    pdf.write_bytes(b"%PDF-1.4 receipt")
    rid = email_receipt(service, 9, "Toolco", "2026-03-10", 12.0)
    service.db.update_receipt(rid, {"pdf_path": str(pdf)})
    return rid


def _guessed(service, fail_create=False):
    """A £12.00 payment FreeAgent guessed as software at 20%, not approved."""
    account = "https://fa.test/v2/bank_accounts/1"
    guess = {"url": "https://fa.test/v2/bank_transaction_explanations/50", "bank_transaction": "tx/g",
             "dated_on": "2026-03-10", "gross_value": "-12.0", "category": CATEGORY,
             "description": "TOOLCO", "sales_tax_rate": "20.0", "marked_for_review": True,
             "is_locked": False, "is_deletable": True}
    service.db.save_bank_transactions([{"url": "tx/g", "bank_account": account, "dated_on": "2026-03-10",
                                        "amount": -12.0, "unexplained_amount": 0, "description": "TOOLCO",
                                        "bank_transaction_explanations": [guess]}])
    client = GuessingFreeAgent("tx/g", -12.0, guess, fail_create)
    service._freeagent = lambda: client
    service._run_freeagent_sync = lambda: None
    return client


def test_approve_replaces_a_guess_with_an_approved_explanation() -> None:
    """FreeAgent's API can't approve a guess, so Approve removes it and
    makes the same explanation, which FreeAgent doesn't mark for approval."""
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        client = _guessed(service)
        service._run_approve("tx/g", None)
        assert client.deleted == ["https://fa.test/v2/bank_transaction_explanations/50"]
        made = client.created[0]
        assert (made["category"], made["sales_tax_rate"], made["gross_value"]) == (CATEGORY, "20.0", "-12.0")
        assert "marked_for_review" not in made
        assert service.db.get_state("replacing:tx/g") is None


def test_approve_sends_your_changes_to_a_payment_already_approved() -> None:
    """One button: Approve on an approved payment you changed updates
    FreeAgent's explanation."""
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        client = _guessed(service)
        tx = dict(service._cached_transaction("tx/g"))
        tx["bank_transaction_explanations"] = [{**client.explanations[0], "marked_for_review": False}]
        service.db.save_bank_transactions([tx])
        sent = []
        original = filer.update_existing_explanation
        filer.update_existing_explanation = lambda c, url, exp, changes: sent.append(changes) or {}
        try:
            service._run_approve("tx/g", None)
            assert sent == [], "nothing changed: nothing sent"
            service.set_payment_settings("tx/g", {"vat_rate": "0.0"})
            service._run_approve("tx/g", None)
        finally:
            filer.update_existing_explanation = original
        assert sent == [{"sales_tax_rate": "0.0"}]
        assert json.loads(service.db.get_state("explained:tx/g"))["state"] == "updated"


def test_approve_with_a_receipt_files_it_in_place_of_the_guess() -> None:
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        client = _guessed(service)
        rid = _toolco_receipt(service, Path(tmp.name))
        service._run_approve("tx/g", rid)
        assert client.deleted and client.created[0]["receipt_reference"] == f"RB-{rid}"
        assert client.created[0]["category"] == CATEGORY, "the guess's category, as you saw it"
        assert service.db.get_receipt(rid)["status"] == "filed"


def test_a_failed_approve_puts_freeagents_explanation_back() -> None:
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        client = _guessed(service, fail_create=True)
        rid = _toolco_receipt(service, Path(tmp.name))
        service._run_approve("tx/g", rid)
        assert client.deleted, "it got as far as removing the guess"
        assert len(client.explanations) == 1 and client.explanations[0]["category"] == CATEGORY
        assert client.explanations[0]["sales_tax_rate"] == "20.0"
        assert "put back" in service._file_results["results"][0]["note"]
        assert client.explanations[0]["gross_value"] == "-12.0"


def test_link_on_a_guess_approves_it_too() -> None:
    """Linking only attached the receipt to FreeAgent's guess, which stayed
    waiting for approval. Link replaces the guess, like Approve."""
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        client = _guessed(service)
        rid = _toolco_receipt(service, Path(tmp.name))
        assert by_id(service)[rid]["payment"]["explained"] is False, "a guess isn't attach-only"
        service._run_file([rid])
        assert client.deleted and client.created[0]["receipt_reference"] == f"RB-{rid}"


def test_a_transfer_is_never_replaced_by_a_receipt() -> None:
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        client = _guessed(service)
        client.explanations[0]["transfer_bank_account"] = "https://fa.test/v2/bank_accounts/2"
        rid = _toolco_receipt(service, Path(tmp.name))
        service._run_approve("tx/g", rid)
        assert client.deleted == [] and client.created == []


class AttachedFreeAgent(GuessingFreeAgent):
    """A guess carrying a receipt FreeAgent attached itself (uploaded on its
    website, or Smart Capture). Attachments are listed by URL; each is read
    for its short-lived download link."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.attached = []

    def get_url(self, url):
        if "/attachments/" in url:
            return {"attachment": {"url": url, "file_name": "uber-receipt.pdf", "content_type": "application/pdf",
                                   "content_src": f"https://s3.test/{url.rsplit('/', 1)[-1]}?signed"}}
        return super().get_url(url)

    def download(self, content_src):
        return b"%PDF-1.4 freeagent's own receipt"

    def add_explanation_attachments(self, url, attachments):
        self._write()
        made = [{"url": f"https://fa.test/v2/attachments/{len(self.attached) + 20}"} for _ in attachments]
        self.attached.append((url, attachments))
        for e in self.explanations:
            if e["url"] == url:
                e["attachments"] = list(e.get("attachments") or []) + made
        return made


def _attached(service, fail_create=False):
    """The £12.00 guess, with a receipt FreeAgent attached to it."""
    client = _guessed(service, fail_create)
    attached = AttachedFreeAgent("tx/g", -12.0, {**client.explanations[0],
                                                 "attachments": ["https://fa.test/v2/attachments/9"],
                                                 "sales_tax_value": "-2.0"}, fail_create)
    tx = dict(service._cached_transaction("tx/g"))
    tx["bank_transaction_explanations"] = list(attached.explanations)
    service.db.save_bank_transactions([tx])
    service._freeagent = lambda: attached
    return attached


def _sheet_row(service, url):
    return next(r for r in service.statement(None, "2026-03")["rows"] if r["url"] == url)


def test_a_receipt_freeagent_attached_comes_into_match_and_is_approved_here() -> None:
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        client = _attached(service)
        assert _sheet_row(service, "tx/g")["status"] == "review"

        assert service._copy_freeagent_receipts(client) == 1
        assert service._copy_freeagent_receipts(client) == 0, "once"
        copy = next(r for r in service.db.list_receipts("pending") if r["source"] == "freeagent")
        assert (copy["vendor"], copy["total"], copy["purchased_on"], copy["transaction_url"]) == \
            ("TOOLCO", 12.0, "2026-03-10", "tx/g")
        assert copy["vat"] == 2.0 and json.loads(copy["extra_json"])["vat_choice"] == "20.0"
        assert Path(copy["pdf_path"]).read_bytes() == b"%PDF-1.4 freeagent's own receipt"
        row = _sheet_row(service, "tx/g")
        assert row["status"] == "in_match" and row["receipt"]["id"] == copy["id"]
        assert by_id(service)[copy["id"]]["document"] == "freeagent"
        assert copy["id"] not in service.auto_link_candidates(), "you approve these yourself"

        service._run_approve("tx/g", copy["id"])
        assert client.deleted == ["https://fa.test/v2/bank_transaction_explanations/50"]
        made = client.created[0]
        assert made["receipt_reference"] == f"RB-{copy['id']}" and made["category"] == CATEGORY
        assert made["sales_tax_rate"] == "20.0"
        assert client.attached and client.attached[0][0] == made["url"], "the receipt goes back on, approved"
        assert service.db.get_receipt(copy["id"])["status"] == "filed"


def test_a_failed_approve_puts_back_freeagents_guess_and_its_receipt() -> None:
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        client = _attached(service, fail_create=True)
        service._copy_freeagent_receipts(client)
        rid = next(r["id"] for r in service.db.list_receipts("pending") if r["source"] == "freeagent")
        service._run_approve("tx/g", rid)
        assert len(client.explanations) == 1 and client.explanations[0]["category"] == CATEGORY
        assert client.attached and client.attached[0][0] == client.explanations[0]["url"]
        assert "and its receipt were put back" in service._file_results["results"][0]["note"]
        extra = json.loads(service.db.get_receipt(rid)["extra_json"])
        assert extra["freeagent_attachments"] == ["https://fa.test/v2/attachments/20"], "ready for another try"


def test_a_receipt_changed_in_freeagent_since_it_was_copied_is_left_alone() -> None:
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        client = _attached(service)
        service._copy_freeagent_receipts(client)
        rid = next(r["id"] for r in service.db.list_receipts("pending") if r["source"] == "freeagent")
        client.explanations[0]["attachments"] = ["https://fa.test/v2/attachments/10"]
        service._run_approve("tx/g", rid)
        assert client.deleted == [] and client.created == []
        assert "has changed" in service._file_results["results"][0]["note"]


def test_a_copy_you_ignored_is_not_made_again() -> None:
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        client = _attached(service)
        service._copy_freeagent_receipts(client)
        rid = next(r["id"] for r in service.db.list_receipts("pending") if r["source"] == "freeagent")
        service.db.set_status(rid, "ignored")
        assert service._copy_freeagent_receipts(client) == 0
        assert _sheet_row(service, "tx/g")["status"] == "review", "back to approving it in FreeAgent"


def test_a_receipt_freeagent_has_on_an_email_receipts_payment_stays_put() -> None:
    """Only the copy may take that payment: another receipt for the same
    amount never replaces the receipt FreeAgent has."""
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        client = _attached(service)
        service._copy_freeagent_receipts(client)
        copy = next(r["id"] for r in service.db.list_receipts("pending") if r["source"] == "freeagent")
        other = _toolco_receipt(service, Path(tmp.name))
        matched = service._matches(service.db.list_receipts("pending"))
        assert matched[copy].transaction["url"] == "tx/g"
        assert matched[other].transaction is None


def test_remove_explanation_leaves_the_payment_unexplained() -> None:
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        client = _guessed(service)
        service._run_remove_explanation("tx/g")
        assert client.explanations == [] and client.created == []
        assert json.loads(service.db.get_state("removed:tx/g"))["explanation"]["category"] == CATEGORY


def test_a_locked_explanation_is_never_removed() -> None:
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        client = _guessed(service)
        client.explanations[0]["is_locked"] = True
        service._run_remove_explanation("tx/g")
        service._run_approve("tx/g", None)
        assert client.deleted == []


def test_remove_file_stops_it_being_suggested_for_that_payment() -> None:
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        rid = email_receipt(service, 1, "Railco", "2026-03-04", 21.5)
        status = lambda: {r["url"]: r["status"] for r in service.statement(None, "2026-03")["rows"]}
        assert status()["tx/1"] == "in_match"                 # suggested automatically
        service.remove_file_from_payment(rid, "tx/1")
        assert status()["tx/1"] == "missing"
        service.set_payment(rid, "tx/1")                       # chosen again: that wins
        assert status()["tx/1"] == "in_match"
        service.remove_file_from_payment(rid, "tx/1")          # and a choice can be removed
        assert status()["tx/1"] == "missing" and service.db.get_receipt(rid)["transaction_url"] is None


def test_a_receipt_waiting_too_long_is_overdue() -> None:
    service, _flagged, tmp = make()
    with tmp:
        connected(service, Path(tmp.name))
        old = service.db.insert_receipt({"watcher_id": "x", "gmail_message_id": "m9", "vendor": "Nowhere",
                                         "purchased_on": "2020-01-01", "total": 99.0, "currency": "GBP"})
        match = {r["id"]: r for r in service.receipts("pending")}[old]["match"]
        assert match["status"] == "waiting" and match["overdue"]
        service.set_waiting_days(90)
        try:
            service.set_waiting_days(0)
        except ValueError:
            pass
        else:
            raise AssertionError("accepted 0 days")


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
