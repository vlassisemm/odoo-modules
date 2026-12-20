# Odoo Modules · 20.0

This branch ports [Viva Bank Connector](account_online_viva/) to Odoo 20
Community and Enterprise. It imports Viva.com business account transactions
directly into bank journals, on demand or every 12 hours.

## Installation

Use the `20.0` branch and add **`odoo-modules/addons/20.0`** to the existing
addons path. This directory links to `account_online_viva` and exposes only
the Odoo 20 connector.

```ini
[options]
addons_path = /path/to/odoo-modules/addons/20.0,/path/to/odoo/addons
```

Keep any existing Enterprise paths. If the deployment does not preserve
symbolic links, copy the `account_online_viva` directory into an existing
Odoo 20 addons directory instead.

```bash
odoo-bin -c /path/to/odoo.conf -d my_database -i account_online_viva --stop-after-init
```

See the [setup guide](account_online_viva/README.md#configuration) for
credentials, wallet IDs and the first import. The
[compatibility notes](account_online_viva/ODOO20.md) cover the tested builds
and upgrade checks.

## Odoo 19

Use branch `19.0` for the Odoo 19 versions of Viva, `l10n_gr_afm` and the
patched `l10n_gr_edi`. The two localization directories at the repository root
still contain their Odoo 19 sources. **Keep the repository root off Odoo 20's
addons path** so the old myDATA override cannot shadow Odoo 20's own module.

## License

[LGPL-3.0](LICENSE) unless stated otherwise in the individual manifests.
