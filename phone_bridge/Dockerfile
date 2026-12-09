# Home Assistant app: Phone Bridge
# https://developers.home-assistant.io/docs/apps/configuration#app-dockerfile
FROM ghcr.io/home-assistant/base:3.23

# SIP stack (PJSIP with its Python bindings), audio decoding, VPN clients.
RUN apk add --no-cache \
        ffmpeg \
        iproute2 \
        openvpn \
        py3-paho-mqtt \
        py3-pjsua \
        py3-yaml \
        python3 \
        wireguard-tools-wg

COPY rootfs /
RUN chmod a+x /run.sh

# S6_KILL_GRACETIME: time the app gets on stop to hang up, unregister from the
# PBX and close the VPN, in that order.
ENV PYTHONPATH=/opt/phone_bridge \
    PYTHONDONTWRITEBYTECODE=1 \
    S6_KILL_GRACETIME=8000

CMD [ "/run.sh" ]

ARG BUILD_VERSION=dev
LABEL \
    io.hass.version="${BUILD_VERSION}" \
    io.hass.type="app" \
    io.hass.arch="aarch64|amd64" \
    org.opencontainers.image.title="Home Assistant App: Phone Bridge" \
    org.opencontainers.image.description="Makes Home Assistant a SIP extension of your PBX: place and receive calls, DTMF codes, live camera audio." \
    org.opencontainers.image.licenses="GPL-3.0-or-later"
