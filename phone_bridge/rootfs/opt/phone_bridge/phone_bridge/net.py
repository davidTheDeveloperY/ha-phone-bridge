"""Network helpers: which address and interface reach the PBX."""

from __future__ import annotations

import json
import socket
import subprocess


def resolve(host: str) -> str | None:
    """IPv4 address of a host name (or the address itself)."""
    try:
        infos = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_DGRAM)
    except OSError:
        return None
    return infos[0][4][0] if infos else None


def source_address(dest_ip: str, port: int = 5060) -> str | None:
    """Local address the kernel would use to reach dest_ip."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect((dest_ip, port))
        return sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()


def route_device(dest_ip: str) -> str | None:
    """Name of the interface that routes to dest_ip, or None when there is no route."""
    try:
        out = subprocess.run(
            ["ip", "-j", "route", "get", dest_ip],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0 or not out.stdout.strip():
        return None
    try:
        routes = json.loads(out.stdout)
    except json.JSONDecodeError:
        return None
    if not routes or routes[0].get("type") in ("blackhole", "unreachable", "prohibit"):
        return None
    return routes[0].get("dev")
