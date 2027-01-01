# Sotto

Private Zcash payments for real shops, and a live view of the network they run on.

**Live:** [sottopay.shop](https://sottopay.shop) (Pay) and [sottopay.shop/pulse](https://sottopay.shop/pulse) (Pulse), on Zcash mainnet.

Sotto has two parts in one app: **Pay**, a shielded checkout, and **Pulse**, a live dashboard of the Zcash network.

**Sotto has no token.** It is a payment tool for Zcash and has never issued a coin. Any "Sotto" token or meme coin
is not this project.

## Pay

Accept private Zcash payments with a link.

A merchant shares a **unified full viewing key** (it can never spend, but it shows that account's payments in and out, so use a wallet account kept just for Sotto). Each invoice gets
its own diversified shielded address and a memo, encoded as a [ZIP 321](https://zips.z.cash/zip-0321) payment URI and
QR code. The customer pays from any Zcash wallet; the server syncs the merchant's view-only wallet, matches the payment
to the invoice, tracks confirmations and calls the merchant's webhook.

- **Non-custodial**: funds go straight to the merchant's wallet. The server never holds a spending key.

**Proven on mainnet.** On 12 October 2026 a real invoice (0.001 ZEC) was paid from a phone wallet to a running
Sotto instance: scanned from the invoice QR, sent shielded, detected within one block and marked paid at two
confirmations. The transaction is
[`a0d1b29acb1888f5d3fa95ef1f73929ed6310eb8cc8241904a033dfcd3a90230`](https://mainnet.zcashexplorer.app/transactions/a0d1b29acb1888f5d3fa95ef1f73929ed6310eb8cc8241904a033dfcd3a90230)
on chain, it reveals nothing about the amount, the payer or the merchant, and that is the point.
- **Private**: shielded payments; one address per invoice, so payments are matched even if a wallet
  drops the memo.
- **No dependencies**: Python 3 standard library. Wallet scanning uses
  [zcash-devtool](https://github.com/zcash/zcash-devtool) against a public light-wallet server.

## Pulse

`/pulse` shows the health of Zcash mainnet: how much ZEC is shielded, the value of every pool (Orchard, Sapling, Sprout,
lockbox, transparent) and its history, the ZEC frozen in Sprout since NU7, which pools mined the last 1,100 blocks,
and the network's pace.

- Data: [zcashexplorer.app](https://mainnet.zcashexplorer.app) (`getblockchaininfo`: value pools, upgrades) and
  [Blockchair](https://blockchair.com/zcash) (price, 24 h activity, per-block coinbase tags), fetched server-side and
  cached; a half-hourly snapshot builds the shielded-share history.
- Mining pools are read from the tag each pool writes into the coinbase; untagged blocks are shown as untagged, never
  guessed.
- Pulse always shows mainnet, whatever network the checkout runs on. Blockchair's free tier allows ~1440 requests a
  day, so run the refresher in one instance only and point others at it with `ZC_PULSE_UPSTREAM`.

## Run

```sh
# 1. build zcash-devtool (Rust), at the commit Sotto is tested with
git clone https://github.com/zcash/zcash-devtool && cd zcash-devtool
git checkout 893474a63ff70faa60d9f4073fdcc22546a84226 && cargo build --release --locked && cd ..
# 2. run the checkout
ZC_NETWORK=test ZC_DEVTOOL=/path/to/zcash-devtool/target/release/zcash-devtool python3 -m zcheckout.server
# open http://127.0.0.1:8920
```

**Keep to that commit.** The tool decides which receivers an invoice address carries and which transactions can be read, so
another commit can change both. It has to be newer than the network's last upgrade (this one knows NU8): an older one still
reads blocks, but not the memos in new transactions, and the log then says `memos not read`. After changing the tool, stop
Sotto, copy `ZC_DATA`, and run `zcash-devtool wallet -w <folder> upgrade` for each folder in `ZC_DATA/wallets`; an older
build cannot sync a wallet after that.

Settings (environment): `ZC_NETWORK` (`test`|`main`), `ZC_LWD` (light-wallet operator, default `zecrocks`),
`ZC_PORT`, `ZC_DATA`, `ZC_CONFIRMATIONS` (default 2), `ZC_INVOICE_TTL` (seconds, default 3600), `ZC_LATE_WINDOW` (seconds, default 7 days), `ZC_POLL`,
`ZC_PUBLIC_URL` (the site's address, for invoice links and link previews), `ZC_PULSE_UPSTREAM` (another Sotto that refreshes Pulse), `ZC_MAX_MERCHANTS`, `ZC_SIGNUPS_PER_IP_HOUR`,
`ZC_MAX_WATCHED` (unpaid invoices of the last days one merchant can have, default 2000).

Icons and link preview cards are drawn from `brand/cards.html`; rebuild them with `python3 brand/render.py` (needs Chrome).
Every invoice shares one preview card, so the amount and label never show up in a chat preview.

## API

| Method | Path | Auth | |
|---|---|---|---|
| POST | `/api/merchants` | none | `{name, ufvk, webhook?}` returns `{merchant_id, api_key, address}` (key shown once) |
| GET | `/api/merchant` | `Bearer <api_key>` | the merchant: name, webhook and `webhook_secret` |
| DELETE | `/api/merchant` | `Bearer <api_key>` | deletes the merchant and everything kept about it (also a button in the dashboard) |
| POST | `/api/invoices` | `Bearer <api_key>` | `{amount, label?, order_ref?}` returns the invoice with `uri` and `pay_url` |
| GET | `/api/invoices` | `Bearer <api_key>` | the merchant's latest 200 invoices, and `total` |
| GET | `/api/export` | `Bearer <api_key>` | every invoice and payment, as a CSV file |
| GET | `/api/alerts` | `Bearer <api_key>` | payments an invoice did not need, and signs that the account is used for more than Sotto |
| GET | `/api/invoices/<id>` | none | public invoice status (for the payment page), without the `order_ref` |
| GET | `/api/health` | none | network, chain tip, last scan |
| GET | `/api/pulse` | none | the Pulse dashboard data (mainnet) |

Invoice status: `open` -> `seen` (in a block) -> `paid` (confirmed), or `underpaid` / `expired`.

### Viewing keys

The key must have an **Orchard** part; sign-up refuses one without it. Since NU8 no new value may enter the Sapling pool
([ZIP 219](https://zips.z.cash/zip-0219)), so an address with only a Sapling receiver can be paid from Sapling funds and
nothing else, and most customers could not pay. Every invoice address has an Orchard
receiver and no other: any shielded or transparent funds can pay it, and the payment lands in the Ironwood pool.

Both encodings of [ZIP 316](https://zips.z.cash/zip-0316) are read: Revision 0 (`uview1...`) and Revision 2 (`uvf1...`), where
the key may have a post-quantum part as well.

Every invoice gets a new address. If one cannot be made, `POST /api/invoices` answers 503 and creates nothing.

To try it out, pay from **another account** than the one behind the key. A payment from an account to itself looks like
change to the wallet library, so Sotto never sees it.

### Payment cases

| Case | What Sotto does |
|---|---|
| Partial payment | `underpaid`, with the amount received so far; a top-up completes it, up to 7 days after the invoice expired |
| Overpayment | `paid`; `received_zat` is higher than `amount_zat`, there is no separate status |
| Memo reused on a second invoice | each output counts once, for the invoice the memo names, and only among that merchant's own invoices; the amount always comes from the chain. A memo that disagrees with the address is not flagged |
| Payment after expiry | credited for 7 days (`ZC_LATE_WINDOW`), not flagged. Later than that it is not credited, and shows as an alert |
| Reorg | every scan works the invoice out again from the blocks: a payment that lost its block is taken back, and one that moved to a later block goes back to `seen`. Paid invoices are checked until the payment is 100 blocks deep |
| Second payment on a paid invoice | it reaches the merchant's wallet and shows as an alert and in the export; the invoice itself does not change |

### Webhooks

`POST {id, event, invoice, order_ref, status, amount_zat, received_zat, txid, confirmations, network}`

- `invoice.paid`: the invoice is paid.
- `invoice.reverted`: a reorg took back a payment already reported as paid; `status` says where the invoice stands now.
  If the payment confirms again, another `invoice.paid` follows.

Any 2xx answer counts as delivered. Anything else is retried for 3 days, with pauses that grow to an hour. An event can
arrive twice, always with the same `id`, so skip an `id` you have already handled. One invoice's events are sent in order.
They go only to an https endpoint on a public address, and redirects are not followed: the endpoint must answer itself,
and within 10 seconds.

Every call is signed with the merchant's `webhook_secret` (returned at sign-up, and in the dashboard under Settings):
`Sotto-Signature: t=<unix time>,v1=<hex HMAC-SHA256 of "<t>.<raw body>">`. Check it before you trust a call, and refuse
an old one:

```python
import hashlib, hmac, time

def from_sotto(secret, header, raw_body):   # raw_body: the bytes as received, before any JSON parsing
    parts = dict(p.split("=", 1) for p in header.split(","))
    want = hmac.new(secret.encode(), parts["t"].encode() + b"." + raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, parts["v1"]) and abs(time.time() - int(parts["t"])) < 300
```

### Export

`GET /api/export`, or "Download history" in the dashboard, gives every invoice, oldest first, with one row per payment.
An invoice without a payment has one row; one that was topped up has several, and its `invoice_amount` stands on the first
row only, so both amount columns add up. `payment_note` marks extra and late payments. Times are UTC, amounts are in ZEC.

`usd_price` is the market price of 1 ZEC around the time of the payment and `payment_usd` is what the payment was worth at that
price. Prices come from Blockchair; Pulse saves one every half hour. Both columns are empty when none was saved within about an
hour: before this Sotto was running, on testnet, and with `ZC_PULSE_UPSTREAM`.

Text that a spreadsheet would run as a formula gets a `'` in front. Payments that belong to no invoice are left out. A
payment that was counted but is not in the wallet right now, while it reads blocks again after a reorg, keeps a row that
says so. If the wallet cannot be read, the answer is a 503.

### Alerts

`GET /api/alerts`, also shown in the dashboard. Everything is worked out from the invoices and the wallet when asked, and
nothing extra is stored.

- `invoice_payments`: payments on an invoice that did not need them. `extra`: it was already paid in full, so probably a
  duplicate. `late`: it came after the late window.
- `check_account`: true when the account looks used for more than Sotto, usually a main account connected by mistake. Two
  signs: a payment came in at an address no invoice used, or more went out than the invoices had brought in by then.
  Money going out is not a sign by itself, because moving the takings or refunding a customer looks the same.
- `other_activity`: the counts and latest dates behind that. No amounts or transactions, since an API key may be shared
  with a shop's systems and staff.

A wallet is only synced while an invoice is being watched, so a quiet shop hears about a payment with its next invoice.
`synced_to` is the time of the newest block read, or null while the wallet is catching up; alerts wait for that.

### Deleting

Deleting a merchant removes its API key, invoices, matched payments and pending webhooks at once, and its wallet files
(the viewing key and everything decrypted with it) in the watcher's next pass, usually within a minute. Deleted rows are
overwritten in the database file, and the copy in `ZC_DATA/backup` is made again. Backups you take of `ZC_DATA` are
yours to expire. A viewing key cannot be revoked, so anyone who kept a copy of it can still read that account.

## Tests

```sh
python3 -m unittest discover tests
```

With `ZC_DEVTOOL` set to a build of zcash-devtool, this also checks the keys and addresses of that build. Run it before you
move to another commit; it needs a network connection.

## License

MIT. Bundles [qrcode-generator](https://github.com/kazuhikoarase/qrcode-generator) (MIT).
