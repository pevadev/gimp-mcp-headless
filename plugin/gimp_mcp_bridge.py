#!/usr/bin/env python3
"""
GIMP 3.x MCP Bridge Plugin
==========================
A GIMP Python-Fu plugin that starts a TCP JSON bridge server inside a
running (headless) GIMP process. An external MCP server connects to this
socket to inspect and manipulate GIMP images.

Design adapted from the patterns used by martinduartemore/mcp-gimp and
abelduarte/gimp-mcp, rewritten for a Docker deployment:
  - binds 0.0.0.0 inside the container (reachable on the compose network)
  - line-delimited JSON request/response protocol
  - all GIMP calls are marshalled onto the main GIMP thread via GLib

Protocol (one JSON object per line, newline terminated):
  request : {"id": <int>, "method": <str>, "params": {}}
  response: {"id": <int>, "result": {...}}
         or {"id": <int>, "error": {"code": int, "message": str}}
"""

from __future__ import annotations

import base64
import json
import os
import re
import socket
import sys
import tempfile
import traceback
from pathlib import Path
from typing import Any

import gi

gi.require_version("Gimp", "3.0")
gi.require_version("Gegl", "0.4")
from gi.repository import Gimp, Gio, GLib, GObject, Gegl  # noqa: E402

PROC_NAME = "python-fu-gimp-mcp-bridge-start"
BRIDGE_VERSION = "1.1.0"

DEFAULT_HOST = os.environ.get("GIMP_MCP_HOST", "0.0.0.0")
DEFAULT_PORT = int(os.environ.get("GIMP_MCP_PORT", "9876"))

EXPORT_BY_EXTENSION = {
    ".png": "file-png-export",
    ".jpg": "file-jpeg-export",
    ".jpeg": "file-jpeg-export",
    ".webp": "file-webp-export",
    ".tif": "file-tiff-export",
    ".tiff": "file-tiff-export",
    ".gif": "file-gif-export",
    ".bmp": "file-bmp-export",
    ".xcf": "gimp-xcf-save",
}


# --------------------------------------------------------------------------
# Plugin registration
# --------------------------------------------------------------------------

def start_bridge(procedure, config, data):
    host = os.environ.get("GIMP_MCP_HOST", DEFAULT_HOST)
    port = int(os.environ.get("GIMP_MCP_PORT", DEFAULT_PORT))
    try:
        server = BridgeServer(host, port)
        # Run the accept loop on the GLib main context so handler code is
        # guaranteed to execute on the GIMP main thread (GIMP is not thread
        # safe). This call never returns until GIMP quits.
        server.run_on_main_loop()
        return procedure.new_return_values(Gimp.PDBStatusType.SUCCESS, GLib.Error())
    except Exception as exc:  # pragma: no cover
        return procedure.new_return_values(
            Gimp.PDBStatusType.EXECUTION_ERROR, GLib.Error(str(exc))
        )


class GimpMcpBridgePlugin(Gimp.PlugIn):
    def do_set_i18n(self, procname):
        return False

    def do_query_procedures(self):
        return [PROC_NAME]

    def do_create_procedure(self, name):
        procedure = Gimp.Procedure.new(
            self, name, Gimp.PDBProcType.PLUGIN, start_bridge, None
        )
        procedure.set_menu_label("Start MCP Bridge")
        procedure.set_documentation(
            "Start the headless MCP bridge server",
            "Opens a TCP JSON bridge that lets an external MCP server "
            "control this GIMP instance.",
            name,
        )
        procedure.set_attribution("gimp-mcp-docker", "gimp-mcp-docker", "2026")
        procedure.add_enum_argument(
            "run-mode",
            "Run mode",
            "The run mode",
            Gimp.RunMode,
            Gimp.RunMode.NONINTERACTIVE,
            GObject.ParamFlags.READWRITE,
        )
        procedure.set_sensitivity_mask(Gimp.ProcedureSensitivityMask.ALWAYS)
        return procedure


# --------------------------------------------------------------------------
# Bridge server (network side)
# --------------------------------------------------------------------------

