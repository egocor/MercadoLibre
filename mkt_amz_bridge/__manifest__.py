{
    "name": "Marketplace Hub - Amazon (menú)",
    "version": "19.0.0.1.0",
    "summary": "Pone los menús de connector_amazon dentro de la app Marketplaces",
    "description": """
Puente entre mkt_hub y connector_amazon (ledoent, AGPL-3, Beta)
==============================================================
* Mueve la app "Amazon" dentro de Marketplaces, entre Mercado Libre y
  Configuración.
* Al instalarse apaga todas las tareas automáticas de los módulos
  connector_amazon*, para que nada se mande solo a Amazon.

No modifica connector_amazon. Si se actualiza connector_amazon el menú
regresa a ser app propia: actualizar también este módulo.
""",
    "author": "Egocor",
    "license": "LGPL-3",
    "category": "Sales",
    "depends": ["mkt_hub", "connector_amazon"],
    "data": ["views/menu.xml"],
    "post_init_hook": "post_init_hook",
    "installable": True,
    "application": False,
}
