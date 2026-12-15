"""Geaspec 貸し手PC用 Host Agent (Windows 11)

セッションの流れ:
    1. check_vpn        VPNインターフェースが上がっているか確認 (任意)
    2. prepare_session  VRChat / SteamVR / ストリーマーを終了し、VRChatの痕跡を全削除。
                        設定の「先に起動するもの」(内蔵 GPU の PC の ALVR Dashboard など) を起動して待つ
    3. start_session    SteamVR のメニューを止め、ストリーマー (Virtual Desktop / ALVR) を起動。
                        VRChat は待機の中で、借り手の Quest がつながってから VR モードで起動する
                        (SteamVR は VRChat が立ち上げる。VR になったかは VRChat のログで確かめる)
    4. wait_for_session 指定時間の経過 / Ctrl+C / コンソールを閉じる操作 を待つ
    5. cleanup_session  再びプロセスを終了し、VRChatの痕跡を全削除
    6. セッションレポート(JSON)を保存し、StorageBackend へアップロード

依存: Python 3.10+ 標準ライブラリ + psutil

使い方:
    python host_agent.py --duration 30
    python host_agent.py --duration 30 --vpn-interface Tailscale
    python host_agent.py --cleanup-only
    python host_agent.py --duration 1 --dry-run

    # サーバーモード: 予約サイトに問い合わせ、予約の時間になったら自動でセッションを行う
    set PCVR_AGENT_TOKEN=pcvr_xxx
    python host_agent.py --server https://example.com
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import datetime as dt
import getpass
import io
import ipaddress
import json
import logging
import logging.handlers
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Iterable, Protocol

import psutil

from cover_screen import COVER_TEXT, CoverScreen
from dedicated_user import steam_auto_login_user, vd_videos_path_check
from lending_lockdown import (
    ALT_VKS,
    BROWSER_BLOCKED_MESSAGE,
    BROWSER_EXCLUDED_NAMES,
    BROWSER_PROCESS_NAMES,
    CTRL_VKS,
    SHIFT_VKS,
    WIN_VKS,
    BrowserGuard,
    ExplorerLock,
    ToastGuard,
    close_current_session_task_manager,
    is_shell_escape_key,
    recovery_mutex,
    run_parent_watcher,
    vd_touch_input_enabled,
)

if sys.platform == "win32":
    import winreg
else:  # テスト・dry-run 用に Windows 以外でも import できるようにする
    winreg = None  # type: ignore[assignment]

AGENT_NAME = "GeaspecAgent"
AGENT_VERSION = "0.7.57"
VD_MAX_USERNAMES = 4
log = logging.getLogger(AGENT_NAME)

# ---------------------------------------------------------------------------
# 設定
# ---------------------------------------------------------------------------

# VRChat の Steam アプリ番号は 438100 (https://store.steampowered.com/app/438100/)
# 「/vr」を付けて、VR モードで起動する (rungameid だと、デスクトップのまま起動することがある)
DEFAULT_VRCHAT_TARGET = "steam://launch/438100/vr"
# 0.5.5 までの既定値 (番号の誤り)。Steam が「ライセンスがありません」と出すので、読み込み時に直す
WRONG_VRCHAT_TARGET = "steam://rungameid/438110"
# 0.7.56 までの既定値 (デスクトップでも起動する形)。読み込み時に VR モードの形に直す
OLD_VRCHAT_TARGETS = (WRONG_VRCHAT_TARGET, "steam://rungameid/438100")
# SteamVR は Agent からは起動しない。VR モードの VRChat が立ち上げる
# (SteamVR だけが先に動いていると、借り手が SteamVR のライブラリからほかのゲームを起動できてしまう)
STEAMVR_READY_PROCESSES = ("vrserver.exe",)
# Quest がストリーマーにつながると動き出すプロセス (つながる前に VRChat を起動すると VR にならない)
HEADSET_PROCESSES = {
    "vd": ("VirtualDesktop.Server.exe",),
    # ALVR は Quest がつながると SteamVR (vrserver) を起動する
    "alvr": ("vrserver.exe",),
}
# VRChat のログ (output_log_*.txt) で、VR で起動できたかを見分ける
# 実機の VRChat ログは Unity のリッチテキストタグ付き (<b>[SteamVR]</b> Initialized 等) で出るためタグを除いて判定する
VRCHAT_VR_OK = "[SteamVR] Initialized"
VRCHAT_VR_FAILED = "Could not initialize OpenVR"
VRCHAT_VR_INIT_FAILED = "[SteamVR] Initialization failed"
_VRCHAT_RICH_TEXT_TAG = re.compile(r"</?[a-zA-Z][^>]*>")
# VRChat に「Steam でログイン」(= 貸し手の Steam アカウント) で入ったと分かる、ログの行 (正規表現・大文字小文字は見ない)。
# まだ実機のログで確かめていない候補 (2026-12-09 Gemini の調査)。設定ファイルの steam_login_patterns で差し替えられる。
# 誤って正しいメールのログインを閉じないよう、Steam での認証そのものを示す行だけにする
# (「Trying to login with steam」のような、試しただけの行は入れない)
DEFAULT_STEAM_LOGIN_PATTERNS = (
    r"Authenticated via steam\b",
    r"Third Party Login:\s*steam\b",
    r"Requesting Post auth/steam\b",
    r"User Authenticated:.*\bhasEmail:\s*False\b",
)
# メール (VRChat アカウント) で入ったと分かる行。見つかったら Steam ログインの知らせを消す
VRCHAT_EMAIL_LOGIN_PATTERNS = (
    r"Authenticated via vrchat\b",
    r"User Authenticated:.*\bhasEmail:\s*True\b",
)
# VRChat のショップ (VRChat+・クレジット・マーケット) で購入しようとしたと分かるログの行 (正規表現・大文字小文字は見ない)。
# PC (Steam) 版の購入は Steam のマイクロトランザクション (Steam ウォレット) で、ログインしている Steam アカウントに請求される。
# 起動時や通常利用時の読み込み・同期・初期化ログ (purchased / purchases / history / status / manager 等)
# を誤検知しないよう、末尾の \b と決済の開始・確認・認可の語に絞る。
# 設定ファイルの shop_patterns で差し替え・shop_block: false で無効化できる
_SHOP_START = (
    r"(?:start|started|starting|begin|beginning|initiate|initiated|initiating"
    r"|confirm|confirmed|confirming)"
)
_SHOP_NON_TXN = (
    r"(?!\s+(?:history|status|state|list|sync|info|details?|data|count|records?|"
    r"entitlements?|receipts?|manager|service|system|controller|client|handler|"
    r"cache|provider|module|config|settings?|button|ui|panel|page|view|tab|screen|menu)\b)"
)
DEFAULT_SHOP_PATTERNS = (
    r"\b(?:InitTxn|FinalizeTxn|MicroTxnAuthorizationResponse)\b",
    rf"\bSteam\b.{{0,40}}\b(?:purchase|purchasing|checkout|transaction)\b{_SHOP_NON_TXN}.{{0,30}}\b(?:{_SHOP_START}|authoriz\w*)\b",
    rf"\b{_SHOP_START}\b.{{0,20}}\bSteam\b.{{0,30}}\b(?:purchase|purchasing|checkout|transaction)\b{_SHOP_NON_TXN}",
    rf"\b{_SHOP_START}\b.{{0,25}}\b(?:purchase|purchasing|checkout)\b{_SHOP_NON_TXN}.{{0,40}}\b(?:VRC\+|VRChat\+|credits?\b|subscription\b)",
    rf"\[(?:Store|Economy|Marketplace|Wallet)\]\s+{_SHOP_START}\s+(?:purchase|purchasing|checkout|buy|transaction)\b{_SHOP_NON_TXN}",
    rf"\[(?:Store|Economy|Marketplace|Wallet)\]\s+(?:purchase|purchasing|checkout|buy|transaction)\b{_SHOP_NON_TXN}.{{0,30}}\b(?:{_SHOP_START}|authoriz\w*)\b",
)
SHOP_MESSAGE = "ショップは使えません"
SHOP_PROBLEM = ("VRChat のショップで購入しようとしたので、VRChat を閉じて起動し直しました。"
                "貸し出し中はショップ（VRChat+・クレジット・マーケット）は使えません")
STEAM_LOGIN_MESSAGE = "メールアドレス（VRChat アカウント）でログインしてください"
STEAM_LOGIN_PROBLEM = ("VRChat に Steam でログインしようとしたので、VRChat を起動し直しました。"
                       "Steam ではなく、メールアドレス（VRChat アカウント）でログインしてください")
# Steam が前の VRChat プロセス待ち (WaitingPrevProcess -> AppError_16) で詰まったときの再起動・案内
STEAM_PROCESS_NAMES = ("steam.exe",)
STEAM_RESTARTING_VR_MESSAGE = "Steam を再起動して VRChat を起動し直しています"
STEAM_RESTARTING_PROBLEM = ("Steam が VRChat を起動できない状態だったため、"
                            "Steam を再起動して VRChat を起動し直しています（1 分ほどお待ちください）")
STEAM_LAUNCH_FAILED_PROBLEM = ("Steam を再起動しても VRChat を起動できませんでした"
                               "（少し待ってから予約ページの「VRChat を起動」を押すか、運営に連絡してください）")
# Quest が Virtual Desktop でつながったとき、Tailscale (100.64.0.0/10) 経由でないときの注意
TAILSCALE_WARNING = "Quest の Tailscale をオンにしてからつなぎ直してください"
TAILSCALE_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
TAILSCALE_IPV6_NET = ipaddress.ip_network("fd7a:115c:a1e0::/48")
# Tailscale のローカル MagicDNS (100.64.0.0/10 の中にあるが Quest ではないので必ず除外する)
TAILSCALE_MAGIC_DNS = frozenset({"100.100.100.100", "fd7a:115c:a1e0::53"})
VD_SERVER_PROCESSES = ("VirtualDesktop.Server.exe",)
VD_STREAMING_PORTS = frozenset({38810, 38820, 38830, 38840})
VD_CONTROL_IGNORE_PORTS = frozenset({53, 80, 443, 853, 5353})
# 貸し出し中に動いてよいアプリ (これ以外を Steam や SteamVR から起動したら、すぐに閉じる)
ALLOWED_APP_NAMES = {
    "vrchat.exe", "start_protected_game.exe", "easyanticheat.exe", "easyanticheat_eos.exe",
    "unitycrashhandler64.exe", "conhost.exe", "werfault.exe",
}
ALLOWED_APP_PREFIXES = ("virtualdesktop.", "alvr")
# このプロセスから起動されたものを見張る (Steam のライブラリ・SteamVR のメニューから起動したゲームやアプリ)
LAUNCHER_PARENTS = {
    "steam.exe", "vrmonitor.exe", "vrserver.exe", "vrdashboard.exe", "vrstartup.exe",
    "vrwebhelper.exe", "vrcompositor.exe",
}
# 予約サイトの引っ越し (前のアドレス → 新しいアドレス)。前の版で保存したアドレスは、新しい方につなぐ
MOVED_SERVERS = {"https://lg.tail0f59a0.ts.net": "https://geaspec.com"}
DEFAULT_ALVR_PATH = r"C:\Program Files\ALVR\ALVR Launcher.exe"
DEFAULT_VD_PATH = r"C:\Program Files\Virtual Desktop Streamer\VirtualDesktop.Streamer.exe"

# 終了順序に意味がある: VRChat -> SteamVR -> ALVR
# (VRChat が先に終わらないと、終了時にレジストリやファイルを書き戻してしまう)
VRCHAT_PROCESSES = (
    "VRChat.exe",
    # EasyAntiCheat の起動ラッパー。貸し出し専用PCであることを前提に対象へ含める
    "start_protected_game.exe",
)
STEAMVR_PROCESSES = (
    "vrmonitor.exe",
    "vrserver.exe",
    "vrcompositor.exe",
    "vrdashboard.exe",
    "vrwebhelper.exe",
    "vrstartup.exe",
)
ALVR_PROCESSES = (
    "ALVR Dashboard.exe",
    "ALVR Launcher.exe",
)
# VirtualDesktop.Service.exe (Windows サービス) は止めない。止めると再起動まで接続できなくなる
VD_PROCESSES = ("VirtualDesktop.Streamer.exe",)

STREAMERS = {
    "vd": {"label": "Virtual Desktop", "processes": VD_PROCESSES, "path": DEFAULT_VD_PATH, "env": "VD_STREAMER_PATH"},
    "alvr": {"label": "ALVR", "processes": ALVR_PROCESSES, "path": DEFAULT_ALVR_PATH, "env": "ALVR_PATH"},
}

VRCHAT_REGISTRY_KEY = r"Software\VRChat\VRChat"

# Known Folder ID (Windows)
FOLDERID_LOCAL_APPDATA_LOW = "{A520A1A4-1780-4FF6-BD18-167343C5AF16}"
FOLDERID_PICTURES = "{33E28130-4E1E-4676-835A-98395C3BC3BB}"

# 借り手の予約ページへ出す「この PC ではブラウザは開けません」を自動で消すまでの秒数
BROWSER_NOTICE_PAGE_SECONDS = 60.0

# 残り時間をアナウンスするタイミング (秒)
ANNOUNCE_AT = (30 * 60, 10 * 60, 5 * 60, 60)
# 終わりの片づけの間、覆いの画面の真ん中に出す文字
COVER_TEXT_CLEANUP = "Geaspec：貸し出しを終えています…"
# VRChat が VR で動いている間 (借り手が VD でデスクトップに切り替えたときに見える)
COVER_TEXT_LENDING = "Geaspec：貸し出し中です（VRChat はヘッドセットに表示されています）"


@dataclass
class AgentConfig:
    duration_min: float | None
    vrchat_target: str = DEFAULT_VRCHAT_TARGET
    streamer: str = "vd"
    streamer_path: Path = Path(DEFAULT_VD_PATH)
    # サーバーモードで渡される借り手の Meta ユーザー名 (Virtual Desktop の接続許可用)
    borrower_meta_username: str | None = None
    # 貸し手が Virtual Desktop Streamer に貼り終わって「準備済み」にしたか
    vd_ready: bool = False
    # 利用中は、この PC のキーボードとマウスを止める (VR の操作には影響しない)
    block_input: bool = True
    # 貸し出しの準備から片づけまで、explorer.exe (タスクバー・スタートメニュー) を止めて終わったら戻す
    lock_explorer: bool = True
    # 貸し出しの準備から片づけまで、ブラウザを閉じて新しい起動もすぐ閉じる (msedgewebview2 は対象外)
    block_browser: bool = True
    # 貸し出しの準備から VRChat が VR で立ち上がるまで (と片づけの間)、デスクトップを黒い覆いで隠す
    cover_screen: bool = True
    launch_delay_sec: float = 2.0
    # 貸し出しの前に起動しておくもの (実行ファイルのパス)。内蔵 GPU だけの PC では
    # ALVR Dashboard を先に起動しないと、SteamVR が GPU を認識しない
    launch_first: list[str] = field(default_factory=list)
    # 先に起動したものが立ち上がってから、次 (SteamVR) に進むまで待つ秒数
    launch_first_wait_sec: float = 15.0
    # Quest がつながったと見なすプロセス (空ならストリーマーごとの既定 HEADSET_PROCESSES)
    headset_processes: list[str] = field(default_factory=list)
    # VR で起動できなかったときに、VRChat を閉じて起動し直す回数の上限
    vr_retry_max: int = 3
    # VRChat に「Steam でログイン」(貸し手の Steam アカウント) で入ったら、閉じてログイン情報を消し、起動し直す
    steam_login_block: bool = True
    # Steam でのログインと見なすログの行 (正規表現)。空なら DEFAULT_STEAM_LOGIN_PATTERNS
    steam_login_patterns: list[str] = field(default_factory=list)
    # 続けて Steam でログインされたら、この回数で起動し直すのをやめて知らせる (予約ページの「VRChat を起動」で再開)
    steam_login_retry_max: int = 3
    # VRChat のショップで購入しようとしたら、VRChat を閉じて起動し直す (貸し手の Steam アカウントに請求させない)
    shop_block: bool = True
    # 購入と見なすログの行 (正規表現)。空なら DEFAULT_SHOP_PATTERNS
    shop_patterns: list[str] = field(default_factory=list)
    # SteamVR (vrserver) が動き出してから、Quest を認識したと見なすまでの秒数
    steamvr_settle_sec: float = 10.0
    # VR にならなかったあと、SteamVR が Quest を認識するのを待つ最長の秒数 (過ぎたら知らせて起動し直す)
    vr_fail_wait_sec: float = 120.0
    # VRChat のログのフォルダ (None なら LocalLow\VRChat\VRChat)。テストで差し替える
    vrchat_log_dir: Path | None = None
    # VRChat を起動してから、この秒数のうちに VRChat.exe が動かなければ、起動できなかったとみなす
    vrchat_start_timeout_sec: float = 180.0
    # Steam が WaitingPrevProcess / AppError_16 で VRChat を起動できないときに Steam を再起動する設定
    # (実機 lg 12/09 23:05・23:23 で SteamVR 稼働中の -shutdown 完了は 14 秒だったため、余裕を見て 45 秒)
    steam_restart_max: int = 2
    steam_shutdown_timeout_sec: float = 45.0
    steam_restart_settle_sec: float = 2.0
    steam_start_timeout_sec: float = 60.0
    steam_ready_wait_sec: float = 10.0
    steam_post_login_sec: float = 3.0
    steam_waiting_prev_timeout_sec: float = 15.0
    steam_log_path: Path | None = None
    # 利用中にストリーマー (Virtual Desktop Streamer) が止まったら起動し直す
    streamer_watch: bool = True
    # 借り手が VRChat を閉じたら、この秒数のあとにもう一度起動する (VRChat の外に出られないようにする)
    vrchat_restart_after_sec: float = 3.0
    vrchat_check_sec: float = 5.0
    # VR の中 (左手首) に残り時間を出す
    vr_timer: bool = True
    kill_timeout_sec: float = 10.0
    # SteamVR・ストリーマーを正規の方法で閉じてから、自分で終わるのを待つ最長の秒数 (過ぎたら力ずく)
    graceful_close_sec: float = 20.0
    vpn_interface: str | None = None
    # Geaspec AI の試作: この PC の AI (Ollama) を貸すか (貸す人が設定で選ぶ。最初は貸さない)
    ai_share: bool = False
    ai_model: str = ""
    registry_baseline: Path | None = None
    keep_screenshots: bool = False
    report_dir: Path | None = None
    dry_run: bool = False
    # テストで差し替えられるよう、削除対象ディレクトリは外から渡せるようにしておく
    wipe_targets: list[Path] = field(default_factory=list)
    # VRChat のスクリーンショットの保存先 (None なら Pictures\VRChat)
    screenshot_dir: Path | None = None


# ---------------------------------------------------------------------------
# Windows パス解決
# ---------------------------------------------------------------------------


def _known_folder(folder_id: str) -> Path | None:
    """SHGetKnownFolderPath でフォルダを解決する (OneDrive リダイレクトにも追従)。"""
    if sys.platform != "win32":
        return None
    try:
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        guid = GUID.from_buffer_copy(uuid.UUID(folder_id).bytes_le)
        out = ctypes.c_wchar_p()
        hr = ctypes.windll.shell32.SHGetKnownFolderPath(
            ctypes.byref(guid), 0, None, ctypes.byref(out)
        )
        if hr != 0:
            return None
        try:
            return Path(out.value) if out.value else None
        finally:
            ctypes.windll.ole32.CoTaskMemFree(out)
    except Exception as exc:  # noqa: BLE001 - フォールバックするので落とさない
        log.debug("SHGetKnownFolderPath に失敗: %s", exc)
        return None


def _user_profile() -> Path | None:
    profile = os.environ.get("USERPROFILE")
    return Path(profile) if profile else None


def local_appdata_low() -> Path | None:
    """%USERPROFILE%\\AppData\\LocalLow (LocalLow は Local の中ではなく隣にある)。"""
    found = _known_folder(FOLDERID_LOCAL_APPDATA_LOW)
    if found:
        return found
    profile = _user_profile()
    return profile / "AppData" / "LocalLow" if profile else None


def pictures_dir() -> Path | None:
    found = _known_folder(FOLDERID_PICTURES)
    if found:
        return found
    profile = _user_profile()
    return profile / "Pictures" if profile else None


def vrchat_data_dir() -> Path | None:
    base = local_appdata_low()
    return base / "VRChat" / "VRChat" if base else None


def default_wipe_targets(keep_screenshots: bool) -> list[Path]:
    """削除対象。ファイル名を列挙せず、VRChat のフォルダごと消す。

    - LocalLow\\VRChat\\VRChat : Cookie / config.json / ログ / キャッシュ (Cache-WindowsPlayer 含む)
    - %TEMP%\\VRChat           : Unity の一時ファイル
    - Pictures\\VRChat          : 借り手が撮ったスクリーンショット
    """
    targets: list[Path] = []
    data = vrchat_data_dir()
    if data:
        targets.append(data)
    temp = os.environ.get("TEMP")
    if temp:
        targets.append(Path(temp) / "VRChat")
    if not keep_screenshots:
        pics = pictures_dir()
        if pics:
            targets.append(pics / "VRChat")
    return targets


def agent_home() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base) / AGENT_NAME
    try:
        return Path.home() / ".local" / "share" / AGENT_NAME
    except RuntimeError:
        # ホームフォルダが分からない環境 (環境変数が空など) でも落とさない
        return Path.cwd() / AGENT_NAME


# ---------------------------------------------------------------------------
# ストレージ (将来クラウドストレージに差し替えるための拡張ポイント)
# ---------------------------------------------------------------------------


class StorageBackend(Protocol):
    def upload(self, local_path: Path, remote_key: str) -> None: ...


class LocalDirectoryStorage:
    """ローカルフォルダへコピーする実装。

    OneDrive / Google Drive などの同期フォルダを指定すれば、
    それだけでクラウドに上がる。S3 等へ直接送る場合は同じ upload() を持つ
    クラスを追加して build_storage() で切り替える。
    """

    def __init__(self, root: Path) -> None:
        self.root = root

    def upload(self, local_path: Path, remote_key: str) -> None:
        dest = self.root / remote_key
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(local_path, dest)


def build_storage(cfg: AgentConfig) -> StorageBackend | None:
    if cfg.report_dir:
        return LocalDirectoryStorage(cfg.report_dir)
    return None


# ---------------------------------------------------------------------------
# 低レベル操作
# ---------------------------------------------------------------------------


class AgentError(Exception):
    pass


def kill_processes(
    names: Iterable[str], timeout: float, dry_run: bool = False
) -> list[str]:
    """名前が一致するプロセスを terminate -> 待機 -> kill する。失敗内容を返す。"""
    wanted = {n.lower() for n in names}
    errors: list[str] = []
    targets: list[psutil.Process] = []
    for proc in psutil.process_iter(["name"]):
        try:
            name = proc.info.get("name") or ""
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if name.lower() in wanted:
            targets.append(proc)

    if not targets:
        return errors

    for proc in targets:
        label = f"{proc.info.get('name')} (pid={proc.pid})"
        if dry_run:
            log.info("[dry-run] 終了対象: %s", label)
            continue
        log.info("プロセスを終了します: %s", label)
        try:
            proc.terminate()
        except psutil.NoSuchProcess:
            pass
        except psutil.AccessDenied as exc:
            errors.append(f"{label} の終了が拒否されました: {exc}")
            log.error("%s の終了が拒否されました (管理者権限が必要な可能性): %s", label, exc)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{label} の終了に失敗: {exc}")
            log.error("%s の終了に失敗: %s", label, exc)

    if dry_run:
        return errors

    _, alive = psutil.wait_procs(targets, timeout=timeout)
    for proc in alive:
        log.warning("応答しないため強制終了します: pid=%s", proc.pid)
        try:
            proc.kill()
        except psutil.NoSuchProcess:
            pass
        except Exception as exc:  # noqa: BLE001
            log.error("pid=%s の強制終了に失敗: %s", proc.pid, exc)

    if alive:
        _, still_alive = psutil.wait_procs(alive, timeout=timeout)
        for proc in still_alive:
            msg = f"pid={proc.pid} が終了しませんでした"
            errors.append(msg)
            log.error(msg)
    return errors


WM_CLOSE = 0x0010
# SteamVR を閉じる合図を送る先 (SteamVR の画面。閉じると vrserver・vrcompositor なども自分で終わる)
STEAMVR_MONITOR = "vrmonitor.exe"


def post_close_to_windows(pids: Iterable[int]) -> int:
    """pids のプロセスの、いちばん上のウィンドウに「閉じて」(WM_CLOSE) を送る。送った数を返す。

    右上の × を押したのと同じで、アプリが自分で後片づけをして終わる (力ずくの TerminateProcess ではない)。
    Windows 以外・ウィンドウのないプロセスでは何もしない。
    """
    if sys.platform != "win32":
        return 0
    from ctypes import wintypes

    wanted = set(pids)
    if not wanted:
        return 0
    user32 = ctypes.windll.user32
    user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    user32.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    sent = [0]

    def on_window(hwnd, _lparam):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in wanted and user32.PostMessageW(hwnd, WM_CLOSE, 0, 0):
            sent[0] += 1
        return True

    user32.EnumWindows(enum_proc(on_window), 0)
    return sent[0]


def _find_processes(names: Iterable[str]) -> list[psutil.Process]:
    wanted = {n.lower() for n in names}
    found = []
    for proc in psutil.process_iter(["name"]):
        try:
            if (proc.info.get("name") or "").lower() in wanted:
                found.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return found


def close_processes(names: Iterable[str], timeout: float, dry_run: bool = False,
                    signal_names: Iterable[str] | None = None,
                    closer: Callable[[Iterable[int]], int] = post_close_to_windows,
                    kill_timeout: float = 10.0) -> tuple[list[str], list[str]]:
    """名前が一致するプロセスを、まず正規の方法で閉じ、timeout 秒待っても終わらないものだけ力ずくで終わらせる。

    signal_names: 閉じる合図を送る相手 (省略時は names 全部)。SteamVR は vrmonitor に送れば、ほかも自分で終わる。
    返り値: (失敗の内容, 力ずくで終わらせたプロセス名)。
    """
    names = tuple(names)
    targets = _find_processes(names)
    if not targets:
        return [], []
    if dry_run:
        for proc in targets:
            log.info("[dry-run] 閉じる対象: %s (pid=%s)", proc.info.get("name"), proc.pid)
        return [], []
    signal = {n.lower() for n in (signal_names or names)}
    pids = [p.pid for p in targets if (p.info.get("name") or "").lower() in signal]
    label = ", ".join(sorted({p.info.get("name") or "?" for p in targets}))
    try:
        sent = closer(pids)
    except Exception as exc:  # noqa: BLE001 - 合図を送れなくても、最後は力ずくで終わらせる
        log.warning("閉じる合図を送れませんでした (%s): %s", label, exc)
        sent = 0
    log.info("プロセスを閉じます (正規の終了・ウィンドウ %d 個に合図): %s", sent, label)
    wait_sec = timeout if sent else min(timeout, 1.0)
    _, alive = psutil.wait_procs(targets, timeout=wait_sec)
    if not alive:
        log.info("自分で終わりました: %s", label)
        return [], []
    forced = sorted({p.info.get("name") or "?" for p in alive})
    log.warning("%.0f 秒待っても終わらないため、力ずくで終了します: %s", wait_sec, ", ".join(forced))
    errors = kill_processes(forced, kill_timeout, dry_run)
    return errors, forced


def is_safe_wipe_target(path: Path) -> bool:
    """誤設定 (環境変数が空など) でドライブやホームを消す事故を防ぐ。"""
    if not path.is_absolute():
        return False
    try:
        resolved = path.resolve(strict=False)
    except OSError:
        return False
    if len(resolved.parts) < 3:
        return False
    if resolved.name.lower() != "vrchat":
        return False
    profile = _user_profile()
    if profile and resolved == profile.resolve(strict=False):
        return False
    return True


# クラウドに同期されるフォルダ。中身を消すとクラウド側からも消えるため、削除しない
CLOUD_SYNC_ENV = ("OneDrive", "OneDriveCommercial", "OneDriveConsumer")
CLOUD_SYNC_NAMES = ("onedrive", "dropbox", "google drive", "googledrive", "icloud drive", "iclouddrive")


def cloud_sync_root_of(path: Path) -> str | None:
    """path がクラウド同期フォルダの中なら、その名前を返す。"""
    try:
        resolved = path.resolve(strict=False)
    except OSError:
        resolved = path
    for env in CLOUD_SYNC_ENV:
        value = os.environ.get(env)
        if not value:
            continue
        try:
            root = Path(value).resolve(strict=False)
        except OSError:
            continue
        if resolved == root or root in resolved.parents:
            return root.name or value
    # 環境変数がなくても、フォルダ名で判定する (例: "OneDrive - 長野県立大学")
    for part in resolved.parts:
        if part.lower().startswith(CLOUD_SYNC_NAMES):
            return part
    return None


def _clear_readonly_and_retry(func, path, _exc_info) -> None:
    """rmtree 用: 読み取り専用属性を外して再実行する。"""
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except Exception:  # noqa: BLE001 - 外側のリトライに任せる
        pass


def wipe_directory(
    path: Path, retries: int = 3, dry_run: bool = False
) -> list[str]:
    """ディレクトリを丸ごと削除する。ロック中のファイルに備えてリトライする。"""
    if not is_safe_wipe_target(path):
        msg = f"安全でないパスのため削除を中止しました: {path}"
        log.error(msg)
        return [msg]
    if not path.exists() and not path.is_symlink():
        log.info("存在しないためスキップ: %s", path)
        return []
    if dry_run:
        log.info("[dry-run] 削除対象: %s", path)
        return []

    delay = 1.0
    for attempt in range(1, retries + 1):
        try:
            if path.is_symlink() or path.is_file():
                path.unlink()
            else:
                if sys.version_info >= (3, 12):
                    shutil.rmtree(path, onexc=_clear_readonly_and_retry)
                else:
                    shutil.rmtree(path, onerror=_clear_readonly_and_retry)
        except FileNotFoundError:
            pass
        except Exception as exc:  # noqa: BLE001
            log.warning("削除に失敗 (%d/%d): %s: %s", attempt, retries, path, exc)

        if not path.exists():
            log.info("削除しました: %s", path)
            return []
        if attempt < retries:
            time.sleep(delay)
            delay *= 2

    leftovers = _list_leftovers(path)
    msg = f"削除しきれませんでした: {path} (残り {len(leftovers)} 件)"
    log.error(msg)
    for item in leftovers[:20]:
        log.error("  残存: %s", item)
    return [msg]


def _list_leftovers(path: Path) -> list[Path]:
    try:
        return [p for p in path.rglob("*")] or [path]
    except OSError:
        return [path]


def delete_registry_tree(subkey: str, dry_run: bool = False) -> list[str]:
    """HKCU\\<subkey> を配下ごと削除する。VRChat の PlayerPrefs (ログイン状態含む)。"""
    if winreg is None:
        log.info("Windows 以外のためレジストリ操作をスキップ: HKCU\\%s", subkey)
        return []
    if dry_run:
        log.info("[dry-run] レジストリ削除対象: HKCU\\%s", subkey)
        return []
    try:
        _delete_reg_tree(winreg.HKEY_CURRENT_USER, subkey)
        log.info("レジストリを削除しました: HKCU\\%s", subkey)
        return []
    except FileNotFoundError:
        log.info("レジストリキーが無いためスキップ: HKCU\\%s", subkey)
        return []
    except Exception as exc:  # noqa: BLE001
        msg = f"レジストリ削除に失敗: HKCU\\{subkey}: {exc}"
        log.error(msg)
        return [msg]


def _delete_reg_tree(root, subkey: str) -> None:
    access = winreg.KEY_READ | winreg.KEY_WRITE
    with winreg.OpenKey(root, subkey, 0, access) as key:
        while True:
            try:
                child = winreg.EnumKey(key, 0)
            except OSError:
                break
            _delete_reg_tree(root, f"{subkey}\\{child}")
    winreg.DeleteKey(root, subkey)


def import_registry_baseline(reg_file: Path, dry_run: bool = False) -> list[str]:
    """貸し手が用意した既定設定 (.reg) を書き戻す。画質・音量などの初期値用。"""
    if dry_run:
        log.info("[dry-run] レジストリ既定値を読み込み: %s", reg_file)
        return []
    if not reg_file.is_file():
        msg = f"レジストリ既定値ファイルが見つかりません: {reg_file}"
        log.error(msg)
        return [msg]
    try:
        subprocess.run(
            ["reg", "import", str(reg_file)],
            check=True,
            capture_output=True,
            text=True,
        )
        log.info("レジストリ既定値を読み込みました: %s", reg_file)
        return []
    except Exception as exc:  # noqa: BLE001
        msg = f"レジストリ既定値の読み込みに失敗: {exc}"
        log.error(msg)
        return [msg]


def is_interface_up(name: str) -> bool:
    stats = psutil.net_if_stats().get(name)
    return bool(stats and stats.isup)


def _normalize_ip(ip_text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    raw = str(ip_text or "").strip()
    if not raw:
        return None
    if "%" in raw:
        raw = raw.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def is_tailscale_ip(ip_text: str) -> bool:
    """アドレスが Tailscale の範囲 (100.64.0.0/10、または IPv6 fd7a:115c:a1e0::/48) か (MagicDNS は除外)。"""
    addr = _normalize_ip(ip_text)
    if addr is None or str(addr) in TAILSCALE_MAGIC_DNS:
        return False
    if isinstance(addr, ipaddress.IPv4Address):
        return addr in TAILSCALE_CGNAT_NET
    return addr in TAILSCALE_IPV6_NET


def _is_usable_peer_ip(ip_text: str) -> bool:
    addr = _normalize_ip(ip_text)
    if addr is None or str(addr) in TAILSCALE_MAGIC_DNS:
        return False
    return not (addr.is_loopback or addr.is_unspecified or addr.is_link_local or addr.is_multicast)


def vd_peer_ips(connections=None, processes=None) -> list[str]:
    """VirtualDesktop.Server.exe の確立済みストリーミング接続の通信相手 IP 一覧を返す (重複なし)。

    MagicDNS (100.100.100.100) や DNS/HTTP/HTTPS (53/80/443 等)、未確立の接続、
    VD ストリーミングポート (38810/38820/38830/38840) 以外の外部通信 (STUN・制御サーバー等) は除外し、
    確立した相手が分からないときは空リストを返す (誤警告を出さない)。
    """
    wanted = {n.lower() for n in VD_SERVER_PROCESSES}
    vd_pids: set[int] = set()
    if processes is not None:
        for item in processes:
            info = getattr(item, "info", item)
            name = str(info.get("name") or "").lower()
            pid = int(info.get("pid") or 0)
            if pid and name in wanted:
                vd_pids.add(pid)
    else:
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                name = str(proc.info.get("name") or "").lower()
                pid = int(proc.info.get("pid") or 0)
            except (psutil.NoSuchProcess, psutil.AccessDenied, TypeError, ValueError):
                continue
            if pid and name in wanted:
                vd_pids.add(pid)
    if not vd_pids:
        return []

    if connections is None:
        try:
            connections = psutil.net_connections(kind="inet")
        except (psutil.Error, OSError) as exc:
            log.debug("Virtual Desktop の接続先一覧を取得できませんでした: %s", exc)
            return []

    streaming_peers: list[str] = []
    for conn in connections:
        pid = getattr(conn, "pid", None)
        if pid not in vd_pids:
            continue
        raddr = getattr(conn, "raddr", None)
        if not raddr:
            continue
        rip = getattr(raddr, "ip", None) or (raddr[0] if len(raddr) >= 1 else "")
        rport = getattr(raddr, "port", None)
        if rport is None and len(raddr) >= 2:
            rport = raddr[1]
        if not _is_usable_peer_ip(str(rip)):
            continue
        laddr = getattr(conn, "laddr", None)
        lport = getattr(laddr, "port", None) if laddr else None
        if lport is None and laddr and len(laddr) >= 2:
            lport = laddr[1]
        if rport in VD_CONTROL_IGNORE_PORTS or lport in VD_CONTROL_IGNORE_PORTS:
            continue
        if lport not in VD_STREAMING_PORTS and rport not in VD_STREAMING_PORTS:
            continue
        ctype = getattr(conn, "type", None)
        status = str(getattr(conn, "status", "") or "").upper()
        if ctype == socket.SOCK_STREAM and status != "ESTABLISHED":
            continue
        if ctype != socket.SOCK_DGRAM and status and status != "ESTABLISHED":
            continue
        ip_str = str(rip)
        if ip_str not in streaming_peers:
            streaming_peers.append(ip_str)
    return streaming_peers


def check_vd_tailscale(connections=None, processes=None) -> tuple[bool | None, list[str]]:
    """Virtual Desktop の通信相手が Tailscale (100.64.0.0/10) か判定する。

    返り値: (True=Tailscale経由 / False=Tailscale以外 / None=判定できない, 相手IP一覧)。
    """
    peers = vd_peer_ips(connections=connections, processes=processes)
    if not peers:
        return None, []
    return any(is_tailscale_ip(ip) for ip in peers), peers


TASK_MANAGER_POLICY_KEY = r"Software\Microsoft\Windows\CurrentVersion\Policies\System"


def set_task_manager_locked(locked: bool, dry_run: bool = False) -> list[str]:
    """利用中だけ、このユーザーでタスクマネージャーを開けないようにする。問題があれば警告文を返す。"""
    if dry_run:
        log.info("[dry-run] タスクマネージャーを%s", "止める" if locked else "戻す")
        return []
    if winreg is None:
        return []
    try:
        if locked:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, TASK_MANAGER_POLICY_KEY) as key:
                winreg.SetValueEx(key, "DisableTaskMgr", 0, winreg.REG_DWORD, 1)
        else:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, TASK_MANAGER_POLICY_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, "DisableTaskMgr")
    except FileNotFoundError:
        return []
    except OSError as exc:
        return [f"タスクマネージャーの設定を変えられませんでした: {exc}"]
    return []


STEAM_DEFAULT_DIR = r"C:\Program Files (x86)\Steam"
VRCHAT_APP_ID = 438100


def steam_root() -> Path | None:
    """Steam のフォルダ。入っていなければ None (レジストリの SteamPath → いつもの場所の順に探す)。"""
    candidates: list[Path] = []
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
                candidates.append(Path(winreg.QueryValueEx(key, "SteamPath")[0]))
        except OSError:
            pass
    candidates.append(Path(STEAM_DEFAULT_DIR))
    return next((p for p in candidates if (p / "steam.exe").is_file()), None)


def steam_library_dirs(root: Path) -> list[Path]:
    """ゲームを入れる場所 (Steam のフォルダと、libraryfolders.vdf に書かれた追加の場所)。"""
    dirs = [root]
    try:
        text = (root / "steamapps" / "libraryfolders.vdf").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return dirs
    for match in re.finditer(r'"path"\s+"([^"]+)"', text):
        path = Path(match.group(1).replace("\\\\", "\\"))
        if path not in dirs:
            dirs.append(path)
    return dirs


def is_steam_app_installed(root: Path | None, app_id: int = VRCHAT_APP_ID) -> bool:
    """Steam でそのゲーム (ふつうは VRChat) を入れてあるか。"""
    if root is None:
        return False
    return any((d / "steamapps" / f"appmanifest_{app_id}.acf").is_file() for d in steam_library_dirs(root))


_STEAM_APP_ID_RE = re.compile(r"\bAppID\s+(\d+)\b", re.IGNORECASE)
_STEAM_APP_ERROR_16_RE = re.compile(r"LaunchApp\s+failed\s+with\s+AppError_16\b", re.IGNORECASE)
_STEAM_WAITING_PREV_RE = re.compile(r"LaunchApp\s+changed\s+task\s+to\s+WaitingPrevProcess\b", re.IGNORECASE)


def steam_console_log_path(root: Path | None) -> Path | None:
    """Steam のコンソールログ (Steam\\logs\\console_log.txt)。"""
    return (root / "logs" / "console_log.txt") if root is not None else None


def read_steam_log_from(path: Path | None, offset: int) -> tuple[str, int]:
    """Steam のログの offset バイト目から後ろを読む (Steam 再起動で小さくなったら先頭から)。"""
    if path is None:
        return "", 0
    try:
        size = path.stat().st_size
        if size < offset:
            offset = 0
        with path.open("rb") as f:
            f.seek(offset)
            data = f.read()
    except OSError:
        return "", offset
    end = data.rfind(b"\n")
    if end < 0:
        return "", offset
    chunk = data[:end + 1]
    return chunk.decode("utf-8", errors="replace"), offset + len(chunk)


def steam_launch_error_in_log(text: str, app_id: int = VRCHAT_APP_ID) -> tuple[str, str] | None:
    """Steam の console_log.txt から VRChat の起動詰まり (AppError_16 / WaitingPrevProcess) を見つける。

    返り値: ("app_error_16", 行) / ("waiting_prev", 行) / なければ None。
    同じ塊に両方あれば確定の失敗 ("app_error_16") を優先する。
    """
    waiting: tuple[str, str] | None = None
    for line in text.splitlines():
        m_id = _STEAM_APP_ID_RE.search(line)
        if m_id and int(m_id.group(1)) != app_id:
            continue
        if _STEAM_APP_ERROR_16_RE.search(line):
            return ("app_error_16", line.strip())
        if _STEAM_WAITING_PREV_RE.search(line):
            waiting = ("waiting_prev", line.strip())
    return waiting


def steam_is_ready(exclude_pids: Iterable[int] = ()) -> bool | None:
    """Steam が起動してログイン済みかをレジストリ (ActiveProcess) で確認する。確認できなければ None。

    exclude_pids には再起動前の古い steam.exe の PID を渡す。
    -shutdown 直後のレジストリ反映遅延で古い PID を拾って早判定するのを防ぐため、
    古い PID と一致する場合や実在する steam.exe の PID と一致しない場合は False を返す。
    """
    if sys.platform != "win32" or winreg is None:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam\ActiveProcess") as key:
            pid = int(winreg.QueryValueEx(key, "pid")[0])
            active_user = int(winreg.QueryValueEx(key, "ActiveUser")[0])
    except (OSError, TypeError, ValueError):
        return None
    if pid <= 0 or active_user <= 0:
        return False
    if pid in set(exclude_pids):
        return False
    live_pids = {p.pid for p in _find_processes(STEAM_PROCESS_NAMES)}
    if live_pids and pid not in live_pids:
        return False
    return True


# 貸し出し中に、VR の中から Steam (ストア・ライブラリ・フレンド) を触られないようにする。
# SteamVR のメニュー (ダッシュボード) は VR のコントローラーで開くので、キーボードとマウスを止めても防げない。
# 貸し出しの間だけ steamvr.vrsettings を書き換えてメニューを止め、終わったら元の値に戻す。
STEAMVR_LOCK_SETTINGS = (
    ("dashboard", "enableDashboard", False),  # システムボタンでメニューを開かない
    ("dashboard", "arcadeMode", True),  # メニューが出ても、ライブラリ・ストア・デスクトップを出さない
    ("steamvr", "enableHomeApp", False),  # SteamVR Home (ストアに行ける部屋) を出さない
    ("steamvr", "startDashboardFromAppLaunch", False),
    ("notifications", "DoNotDisturb", True),  # Steam の通知 (フレンドなど) を VR の中に出さない
)
_NOT_SET = "__geaspec_not_set__"
# Steam のゲームのフォルダ (steamapps/common の下) のうち、貸し出し中に動いてよいもの
ALLOWED_STEAM_APP_DIRS = ("vrchat", "steamvr", "steamworks shared")


def steamvr_settings_path(root: Path) -> Path:
    return root / "config" / "steamvr.vrsettings"


def _read_json_file(path: Path) -> dict:
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8-sig") or "{}")
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} の形がおかしいです")
    return data


def _write_json_file(path: Path, data: dict) -> None:
    """途中で止まっても壊れないよう、別の名前に書いてから置き換える。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".geaspec-tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=3), encoding="utf-8")
    os.replace(tmp, path)


