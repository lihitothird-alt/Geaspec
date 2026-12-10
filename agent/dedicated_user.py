"""貸し出し専用 Windows 標準ユーザー向けのブラウザ起動防止・設定チェック。

HKCU の Policies キーは、標準ユーザー自身には読み取りしか許されていません (ACL は SYSTEM と管理者のみ書き込み可)。
そのため DisallowRun は「書ければ書く」扱いで、主な守りは HTTP / HTTPS の案内ハンドラーです。

安全原則:
- レジストリは必ず HKCU (現在サインイン中のユーザー) のみを操作し、HKLM には一切書き込まない。
- 管理者アカウント (is_admin_account() が False 以外) ではブラウザ遮断スイッチを絶対にオンにしない。
- DisallowRun は指定の 5 ブラウザのみ追加・削除し、既存の他エントリには一切触らない。
- Virtual Desktop Streamer の設定ファイル (StreamerSettings.json) は読み取り専用で、絶対に書き換えない。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
import threading
from pathlib import Path
from typing import Callable, Protocol

if sys.platform == "win32":
    import winreg
else:  # Linux / macOS でもテスト・import できるようにする
    winreg = None  # type: ignore[assignment]

log = logging.getLogger("GeaspecAgent")

POLICIES_EXPLORER_KEY = r"Software\Microsoft\Windows\CurrentVersion\Policies\Explorer"
DISALLOW_RUN_SUBKEY = r"Software\Microsoft\Windows\CurrentVersion\Policies\Explorer\DisallowRun"
DISALLOW_RUN_VALUE = "DisallowRun"
DISALLOW_RUN_BROWSERS: tuple[str, ...] = (
    "msedge.exe",
    "chrome.exe",
    "firefox.exe",
    "brave.exe",
    "opera.exe",
)

BROWSER_BLOCK_PROGID = "GeaspecNoBrowserURL"
BROWSER_BLOCK_APP_NAME = "Geaspec (ブラウザは使えません)"
BROWSER_BLOCK_APP_DESC = "貸し出し専用ユーザーでブラウザを開けなくするための案内表示"
BROWSER_BLOCK_REG_NAME = "GeaspecNoBrowser"
CLASSES_PROGID_KEY = rf"Software\Classes\{BROWSER_BLOCK_PROGID}"
START_MENU_INTERNET_KEY = rf"Software\Clients\StartMenuInternet\{BROWSER_BLOCK_REG_NAME}"
CAPABILITIES_KEY = rf"{START_MENU_INTERNET_KEY}\Capabilities"
REGISTERED_APPS_KEY = r"Software\RegisteredApplications"

URL_ASSOC_BASE = r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations"
STEAM_HKCU_KEY = r"Software\Valve\Steam"
VD_STREAMER_SETTINGS_DEFAULT = Path(r"C:\ProgramData\Virtual Desktop\StreamerSettings.json")

ERROR_ACCESS_DENIED = 5
ERROR_ALREADY_EXISTS = 183


# ---------------------------------------------------------------------------
# HKCU 専用レジストリ抽象化 (テストでモック可能・HKLM は一切使わない)
# ---------------------------------------------------------------------------


class HkcuRegistry(Protocol):
    def get_value(self, subkey: str, name: str) -> object | None: ...
    def set_sz(self, subkey: str, name: str, value: str) -> None: ...
    def set_dword(self, subkey: str, name: str, value: int) -> None: ...
    def delete_value(self, subkey: str, name: str) -> bool: ...
    def enum_values(self, subkey: str) -> dict[str, object]: ...
    def delete_key_if_empty(self, subkey: str) -> bool: ...
    def delete_tree(self, subkey: str) -> None: ...


class WinregHkcuRegistry:
    """Windows の HKEY_CURRENT_USER のみを読み書きする実装。"""

    def get_value(self, subkey: str, name: str) -> object | None:
        if winreg is None:
            return None
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as key:
                value, _ = winreg.QueryValueEx(key, name)
                return value
        except OSError:
            return None

    def set_sz(self, subkey: str, name: str, value: str) -> None:
        if winreg is None:
            return
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, subkey) as key:
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, str(value))

    def set_dword(self, subkey: str, name: str, value: int) -> None:
        if winreg is None:
            return
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, subkey) as key:
            winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, int(value))

    def delete_value(self, subkey: str, name: str) -> bool:
        if winreg is None:
            return False
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, name)
            return True
        except FileNotFoundError:
            return False

    def enum_values(self, subkey: str) -> dict[str, object]:
        if winreg is None:
            return {}
        result: dict[str, object] = {}
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as key:
                idx = 0
                while True:
                    try:
                        name, value, _ = winreg.EnumValue(key, idx)
                        result[name] = value
                        idx += 1
                    except OSError:
                        break
        except OSError:
            return {}
        return result

    def delete_key_if_empty(self, subkey: str) -> bool:
        if winreg is None:
            return False
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as key:
                sub_count, val_count, _ = winreg.QueryInfoKey(key)
            if sub_count > 0 or val_count > 0:
                return False
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, subkey)
            return True
        except FileNotFoundError:
            return False
        except OSError:
            return False

    def delete_tree(self, subkey: str) -> None:
        if winreg is None:
            return
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ | winreg.KEY_WRITE
            ) as key:
                children: list[str] = []
                idx = 0
                while True:
                    try:
                        children.append(winreg.EnumKey(key, idx))
                        idx += 1
                    except OSError:
                        break
        except FileNotFoundError:
            return
        for child in children:
            self.delete_tree(rf"{subkey}\{child}")
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, subkey)
        except FileNotFoundError:
            pass


class MemoryHkcuRegistry:
    """テスト用のメモリ内 HKCU レジストリ (Windows と同じくキー名・値名は大文字小文字を区別しない)。"""

    def __init__(self) -> None:
        # key_lower -> (original_key_path, {val_name_lower: (original_val_name, value, reg_type)})
        self._keys: dict[str, tuple[str, dict[str, tuple[str, object, str]]]] = {}

    @staticmethod
    def _norm(subkey: str) -> str:
        return subkey.strip("\\").lower()

    def _ensure_key(self, subkey: str) -> dict[str, tuple[str, object, str]]:
        parts = [p for p in subkey.strip("\\").split("\\") if p]
        prefix = ""
        for part in parts:
            prefix = f"{prefix}\\{part}" if prefix else part
            nk = prefix.lower()
            if nk not in self._keys:
                self._keys[nk] = (prefix, {})
        return self._keys[self._norm(subkey)][1]

    def has_key(self, subkey: str) -> bool:
        return self._norm(subkey) in self._keys

    def get_value(self, subkey: str, name: str) -> object | None:
        entry = self._keys.get(self._norm(subkey))
        if entry is None:
            return None
        val = entry[1].get(name.lower())
        return None if val is None else val[1]

    def get_value_type(self, subkey: str, name: str) -> str | None:
        entry = self._keys.get(self._norm(subkey))
        if entry is None:
            return None
        val = entry[1].get(name.lower())
        return None if val is None else val[2]

    def set_sz(self, subkey: str, name: str, value: str) -> None:
        vals = self._ensure_key(subkey)
        vals[name.lower()] = (name, str(value), "REG_SZ")

    def set_dword(self, subkey: str, name: str, value: int) -> None:
        vals = self._ensure_key(subkey)
        vals[name.lower()] = (name, int(value), "REG_DWORD")

    def delete_value(self, subkey: str, name: str) -> bool:
        entry = self._keys.get(self._norm(subkey))
        if entry is None:
            return False
        return entry[1].pop(name.lower(), None) is not None

    def enum_values(self, subkey: str) -> dict[str, object]:
        entry = self._keys.get(self._norm(subkey))
        if entry is None:
            return {}
        return {orig_name: value for orig_name, value, _ in entry[1].values()}

    def _has_children(self, norm_key: str) -> bool:
        prefix = norm_key + "\\"
        return any(k.startswith(prefix) for k in self._keys)

    def delete_key_if_empty(self, subkey: str) -> bool:
        nk = self._norm(subkey)
        entry = self._keys.get(nk)
        if entry is None:
            return False
        if entry[1] or self._has_children(nk):
            return False
        del self._keys[nk]
        return True

    def delete_tree(self, subkey: str) -> None:
        nk = self._norm(subkey)
        prefix = nk + "\\"
        for k in [key for key in self._keys if key == nk or key.startswith(prefix)]:
            del self._keys[k]


def default_hkcu_registry() -> HkcuRegistry:
    return WinregHkcuRegistry()


def broadcast_policy_change() -> None:
    """HKCU ポリシー変更を Explorer へ非同期通知する (失敗しても無視)。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        HWND_BROADCAST = 0xFFFF
        WM_SETTINGCHANGE = 0x001A
        SMTO_ABORTIFHUNG = 0x0002
        result = ctypes.c_size_t()
        ctypes.windll.user32.SendMessageTimeoutW(
            HWND_BROADCAST,
            WM_SETTINGCHANGE,
            0,
            "Policy",
            SMTO_ABORTIFHUNG,
            500,
            ctypes.byref(result),
        )
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# DisallowRun (HKCU のみ・対象 5 ブラウザのみ追加/削除・他エントリは維持)
# ---------------------------------------------------------------------------


