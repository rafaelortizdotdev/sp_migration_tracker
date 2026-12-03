# Registro de cambios

## Importación de SQL y esquemas

- **Importar SQL** en el inventario (editor o administrador): archivos `.sql` o una carpeta completa, con vista previa (objetos por tipo y por esquema, los que ya existían, cambios de nombre, sentencias no incluidas); nada se guarda hasta confirmar. Endpoint `POST /api/import` con `dry_run`
- `import_data.py` acepta además un archivo `.sql` o una carpeta; el informe está en español e incluye el desglose por esquema
- Lectura de scripts: división en sentencias que respeta `$$`, cadenas y comentarios; `CREATE PROCEDURE/VIEW/TABLE` con sus variantes; esquema desde el nombre calificado o `USE SCHEMA`/`CREATE SCHEMA` (por archivo); identificadores sin comillas en mayúsculas como en Snowflake; archivos UTF-8 (con o sin BOM) o Windows-1252; procedimientos sin `$$` se avisan y se omiten
- Esquemas: columna **Esquema**, filtro por esquema, fichas de avance por esquema que filtran al pulsarlas, `schema` en `/api/objects` y `by_schema` en `/api/stats`
- Nombres repetidos en varios esquemas: cada copia se guarda como `ESQUEMA.NOMBRE`; un objeto existente se renombra conservando su estado y su historial, y el historial registra el cambio de nombre. Crear un objeto que ya existe en el mismo esquema responde 409
- Las referencias se resuelven por esquema: un nombre simple compartido por varios esquemas apunta al del mismo esquema que quien lo usa; un nombre calificado nunca apunta a otro esquema. Se aplica a llamadas, lecturas, escrituras, olas, grafo, grupos y referencias a objetos heredados; **Escribe en** y el visor muestran el nombre resuelto (y ahora se escapan)
- Analizador: un `BEGIN ... END` de Snowflake Scripting ya no oculta la primera sentencia; `SELECT ... INTO :variable` ya no cuenta la variable como tabla; `COPY INTO` e `INSERT OVERWRITE INTO` se reconocen como escrituras (`COPY INTO @stage` no)
- `ejemplos/base_tienda/`: script inventado de una base de datos con cuatro esquemas y 21 objetos para demostrar la importación
- Los grupos de la pestaña Flujos se agrupan por la tabla resuelta: `STG.VENTAS` y `DW.VENTAS` forman grupos distintos, y cada grupo lleva el nombre del objeto del inventario
- Lectura de scripts: `USE ROLE`/`USE WAREHOUSE` ya no borran el esquema en curso; se reconocen los comentarios `//`
- Un objeto con el mismo esquema y nombre que otro de distinto tipo no se importa y se informa como conflicto (antes se informaba como "ya existía"); al renombrar un objeto dividido también se renombran sus nodos virtuales
- Conjunto de datos de ejemplo: el análisis (objetos, categorías, aristas, olas, división) no cambia; los grupos de Flujos tienen los mismos miembros y ahora se rotulan con el nombre del objeto (`FACT_SALES` en lugar de `DW.FACT_SALES`)
- Verificado en Chrome, Firefox y WebKit, en escritorio y en teléfono: importar la carpeta, vista previa, confirmación, fichas y filtro de esquema, historial "(importación)", olas con nombres calificados, reimportación sin duplicados
- Pruebas: 413 en total (32 de esquemas, 23 de lectura de scripts .sql)

## Usuarios, roles, creación y eliminación de objetos

