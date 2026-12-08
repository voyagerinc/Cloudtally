"""Financial reports computed from posted vouchers only (PRD §5.4).

Signs: balances are debit-positive. Display helpers split them into Dr/Cr columns.
"""
import uuid
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import and_, case, func, or_, select, true
from sqlalchemy.orm import Session

from app.models import (
    BillAllocation, Company, Ledger, LedgerGroup, StockGroup, StockItem, Voucher, VoucherEntry, VoucherInventoryLine,
    VoucherStatus, VoucherType,
)
from app.services.canonical import m

ZERO = Decimal("0")
POSTED = VoucherStatus.POSTED


# ------------------------------------------------------------------ helpers

def _groups(db: Session, company_id: uuid.UUID) -> dict[uuid.UUID, dict]:
    rows = db.scalars(select(LedgerGroup).where(LedgerGroup.company_id == company_id)).all()
    by_id = {g.id: g for g in rows}
    out = {}
    for g in rows:
        primary, path, seen = g, [g.name], {g.id}
        while primary.parent_id and primary.parent_id in by_id and primary.parent_id not in seen:
            primary = by_id[primary.parent_id]
            seen.add(primary.id)
            path.append(primary.name)
        out[g.id] = {"group": g, "primary": primary, "path": list(reversed(path))}
    return out


def _dr_cr(balance: Decimal) -> dict:
    return {"debit": m(balance) if balance > 0 else "0.00", "credit": m(-balance) if balance < 0 else "0.00"}


def _movements(db: Session, company_id, from_date: date | None, to_date: date):
    debit = func.sum(case((VoucherEntry.amount > 0, VoucherEntry.amount), else_=0))
    credit = func.sum(case((VoucherEntry.amount < 0, -VoucherEntry.amount), else_=0))
    stmt = (select(VoucherEntry.ledger_id, debit, credit)
            .join(Voucher, Voucher.id == VoucherEntry.voucher_id).join(VoucherType, VoucherType.id == Voucher.voucher_type_id)
            .where(Voucher.company_id == company_id, Voucher.status == POSTED, Voucher.voucher_date <= to_date,
                   VoucherType.affects_accounts.is_(True))
            .group_by(VoucherEntry.ledger_id))
    if from_date:
        stmt = stmt.where(Voucher.voucher_date >= from_date)
    return {lid: (d or ZERO, c or ZERO) for lid, d, c in db.execute(stmt)}


def ledger_balances(db: Session, company_id: uuid.UUID, to_date: date, from_date: date | None = None) -> list[dict]:
    groups = _groups(db, company_id)
    ledgers = db.scalars(select(Ledger).where(Ledger.company_id == company_id).order_by(Ledger.name)).all()
    period = _movements(db, company_id, from_date, to_date)
    before = _movements(db, company_id, None, from_date - timedelta(days=1)) if from_date else {}
    rows = []
    for led in ledgers:
        g = groups[led.group_id]
        revenue = g["group"].is_revenue
        # Revenue ledgers restart each period; balance-sheet ledgers carry forward.
        prior = before.get(led.id, (ZERO, ZERO))
        opening = ZERO if (revenue and from_date) else led.opening_balance + prior[0] - prior[1]
        debit, credit = period.get(led.id, (ZERO, ZERO))
        closing = opening + debit - credit
        rows.append({
            "ledger_id": str(led.id), "ledger": led.name, "group": g["group"].name, "primary_group": g["primary"].name,
            "path": g["path"],
            "nature": g["group"].nature, "is_revenue": revenue, "affects_gross_profit": g["group"].affects_gross_profit,
            "opening": m(opening), "debit": m(debit), "credit": m(credit), "closing": m(closing),
        })
    return rows


# ------------------------------------------------------------------ trial balance

def trial_balance(db: Session, company_id: uuid.UUID, from_date: date, to_date: date, *, by: str = "ledger") -> dict:
    rows = [r for r in ledger_balances(db, company_id, to_date, from_date)
            if Decimal(r["closing"]) or Decimal(r["debit"]) or Decimal(r["credit"]) or Decimal(r["opening"])]
    if by == "group":
        agg = defaultdict(lambda: ZERO)
        for r in rows:
            agg[r["primary_group"]] += Decimal(r["closing"])
        lines = [{"name": k, **_dr_cr(v)} for k, v in sorted(agg.items()) if v]
    else:
        lines = [{"name": r["ledger"], "ledger_id": r["ledger_id"], "group": r["group"], **_dr_cr(Decimal(r["closing"]))}
                 for r in rows if Decimal(r["closing"])]
    total_dr = sum((Decimal(x["debit"]) for x in lines), ZERO)
    total_cr = sum((Decimal(x["credit"]) for x in lines), ZERO)
    opening_diff = sum((led.opening_balance for led in db.scalars(select(Ledger).where(Ledger.company_id == company_id))), ZERO)
    return {"from": str(from_date), "to": str(to_date), "lines": lines, "total_debit": m(total_dr),
            "total_credit": m(total_cr), "difference": m(total_dr - total_cr),
            "opening_balance_difference": m(opening_diff)}


# ------------------------------------------------------------------ stock

def stock_summary(db: Session, company_id: uuid.UUID, to_date: date, from_date: date | None = None) -> dict:
    items = db.scalars(select(StockItem).where(StockItem.company_id == company_id).order_by(StockItem.name)).all()
    # Value-only lines (quantity 0) change the value but not the quantity, in their stated direction.
    is_in = or_(VoucherInventoryLine.quantity > 0, and_(VoucherInventoryLine.quantity == 0, VoucherInventoryLine.inward.is_(True)))
    is_out = or_(VoucherInventoryLine.quantity < 0, and_(VoucherInventoryLine.quantity == 0, VoucherInventoryLine.inward.is_(False)))
    inward_q = func.sum(case((VoucherInventoryLine.quantity > 0, VoucherInventoryLine.quantity), else_=0))
    inward_v = func.sum(case((is_in, VoucherInventoryLine.amount), else_=0))
    outward_q = func.sum(case((VoucherInventoryLine.quantity < 0, -VoucherInventoryLine.quantity), else_=0))
    outward_v = func.sum(case((is_out, VoucherInventoryLine.amount), else_=0))

    def moves(start, end):
        stmt = (select(VoucherInventoryLine.stock_item_id, inward_q, inward_v, outward_q, outward_v)
                .join(Voucher).join(VoucherType, VoucherType.id == Voucher.voucher_type_id)
                .where(Voucher.company_id == company_id, Voucher.status == POSTED, Voucher.voucher_date <= end,
                       VoucherType.affects_stock.is_(True))
                .group_by(VoucherInventoryLine.stock_item_id))
        if start:
            stmt = stmt.where(Voucher.voucher_date >= start)
        return {r[0]: [x or ZERO for x in r[1:]] for r in db.execute(stmt)}

    period = moves(from_date, to_date)
    before = moves(None, from_date - timedelta(days=1)) if from_date else {}
    paths = _stock_group_paths(db, company_id)
    rows, total_value = [], ZERO
    for it in items:
        b = before.get(it.id, [ZERO] * 4)
        p = period.get(it.id, [ZERO] * 4)
        open_qty = it.opening_qty + b[0] - b[2]
        cost_qty = it.opening_qty + b[0] + p[0]
        cost_val = it.opening_value + b[1] + p[1]
        avg = (cost_val / cost_qty) if cost_qty else it.opening_rate
        close_qty = open_qty + p[0] - p[2]
        value = (close_qty * avg).quantize(Decimal("0.01"))
        total_value += value
        if open_qty or p[0] or p[2] or close_qty:
            rows.append({"item_id": str(it.id), "item": it.name, "path": paths.get(it.group_id, []),
                         "unit": it.unit, "opening_qty": str(open_qty), "inward_qty": str(p[0]),
                         "inward_value": m(p[1]), "outward_qty": str(p[2]), "outward_value": m(p[3]),
                         "closing_qty": str(close_qty), "rate": m(avg), "closing_value": m(value)})
    return {"to": str(to_date), "items": rows, "total_value": m(total_value)}


