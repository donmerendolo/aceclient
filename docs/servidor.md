# Servidor: índice de Ace, listas, `/live` y `/stats`

Para el modo servidor en sí (`--http`), ver el [README](../README.md#modo-servidor-compatible-con-el-engine-dispatcharr-iptv-etc).

## Índice de canales vivos de Ace

`https://api.acestream.me/all?api_version=1&api_key=test_api_key` devuelve los canales publicados en el buscador de Ace que siguen vivos, cada uno con su infohash y un `availability` entre 0,75 y 1. Los canales muertos desaparecen del índice. Se descarga entero, así que Ace no sabe qué canal vas a ver. Se descarga al abrir un canal, a la vez que su transport file, y se reutiliza 5 min. Al abrir cada canal, el log muestra lo que dice el índice sobre él: `availability`, hace cuánto se actualizó, y, si el índice los trae, `bitrate`, categorías, país e idioma. El `bitrate` del índice es el que declara el canal, que puede no coincidir con el real. Si falla la descarga, se sigue usando la copia anterior y no se reintenta hasta pasado 1 min.

```bash
aceclient --check <content_id> [<content_id> ...]   # lo mismo que sale en el log al abrir cada canal
```

## Listas con solo los canales vivos (para Dispatcharr)

aceclient puede servir tu lista M3U de canales Ace filtrada: solo con los que están en el índice de canales vivos de Ace en ese momento. Así Dispatcharr solo ve streams que funcionan, en vez de probarlos uno a uno.

> **Desactivado por defecto.** El índice de Ace no trae todos los canales vivos: faltan canales que están emitiendo, a veces todos los de un proveedor, y el filtro los quitaría también. Hasta que haya una forma mejor de saber qué canales están vivos, las listas se sirven enteras. Para filtrar igualmente: `[playlists] filter = true`. Ver el [#10](https://github.com/donmerendolo/aceclient/issues/10).

```toml
[playlists.sources]
lista = "https://example.org/lista.m3u"   # o la ruta de un fichero local
```

```text
http://<ip de la VM>:6878/ace/playlist/lista.m3u
```

Si todas tus listas salen de la misma dirección con su nombre dentro, basta un patrón en vez de una entrada por lista:

```toml
[playlists]
pattern = "http://127.0.0.1:10000/{name}.m3u"
```

Con eso, `/ace/playlist/ipfs.m3u` sirve `http://127.0.0.1:10000/ipfs.m3u`, filtrada igual. Las entradas de `[playlists.sources]` van primero; el patrón es para el resto.

- Solo acepta nombres de letras sin acentos, cifras, `_` y `-`, de hasta 64. Nada de `/`, `.`, `%`, `?`, `#`, `:` ni `@`, así que el nombre no puede cambiar otra parte de la dirección: ni subir de directorio, ni añadir parámetros, ni cambiar de servidor. Cualquier otro nombre da 404 sin pedir nada.
- El patrón tiene que ser una dirección http(s) con `{name}` una sola vez, y fuera del servidor: `http://{name}.example/…` se rechaza al leer la configuración.
- Si el origen no tiene esa lista (404), aceclient responde 404.
- Las listas pedidas por el patrón que existen se vuelven a filtrar en segundo plano como las demás, mientras el patrón siga puesto.

- El índice de Ace se descarga una sola vez para todas las listas (y los canales que se abren), como mucho cada 5 min. Las listas se vuelven a filtrar solas cada 10 min.
- Cada content id se resuelve una sola vez aunque esté en varias listas o se filtren varias a la vez, y nunca hay más de 8 peticiones a la vez en total. Si los servidores de resolución no responden, se deja de intentar durante 60 s (el doble tras cada fallo seguido, hasta 15 min; ver abajo) en vez de esperar sus timeouts id por id; esos ids se reintentan en la siguiente pasada.
- Además, en segundo plano se descarga el fichero de transporte de cada id de las listas, no solo de los canales que se abren (`/var/lib/aceclient/transports`, lo que lee `contrib/sources.py`). Va de uno en uno, cada 2 s. Si fallan los servidores, no se les pide nada (ni para las listas, ni para estos ficheros, ni para abrir un canal aún sin resolver) durante 60 s, el doble tras cada fallo seguido, hasta 15 min; cuando vuelven a responder, la espera empieza de nuevo. Si un servidor contesta 429/503 con `Retry-After`, se espera lo que pide (como mucho 15 min), y esa pausa vale también para la resolución de las listas. Se desactiva con `playlists.keep_transports = false`. Las listas se repasan cada `playlists.refresh_every` s (600).
- Con `[playlists] filter = false` (lo que viene por defecto) se sirven sin consultar el índice. Se puede cambiar en caliente.
- Con `[playlists] deduplicate = true` (activado por defecto, independiente de `filter`, y cambiable en caliente), aceclient quita las entradas repetidas que apuntan al mismo stream (el mismo `infohash`, aunque tengan distinto `content_id`), tanto dentro de una misma lista como entre listas distintas. Entre listas manda el orden alfabético del nombre de la lista (puedes elegir prioridad con el nombre si quieres). La lista integrada del índice (`index.m3u`, abajo) participa siempre en último lugar. Las entradas que no son de Ace o cuyo id aún no resuelve se dejan tal cual. Además, al abrir un canal, aceclient suma los trackers de todos los ficheros de transporte que ya tiene guardados con ese mismo `infohash`. Para ver cuáles son (estén quitadas o no), `contrib/same_stream.py` lee tus listas y agrupa las entradas que son el mismo stream, por tener el mismo `content_id` o por dar el mismo `infohash`. Solo usa lo que aceclient ya ha resuelto, sin preguntar a ningún servidor:

  ```bash
  sudo -u aceclient env STATE_DIRECTORY=/var/lib/aceclient \
    /opt/aceclient/.venv/bin/python /opt/aceclient/contrib/same_stream.py /etc/aceclient/config.toml
  ```

  Lee las listas de `sources`. Las que pides con `pattern` no las conoce: pon sus nombres después del fichero de configuración (`… config.toml futbol cine`).

- **Lista del índice público de Ace:** aceclient sirve en `/ace/playlist/index.m3u` (configurable en `[playlists] index_name`; `""` la desactiva, y una fuente explícita con el mismo nombre en `[playlists.sources]` tiene prioridad) una M3U generada a partir del índice en directo de Ace, con URLs `<base>/ace/getstream?infohash=<infohash>` (`base` sale de `[playlists] index_base_url` o, si está vacío, del `Host` de la petición / `http://127.0.0.1:<puerto>`). Admite filtros opcionales en la query (AND entre parámetros, OR separados por coma dentro de cada uno): `country` (p. ej. `country=es,gb`), `lang` (`lang=spa`), `category` (`category=sport`), `min_availability` (`min_availability=0.9`), `min_bitrate` (en KB/s; **aviso:** muchas entradas vivas del índice no traen bitrate y el bitrate declarado puede no coincidir con el real) y `name` (subcadena sin distinguir mayúsculas).
- Cada entrada se identifica por su content id (`acestream://<id>`, `...getstream?id=<id>` o `content_id=<id>`) o por su infohash (`infohash=<infohash>`).
- El índice solo trae infohashes, así que cada content id se resuelve una vez a su infohash (la misma petición que al abrir el canal). No hay forma de evitarlo: los dos son SHA-1 del transport file, así que uno no se puede sacar del otro sin el fichero, y la API pública de Ace no da content ids.
  - La primera vez cuesta una petición por id. Si un id no existe, cuesta dos: con dos servidores que no lo conocen basta, porque son espejos.
  - Después sale de la caché, porque un id siempre corresponde al mismo infohash.
  - Los ids que ningún servidor conoce, o que no son un directo, se quitan y se vuelven a preguntar a las 6 h, luego a las 12 h, 24 h… hasta una vez por semana como mucho. Mientras tanto, pedir uno de esos canales responde 503 al momento, sin preguntar a los servidores; y mientras los servidores fallan o piden esperar, abrir un canal que aún no se ha resuelto nunca responde 502 al momento.
  - Con el servicio de `contrib/` (`StateDirectory=aceclient`), los ids resueltos se guardan en `/var/lib/aceclient/infohashes.json`, y los desconocidos, con cuándo toca volver a preguntar, en `unknown.json` junto a él, así que un reinicio no vuelve a pedir ni unos ni otros. Otra ruta: `playlists.cache_file`.
- Las entradas que no son de Ace se dejan tal cual, igual que las líneas `#EXTINF` y demás directivas de cada entrada.
- Si no se puede descargar el índice, se sirve la lista entera sin filtrar en vez de una vacía.
- La lista original se descarga en cada petición, así que refleja sus cambios. Si está en internet, va por la VPN (si está configurada). Si está en la propia máquina o en la LAN, va directa, porque la VPN no llega ahí.
- Al arrancar, y luego cada 10 min, aceclient filtra todas las listas por su cuenta. Así los content ids ya están resueltos cuando Dispatcharr pide la lista, y responde al momento. En el log sale `playlist lista: N of M Ace channels live`.
- Con el servicio de `contrib/` (aislado de la LAN), una lista servida desde la propia VM ponla como `http://127.0.0.1:PUERTO/...` (localhost no está bloqueado). Si está en otra máquina de la LAN, añade esa IP a `IPAddressAllow`.

## Recoger datos de los canales (`[collect]`)

Para aprender a distinguir los canales vivos de los muertos sin el índice de Ace ([#10](https://github.com/donmerendolo/aceclient/issues/10)), aceclient puede ir guardando lo que ve de los canales de tus listas en una base de datos SQLite. Solo guarda lo observado, sin sacar conclusiones. Viene desactivado:

```toml
[collect]
enabled = true
scrape_every = 1800.0  # cada cuánto se piden los recuentos de peers de todos los canales
every = 14400.0        # segundos que tarda una vuelta de sondas por todos los canales
```

Solo funciona en modo servidor y con listas configuradas (o con `[collect] include_index = true`, que añade también los canales del índice público de Ace que no están en tus listas, resolviendo su fichero de transporte por `ut_metadata`; viene desactivado porque el índice tiene cerca de dos mil canales y multiplicaría las sondas). Guarda:

- el índice de Ace cada vez que se descarga, y cada lista cada vez que se refresca (el texto entero, o nada si es igual que la vez anterior). Mientras hay sondas, el índice se descarga cada 5 min, para saber qué decía cuando se sondeó cada canal;
- el fichero de transporte de cada canal;
- cada anuncio a cada tracker, tanto de los canales abiertos como de las sondas: qué peers dio, tal cual, cuánto tardó o el error;
- cada 30 min, cuántos peers tiene cada canal según cada uno de sus trackers (el *scrape*). Se piden muchos canales a la vez, unos 74 por petición y una petición por segundo a cada tracker como mucho: con 800 canales, unas 11 peticiones por tracker. Solo da recuentos, no direcciones. Si un tracker no lo admite, se guarda el error;
- cada lista de peers que manda un peer (PEX), y lo que dice ser cada uno en su saludo: el tipo de nodo (emisor, cliente, nodo de soporte…), la versión de su engine y su plataforma, con su dirección;
- la versión de aceclient, el commit del que sale su código (columna `git_commit`) y todos los ajustes en uso, al abrir la base de datos y después de cada cambio en el fichero de configuración (se aplica en caliente): cada fila de las demás se interpreta con los ajustes que había en su momento;
- cada petición a los servidores que resuelven content ids: a cuál, cuánto tardó, el código HTTP si fue un error, la espera que pidió (`Retry-After`) y qué salió (el fichero, que no lo conoce, o el error);
- de los avisos que los peers se reenvían por el swarm (BROADCAST_V2, ver [Protocolo](protocolo.md#wire-protocol)), quién los originó: su dirección y su peer id, el tipo de aviso y cuántos saltos le quedan. El de la última pieza lo origina el emisor, así que dice su dirección aunque no estemos conectados a él. Se guarda la primera vez que cada peer reenvía los de cada origen, no cada aviso (el emisor manda uno con cada pieza). Es para saber si esa dirección aporta algo que no den ya los trackers y PEX: aceclient no la usa para conectar. De los avisos de otros tipos, que aceclient no usa, se guarda además el mensaje entero (hasta 1 KB), una vez por cada contenido distinto que reenvía cada peer, para saber qué dicen;
- los mensajes de tipos que aceclient no trata (por ejemplo el BROADCAST antiguo, `0x0f`): los cuatro primeros de cada tipo de cada peer, con su id, su tamaño y su contenido (hasta 1 KB), para saber cuándo los mandan los engines y qué dicen;
- cada canal que se abre: cuándo, cuánto tardó en dar vídeo, cómo terminó y los totales de esa sesión: bytes bajados y subidos, parones y repeticiones, con sus segundos (tabla `channels`; en las filas anteriores a que se guardaran, `NULL`). Y mientras se ve: cada parón (cuánto duró, en qué pieza, por dónde siguió y la causa, como en el log), lo que se ve en el vídeo que sale (repeticiones del emisor, saltos de las marcas de tiempo, audio separado del vídeo, con sus segundos) y el ritmo del emisor frente al que declara el canal, al medirlo por primera vez y al cerrar;
- las sondas. Empiezan en cuanto se han leído las listas. En cada vuelta, stream a stream (deduplicando los distintos `content_id` que comparten el mismo infohash y sumando todos sus trackers) y repartidos por igual a lo largo de ella (con 800 canales y 4 h, uno cada 18 s), abre el canal como si lo pidiera un espectador: los mismos peers (los que dieron vídeo otras veces, los que pasan otros peers, los que se conectan a nosotros), los mismos límites y el mismo plazo (`stream.start_deadline`). Así, lo que le pasa a la sonda es lo que le pasaría a un espectador. Pero no pide el vídeo para verlo: en cuanto un peer anuncia una pieza nueva, le pide esa, entera, para comprobar que es vídeo de verdad del canal, y se acaba. Guarda de cada peer de dónde salió (`remembered`, `tracker`, `pex`, `incoming`), lo que dijo (su saludo, qué piezas tiene, las piezas nuevas que anuncia, sus estadísticas y el aviso de la última pieza del emisor) y en qué segundo de la sonda llegó cada cosa (`timings`), si la pieza llegó entera, si su firma es la del canal, la hora a la que la hizo el emisor y cuánto tardó (la pieza se tira), y el veredicto: si la consiguió o lo que se le habría dicho a un espectador (`no video within 20s of opening…`). Los peers que la dieron se recuerdan para el siguiente espectador, como hace un canal. No sondea un canal que esté abierto en ese momento. Cuesta una pieza por canal y vuelta, más o menos un segundo de vídeo: con 800 canales de 8 Mbit/s y una vuelta cada 4 h, unos 5 GB al día de tráfico por la VPN (no de disco).

Por defecto va a `collect.sqlite` en el directorio de estado del servicio (`/var/lib/aceclient/collect.sqlite`), o a `aceclient-collect.sqlite` en el directorio actual si no hay; `collect.db` lo cambia. Las filas se guardan juntas, en una transacción por segundo, no una a una: en un disco por red cada transacción cuesta varias esperas al disco. Puedes consultar la base mientras aceclient escribe: si la consulta tarda, las filas esperan en memoria, hasta 10 minutos. Si el disco falla, deja de recoger con un aviso y aceclient sigue. Lleva las direcciones de los peers: compártela solo con quien la vaya a mirar, no en un issue público.

## API de sesiones (como el engine)

Para proxies y programas hechos para el engine oficial, que abren un canal, siguen cómo va y deciden cuándo cambiar de fuente. Funciona igual que la del engine, con las diferencias del final. Lo medido del engine, en [Protocolo](protocolo.md#la-api-http-del-engine).

- `GET /ace/getstream?id=<content_id>` (o `content_id=`, o `infohash=<infohash>`) abre el canal si hace falta y da una **sesión**: responde `302` a su URL de vídeo, `/ace/r/<infohash>/<sesión>`. Con `infohash=`, si el fichero de transporte no está aún en caché local (`transports/ih-<infohash>.acelive` o bajo algún `content_id` conocido), aceclient lo pide por P2P (`ut_metadata`) a los peers del swarm y comprueba que su `infohash` coincide criptográficamente. Si los trackers responden pero ningún peer lo tiene, el canal está muerto: responde `503`, como a un content id muerto, y deja su tarjeta cerrada en `/live` con el motivo. Si no responde ningún tracker, el fallo está en el camino y responde `502`.
- El reproductor tiene al menos 10 segundos para seguir la redirección o abrir la URL de vídeo recibida en JSON, incluso con `server.idle_close = 0`. Cuando se va el último espectador, el canal se cierra al cabo de `server.idle_close` segundos, respetando el plazo de las sesiones que aún esperan a su reproductor. Todos los identificadores del mismo canal comparten ese cierre.
- `&pid=<cliente>` identifica al cliente: el mismo `pid` en el mismo canal recibe la misma sesión (un reproductor que reconecta conserva sus URLs); otro `pid`, una nueva. Sin `pid`, cada petición recibe su propia sesión. Hasta 64 caracteres.
- `&format=json` devuelve las URLs en vez de redirigir:

  ```json
  {"response": {"infohash": "...", "playback_session_id": "...",
                "playback_url": "http://<host>/ace/r/<infohash>/<sesión>",
                "stat_url": "http://<host>/ace/stat/<infohash>/<sesión>",
                "command_url": "http://<host>/ace/cmd/<infohash>/<sesión>",
                "is_live": 1, "is_encrypted": 0, "client_session_id": -1},
   "error": null}
  ```

- `GET /ace/stat/<infohash>/<sesión>` da cómo va el canal de esa sesión: `status` (`prebuf` hasta que sale vídeo, `dl` después; como en el engine, sigue en `dl` durante un parón), `peers`, `speed_down` y `speed_up` (KB/s), `downloaded` y `uploaded` (bytes, del canal desde que se abrió) y `livepos`: `pos` (cuándo hizo el emisor lo último que ha salido hacia los espectadores, en hora Unix), `last` (cuándo hizo la pieza más nueva que se conoce), `is_live` (`"1"` si `pos` va a menos de 20 s de `last`) y `buffer_pieces` (piezas entre lo que sale y el directo), todos como texto, igual que el engine. Un parón se ve en que `pos` y `downloaded` no avanzan. Para personas está [`/live`](#estado-de-los-canales-live).
- `GET /ace/cmd/<infohash>/<sesión>?method=stop` cierra la sesión y corta a quien la esté leyendo; el canal sigue si otros lo ven, y si no, se cierra a los `server.idle_close` s, como siempre.
- Los errores de la API llegan como en el engine, con `200` y `{"response": null, "error": "..."}`: `missing content descriptor` (sin content id), `failed to load content` (no es un content id o no se pudo abrir) y `unknown playback session id`. La URL de vídeo de una sesión que no existe da `404`, y `getstream` sin `format=json` mantiene sus códigos (`400`, `502`, `503`) para que Dispatcharr sepa cuándo cambiar de fuente.

Diferencias con el engine, a propósito:

- **Varios clientes a la vez.** El engine tiene una sola sesión por canal: un `pid` nuevo la sustituye, y si ya hay alguien leyendo, el nuevo recibe 0 bytes. Aquí cada `pid` tiene su sesión y todos ven el canal a la vez.
- **Sesiones imposibles de adivinar.** En el engine la URL de una sesión solo depende del `pid` (sin `pid`, es la misma en cualquier máquina), así que cualquiera que llegue al servidor puede pararla. Aquí son aleatorias.
- **`stat` comprueba la sesión.** El engine responde con los datos del canal a cualquier id de sesión.
- **Una redirección**, no dos (el engine pasa además por `/content/...`).
- Solo los campos con sentido en aceclient: no hay `disk_cache_stats`, `network_monitor_*` ni `selected_*`.

## Detrás de un proxy inverso

Si llegas a aceclient a través de un proxy inverso (SWAG, nginx, Caddy...), todas las peticiones vienen de la IP del proxy, y el log solo ve esa. Pon la IP del proxy, tal como sale en el log, en `server.trusted_proxies` (`trusted_proxies = ["192.168.1.10"]`): de las peticiones que vengan de ella, aceclient cree la IP del cliente que el proxy pone en `X-Forwarded-For` (la última, la que añadió él; las anteriores las puede inventar el cliente) y la enseña en el log (`203.0.113.7 (via 192.168.1.10)`), y si el proxy dice que la petición llegó por https (`X-Forwarded-Proto`), las URLs que devuelve la API de sesiones también llevan https. De cualquier otra IP esas cabeceras se ignoran, porque cualquiera puede mandarlas. Con la lista vacía (lo normal) no se cree a nadie. Solo valen IPs sueltas: una subred o un nombre se ignora, con un aviso en el log.

## Estado de los canales (`/live`)

Con el servidor HTTP activo, `http://<máquina>:<puerto>/live` (o solo `http://<máquina>:<puerto>/`, que lleva ahí, igual que `/status`, su nombre anterior) muestra la dirección pública y el puerto con los que se anuncia aceclient cuando tiene port forwarding, los canales abiertos y los últimos cerrados, y se actualiza solo cada 2 segundos. Arriba, `directo` y `estadísticas` llevan de esta página a la de [estadísticas](#estadísticas-stats) y al revés.

De cada canal enseña:

- estado (abriendo: aún ningún peer ha dicho qué piezas tiene; cargando: ya ha elegido dónde empezar, pero no ha salido vídeo; reproduciendo; parado; o cerrado), cada uno con su símbolo, espectadores, retraso (segundos por detrás de la pieza más nueva que se conoce), bajada y subida (con media móvil ligera), y lo recibido y enviado en total desde que se abrió;
- ritmo real del emisor frente al declarado, y cuántas repeticiones normales y remux ha tenido el canal con los segundos acumulados;
- un parón en curso, con su causa; y por qué terminó, si está cerrado (sus datos se quedan como estaban al cerrarse, en gris);
- la antigüedad del vídeo que sale (cuánto hace que el emisor hizo esa pieza) y, si no se reproduce, por qué;
- todos los peers conectados: cuál es el emisor, nodos de soporte o arranque, entrantes, choked, atrasados, velocidad de bajada y de subida, lo recibido y enviado, y la antigüedad de lo que manda;
- sus últimas líneas del log (200) en una caja con scroll, las nuevas abajo (sigue a las nuevas mientras estés al final; si subes a leer algo, se queda donde lo dejaste), de nivel info en adelante, aunque `log.level` sea `warning`. Solo las del canal: las tareas de cada canal llevan su marca, así que no se mezclan ni hay que separarlas por el texto.

Pulsando en la cabecera de un canal se pliega o despliega. Un canal abierto sale desplegado y uno cerrado, plegado, salvo que lo hayas plegado o desplegado tú (hasta que recargues). Los canales nuevos salen arriba. Recargar la página empieza limpio: los canales que ya estaban cerrados no salen (un botón al final los muestra) y lo plegado a mano se olvida. Pulsando el id de un canal (junto al estado) se copia el content id completo. Dos content ids distintos pueden ser el mismo stream: sus `.acelive` solo cambian en cosas que no cuentan para el infohash, como la categoría o la lista de trackers. Si pides uno mientras el otro está abierto, comparten el canal (`… is the same stream (the same infohash): shared`), en vez de descargar dos veces lo mismo, y su tarjeta muestra los dos ids. El botón de arriba a la derecha (◐ sistema, ☀ claro, ☾ oscuro) cambia el tema y el navegador lo recuerda. El de su izquierda (`ES` / `EN`) cambia el idioma de la página entre español e inglés, y también se recuerda; si no lo has tocado, la página sale en español cuando tu navegador está en español. Lo que viene del log de aceclient (los eventos, la causa de un parón, por qué se cerró un canal) sigue en inglés. Un peer que se va sigue en la lista, atenuado, con `left 12 s ago`, durante 30 s para ver quién se fue. La tabla se ordena por lo recibido en total de cada peer (de más a menos, y a igualdad, por orden de llegada). Si el fichero de configuración tiene claves retiradas o renombradas, o falla una recarga en caliente, la página muestra un aviso arriba hasta que se corrige. Si aceclient deja de responder, la página conserva lo último que mostró y lo avisa arriba. Solo actualiza en sitio los datos que cambian, así que puedes seleccionar y copiar texto sin que se pierda al refrescar. `/live.json` da lo mismo como datos, y `/status.json`, su nombre anterior, sigue respondiendo igual (sin redirección). Se recuerdan los últimos 10 canales cerrados. Muestra las IPs de los peers: si el servidor escucha en `0.0.0.0`, cualquiera de tu LAN puede verlas.

## Estadísticas (`/stats`)

`http://<máquina>:<puerto>/stats` enseña lo que ha hecho aceclient desde que hay estadísticas (la fecha de `desde`), también antes del último reinicio. Se actualiza sola cada 10 segundos, con los canales abiertos al día.

- **Totales** de todos los canales juntos: lo recibido y lo enviado, su ratio, el tiempo con canales abiertos (con dos a la vez, cuenta el de los dos), cuántas veces se ha abierto uno, los parones y las repeticiones (normales y remux juntas). Al dejar el ratón sobre los parones sale cuánto duraron en total, y sobre las repeticiones, cuántas fueron de cada tipo y cuánto duraron.
- **Picos** históricos de bajada y de subida de todos los canales juntos, con la fecha y los canales que más aportaban; al dejar el ratón encima salen todos.
- **Canales**: lo mismo de cada canal que has abierto, y la última vez que lo estuvo (`ahora`, con un punto verde, si está abierto). Se ordena pulsando una cabecera (otra vez, al revés) y se filtra por nombre o por el principio del infohash. Van por infohash, así que dos content ids del mismo stream son una sola fila, y pulsando el id se copia el infohash completo. Salen los 200 primeros, y un botón al final muestra más.

`/stats.json` da lo mismo como datos: `totals` (los picos, en `peak_down` y `peak_up`: `rate` en bytes/s, `at` en hora Unix y `channels`) y `channels`, con `open` en `true` si el canal está abierto. Todo se guarda en `stats.json`, en el directorio de estado, con los 10 000 canales usados más recientemente; para empezar de cero, para aceclient y borra ese fichero.
