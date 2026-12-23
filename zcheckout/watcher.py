"""Syncs each merchant's view-only wallet and matches received outputs to open invoices.
Match order: the invoice's own memo ("zc:<id>"), then the invoice's own diversified address."""
import hashlib, hmac, http.client, ipaddress, json, os, shutil, socket, ssl, threading, time, traceback
from urllib.parse import urlsplit
from . import config, db, devtool

def _public_address(host, port):
    """The address to connect to, only if every address the name resolves to is public. A webhook is a URL chosen by
    a stranger: it must never reach this server's own services or a private network. The caller connects to exactly
    this address, so a second DNS answer cannot swap a private one in."""
    found = []
    for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        a = ipaddress.ip_address(info[4][0].split("%")[0])
        if a.version == 6 and a.ipv4_mapped: a = a.ipv4_mapped
        if not a.is_global: raise ValueError("webhook host resolves to a non-public address")
        found.append(info[4][0])
    if not found: raise ValueError("webhook host does not resolve")
    return found[0]

def _post(url, body, headers, timeout=10):
    """POST JSON to an https URL on a public address. Redirects are not followed: the endpoint must answer itself."""
    u = urlsplit(url)
    if u.scheme != "https" or not u.hostname: raise ValueError("webhook must be an https URL")
    port = u.port or 443
    ctx = ssl.create_default_context()
    sock = socket.create_connection((_public_address(u.hostname, port), port), timeout=timeout)
    conn = http.client.HTTPSConnection(u.hostname, port, timeout=timeout, context=ctx)
    try:
        conn.sock = ctx.wrap_socket(sock, server_hostname=u.hostname)
        conn.request("POST", (u.path or "/") + ("?" + u.query if u.query else ""), body=body,
                     headers={"content-type": "application/json", "user-agent": "Sotto-webhook", **headers})
        status = conn.getresponse().status
    finally:
        conn.close(); sock.close()
    if not 200 <= status < 300: raise RuntimeError(f"webhook answered {status}")

REORG_DEPTH = 100   # blocks: the wallet cannot rewind further than this, so a payment this deep is final

# Expired invoices stay watched for a while: a payment that lands late is still the merchant's money and must show up.
# Paid ones stay watched until a reorg can no longer undo the payment.
WATCHED = ("(status IN ('open','seen','underpaid') OR (status = 'expired' AND expires > ?)"
           f" OR (status = 'paid' AND confirmations < {REORG_DEPTH} AND paid_at > ?))")

def watched(merchant_id):
    cutoff = int(time.time()) - config.LATE_WINDOW
    return db.q("SELECT * FROM invoices WHERE merchant_id=? AND " + WATCHED, (merchant_id, cutoff, cutoff))

def _key(o): return (o["txid"], o["pool"], o["index"])

def scan_merchant(m):
    devtool.sync(m["id"])
    tip = devtool.tip(m["id"])
    # only what is in a block right now: when a reorg drops a transaction, the wallet keeps it but clears its height
    outs = [o for o in devtool.received(m["id"]) if o["height"]]
    invoices = watched(m["id"])
    unpaid = {r["id"]: r for r in invoices if r["status"] != "paid"}
    by_addr = {r["address"]: r for r in unpaid.values()}
    for o in outs:
        if db.q("SELECT 1 FROM seen_outputs WHERE txid=? AND pool=? AND idx=?", _key(o), one=True): continue
        inv = None
        if o["memo"].startswith("zc:"):
            inv = unpaid.get(o["memo"][3:].strip())
        if inv is None and o["address"]:
            inv = by_addr.get(o["address"])
        if inv is None: continue
        db.x("INSERT OR IGNORE INTO seen_outputs VALUES (?,?,?,?)", (*_key(o), inv["id"]))
    outs.sort(key=lambda o: o["height"])
    for inv in invoices: _update(m, inv, outs, tip)
    return tip

def _update(m, inv, outs, tip):
    """Works the invoice out again from the outputs on chain, so a reorg takes a payment back the same way it came."""
    mine = {(r["txid"], r["pool"], r["idx"]) for r in db.q("SELECT * FROM seen_outputs WHERE invoice_id=?", (inv["id"],))}
    now = int(time.time()); received = 0; txid = height = None
    for o in outs:
        if _key(o) not in mine: continue
        # confirmations count from the output that completes the amount, not from a later extra one
        if received < inv["amount_zat"]: txid, height = o["txid"], o["height"]
        received += o["value"]
    conf = max(tip - height + 1, 0) if height else 0
    # a light-wallet server that lags reports a lower tip: only a changed block can take confirmations away
    if height and height == inv["mined_height"]: conf = max(conf, inv["confirmations"])
    if received >= inv["amount_zat"]:
        status = "paid" if conf >= config.CONFIRMATIONS else "seen"
    elif received > 0:
        status = "underpaid"
    elif now > inv["expires"]:
        status = "expired"
    else:
        status = "open"
    paid_at = (inv["paid_at"] or now) if status == "paid" else None
    todo = [("UPDATE invoices SET status=?, received_zat=?, txid=?, mined_height=?, confirmations=?, paid_at=? WHERE id=?",
             (status, received, txid, height, conf, paid_at, inv["id"]))]
    if m["webhook"] and (status == "paid") != (inv["status"] == "paid"):
        n = db.q("SELECT COUNT(*) AS n FROM webhook_events WHERE invoice_id=?", (inv["id"],), one=True)["n"] + 1
        body = json.dumps({"id": f"{inv['id']}-{n}", "event": "invoice.paid" if status == "paid" else "invoice.reverted",
                           "invoice": inv["id"], "order_ref": inv["order_ref"], "status": status,
                           "amount_zat": inv["amount_zat"], "received_zat": received, "txid": txid,
                           "confirmations": conf, "network": config.NETWORK})
        # from the invoice row, so nothing is written when the merchant was deleted during this scan
        todo.append(("INSERT INTO webhook_events (invoice_id, n, body, created) SELECT id, ?, ?, ? FROM invoices WHERE id=?", (n, body, now, inv["id"])))
    db.together(todo)

