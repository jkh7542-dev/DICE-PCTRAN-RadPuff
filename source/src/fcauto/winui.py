# -*- coding: utf-8 -*-
"""Win32 tools for operating the user interface of another Windows program with the mouse and keyboard (robotic process
automation, RPA). Used by the ui_simulator driver (fcauto.uisim).

Operations (menu commands, button clicks, clicks on components, text entry, closing windows) are carried out with real mouse
and keyboard input (SendInput): the target window is brought to the front, the cursor is moved onto the control and clicked,
and text is typed. Windows are found and their text is read through the Win32 API. Because the mouse and keyboard are shared,
one operation at a time is carried out on the desktop (a named mutex covers every operation, also across processes); do not use
the mouse or keyboard of the PC while a calculation is running, and keep the session unlocked.
DPI awareness (SetProcessDpiAware) is not turned on, so that this process and a DPI-unaware simulator program use the same
logical coordinates; use 100% display scaling.
"""
import ctypes
import os
import time
from contextlib import contextmanager
from typing import List

IS_WIN = os.name == "nt"
if IS_WIN:
    import ctypes.wintypes as wt
    u32 = ctypes.windll.user32
    k32 = ctypes.windll.kernel32
    EnumProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)
    u32.SendMessageTimeoutW.argtypes = [wt.HWND, ctypes.c_uint, wt.WPARAM, wt.LPARAM, ctypes.c_uint, ctypes.c_uint,
                                        ctypes.POINTER(ctypes.c_size_t)]
    u32.SendMessageTimeoutW.restype = ctypes.c_size_t
    u32.GetAncestor.restype = wt.HWND
    u32.GetAncestor.argtypes = [wt.HWND, wt.UINT]
    u32.GetParent.restype = wt.HWND
    u32.GetParent.argtypes = [wt.HWND]
    u32.GetForegroundWindow.restype = wt.HWND
    u32.GetMenu.restype = wt.HMENU
    u32.GetMenu.argtypes = [wt.HWND]
    u32.GetSubMenu.restype = wt.HMENU
    u32.GetSubMenu.argtypes = [wt.HMENU, ctypes.c_int]
    u32.GetMenuItemCount.argtypes = [wt.HMENU]
    u32.GetMenuItemID.restype = wt.UINT
    u32.GetMenuItemID.argtypes = [wt.HMENU, ctypes.c_int]
    u32.GetMenuItemRect.argtypes = [wt.HWND, wt.HMENU, wt.UINT, ctypes.POINTER(wt.RECT)]
    u32.ClientToScreen.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
    k32.OpenProcess.restype = wt.HANDLE
    k32.CreateMutexW.restype = wt.HANDLE
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]
    k32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    k32.ReleaseMutex.argtypes = [wt.HANDLE]

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD), ("dwFlags", wt.DWORD), ("time", wt.DWORD),
                    ("dwExtraInfo", ctypes.c_size_t)]

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD), ("time", wt.DWORD),
                    ("dwExtraInfo", ctypes.c_size_t)]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", wt.DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD)]

    class _IU(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", wt.DWORD), ("u", _IU)]

    u32.SendInput.argtypes = [wt.UINT, ctypes.POINTER(INPUT), ctypes.c_int]

WM_GETTEXT, WM_GETTEXTLENGTH = 0x000D, 0x000E
INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0002, 0x0004
KEYEVENTF_KEYUP, KEYEVENTF_UNICODE = 0x0002, 0x0004
VK_SHIFT, VK_MENU, VK_END, VK_HOME, VK_DELETE, VK_F4 = 0x10, 0x12, 0x23, 0x24, 0x2E, 0x73
PAUSE = 0.05                    # s between input events
_MUTEX = None


class InputError(RuntimeError):
    pass


# ------------------------------------------------------------ windows (finding and reading)
def text(h) -> str:
    n = u32.GetWindowTextLengthW(h)
    b = ctypes.create_unicode_buffer(n + 1)
    u32.GetWindowTextW(h, b, n + 1)
    return b.value


def cls(h) -> str:
    b = ctypes.create_unicode_buffer(128)
    u32.GetClassNameW(h, b, 128)
    return b.value


def rect(h) -> List[int]:
    r = wt.RECT()
    u32.GetWindowRect(h, ctypes.byref(r))
    return [r.left, r.top, r.right, r.bottom]


def pid_of(h) -> int:
    p = wt.DWORD()
    u32.GetWindowThreadProcessId(h, ctypes.byref(p))
    return p.value


def visible(h) -> bool:
    """Judged from the WS_VISIBLE flag of the window and its parents."""
    root = u32.GetAncestor(h, 2)
    x = h
    for _ in range(64):
        if not x:
            return False
        if not (u32.GetWindowLongW(x, -16) & 0x10000000):
            return False
        if x == root:
            return True
        x = u32.GetParent(x)
    return True


def tops(pid: int = None) -> list:
    out = []

    def cb(h, l):
        if (u32.GetWindowLongW(h, -16) & 0x10000000) and (pid is None or pid_of(h) == pid):
            out.append(h)
        return True
    u32.EnumWindows(EnumProc(cb), 0)
    return out


def children(h) -> list:
    out = []

    def cb(c, l):
        out.append(c)
        return True
    u32.EnumChildWindows(h, EnumProc(cb), 0)
    return out


def send(h, msg, wp=0, lp=0, timeout_ms=5000):
    res = ctypes.c_size_t(0)
    ok = u32.SendMessageTimeoutW(h, msg, wp, lp, 0x0002, timeout_ms, ctypes.byref(res))
    return res.value if ok else None


def get_text(h, timeout_ms=3000) -> str:
    """Text boxes of another process cannot be read with GetWindowTextW, so WM_GETTEXT is used (reading only)."""
    n = send(h, WM_GETTEXTLENGTH, 0, 0, timeout_ms) or 0
    b = ctypes.create_unicode_buffer(int(n) + 2)
    send(h, WM_GETTEXT, int(n) + 2, ctypes.cast(b, ctypes.c_void_p).value, timeout_ms)
    return b.value


def box_text(h) -> str:
    return " ".join(text(c) for c in children(h) if cls(c) == "Static")


# ------------------------------------------------------------ mouse and keyboard input
@contextmanager
def input_lock(timeout_s=600.0):
    """One mouse and keyboard operation at a time on this desktop (named mutex, also across processes)."""
    global _MUTEX
    if _MUTEX is None:
        _MUTEX = k32.CreateMutexW(None, False, "Local\\fcauto_ui_input")
    r = k32.WaitForSingleObject(_MUTEX, int(timeout_s * 1000))
    if r not in (0, 0x80):          # WAIT_OBJECT_0 or WAIT_ABANDONED
        raise InputError("another operation holds the mouse and keyboard")
    try:
        yield
    finally:
        k32.ReleaseMutex(_MUTEX)


def _send(*inputs):
    arr = (INPUT * len(inputs))(*inputs)
    if u32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT)) != len(inputs):
        raise InputError("SendInput was blocked (is the session locked, or the target program running as administrator?)")


