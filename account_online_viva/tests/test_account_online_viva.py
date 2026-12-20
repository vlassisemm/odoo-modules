# Copyright 2026 Vlassis Emmanouil
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl).
from datetime import date
from unittest.mock import MagicMock, patch

from lxml import etree
from psycopg2 import IntegrityError

from odoo.exceptions import AccessError, UserError as OdooUserError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user
from odoo.tools import mute_logger

from odoo.addons.account_online_viva.models.viva_client import VivaClient, VivaApiError

VIVA_PATH = 'odoo.addons.account_online_viva.models.viva_client.http_requests'


def _resp(json_data, status=200):
    r = MagicMock()
    r.status_code = status
    if status == 204:
        # 204 No Content has an empty body: .json() raises.
        r.json.side_effect = ValueError('No JSON object could be decoded')
    else:
        r.json.return_value = json_data
    r.raise_for_status.side_effect = None if status < 400 else Exception('http %s' % status)
    return r


@tagged('post_install', '-at_install', 'account_online_viva')
class VivaTransactionCase(TransactionCase):
    pass


class TestModuleInstall(VivaTransactionCase):
    def test_module_installed(self):
        module = self.env['ir.module.module'].search([('name', '=', 'account_online_viva')])
        self.assertEqual(module.state, 'installed')


class TestCompanyCredentials(VivaTransactionCase):
    def test_fields_exist_and_default(self):
        company = self.env.company
        company.viva_client_id = 'cid'
        company.viva_client_secret = 'secret'
        self.assertEqual(company.viva_environment, 'demo')

    def test_secret_is_system_only_and_not_copied(self):
        manager = new_test_user(self.env, login='viva_credentials', groups='account.group_account_manager')
        for model in ('res.company', 'res.config.settings'):
            with self.subTest(model=model):
                fields = self.env[model].with_user(manager).fields_get(['viva_client_secret'])
                self.assertNotIn('viva_client_secret', fields)
                self.assertFalse(self.env[model]._fields['viva_client_secret'].copy)

    def test_config_settings_roundtrip(self):
        settings = self.env['res.config.settings'].create({'viva_client_id': 'abc'})
        settings.execute()
        self.assertEqual(self.env.company.viva_client_id, 'abc')


class TestVivaClient(VivaTransactionCase):
    @patch(VIVA_PATH)
    def test_token_uses_demo_host_and_caches(self, req):
        req.post.return_value = _resp({'access_token': 'tok', 'expires_in': 3600})
        client = VivaClient('cid', 'sec', 'demo')
        self.assertEqual(client._token(), 'tok')
        self.assertEqual(client._token(), 'tok')  # cached
        self.assertEqual(req.post.call_count, 1)
        url = req.post.call_args.args[0] if req.post.call_args.args else req.post.call_args.kwargs['url']
        self.assertIn('demo-accounts.vivapayments.com/connect/token', url)
        # Data Services scope, verified live against production (2026-07-07).
        data = req.post.call_args.kwargs['data']
        self.assertEqual(data['scope'], 'urn:viva:payments:biservices:datafileapi')

    @patch(VIVA_PATH)
    def test_token_refreshes_after_expiry(self, req):
        req.post.return_value = _resp({'access_token': 'tok', 'expires_in': 3600})
        client = VivaClient('cid', 'sec', 'demo')
        with patch('odoo.addons.account_online_viva.models.viva_client.time') as t:
            t.monotonic.side_effect = iter([0, 10 ** 6, 10 ** 6, 10 ** 6, 10 ** 6])
            client._token()
            client._token()  # cached token is long expired -> must re-request
        self.assertEqual(req.post.call_count, 2)

    @patch(VIVA_PATH)
    def test_list_wallets_requests_wallet_scope(self, req):
        req.post.return_value = _resp({'access_token': 'tok', 'expires_in': 3600})
        req.get.return_value = _resp([])
        client = VivaClient('cid', 'sec', 'demo')
        client.list_wallets()
        # The Wallet API is core_api-audience: it needs its own scope, not the
        # Data Services one.
        data = req.post.call_args.kwargs['data']
        self.assertEqual(data['scope'], 'urn:viva:payments:core:api:merchants:wallets')

    @patch(VIVA_PATH)
    def test_list_wallets_maps_fields(self, req):
        req.post.return_value = _resp({'access_token': 'tok', 'expires_in': 3600})
        req.get.return_value = _resp([
            {'walletId': 'W1', 'iban': 'GR16...', 'currencyCode': 978,
             'available': 12.5, 'friendlyName': 'Main'},
        ])
        client = VivaClient('cid', 'sec', 'demo')
        wallets = client.list_wallets()
        self.assertEqual(wallets[0]['wallet_id'], 'W1')
        self.assertEqual(wallets[0]['currency_code'], 978)
        self.assertEqual(wallets[0]['balance'], 12.5)
        self.assertEqual(wallets[0]['name'], 'Main')

    @patch(VIVA_PATH)
    def test_list_wallets_normalizes_numeric_wallet_id(self, req):
        req.post.return_value = _resp({'access_token': 'tok', 'expires_in': 3600})
        req.get.return_value = _resp([
            {'walletId': 123456789012, 'iban': 'GR16...', 'currencyCode': 978},
        ])
        client = VivaClient('cid', 'sec', 'demo')
        wallets = client.list_wallets()
        self.assertEqual(wallets[0]['wallet_id'], '123456789012')

    @patch(VIVA_PATH)
    def test_token_failure_not_rewrapped_by_list_wallets(self, req):
        req.post.side_effect = Exception('connection refused')
        client = VivaClient('cid', 'sec', 'demo')
        with self.assertRaises(VivaApiError) as ctx:
            client.list_wallets()
        self.assertTrue(
            str(ctx.exception).startswith('OAuth token request failed'),
            'Expected token error to propagate unchanged, got: %s' % ctx.exception,
        )

    @patch(VIVA_PATH)
    def test_search_transactions_posts_date_range(self, req):
        req.post.side_effect = [
            _resp({'access_token': 'tok', 'expires_in': 3600}),
            _resp({
                'currentPage': 1,
                'pageSize': 500,
                'totalPages': 1,
                'data': [{'accountTransactionId': 'T1', 'amount': -5.0}],
            }),
        ]
        client = VivaClient('cid', 'sec', 'production')
        txns = client.search_transactions('W1', date(2026, 1, 1), date(2026, 1, 31))
        self.assertEqual(txns[0]['accountTransactionId'], 'T1')
        search_url = req.post.call_args.args[0]
        # v2: the v1 path returns 403 even with a valid token (verified live).
        self.assertIn('/dataservices/v2/accounttransactions/Search', search_url)
        body = req.post.call_args.kwargs['json']
        params = req.post.call_args.kwargs['params']
        self.assertEqual(body['WalletId'], 'W1')
        self.assertEqual(body['DateFrom'], '2026-01-01')
        self.assertEqual(body['DateTo'], '2026-01-31')
        self.assertEqual(params['PageSize'], 500)
        self.assertEqual(params['Page'], 1)
        self.assertEqual(params['OrderBy'], 'Ascending')

    @patch(VIVA_PATH)
    def test_search_transactions_pages_until_204(self, req):
        # totalPages is DEPRECATED in the Viva spec: the client must keep
        # paginating (full pages) until HTTP 204 No Content, ignoring totalPages.
        req.post.side_effect = [
            _resp({'access_token': 'tok', 'expires_in': 3600}),
            _resp({'data': [{'accountTransactionId': 'T1', 'amount': -5.0}]}),
            _resp({'data': [{'accountTransactionId': 'T2', 'amount': 7.0}]}),
            _resp(None, status=204),
        ]
        client = VivaClient('cid', 'sec', 'production')
        txns = client.search_transactions(
            '123456789012', date(2026, 1, 1), date(2026, 1, 31), page_size=1)
        self.assertEqual([txn['accountTransactionId'] for txn in txns], ['T1', 'T2'])
        self.assertEqual(req.post.call_args_list[1].kwargs['json']['WalletId'], 123456789012)
        pages = [call.kwargs['params']['Page'] for call in req.post.call_args_list[1:]]
        self.assertEqual(pages, [1, 2, 3])

    @patch(VIVA_PATH)
    def test_search_transactions_empty_window_returns_no_rows(self, req):
        # A window with zero transactions answers 204 No Content (verified
        # live); that is an empty result, not an error.
        req.post.side_effect = [
            _resp({'access_token': 'tok', 'expires_in': 3600}),
            _resp(None, status=204),
        ]
        client = VivaClient('cid', 'sec', 'production')
        txns = client.search_transactions('W1', date(2026, 1, 1), date(2026, 1, 31))
        self.assertEqual(txns, [])

    @patch(VIVA_PATH)
    def test_search_transactions_raises_at_page_safety_cap(self, req):
        # Exceeding the safety cap must abort loudly instead of silently
        # importing a truncated window (the watermark would then advance past
        # transactions that were never fetched).
        def post_side_effect(*args, **kwargs):
            url = args[0] if args else kwargs.get('url', '')
            if url.endswith('/connect/token'):
                return _resp({'access_token': 'tok', 'expires_in': 3600})
            page = kwargs['params']['Page']
            return _resp({'data': [{'accountTransactionId': 'T%s' % page}]})
        req.post.side_effect = post_side_effect
        client = VivaClient('cid', 'sec', 'production')
        with patch(
                'odoo.addons.account_online_viva.models.viva_client.MAX_PAGES', 3):
            with self.assertRaises(VivaApiError) as ctx:
                client.search_transactions(
                    '123', date(2026, 1, 1), date(2026, 1, 31), page_size=1)
        # One token request + exactly MAX_PAGES page requests (not endless).
        self.assertEqual(req.post.call_count, 1 + 3)
        self.assertIn('wallet 123', str(ctx.exception))

    def test_search_transactions_uses_post_paged(self):
        with patch.object(VivaClient, '_post_paged', autospec=True, return_value=[]) as paged:
            VivaClient('cid', 'sec', 'demo').search_transactions(
                'W1', date(2026, 1, 1), date(2026, 1, 31))
        args = paged.call_args.args
        self.assertEqual(args[1], '/dataservices/v2/accounttransactions/Search')
        self.assertEqual(args[3], 500)


