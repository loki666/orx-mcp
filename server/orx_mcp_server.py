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
import math
import re
import os
import socket
import threading
import time
from pathlib import Path
from typing import Annotated, Any, Literal, Union

import anyio
from pydantic import BaseModel, ConfigDict, Field, model_validator

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

import orx_config

HOST = os.environ.get("ORX_MCP_HOST", "127.0.0.1")
PORT = int(os.environ.get("ORX_MCP_PORT", "4747"))
TOKEN = os.environ.get("ORX_MCP_TOKEN", "")
NO_OBJECT = "0XFFFFFFFFFFFFFFFF"  # orxU64_UNDEFINED, upper case
TIMEOUT = float(os.environ.get("ORX_MCP_TIMEOUT", "10"))


class BridgeError(ToolError):
    """A ToolError, as the SDK hides the message of any other exception from the client."""


class Bridge:
    """Line-based client for the orxMCPBridge plugin. Reconnects on demand, unless told otherwise.

    The plugin releases the inputs a connection holds as soon as it closes."""

    def __init__(self, reconnect: bool = True) -> None:
        self._reconnect = reconnect
        self._connected_before = False
        self._sock: socket.socket | None = None
        self._file = None
        self._lock = threading.Lock()
        self.last_log_seq = 0

    def _connect(self) -> None:
        if self._connected_before and not self._reconnect:
            raise BridgeError(f"Lost connection to the game on {HOST}:{PORT}.")
        self._connected_before = True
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
        # The socket only really closes once its file object is closed too
        for item in (self._file, self._sock):
            try:
                if item:
                    item.close()
            except OSError:
                pass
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

    def request_all(self, verb: str, args: list[str]) -> list[dict[str, Any]]:
        """Sends many requests without waiting for each reply, as the game handles several per frame."""
        replies: list[dict[str, Any]] = []
        with self._lock:
            self._drop_if_stale()
            try:
                if self._sock is None:
                    self._connect()
                for start in range(0, len(args), 32):
                    batch = args[start : start + 32]
                    self._file.write("".join(f"{verb} {arg}\n" for arg in batch))
                    self._file.flush()
                    for _ in batch:
                        raw = self._file.readline()
                        if not raw:
                            raise ConnectionError("bridge closed the connection")
                        replies.append(json.loads(raw))
            except (OSError, json.JSONDecodeError) as exc:
                self.close()
                raise BridgeError(f"Lost connection to the game on {HOST}:{PORT} ({exc}).") from exc
        return replies


bridge = Bridge()


def _quote(value: str) -> str:
    """Quotes an argument for the orx command parser when needed."""
    if value == "" or any(c in value for c in ' \t#,"'):
        return '"' + value.replace('"', "'") + '"'
    return value


def _logs(reply: dict[str, Any]) -> list[str]:
    return [entry["text"] for entry in reply.get("logs", [])]


def _chain(command: str, previous: str | None) -> str:
    """Replaces a standalone ^ with the previous command's result."""
    if previous is None:
        return command
    return re.sub(r"(?<!\S)\^(?!\S)", lambda _m: _quote(previous), command)


def _eval(command: str, via: Bridge | None = None) -> dict[str, Any]:
    reply = (via or bridge).request("EVAL", command)
    out: dict[str, Any] = {"ok": reply.get("ok", False)}
    if reply.get("ok"):
        out["result"] = reply.get("result")
    else:
        out["error"] = reply.get("error")
    logs = _logs(reply)
    if logs:
        out["logs"] = logs
    return out


def _eval_object(command: str, via: Bridge | None = None) -> dict[str, Any]:
    """Like _eval, but orx's "no such object" GUID is a failure: orx itself reports a success."""
    out = _eval(command, via)
    if out["ok"] and str(out["result"]).upper() == NO_OBJECT:
        del out["result"]
        out = {**out, "ok": False, "error": f"{command}: no such object or config section (see logs)"}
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
        "run_commands where ^ stands for the previous command's result. To play the game, use "
        "list_inputs then press_input / tap_input; to check a behaviour, use run_scenario. "
        "explain_config and validate_config read the .ini files themselves, and need no running game."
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
        command = _chain(command, previous)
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


