"""
Reads orx config files (.ini) without running a game: where each value comes from, and what is broken.

The parser follows orx's own loader (orxConfig_ProcessBuffer), quirks included, so that values match
what the engine holds. Commands are never run: neither the ones in values nor load-time ones.
"""

from __future__ import annotations

import bisect
import difflib
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

SPACES = " \t"
EOL = "\r\n"
BUILTIN_SECTIONS = {"System", "Color", "Resource"}  # orx fills them by itself


class ConfigError(Exception):
    pass


@dataclass
class Site:
    file: str
    line: int
    append: bool = False

    def __str__(self) -> str:
        return f"{self.file}:{self.line}"


@dataclass
class Setting:
    value: str  # literal, spaces around list separators removed like orx does
    block: bool
    sites: list[Site]  # several when items were appended with +=
    replaced: "Setting | None" = None  # what this section had before

    @property
    def is_self(self) -> bool:
        return not self.block and self.value == "@"

    @property
    def target(self) -> str | None:
        """What follows @ in '@Section', '@Section.Key' and '@.Key'."""
        if not self.block and len(self.value) > 1 and self.value[0] == "@" and self.value[1] != "@":
            return self.value[1:]
        return None

    @property
    def items(self) -> list[str]:
        if self.block or self.value.startswith("@"):
            return [self.value]
        return self.value.split("#")


@dataclass
class Section:
    name: str
    parent: str | None = None  # None: the default parent applies; "": explicitly no parent at all
    parent_site: Site | None = None
    sites: list[Site] = field(default_factory=list)  # empty: only ever named as a parent
    keys: dict[str, Setting] = field(default_factory=dict)


def _normalize(value: str) -> str:
    return re.sub(r"[ \t]*#[ \t]*", "#", value).rstrip(SPACES)


def _platform() -> str:
    return {"win32": "windows", "darwin": "mac"}.get(sys.platform, "linux")


