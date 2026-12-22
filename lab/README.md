# Laboratorio

Pruebas de extremo a extremo de aceclient contra el engine oficial de Ace Stream, todo en esta máquina (`127.0.0.1`). Los tests (`tests/`) prueban las piezas por separado; esto prueba el conjunto contra un emisor real.

```bash
lab/run.sh            # los siete escenarios
lab/run.sh plain      # o uno: plain, freeze, upload, full, repeat, remux, pex
```

Cada escenario termina con `PASS` o `FAIL`, y el script sale con 1 si falla alguno. Los registros y los vídeos quedan en `lab/work/<escenario>/` (ignorado por git).

## Escenarios

| Escenario | Qué hace | Pasa si |
|---|---|---|
| `plain` | El engine oficial emite y aceclient reproduce 60 s. | El vídeo que sale es el emitido, byte a byte, sin saltos (al menos 2 MB). |
| `freeze` | Igual, pero a los 25 s se congela el emisor 22 s (`SIGSTOP`). | aceclient anota un parón con causa `emitter` y, cuando el emisor sigue, el vídeo continúa sin huecos (al menos 3 MB). |
| `upload` | Un cliente oficial pide el canal, pero el tracker le oculta el emisor y el emisor solo tiene sitio para aceclient (`max_peers = 1`): aunque aceclient le hable del emisor (PEERS), solo puede recibirlo a través de aceclient. | El cliente oficial recibe el vídeo íntegro (al menos 2 MB). |
| `full` | El emisor solo admite un peer (`max_peers = 1`, por su interfaz HTTP local) y lo ocupa un cliente oficial. aceclient llega después. | El emisor le manda su lista de peers y `CLOSE` (`hung up (CLOSE), full: it passed on its peers`), y aceclient reproduce el vídeo íntegro a través del cliente oficial (al menos 1,5 MB). Es lo que hace un emisor lleno, con aceclient igual que con un cliente oficial (medido en los dos órdenes). |
| `repeat` | El emisor recibe su fuente a ráfagas de 6 s y de vez en cuando le llegan otra vez, de golpe, los últimos 15-27 s, byte a byte, como al emisor de un canal real (`repeats.json`, sacado de dos grabaciones suyas). | aceclient salta las piezas de cada repetición sin descargarlas, ninguna pasa tal cual, y el vídeo que sale es el emitido sin repeticiones ni saltos (al menos 3 MB). |
| `pex` | Un cliente oficial al que el tracker le oculta el emisor, y aceclient conectado a los dos. | El cliente oficial llega al emisor: solo podía saber de él por el PEERS de aceclient. |
| `remux` | Como `repeat`, pero cada repetición llega remultiplexada con marcas de tiempo desplazadas o reiniciadas y distintos *continuity counters*, conservando el flujo elemental de vídeo (`repeats_remux.json`). | aceclient detecta las repeticiones por hash del flujo elemental, salta sus piezas, marca la discontinuidad MPEG-TS y saca el vídeo sin repeticiones ni saltos (al menos 3 MB). |

## Cómo funciona

- **El vídeo de prueba** (`tsgen.py`) es un MPEG-TS sintético que no se repite nunca: 25 fotogramas por segundo, un fotograma clave por segundo, audio y vídeo con sus marcas de tiempo. Cada paquete se calcula a partir de su número, así que no hay ficheros de muestra, y la comprobación encuentra dónde empieza lo recibido y lo compara todo desde ahí. Un fichero en bucle no serviría: aceclient tomaría la vuelta como repeticiones del emisor. En `repeat` lo sirve como dice `repeats.json`: a ráfagas, y repitiendo trozos tal cual; solo el ritmo sale de un canal real, el vídeo sigue siendo el sintético.
- **El tracker** (`tracker.py`) es mínimo: a cada peer le da los demás que se anunciaron, más el emisor. En `upload`, el emisor no se le da al cliente oficial (`--hide-seeds-from`).
- **El emisor** tiene una interfaz HTTP en su propio puerto: `/app/monitor` da su estado y `/app/update?max_peers=1` cambia sus límites (desde `127.0.0.1` no pide permiso). `full` y `upload` la usan. Su log dice muy poco: los mensajes detallados del protocolo que lleva el binario no salen ni con `--debug-all`.
- **El engine** no está en este repositorio: es software de Ace y no es nuestro para redistribuirlo. `run.sh` lo descarga una vez de la web de Ace a `lab/work/engine` y comprueba su SHA-256; si no coincide, no lo usa. Se ejecuta con un Python 3.10 que pone uv (`engine.sh`, `boot.py`), sin instalar nada en el sistema. Lleva dos fijaciones de versión: `setuptools<70` (el engine usa `pkg_resources`) y `pycryptodome<3.21` (las versiones nuevas rechazan una resta que hace al empezar a emitir).
- **aceclient** se ejecuta desde este checkout (`uv run aceclient`), con la configuración por defecto; en `upload`, anunciándose cada 5 s para encontrar pronto al cliente oficial.

