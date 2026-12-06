"""Small client for the Home Assistant Core API through the Supervisor proxy."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import urllib.error
import urllib.request
from pathlib import Path

_LOG = logging.getLogger("phone_bridge.ha")

# Only these states of a block entity allow calls; anything else blocks them.
CLEAR_STATES = {"off", "not_home", "false"}


class HaError(RuntimeError):
    pass


class HomeAssistant:
    def __init__(self, base_url: str | None = None, token: str | None = None, timeout: float = 10):
        self.supervisor_url = (base_url or os.environ.get("PHONE_BRIDGE_SUPERVISOR_URL") or "http://supervisor").rstrip(
            "/"
        )
        self.token = token if token is not None else os.environ.get("SUPERVISOR_TOKEN", "")
        self.timeout = timeout

    # -- low level -------------------------------------------------------

    def _request(self, method: str, path: str, body: dict | None = None, raw: bool = False):
        url = f"{self.supervisor_url}{path}"
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Authorization", f"Bearer {self.token}")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = response.read()
        except urllib.error.HTTPError as err:
            raise HaError(f"{method} {path}: HTTP {err.code}") from err
        except (urllib.error.URLError, OSError) as err:
            raise HaError(f"{method} {path}: {err}") from err
        if raw:
            return payload
        return json.loads(payload) if payload else None

    # -- Home Assistant Core --------------------------------------------

    def fire_event(self, event_type: str, data: dict) -> bool:
        try:
            self._request("POST", f"/core/api/events/{event_type}", data)
            return True
        except HaError as err:
            _LOG.warning("Could not send event %s to Home Assistant: %s", event_type, err)
            return False

    def state(self, entity_id: str) -> str | None:
        """State of an entity, or None when it cannot be read."""
        try:
            return str(self._request("GET", f"/core/api/states/{entity_id}")["state"])
        except (HaError, KeyError, TypeError) as err:
            _LOG.warning("Could not read %s: %s", entity_id, err)
            return None

    def blocked_by(self, entities: tuple[str, ...]) -> str | None:
        """Name of the entity that blocks calls right now, or None.

        Fails closed: an entity that cannot be read, or whose state is not a
        clear "off", blocks calls.
        """
        for entity in entities:
            state = self.state(entity)
            if state is None or state.lower() not in CLEAR_STATES:
                return f"{entity} ({state if state is not None else 'unreadable'})"
        return None

    def tts_audio(self, engine: str, message: str, language: str, cache_dir: Path) -> Path:
        """Ask Home Assistant to synthesize speech and download the audio file."""
        if not engine:
            raise HaError("no text-to-speech engine: set tts_engine in the app options")
        body: dict = {"engine_id": engine, "message": message, "cache": True}
        if language:
            body["language"] = language
        result = self._request("POST", "/core/api/tts_get_url", body)
        path = (result or {}).get("path") or ""
        if not path.startswith("/api/"):
            raise HaError("Home Assistant returned no text-to-speech URL")
        audio = self._request("GET", f"/core{path}", raw=True)
        if not audio:
            raise HaError("Home Assistant returned an empty text-to-speech file")
        cache_dir.mkdir(parents=True, exist_ok=True)
        suffix = Path(path).suffix or ".mp3"
        name = hashlib.sha256(f"{engine}|{language}|{message}".encode()).hexdigest()[:24]
        target = cache_dir / f"tts-{name}{suffix}"
        target.write_bytes(audio)
        return target

    # -- Supervisor ------------------------------------------------------

    def save_app_option(self, key: str, value: object, options_path: Path | None = None) -> None:
        """Change one of this app's own options (kept by the Supervisor)."""
        from .config import OPTIONS_PATH

        try:
            options = json.loads((options_path or OPTIONS_PATH).read_text(encoding="utf-8"))
        except (OSError, ValueError) as err:
            raise HaError(f"cannot read the current options: {err}") from err
        options[key] = value
        self._request("POST", "/addons/self/options", {"options": options})

    def mqtt_service(self) -> dict | None:
        """Broker details from the Supervisor, or None when MQTT is not available."""
        try:
            result = self._request("GET", "/services/mqtt")
        except HaError:
            return None
        data = (result or {}).get("data") or {}
        return data if data.get("host") else None
