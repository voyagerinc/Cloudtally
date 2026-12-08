"""Sales and purchase analysis, FIFO costing, and raw-material cost of sales from production vouchers."""
import bisect
import re
import uuid
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import false, or_, select
from sqlalchemy.orm import Session, aliased

from app.models import Ledger, StockGroup, StockItem, Voucher, VoucherEntry, VoucherInventoryLine, VoucherType
from app.services.canonical import m

ZERO = Decimal("0")
POSTED = "posted"
BY = ("party", "date", "month", "item", "category", "stock_group", "voucher")
SIDES = {"sales": ("Sales", "Credit Note"), "purchase": ("Purchase", "Debit Note")}
# Shown but not counted by default: Tally keeps these as memos, not as sales or purchases.
# memos, not sales: proforma (also spelt pro forma / performa) invoices, quotations, estimates
MEMO_TYPE = re.compile(r"pro[\s-]?forma|performa|quotation|estimate", re.I)


def _qty(q: Decimal) -> str:
    """1200, 0.6 or 12.5: plain digits, never 1.2E+3."""
    return format(q.normalize(), "f") if q else "0"


def _inward(line: VoucherInventoryLine) -> bool:
    return line.quantity > 0 if line.quantity != 0 else bool(line.inward)


def _group_names(db: Session, company_id) -> dict:
    return {g.id: g.name for g in db.scalars(select(StockGroup).where(StockGroup.company_id == company_id))}


def _main_groups(db: Session, company_id) -> dict:
    """Each stock group's main group: the one straight under Primary that it sits in (itself when it is one)."""
    groups = {g.id: g for g in db.scalars(select(StockGroup).where(StockGroup.company_id == company_id))}
    out = {}
    for gid in groups:
        top, seen = gid, set()
        while groups[top].parent_id in groups and top not in seen:
            seen.add(top)
            top = groups[top].parent_id
        out[gid] = groups[top].name
    return out


# ------------------------------------------------------------------ raw-material cost from production vouchers

def production_costs(db: Session, company_id: uuid.UUID, to_date: date) -> dict[uuid.UUID, list]:
    """Per finished item, its production up to `to_date`: sorted [(date, quantity, raw material value)].

    A production voucher is a Stock Journal-type voucher that books items in from other items going out
    (Manufacturing Journal, work-order vouchers). Transfers that move the same item in and out are not.
    The components' value is shared among the produced items by their value (Tally's own split); extra
    costs on the voucher (labour, power) are not raw material and are left out."""
    rows = db.execute(
        select(VoucherInventoryLine, Voucher.voucher_date, Voucher.id)
        .join(Voucher, Voucher.id == VoucherInventoryLine.voucher_id).join(VoucherType)
        .where(Voucher.company_id == company_id, Voucher.status == POSTED, VoucherType.base_type == "Stock Journal",
               Voucher.voucher_date <= to_date)).all()
    by_voucher: dict[uuid.UUID, list] = defaultdict(list)
    dates = {}
    for line, vdate, vid in rows:
        by_voucher[vid].append(line)
        dates[vid] = vdate
    out: dict[uuid.UUID, list] = defaultdict(list)
    for vid, lines in by_voucher.items():
        ins = [l for l in lines if _inward(l) and l.quantity > 0]
        outs = [l for l in lines if not _inward(l)]
        in_items = {l.stock_item_id for l in ins}
        out_items = {l.stock_item_id for l in outs}
        components = [l for l in outs if l.stock_item_id not in in_items]
        produced = [l for l in ins if l.stock_item_id not in out_items]
        if not components or not produced:
            continue                                  # a transfer between godowns, not production
        material = sum((l.amount for l in components), ZERO)
        weight = sum((l.amount for l in produced), ZERO)
        qty_total = sum((l.quantity for l in produced), ZERO)
        for l in produced:
            share = (l.amount / weight) if weight else (l.quantity / qty_total)
            out[l.stock_item_id].append((dates[vid], l.quantity, material * share))
    for v in out.values():
        v.sort(key=lambda r: r[0])
    return out


class RawMaterialCost:
    """Weighted-average raw-material cost per unit of an item, from its production up to a date."""

    def __init__(self, production: dict[uuid.UUID, list]):
        self.dates, self.cum_qty, self.cum_val = {}, {}, {}
        for item, rows in production.items():
            q = v = ZERO
            self.dates[item], self.cum_qty[item], self.cum_val[item] = [], [], []
            for d, qty, val in rows:
                q, v = q + qty, v + val
                self.dates[item].append(d)
                self.cum_qty[item].append(q)
                self.cum_val[item].append(v)

    def per_unit(self, item: uuid.UUID, on: date) -> Decimal | None:
        ds = self.dates.get(item)
        if not ds:
            return None
        i = bisect.bisect_right(ds, on) - 1
        if i < 0:
            i = 0          # sold before it was first produced in these books: use its first production
        q = self.cum_qty[item][i]
        return self.cum_val[item][i] / q if q else None


# ------------------------------------------------------------------ sales / purchase analysis

ROUND_OFF = re.compile(r"round", re.I)


def line_taxes(db: Session, company_id: uuid.UUID, rows) -> dict:
    """GST of each item line. A voucher's tax ledgers are shared over what is taxed in it: its item lines
    and other income/charge ledgers such as packing & forwarding, each weighted by its GST rate (charges
    take the highest item rate). A line gets only its own share: the tax on charges belongs to no item, so
    the lines add up to the voucher's tax only when it has no such charges."""
    from app.reports import _groups, _is_tax_ledger
    by_voucher: dict = defaultdict(list)
    for line, v, _base, _vtype, it, _party in rows:
        by_voucher[v.id].append((line, it, v.party_ledger_id))
    if not by_voucher:
        return {}
    groups = _groups(db, company_id)
    ledgers = {l.id: l for l in db.scalars(select(Ledger).where(Ledger.company_id == company_id))}
    tax_ids = {i for i, l in ledgers.items() if _is_tax_ledger(l, groups)}
    round_ids = {i for i, l in ledgers.items() if ROUND_OFF.search(l.name)}
    tax, other = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
    ids = list(by_voucher)
    for n in range(0, len(ids), 5000):
        for vid, lid, amount in db.execute(select(VoucherEntry.voucher_id, VoucherEntry.ledger_id, VoucherEntry.amount)
                                           .where(VoucherEntry.voucher_id.in_(ids[n:n + 5000]))):
            if lid in tax_ids:
                tax[vid] += abs(amount)
            elif lid not in round_ids and lid != by_voucher[vid][0][2]:
                other[vid] += abs(amount)   # the item ledgers (= the item lines) plus charges
    out = {}
    for vid, lines in by_voucher.items():
        if not tax[vid]:
            out.update({line.id: ZERO for line, *_ in lines})
            continue
        items_value = sum((abs(line.amount) for line, *_ in lines), ZERO)
        rates = [Decimal(str(it.gst_rate)) if it.gst_rate else None for _, it, _ in lines]
        top = max((r for r in rates if r), default=Decimal(1))
        weights = [abs(line.amount) * (r or top) for (line, *_), r in zip(lines, rates)]
        charges = max(other[vid] - items_value, ZERO)
        total_w = sum(weights, ZERO) + charges * top
        for (line, *_), w in zip(lines, weights):
            out[line.id] = (tax[vid] * w / total_w) if total_w else ZERO
    return out