def _key(vk=0, up=False, uni=None):
    i = INPUT(type=INPUT_KEYBOARD)
    if uni is not None:
        i.u.ki = KEYBDINPUT(0, ord(uni), KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if up else 0), 0, 0)
    else:
        i.u.ki = KEYBDINPUT(vk, 0, KEYEVENTF_KEYUP if up else 0, 0, 0)
    return i


def _mouse(flags):
    i = INPUT(type=INPUT_MOUSE)
    i.u.mi = MOUSEINPUT(0, 0, 0, flags, 0, 0)
    return i


def press(vk, *mods):
    """Press a key with optional modifier keys (virtual-key codes)."""
    for m in mods:
        _send(_key(m))
    _send(_key(vk))
    time.sleep(PAUSE)
    _send(_key(vk, up=True))
    for m in reversed(mods):
        _send(_key(m, up=True))
    time.sleep(PAUSE)


def type_text(s: str):
    for ch in str(s):
        _send(_key(uni=ch), _key(uni=ch, up=True))
        time.sleep(0.01)


def activate(h, timeout_s=3.0):
    """Bring the top-level window of h to the front (restored if minimized)."""
    top = u32.GetAncestor(h, 2) or h
    if u32.IsIconic(top):
        u32.ShowWindow(top, 9)
    end = time.time() + timeout_s
    while True:
        if u32.GetForegroundWindow() == top:
            return True
        _send(_key(VK_MENU), _key(VK_MENU, up=True))       # lets this process set the foreground window
        u32.SetForegroundWindow(top)
        u32.BringWindowToTop(top)
        time.sleep(0.1)
        if time.time() > end:
            raise InputError("window '%s' could not be brought to the front" % text(top))


