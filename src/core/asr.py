"""本机离线整句语音识别（faster-whisper int8，默认 base，可选高精度回退）。

主用语音引擎为 stream_asr.py（sherpa-onnx Zipformer2 CTC 流式）；本模块保留
作为可选整句回退。约束：音频仅在内存处理，不落盘、不出网；模型懒加载、推理串行化。
"""
from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from pathlib import Path

from . import config

REQUIRED_FILES = ("config.json", "model.bin", "tokenizer.json", "vocabulary.txt")
MAX_AUDIO_BYTES = 2 * 1024 * 1024
MAX_DURATION_S = 20.0
SAMPLE_RATE = 16000
CPU_THREADS = min(8, os.cpu_count() or 4)

INITIAL_PROMPT = (
    "审片穿帮原因：第3集2分15秒，女主左袖口污渍，道具位置不连续，服装发型前后变化，"
    "字幕错别字，手部或面部变形，无关物体入镜，影子方向不一致，动作衔接跳变，光影异常。"
    "数字使用阿拉伯数字。"
)

# 确定性术语归一（仅修正常见同音误识，不影响合法描述）
TERM_FIXES = (
    ("屋子前后", "污渍前后"),
    ("字幕错字", "字幕错别字"),
)

_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


class AsrError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


_lock = threading.Lock()
_model = None
_state = "idle"
_reason: str | None = None


def _missing_files(model_dir: Path) -> list[str]:
    return [name for name in REQUIRED_FILES if not (model_dir / name).is_file()]


def _model_name() -> str:
    name = config.get_asr_model_dir().name
    return name.replace("faster-whisper-", "") or "base"


def status() -> dict:
    model_dir = config.get_asr_model_dir()
    missing = _missing_files(model_dir)
    if missing:
        return {
            "available": False,
            "model_dir": str(model_dir),
            "model": _model_name(),
            "state": "error",
            "reason": "模型文件缺失：" + "、".join(missing),
        }
    try:
        import faster_whisper  # noqa: F401
        import numpy  # noqa: F401
    except Exception as exc:  # noqa: BLE001
        return {
            "available": False,
            "model_dir": str(model_dir),
            "model": _model_name(),
            "state": "error",
            "reason": f"离线识别依赖不可用：{exc}",
        }
    return {
        "available": True,
        "model_dir": str(model_dir),
        "model": _model_name(),
        "state": _state if _state == "error" else ("ready" if _model is not None else "idle"),
        "reason": _reason,
    }


def _load_model():
    global _model, _state, _reason
    if _model is not None:
        return _model
    try:
        from faster_whisper import WhisperModel
    except Exception as exc:  # noqa: BLE001
        _state, _reason = "error", f"无法加载离线识别依赖：{exc}"
        raise AsrError(503, _reason) from exc
    model_dir = config.get_asr_model_dir()
    missing = _missing_files(model_dir)
    if missing:
        _state, _reason = "error", "模型文件缺失：" + "、".join(missing)
        raise AsrError(503, f"离线识别模型 {model_dir} 缺失文件：{'、'.join(missing)}")
    try:
        _model = WhisperModel(str(model_dir), device="cpu", compute_type="int8", cpu_threads=CPU_THREADS)
    except Exception as exc:  # noqa: BLE001
        _state, _reason = "error", f"模型加载失败：{exc}"
        raise AsrError(503, _reason) from exc
    _state, _reason = "ready", None
    return _model


def warmup() -> None:
    """服务启动时后台预热模型，避免首次语音录入等待加载。"""
    with _lock:
        try:
            _load_model()
        except AsrError:
            pass


def _trim_silence(samples):
    """裁剪首尾静音，降低无效解码长度（无额外模型开销）。"""
    import numpy as np

    win = 320  # 20ms
    n = len(samples) // win
    if n < 4:
        return samples
    rms = np.sqrt(np.mean(samples[: n * win].reshape(n, win) ** 2, axis=1))
    active = np.where(rms > 0.008)[0]
    if not len(active):
        return samples
    start = max(0, int(active[0]) - 2) * win
    end = min(n, int(active[-1]) + 3) * win
    return samples[start:end]


