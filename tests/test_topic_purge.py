import json
import sqlite3
import tarfile
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agentteams_codex.bridge import Journal, snapshot_codex
from agentteams_codex.topic_purge import purge, digest


class TopicPurgeTests(unittest.TestCase):
    @patch.dict("os.environ", {"AGENTTEAMS_STORAGE_PREFIX": ""})
    def test_purge_excludes_other_rooms_and_survives_snapshot_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            sessions = home / "sessions"
            sessions.mkdir(parents=True)
            journal = Journal(root / "journal.json")
            context = SimpleNamespace(lock=threading.Lock(), compacting={}, queued={}, completed={}, failed={})
            bridge = SimpleNamespace(journal=journal, home=home, workspace=root, running={"!old": True},
                                     rooms={}, context=context, room_turns={})
            archive = root / "snapshot.tar.gz"
            bridge.persist_codex = lambda **kw: snapshot_codex(home, archive)
            with closing(sqlite3.connect(home / "state_5.sqlite")) as db, db:
                db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, cwd TEXT)")
                for name in ("old", "main"):
                    room = "!" + name
                    workspace = root / ".rooms" / digest(room)
                    workspace.mkdir(parents=True)
                    db.execute("INSERT INTO threads VALUES (?,?)", (name, str(workspace)))
                    (sessions / f"rollout-{name}.jsonl").write_text(name + "\n")
                    journal.data["rooms"][room] = name
                    journal.data["events"][name] = {"event": {"room_id": room}, "thread_id": name}
            self.assertFalse(purge(bridge, "!old"))
            self.assertTrue((sessions / "rollout-old.jsonl").exists())
            bridge.running.clear()
            with patch.object(bridge, "persist_codex", side_effect=OSError("offline")):
                with self.assertRaises(OSError):
                    purge(bridge, "!old")
            self.assertIn("!old", journal.data["rooms"])
            for _ in range(2):
                self.assertTrue(purge(bridge, "!old"))
            journal.ingest([{"room_id": "!old", "event_id": "late"}], "cursor")
            saved = json.loads(journal.path.read_text())
            self.assertEqual(saved["rooms"], {"!main": "main"})
            self.assertEqual(list(saved["events"]), ["main"])
            self.assertFalse((root / ".rooms" / digest("!old")).exists())
            self.assertTrue((root / ".rooms" / digest("!main")).exists())
            with tarfile.open(archive) as f:
                self.assertNotIn("sessions/rollout-old.jsonl", f.getnames())
                self.assertIn("sessions/rollout-main.jsonl", f.getnames())
                (root / "check.db").write_bytes(f.extractfile("state_5.sqlite").read())
            with closing(sqlite3.connect(root / "check.db")) as db:
                self.assertEqual(db.execute("SELECT id FROM threads").fetchall(), [("main",)])