class Config:
    """The content of an .ini file and of everything it includes."""

    def __init__(self, main: str | os.PathLike[str], game_dir: str | None = None, build: str = "debug") -> None:
        self.main = Path(main).expanduser().resolve()
        if not self.main.is_file():
            raise ConfigError(f"No such config file: {self.main}")
        self.sections: dict[str, Section] = {}
        self.files: list[str] = []
        self.problems: list[tuple[str, Site, str]] = []  # (severity, site, message)
        self.notes: list[str] = []  # what couldn't be evaluated here
        self._system = {"Build": build, "Platform": _platform()}
        self._stack: list[Path] = []
        # orx looks for files from the game's working directory: usually bin/, next to data/config/
        parent = self.main.parent
        self.bases = (
            [Path(game_dir).expanduser().resolve()]
            if game_dir
            else [parent, *(Path(os.path.normpath(parent / up / "bin")) for up in ("..", "../.."))]
        )
        debug_file = parent / f"{self.main.stem}d{self.main.suffix}"
        if build == "debug" and debug_file.is_file():
            self.notes.append(f"A debug build loads {debug_file.name} instead: check that file to include its overrides")
        self._load(self.main, None)

    # --- Loading ---

    def name_of(self, path: Path) -> str:
        try:
            return os.path.relpath(path, self.main.parent)
        except ValueError:  # another drive, on Windows
            return str(path)

    def _find_include(self, name: str) -> Path | None:
        candidates = [self.main.parent / name, *self.candidates("Config", name)]
        return next((path.resolve() for path in candidates if path.is_file()), None)

    def candidates(self, group: str, name: str) -> list[Path]:
        """Where orx looks for a file: in the storages of its [Resource] group, then in the working directory."""
        storages = [item for item in self.resolve("Resource", group).items if item] + ["."]
        return [base / storage / name for storage in storages for base in self.bases]

    def _load(self, path: Path, section: Section | None) -> None:
        self._stack.append(path)
        shown = self.name_of(path)
        if shown not in self.files:
            self.files.append(shown)
        data = path.read_bytes()
        if data.startswith(b"OECF"):
            self.notes.append(f"{shown} is encrypted, it wasn't read")
        elif data.startswith((b"\xff\xfe", b"\xfe\xff")):
            self.problems.append(("error", Site(shown, 1), "orx only reads ASCII and UTF-8, not UTF-16"))
        else:
            self._parse(data.decode("utf-8-sig", "replace") + "\n", shown, section)
        self._stack.pop()

    def _parse(self, text: str, file: str, section: Section | None) -> None:
        starts = [0] + [match.end() for match in re.finditer("\n", text)]
        size = len(text)

        def site(pos: int, append: bool = False) -> Site:
            return Site(file, bisect.bisect_right(starts, pos), append)

        def problem(severity: str, pos: int, message: str) -> None:
            self.problems.append((severity, site(pos), message))

        def find(chars: str, pos: int) -> int:
            while pos < size and text[pos] not in chars:
                pos += 1
            return pos

        pos = 0
        while True:
            while pos < size and text[pos] in SPACES + EOL:
                pos += 1
            if pos >= size:
                return
            start, char = pos, text[pos]

            if char == ";":
                pos = find(EOL, pos)
                continue
            if char == "%":
                end = find(EOL + ";", pos)
                self.notes.append(f"{site(start)}: load-time command not run: {text[start:end].strip()}")
                if text[end] == ";":
                    pos = find(EOL, end)
                    continue
                # Without a comment to end the command, orx loses the line break, and the next line with it
                pos = find(EOL, end + 1)
                lost = text[end + 1 : pos].strip()
                if lost and not lost.startswith(";"):
                    problem("error", start, f"orx skips the line that follows a load-time command: {lost[:60]} (leave a blank line)")
                continue
            if char == "@":
                end = find("@" + EOL, pos + 1)
                if end >= size or text[end] != "@":
                    problem("error", start, "Include without its closing @, ignored by orx")
                    pos = end
                    continue
                self._include(text[start + 1 : end], site(start), section)
                pos = find(EOL, end)
                continue

            clear = False
            if char == "!":
                bracket = pos + 1
                while bracket < size and text[bracket] in SPACES:
                    bracket += 1
                if bracket < size and text[bracket] == "[":
                    clear, pos, char = True, bracket, "["
            if char == "[":
                end = find("]" + EOL, pos)
                if end >= size or text[end] != "]":
                    problem("error", start, "Section without its closing ], ignored by orx")
                    pos = end
                    continue
                name = text[pos + 1 : end]
                if clear:
                    self._clear(name.split("@", 1)[0])
                section = self._select(name, site(start)) or section
                pos = find(EOL, end)
                continue

            # Key = value
            equal = find("=" + EOL, pos)
            if equal >= size or text[equal] != "=":
                # orx's loader then resumes in the middle of nowhere, and skips the following line
                skipped = equal + 1
                message = f"No = in this line, ignored by orx: {text[start:equal].strip()[:60]}"
                if skipped < size and text[skipped] not in EOL + ";":
                    pos = find(EOL + ";", skipped)
                    message += f". It skips the next line too: {text[skipped:pos].strip()[:60]}"
                    pos = find(EOL, pos)
                else:
                    pos = find(EOL, skipped)
                problem("error", start, message)
                continue
            append = text[equal - 1] == "+" and equal > start
            key = text[start : equal - 1 if append else equal].rstrip(SPACES)
            pos = equal + 1
            while pos < size and text[pos] in SPACES:
                pos += 1

            block = False
            if text.startswith('"', pos):
                pos += 1
                block = not text.startswith('"', pos) or text.startswith('""', pos)
            if block:
                if append:
                    problem("error", start, f"{key}: += doesn't work with a block value, orx replaces the value")
                    append = False
                end = pos
                while end < size and (text[end] != '"' or text.startswith('""', end)):
                    end += 2 if text[end] == '"' else 1
                if end >= size:
                    problem("error", start, f'{key}: the closing " is missing, the rest of the file is lost')
                    return
                value = text[pos:end].replace('""', '"')
                pos = find(EOL, end)
            else:
                value = ""
                while True:
                    end = find(EOL + ";", pos)
                    value = (value + text[pos:end]).rstrip(SPACES)
                    pos = find(EOL, end)
                    if value.endswith("##"):
                        value = value[:-1]
                    elif value.endswith("#"):  # the list goes on with the next line
                        pos += 1
                        if pos >= size:
                            problem("error", start, f"{key}: the file ends in the middle of this list, orx drops it")
                            return
                        value += " "
                        continue
                    break
                value = _normalize(value)

            if not key:
                problem("error", start, "Value without a key")
            elif section is None:
                problem("error", start, f"{key} is set before any [Section]")
            else:
                self._set(section, key, value, block, site(start, append))

    def _include(self, text: str, site: Site, section: Section | None) -> None:
        condition, mark, name = text.rpartition("?")
        if mark:
            wanted = self._condition(condition.strip())
            if wanted is None:
                self.notes.append(f"{site}: {name} not read, as its condition can't be evaluated here: {condition.strip()}")
            if not wanted:
                return
        path = self._find_include(name)
        if path is None:
            message = f"Included file not found: {name}"
            if (self._stack[-1].parent / name).is_file():
                message += ". Includes aren't relative to the file they are in, but to the [Resource] Config folders"
            self.problems.append(("warning", site, message))
        elif path in self._stack:
            self.problems.append(("error", site, f"{name} ends up including itself"))
        else:
            self._load(path, section)

    def _condition(self, text: str) -> bool | None:
        """Whether an include condition holds, None when only the game can tell."""
        if text in ("Bits", "Build", "Compiler", "Endianness", "Platform", "Processor"):
            return True
        known = {"debug", "profile", "release", "windows", "linux", "mac", "android", "ios", "web"}
        if text.lower() in known:
            return text.lower() in self._system.values()
        match = re.fullmatch(r"(?:Config\.GetValue|Get)\s+(\S+)\s+(\S+)", text, re.IGNORECASE)
        if match:
            result = self.resolve(match[1], match[2])
            if result.setting is None:
                return False
            if not result.dynamic:
                return result.value.lower() not in ("", "false")
        return None

    def _select(self, name: str, site: Site | None) -> Section | None:
        """Selects a section like orx does: 'Name', 'Name@Parent' or 'Name@@'. Creates what's missing."""
        parent: str | None = None
        if "@" in name:
            index = name.index("@")
            name, rest = name[:index], name[index + 1 :]
            name = name[0] + name[1:].rstrip(" ") if name else name
            if rest.startswith("@"):
                parent = ""
            elif rest.lstrip(" "):
                parent_section = self._select(rest.lstrip(" "), None)
                parent = parent_section.name if parent_section else None
        if not name:
            if site:
                self.problems.append(("error", site, "Section without a name, ignored by orx"))
            return None
        section = self.sections.setdefault(name, Section(name))
        if parent is not None:
            section.parent, section.parent_site = parent, site
        if site:
            section.sites.append(site)
        return section

    def _clear(self, name: str) -> None:
        section = self.sections.get(name)
        if section is None:
            return
        section.keys.clear()
        section.sites.clear()
        # A section that is the parent of another one is emptied, but not deleted
        if not any(other.parent == name for other in self.sections.values()):
            del self.sections[name]

    def _set(self, section: Section, key: str, value: str, block: bool, site: Site) -> None:
        current = section.keys.get(key)
        if site.append:
            base = current or self._inherited(section, key)
            if base is None:
                section.keys[key] = Setting(value, False, [site])
            elif base.block or base.is_self or base.target:
                self.problems.append(
                    ("error", site, f"{key} += does nothing: the existing value ({base.sites[-1]}) is a block or starts with @")
                )
            else:
                section.keys[key] = Setting(f"{base.value}#{value}", False, [*base.sites, site], base.replaced)
            return
        if current and current.sites[-1].file == site.file and current.value != value:
            self.problems.append(
                ("warning", site, f"[{section.name}] {key} replaces the value set in the same file, line {current.sites[-1].line}")
            )
        section.keys[key] = Setting(value, block, [site], current)

    def _inherited(self, section: Section, key: str) -> Setting | None:
        seen = {section.name}
        while section.parent and section.parent not in seen:
            seen.add(section.parent)
            section = self.sections[section.parent]
            if key in section.keys:
                return section.keys[key]
        return None

    # --- Queries ---

    @property
    def default_parent(self) -> str | None:
        setting = self.sections["Config"].keys.get("DefaultParent") if "Config" in self.sections else None
        return setting.value if setting and setting.value in self.sections else None

    def parent_of(self, section: Section) -> str | None:
        if section.parent is not None:
            return section.parent or None
        default = self.default_parent
        return default if default != section.name else None

    def ancestry(self, name: str) -> list[str]:
        """The section, its parent, and so on. A repeated last name means a loop."""
        chain = [name]
        while chain[-1] in self.sections:
            parent = self.parent_of(self.sections[chain[-1]])
            if parent is None:
                break
            chain.append(parent)
            if parent in chain[:-1]:
                break
        return chain

    def defined(self, name: str) -> bool:
        """Whether a section exists, other than by being named as a parent."""
        section = self.sections.get(name)
        return name in BUILTIN_SECTIONS or (section is not None and bool(section.sites or section.parent is not None))

    def resolve(self, name: str, key: str) -> "Resolved":
        """Finds a value like orx does: through parents, and through values such as @Section.Key."""
        steps: list[tuple[str, str, Setting]] = []
        asked: set[tuple[str, str]] = set()
        section, wanted = name, key
        while (section, wanted) not in asked:
            asked.add((section, wanted))
            owner = next(
                (item for item in self.ancestry(section) if item in self.sections and wanted in self.sections[item].keys), None
            )
            if owner is None:
                return Resolved(name, None, steps, f"[{section}] has no {wanted}")
            setting = self.sections[owner].keys[wanted]
            steps.append((owner, wanted, setting))
            if setting.target is None:
                return Resolved(name, setting, steps)
            head, dot, tail = setting.target.partition(".")
            if dot:
                section, wanted = head or name, tail
            else:
                section = head
        return Resolved(name, None, steps, "endless loop of @ values")


