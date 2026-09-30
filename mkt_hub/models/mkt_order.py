import json
import unicodedata

from odoo import fields, models
from odoo.exceptions import UserError


def _plain(text):
    """Lowercase without accents, to match 'MEXICO' against 'México'."""
    text = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in text if not unicodedata.combining(c)).strip().lower()


class MktOrder(models.Model):
    """Inbox of marketplace orders: one record per external order, kept in
    sync on every import, and turned into a sale.order when possible."""

    _name = "mkt.order"
    _description = "Pedido de marketplace"
    _order = "date_order desc, id desc"
    _rec_name = "name"

    channel_id = fields.Many2one("mkt.channel", required=True, ondelete="cascade", index=True)
    backend = fields.Selection(related="channel_id.backend", store=True)
    company_id = fields.Many2one(related="channel_id.company_id", store=True, index=True)
    external_id = fields.Char(string="Pedido en marketplace", required=True, index=True)
    name = fields.Char(required=True)
    date_order = fields.Datetime(string="Fecha del pedido")
    mkt_state = fields.Char(string="Estado en marketplace")
    customer_name = fields.Char(string="Cliente")
    amount_total = fields.Float(string="Total")
    currency_id = fields.Many2one("res.currency")
    state = fields.Selection(
        [
            ("new", "Por procesar"),
            ("done", "Pedido creado"),
            ("skipped", "No aplica"),
            ("error", "Con error"),
        ],
        default="new",
        required=True,
        index=True,
    )
    message = fields.Text(string="Detalle")
    sale_order_id = fields.Many2one("sale.order", string="Pedido de venta", readonly=True, copy=False)
    payload = fields.Text(string="Datos recibidos (JSON)", readonly=True)
    last_sync_date = fields.Datetime(string="Última actualización", readonly=True)

    _external_uniq = models.Constraint(
        "UNIQUE(channel_id, external_id)",
        "El pedido ya existe en este canal.",
    )

    # ------------------------------------------------------------------
    # Import
    # ------------------------------------------------------------------
    def _upsert_from_raw(self, channel, raw):
        norm = channel._adapter_normalize_order(raw)
        currency = self.env["res.currency"].search([("name", "=", norm.get("currency") or "MXN")], limit=1)
        vals = {
            "name": norm["name"],
            "date_order": norm.get("date"),
            "mkt_state": norm.get("state"),
            "customer_name": norm["customer"].get("name"),
            "amount_total": norm.get("amount_total") or 0.0,
            "currency_id": currency.id,
            "payload": json.dumps(raw, ensure_ascii=False, indent=1),
            "last_sync_date": fields.Datetime.now(),
        }
        order = self.search([("channel_id", "=", channel.id), ("external_id", "=", norm["external_id"])])
        if order:
            order.write(vals)
            # An order that was not importable (e.g. still unknown state) may
            # become importable later.
            if order.state == "skipped" and norm.get("importable") and not order.sale_order_id:
                order.state = "new"
        else:
            vals.update(channel_id=channel.id, external_id=norm["external_id"])
            order = self.create(vals)
        return order

    def action_process(self):
        for order in self:
            if order.sale_order_id:
                order.write({"state": "done", "message": False})
                continue
            try:
                with self.env.cr.savepoint():
                    order._process()
            except Exception as e:  # noqa: BLE001 — any failure goes to the inbox
                order.write({"state": "error", "message": str(e)})
        return True

    def action_retry(self):
        return self.action_process()

    def _process(self):
        self.ensure_one()
        channel = self.channel_id
        norm = channel._adapter_normalize_order(json.loads(self.payload))
        if not norm.get("importable"):
            self.write({"state": "skipped", "message": norm.get("skip_reason")})
            return
        products = self._match_products(norm["lines"])
        partner = self._get_partner(norm["customer"])
        sale = self._create_sale_order(norm, partner, products)
        self.write({"state": "done", "sale_order_id": sale.id, "message": False})

    def _match_products(self, lines):
        product_map = self.env["mkt.product.map"]
        products, missing = {}, []
        for line in lines:
            product = product_map._find_product(self.channel_id, line["sku"])
            if product:
                products[line["sku"]] = product
            else:
                missing.append(f"{line['sku']} ({line['name']})")
        if missing:
            raise UserError(
                self.env._("SKU sin ligar a un producto de Odoo: %s", ", ".join(missing))
            )
        return products

    def _get_partner(self, customer):
        channel = self.channel_id
        Partner = self.env["res.partner"].with_company(channel.company_id)
        ref = f"{channel.partner_ref_prefix or ''}{customer.get('external_id') or ''}"
        partner = Partner.browse()
        if customer.get("external_id"):
            partner = Partner.search(
                [("ref", "=", ref), ("company_id", "in", [channel.company_id.id, False])], limit=1
            )
        country = self.env["res.country"].search(
            [("code", "=", customer.get("country_code") or "MX")], limit=1
        )
        vals = {
            "name": customer.get("name") or ref or self.env._("Cliente marketplace"),
            "email": customer.get("email"),
            "phone": customer.get("phone"),
            "street": customer.get("street"),
            "street2": customer.get("street2"),
            "zip": customer.get("zip"),
            "city": customer.get("city"),
            "country_id": country.id,
            "state_id": self._find_state(country, customer.get("state")).id,
        }
        if partner:
            partner.write(vals)
        else:
            vals.update(ref=ref, company_id=channel.company_id.id, customer_rank=1)
            partner = Partner.create(vals)
        return partner

    def _find_state(self, country, name):
        if not country or not name:
            return self.env["res.country.state"]
        wanted = _plain(name)
        for state in country.state_ids:
            if wanted in (_plain(state.name), _plain(state.code)):
                return state
        return self.env["res.country.state"]

    def _create_sale_order(self, norm, partner, products):
        channel = self.channel_id
        SaleOrder = self.env["sale.order"].with_company(channel.company_id)
        sale = SaleOrder.create(
            {
                "company_id": channel.company_id.id,
                "partner_id": partner.id,
                "warehouse_id": channel.warehouse_id.id,
                "team_id": channel.team_id.id or False,
                "user_id": channel.user_id.id or False,
                "client_order_ref": norm["external_id"],
                "origin": norm["name"],
                "date_order": norm.get("date") or fields.Datetime.now(),
                "mkt_order_id": self.id,
                "order_line": [
                    fields.Command.create(
                        {
                            "product_id": products[line["sku"]].id,
                            "product_uom_qty": line["quantity"],
                            "price_unit": line["price_unit"],
                            "mkt_line_ref": line.get("external_id"),
                        }
                    )
                    for line in norm["lines"]
                ],
            }
        )
        if channel.prices_include_tax:
            for line in sale.order_line:
                rate = sum(t.amount for t in line.tax_ids if t.amount_type == "percent")
                if rate:
                    # price_unit has no fixed digits in Odoo 19, so the
                    # division keeps full precision and the total matches.
                    line.price_unit = line.price_unit / (1 + rate / 100.0)
        return sale
