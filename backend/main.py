from __future__ import annotations

import asyncio
import logging
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from fastapi import (
    Cookie,
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Request,
    Response,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from backend import agents, audio, auth, config, db, personas, scribe_queue

logger = logging.getLogger(__name__)

app = FastAPI(title="AI Meeting Facilitator", version="0.5.0-beta")


class ConnectionManager:
    def __init__(self) -> None:
        self._rooms: dict[str, set[WebSocket]] = defaultdict(set)

    async def connect(self, meeting_id: str, ws: WebSocket) -> None:
        await ws.accept()
        self._rooms[meeting_id].add(ws)

    def disconnect(self, meeting_id: str, ws: WebSocket) -> None:
        self._rooms[meeting_id].discard(ws)

    async def broadcast(self, meeting_id: str, event: str, payload: dict[str, Any]) -> None:
        dead: list[WebSocket] = []
        message = {"event": event, "data": payload}
        for ws in list(self._rooms.get(meeting_id, set())):
            try:
                await ws.send_json(message)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(meeting_id, ws)


ws_manager = ConnectionManager()
scribe_coordinator = scribe_queue.MeetingScribeCoordinator(
    broadcast_fn=ws_manager.broadcast,
    debounce_seconds=1.2,
)
_pending_summary_drafts: dict[str, dict[str, Any]] = {}


@app.on_event("startup")
async def on_startup() -> None:
    db.init_db()
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    config.VIDEOS_DIR.mkdir(parents=True, exist_ok=True)
    config.MODELS_DIR.mkdir(parents=True, exist_ok=True)
    audio.cleanup_audio_cache()
    _, cfg_status = config.load_models_config_with_status()
    if cfg_status.get("used_fallback"):
        logger.warning(
            "Startup models config warning: %s (effective_models=%s, fallback_params=%s)",
            "; ".join(cfg_status.get("errors", [])),
            cfg_status.get("effective_models", {}),
            cfg_status.get("fallback_params", {}),
        )
    recovered = scribe_coordinator.recover_pending_jobs(start_workers=True)
    if recovered["pending"] or recovered["failed"]:
        logger.info(
            "Recovered scribe jobs on startup (pending=%d, failed=%d)",
            recovered["pending"],
            recovered["failed"],
        )


def _ensure_meeting_active(meeting_id: str) -> dict[str, Any]:
    """完了済み会議への変更を防ぐガード。存在しなければ404、完了済みなら409を返す。"""
    try:
        detail = db.get_meeting_detail(meeting_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="会議が見つかりません。")
    if detail["meeting"].get("status") == "completed":
        raise HTTPException(
            status_code=409,
            detail="この会議は完了済みのため変更できません。ロビーから新しい会議を作成してください。",
        )
    if scribe_coordinator.is_summarizing(meeting_id):
        raise HTTPException(
            status_code=409,
            detail="現在、議事録を確定中です。確定完了後に結果をご確認いただくか、確定に失敗した場合は再度送信してください。",
        )
    return detail


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and request.url.path.startswith("/api/"):
        sec_site = request.headers.get("sec-fetch-site")
        if sec_site and sec_site not in ("same-origin", "same-site", "none"):
            return JSONResponse({"detail": "Cross-site requests forbidden"}, status_code=403)

    response: Response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response


# --- Request Schemas ---
class LoginRequest(BaseModel):
    passcode: str


class CreateProjectRequest(BaseModel):
    name: str
    client_name: str = ""


class AgendaItemInput(BaseModel):
    title: str
    allocated_minutes: int = 10
    goal: str = ""


class CreateMeetingRequest(BaseModel):
    project_id: str
    title: str
    agenda: str = ""
    duration_minutes: int = 45
    carry_over: bool = True
    agenda_items: list[AgendaItemInput] = []


class AgendaStartRequest(BaseModel):
    item_id: str | None = None
    speak: bool = True
    model: str | None = None
    use_mock: bool = False
    facilitator_id: str | None = None
    speaker_id: int | None = None


class AgendaAdvanceRequest(BaseModel):
    skip_current: bool = False
    speak: bool = True
    model: str | None = None
    use_mock: bool = False
    facilitator_id: str | None = None
    speaker_id: int | None = None


class AgendaExtendRequest(BaseModel):
    item_id: str | None = None
    add_minutes: int = 5
    speak: bool = False
    model: str | None = None
    use_mock: bool = False
    facilitator_id: str | None = None
    speaker_id: int | None = None


class AgendaAutoNotifyRequest(BaseModel):
    item_id: str
    event_type: str
    model: str | None = None
    use_mock: bool = False
    facilitator_id: str | None = None
    speaker_id: int | None = None


class UtteranceRequest(BaseModel):
    text: str
    speaker: str = "参加者"
    model: str | None = None
    use_mock: bool = False


class BoardItemPatchRequest(BaseModel):
    item_id: str | None = None
    category: str
    content: str
    is_locked: bool = True
    expected_version: Any = None


class FacilitateRequest(BaseModel):
    remaining_minutes: int = 15
    question: str = ""
    model: str | None = None
    use_mock: bool = False
    facilitator_id: str | None = None
    speaker_id: int | None = None


class SummarizeRequest(BaseModel):
    model: str | None = None
    use_mock: bool = False
    facilitator_id: str | None = None
    speaker_id: int | None = None
    force_complete: bool = False


class GreetRequest(BaseModel):
    facilitator_id: str | None = None
    speaker_id: int | None = None


class VoicePreviewRequest(BaseModel):
    facilitator_id: str | None = None
    speaker_id: int | None = None


def _parse_optional_int(raw: str | None) -> int | None:
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    try:
        return int(cleaned)
    except ValueError:
        return None


# --- Auth Endpoints ---
@app.post("/api/auth/login")
def login(body: LoginRequest, response: Response) -> dict[str, Any]:
    if not auth.verify_passcode(body.passcode):
        raise HTTPException(status_code=401, detail="パスコードが正しくありません。")
    token = auth.create_session_token()
    response.set_cookie(
        key=auth.COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        max_age=auth.SESSION_TTL_SEC,
        path="/",
    )
    return {"authenticated": True}


@app.post("/api/auth/logout")
def logout(response: Response) -> dict[str, Any]:
    response.delete_cookie(key=auth.COOKIE_NAME, path="/")
    return {"authenticated": False}


@app.get("/api/auth/me")
def auth_me(mf_session: str | None = Cookie(default=None)) -> dict[str, Any]:
    return {"authenticated": auth.is_valid_session_token(mf_session)}


# --- Health & Environment ---
def _resolve_vrm_model() -> Path | None:
    preferred = config.MODELS_DIR / "avatar.vrm"
    if preferred.is_file():
        return preferred
    candidates = sorted(p for p in config.MODELS_DIR.glob("*.vrm") if p.is_file())
    return candidates[0] if candidates else None


@app.get("/api/health", dependencies=[Depends(auth.require_auth)])
def health() -> dict[str, Any]:
    ollama_status = agents.check_ollama()
    voicevox_status = audio.check_voicevox()
    whisper_status = audio.check_whisper()
    models_cfg, models_cfg_status = config.load_models_config_with_status()
    configured_models = agents.check_configured_models(
        ollama_status.get("models", []),
        ollama_connected=bool(ollama_status.get("connected")),
    )
    has_videos = (config.VIDEOS_DIR / "idle.mp4").is_file() and (
        config.VIDEOS_DIR / "talk.mp4"
    ).is_file()
    vrm_file = _resolve_vrm_model()
    return {
        "ollama": ollama_status,
        "voicevox": voicevox_status,
        "whisper": whisper_status,
        "has_custom_videos": has_videos,
        "has_vrm_model": vrm_file is not None,
        "vrm_model_url": f"/models/{vrm_file.name}" if vrm_file else None,
        "models_config": models_cfg.get("agents", {}),
        "models_config_status": models_cfg_status,
        "configured_models": configured_models,
        "persona_voices": personas.list_persona_voice_presets(),
    }


# --- Projects & Meetings ---
@app.get("/api/projects", dependencies=[Depends(auth.require_auth)])
def api_list_projects() -> dict[str, Any]:
    return {"projects": db.list_projects()}


@app.post("/api/projects", dependencies=[Depends(auth.require_auth)])
def api_create_project(body: CreateProjectRequest) -> dict[str, Any]:
    if not body.name.strip():
        raise HTTPException(status_code=400, detail="案件名を入力してください。")
    return {"project": db.create_project(body.name, body.client_name)}


@app.get("/api/meetings", dependencies=[Depends(auth.require_auth)])
def api_list_meetings(project_id: str | None = None, status: str | None = None) -> dict[str, Any]:
    return {"meetings": db.list_meetings(project_id, status=status)}


@app.post("/api/meetings", dependencies=[Depends(auth.require_auth)])
def api_create_meeting(body: CreateMeetingRequest) -> dict[str, Any]:
    if not body.title.strip():
        raise HTTPException(status_code=400, detail="会議タイトルを入力してください。")
    serialized_items: list[dict[str, Any]] = []
    for item in body.agenda_items:
        if not item.title.strip():
            continue
        if item.allocated_minutes < 1 or item.allocated_minutes > 240:
            raise HTTPException(status_code=400, detail="議題の配分時間は1〜240分で入力してください。")
        serialized_items.append(
            {
                "title": item.title.strip(),
                "allocated_minutes": item.allocated_minutes,
                "goal": item.goal.strip(),
            }
        )
    return db.create_meeting(
        project_id=body.project_id,
        title=body.title,
        agenda=body.agenda,
        duration_minutes=body.duration_minutes,
        carry_over=body.carry_over,
        agenda_items=serialized_items,
    )


@app.get("/api/meetings/{meeting_id}", dependencies=[Depends(auth.require_auth)])
def api_get_meeting(meeting_id: str) -> dict[str, Any]:
    try:
        detail = db.get_meeting_detail(meeting_id)
        detail["summarizing"] = scribe_coordinator.is_summarizing(meeting_id)
        job_summary = db.get_scribe_job_summary(meeting_id)
        detail["scribe_status"] = {
            "pending_count": max(
                scribe_coordinator.pending_count(meeting_id),
                int(job_summary.get("pending_count", 0)),
            ),
            "failed_count": max(
                scribe_coordinator.failed_count(meeting_id),
                int(job_summary.get("failed_count", 0)),
            ),
            "last_error": str(job_summary.get("last_error") or ""),
        }
        return detail
    except KeyError:
        raise HTTPException(status_code=404, detail="会議が見つかりません。")


@app.delete("/api/meetings/{meeting_id}", dependencies=[Depends(auth.require_auth)])
def api_delete_meeting(meeting_id: str) -> dict[str, Any]:
    if scribe_coordinator.is_summarizing(meeting_id):
        raise HTTPException(status_code=409, detail="現在、議事録を確定中のため破棄できません。")
    try:
        db.delete_active_meeting(meeting_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    scribe_coordinator.discard_meeting(meeting_id)
    _pending_summary_drafts.pop(meeting_id, None)
    return {"deleted": True, "meeting_id": meeting_id}


# --- Utterances & Whisper Audio ---
def _initial_scribe_job_status(text: str, speaker: str, use_mock: bool) -> str:
    if not use_mock and agents.is_skippable_scribe_utterance(text, speaker):
        return "skipped"
    return "pending"


async def _process_utterance_and_scribe(
    meeting_id: str,
    text: str,
    speaker: str,
    source: str,
    model: str | None,
    use_mock: bool,
) -> dict[str, Any]:
    _ensure_meeting_active(meeting_id)
    initial_status = _initial_scribe_job_status(text, speaker, use_mock)
    utterance = db.add_utterance(
        meeting_id,
        text=text,
        speaker=speaker,
        source=source,
        scribe_job_status=initial_status,
        scribe_model=model,
        scribe_use_mock=use_mock,
    )
    async with scribe_coordinator.track_sync_scribe(meeting_id):
        await ws_manager.broadcast(meeting_id, "utterance.created", {"utterance": utterance})
        await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "thinking"})
        updated_board = await scribe_coordinator.run_sync_scribe(
            meeting_id=meeting_id,
            utterance=utterance,
            model=model,
            use_mock=use_mock,
            broadcast_board=True,
            already_tracked=True,
        )
    await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
    return {"utterance": utterance, "board": updated_board}


