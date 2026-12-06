"""VPN client that lives only inside the app container.

The tunnel interface and its routes exist in this container's own network
namespace, so the Home Assistant host, other apps and other VPNs are never
affected. Two more guarantees are enforced here:

* No default route. OpenVPN runs with --route-noexec (it adds no routes at
  all) and WireGuard is configured without wg-quick. This module adds only the
  networks listed in vpn.routes or, when that is empty, the networks named in
  the user's own VPN file (OpenVPN `route` lines, WireGuard AllowedIPs). Routes
  pushed by the server are ignored and a /0 network is always refused.
* No leaks. Every routed network also gets a high-metric blackhole route, so
  traffic for the PBX is dropped, not sent in the clear, while the tunnel is down.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import signal
import subprocess
import threading
import time
from pathlib import Path

from . import VPN_DEV
from .config import RUN_DIR, ConfigError, VpnConfig

_LOG = logging.getLogger("phone_bridge.vpn")

_BLACKHOLE_METRIC = "4096"
# OpenVPN log lines worth showing at the normal log level.
_OPENVPN_NOTABLE = re.compile(
    r"ERROR|FATAL|WARNING|AUTH_FAILED|TLS Error|handshake failed|Inactivity timeout|"
    r"Cannot|cannot|Restart pause|SIGUSR1|Exiting due to"
)
# Expected because this app handles routes itself, or plain noise.
_OPENVPN_BENIGN = re.compile(
    r"option 'route' cannot be used in this context|--cipher is not set|"
    r"No server certificate verification method|PUSH: Received"
)
_WG_INTERFACE_KEYS = {"privatekey", "listenport", "fwmark"}
_WG_PEER_KEYS = {"publickey", "presharedkey", "allowedips", "endpoint", "persistentkeepalive"}


def _ip(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(["ip", *args], capture_output=True, text=True, check=False)
    if check and result.returncode != 0:
        raise RuntimeError(f"ip {' '.join(args)}: {result.stderr.strip()}")
    return result


def device_exists(dev: str = VPN_DEV) -> bool:
    return Path(f"/sys/class/net/{dev}").exists()


def _family(network: str) -> str:
    return "-6" if ipaddress.ip_network(network, strict=False).version == 6 else "-4"


def add_blackholes(routes: tuple[str, ...]) -> None:
    for net in routes:
        _ip(_family(net), "route", "replace", "blackhole", net, "metric", _BLACKHOLE_METRIC, check=False)


def add_routes(routes: tuple[str, ...], dev: str = VPN_DEV) -> None:
    for net in routes:
        result = _ip(_family(net), "route", "replace", net, "dev", dev, check=False)
        if result.returncode != 0:
            _LOG.warning("Could not add route %s via %s: %s", net, dev, result.stderr.strip())


# -- OpenVPN ---------------------------------------------------------------


def openvpn_device_type(config_text: str) -> str:
    """'tap' when the OpenVPN config asks for a tap device, else 'tun'."""
    dev_type = re.search(r"^[ \t]*dev-type[ \t]+(\w+)", config_text, re.MULTILINE)
    if dev_type:
        return "tap" if dev_type.group(1).lower() == "tap" else "tun"
    dev = re.search(r"^[ \t]*dev[ \t]+(\S+)", config_text, re.MULTILINE)
    return "tap" if dev and dev.group(1).lower().startswith("tap") else "tun"


def openvpn_config_routes(config_text: str) -> list[str]:
    """Networks named by `route` lines of the user's own OpenVPN config file.

    Only the local file counts; routes pushed by the server are never used.
    """
    routes = []
    for match in re.finditer(r"^[ \t]*route[ \t]+(\S+)(?:[ \t]+(\S+))?", config_text, re.MULTILINE):
        network, mask = match.group(1), match.group(2)
        if mask in (None, "default"):
            mask = "255.255.255.255"
        try:
            routes.append(str(ipaddress.ip_network(f"{network}/{mask}", strict=False)))
        except ValueError:
            _LOG.warning("OpenVPN config: cannot use 'route %s' (not a plain network)", network)
    return routes


def openvpn_command(cfg: VpnConfig, config_text: str, auth_file: Path | None, verbose: bool) -> list[str]:
    command = [
        "openvpn",
        "--config", str(cfg.config_path),
        "--cd", str(cfg.config_path.parent),
        # Options below come after --config, so they win over the file.
        "--dev", VPN_DEV,
        "--dev-type", openvpn_device_type(config_text),
        "--route-noexec",
        "--pull-filter", "ignore", "redirect-gateway",
        "--pull-filter", "ignore", "dhcp-option",
        "--pull-filter", "ignore", "block-outside-dns",
        "--script-security", "1",
        "--disable-dco",
        "--auth-nocache",
        "--persist-key",
        "--persist-tun",
        "--resolv-retry", "infinite",
        "--connect-retry", "5", "60",
        "--verb", "4" if verbose else "3",
    ]  # fmt: skip
    if auth_file:
        command += ["--auth-user-pass", str(auth_file)]
    command += list(cfg.extra_args)
    return command


# -- WireGuard ---------------------------------------------------------------


def parse_wireguard(text: str) -> dict:
    """Split a wg-quick style file into what `wg setconf` takes and what we apply.

    PreUp/PostUp/PreDown/PostDown, DNS, Table and SaveConfig are ignored on
    purpose: no commands from the file are ever executed.
    """
    addresses: list[str] = []
    allowed: list[str] = []
    mtu = ""
    ignored: list[str] = []
    out: list[str] = []
    section = ""
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip().lower()
            if section not in ("interface", "peer"):
                raise ConfigError(f"WireGuard config: unknown section [{section}]")
            out.append(f"[{section.capitalize()}]")
            continue
        if "=" not in line:
            raise ConfigError(f"WireGuard config: cannot read line '{line[:20]}...'")
        key, value = (part.strip() for part in line.split("=", 1))
        lowered = key.lower()
        if section == "interface":
            if lowered == "address":
                addresses += [a.strip() for a in value.split(",") if a.strip()]
            elif lowered == "mtu":
                mtu = value
            elif lowered in _WG_INTERFACE_KEYS:
                out.append(f"{key} = {value}")
            else:
                ignored.append(key)
        elif section == "peer":
            if lowered in _WG_PEER_KEYS:
                out.append(f"{key} = {value}")
                if lowered == "allowedips":
                    allowed += [a.strip() for a in value.split(",") if a.strip()]
            else:
                ignored.append(key)
        else:
            raise ConfigError("WireGuard config: settings before the first section")
    if not addresses:
        raise ConfigError("WireGuard config: [Interface] has no Address")
    return {
        "setconf": "\n".join(out) + "\n",
        "addresses": addresses,
        "allowed_ips": allowed,
        "mtu": mtu,
        "ignored": ignored,
    }


def safe_routes(networks: list[str]) -> tuple[str, ...]:
    """Networks without any default route."""
    routes = []
    for net in networks:
        parsed = ipaddress.ip_network(net, strict=False)
        if parsed.prefixlen == 0:
            _LOG.warning("Ignoring default route %s from the VPN config (never routed)", net)
            continue
        routes.append(str(parsed))
    return tuple(routes)


# -- manager -----------------------------------------------------------------


class VpnManager(threading.Thread):
    """Keeps the tunnel up for as long as the app runs."""

    def __init__(self, cfg: VpnConfig, verbose: bool = False):
        super().__init__(name="vpn", daemon=True)
        self.cfg = cfg
        self.verbose = verbose
        self._stop_event = threading.Event()
        self._process: subprocess.Popen | None = None
        self.routes: tuple[str, ...] = cfg.routes
        self.connected = False

    # public -------------------------------------------------------------

    def stop(self) -> None:
        self._stop_event.set()
        process = self._process
        if process and process.poll() is None:
            process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
        if self.cfg.type == "wireguard" and device_exists():
            _ip("link", "del", VPN_DEV, check=False)

    def run(self) -> None:
        if not self.cfg.config_path.is_file():
            _LOG.error(
                "VPN config file %s not found. Put it in the app's config folder "
                "(/addon_configs/<repo>_phone_bridge/) and restart the app.",
                self.cfg.config_path,
            )
            return
        runner = self._run_openvpn if self.cfg.type == "openvpn" else self._run_wireguard
        delay = 5
        while not self._stop_event.is_set():
            started = time.monotonic()
            try:
                runner()
            except (ConfigError, RuntimeError, OSError) as err:
                _LOG.error("VPN: %s", err)
            self.connected = False
            if self._stop_event.is_set():
                break
            delay = 5 if time.monotonic() - started > 120 else min(delay * 2, 60)
            _LOG.warning("VPN stopped; trying again in %d s", delay)
            self._stop_event.wait(delay)

    # openvpn ------------------------------------------------------------

    def _run_openvpn(self) -> None:
        text = self.cfg.config_path.read_text(encoding="utf-8", errors="replace")
        auth_file = None
        if self.cfg.username:
            RUN_DIR.mkdir(parents=True, exist_ok=True)
            auth_file = RUN_DIR / "vpn-auth"
            auth_file.touch(mode=0o600)
            auth_file.chmod(0o600)
            auth_file.write_text(f"{self.cfg.username}\n{self.cfg.password}\n", encoding="utf-8")
        self.routes = self.cfg.routes or safe_routes(openvpn_config_routes(text))
        add_blackholes(self.routes)
        command = openvpn_command(self.cfg, text, auth_file, self.verbose)
        _LOG.info(
            "Starting OpenVPN (%s); routing only: %s",
            self.cfg.config_file,
            ", ".join(self.routes) or "the tunnel's own subnet",
        )
        # When the container stops, every process gets SIGTERM at once, but the
        # tunnel must outlive the SIP worker so the extension can unregister.
        # OpenVPN therefore starts with SIGTERM blocked (the mask is inherited
        # from this thread); stop() ends it with SIGINT afterwards.
        previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
        try:
            self._process = subprocess.Popen(  # noqa: S603
                command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace"
            )
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        threading.Thread(target=self._keep_routes, daemon=True).start()
        assert self._process.stdout is not None
        for line in self._process.stdout:
            line = line.rstrip()
            # Drop OpenVPN's own timestamp; our log line already has one.
            line = re.sub(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d ", "", line)
            if "Initialization Sequence Completed" in line:
                add_routes(self.routes)
                self.connected = True
                _LOG.info("VPN connected")
            elif self.verbose or (_OPENVPN_NOTABLE.search(line) and not _OPENVPN_BENIGN.search(line)):
                _LOG.info("openvpn: %s", line)
        code = self._process.wait()
        if not self._stop_event.is_set():
            _LOG.warning("OpenVPN exited with code %s", code)

    def _keep_routes(self) -> None:
        """Re-add our routes if the tunnel device was re-created."""
        process = self._process
        while process and process.poll() is None and not self._stop_event.wait(30):
            if self.connected and device_exists():
                add_routes(self.routes)

    # wireguard ----------------------------------------------------------

    def _run_wireguard(self) -> None:
        parsed = parse_wireguard(self.cfg.config_path.read_text(encoding="utf-8", errors="replace"))
        if parsed["ignored"]:
            _LOG.info("WireGuard: ignoring settings %s", ", ".join(sorted(set(parsed["ignored"]))))
        self.routes = self.cfg.routes or safe_routes(parsed["allowed_ips"])
        add_blackholes(self.routes)
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        conf = RUN_DIR / "wg.conf"
        conf.touch(mode=0o600)
        conf.chmod(0o600)
        conf.write_text(parsed["setconf"], encoding="utf-8")
        if device_exists():
            _ip("link", "del", VPN_DEV, check=False)
        _ip("link", "add", VPN_DEV, "type", "wireguard")
        try:
            result = subprocess.run(["wg", "setconf", VPN_DEV, str(conf)], capture_output=True, text=True, check=False)
            if result.returncode != 0:
                raise RuntimeError(f"wg setconf: {result.stderr.strip()}")
            for address in parsed["addresses"]:
                _ip(_family(address), "address", "add", address, "dev", VPN_DEV)
            if parsed["mtu"]:
                _ip("link", "set", "mtu", parsed["mtu"], "dev", VPN_DEV)
            _ip("link", "set", "up", "dev", VPN_DEV)
            add_routes(self.routes)
            self.connected = True
            _LOG.info("WireGuard interface up; routing only: %s", ", ".join(self.routes) or "nothing")
            had_handshake = False
            while not self._stop_event.wait(15):
                if not device_exists():
                    raise RuntimeError("WireGuard interface disappeared")
                age = self._handshake_age()
                if age is not None and age < 180 and not had_handshake:
                    _LOG.info("VPN connected (WireGuard handshake done)")
                    had_handshake = True
                elif had_handshake and (age is None or age > 300):
                    _LOG.warning("WireGuard: no handshake for %s s", "?" if age is None else int(age))
                    had_handshake = False
        finally:
            conf.unlink(missing_ok=True)
            if self._stop_event.is_set() or not self.connected:
                _ip("link", "del", VPN_DEV, check=False)

    @staticmethod
    def _handshake_age() -> float | None:
        result = subprocess.run(
            ["wg", "show", VPN_DEV, "latest-handshakes"], capture_output=True, text=True, check=False
        )
        stamps = [int(p) for line in result.stdout.splitlines() for p in line.split()[1:2] if p.isdigit()]
        newest = max(stamps, default=0)
        return None if newest == 0 else max(0.0, time.time() - newest)


def environment_ok() -> bool:
    """True when the container may create tunnel devices."""
    return os.path.exists("/dev/net/tun")
