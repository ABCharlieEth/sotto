"""The payment cases, run through the real matching code with a fake chain. Run: python3 -m unittest discover tests"""
import contextlib, csv, hashlib, hmac, http.client, io, json, os, socket, sqlite3, sys, tempfile, threading, time, unittest

TMP = tempfile.TemporaryDirectory()
os.environ["ZC_DATA"] = TMP.name
os.environ.pop("ZC_CONFIRMATIONS", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from unittest import mock
from zcheckout import config, db, devtool, pulse, records, server, watcher
config.DATA = TMP.name   # also when another test file has loaded the settings first: these tests empty every table

DAY = 86400
SYNC, RECEIVED, HISTORY, POST = devtool.sync, devtool.received, devtool.history, watcher._post   # the tests below replace them

class Payments(unittest.TestCase):
    def setUp(self):
        assert config.DATA == TMP.name and (db._c is None or TMP.name in db._c.execute("PRAGMA database_list").fetchone()[2])
        for t in ("webhook_events", "seen_outputs", "invoices", "merchants", "wallet_removals"): db.x("DELETE FROM " + t)
        self.chain, self.tip, self.calls, self.sent, self.shop_up, self.out, self.synced = {}, 100, [], [], True, [], 1000
        devtool.sync = lambda m: None
        devtool.tip = lambda m: self.tip
        devtool.received = lambda m: [dict(o) for o in self.chain.values()]
        devtool.history = lambda m: (self.synced, devtool.received(m), list(self.out))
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
        self.chain[txid] = {"txid": txid, "pool": 3, "index": 0, "value": value, "memo": memo, "address": address, "height": height, "time": height and height * 100}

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
        self.assertEqual(watcher.STATE["error"], "some wallets could not be scanned")   # public, so no details
        self.broken_wallets(); self.assertIsNone(watcher.STATE["error"])

    def test_every_wallet_broken_is_an_outage(self):
        self.invoice("A"); watcher.STATE["last"] = 1; self.broken_wallets("M")
        self.assertEqual(watcher.STATE["last"], 1); self.assertEqual(watcher.STATE["error"], "no wallet could be scanned")

    def test_webhook_signature(self):
        self.invoice("A"); self.pay("t1", 100, "zc:A", height=90); self.scan(); self.deliver()
        body, headers = self.sent[0]
        at, v1 = (p.split("=", 1)[1] for p in headers["sotto-signature"].split(","))
        self.assertEqual(v1, hmac.new(b"secret-M", at.encode() + b"." + body, hashlib.sha256).hexdigest())
        self.assertLess(abs(time.time() - int(at)), 5)

    def ask_raw(self, method, path, key, body=None):
        s = server.ThreadingHTTPServer(("127.0.0.1", 0), server.H); threading.Thread(target=s.serve_forever, daemon=True).start()
        try:
            c = http.client.HTTPConnection(*s.server_address, timeout=5)
            c.request(method, path, body=body and json.dumps(body), headers={"authorization": "Bearer " + key}); r = c.getresponse()
            return r.status, r.read(), r.headers
        finally: c.close(); s.shutdown(); s.server_close()

    def ask(self, method, path, key, body=None):
        status, raw, _ = self.ask_raw(method, path, key, body); return status, json.loads(raw)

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

    def rows_of_export(self, mid="M"):
        status, raw, headers = self.ask_raw("GET", "/api/export", "key-" + mid)
        self.assertEqual((status, headers["content-type"]), (200, "text/csv; charset=utf-8")); self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        return list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline="")))

    def test_export_has_every_invoice_and_payment(self):
        self.invoice("A", amount=100_000_000); self.invoice("B"); self.invoice("C", expires_in=-8 * DAY)
        db.x("UPDATE invoices SET created=created-10, label=?, order_ref=? WHERE id='A'", ("กาแฟ, \"two\"\nlines", "=HYPERLINK(1)"))
        self.pay("t1", 40_000_000, "zc:A", height=80); self.pay("t2", 60_000_000, "zc:A", height=85); self.scan()
        self.pay("t3", 100_000_000, "zc:A", height=95); self.pay("t4", 100, "zc:C", height=96); self.pay("t5", 7, "", "elsewhere", height=97); self.scan()
        r = self.rows_of_export()
        self.assertEqual([(x["invoice"], x["status"], x["invoice_amount"], x["payment_amount"], x["txid"], x["payment_note"][:5]) for x in r if x["invoice"] == "A"],
                         [("A", "paid", "1", "0.4", "t1", ""), ("A", "paid", "", "0.6", "t2", ""), ("A", "paid", "", "1", "t3", "extra")])
        self.assertEqual({(x["invoice"], x["txid"], x["payment_note"][:4]) for x in r if x["invoice"] != "A"}, {("B", "", ""), ("C", "t4", "late")})
        self.assertEqual((r[0]["invoice"], r[0]["label"], r[0]["order_ref"]), ("A", "กาแฟ, \"two\"\nlines", "'=HYPERLINK(1)"))
        self.assertEqual((r[0]["payment_time_utc"], r[0]["block"], r[0]["currency"]), ("1970-01-01 02:13:20", "80", "TAZ"))

    def prices(self, *rows):
        pulse.H = pulse._db(); self.addCleanup(setattr, pulse, "H", None); self.addCleanup(pulse.H.close); pulse.H.execute("DELETE FROM snap")
        for t, price in rows: pulse.H.execute("INSERT INTO snap VALUES (?,1,1,'{}',?)", (t, price))

    def test_export_has_the_usd_value_at_the_time(self):
        usd = lambda: [(x["txid"], x["usd_price"], x["payment_usd"]) for x in self.rows_of_export()]
        self.invoice("A", amount=150_000_000); self.invoice("B")
        self.pay("t1", 50_000_000, "zc:A", height=80); self.pay("t2", 100_000_000, "zc:A", height=85); self.pay("t3", 12_345_678, "zc:A", height=1000)
        self.scan(); self.assertEqual(usd()[0], ("t1", "", ""))   # nothing was saved
        self.prices((7200, 1010.965), (9000, 999.0), (95_400, 400), (99_000, None), (104_400, 500))
        self.assertEqual(usd()[0], ("t1", "", ""))   # testnet coins have no price
        with mock.patch.object(config, "NETWORK", "main"):
            # 8000 and 8500 s are in the half hour from 7200; the one from 99000 has no price, the nearest is an hour before it
            self.assertEqual(usd(), [("t1", "1010.97", "505.48"), ("t2", "1010.97", "1010.97"), ("t3", "400.00", "49.38"), ("", "", "")])
            pulse.H.execute("DELETE FROM snap WHERE t != 9000"); self.assertEqual([x[1] for x in usd()], ["999.00", "999.00", "", ""])

    def test_saved_prices_are_never_old_or_changed(self):
        self.prices(); chain = {"height": 1, "supply": 1, "pools": {}}; now = 1_800_000_000
        def save(at, price, read_at):
            with mock.patch.dict(pulse.STATE, {"stats": {"price": price}, "t": {"stats": read_at}}), mock.patch.object(pulse.time, "time", lambda: at): pulse._save(chain)
            return pulse.H.execute("SELECT price FROM snap WHERE t=?", (at // 1800 * 1800,)).fetchone()[0]
        self.assertIsNone(save(now, 50, now - 3600)); self.assertEqual(save(now + 120, 60, now + 60), 60)
        self.assertEqual(save(now + 240, 70, now + 200), 60); self.assertEqual(save(now + 1800, 70, now + 1700), 70)

    def test_export_is_complete_and_private(self):
        self.merchant("N"); self.invoice("Z", mid="N"); self.invoice("A0")
        for n in range(1, 251): self.invoice(f"A{n}")
        self.assertEqual(len(self.rows_of_export()), 251); self.assertEqual([x["invoice"] for x in self.rows_of_export("N")], ["Z"])
        j = self.ask("GET", "/api/invoices", "key-M")[1]; self.assertEqual((j["total"], len(j["invoices"])), (251, 200))
        for path in ("/api/export", "/api/alerts"): self.assertEqual(self.ask("GET", path, "wrong")[0], 401)

    def test_export_never_leaves_payments_out_silently(self):
        self.invoice("A"); self.pay("t1", 100, "zc:A", height=90); self.scan(); self.chain.clear()
        self.assertEqual([(x["payment_amount"], x["txid"], x["block"], x["payment_note"][:7]) for x in self.rows_of_export()], [("0.000001", "t1", "90", "counted")])
        self.invoice("B"); self.pay("t2", 40, "zc:B", height=80); self.pay("t3", 60, "zc:B", height=90); self.scan(); del self.chain["t3"]
        self.assertEqual([(x["payment_amount"], x["txid"], x["payment_note"][:7]) for x in self.rows_of_export() if x["invoice"] == "B"],
                         [("0.0000004", "t2", ""), ("0.0000006", "t3", "counted")])
        def locked(m): raise RuntimeError("database is locked")
        devtool.received = locked
        with contextlib.redirect_stderr(io.StringIO()): self.assertEqual(self.ask("GET", "/api/export", "key-M")[0], 503)

    def alerts(self): return self.ask("GET", "/api/alerts", "key-M")[1]
    def spend(self, value, height, older=False): self.out.append({"txid": f"s{len(self.out)}", "value": value, "height": height, "time": height, "older": older})

    def test_alert_for_a_duplicate_payment(self):
        self.invoice("A"); self.pay("t1", 100, "zc:A", height=90); self.scan(); self.assertEqual(self.alerts()["invoice_payments"], [])
        self.pay("t2", 100, "", "addr-A", height=95); self.scan(); self.check("A", "paid", 100)
        a = self.alerts(); self.assertEqual([(p["invoice"], p["kind"], p["txid"]) for p in a["invoice_payments"]], [("A", "extra", "t2")])
        self.assertFalse(a["check_account"])   # the shop's own customer, not another use of the account

    def test_alert_for_a_duplicate_before_the_first_one_confirms(self):
        self.invoice("A"); self.pay("t1", 100, "zc:A", height=100); self.pay("t2", 100, "zc:A", height=100); self.scan(); self.check("A", "seen", 200)
        self.assertEqual([(p["kind"], p["txid"]) for p in self.alerts()["invoice_payments"]], [("extra", "t2")])

    def test_no_alert_for_an_overpayment_a_top_up_or_what_the_next_scan_counts(self):
        self.invoice("A"); self.invoice("B"); self.invoice("C", expires_in=-DAY)
        self.pay("t1", 150, "zc:A", height=90); self.pay("t2", 40, "zc:B", height=90); self.pay("t3", 60, "zc:B", height=91); self.scan()
        self.pay("t4", 100, "zc:C", height=92)   # landed, not scanned yet
        a = self.alerts(); self.assertEqual((a["invoice_payments"], a["check_account"]), ([], False))
        self.pay("t5", 100, "zc:A", height=None); self.assertEqual(self.alerts()["invoice_payments"], [])   # not in a block

    def test_alert_for_a_late_payment(self):
        self.invoice("A", expires_in=-8 * DAY); self.scan(); db.x("UPDATE invoices SET status='expired'"); self.pay("t1", 100, "zc:A", height=90); self.scan()
        a = self.alerts(); self.assertEqual([(p["invoice"], p["kind"]) for p in a["invoice_payments"]], [("A", "late")]); self.assertFalse(a["check_account"])

    def test_alert_for_a_payment_no_invoice_asked_for(self):
        self.pay("t1", 100, "rent", "elsewhere", height=90)
        self.pay("t2", 50, "", None, height=91)   # change
        a = self.alerts(); self.assertTrue(a["check_account"]); self.assertEqual((a["other_activity"]["payments_in"], a["other_activity"]["last_in"]), (1, 9000))
        for secret in ("rent", "elsewhere", "t1"): self.assertNotIn(secret, json.dumps(a))

    def test_moving_the_takings_is_no_alert(self):
        self.invoice("A"); self.pay("t1", 100, "zc:A", height=90); self.scan(); self.spend(60, 90); self.spend(40, 95)
        a = self.alerts(); self.assertEqual((a["other_activity"]["payments_out"], a["check_account"]), (2, False))
        self.spend(1, 96); self.assertTrue(self.alerts()["check_account"])   # more than the invoices brought in

    def test_spending_before_the_first_sale_is_an_alert(self):
        self.invoice("A"); self.pay("t1", 100, "zc:A", height=90); self.scan(); self.spend(50, 80); self.assertTrue(self.alerts()["check_account"])

    def test_spending_money_from_before_sign_up_is_an_alert(self):
        self.invoice("A"); self.pay("t1", 100, "zc:A", height=90); self.scan(); self.spend(0, 95, older=True); self.assertTrue(self.alerts()["check_account"])

    def test_alerts_wait_for_the_wallet(self):
        self.pay("t1", 100, "", "elsewhere"); self.synced = None
        self.assertEqual(self.alerts(), {"synced_to": None, "invoice_payments": [], "other_activity": None, "check_account": False})

    def test_old_database_gets_a_secret(self):
        db.x("UPDATE merchants SET webhook_secret=NULL"); db._upgrade(db.db())
        self.assertTrue(db.q("SELECT * FROM merchants", one=True)["webhook_secret"].startswith("zcw_"))

    def sign_up(self, parts, prefix=config.UFVK_PREFIXES[0]):
        made = []; server.SIGNUPS.clear()
        with mock.patch.multiple(devtool, key_parts=mock.Mock(side_effect=[parts]), first_address=lambda m: "first",
                                 init_view_only=lambda mid, *a: made.append(mid)):
            status, answer = self.ask("POST", "/api/merchants", "", {"name": "Shop", "ufvk": prefix + "q" * 200})
        self.assertEqual(len(made), 1 if status == 201 else 0)   # a refused key never reaches a wallet
        return status, answer.get("error", "")

    def test_sign_up_needs_a_key_with_an_orchard_part(self):
        self.assertEqual(self.sign_up({"Orchard", "Sapling", "Transparent"})[0], 201)
        self.assertEqual(self.sign_up({"Orchard"})[0], 201)
        self.assertEqual(self.sign_up({"Orchard", "Sapling", "Unknown"}, "uvftest1")[0], 201); self.assertEqual(self.sign_up({"Orchard"}, "uivktest1")[0], 400)
        for parts, status, says in (({"Sapling"}, 400, "Orchard"), ({"Sapling", "Transparent"}, 400, "Orchard"),
                                    (set(), 400, "cannot be read"), (RuntimeError("q" * 200), 503, "try again")):
            got = self.sign_up(parts); self.assertEqual(got[0], status); self.assertIn(says, got[1]); self.assertNotIn("qqq", got[1])

    def test_a_failed_sign_up_leaves_no_viewing_key(self):
        server.SIGNUPS.clear(); made = []; key = config.UFVK_PREFIXES[0] + "q" * 200
        def broken(mid): raise RuntimeError(key + " is broken")
        with mock.patch.multiple(devtool, key_parts=lambda k: {"Orchard"}, init_view_only=lambda mid, *a: made.append(self.wallet(mid)), first_address=broken), \
             contextlib.redirect_stdout(io.StringIO()) as log:
            status, answer = self.ask("POST", "/api/merchants", "", {"name": "Shop", "ufvk": key})
        self.assertEqual((status, len(made), os.path.exists(made[0])), (503, 1, False))
        self.assertNotIn("qqq", json.dumps(answer) + log.getvalue()); self.assertEqual(self.rows()["merchants"], 1)

    def test_bad_requests_get_an_answer(self):
        for body in ([1], "text", {"amount": "1", "label": "\ud800"}):
            for path in ("/api/merchants", "/api/invoices"): self.assertEqual(self.ask("POST", path, "key-M", body)[0], 400)

    def test_a_shop_can_only_have_so_many_open_invoices(self):
        with mock.patch.object(config, "MAX_WATCHED", 2), mock.patch.object(devtool, "new_address", side_effect=["a1", "a2", "a3"]):
            self.assertEqual([self.ask("POST", "/api/invoices", "key-M", {"amount": "1"})[0] for _ in range(3)], [201, 201, 429])
            db.x("UPDATE invoices SET status='expired', expires=0 WHERE address='a1'")
            self.assertEqual(self.ask("POST", "/api/invoices", "key-M", {"amount": "1"})[0], 201)

    def test_the_order_reference_is_not_public(self):
        self.invoice("ABCDEF"); db.x("UPDATE invoices SET order_ref='Somchai, room 4'")
        self.assertNotIn("order_ref", self.ask("GET", "/api/invoices/ABCDEF", "")[1])
        self.assertEqual(self.ask("GET", "/api/invoices", "key-M")[1]["invoices"][0]["order_ref"], "Somchai, room 4")

    def test_formulas_in_free_text(self):
        for text, cell in (("=1", "'=1"), ("\n=1", "\n'=1"), ("\tx", "'\tx"), ("\uff1d1", "'\uff1d1"), ("a;=1;b", "a;'=1;b"), ("a-b", "a-b"), ("2 coffees; 1 tea", "2 coffees; 1 tea"), (None, "")):
            self.assertEqual(records._text(text), cell)

    def test_a_reorg_in_the_last_hour_of_the_late_window(self):
        self.invoice("A", expires_in=-7 * DAY + 60); self.pay("t1", 100, "zc:A", height=99); self.scan(); self.check("A", "paid", 100)
        self.chain["t1"]["height"] = None; db.x("UPDATE invoices SET expires=expires-120"); self.scan(); self.check("A", "expired", 0)
        self.chain["t1"]["height"] = 100; self.tip = 101; self.scan(); self.deliver(); self.deliver(); self.deliver(); self.check("A", "paid", 100)
        self.assertEqual([e for _, e in self.events()], ["invoice.paid", "invoice.reverted", "invoice.paid"])

    def test_a_partly_paid_invoice_is_not_watched_for_ever(self):
        self.invoice("A", expires_in=-6 * DAY); self.pay("t1", 1, "zc:A", height=90); self.scan(); self.check("A", "underpaid", 1); self.assertTrue(watcher.watched("M"))
        db.x("UPDATE invoices SET expires=expires-?", (3 * DAY,)); self.assertFalse(watcher.watched("M"))
        self.pay("t2", 99, "zc:A", height=95); self.assertEqual([p["kind"] for p in self.alerts()["invoice_payments"]], ["late"])

    def test_a_wallet_that_cannot_be_removed_does_not_stop_the_others(self):
        for mid in ("X", "Y"): self.wallet(mid); db.x("INSERT INTO wallet_removals VALUES (?)", (mid,))
        remove = watcher.shutil.rmtree
        def stuck(path):
            if path.endswith("X"): raise OSError("busy")
            remove(path)
        with mock.patch.object(watcher.shutil, "rmtree", stuck), contextlib.redirect_stderr(io.StringIO()): watcher.remove_wallets()
        self.assertEqual([r["merchant_id"] for r in db.q("SELECT * FROM wallet_removals")], ["X"])
        watcher.remove_wallets(); self.assertEqual(self.rows()["wallet_removals"], 0)

    def test_a_slow_shop_does_not_hold_up_the_others(self):
        self.merchant("N", webhook="https://slow.example/hook"); go = threading.Event(); self.addCleanup(go.set)
        for iid, mid in (("A", "N"), ("B", "M")): self.invoice(iid, mid=mid); self.pay("t" + iid, 100, "zc:" + iid, height=90); self.scan(mid)
        def post(url, body, headers, timeout=10):
            if "slow" in url: go.wait(20)
            self.post(url, body, headers)
        watcher._post = post; self.due_now(); t = threading.Thread(target=watcher.deliver_webhooks); t.start(); until = time.time() + 5
        while not self.calls and time.time() < until: time.sleep(.02)
        self.assertEqual(self.events(), [("B-1", "invoice.paid")]); go.set(); t.join(); self.assertEqual(len(self.calls), 2)

    def test_no_webhook_after_the_merchant_left(self):
        for iid in ("A", "B"): self.invoice(iid); self.pay("t" + iid, 100, "zc:" + iid, height=90)
        self.scan(); watcher._post = lambda *a, **k: (self.calls.append(1), watcher.delete_merchant("M"))
        self.deliver(); self.assertEqual(len(self.calls), 1)

    def test_an_endpoint_that_drips_is_cut_off(self):
        s = socket.create_server(("127.0.0.1", 0)); self.addCleanup(s.close); stop = threading.Event(); self.addCleanup(stop.set)
        def drip():
            c, _ = s.accept(); c.sendall(b"\x16\x03\x03\x40\x00")   # the start of a long TLS record, then a byte now and then
            with c, contextlib.suppress(OSError):
                while not stop.wait(.2): c.sendall(b"\x02")
        threading.Thread(target=drip, daemon=True).start(); t = time.monotonic()
        with mock.patch.object(watcher, "_public_address", return_value="127.0.0.1"), self.assertRaises(OSError):
            POST(f"https://shop.example:{s.getsockname()[1]}/", b"{}", {}, timeout=1)
        self.assertLess(time.monotonic() - t, 4)

    def test_webhooks_stay_off_this_machine(self):
        for ip in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "::ffff:10.0.0.1"):
            with mock.patch.object(socket, "getaddrinfo", return_value=[(0, 0, 0, "", (ip, 443))]), self.assertRaises(ValueError): watcher._public_address("x", 443)
        self.assertTrue(watcher._is_this_machine(watcher.ipaddress.ip_address("127.0.0.1")))
        self.assertFalse(watcher._is_this_machine(watcher.ipaddress.ip_address("1.1.1.1")))

    def test_no_invoice_without_its_own_address(self):
        order = {"amount": "0.1"}
        with mock.patch.object(devtool, "new_address", return_value="its-own"):
            status, made = self.ask("POST", "/api/invoices", "key-M", order); self.assertEqual((status, made["address"]), (201, "its-own"))
        with mock.patch.object(devtool, "new_address", side_effect=RuntimeError("no address at this index")), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.ask("POST", "/api/invoices", "key-M", order)[0], 503)
        self.assertEqual(self.rows()["invoices"], 1)