def _stock_group_paths(db: Session, company_id) -> dict:
    """Stock group id -> names from the top group down to it."""
    groups = {g.id: g for g in db.scalars(select(StockGroup).where(StockGroup.company_id == company_id))}
    out = {}
    for gid, g in groups.items():
        path, seen = [g.name], {gid}
        while g.parent_id in groups and g.parent_id not in seen:
            g = groups[g.parent_id]
            seen.add(g.id)
            path.append(g.name)
        out[gid] = list(reversed(path))
    return out


def stock_item_movement(db: Session, company_id: uuid.UUID, item_id: uuid.UUID, from_date: date, to_date: date) -> dict:
    """Every posted voucher that moved one item, with a running quantity (Tally's Stock Item Vouchers)."""
    item = db.get(StockItem, item_id)
    if item is None or item.company_id != company_id:
        raise LookupError("Stock item not found")
    summary = next((r for r in stock_summary(db, company_id, to_date, from_date)["items"] if r["item_id"] == str(item_id)), None)
    opening = Decimal(summary["opening_qty"]) if summary else item.opening_qty
    stmt = (select(VoucherInventoryLine, Voucher).join(Voucher).join(VoucherType, VoucherType.id == Voucher.voucher_type_id)
            .where(Voucher.company_id == company_id, Voucher.status == POSTED, VoucherType.affects_stock.is_(True),
                   VoucherInventoryLine.stock_item_id == item_id, Voucher.voucher_date.between(from_date, to_date))
            .order_by(Voucher.voucher_date, Voucher.created_at, VoucherInventoryLine.line_no))
    running, lines = opening, []
    for line, v in db.execute(stmt):
        inward = line.quantity > 0 or (line.quantity == 0 and line.inward)
        running += line.quantity
        party = v.party_ledger.name if v.party_ledger else next((e.ledger.name for e in v.entries), None)
        lines.append({"voucher_id": str(v.id), "date": str(v.voucher_date), "voucher_type": v.voucher_type.name,
                      "voucher_number": v.voucher_number, "particulars": party, "godown": line.godown,
                      "inward_qty": str(line.quantity) if line.quantity > 0 else "", "outward_qty": str(-line.quantity) if line.quantity < 0 else "",
                      "inward_value": m(line.amount) if inward else "", "outward_value": "" if inward else m(line.amount),
                      "rate": m(line.rate), "balance_qty": str(running)})
    return {"item": item.name, "unit": item.unit, "from": str(from_date), "to": str(to_date), "opening_qty": str(opening),
            "lines": lines, "closing_qty": str(running), "closing_value": summary["closing_value"] if summary else "0.00"}


def _stock_value(db: Session, company_id, as_of: date | None) -> Decimal:
    if as_of is None:
        return sum((i.opening_value for i in db.scalars(select(StockItem).where(StockItem.company_id == company_id))), ZERO)
    return Decimal(stock_summary(db, company_id, as_of)["total_value"])


# ------------------------------------------------------------------ P&L and balance sheet

STOCK_GROUP = "Stock-in-Hand"


def _stock_in_ledgers(rows: list[dict]) -> bool:
    """Non-integrated books: stock is carried in Stock-in-Hand ledgers, not valued from items (as Tally does)."""
    return any(STOCK_GROUP in r["path"] and (Decimal(r["opening"]) or Decimal(r["closing"])) for r in rows)


def profit_and_loss(db: Session, company_id: uuid.UUID, from_date: date, to_date: date) -> dict:
    all_rows = ledger_balances(db, company_id, to_date, from_date)
    rows = [r for r in all_rows if r["is_revenue"]]
    stock_ledgers = _stock_in_ledgers(all_rows)
    if stock_ledgers:
        # Stock ledgers are balance-sheet items; they carry the stock value already, so no P&L adjustment.
        opening_stock = closing_stock = ZERO
    else:
        opening_stock = _stock_value(db, company_id, from_date - timedelta(days=1)) if from_date else ZERO
        closing_stock = _stock_value(db, company_id, to_date)

    def section(gp: bool, nature: str):
        agg = defaultdict(lambda: ZERO)
        for r in rows:
            if r["affects_gross_profit"] == gp and r["nature"] == nature:
                agg[r["primary_group"]] += Decimal(r["closing"])
        sign = 1 if nature == "expense" else -1
        return {k: v * sign for k, v in agg.items() if v}

    trading_exp, trading_inc = section(True, "expense"), section(True, "income")
    indirect_exp, indirect_inc = section(False, "expense"), section(False, "income")
    gross = sum(trading_inc.values(), ZERO) + closing_stock - opening_stock - sum(trading_exp.values(), ZERO)
    net = gross + sum(indirect_inc.values(), ZERO) - sum(indirect_exp.values(), ZERO)
    fmt = lambda d: [{"group": k, "amount": m(v)} for k, v in sorted(d.items())]   # noqa: E731
    return {"from": str(from_date), "to": str(to_date), "opening_stock": m(opening_stock),
            "closing_stock": m(closing_stock), "direct_expenses": fmt(trading_exp), "direct_incomes": fmt(trading_inc),
            "gross_profit": m(gross), "indirect_expenses": fmt(indirect_exp), "indirect_incomes": fmt(indirect_inc),
            "net_profit": m(net), "stock_source": "ledgers" if stock_ledgers else "items"}


def balance_sheet(db: Session, company_id: uuid.UUID, as_of: date) -> dict:
    company = db.get(Company, company_id)
    rows = ledger_balances(db, company_id, as_of)
    liabilities, assets = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
    for r in rows:
        if r["is_revenue"]:
            continue
        bal = Decimal(r["closing"])
        if r["nature"] == "asset":
            assets[r["primary_group"]] += bal
        else:
            liabilities[r["primary_group"]] -= bal
    pl = profit_and_loss(db, company_id, company.books_from, as_of)
    closing_stock = Decimal(pl["closing_stock"])
    if closing_stock:
        assets["Closing Stock"] += closing_stock
    liabilities["Profit & Loss A/c"] += Decimal(pl["net_profit"])
    opening_diff = sum((led.opening_balance for led in db.scalars(select(Ledger).where(Ledger.company_id == company_id))), ZERO)
    if opening_diff:
        liabilities["Difference in Opening Balances"] += opening_diff
    total_l = sum(liabilities.values(), ZERO)
    total_a = sum(assets.values(), ZERO)
    fmt = lambda d: [{"group": k, "amount": m(v)} for k, v in sorted(d.items()) if v]   # noqa: E731
    return {"as_of": str(as_of), "liabilities": fmt(liabilities), "assets": fmt(assets),
            "total_liabilities": m(total_l), "total_assets": m(total_a), "difference": m(total_a - total_l)}


# ------------------------------------------------------------------ books

def day_book(db: Session, company_id: uuid.UUID, from_date: date, to_date: date, *, voucher_type: str | None = None,
             include_unposted: bool = True) -> dict:
    stmt = (select(Voucher).where(Voucher.company_id == company_id, Voucher.voucher_date.between(from_date, to_date),
                                  Voucher.status != VoucherStatus.DELETED)
            .order_by(Voucher.voucher_date, Voucher.created_at))
    if voucher_type:
        stmt = stmt.join(VoucherType).where(VoucherType.name == voucher_type)
    if not include_unposted:
        stmt = stmt.where(Voucher.status == POSTED)
    rows, total = [], ZERO
    for v in db.scalars(stmt):
        amount = sum((e.amount for e in v.entries if e.amount > 0), ZERO)
        if v.status == POSTED:
            total += amount
        rows.append({"id": str(v.id), "date": str(v.voucher_date), "voucher_type": v.voucher_type.name,
                     "voucher_number": v.voucher_number, "party": v.party_ledger.name if v.party_ledger else
                     (v.entries[0].ledger.name if v.entries else None), "narration": v.narration,
                     "amount": m(amount), "status": v.status, "sync_status": v.sync_status, "source": v.source_system})
    return {"from": str(from_date), "to": str(to_date), "vouchers": rows, "posted_total": m(total)}


