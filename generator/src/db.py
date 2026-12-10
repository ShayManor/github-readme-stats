"""Generator's two SQLite DBs: settings.db (settings + jobs + enrollments) and widgets.db (svg cache).

All access goes through this module so a future Postgres swap is local to here.
Both DBs are opened with WAL mode.
"""
import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Optional

from . import config

SETTINGS_DB_PATH = config.SETTINGS_DB_PATH
WIDGETS_DB_PATH = config.WIDGETS_DB_PATH
ANALYTICS_DB_PATH = config.ANALYTICS_DB_PATH

_SETTINGS_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    username                  TEXT PRIMARY KEY,
    settings_json             TEXT NOT NULL,
    settings_hash             TEXT NOT NULL,
    enrolled_at               TEXT NOT NULL,
    last_fetcher_payload_hash TEXT,
    manual_refresh_used       INTEGER DEFAULT 0,
    last_requested_at         TEXT NOT NULL,
    edit_token_hash           TEXT,
    github_id                 INTEGER,
    github_avatar_url         TEXT
);
CREATE TABLE IF NOT EXISTS enrollments_daily (
    day   TEXT PRIMARY KEY,
    count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,
    username   TEXT NOT NULL,
    status     TEXT NOT NULL,
    attempts   INTEGER DEFAULT 0,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_pending ON jobs(status, created_at);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS user_streaks (
    username         TEXT PRIMARY KEY,
    current_streak   INTEGER NOT NULL DEFAULT 0,
    current_start    TEXT NOT NULL DEFAULT '',
    last_active_date TEXT NOT NULL DEFAULT '',
    max_streak       INTEGER NOT NULL DEFAULT 0,
    max_start        TEXT NOT NULL DEFAULT '',
    max_end          TEXT NOT NULL DEFAULT '',
    updated_at       TEXT NOT NULL
);
"""

_WIDGETS_SCHEMA = """
CREATE TABLE IF NOT EXISTS widgets (
    username      TEXT NOT NULL,
    settings_hash TEXT NOT NULL,
    widget_name   TEXT NOT NULL,
    svg           TEXT NOT NULL,
    built_at      TEXT NOT NULL,
    PRIMARY KEY (username, settings_hash, widget_name)
);
CREATE TABLE IF NOT EXISTS current_widget (
    username      TEXT PRIMARY KEY,
    settings_hash TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS widget_data (
    username      TEXT NOT NULL,
    settings_hash TEXT NOT NULL,
    data_json     TEXT NOT NULL,
    built_at      TEXT NOT NULL,
    PRIMARY KEY (username, settings_hash)
);
CREATE INDEX IF NOT EXISTS idx_widgets_username ON widgets(username);
CREATE INDEX IF NOT EXISTS idx_widget_data_username ON widget_data(username);
"""

_ANALYTICS_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          INTEGER NOT NULL,
    service     TEXT NOT NULL,
    kind        TEXT NOT NULL,
    username    TEXT,
    endpoint    TEXT,
    widget      TEXT,
    status      INTEGER,
    latency_ms  INTEGER NOT NULL,
    cache_hit   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS idx_events_user_ts ON events(username, ts);
CREATE INDEX IF NOT EXISTS idx_events_endpoint_ts ON events(endpoint, ts);

-- Per-day aggregates that outlive the events table. Events are pruned at
-- ANALYTICS_RETENTION_DAYS (14d default), but the dev dashboard's growth
-- chart needs per-day/per-week numbers going back further. analytics.py's
-- rollup writes one row per day with the request count and the set of
-- unique usernames (as JSON, so weekly uniques can be computed by union).
CREATE TABLE IF NOT EXISTS daily_stats (
    day         TEXT PRIMARY KEY,
    requests    INTEGER NOT NULL,
    users_json  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.utcnow().isoformat(timespec="seconds") + "Z"


def _today() -> str:
    return datetime.utcnow().strftime("%Y-%m-%d")


def _open(path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


@contextmanager
def _settings_conn():
    conn = _open(SETTINGS_DB_PATH)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def _widgets_conn():
    conn = _open(WIDGETS_DB_PATH)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def analytics_conn():
    conn = _open(ANALYTICS_DB_PATH)
    try:
        yield conn
    finally:
        conn.close()


def init_analytics_db() -> None:
    with analytics_conn() as c:
        c.executescript(_ANALYTICS_SCHEMA)
        c.commit()


def init_dbs() -> None:
    with _settings_conn() as c:
        c.executescript(_SETTINGS_SCHEMA)
        # Additive migration for DBs created before the auth rollout.
        cols = {r["name"] for r in c.execute("PRAGMA table_info(users)").fetchall()}
        if "edit_token_hash" not in cols:
            c.execute("ALTER TABLE users ADD COLUMN edit_token_hash TEXT")
        if "github_id" not in cols:
            c.execute("ALTER TABLE users ADD COLUMN github_id INTEGER")
        if "github_avatar_url" not in cols:
            c.execute("ALTER TABLE users ADD COLUMN github_avatar_url TEXT")
        c.commit()
    with _widgets_conn() as c:
        c.executescript(_WIDGETS_SCHEMA)
        c.commit()
    init_analytics_db()


def settings_hash(settings: dict) -> str:
    canonical = json.dumps(settings, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---- settings / enrollment ----

def enroll(username: str, defaults: dict,
           github_id: int | None = None,
           github_avatar_url: str | None = None,
           enqueue_build: bool = True) -> dict:
    """Insert a settings row if missing, bump the daily counter, optionally
    enqueue a build.

    `enqueue_build=False` is used by the OAuth callback so the build job is
    only added to the queue *after* the fetcher has actually fetched the
    user (via the /internal/data-ready callback). Without this, the worker
    would pop a build job for a user the fetcher hasn't seen yet and either
    block on a synchronous GitHub fetch or retry-fail until cron.

    Idempotent: calling again for an existing user refreshes
    github_avatar_url. Returns {"job_id": int|None}.
    """
    sh = settings_hash(defaults)
    now = _now()
    with _settings_conn() as c:
        cur_ins = c.execute(
            """INSERT INTO users(username, settings_json, settings_hash, enrolled_at,
                                 last_requested_at, github_id, github_avatar_url)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(username) DO NOTHING""",
            (username, json.dumps(defaults), sh, now, now, github_id, github_avatar_url),
        )
        inserted = cur_ins.rowcount == 1
        if not inserted and (github_id is not None or github_avatar_url is not None):
            c.execute(
                "UPDATE users SET github_id=COALESCE(?, github_id), "
                "github_avatar_url=COALESCE(?, github_avatar_url) WHERE username=?",
                (github_id, github_avatar_url, username),
            )
        if inserted:
            c.execute(
                """INSERT INTO enrollments_daily(day, count) VALUES (?, 1)
                   ON CONFLICT(day) DO UPDATE SET count = count + 1""",
                (_today(),),
            )
        job_id: int | None = None
        if enqueue_build:
            cur = c.execute(
                """INSERT INTO jobs(kind, username, status, created_at, updated_at)
                   VALUES ('build', ?, 'pending', ?, ?)""",
                (username, now, now),
            )
            job_id = cur.lastrowid
        c.commit()
        return {"job_id": job_id}


def enrollments_today() -> int:
    with _settings_conn() as c:
        row = c.execute("SELECT count FROM enrollments_daily WHERE day=?", (_today(),)).fetchone()
        return row["count"] if row else 0


def enrollments_last_hour() -> int:
    """Enrollments in the trailing 60 minutes. Reads `users.enrolled_at`
    directly (ISO-8601 Zulu, so lexicographic order is chronological) rather
    than keeping a second counter table."""
    cutoff = (datetime.utcnow() - timedelta(hours=1)).isoformat(timespec="seconds") + "Z"
    with _settings_conn() as c:
        row = c.execute(
            "SELECT COUNT(*) AS n FROM users WHERE enrolled_at >= ?", (cutoff,)
        ).fetchone()
        return row["n"] if row else 0


def enrollment_rank(username: str) -> Optional[int]:
    """1-based position in overall enrollment order by enrolled_at. Used by
    tag rules that reward early users (e.g. the 'founder' tag).

    Usernames are persisted lowercased by `enroll()`, but callers may pass the
    GitHub-returned login (which preserves the original casing). Normalize
    here so a mixed-case lookup doesn't silently miss the row.
    """
    if not username:
        return None
    key = username.lower()
    with _settings_conn() as c:
        row = c.execute("SELECT enrolled_at FROM users WHERE username=?", (key,)).fetchone()
        if row is None:
            return None
        return c.execute(
            "SELECT COUNT(*) FROM users WHERE enrolled_at <= ?", (row["enrolled_at"],)
        ).fetchone()[0]


def get_settings(username: str) -> Optional[dict]:
    with _settings_conn() as c:
        row = c.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    if row is None:
        return None
    return {
        "settings": json.loads(row["settings_json"]),
        "settings_hash": row["settings_hash"],
        "manual_refresh_used": row["manual_refresh_used"],
        "last_fetcher_payload_hash": row["last_fetcher_payload_hash"],
        "enrolled_at": row["enrolled_at"],
    }


def update_settings(username: str, new_settings: dict) -> int:
    """Updates settings + enqueues rebuild. Returns job_id."""
    sh = settings_hash(new_settings)
    now = _now()
    with _settings_conn() as c:
        c.execute(
            "UPDATE users SET settings_json=?, settings_hash=? WHERE username=?",
            (json.dumps(new_settings), sh, username),
        )
        cur = c.execute(
            """INSERT INTO jobs(kind, username, status, created_at, updated_at)
               VALUES ('build', ?, 'pending', ?, ?)""",
            (username, now, now),
        )
        c.commit()
        return cur.lastrowid


def mark_manual_refresh(username: str) -> bool:
    """Sets manual_refresh_used=1 only if it was 0. Returns True if successfully flipped."""
    with _settings_conn() as c:
        cur = c.execute(
            "UPDATE users SET manual_refresh_used=1 WHERE username=? AND manual_refresh_used=0",
            (username,),
        )
        c.commit()
        return cur.rowcount == 1


def touch_last_requested(username: str) -> None:
    with _settings_conn() as c:
        c.execute("UPDATE users SET last_requested_at=? WHERE username=?", (_now(), username))
        c.commit()


def list_enrolled() -> list[str]:
    with _settings_conn() as c:
        return [r["username"] for r in c.execute("SELECT username FROM users").fetchall()]


def set_last_fetcher_hash(username: str, h: str) -> None:
    with _settings_conn() as c:
        c.execute("UPDATE users SET last_fetcher_payload_hash=? WHERE username=?", (h, username))
        c.commit()


def get_user_streak(username: str) -> Optional[dict]:
    """Return the persisted streak row for a user, or None if never written."""
    with _settings_conn() as c:
        row = c.execute(
            "SELECT * FROM user_streaks WHERE username=?", (username,)
        ).fetchone()
    if row is None:
        return None
    return {
        "current_streak":   row["current_streak"],
        "current_start":    row["current_start"],
        "last_active_date": row["last_active_date"],
        "max_streak":       row["max_streak"],
        "max_start":        row["max_start"],
        "max_end":          row["max_end"],
        "updated_at":       row["updated_at"],
    }


def put_user_streak(username: str, streak: dict) -> None:
    """UPSERT the streak row for a user. Caller supplies the merged values."""
    now = _now()
    with _settings_conn() as c:
        c.execute(
            """INSERT INTO user_streaks(
                   username, current_streak, current_start, last_active_date,
                   max_streak, max_start, max_end, updated_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(username) DO UPDATE SET
                   current_streak=excluded.current_streak,
                   current_start=excluded.current_start,
                   last_active_date=excluded.last_active_date,
                   max_streak=excluded.max_streak,
                   max_start=excluded.max_start,
                   max_end=excluded.max_end,
                   updated_at=excluded.updated_at""",
            (
                username,
                int(streak.get("current_streak", 0)),
                streak.get("current_start", ""),
                streak.get("last_active_date", ""),
                int(streak.get("max_streak", 0)),
                streak.get("max_start", ""),
                streak.get("max_end", ""),
                now,
            ),
        )
        c.commit()


def set_github_profile(username: str, github_id: int, github_avatar_url: str) -> None:
    with _settings_conn() as c:
        c.execute(
            "UPDATE users SET github_id=?, github_avatar_url=? WHERE username=?",
            (github_id, github_avatar_url, username),
        )
        c.commit()


# ---- jobs ----

def enqueue_build(username: str) -> int:
    now = _now()
    with _settings_conn() as c:
        cur = c.execute(
            """INSERT INTO jobs(kind, username, status, created_at, updated_at)
               VALUES ('build', ?, 'pending', ?, ?)""",
            (username, now, now),
        )
        c.commit()
        return cur.lastrowid


def has_open_build(username: str) -> bool:
    """True if the user has a pending or running build job. Used by callers
    that want enqueue idempotency without taking on the SQL themselves."""
    with _settings_conn() as c:
        row = c.execute(
            """SELECT 1 FROM jobs
               WHERE username=? AND kind='build' AND status IN ('pending', 'running')
               LIMIT 1""",
            (username,),
        ).fetchone()
        return row is not None


def enqueue_build_all() -> int:
    """Enqueue a 'build' job for every enrolled user that doesn't already
    have one pending. Returns the number inserted. Idempotent — safe to
    call from whichever generator container boots first after a deploy.
    """
    now = _now()
    with _settings_conn() as c:
        c.execute("BEGIN IMMEDIATE")
        cur = c.execute(
            """INSERT INTO jobs(kind, username, status, created_at, updated_at)
               SELECT 'build', u.username, 'pending', ?, ?
               FROM users u
               WHERE NOT EXISTS (
                   SELECT 1 FROM jobs j
                   WHERE j.username = u.username
                     AND j.kind = 'build'
                     AND j.status IN ('pending', 'running')
               )""",
            (now, now),
        )
        inserted = cur.rowcount or 0
        c.commit()
        return inserted


def claim_build_version(version: str) -> bool:
    """Atomically stamp the 'widgets_built_version' meta row. Returns True
    iff this call changed it (the caller should then enqueue rebuilds);
    False if it already matched — i.e. another container on this host
    already claimed this deploy.

    Uses BEGIN IMMEDIATE so racing generator/worker/cron containers
    serialize and only one observes the change.
    """
    if not version:
        return False
    with _settings_conn() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            "SELECT value FROM meta WHERE key='widgets_built_version'"
        ).fetchone()
        if row and row["value"] == version:
            c.commit()
            return False
        c.execute(
            """INSERT INTO meta(key, value) VALUES('widgets_built_version', ?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
            (version,),
        )
        c.commit()
        return True


def pending_job_count() -> int:
    """Depth of the build queue. Used as backpressure so bursts of
    enroll/PATCH don't blow up SQLite when the worker is behind."""
    with _settings_conn() as c:
        row = c.execute("SELECT COUNT(*) AS n FROM jobs WHERE status='pending'").fetchone()
        return int(row["n"]) if row else 0


def claim_next_job() -> Optional[dict]:
    now = _now()
    with _settings_conn() as c:
        # A pending job whose updated_at is in the future is backing off
        # (see fail_job's delay_s) and is not claimable yet.
        row = c.execute(
            "SELECT * FROM jobs WHERE status='pending' AND updated_at <= ? ORDER BY created_at LIMIT 1",
            (now,),
        ).fetchone()
        if row is None:
            return None
        c.execute("UPDATE jobs SET status='running', updated_at=?, attempts=attempts+1 WHERE id=?",
                  (now, row["id"]))
        c.commit()
        return {"id": row["id"], "username": row["username"], "kind": row["kind"],
                "status": "running", "attempts": row["attempts"] + 1}


def complete_job(job_id: int) -> None:
    with _settings_conn() as c:
        c.execute("UPDATE jobs SET status='done', updated_at=? WHERE id=?", (_now(), job_id))
        c.commit()


def fail_job(job_id: int, err: str, retry: bool, delay_s: float = 0) -> None:
    status = "pending" if retry else "failed"
    when = _now()
    if retry and delay_s > 0:
        when = (datetime.utcnow() + timedelta(seconds=delay_s)).isoformat(timespec="seconds") + "Z"
    with _settings_conn() as c:
        c.execute("UPDATE jobs SET status=?, last_error=?, updated_at=? WHERE id=?",
                  (status, err, when, job_id))
        c.commit()


def reclaim_stuck_jobs(older_than_minutes: int) -> int:
    cutoff = (datetime.utcnow() - timedelta(minutes=older_than_minutes)).isoformat(timespec="seconds") + "Z"
    with _settings_conn() as c:
        cur = c.execute(
            "UPDATE jobs SET status='pending', updated_at=? WHERE status='running' AND updated_at < ?",
            (_now(), cutoff),
        )
        c.commit()
        return cur.rowcount


# ---- widgets ----

def put_widgets(username: str, hash_: str, widgets: dict[str, str]) -> None:
    """Insert widget rows for this (user, hash) and flip current_widget to point at it."""
    now = _now()
    with _widgets_conn() as c:
        for name, svg in widgets.items():
            c.execute(
                """INSERT INTO widgets(username, settings_hash, widget_name, svg, built_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(username, settings_hash, widget_name) DO UPDATE SET
                       svg = excluded.svg, built_at = excluded.built_at""",
                (username, hash_, name, svg, now),
            )
        # A section this build did not produce must not keep its old SVG.
        c.execute(
            f"""DELETE FROM widgets WHERE username=? AND settings_hash=?
                AND widget_name NOT IN ({",".join("?" * len(widgets))})""",
            (username, hash_, *widgets),
        )
        c.execute(
            """INSERT INTO current_widget(username, settings_hash, updated_at)
               VALUES (?, ?, ?)
               ON CONFLICT(username) DO UPDATE SET settings_hash=excluded.settings_hash, updated_at=excluded.updated_at""",
            (username, hash_, now),
        )
        c.commit()


def get_current_widget_hash(username: str) -> Optional[str]:
    """The settings_hash that current_widget points at (or None if nothing
    has been prefetched/rendered yet). Distinct from users.settings_hash,
    which is the hash of the *currently configured* settings."""
    with _widgets_conn() as c:
        row = c.execute(
            "SELECT settings_hash FROM current_widget WHERE username=?",
            (username,),
        ).fetchone()
    return row["settings_hash"] if row else None


def point_current_widget(username: str, hash_: str) -> None:
    """Flip the current_widget pointer to a settings_hash. Used by the
    prefetch worker (which writes only widget_data, not SVG rows) and by
    the render path (which writes both, but calls this too for clarity)."""
    now = _now()
    with _widgets_conn() as c:
        c.execute(
            """INSERT INTO current_widget(username, settings_hash, updated_at)
               VALUES (?, ?, ?)
               ON CONFLICT(username) DO UPDATE SET settings_hash=excluded.settings_hash, updated_at=excluded.updated_at""",
            (username, hash_, now),
        )
        c.commit()


def get_current_widget(username: str, widget_name: str) -> Optional[str]:
    with _widgets_conn() as c:
        row = c.execute(
            """SELECT w.svg FROM widgets w
               JOIN current_widget cw ON cw.username=w.username AND cw.settings_hash=w.settings_hash
               WHERE w.username=? AND w.widget_name=?""",
            (username, widget_name),
        ).fetchone()
    return row["svg"] if row else None


def put_widget_data(username: str, hash_: str, data: dict) -> None:
    """Store computed widget data for client-side rendering. Keyed to the
    same (username, settings_hash) that widgets are — the worker writes both
    in the same build pass."""
    now = _now()
    with _widgets_conn() as c:
        c.execute(
            """INSERT INTO widget_data(username, settings_hash, data_json, built_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(username, settings_hash) DO UPDATE SET
                   data_json = excluded.data_json, built_at = excluded.built_at""",
            (username, hash_, json.dumps(data, separators=(",", ":")), now),
        )
        c.commit()


def get_current_widget_data(username: str) -> Optional[dict]:
    """Returns {'data': <dict>, 'settings_hash': str} for the pointer in
    current_widget, or None if nothing is built yet."""
    with _widgets_conn() as c:
        row = c.execute(
            """SELECT wd.data_json, wd.settings_hash FROM widget_data wd
               JOIN current_widget cw ON cw.username=wd.username AND cw.settings_hash=wd.settings_hash
               WHERE wd.username=?""",
            (username,),
        ).fetchone()
    if row is None:
        return None
    return {"data": json.loads(row["data_json"]), "settings_hash": row["settings_hash"]}


def lru_trim(username: str, keep: int) -> int:
    """Keep only the N newest settings_hashes per user; delete older rows."""
    with _widgets_conn() as c:
        hashes = [r["settings_hash"] for r in c.execute(
            """SELECT settings_hash, MAX(built_at) AS latest FROM widgets
               WHERE username=? GROUP BY settings_hash ORDER BY latest DESC""",
            (username,),
        ).fetchall()]
        to_delete = hashes[keep:]
        if not to_delete:
            return 0
        placeholders = ",".join("?" * len(to_delete))
        cur = c.execute(
            f"DELETE FROM widgets WHERE username=? AND settings_hash IN ({placeholders})",
            (username, *to_delete),
        )
        c.execute(
            f"DELETE FROM widget_data WHERE username=? AND settings_hash IN ({placeholders})",
            (username, *to_delete),
        )
        c.commit()
        return cur.rowcount
