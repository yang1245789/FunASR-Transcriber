"""SQLite 状态存储：settings / files / jobs。

- files 以 path 为主键，size+mtime 变化即视为新内容（清空判定缓存，保留人工覆盖）
- jobs 记录每个文件的处理进度，进程重启后可续跑
- settings 存 GUI 配置（NAS 地址、LLM 后端、ASR 参数等）
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time

DEFAULT_DB_NAME = "subfactory_state.db"

STATE_UNKNOWN = "unknown"

JOB_QUEUED = "queued"
JOB_RUNNING = "running"
JOB_DONE = "done"
JOB_FAILED = "failed"
JOB_SKIPPED = "skipped"


def default_db_path():
    override = os.environ.get("SUBFACTORY_DB")
    if override:
        return override
    app_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(app_dir, DEFAULT_DB_NAME)


class Store:
    def __init__(self, path=None):
        self.path = path or default_db_path()
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._init_schema()

    def close(self):
        with self._lock:
            self._conn.close()

    def _init_schema(self):
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS files (
                path        TEXT PRIMARY KEY,
                dir         TEXT NOT NULL DEFAULT '',
                name        TEXT NOT NULL DEFAULT '',
                size        INTEGER NOT NULL DEFAULT 0,
                mtime       INTEGER NOT NULL DEFAULT 0,
                state       TEXT NOT NULL DEFAULT 'unknown',
                reasons     TEXT NOT NULL DEFAULT '[]',
                sidecars    TEXT NOT NULL DEFAULT '[]',
                embedded    TEXT NOT NULL DEFAULT '[]',
                hard_sub    INTEGER NOT NULL DEFAULT 0,
                override    TEXT NOT NULL DEFAULT '',
                duration    REAL,
                probe_error TEXT NOT NULL DEFAULT '',
                srt         TEXT NOT NULL DEFAULT '',
                updated     INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS jobs (
                id       INTEGER PRIMARY KEY AUTOINCREMENT,
                path     TEXT NOT NULL,
                size     INTEGER NOT NULL DEFAULT 0,
                mtime    INTEGER NOT NULL DEFAULT 0,
                status   TEXT NOT NULL DEFAULT 'queued',
                stage    TEXT NOT NULL DEFAULT '',
                progress REAL NOT NULL DEFAULT 0,
                message  TEXT NOT NULL DEFAULT '',
                error    TEXT NOT NULL DEFAULT '',
                srt      TEXT NOT NULL DEFAULT '',
                segments INTEGER NOT NULL DEFAULT 0,
                created  INTEGER NOT NULL DEFAULT 0,
                updated  INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_files_state ON files(state);
            CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
            """
        )
        self._conn.commit()

    # ---------- settings ----------

    def get_setting(self, key, default=None):
        with self._lock:
            row = self._conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row["value"])
        except json.JSONDecodeError:
            return default

    def set_setting(self, key, value):
        with self._lock:
            self._conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value, ensure_ascii=False)),
            )
            self._conn.commit()

    def all_settings(self):
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM settings").fetchall()
        out = {}
        for row in rows:
            try:
                out[row["key"]] = json.loads(row["value"])
            except json.JSONDecodeError:
                continue
        return out

    # ---------- files ----------

    @staticmethod
    def _file_row(row):
        if row is None:
            return None
        data = dict(row)
        for key in ("reasons", "sidecars", "embedded"):
            try:
                data[key] = json.loads(data.get(key) or "[]")
            except json.JSONDecodeError:
                data[key] = []
        data["hard_sub"] = bool(data.get("hard_sub"))
        return data

    def touch_file(self, path, dir_path, name, size, mtime):
        """登记/更新文件；内容变了就清空判定缓存（人工覆盖保留）。"""
        now = int(time.time())
        with self._lock:
            row = self._conn.execute(
                "SELECT size, mtime FROM files WHERE path=?", (path,)).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO files(path, dir, name, size, mtime, updated) VALUES(?,?,?,?,?,?)",
                    (path, dir_path, name, size, mtime, now))
            elif row["size"] != size or row["mtime"] != mtime:
                self._conn.execute(
                    "UPDATE files SET dir=?, name=?, size=?, mtime=?, state='unknown', "
                    "reasons='[]', sidecars='[]', embedded='[]', hard_sub=0, duration=NULL, "
                    "probe_error='', srt='', updated=? WHERE path=?",
                    (dir_path, name, size, mtime, now, path))
            else:
                self._conn.execute(
                    "UPDATE files SET dir=?, name=?, updated=? WHERE path=?",
                    (dir_path, name, now, path))
            self._conn.commit()

    def save_decision(self, path, decision, duration=None, probe_error="", srt=None):
        now = int(time.time())
        with self._lock:
            if srt is None:
                self._conn.execute(
                    "UPDATE files SET state=?, reasons=?, sidecars=?, embedded=?, hard_sub=?, "
                    "duration=COALESCE(?, duration), probe_error=?, updated=? WHERE path=?",
                    (decision.state, json.dumps(decision.reasons, ensure_ascii=False),
                     json.dumps(decision.sidecars, ensure_ascii=False),
                     json.dumps(decision.embedded, ensure_ascii=False),
                     int(decision.hard_sub_unknown), duration, probe_error, now, path))
            else:
                self._conn.execute(
                    "UPDATE files SET state=?, reasons=?, sidecars=?, embedded=?, hard_sub=?, "
                    "duration=COALESCE(?, duration), probe_error=?, srt=?, updated=? WHERE path=?",
                    (decision.state, json.dumps(decision.reasons, ensure_ascii=False),
                     json.dumps(decision.sidecars, ensure_ascii=False),
                     json.dumps(decision.embedded, ensure_ascii=False),
                     int(decision.hard_sub_unknown), duration, probe_error, srt, now, path))
            self._conn.commit()

    def set_override(self, path, override):
        with self._lock:
            self._conn.execute("UPDATE files SET override=?, state='unknown', updated=? WHERE path=?",
                               (override or "", int(time.time()), path))
            self._conn.commit()

    def get_file(self, path):
        with self._lock:
            row = self._conn.execute("SELECT * FROM files WHERE path=?", (path,)).fetchone()
        return self._file_row(row)

    def list_files(self, state=None, prefix=None):
        sql = "SELECT * FROM files WHERE 1=1"
        args = []
        if state:
            sql += " AND state=?"
            args.append(state)
        if prefix:
            sql += " AND (dir=? OR dir LIKE ?)"
            args.extend([prefix.rstrip("/"), prefix.rstrip("/") + "/%"])
        sql += " ORDER BY path"
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [self._file_row(r) for r in rows]

    def count_files(self):
        with self._lock:
            rows = self._conn.execute(
                "SELECT state, COUNT(*) AS n FROM files GROUP BY state").fetchall()
        return {r["state"]: r["n"] for r in rows}

    def forget_missing(self, alive_paths):
        """扫描后清理已经不存在的文件记录。"""
        with self._lock:
            rows = self._conn.execute("SELECT path FROM files").fetchall()
            gone = [r["path"] for r in rows if r["path"] not in alive_paths]
            for path in gone:
                self._conn.execute("DELETE FROM files WHERE path=?", (path,))
            self._conn.commit()
        return len(gone)

    # ---------- jobs ----------

    @staticmethod
    def _job_row(row):
        return dict(row) if row is not None else None

    def add_job(self, path, size=0, mtime=0):
        now = int(time.time())
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO jobs(path, size, mtime, status, created, updated) VALUES(?,?,?,?,?,?)",
                (path, size, mtime, JOB_QUEUED, now, now))
            self._conn.commit()
            return cur.lastrowid

    def update_job(self, job_id, **fields):
        if not fields:
            return
        fields["updated"] = int(time.time())
        columns = ", ".join(f"{k}=?" for k in fields)
        with self._lock:
            self._conn.execute(f"UPDATE jobs SET {columns} WHERE id=?",
                               (*fields.values(), job_id))
            self._conn.commit()

    def get_job(self, job_id):
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return self._job_row(row)

    def list_jobs(self, status=None, limit=500):
        sql = "SELECT * FROM jobs"
        args = []
        if status:
            sql += " WHERE status=?"
            args.append(status)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [self._job_row(r) for r in rows]

    def next_queued(self):
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE status=? ORDER BY id LIMIT 1", (JOB_QUEUED,)).fetchone()
        return self._job_row(row)

    def reset_running(self):
        """进程重启后把上次没跑完的标回排队。"""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE jobs SET status=?, stage='', progress=0, message='上次中断，重新排队', updated=? "
                "WHERE status=?", (JOB_QUEUED, int(time.time()), JOB_RUNNING))
            self._conn.commit()
            return cur.rowcount

    def clear_finished(self):
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM jobs WHERE status IN (?,?,?)",
                (JOB_DONE, JOB_FAILED, JOB_SKIPPED))
            self._conn.commit()
            return cur.rowcount
