"""Tests for the MCP server's bridge client, against a fake game. Run: python test/server_test.py"""
import asyncio
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path


class FakeGame:
    def __init__(self):
        self.objects, self.results, self.config = [], {}, {}
        self.received, self.delay, self.last_seq, self.clients = [], 0, 0, []
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            client, _ = self.listener.accept()
            self.clients.append(client)
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client):
        try:
            for line in client.makefile("r"):
                verb, _, args = line.strip().partition(" ")
                self.received.append(line.strip())
                time.sleep(self.delay)
                reply = {"ok": True, "result": "0x1", "cwd": "/", "lastSeq": self.last_seq}
                if verb == "LOGS":
                    reply["logs"] = [{"seq": i, "text": f"log{i}"} for i in range(int(args) + 1, self.last_seq + 1)]
                    if self.last_seq - int(args) > 3:  # the fake log only keeps 3 lines
                        reply["logs"] = reply["logs"][-3:]
                if verb == "OBJECTS":
                    reply["objects"] = [{"name": name} for name in self.objects]
                if verb == "SECTIONS":
                    reply["sections"] = list(self.config)
                if verb == "RAWKEYS":
                    reply.update(section=args, parent=None, keys=self.config[args])
                if args in self.results:
                    reply["result"] = self.results[args].pop(0)
                client.sendall((json.dumps(reply) + "\n").encode())
        except OSError:
            pass

    def drop_clients(self):
        for client in self.clients:
            client.shutdown(socket.SHUT_RDWR)
        self.clients.clear()
        time.sleep(0.1)


game = FakeGame()
os.environ.update(ORX_MCP_HOST="127.0.0.1", ORX_MCP_PORT=str(game.port), ORX_MCP_TIMEOUT="0.5", ORX_MCP_TOKEN="")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))
import orx_mcp_server as server  # noqa: E402
from pydantic import TypeAdapter, ValidationError  # noqa: E402


