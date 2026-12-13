# API de block explorer

Luracoin incluye una API HTTP pública y de solo lectura pensada para construir
block explorers, paneles de estado y herramientas de consulta. La API se
ejecuta con FastAPI dentro de los comandos `node` y `mine`, pero está separada
del RPC privado de la wallet: no usa ni expone `rpc.token` y no contiene rutas
de escritura.

La funcionalidad está dividida deliberadamente en dos niveles:

- **API core:** está habilitada por defecto, consulta los almacenes canónicos
  del full node y no crea una base de datos adicional.
- **Índice de explorer:** es una proyección SQLite desnormalizada, opcional y
  reconstruible. Añade consultas históricas, rankings y agregados que serían
  demasiado costosos para todos los full nodes.

## Inicio rápido

Un nodo de testnet arranca la API core en loopback automáticamente:

```sh
luracoin node --network testnet
```

Sus interfaces de consulta son:

- Swagger UI: `http://127.0.0.1:18000/docs`
- ReDoc: `http://127.0.0.1:18000/redoc`
- OpenAPI JSON: `http://127.0.0.1:18000/openapi.json`
- Estado: `http://127.0.0.1:18000/api/v1/status`

Los puertos predeterminados dependen de la red:

| Red | Puerto del explorer |
|---|---:|
| mainnet | 8000 |
| testnet | 18000 |
| devnet | 28000 |

La [mainnet privada](PRIVATE_MAINNET.md) requiere el manifiesto y el hash de
génesis propios de la cadena. Conserva los que ya uses. Las órdenes de
testnet siguientes son ejemplos aislados para probar una instalación nueva.

Para crear y poblar el índice histórico:

```sh
luracoin node --network testnet --explorer-index
```

La primera ejecución crea `<data-dir>/explorer.sqlite3`, indexa en segundo
plano los bloques existentes y después sigue la punta de la cadena. Las rutas
core continúan disponibles durante todo el backfill.

## Configuración

`node` y `mine` aceptan las mismas opciones:

| Opción CLI | Variable de entorno | Valor predeterminado | Efecto |
|---|---|---|---|
| `--explorer-api` / `--no-explorer-api` | `LURACOIN_EXPLORER_API` | `true` | Activa o desactiva toda la API. |
| `--explorer-host`, `--api-host` | `LURACOIN_EXPLORER_HOST` | `127.0.0.1` | Dirección de escucha. |
| `--explorer-port`, `--api-port` | `LURACOIN_EXPLORER_PORT` | Según la red | Puerto de escucha. |
| `--explorer-index` / `--no-explorer-index` | `LURACOIN_EXPLORER_INDEX` | `false` | Crea, rellena y sigue el índice SQLite. |
| `--explorer-mempool` | — | `false` | Activa el muestreo local de transferencias pendientes. |
| `--explorer-feed-only` | — | `false` | Limita el servidor a `/chain/`. Requiere `--explorer-index`. |
| `--explorer-db` | `LURACOIN_EXPLORER_DB` | `<data-dir>/explorer.sqlite3` | Ruta de la proyección SQLite. |
| — | `LURACOIN_EXPLORER_INDEX_INTERVAL` | `2` segundos | Intervalo base entre pasadas del indexador. |

Ejemplo equivalente mediante variables de entorno:

```sh
export LURACOIN_EXPLORER_API=true
export LURACOIN_EXPLORER_INDEX=true
export LURACOIN_EXPLORER_PORT=19000
luracoin node --network testnet
```

El CLI no carga `.env` automáticamente. Las variables deben exportarse en la
shell o inyectarse mediante el gestor de procesos o contenedores utilizado.
Cuando se especifica una opción CLI, esta prevalece sobre el valor que sirvió
como predeterminado desde el entorno.
`--explorer-index` requiere que la API esté activa; combinarlo con
`--no-explorer-api` se rechaza como una configuración contradictoria.

## Endpoints

Todos los importes monetarios se expresan en **lurashis** y se devuelven como
strings decimales para no perder precisión al consumirlos desde JavaScript:
`1 LURA = 100.000.000 lurashis`. El contrato exacto de cada respuesta está
disponible en `/openapi.json` en el modo normal.

### Disponibles sin SQLite

| Método y ruta | Descripción |
|---|---|
| `GET /health` | Salud del proceso y red configurada. |
| `GET /api/v1/status` | Altura, punta, sincronización, capacidades y progreso del índice. |
| `GET /api/v1/mempool` | Muestra de pagos pendientes si se activó `--explorer-mempool`. |
| `GET /api/v1/features` | Disponibilidad de la API core y del índice. |
| `GET /api/v1/blocks` | Bloques canónicos, del más reciente al más antiguo. |
| `GET /api/v1/blocks/{height-or-hash}` | Resumen de un bloque por altura o hash. |
| `GET /api/v1/blocks/{height-or-hash}/transactions` | Transacciones paginadas de un bloque. |
| `GET /api/v1/transactions/{txid}` | Transacción confirmada por ID. |
| `GET /api/v1/addresses/{address}` | Balance y nonce canónicos actuales. |

