import asyncio
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from app import cgos
from gogame import Game, KoRule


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
            saveSgf=self.save_sgf, logger=self.logger, _pending_results=[], create=True,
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

    def test_database_failures_retry_before_next_round(self):
        for connection in (self.db, self.archive):
            for operation in ("execute", "commit"):
                with self.subTest(connection=connection, operation=operation):
                    cgos.games[1] = self.game
                    cgos.gme[1] = object()
                    self.save_sgf.reset_mock()
                    self.db.reset_mock()
                    self.archive.reset_mock()
                    failed = getattr(connection, operation)
                    failed.side_effect = sqlite3.OperationalError("database is locked")
                    try:
                        cgos.gameover(1, "B+R", "")
                        self.assert_cleaned_up()
                        connection.rollback.assert_called_once()
                        other = self.archive if connection is self.db else self.db
                        other.commit.assert_called_once()
                        other.rollback.assert_not_called()
                        with (
                            patch.object(cgos, "batchRate") as batch_rate,
                            patch.object(cgos, "match_games") as match_games,
                            patch.object(cgos, "write_web_data_file"),
                            patch.object(cgos.os.path, "exists", return_value=False),
                        ):
                            cgos.schedule_games()
                        if connection is self.db:
                            batch_rate.assert_not_called()
                            match_games.assert_not_called()
                            self.assertEqual(len(cgos._pending_results), 1)
                            failed.side_effect = None
                            with (
                                patch.object(cgos, "batchRate") as rate_after_retry,
                                patch.object(cgos, "match_games") as match_after_retry,
                                patch.object(cgos, "write_web_data_file"),
                                patch.object(cgos.os.path, "exists", return_value=False),
                            ):
                                cgos.schedule_games()
                            rate_after_retry.assert_called_once()
                            match_after_retry.assert_called_once()
                        else:
                            batch_rate.assert_called_once()
                            match_games.assert_called_once()
                        self.assertEqual(cgos._pending_results, [])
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
        self.archive.commit.assert_called_once()
        self.archive.rollback.assert_not_called()

    def test_archive_serialization_failure_does_not_lose_main_result(self):
        with patch.object(cgos, "seeRecord", side_effect=ValueError("bad archive")):
            cgos.gameover(1, "B+R", "")
        self.assert_cleaned_up()
        self.db.commit.assert_called_once()
        self.db.rollback.assert_not_called()
        self.archive.rollback.assert_called_once()

    def test_archive_rollback_failure_does_not_lose_main_result(self):
        self.archive.execute.side_effect = sqlite3.OperationalError("database is locked")
        self.archive.rollback.side_effect = sqlite3.OperationalError("rollback failed")
        cgos.gameover(1, "B+R", "")
        self.assert_cleaned_up()
        self.db.commit.assert_called_once()
        self.db.rollback.assert_not_called()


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
        game.started = True

        with patch.object(cgos.asyncio, "to_thread", new=AsyncMock()) as to_thread:
            task = cgos.saveSgf(1, game, None, "")
            assert task is not None
            game.moves.append(("D4", 1000, None))
            await task

            to_thread.assert_awaited_once()
            args = to_thread.await_args.args
            self.assertIs(args[0], cgos._saveSgf_sync)
            snapshot = args[2]
            self.assertIsNot(snapshot, game)
            self.assertTrue(snapshot.started)
            game.moves.append(("E5", 900, None))
            self.assertEqual(snapshot.moves, [("D4", 1000, None)])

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
        game = SimpleNamespace(w="white", b="black", white_rate="1800", black_rate="1800")

        with (
            patch.object(cgos, "games", {1: game}),
            patch.object(cgos.asyncio, "sleep", new=AsyncMock()) as sleep,
            patch.object(cgos, "start_game") as start_game,
        ):
            await cgos._start_scheduled_games([1])

            sleep.assert_awaited_once_with(3.0)
            start_game.assert_called_once_with(game)


