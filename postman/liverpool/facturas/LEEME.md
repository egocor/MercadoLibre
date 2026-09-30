# Postman · Liverpool Gestión de Facturas (EUFAC)

Base: *Manual Gestión de Facturas EU V2.0*, set de pruebas del seller 8949 y plantilla *Evidencias QA*.

| Archivo | Qué es |
|---|---|
| `Liverpool_QA_TED_LAPIDUS.postman_environment.json` | Environment de QA. La `apikey` es **secreta** y viene vacía |
| `Liverpool_Facturas_EUFAC.postman_collection.json` | EUFAC-04 (consulta) y EUFAC-03 (respuesta), una petición por remisión de prueba |

## Preparar (una sola vez)

1. Postman → **Import** → los dos archivos.
2. Arriba a la derecha, elegir el Environment **Liverpool QA - TED LAPIDUS**.
3. En ese Environment, variable `apikey`, columna **Current value**: pegar la llave de QA. No llenar *Initial value* (esa se sincroniza a la nube de Postman).

## Orden por remisión

```
EUFAC-04 · Por remisión 9000003393   → guarda el estatus (debe ser REQUESTED o CORRECTION)
EUFAC-03 · Responder remisión ...    → elegir PDF en filePdf y XML en fileXml, Send
EUFAC-04 · Por remisión 9000003393   → la prueba confirma que quedó SENT (Contestada)
```

Remisiones del set de pruebas: **9000003393** y **9000003394** (1 SKU), **9000003395** y **9000003396** (2 SKU).

## Revisiones antes de enviar

Cada llamada con error cuenta contra el KPI (99 % sin errores al mes). Si algo falta, la petición **no se envía** y la consola de Postman dice qué falta:

- Environment de QA elegido y `apikey` capturada.
- Ningún parámetro activo vacío (por ejemplo, las fechas).
- EUFAC-03: PDF en `filePdf` y XML en `fileXml`, y la remisión consultada antes con estatus Solicitada o Corrección (lo que pide el manual).
- EUFAC-03 no se puede mandar dos veces seguidas; primero se verifica con EUFAC-04.

Necesita Postman 10.20 o más nuevo (`pm.execution.skipRequest`).

## Evidencias QA (plantilla de Liverpool)

| Campo de la plantilla | De dónde sale |
|---|---|
| ShopID | 6224 |
| Nombre de la tienda | `NOMBRE_TIENDA` del Environment |
| Nombre de la API | EUFAC-04 o EUFAC-03 (tabla "Componentes de integración" del manual) |
| cURL | Botón `</>` de la petición → cURL. **Tapar la apikey** antes de pegarlo |
| Pedidos/SKU de prueba | La remisión de la petición |
| Screenshot | Respuesta + pestaña *Test Results* |

## Lo que el manual no documenta

El cuerpo de la respuesta de EUFAC-03: la colección original de Liverpool trae ejemplos ("success" y "not contain INVOICE associate") sin cuerpo ni código. Por eso solo se revisa el código HTTP y el texto se guarda en la consola.
