"""Phone Bridge: makes Home Assistant a SIP extension of a PBX."""

__version__ = "0.1.0"

# Name of the VPN network interface created inside the app container.
VPN_DEV = "pbvpn0"

# Exit code the worker uses to ask the supervisor process for an immediate
# restart (for example after the local network address changed).
EXIT_RESTART = 75
