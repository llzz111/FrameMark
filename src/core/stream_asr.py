"""本机流式离线语音识别（sherpa-onnx Zipformer2 CTC 中文 int8）。

音频以 16 kHz / mono / PCM16 LE 分块在内存中增量解码，不落盘、不出网。
每个录音会话持有独立 OnlineStream；OnlineRecognizer 单例复用。
"""
from __future__ import annotations

import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from . import asr, config

REQUIRED_FILES = ("model.int8.onnx", "tokens.txt")
SAMPLE_RATE = 16000
CHUNK_MS = 320
CHUNK_SAMPLES = SAMPLE_RATE * CHUNK_MS // 1000
MAX_CHUNK_BYTES = 64 * 1024          # 2 s PCM16
MAX_SESSION_BYTES = 640 * 1024       # 20 s PCM16
SESSION_TTL_S = 60.0
MAX_SESSIONS = 4
ENGINE = "sherpa-onnx-zipformer2-ctc"


class StreamAsrError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class Session:
    sid: str
    stream: object
    created_at: float = field(default_factory=time.monotonic)
    last_at: float = field(default_factory=time.monotonic)
    bytes_received: int = 0
    committed: str = ""

    @property
    def duration(self) -> float:
        return round(self.bytes_received / 2 / SAMPLE_RATE, 2)


_lock = threading.RLock()
_recognizer = None
_state = "idle"
_reason: str | None = None
_sessions: dict[str, Session] = {}


def _missing_files(model_dir: Path) -> list[str]:
    return [name for name in REQUIRED_FILES if not (model_dir / name).is_file()]


def status() -> dict:
    model_dir = config.get_stream_asr_model_dir()
    hint = config.legacy_asr_env_hint()

    def out(**kw) -> dict:
        d = {
            "engine": ENGINE,
            "model_dir": str(model_dir),
            "model": config.STREAM_ASR_MODEL_NAME,
        }
        if hint:
            d["env_hint"] = hint
        d.update(kw)
        return d

    try:
        import sherpa_onnx  # noqa: F401
        import numpy  # noqa: F401
    except Exception as exc:  # noqa: BLE001
        return out(available=False, state="error", reason=f"离线流式识别依赖不可用：{exc}")
    missing = _missing_files(model_dir)
    if missing:
        return out(available=False, state="error", reason="模型文件缺失：" + "、".join(missing))
    with _lock:
        state = _state if _state == "error" else ("ready" if _recognizer is not None else "idle")
        reason = _reason
    return out(available=True, state=state, reason=reason)


def _load_recognizer():
    global _recognizer, _state, _reason
    if _recognizer is not None:
        return _recognizer
    try:
        import sherpa_onnx
    except Exception as exc:  # noqa: BLE001
        _state, _reason = "error", f"无法加载离线流式识别依赖：{exc}"
        raise StreamAsrError(503, _reason) from exc
    model_dir = config.get_stream_asr_model_dir()
    missing = _missing_files(model_dir)
    if missing:
        _state, _reason = "error", "模型文件缺失：" + "、".join(missing)
        raise StreamAsrError(503, "离线流式识别模型缺失，请确认 models 目录完整")
    try:
        _recognizer = sherpa_onnx.OnlineRecognizer.from_zipformer2_ctc(
            tokens=str(model_dir / "tokens.txt"),
            model=str(model_dir / "model.int8.onnx"),
            num_threads=2,
            provider="cpu",
            enable_endpoint_detection=False,
        )
    except Exception as exc:  # noqa: BLE001
        _state, _reason = "error", f"模型加载失败：{exc}"
        raise StreamAsrError(503, _reason) from exc
    _state, _reason = "ready", None
    return _recognizer


def warmup() -> None:
    """服务启动时后台预热模型，避免首次语音录入等待加载。"""
    with _lock:
        try:
            _load_recognizer()
        except StreamAsrError:
            pass


def _result_text(rec, stream) -> str:
    res = rec.get_result(stream)
    return res.text if hasattr(res, "text") else str(res)


