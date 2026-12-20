# Copyright 2026 Vlassis Emmanouil
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl).
{
    'name': 'Viva Bank Connector',
    'version': '20.0.1.5.0',
    'category': 'Accounting/Accounting',
    'summary': 'Import Viva (viva.com) business-account transactions as bank statement lines',
    'description': 'Connect a Viva.com wallet to a bank journal. Import transactions '
                   'on demand, by date range or automatically every 12 hours.',
    'author': 'Vlassis Emmanouil',
    'website': 'https://github.com/vlassisemm/odoo-modules',
    'license': 'LGPL-3',
    'development_status': 'Alpha',
    'maintainers': ['vlassisemm'],
    'depends': ['account', 'mail'],
    'data': [
        'security/ir.access.csv',
        'data/ir_cron.xml',
        'views/viva_fetch_wizard_views.xml',
        'views/viva_account_views.xml',
        'views/viva_setup_wizard_views.xml',
        'views/res_config_settings_views.xml',
        'views/account_bank_statement_line_views.xml',
        'views/account_journal_views.xml',
        'views/account_journal_dashboard_views.xml',
    ],
    'assets': {},
}
