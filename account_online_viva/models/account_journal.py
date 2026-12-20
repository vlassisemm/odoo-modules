# Copyright 2026 Vlassis Emmanouil
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl).
from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.fields import Domain

VIVA_GROUPS = 'account.group_account_basic,account.group_account_manager'


class AccountJournal(models.Model):
    _inherit = 'account.journal'

    # The inverse relation lets Odoo invalidate the journal when a wallet is
    # created, archived or moved. UNIQUE(journal_id) limits it to one record.
    viva_account_ids = fields.One2many(
        'viva.account', 'journal_id', string='Viva Accounts', readonly=True, groups=VIVA_GROUPS)
    viva_account_id = fields.Many2one(
        'viva.account', compute='_compute_viva_account_id',
        search='_search_viva_account_id', string='Viva Account', groups=VIVA_GROUPS)
    # Surfaced on the journal form / dashboard so a Viva-fed journal is
    # configured and monitored where Odoo's own bank feeds are: on the journal.
    viva_wallet_id = fields.Char(
        string='Viva Wallet', compute='_compute_viva_wallet_id',
        inverse='_inverse_viva_wallet_id', groups=VIVA_GROUPS,
        help='Viva WalletId polled for transactions. Setting it on a journal '
             'without a Viva account creates one.')
    viva_sync_start_date = fields.Date(
        related='viva_account_id.sync_start_date', readonly=False,
        groups=VIVA_GROUPS, compute_sudo=False)
    viva_last_successful_to = fields.Date(
        related='viva_account_id.last_successful_to', groups=VIVA_GROUPS, compute_sudo=False)
    viva_last_error = fields.Text(
        related='viva_account_id.last_error', groups=VIVA_GROUPS, compute_sudo=False)

    # A branch may see its parent's journal without access to the parent's wallet.
    @api.depends('viva_account_ids.active')
    @api.depends_context('uid', 'allowed_company_ids')
    def _compute_viva_account_id(self):
        for journal in self:
            journal.viva_account_id = journal.viva_account_ids.filtered('active')

    def _search_viva_account_id(self, operator, value):
        active = Domain('active', '=', True)
        if operator in ('any', 'not any'):
            return Domain('viva_account_ids', operator, active & Domain(value))
        if operator not in ('in', 'not in'):
            return NotImplemented
        # Use "any" so the wallet access rules also apply to journal searches.
        matches = Domain('viva_account_ids', 'any', active & Domain('id', 'in', value))
        if False in value:
            matches |= Domain('viva_account_ids', 'not any', active)
        return matches if operator == 'in' else ~matches

    @api.depends('viva_account_id.wallet_id')
    def _compute_viva_wallet_id(self):
        for journal in self:
            journal.viva_wallet_id = journal.viva_account_id.wallet_id

    def _inverse_viva_wallet_id(self):
        for journal in self:
            account = journal.viva_account_id
            if account:
                if account.wallet_id != journal.viva_wallet_id:
                    account._viva_change_wallet(journal.viva_wallet_id)
            elif journal.viva_wallet_id:
                # An archived account still holds UNIQUE(journal_id): bring
                # it back (with its watermark and history) instead.
                archived = self.env['viva.account'].with_context(active_test=False).search(
                    [('journal_id', '=', journal.id)], limit=1)
                if archived:
                    archived.active = True
                    if archived.wallet_id != journal.viva_wallet_id:
                        archived._viva_change_wallet(journal.viva_wallet_id)
                    archived.sudo().message_post(
                        body=_('Viva connection re-activated.'),
                        subtype_xmlid='mail.mt_note')
                else:
                    self.env['viva.account'].create({
                        'name': journal.name,
                        'company_id': journal.company_id.id,
                        'journal_id': journal.id,
                        'wallet_id': journal.viva_wallet_id,
                    })

    def _get_bank_statements_available_sources(self):
        return [*super()._get_bank_statements_available_sources(), ('viva', _('Viva.com'))]

    def _viva_require_account(self):
        self.ensure_one()
        if not self.viva_account_id:
            raise UserError(_('Set the Viva wallet on this journal before fetching transactions.'))
        return self.viva_account_id

    def action_viva_fetch_now(self):
        return self._viva_require_account().action_viva_fetch_now()

    def action_viva_fetch_range(self):
        account = self._viva_require_account()
        action = self.env['ir.actions.act_window']._for_xml_id(
            'account_online_viva.viva_fetch_wizard_action')
        action['context'] = {'default_viva_account_id': account.id}
        return action

    def action_viva_reset_sync(self):
        return self._viva_require_account().action_viva_reset_sync()

    def action_viva_open_journal_settings(self):
        """Dashboard "Last fetch failed" link: the journal form shows the
        full error under Bank Feeds."""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'account.journal',
            'res_id': self.id,
            'view_mode': 'form',
            'views': [(False, 'form')],
            'target': 'current',
        }

    def action_viva_open_account(self):
        account = self._viva_require_account()
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'viva.account',
            'res_id': account.id,
            'view_mode': 'form',
            'target': 'current',
        }
