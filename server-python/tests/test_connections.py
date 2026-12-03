import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from app import cgos
from app.client import Client


class TestLoginTimeout(IsolatedAsyncioTestCase):
    def setUp(self):
        self.writer = Mock()
        self.writer.is_closing.side_effect = lambda: self.closed
        self.writer.close.side_effect = lambda: setattr(self, "closed", True)
        self.closed = False
        self.writer.drain = AsyncMock()
        self.reader = asyncio.StreamReader()
        self.state = patch.multiple(
            cgos, act={}, admin={}, games={}, viewers=cgos.ViewerList(),
            cfg=SimpleNamespace(defaultRating=1800, maxK=16), sid=0,
            logger=Mock(), create=True,
        )
        self.state.start()
        self.addCleanup(self.state.stop)
        self.viewers = patch.object(cgos.viewers, "vact", {})
        self.viewers.start()
        self.addCleanup(self.viewers.stop)

    async def test_all_unauthenticated_states_expire(self):
        for state in ("protocol", "username", "password"):
            with self.subTest(state=state):
                client = Client(self.reader, self.writer, "0")
                cgos.act["0"] = cgos.ActiveUser(client, state)
                with patch.object(cgos, "LOGIN_TIMEOUT_SECONDS", 0):
                    await cgos.handle_client(client)
                self.assertNotIn("0", cgos.act)
                cgos.logger.info.assert_called_with("Login timeout: %s", "0")

    async def test_login_progress_does_not_reset_deadline(self):
        client = Client(self.reader, self.writer, "0")
        cgos.act["0"] = cgos.ActiveUser(client, "protocol")
        client._readQueue.put_nowait("e1 test")
        timeouts = []

        async def wait_for_login(read, timeout):
            timeouts.append(timeout)
            if len(timeouts) == 1:
                return await read
            read.close()
            raise asyncio.TimeoutError

        def respond(sock, line):
            cgos.act[sock.id].msg_state = "username"

        with (
            patch.object(cgos.asyncio, "wait_for", side_effect=wait_for_login),
            patch.object(cgos, "player_respond", side_effect=respond),
        ):
            await cgos.handle_client(client)

        self.assertEqual(len(timeouts), 2)
        self.assertLess(timeouts[1], timeouts[0])
        self.assertNotIn("0", cgos.act)

    async def test_authenticated_players_viewers_and_admins_have_no_login_timeout(self):
        for kind in ("waiting", "genmove", "viewer", "admin"):
            with self.subTest(kind=kind):
                client = Mock(id="0", alive=True)
                client.readLine = AsyncMock(side_effect=asyncio.CancelledError)
                if kind == "viewer":
                    cgos.viewers.vact["0"] = client
                elif kind == "admin":
                    client.id = "admin_test"
                    cgos.admin[client.id] = cgos.ActiveUser(client, "waiting")
                else:
                    cgos.act[client.id] = cgos.ActiveUser(client, kind)
                with patch.object(cgos.asyncio, "wait_for") as timed_read:
                    await cgos.handle_client(client)
                timed_read.assert_not_called()
                client.readLine.assert_awaited_once()
                cgos.viewers.vact.clear()
                cgos.admin.clear()

    async def test_expired_connection_closes_transport_and_awaits_tasks(self):
        before = asyncio.all_tasks()
        with patch.object(cgos, "LOGIN_TIMEOUT_SECONDS", 0):
            await cgos.accept_connection(self.reader, self.writer)
        self.writer.close.assert_called_once()
        self.assertFalse(cgos.act)
        self.assertEqual(asyncio.all_tasks(), before)

    async def test_protocol_error_is_delivered_before_connection_closes(self):
        messages = []
        self.writer.write.side_effect = messages.append
        self.reader.feed_data(b"invalid-protocol\n")
        await cgos.accept_connection(self.reader, self.writer)
        self.assertIn(b"Error: invalid response\n", messages)
        self.assertTrue(self.closed)
        self.assertFalse(cgos.act)

    async def test_stalled_final_message_has_a_bounded_flush_time(self):
        blocked = asyncio.Event()
        self.writer.drain = AsyncMock(side_effect=blocked.wait)
        self.reader.feed_data(b"invalid-protocol\n")
        with patch.object(cgos, "CONNECTION_CLOSE_TIMEOUT_SECONDS", 0):
            await cgos.accept_connection(self.reader, self.writer)
        self.assertTrue(self.closed)
        self.assertFalse(cgos.act)

    async def test_reader_stops_before_final_messages_finish_flushing(self):
        read_stopped = asyncio.Event()
        release_writer = asyncio.Event()
        readline = self.reader.readline

        async def track_readline():
            try:
                return await readline()
            finally:
                read_stopped.set()

        self.writer.drain = AsyncMock(side_effect=release_writer.wait)
        self.reader.feed_data(b"invalid-protocol\n")
        with patch.object(self.reader, "readline", side_effect=track_readline):
            task = asyncio.create_task(cgos.accept_connection(self.reader, self.writer))
            try:
                await asyncio.wait_for(read_stopped.wait(), 1.0)
                self.assertFalse(task.done())
                self.assertFalse(self.closed)
            finally:
                release_writer.set()
                await asyncio.wait_for(task, 1.0)
        self.assertTrue(self.closed)

    async def test_close_without_send_releases_connection_and_tasks(self):
        before = asyncio.all_tasks()
        task = asyncio.create_task(cgos.accept_connection(self.reader, self.writer))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        cgos.act["0"].sock.close()
        await asyncio.wait_for(task, 1.0)
        self.assertTrue(self.closed)
        self.assertFalse(cgos.act)
        self.assertEqual(asyncio.all_tasks(), before)

    async def test_cancelled_connection_closes_transport_and_awaits_tasks(self):
        before = asyncio.all_tasks()
        task = asyncio.create_task(cgos.accept_connection(self.reader, self.writer))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.writer.close.assert_called_once()
        self.assertFalse(cgos.act)
        self.assertEqual(asyncio.all_tasks(), before)
