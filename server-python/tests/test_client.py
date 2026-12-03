import asyncio
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from app import cgos, client as client_module
from app.client import Client
from gogame import KoRule


class TestClientQueue(TestCase):
    def setUp(self):
        self.writer = Mock()
        self.writer.is_closing.return_value = False
        self.client = Client(Mock(), self.writer, "viewer")

    def test_twelve_game_round_keeps_viewer_connected(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE gameid (gid INTEGER)")
        db.execute("INSERT INTO gameid VALUES (1)")
        viewers = cgos.ViewerList()
        active = {}
        ratings = {}
        for index in range(24):
            name = f"bot{index}"
            active[name] = cgos.ActiveUser(Mock(), "waiting")
            ratings[name] = "1800"
        cfg = SimpleNamespace(
            level=1000, boardsize=9, komi=7.5, koRule=KoRule.POSITIONAL,
            moveIntervalBetweenSave=0,
        )
        with (
            patch.multiple(
                cgos, db=db, cfg=cfg, act=active, ratingOf=ratings,
                games={}, gme={}, viewers=viewers, create=True,
            ),
            patch.object(viewers, "vact", {"viewer": self.client}),
        ):
            for index in range(12):
                cgos.init_game(
                    datetime.now(timezone.utc), f"bot{index * 2}", f"bot{index * 2 + 1}"
                )
            self.assertTrue(self.client.alive)
            self.assertIn("viewer", viewers.vact)
            messages = [self.client._writeQueue.get_nowait() for _ in range(12)]
        self.assertTrue(all(message.startswith("match ") for message in messages))
        self.assertEqual(len(set(messages)), 12)

    def test_send_queue_remains_bounded_for_slow_clients(self):
        while not self.client._writeQueue.full():
            self.client._writeQueue.put_nowait("queued\n")
        with patch.object(client_module, "logger"):
            self.assertFalse(self.client.send("overflow"))
        self.assertFalse(self.client.alive)
        with self.assertRaises(asyncio.QueueFull):
            self.client._writeQueue.put_nowait("extra\n")
