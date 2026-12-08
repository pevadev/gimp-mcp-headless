#!/bin/bash
# Entrypoint for the headless GIMP + MCP bridge container.
#
# 1. Starts a private Xvfb virtual display (GIMP needs a GDK backend even
#    when only used headlessly).
# 2. Starts GIMP with a batch script that locates and runs the MCP bridge
#    plugin procedure. The plugin then runs a GLib main loop and never
#    returns, which keeps GIMP (and this container) alive — no UI needed.
# 3. Forwards signals so `docker stop` shuts GIMP down cleanly.

set -euo pipefail

GIMP_MCP_PORT="${GIMP_MCP_PORT:-9876}"
DISPLAY_NUM="${DISPLAY_NUM:-99}"

# --- 1. virtual display -----------------------------------------------------
if [ -z "${DISPLAY:-}" ]; then
    Xvfb ":${DISPLAY_NUM}" -screen 0 1280x1024x24 -nolisten tcp > /dev/null 2>&1 &
    XVFB_PID=$!
    export DISPLAY=":${DISPLAY_NUM}"
    for _ in $(seq 1 30); do
        [ -S "/tmp/.X11-unix/X${DISPLAY_NUM}" ] && break
        sleep 0.2
    done
else
    XVFB_PID=""
fi

cleanup() {
    [ -n "${XVFB_PID:-}" ] && kill "${XVFB_PID}" 2>/dev/null || true
    [ -n "${GIMP_PID:-}" ] && kill "${GIMP_PID}" 2>/dev/null || true
}
trap cleanup EXIT TERM INT

# --- 2. GIMP with the MCP bridge plugin -------------------------------------
# The plugin registers "python-fu-gimp-mcp-bridge-start". Running it from a
# batch script blocks inside a GLib main loop forever (until GIMP quits),
# which is exactly what keeps the container alive.
GIMP_BOOT_SCRIPT='
import gi
gi.require_version("Gimp", "3.0")
from gi.repository import Gimp

pdb = Gimp.get_pdb()
proc = pdb.lookup_procedure("python-fu-gimp-mcp-bridge-start")
if proc is None:
    raise RuntimeError("MCP bridge plugin not registered — is gimp_mcp_bridge.py installed in the GIMP plug-ins dir?")
cfg = proc.create_config()
cfg.set_property("run-mode", Gimp.RunMode.NONINTERACTIVE)
proc.run(cfg)
'

gimp \
    --no-splash \
    --batch-interpreter=python-fu-eval \
    -b "${GIMP_BOOT_SCRIPT}" \
    2>&1 | sed 's/^/[gimp] /' &
GIMP_PID=$!

echo "[entrypoint] GIMP started (pid ${GIMP_PID}), MCP bridge on port ${GIMP_MCP_PORT}" >&2

# --- 3. stay alive -----------------------------------------------------------
wait "${GIMP_PID}"