- Inicio de sesión con página propia (`/login`) y botón **Cerrar sesión**; reemplaza el cuadro de HTTP Basic del navegador (HTTP Basic sigue aceptándose para clientes de la API). Sin sesión, las páginas redirigen a `/login` y la API responde 401 en español
- Tres roles, cada uno incluye al anterior: **Lector** (consulta), **Editor** (estados, división, creación de objetos) y **Administrador** (eliminación de objetos y gestión de usuarios). La API los aplica con 403 y un mensaje que explica el rol requerido; el tablero oculta o desactiva lo que el rol no permite
- Pestaña **Usuarios** (administradores): crear usuarios, cambiar el rol, restablecer la contraseña y eliminar; siempre queda al menos un administrador y nadie puede eliminarse a sí mismo. Contraseñas con PBKDF2-SHA256; cambiar una contraseña cierra las sesiones de ese usuario
- **+ Nuevo objeto**: crea procedimientos, vistas o tablas desde la interfaz; se analizan igual que en la importación y se recalcula todo el inventario (llamadas, llamadores, categorías, referencias a objetos heredados)
- **Eliminar objeto**: elimina un objeto, su estado y sus nodos virtuales y recalcula el inventario; los nodos virtuales no se eliminan directamente (se revierte la división). El historial del objeto eliminado se conserva para auditoría, pero nunca se asocia a un objeto nuevo que reutilice su identificador
- El historial registra creaciones y eliminaciones con el usuario que las hizo
- `.gitignore` excluye la clave de sesión generada (`data/clave_sesion.txt`)
- Los errores de validación de la API (campo faltante, tipo incorrecto, JSON inválido) también se responden en español
- Pruebas: 357 en total (47 de usuarios y roles, 24 de creación y eliminación)

## Autenticación

- Toda la aplicación exige usuario y contraseña (HTTP Basic): tablero, API, `/docs`, `/openapi.json` y archivos estáticos; solo `/health` es público
- Credenciales en `TRACKER_USER` (por defecto `admin`) y `TRACKER_PASSWORD`; sin contraseña definida se genera una aleatoria al primer inicio, se guarda en `data/credenciales.txt` y se muestra en la consola (una contraseña definida por variable nunca se imprime)
- El historial registra el usuario que inició sesión, no el nombre que envía el cliente
- Docker Compose exige `TRACKER_PASSWORD`; `.gitignore` excluye las credenciales y las copias de la base de datos
- Pruebas: 303 en total (26 de autenticación)

## Interfaz en español

- Todo el texto visible está en español: tablero (pestañas, filtros, tabla, visor de código, historial, grafo, confirmaciones y errores), explicaciones del analizador, mensajes de error de la API, descripciones de Swagger, importador y `evaluate_corpus.py`
- La API conserva sus valores internos en inglés (`Transformation`, `Not Started`, ...); el tablero los muestra traducidos
- Prueba nueva que impide que vuelva a aparecer texto en inglés en el tablero
- Explicaciones con concordancia de número ("1 operación", "3 operaciones"); fechas del historial en formato local español; el grupo de objetos sin tabla destino se muestra como "Sin tabla destino"
- Pruebas: 277 en total

## Ronda final: flujo de datos, regla de Utilitario, objetos en JS

- Las olas siguen el flujo de datos: un procedimiento que escribe una tabla ahora migra antes que todo objeto que la lee (antes, una vista y el cargador que llena su tabla podían quedar en la misma ola). Las llamadas y las referencias siguen siendo un orden estricto; una arista de flujo de datos que cerraría un ciclo se descarta en lugar de crear uno, y una llamada siempre prevalece sobre el flujo de datos
- Utilitario: un procedimiento que lee tablas y escribe tablas (un cargador) nunca es Utilitario, sin importar cuántos lo llamen; los que registran bitácoras y las verificaciones de solo lectura siguen siéndolo
- JS: `m.sql` lee únicamente los objetos que `m` puede ser (una variable de objeto, un elemento de lista mediante `[i]`, `for...of`, `.forEach`, `.push`), de modo que un `{sql: ...}` sin usar en otra parte del cuerpo ya no agrega tablas; un operador de propagación (spread), una clave calculada, un método, `xs[i] = ...`/`unshift`/`splice`, o cualquier asignación a la propiedad recurre a todos los valores, como antes. Ahora también se lee `o['sql'] = ...`
- Verificado, fuera del conjunto de pruebas: 9.000 programas generados de objetos/listas (sin filtraciones desde listas sin usar, sin fallos) y otros 9.000 programas JS más generales; verificación de escala con 2.200 objetos, el endpoint de olas tan rápido como antes
- Conjunto de datos de ejemplo: SP_LOAD_FACT_INVENTORY pasa de Utilitario a Transformación; las olas 31/30/6/3/3 pasan a ser 31/13/9/4/10/3/3; las aristas y los indicadores de SQL dinámico no cambian
- Pruebas: 270 en total

