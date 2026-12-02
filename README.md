# aceclient

Cliente Ace Stream mínimo, solo para **live**. Su única dependencia es `cryptography`.

## Instalación

```bash
uv tool install git+https://github.com/donmerendolo/aceclient   # comando `aceclient` global
# o, desde un clon del repo:
uv run aceclient ...
```

## Uso

```bash
aceclient <content_id>                             # lo abre en mpv, vlc o ffplay
aceclient <content_id> --player "vlc --fullscreen -"
aceclient <content_id> | mpv -                     # a stdout
aceclient acestream://<content_id> --http 6878     # http://127.0.0.1:6878/
aceclient canal.acelive -o out.ts                  # .acelive local o URL
```

Desde la terminal, sin `-o` ni `|`, abre el primero que encuentre de `mpv`, `vlc` y `ffplay` y le pasa el stream por su entrada; al cerrarlo, aceclient termina. `--player`, o `player` en `[stream]` del `config.toml`, elige otro (tiene que leer el stream de su entrada, normalmente con `-`). Con `|` o `-o` escribe el MPEG-TS ahí; `-o -` lo saca por stdout aunque sea la terminal.

Opciones: `--peer HOST:PORT` añade peers a mano, `-v`/`-vv` activa el log y `-c config.toml` carga la configuración (ver abajo).

En Windows PowerShell (anterior a 7.4) el `|` entre programas corrompe datos binarios. Sin `|` no hay problema: aceclient abre el reproductor él mismo. Si no está en el `PATH`, ponlo en el `config.toml`, donde las comillas no dan guerra: `player = '"C:\Program Files\mpv\mpv.exe" -'`.

### Modo servidor (compatible con el engine: Dispatcharr, IPTV, etc.)

```bash
aceclient --http 6878
# http://127.0.0.1:6878/ace/getstream?id=<content_id>
```

- Abre cada canal bajo demanda y lo comparte entre todos los que lo están viendo.
- Deja de descargarlo cuando lleva 30 s sin nadie viéndolo (`server.idle_close`). Subirlo (por ejemplo a 300) hace que volver a un canal visto hace poco sea instantáneo, a cambio de seguir descargándolo mientras.
- Para arrancar rápido:
  - cada espectador empieza en la PAT justo antes de un fotograma clave de vídeo (H.264, HEVC o MPEG-2, según la PMT), así que el reproductor pinta imagen en cuanto recibe datos, sin descartar nada hasta el siguiente fotograma clave. Si en 2 s no aparece ninguno, empieza en el primer paquete TS, como antes;
  - el fichero del canal (`.acelive`) de cada content id se guarda tras resolverlo, en `transports/` del directorio de estado (`/var/lib/aceclient` con el servicio de systemd), y no se vuelve a pedir a `torrentstream`. Las listas lo guardan al filtrarse, así que abrir un canal de ellas ya no lo pide nunca;
  - los peers a los que nos conectamos y nos dieron datos se guardan por canal (`peers.json`, los 8 mejores) y al volver a abrirlo se prueban desde el primer segundo, a la vez que los trackers.
- El `200 OK` se manda con el primer vídeo. Si el canal muere antes (ningún peer contesta tras la primera ronda de trackers, ningún vídeo en los primeros 20 s (`stream.start_deadline`), o 60 s sin vídeo una vez arrancado (`stream.dead_after`)), responde `503`, y Dispatcharr puede pasar al siguiente stream.
- Por defecto solo escucha en `127.0.0.1`. Para que llegue desde otra máquina de la LAN o desde Docker (Dispatcharr), añade `--bind 0.0.0.0`.
- Solo acepta content ids (40 hex, con o sin `acestream://`); cualquier otra cosa en `id=` recibe `400`. Así nadie que llegue al servidor puede hacerle abrir URLs o ficheros locales. Para un `.acelive` o una URL, arráncalo con él como canal fijo (`aceclient canal.acelive --http 6878`).
- `--require-listed`: responde `503` al instante si el canal no está en el índice de canales vivos de Ace (ver abajo), sin esperar a los peers. Los canales no publicados en el buscador de Ace también se rechazan, así que conviene comprobar antes los tuyos con `--check`.

### Índice de canales vivos de Ace

`https://api.acestream.me/all?api_version=1&api_key=test_api_key` devuelve los canales publicados en el buscador de Ace que siguen vivos, cada uno con su infohash y un `availability` entre 0,75 y 1. Los canales muertos desaparecen del índice. Se descarga entero, así que Ace no sabe qué canal vas a ver. Se descarga al abrir un canal, a la vez que su transport file, y se reutiliza 5 min (`index.ttl`). Al abrir cada canal, el log muestra lo que dice el índice sobre él: `availability`, hace cuánto se actualizó, y, si el índice los trae, `bitrate`, categorías, país e idioma. El `bitrate` del índice es el que declara el canal, que puede no coincidir con el real. Si falla la descarga, se sigue usando la copia anterior y no se reintenta hasta pasado 1 min (`index.retry_after`).

```bash
aceclient --check <content_id> [<content_id> ...]   # lo mismo que sale en el log al abrir cada canal
```

### Listas con solo los canales vivos (para Dispatcharr)

aceclient puede servir tu lista M3U de canales Ace filtrada: solo con los que están en el índice de canales vivos de Ace en ese momento. Así Dispatcharr solo ve streams que funcionan, en vez de probarlos uno a uno.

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

