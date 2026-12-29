"""
orx MCP server: lets an MCP client (Claude Code, Claude Desktop, ...) inspect and
drive a running orx game through the orxMCPBridge plugin.

Environment:
  ORX_MCP_HOST   default 127.0.0.1
  ORX_MCP_PORT   default 4747
  ORX_MCP_TOKEN  optional, must match [MCPBridge] Token in the game's config
  ORX_MCP_TIMEOUT seconds, default 10

Run:  python orx_mcp_server.py        (stdio transport)
"""

from __future__ import annotations

import json
import re
import os
import socket
import threading
import time
from pathlib import Path
from typing import Any

try:  # MCP Python SDK 2.x
    from mcp.server.mcpserver import Image, MCPServer
except ImportError:  # MCP Python SDK 1.x
    from mcp.server.fastmcp import FastMCP as MCPServer, Image  # type: ignore

from mcp.types import ToolAnnotations

HOST = os.environ.get("ORX_MCP_HOST", "127.0.0.1")
PORT = int(os.environ.get("ORX_MCP_PORT", "4747"))
TOKEN = os.environ.get("ORX_MCP_TOKEN", "")
TIMEOUT = float(os.environ.get("ORX_MCP_TIMEOUT", "10"))


class BridgeError(RuntimeError):
    pass


class Bridge:
    """Line-based client for the orxMCPBridge plugin. Reconnects on demand."""

    def __init__(self) -> None:
        self._sock: socket.socket | None = None
        self._file = None
        self._lock = threading.Lock()
        self.last_log_seq = 0

    def _connect(self) -> None:
        try:
            sock = socket.create_connection((HOST, PORT), timeout=TIMEOUT)
        except OSError as exc:
            raise BridgeError(
                f"Can't reach the game on {HOST}:{PORT} ({exc}). Is it running with the "
                "orxMCPBridge plugin loaded? Look for '[MCPBridge] Listening on ...' in its log."
            ) from exc
        sock.settimeout(TIMEOUT)
        self._sock, self._file = sock, sock.makefile("rw", encoding="utf-8", newline="\n")
        if TOKEN:
            reply = self._roundtrip(f"AUTH {TOKEN}")
            if not reply.get("ok"):
                self.close()
                raise BridgeError(f"Bridge refused the token: {reply.get('error')}")

    def close(self) -> None:
        try:
            if self._sock:
                self._sock.close()
        finally:
            self._sock, self._file = None, None

    def _roundtrip(self, line: str) -> dict[str, Any]:
        assert self._file is not None
        self._file.write(line + "\n")
        self._file.flush()
        raw = self._file.readline()
        if not raw:
            raise ConnectionError("bridge closed the connection")
        return json.loads(raw)

    def _drop_if_stale(self) -> None:
        """Closes a connection the game already closed (e.g. it was restarted)."""
        if self._sock is None:
            return
        try:
            self._sock.settimeout(0)
            stale = self._sock.recv(1, socket.MSG_PEEK) == b""
        except BlockingIOError:
            stale = False  # open, nothing pending
        except OSError:
            stale = True
        if stale:
            self.close()
        else:
            self._sock.settimeout(TIMEOUT)

    def request(self, verb: str, args: str = "") -> dict[str, Any]:
        line = f"{verb} {args}".strip()
        if "\n" in line or "\r" in line:
            raise BridgeError("Requests must be a single line")
        with self._lock:
            self._drop_if_stale()
            for attempt in (1, 2):
                sent = False
                try:
                    if self._sock is None:
                        self._connect()
                    sent = True
                    return self._roundtrip(line)
                except (OSError, ConnectionError, json.JSONDecodeError) as exc:
                    self.close()
                    # The game may have run the command even though no reply came: never send it twice
                    if sent and verb == "EVAL":
                        raise BridgeError(
                            f"No reply from the game on {HOST}:{PORT} ({exc}). The command may or may "
                            "not have run, and was not retried: check the game's state first."
                        ) from exc
                    if attempt == 2:
                        raise BridgeError(
                            f"Lost connection to the game on {HOST}:{PORT}. It may have exited or crashed."
                        )
        raise AssertionError("unreachable")