## Ronda 5: compatibilidad entre navegadores, documentación de la API, revisión adversarial

- Estado: guardar el estado que un objeto ya tiene ya no escribe una entrada de historial "Migrated → Migrated" (la respuesta indica `"changed": false`)
- API: un objeto cuyo nombre termina en `/history` (por ejemplo `REPORT/history`) se abre a sí mismo en lugar de devolver el historial de `REPORT`; la ruta sin procesar distingue `%2F` de un `/` real
- División: una línea que solo menciona `CALL` dentro de un mensaje o comentario permanece en el nodo LOGIC (una sola regla, `SQLAnalyzer.is_call_line`, para la división, la vista previa y la detección de llamadas)
- Inventario: las filas virtuales muestran por qué su estado está bloqueado ("Dividido de X: revierta la división para cambiarlo") como texto, y no solo al pasar el cursor
- Verificado, fuera del conjunto de pruebas: recorrido completo, grafo táctil y nombres hostiles en Chrome, Firefox y WebKit (el motor de Safari), sin errores y con resultados idénticos; "Try it out" de Swagger (GET, PATCH con cuerpo, un nombre con `/`) funciona sin conexión en los tres; 9.000 procedimientos JS generados: sin fallos, sin recurrir al respaldo, sin tablas inventadas, truncadas ni comentadas
- Conjunto de datos de ejemplo: sin cambios en el análisis (73/73)
- Pruebas: 245 en total

## Funciones auxiliares, nombres con '/', grafo táctil

- JS: los parámetros de una función auxiliar reciben los argumentos de cada llamada (`function run(sql)`, `const exec = (q) => ...`, `obj.go = function (q)`), de modo que el SQL que pasa por una función auxiliar se analiza; las funciones flecha con cuerpo de expresión también son ámbitos; una función auxiliar que nunca se llama sigue siendo dinámica
- SQL: un `CALL` dentro de un literal de cadena cuenta solo cuando la cadena es en sí una sentencia CALL (`EXECUTE IMMEDIATE 'CALL ...'`); `'step 3: CALL X failed'` es texto
- API: los nombres de objetos pueden contener `/` (`/objects/{name:path}`, split, unsplit, preview, history); antes, tales objetos devolvían 404
- Grafo en pantallas táctiles: el primer toque muestra el resumen del nodo ("Toque de nuevo para abrir"), un segundo toque abre el código y tocar en otro lugar lo descarta; los toques seleccionan el nodo más cercano dentro de 22 píxeles de pantalla con cualquier zoom (un toque sobre la forma de un nodo tiene prioridad); el zoom con doble toque está desactivado; la información emergente permanece dentro del área visible. El comportamiento con el mouse no cambia
- Conjunto de datos de ejemplo: sin cambios en el análisis (73/73 idéntico a la confirmación anterior)
- Pruebas: 241 en total

## JS: SQL almacenado en variables