async def _record_utterance_and_enqueue_scribe(
    meeting_id: str,
    text: str,
    speaker: str,
    source: str,
    model: str | None,
    use_mock: bool,
) -> dict[str, Any]:
    """発言の保存・書記ジョブ登録を同一トランザクションで行い、書記LLMによるボード更新はバックグラウンドへ委譲する。"""
    _ensure_meeting_active(meeting_id)
    initial_status = _initial_scribe_job_status(text, speaker, use_mock)
    utterance = db.add_utterance(
        meeting_id,
        text=text,
        speaker=speaker,
        source=source,
        scribe_job_status=initial_status,
        scribe_model=model,
        scribe_use_mock=use_mock,
    )
    detail = db.get_meeting_detail(meeting_id)
    scribe_coordinator.enqueue(
        meeting_id=meeting_id,
        utterance=utterance,
        model=model,
        use_mock=use_mock,
        job_persisted=True,
    )
    await ws_manager.broadcast(meeting_id, "utterance.created", {"utterance": utterance})
    if not scribe_coordinator.is_summarizing(meeting_id):
        await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
    return {
        "utterance": utterance,
        "board": detail["board"],
        "agenda_state": detail["agenda_state"],
        "scribe_pending": True,
    }


async def _run_agenda_speech(
    meeting_id: str,
    detail: dict[str, Any],
    agenda_state: dict[str, Any],
    remaining_minutes: int,
    agenda_event: str,
    event_meta: dict[str, Any] | None,
    model: str | None,
    use_mock: bool,
    facilitator_id: str | None = None,
    speaker_id: int | None = None,
) -> dict[str, Any]:
    await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "thinking"})
    used_fallback = False
    try:
        async with scribe_coordinator.foreground_priority():
            res = await asyncio.to_thread(
                agents.run_facilitator,
                meeting_id,
                detail["meeting"]["agenda"],
                detail["utterances"],
                detail["board"],
                remaining_minutes,
                "",
                model,
                use_mock,
                agenda_state,
                agenda_event,
                event_meta,
                facilitator_id,
            )
    except Exception as exc:
        logger.warning(
            "Agenda speech LLM failed (meeting_id=%s, event=%s); falling back to template: %s",
            meeting_id,
            agenda_event,
            exc,
        )
        used_fallback = True
        res = agents.run_facilitator(
            meeting_id,
            detail["meeting"]["agenda"],
            detail["utterances"],
            detail["board"],
            remaining_minutes,
            "",
            model,
            True,
            agenda_state,
            agenda_event,
            event_meta,
            facilitator_id,
        )
        res["model"] = "fallback"

    resolved_speaker = personas.resolve_speaker_id(facilitator_id, speaker_id)
    wav_name = await asyncio.to_thread(
        audio.synthesize_voicevox,
        res["spoken_message"],
        None,
        resolved_speaker,
    )
    audio_url = f"/api/audio/{wav_name}" if wav_name else None
    speak_payload: dict[str, Any] = {
        "spoken_message": res["spoken_message"],
        "next_focus": res["next_focus"],
        "audio_url": audio_url,
        "model": res["model"],
        "fallback": used_fallback,
    }
    await ws_manager.broadcast(meeting_id, "facilitator.speak", speak_payload)
    return speak_payload


