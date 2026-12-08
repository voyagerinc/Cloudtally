"""API, security, accounting-engine and report tests (PRD §12)."""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.core.db import engine
from app.core.security import hash_key
from app.main import app
from app.models import User, UserCompanyAccess
from tests.conftest import TALLY_COMPANY
from tools.mock_tally import demo

client = TestClient(app)


def make_user(db, name, *, superadmin=False, company=None, role=None) -> dict:
    key = f"key-{name}"
    u = User(username=name, api_key_hash=hash_key(key), is_superadmin=superadmin)
    db.add(u)
    db.flush()
    if company:
        db.add(UserCompanyAccess(user_id=u.id, company_id=company, role=role))
    db.commit()
    return {"X-API-Key": key}


@pytest.fixture()
def admin(db):
    return make_user(db, "admin", superadmin=True)


@pytest.fixture()
def books(admin):
    r = client.post("/api/v1/companies", json={"name": "Spool Works", "books_from": "2026-04-01"}, headers=admin)
    assert r.status_code == 201, r.text
    cid = r.json()["id"]
    for name, group, ob in [("HDFC Bank", "Bank Accounts", "100000"), ("Capital", "Capital Account", "-100000"),
                            ("Acme Traders", "Sundry Debtors", None), ("Sales", "Sales Accounts", None),
                            ("Rent", "Indirect Expenses", None), ("Output IGST", "Duties & Taxes", None)]:
        r = client.post(f"/api/v1/companies/{cid}/masters/ledgers",
                        json={"name": name, "group": group, "opening_balance": ob, "is_billwise": group == "Sundry Debtors"},
                        headers=admin)
        assert r.status_code == 201, r.text
    return cid


def voucher(cid, headers, **over):
    body = {"voucher_type": "Sales", "date": "2026-04-20", "party_ledger": "Acme Traders", "action": "post",
            "entries": [{"ledger": "Acme Traders", "debit": "11800",
                         "bills": [{"type": "New Ref", "name": "INV-001", "amount": "11800"}]},
                        {"ledger": "Sales", "credit": "10000"}, {"ledger": "Output IGST", "credit": "1800"}]}
    body.update(over)
    return client.post(f"/api/v1/companies/{cid}/vouchers", json=body, headers=headers)


def test_requires_api_key():
    assert client.get("/api/v1/companies").status_code == 401
    assert client.get("/api/v1/companies", headers={"X-API-Key": "nope"}).status_code == 401


def test_cross_company_access_is_blocked(db, books, admin):
    other = client.post("/api/v1/companies", json={"name": "Other Co", "books_from": "2026-04-01"}, headers=admin).json()["id"]
    clerk = make_user(db, "clerk", company=other, role="accountant")
    assert client.get(f"/api/v1/companies/{books}/masters/ledgers", headers=clerk).status_code == 404
    assert voucher(books, clerk).status_code == 404
    assert [c["id"] for c in client.get("/api/v1/companies", headers=clerk).json()] == [other]
    v = voucher(books, admin).json()
    assert client.get(f"/api/v1/vouchers/{v['id']}", headers=clerk).status_code == 404


def test_role_limits_actions(db, books):
    auditor = make_user(db, "aud", company=books, role="auditor")
    assert client.get(f"/api/v1/reports/trial-balance?company_id={books}", headers=auditor).status_code == 200
    assert voucher(books, auditor).status_code == 403
    sales = make_user(db, "sales", company=books, role="sales_purchase")
    assert voucher(books, sales).status_code == 403          # may not post
    assert voucher(books, sales, action="draft").status_code == 201


def test_unbalanced_voucher_rejected(books, admin):
    r = voucher(books, admin, entries=[{"ledger": "Acme Traders", "debit": "100"}, {"ledger": "Sales", "credit": "90"}])
    assert r.status_code == 422 and "differ by 10" in r.json()["detail"]


def test_unknown_ledger_and_bill_mismatch(books, admin):
    r = voucher(books, admin, entries=[{"ledger": "Ghost", "debit": "1"}, {"ledger": "Sales", "credit": "1"}])
    assert r.json()["code"] == "missing_master"
    r = voucher(books, admin, entries=[{"ledger": "Acme Traders", "debit": "100", "bills": [{"name": "X", "amount": "50"}]},
                                       {"ledger": "Sales", "credit": "100"}])
    assert "bill allocations" in r.json()["detail"]


def test_auto_numbering_and_duplicate_check(books, admin):
    a, b = voucher(books, admin).json(), voucher(books, admin).json()
    assert (a["doc"]["voucher_number"], b["doc"]["voucher_number"]) == ("1", "2")
    r = voucher(books, admin, voucher_number="2")
    assert r.status_code == 422 and r.json()["code"] == "duplicate_voucher"


def test_optimistic_concurrency_on_edit(books, admin):
    v = voucher(books, admin).json()
    body = {**v["doc"], "narration": "first edit", "expected_version": v["version"]}
    assert client.patch(f"/api/v1/vouchers/{v['id']}", json=body, headers=admin).status_code == 200
    stale = client.patch(f"/api/v1/vouchers/{v['id']}", json={**body, "narration": "second"}, headers=admin)
    assert stale.status_code == 409
    versions = client.get(f"/api/v1/vouchers/{v['id']}/versions", headers=admin).json()
    assert [x["snapshot"]["narration"] for x in versions] == ["", "first edit"]


def test_maker_checker_approval(db, books, admin):
    vt = next(t for t in client.get(f"/api/v1/companies/{books}/masters/voucher-types", headers=admin).json() if t["name"] == "Payment")
    client.patch(f"/api/v1/companies/{books}/masters/voucher-types/{vt['id']}",
                 json={"requires_approval": True, "approval_threshold": "5000"}, headers=admin)
    maker = make_user(db, "maker", company=books, role="accountant")
    checker = make_user(db, "checker", company=books, role="approver")
    pay = {"voucher_type": "Payment", "date": "2026-04-21", "action": "post",
           "entries": [{"ledger": "Rent", "debit": "20000"}, {"ledger": "HDFC Bank", "credit": "20000"}]}
    v = client.post(f"/api/v1/companies/{books}/vouchers", json=pay, headers=maker).json()
    assert v["status"] == "pending_approval"
    assert client.post(f"/api/v1/vouchers/{v['id']}/approve", headers=maker).status_code == 403
    v = client.post(f"/api/v1/vouchers/{v['id']}/approve", headers=checker).json()
    assert v["status"] == "approved" and v["approved_by"] == "checker"
    assert client.post(f"/api/v1/vouchers/{v['id']}/post", headers=maker).json()["status"] == "posted"
    small = client.post(f"/api/v1/companies/{books}/vouchers", headers=maker, json={
        **pay, "entries": [{"ledger": "Rent", "debit": "100"}, {"ledger": "HDFC Bank", "credit": "100"}]}).json()
    assert small["status"] == "posted"    # under threshold