def _conservative(text: str) -> str:
    """流式阶段仅做同音术语归一，不改数字，避免字数回跳。"""
    text = (text or "").strip()
    for bad, good in asr.TERM_FIXES:
        if bad.strip():
            text = text.replace(bad, good)
    return text


def _stable_prefix(committed: str, raw: str) -> str:
    """只前进不回退的稳定前缀：CTC 尾部偶发改字时扣留最后 1 字等待下一块。"""
    if raw.startswith(committed):
        return raw
    common = os.path.commonprefix([committed, raw])
    if len(common) >= len(committed) - 1:
        return common
    return committed


def _purge_expired(now: float) -> None:
    for sid, sess in list(_sessions.items()):
        if now - sess.last_at > SESSION_TTL_S:
            del _sessions[sid]


def start_session() -> dict:
    with _lock:
        rec = _load_recognizer()
        now = time.monotonic()
        _purge_expired(now)
        if len(_sessions) >= MAX_SESSIONS:
            raise StreamAsrError(429, "语音会话过多，请稍后重试")
        sid = uuid.uuid4().hex
        _sessions[sid] = Session(sid=sid, stream=rec.create_stream(), created_at=now, last_at=now)
    return {"session_id": sid, "sample_rate": SAMPLE_RATE, "chunk_ms": CHUNK_MS}


def _get_session(sid: str) -> Session:
    sess = _sessions.get(sid)
    if not sess:
        raise StreamAsrError(400, "语音会话已过期，请重新点击语音按钮")
    sess.last_at = time.monotonic()
    return sess


def _feed(sess: Session, pcm: bytes) -> int:
    import numpy as np

    if len(pcm) % 2 != 0:
        raise StreamAsrError(400, "音频数据格式错误")
    if len(pcm) > MAX_CHUNK_BYTES:
        raise StreamAsrError(413, "音频分块过大")
    if sess.bytes_received + len(pcm) > MAX_SESSION_BYTES:
        raise StreamAsrError(413, "单次语音超过 20 秒，请分段录入")
    if pcm:
        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        sess.stream.accept_waveform(SAMPLE_RATE, samples)
        sess.bytes_received += len(pcm)
    return len(pcm)


def push_chunk(sid: str, pcm: bytes) -> dict:
    t0 = time.monotonic()
    with _lock:
        rec = _load_recognizer()
        sess = _get_session(sid)
        _feed(sess, pcm)
        while rec.is_ready(sess.stream):
            rec.decode_stream(sess.stream)
        raw = _conservative(_result_text(rec, sess.stream))
        sess.committed = _stable_prefix(sess.committed, raw)
        return {
            "text": sess.committed,
            "duration": sess.duration,
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }


def finish_session(sid: str, pcm: bytes = b"") -> dict:
    t0 = time.monotonic()
    with _lock:
        rec = _load_recognizer()
        sess = _sessions.pop(sid, None)
        if not sess:
            raise StreamAsrError(400, "语音会话已过期，请重新点击语音按钮")
        try:
            _feed(sess, pcm)
            sess.stream.input_finished()
            while rec.is_ready(sess.stream):
                rec.decode_stream(sess.stream)
            text = asr.normalize_text(_result_text(rec, sess.stream))
        except StreamAsrError:
            raise
        except Exception as exc:  # noqa: BLE001
            import traceback
            from .config import DATA_DIR

            try:
                with (DATA_DIR / "asr_error.log").open("a", encoding="utf-8") as log:
                    log.write(traceback.format_exc() + "\n")
            except OSError:
                pass
            raise StreamAsrError(500, f"语音识别失败（{type(exc).__name__}），请改用键盘输入") from exc
        if not text:
            raise StreamAsrError(400, "未识别到有效文字，请重试或改用键盘输入")
        return {
            "text": text,
            "duration": sess.duration,
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }


def cancel_session(sid: str) -> dict:
    with _lock:
        _sessions.pop(sid, None)
    return {"ok": True}
