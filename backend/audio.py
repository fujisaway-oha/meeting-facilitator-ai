from __future__ import annotations

import argparse
import hashlib
import logging
import os
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from backend import config, personas

logger = logging.getLogger(__name__)

_whisper_instance: Any = None


class WhisperModelUnavailableError(RuntimeError):
    """Whisperモデルがローカル未取得かつダウンロード失敗した場合のエラー。"""


class AudioDecodeError(RuntimeError):
    """録音データの変換（ffmpeg）に失敗した場合のエラー（極端に短い録音・破損データ等）。"""


AUDIO_RETRY_MESSAGE = "音声をうまく聞き取れませんでした。もう一度言ってください。"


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


def get_whisper_model_dir() -> Path:
    model_dir = config.DATA_DIR / "whisper_models"
    model_dir.mkdir(parents=True, exist_ok=True)
    return model_dir


def check_whisper(model_name: str | None = None) -> dict[str, Any]:
    """Whisperモデルがローカルキャッシュに存在するか軽量確認する（モデル本体はロードしない）。"""
    target = (model_name or config.WHISPER_MODEL).strip()
    model_dir = get_whisper_model_dir()
    info: dict[str, Any] = {
        "model": target,
        "device": config.WHISPER_DEVICE,
        "ready": False,
        "cache_dir": str(model_dir),
    }

    if _whisper_instance is not None and target == config.WHISPER_MODEL:
        info["ready"] = True
        return info

    if os.path.isdir(target):
        info["ready"] = True
        return info

    try:
        from faster_whisper.utils import download_model  # type: ignore

        download_model(target, cache_dir=str(model_dir), local_files_only=True)
        info["ready"] = True
    except Exception:
        info["ready"] = False
    return info


def download_whisper_model(model_name: str | None = None) -> str:
    """Whisperモデルを事前にダウンロードしてローカルキャッシュへ保存する。"""
    from faster_whisper.utils import download_model  # type: ignore

    target = (model_name or config.WHISPER_MODEL).strip()
    model_dir = get_whisper_model_dir()
    return str(download_model(target, cache_dir=str(model_dir), local_files_only=False))


def _get_whisper_model() -> Any:
    global _whisper_instance
    if _whisper_instance is None:
        from faster_whisper import WhisperModel  # type: ignore

        model_dir = get_whisper_model_dir()
        # オフライン運用を前提に、まずローカルキャッシュのみから即座に読み込む
        try:
            _whisper_instance = WhisperModel(
                config.WHISPER_MODEL,
                device=config.WHISPER_DEVICE,
                compute_type=config.WHISPER_COMPUTE_TYPE,
                download_root=str(model_dir),
                local_files_only=True,
            )
            return _whisper_instance
        except Exception as local_exc:
            logger.info(
                "Whisper model '%s' not ready in local cache (%s): %s. Attempting online download...",
                config.WHISPER_MODEL,
                model_dir,
                local_exc,
            )

        # ローカル未取得時は初回のみオンラインから自動ダウンロードを試みる
        try:
            _whisper_instance = WhisperModel(
                config.WHISPER_MODEL,
                device=config.WHISPER_DEVICE,
                compute_type=config.WHISPER_COMPUTE_TYPE,
                download_root=str(model_dir),
                local_files_only=False,
            )
        except Exception as download_exc:
            logger.exception(
                "Failed to load or download Whisper model '%s' (cache_dir=%s)",
                config.WHISPER_MODEL,
                model_dir,
            )
            raise WhisperModelUnavailableError(
                f"Whisperモデル（{config.WHISPER_MODEL}）が未取得でダウンロードできませんでした。"
                "オンライン環境で事前ダウンロードを実行するか、ネットワーク接続を確認してください。"
            ) from download_exc
    return _whisper_instance


def transcribe_audio_bytes(
    raw_bytes: bytes,
    filename_hint: str = "audio.webm",
    facilitator_id: str | None = None,
) -> str:
    """ブラウザ録音データ（WebM/MP4/WAV等）をffmpegで16kHz WAVに正規化し、faster-whisper + VADで文字起こしする。"""
    if not raw_bytes:
        raise AudioDecodeError(AUDIO_RETRY_MESSAGE)

    suffix = Path(filename_hint).suffix or ".webm"
    with tempfile.TemporaryDirectory() as tmpdir:
        src_path = Path(tmpdir) / f"input{suffix}"
        wav_path = Path(tmpdir) / "normalized.wav"
        src_path.write_bytes(raw_bytes)

        proc = subprocess.run(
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
            capture_output=True,
        )
        if proc.returncode != 0 or not wav_path.is_file() or wav_path.stat().st_size <= 44:
            stderr_tail = proc.stderr.decode("utf-8", errors="replace").strip()[-400:]
            logger.warning(
                "ffmpeg audio decode failed (returncode=%s, input_bytes=%d): %s",
                proc.returncode,
                len(raw_bytes),
                stderr_tail,
            )
            raise AudioDecodeError(AUDIO_RETRY_MESSAGE)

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


def _main() -> int:
    parser = argparse.ArgumentParser(
        description="Whisperモデル（faster-whisper）の事前ダウンロード・キャッシュ確認ツール"
    )
    parser.add_argument(
        "--download",
        action="store_true",
        help="設定済み（または --model 指定）のWhisperモデルをローカルへ事前ダウンロードする",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Whisperモデルがローカルキャッシュに存在するか確認する",
    )
    parser.add_argument(
        "--model",
        default=None,
        help=f"対象モデル名（省略時は WHISPER_MODEL={config.WHISPER_MODEL}）",
    )
    args = parser.parse_args()

    target = (args.model or config.WHISPER_MODEL).strip()
    if args.check:
        status = check_whisper(target)
        if status["ready"]:
            print(f"[OK] Whisperモデル '{target}' はローカルにキャッシュ済みです ({status['cache_dir']})")
            return 0
        print(f"[MISSING] Whisperモデル '{target}' は未ダウンロードです ({status['cache_dir']})", file=sys.stderr)
        return 1

    if args.download:
        print(f"Whisperモデル '{target}' をダウンロード中... (保存先: {get_whisper_model_dir()})")
        try:
            saved_path = download_whisper_model(target)
        except Exception as exc:
            print(f"[ERROR] Whisperモデル '{target}' のダウンロードに失敗しました: {exc}", file=sys.stderr)
            return 1
        print(f"[OK] Whisperモデル '{target}' のダウンロードが完了しました: {saved_path}")
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