def test_period_lock(books, admin):
    fy = client.get(f"/api/v1/companies/{books}/financial-years", headers=admin).json()[0]
    client.patch(f"/api/v1/financial-years/{fy['id']}", json={"locked_upto": "2026-04-30"}, headers=admin)
    r = voucher(books, admin)
    assert r.status_code == 422 and r.json()["code"] == "period_locked"
    assert voucher(books, admin, date="2026-05-02").status_code == 201
    assert voucher(books, admin, date="2025-05-02").json()["code"] == "period_locked"


def test_reports_balance(books, admin):
    voucher(books, admin)
    client.post(f"/api/v1/companies/{books}/vouchers", headers=admin, json={
        "voucher_type": "Receipt", "date": "2026-05-05", "action": "post",
        "entries": [{"ledger": "HDFC Bank", "debit": "5000"},
                    {"ledger": "Acme Traders", "credit": "5000", "bills": [{"type": "Agst Ref", "name": "INV-001", "amount": "-5000"}]}]})
    client.post(f"/api/v1/companies/{books}/vouchers", headers=admin, json={
        "voucher_type": "Payment", "date": "2026-05-06", "action": "post",
        "entries": [{"ledger": "Rent", "debit": "2500"}, {"ledger": "HDFC Bank", "credit": "2500"}]})
    voucher(books, admin, action="draft", date="2026-05-07")   # drafts never count
    q = f"company_id={books}&from_date=2026-04-01&to_date=2027-03-31"
    tb = client.get(f"/api/v1/reports/trial-balance?{q}", headers=admin).json()
    # Dr: HDFC 102,500 + Acme 6,800 + Rent 2,500 = Cr: Capital 100,000 + Sales 10,000 + IGST 1,800
    assert tb["difference"] == "0.00" and tb["total_debit"] == "111800.00"
    pl = client.get(f"/api/v1/reports/profit-loss?{q}", headers=admin).json()
    assert pl["net_profit"] == "7500.00"
    bs = client.get(f"/api/v1/reports/balance-sheet?company_id={books}&as_of=2027-03-31", headers=admin).json()
    assert bs["difference"] == "0.00", bs
    os_ = client.get(f"/api/v1/reports/outstanding?company_id={books}&as_of=2026-06-30", headers=admin).json()
    assert os_["total"] == "6800.00" and os_["bills"][0]["bill"] == "INV-001"
    bill = os_["bills"][0]
    assert (bill["dr"], bill["cr"]) == ("6800.00", "0.00") and os_["total_dr"] == "6800.00"      # Dr / Cr, no minus
    assert os_["periods"] == ["0-30", "31-60", "61-90", "91-120", "121-150", "151-180", "181-365", "Above 365"]
    age = bill["age_days"]
    own = client.get(f"/api/v1/reports/outstanding?company_id={books}&as_of=2026-06-30&ageing=15,45",
                     headers=admin).json()                                                         # the user's periods
    assert own["periods"] == ["0-15", "16-45", "Above 45"]
    assert own["bills"][0]["bucket"] == ("0-15" if age <= 15 else "16-45" if age <= 45 else "Above 45")
    assert own["ageing"][own["bills"][0]["bucket"]] == "6800.00"
    due = client.get(f"/api/v1/reports/outstanding?company_id={books}&as_of=2026-06-30&ageing=15,45&age_by=due",
                     headers=admin).json()
    assert due["age_by"] == "due" and due["bills"][0]["bucket"] in due["periods"]
    assert client.get(f"/api/v1/reports/outstanding?company_id={books}&ageing=abc", headers=admin).status_code == 422
    led = next(x for x in tb["lines"] if x["name"] == "HDFC Bank")
    st = client.get(f"/api/v1/reports/ledger?company_id={books}&ledger_id={led['ledger_id']}&from_date=2026-04-01&to_date=2027-03-31",
                    headers=admin).json()
    assert st["opening"] == "100000.00" and st["closing"] == "102500.00" and len(st["lines"]) == 2


def test_cancelled_voucher_leaves_reports(books, admin):
    v = voucher(books, admin).json()
    client.post(f"/api/v1/vouchers/{v['id']}/cancel", json={"reason": "wrong party"}, headers=admin)
    tb = client.get(f"/api/v1/reports/trial-balance?company_id={books}&from_date=2026-04-01&to_date=2027-03-31", headers=admin).json()
    assert tb["total_debit"] == "100000.00"


def test_csv_export_is_audited(books, admin):
    voucher(books, admin)
    r = client.get(f"/api/v1/reports/day-book?company_id={books}&from_date=2026-04-01&to_date=2026-04-30&format=csv", headers=admin)
    assert r.status_code == 200 and r.text.startswith("id,date,voucher_type")
    audit = client.get(f"/api/v1/audit?company_id={books}&action=report.export", headers=admin).json()
    assert len(audit) == 1 and audit[0]["actor"] == "admin"


def test_sensitive_fields_masked(books, admin):
    client.post(f"/api/v1/companies/{books}/masters/ledgers", headers=admin,
                json={"name": "ICICI", "group": "Bank Accounts", "bank_account_no": "001234567890", "pan": "ABCDE1234F"})
    led = next(x for x in client.get(f"/api/v1/companies/{books}/masters/ledgers?q=ICICI", headers=admin).json())
    assert led["bank_account_no"].endswith("7890") and "1234567" not in led["bank_account_no"]


def test_audit_log_is_append_only(books):
    with pytest.raises(DBAPIError, match="append-only"):
        with engine.begin() as conn:
            conn.execute(text("UPDATE audit_events SET actor = 'mallory'"))
    with pytest.raises(DBAPIError, match="append-only"):
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM audit_events"))


def test_connector_rejects_public_tally_host(books, admin):
    r = client.put(f"/api/v1/sync/connectors/{books}", json={"host": "8.8.8.8", "tally_company_name": "X"}, headers=admin)
    assert r.status_code == 422
    r = client.put(f"/api/v1/sync/connectors/{books}", json={"host": "192.168.1.20", "tally_company_name": "X"}, headers=admin)
    assert r.status_code == 200 and r.json()["outbound_enabled"] is False


def test_sync_mode_one_way_or_bidirectional(books, admin):
    url, base = f"/api/v1/sync/connectors/{books}", {"host": "192.168.1.20", "tally_company_name": "X"}
    r = client.put(url, json={**base, "sync_mode": "one_way"}, headers=admin).json()
    assert (r["sync_mode"], r["inbound_enabled"], r["outbound_enabled"]) == ("one_way", True, False)
    voucher(books, admin)   # entered in the software while one way: queued, not sent
    assert client.get(url, headers=admin).json()["waiting_for_tally"] == 1
    r = client.put(url, json={**base, "sync_mode": "bidirectional"}, headers=admin)
    assert r.status_code == 409 and "waiting for Tally" in r.json()["detail"]
    r = client.put(url, json={**base, "sync_mode": "bidirectional", "queued_changes": "discard"}, headers=admin).json()
    assert (r["sync_mode"], r["outbound_enabled"], r["queued_changes_discarded"], r["waiting_for_tally"]) == \
        ("bidirectional", True, 1, 0)
    r = client.put(url, json={**base, "sync_mode": "one_way"}, headers=admin).json()
    assert r["outbound_enabled"] is False


