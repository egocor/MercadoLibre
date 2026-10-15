from markupsafe import Markup, escape

from odoo import api, fields, models
from odoo.exceptions import UserError

from ..models.mkt_log import INTEGRATIONS

# Every operation the wizard can run: the channel method behind it and
# whether it calls the marketplace. Adapters name the API it uses.
OPERATIONS = {
    "test_connection": ("action_test_connection", True),
    "import_orders": ("action_import_orders", True),
    "process_orders": ("action_process_orders", False),
    "prepare_offers": ("action_prepare_offers", False),
    "review_offers": ("action_review_offers", False),
    "push_offers": ("action_push_offers", True),
    "check_offer_imports": ("action_check_offer_imports", True),
    "fetch_offer_reports": ("action_fetch_offer_reports", True),
    "reconcile_offers": ("action_reconcile_offers", True),
    "send_packages": ("action_send_packages", True),
    "accept_order": ("action_accept", True),
    "fetch_documents": ("action_fetch_documents", True),
    "fetch_labels": ("action_fetch_labels", True),
}
# Operations on one order: the method is on mkt.order, not on the channel.
ORDER_OPERATIONS = ("send_packages", "accept_order", "fetch_documents", "fetch_labels")

LEVEL_ICONS = {"ok": "✅", "block": "❌", "info": "ℹ️", "warning": "⚠️"}


