"""只读检查被控端前台进程与 WiFiDesk 的 Windows 提升状态。"""
import ctypes
from ctypes import wintypes as wt
from functools import lru_cache


if hasattr(ctypes, "WinDLL"):
    _kernel = ctypes.WinDLL("kernel32")
    _user = ctypes.WinDLL("user32")
    _adv = ctypes.WinDLL("advapi32")
    _kernel.GetCurrentProcess.restype = wt.HANDLE
    _kernel.OpenProcess.argtypes = (wt.DWORD, wt.BOOL, wt.DWORD)
    _kernel.OpenProcess.restype = wt.HANDLE
    _kernel.CloseHandle.argtypes = (wt.HANDLE,)
    _user.GetForegroundWindow.restype = wt.HWND
    _user.GetWindowThreadProcessId.argtypes = (wt.HWND, ctypes.POINTER(wt.DWORD))
    _adv.OpenProcessToken.argtypes = (wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE))
    _adv.GetTokenInformation.argtypes = (wt.HANDLE, ctypes.c_int, wt.LPVOID,
                                         wt.DWORD, ctypes.POINTER(wt.DWORD))
else:
    _kernel = None


def _elevated(process):
    token = wt.HANDLE()
    if not _adv.OpenProcessToken(process, 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
        return None
    try:
        flag, size = wt.DWORD(), wt.DWORD()
        if _adv.GetTokenInformation(token, 20, ctypes.byref(flag), ctypes.sizeof(flag),
                                    ctypes.byref(size)):  # TokenElevation
            return bool(flag.value)
        return None
    finally:
        _kernel.CloseHandle(token)


@lru_cache(maxsize=1)
def _own_elevation():
    return _elevated(_kernel.GetCurrentProcess())


def foreground_elevated():
    """仅在自身未提升且前台已提升时提示，查询失败不推测权限。"""
    if _kernel is None or _own_elevation() is not False:
        return False
    window = _user.GetForegroundWindow()
    pid = wt.DWORD()
    if not window or not _user.GetWindowThreadProcessId(window, ctypes.byref(pid)):
        return False
    process = _kernel.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not process:
        return False
    try:
        return _elevated(process) is True and _user.GetForegroundWindow() == window
    finally:
        _kernel.CloseHandle(process)