- El índice de Ace se descarga una sola vez para todas las listas (y los canales que se abren), como mucho cada 5 min (`index.ttl`). Las listas se vuelven a filtrar solas cada 10 min.
- Cada content id se resuelve una sola vez aunque esté en varias listas o se filtren varias a la vez, y nunca hay más de `playlists.workers` peticiones a la vez en total. Si los servidores de resolución no responden, se deja de intentar durante 60 s (el doble tras cada fallo seguido, hasta 15 min; ver abajo) en vez de esperar sus timeouts id por id; esos ids se reintentan en la siguiente pasada.
- Además, en segundo plano se descarga el fichero de transporte de cada id de las listas, no solo de los canales que se abren (`/var/lib/aceclient/transports`, lo que lee `contrib/sources.py`). Va de uno en uno, cada `playlists.transport_every` s (2). Si fallan los servidores, no se les pide nada (ni para las listas ni para estos ficheros) durante `playlists.outage_backoff` (60 s), el doble tras cada fallo seguido, hasta `playlists.outage_max_wait` (900 s); cuando vuelven a responder, la espera empieza de nuevo. Si un servidor contesta 429/503 con `Retry-After`, se espera lo que pide, y esa pausa vale también para la resolución de las listas. Se desactiva con `playlists.keep_transports = false`. Las listas se repasan cada `playlists.refresh_every` s (600).
- Con `[playlists] filter = false` se sirven tal cual, con los canales inactivos incluidos, sin consultar el índice ni resolver ids. Se puede cambiar en caliente.
- Cada entrada se identifica por su content id (`acestream://<id>`, `...getstream?id=<id>` o `content_id=<id>`) o por su infohash (`infohash=<infohash>`).
- El índice solo trae infohashes, así que cada content id se resuelve una vez a su infohash (la misma petición que al abrir el canal). No hay forma de evitarlo: los dos son SHA-1 del transport file, así que uno no se puede sacar del otro sin el fichero, y la API pública de Ace no da content ids.
  - La primera vez cuesta una petición por id. Si un id no existe, cuesta dos: con dos servidores que no lo conocen basta, porque son espejos.
  - Después sale de la caché, porque un id siempre corresponde al mismo infohash.
  - Los ids que ningún servidor conoce, o que no son un directo, se quitan y se vuelven a preguntar a las 6 h (`playlists.unknown_retry`), luego a las 12 h, 24 h… hasta una vez por semana como mucho (`playlists.unknown_max_wait`).
  - Con el servicio de `contrib/` (`StateDirectory=aceclient`), los ids resueltos se guardan en `/var/lib/aceclient/infohashes.json`, y los desconocidos, con cuándo toca volver a preguntar, en `unknown.json` junto a él, así que un reinicio no vuelve a pedir ni unos ni otros. Otra ruta: `playlists.cache_file`.
- Las entradas que no son de Ace se dejan tal cual, igual que las líneas `#EXTINF` y demás directivas de cada entrada.
- Si no se puede descargar el índice, se sirve la lista entera sin filtrar en vez de una vacía.
- La lista original se descarga en cada petición, así que refleja sus cambios. Si está en internet, va por la VPN (si está configurada). Si está en la propia máquina o en la LAN, va directa, porque la VPN no llega ahí.
- Al arrancar, y luego cada 10 min, aceclient filtra todas las listas por su cuenta. Así los content ids ya están resueltos cuando Dispatcharr pide la lista, y responde al momento. En el log sale `playlist lista: N of M Ace channels live`.
- Con el servicio de `contrib/` (aislado de la LAN), una lista servida desde la propia VM ponla como `http://127.0.0.1:PUERTO/...` (localhost no está bloqueado). Si está en otra máquina de la LAN, añade esa IP a `IPAddressAllow`.

## Estado de los canales (`/status`)

Con el servidor HTTP activo, `http://<máquina>:<puerto>/status` muestra los canales abiertos y los últimos cerrados, y se actualiza solo cada `server.status_refresh` segundos (2). De cada canal enseña:

- estado (`starting`: aún ningún peer ha dicho qué piezas tiene; `buffering`: ya ha elegido dónde empezar, pero no ha salido vídeo; `playing`; `stalled`: parado; o `closed`), espectadores, segundos por detrás del directo, bajada y subida;
- ritmo real del emisor frente al declarado;
- un parón en curso, con su causa; y por qué terminó, si está cerrado;
- la edad del vídeo que sale (cuánto hace que el emisor hizo esa pieza) y, si no se reproduce, por qué;
- todos los peers conectados: cuál es el emisor, entrantes, choked, en diferido, velocidad, lo recibido y enviado, y la edad de lo que manda;
- sus últimas líneas del log (`server.status_events`, 200) en una caja con scroll, las nuevas abajo (sigue a las nuevas mientras estés al final; si subes a leer algo, se queda donde lo dejaste), de nivel info en adelante, aunque `log.level` sea `warning`. Solo las del canal: las tareas de cada canal llevan su marca, así que no se mezclan ni hay que separarlas por el texto.

Pulsando en la cabecera de un canal se pliega o despliega; un canal que lleva un rato cerrado o sin espectadores (`server.status_fold_after`, 60 s) se pliega solo, así que uno nuevo aparece abierto y uno que se cierra deja ver por qué durante ese rato, salvo que lo hayas plegado o desplegado tú (hasta que recargues). Los canales nuevos salen arriba. Recargar la página empieza limpio: los canales que ya estaban cerrados no salen (un botón al final los muestra) y lo plegado a mano se olvida. Pulsando el id de un canal (junto al estado) se copia el content id completo. El botón de arriba a la derecha (◐ sistema, ☀ claro, ☾ oscuro) cambia el tema y el navegador lo recuerda. Un peer que se va sigue en la lista, atenuado y en su sitio, con `left 12 s ago`, durante 30 s (`server.status_gone`): lo de debajo no salta en cada refresco y ves quién se fue. Las filas no cambian de orden; los peers nuevos se añaden al final. Si aceclient deja de responder, la página conserva lo último que mostró y lo avisa arriba. Mientras tengas texto seleccionado no se redibuja, para que puedas copiarlo. `/status.json` da lo mismo como datos. Se recuerdan los últimos `server.status_closed` canales cerrados (10). Muestra las IPs de los peers: si el servidor escucha en `0.0.0.0`, cualquiera de tu LAN puede verlas.

## Configuración

```bash
aceclient -c config.toml --http 6878
```

`config.example.toml` lista todas las opciones con sus valores por defecto: puertos, plazos (`start_deadline`, `dead_after`, `idle_close`...), límites de peers, trackers y peers extra, el índice de Ace, la VPN y el nivel de log. Todas son opcionales. Los flags de la línea de comandos mandan sobre el fichero.

