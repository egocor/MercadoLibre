from odoo import api, fields, models


class MktProductMap(models.Model):
    """Links a marketplace SKU to an Odoo variant. When no link exists the
    SKU is looked up as the variant's internal reference."""

    _name = "mkt.product.map"
    _description = "Ligado de SKU de marketplace"
    _order = "channel_id, external_sku"
    _rec_name = "external_sku"
    _check_company_auto = True

    channel_id = fields.Many2one("mkt.channel", required=True, ondelete="cascade", index=True)
    company_id = fields.Many2one(related="channel_id.company_id", store=True)
    external_sku = fields.Char(string="SKU del vendedor (marketplace)", required=True, index=True)
    marketplace_product_id = fields.Char(
        string="Id de producto del marketplace",
        help="Ej. el SKU Liverpool asignado al dar de alta el producto en su portal.",
    )
    product_id = fields.Many2one(
        "product.product",
        string="Variante en Odoo",
        required=True,
        ondelete="cascade",
        check_company=True,
        domain="[('company_id', 'in', [company_id, False])]",
    )

    _sku_uniq = models.Constraint(
        "UNIQUE(channel_id, external_sku)",
        "Ese SKU ya está ligado en este canal.",
    )

    @api.model
    def _find_product(self, channel, sku):
        link = self.search([("channel_id", "=", channel.id), ("external_sku", "=", sku)], limit=1)
        if link:
            return link.product_id
        products = self.env["product.product"].search(
            [
                ("default_code", "=", sku),
                ("company_id", "in", [channel.company_id.id, False]),
            ],
            limit=2,
        )
        return products if len(products) == 1 else self.env["product.product"]
