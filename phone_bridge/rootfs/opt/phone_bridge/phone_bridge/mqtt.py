"""Optional status entities in Home Assistant through MQTT discovery.

Used only when the Supervisor offers an MQTT broker (for example the Mosquitto
app). Without one the app works the same; it just has no status entities.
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

    def __init__(self, ha, vpn_enabled: bool):
        self._ha = ha
        self._vpn_enabled = vpn_enabled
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
            service = self._ha.mqtt_service()
            if service:
                try:
                    self._connect(paho, service)
                    return
                except OSError as err:
                    _LOG.warning("MQTT broker not reachable (%s); will retry", err)
            elif not self._warned:
                self._warned = True
                _LOG.info(
                    "No MQTT broker offered by Home Assistant; status entities are off "
                    "(calls and events work without it)"
                )
            self._stopped.wait(_RETRY_SECONDS)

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
        client.reconnect_delay_set(min_delay=2, max_delay=60)
        client.connect(service["host"], int(service.get("port") or 1883), keepalive=60)
        client.loop_start()
        self._client = client

    def _on_connect(self, client, _userdata, _flags, rc) -> None:
        if rc != 0:
            _LOG.warning("MQTT connection refused (code %s)", rc)
            return
        _LOG.info("MQTT connected; status entities published")
        for topic, payload in discovery_messages(self._vpn_enabled).items():
            client.publish(topic, json.dumps(payload), qos=1, retain=True)
        client.publish(AVAILABILITY, "online", qos=1, retain=True)
        with self._lock:
            last = dict(self._last)
        if last:
            client.publish(STATE, json.dumps(last), qos=1, retain=True)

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
