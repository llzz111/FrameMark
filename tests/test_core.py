"""单元与集成测试：AC-01 / AC-04 / AC-05 / AC-06 / AC-07 / AC-08。"""
from __future__ import annotations

import hashlib
import json
import random
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from PIL import Image as PILImage

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core import db, evidence, exporter, media
from src.core.config import CACHE_DIR, EVIDENCE_DIR, get_ffmpeg
from src.core.timecode import (
    frame_to_timecode,
    nearest_frame,
    parse_showinfo,
    timecode_to_frame,
)

ROOT = Path(__file__).resolve().parents[1]
# 测试夹具动态生成到系统临时目录，不随源码分发
SAMPLE = Path(tempfile.gettempdir()) / "framemark_test_fixtures" / "demo_sh003_v001.mp4"


def make_sample_video() -> Path:
    """生成带帧序号变化与运动元素的 25fps 测试视频。"""
    if SAMPLE.is_file():
        return SAMPLE
    SAMPLE.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        get_ffmpeg(), "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25:duration=2",
        "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast",
        "-y", str(SAMPLE),
    ]
    subprocess.run(cmd, check=True)
    return SAMPLE


class TestTimecode(unittest.TestCase):
    def test_roundtrip_cfr(self):
        """AC-01：25/30fps 各 100 个随机帧往返一致。"""
        for fps in (25, 30):
            for n in random.sample(range(0, 3600), 100):
                tc = frame_to_timecode(n, fps)
                self.assertEqual(timecode_to_frame(tc, fps), n, f"fps={fps} n={n} tc={tc}")

    def test_known_values(self):
        self.assertEqual(frame_to_timecode(0, 25), "00:00:00:00")
        self.assertEqual(frame_to_timecode(60, 25), "00:00:02:10")
        self.assertEqual(frame_to_timecode(75, 30), "00:00:02:15")

    def test_nearest_frame(self):
        pts = [0.0, 40.0, 80.0, 120.0]
        self.assertEqual(nearest_frame(0, pts), 0)
        self.assertEqual(nearest_frame(41, pts), 1)
        self.assertEqual(nearest_frame(115, pts), 3)


class TestEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        db.init_db()
        cls.video_path = make_sample_video()
        cls.fp = media.fingerprint_of(cls.video_path)
        cls.index = media.build_index(cls.video_path, cls.fp, force=True)
        cls.index["index_path"] = str(CACHE_DIR / f"{cls.fp}.index.json")
        cls.video = db.upsert_video(cls.fp, cls.video_path, cls.video_path, cls.index)
        db.delete_issues_for_video(cls.fp)

    def test_01_index(self):
        self.assertEqual(self.index["frame_count"], 50)
        self.assertEqual(self.index["fps"], 25.0)
        self.assertEqual(self.index["width"], 640)
        self.assertEqual(self.index["height"], 360)
        self.assertAlmostEqual(self.index["pts_ms"][10], 400.0, places=2)

    def test_02_extract_frame_exact(self):
        """AC-04：按帧号抽取结果与逐帧全解码同帧号像素一致。"""
        a = EVIDENCE_DIR / "test_select.jpg"
        b = EVIDENCE_DIR / "test_full.jpg"
        media.extract_frame(self.video_path, 10, a)
        subprocess.run(
            [
                get_ffmpeg(), "-hide_banner", "-loglevel", "error",
                "-i", str(self.video_path), "-vf", "select=eq(n\\,10)",
                "-fps_mode", "passthrough", "-frames:v", "1",
                "-q:v", "2", "-y", str(b),
            ],
            check=True,
        )
        h = lambda p: hashlib.md5(p.read_bytes()).hexdigest()
        self.assertEqual(h(a), h(b))
        c = EVIDENCE_DIR / "test_frame11.jpg"
        media.extract_frame(self.video_path, 11, c)
        self.assertNotEqual(h(a), h(c))

    def test_03_issue_evidence_export(self):
        """AC-05/06/07/08：创建 3 条问题 → 取证 → 导出返修包。"""
        for fp_no, cat, desc in [
            (5, "穿帮-道具", "人物手中的扇子突然消失"),
            (20, "穿帮-服装", "衣领颜色由白变黑"),
            (45, "字幕", "字幕出现错别字"),
        ]:
            pts = self.index["pts_ms"][fp_no]
            issue = db.add_issue({
                "fingerprint": self.fp,
                "frame_no": fp_no,
                "pts_ms": pts,
                "timecode": frame_to_timecode(fp_no, self.index["fps"]),
                "norm_x": 0.5,
                "norm_y": 0.5,
                "category": cat,
                "description": desc,
            })
            evidence.collect_evidence(issue, self.video, self.index)
            ev = db.get_issue(issue["issue_id"])
            for key in ("img_main", "img_prev", "img_next", "img_triptych"):
                self.assertTrue(ev[key], f"missing {key}")
                self.assertTrue((ROOT / "data" / ev[key]).is_file())

        issues = db.list_issues(self.fp)
        self.assertEqual(len(issues), 3)
        result = exporter.export_package(self.video, issues)
        zip_path = Path(result["zip"])
        self.assertTrue(zip_path.is_file())
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
        for expected in ("穿帮返修清单.xlsx", "穿帮返修清单.html", "标记_Premiere.xml", "标记_CMX3600.edl", "issues.json"):
            self.assertIn(expected, names)
        self.assertIn("images/P001_main.jpg", names)
        self.assertIn("images/P001_triptych.jpg", names)
        xml = Path(result["xml"]).read_text(encoding="utf-8")
        self.assertIn("<start>5</start>", xml)
        self.assertIn("P001", xml)
        edl = Path(result["edl"]).read_text(encoding="utf-8")
        self.assertIn("00:00:00:05", edl)
        html_doc = Path(result["html"]).read_text(encoding="utf-8")
        self.assertEqual(html_doc.count('class="figure"'), 3)
        self.assertNotIn('class="figure wide"', html_doc)
        self.assertNotIn("前后帧对比", html_doc)