class Tool(unittest.TestCase):
    """The calls to zcash-devtool, with a small script in its place."""
    def tool(self, script):
        path = os.path.join(TMP.name, "tool")
        with open(path, "w") as f: f.write("#!/bin/sh\n" + script)
        os.chmod(path, 0o755); p = mock.patch.object(config, "DEVTOOL", path); p.start(); self.addCleanup(p.stop)

    def test_the_parts_of_a_key(self):
        self.tool("""printf 'Unified full viewing key\\n - Network: main\\n - Items:\\n   - Orchard (uview1abc)\\n   - Sapling (zxviews1abc)\\n   - Transparent P2PKH\\n     - Payload: 00\\n' >&2""")
        self.assertEqual(devtool.key_parts("k"), {"Orchard", "Sapling", "Transparent"})
        self.tool("""printf 'Unified incoming viewing key\\n - Items:\\n   - Orchard (uivk1abc)\\n' >&2""")
        self.assertEqual(devtool.key_parts("k"), set())

    def test_an_address_is_new_or_an_error(self):
        a = "utest1" + "q" * 120
        self.tool(f"""case "$*" in *"--pool orchard"*) echo '     Address: {a}';; esac"""); self.assertEqual(devtool.new_address("M"), a)
        self.tool("echo 'Account 1'"); self.assertRaises(RuntimeError, devtool.new_address, "M")
        busy = os.path.join(TMP.name, "busy"); open(busy, "w").close()   # another call is writing: the next try works
        self.tool(f"""if [ -e {busy} ]; then rm {busy}; echo 'Error: database file is locked' >&2; exit 1; fi; echo '     Address: {a}'"""); self.assertEqual(devtool.new_address("M"), a)
        self.tool("echo 'Error: no address at this index' >&2; exit 1"); self.assertRaisesRegex(RuntimeError, "no address at this index", devtool.new_address, "M")

    def test_a_timeout_does_not_name_the_key(self):
        self.tool("exec sleep 5")
        with self.assertRaises(RuntimeError) as e: devtool.run("wallet", "--fvk", "uviewSECRET", timeout=.2)
        self.assertNotIn("SECRET", str(e.exception)); self.assertIsNone(e.exception.__cause__)

    def test_unread_memos_are_reported_and_do_not_stop_the_scan(self):
        self.tool("""case "$*" in *enhance*) echo 'Error: unknown branch id' >&2; exit 1;; esac""")
        with contextlib.redirect_stdout(io.StringIO()) as log: SYNC("M")
        self.assertIn("unknown branch id", log.getvalue())

