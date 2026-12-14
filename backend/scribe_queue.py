from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import logging
import time
from collections import defaultdict
from typing import Any, AsyncIterator, Awaitable, Callable, Literal

from backend import agents, db

logger = logging.getLogger(__name__)

BroadcastFn = Callable[[str, str, dict[str, Any]], Awaitable[None]]


class ScribeNotReadyError(RuntimeError):
    """会議締め時にバックグラウンド書記の未完了・失敗・状態確認不能が残っている場合のエラー（#26, #43）。"""

    def __init__(
        self,
        message: str,
        *,
        reason: Literal["timeout", "failed", "state_unknown"],
        pending_count: int = 0,
        failed_count: int = 0,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.pending_count = pending_count
        self.failed_count = failed_count


class MeetingSummarizingError(RuntimeError):
    """会議の締め処理（議事録確定）が進行中のため新規入力・変更を受け付けられない場合のエラー（#34）。"""


@dataclass
class _QueuedScribeItem:
    utterance: dict[str, Any]
    model: str | None
    use_mock: bool
    done_event: asyncio.Event = field(default_factory=asyncio.Event)


def _seq_sort_key(utterance: dict[str, Any]) -> tuple[int, int]:
    raw_seq = utterance.get("seq_no")
    try:
        if raw_seq is not None and str(raw_seq).strip() != "":
            return (0, int(raw_seq))
    except (TypeError, ValueError):
        pass
    return (1, 0)


def _filter_utterances_upto(
    utterances: list[dict[str, Any]],
    target_utterance: dict[str, Any],
) -> list[dict[str, Any]]:
    """対象発言より後の発言を書記文脈へ含めないよう、対象発言までの履歴に絞り込む（#28）。"""
    target_id = target_utterance.get("id")
    raw_target_seq = target_utterance.get("seq_no")
    try:
        target_seq = (
            int(raw_target_seq)
            if raw_target_seq is not None and str(raw_target_seq).strip() != ""
            else None
        )
    except (TypeError, ValueError):
        target_seq = None

    if target_seq is not None:
        scoped: list[dict[str, Any]] = []
        for u in utterances:
            raw_seq = u.get("seq_no")
            try:
                u_seq = (
                    int(raw_seq)
                    if raw_seq is not None and str(raw_seq).strip() != ""
                    else None
                )
            except (TypeError, ValueError):
                u_seq = None
            if u_seq is not None and u_seq <= target_seq:
                scoped.append(u)
            elif target_id is not None and u.get("id") == target_id:
                scoped.append(u)
        return scoped or [target_utterance]

    for idx, u in enumerate(utterances):
        if (target_id is not None and u.get("id") == target_id) or u is target_utterance:
            return list(utterances[: idx + 1])
    return list(utterances)


async def _noop() -> None:
    return None


class MeetingScribeCoordinator:
    """会議IDごとに書記LLM処理を非同期キュー・優先制御・直列実行し、ボード更新競合を防ぐコーディネータ。"""

    def __init__(
        self,
        broadcast_fn: BroadcastFn | None = None,
        debounce_seconds: float = 0.0,
        default_wait_timeout: float = 30.0,
    ) -> None:
        self._broadcast_fn = broadcast_fn
        self._debounce_seconds = max(0.0, float(debounce_seconds))
        self._default_wait_timeout = max(0.0, float(default_wait_timeout))
        self._locks: dict[str, asyncio.Lock] = {}
        self._queues: dict[str, list[_QueuedScribeItem]] = defaultdict(list)
        self._active_items: dict[str, _QueuedScribeItem | None] = {}
        self._workers: dict[str, asyncio.Task[None]] = {}
        self._flush_events: dict[str, asyncio.Event] = {}
        self._sync_waiters: dict[str, set[asyncio.Event]] = defaultdict(set)
        self._summarizing_meetings: set[str] = set()
        self._failed_items: dict[str, list[_QueuedScribeItem]] = defaultdict(list)
        self._last_errors: dict[str, str] = {}
        self._active_sync_utterance_ids: dict[str, set[str]] = defaultdict(set)
        self._foreground_count = 0
        self._foreground_clear = asyncio.Event()
        self._foreground_clear.set()

    def get_lock(self, meeting_id: str) -> asyncio.Lock:
        lock = self._locks.get(meeting_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[meeting_id] = lock
        return lock

    def _get_flush_event(self, meeting_id: str) -> asyncio.Event:
        evt = self._flush_events.get(meeting_id)
        if evt is None:
            evt = asyncio.Event()
            self._flush_events[meeting_id] = evt
        return evt

    def pending_count(self, meeting_id: str) -> int:
        queued = len(self._queues.get(meeting_id, []))
        active = 1 if self._active_items.get(meeting_id) is not None else 0
        sync_active = len(self._sync_waiters.get(meeting_id, ()))
        return queued + active + sync_active

    def is_summarizing(self, meeting_id: str) -> bool:
        return meeting_id in self._summarizing_meetings

    @asynccontextmanager
    async def summarizing(self, meeting_id: str) -> AsyncIterator[None]:
        """会議の締め処理中フラグを管理し、重複確定や確定中の新規入力を防ぐ（#34）。"""
        if meeting_id in self._summarizing_meetings:
            raise MeetingSummarizingError("現在、議事録を確定中です。完了までしばらくお待ちください。")
        self._summarizing_meetings.add(meeting_id)
        try:
            yield
        finally:
            self._summarizing_meetings.discard(meeting_id)

    def begin_pending_scribe(self, meeting_id: str) -> asyncio.Event:
        """書記処理の予約前・推論中を未反映状態として登録し、解除用トークンを返す（#36）。"""
        done_event = asyncio.Event()
        self._sync_waiters[meeting_id].add(done_event)
        return done_event

    def end_pending_scribe(self, meeting_id: str, token: asyncio.Event | None) -> None:
        """begin_pending_scribe で登録した未反映状態を解除する（#36）。"""
        if token is None:
            return
        waiters = self._sync_waiters.get(meeting_id)
        if waiters is not None:
            waiters.discard(token)
            if not waiters:
                self._sync_waiters.pop(meeting_id, None)
        token.set()

    @asynccontextmanager
    async def track_sync_scribe(self, meeting_id: str) -> AsyncIterator[None]:
        """同期書記処理の実行中状態を追跡し、締め前待機の対象に含める（#32）。"""
        token = self.begin_pending_scribe(meeting_id)
        try:
            yield
        finally:
            self.end_pending_scribe(meeting_id, token)

    def discard_meeting(self, meeting_id: str) -> None:
        """破棄された会議に紐づく未処理書記キュー・失敗状態を片付ける。"""
        for remaining_item in self._queues.pop(meeting_id, []):
            remaining_item.done_event.set()
        self._failed_items.pop(meeting_id, None)
        self._last_errors.pop(meeting_id, None)
        self._active_sync_utterance_ids.pop(meeting_id, None)
        try:
            db.delete_scribe_jobs_for_meeting(meeting_id)
        except Exception:
            pass
        flush_evt = self._flush_events.get(meeting_id)
        if flush_evt is not None:
            flush_evt.set()

    def _has_inflight_utterance(self, meeting_id: str, utterance_id: str | None) -> bool:
        if not utterance_id:
            return False
        active = self._active_items.get(meeting_id)
        if active is not None and active.utterance.get("id") == utterance_id:
            return True
        if utterance_id in self._active_sync_utterance_ids.get(meeting_id, ()):
            return True
        return any(
            q.utterance.get("id") == utterance_id
            for q in self._queues.get(meeting_id, ())
        )

    def _remove_failed_utterance(self, meeting_id: str, utterance_id: str | None) -> None:
        if not utterance_id:
            return
        items = self._failed_items.get(meeting_id)
        if not items:
            return
        remaining = [it for it in items if it.utterance.get("id") != utterance_id]
        if remaining:
            self._failed_items[meeting_id] = remaining
        else:
            self._failed_items.pop(meeting_id, None)

    def _record_failed_item(
        self,
        meeting_id: str,
        utterance: dict[str, Any],
        model: str | None,
        use_mock: bool,
        error_message: str,
    ) -> None:
        uid = utterance.get("id")
        if uid and any(
            it.utterance.get("id") == uid for it in self._failed_items.get(meeting_id, ())
        ):
            self._last_errors[meeting_id] = error_message
            return
        self._failed_items[meeting_id].append(
            _QueuedScribeItem(utterance=utterance, model=model, use_mock=use_mock)
        )
        self._last_errors[meeting_id] = error_message

    def _persist_job(
        self,
        *,
        meeting_id: str,
        utterance: dict[str, Any],
        status: str,
        model: str | None,
        use_mock: bool,
        last_error: str = "",
    ) -> None:
        uid = utterance.get("id")
        if not uid:
            return
        raw_seq = utterance.get("seq_no")
        try:
            seq_no = int(raw_seq) if raw_seq is not None and str(raw_seq).strip() != "" else None
        except (TypeError, ValueError):
            seq_no = None
        db.upsert_scribe_job(
            meeting_id=meeting_id,
            utterance_id=str(uid),
            seq_no=seq_no,
            status=status,
            model=model,
            use_mock=use_mock,
            last_error=last_error,
        )

    def _update_job_status(
        self,
        utterance: dict[str, Any],
        status: str,
        last_error: str = "",
    ) -> None:
        uid = utterance.get("id")
        if not uid:
            return
        db.update_scribe_job_status(str(uid), status, last_error=last_error)

    def _best_effort_update_job_status(
        self,
        utterance: dict[str, Any],
        status: str,
        last_error: str = "",
    ) -> None:
        uid = utterance.get("id")
        if not uid:
            return
        try:
            db.update_scribe_job_status(str(uid), status, last_error=last_error)
        except Exception:
            logger.exception("Failed to update scribe job status on cleanup (utterance_id=%s)", uid)

    def recover_pending_jobs(
        self,
        *,
        meeting_id: str | None = None,
        start_workers: bool = True,
    ) -> dict[str, int]:
        """再起動後にSQLiteから未処理（pending/processing）および失敗（failed）書記ジョブを復元する（#43）。"""
        pending_jobs = db.reset_interrupted_scribe_jobs(meeting_id=meeting_id)
        failed_jobs = db.list_scribe_jobs(
            meeting_id=meeting_id,
            statuses=("failed",),
            active_meetings_only=True,
        )

        recovered_pending = 0
        meetings_to_start: set[str] = set()
        for job in pending_jobs:
            mid = str(job["meeting_id"])
            utt = job["utterance"]
            uid = utt.get("id")
            if self._has_inflight_utterance(mid, uid):
                continue
            item = _QueuedScribeItem(
                utterance=utt,
                model=job.get("model"),
                use_mock=bool(job.get("use_mock")),
            )
            queue = self._queues[mid]
            queue.append(item)
            queue.sort(key=lambda q: _seq_sort_key(q.utterance))
            meetings_to_start.add(mid)
            recovered_pending += 1

        if start_workers and meetings_to_start:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                for mid in meetings_to_start:
                    self._ensure_worker(mid)

        recovered_failed = 0
        for job in failed_jobs:
            mid = str(job["meeting_id"])
            utt = job["utterance"]
            uid = utt.get("id")
            if self._has_inflight_utterance(mid, uid):
                continue
            before = len(self._failed_items.get(mid, ()))
            self._record_failed_item(
                mid,
                utt,
                job.get("model"),
                bool(job.get("use_mock")),
                str(job.get("last_error") or "書記処理エラー"),
            )
            if len(self._failed_items.get(mid, ())) > before:
                recovered_failed += 1

        return {"pending": recovered_pending, "failed": recovered_failed}

    def _sync_scribe_board_with_rebase(
        self,
        *,
        meeting_id: str,
        base_board: dict[str, Any],
        base_version: int,
        proposed_board: dict[str, list[str]],
        completed_utterance_id: str | None = None,
        max_retries: int = 5,
    ) -> dict[str, list[dict[str, Any]]] | None:
        """推論中に手動編集が挟まった場合、最新ボードへ差分を再適用し、ジョブ完了記録と同一トランザクションで同期する（#40, #43）。"""
        target_board = proposed_board
        expected_version = base_version

        for _ in range(max_retries):
            try:
                latest = db.get_meeting_detail(meeting_id)
            except KeyError:
                return None
            if latest["meeting"].get("status") == "completed":
                return None

            current_version = int(latest["meeting"].get("board_version", 0))
            if current_version != expected_version:
                target_board = db.rebase_scribe_board(
                    base_board,
                    proposed_board,
                    latest["board"],
                )
                expected_version = current_version

            try:
                return db.sync_board_from_scribe(
                    meeting_id,
                    target_board,
                    expected_version=expected_version,
                    completed_utterance_id=completed_utterance_id,
                )
            except db.BoardVersionConflictError:
                continue

        try:
            latest = db.get_meeting_detail(meeting_id)
        except KeyError:
            return None
        if latest["meeting"].get("status") == "completed":
            return None
        rebased = db.rebase_scribe_board(base_board, proposed_board, latest["board"])
        return db.sync_board_from_scribe(
            meeting_id,
            rebased,
            expected_version=int(latest["meeting"].get("board_version", 0)),
            completed_utterance_id=completed_utterance_id,
        )

    async def _execute_sync_scribe(
        self,
        *,
        meeting_id: str,
        utterance: dict[str, Any],
        model: str | None,
        use_mock: bool,
        broadcast_board: bool,
        record_failure: bool,
    ) -> dict[str, Any]:
        async with self.get_lock(meeting_id):
            try:
                detail = db.get_meeting_detail(meeting_id)
            except KeyError:
                logger.info(
                    "Skipping sync scribe because meeting was deleted (meeting_id=%s)",
                    meeting_id,
                )
                return {c: [] for c in db.CATEGORIES}
            if detail["meeting"].get("status") == "completed":
                logger.info(
                    "Skipping sync scribe because meeting is completed (meeting_id=%s)",
                    meeting_id,
                )
                self._best_effort_update_job_status(utterance, "skipped")
                return detail["board"]

            uid = utterance.get("id")
            uid_str = str(uid) if uid else None
            if uid_str:
                self._active_sync_utterance_ids[meeting_id].add(uid_str)

            base_board = detail["board"]
            base_version = int(detail["meeting"].get("board_version", 0))
            scoped_utterances = _filter_utterances_upto(detail["utterances"], utterance)
            try:
                self._persist_job(
                    meeting_id=meeting_id,
                    utterance=utterance,
                    status="processing",
                    model=model,
                    use_mock=use_mock,
                )
                new_plain_board = await asyncio.to_thread(
                    agents.run_scribe,
                    meeting_id,
                    detail["meeting"]["agenda"],
                    scoped_utterances,
                    base_board,
                    model,
                    use_mock,
                    detail["agenda_state"],
                    utterance,
                )
                updated_board = self._sync_scribe_board_with_rebase(
                    meeting_id=meeting_id,
                    base_board=base_board,
                    base_version=base_version,
                    proposed_board=new_plain_board,
                    completed_utterance_id=uid_str,
                )
            except asyncio.CancelledError:
                self._best_effort_update_job_status(utterance, "pending")
                raise
            except Exception as exc:
                if record_failure:
                    try:
                        latest_on_err = db.get_meeting_detail(meeting_id)
                        is_completed = latest_on_err["meeting"].get("status") == "completed"
                    except Exception:
                        is_completed = False
                    if not is_completed:
                        self._record_failed_item(meeting_id, utterance, model, use_mock, str(exc))
                        self._best_effort_update_job_status(utterance, "failed", last_error=str(exc))
                        if broadcast_board:
                            await self._broadcast(meeting_id, "scribe.error", {"message": str(exc)})
                raise
            finally:
                if uid_str:
                    sync_ids = self._active_sync_utterance_ids.get(meeting_id)
                    if sync_ids is not None:
                        sync_ids.discard(uid_str)
                        if not sync_ids:
                            self._active_sync_utterance_ids.pop(meeting_id, None)

            if updated_board is None:
                self._best_effort_update_job_status(utterance, "skipped")
                try:
                    latest = db.get_meeting_detail(meeting_id)
                    logger.info(
                        "Skipping delayed sync scribe board update because meeting is completed (meeting_id=%s)",
                        meeting_id,
                    )
                    return latest["board"]
                except KeyError:
                    logger.info(
                        "Skipping delayed sync scribe board update because meeting was deleted (meeting_id=%s)",
                        meeting_id,
                    )
                    return {c: [] for c in db.CATEGORIES}

            self._remove_failed_utterance(meeting_id, uid_str)
            if broadcast_board:
                await self._broadcast(meeting_id, "board.updated", {"board": updated_board})
            return updated_board

    async def run_sync_scribe(
        self,
        *,
        meeting_id: str,
        utterance: dict[str, Any],
        model: str | None,
        use_mock: bool,
        broadcast_board: bool = True,
        record_failure: bool = True,
        already_tracked: bool = False,
    ) -> dict[str, Any]:
        """同期書記処理をコーディネータ配下で直列実行し、完了確認と確定後保護を行う（#32）。"""
        if already_tracked:
            return await self._execute_sync_scribe(
                meeting_id=meeting_id,
                utterance=utterance,
                model=model,
                use_mock=use_mock,
                broadcast_board=broadcast_board,
                record_failure=record_failure,
            )
        async with self.track_sync_scribe(meeting_id):
            return await self._execute_sync_scribe(
                meeting_id=meeting_id,
                utterance=utterance,
                model=model,
                use_mock=use_mock,
                broadcast_board=broadcast_board,
                record_failure=record_failure,
            )

    def failed_count(self, meeting_id: str) -> int:
        mem_items = self._failed_items.get(meeting_id, [])
        seen_ids = {str(it.utterance["id"]) for it in mem_items if it.utterance.get("id")}
        extra_unnamed = sum(1 for it in mem_items if not it.utterance.get("id"))
        try:
            db_failed = db.list_scribe_jobs(
                meeting_id=meeting_id,
                statuses=("failed",),
                active_meetings_only=True,
            )
            for job in db_failed:
                uid = job["utterance"].get("id")
                if uid:
                    seen_ids.add(str(uid))
        except Exception:
            pass
        return len(seen_ids) + extra_unnamed

    @asynccontextmanager
    async def foreground_priority(self) -> AsyncIterator[None]:
        """表の進行役・まとめ役がLLMを使用する間、新規バックグラウンド書記の開始を待機させる（#23）。"""
        self._foreground_count += 1
        self._foreground_clear.clear()
        try:
            yield
        finally:
            self._foreground_count = max(0, self._foreground_count - 1)
            if self._foreground_count == 0:
                self._foreground_clear.set()

    async def _broadcast(self, meeting_id: str, event: str, payload: dict[str, Any]) -> None:
        if self._broadcast_fn is None:
            return
        try:
            await self._broadcast_fn(meeting_id, event, payload)
        except Exception:
            logger.exception("Failed to broadcast %s (meeting_id=%s)", event, meeting_id)

    def _ensure_worker(self, meeting_id: str) -> asyncio.Task[None]:
        worker = self._workers.get(meeting_id)
        if worker is None or worker.done():
            worker = asyncio.create_task(self._worker_loop(meeting_id))
            self._workers[meeting_id] = worker
        return worker

    def enqueue(
        self,
        *,
        meeting_id: str,
        utterance: dict[str, Any],
        model: str | None,
        use_mock: bool,
        job_persisted: bool = False,
    ) -> asyncio.Task[None]:
        text = str(utterance.get("text", "")).strip()
        speaker = str(utterance.get("speaker", "参加者")).strip() or "参加者"
        if not use_mock and agents.is_skippable_scribe_utterance(text, speaker):
            if not job_persisted:
                self._persist_job(
                    meeting_id=meeting_id,
                    utterance=utterance,
                    status="skipped",
                    model=model,
                    use_mock=use_mock,
                )
            return asyncio.create_task(_noop())

        uid = utterance.get("id")
        if uid:
            existing = next(
                (q for q in self._queues.get(meeting_id, ()) if q.utterance.get("id") == uid),
                None,
            )
            if existing is not None:
                async def _wait_existing() -> None:
                    await existing.done_event.wait()

                return asyncio.create_task(_wait_existing())
            active = self._active_items.get(meeting_id)
            if active is not None and active.utterance.get("id") == uid:
                async def _wait_active() -> None:
                    await active.done_event.wait()

                return asyncio.create_task(_wait_active())

        if not job_persisted:
            self._persist_job(
                meeting_id=meeting_id,
                utterance=utterance,
                status="pending",
                model=model,
                use_mock=use_mock,
            )
        self._remove_failed_utterance(meeting_id, uid)
        item = _QueuedScribeItem(utterance=utterance, model=model, use_mock=use_mock)
        queue = self._queues[meeting_id]
        queue.append(item)
        queue.sort(key=lambda q: _seq_sort_key(q.utterance))
        self._ensure_worker(meeting_id)

        async def _wait_item() -> None:
            await item.done_event.wait()

        return asyncio.create_task(_wait_item())

    async def _process_single_item(self, meeting_id: str, item: _QueuedScribeItem) -> bool:
        """1件の書記処理を実行する。会議が完了済みの場合は False を返して残キュー処理を打ち切る。"""
        async with self.get_lock(meeting_id):
            try:
                detail = db.get_meeting_detail(meeting_id)
            except KeyError:
                return False
            if detail["meeting"].get("status") == "completed":
                self._best_effort_update_job_status(item.utterance, "skipped")
                return False

            uid = item.utterance.get("id")
            uid_str = str(uid) if uid else None
            self._update_job_status(item.utterance, "processing")
            base_board = detail["board"]
            base_version = int(detail["meeting"].get("board_version", 0))
            scoped_utterances = _filter_utterances_upto(detail["utterances"], item.utterance)
            new_plain_board = await asyncio.to_thread(
                agents.run_scribe,
                meeting_id,
                detail["meeting"]["agenda"],
                scoped_utterances,
                base_board,
                item.model,
                item.use_mock,
                detail["agenda_state"],
                item.utterance,
            )

            updated_board = self._sync_scribe_board_with_rebase(
                meeting_id=meeting_id,
                base_board=base_board,
                base_version=base_version,
                proposed_board=new_plain_board,
                completed_utterance_id=uid_str,
            )
            if updated_board is None:
                self._best_effort_update_job_status(item.utterance, "skipped")
                logger.info(
                    "Skipping delayed scribe board update because meeting is completed or deleted (meeting_id=%s)",
                    meeting_id,
                )
                return False

            self._remove_failed_utterance(meeting_id, uid_str)
            await self._broadcast(meeting_id, "board.updated", {"board": updated_board})
            return True

    async def _worker_loop(self, meeting_id: str) -> None:
        flush_event = self._get_flush_event(meeting_id)
        try:
            while self._queues.get(meeting_id):
                if self._debounce_seconds > 0 and not flush_event.is_set():
                    try:
                        await asyncio.wait_for(flush_event.wait(), timeout=self._debounce_seconds)
                    except asyncio.TimeoutError:
                        pass

                await self._foreground_clear.wait()

                queue = self._queues.get(meeting_id)
                if not queue:
                    break
                item = queue.pop(0)
                self._active_items[meeting_id] = item
                try:
                    should_continue = await self._process_single_item(meeting_id, item)
                    if not should_continue:
                        for remaining_item in self._queues.pop(meeting_id, []):
                            self._best_effort_update_job_status(remaining_item.utterance, "skipped")
                            remaining_item.done_event.set()
                        self._failed_items.pop(meeting_id, None)
                        break
                except asyncio.CancelledError:
                    self._best_effort_update_job_status(item.utterance, "pending")
                    raise
                except Exception as exc:
                    logger.exception("Background scribe failed (meeting_id=%s)", meeting_id)
                    self._record_failed_item(
                        meeting_id,
                        item.utterance,
                        item.model,
                        item.use_mock,
                        str(exc),
                    )
                    self._best_effort_update_job_status(item.utterance, "failed", last_error=str(exc))
                    await self._broadcast(meeting_id, "scribe.error", {"message": str(exc)})
                finally:
                    self._active_items[meeting_id] = None
                    item.done_event.set()
        finally:
            self._workers.pop(meeting_id, None)
            self._flush_events.pop(meeting_id, None)
            self._active_items.pop(meeting_id, None)
            if not self._queues.get(meeting_id):
                self._queues.pop(meeting_id, None)

    async def wait_for_meeting(self, meeting_id: str, timeout: float | None = None) -> bool:
        """指定会議の保留中バックグラウンド書記および同期書記タスクが完了するまで待機する。"""
        resolved_timeout = self._default_wait_timeout if timeout is None else timeout
        if self._queues.get(meeting_id):
            self._ensure_worker(meeting_id)
        self._get_flush_event(meeting_id).set()
        deadline = time.monotonic() + max(0.0, resolved_timeout)
        while True:
            worker = self._workers.get(meeting_id)
            worker_running = worker is not None and not worker.done()
            sync_events = list(self._sync_waiters.get(meeting_id, ()))
            if not worker_running and not sync_events and self.pending_count(meeting_id) == 0:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.warning(
                    "Timed out waiting for %d pending scribe task(s) (meeting_id=%s)",
                    self.pending_count(meeting_id),
                    meeting_id,
                )
                return False
            wait_targets: set[asyncio.Task[Any]] = set()
            temp_tasks: list[asyncio.Task[Any]] = []
            if worker_running and worker is not None:
                wait_targets.add(worker)
            for evt in sync_events:
                t = asyncio.create_task(evt.wait())
                temp_tasks.append(t)
                wait_targets.add(t)
            try:
                if wait_targets:
                    await asyncio.wait(
                        wait_targets,
                        timeout=remaining,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                else:
                    await asyncio.sleep(min(0.01, remaining))
            finally:
                for t in temp_tasks:
                    if not t.done():
                        t.cancel()
                if temp_tasks:
                    await asyncio.gather(*temp_tasks, return_exceptions=True)

    async def ensure_ready_for_summarize(
        self,
        meeting_id: str,
        timeout: float | None = None,
    ) -> None:
        """会議締め前に書記の完了・未反映エラーなしを保証する（#26, #32, #43）。未完了・失敗時は確定を止める。"""
        resolved_timeout = self._default_wait_timeout if timeout is None else timeout
        done = await self.wait_for_meeting(meeting_id, timeout=resolved_timeout)
        if not done:
            pending = self.pending_count(meeting_id)
            failed = self.failed_count(meeting_id)
            raise ScribeNotReadyError(
                f"現在、書記エージェントが議事ボードを更新中です（残り{pending}件）。反映完了後にもう一度「会議を締める」を実行してください。",
                reason="timeout",
                pending_count=pending,
                failed_count=failed,
            )

        # まだメモリ上に復元されていないDB残留の未処理ジョブがあれば復元して待機する（状態確認失敗時はフェイルクローズ）
        try:
            db_pending = db.list_scribe_jobs(
                meeting_id=meeting_id,
                statuses=("pending", "processing"),
                active_meetings_only=True,
            )
            if db_pending:
                self.recover_pending_jobs(meeting_id=meeting_id, start_workers=True)
        except Exception as exc:
            logger.exception("Failed to verify pending scribe jobs before summarize (meeting_id=%s)", meeting_id)
            raise ScribeNotReadyError(
                f"書記処理の保存状態を確認できないため、議事録の確定を保留しました（{exc}）。再度お試しください。",
                reason="state_unknown",
                pending_count=self.pending_count(meeting_id),
                failed_count=len(self._failed_items.get(meeting_id, ())),
            ) from exc

        if db_pending:
            done = await self.wait_for_meeting(meeting_id, timeout=resolved_timeout)
            if not done:
                pending = self.pending_count(meeting_id)
                failed = self.failed_count(meeting_id)
                raise ScribeNotReadyError(
                    f"現在、書記エージェントが議事ボードを更新中です（残り{pending}件）。反映完了後にもう一度「会議を締める」を実行してください。",
                    reason="timeout",
                    pending_count=pending,
                    failed_count=failed,
                )

        mem_failed = list(self._failed_items.get(meeting_id, ()))
        failed_items = list(mem_failed)
        seen_failed_ids = {
            str(it.utterance["id"]) for it in failed_items if it.utterance.get("id")
        }
        try:
            db_failed_jobs = db.list_scribe_jobs(
                meeting_id=meeting_id,
                statuses=("failed",),
                active_meetings_only=True,
            )
        except Exception as exc:
            logger.exception("Failed to verify failed scribe jobs before summarize (meeting_id=%s)", meeting_id)
            raise ScribeNotReadyError(
                f"書記処理の失敗状態を確認できないため、議事録の確定を保留しました（{exc}）。再度お試しください。",
                reason="state_unknown",
                pending_count=self.pending_count(meeting_id),
                failed_count=len(mem_failed),
            ) from exc

        for job in db_failed_jobs:
            uid = job["utterance"].get("id")
            if uid and str(uid) in seen_failed_ids:
                continue
            if uid:
                seen_failed_ids.add(str(uid))
            failed_items.append(
                _QueuedScribeItem(
                    utterance=job["utterance"],
                    model=job.get("model"),
                    use_mock=bool(job.get("use_mock")),
                )
            )
            if job.get("last_error") and not self._last_errors.get(meeting_id):
                self._last_errors[meeting_id] = str(job["last_error"])

        if failed_items:
            try:
                for failed_item in failed_items:
                    self.enqueue(
                        meeting_id=meeting_id,
                        utterance=failed_item.utterance,
                        model=failed_item.model,
                        use_mock=failed_item.use_mock,
                    )
                    if not failed_item.utterance.get("id"):
                        cur_mem = self._failed_items.get(meeting_id)
                        if cur_mem and failed_item in cur_mem:
                            cur_mem.remove(failed_item)
                            if not cur_mem:
                                self._failed_items.pop(meeting_id, None)
            except Exception as exc:
                logger.exception("Failed to re-enqueue failed scribe jobs before summarize (meeting_id=%s)", meeting_id)
                raise ScribeNotReadyError(
                    f"未反映の書記ジョブの再実行準備に失敗したため、議事録の確定を保留しました（{exc}）。再度お試しください。",
                    reason="state_unknown",
                    pending_count=self.pending_count(meeting_id),
                    failed_count=len(failed_items),
                ) from exc

            retry_timeout = (
                max(1.0, min(resolved_timeout, 15.0))
                if resolved_timeout >= 1.0
                else resolved_timeout
            )
            retry_done = await self.wait_for_meeting(meeting_id, timeout=retry_timeout)
            remaining_failed = self.failed_count(meeting_id)
            if not retry_done:
                pending = self.pending_count(meeting_id)
                raise ScribeNotReadyError(
                    f"未反映の書記処理を再実行中です（残り{pending}件）。完了後にもう一度「会議を締める」を実行してください。",
                    reason="timeout",
                    pending_count=pending,
                    failed_count=remaining_failed,
                )
            if remaining_failed > 0:
                last_err = self._last_errors.get(meeting_id, "書記処理エラー")
                raise ScribeNotReadyError(
                    f"未反映の書記処理（{remaining_failed}件）に失敗したため会議を確定できませんでした（{last_err}）。再度お試しください。",
                    reason="failed",
                    pending_count=0,
                    failed_count=remaining_failed,
                )

        # 最終確定前のDBジョブ状態確認（状態確認失敗・未処理残留・失敗残留はすべてフェイルクローズ）
        try:
            final_summary = db.get_scribe_job_summary(meeting_id)
        except Exception as exc:
            logger.exception("Failed final scribe job summary check before summarize (meeting_id=%s)", meeting_id)
            raise ScribeNotReadyError(
                f"書記処理の最終状態を確認できないため、議事録の確定を保留しました（{exc}）。再度お試しください。",
                reason="state_unknown",
                pending_count=self.pending_count(meeting_id),
                failed_count=len(self._failed_items.get(meeting_id, ())),
            ) from exc

        db_final_pending = int(final_summary.get("pending_count", 0))
        db_final_failed = int(final_summary.get("failed_count", 0))
        if db_final_pending > 0:
            raise ScribeNotReadyError(
                f"現在、書記エージェントが議事ボードを更新中です（残り{db_final_pending}件）。反映完了後にもう一度「会議を締める」を実行してください。",
                reason="timeout",
                pending_count=db_final_pending,
                failed_count=db_final_failed,
            )
        if db_final_failed > 0:
            last_err = str(final_summary.get("last_error") or self._last_errors.get(meeting_id, "書記処理エラー"))
            raise ScribeNotReadyError(
                f"未反映の書記処理（{db_final_failed}件）に失敗したため会議を確定できませんでした（{last_err}）。再度お試しください。",
                reason="failed",
                pending_count=0,
                failed_count=db_final_failed,
            )

        self._last_errors.pop(meeting_id, None)
