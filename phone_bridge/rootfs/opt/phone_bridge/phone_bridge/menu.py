"""Phone menu tree: menus with sub-menus, read from a YAML file.

Example (`menu.yaml` in the app's configuration folder):

    start: main
    menus:
      main:
        prompt: menu_main.wav
        keys:
          "1": {menu: boiler}
          "2": {menu: camera}
      boiler:
        prompt: menu_boiler.wav
        keys:
          "1": {action: boiler_on, then: back}
          "2": {action: boiler_off, then: back}
          "3": {action: boiler_status}

A key either opens another menu or fires an action, which reaches Home
Assistant as a `phone_bridge_menu` event. A key can also start something the
app does by itself: `{stream: name}` (listen to a stream) or `{talk: name}`
(two-way audio), optionally with `duration` in seconds. `then` says where the caller goes
after an action: `stay` (default), `back` (previous menu), `main` or `hangup`.
In every menu the back key (default `*`) returns to the previous menu and the
repeat key (default `0`) plays the menu again.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .config import ConfigError

KEYS = "0123456789*#"
THEN = ("stay", "back", "main", "hangup")
_NAME = re.compile(r"^[a-z0-9_]{1,40}$")
_SOUND_FILE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]{0,63}$")


@dataclass(frozen=True)
class MenuKey:
    action: str = ""
    menu: str = ""
    then: str = "stay"
    stream: str = ""  # listen to this stream (the app does it itself)
    talk: str = ""  # two-way audio with this stream
    duration: float = 0.0  # seconds for stream / talk; 0 = until * or hang-up


@dataclass(frozen=True)
class Menu:
    name: str
    prompt: str = ""
    keys: dict[str, MenuKey] = field(default_factory=dict)


@dataclass(frozen=True)
class MenuTree:
    start: str
    menus: dict[str, Menu]
    back_key: str = "*"
    repeat_key: str = "0"


def _key(value: object, what: str) -> str:
    key = str(value)
    if len(key) != 1 or key not in KEYS:
        raise ConfigError(f"menu: {what} '{value}' must be one of 0-9, * or #")
    return key


def parse_menu(raw: object) -> MenuTree:
    """Validate the content of a menu file."""
    if not isinstance(raw, dict) or not isinstance(raw.get("menus"), dict) or not raw["menus"]:
        raise ConfigError("menu: the file needs a 'menus' section with at least one menu")
    back_key = _key(raw.get("back_key", "*"), "back_key")
    repeat_key = _key(raw.get("repeat_key", "0"), "repeat_key")
    names = [str(name) for name in raw["menus"]]
    for name in names:
        if not _NAME.match(name):
            raise ConfigError(f"menu: name '{name}' may only use a-z, 0-9 and _")
    menus: dict[str, Menu] = {}
    for name, body in ((str(n), b) for n, b in raw["menus"].items()):
        body = body or {}
        if not isinstance(body, dict):
            raise ConfigError(f"menu '{name}': expected 'prompt' and 'keys'")
        prompt = str(body.get("prompt") or "")
        if prompt and not _SOUND_FILE.match(prompt):
            raise ConfigError(f"menu '{name}': prompt must be the name of a file in the sounds folder")
        keys: dict[str, MenuKey] = {}
        for raw_key, target in (body.get("keys") or {}).items():
            key = _key(raw_key, f"menu '{name}': key")
            if not isinstance(target, dict):
                raise ConfigError(f"menu '{name}', key {key}: write {{menu: name}} or {{action: name}}")
            unknown = set(target) - {"menu", "action", "then", "stream", "talk", "duration"}
            if unknown:
                raise ConfigError(f"menu '{name}', key {key}: unknown setting {sorted(unknown)}")
            submenu, action = str(target.get("menu") or ""), str(target.get("action") or "")
            stream, talk = str(target.get("stream") or ""), str(target.get("talk") or "")
            then = str(target.get("then") or "stay")
            if sum(map(bool, (submenu, action, stream, talk))) != 1:
                raise ConfigError(f"menu '{name}', key {key}: give exactly one of menu, action, stream or talk")
            if submenu and submenu not in names:
                raise ConfigError(f"menu '{name}', key {key}: there is no menu '{submenu}'")
            if action and not _NAME.match(action):
                raise ConfigError(f"menu '{name}', key {key}: action '{action}' may only use a-z, 0-9 and _")
            if then not in THEN or (not action and "then" in target):
                raise ConfigError(
                    f"menu '{name}', key {key}: 'then' goes with an action and is one of {', '.join(THEN)}"
                )
            try:
                duration = float(target.get("duration") or 0)
            except (TypeError, ValueError) as err:
                raise ConfigError(f"menu '{name}', key {key}: duration must be a number of seconds") from err
            if duration < 0 or (duration and not (stream or talk)):
                raise ConfigError(f"menu '{name}', key {key}: duration goes with stream or talk")
            keys[key] = MenuKey(action=action, menu=submenu, then=then, stream=stream, talk=talk, duration=duration)
        menus[name] = Menu(name=name, prompt=prompt, keys=keys)
    start = str(raw.get("start") or ("main" if "main" in menus else names[0]))
    if start not in menus:
        raise ConfigError(f"menu: start menu '{start}' does not exist")
    return MenuTree(start=start, menus=menus, back_key=back_key, repeat_key=repeat_key)


def check_streams(tree: MenuTree, streams: dict[str, bool]) -> None:
    """Every stream / talk key must name a configured stream (True = it has a talk_url)."""
    for menu in tree.menus.values():
        for key, target in menu.keys.items():
            name = target.stream or target.talk
            if not name:
                continue
            if name not in streams:
                raise ConfigError(f"menu '{menu.name}', key {key}: there is no stream '{name}' in the app options")
            if target.talk and not streams[name]:
                raise ConfigError(f"menu '{menu.name}', key {key}: stream '{name}' has no talk_url")


def load_menu(path: Path) -> MenuTree:
    """Read and validate a menu file."""
    import yaml  # imported here so everything else works without PyYAML

    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as err:
        raise ConfigError(f"menu file {path.name} not found in the app's configuration folder") from err
    except (OSError, yaml.YAMLError) as err:
        raise ConfigError(f"menu file {path.name} cannot be read: {err}") from err
    return parse_menu(raw)