WEBHOOK_GIVE_UP = 3 * 24 * 3600   # seconds an event is retried, with growing pauses up to an hour

def signature(secret, body, at):
    """The Sotto-Signature header: when it was sent, and an HMAC-SHA256 of "<time>.<body>" with the merchant's secret."""
    return f"t={at},v1=" + hmac.new(secret.encode(), f"{at}.".encode() + body, hashlib.sha256).hexdigest()

def deliver_webhooks():
    """Sends the events that are due. An invoice's events go in order: a later one waits for the one before it."""
    now = int(time.time()); since = now - WEBHOOK_GIVE_UP
    due = db.q("""SELECT e.*, m.webhook, m.webhook_secret FROM webhook_events e JOIN invoices i ON i.id = e.invoice_id JOIN merchants m ON m.id = i.merchant_id
                   WHERE e.delivered IS NULL AND e.next_try <= ? AND e.created > ? AND NOT EXISTS (
                     SELECT 1 FROM webhook_events p WHERE p.invoice_id = e.invoice_id AND p.n < e.n AND p.delivered IS NULL AND p.created > ?)
                   ORDER BY e.next_try""", (now, since, since))
    for e in due:
        where = (e["invoice_id"], e["n"])
        try:
            body = e["body"].encode()
            _post(e["webhook"], body, {"sotto-signature": signature(e["webhook_secret"], body, int(time.time()))})
            db.x("UPDATE webhook_events SET delivered=?, attempts=attempts+1 WHERE invoice_id=? AND n=?", (int(time.time()), *where))
        except Exception:
            pause = min(3600, 15 * 2 ** min(e["attempts"], 8))
            db.x("UPDATE webhook_events SET next_try=?, attempts=attempts+1 WHERE invoice_id=? AND n=?", (int(time.time()) + pause, *where))

def webhook_loop():
    while True:
        try: deliver_webhooks()
        except Exception: traceback.print_exc()
        time.sleep(5)

def delete_merchant(mid):
    """Forgets a merchant. The rows go now, all together. The wallet files go in the watcher's next pass: only the watcher
    knows that no sync is writing to them."""
    theirs = "(SELECT id FROM invoices WHERE merchant_id=?)"
    db.together([("DELETE FROM seen_outputs WHERE invoice_id IN " + theirs, (mid,)),
                 ("DELETE FROM webhook_events WHERE invoice_id IN " + theirs, (mid,)),
                 ("DELETE FROM invoices WHERE merchant_id=?", (mid,)),
                 ("DELETE FROM merchants WHERE id=?", (mid,)),
                 ("INSERT OR IGNORE INTO wallet_removals VALUES (?)", (mid,))])

def remove_wallets():
    gone = db.q("SELECT merchant_id FROM wallet_removals")
    if not gone: return
    for r in gone:
        path = devtool.wallet_dir(r["merchant_id"])
        if os.path.isdir(path): shutil.rmtree(path)
        db.x("DELETE FROM wallet_removals WHERE merchant_id=?", (r["merchant_id"],))
    # a scan that was running when the merchant left can have noted a payment after the rows were gone
    db.x("DELETE FROM seen_outputs WHERE invoice_id NOT IN (SELECT id FROM invoices)")
    db.empty_wal(); BACKUP["at"] = 0   # and a fresh copy in DATA/backup, without them

STATE = {"tip": None, "last": None, "error": None}
BACKUP = {"at": 0}
BACKUP_EVERY = 6 * 3600  # consistent sqlite copies in DATA/backup for the nightly file backup

def scan_all():
    """One pass over the merchants. One whose wallet fails is reported and skipped, so it cannot hold up the others."""
    scanned = failed = 0; error = None
    for m in db.q("SELECT * FROM merchants"):
        try:
            # only merchants with something to watch, to keep the light-wallet server load small
            if not watched(m["id"]): continue
            STATE["tip"] = scan_merchant(m); scanned += 1
        except Exception as e:
            failed += 1; error = error or str(e)[:300]
            print(f"scan failed for merchant {m['id']}", flush=True); traceback.print_exc()
    # every wallet failing is an outage: the time of the last good pass stays, and the health check sees it age
    if scanned or not failed: STATE["last"] = int(time.time())
    STATE["error"] = f"{failed} of {scanned + failed} merchants not scanned: {error}" if failed else None

def loop():
    while True:
        try:
            remove_wallets()
            scan_all()
            if time.time() - BACKUP["at"] > BACKUP_EVERY:
                BACKUP["at"] = time.time()
                try: db.backup()
                except Exception: traceback.print_exc()
        except Exception as e:
            STATE["error"] = str(e)[:300]; traceback.print_exc()
        time.sleep(config.POLL)

def start():
    threading.Thread(target=loop, daemon=True, name="watcher").start()
    threading.Thread(target=webhook_loop, daemon=True, name="webhooks").start()   # apart, so a slow shop cannot hold up the scan
