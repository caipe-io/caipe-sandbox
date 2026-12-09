"""One fixed sandbox-side entry point for detached MCP execution and bounded output."""

import codecs
from contextlib import suppress
import fcntl
import json
import os
import selectors
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from collections import deque
from pathlib import Path
from uuid import UUID


def output_page(root, cursor):
    empty = dict(
        stdout="", stderr="", next_cursor=cursor, has_more=False, truncated=False
    )
    if (root / "output-unavailable").exists():
        return dict(empty, output_available=False)
    try:
        db = sqlite3.connect((root / "output").as_uri() + "?mode=ro", uri=True)
        try:
            with db:
                db.execute("BEGIN")
                first, last = db.execute(
                    "SELECT min(seq),max(seq) FROM chunks"
                ).fetchone()
                if cursor > (last or 0):
                    return {"invalid_cursor": True}
                result = dict(
                    empty,
                    output_available=True,
                    truncated=bool(first and cursor < first - 1),
                )
                size = 0
                for seq, stream, value in db.execute(
                    "SELECT seq,stream,value FROM chunks WHERE seq>? ORDER BY seq",
                    (cursor,),
                ):
                    count = len(value.encode())
                    if size + count > 65536:
                        break
                    size += count
                    result[stream] += value
                    result["next_cursor"] = seq
                result["has_more"] = result["next_cursor"] < (last or 0)
                return result
        finally:
            db.close()
    except sqlite3.Error:
        return dict(empty, output_available=False)


def supervise(root, body):
    # The inherited lock identifies a live supervisor without trusting a recorded PID.
    lock = int(sys.argv[3])
    try:
        db = sqlite3.connect((root / "output").as_uri() + "?mode=rw", uri=True)
    except sqlite3.Error:
        db = None
    sizes = deque()
    total = seq = 0
    decoders = {
        s: codecs.getincrementaldecoder("utf-8")(errors="replace")
        for s in ("stdout", "stderr")
    }

    def append(stream, data, final):
        nonlocal seq, total
        text = decoders[stream].decode(data, final=final)
        for offset in range(0, len(text), 1024):
            chunk = text[offset : offset + 1024]
            n = len(chunk.encode())
            seq += 1
            total += n
            sizes.append((seq, n))
            db.execute("INSERT INTO chunks VALUES(?,?,?)", (seq, stream, chunk))
        cutoff = None
        while total > body["limit"] or len(sizes) > 4096:
            cutoff, n = sizes.popleft()
            total -= n
        if cutoff is not None:
            db.execute("DELETE FROM chunks WHERE seq<=?", (cutoff,))

    proc = subprocess.Popen(
        [sys.executable, "-u", "-c", body["runner"]],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        proc.stdin.write(
            (json.dumps(body["command"], ensure_ascii=False) + "\n").encode()
        )
        proc.stdin.flush()
        cancelled = False
        with selectors.DefaultSelector() as streams:
            for stream in decoders:
                streams.register(getattr(proc, stream), selectors.EVENT_READ, stream)
            while streams.get_map() or proc.poll() is None:
                if not cancelled and (root / "cancel").exists():
                    try:
                        proc.stdin.write(b'{"action":"cancel"}\n')
                        proc.stdin.flush()
                    except BrokenPipeError:
                        pass
                    cancelled = True
                for key, _ in streams.select(0.1):
                    data = os.read(key.fd, 16384)
                    if not data:
                        streams.unregister(key.fileobj)
                    if db is not None:
                        try:
                            append(key.data, data, not data)
                            db.commit()
                        except sqlite3.Error:
                            # Output loss must not interrupt a running command or discard its exit.
                            db.close()
                            db = None
                            with suppress(FileNotFoundError):
                                (root / "output-unavailable").touch()
        code = proc.wait()
        tmp = root / "exit.tmp"
        tmp.write_text(str(code))
        tmp.replace(root / "exit")
    finally:
        proc.stdin.close()
        if db is not None:
            db.close()
        os.close(lock)


def operate(action, root, body):
    if action == "start":
        remaining = int(body["deadline"] - time.time())
        if remaining <= 0:
            return {"state": "unknown", "output_available": False}
        body["command"]["timeout_seconds"] = min(
            body["command"]["timeout_seconds"], remaining
        )
        # Reclaim abandoned spools on the next launch if the portal could not reach the guest.
        with os.scandir(root.parent) as entries:
            for entry in entries:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                try:
                    stale = Path(entry.path)
                    if (
                        str(UUID(entry.name)) == entry.name
                        and (stale / "retain-until").stat().st_mtime < time.time()
                    ):
                        shutil.rmtree(stale)
                except (ValueError, FileNotFoundError):
                    continue
        root.mkdir(mode=0o700)
        until = body["deadline"] + body["retention"] + 35
        expiry = root / "retain-until"
        expiry.touch()
        os.utime(expiry, (until, until))
        db = sqlite3.connect(root / "output")
        try:
            db.execute(
                "CREATE TABLE chunks (seq INTEGER PRIMARY KEY, stream TEXT, value TEXT)"
            )
        finally:
            db.close()
        with (root / "identity").open("xb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-u",
                    "-c",
                    body.pop("source"),
                    "supervise",
                    root.name,
                    str(lock.fileno()),
                ],
                pass_fds=(lock.fileno(),),
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            proc.stdin.write((json.dumps(body) + "\n").encode())
            proc.stdin.close()
        return {"state": "running"}
    if action == "supervise":
        supervise(root, body)
        return {}
    if action == "forget":
        if root.is_dir():
            shutil.rmtree(root)
        return {}
    if not (root / "identity").is_file():
        return {"state": "unknown", "output_available": False}
    try:
        code = int((root / "exit").read_text())
        result = {"state": "completed", "exit_code": code}
    except FileNotFoundError:
        with (root / "identity").open("rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                # Recheck the terminal result after acquiring the supervisor's lock.
                if (root / "exit").exists():
                    return operate(action, root, body)
                return {"state": "unknown", "output_available": False}
            except BlockingIOError:
                result = {"state": "running"}
                if action == "cancel":
                    (root / "cancel").touch()
    if action == "read":
        result.update(output_page(root, body["cursor"]))
    return result


if __name__ == "__main__":
    os.umask(0o077)
    action, identity = sys.argv[1:3]
    assert str(UUID(identity)) == identity and action in {
        "start",
        "supervise",
        "read",
        "status",
        "cancel",
        "forget",
    }
    base = Path(tempfile.gettempdir()) / f"caipe-mcp-{os.getuid()}"
    base.mkdir(mode=0o700, exist_ok=True)
    st = base.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise PermissionError("Invalid execution spool directory")
    body = json.loads(sys.stdin.readline())
    print(json.dumps(operate(action, base / identity, body)))
