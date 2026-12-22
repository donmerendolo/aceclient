# Protocolo y funcionamiento interno

Cómo habla aceclient con Ace Stream y cómo decide qué pedir a quién. Para quien quiera entender o tocar el código; para usarlo no hace falta.

## Protocolo (engine 3.2.11)

Lo he sacado instrumentando el engine oficial (`live.so`, `Transport.so`, `CoreApp.so`, que son Cython con las cadenas ofuscadas) y validado contra él en local: un nodo emisor oficial (`--stream-source-node`), un cliente oficial y este cliente.

### content_id → transport file

- `content_id`: id publicado del canal; la respuesta de `gettorrent` se da por buena si su firma (`sig`) y el nonce `r` cuadran, o si el fichero hashea al id. Ojo: no es una autenticación real. La clave de la firma viaja en todos los engines y va por HTTP sin cifrar (por HTTPS no hay nada que usar: medido el 2026-12-21 en los nueve servidores, el certificado de siete está caducado, y aun sin comprobarlo `/gettorrent` da 404; los otros dos cortan la conexión), así que alguien en el camino (la salida de la VPN, por ejemplo) podría colar otro fichero entero —con su propia clave pública RSA, sus propios trackers y piezas firmadas con esa clave— y pasaría la verificación RSA igual. La firma RSA de las piezas garantiza integridad frente a los peers del swarm respecto al `.acelive` resuelto, no autenticidad independiente del emisor frente a un ataque en el camino al resolver el `content_id`.
- `GET http://s{1,2,3}.torrentstream.{info,net,org}/gettorrent?_n=3.2.11&_p=linux&_r=<rand>&_v=3021100&pid=<content_id>&_s=<firma>`
  - `_s = sha1("k=v#k=v#..." (claves ordenadas) + REQUEST_SECRET)`.
- Respuesta: `<response sig=".." r="<_r>"><torrent>base64(acelive)</torrent><checksum>sha1(acelive)</checksum></response>`. El `checksum` no es el content id y no prueba nada: viene en la misma respuesta. El fichero devuelto tampoco hashea al content id (el id es del fichero publicado, no de esta copia).
  - `sig = sha1(xml_sin_el_atributo_sig + RESPONSE_SECRET)`.

### Transport file (`.acelive`)

- `b"AceStreamTransport\x00\x02"` seguido de `AES-128-CBC(bencode(dict))` con clave e IV fijos (están en el código) y padding PKCS#7.
- Claves: `name, authmethod (RSA), pubkey (DER), piece_length, chunk_length, bitrate, trackers, ...`
- `infohash = sha1(bencode([[k, v], ...]))` sobre `name, authmethod, pubkey, piece_length, chunk_length, bitrate` y, si están presentes, `premium, commerce, provider_key, provider_sid, access, sharing, private, license`, en ese orden. Ninguna otra clave entra: ni los trackers, ni `permanent`, `quality`, `categories`, `allow_public_trackers`, `meta_trackers` o `startup_nodes`, ni una inventada.
  - Comprobado con el código del propio engine 3.2.11: arrancado como en el laboratorio, con un hilo dentro del proceso que llama a su `TransportDescriptorBT(0, dict)` con el diccionario del transport (el manejador HTTP rechaza los transports que no vienen de Ace, esa clase no). De todos los órdenes posibles de las siete primeras claves opcionales, solo ese da las mismas infohashes que el engine en transports reales y en otros con todas las claves a la vez. `access` (que no lleva ningún transport real visto) se añadió en diciembre de 2026 al leer el código, y se comprobó igual. El código también menciona `tns`, pero una clave `tns` en el transport no cambia la infohash del engine. Los tests (`test_transport.py`) llevan canales inventados con la infohash que dio el engine para cada uno.
  - `provider_sid` (64 bytes) lo llevan los canales permanentes de proveedor, siempre con `provider_key` y `permanent`: unos 105 de los 2.673 transports de una instalación real. Hasta la 0.1.0 faltaba en la lista, así que esos canales se buscaban con otra infohash: 0 peers en los trackers y fuera del índice de Ace, como si estuvieran muertos. En esa instalación, los 99 que emitían en ese momento estaban en el índice solo con la infohash corregida.

### Trackers

Son trackers BitTorrent normales (HTTP compact o UDP BEP 15) y se consultan con el infohash de arriba.

### Wire protocol

- Handshake: `\x11AceStreamProtocol` + 8 bytes a cero (el engine también los manda a cero) + infohash + peer_id (`R30------` + 11 caracteres). Cuando es el engine el que conecta, manda el peer_id solo después de recibir nuestro handshake.
- Mensajes: `<u32 len><u8 id><payload>`.