def trade_analysis(db: Session, company_id: uuid.UUID, side: str, from_date: date, to_date: date, *,
                   by: str = "party", party: uuid.UUID | None = None, item: uuid.UUID | None = None,
                   category: str | None = None, stock_group: uuid.UUID | None = None,
                   voucher_types: list[str] | None = None, include_returns: bool = True,
                   cost: str | None = None, alt: bool = False) -> dict:
    """Item lines of sales (or purchases) in the period, summed by party, date, month, item, category or
    stock group, or listed per voucher. Returns (credit/debit notes) count negative.

    cost: "rm" adds the raw-material cost from production vouchers, "fifo" the FIFO cost of the goods
    sold, each with the margin."""
    if by not in BY:
        raise ValueError(f"by must be one of {', '.join(BY)}")
    main, ret = SIDES[side]
    bases = (main, ret) if include_returns else (main,)
    types = list(db.scalars(select(VoucherType).where(VoucherType.company_id == company_id,
                                                      VoucherType.base_type.in_((main, ret)))))
    if voucher_types:
        chosen = {t.id for t in types if t.name in set(voucher_types)}
    else:
        chosen = {t.id for t in types if t.base_type in bases and not MEMO_TYPE.search(t.name)}
    party_l = aliased(Ledger)
    rows = db.execute(
        select(VoucherInventoryLine, Voucher, VoucherType.base_type, VoucherType.name, StockItem, party_l.name)
        .join(Voucher, Voucher.id == VoucherInventoryLine.voucher_id)
        .join(VoucherType, VoucherType.id == Voucher.voucher_type_id)
        .join(StockItem, StockItem.id == VoucherInventoryLine.stock_item_id)
        .outerjoin(party_l, party_l.id == Voucher.party_ledger_id)
        .where(Voucher.company_id == company_id, Voucher.status == POSTED, Voucher.voucher_type_id.in_(list(chosen) or [None]),
               Voucher.voucher_date.between(from_date, to_date))
        .order_by(Voucher.voucher_date, Voucher.voucher_number, VoucherInventoryLine.line_no)).all()
    groups = _group_names(db, company_id)
    rm = RawMaterialCost(production_costs(db, company_id, to_date)) if cost == "rm" else None
    fifo = fifo_line_costs(db, company_id, to_date, {line.stock_item_id for line, *_ in rows}) if cost == "fifo" else None
    costed = rm is not None or fifo is not None
    taxes = line_taxes(db, company_id, rows)

    agg: dict = {}
    lines_out = []
    total = {"quantity": ZERO, "value": ZERO, "tax": ZERO, "cost": ZERO, "vouchers": set(), "no_cost": 0}

    def alt_of(line, it):
        """The line's quantity in the alternate unit: as Tally stored it, else by the item's conversion."""
        if line.alt_unit and line.alt_quantity is not None:
            return abs(line.alt_quantity), line.alt_unit
        if it.alternate_unit and it.conversion and it.denominator:
            return abs(line.quantity) * Decimal(it.conversion) / Decimal(it.denominator), it.alternate_unit
        return None, None
    for line, v, base, vtype, it, party_name in rows:
        if party and v.party_ledger_id != party or item and it.id != item or category and (it.category or "") != category \
                or stock_group and it.group_id != stock_group:
            continue
        sign = Decimal(-1) if base == ret else Decimal(1)
        qty, value = abs(line.quantity) * sign, line.amount * sign
        tax = taxes.get(line.id, ZERO) * sign
        if rm is not None:
            unit_cost = rm.per_unit(it.id, v.voucher_date)
            line_cost = unit_cost * abs(line.quantity) * sign if unit_cost is not None else None
        elif fifo is not None:
            raw = fifo.get(line.id)
            line_cost = raw * sign if raw is not None else None
            unit_cost = raw / abs(line.quantity) if raw is not None and line.quantity else None
        else:
            unit_cost = line_cost = None
        key = {"party": (str(v.party_ledger_id), party_name or "(no party)"),
               "date": (str(v.voucher_date), str(v.voucher_date)),
               "month": (v.voucher_date.strftime("%Y-%m"), v.voucher_date.strftime("%b %Y")),
               "item": (str(it.id), it.name),
               "category": (it.category or "", it.category or "(no category)"),
               "stock_group": (str(it.group_id), groups.get(it.group_id, "(no group)")),
               "voucher": (str(v.id), f"{vtype} {v.voucher_number}")}[by]
        row = agg.setdefault(key[0], {"key": key[0], "name": key[1], "quantity": ZERO, "value": ZERO, "tax": ZERO,
                                       "cost": ZERO, "vouchers": set(), "no_cost": 0, "units": set(), "date": str(v.voucher_date),
                                       "party": party_name, "voucher_type": vtype, "voucher_number": v.voucher_number,
                                       "alt_quantity": ZERO, "alt_units": set()})
        if alt:
            aq, au = alt_of(line, it)
            row["alt_units"].add(au)
            if aq is not None:
                row["alt_quantity"] += aq * sign
        for target in (row, total):
            target["quantity"] += qty
            target["value"] += value
            target["tax"] += tax
            target["vouchers"].add(v.id)
            if costed:
                if line_cost is None:
                    target["no_cost"] += 1
                else:
                    target["cost"] += line_cost
        if line.unit:
            row["units"].add(line.unit)
        if by == "voucher":
            lines_out.append({"voucher_id": str(v.id), "date": str(v.voucher_date), "voucher_type": vtype,
                              "voucher_number": v.voucher_number, "party": party_name, "item": it.name,
                              "item_group": groups.get(it.group_id, "(no group)") if it.group_id else None,
                              "category": it.category,
                              "quantity": _qty(qty), "unit": line.unit, "rate": m(line.rate),
                              "value": m(value), "tax": m(tax), **({"cost_per_unit": m(unit_cost) if unit_cost is not None else None,
                                                     "cost": m(line_cost) if line_cost is not None else None,
                                                     "margin": m(value - line_cost) if line_cost is not None else None,
                                                     "margin_pct": m((value - line_cost) / value * 100)
                                                     if line_cost is not None and value else None}
                                                    if costed else {})})

    def out(r):
        res = {"key": r["key"], "name": r["name"], "vouchers": len(r["vouchers"]), "value": m(r["value"]),
               "tax": m(r["tax"]),
               "quantity": _qty(r["quantity"]) if len(r.get("units", ())) <= 1 else None,
               "unit": next(iter(r["units"])) if len(r.get("units", ())) == 1 else None}
        if costed:
            res.update(cost=m(r["cost"]), margin=m(r["value"] - r["cost"]),
                       margin_pct=m(((r["value"] - r["cost"]) / r["value"] * 100) if r["value"] else ZERO),
                       lines_without_cost=r["no_cost"])
        if alt:     # one alternate unit on every line: its quantity; else none (e.g. no alternate unit)
            one = len(r["alt_units"]) == 1 and None not in r["alt_units"]
            res.update(alt_quantity=_qty(r["alt_quantity"]) if one else None,
                       alt_unit=next(iter(r["alt_units"])) if one else None)
        return res

    order = {"date": lambda r: r["key"], "month": lambda r: r["key"], "voucher": lambda r: (r["date"], r["name"])}
    rows_out = sorted(agg.values(), key=order.get(by, lambda r: -abs(r["value"])))
    result = {
        "side": side, "by": by, "from": str(from_date), "to": str(to_date), "include_returns": include_returns,
        "cost": cost,
        "voucher_types": [{"name": t.name, "base_type": t.base_type, "counted": t.id in chosen} for t in types],
        "rows": [out(r) for r in rows_out],
        "total": {"vouchers": len(total["vouchers"]), "value": m(total["value"]), "tax": m(total["tax"]),
                  **({"cost": m(total["cost"]), "margin": m(total["value"] - total["cost"]),
                      "margin_pct": m(((total["value"] - total["cost"]) / total["value"] * 100) if total["value"] else ZERO),
                      "lines_without_cost": total["no_cost"]} if costed else {})},
    }
    if by == "voucher":
        result["lines"] = lines_out
    return result


# ------------------------------------------------------------------ FIFO costing

def _fifo_moves(db: Session, company_id: uuid.UUID, to_date: date, item_ids,
                exclude_voucher: uuid.UUID | None = None) -> dict[uuid.UUID, list]:
    """Stock movements per item up to `to_date`: [(date, line, base type)]. Memo vouchers move no stock."""
    stmt = (select(VoucherInventoryLine, Voucher.voucher_date, VoucherType.base_type, VoucherType.name)
            .join(Voucher, Voucher.id == VoucherInventoryLine.voucher_id).join(VoucherType)
            .where(Voucher.company_id == company_id, Voucher.status == POSTED, VoucherType.affects_stock.is_(True),
                   Voucher.voucher_date <= to_date, VoucherInventoryLine.stock_item_id.in_(list(item_ids) or [None])))
    if exclude_voucher:
        stmt = stmt.where(Voucher.id != exclude_voucher)
    rows = db.execute(stmt).all()
    moves: dict[uuid.UUID, list] = defaultdict(list)
    for line, d, base, vtype in rows:
        if not MEMO_TYPE.search(vtype):
            moves[line.stock_item_id].append((d, line, base))
    return moves


def _run_fifo(it: StockItem, moves: list, from_date: date, monthly: dict | None = None, after: dict | None = None):
    """Walks one item's movements first-in-first-out.

    Returns (opening (qty, value) at from_date, remaining layers, period totals, cost per line id). An issue
    takes the cost of the oldest stock on hand; beyond that (negative stock) the last known rate. A sales
    return comes back at the cost it last went out at, not at its selling price.
    after: filled with {line id: (quantity, value) on hand after that movement}."""
    layers: list[list] = []                    # [quantity, value] oldest first
    if it.opening_qty:
        layers.append([Decimal(it.opening_qty), Decimal(it.opening_value or 0)])
    last_rate = (Decimal(it.opening_value or 0) / Decimal(it.opening_qty)) if it.opening_qty else ZERO
    issue_rate = None                          # cost per unit of the latest issue
    acc = defaultdict(lambda: ZERO)
    line_cost: dict[uuid.UUID, Decimal] = {}
    snap = None
    on_hand = lambda: (sum((q for q, _ in layers), ZERO), sum((v for _, v in layers), ZERO))  # noqa: E731
    if monthly is not None:
        monthly.update(snaps=[], acc=defaultdict(lambda: defaultdict(lambda: ZERO)), i=0)
    month_acc = None

    def add(key, value):
        acc[key] += value
        if month_acc is not None:
            month_acc[key] += value
    # Same day: receipts before issues, so a purchase and its sale on one date do not go negative.
    for d, line, base in sorted(moves, key=lambda x: (x[0], not _inward(x[1]))):
        if snap is None and d >= from_date:
            snap = (sum((q for q, _ in layers), ZERO), sum((v for _, v in layers), ZERO))
        in_period = d >= from_date
        if monthly is not None:
            marks = monthly["marks"]
            while monthly["i"] < len(marks) and d >= marks[monthly["i"]]:
                monthly["snaps"].append(on_hand())
                monthly["i"] += 1
            month_acc = monthly["acc"][d.strftime("%Y-%m")] if in_period else None
        qty, value = abs(line.quantity), line.amount
        if _inward(line):
            if base == "Credit Note" and qty:       # goods returned by a customer
                value = qty * (issue_rate if issue_rate is not None else last_rate)
                line_cost[line.id] = value
                if in_period:
                    add("returned_value", line.amount)
                    add("returned_cost", value)
            if qty:
                layers.append([qty, value])
                if base != "Credit Note":
                    last_rate = value / qty
            elif layers:
                layers[-1][1] += value          # value-only receipt (e.g. freight added to the last lot)
            if in_period:
                add("in_qty", qty)
                add("in_value", value)
            if after is not None:
                after[line.id] = on_hand()
            continue
        cost, need = ZERO, qty
        while need > 0 and layers:
            lq, lv = layers[0]
            take = min(lq, need)
            part = lv * take / lq if lq else ZERO
            cost += part
            layers[0] = [lq - take, lv - part]
            need -= take
            if layers[0][0] <= 0:
                layers.pop(0)
        if need > 0:                            # issued more than on hand
            cost += need * last_rate
            if in_period:
                add("short_qty", need)
        if qty == 0 and value:                  # value-only issue
            cost = value
            if layers:
                layers[-1][1] -= value
        if qty:
            issue_rate = cost / qty
        line_cost[line.id] = cost
        if after is not None:
            after[line.id] = on_hand()
        if in_period:
            add("out_qty", qty)
            add("out_cost", cost)
            if base == "Sales":                 # gross profit is about sales, not issues to production
                add("sold_qty", qty)
                add("sold_value", value)
                add("sold_cost", cost)
    if snap is None:
        snap = (sum((q for q, _ in layers), ZERO), sum((v for _, v in layers), ZERO))
    if monthly is not None:
        while len(monthly["snaps"]) < len(monthly["marks"]):
            monthly["snaps"].append(on_hand())
    return snap, layers, acc, line_cost