def ledger_statement(db: Session, company_id: uuid.UUID, ledger_id: uuid.UUID, from_date: date, to_date: date) -> dict:
    led = db.get(Ledger, ledger_id)
    if led is None or led.company_id != company_id:
        raise LookupError("Ledger not found")
    bal = next(r for r in ledger_balances(db, company_id, to_date, from_date) if r["ledger_id"] == str(led.id))
    running = Decimal(bal["opening"])
    stmt = (select(VoucherEntry, Voucher).join(Voucher, Voucher.id == VoucherEntry.voucher_id)
            .join(VoucherType, VoucherType.id == Voucher.voucher_type_id)
            .where(Voucher.company_id == company_id, Voucher.status == POSTED, VoucherEntry.ledger_id == led.id,
                   VoucherType.affects_accounts.is_(True),
                   Voucher.voucher_date.between(from_date, to_date))
            .order_by(Voucher.voucher_date, Voucher.created_at, VoucherEntry.line_no))
    lines = []
    for entry, v in db.execute(stmt):
        running += entry.amount
        others = [e.ledger.name for e in v.entries if e.ledger_id != led.id]
        lines.append({"voucher_id": str(v.id), "date": str(v.voucher_date), "voucher_type": v.voucher_type.name,
                      "voucher_number": v.voucher_number, "particulars": others[0] if len(others) == 1 else
                      ("(as per details)" if others else led.name), "narration": entry.narration or v.narration,
                      **_dr_cr(entry.amount), "balance": m(running)})
    return {"ledger": led.name, "group": led.group.name, "from": str(from_date), "to": str(to_date),
            "opening": m(Decimal(bal["opening"])), "lines": lines, "total_debit": bal["debit"],
            "total_credit": bal["credit"], "closing": bal["closing"]}


DEFAULT_AGEING = (30, 60, 90, 120, 150, 180, 365)


def ageing_buckets(limits) -> list[tuple[str, int | None]]:
    """[30, 60, 90] -> [("0-30", 30), ("31-60", 60), ("61-90", 90), ("Above 90", None)]: label and upper limit."""
    out, lo = [], 0
    for hi in sorted({int(x) for x in limits if int(x) > 0}):
        out.append((f"{lo}-{hi}", hi))
        lo = hi + 1
    out.append((f"Above {lo - 1}" if out else "All", None))
    return out


def outstanding(db: Session, company_id: uuid.UUID, as_of: date, kind: str = "receivable", *,
                ageing: list[int] | None = None, age_by: str = "bill", fifo: bool = True,
                basis: str = "voucher") -> dict:
    """Bill-wise outstanding with ageing buckets for Sundry Debtors (receivable) or Creditors (payable).

    ageing: upper limits of the periods in days (default 30, 60, 90); age_by: "bill" (bill date) or "due"
    (days past the due date; bills not yet due fall in the first period). Amounts are also split as Dr / Cr:
    a receivable is normally Dr (an advance from a customer is Cr), a payable normally Cr.

    basis: "voucher" (the bill's voucher date) or "eway" (the e-way bill date of the invoice that made the bill;
    the voucher date when it has no e-way bill). Due dates then also run from that date.

    fifo: payments, receipts and journals of a party that are not adjusted against a bill reference (On
    Account, or with no bill-wise details) are set off against the party's oldest open bills first."""
    root_name = "Sundry Debtors" if kind == "receivable" else "Sundry Creditors"
    groups = _groups(db, company_id)
    wanted = {gid for gid, g in groups.items() if root_name in g["path"]}
    ledgers = {led.id: led for led in db.scalars(select(Ledger).where(Ledger.company_id == company_id,
                                                                     Ledger.group_id.in_(wanted)))}
    stmt = (select(VoucherEntry.ledger_id, BillAllocation.name, BillAllocation.ref_type, BillAllocation.amount,
                   BillAllocation.due_date, Voucher.voucher_date, Voucher.id)
            .join(VoucherEntry, VoucherEntry.id == BillAllocation.entry_id)
            .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
            .join(VoucherType, VoucherType.id == Voucher.voucher_type_id)
            .where(Voucher.company_id == company_id, Voucher.status == POSTED, Voucher.voucher_date <= as_of,
                   VoucherType.affects_accounts.is_(True), VoucherEntry.ledger_id.in_(ledgers.keys())))
    bills: dict[tuple, dict] = {}
    unadjusted: list[dict] = []            # On Account amounts: not set off against any bill
    allocated: dict[uuid.UUID, Decimal] = defaultdict(lambda: ZERO)
    for lid, name, ref_type, amount, due, vdate, vid, eid in db.execute(stmt.add_columns(VoucherEntry.id)):
        allocated[eid] += amount
        if ref_type == "On Account" or not name:
            unadjusted.append({"lid": lid, "amount": amount, "date": vdate, "voucher_id": vid})
            continue
        b = bills.setdefault((lid, name), {"lid": lid, "bill": name, "amount": ZERO, "date": vdate, "due": due,
                                           "voucher_id": vid, "opening": ZERO})
        b["amount"] += amount
        if ref_type in ("New Ref", "Advance"):
            b["opening"] += amount            # the bill's own amount (Tally's "Opening Amount")
        if ref_type in ("New Ref", "Advance") and vdate <= b["date"]:
            b["date"], b["due"], b["voucher_id"] = vdate, due or b["due"], vid
    # Opening balances: the opening bills (from Tally) are bills; this year's receipts against them come in
    # above as "Agst Ref" with the same name. Any part of the opening balance not in bills is on account.
    company = db.get(Company, company_id)
    opening_day = company.books_from - timedelta(days=1)
    for lid, led in ledgers.items():
        in_bills = ZERO
        for ob in led.opening_bills or []:
            amount = Decimal(ob["amount"])
            in_bills += amount
            day = date.fromisoformat(ob["date"]) if ob.get("date") else opening_day
            b = bills.setdefault((lid, ob["name"]), {"lid": lid, "bill": ob["name"], "amount": ZERO, "date": day,
                                                     "due": None, "voucher_id": None, "opening": ZERO})
            b["amount"] += amount
            b["opening"] += amount
            b["date"], b["voucher_id"] = day, None
            b["due"] = date.fromisoformat(ob["due_date"]) if ob.get("due_date") else None
        if (rest := (led.opening_balance or ZERO) - in_bills) != ZERO:
            unadjusted.append({"lid": lid, "amount": rest, "date": opening_day, "voucher_id": None,
                               "bill": "Opening balance"})
    # Party lines with no bill-wise details at all (or only partly allocated) are On Account too.
    lines = (select(VoucherEntry.id, VoucherEntry.ledger_id, VoucherEntry.amount, Voucher.voucher_date, Voucher.id)
             .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
             .join(VoucherType, VoucherType.id == Voucher.voucher_type_id)
             .where(Voucher.company_id == company_id, Voucher.status == POSTED, Voucher.voucher_date <= as_of,
                    VoucherType.affects_accounts.is_(True), VoucherEntry.ledger_id.in_(ledgers.keys())))
    for eid, lid, amount, vdate, vid in db.execute(lines):
        rest = amount - allocated.get(eid, ZERO)
        if rest != ZERO:
            unadjusted.append({"lid": lid, "amount": rest, "date": vdate, "voucher_id": vid})
    for b in bills.values():
        if not b["opening"]:                  # only paid against (e.g. a bill from before the books): what is left
            b["opening"] = b["amount"]
    items = [{**b, "adjusted": ZERO} for b in bills.values() if b["amount"] != ZERO]
    if fifo:
        _fifo_adjust(items, unadjusted)
    else:
        items += [{**u, "bill": u.get("bill") or "On Account", "due": None, "adjusted": ZERO, "opening": u["amount"]}
                  for u in unadjusted]
    sign = 1 if kind == "receivable" else -1
    periods = ageing_buckets(ageing or DEFAULT_AGEING)
    buckets = tuple(label for label, _ in periods)
    rows, totals = [], dict.fromkeys(buckets, ZERO)
    dr_total = cr_total = ZERO
    eway = {}
    if basis == "eway":     # e-way bill no. and date of each bill's own voucher, as read from Tally
        ids = {b["voucher_id"] for b in items if b["amount"] != ZERO and b["voucher_id"]}
        for vid, st in db.execute(select(Voucher.id, Voucher.statutory).where(Voucher.id.in_(ids))) if ids else []:
            st = st or {}
            if st.get("eway_bill_date") and not st.get("eway_cancelled"):
                eway[vid] = (st.get("eway_bill_no"), date.fromisoformat(st["eway_bill_date"]))
    for b in sorted(items, key=lambda b: (ledgers[b["lid"]].name, b["date"], b["bill"])):
        pending = b["amount"] * sign
        if pending == ZERO:
            continue
        led = ledgers[b["lid"]]
        ewb_no, start = eway.get(b["voucher_id"], (None, b["date"]))
        if basis == "eway":
            due = (b["due"] + (start - b["date"]) if b["due"] else start + timedelta(days=led.credit_days or 0))
        else:
            due = b["due"] or (b["date"] + timedelta(days=led.credit_days or 0))
        overdue = (as_of - due).days
        age = (as_of - start).days
        days = max(0, overdue) if age_by == "due" else age
        bucket = next(label for label, hi in periods if hi is None or days <= hi)
        totals[bucket] += pending
        dr, cr = (b["amount"], ZERO) if b["amount"] > 0 else (ZERO, -b["amount"])   # the books' side of the bill
        dr_total += dr
        cr_total += cr
        rows.append({"party": led.name, "state": led.state,
                     "address": ", ".join(x.strip() for x in (led.address or "").splitlines() if x.strip()) or None,
                     "ledger_id": str(b["lid"]), "voucher_id": str(b["voucher_id"] or ""),
                     "bill": b["bill"], "date": str(b["date"]), "due_date": str(due),
                     "opening_amount": m(b.get("opening") or b["amount"]),
                     "dr": m(dr), "cr": m(cr), "pending": m(pending), "fifo_adjusted": m(b["adjusted"]),
                     "age_days": age, "overdue_days": max(0, overdue), "bucket": bucket,
                     **({"eway_bill_no": ewb_no, "eway_bill_date": str(start) if ewb_no else None,
                         "aged_from": "E-way bill" if ewb_no else "Voucher date"} if basis == "eway" else {})})
    return {"as_of": str(as_of), "kind": kind, "age_by": age_by, "fifo": fifo, "basis": basis, "periods": list(buckets),
            "bills": rows, "ageing": {k: m(v) for k, v in totals.items()}, "total": m(sum(totals.values(), ZERO)),
            "total_dr": m(dr_total), "total_cr": m(cr_total)}


