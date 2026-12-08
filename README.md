# gimp-mcp-headless

Headless **GIMP 3** + **MCP server** in a single Docker Compose project.
An AI assistant (Claude, Codex, or any MCP client) can open, draw on, edit,
and export images in a real GIMP instance running without a display.

```
AI client ──MCP (stdio/HTTP)──▶ gimp-mcp-mcp ──TCP JSON──▶ gimp (Xvfb + GIMP 3 + bridge plugin)
```

## Why this project?

Existing GIMP MCP projects (`libreearth/gimp-mcp`, `martinduartemore/mcp-gimp`,
`abelduarte/gimp-mcp`, `Shriinivas/gimpmcp`) either target GIMP 2.10, assume a
local desktop install, or ship no usable container setup. This project follows
the same plugin → bridge → MCP-server architecture as the best of them, but
is built for headless Docker deployment and was **verified end-to-end**
against GIMP 3.0.4 (22/22 checks passing: image creation, fills, text layers,
layers, PNG export/re-import, PDB search/describe/call, batch, bitmap
snapshots, and a full MCP `initialize`/`tools/list`/`tools/call` roundtrip).

## Quick start

```bash
docker compose up -d --build
```

That starts two services:

| Service        | Role                                                                 |
|----------------|----------------------------------------------------------------------|
| `gimp`         | GIMP 3 on Xvfb with the MCP bridge plugin listening on port `9876`  |
| `gimp-mcp-mcp` | The MCP server (stdio transport by default)                         |

Drop images into `./workspace/` (shared with both containers) and they are
available at `/workspace/` inside GIMP.

## Connecting an MCP client

The MCP server speaks JSON-RPC 2.0. Two transports are supported:

**stdio** (default — spawn it as an MCP subprocess):

```json
{
  "mcpServers": {
    "gimp": {
      "command": "docker",
      "args": ["exec", "-i", "gimp-mcp-mcp", "python3", "/opt/gimp-mcp/gimp_mcp_server.py"]
    }
  }
}
```

**HTTP** (for clients that connect over the network): set
`GIMP_MCP_TRANSPORT=http` on the `mcp` service and point your client at
`http://localhost:8080/rpc` (plus `/health` for a liveness check).

## Available MCP tools

- `gimp_status` – bridge health + GIMP version
- `gimp_new_image` – create a new canvas (width/height/base_type)
- `gimp_open` / `gimp_export` / `gimp_close_image` – file I/O (PNG, JPEG, WebP, TIFF, GIF, BMP, XCF)
- `gimp_list_images` / `gimp_get_image` – inspect open images
- `gimp_get_bitmap` – PNG snapshot of the canvas so the AI can *see* the result
- `gimp_add_layer` / `gimp_set_layer_properties` – layer management
- `gimp_fill_rect` / `gimp_fill_ellipse` – shape fills with CSS colors
- `gimp_add_text` – text layers
- `gimp_procedure_search` / `gimp_procedure_describe` / `gimp_procedure_call` – full access to GIMP's Procedure Database (blur, resize, curves, … anything GIMP can do)
- `gimp_batch` – run several operations in one call

## Example session

> "Create a 800×600 image, draw a blue circle in the middle, add the text
> 'hello world' at the top, and export it to /workspace/out.png"

The agent chains `gimp_new_image` → `gimp_fill_ellipse` → `gimp_add_text` →
`gimp_export`, then calls `gimp_get_bitmap` to visually verify.

## Configuration

| Env var               | Default  | Meaning                                  |
|-----------------------|----------|------------------------------------------|
| `GIMP_MCP_PORT`       | `9876`   | Bridge TCP port inside the gimp container |
| `GIMP_MCP_HOST`       | `gimp`   | Bridge host (mcp service)                 |
| `GIMP_MCP_TRANSPORT`  | `stdio`  | `stdio` or `http`                         |
| `GIMP_MCP_HTTP_PORT`  | `8080`   | HTTP port when transport=http             |

## Security notes

- The bridge port is plain TCP with **no authentication** — it is published
  only for convenience; keep it on a private network or remove the `ports`
  mapping if only the MCP service needs it.
- Everything runs as the non-root `gimp` user (uid 1000).
- `gimp_procedure_call` can run any PDB procedure; treat the MCP endpoint as
  you would treat shell access to the container.

## Development / testing

The bridge plugin and MCP server were tested directly against GIMP 3.0.4 on
Debian trixie (no Docker required for the logic itself):

```bash
# install gimp, python3-gi, xvfb, fonts, then:
cp plugin/gimp_mcp_bridge.py ~/.config/GIMP/3.0/plug-ins/gimp_mcp_bridge/
xvfb-run -a gimp --no-splash --batch-interpreter=python-fu-eval \
  -b '<boot script that runs python-fu-gimp-mcp-bridge-start>'
python3 mcp/gimp_mcp_server.py   # stdio MCP server, connects to :9876
```

GIMP 3 gotchas this project works around (learned the hard way):

1. Plug-ins must live in a **subdirectory** named after the script file.
2. `Gimp.run()` does not exist — look the procedure up via the PDB and run it
   with a config object.
3. All GIMP calls must happen on the main thread; the bridge therefore uses a
   GLib IO watch + main loop instead of Python threads.
4. `GLib.io_add_watch` callbacks must return `True` to stay registered.
5. Units are `Gimp.Unit` objects (`Gimp.Unit.get_by_id(0)` = pixels), not enum
   members.
6. `Procedure.run()` return values need defensive unwrapping (ValueArray vs
   tuple depending on pgi version).
