"""Tally XML-over-HTTP client (PRD §6.2). Only supported interfaces are used; no file access."""
import threading
import time
from dataclasses import dataclass
from datetime import date

import httpx

from app.connectors.tally import codec
from app.connectors.tally import xmlutil as X
from app.connectors.tally.errors import ErrorCode, TallyError, classify_tally_message
from app.core.config import settings

RETRY_PAUSE = 10        # seconds before asking a busy Tally for a batch once more
MIN_SPLIT = 25          # a batch Tally could not answer in time is asked for in halves, down to this size


def _records(root, tag_name: str):
    """Collection records only – Tally's <CMPINFO> summary reuses the same tag names for counts."""
    return (el for el in root.iter(tag_name) if len(el) or el.get("NAME"))


@dataclass
class Exchange:
    request_xml: str
    response_xml: str
    duration_ms: int


class _Gate:
    """One per Tally address: our requests take turns, and after a timeout we wait for Tally to recover."""

    def __init__(self):
        self.lock = threading.Lock()
        self.recovering = False     # a request timed out; Tally may still be working on it


_gates: dict[str, _Gate] = {}
_gates_lock = threading.Lock()


def _gate(url: str) -> _Gate:
    with _gates_lock:
        return _gates.setdefault(url, _Gate())


class TallyClient:
    def __init__(self, host: str, port: int, company: str, *, timeout: float | None = None,
                 transport: httpx.BaseTransport | None = None):
        self.url = f"http://{host}:{port}"
        self.company = company
        self.timeout = timeout or settings.tally_timeout
        self._http = httpx.Client(timeout=httpx.Timeout(self.timeout, connect=5.0), transport=transport)
        self.last: Exchange | None = None
        self.extra_fetch: list[str] = []      # custom (TDL) fields asked for with every voucher

    def close(self) -> None:
        self._http.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # ------------------------------------------------------------ transport

    def post(self, xml: str) -> str:
        gate = _gate(self.url)
        if not gate.lock.acquire(timeout=settings.tally_queue_seconds):
            raise TallyError(ErrorCode.CONNECTIVITY, "Tally is still busy with an earlier request from Tally Cloud. "
                             "Nothing more was sent; it continues later.", request_xml=xml)
        try:
            self._wait_for_recovery(gate, xml)
            return self._send(xml, gate)
        finally:
            gate.lock.release()

    def _wait_for_recovery(self, gate: _Gate, xml: str) -> None:
        """After a timeout, send nothing until Tally answers again: a request queued behind the one it is
        still working on is what makes Tally hang."""
        if not gate.recovering:
            return
        deadline = time.monotonic() + settings.tally_recovery_seconds
        while True:
            try:
                if self._http.get(self.url, timeout=5.0).status_code == 200:
                    gate.recovering = False
                    return
            except httpx.HTTPError:
                pass
            if time.monotonic() >= deadline:
                raise TallyError(ErrorCode.CONNECTIVITY, "Tally has not finished an earlier request yet and does "
                                 "not answer. Nothing more was sent; sync continues once Tally is free.",
                                 request_xml=xml)
            time.sleep(5)

    def _send(self, xml: str, gate: _Gate) -> str:
        started = time.monotonic()
        try:
            # Plain ASCII with character references (Ø -> &#216;): Tally does not read UTF-8 bytes as such,
            # so a name like "STICKER (Ø57 mm)" sent as UTF-8 is "not found" (checked live, Nov 2026).
            resp = self._http.post(self.url, content=xml.encode("ascii", "xmlcharrefreplace"),
                                   headers={"Content-Type": "text/xml;charset=utf-8"},
                                   timeout=httpx.Timeout(self.timeout, connect=5.0))   # may grow for large companies
        except httpx.ConnectError as exc:
            raise TallyError(ErrorCode.CONNECTIVITY, f"Cannot reach Tally at {self.url}: {exc}", request_xml=xml)
        except httpx.TimeoutException as exc:
            if not isinstance(exc, httpx.ConnectTimeout):
                gate.recovering = True      # Tally is probably still working on this request
            # A write may have been applied even though we never saw the answer.
            raise TallyError(ErrorCode.CONNECTIVITY, f"Tally timed out after {self.timeout}s: {exc!r}",
                             outcome_unknown=not isinstance(exc, httpx.ConnectTimeout), request_xml=xml)
        except httpx.HTTPError as exc:
            raise TallyError(ErrorCode.CONNECTIVITY, f"HTTP error talking to Tally: {exc!r}",
                             outcome_unknown=True, request_xml=xml)
        text = X.decode_response(resp.content)
        self.last = Exchange(xml, text, int((time.monotonic() - started) * 1000))
        if resp.status_code != 200:
            raise TallyError(ErrorCode.CONNECTIVITY, f"Tally returned HTTP {resp.status_code}",
                             request_xml=xml, response_xml=text)
        return text

    # ------------------------------------------------------------ reads

    def ping(self) -> str:
        try:
            resp = self._http.get(self.url, timeout=5.0)
        except httpx.ReadTimeout:
            raise TallyError(ErrorCode.CONNECTIVITY, f"Tally at {self.url} accepted the connection but did not respond "
                                                     "within 5 s (it is open but busy or frozen)")
        except httpx.ConnectError:
            raise TallyError(ErrorCode.CONNECTIVITY, f"Nothing is listening at {self.url} (TallyPrime is not running, "
                                                     "or its XML server is off or on another port)")
        except httpx.HTTPError as exc:
            raise TallyError(ErrorCode.CONNECTIVITY, f"Cannot reach Tally at {self.url}: {exc!r}")
        return resp.text.strip()

    def list_companies(self) -> list[dict]:
        xml = codec.export_collection("Company", ["NAME", "GUID", "STARTINGFROM", "BOOKSFROM"], None)
        root = X.parse(self.post(xml))
        return [
            {"name": X.clean_name(c.get("NAME") or X.txt(c, "NAME")), "guid": X.txt(c, "GUID"),
             "starting_from": str(X.parse_date(X.txt(c, "STARTINGFROM")) or ""),
             "books_from": str(X.parse_date(X.txt(c, "BOOKSFROM")) or "")}
            for c in _records(root, "COMPANY")
        ]

    def _collection(self, ctype: str, tag_name: str, fetch: list[str], formula: str | None = None,
                    from_date: date | None = None, to_date: date | None = None):
        xml = codec.export_collection(ctype, fetch, self.company, formula=formula,
                                      from_date=from_date, to_date=to_date)
        text = self.post(xml)
        root = X.parse(text)
        self._check_company(root, text)
        return _records(root, tag_name)

    def _check_company(self, root, text: str) -> None:
        line_errors = [e.text for e in root.iter("LINEERROR") if e.text]
        if line_errors:
            msg = "; ".join(line_errors)
            raise TallyError(classify_tally_message(msg), msg, response_xml=text)

    def masters(self, ctype: str, fetch: list[str], *, since_alter_id: int | None = None,
                name: str | None = None) -> list[dict]:
        formula = f"$AlterID > {int(since_alter_id)}" if since_alter_id else None
        if name is not None:
            formula = '$Name = "' + name.replace('"', "") + '"'
        return [codec.parse_master(el) for el in self._collection(ctype, ctype.upper().replace(" ", ""), fetch, formula)]

    def stock_item_closing(self, name: str, from_date: date, to_date: date) -> dict | None:
        """One stock item's closing quantity, rate and value as Tally values it on to_date (its own costing
        method). One small request: only this item, three fields."""
        text = self.post(codec.export_object("Stock Item", name, ["Name", "ClosingBalance", "ClosingRate", "ClosingValue"],
                                             self.company, from_date=from_date, to_date=to_date))
        root = X.parse(text)
        self._check_company(root, text)
        el = next(root.iter("STOCKITEM"), None)
        if el is None:
            return None
        qty, _ = X.quantity(X.txt(el, "CLOSINGBALANCE"))
        return {"closing_qty": qty, "closing_rate": X.rate(X.txt(el, "CLOSINGRATE")) if X.txt(el, "CLOSINGRATE") else None,
                "closing_value": -X.amount(X.txt(el, "CLOSINGVALUE")) if X.txt(el, "CLOSINGVALUE") else None}

    def day_book(self, day) -> list:
        """Tally's Day Book for one day, as Tally exports it (with every custom field): VOUCHER elements."""
        text = self.post(codec.export_day_book(self.company, day))
        root = X.parse(text)
        self._check_company(root, text)
        return list(root.iter("VOUCHER"))

    def stock_item_boms(self) -> dict[str, list[dict]]:
        """Every stock item that has a BOM, with its BOMs (one request; items without one are not sent)."""
        els = self._collection("StockItem", "STOCKITEM", ["NAME", "MULTICOMPONENTLIST"], "$$NumItems:MultiComponentList > 0")
        out = {}
        for el in els:
            name, bom = X.clean_name(el.get("NAME") or X.txt(el, "NAME")), codec.parse_bom(el)
            if name and bom:
                out[name] = bom
        return out

    def vouchers(self, *, master_id: int | None = None, remote_id: str | None = None,
                 formula: str | None = None, fetch: list[str] | None = None) -> list[codec.TallyVoucher]:
        """Full vouchers matching one filter. There is deliberately no date range: Tally ignores it."""
        if formula is None and master_id is not None:
            formula = f"$MasterID = {int(master_id)}"
        elif formula is None and remote_id is not None:
            formula = f'$RemoteID = "{remote_id}"'
        if formula is None:
            raise ValueError("refusing to export every voucher with its lines in one request")
        fetch = fetch or codec.VOUCHER_FETCH + [t for t in self.extra_fetch if t not in codec.VOUCHER_FETCH]
        els = self._collection("Voucher", "VOUCHER", fetch, formula)
        return [codec.parse_voucher(el) for el in els]

    # Measured on a 40k-voucher company (Nov 2026): Tally ignores SVFROMDATE/SVTODATE for Voucher
    # collections and walks every voucher for any filter (~15 s), and a full voucher is ~37 KB of XML.
    # So never ask for "all vouchers with lines"; find what changed with a header-only index, then
    # fetch those in small MasterID-range batches.

    def company_counters(self) -> dict:
        """Tally's company-wide last AlterIDs for vouchers and masters. Costs milliseconds."""
        xml = codec.export_collection("Company", ["NAME", "ALTVCHID", "ALTMSTID"], self.company,
                                      formula='$Name = "' + self.company.replace('"', "") + '"')
        el = next(_records(X.parse(self.post(xml)), "COMPANY"), None)

        def num(tag):
            v = X.txt(el, tag) if el is not None else None
            return int(v) if v and v.strip().lstrip("-").isdigit() else None
        return {"alt_vch_id": num("ALTVCHID"), "alt_mst_id": num("ALTMSTID")}

    def voucher_index(self, formula: str | None = None) -> list[codec.VoucherRef]:
        """MasterID, AlterID and date of matching vouchers, without their lines."""
        els = self._collection("Voucher", "VOUCHER", ["MASTERID", "ALTERID", "DATE"], formula)
        return [codec.VoucherRef(int(X.txt(e, "MASTERID") or 0), int(X.txt(e, "ALTERID") or 0),
                                 X.parse_date(X.txt(e, "DATE"))) for e in els]

    def vouchers_in_batches(self, master_ids, *, extra: str | None = None, batch_size: int | None = None,
                            pause: float | None = None, max_size: int | None = None, max_bytes: int | None = None):
        """Yield full vouchers for the given MasterIDs, one MasterID range per request.

        Kind to Tally, which builds each reply in memory and serves the people working in it meanwhile:
        - with max_bytes, the batch is sized from the replies so far so that one stays about that big
          (never above max_size); heavy inventory vouchers then come fewer per request;
        - after each request Tally rests a share of the time it took (sync_tally_rest_ratio);
        - a request Tally does not answer in time is asked for again in halves instead of whole."""
        ids = sorted(set(master_ids))
        size = max(1, batch_size or settings.sync_voucher_batch_size)
        cap = max(size, max_size or size)
        pause = settings.sync_voucher_batch_pause if pause is None else pause
        i, rest, retried = 0, 0.0, False
        while i < len(ids):
            part = ids[i:i + size]
            if rest:
                time.sleep(rest)    # let people working in Tally get a turn, and Tally free its memory
            formula = f"$MasterID >= {part[0]} AND $MasterID <= {part[-1]}" + (f" AND {extra}" if extra else "")
            started = time.monotonic()
            try:
                got = self.vouchers(formula=formula)
            except TallyError as exc:
                # Tally busy or short of memory (someone running a heavy report, a reply too large): ask for
                # less at once after a pause, and once more at the smallest size, before stopping the sync.
                if exc.code != ErrorCode.CONNECTIVITY or (retried and len(part) <= MIN_SPLIT):
                    raise
                if len(part) > MIN_SPLIT:
                    size = max(MIN_SPLIT, len(part) // 2)
                    cap = size
                else:
                    retried = True
                time.sleep(RETRY_PAUSE)
                rest = 0.0
                continue
            took = time.monotonic() - started
            retried = False
            i += len(part)
            if max_bytes and got and self.last is not None:
                per_voucher = max(1, len(self.last.response_xml) // len(got))
                size = max(1, min(cap, max_bytes // per_voucher))
            rest = max(pause, settings.sync_tally_rest_ratio * took) if i < len(ids) else 0.0
            wanted = set(part)
            yield [v for v in got if v.master_id in wanted]

    # ------------------------------------------------------------ writes

    def import_data(self, report: str, body: str) -> codec.ImportResult:
        xml = codec.import_envelope(report, self.company, body)
        text = self.post(xml)
        result = codec.parse_import_response(text)
        if not result.ok:
            msg = "; ".join(result.line_errors) or f"Tally reported {result.errors} error(s)"
            raise TallyError(classify_tally_message(msg), msg, request_xml=xml, response_xml=text)
        return result
