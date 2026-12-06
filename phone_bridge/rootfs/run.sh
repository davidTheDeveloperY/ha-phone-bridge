#!/usr/bin/with-contenv bashio
# shellcheck shell=bash
# Phone Bridge entry point. The container's stdin stays attached to this
# process, which is how commands sent with the `hassio.app_stdin` action arrive.
exec python3 -u -m phone_bridge
