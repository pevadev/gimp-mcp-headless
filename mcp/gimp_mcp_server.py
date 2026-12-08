#!/usr/bin/env python3
"""
GIMP MCP Server
===============
A minimal Model Context Protocol (MCP) server that exposes GIMP image
editing tools over an HTTP/SSE-free streamable interface.

Connects to the GIMP bridge plugin (plugin/gimp_mcp_bridge.py) which runs
inside a headless GIMP instance.

Transport: stdio (for use as a Claude Desktop / MCP client subprocess)
           OR HTTP/SSE when GIMP_MCP_TRANSPORT=http

Environment variables:
  GIMP_MCP_HOST   Bridge host   (default: gimp  — compose service name)
  GIMP_MCP_PORT   Bridge port   (default: 9876)
  GIMP_MCP_TRANSPORT  stdio | http  (default: stdio)
  GIMP_MCP_HTTP_PORT  HTTP port when transport=http (default: 8080)
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import base64
import logging
from typing import Any

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stderr,
)
log = logging.getLogger("gimp-mcp-server")

# ---------------------------------------------------------------------------
# Bridge client
# ---------------------------------------------------------------------------

class BridgeClient:
    """Thin synchronous client for the GIMP bridge TCP protocol."""

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self._lock = threading.Lock()
        self._next_id = 1

    def call(self, method: str, params: dict | None = None, timeout: float = 60.0) -> dict:
        with self._lock:
            request_id = self._next_id
            self._next_id += 1
            message = json.dumps(
                {"id": request_id, "method": method, "params": params or {}},
                separators=(",", ":"),
            ) + "\n"
            with socket.create_connection((self.host, self.port), timeout=timeout) as sock:
                sock.sendall(message.encode("utf-8"))
                buffer = b""
                while True:
                    chunk = sock.recv(65536)
                    if not chunk:
                        raise ConnectionError("bridge closed connection unexpectedly")
                    buffer += chunk
                    if b"\n" in buffer:
                        line = buffer.split(b"\n", 1)[0]
                        response = json.loads(line.decode("utf-8"))
                        break
            if "error" in response:
                err = response["error"]
                raise RuntimeError(f"GIMP bridge error {err.get('code')}: {err.get('message')}")
            return response.get("result", {})

    def call_batch(self, operations: list[dict], timeout: float = 120.0) -> dict:
        return self.call("batch", {"operations": operations}, timeout=timeout)


# ---------------------------------------------------------------------------
# Tool definitions
# ---------------------------------------------------------------------------

TOOLS = [
    {
        "name": "gimp_status",
        "description": "Check the GIMP bridge is alive. Returns GIMP version and open image count.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "gimp_new_image",
        "description": "Create a new blank image in GIMP.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "width": {"type": "integer", "description": "Image width in pixels"},
                "height": {"type": "integer", "description": "Image height in pixels"},
                "base_type": {
                    "type": "string",
                    "enum": ["rgb", "rgba", "grayscale", "grayscale-alpha"],
                    "description": "Image colour type (default: rgba)",
                },
            },
            "required": ["width", "height"],
        },
    },
    {
        "name": "gimp_open",
        "description": "Open an image file in GIMP. The path must be absolute and accessible inside the GIMP container.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute path to the image file"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "gimp_export",
        "description": "Export an image (or a specific drawable) to a file. Supports PNG, JPEG, WebP, TIFF, GIF, BMP, XCF.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_id": {"type": "integer", "description": "ID of the image to export"},
                "path": {"type": "string", "description": "Absolute output path (extension determines format)"},
                "procedure": {"type": "string", "description": "Optional explicit PDB export procedure name"},
                "options": {"type": "object", "description": "Optional export procedure options (e.g. quality for JPEG)"},
            },
            "required": ["image_id", "path"],
        },
    },
    {
        "name": "gimp_list_images",
        "description": "List all images currently open in GIMP with their IDs, sizes, and layers.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "gimp_get_image",
        "description": "Get details of one image by ID, including its layer list.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_id": {"type": "integer", "description": "Image ID"},
            },
            "required": ["image_id"],
        },
    },
    {
        "name": "gimp_get_bitmap",
        "description": "Return the current state of an image (or the first open image) as a PNG screenshot so the AI can see it. Supports optional region crop and downscaling.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_id": {"type": "integer", "description": "Optional image ID; defaults to the first open image"},
                "max_width": {"type": "integer", "description": "Scale down to at most this width"},
                "max_height": {"type": "integer", "description": "Scale down to at most this height"},
            },
        },
    },
    {
        "name": "gimp_add_layer",
        "description": "Add a new (empty, transparent) layer to an image.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_id": {"type": "integer"},
                "name": {"type": "string", "description": "Layer name (default: 'Layer')"},
                "width": {"type": "integer", "description": "Layer width (default: image width)"},
                "height": {"type": "integer", "description": "Layer height (default: image height)"},
                "opacity": {"type": "number", "description": "Opacity 0-100 (default: 100)"},
                "mode": {"type": "string", "description": "Blend mode, e.g. NORMAL, MULTIPLY, SCREEN (default: NORMAL)"},
            },
            "required": ["image_id"],
        },
    },
    {
        "name": "gimp_set_layer_properties",
        "description": "Rename, hide/show, change opacity, or change blend mode of a layer.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "layer_id": {"type": "integer"},
                "name": {"type": "string"},
                "visible": {"type": "boolean"},
                "opacity": {"type": "number", "description": "0-100"},
                "mode": {"type": "string", "description": "Blend mode name"},
            },
            "required": ["layer_id"],
        },
    },
    {
        "name": "gimp_fill_rect",
        "description": "Fill a rectangle on a drawable with a solid colour (CSS colour string or [r,g,b] 0-255 list).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_id": {"type": "integer"},
                "drawable_id": {"type": "integer"},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "width": {"type": "number"},
                "height": {"type": "number"},
                "color": {"description": "CSS colour string like '#ff0000' or 'steelblue', or [r,g,b] list"},
            },
            "required": ["image_id", "drawable_id", "x", "y", "width", "height"],
        },
    },
    {
        "name": "gimp_fill_ellipse",
        "description": "Fill an ellipse on a drawable with a solid colour.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_id": {"type": "integer"},
                "drawable_id": {"type": "integer"},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "width": {"type": "number"},
                "height": {"type": "number"},
                "color": {"description": "CSS colour string or [r,g,b] list"},
            },
            "required": ["image_id", "drawable_id", "x", "y", "width", "height"],
        },
    },
    {
        "name": "gimp_add_text",
        "description": "Add a text layer to an image.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_id": {"type": "integer"},
                "text": {"type": "string"},
                "x": {"type": "number", "description": "X offset (default: 10)"},
                "y": {"type": "number", "description": "Y offset (default: 10)"},
                "size": {"type": "number", "description": "Font size in px (default: 32)"},
                "font": {"type": "string", "description": "Font name (default: Sans)"},
                "color": {"description": "CSS colour string or [r,g,b] list"},
            },
            "required": ["image_id", "text"],
        },
    },
    {
        "name": "gimp_close_image",
        "description": "Close an image (discards unsaved changes).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_id": {"type": "integer"},
            },
            "required": ["image_id"],
        },
    },
    {
        "name": "gimp_procedure_search",
        "description": "Search GIMP's Procedure Database (PDB) for procedures matching a query string.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Substring to search for (e.g. 'resize', 'blur')"},
                "limit": {"type": "integer", "description": "Max results (default: 40)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "gimp_procedure_describe",
        "description": "Get the full argument specification of a PDB procedure.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Procedure name, e.g. 'gimp-image-scale'"},
            },
            "required": ["name"],
        },
    },
    {
        "name": "gimp_procedure_call",
        "description": "Call any GIMP PDB procedure directly. Use gimp_procedure_search and gimp_procedure_describe first to discover names and arguments. GIMP object references use {'__gimp_ref__': true, 'id': <id>}.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Procedure name"},
                "args": {
                    "type": "object",
                    "description": "Arguments keyed by parameter name. Strings are auto-coerced to enums/colors/files; ints are object IDs.",
                },
            },
            "required": ["name"],
        },
    },
    {
        "name": "gimp_batch",
        "description": "Run several bridge operations in one call. Each item is {'method': '<bridge_method>', 'params': {...}}. Bridge methods: new_image, open_file, export_file, fill_rect, fill_ellipse, add_text, add_layer, set_layer_properties, close_image, list_images.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "operations": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "method": {"type": "string"},
                            "params": {"type": "object"},
                        },
                    },
                },
            },
            "required": ["operations"],
        },
    },
]

# Map MCP tool names -> bridge method names
TOOL_TO_METHOD = {
    "gimp_status": "status",
    "gimp_new_image": "new_image",
    "gimp_open": "open_file",
    "gimp_export": "export_file",
    "gimp_list_images": "list_images",
    "gimp_get_image": "get_image",
    "gimp_get_bitmap": "get_image_bitmap",
    "gimp_add_layer": "add_layer",
    "gimp_set_layer_properties": "set_layer_properties",
    "gimp_fill_rect": "fill_rect",
    "gimp_fill_ellipse": "fill_ellipse",
    "gimp_add_text": "add_text",
    "gimp_close_image": "close_image",
    "gimp_procedure_search": "procedure_search",
    "gimp_procedure_describe": "procedure_describe",
    "gimp_procedure_call": "procedure_call",
    "gimp_batch": "batch",
}


def execute_tool(client: BridgeClient, name: str, arguments: dict) -> Any:
    method = TOOL_TO_METHOD.get(name)
    if method is None:
        raise ValueError(f"unknown tool: {name}")
    result = client.call(method, arguments)
    # Return bitmap data inline so MCP clients can render it
    if isinstance(result, dict) and result.get("_mcp_image"):
        return {
            "type": "image",
            "data": result["data"],
            "mimeType": result.get("mime_type", "image/png"),
        }
    return result


# ---------------------------------------------------------------------------
# stdio transport (MCP JSON-RPC 2.0 over stdin/stdout)
# ---------------------------------------------------------------------------

class StdioServer:
    def __init__(self, client: BridgeClient) -> None:
        self.client = client

    def run(self) -> None:
        log.info("gimp-mcp-server ready (stdio transport)")
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                request = json.loads(line)
            except json.JSONDecodeError as exc:
                self._send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}})
                continue
            response = self._handle(request)
            if response is not None:
                self._send(response)

    def _handle(self, request: dict) -> dict | None:
        method = request.get("method")
        params = request.get("params") or {}
        request_id = request.get("id")
        is_notification = "id" not in request

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "gimp-mcp-server", "version": "1.1.0"},
                },
            }
        if method == "notifications/initialized" or (is_notification and method and method.startswith("notifications/")):
            return None
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
        if method == "tools/call":
            tool_name = params.get("name", "")
            arguments = params.get("arguments") or {}
            try:
                result = execute_tool(self.client, tool_name, arguments)
                if isinstance(result, dict) and result.get("type") == "image":
                    return {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {
                            "content": [
                                {"type": "image", "data": result["data"], "mimeType": result["mimeType"]}
                            ]
                        },
                    }
                return {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {"content": [{"type": "text", "text": json.dumps(result, indent=2)}]},
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Error: {exc}"}],
                        "isError": True,
                    },
                }
        if is_notification:
            return None
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32601, "message": f"method not found: {method}"},
        }

    @staticmethod
    def _send(message: dict) -> None:
        sys.stdout.write(json.dumps(message, separators=(",", ":")) + "\n")
        sys.stdout.flush()


# ---------------------------------------------------------------------------
# HTTP transport (for clients that connect over the network)
# ---------------------------------------------------------------------------

class HttpServer:
    """Tiny JSON-RPC-over-HTTP server (single POST /rpc endpoint)."""

    def __init__(self, client: BridgeClient, port: int) -> None:
        self.client = client
        self.port = port
        from http.server import HTTPServer, BaseHTTPRequestHandler
        self._handler_cls = self._make_handler(BaseHTTPRequestHandler)
        self._httpd = HTTPServer(("0.0.0.0", port), self._handler_cls)

    def _make_handler(self, BaseHTTPRequestHandler):
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                log.info("%s - %s", self.address_string(), fmt % args)

            def do_GET(self):
                if self.path in ("/", "/health"):
                    body = json.dumps({"status": "ok", "server": "gimp-mcp-server"}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_error(404)

            def do_POST(self):
                if self.path not in ("/rpc", "/"):
                    self.send_error(404)
                    return
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length)
                try:
                    request = json.loads(raw)
                except Exception as exc:
                    self._json({"error": str(exc)}, 400)
                    return
                handler = server_ref._stdio_server
                response = handler._handle(request) if handler else {"error": "no server"}
                self._json(response if response else {"ok": True})

            def _json(self, obj, status=200):
                body = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        return Handler

    def run(self) -> None:
        self._stdio_server = StdioServer(self.client)
        log.info("gimp-mcp-server HTTP listening on 0.0.0.0:%d", self.port)
        self._httpd.serve_forever()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    host = os.environ.get("GIMP_MCP_HOST", "gimp")
    port = int(os.environ.get("GIMP_MCP_PORT", "9876"))
    transport = os.environ.get("GIMP_MCP_TRANSPORT", "stdio").lower()

    log.info("connecting to GIMP bridge at %s:%d", host, port)
    client = BridgeClient(host, port)

    # Wait for bridge to become available (up to 60 s)
    import time
    for attempt in range(60):
        try:
            client.call("status", timeout=5)
            log.info("bridge is up")
            break
        except Exception:
            if attempt == 59:
                log.error("bridge not available after 60 s — exiting")
                sys.exit(1)
            time.sleep(1)
    else:
        log.info("bridge is up")

    if transport == "http":
        http_port = int(os.environ.get("GIMP_MCP_HTTP_PORT", "8080"))
        HttpServer(client, http_port).run()
    else:
        StdioServer(client).run()


if __name__ == "__main__":
    main()
