import logging

from odoo import fields, models
from odoo.addons.meli_oerp.models.orders import (
    _MELI_MX_OVERRIDE_FLAG,
    _MELI_MX_REGIME_FIELD,
    _meli_mx_cfdi_codes,
    _meli_mx_cfdi_order_usage,
    _meli_mx_cfdi_partner_vals,
)

_logger = logging.getLogger(__name__)

# Uso de CFDI que ML informó en la importación en curso (por transacción).
_USAGE_KEY = "mkt_meli_bridge_cfdi_usage"


class SaleOrder(models.Model):
    _inherit = "sale.order"

    cmx_uso_cfdi_id = fields.Many2one(
        "cmx.uso.cfdi",
        string="Uso CFDI",
        copy=False,
        help="Uso de CFDI para la factura de esta venta. En ventas de Mercado Libre "
             "se llena con el que eligió el comprador.",
    )

    def _prepare_invoice(self):
        vals = super()._prepare_invoice()
        if self.cmx_uso_cfdi_id:
            vals["cmx_uso_cfdi_id"] = self.cmx_uso_cfdi_id.id
        return vals


class MercadolibreOrders(models.Model):
    _inherit = "mercadolibre.orders"

    def _meli_mx_apply_cfdi(self, partner, billing_info, is_new=False, config=None):
        """meli_oerp escribe en campos de l10n_mx_edi (aquí no instalado); se pasa a contabilidad_mx.

        Mismas reglas que meli_oerp: contacto nuevo → dato de ML; existente → solo si está vacío
        (o en 601 con la opción «corregir régimen/uso CFDI por defecto»); bloqueado → nada.
        """
        res = super()._meli_mx_apply_cfdi(partner, billing_info, is_new=is_new, config=config)
        regime, usage = _meli_mx_cfdi_codes(billing_info)
        if usage:
            self.env.cr.cache[_USAGE_KEY] = usage
        if not regime or not partner or len(partner) != 1:
            return res
        if "meli_update_forbidden" in partner._fields and partner.meli_update_forbidden:
            return res
        Regimes = self.env["cmx.regimen.fiscal"].sudo()
        override = bool(config is not None and _MELI_MX_OVERRIDE_FLAG in getattr(config, "_fields", {})
                        and config[_MELI_MX_OVERRIDE_FLAG])
        vals, skipped = _meli_mx_cfdi_partner_vals(
            {_MELI_MX_REGIME_FIELD: partner.cmx_regimen_fiscal_id.code or False},
            (regime, None), set(Regimes.search([]).mapped("code")), set(),
            is_new, override_default=override)
        code = vals.get(_MELI_MX_REGIME_FIELD)
        if code:
            try:
                with self.env.cr.savepoint():
                    partner.sudo().write({"cmx_regimen_fiscal_id": Regimes.search([("code", "=", code)], limit=1).id})
                _logger.info("mkt_meli_bridge: contacto %s régimen %s (ML)", partner.id, code)
            except Exception as e:
                _logger.warning("mkt_meli_bridge: no se pudo poner régimen %s al contacto %s: %s", code, partner.id, e)
        for _field, cur, ml in skipped:
            _logger.info("mkt_meli_bridge: contacto %s tiene régimen %s; ML informa %s — no se pisa", partner.id, cur, ml)
        return res

    def orders_update_order_json(self, data, context=None, config=None, meli=None):
        self.env.cr.cache.pop(_USAGE_KEY, None)
        res = super().orders_update_order_json(data, context=context, config=config, meli=meli)
        usage = self.env.cr.cache.pop(_USAGE_KEY, None)
        order_json = isinstance(data, dict) and data.get("order_json") or {}
        oid = order_json.get("id")
        if not usage or not oid:
            return res
        morder = self.search([("order_id", "=", str(oid))], limit=1)
        sales = morder.sale_order
        if not sales:
            ids = [str(oid), str(order_json.get("pack_id") or oid)]
            sales = self.env["sale.order"].search([("meli_order_id", "in", ids)])
        Usos = self.env["cmx.uso.cfdi"].sudo()
        valid = set(Usos.search([]).mapped("code"))
        for so in sales:
            code = _meli_mx_cfdi_order_usage(usage, valid, False, so.cmx_uso_cfdi_id.code or False,
                                             bool(so.invoice_ids))
            if code:
                so.sudo().write({"cmx_uso_cfdi_id": Usos.search([("code", "=", code)], limit=1).id})
                _logger.info("mkt_meli_bridge: venta %s uso CFDI %s (ML)", so.name, code)
        return res