def _meeting_summary_fingerprint(detail: dict[str, Any]) -> tuple[int, int, str]:
    board_ver = int(detail["meeting"].get("board_version", 0))
    utterances = detail.get("utterances", [])
    last_uid = str(utterances[-1].get("id", "")) if utterances else ""
    return (board_ver, len(utterances), last_uid)


async def _build_summarizer_hold_json_response(
    meeting_id: str,
    exc: agents.SummarizerOmissionSuspectedError | agents.SummarizerInputLimitExceededError,
) -> JSONResponse:
    if not scribe_coordinator.is_summarizing(meeting_id):
        await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
    if isinstance(exc, agents.SummarizerOmissionSuspectedError):
        draft = exc.draft_result
        return JSONResponse(
            status_code=409,
            content={
                "detail": str(exc),
                "error_code": "summarizer_omission_suspected",
                "suspected_omissions": exc.suspected_omissions,
                "draft_summary": {
                    "spoken_closing": draft.get("spoken_closing", ""),
                    "next_actions": draft.get("next_actions", []),
                    "markdown_report": draft.get("markdown_report", ""),
                    "model": draft.get("model", ""),
                    "summary_meta": draft.get("summary_meta"),
                },
            },
        )
    return JSONResponse(
        status_code=409,
        content={
            "detail": str(exc),
            "error_code": "summarizer_input_limit_exceeded",
            "input_chars": exc.input_chars,
            "max_input_chars": exc.max_input_chars,
        },
    )


async def _execute_summarize_flow(
    meeting_id: str,
    detail: dict[str, Any],
    model: str | None,
    use_mock: bool,
    user_text: str | None = None,
    utterance: dict[str, Any] | None = None,
    facilitator_id: str | None = None,
    speaker_id: int | None = None,
    force_complete: bool = False,
) -> dict[str, Any]:
    persona = personas.get_persona(facilitator_id)
    resolved_speaker = personas.resolve_speaker_id(persona.id, speaker_id)
    try:
        async with scribe_coordinator.summarizing(meeting_id):
            await ws_manager.broadcast(meeting_id, "meeting.summarizing", {"summarizing": True})
            await scribe_coordinator.ensure_ready_for_summarize(meeting_id)
            async with scribe_coordinator.get_lock(meeting_id):
                detail = db.get_meeting_detail(meeting_id)
                if detail["meeting"].get("status") == "completed":
                    raise HTTPException(status_code=400, detail="この会議はすでに終了しています。")
                preview_agenda_state, snapshot_dt = db.preview_finalized_agenda_state(meeting_id)
                fingerprint = _meeting_summary_fingerprint(detail)

                cached_entry = _pending_summary_drafts.get(meeting_id) if force_complete else None
                if cached_entry and cached_entry.get("fingerprint") == fingerprint:
                    cached_draft = dict(cached_entry["draft"])
                    plain_board = {
                        cat: [str(it.get("content", "")).strip() for it in detail["board"].get(cat, [])]
                        for cat in db.CATEGORIES
                    }
                    cached_meta = dict(cached_draft.get("summary_meta") or {})
                    suspected = list(cached_meta.get("suspected_omissions") or [])
                    if suspected and "利用者確認の上" not in str(cached_meta.get("notice") or ""):
                        base_notice = str(cached_meta.get("notice") or "").strip()
                        suffix = f"（利用者確認の上、未照合アクション候補 {len(suspected)} 件を含む状態で確定しました）"
                        cached_meta["notice"] = f"{base_notice}{suffix}" if base_notice else suffix
                    cached_draft["summary_meta"] = cached_meta
                    cached_draft["markdown_report"] = agents.build_markdown(
                        detail["meeting"]["title"],
                        detail["meeting"]["agenda"],
                        plain_board,
                        list(cached_draft.get("next_actions") or []),
                        detail["utterances"],
                        agenda_state=preview_agenda_state,
                    )
                    sum_res = cached_draft
                else:
                    try:
                        async with scribe_coordinator.foreground_priority():
                            sum_res = await asyncio.to_thread(
                                agents.run_summarizer,
                                meeting_id,
                                detail["meeting"]["title"],
                                detail["meeting"]["agenda"],
                                detail["utterances"],
                                detail["board"],
                                model,
                                use_mock,
                                preview_agenda_state,
                                persona.id,
                                force_complete,
                            )
                    except agents.SummarizerOmissionSuspectedError as exc:
                        _pending_summary_drafts[meeting_id] = {
                            "fingerprint": fingerprint,
                            "draft": exc.draft_result,
                        }
                        raise

                _pending_summary_drafts.pop(meeting_id, None)
                final_agenda_state = db.complete_meeting_summary(
                    meeting_id,
                    sum_res["markdown_report"],
                    completed_at=snapshot_dt,
                )
    finally:
        if not scribe_coordinator.is_summarizing(meeting_id):
            await ws_manager.broadcast(meeting_id, "meeting.summarizing", {"summarizing": False})
    audio.cleanup_audio_cache()
    wav_name = await asyncio.to_thread(
        audio.synthesize_voicevox,
        sum_res["spoken_closing"],
        None,
        resolved_speaker,
    )
    audio_url = f"/api/audio/{wav_name}" if wav_name else None

    payload: dict[str, Any] = {
        "skipped": False,
        "replied": True,
        "listen_only": False,
        "is_summary": True,
        "spoken_closing": sum_res["spoken_closing"],
        "spoken_message": sum_res["spoken_closing"],
        "next_focus": "会議の締め・確定議事録を表示中",
        "next_actions": sum_res["next_actions"],
        "markdown_report": sum_res["markdown_report"],
        "audio_url": audio_url,
        "board": detail["board"],
        "agenda_state": final_agenda_state,
        "model": sum_res["model"],
        "summary_meta": sum_res.get("summary_meta"),
        "facilitator_id": persona.id,
        "facilitator_name": persona.surname,
        "speaker_id": resolved_speaker,
    }
    if user_text is not None:
        payload["transcribed_text"] = user_text
    if utterance is not None:
        payload["utterance"] = utterance

    await ws_manager.broadcast(meeting_id, "agenda.updated", {"agenda_state": final_agenda_state})
    await ws_manager.broadcast(
        meeting_id,
        "meeting.completed",
        {
            "meeting_id": meeting_id,
            "summary_markdown": sum_res["markdown_report"],
            "summary_meta": sum_res.get("summary_meta"),
        },
    )
    await ws_manager.broadcast(
        meeting_id,
        "facilitator.speak",
        {
            "spoken_message": sum_res["spoken_closing"],
            "next_focus": "会議の締め・まとめ完了",
            "audio_url": audio_url,
            "model": sum_res["model"],
        },
    )
    return payload