def voucher_line_costs(db: Session, v: Voucher) -> list[dict | None]:
    """FIFO cost of each stock line of a voucher, in its line order: what the stock it consumed or issued cost
    (the oldest stock on hand at the voucher's date). None for a line that brings stock in, or a voucher not
    posted (it has moved no stock yet)."""
    lines = list(v.inventory_lines)
    if not lines or v.status != POSTED:
        return [None] * len(lines)
    ids = {ln.stock_item_id for ln in lines}
    moves = _fifo_moves(db, v.company_id, v.voucher_date, ids)
    costs: dict = {}
    for it in db.scalars(select(StockItem).where(StockItem.id.in_(ids))):
        costs.update(_run_fifo(it, moves.get(it.id, []), v.voucher_date)[3])
    out = []
    for ln in lines:
        c, q = costs.get(ln.id), abs(ln.quantity)
        out.append(None if c is None or _inward(ln) else {"cost": m(c), "rate": m(c / q) if q else None})
    # a production (stock / manufacturing journal): what was made costs what was consumed, shared by the value
    # of each item made (product, co-product, scrap), else by quantity: its manufacturing rate at FIFO
    made = [n for n, ln in enumerate(lines) if _inward(ln) and ln.quantity]
    used = [o for n, o in enumerate(out) if o is not None and not _inward(lines[n])]
    if made and used and v.voucher_type.base_type in ("Stock Journal", "Manufacturing Journal"):
        total = sum((Decimal(o["cost"]) for o in used), ZERO)
        weights = [abs(lines[n].amount) for n in made]
        if not sum(weights, ZERO):
            weights = [abs(lines[n].quantity) for n in made]
        whole = sum(weights, ZERO)
        for n, w in zip(made, weights):
            share = total * w / whole if whole else ZERO
            out[n] = {"cost": m(share), "rate": m(share / abs(lines[n].quantity)), "made": True}
    return out


def item_ledger(db: Session, company_id: uuid.UUID, item_id: uuid.UUID, from_date: date, to_date: date) -> dict:
    """One stock item's movements in the period, like Tally's Stock Item Vouchers: opening, each voucher's
    inward and outward quantity and value, and the closing quantity and value after it. Values are first-in-
    first-out: an issue's cost is the oldest stock's, and the closing value is what remains on hand."""
    it = db.get(StockItem, item_id)
    if it is None or it.company_id != company_id:
        raise LookupError("Stock item not found")
    moves = _fifo_moves(db, company_id, to_date, [item_id]).get(item_id, [])
    after: dict = {}
    snap, layers, acc, line_cost = _run_fifo(it, moves, from_date, after=after)
    ordered = sorted(moves, key=lambda x: (x[0], not _inward(x[1])))      # the order FIFO walked them in
    qty = Decimal(it.opening_qty or 0) + sum((ln.quantity for d, ln, _ in ordered if d < from_date), ZERO)
    opening_qty, opening_value = qty, snap[1]
    lines = []
    vouchers = {v.id: v for v in db.scalars(select(Voucher).where(
        Voucher.id.in_([ln.voucher_id for d, ln, _ in ordered if d >= from_date] or [None])))}
    for d, ln, base in ordered:
        if d < from_date:
            continue
        v = vouchers[ln.voucher_id]
        qty += ln.quantity
        inward = _inward(ln)
        party = v.party_ledger.name if v.party_ledger else next((e.ledger.name for e in v.entries), None)
        on_qty, on_value = after.get(ln.id, (ZERO, ZERO))
        lines.append({
            "voucher_id": str(v.id), "date": str(d), "voucher_type": v.voucher_type.name, "voucher_number": v.voucher_number,
            "party": party, "godown": ln.godown, "base_type": base,
            "in_qty": _qty(abs(ln.quantity)) if inward and ln.quantity else None,
            "in_value": m(line_cost.get(ln.id, ln.amount)) if inward else None,
            "out_qty": _qty(abs(ln.quantity)) if not inward and ln.quantity else None,
            "out_value": m(abs(ln.amount)) if not inward else None,          # the voucher's value (e.g. the sale price)
            "out_cost": m(line_cost.get(ln.id, ZERO)) if not inward else None,   # its FIFO cost
            "rate": m(ln.rate), "closing_qty": _qty(qty),
            # the FIFO value of what is on hand; nil while the stock is below zero
            "closing_value": m(on_value) if qty > 0 else m(ZERO)})
        x = lines[-1]
        x["in_rate"] = _per(x["in_value"], x["in_qty"])
        x["out_rate"] = _per(x["out_value"], x["out_qty"])
        x["cost_rate"] = _per(x["out_cost"], x["out_qty"])
        x["closing_rate"] = _per(x["closing_value"], x["closing_qty"])
    close_value = sum((v for _, v in layers), ZERO)
    return {"item": it.name, "item_id": str(it.id), "unit": it.unit, "from": str(from_date), "to": str(to_date),
            "opening_qty": _qty(opening_qty), "opening_value": m(opening_value if opening_qty > 0 else ZERO),
            "in_qty": _qty(acc["in_qty"]), "in_value": m(acc["in_value"]),
            "out_qty": _qty(acc["out_qty"]), "out_cost": m(acc["out_cost"]),
            "closing_qty": _qty(qty), "closing_value": m(close_value if qty > 0 else ZERO),
            "short_qty": _qty(acc["short_qty"]), "lines": lines, "rows": lines,
            "opening_rate": _per(opening_value, opening_qty) if opening_qty > 0 else None,
            "in_rate": _per(acc["in_value"], acc["in_qty"]), "cost_rate": _per(acc["out_cost"], acc["out_qty"]),
            "closing_rate": _per(close_value, qty) if qty > 0 else None}


def _per(value, qty) -> str | None:
    """value / quantity, to the paisa (None without both)."""
    if value in (None, "") or qty in (None, ""):
        return None
    q = Decimal(str(qty))
    return m(Decimal(str(value)) / q) if q else None


def fifo_rates(db: Session, company_id: uuid.UUID, as_of: date, names: list[str],
               exclude_voucher: uuid.UUID | None = None) -> dict[str, dict]:
    """Each item's FIFO closing rate on `as_of` (closing value / closing quantity of the stock on hand),
    the rate a voucher entered that day takes by default. With nothing on hand: the last inward rate
    (basis "last receipt"), else the opening rate; None when the item has never had a value."""
    items = {i.id: i for i in db.scalars(select(StockItem).where(StockItem.company_id == company_id,
                                                               StockItem.name.in_(list(names) or [""])))}
    moves = _fifo_moves(db, company_id, as_of, items, exclude_voucher)
    out = {}
    for iid, it in items.items():
        _snap, layers, _acc, _ = _run_fifo(it, moves.get(iid, []), date.min)
        qty, value = sum((q for q, _ in layers), ZERO), sum((v for _, v in layers), ZERO)
        if qty > 0 and value > 0:
            out[it.name] = {"rate": m(value / qty), "qty": _qty(qty), "value": m(value), "basis": "FIFO closing"}
            continue
        receipts = [line for d, line, base in sorted(moves.get(iid, []), key=lambda x: x[0])
                    if _inward(line) and line.quantity and base != "Credit Note" and line.amount]
        if receipts:
            last = receipts[-1]
            out[it.name] = {"rate": m(last.amount / abs(last.quantity)), "qty": _qty(qty), "value": m(value),
                            "basis": "last receipt (no stock on hand)"}
        elif it.opening_qty and it.opening_value:
            out[it.name] = {"rate": m(Decimal(it.opening_value) / Decimal(it.opening_qty)), "qty": _qty(qty),
                            "value": m(value), "basis": "opening rate (no stock on hand)"}
        else:
            out[it.name] = {"rate": None, "qty": _qty(qty), "value": m(value), "basis": "no rate yet"}
    return out


def fifo_line_costs(db: Session, company_id: uuid.UUID, to_date: date, item_ids) -> dict[uuid.UUID, Decimal]:
    """FIFO cost of each stock line (issues, and sales returns at the cost they went out at)."""
    items = {i.id: i for i in db.scalars(select(StockItem).where(StockItem.company_id == company_id,
                                                               StockItem.id.in_(list(item_ids) or [None])))}
    moves = _fifo_moves(db, company_id, to_date, items)
    costs: dict[uuid.UUID, Decimal] = {}
    for iid, it in items.items():
        costs.update(_run_fifo(it, moves.get(iid, []), date.min)[3])
    return costs