bridge = Bridge()


def _quote(value: str) -> str:
    """Quotes an argument for the orx command parser when needed."""
    if value == "" or any(c in value for c in ' \t#,"'):
        return '"' + value.replace('"', "'") + '"'
    return value


def _logs(reply: dict[str, Any]) -> list[str]:
    return [entry["text"] for entry in reply.get("logs", [])]


def _eval(command: str) -> dict[str, Any]:
    reply = bridge.request("EVAL", command)
    out: dict[str, Any] = {"ok": reply.get("ok", False)}
    if reply.get("ok"):
        out["result"] = reply.get("result")
    else:
        out["error"] = reply.get("error")
    logs = _logs(reply)
    if logs:
        out["logs"] = logs
    return out


def _check(reply: dict[str, Any]) -> dict[str, Any]:
    if not reply.get("ok"):
        raise BridgeError(reply.get("error", "bridge error"))
    return reply


mcp = MCPServer(
    "orx",
    instructions=(
        "Tools to inspect and drive a running orx game engine instance. orx is data-driven: "
        "most behaviour lives in config sections (INI). Typical loop: list_objects / "
        "get_config_section to understand the scene, run_command or set_config_value to change "
        "it, then take_screenshot to check the result. Object references are GUIDs like "
        "0x0000000100000010. Use list_commands to discover the ~400 built-in commands "
        "(Object.*, Config.*, Camera.*, Viewport.*, Sound.*, ...). To chain commands, use "
        "run_commands where ^ stands for the previous command's result."
    ),
)

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)


@mcp.tool(annotations=READ)
def game_status() -> dict[str, Any]:
    """Checks the connection and returns engine version, working directory, frame count and time."""
    return _check(bridge.request("PING"))


@mcp.tool(annotations=WRITE)
def run_command(command: str) -> dict[str, Any]:
    """Runs one orx command line in the live game, exactly as typed in the orx console.

    Examples: 'Object.Create Bullet', 'Object.SetPosition 0x0000000100000010 (0, 50, 0)',
    'Clock.SetModifier core multiply 0.25', 'Config.Reload'.
    Returns the result plus any log lines the command produced.
    """
    return _eval(command)


@mcp.tool(annotations=WRITE)
def run_commands(commands: list[str], stop_on_error: bool = True) -> list[dict[str, Any]]:
    """Runs several orx command lines in order. A standalone ^ in a command is replaced by the
    previous command's result, e.g. ['Object.FindNext Player', 'Object.SetRotation ^ 45'].
    Stops at the first failure unless stop_on_error is false."""
    results: list[dict[str, Any]] = []
    previous: str | None = None
    for command in commands:
        if previous is not None:
            command = re.sub(r"(?<!\S)\^(?!\S)", lambda _m: _quote(previous), command)
        result = {"command": command, **_eval(command)}
        previous = result.get("result") if result["ok"] else None
        results.append(result)
        if stop_on_error and not result["ok"]:
            break
    return results


@mcp.tool(annotations=READ)
def list_commands(prefix: str = "") -> list[str]:
    """Lists registered orx commands with their prototypes, e.g. prefix 'Object.' or 'Camera'."""
    return _check(bridge.request("COMMANDS", prefix))["commands"]


@mcp.tool(annotations=READ)
def list_config_sections(prefix: str = "") -> list[str]:
    """Lists config section names currently loaded (case-insensitive prefix filter)."""
    return _check(bridge.request("SECTIONS", prefix))["sections"]


