from odoo import fields, models


class SaleOrder(models.Model):
    _inherit = "sale.order"

    mkt_order_id = fields.Many2one("mkt.order", string="Pedido de marketplace", readonly=True, copy=False, index=True)
    mkt_channel_id = fields.Many2one(related="mkt_order_id.channel_id", store=True, string="Marketplace")


class SaleOrderLine(models.Model):
    _inherit = "sale.order.line"

    mkt_line_ref = fields.Char(string="Línea en marketplace", readonly=True, copy=False)
