"""貸し手の PC のデスクトップを隠す「覆いの画面」。

貸し出しの準備から VRChat が VR で立ち上がるまで (と、終わりの片づけの間)、全部のモニター
(Virtual Desktop の仮想モニターを含む) に、いちばん手前の黒い全画面を出す。中央に小さく
「Geaspec：VRChat を準備しています…」と出す。借り手が Virtual Desktop で接続した直後に
貸し手のデスクトップが見えてしまうのを防ぐ (2026-12-08 の杉井さんのテストで見えていた)。

- VR の表示はヘッドセットに出る (SteamVR のコンポジター) ので、デスクトップの覆いは VR の邪魔をしない
- 覆いはフォーカスを奪わない (VRChat の起動を邪魔しない)。Alt+F4 や閉じるボタンでは閉じない
  (WM_CLOSE と SC_CLOSE を無視する)。サインアウト・シャットダウンは止めない
- このアプリの中のスレッドで出すので、アプリが終われば (Ctrl+Alt+Del からのサインアウトなど) 必ず消える
- 覆いを出せなくても貸し出しそのものは続ける (ログに残すだけ)
"""

from __future__ import annotations

import ctypes
import itertools
import logging
import os
import sys
import threading

from lending_lockdown import TOUCH_ABSORB_MESSAGES, all_monitors_virtual_rect

log = logging.getLogger(__name__)

COVER_TEXT = "Geaspec：VRChat を準備しています…"
CLASS_NAME = "GeaspecCoverScreen"
# 画面のスレッドごとに別のクラス名を使う (同じ名前を使い回すと、前の予約の消えた関数を Windows が呼んで落ちる)
_class_ids = itertools.count(1)

# Win32
WM_DESTROY = 0x0002
WM_PAINT = 0x000F
WM_CLOSE = 0x0010
WM_QUERYENDSESSION = 0x0011
WM_ERASEBKGND = 0x0014
WM_SETCURSOR = 0x0020
WM_MOUSEACTIVATE = 0x0021
WM_DISPLAYCHANGE = 0x007E
WM_SYSCOMMAND = 0x0112
WM_TIMER = 0x0113
# Virtual Desktop の "Use touch input" 経由で届くタッチ／ポインター入力を覆いで吸い取る
WM_TOUCH = 0x0240
WM_POINTERUPDATE = 0x0245
WM_POINTERDOWN = 0x0246
WM_POINTERUP = 0x0247
WM_APP = 0x8000
MSG_SHOW, MSG_HIDE, MSG_QUIT = WM_APP + 1, WM_APP + 2, WM_APP + 3
SC_CLOSE = 0xF060
MA_NOACTIVATE = 3
WS_POPUP = 0x80000000
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
SW_HIDE, SW_SHOWNOACTIVATE = 0, 4
SWP_NOACTIVATE, SWP_SHOWWINDOW = 0x0010, 0x0040
HWND_TOPMOST = -1
SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 76, 77, 78, 79
DT_CENTER, DT_VCENTER, DT_SINGLELINE, DT_NOPREFIX = 0x1, 0x4, 0x20, 0x800
TRANSPARENT = 1
BLACK_BRUSH = 4
RAISE_TIMER_ID, RAISE_INTERVAL_MS = 1, 500
# モニターごとに正しい大きさで覆う (アプリ全体ではなく、覆いのスレッドだけ)
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4


