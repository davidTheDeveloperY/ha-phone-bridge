#!/bin/sh
# Builds throw-away VPN credentials, starts the VPN servers and Asterisk.
set -eu
mkdir -p /shared/rec /shared/vpn /pki /dev/net
[ -c /dev/net/tun ] || mknod /dev/net/tun c 10 200
chmod 777 /shared/rec
cd /pki
openssl req -x509 -newkey rsa:2048 -nodes -keyout ca.key -out ca.crt -days 2 -subj "/CN=test-ca" 2>/dev/null
for who in server client; do
  openssl req -newkey rsa:2048 -nodes -keyout $who.key -out $who.csr -subj "/CN=$who" 2>/dev/null
  printf 'extendedKeyUsage=%sAuth\nkeyUsage=digitalSignature,keyEncipherment\n' "$who" > $who.ext
  openssl x509 -req -in $who.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out $who.crt -days 2 -extfile $who.ext 2>/dev/null
done
cat > server.conf <<CONF
port 1194
proto udp
dev tun0
topology subnet
server 10.9.0.0 255.255.255.0
ca /pki/ca.crt
cert /pki/server.crt
key /pki/server.key
dh none
keepalive 5 20
data-ciphers AES-256-GCM:AES-128-GCM
# A server that tries to take over the client's routing and DNS:
push "redirect-gateway def1"
push "route 192.168.99.0 255.255.255.0"
push "dhcp-option DNS 10.9.0.1"
verb 3
CONF
client_file() { # name, extra lines
  { printf 'client\ndev tun\nproto udp\nremote pbx 1194\nresolv-retry infinite\nnobind\npersist-key\npersist-tun\nremote-cert-tls server\ndata-ciphers AES-256-GCM:AES-128-GCM\n%sverb 3\n' "$2"
    echo "<ca>"; cat ca.crt; echo "</ca>"
    echo "<cert>"; cat client.crt; echo "</cert>"
    echo "<key>"; cat client.key; echo "</key>"; } > "/shared/vpn/$1"
}
# Like a real provider file that routes only the PBX network:
client_file client.ovpn 'route-nopull
route 10.9.0.0 255.255.255.0
'
# A file that accepts whatever the server pushes, and asks for a default route itself:
client_file hostile.ovpn 'redirect-gateway def1
'
openvpn --config /pki/server.conf --daemon --log /var/log/openvpn.log

# WireGuard peer
umask 077
wg genkey > wg-server.key; wg pubkey < wg-server.key > wg-server.pub
wg genkey > wg-client.key; wg pubkey < wg-client.key > wg-client.pub
ip link add wg0 type wireguard
wg set wg0 listen-port 51820 private-key wg-server.key peer "$(cat wg-client.pub)" allowed-ips 10.8.0.2/32
ip address add 10.8.0.1/24 dev wg0
ip link set wg0 up
cat > /shared/vpn/wg.conf <<CONF
[Interface]
PrivateKey = $(cat wg-client.key)
Address = 10.8.0.2/24
DNS = 10.8.0.1
PostUp = touch /tmp/postup-was-executed

[Peer]
PublicKey = $(cat wg-server.pub)
Endpoint = pbx:51820
AllowedIPs = 0.0.0.0/0, 10.8.0.0/24
PersistentKeepalive = 15
CONF
chmod 644 /shared/vpn/*
umask 022  # recordings must be readable by the test runner
exec asterisk -f