def test_correlation_id_round_trips(books, admin):
    r = client.get(f"/api/v1/companies/{books}", headers={**admin, "X-Correlation-ID": "abc123"})
    assert r.headers["X-Correlation-ID"] == "abc123"


def test_ui_is_served():
    r = client.get("/")
    assert r.status_code == 200 and "Tally Cloud" in r.text


def test_open_multiple_tally_companies_with_separate_books(admin, mock):
    demo(mock, "Second Co")
    target = {"host": "127.0.0.1", "port": mock.port}
    found = client.post("/api/v1/import/tally/discover", json=target, headers=admin).json()["companies"]
    assert {c["name"]: c["erp_company_id"] for c in found} == {TALLY_COMPANY: None, "Second Co": None}

    ids = {}
    for name in (TALLY_COMPANY, "Second Co"):
        r = client.post("/api/v1/import/tally/link", json={**target, "tally_company_name": name}, headers=admin)
        assert r.status_code == 201, r.text
        ids[name] = r.json()["company_id"]
    assert ids[TALLY_COMPANY] != ids["Second Co"]

    again = client.post("/api/v1/import/tally/link", json={**target, "tally_company_name": "Second Co",
                                                            "erp_company_name": "Copy"}, headers=admin)
    assert again.status_code == 409
    found = client.post("/api/v1/import/tally/discover", json=target, headers=admin).json()["companies"]
    assert {c["name"]: c["erp_company_id"] for c in found} == ids

    # Each linked company holds only its own Tally company's masters
    for name, cid in ids.items():
        conn = client.get(f"/api/v1/sync/connectors/{cid}", headers=admin).json()
        assert conn["tally_company_name"] == name and conn["outbound_enabled"] is False
        assert client.get(f"/api/v1/companies/{cid}/masters/ledgers", headers=admin).json()


def test_party_bank_accounts_are_masked_unless_revealed(db, books, admin):
    body = {"name": "Anu Engraver", "group": "Sundry Creditors", "pan": "AOZPG4781P", "address": "H. No. 26A\nFaridabad",
            "mobile": "9205234114", "msme_type": "Micro", "msme_udyam_no": "UDYAM-HR-03-0023487",
            "party_banks": [{"bank_name": "Indian Bank", "account_no": "6336035075", "ifsc": "IDIB000B137"}]}
    assert client.post(f"/api/v1/companies/{books}/masters/ledgers", json=body, headers=admin).status_code == 201
    url = f"/api/v1/companies/{books}/masters/ledgers?q=Anu"
    auditor = make_user(db, "aud", company=books, role="auditor")
    masked = client.get(url, headers=auditor).json()[0]
    assert masked["party_banks"][0]["account_no"] == "••••••5075" and masked["pan"] == "••••••781P"
    assert masked["address"] == "H. No. 26A\nFaridabad" and masked["msme_udyam_no"] == "UDYAM-HR-03-0023487"
    assert client.get(url + "&reveal=true", headers=auditor).status_code == 403
    assert client.get(url + "&reveal=true", headers=admin).json()[0]["party_banks"][0]["account_no"] == "6336035075"


def test_ledger_form_checks_formats_and_edits(db, books, admin):
    url = f"/api/v1/companies/{books}/masters/ledgers"
    bad = client.post(url, json={"name": "X", "group": "Sundry Creditors", "pan": "ABC", "gstin": "06AOZ"}, headers=admin)
    assert bad.status_code == 422 and "PAN must be" in bad.text and "GSTIN must be" in bad.text
    bad = client.post(url, json={"name": "X", "group": "Sundry Creditors",
                                 "party_banks": [{"bank_name": "HDFC", "account_no": "123456", "ifsc": "HDFC123"}]}, headers=admin)
    assert bad.status_code == 422 and "IFSC must be" in bad.text
    mismatch = client.post(url, json={"name": "X", "group": "Sundry Creditors", "pan": "AOZPG4781P",
                                      "gstin": "06ABCDE1234F1Z5"}, headers=admin)
    assert mismatch.status_code == 422 and "does not contain the PAN" in mismatch.text

    led = client.post(url, json={"name": "Anu Engraver", "group": "Sundry Creditors", "pan": " aozpg4781p ",
                                 "email": "anu@example.com", "is_billwise": True, "credit_days": 15}, headers=admin).json()
    assert led["pan"] == "AOZPG4781P"
    other = client.post(url, json={"name": "Other Party", "group": "Sundry Creditors"}, headers=admin).json()
    renamed = client.patch(f"{url}/{other['id']}", json={"name": "anu engraver"}, headers=admin)
    assert renamed.status_code == 422 and "already exists" in renamed.text
    edited = client.patch(f"{url}/{led['id']}", json={"email": None, "mobile": "9205234114", "expected_version": led["version"]},
                          headers=admin)
    assert edited.status_code == 200 and edited.json()["email"] is None and edited.json()["mobile"] == "9205234114"
    stale = client.patch(f"{url}/{led['id']}", json={"mobile": "1", "expected_version": led["version"]}, headers=admin)
    assert stale.status_code == 409


def test_old_tally_data_does_not_block_unrelated_edits(db, books, admin):
    from app.models import Ledger
    url = f"/api/v1/companies/{books}/masters/ledgers"
    led = client.post(url, json={"name": "Legacy Party", "group": "Sundry Debtors"}, headers=admin).json()
    row = db.get(Ledger, led["id"])
    row.pan, row.gstin = "AGOPS1077K1", "06ABCDE1234F1Z5"   # as imported from Tally: bad PAN, mismatching GSTIN
    db.commit()
    assert client.patch(f"{url}/{led['id']}", json={"mobile": "9999999999"}, headers=admin).status_code == 200


def test_next_financial_year_opens_by_itself(db, books, admin):
    """Like Tally: books from 1 Apr 2026, a voucher in May 2027 opens 2027-28; a typo in 2040 does not."""
    from app.models import FinancialYear
    r = voucher(books, admin, date="2027-05-10", number="NY-1")
    assert r.status_code == 201, r.text
    years = sorted((fy.start_date.isoformat(), fy.end_date.isoformat())
                   for fy in db.query(FinancialYear).filter(FinancialYear.company_id == books))
    assert years == [("2026-04-01", "2027-03-31"), ("2027-04-01", "2028-03-31")]
    r = voucher(books, admin, date="2040-01-01", number="NY-2")
    assert r.status_code == 422 and r.json()["code"] == "period_locked" and "5 years" in r.json()["detail"]
    assert voucher(books, admin, date="2026-03-31", number="NY-3").json()["code"] == "period_locked"  # before books


def test_long_hsn_descriptions_from_tally_are_kept(db, books):
    """Tally allows long HSN/SAC descriptions; they once broke the stock item import (varchar 300)."""
    from app.models import StockItem
    text_ = "Ethernet patch panel, 24 port, rack mount, " * 20      # about 900 characters
    db.add(StockItem(company_id=books, name="Patch Panel 24", unit="Nos", hsn_description=text_))
    db.commit()
    assert len(db.query(StockItem).filter_by(company_id=books, name="Patch Panel 24").one().hsn_description) == len(text_)


