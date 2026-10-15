{
    "name": "Marketplace Hub - Facturas CFDI",
    "version": "19.0.0.3.0",
    "summary": "Solicitudes de factura de los marketplaces, facturadas con Contabilidad MX",
    "description": """
Solicitudes de factura de los marketplaces
==========================================
El comprador pide su factura en el marketplace y este manda sus datos
fiscales. Con esos datos:

* Se crea o actualiza el cliente fiscal (RFC, nombre, CP, régimen).
* Se prepara la factura del pedido de venta con uso CFDI, forma y método de pago.
* Candado: el CFDI no se genera ni se timbra si falta un dato o si la factura
  ya no coincide con lo que mandó el marketplace. No se rellena nada por cuenta propia.

Respuesta: el PDF y el XML se toman de la factura timbrada (o se capturan a
mano) y se mandan al marketplace desde el asistente de Operaciones.

El timbrado lo hace Contabilidad MX (contabilidad_mx) con su PAC.
""",
    "author": "Egocor",
    "license": "LGPL-3",
    "category": "Sales",
    "depends": ["mkt_hub", "contabilidad_mx"],
    "data": [
        "security/mkt_cfdi_security.xml",
        "security/ir.model.access.csv",
        "views/mkt_invoice_request_views.xml",
        "views/mkt_channel_views.xml",
        "views/account_move_views.xml",
        "wizard/mkt_operation_wizard_views.xml",
    ],
    "installable": True,
}
