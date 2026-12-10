# Phone Bridge

Phone Bridge registers Home Assistant as one SIP extension of your phone system
(PBX). With it, Home Assistant can:

- **Call a phone** and play a tone, a sound file, a spoken message, or the
  **live audio of a camera** (any RTSP or HTTP stream, for example from go2rtc
  or Frigate).
- **Be called.** A caller hears a ready tone and can type codes on the keypad.
  Every code arrives in Home Assistant as an event that carries the caller's
  number, so an automation can decide what to do: arm something, open
  something, or let the caller listen to a room.
- Reach a PBX that is only available through a VPN. The app has a built-in
  **OpenVPN and WireGuard client that stays inside the app**: it never changes
  the routing of your Home Assistant host, of other apps or of Tailscale.

It works with any standard SIP PBX (Asterisk, FreePBX, 3CX, FRITZ!Box, hosted
PBX services and others).

## Before you start

You need from your PBX: the server address, an extension (username) and its
password. If the PBX is reached over a VPN, you also need the OpenVPN (`.ovpn`)
or WireGuard (`.conf`) file for this device.

## Quick start

1. Install the app and open its **Configuration** tab.
2. Under **SIP account** enter the server, the extension and the password.
3. Add at least one entry under **Contacts**. By default the app only calls,
   and only answers, numbers in this list.
4. Start the app and open the **Log** tab. You should see
   `Registered with the PBX as extension ...`.
5. In Home Assistant go to **Developer tools → Actions** and run:

   ```yaml
   action: hassio.app_stdin
   data:
     app: local_phone_bridge # pick "Phone Bridge" in the UI; the id differs per install
     input:
       command: call
       target: dana # a contact name, or a number
       tone: alert
   ```

   The phone rings, plays three beeps and the call ends.

On Home Assistant versions that do not have `hassio.app_stdin` yet, use
`hassio.addon_stdin` with `addon:` instead of `app:`.

## Configuration

### SIP account (`sip`)

