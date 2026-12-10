#!/usr/bin/env python3
"""End-to-end tests for the Phone Bridge app.

Builds the app image, starts a test bench with Docker Compose (Asterisk with an
OpenVPN server and a WireGuard peer, a mock Home Assistant API, an MQTT broker
and go2rtc serving a "camera" that plays a 1000 Hz tone), then runs the app
against it the way Home Assistant would: options in /data/options.json and
commands on stdin. What a phone hears is recorded by Asterisk and checked by
looking for the expected tone frequencies.

    python3 run_tests.py            # everything
    python3 run_tests.py direct     # one group: direct, openvpn, hostile, wireguard

Needs Docker with Compose. Nothing outside Docker is touched.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP_DIR = HERE.parent.parent / "phone_bridge"
if not APP_DIR.is_dir():  # layout of the published repository
    APP_DIR = HERE.parent / "phone_bridge"
IMAGE = "phone-bridge:test"
PROJECT = "phone-bridge-test"
NETWORK = f"{PROJECT}_bench"
APP_NAME = "phone-bridge-test-app"
BLOCK_ENTITY = "binary_sensor.do_not_call"

# A new, empty folder for every run (inside $SHARED when that is set).
SHARED = Path(tempfile.mkdtemp(prefix="phone-bridge-bench-", dir=os.environ.get("SHARED") or None))
os.chmod(SHARED, 0o755)
ENV = {**os.environ, "SHARED": str(SHARED)}

results: list[tuple[str, bool, str]] = []


def sh(*args: str, check: bool = True, timeout: int = 600) -> str:
    out = subprocess.run(args, capture_output=True, text=True, env=ENV, cwd=HERE, timeout=timeout)
    if check and out.returncode != 0:
        raise RuntimeError(f"{' '.join(args)}\n{out.stdout}\n{out.stderr}")
    return out.stdout + out.stderr


def pbx(command: str, check: bool = True) -> str:
    return sh("docker", "compose", "exec", "-T", "pbx", "asterisk", "-rx", command, check=check)


def check(name: str, condition: bool, detail: str = "") -> bool:
    results.append((name, bool(condition), detail))
    print(f"  {'PASS' if condition else 'FAIL'}  {name}" + (f"  [{detail}]" if detail and not condition else ""))
    return bool(condition)


# -- audio analysis ----------------------------------------------------------------


def tone_seconds(path: Path, frequencies: list[int], window: float = 0.25) -> dict[int, float]:
    """Seconds of the recording dominated by each of the given frequencies."""
    with wave.open(str(path), "rb") as wav:
        rate, width, channels = wav.getframerate(), wav.getsampwidth(), wav.getnchannels()
        raw = wav.readframes(wav.getnframes())
    assert width == 2 and channels == 1, (width, channels)
    samples = struct.unpack(f"<{len(raw) // 2}h", raw)
    size = int(rate * window)
    seconds = {f: 0.0 for f in frequencies}
    for start in range(0, len(samples) - size + 1, size):
        chunk = samples[start : start + size]
        total = sum(s * s for s in chunk)
        if total < size * 200 * 200:  # quieter than a faint tone: silence
            continue
        for freq in frequencies:
            coeff = 2 * math.cos(2 * math.pi * freq / rate)
            s1 = s2 = 0.0
            for sample in chunk:
                s1, s2 = sample + coeff * s1 - s2, s1
            power = (s1 * s1 + s2 * s2 - coeff * s1 * s2) * 2 / size
            if power > 0.5 * total:
                seconds[freq] += window
    return seconds


def write_tone(path: Path, freq: int, seconds: float, rate: int = 16000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(
            b"".join(
                struct.pack("<h", int(12000 * math.sin(2 * math.pi * freq * i / rate)))
                for i in range(int(rate * seconds))
            )
        )


# -- bench helpers ---------------------------------------------------------------------


MOCK_URL = ""


_READ = object()


def mock(path: str, body=_READ):
    """Read the mock Home Assistant's state (events, tts, states, ...), or set it when a value is given."""
    data = None if body is _READ else json.dumps(body).encode()
    request = urllib.request.Request(f"{MOCK_URL}/test/{path}", data=data, method="POST" if data else "GET")
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.loads(response.read() or b"null")


def events() -> list[dict]:
    return mock("events")


def wait_for(predicate, timeout: float = 20, step: float = 0.2):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(step)
    return None


def wait_event(start: int, timeout: float = 25, **match) -> dict | None:
    def find():
        for event in events()[start:]:
            data = {**event["data"], "event_type": event["event_type"]}
            if all(data.get(k) == v for k, v in match.items()):
                return data
        return None

    return wait_for(find, timeout)


def set_block(state: str | None) -> None:
    """State of the block entity; None makes it unreadable (entity missing)."""
    mock("states", {} if state is None else {BLOCK_ENTITY: state})


