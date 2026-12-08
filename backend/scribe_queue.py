from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from typing import Any, Awaitable, Callable

from backend import agents, db

logger = logging.getLogger(__name__)

BroadcastFn = Callable[[str, str, dict[str, Any]], Awaitable[None]]


class MeetingScribeCoordinator:
    """会議IDごとに書記LLM処理を非同期キュー・直列実行し、ボード更新競合を防ぐコーディネータ。"""

    def __init__(self, broadcast_fn: BroadcastFn | None = None) -> None:
        self._broadcast_fn = broadcast_fn
        self._locks: dict[str, asyncio.Lock] = {}
        self._pending_tasks: dict[str, set[asyncio.Task[None]]] = defaultdict(set)

    def get_lock(self, meeting_id: str) -> asyncio.Lock:
        lock = self._locks.get(meeting_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[meeting_id] = lock
        return lock

    def pending_count(self, meeting_id: str) -> int:
        return len(self._pending_tasks.get(meeting_id, set()))

    async def _broadcast(self, meeting_id: str, event: str, payload: dict[str, Any]) -> None:
        if self._broadcast_fn is None:
            return
        try:
            await self._broadcast_fn(meeting_id, event, payload)
        except Exception:
            logger.exception("Failed to broadcast %s (meeting_id=%s)", event, meeting_id)

    def enqueue(
        self,
        *,
        meeting_id: str,
        utterance: dict[str, Any],
        model: str | None,
        use_mock: bool,
    ) -> asyncio.Task[None]:
        task = asyncio.create_task(
            self._run_serialized_scribe(
                meeting_id=meeting_id,
                utterance=utterance,
                model=model,
                use_mock=use_mock,
            )
        )
        tasks = self._pending_tasks[meeting_id]
        tasks.add(task)

        def _cleanup(done_task: asyncio.Task[None]) -> None:
            bucket = self._pending_tasks.get(meeting_id)
            if bucket is not None:
                bucket.discard(done_task)
                if not bucket:
                    self._pending_tasks.pop(meeting_id, None)

        task.add_done_callback(_cleanup)
        return task

    async def _run_serialized_scribe(
        self,
        *,
        meeting_id: str,
        utterance: dict[str, Any],
        model: str | None,
        use_mock: bool,
    ) -> None:
        try:
            async with self.get_lock(meeting_id):
                try:
                    detail = db.get_meeting_detail(meeting_id)
                except KeyError:
                    return
                if detail["meeting"].get("status") == "completed":
                    return

                new_plain_board = await asyncio.to_thread(
                    agents.run_scribe,
                    meeting_id,
                    detail["meeting"]["agenda"],
                    detail["utterances"],
                    detail["board"],
                    model,
                    use_mock,
                    detail["agenda_state"],
                    utterance,
                )

                try:
                    latest = db.get_meeting_detail(meeting_id)
                except KeyError:
                    return
                if latest["meeting"].get("status") == "completed":
                    logger.info(
                        "Skipping delayed scribe board update because meeting is completed (meeting_id=%s)",
                        meeting_id,
                    )
                    return

                updated_board = db.sync_board_from_scribe(meeting_id, new_plain_board)
                await self._broadcast(meeting_id, "board.updated", {"board": updated_board})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Background scribe failed (meeting_id=%s)", meeting_id)
            await self._broadcast(meeting_id, "scribe.error", {"message": str(exc)})

    async def wait_for_meeting(self, meeting_id: str, timeout: float = 30.0) -> bool:
        """指定会議の保留中バックグラウンド書記タスクが完了するまで待機する。"""
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            pending = list(self._pending_tasks.get(meeting_id, set()))
            if not pending:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.warning(
                    "Timed out waiting for %d pending scribe task(s) (meeting_id=%s)",
                    len(pending),
                    meeting_id,
                )
                return False
            await asyncio.wait(pending, timeout=remaining)
