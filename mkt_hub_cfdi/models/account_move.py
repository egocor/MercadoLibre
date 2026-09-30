from odoo import fields, models
from odoo.exceptions import UserError


class AccountMove(models.Model):
    _inherit = "account.move"

    mkt_invoice_request_id = fields.Many2one(
        "mkt.invoice.request",
        string="Solicitud de factura (marketplace)",
        readonly=True,
        copy=False,
        index="btree_not_null",
    )

    def _mkt_cfdi_check(self):
        """Lock: an invoice asked for in a marketplace is only turned into a
        CFDI with the data the marketplace sent."""
        for move in self.filtered("mkt_invoice_request_id"):
            request = move.mkt_invoice_request_id
            if request.status not in ("requested", "correction"):
                raise UserError(self.env._(
                    "La solicitud de factura del pedido %(order)s está %(status)s en el marketplace. No se timbra.",
                    order=request.order_ref,
                    status=request.mkt_status,
                ))
            problems = request._data_issues() + request._move_mismatches(move)
            if problems:
                raise UserError(self.env._(
                    "Esta factura viene de una solicitud del marketplace y no coincide con sus datos:\n- %s\n\n"
                    "Corrige y vuelve a preparar la factura desde la solicitud.",
                    "\n- ".join(problems),
                ))