class ServerTest(unittest.TestCase):
    def setUp(self):
        server.bridge.close()
        server.bridge.last_log_seq = 0
        game.received.clear()
        game.delay, game.last_seq = 0, 0
        game.objects, game.results = [], {}

    def scenario(self, *steps):
        return server._run_scenario(TypeAdapter(list[server.Step]).validate_python(list(steps)))

    def test_diff_config(self):
        names = [f"S{i}" for i in range(70)]  # more than one batch
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "game.ini")
            path.write_text("".join(f"[{name}]\nX = 1\n" for name in names) + "[New]\nX = 1\n")
            game.config = {**{name: {"X": "1"} for name in names}, "S69": {"X": "2"}, "Runtime": {}, "orx:own": {}}
            out = server.diff_config(str(path))
        self.assertEqual(out["compared"], 70)
        self.assertEqual(out["differences"], {"S69": {"keys": {"X": {"files": "1", "set_at": "game.ini:140", "game": "2"}}}})
        self.assertEqual((out["only_in_files"], out["only_in_game"]), (["New"], ["Runtime"]))

    def test_timed_out_command_is_not_resent(self):
        game.delay = 0.8
        with self.assertRaisesRegex(server.BridgeError, "may or may not have run"):
            server.create_object("Bullet")
        time.sleep(0.5)
        self.assertEqual(game.received, ["EVAL Object.Create Bullet"])

    def test_command_after_game_restart_reconnects_and_runs_once(self):
        server.game_status()
        game.drop_clients()
        self.assertTrue(server.create_object("Bullet")["ok"])
        self.assertEqual(game.received, ["PING", "EVAL Object.Create Bullet"])

    def test_other_tools_do_not_consume_logs(self):
        game.last_seq = 2
        self.assertEqual(server.get_logs(), ["log1", "log2"])
        game.last_seq = 4
        server.game_status()
        server.run_command("Bogus")
        self.assertEqual(server.get_logs(), ["log3", "log4"])
        self.assertEqual(server.get_logs(), [])

    def test_clients_see_error_messages(self):
        game.delay = 0.8
        with self.assertRaisesRegex(Exception, "may or may not have run"):
            asyncio.run(server.mcp.call_tool("create_object", {"config_section": "Bullet"}))

    def test_logs_after_game_restart(self):
        game.last_seq = 50
        server.get_logs()
        game.last_seq = 1
        self.assertEqual(server.get_logs(), ["log1"])

    def test_scenario_passes(self):
        game.objects = ["Bullet", "BulletTrail"]
        game.results = {"Score": ["8", "9", "10"], "Position": ["(1, 2, 0)"], "Speed": ["0.1000001"]}
        result = self.scenario(
            {"do": "command", "command": "Object.Create Bullet"},
            {"do": "command", "command": "Object.SetSpeed ^ (1, 0, 0)"},
            {"do": "tap", "input": "Fire", "ms": 1},
            {"do": "expect_objects", "name": "Bullet", "op": "eq", "count": 1},
            {"do": "expect_result", "command": "Score", "op": "gte", "value": 10, "timeout_ms": 2000},
            {"do": "expect_result", "command": "Position", "value": "(1, 2, 0)"},
            {"do": "expect_result", "command": "Speed", "value": 0.1},
            {"do": "expect_logs", "not_contains": "ERROR"},
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(game.received[1:5], [
            "EVAL Object.Create Bullet", "EVAL Object.SetSpeed 0x1 (1, 0, 0)",
            "INPUT Fire 1.000000", "INPUT Fire reset",
        ])

    def test_missing_objects_are_failures(self):
        none = "0xFFFFFFFFFFFFFFFF"
        game.results = {"Object.Create Typo": [none, none], "Object.Delete 0x123": [none], "Object.FindNext Typo": [none]}
        self.assertFalse(server.create_object("Typo")["ok"])
        self.assertFalse(server.delete_object("0x123")["ok"])
        result = self.scenario({"do": "command", "command": "Object.Create Typo"})
        self.assertEqual((result["ok"], result["failed_step"]), (False, 1))
        self.assertTrue(self.scenario({"do": "expect_result", "command": "Object.FindNext Typo", "value": none})["ok"])
        self.assertEqual(server.create_object("Bullet"), {"ok": True, "result": "0x1"})

    def test_scenario_stops_at_first_failure(self):
        result = self.scenario(
            {"do": "expect_objects", "name": "Boss", "timeout_ms": 120},
            {"do": "command", "command": "Never"},
        )
        self.assertFalse(result["ok"])
        self.assertEqual((result["failed_step"], result["steps"][0]["actual"]), (1, 0))
        self.assertGreaterEqual(result["elapsed_ms"], 120)
        self.assertNotIn("EVAL Never", game.received)

    def test_scenario_does_not_trust_truncated_logs(self):
        def noise():
            time.sleep(0.1)
            game.last_seq = 10

        threading.Thread(target=noise).start()
        result = self.scenario({"do": "wait", "ms": 200}, {"do": "expect_logs", "not_contains": "ERROR"})
        self.assertIn("logged too much", result["error"])

    def test_scenario_does_not_survive_a_lost_connection(self):
        threading.Timer(0.1, game.drop_clients).start()
        result = self.scenario({"do": "wait", "ms": 300}, {"do": "command", "command": "Never"})
        self.assertIn("Lost connection", result["error"])
        self.assertNotIn("EVAL Never", game.received)

    def test_scenario_is_validated_before_it_runs(self):
        for step in (
            {"do": "dance"},
            {"do": "wait", "ms": 10, "typo": 1},
            {"do": "command", "command": "a\nb"},
            {"do": "expect_logs"},
            {"do": "expect_result", "command": "a", "op": "gt", "value": "b"},
        ):
            with self.assertRaises(ValidationError, msg=step):
                self.scenario({"do": "command", "command": "Never"}, step)
        with self.assertRaisesRegex(server.BridgeError, "maximum"):
            self.scenario({"do": "wait", "ms": 20000}, {"do": "wait", "ms": 20000})
        self.assertEqual(game.received, [])


if __name__ == "__main__":
    unittest.main(warnings="ignore")
