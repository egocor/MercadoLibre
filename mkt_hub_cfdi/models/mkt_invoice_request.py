import base64
import json
import re

from lxml import etree

from odoo import fields, models
from odoo.exceptions import UserError

# Same pattern contabilidad_mx checks before stamping.
RFC_PATTERN = re.compile(r"^[A-Z&Ñ]{3,4}[0-9]{6}[A-Z0-9]{3}$")
OPEN_STATUSES = ("requested", "correction")


class MktInvoiceRequest(models.Model):
    """A buyer asked the marketplace for a CFDI. The marketplace sends the
    buyer's fiscal data; the invoice is built with that data and nothing
    else: a missing value blocks the invoice instead of being filled in."""

    _name = "mkt.invoice.request"
    _description = "Solicitud de factura de marketplace"
    _order = "deadline_at, id"
    _rec_name = "order_ref"

    channel_id = fields.Many2one("mkt.channel", required=True, ondelete="cascade", index=True)
    company_id = fields.Many2one(related="channel_id.company_id", store=True, index=True)
    external_id = fields.Char(string="Id de la solicitud", required=True, index=True, readonly=True)
    order_ref = fields.Char(string="Pedido en marketplace", required=True, index=True, readonly=True)
    mkt_order_id = fields.Many2one("mkt.order", string="Pedido", readonly=True)
    sale_order_id = fields.Many2one(related="mkt_order_id.sale_order_id", string="Pedido de venta")
    status = fields.Selection(
        [
            ("requested", "Solicitada"),
            ("correction", "Corrección"),
            ("sent", "Contestada"),
            ("cancelled", "Cancelada"),
            ("other", "Otro"),
        ],
        string="Estatus en marketplace",
        readonly=True,
    )
    mkt_status = fields.Char(string="Estatus recibido", readonly=True)
    requested_at = fields.Datetime(string="Solicitada el", readonly=True)
    deadline_at = fields.Datetime(string="Responder antes de", readonly=True)
    response_state = fields.Char(string="A tiempo", readonly=True)
    person_type = fields.Char(string="Tipo de persona", readonly=True)
    vat = fields.Char(string="RFC", readonly=True)
    name = fields.Char(string="Nombre o razón social", readonly=True)
    zip = fields.Char(string="CP fiscal", readonly=True)
    email = fields.Char(readonly=True)
    fiscal_regime = fields.Char(string="Régimen fiscal", readonly=True)
    cfdi_use = fields.Char(string="Uso CFDI", readonly=True)
    payment_method = fields.Char(string="Método de pago", readonly=True)
    payment_form = fields.Char(string="Forma de pago", readonly=True)
    payload = fields.Text(string="Datos recibidos (JSON)", readonly=True)
    last_sync_date = fields.Datetime(string="Última actualización", readonly=True)

    state = fields.Selection(
        [
            ("new", "Por facturar"),
            ("invoiced", "Factura preparada"),
            ("sent", "Enviada, por confirmar"),
            ("closed", "Sin acción"),
            ("error", "Con error"),
        ],
        default="new",
        required=True,
        index=True,
    )
    message = fields.Text(string="Detalle", readonly=True)
    partner_id = fields.Many2one("res.partner", string="Cliente fiscal", readonly=True)
    move_id = fields.Many2one("account.move", string="Factura", readonly=True, copy=False)
    cfdi_state = fields.Selection(related="move_id.cmx_cfdi_state", string="Estado CFDI")

    # Answer: the two files the marketplace forwards to the buyer.
    pdf_file = fields.Binary(string="PDF", attachment=True, copy=False)
    pdf_filename = fields.Char(string="Nombre del PDF", copy=False)
    xml_file = fields.Binary(string="XML", attachment=True, copy=False)
    xml_filename = fields.Char(string="Nombre del XML", copy=False)
    response_sent_date = fields.Datetime(string="Factura enviada el", readonly=True, copy=False)
    response_body = fields.Text(string="Respuesta del marketplace", readonly=True, copy=False)

    _external_uniq = models.Constraint(
        "UNIQUE(channel_id, external_id)",
        "La solicitud de factura ya existe en este canal.",
    )

    # ------------------------------------------------------------------
    # Import
    # ------------------------------------------------------------------
    def _upsert_from_raw(self, channel, raw):
        norm = channel._adapter_normalize_invoice_request(raw)
        vals = {
            key: norm.get(key) or False
            for key in (
                "order_ref", "status", "mkt_status", "requested_at", "deadline_at", "response_state",
                "person_type", "vat", "name", "zip", "email", "fiscal_regime", "cfdi_use",
                "payment_method", "payment_form",
            )
        }
        vals.update(
            payload=json.dumps(raw, ensure_ascii=False, indent=1),
            last_sync_date=fields.Datetime.now(),
            mkt_order_id=self.env["mkt.order"].search(
                [("channel_id", "=", channel.id), ("external_id", "=", norm["order_ref"])], limit=1
            ).id,
        )
        request = self.search([("channel_id", "=", channel.id), ("external_id", "=", norm["external_id"])])
        if request:
            request.write(vals)
        else:
            vals.update(channel_id=channel.id, external_id=norm["external_id"])
            request = self.create(vals)
        request._refresh_state()
        return request

    def _refresh_state(self):
        for request in self:
            if request.status not in OPEN_STATUSES:
                request.write({"state": "closed", "message": False})
                continue
            if request._sent_not_confirmed():
                request.state = "sent"
                continue
            if request.state == "sent":
                # Queried again after sending and still waiting for an answer.
                request.write({"state": "error", "message": self.env._(
                    "Se envió la factura el %s, pero el marketplace la sigue mostrando como %s.",
                    request.response_sent_date, request.mkt_status,
                )})
                continue
            if not request.move_id:
                if request.state == "closed":
                    request.state = "new"
                continue
            # A correction may bring new data for an invoice already made.
            mismatches = request._move_mismatches(request.move_id)
            if mismatches:
                request.write({
                    "state": "error",
                    "message": self.env._(
                        "La factura %(move)s ya no coincide con los datos del marketplace:\n- %(list)s\n"
                        "Vuelve a preparar la factura%(stamped)s.",
                        move=request.move_id.display_name,
                        list="\n- ".join(mismatches),
                        stamped=self.env._(" (primero cancela el CFDI timbrado)")
                        if request.move_id.cmx_cfdi_state == "timbrado" else "",
                    ),
                })

    # ------------------------------------------------------------------
    # Checks (the locks)
    # ------------------------------------------------------------------
    def _catalog(self, model, code):
        return self.env[model].search([("code", "=", code)], limit=1) if code else self.env[model]

    def _data_issues(self):
        """What makes the marketplace data unusable for a CFDI, as text lines."""
        self.ensure_one()
        issues = []
        if not self.vat:
            issues.append(self.env._("Falta el RFC."))
        elif not RFC_PATTERN.match(self.vat):
            issues.append(self.env._("El RFC %s no tiene la forma de un RFC.", self.vat))
        if not self.name:
            issues.append(self.env._("Falta el nombre o razón social."))
        elif "  " in self.name or any(ch in self.name for ch in "\n\r\t|"):
            issues.append(self.env._("El nombre trae espacios dobles o caracteres no permitidos."))
        if not (self.zip and len(self.zip) == 5 and self.zip.isdigit()):
            issues.append(self.env._("El CP fiscal debe tener 5 dígitos (llegó: %s).", self.zip or "vacío"))
        checks = (
            ("cmx.regimen.fiscal", self.fiscal_regime, self.env._("régimen fiscal")),
            ("cmx.uso.cfdi", self.cfdi_use, self.env._("uso CFDI")),
            ("cmx.forma.pago", self.payment_form, self.env._("forma de pago")),
        )
        for model, code, label in checks:
            if not code:
                issues.append(self.env._("Falta %s.", label))
            elif not self._catalog(model, code):
                issues.append(self.env._("El %(label)s %(code)s no está en el catálogo del SAT.", label=label, code=code))
        if self.payment_method not in ("PUE", "PPD"):
            issues.append(self.env._("Método de pago no válido: %s.", self.payment_method or "vacío"))
        elif self.payment_method == "PPD" and self.payment_form != "99":
            # contabilidad_mx would silently change it to 99.
            issues.append(self.env._(
                "Método PPD con forma de pago %s: el SAT pide 99 (Por definir).", self.payment_form
            ))
        return issues

    def _move_mismatches(self, move):
        """Differences between ``move`` and the marketplace data, as text lines."""
        self.ensure_one()
        partner = move.partner_id.commercial_partner_id
        pairs = (
            (self.env._("RFC"), (partner.cmx_rfc or partner.vat or "").strip().upper(), self.vat),
            (self.env._("Nombre"), (partner.name or "").strip().upper(), (self.name or "").upper()),
            (self.env._("CP fiscal"), (partner.cmx_codigo_postal or partner.zip or "").strip(), self.zip),
            (self.env._("Régimen fiscal"), partner.cmx_regimen_fiscal_id.code, self.fiscal_regime),
            (self.env._("Uso CFDI"), move.cmx_uso_cfdi_id.code, self.cfdi_use),
            (self.env._("Forma de pago"), move.cmx_forma_pago_id.code, self.payment_form),
            (self.env._("Método de pago"), move.cmx_metodo_pago, self.payment_method),
        )
        return [
            self.env._("%(field)s: factura «%(odoo)s», marketplace «%(mkt)s»", field=label, odoo=odoo or "", mkt=mkt or "")
            for label, odoo, mkt in pairs
            if (odoo or "") != (mkt or "")
        ]

    # ------------------------------------------------------------------
    # Invoice
    # ------------------------------------------------------------------
    def action_prepare_invoice(self):
        for request in self:
            try:
                with self.env.cr.savepoint():
                    request._prepare_invoice()
            except UserError as e:
                request.write({"state": "error", "message": str(e)})
        return True

    def _prepare_invoice(self):
        self.ensure_one()
        if self.status not in OPEN_STATUSES:
            raise UserError(self.env._(
                "La solicitud está %s: solo se facturan las Solicitadas o en Corrección.", self.mkt_status
            ))
        issues = self._data_issues()
        if issues:
            raise UserError(self.env._("No se puede facturar con estos datos:\n- %s", "\n- ".join(issues)))
        if not self.mkt_order_id:
            self.mkt_order_id = self.env["mkt.order"].search(
                [("channel_id", "=", self.channel_id.id), ("external_id", "=", self.order_ref)], limit=1
            )
        sale = self.mkt_order_id.sale_order_id
        if not sale:
            raise UserError(self.env._("El pedido %s no tiene pedido de venta en Odoo.", self.order_ref))
        if sale.state != "sale":
            raise UserError(self.env._("Confirma el pedido de venta %s antes de facturarlo.", sale.name))

        move = self.move_id
        if move.cmx_cfdi_state == "timbrado":
            raise UserError(self.env._(
                "La factura %s ya está timbrada. Cancela el CFDI antes de prepararla otra vez.", move.display_name
            ))
        if not move:
            others = sale.invoice_ids.filtered(lambda m: m.state != "cancel")
            if others:
                raise UserError(self.env._(
                    "El pedido de venta %(sale)s ya tiene la factura %(moves)s, que no salió de esta solicitud.",
                    sale=sale.name,
                    moves=", ".join(others.mapped("display_name")),
                ))

        partner = self._get_fiscal_partner()
        if move:
            if move.state == "posted":
                move.button_draft()
            if move.partner_id != partner:
                move.partner_id = partner
        else:
            sale.partner_invoice_id = partner
            move = sale._create_invoices()
        move.write({
            "cmx_uso_cfdi_id": self._catalog("cmx.uso.cfdi", self.cfdi_use).id,
            "cmx_forma_pago_id": self._catalog("cmx.forma.pago", self.payment_form).id,
            "cmx_metodo_pago": self.payment_method,
            "mkt_invoice_request_id": self.id,
        })
        mismatches = self._move_mismatches(move)
        if mismatches:
            raise UserError("\n".join(mismatches))
        self.write({"move_id": move.id, "partner_id": partner.id, "state": "invoiced", "message": False})

    def _get_fiscal_partner(self):
        """The partner with this exact RFC and name, created if missing. Only
        an exact match is reused, so another customer is never overwritten."""
        company = self.channel_id.company_id
        Partner = self.env["res.partner"].with_company(company)
        partner = Partner.search([
            ("cmx_rfc", "=", self.vat),
            ("name", "=", self.name),
            ("parent_id", "=", False),
            ("company_id", "in", [company.id, False]),
        ], limit=1)
        vals = {
            "cmx_codigo_postal": self.zip,
            "zip": self.zip,
            "cmx_regimen_fiscal_id": self._catalog("cmx.regimen.fiscal", self.fiscal_regime).id,
        }
        if partner:
            partner.write(vals)
            return partner
        country = self.env["res.country"].search([("code", "=", "MX")], limit=1)
        vals.update(
            name=self.name,
            cmx_rfc=self.vat,
            email=self.email,
            is_company=len(self.vat) == 12,
            country_id=country.id,
            company_id=company.id,
            customer_rank=1,
        )
        return Partner.create(vals)

    # ------------------------------------------------------------------
    # Answer (send the PDF and XML)
    # ------------------------------------------------------------------
    def _sent_not_confirmed(self):
        """Sent and not queried since: the status on screen is the old one."""
        self.ensure_one()
        return bool(self.response_sent_date and (not self.last_sync_date or self.last_sync_date <= self.response_sent_date))

    def _file_bytes(self, fname):
        """Real content of a binary field. Screens read records with
        ``bin_size=True``, where the field holds a size text ("45 KB")."""
        self.ensure_one()
        value = self.with_context(bin_size=False)[fname]
        return base64.b64decode(value) if value else b""

    def _xml_uuid(self):
        self.ensure_one()
        root = etree.fromstring(self._file_bytes("xml_file"))
        stamps = root.xpath("//*[local-name()='TimbreFiscalDigital']")
        return (stamps[0].get("UUID") or "").upper() if stamps else ""

    def _send_checks(self):
        """Checks made in Odoo before sending the files: [(level, message)]."""
        self.ensure_one()
        env_ = self.env
        checks = []

        def check(ok, message):
            checks.append(("ok" if ok else "block", message))

        check(self.status in OPEN_STATUSES, env_._(
            "Estatus guardado Solicitada o Corrección (es: %s). Justo antes de enviar se vuelve a consultar.",
            self.mkt_status or "-",
        ))
        check(not self._sent_not_confirmed(), env_._(
            "Sin envío pendiente de confirmar (si ya se envió, primero consulta el estatus)."
        ))
        pdf = self._file_bytes("pdf_file")
        check(pdf.startswith(b"%PDF") and (self.pdf_filename or "").lower().endswith(".pdf"), env_._(
            "PDF adjunto: %s.", self.pdf_filename or "falta",
        ))
        xml_ok = False
        if self.xml_file and (self.xml_filename or "").lower().endswith(".xml"):
            try:
                uuid = self._xml_uuid()
                xml_ok = True
            except etree.XMLSyntaxError:
                pass
        check(xml_ok, env_._("XML adjunto y legible: %s.", self.xml_filename or "falta"))
        if xml_ok and self.move_id.cmx_cfdi_state == "timbrado":
            check(uuid == (self.move_id.cmx_cfdi_uuid or "").upper(), env_._(
                "El XML es el CFDI de la factura %(move)s (UUID %(uuid)s).",
                move=self.move_id.display_name, uuid=self.move_id.cmx_cfdi_uuid,
            ))
        elif xml_ok:
            checks.append(("info", env_._(
                "No hay factura timbrada ligada: se mandan los archivos capturados a mano."
            )))
        return checks

    def action_take_invoice_files(self):
        """Fill the PDF and XML from the stamped invoice."""
        for request in self:
            move = request.move_id
            if move.cmx_cfdi_state != "timbrado" or not move.cmx_cfdi_xml:
                raise UserError(self.env._("La solicitud %s no tiene una factura timbrada.", request.order_ref))
            pdf, __ = self.env["ir.actions.report"]._render_qweb_pdf("contabilidad_mx.action_report_cmx_cfdi", move.ids)
            name = (move.name or "factura").replace("/", "_")
            request.write({
                "pdf_file": base64.b64encode(pdf),
                "pdf_filename": f"{name}.pdf",
                "xml_file": base64.b64encode(move.cmx_cfdi_xml.encode()),
                "xml_filename": f"{name}.xml",
            })
        return True

    def action_send_invoice(self):
        """Query the request again and, if it still waits for an answer, send
        the PDF and XML. The marketplace then shows it as answered."""
        self.ensure_one()
        blocks = [message for level, message in self._send_checks() if level == "block"]
        if blocks:
            raise UserError(self.env._("No se envió:\n- %s", "\n- ".join(blocks)))
        channel = self.channel_id
        raws = channel._adapter_fetch_invoice_requests(self.order_ref)
        fresh = self.browse()
        for raw in raws:
            request = self._upsert_from_raw(channel, raw)
            if request == self:
                fresh = request
        if not fresh:
            raise UserError(self.env._("El marketplace ya no devuelve esta solicitud para %s.", self.order_ref))
        if self.status not in OPEN_STATUSES:
            return self._notify(self.env._("No se envió: el marketplace la muestra como %s.", self.mkt_status), "warning")
        body = channel._adapter_send_invoice(
            self.order_ref,
            (self.pdf_filename, self._file_bytes("pdf_file")),
            (self.xml_filename, self._file_bytes("xml_file")),
        )
        self.write({
            "response_sent_date": fields.Datetime.now(),
            "response_body": body or False,
            "state": "sent",
            "message": False,
        })
        return self._notify(self.env._(
            "Factura de %s enviada. Consulta el estatus para confirmar que quedó Contestada.", self.order_ref
        ), "success")

    def _notify(self, message, kind):
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"title": self.order_ref, "message": message, "type": kind},
        }

    def action_open_operations(self):
        """The buttons that call the marketplace open the operations wizard."""
        self.ensure_one()
        operation = self.env.context.get("mkt_operation")
        return self.channel_id.with_context(mkt_operation=operation).action_open_operations() | {
            "context": {
                "default_channel_id": self.channel_id.id,
                "default_operation": operation,
                "default_invoice_request_id": self.id,
                "default_invoice_order_ref": self.order_ref,
            },
        }
