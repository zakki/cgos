import json
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest import TestCase


class TestLogRetention(TestCase):
    def rotate(self, backup_count=None):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name) / "logs'quoted"
        directory.mkdir()
        logfile = directory / "cgos_server.log"
        logfile.write_text("current log\n")
        old_archives = []
        for hour in range(4):
            archive = directory / f"cgos_server.log.1999-01-01_{hour:02d}"
            archive.write_text("old log\n")
            old_archives.append(archive.name)

        config = Path(__file__).resolve().parents[1] / "log.ini"
        # fileConfig changes and closes global handlers, so exercise the actual
        # configuration in a child process without touching the operator's logs.
        script = """
import configparser
import json
import logging
import logging.config
from logging.handlers import TimedRotatingFileHandler
import sys

config = configparser.ConfigParser()
config.read(sys.argv[1])
section = config['handler_fileHandler']
section['args'] = section.get('args', raw=True).replace(
    '"./logs/cgos_server.log"', repr(sys.argv[2])
)
if sys.argv[3] != 'default':
    section['backup_count'] = sys.argv[3]
logging.config.fileConfig(config)
handler = next(h for h in logging.getLogger().handlers
               if isinstance(h, TimedRotatingFileHandler))
handler.doRollover()
print(json.dumps({'when': handler.when, 'interval': handler.interval,
                  'backup_count': handler.backupCount}))
logging.shutdown()
"""
        result = subprocess.run(
            [
                sys.executable, "-c", script, str(config), str(logfile),
                "default" if backup_count is None else str(backup_count),
            ],
            check=True, capture_output=True, text=True, timeout=10,
        )
        settings = json.loads(result.stdout)
        archives = sorted(directory.glob("cgos_server.log.*"))
        return settings, archives, old_archives

    def test_default_keeps_hourly_rotation_and_all_archives(self):
        settings, archives, old_archives = self.rotate()
        self.assertEqual(settings, {"when": "H", "interval": 3600, "backup_count": 0})
        self.assertEqual(len(archives), 5)
        self.assertTrue(set(old_archives).issubset({path.name for path in archives}))

    def test_positive_count_keeps_only_newest_archives(self):
        settings, archives, old_archives = self.rotate(2)
        self.assertEqual(settings["backup_count"], 2)
        self.assertEqual(len(archives), 2)
        self.assertEqual(archives[0].name, old_archives[-1])
        self.assertEqual(archives[1].read_text(), "current log\n")

    def test_explicit_zero_disables_archive_deletion(self):
        settings, archives, old_archives = self.rotate(0)
        self.assertEqual(settings["backup_count"], 0)
        self.assertEqual(len(archives), 5)
        self.assertTrue(set(old_archives).issubset({path.name for path in archives}))
