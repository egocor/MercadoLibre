import base64
import json
import logging
import math
from datetime import timedelta

from odoo import api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

# Offer values the hub tracks. An update carries only the ones that changed
# (the offers manual: "solo manda los campos que realmente vas a actualizar").
PRICE_KEYS = ("price", "min_price", "max_price")
# Optional availability window (offers manual: available-start-date /
# available-end-date). Kept as UTC strings; the adapter formats them.
DATE_KEYS = ("start_date", "end_date")
UPDATE_KEYS = (*PRICE_KEYS, "quantity", "leadtime", *DATE_KEYS)
# Not returned by the offers query: after a reconciliation they are unknown
# and are only sent once a value accepted by the marketplace is on record.
KNOWN_AFTER_SEND = ("min_price", "max_price", "leadtime")
DIM_KEYS = ("weight", "length", "width", "height")


class MktChannel(models.Model):
    _inherit = "mkt.channel"

    offer_pricelist_id = fields.Many2one(
        "product.pricelist",
        string="Lista de precios",
        check_company=True,
        help="Precio de la oferta. Si se deja vacía se usa el precio de venta del producto.",
    )
    offer_min_price_pct = fields.Integer(
        string="Precio mínimo (% del precio)", default=50,
        help="Piso que acepta el marketplace para este producto.",
    )
    offer_max_price_pct = fields.Integer(
        string="Precio máximo (% del precio)", default=150,
        help="Techo que acepta el marketplace para este producto.",
    )
    offer_stock_reserve = fields.Integer(
        string="Piezas de reserva",
        help="Se restan a la existencia disponible antes de publicarla.",
    )
    offer_leadtime = fields.Integer(string="Días para enviar", default=2)
    auto_offers = fields.Boolean(
        string="Enviar cambios de ofertas automáticamente",
        help="Lo usa la tarea programada 'Marketplaces: sincronizar ofertas'.",
    )
    offer_ids = fields.One2many("mkt.product.map", "channel_id", string="Ofertas")
    offer_import_ids = fields.One2many("mkt.offer.import", "channel_id")
    offer_import_count = fields.Integer(compute="_compute_offer_import_count")

    offer_error_count = fields.Integer(compute="_compute_offer_import_count")
    offer_import_pending_count = fields.Integer(compute="_compute_offer_import_count")
    offer_import_report_count = fields.Integer(compute="_compute_offer_import_count")

    def _compute_offer_import_count(self):
        groups = self.env["mkt.offer.import"]._read_group(
            [("channel_id", "in", self.ids)], ["channel_id", "state"], ["__count"]
        )
        counts = {}
        for channel, state, count in groups:
            counts[(channel.id, state)] = count
            counts[channel.id] = counts.get(channel.id, 0) + count
        groups = self.env["mkt.product.map"]._read_group(
            [("channel_id", "in", self.ids), ("offer_state", "=", "error")], ["channel_id"], ["__count"]
        )
        errors = {channel.id: count for channel, count in groups}
        for channel in self:
            channel.offer_import_count = counts.get(channel.id, 0)
            channel.offer_import_pending_count = counts.get((channel.id, "sent"), 0)
            channel.offer_import_report_count = counts.get((channel.id, "to_report"), 0)
            channel.offer_error_count = errors.get(channel.id, 0)

    def action_view_offers_error(self):
        action = self.action_view_offers()
        action["context"] = dict(action["context"], search_default_with_problem=1)
        return action

    # ------------------------------------------------------------------
    # Adapter contract (offers)
    # ------------------------------------------------------------------
    def _adapter_offer_sku(self, code):
        """Seller SKU the marketplace accepts for an internal reference."""
        return code

    def _adapter_offer_check(self, values, operation):
        """Return a list of problems that would make the marketplace refuse the line."""
        return []

    def _adapter_offer_rate_limit(self):
        """(lines, minutes) the marketplace accepts, or None."""
        return None

    def _adapter_offer_file(self, operation, keys, rows):
        """Build the import file: return (filename, bytes, mimetype)."""
        raise UserError(self.env._("El marketplace %s no sabe publicar ofertas.", self.backend))

    def _adapter_offer_push(self, filename, content, mimetype):
        """Upload the import file; return the marketplace import id."""
        raise UserError(self.env._("El marketplace %s no sabe publicar ofertas.", self.backend))

    def _adapter_offer_import_status(self, offer_import):
        """Return {"finished", "status", "has_error_report", "lines_read",
        "lines_in_error", "lines_in_success", "offer_inserted", "offer_updated"}."""
        raise UserError(self.env._("El marketplace %s no informa el estatus de ofertas.", self.backend))

    def _adapter_offer_import_errors(self, offer_import):
        """Return ({sku: message}, raw_report), plus the marketplace's own
        answer as a third item when it has no report for the file."""
        raise UserError(self.env._("El marketplace %s no informa errores de ofertas.", self.backend))

    def _adapter_fetch_offers(self):
        """Return the offers published in the marketplace as
        [{"sku", "product_ref", "price", "quantity", "active", "message"}]."""
        raise UserError(self.env._("El marketplace %s no sabe consultar ofertas.", self.backend))

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------
    def action_prepare_offers(self):
        """Create the (inactive) offer of every sellable variant that has an
        internal reference and no offer yet. Local only."""
        self.ensure_one()
        products = self.env["product.product"].search([
            ("company_id", "in", [self.company_id.id, False]),
            ("sale_ok", "=", True),
            ("type", "=", "consu"),
            ("default_code", "!=", False),
        ])
        linked = set(self.offer_ids.mapped("product_id").ids)
        taken = set(self.offer_ids.mapped("external_sku"))
        vals_list, clashes = [], []
        for product in products.filtered(lambda p: p.id not in linked):
            sku = self._adapter_offer_sku(product.default_code)
            if not sku or sku in taken:
                clashes.append(product.default_code)
                continue
            taken.add(sku)
            vals_list.append({"channel_id": self.id, "external_sku": sku, "product_id": product.id})
        self.env["mkt.product.map"].create(vals_list)
        message = self.env._("Ofertas nuevas (sin publicar): %s.", len(vals_list))
        if clashes:
            message += " " + self.env._("Sin crear por SKU repetido: %s", ", ".join(clashes[:20]))
        return self._offer_notification(self.env._("Preparar ofertas"), message, bool(clashes))

    def action_review_offers(self):
        """Dry run: what "Enviar cambios" would send. No marketplace call."""
        self.ensure_one()
        plan = self._offer_plan()
        message = self.env._(
            "Nuevas: %(new)s. Con cambios: %(upd)s. Sin cambios: %(same)s. "
            "En proceso: %(busy)s. Con problema: %(bad)s.",
            new=len(plan["create"]), upd=len(plan["update"]), same=plan["same"],
            busy=plan["busy"], bad=len(plan["problems"]),
        )
        return self._offer_notification(self.env._("Revisar ofertas"), message, bool(plan["problems"]))

    def action_push_offers(self):
        self.ensure_one()
        imports = self._push_offers()
        message = self.env._("Archivos enviados: %(n)s (%(lines)s líneas).",
                             n=len(imports), lines=sum(imports.mapped("line_count")))
        return self._offer_notification(self.env._("Enviar cambios de ofertas"), message, False)

    def action_check_offer_imports(self):
        self.ensure_one()
        pending = self.offer_import_ids.filtered(lambda i: i.state == "sent")
        pending.action_check_status()
        return self._offer_notification(
            self.env._("Revisar estatus"),
            self.env._("Envíos revisados: %(n)s. Con reporte de errores por consultar: %(r)s.",
                       n=len(pending), r=len(pending.filtered(lambda i: i.state == "to_report"))),
            False,
        )

    def action_fetch_offer_reports(self):
        self.ensure_one()
        pending = self.offer_import_ids.filtered(lambda i: i.state == "to_report")
        pending.action_fetch_error_report()
        return self._offer_notification(
            self.env._("Reportes de errores"),
            self.env._("Reportes consultados: %s.", len(pending)),
            False,
        )

    def action_reconcile_offers(self):
        self.ensure_one()
        result = self._reconcile_offers()
        message = self.env._(
            "En el marketplace: %(total)s. Ligadas: %(linked)s. Sin oferta en Odoo: %(unknown)s.",
            **result,
        )
        return self._offer_notification(self.env._("Conciliar ofertas"), message, bool(result["unknown"]))

    def action_view_offers(self):
        action = self.env["ir.actions.act_window"]._for_xml_id("mkt_hub.action_mkt_offer")
        action["domain"] = [("channel_id", "in", self.ids)]
        action["context"] = {"default_channel_id": self[:1].id}
        return action

    def action_view_offer_imports(self):
        action = self.env["ir.actions.act_window"]._for_xml_id("mkt_hub.action_mkt_offer_import")
        action["domain"] = [("channel_id", "in", self.ids)]
        return action

    def _offer_notification(self, title, message, warning):
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": title,
                "message": message,
                "type": "warning" if warning else "success",
                "sticky": warning,
                "next": {"type": "ir.actions.client", "tag": "soft_reload"},
            },
        }

    # ------------------------------------------------------------------
    # Engine
    # ------------------------------------------------------------------
    def _offer_plan(self):
        """Split the active offers into what must be created, what changed
        (grouped by the columns that changed) and what has a problem. Writes
        the problem on each offer so the user sees why it is not sent."""
        self.ensure_one()
        plan = {"create": [], "update": {}, "problems": [], "same": 0, "busy": 0}
        for offer in self.offer_ids.filtered("offer_active"):
            if offer.offer_import_id:
                plan["busy"] += 1
                continue
            if offer.offer_import_error:
                # Refused by the marketplace: sending it again unchanged would
                # fail again. It waits until someone presses "Reintentar".
                plan["problems"].append(offer)
                continue
            values = offer._offer_values()
            operation = "update" if offer.offer_created else "create"
            problems = offer._offer_problems(values, operation)
            if problems:
                offer.write({"offer_state": "error", "offer_message": "\n".join(problems)})
                plan["problems"].append(offer)
                continue
            if operation == "create":
                plan["create"].append((offer, values))
                continue
            changed = offer._offer_changed_keys(values)
            if not changed:
                plan["same"] += 1
                if offer.offer_state == "error":
                    offer.write({"offer_state": "published", "offer_message": False})
                continue
            plan["update"].setdefault(changed, []).append((offer, values))
        return plan

    def _push_offers(self):
        """Send one import file per kind of change: new offers carry every
        field; updates only the fields that changed, never blank ones."""
        self.ensure_one()
        plan = self._offer_plan()
        budget = self._offer_line_budget()
        imports = self.env["mkt.offer.import"]
        create_keys = ("sku", "product_ref", *PRICE_KEYS, "quantity", "leadtime", *DIM_KEYS)
        # Date columns only when some new offer has a date: an offer without
        # one goes blank, which the manual reads as "se mantiene activa".
        dated = tuple(k for k in DATE_KEYS if any(values[k] for _o, values in plan["create"]))
        batches = [("create", (*create_keys, *dated), plan["create"])]
        batches += [("update", ("sku", *keys), rows) for keys, rows in sorted(plan["update"].items())]
        for operation, keys, rows in batches:
            if budget is not None:
                rows = rows[:budget]
            if not rows:
                continue
            imports |= self._send_offer_batch(operation, keys, rows)
            if budget is not None:
                budget -= len(rows)
        return imports

    def _offer_line_budget(self):
        limit = self._adapter_offer_rate_limit()
        if not limit:
            return None
        lines, minutes = limit
        since = fields.Datetime.now() - timedelta(minutes=minutes)
        used = sum(self.offer_import_ids.filtered(lambda i: i.date >= since).mapped("line_count"))
        return max(0, lines - used)

    def _send_offer_batch(self, operation, keys, rows):
        payload = [{k: values[k] for k in keys} for _offer, values in rows]
        filename, content, mimetype = self._adapter_offer_file(operation, keys, payload)
        offers = self.env["mkt.product.map"].browse([offer.id for offer, _values in rows])
        external_id = self._adapter_offer_push(filename, content, mimetype)
        offer_import = self.env["mkt.offer.import"].create({
            "channel_id": self.id,
            "name": external_id,
            "operation": operation,
            "columns": ",".join(keys),
            "lines_json": json.dumps({values["sku"]: {k: values[k] for k in keys} for _o, values in rows}),
            "line_count": len(rows),
            "file": base64.b64encode(content),
            "file_name": filename,
            "offer_ids": [fields.Command.set(offers.ids)],
        })
        offers.write({"offer_import_id": offer_import.id, "offer_state": "pending", "offer_message": False})
        return offer_import

    def _reconcile_offers(self):
        """Mark as created the offers the marketplace already has, and keep
        its current values as the last ones sent."""
        self.ensure_one()
        remote = self._adapter_fetch_offers()
        by_sku = {offer.external_sku: offer for offer in self.offer_ids}
        linked = unknown = 0
        for item in remote:
            offer = by_sku.get(item["sku"])
            if not offer:
                unknown += 1
                continue
            linked += 1
            vals = {
                "offer_created": True,
                "sent_price": item.get("price") or offer.sent_price,
                "sent_qty": item.get("quantity") if item.get("quantity") is not None else offer.sent_qty,
                "remote_active": item.get("active"),
                "remote_message": item.get("message") or False,
                "reconciled_date": fields.Datetime.now(),
            }
            if item.get("product_ref") and not offer.marketplace_product_id:
                vals["marketplace_product_id"] = item["product_ref"]
            if not offer.offer_import_id and offer.offer_state in ("draft", "error"):
                vals["offer_state"] = "published"
            offer.write(vals)
        return {"total": len(remote), "linked": linked, "unknown": unknown}

    @api.model
    def _cron_sync_offers(self):
        for channel in self.search([("auto_offers", "=", True)]):
            try:
                with self.env.cr.savepoint():
                    channel.offer_import_ids.filtered(lambda i: i.state == "sent").action_check_status()
                    channel.offer_import_ids.filtered(lambda i: i.state == "to_report").action_fetch_error_report()
                    channel._push_offers()
            except Exception:
                _logger.exception("Canal %s: falló la sincronización de ofertas", channel.name)
            self.env.cr.commit()