def group_wise(db: Session, company_id: uuid.UUID, side: str, from_date: date, to_date: date, *,
               party: uuid.UUID | None = None, category: str | None = None, stock_group: uuid.UUID | None = None,
               voucher_types: list[str] | None = None, include_returns: bool = True, cost: str | None = "fifo",
               units: bool = False, view: str = "group", item: uuid.UUID | None = None) -> dict:
    """Sales (or purchases) by stock group as a tree, like Tally's group-wise reports: each group holds its
    sub-groups and items, and its figures include everything under it. stock_group keeps that group's
    branch only, sub-groups included."""
    data = trade_analysis(db, company_id, side, from_date, to_date, by="item", party=party, item=item, category=category,
                          voucher_types=voucher_types, include_returns=include_returns, cost=cost, alt=units)
    groups = {g.id: g for g in db.scalars(select(StockGroup).where(StockGroup.company_id == company_id))}
    item_group = dict(db.execute(select(StockItem.id, StockItem.group_id).where(StockItem.company_id == company_id)).all())
    costed = cost is not None

    def chain(gid):   # the group and its parents, nearest first
        out, seen = [], set()
        while gid in groups and gid not in seen:
            seen.add(gid)
            out.append(gid)
            gid = groups[gid].parent_id
        return out

    def blank(key, name, kind):
        return {"key": key, "name": name, "kind": kind, "quantity": ZERO, "value": ZERO, "tax": ZERO, "cost": ZERO,
                "no_cost": 0, "items": 0, "units": set(), "children": [], "alt_quantity": ZERO, "alt_units": set()}

    nodes = {}
    roots = []
    for r in data["rows"]:
        gid = item_group.get(uuid.UUID(r["key"]))
        path = chain(gid)
        if stock_group and stock_group not in path:
            continue
        leaf = {"key": r["key"], "name": r["name"], "kind": "item", "quantity": r["quantity"], "unit": r["unit"],
                "value": r["value"], "tax": r["tax"], "vouchers": r["vouchers"],
                **({k: r[k] for k in ("cost", "margin", "margin_pct", "lines_without_cost")} if costed else {}),
                **({"alt_quantity": r["alt_quantity"], "alt_unit": r["alt_unit"]} if units else {})}
        parent_list = roots
        # build from the top: the root group first
        for g in reversed(path):
            if g not in nodes:
                nodes[g] = blank(str(g), groups[g].name, "group")
                parent_list.append(nodes[g])
            parent_list = nodes[g]["children"]
        if not path:
            if "none" not in nodes:
                nodes["none"] = blank("", "(no group)", "group")
                roots.append(nodes["none"])
            parent_list = nodes["none"]["children"]
            path = ["none"]
        parent_list.append(leaf)
        for g in path:
            n = nodes[g]
            n["value"] += Decimal(r["value"])
            n["tax"] += Decimal(r["tax"])
            n["items"] += 1
            if r["quantity"] is not None and r["unit"]:
                n["quantity"] += Decimal(r["quantity"])
            n["units"].add(r["unit"] if r["quantity"] is not None else None)
            if units:
                n["alt_units"].add(r["alt_unit"] if r["alt_quantity"] is not None else None)
                if r["alt_quantity"] is not None:
                    n["alt_quantity"] += Decimal(r["alt_quantity"])
            if costed:
                n["cost"] += Decimal(r["cost"])
                n["no_cost"] += r["lines_without_cost"]

    def with_rates(out):
        """Sale rate and FIFO cost rate per main unit and per alternate unit."""
        q = Decimal(out["quantity"]) if out.get("quantity") is not None else ZERO
        aq = Decimal(out["alt_quantity"]) if out.get("alt_quantity") is not None else ZERO
        out.update(rate=_rate(out["value"], q), alt_rate=_rate(out["value"], aq))
        if costed:
            out.update(cost_rate=_rate(out["cost"], q), cost_alt_rate=_rate(out["cost"], aq))
        return out

    def finish(n):
        if n["kind"] == "item":
            return with_rates(n) if units else n
        one_unit = len(n["units"]) == 1 and None not in n["units"]
        out = {"key": n["key"], "name": n["name"], "kind": "group", "items": n["items"],
               "quantity": _qty(n["quantity"]) if one_unit else None, "unit": next(iter(n["units"])) if one_unit else None,
               "value": m(n["value"]), "tax": m(n["tax"])}
        if costed:
            out.update(cost=m(n["cost"]), margin=m(n["value"] - n["cost"]),
                       margin_pct=m((n["value"] - n["cost"]) / n["value"] * 100) if n["value"] else None,
                       lines_without_cost=n["no_cost"])
        if units:
            one_alt = len(n["alt_units"]) == 1 and None not in n["alt_units"]
            out.update(alt_quantity=_qty(n["alt_quantity"]) if one_alt else None,
                       alt_unit=next(iter(n["alt_units"])) if one_alt else None)
            with_rates(out)
        kids = [finish(c) for c in n["children"]]
        # groups first, then items, each by value (largest first) as in Tally's group summary
        out["children"] = sorted(kids, key=lambda c: (c["kind"] != "group", -abs(Decimal(c["value"]))))
        return out

    tree = sorted((finish(n) for n in roots), key=lambda c: -abs(Decimal(c["value"])))
    total_value = sum((Decimal(n["value"]) for n in tree), ZERO)
    total = {"value": m(total_value), "tax": m(sum((Decimal(n["tax"]) for n in tree), ZERO))}
    if costed:
        tc = sum((Decimal(n["cost"]) for n in tree), ZERO)
        total.update(cost=m(tc), margin=m(total_value - tc),
                     margin_pct=m((total_value - tc) / total_value * 100) if total_value else None,
                     lines_without_cost=sum(n["lines_without_cost"] for n in tree))

    rows = []   # flat, for CSV and Excel: one row per group and item, with its level and group path

    cols = (("quantity", "unit", "rate", "alt_quantity", "alt_unit", "alt_rate", "value", "tax",
             "cost_rate", "cost_alt_rate", "cost", "margin", "margin_pct") if units
            else ("quantity", "unit", "value", "tax", "cost", "margin", "margin_pct"))

    def flatten(n, level, path):
        rows.append({"level": level, "type": n["kind"], "group_path": " > ".join(path), "name": n["name"],
                     **{k: n.get(k) for k in cols if k in n}})
        for c in n.get("children", []):
            flatten(c, level + 1, path + [n["name"]])
    base = {"side": side, "from": data["from"], "to": data["to"], "include_returns": include_returns, "cost": cost,
            "voucher_types": data["voucher_types"], "total": total, "view": view}
    if view == "item":
        # Stock item-wise: one row per item, with its stock group and that group's parent, largest value first.
        items = []

        def leaves(n, path):
            if n["kind"] == "item":
                items.append({"key": n["key"], "stock_item": n["name"], "stock_group": path[-1] if path else "",
                              "parent_group": path[-2] if len(path) > 1 else "",
                              **{k: n.get(k) for k in cols if k in n},
                              **({"lines_without_cost": n.get("lines_without_cost")} if costed else {})})
                return
            for c in n.get("children", []):
                leaves(c, path + ([n["name"]] if n["key"] else []))
        for n in tree:
            leaves(n, [])
        items.sort(key=lambda r: -abs(Decimal(r["value"])))
        return {**base, "rows": items}
    for n in tree:
        flatten(n, 1, [])
    return {**base, "tree": tree, "rows": rows}


def fifo_costing(db: Session, company_id: uuid.UUID, from_date: date, to_date: date, *, item: uuid.UUID | None = None,
                 category: str | None = None, stock_group: uuid.UUID | None = None, only_moved: bool = True) -> dict:
    """Stock valued first-in-first-out: each issue takes the cost of the oldest stock still on hand.

    Per item: opening, inward, outward (with its FIFO cost) and closing, for the period. Stock issued
    beyond what is on hand (negative stock) is costed at the last known rate and counted in `short_qty`.
    Gross profit is on sales less returns."""
    items = {i.id: i for i in db.scalars(select(StockItem).where(StockItem.company_id == company_id))
             if (not item or i.id == item) and (not category or (i.category or "") == category)
             and (not stock_group or i.group_id == stock_group)}
    moves = _fifo_moves(db, company_id, to_date, items)
    groups = _group_names(db, company_id)
    out_rows = []
    totals = defaultdict(lambda: ZERO)
    for iid, it in items.items():
        snap, layers, acc, _ = _run_fifo(it, moves.get(iid, []), from_date)
        close_q, close_v = sum((q for q, _ in layers), ZERO), sum((v for _, v in layers), ZERO)
        if only_moved and not acc and not snap[0] and not close_q:
            continue
        sold_value = acc["sold_value"] - acc["returned_value"]
        sold_cost = acc["sold_cost"] - acc["returned_cost"]
        row = {"item_id": str(iid), "item": it.name, "unit": it.unit, "category": it.category,
               "stock_group": groups.get(it.group_id), "opening_qty": _qty(snap[0]), "opening_value": m(snap[1]),
               "in_qty": _qty(acc["in_qty"]), "in_value": m(acc["in_value"]),
               "out_qty": _qty(acc["out_qty"]), "out_cost": m(acc["out_cost"]),
               "sold_qty": _qty(acc["sold_qty"]), "sold_value": m(sold_value),
               "sold_cost": m(sold_cost), "gross_profit": m(sold_value - sold_cost),
               "closing_qty": _qty(close_q), "closing_value": m(close_v),
               "closing_rate": m(close_v / close_q) if close_q else None,
               "short_qty": _qty(acc["short_qty"]) if acc["short_qty"] else None}
        out_rows.append(row)
        for k, v in (("opening_value", snap[1]), ("in_value", acc["in_value"]), ("out_cost", acc["out_cost"]),
                     ("sold_value", sold_value), ("sold_cost", sold_cost), ("closing_value", close_v)):
            totals[k] += v
    out_rows.sort(key=lambda r: r["item"].lower())
    return {"from": str(from_date), "to": str(to_date), "method": "FIFO", "items": out_rows,
            "total": {k: m(v) for k, v in totals.items()} | {"gross_profit": m(totals["sold_value"] - totals["sold_cost"])}}


def _rate(value: Decimal, qty: Decimal) -> str | None:
    """Value per unit, or None when there is no quantity."""
    return m(Decimal(value) / Decimal(qty)) if qty else None


