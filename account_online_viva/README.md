# Viva Bank Connector (`account_online_viva`)

This Odoo 20 module imports Viva.com business account transactions as bank
statement lines. Odoo connects directly to the Viva REST API with your own
credentials. The connector runs on Community and Enterprise.

## What It Does

- Imports Viva business-account **IBAN ledger transactions** as
  `account.bank.statement.line` records on a bank journal
- **Scheduled polling** every 12 hours via an `ir.cron` job (incremental, with a
  7-day overlap window so nothing is missed at the boundary)
- **Manual fetch** from the bank journal's dashboard card or, for Community
  managers without dashboard access, from the journal form
- **Date-range fetch** (card ⋮ menu › *Viva.com*) for one-off historical
  imports (does not move the incremental cursor)
- **Test Connection** in Settings checks the credentials before the first sync
- **Idempotent** — transactions are de-duplicated by Viva transaction id, so
  re-runs and overlapping windows never create duplicates
- Imports only real balance movements (Viva `typeId` 20/21); available-balance
  holds such as card-authorisation reserves (`typeId` 32) are ignored
- Readable labels from Viva's transaction sub-types, enriched from the other
  Data Services feeds: clearance and commission lines carry the shop order
  reference and customer of the settled sale ("Card payments clearance:
  Shop order 1042, CUSTOMER NAME"), card purchases carry merchant, city,
  country, masked card and MCC ("ACME SUPPLIES, ATHENS GRC (Card
  purchase ••1234)")
- Books an **opening balance** from Viva's MT940 statement on the first
  automatic sync, so the journal balance matches Viva
- Skips transactions whose currency differs from the journal currency (a run
  where *everything* is skipped is flagged as an error and does not advance
  the incremental cursor), and transactions dated on or before an accounting
  lock date
- **Multi-company** with per-company API credentials
- **Community** opens a read-only list of the journal's transactions.
  **Enterprise** opens Bank Matching when `account_accountant` is installed.

## How It Works

- **`VivaClient`** (`models/viva_client.py`) — a plain Python client for the Viva
  REST API: OAuth2 client-credentials token, wallet listing, and paginated
  transaction search. It has no ORM dependencies, so it is unit-testable in
  isolation.
- **`viva.account`** (`models/viva_account.py`) — links one Viva **wallet** to
  one Odoo **bank journal**. It holds the sync window state
  (`sync_start_date`, `last_successful_to`, `last_error`) and orchestrates the
  fetch → map → de-duplicate → create pipeline.
- **Statement-line dedup** — a `viva_transaction_id` field on
  `account.bank.statement.line` backed by a partial unique index on
  `(journal_id, viva_transaction_id)`, plus a Python pre-filter and an
  `IntegrityError` fallback for concurrent races.
- **Bank-feed source** — registers `viva` as a statement source on bank
  journals, alongside Odoo's built-in sources.

## Requirements

- **Odoo 20** with a configured chart of accounts and a bank suspense account
- A **Viva.com business account** with API access
- **Viva API credentials** — the **Account Transactions credentials**
  (*Διαπιστευτήρια συναλλαγών λογαριασμού*): an OAuth2 Client ID and Client Secret
- **Data Services API enabled on those credentials.** The connector reads
  transaction data through Viva's Data Services API, which requires the OAuth
  scope `urn:viva:payments:biservices:datafileapi`. This scope is **not granted
  by default** — Viva must enable Data Services on the credential's User Role.
  See [Viva access requirements](#viva-access-requirements) below.

No external Python packages required (uses `requests` shipped with Odoo).

**Dependencies:** `account`, `mail` (both hard).

## Installation

On branch `20.0`, add `/path/to/odoo-modules/addons/20.0` to your existing
addons path or copy just `account_online_viva` into an Odoo 20 addons directory.
The [repository root](../README.md) contains Odoo 19 localization modules
that must stay off the Odoo 20 path.

```bash
odoo-bin -c /path/to/odoo.conf -d my_database -i account_online_viva --stop-after-init
```

## Configuration

1. **Credentials** — in *Settings > Accounting > Bank Feeds > Viva.com*,
   select Demo or Production and enter the Client ID and Client Secret for
   the active company. The secret requires Settings access. An accounting
   manager with access to the settings page can use **Test Connection**.
2. **Connect a wallet** — in *Invoicing / Accounting > Configuration > Journals*,
   open a bank journal. Make sure the wallet currency is active and matches
   the journal currency, which defaults to the company currency. Choose
   **Viva.com** under *Bank Feeds*, enter the wallet ID and save.
3. **Review** — the journal form shows the earliest import date (defaults to
   90 days back), the *Fetched Until* date and the last error, if any. The
   underlying *Viva Accounts* list is under *Accounting > Configuration* in
   debug mode only, like Odoo's own *Online Synchronization*.

## Usage

- **Automatic:** the cron *"Viva: fetch bank transactions"* runs every 12 hours
  and imports new transactions for every account whose journal has *Bank
  Feeds* set to *Viva.com* (switching it away pauses the account). Each account syncs
  inside its own savepoint, so one account failing does not block the others;
  failures are recorded on the account (`last_error`) and posted to its chatter.
- **Manual (current window):** click **Fetch Transactions** on the bank
  journal's dashboard card. A failed fetch shows a red notification and the
  card reads *Last fetch failed* (hover for the error, click for the journal).
- **Manual (historical range):** card ⋮ menu › *Viva.com* › **Fetch Date
  Range** imports a specific period without disturbing the incremental
  watermark.
- **Reset Sync** (managers, card ⋮ menu) clears the watermark so the next
  fetch restarts from the earliest import date; dedup prevents duplicates.

Community managers without the dashboard can use the same actions under
*Bank Feeds* on the journal form. After a successful fetch, open a transaction
to check the date, amount, label and Viva transaction ID. Bank reconciliation
requires Enterprise with `account_accountant`.

## Limitations

- **Opening balance:** booked once, on the first *automatic* sync, from the
  MT940 closing balance of the day before the earliest import date (up to 14
  days back). Viva lines imported earlier with *Fetch Date Range* don't
  prevent it; a journal that already holds non-Viva lines (manual entries, a
  file import) gets none, since its balance already exists. If a backfill
  imported lines *before* the earliest import date, the opening line is dated
  after them. Set the *earliest import date* before
  the first sync: backfilling a period *before* that date with *Fetch Date
  Range* double counts, since the opening line already includes it (delete
  the opening line and *Reset Sync* after a deep backfill). The same goes for
  moving the earliest import date back and running *Reset Sync*: the older
  lines are imported on top of an opening line that already includes them,
  so delete the opening line first. Like Odoo's own
  online sync, the opening line must be reconciled once against your
  opening-balance / equity account.
- **Enrichment is best effort:** the sales and card-expenses calls fail
  soft (plain labels, a warning in the log). Two sales with the same amount on
  the same day (typical for the flat refund fee) are matched in feed order, so
  the customer named on a *commission* line can be swapped between them.
  Foreign-currency card purchases do not appear in the card-expenses feed and
  keep the plain "MERCHANT (Card purchase)" label. The earlier connector
  used the Data Services token successfully for the sales endpoint.
- **Card data:** Viva exposes no original currency/amount for foreign card
  purchases (only the separate foreign-currency fee line mentions them), and
  no receipt reference.

## Security

- **Viva Accounts:** read-only for *Invoicing & Banks* users
  (`account.group_account_basic`); create and update for *Accounting Managers*
  (`account.group_account_manager`). Fetching is open to either group:
  Community never grants the basic group to accounting managers.
- **Client Secret:** restricted to *Settings* users (`base.group_system`) and
  excluded from copy, on both the company field and its settings mirror.
- **Reset Sync**, **Test Connection** and wallet discovery are manager-only.
  The manual fetch actions also enforce the basic-or-manager check in Python,
  so they cannot be triggered over RPC by an unprivileged user.
- Company access rules also apply when journals are shared with branches.
  Only the creator can use a setup or fetch wizard in the enabled companies.
  Sync bookkeeping runs with elevated rights and the originating user remains
  the creator of the statement lines.

## Viva API

| Purpose            | Method & Path                                                | OAuth scope |
|--------------------|--------------------------------------------------------------|-------------|
| OAuth2 token       | `POST {accounts-host}/connect/token`                         | — (client-credentials) |
| Wallet discovery   | `GET {api-host}/merchants/v1/wallets`                        | `urn:viva:payments:core:api:merchants:wallets` |
| Transaction search | `POST {api-host}/dataservices/v2/accounttransactions/Search` | `urn:viva:payments:biservices:datafileapi` |
| Sale transactions (enrichment) | `POST {api-host}/dataservices/v2/transactions/Search` | `urn:viva:payments:biservices:datafileapi` |
| Card expenses (enrichment) | `POST {api-host}/dataservices/v1/issuing/merchantexpenses` | `urn:viva:payments:biservices:datafileapi` |
| MT940 (opening balance) | `GET {api-host}/dataservices/v2/merchants/mt940?ReportDate=` | `urn:viva:payments:biservices:datafileapi` |

Hosts by environment:

- **Demo:** `demo-accounts.vivapayments.com` / `demo-api.vivapayments.com`
- **Production:** `accounts.vivapayments.com` / `api.vivapayments.com`

Set the system parameter `account_online_viva.timeout` to a positive integer
in seconds. Missing, invalid and nonpositive values use 60 seconds.

### Viva access requirements

Transaction data is served by Viva's **Data Services API**. Every
`/dataservices/*` endpoint (account transactions, exports, MT940, webhook
subscriptions) requires a single OAuth scope:
**`urn:viva:payments:biservices:datafileapi`**.

This scope is **gated**: a freshly created Account Transactions credential is
*not* authorized for it by default. Requesting a token for it returns
`invalid_scope`, and the data endpoints reject any other token with
`401 — "The audience is invalid"` (Data Services needs a `biservices`-audience
token, whereas ordinary credentials only mint `core_api`-audience tokens). To
enable it, ask Viva (account manager / support) to grant the **Data Services
API** to the credential's **User Role**.

Wallet discovery additionally needs working **Wallet API** access
(`urn:viva:payments:core:api:merchants:wallets`). This is optional — IBANs can be
configured manually if the Wallet API is not enabled.

You can verify access without Odoo using the bundled smoke test (it reads
credentials from environment variables — never pass secrets on the command line):

```bash
export VIVA_CLIENT_ID=... VIVA_CLIENT_SECRET=... VIVA_ENV=production
python3 account_online_viva/scripts/test_viva_dataservices.py \
    --token-only --scope urn:viva:payments:biservices:datafileapi
# Expect HTTP 200 once Data Services is enabled; `invalid_scope` means it is not.
```

## Status

This module is **Alpha**. The [Odoo 20 checks](ODOO20.md) use simulated
Viva responses on Community and Enterprise. The earlier Odoo 19 connector
was tested against production on 2026-07-07 for the `datafileapi` token,
`POST /dataservices/v2/accounttransactions/Search` and pagination through
`HTTP 204 No Content`. The client ignores the deprecated `totalPages` field.

Remaining TODO (blocked on credentials, not code):

- **Wallet discovery** needs a **core_api-audience credential** with Wallet API
  access (`urn:viva:payments:core:api:merchants:wallets`). Data Services
  credentials are biservices-only: they cannot mint that scope
  (`invalid_scope`), and the wallet endpoints reject biservices tokens with
  401 *audience invalid*. Until Viva provides such a credential, wallet
  discovery is not available: the *Discover Wallets* wizard stays in the
  code but is not linked from any menu. Set the wallet id on the bank journal
  instead (the `walletId` appears in the transaction data).

Wallet-response field names are still coded defensively (multiple key
spellings tolerated) and should be confirmed once Wallet API access is
granted.

## License

LGPL-3