def test_sales_register_matches_tally(db, books, admin):
    """Invoice value = the party's amount; tax = GST ledgers only (Tally marks other ledgers "Others");
    proforma invoices are memos and stay out, as in Tally's Sales Register."""
    from app.models import Ledger, VoucherType
    db.query(Ledger).filter(Ledger.company_id == books).update({"tax_type": "Others"})
    db.query(Ledger).filter_by(company_id=books, name="Output IGST").update({"tax_type": "GST", "gst_duty_head": "IGST"})
    db.add(VoucherType(company_id=books, name="Proforma Invoice", base_type="Sales"))
    db.commit()
    assert voucher(books, admin, number="INV-1").status_code == 201
    assert voucher(books, admin, number="PF-1", voucher_type="Proforma Invoice",
                   entries=[{"ledger": "Acme Traders", "debit": "5900"}, {"ledger": "Sales", "credit": "5000"},
                            {"ledger": "Output IGST", "credit": "900"}]).status_code == 201
    r = client.get(f"/api/v1/reports/register?company_id={books}&base_type=Sales&from_date=2026-04-01&to_date=2026-04-30",
                   headers=admin).json()
    assert [(v["amount"], v["tax"]) for v in r["vouchers"]] == [("11800.00", "1800.00")]
    assert r["total"] == "11800.00" and r["not_included"] == [{"voucher_type": "Proforma Invoice", "vouchers": 1}]


def test_page_loads_the_current_version_of_its_script():
    """After an update the browser must not keep using an old app.js (a new report was missing from the list)."""
    from app import __version__
    r = client.get("/")
    assert r.headers["cache-control"] == "no-cache"
    import re
    js = re.search(r'/static/app\.js\?v=([^"]+)"', r.text).group(1)
    assert js.startswith(f"{__version__}-") and f'/static/app.css?v={__version__}-' in r.text
    # Tagged by content too: a change to app.js between releases gets a new tag, so it is never a stale copy.
    from app import main
    main._tags["app.js"] = (("app.js", 0, 0), "old")           # as if the file had been different before
    assert re.search(r'/static/app\.js\?v=([^"]+)"', client.get("/").text).group(1) == js


def test_masters_menu_lists(db, books, admin):
    from app.models import StockGroup, StockItem, Unit
    g = StockGroup(company_id=books, name="OIL COOLER-ACE")
    db.add_all([g, Unit(company_id=books, symbol="Nos", formal_name="Numbers", decimals=0)])
    db.flush()
    db.add_all([StockItem(company_id=books, name="AH 1012", unit="Nos", group_id=g.id, category="FINISH GOODS"),
                StockItem(company_id=books, name="Loose part", unit="Nos")])
    db.commit()
    base = f"/api/v1/companies/{books}/masters"
    get = lambda p: client.get(f"{base}/{p}", headers=admin).json()
    assert [(x["name"], x["items"]) for x in get("stock-groups")] == [("OIL COOLER-ACE", 1)]
    assert get("stock-categories") == [{"name": "FINISH GOODS", "items": 1}]
    assert [(u["symbol"], u["items"]) for u in get("units")] == [("Nos", 2)]
    debtors = next(x for x in get("groups") if x["name"] == "Sundry Debtors")
    assert debtors["ledgers"] >= 1 and debtors["nature"] == "asset"
    cats = {c["key"]: c for c in get("ledger-categories")}
    assert set(cats) == {"asset", "liability", "income", "expense"} and "Current Assets" in cats["asset"]["primary_groups"]
    assert sum(c["ledgers"] for c in cats.values()) == len(client.get(f"{base}/ledgers", headers=admin).json())


def test_a_public_tally_address_is_refused_with_a_message_not_a_server_error(admin):
    from fastapi.testclient import TestClient
    from app.main import app
    api = TestClient(app, raise_server_exceptions=False)
    for path, body in (("/api/v1/import/tally/discover", {"host": "1.1.1.1", "port": 9898}),
                       ("/api/v1/import/tally/link", {"host": "1.1.1.1", "port": 9898, "tally_company_name": "X"})):
        r = api.post(path, headers=admin, json=body)
        assert r.status_code == 422, r.text
        assert "public internet address" in r.json()["detail"] and "9898" in r.json()["detail"]


def test_system_admin_can_allow_a_public_tally_address_after_confirming(db, admin):
    from fastapi.testclient import TestClient
    from app.api.sync import _check_host
    from app.main import app
    api = TestClient(app)
    s = api.get("/api/v1/admin/security", headers=admin).json()
    assert s["allow_public_tally"] is False
    r = api.put("/api/v1/admin/security", headers=admin, json={"allow_public_tally": True})
    assert r.status_code == 422 and "ALLOW" in r.json()["detail"]          # must be confirmed
    r = api.put("/api/v1/admin/security", headers=admin, json={"allow_public_tally": True, "confirm": "allow"})
    assert r.status_code == 200 and r.json()["allow_public_tally"] is True
    db.expire_all()
    assert "public internet" in _check_host(db, "1.1.1.1", 9898)          # allowed, with a warning
    assert _check_host(db, "192.168.1.20", 9000) is None                    # office network: no warning
    api.put("/api/v1/admin/security", headers=admin, json={"allow_public_tally": False})
    db.expire_all()
    import pytest
    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        _check_host(db, "1.1.1.1", 9898)


def test_only_the_system_admin_changes_security(db):
    from fastapi.testclient import TestClient
    from app.main import app
    headers = make_user(db, "sec-clerk")
    assert TestClient(app).put("/api/v1/admin/security", headers=headers,
                               json={"allow_public_tally": True, "confirm": "ALLOW"}).status_code == 403


def test_outstanding_fifo_sets_off_on_account(books, admin):
    """Receipts / journals not adjusted against a bill reduce the party's oldest bills first (FIFO)."""
    voucher(books, admin)                                                              # INV-001 11,800 on 20 Apr
    two = voucher(books, admin, date="2026-05-10", entries=[
        {"ledger": "Acme Traders", "debit": "5900", "bills": [{"type": "New Ref", "name": "INV-002", "amount": "5900"}]},
        {"ledger": "Sales", "credit": "5000"}, {"ledger": "Output IGST", "credit": "900"}])
    assert two.status_code == 201, two.text
    for d, amt, bills in (("2026-05-20", "12000", [{"type": "On Account", "name": "", "amount": "-12000"}]),
                          ("2026-05-25", "1000", [])):                                 # On Account / no bill details
        r = client.post(f"/api/v1/companies/{books}/vouchers", headers=admin, json={
            "voucher_type": "Receipt", "date": d, "action": "post",
            "entries": [{"ledger": "HDFC Bank", "debit": amt}, {"ledger": "Acme Traders", "credit": amt, "bills": bills}]})
        assert r.status_code == 201, r.text
    q = f"/api/v1/reports/outstanding?company_id={books}&as_of=2026-06-30"
    r = client.get(q, headers=admin).json()
    assert r["fifo"] is True and r["total"] == "4700.00"                              # 17,700 - 13,000
    assert [(b["bill"], b["pending"], b["fifo_adjusted"]) for b in r["bills"]] == [("INV-002", "4700.00", "1200.00")]
    off = client.get(q + "&fifo=false", headers=admin).json()                          # as booked, On Account apart
    assert off["total"] == "4700.00"
    assert sorted((b["bill"], b["dr"], b["cr"]) for b in off["bills"]) == [
        ("INV-001", "11800.00", "0.00"), ("INV-002", "5900.00", "0.00"),
        ("On Account", "0.00", "1000.00"), ("On Account", "0.00", "12000.00")]