El fichero se vuelve a leer cuando cambia (se mira cada segundo). Cada valor se aplica desde su siguiente uso (siguiente canal, siguiente ronda de trackers, siguiente petición...) sin reiniciar. La excepción son `server.port` y `server.bind`, que necesitan reinicio. Si el fichero nuevo tiene un error, se avisa en el log y se siguen usando los valores anteriores. Cada cambio aplicado se registra en el log (`config: stream.start_deadline = 15.0 (was 20.0)`).

## Todo por VPN (WireGuard)

Con `[vpn] source = "<IP local>"`, todo el tráfico de aceclient sale desde esa dirección: conexiones con peers, anuncios a trackers (HTTP y UDP), resolución de content ids (`torrentstream.*`) e índice de Ace. Tu IP de casa no aparece en ningún sitio. Si esa dirección no existe (la VPN está caída), todo falla en vez de salir por la conexión normal. Solo se aceptan URLs `http(s)`, también en redirecciones (urllib haría `ftp:` sin pasar por la VPN). La única excepción son las listas de `[playlists]` que estén en esta máquina o en la LAN, adonde la VPN no llega: esas se piden directamente. Las URLs que vienen de fuera (trackers del `.acelive`, redirecciones) nunca. El resto del sistema (y el servidor HTTP para Dispatcharr) no pasa por la VPN.

Para que lo que sale desde esa dirección vaya por el túnel y lo demás no, el túnel va con su propia tabla de rutas y una regla por dirección de origen. Con ProtonVPN, descarga una configuración WireGuard desde la web de Proton y déjala así en `/etc/wireguard/proton.conf`:

```ini
[Interface]
PrivateKey = ...
Address = 10.2.0.2/32
# sin la línea DNS: no queremos cambiar el DNS del sistema
Table = 51820
# marca los paquetes cifrados del propio túnel (para el firewall de aceclient)
FwMark = 51820
PostUp = ip rule add from 10.2.0.2 table 51820
PostUp = ip rule add to 10.2.0.1 table 51820
# `|| true`: si una regla ya no está, el túnel se apaga igualmente
PreDown = ip rule del from 10.2.0.2 table 51820 || true
PreDown = ip rule del to 10.2.0.1 table 51820 || true

[Peer]
PublicKey = ...
AllowedIPs = 0.0.0.0/0
Endpoint = ...
```

```bash
sudo apt install wireguard-tools
sudo systemctl enable --now wg-quick@proton
curl --interface 10.2.0.2 https://ifconfig.me   # IP de Proton
curl https://ifconfig.me                        # tu IP de siempre
```

Y en `config.toml`:

```toml
[vpn]
source = "10.2.0.2"
```

Notas:

- `Table = 51820` hace que `wg-quick` meta la ruta por defecto del túnel en esa tabla y no en la principal, así que el resto del sistema no pasa por la VPN.
- La regla `to 10.2.0.1` manda por el túnel lo que va a la pasarela de Proton aunque no salga desde 10.2.0.2: así el servicio de `contrib/` resuelve nombres con el DNS de Proton (`contrib/resolv.conf`) a través del túnel.
- `FwMark` marca los paquetes ya cifrados que WireGuard manda al servidor de la VPN. Hace falta para el firewall de `contrib/aceclient.nft`: WireGuard los envía con el usuario de quien metió los datos en el túnel, y sin la marca el firewall los tomaría por aceclient saliendo por tu conexión de casa y los tiraría.
- Si el primer `curl` no responde, mira `sysctl net.ipv4.conf.all.rp_filter`. Con `1` (estricto), el kernel puede descartar las respuestas que llegan por el túnel; con `2` (laxo) funciona.
- Sin el servicio de `contrib/`, las consultas DNS siguen usando el resolvedor del sistema, fuera del túnel. Con él, aceclient usa el DNS de Proton por el túnel.

## Peers entrantes por la VPN (port forwarding de ProtonVPN)

Casi todos los peers están detrás de NAT: no aceptan conexiones, y si nosotros tampoco las aceptamos, nunca llegamos a hablar con ellos. Con port forwarding, ellos pueden conectarse a nosotros. El puerto se abre en la IP de Proton, no en tu router ni en tu IP de casa.

Con `[vpn] port_forwarding = true`, aceclient:

- escucha en un puerto local de `vpn.source` y pide a la pasarela de la VPN (`vpn.gateway`, en Proton `10.2.0.1`) por NAT-PMP un puerto público reenviado a ese puerto local; lo renueva cada 45 s. (La guía de Proton pide el puerto interno 1, pero entonces Proton reenvía de verdad al puerto 1, donde no escucha nadie: hay que pedir el puerto donde se escucha);
- en ese puerto local atiende solo el protocolo de peers y solo para canales abiertos (mensajes de 2 MB como mucho, como mucho 64 conexiones a medio handshake y `peers.max_peers` por canal);
- anuncia el puerto público a los trackers, que lo apuntan con la IP de Proton porque los anuncios salen por la VPN.

Requisitos en Proton:

1. Un servidor con P2P (icono ⇆) y una configuración WireGuard generada con la opción **NAT-PMP (Port Forwarding)** activada. Al sustituir `/etc/wireguard/proton.conf`, mantén los cambios de la sección anterior (sin `DNS`, con `Table` y `PostUp`/`PreDown`) y reinicia con `sudo systemctl restart wg-quick@proton`.
2. En `config.toml`:

   ```toml
   [vpn]
   source = "10.2.0.2"
   port_forwarding = true
   gateway = "10.2.0.1"
   ```

En el log sale `listening for peers on 10.2.0.2:LOCAL` e `incoming peers reach us at IP_PROTON:PÚBLICO (forwarded to 10.2.0.2:LOCAL)`. Para comprobarlo desde fuera, conecta al puerto público (`Test-NetConnection IP_PROTON -Port PÚBLICO`); con `log.level = "info"` sale `incoming …: no handshake`. La línea de estado de cada canal (`-v`) dice cuántos peers han entrado así (`N incoming`). Si el servidor no da port forwarding, sale `port forwarding via 10.2.0.1 failed`, se reintenta cada 15 s, y mientras tanto todo funciona como sin él. Se puede activar y desactivar en caliente.

