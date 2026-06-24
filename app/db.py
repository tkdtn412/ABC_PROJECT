from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
create table if not exists cameras (
    camera_id text primary key,
    name text not null,
    location text not null default '',
    status text not null default 'online',
    stream_url text,
    settings_json text not null default '{}',
    heartbeat_interval_seconds integer not null default 30,
    last_seen_at text,
    created_at text not null,
    updated_at text not null
);

create table if not exists events (
    id integer primary key autoincrement,
    camera_id text not null,
    label text not null,
    confidence real not null,
    risk text not null,
    status text not null default 'new',
    status_updated_at text,
    status_updated_by_user_id integer,
    details_json text not null default '{}',
    created_at text not null,
    foreign key(camera_id) references cameras(camera_id)
);

create table if not exists users (
    id integer primary key autoincrement,
    email text not null unique,
    display_name text not null default '',
    password_salt text not null,
    password_hash text not null,
    created_at text not null,
    updated_at text not null
);

create table if not exists sessions (
    id integer primary key autoincrement,
    user_id integer not null,
    token_hash text not null unique,
    created_at text not null,
    expires_at text not null,
    revoked_at text,
    foreign key(user_id) references users(id)
);

create table if not exists camera_heartbeats (
    id integer primary key autoincrement,
    camera_id text not null,
    status text not null,
    available integer,
    source text not null default '',
    metadata_json text not null default '{}',
    created_at text not null,
    foreign key(camera_id) references cameras(camera_id)
);