MAX_ENTRIES = 100  # in a reply
ConfigPath = Annotated[
    str,
    Field(description="The .ini file the game loads first. For a debug build that is usually <game>d.ini, which includes <game>.ini"),
]
GameDir = Annotated[
    str | None,
    Field(description="The game's working directory, which [Resource] paths are relative to. By default: the folder of path, and bin/ next to it"),
]


def _load_config(path: str, game_dir: str | None, build: str) -> orx_config.Config:
    try:
        return orx_config.Config(path, game_dir, build)
    except (orx_config.ConfigError, OSError) as exc:
        raise BridgeError(str(exc)) from exc


@mcp.tool(annotations=READ)
def explain_config(
    path: ConfigPath,
    section: str,
    key: str | None = None,
    game_dir: GameDir = None,
    build: Literal["debug", "profile", "release"] = "debug",
) -> dict[str, Any]:
    """Tells which file and line set a config value, following includes, parents and @ references, and
    which other values it overrides. Without a key: all the section's keys, inherited ones included.
    Reads the files, without a running game. Commands (%...) are not run."""
    config = _load_config(path, game_dir, build)
    try:
        out = orx_config.explain_value(config, section, key) if key else orx_config.explain_section(config, section)
    except orx_config.ConfigError as exc:
        raise BridgeError(str(exc)) from exc
    if config.notes:
        out["notes"] = config.notes
    return out


@mcp.tool(annotations=READ)
def validate_config(
    path: ConfigPath,
    game_dir: GameDir = None,
    build: Literal["debug", "profile", "release"] = "debug",
) -> dict[str, Any]:
    """Checks config files without running the game: syntax that orx ignores, missing includes, parents,
    sections, textures, sounds and fonts, @ references that lead nowhere, values replaced in the same file.
    Sections and textures that the game's code creates are reported as missing: check before "fixing"."""
    config = _load_config(path, game_dir, build)
    problems, notes = orx_config.validate(config)
    out: dict[str, Any] = {
        "files": config.files,
        "sections": len(config.sections),
        "errors": sum(severity == "error" for severity, _, _ in problems),
        "warnings": sum(severity == "warning" for severity, _, _ in problems),
        "problems": [f"{severity}: {f'{site}: ' if site else ''}{text}" for severity, site, text in problems[:MAX_ENTRIES]],
    }
    if len(problems) > MAX_ENTRIES:
        out["not_shown"] = len(problems) - MAX_ENTRIES
    if notes:
        out["notes"] = notes
    return out


@mcp.tool(annotations=READ)
def diff_config(
    path: ConfigPath,
    section: str | None = None,
    build: Literal["debug", "profile", "release"] = "debug",
) -> dict[str, Any]:
    """Compares the config files with what the running game holds, for one section or all of them. Shows
    edits the game hasn't loaded yet, and values changed in the game (set_config_value, its code) that
    aren't in the files."""
    status = _check(bridge.request("PING"))
    config = _load_config(path, status.get("cwd"), build)
    in_game = _check(bridge.request("SECTIONS"))["sections"]
    if section is not None and section not in config.sections and section not in in_game:
        raise BridgeError(f"No section [{section}], neither in the files nor in the game")

    in_files = [name for name in config.sections if config.sections[name].sites]
    wanted = in_files if section is None else [section] if section in config.sections else []
    present = set(in_game)
    asked = [name for name in wanted if name in present]
    differences: dict[str, Any] = {}
    for name, reply in zip(asked, bridge.request_all("RAWKEYS", asked)):
        difference = orx_config.diff_section(config, name, _check(reply))
        if difference:
            differences[name] = difference
    out: dict[str, Any] = {
        "game": status.get("cwd"),
        "compared": len(asked),
        "different": len(differences),
        "differences": dict(list(differences.items())[:MAX_ENTRIES]),
        "only_in_files": [name for name in wanted if name not in present][:MAX_ENTRIES],
    }
    only_in_game = [name for name in in_game if name not in config.sections and not orx_config.from_engine(name)]
    if section is None:
        out["only_in_game"] = only_in_game[:MAX_ENTRIES]
        if len(only_in_game) > MAX_ENTRIES:
            out["only_in_game_total"] = len(only_in_game)
    elif section in only_in_game:
        out["only_in_game"] = [section]
    if config.notes:
        out["notes"] = config.notes
    return out


