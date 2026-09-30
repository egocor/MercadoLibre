from odoo import fields, models


class ProductCategory(models.Model):
    _inherit = "product.category"

    # Standard shipping box per category. Marketplaces ask for whole numbers
    # (kg and cm), so everything but the weight is an integer.
    mkt_ship_weight = fields.Float(string="Peso de envío (kg)", digits=(12, 2))
    mkt_ship_length = fields.Integer(string="Largo de caja (cm)")
    mkt_ship_width = fields.Integer(string="Ancho de caja (cm)")
    mkt_ship_height = fields.Integer(string="Alto de caja (cm)")

    def _mkt_ship_source(self):
        """Nearest category (itself or a parent) with a box defined."""
        category = self
        while category and not (category.mkt_ship_length and category.mkt_ship_width and category.mkt_ship_height):
            category = category.parent_id
        return category


class ProductProduct(models.Model):
    _inherit = "product.product"

    def _mkt_shipping_dims(self):
        """Weight and box of one unit, as the marketplaces want them.

        The product's own weight wins over the category one; the box always
        comes from the category. Returns False values when nothing is set.
        """
        self.ensure_one()
        category = self.categ_id._mkt_ship_source()
        return {
            "weight": self.weight or category.mkt_ship_weight or self.categ_id.mkt_ship_weight or 0.0,
            "length": category.mkt_ship_length,
            "width": category.mkt_ship_width,
            "height": category.mkt_ship_height,
        }