def fifo_monthly(db: Session, company_id: uuid.UUID, from_date: date, to_date: date, *, item: uuid.UUID | None = None,
                 category: str | None = None, stock_group: uuid.UUID | None = None) -> dict:
    """FIFO stock costing month by month: for each item and month of the period, opening, inward, outward
    (at FIFO cost) and closing, quantity and value. A month's closing is the next month's opening."""
    from app.reports.mis import months_in
    months = months_in(from_date, to_date)
    marks = [max(mo, from_date) for mo in months] + [to_date + timedelta(days=1)]
    keys = [mo.strftime("%Y-%m") for mo in months]
    items = {i.id: i for i in db.scalars(select(StockItem).where(StockItem.company_id == company_id))
             if (not item or i.id == item) and (not category or (i.category or "") == category)
             and (not stock_group or i.group_id == stock_group)}
    moves = _fifo_moves(db, company_id, to_date, items)
    groups = _group_names(db, company_id)
    # the parent group: the group straight under Primary that the item's group sits in (itself when it is one)
    parent = _main_groups(db, company_id)
    fields = ("opening_value", "in_value", "out_cost", "closing_value")
    month_totals = {k: dict.fromkeys(fields, ZERO) for k in keys}
    total = dict.fromkeys(fields, ZERO)
    out_rows, rows = [], []
    for iid, it in items.items():
        mon: dict = {"marks": marks}
        _, _, acc, _ = _run_fifo(it, moves.get(iid, []), from_date, monthly=mon)
        snaps = mon["snaps"]
        if not acc and not snaps[0][0] and not snaps[-1][0] and not snaps[0][1] and not snaps[-1][1]:
            continue
        mrows = []
        for n, k in enumerate(keys):
            a = mon["acc"].get(k, {})
            (oq, ov), (cq, cv) = snaps[n], snaps[n + 1]
            iq, iv = a.get("in_qty", ZERO), a.get("in_value", ZERO)
            uq, uv = a.get("out_qty", ZERO), a.get("out_cost", ZERO)
            r = {"month": k, "label": months[n].strftime("%b %Y"),
                 "opening_qty": _qty(oq), "opening_rate": _rate(ov, oq), "opening_value": m(ov),
                 "in_qty": _qty(iq), "in_rate": _rate(iv, iq), "in_value": m(iv),
                 "out_qty": _qty(uq), "out_rate": _rate(uv, uq), "out_cost": m(uv),
                 "closing_qty": _qty(cq), "closing_rate": _rate(cv, cq), "closing_value": m(cv),
                 "short_qty": _qty(a["short_qty"]) if a.get("short_qty") else None}
            mrows.append(r)
            for f, v in (("opening_value", ov), ("in_value", a.get("in_value", ZERO)),
                         ("out_cost", a.get("out_cost", ZERO)), ("closing_value", cv)):
                month_totals[k][f] += v
            rows.append({"item": it.name, "stock_group": groups.get(it.group_id),
                         "parent_group": parent.get(it.group_id), "unit": it.unit, "month": r["label"],
                         **{f: r[f] for f in ("opening_qty", "opening_rate", "opening_value", "in_qty", "in_rate",
                                              "in_value", "out_qty", "out_rate", "out_cost", "closing_qty",
                                              "closing_rate", "closing_value")}})
        (oq, ov), (cq, cv) = snaps[0], snaps[-1]
        out_rows.append({"item_id": str(iid), "item": it.name, "unit": it.unit, "category": it.category,
                         "stock_group": groups.get(it.group_id), "parent_group": parent.get(it.group_id),
                         "opening_qty": _qty(oq), "opening_rate": _rate(ov, oq), "opening_value": m(ov),
                         "in_qty": _qty(acc["in_qty"]), "in_rate": _rate(acc["in_value"], acc["in_qty"]),
                         "in_value": m(acc["in_value"]),
                         "out_qty": _qty(acc["out_qty"]), "out_rate": _rate(acc["out_cost"], acc["out_qty"]),
                         "out_cost": m(acc["out_cost"]),
                         "closing_qty": _qty(cq), "closing_rate": _rate(cv, cq), "closing_value": m(cv),
                         "short_qty": _qty(acc["short_qty"]) if acc["short_qty"] else None, "months": mrows})
        for f, v in (("opening_value", ov), ("in_value", acc["in_value"]), ("out_cost", acc["out_cost"]),
                     ("closing_value", cv)):
            total[f] += v
    out_rows.sort(key=lambda r: r["item"].lower())
    rows.sort(key=lambda r: (r["item"].lower(), r["month"]))
    return {"from": str(from_date), "to": str(to_date), "method": "FIFO",
            "months": [{"key": k, "label": mo.strftime("%b %Y")} for k, mo in zip(keys, months)],
            "items": out_rows, "rows": rows, "total": {k: m(v) for k, v in total.items()},
            "month_totals": [{"month": k, "label": mo.strftime("%b %Y"), **{f: m(v) for f, v in month_totals[k].items()}}
                             for k, mo in zip(keys, months)]}


MAIN_LOCATION = "Main Location"     # Tally's default godown


def _main_godowns(db: Session, company_id) -> dict:
    """Each godown's group: the godown straight under Primary that it sits in (itself when it is one)."""
    from app.models import Godown
    gs = {g.id: g for g in db.scalars(select(Godown).where(Godown.company_id == company_id))}
    out = {}
    for g in gs.values():
        top, seen = g, set()
        while top.parent_id in gs and top.id not in seen:
            seen.add(top.id)
            top = gs[top.parent_id]
        out[g.name] = top.name
    return out


def _godown_parents(db: Session, company_id) -> dict:
    """Each godown's own parent (its store group), by name; itself when it is straight under Primary."""
    from app.models import Godown
    gs = {g.id: g for g in db.scalars(select(Godown).where(Godown.company_id == company_id))}
    return {g.name: (gs[g.parent_id].name if g.parent_id in gs else g.name) for g in gs.values()}


def godown_summary(db: Session, company_id: uuid.UUID, from_date: date, to_date: date, *, item: uuid.UUID | None = None,
                   category: str | None = None, stock_group: uuid.UUID | None = None, item_ids=None) -> dict:
    """Stock by store (godown) and item for the period: opening, inward, outward and closing, quantity, rate
    and value. Quantities are those of each godown, as Tally keeps them (they may go below zero); outward is
    at FIFO cost (of the item as a whole), inward at its value; opening and closing are valued at the item's
    FIFO rate on those days. Where an item went below zero, its quantities here are Tally's, while the FIFO
    report cannot hold less than nothing."""
    items = {i.id: i for i in db.scalars(select(StockItem).where(StockItem.company_id == company_id))
             if (not item or i.id == item) and (not category or (i.category or "") == category)
             and (not stock_group or i.group_id == stock_group) and (item_ids is None or i.id in item_ids)}
    moves = _fifo_moves(db, company_id, to_date, items)
    groups, main_groups = _group_names(db, company_id), _main_groups(db, company_id)
    store_group = _main_godowns(db, company_id)         # store group: the godown straight under Primary
    store_parent = _godown_parents(db, company_id)      # parent store group: the godown's own parent
    rows = []
    for iid, it in items.items():
        mv = moves.get(iid, [])
        snap, layers, acc, line_cost = _run_fifo(it, mv, from_date)
        close_q, close_v = sum((q for q, _ in layers), ZERO), sum((v for _, v in layers), ZERO)
        if not mv and not snap[0] and not close_q:
            continue
        open_rate = snap[1] / snap[0] if snap[0] else None
        close_rate = close_v / close_q if close_q else None
        by = defaultdict(lambda: {"oq": ZERO, "iq": ZERO, "iv": ZERO, "uq": ZERO, "uv": ZERO})
        allocs = it.opening_allocations or []
        for a in allocs:
            by[a.get("godown") or MAIN_LOCATION]["oq"] += Decimal(str(a.get("qty") or 0))
        if not allocs and it.opening_qty:
            by[MAIN_LOCATION]["oq"] += Decimal(it.opening_qty)
        for d, line, base in mv:
            g = by[line.godown or MAIN_LOCATION]
            qty = abs(line.quantity)
            inward = _inward(line)
            if d < from_date:
                g["oq"] += qty if inward else -qty
            elif inward:
                g["iq"] += qty
                g["iv"] += line_cost.get(line.id, line.amount) if base == "Credit Note" else line.amount
            else:
                g["uq"] += qty
                g["uv"] += line_cost.get(line.id, ZERO)
        for name, g in by.items():
            cq = g["oq"] + g["iq"] - g["uq"]
            if not any((g["oq"], g["iq"], g["uq"], cq, g["iv"], g["uv"])):     # keep value-only lines (freight ...)
                continue
            ov = g["oq"] * open_rate if open_rate is not None else ZERO
            cv = cq * close_rate if close_rate is not None else ZERO
            rows.append({"store": name, "store_group": store_group.get(name, name),
                         "store_parent": store_parent.get(name, name), "item_id": str(iid),
                         "item": it.name, "stock_group": groups.get(it.group_id),
                         "parent_group": _main_groups_name(main_groups, it.group_id), "unit": it.unit,
                         "opening_qty": _qty(g["oq"]), "opening_rate": _rate(ov, g["oq"]), "opening_value": m(ov),
                         "in_qty": _qty(g["iq"]), "in_rate": _rate(g["iv"], g["iq"]), "in_value": m(g["iv"]),
                         "out_qty": _qty(g["uq"]), "out_rate": _rate(g["uv"], g["uq"]), "out_cost": m(g["uv"]),
                         "closing_qty": _qty(cq), "closing_rate": _rate(cv, cq), "closing_value": m(cv)})
    rows.sort(key=lambda r: (r["store"].casefold(), r["item"].casefold()))
    total = {k: m(sum((Decimal(r[k]) for r in rows), ZERO)) for k in ("opening_value", "in_value", "out_cost", "closing_value")}
    return {"from": str(from_date), "to": str(to_date), "rows": rows, "total": total,
            "stores": len({r["store"] for r in rows}), "items": len({r["item_id"] for r in rows})}


def _main_groups_name(main_groups: dict, group_id) -> str | None:
    return main_groups.get(group_id) if group_id else None


# ------------------------------------------------------------------ stock journal register (in / out)