class MktProductMap(models.Model):
    """The SKU link doubles as the offer: what the channel publishes for a
    variant and what was last accepted by the marketplace."""

    _inherit = "mkt.product.map"

    offer_active = fields.Boolean(string="Publicar", help="Enviar esta oferta al marketplace.")
    offer_state = fields.Selection(
        [("draft", "Sin publicar"), ("pending", "En proceso"), ("published", "Publicada"), ("error", "Con problema")],
        string="Estado de la oferta", default="draft", readonly=True, copy=False,
    )
    offer_message = fields.Text(string="Problema", readonly=True, copy=False)
    offer_import_error = fields.Boolean(readonly=True, copy=False)
    offer_created = fields.Boolean(
        string="Existe en el marketplace", readonly=True, copy=False,
        help="Ya se creó; los siguientes envíos solo mandan cambios.",
    )
    offer_import_id = fields.Many2one("mkt.offer.import", string="Envío en proceso", readonly=True, copy=False)

    offer_price = fields.Float(string="Precio a publicar", compute="_compute_offer_preview")
    offer_qty = fields.Integer(string="Existencia a publicar", compute="_compute_offer_preview")

    sent_price = fields.Float(string="Precio publicado", readonly=True, copy=False)
    sent_min_price = fields.Float(readonly=True, copy=False)
    sent_max_price = fields.Float(readonly=True, copy=False)
    sent_qty = fields.Integer(string="Existencia publicada", readonly=True, copy=False)
    sent_leadtime = fields.Integer(readonly=True, copy=False)
    sent_date = fields.Datetime(string="Último envío aceptado", readonly=True, copy=False)
    offer_start_date = fields.Datetime(
        string="Vigente desde", copy=False,
        help="Opcional. Desde cuándo está a la venta en el marketplace. Vacío: activa desde ya.",
    )
    offer_end_date = fields.Datetime(
        string="Vigente hasta", copy=False,
        help="Opcional. El marketplace apaga la oferta sola al llegar esta fecha. Vacío: sin fecha de fin.",
    )
    sent_start_date = fields.Datetime(string="Desde publicado", readonly=True, copy=False)
    sent_end_date = fields.Datetime(string="Hasta publicado", readonly=True, copy=False)
    remote_active = fields.Boolean(string="Activa en el marketplace", readonly=True, copy=False)
    remote_message = fields.Char(string="Aviso del marketplace", readonly=True, copy=False)
    reconciled_date = fields.Datetime(string="Última conciliación", readonly=True, copy=False)

    def action_offer_retry(self):
        self.write({"offer_import_error": False, "offer_message": False})

    @api.depends_context("company")
    def _compute_offer_preview(self):
        for offer in self:
            if not (offer.product_id and offer.channel_id):
                offer.offer_price = offer.offer_qty = 0
                continue
            values = offer._offer_values()
            offer.offer_price = values["price"]
            offer.offer_qty = values["quantity"]

    def _offer_base_price(self):
        """Public price with taxes, in whole pesos."""
        self.ensure_one()
        channel, product = self.channel_id, self.product_id.with_company(self.company_id)
        if channel.offer_pricelist_id:
            price = channel.offer_pricelist_id._get_product_price(product, 1.0)
        else:
            price = product.lst_price
        taxes = product.taxes_id.filtered(lambda t: t.company_id == self.company_id)
        if taxes:
            price = taxes.compute_all(price, product=product)["total_included"]
        return round(price)

    def _offer_quantity(self):
        self.ensure_one()
        product = self.product_id.with_company(self.company_id).with_context(
            warehouse_id=self.channel_id.warehouse_id.id
        )
        return max(0, math.floor(product.free_qty) - (self.channel_id.offer_stock_reserve or 0))

    def _offer_values(self):
        self.ensure_one()
        channel = self.channel_id
        price = self._offer_base_price()
        dims = self.product_id._mkt_shipping_dims()
        return {
            "sku": self.external_sku,
            "product_ref": self.marketplace_product_id or False,
            "price": price,
            "min_price": math.floor(price * channel.offer_min_price_pct / 100),
            "max_price": math.ceil(price * channel.offer_max_price_pct / 100),
            "quantity": self._offer_quantity(),
            "leadtime": channel.offer_leadtime,
            "weight": dims["weight"] or 0,
            "length": dims["length"] or 0,
            "width": dims["width"] or 0,
            "height": dims["height"] or 0,
            "start_date": fields.Datetime.to_string(self.offer_start_date) if self.offer_start_date else False,
            "end_date": fields.Datetime.to_string(self.offer_end_date) if self.offer_end_date else False,
        }

    def _offer_problems(self, values, operation):
        self.ensure_one()
        env = self.env
        problems = []
        if values["price"] < 2:
            problems.append(env._("Precio %s: revisa el precio de venta o la lista de precios.", values["price"]))
        elif not values["min_price"] < values["price"] < values["max_price"]:
            problems.append(env._(
                "El precio %(p)s debe quedar entre el mínimo %(min)s y el máximo %(max)s.",
                p=values["price"], min=values["min_price"], max=values["max_price"],
            ))
        if values["min_price"] < 1:
            problems.append(env._("El precio mínimo quedó en 0."))
        # Offers manual: quantity is a positive integer and "no actualices
        # información en ceros". How to show a sold-out offer is still open.
        if values["quantity"] <= 0:
            problems.append(env._("Sin existencia en %s: no se manda 0.", self.channel_id.warehouse_id.name))
        problems += self._offer_date_problems(values)
        if operation == "create":
            if not values["product_ref"]:
                problems.append(env._("Falta el id de producto del marketplace."))
            missing = [key for key in DIM_KEYS if not values[key]]
            if missing:
                problems.append(env._("Faltan medidas de envío: %s (se capturan en el producto o en su categoría).", ", ".join(missing)))
        return problems + self.channel_id._adapter_offer_check(values, operation)

    def _offer_date_problems(self, values):
        """Offers manual: a date already past makes the offer inactive, so a
        past date is never sent by mistake. A date already accepted is not
        checked again (it is not sent again)."""
        env = self.env
        now = fields.Datetime.to_string(fields.Datetime.now())
        sent = {"start_date": self.sent_start_date, "end_date": self.sent_end_date}
        labels = {"start_date": env._("Vigente desde"), "end_date": env._("Vigente hasta")}
        problems = []
        for key in DATE_KEYS:
            value, before = values[key], sent[key] and fields.Datetime.to_string(sent[key])
            if value == before:
                continue
            if not value:
                problems.append(env._(
                    "%s: ya se publicó una fecha y no se puede mandar vacía; pon una fecha nueva.", labels[key]))
            elif value < now:
                problems.append(env._(
                    "%s ya pasó: el marketplace dejaría la oferta inactiva.", labels[key]))
        if values["start_date"] and values["end_date"] and values["end_date"] <= values["start_date"]:
            problems.append(env._("Vigente hasta debe ser después de Vigente desde."))
        return problems

    def _offer_changed_keys(self, values):
        """Columns that differ from what the marketplace already has."""
        self.ensure_one()
        sent = {
            "price": self.sent_price, "min_price": self.sent_min_price, "max_price": self.sent_max_price,
            "quantity": self.sent_qty, "leadtime": self.sent_leadtime,
            "start_date": self.sent_start_date and fields.Datetime.to_string(self.sent_start_date),
            "end_date": self.sent_end_date and fields.Datetime.to_string(self.sent_end_date),
        }
        # Sending a value equal to the current one is refused by the
        # marketplace, so an unknown value is never sent as an update.
        return tuple(
            key for key in UPDATE_KEYS
            if values[key] != sent[key] and (sent[key] or key not in KNOWN_AFTER_SEND)
        )


