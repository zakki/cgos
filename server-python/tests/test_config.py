import sqlite3
from unittest import TestCase

from app.config import SQLITE_TIMEOUT_SECONDS


class TestConfigConstants(TestCase):
    def test_sqlite_timeout_is_five_seconds(self):
        connection = sqlite3.connect(":memory:", timeout=SQLITE_TIMEOUT_SECONDS)
        self.assertEqual(connection.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
        connection.close()