class CoverScreen:
    """覆いの画面。show() / hide() は何度呼んでもよく、どのスレッドから呼んでもよい。

    enabled=False (Windows 以外・dry-run・テスト) のときは、出したことにするだけで画面は作らない。
    """

    def __init__(self, enabled: bool = True, text: str = COVER_TEXT) -> None:
        self.enabled = enabled and sys.platform == "win32"
        self.text = text
        self.visible = False
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._thread_ready = threading.Event()
        self._hwnd = 0
        self._wndproc_ref = None  # GC されないよう参照を保持

    # --- 外から使うところ -------------------------------------------------

    def show(self, reason: str = "", text: str | None = None) -> None:
        """覆いを出す。text を渡すと、真ん中の文字を変える (出ている間に変えてもよい)。"""
        with self._lock:
            changed = text is not None and text != self.text
            if changed:
                self.text = text
            if self.visible and not changed:
                return
            if not self.visible:
                log.info("覆いの画面を出します%s", f" ({reason})" if reason else "")
            self.visible = True
            if not self.enabled:
                return
            if self._thread is None or not self._thread.is_alive():
                self._start_thread()
            self._post(MSG_SHOW)

    def hide(self, reason: str = "") -> None:
        with self._lock:
            if not self.visible:
                return
            self.visible = False
            log.info("覆いの画面を消します%s", f" ({reason})" if reason else "")
            if self.enabled:
                self._post(MSG_HIDE)

    def set_visible(self, visible: bool, reason: str = "") -> None:
        if visible:
            self.show(reason)
        else:
            self.hide(reason)

    def close(self) -> None:
        """覆いを消して、画面のスレッドを終える。"""
        self.hide("終了")
        with self._lock:
            thread = self._thread
            if thread is None:
                return
            self._post(MSG_QUIT)
            self._thread = None
        thread.join(5)

    # --- Windows の画面 ---------------------------------------------------

    def _post(self, msg: int) -> None:
        if self._hwnd:
            ctypes.windll.user32.PostMessageW(ctypes.c_void_p(self._hwnd), msg, 0, 0)

    def _start_thread(self) -> None:
        self._thread_ready.clear()
        self._thread = threading.Thread(target=self._run_safe, name="geaspec-cover", daemon=True)
        self._thread.start()
        self._thread_ready.wait(5)
        if not self._hwnd:
            log.warning("覆いの画面を作れませんでした (貸し出しは続けます)")

    def _run_safe(self) -> None:
        try:
            self._run()
        except Exception as exc:  # noqa: BLE001 - 覆いが出なくても貸し出しは続ける
            log.warning("覆いの画面でエラー: %s", exc)
        finally:
            self._hwnd = 0
            self._thread_ready.set()

    def _run(self) -> None:
        from ctypes import wintypes

        user32, gdi32, kernel32 = ctypes.windll.user32, ctypes.windll.gdi32, ctypes.windll.kernel32
        lresult = ctypes.c_ssize_t
        user32.DefWindowProcW.restype = lresult
        user32.DefWindowProcW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.CreateWindowExW.argtypes = (
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
        )
        user32.SetWindowPos.argtypes = (wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                        ctypes.c_int, ctypes.c_int, wintypes.UINT)
        user32.BeginPaint.restype = wintypes.HDC
        user32.BeginPaint.argtypes = (wintypes.HWND, ctypes.c_void_p)
        user32.EndPaint.argtypes = (wintypes.HWND, ctypes.c_void_p)
        user32.FillRect.argtypes = (wintypes.HDC, ctypes.c_void_p, wintypes.HBRUSH)
        user32.DrawTextW.argtypes = (wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int, ctypes.c_void_p, wintypes.UINT)
        user32.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
        user32.InvalidateRect.argtypes = (wintypes.HWND, ctypes.c_void_p, wintypes.BOOL)
        user32.SetTimer.argtypes = (wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p)
        user32.KillTimer.argtypes = (wintypes.HWND, ctypes.c_size_t)
        user32.DestroyWindow.argtypes = (wintypes.HWND,)
        user32.SetCursor.argtypes = (wintypes.HANDLE,)
        user32.RegisterClassW.argtypes = (ctypes.c_void_p,)
        user32.RegisterClassW.restype = wintypes.ATOM
        user32.UnregisterClassW.argtypes = (wintypes.LPCWSTR, wintypes.HINSTANCE)
        user32.IsWindow.argtypes = (wintypes.HWND,)
        try:
            user32.RegisterTouchWindow.argtypes = (wintypes.HWND, wintypes.ULONG)
            user32.RegisterTouchWindow.restype = wintypes.BOOL
            user32.CloseTouchInputHandle.argtypes = (wintypes.HANDLE,)
            user32.CloseTouchInputHandle.restype = wintypes.BOOL
            user32.UnregisterTouchWindow.argtypes = (wintypes.HWND,)
            user32.UnregisterTouchWindow.restype = wintypes.BOOL
        except AttributeError:
            pass
        user32.GetMessageW.argtypes = (ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.UINT)
        user32.TranslateMessage.argtypes = (ctypes.c_void_p,)
        user32.DispatchMessageW.argtypes = (ctypes.c_void_p,)
        user32.DispatchMessageW.restype = lresult
        gdi32.SetBkMode.argtypes = (wintypes.HDC, ctypes.c_int)
        gdi32.SetTextColor.argtypes = (wintypes.HDC, wintypes.COLORREF)
        gdi32.DeleteObject.argtypes = (wintypes.HGDIOBJ,)
        user32.EnumDisplayMonitors.argtypes = (wintypes.HDC, ctypes.c_void_p, ctypes.c_void_p, wintypes.LPARAM)
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        gdi32.CreateFontW.restype = wintypes.HFONT
        gdi32.SelectObject.restype = wintypes.HGDIOBJ
        gdi32.SelectObject.argtypes = (wintypes.HDC, wintypes.HGDIOBJ)
        gdi32.GetStockObject.restype = wintypes.HGDIOBJ
        try:
            user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
            user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
        except AttributeError:
            pass

        class PAINTSTRUCT(ctypes.Structure):
            _fields_ = [("hdc", wintypes.HDC), ("fErase", wintypes.BOOL), ("rcPaint", wintypes.RECT),
                        ("fRestore", wintypes.BOOL), ("fIncUpdate", wintypes.BOOL),
                        ("rgbReserved", ctypes.c_byte * 32)]

        wndproc_type = ctypes.WINFUNCTYPE(lresult, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        monitor_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC,
                                               ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)

        class WNDCLASSW(ctypes.Structure):
            _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", wndproc_type), ("cbClsExtra", ctypes.c_int),
                        ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE),
                        ("hIcon", wintypes.HICON), ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                        ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]

        black = gdi32.GetStockObject(BLACK_BRUSH)

        def cover_whole_desktop(hwnd) -> None:
            # 全部のモニターを合わせた物理座標 (DPI が混在する環境や VD 仮想モニター追加でもすき間を作らない)
            rect = all_monitors_virtual_rect()
            if rect is not None:
                x, y, w, h = rect
            else:
                x, y = user32.GetSystemMetrics(SM_XVIRTUALSCREEN), user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
                w, h = user32.GetSystemMetrics(SM_CXVIRTUALSCREEN), user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)
            user32.SetWindowPos(hwnd, HWND_TOPMOST, x, y, w, h, SWP_NOACTIVATE | SWP_SHOWWINDOW)

        def paint(hwnd) -> None:
            ps = PAINTSTRUCT()
            hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
            try:
                user32.FillRect(hdc, ctypes.byref(ps.rcPaint), black)
                gdi32.SetBkMode(hdc, TRANSPARENT)
                gdi32.SetTextColor(hdc, 0x00A0A0A0)
                font = gdi32.CreateFontW(-28, 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 4, 0, "Yu Gothic UI")
                old = gdi32.SelectObject(hdc, font) if font else None

                # モニターごとに、その中央に文字を出す
                def on_monitor(_hmon, _hdc, rect_ptr, _data):
                    rect = wintypes.RECT(rect_ptr.contents.left, rect_ptr.contents.top,
                                         rect_ptr.contents.right, rect_ptr.contents.bottom)
                    user32.DrawTextW(hdc, self.text, -1, ctypes.byref(rect),
                                     DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
                    return True

                user32.EnumDisplayMonitors(hdc, None, monitor_proc_type(on_monitor), 0)
                if font:
                    gdi32.SelectObject(hdc, old)
                    gdi32.DeleteObject(font)
            finally:
                user32.EndPaint(hwnd, ctypes.byref(ps))

        def wndproc(hwnd, msg, wparam, lparam):
            if msg == MSG_SHOW:
                cover_whole_desktop(hwnd)
                user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
                user32.InvalidateRect(hwnd, None, True)
                user32.SetTimer(hwnd, RAISE_TIMER_ID, RAISE_INTERVAL_MS, None)
                return 0
            if msg == MSG_HIDE:
                user32.KillTimer(hwnd, RAISE_TIMER_ID)
                user32.ShowWindow(hwnd, SW_HIDE)
                return 0
            if msg == MSG_QUIT:
                user32.KillTimer(hwnd, RAISE_TIMER_ID)
                user32.DestroyWindow(hwnd)
                return 0
            if msg == WM_TIMER and wparam == RAISE_TIMER_ID:
                # ほかの「いちばん手前」のウィンドウ (タスクバーなど) より手前に出し直す
                cover_whole_desktop(hwnd)
                return 0
            if msg == WM_DISPLAYCHANGE:
                cover_whole_desktop(hwnd)
                user32.InvalidateRect(hwnd, None, True)
                return 0
            if msg in (WM_CLOSE,) or (msg == WM_SYSCOMMAND and (wparam & 0xFFF0) == SC_CLOSE):
                return 0  # Alt+F4 などでは閉じない
            if msg == WM_QUERYENDSESSION:
                return 1  # サインアウト・シャットダウンは止めない (貸し手の非常時の止め方)
            if msg == WM_MOUSEACTIVATE:
                return MA_NOACTIVATE
            if msg == WM_TOUCH:
                try:
                    user32.CloseTouchInputHandle(wintypes.HANDLE(lparam))
                except Exception:  # noqa: BLE001
                    pass
                return 0
            if msg in TOUCH_ABSORB_MESSAGES:
                return 0
            if msg == WM_SETCURSOR:
                user32.SetCursor(None)  # マウスのカーソルも隠す
                return 1
            if msg == WM_ERASEBKGND:
                return 1
            if msg == WM_PAINT:
                paint(hwnd)
                return 0
            if msg == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        wndproc_ref = self._wndproc_ref = wndproc_type(wndproc)  # クラスを消すまで参照を持つ
        hinst = kernel32.GetModuleHandleW(None)
        class_name = f"{CLASS_NAME}-{os.getpid()}-{next(_class_ids)}"
        wc = WNDCLASSW()
        wc.lpfnWndProc = wndproc_ref
        wc.hInstance = hinst
        wc.hbrBackground = black
        wc.lpszClassName = class_name
        if not user32.RegisterClassW(ctypes.byref(wc)):
            raise OSError(f"RegisterClassW に失敗しました ({kernel32.GetLastError()})")
        hwnd = 0
        try:
            hwnd = user32.CreateWindowExW(
                WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE, class_name, "Geaspec", WS_POPUP,
                0, 0, 1, 1, None, None, hinst, None,
            )
            if not hwnd:
                raise OSError(f"CreateWindowExW に失敗しました ({kernel32.GetLastError()})")
            try:
                user32.RegisterTouchWindow(hwnd, 0)
            except Exception:  # noqa: BLE001
                pass
            self._hwnd = hwnd
            self._thread_ready.set()
            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            self._hwnd = 0
            if hwnd and user32.IsWindow(hwnd):
                try:
                    user32.UnregisterTouchWindow(hwnd)
                except Exception:  # noqa: BLE001
                    pass
                user32.DestroyWindow(hwnd)
            user32.UnregisterClassW(class_name, hinst)
            del wndproc_ref