class VivaCommon(VivaTransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        # Demo companies can have posted entries in another currency.
        eur = cls.env.ref('base.EUR')
        if not eur.active:
            eur.active = True
        # A fresh database without demo data has no chart of accounts.
        if not cls.company.account_journal_suspense_account_id:
            cls.company.account_journal_suspense_account_id = cls.env['account.account'].create({
                'name': 'Viva Test Suspense', 'code': 'VIVASUSP', 'account_type': 'asset_current',
            })
        cls.journal = cls.env['account.journal'].create({
            'name': 'Viva Bank', 'type': 'bank', 'code': 'VIVA1',
            'currency_id': eur.id,
        })
        cls.account = cls.env['viva.account'].create({
            'name': 'Main wallet', 'journal_id': cls.journal.id, 'wallet_id': 'W1',
        })


class TestVivaAccountModel(VivaCommon):
    def test_default_sync_start_date_90_days(self):
        self.assertTrue(self.account.sync_start_date)

    @mute_logger('odoo.sql_db')
    def test_journal_unique(self):
        with self.assertRaises(IntegrityError):
            self.env['viva.account'].create({
                'name': 'dup', 'journal_id': self.journal.id, 'wallet_id': 'W2'})

    @mute_logger('odoo.sql_db')
    def test_wallet_unique_per_company(self):
        journal2 = self.env['account.journal'].create({
            'name': 'Viva Wallet Dup', 'type': 'bank', 'code': 'VWDUP'})
        with self.assertRaises(IntegrityError):
            self.env['viva.account'].create({
                'name': 'dup wallet', 'journal_id': journal2.id, 'wallet_id': 'W1'})
            self.env.flush_all()

    def test_create_sets_journal_bank_statements_source(self):
        journal = self.env['account.journal'].create({
            'name': 'Viva Src', 'type': 'bank', 'code': 'VSRC1'})
        self.assertNotEqual(journal.bank_statements_source, 'viva')
        self.env['viva.account'].create({
            'name': 'src', 'journal_id': journal.id, 'wallet_id': 'WSRC'})
        self.assertEqual(journal.bank_statements_source, 'viva')

    def test_get_client_reads_company_creds(self):
        self.company.viva_client_id = 'cid'
        self.company.sudo().viva_client_secret = 'sec'
        client = self.account._viva_get_client()
        self.assertEqual(client.client_id, 'cid')
        self.assertEqual(client.environment, 'demo')


class TestVivaAccountMultiCompany(VivaCommon):
    def test_other_company_record_hidden(self):
        other_company = self.env['res.company'].create({'name': 'Other Co'})
        other_journal = self.env['account.journal'].create({
            'name': 'OJ', 'type': 'bank', 'code': 'OJ1', 'company_id': other_company.id})
        other_acc = self.env['viva.account'].create({
            'name': 'other', 'journal_id': other_journal.id, 'wallet_id': 'WX',
            'company_id': other_company.id})
        user = self.env['res.users'].create({
            'name': 'Acct', 'login': 'acct_viva',
            'company_id': self.company.id, 'company_ids': [(6, 0, self.company.ids)],
            'group_ids': [(4, self.env.ref('account.group_account_user').id)]})
        visible = self.env['viva.account'].with_user(user).search([])
        self.assertIn(self.account, visible)
        self.assertNotIn(other_acc.id, visible.ids)

    def test_company_must_match_journal_company(self):
        other_company = self.env['res.company'].create({'name': 'Mismatch Co'})
        other_journal = self.env['account.journal'].create({
            'name': 'Mismatch Journal',
            'type': 'bank',
            'code': 'MMJ',
            'company_id': other_company.id,
        })
        with self.assertRaises(OdooUserError):
            self.env['viva.account'].create({
                'name': 'bad',
                'journal_id': other_journal.id,
                'wallet_id': 'BAD',
                'company_id': self.company.id,
            })


class TestVivaAccess(VivaCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.basic = new_test_user(cls.env, login='viva_basic', groups='account.group_account_basic')
        cls.manager = new_test_user(cls.env, login='viva_manager', groups='account.group_account_manager')

    def test_basic_can_fetch_but_cannot_manage(self):
        account = self.account.with_user(self.basic)
        self.assertEqual(account.wallet_id, 'W1')
        with self.assertRaises(AccessError):
            account.write({'wallet_id': 'other'})
        with self.assertRaises(AccessError):
            account.action_viva_reset_sync()
        with self.assertRaises(AccessError):
            self.env['viva.setup.wizard'].with_user(self.basic).create({})
        wizard = self.env['viva.fetch.wizard'].with_user(self.basic).create({
            'viva_account_id': account.id,
            'date_from': date(2026, 2, 1), 'date_to': date(2026, 2, 28),
        })
        with patch(VIVA_PATH) as req:
            req.post.side_effect = [
                _resp({'access_token': 'test-token', 'expires_in': 3600}),
                _resp([{'accountTransactionId': 'B1', 'amount': 5.0,
                        'valueDate': '2026-02-02', 'currencyCode': 978}]),
            ]
            action = wizard.action_fetch()
        self.assertEqual(action['res_model'], 'account.bank.statement.line')
        line = self.env['account.bank.statement.line'].search([
            ('journal_id', '=', self.journal.id), ('viva_transaction_id', '=', 'B1')])
        self.assertEqual(line.create_uid, self.basic)
        self.assertEqual(line.amount, 5)
        self.assertFalse(account.last_successful_to)

    def test_wizards_are_private_to_their_creator(self):
        for model, vals in (
            ('viva.setup.wizard', {}),
            ('viva.fetch.wizard', {'viva_account_id': self.account.id}),
        ):
            with self.subTest(model=model):
                wizard = self.env[model].with_user(self.manager).create(vals)
                self.assertTrue(wizard.has_access('read'))
                self.assertFalse(wizard.with_user(self.env.ref('base.user_admin')).has_access('read'))

    def test_manager_cannot_reset_another_company(self):
        self.account.last_successful_to = date(2026, 4, 1)
        other = self.env['res.company'].create({'name': 'Other Viva company'})
        manager = new_test_user(self.env, login='viva_other', groups='account.group_account_manager',
                                company_id=other.id)
        account = self.account.with_user(manager).with_context(allowed_company_ids=other.ids)
        with self.assertRaises(AccessError):
            account.action_viva_reset_sync()
        self.assertEqual(self.account.last_successful_to, date(2026, 4, 1))

    def test_setup_wizard_limited_to_enabled_companies(self):
        other = self.env['res.company'].create({'name': 'Other Viva company'})
        wizard = self.env['viva.setup.wizard'].with_user(self.manager).with_context(
            allowed_company_ids=self.company.ids)
        with self.assertRaises(AccessError):
            wizard.create({'company_id': other.id})

    def test_invoicing_only_journal_hides_wallet_and_errors(self):
        user = new_test_user(self.env, login='viva_billing', groups='account.group_account_invoice')
        journal = self.journal.with_user(user)
        self.assertTrue(journal.has_access('read'))
        self.assertFalse(journal.fields_get([
            'viva_account_ids', 'viva_account_id', 'viva_wallet_id', 'viva_sync_start_date',
            'viva_last_successful_to', 'viva_last_error',
        ]))
        with self.assertRaises(AccessError):
            journal.action_viva_fetch_range()

    def test_branch_user_does_not_inherit_parent_wallet(self):
        self.account.last_error = 'Parent-only error'
        self.assertEqual(self.journal.viva_wallet_id, 'W1')
        self.assertEqual(self.journal.viva_last_error, 'Parent-only error')
        branch = self.env['res.company'].create({'name': 'Viva branch', 'parent_id': self.company.id})
        user = new_test_user(self.env, login='viva_branch', groups='account.group_account_basic',
                             company_id=branch.id)
        journal = self.journal.with_user(user).with_context(allowed_company_ids=branch.ids)
        # A parent journal can be shared with a branch, a Viva account cannot.
        self.assertTrue(journal.has_access('read'))
        self.assertFalse(self.account.with_env(journal.env).has_access('read'))
        self.assertFalse(journal.viva_account_id)
        self.assertFalse(journal.viva_wallet_id)
        self.assertFalse(journal.viva_last_error)
        self.assertFalse(journal.viva_sync_start_date)
        self.assertFalse(journal.search([('id', '=', journal.id), ('viva_account_id', '!=', False)]))
        self.assertFalse(journal.search([('id', '=', journal.id), ('viva_account_id', '=', self.account.id)]))
        with patch(VIVA_PATH) as req, self.assertRaises(AccessError):
            self.account.with_env(journal.env).action_viva_fetch_now()
        req.post.assert_not_called()

    def test_manager_can_use_manual_actions_with_or_without_dashboard(self):
        menus = self.env['ir.ui.menu'].with_user(self.manager)._visible_menu_ids()
        has_dashboard = self.env.ref('account.menu_board_journal_1').id in menus
        journal = self.journal.with_user(self.manager)
        form = journal.get_view(self.env.ref('account.view_account_journal_form').id, 'form')
        dashboard = journal.get_view(self.env.ref('account.account_journal_dashboard_kanban_view').id, 'kanban')
        form_buttons = etree.fromstring(form['arch']).xpath('//button/@name')
        dashboard_links = etree.fromstring(dashboard['arch']).xpath('//a/@name')
        for action in ('action_viva_fetch_now', 'action_viva_fetch_range', 'action_viva_reset_sync'):
            with self.subTest(action=action):
                if has_dashboard:
                    self.assertIn(action, dashboard_links)
                    self.assertNotIn(action, form_buttons)
                else:
                    self.assertIn(action, form_buttons)


class TestStatementLineDedup(VivaCommon):
    def _line(self, viva_id):
        return self.env['account.bank.statement.line'].create({
            'journal_id': self.journal.id, 'amount': 1.0,
            'payment_ref': 'x', 'viva_transaction_id': viva_id})

    def test_field_exists(self):
        line = self._line('T1')
        self.assertEqual(line.viva_transaction_id, 'T1')

    @mute_logger('odoo.sql_db')
    def test_duplicate_viva_id_rejected(self):
        self._line('T1')
        self.env.flush_all()
        with self.assertRaises(IntegrityError):
            self._line('T1')
            self.env.flush_all()

    def test_null_viva_id_allowed_multiple(self):
        a = self.env['account.bank.statement.line'].create({
            'journal_id': self.journal.id, 'amount': 1.0, 'payment_ref': 'a'})
        b = self.env['account.bank.statement.line'].create({
            'journal_id': self.journal.id, 'amount': 2.0, 'payment_ref': 'b'})
        self.env.flush_all()
        self.assertTrue(a.id and b.id)


class TestJournalSource(VivaCommon):
    def test_viva_in_available_sources(self):
        sources = self.journal.fields_get(['bank_statements_source'])['bank_statements_source']['selection']
        keys = [key for key, label in sources]
        self.assertIn('undefined', keys)
        self.assertEqual(keys.count('viva'), 1)
        if 'account_online_account_id' in self.journal._fields:
            self.assertIn('online_sync', keys)

    def test_manager_can_select_viva_on_bank_journal(self):
        manager = new_test_user(self.env, login='viva_config', groups='account.group_account_manager')
        arch = self.journal.with_user(manager).get_view(
            self.env.ref('account.view_account_journal_form').id, 'form')['arch']
        group = etree.fromstring(arch).xpath("//group[@name='bank_account_number']")[0]
        self.assertTrue(group.xpath("./field[@name='bank_statements_source'][@widget='radio']"))
        self.assertTrue(group.xpath("./field[@name='viva_wallet_id']"))

    def test_viva_account_id_computed(self):
        self.assertEqual(self.journal.viva_account_id, self.account)

    def test_journal_fetch_action_delegates_to_viva_account(self):
        with patch.object(type(self.account), 'action_viva_fetch_now') as fetch_now:
            fetch_now.return_value = {'type': 'ir.actions.act_window'}
            action = self.journal.action_viva_fetch_now()
        self.assertEqual(action['type'], 'ir.actions.act_window')
        fetch_now.assert_called_once()


class TestVivaMapping(VivaCommon):
    def test_currency_numeric_and_alpha(self):
        eur = self.env.ref('base.EUR')
        self.assertEqual(self.account._viva_currency_from_code(978), eur)
        self.assertEqual(self.account._viva_currency_from_code('978'), eur)
        self.assertEqual(self.account._viva_currency_from_code('EUR'), eur)
        self.assertFalse(self.account._viva_currency_from_code('ZZZ'))

    def test_currency_numeric_resolves_any_iso_code(self):
        # Any ISO-4217 numeric code must resolve via base data (res.currency
        # iso_numeric), not a hand-maintained subset.
        try_currency = self.env['res.currency'].with_context(
            active_test=False).search([('name', '=', 'TRY')], limit=1)
        self.assertTrue(try_currency)
        self.assertEqual(self.account._viva_currency_from_code(949), try_currency)
        self.assertEqual(self.account._viva_currency_from_code('949'), try_currency)

    def test_map_transaction(self):
        raw = {'accountTransactionId': 'T7', 'amount': -12.345,
               'valueDate': '2026-02-03T10:00:00', 'counterPart': 'ACME',
               'currencyCode': 978, 'typeId': 5, 'subTypeId': 9}
        m = self.account._viva_map_transaction(raw)
        self.assertEqual(m['viva_transaction_id'], 'T7')
        self.assertEqual(m['amount'], -12.35)
        self.assertEqual(str(m['date']), '2026-02-03')
        self.assertEqual(m['partner_name'], 'ACME')
        self.assertIn('ACME', m['payment_ref'])
        self.assertEqual(m['transaction_details'], raw)

    def test_map_transaction_no_label_fields_yields_viva_transaction(self):
        raw = {'accountTransactionId': 'T8', 'amount': 5.0,
               'valueDate': '2026-03-01T00:00:00'}
        m = self.account._viva_map_transaction(raw)
        self.assertEqual(m['payment_ref'], 'Viva transaction')

    def test_filter_new_drops_existing(self):
        self.env['account.bank.statement.line'].create({
            'journal_id': self.journal.id, 'amount': 1.0,
            'payment_ref': 'x', 'viva_transaction_id': 'EXIST'})
        mapped = [{'viva_transaction_id': 'EXIST'}, {'viva_transaction_id': 'NEW'}]
        out = self.account._viva_filter_new(mapped)
        self.assertEqual([m['viva_transaction_id'] for m in out], ['NEW'])


class TestVivaSync(VivaCommon):
    def setUp(self):
        super().setUp()
        self.company.viva_client_id = 'cid'
        self.company.sudo().viva_client_secret = 'sec'
        self.account.sync_start_date = date(2026, 1, 1)

    def _patch_client(self, txns):
        client = MagicMock()
        client.search_transactions.return_value = txns
        return patch.object(type(self.account), '_viva_get_client', return_value=client)

    def test_sync_creates_lines_and_sets_source(self):
        txns = [{'accountTransactionId': 'A1', 'amount': -10.0,
                 'valueDate': '2026-03-01', 'counterPart': 'X', 'currencyCode': 978}]
        with self._patch_client(txns):
            lines = self.account._viva_sync_one(
                date_from=date(2026, 1, 1), date_to=date(2026, 3, 31))
        self.assertEqual(len(lines), 1)
        self.assertEqual(self.journal.bank_statements_source, 'viva')
        self.assertTrue(self.account.last_successful_to)

    def test_sync_idempotent(self):
        txns = [{'accountTransactionId': 'A1', 'amount': -10.0,
                 'valueDate': '2026-03-01', 'counterPart': 'X', 'currencyCode': 978}]
        with self._patch_client(txns):
            self.account._viva_sync_one(date_from=date(2026, 1, 1), date_to=date(2026, 3, 31))
            self.account._viva_sync_one(date_from=date(2026, 1, 1), date_to=date(2026, 3, 31))
        count = self.env['account.bank.statement.line'].search_count([
            ('journal_id', '=', self.journal.id), ('viva_transaction_id', '=', 'A1')])
        self.assertEqual(count, 1)

    def test_currency_mismatch_skipped(self):
        txns = [{'accountTransactionId': 'A2', 'amount': -10.0,
                 'valueDate': '2026-03-01', 'counterPart': 'X', 'currencyCode': 840}]
        self.journal.currency_id = self.env.ref('base.EUR')
        with self._patch_client(txns):
            lines = self.account._viva_sync_one(
                date_from=date(2026, 1, 1), date_to=date(2026, 3, 31))
        self.assertEqual(len(lines), 0)

    def _note_count(self):
        return self.env['mail.message'].search_count([
            ('model', '=', 'viva.account'), ('res_id', '=', self.account.id)])

    def test_no_chatter_note_when_nothing_imported(self):
        before = self._note_count()
        with self._patch_client([]):
            self.account._viva_sync_one(
                date_from=date(2026, 1, 1), date_to=date(2026, 3, 31))
        self.assertEqual(self._note_count(), before)

    def test_chatter_note_reports_skipped_transactions(self):
        txns = [{'accountTransactionId': 'A3', 'amount': -10.0,
                 'valueDate': '2026-03-01', 'counterPart': 'X', 'currencyCode': 840}]
        self.journal.currency_id = self.env.ref('base.EUR')
        before = self._note_count()
        with self._patch_client(txns):
            self.account._viva_sync_one(
                date_from=date(2026, 1, 1), date_to=date(2026, 3, 31))
        self.assertEqual(self._note_count(), before + 1)

    @mute_logger('odoo.addons.account_online_viva.models.viva_account')
    def test_non_duplicate_db_error_propagates(self):
        from psycopg2 import errors as pg_errors
        txns = [{'accountTransactionId': 'B1', 'amount': -1.0,
                 'valueDate': '2026-03-01', 'counterPart': 'X', 'currencyCode': 978}]
        BSL = self.env.registry['account.bank.statement.line']
        with self._patch_client(txns), \
                patch.object(BSL, 'create',
                             side_effect=pg_errors.NotNullViolation('boom')), \
                self.assertRaises(pg_errors.NotNullViolation):
            self.account._viva_sync_one(
                date_from=date(2026, 1, 1), date_to=date(2026, 3, 31))


class TestVivaWindow(VivaCommon):
    """Direct tests of _viva_window incremental path."""

    def setUp(self):
        super().setUp()
        self.company.viva_client_id = 'cid'
        self.company.sudo().viva_client_secret = 'sec'
        self.account.sync_start_date = date(2026, 1, 1)

    def _make_client(self):
        c = MagicMock()
        c.search_transactions.return_value = []
        return c

    def test_incremental_uses_last_successful_to_minus_overlap(self):
        from datetime import timedelta
        # Set last_successful_to to a known point; sync_start_date is much earlier
        known_dt = date(2026, 4, 10)
        self.account.last_successful_to = known_dt

        client = self._make_client()
        with patch.object(type(self.account), '_viva_get_client', return_value=client):
            self.account._viva_sync_one()

        call_kwargs = client.search_transactions.call_args
        date_from_used = call_kwargs[0][1] if call_kwargs[0] else call_kwargs[1]['date_from']
        expected = known_dt - timedelta(days=7)
        self.assertEqual(date_from_used, expected)

    def test_incremental_clamped_to_sync_start_date(self):
        from datetime import timedelta
        # last_successful_to - 7d would be before sync_start_date; must clamp.
        # Set last_successful_to such that last_successful_to.date() - 7d < sync_start_date
        self.account.sync_start_date = date(2026, 3, 1)
        # last_successful_to = 2026-03-05, so overlap window is before sync_start_date.
        self.account.last_successful_to = date(2026, 3, 5)

        client = self._make_client()
        with patch.object(type(self.account), '_viva_get_client', return_value=client):
            self.account._viva_sync_one()

        call_kwargs = client.search_transactions.call_args
        date_from_used = call_kwargs[0][1] if call_kwargs[0] else call_kwargs[1]['date_from']
        self.assertEqual(date_from_used, date(2026, 3, 1))

    def test_explicit_range_before_sync_start_is_honored(self):
        # The date-range wizard exists to backfill history: explicit dates
        # must not be clamped to sync_start_date (which would invert the
        # window and silently fetch nothing).
        self.account.sync_start_date = date(2026, 3, 1)
        client = self._make_client()
        with patch.object(type(self.account), '_viva_get_client', return_value=client):
            self.account._viva_sync_one(
                date_from=date(2026, 1, 1), date_to=date(2026, 1, 31),
                update_watermark=False)
        args = client.search_transactions.call_args[0]
        self.assertEqual(args[1], date(2026, 1, 1))
        self.assertEqual(args[2], date(2026, 1, 31))

    def test_inverted_window_raises(self):
        client = self._make_client()
        with patch.object(type(self.account), '_viva_get_client', return_value=client):
            with self.assertRaises(OdooUserError):
                self.account._viva_sync_one(
                    date_from=date(2026, 5, 1), date_to=date(2026, 4, 1))
        client.search_transactions.assert_not_called()


class TestVivaCron(VivaCommon):
    def setUp(self):
        super().setUp()
        self.company.viva_client_id = 'cid'
        self.company.sudo().viva_client_secret = 'sec'
        self.journal2 = self.env['account.journal'].create({
            'name': 'Viva Bank 2', 'type': 'bank', 'code': 'VIVA2',
            'currency_id': self.journal.currency_id.id})
        self.account2 = self.env['viva.account'].create({
            'name': 'wallet 2', 'journal_id': self.journal2.id, 'wallet_id': 'W2',
            'sync_start_date': date(2026, 1, 1)})
        self.account.sync_start_date = date(2026, 1, 1)

    def test_scheduled_action_imports_and_replays_without_duplicates(self):
        self.journal2.bank_statements_source = 'undefined'
        cron = self.env.ref('account_online_viva.ir_cron_viva_fetch')
        txn = {'accountTransactionId': 'CRON1', 'amount': 7.5,
               'valueDate': '2026-03-01', 'currencyCode': 978}
        with self.registry_test_mode(), patch(VIVA_PATH) as req:
            req.get.return_value = _resp(None, status=204)
            req.post.side_effect = [
                _resp({'access_token': 'test-token', 'expires_in': 3600}), _resp([txn]),
                _resp({'access_token': 'test-token', 'expires_in': 3600}), _resp([txn]),
            ]
            for _run in range(2):
                self.assertIs(cron.method_direct_trigger(), True)
        self.env.invalidate_all()
        lines = self.env['account.bank.statement.line'].search([
            ('journal_id', '=', self.journal.id), ('viva_transaction_id', '=', 'CRON1')])
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines.amount, 7.5)
        self.assertTrue(self.account.last_successful_to)
        self.assertFalse(self.account.last_error)
        self.assertFalse(self.account2.last_successful_to)

    @mute_logger('odoo.addons.account_online_viva.models.viva_account')
    def test_one_account_failure_isolated(self):
        ok_txn = [{'accountTransactionId': 'OK1', 'amount': -1.0,
                   'valueDate': '2026-03-01', 'counterPart': 'X', 'currencyCode': 978}]

        # The cron shares one client per company: fail per wallet instead.
        client = MagicMock()

        def search(wallet_id, date_from, date_to, **kwargs):
            if wallet_id == 'W2':
                raise ValueError('boom')
            return ok_txn

        client.search_transactions.side_effect = search
        with patch.object(type(self.company), '_viva_get_client',
                          return_value=client), \
                patch.object(self.env.cr, 'commit', lambda: None):
            self.env['viva.account']._cron_viva_fetch()

        self.assertTrue(self.env['account.bank.statement.line'].search_count([
            ('journal_id', '=', self.journal.id), ('viva_transaction_id', '=', 'OK1')]))
        self.assertTrue(self.account2.last_error)
        self.account.invalidate_recordset()
        self.assertFalse(self.account.last_error)
        self.assertTrue(self.account.last_successful_to)

    def test_cron_lock_contention_skips_without_error(self):
        # A concurrently-locked account is skipped quietly: writing last_error
        # would both block on the very row lock and overwrite the winning
        # sync's status with a stale 'already running' message.
        from odoo.addons.account_online_viva.models import viva_account as va_module
        locked_exc = getattr(va_module, 'VivaLockedError', None)
        self.assertIsNotNone(
            locked_exc, 'VivaLockedError must exist for lock-contention handling')
        with patch.object(type(self.account), '_viva_lock',
                          side_effect=locked_exc('busy')), \
                patch.object(self.env.cr, 'commit', lambda: None):
            self.env['viva.account']._cron_viva_fetch()
        self.account.invalidate_recordset()
        self.account2.invalidate_recordset()
        self.assertFalse(self.account.last_error)
        self.assertFalse(self.account2.last_error)

    def test_cron_skips_journal_not_fed_by_viva(self):
        self.journal2.bank_statements_source = 'undefined'
        client = MagicMock()
        client.search_transactions.return_value = []
        with patch.object(type(self.company), '_viva_get_client', return_value=client), \
                patch.object(self.env.cr, 'commit', lambda: None):
            self.env['viva.account']._cron_viva_fetch()
        wallets = [c.args[0] for c in client.search_transactions.call_args_list]
        self.assertNotIn('W2', wallets)
        self.assertIn('W1', wallets)
        self.assertFalse(self.account2.last_error)

    def test_cron_resumes_after_source_switched_back(self):
        self.account2.last_successful_to = date(2026, 3, 10)
        self.journal2.bank_statements_source = 'undefined'
        client = MagicMock()
        client.search_transactions.return_value = []
        with patch.object(type(self.company), '_viva_get_client', return_value=client), \
                patch.object(self.env.cr, 'commit', lambda: None):
            self.env['viva.account']._cron_viva_fetch()
            self.journal2.bank_statements_source = 'viva'
            self.env['viva.account']._cron_viva_fetch()
        w2 = [c.args for c in client.search_transactions.call_args_list if c.args[0] == 'W2']
        self.assertEqual(len(w2), 1)
        self.assertEqual(w2[0][1], date(2026, 3, 3))  # watermark - OVERLAP_DAYS

    def test_manual_fetch_on_non_viva_journal_raises_without_recording(self):
        # A setup mistake, not a failed fetch: recording it would leave a
        # stale error on the card after Bank Feeds is switched back.
        self.journal.bank_statements_source = 'undefined'
        with self.assertRaisesRegex(OdooUserError, 'Bank Feeds'):
            self.account.action_viva_fetch_now()
        self.assertFalse(self.account.last_error)


class TestVivaManualFetch(VivaCommon):
    def setUp(self):
        super().setUp()
        self.company.viva_client_id = 'cid'
        self.company.sudo().viva_client_secret = 'sec'
        self.account.sync_start_date = date(2026, 1, 1)

    def test_fetch_now_runs_sync(self):
        txns = [{'accountTransactionId': 'M1', 'amount': -3.0,
                 'valueDate': '2026-03-01', 'counterPart': 'X', 'currencyCode': 978}]
        client = MagicMock()
        client.search_transactions.return_value = txns
        with patch.object(type(self.account), '_viva_get_client', return_value=client):
            action = self.account.action_viva_fetch_now()
        self.assertEqual(action['res_model'], 'account.bank.statement.line')
        self.assertTrue(self.env['account.bank.statement.line'].search_count([
            ('viva_transaction_id', '=', 'M1')]))

    def test_fetch_now_blocked_for_non_accounting_user(self):
        user = self.env['res.users'].create({
            'name': 'Plain', 'login': 'plain_viva',
            'group_ids': [(6, 0, [self.env.ref('base.group_user').id])]})
        with self.assertRaises(AccessError):
            self.account.with_user(user).action_viva_fetch_now()

    def test_fetch_now_allowed_for_accounting_user(self):
        user = self.env['res.users'].create({
            'name': 'Accountant', 'login': 'accountant_viva',
            'group_ids': [(6, 0, [self.env.ref('account.group_account_user').id])]})
        txns = [{'accountTransactionId': 'M2', 'amount': -5.0,
                 'valueDate': '2026-03-01', 'counterPart': 'Y', 'currencyCode': 978}]
        client = MagicMock()
        client.search_transactions.return_value = txns
        with patch.object(type(self.account), '_viva_get_client', return_value=client):
            action = self.account.with_user(user).action_viva_fetch_now()
        self.assertEqual(action['res_model'], 'account.bank.statement.line')

    def test_fetch_wizard_requires_accounting_group(self):
        user = self.env['res.users'].create({
            'name': 'PlainW', 'login': 'plainw_viva',
            'group_ids': [(6, 0, [self.env.ref('base.group_user').id])]})
        # Grant the plain user wizard ACL so the in-method group check (not
        # the ACL) is what this test exercises.
        self.env['ir.access'].create({
            'name': 'viva.fetch.wizard test full access',
            'model_id': self.env['ir.model']._get('viva.fetch.wizard').id,
            'group_id': self.env.ref('base.group_user').id,
            'operation': 'crud',
        })
        wizard = self.env['viva.fetch.wizard'].with_user(user).create({
            'viva_account_id': self.account.id,
            'date_from': date(2026, 2, 1), 'date_to': date(2026, 2, 28)})
        with patch.object(type(self.account), '_viva_sync_one') as sync, \
                patch.object(type(self.account), '_viva_reconcile_action',
                             return_value={'type': 'ir.actions.act_window'}):
            with self.assertRaises(AccessError):
                wizard.action_fetch()
        sync.assert_not_called()

    def test_date_range_wizard_does_not_advance_incremental_watermark(self):

        old_watermark = date(2026, 6, 1)
        self.account.last_successful_to = old_watermark
        txns = [{'accountTransactionId': 'HIST1', 'amount': -5.0,
                 'valueDate': '2026-02-01', 'counterPart': 'Y', 'currencyCode': 978}]
        client = MagicMock()
        client.search_transactions.return_value = txns
        wizard = self.env['viva.fetch.wizard'].create({
            'viva_account_id': self.account.id,
            'date_from': date(2026, 2, 1),
            'date_to': date(2026, 2, 28),
        })
        with patch.object(type(self.account), '_viva_get_client', return_value=client):
            wizard.action_fetch()
        self.account.invalidate_recordset(['last_successful_to'])
        self.assertEqual(self.account.last_successful_to, old_watermark)


class TestVivaSetupWizard(VivaCommon):
    def setUp(self):
        super().setUp()
        self.company.viva_client_id = 'cid'
        self.company.sudo().viva_client_secret = 'sec'

    def _discover(self, wallets):
        client = MagicMock()
        client.list_wallets.return_value = wallets
        wiz = self.env['viva.setup.wizard'].create({})
        with patch.object(type(self.company), '_viva_get_client',
                          return_value=client):
            wiz.action_discover()

    def test_discover_creates_account_and_journal(self):
        self._discover([{'wallet_id': 'NEW1', 'iban': 'GR1601...', 'currency_code': 978,
                         'balance': 0.0, 'name': 'New Wallet'}])
        acc = self.env['viva.account'].search([('wallet_id', '=', 'NEW1')])
        self.assertEqual(len(acc), 1)
        self.assertEqual(acc.journal_id.type, 'bank')
        self.assertEqual(acc.iban, 'GR1601...')

    def test_discover_skips_archived_wallet_accounts(self):
        self.account.active = False
        self._discover([{'wallet_id': 'W1', 'iban': False, 'currency_code': 978,
                         'balance': 0.0, 'name': 'Main'}])
        accounts = self.env['viva.account'].with_context(active_test=False).search(
            [('wallet_id', '=', 'W1')])
        self.assertEqual(len(accounts), 1, 'archived account must not be re-created')

    def test_discover_reuses_existing_partner_bank(self):
        bank = self.env['res.partner.bank'].create({
            'account_number': 'GR9901', 'partner_id': self.company.partner_id.id,
            'company_id': self.company.id})
        self._discover([{'wallet_id': 'NEWB', 'iban': 'GR9901', 'currency_code': 978,
                         'balance': 0.0, 'name': 'B'}])
        acc = self.env['viva.account'].search([('wallet_id', '=', 'NEWB')])
        self.assertEqual(len(acc), 1)
        self.assertEqual(acc.journal_id.bank_account_id, bank)
        self.assertEqual(acc.iban, bank.account_number)

    def test_journal_code_avoids_archived_journal_code(self):
        archived = self.env['account.journal'].create({
            'name': 'Old Viva', 'type': 'bank', 'code': 'VABCD'})
        archived.active = False
        wiz = self.env['viva.setup.wizard'].create({})
        journal = wiz._create_bank_journal(
            {'wallet_id': 'XABCD', 'name': 'A'}, self.env['res.currency'])
        self.assertNotEqual(journal.code, 'VABCD')

    def test_discover_requires_credentials(self):
        self.company.viva_client_id = False
        wiz = self.env['viva.setup.wizard'].create({})
        with self.assertRaises(OdooUserError):
            wiz.action_discover()

    def test_setup_wizard_uses_company_client_helper(self):
        # Wallet discovery must build the client through the shared company
        # helper (which applies the configured timeout), not construct
        # VivaClient inline.
        self.env['ir.config_parameter'].sudo().set_int(
            'account_online_viva.timeout', 123)
        captured = []

        def fake_client(company):
            captured.append(company)
            client = MagicMock()
            client.list_wallets.return_value = []
            return client

        wiz = self.env['viva.setup.wizard'].create({})
        with patch.object(type(self.company), '_viva_get_client', fake_client):
            wiz.action_discover()
        self.assertEqual(len(captured), 1)

    def test_unique_journal_code_no_collision_for_shared_last4(self):
        """Two wallet ids sharing last 4 chars must produce distinct journal codes."""
        # wallet ids that produce the same base_code 'VABCD' via [-4:] slicing
        wallet_a = {'wallet_id': 'XABCD', 'name': 'Wallet A'}
        wallet_b = {'wallet_id': 'YABCD', 'name': 'Wallet B'}
        wiz = self.env['viva.setup.wizard'].create({})
        no_currency = self.env['account.journal'].browse()
        journal_a = wiz._create_bank_journal(wallet_a, no_currency)
        journal_b = wiz._create_bank_journal(wallet_b, no_currency)
        self.assertNotEqual(
            journal_a.code, journal_b.code,
            'Journals created from wallets sharing last 4 chars must have distinct codes'
        )


class TestCompanyClient(VivaTransactionCase):
    def setUp(self):
        super().setUp()
        self.env.company.viva_client_id = 'cid'
        self.env.company.sudo().viva_client_secret = 'sec'

    def test_client_uses_configured_timeout(self):
        self.env['ir.config_parameter'].sudo().set_int(
            'account_online_viva.timeout', 123)
        client = self.env.company._viva_get_client()
        self.assertEqual(client.timeout, 123)

    @mute_logger('odoo.addons.base.models.ir_config_parameter')
    def test_client_invalid_timeout_falls_back_to_default(self):
        self.env['ir.config_parameter'].sudo().set_str(
            'account_online_viva.timeout', '60s')
        client = self.env.company._viva_get_client()
        self.assertEqual(client.timeout, 60)

    def test_client_nonpositive_timeout_falls_back_to_default(self):
        for value in (0, -1):
            with self.subTest(value=value):
                self.env['ir.config_parameter'].sudo().set_int('account_online_viva.timeout', value)
                self.assertEqual(self.env.company._viva_get_client().timeout, 60)


class TestVivaJournalIntegration(VivaCommon):
    """Native-look redesign (1.1.0): journal-level fields and actions."""

    def test_last_successful_to_is_a_date(self):
        field = self.env['viva.account']._fields['last_successful_to']
        self.assertEqual(field.type, 'date')

    def test_journal_related_fields_reflect_account(self):
        self.account.write({'last_successful_to': date(2026, 4, 1),
                            'last_error': 'boom'})
        self.assertEqual(self.journal.viva_wallet_id, 'W1')
        self.assertEqual(self.journal.viva_last_successful_to, date(2026, 4, 1))
        self.assertEqual(self.journal.viva_last_error, 'boom')

    def test_journal_search_matches_visible_active_wallet(self):
        other = self.env['account.journal'].create({
            'name': 'No Wallet', 'type': 'bank', 'code': 'PLAIN'})
        journals = self.journal | other
        for operator, value, expected in (
            ('!=', False, self.journal),
            ('=', False, other),
            ('in', self.account.ids, self.journal),
            ('not in', self.account.ids, other),
            ('in', [False, self.account.id], journals),
            ('ilike', 'Main wallet', self.journal),
            ('not ilike', 'Main wallet', other),
            ('any', [('wallet_id', '=', 'W1')], self.journal),
        ):
            with self.subTest(operator=operator, value=value):
                result = journals.search([('id', 'in', journals.ids), ('viva_account_id', operator, value)])
                self.assertEqual(result, expected)

        self.assertEqual(self.journal.viva_account_id, self.account)
        self.account.active = False
        self.assertFalse(self.journal.viva_account_id)
        self.assertFalse(journals.with_context(active_test=False).search([
            ('id', 'in', journals.ids), ('viva_account_id', '!=', False)]))

    def test_journal_wallet_write_updates_existing_account(self):
        self.journal.viva_wallet_id = 'W1-new'
        self.assertEqual(self.account.wallet_id, 'W1-new')

    def test_journal_wallet_write_creates_account_when_missing(self):
        journal = self.env['account.journal'].create({
            'name': 'Viva Bank 3', 'type': 'bank', 'code': 'VIVA3',
            'bank_statements_source': 'viva'})
        self.assertFalse(journal.viva_account_id)
        journal.viva_wallet_id = 'W3'
        self.assertTrue(journal.viva_account_id)
        self.assertEqual(journal.viva_account_id.wallet_id, 'W3')
        self.assertEqual(journal.viva_account_id.name, 'Viva Bank 3')
        self.assertEqual(journal.bank_statements_source, 'viva')

    def test_journal_wallet_write_empty_without_account_is_noop(self):
        journal = self.env['account.journal'].create({
            'name': 'Viva Bank 4', 'type': 'bank', 'code': 'VIVA4'})
        journal.viva_wallet_id = False
        self.assertFalse(journal.viva_account_id)

    def test_reset_sync_clears_watermark_and_error(self):
        self.account.write({'last_successful_to': date(2026, 4, 1),
                            'last_error': 'boom'})
        self.account.action_viva_reset_sync()
        self.assertFalse(self.account.last_successful_to)
        self.assertFalse(self.account.last_error)

    def test_journal_fetch_range_action_targets_wizard(self):
        action = self.journal.action_viva_fetch_range()
        self.assertEqual(action['res_model'], 'viva.fetch.wizard')
        self.assertEqual(action['target'], 'new')
        self.assertEqual(action['context']['default_viva_account_id'], self.account.id)

    def test_fetch_result_routes_to_native_journal_action(self):
        action = self.account._viva_reconcile_action()
        journal = self.journal
        if hasattr(journal, 'action_open_reconcile'):
            self.assertEqual(action, journal.action_open_reconcile())
        else:
            self.assertEqual(action['res_model'], 'account.bank.statement.line')
            self.assertIn(('journal_id', '=', journal.id), action['domain'])
            views = self.env[action['res_model']].get_views(action['views'])['views']
            for mode in ('list', 'form'):
                with self.subTest(mode=mode):
                    arch = etree.fromstring(views[mode]['arch'])
                    fields = set(arch.xpath('//field/@name'))
                    self.assertLessEqual({'date', 'amount', 'payment_ref', 'viva_transaction_id'}, fields)
                    for operation in ('create', 'edit', 'delete'):
                        self.assertEqual(arch.get(operation), '0')

    def test_setup_wizard_group_check_is_access_error(self):
        user = self.env['res.users'].create({
            'name': 'Plain', 'login': 'viva_plain_setup',
            'group_ids': [(6, 0, [self.env.ref('base.group_user').id])]})
        wizard = self.env['viva.setup.wizard'].sudo().create({
            'company_id': self.company.id})
        with self.assertRaises(AccessError):
            wizard.with_user(user).action_discover()

    def test_wallet_on_journal_reactivates_archived_account(self):
        self.account.write({'last_successful_to': date(2026, 4, 1)})
        self.account.active = False
        self.assertFalse(self.journal.viva_account_id)
        self.journal.viva_wallet_id = 'W1'
        self.assertTrue(self.account.active)
        self.assertEqual(self.account.wallet_id, 'W1')
        self.assertEqual(self.account.last_successful_to, date(2026, 4, 1))
        self.assertEqual(self.journal.viva_account_id, self.account)
        self.assertEqual(self.env['viva.account'].with_context(active_test=False).search_count(
            [('journal_id', '=', self.journal.id)]), 1)
        self.assertIn('re-activated', self.account.message_ids[0].body)

    def test_different_wallet_on_archived_account_restarts_sync(self):
        # The old wallet's watermark would skip the new wallet's history.
        self.account.write({'last_successful_to': date(2026, 4, 1)})
        self.account.active = False
        self.journal.viva_wallet_id = 'W1-renewed'
        self.assertTrue(self.account.active)
        self.assertEqual(self.account.wallet_id, 'W1-renewed')
        self.assertFalse(self.account.last_successful_to)

    def test_different_wallet_on_active_account_restarts_sync(self):
        self.account.write({'last_successful_to': date(2026, 4, 1)})
        self.journal.viva_wallet_id = 'W1-other'
        self.assertEqual(self.account.wallet_id, 'W1-other')
        self.assertFalse(self.account.last_successful_to)

    def test_test_connection_button_skips_save_dialog(self):
        # A dirty settings form otherwise asks Save/Discard and never runs the
        # button with the edited credentials.
        arch = self.env['res.config.settings'].get_views([(False, 'form')])['views']['form']['arch']
        button = etree.fromstring(arch).xpath("//button[@name='action_viva_test_connection']")
        self.assertTrue(button)
        self.assertEqual(button[0].get('noSaveDialog'), 'true')

    def test_journal_change_blocked_after_sync(self):
        other = self.env['account.journal'].create(
            {'name': 'Other', 'type': 'bank', 'code': 'VIVO'})
        self.account.last_successful_to = date(2026, 4, 1)
        with self.assertRaises(OdooUserError):
            self.account.journal_id = other

    def test_journal_change_blocked_after_reset_with_imported_lines(self):
        # Reset Sync clears the watermark, but the imported lines still
        # belong to the current journal.
        self.env['account.bank.statement.line'].create({
            'journal_id': self.journal.id, 'date': date(2026, 4, 1), 'amount': 5,
            'payment_ref': 'x', 'viva_transaction_id': 'T-LOCK'})
        self.account.last_successful_to = date(2026, 4, 1)
        self.account.action_viva_reset_sync()
        self.assertTrue(self.account.journal_locked)
        other = self.env['account.journal'].create(
            {'name': 'Other3', 'type': 'bank', 'code': 'VIVR'})
        with self.assertRaises(OdooUserError):
            self.account.journal_id = other

    def test_journal_unlocked_without_sync_or_lines(self):
        self.assertFalse(self.account.journal_locked)

    def test_journal_change_allowed_before_sync(self):
        other = self.env['account.journal'].create(
            {'name': 'Other2', 'type': 'bank', 'code': 'VIVQ'})
        self.account.journal_id = other
        self.assertEqual(self.account.journal_id, other)

    def test_journal_reset_sync_delegates(self):
        self.account.write({'last_successful_to': date(2026, 4, 1), 'last_error': 'boom'})
        self.journal.action_viva_reset_sync()
        self.assertFalse(self.account.last_successful_to)

    def test_journal_open_settings_targets_journal_form(self):
        action = self.journal.action_viva_open_journal_settings()
        self.assertEqual((action['res_model'], action['res_id']),
                         ('account.journal', self.journal.id))

    def test_viva_accounts_menu_is_debug_only(self):
        # Upgraded databases too: <menuitem groups> only links groups, so
        # the pre-1.4.0 manager group must be unlinked explicitly.
        menu = self.env.ref('account_online_viva.viva_account_menu')
        self.assertEqual(menu.group_ids, self.env.ref('base.group_no_one'))

    def test_empty_journal_helper_only_hidden_while_fed_by_viva(self):
        # A paused journal (Bank Feeds switched away) is a normal empty
        # journal again and gets Odoo's "connect your bank" helper back.
        view = self.env.ref('account.account_journal_dashboard_kanban_view')
        arch = self.env['account.journal'].get_views(
            [(view.id, 'kanban')])['views']['kanban']['arch']
        helper = etree.fromstring(arch).xpath("//t[@name='empty_journal_helper']")
        self.assertIn("dashboard.bank_statements_source == 'viva'", helper[0].get('t-if'))

    def test_views_render_for_viva_journal(self):
        self.env['account.journal'].get_views([(False, 'form'), (False, 'kanban')])
        self.env['viva.account'].get_views([(False, 'form'), (False, 'list')])
        self.env['viva.fetch.wizard'].get_views([(False, 'form')])


class TestVivaCronCredentials(VivaCommon):
    @mute_logger('odoo.addons.account_online_viva.models.viva_account')
    def test_cron_skips_company_without_credentials(self):
        self.company.viva_client_id = False
        self.company.sudo().viva_client_secret = False
        with patch.object(VivaClient, 'search_transactions') as search, \
                patch.object(self.env.cr, 'commit', lambda: None):
            self.env['viva.account']._cron_viva_fetch()
        search.assert_not_called()
        self.account.invalidate_recordset()
        self.assertTrue(self.account.last_error)
        self.assertIn('credentials', self.account.last_error.lower())


class TestVivaTransactionSemantics(VivaCommon):
    """Live-data findings (2026-09-04): balance holds and readable labels."""

    def setUp(self):
        super().setUp()
        self.company.viva_client_id = 'cid'
        self.company.sudo().viva_client_secret = 'sec'
        self.journal.currency_id = self.env.ref('base.EUR')
        self.account.sync_start_date = date(2026, 1, 1)

    def _patch_client(self, txns):
        client = MagicMock()
        client.search_transactions.return_value = txns
        return patch.object(type(self.account), '_viva_get_client', return_value=client)

    def test_available_balance_holds_are_not_imported(self):
        txns = [
            {'accountTransactionId': 'P1', 'typeId': 20, 'subTypeId': 100,
             'amount': -90.0, 'created': '2026-03-01T10:00:00+03:00',
             'counterPart': 'ANTHROPIC* CLAUDE SUB', 'currencyCode': 978},
            {'accountTransactionId': 'R1', 'typeId': 32, 'subTypeId': 101,
             'amount': -90.0, 'created': '2026-03-01T10:00:00+03:00',
             'counterPart': 'ANTHROPIC* CLAUDE SUB', 'currencyCode': 978},
            {'accountTransactionId': 'U1', 'typeId': 32, 'subTypeId': 103,
             'amount': 90.0, 'created': '2026-03-01T10:00:00+03:00',
             'counterPart': 'ANTHROPIC* CLAUDE SUB', 'currencyCode': 978},
        ]
        with self._patch_client(txns):
            lines = self.account._viva_sync_one(
                date_from=date(2026, 1, 1), date_to=date(2026, 3, 31))
        self.assertEqual(lines.mapped('viva_transaction_id'), ['P1'])
        note = self.env['mail.message'].search([
            ('model', '=', 'viva.account'), ('res_id', '=', self.account.id)],
            order='id desc', limit=1)
        self.assertIn('2 balance holds ignored', note.body)

    def test_missing_type_id_is_imported(self):
        txns = [{'accountTransactionId': 'N1', 'amount': 1.0,
                 'valueDate': '2026-03-01', 'currencyCode': 978}]
        with self._patch_client(txns):
            lines = self.account._viva_sync_one(
                date_from=date(2026, 1, 1), date_to=date(2026, 3, 31))
        self.assertEqual(len(lines), 1)

    def test_subtype_label_is_plain_str(self):
        label = self.env['viva.account']._viva_subtype_label(83)
        self.assertIs(type(label), str)
        self.assertEqual(label, 'Card payments clearance')

    def test_sale_reference_translates_with_env_language(self):
        with self.assertNoLogs('odoo.tools.translate', level='WARNING'):
            ref = self.env['viva.account']._viva_sale_reference({'orderCode': 42})
        self.assertEqual(ref, 'order 42')

    def test_subtype_label_translates_with_env_language(self):
        # The lazy label must find the env's language, not log
        # "no translation language detected".
        with self.assertNoLogs('odoo.tools.translate', level='WARNING'):
            self.env['viva.account']._viva_subtype_label(83)

    def test_labels_use_subtype_names(self):
        fee = self.account._viva_map_transaction(
            {'accountTransactionId': 'F', 'typeId': 20, 'subTypeId': 13,
             'amount': -2.5, 'created': '2026-03-01T10:00:00+03:00'})
        self.assertEqual(fee['payment_ref'], 'Card commission')
        clearance = self.account._viva_map_transaction(
            {'accountTransactionId': 'C', 'typeId': 20, 'subTypeId': 83,
             'amount': 100.0, 'created': '2026-03-01T10:00:00+03:00'})
        self.assertEqual(clearance['payment_ref'], 'Card payments clearance')
        purchase = self.account._viva_map_transaction(
            {'accountTransactionId': 'P', 'typeId': 20, 'subTypeId': 100,
             'amount': -90.0, 'created': '2026-03-01T10:00:00+03:00',
             'counterPart': 'ANTHROPIC* CLAUDE SUB'})
        self.assertEqual(purchase['payment_ref'], 'ANTHROPIC* CLAUDE SUB (Card purchase)')
        self.assertEqual(purchase['partner_name'], 'ANTHROPIC* CLAUDE SUB')
        unknown = self.account._viva_map_transaction(
            {'accountTransactionId': 'X', 'typeId': 20, 'subTypeId': 999,
             'amount': 1.0, 'created': '2026-03-01T10:00:00+03:00'})
        self.assertEqual(unknown['payment_ref'], 'Viva 20/999')

    def test_all_skipped_for_currency_holds_watermark_and_flags_error(self):
        self.journal.currency_id = self.env.ref('base.USD')
        txns = [{'accountTransactionId': 'E%s' % i, 'typeId': 20, 'subTypeId': 83,
                 'amount': 10.0, 'valueDate': '2026-03-01', 'currencyCode': 978}
                for i in range(3)]
        with self._patch_client(txns):
            lines = self.account._viva_sync_one(
                date_from=date(2026, 1, 1), date_to=date(2026, 3, 31))
        self.assertFalse(lines)
        self.assertFalse(self.account.last_successful_to)
        self.assertIn('3 transaction(s) skipped', self.account.last_error)
        self.assertIn('EUR', self.account.last_error)
        self.assertIn('USD', self.account.last_error)

    def test_partial_currency_skip_still_advances_watermark(self):
        txns = [
            {'accountTransactionId': 'OK', 'typeId': 20, 'subTypeId': 83,
             'amount': 10.0, 'valueDate': '2026-03-01', 'currencyCode': 978},
            {'accountTransactionId': 'USD', 'typeId': 20, 'subTypeId': 83,
             'amount': 10.0, 'valueDate': '2026-03-01', 'currencyCode': 840},
        ]
        with self._patch_client(txns):
            lines = self.account._viva_sync_one(
                date_from=date(2026, 1, 1), date_to=date(2026, 3, 31))
        self.assertEqual(len(lines), 1)
        self.assertEqual(self.account.last_successful_to, date(2026, 3, 31))
        self.assertFalse(self.account.last_error)


class TestVivaEnrichment(VivaCommon):
    """Sales / card-expenses enrichment and MT940 opening balance (1.3.0)."""

    def setUp(self):
        super().setUp()
        self.company.viva_client_id = 'cid'
        self.company.sudo().viva_client_secret = 'sec'
        self.journal.currency_id = self.env.ref('base.EUR')
        self.account.sync_start_date = date(2026, 8, 1)

    def _client(self, txns, sales=None, expenses=None, mt940=None):
        client = MagicMock()
        client.search_transactions.return_value = txns
        client.search_sales.return_value = sales or []
        client.merchant_expenses.return_value = expenses or []
        client.mt940.side_effect = mt940 or (lambda day: None)
        return client

    def _sync(self, client, **kw):
        with patch.object(type(self.account), '_viva_get_client', return_value=client):
            return self.account._viva_sync_one(
                date_from=date(2026, 8, 1), date_to=date(2026, 9, 4), **kw)

    def test_clearance_and_commission_labelled_with_sale(self):
        txns = [
            {'accountTransactionId': 'CL1', 'typeId': 20, 'subTypeId': 83, 'amount': 100.0,
             'created': '2026-09-03T18:00:00+03:00', 'currencyCode': 978},
            {'accountTransactionId': 'FE1', 'typeId': 20, 'subTypeId': 13, 'amount': -2.5,
             'created': '2026-09-03T18:00:00+03:00', 'currencyCode': 978},
            {'accountTransactionId': 'RF1', 'typeId': 20, 'subTypeId': 83, 'amount': -40.0,
             'created': '2026-08-31T10:00:00+03:00', 'currencyCode': 978},
        ]
        sales = [
            {'transactionId': 'S1', 'orderCode': 111, 'merchantTrns': 'Shop order 1042',
             'fullName': 'JANE CUSTOMER', 'email': 'jane@example.com', 'phone': '123',
             'amount': 100.0, 'totalCommission': 2.5, 'statusId': 'F',
             'transactionTypeId': 5, 'insDate': '2026-09-03T19:13:44+03:00'},
            {'transactionId': 'S2', 'orderCode': 222, 'merchantTrns': None, 'parentId': 'S0',
             'fullName': 'JOHN REFUNDED', 'amount': -40.0, 'totalCommission': 0.30,
             'statusId': 'F', 'transactionTypeId': 4, 'insDate': '2026-08-31T09:00:00+03:00'},
            {'transactionId': 'S0', 'orderCode': 220, 'merchantTrns': 'Shop order 1039',
             'fullName': 'JOHN REFUNDED', 'amount': 40.0, 'totalCommission': 1.0,
             'statusId': 'F', 'transactionTypeId': 5, 'insDate': '2026-08-28T09:00:00+03:00'},
        ]
        lines = self._sync(self._client(txns, sales=sales))
        by_id = {l.viva_transaction_id: l for l in lines}
        self.assertEqual(by_id['CL1'].payment_ref,
                         'Card payments clearance: Shop order 1042, JANE CUSTOMER')
        self.assertEqual(by_id['CL1'].partner_name, 'JANE CUSTOMER')
        self.assertEqual(by_id['FE1'].payment_ref,
                         'Card commission: Shop order 1042, JANE CUSTOMER')
        self.assertEqual(by_id['RF1'].payment_ref,
                         'Card refund clearance: Shop order 1039 (refund), JOHN REFUNDED')
        details = by_id['CL1'].transaction_details
        self.assertEqual(details['viva_sale']['merchantTrns'], 'Shop order 1042')
        self.assertNotIn('email', details['viva_sale'])
        self.assertNotIn('phone', details['viva_sale'])

    def test_card_purchase_enriched_from_expenses(self):
        txns = [{'accountTransactionId': 'CP1', 'typeId': 20, 'subTypeId': 100, 'amount': -50.0,
                 'created': '2026-09-02T12:00:00+03:00', 'counterPart': 'ACME SUPPLIES',
                 'currencyCode': 978}]
        expenses = [{'walletTransactionId': 'CP1', 'maskedNumber': '400000XXXXXX1234',
                     'mcc': 5734, 'description': 'ACME SUPPLIES\\1 EXAMPLE ST\\ATHENS\\10000        GRCGRC',
                     'authorizationDate': '2026-09-01T12:09:05+03:00',
                     'clearanceDate': '2026-09-02T16:29:57+00:00', 'cardHolder': ' '}]
        lines = self._sync(self._client(txns, expenses=expenses))
        self.assertEqual(lines.payment_ref,
                         'ACME SUPPLIES, ATHENS GRC (Card purchase ••1234)')
        self.assertEqual(lines.partner_name, 'ACME SUPPLIES')
        self.assertEqual(lines.transaction_details['viva_card']['mcc'], 5734)

    def test_enrichment_failure_does_not_block_sync(self):
        txns = [{'accountTransactionId': 'CL2', 'typeId': 20, 'subTypeId': 83, 'amount': 10.0,
                 'created': '2026-09-03T18:00:00+03:00', 'currencyCode': 978}]
        client = self._client(txns)
        client.search_sales.side_effect = VivaApiError('sales down')
        with mute_logger('odoo.addons.account_online_viva.models.viva_account'):
            lines = self._sync(client)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines.payment_ref, 'Card payments clearance')

    def test_opening_balance_from_mt940_on_first_sync(self):
        txns = [{'accountTransactionId': 'T1', 'typeId': 20, 'subTypeId': 83, 'amount': 10.0,
                 'created': '2026-08-02T10:00:00+03:00', 'currencyCode': 978}]
        statements = {date(2026, 7, 31): ':20:260801\n:60F:C260730EUR300,00\n:62F:C260731EUR1234,56\n-}'}
        client = self._client(txns, mt940=lambda day: statements.get(day))
        lines = self._sync(client)
        opening = self.env['account.bank.statement.line'].search([
            ('journal_id', '=', self.journal.id), ('viva_transaction_id', '=', 'opening-balance')])
        self.assertEqual(len(opening), 1)
        self.assertEqual(opening.amount, 1234.56)
        self.assertEqual(opening.date, date(2026, 7, 31))
        self.assertEqual(opening.payment_ref, 'Opening statement: first synchronization')
        self.assertEqual(len(lines), 1)
        # second run: watermark set, journal has lines -> no second opening line
        self._sync(client)
        self.assertEqual(self.env['account.bank.statement.line'].search_count([
            ('journal_id', '=', self.journal.id), ('viva_transaction_id', '=', 'opening-balance')]), 1)

    def test_opening_balance_booked_even_when_first_window_is_empty(self):
        statements = {date(2026, 7, 31): ':62F:C260731EUR10,00\n-}'}
        client = self._client([], mt940=lambda day: statements.get(day))
        self._sync(client)  # empty window, watermark advances
        self.assertTrue(self.account.last_successful_to)
        client.search_transactions.return_value = [
            {'accountTransactionId': 'T9', 'typeId': 20, 'subTypeId': 83, 'amount': 10.0,
             'created': '2026-08-02T10:00:00+03:00', 'currencyCode': 978}]
        self._sync(client)
        self.assertEqual(self.env['account.bank.statement.line'].search_count([
            ('journal_id', '=', self.journal.id), ('viva_transaction_id', '=', 'opening-balance')]), 1)

    def test_opening_balance_respects_lock_date(self):
        txns = [{'accountTransactionId': 'T8', 'typeId': 20, 'subTypeId': 83, 'amount': 10.0,
                 'created': '2026-08-02T10:00:00+03:00', 'currencyCode': 978}]
        client = self._client(txns, mt940=lambda day: ':62F:C260731EUR10,00\n-}')
        with patch.object(type(self.company), '_get_user_fiscal_lock_date',
                          return_value=date(2026, 7, 31)), \
                mute_logger('odoo.addons.account_online_viva.models.viva_account'):
            lines = self._sync(client)
        self.assertEqual(len(lines), 1)
        self.assertFalse(self.env['account.bank.statement.line'].search([
            ('journal_id', '=', self.journal.id), ('viva_transaction_id', '=', 'opening-balance')]))

    def test_opening_balance_skipped_when_journal_has_lines(self):
        self.env['account.bank.statement.line'].create({
            'journal_id': self.journal.id, 'date': date(2026, 7, 1),
            'amount': 5.0, 'payment_ref': 'manual'})
        txns = [{'accountTransactionId': 'T2', 'typeId': 20, 'subTypeId': 83, 'amount': 10.0,
                 'created': '2026-08-02T10:00:00+03:00', 'currencyCode': 978}]
        client = self._client(txns, mt940=lambda day: ':62F:C260731EUR1,00\n-}')
        self._sync(client)
        client.mt940.assert_not_called()

    def test_opening_balance_debit_and_currency_guard(self):
        txns = [{'accountTransactionId': 'T3', 'typeId': 20, 'subTypeId': 83, 'amount': 10.0,
                 'created': '2026-08-02T10:00:00+03:00', 'currencyCode': 978}]
        client = self._client(txns, mt940=lambda day: ':62F:D260731USD5,00\n-}')
        with mute_logger('odoo.addons.account_online_viva.models.viva_account'):
            self._sync(client)
        self.assertFalse(self.env['account.bank.statement.line'].search([
            ('journal_id', '=', self.journal.id), ('viva_transaction_id', '=', 'opening-balance')]))

    def _openings(self):
        return self.env['account.bank.statement.line'].search_count([
            ('journal_id', '=', self.journal.id),
            ('viva_transaction_id', '=', 'opening-balance')])

    def test_wizard_backfill_books_no_opening_then_automatic_run_does(self):
        statements = {date(2026, 7, 31): ':62F:C260731EUR50,00\n-}'}
        client = self._client(
            [{'accountTransactionId': 'B1', 'typeId': 20, 'subTypeId': 83, 'amount': 10.0,
              'created': '2026-08-05T10:00:00+03:00', 'currencyCode': 978}],
            mt940=lambda day: statements.get(day))
        self._sync(client, update_watermark=False)  # backfill path
        self.assertEqual(self._openings(), 0)
        with patch.object(type(self.account), '_viva_get_client', return_value=client):
            # automatic: the window starts at sync_start_date
            self.account._viva_sync_one(date_to=date(2026, 9, 4))
        opening = self.env['account.bank.statement.line'].search([
            ('journal_id', '=', self.journal.id),
            ('viva_transaction_id', '=', 'opening-balance')])
        self.assertEqual(len(opening), 1)
        self.assertEqual(opening.date, date(2026, 7, 31))  # sync_start_date - 1
        with patch.object(type(self.account), '_viva_get_client', return_value=client):
            self.account._viva_sync_one(date_to=date(2026, 9, 4))
        self.assertEqual(self._openings(), 1)

    def test_reset_sync_does_not_book_second_opening(self):
        statements = {date(2026, 7, 31): ':62F:C260731EUR50,00\n-}'}
        client = self._client([], mt940=lambda day: statements.get(day))
        self._sync(client)
        self.assertEqual(self._openings(), 1)
        self.account.action_viva_reset_sync()
        self._sync(client)
        self.assertEqual(self._openings(), 1)