def outstanding_monthly(db: Session, company_id: uuid.UUID, from_date: date, to_date: date,
                        kind: str = "receivable", fifo: bool = True) -> dict:
    """What is outstanding at the end of the period, by the month its due starts: the e-way bill date of the
    invoice (the bill date when it has no e-way bill). A bill of 30 Sep with its e-way bill of 15 Oct is in
    October. Opening: due started before the period; Closing: all outstanding at its end (Opening + months);
    E-way bill after the period: billed in it, e-way bill made later."""
    r = outstanding(db, company_id, to_date, kind, fifo=fifo, basis="eway")
    months, d = [], from_date.replace(day=1)
    while d <= to_date:
        months.append(d)
        d = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
    keys = ["opening"] + [mo.strftime("%Y-%m") for mo in months] + ["later"]
    parties: dict[str, dict] = {}
    bills = []
    totals = dict.fromkeys(keys, ZERO)
    for b in r["bills"]:
        start = date.fromisoformat(b["eway_bill_date"]) if b.get("eway_bill_date") else date.fromisoformat(b["date"])
        col = "opening" if start < from_date else "later" if start > to_date else start.strftime("%Y-%m")
        pending = Decimal(b["pending"])
        p = parties.setdefault(b["ledger_id"], {"party": b["party"], "ledger_id": b["ledger_id"], "state": b["state"],
                                               "by": dict.fromkeys(keys, ZERO), "bills": 0})
        p["by"][col] += pending
        p["bills"] += 1
        totals[col] += pending
        bills.append({"party": b["party"], "ledger_id": b["ledger_id"], "voucher_id": b["voucher_id"], "bill": b["bill"],
                      "bill_date": b["date"], "eway_bill_no": b.get("eway_bill_no"),
                      "eway_bill_date": b.get("eway_bill_date"), "due_from": str(start), "column": col,
                      "due_date": b["due_date"], "pending": b["pending"], "overdue_days": b["overdue_days"]})
    labels = {"opening": "Opening", "later": "E-way bill after period",
              **{mo.strftime("%Y-%m"): mo.strftime("%b %Y") for mo in months}}
    if not totals["later"]:
        keys.remove("later")
    columns = [{"key": k, "label": labels[k]} for k in keys]
    rows = []
    out_parties = []
    for p in sorted(parties.values(), key=lambda x: x["party"].casefold()):
        closing = sum(p["by"].values(), ZERO)
        if not closing and not any(p["by"].values()):
            continue
        out_parties.append({**p, "by": {k: m(p["by"][k]) for k in keys}, "closing": m(closing)})
        rows.append({"party": p["party"], "state": p["state"], **{labels[k]: m(p["by"][k]) for k in keys},
                     "Closing": m(closing)})
    return {"from": str(from_date), "to": str(to_date), "kind": kind, "fifo": fifo, "columns": columns,
            "parties": out_parties, "bills": bills, "rows": rows,
            "totals": {k: m(totals[k]) for k in keys}, "closing": m(sum(totals.values(), ZERO))}


def _fifo_adjust(items: list[dict], unadjusted: list[dict]) -> None:
    """Set each party's On Account amounts (payments, receipts, journals not adjusted against a bill) off
    against that party's oldest open amounts of the other side, first in first out. What cannot be set off
    is added to items as an "On Account" line. items' amounts are reduced in place; "adjusted" records by how
    much (in the books' sign of the bill)."""
    by_party: dict[uuid.UUID, list[dict]] = defaultdict(list)
    for b in items:
        by_party[b["lid"]].append(b)
    for u in sorted(unadjusted, key=lambda u: u["date"]):
        if u["amount"] == ZERO:
            continue
        open_ = by_party[u["lid"]]
        left = u["amount"]
        for b in sorted(open_, key=lambda b: b["date"]):     # oldest first
            if left == ZERO:
                break
            if b["amount"] == ZERO or (b["amount"] > 0) == (left > 0):
                continue
            take = min(abs(left), abs(b["amount"]))
            step = take if b["amount"] > 0 else -take
            b["amount"] -= step
            b["adjusted"] += step
            left += step
        if left != ZERO:
            rest = {**u, "amount": left, "bill": u.get("bill") or "On Account", "due": None, "adjusted": ZERO,
                    "opening": u["amount"]}
            open_.append(rest)                # a later opposite amount can still be set off against it
            items.append(rest)
    # Then Dr against Cr: whatever a party still has on both sides (an advance, a receipt or credit note
    # against a bill that is not open, an opening advance) clears its oldest amounts of the other side, so
    # each party shows only what is really pending, oldest settled first.
    for open_ in by_party.values():
        while True:
            dr = sorted((b for b in open_ if b["amount"] > 0), key=lambda b: b["date"])
            cr = sorted((b for b in open_ if b["amount"] < 0), key=lambda b: b["date"])
            if not dr or not cr:
                break
            d, c = dr[0], cr[0]                        # the oldest on each side
            take = min(d["amount"], -c["amount"])
            d["amount"] -= take
            d["adjusted"] += take
            c["amount"] += take
            c["adjusted"] -= take