class BridgeServer:
    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self.handlers = {
            "status": self._status,
            "get_info": self._get_info,
            "new_image": self._new_image,
            "list_images": self._list_images,
            "get_image": self._get_image,
            "close_image": self._close_image,
            "list_layers": self._list_layers,
            "add_layer": self._add_layer,
            "set_layer_properties": self._set_layer_properties,
            "open_file": self._open_file,
            "export_file": self._export_file,
            "get_image_bitmap": self._get_image_bitmap,
            "fill_rect": self._fill_rect,
            "fill_ellipse": self._fill_ellipse,
            "add_text": self._add_text,
            "procedure_search": self._procedure_search,
            "procedure_describe": self._procedure_describe,
            "procedure_call": self._procedure_call,
            "batch": self._batch,
        }

    # -- networking -------------------------------------------------------

    _id_counter = 0

    @classmethod
    def _next_request_id(cls) -> int:
        cls._id_counter += 1
        return cls._id_counter

    def serve_forever(self) -> None:
        # Blocking accept loop (fallback / non-plugin use).
        with self._make_socket() as server:
            while True:
                conn, addr = server.accept()
                print(f"[gimp-mcp] connection from {addr}", file=sys.stderr, flush=True)
                self._serve_connection(conn)

    def run_on_main_loop(self) -> None:
        """Accept connections via GLib IO watch on the main context.

        Handlers therefore always run on the GIMP main thread, which is a
        hard requirement — GIMP's Python runtime is not thread safe.
        """
        server = self._make_socket()
        self._server = server

        def on_accept(_source, _cond):
            try:
                conn, addr = server.accept()
            except OSError:
                return True
            print(f"[gimp-mcp] connection from {addr}", file=sys.stderr, flush=True)
            self._serve_connection(conn)
            # Return True to KEEP the IO watch alive. Returning False would
            # remove the source after the first connection, silently killing
            # the bridge after a single request.
            return True

        GLib.io_add_watch(server.fileno(), GLib.IOCondition.IN, on_accept)
        print(
            f"[gimp-mcp] bridge listening on {self.host}:{self.port} (main loop)",
            file=sys.stderr,
            flush=True,
        )
        loop = GLib.MainLoop()
        loop.run()

    def _make_socket(self) -> socket.socket:
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((self.host, self.port))
        server.listen(16)
        server.setblocking(False)
        return server

    def _serve_connection(self, conn: socket.socket) -> None:
        buffer = b""
        conn.setblocking(True)
        conn.settimeout(300)
        with conn:
            while True:
                try:
                    chunk = conn.recv(65536)
                except OSError:
                    return
                if not chunk:
                    return
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    if not line.strip():
                        continue
                    response = self._handle_line(line)
                    if response is not None:
                        try:
                            conn.sendall(response)
                        except OSError:
                            return
                        # One request/response per connection is enough for
                        # the MCP client; close after replying so the client
                        # sees EOF and reconnects cleanly next time.
                        return

    def _handle_line(self, line: bytes) -> bytes | None:
        try:
            request = json.loads(line.decode("utf-8"))
        except Exception as exc:
            return self._frame({"id": None, "error": {"code": -32700, "message": f"bad json: {exc}"}})

        # The client may send a constant id (or none); always echo back a
        # unique id per request so clients can match responses.
        request_id = self._next_request_id()
        method = request.get("method")
        params = request.get("params") or {}
        if method not in self.handlers:
            return self._frame(
                {
                    "id": request_id,
                    "error": {"code": -32601, "message": f"unknown method: {method}"},
                }
            )

        # Execute directly on the GIMP main thread (this method is called
        # from the accept loop, which itself is pumped by the GLib main
        # context — GIMP is NOT thread safe, so all handlers must run here).
        try:
            result = self.handlers[method](params)
        except BridgeError as exc:
            return self._frame(
                {"id": request_id, "error": {"code": exc.code, "message": exc.message}}
            )
        except Exception as exc:
            return self._frame(
                {
                    "id": request_id,
                    "error": {
                        "code": -32000,
                        "message": str(exc),
                        "trace": traceback.format_exc(),
                    },
                }
            )
        return self._frame({"id": request_id, "result": result})

    @staticmethod
    def _frame(message: dict) -> bytes:
        return json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"

    # -- handlers ----------------------------------------------------------

    def _status(self, _params: dict) -> dict:
        return {
            "ok": True,
            "bridge_version": BRIDGE_VERSION,
            "gimp_version": Gimp.version(),
            "pid": os.getpid(),
        }

    def _get_info(self, _params: dict) -> dict:
        images = list(_open_images())
        return {
            "ok": True,
            "gimp_version": Gimp.version(),
            "open_image_count": len(images),
            "images": [describe_image(img) for img in images],
            "procedures_total": _procedure_count(),
        }

    def _new_image(self, params: dict) -> dict:
        width = _require_int(params, "width")
        height = _require_int(params, "height")
        base_type = params.get("base_type", "rgb")
        type_map = {
            "rgb": Gimp.ImageType.RGB_IMAGE,
            "rgba": Gimp.ImageType.RGBA_IMAGE,
            "grayscale": Gimp.ImageType.GRAY_IMAGE,
            "grayscale-alpha": Gimp.ImageType.GRAYA_IMAGE,
        }
        image = Gimp.Image.new(
            width, height, type_map.get(base_type, Gimp.ImageType.RGBA_IMAGE)
        )
        # GIMP 3 does not create a background layer automatically — add one
        # so the new image is immediately drawable/editable.
        layer = Gimp.Layer.new(
            image,
            "Background",
            width,
            height,
            Gimp.ImageType.RGBA_IMAGE,
            100.0,
            Gimp.LayerMode.NORMAL,
        )
        image.insert_layer(layer, None, -1)
        return {"image_id": image.get_id(), "width": width, "height": height}

    def _list_images(self, _params: dict) -> dict:
        return {"images": [describe_image(img) for img in _open_images()]}

    def _get_image(self, params: dict) -> dict:
        image = _image_from_id(_require_int(params, "image_id"))
        return describe_image(image)

    def _close_image(self, params: dict) -> dict:
        image = _image_from_id(_require_int(params, "image_id"))
        image.delete()
        return {"closed": True}

    def _list_layers(self, params: dict) -> dict:
        image = _image_from_id(_require_int(params, "image_id"))
        layers = list(image.get_layers())
        return {
            "image_id": image.get_id(),
            "layers": [describe_layer(layer) for layer in layers],
        }

    def _add_layer(self, params: dict) -> dict:
        image = _image_from_id(_require_int(params, "image_id"))
        name = str(params.get("name", "Layer"))
        width = int(params.get("width") or image.get_width())
        height = int(params.get("height") or image.get_height())
        layer = Gimp.Layer.new(
            image,
            name,
            width,
            height,
            Gimp.ImageType.RGBA_IMAGE,
            float(params.get("opacity", 100.0)),
            _enum_member(Gimp.LayerMode, str(params.get("mode", "NORMAL"))),
        )
        image.insert_layer(layer, None, -1)
        return {"layer_id": layer.get_id()}

    def _set_layer_properties(self, params: dict) -> dict:
        layer = _layer_from_id(_require_int(params, "layer_id"))
        if "name" in params:
            layer.set_name(str(params["name"]))
        if "visible" in params:
            layer.set_visible(bool(params["visible"]))
        if "opacity" in params:
            layer.set_opacity(float(params["opacity"]))
        if "mode" in params:
            layer.set_mode(_enum_member(Gimp.LayerMode, str(params["mode"])))
        return describe_layer(layer)

    def _open_file(self, params: dict) -> dict:
        path = _require_existing_path(params, "path")
        run_mode = _enum_member(Gimp.RunMode, str(params.get("run_mode", "noninteractive")))
        results = _pdb_run("gimp-file-load", {"run-mode": run_mode, "file": path})
        if not isinstance(results, tuple):
            results = (results,)
        image = next((r for r in results if isinstance(r, Gimp.Image)), None)
        layer = next((r for r in results if isinstance(r, Gimp.Layer)), None)
        return {
            "image_id": image.get_id() if image is not None else None,
            "layer_id": layer.get_id() if layer is not None else None,
            "width": image.get_width() if image is not None else None,
            "height": image.get_height() if image is not None else None,
        }

    def _export_file(self, params: dict) -> dict:
        image = _image_from_id(_require_int(params, "image_id"))
        path = _require_str(params, "path")
        proc_name = params.get("procedure") or EXPORT_BY_EXTENSION.get(
            Path(path).suffix.lower()
        )
        if not proc_name:
            raise BridgeError(
                -32602,
                f"no export procedure for {Path(path).suffix!r}; pass 'procedure' explicitly",
            )
        options = {k: v for k, v in (params.get("options") or {}).items()}
        options.setdefault("run-mode", "noninteractive")
        options["image"] = image
        options["file"] = path
        result = _pdb_run(proc_name, options)
        _flush()
        return {"exported": True, "path": path, "procedure": proc_name}

    def _get_image_bitmap(self, params: dict) -> dict:
        image = (
            _image_from_id(_require_int(params, "image_id"))
            if "image_id" in params
            else _current_image()
        )
        max_width = params.get("max_width")
        max_height = params.get("max_height")

        work = image
        temp_file = None
        try:
            if max_width or max_height:
                work = image.duplicate()
                tw, th = _scaled(
                    work.get_width(),
                    work.get_height(),
                    int(max_width) if max_width else None,
                    int(max_height) if max_height else None,
                )
                work.scale(tw, th)

            temp_file = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
            temp_file.close()
            layers = list(work.get_layers())
            if not layers:
                raise BridgeError(-32004, "image has no layers to export")
            _pdb_run(
                "file-png-export",
                {
                    "run-mode": "noninteractive",
                    "image": work,
                    "drawable": layers[0],
                    "file": temp_file.name,
                },
            )
            data = Path(temp_file.name).read_bytes()
            return {
                "_mcp_image": True,
                "mime_type": "image/png",
                "data": base64.b64encode(data).decode("ascii"),
                "width": work.get_width(),
                "height": work.get_height(),
            }
        finally:
            if temp_file:
                Path(temp_file.name).unlink(missing_ok=True)
            if work is not image:
                try:
                    work.delete()
                except Exception:
                    pass

    def _fill_rect(self, params: dict) -> dict:
        image = _image_from_id(_require_int(params, "image_id"))
        drawable = _drawable_from_id(_require_int(params, "drawable_id"))
        Gimp.context_set_foreground(_color(params.get("color", "#000000")))
        image.select_rectangle(
            Gimp.ChannelOps.REPLACE,
            float(params.get("x", 0)),
            float(params.get("y", 0)),
            float(params.get("width", 10)),
            float(params.get("height", 10)),
        )
        drawable.edit_fill(Gimp.FillType.FOREGROUND)
        Gimp.Selection.none(image)
        _flush()
        return {"ok": True, "image_id": image.get_id(), "drawable_id": drawable.get_id()}

    def _fill_ellipse(self, params: dict) -> dict:
        image = _image_from_id(_require_int(params, "image_id"))
        drawable = _drawable_from_id(_require_int(params, "drawable_id"))
        Gimp.context_set_foreground(_color(params.get("color", "#000000")))
        image.select_ellipse(
            Gimp.ChannelOps.REPLACE,
            float(params.get("x", 0)),
            float(params.get("y", 0)),
            float(params.get("width", 10)),
            float(params.get("height", 10)),
        )
        drawable.edit_fill(Gimp.FillType.FOREGROUND)
        Gimp.Selection.none(image)
        _flush()
        return {"ok": True, "image_id": image.get_id(), "drawable_id": drawable.get_id()}

    def _add_text(self, params: dict) -> dict:
        image = _image_from_id(_require_int(params, "image_id"))
        font_name = str(params.get("font", "Sans"))
        font = Gimp.Font.get_by_name(font_name)
        if font is None:
            # Fall back to the first available font if the named one is missing.
            fonts = Gimp.fonts_get_list()
            if not fonts:
                raise BridgeError(-32602, f"unknown font {font_name!r} and no fonts installed")
            font = fonts[0]
        color = _color(params.get("color", "#000000"))
        Gimp.context_set_foreground(color)
        # GIMP 3 units are Gimp.Unit objects looked up by id (0 = pixels).
        unit = Gimp.Unit.get_by_id(0)
        layer = Gimp.TextLayer.new(
            image,
            str(params.get("text", "Hello")),
            font,
            float(params.get("size", 32)),
            unit,
        )
        image.insert_layer(layer, None, -1)
        layer.set_offsets(int(params.get("x", 10)), int(params.get("y", 10)))
        _flush()
        return {"layer_id": layer.get_id(), "ok": True, "font": font.get_name()}

    def _procedure_search(self, params: dict) -> dict:
        query = str(params.get("query", ""))
        limit = int(params.get("limit", 40))
        regex = ".*" if not query else f".*{re.escape(query)}.*"
        pdb = Gimp.get_pdb()
        # query_procedures takes 8 regex filters: name, blurb, help, help_id,
        # authors, copyright, date, proc_type.
        names = sorted(
            pdb.query_procedures(regex, ".*", ".*", ".*", ".*", ".*", ".*", ".*")
        )
        return {
            "query": query,
            "count": len(names),
            "procedures": [{"name": n} for n in names[:limit]],
        }

    def _procedure_describe(self, params: dict) -> dict:
        proc = _lookup_procedure(_require_str(params, "name"))
        return {
            "name": proc.get_name(),
            "blurb": proc.get_blurb(),
            "help": proc.get_help(),
            "arguments": [
                {
                    "name": spec.name,
                    "nick": spec.nick,
                    "blurb": spec.blurb,
                    "value_type": getattr(spec.value_type, "name", str(spec.value_type)),
                    "default": _safe_default(spec),
                }
                for spec in proc.get_arguments()
            ],
            "return_values": [
                {"name": spec.name, "value_type": getattr(spec.value_type, "name", str(spec.value_type))}
                for spec in proc.get_return_values()
            ],
        }

    def _procedure_call(self, params: dict) -> dict:
        name = _require_str(params, "name")
        args = params.get("args") or {}
        if not isinstance(args, dict):
            raise BridgeError(-32602, "args must be an object")
        proc = _lookup_procedure(name)
        config = proc.create_config()
        for key, value in args.items():
            spec = _find_spec(proc, key)
            _set_config_value(config, spec, value)
        result = proc.run(config)
        values = _unwrap_run_result(result, len(proc.get_return_values()))
        return {
            "procedure": name,
            "success": True,
            "return_values": [
                {"name": spec.name, "value": _serialize(values[i]) if i < len(values) else None}
                for i, spec in enumerate(proc.get_return_values())
            ],
        }

    def _batch(self, params: dict) -> dict:
        operations = params.get("operations")
        if not isinstance(operations, list):
            raise BridgeError(-32602, "operations must be a list")
        results = []
        for index, op in enumerate(operations):
            method = op.get("method") if isinstance(op, dict) else None
            if method not in self.handlers or method == "batch":
                raise BridgeError(-32602, f"op {index}: unknown method {method!r}")
            try:
                results.append(
                    {"index": index, "method": method, "result": self.handlers[method](op.get("params") or {})}
                )
            except BridgeError as exc:
                results.append({"index": index, "method": method, "error": exc.message})
        return {"results": results}


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