class TestRangeMarking(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        db.init_db()
        cls.video_path = make_sample_video()
        cls.fp = media.fingerprint_of(cls.video_path)
        cls.index = media.build_index(cls.video_path, cls.fp, force=True)
        cls.index["index_path"] = str(CACHE_DIR / f"{cls.fp}.index.json")
        cls.video = db.upsert_video(cls.fp, cls.video_path, cls.video_path, cls.index)
        db.delete_issues_for_video(cls.fp)

    def test_01_range_fields_and_evidence(self):
        """区间标记：单帧扩展为起止一条，生成区间证据条。"""
        with db.connection() as conn:
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(issues)").fetchall()}
        for c in ("end_frame_no", "end_pts_ms", "end_timecode"):
            self.assertIn(c, cols)

        issue = db.add_issue({
            "fingerprint": self.fp,
            "frame_no": 5,
            "pts_ms": self.index["pts_ms"][5],
            "timecode": frame_to_timecode(5, self.index["fps"]),
            "shot_no": "",
            "norm_x": 0.5,
            "norm_y": 0.5,
            "category": "穿帮-服装",
            "description": "1–3 秒人物服装错误",
        })
        self.assertFalse(issue["is_range"])
        evidence.collect_evidence(issue, self.video, self.index)
        single = db.get_issue(issue["issue_id"])
        self.assertIn("triptych", single["img_triptych"])

        updated = db.update_issue(issue["issue_id"], {
            "end_frame_no": 45,
            "end_pts_ms": self.index["pts_ms"][45],
            "end_timecode": frame_to_timecode(45, self.index["fps"]),
        })
        self.assertTrue(updated["is_range"])
        self.assertEqual(updated["duration_frames"], 41)
        self.assertEqual(updated["end_timecode"], "00:00:01:20")
        db.clear_evidence(issue["issue_id"])
        self.assertIsNone(db.get_issue(issue["issue_id"])["img_main"])
        samples_before = set((EVIDENCE_DIR / self.fp).glob("P001_s*.jpg"))
        evidence.collect_evidence(db.get_issue(issue["issue_id"]), self.video, self.index)
        ranged = db.get_issue(issue["issue_id"])
        self.assertTrue((ROOT / "data" / ranged["img_triptych"]).is_file())
        with PILImage.open(ROOT / "data" / ranged["img_triptych"]) as im:
            # 1.6s 区间按分级规则只出起止两帧，不生成中间抽样帧
            self.assertGreaterEqual(im.width, 2 * 600)
            self.assertLess(im.width, 3 * 600)
        self.assertEqual(set((EVIDENCE_DIR / self.fp).glob("P001_s*.jpg")), samples_before)

        result = exporter.export_package(self.video, [ranged])
        import openpyxl
        wb = openpyxl.load_workbook(result["xlsx"])
        ws = wb.active
        self.assertEqual(ws.cell(1, 4).value, "结束帧号")
        self.assertEqual(ws.cell(1, 5).value, "结束时间码")
        self.assertEqual(ws.cell(1, 6).value, "持续时长")
        self.assertEqual(ws.cell(2, 4).value, 45)
        self.assertEqual(ws.cell(2, 5).value, "00:00:01:20")
        self.assertEqual([c.value for c in ws[1]].count("镜号"), 0)
        self.assertEqual(ws.cell(1, 7).value, "问题类型")
        self.assertIn("【区间】", ws.cell(2, 8).value)
        html_doc = Path(result["html"]).read_text(encoding="utf-8")
        self.assertNotIn("镜号", html_doc)
        self.assertIn("区间", html_doc)
        self.assertIn("00:00:01:20", html_doc)
        self.assertIn('src="data:image/jpeg;base64,', html_doc)
        self.assertNotIn('src="images/', html_doc)
        self.assertIn("返修说明", html_doc)
        self.assertIn("<style>", html_doc)
        self.assertIn('id="lightbox"', html_doc)
        self.assertIn('class="index-list"', html_doc)
        self.assertIn('class="issue ranged"', html_doc)
        self.assertIn('class="status pending"', html_doc)
        self.assertIn("00:00:01:20", html_doc)
        self.assertNotIn("下载修改反馈", html_doc)
        self.assertNotIn("坐标：", html_doc)
        self.assertNotIn("白点", html_doc)
        self.assertIn("未叠加任何标注", html_doc)
        self.assertNotIn('href="http', html_doc)
        self.assertEqual(html_doc.count('class="figure"'), 1)
        self.assertEqual(html_doc.count('class="figure wide"'), 1)
        standalone = exporter.export_html_only(self.video, [ranged])
        self.assertTrue(standalone.is_file())
        solo_doc = standalone.read_text(encoding="utf-8")
        self.assertIn('src="data:image/jpeg;base64,', solo_doc)
        self.assertNotIn('src="images/', solo_doc)
        self.assertIn("返修说明", solo_doc)
        self.assertIn('class="figure wide"', solo_doc)
        self.assertEqual(solo_doc.count('class="figure"'), 1)
        xml_doc = Path(result["xml"]).read_text(encoding="utf-8")
        self.assertIn("<start>5</start>", xml_doc)
        self.assertIn("区间 00:00:00:05 → 00:00:01:20", xml_doc)
        edl_doc = Path(result["edl"]).read_text(encoding="utf-8")
        self.assertIn("区间 00:00:00:05 → 00:00:01:20", edl_doc)
        with zipfile.ZipFile(result["zip"]) as zf:
            names = zf.namelist()
        self.assertIn("images/P001_triptych.jpg", names)

        # 转回单帧
        single_again = db.update_issue(issue["issue_id"], {"end_frame_no": None, "end_pts_ms": None, "end_timecode": None})
        self.assertFalse(single_again["is_range"])


class TestRangeEvidenceTiers(unittest.TestCase):
    """区间证据条分级抽样：≤1s / ≤3s / ≤10s / >10s 四档。"""

    def test_tiers(self):
        plan = evidence.plan_range_samples
        frames, tags = plan(frame_no=5, end_no=30, fps=25, prev_no=4)   # 1.0s
        self.assertEqual(frames, [4, 5, 30])
        self.assertEqual(tags, ["前帧", "问题帧", "终点"])

        frames, tags = plan(frame_no=5, end_no=55, fps=25, prev_no=4)   # 2.0s
        self.assertEqual(frames, [5, 55])
        self.assertEqual(tags, ["起点", "终点"])

        frames, tags = plan(frame_no=5, end_no=80, fps=25, prev_no=4)   # 3.0s
        self.assertEqual(frames, [5, 80])
        self.assertEqual(tags, ["起点", "终点"])

        frames, tags = plan(frame_no=5, end_no=105, fps=25, prev_no=4)  # 4.0s
        self.assertEqual(frames, [5, 55, 105])
        self.assertEqual(tags, ["起点", "中点", "终点"])

        frames, tags = plan(frame_no=5, end_no=255, fps=25, prev_no=4)  # 10.0s
        self.assertEqual(frames, [5, 130, 255])
        self.assertEqual(tags, ["起点", "中点", "终点"])

        frames, tags = plan(frame_no=5, end_no=305, fps=25, prev_no=4)  # 12.0s
        self.assertEqual(frames, [5, 80, 155, 230, 305])
        self.assertEqual(tags, ["起点", "区间", "区间", "区间", "终点"])


class TestOriginalName(unittest.TestCase):
    """原始本地文件名展示与历史数据回填。"""

    def test_display_name_and_backfill(self):
        import tempfile
        from unittest.mock import patch

        from src.core import config

        with tempfile.TemporaryDirectory() as tmp:
            fake_db = Path(tmp) / "t.db"
            fake_uploads = Path(tmp) / "uploads"
            fake_uploads.mkdir()
            with patch.object(db, "DB_PATH", fake_db), patch.object(config, "UPLOAD_DIR", fake_uploads):
                db.init_db()
                with db.connection() as conn:
                    conn.execute(
                        "INSERT INTO videos (fingerprint, filename, path, playable_path, size_bytes, "
                        "codec, fps, fps_num, fps_den, width, height, duration_ms, frame_count, "
                        "index_path, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            "a" * 20, "aaaaaaaaaa_EP001.mp4",
                            str(fake_uploads / "aaaaaaaaaa_EP001.mp4"),
                            str(fake_uploads / "aaaaaaaaaa_EP001.mp4"),
                            100, "h264", 25.0, 25, 1, 640, 360, 2000, 50, "", "",
                        ),
                    )
                self.assertEqual(db.backfill_original_names(), 1)
                v = db.get_video("a" * 20)
                self.assertEqual(v["filename"], "aaaaaaaaaa_EP001.mp4")
                self.assertEqual(v["original_name"], "EP001.mp4")
                self.assertEqual(v["display_name"], "EP001.mp4")

                # upsert 写入原始名，且同指纹复用时不覆盖已有原始名
                sample = make_sample_video()
                idx = {"fps": 25.0, "fps_num": 25, "fps_den": 1, "width": 640,
                       "height": 360, "duration_ms": 2000, "frame_count": 50, "codec": "h264"}
                v2 = db.upsert_video("b" * 20, sample, sample, idx, original_name="EP002.mp4")
                self.assertEqual(v2["display_name"], "EP002.mp4")
                v2b = db.upsert_video("b" * 20, sample, sample, idx)
                self.assertEqual(v2b["display_name"], "EP002.mp4")


