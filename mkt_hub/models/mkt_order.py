import base64
import json
import unicodedata

from odoo import api, fields, models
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
    accepted_date = fields.Datetime(string="Aceptado el", readonly=True, copy=False)
    labels_date = fields.Datetime(string="Guías descargadas el", readonly=True, copy=False)
    documents_json = fields.Text(readonly=True, copy=False)
    documents_date = fields.Datetime(string="Documentos consultados el", readonly=True, copy=False)
    label_documents = fields.Char(string="Guías disponibles", compute="_compute_label_documents")
    label_attachment_ids = fields.Many2many(
        "ir.attachment",
        "mkt_order_label_attachment_rel",
        "order_id",
        "attachment_id",
        string="Guías",
        readonly=True,
        copy=False,
    )
    package_ids = fields.One2many("mkt.order.package", "order_id", string="Paquetes", copy=False)
    package_count = fields.Integer(string="Núm. de paquetes", compute="_compute_package_count")
    packages_sent_date = fields.Datetime(
        string="Paquetes enviados el",
        readonly=True,
        copy=False,
        help="Cuándo se mandaron al marketplace las medidas de los paquetes. "
        "Se borra si después se cambian los paquetes.",
    )
    to_accept = fields.Boolean(
        string="Por aceptar",
        readonly=True,
        copy=False,
        help="El marketplace espera que el vendedor acepte el pedido.",
    )

    _external_uniq = models.Constraint(
        "UNIQUE(channel_id, external_id)",
        "El pedido ya existe en este canal.",
    )

    @api.depends("package_ids")
    def _compute_package_count(self):
        for order in self:
            order.package_count = len(order.package_ids)

    @api.model
    def _refresh_to_accept(self):
        """Called when an adapter is installed, for orders imported before."""
        for order in self.search([("payload", "!=", False)]):
            norm = order.channel_id._adapter_normalize_order(json.loads(order.payload))
            order.to_accept = order._is_to_accept(norm)
            if order.to_accept and order.sale_order_id and not order.package_ids:
                order._compute_packages()

    def _is_to_accept(self, norm):
        return bool(norm.get("importable") and norm.get("to_accept") and not self.accepted_date)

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
        vals["to_accept"] = order._is_to_accept(norm)
        # Accepted directly in the marketplace: Odoo never saw the acceptance.
        if norm.get("accepted_date") and not order.accepted_date:
            vals["accepted_date"] = norm["accepted_date"]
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

    # ------------------------------------------------------------------
    # Packages
    # ------------------------------------------------------------------
    def action_compute_packages(self):
        for order in self:
            order._compute_packages()
        return True

    def _compute_packages(self):
        """One parcel per piece, using each product's standard box (see the
        product category). They can be edited before sending them."""
        self.ensure_one()
        commands = [fields.Command.clear()]
        sequence = 0
        for line in self.sale_order_id.order_line.filtered(lambda l: l.product_id.type == "consu"):
            dims = line.product_id._mkt_shipping_dims()
            for __ in range(int(line.product_uom_qty)):
                sequence += 1
                commands.append(fields.Command.create(dict(dims, sequence=sequence, product_id=line.product_id.id)))
        self.package_ids = commands

    def action_send_packages(self):
        self.ensure_one()
        if not self.to_accept:
            raise UserError(self.env._("Solo se pueden mandar paquetes de un pedido que está por aceptar."))
        if not self.package_ids:
            raise UserError(self.env._("El pedido no tiene paquetes. Presiona \"Calcular paquetes\"."))
        incomplete = self.package_ids.filtered(lambda p: not (p.length and p.width and p.height and p.weight > 0))
        if incomplete:
            raise UserError(
                self.env._(
                    "Faltan medidas o peso en: %s. Revisa la caja estándar de su categoría.",
                    ", ".join(incomplete.mapped(lambda p: p.product_id.display_name or str(p.sequence))),
                )
            )
        self.channel_id._adapter_send_packages(self)
        self.write({"packages_sent_date": fields.Datetime.now(), "message": False})
        return True

    # ------------------------------------------------------------------
    # Shipping labels
    # ------------------------------------------------------------------
    @api.depends("documents_json", "channel_id")
    def _compute_label_documents(self):
        for order in self:
            order.label_documents = ", ".join(
                f"{doc['code']} {doc.get('name') or ''}".strip() for doc in order._label_documents()
            ) or False

    def _label_documents(self):
        self.ensure_one()
        codes = self.channel_id._adapter_label_codes()
        return [doc for doc in json.loads(self.documents_json or "[]") if doc.get("code") in codes]

    def action_fetch_documents(self):
        """Ask the marketplace which documents the order has (the labels are
        generated after the acceptance). Only reads."""
        self.ensure_one()
        if not self.accepted_date:
            raise UserError(self.env._("Las guías se generan después de aceptar el pedido."))
        documents = self.channel_id._adapter_fetch_documents(self)
        self.write({"documents_json": json.dumps(documents), "documents_date": fields.Datetime.now()})
        if not self._label_documents():
            self.message = self.env._("El marketplace todavía no genera las guías de este pedido. Consulta más tarde.")
        else:
            self.message = False
        return True

    def action_fetch_labels(self):
        """Download the labels found by "Consultar documentos" and attach them
        to the order and to its delivery."""
        self.ensure_one()
        documents = self._label_documents()
        if not documents:
            raise UserError(self.env._("Primero consulta los documentos; todavía no hay guías."))
        files = self.channel_id._adapter_fetch_labels(self, documents)
        pickings = self.sale_order_id.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")
        Attachment = self.env["ir.attachment"]
        # A new download replaces the previous one, also on the delivery.
        Attachment.search([
            ("res_model", "=", "stock.picking"),
            ("res_id", "in", pickings.ids),
            ("name", "in", self.label_attachment_ids.mapped("name")),
        ]).unlink()
        labels = Attachment
        for name, content, mimetype in files:
            datas = base64.b64encode(content)
            labels |= Attachment.create(
                {"name": name, "datas": datas, "mimetype": mimetype, "res_model": self._name, "res_id": self.id}
            )
            for picking in pickings:
                Attachment.create(
                    {"name": name, "datas": datas, "mimetype": mimetype, "res_model": picking._name, "res_id": picking.id}
                )
        (self.label_attachment_ids - labels).unlink()
        self.write({"label_attachment_ids": [fields.Command.set(labels.ids)], "labels_date": fields.Datetime.now()})
        for picking in pickings:
            picking.message_post(body=self.env._("Guías de %(order)s descargadas: %(files)s",
                                                 order=self.name, files=", ".join(labels.mapped("name"))))
        return True

    # ------------------------------------------------------------------
    # Operations wizard
    # ------------------------------------------------------------------
    def action_open_operations(self):
        """The order buttons that call the marketplace open the operations
        wizard: it shows the checks and asks for the authorization."""
        self.ensure_one()
        action = self.env["ir.actions.act_window"]._for_xml_id("mkt_hub.action_mkt_operation_wizard")
        action["context"] = {
            "default_channel_id": self.channel_id.id,
            "default_order_id": self.id,
            "default_operation": self.env.context.get("mkt_operation"),
        }
        return action

    def _operation_checks(self, operation):
        """Checks made in Odoo, without calling the marketplace, before an
        order operation: [(level, message)] as in the operations wizard."""
        self.ensure_one()
        env_ = self.env
        checks = []

        def check(ok, message):
            checks.append(("ok" if ok else "block", message))

        if operation in ("send_packages", "accept_order"):
            check(self.to_accept, env_._("Pedido por aceptar (estado guardado: %s).", self.mkt_state or "-"))
            check(self.sale_order_id, env_._("Pedido de venta creado: %s.", self.sale_order_id.name or "no"))
            incomplete = self.package_ids.filtered(lambda p: not (p.length and p.width and p.height and p.weight > 0))
            check(self.package_ids and not incomplete, env_._(
                "Paquetes con medidas y peso completos: %(ok)s de %(total)s.",
                ok=len(self.package_ids - incomplete), total=len(self.package_ids),
            ))
        if operation == "send_packages" and self.packages_sent_date:
            checks.append(("info", env_._("Los paquetes ya se enviaron el %s; se mandarán otra vez.", self.packages_sent_date)))
        if operation == "accept_order":
            check(self.packages_sent_date, env_._(
                "Paquetes enviados antes de aceptar (si no, el marketplace usa medidas por omisión y ya no "
                "genera guías)."
            ))
        if operation == "fetch_documents":
            check(self.accepted_date, env_._("Pedido aceptado (las guías se generan después)."))
        if operation == "fetch_labels":
            documents = self._label_documents()
            check(documents, env_._(
                "Guías encontradas en \"Consultar documentos\": %s.",
                ", ".join(doc["code"] for doc in documents) or "ninguna",
            ))
        checks += self.channel_id._adapter_order_checks(self, operation)
        return checks

    # ------------------------------------------------------------------
    # Sale follows the marketplace state (no marketplace calls)
    # ------------------------------------------------------------------
    SALE_NOTE_PREFIX = "Venta: "

    def action_sync_sale(self):
        """Button: apply the saved marketplace state to the sale, now."""
        self._sync_sale_from_state()
        return {"type": "ir.actions.client", "tag": "soft_reload"}

    def _sync_sale_from_state(self):
        """Confirm, deliver or cancel the sale according to ``mkt_state``.
        Each step runs on its own: a delivery that cannot be validated keeps
        the confirmation. Problems are written on the order, never raised."""
        for order in self.filtered("sale_order_id"):
            step = order.channel_id._adapter_sale_step(order.mkt_state)
            if not step:
                continue
            notes = []
            if step == "cancel":
                notes.append(order._sale_step(order._sale_cancel))
            else:
                notes.append(order._sale_step(order._sale_confirm))
                if step == "deliver":
                    notes.append(order._sale_step(order._sale_deliver))
            notes = [n for n in notes if n]
            if notes:
                order.message = self.SALE_NOTE_PREFIX + " ".join(notes)
            elif (order.message or "").startswith(self.SALE_NOTE_PREFIX):
                order.message = False

    def _sale_step(self, method):
        try:
            with self.env.cr.savepoint():
                return method()
        except Exception as e:  # noqa: BLE001 — kept on the order
            return str(e)

    def _sale_confirm(self):
        sale = self.sale_order_id.with_company(self.company_id)
        if sale.state in ("draft", "sent"):
            sale.action_confirm()
            sale.message_post(body=self.env._(
                "Confirmada sola: %(order)s está en estado %(state)s en el marketplace.",
                order=self.name, state=self.mkt_state,
            ))
        return False

    def _sale_deliver(self):
        sale = self.sale_order_id.with_company(self.company_id)
        if sale.state != "sale":
            return False
        pickings = sale.picking_ids.filtered(
            lambda p: p.picking_type_code == "outgoing" and p.state not in ("done", "cancel")
        )
        for picking in pickings:
            if picking.state != "assigned":
                picking.action_assign()
            moves = picking.move_ids.filtered(lambda m: m.state != "cancel")
            short = moves.filtered(lambda m: m.quantity < m.product_uom_qty)
            if picking.state != "assigned" or short:
                raise UserError(self.env._(
                    "la entrega %(picking)s no se validó: falta existencia de %(products)s.",
                    picking=picking.name,
                    products=", ".join((short or moves).mapped(lambda m: m.product_id.default_code or m.product_id.name)),
                ))
            moves.picked = True
            res = picking.with_context(skip_backorder=True, skip_sms=True).button_validate()
            if res is not True:
                raise UserError(self.env._("la entrega %s pide una confirmación: valídala a mano.", picking.name))
            picking.message_post(body=self.env._(
                "Validada sola: %(order)s está en estado %(state)s en el marketplace.",
                order=self.name, state=self.mkt_state,
            ))
        return False

    def _sale_cancel(self):
        sale = self.sale_order_id.with_company(self.company_id)
        if sale.state == "cancel":
            return False
        if sale.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing" and p.state == "done"):
            return self.env._(
                "el marketplace marca %s pero la mercancía ya salió: revisa la devolución.", self.mkt_state
            )
        if sale.invoice_ids.filtered(lambda m: m.state == "posted"):
            return self.env._(
                "el marketplace marca %s pero la venta tiene factura publicada: cancélala a mano.", self.mkt_state
            )
        sale._action_cancel()
        sale.message_post(body=self.env._(
            "Cancelada sola: %(order)s está en estado %(state)s en el marketplace.",
            order=self.name, state=self.mkt_state,
        ))
        return False

    # ------------------------------------------------------------------
    # Accept
    # ------------------------------------------------------------------
    def action_accept(self):
        """Tell the marketplace that the seller will fulfil the order, then
        confirm the sale. Errors are kept on each order instead of raised:
        once the marketplace accepted, that fact must never be rolled back."""
        done = failed = 0
        for order in self.filtered("to_accept"):
            if not order.sale_order_id:
                order.message = self.env._("Primero hay que crear el pedido de venta.")
                failed += 1
                continue
            if not order.packages_sent_date:
                # Accepting without parcels makes the marketplace use default
                # measures, and the labels can no longer be generated.
                order.message = self.env._("Primero envía los paquetes; después acepta el pedido.")
                failed += 1
                continue
            try:
                with self.env.cr.savepoint():
                    order.channel_id._adapter_accept_order(order)
            except Exception as e:  # noqa: BLE001
                order.message = self.env._("No se aceptó: %s", e)
                failed += 1
                continue
            order.write({"accepted_date": fields.Datetime.now(), "to_accept": False, "message": False})
            done += 1
            try:
                with self.env.cr.savepoint():
                    if order.sale_order_id.state in ("draft", "sent"):
                        order.sale_order_id.with_company(order.company_id).action_confirm()
            except Exception as e:  # noqa: BLE001
                order.message = self.env._(
                    "Aceptado en el marketplace, pero el pedido de venta no se confirmó: %s", e
                )
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": self.env._("Aceptar pedidos"),
                "message": self.env._("Aceptados: %(done)s. Sin aceptar: %(failed)s.", done=done, failed=failed),
                "type": "warning" if failed else "success",
                "next": {"type": "ir.actions.client", "tag": "soft_reload"},
            },
        }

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
        if self.to_accept and not self.package_ids:
            self._compute_packages()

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
