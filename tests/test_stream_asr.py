"""流式语音识别单元测试（不依赖真实麦克风）。"""
from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from core import stream_asr  # noqa: E402


class TestStreamAsr(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sample = ROOT / "tests" / "asr_sample.mp3"
        if not sample.is_file() or not (ROOT / "models" / "sherpa-onnx-streaming-zipformer-ctc-zh-int8-2025-06-30" / "model.int8.onnx").is_file():
            raise unittest.SkipTest("缺少流式模型或中文测试语音")
        import imageio_ffmpeg

        pcm = subprocess.run(
            [imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-i", str(sample),
             "-f", "s16le", "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1", "pipe:1"],
            stdout=subprocess.PIPE, check=True,
        ).stdout
        cls.chunks = [pcm[i:i + 10240] for i in range(0, len(pcm) - len(pcm) % 10240, 10240)]
        cls.tail = pcm[len(cls.chunks) * 10240:]

    def test_status(self):
        st = stream_asr.status()
        self.assertTrue(st["available"], st)
        self.assertEqual(st["engine"], "sherpa-onnx-zipformer2-ctc")

    def test_stable_prefix(self):
        self.assertEqual(stream_asr._stable_prefix("第三集", "第三集两分"), "第三集两分")
        self.assertEqual(stream_asr._stable_prefix("第三集两", "第三集两分"), "第三集两分")
        self.assertEqual(stream_asr._stable_prefix("第三集两分", "第三集两秒"), "第三集两")
        self.assertEqual(stream_asr._stable_prefix("第三集两分", "第"), "第三集两分")

    def test_streaming_incremental_and_final(self):
        s = stream_asr.start_session()["session_id"]
        seen = []
        for chunk in self.chunks:
            res = stream_asr.push_chunk(s, chunk)
            self.assertGreaterEqual(len(res["text"]), len(seen[-1]) if seen else 0)
            seen.append(res["text"])
        self.assertTrue(any("第三集" in t for t in seen), seen)
        final = stream_asr.finish_session(s, self.tail)
        self.assertIn("第3集", final["text"])
        self.assertIn("污渍", final["text"])
        self.assertIn("道具位置不连续", final["text"])
        with self.assertRaises(stream_asr.StreamAsrError):
            stream_asr.push_chunk(s, b"")

    def test_cancel_and_limits(self):
        s = stream_asr.start_session()["session_id"]
        stream_asr.cancel_session(s)
        with self.assertRaises(stream_asr.StreamAsrError) as ctx:
            stream_asr.push_chunk(s, b"\x00\x00")
        self.assertEqual(ctx.exception.code, 400)
        s2 = stream_asr.start_session()["session_id"]
        with self.assertRaises(stream_asr.StreamAsrError) as ctx:
            stream_asr.push_chunk(s2, b"\x00" * (stream_asr.MAX_CHUNK_BYTES + 2))
        self.assertEqual(ctx.exception.code, 413)
        stream_asr.cancel_session(s2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
