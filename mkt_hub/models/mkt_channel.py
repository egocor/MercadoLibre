import logging
from datetime import timedelta

from odoo import api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

# Re-read this much time before the last import so orders updated while the
# previous import was running are not missed. Upserts make re-reads harmless.
IMPORT_OVERLAP = timedelta(minutes=10)

# KPI annex of the Liverpool manuals: at least 99 % of the calls without
# error, measured per month and per type of integration.
KPI_TARGET = 99.0
KPI_INTEGRATIONS = ("orders", "offers", "invoices")


class MktChannel(models.Model):
    """One marketplace account. Adapters (mkt_liverpool, ...) add their
    backend to the selection and implement the ``_adapter_*`` methods."""

    _name = "mkt.channel"
    _description = "Canal de marketplace"
    _order = "sequence, id"
    _check_company_auto = True

    name = fields.Char(required=True)
    active = fields.Boolean(default=True)
    sequence = fields.Integer(default=10)
    backend = fields.Selection([], string="Marketplace", required=True)
    company_id = fields.Many2one(
        "res.company", required=True, default=lambda self: self.env.company
    )
    warehouse_id = fields.Many2one(
        "stock.warehouse",
        string="Almacén",
        required=True,
        check_company=True,
        domain="[('company_id', '=', company_id)]",
    )
    team_id = fields.Many2one("crm.team", string="Equipo de ventas", check_company=True)
    user_id = fields.Many2one("res.users", string="Vendedor")
    prices_include_tax = fields.Boolean(
        string="Precios con IVA incluido",
        default=True,
        help="El marketplace manda precios al público (con IVA). "
        "Odoo los guarda sin IVA para que el total cuadre.",
    )
    partner_ref_prefix = fields.Char(
        string="Prefijo de cliente",
        help="Se antepone al id de cliente del marketplace para identificarlo en Odoo.",
    )

    auto_import = fields.Boolean(
        string="Importar pedidos automáticamente",
        help="Lo usa la tarea programada 'Marketplaces: importar pedidos'.",
    )
    import_from = fields.Datetime(
        string="Importar desde",
        help="Fecha desde la que se piden pedidos en la primera importación.",
        default=lambda self: fields.Datetime.now() - timedelta(days=3),
    )
    last_import_date = fields.Datetime(string="Última importación", readonly=True, copy=False)
    sync_sale_state = fields.Boolean(
        string="Actualizar ventas según el estado del marketplace",
        help="Al importar pedidos: confirma la venta cuando el marketplace ya la aceptó, valida la "
        "entrega cuando ya se envió y cancela la venta si el pedido se canceló o reembolsó sin "
        "haber salido. No hace llamadas extra al marketplace.",
    )

    order_ids = fields.One2many("mkt.order", "channel_id")
    order_new_count = fields.Integer(compute="_compute_order_counts")
    order_error_count = fields.Integer(compute="_compute_order_counts")
    order_done_count = fields.Integer(compute="_compute_order_counts")
    order_to_accept_count = fields.Integer(compute="_compute_order_counts")

    # Dashboard
    is_configured = fields.Boolean(string="Conectado", compute="_compute_dashboard_info")
    environment_label = fields.Char(string="Ambiente", compute="_compute_dashboard_info")
    kpi_target = fields.Float(compute="_compute_kpi")
    kpi_orders_rate = fields.Float(string="KPI Pedidos", compute="_compute_kpi")
    kpi_orders_calls = fields.Integer(compute="_compute_kpi")
    kpi_orders_errors = fields.Integer(compute="_compute_kpi")
    kpi_offers_rate = fields.Float(string="KPI Ofertas", compute="_compute_kpi")
    kpi_offers_calls = fields.Integer(compute="_compute_kpi")
    kpi_offers_errors = fields.Integer(compute="_compute_kpi")
    kpi_invoices_rate = fields.Float(string="KPI Facturas", compute="_compute_kpi")
    kpi_invoices_calls = fields.Integer(compute="_compute_kpi")
    kpi_invoices_errors = fields.Integer(compute="_compute_kpi")
    log_error_month_count = fields.Integer(compute="_compute_kpi")

    def _compute_dashboard_info(self):
        for channel in self:
            channel.is_configured = channel._adapter_is_configured()
            channel.environment_label = channel._adapter_environment_label()

    def _compute_kpi(self):
        """Share of calls without error in the current month, per integration.
        Marketplace faults (HTTP 504) are kept in the log but left out here."""
        groups = self.env["mkt.log"].sudo()._read_group(
            [
                ("channel_id", "in", self.ids),
                ("create_date", ">=", self._kpi_month_start()),
                ("marketplace_fault", "=", False),
            ],
            ["channel_id", "integration", "ok"],
            ["__count"],
        )
        counts = {}
        for channel, integration, ok, count in groups:
            calls, errors = counts.get((channel.id, integration), (0, 0))
            counts[(channel.id, integration)] = (calls + count, errors + (0 if ok else count))
        for channel in self:
            channel.kpi_target = KPI_TARGET
            month_errors = 0
            for integration in KPI_INTEGRATIONS:
                calls, errors = counts.get((channel.id, integration), (0, 0))
                channel[f"kpi_{integration}_calls"] = calls
                channel[f"kpi_{integration}_errors"] = errors
                channel[f"kpi_{integration}_rate"] = 100.0 * (calls - errors) / calls if calls else 0.0
                month_errors += errors
            channel.log_error_month_count = month_errors

    @api.model
    def _kpi_month_start(self):
        return fields.Datetime.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    def _kpi_after_error(self, integration):
        """KPI of the month if the next call of ``integration`` failed."""
        self.ensure_one()
        calls = self[f"kpi_{integration}_calls"] + 1
        errors = self[f"kpi_{integration}_errors"] + 1
        return 100.0 * (calls - errors) / calls

    def _compute_order_counts(self):
        groups = self.env["mkt.order"]._read_group(
            [("channel_id", "in", self.ids)], ["channel_id", "state"], ["__count"]
        )
        counts = {(channel.id, state): count for channel, state, count in groups}
        for channel in self:
            channel.order_new_count = counts.get((channel.id, "new"), 0)
            channel.order_error_count = counts.get((channel.id, "error"), 0)
            channel.order_done_count = counts.get((channel.id, "done"), 0)
        groups = self.env["mkt.order"]._read_group(
            [("channel_id", "in", self.ids), ("to_accept", "=", True)], ["channel_id"], ["__count"]
        )
        to_accept = {channel.id: count for channel, count in groups}
        for channel in self:
            channel.order_to_accept_count = to_accept.get(channel.id, 0)

    # ------------------------------------------------------------------
    # Adapter contract
    # ------------------------------------------------------------------
    def _adapter_fetch_orders(self, date_from, date_to):
        """Return the raw marketplace orders updated between both dates."""
        raise UserError(self.env._("El marketplace %s no sabe importar pedidos.", self.backend))

    def _adapter_normalize_order(self, raw):
        """Translate a raw order into the hub format::

            {
                "external_id": str, "name": str, "date": datetime, "state": str,
                "currency": "MXN", "amount_total": float,
                "importable": bool,          # False: store it but never create a sale
                "to_accept": bool,           # waiting for the seller to accept it
                "skip_reason": str | False,
                "customer": {"external_id", "name", "email", "phone", "street",
                             "street2", "zip", "city", "state", "country_code"},
                "lines": [{"external_id", "sku", "name", "quantity", "price_unit"}],
            }
        """
        raise UserError(self.env._("El marketplace %s no sabe leer pedidos.", self.backend))

    def _adapter_send_packages(self, order):
        """Send the parcels (``order.package_ids``) to the marketplace; raise on failure."""
        raise UserError(self.env._("El marketplace %s no recibe datos de paquetes.", self.backend))

    def _adapter_fetch_documents(self, order):
        """Return the documents the marketplace has for ``order`` as
        [{"code", "name", "label"}]."""
        raise UserError(self.env._("El marketplace %s no informa documentos.", self.backend))

    def _adapter_label_codes(self):
        """Document codes that are shipping labels."""
        return ()

    def _adapter_fetch_labels(self, order, documents):
        """Download the label ``documents`` of ``order`` as [(filename, bytes, mimetype)]."""
        raise UserError(self.env._("El marketplace %s no entrega guías.", self.backend))

    def _adapter_accept_order(self, order):
        """Accept every line of ``order`` in the marketplace; raise on failure."""
        raise UserError(self.env._("El marketplace %s no sabe aceptar pedidos.", self.backend))

    def _adapter_normalize_invoice_request(self, raw):
        """Translate a raw invoice request (the buyer asks for a CFDI) into::

            {
                "external_id": str, "order_ref": str,  # order external_id
                "status": "requested" | "correction" | "sent" | "cancelled" | "other",
                "mkt_status": str,                     # as the marketplace says it
                "requested_at": datetime, "deadline_at": datetime,
                "response_state": str, "person_type": str,
                "vat": str, "name": str, "zip": str, "email": str,
                "fiscal_regime": str, "cfdi_use": str,  # SAT codes
                "payment_method": str, "payment_form": str,
            }
        """
        raise UserError(self.env._("El marketplace %s no sabe leer solicitudes de factura.", self.backend))

    def _adapter_fetch_invoice_requests(self, order_ref=False):
        """Return the raw invoice requests of ``order_ref`` (any status) or,
        without it, the ones waiting for an answer."""
        raise UserError(self.env._("El marketplace %s no informa solicitudes de factura.", self.backend))

    def _adapter_send_invoice(self, order_ref, pdf, xml):
        """Answer the invoice request of ``order_ref`` with the CFDI files,
        each one ``(filename, bytes)``; raise on failure."""
        raise UserError(self.env._("El marketplace %s no recibe facturas.", self.backend))

    def _adapter_test_connection(self):
        raise UserError(self.env._("El marketplace %s no tiene prueba de conexión.", self.backend))

    def _adapter_is_configured(self):
        """True when the channel has what it needs to call the marketplace."""
        return False

    def _adapter_environment_label(self):
        return False

    def _adapter_log_integration(self, operation):
        """Integration ("orders", "offers", "invoices" or "other") of a logged call."""
        return "other"

    def _adapter_operation_api(self, operation):
        """Marketplace API code used by an operation of the operations wizard."""
        return False

    def _adapter_sale_step(self, mkt_state):
        """What the marketplace state means for the Odoo sale: "confirm",
        "deliver", "cancel" or False (nothing to do)."""
        return False

    def _adapter_order_checks(self, order, operation):
        """Marketplace rules checked on the saved order data before an order
        operation of the wizard: [(level, message)]."""
        return []

    def _adapter_operation_checks(self, operation):
        """Extra checks before running ``operation`` in the operations wizard:
        [(level, message)], level "ok", "block", "warning" or "info"."""
        return []

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------
    def action_test_connection(self):
        self.ensure_one()
        message = self._adapter_test_connection()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"title": self.name, "message": message, "type": "success"},
        }

    def action_import_orders(self):
        for channel in self:
            channel._import_orders()
        return self.action_view_orders()

    def action_process_orders(self):
        self.order_ids.filtered(lambda o: o.state in ("new", "error")).action_process()
        return self.action_view_orders()

    def action_view_orders(self):
        action = self.env["ir.actions.act_window"]._for_xml_id("mkt_hub.action_mkt_order")
        action["domain"] = [("channel_id", "in", self.ids)]
        action["context"] = {"default_channel_id": self[:1].id}
        return action

    def action_view_orders_to_accept(self):
        action = self.action_view_orders()
        action["context"] = dict(action["context"], search_default_to_accept=1)
        return action

    def action_view_orders_error(self):
        action = self.action_view_orders()
        action["context"] = dict(action["context"], search_default_error=1)
        return action

    def action_open_operations(self):
        """Operations wizard, optionally with an operation already chosen."""
        self.ensure_one()
        action = self.env["ir.actions.act_window"]._for_xml_id("mkt_hub.action_mkt_operation_wizard")
        action["context"] = {
            "default_channel_id": self.id,
            "default_operation": self.env.context.get("mkt_operation") or False,
        }
        return action

    def action_view_log(self):
        action = self.env["ir.actions.act_window"]._for_xml_id("mkt_hub.action_mkt_log")
        action["domain"] = [("channel_id", "in", self.ids)]
        context = {"search_default_this_month": 1}
        if self.env.context.get("mkt_log_errors"):
            context["search_default_failed"] = 1
        if self.env.context.get("mkt_log_integration"):
            context[f"search_default_{self.env.context['mkt_log_integration']}"] = 1
        action["context"] = context
        return action

    def _import_orders(self):
        self.ensure_one()
        date_to = fields.Datetime.now()
        if self.last_import_date:
            date_from = self.last_import_date - IMPORT_OVERLAP
        else:
            date_from = self.import_from or date_to - timedelta(days=3)
        raws = self._adapter_fetch_orders(date_from, date_to)
        orders = self.env["mkt.order"]
        for raw in raws:
            orders |= self.env["mkt.order"]._upsert_from_raw(self, raw)
        self.last_import_date = date_to
        orders.filtered(lambda o: o.state == "new").action_process()
        if self.sync_sale_state:
            orders._sync_sale_from_state()
        _logger.info("Canal %s: %s pedidos leídos (%s → %s)", self.name, len(raws), date_from, date_to)
        return orders

    @api.model
    def _cron_import_orders(self):
        for channel in self.search([("auto_import", "=", True)]):
            try:
                with self.env.cr.savepoint():
                    channel._import_orders()
            except Exception:
                _logger.exception("Canal %s: falló la importación de pedidos", channel.name)
            # Keep each channel's progress even if a later one fails.
            self.env.cr.commit()