- `sqlText: q` ahora resuelve `q` a cada cadena que se le asigna (`var`/`let`/`const`, reasignación, `+=`, concatenación con `+`; comillas dobles, simples y de plantilla); tanto en `snowflake.createStatement` como en `snowflake.execute`
- Las partes que se conocen solo en tiempo de ejecución (`${...}`, operandos que no son literales, expresiones imposibles de resolver) se convierten en un marcador de posición; toda tabla que lo involucre se descarta por completo, nunca se trunca; `has_dynamic_sql` se activa solo cuando una sentencia realmente contiene uno
- Se ignoran el SQL y los `CALL` dentro de comentarios de JS
- (primera confirmación) La ruta en línea `sqlText: "..."` no cambia; los resultados del conjunto de datos de ejemplo no cambian (73/73 idénticos); reemplazada por lo siguiente
- Refuerzo: `q = q + ...` es una concatenación al final; se decodifican las secuencias `\xHH`, `\uHHHH`, `\u{...}` y las continuaciones de línea; se resuelven las claves `"sqlText"` entre comillas, la forma abreviada `{sqlText}` y las concatenaciones entre paréntesis; una cadena sin cerrar nunca se considera confiable
- Refuerzo: un fallo del resolvedor se registra y el procedimiento conserva su análisis anterior en lugar de interrumpir la importación; las asignaciones encadenadas (`a = b = ...`) se recorren de forma lineal (cadena de 20.000 niveles: de 39 s a 0,3 s); los cuerpos de más de 2 MB se marcan como dinámicos sin resolverlos
- La resolución se movió a `backend/services/js_sql.py` y se amplió: variables conocidas dentro de concatenaciones, operadores ternarios (ambas ramas), elementos de arreglos (`[i]`, `for...of`, funciones de retorno de `.forEach`/`.map`, `.push`), propiedades de objetos (`m.sql`), `.replace`/`.replaceAll`/`.toUpperCase`/`.toLowerCase`/`.trim`/`.concat`; alcance por función, parámetro y bloque `let`/`const`; los literales de expresiones regulares se omiten al eliminar comentarios
- Las concatenaciones en línea `sqlText: "..." + x` se evalúan completas (antes solo se leía la primera cadena); una sentencia armada a partir de partes que no son literales cuenta como SQL dinámico aunque se conozcan sus valores
- `CREATE TABLE ... AS SELECT` dentro de JS es una escritura; un nombre que sqlglot corta a medias (`DW.INNER` interpretado como la palabra clave JOIN) se descarta en lugar de convertirse en `DW.`; la detección de CALL omite el análisis completo en cuerpos de más de 200 KB (cuerpo de 3 MB: de 69 s a 1,6 s)
- Conjunto de datos de ejemplo: SP_JS_GENERATE_REPORT y SP_JS_MULTI_TABLE_SYNC ganan sus tablas; SP_JS_ERROR_HANDLER, SP_JS_PARTITION_CLEANUP y SP_JS_VALIDATE_SCHEMA ahora se marcan como dinámicos; las olas 32/29/6/3/3 pasan a ser 31/30/6/3/3; las aristas del grafo pasan de 106 a 115; las categorías no cambian
- Pruebas: 229 en total

## Prueba profunda previa a la defensa, ronda 3

- Analizador: la eliminación de comentarios distingue las cadenas (el SQL `'a--b'`, `'/*'` y el JS `"http://..."` ya no borran código real); los resultados del conjunto de datos de ejemplo no cambian
- Tablero: los nombres de objetos viajan en atributos `data-*` con un único manejador de clics delegado (los apóstrofos y las barras invertidas en los nombres rompían el `onclick` en línea)
- El filtro de categoría conserva su selección tras dividir o revertir la división; un cambio de estado vuelve a dibujar la tabla filtrada e informa los errores de red
- Visor de código: prevalece la solicitud más reciente y se abre desplazado al inicio; el grafo detiene la simulación de fuerzas anterior antes de reconstruirse
- Verificación de escala (fuera del conjunto de pruebas): 2.200 objetos sintéticos se importan en 3,4 s, las respuestas de la API tardan menos de 70 ms, la página está lista en 0,9 s y el grafo completo de dependencias sigue respondiendo con fluidez
- Límite conocido: un objeto cuyo nombre contiene `/` no se puede abrir (divide la ruta de la URL)
- Pruebas: 196 en total

## Prueba profunda previa a la defensa, ronda 2

