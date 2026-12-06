# Changelog

All notable changes to this app are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the app uses
[Semantic Versioning](https://semver.org/).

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