class BridgeError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _open_images():
    return list(Gimp.get_images())


def _procedure_count() -> int:
    try:
        return len(
            Gimp.get_pdb().query_procedures(".*", ".*", ".*", ".*", ".*", ".*", ".*", ".*")
        )
    except Exception:
        return -1


def _image_from_id(image_id: int):
    image = Gimp.Image.get_by_id(image_id)
    if image is None or not image.is_valid():
        raise BridgeError(-32602, f"invalid image id {image_id}")
    return image


def _layer_from_id(layer_id: int):
    layer = Gimp.Layer.get_by_id(layer_id)
    if layer is None or not layer.is_valid():
        raise BridgeError(-32602, f"invalid layer id {layer_id}")
    return layer


def _drawable_from_id(drawable_id: int):
    drawable = Gimp.Drawable.get_by_id(drawable_id)
    if drawable is None or not drawable.is_valid():
        raise BridgeError(-32602, f"invalid drawable id {drawable_id}")
    return drawable


def _current_image():
    images = _open_images()
    if not images:
        raise BridgeError(-32004, "no images open")
    return images[0]


def _lookup_procedure(name: str):
    proc = Gimp.get_pdb().lookup_procedure(name)
    if proc is None:
        raise BridgeError(-32602, f"unknown procedure {name!r}")
    return proc


