# Viva on Odoo 20

The `20.0` branch starts from `19.0` at `9c502b5`. The connector keeps its
technical name, wallet and journal links, sync dates, transaction IDs and
partial unique index. Its only dependencies are `account` and `mail`.

Use the [isolated addons path](../README.md#installation) for the full
checkout. It exposes the connector through a relative symbolic link and
leaves the Odoo 19 localization modules out of discovery.

## Tested builds

| Edition | Source |
| --- | --- |
| Community | Odoo `20.0` at `b08abc76c8ba3bb31fa4490fd70220c455a9a92b` |
| Enterprise | Complete package `20.0+e.20261109` with its bundled server and addons |

The Enterprise package identifies its core as `b0d4e4ab7a21af8ac4ef66e8cdd57198f1378f35`
and its Enterprise addons as `6e0130bc9428eea01891dfdad80ebb269bcdde84` in
`odoo/release.py`. Each edition ran with its own core and dependencies.

## Reproduce the module tests

Use separate disposable databases and configurations for each edition.
Include the isolated path and that edition's standard addons in the
configuration. On Enterprise, include the Enterprise addons too.

```bash
# Community
odoo-bin -c community.conf -d viva20_c -i account_online_viva \
  --test-tags /account_online_viva --stop-after-init

# Enterprise with native bank synchronization
odoo-bin -c enterprise.conf -d viva20_e \
  -i account_online_viva,account_online_synchronization \
  --test-tags /account_online_viva --stop-after-init

# Repeat on each installed test database with the matching configuration.
odoo-bin -c community.conf -d viva20_c -u account_online_viva \
  --test-tags /account_online_viva --stop-after-init
odoo-bin -c enterprise.conf -d viva20_e -u account_online_viva \
  --test-tags /account_online_viva --stop-after-init
```

Check for a nonzero Viva test count as well as zero failures and errors.
Fresh installations can also run Odoo's two web test entry points.
The tests mock Viva requests. They need no credentials.

## Validation on 2026-12-21

- Both editions ran 129 connector tests without failures, errors or skips,
  including runs with Odoo demo data and an existing non-euro company.
  The scheduled action was triggered twice with a repeated payment and
  imported one statement line.
- Separate clean installations with `l10n_gr` and `l10n_gr_edi` loaded the
  official Odoo 20 localization on each edition. Enterprise also included
  `l10n_gr_reports`, `account_accountant` and `account_online_synchronization`.
- With the Greek chart configured, a simulated feed posted a €881.25 opening
  balance, a €17.50 debit and a €29.25 credit. The €600 reserve hold was
  ignored. After `-u account_online_viva`, the wallet, journal, scheduled
  action, statement lines and journal entries retained their IDs. Repeating
  the seven-day overlap created no duplicates and preserved the sync date.
- A separate local Chromium test harness ran ten checks per edition. These
  covered journal setup, dashboard status, a simulated outage and its error
  link, saving and testing credentials, manual and date-range imports, and
  Reset Sync. Community displayed the transaction list and details. Enterprise
  opened Bank Matching.

These are Odoo 20 installation and module update checks. A production
database moving from 19.0 still needs the standard Odoo database upgrade and
validation on a copy. No live Viva calls or production data were used.