def receipt_fifo(db: Session, company_id: uuid.UUID, from_date: date, to_date: date, kind: str = "receivable", *,
                 ledger_id: uuid.UUID | None = None, include: str = "receipts") -> dict:
    """Receipt analysis by FIFO: each amount received in the period, and the bills it paid.

    The party's amounts are taken in date order, ignoring the bill references made in Tally: every credit
    (receipt, credit note, journal) pays the oldest open debit (opening bill, sales invoice, debit note) first.
    A credit before its bill is an advance: the next bill takes it (its days are then negative). What is not
    set off by the end of the period stays an advance / on account.

    Rows: one per receipt and bill it paid: bill date and amount, amount adjusted, days from the bill (and
    from its due date) to the receipt. include: "receipts" (Receipt vouchers) or "all" (also credit notes,
    journals and other credits).

    Proforma invoices (and quotations, estimates) are memos, not bills: they are left out altogether.

    bills: the same set-off seen bill by bill: each bill of the period (and each older bill paid in the period
    or still open at its end) with every receipt or credit that paid it, what is pending, and in how many days
    it was paid. All credits count there (a credit note pays a bill as much as a receipt). Bills listed: the
    sales invoices of every sales voucher type, and the opening bills; other debits (journals, debit notes)
    still take their turn in the set-off, but are not listed."""
    from app.reports.analysis import MEMO_TYPE
    sign = 1 if kind == "receivable" else -1
    root_name = "Sundry Debtors" if kind == "receivable" else "Sundry Creditors"
    groups = _groups(db, company_id)
    wanted = {gid for gid, g in groups.items() if root_name in g["path"]}
    q = select(Ledger).where(Ledger.company_id == company_id, Ledger.group_id.in_(wanted))
    if ledger_id:
        q = q.where(Ledger.id == ledger_id)
    ledgers = {led.id: led for led in db.scalars(q)}
    company = db.get(Company, company_id)
    opening_day = company.books_from - timedelta(days=1)

    events: dict[uuid.UUID, list[dict]] = defaultdict(list)
    for lid, led in ledgers.items():          # opening bills, then the rest of the opening balance
        in_bills = ZERO
        for ob in led.opening_bills or []:
            amount = Decimal(ob["amount"])
            in_bills += amount
            events[lid].append({"date": date.fromisoformat(ob["date"]) if ob.get("date") else opening_day,
                                "no": ob["name"], "type": "Opening bill", "base": "Opening", "voucher_id": None,
                                "amount": amount * sign,
                                "due": date.fromisoformat(ob["due_date"]) if ob.get("due_date") else None})
        if (rest := (led.opening_balance or ZERO) - in_bills) != ZERO:
            events[lid].append({"date": opening_day, "no": "Opening balance", "type": "Opening balance",
                                "base": "Opening", "voucher_id": None, "amount": rest * sign, "due": None})
    if ledgers:
        stmt = (select(VoucherEntry.ledger_id, Voucher.id, Voucher.voucher_date, Voucher.voucher_number,
                       VoucherType.name, VoucherType.base_type, func.sum(VoucherEntry.amount))
                .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
                .join(VoucherType, VoucherType.id == Voucher.voucher_type_id)
                .where(Voucher.company_id == company_id, Voucher.status == POSTED, Voucher.voucher_date <= to_date,
                       VoucherType.affects_accounts.is_(True), VoucherEntry.ledger_id.in_(ledgers.keys()))
                .group_by(VoucherEntry.ledger_id, Voucher.id, Voucher.voucher_date, Voucher.voucher_number,
                          VoucherType.name, VoucherType.base_type))
        rows = db.execute(stmt).all()
        # the bill name and due date Tally gave a bill (New Ref), by the bill's voucher
        refs = {(vid, lid): (name, due) for vid, lid, name, due in db.execute(
            select(Voucher.id, VoucherEntry.ledger_id, func.min(BillAllocation.name), func.min(BillAllocation.due_date))
            .join(VoucherEntry, VoucherEntry.id == BillAllocation.entry_id)
            .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
            .where(Voucher.company_id == company_id, Voucher.voucher_date <= to_date,
                   VoucherEntry.ledger_id.in_(ledgers.keys()), BillAllocation.ref_type.in_(("New Ref", "Advance")))
            .group_by(Voucher.id, VoucherEntry.ledger_id))}
        for lid, vid, vdate, no, tname, base, amount in rows:
            if amount and not MEMO_TYPE.search(tname or ""):
                ref, due = refs.get((vid, lid), (None, None))
                events[lid].append({"date": vdate, "no": ref or no or "", "voucher_no": no or "", "type": tname,
                                    "base": base, "voucher_id": vid, "amount": amount * sign, "due": due})

    out, parties, bill_rows, bill_parties = [], [], [], []
    btot = {"bills": 0, "times": 0, "amount": ZERO, "before": ZERO, "in_period": ZERO, "pending": ZERO, "weighted": ZERO,
            "settled": ZERO}
    tot = {"received": ZERO, "adjusted": ZERO, "advance": ZERO, "weighted": ZERO, "weighted_due": ZERO}
    for lid, evs in events.items():
        led = ledgers[lid]
        # same day: the bill first, so a receipt of the invoice's own day pays it
        evs.sort(key=lambda e: (e["date"], 0 if e["amount"] > 0 else 1, e["no"]))
        open_bills: list[dict] = []           # debits not yet paid, oldest first
        open_credits: list[dict] = []         # credits not yet used (advances), oldest first
        credits: list[dict] = []
        all_bills: list[dict] = []
        for e in evs:
            if e["amount"] > 0:               # a bill
                bill = {**e, "left": e["amount"], "paid": [],
                        "due": e["due"] or (e["date"] + timedelta(days=led.credit_days or 0))}
                all_bills.append(bill)
                while bill["left"] > 0 and open_credits:
                    c = open_credits[0]
                    take = min(bill["left"], c["left"])
                    c["allocs"].append((bill, take))
                    bill["paid"].append((c, take))
                    c["left"] -= take
                    bill["left"] -= take
                    if c["left"] == 0:
                        open_credits.pop(0)
                if bill["left"] > 0:
                    open_bills.append(bill)
            else:                             # a receipt / credit
                c = {**e, "amount": -e["amount"], "left": -e["amount"], "allocs": []}
                credits.append(c)
                while c["left"] > 0 and open_bills:
                    bill = open_bills[0]
                    take = min(bill["left"], c["left"])
                    c["allocs"].append((bill, take))
                    bill["paid"].append((c, take))
                    c["left"] -= take
                    bill["left"] -= take
                    if bill["left"] == 0:
                        open_bills.pop(0)
                if c["left"] > 0:
                    open_credits.append(c)
        p = {"party": led.name, "ledger_id": str(lid), "receipts": 0, "received": ZERO, "adjusted": ZERO,
             "advance": ZERO, "weighted": ZERO, "weighted_due": ZERO}
        for c in credits:
            if not (from_date <= c["date"] <= to_date) or c["base"] == "Opening":
                continue
            if include != "all" and c["base"] != ("Receipt" if kind == "receivable" else "Payment"):
                continue
            p["receipts"] += 1
            p["received"] += c["amount"]
            base = {"party": led.name, "ledger_id": str(lid), "receipt_voucher_id": str(c["voucher_id"]),
                    "receipt_date": str(c["date"]), "receipt_no": c.get("voucher_no") or c["no"], "receipt_type": c["type"],
                    "receipt_amount": m(c["amount"])}
            for bill, take in c["allocs"]:
                days = (c["date"] - bill["date"]).days
                late = (c["date"] - bill["due"]).days
                p["adjusted"] += take
                p["weighted"] += take * days
                p["weighted_due"] += take * late
                out.append({**base, "bill": bill["no"], "bill_type": bill["type"],
                            "bill_voucher_id": str(bill["voucher_id"] or ""), "bill_date": str(bill["date"]),
                            "bill_amount": m(bill["amount"]), "due_date": str(bill["due"]), "adjusted": m(take),
                            "days": days, "days_after_due": late})
            if c["left"] > 0:
                p["advance"] += c["left"]
                out.append({**base, "bill": "Advance / on account", "bill_type": None, "bill_voucher_id": "",
                            "bill_date": None, "bill_amount": None, "due_date": None, "adjusted": m(c["left"]),
                            "days": None, "days_after_due": None})
        if p["receipts"]:
            for k in ("received", "adjusted", "advance", "weighted", "weighted_due"):
                tot[k] += p[k]
            parties.append(p)
        bp = {"party": led.name, "ledger_id": str(lid), "bills": 0, "times": 0, "amount": ZERO, "before": ZERO,
              "in_period": ZERO, "pending": ZERO, "weighted": ZERO, "settled": ZERO}
        for bill in all_bills:
            before = sum((t for c, t in bill["paid"] if c["date"] < from_date), ZERO)
            in_period = sum((t for c, t in bill["paid"] if c["date"] >= from_date), ZERO)
            if bill["base"] not in ("Sales", "Opening"):
                continue                      # only sales invoices (and opening bills) are listed
            if not (from_date <= bill["date"] <= to_date or in_period or bill["left"] > 0):
                continue
            paid_on = max(c["date"] for c, _ in bill["paid"]) if bill["paid"] and bill["left"] == 0 else None
            settlements = [{"date": str(c["date"]), "voucher_id": str(c["voucher_id"] or ""), "type": c["type"],
                            "no": c.get("voucher_no") or c["no"], "amount": m(t), "days": (c["date"] - bill["date"]).days,
                            "days_after_due": (c["date"] - bill["due"]).days} for c, t in bill["paid"]]
            for c, t in bill["paid"]:
                bp["weighted"] += t * (c["date"] - bill["date"]).days
                bp["settled"] += t
            bp["bills"] += 1
            bp["times"] += len(settlements)
            bp["amount"] += bill["amount"]
            bp["before"] += before
            bp["in_period"] += in_period
            bp["pending"] += bill["left"]
            bill_rows.append({
                "party": led.name, "ledger_id": str(lid), "bill": bill["no"], "bill_type": bill["type"],
                "bill_voucher_id": str(bill["voucher_id"] or ""), "bill_date": str(bill["date"]),
                "due_date": str(bill["due"]), "bill_amount": m(bill["amount"]), "received_before": m(before),
                "received_in_period": m(in_period), "received": m(before + in_period), "times_received": len(settlements),
                "pending": m(bill["left"]),
                "status": "Paid" if bill["left"] == 0 else "Unpaid" if not bill["paid"] else "Part paid",
                "paid_on": str(paid_on) if paid_on else None,
                "days_to_pay": (paid_on - bill["date"]).days if paid_on else None,
                "overdue_days": max(0, (to_date - bill["due"]).days) if bill["left"] > 0 else None,
                "settlements": settlements})
        if bp["bills"]:
            for k in ("bills", "times", "amount", "before", "in_period", "pending", "weighted", "settled"):
                btot[k] += bp[k]
            bill_parties.append(bp)

    def avg(w, a):
        return round(float(w / a), 1) if a else None
    parties.sort(key=lambda p: p["party"].casefold())
    out.sort(key=lambda r: (r["party"].casefold(), r["receipt_date"], r["receipt_no"], r["bill_date"] or "9999"))
    bill_rows.sort(key=lambda b: (b["party"].casefold(), b["bill_date"], b["bill"]))
    bill_parties.sort(key=lambda p: p["party"].casefold())

    def bsum(p):
        return {"bills": p["bills"], "times_received": p["times"], "bill_amount": m(p["amount"]),
                "received": m(p["before"] + p["in_period"]), "received_before": m(p["before"]),
                "received_in_period": m(p["in_period"]), "pending": m(p["pending"]),
                "avg_days": avg(p["weighted"], p["settled"])}
    return {"from": str(from_date), "to": str(to_date), "kind": kind, "include": include, "rows": out,
            "bills": bill_rows,
            "bill_parties": [{"party": p["party"], "ledger_id": p["ledger_id"], **bsum(p)} for p in bill_parties],
            "bill_total": bsum(btot),
            "parties": [{"party": p["party"], "ledger_id": p["ledger_id"], "receipts": p["receipts"],
                         "received": m(p["received"]), "adjusted": m(p["adjusted"]), "advance": m(p["advance"]),
                         "avg_days": avg(p["weighted"], p["adjusted"]),
                         "avg_days_after_due": avg(p["weighted_due"], p["adjusted"])} for p in parties],
            "total": {"received": m(tot["received"]), "adjusted": m(tot["adjusted"]), "advance": m(tot["advance"]),
                      "avg_days": avg(tot["weighted"], tot["adjusted"]),
                      "avg_days_after_due": avg(tot["weighted_due"], tot["adjusted"])}}