@dataclass
class Resolved:
    asked: str
    setting: Setting | None
    steps: list[tuple[str, str, Setting]]
    error: str = ""

    @property
    def value(self) -> str:
        if self.setting is None:
            return ""
        return self.asked if self.setting.is_self else self.setting.value

    @property
    def shown(self) -> str:
        return _shown(*self.steps[-1][:2], self.value) if self.steps else ""

    @property
    def items(self) -> list[str]:
        if self.setting is None:
            return []
        return [self.asked] if self.setting.is_self else self.setting.items

    @property
    def dynamic(self) -> list[str]:
        """Why the engine may give another value than the literal one."""
        if self.setting is None or self.setting.block and not self.value.startswith("%"):
            return []
        reasons = []
        if any(re.match(r"%(?!%)", item) for item in self.items):
            reasons.append("runs a command each time it's read")
        if re.search(r"(?<!~)~(?!~)", self.value) and not self.value.startswith("%"):
            reasons.append("random number")
        return reasons


# --- Explain ---


def _shown(section: str, key: str, value: str) -> str:
    return "(hidden)" if (section, key) == ("MCPBridge", "Token") else value


def _set_at(setting: Setting) -> str:
    return ", ".join(str(site) for site in setting.sites)


def _suggest(name: str, names: Iterable[str]) -> str:
    close = difflib.get_close_matches(name, list(names), 1, 0.75)
    return f" (did you mean {close[0]}?)" if close else ""