class TestVivaClientFeeds(VivaTransactionCase):
    @patch(VIVA_PATH)
    def test_search_sales_pages_and_body(self, req):
        req.post.side_effect = [
            _resp({'access_token': 't', 'expires_in': 3600}),
            _resp([{'transactionId': 'a'}]),
        ]
        client = VivaClient('id', 'sec', 'production')
        rows = client.search_sales(date(2026, 8, 1), date(2026, 9, 4))
        self.assertEqual(rows, [{'transactionId': 'a'}])
        call = req.post.call_args_list[1]
        self.assertIn('/dataservices/v2/transactions/Search', call[0][0])
        self.assertEqual(call[1]['json'], {'DateFrom': '2026-08-01', 'DateTo': '2026-09-04'})
        self.assertEqual(call[1]['params']['Page'], 1)

    @patch(VIVA_PATH)
    def test_merchant_expenses_uses_pagenumber_and_unwraps(self, req):
        req.post.side_effect = [
            _resp({'access_token': 't', 'expires_in': 3600}),
            _resp({'currentPage': 1, 'data': [{'walletTransactionId': 'x'}], 'links': {}}),
        ]
        client = VivaClient('id', 'sec', 'production')
        rows = client.merchant_expenses(date(2026, 8, 1), date(2026, 9, 4))
        self.assertEqual(rows, [{'walletTransactionId': 'x'}])
        call = req.post.call_args_list[1]
        self.assertIn('/dataservices/v1/issuing/merchantexpenses', call[0][0])
        self.assertEqual(call[1]['params']['PageNumber'], 1)

    @patch(VIVA_PATH)
    def test_mt940_returns_text_or_none(self, req):
        req.post.return_value = _resp({'access_token': 't', 'expires_in': 3600})
        ok = MagicMock(status_code=200, text=':62F:C260731EUR1,00'); ok.raise_for_status.return_value = None
        empty = MagicMock(status_code=204, text='')
        req.get.side_effect = [ok, empty]
        client = VivaClient('id', 'sec', 'production')
        self.assertEqual(client.mt940(date(2026, 7, 31)), ':62F:C260731EUR1,00')
        self.assertIsNone(client.mt940(date(2026, 7, 30)))
        self.assertEqual(req.get.call_args_list[0][1]['params'], {'ReportDate': '2026-07-31'})