@mcp.tool(annotations=READ)
def list_objects(name_filter: str = "") -> dict[str, Any]:
    """Lists live objects: GUID, config name, group, enabled flag, world position, parent and
    owner GUIDs. name_filter is a case-sensitive substring match."""
    reply = _check(bridge.request("OBJECTS", name_filter))
    return {"count": reply["count"], "objects": reply["objects"]}


@mcp.tool(annotations=WRITE)
def create_object(config_section: str) -> dict[str, Any]:
    """Creates an object from a config section (with its children) and returns its GUID."""
    return _eval_object(f"Object.Create {_quote(config_section)}")


@mcp.tool(annotations=WRITE)
def delete_object(guid: str) -> dict[str, Any]:
    """Deletes a live object by GUID (as returned by list_objects)."""
    return _eval_object(f"Object.Delete {guid}")


@mcp.tool(annotations=READ)
def list_inputs() -> dict[str, Any]:
    """Lists the inputs (game actions) of the current input set: name, bound keys/buttons, value,
    whether it's active, and whether press_input is holding it."""
    reply = _check(bridge.request("INPUTS"))
    return {"set": reply["set"], "inputs": reply["inputs"]}


@mcp.tool(annotations=WRITE)
def press_input(name: str, value: float = 1.0) -> str:
    """Presses and holds an input by its name in list_inputs (e.g. 'MoveLeft', not a key name).
    value is for analog inputs, e.g. -0.5: like a stick's, it goes through the input's dead zone, so
    the game sees a bit less. It overrides the player until release_input, or until
    this server's connection to the game closes."""
    _check(bridge.request("INPUT", f"{name} {value:f}"))
    return f"{name} is held at {value:g}"


@mcp.tool(annotations=WRITE)
def release_input(name: str) -> str:
    """Releases an input held by press_input."""
    _check(bridge.request("INPUT", f"{name} reset"))
    return f"{name} is released"


def _tap(via: Bridge, name: str, value: float, ms: int) -> None:
    _check(via.request("INPUT", f"{name} {value:f}"))
    # Each reply takes a frame, so even a very short tap is seen by the game
    time.sleep(ms / 1000)
    _check(via.request("INPUT", f"{name} reset"))


@mcp.tool(annotations=WRITE)
async def tap_input(
    name: str, ms: Annotated[int, Field(ge=1, le=10000)] = 100, value: float = 1.0
) -> str:
    """Presses an input, holds it for ms milliseconds, then releases it."""
    await anyio.to_thread.run_sync(_tap, bridge, name, value, ms)
    return f"{name} was held at {value:g} for {ms} ms"


# --- Scenarios ---

MAX_SCENARIO_MS = 30000
Line = Annotated[str, Field(min_length=1, pattern=r"^[^\r\n]+$")]
Op = Literal["eq", "ne", "gt", "gte", "lt", "lte", "contains"]


class _Step(BaseModel):
    model_config = ConfigDict(extra="forbid")

    def duration(self) -> int:
        return getattr(self, "ms", 0) + getattr(self, "timeout_ms", 0)


