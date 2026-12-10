"""Unit tests for the parts that need no SIP stack or Docker.

python3 -m unittest discover -s tests -p "test_unit.py"
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
for candidate in (HERE.parent.parent / "phone_bridge", HERE.parent / "phone_bridge"):
    package_root = candidate / "rootfs" / "opt" / "phone_bridge"
    if package_root.is_dir():
        sys.path.insert(0, str(package_root))
        break

from phone_bridge import audio, bridge, config, menu, vpn  # noqa: E402
from phone_bridge.config import ConfigError  # noqa: E402

BASE = {"sip": {"server": "10.9.0.1", "username": "206", "password": "x"}}


def cfg(**extra):
    return config.parse({**BASE, **extra})


class Numbers(unittest.TestCase):
    def test_same_line_with_and_without_prefix(self):
        self.assertTrue(config.numbers_match("0501234567", "+972501234567"))
        self.assertTrue(config.numbers_match("050-123-4567", "972501234567"))
        self.assertTrue(config.numbers_match("201", "201"))

    def test_different_lines(self):
        self.assertFalse(config.numbers_match("0501234567", "0501234568"))
        self.assertFalse(config.numbers_match("201", "1201"))  # extensions must be equal
        self.assertFalse(config.numbers_match("", "201"))
        self.assertFalse(config.numbers_match("234567", "0501234567"))  # too short to be a suffix

    def test_number_from_uri(self):
        self.assertEqual(config.number_from_uri('"Bob" <sip:201@10.9.0.1>'), "201")
        self.assertEqual(config.number_from_uri("<sip:+972501234567@pbx.example;user=phone>"), "+972501234567")
        self.assertEqual(config.number_from_uri("sip:anonymous@anonymous.invalid"), "anonymous")
        self.assertEqual(config.number_from_uri(""), "")


class Options(unittest.TestCase):
    def test_minimal(self):
        c = cfg()
        self.assertEqual((c.sip.host, c.sip.port, c.vpn.type), ("10.9.0.1", 5060, "none"))
        self.assertEqual(c.codecs, ("PCMU", "PCMA"))
        self.assertEqual((c.outgoing_calls, c.incoming_calls), ("contacts", "contacts"))

    def test_server_with_port(self):
        c = config.parse({"sip": {"server": "pbx.example.com:5080", "username": "1", "password": ""}})
        self.assertEqual((c.sip.host, c.sip.port), ("pbx.example.com", 5080))

    def test_missing_account(self):
        with self.assertRaises(ConfigError):
            config.parse({"sip": {"server": "", "username": "", "password": ""}})

    def test_default_route_refused(self):
        with self.assertRaises(ConfigError):
            cfg(vpn={"type": "openvpn", "config_file": "a.ovpn", "routes": ["0.0.0.0/0"]})

    def test_vpn_file_must_stay_in_config_folder(self):
        for bad in ("/etc/passwd", "../secret.ovpn"):
            with self.assertRaises(ConfigError):
                cfg(vpn={"type": "openvpn", "config_file": bad})

    def test_bad_values(self):
        for bad in (
            {"codecs": ["OPUS"]},
            {"pin": "12"},
            {"contacts": [{"name": "x", "number": "abc"}]},
            {"streams": [{"name": "cam", "url": "file:///etc/passwd"}]},
            {"streams": [{"name": "bad name", "url": "rtsp://x/y"}]},
            {"block_entities": ["not an entity"]},
            {"outgoing_calls": "everyone"},
            {"max_calls_per_hour": 0},
        ):
            with self.assertRaises(ConfigError, msg=str(bad)):
                cfg(**bad)

    def test_prompts(self):
        c = cfg(prompts={"pin": "pin.wav", "menu": "menu.wav"})
        self.assertEqual((c.prompts.pin, c.prompts.menu, c.prompts.wrong_pin), ("pin.wav", "menu.wav", ""))
        self.assertEqual(cfg().prompts.menu, "")
        for bad in ({"pin": "../x.wav"}, {"pin": "/etc/passwd"}, {"hello": "x.wav"}):
            with self.assertRaises(ConfigError, msg=str(bad)):
                cfg(prompts=bad)

    def test_call_targets(self):
        c = cfg(contacts=[{"name": "Dana", "number": "050-123-4567"}])
        self.assertEqual(c.resolve_target("dana"), ("0501234567", "Dana"))
        self.assertEqual(c.resolve_target("+972501234567"), ("0501234567", "Dana"))
        with self.assertRaises(ConfigError):
            c.resolve_target("0509999999")
        with self.assertRaises(ConfigError):
            c.resolve_target("sip:evil@example.com")
        anyone = cfg(outgoing_calls="any")
        self.assertEqual(anyone.resolve_target("0509999999"), ("0509999999", ""))
        with self.assertRaises(ConfigError):
            cfg(outgoing_calls="disabled").resolve_target("0509999999")

    def test_incoming_policy(self):
        c = cfg(contacts=[{"name": "Dana", "number": "0501234567"}])
        self.assertEqual(c.incoming_allowed("+972501234567"), (True, "Dana"))
        self.assertEqual(c.incoming_allowed("0509999999"), (False, ""))
        self.assertEqual(cfg(incoming_calls="any").incoming_allowed("0509999999"), (True, ""))
        self.assertEqual(
            cfg(incoming_calls="disabled", contacts=[{"name": "H", "number": "201"}]).incoming_allowed("201"),
            (False, "H"),
        )


class Vpn(unittest.TestCase):
    def test_openvpn_routes_come_only_from_the_file(self):
        text = "client\ndev tun\nroute-nopull\nroute 10.9.0.0 255.255.255.0\nroute 192.168.7.1\nroute pbx.example 255.255.255.255\n"
        self.assertEqual(vpn.openvpn_config_routes(text), ["10.9.0.0/24", "192.168.7.1/32"])

    def test_default_routes_dropped(self):
        self.assertEqual(vpn.safe_routes(["0.0.0.0/0", "10.8.0.0/24", "::/0"]), ("10.8.0.0/24",))

    def test_openvpn_device_type(self):
        self.assertEqual(vpn.openvpn_device_type("dev tun\n"), "tun")
        self.assertEqual(vpn.openvpn_device_type("dev tap0\n"), "tap")
        self.assertEqual(vpn.openvpn_device_type("dev vpn\ndev-type tap\n"), "tap")

    def test_openvpn_command_is_locked_down(self):
        c = cfg(vpn={"type": "openvpn", "config_file": "client.ovpn"})
        command = vpn.openvpn_command(c.vpn, "dev tun\n", None, False)
        joined = " ".join(command)
        self.assertIn("--route-noexec", command)
        self.assertIn("--script-security 1", joined)
        self.assertIn("--pull-filter ignore redirect-gateway", joined)
        self.assertLess(command.index("--config"), command.index("--route-noexec"))  # ours win

    def test_wireguard_file(self):
        parsed = vpn.parse_wireguard(
            "[Interface]\nPrivateKey = abc=\nAddress = 10.8.0.2/24, fd00::2/64\nDNS = 1.1.1.1\n"
            "PostUp = rm -rf /\nMTU = 1380\n\n[Peer]\nPublicKey = def=\nEndpoint = vpn.example:51820\n"
            "AllowedIPs = 0.0.0.0/0, 10.8.0.0/24\nPersistentKeepalive = 25\n"
        )
        self.assertEqual(parsed["addresses"], ["10.8.0.2/24", "fd00::2/64"])
        self.assertEqual(parsed["mtu"], "1380")
        self.assertEqual(parsed["allowed_ips"], ["0.0.0.0/0", "10.8.0.0/24"])
        self.assertNotIn("PostUp", parsed["setconf"])
        self.assertNotIn("DNS", parsed["setconf"])
        self.assertNotIn("Address", parsed["setconf"])
        self.assertIn("PrivateKey = abc=", parsed["setconf"])
        self.assertEqual(sorted(parsed["ignored"]), ["DNS", "PostUp"])

    def test_wireguard_needs_address(self):
        with self.assertRaises(ConfigError):
            vpn.parse_wireguard("[Interface]\nPrivateKey = abc=\n")


class Audio(unittest.TestCase):
    def test_tones_are_whole_frames(self):
        for name in audio.TONES:
            frames = audio.tone_frames(audio.TONES[name])
            self.assertTrue(frames)
            self.assertTrue(all(len(frame) == audio.FRAME_BYTES for frame in frames), name)

    def test_tone_source_ends(self):
        source = audio.ToneSource("beep")
        count = 0
        while source.read() is not None:
            count += 1
        self.assertTrue(source.finished)
        self.assertEqual(count, 13)  # 250 ms in 20 ms frames, rounded up

    def test_stream_credentials_never_reach_the_log(self):
        text = "[rtsp @ 0x1] rtsp://admin:s3cret@192.0.2.5:554/stream: Connection refused"
        self.assertEqual(audio.redact_url(text), "[rtsp @ 0x1] rtsp://***@192.0.2.5:554/stream: Connection refused")
        self.assertEqual(audio.redact_url("http://cam.local/a.mp3 not found"), "http://cam.local/a.mp3 not found")

    def test_live_command_uses_tcp_for_rtsp(self):
        self.assertIn("-rtsp_transport", audio.ffmpeg_command("rtsp://cam/stream", True))
        self.assertNotIn("-rtsp_transport", audio.ffmpeg_command("http://cam/stream", True))


class Steps(unittest.TestCase):
    def test_shorthand_and_list(self):
        c = cfg(streams=[{"name": "baby", "url": "rtsp://cam/1"}], tts_engine="tts.x")
        labels = [s.label for s in bridge.parse_steps(c, {"tone": "alert", "say": "hi", "stream": "baby"})]
        self.assertEqual(labels, ["tone alert", "say", "stream baby"])
        labels = [s.label for s in bridge.parse_steps(c, {"steps": [{"wait": 2}, {"hangup": True}]})]
        self.assertEqual(labels, ["wait 2s", "hangup"])

    def test_refusals(self):
        c = cfg()
        for bad in (
            {"stream": "nope"},
            {"say": "hi"},  # no TTS engine configured
            {"tone": "nope"},
            {"play": "../../etc/passwd"},
            {"steps": [{"unknown": 1}]},
            {"steps": "tone"},
        ):
            with self.assertRaises(bridge.CommandError, msg=str(bad)):
                bridge.parse_steps(c, bad)


class FakeHa:
    def __init__(self, fail=False):
        self.saved, self.fail = [], fail

    def save_app_option(self, key, value):
        if self.fail:
            raise bridge.HaError("no supervisor")
        self.saved.append((key, value))


class FakeBridge:
    """Just enough of Bridge for a step to run against."""

    def __init__(self, fail=False):
        self.cfg = cfg()
        self.now = 100.0
        self.player = audio.Player()
        self.ha = FakeHa(fail)
        self.events = []
        self.session = bridge.Session("outgoing", "0501234567", "dana", object(), created=0.0, state="active")

    def clock(self):
        return self.now

    def make_source(self, source, live, label):
        return audio.ToneSource("beep")

    def background(self, fn):
        fn()

    def run_soon(self, fn):
        fn()

    def pin_event(self, session, result):
        self.events.append(result)


class SetPin(unittest.TestCase):
    def run_step(self, entries, fail=False):
        fake = FakeBridge(fail)
        step = bridge.SetPinStep(fake.cfg)
        step.start(fake)
        for entry in entries:
            for digit in entry:
                fake.now += 0.3
                step.digit(fake, digit, fake.now)
            fake.now += 0.3
            step.done(fake, fake.now)
        for _ in range(200):  # let the closing tone play out
            fake.now += 0.02
            fake.player.pull()
            if step.done(fake, fake.now):
                break
        return fake, step

    def test_saved_when_typed_twice(self):
        fake, step = self.run_step(["2468#", "2468#"])
        self.assertEqual((step.result, fake.ha.saved, fake.cfg.pin), ("saved", [("pin", "2468")], "2468"))
        self.assertEqual(fake.events, ["saved"])
        self.assertIsNone(fake.session.capture)

    def test_mismatch_then_success(self):
        fake, step = self.run_step(["2468#", "1111#", "135790#", "135790#"])
        self.assertEqual((step.result, fake.cfg.pin), ("saved", "135790"))

    def test_too_short_three_times_fails(self):
        fake, step = self.run_step(["12#", "1#", "123#"])
        self.assertEqual((step.result, fake.ha.saved, fake.cfg.pin), ("failed", [], ""))

    def test_not_saved_when_the_supervisor_refuses(self):
        fake, step = self.run_step(["2468#", "2468#"], fail=True)
        self.assertEqual((step.result, fake.cfg.pin), ("failed", ""))

    def test_pause_ends_an_entry_without_hash(self):
        fake = FakeBridge()
        step = bridge.SetPinStep(fake.cfg)
        step.start(fake)
        for entry in ("2468", "2468"):
            for digit in entry:
                fake.now += 0.5
                step.digit(fake, digit, fake.now)
            fake.now += bridge.PIN_ENTRY_PAUSE + 0.1
            step.done(fake, fake.now)
        step.done(fake, fake.now)
        self.assertEqual(fake.ha.saved, [("pin", "2468")])

    def test_abort_reports_and_releases_the_keypad(self):
        fake = FakeBridge()
        step = bridge.SetPinStep(fake.cfg)
        step.start(fake)
        step.digit(fake, "2", fake.now)
        step.abort(fake)
        self.assertEqual((fake.events, fake.session.capture, fake.ha.saved), (["aborted"], None, []))

    def test_unknown_prompt_refused(self):
        with self.assertRaises(bridge.CommandError):
            bridge.SetPinStep(cfg(), {"hello": "x.wav"})


class Standalone(unittest.TestCase):
    """Without the Supervisor: HA_URL and HA_TOKEN, own MQTT settings, PIN in a file."""

    def client(self, env):
        import os
        from unittest import mock as umock

        from phone_bridge import ha

        with umock.patch.dict(os.environ, env, clear=False):
            for key in ("HA_URL", "HA_TOKEN", "SUPERVISOR_TOKEN"):
                if key not in env:
                    os.environ.pop(key, None)
            api = ha.HomeAssistant()
        api.calls = []

        def fake_request(method, path, body=None, raw=False):
            api.calls.append((method, path))
            if path.endswith("/tts_get_url"):
                return {"path": "/api/tts_proxy/x.mp3"}
            return b"audio" if raw else {"state": "off"}

        api._request = fake_request
        return api

    def test_paths_under_the_supervisor(self):
        api = self.client({"SUPERVISOR_TOKEN": "t"})
        self.assertFalse(api.standalone)
        self.assertEqual((api.base_url, api.token), ("http://supervisor", "t"))
        api.fire_event("x", {})
        api.state("sensor.a")
        self.assertEqual(api.calls, [("POST", "/core/api/events/x"), ("GET", "/core/api/states/sensor.a")])

    def test_paths_standalone(self):
        import tempfile

        api = self.client({"HA_URL": "http://ha.local:8123/", "HA_TOKEN": "long-lived"})
        self.assertTrue(api.standalone)
        self.assertEqual((api.base_url, api.token), ("http://ha.local:8123", "long-lived"))
        api.fire_event("x", {})
        api.state("sensor.a")
        with tempfile.TemporaryDirectory() as tmp:
            api.tts_audio("tts.x", "hi", "", Path(tmp))
        self.assertEqual(
            api.calls,
            [
                ("POST", "/api/events/x"),
                ("GET", "/api/states/sensor.a"),
                ("POST", "/api/tts_get_url"),
                ("GET", "/api/tts_proxy/x.mp3"),
            ],
        )
        self.assertIsNone(api.mqtt_service())  # no Supervisor to ask

    def test_pin_goes_to_a_file_and_wins_over_the_options(self):
        import json
        import tempfile

        api = self.client({"HA_URL": "http://ha.local:8123", "HA_TOKEN": "x"})
        with tempfile.TemporaryDirectory() as tmp:
            options = Path(tmp) / "options.json"
            options.write_text(json.dumps({**BASE, "pin": "1111"}))
            self.assertEqual(config.load(options).pin, "1111")
            api.save_app_option("pin", "2468", options)
            pin_file = Path(tmp) / "pin"
            self.assertEqual((pin_file.read_text().strip(), pin_file.stat().st_mode & 0o777), ("2468", 0o600))
            self.assertEqual(config.load(options).pin, "2468")
            self.assertEqual(api.calls, [])  # nothing sent anywhere
            with self.assertRaises(bridge.HaError):
                api.save_app_option("sip", {}, options)

    def test_options_yaml(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            text = "sip:\n  server: pbx\n  username: '7'\n  password: x\nmqtt:\n  host: broker\n"
            (Path(tmp) / "options.yaml").write_text(text)
            c = config.load(Path(tmp) / "options.json")
            self.assertEqual((c.sip.username, c.mqtt.host, c.mqtt.port), ("7", "broker", 1883))
            with self.assertRaises(ConfigError):
                config.load(Path(tmp) / "missing" / "options.json")

    def test_mqtt_options(self):
        c = cfg(mqtt={"host": "broker", "port": 8883, "username": "u", "password": "p", "ssl": True, "commands": True})
        self.assertEqual((c.mqtt.host, c.mqtt.port, c.mqtt.ssl, c.mqtt.commands), ("broker", 8883, True, True))
        self.assertIsNone(cfg().mqtt.commands)
        for bad in ({"host": "mqtt://broker"}, {"port": 0}, {"hots": "x"}):
            with self.assertRaises(ConfigError, msg=str(bad)):
                cfg(mqtt=bad)

    def test_commands_over_mqtt(self):
        from types import SimpleNamespace

        from phone_bridge import mqtt as link

        got = []
        supervised, standalone = SimpleNamespace(standalone=False), SimpleNamespace(standalone=True)
        self.assertFalse(link.MqttStatus(supervised, False, cfg().mqtt, got.append).commands_enabled)
        on = cfg(mqtt={"commands": True}).mqtt
        self.assertTrue(link.MqttStatus(supervised, False, on, got.append).commands_enabled)
        off = cfg(mqtt={"commands": False}).mqtt
        self.assertFalse(link.MqttStatus(standalone, False, off, got.append).commands_enabled)
        status = link.MqttStatus(standalone, False, cfg(mqtt={"host": "broker"}).mqtt, got.append)
        self.assertTrue(status.commands_enabled)
        self.assertEqual(status._broker()["host"], "broker")

        def message(payload, retain=False, topic=link.COMMAND):
            return SimpleNamespace(topic=topic, payload=payload, retain=retain)

        status._on_message(None, None, message(b'{"command": "hangup"}'))
        status._on_message(None, None, message(b'{"command": "call", "target": "dana"}', retain=True))
        status._on_message(None, None, message(b"not json"))
        status._on_message(None, None, message(b'{"command": "x"}', topic="other/topic"))
        status._on_message(None, None, message(b" " * 20000))
        self.assertEqual(got, [{"command": "hangup"}])


MENU = {
    "menus": {
        "main": {"prompt": "main.wav", "keys": {1: {"menu": "boiler"}, "4": {"action": "bye", "then": "hangup"}}},
        "boiler": {
            "keys": {
                "1": {"action": "boiler_on", "then": "back"},
                "2": {"action": "boiler_status"},
                "3": {"action": "all_off", "then": "main"},
            }
        },
    }
}


class MenuFile(unittest.TestCase):
    def test_parse(self):
        tree = menu.parse_menu(MENU)
        self.assertEqual((tree.start, tree.back_key, tree.repeat_key), ("main", "*", "0"))
        self.assertEqual(tree.menus["main"].keys["1"].menu, "boiler")  # an unquoted YAML key is a number
        self.assertEqual(tree.menus["boiler"].keys["1"], menu.MenuKey(action="boiler_on", then="back"))
        self.assertEqual(tree.menus["boiler"].keys["2"].then, "stay")

    def test_bad_files(self):
        for bad in (
            {},
            {"menus": {"main": {"keys": {"1": {"menu": "nowhere"}}}}},
            {"menus": {"main": {"keys": {"12": {"action": "x"}}}}},
            {"menus": {"main": {"keys": {"1": {"action": "x", "menu": "main"}}}}},
            {"menus": {"main": {"keys": {"1": {"action": "Bad Name"}}}}},
            {"menus": {"main": {"keys": {"1": {"action": "x", "then": "fly"}}}}},
            {"menus": {"main": {"keys": {"1": {"menu": "main", "then": "back"}}}}},
            {"menus": {"main": {"prompt": "../x.wav"}}},
            {"menus": {"main": {}}, "start": "other"},
            {"menus": {"main": {}}, "back_key": "x"},
        ):
            with self.assertRaises(ConfigError, msg=str(bad)):
                menu.parse_menu(bad)


class FakeEngine:
    def __init__(self):
        self.log = []

    def answer(self, call, code=200):
        self.log.append(("answer", code))

    def hangup(self, call, code=0):
        self.log.append(("hangup", code))


class FakeApi:
    def __init__(self):
        self.events = []

    def fire_event(self, event_type, data):
        self.events.append((event_type, data))

    def blocked_by(self, entities):
        return None


class MenuCall(unittest.TestCase):
    """A whole incoming call against the real Bridge, with a fake SIP engine."""

    def setUp(self):
        self.now = 0.0
        self.api = FakeApi()
        self.bridge = bridge.Bridge(
            cfg(contacts=[{"name": "dana", "number": "0501234567"}]),
            self.api,
            audio.Player(),
            clock=lambda: self.now,
            make_source=lambda source, live, label: audio.ToneSource("beep"),
            background=lambda fn: fn(),
        )
        self.bridge.engine = FakeEngine()
        self.bridge.menu_tree = menu.parse_menu(MENU)
        self.call = object()
        self.bridge.on_incoming(self.call, '"Dana" <sip:0501234567@pbx>')
        self.bridge.tick()
        self.bridge.on_call_state(self.call, "answered", 200, "OK")

    def run_for(self, seconds):
        """Let time pass; returns True if the menu was announced meanwhile."""
        announced = False
        for _ in range(int(seconds / 0.02)):
            self.now += 0.02
            self.bridge.player.pull()
            self.bridge.tick()
            announced = announced or self.announcing()
        return announced

    def press(self, keys):
        for key in keys:
            self.now += 0.3
            self.bridge.on_dtmf(self.call, key)
            self.bridge.tick()

    def actions(self):
        return [data["action"] for kind, data in self.api.events if kind == bridge.EVENT_MENU]

    def announcing(self):
        return getattr(self.bridge.session.step, "menu_announcement", False)

    def test_starts_in_the_main_menu(self):
        self.bridge.tick()
        self.assertEqual(self.bridge.session.menu, "main")
        self.assertTrue(self.announcing())

    def test_submenu_action_and_back(self):
        self.press("1")
        self.assertEqual(self.bridge.session.menu, "boiler")
        self.press("2")  # then: stay
        self.assertEqual((self.actions(), self.bridge.session.menu), (["boiler_status"], "boiler"))
        self.press("*")
        self.assertEqual(self.bridge.session.menu, "main")
        self.assertTrue(self.announcing())
        self.assertFalse([kind for kind, _ in self.api.events if kind == bridge.EVENT_DTMF])

    def test_then_back_speaks_the_menu_after_the_answer(self):
        self.press("11")  # sub-menu, then boiler_on (then: back)
        self.assertEqual((self.actions(), self.bridge.session.menu), (["boiler_on"], "main"))
        self.assertFalse(self.announcing())  # waits for Home Assistant's answer first
        self.bridge.handle_command({"command": "tone", "tone": "ok"})
        self.bridge.tick()
        self.assertEqual(self.bridge.session.step.label, "tone ok")
        self.assertTrue(self.run_for(1.0))

    def test_then_back_without_an_answer_speaks_the_menu_after_a_pause(self):
        self.press("11")
        self.assertFalse(self.run_for(bridge.MENU_ANNOUNCE_DELAY - 1.0))
        self.assertTrue(self.run_for(1.2))

    def test_then_main_and_then_hangup(self):
        self.press("13")
        self.assertEqual((self.actions(), self.bridge.session.menu), (["all_off"], "main"))
        self.press("4")
        self.run_for(bridge.MENU_ANNOUNCE_DELAY + 0.2)
        self.assertIn(("hangup", 0), self.bridge.engine.log)

    def test_unknown_key_gets_the_error_tone_and_the_menu_again(self):
        self.press("9")
        self.bridge.tick()
        self.assertEqual(self.bridge.session.step.label, "prompt error")
        self.assertTrue(self.run_for(1.5))
        self.assertEqual(self.actions(), [])

    def test_menu_command_and_leaving_the_menu(self):
        self.bridge.handle_command({"command": "menu", "menu": "boiler"})
        self.assertEqual(self.bridge.session.menu, "boiler")
        self.bridge.handle_command({"command": "menu", "menu": "off"})
        self.press("7")
        self.run_for(4)
        codes = [data["code"] for kind, data in self.api.events if kind == bridge.EVENT_DTMF]
        self.assertEqual(codes, ["7"])


GO2RTC_SDP = (
    "v=0\r\no=- 0 0 IN IP4 0.0.0.0\r\ns=go2rtc\r\nt=0 0\r\n"
    "m=audio 0 RTP/AVP 8\r\na=rtpmap:8 PCMA/8000\r\na=control:trackID=0\r\na=recvonly\r\n"
    "m=audio 0 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\na=control:trackID=1\r\na=sendonly\r\n"
)


class FakeRtspServer:
    """Just enough RTSP for the talk-back client: one connection, one talk track."""

    def __init__(self, sdp=GO2RTC_SDP, digest=False):
        import socket
        import threading

        self.sdp, self.digest = sdp, digest
        self.requests, self.packets = [], []
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(1)
        self.port = self.listener.getsockname()[1]
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        conn, _ = self.listener.accept()
        data = b""
        try:
            while True:
                if data.startswith(b"$"):
                    if len(data) >= 4 and len(data) >= 4 + int.from_bytes(data[2:4], "big"):
                        size = int.from_bytes(data[2:4], "big")
                        self.packets.append((data[1], data[4 : 4 + size]))
                        data = data[4 + size :]
                        continue
                elif b"\r\n\r\n" in data:
                    head, data = data.split(b"\r\n\r\n", 1)
                    lines = head.decode().split("\r\n")
                    method, url = lines[0].split()[:2]
                    headers = {k.lower(): v.strip() for k, v in (line.split(":", 1) for line in lines[1:])}
                    self.requests.append((method, url, headers))
                    conn.sendall(self.answer(method, headers))
                    if method == "TEARDOWN":
                        break
                    continue
                more = conn.recv(65536)
                if not more:
                    break
                data += more
        finally:
            conn.close()
            self.listener.close()

    def answer(self, method, headers):
        cseq = headers.get("cseq", "0")
        if self.digest and "authorization" not in headers:
            return (
                f'RTSP/1.0 401 Unauthorized\r\nCSeq: {cseq}\r\nWWW-Authenticate: Digest realm="cam", nonce="abc123"\r\n\r\n'
            ).encode()
        extra, body = "", ""
        if method == "DESCRIBE":
            body = self.sdp
            extra = f"Content-Type: application/sdp\r\nContent-Length: {len(body)}\r\n"
        elif method == "SETUP":
            extra = "Transport: RTP/AVP/TCP;unicast;interleaved=2-3\r\nSession: s3ss10n;timeout=60\r\n"
        return f"RTSP/1.0 200 OK\r\nCSeq: {cseq}\r\n{extra}\r\n{body}".encode()


class Backchannel(unittest.TestCase):
    def frames(self, count=5):
        import struct

        return [struct.pack("<160h", *[((i * 37 + n * 911) % 60000) - 30000 for i in range(160)]) for n in range(count)]

    def test_g711_matches_the_reference_implementation(self):
        import struct

        from phone_bridge import backchannel

        try:
            import audioop
        except ImportError:  # removed from newer Python versions
            self.skipTest("audioop is not available")
        pcm = struct.pack("<65536h", *range(-32768, 32768))
        self.assertEqual(backchannel.encode(pcm, "PCMU"), audioop.lin2ulaw(pcm, 2))
        self.assertEqual(backchannel.encode(pcm, "PCMA"), audioop.lin2alaw(pcm, 2))
        self.assertEqual(backchannel.encode(b"\x01\x02\x03\x04", "L16"), b"\x02\x01\x04\x03")
        self.assertEqual(
            backchannel.upsample(struct.pack("<3h", 0, 100, 200)), struct.pack("<6h", 0, 50, 100, 150, 200, 200)
        )

    def test_finds_the_talk_track(self):
        from phone_bridge import backchannel

        self.assertEqual(backchannel.find_backchannel(GO2RTC_SDP), ("trackID=1", 0, "PCMU", 8000))
        camera = (
            "v=0\r\nm=video 0 RTP/AVP 96\r\na=control:track1\r\na=recvonly\r\n"
            "m=audio 0 RTP/AVP 97\r\na=rtpmap:97 MPEG4-GENERIC/16000\r\na=control:track2\r\na=recvonly\r\n"
            "m=audio 0 RTP/AVP 8 0\r\na=control:rtsp://cam/track3\r\na=sendonly\r\n"
        )
        self.assertEqual(backchannel.find_backchannel(camera), ("rtsp://cam/track3", 8, "PCMA", 8000))
        wide = "v=0\r\nm=audio 0 RTP/AVP 97\r\na=rtpmap:97 L16/16000\r\na=control:t\r\na=sendonly\r\n"
        self.assertEqual(backchannel.find_backchannel(wide), ("t", 97, "L16", 16000))
        with self.assertRaises(backchannel.TalkError):  # a stream without two-way audio
            backchannel.find_backchannel("v=0\r\nm=audio 0 RTP/AVP 8\r\na=control:t\r\na=recvonly\r\n")
        with self.assertRaises(backchannel.TalkError):  # a codec we cannot send
            backchannel.find_backchannel("v=0\r\nm=audio 0 RTP/AVP 96\r\na=rtpmap:96 opus/48000/2\r\na=sendonly\r\n")

    def talk(self, server, url, count=5):
        import time

        from phone_bridge import backchannel

        sender = backchannel.BackchannelSender(url, "door")
        sender.start()
        frames = self.frames(count)
        deadline = time.time() + 5
        while not sender.connected and not sender.error and time.time() < deadline:
            time.sleep(0.01)
        for frame in frames:
            sender.feed(frame)
        while sender.frames_sent < count and not sender.error and time.time() < deadline:
            time.sleep(0.01)
        sender.close()
        sender.join(3)
        server.thread.join(3)
        return sender, frames

    def test_sends_the_call_audio_to_go2rtc(self):
        import struct

        from phone_bridge import backchannel

        server = FakeRtspServer()
        url = f"rtsp://127.0.0.1:{server.port}/door?backchannel=1"
        sender, frames = self.talk(server, url)
        self.assertEqual(sender.error, "")
        methods = [method for method, _, _ in server.requests]
        self.assertEqual(methods, ["DESCRIBE", "SETUP", "PLAY", "TEARDOWN"])
        describe, setup = server.requests[0], server.requests[1]
        self.assertNotIn("require", describe[2])  # go2rtc style: the query asks for the talk track
        self.assertEqual(setup[1], f"{url}/trackID=1")
        self.assertIn("RTP/AVP/TCP", setup[2]["transport"])
        self.assertEqual(server.requests[2][2].get("session"), "s3ss10n")
        self.assertEqual([channel for channel, _ in server.packets], [2] * 5)  # the channel the server chose
        payloads = [packet[12:] for _, packet in server.packets]
        self.assertEqual(payloads, [backchannel.encode(frame, "PCMU") for frame in frames])
        headers = [struct.unpack(">BBHII", packet[:12]) for _, packet in server.packets]
        self.assertTrue(all(first == 0x80 and payload_type == 0 for first, payload_type, _, _, _ in headers))
        self.assertEqual([(h[2] - headers[0][2]) & 0xFFFF for h in headers], [0, 1, 2, 3, 4])
        self.assertEqual([(h[3] - headers[0][3]) & 0xFFFFFFFF for h in headers], [0, 160, 320, 480, 640])

    def test_camera_style_with_login(self):
        server = FakeRtspServer(digest=True)
        sender, _ = self.talk(server, f"rtsp://admin:s3cret@127.0.0.1:{server.port}/stream", count=2)
        self.assertEqual(sender.error, "")
        methods = [method for method, _, _ in server.requests]
        self.assertEqual(methods[:3], ["DESCRIBE", "DESCRIBE", "SETUP"])  # asked again with the login
        describe = server.requests[1]
        self.assertEqual(describe[2].get("require"), "www.onvif.org/ver20/backchannel")
        self.assertIn('Digest username="admin"', describe[2].get("authorization", ""))
        self.assertNotIn("s3cret", str(server.requests))  # the password itself never travels
        self.assertNotIn("admin:", describe[1])  # and is not in the request URL
        self.assertEqual(len(server.packets), 2)

    def test_stream_without_a_talk_track(self):
        sdp = "v=0\r\nm=audio 0 RTP/AVP 8\r\na=rtpmap:8 PCMA/8000\r\na=control:trackID=0\r\na=recvonly\r\n"
        server = FakeRtspServer(sdp=sdp)
        sender, _ = self.talk(server, f"rtsp://127.0.0.1:{server.port}/door?backchannel=1", count=1)
        self.assertIn("no talk-back track", sender.error)
        self.assertEqual(server.packets, [])

    def test_nothing_listening(self):
        import socket

        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        from phone_bridge import backchannel

        sender = backchannel.BackchannelSender(f"rtsp://user:pw@127.0.0.1:{port}/x?backchannel=1")
        sender.start()
        sender.join(8)
        self.assertTrue(sender.error)
        self.assertNotIn("pw", sender.error)


class FakeTalker:
    def __init__(self, url, label):
        self.url, self.label, self.error, self.closed, self.fed = url, label, "", False, []

    def feed(self, pcm):
        self.fed.append(pcm)

    def close(self):
        self.closed = True


class TalkEngine(FakeEngine):
    def __init__(self):
        super().__init__()
        self.sink = None

    def start_capture(self, call, sink):
        self.sink = sink
        self.log.append(("capture", "on"))

    def stop_capture(self):
        if self.sink is not None:
            self.log.append(("capture", "off"))
        self.sink = None


class Talk(unittest.TestCase):
    """The talk step against the real Bridge, with a fake SIP engine and a fake talker."""

    STREAMS = [
        {"name": "door", "url": "rtsp://go2rtc:8554/door", "talk_url": "rtsp://go2rtc:8554/door?backchannel=1"},
        {"name": "yard", "url": "rtsp://go2rtc:8554/yard"},
    ]

    def setUp(self):
        self.now = 0.0
        self.api = FakeApi()
        self.talkers = []

        def make_talker(url, label):
            self.talkers.append(FakeTalker(url, label))
            return self.talkers[-1]

        self.bridge = bridge.Bridge(
            cfg(contacts=[{"name": "dana", "number": "0501234567"}], streams=self.STREAMS, dtmf_timeout=1),
            self.api,
            audio.Player(),
            clock=lambda: self.now,
            make_source=lambda source, live, label: audio.ToneSource("alert"),
            background=lambda fn: fn(),
            make_talker=make_talker,
        )
        self.engine = self.bridge.engine = TalkEngine()
        self.call = object()
        self.bridge.on_incoming(self.call, '"Dana" <sip:0501234567@pbx>')
        self.bridge.tick()
        self.bridge.on_call_state(self.call, "answered", 200, "OK")

    def tick(self, seconds=0.1):
        for _ in range(max(1, int(seconds / 0.02))):
            self.now += 0.02
            self.bridge.tick()

    def test_talk_command_connects_both_directions(self):
        self.bridge.handle_command({"command": "talk", "talk": "door"})
        self.tick()
        self.assertEqual(self.bridge.session.step.label, "talk door")
        self.assertEqual(
            (self.talkers[0].url, self.talkers[0].label), ("rtsp://go2rtc:8554/door?backchannel=1", "door")
        )
        self.engine.sink(b"\x00" * 320)  # what the caller says reaches the talker
        self.assertEqual(len(self.talkers[0].fed), 1)
        self.assertIsNotNone(self.bridge.player.source)  # and the caller hears the stream

    def test_star_ends_the_talk_and_keeps_the_call(self):
        self.bridge.handle_command({"command": "talk", "talk": "door"})
        self.tick()
        self.bridge.on_dtmf(self.call, "*")
        self.assertTrue(self.talkers[0].closed)
        self.assertIsNone(self.engine.sink)
        self.assertIsNone(self.bridge.session.step)
        self.assertIsNotNone(self.bridge.session)
        self.assertNotIn(("hangup", 0), self.engine.log)

    def test_codes_still_arrive_during_a_talk(self):
        self.bridge.handle_command({"command": "talk", "talk": "door"})
        self.tick()
        self.bridge.on_dtmf(self.call, "1")
        self.tick(1.2)
        codes = [data["code"] for kind, data in self.api.events if kind == bridge.EVENT_DTMF]
        self.assertEqual(codes, ["1"])
        self.assertFalse(self.talkers[0].closed)  # opening the door does not end the conversation

    def test_duration_ends_it(self):
        self.bridge.handle_command({"command": "talk", "talk": "door", "duration": 2})
        self.tick(1.5)
        self.assertFalse(self.talkers[0].closed)
        self.tick(1.0)
        self.assertTrue(self.talkers[0].closed)
        self.assertIsNone(self.engine.sink)

    def test_hanging_up_closes_the_talk(self):
        self.bridge.handle_command({"command": "talk", "talk": "door"})
        self.tick()
        self.bridge.on_call_state(self.call, "ended", 200, "OK")
        self.assertTrue(self.talkers[0].closed)
        self.assertIsNone(self.bridge.session)

    def test_another_command_closes_the_talk(self):
        self.bridge.handle_command({"command": "talk", "talk": "door"})
        self.tick()
        self.bridge.handle_command({"command": "tone", "tone": "ok"})
        self.assertTrue(self.talkers[0].closed)

    def test_listening_goes_on_when_talking_is_not_possible(self):
        self.bridge.handle_command({"command": "talk", "talk": "door"})
        self.tick()
        self.talkers[0].error = "the stream has no talk-back track"
        self.tick()
        self.assertTrue(self.talkers[0].closed)
        self.assertEqual(self.bridge.session.step.label, "talk door")  # still listening
        self.assertIsNotNone(self.bridge.player.source)

    def test_stream_without_talk_url_is_refused(self):
        self.bridge.handle_command({"command": "talk", "talk": "yard"})
        self.tick()
        self.assertEqual(self.talkers, [])
        with self.assertRaises(bridge.CommandError):
            bridge.parse_steps(self.bridge.cfg, {"talk": "yard"})
        with self.assertRaises(ConfigError):
            cfg(streams=[{"name": "x", "url": "rtsp://a/b", "talk_url": "http://a/b"}])

    def test_menu_key_starts_a_talk_and_star_goes_back(self):
        tree = menu.parse_menu(
            {
                "menus": {
                    "main": {"keys": {"1": {"menu": "door"}}},
                    "door": {"keys": {"1": {"talk": "door"}, "2": {"stream": "yard", "duration": 30}}},
                }
            }
        )
        menu.check_streams(tree, {"door": True, "yard": False})
        with self.assertRaises(ConfigError):
            menu.check_streams(tree, {"door": False, "yard": False})  # talk needs a talk_url
        with self.assertRaises(ConfigError):
            menu.check_streams(tree, {"door": True})  # unknown stream
        self.bridge.handle_command({"command": "hangup"})
        self.bridge.on_call_state(self.call, "ended", 200, "OK")
        self.bridge.menu_tree = tree
        self.call = object()
        self.bridge.on_incoming(self.call, '"Dana" <sip:0501234567@pbx>')
        self.bridge.tick()
        self.bridge.on_call_state(self.call, "answered", 200, "OK")
        for key in "11":
            self.now += 0.3
            self.bridge.on_dtmf(self.call, key)
            self.bridge.tick()
        self.assertEqual(self.bridge.session.step.label, "talk door")
        self.assertEqual(len(self.talkers), 1)
        events = [data for kind, data in self.api.events if kind == bridge.EVENT_MENU]
        self.assertEqual((events[-1]["action"], events[-1]["stream"], events[-1]["menu"]), ("talk", "door", "door"))
        self.bridge.on_dtmf(self.call, "*")
        self.bridge.tick()
        self.assertTrue(self.talkers[0].closed)
        self.assertEqual(self.bridge.session.menu, "main")
        self.assertTrue(getattr(self.bridge.session.step, "menu_announcement", False))


if __name__ == "__main__":
    unittest.main()