`GET /api/v1/blocks` acepta `limit`, `offset` y `before_height`. Su `limit`
máximo es 10 y cada bloque se carga por separado para mantener acotada la
memoria. El detalle del bloque no incluye todas sus transacciones: deben
solicitarse mediante la subruta paginada, cuyo `limit` máximo es 100.
Para recorrer bloques hacia atrás sin depender de un offset creciente, usa el
`pagination.next_before_height` de una respuesta como `before_height` de la
siguiente petición.

### Disponibles con el índice listo

| Método y ruta | Descripción |
|---|---|
| `GET /api/v1/transactions` | Feed histórico de transacciones. |
| `GET /api/v1/addresses` | Direcciones ordenadas por balance. |
| `GET /api/v1/addresses/{address}/transactions` | Historial completo de una dirección. |
| `GET /api/v1/stats` | Totales de bloques, transacciones, direcciones, fees, transferencias y recompensas. |

Las colecciones indexadas aceptan `limit` y `offset`, con un `limit` máximo de
100 en la API pública. Las respuestas incluyen siempre un objeto `pagination`
con `limit`, `offset`, `count` y, cuando está disponible, `total`.

Ejemplos:

```sh
curl -s http://127.0.0.1:18000/api/v1/blocks?limit=5
curl -s http://127.0.0.1:18000/api/v1/blocks/0
curl -s http://127.0.0.1:18000/api/v1/blocks/0/transactions?limit=25
curl -s http://127.0.0.1:18000/api/v1/stats
```

## Estado del índice y errores esperables

`GET /api/v1/status` y `GET /api/v1/features` exponen el estado del índice:

```json
{
  "enabled": true,
  "ready": false,
  "state": "building",
  "indexed_height": 1249,
  "target_height": 5000,
  "progress": 24.99
}
```

Los estados normales son:

| Estado | Significado |
|---|---|
| `disabled` | No se solicitó el índice y no se abre SQLite. |
| `building` | Se está realizando el backfill o alcanzando la punta. |
| `ready` | El índice alcanzó la altura canónica observada. |
| `error` | La última pasada falló; el nodo continúa y el indexador reintentará. |

Una ruta indexada que todavía no puede responder devuelve HTTP `503` con uno
de estos errores JSON:

- `explorer_index_disabled`
- `explorer_index_building`
- `explorer_index_error`
- `explorer_index_unavailable`

Las rutas core no dependen de este estado. Los IDs o direcciones mal formados
devuelven `400`, los bloques o transacciones inexistentes devuelven `404`, y
FastAPI devuelve `422` si un parámetro de query no satisface su tipo o límites.

No debe confundirse `status.ready`, que describe si el nodo está preparado,
con `status.index.ready`, que indica si SQLite alcanzó la punta observada. El
objeto `capabilities` permite comprobar directamente qué familias de consultas
pueden atenderse en ese momento.

## Qué almacena SQLite

La fuente de verdad sigue siendo la cadena canónica mantenida en los ficheros
de bloques y RocksDB. SQLite solo contiene una proyección para consultas:

- cabeceras y métricas resumidas de bloques;
- localización y campos públicos de transacciones;
- balances, actividad y totales agregados por dirección;
- relación entre direcciones y transacciones;
- estadísticas globales acumuladas;
- metadatos de esquema, red, cadena y progreso.

No se copian los bloques raw, firmas de desbloqueo ni material privado. Los
valores monetarios se almacenan como texto decimal para cubrir todo el rango
`uint64`. SQLite utiliza WAL y transacciones por bloque, por lo que también
pueden existir temporalmente los ficheros auxiliares `explorer.sqlite3-wal` y
`explorer.sqlite3-shm`.

La base puede crecer más que los bloques originales porque desnormaliza las
relaciones necesarias para búsquedas y rankings. Por eso su activación es
explícita. Construir `ExplorerIndex` no toca el sistema de ficheros; la base y
su directorio solo se crean cuando el servicio indexado se inicializa.

RocksDB conserva además el índice compacto canónico que ya utiliza el RPC de
wallet para localizar transacciones e historiales. Esta versión no lo vuelve
opcional: el flag controla únicamente la proyección SQLite ampliada.

## Backfill, reinicios y divergencias

