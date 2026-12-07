from __future__ import annotations

import argparse
import hashlib
import logging
import os
import shutil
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

    error_type = "model_unavailable"


class WhisperRuntimeError(RuntimeError):
    """ffmpeg・依存ライブラリ・デバイス設定・ドライバ等の実行環境エラー。"""

    error_type = "runtime_error"


class AudioDecodeError(RuntimeError):
    """録音データの変換（ffmpeg）に失敗した場合のエラー（極端に短い録音・破損データ等）。"""

    error_type = "audio_input_error"


AUDIO_RETRY_MESSAGE = "音声をうまく聞き取れませんでした。マイク入力を確認のうえ、もう一度はっきり話し直してください。"


def check_voicevox() -> dict[str, Any]:
    url = f"{config.VOICEVOX_BASE_URL}/version"
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=2.0) as res:
            ver = res.read().decode("utf-8").strip().strip('"')
            return {"connected": True, "version": ver}
    except Exception as exc:
        return {"connected": False, "reason": str(exc)}


def _request_voicevox_wav(cleaned: str, speaker: int) -> bytes | None:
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
            return s_res.read()
    except Exception:
        return None


def synthesize_voicevox(
    text: str,
    cache_key: str | None = None,
    speaker_id: int | None = None,
) -> str | None:
    """VOICEVOX Engineで音声合成し、保存したWAVファイル名を返す（未接続時はNoneを返してブラウザ音声へフォールバック）。"""
    cleaned = text.strip()
    if not cleaned:
        return None

    speaker = int(speaker_id) if speaker_id is not None else config.VOICEVOX_SPEAKER_ID
    cache_dir = config.DATA_DIR / "audio_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    cached_filename: str | None = None
    if cache_key:
        digest = hashlib.sha256(f"{speaker}:{cache_key}:{cleaned}".encode("utf-8")).hexdigest()[:24]
        cached_filename = f"cached_{digest}.wav"
        if (cache_dir / cached_filename).is_file():
            return cached_filename

    wav_bytes = _request_voicevox_wav(cleaned, speaker)
    if wav_bytes is None and speaker != config.VOICEVOX_SPEAKER_ID:
        fallback_speaker = config.VOICEVOX_SPEAKER_ID
        logger.warning(
            "VOICEVOX synthesis failed for speaker=%s; falling back to default speaker=%s",
            speaker,
            fallback_speaker,
        )
        if cache_key:
            digest = hashlib.sha256(
                f"{fallback_speaker}:{cache_key}:{cleaned}".encode("utf-8")
            ).hexdigest()[:24]
            cached_filename = f"cached_{digest}.wav"
            if (cache_dir / cached_filename).is_file():
                return cached_filename
        wav_bytes = _request_voicevox_wav(cleaned, fallback_speaker)

    if wav_bytes is None:
        return None

    filename = cached_filename or f"{uuid.uuid4().hex}.wav"
    (cache_dir / filename).write_bytes(wav_bytes)
    return filename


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


def _check_whisper_runtime_env() -> tuple[str, str] | None:
    """Whisperの実行環境（ffmpeg・依存パッケージ・デバイス/計算精度設定）を検証する。"""
    if shutil.which("ffmpeg") is None:
        return (
            "音声変換に必要な ffmpeg が実行環境に見つかりません。",
            "Dockerイメージの再ビルド（docker compose up --build）または実行環境へ ffmpeg を導入してください。",
        )

    try:
        import faster_whisper  # type: ignore  # noqa: F401
    except Exception as exc:
        return (
            f"faster-whisper パッケージを読み込めません: {exc}",
            "requirements.txt の依存パッケージ導入またはコンテナ再ビルドを実行してください。",
        )

    device = config.WHISPER_DEVICE.strip().lower()
    compute_type = config.WHISPER_COMPUTE_TYPE.strip().lower()
    if device not in ("cpu", "cuda", "auto"):
        return (
            f"WHISPER_DEVICE 設定（{config.WHISPER_DEVICE}）が不正です。",
            "WHISPER_DEVICE を cpu / cuda / auto のいずれかに設定して再起動してください。",
        )

    if device == "cpu" and compute_type == "float16":
        return (
            "WHISPER_DEVICE=cpu では WHISPER_COMPUTE_TYPE=float16 を使用できません。",
            "WHISPER_COMPUTE_TYPE を int8 または float32 に変更して再起動してください。",
        )

    if device == "cuda":
        try:
            import ctranslate2  # type: ignore

            if int(ctranslate2.get_cuda_device_count()) <= 0:
                return (
                    "WHISPER_DEVICE=cuda が指定されていますが、利用可能な CUDA GPU が検出されません。",
                    "NVIDIA Container Toolkit・GPUドライバを確認するか、CPU設定（WHISPER_DEVICE=cpu / WHISPER_COMPUTE_TYPE=int8）へ切り替えてください。",
                )
        except Exception as exc:
            return (
                f"CUDA 実行環境の確認に失敗しました: {exc}",
                "NVIDIA Container Toolkit・GPUドライバを確認するか、CPU設定（WHISPER_DEVICE=cpu / WHISPER_COMPUTE_TYPE=int8）へ切り替えてください。",
            )

    return None