class MktOperationWizard(models.TransientModel):
    """Run one marketplace operation after showing what it will call and
    checking it can succeed: every failed call counts against the KPI."""

    _name = "mkt.operation.wizard"
    _description = "Operaciones de marketplace"

    channel_id = fields.Many2one(
        "mkt.channel", string="Canal", required=True, domain=[("active", "=", True)],
        default=lambda self: self._default_channel(),
    )
    operation = fields.Selection(
        [
            ("test_connection", "Probar conexión"),
            ("import_orders", "Importar pedidos"),
            ("process_orders", "Reprocesar pedidos pendientes"),
            ("prepare_offers", "Preparar ofertas"),
            ("review_offers", "Revisar ofertas"),
            ("push_offers", "Enviar cambios de ofertas"),
            ("check_offer_imports", "Revisar estatus de envíos de ofertas"),
            ("fetch_offer_reports", "Consultar reportes de errores de ofertas"),
            ("reconcile_offers", "Conciliar ofertas"),
            ("send_packages", "Pedido: enviar paquetes"),
            ("accept_order", "Pedido: aceptar"),
            ("fetch_documents", "Pedido: consultar documentos"),
            ("fetch_labels", "Pedido: descargar guías"),
        ],
        string="Operación",
        required=True,
    )
    order_id = fields.Many2one(
        "mkt.order", string="Pedido", domain="[('channel_id', '=', channel_id)]",
    )
    is_order_operation = fields.Boolean(compute="_compute_preview")
    calls_api = fields.Boolean(string="Llama al marketplace", compute="_compute_preview")
    api_code = fields.Char(string="API", compute="_compute_preview")
    integration = fields.Selection(INTEGRATIONS, string="Integración", compute="_compute_preview")
    estimate = fields.Char(string="Llamadas", compute="_compute_preview")
    description = fields.Text(string="Qué hace", compute="_compute_preview")
    checks_html = fields.Html(string="Candados", compute="_compute_preview", sanitize=False)
    blocked = fields.Boolean(compute="_compute_preview")
    authorize = fields.Boolean(
        string="Autorizo esta llamada al marketplace",
        help="Cada llamada cuenta para el KPI del marketplace.",
    )

    @api.model
    def _default_channel(self):
        channels = self.env["mkt.channel"].search([], limit=2)
        return channels if len(channels) == 1 else False

    @api.depends("channel_id", "operation", "order_id")
    def _compute_preview(self):
        for wizard in self:
            channel, operation = wizard.channel_id, wizard.operation
            wizard.is_order_operation = operation in ORDER_OPERATIONS
            if not channel or not operation:
                wizard.update({
                    "calls_api": False, "api_code": False, "integration": False, "estimate": False,
                    "description": False, "checks_html": False, "blocked": True,
                })
                continue
            calls_api = wizard._operation_spec()[1]
            api_code = channel._adapter_operation_api(operation) if calls_api else False
            checks = wizard._checks()
            wizard.update({
                "calls_api": calls_api,
                "api_code": api_code,
                "integration": channel._adapter_log_integration(api_code) if api_code else False,
                "estimate": wizard._operation_estimate(),
                "description": wizard._operation_description(),
                "checks_html": Markup("<br/>").join(
                    Markup("%s %s") % (LEVEL_ICONS[level], escape(message)) for level, message in checks
                ),
                "blocked": any(level == "block" for level, _message in checks),
            })

    def _operation_spec(self):
        """(method, calls_api) of the chosen operation. Modules adding
        operations extend this."""
        return OPERATIONS[self.operation]

    def _operation_target(self):
        """Record whose method runs the operation."""
        return self.order_id if self.operation in ORDER_OPERATIONS else self.channel_id

    def _record_checks(self):
        """Checks on the record the operation works on (order, invoice
        request...): [(level, message)]."""
        if self.operation not in ORDER_OPERATIONS:
            return []
        if not self.order_id:
            return [("block", self.env._("Elige el pedido."))]
        return self.order_id._operation_checks(self.operation)

    def _operation_description(self):
        channel = self.channel_id
        env_ = self.env
        return {
            "test_connection": env_._("Pide un pedido al marketplace para comprobar la URL, la API Key y la tienda."),
            "import_orders": env_._(
                "Trae los pedidos actualizados desde %s y crea los pedidos de venta que correspondan.",
                channel.last_import_date or channel.import_from or "-",
            ),
            "process_orders": env_._("Vuelve a intentar crear los pedidos de venta pendientes o con error. Solo en Odoo."),
            "prepare_offers": env_._("Crea una oferta sin publicar por cada variante vendible. Solo en Odoo."),
            "review_offers": env_._("Cuenta qué se mandaría y marca los problemas. Solo en Odoo."),
            "push_offers": env_._(
                "Manda un archivo con las ofertas nuevas y otro por cada tipo de cambio. "
                "Las ofertas con problema no se mandan."
            ),
            "check_offer_imports": env_._("Pregunta al marketplace cómo terminó cada envío de ofertas pendiente."),
            "fetch_offer_reports": env_._("Descarga el reporte de errores de los envíos que lo tienen."),
            "reconcile_offers": env_._("Trae todas las ofertas publicadas en el marketplace y las compara con Odoo."),
            "send_packages": env_._(
                "Revisa el estado del pedido en el marketplace y, si sigue por aceptar, manda el número de "
                "guías, las medidas, el peso y el valor declarado de sus paquetes."
            ),
            "accept_order": env_._(
                "Revisa el estado del pedido en el marketplace y, si sigue por aceptar, acepta todas sus "
                "líneas y confirma el pedido de venta."
            ),
            "fetch_documents": env_._(
                "Revisa en el marketplace si la guía ya se generó y, solo entonces, pregunta qué documentos tiene."
            ),
            "fetch_labels": env_._("Descarga las guías encontradas y las adjunta al pedido y a la entrega."),
        }[self.operation]

    def _operation_estimate(self):
        channel = self.channel_id
        env_ = self.env
        return {
            "test_connection": env_._("1"),
            "import_orders": env_._("1 por cada 100 pedidos"),
            "process_orders": env_._("Ninguna"),
            "prepare_offers": env_._("Ninguna"),
            "review_offers": env_._("Ninguna"),
            "push_offers": env_._("1 por archivo"),
            "check_offer_imports": str(channel.offer_import_pending_count),
            "fetch_offer_reports": str(channel.offer_import_report_count),
            "reconcile_offers": env_._("1 por cada 100 ofertas"),
            "send_packages": env_._("2 (consulta + envío)"),
            "accept_order": env_._("2 (consulta + aceptación)"),
            "fetch_documents": env_._("2 (consulta + documentos); 1 si la guía aún no existe"),
            "fetch_labels": str(len({doc["code"] for doc in self.order_id._label_documents()}))
            if self.order_id else "-",
        }[self.operation]

    def _checks(self):
        """[(level, message)] with level "ok", "block", "warning" or "info"."""
        self.ensure_one()
        channel, operation = self.channel_id, self.operation
        env_ = self.env
        checks = []
        calls_api = self._operation_spec()[1]
        if not calls_api:
            checks.append(("ok", env_._("No llama al marketplace: no cuenta para el KPI.")))
        else:
            if channel.is_configured:
                checks.append(("ok", env_._("Conexión capturada (%s).", channel.environment_label or channel.name)))
            else:
                checks.append(("block", env_._("Falta capturar la conexión del canal.")))
        if operation == "process_orders":
            pending = channel.order_new_count + channel.order_error_count
            checks.append(("ok" if pending else "block",
                           env_._("Pedidos pendientes o con error: %s.", pending)))
        elif operation == "push_offers":
            to_send = len(channel.offer_ids.filtered(lambda o: o.offer_active and not o.offer_import_id))
            checks.append(("ok" if to_send else "block", env_._("Ofertas activas sin envío en proceso: %s.", to_send)))
            budget = channel._offer_line_budget()
            if budget is not None:
                lines, minutes = channel._adapter_offer_rate_limit()
                checks.append(("ok" if budget else "block", env_._(
                    "Límite del marketplace: quedan %(left)s de %(lines)s líneas en los últimos %(minutes)s minutos.",
                    left=budget, lines=lines, minutes=minutes,
                )))
            checks.append(("info", env_._("Usa antes \"Revisar ofertas\" para ver cuántas van y cuáles tienen problema.")))
        elif operation == "check_offer_imports":
            count = channel.offer_import_pending_count
            checks.append(("ok" if count else "block", env_._("Envíos esperando estatus: %s.", count)))
        elif operation == "fetch_offer_reports":
            count = channel.offer_import_report_count
            checks.append(("ok" if count else "block", env_._("Envíos con reporte de errores por consultar: %s.", count)))
        checks += self._record_checks()
        checks += channel._adapter_operation_checks(operation)
        if calls_api:
            api_code = channel._adapter_operation_api(operation)
            integration = channel._adapter_log_integration(api_code or "")
            if integration in ("orders", "offers", "invoices"):
                label = dict(INTEGRATIONS)[integration]
                calls = channel[f"kpi_{integration}_calls"]
                rate = channel[f"kpi_{integration}_rate"]
                after = channel._kpi_after_error(integration)
                current = env_._("%(rate).1f %% en %(calls)s llamadas", rate=rate, calls=calls) if calls else env_._("sin llamadas")
                level = "warning" if after < channel.kpi_target else "info"
                checks.append((level, env_._(
                    "KPI %(label)s este mes: %(current)s. Si esta llamada fallara quedaría en %(after).1f %% "
                    "(meta %(target).0f %%).",
                    label=label, current=current, after=after, target=channel.kpi_target,
                )))
        return checks

    def action_run(self):
        self.ensure_one()
        checks = self._checks()
        blocks = [message for level, message in checks if level == "block"]
        if blocks:
            raise UserError(self.env._("No se ejecutó. Candados:\n%s", "\n".join(blocks)))
        method, calls_api = self._operation_spec()
        if calls_api and not self.authorize:
            raise UserError(self.env._("Marca \"Autorizo esta llamada al marketplace\" para continuar."))
        target = self._operation_target()
        result = getattr(target.with_context(mkt_operation=False), method)()
        if not isinstance(result, dict):
            result = {"type": "ir.actions.act_window_close"}
        elif result.get("tag") == "display_notification":
            result["params"]["next"] = {"type": "ir.actions.act_window_close"}
        return result
