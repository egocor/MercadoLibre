{
    "name": "Marketplace Hub - Liverpool",
    "version": "19.0.0.9.0",
    "summary": "Conector de Liverpool Marketplace (Entrada Única) para el hub",
    "description": """
Adaptador de Liverpool para el Marketplace Hub.

* Importación de pedidos (EUREM-11 Consulta de pedidos)
* Datos de paquetes: medidas, peso y número de guías (EUREM-31)
* Aceptación de pedidos (EUREM-21)
* Descarga de guías (EUREM-72 y EUREM-73)
* Ofertas: carga (EUOFER-01), estatus (EUOFER-02), errores (EUOFER-03)
  y conciliación (EUOFER-21)
""",
    "author": "Egocor",
    "license": "LGPL-3",
    "category": "Sales",
    "depends": ["mkt_hub"],
    "data": [
        "views/mkt_channel_views.xml",
        "data/mkt_liverpool_data.xml",
    ],
    "installable": True,
}