def check_whisper(model_name: str | None = None) -> dict[str, Any]:
    """Whisperモデルと実行環境の状態を区別して確認する（モデル本体はロードしない）。"""
    target = (model_name or config.WHISPER_MODEL).strip()
    cache_dir_path = config.DATA_DIR / "whisper_models"
    info: dict[str, Any] = {
        "model": target,
        "device": config.WHISPER_DEVICE,
        "compute_type": config.WHISPER_COMPUTE_TYPE,
        "ready": False,
        "status": "model_unavailable",
        "error_type": "model_unavailable",
        "message": "",
        "recovery_hint": "",
        "cache_dir": str(cache_dir_path),
    }

    runtime_issue = _check_whisper_runtime_env()
    if runtime_issue is not None:
        msg, hint = runtime_issue
        info["status"] = "runtime_error"
        info["error_type"] = "runtime_error"
        info["message"] = msg
        info["recovery_hint"] = hint
        return info

    try:
        model_dir = get_whisper_model_dir()
        info["cache_dir"] = str(model_dir)
    except OSError as exc:
        info["status"] = "runtime_error"
        info["error_type"] = "runtime_error"
        info["message"] = f"Whisperモデルキャッシュディレクトリを作成・参照できません: {exc}"
        info["recovery_hint"] = f"{cache_dir_path} の書き込み権限・マウント設定を確認してください。"
        return info

    if _whisper_instance is not None and target == config.WHISPER_MODEL:
        info["ready"] = True
        info["status"] = "ready"
        info["error_type"] = None
        return info

    if os.path.isdir(target):
        info["ready"] = True
        info["status"] = "ready"
        info["error_type"] = None
        return info

    try:
        from faster_whisper.utils import download_model  # type: ignore

        download_model(target, cache_dir=str(model_dir), local_files_only=True)
        info["ready"] = True
        info["status"] = "ready"
        info["error_type"] = None
    except PermissionError as exc:
        info["status"] = "runtime_error"
        info["error_type"] = "runtime_error"
        info["message"] = f"Whisperモデルキャッシュの読み取り権限がありません: {exc}"
        info["recovery_hint"] = f"{model_dir} のアクセス権限を確認してください。"
    except Exception:
        info["ready"] = False
        info["status"] = "model_unavailable"
        info["error_type"] = "model_unavailable"
        info["message"] = f"Whisperモデル（{target}）がローカルキャッシュに未保存です。"
        info["recovery_hint"] = "オンライン環境で `docker compose exec app python -m backend.audio --download` を実行してください。"
    return info


def download_whisper_model(model_name: str | None = None) -> str:
    """Whisperモデルを事前にダウンロードしてローカルキャッシュへ保存する。"""
    from faster_whisper.utils import download_model  # type: ignore

    target = (model_name or config.WHISPER_MODEL).strip()
    model_dir = get_whisper_model_dir()
    return str(download_model(target, cache_dir=str(model_dir), local_files_only=False))


