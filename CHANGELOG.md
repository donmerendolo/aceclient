# Cambios

Los cambios de cada versión que se notan al usar aceclient. Una sección con versión y fecha es una versión publicada: ver [Publicar una versión](CONTRIBUTING.md#publicar-una-versión). El formato sigue [Keep a Changelog](https://keepachangelog.com/es-ES/1.1.0/) y las versiones, [Semantic Versioning](https://semver.org/lang/es/).

## [Unreleased]

### Corregido

- Al abrir un canal, si se agotan los 3 segundos de espera, se aprovecha el vídeo ya recibido para ajustar el colchón inicial al ritmo real del canal.
- Un reproductor que se incorpora a un canal con mucho vídeo acumulado ya no recibe un 503 si los primeros 16 MiB tienen paquetes MPEG-TS pero aún no aparece un fotograma clave.
- Al cambiar `upload.keep` a 0 con un canal abierto, se dejan de ofrecer y servir las piezas que ya había en memoria.
- Las sondas de `[collect]` dejan de pedir las piezas que un peer ha retirado y, al reintentar, guardan la hora de la pieza que recibieron en ese intento.
- Con el disco lento, los mensajes de los peers y el log también cuentan para el límite de memoria de las grabaciones.
- Las grabaciones largas ya no mezclan piezas de días distintos ni de la hora que se repite al cambiar al horario de invierno. Las carpetas de cada minuto incluyen la fecha y la hora en UTC.
- Con `server.idle_close = 0` el reproductor ya puede seguir la redirección de `getstream`. Si se accede al mismo canal por varios identificadores, se respeta el tiempo de espera desde que se fue el último espectador.
- Si se abre un canal por content id mientras se busca su infohash, ambas peticiones comparten el canal aunque falle la búsqueda. El canal sigue apareciendo abierto en `/live` y `/stats`.

## [0.8.0] - 2026-12-23

### Añadido

- `[collect]` guarda también los mensajes de los peers que aceclient no entiende, y el contenido de los avisos que se reenvían por el swarm que no usa, para saber qué dicen ([servidor](docs/servidor.md)).
- `contrib/same_stream.py`: qué entradas de tus listas son el mismo stream, por tener el mismo content id o el mismo infohash ([servidor](docs/servidor.md)).
- aceclient guarda en `stats.json`, en el directorio de estado, cuánto ha bajado y subido, cuántas veces y cuánto tiempo ha tenido canales abiertos, y sus parones y repeticiones, en total y de cada canal; también los picos históricos de subida y de bajada de todos juntos, con la fecha y los canales que había abiertos. Se conserva al reiniciar. Si el archivo no se puede leer, avisa y no lo sobrescribe.
- Página nueva, `/stats`, con esas estadísticas: los totales, los picos de bajada y de subida (cuándo fueron y con qué canales) y una tabla con todos los canales que has abierto, que se puede ordenar y filtrar. `/stats.json` da lo mismo como datos. El directo está en `/live`, y arriba de cada página está el enlace a la otra ([servidor](docs/servidor.md#estadísticas-stats)).
- Las grabaciones llevan un `summary.json` con el resumen de la sesión entera: duración, bajado y subido, picos, parones y repeticiones ([parones](docs/parones.md)). `[collect]` guarda también, de cada canal que se abre, lo bajado y subido, los parones y las repeticiones; una base de datos ya empezada se amplía sola.

### Cambiado

- La subida máxima que aceclient dice a los otros peers (MYINFO `d`) es ahora el pico real de los últimos 7 días, de todos los canales juntos, no solo el de la sesión, sin pasar de `upload.max_rate`.
- Cuando un emisor repite un trozo, aceclient ya no salta sus piezas adivinando dónde acaba: las descarga (unos 10 MB por repetición) y deja fuera solo los fotogramas que ya habían salido, así que ya no tira vídeo nuevo por calcular mal ese final. La espera es casi siempre la misma. El log ya no dice `skipping pieces …` y las grabaciones ya no tienen `skipped.bin`: todas las piezas están en `pieces.bin`.
- aceclient avisa si en `server.trusted_proxies` hay algo que no es una IP, como una subred (`10.0.0.0/8`) o un nombre. Antes lo ignoraba sin decir nada.
- aceclient avisa también de las entradas de `log.record` y `trackers.extra` que no sirven, como un content id con `acestream://` delante o un tracker sin `udp://`.
- `upload.keep` cuenta como mínimo lo que diga `stream.start_behind`: esas piezas ya están en memoria para los espectadores, así que también se ofrecen a otros peers, igual que las que espera un reproductor atrasado (en pausa, por ejemplo). Si pones menos, el log lo avisa. Con `0` sigue sin guardarse ninguna.
- `upload.slots` pasa a ser `0` (automático) por defecto: aceclient ajusta solo cuántas plazas de subida abre en cada canal según la latencia de entrega y el margen sobre el bitrate real (con plazas optimistas dinámicas cuando hay peers esperando), en vez de quedarse fijo en 4. Si pones un número > 0 en la configuración, sigue fijando ese número de plazas.
- La página del estado en directo está ahora en `/live`, y sus datos, en `/live.json`. No hace falta cambiar nada: `/status` lleva a `/live`, y `/status.json` sigue dando los mismos datos ([servidor](docs/servidor.md#estado-de-los-canales-live)).
- `/live` muestra ahora la IP y puerto anunciados (cuando hay port forwarding) en la cabecera, y en cada canal el contador de repeticiones normales y remux y los segundos repetidos acumulados, en lugar del campo `repeating`.
- `/live` se actualiza ahora cada 2 segundos, suaviza las velocidades de bajada y subida de cada canal y peer con una media móvil ligera para evitar saltos bruscos, y quita el reloj `actualizado HH:MM:SS` de la cabecera (solo aparece aviso si aceclient deja de responder).
- Si un canal tiene todas las plazas ocupadas (`peers.max_peers`) y llega otro peer, aceclient le da la de uno que lleve más de un minuto sin haber dado, ofrecido ni pedido nada. Antes lo rechazaba, y esos peers mudos podían ocupar plazas durante horas.

### Corregido

- aceclient cortaba a un reproductor que pasaba 30 s sin leer, aunque siguiera reproduciendo lo que ya tenía guardado o estuviera en pausa. Le pasaba a mpv cuando el emisor cambiaba el reloj del stream (`remux`): el vídeo se cerraba al rato de volver de un parón. Ahora solo se le corta cuando tiene `stream.viewer_backlog` segundos de vídeo pendientes (120), y el log lo dice (`the player fell 120s of video behind`); `stream.dead_after` ya no cuenta para esto.
- En Linux, aceclient mantenía decenas de hilos en segundo plano (16 para anuncios a trackers y varios pools de E/S), lo que disparaba las arenas de memoria de glibc y hacía subir la RAM con las horas. Los anuncios y scrapes UDP van ahora sobre el bucle de eventos sin hilos adicionales, se limitan los pools restantes y se acota la caché de transports por infohash.
- `[collect]` dejaba de recoger datos hasta reiniciar aceclient (`collecting data stopped: … database is locked`) si alguien consultaba la base más de 5 s, y además la dejaba bloqueada. Ahora las filas esperan a que acabe la consulta.
- Si el disco dejaba de responder un rato, las grabaciones se paraban para siempre (`the disk can't keep up`). Ahora se saltan ese rato, lo dicen y siguen.
- Las grabaciones y `[collect]` escriben en el disco una vez por segundo, en vez de cada vez que llega algo: una grabación podía hacer más de cien escrituras por segundo.
- La página `/live` abierta mucho rato gastaba cada vez más memoria en el navegador: cada segundo volvía a pedir y a dibujar todo, con el log entero de cada canal. Ahora solo pide las líneas nuevas del log y solo cambia lo que ha cambiado; en una pestaña en segundo plano pregunta cada 15 s.
- Un canal abierto por infohash que fallaba y se volvía a abrir salía dos veces en `/live`: ahora es una sola tarjeta. El botón de copiar dice si lo que copia es un content id o un infohash.
- Un canal abierto por infohash que no se podía abrir salía en `/live` como `infohash:…`, aunque el índice de Ace le diera nombre, si justo entonces no estaba en el índice (los canales entran y salen). Ahora aceclient recuerda los nombres que ha visto en él desde que arrancó.
- Cuando un emisor repetía un trozo con el reloj cambiado (`remux`), el fotograma en el que se había cortado salía dos veces, la primera a medias, y la imagen se veía rota alrededor de medio segundo. Ahora sale una vez y entero.
- Si abrías un canal justo mientras el emisor repetía un trozo, la imagen se veía rota entre medio segundo y un segundo al terminar la repetición. Ahora el vídeo sigue desde un fotograma clave: se ve dos veces un trozo corto (normalmente 1 o 2 s) y la imagen sale entera, o casi, según cómo codifique el emisor.
- En canales con mucho relleno, aceclient creía varias veces seguidas que una repetición había terminado antes de tiempo: el log la contaba en trocitos y se colaban restos de ella.
- Si el reloj del emisor volvía a empezar justo después de una repetición, aceclient tomaba el vídeo nuevo por el resto de la repetición y lo descartaba: el canal seguía parado aunque ya llegara vídeo.
- En el minuto siguiente a un retroceso del reloj del emisor, dos fotogramas iguales a otros anteriores bastaban para que aceclient viera una repetición donde no la había: en una grabación se saltó 4 s de vídeo nuevo, y no reconoció la repetición de verdad que vino después.
- En algunas repeticiones con el reloj cambiado (`remux`), aceclient no reconocía parte de los fotogramas y contaba la repetición como acabada nada más empezar.
- Cuando el reloj del emisor volvía a empezar desde muy atrás, el log decía que el vídeo había saltado horas hacia delante. Ahora dice que ha vuelto atrás.
- Una repetición del emisor cuyo reloj seguía sin saltos se veía entera. Ahora se reconoce si el fotograma de justo antes se había quedado a medias, como en la grabación donde se vio.
- El vídeo de cada canal se guardaba dos veces en memoria, una para otros peers y otra para los reproductores que se unen. Ahora lo comparten: la mitad de memoria, unos 30 MB menos por canal en uno de 8 Mbit/s.
- Al cerrar un canal, su vídeo podía quedarse en memoria muchos minutos, y se sumaba al de los canales que abrieras después. Ahora se suelta al cerrarlo, y esa memoria vuelve al sistema.
- El log ya no avisa de que el audio y el vídeo se han separado y, en el mismo instante, de que vuelven a ir juntos, cuando el emisor deja un hueco. Y en la lista de peers, el tiempo que salía como `choked for` era el que llevaba conectado: ahora lo dice así.
- Una lista pedida con `playlists.pattern` que se renombraba en su origen seguía contando, con el nombre viejo, para quitar repetidos de las demás hasta reiniciar aceclient: si al renombrarla cambiaba de sitio en el orden, sus canales desaparecían de todas las listas, también de la suya con el nombre nuevo. Ahora, cuando el origen contesta 404 por ese nombre, se olvida.
- Con un emisor que solo hace una pieza de vez en cuando (muerto en la práctica), aceclient mandaba al reproductor vídeo de hace horas: `stream.max_age` no lo paraba, porque la hora de esas piezas se olvidaba antes de comprobarla. Ahora se mira la hora de la pieza más nueva que ha llegado (una hora falsa de un peer no la puede hacer más vieja): si es de hace más de `stream.max_age`, no sale nada (`not playing: video made 24 min ago`) y el canal se cierra a los `stream.start_deadline` segundos, así que Dispatcharr puede pasar a otra fuente antes.
- aceclient no atendía las peticiones urgentes (HP_REQUEST) que un engine oficial manda al peer más rápido cuando otro tarda más de 5 s en darle una pieza: se quedaba esperando a ese otro. Ahora las sirve como cualquier petición.
- Algunos valores disparatados en `config.toml` hacían fallar a aceclient con un error de Python, al arrancar o más tarde. Un número de más de 1000 millones, o unas comillas sin cerrar en `stream.player` (en Linux y macOS), se rechazan ahora diciendo qué ajuste es.
- Una entrada vacía en `log.record` (`record = [""]`) grababa todos los canales. Ahora no cuenta.
- Con `playlists.refresh_every` casi a cero, aceclient pedía las listas sin parar. Ahora espera al menos 1 segundo entre repasos.
- Las listas de `[playlists.sources]` con espacios o acentos en el nombre (`"mis canales" = …`) daban siempre 404.
- Si el puerto HTTP ya estaba en uso, aceclient terminaba con un error de Python de 30 líneas. Ahora lo dice en una.
- `vpn.source` con algo que no es una IP (`tun0`, o una errata) dejaba aceclient en marcha sin poder conectar con nadie. Ahora se rechaza al arrancar y dice por qué.
- Un `config.toml` guardado con BOM (lo hacen PowerShell y versiones antiguas del Bloc de notas) no se podía leer.
- Un cambio en `config.toml` se perdía si el editor aún tenía el fichero bloqueado al leerlo. Ahora se vuelve a intentar.
- `contrib/prune_config.py` dejaba inservible el `config.toml` si un ajuste de los que quita ocupaba varias líneas. Además, ahora respeta los finales de línea del fichero.
- `~` al principio de una ruta de `config.toml` es ahora la carpeta del usuario; antes se creaba una carpeta llamada `~`.
- Un canal cuyo emisor se paraba podía cerrarse con `the stream has only repeated itself`, sin haberse repetido nada. Ahora se cierra con `no video for 60s`.
- El log achacaba algunos parones a conexiones congeladas (`stale peer connections`) cuando no lo estaban: el emisor se había parado, o ninguno de nuestros peers tenía aún las piezas nuevas. Ahora dice `emitter` o `peers`, y esa causa ya no existe.
- Con el directo parado 15 s, aceclient colgaba a los dos peers de los que más recibía para volver a conectar con ellos, por si la conexión se había quedado congelada. No sirvió ninguna de las veces grabadas, y se arriesgaba a perderlos: ya no lo hace.
- Un corte breve de tu conexión podía hacer que aceclient colgara a todos los peers de golpe, por lentos: se retrasaban a la vez todas las piezas pedidas, y cada una contaba. Ahora cuentan como un solo retraso, y nunca cuelga por eso al último que queda con piezas.
- Si ningún peer nos dejaba descargar durante más de 15 s, aceclient saltaba hacia delante justo cuando uno volvía a dejar, sin haberle pedido la pieza que tocaba. Ahora se la pide y le da tiempo a mandarla.
- Si se iban todos los peers de un canal, el parón no se contaba ni salía en `/live`, y las piezas ya descargadas detrás de una que faltaba no se reproducían. Ahora sale como parado con la causa `no peers`, y esas piezas se reproducen.
- El log achacaba algunos parones a quien no era: una pausa del emisor podía salir como `download` o `late news`, una falta de piezas en los peers como `emitter`, y quedarse sin peers como otra cosa. Ahora se mira todo lo que pasa desde la última pieza que salió, y la causa es la de la pieza en la que se paró el vídeo, aunque luego se salte. Los parones que acaban justo al pasar el límite también se cuentan, y una ráfaga al abrir el canal ya no hace contar como parón pausas normales.
- Un canal podía empezar con mucho menos colchón que `stream.start_behind` si, al abrirlo, los peers tardaban más de 3 s en dejarnos descargar o en mandar la primera pieza, y el bitrate que declara no era el real. Ahora el ritmo del emisor se mide igualmente, y el vídeo empieza donde toca.
- Tras varios fallos de los servidores que resuelven los content ids, sin listas en `[playlists.sources]`, un solo fallo más bastaba para dejar de preguntarles 15 minutos, aunque entre medias hubieran contestado bien. Ahora, cuando contestan al abrir un canal, la espera vuelve a empezar desde 1 minuto.

## [0.7.0] - 2026-12-16

### Añadido

- aceclient pasa a los demás peers la lista de peers con los que está conectado (PEERS), como el engine oficial: cada minuto y cuando se la piden. Ayuda a que los demás encuentren peers, también al emisor si el tracker no se lo da. Solo dice de cada peer lo que sabe (dirección, tipo, piezas), sin inventar velocidades, y nunca pasa direcciones de tu red local a peers de internet.

### Cambiado

- La tarjeta de `/status` de un canal muerto abierto por `infohash` lleva el nombre que le da el índice de Ace, si lo lista, y en sus eventos qué trackers respondieron, cuántos peers dieron y lo que dice el índice.
- El log de repeticiones distingue ahora si es un remux con reloj desplazado (`remux, clock shifted …`) y si el stream simplemente alcanzó fotogramas ya enviados tras un retroceso previo (`the stream reached … it had already sent`), en vez de mostrarlo como un salto nuevo.

### Corregido

- Una repetición con el reloj desplazado que empezaba justo al final de una pieza se escapaba: salía como un salto atrás a vídeo nuevo y se mandaban sus primeros fotogramas.
- Tras un cambio de fuente del emisor, una repetición posterior podía medirse con el reloj de la fuente anterior (una de 27 s salía como de 1440 s).

## [0.6.1] - 2026-12-16

### Corregido

- Un canal muerto abierto por `infohash` (sin peers que den su fichero de transporte) no dejaba tarjeta en `/status` y respondía `502`, como si fallara la red. Ahora responde `503` y deja su tarjeta cerrada con el motivo, igual que abierto por content id.

## [0.6.0] - 2026-12-16

### Añadido

- `server.trusted_proxies`: las IPs de los proxies inversos (SWAG, nginx...) de los que se cree la IP real del cliente (`X-Forwarded-For`) para el log, y si la petición llegó por https (`X-Forwarded-Proto`) para las URLs que da la API de sesiones.
- `http://<máquina>:<puerto>/` lleva a `/status`, en vez de responder 404.
- Las grabaciones (`info.json`), `[collect]` (tabla `settings`) y `aceclient --version` dicen también el commit del que sale el código, no solo la versión: el de la versión publicada en PyPI, los binarios y la imagen, o el de la copia de git desde la que corre (como la que mantiene `contrib/update.sh`). Los cambios sin commit no se ven.
- Mientras se graba un canal (`log.record`), aceclient pide también las piezas de las repeticiones del emisor que se saltan, solo con lo que sobra después de las del directo, y las guarda aparte en `skipped.bin`. Nunca salen al vídeo; sirven para comprobar después qué hizo el emisor.
- Donde el vídeo que sale da un salto (piezas saltadas, una repetición del emisor que acaba antes de tiempo, o las marcas de tiempo del propio stream que saltan), aceclient pone la marca de discontinuidad de MPEG-TS, que dice al reproductor que el salto es a propósito.
- En `/status` y en el log del canal se marcan ahora también los nodos de soporte (`nt=3`) y de arranque (`nt=4`), igual que el emisor (`nt=2`).
- `playlists.deduplicate` (activado por defecto): elimina de las listas M3U las entradas duplicadas que apuntan al mismo `infohash` (dentro de cada lista y entre listas, por orden alfabético del nombre de lista), aunque `playlists.filter` esté desactivado. Además, al abrir un canal se suman los trackers de todos los `.acelive` guardados con el mismo `infohash`.
- En `/status` aparece ahora un aviso arriba si el `config.toml` tiene claves retiradas/renombradas o si una recarga en caliente falla, para detectarlo sin mirar los logs del contenedor o servicio.
- Si no se pasa `-c`, aceclient lee el `config.toml` de `$CONFIGURATION_DIRECTORY` (la de `ConfigurationDirectory=` de systemd) si existe. La imagen de Docker la pone en `/etc/aceclient`: basta montar ahí la carpeta con el `config.toml` (`-v ./config:/etc/aceclient:ro`), sin reescribir la orden con `-c`, `--http` y `--bind`.
- Abrir canales directamente por `infohash` (`/ace/getstream?infohash=<hex>`, `aceclient infohash:<hex>` o `aceclient acestream:?infohash=<hex>`): resuelve el `.acelive` por P2P (`ut_metadata`) con verificación criptográfica del `infohash` y lo guarda en `transports/ih-<infohash>.acelive`.
- Lista M3U integrada del índice público de Ace en `/ace/playlist/index.m3u` (`playlists.index_name` y `playlists.index_base_url`), con filtros por query (`country`, `lang`, `category`, `min_availability`, `min_bitrate`, `name`) y deduplicación por `infohash` en último lugar.
- `[collect] include_index = false`: opción para incluir también los canales del índice público de Ace que no están en tus listas en los scrapes y sondas.

### Cambiado

- Cuando un peer se va, el log dice qué mensajes había mandado por su nombre (`it sent UNCHOKE 1, HAVE 5, REQUEST 144…`), no por su código (`msgs=[0x01x1, 0x04x5, 0x06x144…]`).
- Las grabaciones y `[collect]` escriben al disco en bloque, no cosa a cosa: cuando el hilo que escribe se pone al día, o cada segundo si no para. Con una ráfaga real al abrir un canal, la grabación pasa de unas 4500 escrituras a unas 60, y `[collect]`, de 8000 sincronizaciones del disco por cada 2000 filas a menos de 100. En un disco compartido por red (9p) cada una de esas operaciones es un viaje de ida y vuelta.
- `stream.max_age = 0` desactiva ahora también el bloqueo cuando solo hay peers atrasados (*time shift*), permitiendo reproducir canales con vídeo viejo o con el reloj del emisor desfasado si así se configura.
- En `/status`, la tabla de peers se ordena ahora por el total recibido de cada peer (de más a menos, desempatando por orden de llegada), sin fijar al emisor en la primera fila ni dejar atrapados abajo a los peers que conectan después.
- Las sondas de `[collect]` deduplican ahora por infohash (sumando los trackers de todos los `content_id` que apuntan al mismo stream), guardan el origen de cada peer y el segundo exacto en que llega su handshake/`HAVE`/`LAST_PIECE_V2`, y omiten campos vacíos o redundantes para ocupar menos disco.
- El ritmo real del canal y la colocación del colchón inicial (`stream.start_behind`) se miden ahora directamente con los DTS de vídeo de las piezas firmadas (pidiendo en paralelo la pieza de arranque y una sonda cerca del directo, con memoria por `infohash` en `paces.json`) antes de enviar vídeo al reproductor. Los canales cuyo bitrate declarado estaba muy desfasado (hasta 8–14×) arrancan ahora cerca del colchón configurado en vez de varios minutos detrás del directo o demasiado pegados al borde.
- Fuera de systemd y Docker (cuando `STATE_DIRECTORY` no está definida), aceclient usa ahora el directorio de estado estándar del usuario (`%LOCALAPPDATA%\aceclient` en Windows, `~/Library/Application Support/aceclient` en macOS, `~/.local/state/aceclient` en Linux; `STATE_DIRECTORY=""` lo desactiva) y, si no se pasa `-c`, lee el `config.toml` de usuario si ya existe sin crearlo.

### Corregido

- En Docker, el ejemplo montaba el `config.toml` como fichero suelto, y entonces los cambios guardados con un editor o herramienta que escribe un fichero nuevo encima (`vim`, `sed -i`, `git`, `contrib/prune_config.py`...) no llegaban al contenedor y no se recargaban, sin ningún aviso. [Docker](docs/docker.md) monta ahora la carpeta.
- Una grabación podía pararse a los pocos segundos de abrir el canal (`recording stopped: the disk can't keep up`) aunque el disco fuera de sobra para el directo: al abrir se descarga de golpe todo el colchón inicial, y lo que podía esperar al disco se quedaba corto para esa ráfaga.
- El `out.ts` de las grabaciones empezaba con lo que había antes del primer fotograma clave, que ningún reproductor llega a ver. Ahora empieza donde empieza el reproductor.
- Una repetición del emisor que empezaba antes del primer fotograma enviado (al abrir el canal justo en el trozo que reenvía) salía entera: se veía vídeo ya visto. Ahora se deja fuera desde el primer fotograma que coincide byte a byte con uno enviado.
- Tras saltar las piezas de una repetición, si el emisor la había cortado antes de lo esperado, el salto se llevaba también segundos de vídeo nuevo. Ahora aceclient comprueba la pieza en la que cae y, si ya va por delante (o aún es la repetición), va atrás (o adelante) a buscar dónde acabó.
- Un emisor que reenvía el mismo trozo dos veces seguidas: la segunda copia se descargaba entera para tirarla (un parón mientras tanto). Ahora también se saltan sus piezas.
- En `/status`, desplazar el log con clic en la rueda se cortaba a cada refresco, y lo que se estaba mirando saltaba cuando un canal de más arriba ganaba o perdía peers. Ahora el refresco cambia las tarjetas en su sitio en vez de rehacerlas.
- El `/status` y el log podían decir que el canal iba por delante del directo (`-85s behind the live edge`) mientras esperaba una pieza que el emisor aún no había hecho. Ahora dice 0 s.
- Cuando un peer respondía `LOST` a una pieza que ya se le había pedido, la pieza seguía reservada a ese peer hasta agotarse el plazo de 10 s en vez de pedirse enseguida a otro.
- Una redirección HTTP desde una lista M3U remota hacia una dirección local o de la LAN podía saltarse `vpn.source`. Ahora todas las redirecciones salen siempre por la VPN.
- Un peer malformado o colgado a mitad de un mensaje (o anunciando números de pieza extremos o un `BITFIELD` gigante durante las sondas de `[collect]`) podía bloquear el bucle de eventos, consumir memoria de más o retener una plaza de peer para siempre.
- En servidores abiertos durante días, la espera exponencial de reintentos de peers o de resolución de ids podía fallar con `OverflowError` al superar un millar de fallos seguidos.
- Las sondas de `[collect]` pedían la pieza antes de que el peer dejara descargar (`UNCHOKE`), pudiendo dar por muerto un canal que sí respondía.
- Las repeticiones en las que el emisor remultiplexa los mismos fotogramas con marcas de tiempo desplazadas o reiniciadas a cero pasaban sin detectarse y se veían repetidas; ahora se reconocen por el flujo elemental de vídeo y se dejan fuera igual que las copias exactas.
- Al saltar una repetición que había empezado antes de abrir el canal, el salto hacia delante hasta donde se cortó salía sin marca de discontinuidad MPEG-TS; ahora se marca en todos los PIDs.
- Tras un hueco de varios segundos de solo vídeo mientras el audio seguía continuo, la marca de discontinuidad de MPEG-TS se ponía antes del audio en vez de en el regreso del vídeo.
- Un peer que nos hacía `CHOKE` o dejaba de mandar piezas conservaba su última velocidad en `rechoke()` y en `/status`, pudiendo retener un slot prioritario de subida frente a peers que sí estaban enviando.
- Al reconectar peers tras un parón (`rejoin`) o abrir con `peers.json`, `dial()` ponía esos peers detrás de los recibidos por PEX; ahora se marcan primero las reconexiones y los peers buenos recordados.
- En canales lentos (varios segundos por pieza), los plazos para saltar una pieza no disponible o resincronizar tras un parón eran fijos (6 s y 15 s) y saltaban demasiado pronto; ahora escalan con la duración real de cada pieza.
- El colchón para segundos visores o reconexiones (`Output.recent`) se recortaba por tiempo de reloj y podía vaciarse tras una pausa del emisor; ahora guarda las últimas piezas equivalentes a `stream.start_behind`.
- Dos peticiones simultáneas por `content_id` distintos del mismo `infohash` podían abrir dos descargas separadas de la misma swarm si coincidían al consultar los trackers guardados.
- En streams con B-frames sin campo DTS (solo PTS), el reordenamiento normal de fotogramas ya no provoca falsos avisos ni marcas de corte en `Timeline`.
- Un peer que fingía ser el emisor (`nt=2`) con piezas falsas muy por delante, que reenviaba chunks duplicados o no pedidos para inflar su velocidad o que enviaba un `PONG` gigante podía desviar el cálculo del directo, acaparar plazas de descarga/subida o consumir memoria de más.
- En streams multiprograma donde una PMT de solo audio aparecía antes que la de vídeo, la búsqueda de fotograma clave podía dejar de esperar al vídeo antes de tiempo.
- Al expulsar la sesión más antigua de la API de sesiones, un cliente que estuviera leyendo de ella podía quedarse esperando en vez de cerrarse al momento; y en `/status`, la tabla de peers se desbordaba en ventanas estrechas.
- Dos clientes que pedían `/ace/getstream` sin `pid` compartían la misma sesión (parar uno cortaba al otro); y al salir varios espectadores seguidos, un temporizador de cierre anterior podía cerrar el canal antes de cumplirse `server.idle_close` desde el último espectador.
- Abrir la base de datos de `[collect]` o comprobar los `.acelive` en disco cada 2 s se hacía de forma síncrona en el bucle de eventos, pudiendo frenar el vídeo en discos lentos o compartidos por red (9p).
- Durante la ráfaga inicial al abrir un canal, las piezas encoladas detrás de otras parecían atascadas al llegar a cabeza, provocando peticiones duplicadas en cadena y colgando a peers sanos en apenas un segundo (`too slow 10 times in a row`).
- En modo servidor (`--http`), parar aceclient (`SIGTERM` / `Ctrl+C`) con algún stream abierto se quedaba esperando a que el cliente colgase hasta el timeout de systemd/Docker (`SIGKILL`); ahora cierra los canales activos, desconecta los clientes y guarda el estado a disco al instante.
- Un nombre de host que resolvía primero a una IP pública y luego a una local (*DNS rebinding*) podía hacer que una conexión se saltara `vpn.source`, o que un tracker público colara peers de tu LAN. Ahora se comprueba la IP a la que se conecta de verdad.
- Un peer, un tracker, un `.acelive` o un cliente HTTP malintencionados podían hacer que aceclient gastara memoria o CPU de más (mensajes o ficheros enormes, miles de avisos repetidos, demasiadas conexiones a la vez). Ahora todo lo que llega de fuera tiene un tope. Un `config.toml` con `nan` o `inf` en un número se rechaza, con un error que dice qué clave es.
- Un `peers.json` corrupto con una lista JSON en vez de objeto podía fallar al abrir un canal; y quitar `log.record` en caliente cortaba las líneas `debug` de una grabación ya en curso.

## [0.5.0] - 2026-12-12

### Añadido

- `[collect]` guarda también quién origina los avisos que los peers se reenvían por el swarm (BROADCAST_V2). El de la última pieza viene del emisor y lleva su dirección: sirve para ver si esa dirección aporta algo que no den ya los trackers y PEX.
- `[collect]` guarda la versión de aceclient y todos los ajustes en uso al empezar y tras cada cambio en caliente del fichero de configuración, y las grabaciones (`[log] record`) apuntan también esos cambios: así se sabe con qué ajustes se tomó cada dato.
- `[collect]` guarda además, de los canales que se ven, cada parón con su causa, las repeticiones y saltos del emisor que se ven en el vídeo y su ritmo real frente al declarado; de cada peer, la versión de su engine y su plataforma; y cada petición a los servidores de resolución, con su código HTTP y la espera que pidieron.

### Cambiado

- `stream.start_behind` pasa de 8 a 30 s: los espectadores empiezan 30 s por detrás del directo. Es el colchón que aguanta las pausas del propio emisor, ahora que sus repeticiones se saltan en vez de enseñarse: en una grabación, ese hueco llegó a 14 s, y la repetición más larga vista fue de 27 s. Si prefieres menos retraso, bájalo en tu `config.toml`.
- aceclient recuerda 60 s de stream para reconocer las repeticiones del emisor, en vez de 300: las grabadas volvían de 15 a 27 s atrás, y con menos memoria un error al reconocer una nunca salta más de 60 s.
- La página `/status` se actualiza cada segundo, en vez de cada 2.
- La licencia pasa de GPL-3.0-or-later a AGPL-3.0-or-later. Usarlo, también como servidor para tu casa, no cambia en nada. Lo que añade: quien ofrezca un aceclient modificado a otros a través de la red tiene que darles también su código. Las versiones hasta la 0.4.2 siguen bajo la GPL.

### Eliminado

- 63 opciones de la configuración que eran ajustes internos, no decisiones de quien usa aceclient: cómo se reparten las piezas entre los peers, plazos y reintentos, límites contra datos hostiles, el ritmo de los repasos en segundo plano y la página `/status`. Siguen con los mismos valores, ahora fijos en el código. La configuración se queda en 37 opciones. Si tienes alguna de las quitadas en tu `config.toml`, se ignora con un aviso (`… is no longer used (now fixed in the code …)`), y `uv run python contrib/prune_config.py config.toml` las quita del fichero. Son: de `[stream]`, `stall_skip`, `stall_resync`, `repeat_memory`, `timestamp_gap`, `av_apart`, `keyframe_wait`, `max_start_bytes`, `pace_span`, `pace_window`, `pace_wait`, `stall_min`, `reconnect_window` y `reconnect_probe`; de `[peers]`, todas menos `extra` y `max_peers`; de `[trackers]`, todas menos `extra`; `[index]` entera (`prune_config.py` quita también su cabecera); de `[vpn]`, `mapping_lifetime` y `mapping_retry`; de `[playlists]`, `workers`, `transport_every`, `unknown_retry`, `unknown_max_wait`, `outage_backoff` y `outage_max_wait`; de `[upload]`, `max_requests`, `rechoke_every`, `optimistic_every` y `min_rate`; de `[server]`, las cuatro `status_*`; y de `[log]`, `status_every`.

### Corregido

- Un emisor cuyo codificador arrancara dos veces en pocos minutos, a la misma marca de tiempo, podía hacer que aceclient tomara su vídeo nuevo por una repetición: el primer fotograma de cada arranque empieza con las mismas cabeceras. Se saltaba hasta los segundos de vídeo enviados desde el arranque anterior, y si aún no existían se esperaba a ellos. Ahora una repetición tiene que tener su primer fotograma entero igual, byte a byte, al que se mandó, no solo su principio. No se ha visto en ninguna grabación; las repeticiones de verdad, que son copias exactas, se siguen saltando igual.

## [0.4.2] - 2026-12-11

### Cambiado

- `config.example.toml` tiene ahora los comentarios en español. El mismo fichero en inglés es `config.example.en.toml`. Los nombres de las opciones no cambian.

### Seguridad

- Un fichero de canal (`.acelive`) hecho a propósito, con listas anidadas miles de veces, se tomaba por una caída de los servidores de resolución: se pausaba la resolución de todos los content ids, una y otra vez. Ahora es un fichero inválido, como cualquier otro.
- Un servidor de resolución que contestara pidiendo esperar para siempre (`Retry-After: inf`, o años) paraba la resolución de content ids hasta reiniciar. Lo que pidan se respeta, pero como mucho `playlists.outage_max_wait` (15 min).
- De la lista de trackers de un canal se usan los 64 primeros. Un fichero con miles, todos apuntando a la misma máquina, hacía que cada aceclient que lo abriera la bombardeara cada minuto. Los canales reales traen pocos (hasta 50 vistos).

### Corregido

- Un fichero de canal firmado con una clave que no es RSA se aceptaba, y luego cada pieza que llegaba hacía colgar al peer que la mandó: el canal no se podía ver. Ahora se rechaza al abrirlo, como fichero inválido.
- Con un flujo que pierde la sincronía MPEG-TS para siempre y llega en trozos pequeños, parte de lo recibido se mandaba al reproductor dos veces.

## [0.4.1] - 2026-12-11

### Corregido

- Al pararlo (`systemctl stop`, `docker stop`), aceclient moría en el acto sin cerrar nada, así que no guardaba los peers buenos de cada canal abierto ni lo pendiente de `[collect]` o de una grabación. Ahora para igual que con Ctrl-C: cierra los canales y termina de escribir (hasta 5 s).
- Con el audio separado del vídeo, una repetición del emisor cuyo audio sí cuadraba hacía salir en el log un falso `audio and video together again`. El audio de una repetición que se deja fuera ya no cuenta, en ningún sentido.
- `[collect]`: las sondas no empezaban hasta 4 h después de arrancar, porque la primera vuelta salía vacía (las listas aún no se habían leído). Ahora empiezan en cuanto se leen. Y el índice de Ace solo se guardaba al abrir un canal: ahora se guarda cada 5 min mientras hay sondas, para poder compararlo con lo que vieron.

### Cambiado

- Las grabaciones (`log.record`) se escriben en un hilo aparte: un disco lento, como una carpeta compartida por 9p, ya no frena el vídeo. Si no da abasto, la grabación se para con un aviso y el canal sigue.
- `[collect]`: cada sonda abre el canal como lo haría un espectador (los mismos peers, límites y plazo) y guarda el veredicto: si consiguió una pieza de vídeo o lo que se le habría dicho al espectador. Antes probaba 5 peers al azar de los que da el tracker, y en los canales con muchos peers casi nunca daba con uno que contestara. Los peers que dan la pieza se recuerdan, así que el siguiente espectador arranca antes. `collect.peers` y `collect.listen` ya no se usan: si los tienes en tu `config.toml`, se ignoran con un aviso.
- Al abrir un canal, los peers que están detrás de la VPN WARP de Cloudflare se prueban los últimos: no aceptan conexiones, y probarlos primero gastaba los primeros intentos. Siguen pudiendo conectarse a nosotros.

## [0.4.0] - 2026-12-11

### Añadido

- Cuando el emisor reenvía de golpe un trozo que ya mandó y luego sigue por donde iba, aceclient ya no descarga la repetición: calcula dónde sigue el vídeo nuevo y salta directamente allí. El reproductor ve el vídeo seguido, sin volver atrás y sin quedarse esperando, también con repeticiones largas, que antes pasaban tal cual. Ver [Parones](https://github.com/donmerendolo/aceclient/blob/main/docs/parones.md).
- Recoger datos de los canales de las listas (`[collect]`, desactivado por defecto): el índice de Ace, las listas, lo que dicen los trackers y los peers, cuántos peers tiene cada canal cada 30 min (pedido en lote) y sondas a cada canal cada 4 h, que comprueban con una pieza que hay vídeo de verdad, en una base de datos SQLite. Es para aprender a distinguir los canales vivos de los muertos sin el índice. Ver [Recoger datos de los canales](https://github.com/donmerendolo/aceclient/blob/main/docs/servidor.md#recoger-datos-de-los-canales-collect).
- Un aviso si, al saltarse una repetición del emisor, el vídeo sigue más adelante de donde iba (`after skipping the emitter's repeat, the video goes on …`): sería vídeo nuevo saltado con ella. No ha pasado en ninguna grabación.
- `/status` enseña, junto a la bajada y la subida, lo recibido y enviado en total desde que se abrió el canal. Un canal cerrado conserva sus datos de cuando se cerró, en gris, en vez de guiones.

### Cambiado

- Cuando un peer cuelga avisando (`CLOSE`, lo que hace un emisor lleno con el que llega, después de pasarle su lista de peers), aceclient cuelga en el acto en vez de esperar 10 s, y no lo vuelve a intentar cada 30 s: cada vez espera el doble. El log lo dice así: `hung up (CLOSE), full: it passed on its peers`.
- Un peer que se va tras haber hablado sale como `left after 300s connected, 4.3 MB sent to it`, en vez de con el error de conexión (`IncompleteReadError`, `ConnectionResetError`): es lo normal, también con los clientes oficiales que se conectan a nosotros.
- En `/status`, un canal se pliega en cuanto se cierra, en vez de un minuto después, y uno abierto ya no se pliega solo por quedarse sin espectadores. Si lo has plegado o desplegado tú, sigue como lo dejaste. `server.status_fold_after` ya no se usa: si lo tienes en tu `config.toml`, se ignora con un aviso.
- Un peer que manda piezas con la firma mal acaba colgado. Una pieza mala se vuelve a pedir entera a un solo peer, así que se sabe quién fue: si todos sus trozos eran de uno, ese; si venían de varios, los trozos que no coinciden con la copia buena. La primera vez sale un aviso; a la segunda pieza, se le cuelga y no se le vuelve a llamar ni a aceptar en 10 min. Antes solo se olvidaba que ese peer tenía la pieza, y podía seguir mandando basura.
- Dos content ids que son el mismo stream (el mismo infohash: sus `.acelive` solo cambian en la categoría o los trackers) comparten un canal en vez de descargarlo dos veces, y su tarjeta en `/status` muestra los dos. Antes, además, las conexiones entrantes iban solo a uno de los dos.
- Con el emisor entre los peers, por dónde va el directo lo marcan sus piezas: lo que otro peer diga tener más allá no cuenta. Antes, con uno o dos peers, uno que anunciara piezas inexistentes decidía dónde empezar.
- Abrir un canal cuyo content id ningún servidor conocía hace poco responde 503 al momento, sin volver a preguntar; y mientras los servidores fallan o piden esperar, uno aún sin resolver responde 502 al momento, en vez de tardar hasta un minuto y medio. Es lo mismo que ya hacían las listas. Ver [Listas](https://github.com/donmerendolo/aceclient/blob/main/docs/servidor.md).

### Eliminado

- `stream.repeat_max_skip`: una repetición ya no pasa tal cual por ser larga. Se salta siempre: si la pieza donde sigue el vídeo aún no ha salido, se espera a ella como a cualquier otra, sin descargar la repetición. El reproductor ve una pausa, nunca vídeo repetido. Si lo tienes en tu `config.toml`, se ignora con un aviso.
- `peers.numbering_span` y `stream.pid_switch`: seguir a un emisor que reinicia con otra numeración de piezas o que pasa el vídeo a otro PID. Ninguna grabación lo ha mostrado, y el emisor oficial sigue la numeración al reiniciar. Si pasara, el canal se cerraría sin vídeo y al reabrirlo seguiría bien. Si los tienes en tu `config.toml`, se ignoran con un aviso.
- `stream.repeat_match_bytes` y `stream.reorder_tolerance`: una repetición tiene siempre que tener los mismos bytes, y las marcas de tiempo se siguen por las de decodificación, que no retroceden con los fotogramas B, así que ya no hace falta un margen. Con esto también se quitan repeticiones de menos de 1 s, que antes pasaban. Si los tienes en tu `config.toml`, se ignoran con un aviso.

### Corregido

- Cuando un emisor reiniciaba el reloj de su vídeo y volvía a pasar por marcas de tiempo ya enviadas, aceclient tomaba el vídeo nuevo por repetido: lo quitaba y acababa cerrando el canal (`the stream has only repeated itself`). Ahora una repetición tiene que tener las mismas marcas y los mismos bytes. En una grabación de un canal real se dejaban fuera 64 s de vídeo nuevo; ahora, ninguno, y las repeticiones de verdad se siguen quitando.
- Los emisores que mandan el vídeo a ráfagas (segmentos de unos 6 s de golpe) ya no salen como parados en cada pausa entre ráfagas. Las piezas de una misma ráfaga ya no cuentan como huecos, y al abrir el canal, mientras no se conoce su ritmo, solo cuenta como parón una pausa más larga que el colchón (`stream.start_behind`). En una grabación de 5 min, de 15 parones quedan los de verdad: el emisor congelado de 8 a 23 s.
- Un parón con el emisor como único peer ya no se achaca a `stale peer connections … reconnecting found it …` cuando no se había reconectado nada: es `emitter`.
- `[collect]` se paraba al empezar (`collecting data stopped: OperationalError('disk I/O error')`) si el directorio de estado es una carpeta compartida con una máquina virtual (9p, como `/var/lib` de una VM en unraid): la base de datos usaba un modo de SQLite que necesita memoria compartida. Si la tienes de antes, borra `collect.sqlite`, `collect.sqlite-wal` y `collect.sqlite-shm` con aceclient parado.
- Al quitar una repetición del emisor ya no se ve un salto de imagen (bloques de la imagen nueva con la de antes) justo después. El emisor corta el stream a mitad de un fotograma, reenvía el trozo y sigue con el resto de ese fotograma; aceclient quitaba la repetición por fotogramas enteros y con ella se iba ese resto. Ahora el stream sigue justo en el byte donde se cortó. En una grabación de 6 min con cuatro repeticiones, el decodificador veía un fotograma roto tras cada una; ahora, ninguno.
- Cuando aceclient se salta piezas (`piece … unavailable, skipping to …`, `stalled … resyncing at …`), el vídeo sigue en el siguiente fotograma clave en vez de en mitad de uno: el reproductor ve una pausa breve en vez de imagen rota hasta el siguiente fotograma clave.
- Un peer ya no puede llenar la memoria de aceclient mandando estadísticas (MYINFO) con claves inventadas: solo se guardan las que tienen sentido.
- Un tracker o servidor que conteste con una respuesta enorme ya no llena la memoria: más de 32 MB se rechaza (el índice de Ace, lo más grande que se descarga, ocupa unos 0,4 MB).
- Un `.acelive` con tamaños de pieza absurdos (millones de trozos por pieza, o una pieza más pequeña que su firma) se rechaza al abrirlo, en vez de poder colgar el servidor entero en cuanto un peer anunciaba una pieza.
- Con las listas sin filtrar (lo que viene por defecto), los content ids que ningún servidor conocía se volvían a preguntar todos tras cada reinicio, y el primero que se marcaba de nuevo borraba los demás de `unknown.json`: el fichero solo se leía al filtrar una lista.
- Ya no salen ráfagas de `socket.send() raised exception.` en el log cuando un peer corta la conexión justo cuando se le piden piezas.

## [0.3.0] - 2026-12-10

### Añadido

- PEX: aceclient conecta también a los peers que le pasan los demás peers, no solo a los de los trackers, y los prueba primero, porque alguien está conectado a ellos en ese momento. Les pide la lista nada más conectar, en vez de esperar hasta un minuto a que la manden. Los trackers dan muchas direcciones que ya no contestan, así que en los canales con pocos peers alcanzables debería encontrar vídeo antes.
- En `/status`, cada peer muestra también lo que le estamos subiendo ahora (subida KB/s).
- Grabar un canal para depurarlo (`[log] record`): sus mensajes con cada peer, las piezas, el vídeo que sale y su log completo, de los últimos minutos. Ver [Grabar un canal](https://github.com/donmerendolo/aceclient/blob/main/docs/parones.md#grabar-un-canal).

### Cambiado

- Cuando un peer le pide una pieza que no tiene, aceclient se lo dice (LOST), como el engine oficial, y el peer la pide a otro enseguida en vez de esperar varios segundos.

### Corregido

- Los canales cuyo `.acelive` lleva la clave `access` se buscaban con una infohash equivocada, así que parecían muertos: 0 peers y fuera del índice de Ace. No se ha visto ninguno, pero el engine la cuenta.
- Un nodo de soporte de Ace (un repetidor suyo) podía tomarse por el emisor: en `/status`, en la causa de los parones y en cómo se reconecta tras uno. Ahora el emisor se reconoce por lo que él mismo dice al conectar.
- En `/status`, las columnas de la tabla de peers ya no cambian de ancho cuando cambia lo que dicen (un peer que se va, una cifra que crece).
- Un ajuste que es una lista, escrito en `config.toml` sin corchetes (`record = "all"` en vez de `["all"]`), impedía arrancar con un error incomprensible. Ahora aceclient dice qué ajuste está mal y qué esperaba.
- En `/status`, la página ya no se desplaza hacia un lado cuando aparece la barra de scroll (al desplegar canales), ni el log de un canal cuando se llena.

## [0.2.1] - 2026-12-04

### Cambiado

- El filtro de listas viene desactivado (`[playlists] filter = false`): el índice de canales vivos de Ace deja fuera canales que sí están emitiendo, a veces todos los de un proveedor, y el filtro los quitaba. Las listas se sirven enteras hasta que haya una forma mejor de saber qué canales están vivos ([#10](https://github.com/donmerendolo/aceclient/issues/10)). Si lo tenías puesto a mano en tu `config.toml`, sigue como lo tengas.

### Seguridad

- aceclient ya no conecta a las direcciones basura que dan algunos trackers. Antes conectaba, por ejemplo, a `0.0.0.0`, que en Linux es la propia máquina. Ahora descarta también los puertos por debajo de 1024, el multicast y el broadcast. Y si el tracker está en internet, descarta las direcciones de la propia máquina y de la red local, así un tracker no puede hacer que aceclient llame a tus servicios locales.

## [0.2.0] - 2026-12-04

### Añadido

- Las sesiones del engine, para proxies hechos para él: `pid` y `format=json` en `getstream`, las estadísticas de cada sesión (`/ace/stat/...`) y pararla (`/ace/cmd/...?method=stop`). A diferencia del engine, un cliente nuevo no corta a los que ya están viendo el canal.
- La página `/status` en español, con un botón para cambiar entre español e inglés. Sale en español si tu navegador lo está.

### Cambiado

- `/ace/getstream` responde, como el engine, con una redirección (`302`) a la URL de vídeo de una sesión (`/ace/r/<infohash>/<sesión>`). Dispatcharr y los reproductores la siguen solos; con `curl` hace falta `-L`.

### Corregido

- Los canales permanentes de proveedor (sus transports llevan `provider_sid`) se daban por muertos: aceclient calculaba mal su infohash, así que no encontraba peers y no los veía en el índice de Ace, y el filtro de listas los quitaba. Al actualizar, la infohash de cada content id con transport guardado se vuelve a calcular sola.

## [0.1.0] - 2026-12-02

Primera versión pública.

### Añadido

- Reproduce canales live de Ace Stream sin el engine oficial, a partir de un content id, un enlace `acestream://` o un `.acelive` (fichero o URL).
- Desde la terminal abre el reproductor (`mpv`, `vlc` o `ffplay`, u otro con `--player` o `stream.player`) y termina al cerrarlo; con `|` o `-o`, escribe el MPEG-TS ahí.
- Modo servidor compatible con el engine (`/ace/getstream?id=`): un canal compartido entre todos los que lo ven, el `200` con el primer vídeo y `503` si el canal muere antes, y cada espectador empieza en un fotograma clave.
- Listas M3U con solo los canales vivos según el índice de Ace (`/ace/playlist/<nombre>.m3u`), por lista o con un patrón.
- La página `/status`, con el estado, los peers y el log de cada canal.
- `--check`: lo que dice el índice de Ace de uno o varios canales.
- `--version`.
- Configuración en TOML (`-c`), que se vuelve a leer sola cuando cambia.
- Todo el tráfico por una VPN (`vpn.source`), peers entrantes por port forwarding NAT-PMP, y un servicio de systemd aislado en `contrib/`.
- Subida a otros peers, como el motor oficial, con límite de velocidad (`upload`).
- Diagnóstico de parones: cada parada dice cuánto duró y de quién fue la culpa.
- Funciona en Linux, macOS y Windows, y se instala con `uv tool install aceclient-p2p`, como binario (Linux, Windows y macOS) o como imagen de Docker (`ghcr.io/donmerendolo/aceclient`).
