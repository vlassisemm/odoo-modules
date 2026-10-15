# Copyright 2026 Vlassis Emmanouil
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl).
from odoo import _, fields, models
from odoo.exceptions import AccessError

from .viva_client import VivaApiError


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    viva_client_id = fields.Char(
        related='company_id.viva_client_id', readonly=False)
    viva_client_secret = fields.Char(
        related='company_id.viva_client_secret', readonly=False,
        groups='base.group_system',
        copy=False)
    viva_environment = fields.Selection(
        related='company_id.viva_environment', readonly=False)

    def _viva_notification(self, kind, message, sticky=False):
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {'type': kind, 'title': _('Viva.com'),
                       'message': message, 'sticky': sticky},
        }

    def action_viva_test_connection(self):
        """Mint a Data Services token with the company's credentials. The
        button has noSaveDialog, so the web client saves the form first
        (writing the related fields to the company): what the user just typed
        is what gets tested, and stays saved."""
        self.ensure_one()
        if not self.env.su and not self.env.user.has_group('account.group_account_manager'):
            raise AccessError(_('Only accounting managers can test the Viva connection.'))
        company = self.company_id.sudo()
        if not (company.viva_client_id and company.viva_client_secret):
            return self._viva_notification(
                'warning', _('Enter the Viva Client ID and Client Secret first.'))
        try:
            self.company_id._viva_get_client()._token()
        except VivaApiError as exc:
            return self._viva_notification('danger', str(exc), sticky=True)
        environment = dict(self._fields['viva_environment']._description_selection(
            self.env)).get(company.viva_environment, company.viva_environment)
        return self._viva_notification(
            'success', _('Connected to Viva (%s).', environment))
