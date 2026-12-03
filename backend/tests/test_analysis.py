"""Sales and purchase analysis, FIFO costing, and raw-material cost from production vouchers."""
import uuid
from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models import StockItem, User
from app.reports import analysis
from app.services.accounting import vouchers as engine
from app.services.sync.initial_import import import_masters
from app.services.sync import common
from tests.conftest import USER

D = Decimal
SPAN = (date(2026, 4, 1), date(2027, 3, 31))


@pytest.fixture()
def books(db, company, tc):
    """Buy a component at 100 then 120, make 2 finished coolers from 4 components, sell one at 500."""
    for name in ("Component A", "Finished Cooler"):
        tc.add_item(name)
    from app.models import TallyConnector
    conn = db.get(TallyConnector, company.id)
    client = common.client_for(conn)
    import_masters(db, company, conn, client, USER)
    client.close()
    db.query(StockItem).filter_by(company_id=company.id, name="Finished Cooler").one().category = "FINISH GOODS"
    db.commit()

    def purchase(no, d, qty, rate):
        amt = str(qty * rate)
        engine.create_voucher(db, company, {
            "voucher_type": "Purchase", "voucher_number": no, "date": d, "party_ledger": "Bharat Supplies",
            "entries": [{"ledger": "Bharat Supplies", "amount": amt}, {"ledger": "Purchases", "amount": f"-{amt}"}],
            "inventory": [{"item": "Component A", "quantity": str(qty), "rate": str(rate), "unit": "Nos",
                           "ledger": "Purchases"}]}, USER, action="post", source="tally")

    purchase("P-1", "2026-04-05", 10, 100)
    purchase("P-2", "2026-05-05", 10, 120)
    engine.create_voucher(db, company, {                     # production: 4 components (FIFO 100 each) -> 2 coolers
        "voucher_type": "Stock Journal", "voucher_number": "MJ-1", "date": "2026-06-01", "entries": [],
        "inventory": [{"item": "Component A", "quantity": "-4", "rate": "100", "amount": "400", "unit": "Nos"},
                      {"item": "Finished Cooler", "quantity": "2", "rate": "200", "amount": "400", "unit": "Nos"}]},
        USER, action="post", source="tally")
    engine.create_voucher(db, company, {
        "voucher_type": "Sales", "voucher_number": "S-1", "date": "2026-06-10", "party_ledger": "Acme Traders",
        "entries": [{"ledger": "Acme Traders", "amount": "500"}, {"ledger": "Sales", "amount": "-500"}],
        "inventory": [{"item": "Finished Cooler", "quantity": "-1", "rate": "500", "unit": "Nos", "ledger": "Sales"}]},
        USER, action="post", source="tally")
    return company


def test_sales_and_purchase_analysis_by_party_month_item_and_category(db, books):
    s = analysis.trade_analysis(db, books.id, "sales", *SPAN, by="party")
    assert [(r["name"], r["value"]) for r in s["rows"]] == [("Acme Traders", "500.00")]
    assert analysis.trade_analysis(db, books.id, "sales", *SPAN, by="month")["rows"][0]["name"] == "Jun 2026"
    cat = analysis.trade_analysis(db, books.id, "sales", *SPAN, by="category")["rows"]
    assert [(r["name"], r["quantity"]) for r in cat] == [("FINISH GOODS", "1")]
    p = analysis.trade_analysis(db, books.id, "purchase", *SPAN, by="item")
    assert [(r["name"], r["quantity"], r["value"]) for r in p["rows"]] == [("Component A", "20", "2200.00")]
    detail = analysis.trade_analysis(db, books.id, "purchase", *SPAN, by="voucher")
    assert [line["voucher_number"] for line in detail["lines"]] == ["P-1", "P-2"]


def test_raw_material_cost_comes_from_the_production_voucher(db, books):
    r = analysis.trade_analysis(db, books.id, "sales", *SPAN, by="item", cost="rm")
    row = r["rows"][0]
    assert (row["name"], row["value"], row["cost"], row["margin"], row["margin_pct"]) == \
        ("Finished Cooler", "500.00", "200.00", "300.00", "60.00")      # 400 of components / 2 made = 200 each


def test_fifo_costs_issues_at_the_oldest_price(db, books):
    rows = {r["item"]: r for r in analysis.fifo_costing(db, books.id, *SPAN)["items"]}
    a = rows["Component A"]
    assert (a["in_qty"], a["in_value"], a["out_qty"], a["out_cost"]) == ("20", "2200.00", "4", "400.00")
    assert (a["closing_qty"], a["closing_value"]) == ("16", "1800.00")   # 6 left at 100 and 10 at 120
    f = rows["Finished Cooler"]
    assert (f["sold_value"], f["sold_cost"], f["gross_profit"], f["closing_value"]) == ("500.00", "200.00", "300.00", "200.00")


def test_report_permissions_and_api(db, books):
    from app.core.security import hash_key
    db.add(User(username="boss", api_key_hash=hash_key("k-boss"), is_superadmin=True))
    db.commit()
    api = TestClient(app)
    h = {"X-API-Key": "k-boss"}
    q = f"company_id={books.id}&from_date=2026-04-01&to_date=2027-03-31"
    assert api.get(f"/api/v1/reports/sales-analysis?{q}&by=month", headers=h).json()["total"]["value"] == "500.00"
    assert api.get(f"/api/v1/reports/sales-rm-cost?{q}", headers=h).json()["total"]["margin"] == "300.00"
    assert api.get(f"/api/v1/reports/fifo-costing?{q}", headers=h).status_code == 200
    csv = api.get(f"/api/v1/reports/purchase-analysis?{q}&by=voucher&format=csv", headers=h)
    assert csv.status_code == 200 and "P-2" in csv.text
    f = api.get(f"/api/v1/reports/filters?company_id={books.id}", headers=h).json()
    assert "FINISH GOODS" in f["categories"] and any(p["name"] == "Acme Traders" for p in f["parties"])


