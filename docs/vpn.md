# VPN, port forwarding y servicio aislado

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

- escucha en un puerto local de `vpn.source` y pide a la pasarela de la VPN (`vpn.gateway`, en Proton `10.2.0.1`) por NAT-PMP un puerto público reenviado a ese puerto local; lo renueva a mitad del tiempo que concede la pasarela (aceclient pide 60 s, `vpn.mapping_lifetime`, así que cada 30 s). (La guía de Proton pide el puerto interno 1, pero entonces Proton reenvía de verdad al puerto 1, donde no escucha nadie: hay que pedir el puerto donde se escucha);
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

También puedes clonar desde una copia local tuya en vez de GitHub (`sudo git clone ~/aceclient /opt/aceclient`); entonces, para actualizar, haz `git pull` primero en ella. Antes, ajusta en `aceclient.nft` la interfaz, el puerto, tu LAN y la marca (la de `FwMark`, en hexadecimal), en `/etc/wireguard/` añade `FwMark` y la regla `to 10.2.0.1` (sección anterior), y en `aceclient.service` el `After=` del túnel y la lista `IPAddressAllow`. El Python va dentro de `/opt/aceclient/.python` (`UV_PYTHON_INSTALL_DIR`) porque el que uv instala normalmente vive en el home de quien lo ejecuta, y el servicio no ve ningún home. `sudo nft list table inet aceclient` muestra las reglas, con contadores de lo que han bloqueado. Hace falta el comando `nft` (`sudo apt install nftables`); no actives `nftables.service`, porque su `/etc/nftables.conf` empieza borrando todas las reglas, también las de ufw.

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
