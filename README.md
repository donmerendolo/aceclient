# aceclient

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/donmerendolo/aceclient/main/docs/img/status-es-dark.png">
    <img src="https://raw.githubusercontent.com/donmerendolo/aceclient/main/docs/img/status-es-light.png" width="100%" alt="La página /status de aceclient: un canal reproduciéndose, sus peers y su log">
  </picture>
</p>

Cliente Ace Stream mínimo, solo para **live**. Su única dependencia es `cryptography`.

> **Aviso.** aceclient es un proyecto independiente: no tiene relación con Ace Stream ni con sus autores, y no aloja, enlaza ni indexa ningún contenido. Solo habla el protocolo de Ace Stream. Quien lo usa es responsable de lo que ve y de lo que comparte: como cualquier cliente P2P, aceclient sube a otros peers lo que descarga (ver [Subida a otros peers](https://github.com/donmerendolo/aceclient/blob/main/docs/subida.md)), y sin VPN tu IP queda a la vista de todos ellos.

[English](https://github.com/donmerendolo/aceclient/blob/main/README.en.md)

## Qué ofrece

- **Listas M3U solo con los canales vivos, según el índice de canales de Ace Stream.** Filtra tus listas con ese índice y deja fuera los canales caídos, así que Dispatcharr o tu reproductor no pierden tiempo con ellos. **Ahora mismo no funciona bien y viene desactivado:** el índice deja fuera canales que sí están emitiendo, así que el filtro también los quitaría ([#10](https://github.com/donmerendolo/aceclient/issues/10)). [Más](https://github.com/donmerendolo/aceclient/blob/main/docs/servidor.md#listas-con-solo-los-canales-vivos-para-dispatcharr)
- **Baja y sube, como un cliente P2P de verdad.** Comparte lo que descarga con los demás peers, que cortan antes a quien no sube, con límite de velocidad si lo quieres. [Más](https://github.com/donmerendolo/aceclient/blob/main/docs/subida.md)
- **Acepta conexiones entrantes.** Con port forwarding por la VPN, los peers que están detrás de NAT pueden llegar a ti, y encuentras vídeo en canales con pocos peers. [Más](https://github.com/donmerendolo/aceclient/blob/main/docs/vpn.md#peers-entrantes-por-la-vpn-port-forwarding-de-protonvpn)
- **Página de estado.** `/status` enseña en directo cada canal abierto: si se está reproduciendo o está parado, sus peers, cuánto bajas y subes, la antigüedad del vídeo y su log. [Más](https://github.com/donmerendolo/aceclient/blob/main/docs/servidor.md#estado-de-los-canales-status)
- **Logs que explican lo que pasa.** Cada parón dice cuánto duró y de quién fue la culpa (el emisor, los peers o la descarga), y cada canal que se cierra dice por qué. [Más](https://github.com/donmerendolo/aceclient/blob/main/docs/parones.md)
- **Configuración que se aplica sin reiniciar.** Guarda los cambios del `config.toml` y aceclient los aplica sin cortar lo que estás viendo; solo el puerto y la dirección del servidor piden reiniciar. [Más](#configuración)

Solo sirve para canales en directo: **no reproduce VOD** (vídeos bajo demanda).

## Instalación

Con [uv](https://docs.astral.sh/uv/), que instala Python si hace falta:

```bash
uv tool install aceclient-p2p     # el comando `aceclient`; uv tool upgrade aceclient-p2p para actualizar
```

- **Binario**, sin instalar nada: descarga el de tu sistema de la [última versión](https://github.com/donmerendolo/aceclient/releases/latest) (Linux x86_64 y arm64, Windows x86_64 y macOS arm64). En Linux, `chmod +x` y listo; necesita glibc 2.35 o más nueva (Debian 12, Ubuntu 22.04 o posteriores). En macOS no va firmado: la primera vez, `xattr -d com.apple.quarantine aceclient-macos-arm64`.
- **Docker:** `ghcr.io/donmerendolo/aceclient`, para el modo servidor. Ver [Docker](https://github.com/donmerendolo/aceclient/blob/main/docs/docker.md).
- **Lo último de `main`:** `uv tool install git+https://github.com/donmerendolo/aceclient`.

## Uso

```bash
aceclient <content_id>                             # lo abre en mpv, vlc o ffplay
aceclient <content_id> --player "vlc --fullscreen -"
aceclient <content_id> | mpv -                     # a stdout
aceclient acestream://<content_id> --http 6878     # http://127.0.0.1:6878/
aceclient canal.acelive -o out.ts                  # .acelive local o URL
```

Desde la terminal, sin `-o` ni `|`, abre el primero que encuentre de `mpv`, `vlc` y `ffplay` y le pasa el stream por su entrada; al cerrarlo, aceclient termina. `--player`, o `player` en `[stream]` del `config.toml`, elige otro (tiene que leer el stream de su entrada, normalmente con `-`). Con `|` o `-o` escribe el MPEG-TS ahí; `-o -` lo saca por stdout aunque sea la terminal.

Opciones: `--peer HOST:PORT` añade peers a mano, `-v`/`-vv` activa el log y `-c config.toml` carga la configuración (ver [Configuración](#configuración)).

En Windows PowerShell (anterior a 7.4) el `|` entre programas corrompe datos binarios. Sin `|` no hay problema: aceclient abre el reproductor él mismo. Si no está en el `PATH`, ponlo en el `config.toml`, donde las comillas no dan guerra: `player = '"C:\Program Files\mpv\mpv.exe" -'`.

### Modo servidor (compatible con el engine: Dispatcharr, IPTV, etc.)

```bash
aceclient --http 6878
# http://127.0.0.1:6878/ace/getstream?id=<content_id>
```

- Como el engine, `getstream` responde con una redirección (`302`) a la URL de vídeo de una sesión, `/ace/r/<infohash>/<sesión>`: los reproductores y Dispatcharr la siguen solos (con `curl`, añade `-L`). Con `&format=json` da las URLs de la sesión, y con ellas sus estadísticas (`/ace/stat/...`) y cómo pararla (`/ace/cmd/...?method=stop`), para proxies hechos para el engine. Ver [la API de sesiones](https://github.com/donmerendolo/aceclient/blob/main/docs/servidor.md#api-de-sesiones-como-el-engine).
- Abre cada canal bajo demanda y lo comparte entre todos los que lo están viendo.
- Deja de descargarlo cuando lleva 30 s sin nadie viéndolo (`server.idle_close`). Subirlo (por ejemplo a 300) hace que volver a un canal visto hace poco sea instantáneo, a cambio de seguir descargándolo mientras.
- Para arrancar rápido:
  - cada espectador empieza en la PAT justo antes de un fotograma clave de vídeo (H.264, HEVC o MPEG-2, según la PMT), así que el reproductor pinta imagen en cuanto recibe datos, sin descartar nada hasta el siguiente fotograma clave. Si en 2 s no aparece ninguno, empieza en el primer paquete TS, como antes;
  - el fichero del canal (`.acelive`) de cada content id se guarda tras resolverlo, en `transports/` del directorio de estado (`STATE_DIRECTORY` —`/var/lib/aceclient` en systemd y Docker—, o por defecto el del usuario: `%LOCALAPPDATA%\aceclient` en Windows, `~/Library/Application Support/aceclient` en macOS y `~/.local/state/aceclient` en Linux; `STATE_DIRECTORY=""` lo desactiva), y no se vuelve a pedir a `torrentstream`. Las listas lo guardan al filtrarse, así que abrir un canal de ellas ya no lo pide nunca;
  - los peers a los que nos conectamos y nos dieron datos se guardan por canal (`peers.json`, los 8 mejores) y al volver a abrirlo se prueban desde el primer segundo, a la vez que los trackers.
- El `200 OK` de la URL de vídeo se manda con el primer vídeo. Si el canal muere antes (ningún peer contesta tras la primera ronda de trackers, ningún vídeo en los primeros 20 s (`stream.start_deadline`), o 60 s sin vídeo una vez arrancado (`stream.dead_after`)), responde `503`, y Dispatcharr puede pasar al siguiente stream.
- Por defecto solo escucha en `127.0.0.1`. Para que llegue desde otra máquina de la LAN o desde Docker (Dispatcharr), añade `--bind 0.0.0.0`.
- Solo acepta content ids en `id=` o infohashes en `infohash=` (40 hex, con o sin `acestream://`; los infohashes se resuelven por P2P `ut_metadata`); cualquier otra cosa recibe `400`. Así nadie que llegue al servidor puede hacerle abrir URLs o ficheros locales. Para un `.acelive` o una URL, arráncalo con él como canal fijo (`aceclient canal.acelive --http 6878`). Además `/ace/playlist/ace-index.m3u` sirve el índice público de Ace como M3U filtrable (ver [Servidor](https://github.com/donmerendolo/aceclient/blob/main/docs/servidor.md)).
- `--require-listed`: responde `503` al instante si el canal no está en el índice de canales vivos de Ace (ver [Servidor](https://github.com/donmerendolo/aceclient/blob/main/docs/servidor.md#índice-de-canales-vivos-de-ace)), sin esperar a los peers. Los canales no publicados en el buscador de Ace también se rechazan, así que conviene comprobar antes los tuyos con `--check`.

## Configuración

```bash
aceclient -c config.toml --http 6878
```

[`config.example.toml`](https://github.com/donmerendolo/aceclient/blob/main/config.example.toml) lista todas las opciones con sus valores por defecto, explicadas en español (en inglés: [`config.example.en.toml`](https://github.com/donmerendolo/aceclient/blob/main/config.example.en.toml)): puertos, plazos (`start_deadline`, `dead_after`, `idle_close`...), límites de peers, trackers y peers extra, el índice de Ace, la VPN y el nivel de log. Todas son opcionales. Si no pasas `-c`, aceclient lee automáticamente el `config.toml` de `$CONFIGURATION_DIRECTORY` (la imagen de Docker la pone en `/etc/aceclient`) o, si no, el de usuario, si ya existen (`%APPDATA%\aceclient\config.toml` en Windows, `~/Library/Application Support/aceclient/config.toml` en macOS, `~/.config/aceclient/config.toml` en Linux), sin crearlo por su cuenta. Los flags de la línea de comandos mandan sobre el fichero.

El fichero se vuelve a leer cuando cambia (se mira cada segundo). Cada valor se aplica desde su siguiente uso (siguiente canal, siguiente ronda de trackers, siguiente petición...) sin reiniciar. La excepción son `server.port` y `server.bind`, que necesitan reinicio. Si el fichero nuevo tiene un error o lleva claves retiradas/renombradas, se avisa en el log y en `/status`, y en caso de error se siguen usando los valores anteriores. Cada cambio aplicado se registra en el log (`config: stream.start_deadline = 15.0 (was 20.0)`).

## Documentación

| Para | Lee |
|---|---|
| Servir listas M3U solo con canales vivos, el índice de Ace, la página `/status` | [Servidor](https://github.com/donmerendolo/aceclient/blob/main/docs/servidor.md) |
| Ejecutarlo en Docker, con o sin VPN (gluetun), y cómo de seguro es frente al servicio de systemd | [Docker](https://github.com/donmerendolo/aceclient/blob/main/docs/docker.md) |
| Sacar todo por una VPN, aceptar peers entrantes, instalarlo como servicio aislado | [VPN y servicio](https://github.com/donmerendolo/aceclient/blob/main/docs/vpn.md) |
| Qué sube aceclient a otros peers y cómo limitarlo | [Subida](https://github.com/donmerendolo/aceclient/blob/main/docs/subida.md) |
| Entender por qué se para un canal | [Diagnóstico de parones](https://github.com/donmerendolo/aceclient/blob/main/docs/parones.md) |
| Cómo funciona por dentro: protocolo, ritmo, reparto de piezas | [Protocolo](https://github.com/donmerendolo/aceclient/blob/main/docs/protocolo.md) |
| Desarrollar, ejecutar los tests y el laboratorio | [CONTRIBUTING.md](https://github.com/donmerendolo/aceclient/blob/main/CONTRIBUTING.md) |
| Avisar de un fallo de seguridad | [SECURITY.md](https://github.com/donmerendolo/aceclient/blob/main/SECURITY.md) |

Los cambios de cada versión están en [CHANGELOG.md](https://github.com/donmerendolo/aceclient/blob/main/CHANGELOG.md).

## Límites

- Sin DHT, sin transports HLS/DASH ni VOD.
- Sin port forwarding (ver [VPN](https://github.com/donmerendolo/aceclient/blob/main/docs/vpn.md#peers-entrantes-por-la-vpn-port-forwarding-de-protonvpn)) no acepta conexiones entrantes. Muchos peers están detrás de NAT (dan timeout), así que en canales con pocos peers puede no encontrar a nadie que tenga vídeo aunque lo haya.
- El índice de canales vivos de Ace no los trae todos: faltan canales que están emitiendo, a veces los de un proveedor entero. Por eso el filtro de listas y `--require-listed` vienen desactivados, y `--check` puede dar por muerto un canal que funciona.
- Validado en local contra el engine oficial 3.2.11 y probado en la red real con canales que funcionan.

## Hoja de ruta

Ideas, sin fechas, de lo que más falta a lo más especulativo. Si te interesa alguna, coméntalo en un [issue](https://github.com/donmerendolo/aceclient/issues).

- **Un filtro de listas que no dependa solo del índice de Ace** ([#10](https://github.com/donmerendolo/aceclient/issues/10)). Lo que no está en el índice no se sabe si está muerto: se podría comprobar preguntando a los peers del canal.
- **Abrir canales por infohash** (`/ace/getstream?infohash=`), como el engine. Hoy solo acepta content ids, aunque el filtro de listas ya conserva las entradas por infohash. Los servidores de Ace no resuelven un infohash, así que habría que pedirles el `.acelive` a los propios peers, como sabe hacer el engine (`ut_metadata`).
- **Mandar PEERS** a los demás peers, como el engine, y no solo pedirlos y recibirlos. El formato ya se conoce entero ([Protocolo](https://github.com/donmerendolo/aceclient/blob/main/docs/protocolo.md#wire-protocol)).
- **Emitir un canal.** La mayoría de las piezas ya existen (el formato de los `.acelive`, las firmas, servir piezas a otros peers), y el laboratorio puede comprobar que un cliente oficial lo recibe. Lo que no se puede hacer es publicarlo en el buscador de Ace: se compartiría el `.acelive`.
- **Salida HLS** (`/ace/manifest.m3u8`), para los reproductores y navegadores que no leen MPEG-TS por HTTP.
- **VOD:** vídeos bajo demanda. Es lo más grande: piezas que se guardan en disco y se verifican de otra manera, y poder saltar a cualquier punto del vídeo.
- **DHT:** encontrar peers sin trackers. Antes hay que averiguar si el engine la usa para canales en directo.

## Licencia

[AGPL-3.0-or-later](https://github.com/donmerendolo/aceclient/blob/main/LICENSE).
