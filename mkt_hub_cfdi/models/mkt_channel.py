from odoo import fields, models


class MktChannel(models.Model):
    _inherit = "mkt.channel"

    invoice_request_ids = fields.One2many("mkt.invoice.request", "channel_id")
    invoice_request_open_count = fields.Integer(compute="_compute_invoice_request_open_count")

    def _compute_invoice_request_open_count(self):
        groups = self.env["mkt.invoice.request"]._read_group(
            [("channel_id", "in", self.ids), ("state", "in", ("new", "error"))], ["channel_id"], ["__count"]
        )
        counts = {channel.id: count for channel, count in groups}
        for channel in self:
            channel.invoice_request_open_count = counts.get(channel.id, 0)

    def action_view_invoice_requests(self):
        action = self.env["ir.actions.act_window"]._for_xml_id("mkt_hub_cfdi.action_mkt_invoice_request")
        action["domain"] = [("channel_id", "in", self.ids)]
        return action
