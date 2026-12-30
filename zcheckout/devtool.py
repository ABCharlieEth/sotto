"""A thin wrapper around zcash-devtool: view-only wallets, sync, and reading received outputs from the wallet DB."""
import json, os, re, sqlite3, subprocess, threading, time
from . import config

def wallet_dir(merchant_id):
    return os.path.join(config.DATA, "wallets", merchant_id)

_locks = {}
def lock(name): return _locks.setdefault(name, threading.Lock())

def run(*args, timeout=300):
    """One call of the tool. It gives up at once when another call is writing to the same wallet (a sync, or a second
    invoice at the same moment), so that is tried again for a few seconds."""
    for pause in (0.1, 0.2, 0.4, 0.8, 1.6, 3.2, None):
        try: p = subprocess.run([config.DEVTOOL, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:   # its own text has the whole command in it, a viewing key included
            raise RuntimeError(f"zcash-devtool took longer than {timeout} s") from None
        if p.returncode == 0: return p.stdout
        said = (p.stderr or p.stdout).strip()
        if pause is None or not re.search(r"database( file| table)? is locked", said): break
        time.sleep(pause)
    raise RuntimeError(said.splitlines()[-1] if said else f"devtool exit {p.returncode}")

def tip(merchant_id):
    out = run("wallet", "-w", wallet_dir(merchant_id), "get-info", "-s", config.LWD_SERVER, timeout=60)
    d = json.loads(out[out.index("{"):])
    return int(d.get("chain_tip_height") or d.get("chainTipHeight"))

def key_parts(ufvk):
    """The kinds of address a unified full viewing key can make, for example {"Orchard", "Sapling", "Transparent"}, or
    an empty set when it is not such a key. The tool prints the key's own parts next to them: never log its output."""
    p = subprocess.run([config.DEVTOOL, "inspect", ufvk], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
    out = p.stdout + p.stderr
    return set(re.findall(r"^   - (\w+)", out, re.M)) if "Unified full viewing key" in out else set()

def init_view_only(merchant_id, name, ufvk, birthday=None):
    args = ["wallet", "-w", wallet_dir(merchant_id), "init-fvk", "--name", name, "--fvk", ufvk, "-s", config.LWD_SERVER]
    if birthday: args += ["--birthday", str(birthday)]
    run(*args, timeout=40)   # the web server in front gives up after 60 s, and then nobody would see the API key

def new_address(merchant_id):
    """A fresh diversified Unified Address for the merchant's account: one per invoice, so a payment is matched
    by the address it arrived at even when the payer's wallet drops the memo."""
    # an Orchard receiver and no other, so every invoice can be paid from the same funds and is paid into the same pool.
    # Every diversifier is good for Orchard, while Sapling takes about half of them. A transparent receiver would put the
    # invoices under the transparent gap limit, which blocks once a few of them expire unpaid (found on mainnet, 2026-10-12)
    with lock(merchant_id): out = run("wallet", "-w", wallet_dir(merchant_id), "generate-address", "--pool", "orchard", timeout=30)
    m = re.findall(r"\b(u(?:test)?1[0-9a-z]{100,})\b", out)
    if not m: raise RuntimeError("no address")
    return m[-1]

def first_address(merchant_id):
    out = run("wallet", "-w", wallet_dir(merchant_id), "list-addresses", timeout=10)
    m = re.findall(r"\b(u(?:test)?1[0-9a-z]{100,})\b", out)
    if not m: raise RuntimeError("no address")
    return m[0]

def sync(merchant_id):
    run("wallet", "-w", wallet_dir(merchant_id), "sync", "-s", config.LWD_SERVER, timeout=600)
    # full transactions, for memos. A payment is still found by its address without them, so this never stops a scan, but
    # it must not fail unseen: a tool older than the network's last upgrade reads blocks and fails only here
    try: run("wallet", "-w", wallet_dir(merchant_id), "enhance", "-s", config.LWD_SERVER, timeout=300)
    except Exception as e: print(f"memos not read for merchant {merchant_id}: {str(e)[:300]}", flush=True)

def memo_text(b):
    """ZIP 302: a text memo starts with a byte <= 0xF4 and is zero-padded UTF-8."""
    if not b or b[0] > 0xF4: return ""
    return bytes(b).rstrip(b"\x00").decode("utf-8", "replace")

def _read(merchant_id, *queries):
    """Rows from the merchant's wallet database, opened read-only: one list per query, all from the same moment."""
    path = os.path.join(wallet_dir(merchant_id), "data.sqlite")
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10, isolation_level=None)
    try:
        c.execute("BEGIN")
        return [c.execute(q).fetchall() for q in queries]
    finally:
        c.close()

def _txid(b): return bytes(b)[::-1].hex() if isinstance(b, (bytes, bytearray)) else str(b)

RECEIVED = """SELECT o.txid, o.output_pool, o.output_index, o.value, o.memo, o.to_address, t.mined_height, t.block_time
                FROM v_tx_outputs o JOIN v_transactions t ON t.txid = o.txid
               WHERE o.to_account_uuid IS NOT NULL AND o.is_change = 0"""
MOVES = ("SELECT txid, mined_height, block_time, account_balance_delta, fee_paid, spent_note_count FROM v_transactions WHERE mined_height IS NOT NULL",
         """SELECT txid, value, to_account_uuid IS NULL,
                   is_change OR from_account_uuid IS NOT NULL OR (to_address IS NULL AND output_pool <> 0) FROM v_tx_outputs""")
SYNCED = ("SELECT 1 FROM scan_queue WHERE priority > 10 LIMIT 1",   # 10: scanned
          "SELECT time FROM blocks ORDER BY height DESC LIMIT 1")

def received(merchant_id):
    """Every non-change output received by the merchant's account: txid, pool, index, value, memo, address, height, and
    the time of its block."""
    return _received(*_read(merchant_id, RECEIVED))

def history(merchant_id):
    """(synced to, received, moved out), all from the same moment: a sync between two reads could show a spend without the
    sale that paid for it. "Synced to" is the time of the newest block this wallet has read, or None while blocks in
    between are still missing: until then a spend can look like one of unknown money."""
    gaps, newest, rows, txs, outputs = _read(merchant_id, *SYNCED, RECEIVED, *MOVES)
    return (newest[0][0] if newest and not gaps else None), _received(rows), _moved_out(txs, outputs)

def _received(rows):
    return [{"txid": _txid(txid), "pool": pool, "index": idx, "value": int(value), "memo": memo_text(memo or b""),
             "address": addr, "height": h, "time": at} for txid, pool, idx, value, memo, addr, h, at in rows]

def _moved_out(txs, outputs):
    """Every mined transaction in which the account's own money left it: txid, value without the fee, height, time, and
    "older" when that money was there before this wallet started looking.

    The wallet links a spend to a note it knows. Notes from before its first block are unknown to it, so spending them
    shows only as change that comes back (an output on the account's internal address, which has no address to report)
    and as sent outputs recovered with the viewing key."""
    sent, ours = {}, set()
    for txid, value, leaves, own in outputs:
        if own: ours.add(txid)
        if leaves: sent[txid] = sent.get(txid, 0) + int(value)
    out = []
    for txid, h, at, delta, fee, spent in txs:
        if not spent and txid not in ours: continue   # somebody else's payment to the account
        value = max(sent.get(txid, 0), -int(delta) - int(fee or 0) if spent else 0)
        if spent and value <= 0: continue             # money moved inside the account, only the fee left
        out.append({"txid": _txid(txid), "value": value, "height": h, "time": at, "older": not spent})
    return out