JOURNAL_BASES = ("Stock Journal", "Manufacturing Journal")
DEFAULT_JOURNAL = "Material Transfer to WIP"
WO_MANUFACTURING = ("WO Manufacturing Vouchers", "Manufacturing Journal")
WO_DIVISIONS = ("hydraulic", "coc", "cooler")   # columns Hydraulic, COC, OC; anything else is "other"


def stock_journal_register(db: Session, company_id: uuid.UUID, from_date: date, to_date: date, *,
                           voucher_type: str | tuple | None = None, item: uuid.UUID | None = None,
                           stock_group: uuid.UUID | None = None) -> dict:
    """Stock journals (material transfer to WIP, manufacturing ...) with what came in and what went out of
    each, as two lists side by side. voucher_type "all" takes every stock journal type; none takes
    Material Transfer to WIP when the company has it; a tuple takes those types."""
    types = list(db.scalars(select(VoucherType).where(VoucherType.company_id == company_id,
                                                      VoucherType.base_type.in_(JOURNAL_BASES)).order_by(VoucherType.name)))
    names = {t.name for t in types}
    if isinstance(voucher_type, tuple):
        ids = [t.id for t in types if t.name in voucher_type]
        chosen = ", ".join(voucher_type)
    else:
        chosen = voucher_type if voucher_type and voucher_type != "all" else (
            DEFAULT_JOURNAL if voucher_type is None and DEFAULT_JOURNAL in names else None)
        ids = [t.id for t in types if chosen is None or t.name == chosen]
    groups = _group_names(db, company_id)
    mains = _main_groups(db, company_id)
    rows = db.execute(
        select(VoucherInventoryLine, Voucher, VoucherType.name, StockItem)
        .join(Voucher, Voucher.id == VoucherInventoryLine.voucher_id)
        .join(VoucherType, VoucherType.id == Voucher.voucher_type_id)
        .join(StockItem, StockItem.id == VoucherInventoryLine.stock_item_id)
        .where(Voucher.company_id == company_id, Voucher.status == POSTED, Voucher.voucher_type_id.in_(ids or [None]),
               Voucher.voucher_date.between(from_date, to_date))
        .order_by(Voucher.voucher_date, Voucher.voucher_number, VoucherInventoryLine.line_no)).all()
    keep = None
    if item or stock_group:   # the vouchers that move the item / an item of the group, shown whole
        keep = {v.id for line, v, _t, it in rows if (item and it.id == item) or (stock_group and it.group_id == stock_group)}
    vouchers: dict = {}
    for line, v, vtype, it in rows:
        if keep is not None and v.id not in keep:
            continue
        rec = vouchers.setdefault(v.id, {"id": str(v.id), "date": str(v.voucher_date), "voucher_type": vtype,
                                         "voucher_number": v.voucher_number, "narration": v.narration, "in": [], "out": []})
        inward = line.quantity > 0 or (line.quantity == 0 and line.inward)
        rec["in" if inward else "out"].append({
            "item_id": str(it.id), "item": it.name, "item_group": groups.get(it.group_id),
            "main_group": mains.get(it.group_id), "group_id": str(it.group_id) if it.group_id else None, "quantity": _qty(abs(line.quantity)),
            "unit": line.unit, "rate": m(line.rate), "amount": m(abs(line.amount)), "godown": line.godown, "batch": line.batch})

    def total(lines):
        units = {x["unit"] for x in lines}
        return {"quantity": _qty(sum((Decimal(x["quantity"]) for x in lines), ZERO)) if len(units) == 1 else None,
                "unit": next(iter(units)) if len(units) == 1 else None,
                "amount": m(sum((Decimal(x["amount"]) for x in lines), ZERO)), "items": len(lines)}
    out = []
    for rec in vouchers.values():
        rec["in_total"], rec["out_total"] = total(rec["in"]), total(rec["out"])
        out.append(rec)
    return {"from": str(from_date), "to": str(to_date), "voucher_type": chosen or "all",
            "voucher_types": [t.name for t in types], "vouchers": out,
            "total": {"vouchers": len(out),
                      "in_amount": m(sum((Decimal(r["in_total"]["amount"]) for r in out), ZERO)),
                      "out_amount": m(sum((Decimal(r["out_total"]["amount"]) for r in out), ZERO))}}


def wo_manufacturing(db: Session, company_id: uuid.UUID, from_date: date, to_date: date, *,
                     item: uuid.UUID | None = None, stock_group: uuid.UUID | None = None) -> dict:
    """WO Manufacturing vouchers: the item produced (quantity, item group) and what was consumed for it,
    item-wise under each consumed item group with group totals. The consumption is also split by division
    (Hydraulic, COC, OC) from the stock-group divisions in the MIS settings."""
    from app.reports import mis   # mis builds on this module
    sg_div = {str(k): d for k, (d, _kind) in mis.stock_group_map(mis.load_settings(db, company_id)).items()}
    data = stock_journal_register(db, company_id, from_date, to_date, voucher_type=WO_MANUFACTURING, item=item,
                                  stock_group=stock_group)

    def split(lines):
        out = {k: ZERO for k in (*WO_DIVISIONS, "other")}
        for x in lines:
            out[x["division"]] += Decimal(x["amount"])
        return {k: m(v) for k, v in out.items()}
    period = []
    for v in data["vouchers"]:
        for x in v["out"]:
            d = sg_div.get(x["group_id"])
            x["division"] = d if d in WO_DIVISIONS else "other"
        v["divisions"] = split(v["out"])
        period += v["out"]
        by_group: dict = {}
        for x in v["out"]:
            g = by_group.setdefault(x["item_group"] or "(no group)", {"group": x["item_group"] or "(no group)", "items": []})
            g["items"].append(x)
        groups = []
        for g in sorted(by_group.values(), key=lambda g: g["group"]):
            units = {x["unit"] for x in g["items"]}
            g["quantity"] = _qty(sum((Decimal(x["quantity"]) for x in g["items"]), ZERO)) if len(units) == 1 else None
            g["unit"] = next(iter(units)) if len(units) == 1 else None
            g["amount"] = m(sum((Decimal(x["amount"]) for x in g["items"]), ZERO))
            g["divisions"] = split(g["items"])
            groups.append(g)
        v["consumed_groups"] = groups
    data["total"]["divisions"] = split(period)
    return data


# ------------------------------------------------------------------ consumption of finished goods, from manufacturing

FG_STORE = re.compile(r"FINISH|\bFG\b", re.I)     # the finished goods stores (godowns)