- Las marcas de tiempo del historial se envían en UTC con su desfase, de modo que el tablero muestra la hora local (antes estaban desfasadas según el huso horario)
- `.dockerignore` mantiene fuera de las imágenes los insumos propietarios, las bases de datos locales y `kpi/`; los contenedores importan los datos de ejemplo antes de comenzar a servir
- Analizador: las columnas de auditoría como `ETL_UPDATED_AT` ya no activan "ETL Control"; el SQL dinámico concatenado ya no produce una tabla `DW.` falsa; `CREATE TABLE ... AS` cuenta como escritura
- Grupos: las tablas leídas o escritas por cualquier objeto ya no se listan como huérfanas (STANDALONE contenía las 31 tablas)
- Nodos divididos: `EXECUTE AS CALLER` ya no se trata como un CALL; LOGIC conserva las lecturas del padre en el grafo; la lista y el detalle coinciden en las líneas de código (LOC)
- Tablero: "1 objeto" en singular
- Pruebas: 187 en total

## Prueba profunda previa a la defensa

- Los nodos divididos funcionan en todas las vistas: su detalle y su historial se abren (se puede llegar a revertir la división desde la interfaz), aparecen en las olas de migración, los llamadores de un procedimiento dividido siguen a su nodo ORCH y los totales del encabezado coinciden con las filas del inventario
- El estado está deshabilitado en los nodos divididos (pertenece al objeto original) y la API devuelve un error explicativo
- Tablero: los cambios de estado actualizan las olas de migración, el grafo se reconstruye tras dividir o revertir la división, Escape cierra el visor de código y un inventario vacío explica cómo cargar datos
- Los grupos omiten los objetos divididos (ocultos)
- Importador: rechaza los archivos mal formados con un error de una sola línea en lugar de un traceback; las advertencias del analizador de sqlglot ya no inundan la consola
- La ruta predeterminada de la base de datos se resuelve dentro del repositorio, de modo que la aplicación inicia desde cualquier directorio de trabajo
- Pruebas: 10 pruebas nuevas de nodos divididos en `test_phase2.py`, `test_robustness.py` (12) (174 en total)

## Refuerzo previo a la defensa

- Las olas de migración ahora incluyen las dependencias de lectura: las vistas y los procedimientos quedan después de las tablas y vistas que leen (antes todas las vistas estaban en la Ola 0)
- Grafo de dependencias: repulsión acotada, gravedad de centrado y ajuste del zoom al contenido, de modo que los grupos desconectados ya no se salen del lienzo
- `/docs` sirve una versión incluida localmente de Swagger UI 5.17.14; ReDoc deshabilitado (requería un CDN)
- Favicon en línea; la tabla del inventario y la barra de pestañas se desplazan horizontalmente en pantallas estrechas
- Los modelos de Pydantic usan `ConfigDict` en lugar de la clase `class Config`, que está obsoleta
- Pruebas: `test_offline.py` (5) protege contra recursos externos; prueba de olas para vista-después-de-tabla (152 en total)

## Fase 5 — Higiene de la versión

- Se agregó `evaluate_corpus.py`: analizador independiente que imprime estadísticas resumidas sin importar a una base de datos
- Se actualizó `README.md` con la arquitectura, los endpoints de la API, los conteos de pruebas y las descripciones de funciones, todos precisos
- Se revisó `.gitignore`: archivos propietarios excluidos, recursos de terceros incluidos
- Se agregó `CHANGES.md` (este archivo)

## Fase 4 — Alcance faltante de la interfaz

### Nuevos endpoints de la API
- `GET /api/waves` — ordenamiento topológico mediante el algoritmo de Kahn; devuelve las olas de migración y los ciclos detectados
- `GET /api/objects/{name}/history` — entradas del historial de cambios de un objeto determinado

### Mejoras del tablero
- **Pestaña Orden de migración** — tarjetas de olas que muestran qué objetos pueden migrarse en paralelo, con advertencias de detección de ciclos
- **Insignia de lenguaje** — insignias SQL, JS y SF Script en la tabla del inventario y en la ventana de detalle
- **Indicadores de objeto heredado** — insignias `Legacy`, `Refs Legacy` y `Dynamic SQL` en la tabla del inventario y en la ventana de detalle
- **Controles de división** — botones de dividir y revertir la división en la ventana de detalle para los procedimientos híbridos
- **Panel de historial de cambios** — muestra las entradas de ChangeLog al final de la ventana de detalle
- **Resaltado de sintaxis** — los procedimientos en JavaScript se resaltan como JS en lugar de SQL

