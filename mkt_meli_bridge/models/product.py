import logging

from odoo import models
from odoo.tools.float_utils import float_round

_logger = logging.getLogger(__name__)


def _whole_peso(value):
    """Precio de ML (texto o número) → peso entero más cercano, como texto.

    399.01 → "399", 399.50 → "400". Mitades hacia arriba (no redondeo bancario).
    """
    try:
        price = float(value)
    except (TypeError, ValueError):
        return value
    if price <= 0:
        return value
    return str(int(float_round(price, precision_digits=0, rounding_method="HALF-UP")))


class ProductProduct(models.Model):
    _inherit = "product.product"

    def set_meli_price(self, meli=None, config=None, plist=None):
        """Igual que meli_oerp, pero el precio que se publica queda en pesos enteros.

        Todos los envíos de precio a Mercado Libre (publicar, actualizar, variantes)
        leen meli_price después de esta función.
        """
        # Sin moneda, meli_oerp redondea hacia arriba (399.01 → 400) antes de llegar aquí.
        # Al publicar, meli_oerp ya copia la moneda de la empresa al producto; se hace antes.
        conf = config or self.env.user.company_id
        currency = "mercadolibre_currency" in conf._fields and conf.mercadolibre_currency
        if currency:
            self.mapped("product_tmpl_id").filtered(lambda t: not t.meli_currency).write(
                {"meli_currency": currency})
        res = super().set_meli_price(meli=meli, config=config, plist=plist)
        for product in self:
            tmpl = product.product_tmpl_id
            before = product.meli_price
            whole = _whole_peso(before)
            if whole != before:
                tmpl.meli_price = whole
                product.meli_price = whole
                _logger.info("mkt_meli_bridge: precio ML %s %s → %s",
                             product.default_code or product.id, before, whole)
        return product.meli_price if len(self) == 1 else res
