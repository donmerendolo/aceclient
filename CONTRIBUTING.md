# Contribuir

- **Un fallo**: [ábrelo](https://github.com/donmerendolo/aceclient/issues/new?template=bug.yml) con `aceclient --version` y el log con `-vv`.
- **Una idea o una pregunta**: también en un [issue](https://github.com/donmerendolo/aceclient/issues/new/choose).
- **Un fallo de seguridad**: en privado, como dice [`SECURITY.md`](SECURITY.md).
- **Código**: las pull requests son bienvenidas. Si el cambio es grande, abre antes un issue para hablarlo. Antes de mandarla, pasa los tests de abajo, añade un test si cambia lo que hace aceclient, y si es algo que se nota al usarlo, añade una línea en [`CHANGELOG.md`](CHANGELOG.md) y cambia la página de `docs/` que trate el tema. Todo tiene que seguir funcionando en Linux, macOS y Windows: el CI lo prueba en los tres. Al contribuir aceptas que tu código se publique bajo la [AGPL-3.0-or-later](LICENSE).

## Desarrollo

```bash
uv run ruff check && uv run ruff format --check
uv run pytest
```

Los tests (`tests/`, uno por módulo: `test_swarm.py` prueba `swarm.py`, y así) cubren lo que parsea datos de fuera (mensajes de peers, respuestas de `gettorrent`, URLs, el `id=` del servidor, las listas, el MPEG-TS), el planificador y el ritmo, la reproducción (arranque, saltos, resincronización, cambio de numeración), el diagnóstico de parones, MYINFO, la subida, el reenvío de puertos, `/status` y `/stats` y los estados de la máquina (`Swarm.phase`). Se ejecutan con `uv run pytest`.

Los tests `test_fuzz_*` (con [Hypothesis](https://hypothesis.readthedocs.io/)) dan a cada parser de datos de fuera entradas inventadas: ruido, bencode válido de cualquier forma, casi válido o MPEG-TS desordenado. Comprueban que nada cuelga ni tarda, y que lo malformado acaba en el error que su llamador espera (casi siempre `ValueError`). En cada ejecución prueban 200 entradas por test. Para una pasada larga, de unas 200 000 por test (alrededor de una hora):

```bash
uv run pytest -k fuzz --hypothesis-profile=long
```

Un fallo sale con la entrada mínima que lo provoca; ponla en un test normal junto con el arreglo. Hypothesis guarda las entradas que fallaron en `.hypothesis/` y las prueba primero la próxima vez.

El laboratorio (`lab/`) prueba el conjunto contra el engine oficial, todo en `127.0.0.1`: emite un vídeo de prueba, aceclient lo reproduce y se compara byte a byte (también con el emisor congelado a mitad, con un cliente oficial que solo puede recibirlo a través de aceclient, con el emisor lleno y con un emisor que repite trozos). `lab/run.sh` lo descarga, comprueba su SHA-256 y lo ejecuta con un Python 3.10 que pone uv; los escenarios corren a la vez y tarda unos 3 minutos. Ejecuta el engine oficial, así que hazlo en una máquina de pruebas. Detalles en [`lab/README.md`](lab/README.md).

Código en `src/aceclient/`:

| módulo | qué hace |
|---|---|
| `cli.py` | argumentos, `--check`, salida a stdout/fichero |
| `config.py` | ajustes por defecto, `-c config.toml` y su recarga en caliente |
| `server.py` | servidor HTTP compatible con el engine |
| `channel.py` | un canal abierto y el reparto del stream a sus clientes |
| `swarm.py` | descarga de un stream: coordina las piezas siguientes, saltos y resincronización, lo que contamos de nosotros a los peers (MYINFO), líneas de estado y cuándo darlo por muerto |
| `schedule.py` | qué pieza pedir a qué peer, perseguir las que llegan tarde, montar piezas con sus trozos |
| `stall.py` | parones: detectarlos, decir de quién es la culpa |
| `pace.py` | el ritmo real del emisor, por la hora a la que hizo cada pieza |
| `stats.py` | estadísticas que se conservan (`stats.json`), globales y por infohash, los picos históricos de subida y bajada, y el pico de subida de los últimos 7 días |
| `upload.py` | subida: piezas guardadas para dar, quién recibe (choker) y límite de velocidad |
| `connections.py` | peers: trackers, conectar, aceptar entrantes, reintentos y los buenos de otras veces |
| `peer.py` | conexión TCP con un peer y su máquina de estados |
| `wire.py` | constantes del protocolo wire y decodificadores puros de mensajes (HAVE, BITFIELD, MYINFO, EXTEND, PEERS, BROADCAST_V2) |
| `trackers.py` | anuncios HTTP y UDP (BEP 15) |
| `listen.py` | port forwarding por NAT-PMP y peers entrantes |
| `transport.py` | ficheros `.acelive` y resolución de content ids |
| `index.py` | índice de canales vivos de Ace |
| `playlist.py` | listas M3U filtradas a los canales vivos |
| `resolver.py` | resolución de los content ids de las listas, compartida entre todas: caché, pausas y transportes en segundo plano |
| `status.py` | los datos de `/status` (los eventos y datos en vivo de cada canal) y de `/stats` |
| `web/` | las páginas `/status` y `/stats`: lo que comparten (`shell.html`, `base.css`, `base.js`), lo de cada una (`status.*`, `stats.*`) y `render()`, que lo junta en un solo HTML |
| `collect.py` | almacén SQLite y hooks pasivos de `[collect]`: índice, listas, trackers, PEX, canales abiertos, parones, ritmo y resoluciones |
| `probe.py` | tareas de fondo de `[collect]` (sondas periódicas y *scrapes*) y `ProbeSwarm`: abre cada canal como un espectador pidiendo una sola pieza y guarda el veredicto |
| `record.py` | grabar un canal para depurar (`log.record`): mensajes, piezas, salida y log |
| `about.py` | la versión y el commit del que sale el código: un fichero `COMMIT` que escribe el workflow de release, o el `.git` de la copia desde la que corre |
| `writer.py` | el hilo que escribe en disco por el bucle principal, en orden y con límite (lo usan `collect.py` y `record.py`) |
| `ts.py` | primitivas MPEG-TS: sincronización, PAT/PMT, primer fotograma clave (`KeyframeFinder`), PES/PTS y marcas de discontinuidad (`Marker`) |
| `timeline.py` | línea temporal del stream (`Timeline`): detección y recorte de repeticiones del emisor (copia exacta y remultiplexadas), saltos y sincronía A/V |
| `net.py` | dirección de salida (`vpn.source`), HTTP/UDP para trackers, resolución e índice, y las direcciones como texto (`hostport`, `addr_of`) |
| `bencode.py` | bencode |

### Cómo encaja

**Quién crea a quién.** `cli.py` arranca las tareas de fondo (el puerto de escucha, el repaso de las listas, los ficheros de transporte, `[collect]`) y el servidor HTTP. Por cada content id que se pide, `Server` abre un `Channel`, uno solo aunque lo vean varios. El `Channel` tiene su salida (`Output`, con su `Timeline`) y un `Swarm`. El `Swarm` crea sus piezas: `Connections` (los peers), `Pieces` (qué pedir a quién), `Uploads` (la subida), `Pace` (el ritmo del emisor) y `Stalls` (los parones). `Connections` crea un `Peer` por cada conexión.

**El estado compartido.** `connected` (dirección → `Peer`) es un solo diccionario que ven todas las piezas del `Swarm`. Solo lo cambia `Connections`, al conectar y al desconectar; el resto lo lee. De cada peer:
- `have` (las piezas que dice tener) lo llena el `Peer` con sus mensajes, y `Pieces` lo recorta.
- `pending` (lo que le hemos pedido) lo cambian `Peer.request` y `Peer.forget`: casi siempre desde `Pieces`, y desde el propio `Peer` cuando el otro deja de atendernos (CHOKE).

**Qué corre y quién lo cierra.**
- **`Swarm.run`:** un bucle que da una vuelta por segundo: marca peers, planifica, reparte la subida y decide si el canal ha muerto. Además se planifica en cuanto un mensaje lo pide (una pieza completa, un HAVE…).
- **`Connections`:** lanza la tarea de los trackers y una tarea por peer. Las cancela todas cuando termina el `Swarm`.
- **Cada `Peer`:** lee sus mensajes, y mientras dura tiene tres tareas más (keepalive, MYINFO y subida), que cancela al cerrarse.
- **El servidor:** cada espectador es una conexión con tres tareas (enviar el vídeo, notar que colgó, notar que su sesión se paró), y la primera que termina cancela las otras. Cuando se va el último, `Server.close_if_idle` cancela el `Swarm` pasados `server.idle_close` segundos.
- **Escrituras a disco** (`[collect]`, grabaciones, ficheros de estado): van por sus propios hilos (`writer.py`), nunca por el bucle principal.

**El camino de una pieza.**
1. Llega un mensaje PIECE: `Peer.on_message` → `Pieces.got_chunk`.
2. Con todos sus trozos, se comprueba la firma. Si es buena, la pieza se guarda en `Pieces.done`, y `Swarm.got_piece` se la pasa a la subida, al ritmo y a la grabación.
3. `Swarm.schedule` saca en orden las piezas consecutivas que ya tiene: llama a `Output` con cada una.
4. `Output` las pasa por `Timeline`, que quita las repeticiones del emisor, y deja el resultado en la cola de cada espectador.
5. El servidor lo envía por HTTP.

Las imágenes de `/status` del principio de los READMEs (`docs/img/status-*.png`, en español e inglés, tema claro y oscuro) salen de la página real (`src/aceclient/web/`) con datos inventados (`docs/img/status.json`). Si cambias la página, vuelve a generarlas:

```bash
uv run --with playwright==1.63.0 playwright install chromium   # solo la primera vez
uv run scripts/status_image.py
```

Lo que falta por hacer está en la [hoja de ruta](README.md#hoja-de-ruta).

## Publicar una versión

`CHANGELOG.md` decide qué se publica y cuándo. Para publicar la versión `X.Y.Z`:

1. En `CHANGELOG.md`, cambia `## [Unreleased]` por `## [X.Y.Z] - AAAA-MM-DD` y deja encima un `## [Unreleased]` vacío.
2. `uv version X.Y.Z`, para que `pyproject.toml` diga lo mismo (los tests lo comprueban).
3. Haz commit y push a `main`.

Cuando el CI pasa en ese commit, el workflow `Release` construye el paquete, los binarios y la imagen, comprueba que cada uno arranca y sirve `/status`, y entonces publica: PyPI, el tag `vX.Y.Z` y la release de GitHub con los binarios y sus `SHA256SUMS`, y la imagen en `ghcr.io/donmerendolo/aceclient` (`:X.Y.Z` y `:latest`). Un push sin sección nueva no publica nada.

Si falla a medias, vuelve a lanzar el workflow: lo ya publicado no se repite. Lanzado a mano desde la pestaña Actions, construye y comprueba todo sin publicar nada: sirve para probarlo antes.
