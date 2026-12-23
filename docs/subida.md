# Subida a otros peers

aceclient sube lo que descarga, como el motor oficial: los peers oficiales cortan antes a quien no sube (ver [abajo](#por-qué-importa-subir)), y cuantos más peers tengan el directo, mejor llega a todos. Con `[upload] enabled = true` (por defecto):

- guarda los últimos `upload.keep` segundos de piezas completas (30, y como mínimo `stream.start_behind` o, si un reproductor va más atrasado, lo que le quede por recibir: ya están en memoria para los espectadores; con 0, ninguno; memoria: esos segundos por el bitrate, 30 MB en un canal de 8 Mbit/s), con su firma y la hora a la que las hizo el emisor, tal como llegaron;
- las anuncia: BITFIELD al conectar, HAVE por cada pieza nueva y LOST por cada una que sale de la caché. A quien le pide una pieza que no tiene le responde también con LOST, como el motor oficial, para que la pida enseguida a otro;
- deja descargar (UNCHOKE) a los peers interesados según `upload.slots`. Con `0` (por defecto, automático), el número de plazas se ajusta cada 10 s (entre 1 y `peers.max_peers`): sube de una en una mientras haya peers esperando y la mediana móvil del tiempo de servicio de chunks vaya holgada, y recorta de forma multiplicativa (×0,8, dejando margen del 10 % sobre el bitrate real del canal para picos VBR y reparto justo entre varios canales) si se acumula cola o salta `upload.max_rate`, sin dejarse engañar por un único peer lento. Las plazas priorizan a quien nos envía datos y a los peers que ya están descargando de nosotros sin atascarse (los ociosos ceden el sitio), reservando plazas optimistas dinámicas (`max(1, plazas // 4)` cuando hay cola) para dar entrada a recién llegados. Con un entero > 0 fija ese número de plazas con el reparto clásico de BitTorrent (el `Choker` de BitTornado con su método 1). En cualquier caso, las plazas se reconsideran cada 10 s, no cada segundo: una plaza que queda libre se llena al momento, pero no saltan de un peer a otro por una pequeña diferencia (al perder la plaza, un peer pierde sus peticiones pendientes). A los demás los mantiene en espera (CHOKE);
- atiende sus REQUEST solo de piezas que tiene, como mucho 256 en cola por peer, y responde con PIECE;
- `upload.max_rate` limita la subida de todos los canales juntos en KB/s (0: sin límite). Sin límite, cada peer pide más o menos al ritmo del directo, así que la subida ronda `slots` veces el bitrate del canal.

Sin port forwarding también sube, pero solo a los peers a los que nos conectamos nosotros. La línea de estado lo muestra (`up 105 KB/s to 2`) y la lista de peers dice cuánto se ha mandado a cada uno (`sent … KB`). Probado en el laboratorio: un cliente oficial que solo podía conseguir el directo a través de aceclient lo descargó entero de él, y un segundo aceclient en la misma situación sacó una salida idéntica byte a byte a la fuente.

## Cuánto se sube, medido

En dos partidos grabados el 18 de diciembre de 2026 (muestras de 5 a 7 minutos, 125 y 186 peers vistos, `slots = 20`):

- Del emisor salió casi todo lo que bajó aceclient (el 98 % y el 76 %), porque pide cada pieza en cuanto alguien la anuncia, y el primero es el emisor. A cambio subió 2 y 3,7 veces lo que bajó: por cada copia que le pide al emisor, reparte entre dos y cuatro.
- Otro peer tiene la pieza unos 0,2-0,5 s después que el emisor. Esperar a pedírsela a él le ahorraría esa copia al emisor, pero aceclient la anunciaría más tarde (ahora tarda unos 0,3 s) y repartiría menos.
- Casi todo se sube a peers que acaban de llegar o que van justos. Hasta que alguien pide no se sube nada: en uno de los partidos, los tres primeros minutos. En un canal con tres o cuatro peers, cada uno se sirve del emisor y casi nadie pide.

## Por qué importa subir

Lo que sigue sale de leer el código del motor oficial (3.2.11), no de medirlo:

- Un cliente oficial con más conexiones de las que quiere cierra, cada cierto tiempo y como mucho 10 a la vez, primero las que no usa ninguno de los dos lados y luego las de peers que dicen en su MYINFO que suben menos de 1000 B/s. Solo lo hace cuando todas llevan al menos 30 s.
- El emisor y los nodos de soporte de Ace, cuando ya tienen todas las conexiones que admiten, solo se quedan con un peer nuevo si dice subir mucho, o lo dejan 60 s a prueba (como mucho 5 a la vez). Si en ese tiempo no ha subido lo bastante, lo echan con una lista de peers (PEERS) y un CLOSE, y no lo vuelven a aceptar en una hora.
- Los nodos de arranque, que dan los primeros datos a quien acaba de llegar, cortan las conexiones que llevan 10 s sin interés y, en cualquier caso, a los 120 s.

aceclient dice en MYINFO lo que sube de verdad: la velocidad de ahora, el pico de la sesión del canal (`e`) y el pico real de los últimos 7 días UTC, de todos los canales juntos (`d`), sin pasar de `upload.max_rate`; con la subida desactivada, los picos van a 0 ([claves de MYINFO](protocolo.md#claves-de-myinfo)). Sin port forwarding sube poco, así que es de los primeros en caer cuando sobran conexiones.