class SteamVRLock:
    """貸し出しの間だけ SteamVR のメニューを止める。元の値はアプリのフォルダに残し、終わったら戻す。

    アプリが途中で落ちても、次の前処理 (prepare_session) で戻す。
    """

    def __init__(self, home: Path, root_finder: Callable[[], Path | None] = steam_root) -> None:
        self.backup = home / "steamvr_backup.json"
        self.root_finder = root_finder

    def _path(self) -> Path | None:
        root = self.root_finder()
        return steamvr_settings_path(root) if root else None

    def apply(self) -> list[str]:
        path = self._path()
        if path is None:
            return ["Steam が見つからないため、SteamVR のメニューを止められませんでした"]
        try:
            data = _read_json_file(path)
            if not self.backup.exists():
                saved = {}
                for section, key, _ in STEAMVR_LOCK_SETTINGS:
                    sec = data.get(section)
                    saved[f"{section}.{key}"] = sec.get(key, _NOT_SET) if isinstance(sec, dict) else _NOT_SET
                _write_json_file(self.backup, {"path": str(path), "values": saved})
            for section, key, value in STEAMVR_LOCK_SETTINGS:
                if not isinstance(data.get(section), dict):
                    data[section] = {}
                data[section][key] = value
            _write_json_file(path, data)
        except (OSError, ValueError) as exc:
            return [f"SteamVR のメニューを止められませんでした: {exc}"]
        log.info("SteamVR のメニュー (ダッシュボード) を止めました: %s", path)
        return []

    def is_applied(self) -> bool:
        path = self._path()
        try:
            data = _read_json_file(path) if path else {}
        except (OSError, ValueError):
            return False
        return all(isinstance(data.get(s), dict) and data[s].get(k) == v for s, k, v in STEAMVR_LOCK_SETTINGS)

    def restore(self) -> list[str]:
        if not self.backup.exists():
            return []
        try:
            saved = _read_json_file(self.backup)
            path = Path(saved["path"])
            data = _read_json_file(path)
            for name, old in saved.get("values", {}).items():
                section, key = name.split(".", 1)
                sec = data.get(section)
                if not isinstance(sec, dict):
                    sec = data[section] = {}
                if old == _NOT_SET:
                    sec.pop(key, None)
                else:
                    sec[key] = old
                if not sec:
                    data.pop(section, None)
            _write_json_file(path, data)
            self.backup.unlink()
        except (OSError, ValueError, KeyError) as exc:
            return [f"SteamVR のメニューの設定を元に戻せませんでした: {exc}"]
        log.info("SteamVR のメニューの設定を元に戻しました")
        return []


def _is_vd_driver_section(section_name: object) -> bool:
    """steamvr.vrsettings の Virtual Desktop 用 OpenVR ドライバのセクション名か。"""
    if not isinstance(section_name, str):
        return False
    low = section_name.lower()
    return low.startswith("driver_") and "virtualdesktop" in low


def _is_truthy_flag(value: object) -> bool:
    return value is True or (not isinstance(value, bool) and value == 1)


def _is_falsy_flag(value: object) -> bool:
    return value is False or (not isinstance(value, bool) and value == 0)


def recover_vd_steamvr_driver(root_finder: Callable[[], Path | None] = steam_root) -> list[str]:
    """SteamVR のセーフモード等で無効化された Virtual Desktop ドライバを有効状態に戻す。

    PC 再起動や SteamVR クラッシュのあとに SteamVR がセーフモードへ入ると、
    steamvr.vrsettings の driver_VirtualDesktop が blocked_by_safe_mode: true や
    enable: false になり、Quest がつながっても SteamVR が HMD を認識できなくなる。
    steamvr.vrsettings がない場合や壊れている場合もクラッシュさせず安全に扱う。
    SteamVRLock (steamvr_backup.json) が管理する設定キーには触れない。
    """
    root = root_finder()
    if root is None:
        return []
    path = steamvr_settings_path(root)
    if not path.exists():
        return []
    try:
        data = _read_json_file(path)
    except (OSError, ValueError) as exc:
        msg = f"SteamVR の設定を読めなかったため、Virtual Desktop ドライバの有効化を確認できませんでした: {exc}"
        log.warning(msg)
        return [msg]

    changes: list[str] = []
    for section_name, section in data.items():
        if not _is_vd_driver_section(section_name) or not isinstance(section, dict):
            continue
        if _is_truthy_flag(section.get("blocked_by_safe_mode")):
            section["blocked_by_safe_mode"] = False
            changes.append(f"{section_name}.blocked_by_safe_mode=false")
        if "enable" in section and _is_falsy_flag(section.get("enable")):
            section["enable"] = True
            changes.append(f"{section_name}.enable=true")

    steamvr_sec = data.get("steamvr")
    if isinstance(steamvr_sec, dict) and _is_truthy_flag(steamvr_sec.get("enableSafeMode")):
        steamvr_sec["enableSafeMode"] = False
        changes.append("steamvr.enableSafeMode=false")

    if not changes:
        return []

    try:
        _write_json_file(path, data)
    except OSError as exc:
        msg = f"Virtual Desktop ドライバの有効化を SteamVR の設定に書けませんでした: {exc}"
        log.warning(msg)
        return [msg]

    log.warning(
        "SteamVR のセーフモード等で無効になっていた Virtual Desktop ドライバを復旧しました (%s): %s",
        ", ".join(changes),
        path,
    )
    return []


# 貸し出し中の音: ヘッドセットに送るのは VRChat の音だけにする。
# Virtual Desktop は、この PC で鳴っている音をまとめてヘッドセットに送るので、ほかのアプリの音も聞こえてしまう。
# また、VD の接続が切れると VRChat の音が PC のスピーカーに戻り、貸し手の部屋で鳴ってしまう。
# そこで、貸し出しの間は「VD の音の出入り口」以外 (PC のスピーカー・イヤホン・マイク) を消音し、
# VRChat・VD・SteamVR 以外のアプリの音も止める。終わったら元に戻す。
VD_AUDIO_NAMES = ("virtual desktop",)
VRCHAT_AUDIO_PROCESSES = frozenset({
    "vrchat.exe", "start_protected_game.exe",
})
VRCHAT_DISPLAY_NAMES = frozenset({
    "vrchat", "vrchat.exe",
})
AUDIO_ALLOWED_PROCESSES = frozenset({
    "vrchat.exe", "start_protected_game.exe",
    "virtualdesktop.streamer.exe", "virtualdesktop.service.exe", "virtualdesktop.server.exe",
    "vrserver.exe", "vrcompositor.exe", "vrmonitor.exe",
})


def exe_name_from_session_identifier(identifier: str) -> str:
    """Windows Core Audio の SessionIdentifier から実行ファイル名 (例: VRChat.exe) を取り出す。

    EasyAntiCheat 等で psutil.Process(pid).name() が AccessDenied になっても、
    WASAPI の SessionIdentifier には実行ファイルのパスが残っている。
    """
    text = str(identifier or "")
    if "|" in text:
        text = text.split("|", 1)[1]
    if "%b" in text:
        text = text.split("%b", 1)[0]
    text = text.strip().strip("#").strip()
    if not text:
        return ""
    name = text.replace("/", "\\").rsplit("\\", 1)[-1].strip()
    return name


@dataclass
class AudioEndpoint:
    id: str
    name: str


@dataclass
class AudioSessionInfo:
    key: str
    pid: int
    name: str
    endpoint_name: str = ""
    identifier: str = ""
    display_name: str = ""
    is_system: bool = False


class PycawAudio:
    """Windows の音の設定を、pycaw (Windows Core Audio) で読み書きする。"""

    def __init__(self) -> None:
        import comtypes  # noqa: F401 - Windows だけにある
        from pycaw.pycaw import AudioUtilities

        self.utils = AudioUtilities
        self._devices: dict = {}
        self._sessions: dict = {}

    @staticmethod
    def _com() -> None:
        # 画面とは別のスレッドから呼ぶので、そのスレッドで COM を使えるようにする
        import comtypes

        try:
            comtypes.CoInitialize()
        except OSError:
            pass

    def endpoints(self) -> list[AudioEndpoint]:
        from pycaw.constants import AudioDeviceState

        self._com()
        self._devices = {}
        found = []
        for dev in self.utils.GetAllDevices():
            if dev.state != AudioDeviceState.Active:
                continue
            self._devices[dev.id] = dev
            found.append(AudioEndpoint(str(dev.id), str(dev.FriendlyName or "")))
        return found

    def get_mute(self, endpoint_id: str) -> bool:
        return bool(self._devices[endpoint_id].EndpointVolume.GetMute())

    def set_mute(self, endpoint_id: str, mute: bool) -> None:
        self._devices[endpoint_id].EndpointVolume.SetMute(int(mute), None)

    @staticmethod
    def _pid_name_map() -> dict[int, str]:
        """psutil.process_iter で PID -> プロセス名を作る (OpenProcess を使わないため EAC でも読める)。"""
        names: dict[int, str] = {}
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                pid = int(proc.info.get("pid") or 0)
                name = str(proc.info.get("name") or "")
                if pid and name:
                    names[pid] = name
            except (psutil.NoSuchProcess, psutil.AccessDenied, TypeError, ValueError):
                continue
        return names

    def _render_devices_and_sessions(self) -> list[tuple[str, object, object]]:
        """有効なすべての再生デバイス (Virtual Desktop Audio を含む) の音声セッションを列挙する。"""
        import comtypes
        from pycaw.constants import CLSID_MMDeviceEnumerator, DEVICE_STATE, EDataFlow
        from pycaw.pycaw import AudioSession, IAudioSessionControl2, IAudioSessionManager2, IMMDeviceEnumerator

        enumerator = comtypes.CoCreateInstance(
            CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, comtypes.CLSCTX_INPROC_SERVER
        )
        if enumerator is None:
            return []
        collection = enumerator.EnumAudioEndpoints(EDataFlow.eRender.value, DEVICE_STATE.ACTIVE.value)
        if collection is None:
            return []
        results: list[tuple[str, object, object]] = []
        try:
            dev_count = collection.GetCount()
        except Exception as exc:  # noqa: BLE001
            log.debug("音声デバイス数の取得に失敗: %s", exc)
            return results
        for dev_idx in range(dev_count):
            try:
                mmdev = collection.Item(dev_idx)
                if mmdev is None:
                    continue
                dev = self.utils.CreateDevice(mmdev)
                endpoint_name = str(dev.FriendlyName or "") if dev is not None else ""
                iface = mmdev.Activate(IAudioSessionManager2._iid_, comtypes.CLSCTX_ALL, None)
                mgr = iface.QueryInterface(IAudioSessionManager2)
                se = mgr.GetSessionEnumerator()
                if se is None:
                    continue
                session_count = se.GetCount()
            except Exception as exc:  # noqa: BLE001 - 1 台のデバイスで失敗しても他を続ける
                log.debug("音声デバイスのセッション列挙に失敗 (index=%d): %s", dev_idx, exc)
                continue
            for idx in range(session_count):
                try:
                    ctl = se.GetSession(idx)
                    if ctl is None:
                        continue
                    ctl2 = ctl.QueryInterface(IAudioSessionControl2)
                    if ctl2 is None:
                        continue
                    results.append((endpoint_name, ctl2, AudioSession(ctl2)))
                except Exception:  # noqa: BLE001
                    continue
        return results

    def sessions(self) -> list[AudioSessionInfo]:
        self._com()
        self._sessions = {}
        pid_names = self._pid_name_map()
        found = []
        for i, (endpoint_name, ctl2, session) in enumerate(self._render_devices_and_sessions()):
            try:
                pid = int(session.ProcessId or 0)
            except Exception:  # noqa: BLE001
                pid = 0
            try:
                is_system = ctl2.IsSystemSoundsSession() == 0
            except Exception:  # noqa: BLE001
                is_system = False
            try:
                identifier = str(session.Identifier or "")
            except Exception:  # noqa: BLE001
                identifier = ""
            try:
                display_name = str(session.DisplayName or "")
            except Exception:  # noqa: BLE001
                display_name = ""
            name = pid_names.get(pid, "")
            if not name:
                name = exe_name_from_session_identifier(identifier)
            if not name and pid:
                try:
                    name = session.Process.name() if session.Process else ""
                except psutil.Error:
                    name = ""
            key = f"{pid}:{i}"
            self._sessions[key] = session
            found.append(AudioSessionInfo(
                key, pid, name,
                endpoint_name=endpoint_name,
                identifier=identifier,
                display_name=display_name,
                is_system=is_system,
            ))
        return found

    def get_session_mute(self, key: str) -> bool:
        return bool(self._sessions[key].SimpleAudioVolume.GetMute())

    def set_session_mute(self, key: str, mute: bool) -> None:
        self._sessions[key].SimpleAudioVolume.SetMute(int(mute), None)

    def get_session_volume(self, key: str) -> float:
        return float(self._sessions[key].SimpleAudioVolume.GetMasterVolume())

    def set_session_volume(self, key: str, level: float) -> None:
        clamped = max(0.0, min(1.0, float(level)))
        self._sessions[key].SimpleAudioVolume.SetMasterVolume(clamped, None)


