# orx MCP bridge

Lets Claude (or any MCP client) inspect and drive a **running** [orx](https://github.com/orx/orx) game: list objects, read and change config, run any of orx's ~400 commands, spawn and delete objects, read logs and take screenshots.

```
Claude ──MCP (stdio)──▶ orx_mcp_server.py ──TCP 127.0.0.1:4747──▶ orxMCPBridge plugin (inside your game)
```

It has two parts:

- **`plugin/orxMCPBridge.c`** is a regular orx user plugin (`.so`/`.dll`/`.dylib`). It listens on a local socket and runs every request on the main thread, from the core clock, through `orxCommand_Evaluate`. That makes it safe to touch any orx module. You don't need to change your game's code to use it.
- **`server/orx_mcp_server.py`** is the MCP server that Claude talks to.

Tested on Linux x64 against orx 1.18-dev in debug and release builds, including plugin hot-swap. The Windows and macOS code paths are written (Winsock, `-undefined dynamic_lookup`) but **not tested yet**.

## 1. Build the plugin

You need the orx sources set up (`setup.sh`/`setup.bat` exports `$ORX`).

```sh
cd plugin
cmake -B build -DORX_ROOT=$ORX
cmake --build build --config Release
```

This produces `orxMCPBridged` (debug), `orxMCPBridgep` (profile) and `orxMCPBridge` (release). Copy the one matching your game's build **next to your game's executable** (its `bin/` folder).

Quick Linux build without CMake: `gcc -D__orxDEBUG__ -I$ORX/include -fPIC -shared -o orxMCPBridged.so orxMCPBridge.c -L$ORX/lib/dynamic -lorxd`.

## 2. Load it in your game (config only)

**Recommended:** add this to your **debug** config (`<game>d.ini` in projects created with `init`), so the bridge only exists in debug builds:

```ini
[Scene]                        ; any object your game creates at startup
ChildList      += MCPBridgeLoader

[MCPBridgeLoader]
OnCreate        = Command.LoadPlugin ./orxMCPBridge

[MCPBridge]                    ; all optional
Port            = 4747
;Token          = change-me    ; clients must then authenticate
;Host           = 127.0.0.1    ; don't change unless you know why

[Screenshot]
Extension       = png          ; so screenshots come back as images directly
```

When the game starts you should see `[MCPBridge] Listening on 127.0.0.1:4747` in its log.

Notes:
- Keep the `./` in `./orxMCPBridge`. orx passes the plugin's file name straight to `dlopen`. A name without a `/` is only searched in the system library folders, never in the game folder, so loading fails with `Couldn't load the plugin`. orx adds the `d`/`p` suffix and the extension for you.
- Other ways to load it: type `Plugin.Load ./orxMCPBridge` in the orx console, or call `orxPlugin_Load("./orxMCPBridge")` from game code. `--plugin` on the command line only exists in **non-embedded** orx builds.
- A load-time config command (`% Command.LoadPlugin ...` on its own line) does **not** work, because it runs before orx's plugin module is up.
- If the loader object is created again (for example on a level restart), the bridge restarts. The MCP server reconnects on its own.
- **Hot-swap:** add `Plugin` to `[Resource] WatchList`. Rebuilding the plugin while the game runs then reloads it in place.

## 3. Connect Claude

```sh
pip install -U "mcp>=2"          # pillow is optional, for .tga/.bmp screenshots

# Claude Code
claude mcp add orx -- python /absolute/path/to/server/orx_mcp_server.py

# with a token / other port:
claude mcp add orx -e ORX_MCP_PORT=4747 -e ORX_MCP_TOKEN=change-me -- python /abs/path/orx_mcp_server.py
```

Claude Desktop (`claude_desktop_config.json`):

```json
{ "mcpServers": { "orx": { "command": "python", "args": ["/absolute/path/to/server/orx_mcp_server.py"] } } }
```

`server/orx_config.py` must stay next to `orx_mcp_server.py`. Update the plugin and the server together: the server needs a plugin that knows `RAWKEYS`, `INPUTS` and `INPUT`.

The MCP server must run on the same machine as the game. Screenshots are read from the game's folder.

## Tools

| Tool | What it does |
|---|---|
| `game_status` | Engine version, working dir, frame, time |
| `run_command` | Any orx console command line, with its result and the log lines it produced |
| `run_commands` | Several commands in order. A standalone `^` becomes the previous result |
| `list_commands` | Command prototypes, filtered by prefix (`Object.`, `Camera.` …) |
| `list_config_sections` / `get_config_section` | Browse config: keys, lists, parent section. Values are literal, nothing is evaluated |
| `get_config_value` / `set_config_value` | Read resolved values / change config in memory |
| `explain_config` | Which file and line set a config value, through includes, parents and `@` references, and what it overrides |
| `validate_config` | Mistakes in config files: lines orx ignores, missing sections, parents, includes and assets |
| `diff_config` | Differences between the config files and the running game |
| `list_objects` | Live objects: GUID, name, group, enabled, world position, parent/owner |
| `create_object` / `delete_object` | Spawn from a config section / remove by GUID |
| `list_inputs` | Inputs of the current set: name, bound keys, value, active |
| `press_input` / `release_input` / `tap_input` | Play the game, by input name (`MoveLeft`, not a key) |
| `run_scenario` | A short test: commands, inputs, waits and checks, stopping at the first failure |
| `get_logs` | Recent log lines (new ones since the last call by default) |
| `take_screenshot` | The next rendered frame, returned as an image |

Things to try with Claude: *"list what's in the scene"*, *"make the enemies twice as fast and show me"*, *"why does Player have no body? check its config and the logs"*, *"slow the game to 25% and take a screenshot"*.

### Config files

`explain_config` and `validate_config` read the `.ini` files directly, so the game doesn't have to run, or even start. Point them at the file the game loads first, usually `<game>d.ini` for a debug build.

They follow orx's own loader, including its less obvious rules, but they never run commands:

- `% Command` lines and `%` values are reported, not evaluated. The same goes for `@condition?file@` includes, unless the condition is a build, a platform or a plain config value.
- Sections, textures and files that only the game's code creates or loads are unknown to them, so `validate_config` can warn about something that works.
- Misspelled keys are not detected. Debug builds of orx log those.
- Encrypted files are skipped.

### Inputs and scenarios

An input that Claude holds overrides the player. It's released by `release_input`, or by itself as soon as the connection closes, so a crash on Claude's side never leaves one stuck. `Input.SetValue <input> <value> true` through `run_command` doesn't have that safety net.

`run_scenario` takes a list of steps:

| Step | Fields |
|---|---|
| `command` | `command`. A standalone `^` is the previous command step's result |
| `press`, `release`, `tap` | `input`, `value` (1 by default, not for `release`), `ms` (`tap` only, 100 by default) |
| `wait` | `ms` |
| `expect_objects` | `name` (exact), `op` (`gte`), `count` (1), `timeout_ms` |
| `expect_result` | `command`, `op` (`eq`), `value`, `timeout_ms` |
| `expect_logs` | `contains` (with `timeout_ms`) or `not_contains`, in lines logged since the start |

`op` is one of `eq`, `ne`, `gt`, `gte`, `lt`, `lte`, plus `contains` for `expect_result`. With `timeout_ms`, a check is repeated until it passes or time runs out.

```json
[{"do": "press", "input": "MoveRight"},
 {"do": "expect_objects", "name": "Explosion", "timeout_ms": 3000},
 {"do": "expect_logs", "not_contains": "ERROR"}]
```

Scenarios run in real time, not frame by frame, for 30 seconds of waits and timeouts at most. Held inputs are released at the end, but other changes to the game stay.

## 4. Optional: the orx skill

`skills/orx` is a [Claude Code skill](https://code.claude.com/docs/en/skills). It teaches Claude orx's config rules and common traps, and how to debug a running game with these tools. It also helps when no game is running. Copy it into your game's project:

```sh
mkdir -p <your game>/.claude/skills
cp -r skills/orx <your game>/.claude/skills/
```

Or copy it to `~/.claude/skills/` to have it in all your projects.

## Security

The bridge can run **any** orx command in your game, including `Config.Save` and resource access. So:

- It binds to `127.0.0.1` only, unless you change `Host`, and it logs a warning if you do.
- Set `Token` if other users share your machine.
- Keep it in debug config only, so it never ships.
- It refuses to load or unload itself over its own connection, because that would unload the code that's running. Use the console or game code for that.

## Wire protocol

Plain TCP. Each request is one text line, and each response is one JSON line. You can pipeline requests. At most 4 clients and 32 requests per frame (`MaxRequestsPerFrame`).

```
PING                   AUTH <token>          EVAL <command line>
COMMANDS [prefix]      SECTIONS [prefix]     KEYS <section>
OBJECTS [name filter]  LOGS [since-seq]       RAWKEYS <section>
INPUTS                 INPUT <name> <value|reset>
```

`KEYS` resolves values, which runs any `%command` they contain and draws random ranges. `RAWKEYS` returns them as written.

You can poke at it with `nc 127.0.0.1 4747`. That makes it easy to drive from other tools too, like editors, test scripts or CI smoke tests.

## Limitations / ideas

- Release builds of orx don't emit engine debug messages, so failed commands come back with fewer explanations.
- `set_config_value` doesn't write to disk. To persist changes, edit the `.ini` files: with `Config` in `WatchList`, orx hot-reloads them.
- Possible next steps: push notifications for events, and an MCP resource that exposes the config files.

License: zlib, same as orx.