class TestScheduledGames(IsolatedAsyncioTestCase):
    async def test_only_requested_games_start(self):
        old = SimpleNamespace(w="old-white", b="old-black", white_rate="1800", black_rate="1800")
        new = SimpleNamespace(w="new-white", b="new-black", white_rate="1800", black_rate="1800")
        with (
            patch.object(cgos, "games", {1: old, 2: new}),
            patch.object(cgos.asyncio, "sleep", new=AsyncMock()),
            patch.object(cgos, "start_game") as start,
        ):
            await cgos._start_scheduled_games([2])
        start.assert_called_once_with(new)

    async def test_games_ended_during_delay_are_skipped(self):
        game = SimpleNamespace(w="white", b="black", white_rate="1800", black_rate="1800")
        active = {1: game, 2: game}

        async def end_first_game(delay):
            del active[1]

        with (
            patch.object(cgos, "games", active),
            patch.object(cgos.asyncio, "sleep", side_effect=end_first_game),
            patch.object(cgos, "start_game") as start,
        ):
            await cgos._start_scheduled_games([1, 2])
        start.assert_called_once_with(game)

    async def test_one_start_failure_does_not_skip_remaining_games(self):
        first = SimpleNamespace(w="first-white", b="first-black", white_rate="1800", black_rate="1800")
        second = SimpleNamespace(w="second-white", b="second-black", white_rate="1800", black_rate="1800")
        with (
            patch.object(cgos, "games", {1: first, 2: second}),
            patch.object(cgos.asyncio, "sleep", new=AsyncMock()),
            patch.object(cgos, "logger") as logger,
            patch.object(cgos, "start_game", side_effect=[RuntimeError("failed"), None]) as start,
        ):
            await cgos._start_scheduled_games([1, 2])
        self.assertEqual([call.args[0] for call in start.call_args_list], [first, second])
        logger.exception.assert_called_once()

    async def test_empty_batch_does_not_create_task(self):
        with patch.object(cgos.asyncio, "create_task") as create_task:
            cgos._schedule_scheduled_games([])
        create_task.assert_not_called()

    async def test_disconnect_during_setup_does_not_prevent_startup(self):
        for disconnected in ("white", "black"):
            with self.subTest(disconnected=disconnected):
                game = Game(
                    "white", "black", 0, 1000, 2000, "1800", "1800", [],
                    datetime.now(timezone.utc),
                )
                black = cgos.ActiveUser(Mock(), "ok")
                active = {"white": cgos.ActiveUser(Mock(), "ok"), "black": black}

                async def disconnect(delay):
                    del active[disconnected]

                with (
                    patch.multiple(cgos, games={1: game}, act=active, logger=Mock()),
                    patch.object(cgos.asyncio, "sleep", side_effect=disconnect),
                    patch.object(cgos, "now_milliseconds", return_value=12345),
                ):
                    await cgos._start_scheduled_games([1])
                    cgos.logger.exception.assert_not_called()

                self.assertEqual(game.last_move_start_time, 12345)
                if disconnected == "white":
                    black.sock.send.assert_called_once_with("genmove b 2000")
                    self.assertEqual(black.msg_state, "genmove")