def apply_disallow_run(
    reg: HkcuRegistry,
    browsers: tuple[str, ...] = DISALLOW_RUN_BROWSERS,
) -> list[str]:
    """対象ブラウザを HKCU\\...\\Policies\\Explorer\\DisallowRun に登録し DisallowRun=1 を立てる。

    既存の別エントリは一切上書き・削除しない。追加したブラウザ名のリストを返す。
    """
    existing = reg.enum_values(DISALLOW_RUN_SUBKEY)
    existing_names_lower = {name.lower() for name in existing}
    existing_exes_lower = {
        str(val).strip().lower() for val in existing.values() if isinstance(val, str) and val.strip()
    }
    added: list[str] = []
    next_index = 1
    for exe in browsers:
        if exe.lower() in existing_exes_lower:
            continue
        while str(next_index) in existing_names_lower:
            next_index += 1
        name = str(next_index)
        reg.set_sz(DISALLOW_RUN_SUBKEY, name, exe)
        existing_names_lower.add(name)
        existing_exes_lower.add(exe.lower())
        added.append(exe)
        next_index += 1
    reg.set_dword(POLICIES_EXPLORER_KEY, DISALLOW_RUN_VALUE, 1)
    return added


def remove_disallow_run(
    reg: HkcuRegistry,
    browsers: tuple[str, ...] = DISALLOW_RUN_BROWSERS,
) -> list[str]:
    """対象ブラウザのエントリだけを DisallowRun から削除する。

    他エントリが残っていれば DisallowRun=1 とサブキーはそのまま維持し、
    空になった場合のみ DisallowRun サブキーと DisallowRun 値を削除する。
    """
    targets = {exe.lower() for exe in browsers}
    existing = reg.enum_values(DISALLOW_RUN_SUBKEY)
    removed: list[str] = []
    for name, val in existing.items():
        if isinstance(val, str) and val.strip().lower() in targets:
            if reg.delete_value(DISALLOW_RUN_SUBKEY, name):
                removed.append(val.strip())
    # 何も消していないときは Policies に書き込みで触れない (標準ユーザーは書き込めないため)
    if removed and not reg.enum_values(DISALLOW_RUN_SUBKEY):
        reg.delete_key_if_empty(DISALLOW_RUN_SUBKEY)
        reg.delete_value(POLICIES_EXPLORER_KEY, DISALLOW_RUN_VALUE)
    return removed