El indexador procesa y confirma un bloque cada vez. Si el proceso se detiene a
mitad de un bloque, esa transacción SQLite se revierte y el siguiente arranque
reanuda desde el último bloque completo. Después del backfill consulta la punta
periódicamente y añade únicamente los bloques nuevos.

Antes de continuar valida la versión del esquema, `network`, `chain_id` y el
último bloque indexado. Una base perteneciente a otra red se rechaza para evitar
mezclar datos. Si el prefijo previamente indexado pertenece a la misma red pero
ya no coincide con la cadena canónica local, la proyección se reconstruye desde
la fuente de verdad. Un fallo del indexador nunca invalida un bloque ni detiene
el full node; los reintentos usan espera exponencial, con un máximo de 60
segundos.

Para reconstruir manualmente el índice, detén primero el nodo y mueve a una
copia de seguridad, como una unidad, `explorer.sqlite3` y sus posibles ficheros
`-wal` y `-shm`. Al arrancar de nuevo con `--explorer-index`, Luracoin creará
una proyección nueva desde la cadena canónica. Todavía no existe un comando
independiente `reindex`.

## Tamaño serializado y mempool

Para probarlo desde una copia limpia del repositorio necesitas Python 3.10
a 3.12 y una instancia de Redis local con la base seleccionada reservada a
Luracoin. El propio nodo proporciona estas métricas. Puedes consultarlas sin
crear una wallet, minar ni instalar un gestor de minería. Instala el paquete
en un entorno virtual y arranca un nodo de prueba en loopback. El mismo
conjunto de opciones funciona con `mine`.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/luracoin node --network testnet --host 127.0.0.1 --no-discovery \
  --explorer-index --explorer-mempool
```

En otra terminal, comprueba los datos tras el primer muestreo y la indexación.

```sh
curl -fsS http://127.0.0.1:18000/api/v1/status
curl -fsS http://127.0.0.1:18000/api/v1/blocks/0
curl -fsS http://127.0.0.1:18000/api/v1/stats
curl -fsS http://127.0.0.1:18000/api/v1/mempool
```

Cada resumen devuelve `size_bytes`, incluso sin SQLite. El protocolo actual
ocupa 118 bytes de cabecera y 213 por transacción, incluida la recompensa.
El génesis mide 331 bytes. Un bloque con una recompensa y dos pagos mide 757.
Estas cifras excluyen los prefijos del fichero, SQLite, RocksDB y la mempool.

El índice guarda `chain_bytes` por altura, desde el génesis hasta ese bloque
inclusive. En la lista y el detalle se consulta por hash. En `status` solo se
incluye si el hash de la punta tiene medida. `capabilities.chain_size` refleja
esa disponibilidad. En `stats` el total corresponde a `indexed_block_id`.
El cálculo usa contadores incrementales y cada consulta evita sumar el
historial. El primer arranque con un índice v1 rellena los acumulados de
v2 por páginas de 1.000 filas en una transacción. Prevé espacio para el WAL.
Si falla, conserva el índice anterior y comprueba la red y la integridad.
Para volver a un binario v1 conserva una copia v1 en frío o reconstruye el
índice derivado con ese binario. La cadena canónica permanece intacta.

La mempool es local y puede variar entre nodos. Se activa por separado,
incluso sin índice. `capabilities.mempool` indica si está habilitada.
Un lector en segundo plano toma una muestra aproximadamente cada cinco
segundos. Los visitantes comparten esa muestra. Las consultas HTTP no
lanzan exploraciones de Redis ni firman o envían pagos.

| Campo | Significado |
|---|---|
| `available` | La muestra es válida para la punta indicada. |
| `sampled_at` | Segundos Unix al concluir la lectura. |
| `tip_id` | Hash del bloque al que corresponde la muestra. |
| `pending_count` | Número de transferencias pendientes observadas. |
| `items` | Hasta 128 transferencias por comisión descendente y luego por ID ascendente. Cada elemento contiene solo `id`, `amount` y `fee`. |

Los importes y comisiones son cadenas decimales en lurashis. Una muestra
válida puede tener cero elementos. Una transferencia pendiente puede
desaparecer antes de confirmarse. Los identificadores, importes y horarios
permiten correlaciones. Activa la función solo si aceptas compartirlos.

El lector acota la carga a 4.096 claves en la base, 2.048 candidatos y 128
pasadas de SCAN. Lee por lotes de 128 con un presupuesto de dos segundos
entre lotes. Descarta duplicados, reservas sin pago, pagos ya confirmados y
operaciones sin su reserva de secuencia. Si se agota el presupuesto, falta
Redis, hay registros no válidos, cambia la punta o la muestra alcanza los
45 segundos, la ruta normal devuelve HTTP 503 con `mempool_unavailable`.
Sin el flag devuelve 503 con `mempool_disabled`. Para escalar por encima
del límite se requiere un índice de pendientes más grande o incremental.
El límite de lectura no modifica la admisión ni las reglas de consenso.

## Integración con el frontend público

Para servir solo el contrato de lectura de la web, detén el proceso del
ejemplo anterior y arráncalo con la opción adicional. Mantén el puerto
P2P en loopback y Redis y RPC fuera de cualquier proxy público.

```sh
.venv/bin/luracoin node --network testnet --host 127.0.0.1 --no-discovery \
  --explorer-index --explorer-mempool --explorer-feed-only
