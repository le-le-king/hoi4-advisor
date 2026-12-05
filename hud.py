"""游戏里的两个小浮窗（0.17.0）：命令窗（聊天）+ 任务窗。

用户 12-05 晚的要求：
  - 命令窗模仿本体聊天窗：用户的话转给宿主聊天窗，她的话回到这里；小巧、语音输入、不用打字。
  - 任务窗记录她的所有任务：执行中 / 完成，可开可关。
  - 鼠标挪上去自动隐藏；模拟本体「小锁」：锁上后固定、不与鼠标交互、不抢游戏输入。

实现：Win32 分层弹出窗（WS_EX_TOPMOST | WS_EX_LAYERED | WS_EX_NOACTIVATE），自己用 GDI 画字。
  - **锁上**（默认）：加 WS_EX_TRANSPARENT → 鼠标事件全部穿到下面的游戏；鼠标进入窗口范围时淡出
    到全透明，离开再淡回来。热键 F11 切换锁。
  - **解锁**：能点、能拖标题栏；右上角「锁」字点一下就锁回去。
  - F12 开关任务窗；都在配置里可改（hud_lock_key / hud_tasks_key）。
窗口全程不抢焦点，也不进 Alt-Tab。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import threading

from .overlay import (  # noqa: F401  (常量与 user32/gdi32 一起复用)
    DT_LEFT,
    DT_NOPREFIX,
    LWA_ALPHA,
    PAINTSTRUCT,
    SW_HIDE,
    SW_SHOWNOACTIVATE,
    WNDPROCTYPE,
    WS_EX_LAYERED,
    WS_EX_NOACTIVATE,
    WS_EX_TOOLWINDOW,
    WS_EX_TOPMOST,
    WS_EX_TRANSPARENT,
    WS_POPUP,
    _rgb,
    gdi32,
    user32,
)

__all__ = ["HudWindow", "HUD_AVAILABLE"]

WM_PAINT = 0x000F
WM_TIMER = 0x0113
WM_CLOSE = 0x0010
WM_DESTROY = 0x0002
WM_ERASEBKGND = 0x0014
WM_HOTKEY = 0x0312
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_MOUSEMOVE = 0x0200
WM_SETCURSOR = 0x0020
WM_HUD_HOTKEY = 0x8002
GWL_EXSTYLE = -20
MOD_NOREPEAT = 0x4000
HTCLIENT = 1
VK_NAMES = {"F1": 0x70, "F2": 0x71, "F3": 0x72, "F4": 0x73, "F5": 0x74, "F6": 0x75,
            "F7": 0x76, "F8": 0x77, "F9": 0x78, "F10": 0x79, "F11": 0x7A, "F12": 0x7B,
            "F13": 0x7C, "F14": 0x7D, "F15": 0x7E}

HUD_AVAILABLE = bool(user32 and gdi32)

BG = _rgb(14, 15, 19)
TITLE_BG = _rgb(36, 38, 48)
TITLE = _rgb(168, 170, 184)
COLORS = {
    "me": _rgb(150, 200, 255),      # 我说的话
    "her": _rgb(240, 241, 246),     # 她说的话
    "sys": _rgb(255, 200, 110),     # 参谋部通报
    "task": _rgb(160, 220, 170),    # 任务
    "warn": _rgb(255, 130, 130),
    "muted": _rgb(140, 142, 156),
}
LABELS = {"me": "我：", "her": "她：", "sys": "参谋部：", "task": "任务：", "warn": "⚠ ", "muted": ""}
MARKS = {"running": "▶", "done": "✓", "failed": "✗", "stopped": "■"}


# RECT/POINT 用 wintypes 的：overlay.py 给 user32 设了 argtypes，自定义结构体会被拒
_Pt = wintypes.POINT
_Rect = wintypes.RECT


class HudWindow:
    """一个小浮窗。`set_lines()` 换内容，窗口高度跟着内容走。"""

    def __init__(self, title: str, width: int = 360, anchor: str = "right",
                 max_lines: int = 8, alpha: int = 236, log=None,
                 class_name: str = "NekoHoi4Hud") -> None:
        self._title = title
        self._w0 = int(width)
        self._anchor = anchor
        self._max_lines = int(max_lines)
        self._target_alpha = int(alpha)
        self._log = log or (lambda msg: None)
        self._class_name = class_name
        self._hwnd = 0
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._stop_evt = threading.Event()
        self._wndproc_ref = None
        self._lock = threading.Lock()
        self._lines: list[tuple[str, str]] = []
        self._status = ""
        self._visible = True            # 用户要它显示（F12 切换的是这个）
        self._locked = True
        self._alpha = 0
        self._scale = 1.0
        self._w = self._w0
        self._h = 60
        self._pad = 10
        self._font_title = 0
        self._font_body = 0
        self._drag = None               # (dx, dy)
        self._lock_rect = (0, 0, 0, 0)
        self._hotkeys: dict[int, object] = {}
        self._pending_hotkeys: list[tuple[str, object]] = []
        if HUD_AVAILABLE:
            _wf = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
            self._getex = _wf(ctypes.c_longlong, ctypes.c_void_p, ctypes.c_int)(("GetWindowLongPtrW", user32))
            self._setex = _wf(ctypes.c_longlong, ctypes.c_void_p, ctypes.c_int, ctypes.c_longlong)(("SetWindowLongPtrW", user32))
        self._on_lock_toggle = None
        self._error = ""
        self._shown_once = False

    # ── 对外 ────────────────────────────────────

    @property
    def hwnd(self) -> int:
        return self._hwnd

    def start(self) -> bool:
        if not HUD_AVAILABLE or self._thread is not None:
            return False
        self._thread = threading.Thread(target=self._run, daemon=True, name="hoi4-hud")
        self._thread.start()
        if not self._ready.wait(4.0):
            self._log(f"浮窗「{self._title}」没起来（超时）")
            return False
        if self._error:
            self._log(f"浮窗「{self._title}」没起来：{self._error}")
            return False
        return True

    def stop(self) -> None:
        self._stop_evt.set()
        hwnd = self._hwnd
        if hwnd:
            try:
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            except Exception:  # noqa: BLE001
                pass

    def set_lines(self, lines: list[tuple[str, str]], status: str = "") -> None:
        with self._lock:
            self._lines = [(str(k), str(t)) for k, t in lines][-self._max_lines:]
            self._status = status or self._status
        self._layout()

    def add_line(self, kind: str, text: str) -> None:
        with self._lock:
            self._lines.append((str(kind), str(text)))
            self._lines = self._lines[-self._max_lines:]
        self._layout()

    def set_status(self, status: str) -> None:
        with self._lock:
            self._status = status
        self._repaint()

    def set_locked(self, locked: bool) -> None:
        self._locked = bool(locked)
        hwnd = self._hwnd
        if hwnd:
            ex = int(self._getex(hwnd, GWL_EXSTYLE))
            if self._locked:
                ex |= WS_EX_TRANSPARENT
            else:
                ex &= ~WS_EX_TRANSPARENT
            self._setex(hwnd, GWL_EXSTYLE, ex)
            user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0002 | 0x0001 | 0x0040)  # NOMOVE|NOSIZE|FRAMECHANGED
        self._repaint()
        cb = self._on_lock_toggle
        if cb:
            try:
                cb(self._locked)
            except Exception:  # noqa: BLE001
                pass

    def toggle_lock(self) -> bool:
        self.set_locked(not self._locked)
        return self._locked

    def show(self) -> None:
        self._visible = True
        hwnd = self._hwnd
        if hwnd:
            user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
        self._layout()

    def hide(self) -> None:
        self._visible = False
        hwnd = self._hwnd
        if hwnd:
            user32.ShowWindow(hwnd, SW_HIDE)

    def toggle_visible(self) -> bool:
        if self._visible:
            self.hide()
        else:
            self.show()
        return self._visible

    def on_lock_toggle(self, cb) -> None:
        self._on_lock_toggle = cb

    def add_hotkey(self, key_name: str, callback) -> bool:
        """全局热键（RegisterHotKey，游戏收不到这个键）。回调在窗口线程里跑。
        窗口还没建好时先记着，建好后由窗口线程注册。"""
        if not VK_NAMES.get(str(key_name).upper()):
            return False
        self._pending_hotkeys.append((str(key_name).upper(), callback))
        hwnd = self._hwnd
        if hwnd:
            try:
                user32.PostMessageW(hwnd, WM_HUD_HOTKEY, 0, 0)
            except Exception:  # noqa: BLE001
                pass
        return True

    def _register_pending(self) -> None:
        while self._pending_hotkeys:
            key, cb = self._pending_hotkeys.pop(0)
            hid = 0xB20 + len(self._hotkeys)
            vk = VK_NAMES.get(key)
            if vk and user32.RegisterHotKey(None, hid, MOD_NOREPEAT, vk):
                self._hotkeys[hid] = cb
                self._log(f"浮窗「{self._title}」热键 {key} 已登记")
            else:
                self._log(f"浮窗「{self._title}」热键 {key} 登记失败（可能被别的程序占了）")

    def status(self) -> dict:
        return {"title": self._title, "hwnd": self._hwnd, "visible": self._visible,
                "locked": self._locked, "alpha": self._alpha, "lines": len(self._lines),
                "error": self._error}

    # ── 窗口线程 ────────────────────────────────

    def _screen_w(self) -> int:
        return int(user32.GetSystemMetrics(0))

    def _screen_h(self) -> int:
        return int(user32.GetSystemMetrics(1))

    def _run(self) -> None:
        try:
            self._create_window()
        except Exception as exc:  # noqa: BLE001
            self._error = f"{type(exc).__name__}: {exc}"
            self._ready.set()
            return
        self._ready.set()
        self._register_pending()
        msg = wintypes.MSG()
        while not self._stop_evt.is_set():
            got = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if got in (0, -1):
                break
            if msg.message == WM_HOTKEY:
                cb = self._hotkeys.get(int(msg.wParam))
                if cb:
                    try:
                        cb()
                    except Exception as exc:  # noqa: BLE001
                        self._log(f"热键回调出错：{type(exc).__name__}: {exc}")
                continue
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        for hid in list(self._hotkeys):
            try:
                user32.UnregisterHotKey(None, hid)
            except Exception:  # noqa: BLE001
                pass
        self._hwnd = 0

    def _create_window(self) -> None:
        hinst = ctypes.windll.kernel32.GetModuleHandleW(None)
        self._wndproc_ref = WNDPROCTYPE(self._wndproc)
        from .overlay import WNDCLASSW
        wc = WNDCLASSW()
        wc.style = 0
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.hCursor = None
        wc.hbrBackground = None
        wc.lpszClassName = self._class_name
        atom = user32.RegisterClassW(ctypes.byref(wc))
        if not atom and ctypes.get_last_error() != 1410:
            raise OSError(ctypes.get_last_error(), "RegisterClassW 失败")
        try:
            dpi = int(user32.GetDpiForSystem())
            self._scale = max(1.0, dpi / 96.0)
        except Exception:  # noqa: BLE001
            self._scale = 1.0
        self._w = int(self._w0 * self._scale)
        self._pad = int(10 * self._scale)
        self._font_title = gdi32.CreateFontW(-int(13 * self._scale), 0, 0, 0, 600, 0, 0, 0, 134, 4, 0, 5, 0, "Microsoft YaHei UI")
        self._font_body = gdi32.CreateFontW(-int(15 * self._scale), 0, 0, 0, 500, 0, 0, 0, 134, 4, 0, 5, 0, "Microsoft YaHei UI")
        self._layout_height()
        x, y = self._anchor_pos()
        ex = WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_LAYERED | WS_EX_NOACTIVATE | WS_EX_TRANSPARENT
        hwnd = user32.CreateWindowExW(ex, self._class_name, self._title, WS_POPUP,
                                      x, y, self._w, self._h, None, None, hinst, None)
        if not hwnd:
            raise OSError(ctypes.get_last_error(), "CreateWindowExW 失败")
        self._hwnd = hwnd
        rgn = gdi32.CreateRoundRectRgn(0, 0, self._w + 1, self._h + 1, int(12 * self._scale), int(12 * self._scale))
        if rgn:
            user32.SetWindowRgn(hwnd, rgn, True)
        user32.SetLayeredWindowAttributes(hwnd, 0, 0, LWA_ALPHA)
        if self._visible:
            user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
        user32.SetTimer(hwnd, 1, 100, None)

    def _title_h(self) -> int:
        return int(26 * self._scale)

    def _line_h(self) -> int:
        return int(21 * self._scale)

    def _layout_height(self) -> None:
        with self._lock:
            n = len(self._lines)
        self._h = self._title_h() + n * self._line_h() + self._pad * 2

    def _anchor_pos(self) -> tuple[int, int]:
        sw = self._screen_w()
        margin = int(12 * self._scale)
        x = sw - self._w - margin if self._anchor == "right" else margin
        return x, margin

    def _layout(self) -> None:
        """内容变了：重算高度，保持锚点，重画。"""
        hwnd = self._hwnd
        if not hwnd:
            return
        self._layout_height()
        if self._drag is None:
            x, y = self._anchor_pos()
            user32.SetWindowPos(hwnd, 0, x, y, self._w, self._h, 0x0010 | 0x0040)  # NOACTIVATE|FRAMECHANGED
            rgn = gdi32.CreateRoundRectRgn(0, 0, self._w + 1, self._h + 1, int(12 * self._scale), int(12 * self._scale))
            if rgn:
                user32.SetWindowRgn(hwnd, rgn, True)
        self._repaint()

    def _repaint(self) -> None:
        hwnd = self._hwnd
        if hwnd:
            user32.InvalidateRect(hwnd, None, False)
            user32.UpdateWindow(hwnd)

    # ── 消息处理 ────────────────────────────────

    def _wndproc(self, hwnd, msg, wparam, lparam):
        try:
            if msg == WM_PAINT:
                self._on_paint(hwnd)
                return 0
            if msg == WM_ERASEBKGND:
                return 1
            if msg == WM_TIMER:
                self._on_tick(hwnd)
                return 0
            if msg == WM_HUD_HOTKEY:
                self._register_pending()
                return 0
            if msg == WM_LBUTTONDOWN:
                self._on_down(hwnd, lparam)
                return 0
            if msg == WM_MOUSEMOVE:
                self._on_move(hwnd, lparam)
                return 0
            if msg == WM_LBUTTONUP:
                self._drag = None
                return 0
            if msg == WM_SETCURSOR:
                return 1
            if msg == WM_CLOSE:
                user32.KillTimer(hwnd, 1)
                user32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                return 0
        except Exception as exc:  # noqa: BLE001 窗口过程里抛出会带崩进程
            self._error = f"{type(exc).__name__}: {exc}"
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _on_down(self, hwnd, lparam) -> None:
        if self._locked:
            return
        x = ctypes.c_short(lparam & 0xFFFF).value
        y = ctypes.c_short((lparam >> 16) & 0xFFFF).value
        left, top, right, bottom = self._lock_rect
        if left <= x <= right and top <= y <= bottom:
            self.set_locked(True)
            return
        if y <= self._title_h():
            rect = _Rect()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            pt = _Pt(x, y)
            user32.ClientToScreen(hwnd, ctypes.byref(pt))
            self._drag = (pt.x - rect.left, pt.y - rect.top)

    def _on_move(self, hwnd, lparam) -> None:
        if self._locked or self._drag is None:
            return
        x = ctypes.c_short(lparam & 0xFFFF).value
        y = ctypes.c_short((lparam >> 16) & 0xFFFF).value
        pt = _Pt(x, y)
        user32.ClientToScreen(hwnd, ctypes.byref(pt))
        user32.SetWindowPos(hwnd, 0, pt.x - self._drag[0], pt.y - self._drag[1], 0, 0, 0x0001 | 0x0002 | 0x0010)

    def _hover(self, hwnd) -> bool:
        pt = _Pt()
        if not user32.GetCursorPos(ctypes.byref(pt)):
            return False
        rect = _Rect()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return False
        return rect.left <= pt.x <= rect.right and rect.top <= pt.y <= rect.bottom

    def _on_tick(self, hwnd) -> None:
        want = self._target_alpha if self._visible else 0
        if self._visible and self._locked and self._hover(hwnd):
            want = 0           # 锁着 + 鼠标在上面：让开，不挡游戏
        if want != self._alpha:
            step = 28
            self._alpha = min(want, self._alpha + step) if want > self._alpha else max(0, self._alpha - step)
            user32.SetLayeredWindowAttributes(hwnd, 0, self._alpha, LWA_ALPHA)
        if self._alpha:
            self._repaint()

    def _on_paint(self, hwnd) -> None:
        ps = PAINTSTRUCT()
        hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
        if not hdc:
            return
        try:
            mem = gdi32.CreateCompatibleDC(hdc)
            bmp = gdi32.CreateCompatibleBitmap(hdc, self._w, self._h)
            old = gdi32.SelectObject(mem, bmp)
            try:
                self._draw(mem)
                user32.SetLayeredWindowAttributes(hwnd, 0, self._alpha, LWA_ALPHA)
                gdi32.BitBlt(hdc, 0, 0, self._w, self._h, mem, 0, 0, 0x00CC0020)
            finally:
                gdi32.SelectObject(mem, old)
                gdi32.DeleteObject(bmp)
                gdi32.DeleteDC(mem)
        finally:
            user32.EndPaint(hwnd, ctypes.byref(ps))

    def _draw(self, hdc) -> None:
        bg = gdi32.CreateSolidBrush(BG)
        tbg = gdi32.CreateSolidBrush(TITLE_BG)
        try:
            rc = _Rect(0, 0, self._w, self._h)
            user32.FillRect(hdc, ctypes.byref(rc), bg)
            trc = _Rect(0, 0, self._w, self._title_h())
            user32.FillRect(hdc, ctypes.byref(trc), tbg)
            # 标题 + 锁状态
            gdi32.SetBkMode(hdc, 1)  # TRANSPARENT
            gdi32.SetTextColor(hdc, TITLE)
            gdi32.SelectObject(hdc, self._font_title)
            lock_txt = "已锁定 · 鼠标穿过（F11 解锁）" if self._locked else "可拖动 · 点这里锁上"
            tw = int(196 * self._scale)
            lrc = _Rect(self._w - tw - self._pad, 0, self._w - self._pad, self._title_h())
            self._lock_rect = (lrc.left, lrc.top, lrc.right, lrc.bottom)
            user32.DrawTextW(hdc, lock_txt, len(lock_txt), ctypes.byref(lrc), DT_LEFT | 0x0020 | 0x0004 | DT_NOPREFIX | 0x8000)
            head = self._title + (f"  ·  {self._status}" if self._status else "")
            hrc = _Rect(self._pad, 0, lrc.left - 4, self._title_h())
            user32.DrawTextW(hdc, head, len(head), ctypes.byref(hrc), DT_LEFT | 0x0020 | 0x0004 | DT_NOPREFIX | 0x8000)
            # 正文
            gdi32.SelectObject(hdc, self._font_body)
            y = self._title_h() + self._pad // 2
            with self._lock:
                lines = list(self._lines)
            for kind, text in lines:
                color = COLORS.get(kind, COLORS["her"])
                label = LABELS.get(kind, "")
                gdi32.SetTextColor(hdc, COLORS["muted"])
                x = self._pad
                if label:
                    lrc2 = _Rect(x, y, x + int(58 * self._scale), y + self._line_h())
                    user32.DrawTextW(hdc, label, len(label), ctypes.byref(lrc2), DT_LEFT | 0x0020 | DT_NOPREFIX | 0x8000)
                    x += int(58 * self._scale)
                gdi32.SetTextColor(hdc, color)
                brc = _Rect(x, y, self._w - self._pad, y + self._line_h())
                user32.DrawTextW(hdc, text, len(text), ctypes.byref(brc),
                                 DT_LEFT | 0x0020 | DT_NOPREFIX | 0x8000)
                y += self._line_h()
        finally:
            gdi32.DeleteObject(tbg)
            gdi32.DeleteObject(bg)