def recordings(prefix: str, known: set[str]) -> list[Path]:
    return sorted(p for p in (SHARED / "rec").glob(f"{prefix}-*.wav") if p.name not in known)


def all_recordings() -> set[str]:
    return {p.name for p in (SHARED / "rec").glob("*.wav")}


class App:
    """One run of the app container."""

    def __init__(
        self,
        options: dict,
        config_files: dict[str, Path] | None = None,
        text_files: dict[str, str] | None = None,
        env: dict[str, str] | None = None,
        reuse: App | None = None,
        attach_stdin: bool = True,
    ):
        """env: container environment (default: as under the Supervisor).
        reuse: start again on the folders of an earlier run (keeps /data)."""
        if reuse is not None:
            self.dir = reuse.dir
        else:
            self.dir = Path(tempfile.mkdtemp(prefix="phone-bridge-app-", dir=SHARED))
            (self.dir / "data").mkdir()
            (self.dir / "config" / "sounds").mkdir(parents=True)
        (self.dir / "data" / "options.json").write_text(json.dumps(options))
        write_tone(self.dir / "config" / "sounds" / "test440.wav", 440, 2.0)
        write_tone(self.dir / "config" / "sounds" / "pin520.wav", 520, 2.0)
        write_tone(self.dir / "config" / "sounds" / "menu700.wav", 700, 6.0)
        for name, source in (config_files or {}).items():
            shutil.copy(source, self.dir / "config" / name)
        for name, text in (text_files or {}).items():
            (self.dir / "config" / name).write_text(text, encoding="utf-8")
        sh("docker", "rm", "-f", APP_NAME, check=False)
        self.lines: list[str] = []
        env_args = [arg for key, value in (env or {"SUPERVISOR_TOKEN": "test-token"}).items()
                    for arg in ("-e", f"{key}={value}")]  # fmt: skip
        self.proc = subprocess.Popen(
            ["docker", "run", "--rm", *(["-i"] if attach_stdin else []), "--name", APP_NAME, "--network", NETWORK,
             "--cap-add", "NET_ADMIN", "--device", "/dev/net/tun", *env_args,
             "-v", f"{self.dir / 'data'}:/data", "-v", f"{self.dir / 'config'}:/config:ro", IMAGE],
            stdin=subprocess.PIPE if attach_stdin else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )  # fmt: skip
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        assert self.proc.stdout
        for line in self.proc.stdout:
            self.lines.append(line.rstrip())
            if os.environ.get("VERBOSE"):
                print("      app|", line.rstrip())

    def send(self, command) -> None:
        assert self.proc.stdin
        self.proc.stdin.write(json.dumps(command) + "\n")
        self.proc.stdin.flush()

    def wait_log(self, pattern: str, timeout: float = 40, start: int = 0) -> str | None:
        regex = re.compile(pattern)
        return wait_for(lambda: next((line for line in self.lines[start:] if regex.search(line)), None), timeout)

    def exec(self, *args: str) -> str:
        return sh("docker", "exec", APP_NAME, *args, check=False)

    def stop(self) -> float:
        started = time.time()
        sh("docker", "stop", "-t", "25", APP_NAME, check=False)
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        return time.time() - started

    def log_tail(self, count: int = 25) -> str:
        return "\n".join(self.lines[-count:])


def base_options(**overrides) -> dict:
    options = {
        "sip": {"server": "pbx", "username": "206", "password": "test-password-206",
                "transport": "udp", "register": True},
        "vpn": {"type": "none", "routes": []},
        "codecs": ["PCMU", "PCMA"],
        "contacts": [
            {"name": "dana", "number": "0501234567"},
            {"name": "busy", "number": "0502222222"},
            {"name": "sleeper", "number": "0503333333"},
            {"name": "presser", "number": "0504444444"},
            {"name": "pinner", "number": "0505555555"},
            {"name": "talker", "number": "0506666666"},
        ],
        "outgoing_calls": "contacts",
        "incoming_calls": "contacts",
        "block_entities": [BLOCK_ENTITY],
        "streams": [{"name": "baby", "url": "rtsp://go2rtc:8554/tone"}],
        "tts_engine": "tts.test_engine",
        "tts_language": "he",
        "max_calls_per_hour": 30,
        "max_call_minutes": 15,
        "ring_timeout": 6,
        "idle_timeout": 30,
        "dtmf_timeout": 3,
        "feedback_tones": True,
        "log_level": "info",
    }  # fmt: skip
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(options.get(key), dict):
            options[key] = {**options[key], **value}
        else:
            options[key] = value
    return options


