"""The payment cases, run through the real matching code with a fake chain. Run: python3 -m unittest discover tests"""
import contextlib, hashlib, hmac, http.client, io, json, os, sys, tempfile, threading, time, unittest

TMP = tempfile.TemporaryDirectory()
os.environ["ZC_DATA"] = TMP.name
os.environ.pop("ZC_CONFIRMATIONS", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from zcheckout import db, devtool, server, watcher

DAY = 86400

class Payments(unittest.TestCase):
    def setUp(self):
        for t in ("webhook_events", "seen_outputs", "invoices", "merchants", "wallet_removals"): db.x("DELETE FROM " + t)
        self.chain, self.tip, self.calls, self.sent, self.shop_up = {}, 100, [], [], True
        devtool.sync = lambda m: None
        devtool.tip = lambda m: self.tip
        devtool.received = lambda m: [dict(o) for o in self.chain.values()]
        watcher._post = self.post
        self.merchant("M")

    def post(self, url, body, headers, timeout=10):
        self.calls.append(json.loads(body)); self.sent.append((body, headers))
        if not self.shop_up: raise RuntimeError("webhook answered 500")

    def merchant(self, mid, webhook="https://shop.example/hook"):
        db.x("INSERT INTO merchants (id, name, key_hash, address, webhook, created, webhook_secret) VALUES (?,?,?,?,?,?,?)",
             (mid, mid, server.hkey("key-" + mid), "first", webhook, int(time.time()), "secret-" + mid))

    def invoice(self, iid, amount=100, expires_in=3600, mid="M"):
        now = int(time.time())
        db.x("INSERT INTO invoices (id, merchant_id, amount_zat, address, memo, created, expires) VALUES (?,?,?,?,?,?,?)",
             (iid, mid, amount, "addr-" + iid, "zc:" + iid, now, now + expires_in))

    def pay(self, txid, value, memo="", address=None, height=100):
        self.chain[txid] = {"txid": txid, "pool": 3, "index": 0, "value": value, "memo": memo, "address": address, "height": height}

    def scan(self, mid="M"):
        watcher.scan_merchant(db.q("SELECT * FROM merchants WHERE id=?", (mid,), one=True))

    def due_now(self): db.x("UPDATE webhook_events SET next_try=0")
    def deliver(self): self.due_now(); watcher.deliver_webhooks()
    def get(self, iid): return db.q("SELECT * FROM invoices WHERE id=?", (iid,), one=True)
    def check(self, iid, status, received): self.assertEqual((self.get(iid)["status"], self.get(iid)["received_zat"]), (status, received))
    def events(self): return [(c["id"], c["event"]) for c in self.calls]

    def test_seen_then_paid(self):
        self.invoice("A"); self.pay("t1", 100, "zc:A"); self.scan(); self.check("A", "seen", 100)
        self.tip = 101; self.scan(); self.check("A", "paid", 100)
        self.deliver(); self.deliver(); self.scan(); self.deliver()
        self.assertEqual(self.events(), [("A-1", "invoice.paid")])

    def test_partial_then_topped_up(self):
        self.invoice("A"); self.pay("t1", 40, "zc:A", height=90); self.scan(); self.check("A", "underpaid", 40)
        self.pay("t2", 60, "", "addr-A", height=100); self.scan(); self.check("A", "seen", 100)
        self.tip = 101; self.scan(); self.check("A", "paid", 100); self.assertEqual(self.get("A")["txid"], "t2")

    def test_overpaid(self):
        self.invoice("A"); self.pay("t1", 150, "zc:A", height=90); self.scan(); self.check("A", "paid", 150)
        self.deliver(); self.assertEqual((self.calls[0]["amount_zat"], self.calls[0]["received_zat"]), (100, 150))

    def test_extra_payment_does_not_restart_confirmations(self):
        self.invoice("A"); self.pay("t1", 100, "zc:A", height=99); self.pay("t2", 5, "zc:A", height=100)
        self.scan(); self.check("A", "paid", 105)

    def test_memo_reused_on_a_second_invoice(self):
        self.invoice("A"); self.invoice("B"); self.pay("t1", 100, "zc:A", "addr-B", height=90)
        self.scan(); self.check("A", "paid", 100); self.check("B", "open", 0)
        self.scan(); self.check("B", "open", 0)   # the same output never counts twice

    def test_memo_does_not_carry_the_amount(self):
        self.invoice("A", amount=500); self.pay("t1", 100, "zc:A", height=90); self.scan(); self.check("A", "underpaid", 100)

    def test_memo_of_another_merchant(self):
        self.merchant("N"); self.invoice("Z", mid="N"); self.pay("t1", 100, "zc:Z", height=90); self.scan(); self.check("Z", "open", 0)

    def test_late_payment(self):
        self.invoice("A", expires_in=-DAY); self.invoice("B", expires_in=-8 * DAY); self.scan(); self.check("A", "expired", 0)
        self.pay("t1", 100, "zc:A", height=90); self.pay("t2", 100, "zc:B", height=90); self.scan()
        self.check("A", "paid", 100); self.check("B", "expired", 0)

    def test_reorg_before_paid(self):
        for gone in ("cleared", "missing"):
            with self.subTest(gone):
                self.setUp(); self.invoice("A"); self.pay("t1", 100, "zc:A"); self.scan(); self.check("A", "seen", 100)
                if gone == "cleared": self.chain["t1"]["height"] = None
                else: del self.chain["t1"]
                self.tip = 105; self.scan(); self.check("A", "open", 0); self.assertIsNone(self.get("A")["txid"])
                self.deliver(); self.assertEqual(self.calls, [])

    def test_reorg_after_paid(self):
        self.invoice("A"); self.pay("t1", 100, "zc:A", height=99); self.scan(); self.deliver(); self.check("A", "paid", 100)
        self.chain["t1"]["height"] = None; self.scan(); self.deliver(); self.check("A", "open", 0)
        self.assertIsNone(self.get("A")["paid_at"])
        self.chain["t1"]["height"] = 101; self.tip = 101; self.scan(); self.check("A", "seen", 100)
        self.tip = 102; self.scan(); self.deliver(); self.check("A", "paid", 100)
        self.assertEqual(self.events(), [("A-1", "invoice.paid"), ("A-2", "invoice.reverted"), ("A-3", "invoice.paid")])

    def test_reorg_moves_paid_back_to_seen(self):
        self.invoice("A"); self.pay("t1", 100, "zc:A", height=99); self.scan(); self.check("A", "paid", 100)
        self.chain["t1"]["height"] = 100; self.scan(); self.check("A", "seen", 100)

    def test_replaced_by_another_transaction(self):
        self.invoice("A"); self.pay("t1", 100, "zc:A", height=99); self.scan()
        self.chain["t1"]["height"] = None; self.pay("t2", 100, "zc:A", height=100); self.tip = 101
        self.scan(); self.scan(); self.check("A", "paid", 100); self.assertEqual(self.get("A")["txid"], "t2")

    def test_lagging_server_is_not_a_reorg(self):
        self.invoice("A"); self.pay("t1", 100, "zc:A", height=99); self.scan(); self.check("A", "paid", 100)
        self.tip = 97; self.scan(); self.check("A", "paid", 100); self.deliver(); self.assertEqual(len(self.calls), 1)

    def test_paid_is_watched_until_final(self):
        self.invoice("A"); self.pay("t1", 100, "zc:A", height=99); self.scan(); self.assertTrue(watcher.watched("M"))
        self.tip = 99 + watcher.REORG_DEPTH; self.scan(); self.assertFalse(watcher.watched("M")); self.check("A", "paid", 100)

    def test_webhook_retries_when_nothing_is_watched(self):
        self.shop_up = False; self.invoice("A"); self.pay("t1", 100, "zc:A", height=1); self.tip = 500; self.scan()
        self.assertFalse(watcher.watched("M"))
        self.deliver(); watcher.deliver_webhooks(); self.assertEqual(len(self.calls), 1)   # pauses before the next try
        self.shop_up = True; self.deliver(); self.deliver()
        self.assertEqual(self.events(), [("A-1", "invoice.paid")] * 2)   # same id on the retry, then no more

    def test_webhooks_keep_their_order(self):
        self.shop_up = False; self.invoice("A"); self.pay("t1", 100, "zc:A", height=99); self.scan(); self.deliver()
        self.chain["t1"]["height"] = None; self.scan(); self.deliver()
        self.shop_up = True; self.deliver(); self.deliver()
        self.assertEqual([c["id"] for c in self.calls], ["A-1", "A-1", "A-1", "A-2"])

    def test_no_webhook_no_events(self):
        self.merchant("Q", webhook=None); self.invoice("A", mid="Q"); self.pay("t1", 100, "zc:A", height=90); self.scan("Q")
        self.check("A", "paid", 100); self.assertEqual(db.q("SELECT * FROM webhook_events"), [])

    def broken_wallets(self, *broken):
        def sync(mid):
            if mid in broken: raise RuntimeError("wallet is broken")
        devtool.sync = sync
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()): watcher.scan_all()

    def test_one_broken_wallet_does_not_stop_the_others(self):
        self.merchant("N"); self.invoice("A"); self.invoice("B", mid="N"); self.pay("t1", 100, "zc:B", height=90)
        watcher.STATE["last"] = None; self.broken_wallets("M")
        self.check("B", "paid", 100); self.assertIsNotNone(watcher.STATE["last"])
        self.assertEqual(watcher.STATE["error"], "1 of 2 merchants not scanned: wallet is broken")
        self.broken_wallets(); self.assertIsNone(watcher.STATE["error"])

    def test_every_wallet_broken_is_an_outage(self):
        self.invoice("A"); watcher.STATE["last"] = 1; self.broken_wallets("M")
        self.assertEqual(watcher.STATE["last"], 1); self.assertIn("1 of 1", watcher.STATE["error"])

    def test_webhook_signature(self):
        self.invoice("A"); self.pay("t1", 100, "zc:A", height=90); self.scan(); self.deliver()
        body, headers = self.sent[0]
        at, v1 = (p.split("=", 1)[1] for p in headers["sotto-signature"].split(","))
        self.assertEqual(v1, hmac.new(b"secret-M", at.encode() + b"." + body, hashlib.sha256).hexdigest())
        self.assertLess(abs(time.time() - int(at)), 5)

    def ask(self, method, path, key):
        s = server.ThreadingHTTPServer(("127.0.0.1", 0), server.H); threading.Thread(target=s.serve_forever, daemon=True).start()
        try:
            c = http.client.HTTPConnection(*s.server_address, timeout=5)
            c.request(method, path, headers={"authorization": "Bearer " + key}); r = c.getresponse()
            return r.status, json.loads(r.read())
        finally: c.close(); s.shutdown(); s.server_close()

    def wallet(self, mid):
        d = devtool.wallet_dir(mid); os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "data.sqlite"), "w") as f: f.write("decrypted")
        return d

    def rows(self): return {t: len(db.q("SELECT * FROM " + t)) for t in ("merchants", "invoices", "seen_outputs", "webhook_events", "wallet_removals")}

    def test_delete_merchant(self):
        mine, theirs = self.wallet("M"), self.wallet("N"); self.merchant("N")
        for iid, mid in (("SECRETORDER", "M"), ("B", "N")):
            self.invoice(iid, mid=mid); self.pay("t" + iid, 100, "zc:" + iid, height=90); self.scan(mid); self.chain.clear()
        self.assertEqual(self.ask("DELETE", "/api/merchant", "wrong")[0], 401)
        self.assertEqual(self.ask("DELETE", "/api/invoices", "key-M")[0], 404)
        self.assertEqual(self.ask("DELETE", "/api/merchant", "key-M")[0], 200)
        self.assertEqual(self.ask("GET", "/api/merchant", "key-M")[0], 401)
        self.assertEqual(self.ask("GET", "/api/invoices/SECRETORDER", "")[0], 404)
        watcher.remove_wallets()
        self.assertFalse(os.path.exists(mine)); self.assertTrue(os.path.exists(theirs))
        self.assertEqual(self.rows(), {"merchants": 1, "invoices": 1, "seen_outputs": 1, "webhook_events": 1, "wallet_removals": 0})
        self.check("B", "paid", 100); self.assertEqual(self.ask("GET", "/api/merchant", "key-N")[1]["webhook_secret"], "secret-N")
        for f in ("app.sqlite", "app.sqlite-wal"):   # overwritten in the files, not only unlinked
            with open(os.path.join(TMP.name, f), "rb") as fh: self.assertNotIn(b"SECRETORDER", fh.read())

    def test_delete_during_a_scan(self):
        self.invoice("A"); self.pay("t1", 100, "zc:A", height=90)
        update = watcher._update
        def leaving(*a): watcher.delete_merchant("M"); update(*a)
        watcher._update = leaving
        try: self.scan()
        finally: watcher._update = update
        watcher.remove_wallets(); self.assertEqual(set(self.rows().values()), {0})

    def test_old_database_gets_a_secret(self):
        db.x("UPDATE merchants SET webhook_secret=NULL"); db._upgrade(db.db())
        self.assertTrue(db.q("SELECT * FROM merchants", one=True)["webhook_secret"].startswith("zcw_"))

if __name__ == "__main__":
    unittest.main()