def test_cash_flow_and_funds_flow(books, admin):
    voucher(books, admin)                                                   # sale 11,800 to Acme (on credit)
    client.post(f"/api/v1/companies/{books}/vouchers", headers=admin, json={
        "voucher_type": "Receipt", "date": "2026-05-05", "action": "post",
        "entries": [{"ledger": "HDFC Bank", "debit": "5000"}, {"ledger": "Acme Traders", "credit": "5000"}]})
    client.post(f"/api/v1/companies/{books}/vouchers", headers=admin, json={
        "voucher_type": "Payment", "date": "2026-05-06", "action": "post",
        "entries": [{"ledger": "Rent", "debit": "2500"}, {"ledger": "HDFC Bank", "credit": "2500"}]})
    q = f"company_id={books}&from_date=2026-04-01&to_date=2027-03-31"
    cf = client.get(f"/api/v1/reports/cash-flow?{q}", headers=admin).json()
    assert (cf["opening"], cf["total_inflow"], cf["total_outflow"], cf["closing"]) == ("100000.00", "5000.00", "2500.00", "102500.00")
    assert cf["difference"] == "0.00" and cf["inflow"][0]["group"] == "Sundry Debtors"
    assert cf["outflow"][0]["ledgers"] == [{"ledger": "Rent", "amount": "2500.00"}]
    assert [(x["month"], x["net"]) for x in cf["months"]] == [("2026-05", "2500.00")]
    ff = client.get(f"/api/v1/reports/funds-flow?{q}", headers=admin).json()
    assert ff["net_profit"] == "7500.00" and ff["sources"][0] == {"particulars": "Net profit", "amount": "7500.00"}
    assert ff["difference"] == "0.00" and ff["working_capital_change"] == "7500.00"
    assert client.get(f"/api/v1/reports/cash-flow?{q}&format=xlsx", headers=admin).status_code == 200


def test_receivables_ageing_from_the_eway_bill_date(db, books, admin):
    import uuid as _uuid
    from app.models import Voucher
    v = voucher(books, admin).json()                                        # INV-001 dated 20 Apr
    row = db.get(Voucher, _uuid.UUID(v["id"]))
    row.statutory = {"eway_bill_no": "391000000001", "eway_bill_date": "2026-05-25"}
    db.commit()
    q = f"/api/v1/reports/outstanding?company_id={books}&as_of=2026-06-30&ageing=30,60"
    by_voucher = client.get(q, headers=admin).json()["bills"][0]
    by_eway = client.get(q + "&basis=eway", headers=admin).json()
    bill = by_eway["bills"][0]
    assert by_eway["basis"] == "eway" and (bill["eway_bill_no"], bill["eway_bill_date"]) == ("391000000001", "2026-05-25")
    assert (by_voucher["age_days"], bill["age_days"]) == (71, 36)            # 20 Apr vs 25 May to 30 Jun
    assert (by_voucher["bucket"], bill["bucket"]) == ("Above 60", "31-60") and bill["aged_from"] == "E-way bill"
    row.statutory = {}
    db.commit()
    assert client.get(q + "&basis=eway", headers=admin).json()["bills"][0]["aged_from"] == "Voucher date"


def test_ageing_includes_opening_bills_and_opening_on_account(db, books, admin):
    """Opening bills from Tally are bills; the rest of the opening balance is on account (set off by FIFO)."""
    import uuid as _uuid
    from decimal import Decimal as D
    from sqlalchemy import select
    from app.models import Ledger
    acme = db.scalar(select(Ledger).where(Ledger.company_id == _uuid.UUID(books), Ledger.name == "Acme Traders"))
    acme.opening_balance = D("5000")
    acme.opening_bills = [{"name": "OB-1", "date": "2026-02-10", "amount": "3000.00", "due_date": None},
                          {"name": "ADVANCE", "date": "2026-03-31", "amount": "-500.00", "due_date": None}]
    db.commit()
    client.post(f"/api/v1/companies/{books}/vouchers", headers=admin, json={
        "voucher_type": "Receipt", "date": "2026-05-05", "action": "post",
        "entries": [{"ledger": "HDFC Bank", "debit": "1000"},
                    {"ledger": "Acme Traders", "credit": "1000", "bills": [{"type": "Agst Ref", "name": "OB-1", "amount": "-1000"}]}]})
    r = client.get(f"/api/v1/reports/outstanding?company_id={books}&as_of=2026-06-30", headers=admin).json()
    got = {b["bill"]: (b["pending"], b["date"]) for b in r["bills"]}
    # 5,000 opening = OB-1 3,000 + advance -500 + 2,500 on account; 1,000 received against OB-1.
    # FIFO sets the on-account 2,500 off against the 500 advance.
    assert got == {"OB-1": ("2000.00", "2026-02-10"), "Opening balance": ("2000.00", "2026-03-31")}
    assert r["total"] == "4000.00"
    off = client.get(f"/api/v1/reports/outstanding?company_id={books}&as_of=2026-06-30&fifo=false", headers=admin).json()
    assert {b["bill"]: b["pending"] for b in off["bills"]} == {"OB-1": "2000.00", "ADVANCE": "-500.00",
                                                               "Opening balance": "2500.00"}


def test_fifo_sets_dr_and_cr_off_for_each_party(books, admin):
    """A credit against a reference that is not open (or an advance) clears the oldest debit bills first."""
    voucher(books, admin)                                                    # INV-001 11,800 on 20 Apr
    voucher(books, admin, date="2026-05-10", entries=[
        {"ledger": "Acme Traders", "debit": "5900", "bills": [{"type": "New Ref", "name": "INV-002", "amount": "5900"}]},
        {"ledger": "Sales", "credit": "5000"}, {"ledger": "Output IGST", "credit": "900"}])
    r = client.post(f"/api/v1/companies/{books}/vouchers", headers=admin, json={
        "voucher_type": "Receipt", "date": "2026-05-20", "action": "post",
        "entries": [{"ledger": "HDFC Bank", "debit": "13000"},
                    {"ledger": "Acme Traders", "credit": "13000", "bills": [{"type": "Advance", "name": "ADV-9", "amount": "-13000"}]}]})
    assert r.status_code == 201, r.text
    q = f"/api/v1/reports/outstanding?company_id={books}&as_of=2026-06-30"
    fifo = client.get(q, headers=admin).json()
    assert [(b["bill"], b["dr"], b["cr"], b["pending"]) for b in fifo["bills"]] == [("INV-002", "4700.00", "0.00", "4700.00")]
    assert fifo["total"] == "4700.00"
    booked = client.get(q + "&fifo=false", headers=admin).json()             # as booked: both sides shown
    assert sorted(b["bill"] for b in booked["bills"]) == ["ADV-9", "INV-001", "INV-002"] and booked["total"] == "4700.00"


