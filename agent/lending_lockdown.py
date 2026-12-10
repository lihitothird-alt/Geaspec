"""貸し出し中のデスクトップ抜け道対策 (explorer.exe の安全な停止・回復、トースト抑止、タッチ吸い取り、ショートカット判定)。

安全最優先の設計原則:
- HKLM レジストリは一切書き換えない (AutoRestartShell は書き換えず、正規終了 0x5B4 と非表示フォールバックのみ)。
- explorer.exe / Taskmgr.exe の判定・操作は「現在の Windows セッション」のみに限定する (他セッション・他ユーザーには一切触らない)。
- explorer.exe を強制終了 (terminate / kill) しない。
- ロックファイル・バックアップファイルはすべて flush + fsync してから os.replace で原子的書き込みする。
- 復元処理 (restore) は、ロックファイルが存在すれば中身が壊れていても無条件に全部 (タスクバー再表示・explorer 起動・RunOnce 削除) を戻す。
- 同時回復 (非常停止・片づけ・親監視ガード・起動時回復) はプロセス間ロックで直列化し、競合を防ぐ。
"""

from __future__ import annotations

import atexit
import ctypes
import datetime as dt
import json
import logging
import os
import subprocess
import sys
import threading
import time
import uuid
import weakref
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Iterator, Protocol

import psutil

if sys.platform == "win32":
    import msvcrt
    import winreg
else:  # Linux / macOS でもテスト・import できるようにする
    msvcrt = None  # type: ignore[assignment]
    winreg = None  # type: ignore[assignment]
    try:
        import fcntl
    except ImportError:  # pragma: no cover
        fcntl = None  # type: ignore[assignment]

log = logging.getLogger("GeaspecAgent")

# Win32 定数
WM_CLOSE = 0x0010
WM_MOUSEACTIVATE = 0x0021
MA_NOACTIVATE = 3
WM_NCDESTROY = 0x0082
WM_TOUCH = 0x0240
WM_POINTERUPDATE = 0x0245
WM_POINTERDOWN = 0x0246
WM_POINTERUP = 0x0247
WM_POINTERENTER = 0x0249
WM_POINTERLEAVE = 0x024A
WM_POINTERCAPTURECHANGED = 0x024C
# タスクバーの Ctrl+Shift+右クリック「エクスプローラーの終了」と同じ内部終了メッセージ (WM_USER + 436)
WM_EXIT_EXPLORER = 0x05B4
SW_HIDE = 0
SW_SHOW = 5
GWLP_WNDPROC = -4
SYNCHRONIZE = 0x00100000
WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 0x00000102
ERROR_ACCESS_DENIED = 5
ERROR_INVALID_PARAMETER = 87

RUNONCE_KEY = r"Software\Microsoft\Windows\CurrentVersion\RunOnce"
RUNONCE_VALUE_NAME = "GeaspecExplorerRecover"
EXPLORER_LOCK_FILENAME = "explorer_lock.json"
RECOVERY_LOCK_FILENAME = "lockdown_recover.lock"

PUSH_NOTIFICATIONS_KEY = r"Software\Microsoft\Windows\CurrentVersion\PushNotifications"
TOAST_ENABLED_VALUE = "ToastEnabled"
TOAST_BACKUP_FILENAME = "toast_backup.json"
_NOT_SET = "__geaspec_not_set__"

VD_STREAMER_SETTINGS_DEFAULT = Path(r"C:\ProgramData\Virtual Desktop\StreamerSettings.json")

# シェル脱出に使われる仮想キーコード
VK_TAB = 0x09
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12  # Alt
VK_ESCAPE = 0x1B
VK_SPACE = 0x20
VK_LWIN = 0x5B
VK_RWIN = 0x5C
VK_APPS = 0x5D
VK_F4 = 0x73
VK_LSHIFT, VK_RSHIFT = 0xA0, 0xA1
VK_LCONTROL, VK_RCONTROL = 0xA2, 0xA3
VK_LMENU, VK_RMENU = 0xA4, 0xA5
LLKHF_ALTDOWN = 0x20

CTRL_VKS = frozenset({VK_CONTROL, VK_LCONTROL, VK_RCONTROL})
ALT_VKS = frozenset({VK_MENU, VK_LMENU, VK_RMENU})
SHIFT_VKS = frozenset({VK_SHIFT, VK_LSHIFT, VK_RSHIFT})
WIN_VKS = frozenset({VK_LWIN, VK_RWIN})
TOUCH_ABSORB_MESSAGES = frozenset({
    WM_POINTERUPDATE,
    WM_POINTERDOWN,
    WM_POINTERUP,
    WM_POINTERENTER,
    WM_POINTERLEAVE,
    WM_POINTERCAPTURECHANGED,
})


def is_shell_escape_key(
    vk: int,
    flags: int = 0,
    *,
    ctrl_down: bool = False,
    alt_down: bool = False,
    shift_down: bool = False,
    win_down: bool = False,
) -> bool:
    """スタートメニューやタスク切替など、貸し出し画面の外に出るキー操作かを判定する。

    `LLKHF_INJECTED` (Virtual Desktop の `SendInput` 経由) かどうかは見ず、
    物理キーボードでも VD 経由でも同じように遮断対象にする。
    """
    if vk in (VK_LWIN, VK_RWIN, VK_APPS):
        return True
    if win_down:
        return True
    effective_alt = alt_down or bool(flags & LLKHF_ALTDOWN)
    if effective_alt and vk in (VK_TAB, VK_ESCAPE, VK_F4, VK_SPACE):
        return True
    if ctrl_down and vk == VK_ESCAPE:
        # Ctrl+Esc (スタートメニュー) および Ctrl+Shift+Esc (タスクマネージャー)
        return True
    return False


def _read_json(path: Path) -> dict:
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8-sig") or "{}")
    return data if isinstance(data, dict) else {}


