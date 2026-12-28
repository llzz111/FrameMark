"""原生文件夹选择接口的安全边界与返回契约测试（不触发真实系统弹窗）。"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from src.core import folder_picker
from src.server import Handler, _CSRF_TOKEN


class FolderPickerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.srv.server_address[1]
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()
        cls.origin = f"http://127.0.0.1:{cls.port}"
        cls.headers = {
            "Origin": cls.origin,
            "X-CSRF-Token": _CSRF_TOKEN,
            "X-Local-Confirm": "1",
        }

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def req(self, method, path, headers=None, body=None):
        import http.client

        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, json.loads(data.decode("utf-8")) if data else {}

    def test_01_normalize_path(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "第1季"
            p.mkdir()
            self.assertEqual(folder_picker.normalize_path('  "' + str(p) + '"  '), str(p.resolve()))
            with self.assertRaises(ValueError):
                folder_picker.normalize_path("   ")

    def test_02_guard_rejects_cross_origin_and_missing_token(self):
        s, _ = self.req("POST", "/api/fs/pick-dir", {"Origin": "https://evil.example"})
        self.assertEqual(s, 403)
        s, _ = self.req("POST", "/api/fs/pick-dir", {"Origin": self.origin})
        self.assertEqual(s, 403)
        s, _ = self.req("POST", "/api/fs/pick-dir", {"Origin": self.origin, "X-CSRF-Token": _CSRF_TOKEN})
        self.assertEqual(s, 403)

    def test_03_pick_dir_returns_path_and_cancel(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(folder_picker, "pick_folder", return_value=str(Path(td).resolve())) as m:
                s, data = self.req("POST", "/api/fs/pick-dir", self.headers)
                self.assertEqual(s, 200, data)
                self.assertEqual(data["path"], str(Path(td).resolve()))
                self.assertFalse(data["cancelled"])
                self.assertTrue(m.called)
                self.assertIn("initial_dir", m.call_args.kwargs)
        with mock.patch.object(folder_picker, "pick_folder", return_value=None):
            s, data = self.req("POST", "/api/fs/pick-dir", self.headers)
            self.assertEqual(s, 200, data)
            self.assertIsNone(data["path"])
            self.assertTrue(data["cancelled"])

    def test_05_win32_signatures(self):
        if sys.platform != "win32":
            self.skipTest("Windows only")
        import ctypes

        folder_picker._declare_signatures(
            ctypes.windll.ole32, ctypes.windll.shell32, ctypes.windll.user32
        )
        self.assertGreater(ctypes.sizeof(folder_picker.BROWSEINFOW), 0)
        self.assertTrue(callable(folder_picker.BROWSE_CALLBACK))
        # 冻结 EXE 中曾因 LPWSTR 字段直接赋 c_wchar_Array 而报错，此处覆盖真实构造路径
        display = ctypes.create_unicode_buffer(260)
        out = ctypes.create_unicode_buffer(32768)
        info = folder_picker.BROWSEINFOW()
        info.pszDisplayName = ctypes.addressof(display)
        info.lpszTitle = "选择文件夹"
        self.assertEqual(info.pszDisplayName, ctypes.addressof(display))
        self.assertEqual(ctypes.windll.shell32.SHGetPathFromIDListW.argtypes,
                         [ctypes.c_void_p, ctypes.c_void_p])
        init_ptr = ctypes.cast(ctypes.c_wchar_p("C:\\"), ctypes.c_void_p).value
        self.assertIsInstance(init_ptr, int)

    def test_06_pick_on_sta_construction_without_dialog(self):
        """不打真实弹窗，验证旧版降级路径的 ctypes 构造（含初始目录指针转换）无类型错误。"""
        if sys.platform != "win32":
            self.skipTest("Windows only")
        import ctypes

        class _FakeBrowse:
            argtypes = None
            restype = None

            def __call__(self, _info):
                return None

        shell32 = ctypes.windll.shell32
        orig = shell32.SHBrowseForFolderW
        try:
            shell32.SHBrowseForFolderW = _FakeBrowse()
            with tempfile.TemporaryDirectory() as td:
                with mock.patch.object(folder_picker, "_pick_modern_on_sta",
                                       side_effect=RuntimeError("无法创建新版文件夹选择对话框：0x800401F0")):
                    self.assertIsNone(folder_picker._pick_on_sta(td))
        finally:
            shell32.SHBrowseForFolderW = orig

    def test_07_modern_com_contract(self):
        """验证新版 IFileDialog 的 GUID、vtable 索引与 COM 调用契约（不打弹窗）。"""
        if sys.platform != "win32":
            self.skipTest("Windows only")
        import ctypes

        clsid = folder_picker.GUID.from_text(folder_picker.CLSID_FILE_OPEN_DIALOG)
        iid = folder_picker.GUID.from_text(folder_picker.IID_I_FILE_DIALOG)
        self.assertEqual(clsid.Data1, 0xDC1C5A9C)
        self.assertEqual(iid.Data1, 0x42F85136)
        self.assertEqual(folder_picker.FOS_PICKFOLDERS, 0x20)
        self.assertEqual(folder_picker.SIGDN_FILESYSPATH, 0x80058000)
        self.assertEqual(folder_picker.VTBL_IFILEDIALOG_SHOW, 3)
        self.assertEqual(folder_picker.VTBL_IFILEDIALOG_SET_OPTIONS, 9)
        self.assertEqual(folder_picker.VTBL_IFILEDIALOG_GET_RESULT, 20)
        self.assertEqual(folder_picker.VTBL_ISHELLITEM_GET_DISPLAY_NAME, 5)

        # 用假 vtable 验证 _vcall 能正确解引用并透传 this 指针
        proto = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_long)
        seen = []

        @proto
        def _fake_method(this, value):
            seen.append((this, value))
            return 0

        vtable = (ctypes.c_void_p * 32)()
        vtable[9] = ctypes.cast(_fake_method, ctypes.c_void_p).value
        holder = (ctypes.c_void_p * 2)(ctypes.cast(vtable, ctypes.c_void_p), 0)
        obj = ctypes.c_void_p(ctypes.addressof(holder))
        hr = folder_picker._vcall(obj, 9, ctypes.c_long, [ctypes.c_long], 42)
        self.assertEqual(hr, 0)
        self.assertEqual(seen, [(ctypes.addressof(holder), 42)])

        # 新版优先，创建失败时降级旧版
        with mock.patch.object(folder_picker, "_pick_modern_on_sta", return_value="D:\\剧集") as m, \
             mock.patch.object(folder_picker, "_pick_legacy_on_sta", return_value=None) as legacy:
            self.assertEqual(folder_picker._pick_on_sta(None), "D:\\剧集")
            self.assertTrue(m.called)
            self.assertFalse(legacy.called)
        with mock.patch.object(folder_picker, "_pick_modern_on_sta",
                               side_effect=RuntimeError("无法创建新版文件夹选择对话框：0x800401F0")), \
             mock.patch.object(folder_picker, "_pick_legacy_on_sta", return_value="D:\\旧版") as legacy:
            self.assertEqual(folder_picker._pick_on_sta(None), "D:\\旧版")
            self.assertTrue(legacy.called)

    def test_04_pick_dir_error_mapping(self):
        with mock.patch.object(folder_picker, "pick_folder", side_effect=RuntimeError("窗口已打开")):
            s, data = self.req("POST", "/api/fs/pick-dir", self.headers)
            self.assertEqual(s, 409, data)
            self.assertIn("窗口已打开", data["error"])
        with mock.patch.object(folder_picker, "pick_folder", side_effect=TimeoutError("选择超时")):
            s, data = self.req("POST", "/api/fs/pick-dir", self.headers)
            self.assertEqual(s, 504, data)
            self.assertIn("选择超时", data["error"])


if __name__ == "__main__":
    unittest.main()
