from odoo import models


class CmxCfdiWizard(models.TransientModel):
    _inherit = "cmx.cfdi.wizard"

    def action_generar(self):
        self.move_id._mkt_cfdi_check()
        return super().action_generar()

    def action_timbrar(self):
        self.move_id._mkt_cfdi_check()
        return super().action_timbrar()
