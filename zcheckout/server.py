"""Sotto: HTTP API and static files for the checkout (Pay) and the network view (Pulse). Run: python3 -m zcheckout.server"""
import hashlib, json, os, secrets, shutil, time, re, traceback
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse
from . import config, db, devtool, pulse, records, watcher, zip321

PUBLIC = os.path.join(os.path.dirname(os.path.dirname(__file__)), "public")
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon",
         ".webmanifest": "application/manifest+json", ".txt": "text/plain; charset=utf-8"}
ID = re.compile(r"^[A-Za-z0-9]{6,32}$")
SIGNUPS = {}

def new_id(n=10):
    a = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(a) for _ in range(n))

def hkey(k): return hashlib.sha256(k.encode()).hexdigest()

def invoice_view(r, public=False):
    """An invoice as the API gives it. Anyone with the payment link sees the public one: no order reference in it."""
    memo = r["memo"]
    return {"id": r["id"], "label": r["label"], **({} if public else {"order_ref": r["order_ref"]}), "status": r["status"],
            "amount": zip321.zat_to_zec(r["amount_zat"]), "amount_zat": r["amount_zat"], "ticker": config.TICKER,
            "received": zip321.zat_to_zec(r["received_zat"]), "address": r["address"], "memo": memo,
            "uri": zip321.uri(r["address"], r["amount_zat"], memo, r["label"] or None),
            "txid": r["txid"], "confirmations": r["confirmations"], "needed": config.CONFIRMATIONS,
            "created": r["created"], "expires": r["expires"], "paid_at": r["paid_at"], "network": config.NETWORK}