class AudioGuard:
    """貸し出しの間、ヘッドセットに VRChat の音だけが届き、PC のスピーカーとマイクは使われないようにする。

    元の消音の状態はアプリのフォルダに残し、終わったら (アプリが落ちたら次の前処理で) 戻す。
    Virtual Desktop 上の VRChat のセッションは消音を外して音量を戻し、終了時も消音のまま残さない。
    """

    def __init__(self, home: Path, backend_factory: Callable[[], object] = PycawAudio) -> None:
        self.backup = home / "audio_backup.json"
        self.backend_factory = backend_factory
        self._backend = None
        self._muted_sessions: dict[str, dict] = {}
        self._unknown_logged_pids: set[int] = set()

    def _get_backend(self):
        if self._backend is None:
            self._backend = self.backend_factory()
        return self._backend

    @staticmethod
    def is_vd(name: str) -> bool:
        return any(v in name.lower() for v in VD_AUDIO_NAMES)

    @staticmethod
    def _resolved_name(session: AudioSessionInfo) -> str:
        return session.name or exe_name_from_session_identifier(session.identifier)

    @classmethod
    def _session_backup_key(cls, session: AudioSessionInfo) -> str:
        ep = session.endpoint_name.lower()
        resolved = cls._resolved_name(session).lower()
        if session.is_system or (session.pid == 0 and not resolved):
            return f"{ep}|system"
        return f"{ep}|app|{resolved}"

    @classmethod
    def is_vrchat_session(cls, session: AudioSessionInfo) -> bool:
        name = session.name.lower()
        id_exe = exe_name_from_session_identifier(session.identifier).lower()
        disp = session.display_name.strip().lower()
        return name in VRCHAT_AUDIO_PROCESSES or id_exe in VRCHAT_AUDIO_PROCESSES or disp in VRCHAT_DISPLAY_NAMES

    @classmethod
    def is_allowed_session(cls, session: AudioSessionInfo) -> bool:
        if cls.is_vrchat_session(session):
            return True
        name = session.name.lower()
        id_exe = exe_name_from_session_identifier(session.identifier).lower()
        return name in AUDIO_ALLOWED_PROCESSES or id_exe in AUDIO_ALLOWED_PROCESSES

    def _unmute_vrchat_in_sessions(self, backend, sessions: list[AudioSessionInfo], vd_only: bool = True) -> list[str]:
        """VRChat の音声セッションの消音を外し、音量が下がっていれば 100% に戻す。1 件失敗しても残りを続ける。"""
        problems: list[str] = []
        get_mute = getattr(backend, "get_session_mute", None)
        get_vol = getattr(backend, "get_session_volume", None)
        set_vol = getattr(backend, "set_session_volume", None)
        for session in sessions:
            if not self.is_vrchat_session(session):
                continue
            if vd_only and not self.is_vd(session.endpoint_name):
                continue
            try:
                muted = bool(get_mute(session.key)) if get_mute is not None else None
                if muted is not False:
                    backend.set_session_mute(session.key, False)
                    if muted is True:
                        log.info(
                            "VRChat の音声セッションの消音を解除しました (%s, pid=%s)",
                            session.endpoint_name or "音声デバイス",
                            session.pid,
                        )
                if get_vol is not None and set_vol is not None:
                    vol = float(get_vol(session.key))
                    if vol < 0.99:
                        set_vol(session.key, 1.0)
                        log.info(
                            "VRChat の音声セッションの音量を戻しました (%s, pid=%s, %.0f%% -> 100%%)",
                            session.endpoint_name or "音声デバイス",
                            session.pid,
                            vol * 100,
                        )
            except Exception as exc:  # noqa: BLE001 - 1 件失敗しても残りのセッションを続ける
                log.warning("VRChat の音声セッション (%s, pid=%s) の操作に失敗: %s",
                            session.endpoint_name or "不明", session.pid, exc)
                problems.append(f"VRChat の音声セッションを確認できませんでした: {exc}")
        return problems

    def ensure_vrchat_audio(self, vd_only: bool = True) -> list[str]:
        """Virtual Desktop の音声デバイス上の VRChat セッションの消音を外して音量を戻す。"""
        try:
            backend = self._get_backend()
            sessions = backend.sessions()
        except Exception as exc:  # noqa: BLE001 - 音の設定の失敗で貸し出しは止めない
            return [f"VRChat の音の設定を確かめられませんでした: {exc}"]
        return self._unmute_vrchat_in_sessions(backend, sessions, vd_only=vd_only)

    def apply(self) -> list[str]:
        """消音する (何度呼んでもよい。新しくつながったイヤホンなども消音する)。1 件の失敗で残りを止めない。"""
        problems: list[str] = []
        try:
            backend = self._get_backend()
        except Exception as exc:  # noqa: BLE001 - 音の設定は PC ごとに違うので、何があっても貸し出しは止めない
            return [f"PC の音を止められませんでした: {exc}"]

        try:
            raw_backup = _read_json_file(self.backup) if self.backup.exists() else {}
        except (OSError, ValueError) as exc:
            log.warning("音声のバックアップを読めませんでした: %s", exc)
            raw_backup = {}
        saved_endpoints: dict = dict(raw_backup.get("endpoints") or {})
        saved_sessions: dict = dict(raw_backup.get("sessions") or {})
        changed = False

        try:
            endpoints = backend.endpoints()
        except Exception as exc:  # noqa: BLE001
            problems.append(f"PC の音の機器を一覧できませんでした: {exc}")
            endpoints = []

        for ep in endpoints:
            if self.is_vd(ep.name):
                continue
            try:
                if ep.id not in saved_endpoints:
                    saved_endpoints[ep.id] = {"name": ep.name, "mute": bool(backend.get_mute(ep.id))}
                    changed = True
                backend.set_mute(ep.id, True)
            except Exception as exc:  # noqa: BLE001 - 1 台失敗しても残りのスピーカー・マイクは消音する
                log.warning("音の機器 (%s) を消音できませんでした: %s", ep.name, exc)
                problems.append(f"PC の音（{ep.name}）を止められませんでした: {exc}")

        try:
            sessions = backend.sessions()
        except Exception as exc:  # noqa: BLE001
            problems.append(f"アプリの音声セッションを一覧できませんでした: {exc}")
            sessions = []

        if sessions:
            # VD の音声デバイス上の VRChat セッションは必ず消音を外して音量を戻す
            problems += self._unmute_vrchat_in_sessions(backend, sessions, vd_only=True)
            own = os.getpid()
            get_session_mute = getattr(backend, "get_session_mute", None)
            for session in sessions:
                if session.pid == own or self.is_allowed_session(session):
                    continue
                resolved_name = self._resolved_name(session)
                # PID があるのに名前を取れないセッション (EAC 保護下の VRChat など) は取り違えて消音しない
                if session.pid != 0 and not session.is_system and not resolved_name:
                    if session.pid not in self._unknown_logged_pids:
                        self._unknown_logged_pids.add(session.pid)
                        log.warning(
                            "プロセス名を確認できない音声セッション (pid=%s, device=%s) は誤消音を防ぐため消音しません",
                            session.pid,
                            session.endpoint_name or "不明",
                        )
                    continue
                skey = self._session_backup_key(session)
                try:
                    if skey not in saved_sessions:
                        orig_mute = bool(get_session_mute(session.key)) if get_session_mute is not None else False
                        saved_sessions[skey] = {
                            "pid": session.pid,
                            "name": resolved_name or "Windows の音",
                            "endpoint": session.endpoint_name,
                            "mute": orig_mute,
                        }
                        changed = True
                    backend.set_session_mute(session.key, True)
                    if skey not in self._muted_sessions:
                        self._muted_sessions[skey] = saved_sessions[skey]
                        log.info("貸し出し中なので音を止めました: %s", saved_sessions[skey]["name"])
                except Exception as exc:  # noqa: BLE001 - 1 セッション失敗しても残りのアプリは消音する
                    log.warning("アプリ (%s, pid=%s) の音を止められませんでした: %s",
                                resolved_name or "Windows の音", session.pid, exc)
                    problems.append(f"アプリの音を止められませんでした ({resolved_name or 'Windows の音'}): {exc}")

        if changed:
            try:
                _write_json_file(self.backup, {"endpoints": saved_endpoints, "sessions": saved_sessions})
            except OSError as exc:
                problems.append(f"音のバックアップを保存できませんでした: {exc}")
        return problems

    def restore(self) -> list[str]:
        problems: list[str] = []
        backup_exists = self.backup.exists()
        raw_backup: dict = {}
        if backup_exists:
            try:
                raw_backup = _read_json_file(self.backup)
            except (OSError, ValueError) as exc:
                problems.append(f"音のバックアップを読めませんでした: {exc}")
        saved_endpoints: dict = dict(raw_backup.get("endpoints") or {})
        saved_sessions: dict = dict(raw_backup.get("sessions") or {})
        for skey, info in self._muted_sessions.items():
            saved_sessions.setdefault(skey, info)

        need_session_restore = bool(saved_sessions) or backup_exists or self._backend is not None
        failed_sessions: dict = {}
        if need_session_restore:
            try:
                backend = self._get_backend()
                sessions = backend.sessions()
            except Exception as exc:  # noqa: BLE001
                problems.append(f"アプリの音を元に戻せませんでした: {exc}")
                sessions = []
                backend = None
            if backend is not None and sessions:
                for session in sessions:
                    if self.is_vrchat_session(session):
                        continue
                    skey = self._session_backup_key(session)
                    if skey not in saved_sessions:
                        continue
                    try:
                        backend.set_session_mute(session.key, bool(saved_sessions[skey].get("mute", False)))
                    except Exception as exc:  # noqa: BLE001 - 1 件失敗しても残りのアプリを戻す
                        log.warning("アプリ (%s) の音を元に戻せませんでした: %s",
                                    saved_sessions[skey].get("name"), exc)
                        problems.append(f"アプリの音を元に戻せませんでした: {exc}")
                        failed_sessions[skey] = saved_sessions[skey]
                # 終わるときに VRChat を消音のまま残さない
                problems += self._unmute_vrchat_in_sessions(backend, sessions, vd_only=False)
            self._muted_sessions.clear()
        self._unknown_logged_pids.clear()

        if not backup_exists:
            return problems

        failed_endpoints: dict = {}
        if saved_endpoints:
            try:
                backend = self._get_backend()
                present = {ep.id for ep in backend.endpoints()}
            except Exception as exc:  # noqa: BLE001
                problems.append(f"PC のスピーカーとマイクを元に戻せませんでした: {exc}")
                return problems
            for endpoint_id, before in saved_endpoints.items():
                if endpoint_id not in present:
                    continue
                try:
                    backend.set_mute(endpoint_id, bool(before.get("mute")))
                except Exception as exc:  # noqa: BLE001 - 1 台失敗しても残りの機器を戻す
                    log.warning("音の機器 (%s) の消音を元に戻せませんでした: %s", before.get("name", endpoint_id), exc)
                    problems.append(f"PC のスピーカーとマイクを元に戻せませんでした ({before.get('name', endpoint_id)}): {exc}")
                    failed_endpoints[endpoint_id] = before

        try:
            if failed_endpoints or failed_sessions:
                _write_json_file(self.backup, {"endpoints": failed_endpoints, "sessions": failed_sessions})
            else:
                self.backup.unlink()
                log.info("PC のスピーカーとマイクの消音を元に戻しました")
        except OSError as exc:
            problems.append(f"音のバックアップを更新できませんでした: {exc}")
        return problems


def other_steam_games(libraries: list[Path], processes=None) -> list[tuple[int, str]]:
    """貸し出し中に動いている、VRChat (と SteamVR) 以外の Steam のゲーム [(プロセス番号, 名前)]。"""
    commons = [os.path.normcase(str(lib / "steamapps" / "common")) + os.sep for lib in libraries]
    found = []
    for proc in processes if processes is not None else psutil.process_iter(["pid", "name", "exe"]):
        info = getattr(proc, "info", proc)
        exe = info.get("exe")
        if not exe:
            continue
        path = os.path.normcase(str(exe))
        for common in commons:
            if path.startswith(common):
                folder = path[len(common):].split(os.sep, 1)[0]
                if folder.lower() not in ALLOWED_STEAM_APP_DIRS:
                    found.append((int(info.get("pid") or 0), str(info.get("name") or folder)))
                break
    return found


def steam_logged_in_account(root: Path | None) -> str | None:
    """Steam にログインするアカウント名 (HKCU AutoLoginUser と config/loginusers.vdf を併用)。わからなければ None。

    loginusers.vdf は PC 共通のため、他ユーザーで Steam を使った直後は MostRecent が別ユーザー側を指すことがある。
    ユーザー別の HKCU\\Software\\Valve\\Steam\\AutoLoginUser が入っていればそちらを優先する。
    """
    if root is None:
        return None
    auto_user = steam_auto_login_user()
    accounts: list[tuple[bool, str]] = []
    try:
        text = (root / "config" / "loginusers.vdf").read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    if text:
        for block in re.findall(r'"\d{5,20}"\s*\{([^{}]*)\}', text):
            fields = dict(re.findall(r'"(\w+)"\s+"([^"]*)"', block))
            if fields.get("AccountName"):
                accounts.append((fields.get("MostRecent") == "1", fields["AccountName"]))
    if auto_user:
        for _most, name in accounts:
            if name.lower() == auto_user.lower():
                return name
        return auto_user
    recent = [name for most, name in accounts if most]
    if recent:
        return recent[0]
    return accounts[0][1] if len(accounts) == 1 else None


_VDF_TOKEN = re.compile(r'"((?:[^"\\]|\\.)*)"|([{}])')
STEAM_ID64_BASE = 76561197960265728


def parse_vdf(text: str) -> dict:
    """Steam の設定ファイル (VDF のテキスト形式) を、入れ子の dict にする (読むだけ。キーは小文字)。"""
    root: dict = {}
    stack = [root]
    key = None
    for quoted, brace in (m.groups() for m in _VDF_TOKEN.finditer(text)):
        if brace == "{":
            child: dict = {}
            if key is not None:
                stack[-1][key.lower()] = child
            stack.append(child)
            key = None
        elif brace == "}":
            if len(stack) > 1:
                stack.pop()
            key = None
        elif key is None:
            key = quoted
        else:
            stack[-1][key.lower()] = quoted
            key = None
    return root


def _vdf_dict(node: object, *keys: str) -> dict:
    """VDF の辞書を入れ子でたどる。途中で dict でなければ空の dict を返す。"""
    cur = node
    for key in keys:
        if not isinstance(cur, dict):
            return {}
        cur = cur.get(key)
    return cur if isinstance(cur, dict) else {}


