"""Local, single-writer receipt log. No message bodies, model output or tokens."""
from contextlib import contextmanager, closing
import os
from pathlib import Path
import sqlite3
import stat


class Journal:
    def __init__(self, db, instance):
        self.db = db
        self.instance = instance
        db.execute("""CREATE TABLE IF NOT EXISTS receipts (
            instance TEXT, sender TEXT, message TEXT, phase TEXT NOT NULL, iid INTEGER,
            PRIMARY KEY (instance, sender, message))""")

    def state(self, sender, mid):
        row = self.db.execute(
            "SELECT phase, iid FROM receipts WHERE instance=? AND sender=? AND message=?",
            (self.instance, sender, mid)).fetchone()
        return row if row else (None, None)

    def record(self, sender, mid, phase, iid=None):
        # Commit before the next external operation, even if the worker dies.
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO receipts VALUES (?, ?, ?, ?, ?)",
                            (self.instance, sender, mid, phase, iid))


@contextmanager
def locked(directory, root, instance):
    if os.name != "posix" or not directory:
        raise RuntimeError("private server state directory required")
    import fcntl

    path = Path(directory)
    if (not path.is_absolute() or path.resolve(strict=True) != path
            or path.is_relative_to(root.resolve(strict=True))
            or any(os.path.lexists(parent / ".git") for parent in (path, *path.parents))):
        raise RuntimeError("state must be outside Git worktrees and the instance")
    info = path.stat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise RuntimeError("private state directory required")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        name = "mailbox.sqlite3"
        file = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                       0o600, dir_fd=fd)
        try:
            info = os.fstat(file)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
                raise RuntimeError("invalid receipt database")
        finally:
            os.close(file)
        with closing(sqlite3.connect(path / name)) as db:
            db.execute("PRAGMA synchronous=FULL")
            yield Journal(db, instance)
    finally:
        os.close(fd)
