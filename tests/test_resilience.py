"""缓存失效与存量污染自愈测试（P1/P2 回归）。"""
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

from src.core import config, db, evidence, media
from src import server


class TestResilience(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="framemark_resilience_"))
        cls.data_dir = cls.tmp / "data"
        cls.cache_dir = cls.data_dir / "cache"
        cls.ev_dir = cls.data_dir / "evidence"
        cls.upload_dir = cls.data_dir / "uploads"
        for d in (cls.cache_dir, cls.ev_dir, cls.upload_dir):
            d.mkdir(parents=True)
        cls._orig = {
            "db.DB_PATH": db.DB_PATH,
            "config.CACHE_DIR": config.CACHE_DIR,
            "config.DATA_DIR": config.DATA_DIR,
            "config.UPLOAD_DIR": config.UPLOAD_DIR,
            "config.EVIDENCE_DIR": config.EVIDENCE_DIR,
            "media.CACHE_DIR": media.CACHE_DIR,
            "evidence.EVIDENCE_DIR": evidence.EVIDENCE_DIR,
            "server.CACHE_DIR": server.CACHE_DIR,
            "server.DATA_DIR": server.DATA_DIR,
            "server.UPLOAD_DIR": server.UPLOAD_DIR,
            "server.EVIDENCE_DIR": server.EVIDENCE_DIR,
        }
        db.DB_PATH = cls.tmp / "review.db"
        config.CACHE_DIR = media.CACHE_DIR = server.CACHE_DIR = cls.cache_dir
        config.DATA_DIR = server.DATA_DIR = cls.data_dir
        config.UPLOAD_DIR = server.UPLOAD_DIR = cls.upload_dir
        config.EVIDENCE_DIR = evidence.EVIDENCE_DIR = server.EVIDENCE_DIR = cls.ev_dir
        db.init_db()

        cls.video = cls.tmp / "EP001.mp4"
        subprocess.run(
            [config.get_ffmpeg(), "-v", "error", "-f", "lavfi",
             "-i", "color=c=blue:s=64x64:r=25:d=0.4", "-c:v", "libx264",
             "-preset", "ultrafast", "-y", str(cls.video)],
            check=True,
        )
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.port = cls.srv.server_address[1]
        cls.origin = f"http://127.0.0.1:{cls.port}"
        cls.headers = {
            "Origin": cls.origin,
            "X-CSRF-Token": server._CSRF_TOKEN,
            "X-Local-Confirm": "1",
            "Content-Type": "application/json",
        }
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        for key, val in cls._orig.items():
            mod_name, attr = key.split(".")
            mod = {
                "db": db, "config": config, "media": media,
                "evidence": evidence, "server": server,
            }[mod_name]
            setattr(mod, attr, val)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        c.request(method, path, body=body, headers=headers or self.headers)
        r = c.getresponse()
        raw = r.read()
        status = r.status
        c.close()
        return status, json.loads(raw.decode("utf-8")) if raw else {}

    def test_01_stale_cache_self_heal_and_evidence_repair(self):
        status, data = self.req("POST", "/api/videos/import",
                                json.dumps({"path": str(self.video)}).encode("utf-8"))
        self.assertEqual(status, 200, data)
        fp = data["video"]["fingerprint"]
        cache = db.frame_index_path(db.get_video(fp))
        self.assertTrue(cache.is_file())

        status, created = self.req("POST", "/api/issues", json.dumps({
            "fingerprint": fp, "frame_no": 2, "norm_x": 0.5, "norm_y": 0.5,
            "category": "穿帮-道具", "description": "resilience test",
        }).encode("utf-8"))
        self.assertEqual(status, 201, created)
        iid = created["issue"]["issue_id"]
        server._worker.wait(timeout=60)
        issue = db.get_issue(iid)
        self.assertTrue((self.data_dir / issue["img_main"]).is_file())
        self.assertTrue((self.data_dir / issue["img_triptych"]).is_file())

        # 模拟缓存与证据同时丢失（index_ready 仍为 1 的存量污染）
        cache.unlink()
        for key in ("img_main", "img_prev", "img_next", "img_triptych"):
            (self.data_dir / issue[key]).unlink()

        status, vs = self.req("GET", "/api/videos")
        self.assertEqual(status, 200)
        v = next(x for x in vs["videos"] if x["fingerprint"] == fp)
        self.assertEqual(v["index_ready"], 0)
        self.assertFalse(v["source_missing"])

        status, err = self.req("GET", f"/api/videos/{fp}/frames", headers={"Origin": self.origin})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"], "index_not_ready")
        self.assertTrue(err["stale_cache"])
        self.assertEqual(db.reconcile_storage()["index_reset"], 1)

        status, err = self.req("POST", "/api/issues", json.dumps({
            "fingerprint": fp, "frame_no": 2, "norm_x": 0.5, "norm_y": 0.5,
            "category": "穿帮-道具", "description": "should not be 500",
        }).encode("utf-8"))
        self.assertEqual(status, 409, err)
        self.assertEqual(err["error"], "index_not_ready")

        status, rebuilt = self.req("POST", "/api/videos/ensure-index", json.dumps({"fingerprint": fp}).encode("utf-8"))
        self.assertEqual(status, 200, rebuilt)
        self.assertTrue(rebuilt["built"])
        self.assertEqual(self.req("GET", f"/api/videos/{fp}/frames", headers={"Origin": self.origin})[0], 200)

        self.assertEqual(server._repair_issues_evidence(fp), 1)
        server._worker.wait(timeout=60)
        issue = db.get_issue(iid)
        for key in ("img_main", "img_prev", "img_next", "img_triptych"):
            self.assertTrue((self.data_dir / issue[key]).is_file(), key)

        # 源视频被外部删除后，明确标记而不报 500
        self.video.unlink()
        status, vs = self.req("GET", "/api/videos")
        v = next(x for x in vs["videos"] if x["fingerprint"] == fp)
        self.assertTrue(v["source_missing"])
        self.assertEqual(v["index_ready"], 0)
        status, err = self.req("GET", f"/api/videos/{fp}/frames", headers={"Origin": self.origin})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"], "source_missing")
        self.assertEqual(self.req("POST", "/api/videos/ensure-index",
                                  json.dumps({"fingerprint": fp}).encode("utf-8"))[0], 404)


if __name__ == "__main__":
    unittest.main()