def _write_json_durable(path: Path, data: dict) -> None:
    """電源断でも破損しないよう flush + fsync してから os.replace で原子的置換する。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.geaspec-tmp")
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# セッション ID・マルチモニター仮想矩形・タッチ吸い取り (Win32 共通ヘルパー)
# ---------------------------------------------------------------------------


def pid_session_id(pid: int) -> int | None:
    """指定 PID が属する Windows セッション ID を返す。取得できなければ None。"""
    if sys.platform != "win32" or pid <= 0:
        return None
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.ProcessIdToSessionId.argtypes = (wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
    kernel32.ProcessIdToSessionId.restype = wintypes.BOOL
    sid = wintypes.DWORD()
    if not kernel32.ProcessIdToSessionId(wintypes.DWORD(pid), ctypes.byref(sid)):
        return None
    return int(sid.value)


def current_session_id() -> int | None:
    """このプロセス自身の Windows セッション ID を返す。"""
    return pid_session_id(os.getpid())


def current_session_pids_by_name(
    names: tuple[str, ...] | set[str],
    *,
    session_id_fn: Callable[[int], int | None] = pid_session_id,
    my_session_fn: Callable[[], int | None] = current_session_id,
    process_iter_fn: Callable = psutil.process_iter,
) -> list[int]:
    """現在の Windows セッションで動いている指定プロセス名の PID 一覧 (他セッションは絶対に除外)。"""
    wanted = {n.lower() for n in names}
    my_sid = my_session_fn()
    if my_sid is None:
        return []
    found: list[int] = []
    for proc in process_iter_fn(["pid", "name"]):
        try:
            info = getattr(proc, "info", proc)
            name = (info.get("name") or "").lower()
            pid = int(info.get("pid") or 0)
        except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError, TypeError):
            continue
        if not pid or name not in wanted:
            continue
        if session_id_fn(pid) == my_sid:
            found.append(pid)
    return found


def all_monitors_virtual_rect() -> tuple[int, int, int, int] | None:
    """全モニターの物理座標を合わせた外接矩形 (x, y, width, height) を返す。

    DPI スケールが異なるモニター混在時 (本体 150% + VD 仮想モニター 100% 等) でも、
    EnumDisplayMonitors の実モニター矩形の和集合を使うことで覆いのすき間を防ぐ。
    """
    if sys.platform != "win32":
        return None
    try:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        rects: list[tuple[int, int, int, int]] = []
        monitor_proc = ctypes.WINFUNCTYPE(
            wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
        )

        def on_monitor(_hmon, _hdc, rect_ptr, _data):
            r = rect_ptr.contents
            rects.append((int(r.left), int(r.top), int(r.right), int(r.bottom)))
            return True

        user32.EnumDisplayMonitors(None, None, monitor_proc(on_monitor), 0)
        if rects:
            left = min(r[0] for r in rects)
            top = min(r[1] for r in rects)
            right = max(r[2] for r in rects)
            bottom = max(r[3] for r in rects)
            if right > left and bottom > top:
                return left, top, right - left, bottom - top
        x, y = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)
        w, hgt = user32.GetSystemMetrics(78), user32.GetSystemMetrics(79)
        if w > 0 and hgt > 0:
            return int(x), int(y), int(w), int(hgt)
    except Exception:  # noqa: BLE001
        return None
    return None


def enable_per_monitor_dpi_awareness() -> None:
    """プロセス全体を Per-Monitor DPI Aware V2 に設定し、混在 DPI モニターでの覆いのズレを防ぐ。"""
    if sys.platform != "win32":
        return
    try:
        user32 = ctypes.windll.user32
        user32.SetProcessDpiAwarenessContext.argtypes = (ctypes.c_void_p,)
        user32.SetProcessDpiAwarenessContext.restype = ctypes.c_bool
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except Exception:  # noqa: BLE001
        pass
    for level in (2, 1):  # PROCESS_PER_MONITOR_DPI_AWARE -> PROCESS_SYSTEM_DPI_AWARE
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(level)
            return
        except Exception:  # noqa: BLE001
            continue


# WM_NCDESTROY 中などコールバック実行中に GC で解放するとアクセス違反になるため安全に保持する
_retired_wndproc_refs: list[object] = []


class WindowTouchShield:
    """任意の Win32 ウィンドウ (Tkinter CoverWindow / Canvas 等) にタッチ入力の吸い取りを組み込む。

    1. RegisterTouchWindow(hwnd, 0) を呼び、WM_TOUCH を受け取れるようにする。
    2. 64bit 安全な SetWindowLongPtrW で WndProc をサブクラス化し、WM_TOUCH (CloseTouchInputHandle で解放)・
       WM_POINTER*・WM_MOUSEACTIVATE を吸い取る。
    3. 終了時のアクセス違反を防ぐため:
       - 通常終了は root.destroy() の前に明示的に uninstall() で元の WndProc へ戻してから解放する。
       - 仮に uninstall() 前にウィンドウが破棄されても WM_NCDESTROY で元の WndProc へ戻し、
         コールバック実行中は参照を _retired_wndproc_refs に残して GC 解放させない。
    """

    def __init__(self) -> None:
        self.hwnd: int = 0
        self.installed: bool = False
        self.touch_registered: bool = False
        self._orig_wndproc: int = 0
        self._subclass_ref = None  # GC 防止
        self._in_callback: int = 0

    def install(self, hwnd: int) -> bool:
        if sys.platform != "win32" or not hwnd or self.installed:
            return self.installed
        try:
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            lresult = ctypes.c_ssize_t
            wndproc_t = ctypes.WINFUNCTYPE(lresult, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

            # RegisterTouchWindow / CloseTouchInputHandle
            user32.RegisterTouchWindow.argtypes = (wintypes.HWND, wintypes.ULONG)
            user32.RegisterTouchWindow.restype = wintypes.BOOL
            user32.CloseTouchInputHandle.argtypes = (wintypes.HANDLE,)
            user32.CloseTouchInputHandle.restype = wintypes.BOOL
            self.touch_registered = bool(user32.RegisterTouchWindow(wintypes.HWND(hwnd), 0))

            # 64-bit safe SetWindowLongPtrW / CallWindowProcW
            set_long = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
            set_long.argtypes = (wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t)
            set_long.restype = ctypes.c_ssize_t
            user32.CallWindowProcW.argtypes = (
                ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
            )
            user32.CallWindowProcW.restype = lresult

            orig_box = [0]

            def wndproc(h, msg, wp, lp):
                self._in_callback += 1
                try:
                    if msg == WM_TOUCH:
                        try:
                            user32.CloseTouchInputHandle(wintypes.HANDLE(lp))
                        except Exception:  # noqa: BLE001
                            pass
                        return 0
                    if msg in TOUCH_ABSORB_MESSAGES:
                        return 0
                    if msg == WM_MOUSEACTIVATE:
                        return MA_NOACTIVATE
                    if msg == WM_NCDESTROY:
                        # 最後のメッセージ: 元の WndProc に戻し、コールバック参照は実行終了まで絶対に解放しない
                        orig = orig_box[0]
                        if orig:
                            try:
                                set_long(wintypes.HWND(h), GWLP_WNDPROC, ctypes.c_ssize_t(orig))
                            except Exception:  # noqa: BLE001
                                pass
                        if self._subclass_ref is not None:
                            _retired_wndproc_refs.append(self._subclass_ref)
                        self.installed = False
                        self.touch_registered = False
                        self._orig_wndproc = 0
                        self.hwnd = 0
                        return user32.CallWindowProcW(orig, h, msg, wp, lp)
                    return user32.CallWindowProcW(orig_box[0], h, msg, wp, lp)
                finally:
                    self._in_callback -= 1

            cb = wndproc_t(wndproc)
            cb_addr = ctypes.cast(cb, ctypes.c_void_p).value or 0
            if not cb_addr:
                return False
            prev = set_long(wintypes.HWND(hwnd), GWLP_WNDPROC, ctypes.c_ssize_t(cb_addr))
            if not prev:
                return False
            orig_box[0] = int(prev)
            self._orig_wndproc = int(prev)
            self._subclass_ref = cb
            self.hwnd = int(hwnd)
            self.installed = True
            return True
        except Exception as exc:  # noqa: BLE001
            log.debug("タッチ吸い取りの組み込みに失敗: %s", exc)
            return False

    def uninstall(self) -> None:
        """ウィンドウ破棄前 (root.destroy() より前) に元の WndProc へ安全に戻す。"""
        if not self.installed:
            return
        hwnd = self.hwnd
        orig = self._orig_wndproc
        was_touch = self.touch_registered
        ref = self._subclass_ref
        self.installed = False
        self.touch_registered = False
        self._orig_wndproc = 0
        self.hwnd = 0
        try:
            if sys.platform == "win32" and hwnd:
                from ctypes import wintypes

                user32 = ctypes.WinDLL("user32", use_last_error=True)
                set_long = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
                set_long.argtypes = (wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t)
                set_long.restype = ctypes.c_ssize_t
                if orig:
                    set_long(wintypes.HWND(hwnd), GWLP_WNDPROC, ctypes.c_ssize_t(orig))
                if was_touch:
                    user32.UnregisterTouchWindow.argtypes = (wintypes.HWND,)
                    user32.UnregisterTouchWindow.restype = wintypes.BOOL
                    user32.UnregisterTouchWindow(wintypes.HWND(hwnd))
        except Exception:  # noqa: BLE001
            pass
        finally:
            if self._in_callback > 0 and ref is not None:
                # もしコールバック実行中に呼ばれた場合でも、スタック上の関数ポインタを GC させない
                _retired_wndproc_refs.append(ref)
            self._subclass_ref = None


# ---------------------------------------------------------------------------
# プロセス間・スレッド間の回復直列化ロック
# ---------------------------------------------------------------------------


_recovery_thread_lock = threading.RLock()
_recovery_held = threading.local()


@contextmanager
def recovery_mutex(home: Path, timeout: float = 10.0) -> Iterator[None]:
    """複数スレッド・複数プロセス (非常停止・片づけ・見張り役) の同時回復を 1 つずつ直列化する。

    - 同一スレッドからの再入 (recover_lockdown -> ExplorerLock.restore) はファイルロックを二重取得しない。
    - ロックファイルを作成・オープンできない OSError が起きても復元全体を止めず、警告を出してロックなしで続行する。
    """
    lock_path = (home / RECOVERY_LOCK_FILENAME).resolve(strict=False)
    held: set[Path] = getattr(_recovery_held, "paths", None)
    if held is None:
        held = set()
        _recovery_held.paths = held
    if lock_path in held:
        yield
        return
    with _recovery_thread_lock:
        fh = None
        locked = False
        try:
            try:
                lock_path.parent.mkdir(parents=True, exist_ok=True)
                fh = lock_path.open("a+b")
            except OSError as exc:
                log.warning("回復ロックファイルを開けないためロックなしで復元を続行します (%s): %s", lock_path, exc)
                fh = None
            if fh is not None:
                deadline = time.monotonic() + max(0.1, timeout)
                while True:
                    try:
                        if sys.platform == "win32" and msvcrt is not None:
                            fh.seek(0)
                            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                        elif fcntl is not None:
                            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            log.warning("回復ロックの待機がタイムアウトしたため続行します: %s", lock_path)
                            break
                        time.sleep(0.05)
            held.add(lock_path)
            try:
                yield
            finally:
                held.discard(lock_path)
        finally:
            if fh is not None:
                if locked:
                    try:
                        if sys.platform == "win32" and msvcrt is not None:
                            fh.seek(0)
                            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                        elif fcntl is not None:
                            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
                try:
                    fh.close()
                except OSError:
                    pass


# ---------------------------------------------------------------------------
# 既に開いているタスクマネージャーを閉じる (現在のセッションのみ)
# ---------------------------------------------------------------------------


def close_current_session_task_manager(
    *,
    dry_run: bool = False,
    pids_fn: Callable[[tuple[str, ...]], list[int]] | None = None,
    post_close_fn: Callable[[list[int]], int] | None = None,
) -> list[str]:
    """貸し出し開始前に既に開いている Taskmgr.exe (現在のセッションのみ) を閉じる。"""
    pids = (pids_fn or current_session_pids_by_name)(("Taskmgr.exe",))
    if not pids:
        return []
    if dry_run:
        log.info("[dry-run] 既に開いているタスクマネージャーを閉じます: pids=%s", pids)
        return []
    if post_close_fn is not None:
        try:
            post_close_fn(pids)
        except Exception as exc:  # noqa: BLE001
            return [f"タスクマネージャーを閉じられませんでした: {exc}"]
        return []
    errors: list[str] = []
    procs = []
    for pid in pids:
        try:
            p = psutil.Process(pid)
            p.terminate()
            procs.append(p)
        except psutil.NoSuchProcess:
            pass
        except psutil.AccessDenied:
            # 管理者昇格で開かれた Taskmgr.exe は非管理者から閉じられない (警告のみ)
            errors.append(f"既に開いているタスクマネージャー (pid={pid}) を閉じられませんでした (管理者権限で起動中)")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"タスクマネージャー (pid={pid}) を閉じられませんでした: {exc}")
    if procs:
        _, alive = psutil.wait_procs(procs, timeout=2.0)
        for p in alive:
            try:
                p.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
    if procs:
        log.info("既に開いていたタスクマネージャーを閉じました (pids=%s)", [p.pid for p in procs])
    return errors


# ---------------------------------------------------------------------------
# 貸し出し中のブラウザ起動抑止 (現在セッションのみ・OS 設定やレジストリは一切変更しない)
# ---------------------------------------------------------------------------

# 貸し出し中に閉じるデスクトップブラウザの実行ファイル名 (小文字比較・完全一致)。
# msedgewebview2.exe / steamwebhelper.exe / vrwebhelper.exe は VD・Steam・SteamVR 等の
# 内部コンポーネントなので絶対に対象外とする。
BROWSER_PROCESS_NAMES: tuple[str, ...] = (
    "chrome.exe",
    "msedge.exe",
    "firefox.exe",
    "brave.exe",
    "opera.exe",
    "vivaldi.exe",
    "arc.exe",
    "chromium.exe",
    "waterfox.exe",
    "librewolf.exe",
    "floorp.exe",
    "zen.exe",
    "thorium.exe",
    "iexplore.exe",
)
BROWSER_EXCLUDED_NAMES: frozenset[str] = frozenset({
    "msedgewebview2.exe",
    "steamwebhelper.exe",
    "vrwebhelper.exe",
    "explorer.exe",
    "python.exe",
    "pythonw.exe",
    "orca.exe",
})
BROWSER_BLOCKED_MESSAGE = "この PC ではブラウザは開けません"


@dataclass(frozen=True)
class BrowserProcess:
    """検出したブラウザプロセスの識別情報 (PID 再利用による誤操作防止用)。"""

    pid: int
    name: str
    create_time: float


def is_blocked_browser_name(
    name: str,
    browser_names: Iterable[str] = BROWSER_PROCESS_NAMES,
) -> bool:
    """プロセス名が貸し出し中に閉じるべきブラウザか判定する (msedgewebview2.exe 等は必ず除外)。"""
    low = str(name or "").strip().lower()
    if not low or low in BROWSER_EXCLUDED_NAMES:
        return False
    wanted = {str(n).strip().lower() for n in browser_names}
    return low in wanted


def current_session_browser_procs(
    browser_names: Iterable[str] = BROWSER_PROCESS_NAMES,
    *,
    session_id_fn: Callable[[int], int | None] = pid_session_id,
    my_session_fn: Callable[[], int | None] = current_session_id,
    process_iter_fn: Callable = psutil.process_iter,
) -> list[BrowserProcess]:
    """現在の Windows セッションで動いている対象ブラウザの識別情報一覧を返す。

    create_time を取得できないプロセスは PID 再利用の照合ができないためフェイルクローズで除外する。
    """
    wanted = {str(n).strip().lower() for n in browser_names} - BROWSER_EXCLUDED_NAMES
    if not wanted:
        return []
    my_sid = my_session_fn()
    if my_sid is None:
        return []
    own_pid = os.getpid()
    found: list[BrowserProcess] = []
    for proc in process_iter_fn(["pid", "name", "create_time"]):
        try:
            info = getattr(proc, "info", proc)
            name = str(info.get("name") or "")
            pid = int(info.get("pid") or 0)
            ct = info.get("create_time")
        except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError, TypeError):
            continue
        if not pid or pid == own_pid or ct is None:
            continue
        try:
            create_time = float(ct)
        except (TypeError, ValueError):
            continue
        low = name.strip().lower()
        if low not in wanted or low in BROWSER_EXCLUDED_NAMES:
            continue
        if session_id_fn(pid) == my_sid:
            found.append(BrowserProcess(pid=pid, name=name, create_time=create_time))
    return found


class BrowserBackend(Protocol):
    """ブラウザ検出・終了操作の差し替え口 (本番は WindowsBrowserBackend、テストはモック)。"""

    def find_browsers(self) -> list[BrowserProcess]: ...
    def post_close(self, targets: list[BrowserProcess]) -> int: ...
    def wait_exit(self, targets: list[BrowserProcess], timeout: float) -> list[BrowserProcess]: ...
    def terminate_pids(
        self, targets: list[BrowserProcess], *, kill_timeout: float
    ) -> tuple[list[BrowserProcess], list[BrowserProcess], list[str]]: ...


class WindowsBrowserBackend:
    """Windows 実機向けの現在セッション限定ブラウザ終了バックエンド。

    PID 再利用 (TOCTOU) で別プロセス・他セッション・msedgewebview2.exe 等を誤操作しないよう、
    post_close / wait_exit / terminate / kill の各直前に必ず
    「現在セッション ID 一致」「create_time 一致」「対象ブラウザ名一致」を再検証する (フェイルクローズ)。
    """

    CREATE_TIME_TOLERANCE_SEC = 1e-3

    def __init__(
        self,
        browser_names: Iterable[str] = BROWSER_PROCESS_NAMES,
        *,
        session_id_fn: Callable[[int], int | None] = pid_session_id,
        my_session_fn: Callable[[], int | None] = current_session_id,
        process_iter_fn: Callable = psutil.process_iter,
        process_factory: Callable[[int], psutil.Process] = psutil.Process,
        wait_procs_fn: Callable = psutil.wait_procs,
        enum_windows_fn: Callable[[], list[tuple[int, int, bool]]] | None = None,
        post_message_fn: Callable[[int], bool] | None = None,
    ) -> None:
        self.browser_names = tuple(browser_names)
        self._session_id_fn = session_id_fn
        self._my_session_fn = my_session_fn
        self._process_iter_fn = process_iter_fn
        self._process_factory = process_factory
        self._wait_procs_fn = wait_procs_fn
        self._enum_windows_fn = enum_windows_fn
        self._post_message_fn = post_message_fn

    def _verify_live_process(self, target: BrowserProcess) -> tuple[psutil.Process | None, str]:
        """target がいまも現在セッションの同一ブラウザプロセスかを再検証する。

        返り値: (proc, "ok") / (None, "access_denied") / (None, "mismatch")。
        """
        my_sid = self._my_session_fn()
        if my_sid is None or target.pid <= 0 or target.pid == os.getpid():
            return None, "mismatch"
        if self._session_id_fn(target.pid) != my_sid:
            return None, "mismatch"
        try:
            proc = self._process_factory(target.pid)
            actual_name = str(proc.name() or "")
            actual_ct = proc.create_time()
        except psutil.NoSuchProcess:
            return None, "mismatch"
        except psutil.AccessDenied:
            return None, "access_denied"
        except (OSError, ValueError, TypeError):
            return None, "mismatch"
        if actual_ct is None:
            return None, "mismatch"
        try:
            if abs(float(actual_ct) - float(target.create_time)) > self.CREATE_TIME_TOLERANCE_SEC:
                return None, "mismatch"
        except (TypeError, ValueError):
            return None, "mismatch"
        if not is_blocked_browser_name(actual_name, self.browser_names):
            return None, "mismatch"
        return proc, "ok"

    def find_browsers(self) -> list[BrowserProcess]:
        return current_session_browser_procs(
            self.browser_names,
            session_id_fn=self._session_id_fn,
            my_session_fn=self._my_session_fn,
            process_iter_fn=self._process_iter_fn,
        )

    def _iter_visible_top_windows(self) -> list[tuple[int, int]]:
        """可視トップレベルウィンドウの (hwnd, pid) 一覧を返す。"""
        if self._enum_windows_fn is not None:
            return [(int(hwnd), int(pid)) for hwnd, pid, visible in self._enum_windows_fn() if visible]
        if sys.platform != "win32":
            return []
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.IsWindowVisible.argtypes = (wintypes.HWND,)
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        windows: list[tuple[int, int]] = []

        def visit(hwnd, _lparam):
            if user32.IsWindowVisible(hwnd):
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value:
                    windows.append((int(hwnd), int(pid.value)))
            return True

        user32.EnumWindows(enum_proc(visit), 0)
        return windows

    def _post_wm_close(self, hwnd: int) -> bool:
        if self._post_message_fn is not None:
            return bool(self._post_message_fn(hwnd))
        if sys.platform != "win32":
            return False
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        user32.PostMessageW.restype = wintypes.BOOL
        return bool(user32.PostMessageW(wintypes.HWND(hwnd), WM_CLOSE, 0, 0))

    def post_close(self, targets: list[BrowserProcess]) -> int:
        """現在のセッションの対象ブラウザが持つ可視トップレベルウィンドウへ WM_CLOSE を送る。"""
        if not targets:
            return 0
        if self._enum_windows_fn is None and sys.platform != "win32":
            return 0
        # my_sid が取得できない場合はフェイルクローズ
        if self._my_session_fn() is None:
            return 0
        verified_by_pid: dict[int, BrowserProcess] = {}
        for target in targets:
            proc, _ = self._verify_live_process(target)
            if proc is not None:
                verified_by_pid[target.pid] = target
        if not verified_by_pid:
            return 0
        sent = 0
        for hwnd, pid in self._iter_visible_top_windows():
            target = verified_by_pid.get(pid)
            if target is None:
                continue
            # PostMessageW の直前にも PID 再利用・セッション一致を再検証する
            proc, _ = self._verify_live_process(target)
            if proc is None:
                continue
            if self._post_wm_close(hwnd):
                sent += 1
        return sent

    def wait_exit(self, targets: list[BrowserProcess], timeout: float) -> list[BrowserProcess]:
        """同一ブラウザプロセスが終了するまで最大 timeout 秒待ち、まだ生きている対象を返す。"""
        if not targets:
            return []
        target_by_pid: dict[int, BrowserProcess] = {}
        procs: list[psutil.Process] = []
        for target in targets:
            proc, _ = self._verify_live_process(target)
            if proc is None:
                continue
            target_by_pid[target.pid] = target
            procs.append(proc)
        if not procs:
            return []
        _, alive_procs = self._wait_procs_fn(procs, timeout=max(0.0, timeout))
        still_alive: list[BrowserProcess] = []
        for proc in alive_procs:
            target = target_by_pid.get(proc.pid)
            if target is None:
                continue
            # wait_procs 後に PID 再利用が起きていれば元のブラウザは終了済みとみなす
            verified, _ = self._verify_live_process(target)
            if verified is not None:
                still_alive.append(target)
        return still_alive

    def terminate_pids(
        self, targets: list[BrowserProcess], *, kill_timeout: float = 1.0
    ) -> tuple[list[BrowserProcess], list[BrowserProcess], list[str]]:
        """検証済みの対象プロセスのみ terminate -> 待機 -> kill する。

        返り値: (終了させた対象, 終了できなかった対象, エラー)。
        PID 再利用・他セッション・除外プロセスは操作せず安全にスキップする。
        """
        closed: list[BrowserProcess] = []
        failed: list[BrowserProcess] = []
        errors: list[str] = []
        terminated: dict[int, tuple[BrowserProcess, psutil.Process]] = {}

        for target in targets:
            proc, status = self._verify_live_process(target)
            if status == "access_denied":
                failed.append(target)
                errors.append(
                    f"ブラウザ (pid={target.pid}) を閉じられませんでした (アクセス拒否・管理者権限で起動中の可能性)"
                )
                continue
            if proc is None:
                # すでに終了済み、または PID 再利用・他セッションのため一切触らない
                continue
            try:
                proc.terminate()
                terminated[target.pid] = (target, proc)
            except psutil.NoSuchProcess:
                pass
            except psutil.AccessDenied:
                failed.append(target)
                errors.append(
                    f"ブラウザ (pid={target.pid}) を閉じられませんでした (アクセス拒否・管理者権限で起動中の可能性)"
                )
            except Exception as exc:  # noqa: BLE001
                failed.append(target)
                errors.append(f"ブラウザ (pid={target.pid}) を閉じられませんでした: {exc}")

        if not terminated:
            return closed, failed, errors

        gone, alive = self._wait_procs_fn([p for _, p in terminated.values()], timeout=max(0.0, kill_timeout))
        for proc in gone:
            entry = terminated.get(proc.pid)
            if entry is not None:
                closed.append(entry[0])
        if not alive:
            return closed, failed, errors

        killed: dict[int, tuple[BrowserProcess, psutil.Process]] = {}
        for proc in alive:
            entry = terminated.get(proc.pid)
            if entry is None:
                continue
            target = entry[0]
            # kill() 直前にも必ず再検証 (terminate -> wait 中の PID 再利用を防ぐ)
            verified, status = self._verify_live_process(target)
            if status == "access_denied":
                failed.append(target)
                errors.append(f"ブラウザ (pid={target.pid}) の強制終了が拒否されました")
                continue
            if verified is None:
                closed.append(target)
                continue
            try:
                verified.kill()
                killed[target.pid] = (target, verified)
            except psutil.NoSuchProcess:
                closed.append(target)
            except psutil.AccessDenied:
                failed.append(target)
                errors.append(f"ブラウザ (pid={target.pid}) の強制終了が拒否されました")
            except Exception as exc:  # noqa: BLE001
                failed.append(target)
                errors.append(f"ブラウザ (pid={target.pid}) の強制終了に失敗しました: {exc}")

        if killed:
            gone2, still_alive = self._wait_procs_fn(
                [p for _, p in killed.values()],
                timeout=min(max(0.0, kill_timeout), 1.0),
            )
            for proc in gone2:
                entry = killed.get(proc.pid)
                if entry is not None:
                    closed.append(entry[0])
            for proc in still_alive:
                entry = killed.get(proc.pid)
                if entry is None:
                    continue
                target = entry[0]
                verified, _ = self._verify_live_process(target)
                if verified is None:
                    closed.append(target)
                else:
                    failed.append(target)
                    errors.append(f"ブラウザ (pid={target.pid}) が終了しませんでした")
        return closed, failed, errors


class BrowserGuard:
    """貸し出し中 (準備から片づけまで)、現在セッションでブラウザが開かれたらすぐ閉じる。

    - レジストリ・既定のアプリ関連付け・ShellExecute フックには一切触れないため、
      非常停止・片づけ・クラッシュ時にも何も壊さず安全に戻る。
    - 準備 (`close_existing`) では、ほかのアプリを閉じる仕組みとそろえて先に WM_CLOSE で正規終了を試し、
      終わらないものだけ終了させる (借り手への通知は出さない)。
    - 監視中 (`start`〜`stop`) に新しくブラウザが起動したら即座に閉じ、`on_blocked` で
      借り手へ「この PC ではブラウザは開けません」と短く知らせる。
    - `mark_released()` はロックを取らず即座に完了し、`terminate_pids()` や通知処理の完了を待たない。
    """

    def __init__(
        self,
        backend: BrowserBackend | None = None,
        *,
        poll_interval: float = 0.25,
        graceful_timeout: float = 5.0,
        kill_timeout: float = 2.0,
        fast_kill_timeout: float = 0.5,
        notify_cooldown: float = 4.0,
        on_blocked: Callable[[list[str]], None] | None = None,
        dry_run: bool = False,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.backend: BrowserBackend = backend or WindowsBrowserBackend()
        self.poll_interval = max(0.05, float(poll_interval))
        self.graceful_timeout = max(0.0, float(graceful_timeout))
        self.kill_timeout = max(0.0, float(kill_timeout))
        self.fast_kill_timeout = max(0.0, float(fast_kill_timeout))
        self.notify_cooldown = max(0.0, float(notify_cooldown))
        self.on_blocked = on_blocked
        self.dry_run = bool(dry_run)
        self.clock = clock
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._released_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_notify_at: float = -1e9
        self._unclosable: set[tuple[int, float]] = set()

    def close_existing(self, *, abort_check: Callable[[], bool] | None = None) -> list[str]:
        """貸し出しの前から動いている現在セッションのブラウザを準備で閉じる (正規終了優先)。"""
        if self._released_event.is_set() or (abort_check is not None and abort_check()):
            return []
        found = self.backend.find_browsers()
        if not found:
            return []
        names = sorted({p.name for p in found}, key=str.lower)
        label = ", ".join(names)
        if self.dry_run:
            log.info("[dry-run] 既に開いているブラウザを閉じます: %s (pids=%s)", label, [p.pid for p in found])
            return []
        try:
            sent = self.backend.post_close(found)
        except Exception as exc:  # noqa: BLE001 - 合図に失敗してもフォールバックで閉じる
            log.warning("ブラウザへ閉じる合図を送れませんでした (%s): %s", label, exc)
            sent = 0
        log.info("貸し出しの準備のため、開いていたブラウザを閉じます (正規の終了・ウィンドウ %d 個に合図): %s", sent, label)
        wait_total = self.graceful_timeout if sent else min(self.graceful_timeout, 0.5)
        alive = list(found)
        deadline = self.clock() + wait_total
        while alive:
            if self._released_event.is_set() or (abort_check is not None and abort_check()):
                return []
            remaining = deadline - self.clock()
            if remaining <= 0:
                alive = self.backend.wait_exit(alive, 0.0)
                break
            alive = self.backend.wait_exit(alive, min(0.25, remaining))
        if not alive:
            log.info("開いていたブラウザが自分で終わりました: %s", label)
            return []
        if self._released_event.is_set() or (abort_check is not None and abort_check()):
            return []
        log.warning("%.1f 秒待ってもブラウザが終わらないため終了します: %s", wait_total, label)
        _, _, errors = self.backend.terminate_pids(alive, kill_timeout=self.kill_timeout)
        return errors

    def check_once(self) -> list[str]:
        """現在セッションで新しく起動したブラウザがあれば即座に閉じる。閉じたプロセス名一覧を返す。"""
        if self._released_event.is_set():
            return []
        found = self.backend.find_browsers()
        with self._lock:
            if self._released_event.is_set():
                return []
            live_keys = {(p.pid, p.create_time) for p in found}
            self._unclosable &= live_keys
            actionable = [p for p in found if (p.pid, p.create_time) not in self._unclosable]
        if not actionable or self._released_event.is_set():
            return []
        names = sorted({p.name for p in actionable}, key=str.lower)
        if self.dry_run:
            log.info("[dry-run] 貸し出し中に起動されたブラウザを閉じます: %s", ", ".join(names))
            return names
        # terminate_pids はロック外で実行する (mark_released / stop を絶対に待たせない)
        closed_targets, failed_targets, errors = self.backend.terminate_pids(
            actionable, kill_timeout=self.fast_kill_timeout
        )
        for err in errors:
            log.warning("%s", err)
        cb: Callable[[list[str]], None] | None = None
        closed_names = sorted({p.name for p in closed_targets}, key=str.lower)
        with self._lock:
            self._unclosable.update((p.pid, p.create_time) for p in failed_targets)
            if closed_names and not self._released_event.is_set():
                log.warning("貸し出し中にブラウザ（%s）が起動されたため閉じました", ", ".join(closed_names))
                now = self.clock()
                if now - self._last_notify_at >= self.notify_cooldown:
                    self._last_notify_at = now
                    cb = self.on_blocked
        if cb is not None and not self._released_event.is_set():
            try:
                cb(closed_names)
            except Exception as exc:  # noqa: BLE001 - 通知に失敗しても監視は止めない
                log.warning("ブラウザ遮断の通知に失敗しました: %s", exc)
        return closed_names

    def _run(self) -> None:
        while not self._stop_event.is_set() and not self._released_event.is_set():
            try:
                self.check_once()
            except Exception as exc:  # noqa: BLE001 - 監視スレッドを落とさない
                log.debug("ブラウザ監視の確認でエラー: %s", exc)
            if self._stop_event.wait(self.poll_interval):
                break

    def start(self) -> bool:
        """貸し出し中のブラウザ監視スレッドを開始する。"""
        with self._lock:
            self._released_event.clear()
            self._unclosable.clear()
            if self.dry_run:
                return False
            if self._thread is not None and self._thread.is_alive():
                return True
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._run, name="geaspec-browser-guard", daemon=True)
            self._thread.start()
            return True

    def is_running(self) -> bool:
        with self._lock:
            return bool(
                self._thread is not None
                and self._thread.is_alive()
                and not self._stop_event.is_set()
                and not self._released_event.is_set()
            )

    def ensure_running(self) -> bool:
        """利用中に監視スレッドが止まっていれば再開する (解除宣言後は絶対に再開しない)。"""
        with self._lock:
            if self._released_event.is_set() or self._stop_event.is_set() or self.dry_run:
                return False
            if self._thread is not None and self._thread.is_alive():
                return True
            return self.start()

    def mark_released(self) -> None:
        """非常停止・片づけ開始時にロックなしで即座に監視を止め、以降ブラウザを閉じないようにする。"""
        self._released_event.set()
        self._stop_event.set()

    def stop(self, timeout: float = 2.0) -> None:
        """ブラウザ監視スレッドを安全に終了する。何度呼んでも・どのスレッドから呼んでも安全。"""
        self.mark_released()
        with self._lock:
            thread = self._thread
        if thread is not None and thread is not threading.current_thread() and timeout > 0:
            thread.join(timeout=timeout)
        with self._lock:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None
            self._unclosable.clear()


# ---------------------------------------------------------------------------
# Virtual Desktop Streamer の「Use touch input」読み取り専用チェック (書き換えない)
# ---------------------------------------------------------------------------


def vd_touch_input_enabled(settings_path: Path | None = None) -> bool | None:
    """Virtual Desktop Streamer の「Use touch input」がオンかを読み取り専用で判定する。

    StreamerSettings.json は規定値 (True) のときキーを省略するため、
    ファイルが存在し JSON 辞書として読めた場合:
      - UseTouchInput が False / 0 -> False (オフ = 安全)
      - UseTouchInput が True / 1 または未記載 -> True (オン = 要設定)
    ファイルが存在しない・壊れている -> None (判定不能)。
    VD の設定ファイルやレジストリには一切書き込まない。
    """
    path = settings_path or VD_STREAMER_SETTINGS_DEFAULT
    if not path.is_file():
        return None
    try:
        data = _read_json(path)
    except (OSError, ValueError):
        return None
    if not data:
        return None
    for key, val in data.items():
        if key.lower() == "usetouchinput":
            if isinstance(val, bool):
                return val
            if isinstance(val, (int, float)):
                return bool(val)
            if isinstance(val, str):
                return val.strip().lower() not in ("false", "0", "no", "off")
            return True
    # StreamerSettings.json に UseTouchInput が無ければ VD の既定値 (オン)
    return True


# ---------------------------------------------------------------------------
# 貸し出し中の Windows トースト通知抑止 (HKCU のみ・必ず復元)
# ---------------------------------------------------------------------------


class ToastBackend(Protocol):
    def get_toast_enabled(self) -> int | None: ...
    def set_toast_enabled(self, value: int | None) -> None: ...


class WindowsToastBackend:
    """HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\PushNotifications\\ToastEnabled を読み書きする。"""

    def get_toast_enabled(self) -> int | None:
        if winreg is None:
            return None
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, PUSH_NOTIFICATIONS_KEY) as key:
                val, _ = winreg.QueryValueEx(key, TOAST_ENABLED_VALUE)
                return int(val)
        except (OSError, TypeError, ValueError):
            return None

    def set_toast_enabled(self, value: int | None) -> None:
        if winreg is None:
            return
        if value is None:
            try:
                with winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER, PUSH_NOTIFICATIONS_KEY, 0, winreg.KEY_SET_VALUE
                ) as key:
                    winreg.DeleteValue(key, TOAST_ENABLED_VALUE)
            except FileNotFoundError:
                pass
            return
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, PUSH_NOTIFICATIONS_KEY) as key:
            winreg.SetValueEx(key, TOAST_ENABLED_VALUE, 0, winreg.REG_DWORD, int(value))


class ToastGuard:
    """貸し出し中だけ Windows のトースト通知 (HKCU\\...\\ToastEnabled=0) を止め、終了時に必ず戻す。

    HKCU のみ変更するため標準ユーザー権限で動作する。バックアップは fsync 付きで保存し、
    バックアップファイルが壊れていても ToastEnabled=1 へ安全側で復元する。
    """

    def __init__(self, home: Path, backend: ToastBackend | None = None) -> None:
        self.home = home
        self.backup = home / TOAST_BACKUP_FILENAME
        self.backend: ToastBackend = backend or WindowsToastBackend()
        self._lock = threading.RLock()

    def apply(self) -> list[str]:
        with self._lock:
            try:
                if not self.backup.exists():
                    orig = self.backend.get_toast_enabled()
                    _write_json_durable(self.backup, {"original": _NOT_SET if orig is None else orig})
                self.backend.set_toast_enabled(0)
                log.info("貸し出し中のため Windows のトースト通知を止めました")
                return []
            except OSError as exc:
                return [f"トースト通知を止められませんでした: {exc}"]

    def restore(self) -> list[str]:
        with self._lock:
            if not self.backup.exists():
                return []
            try:
                try:
                    data = _read_json(self.backup)
                    orig = data.get("original", 1)
                except (OSError, ValueError):
                    # 壊れていた場合は安全側 (通知オン = 1) に戻す
                    orig = 1
                if orig == _NOT_SET:
                    self.backend.set_toast_enabled(None)
                else:
                    self.backend.set_toast_enabled(int(orig))
                try:
                    self.backup.unlink()
                except FileNotFoundError:
                    pass
                log.info("Windows のトースト通知設定を元に戻しました")
                return []
            except (OSError, ValueError, TypeError) as exc:
                return [f"トースト通知設定を元に戻せませんでした: {exc}"]


# ---------------------------------------------------------------------------
# explorer.exe 停止・回復 (HKLM 不使用・現在セッション限定・強制終了しない)
# ---------------------------------------------------------------------------


def _pythonw_executable(executable: str | None = None) -> str:
    """コンソール窓を出さずに回復スクリプトを動かすため、隣に pythonw.exe があればそちらを使う。"""
    exe = Path(executable or sys.executable)
    windowed = exe.with_name("pythonw.exe")
    if exe.name.lower() == "python.exe" and windowed.exists():
        return str(windowed)
    return str(exe)


def build_recovery_command(home: Path, script_path: Path | None = None, executable: str | None = None) -> str:
    """Windows ログオン時回復 (`RunOnce`) に登録するコマンド文字列を組み立てる。"""
    py = _pythonw_executable(executable)
    script = script_path or (Path(__file__).resolve().parent / "host_agent.py")
    return f'"{py}" "{script}" --recover-lockdown --home "{home}"'


def build_watcher_args(
    parent_pid: int,
    home: Path,
    session_token: str = "",
    script_path: Path | None = None,
    executable: str | None = None,
) -> list[str]:
    """親プロセス監視ガード (`--watch-parent`) の起動引数。"""
    py = _pythonw_executable(executable)
    script = script_path or (Path(__file__).resolve().parent / "host_agent.py")
    args = [py, str(script), "--watch-parent", str(parent_pid), "--home", str(home)]
    if session_token:
        args += ["--watch-session", session_token]
    return args


class ExplorerBackend(Protocol):
    """OS 操作の差し替え口 (本番は WindowsExplorerBackend、テストはモック)。"""

    def is_explorer_running(self) -> bool: ...
    def post_exit_explorer(self) -> bool: ...
    def close_explorer_windows(self) -> int: ...
    def start_explorer(self) -> None: ...
    def set_taskbar_visible(self, visible: bool) -> bool: ...
    def register_logon_recovery(self, command: str) -> bool: ...
    def clear_logon_recovery(self) -> None: ...
    def spawn_crash_guardian(self, parent_pid: int, home: Path, session_token: str) -> bool: ...
    def stop_crash_guardian(self) -> None: ...
    def sleep(self, seconds: float) -> None: ...


# 同一 Agent プロセス内で見張り役を最大 1 つに保つための管理
_guardian_lock = threading.Lock()
_guardian_proc: subprocess.Popen | None = None


class WindowsExplorerBackend:
    """Windows 実機向けの explorer.exe 制御・回復バックエンド。

    - 現在の Windows セッションのみ対象 (セッション ID 一致 + Shell_TrayWnd の有無)。
    - explorer.exe を強制終了しない (0x5B4 正規終了と SW_HIDE のみ)。
    - HKLM には一切触れない。
    """

    def __init__(
        self,
        *,
        find_tray_fn: Callable[[], int] | None = None,
        session_id_fn: Callable[[int], int | None] = pid_session_id,
        my_session_fn: Callable[[], int | None] = current_session_id,
        process_iter_fn: Callable = psutil.process_iter,
    ) -> None:
        self._find_tray_fn = find_tray_fn
        self._session_id_fn = session_id_fn
        self._my_session_fn = my_session_fn
        self._process_iter_fn = process_iter_fn

    def _find_shell_tray_hwnd(self) -> int:
        if self._find_tray_fn is not None:
            return int(self._find_tray_fn() or 0)
        if sys.platform != "win32":
            return 0
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.FindWindowW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR)
        user32.FindWindowW.restype = wintypes.HWND
        return int(user32.FindWindowW("Shell_TrayWnd", None) or 0)

    def current_session_explorer_pids(self) -> list[int]:
        """現在のセッションに属する explorer.exe の PID のみ返す (他セッションは絶対に返さない)。"""
        return current_session_pids_by_name(
            ("explorer.exe",),
            session_id_fn=self._session_id_fn,
            my_session_fn=self._my_session_fn,
            process_iter_fn=self._process_iter_fn,
        )

    def is_explorer_running(self) -> bool:
        """現在のセッションで explorer.exe (シェル) が動いているか。

        FindWindowW('Shell_TrayWnd') は現在のインタラクティブデスクトップ固有なので、
        他ユーザーの explorer.exe を誤認しない。プロセス列挙も現在のセッション ID に限定する。
        """
        if self._find_shell_tray_hwnd():
            return True
        return bool(self.current_session_explorer_pids())

    def post_exit_explorer(self) -> bool:
        """現在のセッションのタスクバー (`Shell_TrayWnd`) に正規終了メッセージ `0x5B4` を送る。"""
        if sys.platform != "win32":
            return False
        from ctypes import wintypes

        hwnd = self._find_shell_tray_hwnd()
        if not hwnd:
            return False
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        user32.PostMessageW.restype = wintypes.BOOL
        return bool(user32.PostMessageW(wintypes.HWND(hwnd), WM_EXIT_EXPLORER, 0, 0))

    def close_explorer_windows(self) -> int:
        """現在のセッションのフォルダウィンドウ (`CabinetWClass` / `ExploreWClass`) に `WM_CLOSE` を送る。"""
        if sys.platform != "win32":
            return 0
        from ctypes import wintypes

        my_sid = self._my_session_fn()
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetClassNameW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
        user32.GetClassNameW.restype = ctypes.c_int
        user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        user32.PostMessageW.restype = wintypes.BOOL
        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        buf = ctypes.create_unicode_buffer(128)
        sent = [0]

        def visit(hwnd, _lparam):
            if user32.GetClassNameW(hwnd, buf, 128) and buf.value in ("CabinetWClass", "ExploreWClass"):
                if my_sid is not None:
                    pid = wintypes.DWORD()
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    if pid.value and self._session_id_fn(int(pid.value)) != my_sid:
                        return True
                if user32.PostMessageW(hwnd, WM_CLOSE, 0, 0):
                    sent[0] += 1
            return True

        user32.EnumWindows(enum_proc(visit), 0)
        return sent[0]

    def start_explorer(self) -> None:
        if sys.platform != "win32":
            return
        root = os.environ.get("SystemRoot") or r"C:\Windows"
        exe = Path(root) / "explorer.exe"
        cmd = [str(exe)] if exe.is_file() else ["explorer.exe"]
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen(cmd, creationflags=flags)

    def set_taskbar_visible(self, visible: bool) -> bool:
        """タスクバーウィンドウの表示/非表示を切り替える (現在のデスクトップのみ)。"""
        if sys.platform != "win32":
            return False
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.FindWindowW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR)
        user32.FindWindowW.restype = wintypes.HWND
        user32.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
        user32.ShowWindow.restype = wintypes.BOOL
        user32.GetClassNameW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
        user32.GetClassNameW.restype = ctypes.c_int
        cmd = SW_SHOW if visible else SW_HIDE
        changed = False
        for cls in ("Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
            hwnd = user32.FindWindowW(cls, None)
            if hwnd:
                user32.ShowWindow(hwnd, cmd)
                changed = True
        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        buf = ctypes.create_unicode_buffer(128)

        def visit(hwnd, _lparam):
            nonlocal changed
            if user32.GetClassNameW(hwnd, buf, 128) and buf.value in ("Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
                user32.ShowWindow(hwnd, cmd)
                changed = True
            return True

        user32.EnumWindows(enum_proc(visit), 0)
        return changed

    def register_logon_recovery(self, command: str) -> bool:
        if winreg is None:
            return False
        try:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUNONCE_KEY) as key:
                winreg.SetValueEx(key, RUNONCE_VALUE_NAME, 0, winreg.REG_SZ, command)
            return True
        except OSError as exc:
            log.warning("ログオン時の explorer 回復を登録できませんでした: %s", exc)
            return False

    def clear_logon_recovery(self) -> None:
        if winreg is None:
            return
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUNONCE_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, RUNONCE_VALUE_NAME)
        except OSError:
            pass

    def spawn_crash_guardian(self, parent_pid: int, home: Path, session_token: str) -> bool:
        global _guardian_proc
        if sys.platform != "win32":
            return False
        with _guardian_lock:
            # 既に生きている見張り役がいれば増やさない (予約ごとに増殖させない)
            if _guardian_proc is not None and _guardian_proc.poll() is None:
                return True
            args = build_watcher_args(parent_pid, home, session_token=session_token)
            flags = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
            try:
                _guardian_proc = subprocess.Popen(args, creationflags=flags, close_fds=True)
                return True
            except OSError as exc:
                log.warning("explorer 回復の監視プロセスを起動できませんでした: %s", exc)
                return False

    def stop_crash_guardian(self) -> None:
        """セッション終了時に見張り役を確実に片づける (ロックファイル削除でも 1 秒以内に自発終了する)。"""
        global _guardian_proc
        with _guardian_lock:
            proc = _guardian_proc
            _guardian_proc = None
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            try:
                proc.terminate()
            except OSError:
                pass

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


_active_locks: list[weakref.ref["ExplorerLock"]] = []
_atexit_registered = False


def _atexit_restore_all() -> None:
    for ref in list(_active_locks):
        lock = ref()
        if lock is not None and lock.is_locked():
            try:
                lock.restore()
            except Exception:  # noqa: BLE001 - 終了時の安全網なので落とさない
                pass


def _register_atexit(lock: "ExplorerLock") -> None:
    global _atexit_registered
    _active_locks[:] = [r for r in _active_locks if r() is not None]
    if all(r() is not lock for r in _active_locks):
        _active_locks.append(weakref.ref(lock))
    if not _atexit_registered:
        atexit.register(_atexit_restore_all)
        _atexit_registered = True


class ExplorerLock:
    """貸し出し中だけ現在セッションの explorer.exe (タスクバー・スタートメニュー) を止め、終了時に必ず戻す。

    - HKLM は一切書き換えない。explorer.exe は強制終了しない (0x5B4 正規終了 + タスクバー非表示のみ)。
    - 止める前に必ず記録ファイル (`explorer_lock.json`, fsync 付き)・ログオン時回復 (`RunOnce`)・
      単一の親監視ガードプロセスを張ってから `explorer.exe` を閉じる。
    - 戻す処理 (`restore`) はロックファイルがあれば中身が壊れていても無条件に全部戻し、
      プロセス間ロック (`recovery_mutex`) で競合を防ぐ。
    """

    def __init__(
        self,
        home: Path,
        backend: ExplorerBackend | None = None,
        *,
        graceful_timeout: float = 4.0,
        recheck_delay: float = 0.4,
        restore_timeout: float = 3.0,
        spawn_guardian: bool = True,
        register_atexit_hook: bool = True,
    ) -> None:
        self.home = home
        self.lock_file = home / EXPLORER_LOCK_FILENAME
        self.backend: ExplorerBackend = backend or WindowsExplorerBackend()
        self.graceful_timeout = graceful_timeout
        self.recheck_delay = recheck_delay
        self.restore_timeout = restore_timeout
        self.spawn_guardian = spawn_guardian
        self.register_atexit_hook = register_atexit_hook
        self._state_lock = threading.RLock()
        self._released = False

    def is_locked(self) -> bool:
        return self.lock_file.exists()

    def _load_state(self) -> dict:
        try:
            return _read_json(self.lock_file)
        except (OSError, ValueError):
            return {}

    def _save_state(self, state: dict) -> None:
        _write_json_durable(self.lock_file, state)

    def _wait_for_explorer(self, want_running: bool, timeout: float, step: float = 0.2) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            if self.backend.is_explorer_running() == want_running:
                return True
            if time.monotonic() >= deadline:
                return False
            self.backend.sleep(min(step, max(0.0, deadline - time.monotonic())))

    def apply(self, session_id: str = "") -> list[str]:
        """現在セッションの explorer.exe を正規終了 (0x5B4) で止める。"""
        with self._state_lock:
            self._released = False
            warnings: list[str] = []
            existing = self._load_state()
            session_token = existing.get("session_token") or uuid.uuid4().hex
            state = {
                "active": True,
                "stopped_at": existing.get("stopped_at") or dt.datetime.now().isoformat(timespec="seconds"),
                "owner_pid": os.getpid(),
                "session_id": session_id or existing.get("session_id", ""),
                "session_token": session_token,
                "runonce_registered": bool(existing.get("runonce_registered", False)),
            }
            try:
                self._save_state(state)
            except OSError as exc:
                msg = f"explorer 停止の記録ファイルを書けませんでした (安全のため explorer.exe は止めません): {exc}"
                log.warning(msg)
                return [msg]

            if self.register_atexit_hook:
                _register_atexit(self)

            # 1. 止める前にログオン時回復 (RunOnce) を登録する
            cmd = build_recovery_command(self.home)
            if self.backend.register_logon_recovery(cmd):
                state["runonce_registered"] = True
                try:
                    self._save_state(state)
                except OSError:
                    pass
            else:
                warnings.append("Windows サインイン時の explorer 回復を登録できませんでした (次回起動時の回復は有効です)")

            # 2. 親プロセス監視ガードを起動 (同一プロセス内で最大 1 つ)
            if self.spawn_guardian:
                self.backend.spawn_crash_guardian(os.getpid(), self.home, session_token)

            if not self.backend.is_explorer_running():
                log.info("explorer.exe はすでに停止しています")
                return warnings

            # 3. 正規終了 (0x5B4) で閉じる (HKLM AutoRestartShell を触らず、強制終了もしない)
            self.backend.close_explorer_windows()
            sent = self.backend.post_exit_explorer()
            stopped = self._wait_for_explorer(False, self.graceful_timeout if sent else 0.0)
            if stopped and self.recheck_delay > 0:
                self.backend.sleep(self.recheck_delay)
                stopped = not self.backend.is_explorer_running()

            if stopped:
                log.info("貸し出し中のため explorer.exe (タスクバー・スタートメニュー) を停止しました")
                return warnings

            # 4. 正規終了で閉じきらない／OS が自動再起動した場合は、強制終了せずタスクバー非表示 + 監視で対処
            self.backend.set_taskbar_visible(False)
            msg = "explorer.exe が自動再起動したため、タスクバー非表示と監視で抑止しています"
            log.warning(msg)
            warnings.append(msg)
            return warnings

    def ensure_stopped(self) -> list[str]:
        """貸し出し中の定期監視: 片づけ開始前のみ、explorer.exe が復活していたら正規終了で再度閉じる。"""
        with self._state_lock:
            if self._released or not self.is_locked() or not self.backend.is_explorer_running():
                return []
            log.warning("貸し出し中に explorer.exe が再起動していたため、再度停止します")
            self.backend.close_explorer_windows()
            sent = self.backend.post_exit_explorer()
            if sent and self._wait_for_explorer(False, 2.0):
                return []
            self.backend.set_taskbar_visible(False)
            return []

    def mark_released(self) -> None:
        """片づけ・非常停止の開始を即座に宣言し、以降 ensure_stopped が再停止しないようにする。"""
        with self._state_lock:
            self._released = True

    def ensure_recovery_armed(self, session_token: str = "") -> None:
        """lock_explorer=False のときでも HKCU (DisableTaskMgr / ToastEnabled) を書く前に RunOnce と見張り役を張る。"""
        cmd = build_recovery_command(self.home)
        self.backend.register_logon_recovery(cmd)
        if self.spawn_guardian:
            self.backend.spawn_crash_guardian(os.getpid(), self.home, session_token)

    def finalize_recovery(self) -> None:
        """すべての HKCU / explorer の復元が終わったあとに RunOnce と見張り役を片づける。"""
        try:
            self.backend.clear_logon_recovery()
        except Exception as exc:  # noqa: BLE001
            log.warning("RunOnce の削除に失敗: %s", exc)
        try:
            self.backend.stop_crash_guardian()
        except Exception:  # noqa: BLE001
            pass

    def restore(self, *, clear_runonce: bool = True) -> list[str]:
        """ロックファイルがあれば中身が壊れていても無条件に全部 (タスクバー表示・explorer・RunOnce) を戻す。

        clear_runonce=False のとき、呼び出し元 (recover_lockdown / cleanup) が他の HKCU 設定も
        すべて戻し終わってから finalize_recovery() で RunOnce を消す。
        """
        with self._state_lock:
            self._released = True
            with recovery_mutex(self.home):
                if not self.lock_file.exists():
                    return []
                problems: list[str] = []

                # 1. ロックファイルが壊れていても無条件にタスクバーを再表示する
                try:
                    self.backend.set_taskbar_visible(True)
                except Exception as exc:  # noqa: BLE001
                    problems.append(f"タスクバーの再表示に失敗: {exc}")

                # 2. 現在セッションで explorer.exe が止まっていれば起動して立ち上がりを確認 (最大 2 回)
                explorer_ok = self.backend.is_explorer_running()
                if not explorer_ok:
                    for attempt in range(2):
                        try:
                            self.backend.start_explorer()
                        except Exception as exc:  # noqa: BLE001
                            log.error("explorer.exe の再起動に失敗 (%d/2): %s", attempt + 1, exc)
                            if attempt == 1:
                                problems.append(f"explorer.exe を元に戻せませんでした: {exc}")
                            continue
                        if self._wait_for_explorer(True, self.restore_timeout):
                            explorer_ok = True
                            log.info("explorer.exe (タスクバー・スタートメニュー) を元に戻しました")
                            break
                    if not explorer_ok and not problems:
                        msg = "explorer.exe の再起動を確認できませんでした"
                        log.error(msg)
                        problems.append(msg)

                # 3. すべて戻せたときだけロックファイルを消し、clear_runonce=True なら RunOnce・見張り役も片づける
                if not problems:
                    try:
                        self.lock_file.unlink()
                    except FileNotFoundError:
                        pass
                    except OSError as exc:
                        problems.append(f"explorer 停止の記録ファイルを消せませんでした: {exc}")
                    if not problems and clear_runonce:
                        self.finalize_recovery()
                return problems


# ---------------------------------------------------------------------------
# 親プロセス監視ガード (--watch-parent)
# ---------------------------------------------------------------------------


def _has_any_lockdown_state(home: Path) -> bool:
    """explorer / トースト通知など、回復が必要なロック記録が残っているか。"""
    return (home / EXPLORER_LOCK_FILENAME).exists() or (home / TOAST_BACKUP_FILENAME).exists()


def _lock_belongs_to_watcher(lock_file: Path, parent_pid: int, session_token: str) -> bool:
    """監視対象セッションのロック (explorer または toast) がまだ残っているか。"""
    if not lock_file.exists():
        # lock_explorer=False で ToastGuard だけ動いている場合も、toast_backup.json がある間は見張る
        return (lock_file.parent / TOAST_BACKUP_FILENAME).exists()
    try:
        state = _read_json(lock_file)
    except (OSError, ValueError):
        # 壊れたロックファイルは親が生きていれば監視継続・親が死んだら回復対象とする
        return True
    owner = state.get("owner_pid")
    if owner is not None and int(owner) != int(parent_pid):
        return False
    if session_token and state.get("session_token") and state.get("session_token") != session_token:
        return False
    return True


def wait_for_parent_exit(
    parent_pid: int,
    lock_file: Path | None = None,
    session_token: str = "",
    *,
    poll_interval_ms: int = 1000,
    open_process_fn: Callable[[int], tuple[int, int]] | None = None,
    wait_single_fn: Callable[[int, int], int] | None = None,
    close_handle_fn: Callable[[int], None] | None = None,
    pid_exists_fn: Callable[[int], bool] = psutil.pid_exists,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> str:
    """親プロセスの終了を待機し、結果を返す: 'exited' / 'cancelled' / 'inaccessible'。

    - OpenProcess がアクセス拒否 (ERROR_ACCESS_DENIED=5) などで失敗した場合に
      「親が死んだ」と誤判定して全解除しない。
    - ロックファイルが消えた (セッションが正常終了した) 場合は 1 秒以内に 'cancelled' で終了し、
      見張り役が居残らないようにする。
    """
    if parent_pid <= 0:
        return "inaccessible"

    def still_needed() -> bool:
        return True if lock_file is None else _lock_belongs_to_watcher(lock_file, parent_pid, session_token)

    if sys.platform == "win32" or open_process_fn is not None:
        if open_process_fn is None:
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
            kernel32.WaitForSingleObject.restype = wintypes.DWORD
            kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
            kernel32.CloseHandle.restype = wintypes.BOOL

            def _open(pid: int) -> tuple[int, int]:
                h = kernel32.OpenProcess(SYNCHRONIZE, False, int(pid))
                return int(h or 0), (0 if h else int(ctypes.get_last_error()))

            def _wait(h: int, ms: int) -> int:
                return int(kernel32.WaitForSingleObject(wintypes.HANDLE(h), wintypes.DWORD(ms)))

            def _close(h: int) -> None:
                kernel32.CloseHandle(wintypes.HANDLE(h))

            open_process_fn = _open
            wait_single_fn = _wait
            close_handle_fn = _close

        handle, err = open_process_fn(parent_pid)
        if not handle:
            if err == ERROR_INVALID_PARAMETER and not pid_exists_fn(parent_pid):
                return "exited"
            if err == ERROR_ACCESS_DENIED:
                log.warning("親プロセス (pid=%d) の監視権限がないため (ERROR_ACCESS_DENIED)、回復を発動せず終了します", parent_pid)
                return "inaccessible"
            if not pid_exists_fn(parent_pid):
                return "exited"
            log.warning("OpenProcess(pid=%d) に失敗 (error=%d)。親は生存中のため誤回復しません", parent_pid, err)
            return "inaccessible"

        try:
            assert wait_single_fn is not None
            while True:
                rc = wait_single_fn(handle, poll_interval_ms)
                if rc == WAIT_OBJECT_0:
                    return "exited"
                if rc == WAIT_TIMEOUT:
                    if not still_needed():
                        return "cancelled"
                    continue
                # 予期しない待機エラー (WAIT_FAILED 等): 生存確認して誤回復を防ぐ
                return "exited" if not pid_exists_fn(parent_pid) else "inaccessible"
        finally:
            if close_handle_fn is not None:
                close_handle_fn(handle)

    while pid_exists_fn(parent_pid):
        if not still_needed():
            return "cancelled"
        sleep_fn(poll_interval_ms / 1000.0)
    return "exited"


def run_parent_watcher(
    parent_pid: int,
    home: Path,
    *,
    session_token: str = "",
    recover_fn: Callable[[Path], list[str]],
    wait_fn: Callable[..., str] | None = None,
) -> list[str]:
    """親 Agent の終了を待ち、親が本当に終了してロックファイルが残っているときだけ回復する。"""
    lock_file = home / EXPLORER_LOCK_FILENAME
    if wait_fn is None:
        outcome = wait_for_parent_exit(parent_pid, lock_file=lock_file, session_token=session_token)
    else:
        outcome = wait_fn(parent_pid)
    if outcome != "exited":
        return []
    with recovery_mutex(home):
        if not _lock_belongs_to_watcher(lock_file, parent_pid, session_token):
            return []
        log.warning("Agent (pid=%d) が後片づけ前に終了したため、デスクトップ環境を自動回復します", parent_pid)
        return recover_fn(home)