def _safe_default(spec):
    """Best-effort default value extraction; param specs differ per type."""
    for attr in ("get_default_value", "default_value"):
        member = getattr(spec, attr, None)
        if member is None:
            continue
        try:
            value = member() if callable(member) else member
            return _serialize(value)
        except Exception:
            continue
    return None


def _find_spec(proc, name: str):
    for spec in proc.get_arguments():
        if spec.name == name:
            return spec
    raise BridgeError(-32602, f"{proc.get_name()} has no argument {name!r}")


def _pdb_run(name: str, args: dict):
    proc = _lookup_procedure(name)
    config = proc.create_config()
    for key, value in args.items():
        try:
            spec = _find_spec(proc, key)
        except BridgeError:
            continue  # tolerate extra/unknown keys for optional params
        _set_config_value(config, spec, value)
    result = proc.run(config)
    return _unwrap_run_result(result, len(proc.get_return_values()))


def _unwrap_run_result(result, expected: int) -> tuple:
    """Normalise Procedure.run() output to a plain tuple of values.

    Depending on the GIMP 3 pgi version the run result is either already a
    tuple/list, a ValueArray-like object supporting len()/indexing, or a
    single value.
    """
    if result is None:
        return ()
    if isinstance(result, (tuple, list)):
        return tuple(result)
    # ValueArray-like: supports len() and integer indexing
    try:
        n = len(result)
        return tuple(result[i] for i in range(n))
    except Exception:
        pass
    try:
        return tuple(result.index(i) for i in range(1, expected + 1))
    except Exception:
        pass
    return (result,)


