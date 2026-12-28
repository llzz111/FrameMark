"""多集批量登记与按需建索引端到端测试（70 集规模，全部在临时目录内运行）。"""
from __future__ import annotations

import http.client
import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from src.core import config, db, media
from src import server


class TestBatchScan(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="framemark_batch_"))
        cls.videos_dir = cls.tmp / "episodes"
        cls.videos_dir.mkdir()
        cls.cache_dir = cls.tmp / "cache"
        cls.cache_dir.mkdir()
        cls.data_dir = cls.tmp / "data"
        cls.data_dir.mkdir()
        cls.upload_dir = cls.tmp / "uploads"
        cls.upload_dir.mkdir()
        cls._orig = {
            "db.DB_PATH": db.DB_PATH,
            "config.CACHE_DIR": config.CACHE_DIR,
            "config.DATA_DIR": config.DATA_DIR,
            "config.UPLOAD_DIR": config.UPLOAD_DIR,
            "media.CACHE_DIR": media.CACHE_DIR,
            "server.CACHE_DIR": server.CACHE_DIR,
            "server.DATA_DIR": server.DATA_DIR,
            "server.UPLOAD_DIR": server.UPLOAD_DIR,
        }
        db.DB_PATH = cls.tmp / "review.db"
        config.CACHE_DIR = media.CACHE_DIR = server.CACHE_DIR = cls.cache_dir
        config.DATA_DIR = server.DATA_DIR = cls.data_dir
        config.UPLOAD_DIR = server.UPLOAD_DIR = cls.upload_dir
        db.init_db()

        # 生成一个极小合法视频模板并复制为 70 集（文件名不同 → 指纹不同）
        tpl = cls.tmp / "_tpl.mp4"
        subprocess.run(
            [config.get_ffmpeg(), "-v", "error", "-f", "lavfi",
             "-i", "color=c=black:s=64x64:r=25:d=0.2", "-c:v", "libx264",
             "-preset", "ultrafast", "-y", str(tpl)],
            check=True,
        )
        for i in range(1, 71):
            shutil.copyfile(tpl, cls.videos_dir / f"EP{i:03d}.mp4")
        tpl.unlink()

        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.port = cls.srv.server_address[1]
        cls.origin = f"http://127.0.0.1:{cls.port}"
        cls.headers = {
            "Origin": cls.origin,
            "X-CSRF-Token": server._CSRF_TOKEN,
            "X-Local-Confirm": "1",
            "Content-Type": "application/json",
        }
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        for key, val in cls._orig.items():
            mod_name, attr = key.split(".")
            mod = {"db": db, "config": config, "media": media, "server": server}[mod_name]
            setattr(mod, attr, val)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def req(self, method, path, headers=None, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        data = r.read()
        status = r.status
        c.close()
        return status, json.loads(data.decode("utf-8")) if data else {}

    def test_01_guard_and_validation(self):
        payload = json.dumps({"paths": [str(self.videos_dir)]}).encode("utf-8")
        self.assertEqual(self.req("POST", "/api/videos/scan-dir",
                                  {"Origin": "https://evil.example", "X-CSRF-Token": server._CSRF_TOKEN,
                                   "X-Local-Confirm": "1", "Content-Type": "application/json"}, payload)[0], 403)
        no_token = dict(self.headers)
        no_token.pop("X-CSRF-Token")
        self.assertEqual(self.req("POST", "/api/videos/scan-dir", no_token, payload)[0], 403)
        no_confirm = dict(self.headers)
        no_confirm.pop("X-Local-Confirm")
        self.assertEqual(self.req("POST", "/api/videos/scan-dir", no_confirm, payload)[0], 403)
        self.assertEqual(self.req("POST", "/api/videos/scan-dir", self.headers,
                                  json.dumps({"paths": []}).encode("utf-8"))[0], 400)

    def test_02_scan_70_episodes_zero_copy(self):
        status, data = self.req("POST", "/api/videos/scan-dir", self.headers,
                                json.dumps({"paths": [str(self.videos_dir)]}).encode("utf-8"))
        self.assertEqual(status, 200, data)
        self.assertEqual(data["registered"], 70, data)
        self.assertEqual(data["skipped"], 0)
        self.assertEqual(data["failed"], [], data["failed"])
        vs = data["videos"]
        self.assertEqual(len(vs), 70)
        names = [v["display_name"] for v in vs]
        self.assertEqual(names, [f"EP{i:03d}.mp4" for i in range(1, 71)])
        self.assertTrue(all(v["index_ready"] == 0 for v in vs))
        # 零复制：原文件均在扫描目录内，uploads 为空
        self.assertTrue(all(not Path(v["path"]).resolve().is_relative_to(self.upload_dir.resolve()) for v in vs))
        self.assertEqual(list(self.upload_dir.iterdir()), [])
        self.assertEqual(list(self.cache_dir.glob("*.index.json")), [])

    def test_03_repeat_scan_idempotent(self):
        status, data = self.req("POST", "/api/videos/scan-dir", self.headers,
                                json.dumps({"paths": [str(self.videos_dir)]}).encode("utf-8"))
        self.assertEqual(status, 200)
        self.assertEqual(data["registered"], 70)
        self.assertEqual(data["skipped"], 70)
        self.assertEqual(len(data["videos"]), 70)

    def test_04_lazy_index_only_on_demand(self):
        vs = db.list_videos()
        target = vs[0]
        status, data = self.req("GET", f"/api/videos/{target['fingerprint']}/frames", {"Origin": self.origin})
        self.assertEqual(status, 409, data)
        status, data = self.req("POST", "/api/videos/ensure-index", self.headers,
                                json.dumps({"fingerprint": target["fingerprint"]}).encode("utf-8"))
        self.assertEqual(status, 200, data)
        self.assertTrue(data["built"])
        self.assertEqual(data["index"]["frame_count"], 5)
        self.assertEqual(db.get_video(target["fingerprint"])["index_ready"], 1)
        status, frames = self.req("GET", f"/api/videos/{target['fingerprint']}/frames", {"Origin": self.origin})
        self.assertEqual(status, 200)
        self.assertEqual(frames["frame_count"], 5)
        # 其余 69 集仍未建索引
        self.assertEqual(sum(1 for v in db.list_videos() if v["index_ready"] == 0), 69)
        # 再次请求同一集直接命中缓存
        status, data = self.req("POST", "/api/videos/ensure-index", self.headers,
                                json.dumps({"fingerprint": target["fingerprint"]}).encode("utf-8"))
        self.assertEqual(status, 200)
        self.assertFalse(data["built"])

    def test_05_per_episode_numbering_isolated(self):
        vs = db.list_videos()
        body = {"fingerprint": vs[1]["fingerprint"], "frame_no": 2, "pts_ms": 80.0,
                "timecode": "00:00:00:02", "norm_x": 0.5, "norm_y": 0.5,
                "category": "穿帮-道具", "description": "test"}
        status, data = self.req("POST", "/api/issues", self.headers, json.dumps(body).encode("utf-8"))
        self.assertEqual(status, 409, data)  # 未建索引禁止打点
        for v in (vs[0], vs[1]):
            s, _ = self.req("POST", "/api/videos/ensure-index", self.headers,
                            json.dumps({"fingerprint": v["fingerprint"]}).encode("utf-8"))
            self.assertEqual(s, 200)
            body["fingerprint"] = v["fingerprint"]
            status, data = self.req("POST", "/api/issues", self.headers, json.dumps(body).encode("utf-8"))
            self.assertIn(status, (200, 201), data)
            self.assertEqual(data["issue"]["issue_label"], "P001")
        self.assertEqual(len(db.list_issues()), 2)


if __name__ == "__main__":
    unittest.main()