create table if not exists event_status_history (
    id integer primary key autoincrement,
    event_id integer not null,
    from_status text not null,
    to_status text not null,
    actor_user_id integer,
    note text not null default '',
    created_at text not null,
    foreign key(event_id) references events(id)
);
"""

INDEX_SCHEMA = """
create index if not exists idx_events_camera_created_at on events(camera_id, created_at);
create index if not exists idx_events_status_created_at on events(status, created_at);
create index if not exists idx_sessions_token_hash on sessions(token_hash);
create index if not exists idx_sessions_user_active on sessions(user_id, revoked_at, expires_at);
create index if not exists idx_camera_heartbeats_camera_created_at on camera_heartbeats(camera_id, created_at);
create index if not exists idx_camera_heartbeats_available on camera_heartbeats(available);
create index if not exists idx_event_status_history_event_created_at on event_status_history(event_id, created_at);
create index if not exists idx_event_status_history_actor_created_at on event_status_history(actor_user_id, created_at);
"""

_HEARTBEAT_SUMMARY_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_HEARTBEAT_SUMMARY_TTL_SECONDS = 1.0


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _utc_now_dt() -> datetime:
    return datetime.now(timezone.utc)


def _hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _password_hash(password: str, salt: str) -> str:
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), 120_000)
    return digest.hex()


def _public_user(row: sqlite3.Row | dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    data = dict(row)
    return {
        "id": data["id"],
        "email": data["email"],
        "display_name": data.get("display_name", ""),
        "created_at": data["created_at"],
        "updated_at": data["updated_at"],
    }


def _public_session(row: sqlite3.Row | dict[str, Any], session_token: str | None = None) -> dict[str, Any]:
    data = dict(row)
    expires_at = str(data["expires_at"] or "")
    revoked_at = data.get("revoked_at")
    status = "active"
    expires_at_dt = _parse_utc(expires_at)
    if revoked_at:
        status = "revoked"
    elif expires_at_dt is not None and expires_at_dt <= _utc_now_dt():
        status = "expired"
    public = {
        "id": data["id"],
        "user_id": data["user_id"],
        "created_at": data["created_at"],
        "expires_at": expires_at,
        "revoked_at": revoked_at,
        "status": status,
    }
    if session_token is not None:
        public["session_token"] = session_token
    if "is_current_session" in data:
        public["is_current_session"] = bool(data.get("is_current_session"))
    return public


def _parse_utc(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def connect(db_path: str | Path) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    # Frequent camera heartbeats/live-state polling can briefly overlap writes.
    # Give SQLite time to wait instead of throwing transient "database is locked".
    conn.execute("pragma busy_timeout=30000")
    conn.execute("pragma foreign_keys=ON")
    return conn


def init_db(db_path: str | Path) -> None:
    with connect(db_path) as conn:
        conn.execute("pragma journal_mode=WAL")
        conn.execute("pragma synchronous=NORMAL")
        conn.executescript(SCHEMA)
        _migrate_schema(conn)
        conn.executescript(INDEX_SCHEMA)
        conn.commit()


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"pragma table_info({table})").fetchall()}


def _add_missing_columns(conn: sqlite3.Connection, table: str, migrations: dict[str, str]) -> None:
    columns = _table_columns(conn, table)
    for column, statement in migrations.items():
        if column not in columns:
            conn.execute(statement)


def _foreign_key_rows(conn: sqlite3.Connection, table: str) -> list[sqlite3.Row]:
    return conn.execute(f"pragma foreign_key_list({table})").fetchall()


def _has_foreign_key(conn: sqlite3.Connection, table: str, *, source_column: str, target_table: str) -> bool:
    return any(row["from"] == source_column and row["table"] == target_table for row in _foreign_key_rows(conn, table))


def _rebuild_events_without_user_actor_fk(conn: sqlite3.Connection) -> None:
    conn.execute("alter table events rename to events_old_actor_fk")
    conn.execute(
        """
        create table events (
            id integer primary key autoincrement,
            camera_id text not null,
            label text not null,
            confidence real not null,
            risk text not null,
            status text not null default 'new',
            status_updated_at text,
            status_updated_by_user_id integer,
            details_json text not null default '{}',
            created_at text not null,
            foreign key(camera_id) references cameras(camera_id)
        )
        """
    )
    conn.execute(
        """
        insert into events(id, camera_id, label, confidence, risk, status, status_updated_at, status_updated_by_user_id, details_json, created_at)
        select id, camera_id, label, confidence, risk, status, status_updated_at, status_updated_by_user_id, details_json, created_at
        from events_old_actor_fk
        """
    )
    conn.execute("drop table events_old_actor_fk")


def _rebuild_event_status_history_without_user_actor_fk(conn: sqlite3.Connection) -> None:
    conn.execute("alter table event_status_history rename to event_status_history_old_actor_fk")
    conn.execute(
        """
        create table event_status_history (
            id integer primary key autoincrement,
            event_id integer not null,
            from_status text not null,
            to_status text not null,
            actor_user_id integer,
            note text not null default '',
            created_at text not null,
            foreign key(event_id) references events(id)
        )
        """
    )
    conn.execute(
        """
        insert into event_status_history(id, event_id, from_status, to_status, actor_user_id, note, created_at)
        select id, event_id, from_status, to_status, actor_user_id, note, created_at
        from event_status_history_old_actor_fk
        """
    )
    conn.execute("drop table event_status_history_old_actor_fk")


def _migrate_actor_audit_foreign_keys(conn: sqlite3.Connection) -> None:
    """Allow safe external/integrated actor ids without requiring a users row."""
    needs_events_rebuild = _has_foreign_key(
        conn,
        "events",
        source_column="status_updated_by_user_id",
        target_table="users",
    )
    needs_history_rebuild = _has_foreign_key(
        conn,
        "event_status_history",
        source_column="actor_user_id",
        target_table="users",
    )
    if not needs_events_rebuild and not needs_history_rebuild:
        return

    conn.commit()
    conn.execute("pragma foreign_keys=OFF")
    try:
        if needs_events_rebuild:
            _rebuild_events_without_user_actor_fk(conn)
        if needs_history_rebuild:
            _rebuild_event_status_history_without_user_actor_fk(conn)
        violations = conn.execute("pragma foreign_key_check").fetchall()
        if violations:
            raise sqlite3.IntegrityError(f"foreign_key_check_failed: {violations[:5]}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute("pragma foreign_keys=ON")


def _migrate_schema(conn: sqlite3.Connection) -> None:
    """Add columns to existing local SQLite DBs before indexes are created."""
    _add_missing_columns(conn, "cameras", {
        "settings_json": "alter table cameras add column settings_json text not null default '{}'",
        "heartbeat_interval_seconds": "alter table cameras add column heartbeat_interval_seconds integer not null default 30",
        "last_seen_at": "alter table cameras add column last_seen_at text",
    })
    _add_missing_columns(conn, "events", {
        "status": "alter table events add column status text not null default 'new'",
        "status_updated_at": "alter table events add column status_updated_at text",
        "status_updated_by_user_id": "alter table events add column status_updated_by_user_id integer",
        "details_json": "alter table events add column details_json text not null default '{}'",
    })
    _add_missing_columns(conn, "users", {
        "display_name": "alter table users add column display_name text not null default ''",
        "updated_at": "alter table users add column updated_at text not null default ''",
    })
    _add_missing_columns(conn, "sessions", {
        "revoked_at": "alter table sessions add column revoked_at text",
    })
    conn.execute(
        """
        create table if not exists event_status_history (
            id integer primary key autoincrement,
            event_id integer not null,
            from_status text not null,
            to_status text not null,
            actor_user_id integer,
            note text not null default '',
            created_at text not null,
            foreign key(event_id) references events(id)
        )
        """
    )
    _migrate_actor_audit_foreign_keys(conn)


def _camera_from_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if not row:
        return None
    data = dict(row)
    settings_raw = data.pop("settings_json", "{}") or "{}"
    try:
        settings = json.loads(settings_raw)
    except json.JSONDecodeError:
        settings = {}
    if not isinstance(settings, dict):
        settings = {}
    data["settings"] = settings
    data["heartbeat_interval_seconds"] = int(data.get("heartbeat_interval_seconds") or 30)
    return data


def upsert_camera(
    db_path: str | Path,
    *,
    camera_id: str,
    name: str,
    location: str = "",
    status: str = "online",
    stream_url: str | None = None,
    settings: dict[str, Any] | None = None,
    heartbeat_interval_seconds: int | None = None,
) -> dict[str, Any]:
    ts = utc_now()
    interval = max(1, int(heartbeat_interval_seconds or 30))
    settings_json = json.dumps(settings or {}, ensure_ascii=False, sort_keys=True)
    with connect(db_path) as conn:
        conn.execute(
            """
            insert into cameras(camera_id, name, location, status, stream_url, settings_json, heartbeat_interval_seconds, created_at, updated_at)
            values(?, ?, ?, ?, ?, ?, ?, ?, ?)
            on conflict(camera_id) do update set
              name=excluded.name,
              location=excluded.location,
              status=excluded.status,
              stream_url=excluded.stream_url,
              settings_json=excluded.settings_json,
              heartbeat_interval_seconds=excluded.heartbeat_interval_seconds,
              updated_at=excluded.updated_at
            """,
            (camera_id, name, location, status, stream_url, settings_json, interval, ts, ts),
        )
        conn.commit()
    return get_camera(db_path, camera_id) or {}


def update_camera_settings(
    db_path: str | Path,
    *,
    camera_id: str,
    settings: dict[str, Any],
    heartbeat_interval_seconds: int | None = None,
) -> dict[str, Any] | None:
    """Update mutable camera policy/settings without touching stream_url or identity fields."""
    current = get_camera(db_path, camera_id)
    if current is None:
        return None
    merged_settings = dict(current.get("settings") or {})
    merged_settings.update(settings if isinstance(settings, dict) else {})
    ts = utc_now()
    interval = max(1, int(heartbeat_interval_seconds or current.get("heartbeat_interval_seconds") or 30))
    with connect(db_path) as conn:
        conn.execute(
            """
            update cameras set settings_json=?, heartbeat_interval_seconds=?, updated_at=? where camera_id=?
            """,
            (json.dumps(merged_settings, ensure_ascii=False, sort_keys=True), interval, ts, camera_id),
        )
        conn.commit()
    return get_camera(db_path, camera_id)


def update_camera_heartbeat(
    db_path: str | Path,
    *,
    camera_id: str,
    status: str = "online",
) -> dict[str, Any] | None:
    ts = utc_now()
    with connect(db_path) as conn:
        cur = conn.execute(
            "update cameras set status=?, last_seen_at=?, updated_at=? where camera_id=?",
            (status, ts, ts, camera_id),
        )
        conn.commit()
    if cur.rowcount == 0:
        return None
    return get_camera(db_path, camera_id)


def get_camera(db_path: str | Path, camera_id: str) -> dict[str, Any] | None:
    with connect(db_path) as conn:
        row = conn.execute("select * from cameras where camera_id=?", (camera_id,)).fetchone()
    return _camera_from_row(row)


def list_cameras(db_path: str | Path) -> list[dict[str, Any]]:
    with connect(db_path) as conn:
        rows = conn.execute("select * from cameras order by camera_id").fetchall()
    return [_camera_from_row(row) or {} for row in rows]


def create_event(
    db_path: str | Path,
    *,
    camera_id: str,
    label: str,
    confidence: float,
    risk: str,
    status: str = "new",
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ts = utc_now()
    with connect(db_path) as conn:
        cur = conn.execute(
            """
            insert into events(camera_id, label, confidence, risk, status, details_json, created_at)
            values(?, ?, ?, ?, ?, ?, ?)
            """,
            (camera_id, label, float(confidence), risk, status, json.dumps(details or {}, ensure_ascii=False), ts),
        )
        conn.commit()
        if cur.lastrowid is None:
            raise RuntimeError("event insert did not return an id")
        event_id = int(cur.lastrowid)
    return get_event(db_path, event_id) or {}


def get_event(db_path: str | Path, event_id: int) -> dict[str, Any] | None:
    with connect(db_path) as conn:
        row = conn.execute("select * from events where id=?", (event_id,)).fetchone()
    if not row:
        return None
    return _event_from_row(row)


def _event_from_row(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data["details"] = json.loads(data.pop("details_json") or "{}")
    return data


def _heartbeat_from_row(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    try:
        metadata = json.loads(data.pop("metadata_json") or "{}")
    except json.JSONDecodeError:
        metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}
    data["available"] = None if data.get("available") is None else bool(data.get("available"))
    data["metadata"] = metadata
    return data


def record_camera_heartbeat(
    db_path: str | Path,
    *,
    camera_id: str,
    status: str,
    available: bool | None = None,
    source: str = "",
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append one sanitized camera heartbeat/probe history record."""
    ts = utc_now()
    available_value = None if available is None else 1 if available else 0
    with connect(db_path) as conn:
        cur = conn.execute(
            """
            insert into camera_heartbeats(camera_id, status, available, source, metadata_json, created_at)
            values(?, ?, ?, ?, ?, ?)
            """,
            (
                camera_id,
                status,
                available_value,
                source[:80],
                json.dumps(metadata or {}, ensure_ascii=False, sort_keys=True),
                ts,
            ),
        )
        conn.commit()
        if cur.lastrowid is None:
            raise RuntimeError("camera heartbeat insert did not return an id")
        row = conn.execute("select * from camera_heartbeats where id=?", (int(cur.lastrowid),)).fetchone()
    if row is None:
        raise RuntimeError("created camera heartbeat was not found")
    _HEARTBEAT_SUMMARY_CACHE.pop(str(Path(db_path).resolve()), None)
    return _heartbeat_from_row(row)


