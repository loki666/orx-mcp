"""Tests for the offline config tools. No game needed. Run: python test/config_test.py

The expected values were checked against orx's own loader."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))
import orx_config  # noqa: E402


class ConfigTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())
        return path

    def load(self, text, **others):
        for name, content in others.items():
            self.write(f"{name}.ini", content)
        return orx_config.Config(self.write("game.ini", text))

    def values(self, config, section):
        return {key: setting.value for key, setting in config.sections[section].keys.items()}

    def problems(self, config):
        return [f"{severity} {site}: {text}" for severity, site, text in orx_config.validate(config)[0]]

    # --- Loader ---

    def test_values(self):
        config = self.load(
            '[A]\nList = a  b # c\t# d ; comment\nMulti = 1 # 2 #\n ; note\n\n  3\nTrailing = a#b##\nEmpty =\nNone = ;x\n'
            'Block = "one ; ""two""\n three" ignored\nQuote = ""q"\nNot a list = "a # b"\n'
        )
        self.assertEqual(
            self.values(config, "A"),
            {
                "List": "a  b#c#d", "Multi": "1#2#3", "Trailing": "a#b#", "Empty": "", "None": "",
                "Block": 'one ; "two"\n three', "Quote": '"q"', "Not a list": "a # b",
            },
        )  # fmt: skip
        self.assertEqual(config.sections["A"].keys["Not a list"].items, ["a # b"])

    def test_parents(self):
        config = self.load("[C@B@A]\n[C@]\nX=1\n[D@@]\n[E]\n[Config]\nDefaultParent = Base\n[Base]\nY=2\n")
        self.assertEqual(config.ancestry("C"), ["C", "B", "A", "Base"])  # [C@] changes nothing
        self.assertEqual(config.ancestry("D"), ["D"])
        self.assertEqual(config.resolve("E", "Y").value, "2")

    def test_append_copies_the_inherited_value(self):
        config = self.load("[A]\nX = 1\n[B@A]\nX += 2 # 3\n[A]\nX = 9\n")
        self.assertEqual(self.values(config, "B"), {"X": "1#2#3"})
        self.assertEqual([site.line for site in config.sections["B"].keys["X"].sites], [2, 4])

    def test_clear(self):
        config = self.load("[A]\nX=1\nY=1\n![A]\nX=2\n")
        self.assertEqual(self.values(config, "A"), {"X": "2"})

    def test_lines_that_orx_skips(self):
        config = self.load("[A]\njunk\nLost = 1\nKept = 1\n% Log hi\nLost2 = 1\nKept2 = 1\n% Log hi ; safe\nKept3 = 1\n")
        self.assertEqual(list(self.values(config, "A")), ["Kept", "Kept2", "Kept3"])
        problems = "\n".join(self.problems(config))
        self.assertIn("game.ini:2: No = in this line", problems)
        self.assertIn("Lost = 1", problems)
        self.assertIn("Lost2 = 1", problems)
        self.assertEqual(sum("command not run" in note for note in config.notes), 2)

    def test_crlf_and_bom(self):
        config = self.load("\ufeff[A]\r\nX = 1 #\r\n 2\r\nY = 3\r\n")
        self.assertEqual(self.values(config, "A"), {"X": "1#2", "Y": "3"})

    def test_includes(self):
        config = self.load(
            "[A]\nX=1\n@other.ini@\nY=1\n@release?never.ini@\n@debug?extra.ini@\n@Foo.Bar?unknown.ini@\n@gone.ini@\n",
            other="[B]\nX=2\n[A]\nX=3\n", extra="Z=1\n@game.ini@\n",
        )  # fmt: skip
        self.assertEqual(self.values(config, "A"), {"X": "3", "Y": "1", "Z": "1"})
        self.assertEqual(config.files, ["game.ini", "other.ini", "extra.ini"])
        self.assertTrue(any("unknown.ini not read" in note for note in config.notes))
        problems = "\n".join(self.problems(config))
        self.assertIn("game.ini:8: Included file not found: gone.ini", problems)
        self.assertIn("extra.ini:2: game.ini ends up including itself", problems)
        self.assertNotIn("never.ini", problems)

    def test_other_encodings_give_text_that_can_be_sent(self):
        path = self.root / "latin.ini"
        path.write_bytes("[A]\nX = é\n".encode("latin-1"))
        self.values(orx_config.Config(path), "A")["X"].encode("utf-8")

    def test_no_such_file(self):
        with self.assertRaisesRegex(orx_config.ConfigError, "No such config file"):
            orx_config.Config(self.root / "nope.ini")

    # --- Explain ---

    def test_explain_value(self):
        config = self.load(
            "[Base]\nSpeed = 1\n[Enemy@Base]\nSpeed = 2\n@more.ini@\n[Boss@Enemy]\n[Copy]\nSpeed = @Boss\nName = @\n",
            more="[Enemy]\nSpeed = 5 ~ 9\n",
        )
        out = orx_config.explain_value(config, "Boss", "Speed")
        self.assertEqual(out["value"], "5 ~ 9")
        self.assertEqual(out["dynamic"], ["random number"])
        self.assertEqual(out["found"], [{"section": "Enemy", "key": "Speed", "value": "5 ~ 9", "set_at": "more.ini:2"}])
        self.assertEqual([item["set_at"] for item in out["overridden"]], ["game.ini:4", "game.ini:2"])
        self.assertEqual([step["section"] for step in orx_config.explain_value(config, "Copy", "Speed")["found"]], ["Copy", "Enemy"])
        self.assertEqual(orx_config.explain_value(config, "Copy", "Name")["value"], "Copy")
        self.assertIn("did you mean Speed?", orx_config.explain_value(config, "Boss", "Sped")["error"])
        with self.assertRaisesRegex(orx_config.ConfigError, "did you mean Enemy"):
            orx_config.explain_value(config, "Enemi", "Speed")

    def test_explain_section(self):
        config = self.load("[Base]\nA = 1\nB = 1\n[Child@Base]\nB = 2\nC = @Base.A\nD = @Gone.X\n")
        out = orx_config.explain_section(config, "Child")
        self.assertEqual(out["parents"], ["Base"])
        self.assertEqual(out["keys"]["A"], {"value": "1", "set_at": "game.ini:2", "inherited_from": "Base"})
        self.assertEqual(out["keys"]["B"], {"value": "2", "set_at": "game.ini:5"})
        self.assertEqual(out["keys"]["C"]["resolves_to"], "1")
        self.assertIn("nothing", out["keys"]["D"]["resolves_to"])

    def test_token_is_hidden(self):
        config = self.load("[MCPBridge]\nToken = old\nToken = secret\n[A]\nX = @MCPBridge.Token\n")
        shown = [
            orx_config.explain_value(config, "MCPBridge", "Token"),
            orx_config.explain_value(config, "A", "X"),
            orx_config.explain_section(config, "MCPBridge"),
            orx_config.explain_section(config, "A"),
            orx_config.diff_section(config, "MCPBridge", {"parent": None, "keys": {"Token": "other secret"}}),
        ]
        self.assertNotIn("secret", str(shown))
        self.assertNotIn("old", str(shown))

    # --- Validate ---

    def test_validate(self):
        self.write("data/img/ball.png", "")
        self.write("data/img/dir.png", "")
        config = self.load(
            "[Resource]\nTexture = data/img\n[Scene]\nChildList = Ball # Wal # % Get X Y # $Loc # Made\n[Wall@Missing]\n"
            "graphic = @\n[Ball]\nGraphic = @\nTexture = ball.png # bal.png # pixel\nSpeed = @Nope.Speed\nText = @\nFont = default\n"
            "[Made]\nTexture = target\n[View]\nCamera = @\nTextureList = target\n[Loop@Loop2]\n[Loop2@Loop]\n"
        )
        problems = self.problems(config)
        self.assertEqual(
            sorted(problem.split(": ", 1)[1] for problem in problems),
            sorted([
                "[Loop] ends up being its own parent: Loop > Loop2 > Loop",
                "[Loop2] ends up being its own parent: Loop2 > Loop > Loop2",
                "[Ball] Speed = @Nope.Speed leads nowhere: [Nope] has no Speed",
                "[Scene] ChildList: no section [Wal] (did you mean Wall?)",
                "[Wall] has a parent that isn't defined: [Missing]",
                "[Wall] graphic: keys are case-sensitive, the engine reads Graphic",
                "[Ball] Texture: file not found: bal.png (did you mean ball.png?)",
            ]),
        )  # fmt: skip
        self.assertTrue(problems[0].startswith("error"))

    def test_replaced_in_same_file(self):
        config = self.load("[A]\nX=1\n[B]\nX=1\n[A]\nX=2\n")
        self.assertEqual(self.problems(config), ["warning game.ini:6: [A] X replaces the value set in the same file, line 2"])

    def test_resources_from_the_usual_project_layout(self):
        self.write("bin/readme.txt", "")
        self.write("data/texture/ball.png", "")
        path = self.write("data/config/game.ini", "[Resource]\nTexture = ../data/texture\n[Ball]\nTexture = ball.png\n")
        self.assertEqual(self.problems(orx_config.Config(path)), [])

    def test_remote_resources_are_not_reported(self):
        config = self.load("[Resource]\nTexture = http://localhost/x\n[Ball]\nTexture = ball.png\n")
        problems, notes = orx_config.validate(config)
        self.assertEqual(problems, [])
        self.assertTrue(any("Texture files are not checked" in note for note in notes))

    # --- Diff ---

    def test_diff(self):
        config = self.load("[A@B]\nX = 1 # 2\nY = 1\nZ = 1\n")
        section = {"parent": "B", "keys": {"X": ["1", "2"], "Y": "1", "Z": "1"}}
        self.assertEqual(orx_config.diff_section(config, "A", section), {})
        section = {"parent": None, "keys": {"X": ["1", "3"], "Y": "1", "New": "5"}}
        self.assertEqual(
            orx_config.diff_section(config, "A", section),
            {
                "parent": {"files": "B", "game": None},
                "keys": {
                    "X": {"files": "1#2", "set_at": "game.ini:2", "game": "1#3"},
                    "Z": {"files": "1", "set_at": "game.ini:4", "game": None},
                    "New": {"files": None, "game": "5"},
                },
            },
        )

    def test_diff_ignores_what_orx_writes_by_itself(self):
        config = self.load("[Display]\nScreenWidth = 160\nTitle = a\n")
        live = {"parent": None, "keys": {"ScreenWidth": "160.000000", "Title": "b", "Monitor": "1"}}
        self.assertEqual(list(orx_config.diff_section(config, "Display", live)["keys"]), ["Title"])


if __name__ == "__main__":
    unittest.main()