class TestReconnectStartup(IsolatedAsyncioTestCase):
    def setUp(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE gameid (gid INTEGER)")
        db.execute("INSERT INTO gameid VALUES (1)")
        db.execute("CREATE TABLE password (name TEXT, pass TEXT, rating REAL, K REAL)")
        db.executemany(
            "INSERT INTO password VALUES (?, 'secret', 1800, 16)",
            [("white",), ("black",)],
        )
        state = patch.multiple(
            cgos, db=db, games={}, gme={}, act={}, admin={}, logger=Mock(),
            ratingOf={"white": "1800", "black": "1800"},
            viewers=Mock(vact={}),
            cfg=SimpleNamespace(
                level=10000, boardsize=9, komi=7.5, koRule=KoRule.POSITIONAL,
                moveIntervalBetweenSave=0, hashPassword=False,
            ),
            create=True,
        )
        state.start()
        self.addCleanup(state.stop)
        self.make_game()

    def make_game(self, moves=None):
        cgos.games.clear()
        cgos.gme.clear()
        cgos.act.clear()
        for name in ("white", "black"):
            cgos.act[name] = cgos.ActiveUser(Mock(), "waiting")
        with patch.object(cgos, "now_milliseconds", return_value=1000):
            self.gid = cgos.init_game(
                datetime.now(timezone.utc), "white", "black", moves=moves,
            )
        self.game = cgos.games[self.gid]

    def reconnect(self, who):
        cgos.act.pop(who, None)
        sock = Mock(id="login", user_name=who)
        cgos.act["login"] = cgos.ActiveUser(sock, "password")
        cgos._handle_player_password(sock, "secret")
        return sock

    async def assert_reconnect_during_setup(self, who, color):
        reconnected = []

        async def reconnect_during_delay(delay):
            sock = self.reconnect(who)
            messages = [call.args[0] for call in sock.send.call_args_list]
            self.assertEqual(len(messages), 1)
            self.assertTrue(messages[0].startswith(f"setup {self.gid} "))
            self.assertEqual(cgos.act[who].msg_state, "ok")
            self.assertFalse(self.game.started)
            reconnected.append(sock)

        with (
            patch.object(cgos.asyncio, "sleep", side_effect=reconnect_during_delay),
            patch.object(cgos, "now_milliseconds", return_value=4000),
        ):
            await cgos._start_scheduled_games([self.gid])
        sock = reconnected[0]
        messages = [call.args[0] for call in sock.send.call_args_list]
        self.assertEqual(messages[1:], [f"genmove {color} 10000"])
        self.assertTrue(self.game.started)
        self.assertEqual(self.game.last_move_start_time, 4000)
        self.assertEqual(cgos.act[who].msg_state, "genmove")

        with (
            patch.object(cgos.asyncio, "sleep", new=AsyncMock()),
            patch.object(cgos, "now_milliseconds", return_value=5000),
        ):
            await cgos._start_scheduled_games([self.gid])
        self.assertEqual(sock.send.call_count, 2)
        self.assertEqual(self.game.last_move_start_time, 4000)

    async def test_black_reconnect_during_setup_gets_one_genmove(self):
        await self.assert_reconnect_during_setup("black", "b")

    async def test_white_reconnect_during_resumed_setup_gets_one_genmove(self):
        self.make_game(moves=[("D4", 10000, None)])
        await self.assert_reconnect_during_setup("white", "w")

    async def test_reconnect_after_disconnected_start_uses_elapsed_time(self):
        for moves, who, color in (([], "black", "b"), ([("D4", 10000, None)], "white", "w")):
            with self.subTest(who=who):
                self.make_game(moves=moves)
                del cgos.act[who]
                with patch.object(cgos, "now_milliseconds", return_value=4000):
                    cgos.start_game(self.game)
                with patch.object(cgos, "now_milliseconds", return_value=5500):
                    sock = self.reconnect(who)
                self.assertEqual(sock.send.call_args.args, (f"genmove {color} 8500",))
                self.assertEqual(self.game.last_move_start_time, 4000)

    async def test_pending_game_recovers_startup_without_time_forfeit(self):
        with (
            patch.object(cgos, "now_milliseconds", return_value=100000),
            patch.object(cgos, "gameover") as gameover,
            patch.object(cgos, "write_web_data_file"),
        ):
            cgos.schedule_games()
            self.assertEqual(cgos.estimateRoundTimeLeft(), 20)
        gameover.assert_not_called()
        self.assertIn(self.gid, cgos.games)
        self.assertTrue(self.game.started)
        self.assertEqual(self.game.last_move_start_time, 100000)
        cgos.logger.warning.assert_called_once_with(
            "Game %s has not started; retrying startup", self.gid,
        )

    async def test_pending_game_warns_about_disconnected_players(self):
        del cgos.act["white"]
        with (
            patch.object(cgos, "now_milliseconds", return_value=2000),
            patch.object(cgos, "write_web_data_file"),
        ):
            cgos.schedule_games()
        self.assertFalse(self.game.started)
        cgos.logger.warning.assert_called_once_with(
            f"Disconnected player:white game:{self.gid}",
        )

    async def test_admin_match_starts_new_and_resumed_games_immediately(self):
        for resumed in (False, True):
            with self.subTest(resumed=resumed):
                self.make_game()
                cgos.games.clear()
                cgos.gme.clear()
                for user in cgos.act.values():
                    user.msg_state = "waiting"
                    user.sock.reset_mock()
                tokens = ["match", "white", "black", "10", "10"]
                if resumed:
                    tokens += ["99", "1"]
                with (
                    patch.object(cgos, "load_game_moves", return_value=[("D4", 10000, None), ("E5", 10000, None)]),
                    patch.object(cgos, "write_web_data_file"),
                    patch.object(cgos, "now_milliseconds", return_value=4000),
                ):
                    cgos._admin_command_match(Mock(), tokens)
                game = next(iter(cgos.games.values()))
                self.assertTrue(game.started)
                self.assertEqual(game.last_move_start_time, 4000)
                mover, color = ("white", "w") if resumed else ("black", "b")
                self.assertEqual(cgos.act[mover].sock.send.call_args.args, (f"genmove {color} 10000",))


class TestGameStartup(TestCase):
    def test_disconnected_mover_does_not_abort_startup(self):
        for moves, mover in (([], "black"), ([("D4", 1000, None)], "white")):
            with self.subTest(mover=mover):
                game = Game(
                    "white", "black", 0, 1000, 2000, "1800", "1800", moves,
                    datetime.now(timezone.utc),
                )
                with (
                    patch.object(cgos, "act", {}),
                    patch.object(cgos, "now_milliseconds", return_value=12345),
                    patch.object(cgos, "logger"),
                ):
                    cgos.start_game(game)
                self.assertEqual(game.last_move_start_time, 12345)

    def test_init_game_starts_with_a_valid_clock(self):
        cfg = SimpleNamespace(
            level=1000, boardsize=9, komi=7.5, koRule=KoRule.POSITIONAL,
            moveIntervalBetweenSave=0,
        )
        db = MagicMock()
        db.execute.return_value.fetchone.return_value = [42]
        with (
            patch.multiple(
                cgos, cfg=cfg, db=db, gme={}, games={},
                ratingOf={"white": "1800", "black": "1800"},
                act={
                    "white": cgos.ActiveUser(Mock(), "waiting"),
                    "black": cgos.ActiveUser(Mock(), "waiting"),
                },
                viewers=Mock(), create=True,
            ),
            patch.object(cgos, "now_milliseconds", return_value=12345),
        ):
            gid = cgos.init_game(datetime.now(timezone.utc), "white", "black")
            self.assertEqual(cgos.games[gid].last_move_start_time, 12345)

    def test_matching_passes_only_successful_new_games_to_startup(self):
        db = Mock()
        db.execute.return_value.fetchone.return_value = [0]
        active = {
            name: cgos.ActiveUser(Mock(), "waiting", rating=1800)
            for name in ("one", "two", "three", "four")
        }
        with (
            patch.multiple(cgos, act=active, db=db, create=True),
            patch.object(cgos, "getAnchors", return_value=[]),
            patch.object(cgos, "init_game", side_effect=[42, 0]),
            patch.object(cgos, "_schedule_scheduled_games") as schedule,
        ):
            cgos.match_games(datetime.now(timezone.utc))
        schedule.assert_called_once_with([42])

    def test_partial_matching_failure_still_starts_published_games(self):
        db = Mock()
        db.execute.return_value.fetchone.return_value = [0]
        active = {
            name: cgos.ActiveUser(Mock(), "waiting", rating=1800)
            for name in ("one", "two", "three", "four")
        }
        with (
            patch.multiple(cgos, act=active, db=db, create=True),
            patch.object(cgos, "getAnchors", return_value=[]),
            patch.object(cgos, "init_game", side_effect=[42, RuntimeError("failed")]),
            patch.object(cgos, "_schedule_scheduled_games") as schedule,
            self.assertRaises(RuntimeError),
        ):
            cgos.match_games(datetime.now(timezone.utc))
        schedule.assert_called_once_with([42])