def fg_consumption(db: Session, company_id: uuid.UUID, from_date: date, to_date: date, *, basis: str = "sold",
                   level: str = "group", item: uuid.UUID | None = None, stock_group: uuid.UUID | None = None) -> dict:
    """Material consumed for each finished good, by the stock group of what was consumed, worked back from the
    manufacturing vouchers (Manufacturing Journal, WO manufacturing and other stock journals that make an item
    from others).

    Each finished good's consumption per unit (its "recipe") is what its manufacturing vouchers in the period
    consumed, divided by the quantity they made; with none in the period, those up to the period's end. The
    consumed value is shared among the items made on a voucher by their value (Tally's split), else quantity.
    basis "sold": recipe x quantity sold in the period (returns deducted): the reverse calculation of the
    consumption in what was sold. basis "produced": what the period's manufacturing vouchers actually consumed.
    level "group": the consumed item's own stock group; "main": its main group (straight under Primary)."""
    if basis not in ("sold", "produced", "store", "movement"):
        raise ValueError("basis must be sold, produced, store or movement")
    names = _group_names(db, company_id)
    mains = _main_groups(db, company_id)
    items = {it.id: it for it in db.scalars(select(StockItem).where(StockItem.company_id == company_id))}

    def col(gid):
        return (mains.get(gid) if level == "main" else names.get(gid)) or "(no group)"
    rows = db.execute(
        select(VoucherInventoryLine, Voucher.voucher_date, Voucher.id)
        .join(Voucher, Voucher.id == VoucherInventoryLine.voucher_id)
        .join(VoucherType, VoucherType.id == Voucher.voucher_type_id)
        .where(Voucher.company_id == company_id, Voucher.status == POSTED, VoucherType.base_type.in_(JOURNAL_BASES),
               Voucher.voucher_date <= to_date)).all()
    by_voucher: dict = defaultdict(list)
    dates = {}
    for line, vdate, vid in rows:
        by_voucher[vid].append(line)
        dates[vid] = vdate
    # per finished good, for the period and for all time up to its end: made qty, vouchers, {group: [value, qty, units]}
    made = {"period": defaultdict(lambda: {"qty": ZERO, "value": ZERO, "vouchers": set(), "groups": defaultdict(lambda: [ZERO, ZERO, set()])}),
            "all": defaultdict(lambda: {"qty": ZERO, "value": ZERO, "vouchers": set(), "groups": defaultdict(lambda: [ZERO, ZERO, set()])})}
    for vid, lines in by_voucher.items():
        ins = [l for l in lines if _inward(l) and l.quantity > 0]
        outs = [l for l in lines if not _inward(l)]
        in_items, out_items = {l.stock_item_id for l in ins}, {l.stock_item_id for l in outs}
        components = [l for l in outs if l.stock_item_id not in in_items]
        produced = [l for l in ins if l.stock_item_id not in out_items]
        if not components or not produced:
            continue                                  # a transfer between godowns, not production
        weight = sum((abs(l.amount) for l in produced), ZERO)
        qty_total = sum((l.quantity for l in produced), ZERO)
        in_period = from_date <= dates[vid] <= to_date
        for p in produced:
            share = abs(p.amount) / weight if weight else (p.quantity / qty_total if qty_total else ZERO)
            for scope in (("period", "all") if in_period else ("all",)):
                rec = made[scope][p.stock_item_id]
                rec["qty"] += p.quantity
                rec["value"] += abs(p.amount)
                rec["vouchers"].add(vid)
                for c in components:
                    g = rec["groups"][col(items[c.stock_item_id].group_id if c.stock_item_id in items else None)]
                    g[0] += abs(c.amount) * share
                    g[1] += abs(c.quantity) * share
                    g[2].add(c.unit)

    def keep(iid):
        it = items.get(iid)
        if item and iid != item:
            return False
        if stock_group and (not it or stock_group not in _chain(it.group_id)):
            return False
        return True
    groups = {g.id: g for g in db.scalars(select(StockGroup).where(StockGroup.company_id == company_id))}

    def _chain(gid):
        out, seen = [], set()
        while gid in groups and gid not in seen:
            seen.add(gid)
            out.append(gid)
            gid = groups[gid].parent_id
        return out
    if basis == "movement":
        return _fg_store_movement(db, company_id, from_date, to_date, made, keep, level)
    if basis == "sold":
        sold = trade_analysis(db, company_id, "sales", from_date, to_date, by="item")["rows"]
        wanted = [(uuid.UUID(r["key"]), Decimal(r["quantity"] or 0), r["unit"], Decimal(r["value"])) for r in sold]
    elif basis == "store":
        # what lies in the finished goods stores (godowns named finished goods / FG) at the period's end, at its
        # FIFO value: the material it holds, worked back the same way
        gs = godown_summary(db, company_id, from_date, to_date, item_ids=set(made["all"]) | ({item} if item else set()))
        fg_stores = sorted({r["store"] for r in gs["rows"] if not re.search(r"WIP", r["store"], re.I)
                            and (FG_STORE.search(r["store"]) or FG_STORE.search(r["store_group"]))})
        held = defaultdict(lambda: [ZERO, ZERO, None])
        for r in gs["rows"]:
            if r["store"] in fg_stores and Decimal(r["closing_qty"]) > 0:
                h = held[uuid.UUID(r["item_id"])]
                h[0] += Decimal(r["closing_qty"])
                h[1] += Decimal(r["closing_value"])
                h[2] = r["unit"]
        wanted = [(iid, q, unit, v) for iid, (q, v, unit) in held.items()]
    else:
        wanted = [(iid, rec["qty"], items[iid].unit if iid in items else None, rec["value"])
                  for iid, rec in made["period"].items()]
    out_rows, no_recipe = [], []
    cols: dict = defaultdict(lambda: ZERO)
    for iid, qty, unit, worth in wanted:
        if not keep(iid) or not qty:
            continue
        it = items.get(iid)
        src = "period" if iid in made["period"] else "earlier" if iid in made["all"] else None
        if src is None:
            no_recipe.append({"item_id": str(iid), "stock_item": it.name if it else "", "quantity": _qty(qty), "unit": unit,
                              "sale_value": m(worth)})
            continue
        rec = made["period" if src == "period" else "all"][iid]
        factor = (qty / rec["qty"]) if rec["qty"] else ZERO     # produced basis: 1
        by = {}
        for g, (v, q, units) in rec["groups"].items():
            by[g] = {"value": m(v * factor), "quantity": _qty((q * factor).quantize(Decimal("0.0001"))) if len(units) == 1 else None,
                     "unit": next(iter(units)) if len(units) == 1 else None}
            cols[g] += v * factor
        total = sum((Decimal(x["value"]) for x in by.values()), ZERO)
        out_rows.append({"item_id": str(iid), "stock_item": it.name if it else "",
                         "stock_group": names.get(it.group_id) if it else None,
                         "parent_group": mains.get(it.group_id) if it else None,
                         "quantity": _qty(qty), "unit": unit, "made_quantity": _qty(rec["qty"]),
                         "vouchers": len(rec["vouchers"]), "recipe": src, "groups": by,
                         "value": m(total), "rate": _rate(total, qty),
                         # basis sold: the sales value; produced: the value made (as Tally valued it on the vouchers)
                         "sale_value": m(worth), "pct": m(total / worth * 100) if worth else None})
    out_rows.sort(key=lambda r: -Decimal(r["value"]))
    columns = [g for g, _ in sorted(cols.items(), key=lambda x: -x[1])]
    grand = sum(cols.values(), ZERO)
    worth_total = sum((Decimal(r["sale_value"]) for r in out_rows), ZERO)
    return {"from": str(from_date), "to": str(to_date), "basis": basis, "level": level, "columns": columns,
            "stores": fg_stores if basis == "store" else None,
            "column_totals": {g: m(v) for g, v in cols.items()}, "rows": out_rows, "no_recipe": no_recipe,
            "total": {"value": m(grand), "items": len(out_rows), "sale_value": m(worth_total),
                      "pct": m(grand / worth_total * 100) if worth_total else None}}


def _fg_store_movement(db: Session, company_id: uuid.UUID, from_date: date, to_date: date, made: dict, keep, level: str) -> dict:
    """RM consumption by stock group: what all the period's manufacturing vouchers consumed, and the finished
    goods store's opening, inward, outward and closing turned back into the material they hold (quantity x each
    finished good's consumption per unit from its manufacturing vouchers: the period's, else earlier ones)."""
    FIELDS = ("opening", "inward", "outward", "closing")
    gs = godown_summary(db, company_id, from_date, to_date, item_ids=set(made["all"]))
    stores = sorted({r["store"] for r in gs["rows"] if not re.search(r"WIP", r["store"], re.I)
                     and (FG_STORE.search(r["store"]) or FG_STORE.search(r["store_group"]))})
    qty = defaultdict(lambda: {k: ZERO for k in FIELDS})
    fifo = {k: ZERO for k in FIELDS}
    units = {}
    for r in gs["rows"]:
        if r["store"] not in stores or not keep(uuid.UUID(r["item_id"])):
            continue
        q = qty[uuid.UUID(r["item_id"])]
        for k, (qk, vk) in zip(FIELDS, (("opening_qty", "opening_value"), ("in_qty", "in_value"),
                                         ("out_qty", "out_cost"), ("closing_qty", "closing_value"))):
            q[k] += Decimal(r[qk])
            fifo[k] += Decimal(r[vk])
        units[uuid.UUID(r["item_id"])] = r["unit"]
    blank = lambda: {k: ZERO for k in ("consumed", *FIELDS)}  # noqa: E731
    by_group = defaultdict(blank)
    for iid, rec in made["period"].items():                     # the actual consumption of the period
        if keep(iid):
            for g, (v, _q, _u) in rec["groups"].items():
                by_group[g]["consumed"] += v
    items = {it.id: it.name for it in db.scalars(select(StockItem).where(StockItem.company_id == company_id))}
    item_rows = []
    for iid, q in qty.items():
        rec = made["period"].get(iid) or made["all"].get(iid)
        if not rec or not rec["qty"]:
            continue
        per = {g: v / rec["qty"] for g, (v, _q, _u) in rec["groups"].items()}
        unit_rm = sum(per.values(), ZERO)
        for g, p in per.items():
            for k in FIELDS:
                by_group[g][k] += p * q[k]
        item_rows.append({"item_id": str(iid), "stock_item": items.get(iid, ""), "unit": units.get(iid),
                          "recipe": "period" if iid in made["period"] else "earlier", "rm_per_unit": m(unit_rm),
                          **{f"{k}_qty": _qty(q[k]) for k in FIELDS}, **{f"{k}_rm": m(unit_rm * q[k]) for k in FIELDS}})
    item_rows.sort(key=lambda r: r["stock_item"].casefold())
    rows = [{"group": g, **{k: m(v[k]) for k in ("consumed", *FIELDS)}}
            for g, v in sorted(by_group.items(), key=lambda x: -(x[1]["consumed"] + x[1]["closing"]))
            if any(v.values())]
    total = {k: m(sum((v[k] for v in by_group.values()), ZERO)) for k in ("consumed", *FIELDS)}
    return {"from": str(from_date), "to": str(to_date), "basis": "movement", "level": level, "stores": stores,
            "rows": rows, "total": total, "items": item_rows, "fifo": {k: m(v) for k, v in fifo.items()}}


