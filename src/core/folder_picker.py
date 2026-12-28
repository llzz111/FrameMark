"""Windows 原生文件夹选择对话框（仅返回路径，不复制文件）。

优先使用 Win10/11 新版「通用项对话框」IFileDialog + FOS_PICKFOLDERS：
可显示「快速访问」固定项（含 NAS/UNC 网络位置），也支持直接输入 UNC 路径；
在 COM 不可用时降级到旧版 SHBrowseForFolderW。

全部通过 ctypes 调用系统 DLL，无额外 Python 依赖；在独立 STA 线程中运行，
并用父窗口句柄保证弹窗显示在浏览器之前，避免被遮挡。
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
import uuid
from ctypes import wintypes
from pathlib import Path

# 新版 Common Item Dialog（IFileDialog vtable 索引）
CLSID_FILE_OPEN_DIALOG = "DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7"
IID_I_FILE_DIALOG = "42F85136-DB7E-439C-85F1-E4075D135FC8"
IID_ISHELL_ITEM = "43826D1E-E718-42EE-BC55-A1E261C37BFE"
CLSCTX_SERVER = 0x00000005  # INPROC_SERVER | LOCAL_SERVER
FOS_PICKFOLDERS = 0x00000020
FOS_FORCEFILESYSTEM = 0x00000040
FOS_PATHMUSTEXIST = 0x00000800
SIGDN_FILESYSPATH = 0x80058000
HRESULT_CANCELLED = 0x800704C7  # HRESULT_FROM_WIN32(ERROR_CANCELLED)

VTBL_IUNKNOWN_RELEASE = 2
VTBL_IFILEDIALOG_SHOW = 3
VTBL_IFILEDIALOG_SET_OPTIONS = 9
VTBL_IFILEDIALOG_SET_FOLDER = 12
VTBL_IFILEDIALOG_SET_TITLE = 17
VTBL_IFILEDIALOG_GET_RESULT = 20
VTBL_ISHELLITEM_GET_DISPLAY_NAME = 5

# 旧版 SHBrowseForFolderW 降级路径
BIF_RETURNONLYFSDIRS = 0x00000001
BIF_EDITBOX = 0x00000010
BIF_VALIDATE = 0x00000020
BIF_NEWDIALOGSTYLE = 0x00000040
COINIT_APARTMENTTHREADED = 0x00000002

BFFM_INITIALIZED = 1
BFFM_SETSELECTIONW = 0x00000466
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2

HRESULT = ctypes.c_long


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_text(cls, text: str) -> "GUID":
        u = uuid.UUID(text)
        return cls(u.fields[0], u.fields[1], u.fields[2], (ctypes.c_ubyte * 8)(*u.bytes_le[8:]))


class BROWSEINFOW(ctypes.Structure):
    _fields_ = [
        ("hwndOwner", wintypes.HWND),
        ("pidlRoot", ctypes.c_void_p),
        ("pszDisplayName", ctypes.c_void_p),  # 由调用方传入可写缓冲区地址
        ("lpszTitle", wintypes.LPCWSTR),
        ("ulFlags", wintypes.UINT),
        ("lpfn", ctypes.c_void_p),
        ("lParam", wintypes.LPARAM),
        ("iImage", ctypes.c_int),
    ]


BROWSE_CALLBACK = ctypes.WINFUNCTYPE(
    ctypes.c_int, wintypes.HWND, wintypes.UINT, wintypes.LPARAM, wintypes.LPARAM
)

_busy = threading.Event()
_PICK_TIMEOUT = 300
_DIALOG_TITLE = "选择剧集所在文件夹（仅登记路径，不复制视频）"


def normalize_path(raw: str) -> str:
    """把对话框返回的路径规范化为绝对路径字符串（支持 UNC 网络路径）。"""
    cleaned = str(raw or "").strip().strip('"')
    if not cleaned:
        raise ValueError("路径为空")
    return str(Path(cleaned).expanduser().resolve())


def _declare_signatures(ole32, shell32, user32) -> None:
    """显式声明 64 位安全签名，避免默认 c_int 截断 HWND / PIDL / COM 指针。"""
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole32.CoInitializeEx.restype = HRESULT
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree.restype = None
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(GUID), ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = HRESULT
    shell32.SHCreateItemFromParsingName.argtypes = [
        wintypes.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    shell32.SHCreateItemFromParsingName.restype = HRESULT
    shell32.SHBrowseForFolderW.argtypes = [ctypes.POINTER(BROWSEINFOW)]
    shell32.SHBrowseForFolderW.restype = ctypes.c_void_p
    shell32.SHGetPathFromIDListW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    shell32.SHGetPathFromIDListW.restype = wintypes.BOOL
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.SendMessageW.restype = ctypes.c_ssize_t  # LRESULT
    user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.EnumWindows.argtypes = [ctypes.c_void_p, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL


def _vcall(obj: ctypes.c_void_p, index: int, restype, argtypes, *args):
    """按 COM vtable 索引调用方法（首参隐式为 this 指针）。"""
    if not obj or not obj.value:
        raise RuntimeError("COM 对象为空")
    vtbl_ptr = ctypes.cast(obj, ctypes.POINTER(ctypes.c_void_p)).contents.value
    vtbl = ctypes.cast(vtbl_ptr, ctypes.POINTER(ctypes.c_void_p * 32)).contents
    addr = vtbl[index]
    if not addr:
        raise RuntimeError(f"COM vtable 槽位 {index} 为空")
    fn = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(addr)
    return fn(obj, *args)


def _com_release(obj: ctypes.c_void_p) -> None:
    if obj and obj.value:
        try:
            _vcall(obj, VTBL_IUNKNOWN_RELEASE, ctypes.c_ulong, [])
        except Exception:  # noqa: BLE001
            pass


def _hr_text(hr: int) -> str:
    return f"0x{hr & 0xFFFFFFFF:08X}"


def _init_com() -> bool:
    """在当前 STA 线程初始化 COM；返回是否由本次调用真正初始化（S_OK）。"""
    hr = ctypes.windll.ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED)
    if hr not in (0, 1):  # S_OK / S_FALSE
        raise RuntimeError(f"COM 初始化失败：{_hr_text(hr)}")
    return hr == 0


def _uninit_com(owned: bool) -> None:
    if owned:
        ctypes.windll.ole32.CoUninitialize()


def _bring_dialog_to_front(stop: threading.Event) -> None:
    """把本进程的新版对话框临时置顶，避免被最大化的浏览器遮挡。"""
    user32 = ctypes.windll.user32
    pid = ctypes.windll.kernel32.GetCurrentProcessId()
    enum_cb = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    for _ in range(100):  # 最多等待 5 秒
        if stop.is_set():
            return
        found: list = []

        def _scan(hwnd, _lparam):
            owner_pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner_pid))
            if owner_pid.value == pid and user32.IsWindowVisible(hwnd):
                cls = ctypes.create_unicode_buffer(64)
                user32.GetClassNameW(hwnd, cls, 64)
                if cls.value == "#32770":
                    found.append(hwnd)
            return True

        cb = enum_cb(_scan)
        user32.EnumWindows(cb, 0)
        del cb
        for hwnd in found:
            user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE)
            user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE)
            user32.SetForegroundWindow(hwnd)
            return
        time.sleep(0.05)


def _pick_modern_on_sta(initial_dir: str | None) -> str | None:
    """Win10/11 新版文件夹选择器：支持快速访问、NAS/UNC 与手输路径。"""
    ole32 = ctypes.windll.ole32
    shell32 = ctypes.windll.shell32
    user32 = ctypes.windll.user32
    _declare_signatures(ole32, shell32, user32)
    owned = _init_com()

    clsid = GUID.from_text(CLSID_FILE_OPEN_DIALOG)
    iid_dialog = GUID.from_text(IID_I_FILE_DIALOG)
    iid_item = GUID.from_text(IID_ISHELL_ITEM)
    dialog = ctypes.c_void_p()
    item = ctypes.c_void_p()
    init_item = ctypes.c_void_p()
    name_ptr = ctypes.c_void_p()

    hr = ole32.CoCreateInstance(
        ctypes.byref(clsid), None, CLSCTX_SERVER,
        ctypes.byref(iid_dialog), ctypes.byref(dialog),
    )
    if hr < 0 or not dialog.value:
        raise RuntimeError(f"无法创建新版文件夹选择对话框：{_hr_text(hr)}")

    try:
        hr = _vcall(dialog, VTBL_IFILEDIALOG_SET_OPTIONS, HRESULT, [wintypes.DWORD],
                    FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM | FOS_PATHMUSTEXIST)
        if hr < 0:
            raise RuntimeError(f"设置文件夹选择模式失败：{_hr_text(hr)}")

        _vcall(dialog, VTBL_IFILEDIALOG_SET_TITLE, HRESULT, [wintypes.LPCWSTR], _DIALOG_TITLE)

        init = normalize_path(initial_dir) if initial_dir else None
        if init and Path(init).is_dir():
            hr = shell32.SHCreateItemFromParsingName(
                init, None, ctypes.byref(iid_item), ctypes.byref(init_item)
            )
            if hr >= 0 and init_item.value:
                _vcall(dialog, VTBL_IFILEDIALOG_SET_FOLDER, HRESULT, [ctypes.c_void_p], init_item)

        owner = user32.GetForegroundWindow()
        stop = threading.Event()
        threading.Thread(target=_bring_dialog_to_front, args=(stop,), daemon=True).start()
        try:
            hr = _vcall(dialog, VTBL_IFILEDIALOG_SHOW, HRESULT, [wintypes.HWND], owner)
        finally:
            stop.set()
        if hr < 0:
            if (hr & 0xFFFFFFFF) == HRESULT_CANCELLED:
                return None
            raise RuntimeError(f"文件夹选择对话框失败：{_hr_text(hr)}")

        hr = _vcall(dialog, VTBL_IFILEDIALOG_GET_RESULT, HRESULT,
                    [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(item))
        if hr < 0 or not item.value:
            raise RuntimeError(f"获取选择结果失败：{_hr_text(hr)}")

        hr = _vcall(item, VTBL_ISHELLITEM_GET_DISPLAY_NAME, HRESULT,
                    [wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)],
                    SIGDN_FILESYSPATH, ctypes.byref(name_ptr))
        if hr < 0 or not name_ptr.value:
            raise RuntimeError(f"获取文件夹路径失败：{_hr_text(hr)}")
        try:
            return normalize_path(ctypes.wstring_at(name_ptr.value))
        finally:
            ole32.CoTaskMemFree(name_ptr)
    finally:
        _com_release(init_item)
        _com_release(item)
        _com_release(dialog)
        _uninit_com(owned)


def _pick_legacy_on_sta(initial_dir: str | None) -> str | None:
    """旧版 SHBrowseForFolderW 降级路径（新版 COM 不可用时）。"""
    ole32 = ctypes.windll.ole32
    shell32 = ctypes.windll.shell32
    user32 = ctypes.windll.user32
    _declare_signatures(ole32, shell32, user32)
    owned = _init_com()

    display = ctypes.create_unicode_buffer(260)
    init = normalize_path(initial_dir) if initial_dir else None
    owner = user32.GetForegroundWindow()

    def _on_init(hwnd, msg, _lparam, _lpdata):
        if msg == BFFM_INITIALIZED:
            if init and Path(init).is_dir():
                # LPARAM 需要整数指针值，直接传 c_wchar_p 会触发 ctypes 类型错误
                init_ptr = ctypes.cast(ctypes.c_wchar_p(init), ctypes.c_void_p).value
                user32.SendMessageW(hwnd, BFFM_SETSELECTIONW, 1, init_ptr)
            user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE)
            user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE)
            user32.SetForegroundWindow(hwnd)
        return 0

    callback_ref = BROWSE_CALLBACK(_on_init)
    try:
        info = BROWSEINFOW()
        info.hwndOwner = owner
        info.pszDisplayName = ctypes.addressof(display)
        info.lpszTitle = _DIALOG_TITLE
        info.ulFlags = BIF_RETURNONLYFSDIRS | BIF_EDITBOX | BIF_VALIDATE | BIF_NEWDIALOGSTYLE
        info.lpfn = ctypes.cast(callback_ref, ctypes.c_void_p)
        info.lParam = 0
        info.iImage = 0

        pidl = shell32.SHBrowseForFolderW(ctypes.byref(info))
        if not pidl:
            return None
        try:
            out = ctypes.create_unicode_buffer(32768)
            if not shell32.SHGetPathFromIDListW(pidl, ctypes.addressof(out)):
                return None
            return normalize_path(out.value)
        finally:
            ole32.CoTaskMemFree(pidl)
    finally:
        del callback_ref
        _uninit_com(owned)


def _pick_on_sta(initial_dir: str | None) -> str | None:
    """STA 线程入口：优先新版 IFileDialog，不可用时降级旧版。"""
    try:
        return _pick_modern_on_sta(initial_dir)
    except RuntimeError as exc:
        if "无法创建新版" in str(exc) or "设置文件夹选择模式" in str(exc):
            return _pick_legacy_on_sta(initial_dir)
        raise


def pick_folder(initial_dir: str | None = None, timeout: float = _PICK_TIMEOUT) -> str | None:
    """弹出 Windows 原生文件夹选择窗口；返回绝对路径，用户取消返回 None。

    同一时刻只允许一个选择窗口；超时后抛出异常，窗口线程继续存活直至用户关闭，
    并在关闭后自动释放占用标记。
    """
    if sys.platform != "win32":
        raise RuntimeError("原生文件夹选择仅支持 Windows")
    if _busy.is_set():
        raise RuntimeError("文件夹选择窗口已打开，请先完成当前选择")

    _busy.set()
    box: dict = {}

    def _run():
        try:
            box["value"] = _pick_on_sta(initial_dir)
        except Exception as exc:  # noqa: BLE001
            box["error"] = exc
        finally:
            _busy.clear()

    t = threading.Thread(target=_run, name="folder-picker", daemon=True)
    t.start()
    t.join(timeout=timeout)
    if t.is_alive():
        raise TimeoutError("文件夹选择超时（未检测到操作），请切到弹窗完成选择或取消后重试")
    if "error" in box:
        raise box["error"]
    return box.get("value")
