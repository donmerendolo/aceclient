# Subida a otros peers

aceclient sube lo que descarga, como el motor oficial: los peers oficiales cortan antes a quien no sube (ver [abajo](#por-qué-importa-subir)), y cuantos más peers tengan el directo, mejor llega a todos. Con `[upload] enabled = true` (por defecto):

- guarda los últimos `upload.keep` segundos de piezas completas (30; memoria: esos segundos por el bitrate, 30 MB en un canal de 8 Mbit/s), con su firma y la hora a la que las hizo el emisor, tal como llegaron;
- las anuncia: BITFIELD al conectar, HAVE por cada pieza nueva y LOST por cada una que sale de la caché. A quien le pide una pieza que no tiene le responde también con LOST, como el motor oficial, para que la pida enseguida a otro;
- deja descargar (UNCHOKE) a `upload.slots` peers interesados (4): todas las plazas menos una a los que más nos están mandando ahora (velocidad de los últimos segundos, al menos `upload.min_rate`, 1 KB/s), y esa, más las que sobren, por turnos entre el resto, pasando al siguiente cada `upload.optimistic_every` (30 s), para que los recién llegados puedan demostrar si devuelven algo. Es el reparto clásico de BitTorrent (el `Choker` de BitTornado con su método 1). El motor oficial, según su código (sin medir), usa por defecto otro: da las plazas a los peers que más le descargan a él. Las plazas se reconsideran cada `upload.rechoke_every` (10 s), no cada segundo: una plaza que queda libre se llena al momento, pero no saltan de un peer a otro por una pequeña diferencia (al perder la plaza, un peer pierde sus peticiones pendientes). A los demás los mantiene en espera (CHOKE);
- atiende sus REQUEST solo de piezas que tiene, como mucho 256 en cola por peer, y responde con PIECE;
- `upload.max_rate` limita la subida de todos los canales juntos en KB/s (0: sin límite). Sin límite, cada peer pide más o menos al ritmo del directo, así que la subida ronda `slots` veces el bitrate del canal.

Sin port forwarding también sube, pero solo a los peers a los que nos conectamos nosotros. La línea de estado lo muestra (`up 105 KB/s to 2`) y la lista de peers dice cuánto se ha mandado a cada uno (`sent … KB`). Probado en el laboratorio: un cliente oficial que solo podía conseguir el directo a través de aceclient lo descargó entero de él, y un segundo aceclient en la misma situación sacó una salida idéntica byte a byte a la fuente.

## Por qué importa subir

Lo que sigue sale de leer el código del motor oficial (3.2.11), no de medirlo:

- Un cliente oficial con más conexiones de las que quiere cierra, cada cierto tiempo y como mucho 10 a la vez, primero las que no usa ninguno de los dos lados y luego las de peers que dicen en su MYINFO que suben menos de 1000 B/s. Solo lo hace cuando todas llevan al menos 30 s.
- El emisor y los nodos de soporte de Ace, cuando ya tienen todas las conexiones que admiten, solo se quedan con un peer nuevo si dice subir mucho, o lo dejan 60 s a prueba (como mucho 5 a la vez). Si en ese tiempo no ha subido lo bastante, lo echan con una lista de peers (PEERS) y un CLOSE, y no lo vuelven a aceptar en una hora.
- Los nodos de arranque, que dan los primeros datos a quien acaba de llegar, cortan las conexiones que llevan 10 s sin interés y, en cualquier caso, a los 120 s.

aceclient dice en MYINFO lo que sube de verdad. Sin port forwarding sube poco, así que es de los primeros en caer cuando sobran conexiones.
