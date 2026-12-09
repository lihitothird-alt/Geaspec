"""貸し出し中のデスクトップ抜け道対策 (explorer.exe の停止・回復とショートカット遮断)。

Virtual Desktop (VD) のデスクトップモードでタスクバーやスタートメニューを操作されてしまう抜け道を防ぐため、
貸し出しの準備から片づけまでのあいだ以下を行う:

1. ExplorerLock:
   - `explorer.exe` (タスクバー・スタートメニュー) を正規の終了メッセージ (`WM_USER + 436` = `0x5B4` →
     `Shell_TrayWnd`) で止める。正規終了は Winlogon の `AutoRestartShell=1` を発動させず、
     管理者権限も不要。
   - もし `explorer.exe` が残る／自動再起動 (`AutoRestartShell=1`) する場合は、
     権限があるときだけ元の値を記録して一時的に `AutoRestartShell=0` にし、権限がないときは
     セッション中の再停止 (`ensure_stopped`) とタスクバー非表示 (`SW_HIDE`) で多層防御する。
   - 終わったら (通常終了・例外・非常停止 `Ctrl+Alt+Shift+F12` のいずれでも) 必ず `explorer.exe` と
     設定を元に戻す。
   - Agent が異常終了・電源断・サインアウトしても戻らなくなる事故を防ぐため、3 重の回復を持つ:
     (a) 記録ファイル (`explorer_lock.json`) ＋ 次回 Agent 起動時の自動回復
     (b) ログオン時回復 (`HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\RunOnce`)
     (c) 親プロセス監視ガード (`--watch-parent <PID>`): Agent が強制終了しても即座に回復

2. シェル脱出キーの判定 (`is_shell_escape_key`):
   - Win キー (`VK_LWIN` / `VK_RWIN`), `Win+*`, `Alt+Tab`, `Alt+Esc`, `Alt+F4`, `Alt+Space`,
     `Ctrl+Esc`, `Ctrl+Shift+Esc`, メニューキー (`VK_APPS`) を判定する。
   - Virtual Desktop が `SendInput` で注入するキー (`LLKHF_INJECTED`) にもそのまま効く。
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
import time
import weakref
from pathlib import Path
from typing import Callable, Protocol

import psutil

if sys.platform == "win32":
    import winreg
else:  # Linux/macOS でもテスト・import できるようにする
    winreg = None  # type: ignore[assignment]

log = logging.getLogger("GeaspecAgent")

# Win32 定数
WM_CLOSE = 0x0010
# タスクバーの Ctrl+Shift+右クリック「エクスプローラーの終了」と同じ内部終了メッセージ (WM_USER + 436)
WM_EXIT_EXPLORER = 0x05B4
SW_HIDE = 0
SW_SHOW = 5
SYNCHRONIZE = 0x00100000
INFINITE = 0xFFFFFFFF

WINLOGON_KEY = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon"
AUTO_RESTART_SHELL_VALUE = "AutoRestartShell"
RUNONCE_KEY = r"Software\Microsoft\Windows\CurrentVersion\RunOnce"
RUNONCE_VALUE_NAME = "GeaspecExplorerRecover"
EXPLORER_LOCK_FILENAME = "explorer_lock.json"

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


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".geaspec-tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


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


def build_watcher_args(parent_pid: int, home: Path, script_path: Path | None = None,
                       executable: str | None = None) -> list[str]:
    """親プロセス監視ガード (`--watch-parent`) の起動引数。"""
    py = _pythonw_executable(executable)
    script = script_path or (Path(__file__).resolve().parent / "host_agent.py")
    return [py, str(script), "--watch-parent", str(parent_pid), "--home", str(home)]


class ExplorerBackend(Protocol):
    """OS 操作の差し替え口 (本番は WindowsExplorerBackend、テストはモック)。"""

    def is_explorer_running(self) -> bool: ...
    def post_exit_explorer(self) -> bool: ...
    def close_explorer_windows(self) -> int: ...
    def terminate_explorer(self, timeout: float) -> list[str]: ...
    def start_explorer(self) -> None: ...
    def set_taskbar_visible(self, visible: bool) -> bool: ...
    def get_auto_restart_shell(self) -> int | None: ...
    def set_auto_restart_shell(self, value: int) -> bool: ...
    def register_logon_recovery(self, command: str) -> bool: ...
    def clear_logon_recovery(self) -> None: ...
    def spawn_crash_guardian(self, parent_pid: int, home: Path) -> bool: ...
    def sleep(self, seconds: float) -> None: ...


class WindowsExplorerBackend:
    """Windows 実機向けの explorer.exe 制御・回復バックエンド。"""

    def is_explorer_running(self) -> bool:
        for proc in psutil.process_iter(["name"]):
            try:
                if (proc.info.get("name") or "").lower() == "explorer.exe":
                    return True
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return False

    def post_exit_explorer(self) -> bool:
        """タスクバー (`Shell_TrayWnd`) に正規の終了メッセージ `0x5B4` を送る。"""
        if sys.platform != "win32":
            return False
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        user32.FindWindowW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR)
        user32.FindWindowW.restype = wintypes.HWND
        user32.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        user32.PostMessageW.restype = wintypes.BOOL
        hwnd = user32.FindWindowW("Shell_TrayWnd", None)
        if not hwnd:
            return False
        return bool(user32.PostMessageW(hwnd, WM_EXIT_EXPLORER, 0, 0))

    def close_explorer_windows(self) -> int:
        """開いているフォルダウィンドウ (`CabinetWClass` / `ExploreWClass`) に `WM_CLOSE` を送る。"""
        if sys.platform != "win32":
            return 0
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        user32.GetClassNameW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
        user32.GetClassNameW.restype = ctypes.c_int
        user32.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        user32.PostMessageW.restype = wintypes.BOOL
        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        buf = ctypes.create_unicode_buffer(128)
        sent = [0]

        def visit(hwnd, _lparam):
            if user32.GetClassNameW(hwnd, buf, 128) and buf.value in ("CabinetWClass", "ExploreWClass"):
                if user32.PostMessageW(hwnd, WM_CLOSE, 0, 0):
                    sent[0] += 1
            return True

        user32.EnumWindows(enum_proc(visit), 0)
        return sent[0]

    def terminate_explorer(self, timeout: float) -> list[str]:
        targets = []
        for proc in psutil.process_iter(["name"]):
            try:
                if (proc.info.get("name") or "").lower() == "explorer.exe":
                    targets.append(proc)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        if not targets:
            return []
        errors: list[str] = []
        for proc in targets:
            try:
                proc.terminate()
            except psutil.NoSuchProcess:
                pass
            except Exception as exc:  # noqa: BLE001
                errors.append(f"explorer.exe (pid={proc.pid}) の終了に失敗: {exc}")
        _, alive = psutil.wait_procs(targets, timeout=timeout)
        for proc in alive:
            try:
                proc.kill()
            except psutil.NoSuchProcess:
                pass
            except Exception as exc:  # noqa: BLE001
                errors.append(f"explorer.exe (pid={proc.pid}) の強制終了に失敗: {exc}")
        if alive:
            _, still = psutil.wait_procs(alive, timeout=min(timeout, 2.0))
            for proc in still:
                errors.append(f"explorer.exe (pid={proc.pid}) が終了しませんでした")
        return errors

    def start_explorer(self) -> None:
        if sys.platform != "win32":
            return
        root = os.environ.get("SystemRoot") or r"C:\Windows"
        exe = Path(root) / "explorer.exe"
        cmd = [str(exe)] if exe.is_file() else ["explorer.exe"]
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen(cmd, creationflags=flags)

    def set_taskbar_visible(self, visible: bool) -> bool:
        """フォールバック: タスクバーウィンドウの表示/非表示を切り替える。"""
        if sys.platform != "win32":
            return False
        from ctypes import wintypes

        user32 = ctypes.windll.user32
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
        # マルチモニターで 2 つ目以降の Shell_SecondaryTrayWnd がある場合に備える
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

    def get_auto_restart_shell(self) -> int | None:
        if winreg is None:
            return None
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, WINLOGON_KEY) as key:
                val, _ = winreg.QueryValueEx(key, AUTO_RESTART_SHELL_VALUE)
                return int(val)
        except (OSError, TypeError, ValueError):
            return None

    def set_auto_restart_shell(self, value: int) -> bool:
        if winreg is None:
            return False
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, WINLOGON_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, AUTO_RESTART_SHELL_VALUE, 0, winreg.REG_DWORD, int(value))
            return True
        except OSError:
            return False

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

    def spawn_crash_guardian(self, parent_pid: int, home: Path) -> bool:
        if sys.platform != "win32":
            return False
        args = build_watcher_args(parent_pid, home)
        flags = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
        try:
            subprocess.Popen(args, creationflags=flags, close_fds=True)
            return True
        except OSError as exc:
            log.warning("explorer 回復の監視プロセスを起動できませんでした: %s", exc)
            return False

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
    """貸し出し中だけ explorer.exe (タスクバー・スタートメニュー) を止め、終了時に必ず戻す。

    - 止める前に必ず記録ファイル (`explorer_lock.json`)・ログオン時回復 (`RunOnce`)・
      親監視ガードプロセスを張ってから `explorer.exe` を閉じる。
    - まず `0x5B4` (正規終了) で閉じるため、管理者権限なし・`AutoRestartShell` 書き換えなしで
      自動再起動を避けられる。
    - それでも `explorer.exe` が残る／自動再起動した場合は、`AutoRestartShell` の一時変更
      (管理者権限があるときのみ・元の値を記録して必ず復元) またはタスクバー非表示 + 監視再停止で対処する。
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
        self._guardian_spawned = False

    def is_locked(self) -> bool:
        return self.lock_file.exists()

    def _load_state(self) -> dict:
        try:
            return _read_json(self.lock_file)
        except (OSError, ValueError):
            return {}

    def _save_state(self, state: dict) -> None:
        _write_json(self.lock_file, state)

    def _wait_for_explorer(self, want_running: bool, timeout: float, step: float = 0.2) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            if self.backend.is_explorer_running() == want_running:
                return True
            if time.monotonic() >= deadline:
                return False
            self.backend.sleep(min(step, max(0.0, deadline - time.monotonic())))

    def apply(self, session_id: str = "") -> list[str]:
        """explorer.exe を止める (何度呼んでも安全。前の異常終了の記録があれば元の設定値を引き継ぐ)。"""
        warnings: list[str] = []
        existing = self._load_state()
        state = {
            "active": True,
            "stopped_at": existing.get("stopped_at") or dt.datetime.now().isoformat(timespec="seconds"),
            "owner_pid": os.getpid(),
            "session_id": session_id or existing.get("session_id", ""),
            # 2 回目以降の呼び出し・クラッシュ後でも元の AutoRestartShell 値を失わない
            "auto_restart_shell_modified": bool(existing.get("auto_restart_shell_modified", False)),
            "auto_restart_shell_original": existing.get("auto_restart_shell_original"),
            "taskbar_hidden": bool(existing.get("taskbar_hidden", False)),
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
            self._save_state(state)
        else:
            warnings.append("Windows サインイン時の explorer 回復を登録できませんでした (次回起動時の回復は有効です)")

        # 2. 親プロセス監視ガードを起動 (Agent が強制終了しても即座に explorer を戻す)
        if self.spawn_guardian and not self._guardian_spawned:
            self._guardian_spawned = self.backend.spawn_crash_guardian(os.getpid(), self.home)

        if not self.backend.is_explorer_running():
            log.info("explorer.exe はすでに停止しています")
            return warnings

        # 3. まず正規終了 (0x5B4) で閉じる (AutoRestartShell=1 でも自動再起動せず、管理者権限も不要)
        self.backend.close_explorer_windows()
        sent = self.backend.post_exit_explorer()
        stopped = self._wait_for_explorer(False, self.graceful_timeout if sent else 0.0)
        if stopped and self.recheck_delay > 0:
            self.backend.sleep(self.recheck_delay)
            stopped = not self.backend.is_explorer_running()

        if stopped:
            log.info("貸し出し中のため explorer.exe (タスクバー・スタートメニュー) を停止しました")
            return warnings

        # 4. 正規終了で止まらなかった／AutoRestartShell=1 で自動再起動した場合のフォールバック
        log.warning("explorer.exe の正規終了後も残っているため、AutoRestartShell 対策とフォールバックを行います")
        auto_restart = self.backend.get_auto_restart_shell()
        if auto_restart not in (None, 0) and not state["auto_restart_shell_modified"]:
            # 先に元の値を記録してから書き換える (途中で落ちても元の値に戻せる)
            state["auto_restart_shell_original"] = auto_restart
            state["auto_restart_shell_modified"] = True
            self._save_state(state)
            if not self.backend.set_auto_restart_shell(0):
                state["auto_restart_shell_modified"] = False
                state["auto_restart_shell_original"] = None
                self._save_state(state)
                log.info("管理者権限がないため AutoRestartShell は変更しません (監視とタスクバー非表示で対処します)")

        term_errors = self.backend.terminate_explorer(timeout=2.0)
        if term_errors:
            warnings.extend(term_errors)
        stopped = self._wait_for_explorer(False, 1.5)
        if stopped and self.recheck_delay > 0:
            self.backend.sleep(self.recheck_delay)
            stopped = not self.backend.is_explorer_running()

        if stopped:
            log.info("貸し出し中のため explorer.exe を停止しました")
            return warnings

        # 5. 非管理者かつ AutoRestartShell=1 で即復活した環境向けの多層防御: タスクバーを非表示にする
        if self.backend.set_taskbar_visible(False):
            state["taskbar_hidden"] = True
            self._save_state(state)
        msg = "explorer.exe が自動再起動したため、タスクバー非表示と監視で抑止しています"
        log.warning(msg)
        warnings.append(msg)
        return warnings

    def ensure_stopped(self) -> list[str]:
        """貸し出し中の定期監視: explorer.exe が復活していたら再度閉じる。"""
        if not self.is_locked() or not self.backend.is_explorer_running():
            return []
        log.warning("貸し出し中に explorer.exe が再起動していたため、再度停止します")
        self.backend.close_explorer_windows()
        sent = self.backend.post_exit_explorer()
        if sent and self._wait_for_explorer(False, 2.0):
            return []
        state = self._load_state()
        if self.backend.set_taskbar_visible(False):
            state["taskbar_hidden"] = True
            try:
                self._save_state(state)
            except OSError:
                pass
        return []

    def restore(self) -> list[str]:
        """explorer.exe とタスクバー・AutoRestartShell・ログオン回復を必ず元に戻す。"""
        if not self.lock_file.exists():
            return []
        problems: list[str] = []
        state = self._load_state()

        # 1. AutoRestartShell を変更していれば必ず元に戻す
        if state.get("auto_restart_shell_modified"):
            original = state.get("auto_restart_shell_original")
            target_val = 1 if original is None else int(original)
            if not self.backend.set_auto_restart_shell(target_val):
                msg = f"AutoRestartShell を元の値 ({target_val}) に戻せませんでした"
                log.error(msg)
                problems.append(msg)
            else:
                log.info("AutoRestartShell を元の値 (%d) に戻しました", target_val)

        # 2. タスクバーを非表示にしていれば必ず再表示する
        if state.get("taskbar_hidden"):
            try:
                self.backend.set_taskbar_visible(True)
            except Exception as exc:  # noqa: BLE001
                problems.append(f"タスクバーの再表示に失敗: {exc}")

        # 3. explorer.exe が止まっていれば起動して、立ち上がったことを確かめる (最大 2 回試す)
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

        # 4. すべて戻せたときだけ記録ファイルと RunOnce を消す (失敗時は次回起動・サインイン時に再試行)
        if not problems:
            try:
                self.backend.clear_logon_recovery()
            except Exception as exc:  # noqa: BLE001
                log.warning("RunOnce の削除に失敗: %s", exc)
            try:
                self.lock_file.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                problems.append(f"explorer 停止の記録ファイルを消せませんでした: {exc}")
        self._guardian_spawned = False
        return problems


def wait_for_parent_exit(parent_pid: int) -> None:
    """Windows のプロセスハンドルで親プロセスの終了を待機する (CPU 消費ゼロ)。"""
    if parent_pid <= 0:
        return
    if sys.platform == "win32":
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(SYNCHRONIZE, False, int(parent_pid))
        if not handle:
            return
        try:
            kernel32.WaitForSingleObject(handle, INFINITE)
        finally:
            kernel32.CloseHandle(handle)
        return
    while psutil.pid_exists(parent_pid):
        time.sleep(0.5)


def run_parent_watcher(
    parent_pid: int,
    home: Path,
    *,
    recover_fn: Callable[[Path], list[str]],
    wait_fn: Callable[[int], None] = wait_for_parent_exit,
) -> list[str]:
    """親 Agent の終了を待ち、ロックファイルが残っていれば強制クラッシュと判断して回復する。"""
    wait_fn(parent_pid)
    lock_file = home / EXPLORER_LOCK_FILENAME
    if not lock_file.exists():
        return []
    try:
        state = _read_json(lock_file)
    except (OSError, ValueError):
        state = {}
    owner = state.get("owner_pid")
    if owner is not None and int(owner) != int(parent_pid):
        # すでに別の新しい Agent が管理を引き継いでいる
        return []
    log.warning("Agent (pid=%d) が後片づけ前に終了したため、デスクトップ環境を自動回復します", parent_pid)
    return recover_fn(home)