def call_and_record(app: App, command: dict, timeout: float = 40) -> tuple[dict | None, Path | None]:
    """Send a call command; return the 'ended' event and what the phone heard."""
    start, known = len(events()), all_recordings()
    app.send(command)
    ended = wait_event(start, timeout, event_type="phone_bridge_call", state="ended")
    time.sleep(1.0)  # let Asterisk close the recording
    new = recordings("out", known)
    return ended, (new[-1] if new else None)


def incoming(cid: str, digits: str, hold: int) -> None:
    pbx(f"dialplan set global CID {cid}")
    pbx(f"dialplan set global DIGITS {digits}")
    pbx(f"dialplan set global HOLD {hold}")
    pbx("channel originate Local/call206@tests extension phone@tests")


# -- test groups -------------------------------------------------------------------------


def group_direct() -> None:
    print("\n== direct (no VPN): calls, sounds, stream, DTMF, policies, MQTT ==")
    mock("app_options", None)
    mock("mqtt", True)
    set_block("off")
    app = App(base_options())
    try:
        if not check("registers with the PBX", app.wait_log("Registered with the PBX")):
            print(app.log_tail())
            return
        check("PBX sees the contact", "206/sip:206@" in pbx("pjsip show contacts"))

        # default call: alert tone, then hang up
        start = len(events())
        ended, rec = call_and_record(app, {"command": "call", "target": "dana"})
        check("call: 'dialing' event", wait_event(start, 1, state="dialing", name="dana") is not None)
        check("call: 'answered' event", wait_event(start, 1, state="answered", direction="outgoing") is not None)
        check("call: ended as completed", bool(ended) and ended.get("reason") == "completed", str(ended))
        tones = tone_seconds(rec, [1000]) if rec else {}
        check("call: the phone heard the alert tone", tones.get(1000, 0) >= 1.0, str(tones))

        # sound file, then text-to-speech
        ended, rec = call_and_record(
            app, {"command": "call", "target": "0501234567",
                  "steps": [{"play": "test440.wav"}, {"say": "שלום, זו בדיקה", "repeat": 2}]})  # fmt: skip
        tones = tone_seconds(rec, [440, 600]) if rec else {}
        check("play: the phone heard the sound file", tones.get(440, 0) >= 1.5, str(tones))
        check("say: the phone heard the spoken message twice", tones.get(600, 0) >= 3.0, str(tones))
        tts = mock("tts")
        check("say: Home Assistant got the text, engine and language",
              bool(tts) and tts[-1] == {"engine_id": "tts.test_engine", "message": "שלום, זו בדיקה",
                                        "cache": True, "language": "he"}, str(tts[-1:]))  # fmt: skip

        # live stream for 5 seconds
        ended, rec = call_and_record(app, {"command": "call", "target": "dana", "stream": "baby", "duration": 5})
        tones = tone_seconds(rec, [1000]) if rec else {}
        check("stream: the phone heard the live camera audio", 3.5 <= tones.get(1000, 0) <= 6.5, str(tones))
        check("stream: call ended when the duration passed", bool(ended) and ended.get("reason") == "completed"
              and 4 <= ended.get("duration", 0) <= 8, str(ended))  # fmt: skip

        # policies
        ended, _ = call_and_record(app, {"command": "call", "target": "0509999999"}, 6)
        check(
            "a number outside the contacts is refused", bool(ended) and ended.get("reason") == "not_allowed", str(ended)
        )
        ended, _ = call_and_record(app, {"command": "call", "target": "busy"}, 15)
        check("busy number reported as busy", bool(ended) and ended.get("reason") == "busy", str(ended))
        ended, _ = call_and_record(app, {"command": "call", "target": "sleeper"}, 20)
        check("unanswered call ends as no_answer", bool(ended) and ended.get("reason") == "no_answer", str(ended))
        ended, _ = call_and_record(app, {"command": "call", "target": "dana", "stream": "nope"}, 6)
        check("unknown stream is refused", bool(ended) and ended.get("reason") == "invalid", str(ended))

        # DTMF on an outgoing call
        start = len(events())
        app.send({"command": "call", "target": "presser", "keep_open": True, "tone": "beep"})
        code = wait_event(start, 20, event_type="phone_bridge_dtmf")
        check("DTMF from the called phone becomes an event", bool(code) and code.get("code") == "75"
              and code.get("name") == "presser" and code.get("direction") == "outgoing", str(code))  # fmt: skip
        app.send({"command": "hangup"})
        check("hangup command ends the call", wait_event(start, 10, state="ended", reason="completed") is not None)

        # incoming call from a contact: code 1#, then Home Assistant starts the stream
        start, known = len(events()), all_recordings()
        incoming("0501234567", "1#", 9)
        ringing = wait_event(start, 10, state="ringing", direction="incoming")
        check("incoming: 'ringing' event with the caller", bool(ringing) and ringing.get("name") == "dana"
              and ringing.get("number") == "0501234567", str(ringing))  # fmt: skip
        code = wait_event(start, 15, event_type="phone_bridge_dtmf")
        check("incoming: code event", bool(code) and code.get("code") == "1" and code.get("name") == "dana", str(code))
        time.sleep(1.2)  # the confirmation tone
        app.send({"command": "stream", "stream": "baby"})
        ended = wait_event(start, 25, state="ended", direction="incoming")
        check(
            "incoming: ends when the caller hangs up",
            bool(ended) and ended.get("reason") == "remote_hangup",
            str(ended),
        )
        time.sleep(1.0)
        rec = recordings("in", known)
        tones = tone_seconds(rec[-1], [1000]) if rec else {}
        short = tone_seconds(rec[-1], [660, 880, 1175], window=0.08) if rec else {}
        check(
            "incoming: caller heard the ready tone, the confirmation and then the camera",
            tones.get(1000, 0) >= 3.0 and short.get(660, 0) > 0 and short.get(880, 0) > 0 and short.get(1175, 0) > 0,
            f"{tones} {short}",
        )

        # incoming call from an unknown number
        start = len(events())
        incoming("0599999999", "1#", 3)
        ended = wait_event(start, 10, state="ended", direction="incoming")
        check("incoming: unknown caller refused", bool(ended) and ended.get("reason") == "not_allowed", str(ended))
        check(
            "incoming: unknown caller's code is not forwarded",
            wait_event(start, 6, event_type="phone_bridge_dtmf") is None,
        )

        # blocked (for example Shabbat)
        set_block("on")
        ended, rec = call_and_record(app, {"command": "call", "target": "dana"}, 8)
        check(
            "blocked: outgoing call is not placed",
            bool(ended) and ended.get("reason") == "blocked" and rec is None,
            str(ended),
        )
        start, log_start = len(events()), len(app.lines)
        incoming("0501234567", "1#", 3)
        check(
            "blocked: incoming call is not answered",
            app.wait_log("not answered: calls are blocked", 10, log_start) is not None,
        )
        time.sleep(5)
        check("blocked: no events for the incoming call", len(events()) == start, str(events()[start:]))
        set_block(None)
        ended, _ = call_and_record(app, {"command": "call", "target": "dana"}, 8)
        check(
            "blocked: an unreadable block entity also blocks",
            bool(ended) and ended.get("reason") == "blocked",
            str(ended),
        )
        set_block("off")

        # a call in progress is ended when the block starts
        start = len(events())
        app.send({"command": "call", "target": "dana", "stream": "baby"})
        wait_event(start, 10, state="answered")
        set_block("on")
        ended = wait_event(start, 45, state="ended")
        check(
            "blocked: a running call is ended when the block starts",
            bool(ended) and ended.get("reason") == "blocked",
            str(ended),
        )
        set_block("off")

        # PIN chosen on the phone: typed twice, saved to the app options, never logged
        start, log_start = len(events()), len(app.lines)
        app.send({"command": "call", "target": "pinner", "steps": [{"set_pin": True}]})
        pin_event = wait_event(start, 30, event_type="phone_bridge_pin")
        check("set_pin: reported as saved", bool(pin_event) and pin_event.get("result") == "saved", str(pin_event))
        saved = mock("app_options") or {}
        check(
            "set_pin: the PIN reached the app options, other options kept",
            saved.get("pin") == "2468" and saved.get("sip", {}).get("username") == "206",
            str(sorted(saved)),
        )
        wait_event(start, 15, state="ended", direction="outgoing")
        time.sleep(0.5)
        check("set_pin: the digits are in no log line and no event",
              not any("2468" in line for line in app.lines[log_start:])
              and "2468" not in json.dumps(events()[start:]))  # fmt: skip
        start = len(events())
        incoming("0501234567", "2468#ww1#", 6)
        code = wait_event(start, 25, event_type="phone_bridge_dtmf")
        check(
            "set_pin: the new PIN is required and works right away", bool(code) and code.get("code") == "1", str(code)
        )
        wait_event(start, 20, state="ended", direction="incoming")

        # MQTT status
        topics = sh("docker", "compose", "exec", "-T", "mqtt", "mosquitto_sub", "-t", "#", "-v", "-W", "2", check=False)
        check("MQTT: discovery published", "homeassistant/binary_sensor/phone_bridge/registered/config" in topics)
        check(
            "MQTT: state shows registered and idle",
            '"registered": true' in topics and '"call_state": "idle"' in topics,
            topics[-400:],
        )

        # worker crash recovery
        log_start = len(app.lines)
        app.exec("pkill", "-9", "-f", "phone_bridge.worker")
        check(
            "the SIP worker is restarted after a crash",
            app.wait_log("Registered with the PBX", 40, log_start) is not None,
        )
        ended, rec = call_and_record(app, {"command": "call", "target": "dana", "tone": "beep"})
        check("calls work again after the restart", bool(ended) and ended.get("reason") == "completed", str(ended))

        took = app.stop()
        check("stops cleanly on request", took < 20, f"{took:.1f}s")
        time.sleep(1)
        check("unregisters when stopping", "206/sip:206@" not in pbx("pjsip show contacts"))
    finally:
        app.stop()


