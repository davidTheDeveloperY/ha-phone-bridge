# Changelog

All notable changes to this app are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the app uses
[Semantic Versioning](https://semver.org/).

## 0.2.0

### Added

- `set_pin` step: the person on the call chooses the PIN on the keypad (typed
  twice). The digits are never logged and never sent to Home Assistant; the app
  stores the PIN in its own options. Optional spoken prompts from sound files.
  Reports the outcome with a `phone_bridge_pin` event.

### Changed

- While a caller still has to enter the PIN, a pause of 4 seconds ends the
  entry even when `dtmf_timeout` is shorter, so a short `dtmf_timeout` (fast
  single-key codes) no longer cuts a PIN in the middle.

## 0.1.0

First release.

### Added

- SIP extension (PJSIP) with registration, UDP or TCP, G.711 (PCMU/PCMA),
  optional G.722 and GSM.
- Outgoing calls from Home Assistant with tones, sound files, text-to-speech
  through any Home Assistant TTS engine, and live audio from RTSP/HTTP streams.
- Incoming calls with keypad codes sent to Home Assistant as
  `phone_bridge_dtmf` events; call progress as `phone_bridge_call` events.
- Built-in OpenVPN and WireGuard client that stays inside the app, routes only
  chosen networks and never accepts a default route.
- Call rules: contacts list, PIN, block entities, hourly limit, maximum call
  length, ring and idle timeouts.
- Optional status entities through MQTT discovery.
