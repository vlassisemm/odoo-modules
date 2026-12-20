# Copyright 2026 Vlassis Emmanouil
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl).
import logging
import re

from dateutil.relativedelta import relativedelta
from psycopg2 import errors as pg_errors

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools.translate import LazyTranslate

from .viva_client import VivaApiError, pick

_logger = logging.getLogger(__name__)
_lt = LazyTranslate(__name__)
BATCH = 100
OVERLAP_DAYS = 7

# Viva account-transaction typeId: 20 = change wallet balance (a real ledger
# movement), 21 = change wallet overdraft, 32 = change wallet *available*
# balance (reserve/unreserve holds around card authorisations, sale
# settlements and obligations). Only balance movements are bank
# transactions; holds always net to zero and must not become statement lines.
BALANCE_TYPE_IDS = {20, 21}

# Sub-types enriched from the other Data Services feeds (verified live
# 2026-09-04): every sale produces one clearance line (gross, same day and
# amount) and one commission line (= totalCommission); card purchases join
# the card-expenses feed on walletTransactionId == accountTransactionId.
CLEARANCE_SUBTYPES = {83}
COMMISSION_SUBTYPES = {13}
CARD_SUBTYPES = {100, 104, 108, 112, 116}
# Only these sale fields are persisted: the feed also carries customer
# e-mail and phone, which must never land in Odoo or in logs.
SALE_KEEP = ('transactionId', 'orderCode', 'merchantTrns', 'fullName', 'amount',
             'totalCommission', 'statusId', 'transactionTypeId', 'insDate',
             'clearanceDate', 'sourceCode', 'bankId')
CARD_KEEP = ('walletTransactionId', 'maskedNumber', 'mcc', 'mccGroupName',
             'description', 'authorizationDate', 'clearanceDate', 'cardHolder')
OPENING_BALANCE_ID = 'opening-balance'
OPENING_BALANCE_LOOKBACK_DAYS = 14
# MT940 balance tags: :60F: opening, :62F: closing — "C260902EUR307,43".
MT940_CLOSING_RE = re.compile(r':62F:([CD])(\d{6})([A-Z]{3})([\d.,]+)')

# subTypeId -> human label (Viva "Account transaction created" webhook docs).
SUBTYPE_LABELS = {
    2: _lt('Chargeback fee'), 3: _lt('Card payout fee'), 4: _lt('IBAN payout fee'),
    5: _lt('Sales commission'), 6: _lt('Cash top-up fee'), 7: _lt('DIAS top-up fee'),
    8: _lt('Card top-up fee'), 9: _lt('Voucher top-up fee'), 10: _lt('Wallet charge fee'),
    11: _lt('Cash commission'), 12: _lt('DIAS commission'), 13: _lt('Card commission'),
    14: _lt('Wallet commission'), 15: _lt('AliPay commission'),
    16: _lt('On-demand clearance fee'), 18: _lt('Withdrawal fee'),
    19: _lt('Alternative payments commission'),
    20: _lt('Cash top-up'), 21: _lt('DIAS payment received'), 22: _lt('Card top-up'),
    23: _lt('Voucher top-up'), 24: _lt('Smart Money top-up'), 25: _lt('IBAN transfer received'),
    30: _lt('Transfer to IBAN'), 31: _lt('Transfer to card'), 32: _lt('SEPA direct debit'),
    80: _lt('Clearance (other)'), 81: _lt('Clearance (cash)'), 82: _lt('Clearance (DIAS)'),
    83: _lt('Card payments clearance'), 84: _lt('Wallet payments clearance'),
    85: _lt('Reseller fee clearance'), 86: _lt('AliPay clearance'),
    87: _lt('Alternative payments clearance'), 88: _lt('Payconiq clearance'),
    100: _lt('Card purchase'), 104: _lt('Card purchase with cashback'),
    108: _lt('ATM withdrawal'), 112: _lt('Cash disbursement'), 116: _lt('Card refund'),
    117: _lt('Card payment received'), 130: _lt('Payconiq commission'),
    140: _lt('Wallet transfer'), 141: _lt('Wallet charge'), 142: _lt('Wallet refund'),
    146: _lt('Manual adjustment'), 149: _lt('Funds confiscation'),
    150: _lt('Smart Money voucher issued'), 151: _lt('Smart Money service fee'),
    152: _lt('Device subscription'), 154: _lt('Package subscription'),
    156: _lt('Pricing cashback'), 159: _lt('Obligation captured'),
    160: _lt('Issuing partner settlement'), 164: _lt('Manual transfer to IBAN'),
    165: _lt('Manual IBAN transfer fee'), 166: _lt('Manual adjustment'),
    167: _lt('Manual fee adjustment'), 168: _lt('Manual deposit via bank transfer'),
    169: _lt('Manual chargeback'), 170: _lt('POS terminal subscription'),
    171: _lt('3G subscription'), 176: _lt('Card order fee'), 177: _lt('Express card order fee'),
    178: _lt('Reseller fee'), 179: _lt('Account maintenance fee'), 180: _lt('Bill payment fee'),
    181: _lt('Termination fee'), 182: _lt('Minimum clearing fee'),
    183: _lt('ISV acquiring commission'), 184: _lt('PayPal processing fee'),
    190: _lt('Prepayment loan disbursement'), 191: _lt('Prepayment loan instalment'),
    192: _lt('Cash advance disbursement'), 193: _lt('Cash advance repayment'),
    197: _lt('IRIS purchase'), 200: _lt('Platform amount settlement'),
    201: _lt('Platform fee settlement'), 202: _lt('Platform amount clearance'),
    203: _lt('Platform fee clearance'),
}