### Firewall y aislamiento

- **Usuario propio.** El servicio de `contrib/aceclient.service` corre como el usuario de sistema `aceclient`, sin shell ni home. El código está en `/opt/aceclient`, que es de root (aceclient no puede cambiar su propio código), y la config en `/etc/aceclient/config.toml`, que puede leer pero no escribir. Solo puede escribir en `/var/lib/aceclient`. No ve `/home` ni `/root`, ni los procesos de otros usuarios.
- **El túnel, solo para aceclient.** `contrib/aceclient.nft` lo carga el propio servicio antes de arrancar (como root, en su propia tabla: no toca las reglas de ufw):
  - por el túnel solo sale el usuario `aceclient`: ningún otro programa de la máquina puede usar la VPN ni pedirle a su pasarela que abra un puerto;
  - y `aceclient` solo sale por el túnel (más el loopback y la LAN, para los reproductores); también resuelve los nombres por el túnel, con el DNS de Proton (`contrib/resolv.conf`, montado sobre su `/etc/resolv.conf`): aunque alguien lo controlara, no podría usar tu conexión de casa ni revelar tu IP;
  - desde el túnel solo se puede llegar al puerto de peers de aceclient (`vpn.listen_port`, fíjalo en `config.toml`); cualquier otra cosa que escuche en la máquina (ssh, etc.) no es alcanzable por la VPN.
- **ufw.** Con `default deny incoming`, ufw tira las conexiones que llegan por el túnel. Abre solo el puerto de peers: `sudo ufw allow in on <interfaz> proto tcp to 10.2.0.2 port 8621`, donde `<interfaz>` es el nombre del `.conf` de `/etc/wireguard/` sin la extensión (aquí, `proton`) y `8621` es `vpn.listen_port`. Proton reenvía a ese puerto local aunque cambie el puerto público.
- **Sin acceso a tu red.** Con `IPAddressDeny`, el servicio bloquea, solo para ese proceso y en los dos sentidos, todo el tráfico con redes privadas salvo el túnel y los equipos que reproducen (y el DNS si está en la LAN). También va sin privilegios y con el sistema de ficheros en solo lectura.

Para instalarlo (los pasos también están al principio de `contrib/aceclient.service`):

```bash
sudo useradd --system --home-dir /var/lib/aceclient --shell /usr/sbin/nologin aceclient
sudo git clone https://github.com/donmerendolo/aceclient /opt/aceclient
cd /opt/aceclient
sudo env UV_PYTHON_INSTALL_DIR=/opt/aceclient/.python UV_PYTHON_PREFERENCE=only-managed "$(command -v uv)" sync --frozen --no-dev
sudo install -d /etc/aceclient
sudo install -m 644 /ruta/a/tu/config.toml /etc/aceclient/config.toml
sudo install -m 644 contrib/aceclient.nft contrib/resolv.conf /etc/aceclient/
sudo cp contrib/aceclient.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now aceclient
```

Si el repo es privado, clona desde tu copia local en vez de GitHub (`sudo git clone ~/aceclient /opt/aceclient`) y para actualizar haz `git pull` primero en ella. Antes, ajusta en `aceclient.nft` la interfaz, el puerto, tu LAN y la marca (la de `FwMark`, en hexadecimal), en `/etc/wireguard/` añade `FwMark` y la regla `to 10.2.0.1` (sección anterior), y en `aceclient.service` el `After=` del túnel y la lista `IPAddressAllow`. El Python va dentro de `/opt/aceclient/.python` (`UV_PYTHON_INSTALL_DIR`) porque el que uv instala normalmente vive en el home de quien lo ejecuta, y el servicio no ve ningún home. `sudo nft list table inet aceclient` muestra las reglas, con contadores de lo que han bloqueado. Hace falta el comando `nft` (`sudo apt install nftables`); no actives `nftables.service`, porque su `/etc/nftables.conf` empieza borrando todas las reglas, también las de ufw.

Para actualizar, como tu usuario y sin `sudo` (uv está en tu `PATH`, no en el de root):

```bash
/opt/aceclient/contrib/update.sh
```

Si `/opt/aceclient` se clonó de una copia local, el script hace `git pull` primero en esa copia. Después hace `git pull` en `/opt/aceclient`, sincroniza el entorno con uv y reinicia el servicio. Si han cambiado `aceclient.nft`, `aceclient.service` o `resolv.conf`, avisa en vez de sobrescribirlos, porque tus copias instaladas están adaptadas a mano. Si tu config tiene ajustes que la versión nueva ya no usa, o que han cambiado de nombre, los lista y te da el comando para arreglarlo (`contrib/prune_config.py`): quita los que sobran con sus comentarios y renombra los otros conservando su valor (también en los comentarios que los mencionan). Mientras sigan ahí, aceclient ignora los que sobran y usa los renombrados con su nombre nuevo, con un aviso. Equivale a:

```bash
cd /opt/aceclient && sudo git pull
sudo env UV_PYTHON_INSTALL_DIR=/opt/aceclient/.python UV_PYTHON_PREFERENCE=only-managed "$(command -v uv)" sync --frozen --no-dev
sudo systemctl restart aceclient
```

## Subida a otros peers

aceclient sube lo que descarga, como el motor oficial: los peers prefieren a quien les da algo a cambio, y cuantos más peers tengan el directo, mejor llega a todos. Con `[upload] enabled = true` (por defecto):

