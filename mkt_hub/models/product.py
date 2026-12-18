from odoo import api, fields, models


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


BOX_FIELDS = ("mkt_ship_length", "mkt_ship_width", "mkt_ship_height")


class ProductProduct(models.Model):
    _inherit = "product.product"

    # Own shipping box of the variant (packed as the marketplace receives it).
    # When the three are set they win over the category's standard box.
    mkt_ship_length = fields.Integer(string="Largo de caja (cm)", copy=False)
    mkt_ship_width = fields.Integer(string="Ancho de caja (cm)", copy=False)
    mkt_ship_height = fields.Integer(string="Alto de caja (cm)", copy=False)

    def _mkt_shipping_dims(self):
        """Weight and box of one unit, as the marketplaces want them.

        The product's own weight wins over the category one. The box is the
        product's own when its three sides are set, else the category's.
        Returns False values when nothing is set.
        """
        self.ensure_one()
        category = self.categ_id._mkt_ship_source()
        box = self if all(self[f] for f in BOX_FIELDS) else category
        return {
            "weight": self.weight or category.mkt_ship_weight or self.categ_id.mkt_ship_weight or 0.0,
            "length": box.mkt_ship_length,
            "width": box.mkt_ship_width,
            "height": box.mkt_ship_height,
        }


class ProductTemplate(models.Model):
    _inherit = "product.template"

    # Same pattern as the standard weight: editable on the template only
    # while it has a single variant.
    mkt_ship_length = fields.Integer(
        string="Largo de caja (cm)", compute="_compute_mkt_ship_box", inverse="_set_mkt_ship_length")
    mkt_ship_width = fields.Integer(
        string="Ancho de caja (cm)", compute="_compute_mkt_ship_box", inverse="_set_mkt_ship_width")
    mkt_ship_height = fields.Integer(
        string="Alto de caja (cm)", compute="_compute_mkt_ship_box", inverse="_set_mkt_ship_height")

    @api.depends(*(f"product_variant_ids.{f}" for f in BOX_FIELDS))
    def _compute_mkt_ship_box(self):
        for fname in BOX_FIELDS:
            self._compute_template_field_from_variant_field(fname, default=0)

    def _set_mkt_ship_length(self):
        self._set_product_variant_field("mkt_ship_length")

    def _set_mkt_ship_width(self):
        self._set_product_variant_field("mkt_ship_width")

    def _set_mkt_ship_height(self):
        self._set_product_variant_field("mkt_ship_height")
