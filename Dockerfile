# syntax=docker/dockerfile:1
#
# Headless GIMP 3 + MCP bridge server.
#
# The GIMP 3 Python-Fu plugin (plugin/gimp_mcp_bridge.py) opens a TCP JSON
# bridge inside a running GIMP process. The MCP server (mcp/gimp_mcp_server.py)
# speaks Model Context Protocol to AI clients and forwards tool calls to that
# bridge.
#
# Both run as the non-root "gimp" user.

FROM debian:trixie-slim

ENV DEBIAN_FRONTEND=noninteractive \
    GIMP_MCP_HOST=0.0.0.0 \
    GIMP_MCP_PORT=9876 \
    HOME=/config \
    XDG_CONFIG_HOME=/config/.config \
    XDG_CACHE_HOME=/config/.cache \
    XDG_DATA_HOME=/config/.local/share

# gimp = full GIMP 3 with plugins; python3 = interpreter for the plugin
# shebangs and the MCP server; python3-gi = GObject introspection; xvfb
# provides a virtual display so GIMP has a working GDK/GEGL backend without
# a real X server; fonts make text layers work.
RUN apt-get update && apt-get install -y --no-install-recommends \
        gimp \
        python3 \
        python3-gi \
        python3-gi-cairo \
        gir1.2-gimp-3.0 \
        gir1.2-gegl-0.4 \
        xvfb \
        tini \
        ca-certificates \
        fonts-dejavu-core \
        fontconfig \
    && rm -rf /var/lib/apt/lists/* \
    && fc-cache -f

# Non-root runtime user; config/cache/data live in /config so they can be
# bind-mounted and survive rebuilds.
RUN useradd --uid 1000 --create-home --shell /bin/bash gimp \
    && mkdir -p /config /workspace /workspace/input /workspace/output \
    && chown -R gimp:gimp /config /workspace

# GIMP plugin -> inside GIMP's user plug-ins directory.
# NOTE: GIMP 3 only loads plug-ins that live in a subdirectory named after
# the script file ("plug-ins must be installed in subdirectories").
RUN mkdir -p /config/.config/GIMP/3.0/plug-ins/gimp_mcp_bridge
COPY plugin/gimp_mcp_bridge.py /config/.config/GIMP/3.0/plug-ins/gimp_mcp_bridge/gimp_mcp_bridge.py
RUN chmod +x /config/.config/GIMP/3.0/plug-ins/gimp_mcp_bridge/gimp_mcp_bridge.py

# MCP server
COPY mcp/gimp_mcp_server.py /opt/gimp-mcp/gimp_mcp_server.py
RUN chmod +x /opt/gimp-mcp/gimp_mcp_server.py

WORKDIR /workspace
USER gimp

EXPOSE 9876

# Start a private Xvfb display, then run GIMP headless with the bridge plugin
# auto-started via gimp's batch/interactive script hook.
#
# `gimp --batch-interpreter=python-fu-eval -b '<script>'` would run the
# bridge but exit when the script ends, so instead we launch GIMP in the
# background with the bridge auto-start script and keep the container alive
# with tini.
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["/usr/local/bin/entrypoint.sh"]