def disallow_run_applied(
    reg: HkcuRegistry,
    browsers: tuple[str, ...] = DISALLOW_RUN_BROWSERS,
) -> bool:
    """DisallowRun=1 が有効で、対象ブラウザがすべて登録されているかを返す。"""
    if reg.get_value(POLICIES_EXPLORER_KEY, DISALLOW_RUN_VALUE) != 1:
        return False
    existing = reg.enum_values(DISALLOW_RUN_SUBKEY)
    present = {str(val).strip().lower() for val in existing.values() if isinstance(val, str)}
    return all(exe.lower() in present for exe in browsers)


# ---------------------------------------------------------------------------
# HKCU "Geaspec (ブラウザは使えません)" HTTP / HTTPS ハンドラー登録 & UserChoice 確認
# ---------------------------------------------------------------------------


def browser_block_command(executable: str | None = None, script: Path | None = None) -> str:
    """案内用ハンドラーを起動するコマンド (黒い窓が出ないよう pythonw.exe を優先)。"""
    exe = Path(executable or sys.executable)
    windowed = exe.with_name("pythonw.exe")
    if exe.name.lower() == "python.exe" and windowed.exists():
        exe = windowed
    script_path = script or (Path(__file__).resolve().parent / "browser_blocked.py")
    return f'"{exe}" "{script_path}" "%1"'