| Option | Meaning |
| --- | --- |
| `server` | PBX host name or IP address, optionally with `:port` (default 5060). |
| `username` | The extension or SIP user name. |
| `password` | The extension's password. |
| `auth_username` | Only if the PBX uses a different name for authentication. |
| `display_name` | Name shown to the people you call. Default "Home Assistant". |
| `transport` | `udp` (default) or `tcp`. |
| `register` | Register with the PBX (default on). Needed to receive calls. |
| `register_interval` | Seconds between registration refreshes (default 300). |
| `local_port`, `rtp_port` | Local SIP port (5060) and first audio port (10000). |
| `public_address` | Address to announce to the PBX. Only for a PBX on your LAN that cannot handle NAT, see [Without a VPN](#without-a-vpn). |

### VPN (`vpn`)

| Option | Meaning |
| --- | --- |
| `type` | `none`, `openvpn` or `wireguard`. |
| `config_file` | File name inside the app's configuration folder, for example `client.ovpn`. |
| `routes` | Networks to send through the tunnel, for example `10.9.0.0/24`. Leave empty to use the `route` lines (OpenVPN) or `AllowedIPs` (WireGuard) written in your file. |
| `username`, `password` | Only for an OpenVPN server that asks for a user name and password. |
| `extra_args` | Extra OpenVPN command line options, for old servers (for example `--data-ciphers-fallback AES-256-CBC`). |

Put the VPN file in the app's configuration folder. With the Samba or SSH apps
it is the folder `addon_configs/<id>_phone_bridge/` (`local_phone_bridge` for a
local install). Certificates can be inside the file or next to it.

What the built-in VPN client guarantees:

- The tunnel exists only inside this app's container. The host's routes, DNS,
  other apps and other VPNs (Tailscale, WireGuard) are not touched.
- **Only the networks you list are routed** through the tunnel. Routes and DNS
  servers pushed by the VPN server are ignored, and a default route
  (`0.0.0.0/0`, `redirect-gateway`) is always refused.
- Commands inside the VPN file (`up`, `down`, `PostUp`, ...) are never run.
- If the tunnel is down, traffic for the routed networks is dropped rather than
  sent outside the tunnel, and the app does not talk SIP at all until the PBX
  is reachable through the tunnel.

Note: the PBX address in `sip.server` must be inside one of the routed
networks. Use its IP address if its name only resolves inside the VPN.

### Who may call and be called

| Option | Meaning |
| --- | --- |
| `contacts` | List of `name` and `number`. Names can be used as call targets. |
| `outgoing_calls` | `contacts` (default): only numbers in the list can be called. `any`: every number. `disabled`. |
| `incoming_calls` | `contacts` (default): only callers in the list are answered. `any`: everyone. `disabled`. |
| `pin` | Optional 4 to 12 digits. A caller must type the PIN and `#` before any code is passed on. Three wrong tries end the call. Recommended with `incoming_calls: any`. Can also be chosen on the phone, see [Setting the PIN on the phone](#setting-the-pin-on-the-phone). |
| `block_entities` | Entity ids. While any of them is not `off`, no call is placed, incoming calls are not answered and a call in progress is ended. Use it for do-not-disturb, night mode or Shabbat and holidays (for example `binary_sensor.jewish_calendar_issur_melacha_in_effect`). If an entity cannot be read, calls are blocked. |
| `max_calls_per_hour` | Safety limit for outgoing calls (default 6). |
| `max_call_minutes` | A call is ended after this many minutes (default 15). |
| `ring_timeout` | Seconds to wait for an answer (default 40). |
| `idle_timeout` | An answered call with nothing playing and no key presses ends after this many seconds (default 30). |

Numbers are compared without country or trunk prefix, so `0501234567` and
`+972501234567` are the same contact. Short numbers (extensions) must match
exactly.

### Audio

| Option | Meaning |
| --- | --- |
| `streams` | List of `name` and `url` (rtsp://, http://, https://, rtmp://). Commands refer to a stream by name, so camera passwords stay in the app options. Optional `talk_url` (rtsp://) for speaking to the camera, see [Talking to a camera](#talking-to-a-camera-intercom). |
| `tts_engine` | Text-to-speech entity for spoken messages, for example `tts.google_translate_en_com`. |
| `tts_language` | Language for the engine, for example `he`. |
| `codecs` | Audio codecs in order of preference. Default `PCMU`, `PCMA`. |
| `mqtt` | Optional. `host`, `port`, `username`, `password`, `ssl` to use your own broker instead of the one Home Assistant offers; `commands: true` to accept commands on the topic `phone_bridge/command`. See [Running without the Supervisor](#running-without-the-supervisor-standalone). |
| `menu_file` | Optional YAML file that describes a phone menu with sub-menus, see [Phone menu with sub-menus](#phone-menu-with-sub-menus). |
| `prompts` | Optional sound files for people who call in: `pin` (asks for the PIN when the call is answered), `menu` (lists your codes; played after the correct PIN, or on answer when no PIN is set) and `wrong_pin`. A prompt stops when the caller presses a key. |
| `feedback_tones` | Play a ready tone when a call is answered and a short tone after each code (default on). Used where no prompt file is set. |
| `dtmf_timeout` | A code ends with `#`, or after this many seconds without a key (default 3). |

Sound files go in the `sounds` folder inside the app's configuration folder.
Any format ffmpeg can read works (wav, mp3, ogg, ...).

For a camera in Frigate, use its go2rtc restream, for example
`rtsp://ccab4aaf-frigate:8554/camera_name` (the host name is the Frigate app's
id with `_` replaced by `-`).

## Commands

Send commands with the `hassio.app_stdin` action; `input` is the command.

| Command | Fields | What it does |
| --- | --- | --- |
| `call` | `target`, then what to play (below), `keep_open` | Calls a contact or number. After playing, the call ends, unless `keep_open: true` (then it waits for key presses until `idle_timeout`). Without anything to play it sounds the `alert` tone twice. |
| `say` | `message`, `language`, `tts_engine`, `repeat` | Speaks in the current call. |
| `play` | `play` (file name) | Plays a sound file in the current call. |
| `stream` | `stream` (name), `duration` | Connects a live stream to the current call. Without `duration` it stays until the call ends or the caller presses `*`. |
| `talk` | `talk` (stream name), `duration` | Two-way audio with a camera: like `stream`, and the caller's voice goes to the stream's `talk_url`. See [Talking to a camera](#talking-to-a-camera-intercom). |
| `tone` | `tone`: `ready`, `ok`, `error`, `beep`, `alert` | Plays a signal tone. |
| `steps` | `steps`: list | Plays several things in order (below). |
| `menu` | `menu` (name, optional) | Puts the current call into the menu tree, at the start menu or the named one. `menu: "off"` leaves it. See [Phone menu with sub-menus](#phone-menu-with-sub-menus). |
| `stop` | | Stops what is playing; the call stays open. |
| `hangup` | | Ends the call. |
| `dtmf` | `digits` | Sends key presses to the other side (for door openers or phone menus). |
| `status` | | Writes the current state to the log. |

What to play can be given directly (`tone:`, `play:`, `say:`, `stream:`), or as
a list of steps that run in order:

```yaml
action: hassio.app_stdin
data:
  app: local_phone_bridge
  input:
    command: call
    target: "0501234567"
    steps:
      - tone: alert
      - say: "Water leak in the kitchen"
        repeat: 2
      - stream: kitchen
        duration: 60
      - hangup: true
```

Step types: `tone`, `play`, `say` (with optional `language`, `tts_engine`,
`repeat`), `stream` and `talk` (with optional `duration` in seconds), `wait`
(seconds), `set_pin` and `hangup`.

### Setting the PIN on the phone

The `set_pin` step lets the person on the call choose the PIN themselves: they
type it (4 to 12 digits, then `#`), type it again, and the app saves it in its
own options. The digits are never written to the log and never sent to Home
Assistant, so the PIN does not pass through automations, the logbook or a chat.
The new PIN applies from the next call.

```yaml
action: hassio.app_stdin
data:
  app: local_phone_bridge
  input:
    command: call
    target: dana
    steps:
      - set_pin: true
```

Without sound files the step uses tones: the ready tone asks for the PIN, one
beep asks for it again, the confirmation tone means saved, the error tone means
"try again" (three tries). For spoken prompts give files from the `sounds`
folder: `set_pin: {enter: pin_enter.wav, again: pin_again.wav, saved:
pin_saved.wav, mismatch: pin_mismatch.wav, invalid: pin_invalid.wav}` (each is
optional).

## Events

**`phone_bridge_call`** is fired when a call changes state.

| Field | Values |
| --- | --- |
| `state` | `dialing`, `ringing`, `answered`, `authenticated` (a caller entered the correct PIN), `ended` |
| `direction` | `incoming`, `outgoing` |
| `number`, `name` | The other side; `name` is the contact name or empty |
| `call_id` | Same for all events of one call |
| `reason` | Only for `ended`: `completed`, `remote_hangup`, `no_answer`, `busy`, `declined`, `cancelled`, `failed`, `blocked`, `not_allowed`, `not_registered`, `rate_limited`, `invalid`, `idle`, `max_duration`, `pin_failed`, `shutdown` |
| `duration` | Only for `ended`: seconds since the call was answered |

**`phone_bridge_dtmf`** is fired when the other side typed a code.

| Field | Values |
| --- | --- |
| `code` | The digits typed before `#` (or before the pause) |
| `direction`, `number`, `name`, `call_id` | As above |

On the phone: type the digits and `#`. `*` clears what was typed.

**`phone_bridge_pin`** is fired when a `set_pin` step ends. `result` is `saved`,
`failed` (three bad tries, or the options could not be saved), `timeout` or
`aborted` (the call ended first). It carries `direction`, `number`, `name` and
`call_id`, never the PIN.

### Example: listen to a room by calling in

```yaml
automation:
  - alias: "Phone: 1# plays the nursery"
    triggers:
      - trigger: event
        event_type: phone_bridge_dtmf
        event_data:
          code: "1"
    actions:
      - action: hassio.app_stdin
        data:
          app: local_phone_bridge
          input:
            command: stream
            stream: nursery
```

### Example: call me when something happens

```yaml
automation:
  - alias: "Phone: call on smoke alarm"
    triggers:
      - trigger: state
        entity_id: binary_sensor.smoke
        to: "on"
    actions:
      - action: hassio.app_stdin
        data:
          app: local_phone_bridge
          input:
            command: call
            target: dana
            steps:
              - tone: alert
              - say: "Smoke alarm at home"
                repeat: 3
```

### Example: act only for a known caller

```yaml
triggers:
  - trigger: event
    event_type: phone_bridge_dtmf
    event_data:
      code: "77"
conditions:
  - "{{ trigger.event.data.name in ['dana', 'alex'] }}"
```

## Talking to a camera (intercom)

With a camera that has two-way audio (a doorbell, for example) a call can be an
intercom: the caller hears the camera and what the caller says comes out of the
camera's speaker.

Give the stream a `talk_url` next to its `url`:

```yaml
streams:
  - name: door
    url: rtsp://go2rtc:8554/door # what the caller hears
    talk_url: rtsp://go2rtc:8554/door?backchannel=1 # where the caller's voice goes
```

**Through go2rtc (recommended).** go2rtc (also the one inside Frigate) already
holds the camera; `?backchannel=1` on its RTSP address asks it for a talk track
and it passes the audio on. The camera keeps one connection. The go2rtc stream
must have two-way audio enabled, that is, its camera source must not end with
`#backchannel=0`. If your main stream needs `#backchannel=0` (some doorbells
misbehave otherwise), add a second go2rtc stream for talking:

```yaml
# go2rtc.yaml
streams:
  door: rtsp://user:pass@192.168.1.20:554/stream#backchannel=0
  door_talk: rtsp://user:pass@192.168.1.20:554/stream
```

and use `talk_url: rtsp://go2rtc:8554/door_talk?backchannel=1`.

**Straight to the camera.** A `talk_url` without `backchannel=1` is treated as an
ONVIF (Profile T) camera: `rtsp://user:pass@192.168.1.20:554/stream`. This
opens one more connection to the camera.

The camera's talk track must accept PCMU, PCMA or L16 at 8 kHz, which nearly
all do. If it does not, the log says what it offers.

Start it with the `talk` step or command; `duration` is optional:

```yaml
action: hassio.app_stdin
data:
  app: local_phone_bridge
  input:
    command: call
    target: dana
    steps:
      - tone: alert
      - talk: door
        duration: 120
```

- The caller ends it with `*`; the call itself goes on (codes, menu).
- Codes typed during the talk still arrive as `phone_bridge_dtmf` events, so
  "press 1 to open the door" is an ordinary automation.
- If the talk track cannot be opened, the caller still hears the camera and the
  log explains why speaking is not available.
- Expect some echo: the camera's microphone hears its own speaker.

A doorbell that calls you: trigger on the ring, place a call with
`steps: [{talk: door}]` and `keep_open: true`, and handle the code that opens
the door. In a [phone menu](#phone-menu-with-sub-menus) a key can start it
directly: `"1": { talk: door }` (or `{ stream: door }` to only listen).

## Phone menu with sub-menus

For more than a handful of codes, describe a menu in a YAML file, put it in the
app's configuration folder (next to the `sounds` folder) and name it in the
`menu_file` option, for example `menu.yaml`:

```yaml
start: main
menus:
  main:
    prompt: menu_main.wav # "For the boiler press 1, for the camera press 2"
    keys:
      "1": { menu: boiler }
      "2": { menu: camera }
  boiler:
    prompt: menu_boiler.wav # "To turn on press 1, off 2, status 3, back star"
    keys:
      "1": { action: boiler_on, then: back }
      "2": { action: boiler_off, then: back }
      "3": { action: boiler_status }
  camera:
    prompt: menu_camera.wav
    keys:
      "1": { action: camera_listen }
```

- A caller reaches the `start` menu when the call is answered (after the PIN,
  if one is set). A key acts the moment it is pressed; no `#` is needed.
- A key opens another menu (`menu:`) or fires an action (`action:`). A key
  can also start a live stream or an intercom by itself, without an
  automation: `{ stream: name }` or `{ talk: name }`, optionally with
  `duration`. It ends with `*` (back) or when the time is up, and the menu is
  spoken again.
- In every menu `*` returns to the previous menu and `0` plays the menu again.
  Change them with `back_key:` and `repeat_key:` at the top of the file.
- `then:` says where the caller goes after an action: `stay` (default), `back`
  (the previous menu), `main`, or `hangup`. With `back` and `main` the menu is
  spoken again once your automation's answer has finished playing.
- `prompt` is a file in the `sounds` folder. Without one a short tone is played.
- A key that is not in the menu gets the error tone and the menu again.

Each action arrives in Home Assistant as a **`phone_bridge_menu`** event with
`action`, `menu`, `key`, `direction`, `number`, `name` and `call_id`:

```yaml
automation:
  - alias: "Phone menu: boiler on"
    triggers:
      - trigger: event
        event_type: phone_bridge_menu
        event_data:
          action: boiler_on
    actions:
      - action: switch.turn_on
        target:
          entity_id: switch.boiler
      - action: hassio.app_stdin
        data:
          app: local_phone_bridge
          input: { command: play, play: boiler_is_on.wav }
```

Calls that Home Assistant places are not put into the menu by themselves; send
`{command: menu}` (or `{command: menu, menu: boiler}`) to do that, and
`{command: menu, menu: "off"}` to go back to plain codes. While a call is in a
menu, `phone_bridge_dtmf` events are not fired.

## Status entities

If Home Assistant has an MQTT broker (for example the Mosquitto app), a device
"Phone Bridge" appears with: **Registered** (connected to the PBX), **Call**
(`idle`, `dialing`, `ringing`, `in_call`, with the other side as attributes)
and, with a VPN, **VPN**. Without MQTT everything else works the same.

## Without a VPN

The app runs on Home Assistant's internal app network, behind NAT. That is fine
for a PBX on the internet or one that handles NAT (most do; in Asterisk:
`rtp_symmetric`, `force_rport`, `rewrite_contact`). For a PBX on your LAN that
sends audio only to the announced address:

1. On the app's **Configuration** tab, under **Network**, enable the ports
   `5060/udp`, `10000/udp` and `10001/udp`.
2. Set `sip.public_address` to the LAN address of your Home Assistant host.

## Running without the Supervisor (standalone)

On Home Assistant Container (plain Docker, no Supervisor) there are no apps, so
run the same image as an ordinary container next to Home Assistant. A ready
example is in the repository under `examples/standalone`.

```yaml
services:
  phone-bridge:
    image: ghcr.io/davidthedevelopery/phone-bridge:latest
    restart: unless-stopped
    environment:
      HA_URL: http://homeassistant:8123 # how this container reaches Home Assistant
      HA_TOKEN: ${HA_TOKEN} # long-lived access token (Profile -> Security)
    volumes:
      - ./data:/data # options.json (or options.yaml); the app also writes here
      - ./config:/config:ro # VPN file, sounds/, menu.yaml
    # Only for the built-in VPN client:
    cap_add: [NET_ADMIN]
    devices: ["/dev/net/tun"]
```

What is different from the app:

- **Home Assistant** is reached directly at `HA_URL` with `HA_TOKEN`. Create
  the token in Home Assistant under your profile, Security, Long-lived access
  tokens, and keep it out of the compose file (an `.env` file next to it).
- **Options** are the same as in the app, written by hand in
  `data/options.json` (or `data/options.yaml`).
- **MQTT** is not found automatically: set `mqtt.host` (and `port`, `username`,
  `password`, `ssl` as needed). MQTT gives the status entities and is how
  commands arrive.
- **Commands** are published to the topic `phone_bridge/command` as JSON, since
  the `hassio.app_stdin` action does not exist:

  ```yaml
  action: mqtt.publish
  data:
    topic: phone_bridge/command
    payload: '{"command": "call", "target": "dana", "tone": "alert"}'
  ```

  Do not set `retain`; retained commands are ignored. Protect the broker with a
  user name and password: whoever can publish to it can place calls.
- **PIN chosen on the phone** (`set_pin`) is saved to `data/pin` and wins over
  `pin` in the options. Delete the file to go back to the options.
- **Network.** No host networking is needed. The container must reach Home
  Assistant, the MQTT broker and the PBX. `NET_ADMIN` and `/dev/net/tun` are
  only for the built-in VPN client, whose tunnel stays inside this container.
  For a PBX on your LAN that cannot handle NAT, publish UDP ports 5060, 10000
  and 10001 and set `sip.public_address`.

Events (`phone_bridge_call`, `phone_bridge_dtmf`, `phone_bridge_menu`,
`phone_bridge_pin`) arrive in Home Assistant the same way in both modes.

Under the Supervisor you can also turn on commands over MQTT with
`mqtt.commands: true`; it is off by default there.

## Security notes

- The SIP password and VPN keys stay in the app options and the app's
  configuration folder. They are part of Home Assistant backups, so encrypt
  your backups.
- SIP signalling and audio are not encrypted by this version (no TLS/SRTP).
  Use it on a trusted network or through the VPN.
- Caller numbers can be forged on the public phone network. For anything
  sensitive, set a `pin`, and check the caller in your automation as well.
- The app needs the `NET_ADMIN` permission and `/dev/net/tun` only for the
  built-in VPN. It does not use the host network.

## Limits of this version

- One call at a time; a second caller hears busy.
- Talking to a camera needs two-way audio over RTSP (ONVIF Profile T, directly
  or through go2rtc) with a G.711 or L16 talk track at 8 kHz.
- No SIP over TLS and no SRTP yet.

## Troubleshooting

- **"Waiting for the VPN tunnel to the PBX"**: the tunnel is not up, or the PBX
  address is not inside a routed network. Check `vpn.routes` and the lines
  starting with `openvpn:` in the log. Set `log_level: debug` for full VPN and
  SIP logs.
- **"Not registered with the PBX (401/403 ...)"**: wrong user name or password.
- **"(408 ...)" or no answer from the server**: wrong address, or a firewall.
- **The phone rings but there is no sound**: with a PBX on your LAN, see
  [Without a VPN](#without-a-vpn).
- **A stream is silent**: check that the camera stream has an audio track and
  that the URL works from another player.
- **"Call ... not placed: calls are blocked by ..."**: one of the
  `block_entities` is on or cannot be read.