def _routes(app: App) -> str:
    return app.exec("ip", "route", "show")


def group_openvpn() -> None:
    print("\n== OpenVPN: tunnel only for the PBX, PIN ==")
    set_block("off")
    app = App(
        base_options(
            sip={"server": "10.9.0.1"},
            vpn={"type": "openvpn", "config_file": "client.ovpn"},
            pin="4321",
            prompts={"pin": "pin520.wav", "menu": "menu700.wav"},
        ),
        {"client.ovpn": SHARED / "vpn" / "client.ovpn"},
    )
    try:
        if not check("registers through the VPN", app.wait_log("Registered with the PBX", 60)):
            print(app.log_tail())
            return
        check(
            "PBX sees the extension at its VPN address",
            re.search(r"206/sip:206@10\.9\.0\.\d+", pbx("pjsip show contacts")) is not None,
        )
        routes = _routes(app)
        check(
            "PBX network is routed through the tunnel",
            re.search(r"^10\.9\.0\.0/24 dev pbvpn0", routes, re.M) is not None,
            routes,
        )
        check("default route untouched", len(re.findall(r"^default ", routes, re.M)) == 1 and "default via" in routes
              and "pbvpn0" not in re.search(r"^default .*$", routes, re.M).group(0), routes)  # fmt: skip
        check(
            "kill switch route present",
            re.search(r"^blackhole 10\.9\.0\.0/24.*metric 4096", routes, re.M) is not None,
            routes,
        )
        ended, rec = call_and_record(app, {"command": "call", "target": "dana", "stream": "baby", "duration": 4})
        tones = tone_seconds(rec, [1000]) if rec else {}
        check("audio flows through the VPN", tones.get(1000, 0) >= 2.5, str(tones))

        # PIN: wrong three times
        start = len(events())
        incoming("0501234567", "1#2#3#", 12)
        ended = wait_event(start, 30, state="ended", direction="incoming")
        check("PIN: three wrong codes end the call", bool(ended) and ended.get("reason") == "pin_failed", str(ended))
        check(
            "PIN: nothing forwarded without the PIN",
            not [e for e in events()[start:] if e["event_type"] == "phone_bridge_dtmf"],
        )
        # PIN: right, then a code
        time.sleep(2)
        start, known = len(events()), all_recordings()
        incoming("0501234567", "4321#ww7#", 8)
        code = wait_event(start, 25, event_type="phone_bridge_dtmf")
        check("PIN: after the PIN, codes are forwarded", bool(code) and code.get("code") == "7", str(code))
        codes = [e["data"]["code"] for e in events()[start:] if e["event_type"] == "phone_bridge_dtmf"]
        check("PIN: the PIN itself is never sent as an event", "4321" not in codes, str(codes))
        check("PIN: 'authenticated' event after the correct PIN",
              wait_event(start, 1, event_type="phone_bridge_call", state="authenticated") is not None)  # fmt: skip
        wait_event(start, 20, state="ended")
        time.sleep(1.0)
        rec = recordings("in", known)
        tones = tone_seconds(rec[-1], [520, 700]) if rec else {}
        check("prompts: caller heard the PIN prompt, then the menu until a key was pressed",
              tones.get(520, 0) >= 1.5 and 0.5 <= tones.get(700, 0) <= 3.0, str(tones))  # fmt: skip

        took = app.stop()
        time.sleep(1)
        check(
            "unregisters through the VPN before the tunnel closes",
            took < 20 and "206/sip:206@" not in pbx("pjsip show contacts"),
            f"{took:.1f}s",
        )
    finally:
        app.stop()


