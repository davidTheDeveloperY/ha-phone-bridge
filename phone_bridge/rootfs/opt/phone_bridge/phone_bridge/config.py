"""App options: loading, validation and the phone-number rules."""

from __future__ import annotations

import ipaddress
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

OPTIONS_PATH = Path(os.environ.get("PHONE_BRIDGE_OPTIONS", "/data/options.json"))
CONFIG_DIR = Path(os.environ.get("PHONE_BRIDGE_CONFIG_DIR", "/config"))
SOUNDS_DIR = CONFIG_DIR / "sounds"
RUN_DIR = Path(os.environ.get("PHONE_BRIDGE_RUN_DIR", "/run/phone_bridge"))
# Standalone mode keeps a PIN chosen on the phone here (the Supervisor keeps it
# in the app options instead). When the file exists it wins over the options.
PIN_FILE = OPTIONS_PATH.parent / "pin"

SUPPORTED_CODECS = {
    "PCMU": "PCMU/8000/1",
    "PCMA": "PCMA/8000/1",
    "G722": "G722/16000/1",
    "GSM": "GSM/8000/1",
}
POLICIES = ("contacts", "any", "disabled")
_DIALABLE = re.compile(r"^\+?[0-9*#]{1,32}$")
_ENTITY_ID = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")
_NAME = re.compile(r"^[A-Za-z0-9_\-]{1,32}$")
_SOUND_FILE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]{0,63}$")


class ConfigError(ValueError):
    """The app options are missing something or contain an invalid value."""


def digits_only(number: str) -> str:
    return re.sub(r"\D", "", number or "")


def numbers_match(a: str, b: str) -> bool:
    """True when two phone numbers mean the same line.

    Short numbers (extensions) must be equal. Long numbers are compared without
    trunk or country prefixes, so 0501234567 equals +972501234567.
    """
    da, db = digits_only(a), digits_only(b)
    if not da or not db:
        return False
    if da == db:
        return True
    sa, sb = da.lstrip("0"), db.lstrip("0")
    shortest = min(len(sa), len(sb))
    if shortest < 7:
        return False
    return sa[-shortest:] == sb[-shortest:]


def number_from_uri(uri: str) -> str:
    """Extract the user part of a SIP URI such as '"Bob" <sip:201@pbx>'."""
    match = re.search(r"sips?:([^@;>\s]+)@", uri or "")
    if match:
        return match.group(1)
    match = re.search(r"sips?:([^;>\s]+)", uri or "")
    return match.group(1) if match else ""


@dataclass(frozen=True)
class Contact:
    name: str
    number: str


@dataclass(frozen=True)
class Stream:
    name: str
    url: str
    talk_url: str = ""  # RTSP address that takes audio for the camera's speaker


@dataclass(frozen=True)
class Prompts:
    """Optional sound files (in the sounds folder) for incoming calls."""

    pin: str = ""  # asks for the PIN
    menu: str = ""  # tells the caller which codes exist
    wrong_pin: str = ""  # after a wrong PIN


@dataclass(frozen=True)
class MqttConfig:
    """Own MQTT broker settings. Empty host: ask the Supervisor (app mode only)."""

    host: str = ""
    port: int = 1883
    username: str = ""
    password: str = ""
    ssl: bool = False
    commands: bool | None = None  # accept commands on MQTT; None = only in standalone mode


@dataclass(frozen=True)
class SipConfig:
    server: str
    username: str
    password: str
    auth_username: str = ""
    display_name: str = "Home Assistant"
    transport: str = "udp"
    register: bool = True
    register_interval: int = 300
    local_port: int = 5060
    rtp_port: int = 10000
    public_address: str = ""

    @property
    def host(self) -> str:
        """Server host without the port."""
        if self.server.startswith("["):
            return self.server[1:].split("]")[0]
        return self.server.rsplit(":", 1)[0] if self.server.count(":") == 1 else self.server

    @property
    def port(self) -> int:
        if self.server.startswith("["):
            rest = self.server.split("]")[1]
            return int(rest[1:]) if rest.startswith(":") else 5060
        if self.server.count(":") == 1:
            return int(self.server.rsplit(":", 1)[1])
        return 5060