## Lo que se dicen los engines

`lab/run.sh` prueba aceclient. `lab/protocol.sh` mide otra cosa: qué mensajes se mandan los engines oficiales en situaciones que aceclient no provoca. Es de donde sale lo que cuenta [el protocolo](../docs/protocolo.md#mensajes-que-aceclient-no-usa) de los mensajes que no usa. Todos los mensajes los mandan los engines; se comprueban en su propio registro del protocolo, que `boot_debug.py` activa.

```bash
lab/run.sh plain          # una vez, para descargar el engine
lab/protocol.sh           # todos, unos 4 minutos
lab/protocol.sh range     # o uno
```

| Escenario | Qué hace | Pasa si |
|---|---|---|
| `seek` | Un cliente retrocede 60 s y vuelve al directo. | El emisor contesta con lo que tiene y recibe CHANGEPOS; aceclient, conectado a los dos, no reenvía el aviso. |
| `seek_none` | Pide una hora que nadie tiene. | Le llega un SEEKRESP vacío y a los 5 s vuelve al directo. |
| `relay` | Solo el emisor tiene esa hora, y el cliente no está conectado a él. | La respuesta le llega por otro cliente (UNICAST_V2) y se conecta con el emisor. |
| `range` | Un cliente lejos del directo, con el emisor congelado. | Su búsqueda por número de pieza sale como si fuera por hora, y el emisor, al volver, no la contesta. |
| `versions` | aceclient se presenta como 3.0.3, 3.1.0 y 3.2.11. Ninguno manda MYINFO ni REQUEST: al 3.0.3 le cortarían la conexión. | El primero no recibe avisos, el segundo BROADCAST y el tercero BROADCAST_V2. |
| `hls` | Dos clientes ven el mismo canal HLS. | Se avisan de lo que bajan, y del servidor sale menos de lo que ven entre los dos. |
| `hls_old` | Un cliente HLS pide un segmento que ya no está en la lista. | Lo consigue del otro con SEEKPOS. |

Los dos de HLS necesitan `ffmpeg`. Usan los puertos de 11000 a 11633 de `127.0.0.1`. En una máquina pequeña, `LAB_SERIAL=1`.

## Variables

| Variable | Por defecto |
|---|---|
| `LAB_DIR` | `lab/work` |
| `LAB_PORT_OFFSET` | `0` (desplaza todos los puertos base, p. ej. `2000` si 6878 u 8090 están ocupados) |
| `ENGINE_URL` | el engine 3.2.11 para Ubuntu 22.04 de `download.acestream.media` |
| `ENGINE_SHA256` | `9b6bbd76a55e5a434641afae3b9cf8e6154ce1cf392152ec3aed5ac265432b2e` |

Necesita `uv`, `curl`, `python3`, `sha256sum`, `tar`, `setsid` y `lsof`, y los puertos 8090, 8097, 8098, 7764, 8621, 6878 y 62062 libres en `127.0.0.1`, y los mismos más 100, 200, 300, 400, 500 y 600 (cada escenario usa los suyos). Los escenarios corren a la vez, así que tarda lo que el más largo, unos 3 minutos; la salida de cada uno sale cuando acaba. Varios miden tiempos (`freeze` espera un parón concreto), así que en una máquina pequeña la carga podría hacer fallar alguno: `LAB_SERIAL=1 lab/run.sh` los pasa uno tras otro, como antes, en unos 10 minutos. La primera vez, además, descarga el engine (77 MB) y los paquetes de Python que necesita.

Ejecuta el engine oficial: hazlo en una máquina de pruebas, no donde corre tu aceclient de verdad. Nada de esto lo usa `contrib/update.sh`.