def default_handler_icon(executable: str | None = None) -> str:
    """既定のアプリ一覧に表示するアイコンパス。"""
    base = Path(__file__).resolve().parent
    for candidate in (base / "geaspec.ico", base / "packaging" / "geaspec.ico"):
        if candidate.is_file():
            return f"{candidate},0"
    return f"{executable or sys.executable},0"


def register_browser_block_handler(
    reg: HkcuRegistry,
    command: str | None = None,
    icon_value: str | None = None,
) -> None:
    """HKCU\\Software\\Classes と RegisteredApplications に案内用 HTTP/HTTPS ハンドラーを登録する。"""
    cmd = command or browser_block_command()
    icon = default_handler_icon() if icon_value is None else icon_value

    reg.set_sz(CLASSES_PROGID_KEY, "", BROWSER_BLOCK_APP_NAME)
    reg.set_sz(CLASSES_PROGID_KEY, "URL Protocol", "")
    reg.set_sz(CLASSES_PROGID_KEY, "FriendlyTypeName", BROWSER_BLOCK_APP_NAME)
    reg.set_sz(rf"{CLASSES_PROGID_KEY}\Application", "ApplicationName", BROWSER_BLOCK_APP_NAME)
    reg.set_sz(rf"{CLASSES_PROGID_KEY}\Application", "ApplicationDescription", BROWSER_BLOCK_APP_DESC)
    if icon:
        reg.set_sz(rf"{CLASSES_PROGID_KEY}\DefaultIcon", "", icon)
    reg.set_sz(rf"{CLASSES_PROGID_KEY}\shell\open\command", "", cmd)

    reg.set_sz(START_MENU_INTERNET_KEY, "", BROWSER_BLOCK_APP_NAME)
    if icon:
        reg.set_sz(rf"{START_MENU_INTERNET_KEY}\DefaultIcon", "", icon)
    reg.set_sz(rf"{START_MENU_INTERNET_KEY}\shell\open\command", "", cmd)
    reg.set_sz(CAPABILITIES_KEY, "ApplicationName", BROWSER_BLOCK_APP_NAME)
    reg.set_sz(CAPABILITIES_KEY, "ApplicationDescription", BROWSER_BLOCK_APP_DESC)
    reg.set_sz(rf"{CAPABILITIES_KEY}\URLAssociations", "http", BROWSER_BLOCK_PROGID)
    reg.set_sz(rf"{CAPABILITIES_KEY}\URLAssociations", "https", BROWSER_BLOCK_PROGID)

    reg.set_sz(REGISTERED_APPS_KEY, BROWSER_BLOCK_REG_NAME, CAPABILITIES_KEY)


def unregister_browser_block_handler(reg: HkcuRegistry) -> None:
    """案内用 HTTP/HTTPS ハンドラーの HKCU 登録を削除する (他のアプリ登録には触らない)。"""
    reg.delete_value(REGISTERED_APPS_KEY, BROWSER_BLOCK_REG_NAME)
    reg.delete_tree(START_MENU_INTERNET_KEY)
    reg.delete_tree(CLASSES_PROGID_KEY)


