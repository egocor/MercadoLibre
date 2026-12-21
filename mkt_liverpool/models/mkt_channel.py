import csv
import io
import json
import logging
import mimetypes
import time
import zipfile
from datetime import timezone
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

import requests
from dateutil import parser as dateparser
from lxml import etree

from odoo import api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

LIVERPOOL_URLS = {
    "qa": "https://qat-api.liverpool.com.mx/api",
    # Liverpool hands over the production URL together with the production
    # API key once the QA evidence is approved; it is captured by hand.
    "prod": False,
}
# Liverpool answers 406 to "Accept: application/json" on these endpoints.
ACCEPT_PRIVATE_V1 = "application/vnd.private.api.v1+json"
PAGE_SIZE = 100  # maximum allowed by EUREM-11
# Longest response kept in the log (QA evidence); a full EUREM-11 page fits.
LOG_TEXT_LIMIT = 200000
# EUREM-73 label codes: "Etiqueta de Envío", "Etiqueta Click and Collect"
# and "Etiqueta Plan". EUREM-72 tells which ones an order has.
LABEL_DOCUMENT_CODES = ("Guia", "LABEL_CC", "LABEL_PLAN")

# "tipo-articulo" of an order line: QA sends the label ("Soft Line"),
# production sends the code ("MKPSL"; Big Ticket is "MKPBT"), confirmed by
# the seller on 2026-11-13. Only Softline can be sent and accepted here.
SOFT_LINE_KINDS = ("Soft Line", "MKPSL")
# Softline parcel limits from the orders manual (EUREM-31).
PACKAGE_LIMITS = {"weight": 35, "height": 100, "length": 120, "width": 100}
# Minimum box not written in the manuals: Liverpool's EUOFER-03 report refused
# offers with "Alto debe ser mayor o igual a 7 cm." (2026-12-05 and 2026-12-07).
PACKAGE_MINIMUMS = {"height": (7, "Alto")}
# EUREM-11 "shipping_tracking_state" once the label exists (manual, Consulta
# de pedidos): before that EUREM-72 has no label to list.
LABEL_READY_STATES = ("GENERATED", "DOWNLOADED")
# Label document code per shipping type (manual, Descarga de documentos).
LABEL_CODE_BY_SHIPPING = {"Home": "Guia", "clickcollect": "LABEL_CC"}

# Offers manual (AO V2.0): characters refused in the fields, rate limit and
# how the hub keys map to the columns of the import file.
OFFER_FORBIDDEN_CHARS = set("@ \n\r,.;'\"^|°¬-")
OFFER_RATE_LIMIT = (6000, 15)  # lines every 15 minutes
OFFER_PAGE_SIZE = 100
# Column order of the manual's CSV example.
OFFER_COLUMNS = {
    "sku": "sku",
    "product_ref": "product-id",
    "price": "price",
    "quantity": "quantity",
    "leadtime": "leadtime-2",
    "max_price": "max-price",
    "min_price": "min-price",
    "height": "height",
    "length": "length",
    "width": "width",
    "weight": "weight",
    "start_date": "available-start-date",
    "end_date": "available-end-date",
}
# Offers manual: "dd/MM/yyyy HH:mm". The manual does not name a time zone;
# agreed with the user (2026-11-10) to send Mexico City time.
OFFER_DATE_FORMAT = "%d/%m/%Y %H:%M"
OFFER_DATE_TZ = "America/Mexico_City"
OFFER_WHOLE_KEYS = ("price", "min_price", "max_price", "quantity", "leadtime",
                    "height", "length", "width", "weight")
OFFER_STATE_NEW = "11"
# The only EUOFER-02 status the manual shows. Anything else is kept as
# "sent" with the status on screen: nothing is assumed about it.
OFFER_STATUS_DONE = "SUCCESS"
OFFER_STATUS_FAILED = "FAILED"

# EUFAC-04 answers in English (Facturas manual V2.0, "Consulta de facturas").
INVOICE_STATUS = {
    "REQUESTED": "requested",
    "CORRECTION": "correction",
    "SENT": "sent",
    "CANCELLED": "cancelled",
}

# EUFAC-04 filter "status" takes the Spanish names (manual V2.0); the ones
# that still wait for the seller's answer.
INVOICE_OPEN_FILTER = "Solicitada,Correccion"
INVOICE_PAGE_SIZE = 100

# API used by each operation of the operations wizard.
OPERATION_APIS = {
    "test_connection": "EUREM-11",
    "import_orders": "EUREM-11",
    "push_offers": "EUOFER-01",
    "check_offer_imports": "EUOFER-02",
    "fetch_offer_reports": "EUOFER-03",
    "reconcile_offers": "EUOFER-21",
    "send_packages": "EUREM-31",
    "accept_order": "EUREM-21",
    "fetch_documents": "EUREM-72",
    "fetch_labels": "EUREM-73",
    "fetch_invoice_requests": "EUFAC-04",
    "send_invoice": "EUFAC-03",
}
# The manuals' annex measures the KPI "por cada tipo de integración": the
# prefix of the API code tells which one a call belongs to.
INTEGRATION_PREFIXES = (("EUREM", "orders"), ("EUOFER", "offers"), ("EUFAC", "invoices"))

