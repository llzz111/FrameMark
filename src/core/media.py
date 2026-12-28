"""FFmpeg 封装：视频元信息、逐帧索引、精确抽帧与播放代理。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from .config import CACHE_DIR, get_ffmpeg
from .timecode import normalize_fps, parse_showinfo

VIDEO_EXTS = frozenset({".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".ts", ".flv", ".wmv"})

_DURATION = re.compile(r"Duration:\s*(\d+):(\d+):([0-9.]+)")
_VIDEO_STREAM = re.compile(
    r"Stream #\d+:\d+.*?Video:\s*([a-zA-Z0-9_]+).*?,\s*(\d+)x(\d+)\b.*?,\s*([0-9.]+)\s*fps",
    re.DOTALL,
)


def _run(args: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
    kwargs: dict = {}
    if sys.platform == "win32" and (getattr(sys, "frozen", False) or os.environ.get("FRAME_MARK_NO_WINDOW")):
        # CREATE_NO_WINDOW：避免 GUI 模式下每次 FFmpeg 调用闪出控制台黑窗
        kwargs["creationflags"] = 0x08000000
    return subprocess.run(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        **kwargs,
    )


def fingerprint_of(path: Path) -> str:
    """文件指纹：文件名 + 大小 + 首尾各 256KB 内容哈希。"""
    size = path.stat().st_size
    h = hashlib.sha256()
    h.update(path.name.encode("utf-8"))
    h.update(str(size).encode("ascii"))
    with path.open("rb") as f:
        h.update(f.read(256 * 1024))
        if size > 256 * 1024:
            f.seek(max(0, size - 256 * 1024))
            h.update(f.read(256 * 1024))
    return h.hexdigest()[:20]


def probe_meta(path: Path) -> dict:
    """通过 ffmpeg -i 解析元信息（无需 ffprobe）。"""
    res = _run([get_ffmpeg(), "-hide_banner", "-i", str(path)], timeout=60)
    text = res.stderr
    m = _VIDEO_STREAM.search(text)
    if not m:
        raise ValueError(f"未找到视频流：{path}")
    codec, width, height, fps = m.group(1), int(m.group(2)), int(m.group(3)), float(m.group(4))
    d = _DURATION.search(text)
    duration_ms = 0
    if d:
        duration_ms = round(
            (int(d.group(1)) * 3600 + int(d.group(2)) * 60 + float(d.group(3))) * 1000
        )
    return {
        "codec": codec.lower(),
        "width": width,
        "height": height,
        "fps": fps,
        "duration_ms": duration_ms,
    }


def build_index(path: Path, fingerprint: str, force: bool = False) -> dict:
    """构建并缓存逐帧 PTS 索引。"""
    cache_path = CACHE_DIR / f"{fingerprint}.index.json"
    if cache_path.is_file() and not force:
        return json.loads(cache_path.read_text(encoding="utf-8"))
    res = _run(
        [
            get_ffmpeg(),
            "-hide_banner",
            "-i",
            str(path),
            "-fps_mode",
            "passthrough",
            "-vf",
            "showinfo",
            "-an",
            "-f",
            "null",
            "-",
        ],
        timeout=900,
    )
    if res.returncode != 0:
        raise RuntimeError(f"帧索引构建失败：{res.stderr[-800:]}")
    info = parse_showinfo(res.stderr)
    meta = probe_meta(path)
    info.update(
        {
            "fingerprint": fingerprint,
            "filename": path.name,
            "codec": meta["codec"],
            "duration_ms": meta["duration_ms"] or info["duration_ms"],
        }
    )
    cache_path.write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
    return info


def extract_frame(
    video_path: Path, frame_no: int, out_path: Path, jpeg_quality: int = 2
) -> Path:
    """按帧号从源视频精确抽取单帧（select=eq(n,N)），误差 0 帧。"""
    if frame_no < 0:
        raise ValueError("frame_no must be >= 0")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    res = _run(
        [
            get_ffmpeg(),
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(video_path),
            "-vf",
            f"select=eq(n\\,{frame_no})",
            "-fps_mode",
            "passthrough",
            "-frames:v",
            "1",
            "-q:v",
            str(jpeg_quality),
            "-y",
            str(out_path),
        ],
        timeout=180,
    )
    if res.returncode != 0 or not out_path.is_file():
        raise RuntimeError(f"抽帧失败 frame={frame_no}: {res.stderr[-500:]}")
    return out_path


def ensure_playable(video_path: Path, fingerprint: str, codec: str) -> Path:
    """浏览器不兼容的编码（如 hevc）转 H.264 审片代理；证据仍从源视频抽取。"""
    if codec in {"h264", "avc", "vp8", "vp9", "av1", "mpeg4"}:
        return video_path
    proxy = CACHE_DIR / f"{fingerprint}.proxy.mp4"
    if proxy.is_file():
        return proxy
    res = _run(
        [
            get_ffmpeg(),
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(video_path),
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "22",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-y",
            str(proxy),
        ],
        timeout=1800,
    )
    if res.returncode != 0:
        raise RuntimeError(f"代理转码失败：{res.stderr[-500:]}")
    return proxy


def scan_paths(paths: list[str], recursive: bool = False, limit: int = 500) -> list[Path]:
    """扫描本地目录/文件，返回去重后的视频路径（按自然顺序）。

    仅枚举路径，不复制文件、不解码视频；目录默认只扫顶层，避免误扫海量文件。
    """
    from .db import natural_key

    found: dict[Path, None] = {}
    for raw in paths:
        p = Path(str(raw).strip().strip('"')).expanduser()
        if not p.exists():
            continue
        if p.is_file():
            if p.suffix.lower() in VIDEO_EXTS:
                found[p.resolve()] = None
        elif p.is_dir():
            it = p.rglob("*") if recursive else p.iterdir()
            for child in it:
                if child.is_file() and child.suffix.lower() in VIDEO_EXTS:
                    found[child.resolve()] = None
        if len(found) > limit:
            raise ValueError(f"单次最多登记 {limit} 个视频，请分批处理")
    return sorted(found, key=lambda q: natural_key(q.name))