def test_ageing_shows_each_bills_opening_amount(books, admin):
    voucher(books, admin)                                                    # INV-001 11,800
    client.post(f"/api/v1/companies/{books}/vouchers", headers=admin, json={
        "voucher_type": "Receipt", "date": "2026-05-05", "action": "post",
        "entries": [{"ledger": "HDFC Bank", "debit": "5000"},
                    {"ledger": "Acme Traders", "credit": "5000", "bills": [{"type": "Agst Ref", "name": "INV-001", "amount": "-5000"}]}]})
    bill = client.get(f"/api/v1/reports/outstanding?company_id={books}&as_of=2026-06-30", headers=admin).json()["bills"][0]
    assert (bill["bill"], bill["opening_amount"], bill["pending"]) == ("INV-001", "11800.00", "6800.00")
    assert "state" in bill and "address" in bill                             # shown after the party name


def test_receivables_monthly_by_eway_bill_date(db, books, admin):
    """A bill of 20 Apr whose e-way bill is of 25 May is in May; Opening is what started before the period."""
    import uuid as _uuid
    from app.models import Voucher
    v = voucher(books, admin).json()                                        # INV-001 dated 20 Apr
    row = db.get(Voucher, _uuid.UUID(v["id"]))
    row.statutory = {"eway_bill_no": "391000000001", "eway_bill_date": "2026-05-25"}
    db.commit()
    q = f"/api/v1/reports/outstanding-monthly?company_id={books}&from_date=2026-04-01&to_date=2026-06-30"
    r = client.get(q, headers=admin).json()
    assert [c["label"] for c in r["columns"]] == ["Opening", "Apr 2026", "May 2026", "Jun 2026"]
    bill = r["bills"][0]
    assert (bill["bill_date"], bill["due_from"], bill["column"]) == ("2026-04-20", "2026-05-25", "2026-05")
    party = r["parties"][0]
    assert party["by"]["2026-05"] == party["closing"] == r["closing"] and party["by"]["2026-04"] == "0.00"
    # a period starting after the e-way bill: the bill is in Opening
    later = client.get(q.replace("from_date=2026-04-01", "from_date=2026-06-01"), headers=admin).json()
    assert [c["label"] for c in later["columns"]] == ["Opening", "Jun 2026"] and later["totals"]["opening"] == r["closing"]
    # a period ending before the e-way bill: billed in it, e-way bill made after it
    early = client.get(q.replace("to_date=2026-06-30", "to_date=2026-04-30"), headers=admin).json()
    assert early["columns"][-1] == {"key": "later", "label": "E-way bill after period"}
    # no e-way bill: from the bill date; and Excel downloads
    row.statutory = {}
    db.commit()
    assert client.get(q, headers=admin).json()["bills"][0]["column"] == "2026-04"
    x = client.get(q + "&format=xlsx", headers=admin)
    assert x.status_code == 200 and x.content[:2] == b"PK"


def test_voucher_view_create_alter_delete_are_separate_ticks(db, books, admin):
    def user(name, perms):
        h = make_user(db, name)
        uid = db.query(User).filter_by(username=name).one().id
        db.add(UserCompanyAccess(user_id=uid, company_id=books, role="custom", permissions=perms))
        db.commit()
        return h
    viewer = user("v-view", ["voucher.read"])
    maker = user("v-make", ["voucher.read", "voucher.create"])
    editor = user("v-edit", ["voucher.read", "voucher.alter"])
    remover = user("v-del", ["voucher.read", "voucher.delete"])
    old = user("v-old", ["voucher.read", "voucher.write"])      # saved before the split: create and alter
    assert voucher(books, viewer, action="draft").status_code == 403
    assert voucher(books, editor, action="draft").status_code == 403
    v = voucher(books, maker, action="draft").json()
    assert client.get(f"/api/v1/vouchers/{v['id']}", headers=viewer).status_code == 200
    body = {**v["doc"], "narration": "changed", "expected_version": v["version"]}
    assert client.patch(f"/api/v1/vouchers/{v['id']}", json=body, headers=maker).status_code == 403
    assert client.patch(f"/api/v1/vouchers/{v['id']}", json=body, headers=viewer).status_code == 403
    r = client.patch(f"/api/v1/vouchers/{v['id']}", json=body, headers=editor)
    assert r.status_code == 200 and r.json()["doc"]["narration"] == "changed"
    assert client.post(f"/api/v1/vouchers/{v['id']}/duplicate", headers=editor).status_code == 403
    assert client.post(f"/api/v1/vouchers/{v['id']}/duplicate", headers=maker).status_code == 201
    assert client.post(f"/api/v1/vouchers/{v['id']}/submit", headers=viewer).status_code == 403
    assert client.delete(f"/api/v1/vouchers/{v['id']}?reason=entered%20twice", headers=maker).status_code == 403
    assert client.delete(f"/api/v1/vouchers/{v['id']}", headers=remover).status_code == 422      # remarks needed
    r = client.delete(f"/api/v1/vouchers/{v['id']}?reason=entered%20twice", headers=remover)
    assert r.status_code == 200 and r.json()["status"] == "deleted"
    assert voucher(books, old, action="draft").status_code == 201
    me = client.get("/api/v1/me", headers=old).json()
    assert {"voucher.create", "voucher.alter"} <= set(me["companies"][0]["permissions"])
    labels = {p["key"]: p["label"] for g in client.get("/api/v1/permissions", headers=admin).json()["groups"]
              for p in g["permissions"]}
    assert labels["voucher.create"] == "Create vouchers" and labels["voucher.alter"] == "Alter vouchers"
    assert "voucher.write" not in labels and labels["voucher.delete"].startswith("Delete vouchers")


