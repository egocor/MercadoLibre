from odoo import api, fields, models

# Invoice operations: the method, whether it calls the marketplace and the
# model whose record runs it.
INVOICE_OPERATIONS = {
    "fetch_invoice_requests": ("action_fetch_invoice_requests", True, "mkt.channel"),
    "send_invoice": ("action_send_invoice", True, "mkt.invoice.request"),
}


class MktOperationWizard(models.TransientModel):
    _inherit = "mkt.operation.wizard"

    operation = fields.Selection(
        selection_add=[
            ("fetch_invoice_requests", "Facturas: consultar solicitudes"),
            ("send_invoice", "Factura: enviar PDF y XML"),
        ],
        ondelete={"fetch_invoice_requests": "cascade", "send_invoice": "cascade"},
    )
    invoice_order_ref = fields.Char(
        string="Remisión",
        help="Vacío: todas las solicitudes Solicitadas y en Corrección. Con remisión: esa, en cualquier estatus.",
    )
    invoice_request_id = fields.Many2one(
        "mkt.invoice.request", string="Solicitud de factura", domain="[('channel_id', '=', channel_id)]",
    )

    # The locks and the text also depend on the request and the order ref
    # chosen here; without this the screen kept the old locks (false ❌ and
    # no "Autorizo").
    @api.depends("channel_id", "operation", "order_id", "invoice_request_id", "invoice_order_ref")
    def _compute_preview(self):
        return super()._compute_preview()

    def _operation_spec(self):
        if self.operation in INVOICE_OPERATIONS:
            return INVOICE_OPERATIONS[self.operation][:2]
        return super()._operation_spec()

    def _operation_target(self):
        if self.operation == "fetch_invoice_requests":
            return self.channel_id.with_context(mkt_invoice_order_ref=(self.invoice_order_ref or "").strip())
        if self.operation == "send_invoice":
            return self.invoice_request_id
        return super()._operation_target()

    def _record_checks(self):
        if self.operation == "fetch_invoice_requests":
            ref = (self.invoice_order_ref or "").strip()
            if ref and not ref.isdigit():
                return [("block", self.env._("La remisión debe tener solo dígitos: %s.", ref))]
            return []
        if self.operation == "send_invoice":
            if not self.invoice_request_id:
                return [("block", self.env._("Elige la solicitud de factura."))]
            return self.invoice_request_id._send_checks()
        return super()._record_checks()

    def _operation_description(self):
        if self.operation == "fetch_invoice_requests":
            ref = (self.invoice_order_ref or "").strip()
            if ref:
                return self.env._("Pide al marketplace la solicitud de factura de la remisión %s (cualquier estatus).", ref)
            return self.env._("Pide al marketplace las solicitudes de factura Solicitadas y en Corrección.")
        if self.operation == "send_invoice":
            return self.env._(
                "Vuelve a consultar la solicitud y, si sigue Solicitada o en Corrección, manda el PDF y el XML. "
                "Después consulta el estatus para confirmar que quedó Contestada."
            )
        return super()._operation_description()

    def _operation_estimate(self):
        if self.operation == "fetch_invoice_requests":
            return self.env._("1 por cada 100 solicitudes")
        if self.operation == "send_invoice":
            return self.env._("2 (consulta + envío)")
        return super()._operation_estimate()
