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

from phone_bridge import audio, bridge, config, vpn  # noqa: E402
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


if __name__ == "__main__":
    unittest.main()
