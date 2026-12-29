---
name: orx
description: Build and debug games made with the orx engine (orx-project.org). Covers orx config (.ini) semantics such as inheritance, lists, random values and commands, objects, physics flags, animations, FX, inputs and triggers, and how to check config files and inspect, drive and test a running game with the orx MCP tools (explain_config, validate_config, list_objects, run_command, run_scenario, take_screenshot...). Use for any work in a project with orx config files or code that includes orx.h.
---

# Working on orx games

orx is data-driven: most of a game lives in `.ini` config, and objects are created from config sections. Mistakes rarely crash. They give an object that is missing, invisible or inert, plus at most a log line, so **look instead of assuming**.

## Look things up, don't guess

Key names are easy to misremember. These sources match the project's version of orx:

1. `CreationTemplate.ini` (objects, graphics, bodies, animations, FX, spawners, sounds, triggers, viewports, cameras) and `SettingsTemplate.ini` (display, inputs, physics, resources, clock): every key, with its type and default. Projects made with orx's `init` have them in `data/config/`; otherwise see `$ORX/bin/`.
2. `list_commands` with a prefix (`Object.`, `Config.`): exact arguments of each command.
3. `$ORX/include/**/orx*.h` for the C API, and `$ORX/src` for actual behaviour. `$ORX` is orx's `code` folder.
4. `tutorial/` in the orx repository for small complete examples.

## Config syntax

| Syntax | Meaning |
|---|---|
| `[Child@Parent]` | Section inheritance. `[Child@@]` drops the parent, the default one included. `[Child@]` does nothing |
| `Key = @Other` / `@Other.Key2` / `@.Key2` | Value taken from another section / key / this section |
| `Key = @` | The section's own name. In a parent, it gives the child's name |
| `A # B # C` | List. Keys that don't expect a list pick **a random item** |
| `1 ~ 5`, `0 ~2~ 10` | Random value, with an optional step. Drawn at each read |
| `Key += X` | Appends, to a copy of the value inherited so far |
| `Key = % Command args` | Command run **each time the key is read** |
| `% Command args` alone on a line | Command run once, at load. **orx also skips the next line**, unless a `;` follows the command: leave a blank line |
| `@file.ini@`, `@debug?file.ini@` | Include, conditional include |
| `"a ; b"` | Block: needed for `;` or several lines |
| `;` | Comment |
| `![Section]` | Empties the section first. Defining a section again otherwise **extends** it |

Files load in order and the last value wins, so a value that seems ignored is often overridden in a later file, such as a debug-only config.

A line without `=` is dropped, **and so is the next one**. Include paths are relative to the `[Resource]` `Config` folders, not to the file that includes.

## Checking the files (orx MCP tools, no running game needed)

Give these tools the `.ini` that the game loads first: usually `<game>d.ini` for a debug build.

- `explain_config` with a section and key: which file and line set the value, and what it overrides. Start here when a value isn't what you expect.
- `validate_config` after editing: ignored lines, missing sections, parents, includes, textures, sounds and fonts. It doesn't know what the game's code creates or loads, nor misspelled keys, so check each warning before changing anything. The game's logs do report misspelled keys.
- `diff_config` compares the files with the running game, so this one needs it. Use it when an edit has no effect, or to find experiments you haven't saved.

`Graphic = @` with `Texture = ...` in the same section is the usual way to keep an object and its graphic together. The same works for `Text`, `Body` and so on.

## Engine facts that cause bugs