def _set_config_value(config, spec, value: Any) -> None:
    type_name = getattr(getattr(spec, "value_type", None), "name", "") or ""
    if value is None:
        config.set_property(spec.name, None)
        return

    # Explicit GIMP object references: {"__gimp_ref__": true, "id": N, "kind": ...}
    if isinstance(value, dict) and value.get("__gimp_ref__"):
        value = _resolve_gimp_ref(value)

    # File references: {"__gimp_file__": true, "path": "..."}
    if isinstance(value, dict) and value.get("__gimp_file__"):
        value = Gio.File.new_for_path(str(value["path"]))

    # Bare integers are treated as GIMP object IDs when the parameter expects
    # a GIMP object (image/layer/drawable/item). This mirrors how the bridge
    # reports object ids everywhere else.
    if isinstance(value, int) and not isinstance(value, bool):
        resolved = _resolve_id_by_type(type_name, value)
        if resolved is not None:
            value = resolved

    if isinstance(value, str):
        if "runmode" in type_name.lower():
            value = _enum_member(Gimp.RunMode, value)
        elif "geglcolor" in type_name.lower():
            value = _color(value)
        elif "gimpfont" in type_name.lower():
            value = Gimp.Font.get_by_name(value)
            if value is None:
                raise BridgeError(-32602, f"unknown font {value!r}")
        elif "file" in type_name.lower():
            value = Gio.File.new_for_path(value)

    config.set_property(spec.name, value)