def click_screen(x, y):
    u32.SetCursorPos(int(round(x)), int(round(y)))
    time.sleep(PAUSE)
    _send(_mouse(MOUSEEVENTF_LEFTDOWN))
    time.sleep(PAUSE)
    _send(_mouse(MOUSEEVENTF_LEFTUP))
    time.sleep(PAUSE)


def _centre(h):
    r = rect(h)
    return (r[0] + r[2]) / 2.0, (r[1] + r[3]) / 2.0


def click(h, x=None, y=None):
    """Mouse click at client point (x, y) of control h (default: its centre)."""
    with input_lock():
        activate(h)
        if x is None:
            sx, sy = _centre(h)
        else:
            p = wt.POINT(int(x), int(y))
            u32.ClientToScreen(h, ctypes.byref(p))
            sx, sy = p.x, p.y
        click_screen(sx, sy)
    return True


def bm_click(h):
    """Mouse click on the centre of a button."""
    if not h:
        return False
    return click(h)


def settext(h, s: str):
    """Click into the text box, clear it and type the text."""
    with input_lock():
        activate(h)
        click_screen(*_centre(h))
        press(VK_END)
        press(VK_HOME, VK_SHIFT)
        press(VK_DELETE)
        type_text(s)
    return True


def _menu_path(hm, cmd_id, depth=0):
    """Positions [i, j, ...] of the menu item with command id cmd_id in menu hm."""
    for i in range(u32.GetMenuItemCount(hm)):
        sub = u32.GetSubMenu(hm, i)
        if sub:
            p = _menu_path(sub, cmd_id, depth + 1) if depth < 4 else None
            if p is not None:
                return [i] + p
        elif u32.GetMenuItemID(hm, i) == (int(cmd_id) & 0xFFFFFFFF):
            return [i]
    return None


def menu(h, cmd_id: int):
    """Choose the menu command cmd_id of window h with the mouse: open the menu bar item and click down to the command."""
    with input_lock():
        activate(h)
        bar = u32.GetMenu(h)
        path = _menu_path(bar, cmd_id) if bar else None
        if path is None:
            raise InputError("menu command %s not found in the menu bar of '%s'" % (cmd_id, text(h)))
        hm, owner = bar, h
        for k, pos in enumerate(path):
            r = wt.RECT()
            end = time.time() + 3.0
            while not u32.GetMenuItemRect(owner, hm, pos, ctypes.byref(r)) or r.right <= r.left:
                if time.time() > end:
                    raise InputError("menu item %s of command %s is not shown" % (pos, cmd_id))
                time.sleep(0.1)
            click_screen((r.left + r.right) / 2.0, (r.top + r.bottom) / 2.0)
            time.sleep(0.2)
            hm, owner = u32.GetSubMenu(hm, pos), None       # open popup menus have no owner window here
    return True


def close_window(h):
    """Close a window with Alt+F4."""
    with input_lock():
        activate(h)
        press(VK_F4, VK_MENU)
    return True


# ------------------------------------------------------------ processes
def proc_alive(pid) -> bool:
    if not pid:
        return False
    h = k32.OpenProcess(0x1000, False, int(pid))
    if not h:
        return False
    try:
        code = wt.DWORD()
        if k32.GetExitCodeProcess(h, ctypes.byref(code)):
            return code.value == 259
        return False
    finally:
        k32.CloseHandle(h)


def proc_cpu(pid):
    h = k32.OpenProcess(0x1000, False, int(pid))
    if not h:
        return None
    try:
        c, e, kt, ut = (ctypes.c_ulonglong() for _ in range(4))
        if k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(kt), ctypes.byref(ut)):
            return (kt.value + ut.value) / 1e7
        return None
    finally:
        k32.CloseHandle(h)