def _require(config: Config, section: str) -> None:
    if section not in config.sections:
        raise ConfigError(f"No section [{section}] in these files{_suggest(section, config.sections)}")


def explain_section(config: Config, section: str) -> dict[str, Any]:
    """All the keys a section ends up with, its own and the inherited ones."""
    _require(config, section)
    chain = config.ancestry(section)
    keys: dict[str, Any] = {}
    for owner in dict.fromkeys(chain):
        for key, setting in config.sections[owner].keys.items() if owner in config.sections else ():
            if key in keys:
                continue
            keys[key] = {"value": _shown(owner, key, setting.value), "set_at": _set_at(setting)}
            if owner != section:
                keys[key]["inherited_from"] = owner
            if setting.target is not None:
                resolved = config.resolve(section, key)
                keys[key]["resolves_to"] = resolved.shown if resolved.setting else f"nothing: {resolved.error}"
    return {
        "section": section,
        "parents": chain[1:],
        "defined_at": [str(site) for site in config.sections[section].sites],
        "keys": keys,
    }


def explain_value(config: Config, section: str, key: str) -> dict[str, Any]:
    """The value of a key, how orx gets to it, and the values that lost."""
    _require(config, section)
    resolved = config.resolve(section, key)
    out: dict[str, Any] = {"section": section, "key": key}
    if resolved.setting is None:
        names = [name for owner in config.ancestry(section) if owner in config.sections for name in config.sections[owner].keys]
        out["error"] = resolved.error + ("" if resolved.steps else _suggest(key, names))
    else:
        out["value"] = resolved.shown
    if resolved.dynamic:
        out["dynamic"] = resolved.dynamic
    out["found"] = [
        {"section": owner, "key": name, "value": _shown(owner, name, setting.value), "set_at": _set_at(setting)}
        for owner, name, setting in resolved.steps
    ]
    overridden = []
    if resolved.steps:
        first = resolved.steps[0][0]
        chain = list(dict.fromkeys(config.ancestry(section)))
        for owner in chain[chain.index(first) :]:
            setting = config.sections[owner].keys.get(key) if owner in config.sections else None
            if setting and owner == first:
                setting = setting.replaced
            while setting:
                overridden.append({"section": owner, "value": _shown(owner, key, setting.value), "set_at": _set_at(setting)})
                setting = setting.replaced
    if overridden:
        out["overridden"] = overridden
    out["parents"] = config.ancestry(section)[1:]
    return out