async def _execute_agenda_voice_command(
    meeting_id: str,
    detail: dict[str, Any],
    cmd: str,
    extend_minutes: int,
    remaining_minutes: int,
    model: str | None,
    use_mock: bool,
    user_text: str,
    utterance: dict[str, Any],
    facilitator_id: str | None = None,
    speaker_id: int | None = None,
) -> dict[str, Any]:
    persona = personas.get_persona(facilitator_id)
    if cmd == "start_agenda":
        state, prev_item, cur_item = db.start_agenda(meeting_id, None)
        agenda_event = "transition" if prev_item else "start"
        event_meta = {"previous_item": prev_item, "item": cur_item}
    elif cmd == "next_agenda":
        state, prev_item, cur_item = db.advance_agenda(meeting_id, skip_current=False)
        agenda_event = "transition" if cur_item else "all_done"
        event_meta = {"previous_item": prev_item, "item": cur_item}
    else:
        state, updated_item = db.extend_agenda_item(meeting_id, None, extend_minutes)
        agenda_event = "extend"
        event_meta = {"item": updated_item, "add_minutes": extend_minutes}

    await ws_manager.broadcast(meeting_id, "agenda.updated", {"agenda_state": state})
    eff_remaining = state["total_remaining_minutes"] if state.get("total_count") else remaining_minutes
    speech = await _run_agenda_speech(
        meeting_id,
        detail,
        state,
        eff_remaining or remaining_minutes,
        agenda_event,
        event_meta,
        model,
        use_mock,
        facilitator_id=persona.id,
        speaker_id=speaker_id,
    )
    return {
        "skipped": False,
        "replied": True,
        "listen_only": False,
        "is_summary": False,
        "transcribed_text": user_text,
        "utterance": utterance,
        "spoken_message": speech["spoken_message"],
        "next_focus": speech["next_focus"],
        "audio_url": speech["audio_url"],
        "board": detail["board"],
        "agenda_state": state,
        "model": speech["model"],
        "facilitator_id": persona.id,
        "facilitator_name": persona.surname,
    }


@app.post("/api/meetings/{meeting_id}/utterances", dependencies=[Depends(auth.require_auth)])
async def api_add_utterance(meeting_id: str, body: UtteranceRequest) -> dict[str, Any]:
    _ensure_meeting_active(meeting_id)
    if not body.text.strip():
        raise HTTPException(status_code=400, detail="発言テキストが空です。")
    try:
        return await _process_utterance_and_scribe(
            meeting_id=meeting_id,
            text=body.text,
            speaker=body.speaker,
            source="manual",
            model=body.model,
            use_mock=body.use_mock,
        )
    except HTTPException:
        if not scribe_coordinator.is_summarizing(meeting_id):
            await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
        raise
    except Exception as exc:
        if not scribe_coordinator.is_summarizing(meeting_id):
            await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
        raise HTTPException(status_code=502, detail=str(exc))


@app.post("/api/meetings/{meeting_id}/audio", dependencies=[Depends(auth.require_auth)])
async def api_upload_audio(
    meeting_id: str,
    file: UploadFile = File(...),
    speaker: str = Form("参加者"),
    model: str = Form(""),
    use_mock: bool = Form(False),
    facilitator_id: str = Form("hinata"),
) -> dict[str, Any]:
    _ensure_meeting_active(meeting_id)
    raw = await file.read()
    if not raw:
        await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
        return {
            "transcribed_text": "",
            "skipped": True,
            "error_type": "audio_input_error",
            "retry_message": audio.AUDIO_RETRY_MESSAGE,
        }

    await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "thinking"})
    try:
        text = await asyncio.to_thread(
            audio.transcribe_audio_bytes,
            raw,
            file.filename or "speech.webm",
            facilitator_id,
        )
    except audio.AudioDecodeError as exc:
        logger.warning("Audio decode error in /audio (meeting_id=%s): %s", meeting_id, exc)
        await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
        return {
            "transcribed_text": "",
            "skipped": True,
            "error_type": exc.error_type,
            "retry_message": str(exc),
        }
    except audio.WhisperModelUnavailableError as exc:
        logger.error("Whisper model unavailable in /audio (meeting_id=%s): %s", meeting_id, exc)
        await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
        raise HTTPException(status_code=503, detail=str(exc))
    except audio.WhisperRuntimeError as exc:
        logger.error("Whisper runtime error in /audio (meeting_id=%s): %s", meeting_id, exc)
        await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
        raise HTTPException(status_code=500, detail=str(exc))
    except Exception as exc:
        logger.exception("Whisper transcription error in /audio (meeting_id=%s)", meeting_id)
        await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
        raise HTTPException(status_code=500, detail=f"Whisper実行環境エラー: {exc}")

    if not text.strip():
        await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
        return {"transcribed_text": "", "skipped": True}

    result = await _record_utterance_and_enqueue_scribe(
        meeting_id=meeting_id,
        text=text,
        speaker=speaker,
        source="stt",
        model=model or None,
        use_mock=use_mock,
    )
    result["transcribed_text"] = text
    return result


