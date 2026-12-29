"""What a merchant takes away or should know about: the full history as CSV, and payments that no open invoice explains.
Worked out from the invoices and the merchant's own wallet each time it is asked for; nothing extra is stored."""
import csv, io, re, time
from . import config, db, devtool, zip321

def _key(o): return (o["txid"], o["pool"], o["index"])

def _sorted_payments(mid):
    """(invoices, {invoice id: its payments}, payments that belong to no invoice). A payment belongs to the invoice it was
    counted for, or else to the one its memo or its address names. Each gets a "kind":
      counted   part of what paid the invoice
      extra     the invoice was already paid in full
      late      it came after Sotto stopped watching the expired invoice
      pending   the next scan will count it"""
    invoices = db.q("SELECT * FROM invoices WHERE merchant_id=? ORDER BY created, id", (mid,))
    counted = {(r["txid"], r["pool"], r["idx"]): r["invoice_id"] for r in
               db.q("SELECT s.* FROM seen_outputs s JOIN invoices i ON i.id = s.invoice_id WHERE i.merchant_id=?", (mid,))}
    outs = sorted((o for o in devtool.received(mid) if o["height"]), key=lambda o: (o["height"], _key(o)))
    by_id = {r["id"]: r for r in invoices}; by_addr = {r["address"]: r for r in invoices}
    mine = {r["id"]: [] for r in invoices}; total = dict.fromkeys(mine, 0); rest = []
    given_up = int(time.time()) - config.LATE_WINDOW
    for o in sorted(outs, key=lambda o: _key(o) not in counted):   # what was counted first, each group in chain order
        was_counted = _key(o) in counted
        if was_counted: inv = by_id[counted[_key(o)]]
        else: inv = (by_id.get(o["memo"][3:].strip()) if o["memo"].startswith("zc:") else None) or by_addr.get(o["address"])
        if inv is None:
            if o["address"] or o["pool"] == 0: rest.append(o)   # a shielded output without an address is change, see devtool.moved_out
            continue
        if total[inv["id"]] >= inv["amount_zat"] or (inv["status"] == "paid" and not was_counted): kind = "extra"
        elif was_counted: kind = "counted"
        elif inv["status"] == "expired" and inv["expires"] <= given_up: kind = "late"
        else: kind = "pending"
        if was_counted: total[inv["id"]] += o["value"]
        mine[inv["id"]].append({**o, "kind": kind})
    for l in mine.values(): l.sort(key=lambda o: o["height"])
    return invoices, mine, rest

COLUMNS = ["invoice", "created_utc", "status", "label", "order_ref", "invoice_amount", "payment_amount", "currency",
           "payment_time_utc", "payment_note", "txid", "block", "address"]
NOTES = {"counted": "", "extra": "extra: the invoice was already paid", "late": "late: not counted for the invoice",
         "pending": "just arrived: not counted yet"}

def _utc(t): return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t)) if t else ""

def _text(s):
    """Free text for a cell. A spreadsheet runs a cell that starts like a formula, so those get a leading quote mark."""
    s = s or ""
    return "'" + s if s[:1] in "=+-@\t\r" and s else s

def export_csv(mid):
    """Every invoice, oldest first, one row per payment. An invoice's amount stands on its first row only, so both
    amount columns can be added up. Starts with a byte order mark, which Excel needs to read UTF-8."""
    invoices, payments, _ = _sorted_payments(mid)
    f = io.StringIO(); w = csv.writer(f); w.writerow(COLUMNS)
    for r in invoices:
        rows = payments[r["id"]]
        if r["received_zat"] and not any(o["kind"] in ("counted", "extra") for o in rows):
            # counted once, but not in the wallet right now: what the invoice itself remembers
            rows = [{"value": r["received_zat"], "time": r["paid_at"], "kind": "counted", "txid": r["txid"], "height": r["mined_height"]}] + rows
        for n, o in enumerate(rows or [None]):
            w.writerow([r["id"], _utc(r["created"]), r["status"], _text(r["label"]), _text(r["order_ref"]),
                        zip321.zat_to_zec(r["amount_zat"]) if n == 0 else "", zip321.zat_to_zec(o["value"]) if o else "", config.TICKER,
                        *([_utc(o["time"]), NOTES[o["kind"]], o["txid"], o["height"]] if o else [""] * 4), r["address"]])
    return f.getvalue().encode("utf-8-sig")

def file_name(shop):
    slug = re.sub(r"[^a-z0-9]+", "-", shop.lower()).strip("-")
    return "-".join(x for x in ("sotto", slug, time.strftime("%Y-%m-%d", time.gmtime())) if x) + ".csv"

def alerts(mid):
    """Payments on an invoice that did not need them, and signs that the account is used for more than Sotto.

    Money going out proves little by itself: moving the takings or refunding a customer looks the same. The signs are
    money coming in that no invoice asked for, and more money going out than the invoices ever brought in.
    About that other activity only counts and dates are given: an API key is for the shop, not for the whole account."""
    synced = devtool.synced_to(mid)
    if synced is None: return {"synced_to": None, "invoice_payments": [], "other_activity": None, "check_account": False}
    invoices, payments, other = _sorted_payments(mid); out = devtool.moved_out(mid)
    again = [{"invoice": r["id"], "label": r["label"], "order_ref": r["order_ref"], "kind": o["kind"], "amount": zip321.zat_to_zec(o["value"]),
              "amount_zat": o["value"], "ticker": config.TICKER, "txid": o["txid"], "time": o["time"]}
             for r in invoices for o in payments[r["id"]] if o["kind"] in ("extra", "late")]
    # in chain order, and within a block what came in first
    moves = sorted([(o["height"], 0, o["value"]) for l in payments.values() for o in l] + [(o["height"], 1, -o["value"]) for o in out])
    left = 0; more_out = any(o["older"] for o in out)
    for _, _, v in moves:
        left += v; more_out = more_out or left < 0
    last = lambda l: max((o["time"] or 0 for o in l), default=0) or None
    return {"synced_to": synced, "invoice_payments": sorted(again, key=lambda a: a["time"] or 0, reverse=True),
            "other_activity": {"payments_in": len(other), "last_in": last(other), "payments_out": len(out), "last_out": last(out),
                               "more_out_than_invoices_in": more_out},
            "check_account": bool(other) or more_out}