def group_hostile() -> None:
    print("\n== OpenVPN file and server that try to take over routing ==")
    app = App(
        base_options(sip={"server": "10.9.0.1"},
                     vpn={"type": "openvpn", "config_file": "hostile.ovpn", "routes": ["10.9.0.0/24"]}),
        {"hostile.ovpn": SHARED / "vpn" / "hostile.ovpn"},
    )  # fmt: skip
    try:
        if not check("registers through the VPN", app.wait_log("Registered with the PBX", 60)):
            print(app.log_tail())
            return
        routes = _routes(app)
        default = re.findall(r"^default .*$", routes, re.M)
        check("no default route through the tunnel", len(default) == 1 and "pbvpn0" not in default[0], routes)
        check(
            "no half-default routes (0.0.0.0/1, 128.0.0.0/1)",
            "0.0.0.0/1" not in routes and "128.0.0.0/1" not in routes,
            routes,
        )
        check("pushed route ignored", "192.168.99.0" not in routes, routes)
        check("DNS untouched", "10.9.0.1" not in app.exec("cat", "/etc/resolv.conf"))
        check("internet side still reachable (mock API by name)", "200" in app.exec(
            "curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "-H", "Authorization: Bearer test-token",
            "http://supervisor/core/api/states/x") or "404" in app.exec(
            "curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "-H", "Authorization: Bearer test-token",
            "http://supervisor/core/api/states/x"))  # fmt: skip
    finally:
        app.stop()