@mcp.tool(annotations=READ)
def get_config_section(section: str) -> dict[str, Any]:
    """Returns a config section's own keys and values (lists as arrays) and its parent section.
    Values are literal, as written in config: commands (%...) and random ranges (a ~ b) are not
    evaluated, use get_config_value for that. Inherited keys are not expanded: follow 'parent'."""
    reply = _check(bridge.request("RAWKEYS", section))
    return {"section": reply["section"], "parent": reply["parent"], "keys": reply["keys"]}


@mcp.tool(annotations=READ)
def get_config_value(section: str, key: str) -> dict[str, Any]:
    """Reads one config value as the engine resolves it (inheritance, random ranges, commands)."""
    return _eval(f"Config.GetValue {_quote(section)} {_quote(key)}")


@mcp.tool(annotations=WRITE)
def set_config_value(section: str, key: str, value: str) -> dict[str, Any]:
    """Sets a config value in memory. Affects objects created afterwards; existing objects keep
    their state (recreate them, or use Object.* commands). Not written to disk."""
    return _eval(f"Config.SetValue {_quote(section)} {_quote(key)} {_quote(value)}")


@mcp.tool(annotations=READ)
def list_objects(name_filter: str = "") -> dict[str, Any]:
    """Lists live objects: GUID, config name, group, enabled flag, world position, parent and
    owner GUIDs. name_filter is a case-sensitive substring match."""
    reply = _check(bridge.request("OBJECTS", name_filter))
    return {"count": reply["count"], "objects": reply["objects"]}


@mcp.tool(annotations=WRITE)
def create_object(config_section: str) -> dict[str, Any]:
    """Creates an object from a config section (with its children) and returns its GUID."""
    return _eval(f"Object.Create {_quote(config_section)}")


@mcp.tool(annotations=WRITE)
def delete_object(guid: str) -> dict[str, Any]:
    """Deletes a live object by GUID (as returned by list_objects)."""
    return _eval(f"Object.Delete {guid}")


@mcp.tool(annotations=READ)
def get_logs(only_new: bool = True) -> list[str]:
    """Returns the game's recent log lines (last 1024 kept by the plugin). With only_new, returns
    just the lines produced since the previous get_logs call."""
    since = bridge.last_log_seq if only_new else 0
    reply = _check(bridge.request("LOGS", str(since)))
    if int(reply["lastSeq"]) < since:  # the game was restarted: its log numbering too
        reply = _check(bridge.request("LOGS", "0"))
    bridge.last_log_seq = int(reply["lastSeq"])
    return _logs(reply)


@mcp.tool(annotations=READ)
def take_screenshot() -> Image:
    """Captures the game's next rendered frame and returns it as an image."""
    status = _check(bridge.request("PING"))
    reply = bridge.request("EVAL", "Screenshot.Capture")
    if not reply.get("ok") or not reply.get("result"):
        raise BridgeError(f"Screenshot failed: {reply.get('error')} {_logs(reply)}")
    path = Path(reply["result"])
    if not path.is_absolute():
        path = Path(status["cwd"]) / path

    # The capture happens at the end of the frame: wait for a complete file
    deadline, last_size = time.time() + 5, -1
    while time.time() < deadline:
        if path.exists():
            size = path.stat().st_size
            if size > 0 and size == last_size:
                break
            last_size = size
        time.sleep(0.1)
    else:
        raise BridgeError(
            f"Screenshot file {path} never appeared. The MCP server must run on the same machine "
            "as the game."
        )

    suffix = path.suffix.lower().lstrip(".")
    if suffix in ("png", "jpg", "jpeg"):
        return Image(path=path)
    try:  # tga/bmp/qoi: convert when Pillow is available
        import io

        from PIL import Image as PILImage

        buffer = io.BytesIO()
        PILImage.open(path).save(buffer, format="PNG")
        return Image(data=buffer.getvalue(), format="png")
    except Exception as exc:  # noqa: BLE001
        raise BridgeError(
            f"Screenshot saved as .{suffix}. Set [Screenshot] Extension = png in the game's config "
            f"(or pip install pillow). Details: {exc}"
        )


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
