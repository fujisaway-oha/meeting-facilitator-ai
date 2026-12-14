from __future__ import annotations

import math
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend import config

CATEGORIES = ("decisions", "requests", "waiting_materials", "undecided")


def _now_dt() -> datetime:
    return datetime.now(timezone.utc).astimezone()


def _now_iso() -> str:
    return _now_dt().isoformat(timespec="seconds")


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=_now_dt().tzinfo)
        return parsed
    except ValueError:
        return None


def _warning_threshold_sec(allocated_minutes: int) -> int:
    if allocated_minutes >= 5:
        return 120
    if allocated_minutes >= 3:
        return 60
    return 30


def _compute_actual_seconds(row: sqlite3.Row, now_dt: datetime) -> int:
    base = int(row["elapsed_seconds"] or 0)
    if row["status"] == "in_progress" and not row["paused_at"] and row["started_at"]:
        started_dt = _parse_iso(row["started_at"])
        if started_dt is not None:
            return base + max(0, int((now_dt - started_dt).total_seconds()))
    return base


def _hydrate_agenda_row(row: sqlite3.Row, now_dt: datetime) -> dict[str, Any]:
    allocated_minutes = int(row["allocated_minutes"])
    allocated_seconds = allocated_minutes * 60
    actual_seconds = _compute_actual_seconds(row, now_dt)
    remaining_seconds = allocated_seconds - actual_seconds
    return {
        "id": row["id"],
        "meeting_id": row["meeting_id"],
        "order_index": int(row["order_index"]),
        "title": row["title"],
        "goal": row["goal"],
        "allocated_minutes": allocated_minutes,
        "allocated_seconds": allocated_seconds,
        "status": row["status"],
        "started_at": row["started_at"],
        "ended_at": row["ended_at"],
        "elapsed_seconds": int(row["elapsed_seconds"] or 0),
        "actual_seconds": actual_seconds,
        "remaining_seconds": remaining_seconds,
        "warning_threshold_seconds": _warning_threshold_sec(allocated_minutes),
        "is_overtime": remaining_seconds <= 0,
        "is_paused": (row["status"] == "in_progress") and bool(row["paused_at"]),
        "paused_at": row["paused_at"],
        "warned_at": row["warned_at"],
        "overtime_notified_at": row["overtime_notified_at"],
    }


class BoardVersionConflictError(RuntimeError):
    """書記同期時にボード版数が一致せず、最新状態への再評価が必要な場合のエラー。"""

    def __init__(self, meeting_id: str, expected_version: int, actual_version: int) -> None:
        super().__init__(
            f"Board version conflict for meeting {meeting_id}: expected {expected_version}, actual {actual_version}"
        )
        self.meeting_id = meeting_id
        self.expected_version = expected_version
        self.actual_version = actual_version


class BoardItemNotFoundError(KeyError):
    """更新対象の議事ボード項目が存在しない場合のエラー。"""

    def __str__(self) -> str:
        if self.args:
            return str(self.args[0])
        return super().__str__()


class BoardItemVersionConflictError(RuntimeError):
    """複数端末からの同時編集・削除により項目版数が一致しない場合のエラー（#51, #56）。"""

    def __init__(
        self,
        item_id: str,
        expected_version: int,
        current_item: dict[str, Any],
        message: str | None = None,
    ) -> None:
        super().__init__(
            message
            or "他の端末でこの議事項目が先に更新されました。最新の内容を確認した上で再度保存してください。"
        )
        self.item_id = item_id
        self.expected_version = expected_version
        self.current_item = current_item


class _AutoClosingConnection(sqlite3.Connection):
    """with ブロック終了時にトランザクション完了と接続クローズを確実に行うSQLite接続。"""

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        try:
            return super().__exit__(exc_type, exc_val, exc_tb)
        finally:
            self.close()


