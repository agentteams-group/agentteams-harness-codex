"""Permanently remove a single private room's Codex state."""
from contextlib import closing
import hashlib
import os
import re
import shutil
import sqlite3


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _native(home, workspace, threads):
    databases = list(home.glob("*.sqlite"))
    for path in databases:
        if path.is_symlink():
            raise ValueError("unexpected database symlink")
        if path.name.startswith("state_"):
            with closing(sqlite3.connect(path)) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='threads'").fetchone():
                    threads.update(row[0] for row in db.execute(
                        "SELECT id FROM threads WHERE cwd=?", (str(workspace),)))
    if not threads:
        return
    if any(not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", t) for t in threads):
        raise ValueError("invalid thread identity")
    # Never follow a rollout_path supplied by a guest database.
    for directory in ("sessions", "archived_sessions", "shell_snapshots"):
        root = home / directory
        if root.is_symlink():
            raise ValueError("unexpected session symlink")
        for file in root.rglob("*"):
            if file.is_file() and any(file.stem == t or file.stem.endswith("-" + t) for t in threads):
                file.unlink(missing_ok=True)
    for path in databases:
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("PRAGMA secure_delete=ON")
            for table, in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
                if not re.fullmatch(r"[a-zA-Z0-9_]+", table):
                    continue
                columns = {row[1] for row in db.execute(f'PRAGMA table_info("{table}")')}
                keys = {"thread_id", "parent_thread_id", "child_thread_id", "assigned_thread_id"}
                if table == "threads":
                    keys.add("id")
                for key in keys & columns:
                    db.executemany(f'DELETE FROM "{table}" WHERE "{key}"=?', [(t,) for t in threads])


def purge(bridge, room):
    # Match the scheduler's lock order. Do not race a turn or compaction.
    with bridge.context.lock, bridge.journal.lock:
        data = bridge.journal.data
        events = data["events"]
        ids = {key for key, record in events.items() if record["event"].get("room_id") == room}
        if (bridge.running is None or room in bridge.running or room in bridge.room_turns
                or room in bridge.context.compacting or ids.intersection(bridge.running)):
            return False
        key = digest(room)
        workspace = bridge.workspace / ".rooms" / key
        if workspace.parent.is_symlink() or workspace.is_symlink():
            raise ValueError("unexpected workspace symlink")
        threads = {events[i].get("thread_id") for i in ids}
        threads.add(data["rooms"].get(room))
        threads.discard(None)
        if threads.intersection(v for k, v in data["rooms"].items() if k != room and k not in ids):
            raise ValueError("shared thread")
        # Fence late sync before touching the files. Keep journal mappings
        # until the replacement native snapshot has been persisted.
        data.setdefault("purged_topics", {})[key] = True
        bridge.journal.save()
        _native(bridge.home, workspace, threads)
        native = bridge.home / "agentteams-native"
        if native.is_symlink():
            raise ValueError("unexpected native state symlink")
        for event_id in ids:
            (native / (digest(event_id) + ".json")).unlink(missing_ok=True)
        receipts = bridge.home.parent / ".agentteams" / "message-receipts.sqlite"
        if receipts.is_file() and not receipts.is_symlink() and not receipts.parent.is_symlink():
            with closing(sqlite3.connect(receipts)) as db, db:
                for table in ("receipts", "direct_runs"):
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                        db.execute(f"DELETE FROM {table} WHERE room=?", (room,))
        if workspace.exists():
            shutil.rmtree(workspace)
        if os.getenv("AGENTTEAMS_STORAGE_PREFIX"):
            from .bridge import mc
            mc("rm", "--recursive", "--force", bridge.remote_workspace(workspace))
        bridge.persist_codex(include_workspace=False)
        for event_id in ids:
            events.pop(event_id)
            data["rooms"].pop(event_id, None)
        for field in ("rooms", "room_threads", "task_delivery_context"):
            data.get(field, {}).pop(room, None)
        for cache in (bridge.context.queued, bridge.context.completed, bridge.context.failed,
                      bridge.rooms, getattr(bridge, "topic_owners", {})):
            cache.pop(room, None)
        bridge.journal.save()
        return True