class Wallet(unittest.TestCase):
    """Reading the wallet database, on a small copy of the views zcash_client_sqlite 0.24 gives."""
    def test_reading_the_wallet(self):
        d = devtool.wallet_dir("W"); os.makedirs(d, exist_ok=True); c = sqlite3.connect(os.path.join(d, "data.sqlite")); self.addCleanup(c.close)
        c.executescript("""CREATE TABLE v_transactions (txid, mined_height, block_time, account_balance_delta, fee_paid, spent_note_count);
            CREATE TABLE v_tx_outputs (txid, output_pool, output_index, value, memo, from_account_uuid, to_account_uuid, to_address, is_change);
            CREATE TABLE blocks (height, time); CREATE TABLE scan_queue (block_range_start, block_range_end, priority);
            INSERT INTO blocks VALUES (1, 10), (2, 20); INSERT INTO scan_queue VALUES (0, 1, 0), (1, 3, 10);""")
        tx = lambda name, *rest: c.execute("INSERT INTO v_transactions VALUES (?,?,?,?,?,?)", (name[::-1], *rest))
        out = lambda name, i, value, frm, to, addr, change=0: c.execute("INSERT INTO v_tx_outputs VALUES (?,3,?,?,?,?,?,?,?)", (name[::-1], i, value, b"hi" + bytes(9), frm, to, addr, change))
        tx(b"sale", 1, 10, 1000, None, 0); out(b"sale", 0, 1000, None, "me", "u1")
        tx(b"sweep", 1, 10, -610, 10, 1); out(b"sweep", 0, 600, "me", None, "u9"); out(b"sweep", 1, 390, "me", "me", None, 1)
        tx(b"merge", 1, 10, -10, 10, 1); out(b"merge", 0, 380, "me", "me", None, 1)                 # stays in the account
        tx(b"unread", 2, 20, -80, None, 1); out(b"unread", 0, 300, None, "me", None, 1)             # the sent output is not known
        tx(b"old", 2, 20, 4000, 10, 0); out(b"old", 0, 4000, "me", "me", None, 1); out(b"old", 1, 700, "me", None, "u9")
        tx(b"oldraw", 2, 20, 5000, None, 0); out(b"oldraw", 0, 5000, None, "me", None, 0)           # change, before the full transaction is read
        tx(b"waiting", None, None, -50, 10, 1); out(b"waiting", 0, 40, "me", None, "u9"); c.commit()
        name = lambda o: bytes.fromhex(o["txid"]).decode()
        synced, received, moved = HISTORY("W"); self.assertEqual(received, RECEIVED("W"))
        self.assertEqual([(name(o), o["value"], o["memo"], o["address"], o["height"], o["time"]) for o in received],
                         [("sale", 1000, "hi", "u1", 1, 10), ("oldraw", 5000, "hi", None, 2, 20)])
        self.assertEqual([(name(o), o["value"], o["older"]) for o in moved],
                         [("sweep", 600, False), ("unread", 80, False), ("old", 700, True), ("oldraw", 0, True)])
        self.assertEqual(synced, 20)
        c.execute("INSERT INTO scan_queue VALUES (3, 9, 20)"); c.commit(); self.assertIsNone(HISTORY("W")[0])

if __name__ == "__main__":
    unittest.main()