def test_sales_register_with_fifo_cost_and_a_return(db, books):
    r = analysis.trade_analysis(db, books.id, "sales", *SPAN, by="voucher", cost="fifo")
    line = r["lines"][0]
    assert (line["item"], line["value"], line["cost_per_unit"], line["cost"], line["margin"], line["margin_pct"]) == \
        ("Finished Cooler", "500.00", "200.00", "200.00", "300.00", "60.00")

    # The customer returns it: the sale and its cost both come back out, and stock returns at cost, not at 500.
    engine.create_voucher(db, books, {
        "voucher_type": "Credit Note", "voucher_number": "CN-1", "date": "2026-06-20", "party_ledger": "Acme Traders",
        "entries": [{"ledger": "Acme Traders", "amount": "-500"}, {"ledger": "Sales", "amount": "500"}],
        "inventory": [{"item": "Finished Cooler", "quantity": "1", "rate": "500", "unit": "Nos", "ledger": "Sales"}]},
        USER, action="post", source="tally")
    r = analysis.trade_analysis(db, books.id, "sales", *SPAN, by="item", cost="fifo")
    assert (r["total"]["value"], r["total"]["cost"], r["total"]["margin"]) == ("0.00", "0.00", "0.00")
    cooler = next(i for i in analysis.fifo_costing(db, books.id, *SPAN)["items"] if i["item"] == "Finished Cooler")
    assert (cooler["closing_qty"], cooler["closing_value"], cooler["gross_profit"]) == ("2", "400.00", "0.00")


def test_sales_fifo_cost_api(db, books):
    from app.core.security import hash_key
    db.add(User(username="boss2", api_key_hash=hash_key("k-boss2"), is_superadmin=True))
    db.commit()
    r = TestClient(app).get(f"/api/v1/reports/sales-fifo-cost?company_id={books.id}&from_date=2026-04-01&to_date=2027-03-31",
                            headers={"X-API-Key": "k-boss2"}).json()
    assert r["by"] == "voucher" and r["total"]["cost"] == "200.00" and r["total"]["margin"] == "300.00"
    line = r["lines"][0]
    assert list(line)[list(line).index("item") + 1] == "item_group"
    assert list(line)[list(line).index("value") + 1] == "tax" and "tax" in r["total"]