- guarda los últimos `upload.keep` segundos de piezas completas (30; memoria: esos segundos por el bitrate, 30 MB en un canal de 8 Mbit/s), con su firma y la hora a la que las hizo el emisor, tal como llegaron;
- las anuncia: BITFIELD al conectar, HAVE por cada pieza nueva y LOST por cada una que sale de la caché;
- deja descargar (UNCHOKE) a `upload.slots` peers interesados (4), como el motor oficial (el `Choker` de BitTornado): todas las plazas menos una a los que más nos están mandando ahora (velocidad de los últimos segundos, al menos `upload.min_rate`, 1 KB/s), y esa, más las que sobren, por turnos entre el resto, pasando al siguiente cada `upload.optimistic_every` (30 s), para que los recién llegados puedan demostrar si devuelven algo. Las plazas se reconsideran cada `upload.rechoke_every` (10 s), no cada segundo: una plaza que queda libre se llena al momento, pero no saltan de un peer a otro por una pequeña diferencia (al perder la plaza, un peer pierde sus peticiones pendientes). A los demás los mantiene en espera (CHOKE);
- atiende sus REQUEST solo de piezas que tiene, como mucho 256 en cola por peer, y responde con PIECE;
- `upload.max_rate` limita la subida de todos los canales juntos en KB/s (0: sin límite). Sin límite, cada peer pide más o menos al ritmo del directo, así que la subida ronda `slots` veces el bitrate del canal.

Sin port forwarding también sube, pero solo a los peers a los que nos conectamos nosotros. La línea de estado lo muestra (`up 105 KB/s to 2`) y la lista de peers dice cuánto se ha mandado a cada uno (`sent … KB`). Probado en el laboratorio: un cliente oficial que solo podía conseguir el directo a través de aceclient lo descargó entero de él, y un segundo aceclient en la misma situación sacó una salida idéntica byte a byte a la fuente.

## Protocolo (engine 3.2.11)

Lo he sacado instrumentando el engine oficial (`live.so`, `Transport.so`, `CoreApp.so`, que son Cython con las cadenas ofuscadas) y validado contra él en local: un nodo emisor oficial (`--stream-source-node`), un cliente oficial y este cliente.

### content_id → transport file

- `content_id`: id publicado del canal; la respuesta de `gettorrent` se da por buena si su firma (`sig`) y el nonce `r` cuadran, o si el fichero hashea al id. Ojo: no es una autenticación real. La clave de la firma viaja en todos los engines y va por HTTP sin cifrar (los servidores tienen el HTTPS con el certificado caducado), así que alguien en el camino (la salida de la VPN, por ejemplo) podría colar otro fichero. Sería grave solo en canales sin firma (`authmethod` no RSA): en los firmados, las piezas se verifican con la clave pública, que forma parte del infohash.
- `GET http://s{1,2,3}.torrentstream.{info,net,org}/gettorrent?_n=3.2.11&_p=linux&_r=<rand>&_v=3021100&pid=<content_id>&_s=<firma>`
  - `_s = sha1("k=v#k=v#..." (claves ordenadas) + REQUEST_SECRET)`.
- Respuesta: `<response sig=".." r="<_r>"><torrent>base64(acelive)</torrent><checksum>sha1(acelive)</checksum></response>`. El `checksum` no es el content id y no prueba nada: viene en la misma respuesta. El fichero devuelto tampoco hashea al content id (el id es del fichero publicado, no de esta copia).
  - `sig = sha1(xml_sin_el_atributo_sig + RESPONSE_SECRET)`.

### Transport file (`.acelive`)

- `b"AceStreamTransport\x00\x02"` seguido de `AES-128-CBC(bencode(dict))` con clave e IV fijos (están en el código) y padding PKCS#7.
- Claves: `name, authmethod (RSA), pubkey (DER), piece_length, chunk_length, bitrate, trackers, ...`
- `infohash = sha1(bencode([[k, v], ...]))` sobre `name, authmethod, pubkey, piece_length, chunk_length, bitrate` y, si están presentes, `premium, commerce, provider_key, sharing, private, license`, en ese orden. Los trackers no entran en el hash.

### Trackers

Son trackers BitTorrent normales (HTTP compact o UDP BEP 15) y se consultan con el infohash de arriba.

### Wire protocol

- Handshake: `\x11AceStreamProtocol` + 8 bytes a cero + infohash + peer_id (`R30------` + 11 caracteres). Cuando es el engine el que conecta, manda el peer_id solo después de recibir nuestro handshake.
- Mensajes: `<u32 len><u8 id><payload>`.

| id | mensaje | payload |
|---|---|---|
| 0x14 | EXTEND | `\x00` + bencode(dict) firmado (ver abajo). **Obligatorio**: sin él el peer cierra la conexión |
| 0x02 / 0x03 | INTERESTED / NOT_INTERESTED | — |
| 0x00 / 0x01 | CHOKE / UNCHOKE | — |
| 0x08 | CANCEL | `u64 pieza, u16 chunk` |
| 0x0a | LOST | `u64 pieza` (o varias): el peer la ha sacado de su ventana |
| 0x05 | BITFIELD | `u64 primera_pieza, u32 n, bits (MSB primero)` |
| 0x04 | HAVE | `u64 pieza` |
| 0x06 | REQUEST | `u64 pieza, u16 chunk` |
| 0x07 | PIECE | `u64 pieza, f64 timestamp, u16 chunk, datos` |
| 0x22 / 0x23 | PING / PONG | `u32 seq, u32 n`; el PONG repite esos 8 bytes y añade `n` bytes de relleno (medida de ancho de banda) |
| 0x0b | MYINFO | dict bencode con claves de una letra, cada segundo; tras el primero solo van las que cambian. Ver la tabla de abajo. aceclient manda el suyo imitando al cliente oficial, usa `u` para reconocer al emisor y `r` para ver si un peer sabe de piezas más nuevas que las que nos ha anunciado |
| 0x0c, 0x24 | PEERS, BROADCAST_V2 | se ignoran |

- aceclient manda el mismo EXTEND que el engine oficial como descargador: `ace_metadata_version`, `lsp`, `m` (`ut_metadata`), `mi` (estadísticas), `nt`, `p`, `platform`, `pv`, `stream_statuses`, `ts`, `tt`, `v` y `yourip` (la IP del otro peer tal como la vemos).
- Firma del EXTEND: el dict incluye `node_id` (clave pública Ed25519) y `signature`. Primero se pone `signature = 64 bytes a cero` y se hace el bencode. La firma es `ed25519(sha256(bencode))`, y se sustituye en el bencode en el lugar del placeholder. Con `{m, v, pv}` más la firma basta.
- Pieza = `piece_length` bytes, que son `contenido TS (piece_length - 96)` + firma RSA-768 PKCS#1 v1.5 de `sha1(contenido)`. Concatenando los contenidos en orden sale el MPEG-TS continuo; la salida arranca en el primer paquete TS alineado.

