"""桌面版路径与便携 FFmpeg 配置（只读资源根 / 可写数据根分离）。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

IS_FROZEN = getattr(sys, "frozen", False)
RESOURCE_ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
DATA_ROOT = Path(os.environ.get("FRAME_MARK_DATA") or (Path(os.environ["LOCALAPPDATA"]) / "FrameMark"))
DATA_DIR = DATA_ROOT / "data"
CACHE_DIR = DATA_DIR / "cache"
EVIDENCE_DIR = DATA_DIR / "evidence"
UPLOAD_DIR = DATA_DIR / "uploads"
OUTPUT_DIR = DATA_ROOT / "output"
WEB_DIR = RESOURCE_ROOT / "src/web"
DB_PATH = DATA_DIR / "review.db"

for _d in (DATA_DIR, CACHE_DIR, EVIDENCE_DIR, UPLOAD_DIR, OUTPUT_DIR):
    _d.mkdir(parents=True, exist_ok=True)


def get_ffmpeg() -> str:
    """返回便携 FFmpeg 路径（环境变量 > 打包内置 > imageio-ffmpeg）。"""
    override = os.environ.get("FRAME_MARK_FFMPEG")
    if override and Path(override).is_file():
        return override
    if IS_FROZEN:
        bundled = RESOURCE_ROOT / "ffmpeg.exe"
        if bundled.is_file():
            return str(bundled)
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


def get_font_candidates() -> list[str]:
    """中文字体候选（打包资源 > 系统字体）。"""
    cands: list[str] = []
    bundled = RESOURCE_ROOT / "assets" / "fonts"
    if bundled.is_dir():
        cands.extend(str(p) for p in sorted(bundled.iterdir()) if p.suffix.lower() in (".ttf", ".ttc", ".otf"))
    cands.extend([
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        "/System/Library/Fonts/PingFang.ttc",
    ])
    return cands


def get_asr_model_dir() -> Path:
    """返回本机离线 ASR 模型目录（默认 base 快速档；环境变量可指定 small 或绝对路径）。

    模型目录外置随包分发，不嵌入 onefile exe，避免启动解压开销。
    """
    override = os.environ.get("FRAME_MARK_ASR_MODEL")
    exe_dir = Path(sys.executable).resolve().parent if IS_FROZEN else RESOURCE_ROOT
    if override:
        p = Path(override).expanduser()
        if p.is_absolute():
            return p.resolve()
        for candidate in (
            exe_dir / "models" / f"faster-whisper-{override}",
            DATA_ROOT / "models" / f"faster-whisper-{override}",
            RESOURCE_ROOT / "models" / f"faster-whisper-{override}",
        ):
            if (candidate / "model.bin").is_file():
                return candidate
        return exe_dir / "models" / f"faster-whisper-{override}"
    for name in ("base", "small"):
        candidates = (
            exe_dir / "models" / f"faster-whisper-{name}",
            DATA_ROOT / "models" / f"faster-whisper-{name}",
            RESOURCE_ROOT / "models" / f"faster-whisper-{name}",
        )
        for candidate in candidates:
            if (candidate / "model.bin").is_file():
                return candidate
    return exe_dir / "models" / "faster-whisper-base"


STREAM_ASR_MODEL_NAME = "sherpa-onnx-streaming-zipformer-ctc-zh-int8-2025-06-30"


def get_stream_asr_model_dir() -> Path:
    """返回流式 ASR 模型目录（Zipformer2 CTC int8，外置随包分发，不嵌入 onefile）。

    仅读取 FRAME_MARK_STREAM_ASR_MODEL，避免与整句旧引擎的
    FRAME_MARK_ASR_MODEL（base/small）语义冲突。
    """
    exe_dir = Path(sys.executable).resolve().parent if IS_FROZEN else RESOURCE_ROOT
    bases = (exe_dir / "models", DATA_ROOT / "models", RESOURCE_ROOT / "models")
    override = os.environ.get("FRAME_MARK_STREAM_ASR_MODEL")
    if override:
        p = Path(override).expanduser()
        if p.is_absolute():
            return p.resolve()
        for base in bases:
            candidate = base / override
            if (candidate / "model.int8.onnx").is_file():
                return candidate
        return exe_dir / "models" / override
    for base in bases:
        candidate = base / STREAM_ASR_MODEL_NAME
        if (candidate / "model.int8.onnx").is_file():
            return candidate
    return exe_dir / "models" / STREAM_ASR_MODEL_NAME


def legacy_asr_env_hint() -> str | None:
    """旧整句引擎环境变量存在时，给出明确的流式迁移提示。"""
    if os.environ.get("FRAME_MARK_ASR_MODEL") and not os.environ.get("FRAME_MARK_STREAM_ASR_MODEL"):
        return "检测到旧变量 FRAME_MARK_ASR_MODEL；流式语音请改用 FRAME_MARK_STREAM_ASR_MODEL（或取消该变量）"
    return None


DEFAULT_PORT = int(os.environ.get("FRAME_MARK_PORT", "18765"))
