"""The payment cases, run through the real matching code with a fake chain. Run: python3 -m unittest discover tests"""
import contextlib, csv, hashlib, hmac, http.client, io, json, os, sqlite3, sys, tempfile, threading, time, unittest

TMP = tempfile.TemporaryDirectory()
os.environ["ZC_DATA"] = TMP.name
os.environ.pop("ZC_CONFIRMATIONS", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from unittest import mock
from zcheckout import config, db, devtool, server, watcher

DAY = 86400
SYNC, RECEIVED, MOVED_OUT, SYNCED_TO = devtool.sync, devtool.received, devtool.moved_out, devtool.synced_to   # the tests below replace them

class Payments(unittest.TestCase):
    def setUp(self):
        for t in ("webhook_events", "seen_outputs", "invoices", "merchants", "wallet_removals"): db.x("DELETE FROM " + t)
        self.chain, self.tip, self.calls, self.sent, self.shop_up, self.out, self.synced = {}, 100, [], [], True, [], 1000
        devtool.sync = lambda m: None
        devtool.tip = lambda m: self.tip
        devtool.received = lambda m: [dict(o) for o in self.chain.values()]
        devtool.moved_out = lambda m: list(self.out)
        devtool.synced_to = lambda m: self.synced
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

    def test_export_is_complete_and_private(self):
        self.merchant("N"); self.invoice("Z", mid="N"); self.invoice("A0")
        for n in range(1, 251): self.invoice(f"A{n}")
        self.assertEqual(len(self.rows_of_export()), 251); self.assertEqual([x["invoice"] for x in self.rows_of_export("N")], ["Z"])
        j = self.ask("GET", "/api/invoices", "key-M")[1]; self.assertEqual((j["total"], len(j["invoices"])), (251, 200))
        for path in ("/api/export", "/api/alerts"): self.assertEqual(self.ask("GET", path, "wrong")[0], 401)

    def test_export_never_leaves_payments_out_silently(self):
        self.invoice("A"); self.pay("t1", 100, "zc:A", height=90); self.scan(); self.chain.clear()
        self.assertEqual([(x["payment_amount"], x["txid"], x["block"]) for x in self.rows_of_export()], [("0.000001", "t1", "90")])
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

    def sign_up(self, parts):
        made = []; server.SIGNUPS.clear()
        with mock.patch.multiple(devtool, key_parts=mock.Mock(side_effect=[parts]), first_address=lambda m: "first",
                                 init_view_only=lambda mid, *a: made.append(mid)):
            status, answer = self.ask("POST", "/api/merchants", "", {"name": "Shop", "ufvk": config.UFVK_PREFIX + "q" * 200})
        self.assertEqual(len(made), 1 if status == 201 else 0)   # a refused key never reaches a wallet
        return status, answer.get("error", "")

    def test_sign_up_needs_a_key_with_an_orchard_part(self):
        self.assertEqual(self.sign_up({"Orchard", "Sapling", "Transparent"})[0], 201)
        self.assertEqual(self.sign_up({"Orchard"})[0], 201)
        for parts, status, says in (({"Sapling"}, 400, "Orchard"), ({"Sapling", "Transparent"}, 400, "Orchard"),
                                    (set(), 400, "not a valid"), (RuntimeError("q" * 200), 503, "try again")):
            got = self.sign_up(parts); self.assertEqual(got[0], status); self.assertIn(says, got[1]); self.assertNotIn("qqq", got[1])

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
        self.tool(f"echo '     Address: {a}'"); self.assertEqual(devtool.new_address("M"), a)
        self.tool("echo 'Account 1'"); self.assertRaises(RuntimeError, devtool.new_address, "M")
        self.tool("echo 'Error: no address at this index' >&2; exit 1"); self.assertRaisesRegex(RuntimeError, "no address at this index", devtool.new_address, "M")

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
        self.assertEqual([(name(o), o["value"], o["memo"], o["address"], o["height"], o["time"]) for o in RECEIVED("W")],
                         [("sale", 1000, "hi", "u1", 1, 10), ("oldraw", 5000, "hi", None, 2, 20)])
        self.assertEqual([(name(o), o["value"], o["older"]) for o in MOVED_OUT("W")],
                         [("sweep", 600, False), ("unread", 80, False), ("old", 700, True), ("oldraw", 0, True)])
        self.assertEqual(SYNCED_TO("W"), 20)
        c.execute("INSERT INTO scan_queue VALUES (3, 9, 20)"); c.commit(); self.assertIsNone(SYNCED_TO("W"))

if __name__ == "__main__":
    unittest.main()