# --- Validate ---

# Keys whose value names other sections
REFERENCES = {
    "AnimationSet", "Body", "Camera", "ChildJointList", "ChildList", "Clock", "FXList", "Font",
    "Graphic", "ParentCamera", "PartList", "Shader", "ShaderList", "SlotList", "SoundList", "Spawner", "Text",
    "TrackList", "TriggerList", "ViewportList",
}  # fmt: skip
# Keys whose value names a file, with its [Resource] group
ASSETS = {"Texture": "Texture", "Sound": "Sound", "Music": "Sound", "Typeface": "Font"}
# Values that aren't sections or files
SPECIAL = {
    "Font": ("default",),
    "Texture": ("pixel", "transparent", "screen"),
    "Sound": ("empty", "white", "pink", "brown", "sine", "square", "triangle", "sawtooth"),
}
SPECIAL["Music"] = SPECIAL["Sound"]
# Engine settings, where the same keys mean something else
SETTINGS = {
    "Clock", "Config", "Console", "Display", "Input", "Joystick", "Locale", "Main", "Mouse", "Param", "Physics", "Plugin", "Render",
    "Resource", "Screenshot", "SoundSystem", "System",
}  # fmt: skip
FX_SLOTS = 8


def _fixed(items: list[str]) -> list[str]:
    """The items that can be checked: not empty, computed, random or localized."""
    return [item for item in items if item and item[0] not in "%$" and "~" not in item]


def _special(key: str, item: str) -> bool:
    if ":" in item[2:]:  # what the engine or a plugin makes, e.g. orx:texture:logo, and explicit storages
        return True
    names = SPECIAL.get(key, ())
    return item.lower().startswith(names) if key in ("Sound", "Music") else item.lower() in names


def _find_asset(config: Config, group: str, name: str) -> tuple[bool, str]:
    candidates = config.candidates(group, name)
    if any(path.is_file() for path in candidates):
        return True, ""
    for path in candidates:
        if path.parent.is_dir():
            hint = _suggest(path.name, os.listdir(path.parent))
            if hint:
                return False, hint
    return False, ""