```

| Petición GET | Respuesta |
|---|---|
| `/chain/status` | Red, ID de cadena, génesis, altura, hash, bytes acumulados, último seguimiento correcto del índice y estado de la muestra. |
| `/chain/blocks?before=N` | Hasta 20 resúmenes recientes con altura menor que N. Al omitir el parámetro comienza por la punta. |
| `/chain/blocks/{altura-o-hash}` | Resumen con tamaños y dificultad en formato entero. |
| `/chain/blocks/{altura}/transactions?start=N` | Hasta 20 transacciones desde la posición N, incluida. La posición cero es la recompensa o asignación inicial. |
| `/chain/transactions` | Hasta 20 transacciones confirmadas recientes. |
| `/chain/transactions/{id}` | ID, altura, posición, tipo, importe y comisión de una transacción confirmada. |
| `/chain/mempool` | Muestra de pendientes o `{"available":false}` mientras no haya muestra válida. |

Este cliente mínimo lee el último bloque y comprueba que la muestra y el
estado corresponden a la misma punta. Con el nodo de ejemplo aislado y sin
pagos, tras el primer muestreo debería mostrar altura 0, 331 bytes de bloque,
331 bytes acumulados y 0 pendientes.

```python
import json
from urllib.request import urlopen

def read(path):
    with urlopen("http://127.0.0.1:18000/chain/" + path, timeout=3) as response:
        return json.load(response)

status = read("status")
block = read("blocks/" + status["tip_id"])["block"]
pool = read("mempool")
pending = "sin muestra"
if pool["available"] and pool["tip_id"] == block["id"]:
    pending = pool["pending_count"]
print(block["height"], block["size_bytes"], block["chain_bytes"], pending)
```

Este modo utiliza el mismo índice. Durante el arranque y ante errores de
seguimiento puede devolver 503. Omite las direcciones, firmas, claves
públicas y secuencias de pago. Desactiva las rutas normales del explorador,
Swagger y OpenAPI en ese puerto. La base SQLite completa sigue conteniendo
direcciones y debe mantenerse privada. Este modo filtra respuestas dentro
del proceso del nodo. Para aislar procesos en un entorno público, usa una
proyección separada con los mismos campos y restringe los permisos del
servidor HTTP. El RPC privado conserva su propio puerto y autenticación.

La web de producción comprueba mainnet, el ID 0 y el génesis fijado. Para
conectar una instancia a tu propia mainnet configura `PUBLIC_CHAIN_ORIGIN`
con el origen HTTPS sin barra final y `PUBLIC_CHAIN_PIN` con el SHA-256
hexadecimal del ID de génesis ASCII en minúsculas sin salto de línea.
Verifica ese ID con una copia de confianza. La API puede servir otras redes
para clientes propios. El frontend de mainnet rechazará sus datos.

### Publicación opcional del bloque completo

Para un explorador abierto, el [exportador de bloques confirmados](../deploy/explorer/CONFIRMED_BLOCKS.md)
genera ficheros binarios para `GET /chain/raw/{hash}`. El navegador puede
comprobar su identificador y mostrar todos los bytes, incluidas las direcciones
y las firmas. Solo activa esa publicación si aceptas que cualquiera pueda
conservar esos datos y relacionar pagos. El exportador usa el índice local,
funciona separado del servidor HTTP y deja intactos los modos anteriores.

## Exposición y límites de seguridad

El bind predeterminado `127.0.0.1` evita la exposición accidental. La API es
read-only, no requiere autenticación y permite peticiones CORS `GET` desde
cualquier origen, por lo que `--explorer-host 0.0.0.0` debe ser una decisión
operativa explícita. Para publicarla en Internet utiliza un reverse proxy con
TLS, límites de peticiones, límites de respuesta, timeouts y observabilidad.
El servidor no incorpora rate limiting ni cuotas de disco para SQLite.

La API informa `confirmations` como profundidad observada en la cadena local.
No representa finalidad: Luracoin todavía no implementa selección de cadena
por trabajo acumulado ni reorganizaciones.
