"""Tests for the plugin, against a running game (any game will do).

Start a game with the bridge loaded and no token, then: python test/bridge_test.py [port]
"""
import json
import socket
import sys
import unittest

PORT = int(sys.argv.pop(1)) if len(sys.argv) > 1 and sys.argv[1].isdigit() else 4747


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.connect()

    def tearDown(self):
        self.sock.close()
        self.file.close()

    def connect(self):
        self.sock = socket.create_connection(("127.0.0.1", PORT), timeout=5)
        self.file = self.sock.makefile("r")

    def ask(self, line):
        self.sock.sendall(line.encode() + b"\n")
        return json.loads(self.file.readline())

    def set(self, key, value):
        self.assertTrue(self.ask(f'EVAL Config.SetValue BridgeTest {key} "{value}"')["ok"])

    def use_input_set(self):
        """Selects an input set of our own, with one input, and goes back to the game's afterwards."""
        original = self.ask("INPUTS")["set"]
        self.ask("EVAL Input.SelectSet BridgeTestSet")
        self.ask("EVAL Input.SetValue BridgeTestGo 0")

        def restore():
            self.connect()
            self.ask(f'EVAL Input.SelectSet "{original}"')
            self.sock.close()
            self.file.close()

        self.addCleanup(restore)

    def go(self):
        for _ in range(3):  # let a few frames pass, each reply takes one
            inputs = self.ask("INPUTS")["inputs"]
        return next(item for item in inputs if item["name"] == "BridgeTestGo")

    def test_press_and_release(self):
        self.use_input_set()
        self.assertTrue(self.ask("INPUT BridgeTestGo 1")["ok"])
        self.assertEqual(self.go(), {"name": "BridgeTestGo", "bindings": [], "value": 1, "active": True, "held": True})
        self.assertTrue(self.ask("INPUT BridgeTestGo -0.5")["ok"])
        self.assertLess(self.go()["value"], -0.3)  # -0.5 minus the dead zone
        self.assertTrue(self.ask("INPUT BridgeTestGo reset")["ok"])
        self.assertEqual((self.go()["active"], self.go()["held"]), (False, False))
        self.assertFalse(self.ask("INPUT BridgeTestGo reset")["ok"])

    def test_bad_inputs_are_refused(self):
        self.use_input_set()
        for args in ("", "BridgeTestGo", "BridgeTestGo ", "BridgeTestGo fast", "BridgeTestGo 1x", "BridgeTestGo nan",
                     "BridgeTestGo inf", "BridgeTestNope 1", "bridgetestgo 1"):
            self.assertFalse(self.ask(f"INPUT {args}")["ok"], args)
        self.assertEqual([item["name"] for item in self.ask("INPUTS")["inputs"]], ["BridgeTestGo"])

    def test_disconnecting_releases_inputs(self):
        self.use_input_set()
        self.ask("INPUT BridgeTestGo 1")
        first = self.sock, self.file
        self.connect()
        self.assertTrue(self.go()["active"])
        self.assertIn("Another connection", self.ask("INPUT BridgeTestGo 1")["error"])
        for item in first:
            item.close()
        self.assertFalse(self.go()["active"])
        self.assertTrue(self.ask("INPUT BridgeTestGo 1")["ok"])

    def test_release_after_the_game_switched_sets(self):
        self.use_input_set()
        self.ask("INPUT BridgeTestGo 1")
        self.ask("EVAL Input.SelectSet BridgeTestOther")
        self.assertTrue(self.ask("INPUT BridgeTestGo reset")["ok"])
        self.assertEqual(self.ask("INPUTS")["set"], "BridgeTestOther")
        self.ask("EVAL Input.SelectSet BridgeTestSet")
        self.assertFalse(self.go()["active"])

    def test_rawkeys_evaluates_nothing(self):
        self.set("Ran", "no")
        self.set("Command", "%Config.SetValue BridgeTest Ran yes")
        self.set("Range", "1 ~ 5")
        keys = self.ask("RAWKEYS BridgeTest")["keys"]
        self.assertEqual(keys["Command"], "%Config.SetValue BridgeTest Ran yes")
        self.assertEqual(keys["Range"], "1 ~ 5")
        self.assertEqual(self.ask("RAWKEYS BridgeTest")["keys"]["Ran"], "no")

    def test_rawkeys_lists(self):
        self.set("List", "1")
        self.ask("EVAL Config.AppendValue BridgeTest List 2")
        self.ask("EVAL Config.AppendValue BridgeTest List 3")
        for _ in range(2):  # reading must leave the list intact
            self.assertEqual(self.ask("RAWKEYS BridgeTest")["keys"]["List"], ["1", "2", "3"])
        self.assertEqual(self.ask("KEYS BridgeTest")["keys"]["List"], ["1", "2", "3"])

    def test_refuses_to_unload_itself(self):
        padding = " " * 2000
        for command in ("Command.LoadPlugin", "Command.UnloadPlugin", "Plugin.Load", "plugin.unload",
                        "Plugin.Unload" + padding):
            reply = self.ask(f"EVAL {command} ./orxMCPBridge")
            self.assertIn("can't load/unload itself", reply.get("error", ""), command.strip())

    def test_survives_clients_vanishing_between_replies(self):
        """Without MSG_NOSIGNAL / SO_NOSIGPIPE, SIGPIPE kills the game here."""
        for _ in range(20):
            sock = socket.create_connection(("127.0.0.1", PORT), timeout=5)
            sock.sendall(b"COMMANDS\n" * 30)
            sock.recv(1)  # the game is now busy sending the other replies
            sock.shutdown(socket.SHUT_WR)
            sock.close()
        self.assertTrue(self.ask("PING")["ok"])


if __name__ == "__main__":
    unittest.main()