class TestVivaGroups(VivaCommon):
    """Basic-or-manager fallback (1.4.0): Community never grants
    group_account_basic to accounting managers."""

    def setUp(self):
        super().setUp()
        self.company.viva_client_id = 'cid'
        self.company.sudo().viva_client_secret = 'sec'
        self.account.sync_start_date = date(2026, 1, 1)

    def _manager(self):
        # Assign only Manager. Enterprise implies Basic, Community does not.
        return new_test_user(self.env, login='viva_mgr_only', groups='account.group_account_manager')

    def test_manager_can_fetch_now(self):
        user = self._manager()
        client = MagicMock()
        client.search_transactions.return_value = [
            {'accountTransactionId': 'G1', 'amount': -1.0, 'valueDate': '2026-03-01',
             'counterPart': 'X', 'currencyCode': 978}]
        with patch.object(type(self.account), '_viva_get_client', return_value=client):
            self.account.with_user(user).action_viva_fetch_now()
        self.assertTrue(self.env['account.bank.statement.line'].search_count(
            [('viva_transaction_id', '=', 'G1')]))

    def test_manager_can_use_wizard(self):
        user = self._manager()
        wizard = self.env['viva.fetch.wizard'].with_user(user).create({
            'viva_account_id': self.account.id,
            'date_from': date(2026, 2, 1), 'date_to': date(2026, 2, 28)})
        with patch.object(type(self.account), '_viva_sync_one') as sync, \
                patch.object(type(self.account), '_viva_reconcile_action', return_value={}):
            wizard.action_fetch()
        sync.assert_called_once()

    def test_invoicing_user_cannot_fetch(self):
        user = self.env['res.users'].create({
            'name': 'Inv', 'login': 'viva_invoice_only',
            'group_ids': [(6, 0, [self.env.ref('account.group_account_invoice').id])]})
        with self.assertRaises(AccessError):
            self.account.with_user(user).action_viva_fetch_now()