def manufacturing_vouchers(db: Session, company_id: uuid.UUID, from_date: date, to_date: date, *, level: str = "main",
                           item: uuid.UUID | None = None, stock_group: uuid.UUID | None = None,
                           exclude_types: tuple = ("Stock Journal",)) -> dict:
    """Every manufacturing voucher of the period, of any type (Manufacturing Journal, WO manufacturing, stock
    journals that make an item from others): a row per finished good made, with its quantity and value and what
    was consumed for it by the consumed items' stock group (level "group") or main group ("main"). Where a voucher
    makes several items, its consumption is shared by their value (Tally's split), else quantity.
    exclude_types: voucher type names left out (the plain Stock Journal by default)."""
    names, mains = _group_names(db, company_id), _main_groups(db, company_id)
    items = {it.id: it for it in db.scalars(select(StockItem).where(StockItem.company_id == company_id))}
    groups = {g.id: g for g in db.scalars(select(StockGroup).where(StockGroup.company_id == company_id))}
    left_out = {t.casefold() for t in exclude_types}

    def chain(gid):
        out, seen = [], set()
        while gid in groups and gid not in seen:
            seen.add(gid)
            out.append(gid)
            gid = groups[gid].parent_id
        return out

    def col(iid):
        gid = items[iid].group_id if iid in items else None
        return (mains.get(gid) if level == "main" else names.get(gid)) or "(no group)"
    rows = db.execute(
        select(VoucherInventoryLine, Voucher, VoucherType.name)
        .join(Voucher, Voucher.id == VoucherInventoryLine.voucher_id)
        .join(VoucherType, VoucherType.id == Voucher.voucher_type_id)
        .where(Voucher.company_id == company_id, Voucher.status == POSTED, VoucherType.base_type.in_(JOURNAL_BASES),
               Voucher.voucher_date.between(from_date, to_date))
        .order_by(Voucher.voucher_date, Voucher.voucher_number, VoucherInventoryLine.line_no)).all()
    by_voucher: dict = {}
    for line, v, vtype in rows:
        if vtype.casefold() not in left_out:
            by_voucher.setdefault(v.id, (v, vtype, []))[2].append(line)
    out, cols, types = [], defaultdict(lambda: ZERO), set()
    for v, vtype, lines in by_voucher.values():
        ins = [l for l in lines if _inward(l) and l.quantity > 0]
        outs = [l for l in lines if not _inward(l)]
        in_items, out_items = {l.stock_item_id for l in ins}, {l.stock_item_id for l in outs}
        components = [l for l in outs if l.stock_item_id not in in_items]
        produced = [l for l in ins if l.stock_item_id not in out_items]
        if not components or not produced:
            continue                                  # a transfer between godowns, not manufacturing
        types.add(vtype)
        consumed = defaultdict(lambda: ZERO)
        for c in components:
            consumed[col(c.stock_item_id)] += abs(c.amount)
        weight = sum((abs(l.amount) for l in produced), ZERO)
        qty_total = sum((l.quantity for l in produced), ZERO)
        for p in produced:
            it = items.get(p.stock_item_id)
            if item and p.stock_item_id != item:
                continue
            if stock_group and (not it or stock_group not in chain(it.group_id)):
                continue
            share = abs(p.amount) / weight if weight else (p.quantity / qty_total if qty_total else ZERO)
            by = {g: v_ * share for g, v_ in consumed.items()}
            for g, x in by.items():
                cols[g] += x
            total = sum(by.values(), ZERO)
            out.append({"voucher_id": str(v.id), "date": str(v.voucher_date), "voucher_type": vtype,
                        "voucher_number": v.voucher_number, "item_id": str(p.stock_item_id),
                        "stock_item": it.name if it else "", "stock_group": names.get(it.group_id) if it else None,
                        "parent_group": mains.get(it.group_id) if it else None,
                        "quantity": _qty(p.quantity), "unit": p.unit, "godown": p.godown,
                        "groups": {g: m(x) for g, x in by.items()}, "value": m(total), "rate": _rate(total, p.quantity),
                        "made_value": m(abs(p.amount)), "shared": len(produced) > 1})
    # each FG item's stock at the period's end, all godowns, at FIFO value
    made_ids = {uuid.UUID(r["item_id"]) for r in out}
    stock = defaultdict(lambda: [ZERO, ZERO])
    if made_ids:
        for g in godown_summary(db, company_id, from_date, to_date, item_ids=made_ids)["rows"]:
            s = stock[g["item_id"]]
            s[0] += Decimal(g["closing_qty"])
            s[1] += Decimal(g["closing_value"])
    for r in out:
        q, v = stock.get(r["item_id"], (ZERO, ZERO))
        r["fg_stock_qty"], r["fg_stock_value"] = _qty(q), m(v)
    columns = [g for g, _ in sorted(cols.items(), key=lambda x: -x[1])]
    return {"from": str(from_date), "to": str(to_date), "level": level, "columns": columns,
            "column_totals": {g: m(x) for g, x in cols.items()}, "voucher_types": sorted(types), "items": out,
            "total": {"value": m(sum(cols.values(), ZERO)), "vouchers": len({r["voucher_id"] for r in out}),
                      "made_value": m(sum((Decimal(r["made_value"]) for r in out), ZERO)),
                      "fg_stock_value": m(sum((v for _q, v in stock.values()), ZERO))}}


def _fg_store_names(db: Session, company_id: uuid.UUID) -> list[str]:
    """The finished goods stores: godowns named finished goods / FG (or under one), not WIP ones."""
    from app.models import Godown
    tops = _main_godowns(db, company_id)
    names = {g.name for g in db.scalars(select(Godown).where(Godown.company_id == company_id))}
    names |= set(db.scalars(select(VoucherInventoryLine.godown).join(Voucher)
                            .where(Voucher.company_id == company_id, VoucherInventoryLine.godown.is_not(None)).distinct()))
    return sorted(n for n in names if not re.search(r"WIP", n, re.I)
                  and (FG_STORE.search(n) or FG_STORE.search(tops.get(n, ""))))


def fg_store(db: Session, company_id: uuid.UUID, from_date: date, to_date: date, *, store: str | None = None,
             item: uuid.UUID | None = None, stock_group: uuid.UUID | None = None) -> dict:
    """The finished goods store, item by item: opening, inward (from manufacturing / stock journals, sales
    returns, other), outward (on sales invoices, with their sale value, and other: transfers, delivery notes ...)
    and closing, quantity and value. Quantities are those of the store godowns as Tally keeps them; outward is at
    FIFO cost (of the item as a whole), inward at its value, opening and closing at the item's FIFO rate."""
    stores = _fg_store_names(db, company_id)
    chosen = [store] if store else stores
    want = set(chosen) | ({MAIN_LOCATION} if MAIN_LOCATION in chosen else set())
    groups = {g.id: g for g in db.scalars(select(StockGroup).where(StockGroup.company_id == company_id))}

    def in_branch(gid):
        seen = set()
        while gid in groups and gid not in seen:
            if gid == stock_group:
                return True
            seen.add(gid)
            gid = groups[gid].parent_id
        return False
    all_items = {i.id: i for i in db.scalars(select(StockItem).where(StockItem.company_id == company_id))}
    # the items that were ever in these stores
    ids = set(db.scalars(select(VoucherInventoryLine.stock_item_id).join(Voucher)
                         .where(Voucher.company_id == company_id, Voucher.voucher_date <= to_date,
                                or_(VoucherInventoryLine.godown.in_(list(want) or [""]),
                                    VoucherInventoryLine.godown.is_(None) if MAIN_LOCATION in want else false())).distinct()))
    ids |= {i.id for i in all_items.values() if any((a.get("godown") or MAIN_LOCATION) in want for a in (i.opening_allocations or []))}
    ids = {i for i in ids if i in all_items and (not item or i == item) and (not stock_group or in_branch(all_items[i].group_id))}
    moves = _fifo_moves(db, company_id, to_date, ids)
    names, mains = _group_names(db, company_id), _main_groups(db, company_id)
    KEYS = ("oq", "made_q", "made_v", "ret_q", "ret_v", "oin_q", "oin_v", "sale_q", "sale_c", "sale_v", "oout_q", "oout_c")
    rows = []
    for iid in ids:
        it = all_items[iid]
        mv = moves.get(iid, [])
        snap, layers, _acc, line_cost = _run_fifo(it, mv, from_date)
        close_q, close_v = sum((q for q, _ in layers), ZERO), sum((v for _, v in layers), ZERO)
        open_rate = snap[1] / snap[0] if snap[0] else None
        close_rate = close_v / close_q if close_q else None
        a = {k: ZERO for k in KEYS}
        for al in it.opening_allocations or []:
            if (al.get("godown") or MAIN_LOCATION) in want:
                a["oq"] += Decimal(str(al.get("qty") or 0))
        if not it.opening_allocations and it.opening_qty and MAIN_LOCATION in want:
            a["oq"] += Decimal(it.opening_qty)
        for d, line, base in mv:
            if (line.godown or MAIN_LOCATION) not in want:
                continue
            qty, inward = abs(line.quantity), _inward(line)
            if d < from_date:
                a["oq"] += qty if inward else -qty
            elif inward:
                if base == "Credit Note":
                    a["ret_q"] += qty
                    a["ret_v"] += line_cost.get(line.id, line.amount)
                elif base in JOURNAL_BASES:
                    a["made_q"] += qty
                    a["made_v"] += abs(line.amount)
                else:
                    a["oin_q"] += qty
                    a["oin_v"] += abs(line.amount)
            elif base == "Sales":
                a["sale_q"] += qty
                a["sale_c"] += line_cost.get(line.id, ZERO)
                a["sale_v"] += abs(line.amount)
            else:
                a["oout_q"] += qty
                a["oout_c"] += line_cost.get(line.id, ZERO)
        in_q, in_v = a["made_q"] + a["ret_q"] + a["oin_q"], a["made_v"] + a["ret_v"] + a["oin_v"]
        out_q, out_c = a["sale_q"] + a["oout_q"], a["sale_c"] + a["oout_c"]
        cq = a["oq"] + in_q - out_q
        if not any((a["oq"], in_q, out_q, cq)):
            continue
        ov = a["oq"] * open_rate if open_rate is not None else ZERO
        cv = cq * close_rate if close_rate is not None else ZERO
        rows.append({"item_id": str(iid), "stock_item": it.name, "stock_group": names.get(it.group_id),
                     "parent_group": mains.get(it.group_id), "unit": it.unit,
                     "opening_qty": _qty(a["oq"]), "opening_value": m(ov),
                     "made_qty": _qty(a["made_q"]), "made_value": m(a["made_v"]),
                     "return_qty": _qty(a["ret_q"]), "return_value": m(a["ret_v"]),
                     "other_in_qty": _qty(a["oin_q"]), "other_in_value": m(a["oin_v"]),
                     "in_qty": _qty(in_q), "in_value": m(in_v),
                     "sales_qty": _qty(a["sale_q"]), "sales_cost": m(a["sale_c"]), "sales_value": m(a["sale_v"]),
                     "other_out_qty": _qty(a["oout_q"]), "other_out_cost": m(a["oout_c"]),
                     "out_qty": _qty(out_q), "out_cost": m(out_c),
                     "closing_qty": _qty(cq), "closing_rate": _rate(cv, cq), "closing_value": m(cv)})
    rows.sort(key=lambda r: r["stock_item"].casefold())
    sums = ("opening_value", "made_value", "return_value", "other_in_value", "in_value", "sales_cost", "sales_value",
            "other_out_cost", "out_cost", "closing_value")
    return {"from": str(from_date), "to": str(to_date), "stores": stores, "store": store, "rows": rows,
            "total": {k: m(sum((Decimal(r[k]) for r in rows), ZERO)) for k in sums}}