- **Coordinates:** y points down, so a positive y in `Gravity` pulls down. Rotations are in degrees in config and commands.
- **Visibility:** an object must be inside the camera's frustum on z too. Typical setup: camera at z = -1, `FrustumNear = 0`, `FrustumFar = 2`, objects at z = 0. It must also be in a group listed in the camera's `GroupList`.
- **Physics:** `Body` → `PartList` → parts with `Type`. Two parts collide only if **each one's `SelfFlags` is in the other's `CheckMask`**. At least one body needs `Dynamic = true`. `Solid = false` makes a sensor: events, but no collision response.
- **Don't create or delete bodies inside a physics contact event** in C code. Note what happened, and act after the step.
- **Limits per object:** 8 FXs, 4 sounds, 16 triggers. 8 vertices per mesh part, entered clockwise.
- **Children** are deleted with their owner. `LifeTime` can also delete objects without any code.
- **Inputs:** code reads input names (`Jump`), never keys. Bindings live in an input set, and only the current set and enabled ones are updated. Values under the threshold (0.15 by default) are ignored.
- **Deletion** from a command takes effect later in the frame.

## With a running game (orx MCP tools)

Start with `game_status`, and check that `cwd` is the project you expect. If it fails, the game isn't running with the bridge: keep to the files, and tell the user.

**Commands can report success when nothing worked:**

- `Object.Create`, `Object.FindNext` and `Object.Set*` return `0xFFFFFFFFFFFFFFFF` for "no such object / section", with `ok: true` in `run_command` and `run_commands`. `create_object`, `delete_object` and `command` steps in scenarios do report it as a failure.
- Getters on a deleted or wrong GUID return a plain default, such as `(0, 0, 0)` for a position. Check with `list_objects` first.
- `Config.GetValue` on a missing key gives an empty string, and may create the section: afterwards `Config.HasSection` says true.
- Debug builds log what went wrong next to the result: missing sections, textures that can't load, even `<Positon> was found instead of requested key <Position>, typo?`. Read `logs` every time. Release builds log far less.

**Changing things:**

- `set_config_value` and edited `.ini` files only affect objects created **afterwards**. Create the object again, or change the live one with `Object.*` commands.
- `set_config_value` isn't saved. Once a value works, write it to the `.ini` file.
- With `WatchList = Config # Texture` in `[Resource]`, saved files reload by themselves. Otherwise use `Config.Reload`, which returns false when an optional file is missing even though the rest was reloaded, so check a value.
- `get_config_section` shows a section's own literal values. Follow `parent` for inherited ones, or use `get_config_value` for what the engine resolves (which runs `%` commands and draws random values).

**Never run `Clock.Pause core`:** the bridge runs on that clock, so you lose the game until it's restarted or resumed some other way. To watch something closely, use `Clock.SetModifier core multiply 0.01`, then `Clock.SetModifier core multiply 0` to go back to normal: 0 disables the modifier, it doesn't stop time. `Physics.EnableSimulation false` stops only physics.

## Recipes

**An object doesn't show up.** `list_objects` with its name.
- Not there: `create_object`, and read the logs. A missing section or parent creation is the usual cause.
- There: check `enabled`, its position and z against the camera, then `Graphic`, `Texture`, `Alpha`, `Scale` and `Group`. `Resource.Locate Texture <file>` returns nothing when a file isn't in the `[Resource]` paths.

**Two objects don't collide.** Follow `Body` and `PartList` on both sides, then check `Type`, both `SelfFlags`/`CheckMask` pairs, `Dynamic` and `Solid`.

**See collisions without changing the game.** Attach a trigger that logs, then use `get_logs`:

```
Config.SetValue Probe Collide "Log hit"
Object.AddTrigger <guid> Probe
```

`Collide:Wall` instead of `Collide` only reacts to objects named `Wall`. Other events include `Separate`, `Create`, `Delete` and `Anim::<name>`.

**Check a change by playing.** Get input names from `list_inputs`, then:

```json
[{"do": "press", "input": "MoveRight"},
 {"do": "wait", "ms": 500},
 {"do": "release", "input": "MoveRight"},
 {"do": "expect_objects", "name": "Explosion", "timeout_ms": 2000},
 {"do": "expect_logs", "not_contains": "Failed to"}]
```

Then `take_screenshot`: only a picture shows that it looks right. Scenarios run in real time, so prefer `timeout_ms` to fixed waits, and don't check exact positions of moving objects.

**Finishing up.** Changes made to the running game stay there. Undo your experiments or tell the user to restart, and list what you wrote to the files.