class TestVivaManualFailure(VivaCommon):
    """A failed manual fetch is recorded on the account and reported with a
    notification instead of an error dialog (1.4.0)."""

    def setUp(self):
        super().setUp()
        self.company.viva_client_id = 'cid'
        self.company.sudo().viva_client_secret = 'sec'
        self.account.sync_start_date = date(2026, 1, 1)
        self.account.last_successful_to = date(2026, 3, 1)

    def _failing_client(self):
        client = MagicMock()
        client.search_transactions.side_effect = VivaApiError('Viva down')
        return patch.object(type(self.account), '_viva_get_client', return_value=client)

    def test_fetch_now_failure_returns_notification_and_records_error(self):
        notes_before = len(self.account.message_ids)
        with self._failing_client():
            action = self.account.action_viva_fetch_now()
        self.assertEqual(action['tag'], 'display_notification')
        self.assertEqual(action['params']['type'], 'danger')
        self.assertTrue(action['params']['sticky'])
        self.assertEqual(action['params']['next'],
                         {'type': 'ir.actions.client', 'tag': 'soft_reload'})
        self.assertIn('Viva down', action['params']['message'])
        self.assertIn('Viva down', self.account.last_error)
        self.assertEqual(self.account.last_successful_to, date(2026, 3, 1))
        self.assertGreater(len(self.account.message_ids), notes_before)
        self.assertFalse(self.env['account.bank.statement.line'].search_count(
            [('journal_id', '=', self.journal.id)]))

    def test_wizard_failure_returns_notification(self):
        wizard = self.env['viva.fetch.wizard'].create({
            'viva_account_id': self.account.id,
            'date_from': date(2026, 2, 1), 'date_to': date(2026, 2, 28)})
        with self._failing_client():
            action = wizard.action_fetch()
        self.assertEqual(action['params']['type'], 'danger')
        self.assertIn('Viva down', self.account.last_error)

    def test_wizard_inverted_dates_raise_without_recording(self):
        wizard = self.env['viva.fetch.wizard'].create({
            'viva_account_id': self.account.id,
            'date_from': date(2026, 3, 1), 'date_to': date(2026, 2, 1)})
        with self.assertRaises(OdooUserError):
            wizard.action_fetch()
        self.assertFalse(self.account.last_error)

    def test_lock_contention_still_raises(self):
        from odoo.addons.account_online_viva.models.viva_account import VivaLockedError
        with patch.object(type(self.account), '_viva_lock',
                          side_effect=VivaLockedError('busy')):
            with self.assertRaises(VivaLockedError):
                self.account.action_viva_fetch_now()