@app.post("/api/meetings/{meeting_id}/voice-chat", dependencies=[Depends(auth.require_auth)])
async def api_voice_chat(
    meeting_id: str,
    file: UploadFile = File(...),
    remaining_minutes: int = Form(15),
    model: str = Form(""),
    use_mock: bool = Form(False),
    facilitator_id: str = Form("hinata"),
    response_mode: str = Form("name_only"),
    speaker_id: str = Form(""),
    expect_reply: bool = Form(False),
) -> dict[str, Any]:
    """マイク音声をWhisperで文字起こしし、呼びかけ時は音声返答、通常会話時は裏で議事ボード記録のみ行う。"""
    _ensure_meeting_active(meeting_id)
    raw = await file.read()
    if not raw:
        await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
        return {
            "skipped": True,
            "replied": False,
            "listen_only": False,
            "transcribed_text": "",
            "error_type": "audio_input_error",
            "retry_message": audio.AUDIO_RETRY_MESSAGE,
        }

    persona = personas.get_persona(facilitator_id)
    resolved_speaker = personas.resolve_speaker_id(persona.id, _parse_optional_int(speaker_id))
    resolved_mode = personas.normalize_response_mode(response_mode)

    await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "thinking"})
    try:
        user_text = await asyncio.to_thread(
            audio.transcribe_audio_bytes,
            raw,
            file.filename or "talk.webm",
            persona.id,
        )
    except audio.AudioDecodeError as exc:
        logger.warning("Audio decode error in /voice-chat (meeting_id=%s): %s", meeting_id, exc)
        await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
        return {
            "skipped": True,
            "replied": False,
            "listen_only": False,
            "transcribed_text": "",
            "error_type": exc.error_type,
            "retry_message": str(exc),
        }
    except audio.WhisperModelUnavailableError as exc:
        logger.error("Whisper model unavailable in /voice-chat (meeting_id=%s): %s", meeting_id, exc)
        await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
        raise HTTPException(status_code=503, detail=str(exc))
    except audio.WhisperRuntimeError as exc:
        logger.error("Whisper runtime error in /voice-chat (meeting_id=%s): %s", meeting_id, exc)
        await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
        raise HTTPException(status_code=500, detail=str(exc))
    except Exception as exc:
        logger.exception("Whisper transcription error in /voice-chat (meeting_id=%s)", meeting_id)
        await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
        raise HTTPException(status_code=500, detail=f"Whisper実行環境エラー: {exc}")

    if not user_text.strip():
        await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
        return {"skipped": True, "replied": False, "listen_only": False, "transcribed_text": ""}

    try:
        detail = _ensure_meeting_active(meeting_id)

        addressed, match_reason = personas.is_addressed_to_facilitator(
            user_text, persona.id, resolved_mode, expect_reply=expect_reply
        )
        if not addressed:
            scribe_res = await _record_utterance_and_enqueue_scribe(
                meeting_id=meeting_id,
                text=user_text,
                speaker="参加者",
                source="stt",
                model=model or None,
                use_mock=use_mock,
            )
            return {
                "skipped": False,
                "replied": False,
                "listen_only": True,
                "scribe_pending": True,
                "match_reason": match_reason,
                "is_summary": False,
                "transcribed_text": user_text,
                "utterance": scribe_res["utterance"],
                "board": scribe_res["board"],
                "agenda_state": scribe_res["agenda_state"],
                "facilitator_id": persona.id,
                "facilitator_name": persona.surname,
            }

        # 声で「会議を締めて／終わりにします／まとめて」と言われた場合はまとめ役を自動実行
        if agents.is_close_meeting_request(user_text):
            utterance = db.add_utterance(
                meeting_id,
                text=user_text,
                speaker="進行指示",
                source="stt",
                scribe_job_status="skipped",
                scribe_model=model or None,
                scribe_use_mock=use_mock,
            )
            await ws_manager.broadcast(meeting_id, "utterance.created", {"utterance": utterance})
            detail = db.get_meeting_detail(meeting_id)
            return await _execute_summarize_flow(
                meeting_id,
                detail,
                model or None,
                use_mock,
                user_text=user_text,
                utterance=utterance,
                facilitator_id=persona.id,
                speaker_id=resolved_speaker,
            )

        # 声で「会議を始めて」「次の議題へ」「5分延長して」等のアジェンダ操作が指示された場合
        cmd, cmd_minutes = agents.detect_agenda_voice_command(user_text)
        if cmd is not None and detail["agenda_state"]["total_count"] > 0:
            utterance = db.add_utterance(
                meeting_id,
                text=user_text,
                speaker="進行指示",
                source="stt",
                scribe_job_status="skipped",
                scribe_model=model or None,
                scribe_use_mock=use_mock,
            )
            await ws_manager.broadcast(meeting_id, "utterance.created", {"utterance": utterance})
            detail = db.get_meeting_detail(meeting_id)
            return await _execute_agenda_voice_command(
                meeting_id=meeting_id,
                detail=detail,
                cmd=cmd,
                extend_minutes=cmd_minutes or 5,
                remaining_minutes=remaining_minutes,
                model=model or None,
                use_mock=use_mock,
                user_text=user_text,
                utterance=utterance,
                facilitator_id=persona.id,
                speaker_id=resolved_speaker,
            )

        voice_job_status = _initial_scribe_job_status(user_text, "音声対話", use_mock)
        utterance = db.add_utterance(
            meeting_id,
            text=user_text,
            speaker="音声対話",
            source="stt",
            scribe_job_status=voice_job_status,
            scribe_model=model or None,
            scribe_use_mock=use_mock,
        )
        pending_token: asyncio.Event | None = scribe_coordinator.begin_pending_scribe(meeting_id)
        try:
            await ws_manager.broadcast(meeting_id, "utterance.created", {"utterance": utterance})
            detail = db.get_meeting_detail(meeting_id)

            async with scribe_coordinator.foreground_priority():
                turn = await asyncio.to_thread(
                    agents.run_voice_turn,
                    meeting_id,
                    user_text,
                    detail["meeting"]["agenda"],
                    detail["utterances"],
                    detail["board"],
                    remaining_minutes,
                    model or None,
                    use_mock,
                    detail["agenda_state"],
                    persona.id,
                    True,
                )

            # ローカルLLMが文脈から「締め・まとめ依頼(summarize)」と判定した場合も、明示的終了指示のときのみ確定処理を実行する
            if turn.get("action") == "summarize":
                if agents.is_close_meeting_request(user_text):
                    if voice_job_status != "skipped":
                        db.update_scribe_job_status(utterance["id"], "skipped")
                    scribe_coordinator.end_pending_scribe(meeting_id, pending_token)
                    pending_token = None
                    return await _execute_summarize_flow(
                        meeting_id,
                        detail,
                        model or None,
                        use_mock,
                        user_text=user_text,
                        utterance=utterance,
                        facilitator_id=persona.id,
                        speaker_id=resolved_speaker,
                    )
                turn["action"] = "facilitate"
                if not str(turn.get("spoken_message", "")).strip():
                    turn["spoken_message"] = (
                        "ここまでの内容を整理して継続します。"
                        "会議を終了して議事録を確定する場合は「会議を終了してください」とお伝えください。"
                    )

            if turn.get("action") in ("start_agenda", "next_agenda", "extend_agenda") and detail["agenda_state"]["total_count"] > 0:
                if voice_job_status != "skipped":
                    db.update_scribe_job_status(utterance["id"], "skipped")
                scribe_coordinator.end_pending_scribe(meeting_id, pending_token)
                pending_token = None
                return await _execute_agenda_voice_command(
                    meeting_id=meeting_id,
                    detail=detail,
                    cmd=str(turn["action"]),
                    extend_minutes=int(turn.get("extend_minutes") or 5),
                    remaining_minutes=remaining_minutes,
                    model=model or None,
                    use_mock=use_mock,
                    user_text=user_text,
                    utterance=utterance,
                    facilitator_id=persona.id,
                    speaker_id=resolved_speaker,
                )

            if turn.get("action") == "record_and_reply":
                updated_board = await scribe_coordinator.run_sync_scribe(
                    meeting_id=meeting_id,
                    utterance=utterance,
                    model=model or None,
                    use_mock=use_mock,
                    broadcast_board=True,
                    already_tracked=True,
                )
            else:
                if voice_job_status != "skipped":
                    db.update_scribe_job_status(utterance["id"], "skipped")
                updated_board = db.get_meeting_detail(meeting_id)["board"]
        finally:
            scribe_coordinator.end_pending_scribe(meeting_id, pending_token)
            pending_token = None

        wav_name = await asyncio.to_thread(
            audio.synthesize_voicevox,
            turn["spoken_message"],
            None,
            resolved_speaker,
        )
        audio_url = f"/api/audio/{wav_name}" if wav_name else None
        payload = {
            "skipped": False,
            "replied": True,
            "listen_only": False,
            "match_reason": match_reason,
            "is_summary": False,
            "transcribed_text": user_text,
            "utterance": utterance,
            "spoken_message": turn["spoken_message"],
            "next_focus": turn["next_focus"],
            "audio_url": audio_url,
            "board": updated_board,
            "agenda_state": detail["agenda_state"],
            "model": turn["model"],
            "facilitator_id": persona.id,
            "facilitator_name": persona.surname,
        }
        await ws_manager.broadcast(meeting_id, "facilitator.speak", payload)
        return payload
    except (
        agents.SummarizerOmissionSuspectedError,
        agents.SummarizerInputLimitExceededError,
    ) as exc:
        return await _build_summarizer_hold_json_response(meeting_id, exc)
    except scribe_queue.MeetingSummarizingError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except scribe_queue.ScribeNotReadyError as exc:
        if not scribe_coordinator.is_summarizing(meeting_id):
            await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
        raise HTTPException(status_code=409, detail=str(exc))
    except HTTPException:
        if not scribe_coordinator.is_summarizing(meeting_id):
            await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
        raise
    except Exception as exc:
        if not scribe_coordinator.is_summarizing(meeting_id):
            await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
        raise HTTPException(status_code=502, detail=str(exc))


