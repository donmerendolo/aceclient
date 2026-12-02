# Seguridad

aceclient habla con desconocidos: peers de la red de Ace Stream, trackers, servidores de resolución y, en modo servidor, cualquiera que llegue a su puerto HTTP. Un fallo en cómo trata lo que le mandan puede afectar a quien lo usa.

*English: report vulnerabilities privately through the link below, never in a public issue.*

## Cómo avisar

**No abras un issue público.** Usa un [aviso de seguridad privado](https://github.com/donmerendolo/aceclient/security/advisories/new) en GitHub: solo lo ve el mantenedor.

Incluye:

- qué pasa y qué permite a quien lo aprovecha;
- cómo reproducirlo, con el ejemplo más pequeño que puedas;
- la versión (`aceclient --version`) y el sistema operativo.

Responderé en un plazo de 7 días. Si no, insiste: puede que se haya perdido.

## Versiones con arreglos

Solo la última versión publicada.

## Qué entra

- El código de aceclient: lo que hace con los mensajes de los peers, las respuestas de trackers y de `torrentstream`, los `.acelive`, las listas M3U y las peticiones a su servidor HTTP.
- Lo que hay en `contrib/`: el servicio de systemd, el firewall y los scripts.

## Qué no entra

- Ace Stream: su engine, sus servidores y su red. Eso es cosa de sus autores.
- El contenido de los canales.
- Exponer el servidor HTTP o `/status` fuera de tu red: por defecto solo escucha en `127.0.0.1`.
