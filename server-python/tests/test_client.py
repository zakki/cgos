import asyncio
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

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


class TestClientClose(IsolatedAsyncioTestCase):
    def setUp(self):
        self.writer = Mock()
        self.writer.is_closing.return_value = False
        self.writer.drain = AsyncMock()
        self.client = Client(Mock(), self.writer, "test")
        logger = patch.object(client_module, "logger")
        logger.start()
        self.addCleanup(logger.stop)

    async def test_close_wakes_idle_writer_and_closes_socket(self):
        task = asyncio.create_task(self.client.writeTask())
        await asyncio.sleep(0)
        self.client.close()
        await asyncio.wait_for(task, 1.0)
        self.writer.close.assert_called_once()
        self.assertFalse(self.client.alive)

    async def test_reader_eof_flushes_messages_without_empty_write(self):
        self.client._reader = asyncio.StreamReader()
        self.client._reader.feed_eof()
        self.client.send("last message")
        await self.client.readTask()
        await self.client.writeTask()
        self.writer.write.assert_called_once_with(b"last message\n")
        self.writer.drain.assert_awaited_once()
        self.writer.close.assert_called_once()

    async def test_close_delivers_all_queued_messages_in_order(self):
        self.client.send("info goodbye")
        self.client.send("Error: invalid response")
        self.client.close()
        await self.client.writeTask()
        self.assertEqual(
            [call.args[0] for call in self.writer.write.call_args_list],
            [b"info goodbye\n", b"Error: invalid response\n"],
        )
        self.writer.close.assert_called_once()

    async def test_close_delivers_messages_when_queue_is_full(self):
        self.client._writeQueue = asyncio.Queue(2)
        self.client.send("first")
        self.client.send("last")
        self.client.close()
        await self.client.writeTask()
        self.assertEqual(
            [call.args[0] for call in self.writer.write.call_args_list],
            [b"first\n", b"last\n"],
        )
        self.writer.close.assert_called_once()

    async def test_repeated_close_and_send_after_close(self):
        self.client.close()
        self.client.close()
        self.assertFalse(self.client.send("too late"))
        await self.client.writeTask()
        self.writer.write.assert_not_called()
        self.writer.close.assert_called_once()

    async def test_cancelled_writer_still_closes_socket(self):
        task = asyncio.create_task(self.client.writeTask())
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.writer.close.assert_called_once()
        self.assertFalse(self.client.alive)

    async def test_drain_error_still_closes_socket(self):
        self.writer.drain.side_effect = ConnectionResetError("peer disconnected")
        self.client.send("message")
        await self.client.writeTask()
        self.writer.close.assert_called_once()
        self.assertFalse(self.client.alive)

    async def test_slow_peer_cannot_block_writer_forever(self):
        self.writer.drain = AsyncMock(side_effect=asyncio.Event().wait)
        self.client.send("message")
        self.client.close()
        with patch.object(client_module, "WRITE_TIMEOUT_SECONDS", 0):
            await asyncio.wait_for(self.client.writeTask(), 1.0)
        self.writer.close.assert_called_once()
        self.assertFalse(self.client.alive)
