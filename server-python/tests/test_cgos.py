import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from app import cgos
from gogame import Game


class TestSgfSave(IsolatedAsyncioTestCase):
    def make_game(self):
        return Game(
            "white",
            "black",
            0,
            1000,
            1000,
            "1800",
            "1800",
            [],
            datetime.now(timezone.utc),
        )

    async def test_save_sgf_dispatches_snapshot_to_thread(self):
        game = self.make_game()

        with patch.object(cgos.asyncio, "to_thread", new=AsyncMock()) as to_thread:
            task = cgos.saveSgf(1, game, None, "")
            assert task is not None
            game.moves.append(("D4", 1000, None))
            await task

            to_thread.assert_awaited_once()
            args = to_thread.await_args.args
            self.assertIs(args[0], cgos._saveSgf_sync)
            self.assertEqual(args[2].moves, [("D4", 1000, None)])

    async def test_ongoing_saves_are_coalesced(self):
        game = self.make_game()

        with patch.object(cgos.asyncio, "to_thread", new=AsyncMock()) as to_thread:
            first = cgos.saveSgf(1, game, None, "")
            second = cgos.saveSgf(1, game, None, "")

            self.assertIs(first, second)
            assert first is not None
            await first
            to_thread.assert_awaited_once()

    async def test_moves_received_during_save_are_flushed_without_another_request(self):
        game = self.make_game()
        started = asyncio.Event()
        release = asyncio.Event()
        saved = []

        async def save_to_thread(function, gid, snapshot, sc, err):
            saved.append(list(snapshot.moves))
            if len(saved) == 1:
                started.set()
                await release.wait()

        with patch.object(cgos.asyncio, "to_thread", side_effect=save_to_thread):
            first = cgos.saveSgf(1, game, None, "")
            assert first is not None
            await started.wait()
            game.moves.append(("D4", 900, None))
            self.assertIs(cgos.saveSgf(1, game, None, ""), first)
            game.moves.append(("E5", 800, None))
            self.assertIs(cgos.saveSgf(1, game, None, ""), first)
            release.set()
            await first

        self.assertEqual(saved, [[], game.moves])
        self.assertFalse(cgos._sgf_save_tasks)

    async def test_final_save_follows_all_ongoing_updates(self):
        game = self.make_game()
        started = asyncio.Event()
        release = asyncio.Event()
        saved = []

        async def save_to_thread(function, gid, snapshot, sc, err):
            saved.append((list(snapshot.moves), sc))
            if len(saved) == 1:
                started.set()
                await release.wait()

        with patch.object(cgos.asyncio, "to_thread", side_effect=save_to_thread):
            cgos.saveSgf(1, game, None, "")
            await started.wait()
            game.moves.append(("D4", 900, None))
            cgos.saveSgf(1, game, None, "")
            final = cgos.saveSgf(1, game, "B+R", "")
            assert final is not None
            release.set()
            await final

        self.assertEqual(saved[-1], (game.moves, "B+R"))
        self.assertTrue(all(sc is None for _, sc in saved[:-1]))
        self.assertFalse(cgos._sgf_save_tasks)
        self.assertFalse(cgos._sgf_save_tails)

    async def test_cancelled_previous_save_does_not_cancel_current(self):
        game = self.make_game()
        previous = asyncio.create_task(asyncio.sleep(0))
        previous.cancel()
        await asyncio.gather(previous, return_exceptions=True)

        with patch.object(cgos.asyncio, "to_thread", new=AsyncMock()) as to_thread:
            await cgos._saveSgf_async(1, game, None, "", previous)
            to_thread.assert_awaited_once()

    async def test_kill_file_waits_for_ongoing_and_final_sgf_saves(self):
        game = self.make_game()
        started = asyncio.Event()
        release = asyncio.Event()
        saved = []

        async def save_to_thread(function, gid, snapshot, sc, err):
            started.set()
            await release.wait()
            saved.append(sc)

        db = Mock()
        archive = Mock()
        with (
            patch.multiple(
                cgos, games={}, act={}, db=db, dbrec=archive,
                cfg=SimpleNamespace(badUsersFile="bad", killFile="kill"),
                logger=Mock(), create=True,
            ),
            patch.object(cgos, "batchRate"),
            patch.object(cgos, "write_web_data_file"),
            patch.object(cgos, "now_seconds", return_value=cgos.last_est),
            patch.object(cgos.os.path, "exists", side_effect=lambda p: p == "kill"),
            patch.object(cgos.asyncio, "to_thread", side_effect=save_to_thread),
        ):
            cgos.saveSgf(1, game, None, "")
            await started.wait()
            final = cgos.saveSgf(1, game, "B+R", "")
            assert final is not None

            cgos.schedule_games()
            db.close.assert_not_called()
            archive.close.assert_not_called()
            self.assertFalse(final.done())

            release.set()
            await final
            self.assertEqual(saved, [None, "B+R"])
            self.assertFalse(cgos._sgf_save_tasks)

            with self.assertRaises(SystemExit) as stopped:
                cgos.schedule_games()
            self.assertEqual(stopped.exception.code, 0)
            db.close.assert_called_once()
            archive.close.assert_called_once()

    async def test_scheduled_games_wait_without_blocking(self):
        game = SimpleNamespace(w="white", b="black")

        with (
            patch.object(cgos, "games", {1: game}),
            patch.object(cgos.asyncio, "sleep", new=AsyncMock()) as sleep,
            patch.object(cgos, "rating", return_value="1800"),
            patch.object(cgos, "start_game") as start_game,
        ):
            await cgos._start_scheduled_games()

            sleep.assert_awaited_once_with(3.0)
            start_game.assert_called_once_with(game)