def steam_localconfig_path(root: Path | None) -> Path | None:
    """いまログインしている Steam アカウントの localconfig.vdf (userdata/<アカウント ID>/config)。"""
    if root is None:
        return None
    try:
        users = parse_vdf((root / "config" / "loginusers.vdf").read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None
    accounts = [(sid, info) for sid, info in _vdf_dict(users, "users").items() if isinstance(info, dict)]
    auto_user = steam_auto_login_user()
    matched = [
        sid for sid, info in accounts
        if auto_user and str(info.get("accountname", "")).lower() == auto_user.lower()
    ]
    recent = matched or [sid for sid, info in accounts if info.get("mostrecent") == "1"] or \
        ([accounts[0][0]] if len(accounts) == 1 else [])
    if not recent or not recent[0].isdigit():
        return None
    account_id = int(recent[0]) - STEAM_ID64_BASE
    return root / "userdata" / str(account_id) / "config" / "localconfig.vdf"


def vrchat_steam_overlay_enabled(root: Path | None, app_id: int = VRCHAT_APP_ID) -> bool | None:
    """VRChat で Steam オーバーレイが使えるか (読むだけで、変えない)。わからなければ None。

    PC 版 VRChat の購入 (VRChat+・クレジット) は Steam のマイクロトランザクションで、購入の確認は Steam オーバーレイに出る
    (Steamworks のドキュメント「Steam will automatically activate the Steam overlay and present a dialog ...
    a button to confirm or authorize the transaction」)。VRChat の FAQ も、購入の画面が出ないときは
    「Steam の設定と VRChat のプロパティの両方で Steam オーバーレイを有効に」と案内している。
    Steam は動いている間この設定をメモリに持ち、終わるときに書き戻すので、Agent からは書き換えない
    (書き換えても効かず、貸し手の Steam の設定を壊すおそれがある)。貸し手が Steam の画面で止める。
    """
    path = steam_localconfig_path(root)
    if path is None:
        return None
    try:
        parsed = parse_vdf(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None
    conf = parsed.get("userlocalconfigstore")
    if not isinstance(conf, dict):
        return None
    if str(_vdf_dict(conf, "system").get("enablegameoverlay", "1")) == "0":
        return False
    for section in (_vdf_dict(conf, "apps"), _vdf_dict(conf, "software", "valve", "steam", "apps")):
        app = section.get(str(app_id))
        if isinstance(app, dict) and str(app.get("overlayappenable", "1")) == "0":
            return False
    return True


def is_admin_account() -> bool | None:
    """このユーザーが管理者のグループに入っているか (わからなければ None)。

    標準ユーザーなら、ほかのユーザー (貸し手本人) のフォルダは Windows が見せない。UAC で権限を下げて
    動いていても管理者のアカウントなら True にする (whoami /groups に Administrators の SID が出る)。
    日本語 Windows (CP932) + PYTHONUTF8=1 環境で decode 失敗しないよう bytes で判定する。
    """
    if sys.platform != "win32":
        return None
    try:
        out = subprocess.run(["whoami", "/groups"], capture_output=True, timeout=10,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    if not out:
        return None
    return b"S-1-5-32-544" in out if isinstance(out, (bytes, bytearray)) else "S-1-5-32-544" in str(out)


# 貸し手が PC の前で、貸し出しを非常停止するキーの組み合わせ (本物のキーボードで押したときだけ効く)
EMERGENCY_KEYS_LABEL = "Ctrl + Alt + Shift + F12"
VK_SHIFT_KEYS = (0x10, 0xA0, 0xA1)
VK_CONTROL_KEYS = (0x11, 0xA2, 0xA3)
VK_ALT_KEYS = (0x12, 0xA4, 0xA5)
VK_F12 = 0x7B


class EmergencyCombo:
    """非常停止のキーの組み合わせ (Ctrl + Alt + Shift + F12) を見分ける。

    Virtual Desktop などがソフトで送ったキー (injected) は数えない。借り手がコントローラーで
    同じキーを送っても止まらず、PC の前の貸し手の本物のキーボードだけで止められる。
    フックでキーを捨てると Windows のキーの状態が変わらないので、押されているキーは自分で覚える。
    """

    def __init__(self) -> None:
        self.down: set[int] = set()

    def feed(self, vk: int, pressed: bool, injected: bool) -> bool:
        """キーの上げ下げを 1 つ渡す。組み合わせがそろって F12 が押された瞬間だけ True。"""
        if injected:
            return False
        if not pressed:
            self.down.discard(vk)
            return False
        repeat = vk in self.down
        self.down.add(vk)
        if vk != VK_F12 or repeat:
            return False
        return all(self.down & set(group) for group in (VK_SHIFT_KEYS, VK_CONTROL_KEYS, VK_ALT_KEYS))


class InputBlocker:
    """利用中は、この PC のキーボードとマウスの操作を受け付けない。

    低レベルのフック (WH_KEYBOARD_LL / WH_MOUSE_LL) で入力を捨てるので、管理者権限はいらない。
    借り手が Virtual Desktop でパソコンの画面を開いて操作しようとしても届かない。VR のコントローラーは
    SteamVR を通るので、遊ぶのには影響しない。Ctrl+Alt+Del だけは Windows の決まりで止められない
    (貸し手が PC の前でどうしても止めたいときは、そこからサインアウトできる)。
    Win キー・Win+*・Alt+Tab・Alt+Esc・Alt+F4・Alt+Space・Ctrl+Esc・Ctrl+Shift+Esc も、
    VD が SendInput で送ったもの (LLKHF_INJECTED) を含めてここで捨てる。

    block_all=True (既定): キーボードとマウスの全入力を捨てる。
    block_all=False: 上記のシェル脱出ショートカットだけを捨てる。

    非常停止: 貸し手が本物のキーボードで Ctrl + Alt + Shift + F12 を押すと on_emergency を呼ぶ
    (貸し出しを止めて片づけ、explorer.exe・覆いの画面・キーボードとマウスを必ず戻す)。
    """

    WH_KEYBOARD_LL, WH_MOUSE_LL, WM_QUIT = 13, 14, 0x0012
    WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0100, 0x0101, 0x0104, 0x0105
    LLKHF_INJECTED = 0x10
    # ソフトで送られたキー (LLKHF_INJECTED と LLKHF_LOWER_IL_INJECTED)。非常停止には数えない
    LLKHF_SOFTWARE = 0x12
    # KEYUP を取りこぼしても修飾キー (特に Win キー) が押されたまま固まらない上限 (秒)
    MODIFIER_STUCK_TIMEOUT_SEC = 5.0
    # コールバックがこの秒数を超えたら LowLevelHooksTimeout で外された恐れありとして張り直す
    CALLBACK_SLOW_WARN_SEC = 0.15
    # OS により無言で外されていても定期的に無瞬断で張り直す間隔 (秒)
    REHOOK_INTERVAL_SEC = 60.0
    _TRACKED_MODIFIERS = CTRL_VKS | ALT_VKS | SHIFT_VKS | WIN_VKS

    def __init__(self, block_all: bool = True) -> None:
        self.block_all = block_all
        self.thread: threading.Thread | None = None
        self.thread_id = 0
        self.ready = threading.Event()
        self.active = False
        self.combo = EmergencyCombo()
        # 修飾キーごとの最終押下時刻 (KEYUP を取りこぼしても一定時間で自動解除)
        self._down_at: dict[int, float] = {}
        # 止める指示 (立っている間、フックは入力を捨てずに素通しにする)
        self._stopping = threading.Event()
        # コールバック遅延等で OS に外された疑いがあるフラグ
        self._needs_rehook = threading.Event()
        # 非常停止のキーが押されたときに呼ぶ (フックの外の別スレッドで呼ぶ)
        self.on_emergency: Callable[[], None] | None = None

    def reset_modifiers(self) -> None:
        """押されたままの修飾キー状態をリセットする。"""
        self._down_at.clear()
        self.combo.down.clear()

    def _expire_stale_modifiers(self, now: float) -> None:
        """一定時間 KEYUP が来ない修飾キー (取りこぼし) を自動解除する (他スレッド競合防止のためコピーで走査)。"""
        if not self._down_at:
            return
        cutoff = now - self.MODIFIER_STUCK_TIMEOUT_SEC
        stale = [vk for vk, ts in list(self._down_at.items()) if ts <= cutoff]
        for vk in stale:
            self._down_at.pop(vk, None)
            self.combo.down.discard(vk)

    def mark_stopping(self) -> None:
        """フックを即座に素通し状態にする (非常停止・片づけ開始時の先頭で呼ぶ)。"""
        self._stopping.set()
        self.reset_modifiers()

    def handle_key(self, message: int, vk: int, flags: int, *, now: float | None = None) -> bool:
        """キーボードのフックから呼ぶ。遮断すべきキーなら True を返す。

        フック内で重い処理や I/O (ログ出力など) をすると LowLevelHooksTimeout で Windows に
        フックを無言解除されるため、ここは最小限の O(1) 処理だけにして非常停止は別スレッドへ逃がす。
        """
        ts = time.monotonic() if now is None else now
        if message in (self.WM_KEYDOWN, self.WM_SYSKEYDOWN):
            pressed = True
            if vk in self._TRACKED_MODIFIERS:
                self._down_at[vk] = ts
        elif message in (self.WM_KEYUP, self.WM_SYSKEYUP):
            pressed = False
            self._down_at.pop(vk, None)
        else:
            return self.block_all
        if self.combo.feed(vk, pressed, bool(flags & self.LLKHF_SOFTWARE)) and self.on_emergency:
            callback = self.on_emergency

            def _trigger() -> None:
                log.warning("貸し手が非常停止のキー (%s) を押しました", EMERGENCY_KEYS_LABEL)
                callback()

            threading.Thread(target=_trigger, name="geaspec-emergency", daemon=True).start()
            return True
        if self.block_all:
            return True
        self._expire_stale_modifiers(ts)
        down = set(self._down_at)
        return is_shell_escape_key(
            vk,
            flags,
            ctrl_down=any(k in down for k in CTRL_VKS),
            alt_down=any(k in down for k in ALT_VKS),
            shift_down=any(k in down for k in SHIFT_VKS),
            win_down=any(k in down for k in WIN_VKS),
        )

    def is_healthy(self) -> bool:
        """フックのスレッドが正常に動いていて、脱落疑いもなく遮断中か。"""
        return bool(
            self.active
            and self.thread is not None
            and self.thread.is_alive()
            and not self._stopping.is_set()
            and not self._needs_rehook.is_set()
        )

    def ensure_running(self) -> bool:
        """利用中にフックスレッドが落ちていれば張り直す (停止指示後は絶対に張り直さない)。"""
        if self._stopping.is_set():
            return False
        if self.is_healthy():
            return True
        if self.thread is not None and self.thread.is_alive():
            # スレッドは生きているが _needs_rehook が立っている場合は 0.2 秒タイマーで自動張り直しされる
            return self.active
        return self.start()

    def start(self) -> bool:
        """止め始める。止められたら True (Windows 以外や失敗したときは False)。"""
        if sys.platform != "win32":
            return False
        if self.thread is not None and self.thread.is_alive():
            return self.active
        self.reset_modifiers()
        self._needs_rehook.clear()
        self._stopping.clear()
        self.ready.clear()
        self.thread = threading.Thread(target=self._run, name="geaspec-input-block", daemon=True)
        self.thread.start()
        self.ready.wait(5)
        return self.active

    def stop(self) -> None:
        """キーボードとマウスを必ず戻す。何度呼んでもよい・どのスレッドから呼んでもよい。

        1. まず _stopping を立てる: フックはこの時点から入力を捨てずに素通しにする (解除が遅れても操作できる)
        2. フックのスレッドに WM_QUIT を送る (届かなくても、スレッドは 0.2 秒ごとに _stopping を見て終わる)
        """
        self._stopping.set()
        self.reset_modifiers()
        thread = self.thread
        if thread is None:
            return
        for _ in range(10):
            if not thread.is_alive():
                break
            if self.thread_id and ctypes.windll.user32.PostThreadMessageW(
                    ctypes.c_ulong(self.thread_id), self.WM_QUIT, 0, 0):
                break
            time.sleep(0.05)
        thread.join(5)
        if thread.is_alive():
            log.error("キーボードとマウスのフックのスレッドが終わりません (フックは素通しにしてあります)")
        self.thread = None
        self.thread_id = 0

    def passing_through(self) -> bool:
        """いま入力を素通しにしているか (止める途中・止めたあと)。"""
        return self._stopping.is_set()

    def _run(self) -> None:
        from ctypes import wintypes

        user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
        lresult = ctypes.c_ssize_t
        hook_proc = ctypes.WINFUNCTYPE(lresult, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
        user32.CallNextHookEx.argtypes = (wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
        user32.CallNextHookEx.restype = lresult
        user32.SetWindowsHookExW.argtypes = (ctypes.c_int, hook_proc, wintypes.HINSTANCE, wintypes.DWORD)
        user32.SetWindowsHookExW.restype = wintypes.HHOOK
        # 64 ビットの Windows では HHOOK が 32 ビットを超えることがある。型を決めないと解除で OverflowError になる
        user32.UnhookWindowsHookEx.argtypes = (wintypes.HHOOK,)
        user32.UnhookWindowsHookEx.restype = wintypes.BOOL
        user32.PeekMessageW.argtypes = (ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT)
        user32.GetMessageW.argtypes = (ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.UINT)
        user32.TranslateMessage.argtypes = (ctypes.c_void_p,)
        user32.DispatchMessageW.argtypes = (ctypes.c_void_p,)
        user32.DispatchMessageW.restype = lresult
        user32.SetTimer.argtypes = (wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p)
        user32.SetTimer.restype = ctypes.c_size_t
        user32.KillTimer.argtypes = (wintypes.HWND, ctypes.c_size_t)
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        PM_NOREMOVE = 0

        class KBDLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD), ("flags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

        stopping = self._stopping
        needs_rehook = self._needs_rehook
        slow_limit = self.CALLBACK_SLOW_WARN_SEC
        block_all = self.block_all

        def swallow(code, wparam, lparam):
            if code >= 0 and not stopping.is_set() and block_all:
                return 1  # この入力は捨てる
            return user32.CallNextHookEx(None, code, wparam, lparam)

        def swallow_key(code, wparam, lparam):
            if code >= 0 and not stopping.is_set():
                t0 = time.monotonic()
                try:
                    info = ctypes.cast(lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                    blocked = self.handle_key(int(wparam), int(info.vkCode), int(info.flags), now=t0)
                except Exception:  # noqa: BLE001 - 見分けられなくても安全側で入力は捨てる
                    blocked = True
                if time.monotonic() - t0 >= slow_limit:
                    needs_rehook.set()
                if blocked:
                    return 1
            return user32.CallNextHookEx(None, code, wparam, lparam)

        proc = hook_proc(swallow)  # 参照を持っておく (消えるとフックが落ちる)
        key_proc = hook_proc(swallow_key)
        hooks: list[int] = []
        timer = 0
        msg = wintypes.MSG()

        def install_targets(module_handle, targets):
            installed: list[int] = []
            for kind, p in targets:
                h = user32.SetWindowsHookExW(kind, p, module_handle, 0)
                if h:
                    installed.append(h)
            return installed

        def unhook_all(handles: list[int]) -> None:
            for h in handles:
                try:  # 1 本目で失敗しても 2 本目は外す
                    if not user32.UnhookWindowsHookEx(h):
                        log.error("フックを外せませんでした (%d)", kernel32.GetLastError())
                except Exception:  # noqa: BLE001
                    log.exception("フックを外せませんでした")

        try:
            # フックを張る前に、このスレッドのメッセージの受け口を作る (作る前の WM_QUIT は届かずに消えるため)
            user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_NOREMOVE)
            self.thread_id = kernel32.GetCurrentThreadId()
            if stopping.is_set():
                return  # 張る前に止める指示が来ていたら、張らない
            module = kernel32.GetModuleHandleW(None)
            targets = ((self.WH_KEYBOARD_LL, key_proc), (self.WH_MOUSE_LL, proc)) if block_all else (
                (self.WH_KEYBOARD_LL, key_proc),
            )
            hooks = install_targets(module, targets)
            self.active = len(hooks) == len(targets) and not stopping.is_set()
            if not self.active:
                log.warning("キーボードとマウスを止められませんでした")
                return
            if block_all:
                log.info("利用中は、この PC のキーボードとマウスを止めます")
            else:
                log.info("利用中は、Win キー・Alt+Tab・Ctrl+Esc などのショートカットを止めます")
            # WM_QUIT が届かなくても、0.2 秒ごとに目を覚まして _stopping / 修飾キー期限 / フック張り直しを見る
            timer = user32.SetTimer(None, 0, 200, None)
            last_refresh = time.monotonic()
            self.ready.set()
            while not stopping.is_set():
                if user32.GetMessageW(ctypes.byref(msg), None, 0, 0) <= 0:
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
                now = time.monotonic()
                self._expire_stale_modifiers(now)
                if not stopping.is_set() and (
                    needs_rehook.is_set() or (now - last_refresh >= self.REHOOK_INTERVAL_SEC)
                ):
                    # 新しいフックを先に張ってから古いフックを外す (無瞬断張り直し)
                    fresh = install_targets(module, targets)
                    if len(fresh) == len(targets):
                        old = hooks
                        hooks = fresh
                        unhook_all(old)
                        self.reset_modifiers()
                        needs_rehook.clear()
                        last_refresh = now
                    else:
                        unhook_all(fresh)
                        last_refresh = now
        except Exception:  # noqa: BLE001 - 何があっても下でフックを外す
            log.exception("キーボードとマウスのフックでエラー")
        finally:
            stopping.set()  # 解除までのあいだも素通し
            self.reset_modifiers()
            if timer:
                try:
                    user32.KillTimer(None, timer)
                except Exception:  # noqa: BLE001
                    pass
            unhook_all(hooks)
            if self.active:
                log.info("キーボードとマウスを元に戻しました")
            self.active = False
            self.ready.set()
            del proc, key_proc


def vrchat_log_names(log_dir: Path | None) -> set[str]:
    """いまある VRChat のログの名前。起動する前に覚えておき、新しくできたログだけを読む。"""
    if not log_dir or not log_dir.is_dir():
        return set()
    try:
        return {p.name for p in log_dir.glob("output_log_*.txt")}
    except OSError:
        return set()


def _newest_new_log_path(log_dir: Path | None, since: float, before: Iterable[str] = ()) -> Path | None:
    """起動したあとにできた、いちばん新しい VRChat のログ。なければ None。"""
    if not log_dir or not log_dir.is_dir():
        return None
    old = set(before)
    try:
        logs = [p for p in log_dir.glob("output_log_*.txt")
                if p.name not in old and p.stat().st_mtime >= since - 2]
        return max(logs, key=lambda p: p.stat().st_mtime) if logs else None
    except OSError:
        return None


def _newest_new_log(log_dir: Path | None, since: float, before: Iterable[str] = ()) -> tuple[str, str] | None:
    """起動したあとにできた、いちばん新しい VRChat のログ (名前, 中身・Unity の色タグは外す)。なければ None。"""
    newest = _newest_new_log_path(log_dir, since, before)
    if newest is None:
        return None
    try:
        text = newest.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return newest.name, _VRCHAT_RICH_TEXT_TAG.sub("", text)


def read_log_from(path: Path, offset: int) -> tuple[str, int]:
    """ログの offset バイト目から後ろを読む (書きかけの最後の行は次に回す)。(中身, 次の offset)。"""
    try:
        with path.open("rb") as f:
            f.seek(offset)
            data = f.read()
    except OSError:
        return "", offset
    end = data.rfind(b"\n")
    if end < 0:
        return "", offset
    chunk = data[:end + 1]
    return _VRCHAT_RICH_TEXT_TAG.sub("", chunk.decode("utf-8", errors="replace")), offset + len(chunk)


def compile_login_patterns(patterns: Iterable[str], label: str = "Steam ログイン") -> list[re.Pattern]:
    """正規表現の一覧をまとめる。書き間違えたものは使わずにログに残す。"""
    compiled = []
    for text in patterns:
        try:
            compiled.append(re.compile(str(text), re.IGNORECASE))
        except re.error as exc:
            log.warning("%s の判定に使えない正規表現です (%s): %s", label, exc, text)
    return compiled


def vrchat_login_kind(text: str, steam_patterns: Iterable[re.Pattern],
                      email_patterns: Iterable[re.Pattern] | None = None) -> tuple[str, str] | None:
    """ログの中身から、VRChat へのログインのしかたを見分ける。("steam" か "email", その行)。分からなければ None。

    同じチャンク内に Steam での認証の行が 1 つでもあれば、あとから hasEmail: True 等が出ても
    "steam" を優先する (メール紐付け済みの Steam アカウントでのログインを見逃さないため)。
    """
    steam_patterns = list(steam_patterns)
    email_patterns = list(email_patterns if email_patterns is not None
                          else compile_login_patterns(VRCHAT_EMAIL_LOGIN_PATTERNS, "メールログイン"))
    email = None
    for line in text.splitlines():
        if any(p.search(line) for p in steam_patterns):
            return ("steam", line.strip())
        if any(p.search(line) for p in email_patterns):
            email = ("email", line.strip())
    return email


def find_shop_line(text: str, patterns: Iterable[re.Pattern]) -> str | None:
    """ログの中身に、ショップで購入しようとした行があれば、その行を返す。"""
    patterns = list(patterns)
    for line in text.splitlines():
        if any(p.search(line) for p in patterns):
            return line.strip()
    return None


def vrchat_vr_result(log_dir: Path | None, since: float, before: Iterable[str] = ()) -> str | None:
    """VRChat のログ (output_log_*.txt の最新) で、VR で起動できたか。

    "ok" (「[SteamVR] Initialized」), "fail" (「Could not initialize OpenVR」), まだ分からなければ None。
    before (起動する前からあったログの名前) と、since (time.time()) より前に書かれたログは見ない。
    閉じた直後の VRChat が前のログに書き足しても、前の起動のログで判断しないため。
    """
    found = _newest_new_log(log_dir, since, before)
    if found is None:
        return None
    plain = found[1]
    if VRCHAT_VR_OK in plain:
        return "ok"
    if VRCHAT_VR_FAILED in plain or VRCHAT_VR_INIT_FAILED in plain:
        return "fail"
    return None


# 何があっても閉じないもの (このアプリ自身・テスト環境のサーバーなどの Python・Orca)
NEVER_CLOSE_NAMES = {"python.exe", "pythonw.exe", "orca.exe", "explorer.exe"}


def unexpected_apps(libraries: list[Path], steam_dir: Path | None, extra_allowed: Iterable[str] = (),
                    processes=None, started_after: float = 0.0) -> list[tuple[int, str]]:
    """Steam や SteamVR から起動された、貸し出し中に動いてよいもの以外のアプリ [(プロセス番号, 名前)]。

    Steam のライブラリのゲームは other_steam_games で見る。ここではライブラリの外のアプリ
    (Steam に足したほかのゲーム・SteamVR のメニューから開いたアプリなど) を見る。
    Steam 本体・SteamVR・Windows のフォルダの中のもの、VRChat・ALVR・Virtual Desktop は閉じない。
    """
    def under(path: str, folders: list[str]) -> bool:
        return any(path.startswith(f) for f in folders)

    commons = [os.path.normcase(str(lib / "steamapps" / "common")) + os.sep for lib in libraries]
    allowed_games = [c + d + os.sep for c in commons for d in ALLOWED_STEAM_APP_DIRS]
    system = [os.path.normcase(os.environ["SystemRoot"]) + os.sep] if os.environ.get("SystemRoot") else []
    steam = [os.path.normcase(str(steam_dir)) + os.sep] if steam_dir else []
    extra = {Path(clean_launch_path(p)).name.lower() for p in extra_allowed if clean_launch_path(p)}
    if processes is None:
        procs = list(psutil.process_iter(["pid", "ppid", "name", "exe", "create_time"]))
        processes = [getattr(p, "info", {}) for p in procs]
    by_pid = {int(i.get("pid") or 0): i for i in processes}
    me = {os.getpid(), os.getppid()}
    found = []
    for info in processes:
        name = str(info.get("name") or "")
        low = name.lower()
        pid = int(info.get("pid") or 0)
        parent = by_pid.get(int(info.get("ppid") or 0))
        if not parent or str(parent.get("name") or "").lower() not in LAUNCHER_PARENTS:
            continue
        # Windows はプロセス番号を使い回す。親が子より後にできていれば、親子ではない (関係ないアプリを閉じない)
        created, parent_created = info.get("create_time"), parent.get("create_time")
        if created is None or parent_created is None or parent_created > created:
            continue
        # 貸し出しが始まる前からあるもの・このアプリ自身・Python・Orca は閉じない
        if created < started_after or pid in me or low in NEVER_CLOSE_NAMES or low.startswith("orca"):
            continue
        if low in ALLOWED_APP_NAMES or low in LAUNCHER_PARENTS or low in extra or low.startswith(ALLOWED_APP_PREFIXES):
            continue
        exe = os.path.normcase(str(info.get("exe") or ""))
        if not exe:
            continue
        # Windows のもの・VRChat と SteamVR・Steam 本体 (ライブラリのゲームは除く) は閉じない
        if under(exe, system) or under(exe, allowed_games) or (under(exe, steam) and not under(exe, commons)):
            continue
        found.append((int(info.get("pid") or 0), name))
    return found


def clean_launch_path(value: object) -> str:
    """「先に起動するもの」の 1 つ分。前後の空白と " を取る (エクスプローラーの「パスのコピー」は " 付き)。"""
    return str(value or "").strip().strip('"').strip()


def launch_path_error(value: str, check_exists: bool = True) -> str | None:
    """「先に起動するもの」に使えるパスか。使えなければ理由 (画面に出せる文章)、使えれば None。

    貸し出し中に借り手のものではない実行ファイルを起動するので、この PC の中の .exe の絶対パスだけにする
    (ネットワークの場所・相対パス・バッチファイルは使わない)。
    """
    from pathlib import PureWindowsPath

    text = clean_launch_path(value)
    if not text:
        return "パスが空です"
    if text.startswith(("\\\\", "//")):
        return "ネットワークの場所（\\\\ で始まるパス）は使えません"
    win = PureWindowsPath(text)
    if not (win.drive and win.root):
        return "C:\\ などから始まる絶対パスを入れてください"
    if win.suffix.lower() != ".exe":
        return ".exe のファイルを指定してください"
    if check_exists and not Path(text).is_file():
        return "ファイルが見つかりません"
    return None


def _open_target(target: str) -> None:
    """steam:// の URL は explorer.exe が止まっていても開けるよう steam.exe へ直接渡し、それ以外は起動する。"""
    if target.lower().startswith("steam://"):
        root = steam_root()
        if root is not None and (root / "steam.exe").is_file():
            subprocess.Popen([str(root / "steam.exe"), target], cwd=str(root))
            return
    if "://" in target:
        os.startfile(target)  # type: ignore[attr-defined]
    else:
        exe = Path(target)
        subprocess.Popen([str(exe)], cwd=str(exe.parent))


def is_process_running(names: Iterable[str]) -> bool:
    wanted = {n.lower() for n in names}
    for proc in psutil.process_iter(["name"]):
        try:
            if (proc.info.get("name") or "").lower() in wanted:
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return False


# ---------------------------------------------------------------------------
# Agent 本体
# ---------------------------------------------------------------------------


class HostAgent:
    def __init__(self, cfg: AgentConfig, home: Path | None = None) -> None:
        self.cfg = cfg
        self.home = home or agent_home()
        self.state_file = self.home / "session_state.json"
        self.session_id = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        self.stop_event = threading.Event()
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.started_at: dt.datetime | None = None
        # この時刻より後にできた写真だけを「今回の写真」として送る・消す
        self.photos_since: float | None = None
        # 写真送信を行った場合、送信成功した写真のパス集合。None は未実施 (CLI 単体実行など)
        self.delivered_photos: set[Path] | None = None
        self.ended_at: dt.datetime | None = None
        self.end_reason = "unknown"
        self._cleanup_lock = threading.Lock()
        self._cleaned_up = False
        # 終了処理で、VRChat を閉じた後・削除する前に呼ぶ (スクリーンショットの送信用)
        self.before_wipe: Callable[[], None] | None = None
        self.input_blocker = InputBlocker(block_all=cfg.block_input)
        self._input_started = False
        self._lockdown_lock = threading.RLock()
        self._lockdown_released = False
        self._recovery_armed = False
        self._problem_lock = threading.RLock()
        self._problem_send_lock = threading.Lock()
        self._problem_seq = 0
        self._browser_notice_until: float = 0.0
        self.explorer_lock = ExplorerLock(self.home)
        self.toast_guard = ToastGuard(self.home)
        self.browser_guard = BrowserGuard(on_blocked=self._on_browser_blocked, dry_run=cfg.dry_run)
        self.steamvr_lock = SteamVRLock(self.home)
        self.audio_guard = AudioGuard(self.home)
        # 借り手に貸し手のデスクトップが見えないようにする覆い (Windows の本番だけ、本物の画面を出す)
        self.cover = CoverScreen(enabled=cfg.cover_screen and self._guards_steam())
        self.input_blocker.on_emergency = self.emergency_stop
        self._closed_games: set[str] = set()
        # 貸し手が非常停止のキーを押した
        self.emergency = False
        # 起動の問題 (「VR モードで VRChat を起動できませんでした」など) を予約サイトに知らせる。
        # 空文字で呼ぶと「直った」の意味。サーバーモードのときだけ設定される
        self.on_problem: Callable[[str], None] | None = None
        self.problem = ""
        self._deadline: float | None = None
        self._vrchat_launched_at: float | None = None
        self._vrchat_launched_wall: float = 0.0
        self._vrchat_logs_before: set[str] = set()
        # VR の中のタイマー (お知らせを出すのにも使う)
        self._vr_timer = None
        # Steam ログインの見張り: 判定の正規表現・続けて見つけた回数・止めているか
        self._steam_patterns = compile_login_patterns(
            cfg.steam_login_patterns or DEFAULT_STEAM_LOGIN_PATTERNS, "Steam ログイン")
        self._steam = {"count": 0, "hold": False, "handled": set(), "pos": {}}
        self._shop_patterns = compile_login_patterns(
            cfg.shop_patterns or DEFAULT_SHOP_PATTERNS, "ショップ購入")
        self._shop = {"count": 0, "hold": False}
        # 起動の問題か (VRChat が動けば消す)。ほかのアプリを閉じた知らせは消さない
        self._problem_is_launch = False
        self._problem_kind = ""
        # 借り手が予約ページの「VRChat を起動」を押した (サーバー経由で届く)
        self.launch_requested = threading.Event()
        self._vr = {"seen": False, "ok": False, "gone_at": None, "retries": 0, "headset_seen": False,
                    "waiting_logged": False, "next_try": 0.0, "fail_since": 0.0}
        # Steam の起動詰まり (WaitingPrevProcess -> AppError_16) の検知・再起動の状態
        self._steam_log_offset: int = 0
        self._steam_launch: dict = {"awaiting": False, "restarts": 0, "failed": False, "waiting_prev_at": None}
        # Virtual Desktop の接続先が Tailscale (100.64.0.0/10) かどうかの状態
        self._tailscale_warned: bool = False
        self._tailscale_last_peers: tuple[str, ...] = ()
        if not cfg.wipe_targets:
            cfg.wipe_targets = default_wipe_targets(cfg.keep_screenshots)

    # --- 1. VPN ---------------------------------------------------------

    def check_vpn(self) -> bool:
        iface = self.cfg.vpn_interface
        if not iface:
            log.warning("VPN インターフェースが未指定のため確認をスキップします (--vpn-interface)")
            return True
        if is_interface_up(iface):
            log.info("VPN インターフェース '%s' は有効です", iface)
            return True
        # Tailscale などの VPN は必須ではない (Virtual Desktop はインターネット越しに直接つなぐ)。
        # 設定に残っていても、つながっていないことを知らせるだけで、貸し出しは止めない
        available = ", ".join(sorted(psutil.net_if_stats().keys()))
        log.warning("VPN '%s' はつながっていません (なくても貸し出せます)。利用可能: %s", iface, available)
        self.warnings.append(f"VPN「{iface}」がつながっていません（なくても貸し出せます）")
        return True

    def _aborting(self) -> bool:
        """非常停止・停止要求・片づけ開始により、これ以上のロック適用や起動を中止すべきか。"""
        return self.emergency or self.stop_event.is_set() or self._lockdown_released

    def _start_input_blocker(self) -> None:
        """入力停止と非常停止キー (Ctrl+Alt+Shift+F12) を開始する (explorer を止めるより前に呼ぶ)。"""
        with self._lockdown_lock:
            if self._aborting():
                return
            if self.cfg.dry_run or sys.platform != "win32":
                return
            if not (self.cfg.block_input or self._guards_steam()):
                return
            self.input_blocker.block_all = bool(self.cfg.block_input)
            self._input_started = True
            if not self.input_blocker.start():
                msg = "キーボードとマウスを止められませんでした"
                if msg not in self.warnings:
                    self.warnings.append(msg)

    def _apply_explorer_lock(self) -> None:
        """_lockdown_lock 内で解除済みでないことを確かめてから explorer.exe を止める。"""
        with self._lockdown_lock:
            if self._aborting() or not self._guards_explorer() or self.explorer_lock.is_locked():
                return
            self._recovery_armed = True
            self.warnings += self.explorer_lock.apply(self.session_id)

    def _apply_hkcu_guards(self, *, lock_task_manager: bool = False) -> None:
        """_lockdown_lock 内で解除済みでないことを確かめてから HKCU 制限 (通知・TaskMgr) を適用する。

        lock_explorer=False のときも、HKCU を書き換える前に RunOnce と見張り役を必ず張る。
        """
        with self._lockdown_lock:
            if self._aborting():
                return
            if self._guards_steam() and not self.explorer_lock.is_locked():
                self._recovery_armed = True
                self.explorer_lock.ensure_recovery_armed()
            if lock_task_manager:
                self.warnings += set_task_manager_locked(True, self.cfg.dry_run)
            if self._guards_steam():
                self.warnings += close_current_session_task_manager(dry_run=self.cfg.dry_run)
                self.warnings += self.toast_guard.apply()

    def _start_browser_guard(self) -> None:
        """_lockdown_lock 内で解除済みでないことを確かめてからブラウザ監視を始める。"""
        with self._lockdown_lock:
            if self._aborting() or not self._guards_browser():
                return
            self.browser_guard.start()

    def _add_warning(self, message: str) -> None:
        if not message:
            return
        with self._problem_lock:
            if message not in self.warnings:
                self.warnings.append(message)

    def _borrower_active(self) -> bool:
        """セッション開始済みで、借り手が接続または VRChat が起動済みか (準備中の誤通知を防ぐ)。"""
        return self.started_at is not None and (
            bool(self._vr.get("headset_seen"))
            or bool(self._vr.get("seen"))
            or self._vrchat_launched_at is not None
        )

    def _send_problem_async(self, message: str, seq: int, cb: Callable[[str], None]) -> None:
        """ブラウザ遮断の予約ページ通知を別スレッドで送信する (BrowserGuard 監視と非常停止を絶対に止めない)。"""
        def _worker() -> None:
            with self._problem_send_lock:
                with self._problem_lock:
                    if self._problem_seq != seq or self._aborting():
                        return
                try:
                    cb(message)
                except Exception as exc:  # noqa: BLE001 - 知らせられなくても利用は続ける
                    log.warning("起動の問題を予約サイトに知らせられませんでした: %s", exc)

        threading.Thread(target=_worker, name="geaspec-problem-notify", daemon=True).start()

    def _on_browser_blocked(self, names: list[str]) -> None:
        """貸し出し中にブラウザが起動されて閉じたとき、記録を残し借り手へ短く知らせる。

        - BrowserGuard 監視スレッド上で HTTP I/O を行わない (予約ページ送信は別スレッドへ逃がす)。
        - 借り手接続前 (準備中の Edge Startup Boost 等) は静かに閉じるだけで予約ページへは通知しない。
        - Tailscale 未接続や VRChat 起動失敗など他の重要な警告が出ているときは予約ページの表示を上書きしない。
        """
        if self._aborting():
            return
        names_text = ", ".join(names)
        self._add_warning(f"貸し出し中にブラウザ（{names_text}）が起動されたため閉じました")
        if not self._borrower_active():
            return
        self._show_vr_message(BROWSER_BLOCKED_MESSAGE, seconds=10.0)
        cb: Callable[[str], None] | None = None
        seq = 0
        with self._problem_lock:
            # 他の重要な警告 (Tailscale・起動失敗・Steam ログイン・ショップ等) は絶対に上書きしない
            if self._tailscale_warned or (self.problem and self._problem_kind != "browser"):
                return
            self._browser_notice_until = time.monotonic() + BROWSER_NOTICE_PAGE_SECONDS
            if self.problem == BROWSER_BLOCKED_MESSAGE:
                return
            self.problem = BROWSER_BLOCKED_MESSAGE
            self._problem_is_launch = False
            self._problem_kind = "browser"
            self._problem_seq += 1
            seq = self._problem_seq
            cb = self.on_problem
        if cb is not None:
            self._send_problem_async(BROWSER_BLOCKED_MESSAGE, seq, cb)

    def _clear_browser_notice_local(self) -> None:
        """終了処理・レポート生成用: 一時的なブラウザ遮断お知らせが終了後の起動エラーとして残らないように消す。"""
        with self._problem_lock:
            if self._problem_kind == "browser":
                self.problem = ""
                self._problem_kind = ""
                self._problem_is_launch = False
                self._browser_notice_until = 0.0
                self._problem_seq += 1

    def _expire_browser_notice(self) -> None:
        """一定時間たったら予約ページの「この PC ではブラウザは開けません」を自動で消す。"""
        with self._problem_lock:
            if self._problem_kind != "browser" or not self._browser_notice_until:
                return
            if time.monotonic() < self._browser_notice_until:
                return
            self._browser_notice_until = 0.0
        self._clear_launch_problem()

    def _maintain_lockdown(self) -> None:
        """利用中の定期見張り (片づけ・非常停止が始まったら絶対に再停止・再装着しない)。"""
        with self._lockdown_lock:
            if self._aborting():
                return
            if self._guards_explorer():
                self.explorer_lock.ensure_stopped()
            if self._guards_browser():
                self.browser_guard.ensure_running()
            if self._input_started:
                self.input_blocker.ensure_running()

    def _release_lockdown_immediately(self) -> None:
        """非常停止時に通信・終了処理・写真送信を待たず、ブラウザ監視・入力・タスクマネージャー・explorer・通知・覆いを即戻す。"""
        problems: list[str] = []
        had_recovery = self._recovery_armed or self.explorer_lock.is_locked() or self.toast_guard.backup.exists()
        # ブラウザ監視はロックなしで即停止宣言し、thread.join で入力・explorer・覆い復帰を絶対に遅らせない
        for step in (
            self.browser_guard.mark_released,
            self.input_blocker.stop,
            lambda: problems.extend(set_task_manager_locked(False, self.cfg.dry_run)),
            lambda: problems.extend(self.explorer_lock.restore(clear_runonce=False)),
            lambda: problems.extend(self.toast_guard.restore()),
            self.cover.close,
            lambda: self.browser_guard.stop(timeout=0.0),
        ):
            try:
                step()
            except Exception as exc:  # noqa: BLE001 - 1 つ失敗しても残りは必ず戻す
                problems.append(str(exc))
                log.exception("非常停止の即時解除に失敗")
        # すべて戻せたときだけ RunOnce と見張り役を片づける (失敗時はサインイン時回復を残す)
        if not problems and had_recovery:
            self._recovery_armed = False
            try:
                self.explorer_lock.finalize_recovery()
            except Exception:  # noqa: BLE001
                pass

    # --- 2. 前処理 -------------------------------------------------------

    def prepare_session(self) -> None:
        log.info("=== 前処理を開始します ===")
        with self._lockdown_lock:
            if self.emergency or self.stop_event.is_set():
                log.info("停止要求を受けているため前処理を中止します")
                return
            self._lockdown_released = False
        # VD Streamer を起動する前から覆っておく (借り手が接続した直後に見えるのは覆いだけ)
        if not self._aborting():
            self.cover.show("貸し出しの準備", COVER_TEXT)
        # 非常停止 (Ctrl+Alt+Shift+F12) が効く状態を作ってから explorer.exe を止める
        if self._guards_explorer():
            self._start_input_blocker()
            self._apply_explorer_lock()
        if self._aborting():
            return
        self._apply_hkcu_guards(lock_task_manager=False)
        if self._aborting():
            return
        # 貸し出しの前から動いているブラウザを準備で閉じ、利用中に新しく起動したらすぐ閉じる
        if self._guards_browser():
            self.warnings += self.browser_guard.close_existing(abort_check=self._aborting)
            if self._aborting():
                return
            self._start_browser_guard()
        if self._aborting():
            return
        previous = self._read_state()
        if previous.get("status") == "running":
            log.warning(
                "前回のセッション (%s) は正常に終了していません。痕跡を削除します",
                previous.get("session_id"),
            )
        self._terminate_all()
        if self._aborting():
            return
        # 前の貸し出しの途中でアプリが落ちていたら、SteamVR のメニューの設定を元に戻しておく
        if self._guards_steam():
            self.warnings += self.steamvr_lock.restore()
            self.warnings += self.audio_guard.restore()
        self._recover_vd_steamvr_driver()
        if self._aborting():
            return
        purge_expired_unsent_photos(self.home, dry_run=self.cfg.dry_run)
        self._wipe_all()
        self._write_state("prepared")
        if self._aborting():
            return
        # 内蔵 GPU の PC では、SteamVR より先に ALVR Dashboard などを起動しておく
        self._launch_first()
        log.info("=== 前処理が完了しました ===")

    # --- 3. 起動 ---------------------------------------------------------

    def start_session(self) -> None:
        if self._aborting():
            log.info("停止要求または非常停止を受けているためセッション開始を中止します")
            return
        log.info("=== セッションを開始します ===")
        self._authorize_borrower()
        # SteamVR が動き出す前に、VR の中のメニュー (Steam のストアやライブラリに行ける) を止める。
        # 止められないまま貸すと、借りた人が貸し手の Steam を触れてしまうので、貸し出しを始めない
        if self._guards_steam():
            if self._aborting():
                return
            self._close_steamvr()
            self._recover_vd_steamvr_driver()
            if self._aborting():
                return
            problems = self.steamvr_lock.apply()
            if problems:
                raise AgentError(problems[0] + "。安全のため、貸し出しを始めませんでした")
            # PC のスピーカーとマイクを消音し、VRChat 以外のアプリの音を止める
            self.warnings += self.audio_guard.apply()
            # VRChat の購入の確認は Steam オーバーレイに出る。止まっていなければ知らせる (設定は貸し手が変える)
            if vrchat_steam_overlay_enabled(self.steamvr_lock.root_finder()):
                msg = ("VRChat の Steam オーバーレイが有効です。ショップの購入を止めるため、Steam の VRChat の"
                       "「プロパティ」→「一般」の「Steam オーバーレイを有効にする」をオフにしてください")
                log.warning(msg)
                self.warnings.append(msg)
        if self._aborting():
            return
        # 借り手が VD でパソコンの画面を開いても、タスクマネージャーや通知から他のアプリを触れないようにする
        self._apply_hkcu_guards(lock_task_manager=True)
        # 非常停止 (Ctrl+Alt+Shift+F12) が効く状態を作ってから explorer.exe を止める (prepare_session を飛ばした場合用)
        self._start_input_blocker()
        self._apply_explorer_lock()
        if self._guards_browser() and not self.browser_guard.is_running():
            self.warnings += self.browser_guard.close_existing(abort_check=self._aborting)
            if self._aborting():
                return
            self._start_browser_guard()
        if self._aborting():
            return
        self.cover.show("VD Streamer の起動の前", COVER_TEXT)
        label = STREAMERS[self.cfg.streamer]["label"]
        exe = self.cfg.streamer_path
        if self.cfg.dry_run:
            log.info("[dry-run] %s を起動: %s", label, exe)
        else:
            if not exe.is_file():
                raise AgentError(f"{label} が見つかりません: {exe}")
            if self._aborting():
                return
            try:
                subprocess.Popen([str(exe)], cwd=str(exe.parent))
                log.info("%s を起動しました: %s", label, exe)
            except OSError as exc:
                raise AgentError(f"{label} の起動に失敗: {exc}") from exc

        if self.cfg.launch_delay_sec > 0 and self.stop_event.wait(self.cfg.launch_delay_sec):
            return
        if self._aborting():
            return

        # VRChat は、借り手の Quest がつながってから起動する (待機の中で見張る)。
        # つながる前に起動すると SteamVR のエラーで VR にならない (2026-12-07 の真っ暗の原因)
        log.info("借り手の Quest がつながるのを待っています (つながったら VR モードで VRChat を起動します)")

        self.started_at = dt.datetime.now()
        self.photos_since = time.time()
        self._write_state("running")

    def _launch_vrchat(self) -> None:
        target = self.cfg.vrchat_target
        self._vrchat_launched_at = time.monotonic()
        self._vrchat_launched_wall = time.time()
        if self.cfg.dry_run:
            log.info("[dry-run] VRChat を起動: %s", target)
            return
        try:
            _open_target(target)
            log.info("VRChat を起動しました: %s", target)
        except (OSError, AttributeError) as exc:
            self._report_problem("VR モードで VRChat を起動できませんでした")
            raise AgentError(f"VR モードで VRChat を起動できませんでした: {exc}") from exc

    # --- 起動の順番 (先に起動するもの → Quest がつながる → VR モードの VRChat) --

    def _wait_for_process(self, names: Iterable[str], timeout: float) -> bool:
        """names のどれかが動き出すまで待つ。停止要求や利用の終わりが来たら、そこでやめる。"""
        names = tuple(names)
        end = time.monotonic() + timeout
        if self._deadline is not None:
            end = min(end, self._deadline)
        while True:
            if is_process_running(names):
                return True
            if time.monotonic() >= end or self.stop_event.wait(1.0):
                return False

    def _launch_first(self) -> None:
        """設定の「先に起動するもの」(ALVR Dashboard など) を順に起動し、立ち上がるのを待つ。"""
        for entry in self.cfg.launch_first:
            if self._aborting():
                return
            text = clean_launch_path(entry)
            if not text:
                continue
            exe = Path(text)
            if self.cfg.dry_run:
                log.info("[dry-run] 先に起動: %s", exe)
                continue
            error = launch_path_error(text, check_exists=False)
            if error:
                self._report_problem(f"先に起動するもの（{exe.name}）が使えません: {error}")
                log.error("先に起動するものが使えません (%s): %s", error, text)
                continue
            if is_process_running([exe.name]):
                log.info("先に起動するもの (%s) は、もう動いています", exe.name)
                continue
            if not exe.is_file():
                self._report_problem(f"先に起動するもの（{exe.name}）が見つかりませんでした")
                log.error("先に起動するものが見つかりません: %s", exe)
                continue
            try:
                subprocess.Popen([str(exe)], cwd=str(exe.parent))
            except OSError as exc:
                self._report_problem(f"先に起動するもの（{exe.name}）を起動できませんでした")
                log.error("先に起動するもの (%s) の起動に失敗: %s", exe, exc)
                continue
            log.info("先に起動しました: %s", exe)
            if not self._wait_for_process([exe.name], 30):
                log.warning("%s が動き出したことを確かめられませんでした。先に進みます", exe.name)
            # ALVR Dashboard が GPU を認識させるまで、少し待つ
            if self.cfg.launch_first_wait_sec > 0:
                log.info("%d 秒待ってから次に進みます", int(self.cfg.launch_first_wait_sec))
                self.stop_event.wait(self.cfg.launch_first_wait_sec)

    def _start_vr(self) -> None:
        """VR モードの VRChat を起動する。SteamVR は VRChat が立ち上げる (Agent からは起動しない)。"""
        if self._aborting() or (self._deadline is not None and time.monotonic() >= self._deadline):
            return  # 終わりの時間・停止要求・非常停止のあとは VRChat を起動しない
        if self._guards_steam():
            if not is_process_running(STEAMVR_PROCESSES):
                self._recover_vd_steamvr_driver()
            self._ensure_vrchat_audio()
        if self._aborting() or (self._deadline is not None and time.monotonic() >= self._deadline):
            return
        self._vrchat_logs_before = vrchat_log_names(self._vrchat_log_dir())
        self._snapshot_steam_log_offset()
        self._vrchat_launched_at = time.monotonic()
        self._vrchat_launched_wall = time.time()
        self._launch_vrchat()
        if self._is_steam_vrchat_target():
            self._steam_launch["awaiting"] = True

    def _is_steam_vrchat_target(self) -> bool:
        return self.cfg.vrchat_target.lower().startswith("steam://")

    def _steam_console_log(self) -> Path | None:
        if self.cfg.steam_log_path is not None:
            return self.cfg.steam_log_path
        return steam_console_log_path(self.steamvr_lock.root_finder())

    def _snapshot_steam_log_offset(self) -> None:
        self._steam_launch["waiting_prev_at"] = None
        path = self._steam_console_log()
        if path is None:
            self._steam_log_offset = 0
            return
        try:
            self._steam_log_offset = path.stat().st_size
        except OSError:
            self._steam_log_offset = 0

    def _sleep_until_stop(self, seconds: float) -> bool:
        """seconds 秒待つ。停止要求・非常停止かセッション終了時刻が来たら True を返す。"""
        if self._aborting() or (self._deadline is not None and time.monotonic() >= self._deadline):
            return True
        if seconds <= 0:
            return False
        end = time.monotonic() + seconds
        if self._deadline is not None:
            end = min(end, self._deadline)
        while True:
            if self._aborting():
                return True
            remaining = end - time.monotonic()
            if remaining <= 0:
                return self._aborting() or (self._deadline is not None and time.monotonic() >= self._deadline)
            if self.stop_event.wait(min(0.5, remaining)):
                return True

    def _wait_for_process_exit(self, names: Iterable[str], timeout: float) -> bool:
        """names のプロセスがすべて終わるまで待つ。終われば True。"""
        names = tuple(names)
        end = time.monotonic() + timeout
        if self._deadline is not None:
            end = min(end, self._deadline)
        while True:
            if self._aborting():
                return False
            if not is_process_running(names):
                return True
            remaining = end - time.monotonic()
            if remaining <= 0 or self.stop_event.wait(min(0.5, remaining)):
                if self._aborting():
                    return False
                return not is_process_running(names)

    def _restart_steam(self) -> bool:
        """Steam を -shutdown で安全に閉じて立ち上げ直す (SteamVR は強制終了しない)。成功なら True。"""
        if self._aborting():
            return False
        if self.cfg.dry_run:
            log.info("[dry-run] Steam を -shutdown で再起動します")
            return True
        root = self.steamvr_lock.root_finder()
        steam_exe = (root / "steam.exe") if root is not None else None
        if steam_exe is None or not steam_exe.is_file():
            log.error("Steam の実行ファイルが見つからないため、Steam を再起動できません: %s", steam_exe)
            return False

        old_steam_pids = {p.pid for p in _find_processes(STEAM_PROCESS_NAMES)}
        steamvr_was_running = is_process_running(STEAMVR_PROCESSES)
        if is_process_running(STEAM_PROCESS_NAMES):
            if self._aborting():
                return False
            log.info("Steam を安全に終了します (%s -shutdown)。SteamVR は強制終了しません", steam_exe)
            try:
                subprocess.Popen([str(steam_exe), "-shutdown"], cwd=str(steam_exe.parent))
            except OSError as exc:
                log.error("Steam の終了コマンド (-shutdown) を実行できませんでした: %s", exc)
                return False
            if not self._wait_for_process_exit(STEAM_PROCESS_NAMES, self.cfg.steam_shutdown_timeout_sec):
                if self._aborting():
                    return False
                log.warning(
                    "Steam が %.0f 秒待っても -shutdown で終了しませんでした (強制終了はしません)",
                    self.cfg.steam_shutdown_timeout_sec,
                )
                return False
            if self._sleep_until_stop(self.cfg.steam_restart_settle_sec):
                return False

        if self._aborting():
            return False
        log.info("Steam を起動し直します: %s -silent", steam_exe)
        try:
            subprocess.Popen([str(steam_exe), "-silent"], cwd=str(steam_exe.parent))
        except OSError as exc:
            log.error("Steam の再起動に失敗しました: %s", exc)
            return False

        end = time.monotonic() + self.cfg.steam_start_timeout_sec
        if self._deadline is not None:
            end = min(end, self._deadline)
        started = False
        while True:
            if self._aborting():
                return False
            if is_process_running(STEAM_PROCESS_NAMES):
                ready = steam_is_ready(old_steam_pids)
                if ready is True:
                    log.info("Steam の立ち上げとログインを確認しました")
                    if self._sleep_until_stop(self.cfg.steam_post_login_sec):
                        return False
                    started = True
                    break
                if ready is None:
                    log.info("Steam の起動を確認しました (%.0f 秒待ってから VRChat を起動します)",
                             self.cfg.steam_ready_wait_sec)
                    if self._sleep_until_stop(self.cfg.steam_ready_wait_sec):
                        return False
                    started = True
                    break
            remaining = end - time.monotonic()
            if remaining <= 0 or self.stop_event.wait(min(0.5, remaining)):
                if self._aborting():
                    return False
                log.warning("Steam が %.0f 秒以内に準備完了しませんでした", self.cfg.steam_start_timeout_sec)
                return False

        if started:
            if self._aborting():
                return False
            steamvr_running = is_process_running(STEAMVR_PROCESSES)
            if steamvr_was_running and steamvr_running:
                log.info("Steam の再起動が完了しました (SteamVR は稼働したまま残っています)")
            elif not steamvr_running:
                if steamvr_was_running:
                    log.warning("Steam の再起動中に SteamVR が終了しました。VD ドライバと SteamVR の設定を確認してから VRChat を起動します")
                self._vr["steamvr_since"] = None
                if self._guards_steam() and not self._aborting():
                    self._recover_vd_steamvr_driver()
                    if not self.steamvr_lock.is_applied() and not self._aborting():
                        self.warnings += self.steamvr_lock.apply()
        return started

    def _handle_steam_launch_stuck(self, reason: str, may_launch: bool) -> bool:
        """Steam が VRChat を起動できない詰まりを検知したときの復旧 (上限回数まで Steam 再起動)。"""
        if self._aborting():
            self._steam_launch["awaiting"] = False
            return True
        if not self._is_steam_vrchat_target() or is_process_running(VRCHAT_PROCESSES):
            return False
        sl = self._steam_launch
        sl["waiting_prev_at"] = None
        if sl["restarts"] >= self.cfg.steam_restart_max:
            sl["awaiting"] = False
            sl["failed"] = True
            log.error("%s。Steam 再起動の上限 (%d 回) に達したため、自動再試行を止めます",
                      reason, self.cfg.steam_restart_max)
            self._report_problem(STEAM_LAUNCH_FAILED_PROBLEM, launch=True, kind="steam_launch")
            return True

        sl["restarts"] += 1
        log.warning("%s。Steam を -shutdown で再起動して VRChat を起動し直します (%d/%d 回目)",
                    reason, sl["restarts"], self.cfg.steam_restart_max)
        self._report_problem(STEAM_RESTARTING_PROBLEM, launch=True, kind="steam_launch")
        self._show_vr_message(STEAM_RESTARTING_VR_MESSAGE)
        ok = self._restart_steam()
        if self._aborting() or (self._deadline is not None and time.monotonic() >= self._deadline):
            sl["awaiting"] = False
            return True
        if not ok:
            if sl["restarts"] >= self.cfg.steam_restart_max:
                sl["awaiting"] = False
                sl["failed"] = True
                self._report_problem(STEAM_LAUNCH_FAILED_PROBLEM, launch=True, kind="steam_launch")
            else:
                self._vrchat_launched_at = time.monotonic()
                if self._vr["seen"]:
                    self._vr["gone_at"] = time.monotonic() + 60
            return True

        # 再起動に数十秒かかるため、完了時点の最新状態で Quest 接続・起動要求を見直す
        headset_now = self._headset_connected()
        if headset_now and not self._vr["headset_seen"]:
            self._vr["headset_seen"] = True
            log.info("借り手の Quest がつながりました")
        requested_now = self.launch_requested.is_set()
        if requested_now:
            self.launch_requested.clear()
        may_launch_now = headset_now or requested_now or (self._vr["seen"] and not self._vr["headset_seen"])

        # 「Steam を再起動して起動し直しています」の案内を消す (Tailscale 警告中ならそちらへ戻す)
        with self._problem_lock:
            is_steam_launch = self._problem_kind == "steam_launch"
        if is_steam_launch:
            self._clear_launch_problem()

        if self._aborting() or (self._deadline is not None and time.monotonic() >= self._deadline):
            sl["awaiting"] = False
            return True
        if may_launch_now:
            self._relaunch_vr()
            if self._vr["seen"]:
                self._vr["gone_at"] = time.monotonic() + 60
        else:
            sl["awaiting"] = False
            self._vrchat_launched_at = None
            if self._vr["seen"]:
                self._vr["gone_at"] = time.monotonic()
        return True

    def _check_steam_launch_failure(self, now: float, may_launch: bool) -> bool:
        """Steam の console_log.txt で WaitingPrevProcess / AppError_16 が出ていたら Steam を再起動する。"""
        if self._aborting():
            return False
        sl = self._steam_launch
        if not sl["awaiting"] or sl["failed"] or not self._is_steam_vrchat_target():
            return False
        if is_process_running(VRCHAT_PROCESSES):
            return False
        path = self._steam_console_log()
        text, self._steam_log_offset = read_steam_log_from(path, self._steam_log_offset)
        if text:
            event = steam_launch_error_in_log(text)
            if event is not None:
                kind, line = event
                if kind == "app_error_16":
                    return self._handle_steam_launch_stuck(
                        f"Steam のログで VRChat の起動失敗を検知しました ({line[:160]})", may_launch
                    )
                if kind == "waiting_prev" and sl["waiting_prev_at"] is None:
                    sl["waiting_prev_at"] = now
                    log.warning("Steam が VRChat の前回プロセス終了待ちになりました (%s)", line[:160])
        if sl["waiting_prev_at"] is not None and now - sl["waiting_prev_at"] >= self.cfg.steam_waiting_prev_timeout_sec:
            return self._handle_steam_launch_stuck(
                f"VRChat のプロセスがないのに Steam が {int(self.cfg.steam_waiting_prev_timeout_sec)} 秒以上 WaitingPrevProcess のままでした",
                may_launch,
            )
        return False

    def _clear_launch_problem(self) -> None:
        """起動の問題を消す。Tailscale 未接続の警告が続いているときは、そちらの表示に戻す。"""
        if self._tailscale_warned:
            self._report_problem(TAILSCALE_WARNING, launch=False, kind="tailscale")
        else:
            self._report_problem("")

    def _check_vd_tailscale(self) -> None:
        """Virtual Desktop で Quest がつながったとき、通信相手が Tailscale (100.64.0.0/10) か確認する。"""
        if self.cfg.streamer != "vd" or self.cfg.dry_run:
            return
        is_ts, peers = check_vd_tailscale()
        if is_ts is None:
            return
        peer_tuple = tuple(peers)
        if is_ts:
            if self._tailscale_warned:
                log.info("借り手の Quest が Tailscale 経由でつながり直しました (%s)", ", ".join(peers))
                self._tailscale_warned = False
                STATUS.session_warning = ""
                with self._problem_lock:
                    is_ts_problem = self._problem_kind == "tailscale"
                if is_ts_problem:
                    self._report_problem("")
            elif peer_tuple != self._tailscale_last_peers:
                log.info("借り手の Quest が Tailscale 経由でつながりました (%s)", ", ".join(peers))
            self._tailscale_last_peers = peer_tuple
            return
        self._tailscale_last_peers = peer_tuple
        if not self._tailscale_warned:
            self._tailscale_warned = True
            log.warning(
                "借り手の Quest が Tailscale 以外 (%s) から接続しています。%s",
                ", ".join(peers),
                TAILSCALE_WARNING,
            )
            STATUS.session_warning = TAILSCALE_WARNING
            self._show_vr_message(TAILSCALE_WARNING)
            self._report_problem(TAILSCALE_WARNING, launch=False, kind="tailscale")
        else:
            with self._problem_lock:
                can_show_ts = not self.problem or self._problem_kind == "browser"
            if can_show_ts:
                self._report_problem(TAILSCALE_WARNING, launch=False, kind="tailscale")

    def _headset_connected(self) -> bool:
        """借り手の Quest がストリーマーにつながっているか (つながると動き出すプロセスで見る)。"""
        names = self.cfg.headset_processes or HEADSET_PROCESSES.get(self.cfg.streamer, ())
        return bool(names) and is_process_running(names)

    def _steamvr_ready(self) -> bool:
        """SteamVR が動き出してから、ヘッドセットを認識するまでの時間 (steamvr_settle_sec) がたったか。

        openvr で直接たずねると、同じアプリの VR の中のタイマーの接続を切ってしまうので、時間で見る。
        """
        st = self._vr
        if not is_process_running(STEAMVR_READY_PROCESSES):
            st["steamvr_since"] = None
            return False
        if st.get("steamvr_since") is None:
            st["steamvr_since"] = time.monotonic()
        return time.monotonic() - st["steamvr_since"] >= self.cfg.steamvr_settle_sec

    def _vrchat_log_dir(self) -> Path | None:
        return self.cfg.vrchat_log_dir or vrchat_data_dir()

    def _report_problem(self, message: str, launch: bool = True, kind: str = "") -> None:
        """起動の問題を記録し、予約サイト (予約ページと管理画面) に知らせる。空文字は「直った」。

        launch=False は、ほかのアプリを閉じたなどの知らせ (VRChat が動いても消さない)。
        kind="steam" / "shop" / "browser" は再開やメールログイン成功で消せる警告。
        """
        with self._problem_lock:
            if message == self.problem:
                return
            self.problem = message
            self._problem_is_launch = bool(message) and launch
            self._problem_kind = kind if message else ""
            if kind != "browser":
                self._browser_notice_until = 0.0
            self._problem_seq += 1
            seq = self._problem_seq
            if message and message not in self.warnings:
                self.warnings.append(message)
            cb = self.on_problem
        if cb:
            with self._problem_send_lock:
                with self._problem_lock:
                    if self._problem_seq != seq:
                        return
                try:
                    cb(message)
                except Exception as exc:  # noqa: BLE001 - 知らせられなくても利用は続ける
                    log.warning("起動の問題を予約サイトに知らせられませんでした: %s", exc)

    def _watch_streamer(self, state: dict) -> None:
        """利用中にストリーマー (Virtual Desktop Streamer) が止まったら起動し直す。"""
        streamer = STREAMERS[self.cfg.streamer]
        now = time.monotonic()
        if is_process_running(streamer["processes"]):
            state["seen"] = True
            return
        if not state.get("seen") or now < state.get("next_try", 0.0):
            return
        state["next_try"] = now + 60  # 起動に時間がかかっても二重に起動しない
        exe = self.cfg.streamer_path
        msg = f"{streamer['label']} が止まっていたので起動し直しました"
        try:
            if not exe.is_file():
                raise OSError(f"見つかりません: {exe}")
            subprocess.Popen([str(exe)], cwd=str(exe.parent))
        except OSError as exc:
            msg = f"{streamer['label']} が止まっていて、起動し直せませんでした"
            log.error("%s: %s", msg, exc)
        else:
            log.warning("%s: %s", msg, exe)
        if msg not in self.warnings:
            self.warnings.append(msg)

    # --- 4. 待機 ---------------------------------------------------------

    def wait_for_session(self) -> None:
        duration_sec = (self.cfg.duration_min or 0) * 60
        deadline = time.monotonic() + duration_sec
        self._deadline = deadline
        log.info("セッション時間: %.1f 分 (Ctrl+C で途中終了)", duration_sec / 60)
        timer = self._vr_timer = self._start_vr_timer(deadline)
        try:
            self._wait_loop(deadline, duration_sec)
        finally:
            if timer:
                timer.stop()

    def _start_vr_timer(self, deadline: float):
        if not self.cfg.vr_timer or self.cfg.dry_run:
            return None
        try:
            from vr_timer import start_vr_timer

            return start_vr_timer(deadline, self.home / "vr_timer")
        except Exception as exc:  # noqa: BLE001 - タイマーが出なくても利用は続ける
            log.warning("VR の中のタイマーを始められませんでした: %s", exc)
            return None

    def _wait_loop(self, deadline: float, duration_sec: float) -> None:
        announced: set[int] = set()
        last_health_check = 0.0
        last_vrchat_check = 0.0
        vpn_was_up = True
        streamer_state: dict = {}

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.end_reason = "duration_elapsed"
                log.info("セッション時間が終了しました")
                return
            if self.stop_event.wait(min(1.0, remaining)):
                log.info("停止要求を受け取りました")
                return

            for mark in ANNOUNCE_AT:
                if remaining <= mark and mark not in announced and duration_sec > mark:
                    announced.add(mark)
                    log.info("残り %d 分です", mark // 60)

            now = time.monotonic()
            if now - last_health_check >= 30:
                last_health_check = now
                if self.cfg.vpn_interface and not self.cfg.dry_run:
                    up = is_interface_up(self.cfg.vpn_interface)
                    if vpn_was_up and not up:
                        log.warning("VPN '%s' が切断されました", self.cfg.vpn_interface)
                    elif not vpn_was_up and up:
                        log.info("VPN '%s' が復帰しました", self.cfg.vpn_interface)
                    vpn_was_up = up

            # VRChat が閉じられたら、少し待ってからもう一度起動する (借り手は VRChat の中だけで過ごす)
            if not self.cfg.dry_run and now - last_vrchat_check >= self.cfg.vrchat_check_sec:
                last_vrchat_check = now
                if self._aborting():
                    return
                self._maintain_lockdown()
                if self._guards_steam():
                    self._close_other_games()
                    if self._aborting():
                        return
                    for problem in self.audio_guard.apply():
                        if problem not in self.warnings:
                            self.warnings.append(problem)
                if self._aborting():
                    return
                if self.cfg.streamer_watch:
                    self._watch_streamer(streamer_state)
                self._expire_browser_notice()
                self._check_vrchat()
            # 覆いは貸し出し中ずっと出し、真ん中の文字だけ変える (閉じられたら 1 秒のうちに「準備しています」)
            self._update_cover()

    def _update_cover(self) -> None:
        """覆いの画面は貸し出し中ずっと出す (VD のメニューで「デスクトップ」に切り替えても、見えるのは覆いだけ)。

        VRChat が VR で動いている (ログで確かめた) 間は「貸し出し中」、それ以外は「準備しています」と出す。
        VR の表示はヘッドセットに出るので、覆いは VRChat の VR を邪魔しない。
        非常停止のあとは覆いを出し直さない。
        """
        if self.emergency or self._lockdown_released:
            return
        vr_up = self._vr["ok"] and is_process_running(VRCHAT_PROCESSES[:1])
        self.cover.show("貸し出し中", COVER_TEXT_LENDING if vr_up else COVER_TEXT)

    def _check_vrchat(self) -> None:
        """VRChat を見張る (待機の中で数秒ごと)。

        - Quest がつながったら (または借り手が予約ページの「VRChat を起動」を押したら)、VR モードで起動する
        - VRChat のログで VR になったか確かめ、なっていなければ SteamVR がヘッドセットを認識するのを待って起動し直す
        - 閉じられたら、数秒で VR モードで起動し直す (SteamVR の空の画面にいる時間をなくす)
        """
        if self._aborting():
            return
        st = self._vr
        now = time.monotonic()
        requested = self.launch_requested.is_set()
        if requested:
            self.launch_requested.clear()
            st["retries"] = 0
            self._steam.update(count=0, hold=False)
            self._shop.update(count=0, hold=False)
            self._steam_launch.update(restarts=0, failed=False, waiting_prev_at=None)
            with self._problem_lock:
                clearable = self._problem_kind in ("steam", "shop", "steam_launch", "browser")
            if clearable:
                self._clear_launch_problem()
            log.info("借り手が予約ページで「VRChat を起動」を押しました")
        headset = self._headset_connected()
        if headset and not st["headset_seen"]:
            st["headset_seen"] = True
            log.info("借り手の Quest がつながりました")
        if headset:
            self._check_vd_tailscale()
        # つながったか見分けられない PC でも、一度 VRChat が動いていれば、起動し直してよい
        may_launch = headset or requested or (st["seen"] and not st["headset_seen"])

        if is_process_running(VRCHAT_PROCESSES[:1]):
            was_seen = st["seen"]
            st["seen"], st["gone_at"] = True, None
            self._steam_launch.update(awaiting=False, restarts=0, failed=False, waiting_prev_at=None)
            with self._problem_lock:
                is_steam_launch = self._problem_kind == "steam_launch"
            if is_steam_launch:
                self._clear_launch_problem()
            if not was_seen and self._guards_steam():
                self._ensure_vrchat_audio()
            if self._check_vrchat_log_events():
                return
            if requested and not st["ok"]:
                self._restart_vrchat("借り手の操作で、VRChat を VR モードで起動し直します")
                return
            if st["ok"] or not self._vrchat_launched_wall:
                return  # VR で動いている・Agent が起動したものではない (前のログでは判断しない)
            result = vrchat_vr_result(self._vrchat_log_dir(), self._vrchat_launched_wall, self._vrchat_logs_before)
            if result == "ok":
                st["ok"], st["retries"] = True, 0
                log.info("VRChat が VR で起動しました (VRChat のログ: %s)", VRCHAT_VR_OK)
                if not self._aborting():
                    self.cover.show("VRChat が VR で立ち上がりました", COVER_TEXT_LENDING)
                if self._guards_steam():
                    self._ensure_vrchat_audio()
                with self._problem_lock:
                    is_launch_prob = self._problem_is_launch
                if is_launch_prob:
                    self._clear_launch_problem()
            elif result == "fail":
                # SteamVR がヘッドセットを認識してから起動し直す (準備中に起動しても、また VR にならない)
                quest_ok = headset or not st["headset_seen"]  # つながったか見分けられない PC では SteamVR だけで見る
                if not (self._steamvr_ready() and quest_ok):
                    if not st["waiting_logged"]:
                        st["waiting_logged"] = True
                        st["fail_since"] = now
                        log.warning("VRChat が VR になりませんでした。SteamVR が Quest を認識するのを待ってから起動し直します")
                    if now - st["fail_since"] < self.cfg.vr_fail_wait_sec:
                        return
                    # SteamVR が立ち上がらないまま時間が過ぎた。知らせて、起動し直しを試す (回数の上限あり)
                    self._report_problem("SteamVR が立ち上がらないため、VR モードで VRChat を起動できていません（Quest がつながっているか確かめてください）")
                    st["next_try"] = 0.0
                if now < st["next_try"]:
                    return
                if st["retries"] >= self.cfg.vr_retry_max:
                    self._report_problem("VR モードで VRChat を起動できませんでした（Quest がつながっているか確かめて、予約ページの「VRChat を起動」を押してください）")
                    return
                st["retries"] += 1
                self._restart_vrchat(f"VRChat が VR になっていないので、閉じて VR モードで起動し直します ({st['retries']}/{self.cfg.vr_retry_max} 回目)")
            return

        st["ok"] = False
        if (self._steam["hold"] or self._shop["hold"]) and not requested:
            return  # Steam でのログインが続いたので、借り手が「VRChat を起動」を押すまで起動しない
        if self._check_steam_launch_failure(now, may_launch):
            return
        if self._steam_launch["failed"] and not requested:
            return  # Steam 再起動の上限に達した。借り手が「VRChat を起動」を押すまで待つ
        if st["seen"]:
            if st["gone_at"] is None and not requested:
                st["gone_at"] = now
                log.info("VRChat が閉じられました。%d 秒後に VR モードで起動し直します", int(self.cfg.vrchat_restart_after_sec))
            elif requested or (now >= st["gone_at"] + self.cfg.vrchat_restart_after_sec and may_launch):
                # 借り手がボタンを押したら、待ち時間の途中でもすぐに起動する
                self._relaunch_vr()
                # 起動に時間がかかっても二重に起動しないよう、起動し直したあとから 1 分あける
                st["gone_at"] = time.monotonic() + 60
            return
        if self._vrchat_launched_at is None:
            # まだ一度も起動していない: Quest がつながるのを待つ
            if may_launch:
                self._relaunch_vr()
            return
        if requested:
            self._relaunch_vr()
        elif now - self._vrchat_launched_at >= self.cfg.vrchat_start_timeout_sec:
            if (self._is_steam_vrchat_target() and not is_process_running(VRCHAT_PROCESSES)
                    and is_process_running(STEAM_PROCESS_NAMES)
                    and self._steam_launch["restarts"] < self.cfg.steam_restart_max):
                self._handle_steam_launch_stuck(
                    f"{int(self.cfg.vrchat_start_timeout_sec)} 秒待っても VRChat が起動しませんでした",
                    may_launch,
                )
                return
            # 起動したのに VRChat が動かないまま時間が過ぎた。知らせて、もう一度起動する
            log.error("%d 秒待っても VRChat が起動しませんでした。もう一度起動します", int(self.cfg.vrchat_start_timeout_sec))
            self._report_problem("VR モードで VRChat を起動できませんでした")
            if may_launch:
                self._relaunch_vr()
            else:
                self._vrchat_launched_at = time.monotonic()  # 次に確かめるのは、また同じ時間のあと

    def _check_vrchat_log_events(self) -> bool:
        """VRChat のログの新しい行を読み、ショップでの購入・Steam でのログインを見つけたら対応する。閉じたら True。"""
        if not self._vrchat_launched_wall:
            return False
        with self._problem_lock:
            pkind = self._problem_kind
        if not (self.cfg.shop_block and self._shop_patterns) and \
                not (self.cfg.steam_login_block and self._steam_patterns) and \
                pkind not in ("steam", "shop"):
            return False
        sl = self._steam
        path = _newest_new_log_path(self._vrchat_log_dir(), self._vrchat_launched_wall, self._vrchat_logs_before)
        if path is None or path.name in sl["handled"]:
            return False
        name = path.name
        # 前に読んだところから後ろだけを読む (ログは数 MB になることがある)
        text, sl["pos"][name] = read_log_from(path, sl["pos"].get(name, 0))
        if not text:
            return False
        # 請求が起きるほうを先に見る
        if self._check_shop(name, text):
            return True
        return self._check_steam_login(name, text)

    def _check_shop(self, name: str, text: str) -> bool:
        """ショップで購入しようとした行があれば、VRChat を閉じて知らせ、起動し直す (続いたら止める)。"""
        if not self.cfg.shop_block or not self._shop_patterns:
            return False
        line = find_shop_line(text, self._shop_patterns)
        if line is None:
            return False
        sh = self._shop
        self._steam["handled"].add(name)
        sh["count"] += 1
        log.warning("VRChat のショップで購入しようとしました (ログ: %s)。VRChat を閉じます (%d/%d 回目)",
                    line[:200], sh["count"], self.cfg.steam_login_retry_max)
        kill_processes(VRCHAT_PROCESSES, self.cfg.kill_timeout_sec, self.cfg.dry_run)
        self._vr.update(seen=False, ok=False, gone_at=None, waiting_logged=False, next_try=time.monotonic() + 30)
        self._show_vr_message(SHOP_MESSAGE)
        if sh["count"] >= self.cfg.steam_login_retry_max:
            sh["hold"] = True
            self._report_problem(
                f"VRChat のショップで購入しようとしたことが {sh['count']} 回続いたので、VRChat を止めました。"
                "貸し出し中はショップは使えません。続けるときは予約ページの「VRChat を起動」を押してください",
                launch=False, kind="shop")
            return True
        self._report_problem(SHOP_PROBLEM, launch=False, kind="shop")
        self._relaunch_vr()
        return True

    def _check_steam_login(self, name: str, text: str) -> bool:
        """VRChat のログで、Steam (貸し手の Steam アカウント) でログインしたと分かったら、閉じて起動し直す。

        閉じたら True。ログイン情報 (LocalLow\\VRChat\\VRChat・HKCU\\Software\\VRChat\\VRChat) を消すので、
        起動し直した VRChat はログインの画面から始まる。続けて steam_login_retry_max 回になったら、
        起動し直すのをやめて予約ページに知らせる (借り手が「VRChat を起動」を押すと再開)。
        """
        sl = self._steam
        block_steam = bool(self.cfg.steam_login_block and self._steam_patterns)
        # steam_login_block が無効でも、メールログイン後にショップ等の警告を消せるよう email ログは確認する
        with self._problem_lock:
            pkind = self._problem_kind
        if not block_steam and pkind not in ("steam", "shop"):
            return False
        kind = vrchat_login_kind(text, self._steam_patterns if block_steam else ())
        if kind is None:
            return False
        if kind[0] == "email":
            with self._problem_lock:
                is_steam_or_shop = self._problem_kind in ("steam", "shop")
            if sl["count"] or is_steam_or_shop:
                log.info("借り手がメールアドレス (VRChat アカウント) でログインしました")
                sl["count"] = 0
                if is_steam_or_shop:
                    self._clear_launch_problem()
            return False
        if not block_steam:
            return False
        sl["handled"].add(name)
        sl["count"] += 1
        log.warning("VRChat に Steam でログインしました (ログ: %s)。VRChat を閉じて、ログイン情報を消します (%d/%d 回目)",
                    kind[1][:200], sl["count"], self.cfg.steam_login_retry_max)
        kill_processes(VRCHAT_PROCESSES, self.cfg.kill_timeout_sec, self.cfg.dry_run)
        self._forget_vrchat_login()
        self._vr.update(seen=False, ok=False, gone_at=None, waiting_logged=False, next_try=time.monotonic() + 30)
        self._show_vr_message(STEAM_LOGIN_MESSAGE)
        if sl["count"] >= self.cfg.steam_login_retry_max:
            sl["hold"] = True
            self._report_problem(
                f"VRChat に Steam でのログインが {sl['count']} 回続いたので、VRChat を止めました。"
                "メールアドレス（VRChat アカウント）でログインできるように、予約ページの「VRChat を起動」を押してください",
                launch=False, kind="steam")
            return True
        self._report_problem(STEAM_LOGIN_PROBLEM, launch=False, kind="steam")
        self._relaunch_vr()
        return True

    def _forget_vrchat_login(self) -> None:
        """VRChat のログイン情報を消す (VRChat を閉じたあと)。写真 (Pictures\\VRChat) は消さない。"""
        data = self.cfg.vrchat_log_dir or vrchat_data_dir()
        problems = []
        if data:
            synced = cloud_sync_root_of(data)
            if synced:
                msg = f"クラウド同期フォルダ ({synced}) の中なので削除しませんでした: {data}"
                log.warning(msg)
                problems.append(msg)
            else:
                problems += wipe_directory(data, dry_run=self.cfg.dry_run)
        problems += delete_registry_tree(VRCHAT_REGISTRY_KEY, self.cfg.dry_run)
        for problem in problems:
            if problem not in self.warnings:
                self.warnings.append(problem)

    def _show_vr_message(self, text: str, seconds: float = 30.0) -> None:
        """VR の中 (目の前) にお知らせを出す。タイマーが動いていなければ何もしない。"""
        timer = self._vr_timer
        if timer is None:
            return
        try:
            timer.show_message(text, seconds)
        except Exception as exc:  # noqa: BLE001 - 出せなくても予約ページには知らせている
            log.warning("VR の中にお知らせを出せませんでした: %s", exc)

    def _restart_vrchat(self, reason: str) -> None:
        if self._aborting():
            return
        log.warning("%s", reason)
        self.cover.show("VRChat を起動し直します", COVER_TEXT)
        kill_processes(VRCHAT_PROCESSES, self.cfg.kill_timeout_sec, self.cfg.dry_run)
        self._vr.update(seen=False, ok=False, gone_at=None, waiting_logged=False,
                        next_try=time.monotonic() + 30)
        if self._aborting():
            return
        self._relaunch_vr()

    def _relaunch_vr(self) -> None:
        """VRChat を VR モードで起動する (起動に失敗しても待機は続ける)。"""
        try:
            self._start_vr()
        except AgentError as exc:
            log.error("%s", exc)
            if str(exc) not in self.warnings:
                self.warnings.append(str(exc))

    # --- 5. 終了処理 -----------------------------------------------------

    def _guards_steam(self) -> bool:
        """Steam を守る処理 (メニューを止める・ほかのゲームを閉じる) をするか。Windows の本番だけ。"""
        return sys.platform == "win32" and not self.cfg.dry_run

    def _guards_explorer(self) -> bool:
        """貸し出し中に explorer.exe (タスクバー・スタートメニュー) を止めるか。Windows の本番だけ。"""
        return self.cfg.lock_explorer and self._guards_steam()

    def _guards_browser(self) -> bool:
        """貸し出し中にブラウザの起動を止めるか。Windows の本番だけ。"""
        return self.cfg.block_browser and self._guards_steam()

    def _recover_vd_steamvr_driver(self) -> None:
        """Virtual Desktop の利用時、SteamVR のセーフモード等で無効化されたドライバを有効に戻す。"""
        if not self._guards_steam() or self.cfg.streamer != "vd":
            return
        for problem in recover_vd_steamvr_driver(self.steamvr_lock.root_finder):
            if problem not in self.warnings:
                self.warnings.append(problem)

    def _close_other_games(self) -> None:
        """VRChat 以外のゲームやアプリが起動されたら、すぐに閉じて記録に残す (予約サイトにも知らせる)。

        - Steam のライブラリのゲーム (VRChat と SteamVR のほか)
        - Steam や SteamVR から起動された、VRChat・SteamVR・ALVR・Virtual Desktop 以外のアプリ
        """
        root = steam_root()
        if root is None:
            return
        libraries = steam_library_dirs(root)
        started = self.started_at.timestamp() if self.started_at else time.time()
        found = other_steam_games(libraries) + unexpected_apps(
            libraries, root, self.cfg.launch_first, started_after=started)
        for pid, name in dict(found).items():
            try:
                psutil.Process(pid).kill()
            except (psutil.Error, ValueError):
                pass
            if name not in self._closed_games:
                self._closed_games.add(name)
                msg = f"VRChat 以外のゲームやアプリ（{name}）が起動されたので閉じました"
                log.warning(msg)
                self.warnings.append(msg)
                self._report_problem(msg, launch=False)
        if not self.steamvr_lock.is_applied():
            log.warning("SteamVR のメニューの設定が変えられていました。止め直します")
            self.warnings += self.steamvr_lock.apply()

    def cleanup_session(self) -> None:
        """何度呼ばれても 1 回だけ実行する (Ctrl+C とウィンドウ閉じが重なっても安全)。"""
        # 片づけ開始を即座に宣言し、_wait_loop からの再停止・再装着を完全に止める
        with self._lockdown_lock:
            self._lockdown_released = True
            self._input_started = False
            self.explorer_lock.mark_released()
        with self._cleanup_lock:
            if self._cleaned_up:
                return
            log.info("=== 終了処理を開始します ===")
            # VRChat を閉じる前に覆う (非常停止時はすでに幕を消しているので出し直さない)
            if not self.emergency:
                self.cover.show("終わりの片づけ", COVER_TEXT_CLEANUP)
            try:
                self._cleanup_steps()
            finally:
                # 片づけの途中で失敗しても、ブラウザ監視・キーボードとマウス・タスクマネージャー・explorer.exe・通知は戻し、覆いは必ず消す
                self._input_started = False
                had_recovery = self._recovery_armed or self.explorer_lock.is_locked() or self.toast_guard.backup.exists()
                restore_problems: list[str] = []
                for step in (self.browser_guard.stop,
                             self.input_blocker.stop,
                             lambda: restore_problems.extend(set_task_manager_locked(False, self.cfg.dry_run)),
                             lambda: restore_problems.extend(self.explorer_lock.restore(clear_runonce=False)),
                             lambda: restore_problems.extend(self.toast_guard.restore()),
                             self.cover.close):
                    try:
                        step()
                    except Exception as exc:  # noqa: BLE001 - 1 つ失敗しても残りは必ず行う
                        restore_problems.append(str(exc))
                        log.exception("終了処理の後始末に失敗")
                # 全部戻せたときだけ RunOnce と見張り役を消す (失敗時はサインイン時回復を残す)
                if not restore_problems and had_recovery and not self.cfg.dry_run and not self.explorer_lock.is_locked() and not self.toast_guard.backup.exists():
                    self._recovery_armed = False
                    try:
                        self.explorer_lock.finalize_recovery()
                    except Exception:  # noqa: BLE001
                        pass

    def _ensure_vrchat_audio(self, vd_only: bool = True) -> None:
        """Virtual Desktop の音声デバイス上の VRChat セッションの消音を外し、音量を戻す。"""
        for problem in self.audio_guard.ensure_vrchat_audio(vd_only=vd_only):
            if problem not in self.warnings:
                self.warnings.append(problem)

    def _cleanup_steps(self) -> None:
        """終了処理の中身 (cleanup_session から 1 回だけ呼ぶ)。"""
        self._tailscale_warned = False
        STATUS.session_warning = ""
        # VRChat を閉じる前に、VRChat の音声セッションを消音解除しておく (Windows が消音状態を保存し続けるのを防ぐ)
        if self._guards_steam():
            self._ensure_vrchat_audio(vd_only=False)
        # VD Streamer を閉じてから、ブラウザ監視・キーボードとマウス・explorer.exe・通知を戻す (借り手がつながっている間は止めたまま)
        self._terminate_all()
        self.browser_guard.stop()
        self._clear_browser_notice_local()
        self._input_started = False
        self.input_blocker.stop()
        had_recovery = self._recovery_armed or self.explorer_lock.is_locked() or self.toast_guard.backup.exists()
        restore_problems: list[str] = []
        restore_problems += set_task_manager_locked(False, self.cfg.dry_run)
        if self._guards_explorer() or self.explorer_lock.is_locked():
            restore_problems += self.explorer_lock.restore(clear_runonce=False)
        restore_problems += self.toast_guard.restore()
        # SteamVR を閉じてから、メニューの設定を元に戻す (動いている間に戻すと、閉じるときに上書きされる)
        if self._guards_steam():
            restore_problems += self.steamvr_lock.restore()
            restore_problems += self.audio_guard.restore()
        self.warnings += restore_problems
        # 全部戻せたあとにだけ RunOnce と見張り役を消す
        if not restore_problems and had_recovery and not self.cfg.dry_run:
            self._recovery_armed = False
            self.explorer_lock.finalize_recovery()
        if self.before_wipe:
            try:
                self.before_wipe()
            except Exception as exc:  # noqa: BLE001 - 送信に失敗しても他の削除は必ず行う
                log.exception("削除前の処理に失敗")
                self.warnings.append(f"削除前の処理に失敗: {exc}")
                if self.delivered_photos is None:
                    self.delivered_photos = set()
        self._wipe_all()
        self.ended_at = dt.datetime.now()
        self._write_state("completed" if not self.errors else "completed_with_errors")
        self._save_report()
        self._cleaned_up = True
        if self.errors:
            log.error("=== 終了処理が完了しました (エラー %d 件) ===", len(self.errors))
        else:
            log.info("=== 終了処理が完了しました。クリーンな状態です ===")

    def _authorize_borrower(self) -> None:
        """借り手の Meta ユーザー名の準備状況を確認して記録する。

        Virtual Desktop Streamer の設定ファイルやレジストリは書き換えない
        (規約とアップデートで壊れるリスクを避けるため)。
        貸し手が Agent の画面からコピーして Streamer に貼り、✓ (準備済み) を押す運用。
        """
        name = self.cfg.borrower_meta_username
        if not name or self.cfg.streamer != "vd":
            return
        if self.cfg.vd_ready:
            log.info("借り手の Meta ユーザー名 '%s' は Virtual Desktop Streamer 準備済みです", name)
            return
        msg = (
            f"借り手の Meta ユーザー名 '{name}' の Streamer 準備が未確認です。"
            "Virtual Desktop Streamer の「Oculus/Meta Username(s)」に貼ってください"
        )
        log.warning(msg)
        self.warnings.append(msg)

    def request_stop(self, reason: str) -> None:
        self.end_reason = reason
        self.stop_event.set()

    def emergency_stop(self) -> None:
        """貸し手の非常停止 (Ctrl + Alt + Shift + F12)。

        押した瞬間に通信・終了処理・写真送信を待たず、入力停止の解除・explorer.exe の復帰・
        タスクマネージャーと通知の復帰・覆いの画面 (GUI の CoverWindow 含む) の消去を即座に行う。
        そのあと裏で通常の後片付け (VRChat/VD の終了と痕跡削除) に進む。
        サーバーモードでは、予約の受付もやめる (同じ予約をすぐ再開しない)。
        """
        with self._lockdown_lock:
            self.emergency = True
            self._lockdown_released = True
            self._input_started = False
            self.input_blocker.mark_stopping()
            self.explorer_lock.mark_released()
            self.browser_guard.mark_released()
        STATUS.set_emergency(True)
        msg = f"貸し手が非常停止しました（{EMERGENCY_KEYS_LABEL}）"
        if msg not in self.warnings:
            self.warnings.append(msg)
        self.request_stop("lender_emergency_stop")
        self._release_lockdown_immediately()

    # --- 内部処理 --------------------------------------------------------

    def _terminate_all(self) -> None:
        """VRChat → SteamVR → ストリーマーの順に閉じる。

        VRChat は借り手のデータを残さないため、すぐに終わらせる。SteamVR とストリーマー (VD Streamer・ALVR) は
        力ずくで終わらせると、SteamVR がセーフモードで VD のドライバを止めたり、VD が次につながらなくなったりするので、
        まず正規の方法で閉じ (SteamVR は vrmonitor に「閉じて」を送る)、終わらないときだけ力ずくで終わらせる。
        VirtualDesktop.Service (Windows のサービス) は止めない。
        """
        self.errors += kill_processes(VRCHAT_PROCESSES, self.cfg.kill_timeout_sec, self.cfg.dry_run)
        graceful_sec = min(self.cfg.graceful_close_sec, 5.0) if self.emergency else self.cfg.graceful_close_sec
        self._close_steamvr(graceful_sec=graceful_sec)
        streamer = STREAMERS[self.cfg.streamer]
        errors, forced = close_processes(streamer["processes"], graceful_sec, self.cfg.dry_run,
                                         kill_timeout=self.cfg.kill_timeout_sec)
        self.errors += errors
        if forced:
            self.warnings.append(f"{streamer['label']} が自分で終わらなかったので、力ずくで終了しました")

    def _close_steamvr(self, graceful_sec: float | None = None) -> None:
        """SteamVR を正規の方法で閉じる (vrmonitor に合図 → vrserver・vrcompositor が自分で終わるのを待つ)。

        力ずくで終わらせたときは、次に SteamVR が立ち上がるときにセーフモードで VD のドライバが止められることがあるので、
        記録に残す (次の準備・VRChat の起動の前に recover_vd_steamvr_driver で必ず戻す)。
        """
        timeout = self.cfg.graceful_close_sec if graceful_sec is None else graceful_sec
        errors, forced = close_processes(STEAMVR_PROCESSES, timeout, self.cfg.dry_run,
                                         signal_names=(STEAMVR_MONITOR,), kill_timeout=self.cfg.kill_timeout_sec)
        self.errors += errors
        if forced:
            msg = "SteamVR が自分で終わらなかったので、力ずくで終了しました（次の準備で VD のドライバを戻します）"
            log.warning(msg)
            if msg not in self.warnings:
                self.warnings.append(msg)

    def photo_window(self, same_session: bool = False) -> tuple[float, float | None] | None:
        """今回の写真とみなす時間の範囲 (開始, 終わり)。分からなければ None (写真は送らないし消さない)。

        Agent が落ちたあとの片付けでは、状態ファイルに残した範囲を使う。
        """
        if self.photos_since is not None:
            return self.photos_since, self._photos_until()
        state = self._read_state()
        if state.get("status") != "running" or (same_session and state.get("session_id") != self.session_id):
            return None
        since, until = state.get("photos_since"), state.get("photos_until")
        return (since, until) if since else None

    def _photos_until(self) -> float | None:
        """利用時間の終わり (後片付けの分の 5 分を足す)。後から貸し手が撮った写真を混ぜないため。"""
        if self.photos_since is None or self.cfg.duration_min is None:
            return None
        return self.photos_since + self.cfg.duration_min * 60 + 300

    def _wipe_photos(self, directory: Path) -> list[str]:
        """写真フォルダは丸ごと消さず、今回の写真のうち削除対象だけを消す (貸し手の前からの写真は残す)。

        写真送信を行った場合は、送信に成功した写真だけを削除し、
        送信失敗・413 打ち切り・圧縮不能スキップの写真は端末に残す。
        """
        window = self.photo_window()
        if window is None:
            log.info("今回の写真はないため、写真フォルダは消しません: %s", directory)
            return []
        candidates = session_photos(directory, *window)
        if self.delivered_photos is not None:
            delivered = {p.resolve() for p in self.delivered_photos}
            targets = [f for f in candidates if f.resolve() in delivered]
            kept_files = [f for f in candidates if f.resolve() not in delivered]
            if kept_files:
                log.warning("未送信またはスキップされた写真 %d 枚は削除せず残します: %s", len(kept_files), directory)
                if not self.cfg.dry_run:
                    record_unsent_photos(self.home, kept_files, session_id=self.session_id)
        else:
            targets = candidates
        errors: list[str] = []
        for f in targets:
            if self.cfg.dry_run:
                log.info("[dry-run] 削除対象: %s", f)
                continue
            try:
                f.chmod(stat.S_IWRITE | stat.S_IREAD)
                f.unlink(missing_ok=True)
            except OSError as exc:
                errors.append(f"写真を削除できませんでした: {f}: {exc}")
                log.error(errors[-1])
        return errors

    def _wipe_all(self) -> None:
        pics = pictures_dir()
        photo_dirs = {d for d in (screenshot_dir(self.cfg), pics / "VRChat" if pics else None) if d}
        for target in self.cfg.wipe_targets:
            synced = cloud_sync_root_of(target)
            if synced:
                if target.exists():
                    msg = (
                        f"クラウド同期フォルダ ({synced}) の中なので削除しませんでした: {target}。"
                        "借り手のデータが残っている可能性があります。"
                        "OneDrive などと連携していない、貸し出し専用のローカルユーザーを使ってください"
                    )
                    log.error(msg)
                    self.errors.append(msg)
                else:
                    log.info("クラウド同期フォルダの中ですが、存在しないためスキップ: %s", target)
                continue
            if target in photo_dirs:
                self.errors += self._wipe_photos(target)
                continue
            self.errors += wipe_directory(target, dry_run=self.cfg.dry_run)
        self.errors += delete_registry_tree(VRCHAT_REGISTRY_KEY, self.cfg.dry_run)
        if self.cfg.registry_baseline:
            self.errors += import_registry_baseline(self.cfg.registry_baseline, self.cfg.dry_run)

    def _read_state(self) -> dict:
        try:
            return json.loads(self.state_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except Exception as exc:  # noqa: BLE001
            log.warning("状態ファイルを読めません: %s", exc)
            return {}

    def _write_state(self, status: str) -> None:
        if self.cfg.dry_run:
            return
        try:
            self.home.mkdir(parents=True, exist_ok=True)
            self.state_file.write_text(
                json.dumps(
                    {
                        "session_id": self.session_id,
                        "status": status,
                        "updated_at": dt.datetime.now().isoformat(timespec="seconds"),
                        **({"photos_since": self.photos_since, "photos_until": self._photos_until()}
                           if status == "running" else {}),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("状態ファイルを書けません: %s", exc)

    def build_report(self) -> dict:
        with self._problem_lock:
            problem = "" if self._problem_kind == "browser" else self.problem
            warnings = list(self.warnings)
        return {
            "session_id": self.session_id,
            "host": os.environ.get("COMPUTERNAME", ""),
            "started_at": self.started_at.isoformat(timespec="seconds") if self.started_at else None,
            "ended_at": self.ended_at.isoformat(timespec="seconds") if self.ended_at else None,
            "planned_duration_min": self.cfg.duration_min,
            "end_reason": self.end_reason,
            "streamer": self.cfg.streamer,
            "clean": not self.errors,
            "errors": self.errors,
            "warnings": warnings,
            # 起動の問題 (なければ空)。予約ページと管理画面に出す
            "problem": problem,
            "dry_run": self.cfg.dry_run,
        }

    def _save_report(self) -> None:
        if self.cfg.dry_run:
            log.info("[dry-run] レポート: %s", json.dumps(self.build_report(), ensure_ascii=False))
            return
        try:
            report_dir = self.home / "reports"
            report_dir.mkdir(parents=True, exist_ok=True)
            path = report_dir / f"session-{self.session_id}.json"
            path.write_text(
                json.dumps(self.build_report(), ensure_ascii=False, indent=2), encoding="utf-8"
            )
            log.info("セッションレポートを保存しました: %s", path)
            storage = build_storage(self.cfg)
            if storage:
                storage.upload(path, f"reports/{path.name}")
                log.info("セッションレポートをアップロードしました")
        except Exception as exc:  # noqa: BLE001
            log.error("セッションレポートの保存/アップロードに失敗: %s", exc)



# ---------------------------------------------------------------------------
# スクリーンショットを借り手に届ける
# ---------------------------------------------------------------------------

SCREENSHOT_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
# 予約サイトの手前 (Cloudflare) やメール/送信制限で 413 にならないよう、1 通の zip は 25 MB 以内に分ける
SCREENSHOT_MAX_BYTES = 25 * 1000 * 1000
_ZIP_EOCD_BYTES = 22
# 65,535 件以上で ZIP64 EOCD (+76 バイト) が付与されるのを避けるための 1 バッチ上限
_ZIP_MAX_ENTRIES_NO_ZIP64 = 65534
UNSENT_PHOTOS_FILE = "unsent_photos.json"
UNSENT_PHOTO_RETENTION_DAYS = 7
PENDING_FINISHED_FILE = "pending_finished.json"
PENDING_FINISHED_TTL_DAYS = 7
PENDING_FINISHED_BACKOFF_INITIAL_SEC = 30.0
PENDING_FINISHED_BACKOFF_MAX_SEC = 3600.0


def _write_json_atomic(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _file_created_at_ns(st: os.stat_result) -> int:
    return getattr(st, "st_birthtime_ns", st.st_ctime_ns)


def _load_unsent_photo_records(home: Path) -> list[dict]:
    path = home / UNSENT_PHOTOS_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        log.warning("未送信写真の記録を読めません: %s", exc)
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict) and isinstance(item.get("path"), str)]


def _save_unsent_photo_records(home: Path, records: list[dict]) -> None:
    path = home / UNSENT_PHOTOS_FILE
    if not records:
        path.unlink(missing_ok=True)
        return
    try:
        _write_json_atomic(path, records)
    except OSError as exc:
        log.warning("未送信写真の記録を保存できません: %s", exc)


def _unsent_entry_matches(entry: dict, path: Path, *, allow_cloud_sync: bool = False) -> bool:
    """記録しておいた「その貸し出しで撮られた写真」と厳密に一致するか。迷う写真は False。"""
    try:
        if path.is_symlink() or not path.is_file():
            return False
        if path.suffix.lower() not in SCREENSHOT_EXTENSIONS:
            return False
        if not allow_cloud_sync and cloud_sync_root_of(path):
            return False
        st = path.stat()
        return (
            st.st_size == int(entry["size"])
            and st.st_mtime_ns == int(entry["mtime_ns"])
            and _file_created_at_ns(st) == int(entry["ctime_ns"])
        )
    except (OSError, KeyError, TypeError, ValueError):
        return False


def record_unsent_photos(
    home: Path,
    paths: Iterable[Path],
    session_id: str,
    now: float | None = None,
    retention_days: int = UNSENT_PHOTO_RETENTION_DAYS,
) -> int:
    """送れずに残った「この貸し出しの写真」だけを指紋付きで記録する (7 日後に自動削除するため)。"""
    ts = time.time() if now is None else now
    expires_at = ts + retention_days * 86400
    records = _load_unsent_photo_records(home)
    existing_keys = {
        (str(r.get("path", "")).lower(), r.get("size"), r.get("mtime_ns"), r.get("ctime_ns"))
        for r in records
    }
    added = 0
    for p in paths:
        try:
            if p.is_symlink() or not p.is_file():
                continue
            if p.suffix.lower() not in SCREENSHOT_EXTENSIONS:
                continue
            resolved = str(p.resolve())
            st = p.stat()
        except OSError:
            continue
        size = st.st_size
        mtime_ns = st.st_mtime_ns
        ctime_ns = _file_created_at_ns(st)
        key = (resolved.lower(), size, mtime_ns, ctime_ns)
        if key in existing_keys:
            continue
        existing_keys.add(key)
        records.append({
            "path": resolved,
            "size": size,
            "mtime_ns": mtime_ns,
            "ctime_ns": ctime_ns,
            "session_id": session_id,
            "recorded_at": ts,
            "expires_at": expires_at,
        })
        added += 1
    if added:
        _save_unsent_photo_records(home, records)
    return added


def purge_expired_unsent_photos(home: Path, now: float | None = None, dry_run: bool = False) -> int:
    """記録しておいた未送信写真のうち、7 日を過ぎたものだけを安全に削除する。

    サイズ・更新時刻・作成時刻が記録と完全一致する通常画像だけを対象にし、
    書き換え・差し替え・シンボリックリンク・クラウド同期フォルダ等、迷う写真は絶対に消さない。
    """
    path = home / UNSENT_PHOTOS_FILE
    if not path.exists():
        return 0
    records = _load_unsent_photo_records(home)
    if not records:
        path.unlink(missing_ok=True)
        return 0
    ts = time.time() if now is None else now
    kept: list[dict] = []
    deleted = 0
    changed = False
    for entry in records:
        p = Path(entry["path"])
        try:
            expires_at = float(entry["expires_at"])
        except (KeyError, TypeError, ValueError):
            changed = True
            continue
        if not p.exists():
            changed = True
            continue
        if ts >= expires_at:
            if not _unsent_entry_matches(entry, p, allow_cloud_sync=False):
                log.info("記録と一致しないか削除対象外のため残します (記録のみ解除): %s", p.name)
                changed = True
                continue
            if dry_run:
                log.info("[dry-run] 期限切れの未送信写真を削除対象: %s", p)
                kept.append(entry)
                continue
            try:
                p.chmod(stat.S_IWRITE | stat.S_IREAD)
                p.unlink(missing_ok=True)
                deleted += 1
                changed = True
            except OSError as exc:
                log.warning("期限切れの未送信写真を削除できませんでした: %s: %s", p.name, exc)
                kept.append(entry)
        else:
            if _unsent_entry_matches(entry, p, allow_cloud_sync=True):
                kept.append(entry)
            else:
                changed = True
    if changed:
        _save_unsent_photo_records(home, kept)
    if deleted:
        log.info("保存期限を過ぎた未送信写真を %d 枚削除しました", deleted)
    return deleted


def unsent_photos_summary(home: Path, now: float | None = None) -> dict:
    """PC に残っている未送信写真の枚数と自動削除予定日を返す (ファイル名・中身は返さない)。"""
    records = _load_unsent_photo_records(home)
    if not records:
        return {"count": 0, "earliest_expires_at": None, "latest_expires_at": None}
    valid_expires: list[float] = []
    for entry in records:
        p = Path(entry["path"])
        if not _unsent_entry_matches(entry, p, allow_cloud_sync=True):
            continue
        try:
            valid_expires.append(float(entry["expires_at"]))
        except (KeyError, TypeError, ValueError):
            continue
    if not valid_expires:
        return {"count": 0, "earliest_expires_at": None, "latest_expires_at": None}
    return {
        "count": len(valid_expires),
        "earliest_expires_at": min(valid_expires),
        "latest_expires_at": max(valid_expires),
    }


def _normalize_server_url(url: str) -> str:
    """比較用にサーバー URL を正規化する (トークンや認証情報は含めない)。"""
    raw = str(url or "").strip().rstrip("/")
    if not raw:
        return ""
    parts = urllib.parse.urlsplit(raw)
    if not parts.scheme or not parts.netloc:
        return ""
    host = (parts.hostname or "").lower()
    if not host:
        return ""
    try:
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return ""
    path = parts.path.rstrip("/")
    return f"{parts.scheme.lower()}://{host}{port}{path}"


def _pending_finished_backoff(retry_count: int) -> float:
    exp = max(0, retry_count - 1)
    return min(PENDING_FINISHED_BACKOFF_MAX_SEC, PENDING_FINISHED_BACKOFF_INITIAL_SEC * (2 ** exp))


def load_pending_finished(home: Path) -> list[dict]:
    path = home / PENDING_FINISHED_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        log.warning("未達の終了報告を読めません: %s", exc)
        return []
    if not isinstance(data, list):
        return []
    return [
        item for item in data
        if isinstance(item, dict) and isinstance(item.get("booking_id"), int) and isinstance(item.get("report"), dict)
    ]


def _save_pending_finished_entries(home: Path, entries: list[dict]) -> None:
    path = home / PENDING_FINISHED_FILE
    if not entries:
        path.unlink(missing_ok=True)
        return
    try:
        _write_json_atomic(path, entries)
    except OSError as exc:
        log.warning("未達の終了報告を保存できません: %s", exc)


def save_pending_finished(
    home: Path,
    booking_id: int,
    report: dict,
    server_url: str = "",
    now: float | None = None,
) -> None:
    normalized = _normalize_server_url(server_url)
    if not normalized:
        log.warning("サーバー URL が不明なため終了報告を保留しません: booking=%s", booking_id)
        return
    ts = time.time() if now is None else now
    entries = [
        e for e in load_pending_finished(home)
        if not (e.get("booking_id") == booking_id and _normalize_server_url(e.get("server_url", "")) == normalized)
    ]
    entries.append({
        "booking_id": int(booking_id),
        "server_url": normalized,
        "report": report,
        "saved_at": ts,
        "retry_count": 0,
        "next_retry_at": ts,
    })
    _save_pending_finished_entries(home, entries)


def remove_pending_finished(home: Path, booking_id: int, server_url: str = "") -> None:
    path = home / PENDING_FINISHED_FILE
    if not path.exists():
        return
    normalized = _normalize_server_url(server_url)
    entries = [
        e for e in load_pending_finished(home)
        if not (
            e.get("booking_id") == booking_id
            and (not normalized or _normalize_server_url(e.get("server_url", "")) == normalized)
        )
    ]
    _save_pending_finished_entries(home, entries)


def send_or_queue_finished(client: "ServerClient", home: Path, booking_id: int, report: dict) -> bool:
    """終了報告を送り、一時的な失敗なら再送キューに保存する (再起動や非常停止のあとも再送するため)。"""
    server_url = _normalize_server_url(getattr(client, "base_url", ""))
    if client.finished(booking_id, report):
        remove_pending_finished(home, booking_id, server_url)
        return True
    perm_code = getattr(client, "last_finished_permanent_error", None)
    if perm_code is not None:
        remove_pending_finished(home, booking_id, server_url)
        log.warning(
            "終了報告が回復しないエラー (%s) のため再送キューに入れません: booking=%s",
            perm_code, booking_id,
        )
        return False
    save_pending_finished(home, booking_id, report, server_url=server_url)
    log.warning("終了報告を保留しました (再接続時に再送します): booking=%s", booking_id)
    return False


def flush_pending_finished(client: "ServerClient", home: Path, now: float | None = None) -> int:
    """保留中の /finished を、現在接続中のサーバーと一致するものだけ送り直す。送れた件数を返す。"""
    entries = load_pending_finished(home)
    if not entries:
        return 0
    current_url = _normalize_server_url(getattr(client, "base_url", ""))
    ts = time.time() if now is None else now
    ttl_sec = PENDING_FINISHED_TTL_DAYS * 86400
    sent = 0
    changed = False
    remaining: list[dict] = []
    transient_failed = False

    for idx, entry in enumerate(entries):
        booking_id = int(entry["booking_id"])
        entry_url = _normalize_server_url(entry.get("server_url", ""))
        # URL のない古い記録は別サーバーへ誤送信する恐れがあるため送らず破棄する
        if not entry_url:
            log.warning("サーバー URL のない古い終了報告記録は誤送信防止のため破棄します: booking=%s", booking_id)
            changed = True
            continue
        try:
            saved_at = float(entry.get("saved_at", 0.0))
        except (TypeError, ValueError):
            saved_at = 0.0
        if saved_at <= 0.0 or ts - saved_at >= ttl_sec:
            log.warning(
                "保留していた終了報告が期限 (%d 日) を過ぎたため破棄します: booking=%s",
                PENDING_FINISHED_TTL_DAYS, booking_id,
            )
            changed = True
            continue
        if not current_url or entry_url != current_url:
            remaining.append(entry)
            continue
        try:
            next_retry_at = float(entry.get("next_retry_at", 0.0))
        except (TypeError, ValueError):
            next_retry_at = 0.0
        if transient_failed or ts < next_retry_at:
            remaining.append(entry)
            continue

        report = entry["report"]
        try:
            ok = (
                client.finished(booking_id, report, attempts=1)
                if isinstance(client, ServerClient)
                else client.finished(booking_id, report)
            )
        except AuthError:
            # 変更済み分だけ先に反映してから認証エラーを伝える
            remaining.append(entry)
            remaining.extend(entries[idx + 1:])
            if changed:
                _save_pending_finished_entries(home, remaining)
            raise
        if ok:
            sent += 1
            changed = True
            log.info("保留していた終了報告を送信しました: booking=%s", booking_id)
            continue
        perm_code = getattr(client, "last_finished_permanent_error", None)
        if perm_code is not None:
            changed = True
            log.warning(
                "保留していた終了報告が回復しないエラー (%s) のため再送をやめます: booking=%s",
                perm_code, booking_id,
            )
            continue
        # 通信エラー・5xx は間隔を延ばしながら再送を続け、この回の連続タイムアウトは防ぐ
        retry_count = int(entry.get("retry_count", 0)) + 1
        delay = _pending_finished_backoff(retry_count)
        updated = {**entry, "retry_count": retry_count, "next_retry_at": ts + delay}
        remaining.append(updated)
        changed = True
        transient_failed = True

    if changed:
        _save_pending_finished_entries(home, remaining)
    return sent


def screenshot_dir(cfg: AgentConfig) -> Path | None:
    if cfg.screenshot_dir:
        return cfg.screenshot_dir
    pics = pictures_dir()
    return pics / "VRChat" if pics else None


def _file_created_at(st: os.stat_result) -> float:
    return getattr(st, "st_birthtime", st.st_ctime)


def session_photos(directory: Path, since: float, until: float | None = None) -> list[Path]:
    """今回の利用中にできた画像だけを返す。

    作成日時と更新日時の両方が範囲内のもの (前からある写真を編集・コピーしたものは含めない)。
    """
    if not directory.is_dir():
        return []
    end = float("inf") if until is None else until
    found: list[tuple[float, Path]] = []
    for f in directory.rglob("*"):
        if f.suffix.lower() not in SCREENSHOT_EXTENSIONS:
            continue
        try:
            if not f.is_file():
                continue
            st = f.stat()
        except OSError:
            continue
        if all(since <= t <= end for t in (_file_created_at(st), st.st_mtime)):
            found.append((st.st_mtime, f))
    return [f for _, f in sorted(found)]


def _zip_entry_overhead(arcname: str) -> int:
    """ZIP_STORED の 1 エントリあたりのヘッダ容量 (ローカルヘッダ 30+L + 中央ディレクトリ 46+L)。"""
    return 76 + 2 * len(arcname.encode("utf-8"))


def _zip_date_time(mtime: float) -> tuple[int, int, int, int, int, int]:
    t = dt.datetime.fromtimestamp(mtime)
    if t.year < 1980:
        return (1980, 1, 1, 0, 0, 0)
    return (t.year, t.month, t.day, t.hour, t.minute, t.second)


def _unique_compressed_arcname(arcname: str, ext: str, used_arcnames_lower: set[str]) -> str:
    stem = arcname.rsplit(".", 1)[0]
    candidate = f"{stem}{ext}"
    if candidate.lower() not in used_arcnames_lower:
        return candidate
    candidate = f"{stem}_compressed{ext}"
    if candidate.lower() not in used_arcnames_lower:
        return candidate
    idx = 2
    while True:
        candidate = f"{stem}_compressed_{idx}{ext}"
        if candidate.lower() not in used_arcnames_lower:
            return candidate
        idx += 1


def _image_has_transparency(img) -> bool:
    if img.mode in ("RGBA", "LA"):
        return img.getchannel("A").getextrema()[0] < 255
    if img.mode == "P" and "transparency" in img.info:
        return img.convert("RGBA").getchannel("A").getextrema()[0] < 255
    return False


def _shrink_oversized_photo(
    path: Path,
    arcname: str,
    max_bytes: int,
    used_arcnames_lower: set[str],
) -> tuple[str, bytes, bool] | None:
    """1 枚だけで max_bytes を超える写真を、画質を優先しつつ 1 通に収まるサイズへ再圧縮する。

    透過がなければ JPEG、透過があれば WebP に変換する。まず元の解像度のまま品質を段階的に下げ、
    それでも収まらない場合のみ解像度を段階的に縮小する。
    戻り値は (新しい arcname, 圧縮済みバイト列, 解像度を縮小したか) または None。
    """
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return None

    try:
        with Image.open(path) as raw_img:
            img = ImageOps.exif_transpose(raw_img)
            try:
                if _image_has_transparency(img):
                    fmt, ext, target_mode = "WEBP", ".webp", "RGBA"
                else:
                    fmt, ext, target_mode = "JPEG", ".jpg", "RGB"
                new_arcname = _unique_compressed_arcname(arcname, ext, used_arcnames_lower)
                max_payload = max_bytes - _ZIP_EOCD_BYTES - _zip_entry_overhead(new_arcname)
                if max_payload <= 0:
                    return None
                work = img.convert(target_mode)
            finally:
                if img is not raw_img:
                    img.close()
    except Exception as exc:  # noqa: BLE001 - 壊れた画像や DecompressionBombError など
        log.warning("上限超過の写真を開けませんでした: %s: %s", path.name, exc)
        return None

    def encode(image, quality: int) -> bytes:
        buf = io.BytesIO()
        if fmt == "JPEG":
            image.save(buf, format="JPEG", quality=quality, optimize=True)
        else:
            image.save(buf, format="WEBP", quality=quality)
        return buf.getvalue()

    try:
        for quality in (92, 85, 75, 65):
            encoded = encode(work, quality)
            if len(encoded) <= max_payload:
                used_arcnames_lower.add(new_arcname.lower())
                return new_arcname, encoded, False
        width, height = work.size
        for scale in (0.75, 0.5, 0.35, 0.25, 0.15):
            new_w, new_h = max(1, int(width * scale)), max(1, int(height * scale))
            if (new_w, new_h) == (width, height) or max(new_w, new_h) < 32:
                continue
            resized = work.resize((new_w, new_h), Image.Resampling.LANCZOS)
            try:
                for quality in (80, 65):
                    encoded = encode(resized, quality)
                    if len(encoded) <= max_payload:
                        used_arcnames_lower.add(new_arcname.lower())
                        return new_arcname, encoded, True
            finally:
                resized.close()
    except Exception as exc:  # noqa: BLE001
        log.warning("上限超過の写真の再圧縮に失敗しました: %s: %s", path.name, exc)
        return None
    finally:
        work.close()
    return None


@dataclass
class _ScreenshotBatch:
    data: bytes
    paths: list[Path]
    recompressed_notes: list[str]


def _iter_screenshot_batches_from_files(
    directory: Path,
    files: list[Path],
    max_bytes: int,
    skipped_out: list[Path],
):
    """写真を 1 通 max_bytes 以内の zip に 1 バッチずつ逐次生成する。

    各ファイルを読み込んだ実サイズで判定するため TOCTOU で上限を超えることがなく、
    上限超過写真の再圧縮もバッチ単位で逐次行うためメモリ消費を抑える。
    """
    if not files:
        return
    used_arcnames_lower = {f.relative_to(directory).as_posix().lower() for f in files}
    buf = io.BytesIO()
    zf: zipfile.ZipFile | None = zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED)
    batch_paths: list[Path] = []
    batch_notes: list[str] = []
    current_zip_size = _ZIP_EOCD_BYTES

    def flush() -> _ScreenshotBatch:
        nonlocal buf, zf, batch_paths, batch_notes, current_zip_size
        assert zf is not None
        zf.close()
        zf = None
        zip_bytes = buf.getvalue()
        batch = _ScreenshotBatch(zip_bytes, batch_paths, batch_notes)
        buf = io.BytesIO()
        zf = zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED)
        batch_paths = []
        batch_notes = []
        current_zip_size = _ZIP_EOCD_BYTES
        return batch

    try:
        for f in files:
            arcname = f.relative_to(directory).as_posix()
            try:
                st = f.stat()
            except OSError:
                continue
            size, mtime = st.st_size, st.st_mtime
            item_arcname = arcname
            payload: bytes | None = None
            note: str | None = None

            if _ZIP_EOCD_BYTES + _zip_entry_overhead(arcname) + size <= max_bytes:
                try:
                    raw = f.read_bytes()
                except OSError as exc:
                    log.warning("スクリーンショットを読み込めませんでした: %s: %s", f, exc)
                    continue
                actual_size = len(raw)
                if _ZIP_EOCD_BYTES + _zip_entry_overhead(arcname) + actual_size <= max_bytes:
                    payload = raw
                else:
                    size = actual_size

            if payload is None:
                shrunk = _shrink_oversized_photo(f, arcname, max_bytes, used_arcnames_lower)
                if shrunk is None:
                    skipped_out.append(f)
                    log.warning(
                        "1 枚で上限を超え、圧縮しても収まらないため送信しません (PC に残します): %s (%d KB)",
                        f.name, size // 1024,
                    )
                    continue
                item_arcname, payload, downscaled = shrunk
                action_label = "解像度を縮小して再圧縮" if downscaled else "画質を調整して再圧縮"
                log.warning(
                    "1 枚で上限を超えたため%sします: %s -> %s (%d KB -> %d KB)",
                    action_label, f.name, Path(item_arcname).name, size // 1024, len(payload) // 1024,
                )
                note = (
                    f"{f.name} は 1 枚で上限を超えたため{action_label}して送信しました "
                    f"({size // 1024} KB -> {len(payload) // 1024} KB)"
                )

            entry_bytes = _zip_entry_overhead(item_arcname) + len(payload)
            if batch_paths and (
                current_zip_size + entry_bytes > max_bytes
                or len(batch_paths) >= _ZIP_MAX_ENTRIES_NO_ZIP64
            ):
                yield flush()

            zi = zipfile.ZipInfo(item_arcname, date_time=_zip_date_time(mtime))
            zi.compress_type = zipfile.ZIP_STORED
            assert zf is not None
            zf.writestr(zi, payload)
            batch_paths.append(f)
            if note:
                batch_notes.append(note)
            current_zip_size += entry_bytes

        if batch_paths:
            yield flush()
    finally:
        if zf is not None:
            zf.close()


def collect_screenshot_batches(
    directory: Path,
    since: float,
    until: float | None = None,
    max_bytes: int = SCREENSHOT_MAX_BYTES,
) -> tuple[list[tuple[bytes, int]], list[str]]:
    """今回の写真を 1 通 max_bytes 以内の zip のかたまりに分けて返す。([(zip, 枚数), ...], 警告)。"""
    files = session_photos(directory, since, until)
    skipped: list[Path] = []
    batches: list[tuple[bytes, int]] = []
    warnings: list[str] = []
    for batch in _iter_screenshot_batches_from_files(directory, files, max_bytes, skipped):
        batches.append((batch.data, len(batch.paths)))
        warnings.extend(batch.recompressed_notes)
    if skipped:
        warnings.append(
            f"1 枚で容量の上限を超え、圧縮しても収まらなかったため {len(skipped)} 枚は送信しませんでした (PC に残しています)"
        )
    return batches, warnings


def deliver_screenshots(
    agent: "HostAgent",
    client: "ServerClient",
    booking_id: int,
    max_bytes: int = SCREENSHOT_MAX_BYTES,
) -> None:
    """VRChat を閉じた後・削除する前に、写真を上限内のかたまりに分けてサーバーへ送る。

    送信に成功した写真だけを agent.delivered_photos に記録し、
    送信失敗・413 打ち切り・圧縮不能スキップの写真は端末から削除しない。
    """
    if agent.cfg.keep_screenshots:
        return
    directory = screenshot_dir(agent.cfg)
    if not directory:
        return
    window = agent.photo_window(same_session=True)
    if window is None:
        log.info("利用が始まった記録がないため、写真は送りません")
        return
    agent.delivered_photos = set()
    files = session_photos(directory, *window)
    if not files:
        log.info("送信するスクリーンショットはありません")
        return
    skipped: list[Path] = []
    if agent.cfg.dry_run:
        batch_count = 0
        photo_count = 0
        for batch in _iter_screenshot_batches_from_files(directory, files, max_bytes, skipped):
            batch_count += 1
            photo_count += len(batch.paths)
        if photo_count:
            log.info("[dry-run] スクリーンショット %d 枚を送信 (%d 回)", photo_count, batch_count)
        else:
            log.info("[dry-run] 送信するスクリーンショットはありません")
        if skipped:
            agent.warnings.append(
                f"1 枚で容量の上限を超え、圧縮しても収まらなかったため {len(skipped)} 枚は送信対象から外しました"
            )
        return

    sent_count = 0
    failed_count = 0
    attempted_any = False
    hit_server_limit = False
    server_append_supported: bool | None = None
    unsupported_append = False
    pending_recompress_notes: list[str] = []
    for index, batch in enumerate(
        _iter_screenshot_batches_from_files(directory, files, max_bytes, skipped),
        start=1,
    ):
        count = len(batch.paths)
        if not batch.data or not count:
            continue
        append = attempted_any
        # 2 回目を送る前に、1 回目の応答でサーバーが追記 (append) に対応しているか確かめる。
        # 古いサーバーは append=1 を無視して 1 回目を上書きするため、未対応なら 2 回目を送らず全写真を残す。
        if append and server_append_supported is False:
            unsupported_append = True
            agent.delivered_photos.clear()
            pending_recompress_notes.clear()
            sent_count = 0
            failed_count = max(0, len(files) - len(skipped))
            break
        attempted_any = True
        log.info(
            "スクリーンショット %d 回目 (%d 枚, %d KB) を借り手に送信します",
            index, count, len(batch.data) // 1024,
        )
        if client.upload_screenshots(booking_id, batch.data, count, append=append):
            batch_append_ok = bool(getattr(client, "last_upload_append_supported", False))
            if not append:
                server_append_supported = batch_append_ok
            elif not batch_append_ok:
                unsupported_append = True
                agent.delivered_photos.clear()
                pending_recompress_notes.clear()
                sent_count = 0
                failed_count = max(0, len(files) - len(skipped))
                break
            sent_count += count
            agent.delivered_photos.update(p.resolve() for p in batch.paths)
            pending_recompress_notes.extend(batch.recompressed_notes)
        else:
            if getattr(client, "last_upload_append_rejected", False):
                unsupported_append = True
                agent.delivered_photos.clear()
                pending_recompress_notes.clear()
                sent_count = 0
                failed_count = max(0, len(files) - len(skipped))
                break
            failed_count += count
            if getattr(client, "last_upload_too_large", False):
                hit_server_limit = True
                remaining_unprocessed = max(0, len(files) - sent_count - failed_count - len(skipped))
                failed_count += remaining_unprocessed
                break

    if not unsupported_append:
        agent.warnings.extend(pending_recompress_notes)
    if skipped:
        agent.warnings.append(
            f"1 枚で容量の上限を超え、圧縮しても収まらなかったため {len(skipped)} 枚は送信しませんでした (PC に残しています)"
        )
    if unsupported_append:
        msg = (
            f"サーバーが写真の分割送信に対応していないため、上書きを防ぐ目的で送信を止め、"
            f"スクリーンショット {failed_count} 枚をすべて PC に残しています"
        )
        log.error(msg)
        agent.warnings.append(msg)
    elif failed_count == 0 and sent_count > 0:
        log.info("スクリーンショット %d 枚を送信しました", sent_count)
    elif failed_count > 0:
        deliverable_total = sent_count + failed_count
        if hit_server_limit:
            if sent_count > 0:
                msg = (
                    f"サーバーの容量上限に達したため、スクリーンショット {deliverable_total} 枚のうち"
                    f"残り {failed_count} 枚を送信できませんでした ({sent_count} 枚は送信済み・未送信分は PC に残しています)"
                )
            else:
                msg = (
                    f"サーバーの容量上限を超えたため、スクリーンショット {failed_count} 枚を送信できませんでした "
                    "(PC に残しています)"
                )
        elif sent_count > 0:
            msg = (
                f"スクリーンショット {deliverable_total} 枚のうち {failed_count} 枚を送信できませんでした "
                f"({sent_count} 枚は送信済み・未送信分は PC に残しています)"
            )
        else:
            msg = f"スクリーンショット {failed_count} 枚を送信できませんでした (PC に残しています)"
        log.error(msg)
        agent.warnings.append(msg)
    elif not skipped:
        log.info("送信するスクリーンショットはありません")


# ---------------------------------------------------------------------------
# コンソールイベント (ウィンドウの×ボタン / ログオフ / シャットダウン)
# ---------------------------------------------------------------------------

CTRL_C_EVENT = 0
_console_handler_ref = None  # GC されないよう参照を保持
_current_agent: HostAgent | None = None  # サーバーモードではセッションごとに差し替わる


def set_current_agent(agent: HostAgent | None) -> None:
    global _current_agent
    _current_agent = agent


def install_console_handler() -> None:
    """Ctrl+C 以外の終了イベントでも、実行中のセッションの cleanup を走らせる。

    Ctrl+C は Python 標準の KeyboardInterrupt に任せる (False を返す)。
    ウィンドウを閉じた場合 Windows は約 5 秒で強制終了するため、
    間に合わなかった分は次回起動時の prepare_session で削除される。
    """
    global _console_handler_ref
    if sys.platform != "win32" or _console_handler_ref is not None:
        return
    from ctypes import wintypes

    handler_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

    def handler(event: int) -> bool:
        if event == CTRL_C_EVENT:
            return False
        log.warning("コンソール終了イベント (%d) を検知しました", event)
        agent = _current_agent
        if agent is not None:
            agent.request_stop(f"console_event_{event}")
            agent.cleanup_session()
        return True

    _console_handler_ref = handler_type(handler)
    if not ctypes.windll.kernel32.SetConsoleCtrlHandler(_console_handler_ref, True):
        log.warning("コンソールイベントハンドラを登録できませんでした")


# ---------------------------------------------------------------------------
# セッション実行 (CLI モードとサーバーモードで共通)
# ---------------------------------------------------------------------------


def run_session(agent: HostAgent, on_started=None) -> bool:
    """1 セッションを最後まで実行する。Ctrl+C で中断された場合は True を返す。

    どの段階で失敗しても、必ず cleanup_session まで行う。
    """
    interrupted = False
    set_current_agent(agent)
    try:
        agent.prepare_session()
        if agent.stop_event.is_set() or agent.emergency:
            return interrupted
        agent.start_session()
        if agent.stop_event.is_set() or agent.emergency:
            return interrupted
        if on_started:
            on_started()
        agent.wait_for_session()
    except KeyboardInterrupt:
        interrupted = True
        agent.end_reason = "keyboard_interrupt"
        log.info("Ctrl+C を検知しました")
    except AgentError as exc:
        agent.end_reason = "start_failed"
        agent.errors.append(str(exc))
        log.error("%s", exc)
        if not agent.problem:
            agent._report_problem(f"貸し出しを始められませんでした（{exc}）"[:200])
    except Exception as exc:  # noqa: BLE001 - 想定外でも必ず cleanup する
        agent.end_reason = "unexpected_error"
        agent.errors.append(repr(exc))
        log.exception("想定外のエラー")
    finally:
        try:
            agent.cleanup_session()
        except KeyboardInterrupt:
            # 終了処理中の 2 回目の Ctrl+C でも、もう一度だけやり直す
            interrupted = True
            log.warning("終了処理中です。もう一度終了処理を実行します")
            agent.cleanup_session()
        set_current_agent(None)
    return interrupted


# ---------------------------------------------------------------------------
# サーバーモード: 予約サイトの指示でセッションを行う
# ---------------------------------------------------------------------------


class AuthError(Exception):
    pass


@dataclass
class AgentStatus:
    """GUI に見せる今の状態。待機スレッドが更新し、GUI が定期的に読む。"""

    # stopped / idle (予約待ち) / unreachable (サーバーに届かない) / session (利用中) /
    # cleaning (後片付け中) / auth_error (トークンが無効)
    state: str = "stopped"
    booking_id: int | None = None
    session_ends_at: dt.datetime | None = None
    # 利用の長さ (秒)。画面の残り時間のバーに使う
    session_total_seconds: float = 0.0
    last_poll_at: dt.datetime | None = None
    # 次の予約 (この PC のローカル時刻)。画面に「あと何分で開始」と Meta ユーザー名を出す
    next_booking_id: int | None = None
    next_starts_at: dt.datetime | None = None
    next_ends_at: dt.datetime | None = None
    next_meta_username: str = ""
    next_vd_ready: bool = False
    upcoming_meta_usernames: list[str] = field(default_factory=list)
    # ok / pending (運営の承認待ち) / paused (運営が受付を止めている)
    host_state: str = "ok"
    # 新しい予約に気づいた回数。GUI はこれが増えたらウィンドウを前に出し、通知を出す
    new_bookings: int = 0
    seen_booking_ids: set = field(default_factory=set)
    # 非常停止 (Ctrl+Alt+Shift+F12) が押された。GUI の覆い (CoverWindow) を即座に消すのに使う
    emergency: bool = False
    on_emergency_ui: Callable[[], None] | None = None
    # 利用中の注意 (Tailscale 未接続など)。GUI のホーム画面・覆いの幕・通知に出す
    session_warning: str = ""

    def set_emergency(self, value: bool) -> None:
        self.emergency = bool(value)
        cb = self.on_emergency_ui
        if self.emergency and cb is not None:
            try:
                cb()
            except Exception:  # noqa: BLE001
                pass


STATUS = AgentStatus()


def open_streamer_window(streamer_path: Path) -> str | None:
    """Virtual Desktop Streamer の設定画面を開く (設定ファイルやレジストリには一切触らない)。

    起動済みであれば Streamer のウィンドウを前に出し、未起動なら起動する。
    問題があれば画面に出せるやさしい日本語の理由を返し、成功すれば None。
    """
    if not streamer_path.is_file():
        return "Virtual Desktop Streamer が見つかりません。先にこの PC に入れてください"
    try:
        subprocess.Popen([str(streamer_path)], cwd=str(streamer_path.parent))
    except OSError as exc:
        return f"Streamer を開けませんでした: {exc}"
    return None


def server_time_to_local(value: str) -> dt.datetime:
    """サーバーの日時 (ISO 8601, UTC) を、この PC のローカル時刻 (タイムゾーンなし) にする。"""
    parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone().replace(tzinfo=None)


def local_to_server_time(value: dt.datetime) -> str:
    """ローカル時刻 (タイムゾーンなし) を、サーバーに送る ISO 8601 (UTC) にする。"""
    return value.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def update_next_booking(info: dict | None) -> None:
    """ポーリングの結果から、次の予約の表示と Meta ユーザー名・準備状態を更新する。"""
    if not info:
        STATUS.next_booking_id = STATUS.next_starts_at = STATUS.next_ends_at = None
        STATUS.next_meta_username = ""
        STATUS.next_vd_ready = False
        STATUS.upcoming_meta_usernames = []
        return
    try:
        booking_id = int(info["booking_id"])
        starts_at = server_time_to_local(str(info["starts_at"]))
        ends_at = server_time_to_local(str(info["ends_at"]))
    except (KeyError, TypeError, ValueError):
        return
    meta = str(info.get("borrower_meta_username") or "").strip()
    vd_ready = bool(info.get("vd_ready", False))
    raw_upcoming = info.get("upcoming_meta_usernames")
    if isinstance(raw_upcoming, list):
        upcoming_metas = [str(item).strip() for item in raw_upcoming if str(item).strip()]
    else:
        upcoming_metas = [meta] if meta else []
    STATUS.next_booking_id, STATUS.next_starts_at, STATUS.next_ends_at = booking_id, starts_at, ends_at
    STATUS.next_meta_username = meta
    STATUS.next_vd_ready = vd_ready
    STATUS.upcoming_meta_usernames = upcoming_metas
    if booking_id not in STATUS.seen_booking_ids:
        STATUS.seen_booking_ids.add(booking_id)
        meta_note = f" (Meta: {meta})" if meta else ""
        log.info("予約が入っています: #%s %s〜%s%s", booking_id, f"{starts_at:%m/%d %H:%M}", f"{ends_at:%H:%M}", meta_note)
        STATUS.new_bookings += 1


CONNECTION_CODE_PREFIX = "geaspec1:"


def parse_connection_code(text: str) -> tuple[str, str]:
    """管理画面の「接続コード」から (予約サイトの URL, トークン) を取り出す。"""
    code = "".join(text.split())  # 貼り付けで入った改行・空白を取る
    if not code.lower().startswith(CONNECTION_CODE_PREFIX):
        raise ValueError("接続コードは geaspec1: で始まる文字列です。届いたコードをそのまま貼り付けてください")
    raw = code[len(CONNECTION_CODE_PREFIX):]
    try:
        data = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        server, token = str(data["server"]).rstrip("/"), str(data["token"])
    except (ValueError, KeyError, TypeError):
        raise ValueError("接続コードが途中で切れているようです。もう一度、全部コピーして貼り付けてください") from None
    if not server.startswith(("http://", "https://")) or not token.startswith("pcvr_"):
        raise ValueError("接続コードの中身が正しくありません。運営に新しいコードを発行してもらってください")
    return server, token


class ServerClient:
    """予約サイトの Agent API を呼ぶ (標準ライブラリのみ)。

    貸し手 PC はホームルーターの内側にあり外から接続できないため、
    Agent の側から定期的に問い合わせる (ポーリング) 方式にしている。
    """

    def __init__(self, base_url: str, token: str, timeout: float = 15.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.last_upload_too_large = False
        self.last_upload_append_supported = False
        self.last_upload_append_rejected = False
        self.last_finished_permanent_error: int | None = None

    def _request(
        self, method: str, path: str, body: dict | None = None,
        raw: bytes | None = None, content_type: str = "application/json", timeout: float | None = None,
        error_body: bool = False, return_413: bool = False, return_4xx: bool = False,
    ) -> dict | None:
        data = raw if raw is not None else (
            json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        )
        req = urllib.request.Request(
            self.base_url + path,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": content_type,
                "User-Agent": f"{AGENT_NAME}/{AGENT_VERSION}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise AuthError("Agent トークンが無効です。管理画面で発行したトークンを確認してください") from exc
            log.error("サーバーがエラーを返しました: %s %s -> %s", method, path, exc.code)
            if error_body:
                try:
                    detail = json.loads(exc.read())
                except (OSError, ValueError):
                    detail = {}
                if isinstance(detail, dict):
                    return {"error": str(detail.get("error") or detail.get("detail") or f"エラー {exc.code}")}
            if exc.code == 413 and return_413:
                return {"too_large": True}
            if return_4xx and 400 <= exc.code < 500 and exc.code not in (408, 429):
                return {"permanent_error": exc.code}
        except (urllib.error.URLError, OSError, ValueError) as exc:
            log.warning("サーバーに接続できません: %s", exc)
        return None

    def poll(self) -> dict | None:
        return self._request("GET", "/api/agent/poll")

    def ai_next(self, model: str) -> dict | None:
        """Geaspec AI の試作: 答える質問を1つ受け取る ({"job": None} なら待ち)。"""
        return self._request("GET", "/api/agent/ai/next?model=" + urllib.parse.quote(model))

    def ai_result(self, job_id: int, answer: str = "", error: str = "") -> None:
        self._request("POST", f"/api/agent/ai/{job_id}/result", {"answer": answer, "error": error})

    def login(self, email: str, password: str, pc_name: str, machine_id: str) -> dict | None:
        """貸し手のメールアドレスとパスワードで、この PC を予約サイトに登録する。

        成功すると {"token", "host", "pending"}、失敗すると {"error": 理由}、届かなければ None。
        """
        body = {"email": email, "password": password, "pc_name": pc_name, "machine_id": machine_id}
        return self._request("POST", "/api/agent/login", body, error_body=True)

    def send_specs(self, specs: dict) -> None:
        """この PC の性能を予約サイトに送る (借りる人が空き枠の一覧で見られる)。"""
        self._request("POST", "/api/agent/specs", specs)

    def hello(self) -> dict | None:
        """接続テスト。届けば {"host": PC の名前} が返る。"""
        return self._request("GET", "/api/agent/hello")

    def get_schedule(self, start: dt.datetime, days: int) -> dict | None:
        query = urllib.parse.urlencode({"start": local_to_server_time(start), "days": days})
        return self._request("GET", f"/api/agent/schedule?{query}")

    def put_schedule(self, start: dt.datetime, days: int, price_yen: int, starts: Iterable[dt.datetime]) -> dict | None:
        """受付する時間を保存する。失敗したら {"error": 理由} か None (届かない) を返す。"""
        body = {
            "start": local_to_server_time(start), "days": days, "price_yen": price_yen,
            "starts": [local_to_server_time(t) for t in sorted(starts)],
        }
        return self._request("PUT", "/api/agent/schedule", body, error_body=True)

    def booking_status(self, booking_id: int) -> str | None:
        resp = self.booking_info(booking_id)
        return resp.get("status") if resp else None

    def booking_info(self, booking_id: int) -> dict | None:
        """予約の状態と、借り手が「VRChat を起動」を押した時刻 (launch_request)。"""
        return self._request("GET", f"/api/agent/bookings/{booking_id}")

    def started(self, booking_id: int) -> bool:
        delay = 1.0
        for attempt in range(3):
            if self._request("POST", f"/api/agent/bookings/{booking_id}/started", {}) is not None:
                return True
            if attempt < 2:
                time.sleep(delay)
                delay *= 2
        log.warning("開始報告を送れませんでした: booking=%s", booking_id)
        return False

    def report_problem(self, booking_id: int, message: str) -> None:
        """起動の問題を予約サイトに知らせる (空文字は「直った」)。予約ページと管理画面に出る。"""
        self._request("POST", f"/api/agent/bookings/{booking_id}/problem", {"message": message})

    def mark_vd_ready(self, booking_id: int, ready: bool = True) -> dict | None:
        """Virtual Desktop Streamer に借り手の Meta ユーザー名を貼り終わったこと (準備済み) をサーバーへ返す。"""
        return self._request(
            "POST",
            f"/api/agent/bookings/{booking_id}/vd-ready",
            {"ready": bool(ready)},
            error_body=True,
        )

    def upload_screenshots(self, booking_id: int, data: bytes, count: int, append: bool = False) -> bool:
        self.last_upload_too_large = False
        self.last_upload_append_supported = False
        self.last_upload_append_rejected = False
        query = f"count={count}&append=1" if append else f"count={count}"
        delay = 2.0
        for attempt in range(3):
            resp = self._request(
                "POST", f"/api/agent/bookings/{booking_id}/screenshots?{query}",
                raw=data, content_type="application/zip", timeout=300,
                return_413=True,
            )
            if resp is not None:
                # 大きすぎる (413) ときは、送り直しても同じなのでやめる
                if resp.get("too_large"):
                    self.last_upload_too_large = True
                    return False
                self.last_upload_append_supported = bool(resp.get("append_supported"))
                if append and not self.last_upload_append_supported:
                    self.last_upload_append_rejected = True
                    log.error("サーバーが写真の分割追記 (append) に対応していません: booking=%s", booking_id)
                    return False
                return True
            if attempt < 2:
                time.sleep(delay)
                delay *= 2
        return False

    def finished(self, booking_id: int, report: dict, attempts: int = 4) -> bool:
        self.last_finished_permanent_error = None
        delay = 2.0
        for attempt in range(max(1, attempts)):
            resp = self._request(
                "POST",
                f"/api/agent/bookings/{booking_id}/finished",
                report,
                return_4xx=True,
            )
            if resp is not None:
                if resp.get("permanent_error"):
                    code = int(resp["permanent_error"])
                    self.last_finished_permanent_error = code
                    log.warning("終了報告は再送しても回復しないエラー (%s) のため打ち切ります: booking=%s", code, booking_id)
                    return False
                return True
            if attempt < attempts - 1:
                time.sleep(delay)
                delay *= 2
        log.error("終了報告を送れませんでした: booking=%s", booking_id)
        return False


def _watch_cancellation(agent: HostAgent, client: ServerClient, booking_id: int, done: threading.Event,
                        interval: float = 10.0) -> None:
    """セッション中に運営がキャンセルしたら止める。借り手が予約ページで「VRChat を起動」を押したら起動させる。"""
    last_request = ""
    while not done.wait(interval):
        try:
            info = client.booking_info(booking_id)
        except AuthError:
            return
        if info is None:
            continue
        request = info.get("launch_request") or ""
        if request and request != last_request:
            last_request = request
            agent.launch_requested.set()
        status = info.get("status")
        if status is not None and status not in ("active", "confirmed"):
            log.warning("サーバー側で予約が '%s' になったため終了します", status)
            agent.request_stop("server_cancelled")
            return


def run_server_job(job: dict, cfg: AgentConfig, client: ServerClient, home: Path,
                   watch_interval: float = 10.0) -> bool:
    """サーバーの指示 1 件を処理する。Ctrl+C で中断された場合は True。"""
    action = job.get("action")
    booking_id = int(job.get("booking_id", 0))

    if action == "cleanup":
        log.info("予約 #%s の後片付けを行います", booking_id)
        STATUS.state, STATUS.booking_id = "cleaning", booking_id
        agent = HostAgent(replace(cfg, duration_min=None, wipe_targets=list(cfg.wipe_targets)), home)
        agent.session_id = f"booking-{booking_id}"
        agent.end_reason = "server_cleanup"
        agent.before_wipe = lambda: deliver_screenshots(agent, client, booking_id)
        try:
            agent.cleanup_session()
        finally:
            STATUS.state, STATUS.booking_id = "idle", None  # 報告の前に幕を消す
        send_or_queue_finished(client, home, booking_id, agent.build_report())
        return False

    if action != "start":
        return False

    remaining = int(job.get("remaining_seconds", 0))
    if remaining <= 0:
        return run_server_job({"action": "cleanup", "booking_id": booking_id}, cfg, client, home)

    log.info(
        "予約 #%s を%s開始します (残り %d 分)",
        booking_id, "再" if job.get("resume") else "", remaining // 60,
    )
    session_cfg = replace(
        cfg,
        duration_min=remaining / 60,
        borrower_meta_username=job.get("borrower_meta_username") or None,
        vd_ready=bool(job.get("vd_ready", False)),
        wipe_targets=list(cfg.wipe_targets),
    )
    agent = HostAgent(session_cfg, home)
    agent.session_id = f"booking-{booking_id}"
    agent.before_wipe = lambda: deliver_screenshots(agent, client, booking_id)
    agent.on_problem = lambda message: client.report_problem(booking_id, message)
    if not agent.check_vpn():
        agent.end_reason = "vpn_down"
        agent.errors.append("VPN が無効なため開始できませんでした")
        agent.cleanup_session()
        send_or_queue_finished(client, home, booking_id, agent.build_report())
        return False

    STATUS.set_emergency(False)
    STATUS.state, STATUS.booking_id = "session", booking_id
    STATUS.session_ends_at = dt.datetime.now() + dt.timedelta(seconds=remaining)
    STATUS.session_total_seconds = float(remaining)
    STATUS.session_warning = ""
    done = threading.Event()
    watcher = threading.Thread(
        target=_watch_cancellation, args=(agent, client, booking_id, done, watch_interval), daemon=True
    )
    watcher.start()
    try:
        interrupted = run_session(agent, on_started=lambda: client.started(booking_id))
    finally:
        done.set()
        # 片づけが終わったらすぐ幕を消す (予約サイトへの報告は通信が悪いと時間がかかるので、その前に)
        STATUS.state, STATUS.booking_id, STATUS.session_ends_at = "idle", None, None
        STATUS.session_warning = ""
    send_or_queue_finished(client, home, booking_id, agent.build_report())
    if agent.emergency:
        # 非常停止のあとは、同じ予約をすぐ始め直さないよう、受付をやめる (貸し手アプリで始め直す)
        log.warning("非常停止したので、予約の受付をやめます")
        return True
    return interrupted


GPU_CLASS_KEY = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"


def detect_specs() -> dict:
    """この PC の性能 (グラフィックボード・CPU・メモリ)。借りる人が予約前に見られるよう、予約サイトに送る。

    管理者の権限がなくても読めるレジストリと psutil だけを使う。読めないものは空にする。
    """
    specs: dict = {"ram_gb": round(psutil.virtual_memory().total / 1024 ** 3)}
    if sys.platform != "win32":
        return specs
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
            specs["cpu"] = " ".join(str(winreg.QueryValueEx(key, "ProcessorNameString")[0]).split())
    except OSError:
        pass
    gpus: list[tuple[int, str]] = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, GPU_CLASS_KEY) as cls:
            for i in range(32):
                try:
                    name = winreg.EnumKey(cls, i)
                except OSError:
                    break
                if not name.isdigit():
                    continue
                try:
                    with winreg.OpenKey(cls, name) as key:
                        desc = str(winreg.QueryValueEx(key, "DriverDesc")[0]).strip()
                        try:
                            vram = int(winreg.QueryValueEx(key, "HardwareInformation.qwMemorySize")[0])
                        except (OSError, TypeError, ValueError):
                            vram = 0
                except OSError:
                    continue
                if desc and "Microsoft" not in desc and "Virtual" not in desc:
                    gpus.append((vram, desc))
    except OSError:
        pass
    if gpus:
        vram, desc = max(gpus)  # いちばん VRAM の多いもの (内蔵 GPU より、ゲーム用のボード)
        specs["gpu"] = desc
        if vram:
            specs["vram_gb"] = round(vram / 1024 ** 3)
    return specs


# --- Geaspec AI の試作: この PC の Ollama で、サイトに届いた質問に答える -------------
OLLAMA_URL = "http://127.0.0.1:11434"


def ollama_model(preferred: str = "") -> str | None:
    """Ollama が動いていれば使うモデル名を返す (設定がなければ最初に入っているもの)。動いていなければ None。"""
    try:
        with urllib.request.urlopen(OLLAMA_URL + "/api/tags", timeout=3) as resp:
            models = [m.get("name", "") for m in json.loads(resp.read()).get("models", [])]
    except (urllib.error.URLError, OSError, ValueError):
        return None
    models = [m for m in models if m]
    if not models:
        return None
    return preferred if preferred in models else models[0]


def ollama_chat(model: str, messages: list[dict], timeout: float = 240) -> str:
    body = json.dumps({"model": model, "messages": messages, "stream": False}).encode("utf-8")
    req = urllib.request.Request(OLLAMA_URL + "/api/chat", data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return str(json.loads(resp.read()).get("message", {}).get("content", "")).strip()


def ai_worker(client: "ServerClient", stop: threading.Event, preferred_model: str = "",
              interval: float = 3.0) -> None:
    """Ollama が動いているあいだ、サイトに質問がないか数秒ごとに確かめて答える。"""
    announced = False
    while not stop.is_set():
        model = ollama_model(preferred_model)
        if model is None:  # Ollama が止まっている。この PC の中を確かめるだけなので、短い間隔で見直す
            if announced:
                log.info("AI (Ollama) が止まったので、質問の受け付けを休みます")
            announced = False
            stop.wait(5)
            continue
        if STATUS.state in ("session", "cleaning"):
            # VR の貸し出し中・後片付け中は、GPU を VR に回すため AI の質問は受けない
            stop.wait(5)
            continue
        if not announced:
            log.info("AI の質問を受け付けます (モデル: %s)", model)
            announced = True
        try:
            reply = client.ai_next(model)
        except AuthError:
            return
        job = (reply or {}).get("job")
        if not job:
            stop.wait(interval)
            continue
        try:
            answer = ollama_chat(model, job.get("messages") or [])
            if answer:
                client.ai_result(int(job["id"]), answer=answer)
            else:  # 空の答えは失敗として返す (借りる人には「もう一度送って」と出る)
                client.ai_result(int(job["id"]), error="empty answer")
        except Exception as exc:  # noqa: BLE001 - AI が失敗しても貸し出しは続ける
            log.warning("AI の質問に答えられませんでした: %s", exc)
            client.ai_result(int(job["id"]), error=str(exc)[:200])


def recover_lockdown(
    home: Path,
    *,
    explorer_lock: ExplorerLock | None = None,
    toast_guard: ToastGuard | None = None,
    dry_run: bool = False,
) -> list[str]:
    """前回の貸し出し中に Agent が落ちた・電源断したあとでも、PC のデスクトップ環境を必ず戻す。

    Agent 起動時 (GUI / serve)・Windows サインイン時 (RunOnce)・親プロセス監視ガードから呼ぶ。
    プロセス間ロックで同時回復の競合を防ぎ、全部戻し終えてから RunOnce を消す。
    """
    problems: list[str] = []
    if dry_run:
        problems += set_task_manager_locked(False, dry_run)
        return problems
    with recovery_mutex(home):
        problems += set_task_manager_locked(False, dry_run)
        lock = explorer_lock or ExplorerLock(home)
        had_explorer_lock = lock.is_locked()
        if had_explorer_lock:
            log.warning("前回の貸し出しの explorer 停止記録が残っていたため、デスクトップ環境を回復します")
            problems += lock.restore(clear_runonce=False)
        t_guard = toast_guard or ToastGuard(home)
        had_toast_backup = t_guard.backup.exists()
        problems += t_guard.restore()
        if sys.platform == "win32":
            problems += SteamVRLock(home).restore()
            problems += AudioGuard(home).restore()
        # すべての復元が成功したあとにだけ RunOnce と見張り役を消す (途中で失敗したら次回また回復できる)
        if not problems and (had_explorer_lock or had_toast_backup):
            lock.finalize_recovery()
    return problems


def serve(cfg: AgentConfig, client: ServerClient, home: Path, poll_interval: float,
          stop: threading.Event | None = None) -> int:
    stop = stop or threading.Event()
    log.info("予約の受付を始めました: %s (%.0f 秒ごとに確認)", client.base_url, poll_interval)
    # 前回が途中で止まっていても、タスクマネージャー・explorer.exe 等を止めたままにしない
    for problem in recover_lockdown(home, dry_run=cfg.dry_run):
        log.warning("起動時の回復で問題: %s", problem)
    purge_expired_unsent_photos(home, dry_run=cfg.dry_run)
    install_console_handler()
    specs_sent = False
    if cfg.ai_share:
        threading.Thread(target=ai_worker, args=(client, stop, cfg.ai_model),
                         name="ai-worker", daemon=True).start()
    try:
        while not stop.is_set():
            purge_expired_unsent_photos(home, dry_run=cfg.dry_run)
            job = client.poll()
            STATUS.last_poll_at = dt.datetime.now()
            STATUS.state = "unreachable" if job is None else "idle"
            if job is not None and not specs_sent:
                # サイトに届いてから 1 回だけ送る (届かないうちに送ると、再送を待つぶん最初の確認が遅れる)
                specs_sent = True
                try:
                    client.send_specs(detect_specs())
                except Exception:  # noqa: BLE001 - 性能が送れなくても貸し出しは続ける
                    log.warning("PC の性能を送れませんでした", exc_info=True)
            if job is not None and job.get("action") == "none":
                update_next_booking(job.get("next"))
                STATUS.host_state = str(job.get("host_state") or "ok")
            elif job and job.get("action") == "start":
                update_next_booking(None)
            if job and job.get("action") in ("start", "cleanup"):
                if run_server_job(job, cfg, client, home):
                    log.info("Ctrl+C または非常停止により、サーバーモードを終了します")
                    return 0
                continue  # 終わったらすぐ次を確認する
            # 次の貸し出し確認 (poll) を遅らせないよう、待機中にのみ保留中の終了報告を送り直す
            if job is not None:
                flush_pending_finished(client, home)
            stop.wait(poll_interval)
    except AuthError as exc:
        log.error("%s", exc)
        STATUS.state = "auth_error"
        return 2
    except KeyboardInterrupt:
        log.info("サーバーモードを終了します")
    finally:
        if STATUS.state != "auth_error":
            STATUS.state = "stopped"
    return 0


# ---------------------------------------------------------------------------
# 設定ファイル (インストーラーや初回起動時の質問で作る)
# ---------------------------------------------------------------------------

CONFIG_KEYS = {
    "server": str,
    "token": str,
    "vpn_interface": str,
    "streamer": str,
    "streamer_path": str,
    "vrchat_target": str,
    "report_dir": str,
    "keep_screenshots": bool,
    "poll_interval": (int, float),
    # 貸し出し専用ユーザーとして同意済みの Windows ユーザー名
    "lending_user": str,
    # 「このユーザーは貸し出し専用」スイッチ (既定オフ。オン時のみブラウザ遮断を登録)
    "dedicated_lending_user": bool,
    # この PC を見分ける ID (ログインし直しても同じ PC として扱うため)
    "machine_id": str,
    # 貸し出し専用として確かめた Steam のアカウント名 (ふだんのアカウントで貸さないため)
    "lending_steam_account": str,
    # この PC の AI (Ollama) を Geaspec AI に貸すか、使うモデル名
    "ai_share": bool,
    "ai_model": str,
    # 貸し出しの前に起動しておくもの (例: 内蔵 GPU の PC の ALVR Dashboard)。パスの一覧
    "launch_first": list,
    # 先に起動したものが立ち上がってから SteamVR に進むまで待つ秒数
    "launch_first_wait_sec": (int, float),
    # VRChat に Steam でログインしたと見なすログの行 (正規表現の一覧)。空・なしなら既定の候補
    "steam_login_block": bool,
    "steam_login_patterns": list,
    # Steam でのログインが続いたら、この回数で VRChat を起動し直すのをやめて知らせる
    "steam_login_retry_max": int,
    # VRChat のショップで購入しようとしたと見なすログの行 (正規表現の一覧)。空・なしなら既定の候補
    "shop_block": bool,
    "shop_patterns": list,
    # 貸し出し中に explorer.exe (タスクバー・スタートメニュー) を止めるか (既定: True)
    "lock_explorer": bool,
    # 貸し出し中にブラウザの起動を止めるか (既定: True)
    "block_browser": bool,
}


def computer_name() -> str:
    """Windows の「PC の名前」。予約サイトの管理画面で、どの PC か見分けるのに使う。"""
    import platform

    return os.environ.get("COMPUTERNAME") or platform.node()


def builtin_server() -> str:
    """アプリに組み込まれた予約サイトのアドレス (ビルド時に server_url.txt を同梱する)。"""
    try:
        return (Path(__file__).resolve().parent / "server_url.txt").read_text(encoding="utf-8-sig").strip().rstrip("/")
    except OSError:
        return ""


def default_config_path() -> Path:
    return agent_home() / "config.json"


def load_config_file(path: Path) -> dict:
    """設定ファイルを読む。壊れていても落とさず、空として扱う。"""
    try:
        # インストーラーやメモ帳が付ける BOM を許容する
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        print(f"設定ファイルを読めません ({path}): {exc}", file=sys.stderr)
        return {}
    if not isinstance(data, dict):
        return {}
    config = {
        k: v for k, v in data.items()
        if k in CONFIG_KEYS and isinstance(v, CONFIG_KEYS[k]) and v != ""
    }
    if config.get("vrchat_target") in OLD_VRCHAT_TARGETS:
        config["vrchat_target"] = DEFAULT_VRCHAT_TARGET
    if "launch_first" in config:
        paths = []
        for p in config["launch_first"]:
            if not isinstance(p, str) or not clean_launch_path(p):
                continue
            error = launch_path_error(p, check_exists=False)
            if error:
                print(f"設定ファイルの launch_first を使いません ({error}): {p}", file=sys.stderr)
                continue
            paths.append(clean_launch_path(p))
        if paths:
            config["launch_first"] = paths
        else:
            config.pop("launch_first")
    server = str(config.get("server", "")).rstrip("/")
    if server in MOVED_SERVERS:
        config["server"] = MOVED_SERVERS[server]
    return config


def save_config_file(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def run_setup_wizard(path: Path, input_fn=input) -> bool:
    """初回起動時に、予約サイトの URL とトークンを対話で聞いて保存する。"""
    current = load_config_file(path)
    print("=" * 60)
    print(f" Geaspec Agent {AGENT_VERSION} の初期設定")
    print(" 管理画面で PC を追加したときに表示された情報を入力してください。")
    print("=" * 60)

    def ask(label: str, default: str | None, check) -> str | None:
        hint = f" [{default}]" if default else ""
        while True:
            try:
                value = input_fn(f"{label}{hint}: ").strip() or (default or "")
            except EOFError:
                return None
            error = check(value)
            if not error:
                return value
            print(f"  → {error}")

    server = ask(
        "予約サイトの URL (例: https://geaspec.example.com)",
        current.get("server"),
        lambda v: None if v.startswith(("https://", "http://")) else "http:// か https:// で始まる URL を入力してください",
    )
    if server is None:
        return False
    token = ask(
        "Agent トークン (pcvr_ で始まる文字列)",
        current.get("token"),
        lambda v: None if v.startswith("pcvr_") and len(v) > 10 else "pcvr_ で始まるトークンを貼り付けてください",
    )
    if token is None:
        return False
    vpn = ask(
        "VPN のインターフェース名 (使っていなければ - )",
        current.get("vpn_interface", "-"),
        lambda v: None,
    )
    if vpn is None:
        return False

    data = {**current, "server": server.rstrip("/"), "token": token}
    if vpn and vpn != "-":
        data["vpn_interface"] = vpn
    else:
        data.pop("vpn_interface", None)
    save_config_file(path, data)
    print(f"保存しました: {path}")
    return True


def current_windows_user() -> str:
    return os.environ.get("USERNAME") or getpass.getuser()


def is_confirmed_lending_user(config: dict, user: str | None = None) -> bool:
    confirmed = config.get("lending_user", "")
    return bool(confirmed) and confirmed.lower() == (user or current_windows_user()).lower()


def lending_user_summary(targets: list[Path]) -> str:
    """貸し出し専用ユーザーとして登録する前に見せる説明 (削除するもの・しないもの)。"""
    synced = [t for t in targets if cloud_sync_root_of(t)]
    lines = ["予約が終わるたびに、次のデータを削除します（元に戻せません）:"]
    lines += [f"  - {t}" for t in targets if t not in synced]
    lines.append(f"  - レジストリ HKCU\\{VRCHAT_REGISTRY_KEY}（VRChat のログイン状態と設定）")
    if synced:
        lines.append("")
        lines.append("クラウド同期フォルダの中にあるため、削除しないもの（借り手のデータが残るので要確認）:")
        lines += [f"  - {t}" for t in synced]
        lines.append("")
        lines.append("⚠ 写真フォルダが OneDrive などのクラウド同期フォルダの中にあります。普段使いのユーザーではありませんか？")
    lines.append("")
    lines.append("普段使いのユーザーではなく、貸し出し専用に作ったユーザーで使ってください。")
    return "\n".join(lines)


def register_lending_user(path: Path) -> str:
    user = current_windows_user()
    data = load_config_file(path)
    data["lending_user"] = user
    save_config_file(path, data)
    return user


def confirm_lending_user(path: Path, targets: list[Path], input_fn=input) -> bool:
    """このユーザーを貸し出し専用として登録してよいか、削除対象を見せて確認する。

    普段使いのユーザーに入れてしまい、自分の VRChat データやクラウドの写真を
    消してしまう事故を防ぐため、同意がない限り削除は行わない。
    """
    user = current_windows_user()
    print("=" * 60)
    print(f" Windows ユーザー「{user}」を貸し出し専用として登録します")
    print("=" * 60)
    print(lending_user_summary(targets))
    try:
        answer = input_fn("このユーザーは貸し出し専用で、上のデータを毎回削除してよい場合は yes と入力: ").strip()
    except EOFError:
        return False
    if answer.lower() != "yes":
        print("登録を中止しました。データは削除していません。")
        return False
    register_lending_user(path)
    print(f"「{user}」を貸し出し専用ユーザーとして登録しました。")
    return True


def ensure_lending_user(args: argparse.Namespace, cfg: AgentConfig) -> bool:
    """削除を伴う操作の前に、貸し出し専用ユーザーとして同意済みか確かめる。"""
    if cfg.dry_run:
        return True
    if is_confirmed_lending_user(load_config_file(args.config_path)):
        return True
    if _interactive():
        return confirm_lending_user(args.config_path, cfg.wipe_targets)
    log.error(
        "このユーザー (%s) は貸し出し専用として登録されていないため、削除を行いません。"
        "スタートメニューの「接続設定の変更」から登録してください",
        current_windows_user(),
    )
    return False


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def setup_logging(home: Path, dry_run: bool) -> None:
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    log.setLevel(logging.INFO)
    log.handlers.clear()
    if sys.stdout is not None:  # pythonw (GUI) では標準出力がない
        console = logging.StreamHandler(sys.stdout)
        console.setFormatter(fmt)
        log.addHandler(console)
    if dry_run:
        return
    try:
        home.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            home / "agent.log", maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
        )
        file_handler.setFormatter(fmt)
        log.addHandler(file_handler)
    except OSError as exc:
        log.warning("ログファイルを開けません: %s", exc)


def positive_float(value: str) -> float:
    number = float(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("0 より大きい値を指定してください")
    return number


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """引数を解釈する。優先順位: コマンドライン > 環境変数 > 設定ファイル > 既定値"""
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--config", type=Path)
    known, _ = pre.parse_known_args(argv)
    config_path = known.config or default_config_path()
    file = load_config_file(config_path)

    def env_or_file(env: str, key: str, fallback=None):
        return os.environ.get(env) or file.get(key) or fallback

    parser = argparse.ArgumentParser(description="Geaspec 貸し手PC用 Host Agent")
    parser.add_argument("--version", action="version", version=f"{AGENT_NAME} {AGENT_VERSION}")
    parser.add_argument("--config", type=Path, help="設定ファイル (既定: %%LocalAppData%%\\GeaspecAgent\\config.json)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--duration", type=positive_float, help="セッション時間 (分)")
    mode.add_argument("--cleanup-only", action="store_true", help="プロセス終了と痕跡削除だけを行う")
    mode.add_argument("--server", help="予約サイトの URL。指定するとサーバーの指示でセッションを行う")
    mode.add_argument("--setup", action="store_true", help="予約サイトの URL とトークンを設定し直す")
    mode.add_argument("--recover-lockdown", action="store_true",
                      help="異常終了後に残った explorer.exe 停止・タスクマネージャー制限などを回復する")
    mode.add_argument("--watch-parent", type=int, metavar="PID", help=argparse.SUPPRESS)
    parser.add_argument("--watch-session", default="", help=argparse.SUPPRESS)
    parser.add_argument("--home", type=Path, help=argparse.SUPPRESS)
    parser.add_argument(
        "--token",
        default=env_or_file("PCVR_AGENT_TOKEN", "token"),
        help="管理画面で発行した Agent トークン [env: PCVR_AGENT_TOKEN]",
    )
    parser.add_argument(
        "--poll-interval", type=positive_float, default=float(file.get("poll_interval", 15.0)),
        help="サーバーへの問い合わせ間隔 (秒)",
    )
    parser.add_argument(
        "--streamer",
        choices=sorted(STREAMERS),
        default=env_or_file("PCVR_STREAMER", "streamer", "vd"),
        help="ストリーミングソフト (vd=Virtual Desktop, alvr=ALVR) [env: PCVR_STREAMER]",
    )
    parser.add_argument(
        "--streamer-path",
        type=Path,
        default=Path(file["streamer_path"]) if "streamer_path" in file else None,
        help="ストリーマーの実行ファイル [env: VD_STREAMER_PATH / ALVR_PATH]",
    )
    parser.add_argument(
        "--vrchat-target",
        default=env_or_file("VRCHAT_TARGET", "vrchat_target", DEFAULT_VRCHAT_TARGET),
        help="VRChat の起動先 (steam:// URL または VRChat.exe のパス) [env: VRCHAT_TARGET]",
    )
    parser.add_argument(
        "--vpn-interface",
        default=env_or_file("PCVR_VPN_INTERFACE", "vpn_interface"),
        help="必須とする VPN のネットワークインターフェース名 (例: Tailscale) [env: PCVR_VPN_INTERFACE]",
    )
    parser.add_argument(
        "--registry-baseline",
        type=Path,
        help="削除後に読み込む VRChat 既定設定の .reg ファイル (ログイン情報を含めないこと)",
    )
    parser.add_argument(
        "--keep-screenshots", action="store_true", default=bool(file.get("keep_screenshots", False)),
        help="Pictures\\VRChat を削除しない",
    )
    parser.add_argument(
        "--report-dir",
        type=Path,
        default=env_or_file("PCVR_REPORT_DIR", "report_dir"),
        help="セッションレポートのコピー先 (クラウド同期フォルダ等) [env: PCVR_REPORT_DIR]",
    )
    parser.add_argument("--launch-delay", type=float, default=2.0, help="ストリーマー起動から VRChat 起動までの秒数")
    parser.add_argument(
        "--launch-first", action="append", default=None, metavar="PATH",
        help="SteamVR より先に起動するもの (例: ALVR Dashboard.exe)。複数指定できる。既定は設定ファイルの launch_first",
    )
    parser.add_argument(
        "--launch-first-wait", type=float, default=float(file.get("launch_first_wait_sec", 15.0)),
        help="先に起動したものが立ち上がってから SteamVR に進むまで待つ秒数",
    )
    parser.add_argument("--kill-timeout", type=float, default=10.0, help="プロセス終了の待機秒数")
    parser.add_argument("--dry-run", action="store_true", help="実際には終了・削除・起動しない")
    parser.add_argument("--pause", action="store_true", help="終了前に Enter キーを待つ (ショートカット用)")
    args = parser.parse_args(argv)
    args.config_path = config_path
    if args.launch_first is None:
        args.launch_first = list(file.get("launch_first", []))
    args.steam_login_block = bool(file.get("steam_login_block", True))
    args.steam_login_patterns = [str(p) for p in file.get("steam_login_patterns", []) if str(p).strip()]
    args.steam_login_retry_max = max(1, int(file.get("steam_login_retry_max", 3)))
    args.shop_block = bool(file.get("shop_block", True))
    args.shop_patterns = [str(p) for p in file.get("shop_patterns", []) if str(p).strip()]
    args.lock_explorer = bool(file.get("lock_explorer", True))
    args.block_browser = bool(file.get("block_browser", True))

    # 何も指定されなければ、設定ファイルの予約サイトに接続する (ダブルクリック起動)
    if not (args.duration or args.cleanup_only or args.server or args.setup
            or args.recover_lockdown or args.watch_parent):
        args.server = env_or_file("PCVR_SERVER", "server")
    args.needs_setup = args.setup or not (
        args.duration or args.cleanup_only or args.server or args.recover_lockdown or args.watch_parent
    )
    if args.server and not args.token and not args.needs_setup:
        parser.error("--server には --token (または環境変数 PCVR_AGENT_TOKEN・設定ファイル) が必要です")
    return args


def config_from_args(args: argparse.Namespace) -> AgentConfig:
    streamer = STREAMERS[args.streamer]
    streamer_path = args.streamer_path or Path(os.environ.get(streamer["env"], streamer["path"]))
    return AgentConfig(
        duration_min=args.duration,
        vrchat_target=args.vrchat_target,
        streamer=args.streamer,
        streamer_path=streamer_path,
        launch_delay_sec=args.launch_delay,
        launch_first=list(getattr(args, "launch_first", None) or []),
        launch_first_wait_sec=getattr(args, "launch_first_wait", 15.0),
        steam_login_block=bool(getattr(args, "steam_login_block", True)),
        steam_login_patterns=list(getattr(args, "steam_login_patterns", None) or []),
        steam_login_retry_max=getattr(args, "steam_login_retry_max", 3),
        shop_block=bool(getattr(args, "shop_block", True)),
        shop_patterns=list(getattr(args, "shop_patterns", None) or []),
        lock_explorer=bool(getattr(args, "lock_explorer", True)),
        block_browser=bool(getattr(args, "block_browser", True)),
        kill_timeout_sec=args.kill_timeout,
        vpn_interface=args.vpn_interface,
        registry_baseline=args.registry_baseline,
        keep_screenshots=args.keep_screenshots,
        report_dir=Path(args.report_dir) if args.report_dir else None,
        dry_run=args.dry_run,
    )


def _interactive() -> bool:
    return bool(sys.stdin and sys.stdin.isatty())


def main(argv: list[str] | None = None) -> int:
    """終了コード: 0=正常, 1=クリーンアップにエラーあり, 2=開始前に中止"""
    if sys.platform == "win32":
        try:
            ctypes.windll.kernel32.SetConsoleTitleW(f"Geaspec Agent {AGENT_VERSION}")
        except Exception:  # noqa: BLE001 - タイトルは飾りなので失敗しても続ける
            pass
    # 出力先が日本語を表せない文字コードでも、ログのせいで落ちないようにする
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    args = parse_args(argv)
    try:
        if args.recover_lockdown:
            home = args.home or agent_home()
            setup_logging(home, args.dry_run)
            problems = recover_lockdown(home, dry_run=args.dry_run)
            for problem in problems:
                log.error("%s", problem)
            return 1 if problems else 0
        if args.watch_parent:
            home = args.home or agent_home()
            setup_logging(home, dry_run=False)
            problems = run_parent_watcher(
                args.watch_parent,
                home,
                session_token=args.watch_session,
                recover_fn=recover_lockdown,
            )
            return 1 if problems else 0
        if args.needs_setup:
            if not _interactive():
                print("予約サイトの URL とトークンが未設定です。--setup で設定してください", file=sys.stderr)
                return 2
            if not run_setup_wizard(args.config_path):
                return 2
            if args.setup:
                config = load_config_file(args.config_path)
                if not is_confirmed_lending_user(config):
                    confirm_lending_user(args.config_path, default_wipe_targets(bool(config.get("keep_screenshots"))))
                return 0
            # 保存した設定で読み込み直して、そのまま待機を始める
            args = parse_args([a for a in (argv or []) if a != "--setup"])
            if args.needs_setup:
                return 2
        return _run(args)
    finally:
        if args.pause and _interactive():
            try:
                input("\nEnter キーで閉じます")
            except EOFError:
                pass


def _run(args: argparse.Namespace) -> int:
    cfg = config_from_args(args)
    home = agent_home()
    setup_logging(home, cfg.dry_run)
    log.info("%s %s", AGENT_NAME, AGENT_VERSION)

    if sys.platform != "win32" and not cfg.dry_run:
        log.error("このスクリプトは Windows 専用です (動作確認は --dry-run で可能)")
        return 2

    if not cfg.wipe_targets:
        cfg.wipe_targets = default_wipe_targets(cfg.keep_screenshots)
    for target in cfg.wipe_targets:
        log.info("削除対象: %s", target)

    if not ensure_lending_user(args, cfg):
        return 2

    if args.server:
        file_cfg = load_config_file(args.config or default_config_path())
        cfg.ai_share, cfg.ai_model = bool(file_cfg.get("ai_share", False)), str(file_cfg.get("ai_model", ""))
        return serve(cfg, ServerClient(args.server, args.token), home, args.poll_interval)

    agent = HostAgent(cfg, home)
    if args.cleanup_only:
        agent.end_reason = "cleanup_only"
        agent.cleanup_session()
        return 1 if agent.errors else 0

    if not agent.check_vpn():
        return 2

    install_console_handler()
    run_session(agent)
    return 1 if agent.errors else 0


if __name__ == "__main__":
    sys.exit(main())
