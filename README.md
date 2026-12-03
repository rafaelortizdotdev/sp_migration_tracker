# Seguimiento de Migración (Snowflake → Airflow/dbt)

Aplicación web para planificar y dar seguimiento a la migración de objetos de Snowflake (procedimientos almacenados, vistas, tablas) hacia Airflow/dbt.

Construida con **FastAPI**, **SQLAlchemy**, **sqlglot** para el análisis de SQL basado en AST y **D3.js** para la visualización interactiva del grafo de dependencias.

## Inicio rápido

```bash
pip install -r requirements.txt
python import_data.py                          # carga data/lab_dataset.json
uvicorn backend.main:app --reload              # http://127.0.0.1:8000
```

## Acceso, usuarios y roles

Toda la aplicación (tablero, API, `/docs` y archivos estáticos) exige iniciar sesión; solo `/health` y la página `/login` son públicos. El navegador inicia sesión en `/login` (formulario en español, cookie de sesión firmada, `HttpOnly`, `SameSite=Strict`, 12 horas) y cierra sesión con el botón **Cerrar sesión**. Los clientes de la API pueden enviar las mismas credenciales por HTTP Basic.

| Rol | Puede |
|-----|-------|
| **Lector** | Consultar todo: inventario, olas, flujos, grafo, código e historial |
| **Editor** | Lo anterior, y además cambiar estados, dividir y revertir divisiones, y **crear objetos** |
| **Administrador** | Lo anterior, y además **eliminar objetos** y **gestionar usuarios** (crear, cambiar rol, restablecer contraseña, eliminar) |

- Primer administrador: usuario `TRACKER_USER` (por defecto `admin`) y contraseña `TRACKER_PASSWORD`. Si no se define, la aplicación genera una contraseña aleatoria al primer inicio, la guarda en `data/credenciales.txt` (excluido de Git) y la muestra en la consola. Solo se usa cuando aún no existe ningún usuario.
- Los demás usuarios se gestionan en la pestaña **Usuarios** (solo administradores). Siempre queda al menos un administrador y nadie puede eliminar su propio usuario.
- Las contraseñas se guardan con PBKDF2-SHA256 (200.000 iteraciones). Cambiar la contraseña de un usuario cierra sus sesiones abiertas.
- Con Docker Compose la variable `TRACKER_PASSWORD` es obligatoria: `TRACKER_PASSWORD=... docker compose up`
- El historial registra el usuario que inició sesión.
- Fuera de `127.0.0.1`, sirva la aplicación detrás de HTTPS.

### Crear y eliminar objetos desde la aplicación

