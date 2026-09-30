import io
import logging
import math
import mimetypes
import time
import zipfile

import requests
from dateutil import parser as dateparser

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
LABEL_DOCUMENT_CODE = "Guia"  # "Etiqueta de Envío" in EUREM-72

# Softline parcel limits from the orders manual (EUREM-31).
PACKAGE_LIMITS = {"weight": 35, "height": 100, "length": 120, "width": 100}

# States in which the seller still has something to do with the order.
IMPORTABLE_STATES = {"WAITING_ACCEPTANCE", "SHIPPING", "SHIPPED", "TO_COLLECT", "RECEIVED"}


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
        status, message = 0, False
        try:
            response = requests.request(method, url, params=params, headers=headers, timeout=60, **kwargs)
            status = response.status_code
            if not response.ok:
                message = response.text[:2000]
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
            )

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

    def _lv_package_fields(self, order):
        """EUREM-31 body: whole numbers only, one value per parcel joined by
        "|", and the declared value is the total of the order."""
        packages = order.package_ids.sorted("sequence")
        values = {
            "length": [p.length for p in packages],
            "height": [p.height for p in packages],
            "width": [p.width for p in packages],
            "weight": [max(1, math.ceil(p.weight)) for p in packages],
        }
        too_big = [
            f"{code} {value} (máx. {PACKAGE_LIMITS[code]})"
            for code, row in values.items()
            for value in row
            if value > PACKAGE_LIMITS[code]
        ]
        if too_big:
            raise UserError(self.env._("Paquete fuera de los límites de Liverpool: %s", ", ".join(too_big)))
        fields_ = [
            {"code": "mkp-numberof-trackid", "value": str(len(packages))},
            {"code": "declared-value", "value": str(max(1, math.ceil(order.amount_total)))},
        ]
        fields_ += [{"code": code, "value": "|".join(str(v) for v in row)} for code, row in values.items()]
        return {"order_additional_fields": fields_}

    def _adapter_send_packages(self, order):
        """EUREM-31. Only while the order waits for acceptance: the manual
        asks to check the state with EUREM-11 right before."""
        if self.backend != "liverpool":
            return super()._adapter_send_packages(order)
        body = self._lv_package_fields(order)  # validate before any call
        raw = self._lv_get_order(order.external_id)
        if raw.get("order_state") != "WAITING_ACCEPTANCE":
            raise UserError(
                self.env._("En Liverpool el pedido ya está en %s; no se enviaron los paquetes.", raw.get("order_state"))
            )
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

    def _adapter_fetch_labels(self, order):
        """EUREM-72 tells whether the labels exist yet; only then EUREM-73
        downloads them (one file as is, several as a ZIP)."""
        if self.backend != "liverpool":
            return super()._adapter_fetch_labels(order)
        data = self._lv_json(
            self._lv_request(
                "GET",
                f"documentmanagement/documents/orders/{order.external_id}",
                "EUREM-72 documentos del pedido",
                accept="*/*",
            )
        )
        labels = [
            doc for doc in data.get("documents") or []
            if (doc.get("documentType") or {}).get("code") == LABEL_DOCUMENT_CODE
        ]
        if not labels:
            raise UserError(self.env._("Liverpool todavía no genera las guías de este pedido. Intenta más tarde."))
        response = self._lv_request(
            "GET",
            "documentmanagement/documents/entities/ORDER/download",
            "EUREM-73 descarga de guías",
            params={"order_ids": order.external_id, "document_codes": LABEL_DOCUMENT_CODE},
            accept="*/*",
        )
        if not response.ok:
            raise UserError(
                self.env._("Liverpool devolvió %(code)s: %(body)s", code=response.status_code, body=response.text[:500])
            )
        content = response.content
        if content[:4] == b"PK\x03\x04":
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                files = [(n, archive.read(n)) for n in archive.namelist() if not n.endswith("/")]
        else:
            files = [(labels[0].get("fileName") or f"guia-{order.external_id}.zpl", content)]
        return [(name, data_, self._lv_mimetype(name)) for name, data_ in files]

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
        if raw.get("order_state") != "WAITING_ACCEPTANCE":
            raise UserError(
                self.env._("En Liverpool el pedido ya está en %s; no se envió la aceptación.", raw.get("order_state"))
            )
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