# States in which the seller still has something to do with the order.
IMPORTABLE_STATES = {"WAITING_ACCEPTANCE", "SHIPPING", "SHIPPED", "TO_COLLECT", "RECEIVED"}

# What each order state means for the Odoo sale (see mkt.order._sync_sale_from_state).
SALE_STEP_BY_STATE = {
    "SHIPPING": "confirm",      # accepted, the seller has to ship it
    "SHIPPED": "deliver",       # the parcel left
    "TO_COLLECT": "deliver",
    "RECEIVED": "deliver",
    "CLOSED": "deliver",
    "CANCELED": "cancel",
    "REFUSED": "cancel",
    "REFUNDED": "cancel",
}


class MktChannel(models.Model):
    _inherit = "mkt.channel"

    backend = fields.Selection(
        selection_add=[("liverpool", "Liverpool")],
        ondelete={"liverpool": "cascade"},
    )
    lv_environment = fields.Selection(
        [("qa", "Pruebas (QA)"), ("prod", "Producción")],
        string="Ambiente Liverpool",
        default="qa",
    )
    lv_base_url = fields.Char(
        string="URL de la API",
        compute="_compute_lv_base_url",
        store=True,
        readonly=False,
    )
    lv_api_key = fields.Char(string="API Key", groups="base.group_system", copy=False)
    lv_shop_id = fields.Char(string="Id de tienda (shop_id)")
    lv_offer_format = fields.Selection(
        [("csv", "CSV"), ("xml", "XML")],
        string="Formato del archivo de ofertas",
        default="csv",
        help="El manual de ofertas acepta los dos; el plan de trabajo entregado a Liverpool dice CSV.",
    )

    @api.depends("lv_environment")
    def _compute_lv_base_url(self):
        for channel in self:
            channel.lv_base_url = LIVERPOOL_URLS.get(channel.lv_environment or "qa")

    # ------------------------------------------------------------------
    # HTTP
    # ------------------------------------------------------------------
    def _lv_request(self, method, path, operation, params=None, accept=None, **kwargs):
        self.ensure_one()
        api_key = self.sudo().lv_api_key
        if not api_key or not self.lv_shop_id or not self.lv_base_url:
            raise UserError(self.env._("Captura la URL, la API Key y el id de tienda de Liverpool."))
        url = f"{self.lv_base_url.rstrip('/')}/{path.lstrip('/')}"
        headers = {"apikey": api_key}
        if accept:
            headers["Accept"] = accept
        started = time.monotonic()
        status, message, response_body = 0, False, False
        try:
            response = requests.request(method, url, params=params, headers=headers, timeout=60, **kwargs)
            status = response.status_code
            if not response.ok:
                message = response.text[:2000]
            response_body = self._lv_log_response(response)
            return response
        except requests.RequestException as e:
            message = str(e)
            raise UserError(self.env._("Liverpool no respondió: %s", e)) from e
        finally:
            self.env["mkt.log"]._record(
                self,
                operation=operation,
                method=method,
                url=requests.Request(method, url, params=params).prepare().url,
                status_code=status,
                ok=200 <= status < 300,
                duration_ms=int((time.monotonic() - started) * 1000),
                message=message,
                request_headers=json.dumps(self._lv_log_headers(headers, kwargs), indent=2),
                request_body=self._lv_log_body(kwargs),
                response_body=response_body,
            )

    @staticmethod
    def _lv_log_headers(headers, kwargs):
        logged = {key: ("{{APIKEY}}" if key.lower() == "apikey" else value) for key, value in headers.items()}
        if "json" in kwargs:
            logged["Content-Type"] = "application/json"
        return logged

    def _lv_log_body(self, kwargs):
        if kwargs.get("json") is not None:
            return json.dumps(kwargs["json"], indent=2, ensure_ascii=False)
        lines = [f"{key}={value}" for key, value in (kwargs.get("data") or {}).items()]
        for key, (filename, content, mimetype) in (kwargs.get("files") or {}).items():
            lines.append(f"{key}=@{filename} ({mimetype}, {len(content)} bytes)")
        return "\n".join(lines) or False

    def _lv_log_response(self, response):
        content_type = response.headers.get("Content-Type") or ""
        if "json" in content_type or content_type.startswith("text/"):
            try:
                text = json.dumps(response.json(), indent=2, ensure_ascii=False)
            except ValueError:
                text = response.text
            if len(text) > LOG_TEXT_LIMIT:
                text = text[: LOG_TEXT_LIMIT] + "\n… (recortado)"
            return text or False
        if not response.content:
            return False
        return self.env._("[archivo %(type)s, %(size)s bytes]", type=content_type or "-", size=len(response.content))

    def _lv_json(self, response):
        if not response.ok:
            raise UserError(
                self.env._("Liverpool devolvió %(code)s: %(body)s", code=response.status_code, body=response.text[:500])
            )
        return response.json()

    @staticmethod
    def _lv_date(value):
        return value.strftime("%Y-%m-%dT%H:%M:%SZ")

    # ------------------------------------------------------------------
    # Dashboard and operations wizard
    # ------------------------------------------------------------------
    def _adapter_is_configured(self):
        if self.backend != "liverpool":
            return super()._adapter_is_configured()
        return bool(self.sudo().lv_api_key and self.lv_shop_id and self.lv_base_url)

    def _adapter_environment_label(self):
        if self.backend != "liverpool":
            return super()._adapter_environment_label()
        environment = dict(self._fields["lv_environment"].selection).get(self.lv_environment, "")
        return self.env._("Liverpool %(env)s · tienda %(shop)s", env=environment, shop=self.lv_shop_id or "-")

    def _adapter_log_integration(self, operation):
        if self.backend != "liverpool":
            return super()._adapter_log_integration(operation)
        code = (operation or "").upper()
        return next((integration for prefix, integration in INTEGRATION_PREFIXES if code.startswith(prefix)), "other")

    def _adapter_operation_api(self, operation):
        if self.backend != "liverpool":
            return super()._adapter_operation_api(operation)
        return OPERATION_APIS.get(operation, False)

    def _adapter_operation_checks(self, operation):
        checks = super()._adapter_operation_checks(operation)
        if self.backend != "liverpool" or operation not in OPERATION_APIS:
            return checks
        if self.lv_environment == "prod":
            checks.append(("warning", self.env._("Ambiente de PRODUCCIÓN de Liverpool.")))
        return checks

    # ------------------------------------------------------------------
    # Adapter
    # ------------------------------------------------------------------
    def _adapter_test_connection(self):
        if self.backend != "liverpool":
            return super()._adapter_test_connection()
        data = self._lv_json(
            self._lv_request(
                "GET",
                "ordermanagement/orders",
                "EUREM-11 prueba de conexión",
                params={"shop_id": self.lv_shop_id, "max": 1},
                accept=ACCEPT_PRIVATE_V1,
            )
        )
        return self.env._("Conexión correcta. La tienda tiene %s pedidos.", data.get("total_count", 0))

    def _lv_get_order(self, commercial_id):
        data = self._lv_json(
            self._lv_request(
                "GET",
                "ordermanagement/orders",
                "EUREM-11 consulta de un pedido",
                params={"shop_id": self.lv_shop_id, "commercial_ids": commercial_id},
                accept=ACCEPT_PRIVATE_V1,
            )
        )
        orders = [o for o in data.get("orders") or [] if o.get("commercial_id") == commercial_id]
        if len(orders) != 1:
            raise UserError(self.env._("Liverpool no devolvió el pedido %s.", commercial_id))
        return orders[0]

    @staticmethod
    def _lv_line_field(line, code):
        return next((f.get("value") for f in line.get("order_line_additional_fields") or [] if f.get("code") == code), None)

    def _lv_order_problems(self, raw):
        """Manual rules for EUREM-31 and EUREM-21, on an EUREM-11 order:
        only WAITING_ACCEPTANCE, never Fulfillment, and Big Ticket needs
        bultos/peso con empaque/modelo, which this connector does not send."""
        env_ = self.env
        problems = []
        if raw.get("order_state") != "WAITING_ACCEPTANCE":
            problems.append(env_._("El pedido está en %s, no en WAITING_ACCEPTANCE.", raw.get("order_state")))
        center = ((raw.get("fulfillment") or {}).get("center") or {}).get("code")
        if center != "DEFAULT":
            problems.append(env_._("Pedido Fulfillment (centro %s): no se acepta.", center))
        lines = raw.get("order_lines") or []
        if not lines:
            problems.append(env_._("El pedido no trae líneas."))
        for line in lines:
            if line.get("order_line_state") != "WAITING_ACCEPTANCE":
                problems.append(env_._(
                    "La línea %(line)s está en %(state)s.", line=line.get("order_line_id"), state=line.get("order_line_state")
                ))
            kind = self._lv_line_field(line, "tipo-articulo")
            if kind not in SOFT_LINE_KINDS:
                problems.append(env_._(
                    "La línea %(line)s es \"%(kind)s\", no Soft Line: Big Ticket pide bultos, peso con empaque y "
                    "modelo.", line=line.get("order_line_id"), kind=kind or "sin tipo",
                ))
        declared = self._lv_declared_value(raw)
        if declared <= 0:
            problems.append(env_._("El valor declarado (%s) no es mayor a 0.", declared))
        return problems

    @staticmethod
    def _lv_declared_value(raw):
        """EUREM-31 declared value: "el monto general del precio de todos los
        SKU", sent as a whole number (the manual allows no decimals). Liverpool
        discounts leave cents (399 at 5 % = 379.05), so the total is rounded
        to the peso, half up (decision of the user, 2026-12-21)."""
        total = sum(Decimal(str(line.get("price") or 0)) for line in raw.get("order_lines") or [])
        return int(total.quantize(Decimal("1"), rounding=ROUND_HALF_UP))

    def _adapter_sale_step(self, mkt_state):
        if self.backend != "liverpool":
            return super()._adapter_sale_step(mkt_state)
        return SALE_STEP_BY_STATE.get(mkt_state, False)

    def _adapter_order_checks(self, order, operation):
        checks = super()._adapter_order_checks(order, operation)
        if self.backend != "liverpool":
            return checks
        env_ = self.env
        raw = json.loads(order.payload or "{}")
        fresh = env_._("Justo antes de llamar se vuelve a consultar el pedido con EUREM-11 y se revisa otra vez.")
        if operation in ("send_packages", "accept_order"):
            problems = self._lv_order_problems(raw)
            checks += [("block", problem) for problem in problems]
            if not problems:
                checks.append(("ok", env_._(
                    "Reglas del manual con los datos guardados: WAITING_ACCEPTANCE, no Fulfillment, solo Soft Line, "
                    "valor declarado redondeado al peso (%s).", self._lv_declared_value(raw),
                )))
            if order.package_ids:
                try:
                    values = self._lv_package_values(order)
                    checks.append(("ok", env_._(
                        "Medidas en enteros y dentro de límites (35 kg, 100×120×100 cm): %s paquete(s).",
                        len(values["weight"]),
                    )))
                except UserError as e:
                    checks.append(("block", str(e)))
            if operation == "accept_order":
                line_ids = {line.get("order_line_id") for line in raw.get("order_lines") or []}
                sale_refs = set(order.sale_order_id.order_line.mapped("mkt_line_ref")) - {False}
                checks.append(("ok" if line_ids and line_ids == sale_refs else "block", env_._(
                    "Se aceptan TODAS las líneas (%s): una línea que falte se rechaza.", ", ".join(sorted(line_ids)),
                )))
            checks.append(("info", fresh))
        elif operation == "fetch_documents":
            shipping = raw.get("shipping_type_code")
            checks.append(("info", env_._(
                "Guía guardada: %(state)s. Si EUREM-11 no la da como GENERATED o DOWNLOADED, no se llama a EUREM-72.",
                state=raw.get("shipping_tracking_state") or "-",
            )))
            checks.append(("info", env_._(
                "Tipo de envío %(type)s: se espera el documento %(code)s.",
                type=shipping or "-", code=LABEL_CODE_BY_SHIPPING.get(shipping, "-"),
            )))
        return checks

    def _lv_package_values(self, order):
        """Parcel measures for EUREM-31. The manual: "deben ser forzosamente
        números enteros sin decimales", one value per parcel."""
        packages = order.package_ids.sorted("sequence")
        not_whole = [
            f"{p.product_id.display_name or p.sequence}: {p.weight} kg"
            for p in packages if p.weight != int(p.weight)
        ]
        if not_whole:
            raise UserError(self.env._(
                "Liverpool solo acepta el peso en kilos enteros (sin decimales). Corrige: %s", ", ".join(not_whole)
            ))
        values = {
            "length": [p.length for p in packages],
            "height": [p.height for p in packages],
            "width": [p.width for p in packages],
            "weight": [int(p.weight) for p in packages],
        }
        too_big = [
            f"{code} {value} (máx. {PACKAGE_LIMITS[code]})"
            for code, row in values.items()
            for value in row
            if value > PACKAGE_LIMITS[code]
        ]
        if too_big:
            raise UserError(self.env._("Paquete fuera de los límites de Liverpool: %s", ", ".join(too_big)))
        return values

    def _lv_package_fields(self, values, raw):
        """EUREM-31 body. The manual: values joined by "|" per parcel, and the
        declared value is "el monto general del precio de todos los SKUs",
        taken from the order as Liverpool has it (EUREM-11)."""
        declared = self._lv_declared_value(raw)
        if declared <= 0:
            raise UserError(self.env._("El valor declarado (%s) no es mayor a 0.", declared))
        fields_ = [
            {"code": "mkp-numberof-trackid", "value": str(len(values["weight"]))},
            {"code": "declared-value", "value": str(declared)},
        ]
        fields_ += [{"code": code, "value": "|".join(str(v) for v in row)} for code, row in values.items()]
        return {"order_additional_fields": fields_}

    def _adapter_send_packages(self, order):
        """EUREM-31. Only while the order waits for acceptance: the manual
        asks to check the state with EUREM-11 right before."""
        if self.backend != "liverpool":
            return super()._adapter_send_packages(order)
        values = self._lv_package_values(order)  # validate before any call
        raw = self._lv_get_order(order.external_id)
        self.env["mkt.order"]._upsert_from_raw(self, raw)
        problems = self._lv_order_problems(raw)
        if problems:
            raise UserError(self.env._("No se enviaron los paquetes: %s", " ".join(problems)))
        body = self._lv_package_fields(values, raw)
        response = self._lv_request(
            "PUT",
            f"ordermanagement/orders/{order.external_id}/additional_fields",
            "EUREM-31 datos de paquetes",
            params={"shop_ids": self.lv_shop_id},
            json=body,
        )
        if not response.ok:
            raise UserError(
                self.env._("Liverpool devolvió %(code)s: %(body)s", code=response.status_code, body=response.text[:500])
            )
        return True

    def _adapter_fetch_documents(self, order):
        """EUREM-72: the documents of the order. The manual: take the "code"
        of the document from here and download it with EUREM-73."""
        if self.backend != "liverpool":
            return super()._adapter_fetch_documents(order)
        raw = self._lv_get_order(order.external_id)
        self.env["mkt.order"]._upsert_from_raw(self, raw)
        if raw.get("shipping_tracking_state") not in LABEL_READY_STATES:
            raise UserError(self.env._(
                "Liverpool todavía no genera la guía (estado %s); no se consultaron los documentos. Intenta más tarde.",
                raw.get("shipping_tracking_state") or "-",
            ))
        data = self._lv_json(
            self._lv_request(
                "GET",
                f"documentmanagement/documents/orders/{order.external_id}",
                "EUREM-72 documentos del pedido",
                accept="*/*",
            )
        )
        return [
            {
                "code": (doc.get("documentType") or {}).get("code"),
                "name": doc.get("fileName"),
                "label": (doc.get("documentType") or {}).get("label"),
            }
            for doc in data.get("documents") or []
        ]

    def _adapter_label_codes(self):
        if self.backend != "liverpool":
            return super()._adapter_label_codes()
        return LABEL_DOCUMENT_CODES

    def _adapter_fetch_labels(self, order, documents):
        """EUREM-73, one call per label code EUREM-72 listed (the manual
        shows one code per call). One document comes back as is; several
        come in a ZIP."""
        if self.backend != "liverpool":
            return super()._adapter_fetch_labels(order, documents)
        result = []
        for code in sorted({doc["code"] for doc in documents}):
            response = self._lv_request(
                "GET",
                "documentmanagement/documents/entities/ORDER/download",
                "EUREM-73 descarga de guías",
                params={"order_ids": order.external_id, "document_codes": code},
                accept="*/*",
            )
            if not response.ok:
                raise UserError(self.env._(
                    "Liverpool devolvió %(code)s: %(body)s", code=response.status_code, body=response.text[:500]
                ))
            content = response.content
            if content[:4] == b"PK\x03\x04":
                with zipfile.ZipFile(io.BytesIO(content)) as archive:
                    files = [(n, archive.read(n)) for n in archive.namelist() if not n.endswith("/")]
            else:
                name = next((d["name"] for d in documents if d["code"] == code and d.get("name")), None)
                files = [(name or f"{code}-{order.external_id}.zpl", content)]
            result += [(name, data_, self._lv_mimetype(name)) for name, data_ in files]
        return result

    @staticmethod
    def _lv_mimetype(name):
        if name.lower().endswith(".zpl"):
            return "application/zpl"
        return mimetypes.guess_type(name)[0] or "application/octet-stream"

    def _adapter_accept_order(self, order):
        """EUREM-21. The manual asks to check the current state with EUREM-11
        first, and to list *every* line: a line left out is refused."""
        if self.backend != "liverpool":
            return super()._adapter_accept_order(order)
        raw = self._lv_get_order(order.external_id)
        self.env["mkt.order"]._upsert_from_raw(self, raw)
        problems = self._lv_order_problems(raw)
        if problems:
            raise UserError(self.env._("No se envió la aceptación: %s", " ".join(problems)))
        line_ids = [line["order_line_id"] for line in raw.get("order_lines") or []]
        sale_refs = set(order.sale_order_id.order_line.mapped("mkt_line_ref"))
        if not line_ids or set(line_ids) != sale_refs:
            raise UserError(
                self.env._(
                    "Las líneas en Liverpool (%(lv)s) no coinciden con el pedido de venta (%(so)s).",
                    lv=", ".join(line_ids),
                    so=", ".join(sorted(r for r in sale_refs if r)),
                )
            )
        response = self._lv_request(
            "PUT",
            f"ordermanagement/orders/{order.external_id}/accept",
            "EUREM-21 aceptación de pedido",
            params={"shop_id": self.lv_shop_id},
            json={"items": [{"id": line_id, "accepted": True, "reason": ""} for line_id in line_ids]},
        )
        if not response.ok:
            raise UserError(
                self.env._("Liverpool devolvió %(code)s: %(body)s", code=response.status_code, body=response.text[:500])
            )
        return True

    def _adapter_fetch_orders(self, date_from, date_to):
        if self.backend != "liverpool":
            return super()._adapter_fetch_orders(date_from, date_to)
        orders, offset = [], 0
        while True:
            data = self._lv_json(
                self._lv_request(
                    "GET",
                    "ordermanagement/orders",
                    "EUREM-11 consulta de pedidos",
                    params={
                        "shop_id": self.lv_shop_id,
                        "start_update_date": self._lv_date(date_from),
                        "end_update_date": self._lv_date(date_to),
                        "max": PAGE_SIZE,
                        "offset": offset,
                    },
                    accept=ACCEPT_PRIVATE_V1,
                )
            )
            page = data.get("orders") or []
            orders.extend(page)
            offset += len(page)
            if not page or offset >= (data.get("total_count") or 0):
                break
        return orders

    def _adapter_normalize_order(self, raw):
        if self.backend != "liverpool":
            return super()._adapter_normalize_order(raw)
        customer = raw.get("customer") or {}
        address = customer.get("shipping_address") or customer.get("billing_address") or {}
        center = ((raw.get("fulfillment") or {}).get("center") or {}).get("code")
        state = raw.get("order_state")

        skip_reason = False
        if center and center != "DEFAULT":
            skip_reason = self.env._("Pedido Fulfillment (%s): lo surte Liverpool.", center)
        elif state not in IMPORTABLE_STATES:
            skip_reason = self.env._("Estado %s: no requiere acción del vendedor.", state)

        created = raw.get("created_date")
        # Accepted outside Odoo (e.g. in the Liverpool portal): keep Liverpool's
        # acceptance date so the labels flow ("Consultar documentos") opens.
        accepted = raw.get("acceptance_decision_date") if state != "WAITING_ACCEPTANCE" else None
        name_parts = [customer.get("firstname"), customer.get("lastname")]
        return {
            "external_id": raw["commercial_id"],
            "name": f"Liverpool {raw['commercial_id']}",
            "date": dateparser.isoparse(created).replace(tzinfo=None) if created else False,
            "state": state,
            "currency": raw.get("currency_iso_code") or "MXN",
            "amount_total": raw.get("total_price") or raw.get("price") or 0.0,
            "importable": not skip_reason,
            "to_accept": state == "WAITING_ACCEPTANCE",
            "accepted_date": dateparser.isoparse(accepted).astimezone(timezone.utc).replace(tzinfo=None) if accepted else False,
            "skip_reason": skip_reason,
            "customer": {
                "external_id": customer.get("customer_id"),
                "name": " ".join(p for p in name_parts if p) or False,
                "email": customer.get("email"),
                "phone": address.get("phone"),
                "street": address.get("street_1") or address.get("street"),
                "street2": address.get("street_2"),
                "zip": address.get("zip_code"),
                "city": address.get("city"),
                "state": address.get("state"),
                "country_code": "MX" if address.get("country_iso_code") in (None, "MEX") else address.get("country"),
            },
            "lines": [
                {
                    "external_id": line.get("order_line_id"),
                    "sku": line.get("offer_sku"),
                    "name": line.get("product_title"),
                    "quantity": line.get("quantity") or 0,
                    "price_unit": line.get("price_unit") or 0.0,
                }
                for line in raw.get("order_lines") or []
            ],
        }

    # ------------------------------------------------------------------
    # Invoices (EUFAC-04)
    # ------------------------------------------------------------------
    def _adapter_normalize_invoice_request(self, raw):
        if self.backend != "liverpool":
            return super()._adapter_normalize_invoice_request(raw)

        def code(key):
            return ((raw.get(key) or {}).get("code") or "").strip()

        def date(key):
            value = raw.get(key)
            return dateparser.isoparse(value).astimezone(timezone.utc).replace(tzinfo=None) if value else False

        status = raw.get("status") or ""
        return {
            "external_id": (raw.get("id") or {}).get("value") or raw.get("orderId"),
            "order_ref": raw.get("orderId"),
            "status": INVOICE_STATUS.get(status, "other"),
            "mkt_status": status,
            "requested_at": date("requestedAt"),
            "deadline_at": date("deadlineAt"),
            "response_state": raw.get("responseState"),
            "person_type": raw.get("type"),
            "vat": (raw.get("rfc") or "").strip().upper(),
            "name": (raw.get("fullName") or "").strip(),
            "zip": (raw.get("zipCode") or "").strip(),
            "email": raw.get("email"),
            "fiscal_regime": code("taxRegime"),
            "cfdi_use": code("cfdi"),
            # The manual sends "pue"; the SAT key is the same letters upper-cased.
            "payment_method": code("paymentMethod").upper(),
            "payment_form": code("paymentForm"),
        }

    def _adapter_fetch_invoice_requests(self, order_ref=False):
        """EUFAC-04, manual "Consulta de facturas": by remisión (every status)
        or by the statuses Solicitada and Correccion. At most 100 per page;
        ``total`` tells how many there are."""
        if self.backend != "liverpool":
            return super()._adapter_fetch_invoice_requests(order_ref)
        params = {"shop_ids": self.lv_shop_id, "size": INVOICE_PAGE_SIZE}
        if order_ref:
            params["order_id"] = order_ref
            operation = "EUFAC-04 consulta por remisión"
        else:
            params["status"] = INVOICE_OPEN_FILTER
            operation = "EUFAC-04 consulta Solicitada y Corrección"
        items, page = [], 0
        while True:
            if page:
                # The manual's example answers "page": 0 for the first page.
                params["page"] = page
            # Same headers as Liverpool's Postman collection: only the apikey.
            data = self._lv_json(self._lv_request("GET", "ordermanagement/invoices/request/status", operation, params=params))
            batch = data.get("items") or []
            items += batch
            if not batch or len(items) >= (data.get("total") or 0):
                return items
            page += 1

    def _adapter_send_invoice(self, order_ref, pdf, xml):
        """EUFAC-03, manual "Respuesta de facturas": form-data filePdf,
        fileXml, shop_ids and order_id, nothing else."""
        if self.backend != "liverpool":
            return super()._adapter_send_invoice(order_ref, pdf, xml)
        response = self._lv_request(
            "POST",
            "ordermanagement/invoices/response",
            "EUFAC-03 respuesta de factura",
            data={"shop_ids": self.lv_shop_id, "order_id": order_ref},
            files={
                "filePdf": (pdf[0], pdf[1], "application/pdf"),
                "fileXml": (xml[0], xml[1], "application/xml"),
            },
        )
        if not response.ok:
            raise UserError(self.env._(
                "Liverpool devolvió %(code)s: %(body)s", code=response.status_code, body=response.text[:500]
            ))
        return response.text

    # ------------------------------------------------------------------
    # Offers (EUOFER-01, 02, 03 and 21)
    # ------------------------------------------------------------------
    def _adapter_offer_sku(self, code):
        if self.backend != "liverpool":
            return super()._adapter_offer_sku(code)
        return "".join(ch for ch in (code or "") if ch not in OFFER_FORBIDDEN_CHARS)

    def _adapter_offer_rate_limit(self):
        if self.backend != "liverpool":
            return super()._adapter_offer_rate_limit()
        return OFFER_RATE_LIMIT

    def _adapter_offer_check(self, values, operation):
        problems = super()._adapter_offer_check(values, operation)
        if self.backend != "liverpool":
            return problems
        for key in ("sku", "product_ref"):
            bad = sorted({ch for ch in str(values.get(key) or "") if ch in OFFER_FORBIDDEN_CHARS})
            if bad:
                shown = ", ".join(repr(ch) for ch in bad)
                problems.append(self.env._("%(field)s tiene caracteres que Liverpool no acepta: %(chars)s",
                                           field=OFFER_COLUMNS[key], chars=shown))
        if not 0 < (values.get("leadtime") or 0) < 30:
            problems.append(self.env._("Días para enviar debe ser de 1 a 29."))
        # The manual forbids the dot in every field, and asks for whole
        # numbers in quantity, lead time and the package.
        not_whole = [
            f"{OFFER_COLUMNS[key]} {values[key]}"
            for key in OFFER_WHOLE_KEYS
            if values.get(key) and values[key] != int(values[key])
        ]
        if not_whole:
            problems.append(self.env._("Liverpool solo acepta números enteros: %s", ", ".join(not_whole)))
        if operation == "create":
            too_big = [
                f"{key} {values[key]} (máx. {limit})"
                for key, limit in PACKAGE_LIMITS.items()
                if (values.get(key) or 0) > limit
            ]
            if too_big:
                problems.append(self.env._("Medidas fuera de los límites de Liverpool: %s", ", ".join(too_big)))
        too_small = [
            self.env._("%(label)s de la caja %(value)s cm (mínimo %(min)s)", label=label, value=values[key], min=minimum)
            for key, (minimum, label) in PACKAGE_MINIMUMS.items()
            if values.get(key) and values[key] < minimum
        ]
        if too_small:
            problems.append(self.env._("Liverpool rechaza la caja: %s. Corrígela en el producto.", ", ".join(too_small)))
        return problems

    def _adapter_offer_file(self, operation, keys, rows):
        """Layout of the offers manual: the required fields plus, on updates,
        only the ones that change. Values are whole numbers."""
        if self.backend != "liverpool":
            return super()._adapter_offer_file(operation, keys, rows)
        # Same column order as the manual's CSV example: identifiers, price,
        # quantity, state, update-delete, lead time, max/min price, package.
        order = ["sku", "product_ref", "product-id-type", "price", "quantity", "state",
                 "start_date", "end_date", "update-delete",
                 "leadtime", "max_price", "min_price", "height", "length", "width", "weight"]
        lines = []
        for row in rows:
            line = {}
            for key in order:
                if key == "product-id-type":
                    if "product_ref" in keys:
                        line[key] = "SKU"
                elif key == "state":
                    line[key] = OFFER_STATE_NEW
                elif key == "update-delete":
                    line[key] = operation
                elif key in keys:
                    value = row[key]
                    if key in ("sku", "product_ref"):
                        line[OFFER_COLUMNS[key]] = value
                    elif key in ("start_date", "end_date"):
                        line[OFFER_COLUMNS[key]] = self._lv_offer_date(value)
                    else:
                        line[OFFER_COLUMNS[key]] = str(int(value))
            lines.append(line)
        stamp = fields.Datetime.now().strftime("%Y%m%d%H%M%S")
        filename = f"ofertas-{operation}-{stamp}.{self.lv_offer_format or 'csv'}"
        if (self.lv_offer_format or "csv") == "csv":
            # Plain comma separated, as in the manual's example; no quotes
            # (the double quote is a forbidden character).
            buffer = io.StringIO()
            writer = csv.DictWriter(buffer, fieldnames=list(lines[0]), quoting=csv.QUOTE_MINIMAL, lineterminator="\n")
            writer.writeheader()
            writer.writerows(lines)
            return filename, buffer.getvalue().encode("utf-8"), "text/csv"
        root = etree.Element("import")
        offers = etree.SubElement(root, "offers")
        for line in lines:
            offer = etree.SubElement(offers, "offer")
            for tag, value in line.items():
                etree.SubElement(offer, tag).text = value.upper() if tag == "update-delete" else value
        content = etree.tostring(root, xml_declaration=True, encoding="UTF-8", pretty_print=True)
        return filename, content, "application/xml"

    @api.model
    def _lv_offer_date(self, value):
        """UTC "YYYY-MM-DD HH:MM:SS" -> "dd/MM/yyyy HH:mm" in Mexico City time."""
        if not value:
            return ""
        utc = fields.Datetime.to_datetime(value).replace(tzinfo=timezone.utc)
        return utc.astimezone(ZoneInfo(OFFER_DATE_TZ)).strftime(OFFER_DATE_FORMAT)

    def _adapter_offer_push(self, filename, content, mimetype):
        """EUOFER-01: multipart with the file and the shop id."""
        if self.backend != "liverpool":
            return super()._adapter_offer_push(filename, content, mimetype)
        data = self._lv_json(
            self._lv_request(
                "POST",
                "offermanagement/imports",
                "EUOFER-01 importación de ofertas",
                accept=ACCEPT_PRIVATE_V1,
                files={"file": (filename, content, mimetype)},
                data={"shopId": self.lv_shop_id},
            )
        )
        import_id = data.get("importId") or data.get("import_id")
        if not import_id:
            raise UserError(self.env._("Liverpool no devolvió el id de importación: %s", data))
        return str(import_id)

    def _adapter_offer_import_status(self, offer_import):
        """EUOFER-02."""
        if self.backend != "liverpool":
            return super()._adapter_offer_import_status(offer_import)
        data = self._lv_json(
            self._lv_request(
                "GET",
                f"offermanagement/imports/{offer_import.name}",
                "EUOFER-02 estatus de importación",
                params={"shop_ids": self.lv_shop_id},
            )
        )
        status = data.get("status") or ""
        # A file with rejected lines ends as FAILED, with nothing pending and
        # "has_error_report": true. The offers manual: "SI el import_status
        # arrojó has_error_report: true, podemos consultar el reporte de error
        # utilizando la API EUOFER-03".
        failed_done = (status == OFFER_STATUS_FAILED and data.get("lines_in_pending") == 0
                       and bool(data.get("has_error_report")))
        return {
            "finished": status == OFFER_STATUS_DONE or failed_done,
            "status": status,
            "has_error_report": bool(data.get("has_error_report")),
            "lines_read": data.get("lines_read"),
            "lines_in_success": data.get("lines_in_success"),
            "lines_in_error": data.get("lines_in_error"),
            "offer_inserted": data.get("offer_inserted"),
            "offer_updated": data.get("offer_updated"),
        }

    def _adapter_offer_import_errors(self, offer_import):
        """EUOFER-03: the file sent back as CSV with the error in an extra
        last column. Lines that cannot be read keep the whole report."""
        if self.backend != "liverpool":
            return super()._adapter_offer_import_errors(offer_import)
        response = self._lv_request(
            "GET",
            f"offermanagement/pricing/imports/{offer_import.name}/error_report",
            "EUOFER-03 reporte de errores",
            params={"shop_ids": self.lv_shop_id},
        )
        if response.status_code == 404 and "Could not find Imports Errors" in response.text:
            # The manual's answer for a file without errors.
            try:
                message = response.json().get("message") or response.text[:500]
            except ValueError:
                message = response.text[:500]
            return {}, False, self.env._("Sin errores. Liverpool respondió %(code)s: %(message)s",
                                         code=response.status_code, message=message)
        if not response.ok:
            raise UserError(
                self.env._("Liverpool devolvió %(code)s: %(body)s", code=response.status_code, body=response.text[:500])
            )
        report = response.content.decode("utf-8-sig", errors="replace")
        return self._lv_parse_offer_errors(report), report

    @staticmethod
    def _lv_parse_offer_errors(report):
        rows = list(csv.reader(io.StringIO(report)))
        if not rows or "sku" not in rows[0]:
            return {}
        header, sku_index = rows[0], rows[0].index("sku")
        # Liverpool names the column "error-message"; without it the error is
        # an extra last column.
        named = header.index("error-message") if "error-message" in header else None
        errors = {}
        for row in rows[1:]:
            if len(row) <= sku_index or not row[sku_index]:
                continue
            if named is not None and len(row) > named:
                errors[row[sku_index]] = row[named] or "Error sin detalle"
            elif named is None and len(row) > len(header):
                errors[row[sku_index]] = row[-1] or "Error sin detalle"
        return errors

    def _adapter_fetch_offers(self):
        """EUOFER-21, 100 per page."""
        if self.backend != "liverpool":
            return super()._adapter_fetch_offers()
        offers, page = [], 0
        while True:
            data = self._lv_json(
                self._lv_request(
                    "GET",
                    f"offermanagement/offers/shops/{self.lv_shop_id}",
                    "EUOFER-21 consulta de ofertas",
                    params={"max": OFFER_PAGE_SIZE, "page": page},
                )
            )
            batch = data.get("offers") or []
            seen = {o.get("offer_id") for o in offers}
            if any(o.get("offer_id") in seen for o in batch):
                break  # the page parameter was ignored: do not loop forever
            offers.extend(batch)
            if len(batch) < OFFER_PAGE_SIZE:
                break
            page += 1
        result = []
        for offer in offers:
            reasons = offer.get("inactivity_reasons") or []
            origin = (offer.get("discount") or {}).get("origin_price")
            result.append({
                "sku": offer.get("offer_sku"),
                "product_ref": offer.get("product_sku"),
                # The file's "price" comes back as discount.origin_price.
                "price": origin if origin is not None else offer.get("price"),
                "quantity": offer.get("quantity"),
                "active": bool(offer.get("active")),
                "message": ", ".join(filter(None, [offer.get("state_code"), *reasons])),
            })
        return result