def list_camera_heartbeats(
    db_path: str | Path,
    *,
    camera_id: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    filters: list[str] = []
    values: list[Any] = []
    if camera_id:
        filters.append("camera_id=?")
        values.append(camera_id)
    where = f" where {' and '.join(filters)}" if filters else ""
    values.append(max(1, min(200, int(limit))))
    with connect(db_path) as conn:
        rows = conn.execute(f"select * from camera_heartbeats{where} order by id desc limit ?", values).fetchall()
    return [_heartbeat_from_row(row) for row in rows]


def get_camera_heartbeat_summary(db_path: str | Path) -> dict[str, Any]:
    cache_key = str(Path(db_path).resolve())
    cached = _HEARTBEAT_SUMMARY_CACHE.get(cache_key)
    now = time.monotonic()
    if cached and now - cached[0] <= _HEARTBEAT_SUMMARY_TTL_SECONDS:
        return dict(cached[1])
    with connect(db_path) as conn:
        total = conn.execute("select count(*) from camera_heartbeats").fetchone()[0]
        unavailable = conn.execute("select count(*) from camera_heartbeats where available=0").fetchone()[0]
        latest = conn.execute("select * from camera_heartbeats order by id desc limit 1").fetchone()
        rows = conn.execute("select camera_id, max(created_at) from camera_heartbeats group by camera_id").fetchall()
    summary = {
        "total": int(total or 0),
        "unavailable": int(unavailable or 0),
        "camera_count": len(rows),
        "latest": _heartbeat_from_row(latest) if latest else None,
    }
    _HEARTBEAT_SUMMARY_CACHE[cache_key] = (now, summary)
    return dict(summary)


def list_events(
    db_path: str | Path,
    limit: int = 50,
    *,
    camera_id: str | None = None,
    status: str | None = None,
    unresolved_only: bool = False,
    created_before: str | None = None,
) -> list[dict[str, Any]]:
    filters: list[str] = []
    values: list[Any] = []
    if camera_id:
        filters.append("camera_id=?")
        values.append(camera_id)
    if status:
        filters.append("status=?")
        values.append(status)
    if unresolved_only:
        filters.append("status!='resolved'")
    if created_before:
        filters.append("created_at<?")
        values.append(created_before)
    where = f" where {' and '.join(filters)}" if filters else ""
    values.append(int(limit))
    with connect(db_path) as conn:
        rows = conn.execute(f"select * from events{where} order by id desc limit ?", values).fetchall()
    return [_event_from_row(row) for row in rows]


def get_camera_event_summary(db_path: str | Path) -> list[dict[str, Any]]:
    """Return per-camera event aggregates without event details or private fields."""
    with connect(db_path) as conn:
        cameras = conn.execute(
            """
            select camera_id, name, status, last_seen_at
            from cameras
            order by camera_id
            """
        ).fetchall()
        grouped_events = conn.execute(
            """
            select camera_id, status, risk, count(*) as count
            from events
            group by camera_id, status, risk
            """
        ).fetchall()
        latest_events = conn.execute(
            """
            select events.*
            from events
            join (
                select camera_id, max(id) as latest_id
                from events
                group by camera_id
            ) latest on latest.latest_id = events.id
            """
        ).fetchall()

    summaries: dict[str, dict[str, Any]] = {}
    for camera in cameras:
        summaries[str(camera["camera_id"])] = {
            "camera_id": camera["camera_id"],
            "name": camera["name"],
            "camera_status": camera["status"],
            "last_seen_at": camera["last_seen_at"],
            "event_count": 0,
            "unresolved_count": 0,
            "status_counts": {"new": 0, "acknowledged": 0, "resolved": 0, "unknown": 0},
            "risk_counts": {"high": 0, "medium": 0, "low": 0, "none": 0, "unknown": 0},
            "latest_event": None,
        }
    for row in grouped_events:
        camera_id = str(row["camera_id"] or "")
        if camera_id not in summaries:
            summaries[camera_id] = {
                "camera_id": camera_id,
                "name": camera_id,
                "camera_status": "unknown",
                "last_seen_at": None,
                "event_count": 0,
                "unresolved_count": 0,
                "status_counts": {"new": 0, "acknowledged": 0, "resolved": 0, "unknown": 0},
                "risk_counts": {"high": 0, "medium": 0, "low": 0, "none": 0, "unknown": 0},
                "latest_event": None,
            }
        summary = summaries[camera_id]
        count = int(row["count"] or 0)
        status = str(row["status"] or "unknown")
        risk = str(row["risk"] or "unknown")
        status_key = status if status in summary["status_counts"] else "unknown"
        risk_key = risk if risk in summary["risk_counts"] else "unknown"
        summary["event_count"] += count
        summary["status_counts"][status_key] += count
        summary["risk_counts"][risk_key] += count
        if status_key != "resolved":
            summary["unresolved_count"] += count
    for event in latest_events:
        parsed = _event_from_row(event)
        camera_id = str(parsed.get("camera_id") or "")
        if camera_id in summaries:
            summaries[camera_id]["latest_event"] = {
                "id": parsed.get("id"),
                "camera_id": parsed.get("camera_id", ""),
                "label": parsed.get("label", ""),
                "confidence": parsed.get("confidence", 0.0),
                "risk": parsed.get("risk", "unknown"),
                "status": parsed.get("status", "unknown"),
                "status_updated_at": parsed.get("status_updated_at"),
                "status_updated_by_user_id": parsed.get("status_updated_by_user_id"),
                "created_at": parsed.get("created_at", ""),
            }
    return list(summaries.values())


def update_event_status(
    db_path: str | Path,
    *,
    event_id: int,
    status: str,
    actor_user_id: int | None = None,
    note: str = "",
) -> dict[str, Any] | None:
    """Update an event workflow status using a small allow-list and forward-only transitions."""
    normalized_status = str(status or "").strip().lower()
    if normalized_status not in {"new", "acknowledged", "resolved"}:
        return None
    current = get_event(db_path, int(event_id))
    if current is None:
        return None
    current_status = str(current.get("status") or "new").strip().lower()
    allowed_transitions = {
        "new": {"new", "acknowledged"},
        "acknowledged": {"acknowledged", "resolved"},
        "resolved": {"resolved"},
    }
    if normalized_status not in allowed_transitions.get(current_status, set()):
        return None
    ts = utc_now()
    with connect(db_path) as conn:
        cur = conn.execute(
            "update events set status=?, status_updated_at=?, status_updated_by_user_id=? where id=?",
            (normalized_status, ts, int(actor_user_id) if actor_user_id is not None else None, int(event_id)),
        )
        conn.execute(
            """
            insert into event_status_history(event_id, from_status, to_status, actor_user_id, note, created_at)
            values(?, ?, ?, ?, ?, ?)
            """,
            (
                int(event_id),
                current_status,
                normalized_status,
                int(actor_user_id) if actor_user_id is not None else None,
                str(note or "")[:240],
                ts,
            ),
        )
        conn.commit()
    if cur.rowcount == 0:
        return None
    return get_event(db_path, int(event_id))


def list_event_status_history(
    db_path: str | Path,
    *,
    event_id: int | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    filters: list[str] = []
    values: list[Any] = []
    if event_id is not None:
        filters.append("event_id=?")
        values.append(int(event_id))
    where = f" where {' and '.join(filters)}" if filters else ""
    values.append(max(1, min(200, int(limit))))
    with connect(db_path) as conn:
        rows = conn.execute(
            f"""
            select id, event_id, from_status, to_status, actor_user_id, note, created_at
            from event_status_history{where}
            order by id desc
            limit ?
            """,
            values,
        ).fetchall()
    return [dict(row) for row in rows]


def get_summary(db_path: str | Path) -> dict[str, Any]:
    with connect(db_path) as conn:
        camera_count = conn.execute("select count(*) from cameras").fetchone()[0]
        online_camera_count = conn.execute("select count(*) from cameras where status='online'").fetchone()[0]
        event_count = conn.execute("select count(*) from events").fetchone()[0]
        new_event_count = conn.execute("select count(*) from events where status='new'").fetchone()[0]
        status_rows = conn.execute("select status, count(*) from events group by status").fetchall()
        latest_event = conn.execute("select * from events order by id desc limit 1").fetchone()
    event_status_counts = {str(row[0] or "unknown"): int(row[1] or 0) for row in status_rows}
    return {
        "camera_count": camera_count,
        "online_camera_count": online_camera_count,
        "event_count": event_count,
        "new_event_count": new_event_count,
        "event_status_counts": {
            "new": event_status_counts.get("new", 0),
            "acknowledged": event_status_counts.get("acknowledged", 0),
            "resolved": event_status_counts.get("resolved", 0),
            "unknown": event_status_counts.get("unknown", 0),
        },
        "latest_event": _event_from_row(latest_event) if latest_event else None,
    }


def create_user(db_path: str | Path, *, email: str, password: str, display_name: str = "") -> dict[str, Any]:
    normalized_email = email.strip().lower()
    if not normalized_email:
        raise ValueError("email_required")
    if len(password) < 8:
        raise ValueError("password_too_short")
    salt = secrets.token_hex(16)
    password_hash = _password_hash(password, salt)
    ts = utc_now()
    try:
        with connect(db_path) as conn:
            cur = conn.execute(
                """
                insert into users(email, display_name, password_salt, password_hash, created_at, updated_at)
                values(?, ?, ?, ?, ?, ?)
                """,
                (normalized_email, display_name.strip(), salt, password_hash, ts, ts),
            )
            conn.commit()
            if cur.lastrowid is None:
                raise RuntimeError("user insert did not return an id")
            user_id = int(cur.lastrowid)
    except sqlite3.IntegrityError as exc:
        raise ValueError("email_already_registered") from exc
    user = get_user(db_path, user_id)
    if user is None:
        raise RuntimeError("created user was not found")
    return user


def get_user(db_path: str | Path, user_id: int) -> dict[str, Any] | None:
    with connect(db_path) as conn:
        row = conn.execute("select * from users where id=?", (int(user_id),)).fetchone()
    return _public_user(row)


def get_user_by_email(db_path: str | Path, email: str) -> dict[str, Any] | None:
    with connect(db_path) as conn:
        row = conn.execute("select * from users where email=?", (email.strip().lower(),)).fetchone()
    return _public_user(row)


def verify_user_password(db_path: str | Path, *, email: str, password: str) -> bool:
    with connect(db_path) as conn:
        row = conn.execute("select * from users where email=?", (email.strip().lower(),)).fetchone()
    if row is None:
        return False
    expected = _password_hash(password, row["password_salt"])
    return hmac.compare_digest(expected, row["password_hash"])


def create_session(db_path: str | Path, *, user_id: int, ttl_seconds: int = 86_400) -> dict[str, Any]:
    session_token = secrets.token_urlsafe(32)
    now = _utc_now_dt()
    expires_at = now + timedelta(seconds=max(60, int(ttl_seconds)))
    with connect(db_path) as conn:
        cur = conn.execute(
            """
            insert into sessions(user_id, token_hash, created_at, expires_at, revoked_at)
            values(?, ?, ?, ?, null)
            """,
            (int(user_id), _hash_secret(session_token), now.isoformat(), expires_at.isoformat()),
        )
        conn.commit()
        if cur.lastrowid is None:
            raise RuntimeError("session insert did not return an id")
        session_id = int(cur.lastrowid)
        row = conn.execute("select * from sessions where id=?", (session_id,)).fetchone()
    if row is None:
        raise RuntimeError("created session was not found")
    return _public_session(row, session_token=session_token)


def get_user_by_session(db_path: str | Path, session_token: str) -> dict[str, Any] | None:
    token_hash = _hash_secret(session_token.strip())
    now = utc_now()
    with connect(db_path) as conn:
        row = conn.execute(
            """
            select users.* from sessions
            join users on users.id = sessions.user_id
            where sessions.token_hash=? and sessions.revoked_at is null and sessions.expires_at > ?
            """,
            (token_hash, now),
        ).fetchone()
    return _public_user(row)


def revoke_session(db_path: str | Path, session_token: str) -> bool:
    token = session_token.strip()
    if not token:
        return False
    ts = utc_now()
    with connect(db_path) as conn:
        cur = conn.execute(
            """
            update sessions set revoked_at=?
            where token_hash=? and revoked_at is null and expires_at > ?
            """,
            (ts, _hash_secret(token), ts),
        )
        conn.commit()
    return cur.rowcount > 0


def revoke_user_sessions(db_path: str | Path, *, user_id: int) -> int:
    """Revoke every currently active session for one local user."""
    ts = utc_now()
    with connect(db_path) as conn:
        cur = conn.execute(
            """
            update sessions set revoked_at=?
            where user_id=? and revoked_at is null and expires_at > ?
            """,
            (ts, int(user_id), ts),
        )
        conn.commit()
    return int(cur.rowcount or 0)


def revoke_user_session_by_id(db_path: str | Path, *, user_id: int, session_id: int) -> bool:
    """Revoke one active session owned by a local user without exposing token hashes."""
    ts = utc_now()
    with connect(db_path) as conn:
        cur = conn.execute(
            """
            update sessions set revoked_at=?
            where id=? and user_id=? and revoked_at is null and expires_at > ?
            """,
            (ts, int(session_id), int(user_id), ts),
        )
        conn.commit()
    return cur.rowcount > 0


def list_user_sessions(
    db_path: str | Path,
    *,
    user_id: int,
    current_session_token: str | None = None,
) -> list[dict[str, Any]]:
    current_token_hash = _hash_secret(current_session_token.strip()) if current_session_token else ""
    with connect(db_path) as conn:
        rows = conn.execute(
            """
            select
              id,
              user_id,
              created_at,
              expires_at,
              revoked_at,
              case when token_hash=? then 1 else 0 end as is_current_session
            from sessions
            where user_id=?
            order by id desc
            """,
            (current_token_hash, int(user_id)),
        ).fetchall()
    return [_public_session(row) for row in rows]


def get_session_summary(db_path: str | Path, *, user_id: int) -> dict[str, int]:
    now = utc_now()
    with connect(db_path) as conn:
        row = conn.execute(
            """
            select
              count(*) as total,
              sum(case when revoked_at is null and expires_at > ? then 1 else 0 end) as active,
              sum(case when revoked_at is not null then 1 else 0 end) as revoked,
              sum(case when revoked_at is null and expires_at <= ? then 1 else 0 end) as expired
            from sessions
            where user_id=?
            """,
            (now, now, int(user_id)),
        ).fetchone()
    return {
        "total": int(row["total"] or 0),
        "active": int(row["active"] or 0),
        "revoked": int(row["revoked"] or 0),
        "expired": int(row["expired"] or 0),
    }


def get_auth_summary(db_path: str | Path) -> dict[str, int]:
    """Return aggregate local auth counts without user identities or hashes."""
    now = utc_now()
    with connect(db_path) as conn:
        row = conn.execute(
            """
            select
              (select count(*) from users) as user_count,
              count(*) as session_count,
              sum(case when revoked_at is null and expires_at > ? then 1 else 0 end) as active_session_count,
              sum(case when revoked_at is not null then 1 else 0 end) as revoked_session_count,
              sum(case when revoked_at is null and expires_at <= ? then 1 else 0 end) as expired_session_count
            from sessions
            """,
            (now, now),
        ).fetchone()
    return {
        "user_count": int(row["user_count"] or 0),
        "session_count": int(row["session_count"] or 0),
        "active_session_count": int(row["active_session_count"] or 0),
        "revoked_session_count": int(row["revoked_session_count"] or 0),
        "expired_session_count": int(row["expired_session_count"] or 0),
    }
