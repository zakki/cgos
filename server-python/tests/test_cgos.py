import asyncio
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

from app import cgos
from gogame import Game


class TestGameover(TestCase):
    def setUp(self):
        self.game = Game(
            "white", "black", 100, 800, 700, "1800", "1800", [],
            datetime.now(timezone.utc),
        )
        self.db = Mock()
        self.archive = Mock()
        self.viewers = Mock()
        self.save_sgf = Mock()
        self.logger = Mock()
        self.state = patch.multiple(
            cgos, games={1: self.game}, gme={1: object()}, act={},
            cfg=SimpleNamespace(
                level=1000, boardsize=9, komi=7.5,
                matchMode=cgos.MatchMode.AUTO, badUsersFile="unused", killFile="unused",
            ),
            db=self.db, dbrec=self.archive, viewers=self.viewers,
            saveSgf=self.save_sgf, logger=self.logger, create=True,
        )
        self.state.start()
        self.addCleanup(self.state.stop)

    def assert_cleaned_up(self):
        self.assertNotIn(1, cgos.games)
        self.assertNotIn(1, cgos.gme)
        self.save_sgf.assert_called_once_with(1, self.game, "B+R", "")

    def test_success_records_result_and_cleans_up(self):
        cgos.gameover(1, "B+R", "")
        self.assert_cleaned_up()
        self.db.execute.assert_called_once()
        self.db.commit.assert_called_once()
        self.archive.execute.assert_called_once()
        self.archive.commit.assert_called_once()
        self.db.rollback.assert_not_called()

    def test_database_failures_do_not_block_next_round(self):
        for connection in (self.db, self.archive):
            for operation in ("execute", "commit"):
                with self.subTest(connection=connection, operation=operation):
                    cgos.games[1] = self.game
                    cgos.gme[1] = object()
                    self.save_sgf.reset_mock()
                    failed = getattr(connection, operation)
                    failed.side_effect = sqlite3.OperationalError("database is locked")
                    try:
                        cgos.gameover(1, "B+R", "")
                        self.assert_cleaned_up()
                        self.db.rollback.assert_called()
                        self.archive.rollback.assert_called()
                        with (
                            patch.object(cgos, "batchRate") as batch_rate,
                            patch.object(cgos, "match_games") as match_games,
                            patch.object(cgos, "write_web_data_file"),
                            patch.object(cgos.os.path, "exists", return_value=False),
                        ):
                            cgos.schedule_games()
                        batch_rate.assert_called_once()
                        match_games.assert_called_once()
                    finally:
                        failed.side_effect = None

    def test_sgf_failure_still_cleans_up(self):
        self.save_sgf.side_effect = OSError("disk full")
        cgos.gameover(1, "B+R", "")
        self.assert_cleaned_up()
        self.logger.exception.assert_called_once()

    def test_rollback_failure_still_cleans_up(self):
        self.db.execute.side_effect = sqlite3.OperationalError("disk full")
        self.db.rollback.side_effect = sqlite3.OperationalError("rollback failed")
        cgos.gameover(1, "B+R", "")
        self.assert_cleaned_up()
        self.archive.rollback.assert_called_once()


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
