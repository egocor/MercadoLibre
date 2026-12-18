{
    "name": "Marketplace Hub - Mercado Libre (menú)",
    "version": "19.0.0.2.0",
    "summary": "Pone los menús de meli_oerp dentro de la app Marketplaces",
    "description": """
Puente entre mkt_hub y meli_oerp (Moldeo Interactive)
=====================================================
* Mueve la carpeta de menús "MercadoLibre" de Ventas a Marketplaces,
  justo antes de Configuración.
* Al instalarse apaga TODAS las tareas automáticas de meli_oerp, para que
  nada se mande solo a Mercado Libre al conectar la cuenta.
* Precio publicado en pesos enteros (399.01 → 399), ya con IVA.

No modifica meli_oerp. Si se actualiza meli_oerp (-u meli_oerp) el menú
regresa a Ventas: actualizar también este módulo (-u mkt_meli_bridge).
""",
    "author": "Egocor",
    "license": "LGPL-3",
    "category": "Sales",
    "depends": ["mkt_hub", "meli_oerp"],
    "data": ["views/menu.xml"],
    "post_init_hook": "post_init_hook",
    "installable": True,
    "application": False,
}