def read_url_user_choice(reg: HkcuRegistry, scheme: str) -> str | None:
    """現在の http / https 既定アプリ ProgId を読み取る (Windows 11 24H2 の UserChoiceLatest にも対応)。"""
    scheme = scheme.strip().lower()
    for suffix in (r"UserChoiceLatest\ProgId", "UserChoice"):
        val = reg.get_value(rf"{URL_ASSOC_BASE}\{scheme}\{suffix}", "ProgId")
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def browser_handler_readiness(reg: HkcuRegistry) -> dict[str, object]:
    """HTTP / HTTPS の既定アプリが GeaspecNoBrowserURL に設定済みかを返す。"""
    http_prog = read_url_user_choice(reg, "http")
    https_prog = read_url_user_choice(reg, "https")
    target = BROWSER_BLOCK_PROGID.lower()
    http_ok = (http_prog or "").lower() == target
    https_ok = (https_prog or "").lower() == target
    ok = http_ok and https_ok
    return {
        "http": http_prog,
        "https": https_prog,
        "http_ok": http_ok,
        "https_ok": https_ok,
        "ok": ok,
        "status_text": "OK" if ok else "未設定",
    }


ADMIN_REFUSE_MESSAGE = (
    "管理者アカウントではオンにできません。"
    "普段使いのアカウントでブラウザが使えなくなるのを防ぐため、貸し出し専用の標準ユーザーでのみオンにできます。"
)
ADMIN_UNKNOWN_REFUSE_MESSAGE = (
    "アカウントの種類（標準ユーザーか管理者か）を確認できないため、安全のためオンにできません。"
)


def enable_dedicated_user_browser_block(
    reg: HkcuRegistry,
    *,
    is_admin: bool | None,
    command: str | None = None,
    icon_value: str | None = None,
    notify_policy: Callable[[], None] = broadcast_policy_change,
) -> str | None:
    """貸し出し専用ユーザー向けブラウザ遮断をオンにする (管理者アカウントでは必ず拒否)。

    DisallowRun は Windows が書き込みを拒む場合があるので、拒まれても失敗にはしない
    (適用できたかは disallow_run_applied で確かめる)。

    成功すれば None、拒否・失敗時は画面に出せる理由を返す。
    """
    if is_admin is True:
        return ADMIN_REFUSE_MESSAGE
    if is_admin is not False:
        return ADMIN_UNKNOWN_REFUSE_MESSAGE
    try:
        register_browser_block_handler(reg, command=command, icon_value=icon_value)
        try:
            apply_disallow_run(reg)
        except PermissionError:
            log.warning("DisallowRun は Windows の制限 (Policies キーは書き込み不可) で適用できませんでした")
        notify_policy()
    except OSError as exc:
        return f"ブラウザ遮断の登録に失敗しました: {exc}"
    return None


def disable_dedicated_user_browser_block(
    reg: HkcuRegistry,
    *,
    notify_policy: Callable[[], None] = broadcast_policy_change,
) -> str | None:
    """貸し出し専用ユーザー向けブラウザ遮断をオフにし、登録した HKCU 設定だけを元に戻す。"""
    try:
        unregister_browser_block_handler(reg)
        try:
            remove_disallow_run(reg)
        except PermissionError:
            log.warning("DisallowRun のエントリは Windows の制限で削除できませんでした (管理者が設定したもの)")
        notify_policy()
    except OSError as exc:
        return f"ブラウザ遮断の解除に失敗しました: {exc}"
    return None


# ---------------------------------------------------------------------------
# Virtual Desktop Streamer の VideosRootPath 読み取り専用チェック (絶対に書き換えない)
# ---------------------------------------------------------------------------

_WINDOWS_USER_DIR_RE = re.compile(r"^[A-Za-z]:\\Users\\([^\\]+)(?:\\|$)", re.IGNORECASE)


