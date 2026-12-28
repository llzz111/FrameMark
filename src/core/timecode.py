"""帧号、时间戳与 SMPTE 时间码换算，以及 showinfo 索引解析。"""
from __future__ import annotations

import bisect
import re
from fractions import Fraction
from typing import Iterable

_SHOWINFO_FRAME = re.compile(
    r"\bn:\s*(\d+)\s+pts:\s*(-?\d+)\s+pts_time:\s*([0-9]+(?:\.[0-9]+)?)"
)
_SHOWINFO_META = re.compile(
    r"\bframe_rate:\s*(\d+)/(\d+).*?\bs:(\d+)x(\d+)", re.DOTALL
)


def normalize_fps(fps) -> Fraction:
    """把浮点/字符串帧率转为精确分数，避免 29.97 类帧率累计误差。"""
    if isinstance(fps, Fraction):
        return fps
    if isinstance(fps, str) and "/" in fps:
        a, b = fps.split("/", 1)
        return Fraction(int(a), int(b))
    return Fraction(str(fps)).limit_denominator(1001)


def frame_to_timecode(frame_no: int, fps) -> str:
    """帧号 → HH:MM:SS:FF（非丢帧计数，MVP 面向 CFR）。"""
    fps_f = normalize_fps(fps)
    if frame_no < 0:
        raise ValueError("frame_no must be >= 0")
    total_seconds = int(Fraction(frame_no, 1) / fps_f)
    frames_in_second = int(
        Fraction(frame_no, 1) - total_seconds * fps_f
    )
    hours, rem = divmod(total_seconds, 3600)
    minutes, seconds = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}:{frames_in_second:02d}"


def timecode_to_frame(timecode: str, fps) -> int:
    """HH:MM:SS:FF → 帧号。"""
    parts = timecode.strip().split(":")
    if len(parts) != 4:
        raise ValueError(f"invalid timecode: {timecode}")
    h, m, s, f = (int(p) for p in parts)
    fps_f = normalize_fps(fps)
    return int(round((h * 3600 + m * 60 + s) * fps_f)) + f


def parse_showinfo(text: str) -> dict:
    """解析 ffmpeg -vf showinfo 输出，返回逐帧 PTS 与元信息。"""
    frames = [
        (int(m.group(1)), float(m.group(3)) * 1000.0)
        for m in _SHOWINFO_FRAME.finditer(text)
    ]
    if not frames:
        raise ValueError("showinfo 未解析到任何视频帧")
    meta = _SHOWINFO_META.search(text)
    fps_num, fps_den = (int(meta.group(1)), int(meta.group(2))) if meta else (25, 1)
    width, height = (int(meta.group(3)), int(meta.group(4))) if meta else (0, 0)
    # 确保按显示顺序连续编号
    frames.sort(key=lambda x: x[0])
    return {
        "fps_num": fps_num,
        "fps_den": fps_den,
        "fps": round(fps_num / fps_den, 6),
        "width": width,
        "height": height,
        "frame_count": len(frames),
        "pts_ms": [round(p, 3) for _, p in frames],
        "duration_ms": round(frames[-1][1], 3),
    }


def nearest_frame(pts_ms: float, pts_list: Iterable[float]) -> int:
    """给定播放时间（ms），返回帧索引中最近/不超过它的帧号。"""
    pts = list(pts_list)
    if not pts:
        raise ValueError("empty pts list")
    idx = bisect.bisect_right(pts, pts_ms) - 1
    if idx < 0:
        return 0
    if idx + 1 < len(pts) and abs(pts[idx + 1] - pts_ms) < abs(pts[idx] - pts_ms):
        return idx + 1
    return idx
