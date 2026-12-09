"""MQTT link to Home Assistant: status entities, and optionally commands.

The broker comes from the `mqtt` options when a host is set there, otherwise
from the Supervisor (for example its Mosquitto app). Without a broker the app
still places and answers calls; it just has no status entities.

Commands (the same JSON objects that `hassio.app_stdin` carries) are accepted
on the topic `phone_bridge/command` when enabled: always in standalone mode,
where there is no other way in, and under the Supervisor only if
`mqtt.commands` is true. Retained messages are ignored, so an old command can
never fire again after a reconnect.
"""

from __future__ import annotations

import json
import logging
import threading

from . import __version__

_LOG = logging.getLogger("phone_bridge.mqtt")

BASE = "phone_bridge"
AVAILABILITY = f"{BASE}/availability"
STATE = f"{BASE}/state"
COMMAND = f"{BASE}/command"
_MAX_COMMAND_BYTES = 16384
_RETRY_SECONDS = 60


def discovery_messages(vpn_enabled: bool) -> dict[str, dict]:
    device = {
        "identifiers": [BASE],
        "name": "Phone Bridge",
        "manufacturer": "Phone Bridge app",
        "model": "SIP extension",
        "sw_version": __version__,
    }
    common = {"availability_topic": AVAILABILITY, "state_topic": STATE, "device": device}
    messages = {
        f"homeassistant/binary_sensor/{BASE}/registered/config": {
            **common,
            "name": "Registered",
            "unique_id": f"{BASE}_registered",
            "device_class": "connectivity",
            "value_template": "{{ 'ON' if value_json.registered else 'OFF' }}",
        },
        f"homeassistant/sensor/{BASE}/call/config": {
            **common,
            "name": "Call",
            "unique_id": f"{BASE}_call",
            "icon": "mdi:phone",
            "device_class": "enum",
            "options": ["idle", "dialing", "ringing", "in_call"],
            "value_template": "{{ value_json.call_state }}",
            "json_attributes_topic": STATE,
            "json_attributes_template": (
                "{{ {'direction': value_json.direction, 'number': value_json.number,"
                " 'name': value_json.name} | tojson }}"
            ),
        },
    }
    if vpn_enabled:
        messages[f"homeassistant/binary_sensor/{BASE}/vpn/config"] = {
            **common,
            "name": "VPN",
            "unique_id": f"{BASE}_vpn",
            "device_class": "connectivity",
            "entity_category": "diagnostic",
            "value_template": "{{ 'ON' if value_json.vpn else 'OFF' }}",
        }
    return messages


class MqttStatus:
    """Publishes the bridge status; connects in the background and retries."""

    def __init__(self, ha, vpn_enabled: bool, settings=None, on_command=None):
        self._ha = ha
        self._vpn_enabled = vpn_enabled
        self._settings = settings  # config.MqttConfig, or None
        self._on_command = on_command
        wanted = getattr(settings, "commands", None)
        standalone = bool(getattr(ha, "standalone", False))
        self.commands_enabled = bool(on_command) and (standalone if wanted is None else bool(wanted))
        self._client = None
        self._last: dict = {}
        self._lock = threading.Lock()
        self._stopped = threading.Event()
        self._warned = False

    def start(self) -> None:
        threading.Thread(target=self._connect_loop, name="mqtt", daemon=True).start()

    def _connect_loop(self) -> None:
        try:
            import paho.mqtt.client as paho
        except ImportError:
            _LOG.info("MQTT library not installed; no status entities")
            return
        while not self._stopped.is_set():
            service = self._broker()
            if service:
                try:
                    self._connect(paho, service)
                    return
                except OSError as err:
                    _LOG.warning("MQTT broker not reachable (%s); will retry", err)
            elif not self._warned:
                self._warned = True
                if getattr(self._ha, "standalone", False):
                    _LOG.warning(
                        "No MQTT broker configured (option mqtt.host): Home Assistant cannot send "
                        "commands to this container and there are no status entities"
                    )
                    return
                _LOG.info(
                    "No MQTT broker offered by Home Assistant; status entities are off "
                    "(calls and events work without it)"
                )
            self._stopped.wait(_RETRY_SECONDS)

    def _broker(self) -> dict | None:
        settings = self._settings
        if settings is not None and settings.host:
            return {
                "host": settings.host,
                "port": settings.port,
                "username": settings.username,
                "password": settings.password,
                "ssl": settings.ssl,
            }
        return self._ha.mqtt_service()

    def _connect(self, paho, service: dict) -> None:
        if hasattr(paho, "CallbackAPIVersion"):  # paho-mqtt 2.x
            client = paho.Client(paho.CallbackAPIVersion.VERSION1, client_id=BASE)
        else:
            client = paho.Client(client_id=BASE)
        if service.get("username"):
            client.username_pw_set(service["username"], service.get("password") or "")
        if service.get("ssl"):
            client.tls_set()
        client.will_set(AVAILABILITY, "offline", qos=1, retain=True)
        client.on_connect = self._on_connect
        client.on_message = self._on_message
        client.reconnect_delay_set(min_delay=2, max_delay=60)
        client.connect(service["host"], int(service.get("port") or 1883), keepalive=60)
        client.loop_start()
        self._client = client

    def _on_connect(self, client, _userdata, _flags, rc) -> None:
        if rc != 0:
            _LOG.warning("MQTT connection refused (code %s)", rc)
            return
        _LOG.info("MQTT connected; status entities published")
        if self.commands_enabled:
            client.subscribe(COMMAND, qos=1)
            _LOG.info("Commands are accepted on the MQTT topic %s", COMMAND)
        for topic, payload in discovery_messages(self._vpn_enabled).items():
            client.publish(topic, json.dumps(payload), qos=1, retain=True)
        client.publish(AVAILABILITY, "online", qos=1, retain=True)
        with self._lock:
            last = dict(self._last)
        if last:
            client.publish(STATE, json.dumps(last), qos=1, retain=True)

    def _on_message(self, _client, _userdata, message) -> None:
        if message.topic != COMMAND or not self.commands_enabled or self._on_command is None:
            return
        if message.retain:
            _LOG.warning("Ignoring a retained command on %s (publish commands without retain)", COMMAND)
            return
        if len(message.payload) > _MAX_COMMAND_BYTES:
            _LOG.warning("Ignoring an oversized command on %s", COMMAND)
            return
        try:
            command = json.loads(message.payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            _LOG.warning("Ignoring a command on %s that is not valid JSON", COMMAND)
            return
        self._on_command(command)

    def publish(self, status: dict) -> None:
        with self._lock:
            if status == self._last:
                return
            self._last = dict(status)
        client = self._client
        if client is not None:
            client.publish(STATE, json.dumps(status), qos=1, retain=True)

    def stop(self) -> None:
        self._stopped.set()
        client = self._client
        if client is not None:
            try:
                client.publish(AVAILABILITY, "offline", qos=1, retain=True).wait_for_publish(2)
            except (RuntimeError, ValueError):
                pass
            client.loop_stop()
            client.disconnect()