class H(BaseHTTPRequestHandler):
    server_version = "zcheckout"
    def log_message(self, *a): pass
    def send(self, code, obj=None, raw=None, ctype="application/json", headers=()):
        body = raw if raw is not None else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("content-type", ctype); self.send_header("content-length", str(len(body)))
        self.send_header("cache-control", "public, max-age=86400" if ctype.startswith("image/") else "no-store")
        self.send_header("x-content-type-options", "nosniff"); self.send_header("referrer-policy", "no-referrer")
        for h in headers: self.send_header(*h)
        self.end_headers()
        if self.command != "HEAD": self.wfile.write(body)
    def body(self):
        n = int(self.headers.get("content-length") or 0)
        if not 0 <= n <= 20000: raise ValueError("size")
        b = json.loads(self.rfile.read(n) or b"{}")
        if not isinstance(b, dict): raise ValueError("not an object")
        json.dumps(b, ensure_ascii=False).encode()   # half a surrogate pair is fine for JSON, but no database takes it
        return b
    def merchant(self):
        k = (self.headers.get("authorization") or "").removeprefix("Bearer ").strip()
        return db.q("SELECT * FROM merchants WHERE key_hash=?", (hkey(k),), one=True) if k else None

    def do_GET(self):
        u = urlparse(self.path); p = u.path
        if p == "/api/health":
            return self.send(200, {"network": config.NETWORK, "ticker": config.TICKER, "tip": watcher.STATE["tip"],
                                   "last_scan": watcher.STATE["last"], "error": watcher.STATE["error"]})
        if p == "/api/pulse":
            return self.send(200, pulse.pulse())
        if p.startswith("/api/invoices/"):
            i = p.rsplit("/", 1)[-1]
            r = db.q("SELECT * FROM invoices WHERE id=?", (i,), one=True) if ID.match(i) else None
            return self.send(200, invoice_view(r, public=True)) if r else self.send(404, {"error": "not found"})
        if p == "/api/invoices":
            m = self.merchant()
            if not m: return self.send(401, {"error": "api key"})
            rows = db.q("SELECT * FROM invoices WHERE merchant_id=? ORDER BY created DESC LIMIT 200", (m["id"],))
            total = db.q("SELECT COUNT(*) AS n FROM invoices WHERE merchant_id=?", (m["id"],), one=True)["n"]
            return self.send(200, {"merchant": {"id": m["id"], "name": m["name"], "webhook": m["webhook"]},
                                   "total": total, "invoices": [invoice_view(r) for r in rows]})
        if p in ("/api/export", "/api/alerts"):
            m = self.merchant()
            if not m: return self.send(401, {"error": "api key"})
            one = devtool.lock("records " + m["id"])   # one at a time for a merchant: each reads the whole wallet
            if not one.acquire(timeout=10): return self.send(429, {"error": "the payment records are already being read, please try again in a minute"})
            try: made = records.alerts(m["id"]) if p == "/api/alerts" else records.export_csv(m["id"])
            except Exception:   # never a file with payments missing
                traceback.print_exc()
                return self.send(503, {"error": "the payment records cannot be read right now, please try again in a minute"})
            finally: one.release()
            if p == "/api/alerts": return self.send(200, made)
            return self.send(200, raw=made, ctype="text/csv; charset=utf-8",
                             headers=[("content-disposition", f'attachment; filename="{records.file_name(m["name"])}"')])
        if p == "/api/merchant":
            m = self.merchant()
            if not m: return self.send(401, {"error": "api key"})
            return self.send(200, {k: m[k] for k in ("id", "name", "address", "webhook", "webhook_secret", "created")})
        # static: /pay/<id> and /merchant are single pages
        if p.startswith("/pay/"): p = "/pay.html"
        if p == "/merchant": p = "/merchant.html"
        if p == "/pulse": p = "/pulse.html"
        if p == "/": p = "/index.html"
        f = os.path.normpath(os.path.join(PUBLIC, p.lstrip("/")))
        if not f.startswith(PUBLIC) or not os.path.isfile(f): return self.send(404, {"error": "not found"})
        with open(f, "rb") as fh: raw = fh.read()
        # link previews need full addresses: pages write __ORIGIN__ where the public site address goes
        if f.endswith(".html"): raw = raw.replace(b"__ORIGIN__", config.PUBLIC_URL.rstrip("/").encode())
        # no other site may show the dashboard inside its own page and lead a merchant's clicks. A shop may embed a payment page
        return self.send(200, raw=raw, ctype=TYPES.get(os.path.splitext(f)[1], "application/octet-stream"),
                         headers=[("x-frame-options", "DENY")] if p == "/merchant.html" else [])

    do_HEAD = do_GET   # link preview bots often ask for the headers first

    def do_DELETE(self):
        if urlparse(self.path).path != "/api/merchant": return self.send(404, {"error": "not found"})
        m = self.merchant()
        if not m: return self.send(401, {"error": "api key"})
        watcher.delete_merchant(m["id"])
        return self.send(200, {"deleted": m["id"], "note": "The API key and invoices are gone. The wallet files, viewing key included, go within minutes."})

    def do_POST(self):
        p = urlparse(self.path).path
        try: b = self.body()
        except Exception: return self.send(400, {"error": "bad json"})
        if p == "/api/merchants":
            # every merchant is a wallet this server syncs: a public demo caps the total and the rate per visitor
            # the visitor: Cloudflare sets CF-Connecting-IP, nginx sets X-Real-IP (and clears CF-Connecting-IP)
            ip = self.headers.get("cf-connecting-ip") or self.headers.get("x-real-ip") or self.client_address[0]
            now = time.time(); SIGNUPS[ip] = [t for t in SIGNUPS.get(ip, []) if now - t < 3600]
            if len(SIGNUPS[ip]) >= config.SIGNUPS_PER_IP_HOUR: return self.send(429, {"error": "too many sign-ups, try again later"})
            if (db.q("SELECT COUNT(*) AS n FROM merchants", one=True)["n"]) >= config.MAX_MERCHANTS:
                return self.send(503, {"error": "sign-ups are full for now, please try again later"})
            SIGNUPS[ip].append(now)
            name = str(b.get("name") or "").strip()[:60]; ufvk = str(b.get("ufvk") or "").strip()
            hook = str(b.get("webhook") or "").strip()[:300] or None
            if not name or not re.fullmatch("(" + "|".join(config.UFVK_PREFIXES) + r")[0-9a-z]{100,2000}", ufvk):
                return self.send(400, {"error": f"name and a unified full viewing key ({'... or '.join(config.UFVK_PREFIXES)}...) are required"})
            if hook and not hook.startswith("https://"): return self.send(400, {"error": "webhook must be https"})
            # An invoice must be payable from any funds. Since NU8 no new value may enter Sapling (ZIP 219), so an address
            # needs an Orchard receiver, and it only has one if the key has an Orchard part
            try: parts = devtool.key_parts(ufvk)
            except Exception: return self.send(503, {"error": "the viewing key could not be checked, please try again"})
            if not parts: return self.send(400, {"error": "This viewing key cannot be read. Please copy it again. If that does not help, it is in a newer format than Sotto knows."})
            if "Orchard" not in parts:
                return self.send(400, {"error": "This viewing key has no Orchard part, so most customers could not pay your invoices. "
                                                "Make a new account in a wallet that supports Orchard, and use the key of that account."})
            mid = new_id(12); key = "zck_" + secrets.token_urlsafe(24)
            try:
                devtool.init_view_only(mid, name, ufvk)
                addr = devtool.first_address(mid); secret = db.new_webhook_secret()
                db.x("INSERT INTO merchants (id, name, key_hash, address, webhook, created, webhook_secret) VALUES (?,?,?,?,?,?,?)",
                     (mid, name, hkey(key), addr, hook, int(time.time()), secret))
            except Exception as e:
                shutil.rmtree(devtool.wallet_dir(mid), ignore_errors=True)   # the key is in it, and nobody could delete it later
                print("sign-up failed: " + str(e).replace(ufvk, "<viewing key>")[:300], flush=True)
                return self.send(503, {"error": "Your checkout could not be set up right now, and nothing was kept. Please try again in a minute."})
            return self.send(201, {"merchant_id": mid, "api_key": key, "address": addr, "webhook_secret": secret if hook else None,
                                   "note": "Keep the api_key: it is shown once. The viewing key cannot spend, but it shows this account's payments in and out."})
        if p == "/api/invoices":
            m = self.merchant()
            if not m: return self.send(401, {"error": "api key"})
            try:
                zec = str(b.get("amount")).strip()
                if not re.fullmatch(r"\d{1,6}(\.\d{1,8})?", zec): raise ValueError
                whole, _, frac = zec.partition("."); zat = int(whole) * 100_000_000 + int((frac + "00000000")[:8])
                if zat <= 0: raise ValueError
            except Exception:
                return self.send(400, {"error": "amount in ZEC, up to 8 decimals"})
            if len(watcher.watched(m["id"], "id")) >= config.MAX_WATCHED:
                return self.send(429, {"error": f"This shop has {config.MAX_WATCHED} unpaid invoices from the last days, which is the most Sotto follows at a time."})
            iid = new_id(10); now = int(time.time())
            try: addr = devtool.new_address(m["id"])
            except Exception as e:   # never another address in its place: the shop would share a link that may not be payable
                print(f"no invoice address for merchant {m['id']}: {str(e)[:300]}", flush=True)
                return self.send(503, {"error": "No address could be made for this invoice, so it was not created. Please try again."})
            db.x("INSERT INTO invoices (id, merchant_id, label, order_ref, amount_zat, address, memo, created, expires) VALUES (?,?,?,?,?,?,?,?,?)",
                 (iid, m["id"], str(b.get("label") or "")[:80] or None, str(b.get("order_ref") or "")[:80] or None,
                  zat, addr, "zc:" + iid, now, now + config.INVOICE_TTL))
            r = db.q("SELECT * FROM invoices WHERE id=?", (iid,), one=True)
            v = invoice_view(r); v["pay_url"] = (config.PUBLIC_URL.rstrip("/") + "/pay/" + iid) if config.PUBLIC_URL else "/pay/" + iid
            return self.send(201, v)
        return self.send(404, {"error": "not found"})

def main():
    db.db(); watcher.start(); pulse.start()
    s = ThreadingHTTPServer(("127.0.0.1", config.PORT), H)
    print(f"zcheckout on 127.0.0.1:{config.PORT} ({config.NETWORK})", flush=True)
    s.serve_forever()

if __name__ == "__main__":
    main()