- **+ Nuevo objeto** (editor o administrador), en la pestaña Inventario: tipo (procedimiento, vista o tabla), nombre, esquema opcional y código de definición (DDL, obligatorio para procedimientos y vistas). El objeto se analiza igual que en la importación y se recalcula todo el inventario: quién llama a quién, las categorías (un procedimiento puede pasar a Híbrido al aparecer el procedimiento que llama) y las referencias a objetos heredados.
- **Eliminar objeto** (administrador), en el visor de código: elimina el objeto, su estado y, si estaba dividido, sus nodos virtuales, y recalcula el inventario. El historial del objeto eliminado se conserva como registro de auditoría, pero nunca se asocia a un objeto creado después.
- **Importar SQL** (editor o administrador), en la pestaña Inventario: elija archivos `.sql` o una carpeta completa (por ejemplo, el script de una base de datos). Primero se muestra una vista previa (cuántos objetos se importarán, por tipo y por esquema, cuáles ya existían y qué sentencias no se incluyen); nada se guarda hasta pulsar **Importar N objetos**. Volver a importar la misma carpeta no duplica nada.
- La importación por línea de comandos (`python import_data.py`) sigue disponible; acepta JSON, un archivo `.sql` o una carpeta (ver [Importación de datos](#importación-de-datos)).

### Esquemas

Cada objeto pertenece a un esquema. El inventario tiene la columna **Esquema**, un filtro **Todos los esquemas** (visible cuando hay más de uno) y, bajo la barra de progreso, una ficha por esquema con su avance ("3 de 8 listos"); al pulsar una ficha se filtra el inventario por ese esquema.

- Un objeto se identifica por su esquema y su nombre. Si el mismo nombre existe en varios esquemas (`STG.VENTAS` y `DW.VENTAS`), cada copia se guarda con el esquema delante, para que tenga su propia fila, estado e historial. Si ya existía `VENTAS` sin prefijo, se renombra a `STG.VENTAS` conservando su estado y su historial, y el historial registra el cambio de nombre.
- Las referencias en el SQL se resuelven así: un nombre calificado (`DW.VENTAS`) apunta al objeto de ese esquema; un nombre simple apunta al único objeto con ese nombre o, si hay varios, al del mismo esquema que el objeto que lo usa (un procedimiento de `STG` que escribe `VENTAS` escribe `STG.VENTAS`). Lo demás queda como tabla externa.
- La columna **Escribe en** y el visor de código muestran el objeto al que se resolvió cada tabla.

### Ejemplo: importar una base de datos

`ejemplos/base_tienda/` contiene el script (inventado) de una base de datos de una tienda en cinco archivos: esquemas `STG`, `DW`, `RPT` y `ADMIN`, 21 objetos (9 tablas, 4 vistas, 8 procedimientos), tablas con el mismo nombre en `STG` y `DW`, un orquestador, un procedimiento híbrido, uno en JavaScript con SQL dinámico, una tabla heredada y sentencias que no se importan (formato de archivo, stage, secuencia, función, rol y permisos).

```bash
rm -f tracker.db                                # empezar con un inventario vacío
python import_data.py ejemplos/base_tienda      # o: uvicorn ... y "Importar SQL" > "Elegir una carpeta"
```

## Arquitectura

```
import_data.py          -> Lee JSON, archivos .sql o una carpeta, ejecuta el analizador (sqlglot) y carga SQLite
evaluate_corpus.py      -> Análisis independiente: ejecuta el analizador e imprime un resumen
backend/
  main.py               -> Aplicación FastAPI y plantillas Jinja2
  auth.py               -> Usuarios, roles, sesiones e inicio de sesión (cookie firmada o HTTP Basic)
  database.py           -> Motor y sesión de SQLAlchemy
  models.py             -> SourceObject, MigrationState, VirtualNode, DAGGroup, ChangeLog, User
  services/
    analyzer.py         -> SQLAnalyzer: análisis con árboles sintácticos (sqlglot) y respaldo con expresiones regulares
    js_sql.py           -> Resolución estática del SQL en procedimientos JavaScript
    inventory.py        -> Crear, importar y eliminar objetos y recalcular el análisis de todo el inventario
    names.py            -> Resolución de nombres entre esquemas (DW.VENTAS, "dw"."ventas", VENTAS)
    sql_files.py        -> Lectura de scripts .sql: división en sentencias, CREATE de objetos y contexto de esquema
  routes/
    sps.py              -> /api/objects (consultar, crear, eliminar), /api/stats, /api/edges, /api/clusters, /api/waves
    virtual_nodes.py    -> /api/nodes/{name}/split, unsplit, split-preview
    users.py            -> /login, /logout, /api/me y /api/users (gestión de usuarios)
    importacion.py      -> /api/import (importar archivos .sql con vista previa)
  frontend/
    templates/
      dashboard.html    -> Tablero de una sola página (D3, Highlight.js), en español
      login.html        -> Página de inicio de sesión
    static/vendor/      -> D3.js v7.9.0, Highlight.js v11.9.0 y Swagger UI incluidos localmente (sin CDN)
tests/
  conftest.py           -> SQLite en memoria con StaticPool
  test_analyzer.py      -> 152 pruebas unitarias (clasificación, extracción, lenguaje, objetos heredados, JavaScript)
  test_api.py           -> 27 pruebas de integración de la API
  test_phase2.py        -> 32 pruebas de división virtual (incl. nodos divididos en todas las vistas)
  test_phase4.py        -> 30 pruebas de olas de migración (incl. flujo de datos), historial y campos de la API
  test_offline.py       -> 5 pruebas de funcionamiento sin conexión (el tablero y /docs no usan la red)
  test_auth.py          -> 48 pruebas de inicio de sesión, sesiones, roles y gestión de usuarios
  test_inventory.py     -> 24 pruebas de creación y eliminación de objetos
  test_robustness.py    -> 40 pruebas de arranque, importador, coherencia del tablero, roles en la interfaz e interfaz en español
  test_schemas.py       -> 32 pruebas de esquemas: nombres repetidos, resolución de referencias, importación y filtros
  test_sql_files.py     -> 23 pruebas de lectura de scripts .sql (división, tipos de objeto, contexto de esquema, codificación)
data/
  lab_dataset.json      -> Conjunto de datos ficticio: 31 procedimientos, 11 vistas, 31 tablas (73 objetos)
ejemplos/
  base_tienda/          -> Script SQL inventado de una base de datos con cuatro esquemas (21 objetos)
```

## Analizador de SQL

Utiliza [sqlglot](https://github.com/tobymao/sqlglot) para el análisis basado en AST del DDL de Snowflake, con un respaldo mediante expresiones regulares para las construcciones que sqlglot no puede procesar (SQL dinámico, cuerpos de procedimientos con `$$` y cuerpos con comillas simples `AS '...'`).

### Detección del lenguaje

Los procedimientos se clasifican según su lenguaje:

| Lenguaje | Detección |
|----------|-----------|
| `javascript` | Cláusula `LANGUAGE JAVASCRIPT` en el DDL |
| `snowflake_scripting` | Marcadores DECLARE/RESULTSET/LET/EXECUTE IMMEDIATE |
| `sql` | Valor predeterminado cuando no se encuentran otros marcadores de lenguaje |

Los procedimientos en JavaScript se resuelven de forma estática (`backend/services/js_sql.py`): se analiza cada valor que pueda llegar a `sqlText` en `snowflake.createStatement` o `snowflake.execute`, ya sea un literal en línea, una variable, una concatenación, un operador ternario, un elemento de un arreglo (`[i]`, `for...of`, `.forEach`, `.push`), una propiedad de un objeto (`m.sql` lee únicamente los objetos que `m` puede ser: los elementos de la lista que recorre, incluidos los agregados con `.push`; si no se puede determinar con certeza, se usan todos los valores `sql:` del cuerpo) o un método simple de cadenas (`.replace`, `.toUpperCase`, ...). Las variables siguen el alcance de JavaScript (funciones, parámetros, bloques `let`/`const`), y los parámetros de una función auxiliar reciben los argumentos de cada llamada (`function run(sql) {...}; run("INSERT ...")`, incluidas las funciones flecha y los métodos de objetos). Los valores que solo se conocen en tiempo de ejecución se convierten en un marcador de posición; las tablas que lo involucran se descartan por completo, nunca se truncan. Un procedimiento se marca como SQL dinámico cuando una sentencia contiene dicho marcador o se arma en tiempo de ejecución a partir de partes que no son literales. Si la resolución llegara a fallar, el procedimiento recurre a los literales `sqlText` en línea.

### Clasificación de objetos

**Procedimientos** (7 categorías, en orden de prioridad):

| Categoría | Criterios | Destino de migración |
|-----------|-----------|----------------------|
| ETL Control (Control ETL) | Referencias a BATCH_ID/JOB_ID + palabras clave de planificación | Metadatos de Airflow |
| Scheduler (Planificador) | Punto de entrada raíz + palabras clave de planificación | Raíz del DAG de Airflow |
| Utility (Utilitario) | Es llamado por 2 o más procedimientos, no llama a ninguno y no mueve datos (nunca lee y escribe tablas a la vez) | Macro compartida de dbt |
| Orchestrator (Orquestador) | Llama a procedimientos, sin SQL directo | DAG de Airflow |
| Transformation (Transformación) | SQL puro, sin llamadas | Modelo de dbt |
| Hybrid (Híbrido) | Tiene tanto llamadas como SQL | Airflow + dbt |
| Unknown (Desconocido) | Sin operaciones clasificables | Revisar |

**Vistas** (6 categorías): Simple View (Vista simple), Join View (Vista de combinación), Aggregation View (Vista de agregación), Nested View (Vista anidada), Materialized (Materializada), Unknown (Desconocido)

**Tablas**: Table (Tabla)

### Indicador de objeto heredado

Lo heredado se registra como un indicador booleano (`is_legacy`) con una cadena que explica el motivo, y no como una categoría que sustituye a las demás. Así se conserva la categoría estructural real y, al mismo tiempo, se marcan los objetos ubicados en los esquemas DEV/BAK/JUNK. `references_legacy` señala los objetos que dependen de objetos con nombres heredados.

Los patrones de objetos heredados son configurables mediante `SQLAnalyzer.LEGACY_PATTERNS`.

### Extracción

- **Tablas leídas**: FROM/JOIN mediante el recorrido de `exp.Table` en el AST
- **Tablas escritas**: destinos de INSERT/UPDATE/DELETE/MERGE/TRUNCATE (MERGE se cuenta una sola vez)
- **Llamadas**: resolución de las sentencias CALL contra el inventario conocido
- **Fuentes de vistas**: tablas de origen de la consulta de CREATE VIEW
- **SQL dinámico**: detección de EXECUTE IMMEDIATE

## Endpoints de la API

| Método | Ruta | Descripción |
|--------|------|-------------|
| GET | `/api/objects` | Lista los objetos (filtros: `object_type`, `category`, `status`, `schema`, `search`) |
| GET | `/api/objects/{name}` | Detalle del objeto con DDL, lenguaje e indicadores de objeto heredado |
| POST | `/api/objects` | Crea un objeto y recalcula el inventario (editor) |
| DELETE | `/api/objects/{name}` | Elimina un objeto y sus nodos virtuales (administrador) |
| POST | `/api/import` | Importa archivos `.sql` (`{files: [{name, content}], dry_run}`); con `dry_run` solo devuelve la vista previa (editor) |
| PATCH | `/api/objects/{name}/status` | Actualiza el estado de migración (editor) |
| GET | `/api/objects/{name}/history` | Entradas del historial de cambios de un objeto |
| GET | `/api/stats` | Conteos por tipo, categoría, estado y esquema (`by_schema`) |
| GET | `/api/edges` | Aristas del grafo: llamadas entre procedimientos, lecturas y escrituras |
| GET | `/api/clusters` | Objetos huérfanos agrupados por tabla de destino |
| GET | `/api/waves` | Olas de orden de migración (ordenamiento topológico con detección de ciclos; quienes escriben una tabla van antes de quienes la leen) |
| GET | `/api/sps` | Lista de procedimientos con compatibilidad hacia atrás |
| POST | `/api/nodes/{name}/split` | Divide un procedimiento híbrido en nodos virtuales ORCH + LOGIC (editor) |
| POST | `/api/nodes/{name}/unsplit` | Revierte la división (editor) |
| GET | `/api/nodes/{name}/split-preview` | Vista previa del resultado de la división |
| GET | `/api/virtual-nodes` | Lista los nodos virtuales |
| GET | `/api/me` | Usuario actual y su rol |
| GET, POST | `/api/users` | Lista y crea usuarios (administrador) |
| PATCH, DELETE | `/api/users/{username}` | Cambia el rol o la contraseña, o elimina un usuario (administrador) |

## Tablero

Aplicación de una sola página con cuatro pestañas, más **Usuarios** para los administradores. La cabecera muestra el usuario, su rol y el botón para cerrar sesión; los controles que el rol no permite no se muestran (o aparecen desactivados con su explicación). La interfaz está en español; la API conserva sus valores internos en inglés (categorías y estados) para mantener la compatibilidad.

1. **Inventario** — tabla con búsqueda, filtros (incluido el esquema), avance por esquema, importación de SQL, con insignias de lenguaje, indicadores de objeto heredado y de SQL dinámico, edición del estado en línea y una ventana con el visor de código que incluye los controles de división y el historial de cambios
2. **Orden de migración** — visualización topológica por olas que muestra qué objetos pueden migrarse en paralelo, con detección de ciclos. Un objeto queda después de lo que llama y lee, y después de los procedimientos que escriben las tablas que lee (flujo de datos), de modo que cada ola pueda validarse contra datos ya migrados; una arista de flujo de datos que cerraría un ciclo se descarta, por lo que solo las llamadas y las referencias pueden formar un ciclo reportado
3. **Flujos (DAG)** — cadenas de orquestación y grupos de tablas huérfanas
4. **Grafo de dependencias** — grafo dirigido por fuerzas de D3.js con zoom, desplazamiento y arrastre, colores por categoría y conmutadores de dependencias

## Evaluación del corpus

Ejecute el analizador sobre cualquier conjunto de datos sin importarlo a una base de datos:

```bash
python evaluate_corpus.py                      # uses data/lab_dataset.json
python evaluate_corpus.py path/to/data.json    # custom dataset
```

Imprime la distribución por categoría, la distribución por lenguaje, los métodos de análisis, los conteos de objetos heredados, las aristas del grafo de dependencias y los orquestadores raíz.

## Pruebas

```bash
pip install pytest httpx2
python -m pytest tests/ -v
```

413 pruebas distribuidas en 10 archivos que cubren el inicio de sesión, la importación de scripts .sql, los esquemas, los roles, la gestión de usuarios, la creación y eliminación de objetos, la clasificación del analizador, los endpoints de la API, la división virtual, las olas de migración, el historial de cambios, los campos de lenguaje y de objetos heredados, el funcionamiento sin conexión y la robustez del arranque.

## Importación de datos

Acepta scripts SQL o JSON:
- **Archivo `.sql` o carpeta** (se recorren las subcarpetas en orden alfabético): se importan `CREATE [OR REPLACE] PROCEDURE`, `VIEW` (también `SECURE` y `MATERIALIZED`) y `TABLE` (también `TRANSIENT`, `TEMPORARY`, `DYNAMIC`). El esquema sale del nombre calificado o del último `USE SCHEMA`/`USE BASE.ESQUEMA`/`CREATE SCHEMA` del mismo archivo (`USE ROLE` y `USE WAREHOUSE` no lo cambian). Se reconocen los comentarios `--`, `//` y `/* */`. Los demás `CREATE` (funciones, stages, secuencias, ...) se cuentan como no incluidos y el resto de sentencias se ignora. El cuerpo de un procedimiento debe ir entre `$$`; si no, se avisa y se omite. Los archivos se leen como UTF-8 o, si no lo son, como Windows-1252 (con aviso)
- **JSON multiobjeto**: `[{name, object_type, ddl, schema_name}, ...]`
- **JSON de SP heredado**: `[{sp_name, ddl, status}, ...]` (compatible con versiones anteriores)

```bash
python import_data.py path/to/data.json
python import_data.py path/to/script.sql
python import_data.py path/to/carpeta
```

Los objetos que ya existen (mismo esquema, nombre y tipo) se omiten, por lo que importar dos veces no duplica nada. Un objeto con el mismo esquema y nombre que otro de distinto tipo (por ejemplo, una tabla y un procedimiento) no se importa y se avisa en el informe. El informe muestra lo importado por tipo y por esquema, los cambios de nombre por esquemas repetidos y lo que no se incluyó.

## Tecnologías utilizadas

- **Backend**: FastAPI, SQLAlchemy, SQLite (listo para PostgreSQL), Pydantic
- **Análisis**: sqlglot (análisis AST con el dialecto de Snowflake)
- **Frontend**: Jinja2, D3.js v7.9.0, Highlight.js v11.9.0, Swagger UI 5.17.14 (incluidos localmente, sin CDN)
- **Pruebas**: pytest, FastAPI TestClient
