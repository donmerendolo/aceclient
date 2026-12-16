# Docker

La imagen es `ghcr.io/donmerendolo/aceclient` (`:latest` o una versión, como `:0.1.0`), para `amd64` y `arm64`. Lleva solo Python y aceclient, corre como un usuario sin privilegios (uid 10001) y arranca el servidor HTTP en el puerto 6878, en todas las interfaces del contenedor:

```bash
docker run -d --name aceclient -p 127.0.0.1:6878:6878 \
  --read-only --cap-drop ALL --security-opt no-new-privileges \
  -v ./config:/etc/aceclient:ro \
  -v aceclient-state:/var/lib/aceclient \
  ghcr.io/donmerendolo/aceclient
# http://127.0.0.1:6878/ace/getstream?id=<content_id>
```

Así, sin VPN, todo el tráfico de aceclient sale por tu conexión de casa y tu IP queda a la vista de todos los peers. Para sacarlo por una VPN, mira [Con VPN](#con-vpn-gluetun).

## Configuración y estado

- La configuración es opcional. Si la carpeta montada en `/etc/aceclient` tiene un `config.toml`, aceclient lo lee sin pasarle nada más: `-v ./config:/etc/aceclient:ro`. Monta la **carpeta**, no el fichero suelto: Docker fija un fichero montado al que había al arrancar, y muchos editores y herramientas guardan escribiendo uno nuevo encima, así que el contenedor no vería los cambios y aceclient no lo recargaría. Las claves obsoletas o un error al recargarlo salen en el log y arriba en `/status`.
- `/var/lib/aceclient` guarda lo que aceclient aprende entre reinicios: los transport files, los ids ya resueltos y los peers buenos. Con un volumen con nombre no hay que hacer nada. Con una carpeta del host, tiene que ser del uid 10001: `sudo chown 10001:10001 carpeta`.
- `docker logs aceclient` muestra el log, y la imagen comprueba su propia salud pidiendo `/status.json`.

## Con VPN (gluetun)

La imagen no lleva VPN dentro. Para eso está [gluetun](https://github.com/qdm12/gluetun), un contenedor de VPN con kill switch que soporta ProtonVPN y muchos otros proveedores. aceclient se ejecuta dentro de la red de gluetun (`network_mode: service:gluetun`), así que no tiene otra salida que el túnel: si la VPN se cae, aceclient se queda sin red en vez de salir por tu conexión.

Este `compose.yaml` es el equivalente del servicio de systemd de [VPN y servicio](vpn.md), con ProtonVPN y port forwarding:

```yaml
services:
  gluetun:
    image: qmcgaw/gluetun:v3.41.3
    cap_add: [NET_ADMIN]
    devices: [/dev/net/tun:/dev/net/tun]
    environment:
      VPN_SERVICE_PROVIDER: protonvpn
      VPN_TYPE: wireguard
      WIREGUARD_PRIVATE_KEY: ${WIREGUARD_PRIVATE_KEY}  # de un fichero .env, no aquí
      SERVER_COUNTRIES: Spain
      PORT_FORWARD_ONLY: "on"       # solo servidores con port forwarding
      VPN_PORT_FORWARDING: "off"    # lo pide aceclient (vpn.port_forwarding)
      FIREWALL_VPN_INPUT_PORTS: "8621"  # vpn.listen_port: los peers entrantes
    ports:
      - 127.0.0.1:6878:6878         # o la IP de esta máquina en tu LAN
    restart: unless-stopped

  aceclient:
    image: ghcr.io/donmerendolo/aceclient:latest
    network_mode: service:gluetun
    depends_on: [gluetun]
    volumes:
      - ./config:/etc/aceclient:ro  # la carpeta con config.toml, no el fichero
      - aceclient-state:/var/lib/aceclient
    read_only: true
    cap_drop: [ALL]
    security_opt: [no-new-privileges:true]
    restart: unless-stopped

volumes:
  aceclient-state:
```

Y en `config/config.toml`:

```toml
[vpn]
source = "10.2.0.2"        # la dirección del túnel de ProtonVPN en gluetun
port_forwarding = true
gateway = "10.2.0.1"
listen_port = 8621         # el mismo que FIREWALL_VPN_INPUT_PORTS
```

- La clave de WireGuard es la de una configuración generada en la web de Proton con **NAT-PMP (Port Forwarding)** activado (ver [VPN y servicio](vpn.md#peers-entrantes-por-la-vpn-port-forwarding-de-protonvpn)). Ponla en un fichero `.env` junto al `compose.yaml` (`WIREGUARD_PRIVATE_KEY=...`), con permisos `600`.
- gluetun no deja salir nada a tu LAN. Si tus listas M3U están en otra máquina de la LAN, añade su red a gluetun: `FIREWALL_OUTBOUND_SUBNETS: 192.168.1.0/24`. `127.0.0.1` es el propio contenedor, no el host.
- Dispatcharr llega a aceclient por el puerto publicado en gluetun. Si va en el mismo `compose.yaml` o en la misma red de Docker, usa `http://gluetun:6878` y no publiques el puerto.
- Si tu VPN no es ProtonVPN, la [documentación de gluetun](https://github.com/qdm12/gluetun-wiki) dice qué variables usar. Sin port forwarding, quita `vpn.port_forwarding` y `vpn.gateway` del `config/config.toml`.

**Cuidado con los puertos publicados:** Docker los abre saltándose ufw. `-p 6878:6878` deja aceclient accesible desde cualquier red que llegue a la máquina, aunque ufw diga lo contrario. Publícalo siempre en una IP concreta (`127.0.0.1:6878:6878`, o la IP de la máquina en tu LAN).

## Docker frente al servicio de systemd

Con el `compose.yaml` de arriba, los dos están igual de protegidos en lo importante:

| | Servicio de systemd | Docker con gluetun |
|---|---|---|
| Usuario | `aceclient`, sin privilegios | uid 10001, sin privilegios |
| Ficheros que puede ver | todo el sistema, en solo lectura; nada de `/home` | solo los de su imagen, en solo lectura |
| Capacidades del kernel | ninguna | ninguna (`cap_drop: [ALL]`) |
| Llamadas al sistema | solo las de un servicio normal (`SystemCallFilter`) | el filtro por defecto de Docker, algo más permisivo |
| Sale solo por el túnel | el firewall de `contrib/aceclient.nft` | el kill switch de gluetun |
| DNS | el de la VPN, por el túnel | el de gluetun, por el túnel |
| Tu LAN | bloqueada en los dos sentidos, salvo las IPs que permitas | bloqueada hacia fuera; hacia dentro, quien llegue al puerto publicado |
| Quién lleva la VPN | `wg-quick`, como root, en el host | gluetun, con `NET_ADMIN`, en su contenedor |

Las diferencias:

- **Docker aísla mejor los ficheros:** el contenedor no ve nada del host salvo lo que montas.
- **systemd filtra mejor la red:** decide IP a IP quién puede conectarse a aceclient, mientras que con Docker el puerto publicado está abierto a todo lo que llegue a esa IP de la máquina.
- **Con Docker confías en dos piezas más:** gluetun, de un tercero y con permisos de red sobre su contenedor (fija su versión, como en el ejemplo), y el demonio de Docker, que corre como root. Quien esté en el grupo `docker` es root en la práctica.
- Los dos comparten el kernel del host: un fallo del kernel afecta igual a ambos.

Si ya tienes el servicio de systemd funcionando, no ganas seguridad pasándote a Docker. Docker es más fácil de montar y de mover a otra máquina, y es lo natural si Dispatcharr ya va en Docker.