def _resolve_whisper_model_path(target: str) -> str:
    """Stage 1: モデルファイルがローカル（またはオンラインDL）で取得可能かを解決する。"""
    if os.path.isdir(target):
        return target

    try:
        from faster_whisper.utils import download_model  # type: ignore
    except Exception as exc:
        raise WhisperRuntimeError(
            f"faster-whisper のユーティリティを読み込めません: {exc}。"
            "依存パッケージの導入状態またはコンテナ再ビルドを確認してください。"
        ) from exc

    try:
        model_dir = get_whisper_model_dir()
    except OSError as exc:
        raise WhisperRuntimeError(
            f"Whisperモデルキャッシュディレクトリの初期化に失敗しました: {exc}。"
            "./data/whisper_models の権限やボリュームマウントを確認してください。"
        ) from exc

    # まずローカルキャッシュのみで検索する
    try:
        return str(download_model(target, cache_dir=str(model_dir), local_files_only=True))
    except PermissionError as exc:
        raise WhisperRuntimeError(
            f"Whisperモデルキャッシュへのアクセス権限がありません（{model_dir}）: {exc}。"
            "ディレクトリの所有者・権限を確認してください。"
        ) from exc
    except Exception as local_exc:
        logger.info(
            "Whisper model '%s' not ready in local cache (%s): %s. Attempting online download...",
            target,
            model_dir,
            local_exc,
        )

    # 未取得時はオンラインダウンロードを1度だけ試みる
    try:
        return str(download_model(target, cache_dir=str(model_dir), local_files_only=False))
    except PermissionError as exc:
        raise WhisperRuntimeError(
            f"Whisperモデルキャッシュへ書き込めません（{model_dir}）: {exc}。"
            "ディレクトリの書き込み権限を確認してください。"
        ) from exc
    except Exception as download_exc:
        logger.exception(
            "Failed to resolve or download Whisper model '%s' (cache_dir=%s)",
            target,
            model_dir,
        )
        raise WhisperModelUnavailableError(
            f"Whisperモデル（{target}）が未取得でダウンロードできませんでした。"
            "オンライン環境で事前ダウンロード（docker compose exec app python -m backend.audio --download）を実行するか、"
            "ネットワーク接続・WHISPER_MODEL設定を確認してください。"
        ) from download_exc


def _get_whisper_model() -> Any:
    global _whisper_instance
    if _whisper_instance is None:
        runtime_issue = _check_whisper_runtime_env()
        if runtime_issue is not None:
            msg, hint = runtime_issue
            raise WhisperRuntimeError(f"{msg} {hint}")

        target = config.WHISPER_MODEL.strip()
        model_path = _resolve_whisper_model_path(target)

        try:
            from faster_whisper import WhisperModel  # type: ignore
        except Exception as exc:
            raise WhisperRuntimeError(
                f"faster-whisper パッケージを読み込めません: {exc}。"
                "コンテナの再ビルドまたは依存パッケージの再インストールを確認してください。"
            ) from exc

        # Stage 2: 取得済みモデルパスをロードするため、ここでの失敗は実行環境エラーとして扱う
        try:
            _whisper_instance = WhisperModel(
                model_path,
                device=config.WHISPER_DEVICE,
                compute_type=config.WHISPER_COMPUTE_TYPE,
                local_files_only=True,
            )
        except Exception as load_exc:
            logger.exception(
                "Whisper runtime initialization failed for model '%s' (device=%s, compute_type=%s)",
                target,
                config.WHISPER_DEVICE,
                config.WHISPER_COMPUTE_TYPE,
            )
            raise WhisperRuntimeError(
                f"Whisper実行環境の初期化に失敗しました（device={config.WHISPER_DEVICE}, compute_type={config.WHISPER_COMPUTE_TYPE}）: {load_exc}。"
                "WHISPER_DEVICE / WHISPER_COMPUTE_TYPE / GPU・CUDAドライバ・メモリ設定を確認してください。"
            ) from load_exc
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

        try:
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
        except (FileNotFoundError, PermissionError, OSError) as exc:
            logger.error("ffmpeg execution error: %s", exc)
            raise WhisperRuntimeError(
                f"音声変換コマンド ffmpeg の実行に失敗しました: {exc}。"
                "Dockerイメージの再ビルドまたは実行環境への ffmpeg 導入を確認してください。"
            ) from exc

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
        try:
            segments, _ = model.transcribe(
                str(wav_path),
                language="ja",
                initial_prompt=personas.build_whisper_initial_prompt(facilitator_id),
                vad_filter=True,
                vad_parameters={"min_silence_duration_ms": 400},
            )
            text = "".join(seg.text for seg in segments).strip()
            return text
        except Exception as exc:
            logger.exception("Whisper transcribe execution failed")
            raise WhisperRuntimeError(
                f"Whisper文字起こし処理で実行環境エラーが発生しました: {exc}。"
                "WHISPER_DEVICE・WHISPER_COMPUTE_TYPE・空きメモリを確認してください。"
            ) from exc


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
        if status.get("status") == "runtime_error":
            print(
                f"[ERROR] Whisper実行環境エラー: {status.get('message')}\n"
                f"復旧方法: {status.get('recovery_hint')}",
                file=sys.stderr,
            )
            return 2
        print(
            f"[MISSING] Whisperモデル '{target}' は未ダウンロードです ({status['cache_dir']})\n"
            f"復旧方法: {status.get('recovery_hint')}",
            file=sys.stderr,
        )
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
