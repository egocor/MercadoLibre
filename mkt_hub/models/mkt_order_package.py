from odoo import api, fields, models


class MktOrderPackage(models.Model):
    """One parcel of a marketplace order: one shipping label each."""

    _name = "mkt.order.package"
    _description = "Paquete de pedido de marketplace"
    _order = "order_id, sequence, id"

    order_id = fields.Many2one("mkt.order", required=True, ondelete="cascade", index=True)
    sequence = fields.Integer(default=10)
    product_id = fields.Many2one("product.product", string="Prenda")
    length = fields.Integer(string="Largo (cm)")
    width = fields.Integer(string="Ancho (cm)")
    height = fields.Integer(string="Alto (cm)")
    weight = fields.Float(string="Peso (kg)", digits=(12, 2))

    # Changing a parcel means the marketplace no longer has the right data.
    @api.model_create_multi
    def create(self, vals_list):
        packages = super().create(vals_list)
        packages.order_id.packages_sent_date = False
        return packages

    def write(self, vals):
        self.order_id.packages_sent_date = False
        return super().write(vals)

    def unlink(self):
        self.order_id.packages_sent_date = False
        return super().unlink()
