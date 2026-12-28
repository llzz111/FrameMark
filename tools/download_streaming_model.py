"""下载本机流式 ASR 模型（sherpa-onnx Zipformer2 CTC 中文 int8）。

默认使用 hf-mirror.com，多线程 Range 分段下载；可用 FRAME_MARK_HF_MIRROR 覆盖镜像。
用法：python tools/download_streaming_model.py [目标目录]
"""
from __future__ import annotations

import os
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

REPO = os.environ.get("FRAME_MARK_ASR_HF_REPO", "csukuangfj/sherpa-onnx-streaming-zipformer-ctc-zh-int8-2025-06-30")
MIRROR = os.environ.get("FRAME_MARK_HF_MIRROR", "https://hf-mirror.com")
FILES = ("model.int8.onnx", "tokens.txt", "README.md")
PARTS = 8
CHUNK = 4 * 1024 * 1024


def url_of(name: str) -> str:
    return f"{MIRROR}/{REPO}/resolve/main/{name}"


def head_size(url: str) -> int:
    req = urllib.request.Request(url, method="HEAD")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return int(resp.headers.get("Content-Length", "0"))


HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) FrameMark/1.1"}


def fetch_range(url: str, start: int, end: int, out: Path, idx: int) -> int:
    part = out.with_name(out.name + f".part{idx}")
    expect = end - start + 1
    if part.is_file() and part.stat().st_size == expect:
        return expect
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={**HEADERS, "Range": f"bytes={start}-{end}"})
            with urllib.request.urlopen(req, timeout=90) as resp, part.open("wb") as f:
                while True:
                    buf = resp.read(CHUNK)
                    if not buf:
                        break
                    f.write(buf)
            if part.stat().st_size == expect:
                return expect
        except Exception as exc:  # noqa: BLE001
            if attempt == 3:
                raise RuntimeError(f"分段 {idx} 下载失败：{exc}") from exc
            time.sleep(1 + attempt)
    raise RuntimeError(f"分段 {idx} 长度不符")


def download_file(name: str, dst: Path) -> None:
    url = url_of(name)
    total = head_size(url)
    if not total:
        raise RuntimeError(f"无法获取文件大小：{url}")
    out = dst / name
    if out.is_file() and out.stat().st_size == total:
        print(f"[SKIP] {name} ({total} bytes)", flush=True)
        return
    print(f"[GET ] {name} ({total / 1048576:.1f} MB)", flush=True)
    if total < 1024 * 1024:
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=60) as resp, out.open("wb") as f:
            while True:
                buf = resp.read(CHUNK)
                if not buf:
                    break
                f.write(buf)
        if out.stat().st_size != total:
            raise RuntimeError(f"文件长度校验失败：{out}")
        print(f"[OK  ] {name}", flush=True)
        return
    ranges = [(i, s, min(s + (total + PARTS - 1) // PARTS - 1, total - 1))
              for i, s in enumerate(range(0, total, (total + PARTS - 1) // PARTS))]
    with ThreadPoolExecutor(max_workers=PARTS) as pool:
        futs = [pool.submit(fetch_range, url, s, e, out, i) for i, s, e in ranges]
        for fut in as_completed(futs):
            fut.result()
    with out.open("wb") as target:
        for i, _, _ in ranges:
            part = out.with_name(out.name + f".part{i}")
            with part.open("rb") as src:
                while True:
                    buf = src.read(CHUNK)
                    if not buf:
                        break
                    target.write(buf)
            part.unlink()
    if out.stat().st_size != total:
        raise RuntimeError(f"文件长度校验失败：{out}")
    print(f"[OK  ] {name}", flush=True)


def download(dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        download_file(name, dst)


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parents[1] / "models" / Path(REPO).name
    download(target)
