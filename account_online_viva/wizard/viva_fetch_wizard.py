# Copyright 2026 Vlassis Emmanouil
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl).
from dateutil.relativedelta import relativedelta

from odoo import _, fields, models
from odoo.exceptions import UserError


class VivaFetchWizard(models.TransientModel):
    _name = 'viva.fetch.wizard'
    _description = 'Viva Manual Fetch'

    viva_account_id = fields.Many2one('viva.account', required=True)
    date_from = fields.Date(
        required=True,
        default=lambda self: fields.Date.context_today(self) - relativedelta(days=30))
    date_to = fields.Date(required=True, default=fields.Date.context_today)

    def action_fetch(self):
        self.ensure_one()
        self.viva_account_id._viva_check_can_fetch()
        # Validated here, before the sync's error handling: a typo in the
        # dialog is not a sync failure to record on the account.
        if self.date_from > self.date_to:
            raise UserError(_('The start date must be on or before the end date.'))
        return self.viva_account_id._viva_manual_sync(
            date_from=self.date_from,
            date_to=self.date_to,
            update_watermark=False,
        )
