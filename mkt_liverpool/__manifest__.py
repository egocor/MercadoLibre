{
    "name": "Marketplace Hub - Liverpool",
    "version": "19.0.0.1.0",
    "summary": "Conector de Liverpool Marketplace (Entrada Única) para el hub",
    "description": """
Adaptador de Liverpool para el Marketplace Hub.

Fase actual: importación de pedidos (EUREM-11 Consulta de pedidos).
""",
    "author": "Egocor",
    "license": "LGPL-3",
    "category": "Sales",
    "depends": ["mkt_hub"],
    "data": [
        "views/mkt_channel_views.xml",
    ],
    "installable": True,
}
