"""Tests for the MCP server's bridge client, against a fake game. Run: python test/server_test.py"""
import json
import os
import socket
import sys
import threading
import time
import unittest
from pathlib import Path


class FakeGame:
    def __init__(self):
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
                    reply["logs"] = [{"text": f"log{i}"} for i in range(int(args) + 1, self.last_seq + 1)]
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


class ServerTest(unittest.TestCase):
    def setUp(self):
        server.bridge.close()
        server.bridge.last_log_seq = 0
        game.received.clear()
        game.delay, game.last_seq = 0, 0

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

    def test_logs_after_game_restart(self):
        game.last_seq = 50
        server.get_logs()
        game.last_seq = 1
        self.assertEqual(server.get_logs(), ["log1"])


if __name__ == "__main__":
    unittest.main(warnings="ignore")
