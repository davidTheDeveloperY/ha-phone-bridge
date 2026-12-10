# Changelog

All notable changes to this app are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the app uses
[Semantic Versioning](https://semver.org/).

## 0.6.0

### Added

- Talk-back (intercom): the caller hears a camera and speaks through its
  speaker at the same time. New `talk` step and command
  (`{talk: door, duration: 120}`), and a new `talk_url` next to `url` in
  `streams`. The caller's audio is sent over RTSP to the stream's backchannel:
  to go2rtc (`rtsp://host:8554/stream?backchannel=1`), so the camera keeps a
  single connection, or straight to an ONVIF camera. Codecs PCMU, PCMA and L16
  at 8 kHz.
- `*` ends listening or talking (`stream`, `talk`); the call goes on.
- Menu keys can start `stream` or `talk` by themselves
  (`"1": {talk: door}`), without an automation; the menu is spoken again when
  it ends.

### Fixed

- Log lines written by other parts of the app in the moment the SIP stack
  started could be lost.

## 0.5.0

### Added

- Standalone mode: the same image runs as a plain Docker container next to
  Home Assistant Container, without the Supervisor. Set `HA_URL` and `HA_TOKEN`
  (a long-lived access token); options come from `/data/options.json` (or
  `options.yaml`) and user files from `/config`. See the documentation and
  `examples/standalone` in the repository.
- `mqtt` options: use your own broker (host, port, user name, password, TLS)
  instead of the one the Supervisor offers.
- Commands over MQTT on the topic `phone_bridge/command`: always on in
  standalone mode, off under the Supervisor unless `mqtt.commands` is set.
  Retained messages are ignored.
- Standalone: a PIN chosen on the phone (`set_pin`) is saved to `/data/pin`.

Nothing changes for installations under the Supervisor.

## 0.4.0

### Added

- Phone menu with sub-menus (`menu_file` option): a YAML file describes menus,
  their spoken prompts and what each key does: open a sub-menu, or fire an
  action that reaches Home Assistant as a `phone_bridge_menu` event. Keys act
  the moment they are pressed. `*` goes back to the previous menu and `0`
  repeats the menu (both can be changed). After an action the caller can stay,
  go back, return to the main menu or be hung up (`then`), and the menu is
  spoken again after Home Assistant's answer has played.
- `menu` command to put any call into a menu.

## 0.3.0

### Added

- `prompts` option: optional sound files for people who call in. `pin` asks for
  the PIN, `menu` lists the codes (played after the correct PIN, or on answer
  when no PIN is set) and `wrong_pin` follows a wrong PIN. A prompt stops as
  soon as the caller presses a key. Without files the tones are used as before.
- `phone_bridge_call` event with state `authenticated` when a caller has
  entered the correct PIN.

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