## Ritmo del emisor

El bitrate que declara el canal suele no ser el real. aceclient mide el ritmo con la hora a la que el emisor hizo cada pieza (va en cada mensaje PIECE): tiempo entre piezas hechas en el último minuto de su reloj (`stream.pace_window`), y lo sigue midiendo todo el rato. Así una ráfaga (un emisor recuperando lo que se le atascó) y la pausa de antes se compensan, en vez de que la primera medida se quede para siempre. De ese ritmo salen cuántas piezas son `start_behind`, los umbrales de parón y los segundos de `peers.lagging`. Solo cuentan las piezas que pedimos y cuya firma es buena, y nunca una hora del futuro (la hora no va firmada): un peer no puede falsear el ritmo con un PIECE inventado. Si el emisor reinicia con otra numeración de piezas, el ritmo se vuelve a medir con la nueva.

## De qué emisor sale cada canal

El nombre que un canal tiene en su fichero de transporte es el que le puso quien lo emite al arrancar el stream, y suele llevar su marca (`elcano.top`, `shickat.online`, `--> NEW ERA`…); el de una lista M3U es el que eligió quien hizo la lista. `contrib/sources.py` compara los dos para los canales que aceclient ya ha resuelto (los de `/var/lib/aceclient/transports`), lista por lista, y cuenta de qué emisor salen los canales de cada una. Lee de la entrada un listado de las listas (líneas `<content id>  <nombre>` bajo cabeceras `<lista>: …`) y, si va también, el log, del que saca la dirección del emisor de cada canal:

```bash
/opt/aceclient/contrib/sources.sh
```

que equivale a:

```bash
{ acemaster list -a; sudo journalctl -u aceclient --no-pager -o cat; } \
  | sudo -u aceclient /opt/aceclient/.venv/bin/python /opt/aceclient/contrib/sources.py
```

Sin listado agrupa los canales por la clave con la que firma su emisor. Cada stream tiene la suya, así que dos canales con la misma clave son el mismo stream publicado otra vez con otro content id.

## Reparto de piezas

Como el motor oficial (los nombres de sus métodos en `live.so`, y el descargador de torrents de Ace, que sí se puede leer, siguen este esquema):

- se piden las piezas de los próximos `stream.start_behind` + `peers.backlog` segundos (cuántas piezas son sale del ritmo medido del emisor), así que al abrir el canal se pide todo el colchón de una vez;
- cada pieza se pide a un solo peer: al que, por lo rápido que ha entregado en los últimos 5 s (`peers.rate_window`), la tendría antes;
- cada peer tiene pedidas tantas piezas, y tantos trozos de 16 KB a la vez, como entrega en 2 s (`peers.backlog`; basta con cubrir lo que tarda en volver una petición, y más solo deja piezas atascadas en un peer que se vuelve lento), y al menos una pieza y dos trozos (`peers.min_pieces`, `peers.min_inflight`). Lo que un peer tiene pendiente de mandarnos también retrasa sus avisos de piezas nuevas (HAVE, MYINFO), que van detrás por la misma conexión; con un peer lento y muchas peticiones, el directo parecería parado aunque no lo esté: un peer nuevo, del que no se sabe nada, se toma por tan rápido como el del medio, para que pueda demostrar lo que hace;
- la pieza que toca reproducir se pide también a otro peer (lo que falte de ella, el primero en su cola), y al que llegue después se le cancela, cuando lleva más de medio segundo (`peers.urgent_min`) y lo que le queda tardaría el doble (`peers.urgent_factor`) en su peer que en el mejor de los otros, o cuando ya tarda el doble de lo que ese peer suele tardar: es relativo, así que a un peer lento no se le espera solo por ser lento, y a uno rápido no se le quita la pieza por una décima;
- a un peer que tarda (se le acaba el tiempo, `peers.request_timeout`, o se le adelanta otro) le sube un contador; si llega a 10 seguidas (`peers.kick_slow`) y hay otros peers con piezas, se le cuelga. Nunca al emisor.

Un peer rápido que deja de entregar ve bajar su velocidad medida y recibe menos.


## Simulación del reparto

`contrib/simulate.py` prueba el planificador contra peers y emisores estocásticos: velocidades que alternan entre buena y congestionada (cadena de Markov de dos estados), latencia, choke y unchoke en tiempos exponenciales, peers que dicen tener piezas y no las mandan, y pausas del emisor tras las que manda de golpe lo retenido. Lo que decide es el código real de aceclient (`Peer` y `Swarm`) sobre un reloj simulado. Para cada escenario y cada variante de ajustes da el tiempo hasta empezar a reproducir, los parones por hora, los segundos parados, los bytes duplicados y los peers colgados:

```bash
uv run python contrib/simulate.py --runs 12 --minutes 10
uv run python contrib/simulate.py --only pauses --variants default "backlog 4 (old)"
```

Con las pausas del emisor no hay ajuste del reparto que ayude: solo el colchón. Con pausas de media $d$ segundos y un colchón de $B$, cada pausa para la imagen con probabilidad $e^{-B/d}$, y después de un parón el colchón crece hasta lo que duró la pausa. La simulación coincide con ese modelo.
## Diagnóstico de parones

Cuando el vídeo que sale de aceclient se para más de lo normal (2 s, o 3 piezas en canales de piezas lentas), al reanudarse queda una línea con la duración y la causa (si se saltó piezas, también desde cuál sigue). Mientras dura, `/status` lo enseña en rojo (`stopped 6 s: …`); si no vuelve, el canal acaba con `closed while the video was stopped` o `ended: no video for 60s`, con la causa también:

```text
1e7f5efc: video back after stopping 9.2s at piece 3627. Cause: emitter: the live edge stood still for 9.0s on all 3 peers (a new piece is due every 1.0s)
```