class VivaLockedError(UserError):
    """Another transaction is currently syncing this Viva account."""


class VivaSetupError(UserError):
    """The account cannot sync as configured (not a failed fetch)."""


class VivaAccount(models.Model):
    _name = 'viva.account'
    _description = 'Viva Wallet Connection'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _check_company_auto = True

    name = fields.Char(required=True)
    company_id = fields.Many2one(
        'res.company', required=True, default=lambda self: self.env.company)
    journal_id = fields.Many2one(
        'account.journal', required=True, ondelete='cascade',
        check_company=True,
        domain="[('type', '=', 'bank'), ('company_id', '=', company_id)]")
    wallet_id = fields.Char(required=True, help='Viva WalletId polled for transactions')
    iban = fields.Char(related='journal_id.bank_account_id.account_number')
    currency_id = fields.Many2one(related='journal_id.currency_id')
    sync_start_date = fields.Date(
        string='Earliest Import Date',
        default=lambda self: fields.Date.context_today(self) - relativedelta(days=90),
        help='Earliest date to import; transactions before this are ignored.')
    last_successful_to = fields.Date(
        string='Fetched Until', readonly=True,
        help='End of the last successful automatic fetch window. The next '
             'fetch restarts 7 days before this date.')
    last_error = fields.Text(string='Last Error', readonly=True)
    journal_locked = fields.Boolean(
        compute='_compute_journal_locked',
        help='Synced or holding imported lines: the journal can no longer change.')
    active = fields.Boolean(default=True)

    _journal_uniq = models.Constraint(
        'UNIQUE(journal_id)',
        'A Viva account already exists for this journal.',
    )
    _wallet_company_uniq = models.Constraint(
        'UNIQUE(company_id, wallet_id)',
        'A Viva account already exists for this wallet in this company.',
    )

    @api.model_create_multi
    def create(self, vals_list):
        accounts = super().create(vals_list)
        # Flag the journal as Viva-fed right away so the dashboard "Fetch
        # Viva" button appears without waiting for a first non-empty sync.
        for journal in accounts.journal_id:
            if journal.bank_statements_source != 'viva':
                journal.sudo().bank_statements_source = 'viva'
        return accounts

    @api.depends('last_successful_to', 'journal_id')
    def _compute_journal_locked(self):
        for account in self:
            account.journal_locked = account._viva_journal_locked()

    def _viva_journal_locked(self):
        """Reset Sync clears the watermark, but imported lines still tie the
        account to its journal."""
        self.ensure_one()
        return bool(self.last_successful_to or (self.journal_id and self.env[
            'account.bank.statement.line'].sudo().search_count([
                ('journal_id', '=', self.journal_id.id),
                ('viva_transaction_id', '!=', False)], limit=1)))

    def write(self, vals):
        if 'journal_id' in vals and any(
                account.journal_id.id != vals['journal_id'] and account._viva_journal_locked()
                for account in self):
            raise UserError(_(
                'The journal of a Viva account cannot be changed after its first '
                'sync. Archive it and connect the new journal instead.'))
        return super().write(vals)

    def _viva_change_wallet(self, wallet_id):
        """Point the account at another wallet. Its watermark belongs to the
        old wallet and would skip the new one's history, so the next fetch
        restarts from the earliest import date (dedup keeps it safe)."""
        self.ensure_one()
        vals = {'wallet_id': wallet_id}
        if self.last_successful_to:
            vals['last_successful_to'] = False
        self.write(vals)
        if 'last_successful_to' in vals:
            self.sudo().message_post(
                body=_('Viva wallet changed to %s: the next fetch restarts from %s.',
                       wallet_id, self.sync_start_date or _('the default window')),
                subtype_xmlid='mail.mt_note')

    def _viva_get_client(self):
        self.ensure_one()
        return self.company_id._viva_get_client()

    def _viva_currency_from_code(self, code):
        raw = str(code or '').strip()
        if not raw:
            return self.env['res.currency']
        Currency = self.env['res.currency'].with_context(active_test=False)
        if raw.isdigit():
            # ISO-4217 numeric code; base data ships iso_numeric for all
            # currencies, most of which are archived by default.
            return Currency.search([('iso_numeric', '=', int(raw))], limit=1)
        return Currency.search([('name', '=', raw.upper())], limit=1)

    @staticmethod
    def _viva_is_balance_movement(raw):
        """False for available-balance holds (typeId 32 & co.), which are
        not bank transactions. A missing typeId is treated as a movement."""
        type_id = pick(raw, 'typeId', 'TypeId')
        if type_id is None:
            return True
        try:
            return int(type_id) in BALANCE_TYPE_IDS
        except (TypeError, ValueError):
            return True

    def _viva_subtype_label(self, subtype_id):
        try:
            label = SUBTYPE_LABELS.get(int(subtype_id))
        except (TypeError, ValueError):
            return None
        # Lazy: str() translates in the language of ``self.env`` (an
        # instance method so the lookup finds it).
        return str(label) if label else None

    def _viva_map_transaction(self, raw):
        txn_id = pick(raw, 'accountTransactionId', 'AccountTransactionId')
        amount = pick(raw, 'amount', 'Amount', default=0.0) or 0.0
        date_str = (pick(raw, 'valueDate', 'ValueDate')
                    or pick(raw, 'created', 'Created') or '')
        counterpart = (pick(raw, 'counterPart', 'CounterPart') or '').strip()
        description = (pick(raw, 'userDescription', 'UserDescription') or '').strip()
        reference = (pick(raw, 'reference', 'Reference') or '').strip()
        type_id = pick(raw, 'typeId', 'TypeId')
        subtype_id = pick(raw, 'subTypeId', 'SubTypeId')
        # Label: what the bank would print. Merchant/counterparty text first,
        # then the transaction kind so fees and clearances read as such.
        kind = self._viva_subtype_label(subtype_id)
        text = ' - '.join(p for p in (counterpart, description, reference) if p)
        if text and kind:
            label = '%s (%s)' % (text, kind)
        elif text:
            label = text
        elif kind:
            label = kind
        elif type_id is not None or subtype_id is not None:
            label = _('Viva %(t)s/%(s)s', t=type_id, s=subtype_id)
        else:
            label = _('Viva transaction')
        currency = self.journal_id.currency_id or self.company_id.currency_id
        try:
            subtype_key = int(subtype_id) if subtype_id is not None else None
        except (TypeError, ValueError):
            subtype_key = None
        return {
            'viva_transaction_id': txn_id and str(txn_id),
            'amount': currency.round(float(amount)),
            'date': fields.Date.to_date(date_str[:10]) if date_str else False,
            'payment_ref': label,
            'partner_name': counterpart or False,
            'currency_code': pick(raw, 'currencyCode', 'CurrencyCode'),
            'subtype_id': subtype_key,
            'transaction_details': raw,
        }

    # ---- enrichment from the sales and card-expenses feeds -------------

    @staticmethod
    def _viva_date_of(value):
        value = str(value or '')[:10]
        return fields.Date.to_date(value) if value else False

    def _viva_sale_reference(self, sale, by_id=None):
        """Shop order reference of a sale; a refund (transactionTypeId 4)
        usually carries none, so fall back to its parent sale's. An instance
        method so ``_()`` finds ``self.env`` for the user's language."""
        ref = (pick(sale, 'merchantTrns', 'MerchantTrns') or '').strip()
        parent = (by_id or {}).get(pick(sale, 'parentId', 'ParentId'))
        is_refund = pick(sale, 'transactionTypeId', 'TransactionTypeId') == 4
        if parent and (not ref or is_refund):
            parent_ref = (pick(parent, 'merchantTrns', 'MerchantTrns') or '').strip()
            if parent_ref:
                return _('%s (refund)', parent_ref) if is_refund else parent_ref
        if ref:
            return ref
        order = pick(sale, 'orderCode', 'OrderCode')
        return _('order %s', order) if order else ''

    def _viva_enrich_sales(self, mapped, sales):
        """Label clearance/commission lines with the matching sale's order
        reference and customer. Matching key: same day (±1 day tolerance)
        and same amount; each sale is used at most once per role."""
        by_clear, by_fee = {}, {}
        by_id = {str(pick(s, 'transactionId', 'TransactionId')): s for s in sales
                 if pick(s, 'transactionId', 'TransactionId')}
        for sale in sales:
            day = self._viva_date_of(pick(sale, 'insDate', 'InsDate'))
            if not day:
                continue
            amount = float(pick(sale, 'amount', 'Amount', default=0.0) or 0.0)
            fee = float(pick(sale, 'totalCommission', 'TotalCommission', default=0.0) or 0.0)
            by_clear.setdefault((day, round(amount, 2)), []).append(sale)
            if fee:
                by_fee.setdefault((day, round(-abs(fee), 2)), []).append(sale)

        def take(index, day, amount):
            for offset in (0, 1, -1):
                key = (day + relativedelta(days=offset), round(amount, 2))
                if index.get(key):
                    return index[key].pop(0)
            return None

        for m in mapped:
            subtype = m.get('subtype_id')
            if subtype in CLEARANCE_SUBTYPES:
                sale = take(by_clear, m['date'], m['amount'])
                kind = _('Card refund clearance') if m['amount'] < 0 else _('Card payments clearance')
            elif subtype in COMMISSION_SUBTYPES:
                sale = take(by_fee, m['date'], m['amount'])
                kind = _('Card commission')
            else:
                continue
            if not sale:
                continue
            ref = self._viva_sale_reference(sale, by_id)
            customer = (pick(sale, 'fullName', 'FullName') or '').strip()
            parts = [p for p in (ref, customer) if p]
            m['payment_ref'] = '%s: %s' % (kind, ', '.join(parts)) if parts else kind
            if customer:
                m['partner_name'] = customer
            m['transaction_details'] = dict(
                m['transaction_details'],
                viva_sale={k: sale.get(k) for k in SALE_KEEP if k in sale})

    def _viva_enrich_cards(self, mapped, expenses):
        """Add merchant location, card and MCC to card lines."""
        index = {}
        for exp in expenses:
            txn_id = pick(exp, 'walletTransactionId', 'WalletTransactionId')
            if txn_id:
                index[str(txn_id)] = exp
        for m in mapped:
            exp = index.get(m['viva_transaction_id'])
            if not exp:
                continue
            desc = (pick(exp, 'description', 'Description') or '').replace('\\\\', '\\')
            segments = [seg.strip() for seg in desc.split('\\') if seg.strip()]
            merchant = segments[0] if segments else ''
            city = segments[-2] if len(segments) >= 3 else ''
            # last segment is "ZIP COUNTRY"; the country is a 3-letter code,
            # occasionally doubled ("GRCGRC") in Viva's data.
            country = segments[-1].split()[-1][-3:] if len(segments) >= 2 and segments[-1].split() else ''
            masked = pick(exp, 'maskedNumber', 'MaskedNumber') or ''
            kind = self._viva_subtype_label(m.get('subtype_id')) or _('Card purchase')
            where = ' '.join(p for p in (city, country) if p)
            head = ', '.join(p for p in (merchant, where) if p) or m['payment_ref']
            tail = kind + (' \u2022\u2022%s' % masked[-4:] if masked else '')
            m['payment_ref'] = '%s (%s)' % (head, tail)
            if merchant:
                m['partner_name'] = merchant
            m['transaction_details'] = dict(
                m['transaction_details'],
                viva_card={k: exp.get(k) for k in CARD_KEEP if k in exp})

    def _viva_enrich(self, client, mapped, date_from, date_to):
        """Best effort: an enrichment feed failing must not fail the sync."""
        subtypes = {m.get('subtype_id') for m in mapped}
        if subtypes & (CLEARANCE_SUBTYPES | COMMISSION_SUBTYPES):
            try:
                self._viva_enrich_sales(mapped, client.search_sales(date_from, date_to) or [])
            except VivaApiError as exc:
                _logger.warning('Viva %s: sales enrichment skipped: %s', self.id, exc)
        if subtypes & CARD_SUBTYPES:
            try:
                self._viva_enrich_cards(mapped, client.merchant_expenses(date_from, date_to) or [])
            except VivaApiError as exc:
                _logger.warning('Viva %s: card enrichment skipped: %s', self.id, exc)

    # ---- opening balance from MT940 ---------------------------------------

    def _viva_opening_balance(self, client, date_from, journal_currency, lock_date=None):
        """On the first automatic sync, book Viva's closing balance of the
        day before the window as an opening line — what Odoo's own online
        sync does with 'Opening statement'. Viva lines from a date-range
        backfill don't block it; an existing opening line or any non-Viva
        line (manual/imported history already carries the balance) does."""
        self.ensure_one()
        BSL = self.env['account.bank.statement.line']
        if self.last_successful_to or BSL.search_count([
                ('journal_id', '=', self.journal_id.id),
                '|', ('viva_transaction_id', '=', OPENING_BALANCE_ID),
                ('viva_transaction_id', '=', False)], limit=1):
            return BSL
        day = date_from
        for _i in range(OPENING_BALANCE_LOOKBACK_DAYS):
            day = day - relativedelta(days=1)
            try:
                text = client.mt940(day)
            except VivaApiError as exc:
                _logger.warning('Viva %s: opening balance skipped: %s', self.id, exc)
                return BSL
            if not isinstance(text, str):
                continue
            match = MT940_CLOSING_RE.search(text)
            if not match:
                continue
            sign, _ymd, code, raw = match.groups()
            if code != journal_currency.name:
                _logger.warning('Viva %s: MT940 balance in %s, journal in %s; '
                                'opening balance skipped.', self.id, code,
                                journal_currency.name)
                return BSL
            amount = float(raw.replace('.', '').replace(',', '.'))
            if sign == 'D':
                amount = -amount
            if lock_date and day <= lock_date:
                _logger.warning('Viva %s: opening balance date %s is on or before '
                                'the lock date %s; skipped.', self.id, day, lock_date)
                return BSL
            line = self._viva_create_lines([{
                'viva_transaction_id': OPENING_BALANCE_ID,
                'amount': journal_currency.round(amount),
                'date': day,
                'payment_ref': _('Opening statement: first synchronization'),
                'partner_name': False,
                'transaction_details': {'source': 'mt940', 'report_date': str(day)},
            }])
            _logger.info('Viva %s: opening balance %s %s booked on %s.',
                         self.id, amount, code, day)
            return line
        return BSL

    def _viva_filter_new(self, mapped):
        self.ensure_one()
        ids = [m['viva_transaction_id'] for m in mapped if m.get('viva_transaction_id')]
        if not ids:
            return list(mapped)
        existing = set(self.env['account.bank.statement.line'].search_fetch([
            ('journal_id', '=', self.journal_id.id),
            ('viva_transaction_id', 'in', ids),
        ], ['viva_transaction_id']).mapped('viva_transaction_id'))
        return [m for m in mapped if m.get('viva_transaction_id') not in existing]

    def _viva_line_vals(self, mapped):
        self.ensure_one()
        return {
            'journal_id': self.journal_id.id,
            'date': mapped['date'],
            'amount': mapped['amount'],
            'payment_ref': mapped['payment_ref'],
            'partner_name': mapped['partner_name'],
            'viva_transaction_id': mapped['viva_transaction_id'],
            'transaction_details': mapped['transaction_details'],
        }

    def _viva_lock(self):
        self.ensure_one()
        # SKIP LOCKED (no NOWAIT/savepoint dance): a locked row means another
        # transaction is already syncing this account.
        if not self.try_lock_for_update():
            raise VivaLockedError(
                _('A sync for this Viva account is already running.'))

    def _viva_create_lines(self, mapped_new):
        self.ensure_one()
        BSL = self.env['account.bank.statement.line']
        create_model = BSL.sudo().with_company(self.journal_id.company_id)
        vals_list = [self._viva_line_vals(m) for m in mapped_new]
        created = BSL
        for i in range(0, len(vals_list), BATCH):
            chunk = vals_list[i:i + BATCH]
            try:
                with self.env.cr.savepoint():
                    created |= BSL.browse(create_model.create(chunk).ids)
            except pg_errors.UniqueViolation:
                # Concurrent insert created some ids; fall back per-line,
                # skipping only duplicates — any other error must propagate.
                for vals in chunk:
                    try:
                        with self.env.cr.savepoint():
                            created |= BSL.browse(create_model.create(vals).ids)
                    except pg_errors.UniqueViolation:
                        _logger.info(
                            'Viva %s: transaction %s imported concurrently; '
                            'skipped.', self.id, vals.get('viva_transaction_id'))
                        continue
        return created

    def _viva_window(self, date_from, date_to):
        self.ensure_one()
        date_to = date_to or fields.Date.context_today(self)
        if date_from is None:
            if self.last_successful_to:
                date_from = self.last_successful_to - relativedelta(days=OVERLAP_DAYS)
            else:
                date_from = self.sync_start_date or (date_to - relativedelta(days=90))
            # sync_start_date only bounds the automatic window; explicit dates
            # (the backfill wizard) are honored as given.
            if self.sync_start_date:
                date_from = max(date_from, self.sync_start_date)
        if date_from > date_to:
            raise UserError(_(
                'The Viva fetch window is empty: %(date_from)s is after %(date_to)s.',
                date_from=date_from, date_to=date_to))
        return date_from, date_to

    def _viva_sync_one(self, date_from=None, date_to=None, update_watermark=True,
                       client=None):
        self.ensure_one()
        if self.journal_id.bank_statements_source != 'viva':
            raise VivaSetupError(_('Set Bank Feeds to Viva.com on journal %s first.',
                                   self.journal_id.display_name))
        self._viva_lock()
        company = self.company_id
        journal_currency = self.journal_id.currency_id or company.currency_id
        lock_date = company._get_user_fiscal_lock_date(self.journal_id)
        date_from, date_to = self._viva_window(date_from, date_to)

        client = client or self._viva_get_client()
        raws = client.search_transactions(self.wallet_id, date_from, date_to)

        kept = []
        skipped_currency = skipped_lock_date = skipped_hold = 0
        currency_cache = {}
        for raw in raws:
            if not self._viva_is_balance_movement(raw):
                skipped_hold += 1
                continue
            m = self._viva_map_transaction(raw)
            if not m['viva_transaction_id'] or not m['date']:
                continue
            code_key = str(m['currency_code'] or '')
            if code_key not in currency_cache:
                currency_cache[code_key] = self._viva_currency_from_code(
                    m['currency_code'])
            if currency_cache[code_key] != journal_currency:
                skipped_currency += 1
                _logger.info('Viva %s: skip txn %s (currency %s != %s)',
                             self.id, m['viva_transaction_id'], m['currency_code'],
                             journal_currency.name)
                continue
            if lock_date and m['date'] <= lock_date:
                skipped_lock_date += 1
                _logger.info('Viva %s: skip txn %s before lock date %s',
                             self.id, m['viva_transaction_id'], lock_date)
                continue
            kept.append(m)

        new = self._viva_filter_new(kept)
        if new:
            self._viva_enrich(client, new, date_from, date_to)
        # Automatic path only: a backfill window may start anywhere, so its
        # "day before" is no opening date. Independent of ``kept``: an empty
        # first window must not forfeit the opening balance forever.
        opening = self.env['account.bank.statement.line']
        if update_watermark:
            opening = self._viva_opening_balance(
                client, date_from, journal_currency, lock_date)
        created = self._viva_create_lines(new)

        # Every transaction skipped for currency and nothing kept means the
        # journal currency is wrong, not that the window is empty: surface it
        # as an error and hold the watermark so nothing is silently lost.
        currency_mismatch = bool(skipped_currency) and not kept
        state_vals = {'last_error': False}
        if currency_mismatch:
            wallet_codes = sorted({
                currency_cache[code].name if currency_cache.get(code) else code
                for code in currency_cache} - {''})
            state_vals['last_error'] = _(
                '%(n)s transaction(s) skipped: their currency (%(wallet)s) does '
                'not match the journal currency (%(journal)s). Fix the journal '
                'currency, then fetch again.',
                n=skipped_currency, wallet=', '.join(wallet_codes) or '?',
                journal=journal_currency.name)
        elif update_watermark:
            state_vals['last_successful_to'] = date_to
        self.sudo().write(state_vals)
        if created or opening or skipped_currency or skipped_lock_date:
            body = _('Viva sync: imported %(n)s transaction(s) '
                     '(%(f)s → %(t)s; %(sc)s skipped for currency, '
                     '%(sl)s skipped for lock date, %(sh)s balance holds ignored).',
                     n=len(created), f=date_from, t=date_to,
                     sc=skipped_currency, sl=skipped_lock_date, sh=skipped_hold)
            if opening:
                body += ' ' + _('Opening balance of %(amount)s booked on %(date)s from the Viva MT940 statement.',
                                amount=opening.amount, date=opening.date)
            self.sudo().message_post(body=body, subtype_xmlid='mail.mt_note')
        else:
            _logger.info('Viva %s: no transactions in window %s → %s '
                         '(%s balance holds ignored).',
                         self.id, date_from, date_to, skipped_hold)
        return created

    def _viva_check_can_fetch(self):
        """Basic or manager: Community never grants group_account_basic to
        accounting managers, so checking basic alone locks them out."""
        user = self.env.user
        if not (self.env.su or user.has_group('account.group_account_basic')
                or user.has_group('account.group_account_manager')):
            raise AccessError(_('You are not allowed to fetch Viva transactions.'))
        self.check_access('read')

    def action_viva_fetch_now(self):
        self.ensure_one()
        self._viva_check_can_fetch()
        return self._viva_manual_sync()

    def _viva_manual_sync(self, **sync_kwargs):
        """Run a user-triggered sync. A Viva/validation failure is recorded
        on the account (so the dashboard shows it) and reported as a sticky
        notification: raising would roll the ``last_error`` write back."""
        self.ensure_one()
        try:
            # The row lock taken inside is released when the savepoint is
            # rolled back, so the write below doesn't block on it.
            with self.env.cr.savepoint():
                self._viva_sync_one(**sync_kwargs)
        except (VivaLockedError, VivaSetupError, AccessError):
            # All subclass UserError: a concurrent sync owns the status, and a
            # setup or access error is not a sync failure (recording it would
            # leave a stale error once the setup is fixed).
            raise
        except (VivaApiError, UserError) as exc:
            self.sudo().write({'last_error': str(exc)})
            self.sudo().message_post(
                body=_('Viva sync failed: %s', exc), subtype_xmlid='mail.mt_note')
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'type': 'danger',
                    'sticky': True,
                    'title': _('Viva fetch failed'),
                    'message': str(exc),
                    'next': {'type': 'ir.actions.client', 'tag': 'soft_reload'},
                },
            }
        return self._viva_reconcile_action()

    def action_viva_reset_sync(self):
        """Forget the incremental watermark so the next fetch restarts from
        the earliest import date (the cron then re-imports; dedup makes this
        safe)."""
        if not self.env.su and not self.env.user.has_group('account.group_account_manager'):
            raise AccessError(_('Only accounting managers can reset a Viva sync.'))
        self.write({'last_successful_to': False, 'last_error': False})
        for account in self.sudo():
            account.message_post(
                body=_('Viva sync reset: the next fetch restarts from %s.',
                       account.sync_start_date or _('the default window')),
                subtype_xmlid='mail.mt_note')

    def action_viva_open_journal(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'account.journal',
            'res_id': self.journal_id.id,
            'view_mode': 'form',
            'target': 'current',
        }

    def _viva_reconcile_action(self):
        self.ensure_one()
        journal = self.journal_id
        if hasattr(journal, 'action_open_reconcile'):
            # Enterprise (account_accountant): the bank reconciliation widget,
            # exactly where the native "Fetch Transactions" lands.
            return journal.action_open_reconcile()
        # Community's auto-generated list only shows the entry number.
        return {
            'type': 'ir.actions.act_window',
            'name': _('Bank Transactions'),
            'res_model': 'account.bank.statement.line',
            'view_mode': 'list,form',
            'views': [
                (self.env.ref('account_online_viva.viva_transaction_list').id, 'list'),
                (self.env.ref('account_online_viva.viva_transaction_form').id, 'form'),
            ],
            'domain': [('journal_id', '=', journal.id)],
            'context': {'create': False, 'default_journal_id': journal.id},
        }

    @api.model
    def _cron_viva_fetch(self):
        # Bank Feeds switched away from Viva pauses the account; switching
        # back resumes from its watermark.
        accounts = self.search([('journal_id.bank_statements_source', '=', 'viva')])
        clients = {}  # one client (and OAuth token) per company
        remaining = len(accounts)
        for account in accounts:
            remaining -= 1
            company = account.company_id
            if company.id not in clients:
                sudo_company = company.sudo()
                if not (sudo_company.viva_client_id and sudo_company.viva_client_secret):
                    # Warn once per company; flag the accounts without
                    # spamming their chatter every run.
                    _logger.warning('Viva cron: company %s has no Viva credentials; '
                                    'skipping its accounts.', company.name)
                    clients[company.id] = None
                else:
                    clients[company.id] = company._viva_get_client()
            if clients[company.id] is None:
                account.sudo().last_error = _(
                    'Viva credentials are not configured for company %s.', company.name)
                self.env['ir.cron']._commit_progress(processed=1, remaining=remaining)
                continue
            try:
                with self.env.cr.savepoint():
                    account._viva_sync_one(client=clients[company.id])
            except VivaLockedError:
                # Do not write last_error: the write would block on the very
                # row lock, then overwrite the winning sync's status.
                _logger.info('Viva cron: account %s is being synced by another '
                             'transaction; skipping.', account.id)
                continue
            except Exception as exc:  # noqa: BLE001 - isolate per account
                _logger.exception('Viva cron failed for account %s', account.id)
                account.sudo().last_error = str(exc)
                account.sudo().message_post(
                    body=_('Viva sync failed: %s', exc), subtype_xmlid='mail.mt_note')
            self.env['ir.cron']._commit_progress(processed=1, remaining=remaining)