def group_wireguard() -> None:
    print("\n== WireGuard: AllowedIPs 0.0.0.0/0 in the file, rate limit ==")
    set_block("off")
    app = App(
        base_options(sip={"server": "10.8.0.1"}, vpn={"type": "wireguard", "config_file": "wg.conf"},
                     max_calls_per_hour=2),
        {"wg.conf": SHARED / "vpn" / "wg.conf"},
    )  # fmt: skip
    try:
        if not check("registers through WireGuard", app.wait_log("Registered with the PBX", 60)):
            print(app.log_tail())
            return
        routes = _routes(app)
        default = re.findall(r"^default .*$", routes, re.M)
        check("default route from the file was not applied", len(default) == 1 and "pbvpn0" not in default[0], routes)
        check(
            "PBX network is routed through the tunnel",
            re.search(r"^10\.8\.0\.0/24 dev pbvpn0", routes, re.M) is not None,
            routes,
        )
        check(
            "PostUp command from the file was not executed",
            "No such file" in app.exec("ls", "/tmp/postup-was-executed"),
        )
        ended, rec = call_and_record(app, {"command": "call", "target": "dana", "tone": "alert"})
        tones = tone_seconds(rec, [1000]) if rec else {}
        check("audio flows through WireGuard", tones.get(1000, 0) >= 0.5, str(tones))
        call_and_record(app, {"command": "call", "target": "dana", "tone": "beep"})
        ended, _ = call_and_record(app, {"command": "call", "target": "dana", "tone": "beep"}, 8)
        check("hourly call limit enforced", bool(ended) and ended.get("reason") == "rate_limited", str(ended))
    finally:
        app.stop()