class CommandStep(_Step):
    """Runs an orx command; a standalone ^ is the previous command step's result. Fails if the
    command does, or if it finds no object: use expect_result to check that there is none."""

    do: Literal["command"]
    command: Line


class PressStep(_Step):
    """Holds an input until a release step or the end of the scenario."""

    do: Literal["press"]
    input: Line
    value: float = 1.0


class ReleaseStep(_Step):
    do: Literal["release"]
    input: Line


class TapStep(_Step):
    do: Literal["tap"]
    input: Line
    value: float = 1.0
    ms: int = Field(100, ge=1, le=MAX_SCENARIO_MS)


class WaitStep(_Step):
    do: Literal["wait"]
    ms: int = Field(ge=0, le=MAX_SCENARIO_MS)


class ExpectObjectsStep(_Step):
    """Checks how many live objects have exactly this name (at least one by default)."""

    do: Literal["expect_objects"]
    name: Line
    op: Literal["eq", "ne", "gt", "gte", "lt", "lte"] = "gte"
    count: int = 1
    timeout_ms: int = Field(0, ge=0, le=MAX_SCENARIO_MS, description="Keep checking this long until true")


class ExpectResultStep(_Step):
    """Compares a command's result, e.g. 'Config.GetValue Game Score'. ^ works as in command steps."""

    do: Literal["expect_result"]
    command: Line
    op: Op = "eq"
    value: Union[bool, float, str]
    timeout_ms: int = Field(
        0, ge=0, le=MAX_SCENARIO_MS, description="Keep running the command this long until true"
    )

    @model_validator(mode="after")
    def _ordering_needs_a_number(self) -> "ExpectResultStep":
        if self.op in ("gt", "gte", "lt", "lte") and _number(self.value) is None:
            raise ValueError(f"{self.op} needs a number")
        return self


class ExpectLogsStep(_Step):
    """Checks the lines logged since the scenario started. Give contains or not_contains."""

    do: Literal["expect_logs"]
    contains: str = ""
    not_contains: str = ""
    timeout_ms: int = Field(0, ge=0, le=MAX_SCENARIO_MS, description="For contains: wait this long")

    @model_validator(mode="after")
    def _one_check(self) -> "ExpectLogsStep":
        if bool(self.contains) == bool(self.not_contains):
            raise ValueError("give either contains or not_contains")
        if self.not_contains and self.timeout_ms:
            raise ValueError("timeout_ms only works with contains")
        return self


Step = Annotated[
    Union[
        CommandStep, PressStep, ReleaseStep, TapStep, WaitStep,
        ExpectObjectsStep, ExpectResultStep, ExpectLogsStep,
    ],
    Field(discriminator="do"),
]


def _number(value: Any) -> float | None:
    try:
        return None if isinstance(value, bool) else float(value)
    except (TypeError, ValueError):
        return None


def _compare(actual: Any, op: str, expected: Any) -> bool:
    a, b = _number(actual), _number(expected)
    if op in ("eq", "ne"):
        if a is not None and b is not None:
            equal = math.isclose(a, b, rel_tol=1e-5, abs_tol=1e-5)  # orx uses 32-bit floats
        elif isinstance(expected, bool):
            equal = str(actual).strip().lower() == str(expected).lower()
        else:
            equal = str(actual).strip() == str(expected).strip()
        return equal == (op == "eq")
    if op == "contains":
        return str(expected) in str(actual)
    if a is None or b is None:
        return False
    return {"gt": a > b, "gte": a >= b, "lt": a < b, "lte": a <= b}[op]


def _logs_since(via: Bridge, seq: int) -> tuple[list[str], bool]:
    """Log lines after seq, and whether the plugin still had all of them."""
    reply = _check(via.request("LOGS", str(seq)))
    entries = reply["logs"]
    return _logs(reply), not entries or entries[0]["seq"] == seq + 1


