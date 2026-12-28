"""本地 HTTP 服务：静态前端 + 审片 API + 支持 Range 的视频流。"""
from __future__ import annotations

import json
import mimetypes
import os
import time
from fractions import Fraction
import re
import secrets
import shutil
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from .core import asr, db, evidence, exporter, folder_picker, media, stream_asr
from .core.config import CACHE_DIR, DATA_DIR, DEFAULT_PORT, EVIDENCE_DIR, OUTPUT_DIR, UPLOAD_DIR, WEB_DIR
from .core.timecode import frame_to_timecode, nearest_frame

_worker = evidence.EvidenceWorker(max_workers=2)
_active_video: dict = {}
_index_locks_guard = threading.Lock()
_index_locks: dict[str, threading.Lock] = {}


class BodyTooLarge(Exception):
    pass


# 本地服务安全边界：同源白名单 + 每次启动随机 CSRF 令牌 + 静态资源白名单
_CSRF_TOKEN = secrets.token_hex(16)
_ALLOWED_ORIGINS = frozenset({
    f"http://127.0.0.1:{DEFAULT_PORT}",
    f"http://localhost:{DEFAULT_PORT}",
})
_STATIC_WHITELIST = frozenset({"index.html", "style.css", "app.js"})
_STREAM_CHUNK = 65536
_MAX_JSON_BYTES = 1024 * 1024
_MAX_UPLOAD_BYTES = int(os.environ.get("FRAME_MARK_MAX_UPLOAD_MB", "4096")) * 1024 * 1024
_MAX_SCAN_FILES = 500


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    request_queue_size = 64

    def log_message(self, fmt: str, *args) -> None:  # noqa: A002
        import sys
        print("[HTTP]", self.command, self.path, *args, file=sys.stderr, flush=True)

    def _security_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")

    def _send(self, status: int, body: bytes, ctype: str = "application/json", extra: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._security_headers()
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, obj):
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _guard(self) -> bool:
        """同源与 CSRF 校验：阻断任意外部网页跨源读写本地服务。"""
        origin = self.headers.get("Origin")
        site = self.headers.get("Sec-Fetch-Site")
        allowed = set(_ALLOWED_ORIGINS)
        host = self.headers.get("Host", "")
        if re.fullmatch(r"(?:127\.0\.0\.1|localhost):\d+", host):
            allowed.add(f"http://{host}")
        if origin is not None:
            if origin not in allowed:
                self._json(403, {"error": "forbidden: cross-origin request"})
                return False
        elif site is not None and site not in ("same-origin", "none"):
            self._json(403, {"error": "forbidden: cross-site request"})
            return False
        if self.command not in ("GET", "HEAD", "OPTIONS"):
            token = self.headers.get("X-CSRF-Token", "")
            if not secrets.compare_digest(token, _CSRF_TOKEN):
                self._json(403, {"error": "forbidden: invalid CSRF token"})
                return False
        return True

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length == 0:
            return {}
        if length < 0 or length > _MAX_JSON_BYTES:
            raise BodyTooLarge("请求体过大")
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def _serve_index(self):
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8").replace("__CSRF_TOKEN__", _CSRF_TOKEN)
        self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")

    def _serve_file(self, path: Path, range_header: str | None = None):
        """按 64KB 分块流式发送文件，避免大视频全量 read_bytes 占满内存。"""
        if not path.is_file():
            return self._json(404, {"error": "file not found"})
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        size = path.stat().st_size
        start, end, status = 0, size - 1, 200
        if range_header:
            m = re.match(r"bytes=(\d*)-(\d*)", range_header)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else size - 1
                else:
                    suffix = int(m.group(2))
                    start = max(0, size - suffix)
                    end = size - 1
                end = min(end, size - 1)
                if size == 0 or start > end:
                    return self._send(416, b"", extra={"Content-Range": f"bytes */{size}"})
                status = 206
        length = max(0, end - start + 1)
        extra = {"Accept-Ranges": "bytes"}
        if status == 206:
            extra["Content-Range"] = f"bytes {start}-{end}/{size}"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self._security_headers()
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()
        try:
            with path.open("rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(_STREAM_CHUNK, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):  # noqa: N802
        if not self._guard():
            return
        u = urlparse(self.path)
        path = unquote(u.path)
        qs = parse_qs(u.query)

        if path == "/api/health":
            return self._json(200, {"status": "ok"})
        if path == "/api/asr/status":
            return self._json(200, stream_asr.status())
        if path.startswith("/api/download/"):
            return self._download(path[len("/api/download/"):])
        if path == "/api/videos":
            return self._json(200, {"videos": db.list_videos()})
        if path.startswith("/api/videos/") and path.endswith("/frames"):
            fp = path.split("/")[3]
            video = db.get_video(fp)
            if not video:
                return self._json(404, {"error": "video not found"})
            if video.get("source_missing"):
                return self._json(409, {"error": "source_missing", "message": f"源视频不存在：{video['path']}"})
            if not db.is_index_ready(video):
                return self._json(409, {
                    "error": "index_not_ready",
                    "stale_cache": bool(video.get("index_ready_db", video.get("index_ready", 1))),
                    "message": "帧索引尚未建立或缓存已失效，请重建索引",
                })
            return self._json(200, db.load_frame_index(video))
        if path == "/api/issues":
            return self._json(200, {"issues": db.list_issues(qs.get("fingerprint", [None])[0])})
        if path.startswith("/api/evidence/status/"):
            iid = int(path.rsplit("/", 1)[1])
            return self._json(200, {"status": _worker.status(iid)})
        if path.startswith("/media/"):
            fp = path[len("/media/"):]
            video = db.get_video(fp)
            if not video:
                return self._json(404, {"error": "video not found"})
            return self._serve_file(Path(video["playable_path"]), self.headers.get("Range"))
        if path.startswith("/evidence/"):
            target = (DATA_DIR / path[len("/evidence/"):]).resolve()
            if DATA_DIR.resolve() not in target.parents:
                return self._json(403, {"error": "forbidden"})
            return self._serve_file(target, self.headers.get("Range"))
        if path in ("/", "/index.html"):
            return self._serve_index()
        if path.startswith("/web/"):
            name = path[len("/web/"):]
            if name not in _STATIC_WHITELIST:
                return self._json(403, {"error": "forbidden"})
            candidate = (WEB_DIR / name).resolve()
            if candidate.parent != WEB_DIR.resolve() or not candidate.is_file():
                return self._json(403, {"error": "forbidden"})
            return self._serve_file(candidate)
        filename = path.lstrip("/")
        if filename in _STATIC_WHITELIST:
            return self._serve_file(WEB_DIR / filename)
        return self._json(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        if not self._guard():
            return
        u = urlparse(self.path)
        path = unquote(u.path)
        try:
            if path == "/api/videos/upload":
                return self._upload_video()
            if path.startswith("/api/asr/stream/"):
                return self._stream_asr(path, u)
            if path == "/api/asr":
                return self._asr()
            body = self._body()
            if path == "/api/videos/import":
                return self._import_video(body)
            if path == "/api/videos/scan-dir":
                return self._scan_dir(body)
            if path == "/api/fs/pick-dir":
                return self._pick_dir()
            if path == "/api/videos/ensure-index":
                return self._ensure_index(body)
            if path == "/api/issues":
                return self._create_issue(body)
            if path == "/api/export":
                return self._export(body)
            if path == "/api/export/html":
                return self._export_html_only(body)
            if path.startswith("/api/issues/") and path.endswith("/evidence"):
                iid = int(path.split("/")[3])
                issue = db.get_issue(iid)
                if not issue:
                    return self._json(404, {"error": "issue not found"})
                video = db.get_video(issue["fingerprint"])
                return self._submit_evidence(iid, video)
            return self._json(404, {"error": "not found"})
        except BodyTooLarge as exc:
            return self._json(413, {"error": str(exc)})
        except FileNotFoundError as exc:
            return self._json(409, {"error": "index_not_ready", "message": f"帧索引缓存缺失：{exc}"})
        except Exception as exc:  # noqa: BLE001
            return self._json(500, {"error": str(exc)})

    def _submit_evidence(self, issue_id: int, video: dict | None):
        if not video or video.get("source_missing"):
            return self._json(409, {"error": "source_missing", "message": "源视频不存在，无法取证"})
        if not db.is_index_ready(video):
            return self._json(409, {"error": "index_not_ready", "message": "帧索引缓存缺失，请先重建索引"})
        _worker.submit(issue_id, video, db.load_frame_index(video))
        return self._json(200, {"ok": True})

    def _stream_asr(self, path: str, parsed_url):
        sub = path[len("/api/asr/stream/"):]
        qs = parse_qs(parsed_url.query)
        sid = (qs.get("session") or [None])[0]
        if sub not in ("start", "chunk", "finish", "cancel"):
            return self._json(404, {"error": "not found"})
        if sub != "start" and not sid:
            return self._json(400, {"error": "缺少语音会话 ID"})
        length = int(self.headers.get("Content-Length", "0"))
        if length < 0 or length > stream_asr.MAX_CHUNK_BYTES + 1024:
            return self._json(413, {"error": "音频分块过大"})
        pcm = self.rfile.read(length) if length else b""
        try:
            if sub == "start":
                return self._json(200, stream_asr.start_session())
            if sub == "chunk":
                return self._json(200, stream_asr.push_chunk(sid, pcm))
            if sub == "finish":
                return self._json(200, stream_asr.finish_session(sid, pcm))
            return self._json(200, stream_asr.cancel_session(sid))
        except stream_asr.StreamAsrError as exc:
            return self._json(exc.code, {"error": exc.message})
        except Exception as exc:  # noqa: BLE001
            import sys
            import traceback

            print("[STREAM_ASR] unexpected error", traceback.format_exc(), file=sys.stderr, flush=True)
            return self._json(500, {"error": f"语音识别失败（{type(exc).__name__}），请改用键盘输入"})

    def _asr(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return self._json(400, {"error": "未收到语音数据"})
        if length > asr.MAX_AUDIO_BYTES:
            return self._json(413, {"error": "语音过长，请控制在 20 秒内"})
        audio = self.rfile.read(length)
        try:
            result = asr.transcribe(audio)
        except asr.AsrError as exc:
            return self._json(exc.code, {"error": exc.message})
        except Exception as exc:  # noqa: BLE001
            import sys
            import traceback
            from .core.config import DATA_DIR

            detail = traceback.format_exc()
            print("[ASR] unexpected error", detail, file=sys.stderr, flush=True)
            try:
                with (DATA_DIR / "asr_error.log").open("a", encoding="utf-8") as log:
                    log.write(detail + "\n")
            except OSError:
                pass
            return self._json(500, {"error": f"语音识别失败（{type(exc).__name__}），请改用键盘输入"})
        return self._json(200, result)

    def do_PATCH(self):  # noqa: N802
        if not self._guard():
            return
        m = re.match(r"^/api/issues/(\d+)$", urlparse(self.path).path)
        if not m:
            return self._json(404, {"error": "not found"})
        try:
            return self._patch_issue(int(m.group(1)), self._body())
        except ValueError as exc:
            return self._json(400, {"error": str(exc)})
        except BodyTooLarge as exc:
            return self._json(413, {"error": str(exc)})
        except FileNotFoundError as exc:
            return self._json(409, {"error": "index_not_ready", "message": f"帧索引缓存缺失：{exc}"})
        except Exception as exc:  # noqa: BLE001
            return self._json(500, {"error": str(exc)})

    def _patch_issue(self, issue_id: int, body: dict):
        old = db.get_issue(issue_id)
        if not old:
            return self._json(404, {"error": "issue not found"})
        fields = dict(body)
        video = db.get_video(old["fingerprint"])
        if not video or video.get("source_missing") or not db.is_index_ready(video):
            return self._json(409, {"error": "index_not_ready", "message": "帧索引缓存缺失或源视频不存在，请先重建索引"})
        index = db.load_frame_index(video)
        count, fps = int(index["frame_count"]), index["fps"]
        new_start = int(old["frame_no"])
        new_end = old.get("end_frame_no")
        if "start_frame_no" in fields:
            n = int(fields["start_frame_no"])
            if n < 0 or n >= count:
                return self._json(400, {"error": f"起点帧超出范围：0–{count - 1}"})
            new_start = n
            fields["frame_no"] = n
            fields["pts_ms"] = float(index["pts_ms"][n])
            fields["timecode"] = frame_to_timecode(n, fps)
        if "end_frame_no" in fields:
            end = fields["end_frame_no"]
            if end is None:
                new_end = None
                fields["end_pts_ms"] = None
                fields["end_timecode"] = None
            else:
                end = int(end)
                if end < 0 or end >= count:
                    return self._json(400, {"error": f"终点帧超出范围：0–{count - 1}"})
                new_end = end
                fields["end_frame_no"] = end
                fields["end_pts_ms"] = float(index["pts_ms"][end])
                fields["end_timecode"] = frame_to_timecode(end, fps)
        if new_end is not None and new_end < new_start:
            return self._json(400, {"error": f"终点帧 #{new_end} 不能早于起点帧 #{new_start}"})
        issue = db.update_issue(issue_id, fields)
        if issue is None:
            return self._json(404, {"error": "issue not found"})
        if (issue["frame_no"], issue.get("end_frame_no")) != (old["frame_no"], old.get("end_frame_no")):
            db.clear_evidence(issue_id)
            _worker.submit(issue_id, video, index, force=True)
            issue = db.get_issue(issue_id)
        return self._json(200, {"issue": issue})

    def do_DELETE(self):  # noqa: N802
        if not self._guard():
            return
        path = unquote(urlparse(self.path).path)
        m = re.match(r"^/api/issues/(\d+)$", path)
        if m:
            return self._json(200, {"deleted": db.delete_issue(int(m.group(1)))})
        m = re.match(r"^/api/videos/([^/]+)$", path)
        if m:
            return self._delete_video(m.group(1))
        return self._json(404, {"error": "not found"})

    def _delete_video(self, fp: str):
        """从导入列表移除视频，仅清理工具生成的缓存/证据，不删除用户原始视频。"""
        video = db.delete_video(fp)
        if not video:
            return self._json(404, {"error": "video not found"})
        cache_root = CACHE_DIR.resolve()
        for key in ("index_path", "playable_path"):
            raw = video.get(key)
            if not raw:
                continue
            p = Path(raw).resolve()
            if p.parent == cache_root and p.is_file():
                p.unlink(missing_ok=True)
        ev = (EVIDENCE_DIR / fp).resolve()
        if ev.parent == EVIDENCE_DIR.resolve() and ev.is_dir():
            shutil.rmtree(ev, ignore_errors=True)
        source = Path(video["path"]).resolve()
        upload_removed = False
        if source.parent == UPLOAD_DIR.resolve() and source.is_file():
            source.unlink(missing_ok=True)
            upload_removed = True
        return self._json(200, {
            "deleted": True,
            "fingerprint": fp,
            "issue_count": video["issue_count"],
            "source_kept": video["path"],
            "upload_copy_removed": upload_removed,
        })

    def _upload_video(self):
        """接收浏览器原生文件选择器选中的视频，流式落盘后建立帧索引。"""
        name = unquote(self.headers.get("X-File-Name", ""))
        safe = re.sub(r'[\\/:*?"<>|\r\n]', "_", Path(name).name) or "upload.mp4"
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return self._json(400, {"error": "空文件"})
        if length > _MAX_UPLOAD_BYTES:
            return self._json(413, {"error": f"视频超过上传上限（{_MAX_UPLOAD_BYTES // 1048576} MB）"})
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        tmp = UPLOAD_DIR / f"_tmp_{threading.get_ident()}_{id(self)}.part"
        try:
            remaining, written = length, 0
            with tmp.open("wb") as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    f.write(chunk)
                    written += len(chunk)
                    remaining -= len(chunk)
            if remaining > 0 or written != length:
                return self._json(400, {"error": "上传不完整"})
            fp = media.fingerprint_of(tmp)
            existing = db.get_video(fp)
            if existing and Path(existing["path"]).is_file():
                tmp.unlink(missing_ok=True)
                src = Path(existing["path"])
                copied = False
            else:
                src = UPLOAD_DIR / f"{fp[:10]}_{safe}"
                shutil.move(str(tmp), str(src))
                copied = True
            index = media.build_index(src, fp)
            index["index_path"] = str(CACHE_DIR / f"{fp}.index.json")
            playable = media.ensure_playable(src, fp, index["codec"])
            video = db.upsert_video(fp, src, playable, index, original_name=Path(name).name, index_ready=1)
            db.mark_index_ready(fp)
            return self._json(200, {"video": video, "index": index, "copied": copied})
        except Exception as exc:  # noqa: BLE001
            return self._json(500, {"error": str(exc)})
        finally:
            tmp.unlink(missing_ok=True)

    def _import_video(self, body: dict):
        if self.headers.get("X-Local-Confirm") != "1":
            return self._json(403, {"error": "需要本地显式确认（X-Local-Confirm: 1）"})
        src = Path(body.get("path", "")).expanduser()
        if not src.is_file():
            return self._json(400, {"error": f"文件不存在：{src}"})
        fp = media.fingerprint_of(src)
        index = media.build_index(src, fp)
        index["index_path"] = str(CACHE_DIR / f"{fp}.index.json")
        playable = media.ensure_playable(src, fp, index["codec"])
        video = db.upsert_video(fp, src, playable, index, original_name=src.name, index_ready=1)
        db.mark_index_ready(fp)
        return self._json(200, {"video": video, "index": index})

    def _pick_dir(self):
        """弹出 Windows 原生文件夹选择窗口，仅返回路径，不复制文件。"""
        if self.headers.get("X-Local-Confirm") != "1":
            return self._json(403, {"error": "需要本地显式确认（X-Local-Confirm: 1）"})
        initial = None
        try:
            vs = db.list_videos()
            if vs:
                parent = Path(vs[0].get("path") or "").parent
                if parent.is_dir():
                    initial = str(parent)
            chosen = folder_picker.pick_folder(initial_dir=initial)
        except TimeoutError as exc:
            return self._json(504, {"error": str(exc)})
        except RuntimeError as exc:
            return self._json(409, {"error": str(exc)})
        return self._json(200, {"path": chosen, "cancelled": chosen is None})

    def _scan_dir(self, body: dict):
        """批量登记本地目录/文件中的视频：零复制、不建索引，仅元信息登记。"""
        if self.headers.get("X-Local-Confirm") != "1":
            return self._json(403, {"error": "需要本地显式确认（X-Local-Confirm: 1）"})
        raw_paths = body.get("paths", body.get("path", []))
        if isinstance(raw_paths, str):
            raw_paths = [p for p in raw_paths.splitlines() if p.strip()]
        if not isinstance(raw_paths, list) or not raw_paths or len(raw_paths) > 100:
            return self._json(400, {"error": "请提供 1–100 个本地目录或文件路径"})
        if any(not isinstance(p, str) or len(p) > 4096 for p in raw_paths):
            return self._json(400, {"error": "路径格式不合法"})
        recursive = bool(body.get("recursive", False))
        started = time.monotonic()
        try:
            files = media.scan_paths(raw_paths, recursive=recursive, limit=_MAX_SCAN_FILES)
        except ValueError as exc:
            return self._json(400, {"error": str(exc)})
        registered, skipped, failed = 0, 0, []
        for src in files:
            try:
                fp = media.fingerprint_of(src)
                existing = db.get_video(fp)
                cache = CACHE_DIR / f"{fp}.index.json"
                meta = media.probe_meta(src)
                fr = Fraction(meta["fps"]).limit_denominator(1001)
                fps_num, fps_den = fr.numerator, fr.denominator
                est_frames = max(1, round((meta.get("duration_ms") or 0) / 1000 * meta["fps"])) if meta.get("duration_ms") else 0
                index = {
                    "fps": meta["fps"],
                    "fps_num": fps_num,
                    "fps_den": fps_den,
                    "width": meta["width"],
                    "height": meta["height"],
                    "duration_ms": meta.get("duration_ms") or 0,
                    "frame_count": est_frames,
                    "codec": meta["codec"],
                    "index_path": str(cache),
                }
                playable = src
                if existing:
                    prev = Path(existing.get("playable_path") or "")
                    if prev.is_file():
                        playable = prev
                    skipped += 1
                ready = 1 if cache.is_file() else 0
                db.upsert_video(fp, src, playable, index, original_name=src.name, index_ready=ready)
                registered += 1
            except Exception as exc:  # noqa: BLE001
                failed.append({"path": str(src), "error": str(exc)[:300]})
        return self._json(200, {
            "registered": registered,
            "skipped": skipped,
            "failed": failed,
            "elapsed_ms": round((time.monotonic() - started) * 1000),
            "videos": db.list_videos(),
        })

    def _ensure_index(self, body: dict):
        """按需为选中视频建立逐帧索引与播放代理（同指纹并发互斥）。"""
        fp = body.get("fingerprint")
        video = db.get_video(fp) if fp else None
        if not video:
            return self._json(404, {"error": "video not found"})
        if db.is_index_ready(video):
            return self._json(200, {"video": video, "index": db.load_frame_index(video), "built": False})
        try:
            built = _rebuild_index(fp)
        except FileNotFoundError as exc:
            return self._json(404, {"error": f"源视频不存在：{exc}"})
        return self._json(200, built)

    def _create_issue(self, body: dict):
        fp = body.get("fingerprint")
        video = db.get_video(fp)
        if not video:
            return self._json(400, {"error": "video not imported"})
        if video.get("source_missing"):
            return self._json(409, {"error": "source_missing", "message": f"源视频不存在：{video['path']}"})
        if not db.is_index_ready(video):
            return self._json(409, {"error": "index_not_ready", "message": "帧索引缓存缺失或尚未建立，请重建索引后再打点"})
        index = db.load_frame_index(video)
        count = int(index["frame_count"])
        try:
            frame_no = int(body["frame_no"])
        except (KeyError, TypeError, ValueError):
            return self._json(400, {"error": "缺少合法的 frame_no"})
        if frame_no < 0 or frame_no >= count:
            return self._json(400, {"error": f"帧号超出范围：0–{count - 1}"})
        pts_ms = index["pts_ms"][frame_no]
        fps = index["fps"]
        payload = {
            "fingerprint": fp,
            "frame_no": frame_no,
            "pts_ms": pts_ms,
            "timecode": frame_to_timecode(frame_no, fps),
            "norm_x": body["norm_x"],
            "norm_y": body["norm_y"],
            "category": body["category"],
            "description": body["description"],
        }
        issue = db.add_issue(payload)
        _worker.submit(issue["issue_id"], video, index)
        return self._json(201, {"issue": issue})

    def _export(self, body: dict):
        fp = body.get("fingerprint")
        video = db.get_video(fp)
        if not video:
            return self._json(400, {"error": "video not imported"})
        issues = db.list_issues(fp)
        if not issues:
            return self._json(400, {"error": "暂无问题可导出：请先在视频中打点并记录穿帮原因"})
        _repair_issues_evidence(fp)
        _worker.wait(timeout=300)
        result = exporter.export_package(video, issues)
        zip_name = Path(result["zip"]).name
        result["filename"] = zip_name
        result["download"] = f"/api/download/{quote(zip_name)}"
        return self._json(200, result)

    def _export_html_only(self, body: dict):
        fp = body.get("fingerprint")
        video = db.get_video(fp)
        if not video:
            return self._json(400, {"error": "video not imported"})
        issues = db.list_issues(fp)
        if not issues:
            return self._json(400, {"error": "暂无问题可导出：请先在视频中打点并记录穿帮原因"})
        _repair_issues_evidence(fp)
        _worker.wait(timeout=300)
        out = exporter.export_html_only(video, issues)
        name = out.name
        return self._json(200, {
            "html": str(out),
            "filename": name,
            "download": f"/api/download/{quote(name)}",
            "issue_count": len(issues),
        })

    def _download(self, name: str):
        """以浏览器附件形式下载返修包 ZIP 或单文件 HTML，走浏览器默认下载目录。"""
        name = Path(unquote(name)).name
        if not name.endswith((".zip", ".html")) or "/" in name or "\\" in name:
            return self._json(400, {"error": "invalid file name"})
        target = (OUTPUT_DIR / name).resolve()
        if target.parent != OUTPUT_DIR.resolve() or not target.is_file():
            return self._json(404, {"error": "file not found"})
        size = target.stat().st_size
        ctype = "text/html; charset=utf-8" if name.endswith(".html") else "application/zip"
        ascii_name = "review.html" if name.endswith(".html") else "review_package.zip"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.send_header(
            "Content-Disposition",
            f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}",
        )
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with target.open("rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)


def _rebuild_index(fp: str) -> dict:
    """重建单个视频的逐帧索引与播放代理（同指纹并发互斥）。"""
    with _index_locks_guard:
        lock = _index_locks.setdefault(fp, threading.Lock())
    with lock:
        video = db.get_video(fp)
        if not video:
            raise KeyError(fp)
        if db.is_index_ready(video):
            return {"video": video, "index": db.load_frame_index(video), "built": False}
        src = Path(video["path"])
        if not src.is_file():
            raise FileNotFoundError(src)
        cache = db.frame_index_path(video)
        index = media.build_index(src, fp)
        index["index_path"] = str(cache)
        playable = media.ensure_playable(src, fp, index["codec"])
        video = db.upsert_video(fp, src, playable, index, index_ready=1)
        db.mark_index_ready(fp)
        return {"video": video, "index": index, "built": True}


def _evidence_missing(issue: dict) -> bool:
    for key in ("img_main", "img_prev", "img_next", "img_triptych"):
        rel = issue.get(key)
        if not rel or not (DATA_DIR / rel).is_file():
            return True
    return False


def _repair_issues_evidence(fp: str) -> int:
    """补齐指定视频缺失的证据图（必要时重建帧缓存），返回重算条数。"""
    issues = [i for i in db.list_issues(fp) if _evidence_missing(i)]
    if not issues:
        return 0
    video = db.get_video(fp)
    if not video or video.get("source_missing"):
        return 0
    try:
        _rebuild_index(fp)
    except (FileNotFoundError, RuntimeError, OSError):
        return 0
    video = db.get_video(fp)
    index = db.load_frame_index(video)
    for issue in issues:
        _worker.submit(issue["issue_id"], video, index, force=True)
    return len(issues)


def _repair_stale_data() -> None:
    """后台自愈：为有问题但证据图缺失的视频重建缓存与证据（不触碰源文件）。"""
    try:
        fps = sorted({i["fingerprint"] for i in db.list_issues() if _evidence_missing(i)})
        for fp in fps:
            n = _repair_issues_evidence(fp)
            if n:
                print(f"[REPAIR] {fp}: 已重新提交 {n} 条证据取证", file=sys.stderr, flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[REPAIR] 存量证据自愈失败：{exc}", file=sys.stderr, flush=True)


def main(open_browser: bool = True) -> None:
    db.init_db()
    print("[INIT] 存储校验：", db.reconcile_storage(), file=sys.stderr, flush=True)
    threading.Thread(target=stream_asr.warmup, name="asr-warmup", daemon=True).start()
    threading.Thread(target=_repair_stale_data, name="repair-stale", daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", DEFAULT_PORT), Handler)
    url = f"http://127.0.0.1:{DEFAULT_PORT}/"
    print(f"离线审片打点工具已启动：{url}")
    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