def test_voucher_type_name_wise_rights(db, books, admin):
    clerk = make_user(db, "vt-clerk", company=books, role="accountant")
    uid = db.query(User).filter_by(username="vt-clerk").one().id
    url = f"/api/v1/companies/{books}/users/{uid}"
    assert client.patch(url, json={"voucher_rights": {"No Such Type": ["read"]}}, headers=admin).status_code == 422
    assert client.patch(url, json={"voucher_rights": {"Sales": ["fly"]}}, headers=admin).status_code == 422
    sale = voucher(books, admin).json()
    pay = client.post(f"/api/v1/companies/{books}/vouchers", headers=admin, json={
        "voucher_type": "Payment", "date": "2026-04-21", "action": "post",
        "entries": [{"ledger": "Rent", "debit": "100"}, {"ledger": "HDFC Bank", "credit": "100"}]}).json()
    r = client.patch(url, json={"voucher_rights": {"Sales": ["create", "read"], "Payment": ["read"]}}, headers=admin)
    assert r.status_code == 200 and r.json()["voucher_rights"] == {"Payment": ["read"], "Sales": ["read", "create"]}
    me = client.get("/api/v1/me", headers=clerk).json()
    assert me["companies"][0]["voucher_rights"]["Sales"] == ["read", "create"]
    # Sales: view and create, not alter; Payment: view only; Receipt and the rest: nothing
    assert voucher(books, clerk, number=None).status_code == 201
    r = client.patch(f"/api/v1/vouchers/{sale['id']}", headers=clerk,
                     json={**sale["doc"], "narration": "x", "expected_version": sale["version"]})
    assert r.status_code == 403 and "alter Sales" in r.json()["detail"]
    assert client.get(f"/api/v1/vouchers/{pay['id']}", headers=clerk).status_code == 200
    assert client.post(f"/api/v1/vouchers/{pay['id']}/duplicate", headers=clerk).status_code == 403
    assert client.post(f"/api/v1/vouchers/{sale['id']}/duplicate", headers=clerk).status_code == 201
    client.patch(url, json={"voucher_rights": {"Sales": ["read"]}}, headers=admin)
    assert client.get(f"/api/v1/vouchers/{pay['id']}", headers=clerk).status_code == 403
    listed = {v["voucher_type"] for v in client.get(f"/api/v1/companies/{books}/vouchers", headers=clerk).json()}
    assert listed == {"Sales"}
    assert sum(r["count"] for r in client.get(f"/api/v1/companies/{books}/vouchers/count", headers=clerk).json()) == 3
    r = client.patch(url, json={"voucher_rights": None}, headers=admin)      # back to every voucher type
    assert r.json()["voucher_rights"] is None
    assert client.get(f"/api/v1/vouchers/{pay['id']}", headers=clerk).status_code == 200


def test_receipt_analysis_pays_the_oldest_bills_first(books, admin):
    """Each receipt is set off against the oldest open bills, whatever bill reference it was given."""
    voucher(books, admin)                                                              # INV-001 11,800 on 20 Apr
    sale = lambda d, no, amt: voucher(books, admin, date=d, entries=[                 # noqa: E731
        {"ledger": "Acme Traders", "debit": amt, "bills": [{"type": "New Ref", "name": no, "amount": amt}]},
        {"ledger": "Sales", "credit": amt}])
    assert sale("2026-05-10", "INV-002", "5900").status_code == 201

    def receipt(d, amt, bills=()):
        r = client.post(f"/api/v1/companies/{books}/vouchers", headers=admin, json={
            "voucher_type": "Receipt", "date": d, "action": "post",
            "entries": [{"ledger": "HDFC Bank", "debit": amt}, {"ledger": "Acme Traders", "credit": amt, "bills": list(bills)}]})
        assert r.status_code == 201, r.text
    receipt("2026-05-20", "12000", [{"type": "Agst Ref", "name": "INV-002", "amount": "-12000"}])   # booked against the newer bill
    receipt("2026-05-25", "1000")
    receipt("2026-06-05", "6000")                       # pays the rest of INV-002; 1,300 left as an advance
    assert sale("2026-06-10", "INV-003", "2000").status_code == 201                  # takes the advance

    q = f"/api/v1/reports/receipt-fifo?company_id={books}&from_date=2026-04-01&to_date=2026-06-30"
    r = client.get(q, headers=admin).json()
    got = [(x["receipt_date"], x["bill"], x["adjusted"], x["days"]) for x in r["rows"]]
    assert got == [("2026-05-20", "INV-001", "11800.00", 30), ("2026-05-20", "INV-002", "200.00", 10),
                   ("2026-05-25", "INV-002", "1000.00", 15), ("2026-06-05", "INV-002", "4700.00", 26),
                   ("2026-06-05", "INV-003", "1300.00", -5)]
    assert r["total"]["received"] == "19000.00" and r["total"]["adjusted"] == "19000.00" and r["total"]["advance"] == "0.00"
    p = r["parties"][0]
    assert (p["party"], p["receipts"], p["received"]) == ("Acme Traders", 3, "19000.00")
    # up to 5 Jun the 1,300 is still an advance
    early = client.get(q.replace("2026-06-30", "2026-06-07"), headers=admin).json()
    assert early["rows"][-1]["bill"] == "Advance / on account" and early["rows"][-1]["adjusted"] == "1300.00"
    assert early["total"]["advance"] == "1300.00"
    one = client.get(q + "&party=Acme%20Traders", headers=admin).json()
    assert len(one["rows"]) == 5
    assert client.get(q + "&party=Nobody", headers=admin).status_code == 404
    x = client.get(q + "&format=xlsx", headers=admin)
    assert x.status_code == 200 and x.content[:2] == b"PK"


def test_bill_wise_received_analysis(db, books, admin):
    """The same FIFO set-off bill by bill: each bill with the receipts that paid it, and what is pending.
    A proforma invoice is a memo, not a bill."""
    import uuid as _uuid
    from app.models import VoucherType
    db.add(VoucherType(company_id=_uuid.UUID(books), name="Performa Invoice", base_type="Sales"))
    db.commit()
    assert voucher(books, admin, voucher_type="Performa Invoice", date="2026-04-05", entries=[
        {"ledger": "Acme Traders", "debit": "50000"}, {"ledger": "Sales", "credit": "50000"}]).status_code == 201
    voucher(books, admin)                                                              # INV-001 11,800 on 20 Apr
    assert voucher(books, admin, date="2026-05-10", entries=[
        {"ledger": "Acme Traders", "debit": "5900", "bills": [{"type": "New Ref", "name": "INV-002", "amount": "5900"}]},
        {"ledger": "Sales", "credit": "5900"}]).status_code == 201
    for d, amt in (("2026-05-20", "12000"), ("2026-06-05", "3000")):
        assert client.post(f"/api/v1/companies/{books}/vouchers", headers=admin, json={
            "voucher_type": "Receipt", "date": d, "action": "post",
            "entries": [{"ledger": "HDFC Bank", "debit": amt}, {"ledger": "Acme Traders", "credit": amt}]}).status_code == 201
    q = f"/api/v1/reports/receipt-fifo?company_id={books}&from_date=2026-04-01&to_date=2026-06-30&view=bill"
    r = client.get(q, headers=admin).json()
    one, two = r["bills"]
    assert (one["bill"], one["status"], one["paid_on"], one["days_to_pay"], one["pending"]) == ("INV-001", "Paid", "2026-05-20", 30, "0.00")
    assert [(s["date"], s["amount"]) for s in one["settlements"]] == [("2026-05-20", "11800.00")]
    assert (two["bill"], two["status"], two["received_in_period"], two["pending"]) == ("INV-002", "Part paid", "3200.00", "2700.00")
    assert (one["times_received"], two["times_received"], two["received"]) == (1, 2, "3200.00")
    assert [(s["date"], s["amount"], s["days"]) for s in two["settlements"]] == [("2026-05-20", "200.00", 10), ("2026-06-05", "3000.00", 26)]
    assert two["overdue_days"] == 51
    assert r["bill_total"] == {"bills": 2, "times_received": 3, "bill_amount": "17700.00", "received": "15000.00",
                               "received_before": "0.00",
                               "received_in_period": "15000.00", "pending": "2700.00", "avg_days": 28.9}
    # a later period: INV-001 (paid before it) is left out; INV-002 shows what it received before
    later = client.get(q.replace("2026-04-01", "2026-06-01"), headers=admin).json()
    assert [(b["bill"], b["received_before"], b["received_in_period"]) for b in later["bills"]] == [("INV-002", "200.00", "3000.00")]
    x = client.get(q + "&format=csv", headers=admin)
    assert x.status_code == 200 and x.text.count("INV-002") == 2                     # a line per receipt