def read_vd_videos_root_path(settings_path: Path | None = None) -> tuple[bool, str | None]:
    """StreamerSettings.json から VideosRootPath を読み取り専用で取得する。

    戻り値: (ファイルが正常な JSON 辞書として読めたか, VideosRootPath の文字列または None)
    VD の設定ファイルには一切書き込まない。
    """
    path = settings_path or VD_STREAMER_SETTINGS_DEFAULT
    if not path.is_file():
        return False, None
    try:
        raw = path.read_text(encoding="utf-8-sig", errors="replace")
        data = json.loads(raw)
    except (OSError, ValueError):
        return False, None
    if not isinstance(data, dict):
        return False, None
    for key, val in data.items():
        if key.lower() == "videosrootpath":
            if isinstance(val, str) and val.strip():
                return True, val.strip()
            return True, None
    return True, None


def videos_path_other_user(
    path_text: str | None,
    current_user: str | None,
    user_profile: str | None = None,
) -> str | None:
    """path_text が別ユーザー (C:\\Users\\<他ユーザー>) のフォルダを指していればそのフォルダ名を返す。"""
    if not path_text:
        return None
    normalized = path_text.strip().strip('"').replace("/", "\\")
    match = _WINDOWS_USER_DIR_RE.match(normalized)
    if not match:
        return None
    folder = match.group(1)
    own_folders = {"public"}
    if current_user:
        own_folders.add(current_user.strip().lower())
    profile = user_profile if user_profile is not None else os.environ.get("USERPROFILE", "")
    if profile:
        prof_match = _WINDOWS_USER_DIR_RE.match(profile.strip().strip('"').replace("/", "\\"))
        if prof_match:
            own_folders.add(prof_match.group(1).lower())
    if folder.lower() in own_folders:
        return None
    return folder


def vd_videos_path_check(
    settings_path: Path | None = None,
    current_user: str | None = None,
    user_profile: str | None = None,
) -> tuple[bool | None, str | None, str | None]:
    """VD の VideosRootPath が別ユーザーを指していないか読み取り専用で確認する。

    戻り値: (安全か [True/False/None=判定不能], 別ユーザー名または None, 元のパスまたは None)
    """
    readable, raw_path = read_vd_videos_root_path(settings_path)
    if not readable:
        return None, None, None
    other = videos_path_other_user(raw_path, current_user=current_user, user_profile=user_profile)
    if other:
        return False, other, raw_path
    return True, None, raw_path


# ---------------------------------------------------------------------------
# Steam のユーザー別 AutoLoginUser (HKCU 読み取り専用)
# ---------------------------------------------------------------------------


def steam_auto_login_user(reg: HkcuRegistry | None = None) -> str | None:
    """HKCU\\Software\\Valve\\Steam\\AutoLoginUser を読み取る (ユーザーごとの Steam ログイン名)。"""
    registry = reg if reg is not None else default_hkcu_registry()
    val = registry.get_value(STEAM_HKCU_KEY, "AutoLoginUser")
    if isinstance(val, str) and val.strip():
        return val.strip()
    return None


# ---------------------------------------------------------------------------
# 別 Windows ユーザーでの同一トークン Geaspec Agent 二重起動の検知 (Global Mutex)
# ---------------------------------------------------------------------------


def token_mutex_name(token: str) -> str | None:
    """トークンの一方向ハッシュから PC 共通のミューテックス名を作る (生トークンは入れない)。"""
    tok = (token or "").strip()
    if not tok:
        return None
    digest = hashlib.sha256(f"geaspec-agent-token:{tok}".encode("utf-8")).hexdigest()[:24]
    return f"Global\\GeaspecAgent_Token_{digest}"


class MutexBackend(Protocol):
    def create_mutex(self, name: str) -> tuple[int, int]: ...
    def close_handle(self, handle: int) -> None: ...