def validate(config: Config) -> tuple[list[tuple[str, Site | None, str]], list[str]]:
    """What looks broken, and notes on what couldn't be checked."""
    problems: list[tuple[str, Site | None, str]] = list(config.problems)
    notes = list(config.notes)
    defined = [name for name in config.sections if config.defined(name)]
    known = {key.lower(): key for key in (*REFERENCES, *ASSETS)}

    # Some storages can't be read from here: not finding a file proves nothing then
    remote = {}
    for group in sorted(set(ASSETS.values())):
        storages = config.resolve("Resource", group).items
        remote[group] = [item for item in storages if ":" in item[2:] or item.startswith("%")]
        if remote[group]:
            notes.append(f"{group} files are not checked, as they may come from {', '.join(remote[group])}")

    # Viewports render to textures that exist only in the game
    viewports = {item for item in config.resolve("Main", "ViewportList").items}
    viewports |= {name for name, section in config.sections.items() if "Camera" in section.keys}
    rendered = {
        item for name in viewports for key in ("Texture", "TextureList") for item in config.resolve(name, key).items
    }

    for name, section in config.sections.items():
        chain = config.ancestry(name)
        if len(chain) != len(set(chain)):
            problems.append(("error", section.parent_site, f"[{name}] ends up being its own parent: {' > '.join(chain)}"))
            continue
        if section.parent and not config.defined(section.parent):
            hint = _suggest(section.parent, (other for other in defined if other != name))
            problems.append(("warning", section.parent_site, f"[{name}] has a parent that isn't defined: [{section.parent}]{hint}"))

        for key, setting in section.keys.items():
            site = setting.sites[-1]
            resolved = config.resolve(name, key)
            where = f"[{name}] {key}"
            if resolved.setting is None:
                problems.append(("error", site, f"{where} = {setting.value} leads nowhere: {resolved.error}"))
                continue
            if name in SETTINGS and (name, key) != ("Main", "ViewportList"):
                continue
            if key not in REFERENCES and key not in ASSETS:
                proper = known.get(key.lower())
                if proper and "ParamList" not in section.keys:  # shaders have parameters of any name
                    problems.append(("warning", site, f"{where}: keys are case-sensitive, the engine reads {proper}"))
                continue
            if resolved.setting.is_self:
                continue
            for item in _fixed(resolved.items):
                if _special(key, item):
                    continue
                if key in REFERENCES:
                    if item not in config.sections and item not in BUILTIN_SECTIONS:
                        problems.append(("warning", site, f"{where}: no section [{item}]{_suggest(item, defined)}"))
                elif name not in viewports and not (key == "Texture" and item in rendered) and not remote[ASSETS[key]]:
                    found, hint = _find_asset(config, ASSETS[key], item)
                    if not found:
                        problems.append(("warning", site, f"{where}: file not found: {item}{hint}"))
            if key == "SlotList" and len(resolved.items) > FX_SLOTS:
                problems.append(("warning", site, f"{where}: an FX has at most {FX_SLOTS} slots, this one lists {len(resolved.items)}"))

    order = {name: index for index, name in enumerate(config.files)}
    problems.sort(key=lambda item: (item[0] != "error", order.get(item[1].file, 0) if item[1] else -1, item[1].line if item[1] else 0))
    return problems, notes


# --- Diff ---


def _same(text: str, other: str | None) -> bool:
    if other is None:
        return False
    if text.encode("utf-8", "replace") == other.encode("utf-8", "replace"):
        return True
    try:  # orx writes some settings back in its own way: 160 becomes 160.000000
        return float(text) == float(other)
    except ValueError:
        return False


def from_engine(section: str) -> bool:
    """Sections that orx creates or completes by itself."""
    return section in SETTINGS or section in BUILTIN_SECTIONS or section.startswith("orx:")


def diff_section(config: Config, name: str, live: dict[str, Any]) -> dict[str, Any]:
    """Compares a section with the RAWKEYS reply of the running game. Empty when they match."""
    section = config.sections[name]
    out: dict[str, Any] = {}
    if section.parent != live["parent"]:
        out["parent"] = {"files": section.parent, "game": live["parent"]}
    running = {key: "#".join(value) if isinstance(value, list) else value for key, value in live["keys"].items()}
    keys = {}
    for key in dict.fromkeys([*section.keys, *running]):
        setting = section.keys.get(key)
        if setting is None:
            if from_engine(name):
                continue
            keys[key] = {"files": None, "game": _shown(name, key, running[key])}
        elif not _same(setting.value, running.get(key)):
            game = running.get(key)
            keys[key] = {
                "files": _shown(name, key, setting.value),
                "set_at": _set_at(setting),
                "game": None if game is None else _shown(name, key, game),
            }
    if keys:
        out["keys"] = keys
    return out
