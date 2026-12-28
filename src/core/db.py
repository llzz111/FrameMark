"""SQLite 持久化层（WAL 模式，每条提交即时落盘）。"""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS videos (
  fingerprint TEXT PRIMARY KEY,
  filename    TEXT NOT NULL,
  original_name TEXT,
  path        TEXT NOT NULL,
  playable_path TEXT NOT NULL,
  size_bytes  INTEGER NOT NULL,
  codec       TEXT NOT NULL,
  fps         REAL NOT NULL,
  fps_num     INTEGER NOT NULL,
  fps_den     INTEGER NOT NULL,
  width       INTEGER,
  height      INTEGER,
  duration_ms INTEGER,
  frame_count INTEGER,
  index_path  TEXT NOT NULL,
  index_ready INTEGER NOT NULL DEFAULT 1,
  created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS issues (
  issue_id    INTEGER PRIMARY KEY AUTOINCREMENT,
  seq_no      INTEGER NOT NULL DEFAULT 0,
  fingerprint TEXT NOT NULL REFERENCES videos(fingerprint),
  frame_no    INTEGER NOT NULL,
  pts_ms      REAL NOT NULL,
  timecode    TEXT NOT NULL,
  end_frame_no INTEGER,
  end_pts_ms   REAL,
  end_timecode TEXT,
  shot_no     TEXT,
  norm_x      REAL NOT NULL,
  norm_y      REAL NOT NULL,
  category    TEXT NOT NULL,
  description TEXT NOT NULL,
  status      TEXT NOT NULL DEFAULT 'pending',
  img_main    TEXT,
  img_prev    TEXT,
  img_next    TEXT,
  img_triptych TEXT,
  created_at  TEXT NOT NULL,
  updated_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_issues_video_frame ON issues(fingerprint, frame_no);
"""


def now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


@contextmanager
def connection():
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with connection() as conn:
        conn.execute("PRAGMA journal_mode=WAL")  # 数据库级持久设置，仅初始化一次
        conn.executescript(SCHEMA)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(issues)").fetchall()}
        if "seq_no" not in cols:
            conn.execute("ALTER TABLE issues ADD COLUMN seq_no INTEGER NOT NULL DEFAULT 0")
            rows = conn.execute(
                "SELECT issue_id, fingerprint FROM issues ORDER BY issue_id"
            ).fetchall()
            counters: dict[str, int] = {}
            for r in rows:
                fp = r["fingerprint"]
                counters[fp] = counters.get(fp, 0) + 1
                conn.execute("UPDATE issues SET seq_no=? WHERE issue_id=?", (counters[fp], r["issue_id"]))
        for col, col_type in (
            ("end_frame_no", "INTEGER"),
            ("end_pts_ms", "REAL"),
            ("end_timecode", "TEXT"),
        ):
            if col not in cols:
                conn.execute(f"ALTER TABLE issues ADD COLUMN {col} {col_type}")
        v_cols = {r["name"] for r in conn.execute("PRAGMA table_info(videos)").fetchall()}
        if "original_name" not in v_cols:
            conn.execute("ALTER TABLE videos ADD COLUMN original_name TEXT")
        if "index_ready" not in v_cols:
            conn.execute("ALTER TABLE videos ADD COLUMN index_ready INTEGER NOT NULL DEFAULT 1")
    backfill_original_names()
    renumber_all_issues()
    reconcile_storage()


def frame_index_path(video: dict) -> Path:
    """返回视频帧索引缓存的真实路径（数据库 index_path 优先，缺省回退标准命名）。"""
    from .config import CACHE_DIR

    raw = video.get("index_path") or ""
    return Path(raw) if raw else CACHE_DIR / f"{video['fingerprint']}.index.json"


def is_index_ready(video: dict | None) -> bool:
    """帧索引真值：标记就绪、缓存文件存在且源视频仍在。"""
    if not video:
        return False
    return bool(video.get("index_ready", 1)) and frame_index_path(video).is_file() and not video.get("source_missing", False)


def reconcile_storage() -> dict:
    """启动时校验缓存/源文件真值，校正失效的 index_ready 标记（幂等）。"""
    with connection() as conn:
        rows = conn.execute("SELECT * FROM videos").fetchall()
        index_reset, source_missing = 0, 0
        for r in rows:
            d = dict(r)
            src_ok = Path(d["path"]).is_file()
            cache_ok = frame_index_path(d).is_file()
            if not src_ok:
                source_missing += 1
            if d.get("index_ready", 1) and (not cache_ok or not src_ok):
                conn.execute("UPDATE videos SET index_ready=0 WHERE fingerprint=?", (d["fingerprint"],))
                index_reset += 1
    return {"videos": len(rows), "index_reset": index_reset, "source_missing": source_missing}


def natural_key(s: str) -> tuple:
    """自然排序键：EP2 < EP10，用于多集剧集列表稳定排序。"""
    return tuple(
        (0, int(part)) if part.isdigit() else (1, part.lower())
        for part in re.split(r"(\d+)", s or "")
        if part
    )


def _renumber(conn: sqlite3.Connection, fingerprint: str) -> int:
    """按视频时间线（frame_no, issue_id）重排该视频的问题编号 seq_no。"""
    rows = conn.execute(
        "SELECT issue_id, seq_no FROM issues WHERE fingerprint=? ORDER BY frame_no, issue_id",
        (fingerprint,),
    ).fetchall()
    changed = 0
    for seq, row in enumerate(rows, 1):
        if row["seq_no"] != seq:
            conn.execute("UPDATE issues SET seq_no=? WHERE issue_id=?", (seq, row["issue_id"]))
            changed += 1
    return changed


def renumber_all_issues() -> int:
    """全库按时间线重排编号（幂等），返回实际变更条数。"""
    changed = 0
    with connection() as conn:
        fps = [r["fingerprint"] for r in conn.execute("SELECT DISTINCT fingerprint FROM issues").fetchall()]
        for fp in fps:
            changed += _renumber(conn, fp)
    return changed


_PREFIXED = re.compile(r"^[0-9a-f]{10}_(.+)$", re.IGNORECASE)


def backfill_original_names() -> int:
    """回填历史上传记录的原始文件名（落盘规则 f'{fp[:10]}_{safe}' 可逆）。"""
    from .config import UPLOAD_DIR

    upload_root = UPLOAD_DIR.resolve()
    count = 0
    with connection() as conn:
        rows = conn.execute(
            "SELECT fingerprint, filename, path FROM videos WHERE original_name IS NULL OR original_name=''"
        ).fetchall()
        for r in rows:
            m = _PREFIXED.match(r["filename"])
            if not m:
                continue
            try:
                in_uploads = upload_root in Path(r["path"]).resolve().parents
            except OSError:
                in_uploads = False
            if not in_uploads:
                continue
            conn.execute(
                "UPDATE videos SET original_name=? WHERE fingerprint=?",
                (m.group(1), r["fingerprint"]),
            )
            count += 1
    return count


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    if "issue_id" in d:
        d.pop("shot_no", None)
        d["issue_label"] = f"P{d.get('seq_no') or d['issue_id']:03d}"
    elif "fingerprint" in d:
        d["display_name"] = d.get("original_name") or d["filename"]
        d["source_missing"] = not Path(d.get("path") or "").is_file()
        d["index_ready_db"] = d.get("index_ready", 1)
        # 运行期缓存可能被清理：列表与打点均以磁盘真值为准，避免 500 与坏图
        if d.get("index_ready", 1) and (d["source_missing"] or not frame_index_path(d).is_file()):
            d["index_ready"] = 0
    if "frame_no" in d:
        d["is_range"] = d.get("end_frame_no") is not None
        d["duration_frames"] = (d["end_frame_no"] - d["frame_no"] + 1) if d["is_range"] else 1
    return d


def upsert_video(
    fingerprint: str,
    path: Path,
    playable_path: Path,
    index: dict,
    original_name: str | None = None,
    index_ready: int = 1,
) -> dict:
    with connection() as conn:
        conn.execute(
            """
            INSERT INTO videos (fingerprint, filename, original_name, path, playable_path, size_bytes,
              codec, fps, fps_num, fps_den, width, height, duration_ms, frame_count,
              index_path, index_ready, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(fingerprint) DO UPDATE SET
              original_name=COALESCE(excluded.original_name, videos.original_name),
              path=excluded.path, playable_path=excluded.playable_path,
              codec=excluded.codec, fps=excluded.fps, fps_num=excluded.fps_num,
              fps_den=excluded.fps_den, width=excluded.width, height=excluded.height,
              duration_ms=excluded.duration_ms, frame_count=excluded.frame_count,
              index_path=excluded.index_path,
              index_ready=MAX(videos.index_ready, excluded.index_ready)
            """,
            (
                fingerprint,
                path.name,
                original_name,
                str(path.resolve()),
                str(playable_path.resolve()),
                path.stat().st_size,
                index.get("codec", "h264"),
                index["fps"],
                index["fps_num"],
                index["fps_den"],
                index["width"],
                index["height"],
                index["duration_ms"],
                index["frame_count"],
                index.get("index_path", ""),
                int(bool(index_ready)),
                now(),
            ),
        )
    return get_video(fingerprint)


def mark_index_ready(fingerprint: str) -> None:
    with connection() as conn:
        conn.execute("UPDATE videos SET index_ready=1 WHERE fingerprint=?", (fingerprint,))


def get_video(fingerprint: str) -> dict | None:
    with connection() as conn:
        return _row_to_dict(conn.execute("SELECT * FROM videos WHERE fingerprint=?", (fingerprint,)).fetchone())


def list_videos() -> list[dict]:
    with connection() as conn:
        rows = conn.execute("SELECT * FROM videos ORDER BY created_at DESC").fetchall()
    items = [_row_to_dict(r) for r in rows]
    items.sort(key=lambda v: (natural_key(v.get("display_name") or v["filename"]), v["created_at"]))
    return items


def load_frame_index(video: dict) -> dict:
    return json.loads(frame_index_path(video).read_text(encoding="utf-8"))


def add_issue(data: dict) -> dict:
    with connection() as conn:
        cur = conn.execute(
            """
            INSERT INTO issues (seq_no, fingerprint, frame_no, pts_ms, timecode,
              norm_x, norm_y, category, description, status, created_at)
            VALUES (0, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
            (
                data["fingerprint"],
                int(data["frame_no"]),
                float(data["pts_ms"]),
                data["timecode"],
                float(data["norm_x"]),
                float(data["norm_y"]),
                data["category"],
                data["description"].strip(),
                now(),
            ),
        )
        issue_id = cur.lastrowid
        _renumber(conn, data["fingerprint"])
    return get_issue(issue_id)


def get_issue(issue_id: int) -> dict | None:
    with connection() as conn:
        return _row_to_dict(conn.execute("SELECT * FROM issues WHERE issue_id=?", (issue_id,)).fetchone())


def list_issues(fingerprint: str | None = None) -> list[dict]:
    with connection() as conn:
        if fingerprint:
            rows = conn.execute(
                "SELECT * FROM issues WHERE fingerprint=? ORDER BY frame_no, issue_id",
                (fingerprint,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM issues ORDER BY issue_id").fetchall()
        return [_row_to_dict(r) for r in rows]


def update_issue(issue_id: int, fields: dict) -> dict | None:
    allowed = {
        "category", "description", "status", "norm_x", "norm_y",
        "frame_no", "pts_ms", "timecode",
        "end_frame_no", "end_pts_ms", "end_timecode",
    }
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return get_issue(issue_id)
    updates["updated_at"] = now()
    set_sql = ", ".join(f"{k}=?" for k in updates)
    with connection() as conn:
        row = conn.execute("SELECT fingerprint FROM issues WHERE issue_id=?", (issue_id,)).fetchone()
        conn.execute(
            f"UPDATE issues SET {set_sql} WHERE issue_id=?",
            (*updates.values(), issue_id),
        )
        if row:
            _renumber(conn, row["fingerprint"])
    return get_issue(issue_id)


def update_evidence(issue_id: int, paths: dict) -> None:
    allowed = {"img_main", "img_prev", "img_next", "img_triptych"}
    updates = {k: v for k, v in paths.items() if k in allowed}
    if not updates:
        return
    updates["updated_at"] = now()
    set_sql = ", ".join(f"{k}=?" for k in updates)
    with connection() as conn:
        conn.execute(f"UPDATE issues SET {set_sql} WHERE issue_id=?", (*updates.values(), issue_id))


def clear_evidence(issue_id: int) -> None:
    """区间起止变更时清空证据标记，使前端轮询能识别重算完成。"""
    update_evidence(issue_id, {
        "img_main": None, "img_prev": None, "img_next": None, "img_triptych": None
    })


def delete_video(fp: str) -> dict:
    """移除视频及其关联问题记录，返回被删视频信息（不触碰原始文件）。"""
    with connection() as conn:
        row = conn.execute("SELECT * FROM videos WHERE fingerprint=?", (fp,)).fetchone()
        if not row:
            return {}
        video = dict(row)
        cnt = conn.execute("SELECT COUNT(*) FROM issues WHERE fingerprint=?", (fp,)).fetchone()[0]
        conn.execute("DELETE FROM issues WHERE fingerprint=?", (fp,))
        conn.execute("DELETE FROM videos WHERE fingerprint=?", (fp,))
        video["issue_count"] = cnt
        return video


def delete_issue(issue_id: int) -> bool:
    with connection() as conn:
        row = conn.execute("SELECT fingerprint FROM issues WHERE issue_id=?", (issue_id,)).fetchone()
        cur = conn.execute("DELETE FROM issues WHERE issue_id=?", (issue_id,))
        if cur.rowcount > 0 and row:
            _renumber(conn, row["fingerprint"])
        return cur.rowcount > 0


def delete_issues_for_video(fingerprint: str) -> int:
    with connection() as conn:
        cur = conn.execute("DELETE FROM issues WHERE fingerprint=?", (fingerprint,))
        return cur.rowcount
