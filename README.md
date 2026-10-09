# aceclient

Cliente Ace Stream mínimo, solo para **live**. Todo el código está en un solo módulo (`src/aceclient/__init__.py`) y su única dependencia es `cryptography`.

## Instalación

```bash
uv tool install git+https://github.com/donmerendolo/aceclient   # comando `aceclient` global
# o, desde un clon del repo:
uv run aceclient ...
```

## Uso

```bash
aceclient <content_id> | mpv -                     # a stdout
aceclient acestream://<content_id> --http 6878     # http://127.0.0.1:6878/
aceclient canal.acelive -o out.ts                  # .acelive local o URL
```

Opciones: `--peer HOST:PORT` añade peers a mano y `-v`/`-vv` activa el log.

En Windows PowerShell (anterior a 7.4) el `|` entre programas corrompe datos binarios. Usa `--http` o `cmd /c "... | mpv -"`.

### Modo servidor (compatible con el engine: Dispatcharr, IPTV, etc.)

```bash
aceclient --http 6878
# http://127.0.0.1:6878/ace/getstream?id=<content_id>
```

- Abre cada canal bajo demanda y lo comparte entre todos los que lo están viendo.
- Deja de descargarlo cuando lleva 30 s sin nadie viéndolo.
- El `200 OK` se manda con el primer vídeo. Si el canal muere antes (ningún peer contesta tras la primera ronda de trackers, ningún vídeo en los primeros 20 s, o 60 s sin vídeo una vez arrancado), responde `503`, y Dispatcharr puede pasar al siguiente stream.
- Por defecto solo escucha en `127.0.0.1`. Para que llegue desde otra máquina de la LAN o desde Docker (Dispatcharr), añade `--bind 0.0.0.0`.
- `--require-listed`: responde `503` al instante si el canal no está en el índice de canales vivos de Ace (ver abajo), sin esperar a los peers. Los canales no publicados en el buscador de Ace también se rechazan, así que conviene comprobar antes los tuyos con `--check`.

### Índice de canales vivos de Ace

`https://api.acestream.me/all?api_version=1&api_key=test_api_key` devuelve los canales publicados en el buscador de Ace que siguen vivos, cada uno con su infohash y un `availability` entre 0,75 y 1. Los canales muertos desaparecen del índice. Se descarga entero (cacheado 5 min), así que Ace no sabe qué canal vas a ver.

```bash
aceclient --check <content_id> [<content_id> ...]   # LISTED availability=0.98 / NOT LISTED
```

## Protocolo (engine 3.2.11)

Lo he sacado instrumentando el engine oficial (`live.so`, `Transport.so`, `CoreApp.so`, que son Cython con las cadenas ofuscadas) y validado contra él en local: un nodo emisor oficial (`--stream-source-node`), un cliente oficial y este cliente.

### content_id → transport file

- `content_id`: id publicado del canal; la respuesta de `gettorrent` se da por buena si su firma (`sig`) y el nonce `r` cuadran, o si el fichero hashea al id.
- `GET http://s{1,2,3}.torrentstream.{info,net,org}/gettorrent?_n=3.2.11&_p=linux&_r=<rand>&_v=3021100&pid=<content_id>&_s=<firma>`
  - `_s = sha1("k=v#k=v#..." (claves ordenadas) + REQUEST_SECRET)`.
- Respuesta: `<response sig=".." r="<_r>"><torrent>base64(acelive)</torrent><checksum>content_id</checksum></response>`
  - `sig = sha1(xml_sin_el_atributo_sig + RESPONSE_SECRET)`.

### Transport file (`.acelive`)

- `b"AceStreamTransport\x00\x02"` seguido de `AES-128-CBC(bencode(dict))` con clave e IV fijos (están en el código) y padding PKCS#7.
- Claves: `name, authmethod (RSA), pubkey (DER), piece_length, chunk_length, bitrate, trackers, ...`
- `infohash = sha1(bencode([[k, v], ...]))` sobre `name, authmethod, pubkey, piece_length, chunk_length, bitrate` y, si están presentes, `premium, commerce, provider_key, sharing, private, license`, en ese orden. Los trackers no entran en el hash.

### Trackers

Son trackers BitTorrent normales (HTTP compact o UDP BEP 15) y se consultan con el infohash de arriba.

### Wire protocol

- Handshake: `\x11AceStreamProtocol` + 8 bytes a cero + infohash + peer_id (`R30------` + 11 caracteres).
- Mensajes: `<u32 len><u8 id><payload>`.

| id | mensaje | payload |
|---|---|---|
| 0x14 | EXTEND | `\x00` + bencode(dict) firmado (ver abajo). **Obligatorio**: sin él el peer cierra la conexión |
| 0x02 | INTERESTED | — |
| 0x00 / 0x01 | CHOKE / UNCHOKE | — |
| 0x05 | BITFIELD | `u64 primera_pieza, u32 n, bits (MSB primero)` |
| 0x04 | HAVE | `u64 pieza` |
| 0x06 | REQUEST | `u64 pieza, u16 chunk` |
| 0x07 | PIECE | `u64 pieza, f64 timestamp, u16 chunk, datos` |
| 0x22 / 0x23 | PING / PONG | `u32 seq, u32 n`; el PONG repite esos 8 bytes y añade `n` bytes de relleno (medida de ancho de banda) |
| 0x0b, 0x0c, 0x24 | MYINFO, PEERS, BROADCAST_V2 | se ignoran |

- Firma del EXTEND: el dict incluye `node_id` (clave pública Ed25519) y `signature`. Primero se pone `signature = 64 bytes a cero` y se hace el bencode. La firma es `ed25519(sha256(bencode))`, y se sustituye en el bencode en el lugar del placeholder. Con `{m, v, pv}` más la firma basta.
- Pieza = `piece_length` bytes, que son `contenido TS (piece_length - 96)` + firma RSA-768 PKCS#1 v1.5 de `sha1(contenido)`. Concatenando los contenidos en orden sale el MPEG-TS continuo; la salida arranca en el primer paquete TS alineado.

## Límites

- Sin DHT, sin PEX, sin transports HLS/DASH ni VOD. Tampoco sube datos a otros peers.
- No escucha conexiones entrantes. Muchos peers están detrás de NAT (dan timeout), así que en canales con pocos peers puede no encontrar a nadie que tenga vídeo aunque lo haya.
- Validado en local contra el engine oficial 3.2.11 y probado en la red real con canales que funcionan.

## Desarrollo

```bash
uv run ruff check && uv run ruff format --check
```

## Ideas pendientes

- `--listen PUERTO` (opcional, con port forwarding manual de un solo puerto TCP hacia la VM, sin UPnP): dejaría que los peers detrás de NAT se conecten a nosotros. Probablemente ayude en canales pequeños. La superficie expuesta sería solo el protocolo de peers (mensajes limitados a 2 MB, sin deserializar objetos ni tocar ficheros).
- PEX: aprovechar el mensaje `PEERS` (0x0c) para descubrir más peers. Hace falta descifrar su formato binario.
- MYINFO: los peers mandan uno por segundo y el cliente oficial también. No sé qué significan sus campos, así que no lo envío.