def get_conn() -> sqlite3.Connection:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    db_path: Path = config.DATA_DIR / "app.db"
    conn = sqlite3.connect(str(db_path), timeout=15.0, factory=_AutoClosingConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                client_name TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS meetings (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                title TEXT NOT NULL,
                agenda TEXT NOT NULL DEFAULT '',
                duration_minutes INTEGER NOT NULL DEFAULT 60,
                status TEXT NOT NULL DEFAULT 'active',
                summary_markdown TEXT NOT NULL DEFAULT '',
                board_version INTEGER NOT NULL DEFAULT 0,
                started_at TEXT NOT NULL,
                ended_at TEXT
            );

            CREATE TABLE IF NOT EXISTS utterances (
                id TEXT PRIMARY KEY,
                meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
                seq_no INTEGER NOT NULL,
                speaker TEXT NOT NULL DEFAULT '参加者',
                text TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'manual',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS board_items (
                id TEXT PRIMARY KEY,
                meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
                category TEXT NOT NULL,
                content TEXT NOT NULL,
                is_locked INTEGER NOT NULL DEFAULT 0,
                carried_from_meeting_id TEXT,
                version INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS agent_runs (
                id TEXT PRIMARY KEY,
                meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
                agent_role TEXT NOT NULL,
                model_name TEXT NOT NULL,
                latency_ms INTEGER NOT NULL,
                success INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS meeting_agenda_items (
                id TEXT PRIMARY KEY,
                meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
                order_index INTEGER NOT NULL,
                title TEXT NOT NULL,
                goal TEXT NOT NULL DEFAULT '',
                allocated_minutes INTEGER NOT NULL DEFAULT 10,
                status TEXT NOT NULL DEFAULT 'pending',
                started_at TEXT,
                ended_at TEXT,
                elapsed_seconds INTEGER NOT NULL DEFAULT 0,
                paused_at TEXT,
                warned_at TEXT,
                overtime_notified_at TEXT
            );

            CREATE TABLE IF NOT EXISTS scribe_jobs (
                utterance_id TEXT PRIMARY KEY REFERENCES utterances(id) ON DELETE CASCADE,
                meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
                seq_no INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                model TEXT,
                use_mock INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_scribe_jobs_meeting_status
                ON scribe_jobs (meeting_id, status, seq_no);
            """
        )

        meeting_cols = {
            r["name"]
            for r in conn.execute("PRAGMA table_info(meetings)").fetchall()
        }
        if "board_version" not in meeting_cols:
            conn.execute(
                "ALTER TABLE meetings ADD COLUMN board_version INTEGER NOT NULL DEFAULT 0"
            )

        board_item_cols = {
            r["name"]
            for r in conn.execute("PRAGMA table_info(board_items)").fetchall()
        }
        if "version" not in board_item_cols:
            conn.execute(
                "ALTER TABLE board_items ADD COLUMN version INTEGER NOT NULL DEFAULT 1"
            )

        row = conn.execute("SELECT id FROM projects LIMIT 1").fetchone()
        if row is None:
            pid = str(uuid.uuid4())
            now = _now_iso()
            conn.execute(
                "INSERT INTO projects (id, name, client_name, created_at) VALUES (?, ?, ?, ?)",
                (pid, "Webサイトリニューアル案件", "株式会社サンプル", now),
            )
            mid = str(uuid.uuid4())
            conn.execute(
                """
                INSERT INTO meetings (id, project_id, title, agenda, duration_minutes, status, started_at)
                VALUES (?, ?, ?, ?, ?, 'active', ?)
                """,
                (
                    mid,
                    pid,
                    "第1回 構成・素材スケジュール打ち合わせ",
                    "1. トップページ構成の方向性決定(15分) / 2. 写真・ロゴ素材の支給スケジュール確認(15分) / 3. お問い合わせフォーム仕様の決定(15分)",
                    45,
                    now,
                ),
            )
            seed_agendas = [
                ("トップページ構成の方向性決定", "ファーストビューの訴求要素と導線を合意する", 15),
                ("写真・ロゴ素材の支給スケジュール確認", "支給期限と担当者を確認する", 15),
                ("お問い合わせフォーム仕様の決定", "必須項目と通知先を確定する", 15),
            ]
            for idx, (a_title, a_goal, a_mins) in enumerate(seed_agendas):
                conn.execute(
                    """
                    INSERT INTO meeting_agenda_items (id, meeting_id, order_index, title, goal, allocated_minutes, status)
                    VALUES (?, ?, ?, ?, ?, ?, 'pending')
                    """,
                    (str(uuid.uuid4()), mid, idx, a_title, a_goal, a_mins),
                )


def list_projects() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM projects ORDER BY created_at DESC").fetchall()
        return [dict(r) for r in rows]


def create_project(name: str, client_name: str = "") -> dict[str, Any]:
    pid = str(uuid.uuid4())
    now = _now_iso()
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO projects (id, name, client_name, created_at) VALUES (?, ?, ?, ?)",
            (pid, name.strip(), client_name.strip(), now),
        )
    return {"id": pid, "name": name.strip(), "client_name": client_name.strip(), "created_at": now}


def list_meetings(project_id: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
    where_clauses: list[str] = []
    params: list[Any] = []
    if project_id:
        where_clauses.append("m.project_id = ?")
        params.append(project_id)
    if status:
        where_clauses.append("m.status = ?")
        params.append(status)
    where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

    with get_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT m.*, p.name AS project_name, p.client_name
            FROM meetings m
            JOIN projects p ON p.id = m.project_id
            {where_sql}
            ORDER BY m.started_at DESC
            """,
            params,
        ).fetchall()

        board_count_rows = conn.execute(
            """
            SELECT meeting_id, category, COUNT(*) AS cnt
            FROM board_items
            GROUP BY meeting_id, category
            """
        ).fetchall()
        utterance_count_rows = conn.execute(
            """
            SELECT meeting_id, COUNT(*) AS cnt
            FROM utterances
            GROUP BY meeting_id
            """
        ).fetchall()
        agenda_count_rows = conn.execute(
            """
            SELECT meeting_id, COUNT(*) AS cnt
            FROM meeting_agenda_items
            GROUP BY meeting_id
            """
        ).fetchall()

    counts_by_meeting: dict[str, dict[str, int]] = {}
    for r in board_count_rows:
        mid = r["meeting_id"]
        cat = r["category"]
        if mid not in counts_by_meeting:
            counts_by_meeting[mid] = {c: 0 for c in CATEGORIES}
        if cat in counts_by_meeting[mid]:
            counts_by_meeting[mid][cat] = int(r["cnt"])

    utterance_counts = {r["meeting_id"]: int(r["cnt"]) for r in utterance_count_rows}
    agenda_counts = {r["meeting_id"]: int(r["cnt"]) for r in agenda_count_rows}

    result: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        mid = item["id"]
        item["board_counts"] = counts_by_meeting.get(mid, {c: 0 for c in CATEGORIES})
        item["utterance_count"] = utterance_counts.get(mid, 0)
        item["agenda_count"] = agenda_counts.get(mid, 0)
        result.append(item)
    return result


def create_meeting(
    project_id: str,
    title: str,
    agenda: str,
    duration_minutes: int = 45,
    carry_over: bool = True,
    agenda_items: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    mid = str(uuid.uuid4())
    now = _now_iso()
    normalized_items: list[dict[str, Any]] = []
    for raw in agenda_items or []:
        item_title = str(raw.get("title", "")).strip()
        if not item_title:
            continue
        raw_mins = raw.get("allocated_minutes", 10)
        try:
            mins = max(1, min(240, int(raw_mins)))
        except (TypeError, ValueError):
            mins = 10
        normalized_items.append(
            {
                "title": item_title,
                "goal": str(raw.get("goal", "")).strip(),
                "allocated_minutes": mins,
            }
        )

    agenda_text = agenda.strip()
    if not agenda_text and normalized_items:
        agenda_text = " / ".join(
            f"{idx + 1}. {it['title']}({it['allocated_minutes']}分)"
            for idx, it in enumerate(normalized_items)
        )

    with get_conn() as conn:
        prev = conn.execute(
            "SELECT id FROM meetings WHERE project_id = ? AND status = 'completed' ORDER BY started_at DESC LIMIT 1",
            (project_id,),
        ).fetchone()

        conn.execute(
            """
            INSERT INTO meetings (id, project_id, title, agenda, duration_minutes, status, started_at)
            VALUES (?, ?, ?, ?, ?, 'active', ?)
            """,
            (mid, project_id, title.strip(), agenda_text, duration_minutes, now),
        )

        for idx, it in enumerate(normalized_items):
            conn.execute(
                """
                INSERT INTO meeting_agenda_items (id, meeting_id, order_index, title, goal, allocated_minutes, status)
                VALUES (?, ?, ?, ?, ?, ?, 'pending')
                """,
                (str(uuid.uuid4()), mid, idx, it["title"], it["goal"], it["allocated_minutes"]),
            )

        # 前回会議の未解決項目（素材待ち・未決定事項）を次回へ自動引き継ぎ
        if carry_over and prev is not None:
            carry_rows = conn.execute(
                """
                SELECT category, content FROM board_items
                WHERE meeting_id = ? AND category IN ('waiting_materials', 'undecided')
                """,
                (prev["id"],),
            ).fetchall()
            for r in carry_rows:
                conn.execute(
                    """
                    INSERT INTO board_items (id, meeting_id, category, content, is_locked, carried_from_meeting_id, updated_at)
                    VALUES (?, ?, ?, ?, 0, ?, ?)
                    """,
                    (str(uuid.uuid4()), mid, r["category"], r["content"], prev["id"], now),
                )
    return get_meeting_detail(mid)


def _assemble_agenda_state(items: list[dict[str, Any]], now_dt: datetime) -> dict[str, Any]:
    current_item = next((it for it in items if it["status"] == "in_progress"), None)
    if current_item is not None:
        next_item = next(
            (it for it in items if it["status"] == "pending" and it["order_index"] > current_item["order_index"]),
            None,
        ) or next((it for it in items if it["status"] == "pending"), None)
    else:
        next_item = next((it for it in items if it["status"] == "pending"), None)

    completed_count = sum(1 for it in items if it["status"] in ("done", "skipped"))
    total_allocated_minutes = sum(it["allocated_minutes"] for it in items)
    total_remaining_seconds = sum(
        max(0, it["remaining_seconds"])
        for it in items
        if it["status"] in ("pending", "in_progress")
    )
    total_remaining_minutes = math.ceil(total_remaining_seconds / 60) if total_remaining_seconds > 0 else 0

    return {
        "items": items,
        "server_now": now_dt.isoformat(timespec="seconds"),
        "current_item": current_item,
        "next_item": next_item,
        "completed_count": completed_count,
        "total_count": len(items),
        "total_allocated_minutes": total_allocated_minutes,
        "total_remaining_minutes": total_remaining_minutes,
        "has_started": any(it["status"] != "pending" for it in items),
        "all_done": len(items) > 0 and all(it["status"] in ("done", "skipped") for it in items),
    }


def build_agenda_state(meeting_id: str, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    now_dt = _now_dt()
    if conn is None:
        with get_conn() as own_conn:
            return build_agenda_state(meeting_id, conn=own_conn)

    rows = conn.execute(
        "SELECT * FROM meeting_agenda_items WHERE meeting_id = ? ORDER BY order_index ASC",
        (meeting_id,),
    ).fetchall()
    items = [_hydrate_agenda_row(r, now_dt) for r in rows]
    return _assemble_agenda_state(items, now_dt)


def preview_finalized_agenda_state(
    meeting_id: str, now_dt: datetime | None = None
) -> tuple[dict[str, Any], datetime]:
    """DBを一切更新せずに、進行中議題を完了扱いとした場合のアジェンダ状態スナップショットを返す。"""
    snapshot_dt = now_dt or _now_dt()
    snapshot_iso = snapshot_dt.isoformat(timespec="seconds")
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM meeting_agenda_items WHERE meeting_id = ? ORDER BY order_index ASC",
            (meeting_id,),
        ).fetchall()

    items: list[dict[str, Any]] = []
    for row in rows:
        item = _hydrate_agenda_row(row, snapshot_dt)
        if item["status"] == "in_progress":
            actual_seconds = item["actual_seconds"]
            item["status"] = "done"
            item["elapsed_seconds"] = actual_seconds
            item["ended_at"] = snapshot_iso
            item["paused_at"] = None
            item["is_paused"] = False
        items.append(item)
    return _assemble_agenda_state(items, snapshot_dt), snapshot_dt


def _finalize_item_row(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    new_status: str,
    now_dt: datetime,
    now_iso: str,
) -> dict[str, Any]:
    actual_seconds = _compute_actual_seconds(row, now_dt)
    conn.execute(
        """
        UPDATE meeting_agenda_items
        SET status = ?, elapsed_seconds = ?, ended_at = ?, paused_at = NULL
        WHERE id = ?
        """,
        (new_status, actual_seconds, now_iso, row["id"]),
    )
    updated_row = conn.execute(
        "SELECT * FROM meeting_agenda_items WHERE id = ?",
        (row["id"],),
    ).fetchone()
    return _hydrate_agenda_row(updated_row, now_dt)


def start_agenda(
    meeting_id: str, item_id: str | None = None
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]:
    now_dt = _now_dt()
    now_iso = now_dt.isoformat(timespec="seconds")
    previous_item: dict[str, Any] | None = None

    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM meeting_agenda_items WHERE meeting_id = ? ORDER BY order_index ASC",
            (meeting_id,),
        ).fetchall()
        if not rows:
            raise ValueError("この会議にはアジェンダ項目が登録されていません。")

        target_row: sqlite3.Row | None = None
        if item_id:
            target_row = next((r for r in rows if r["id"] == item_id), None)
            if target_row is None:
                raise KeyError(f"Agenda item not found: {item_id}")
        else:
            target_row = next((r for r in rows if r["status"] == "pending"), None) or rows[0]

        current_row = next((r for r in rows if r["status"] == "in_progress"), None)
        if current_row is not None and current_row["id"] != target_row["id"]:
            previous_item = _finalize_item_row(conn, current_row, "done", now_dt, now_iso)

        if target_row["status"] != "in_progress":
            reset_warnings = target_row["status"] in ("done", "skipped")
            if reset_warnings:
                conn.execute(
                    """
                    UPDATE meeting_agenda_items
                    SET status = 'in_progress', started_at = ?, ended_at = NULL, paused_at = NULL,
                        warned_at = NULL, overtime_notified_at = NULL
                    WHERE id = ?
                    """,
                    (now_iso, target_row["id"]),
                )
            else:
                conn.execute(
                    """
                    UPDATE meeting_agenda_items
                    SET status = 'in_progress', started_at = ?, ended_at = NULL, paused_at = NULL
                    WHERE id = ?
                    """,
                    (now_iso, target_row["id"]),
                )
        elif target_row["paused_at"]:
            conn.execute(
                """
                UPDATE meeting_agenda_items
                SET started_at = ?, paused_at = NULL
                WHERE id = ?
                """,
                (now_iso, target_row["id"]),
            )

        state = build_agenda_state(meeting_id, conn=conn)
    return state, previous_item, state["current_item"]


def advance_agenda(
    meeting_id: str, skip_current: bool = False
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]:
    now_dt = _now_dt()
    now_iso = now_dt.isoformat(timespec="seconds")
    previous_item: dict[str, Any] | None = None

    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM meeting_agenda_items WHERE meeting_id = ? ORDER BY order_index ASC",
            (meeting_id,),
        ).fetchall()
        if not rows:
            raise ValueError("この会議にはアジェンダ項目が登録されていません。")

        current_row = next((r for r in rows if r["status"] == "in_progress"), None)
        if current_row is None:
            return start_agenda(meeting_id, None)

        new_status = "skipped" if skip_current else "done"
        previous_item = _finalize_item_row(conn, current_row, new_status, now_dt, now_iso)

        next_row = next(
            (r for r in rows if r["status"] == "pending" and r["order_index"] > current_row["order_index"]),
            None,
        ) or next((r for r in rows if r["status"] == "pending"), None)

        if next_row is not None:
            conn.execute(
                """
                UPDATE meeting_agenda_items
                SET status = 'in_progress', started_at = ?, ended_at = NULL, paused_at = NULL
                WHERE id = ?
                """,
                (now_iso, next_row["id"]),
            )

        state = build_agenda_state(meeting_id, conn=conn)
    return state, previous_item, state["current_item"]


def toggle_pause_agenda(meeting_id: str) -> tuple[dict[str, Any], bool]:
    now_dt = _now_dt()
    now_iso = now_dt.isoformat(timespec="seconds")

    with get_conn() as conn:
        current_row = conn.execute(
            "SELECT * FROM meeting_agenda_items WHERE meeting_id = ? AND status = 'in_progress' LIMIT 1",
            (meeting_id,),
        ).fetchone()
        if current_row is None:
            raise ValueError("現在進行中のアジェンダがありません。")

        if current_row["paused_at"] is None:
            actual_seconds = _compute_actual_seconds(current_row, now_dt)
            conn.execute(
                """
                UPDATE meeting_agenda_items
                SET elapsed_seconds = ?, paused_at = ?
                WHERE id = ?
                """,
                (actual_seconds, now_iso, current_row["id"]),
            )
            is_paused = True
        else:
            conn.execute(
                """
                UPDATE meeting_agenda_items
                SET started_at = ?, paused_at = NULL
                WHERE id = ?
                """,
                (now_iso, current_row["id"]),
            )
            is_paused = False

        state = build_agenda_state(meeting_id, conn=conn)
    return state, is_paused


def extend_agenda_item(
    meeting_id: str, item_id: str | None, add_minutes: int
) -> tuple[dict[str, Any], dict[str, Any]]:
    now_dt = _now_dt()
    with get_conn() as conn:
        if item_id:
            target_row = conn.execute(
                "SELECT * FROM meeting_agenda_items WHERE id = ? AND meeting_id = ?",
                (item_id, meeting_id),
            ).fetchone()
        else:
            target_row = conn.execute(
                "SELECT * FROM meeting_agenda_items WHERE meeting_id = ? AND status = 'in_progress' LIMIT 1",
                (meeting_id,),
            ).fetchone()

        if target_row is None:
            raise ValueError("延長対象のアジェンダが見つかりません。")

        new_alloc = max(1, min(240, int(target_row["allocated_minutes"]) + int(add_minutes)))
        actual_seconds = _compute_actual_seconds(target_row, now_dt)
        new_remaining = new_alloc * 60 - actual_seconds
        threshold = _warning_threshold_sec(new_alloc)

        new_overtime = None if new_remaining > 0 else target_row["overtime_notified_at"]
        new_warned = None if new_remaining > threshold else target_row["warned_at"]

        conn.execute(
            """
            UPDATE meeting_agenda_items
            SET allocated_minutes = ?, warned_at = ?, overtime_notified_at = ?
            WHERE id = ?
            """,
            (new_alloc, new_warned, new_overtime, target_row["id"]),
        )
        state = build_agenda_state(meeting_id, conn=conn)
        updated_item = next(it for it in state["items"] if it["id"] == target_row["id"])
    return state, updated_item


def claim_agenda_notification(
    meeting_id: str, item_id: str, event_type: str
) -> dict[str, Any] | None:
    if event_type == "warning":
        col = "warned_at"
    elif event_type == "overtime":
        col = "overtime_notified_at"
    else:
        raise ValueError(f"Unsupported event_type: {event_type}")

    now_dt = _now_dt()
    now_iso = now_dt.isoformat(timespec="seconds")
    with get_conn() as conn:
        cur = conn.execute(
            f"""
            UPDATE meeting_agenda_items
            SET {col} = ?
            WHERE id = ? AND meeting_id = ? AND status = 'in_progress' AND paused_at IS NULL AND {col} IS NULL
            """,
            (now_iso, item_id, meeting_id),
        )
        if cur.rowcount != 1:
            return None
        row = conn.execute(
            "SELECT * FROM meeting_agenda_items WHERE id = ?",
            (item_id,),
        ).fetchone()
        return _hydrate_agenda_row(row, now_dt) if row is not None else None


def get_meeting_detail(meeting_id: str) -> dict[str, Any]:
    with get_conn() as conn:
        m = conn.execute(
            """
            SELECT m.*, p.name AS project_name, p.client_name
            FROM meetings m
            JOIN projects p ON p.id = m.project_id
            WHERE m.id = ?
            """,
            (meeting_id,),
        ).fetchone()
        if m is None:
            raise KeyError(f"Meeting not found: {meeting_id}")

        u_rows = conn.execute(
            "SELECT * FROM utterances WHERE meeting_id = ? ORDER BY seq_no ASC",
            (meeting_id,),
        ).fetchall()
        b_rows = conn.execute(
            "SELECT * FROM board_items WHERE meeting_id = ? ORDER BY updated_at ASC",
            (meeting_id,),
        ).fetchall()
        agenda_state = build_agenda_state(meeting_id, conn=conn)

    board: dict[str, list[dict[str, Any]]] = {c: [] for c in CATEGORIES}
    for r in b_rows:
        cat = r["category"]
        if cat in board:
            board[cat].append(
                {
                    "id": r["id"],
                    "category": cat,
                    "content": r["content"],
                    "is_locked": bool(r["is_locked"]),
                    "carried_over": bool(r["carried_from_meeting_id"]),
                    "version": int(r["version"]) if r["version"] is not None else 1,
                }
            )

    return {
        "meeting": dict(m),
        "utterances": [dict(u) for u in u_rows],
        "board": board,
        "agenda_state": agenda_state,
    }


def add_utterance(
    meeting_id: str,
    text: str,
    speaker: str = "参加者",
    source: str = "manual",
    *,
    scribe_job_status: str | None = None,
    scribe_model: str | None = None,
    scribe_use_mock: bool = False,
) -> dict[str, Any]:
    uid = str(uuid.uuid4())
    now = _now_iso()
    cleaned_speaker = speaker.strip() or "参加者"
    cleaned_text = text.strip()
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(seq_no), 0) AS max_seq FROM utterances WHERE meeting_id = ?",
            (meeting_id,),
        ).fetchone()
        seq_no = int(row["max_seq"]) + 1
        conn.execute(
            """
            INSERT INTO utterances (id, meeting_id, seq_no, speaker, text, source, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (uid, meeting_id, seq_no, cleaned_speaker, cleaned_text, source, now),
        )
        if scribe_job_status is not None:
            conn.execute(
                """
                INSERT INTO scribe_jobs (
                    utterance_id, meeting_id, seq_no, status, model, use_mock, last_error, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, '', ?, ?)
                """,
                (
                    uid,
                    meeting_id,
                    seq_no,
                    scribe_job_status,
                    scribe_model,
                    int(bool(scribe_use_mock)),
                    now,
                    now,
                ),
            )
    return {
        "id": uid,
        "meeting_id": meeting_id,
        "seq_no": seq_no,
        "speaker": cleaned_speaker,
        "text": cleaned_text,
        "source": source,
        "created_at": now,
    }


def _norm_board_content(text: str) -> str:
    return re.sub(r"[\s\u3000]+", "", text.strip())


def _extract_board_entries(
    board: dict[str, Any],
) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {cat: [] for cat in CATEGORIES}
    for cat in CATEGORIES:
        for item in board.get(cat, []):
            if isinstance(item, dict):
                item_id = item.get("id")
                raw_ver = item.get("version")
                content = str(item.get("content", "")).strip()
                is_locked = bool(item.get("is_locked", False))
            else:
                item_id = None
                raw_ver = None
                content = str(item).strip()
                is_locked = False
            if not content:
                continue
            out[cat].append(
                {
                    "id": str(item_id) if item_id else None,
                    "version": int(raw_ver) if raw_ver is not None else None,
                    "norm": _norm_board_content(content),
                    "content": content,
                    "is_locked": is_locked,
                }
            )
    return out


def _find_matching_latest_entry(
    working: dict[str, list[dict[str, Any]]],
    *,
    item_id: str | None,
    expected_version: int | None,
    expected_cat: str,
    expected_content: str,
) -> tuple[str, int, dict[str, Any]] | None:
    """推論開始時の対象項目が、最新ボード上で未削除・未保護・未修正のまま残っている場合のみ位置を返す。"""
    expected_norm = _norm_board_content(expected_content)
    if item_id:
        for cat in CATEGORIES:
            for idx, entry in enumerate(working[cat]):
                if entry.get("id") == item_id:
                    if entry["is_locked"]:
                        return None
                    if cat != expected_cat or entry["norm"] != expected_norm:
                        return None
                    if (
                        expected_version is not None
                        and entry.get("version") is not None
                        and entry["version"] != expected_version
                    ):
                        return None
                    return cat, idx, entry
        return None

    for idx, entry in enumerate(working.get(expected_cat, [])):
        if entry["norm"] == expected_norm and not entry["is_locked"]:
            return expected_cat, idx, entry
    return None


def _rebase_scribe_operations(
    scribe_ops: dict[str, Any],
    latest_board: dict[str, Any],
) -> dict[str, list[str]]:
    """推論時DB項目ID付き差分を最新ボードへ再評価する。削除・修正・保護済み対象への古い更新は除外する（#40）。"""
    latest_entries = _extract_board_entries(latest_board)
    working: dict[str, list[dict[str, Any]]] = {
        cat: [dict(entry) for entry in latest_entries[cat]]
        for cat in CATEGORIES
    }

    for rem in scribe_ops.get("removes", []):
        found = _find_matching_latest_entry(
            working,
            item_id=rem.get("item_id"),
            expected_version=rem.get("item_version"),
            expected_cat=str(rem.get("category", "")),
            expected_content=str(rem.get("content", "")),
        )
        if found is not None:
            cat, idx, _ = found
            working[cat].pop(idx)

    for mut in scribe_ops.get("mutations", []):
        found = _find_matching_latest_entry(
            working,
            item_id=mut.get("item_id"),
            expected_version=mut.get("item_version"),
            expected_cat=str(mut.get("from_category", "")),
            expected_content=str(mut.get("orig_content", "")),
        )
        if found is None:
            continue
        cat, idx, matched_entry = found
        to_cat = str(mut.get("to_category", cat))
        new_content = str(mut.get("new_content", "")).strip()
        if to_cat not in CATEGORIES or not new_content:
            continue
        new_norm = _norm_board_content(new_content)
        working[cat].pop(idx)
        if any(entry["norm"] == new_norm for entry in working[to_cat]):
            continue
        updated_entry = {
            "id": matched_entry.get("id"),
            "version": matched_entry.get("version"),
            "norm": new_norm,
            "content": new_content,
            "is_locked": False,
        }
        if to_cat == cat:
            working[cat].insert(idx, updated_entry)
        else:
            working[to_cat].append(updated_entry)

    for add_item in scribe_ops.get("adds", []):
        cat = str(add_item.get("category", ""))
        content = str(add_item.get("content", "")).strip()
        if cat not in CATEGORIES or not content:
            continue
        norm = _norm_board_content(content)
        if any(entry["norm"] == norm for entry in working[cat]):
            continue
        working[cat].append(
            {
                "id": None,
                "version": None,
                "norm": norm,
                "content": content,
                "is_locked": False,
            }
        )

    return {cat: [entry["content"] for entry in working[cat]] for cat in CATEGORIES}


def rebase_scribe_board(
    base_board: dict[str, Any],
    proposed_board: dict[str, list[str]],
    latest_board: dict[str, Any],
) -> dict[str, list[str]]:
    """推論前スナップショットと推論結果の差分を抽出し、最新の議事ボードへ競合安全に再適用する（#40）。"""
    scribe_ops = getattr(proposed_board, "scribe_ops", None)
    if isinstance(scribe_ops, dict):
        return _rebase_scribe_operations(scribe_ops, latest_board)

    base_entries = _extract_board_entries(base_board)
    proposed_entries = _extract_board_entries(proposed_board)
    latest_entries = _extract_board_entries(latest_board)

    removed_by_cat: dict[str, list[dict[str, Any]]] = {cat: [] for cat in CATEGORIES}
    added_by_cat: dict[str, list[dict[str, Any]]] = {cat: [] for cat in CATEGORIES}

    for cat in CATEGORIES:
        rem_proposed = list(proposed_entries[cat])
        for b_item in base_entries[cat]:
            match_idx = next(
                (i for i, p in enumerate(rem_proposed) if p["norm"] == b_item["norm"]),
                None,
            )
            if match_idx is not None:
                rem_proposed.pop(match_idx)
            else:
                removed_by_cat[cat].append(b_item)
        added_by_cat[cat].extend(rem_proposed)

    # 削除＋別カテゴリ追加のペアをカテゴリ移動として検出する
    moves: list[tuple[str, str, str, str]] = []
    for from_cat in CATEGORIES:
        remaining_removed: list[dict[str, Any]] = []
        for rem_item in removed_by_cat[from_cat]:
            moved_to: str | None = None
            moved_content = rem_item["content"]
            for to_cat in CATEGORIES:
                if to_cat == from_cat:
                    continue
                add_idx = next(
                    (
                        i
                        for i, add_item in enumerate(added_by_cat[to_cat])
                        if add_item["norm"] == rem_item["norm"]
                    ),
                    None,
                )
                if add_idx is not None:
                    matched_add = added_by_cat[to_cat].pop(add_idx)
                    moved_to = to_cat
                    moved_content = matched_add["content"]
                    break
            if moved_to is not None:
                moves.append((from_cat, moved_to, rem_item["norm"], moved_content))
            else:
                remaining_removed.append(rem_item)
        removed_by_cat[from_cat] = remaining_removed

    working: dict[str, list[dict[str, Any]]] = {
        cat: [dict(entry) for entry in latest_entries[cat]]
        for cat in CATEGORIES
    }

    # 1. カテゴリ移動（最新ボード上で同一カテゴリの未ロック項目として残っている場合のみ）
    for from_cat, to_cat, norm, new_content in moves:
        target_idx = next(
            (
                i
                for i, entry in enumerate(working[from_cat])
                if entry["norm"] == norm and not entry["is_locked"]
            ),
            None,
        )
        if target_idx is None:
            continue
        working[from_cat].pop(target_idx)
        new_norm = _norm_board_content(new_content)
        if not any(entry["norm"] == new_norm for entry in working[to_cat]):
            working[to_cat].append(
                {"norm": new_norm, "content": new_content, "is_locked": False}
            )

    # 2. 削除（最新ボード上で未ロックのまま残っている場合のみ）
    for cat in CATEGORIES:
        for rem_item in removed_by_cat[cat]:
            target_idx = next(
                (
                    i
                    for i, entry in enumerate(working[cat])
                    if entry["norm"] == rem_item["norm"] and not entry["is_locked"]
                ),
                None,
            )
            if target_idx is not None:
                working[cat].pop(target_idx)

    # 3. 追加（最新ボードの当該カテゴリに未存在の場合のみ）
    for cat in CATEGORIES:
        norms_in_cat = {entry["norm"] for entry in working[cat]}
        for add_item in added_by_cat[cat]:
            if add_item["norm"] in norms_in_cat:
                continue
            norms_in_cat.add(add_item["norm"])
            working[cat].append(
                {
                    "norm": add_item["norm"],
                    "content": add_item["content"],
                    "is_locked": False,
                }
            )

    return {cat: [entry["content"] for entry in working[cat]] for cat in CATEGORIES}


def sync_board_from_scribe(
    meeting_id: str,
    new_board: dict[str, list[str]],
    expected_version: int | None = None,
    *,
    completed_utterance_id: str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Single-Writer原則：手動ロック済み(is_locked=1)の項目は保護し、非ロック項目のみIDを維持しつつ差分同期する。"""
    now = _now_iso()
    with get_conn() as conn:
        if expected_version is not None:
            cur = conn.execute(
                """
                UPDATE meetings
                SET board_version = board_version + 1
                WHERE id = ? AND board_version = ?
                """,
                (meeting_id, int(expected_version)),
            )
            if cur.rowcount == 0:
                row = conn.execute(
                    "SELECT board_version FROM meetings WHERE id = ?",
                    (meeting_id,),
                ).fetchone()
                if row is None:
                    raise KeyError(f"Meeting not found: {meeting_id}")
                raise BoardVersionConflictError(
                    meeting_id,
                    int(expected_version),
                    int(row["board_version"]),
                )
        else:
            cur = conn.execute(
                "UPDATE meetings SET board_version = board_version + 1 WHERE id = ?",
                (meeting_id,),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Meeting not found: {meeting_id}")

        locked_rows = conn.execute(
            "SELECT category, content FROM board_items WHERE meeting_id = ? AND is_locked = 1",
            (meeting_id,),
        ).fetchall()
        locked_pairs = {(r["category"], r["content"].strip()) for r in locked_rows}

        unlocked_rows = conn.execute(
            """
            SELECT id, category, content, carried_from_meeting_id, updated_at
            FROM board_items
            WHERE meeting_id = ? AND is_locked = 0
            ORDER BY updated_at ASC, rowid ASC
            """,
            (meeting_id,),
        ).fetchall()

        desired_items: list[tuple[str, str]] = []
        for cat in CATEGORIES:
            for item_text in new_board.get(cat, []):
                cleaned = str(item_text).strip()
                if not cleaned or (cat, cleaned) in locked_pairs:
                    continue
                desired_items.append((cat, cleaned))

        remaining_existing = list(unlocked_rows)
        unmatched_desired: list[tuple[str, str]] = []

        # Pass 1: 同一 (category, content) の既存非ロック項目はIDと更新日時を維持して残す
        for cat, cleaned in desired_items:
            match_idx = next(
                (
                    i
                    for i, row in enumerate(remaining_existing)
                    if row["category"] == cat and row["content"].strip() == cleaned
                ),
                None,
            )
            if match_idx is not None:
                remaining_existing.pop(match_idx)
            else:
                unmatched_desired.append((cat, cleaned))

        # Pass 2: カテゴリ移動した同一文言項目は既存IDと引き継ぎ元を維持したままカテゴリを更新する
        still_to_insert: list[tuple[str, str]] = []
        for cat, cleaned in unmatched_desired:
            move_idx = next(
                (
                    i
                    for i, row in enumerate(remaining_existing)
                    if row["content"].strip() == cleaned
                ),
                None,
            )
            if move_idx is not None:
                moved_row = remaining_existing.pop(move_idx)
                conn.execute(
                    """
                    UPDATE board_items
                    SET category = ?, version = version + 1, updated_at = ?
                    WHERE id = ?
                    """,
                    (cat, now, moved_row["id"]),
                )
            else:
                still_to_insert.append((cat, cleaned))

        carried_content_map = {
            row["content"].strip(): row["carried_from_meeting_id"]
            for row in remaining_existing
            if row["carried_from_meeting_id"] is not None
        }

        # Pass 4: 不要になった既存非ロック項目のみ削除
        for row in remaining_existing:
            conn.execute("DELETE FROM board_items WHERE id = ?", (row["id"],))

        # Pass 3: 新規追加項目のみ新しいIDで挿入
        for cat, cleaned in still_to_insert:
            carried_from = carried_content_map.get(cleaned)
            conn.execute(
                """
                INSERT INTO board_items (id, meeting_id, category, content, is_locked, carried_from_meeting_id, updated_at)
                VALUES (?, ?, ?, ?, 0, ?, ?)
                """,
                (str(uuid.uuid4()), meeting_id, cat, cleaned, carried_from, now),
            )

        if completed_utterance_id:
            conn.execute(
                """
                UPDATE scribe_jobs
                SET status = 'done', last_error = '', updated_at = ?
                WHERE utterance_id = ?
                """,
                (now, completed_utterance_id),
            )

    return get_meeting_detail(meeting_id)["board"]


MAX_EXPECTED_VERSION = 9223372036854775807


def _validate_expected_version(expected_version: int | None, *, action_label: str) -> int:
    if expected_version is None:
        raise ValueError(f"既存項目の{action_label}には expected_version の指定が必要です。")
    if (
        isinstance(expected_version, bool)
        or not isinstance(expected_version, int)
        or expected_version < 1
        or expected_version > MAX_EXPECTED_VERSION
    ):
        raise ValueError(
            f"expected_version は 1〜{MAX_EXPECTED_VERSION} の整数で指定してください。"
        )
    return expected_version


def upsert_manual_board_item(
    meeting_id: str,
    category: str,
    content: str,
    item_id: str | None = None,
    is_locked: bool = True,
    expected_version: int | None = None,
) -> dict[str, list[dict[str, Any]]]:
    if category not in CATEGORIES:
        raise ValueError(f"Invalid category: {category}")
    ver = _validate_expected_version(expected_version, action_label="更新") if item_id else None
    now = _now_iso()
    with get_conn() as conn:
        if item_id and ver is not None:
            cur = conn.execute(
                """
                UPDATE board_items
                SET category = ?, content = ?, is_locked = ?, version = version + 1, updated_at = ?
                WHERE id = ? AND meeting_id = ? AND version = ?
                """,
                (
                    category,
                    content.strip(),
                    int(is_locked),
                    now,
                    item_id,
                    meeting_id,
                    ver,
                ),
            )
            if cur.rowcount == 0:
                existing = conn.execute(
                    "SELECT * FROM board_items WHERE id = ? AND meeting_id = ?",
                    (item_id, meeting_id),
                ).fetchone()
                if existing is None:
                    raise BoardItemNotFoundError(
                        "編集対象の議事項目はすでに削除されたため保存できませんでした。最新のボードを確認して再編集してください。"
                    )
                current_item = {
                    "id": existing["id"],
                    "category": existing["category"],
                    "content": existing["content"],
                    "is_locked": bool(existing["is_locked"]),
                    "carried_over": bool(existing["carried_from_meeting_id"]),
                    "version": int(existing["version"]) if existing["version"] is not None else 1,
                }
                raise BoardItemVersionConflictError(
                    item_id=item_id,
                    expected_version=ver,
                    current_item=current_item,
                )
        else:
            conn.execute(
                """
                INSERT INTO board_items (id, meeting_id, category, content, is_locked, version, updated_at)
                VALUES (?, ?, ?, ?, ?, 1, ?)
                """,
                (str(uuid.uuid4()), meeting_id, category, content.strip(), int(is_locked), now),
            )
        conn.execute(
            "UPDATE meetings SET board_version = board_version + 1 WHERE id = ?",
            (meeting_id,),
        )
    return get_meeting_detail(meeting_id)["board"]


def delete_board_item(
    meeting_id: str,
    item_id: str,
    expected_version: int | None = None,
) -> dict[str, list[dict[str, Any]]]:
    ver = _validate_expected_version(expected_version, action_label="削除")
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM board_items WHERE id = ? AND meeting_id = ? AND version = ?",
            (item_id, meeting_id, ver),
        )
        if cur.rowcount == 0:
            existing = conn.execute(
                "SELECT * FROM board_items WHERE id = ? AND meeting_id = ?",
                (item_id, meeting_id),
            ).fetchone()
            if existing is None:
                raise BoardItemNotFoundError(
                    "削除対象の議事項目はすでに削除されています。最新のボードを確認してください。"
                )
            current_item = {
                "id": existing["id"],
                "category": existing["category"],
                "content": existing["content"],
                "is_locked": bool(existing["is_locked"]),
                "carried_over": bool(existing["carried_from_meeting_id"]),
                "version": int(existing["version"]) if existing["version"] is not None else 1,
            }
            raise BoardItemVersionConflictError(
                item_id=item_id,
                expected_version=ver,
                current_item=current_item,
                message="他の端末でこの議事項目が先に更新されたため削除を中止しました。最新の内容を確認した上で、必要であれば再度削除してください。",
            )
        conn.execute(
            "UPDATE meetings SET board_version = board_version + 1 WHERE id = ?",
            (meeting_id,),
        )
    return get_meeting_detail(meeting_id)["board"]


def finalize_active_agenda_items(meeting_id: str) -> dict[str, Any]:
    now_dt = _now_dt()
    now_iso = now_dt.isoformat(timespec="seconds")
    with get_conn() as conn:
        active_rows = conn.execute(
            "SELECT * FROM meeting_agenda_items WHERE meeting_id = ? AND status = 'in_progress'",
            (meeting_id,),
        ).fetchall()
        for row in active_rows:
            _finalize_item_row(conn, row, "done", now_dt, now_iso)
        return build_agenda_state(meeting_id, conn=conn)


def complete_meeting_summary(
    meeting_id: str,
    summary_markdown: str,
    completed_at: datetime | None = None,
) -> dict[str, Any]:
    now_dt = completed_at or _now_dt()
    now = now_dt.isoformat(timespec="seconds")
    with get_conn() as conn:
        active_rows = conn.execute(
            "SELECT * FROM meeting_agenda_items WHERE meeting_id = ? AND status = 'in_progress'",
            (meeting_id,),
        ).fetchall()
        for row in active_rows:
            _finalize_item_row(conn, row, "done", now_dt, now)
        conn.execute(
            """
            UPDATE meetings
            SET status = 'completed', summary_markdown = ?, ended_at = ?
            WHERE id = ?
            """,
            (summary_markdown, now, meeting_id),
        )
        conn.execute(
            """
            UPDATE scribe_jobs
            SET status = 'skipped', updated_at = ?
            WHERE meeting_id = ? AND status IN ('pending', 'processing')
            """,
            (now, meeting_id),
        )
        return build_agenda_state(meeting_id, conn=conn)


def delete_active_meeting(meeting_id: str) -> bool:
    """未完了（進行中）の会議とその関連データを破棄する。完了済み会議は削除できない。"""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT status FROM meetings WHERE id = ?",
            (meeting_id,),
        ).fetchone()
        if not row:
            raise KeyError("会議が見つかりません。")
        if row["status"] == "completed":
            raise ValueError("完了済みの会議は破棄できません。")
        conn.execute("DELETE FROM meetings WHERE id = ?", (meeting_id,))
    return True


def log_agent_run(
    meeting_id: str, agent_role: str, model_name: str, latency_ms: int, success: bool
) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO agent_runs (id, meeting_id, agent_role, model_name, latency_ms, success, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (str(uuid.uuid4()), meeting_id, agent_role, model_name, latency_ms, int(success), _now_iso()),
        )


def upsert_scribe_job(
    *,
    meeting_id: str,
    utterance_id: str | None,
    seq_no: int | None = None,
    status: str = "pending",
    model: str | None = None,
    use_mock: bool = False,
    last_error: str = "",
) -> bool:
    """発言単位の書記処理状態をSQLiteへ永続化する（#43）。DB未登録の擬似発言は安全にスキップする。"""
    if not meeting_id or not utterance_id:
        return False
    now = _now_iso()
    with get_conn() as conn:
        u_row = conn.execute(
            "SELECT seq_no FROM utterances WHERE id = ? AND meeting_id = ?",
            (utterance_id, meeting_id),
        ).fetchone()
        if u_row is None:
            return False
        resolved_seq = int(u_row["seq_no"]) if seq_no is None else int(seq_no)
        conn.execute(
            """
            INSERT INTO scribe_jobs (
                utterance_id, meeting_id, seq_no, status, model, use_mock, last_error, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(utterance_id) DO UPDATE SET
                status = excluded.status,
                model = excluded.model,
                use_mock = excluded.use_mock,
                last_error = excluded.last_error,
                updated_at = excluded.updated_at
            """,
            (
                utterance_id,
                meeting_id,
                resolved_seq,
                status,
                model,
                int(bool(use_mock)),
                last_error,
                now,
                now,
            ),
        )
    return True


def update_scribe_job_status(
    utterance_id: str | None,
    status: str,
    last_error: str = "",
) -> None:
    if not utterance_id:
        return
    now = _now_iso()
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE scribe_jobs
            SET status = ?, last_error = ?, updated_at = ?
            WHERE utterance_id = ?
            """,
            (status, last_error, now, utterance_id),
        )


def list_scribe_jobs(
    *,
    meeting_id: str | None = None,
    statuses: tuple[str, ...] = ("pending", "processing"),
    active_meetings_only: bool = True,
) -> list[dict[str, Any]]:
    if not statuses:
        return []
    placeholders = ", ".join("?" for _ in statuses)
    where_clauses = [f"j.status IN ({placeholders})"]
    params: list[Any] = list(statuses)
    if meeting_id:
        where_clauses.append("j.meeting_id = ?")
        params.append(meeting_id)
    if active_meetings_only:
        where_clauses.append("m.status = 'active'")
    where_sql = " AND ".join(where_clauses)

    with get_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT
                j.utterance_id,
                j.meeting_id,
                j.seq_no AS job_seq_no,
                j.status,
                j.model,
                j.use_mock,
                j.last_error,
                u.id AS u_id,
                u.seq_no AS u_seq_no,
                u.speaker,
                u.text,
                u.source,
                u.created_at AS u_created_at
            FROM scribe_jobs j
            JOIN utterances u ON u.id = j.utterance_id
            JOIN meetings m ON m.id = j.meeting_id
            WHERE {where_sql}
            ORDER BY j.meeting_id ASC, j.seq_no ASC
            """,
            params,
        ).fetchall()

    return [
        {
            "meeting_id": r["meeting_id"],
            "status": r["status"],
            "model": r["model"],
            "use_mock": bool(r["use_mock"]),
            "last_error": r["last_error"] or "",
            "utterance": {
                "id": r["u_id"],
                "meeting_id": r["meeting_id"],
                "seq_no": int(r["u_seq_no"]),
                "speaker": r["speaker"],
                "text": r["text"],
                "source": r["source"],
                "created_at": r["u_created_at"],
            },
        }
        for r in rows
    ]


def reset_interrupted_scribe_jobs(meeting_id: str | None = None) -> list[dict[str, Any]]:
    """再起動時に中断された processing ジョブを pending へ戻し、未処理分一覧を返す（#43）。"""
    now = _now_iso()
    with get_conn() as conn:
        if meeting_id:
            conn.execute(
                """
                UPDATE scribe_jobs
                SET status = 'pending', updated_at = ?
                WHERE meeting_id = ? AND status = 'processing'
                  AND meeting_id IN (SELECT id FROM meetings WHERE status = 'active')
                """,
                (now, meeting_id),
            )
        else:
            conn.execute(
                """
                UPDATE scribe_jobs
                SET status = 'pending', updated_at = ?
                WHERE status = 'processing'
                  AND meeting_id IN (SELECT id FROM meetings WHERE status = 'active')
                """,
                (now,),
            )
    return list_scribe_jobs(
        meeting_id=meeting_id,
        statuses=("pending",),
        active_meetings_only=True,
    )


def get_scribe_job_summary(meeting_id: str) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN status IN ('pending', 'processing') THEN 1 ELSE 0 END), 0) AS pending_count,
                COALESCE(SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END), 0) AS failed_count
            FROM scribe_jobs
            WHERE meeting_id = ?
            """,
            (meeting_id,),
        ).fetchone()
        err_row = conn.execute(
            """
            SELECT last_error
            FROM scribe_jobs
            WHERE meeting_id = ? AND status = 'failed' AND last_error != ''
            ORDER BY updated_at DESC, seq_no DESC
            LIMIT 1
            """,
            (meeting_id,),
        ).fetchone()
    return {
        "pending_count": int(row["pending_count"]) if row else 0,
        "failed_count": int(row["failed_count"]) if row else 0,
        "last_error": str(err_row["last_error"]) if err_row else "",
    }


def delete_scribe_jobs_for_meeting(meeting_id: str) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM scribe_jobs WHERE meeting_id = ?", (meeting_id,))