RECEIVED_BY = {"Receipt": "receipt", "Credit Note": "credit_note", "Journal": "journal"}


def party_bills(db: Session, company_id: uuid.UUID, from_date: date, to_date: date, kind: str = "receivable", *,
                ledger_id: uuid.UUID | None = None, mode: str = "outstanding") -> dict:
    """Party-wise outstanding, bill by bill: bill no., date, amount, every amount received against it, the
    received total split (against the bill's reference / by FIFO; receipts / credit notes / journals / other)
    and the balance.

    A receipt (or credit note, journal) adjusted in Tally against a bill reference pays that bill. Amounts with
    no reference (On Account, no bill-wise details, a reference to no known bill, the rest of the opening balance)
    pay the party's oldest open bills first (FIFO); what they cannot pay is an advance / on account. An amount
    received beyond a bill's own amount is carried to the next oldest bills the same way.
    Proforma invoices, quotations and estimates are memos: left out.

    mode "outstanding": bills with a balance on to_date (and advances). mode "all": bill-wise received analysis,
    also the bills fully received: those dated in the period, older ones received in it, and every open one."""
    from app.reports.analysis import MEMO_TYPE
    sign = 1 if kind == "receivable" else -1
    root_name = "Sundry Debtors" if kind == "receivable" else "Sundry Creditors"
    groups = _groups(db, company_id)
    wanted = {gid for gid, g in groups.items() if root_name in g["path"]}
    q = select(Ledger).where(Ledger.company_id == company_id, Ledger.group_id.in_(wanted))
    if ledger_id:
        q = q.where(Ledger.id == ledger_id)
    ledgers = {led.id: led for led in db.scalars(q)}
    memo = {t.id for t in db.scalars(select(VoucherType).where(VoucherType.company_id == company_id))
            if MEMO_TYPE.search(t.name or "")}
    company = db.get(Company, company_id)
    opening_day = company.books_from - timedelta(days=1)

    bills: dict[tuple, dict] = {}
    adv_refs: dict[tuple, dict] = {}          # advances (and credits) received under a reference of their own
    refs: list[dict] = []                     # amounts adjusted against a bill reference
    loose: list[dict] = []                    # amounts with no reference: set off by FIFO

    def new_bill(lid, name, day, due, src, no_ref=False):
        return {"lid": lid, "bill": name, "date": day, "due": due, "voucher_id": src.get("voucher_id"),
                "voucher_type": src.get("type"), "voucher_no": src.get("no"), "amount": ZERO, "no_ref": no_ref,
                "settlements": []}

    if ledgers:
        base_q = (select(VoucherEntry.id, VoucherEntry.ledger_id, VoucherEntry.amount, Voucher.id, Voucher.voucher_date,
                         Voucher.voucher_number, VoucherType.name, VoucherType.base_type)
                  .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
                  .join(VoucherType, VoucherType.id == Voucher.voucher_type_id)
                  .where(Voucher.company_id == company_id, Voucher.status == POSTED, Voucher.voucher_date <= to_date,
                         VoucherType.affects_accounts.is_(True), VoucherEntry.ledger_id.in_(ledgers.keys()),
                         VoucherType.id.not_in(memo) if memo else true()))
        entries = {eid: {"lid": lid, "amount": amt, "voucher_id": vid, "date": vd, "no": vno or "", "type": tn,
                         "base": bt} for eid, lid, amt, vid, vd, vno, tn, bt in db.execute(base_q)}
        allocated: dict[uuid.UUID, Decimal] = defaultdict(lambda: ZERO)
        alloc_q = (select(BillAllocation.entry_id, BillAllocation.name, BillAllocation.ref_type, BillAllocation.amount,
                          BillAllocation.due_date)
                   .join(VoucherEntry, VoucherEntry.id == BillAllocation.entry_id)
                   .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
                   .where(Voucher.company_id == company_id, Voucher.voucher_date <= to_date,
                          VoucherEntry.ledger_id.in_(ledgers.keys())))
        for eid, name, ref_type, amount, due in db.execute(alloc_q):
            e = entries.get(eid)
            if e is None:                     # a memo or unposted voucher
                continue
            allocated[eid] += amount
            signed = amount * sign
            if ref_type in ("New Ref", "Advance") and name and signed > 0:
                b = bills.setdefault((e["lid"], name), new_bill(e["lid"], name, e["date"], due, e))
                b["amount"] += signed
                if e["date"] < b["date"]:
                    b.update(date=e["date"], due=due or b["due"], voucher_id=e["voucher_id"],
                             voucher_type=e["type"], voucher_no=e["no"])
            elif ref_type in ("New Ref", "Advance") and name and signed < 0:
                # an advance under its own reference: the bill adjusted later against it (Agst Ref) uses it
                a = adv_refs.setdefault((e["lid"], name), {**e, "amount": ZERO, "left": ZERO, "ref": name})
                a["amount"] += signed
                a["left"] -= signed
            elif ref_type == "Agst Ref" and name:
                refs.append({**e, "name": name, "amount": signed})
            else:                             # On Account, a credit raised as a new reference
                loose.append({**e, "amount": signed})
        for eid, e in entries.items():        # no bill-wise details, or only partly allocated
            if (rest := e["amount"] - allocated.get(eid, ZERO)) != ZERO:
                loose.append({**e, "amount": rest * sign})
    for lid, led in ledgers.items():          # opening bills, and the rest of the opening balance
        in_bills = ZERO
        for ob in led.opening_bills or []:
            amount = Decimal(ob["amount"])
            in_bills += amount
            day = date.fromisoformat(ob["date"]) if ob.get("date") else opening_day
            src = {"type": "Opening bill", "no": ob["name"]}
            if amount * sign > 0:
                b = bills.setdefault((lid, ob["name"]), new_bill(lid, ob["name"], day, None, src))
                b["amount"] += amount * sign
                b.update(date=day, voucher_id=None, voucher_type="Opening bill", voucher_no=ob["name"],
                         due=date.fromisoformat(ob["due_date"]) if ob.get("due_date") else None)
            else:
                loose.append({"lid": lid, "amount": amount * sign, "voucher_id": None, "date": day,
                              "no": ob["name"], "type": "Opening advance", "base": "Opening"})
        if (rest := (led.opening_balance or ZERO) - in_bills) != ZERO:
            loose.append({"lid": lid, "amount": rest * sign, "voucher_id": None, "date": opening_day,
                          "no": "Opening balance", "type": "Opening balance", "base": "Opening"})

    def settle(b, src, amount, how):
        b["settlements"].append({"date": src["date"], "voucher_id": src.get("voucher_id"), "type": src["type"],
                                 "no": src.get("no") or "", "base": src.get("base"), "amount": amount, "how": how})

    # 1. against the bill's own reference
    for r in sorted(refs, key=lambda r: r["date"]):
        b = bills.get((r["lid"], r["name"]))
        a = adv_refs.get((r["lid"], r["name"]))
        if b is not None:
            settle(b, r, -r["amount"], "Against reference")
        elif a is not None and r["amount"] > 0:
            # a bill adjusted against an advance's reference: the bill (named by its voucher number) is paid
            # by that advance, as far as it goes
            bill = bills.setdefault((r["lid"], f"\0{r['voucher_id']}:{r['no']}"),
                                    new_bill(r["lid"], r["no"] or r["name"], r["date"], None, r))
            bill["amount"] += r["amount"]
            take = min(a["left"], r["amount"])
            if take > 0:
                settle(bill, {**a, "no": a["no"] or a["ref"]}, take, f"Advance against reference {a['ref']}")
                a["left"] -= take
        else:                                 # the bill is not in the books (or a memo): FIFO
            loose.append(r)
    # amounts without a bill reference that the party owes: bills of their own (named by the voucher number)
    for x in loose:
        if x["amount"] > 0:
            name = x["no"] or "On Account"
            b = bills.setdefault((x["lid"], f"\0{x['voucher_id']}:{name}"),
                                 new_bill(x["lid"], name, x["date"], None, x, no_ref=True))
            b["amount"] += x["amount"]
    credits = [{**x, "left": -x["amount"]} for x in loose if x["amount"] < 0]
    credits += [a for a in adv_refs.values() if a["left"] > 0]       # advances not (fully) adjusted: FIFO
    # received beyond a bill's amount: carried to the next bills
    for b in bills.values():
        over = sum((s["amount"] for s in b["settlements"]), ZERO) - b["amount"]
        if over > 0 and b["settlements"]:
            last = b["settlements"][-1]
            settle(b, {**last, "type": "Excess carried to other bills", "no": "", "voucher_id": None}, -over,
                   "Carried forward")
            credits.append({**last, "lid": b["lid"], "left": over, "type": last["type"],
                            "no": f"{last['no']} (excess on bill {b['bill']})"})
    # 2. without a reference: the oldest open bills first
    by_party: dict[uuid.UUID, list[dict]] = defaultdict(list)
    for b in bills.values():
        b["left"] = b["amount"] - sum((s["amount"] for s in b["settlements"]), ZERO)
        by_party[b["lid"]].append(b)
    for lst in by_party.values():
        lst.sort(key=lambda b: (b["date"], b["bill"]))
    advances = []
    for c in sorted(credits, key=lambda c: c["date"]):
        for b in by_party[c["lid"]]:
            if c["left"] <= 0:
                break
            if b["left"] <= 0:
                continue
            take = min(c["left"], b["left"])
            settle(b, c, take, "FIFO (no reference)")
            b["left"] -= take
            c["left"] -= take
        if c["left"] > 0:
            advances.append(c)

    # The parties' books: balance before the period (opening outstanding), billed and received in it, closing.
    book = defaultdict(lambda: {"opening": ZERO, "billed": ZERO, "received": ZERO})
    for lid, led in ledgers.items():
        book[lid]["opening"] += (led.opening_balance or ZERO) * sign
    for e in (entries.values() if ledgers else ()):
        amt = e["amount"] * sign
        if e["date"] < from_date:
            book[e["lid"]]["opening"] += amt
        elif amt > 0:
            book[e["lid"]]["billed"] += amt
        else:
            book[e["lid"]]["received"] -= amt

    def when(sv, b):                          # an advance counts from the day of the bill it paid
        return max(sv["date"], b["date"])

    def keep(b):
        received_in = any(from_date <= when(sv, b) <= to_date for sv in b["settlements"])
        if mode == "outstanding":
            return b["left"] != 0
        return b["left"] != 0 or from_date <= b["date"] <= to_date or received_in

    KEYS = ("bill_amount", "billed", "opening", "against_ref", "fifo", "receipt", "credit_note", "journal", "other",
            "received", "balance")
    rows, parties = [], {}
    total = dict.fromkeys(KEYS, ZERO)
    total.update(bills=0, times=0)
    for b in sorted(bills.values(), key=lambda b: (ledgers[b["lid"]].name.casefold(), b["date"], b["bill"])):
        if not keep(b):
            continue
        led = ledgers[b["lid"]]
        due = b["due"] or (b["date"] + timedelta(days=led.credit_days or 0))
        previous = b["date"] < from_date
        before = sum((sv["amount"] for sv in b["settlements"] if when(sv, b) < from_date), ZERO)
        in_period = [sv for sv in b["settlements"] if when(sv, b) >= from_date]
        split = dict.fromkeys(("against_ref", "fifo", "receipt", "credit_note", "journal", "other"), ZERO)
        for sv in in_period:
            split["fifo" if sv["how"].startswith("FIFO") else "against_ref"] += sv["amount"]
            split[RECEIVED_BY.get(sv["base"], "other")] += sv["amount"]
        received = sum((sv["amount"] for sv in in_period), ZERO)
        real = [sv for sv in in_period if sv["how"] != "Carried forward"]
        everything = [sv for sv in b["settlements"] if sv["how"] != "Carried forward"]
        opening = b["amount"] - before if previous else ZERO
        row = {"party": led.name, "ledger_id": str(b["lid"]), "bill": b["bill"], "no_reference": b["no_ref"],
               "voucher_id": str(b["voucher_id"] or ""), "voucher_type": b["voucher_type"],
               "voucher_no": b["voucher_no"], "bill_date": str(b["date"]), "due_date": str(due),
               "credit_days": (due - b["date"]).days, "previous": previous,
               "bill_amount": m(b["amount"]), "received_before": m(before), "opening": m(opening),
               **{k: m(v) for k, v in split.items()}, "received": m(received),
               "times_received": len(real), "balance": m(b["left"]),
               "status": "Received" if b["left"] == 0 else "Not received" if not everything else "Part received",
               "overdue_days": max(0, (to_date - due).days) if b["left"] > 0 else None,
               "settlements": [{**sv, "date": str(sv["date"]), "voucher_id": str(sv["voucher_id"] or ""),
                                "amount": m(sv["amount"]), "before_period": when(sv, b) < from_date}
                               for sv in b["settlements"]]}
        rows.append(row)
        p = parties.setdefault(b["lid"], {"party": led.name, "ledger_id": str(b["lid"]), "bills": 0, "times": 0,
                                          **dict.fromkeys(KEYS, ZERO)})
        vals = {"bill_amount": b["amount"], "billed": ZERO if previous else b["amount"], "opening": opening,
                **split, "received": received, "balance": b["left"]}
        for d in (p, total):
            d["bills"] += 1
            d["times"] += len(real)
            for k in KEYS:
                d[k] += vals[k]
    adv_rows = []
    for c in advances:
        led = ledgers[c["lid"]]
        adv_rows.append({"party": led.name, "ledger_id": str(c["lid"]), "date": str(c["date"]), "type": c["type"],
                         "no": c.get("no") or "", "voucher_id": str(c.get("voucher_id") or ""),
                         "amount": m(c["left"])})
        p = parties.setdefault(c["lid"], {"party": led.name, "ledger_id": str(c["lid"]), "bills": 0, "times": 0,
                                          **dict.fromkeys(KEYS, ZERO)})
        p["advance"] = p.get("advance", ZERO) + c["left"]
        total["advance"] = total.get("advance", ZERO) + c["left"]
    # a party with an opening outstanding or a movement in the period is listed, also when nothing is open now
    for lid, bk in book.items():
        if lid not in parties and any(bk.values()):
            parties[lid] = {"party": ledgers[lid].name, "ledger_id": str(lid), "bills": 0, "times": 0,
                            **dict.fromkeys(KEYS, ZERO)}
    btot = {"opening": ZERO, "billed": ZERO, "received": ZERO}
    for lid, bk in book.items():
        if lid in parties:
            for k in btot:
                btot[k] += bk[k]

    def out(d, bk):
        adv = d.get("advance", ZERO)
        return {"bills": d["bills"], "times_received": d["times"], **{k: m(d[k]) for k in KEYS},
                "advance": m(adv), "net_balance": m(d["balance"] - adv),
                # the books: opening outstanding (all before the period), billed and received in it, closing
                "opening_outstanding": m(bk["opening"]), "billed_in_period": m(bk["billed"]),
                "received_in_period": m(bk["received"]), "closing_outstanding": m(bk["opening"] + bk["billed"] - bk["received"])}
    return {"from": str(from_date), "to": str(to_date), "kind": kind, "mode": mode, "bills": rows,
            "advances": sorted(adv_rows, key=lambda a: (a["party"].casefold(), a["date"])),
            "parties": [{"party": p["party"], "ledger_id": p["ledger_id"],
                         "credit_days": ledgers[uuid.UUID(p["ledger_id"])].credit_days,
                         **out(p, book[uuid.UUID(p["ledger_id"])])}
                        for p in sorted(parties.values(), key=lambda p: p["party"].casefold())],
            "total": out(total, btot)}