def _validate_patch_expected_version(raw: Any) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise HTTPException(status_code=400, detail="expected_version は 1 以上の整数で指定してください。")
    return raw


def _parse_delete_expected_version(raw: str | int | None) -> int | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise HTTPException(status_code=400, detail="expected_version は 1 以上の整数で指定してください。")
    if isinstance(raw, int):
        if raw < 1:
            raise HTTPException(status_code=400, detail="expected_version は 1 以上の整数で指定してください。")
        return raw
    if isinstance(raw, str) and re.fullmatch(r"[1-9][0-9]*", raw):
        return int(raw)
    raise HTTPException(status_code=400, detail="expected_version は 1 以上の整数で指定してください。")


# --- Manual Board Edit / Lock ---
@app.patch("/api/meetings/{meeting_id}/board-items", dependencies=[Depends(auth.require_auth)])
async def api_patch_board_item(meeting_id: str, body: BoardItemPatchRequest) -> dict[str, Any]:
    _ensure_meeting_active(meeting_id)
    if not body.content.strip():
        raise HTTPException(status_code=400, detail="項目内容を入力してください。")
    validated_version = _validate_patch_expected_version(body.expected_version)
    try:
        board = db.upsert_manual_board_item(
            meeting_id=meeting_id,
            category=body.category,
            content=body.content,
            item_id=body.item_id,
            is_locked=body.is_locked,
            expected_version=validated_version,
        )
    except db.BoardItemNotFoundError as exc:
        return JSONResponse(
            status_code=409,
            content={
                "detail": str(exc),
                "error_code": "board_item_conflict",
                "board": db.get_meeting_detail(meeting_id)["board"],
            },
        )
    except db.BoardItemVersionConflictError as exc:
        return JSONResponse(
            status_code=409,
            content={
                "detail": str(exc),
                "error_code": "board_item_version_conflict",
                "current_item": exc.current_item,
                "board": db.get_meeting_detail(meeting_id)["board"],
            },
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    await ws_manager.broadcast(meeting_id, "board.updated", {"board": board})
    return {"board": board}


@app.delete("/api/meetings/{meeting_id}/board-items/{item_id}", dependencies=[Depends(auth.require_auth)])
async def api_delete_board_item(
    meeting_id: str,
    item_id: str,
    expected_version: str | int | None = None,
) -> Any:
    _ensure_meeting_active(meeting_id)
    validated_version = _parse_delete_expected_version(expected_version)
    try:
        board = db.delete_board_item(
            meeting_id,
            item_id,
            expected_version=validated_version,
        )
    except db.BoardItemNotFoundError as exc:
        return JSONResponse(
            status_code=409,
            content={
                "detail": str(exc),
                "error_code": "board_item_conflict",
                "board": db.get_meeting_detail(meeting_id)["board"],
            },
        )
    except db.BoardItemVersionConflictError as exc:
        return JSONResponse(
            status_code=409,
            content={
                "detail": str(exc),
                "error_code": "board_item_version_conflict",
                "current_item": exc.current_item,
                "board": db.get_meeting_detail(meeting_id)["board"],
            },
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    await ws_manager.broadcast(meeting_id, "board.updated", {"board": board})
    return {"board": board}


# --- Agenda Timekeeper ---
@app.post("/api/meetings/{meeting_id}/agenda/start", dependencies=[Depends(auth.require_auth)])
async def api_agenda_start(meeting_id: str, body: AgendaStartRequest) -> dict[str, Any]:
    detail = _ensure_meeting_active(meeting_id)
    try:
        state, prev_item, cur_item = db.start_agenda(meeting_id, body.item_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    await ws_manager.broadcast(meeting_id, "agenda.updated", {"agenda_state": state})
    if not body.speak:
        return {"agenda_state": state}

    agenda_event = "transition" if prev_item else "start"
    try:
        speech = await _run_agenda_speech(
            meeting_id=meeting_id,
            detail=detail,
            agenda_state=state,
            remaining_minutes=state["total_remaining_minutes"] or detail["meeting"]["duration_minutes"],
            agenda_event=agenda_event,
            event_meta={"previous_item": prev_item, "item": cur_item},
            model=body.model,
            use_mock=body.use_mock,
            facilitator_id=body.facilitator_id,
            speaker_id=body.speaker_id,
        )
        return {"agenda_state": state, **speech}
    except Exception as exc:
        await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
        raise HTTPException(status_code=502, detail=str(exc))


@app.post("/api/meetings/{meeting_id}/agenda/next", dependencies=[Depends(auth.require_auth)])
async def api_agenda_next(meeting_id: str, body: AgendaAdvanceRequest) -> dict[str, Any]:
    detail = _ensure_meeting_active(meeting_id)
    try:
        state, prev_item, cur_item = db.advance_agenda(meeting_id, skip_current=body.skip_current)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    await ws_manager.broadcast(meeting_id, "agenda.updated", {"agenda_state": state})
    if not body.speak:
        return {"agenda_state": state}

    agenda_event = "transition" if cur_item else "all_done"
    try:
        speech = await _run_agenda_speech(
            meeting_id=meeting_id,
            detail=detail,
            agenda_state=state,
            remaining_minutes=state["total_remaining_minutes"] or 5,
            agenda_event=agenda_event,
            event_meta={"previous_item": prev_item, "item": cur_item},
            model=body.model,
            use_mock=body.use_mock,
            facilitator_id=body.facilitator_id,
            speaker_id=body.speaker_id,
        )
        return {"agenda_state": state, **speech}
    except Exception as exc:
        await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
        raise HTTPException(status_code=502, detail=str(exc))


@app.post("/api/meetings/{meeting_id}/agenda/pause-toggle", dependencies=[Depends(auth.require_auth)])
async def api_agenda_pause_toggle(meeting_id: str) -> dict[str, Any]:
    _ensure_meeting_active(meeting_id)
    try:
        state, is_paused = db.toggle_pause_agenda(meeting_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    await ws_manager.broadcast(meeting_id, "agenda.updated", {"agenda_state": state})
    return {"agenda_state": state, "is_paused": is_paused}


@app.post("/api/meetings/{meeting_id}/agenda/extend", dependencies=[Depends(auth.require_auth)])
async def api_agenda_extend(meeting_id: str, body: AgendaExtendRequest) -> dict[str, Any]:
    detail = _ensure_meeting_active(meeting_id)
    if body.add_minutes < 1 or body.add_minutes > 120:
        raise HTTPException(status_code=400, detail="延長時間は1〜120分で指定してください。")
    try:
        state, updated_item = db.extend_agenda_item(meeting_id, body.item_id, body.add_minutes)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    await ws_manager.broadcast(meeting_id, "agenda.updated", {"agenda_state": state})
    if not body.speak:
        return {"agenda_state": state}

    try:
        speech = await _run_agenda_speech(
            meeting_id=meeting_id,
            detail=detail,
            agenda_state=state,
            remaining_minutes=state["total_remaining_minutes"] or body.add_minutes,
            agenda_event="extend",
            event_meta={"item": updated_item, "add_minutes": body.add_minutes},
            model=body.model,
            use_mock=body.use_mock,
            facilitator_id=body.facilitator_id,
            speaker_id=body.speaker_id,
        )
        return {"agenda_state": state, **speech}
    except Exception as exc:
        await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
        raise HTTPException(status_code=502, detail=str(exc))


@app.post("/api/meetings/{meeting_id}/agenda/auto-notify", dependencies=[Depends(auth.require_auth)])
async def api_agenda_auto_notify(meeting_id: str, body: AgendaAutoNotifyRequest) -> dict[str, Any]:
    detail = _ensure_meeting_active(meeting_id)
    if body.event_type not in ("warning", "overtime"):
        raise HTTPException(status_code=400, detail="event_type は warning または overtime のみ指定可能です。")

    claimed = db.claim_agenda_notification(meeting_id, body.item_id, body.event_type)
    state = db.build_agenda_state(meeting_id)
    if claimed is None:
        return {"triggered": False, "agenda_state": state}

    await ws_manager.broadcast(meeting_id, "agenda.updated", {"agenda_state": state})
    try:
        speech = await _run_agenda_speech(
            meeting_id=meeting_id,
            detail=detail,
            agenda_state=state,
            remaining_minutes=state["total_remaining_minutes"] or 5,
            agenda_event=body.event_type,
            event_meta={"item": claimed},
            model=body.model,
            use_mock=body.use_mock,
            facilitator_id=body.facilitator_id,
            speaker_id=body.speaker_id,
        )
        return {
            "triggered": True,
            "event_type": body.event_type,
            "agenda_state": state,
            **speech,
        }
    except Exception as exc:
        await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
        raise HTTPException(status_code=502, detail=str(exc))


# --- Facilitator & Summarizer ---
@app.post("/api/voice/preview", dependencies=[Depends(auth.require_auth)])
async def api_voice_preview(body: VoicePreviewRequest) -> dict[str, Any]:
    """設定画面での試聴用に、アバター別の選択ボイスで挨拶フレーズを合成して返す。"""
    persona = personas.get_persona(body.facilitator_id)
    resolved_speaker = personas.resolve_speaker_id(persona.id, body.speaker_id)
    preview_text = (
        f"こんにちは、進行を担当する{persona.surname}です。"
        "この声で会議の進行と記録をサポートしますね。"
    )
    wav_name = await asyncio.to_thread(
        audio.synthesize_voicevox,
        preview_text,
        f"preview_{persona.id}",
        resolved_speaker,
    )
    audio_url = f"/api/audio/{wav_name}" if wav_name else None
    return {
        "spoken_message": preview_text,
        "audio_url": audio_url,
        "facilitator_id": persona.id,
        "facilitator_name": persona.surname,
        "speaker_id": resolved_speaker,
    }


@app.post("/api/meetings/{meeting_id}/greet", dependencies=[Depends(auth.require_auth)])
async def api_greet(meeting_id: str, body: GreetRequest) -> dict[str, Any]:
    """会議ステージ起動時のファシリテーター自己紹介・挨拶音声を生成して返す。"""
    try:
        detail = db.get_meeting_detail(meeting_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="会議が見つかりません。")

    persona = personas.get_persona(body.facilitator_id)
    resolved_speaker = personas.resolve_speaker_id(persona.id, body.speaker_id)
    if detail["meeting"].get("status") == "completed":
        return {
            "skipped": True,
            "spoken_message": "この会議は完了済みです。右のボード・ログから記録内容を確認できます。",
            "audio_url": None,
            "facilitator_id": persona.id,
            "facilitator_name": persona.surname,
            "speaker_id": resolved_speaker,
        }

    greeting_text = persona.build_greeting()
    wav_name = await asyncio.to_thread(
        audio.synthesize_voicevox,
        greeting_text,
        f"greet_{persona.id}",
        resolved_speaker,
    )
    audio_url = f"/api/audio/{wav_name}" if wav_name else None
    payload = {
        "skipped": False,
        "spoken_message": greeting_text,
        "audio_url": audio_url,
        "facilitator_id": persona.id,
        "facilitator_name": persona.surname,
        "speaker_id": resolved_speaker,
    }
    await ws_manager.broadcast(meeting_id, "facilitator.speak", payload)
    return payload


@app.post("/api/meetings/{meeting_id}/facilitate", dependencies=[Depends(auth.require_auth)])
async def api_facilitate(meeting_id: str, body: FacilitateRequest) -> dict[str, Any]:
    try:
        detail = db.get_meeting_detail(meeting_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="会議が見つかりません。")
    await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "thinking"})
    try:
        agenda_state = detail["agenda_state"]
        eff_remaining = (
            agenda_state["total_remaining_minutes"]
            if agenda_state.get("has_started") and agenda_state.get("total_count", 0) > 0
            else body.remaining_minutes
        )
        async with scribe_coordinator.foreground_priority():
            res = await asyncio.to_thread(
                agents.run_facilitator,
                meeting_id,
                detail["meeting"]["agenda"],
                detail["utterances"],
                detail["board"],
                eff_remaining,
                body.question,
                body.model,
                body.use_mock,
                agenda_state,
                "",
                None,
                body.facilitator_id,
            )
        resolved_speaker = personas.resolve_speaker_id(body.facilitator_id, body.speaker_id)
        wav_name = await asyncio.to_thread(
            audio.synthesize_voicevox,
            res["spoken_message"],
            None,
            resolved_speaker,
        )
        audio_url = f"/api/audio/{wav_name}" if wav_name else None
        payload = {
            "spoken_message": res["spoken_message"],
            "next_focus": res["next_focus"],
            "audio_url": audio_url,
            "model": res["model"],
        }
        await ws_manager.broadcast(meeting_id, "facilitator.speak", payload)
        return payload
    except Exception as exc:
        await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
        raise HTTPException(status_code=502, detail=str(exc))


@app.post("/api/meetings/{meeting_id}/summarize", dependencies=[Depends(auth.require_auth)])
async def api_summarize(meeting_id: str, body: SummarizeRequest) -> Any:
    detail = _ensure_meeting_active(meeting_id)
    await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "thinking"})
    try:
        return await _execute_summarize_flow(
            meeting_id=meeting_id,
            detail=detail,
            model=body.model,
            use_mock=body.use_mock,
            facilitator_id=body.facilitator_id,
            speaker_id=body.speaker_id,
            force_complete=body.force_complete,
        )
    except (
        agents.SummarizerOmissionSuspectedError,
        agents.SummarizerInputLimitExceededError,
    ) as exc:
        return await _build_summarizer_hold_json_response(meeting_id, exc)
    except scribe_queue.MeetingSummarizingError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except scribe_queue.ScribeNotReadyError as exc:
        if not scribe_coordinator.is_summarizing(meeting_id):
            await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
        raise HTTPException(status_code=409, detail=str(exc))
    except HTTPException:
        if not scribe_coordinator.is_summarizing(meeting_id):
            await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
        raise
    except Exception as exc:
        if not scribe_coordinator.is_summarizing(meeting_id):
            await ws_manager.broadcast(meeting_id, "avatar.state", {"state": "idle"})
        raise HTTPException(status_code=502, detail=str(exc))