class TestVoiceAsr(unittest.TestCase):
    """本机离线语音识别：文本规范化、状态探测与输入边界。"""

    def test_normalize_text(self):
        from src.core import asr

        self.assertEqual(
            asr.normalize_text("第三集两分十五秒，女主左袖口屋子前后不一致，字幕错字。"),
            "第3集2分15秒，女主左袖口污渍前后不一致，字幕错别字",
        )
        self.assertEqual(asr.normalize_text("三秒后道具位置不连续"), "3秒后道具位置不连续")
        self.assertEqual(len(asr.normalize_text("测" * 300)), 200)

    def test_status_missing_model(self):
        import tempfile
        from unittest.mock import patch

        from src.core import asr, config

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(config, "get_asr_model_dir", return_value=Path(tmp) / "missing"):
                st = asr.status()
            self.assertFalse(st["available"])
            self.assertEqual(st["state"], "error")
            self.assertIn("model.bin", st["reason"])

    def test_audio_bounds(self):
        from src.core import asr

        with self.assertRaises(asr.AsrError) as ctx:
            asr._to_pcm16(b"")
        self.assertEqual(ctx.exception.code, 400)
        with self.assertRaises(asr.AsrError) as ctx:
            asr._to_pcm16(b"x" * (asr.MAX_AUDIO_BYTES + 1))
        self.assertEqual(ctx.exception.code, 413)


if __name__ == "__main__":
    unittest.main(verbosity=2)