class MktOfferImport(models.Model):
    """One offer file sent to the marketplace and its processing result."""

    _name = "mkt.offer.import"
    _description = "Envío de ofertas a marketplace"
    _order = "id desc"
    _check_company_auto = True

    name = fields.Char(string="Id de importación", required=True, readonly=True)
    channel_id = fields.Many2one("mkt.channel", required=True, ondelete="cascade", index=True, readonly=True)
    company_id = fields.Many2one(related="channel_id.company_id", store=True)
    date = fields.Datetime(default=fields.Datetime.now, required=True, readonly=True, index=True)
    operation = fields.Selection([("create", "Alta"), ("update", "Actualización")], readonly=True)
    columns = fields.Char(string="Campos", readonly=True)
    line_count = fields.Integer(string="Líneas", readonly=True)
    lines_json = fields.Text(readonly=True)
    file = fields.Binary(string="Archivo", attachment=True, readonly=True)
    file_name = fields.Char(readonly=True)
    offer_ids = fields.Many2many("mkt.product.map", string="Ofertas", readonly=True)
    state = fields.Selection(
        [("sent", "Enviado"), ("to_report", "Reporte de errores por consultar"),
         ("done", "Terminado"), ("error", "Con errores")],
        default="sent", required=True, readonly=True, index=True,
    )
    status = fields.Char(string="Estatus del marketplace", readonly=True)
    lines_read = fields.Integer(string="Leídas", readonly=True)
    lines_in_success = fields.Integer(string="Correctas", readonly=True)
    lines_in_error = fields.Integer(string="Con error", readonly=True)
    offer_inserted = fields.Integer(string="Creadas", readonly=True)
    offer_updated = fields.Integer(string="Actualizadas", readonly=True)
    error_report = fields.Text(string="Reporte de errores", readonly=True)
    report_note = fields.Char(string="Respuesta del reporte de errores", readonly=True)
    check_date = fields.Datetime(string="Última revisión", readonly=True)

    def action_check_status(self):
        for offer_import in self.filtered(lambda i: i.state == "sent"):
            offer_import._check_status()

    def _check_status(self):
        self.ensure_one()
        channel = self.channel_id
        result = channel._adapter_offer_import_status(self)
        self.write({
            "status": result.get("status"),
            "lines_read": result.get("lines_read") or 0,
            "lines_in_success": result.get("lines_in_success") or 0,
            "lines_in_error": result.get("lines_in_error") or 0,
            "offer_inserted": result.get("offer_inserted") or 0,
            "offer_updated": result.get("offer_updated") or 0,
            "check_date": fields.Datetime.now(),
        })
        if not result.get("finished"):
            return
        if result.get("has_error_report"):
            # The report is asked separately, and only when it exists: asking
            # for a missing one answers 404, which counts as a failed call.
            self.state = "to_report"
            return
        self._apply_result({}, False)

    def action_fetch_error_report(self):
        # A finished file without report can be asked too, from its form: the
        # marketplace then answers that it has no errors, and that is shown.
        for offer_import in self.filtered(
            lambda i: i.state == "to_report" or (i.state == "done" and not i.report_note)
        ):
            errors, report, note = (offer_import.channel_id._adapter_offer_import_errors(offer_import) + (False,))[:3]
            offer_import.report_note = note or (
                self.env._("Con errores: ver la pestaña Reporte de errores.") if report
                else self.env._("Sin reporte de errores.")
            )
            if offer_import.state == "to_report" or report:
                offer_import._apply_result(errors, report)

    def _apply_result(self, errors, report):
        lines = json.loads(self.lines_json or "{}")
        now = fields.Datetime.now()
        # A report nobody could match to a SKU still means something failed.
        general = self.env._("Revisa el reporte de errores del envío %s.", self.name) if report and not errors else False
        for offer in self.offer_ids:
            if offer.offer_import_id == self:
                offer.offer_import_id = False
            sent = lines.get(offer.external_sku)
            if sent is None:
                continue
            error = errors.get(offer.external_sku) or general
            if error:
                offer.write({"offer_state": "error", "offer_message": error, "offer_import_error": True})
                continue
            vals = {"offer_state": "published", "offer_message": False, "offer_import_error": False, "sent_date": now}
            if self.operation == "create":
                vals["offer_created"] = True
            for key, field in (("price", "sent_price"), ("min_price", "sent_min_price"),
                               ("max_price", "sent_max_price"), ("quantity", "sent_qty"),
                               ("leadtime", "sent_leadtime"), ("start_date", "sent_start_date"),
                               ("end_date", "sent_end_date")):
                if key in sent:
                    vals[field] = sent[key]
            offer.write(vals)
        self.write({"state": "error" if errors or general else "done", "error_report": report})
