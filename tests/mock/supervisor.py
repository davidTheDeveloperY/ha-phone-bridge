"""Stand-in for the Supervisor / Home Assistant Core API used by the tests.

The test runner controls and reads it over HTTP under /test/ (kept in memory).
"""

import io
import json
import math
import struct
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STATE = {"states": {}, "events": [], "tts": [], "mqtt": False, "app_options": None, "prefixes": []}


def core_path(path):
    """Normalize a Core API path and remember how it was addressed.

    Under the Supervisor the app uses /core/api/...; standalone it talks to
    Home Assistant directly at /api/... . Both are served, and recorded.
    """
    if path.startswith("/api/"):
        STATE["prefixes"].append("api")
        return "/core" + path
    if path.startswith("/core/api/"):
        STATE["prefixes"].append("core")
    return path


def tone_wav(freq=600, seconds=2.0, rate=22050):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(
            b"".join(
                struct.pack("<h", int(12000 * math.sin(2 * math.pi * freq * i / rate)))
                for i in range(int(rate * seconds))
            )
        )
    return buf.getvalue()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body=b"", ctype="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self):
        if self.headers.get("Authorization") == "Bearer test-token":
            return True
        self._send(401, {"message": "unauthorized"})
        return False

    def _body(self):
        return json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0)) or 0) or b"{}")

    def do_GET(self):
        if self.path.startswith("/test/"):
            self._send(200, STATE.get(self.path.rsplit("/", 1)[1], []))
            return
        if not self._authorized():
            return
        self.path = core_path(self.path)
        if self.path.rstrip("/") == "/core/api":
            self._send(200, {"message": "API running."})
        elif self.path.startswith("/core/api/states/"):
            entity = self.path.rsplit("/", 1)[1]
            if entity in STATE["states"]:
                self._send(200, {"entity_id": entity, "state": STATE["states"][entity]})
            else:
                self._send(404, {"message": "Entity not found."})
        elif self.path.startswith("/core/api/tts_proxy/"):
            self._send(200, tone_wav(), "audio/wav")
        elif self.path == "/services/mqtt":
            if STATE["mqtt"]:
                self._send(
                    200,
                    {
                        "result": "ok",
                        "data": {"host": "mqtt", "port": 1883, "username": "", "password": "", "ssl": False},
                    },
                )
            else:
                self._send(400, {"result": "error", "message": "Service not enabled"})
        else:
            self._send(404, {})

    def do_POST(self):
        if self.path.startswith("/test/"):
            STATE[self.path.rsplit("/", 1)[1]] = self._body()
            self._send(200, {})
            return
        if not self._authorized():
            return
        self.path = core_path(self.path)
        body = self._body()
        if self.path.startswith("/core/api/events/"):
            STATE["events"].append({"event_type": self.path.rsplit("/", 1)[1], "data": body})
            self._send(200, {"message": "Event fired."})
        elif self.path == "/addons/self/options":
            STATE["app_options"] = body.get("options")
            self._send(200, {"result": "ok", "data": {}})
        elif self.path == "/core/api/tts_get_url":
            STATE["tts"].append(body)
            self._send(200, {"url": "http://ha.invalid/api/tts_proxy/test.wav", "path": "/api/tts_proxy/test.wav"})
        else:
            self._send(404, {})


ThreadingHTTPServer(("0.0.0.0", 80), Handler).serve_forever()