def _resolve_gimp_ref(ref: dict):
    ref_id = int(ref["id"])
    kind = str(ref.get("kind", "auto")).lower()
    order = {
        "image": [(Gimp.Image, ref_id)],
        "layer": [(Gimp.Layer, ref_id)],
        "drawable": [(Gimp.Drawable, ref_id)],
    }.get(kind)
    if order is None:
        order = [(Gimp.Image, ref_id), (Gimp.Layer, ref_id), (Gimp.Drawable, ref_id)]
    for cls, oid in order:
        obj = _try_get(cls, oid)
        if obj is not None:
            return obj
    raise BridgeError(-32602, f"invalid GIMP object reference {ref}")


def _resolve_id_by_type(type_name: str, obj_id: int):
    """Resolve a bare int to a GIMP object when the param type matches."""
    t = type_name.lower()
    if "gimpimage" in t:
        return _try_get(Gimp.Image, obj_id)
    if "gimplayer" in t:
        return _try_get(Gimp.Layer, obj_id)
    if "gimpdrawable" in t:
        return _try_get(Gimp.Drawable, obj_id)
    if "gimpitem" in t:
        return _try_get(Gimp.Layer, obj_id) or _try_get(Gimp.Image, obj_id)
    return None


def _try_get(cls, obj_id: int):
    try:
        obj = cls.get_by_id(obj_id)
        return obj if obj is not None and obj.is_valid() else None
    except Exception:
        return None