| id | mensaje | payload |
|---|---|---|
| 0x14 | EXTEND | `\x00` + bencode(dict) firmado (ver abajo). **Obligatorio**: sin él el peer cierra la conexión |
| 0x02 / 0x03 | INTERESTED / NOT_INTERESTED | — |
| 0x00 / 0x01 | CHOKE / UNCHOKE | — |
| 0x08 | CANCEL | `u64 pieza, u16 chunk` |
| 0x0a | LOST | `u64 pieza`: el peer no tiene (o ya no tiene) esa pieza. El engine lo manda cuando le piden una pieza que no tiene, y quien lo recibe la pide a otro. aceclient hace lo mismo, y además lo manda por cada pieza que saca de las que sube |
| 0x05 | BITFIELD | `u64 primera_pieza, u32 n, bits (MSB primero)`. Existe otra forma con dos `f64` de hora tras `n`, que el engine solo manda a peers ≤ 3.0.3 (medido: entre 3.2.11 el emisor y el cliente mandan y aceptan la corta) |
| 0x04 | HAVE | `u64 pieza` |
| 0x06 | REQUEST | `u64 pieza, u16 chunk` |
| 0x0e | HP_REQUEST | igual que REQUEST. Visto en el código del engine y medido en el laboratorio: cada segundo el engine mira lo que tiene pedido a cada peer; si una petición lleva más de 5 s sin respuesta, manda CANCEL a ese peer y pide la pieza entera, con HP_REQUEST, al peer más rápido que la tenga (también en 3.1.75rc4, no solo en 3.2.x). Quien lo recibe lo sirve antes que toda la cola de REQUEST normales; dentro de la misma prioridad la cola de subida tampoco es FIFO, sino que sirve antes el índice de pieza más bajo. aceclient lo atiende como un REQUEST |
| 0x07 | PIECE | `u64 pieza, f64 timestamp, u16 chunk, datos` |
| 0x0d | CLOSE | — (vacío): quien lo manda va a colgar. Un emisor lleno (sin sitio en `max_peers`) se lo manda al que llega, justo después del handshake y de su lista de peers (PEERS), y cuelga a los 10 s; medido en el laboratorio, igual con aceclient que con un cliente oficial: echa al que llega, no a uno por ser quien es. Al parar el engine (`SIGTERM` o `stop` de la API) o ~15 s después de cerrar el reproductor, el engine corta el TCP sin mandar CLOSE ni PEERS. aceclient cuelga en el acto al recibir CLOSE y vuelve a intentarlo cada vez más tarde (30 s, 60 s, 2 min…) |
| 0x22 / 0x23 | PING / PONG | `u32 seq, u32 n`; el PONG repite esos 8 bytes y añade `n` bytes de relleno (medida de ancho de banda) |
| 0x0b | MYINFO | dict bencode con claves de una letra, cada segundo; tras el primero solo van las que cambian. Ver la tabla de abajo. aceclient manda el suyo imitando al cliente oficial y usa `r` para ver si un peer sabe de piezas más nuevas que las que nos ha anunciado |
| 0x0c | PEERS (PEX) | los peers a los que está conectado quien lo manda, nosotros incluidos, más o menos cada minuto. Ver abajo |
| 0x24 | BROADCAST_V2 | sobre para avisos que se reenvían por el swarm; los que se ven en directo son LAST_PIECE_V2 (tipo 4, del emisor con cada pieza nueva) y STREAM_STATUS (tipo 6, cuando cae o vuelve su fuente). Ver abajo. Se ignoran |