def raw_tone_seconds(path: Path, frequencies: list[int]) -> dict[int, float]:
    """tone_seconds() for a headerless 16-bit 8 kHz mono file."""
    data = path.read_bytes() if path.exists() else b""
    if len(data) < 3200:
        return {frequency: 0.0 for frequency in frequencies}
    copy = path.with_suffix(".check.wav")
    with wave.open(str(copy), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(8000)
        wav.writeframes(data[: len(data) // 2 * 2])
    return tone_seconds(copy, frequencies)


def group_talk() -> None:
    print("\n== Talk-back: the caller hears the camera and speaks through its speaker (go2rtc) ==")
    set_block("off")
    door = {"name": "door", "url": "rtsp://go2rtc:8554/door", "talk_url": "rtsp://go2rtc:8554/door?backchannel=1"}
    quiet = {"name": "yard", "url": "rtsp://go2rtc:8554/tone", "talk_url": "rtsp://go2rtc:8554/tone?backchannel=1"}
    app = App(base_options(streams=[door, quiet]))
    spoken = SHARED / "talk.raw"
    try:
        if not check("registers with the PBX", app.wait_log("Registered with the PBX")):
            print(app.log_tail())
            return
        # The called phone "speaks" 600 Hz; the door camera's microphone is 1000 Hz.
        start, known = len(events()), all_recordings()
        app.send({"command": "call", "target": "talker", "talk": "door", "duration": 9})
        check("talk-back opens on go2rtc", app.wait_log(r"Talk-back to 'door' open \(PCMA/8000\)", 25) is not None,
              app.log_tail(6))  # fmt: skip
        ended = wait_event(start, 40, event_type="phone_bridge_call", state="ended")
        check("the call ends when the duration is over", bool(ended) and ended.get("reason") == "completed"
              and 7 <= ended.get("duration", 0) <= 13, str(ended))  # fmt: skip
        time.sleep(2.0)
        rec = recordings("heard", known)
        heard = tone_seconds(rec[-1], [1000, 600]) if rec else {}
        check("the caller heard the camera", heard.get(1000, 0) >= 4.0, str(heard))
        said = raw_tone_seconds(spoken, [600, 1000])
        check(
            "the camera's speaker got the caller's voice",
            said.get(600, 0) >= 4.0,
            f"{said} ({spoken.stat().st_size if spoken.exists() else 0} bytes)",
        )
        check("the camera's own sound was not sent back to it", said.get(1000, 0) == 0, str(said))

        # A stream without two-way audio: the caller still hears it, the log says why speaking is off.
        start, known, log_start = len(events()), all_recordings(), len(app.lines)
        app.send({"command": "call", "target": "talker", "talk": "yard", "duration": 5})
        check("no talk track: reported in the log",
              app.wait_log("Talk-back to 'yard' is not available", 25, log_start) is not None, app.log_tail(6))  # fmt: skip
        ended = wait_event(start, 30, event_type="phone_bridge_call", state="ended")
        time.sleep(1.0)
        rec = recordings("heard", known)
        heard = tone_seconds(rec[-1], [1000]) if rec else {}
        check(
            "no talk track: the caller still hears the stream",
            bool(ended) and heard.get(1000, 0) >= 2.5,
            f"{ended} {heard}",
        )
    finally:
        app.stop()


def mqtt_publish(payload: str, retain: bool = False) -> None:
    """Publish to the command topic through the bench's broker."""
    sh("docker", "compose", "exec", "-T", "mqtt", "mosquitto_pub", "-t", "phone_bridge/command",
       *(["-r"] if retain else []), *(["-m", payload] if payload else ["-n"]))  # fmt: skip


def group_standalone() -> None:
    print("\n== Standalone: no Supervisor, HA_URL + token, commands over MQTT ==")
    set_block("off")
    mock("app_options", None)
    mock("prefixes", [])
    standalone_env = {"HA_URL": "http://supervisor", "HA_TOKEN": "test-token"}
    options = base_options(mqtt={"host": "mqtt", "port": 1883})
    # A retained command left on the broker must never fire.
    mqtt_publish(json.dumps({"command": "call", "target": "dana"}), retain=True)
    app = App(options, env=standalone_env, attach_stdin=False)
    try:
        check(
            "starts in standalone mode",
            app.wait_log("Standalone mode: Home Assistant at http://supervisor", 20) is not None,
        )
        if not check("registers with the PBX", app.wait_log("Registered with the PBX")):
            print(app.log_tail())
            return
        check("MQTT from the options: connected, commands accepted",
              app.wait_log("Commands are accepted on the MQTT topic phone_bridge/command", 15) is not None)  # fmt: skip
        start = len(events())
        time.sleep(4)
        check("a retained command is ignored", app.wait_log("Ignoring a retained command", 2) is not None
              and wait_event(start, 1, state="dialing") is None)  # fmt: skip
        mqtt_publish("", retain=True)  # clear it

        # a call ordered over MQTT; events reach Home Assistant at /api/...
        start, known = len(events()), all_recordings()
        mock("prefixes", [])
        mqtt_publish(json.dumps({"command": "call", "target": "dana", "tone": "alert"}))
        ended = wait_event(start, 30, event_type="phone_bridge_call", state="ended")
        check("call ordered over MQTT completes", bool(ended) and ended.get("reason") == "completed", str(ended))
        time.sleep(1.0)
        rec = recordings("out", known)
        tones = tone_seconds(rec[-1], [1000]) if rec else {}
        check("the phone heard the tone", tones.get(1000, 0) >= 0.5, str(tones))
        prefixes = set(mock("prefixes"))
        check("Home Assistant is addressed at /api, never through /core", prefixes == {"api"}, str(prefixes))
        mqtt_publish("call dana")
        check("a command that is not JSON is ignored", app.wait_log("not valid JSON", 5) is not None)

        # PIN chosen on the phone goes to /data/pin, not to the Supervisor
        start, log_start = len(events()), len(app.lines)
        mqtt_publish(json.dumps({"command": "call", "target": "pinner", "steps": [{"set_pin": True}]}))
        pin_event = wait_event(start, 30, event_type="phone_bridge_pin")
        check("set_pin: reported as saved", bool(pin_event) and pin_event.get("result") == "saved", str(pin_event))
        wait_event(start, 15, state="ended", direction="outgoing")
        mode = app.exec("stat", "-c", "%a", "/data/pin").strip()
        check("set_pin: the PIN is in /data/pin, readable by its owner only",
              "2468" in app.exec("cat", "/data/pin") and mode == "600", mode)  # fmt: skip
        check("set_pin: nothing was sent to a Supervisor", mock("app_options") is None)
        check("set_pin: the digits are in no log line", not any("2468" in line for line in app.lines[log_start:]))

        # after a restart the saved PIN is still required
        app.stop()
        app = App(options, env=standalone_env, reuse=app, attach_stdin=False)
        if not check("restarts and registers", app.wait_log("Registered with the PBX")):
            print(app.log_tail())
            return
        start = len(events())
        incoming("0501234567", "2468#ww1#", 6)
        code = wait_event(start, 25, event_type="phone_bridge_dtmf")
        check("the saved PIN is required and works after a restart", bool(code) and code.get("code") == "1", str(code))
        wait_event(start, 20, state="ended", direction="incoming")
        topics = sh("docker", "compose", "exec", "-T", "mqtt", "mosquitto_sub", "-t", "#", "-v", "-W", "2", check=False)
        check("status entities are published", "homeassistant/binary_sensor/phone_bridge/registered/config" in topics
              and '"registered": true' in topics)  # fmt: skip
        took = app.stop()
        check("stops cleanly", took < 20, f"{took:.1f}s")
    finally:
        app.stop()
        mqtt_publish("", retain=True)


MENU_YAML = """\
start: main
menus:
  main:
    prompt: menu700.wav
    keys:
      "1": {menu: boiler}
  boiler:
    prompt: pin520.wav
    keys:
      "1": {action: boiler_on}
      "2": {action: boiler_off, then: back}
"""


def group_menu() -> None:
    print("\n== Phone menu with a sub-menu ==")
    set_block("off")
    app = App(base_options(menu_file="menu.yaml"), text_files={"menu.yaml": MENU_YAML})
    try:
        if not check("registers with the PBX", app.wait_log("Registered with the PBX")):
            print(app.log_tail())
            return
        check("menu file loaded", app.wait_log("Phone menu loaded from menu.yaml: 2 menu", 5) is not None)
        # The caller hears the main menu, presses 1 (sub-menu), 2 (action, then back) and * (back).
        start, known = len(events()), all_recordings()
        incoming("0501234567", "1ww2wwwwwwww*", 6)
        action = wait_event(start, 20, event_type="phone_bridge_menu")
        check("menu: the action reaches Home Assistant with its menu and key",
              bool(action) and action.get("action") == "boiler_off" and action.get("menu") == "boiler"
              and action.get("key") == "2" and action.get("name") == "dana", str(action))  # fmt: skip
        ended = wait_event(start, 30, state="ended", direction="incoming")
        check(
            "menu: call ends when the caller hangs up",
            bool(ended) and ended.get("reason") == "remote_hangup",
            str(ended),
        )
        kinds = [e["event_type"] for e in events()[start:]]
        check("menu: keys are not sent as plain codes", "phone_bridge_dtmf" not in kinds, str(kinds))
        check("menu: exactly one action for the three keys", kinds.count("phone_bridge_menu") == 1, str(kinds))
        time.sleep(1.0)
        rec = recordings("in", known)
        tones = tone_seconds(rec[-1], [520, 700]) if rec else {}
        check("menu: caller heard the main menu, the sub-menu, and the main menu again after the action",
              tones.get(700, 0) >= 6.0 and 0.5 <= tones.get(520, 0) <= 2.5, str(tones))  # fmt: skip
        check("menu: navigation is in the log", app.wait_log("Menu boiler, key 2: boiler_off", 2) is not None)
    finally:
        app.stop()


GROUPS = {
    "talk": group_talk,
    "standalone": group_standalone,
    "menu": group_menu,
    "direct": group_direct,
    "openvpn": group_openvpn,
    "hostile": group_hostile,
    "wireguard": group_wireguard,
}


def main() -> int:
    wanted = sys.argv[1:] or list(GROUPS)
    print(f"Bench files: {SHARED}")
    print("Building the app image...")
    sh("docker", "build", "-q", "-t", IMAGE, str(APP_DIR))
    print("Starting the test bench...")
    sh("docker", "compose", "down", "-v", "--remove-orphans", check=False)
    sh("docker", "compose", "up", "-d", "--build")
    try:
        if not wait_for(
            lambda: (SHARED / "vpn" / "wg.conf").exists() and "206/206" in pbx("pjsip show endpoints", check=False),
            60,
            1,
        ):
            print("The test PBX did not start:\n" + sh("docker", "compose", "logs", "--tail", "30", "pbx", check=False))
            return 2
        global MOCK_URL
        port = sh("docker", "compose", "port", "supervisor", "80").strip().rsplit(":", 1)[1]
        MOCK_URL = f"http://127.0.0.1:{port}"

        def mock_up() -> bool:
            try:
                return mock("events") is not None
            except OSError:
                return False

        wait_for(mock_up, 20, 1)
        time.sleep(2)  # give Asterisk a moment after it reports ready
        for name in wanted:
            GROUPS[name]()
    finally:
        sh("docker", "rm", "-f", APP_NAME, check=False)
        if not os.environ.get("KEEP_BENCH"):
            sh("docker", "compose", "down", "-v", "--remove-orphans", check=False)
    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)} passed, {len(failed)} failed")
    for name, _, detail in failed:
        print(f"  FAILED: {name}  [{detail}]")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