def _check_expectation(via: Bridge, step: Any, previous: str | None, log_seq: int) -> tuple[bool, dict[str, Any]]:
    if step.do == "expect_objects":
        objects = _check(via.request("OBJECTS", step.name))["objects"]
        count = sum(1 for item in objects if item["name"] == step.name)
        return _compare(count, step.op, step.count), {"actual": count}
    if step.do == "expect_result":
        reply = _eval(_chain(step.command, previous), via)
        if not reply["ok"]:
            raise BridgeError(f"{step.command}: {reply['error']} {reply.get('logs', '')}".strip())
        return _compare(reply["result"], step.op, step.value), {"actual": reply["result"]}
    lines, complete = _logs_since(via, log_seq)
    found = [line for line in lines if (step.contains or step.not_contains) in line]
    if not found and not complete:
        raise BridgeError("The game logged too much: the oldest lines of this scenario are gone, can't check")
    return bool(found) == bool(step.contains), {"actual": found[:5]}


def _run_scenario(steps: list[Any]) -> dict[str, Any]:
    budget = sum(step.duration() for step in steps)
    if budget > MAX_SCENARIO_MS:
        raise BridgeError(f"Waits and timeouts add up to {budget} ms, the maximum is {MAX_SCENARIO_MS}")

    # Its own connection: closing it releases whatever is still held, however the scenario ends.
    # No reconnection, as inputs would be released half-way or the game would be another one.
    via = Bridge(reconnect=False)
    start = time.monotonic()
    done: list[dict[str, Any]] = []
    result: dict[str, Any] = {"ok": True}
    log_seq, previous = 0, None
    try:
        log_seq = int(_check(via.request("PING"))["lastSeq"])
        for step in steps:
            record: dict[str, Any] = {"ok": False, **step.model_dump(exclude_defaults=True)}
            done.append(record)
            if step.do == "command":
                reply = _eval_object(_chain(step.command, previous), via)
                record.update(reply)
                if not reply["ok"]:
                    raise BridgeError(reply["error"])
                previous = reply["result"]
            elif step.do == "press":
                _check(via.request("INPUT", f"{step.input} {step.value:f}"))
            elif step.do == "release":
                _check(via.request("INPUT", f"{step.input} reset"))
            elif step.do == "tap":
                _tap(via, step.input, step.value, step.ms)
            elif step.do == "wait":
                time.sleep(step.ms / 1000)
            else:
                deadline = time.monotonic() + step.timeout_ms / 1000
                while True:
                    passed, details = _check_expectation(via, step, previous, log_seq)
                    if passed or time.monotonic() >= deadline:
                        break
                    time.sleep(0.05)
                record.update(details)
                if not passed:
                    raise BridgeError("Expectation not met")
            record["ok"] = True
    except BridgeError as exc:
        result = {"ok": False, "error": str(exc)}
        if done:
            result["failed_step"] = len(done)
        try:
            result["logs"] = _logs_since(via, log_seq)[0][-20:]
        except BridgeError:
            pass
    finally:
        via.close()
    return {**result, "elapsed_ms": round((time.monotonic() - start) * 1000), "steps": done}


@mcp.tool(annotations=WRITE)
async def run_scenario(steps: Annotated[list[Step], Field(min_length=1, max_length=50)]) -> dict[str, Any]:
    """Plays a short test in the live game: runs steps in order and stops at the first one that fails.

    Example: [{"do": "command", "command": "Object.Create Enemy"},
    {"do": "press", "input": "MoveRight"},
    {"do": "expect_objects", "name": "Explosion", "timeout_ms": 3000},
    {"do": "expect_result", "command": "Config.GetValue Game Score", "op": "gte", "value": 10},
    {"do": "expect_logs", "not_contains": "ERROR"}]

    Runs in real time, 30 s at most for all waits and timeouts together. Held inputs are always
    released at the end; other changes to the game are not undone. failed_step counts from 1."""
    return await anyio.to_thread.run_sync(_run_scenario, steps)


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
