# Phone Bridge for Home Assistant

A Home Assistant app (add-on) that makes Home Assistant a **SIP extension of
your phone system**.

- Home Assistant can **call a phone** and play a tone, a sound file, a spoken
  message or the **live audio of a camera**.
- **Intercom:** talk to a doorbell or camera with two-way audio through the
  call, directly or through go2rtc.
- You can **call Home Assistant** and type codes on the keypad. Each code
  becomes an event with the caller's number, for your automations.
- Optional built-in **OpenVPN / WireGuard client** for a PBX behind a VPN. The
  tunnel stays inside the app, routes only the networks you choose and never
  touches the routing of your Home Assistant host.
- Call rules: a contacts list, an optional PIN, hourly and per-call limits, and
  "block" entities (do-not-disturb, Shabbat and holidays).

Works with any standard SIP PBX (Asterisk, FreePBX, 3CX, FRITZ!Box, hosted
PBX services and others).

[![Open your Home Assistant instance and show the app store with this repository pre-filled.](https://my.home-assistant.io/badges/supervisor_store.svg)](https://my.home-assistant.io/redirect/supervisor_store/?repository_url=https%3A%2F%2Fgithub.com%2FdavidTheDeveloperY%2Fha-phone-bridge)

## Install

1. In Home Assistant open **Settings → Apps → App store** (older versions:
   Add-ons → Add-on store), open the menu (⋮) → **Repositories**, and add:

   ```text
   https://github.com/davidTheDeveloperY/ha-phone-bridge
   ```

   Or use the button above.
2. Install **Phone Bridge**, fill in the SIP account on the Configuration tab
   and start it.

Setup, commands, events and examples: [phone_bridge/DOCS.md](phone_bridge/DOCS.md).

### Without the Supervisor (Home Assistant Container)

The same image runs as a plain Docker container next to Home Assistant: it
talks to Home Assistant with a long-lived access token and takes commands over
MQTT. Start from [examples/standalone](examples/standalone).

## Apps in this repository

### [Phone Bridge](./phone_bridge)

![Supports aarch64 Architecture][aarch64-shield]
![Supports amd64 Architecture][amd64-shield]

_Makes Home Assistant a SIP extension of your PBX._

## Status

Early releases (0.x). It is tested end to end against Asterisk, with and
without OpenVPN and WireGuard, under a mock Supervisor and standalone, and with
go2rtc for camera audio in both directions (see [tests](tests)). SIP over TLS
and SRTP are not there yet.

## Development

```shell
# unit tests (plain Python, no dependencies)
python3 -m unittest discover -s tests -p "test_unit.py"

# end-to-end tests: builds the app image and runs it against a test PBX in Docker
python3 tests/run_tests.py
```

The end-to-end bench starts Asterisk (with an OpenVPN server and a WireGuard
peer), a mock Home Assistant API, an MQTT broker and go2rtc, then drives the
app the way Home Assistant does. Nothing outside Docker is touched.

## License

[GPL-3.0-or-later](LICENSE). The app builds on [PJSIP](https://www.pjsip.org/)
(GPL), [OpenVPN](https://openvpn.net/), [WireGuard](https://www.wireguard.com/)
and [FFmpeg](https://ffmpeg.org/). The icon uses the "phone" glyph from
[Material Design Icons](https://pictogrammers.com/library/mdi/) (Apache License 2.0).

[aarch64-shield]: https://img.shields.io/badge/aarch64-yes-green.svg
[amd64-shield]: https://img.shields.io/badge/amd64-yes-green.svg
