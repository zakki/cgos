import io
import runpy
import sqlite3
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from app import cgos
from app.config import SQLITE_TIMEOUT_SECONDS


class TestConfigConstants(TestCase):
    def test_sqlite_timeout_is_five_seconds(self):
        connection = sqlite3.connect(":memory:", timeout=SQLITE_TIMEOUT_SECONDS)
        self.assertEqual(connection.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
        connection.close()

    def test_server_uses_short_timeout_for_both_databases(self):
        cfg = SimpleNamespace(
            database_state_file=":memory:", game_archive_database=":memory:"
        )
        with patch.multiple(cgos, cfg=cfg, db=None, dbrec=None, create=True):
            cgos.openDatabase()
            for connection in (cgos.db, cgos.dbrec):
                self.addCleanup(connection.close)
                self.assertEqual(
                    connection.execute("PRAGMA busy_timeout").fetchone()[0], 5000
                )

    def test_webuild_uses_the_same_short_database_timeout(self):
        class StopWebuild(Exception):
            pass

        cfg = SimpleNamespace(
            database_state_file=":memory:", htmlDir="unused", web_data_file="unused",
            load=Mock(),
        )
        connect = sqlite3.connect
        connections = []

        def open_database(*args, **kwargs):
            connection = connect(*args, **kwargs)
            self.addCleanup(connection.close)
            connections.append(connection)
            return connection

        script = Path(cgos.__file__).parents[1] / "webuild.py"
        with (
            patch("app.config.Configs", return_value=cfg),
            patch("sys.argv", [str(script), "unused.ini"]),
            patch("sqlite3.connect", side_effect=open_database),
            patch("os.path.getmtime", return_value=0),
            patch("time.sleep", side_effect=StopWebuild),
            redirect_stdout(io.StringIO()),
            self.assertRaises(StopWebuild),
        ):
            runpy.run_path(str(script), run_name="__main__")

        self.assertEqual(len(connections), 1)
        self.assertEqual(
            connections[0].execute("PRAGMA busy_timeout").fetchone()[0], 5000
        )
