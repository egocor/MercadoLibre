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
