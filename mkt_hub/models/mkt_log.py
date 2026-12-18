import json

from odoo import api, fields, models

# Marketplaces measure the KPI "por cada tipo de integración".
INTEGRATIONS = [
    ("orders", "Pedidos"),
    ("offers", "Ofertas"),
    ("invoices", "Facturas"),
    ("other", "Otra"),
]

# HTTP codes that mean the marketplace itself failed (its gateway did not
# answer in time). The call stays in the log as evidence, but it is not the
# seller's error, so it does not count in the KPI.
MARKETPLACE_FAULT_CODES = (504,)


class MktLog(models.Model):
    """One row per API call. Marketplaces measure the seller by the share of
    calls without error, so this is also the source for that KPI."""

    _name = "mkt.log"
    _description = "Bitácora de llamadas a marketplace"
    _order = "id desc"

    channel_id = fields.Many2one("mkt.channel", ondelete="cascade", index=True)
    operation = fields.Char(string="Operación", index=True)
    method = fields.Char(string="Método")
    url = fields.Char(string="URL")
    status_code = fields.Integer(string="Código HTTP")
    ok = fields.Boolean(string="Correcta", index=True)
    marketplace_fault = fields.Boolean(
        string="Falla del marketplace", compute="_compute_marketplace_fault", store=True, index=True,
        help="El marketplace no respondió (HTTP 504). Se guarda como evidencia por si hay "
        "reclamo o penalización, pero no cuenta en nuestro KPI.",
    )
    duration_ms = fields.Integer(string="Duración (ms)")
    message = fields.Text(string="Detalle")
    # QA evidence asks for the request and the response of every API: kept
    # here as sent and received, with the API key replaced by {{APIKEY}}.
    request_headers = fields.Text(string="Headers enviados")
    request_body = fields.Text(string="Body enviado")
    response_body = fields.Text(string="Respuesta")
    curl = fields.Text(string="cURL", compute="_compute_curl")
    integration = fields.Selection(
        INTEGRATIONS, string="Integración", compute="_compute_integration", store=True, index=True
    )
    ok_rate = fields.Float(
        string="% sin error", compute="_compute_ok_rate", store=True, aggregator="avg",
        help="100 si la llamada fue correcta, 0 si no. Su promedio es el KPI.",
    )
    call_count = fields.Integer(string="Llamadas", compute="_compute_ok_rate", store=True, aggregator="sum")
    error_count = fields.Integer(string="Con error", compute="_compute_ok_rate", store=True, aggregator="sum")

    @api.depends("operation", "channel_id.backend")
    def _compute_integration(self):
        for log in self:
            log.integration = log.channel_id._adapter_log_integration(log.operation or "")

    @api.depends("ok", "status_code")
    def _compute_marketplace_fault(self):
        for log in self:
            log.marketplace_fault = not log.ok and log.status_code in MARKETPLACE_FAULT_CODES

    @api.depends("ok", "marketplace_fault")
    def _compute_ok_rate(self):
        for log in self:
            log.ok_rate = 100.0 if log.ok else 0.0
            # A marketplace fault is evidence only: it is not a call of ours in the KPI.
            log.call_count = 0 if log.marketplace_fault else 1
            log.error_count = 0 if log.ok or log.marketplace_fault else 1

    @api.depends("method", "url", "request_headers", "request_body")
    def _compute_curl(self):
        for log in self:
            if not log.url:
                log.curl = False
                continue
            parts = [f'curl -X {log.method or "GET"} "{log.url}"']
            headers = json.loads(log.request_headers or "{}")
            parts += [f'-H "{key}: {value}"' for key, value in headers.items()]
            body = log.request_body or ""
            if body.startswith(("{", "[")):
                parts.append("-d '%s'" % json.dumps(json.loads(body), ensure_ascii=False))
            elif body:
                # multipart lines "key=value" or "key=@file (type, size)"
                parts += [f'-F "{line.split(" (")[0]}"' for line in body.splitlines()]
            log.curl = " \\\n  ".join(parts)

    @api.model
    def _record(self, channel, **vals):
        """Log in its own transaction: a failed call usually ends in a
        rollback, and those are exactly the calls the KPI must count."""
        vals = dict(vals, channel_id=channel.id)
        with self.env.registry.cursor() as cr:
            env = self.env(cr=cr, su=True)
            # A channel created in the current, uncommitted transaction is
            # not visible from the new cursor: log in the current one then.
            if env["mkt.channel"].browse(channel.id).exists():
                env["mkt.log"].create(vals)
                return
        self.sudo().create(vals)
