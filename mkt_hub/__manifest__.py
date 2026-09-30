{
    "name": "Marketplace Hub",
    "version": "19.0.0.6.0",
    "summary": "Núcleo para conectar Odoo con marketplaces (pedidos, catálogo, bitácora)",
    "description": """
Hub de marketplaces
===================
Núcleo común para todos los conectores de marketplace:

* Canales (una cuenta de marketplace por registro)
* Pedidos importados (bandeja con estado y error por pedido)
* Ligado de SKU del marketplace contra variantes de Odoo
* Ofertas: precio y existencia a publicar, envío solo de cambios
* Bitácora de llamadas a las APIs (base para el KPI de eficiencia)

Cada marketplace se agrega como un módulo adaptador (ej. mkt_liverpool).
""",
    "author": "Egocor",
    "license": "LGPL-3",
    "category": "Sales",
    "depends": ["sale_management", "stock"],
    "data": [
        "security/mkt_security.xml",
        "security/ir.model.access.csv",
        "data/ir_cron.xml",
        "views/mkt_channel_views.xml",
        "views/mkt_order_views.xml",
        "views/mkt_product_map_views.xml",
        "views/mkt_offer_views.xml",
        "views/mkt_log_views.xml",
        "views/sale_order_views.xml",
        "views/product_category_views.xml",
        "views/menu.xml",
    ],
    "installable": True,
    "application": True,
}
