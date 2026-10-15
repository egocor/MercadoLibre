from datetime import timedelta

from odoo import fields, models

# The dashboard warns about requests whose deadline is this close.
DEADLINE_WARNING = timedelta(days=1)


class MktChannel(models.Model):
    _inherit = "mkt.channel"

    invoice_request_ids = fields.One2many("mkt.invoice.request", "channel_id")
    invoice_request_open_count = fields.Integer(compute="_compute_invoice_request_open_count")
    invoice_request_due_count = fields.Integer(compute="_compute_invoice_request_open_count")

    def _compute_invoice_request_open_count(self):
        domain = [("channel_id", "in", self.ids), ("state", "in", ("new", "error"))]
        groups = self.env["mkt.invoice.request"]._read_group(domain, ["channel_id"], ["__count"])
        counts = {channel.id: count for channel, count in groups}
        groups = self.env["mkt.invoice.request"]._read_group(
            domain + [("deadline_at", "!=", False), ("deadline_at", "<=", fields.Datetime.now() + DEADLINE_WARNING)],
            ["channel_id"],
            ["__count"],
        )
        due = {channel.id: count for channel, count in groups}
        for channel in self:
            channel.invoice_request_open_count = counts.get(channel.id, 0)
            channel.invoice_request_due_count = due.get(channel.id, 0)

    def action_view_invoice_requests(self):
        action = self.env["ir.actions.act_window"]._for_xml_id("mkt_hub_cfdi.action_mkt_invoice_request")
        action["domain"] = [("channel_id", "in", self.ids)]
        return action

    def action_fetch_invoice_requests(self):
        """EUFAC-04: the requests of one remisión (context
        ``mkt_invoice_order_ref``) or all the ones waiting for an answer."""
        self.ensure_one()
        order_ref = self.env.context.get("mkt_invoice_order_ref") or False
        Request = self.env["mkt.invoice.request"]
        requests = Request
        for raw in self._adapter_fetch_invoice_requests(order_ref):
            requests |= Request._upsert_from_raw(self, raw)
        action = self.action_view_invoice_requests()
        if order_ref:
            action["domain"] = [("channel_id", "=", self.id), ("order_ref", "=", order_ref)]
            action["context"] = {}
        if not requests:
            return {
                "type": "ir.actions.client",
                "tag": "display_notification",
                "params": {
                    "title": self.name,
                    "message": self.env._("El marketplace no devolvió solicitudes de factura%s.",
                                          self.env._(" para %s", order_ref) if order_ref else ""),
                    "type": "warning",
                },
            }
        return action