class TestVivaTestConnection(VivaTransactionCase):
    """Settings › Viva.com › Test Connection (1.4.0)."""

    TOKEN = 'odoo.addons.account_online_viva.models.viva_client.VivaClient._token'

    def _settings(self, **vals):
        return self.env['res.config.settings'].create(vals)

    def test_success(self):
        self.env.company.sudo().write({'viva_client_id': 'cid', 'viva_client_secret': 'sec'})
        with patch(self.TOKEN, return_value='tok'):
            action = self._settings().action_viva_test_connection()
        self.assertEqual(action['tag'], 'display_notification')
        self.assertEqual(action['params']['type'], 'success')

    def test_missing_credentials_warns(self):
        self.env.company.sudo().write({'viva_client_id': False, 'viva_client_secret': False})
        with patch(self.TOKEN) as token:
            action = self._settings().action_viva_test_connection()
        self.assertEqual(action['params']['type'], 'warning')
        token.assert_not_called()

    def test_api_error_is_sticky_danger(self):
        self.env.company.sudo().write({'viva_client_id': 'cid', 'viva_client_secret': 'sec'})
        with patch(self.TOKEN, side_effect=VivaApiError('OAuth token request failed: 401')):
            action = self._settings().action_viva_test_connection()
        self.assertEqual((action['params']['type'], action['params']['sticky']), ('danger', True))
        self.assertIn('401', action['params']['message'])

    def test_uses_unsaved_client_id(self):
        self.env.company.sudo().write({'viva_client_id': 'old', 'viva_client_secret': 'sec'})
        seen = []
        with patch(self.TOKEN, autospec=True,
                   side_effect=lambda client, *a, **k: seen.append(client.client_id) or 'tok'):
            self._settings(viva_client_id='edited').action_viva_test_connection()
        self.assertEqual(seen, ['edited'])

    def test_non_manager_denied(self):
        user = self.env['res.users'].create({
            'name': 'B', 'login': 'viva_basic_tc',
            'group_ids': [(6, 0, [self.env.ref('base.group_user').id])]})
        with self.assertRaises(AccessError):
            self._settings().with_user(user).action_viva_test_connection()
