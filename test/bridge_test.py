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