def _to_pcm16(audio: bytes) -> bytes:
    if not audio:
        raise AsrError(400, "未收到语音数据")
    if len(audio) > MAX_AUDIO_BYTES:
        raise AsrError(413, "语音过长，请控制在 20 秒内")
    cmd = [
        config.get_ffmpeg(),
        "-v", "error",
        "-i", "pipe:0",
        "-f", "s16le",
        "-acodec", "pcm_s16le",
        "-ar", str(SAMPLE_RATE),
        "-ac", "1",
        "pipe:1",
    ]
    kwargs = {}
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        proc = subprocess.run(cmd, input=audio, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, **kwargs)
    except subprocess.TimeoutExpired as exc:
        raise AsrError(400, "音频解码超时") from exc
    except OSError as exc:
        raise AsrError(503, f"FFmpeg 不可用：{exc}") from exc
    if proc.returncode != 0 or not proc.stdout:
        raise AsrError(400, "无法解析语音数据，请重试或改用键盘输入")
    duration = len(proc.stdout) / 2 / SAMPLE_RATE
    if duration > MAX_DURATION_S + 0.5:
        raise AsrError(413, "语音超过 20 秒，请分段录入")
    return proc.stdout


def _cn_number(s: str) -> int | None:
    if s in _CN_DIGITS:
        return _CN_DIGITS[s]
    if "十" in s:
        a, _, b = s.partition("十")
        tens = _CN_DIGITS.get(a, 1) if a else 1
        ones = _CN_DIGITS.get(b, 0) if b else 0
        return tens * 10 + ones
    return None


def normalize_text(text: str) -> str:
    """中文数字规范化、术语归一与标点清理。"""
    text = text.strip()
    for bad, good in TERM_FIXES:
        if bad.strip():
            text = text.replace(bad, good)
    text = re.sub(r"([零一二两三四五六七八九十]+)\s*(分|秒)", lambda m: (
        f"{_cn_number(m.group(1))}{m.group(2)}" if _cn_number(m.group(1)) is not None else m.group(0)
    ), text)
    text = re.sub(r"第([零一二两三四五六七八九十]+)集", lambda m: (
        f"第{_cn_number(m.group(1))}集" if _cn_number(m.group(1)) is not None else m.group(0)
    ), text)
    text = re.sub(r"[，,、;；。.\s]+$", "", text)
    text = re.sub(r"，{2,}", "，", text)
    return text[:200].strip()


def transcribe(audio: bytes) -> dict:
    """将内存中的录音字节转为规范化中文文本。"""
    pcm = _to_pcm16(audio)
    import numpy as np

    samples = _trim_silence(np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0)
    duration = len(samples) / SAMPLE_RATE
    if duration < 0.15:
        raise AsrError(400, "未检测到有效语音，请靠近麦克风重试")
    with _lock:
        model = _load_model()
        t0 = time.monotonic()
        try:
            # 贪心解码 + 关闭 VAD/时间戳：短句识别提速约 5 倍，保留完整领域提示词确保术语准确
            segments, _info = model.transcribe(
                samples,
                language="zh",
                beam_size=1,
                vad_filter=False,
                without_timestamps=True,
                initial_prompt=INITIAL_PROMPT,
                condition_on_previous_text=False,
            )
            text = "".join(s.text for s in segments)
        except Exception as exc:  # noqa: BLE001
            import traceback
            from .config import DATA_DIR

            try:
                with (DATA_DIR / "asr_error.log").open("a", encoding="utf-8") as log:
                    log.write(traceback.format_exc() + "\n")
            except OSError:
                pass
            raise AsrError(500, f"语音识别失败（{type(exc).__name__}），请改用键盘输入") from exc
        elapsed_ms = int((time.monotonic() - t0) * 1000)
    result = normalize_text(text)
    if not result:
        raise AsrError(400, "未识别到有效文字，请重试或改用键盘输入")
    return {"text": result, "duration": round(duration, 2), "elapsed_ms": elapsed_ms}
