import csv
import io
import logging
import math
import mimetypes
import time
import zipfile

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
LABEL_DOCUMENT_CODE = "Guia"  # "Etiqueta de Envío" in EUREM-72

# Softline parcel limits from the orders manual (EUREM-31).
PACKAGE_LIMITS = {"weight": 35, "height": 100, "length": 120, "width": 100}

# Offers manual (AO V2.0): characters refused in the fields, rate limit and
# how the hub keys map to the columns of the import file.
OFFER_FORBIDDEN_CHARS = set("@ \n\r,.;'\"^|°¬-")
OFFER_RATE_LIMIT = (6000, 15)  # lines every 15 minutes
OFFER_PAGE_SIZE = 100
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
}
OFFER_STATE_NEW = "11"
OFFER_DONE_STATUSES = {"SUCCESS", "COMPLETE", "COMPLETED", "FAILED", "CANCELLED", "ERROR"}
OFFER_OK_STATUSES = {"SUCCESS", "COMPLETE", "COMPLETED"}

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
    lv_offer_format = fields.Selection(
        [("xml", "XML"), ("csv", "CSV")],
        string="Formato del archivo de ofertas",
        default="xml",
        help="El manual de ofertas acepta los dos.",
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
        if operation == "create":
            too_big = [
                f"{key} {values[key]} (máx. {limit})"
                for key, limit in PACKAGE_LIMITS.items()
                if (values.get(key) or 0) > limit
            ]
            if too_big:
                problems.append(self.env._("Medidas fuera de los límites de Liverpool: %s", ", ".join(too_big)))
        return problems

    def _adapter_offer_file(self, operation, keys, rows):
        """Layout of the offers manual: the required fields plus, on updates,
        only the ones that change. Values are whole numbers."""
        if self.backend != "liverpool":
            return super()._adapter_offer_file(operation, keys, rows)
        lines = []
        for row in rows:
            line = {"sku": row["sku"]}
            if "product_ref" in keys:
                line["product-id"] = row["product_ref"]
                line["product-id-type"] = "SKU"
            for key in keys:
                if key not in ("sku", "product_ref"):
                    line[OFFER_COLUMNS[key]] = str(int(row[key]))
            line["state"] = OFFER_STATE_NEW
            line["update-delete"] = operation
            lines.append(line)
        stamp = fields.Datetime.now().strftime("%Y%m%d%H%M%S")
        filename = f"ofertas-{operation}-{stamp}.{self.lv_offer_format or 'xml'}"
        if self.lv_offer_format == "csv":
            buffer = io.StringIO()
            writer = csv.DictWriter(buffer, fieldnames=list(lines[0]), quoting=csv.QUOTE_ALL, lineterminator="\n")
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
        status = (data.get("status") or data.get("import_status") or "").upper()
        return {
            "finished": status in OFFER_DONE_STATUSES,
            "ok": status in OFFER_OK_STATUSES,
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
        errors = {}
        for row in rows[1:]:
            if len(row) > len(header) and len(row) > sku_index:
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
                "active": bool(offer.get("active")) and offer.get("state_code") != "INACTIVE",
                "message": ", ".join(filter(None, [offer.get("state_code"), *reasons])),
            })
        return result
