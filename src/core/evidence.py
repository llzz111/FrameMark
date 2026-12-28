"""后台取证：按帧号精确抽取问题帧与前后帧，合成三联对比图或区间证据条。"""
from __future__ import annotations

import concurrent.futures
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from . import db
from .config import EVIDENCE_DIR, get_font_candidates
from .media import extract_frame
from .timecode import frame_to_timecode


def _font(size: int):
    for p in get_font_candidates():
        if Path(p).is_file():
            try:
                return ImageFont.truetype(p, size)
            except OSError:
                continue
    return ImageFont.load_default()


def make_triptych(
    images: list[Path], labels: list[str], out_path: Path, max_width: int = 960
) -> Path:
    """将 N 张帧图横向拼接并标注帧号/时间码，用于三联对比或区间证据条。"""
    imgs = [Image.open(p).convert("RGB") for p in images]
    w = min(im.width for im in imgs)
    h = min(im.height for im in imgs)
    # 统一缩放到一致宽度，避免超大图内存膨胀
    scale = min(1.0, max_width / max(1, w))
    tw, th = max(1, int(w * scale)), max(1, int(h * scale))
    resized = [im.resize((tw, th), Image.Resampling.LANCZOS) for im in imgs]
    bar = 34
    canvas = Image.new("RGB", (tw * len(imgs), th + bar), (24, 26, 32))
    draw = ImageDraw.Draw(canvas)
    font = _font(16)
    for i, (im, label) in enumerate(zip(resized, labels)):
        canvas.paste(im, (i * tw, bar))
        fill = (255, 92, 92) if label.startswith(("问题帧", "起点", "终点")) else (210, 214, 222)
        draw.text((i * tw + 10, 7), label, fill=fill, font=font)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, quality=90)
    for im in imgs:
        im.close()
    return out_path


def plan_range_samples(frame_no: int, end_no: int, fps: float, prev_no: int) -> tuple[list[int], list[str]]:
    """按区间时长分级抽样并生成标签。

    ≤1s：前帧 / 问题帧 / 终点（保留运动穿帮的前后对照）
    ≤3s：起点 / 终点（静态穿帮，避免中间帧稀释细节）
    ≤10s：起点 / 中点 / 终点（确认问题持续存在）
    >10s：起点 / 25% / 50% / 75% / 终点（长区间上下文与范围校验）
    """
    span = end_no - frame_no
    duration_s = span / fps
    if duration_s <= 1.0:
        return [prev_no, frame_no, end_no], ["前帧", "问题帧", "终点"]
    if duration_s <= 3.0:
        return [frame_no, end_no], ["起点", "终点"]
    if duration_s <= 10.0:
        return [frame_no, frame_no + round(span / 2), end_no], ["起点", "中点", "终点"]
    return sorted({frame_no + round(span * i / 4) for i in range(5)}), ["起点", "区间", "区间", "区间", "终点"]


def collect_evidence(issue: dict, video: dict, index: dict) -> dict:
    """抽取单条问题的前后帧或区间抽样帧，并同步数据库。"""
    frame_no = int(issue["frame_no"])
    end_no = issue.get("end_frame_no")
    end_no = int(end_no) if end_no is not None else None
    total = int(index["frame_count"])
    fps = index["fps_num"] / index["fps_den"]
    src = Path(video["path"])
    out_dir = EVIDENCE_DIR / video["fingerprint"]
    out_dir.mkdir(parents=True, exist_ok=True)
    label = issue["issue_label"]

    def fname(tag: str) -> str:
        return f"{label}_{tag}.jpg"

    paths = {
        "img_prev": out_dir / fname("prev"),
        "img_main": out_dir / fname("main"),
        "img_next": out_dir / fname("next"),
    }
    triptych = out_dir / fname("triptych")

    if end_no is None:
        prev_no = max(0, frame_no - 1)
        next_no = min(total - 1, frame_no + 1)
        extract_frame(src, prev_no, paths["img_prev"])
        extract_frame(src, frame_no, paths["img_main"])
        extract_frame(src, next_no, paths["img_next"])
        make_triptych(
            [paths["img_prev"], paths["img_main"], paths["img_next"]],
            [
                f"前帧 #{prev_no} {frame_to_timecode(prev_no, fps)}",
                f"问题帧 #{frame_no} {frame_to_timecode(frame_no, fps)} [{label}]",
                f"后帧 #{next_no} {frame_to_timecode(next_no, fps)}",
            ],
            triptych,
        )
    else:
        end_no = max(frame_no, min(total - 1, end_no))
        prev_no = max(0, frame_no - 1)
        next_no = end_no
        extract_frame(src, prev_no, paths["img_prev"])
        extract_frame(src, frame_no, paths["img_main"])
        extract_frame(src, next_no, paths["img_next"])
        sample_frames, tags = plan_range_samples(frame_no, end_no, fps, prev_no)
        sample_paths = []
        for n in sample_frames:
            p = paths["img_main"] if n == frame_no else (
                paths["img_next"] if n == end_no else out_dir / fname(f"s{n}")
            )
            if n != frame_no and n != end_no:
                extract_frame(src, n, p)
            sample_paths.append(p)
        labels = [f"{tag} #{n} {frame_to_timecode(n, fps)}" for tag, n in zip(tags, sample_frames)]
        make_triptych(
            sample_paths,
            labels,
            triptych,
            max_width=360 if len(sample_paths) > 3 else 960,
        )

    rel = {k: str(v.relative_to(EVIDENCE_DIR.parent)).replace("\\", "/") for k, v in paths.items()}
    rel["img_triptych"] = str(triptych.relative_to(EVIDENCE_DIR.parent)).replace("\\", "/")
    # 区间可能在中途被修改，仅当数据库范围未变时写入，避免旧取证覆盖新结果
    latest = db.get_issue(issue["issue_id"])
    if latest and (latest["frame_no"], latest.get("end_frame_no")) == (frame_no, end_no):
        db.update_evidence(issue["issue_id"], rel)
    return rel


class EvidenceWorker:
    """后台线程池：取证失败不丢弃问题记录，可重试。"""

    def __init__(self, max_workers: int = 2):
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
        self._futures: dict[int, concurrent.futures.Future] = {}

    def _prune(self, max_done: int = 200) -> None:
        """仅保留最近 200 条已完成任务的结果，避免长期审查内存累积。"""
        done_ids = [iid for iid, f in self._futures.items() if f.done()]
        if len(done_ids) > max_done:
            for iid in done_ids[: len(done_ids) - max_done]:
                self._futures.pop(iid, None)

    def submit(self, issue_id: int, video: dict, index: dict, force: bool = False) -> None:
        self._prune()
        old = self._futures.get(issue_id)
        if old and not old.done():
            if not force:
                return
            old.cancel()
        future = self._pool.submit(self._work, issue_id, video, index)
        self._futures[issue_id] = future

    def _work(self, issue_id: int, video: dict, index: dict) -> None:
        issue = db.get_issue(issue_id)
        if issue:
            collect_evidence(issue, video, index)

    def wait(self, timeout: int = 300) -> None:
        concurrent.futures.wait(list(self._futures.values()), timeout=timeout)

    def status(self, issue_id: int) -> str:
        f = self._futures.get(issue_id)
        if not f:
            return "not_submitted"
        if f.done():
            try:
                f.result()
                return "done"
            except Exception as exc:  # noqa: BLE001
                return f"error: {exc}"
        return "running"
