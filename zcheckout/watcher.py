"""Syncs each merchant's view-only wallet and matches received outputs to open invoices.
Match order: the invoice's own memo ("zc:<id>"), then the invoice's own diversified address."""
import http.client, ipaddress, json, socket, ssl, threading, time, traceback
from urllib.parse import urlsplit
from . import config, db, devtool

def _webhook(m, inv):
    if not m["webhook"]: return True
    body = json.dumps({"event": "invoice.paid", "invoice": inv["id"], "order_ref": inv["order_ref"],
                       "amount_zat": inv["amount_zat"], "received_zat": inv["received_zat"], "txid": inv["txid"],
                       "confirmations": inv["confirmations"], "network": config.NETWORK}).encode()
    try:
        _post(m["webhook"], body)
        return True
    except Exception:
        return False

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

def _post(url, body, timeout=10):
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
                     headers={"content-type": "application/json", "user-agent": "Sotto-webhook"})
        status = conn.getresponse().status
    finally:
        conn.close(); sock.close()
    if not 200 <= status < 300: raise RuntimeError(f"webhook answered {status}")

# Expired invoices stay watched for a while: a payment that lands late is still the merchant's money and must show up.
WATCHED = "(status IN ('open','seen','underpaid') OR (status = 'expired' AND expires > ?))"

def late_cutoff():
    return int(time.time()) - config.LATE_WINDOW

def scan_merchant(m):
    devtool.sync(m["id"])
    tip = devtool.tip(m["id"])
    outs = devtool.received(m["id"])
    open_inv = {r["id"]: r for r in db.q("SELECT * FROM invoices WHERE merchant_id=? AND " + WATCHED, (m["id"], late_cutoff()))}
    by_addr = {r["address"]: r for r in open_inv.values()}
    for o in outs:
        if db.q("SELECT 1 FROM seen_outputs WHERE txid=? AND pool=? AND idx=?", (o["txid"], o["pool"], o["index"]), one=True):
            continue
        inv = None
        if o["memo"].startswith("zc:"):
            inv = open_inv.get(o["memo"][3:].strip())
        if inv is None and o["address"]:
            inv = by_addr.get(o["address"])
        if inv is None: continue
        db.x("INSERT OR IGNORE INTO seen_outputs VALUES (?,?,?,?)", (o["txid"], o["pool"], o["index"], inv["id"]))
        db.x("UPDATE invoices SET received_zat = received_zat + ?, txid = ?, mined_height = ? WHERE id = ?",
             (o["value"], o["txid"], o["height"], inv["id"]))
    now = int(time.time())
    for inv in db.q("SELECT * FROM invoices WHERE merchant_id=? AND " + WATCHED, (m["id"], late_cutoff())):
        conf = (tip - inv["mined_height"] + 1) if inv["mined_height"] else 0
        if inv["received_zat"] >= inv["amount_zat"]:
            status = "paid" if conf >= config.CONFIRMATIONS else "seen"
        elif inv["received_zat"] > 0:
            status = "underpaid"
        elif now > inv["expires"]:
            status = "expired"
        else:
            status = "open"
        db.x("UPDATE invoices SET status=?, confirmations=?, paid_at=CASE WHEN ?='paid' THEN ? ELSE paid_at END WHERE id=?",
             (status, conf, status, now, inv["id"]))
    for inv in db.q("SELECT * FROM invoices WHERE merchant_id=? AND status='paid' AND webhook_sent=0", (m["id"],)):
        if _webhook(m, inv): db.x("UPDATE invoices SET webhook_sent=1 WHERE id=?", (inv["id"],))
    return tip

STATE = {"tip": None, "last": None, "error": None}
BACKUP = {"at": 0}
BACKUP_EVERY = 6 * 3600  # consistent sqlite copies in DATA/backup for the nightly file backup

def loop():
    while True:
        try:
            for m in db.q("SELECT * FROM merchants"):
                # only merchants with something to watch, to keep the light-wallet server load small
                if db.q("SELECT 1 FROM invoices WHERE merchant_id=? AND " + WATCHED, (m["id"], late_cutoff()), one=True):
                    STATE["tip"] = scan_merchant(m)
            STATE["last"] = int(time.time()); STATE["error"] = None
            if time.time() - BACKUP["at"] > BACKUP_EVERY:
                BACKUP["at"] = time.time()
                try: db.backup()
                except Exception: traceback.print_exc()
        except Exception as e:
            STATE["error"] = str(e)[:300]; traceback.print_exc()
        time.sleep(config.POLL)

def start():
    threading.Thread(target=loop, daemon=True, name="watcher").start()