### Pruebas agregadas
- `test_phase4.py`: 18 pruebas que cubren el cálculo de olas, la detección de ciclos, el endpoint de historial y los campos de lenguaje y de objetos heredados de la API

## Fase 3 — Conjunto de datos ficticio realista

- Se amplió `lab_dataset.json` de 43 a 73 objetos:
  - 31 procedimientos (20 SQL, 8 JavaScript, 3 Snowflake Scripting)
  - 11 vistas (incluidas vistas que referencian objetos heredados y vistas anidadas con CTE)
  - 31 tablas (incluidas 7 tablas nuevas como destino de los procedimientos JS)
- Se agregó un procedimiento con cuerpo entre comillas simples (`SP_COMPACT_UPSERT`)
- Se agregó un orquestador entre lenguajes (`SP_MASTER_PIPELINE`, que llama a procedimientos JS y de scripting)
- Se demostró `references_legacy` con `V_SALES_DRIFT_CHECK`, que referencia a `FACT_SALES_BAK`

## Fase 2 — Lo heredado como indicador, no como categoría

### Cambios en el analizador
- Se eliminó "Legacy" de las listas `CATEGORIES` y `VIEW_CATEGORIES`
- Se agregó el atributo de clase `LEGACY_PATTERNS`: lista configurable de tuplas `(regex, label)`
- Se agregó `check_legacy(name, schema_name)` — verifica el nombre y el esquema del propio objeto, no el cuerpo del DDL
- `classify_procedure` y `classify_view` ya no devuelven "Legacy": siempre devuelven una categoría estructural real
- Todos los métodos `analyze_*` devuelven los campos `is_legacy`, `legacy_reason` y `references_legacy`

### Cambios en los modelos
- Se agregaron las columnas `is_legacy` (Boolean), `legacy_reason` (Text) y `references_legacy` (Boolean) a `SourceObject`

### Cambios en la importación
- Una segunda pasada tras la importación calcula `references_legacy` verificando si alguna dependencia, llamada o destino referencia objetos con nombres heredados

### Pruebas
- Se actualizaron 8 pruebas existentes de objetos heredados para verificar las categorías reales y el indicador `is_legacy`
- Se agregó la clase `TestLegacyFlag` con 7 pruebas para `check_legacy`, patrones configurables y protección contra falsos positivos

## Fase 1 — Compatibilidad con procedimientos en JavaScript

### Cambios en el analizador
- Se agregó la detección de lenguaje: `sql`, `javascript`, `snowflake_scripting`
- Se agregó un tokenizador de cadenas JS: extrae los valores de `sqlText:` de los patrones `snowflake.createStatement()`
- Se agregó la extracción de cuerpos delimitados por comillas simples (`AS '...'` con manejo del escape `''`)
- Se agregó la detección de SQL dinámico mediante `EXECUTE IMMEDIATE`
- Se agregó la corrección del doble conteo de MERGE: se eliminan los bloques MERGE antes de contar INSERT/UPDATE/DELETE
- `_strip_comments` conserva los comentarios `//` (necesarios para el tokenizador de JS)

### Cambios en los modelos
- Se agregaron las columnas `language` (String), `has_dynamic_sql` (Boolean) y `parse_method` (String) a `SourceObject`

### Cambios en la API
- `ObjectResponse` incluye los campos `language`, `has_dynamic_sql` y `parse_method`

### Pruebas
- Se agregaron `TestLanguageDetection` (8 pruebas), `TestJavaScriptProcedures` (6 pruebas), `TestSingleQuoteBody` (3 pruebas), `TestExecuteImmediate` (2 pruebas) y `TestMergeCount` (2 pruebas)