@dataclass(frozen=True)
class VpnConfig:
    type: str = "none"
    config_file: str = ""
    routes: tuple[str, ...] = ()
    username: str = ""
    password: str = ""
    extra_args: tuple[str, ...] = ()

    @property
    def enabled(self) -> bool:
        return self.type != "none"

    @property
    def config_path(self) -> Path:
        return CONFIG_DIR / self.config_file


@dataclass(frozen=True)
class Config:
    sip: SipConfig
    vpn: VpnConfig = field(default_factory=VpnConfig)
    codecs: tuple[str, ...] = ("PCMU", "PCMA")
    contacts: tuple[Contact, ...] = ()
    outgoing_calls: str = "contacts"
    incoming_calls: str = "contacts"
    pin: str = ""
    block_entities: tuple[str, ...] = ()
    streams: tuple[Stream, ...] = ()
    prompts: Prompts = field(default_factory=Prompts)
    mqtt: MqttConfig = field(default_factory=MqttConfig)
    menu_file: str = ""
    tts_engine: str = ""
    tts_language: str = ""
    max_calls_per_hour: int = 6
    max_call_minutes: int = 15
    ring_timeout: int = 40
    idle_timeout: int = 30
    dtmf_timeout: int = 3
    feedback_tones: bool = True
    log_level: str = "info"

    # -- lookups ---------------------------------------------------------

    def contact_for(self, number: str) -> Contact | None:
        for contact in self.contacts:
            if numbers_match(contact.number, number):
                return contact
        return None

    def resolve_target(self, target: str) -> tuple[str, str]:
        """Turn a call target (contact name or number) into (number, name).

        Raises ConfigError when the target is not allowed by outgoing_calls.
        """
        target = str(target or "").strip()
        if not target:
            raise ConfigError("no call target given")
        if self.outgoing_calls == "disabled":
            raise ConfigError("outgoing calls are disabled in the app options")
        for contact in self.contacts:
            if contact.name.casefold() == target.casefold():
                return contact.number, contact.name
        number = re.sub(r"[\s\-()]", "", target)
        if not _DIALABLE.match(number):
            raise ConfigError(f"'{target}' is not a contact name or a dialable number")
        contact = self.contact_for(number)
        if contact:
            return contact.number, contact.name
        if self.outgoing_calls == "any":
            return number, ""
        raise ConfigError("the number is not in the contacts list (outgoing_calls: contacts)")

    def incoming_allowed(self, number: str) -> tuple[bool, str]:
        """(allowed, contact name) for an incoming caller."""
        contact = self.contact_for(number)
        name = contact.name if contact else ""
        if self.incoming_calls == "disabled":
            return False, name
        if self.incoming_calls == "any":
            return True, name
        return contact is not None, name

    def stream(self, name: str) -> Stream | None:
        for stream in self.streams:
            if stream.name.casefold() == str(name).casefold():
                return stream
        return None


def _network(value: str) -> str:
    try:
        net = ipaddress.ip_network(str(value).strip(), strict=False)
    except ValueError as err:
        raise ConfigError(f"vpn.routes: '{value}' is not a network like 10.9.0.0/24") from err
    if net.prefixlen == 0:
        raise ConfigError("vpn.routes: a default route (/0) is never allowed")
    return str(net)


def _int(raw: dict, key: str, default: int, low: int, high: int) -> int:
    try:
        value = int(raw.get(key, default))
    except (TypeError, ValueError) as err:
        raise ConfigError(f"{key} must be a number") from err
    if not low <= value <= high:
        raise ConfigError(f"{key} must be between {low} and {high}")
    return value