def _is_tax_ledger(ledger, groups: dict) -> bool:
    """GST/TDS ledgers. Tally marks ordinary ledgers with tax type "Others", so that alone means nothing."""
    if ledger.gst_duty_head or (ledger.tax_type and ledger.tax_type != "Others"):
        return True
    g = groups.get(ledger.group_id)
    return bool(g) and any(name == "Duties & Taxes" for name in g["path"])


def register(db: Session, company_id: uuid.UUID, base_type: str, from_date: date, to_date: date,
             items: bool = False) -> dict:
    """Like Tally's Sales/Purchase Register: each voucher at its invoice value (the party's amount), with its
    GST. Proforma invoices, quotations and estimates are memos there, so they are left out here too."""
    from app.reports.analysis import MEMO_TYPE
    stmt = (select(Voucher).join(VoucherType)
            .where(Voucher.company_id == company_id, Voucher.status == POSTED, VoucherType.base_type == base_type,
                   Voucher.voucher_date.between(from_date, to_date)).order_by(Voucher.voucher_date, Voucher.voucher_number))
    groups = _groups(db, company_id)
    rows, total, tax_total, left_out = [], ZERO, ZERO, defaultdict(int)
    for v in db.scalars(stmt):
        if MEMO_TYPE.search(v.voucher_type.name):
            left_out[v.voucher_type.name] += 1
            continue
        party = [e.amount for e in v.entries if v.party_ledger_id and e.ledger_id == v.party_ledger_id]
        amount = abs(sum(party, ZERO)) if party else sum((e.amount for e in v.entries if e.amount > 0), ZERO)
        tax = sum((abs(e.amount) for e in v.entries if _is_tax_ledger(e.ledger, groups)), ZERO)
        total += amount
        tax_total += tax
        row = {"id": str(v.id), "date": str(v.voucher_date), "voucher_number": v.voucher_number,
               "voucher_type": v.voucher_type.name, "reference_no": v.reference_no,
               "reference_date": str(v.reference_date) if v.reference_date else None,
               "party": v.party_ledger.name if v.party_ledger else None,
               "gstin": v.party_ledger.gstin if v.party_ledger else None,
               "taxable_value": m(amount - tax), "tax": m(tax), "amount": m(amount)}
        if items:      # Expand item-wise: each stock line of the voucher
            row["items"] = [{"item": ln.stock_item.name, "quantity": _qty_text(abs(ln.quantity)), "unit": ln.unit,
                             "alt_quantity": _qty_text(abs(ln.alt_quantity)) if ln.alt_quantity is not None and ln.alt_unit else None,
                             "alt_unit": ln.alt_unit if ln.alt_quantity is not None else None,
                             "rate": _qty_text(ln.rate), "amount": m(abs(ln.amount)), "godown": ln.godown}
                            for ln in v.inventory_lines]
        rows.append(row)
    out = {"base_type": base_type, "from": str(from_date), "to": str(to_date), "vouchers": rows, "total": m(total),
           "tax_total": m(tax_total), "taxable_total": m(total - tax_total), "not_included": [{"voucher_type": k, "vouchers": n} for k, n in sorted(left_out.items())]}
    if items:      # flat, for CSV / Excel: a row per item (a voucher without items: one row)
        heads = ("date", "voucher_type", "voucher_number", "reference_no", "reference_date", "party", "gstin")
        out["rows"] = [{**{k: r[k] for k in heads},
                        "item": i["item"] if i else None, "quantity": i["quantity"] if i else None,
                        "unit": i["unit"] if i else None, "alt_quantity": i["alt_quantity"] if i else None,
                        "alt_unit": i["alt_unit"] if i else None, "rate": i["rate"] if i else None,
                        "item_amount": i["amount"] if i else None,
                        "taxable_value": r["taxable_value"] if n == 0 else None, "tax": r["tax"] if n == 0 else None,
                        "invoice_amount": r["amount"] if n == 0 else None}
                       for r in rows for n, i in enumerate(r["items"] or [None])]
    return out


def _qty_text(x: Decimal) -> str:
    return format(x.normalize(), "f") if x else "0"