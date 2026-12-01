"""Rate-limit counters kept in their own small SQLite file, so they survive a reload and every worker process
shares them.

Each counted hit is one row: (key, kind, tail, time). `key` is the whole key as JSON; `kind` and `tail` are its first
and last parts, so all of one username's login counters can be cleared at once. Checking a limit and recording the
hit happen in one IMMEDIATE transaction, so two processes can't both slip under a limit.

It's a separate file from the main database so these frequent, throwaway writes never wait on (or hold up) a
trade's lock, and it runs with synchronous=OFF: losing the last few hits in a power cut doesn't matter.
If the file can't be used at all, limits fail open (the request is allowed) and the error is logged: rate
limiting must never take the site down.
"""
import json
import logging
import os
import sqlite3
import threading
import time

log = logging.getLogger("mams")

MAX_WINDOW = 3600     # the longest window any limit uses; older hits are pruned
PRUNE_EVERY = 60      # seconds between prunes (per process)

_local = threading.local()
_prune_lock = threading.Lock()
_last_prune = {}


def _encode(key):
    parts = list(key) if isinstance(key, (tuple, list)) else [key]
    return json.dumps(parts, default=str), str(parts[0]), str(parts[-1])


def _conn(path):
    conns = getattr(_local, "conns", None)
    if conns is None:
        conns = _local.conns = {}
    db = conns.get(path)
    if db is None:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        db = sqlite3.connect(path, isolation_level=None, timeout=5, check_same_thread=False)
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("PRAGMA synchronous = OFF")
        db.execute("CREATE TABLE IF NOT EXISTS hits (k TEXT NOT NULL, kind TEXT NOT NULL, tail TEXT NOT NULL, "
                   "t REAL NOT NULL)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_hits_key ON hits(k, t)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_hits_tail ON hits(tail, kind)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_hits_time ON hits(t)")
        conns[path] = db
    return db


def _maybe_prune(db, path, now):
    with _prune_lock:
        if now - _last_prune.get(path, 0) < PRUNE_EVERY:
            return
        _last_prune[path] = now
    db.execute("DELETE FROM hits WHERE t < ?", (now - MAX_WINDOW,))


def hit(path, key, limit, window):
    """Count a hit on `key` unless it already has `limit` hits in the last `window` seconds.
    Returns True if limited (the hit is not counted then)."""
    now = time.time()
    k, kind, tail = _encode(key)
    try:
        db = _conn(path)
        db.execute("BEGIN IMMEDIATE")
        try:
            n = db.execute("SELECT COUNT(*) FROM hits WHERE k = ? AND t > ?", (k, now - window)).fetchone()[0]
            limited = n >= limit
            if not limited:
                db.execute("INSERT INTO hits (k, kind, tail, t) VALUES (?, ?, ?, ?)", (k, kind, tail, now))
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
        _maybe_prune(db, path, now)
        return limited
    except sqlite3.Error:
        log.exception("rate limit store failed; allowing the request")
        return False


def count(path, key, window):
    """Hits on `key` in the last `window` seconds."""
    try:
        return _conn(path).execute("SELECT COUNT(*) FROM hits WHERE k = ? AND t > ?",
                                   (_encode(key)[0], time.time() - window)).fetchone()[0]
    except sqlite3.Error:
        log.exception("rate limit store failed")
        return 0


def last(path, keys):
    """The time of the most recent hit on any of `keys` (0 if none)."""
    try:
        db = _conn(path)
        return max((db.execute("SELECT MAX(t) FROM hits WHERE k = ?", (_encode(k)[0],)).fetchone()[0] or 0.0
                    for k in keys), default=0.0)
    except sqlite3.Error:
        log.exception("rate limit store failed")
        return 0.0


def reset(path, keys, now=None):
    """Make each key's history exactly one hit at `now` (a cooldown that starts now)."""
    now = time.time() if now is None else now
    try:
        db = _conn(path)
        db.execute("BEGIN IMMEDIATE")
        for key in keys:
            k, kind, tail = _encode(key)
            db.execute("DELETE FROM hits WHERE k = ?", (k,))
            db.execute("INSERT INTO hits (k, kind, tail, t) VALUES (?, ?, ?, ?)", (k, kind, tail, now))
        db.execute("COMMIT")
    except sqlite3.Error:
        log.exception("rate limit store failed")


def clear(path, kinds, tail):
    """Forget every key whose first part is in `kinds` and whose last part is `tail`."""
    try:
        db = _conn(path)
        marks = ",".join("?" * len(kinds))
        db.execute(f"DELETE FROM hits WHERE tail = ? AND kind IN ({marks})", (str(tail), *kinds))
    except sqlite3.Error:
        log.exception("rate limit store failed")


def keys(path):
    """Every key with a stored hit, decoded (for tests and admin views)."""
    return [tuple(json.loads(r[0])) for r in _conn(path).execute("SELECT DISTINCT k FROM hits")]


def clear_all(path):
    _conn(path).execute("DELETE FROM hits")


def age(path, seconds):
    """Pretend every stored hit happened `seconds` earlier (for tests)."""
    _conn(path).execute("UPDATE hits SET t = t - ?", (seconds,))