@app.get("/api/audio/{filename}", dependencies=[Depends(auth.require_auth)])
def api_get_audio(filename: str) -> FileResponse:
    safe_name = Path(filename).name
    target = config.DATA_DIR / "audio_cache" / safe_name
    if not target.is_file():
        raise HTTPException(status_code=404, detail="音声ファイルが見つかりません。")
    return FileResponse(str(target), media_type="audio/wav")


# --- WebSocket ---
@app.websocket("/ws/meetings/{meeting_id}")
async def ws_meeting(websocket: WebSocket, meeting_id: str) -> None:
    token = websocket.cookies.get(auth.COOKIE_NAME)
    if not auth.is_valid_session_token(token):
        await websocket.close(code=1008)
        return

    await ws_manager.connect(meeting_id, websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        ws_manager.disconnect(meeting_id, websocket)


# --- Static Videos, VRM Models & Built SPA ---
config.VIDEOS_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/videos", StaticFiles(directory=str(config.VIDEOS_DIR)), name="videos")

config.MODELS_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/models", StaticFiles(directory=str(config.MODELS_DIR)), name="models")

if config.FRONTEND_DIST_DIR.is_dir():
    app.mount("/", StaticFiles(directory=str(config.FRONTEND_DIST_DIR), html=True), name="spa")