class Win32MutexBackend:
    """Windows の CreateMutexW / CloseHandle を使う実装 (標準ユーザーで Global\\ ミューテックス作成可)。"""

    def create_mutex(self, name: str) -> tuple[int, int]:
        if sys.platform != "win32":
            return 0, 0
        try:
            import ctypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = int(k32.CreateMutexW(None, False, name) or 0)
            err = int(ctypes.get_last_error() or 0)
            return handle, err
        except OSError:
            return 0, 0

    def close_handle(self, handle: int) -> None:
        if sys.platform != "win32" or not handle:
            return
        try:
            import ctypes

            ctypes.windll.kernel32.CloseHandle(handle)
        except OSError:
            pass


_PROCESS_MUTEX_LOCK = threading.Lock()
_PROCESS_OWNED_MUTEXES: dict[str, tuple[int, int]] = {}  # name -> (handle, refcount)


class TokenDuplicateGuard:
    """同じトークンの Geaspec Agent が別の Windows ユーザー (別プロセス) で動いていないか検知する。

    - 同一プロセス内の複数インスタンス (テスト等) ではプロセス内参照カウントで自己衝突しない。
    - 別セッション / 別ユーザーが同じ Global\\ ミューテックスを保持していると、
      ERROR_ALREADY_EXISTS (183) または ERROR_ACCESS_DENIED (5) が返るため重複を検知できる。
    """

    def __init__(self, backend: MutexBackend | None = None, *, use_process_table: bool | None = None) -> None:
        self._backend: MutexBackend = backend or Win32MutexBackend()
        self._use_process_table = (backend is None) if use_process_table is None else use_process_table
        self._owned_name: str | None = None
        self._local_handle: int = 0
        self.duplicate_detected: bool = False

    def sync(self, token: str) -> bool:
        """現在のトークンで重複検知を更新し、他ユーザー側で重複起動していれば True を返す。"""
        name = token_mutex_name(token)
        if name is None:
            self.close()
            self.duplicate_detected = False
            return False
        if self._owned_name == name and not self.duplicate_detected:
            return False
        if self._owned_name and self._owned_name != name:
            self.close()

        if self._use_process_table:
            with _PROCESS_MUTEX_LOCK:
                existing = _PROCESS_OWNED_MUTEXES.get(name)
                if existing is not None:
                    handle, count = existing
                    _PROCESS_OWNED_MUTEXES[name] = (handle, count + 1)
                    self._owned_name = name
                    self.duplicate_detected = False
                    return False
                handle, err = self._backend.create_mutex(name)
                if handle and err == ERROR_ALREADY_EXISTS:
                    self._backend.close_handle(handle)
                    self.duplicate_detected = True
                    return True
                if not handle and err == ERROR_ACCESS_DENIED:
                    self.duplicate_detected = True
                    return True
                if handle:
                    _PROCESS_OWNED_MUTEXES[name] = (handle, 1)
                    self._owned_name = name
                self.duplicate_detected = False
                return False

        handle, err = self._backend.create_mutex(name)
        if handle and err == ERROR_ALREADY_EXISTS:
            self._backend.close_handle(handle)
            self.duplicate_detected = True
            return True
        if not handle and err == ERROR_ACCESS_DENIED:
            self.duplicate_detected = True
            return True
        if handle:
            self._local_handle = handle
            self._owned_name = name
        self.duplicate_detected = False
        return False

    def close(self) -> None:
        if self._use_process_table:
            if self._owned_name:
                name = self._owned_name
                self._owned_name = None
                with _PROCESS_MUTEX_LOCK:
                    existing = _PROCESS_OWNED_MUTEXES.get(name)
                    if existing is not None:
                        handle, count = existing
                        if count <= 1:
                            del _PROCESS_OWNED_MUTEXES[name]
                            self._backend.close_handle(handle)
                        else:
                            _PROCESS_OWNED_MUTEXES[name] = (handle, count - 1)
        else:
            if self._local_handle:
                handle = self._local_handle
                self._local_handle = 0
                self._owned_name = None
                self._backend.close_handle(handle)
        self.duplicate_detected = False

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:  # noqa: BLE001
            pass
