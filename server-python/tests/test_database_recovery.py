import asyncio
import io
import runpy
import sqlite3
import tempfile
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from app import cgos
from app.config import Configs


class TestDatabaseRecovery(IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        cfg = Configs()
        cfg.load(str(Path(__file__).parents[1] / "cgos19.ini"))
        cfg.database_state_file = str(Path(directory.name) / "state.db")
        cfg.game_archive_database = None
        cfg.level = 10000
        cfg.moveIntervalBetweenSave = 0
        cfg.killFile = str(Path(directory.name) / "kill")
        cfg.badUsersFile = str(Path(directory.name) / "bad-users")
        state = patch.multiple(
            cgos, cfg=cfg, db=None, dbrec=None, games={}, gme={}, act={},
            ratingOf={"white": "1800", "black": "1800"},
            viewers=Mock(vact={}), saveSgf=Mock(), logger=Mock(), leeway=0,
            _scheduled_game_tasks=set(), _pending_results=[], create=True,
        )
        state.start()
        self.addCleanup(state.stop)
        cgos.initDatabase()
        cgos.openDatabase()
        self.db = cgos.db
        self.addCleanup(self.db.close)
        self.db.execute("PRAGMA busy_timeout=0")
        self.db.executemany(
            "INSERT INTO password VALUES (?, 'secret', 0, 1800, 16, '2000-01-01 00:00')",
            [("white",), ("black",)],
        )
        self.db.commit()
        for name in ("white", "black"):
            cgos.act[name] = cgos.ActiveUser(Mock(), "waiting", rating=1800, k=16)

    def other_connection(self):
        connection = sqlite3.connect(cgos.cfg.database_state_file, timeout=0)
        self.addCleanup(connection.close)
        return connection

    def make_game(self):
        gid = cgos.init_game(datetime.now(timezone.utc), "white", "black")
        cgos.start_game(cgos.games[gid])
        return gid

    def assert_rated_once(self, gid):
        self.assertEqual(
            self.db.execute("SELECT res, final FROM games WHERE gid=?", (gid,)).fetchone(),
            ("B+R", "y"),
        )
        players = self.db.execute(
            "SELECT name, games, rating FROM password ORDER BY name"
        ).fetchall()
        self.assertEqual([(name, games) for name, games, _ in players], [("black", 1), ("white", 1)])
        self.assertGreater(players[0][2], 1800)
        self.assertLess(players[1][2], 1800)

    def test_locked_result_is_saved_and_rated_once_after_retry(self):
        for reader_lock in (False, True):
            with self.subTest(reader_lock=reader_lock):
                if reader_lock:
                    self.db.execute("PRAGMA journal_mode=DELETE")
                gid = self.make_game()
                blocker = self.other_connection()
                blocker.execute("BEGIN" if reader_lock else "BEGIN IMMEDIATE")
                if reader_lock:
                    blocker.execute("SELECT * FROM games").fetchall()

                cgos.gameover(gid, "B+R", "")
                self.assertNotIn(gid, cgos.games)
                self.assertEqual(len(cgos._pending_results), 1)
                self.assertIsNone(self.db.execute("SELECT res FROM games WHERE gid=?", (gid,)).fetchone())
                self.assertFalse(self.db.in_transaction)
                self.assertEqual(self.db.execute("SELECT gid FROM gameid").fetchone()[0], gid + 1)

                with (
                    patch.object(cgos, "write_web_data_file"),
                    patch.object(cgos, "match_games") as match,
                ):
                    cgos.schedule_games()
                    match.assert_not_called()
                    self.assertEqual(len(cgos._pending_results), 1)
                    blocker.rollback()
                    cgos.schedule_games()
                    match.assert_called_once()
                    self.assertFalse(cgos._pending_results)
                    self.assert_rated_once(gid)
                    cgos.schedule_games()
                    self.assert_rated_once(gid)

                # Notification and SGF effects must not repeat during retries.
                cgos.saveSgf.assert_called_once()
                cgos.saveSgf.reset_mock()
                for user in cgos.act.values():
                    messages = [call.args[0] for call in user.sock.send.call_args_list]
                    self.assertEqual(sum(message.startswith("gameover ") for message in messages), 1)
                    user.sock.reset_mock()
                    user.msg_state = "waiting"
                self.db.execute("DELETE FROM games")
                self.db.execute("UPDATE password SET games=0, rating=1800, K=16")
                self.db.commit()
                blocker.close()

    def test_wal_reader_keeps_snapshot_without_blocking_results_or_ratings(self):
        self.assertEqual(self.db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        gid = self.make_game()
        reader = self.other_connection()
        reader.execute("BEGIN")
        self.assertEqual(reader.execute("SELECT * FROM games").fetchall(), [])
        cgos.gameover(gid, "B+R", "")
        self.assertFalse(cgos._pending_results)
        cgos.batchRate()
        self.assert_rated_once(gid)
        self.assertEqual(reader.execute("SELECT * FROM games").fetchall(), [])
        reader.rollback()
        self.assertEqual(reader.execute("SELECT res FROM games").fetchall(), [("B+R",)])

    def test_webuild_retries_unchanged_input_after_database_lock(self):
        class StopWebuild(Exception):
            pass

        self.db.execute("PRAGMA journal_mode=DELETE")
        blocker = self.other_connection()
        blocker.execute("BEGIN EXCLUSIVE")
        cfg = cgos.cfg
        directory = Path(cfg.database_state_file).parent
        cfg.web_data_file = str(directory / "dta.cgos")
        cfg.htmlDir = str(directory / "html")
        Path(cfg.web_data_file).write_text("\n")
        html = Path(cfg.htmlDir) / "standings.html"
        connect = sqlite3.connect

        def open_database(*args, **kwargs):
            kwargs["timeout"] = 0
            connection = connect(*args, **kwargs)
            self.addCleanup(connection.close)
            return connection

        cycles = 0

        def next_cycle(delay):
            nonlocal cycles
            cycles += 1
            if cycles == 1:
                self.assertFalse(html.exists())
                blocker.rollback()
            else:
                self.assertTrue(html.exists())
                raise StopWebuild

        script = Path(cgos.__file__).parents[1] / "webuild.py"
        output = io.StringIO()
        with (
            patch("app.config.Configs", return_value=cfg),
            patch.object(cfg, "load"),
            patch("sys.argv", [str(script), "unused.ini"]),
            patch("sqlite3.connect", side_effect=open_database),
            patch("time.sleep", side_effect=next_cycle),
            redirect_stdout(output),
            self.assertRaises(StopWebuild),
        ):
            runpy.run_path(str(script), run_name="__main__")
        self.assertEqual(cycles, 2)
        self.assertIn("will retry: database is locked", output.getvalue())

    async def test_locked_id_commit_leaves_players_waiting_and_round_recovers(self):
        self.db.execute("PRAGMA journal_mode=DELETE")
        reader = self.other_connection()
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM gameid").fetchall()

        with self.assertRaises(sqlite3.OperationalError):
            cgos.match_games(datetime.now(timezone.utc))
        self.assertFalse(cgos.games)
        self.assertFalse(cgos.gme)
        self.assertFalse(cgos._scheduled_game_tasks)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.db.execute("SELECT gid FROM gameid").fetchone()[0], 1)
        for user in cgos.act.values():
            self.assertEqual(user.msg_state, "waiting")
            self.assertEqual(user.gid, 0)
            user.sock.send.assert_not_called()

        reader.rollback()
        with patch.object(cgos, "write_web_data_file"):
            cgos.schedule_games()
        with patch.object(cgos.asyncio, "sleep", new=AsyncMock()):
            await asyncio.gather(*cgos._scheduled_game_tasks)
        game = next(iter(cgos.games.values()))
        self.assertTrue(game.started)
        messages = [call.args[0] for call in cgos.act[game.b].sock.send.call_args_list]
        self.assertEqual(sum(message.startswith("genmove ") for message in messages), 1)