- aceclient manda el mismo EXTEND que el engine oficial como descargador: `ace_metadata_version`, `lsp`, `m` (`ut_metadata`), `mi` (estadísticas), `nt`, `p`, `platform`, `pv`, `stream_statuses`, `ts`, `tt`, `v` y `yourip` (la IP del otro peer tal como la vemos). `nt` es el tipo de nodo: 1 un cliente, 2 el emisor, 3 un nodo de soporte de Ace, 4 un nodo de arranque. aceclient reconoce al emisor por él.
- Firma del EXTEND: el dict incluye `node_id` (clave pública Ed25519) y `signature`. Primero se pone `signature = 64 bytes a cero` y se hace el bencode. La firma es `ed25519(sha256(bencode))`, y se sustituye en el bencode en el lugar del placeholder. Con `{m, v, pv}` más la firma basta.
- Resolución por `infohash` (`ut_metadata`, medido contra peers reales y confirmado en `Connecter.py` / `MiniBitTorrent.py` del engine): los servidores HTTP `torrentstream` (`/gettorrent`) no resuelven por `infohash`, pero tanto clientes (`nt=1`) como emisores (`nt=2`) contestan en ~0,25 s a un mensaje `EXTEND` con el sub-id de `ut_metadata` del peer y payload bencode `{msg_type: 0, version: 1, full: 1}`, devolviendo `{msg_type: 1, full: 1, total_size: N}` seguido del `.acelive` completo. Los nodos de soporte (`nt=3`, `node.so`) anuncian `ut_metadata` en su `EXTEND` pero cierran la conexión en cuanto reciben la petición, así que aceclient no les pregunta. Como `infohash` compromete criptográficamente `pubkey`, `authmethod`, `piece_length`, `chunk_length`, `bitrate` y `name`, comprobar `Transport(data).infohash == infohash` impide que un peer falsifique el canal (solo podría tocar campos fuera del hash como `trackers`, por lo que aceclient conserva también los trackers de arranque). Los `.acelive` verificados se guardan en `transports/ih-<infohash>.acelive`.
- PEERS, medido en el laboratorio contra el engine 3.2.11 y visto en su código: una cabecera de 16 bytes (`u8` versión de PEX, 5; `u16` número de peers; `u32 17`; `u32` tamaño de cada entrada, 108; `u32` CRC32 de las entradas, y un `u8`; si el CRC32 pasa de $2^{31}$, el engine guarda $2^{31} - \mathrm{crc}$, medido) y luego una entrada por peer. En cada entrada, `[11:15]` es su IPv4, `[15:17]` su puerto, `[17]` el tipo de nodo (2 el emisor, 1 los demás) y `[39:59]` su peer id. El resto son sus velocidades (en escala logarítmica), piezas más antigua y más nueva, distancia y ping hasta el emisor, versión, ASN y país. Las direcciones son siempre IPv4. Un engine de versión mayor que 3.1.25 contesta enseguida a GET_PEERS (`0x26`): `i32` versión del mensaje (1), `i32` cuántos peers como mucho, y tres `u8`: incluir los que conoce pero no tiene conectados, dar el puerto externo de cada uno, y mandar las entradas largas (120 bytes). aceclient se lo manda una vez al conectar, como el engine (50 peers, con los conocidos, con puerto externo, entradas cortas), y en el laboratorio el emisor contestó en 2-3 s en vez de al minuto. aceclient usa solo la dirección. Quita la suya (por el peer id) y las que no pasarían el filtro de los trackers, tomando como referencia la dirección de quien lo manda: un peer en internet no puede mandarnos a la red local. Guarda como mucho 1000 peers aprendidos así, y los prueba antes que los de los trackers, porque alguien está conectado a ellos ahora. Las direcciones de Cloudflare `104.28.0.0/16` (las salidas de su VPN WARP, que no acepta conexiones entrantes) se prueban las últimas: en la primera base de datos de `[collect]` hubo 634 intentos de conectar a ellas y ninguno contestó, aunque sí se conectaban a nosotros. No se descartan, porque es una sola medida. Un mensaje que no encaja con este formato, o cuyo CRC32 no cuadra, se ignora. aceclient también manda PEERS, como el engine: cada minuto, y en el momento a quien se lo pide con GET_PEERS (como mucho uno cada 15 s), solo a engines de versión mayor que 3.1.25 (los que leen la versión 5). Lleva los peers con los que tiene conexión hecha, hasta 50, cada uno en el puerto en el que escucha (el que marcamos, o el `p` de su EXTEND si llegó él; sin él no va), y nunca los que no podría marcar quien lo recibe por el filtro de arriba, los que piden no ser conocidos (`pn` en su EXTEND, un emisor detrás de nodos de soporte), ni los nodos de Ace (`nt` 3 y 4). De cada uno pone solo lo que sabe: dirección, tipo de nodo, peer id, si lo marcó él (accesible) y sus piezas más antigua y más nueva; las velocidades van a 0 y el resto como el engine escribe lo que no sabe (`-1`, `--`), medido en un PEERS del emisor oficial. En el laboratorio (`pex`), un cliente oficial al que el tracker le oculta el emisor llega a él por el PEERS de aceclient.
- BROADCAST_V2, visto en el código del engine y medido en el laboratorio: un sobre para avisos que recorren el swarm. Contando desde el byte del id: `[1:3]` versión (2), `[3:5]` dónde empieza el aviso (52), `[5:7]` TTL, que baja en 1 en cada reenvío, `[7:9]` el TTL inicial (64), `[9:13]` y `[13:15]` la IPv4 y el puerto de quien lo originó, `[15:35]` su peer id, `[35:43]` un número de secuencia (su hora en ms), `[43]` el tipo de aviso y `[44:52]` su hora en µs. En directo se ven dos tipos: el tipo 4, LAST_PIECE_V2 (`{a: última pieza, b: su hora}`, 75 bytes en total), que el emisor manda con cada pieza nueva; y el tipo 6, STREAM_STATUS (`{a: stream_id, b: estado}`), que el emisor manda en cuanto cae su fuente (`b=0`, cada 2 s sin cerrar conexiones) y cuando vuelve (`b=1`). El cliente oficial reenvía ambos a sus vecinos con el TTL en 63 y el emisor como origen (medido en el laboratorio). Hay otros avisos (buscar quién tiene un trozo del pasado, pedir peers, abrir o cerrar conexiones). Ninguno lleva firma. aceclient no reenvía ninguno ni los usa para nada; con [`[collect]`](servidor.md#recoger-datos-de-los-canales-collect) activado, guarda quién originó cada uno y los payloads distintos de LAST_PIECE_V2.
- Descubrimiento en la red local (medido en el laboratorio): cada ~15 s, el engine manda un datagrama UDP multicast a `239.255.17.18:32968` con `\x01` + infohash + puerto (`u16`) + peer id, y los engines en la misma red se conectan entre sí (`pex_multicast_force_connect`). aceclient ni lo manda ni lo escucha.
- Mensajes vacíos (longitud 0): keepalive que manda el engine y aceclient acepta.
- Pieza = `piece_length` bytes, que son `contenido TS (piece_length - 96)` + firma RSA-768 PKCS#1 v1.5 de `sha1(contenido)`. Concatenando los contenidos en orden sale el MPEG-TS continuo; la salida arranca en el primer paquete TS alineado.

### Mensajes que aceclient no usa

El engine 3.2.11 define 34 mensajes. aceclient trata o ignora a propósito los de la tabla de arriba; estos son los demás. No le hacen falta para ver un directo. La columna de la derecha dice dónde se ha visto cada uno: «laboratorio» es entre engines oficiales, mandado por ellos ([`lab/protocol.sh`](../lab/README.md#lo-que-se-dicen-los-engines)); «código» es solo leído en `live.so`, sin confirmar.

| id | mensaje | qué es | visto en |
|---|---|---|---|
| 0x09 | PORT | un resto de BitTorrent: el engine 3.2.11 cierra la conexión al recibirlo como mensaje desconocido | laboratorio |
| 0x0f | BROADCAST | la forma antigua de BROADCAST_V2, sin versión, TTL inicial ni hora: `u16 TTL, IPv4, u16 puerto, peer id, u64 secuencia, u8 tipo` y el aviso | laboratorio, peers reales |
| 0x10 / 0x25 | UNICAST / UNICAST_V2 | un aviso con destinatario, que pasa de peer en peer hasta él | laboratorio (solo V2) |
| 0x12 | CHANGEPOS | `u64 pieza, u32 ventana`: a dónde ha saltado la reproducción de quien lo manda, y cuántas piezas abarca | laboratorio, peers reales |
| 0x13 | SEEK | `u32 hora, u32 segundos`: ¿tienes el directo de esa hora? | laboratorio |
| 0x15 | SEEKRESP | `u32 hora, u64 primera pieza, u32 su hora, u32 n, bits`: la respuesta | laboratorio |
| 0x18 / 0x19 | SEEKPOS / SEEKPOSRESP | lo mismo por stream y número de pieza, en los canales HLS | laboratorio |
| 0x16 | HLS_METADATA_STREAMS | la lista de streams de un canal HLS | código |
| 0x20 | HLS_METADATA_PIECE_LIST | la lista de segmentos de un stream HLS | laboratorio |
| 0x21 | HLS_STARTED_DOWNLOAD | `u32 stream, u64 pieza`: ya estoy bajando yo ese segmento del servidor | laboratorio |
| 0x27 | LOG_DATA | datos de log | código |

- **Retroceder en el directo.** El cliente manda SEEK a cada peer y además lo difunde por el swarm (aviso de tipo 1). Quien tiene esa hora contesta con SEEKRESP, y a la difusión con un UNICAST; entonces el cliente se conecta con quien ha contestado. En el laboratorio, un cliente sin conexión con el emisor recibió su respuesta a través de otro cliente. Si un peer no tiene esa hora, contesta con un SEEKRESP vacío, y a los 5 s sin nada el cliente vuelve al directo.
- **CHANGEPOS** sale al retroceder y al volver al directo. El engine que lo recibe guarda la posición y, si le faltaba por anunciar algo de esa zona, manda un BITFIELD con ello. aceclient no contesta.
- **Un fallo del engine 3.2.11.** Hay otra difusión, RANGE (tipo 2), que busca por número de pieza en vez de por hora. El engine la manda cuando lleva unos 60 s parado lejos del directo, pero la etiqueta como tipo 1, el de la hora: quien la recibe toma el número de pieza por una hora y no contesta, aunque tenga la pieza (medido en el laboratorio). Los avisos de tipo 1 que se ven en los canales reales con un número de pieza son estos.
- **Según la versión.** A un peer que se presenta como 3.0.3 el engine no le manda avisos y le manda el BITFIELD largo (con dos `f64` de hora); a un 3.1.0 le manda BROADCAST (sin PING, con MYINFO siempre completo y una versión anterior de PEERS), y a un 3.2.11, BROADCAST_V2. El aviso de la última pieza lleva en BROADCAST una lista, `[pieza, hora]`, en vez de `{a, b}`. A quien dice ser 3.0.3 le exige además los formatos de entonces: corta la conexión si le llega un MYINFO, un REQUEST o un CANCEL con la longitud de ahora.
- **Elección y descarte de peers en el cliente oficial (medido en el laboratorio).** Para cada pieza elige el peer con menor tiempo medio por chunk (el más rápido acapara las peticiones). Cuando le sobra velocidad y valora soltar a un peer (`want_close`), suma lo que cada uno declara en MYINFO `o` + `p` (bajada dedicada y bajada del canal).
- **HLS.** Dos clientes que ven el mismo canal HLS se pasan la lista de segmentos y se avisan de los que ya están bajando, para no pedirlos dos veces al servidor. Si los dos empiezan el mismo segmento a la vez, el aviso llega tarde y lo bajan ambos: de unos 20 segmentos vistos, entre 11 y 18 bajados según la prueba. aceclient no admite estos canales.
- **Lo que puede llevar un UNICAST.** Además de respuestas, en el código hay una lista de peers, una petición de logs y peticiones de abrir o cerrar una conexión con otro peer. No se han visto en el laboratorio ni en canales reales. aceclient no atiende ningún UNICAST.

### Sin comprobar

Hasta diciembre de 2026 todo esto salía de mirar lo que pasa por la red en el laboratorio, con un solo engine, el 3.2.11. Desde entonces también se ha leído el código de directo del engine (`live.so`, decompilado y sin ejecutarlo), y eso ha aclarado LOST, PEERS, BROADCAST_V2 y CLOSE, y los mensajes que aceclient no usa (arriba). Lo que se dice de él sin haberlo medido se marca como tal donde aparece, como el reparto de plazas y los cortes en [Subida](subida.md#por-qué-importa-subir). Falta:

- **Versiones nuevas:** aceclient se presenta como un 3.2.11 (`v` del EXTEND, peer id `R30`). Es la última versión para Linux en la web de Ace; las posteriores (como la 3.2.17) parecen ser para otros sistemas. No se sabe si los engines más nuevos lo tratan distinto. Un usuario sin puertos abiertos vio que los emisores lo cortaban a los 10 s (`choked=True`) mientras un engine en la misma red bajaba sin problemas.
- **Mensajes sin ver:** los marcados «código» en la tabla de arriba, el UNICAST antiguo (`0x10`) y los usos de UNICAST que no son respuestas a una búsqueda.
- **CHANGEPOS al empezar:** dos peers reales lo mandaron menos de medio segundo después de pedirles aceclient esa misma pieza. No se sabe por qué.

## La API HTTP del engine

Lo que hace el engine 3.2.11 con `getstream`, `/ace/stat` y `/ace/cmd`, medido en el laboratorio (el engine como cliente, en `127.0.0.1`, frente a su propio emisor; el manejador HTTP del engine no se puede decompilar). La [documentación de Ace](https://docs.acestream.net/developers/api-reference/) solo da los nombres de los parámetros y un ejemplo; lo que aceclient imita está en [Servidor](servidor.md#api-de-sesiones-como-el-engine).

- `getstream` sin `format` responde `302` a `/ace/r/<infohash>/<hash>`, que redirige otra vez (`302`) a `/content/<infohash>/<número aleatorio>`, el vídeo. Con `format=json`, `200` y `{"response": {infohash, playback_session_id, playback_url, stat_url, command_url, is_live: 1, is_encrypted: 0, client_session_id: -1}, "error": null}`. `HEAD` da `501`.
- El `<hash>` de las URLs depende solo del `pid`: sin `pid` es siempre `f528764d624db129b32c21fbca0cb8d6`, el mismo que en el ejemplo de la documentación de Ace, con otro canal y otra máquina. `playback_session_id` es otro valor, que cambia con cada sesión.
- **Una sesión por canal.** El mismo `pid` recibe la misma sesión; otro `pid` crea una que sustituye a la anterior (un `stop` a la vieja responde `unknown playback session id`). **Un lector por canal:** con uno leyendo, otro cliente (con otro `pid` o sin él) recibe 0 bytes y se corta; el primero sigue.
- `/ace/stat` es en realidad **por canal**: con un hash de sesión inventado y el infohash de un canal abierto devuelve sus datos; con un infohash desconocido, `unknown playback session id`. Antes de que nadie lea, `{"response": {}, "error": null}`.
- `status` fue siempre `dl`, también con el emisor congelado 30 s (`prebuf` no apareció: el emisor estaba en la misma máquina). Un parón solo se nota en que `downloaded` no crece, `speed_down` baja poco a poco (es una media) y `livepos.pos` no avanza.
- `speed_down` y `speed_up` en KB/s, enteros; `downloaded` y `uploaded` en bytes, acumulados del canal (no de la sesión).
- `livepos`, todo como texto: `pos` es la hora Unix (del emisor) de lo último que salió hacia el lector, y se para cuando nadie lee; `last` y `live_last`, la del directo; `live_first` y `first_ts`, 1800 s antes (su ventana); `is_live` pasa a `"0"` cuando `pos` queda entre 14 y 22 s por detrás de `last`; `buffer_pieces` siempre `"15"`.
- `/ace/cmd/...?method=stop` responde `{"response": "ok", "error": null}` según la documentación; con una sesión desconocida (o un `method` desconocido sobre ella), `{"response": null, "error": "unknown playback session id"}`.
- Errores: siempre `200` con `{"response": null, "error": ...}` en JSON: `missing content descriptor` (sin `id`, `content_id`, `infohash` ni `url`) o `failed to load content` (no se pudo cargar). Sin `format=json`, `500` con `failed to load content`.
- Sin lectores, el engine siguió descargando el canal más de 2 minutos.

## Ritmo del emisor

El bitrate que declara el canal suele no ser el real (en grabaciones reales llega a ir 8–14× por encima, lo que colocaba el arranque varios minutos detrás del directo). aceclient mide el ritmo directamente de los DTS de vídeo dentro de cada pieza MPEG-TS firmada: agrupa los segmentos continuos con pasos dentro de ±0,5 s (lo que tolera también streams con B-frames y solo PTS) e interpola los cortes internos con el paso mediano, así que las pausas y ráfagas del emisor —o una hora inventada en `PIECE`— no distorsionan la medida.

Al abrir un canal, aceclient toma como estimación inicial el último ritmo medido para ese `infohash` (guardado en `paces.json`, si existe) o el declarado, calcula la pieza candidata `start_0`, y pide en paralelo `start_0` y una pieza sonda pegada al directo (`newest - 1`). Con los DTS de ambas mide directamente cuántos segundos reales de vídeo hay entre `start_0` y el borde en vivo (si el span entre `start_0` y la sonda no coincide dentro de 0,65–1,55× con las duraciones individuales —por un corte o repetición en medio—, cae a la media de ambas piezas; si la sonda llega primero y discrepa más de 1,8× de la estimación inicial, re-apunta de inmediato sin esperar a `start_0`). Si el colchón real cae dentro de `[4/5, 6/5]` de `stream.start_behind` (24–36 s con el valor por defecto de 30 s, o ya en la pieza entera más cercana en canales de piezas muy largas), empieza a emitir al instante y conserva la pieza sonda para reaprovecharla cuando llegue su turno; si queda fuera, hace hasta 2 saltos correctivos antes de emitir el primer byte. Los canales sin DTS de vídeo caen al método de respaldo basado en las marcas `PIECE.ts`.

Las horas de cada mensaje `PIECE` se siguen anotando igualmente para calcular la antigüedad del vídeo (`stream.max_age`) y diagnosticar si un parón se debió a una pausa del emisor (`gap()` / `late news`). La firma cubre solo el contenido de la pieza, no su número ni su hora: un peer podría poner una hora inventada del pasado en `PIECE` (lo que afectaría a `late news`, pero no al ritmo ni a la colocación del arranque, ni a la antigüedad: esta se mide con la hora más nueva que ha llegado, que una hora inventada del pasado no puede bajar, y una del futuro más allá de 60 s se descarta). No se ha visto pasar; en las grabaciones, los peers reenvían la hora del emisor tal cual. La antigüedad compara además el reloj del emisor con el nuestro: el del emisor grabado iba a 0,1 s del nuestro, pero es uno solo; `[collect]` guarda la hora de las piezas que sondea, así que dirá cómo van los demás.

aceclient no contempla que el emisor reinicie con otra numeración de piezas: no se ha visto nunca. Si pasara, el canal se quedaría sin vídeo y se cerraría a los 60 s (`stream.dead_after`), y al volver a abrirlo empezaría en la numeración nueva. No pasa porque el emisor oficial guarda el último número en un fichero (`.restart`, en el binario 3.2.11) y al volver sigue desde él (`restarting stream from piece %d`), y los canales grabados iban por la pieza diez millones. Solo empezaría de cero si ese fichero se pierde.

## De qué emisor sale cada canal

El nombre que un canal tiene en su fichero de transporte es el que le puso quien lo emite al arrancar el stream, y suele llevar su marca (un dominio como `emisor.example`, o un lema); el de una lista M3U es el que eligió quien hizo la lista. `contrib/sources.py` compara los dos para los canales que aceclient ya ha resuelto (los de `/var/lib/aceclient/transports`), lista por lista, y cuenta de qué emisor salen los canales de cada una. Lee de la entrada el log, del que saca la dirección del emisor de cada canal:

```bash
sudo journalctl -u aceclient --no-pager -o cat \
  | sudo -u aceclient /opt/aceclient/.venv/bin/python /opt/aceclient/contrib/sources.py
```

Si además tienes un listado de tus listas (líneas `<content id>  <nombre>` bajo cabeceras `<lista>: …`), pásalo antes del log por la misma entrada y la salida va lista por lista, con cuántos canales de cada una salen de cada emisor.

Sin listado agrupa los canales por la clave con la que firma su emisor. Cada stream tiene la suya, así que dos canales con la misma clave son el mismo stream publicado otra vez con otro content id.

## Reparto de piezas

Como el motor oficial (los nombres de sus métodos en `live.so`, y el descargador de torrents de Ace, que sí se puede leer, siguen este esquema):

- se piden las piezas de los próximos `stream.start_behind` + 2 segundos (cuántas piezas son sale del ritmo medido del emisor), de la más antigua a la más nueva: al abrir el canal todo el colchón se puede pedir desde el primer momento, así que se descarga a toda velocidad hasta llenarlo, pero cada peer solo tiene pedido lo que entrega en 2 s (abajo) y la salida empieza en cuanto está la primera pieza (tras esperar, como mucho 3 s, a medir el ritmo del emisor); el colchón se llena detrás;
- cada pieza se pide a un solo peer: al que, por lo rápido que ha entregado en los últimos 5 s, la tendría antes;
- cada peer tiene pedidas tantas piezas, y tantos trozos de 16 KB a la vez, como entrega en 2 s (basta con cubrir lo que tarda en volver una petición, y más solo deja piezas atascadas en un peer que se vuelve lento), y al menos una pieza y dos trozos. Lo que un peer tiene pendiente de mandarnos también retrasa sus avisos de piezas nuevas (HAVE, MYINFO), que van detrás por la misma conexión; con un peer lento y muchas peticiones, el directo parecería parado aunque no lo esté: un peer nuevo, del que no se sabe nada, se toma por tan rápido como el del medio, para que pueda demostrar lo que hace;
- la pieza que toca reproducir se pide también a otro peer (lo que falte de ella, el primero en su cola), y al que llegue después se le cancela, cuando lleva más de medio segundo y lo que le queda tardaría el doble en su peer que en el mejor de los otros, o cuando ya tarda el doble de lo que ese peer suele tardar: es relativo, así que a un peer lento no se le espera solo por ser lento, y a uno rápido no se le quita la pieza por una décima;
- a un peer que tarda (se le acaban sus 10 s, o se le adelanta otro) le sube un contador; si llega a 10 seguidas y hay otros peers con piezas, se le cuelga. Nunca al emisor.

Un peer rápido que deja de entregar ve bajar su velocidad medida y recibe menos.

Una pieza cuya firma no cuadra se tira y se vuelve a pedir, ya entera y a un solo peer. Sus trozos (16 KB cada uno: 64 en una pieza de 1 MB, 4 en una de 64 KB) pueden venir de varios peers, y la firma solo dice que el conjunto está mal, no qué trozo. Si todos los trozos eran de un mismo peer, no hay duda: fue él, y no se le vuelve a pedir esa pieza. Si venían de varios, la copia mala se guarda hasta que llega una buena, y entonces los trozos que no coinciden dicen exactamente quién los mandó, sin suponer nada. Como cada nuevo intento es de un solo peer, o sale buena o señala a ese peer, así que la misma mezcla no se repite y cada intento descarta a uno. La primera pieza mala demostrada es solo un aviso (`… sent bad data in piece …`); a un peer con una segunda, se le cuelga y no se le vuelve a llamar ni a aceptar en 10 min, sea quien sea. Si la pieza se salta sin llegar a saberse quién fue, no se culpa a nadie. (BitTornado, el descargador de torrents que lleva dentro el engine, cuyo código se puede leer, también cuelga en la segunda pieza mala, pero culpando a todos los que participaron; el del directo no se ha podido leer con seguridad.)


## Simulación del reparto

`contrib/simulate.py` prueba el planificador contra peers y emisores estocásticos: velocidades que alternan entre buena y congestionada (cadena de Markov de dos estados), latencia, choke y unchoke en tiempos exponenciales, peers que dicen tener piezas y no las mandan, y pausas del emisor tras las que manda de golpe lo retenido. Lo que decide es el código real de aceclient (`Peer` y `Swarm`) sobre un reloj simulado. Para cada escenario y cada variante de ajustes da el tiempo hasta empezar a reproducir, los parones por hora, los segundos parados, los bytes duplicados y los peers colgados:

```bash
uv run python contrib/simulate.py --runs 12 --minutes 10
uv run python contrib/simulate.py --only pauses --variants default "backlog 4 (old)"
```

Con las pausas del emisor no hay ajuste del reparto que ayude: solo el colchón. Con pausas de media $d$ segundos y un colchón de $B$, cada pausa para la imagen con probabilidad $e^{-B/d}$, y después de un parón el colchón crece hasta lo que duró la pausa. La simulación coincide con ese modelo.

## Repeticiones y línea temporal

`timeline.py` sigue las marcas de decodificación (DTS) del primer PID de vídeo: los fotogramas salen en orden de decodificación, así que sus DTS solo saltan si el propio stream da un salto (los PTS retroceden a cada rato por el reordenado de fotogramas B).

Las marcas solas no bastan para identificar una repetición (un emisor que reinicia su reloj vuelve a pasar por marcas ya enviadas con vídeo nuevo), ni el inicio de un fotograma (un codificador que arranca dos veces empieza cada fotograma clave con las mismas cabeceras). Por eso, cada fotograma completo que sale se recuerda por el SHA-1 de su flujo elemental de vídeo (ES), independiente de las cabeceras TS/PES y los contadores de continuidad, durante los últimos 60 s de stream. Un hash que vuelve a aparecer en flujo normal (fundidos a negro, cartelas estáticas) se marca como ambiguo para que nunca pueda iniciar una repetición.

La detección se activa ante cualquier discontinuidad de DTS (retroceso o salto adelante `> 0,5 s`), justo detrás de un fotograma cortado (el que acaba en relleno `0xFF` hasta el final de su paquete: 7 de 87.000 fotogramas grabados, y detrás de 5 venía una repetición, dos de ellas sin salto de DTS) o, mientras hay un retroceso previo abierto (`BackCut`), al llegar a fotogramas que salieron antes de él (los que salieron después no cuentan: en una grabación, dos fotogramas nuevos eran iguales a otros de 6 s antes), y exige dos fotogramas distintos, consecutivos y no ambiguos que coincidan en orden con un desplazamiento de reloj coherente (`SHIFT_TOL = 125 ms`), reteniendo el primero si cae en el borde de una pieza. Eso unifica en una sola vía tanto las copias exactas de MPEG-TS (`shift == 0`, que son un subconjunto) como las repeticiones remultiplexadas con otro reloj (`shift != 0`).

- **Empalme al byte (`shift == 0`):** en una copia exacta, el emisor suele reenviar el trozo hasta el mismo byte donde se cortó (a menudo a mitad de fotograma o de paquete) y seguir desde ahí. aceclient busca en la repetición los últimos 752 bytes (`TAIL = 4 × 188`) enviados antes del corte y continúa justo detrás, de modo que el fotograma partido sale entero y sin discontinuidad. En canales con relleno (todo `0xFF`) esos bytes aparecen también en otros fotogramas: solo valen si el siguiente fotograma que empieza tras ellos no se había enviado ya. Si la copia acaba antes del corte (medido en grabaciones del 12 de diciembre: 0,2 s antes), `TAIL` no aparece y se sale en el primer fotograma nuevo.
- **Empalme por fotograma (`shift != 0`):** al cambiar el reloj y los contadores de continuidad, `TAIL` no reaparece; se descartan los fotogramas cuyos hashes siguen en memoria (tolerando frames ambiguos mientras el DTS siga antes del final esperado `cut_dts + shift`) y se reanuda en el primer fotograma nuevo.
- **Preludio (`BackCut`):** si el canal se abrió dentro del trozo que el emisor reenvía, las marcas retroceden primero a fotogramas no vistos (que pasan tal cual) y guardan el punto de corte (`peak_dts`, `cut_end`). Al alcanzar dos fotogramas ya enviados antes de ese corte, la repetición empieza ahí y termina en el último fotograma clave anterior al corte (el que lleva `random_access_indicator`), no en el corte: el reproductor viene de decodificar el preludio, y lo que sigue al corte depende de fotogramas que ya no tiene (de 17 a 24 imágenes rotas en tres grabaciones). A cambio se ve dos veces, como mucho, lo que hay entre dos fotogramas clave. Si el emisor usa GOP abierto, los fotogramas B que siguen a ese fotograma clave y se muestran antes que él sí salen rotos (7 en una grabación). Si pasan 60 s sin coincidencia, `BackCut` expira y `peak` vuelve al reloj actual.
- **Se descarga entera:** las piezas de la repetición se piden y se sirven a otros peers como cualquier otra, y lo que se descarta son sus fotogramas, uno a uno, hasta el primero que no había salido. Saltar las piezas ahorraría unos 10 MB y, casi siempre, nada de tiempo: en 134 repeticiones de 9 canales la copia llegaba en alrededor de 1 s, antes que la pieza que la seguía en la mitad de los casos y 1,6 s después o menos en el 90 %; el emisor la conservaba 17 s o más, salvo en una sesión que iba muy por detrás del directo. A cambio habría que adivinar dónde acaba, y adivinar mal es tirar vídeo nuevo (visto en una grabación: el reloj del emisor volvió a empezar justo tras la copia).
- **Marcas de discontinuidad (`ts.Marker`):** donde la salida no continúa byte a byte lo anterior (piezas que faltan, una repetición sin `TAIL`, o un salto propio de las marcas), pone `discontinuity_indicator` en el primer paquete de cada PID tras el corte —en su campo de adaptación si ya tiene banderas, o en un paquete vacío de adaptación justo delante con el contador de continuidad encadenado—. Qué hace cada reproductor con ella no está medido.

## Claves de MYINFO

Los nombres salen del propio motor oficial: en el laboratorio, un aceclient mandó un valor distinto en cada clave (`a`=1000 … `u`=1020) a un cliente oficial, y un hilo dentro de ese cliente llamó a los métodos `get_*` de su objeto de conexión (`live.ConnecterConnection`) para ver cuál devolvía cada valor. El comportamiento se midió aparte, con el emisor y el cliente oficiales frente a la API de estadísticas del cliente.

| Clave | Método del motor | Emisor | Cliente/repetidor | Qué se ha visto |
|---|---|---|---|---|
| `a` | `get_external_accessible` | 1 | 1 | Se puede conectar con él desde fuera |
| `b` | `get_external_down_rate` | 0 | varía | Bajada en bytes/s (= `speed_down` ×1000 de la API) |
| `c` | `get_external_up_rate` | varía | varía | Subida en bytes/s (= `speed_up` ×1000) |
| `d` | `get_external_max_up_rate` | 0 | varía | Subida máxima |
| `e` | `get_external_max_session_up_rate` | máx. de `c` | máx. de `c` | Subida máxima de la sesión |
| `f` | `get_external_upload_rating` | 0 | 1 → 0 | Valoración de su capacidad de subida |
| `g` | `get_remote_position` | = directo | pieza de arranque | Posición de reproducción que anuncia. **Los peers solo nos anuncian (HAVE) piezas dentro de su ventana (`h`) desde esta posición**: si queda más de `h` piezas por detrás, dejan de anunciarnos piezas nuevas (comprobado: 780 por detrás va bien, 870 no) |
| `h` | `get_remote_live_window_size` | 823 | ~110, +1/s | Tamaño de su ventana del directo, en piezas. En el emisor, 900 s (su `--timeshift` por defecto) al bitrate declarado: 900 × 60000 / 65536 = 823. **No es lo que guarda**: un emisor real con piezas de 1 MB decía `h` = 774, pero solo ofrecía las últimas 99 (`i` = `j` − 98, su BITFIELD) y mandaba LOST de las que quedaban unas 100 por detrás: unos 100 s de vídeo |
| `i` / `j` | `get_external_min_piece` / `…max_piece` | | | Pieza más antigua / más nueva que ofrece |
| `k` | `get_distance_from_source` | -1 | 0 conectado al emisor | Saltos hasta el emisor |
| `l` | `get_ping_from_source` | -1 | 11-43 s → ~1 s | "Ping" hasta el emisor, en ms (no es la antigüedad de las piezas, que llegan ~10 ms después de terminarse) |
| `m` | `get_time_from_source` | -1 | -1 | Tiempo hasta el emisor |
| `n` | `get_remote_peer_type` | 0 | 0 → 1 | Tipo de peer |
| `o` | `get_remote_dedicated_download_rate` | 0 | 0 | Bajada "dedicada" |
| `p` | `get_remote_channel_download_rate` | varía | varía | Bajada del canal; cambia cada 10-20 s (va con los PING) |
| `q` | (sin método) | 1 | 1 | 0 en un solo mensaje cada 10 s |
| `r` | `get_lsp` | = `j` | `j` o `j+1` | Última pieza del emisor (*last source piece*) que conoce |
| `s` | `get_download_window_end` | = `j` | | Fin de su ventana de descarga |
| `t` | `get_external_manifest_access_mode` | -1 | -1 | Modo de acceso al manifiesto (HLS) |
| `u` | (sin método) | 1 | no está | Estado del nodo. Lo mandan el emisor y los nodos de soporte de Ace, así que no sirve para reconocer al emisor: eso lo dice `nt` del EXTEND |

Hasta la versión de octubre de 2026, aceclient mandaba en `g` la pieza por la que empezó, como parece hacer el cliente oficial, y nunca la actualizaba. Tras reproducir `h` piezas (823: unos 7 min en un canal de 0,5 s por pieza, 15 min en uno de 1 s), los peers dejaban de anunciarnos piezas y el canal se paraba para siempre. Reproducido en el laboratorio sin forzar nada: se atascó justo 823 piezas después de empezar. Ahora `g` es la pieza que toca reproducir. `q` y `u` no los lee ningún método: con `q=0` o `u=1` no cambia nada en el motor (ni su `node_type`, que sale de otro sitio).

Tras el primer mensaje solo van las claves que cambian; `k`, `n`, `o`, `p` y `q` llegan además en uno corto al conectar. aceclient manda el suyo con sus valores reales (`a` según si escucha en el puerto reenviado, `g` la pieza que toca reproducir, `k` según sus peers, `c`/`d`/`e` lo que sube, `r` la pieza más nueva que conoce, `s` la más lejana que pide), y los mismos en las estadísticas del handshake (EXTEND `mi`, que usa estos mismos nombres), y usa `r` para saber si un peer conoce piezas más nuevas que las que nos ha anunciado.