def _color(value):
    if isinstance(value, str):
        c = Gegl.Color.new(value)
        if c is not None:
            return c
        raise BridgeError(-32602, f"invalid color {value!r}")
    if isinstance(value, (list, tuple)) and len(value) >= 3:
        rgba = [float(x) / 255.0 for x in value[:3]] + ([float(value[3]) / 255.0] if len(value) > 3 else [1.0])
        c = Gegl.Color.new("black")
        c.set_rgba(*rgba)
        return c
    raise BridgeError(-32602, f"unsupported color {value!r}")


def _enum_member(enum_cls, name: str):
    member = getattr(enum_cls, name.replace("-", "_").upper(), None)
    if member is None:
        raise BridgeError(-32602, f"unknown enum value {enum_cls.__name__}.{name}")
    return member


def _scaled(width: int, height: int, max_w: int | None, max_h: int | None):
    scale = 1.0
    if max_w:
        scale = min(scale, max_w / width)
    if max_h:
        scale = min(scale, max_h / height)
    return max(1, int(round(width * scale))), max(1, int(round(height * scale)))


def _flush():
    try:
        Gimp.displays_flush()
    except Exception:
        pass


def describe_image(image) -> dict:
    return {
        "id": image.get_id(),
        "name": image.get_name(),
        "width": image.get_width(),
        "height": image.get_height(),
        "base_type": _enum_name(image.get_base_type()),
        "layers": [describe_layer(layer) for layer in image.get_layers()],
    }


def describe_layer(layer) -> dict:
    return {
        "id": layer.get_id(),
        "name": layer.get_name(),
        "type": type(layer).__name__,
        "visible": layer.get_visible(),
        "opacity": layer.get_opacity(),
        "width": layer.get_width(),
        "height": layer.get_height(),
        "offsets": layer.get_offsets(),
    }


def _enum_name(value) -> str | None:
    if value is None:
        return None
    if hasattr(value, "value_name"):
        return str(value.value_name)
    return str(value)


def _serialize(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if hasattr(value, "get_id"):
        return {"__gimp_ref__": True, "id": value.get_id(), "kind": type(value).__name__}
    return _enum_name(value) or str(value)


def _require_str(params: dict, key: str) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not value:
        raise BridgeError(-32602, f"missing required string: {key}")
    return value


def _require_int(params: dict, key: str) -> int:
    try:
        return int(params[key])
    except Exception as exc:
        raise BridgeError(-32602, f"missing/invalid integer: {key}") from exc


def _require_existing_path(params: dict, key: str) -> str:
    path = _require_str(params, key)
    if not Path(path).is_absolute():
        raise BridgeError(-32602, f"{key} must be an absolute path")
    if not Path(path).exists():
        raise BridgeError(-32602, f"{key} does not exist: {path}")
    return path


Gimp.main(GimpMcpBridgePlugin.__gtype__, sys.argv)