def test_sales_fifo_cost_excel_export(db, books):
    import io
    import zipfile
    from app.core.security import hash_key
    db.add(User(username="boss3", api_key_hash=hash_key("k-boss3"), is_superadmin=True))
    db.commit()
    r = TestClient(app).get(f"/api/v1/reports/sales-fifo-cost?company_id={books.id}&from_date=2026-04-01&to_date=2027-03-31"
                            "&format=xlsx", headers={"X-API-Key": "k-boss3"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/vnd.openxmlformats")
    sheet = zipfile.ZipFile(io.BytesIO(r.content)).read("xl/worksheets/sheet1.xml").decode()
    assert "Item group" in sheet and "FIFO cost" in sheet and "Gross profit" in sheet and ">Total<" in sheet and "voucher_id" not in sheet.lower()


def test_group_wise_sales_rolls_items_up_the_group_tree(db, books):
    from app.models import StockGroup
    top = StockGroup(company_id=books.id, name="FINISHED GOODS")
    db.add(top)
    db.flush()
    sub = StockGroup(company_id=books.id, name="OIL COOLER-ACE", parent_id=top.id)
    db.add(sub)
    db.flush()
    db.query(StockItem).filter_by(company_id=books.id, name="Finished Cooler").one().group_id = sub.id
    db.commit()
    r = analysis.group_wise(db, books.id, "sales", *SPAN)
    [root] = r["tree"]
    [child] = root["children"]
    [item] = child["children"]
    assert (root["name"], child["name"], item["name"]) == ("FINISHED GOODS", "OIL COOLER-ACE", "Finished Cooler")
    assert (root["value"], root["cost"], root["margin"], root["quantity"], root["unit"]) == ("500.00", "200.00", "300.00", "1", "Nos")
    assert r["total"]["value"] == "500.00" and [x["level"] for x in r["rows"]] == [1, 2, 3]
    assert analysis.group_wise(db, books.id, "sales", *SPAN, stock_group=sub.id)["total"]["value"] == "500.00"
    assert analysis.group_wise(db, books.id, "sales", *SPAN, stock_group=uuid.uuid4())["tree"] == []


def test_fifo_closing_rate_on_a_date_is_the_default_rate_of_a_stock_line(db, books):
    def rate(day, item="Component A", **kw):
        return analysis.fifo_rates(db, books.id, date.fromisoformat(day), [item], **kw)[item]
    assert rate("2026-04-01")["rate"] is None                       # nothing bought yet
    assert rate("2026-04-10")["rate"] == "100.00"                   # 10 @ 100
    assert rate("2026-05-10")["rate"] == "110.00"                   # 10 @ 100 + 10 @ 120
    r = rate("2026-06-05")                                          # 4 issued from the oldest lot: 6 @ 100 + 10 @ 120
    assert (r["rate"], r["qty"], r["basis"]) == ("112.50", "16", "FIFO closing")
    assert rate("2026-06-20", "Finished Cooler")["rate"] == "200.00"
    from sqlalchemy import select
    from app.models import Voucher
    mj = db.scalar(select(Voucher.id).where(Voucher.voucher_number == "MJ-1"))
    assert rate("2026-06-05", exclude_voucher=mj)["rate"] == "110.00"   # editing MJ-1: its own issue left out
    from fastapi.testclient import TestClient
    from app.core.security import hash_key
    from app.main import app
    from app.models import User
    db.add(User(username="fifo-boss", api_key_hash=hash_key("k-fifo"), is_superadmin=True))
    db.commit()
    r = TestClient(app).get(f"/api/v1/companies/{books.id}/masters/fifo-rates?as_of=2026-06-05&item=Component%20A&item=Finished%20Cooler",
                            headers={"X-API-Key": "k-fifo"}).json()
    assert r["Component A"]["rate"] == "112.50" and r["Finished Cooler"]["rate"] == "200.00"


def test_fifo_month_by_month(db, books):
    """Bought 10 at 100 in April and 10 at 120 in May; 4 issued in June take the April cost (100)."""
    r = analysis.fifo_monthly(db, books.id, date(2026, 4, 1), date(2026, 6, 30))
    assert [mo["label"] for mo in r["months"]] == ["Apr 2026", "May 2026", "Jun 2026"]
    a = next(x for x in r["items"] if x["item"] == "Component A")
    got = [(mo["opening_qty"], mo["opening_value"], mo["in_qty"], mo["in_value"], mo["out_qty"], mo["out_cost"],
            mo["closing_qty"], mo["closing_value"]) for mo in a["months"]]
    assert got == [("0", "0.00", "10", "1000.00", "0", "0.00", "10", "1000.00"),
                   ("10", "1000.00", "10", "1200.00", "0", "0.00", "20", "2200.00"),
                   ("20", "2200.00", "0", "0.00", "4", "400.00", "16", "1800.00")]
    assert "parent_group" in a
    rates = [(mo["opening_rate"], mo["in_rate"], mo["out_rate"], mo["closing_rate"]) for mo in a["months"]]
    assert rates == [(None, "100.00", None, "100.00"), ("100.00", "120.00", None, "110.00"),
                     ("110.00", None, "100.00", "112.50")]          # June: 4 out at April's 100; 16 left worth 1,800
    # the period figures are those of the FIFO costing report, and each month's closing is the next opening
    whole = next(x for x in analysis.fifo_costing(db, books.id, date(2026, 4, 1), date(2026, 6, 30))["items"]
                 if x["item"] == "Component A")
    assert (a["opening_value"], a["in_value"], a["out_cost"], a["closing_value"]) == \
        (whole["opening_value"], whole["in_value"], whole["out_cost"], whole["closing_value"])
    for item in r["items"]:
        for prev, nxt in zip(item["months"], item["months"][1:]):
            assert (prev["closing_qty"], prev["closing_value"]) == (nxt["opening_qty"], nxt["opening_value"])
    june = r["month_totals"][2]
    assert june["label"] == "Jun 2026" and june["closing_value"] == r["total"]["closing_value"]
    # a period starting in June: its opening is May's closing
    j = next(x for x in analysis.fifo_monthly(db, books.id, date(2026, 6, 1), date(2026, 6, 30))["items"]
             if x["item"] == "Component A")
    assert (j["opening_qty"], j["opening_value"]) == ("20", "2200.00") and len(j["months"]) == 1


def test_fifo_month_by_month_api_and_excel(db, books):
    import io
    import zipfile
    from app.core.security import hash_key
    db.add(User(username="fm-boss", api_key_hash=hash_key("k-fm"), is_superadmin=True))
    db.commit()
    api, h = TestClient(app), {"X-API-Key": "k-fm"}
    q = f"/api/v1/reports/fifo-monthly?company_id={books.id}&from_date=2026-04-01&to_date=2026-06-30"
    j = api.get(q, headers=h).json()
    assert len(j["months"]) == 3 and j["rows"][0]["opening_rate"] is None
    x = api.get(q + "&format=xlsx", headers=h)
    assert x.status_code == 200
    sheet = zipfile.ZipFile(io.BytesIO(x.content)).read("xl/worksheets/sheet1.xml").decode()
    assert "112.50" in sheet or "112.5" in sheet            # June's closing rate of Component A


def test_fifo_month_by_month_shows_the_stock_group_and_its_parent(db, books):
    from app.models import StockGroup
    top = StockGroup(company_id=books.id, name="RAW MATERIAL")
    db.add(top)
    db.flush()
    child = StockGroup(company_id=books.id, name="RAW MATERIAL COOLER", parent_id=top.id)
    db.add(child)
    db.flush()
    leaf = StockGroup(company_id=books.id, name="FAN", parent_id=child.id)      # FAN > RAW MATERIAL COOLER > RAW MATERIAL > Primary
    db.add(leaf)
    db.flush()
    db.query(StockItem).filter_by(company_id=books.id, name="Component A").one().group_id = leaf.id
    db.query(StockItem).filter_by(company_id=books.id, name="Finished Cooler").one().group_id = top.id
    db.commit()
    r = analysis.fifo_monthly(db, books.id, date(2026, 4, 1), date(2026, 6, 30))
    a = next(x for x in r["items"] if x["item"] == "Component A")
    assert (a["stock_group"], a["parent_group"]) == ("FAN", "RAW MATERIAL")       # the group under Primary
    f = next(x for x in r["items"] if x["item"] == "Finished Cooler")
    assert (f["stock_group"], f["parent_group"]) == ("RAW MATERIAL", "RAW MATERIAL")   # itself, when straight under Primary
    row = next(x for x in r["rows"] if x["item"] == "Component A")
    assert list(row)[:3] == ["item", "stock_group", "parent_group"]



def test_store_wise_stock_summary(db, books):
    """Components bought into BASEMENT, 4 moved to the shop floor for production: each store has its own
    quantities; values follow FIFO; the store's group (its parent godown) is shown."""
    from app.models import Godown
    top = Godown(company_id=books.id, name="MAIN STORE")
    db.add(top)
    db.flush()
    mid = Godown(company_id=books.id, name="RAW MATERIAL STORE", parent_id=top.id)   # BASEMENT > RAW MATERIAL STORE > MAIN STORE
    db.add(mid)
    db.flush()
    db.add(Godown(company_id=books.id, name="BASEMENT", parent_id=mid.id))
    db.commit()
    from sqlalchemy import select
    from app.models import Voucher, VoucherInventoryLine
    for line in db.scalars(select(VoucherInventoryLine).join(Voucher).where(Voucher.company_id == books.id)):
        line.godown = "BASEMENT" if line.quantity > 0 and line.stock_item.name == "Component A" else "Shop Floor"
    db.commit()
    r = analysis.godown_summary(db, books.id, date(2026, 4, 1), date(2026, 6, 30))
    by = {(x["store"], x["item"]): x for x in r["rows"]}
    base, floor = by[("BASEMENT", "Component A")], by[("Shop Floor", "Component A")]
    assert (base["in_qty"], base["in_value"], base["out_qty"], base["closing_qty"]) == ("20", "2200.00", "0", "20")
    assert (floor["out_qty"], floor["out_cost"], floor["out_rate"], floor["closing_qty"]) == ("4", "400.00", "100.00", "-4")
    assert (base["store_group"], base["store_parent"]) == ("MAIN STORE", "RAW MATERIAL STORE")
    assert (floor["store_group"], floor["store_parent"]) == ("Shop Floor", "Shop Floor")    # a godown of its own
    assert base["closing_rate"] == "112.50" and base["closing_value"] == "2250.00"    # 16 left worth 1,800: 112.50 each
    whole = next(x for x in analysis.fifo_costing(db, books.id, date(2026, 4, 1), date(2026, 6, 30))["items"]
                 if x["item"] == "Component A")
    stores = [x for x in r["rows"] if x["item"] == "Component A"]
    assert sum(Decimal(x["closing_qty"]) for x in stores) == Decimal(whole["closing_qty"])
    assert sum(Decimal(x["closing_value"]) for x in stores) == Decimal(whole["closing_value"])
    assert sum(Decimal(x["out_cost"]) for x in stores) == Decimal(whole["out_cost"])


def test_group_wise_sales_in_main_and_alternate_unit_with_sale_and_fifo_cost_rates(db, books):
    from fastapi.testclient import TestClient
    from sqlalchemy import select
    from app.connectors.tally import codec, xmlutil as X
    from app.core.security import hash_key
    from app.main import app
    from app.models import User, VoucherInventoryLine
    assert X.alt_quantity(" 140 PCS =  144.2000 KGS") == (Decimal("144.2000"), "KGS")
    assert X.alt_quantity(" 140 PCS") == (None, None)
    el = X.parse("""<INVENTORYENTRIES.LIST><STOCKITEMNAME>Spool</STOCKITEMNAME><ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE>
        <ACTUALQTY> 140 PCS =  144.2000 KGS</ACTUALQTY><RATE>213.00/PCS</RATE><AMOUNT>29820.00</AMOUNT></INVENTORYENTRIES.LIST>""")
    line, _ = codec._parse_inventory(el)
    assert (line["quantity"], line["unit"], line["alt_quantity"], line["alt_unit"]) == ("-140.0000", "PCS", "-144.2000", "KGS")

    item = db.query(StockItem).filter_by(company_id=books.id, name="Finished Cooler").one()
    item.alternate_unit, item.conversion, item.denominator = "Kg", Decimal("2.5"), Decimal("1")   # 1 Nos = 2.5 Kg
    db.commit()
    r = analysis.group_wise(db, books.id, "sales", *SPAN, units=True)
    [row] = [x for x in r["rows"] if x["type"] == "item"]
    assert (row["quantity"], row["unit"], row["rate"]) == ("1", "Nos", "500.00")
    assert (row["alt_quantity"], row["alt_unit"], row["alt_rate"]) == ("2.5", "Kg", "200.00")      # by the conversion
    assert (row["cost"], row["cost_rate"], row["cost_alt_rate"]) == ("200.00", "200.00", "80.00")
    sale = db.scalar(select(VoucherInventoryLine).where(VoucherInventoryLine.stock_item_id == item.id,
                                                        VoucherInventoryLine.quantity < 0))
    sale.alt_quantity, sale.alt_unit = Decimal("-4"), "Kg"           # what Tally stored on the invoice wins
    db.commit()
    r = analysis.group_wise(db, books.id, "sales", *SPAN, units=True)
    [row] = [x for x in r["rows"] if x["type"] == "item"]
    assert (row["alt_quantity"], row["alt_rate"], row["cost_alt_rate"]) == ("4", "125.00", "50.00")
    assert r["total"] == analysis.group_wise(db, books.id, "sales", *SPAN)["total"]
    db.add(User(username="gu-boss", api_key_hash=hash_key("k-gu"), is_superadmin=True))
    db.commit()
    api, h = TestClient(app), {"X-API-Key": "k-gu"}
    url = f"/api/v1/reports/sales-group-units?company_id={books.id}&from_date={SPAN[0]}&to_date={SPAN[1]}"
    assert api.get(url, headers=h).json()["tree"][0]["children"][0]["alt_unit"] == "Kg"
    x = api.get(url + "&format=xlsx", headers=h)
    assert x.status_code == 200 and x.content[:2] == b"PK"
    labels = {p["key"] for g in api.get("/api/v1/permissions", headers=h).json()["groups"] for p in g["permissions"]}
    assert "report.sales-group-units" in labels


def test_group_wise_sales_stock_item_wise_shows_stock_group_and_parent_group(db, books):
    """Both group-wise sales reports can be shown stock item-wise: one row per item, with its stock group and
    that group's parent, and the same totals."""
    from fastapi.testclient import TestClient
    from app.main import app
    from app.models import User
    from app.core.security import hash_key
    for units in (False, True):
        tree = analysis.group_wise(db, books.id, "sales", *SPAN, units=units)
        flat = analysis.group_wise(db, books.id, "sales", *SPAN, units=units, view="item")
        assert flat["view"] == "item" and "tree" not in flat and flat["total"] == tree["total"]
        items = [x for x in tree["rows"] if x["type"] == "item"]
        assert sorted(r["stock_item"] for r in flat["rows"]) == sorted(x["name"] for x in items)
        assert sum(Decimal(r["value"]) for r in flat["rows"]) == Decimal(tree["total"]["value"])
        for r in flat["rows"]:
            [x] = [x for x in items if x["name"] == r["stock_item"]]
            path = [g for g in x["group_path"].split(" > ") if g and g != "(no group)"]
            assert (r["stock_group"], r["parent_group"]) == ((path[-1] if path else ""), (path[-2] if len(path) > 1 else ""))
            if units:
                assert r["alt_rate"] == x.get("alt_rate") and r["cost_rate"] == x.get("cost_rate")
    db.add(User(username="iw-boss", api_key_hash=hash_key("k-iw"), is_superadmin=True))
    db.commit()
    api, h = TestClient(app), {"X-API-Key": "k-iw"}
    for key in ("sales-group-wise", "sales-group-units"):
        url = f"/api/v1/reports/{key}?company_id={books.id}&from_date={SPAN[0]}&to_date={SPAN[1]}&view=item"
        assert {"stock_item", "stock_group", "parent_group"} <= set(api.get(url, headers=h).json()["rows"][0])
        assert api.get(url + "&format=xlsx", headers=h).content[:2] == b"PK"


def test_item_wise_sales_with_fifo_cost_in_main_and_alternate_unit_is_its_own_report(db, books):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.models import User
    from app.core.security import hash_key
    db.add(User(username="iu-boss", api_key_hash=hash_key("k-iu"), is_superadmin=True))
    db.commit()
    api, h = TestClient(app), {"X-API-Key": "k-iu"}
    base = f"company_id={books.id}&from_date={SPAN[0]}&to_date={SPAN[1]}"
    r = api.get(f"/api/v1/reports/sales-item-units?{base}", headers=h).json()
    same = api.get(f"/api/v1/reports/sales-group-units?{base}&view=item", headers=h).json()
    assert r["view"] == "item" and r["rows"] == same["rows"] and r["total"] == same["total"]
    assert {"stock_item", "stock_group", "parent_group", "quantity", "rate", "alt_quantity", "alt_rate",
            "cost", "cost_rate", "cost_alt_rate", "margin"} <= set(r["rows"][0])
    one = r["rows"][0]
    only = api.get(f"/api/v1/reports/sales-item-units?{base}&item={one['key']}", headers=h).json()["rows"]
    assert [x["stock_item"] for x in only] == [one["stock_item"]]          # the item filter works here
    assert api.get(f"/api/v1/reports/sales-item-units?{base}&format=xlsx", headers=h).content[:2] == b"PK"
    keys = {p["key"] for g in api.get("/api/v1/permissions", headers=h).json()["groups"] for p in g["permissions"]}
    assert "report.sales-item-units" in keys


def test_purchase_item_wise_report_in_main_and_alternate_unit(db, books):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.models import User
    from app.core.security import hash_key
    db.add(User(username="pi-boss", api_key_hash=hash_key("k-pi"), is_superadmin=True))
    db.commit()
    api, h = TestClient(app), {"X-API-Key": "k-pi"}
    base = f"company_id={books.id}&from_date={SPAN[0]}&to_date={SPAN[1]}"
    r = api.get(f"/api/v1/reports/purchase-item-wise?{base}", headers=h).json()
    bought = analysis.trade_analysis(db, books.id, "purchase", *SPAN, by="item")
    assert r["side"] == "purchase" and r["view"] == "item" and r["total"]["value"] == bought["total"]["value"]
    assert sorted(x["stock_item"] for x in r["rows"]) == sorted(x["name"] for x in bought["rows"])
    row = r["rows"][0]
    assert {"stock_group", "parent_group", "quantity", "rate", "alt_quantity", "alt_rate", "value", "tax"} <= set(row)
    assert "cost" not in row                                   # a purchase has no FIFO cost column
    assert api.get(f"/api/v1/reports/purchase-item-wise?{base}&format=xlsx", headers=h).content[:2] == b"PK"
    keys = {p["key"] for g in api.get("/api/v1/permissions", headers=h).json()["groups"] for p in g["permissions"]}
    assert "report.purchase-item-wise" in keys


def test_purchase_and_sales_register_expand_item_wise(db, books):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.models import User
    from app.core.security import hash_key
    db.add(User(username="rg-boss", api_key_hash=hash_key("k-rg"), is_superadmin=True))
    db.commit()
    api, h = TestClient(app), {"X-API-Key": "k-rg"}
    for base in ("Purchase", "Sales"):
        url = f"/api/v1/reports/register?company_id={books.id}&from_date={SPAN[0]}&to_date={SPAN[1]}&base_type={base}"
        plain, items = api.get(url, headers=h).json(), api.get(url + "&items=true", headers=h).json()
        assert plain["total"] == items["total"] and len(plain["vouchers"]) == len(items["vouchers"])
        from decimal import Decimal as D
        assert all(D(v["taxable_value"]) + D(v["tax"]) == D(v["amount"]) for v in plain["vouchers"])
        assert D(plain["taxable_total"]) + D(plain["tax_total"]) == D(plain["total"])
        assert "items" not in plain["vouchers"][0]
        lines = [i for v in items["vouchers"] for i in v["items"]]
        assert lines and {"item", "quantity", "unit", "alt_quantity", "rate", "amount"} <= set(lines[0])
        assert len(items["rows"]) == sum(max(1, len(v["items"])) for v in items["vouchers"])     # a row per item
        x = api.get(url + "&items=true&format=xlsx", headers=h)
        assert x.status_code == 200 and x.content[:2] == b"PK"


def test_stock_item_ledger_shows_each_movement_with_closing_qty_and_fifo_value(db, books):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.models import User
    from app.core.security import hash_key
    from sqlalchemy import select as sel
    item = db.scalar(sel(StockItem).where(StockItem.company_id == books.id, StockItem.name == "Component A"))
    led = analysis.item_ledger(db, books.id, item.id, *SPAN)
    fifo = analysis.fifo_costing(db, books.id, *SPAN, item=item.id)
    [row] = next(v for v in fifo.values() if isinstance(v, list))
    for k in ("opening_qty", "opening_value", "closing_qty", "closing_value", "out_cost"):
        assert led[k] == row[k], k                                  # the same FIFO as the costing report
    assert led["lines"] and led["lines"][-1]["closing_qty"] == led["closing_qty"]
    assert led["lines"][-1]["closing_value"] == led["closing_value"]
    running = Decimal(led["opening_qty"])
    for x in led["lines"]:                                          # the closing qty runs movement by movement
        running += Decimal(x["in_qty"] or 0) - Decimal(x["out_qty"] or 0)
        assert Decimal(x["closing_qty"]) == running
    db.add(User(username="il-boss", api_key_hash=hash_key("k-il"), is_superadmin=True))
    db.commit()
    api, h = TestClient(app), {"X-API-Key": "k-il"}
    url = f"/api/v1/reports/item-ledger?company_id={books.id}&item={item.id}&from_date={SPAN[0]}&to_date={SPAN[1]}"
    assert api.get(url, headers=h).json()["closing_value"] == led["closing_value"]
    assert api.get(url + "&format=xlsx", headers=h).content[:2] == b"PK"
    assert api.get(url.replace(str(item.id), "00000000-0000-0000-0000-000000000000"), headers=h).status_code == 404


def test_item_ledger_gets_tallys_closing_rate_only_when_asked(db, books, tc, mock):
    """The Stock item ledger shows Tally's closing rate as read with the item; Tally is asked for its rate on
    the report's date only when someone clicks for it, with one request for that one item."""
    from fastapi.testclient import TestClient
    from app.main import app
    from app.models import User
    from app.core.security import hash_key
    from sqlalchemy import select as sel
    item = db.scalar(sel(StockItem).where(StockItem.company_id == books.id, StockItem.name == "Component A"))
    item.closing_qty, item.closing_rate, item.closing_value = Decimal("5"), Decimal("101.5"), Decimal("507.50")
    db.commit()
    if "Component A" not in tc.items:
        tc.add_item("Component A")
    tc.item_closing["Component A"] = ("12", "98.25", "1179.00")
    db.add(User(username="tr-boss", api_key_hash=hash_key("k-tr"), is_superadmin=True))
    db.commit()
    api, h = TestClient(app), {"X-API-Key": "k-tr"}
    q = f"company_id={books.id}&item={item.id}&from_date={SPAN[0]}&to_date={SPAN[1]}"
    asked = len(mock.object_requests)
    r = api.get(f"/api/v1/reports/item-ledger?{q}", headers=h).json()
    assert r["tally"]["source"] == "master" and r["tally"]["closing_rate"] == "101.50"
    assert len(mock.object_requests) == asked                     # opening the report does not ask Tally
    t = api.get(f"/api/v1/reports/item-ledger/tally-closing?{q}", headers=h).json()
    assert (t["source"], t["closing_qty"], t["closing_rate"], t["closing_value"]) == ("tally", "12", "98.25", "1179.00")
    assert mock.object_requests[asked:] == [("Component A", SPAN[1].strftime("%Y%m%d"))]   # one item, on the report's date
    del tc.items["Component A"]                                  # Tally does not have it: the figure read with the item
    t = api.get(f"/api/v1/reports/item-ledger/tally-closing?{q}", headers=h).json()
    assert t["source"] == "master" and t["closing_rate"] == "101.50" and t["note"].startswith("Tally")


def test_voucher_shows_fifo_cost_of_stock_consumed_or_issued(db, books):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.models import User, Voucher as V, VoucherInventoryLine as L
    from app.core.security import hash_key
    from sqlalchemy import select as sel
    db.add(User(username="vf-boss", api_key_hash=hash_key("k-vf"), is_superadmin=True))
    db.commit()
    api, h = TestClient(app), {"X-API-Key": "k-vf"}
    out_lines = db.scalars(sel(L).join(V).where(V.company_id == books.id, L.quantity < 0)).all()
    assert out_lines
    seen = 0
    for ln in out_lines:
        r = api.get(f"/api/v1/vouchers/{ln.voucher_id}", headers=h).json()
        v = db.get(V, ln.voucher_id)
        n = [x.id for x in v.inventory_lines].index(ln.id)
        cost = r["fifo_costs"][n]
        assert cost is not None and Decimal(cost["cost"]) > 0
        assert Decimal(cost["rate"]) == (Decimal(cost["cost"]) / abs(ln.quantity)).quantize(Decimal("0.01"))
        seen += 1
    # the costs agree with the FIFO costing report's cost of what went out
    total_out = sum((Decimal(c["cost"]) for vid in {ln.voucher_id for ln in out_lines}
                     for c in api.get(f"/api/v1/vouchers/{vid}", headers=h).json()["fifo_costs"] if c and not c.get("made")), Decimal(0))
    fifo = analysis.fifo_costing(db, books.id, *SPAN)
    rows = next(v for v in fifo.values() if isinstance(v, list))
    assert total_out == sum((Decimal(x["out_cost"]) for x in rows), Decimal(0))
    from app.models import VoucherType as VT
    for ln in db.scalars(sel(L).join(V).join(VT, VT.id == V.voucher_type_id)
                         .where(V.company_id == books.id, L.quantity > 0)).all():
        v = db.get(V, ln.voucher_id)
        costs = api.get(f"/api/v1/vouchers/{v.id}", headers=h).json()["fifo_costs"]
        mine = costs[[x.id for x in v.inventory_lines].index(ln.id)]
        if v.voucher_type.base_type in ("Stock Journal", "Manufacturing Journal"):
            # what was made costs what was consumed: its manufacturing rate at FIFO
            used = sum((Decimal(c["cost"]) for c in costs if c and not c.get("made")), Decimal(0))
            made = sum((Decimal(c["cost"]) for c in costs if c and c.get("made")), Decimal(0))
            assert mine["made"] and made == used and Decimal(mine["rate"]) > 0
        else:
            assert mine is None                                 # bought / received: no FIFO cost of its own


def test_voucher_list_shows_item_qty_rate_and_value_of_a_manufacturing_journal(db, books):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.models import User
    from app.core.security import hash_key
    db.add(User(username="vl-boss", api_key_hash=hash_key("k-vl"), is_superadmin=True))
    db.commit()
    api, h = TestClient(app), {"X-API-Key": "k-vl"}
    rows = api.get(f"/api/v1/companies/{books.id}/vouchers?limit=50", headers=h).json()
    mj = next(r for r in rows if r["voucher_number"] == "MJ-1")         # 4 components -> 2 coolers, no ledgers
    assert (mj["item"], Decimal(mj["quantity"]), mj["unit"], Decimal(mj["rate"]), Decimal(mj["amount"]), mj["items"]) == \
        ("Finished Cooler", Decimal(2), "Nos", Decimal(200), Decimal(400), 2)
    sale = next(r for r in rows if r["voucher_number"] == "S-1")        # an invoice keeps its accounting amount
    assert sale["item"] is None and Decimal(sale["amount"]) == Decimal(500)


def test_finished_goods_consumption_by_group_worked_back_from_manufacturing(db, books):
    from app.core.security import hash_key
    from app.models import StockGroup
    rm = StockGroup(company_id=books.id, name="RAW MATERIAL")
    db.add(rm)
    db.flush()
    sub = StockGroup(company_id=books.id, name="Copper", parent_id=rm.id)
    db.add(sub)
    db.flush()
    db.query(StockItem).filter_by(company_id=books.id, name="Component A").one().group_id = sub.id
    db.commit()
    # sold 1 cooler; its voucher made 2 from 4 components worth 400: 200 per cooler, reverse calculated for the 1 sold
    r = analysis.fg_consumption(db, books.id, *SPAN, basis="sold", level="main")
    row = r["rows"][0]
    assert (row["stock_item"], row["quantity"], row["made_quantity"], row["recipe"]) == ("Finished Cooler", "1", "2", "period")
    assert row["groups"] == {"RAW MATERIAL": {"value": "200.00", "quantity": "2", "unit": "Nos"}}
    assert (row["value"], row["rate"], r["columns"]) == ("200.00", "200.00", ["RAW MATERIAL"])
    assert (row["sale_value"], row["pct"], r["total"]["pct"]) == ("500.00", "40.00", "40.00")   # 200 of a 500 sale
    # what was made: the 2 coolers and the whole 400 consumed; by the consumed item's own stock group
    made = analysis.fg_consumption(db, books.id, *SPAN, basis="produced", level="group")
    assert made["rows"][0]["quantity"] == "2" and made["rows"][0]["groups"]["Copper"]["value"] == "400.00"
    assert made["rows"][0]["sale_value"] == "400.00"                                   # the value made, as on the voucher
    # the finished goods store: the 2 coolers were made into "Finished Goods" (the sale left from Main Location)
    from app.models import Voucher as V, VoucherInventoryLine as L
    mj = db.query(L).join(V).filter(V.company_id == books.id, V.voucher_number == "MJ-1", L.quantity > 0).one()
    mj.godown = "Finished Goods"
    db.commit()
    st = analysis.fg_consumption(db, books.id, date(2026, 4, 1), date(2026, 6, 30), basis="store", level="main")
    assert st["stores"] == ["Finished Goods"] and st["rows"][0]["quantity"] == "2"
    assert (st["rows"][0]["sale_value"], st["rows"][0]["groups"]["RAW MATERIAL"]["value"]) == ("400.00", "400.00")
    # a later period with no manufacturing: the recipe comes from the earlier voucher
    engine.create_voucher(db, books, {
        "voucher_type": "Sales", "voucher_number": "S-2", "date": "2026-07-10", "party_ledger": "Acme Traders",
        "entries": [{"ledger": "Acme Traders", "amount": "500"}, {"ledger": "Sales", "amount": "-500"}],
        "inventory": [{"item": "Finished Cooler", "quantity": "-1", "rate": "500", "unit": "Nos", "ledger": "Sales"}]},
        USER, action="post", source="tally")
    db.commit()
    later = analysis.fg_consumption(db, books.id, date(2026, 7, 1), date(2026, 7, 31))
    assert later["rows"][0]["recipe"] == "earlier" and later["total"]["value"] == "200.00"

    db.add(User(username="fgc-boss", api_key_hash=hash_key("k-fgc"), is_superadmin=True))
    db.commit()
    api, h = TestClient(app), {"X-API-Key": "k-fgc"}
    q = f"company_id={books.id}&from_date=2026-04-01&to_date=2027-03-31"
    j = api.get(f"/api/v1/reports/fg-consumption?{q}", headers=h).json()
    assert j["rows"][0]["RAW MATERIAL"] == "400.00" and j["rows"][0]["Sales value"] == "1000.00"
    assert j["rows"][0]["consumption % of sales value"] == "40.00"
    assert api.get(f"/api/v1/reports/fg-consumption?{q}&basis=x", headers=h).status_code == 422
    assert api.get(f"/api/v1/reports/fg-consumption?{q}&format=xlsx", headers=h).content[:2] == b"PK"
    item = row["item_id"]
    v = api.get(f"/api/v1/reports/fg-consumption/vouchers?{q}&item={item}", headers=h).json()["vouchers"]
    assert [x["voucher_number"] for x in v] == ["MJ-1"]


def test_rm_by_stock_group_manufacturing_against_the_fg_store_movement(db, books):
    from app.core.security import hash_key
    from app.models import StockGroup, Voucher as V, VoucherInventoryLine as L
    rm = StockGroup(company_id=books.id, name="RAW MATERIAL")
    db.add(rm)
    db.flush()
    db.query(StockItem).filter_by(company_id=books.id, name="Component A").one().group_id = rm.id
    # the 2 coolers are made into the "Finished Goods" store, and the one sold goes out of it
    for no, sign in (("MJ-1", 1), ("S-1", -1)):
        ln = db.query(L).join(V).filter(V.company_id == books.id, V.voucher_number == no, L.quantity * sign > 0).one()
        ln.godown = "Finished Goods"
    db.commit()
    r = analysis.fg_consumption(db, books.id, date(2026, 4, 1), date(2026, 6, 30), basis="movement", level="main")
    assert r["stores"] == ["Finished Goods"]
    # 400 of components consumed for 2 coolers: 200 of material each; 2 came in, 1 went out, 1 is left
    assert r["rows"] == [{"group": "RAW MATERIAL", "consumed": "400.00", "opening": "0.00", "inward": "400.00",
                          "outward": "200.00", "closing": "200.00"}]
    it = r["items"][0]
    assert (it["stock_item"], it["rm_per_unit"], it["inward_qty"], it["outward_qty"], it["closing_qty"]) == \
        ("Finished Cooler", "200.00", "2", "1", "1")
    assert r["fifo"]["closing"] == "200.00"
    # the next quarter: what was left opens it
    q2 = analysis.fg_consumption(db, books.id, date(2026, 7, 1), date(2026, 9, 30), basis="movement")
    assert q2["rows"][0]["opening"] == "200.00" and q2["rows"][0]["consumed"] == "0.00"

    db.add(User(username="mv-boss", api_key_hash=hash_key("k-mv"), is_superadmin=True))
    db.commit()
    api, h = TestClient(app), {"X-API-Key": "k-mv"}
    q = f"company_id={books.id}&from_date=2026-04-01&to_date=2026-06-30&basis=movement"
    j = api.get(f"/api/v1/reports/fg-consumption?{q}", headers=h).json()
    assert j["rows"][-1]["stock group"] == "Total" and j["rows"][-1]["FG store closing"] == "200.00"
    assert api.get(f"/api/v1/reports/fg-consumption?{q}&format=xlsx", headers=h).content[:2] == b"PK"


def test_manufacturing_vouchers_with_the_fg_item_and_consumption_by_group(db, books):
    from app.core.security import hash_key
    from app.models import StockGroup
    rm = StockGroup(company_id=books.id, name="RAW MATERIAL")
    db.add(rm)
    db.flush()
    db.query(StockItem).filter_by(company_id=books.id, name="Component A").one().group_id = rm.id
    db.commit()
    # a production booked as a plain Stock Journal is left out; as a Manufacturing Journal it is in
    assert analysis.manufacturing_vouchers(db, books.id, *SPAN)["items"] == []
    from app.models import Voucher as V, VoucherType as VT
    mj_type = VT(company_id=books.id, name="Manufacturing Journal", base_type="Stock Journal", numbering="manual",
                 affects_accounts=False, affects_stock=True)
    db.add(mj_type)
    db.flush()
    db.query(V).filter_by(company_id=books.id, voucher_number="MJ-1").one().voucher_type_id = mj_type.id
    db.commit()
    r = analysis.manufacturing_vouchers(db, books.id, *SPAN)
    assert r["voucher_types"] == ["Manufacturing Journal"] and r["columns"] == ["RAW MATERIAL"]
    row = r["items"][0]
    assert (row["voucher_number"], row["stock_item"], row["quantity"], row["groups"], row["value"], row["rate"]) == \
        ("MJ-1", "Finished Cooler", "2", {"RAW MATERIAL": "400.00"}, "400.00", "200.00")
    # its stock at the period's end: 2 made, 1 sold, 1 left at 200 (FIFO)
    assert (row["fg_stock_qty"], row["fg_stock_value"], r["total"]["fg_stock_value"]) == ("1", "200.00", "200.00")
    # a transfer of the same item between godowns is not manufacturing
    engine.create_voucher(db, books, {
        "voucher_type": "Stock Journal", "voucher_number": "TR-1", "date": "2026-06-05", "entries": [],
        "inventory": [{"item": "Component A", "quantity": "-1", "rate": "100", "amount": "100", "unit": "Nos"},
                      {"item": "Component A", "quantity": "1", "rate": "100", "amount": "100", "unit": "Nos"}]},
        USER, action="post", source="tally")
    db.commit()
    assert analysis.manufacturing_vouchers(db, books.id, *SPAN)["total"]["vouchers"] == 1

    db.add(User(username="mv2-boss", api_key_hash=hash_key("k-mv2"), is_superadmin=True))
    db.commit()
    api, h = TestClient(app), {"X-API-Key": "k-mv2"}
    q = f"company_id={books.id}&from_date=2026-04-01&to_date=2027-03-31"
    j = api.get(f"/api/v1/reports/mfg-vouchers?{q}", headers=h).json()
    assert j["rows"][0]["voucher number"] == "MJ-1" and j["rows"][0]["RAW MATERIAL"] == "400.00"
    assert j["rows"][0]["FG stock value on 2027-03-31 (FIFO)"] == "200.00"
    assert api.get(f"/api/v1/reports/mfg-vouchers?{q}&format=xlsx", headers=h).content[:2] == b"PK"
    assert api.get(f"/api/v1/reports/mfg-vouchers?{q}&level=x", headers=h).status_code == 422


def test_finished_goods_store_item_wise_with_sales_invoices(db, books):
    from app.core.security import hash_key
    from app.models import Voucher as V, VoucherInventoryLine as L
    # the 2 coolers are made into the "Finished Goods" store and the one sold goes out of it on the invoice
    for no, sign in (("MJ-1", 1), ("S-1", -1)):
        ln = db.query(L).join(V).filter(V.company_id == books.id, V.voucher_number == no, L.quantity * sign > 0).one()
        ln.godown = "Finished Goods"
    db.commit()
    r = analysis.fg_store(db, books.id, date(2026, 4, 1), date(2026, 6, 30))
    assert r["stores"] == ["Finished Goods"]
    x = r["rows"][0]
    assert (x["stock_item"], x["opening_qty"], x["made_qty"], x["made_value"], x["in_qty"]) == ("Finished Cooler", "0", "2", "400.00", "2")
    assert (x["sales_qty"], x["sales_cost"], x["sales_value"], x["other_out_qty"]) == ("1", "200.00", "500.00", "0")
    assert (x["closing_qty"], x["closing_value"]) == ("1", "200.00")
    q2 = analysis.fg_store(db, books.id, date(2026, 7, 1), date(2026, 9, 30))["rows"][0]
    assert (q2["opening_qty"], q2["opening_value"], q2["closing_qty"]) == ("1", "200.00", "1")     # carried forward
    assert analysis.fg_store(db, books.id, date(2026, 4, 1), date(2026, 6, 30), store="Main Location")["rows"][0]["stock_item"] == "Component A"

    db.add(User(username="fs-boss", api_key_hash=hash_key("k-fs"), is_superadmin=True))
    db.commit()
    api, h = TestClient(app), {"X-API-Key": "k-fs"}
    q = f"company_id={books.id}&from_date=2026-04-01&to_date=2026-06-30"
    assert api.get(f"/api/v1/reports/fg-store?{q}", headers=h).json()["total"]["sales_value"] == "500.00"
    x = api.get(f"/api/v1/reports/fg-store?{q}&format=xlsx", headers=h)
    assert x.status_code == 200 and x.content[:2] == b"PK"