| Causa | Qué significa |
|---|---|
| `emitter` | El directo no avanzó: el emisor no creó piezas. No es cosa nuestra. Con un solo peer sale `emitter, or our only peer`, porque el directo solo se ve a través de los peers. |
| `peers` | El directo avanzó, pero ningún peer que nos deje descargar tenía la pieza que tocaba. Faltan peers buenos. |
| `download` | La pieza estaba ofrecida y pedida, pero llegó tarde. Incluye lo que llegó mientras tanto frente a lo que necesita el stream. |
| `stale peer connections` | El directo parecía parado, pero los peers sabían de piezas más nuevas: lo dicen en su MYINFO (`r`) aunque no nos las anuncien, o al reconectar estaba muchas piezas más adelante. Las conexiones se habían quedado congeladas. |
| `late news` | El directo parecía parado, pero según el reloj del propio emisor (cada pieza lleva la hora a la que la hizo) las piezas se hicieron a su ritmo: nos llegaron tarde, por conexiones lentas o congeladas. No es una pausa del emisor. |
| `no peers` | Se fueron todos los peers que tenían piezas. |

aceclient reconoce al emisor cuando es uno de sus peers, porque solo él manda `u=1` en su MYINFO: sale `peer … is the emitter`, aparece como `the emitter` en la lista de peers, y las causas de parón lo mencionan. Normalmente no está entre nuestros peers: el nodo emisor oficial solo sirve directamente a unos pocos (`--maxclients`, 7 por defecto), que suelen ser repetidores o seedboxes del propio emisor, y puede ocultarse de los trackers (`--private-source`).

Si el directo lleva 15 s (`stream.stall_resync`) sin moverse en ningún peer, aceclient vuelve a conectar primero con los dos de los que más recibe (`stream.reconnect_probe`; `live edge stuck … reconnecting to 2`), y solo si esos vuelven con el directo más adelante, con el resto. Nunca con el emisor ni con los peers entrantes: a estos no se les puede volver a llamar (vienen de un puerto suyo, no de uno en el que escuchen), así que colgarles sería perderlos. Si no, el parado es el emisor, y las demás conexiones se conservan, reintentando cada 3 s mientras haga falta. Es la forma de distinguir un emisor parado de unas conexiones congeladas, y en el segundo caso, de salir de él. Cuando el directo vuelve a moverse tras estar parado, se espera a descargar lo que mande el emisor en vez de saltar adelante.

Cuenta como parón una pausa de más de 2 s (o 3 piezas), o, en canales cuyo emisor entrega a ráfagas, de más de 1,5 veces sus huecos habituales; nunca hace falta más de 8 s (`stream.start_behind`, el colchón con el que empiezan los espectadores). La línea de estado de cada 30 s (`-v`) cuenta los parones de ese intervalo (`2 stalls (7s)`), y si el canal muere o se cierra con el vídeo parado, el motivo también lleva la causa. Si Jellyfin o Dispatcharr se paran y aceclient no registra nada, el parón está después de aceclient.

aceclient también sigue las marcas de tiempo del vídeo que sale. Como cada pieza sale una sola vez y en orden, si retroceden es cosa del propio stream. Si vuelven a marcas de fotogramas que ya mandó en los últimos 300 s de stream (`stream.repeat_memory`), es un emisor que reenvía un trozo, normalmente tras atascarse su propia fuente, y a menudo recodificado (por eso basta con que coincidan las marcas; `stream.repeat_match_bytes` exige además los mismos bytes). aceclient deja fuera la repetición hasta que el stream pasa de donde iba (`the emitter re-sent 12.0s it had already sent: left out`): el reproductor ve una pausa, que el colchón tapa, en vez de segundos ya vistos. Una repetición más larga que el colchón con el que empiezan los espectadores (`stream.start_behind`, o `stream.repeat_max_skip` si se fija) pasa tal cual (`too long to leave out`): quitarla dejaría al reproductor sin vídeo más tiempo del que tiene guardado. Con `stream.skip_repeats = false` solo se registran. Si vuelven a marcas nunca enviadas (el emisor cambió de fuente, con su propio reloj) pasan tal cual (`went back … to frames not seen before`). Si saltan más de 5 s hacia delante, hay un hueco (o un salto nuestro, que ya sale en su propia línea). También compara las marcas del audio con las del vídeo: si se separan más de 3 s (`stream.av_apart`), el propio stream lleva audio de un momento y vídeo de otro, normalmente tras un corte en él (`the stream's audio is 4.0s ahead of its video`), y sale otra línea cuando vuelven a ir juntos. Sigue el primer PID que lleva vídeo; si el vídeo pasa a otro PID (un emisor que reinicia con otro mux) y llevan 3 s de vídeo allí sin nada en el suyo (`stream.pid_switch`), sigue ese (`the video moved to PID 0x200`). Sin esto, todo el vídeo nuevo le parecería repetido y cerraría el canal por eso.

Un peer cuyas piezas van más de 60 s (`peers.lagging`; vuelve a contar por debajo de 45, `peers.lagging_back`, para que no entre y salga una y otra vez) por detrás de la más nueva que él mismo dice que existe (MYINFO `r`, o `lsp` en su handshake) está viendo el canal en diferido: se le sigue pidiendo lo que tenga, pero no se usa para saber por dónde va el directo (`peer … is N pieces (S s) behind the newest one`). Si no, uno así podía decidir dónde empezar y acabar sirviendo vídeo de hace horas.

Si **solo** hay peers en diferido (un canal apagado del que algunos peers aún guardan un trozo viejo), aceclient no lo reproduce: descarga el principio para ver qué es, pero no lo manda (`not playing: only peers in time shift (2), video made 23 h ago`) y espera a un peer en directo. Si aparece, empieza desde el directo; si no, a los 20 s (`stream.start_deadline`) responde 503 y Dispatcharr puede probar otra fuente. Igual con piezas que el emisor hizo hace más de 10 min (`stream.max_age`), según su hora y la nuestra, aunque nadie diga ir en diferido; `0` lo desactiva. Una vez reproduciendo, nunca cambia a una numeración de piezas en la que solo haya peers en diferido: mejor parado que vídeo viejo. `/status` enseña la edad del vídeo que sale y la de lo que manda cada peer: así se ve si un peer reenvía la hora original del emisor o la cambia.

