from __future__ import annotations

import hashlib
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from backend import config, personas

_whisper_instance: Any = None


def check_voicevox() -> dict[str, Any]:
    url = f"{config.VOICEVOX_BASE_URL}/version"
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=2.0) as res:
            ver = res.read().decode("utf-8").strip().strip('"')
            return {"connected": True, "version": ver}
    except Exception as exc:
        return {"connected": False, "reason": str(exc)}


def synthesize_voicevox(text: str, cache_key: str | None = None) -> str | None:
    """VOICEVOX Engineで音声合成し、保存したWAVファイル名を返す（未接続時はNoneを返してブラウザ音声へフォールバック）。"""
    cleaned = text.strip()
    if not cleaned:
        return None

    speaker = config.VOICEVOX_SPEAKER_ID
    cache_dir = config.DATA_DIR / "audio_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    cached_filename: str | None = None
    if cache_key:
        digest = hashlib.sha256(f"{speaker}:{cache_key}:{cleaned}".encode("utf-8")).hexdigest()[:24]
        cached_filename = f"cached_{digest}.wav"
        if (cache_dir / cached_filename).is_file():
            return cached_filename

    query_params = urllib.parse.urlencode({"text": cleaned, "speaker": speaker})
    query_url = f"{config.VOICEVOX_BASE_URL}/audio_query?{query_params}"
    synth_url = f"{config.VOICEVOX_BASE_URL}/synthesis?speaker={speaker}"

    try:
        q_req = urllib.request.Request(query_url, data=b"", method="POST")
        with urllib.request.urlopen(q_req, timeout=15.0) as q_res:
            audio_query_json = q_res.read()

        s_req = urllib.request.Request(
            synth_url,
            data=audio_query_json,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(s_req, timeout=30.0) as s_res:
            wav_bytes = s_res.read()

        filename = cached_filename or f"{uuid.uuid4().hex}.wav"
        (cache_dir / filename).write_bytes(wav_bytes)
        return filename
    except Exception:
        return None


def cleanup_audio_cache(max_age_seconds: int = 86400) -> int:
    """一定時間以上経過した古いVOICEVOX生成音声キャッシュ(.wav)を削除し、削除件数を返す。"""
    cache_dir = config.DATA_DIR / "audio_cache"
    if not cache_dir.is_dir():
        return 0
    now = time.time()
    removed = 0
    for path in cache_dir.glob("*.wav"):
        try:
            if now - path.stat().st_mtime > max_age_seconds:
                path.unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    return removed


def _get_whisper_model() -> Any:
    global _whisper_instance
    if _whisper_instance is None:
        from faster_whisper import WhisperModel  # type: ignore

        model_dir = config.DATA_DIR / "whisper_models"
        model_dir.mkdir(parents=True, exist_ok=True)
        _whisper_instance = WhisperModel(
            config.WHISPER_MODEL,
            device=config.WHISPER_DEVICE,
            compute_type=config.WHISPER_COMPUTE_TYPE,
            download_root=str(model_dir),
        )
    return _whisper_instance


def transcribe_audio_bytes(
    raw_bytes: bytes,
    filename_hint: str = "audio.webm",
    facilitator_id: str | None = None,
) -> str:
    """ブラウザ録音データ（WebM/MP4/WAV等）をffmpegで16kHz WAVに正規化し、faster-whisper + VADで文字起こしする。"""
    suffix = Path(filename_hint).suffix or ".webm"
    with tempfile.TemporaryDirectory() as tmpdir:
        src_path = Path(tmpdir) / f"input{suffix}"
        wav_path = Path(tmpdir) / "normalized.wav"
        src_path.write_bytes(raw_bytes)

        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(src_path),
                "-ar",
                "16000",
                "-ac",
                "1",
                str(wav_path),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        model = _get_whisper_model()
        segments, _ = model.transcribe(
            str(wav_path),
            language="ja",
            initial_prompt=personas.build_whisper_initial_prompt(facilitator_id),
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 400},
        )
        text = "".join(seg.text for seg in segments).strip()
        return text