def parse(raw: dict) -> Config:
    """Validate the raw options and return a Config."""
    sip_raw = raw.get("sip") or {}
    server = str(sip_raw.get("server") or "").strip()
    username = str(sip_raw.get("username") or "").strip()
    password = str(sip_raw.get("password") or "")
    if not server or not username:
        raise ConfigError(
            "sip.server and sip.username are required: open the app's Configuration tab "
            "and enter your PBX address and extension"
        )
    if re.search(r"[\s/@<>]", server):
        raise ConfigError("sip.server must be a host name or IP address, optionally with :port")
    transport = str(sip_raw.get("transport") or "udp").lower()
    if transport not in ("udp", "tcp"):
        raise ConfigError("sip.transport must be udp or tcp")
    sip = SipConfig(
        server=server,
        username=username,
        password=password,
        auth_username=str(sip_raw.get("auth_username") or "").strip(),
        display_name=str(sip_raw.get("display_name") or "Home Assistant").replace('"', ""),
        transport=transport,
        register=bool(sip_raw.get("register", True)),
        register_interval=_int(sip_raw, "register_interval", 300, 60, 3600),
        local_port=_int(sip_raw, "local_port", 5060, 1024, 65535),
        rtp_port=_int(sip_raw, "rtp_port", 10000, 1024, 65000),
        public_address=str(sip_raw.get("public_address") or "").strip(),
    )

    vpn_raw = raw.get("vpn") or {}
    vpn_type = str(vpn_raw.get("type") or "none").lower()
    if vpn_type not in ("none", "openvpn", "wireguard"):
        raise ConfigError("vpn.type must be none, openvpn or wireguard")
    config_file = str(vpn_raw.get("config_file") or "").strip()
    if vpn_type != "none":
        if not config_file:
            raise ConfigError("vpn.config_file is required when a VPN is enabled")
        if config_file.startswith("/") or ".." in Path(config_file).parts:
            raise ConfigError("vpn.config_file must be a path inside the app's config folder")
    vpn = VpnConfig(
        type=vpn_type,
        config_file=config_file,
        routes=tuple(_network(r) for r in (vpn_raw.get("routes") or [])),
        username=str(vpn_raw.get("username") or ""),
        password=str(vpn_raw.get("password") or ""),
        extra_args=tuple(str(vpn_raw.get("extra_args") or "").split()),
    )

    codecs = tuple(str(c).upper() for c in (raw.get("codecs") or ["PCMU", "PCMA"]))
    for codec in codecs:
        if codec not in SUPPORTED_CODECS:
            raise ConfigError(f"codecs: '{codec}' is not one of {', '.join(SUPPORTED_CODECS)}")

    contacts = []
    for item in raw.get("contacts") or []:
        name = str(item.get("name") or "").strip()
        number = re.sub(r"[\s\-()]", "", str(item.get("number") or ""))
        if not name or not _DIALABLE.match(number):
            raise ConfigError(f"contacts: '{name or '?'}' needs a name and a dialable number")
        contacts.append(Contact(name, number))

    streams = []
    for item in raw.get("streams") or []:
        name = str(item.get("name") or "").strip()
        url = str(item.get("url") or "").strip()
        if not _NAME.match(name):
            raise ConfigError(f"streams: name '{name}' may only use letters, digits, _ and -")
        if not re.match(r"^(rtsps?|https?|rtmp)://", url):
            raise ConfigError(f"streams: '{name}' needs an rtsp://, http(s):// or rtmp:// URL")
        talk_url = str(item.get("talk_url") or "").strip()
        if talk_url and not talk_url.startswith("rtsp://"):
            raise ConfigError(f"streams: talk_url of '{name}' must be an rtsp:// address")
        streams.append(Stream(name, url, talk_url))

    prompts_raw = raw.get("prompts") or {}
    for key, value in prompts_raw.items():
        if key not in ("pin", "menu", "wrong_pin"):
            raise ConfigError(f"prompts: unknown prompt '{key}'")
        if value and not _SOUND_FILE.match(str(value)):
            raise ConfigError(f"prompts.{key}: give the name of a file in the sounds folder, without a path")
    prompts = Prompts(**{key: str(value or "") for key, value in prompts_raw.items()})

    mqtt_raw = raw.get("mqtt") or {}
    unknown = set(mqtt_raw) - {"host", "port", "username", "password", "ssl", "commands"}
    if unknown:
        raise ConfigError(f"mqtt: unknown setting {sorted(unknown)}")
    mqtt_host = str(mqtt_raw.get("host") or "").strip()
    if re.search(r"[\s/@]", mqtt_host):
        raise ConfigError("mqtt.host must be a host name or IP address")
    commands = mqtt_raw.get("commands")
    mqtt = MqttConfig(
        host=mqtt_host,
        port=_int(mqtt_raw, "port", 1883, 1, 65535),
        username=str(mqtt_raw.get("username") or ""),
        password=str(mqtt_raw.get("password") or ""),
        ssl=bool(mqtt_raw.get("ssl", False)),
        commands=None if commands is None else bool(commands),
    )

    menu_file = str(raw.get("menu_file") or "").strip()
    if menu_file and (menu_file.startswith("/") or ".." in Path(menu_file).parts):
        raise ConfigError("menu_file must be a path inside the app's config folder")

    for key in ("outgoing_calls", "incoming_calls"):
        if str(raw.get(key, "contacts")) not in POLICIES:
            raise ConfigError(f"{key} must be one of: {', '.join(POLICIES)}")

    pin = str(raw.get("pin") or "")
    if pin and not re.fullmatch(r"[0-9]{4,12}", pin):
        raise ConfigError("pin must be 4 to 12 digits")

    block_entities = tuple(str(e).strip() for e in (raw.get("block_entities") or []))
    for entity in block_entities:
        if not _ENTITY_ID.match(entity):
            raise ConfigError(f"block_entities: '{entity}' is not an entity id")

    return Config(
        sip=sip,
        vpn=vpn,
        codecs=codecs,
        contacts=tuple(contacts),
        outgoing_calls=str(raw.get("outgoing_calls", "contacts")),
        incoming_calls=str(raw.get("incoming_calls", "contacts")),
        pin=pin,
        block_entities=block_entities,
        streams=tuple(streams),
        prompts=prompts,
        mqtt=mqtt,
        menu_file=menu_file,
        tts_engine=str(raw.get("tts_engine") or "").strip(),
        tts_language=str(raw.get("tts_language") or "").strip(),
        max_calls_per_hour=_int(raw, "max_calls_per_hour", 6, 1, 120),
        max_call_minutes=_int(raw, "max_call_minutes", 15, 1, 240),
        ring_timeout=_int(raw, "ring_timeout", 40, 5, 180),
        idle_timeout=_int(raw, "idle_timeout", 30, 5, 600),
        dtmf_timeout=_int(raw, "dtmf_timeout", 3, 1, 15),
        feedback_tones=bool(raw.get("feedback_tones", True)),
        log_level=str(raw.get("log_level") or "info").lower(),
    )


def read_options(path: Path) -> dict:
    """The raw options: /data/options.json, or options.yaml next to it."""
    yaml_path = path.with_suffix(".yaml")
    if not path.exists() and yaml_path.exists():
        import yaml  # only needed for a hand-written YAML options file

        try:
            raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as err:
            raise ConfigError(f"options file {yaml_path} cannot be read: {err}") from err
    else:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as err:
            raise ConfigError(f"options file {path} not found (or {yaml_path.name} next to it)") from err
        except json.JSONDecodeError as err:
            raise ConfigError(f"options file {path} is not valid JSON: {err}") from err
    if not isinstance(raw, dict):
        raise ConfigError("the options file must contain a mapping of options")
    return raw


def load(path: Path | None = None, pin_file: Path | None = None) -> Config:
    raw = read_options(path or OPTIONS_PATH)
    pin_file = pin_file or (PIN_FILE if path is None else path.parent / "pin")
    try:
        saved_pin = pin_file.read_text(encoding="utf-8").strip()
    except OSError:
        saved_pin = ""
    if saved_pin:
        raw = {**raw, "pin": saved_pin}
    return parse(raw)