Si un emisor solo reenvía lo que ya mandó (en bucle) durante más de `stream.dead_after` (60 s), el canal se da por muerto (`the stream has only repeated itself for 61s`): así Dispatcharr puede pasar a otra fuente del canal en vez de seguir con la misma.

### Claves de MYINFO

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
| `h` | `get_remote_live_window_size` | 823 | ~110, +1/s | Tamaño de su ventana del directo, en piezas. En el emisor, 900 s (su `--timeshift` por defecto) al bitrate declarado: 900 × 60000 / 65536 = 823 |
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
| `u` | (sin método) | 1 | no está | Solo el emisor; el motor lo ve como `node_type` 2 (los demás, 1) |

Hasta la versión de octubre de 2026, aceclient mandaba en `g` la pieza por la que empezó, como parece hacer el cliente oficial, y nunca la actualizaba. Tras reproducir `h` piezas (823: unos 7 min en un canal de 0,5 s por pieza, 15 min en uno de 1 s), los peers dejaban de anunciarnos piezas y el canal se paraba para siempre. Reproducido en el laboratorio sin forzar nada: se atascó justo 823 piezas después de empezar. Ahora `g` es la pieza que toca reproducir. `q` y `u` no los lee ningún método: con `q=0` o `u=1` no cambia nada en el motor (ni su `node_type`, que sale de otro sitio).

Tras el primer mensaje solo van las claves que cambian; `k`, `n`, `o`, `p` y `q` llegan además en uno corto al conectar. aceclient manda el suyo con sus valores reales (`a` según si escucha en el puerto reenviado, `g` la pieza que toca reproducir, `k` según sus peers, `c`/`d`/`e` a 0 porque no sube, `r` la pieza más nueva que conoce, `s` la más lejana que pide), y los mismos en las estadísticas del handshake (EXTEND `mi`, que usa estos mismos nombres), usa `u` para reconocer al emisor y `r` para saber si un peer conoce piezas más nuevas que las que nos ha anunciado.

## Límites

- Sin DHT, sin PEX, sin transports HLS/DASH ni VOD.
- Sin port forwarding (ver arriba) no acepta conexiones entrantes. Muchos peers están detrás de NAT (dan timeout), así que en canales con pocos peers puede no encontrar a nadie que tenga vídeo aunque lo haya.
- Validado en local contra el engine oficial 3.2.11 y probado en la red real con canales que funcionan.

## Desarrollo

```bash
uv run ruff check && uv run ruff format --check
uv run pytest
```

Los tests (`tests/`, uno por módulo: `test_swarm.py` prueba `swarm.py`, y así) cubren lo que parsea datos de fuera (mensajes de peers, respuestas de `gettorrent`, URLs, el `id=` del servidor, las listas, el MPEG-TS), el planificador y el ritmo, la reproducción (arranque, saltos, resincronización, cambio de numeración), el diagnóstico de parones, MYINFO, la subida, el reenvío de puertos, `/status` y los estados de cada máquina (`Swarm.phase`, `Output.state`). Se ejecutan con `uv run pytest`.

El laboratorio (`lab/`) prueba el conjunto contra el engine oficial, todo en `127.0.0.1`: emite un vídeo de prueba, aceclient lo reproduce y se compara byte a byte (también con el emisor congelado a mitad, y con un cliente oficial que solo puede recibirlo a través de aceclient). `lab/run.sh` lo descarga, comprueba su SHA-256 y lo ejecuta con un Python 3.10 que pone uv; tarda unos 5 minutos. Ejecuta el engine oficial, así que hazlo en una máquina de pruebas. Detalles en [`lab/README.md`](lab/README.md).

Código en `src/aceclient/`:

| módulo | qué hace |
|---|---|
| `cli.py` | argumentos, `--check`, salida a stdout/fichero |
| `config.py` | ajustes por defecto, `-c config.toml` y su recarga en caliente |
| `server.py` | servidor HTTP compatible con el engine |
| `channel.py` | un canal abierto y el reparto del stream a sus clientes |
| `swarm.py` | descarga de un stream: coordina las piezas siguientes, qué numeración seguir, saltos y resincronización, lo que contamos de nosotros a los peers (MYINFO), líneas de estado y cuándo darlo por muerto |
| `schedule.py` | qué pieza pedir a qué peer, perseguir las que llegan tarde, montar piezas con sus trozos |
| `stall.py` | parones: detectarlos, decir de quién es la culpa, reconectar para distinguir conexiones dormidas de un emisor parado |
| `pace.py` | el ritmo real del emisor, por la hora a la que hizo cada pieza |
| `upload.py` | subida: piezas guardadas para dar, quién recibe (choker) y límite de velocidad |
| `connections.py` | peers: trackers, conectar, aceptar entrantes, reintentos y los buenos de otras veces |
| `peer.py` | conexión con un peer (wire protocol) |
| `trackers.py` | anuncios HTTP y UDP (BEP 15) |
| `listen.py` | port forwarding por NAT-PMP y peers entrantes |
| `transport.py` | ficheros `.acelive` y resolución de content ids |
| `index.py` | índice de canales vivos de Ace |
| `playlist.py` | listas M3U filtradas a los canales vivos |
| `resolver.py` | resolución de los content ids de las listas, compartida entre todas: caché, pausas y transportes en segundo plano |
| `status.py` | la página `/status`: los eventos y datos en vivo de cada canal |
| `ts.py` | MPEG-TS: primer fotograma clave, repeticiones del emisor y saltos de tiempo |
| `net.py` | dirección de salida (`vpn.source`) y HTTP/UDP para trackers, resolución e índice |
| `bencode.py` | bencode |

## Ideas pendientes

- PEX: aprovechar el mensaje `PEERS` (0x0c) para descubrir más peers. Hace falta descifrar su formato binario.

## Licencia

[GPL-3.0-or-later](LICENSE).
