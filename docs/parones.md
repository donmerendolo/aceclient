# Diagnóstico de parones

Las claves de MYINFO que se citan aquí están en [Protocolo](protocolo.md#claves-de-myinfo).

Cuando el vídeo que sale de aceclient se para más de lo normal (2 s, o 3 piezas en canales de piezas lentas), al reanudarse queda una línea con la duración y la causa (si se saltó piezas, también desde cuál sigue). Mientras dura, `/status` lo enseña en rojo (`stopped 6 s: …`); si no vuelve, el canal acaba con `closed while the video was stopped` o `ended: no video for 60s`, con la causa también:

```text
01234567: video back after stopping 9.2s at piece 3627. Cause: emitter: the live edge stood still for 9.0s on all 3 peers (a new piece is due every 1.0s)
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

Cuenta como parón una pausa de más de 2 s (o 3 piezas), o, en canales cuyo emisor entrega a ráfagas, de más de 1,5 veces sus huecos habituales entre ráfagas (las piezas de una misma ráfaga llegan con milisegundos de diferencia y no cuentan como hueco); nunca hace falta más de 8 s (`stream.start_behind`, el colchón con el que empiezan los espectadores). Al abrir el canal, mientras no se conoce su ritmo (los 20 primeros avances del directo), solo cuenta una pausa más larga que ese colchón: un emisor que manda segmentos de 6 s de golpe no sale como parado en cada uno. La línea de estado de cada 30 s (`-v`) cuenta los parones de ese intervalo (`2 stalls (7s)`), y si el canal muere o se cierra con el vídeo parado, el motivo también lleva la causa. Si Jellyfin o Dispatcharr se paran y aceclient no registra nada, el parón está después de aceclient.

aceclient también sigue las marcas de tiempo del vídeo que sale. Como cada pieza sale una sola vez y en orden, si retroceden es cosa del propio stream. Si vuelven a marcas de fotogramas que ya mandó en los últimos 300 s de stream (`stream.repeat_memory`), y además empiezan por los mismos bytes (los 184 primeros de cada fotograma, `stream.repeat_match_bytes`), es un emisor que reenvía un trozo, normalmente tras atascarse su propia fuente. Las marcas solas no bastan: un emisor que reinicia su reloj acaba pasando otra vez por marcas ya enviadas con vídeo nuevo, que no hay que quitar (`0` vuelve a comparar solo las marcas). aceclient deja fuera la repetición hasta que el stream pasa de donde iba (`the emitter re-sent 12.0s it had already sent: left out`). Los emisores suelen reenviar el trozo de golpe y seguir luego por donde iban, así que el stream debería continuar unos tantos segundos más adelante como haya retrocedido: si las piezas de la repetición ya están todas hechas, aceclient no las descarga y sigue en la que toca (`skipping pieces 1200-1219, the rest of the emitter's repeat`), y el reproductor ve el vídeo seguido, sin repetición ni espera. Si no se puede saltar, el reproductor ve una pausa, que el colchón tapa, en vez de segundos ya vistos; y una repetición más larga que ese colchón (`stream.start_behind`, o `stream.repeat_max_skip` si se fija) pasa tal cual (`too long to leave out`): quitarla dejaría al reproductor sin vídeo más tiempo del que tiene guardado. Con `stream.skip_repeats = false` solo se registran. Si vuelven a marcas nunca enviadas (el emisor cambió de fuente, con su propio reloj) pasan tal cual (`went back … to frames not seen before`). Si saltan más de 5 s hacia delante, hay un hueco (o un salto nuestro, que ya sale en su propia línea). También compara las marcas del audio con las del vídeo: si se separan más de 3 s (`stream.av_apart`), el propio stream lleva audio de un momento y vídeo de otro, normalmente tras un corte en él (`the stream's audio is 4.0s ahead of its video`), y sale otra línea cuando vuelven a ir juntos. Sigue el primer PID que lleva vídeo; si el vídeo pasa a otro PID (un emisor que reinicia con otro mux) y llevan 3 s de vídeo allí sin nada en el suyo (`stream.pid_switch`), sigue ese (`the video moved to PID 0x200`). Sin esto, todo el vídeo nuevo le parecería repetido y cerraría el canal por eso.

Un peer cuyas piezas van más de 60 s (`peers.lagging`; vuelve a contar por debajo de 45, `peers.lagging_back`, para que no entre y salga una y otra vez) por detrás de la más nueva que él mismo dice que existe (MYINFO `r`, o `lsp` en su handshake) va atrasado (está viendo un trozo viejo del canal): se le sigue pidiendo lo que tenga, pero no se usa para saber por dónde va el directo (`peer … is N pieces (S s) behind the newest one`). Si no, uno así podía decidir dónde empezar y acabar sirviendo vídeo de hace horas.

Si **solo** hay peers atrasados (un canal apagado del que algunos peers aún guardan un trozo viejo), aceclient no lo reproduce: descarga el principio para ver qué es, pero no lo manda (`not playing: only peers in time shift (2), video made 23 h ago`) y espera a un peer en directo. Si aparece, empieza desde el directo; si no, a los 20 s (`stream.start_deadline`) responde 503 y Dispatcharr puede probar otra fuente. Igual con piezas que el emisor hizo hace más de 10 min (`stream.max_age`), según su hora y la nuestra, aunque nadie diga ir atrasado; `0` lo desactiva. Una vez reproduciendo, nunca cambia a una numeración de piezas en la que solo haya peers atrasados: mejor parado que vídeo viejo. `/status` enseña la antigüedad del vídeo que sale y la de lo que manda cada peer: así se ve si un peer reenvía la hora original del emisor o la cambia.

Si un emisor solo reenvía lo que ya mandó (en bucle) durante más de `stream.dead_after` (60 s), el canal se da por muerto (`the stream has only repeated itself for 61s`): así Dispatcharr puede pasar a otra fuente del canal en vez de seguir con la misma.

## Grabar un canal

Cuando el log no basta para entender qué pasa en un canal, aceclient puede grabarlo entero. En el `config.toml` (se aplica sin reiniciar, a los canales que se abran desde entonces):

```toml
[log]
record = ["e8cd9088"]   # content ids o su principio, como los muestra /status; o ["all"]
record_minutes = 10.0   # se guardan los últimos 10 minutos de cada grabación
```

Al abrir el canal, el log avisa de dónde lo graba (`recording it in …`). Por defecto, en una carpeta `records` dentro del directorio de estado del servicio (`/var/lib/aceclient/records`), o en `aceclient-records` en el directorio actual si no hay; `log.record_dir` la cambia (con el servicio de `contrib/`, que solo puede escribir en su directorio de estado, otra carpeta necesita un `ReadWritePaths=` en el servicio). Cada vez que se abre el canal hay una carpeta, con la hora, el nombre del canal y el principio de su id (`20261210-011832 Nombre del canal e8cd9088`), y dentro:

- `transport.acelive` (el fichero del canal) e `info.json` (la versión de aceclient y los ajustes en uso);
- una carpeta por minuto, borrando las más viejas según llegan las nuevas, con `events.jsonl` (cada mensaje con cada peer en los dos sentidos, handshakes incluidos, de los PIECE solo la cabecera; cada pieza guardada; y cada línea del log del canal, también las de debug), `pieces.bin` (las piezas tal como llegaron, con su firma) y `out.ts` (exactamente lo que salió hacia el reproductor).

Ocupa unas dos veces el bitrate del canal: unos 7 GB por hora en uno de 8 Mbit/s, así que con 10 minutos, poco más de 1 GB. Si el disco se llena, la grabación se para con un aviso y el canal sigue. `uv run python contrib/record_summary.py <carpeta>` resume una grabación minuto a minuto. Lleva las direcciones de los peers y el vídeo: compártela solo con quien la vaya a mirar, no en un issue público.
