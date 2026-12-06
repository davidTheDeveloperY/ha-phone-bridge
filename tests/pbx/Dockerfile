# Test PBX: Asterisk + OpenVPN server + WireGuard peer. For the test suite only.
FROM alpine:3.23
RUN apk add --no-cache asterisk openvpn openssl wireguard-tools-wg iproute2
COPY asterisk.conf logger.conf pjsip.conf extensions.conf modules.conf /etc/asterisk/
RUN mkdir -p /var/lib/asterisk /var/spool/asterisk /var/log/asterisk /var/run/asterisk
COPY start.sh /start.sh
RUN chmod +x /start.sh
CMD ["/start.sh"]