def test_party_wise_outstanding_by_reference_else_fifo(db, books, admin):
    """A receipt against a bill's reference pays that bill; without a reference, the oldest open bill first."""
    import uuid as _uuid
    from app.models import VoucherType
    db.add(VoucherType(company_id=_uuid.UUID(books), name="Proforma Invoice", base_type="Sales"))
    db.commit()
    assert voucher(books, admin, voucher_type="Proforma Invoice", date="2026-04-05", entries=[
        {"ledger": "Acme Traders", "debit": "50000"}, {"ledger": "Sales", "credit": "50000"}]).status_code == 201
    voucher(books, admin)                                                              # INV-001 11,800 on 20 Apr
    assert voucher(books, admin, date="2026-05-10", entries=[
        {"ledger": "Acme Traders", "debit": "5900", "bills": [{"type": "New Ref", "name": "INV-002", "amount": "5900"}]},
        {"ledger": "Sales", "credit": "5900"}]).status_code == 201

    def receipt(d, amt, bills=()):
        r = client.post(f"/api/v1/companies/{books}/vouchers", headers=admin, json={
            "voucher_type": "Receipt", "date": d, "action": "post",
            "entries": [{"ledger": "HDFC Bank", "debit": amt}, {"ledger": "Acme Traders", "credit": amt, "bills": list(bills)}]})
        assert r.status_code == 201, r.text
    receipt("2026-05-20", "5000", [{"type": "Agst Ref", "name": "INV-002", "amount": "-5000"}])   # against its reference
    receipt("2026-05-25", "4000")                                                                   # no bill details
    receipt("2026-06-01", "7800", [{"type": "On Account", "name": "", "amount": "-7800"}])
    receipt("2026-06-02", "300", [{"type": "Agst Ref", "name": "INV-999", "amount": "-300"}])      # no such bill

    q = f"/api/v1/reports/party-bills?company_id={books}&from_date=2026-04-01&to_date=2026-06-30"
    r = client.get(q, headers=admin).json()
    assert [b["bill"] for b in r["bills"]] == ["INV-002"]                              # only what is open
    b = r["bills"][0]
    assert (b["bill_amount"], b["against_ref"], b["fifo"], b["received"], b["balance"], b["status"]) == \
        ("5900.00", "5000.00", "300.00", "5300.00", "600.00", "Part received")
    assert [(s["date"], s["how"], s["amount"]) for s in b["settlements"]] == [
        ("2026-05-20", "Against reference", "5000.00"), ("2026-06-02", "FIFO (no reference)", "300.00")]
    assert r["total"]["net_balance"] == "600.00" and r["advances"] == []
    assert b["credit_days"] == 0 and r["parties"][0]["credit_days"] is None              # none set for Acme

    a = client.get(q + "&mode=all", headers=admin).json()
    one = a["bills"][0]
    assert (one["bill"], one["status"], one["fifo"], one["times_received"]) == ("INV-001", "Received", "11800.00", 2)
    assert [(s["date"], s["amount"]) for s in one["settlements"]] == [("2026-05-25", "4000.00"), ("2026-06-01", "7800.00")]
    assert a["total"]["bill_amount"] == "17700.00" and a["total"]["received"] == "17100.00"
    assert a["total"]["receipt"] == "17100.00" and a["total"]["against_ref"] == "5000.00"
    x = client.get(q + "&mode=all&format=csv", headers=admin)
    assert x.status_code == 200 and x.text.count("INV-001") == 2 and x.text.count("INV-002") == 2

    # A month: the opening outstanding (on 31 May) and what was received in June
    june = client.get(q.replace("2026-04-01", "2026-06-01") + "&mode=all", headers=admin).json()
    one, two = june["bills"]
    assert (one["bill"], one["previous"], one["received_before"], one["opening"], one["received"], one["balance"]) ==         ("INV-001", True, "4000.00", "7800.00", "7800.00", "0.00")
    assert (two["bill"], two["opening"], two["received"], two["balance"]) == ("INV-002", "900.00", "300.00", "600.00")
    assert [s_["before_period"] for s_ in two["settlements"]] == [True, False]
    t = june["total"]
    assert (t["opening_outstanding"], t["billed_in_period"], t["received_in_period"], t["closing_outstanding"]) ==         ("8700.00", "0.00", "8100.00", "600.00")
    assert t["closing_outstanding"] == t["net_balance"]
    out = client.get(q.replace("2026-04-01", "2026-06-01"), headers=admin).json()      # outstanding details: same totals
    assert [b["bill"] for b in out["bills"]] == ["INV-002"] and out["total"]["opening_outstanding"] == "8700.00"


def test_party_wise_outstanding_bill_adjusted_against_an_advance(books, admin):
    """Advance received under its own reference, the invoice adjusted against it later: the invoice shows
    the advance as received against it, nothing outstanding; before the invoice, it is an advance."""
    r = client.post(f"/api/v1/companies/{books}/vouchers", headers=admin, json={
        "voucher_type": "Receipt", "date": "2026-10-23", "action": "post",
        "entries": [{"ledger": "HDFC Bank", "debit": "55371"},
                    {"ledger": "Acme Traders", "credit": "55371", "bills": [{"type": "Advance", "name": "936", "amount": "-55371"}]}]})
    assert r.status_code == 201, r.text
    assert voucher(books, admin, date="2026-10-27", entries=[
        {"ledger": "Acme Traders", "debit": "55371", "bills": [{"type": "Agst Ref", "name": "936", "amount": "55371"}]},
        {"ledger": "Sales", "credit": "55371"}]).status_code == 201
    q = f"/api/v1/reports/party-bills?company_id={books}&from_date=2026-10-01&mode=all"
    r = client.get(q + "&to_date=2026-10-31", headers=admin).json()
    b, = r["bills"]
    assert (b["no_reference"], b["bill_amount"], b["against_ref"], b["fifo"], b["balance"], b["status"]) == \
        (False, "55371.00", "55371.00", "0.00", "0.00", "Received")
    assert [(s["date"], s["type"], s["how"]) for s in b["settlements"]] == [("2026-10-23", "Receipt", "Advance against reference 936")]
    assert r["advances"] == [] and r["total"]["closing_outstanding"] == "0.00"
    early = client.get(q + "&to_date=2026-10-25", headers=admin).json()               # before the invoice
    assert early["bills"] == [] and [a["amount"] for a in early["advances"]] == ["55371.00"]
    assert early["total"]["closing_outstanding"] == "-55371.00"
