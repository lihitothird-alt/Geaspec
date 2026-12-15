"""Geaspec Agent の画面 (GUI)。

貸し手 PC で起動しておくと、予約サイトに定期的に問い合わせ、予約の時間になったら
自動でセッションを行う。処理そのものは host_agent.py にあり、ここは画面と操作だけ。

    pythonw geaspec_gui.py
"""

from __future__ import annotations

import datetime as dt
import logging
import logging.handlers
import os
import queue
import sys
import threading
import time
import uuid
from pathlib import Path

import dedicated_user as du
import host_agent as h
import lending_lockdown as ll
import tray

POLL_INTERVAL_DEFAULT = 15.0

STATE_LABELS = {
    "stopped": ("停止中", "warn"),
    "idle": ("待機中", "ok"),
    "unreachable": ("予約サイトに接続できません", "bad"),
    "session": ("利用中", "busy"),
    "cleaning": ("後片付け中", "warn"),
    "auth_error": ("ログインし直してください", "bad"),
}


def until_text(seconds: float) -> str:
    """残り時間を「1時間23分」のような短い文章にする。"""
    minutes = int(seconds + 59) // 60  # 切り上げ: 「あと 0 分」と出さない
    if minutes >= 24 * 60:
        return f"{minutes // (24 * 60)}日{minutes % (24 * 60) // 60}時間"
    if minutes >= 60:
        return f"{minutes // 60}時間{minutes % 60}分"
    return f"{max(minutes, 1)}分"


WEEKDAYS = "月火水木金土日"


def day_label(value: dt.datetime) -> str:
    return f"{value:%m/%d}（{WEEKDAYS[value.weekday()]}）"


STANDARD_USER_INTRO = (
    "貸し出しには、ふだん使っているユーザーとは別の「標準ユーザー」を使います。",
    "いま使っているユーザーを標準に変えるだけでは、あなたのファイルが借りる人に見えてしまいます。",
)
STANDARD_USER_STEPS = (
    "設定 → アカウント → 他のユーザー で、新しいユーザーを作る\n"
    "（メールを聞かれたら「このユーザーのサインイン情報がありません」→「Microsoft アカウントを持たないユーザーを追加する」）",
    "そのユーザーの種類を「標準ユーザー」にする（「アカウントの種類の変更」）",
    "そのユーザーでサインインして、Geaspec の Web サイト（貸し出しのページ）から Geaspec Agent を入れる",
    "ふだんのユーザー側に Geaspec Agent が入っている場合は、二重起動を防ぐため普段のユーザー側からアンインストールし、切り替え時はサインアウトして使う",
)


STEAM_ACCOUNT_INTRO = (
    "借りた人は、VR の中で Steam の画面を開けてしまうことがあります（アプリがメニューを止めますが、念のため）。",
    "ふだん使っている Steam アカウントのままでは貸さないでください。",
)
STEAM_ACCOUNT_STEPS = (
    "Steam で、貸し出し専用の新しいアカウントを作る（無料）。クレジットカードやウォレットのお金は入れない",
    "そのアカウントで VRChat だけを入れる（ほかのゲームやフレンドは入れない）",
    "Steam ファミリーで、ふだんのアカウントを「大人」、貸し出し専用のアカウントを「子ども」にして、"
    "ストア・コミュニティ・チャットを止め、ライブラリは VRChat だけにする",
    "VRChat のプロパティで「ゲーム中に Steam オーバーレイを有効にする」をオフにする",
    "この PC の Steam に、貸し出し専用のアカウントでログインする",
)

STEAM_OVERLAY_LABEL = "VRChat の Steam オーバーレイを止めている"
STEAM_OVERLAY_GUIDE_IMAGE = Path(__file__).resolve().parent / "guides" / "vrchat_steam_overlay.png"
STEAM_OVERLAY_STEPS = (
    "Steam の「ライブラリ」で VRChat を右クリック",
    "「プロパティ」を開く",
    "「一般」の一番上にある「ゲーム中に Steam オーバーレイを有効にする」のスイッチをオフにする",
)
STEAM_OVERLAY_RESTART_NOTE = (
    "オフにしたのに「!」が消えないときは、Steam を一度終了して立ち上げ直してください。"
)
STEAM_OVERLAY_CHECKLIST_NOTE = (
    "オフにしたのに変わらないときは Steam を一度終了して立ち上げ直す"
)

VD_TOUCH_INPUT_LABEL = "Virtual Desktop の「Use touch input」をオフにしている"
VD_TOUCH_GUIDE_IMAGE = Path(__file__).resolve().parent / "guides" / "vd_use_touch_input.png"
VD_TOUCH_STEPS = (
    "Virtual Desktop Streamer を開く",
    "上の「OPTIONS」タブを開く",
    "「Use touch input」のチェックを外す（オフにする）",
)
VD_TOUCH_NOTE = (
    "同じ画面の下にある「Videos」→「Change location...」で空のフォルダを選ぶと、"
    "Quest の VIDEOS タブに PC の動画が出なくなります（個人ファイルは動きません）。"
)

VD_VIDEOS_PATH_LABEL = "Virtual Desktop の Videos フォルダが別ユーザーを指していない"

DEDICATED_USER_SWITCH_LABEL = "このユーザーは貸し出し専用"
DEFAULT_APPS_LABEL = "HTTP / HTTPS の既定アプリを「Geaspec (ブラウザは使えません)」にしている"
DEFAULT_APPS_GUIDE_IMAGE = Path(__file__).resolve().parent / "guides" / "04-default-apps-http.png"
DEFAULT_APPS_STEPS = (
    "下の「Windows の既定のアプリを開く」を押す（設定 → アプリ → 既定のアプリ が開きます）",
    "赤い枠の欄に「HTTP」と入力して、「Geaspec (ブラウザは使えません)」を選ぶ",
    "同じ欄に「HTTPS」と入力して、「Geaspec (ブラウザは使えません)」を選ぶ",
)
DEFAULT_APPS_NOTE = (
    "Windows 11 の保護機能により、アプリから自動で既定アプリは変えられません。"
    "最初の 1 回だけ手動で選んでください（普段のユーザーには影響しません）。"
)

DUPLICATE_AGENT_LABEL = "ほかの Windows ユーザーで同じ Geaspec Agent が動いています"


def windows_ac_sleep_timeout_seconds() -> int | None:
    """Windows の電源接続（AC）時のスリープまでの秒数を返す（0 はスリープしない）。取得できなければ None。"""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        def _guid(text: str) -> _GUID:
            u = uuid.UUID(text)
            return _GUID(u.fields[0], u.fields[1], u.fields[2], (ctypes.c_ubyte * 8)(*u.bytes[8:]))

        powrprof = ctypes.windll.powrprof
        scheme_ptr = ctypes.POINTER(_GUID)()
        if powrprof.PowerGetActiveScheme(None, ctypes.byref(scheme_ptr)) != 0 or not scheme_ptr:
            return None
        try:
            sub_sleep = _guid("238c9fa8-0aad-41ed-83f4-97be242c8f20")
            standby = _guid("29f6c1db-86da-48c5-9fdb-f2b67b1f44da")
            value = wintypes.DWORD()
            rc = powrprof.PowerReadACValueIndex(
                None, scheme_ptr, ctypes.byref(sub_sleep), ctypes.byref(standby), ctypes.byref(value)
            )
            return int(value.value) if rc == 0 else None
        finally:
            ctypes.windll.kernel32.LocalFree(scheme_ptr)
    except Exception:  # noqa: BLE001 - 環境差で失敗しても画面は止めない
        return None


def format_sleep_timeout(seconds: int) -> str:
    """スリープまでの秒数を「15分」「1時間」のように読みやすくする。"""
    minutes = max(1, (int(seconds) + 59) // 60)
    if minutes >= 60:
        hours, rem = divmod(minutes, 60)
        return f"{hours}時間{rem}分" if rem else f"{hours}時間"
    return f"{minutes}分"


def quit_confirmation_message(
    running: bool,
    in_session: bool,
    next_starts_at: dt.datetime | None = None,
    next_ends_at: dt.datetime | None = None,
) -> str | None:
    """アプリを終了するときの確認文。確認が不要なら None。"""
    if in_session:
        return "利用中です。終了すると今のセッションを終了し、PC のデータを削除します。\n終了しますか？"
    if not running:
        return None
    if next_starts_at is not None:
        end = f"{next_ends_at:%H:%M}" if next_ends_at else ""
        return (
            f"次の貸し出し（{day_label(next_starts_at)} {next_starts_at:%H:%M}〜{end}）が予定されています。\n"
            "Geaspec Agent を終了すると貸し出しが始まりません。\n本当に終了しますか？"
        )
    return "Agent を終了すると、予約を受け付けなくなります。\n終了しますか？"


def _file_stat_sig(path: Path | None) -> tuple[str, int, int] | None:
    """ファイルの更新時刻とサイズ (キャッシュ判定用)。読めなければ None。"""
    if path is None:
        return None
    try:
        st = path.stat()
        return (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def nbsp(text: str) -> str:
    """Tk は空白のところで行を折り返すので、日本語の文の中の「Steam で」などで切れないよう、空白を詰める。"""
    return text.replace(" ", "\u00a0")


def open_uri(uri: str) -> None:
    """steam:// などを、その PC で開く。"""
    if sys.platform == "win32":
        os.startfile(uri)  # noqa: S606 - Steam のページなどを開くだけ
    else:
        import webbrowser

        webbrowser.open(uri)


def place_center(win, over=None) -> None:
    """ウィンドウを画面の真ん中に出す。over があり、その上に収まるなら over の真ん中に重ねる。"""
    win.update_idletasks()
    min_w, min_h = win.minsize()
    w = max(win.winfo_reqwidth(), min_w, win.winfo_width() if win.winfo_ismapped() else 0)
    hgt = max(win.winfo_reqheight(), min_h, win.winfo_height() if win.winfo_ismapped() else 0)
    if over is not None and over.winfo_viewable() and over.winfo_width() >= w and over.winfo_height() >= hgt:
        x = over.winfo_rootx() + (over.winfo_width() - w) // 2
        y = over.winfo_rooty() + (over.winfo_height() - hgt) // 2
    else:
        x = (win.winfo_screenwidth() - w) // 2
        y = (win.winfo_screenheight() - hgt) // 2 - 20  # 下のタスクバーのぶん少し上げる
    win.geometry(f"+{max(0, x)}+{max(0, y)}")


def open_user_settings(root) -> None:
    """標準ユーザーの作り方をアプリと同じ見た目の小さな画面で見せ、Windows の「他のユーザー」の設定を開ける。"""
    import tkinter as tk
    from tkinter import ttk

    family = pick_font_family(root)
    top = tk.Toplevel(root)
    top.title("貸し出し用のユーザーを作る")
    top.configure(bg=COLORS["bg"])
    top.transient(root)
    top.resizable(False, False)
    body = tk.Frame(top, bg=COLORS["bg"])
    body.pack(fill="both", expand=True, padx=24, pady=20)
    tk.Label(body, text="貸し出し用のユーザーを作る", font=(family, 14, "bold"), fg=COLORS["ink"],
             bg=COLORS["bg"], anchor="w").pack(fill="x")
    for i, line in enumerate(STANDARD_USER_INTRO):
        tk.Label(body, text=nbsp(line), font=(family, 10, "bold" if i else "normal"),
                 fg=COLORS["bad"] if i else COLORS["muted"], bg=COLORS["bg"], anchor="w", justify="left",
                 wraplength=460).pack(fill="x", pady=(8 if i == 0 else 4, 0))
    steps = tk.Frame(body, bg=COLORS["card"], highlightbackground=COLORS["line"], highlightthickness=1)
    steps.pack(fill="x", pady=(14, 0))
    for n, line in enumerate(STANDARD_USER_STEPS, 1):
        row = tk.Frame(steps, bg=COLORS["card"])
        row.pack(fill="x", padx=14, pady=(10 if n == 1 else 4, 10 if n == len(STANDARD_USER_STEPS) else 0))
        tk.Label(row, text=str(n), width=2, font=(family, 10, "bold"), fg=COLORS["on_mint"], bg=COLORS["mint"]).pack(
            side="left", anchor="n")
        tk.Label(row, text=nbsp(line), font=(family, 10), fg=COLORS["ink"], bg=COLORS["card"], anchor="w", justify="left",
                 wraplength=400).pack(side="left", padx=(10, 0), fill="x")
    buttons = tk.Frame(body, bg=COLORS["bg"])
    buttons.pack(fill="x", pady=(16, 0))

    def go() -> None:
        top.destroy()
        if sys.platform == "win32":
            os.startfile("ms-settings:otherusers")  # noqa: S606 - Windows の設定画面を開くだけ

    ttk.Button(buttons, text="Windows の設定を開く", style="Primary.TButton", command=go).pack(side="left")
    ttk.Button(buttons, text="閉じる", command=top.destroy).pack(side="left", padx=10)
    place_center(top, over=root)
    top.grab_set()


def open_steam_account(root, controller, on_done=None) -> None:
    """貸し出し専用の Steam アカウントの作り方を見せ、いまログインしているアカウントを貸し出し専用として記録する。"""
    import tkinter as tk
    from tkinter import ttk

    family = pick_font_family(root)
    account = h.steam_logged_in_account(h.steam_root())
    top = tk.Toplevel(root)
    top.title("貸し出し専用の Steam アカウント")
    top.configure(bg=COLORS["bg"])
    top.transient(root)
    top.resizable(False, False)
    body = tk.Frame(top, bg=COLORS["bg"])
    body.pack(fill="both", expand=True, padx=24, pady=20)
    tk.Label(body, text="貸し出し専用の Steam アカウント", font=(family, 14, "bold"), fg=COLORS["ink"],
             bg=COLORS["bg"], anchor="w").pack(fill="x")
    for i, line in enumerate(STEAM_ACCOUNT_INTRO):
        tk.Label(body, text=nbsp(line), font=(family, 10, "bold" if i else "normal"),
                 fg=COLORS["bad"] if i else COLORS["muted"], bg=COLORS["bg"], anchor="w", justify="left",
                 wraplength=460).pack(fill="x", pady=(8 if i == 0 else 4, 0))
    steps = tk.Frame(body, bg=COLORS["card"], highlightbackground=COLORS["line"], highlightthickness=1)
    steps.pack(fill="x", pady=(14, 0))
    for n, line in enumerate(STEAM_ACCOUNT_STEPS, 1):
        row = tk.Frame(steps, bg=COLORS["card"])
        row.pack(fill="x", padx=14, pady=(10 if n == 1 else 4, 10 if n == len(STEAM_ACCOUNT_STEPS) else 0))
        tk.Label(row, text=str(n), width=2, font=(family, 10, "bold"), fg=COLORS["on_mint"], bg=COLORS["mint"]).pack(
            side="left", anchor="n")
        tk.Label(row, text=nbsp(line), font=(family, 10), fg=COLORS["ink"], bg=COLORS["card"], anchor="w", justify="left",
                 wraplength=400).pack(side="left", padx=(10, 0), fill="x")
    now = f"いま Steam にログインしているアカウント: {account}" if account else "Steam にログインしていません"
    tk.Label(body, text=now, font=(family, 10, "bold"), fg=COLORS["ink"], bg=COLORS["bg"], anchor="w").pack(
        fill="x", pady=(14, 0))
    buttons = tk.Frame(body, bg=COLORS["bg"])
    buttons.pack(fill="x", pady=(12, 0))

    def confirm() -> None:
        controller.confirm_steam_account(account)
        top.destroy()
        if on_done:
            on_done()

    ok = ttk.Button(buttons, text="このアカウントは貸し出し専用です", style="Primary.TButton", command=confirm)
    ok.pack(side="left")
    if not account:
        ok.state(["disabled"])
    ttk.Button(buttons, text="閉じる", command=top.destroy).pack(side="left", padx=10)
    place_center(top, over=root)
    top.grab_set()


def _load_guide_photo(path: Path, max_width: int = 560):
    """案内用の PNG 画像を読み込み、tk 用の画像オブジェクトを返す。読めなければ None。"""
    if not path.is_file():
        return None
    try:
        from PIL import Image, ImageTk

        with Image.open(path) as img:
            if img.width > max_width:
                height = max(1, round(img.height * max_width / img.width))
                img = img.resize((max_width, height), Image.LANCZOS)
            else:
                img = img.copy()
        return ImageTk.PhotoImage(img)
    except Exception:  # noqa: BLE001 - PIL や画像読み込みの失敗時は文章だけで開く
        try:
            import tkinter as tk

            return tk.PhotoImage(file=str(path))
        except Exception:  # noqa: BLE001
            return None


def open_steam_overlay_guide(root, on_recheck=None):
    """VRChat の Steam オーバーレイをオフにする場所を、画像と 3 ステップの小さな窓で案内する。"""
    import tkinter as tk
    from tkinter import ttk

    family = pick_font_family(root)
    top = tk.Toplevel(root)
    top.title("VRChat の Steam オーバーレイをオフにする")
    top.configure(bg=COLORS["bg"])
    top.transient(root)
    top.resizable(False, False)
    body = tk.Frame(top, bg=COLORS["bg"])
    body.pack(fill="both", expand=True, padx=22, pady=18)
    tk.Label(
        body,
        text="VRChat の Steam オーバーレイをオフにする",
        font=(family, 13, "bold"),
        fg=COLORS["ink"],
        bg=COLORS["bg"],
        anchor="w",
    ).pack(fill="x")
    tk.Label(
        body,
        text=nbsp("VRChat の購入画面が開かないようにするため、赤い枠のスイッチをオフにします。"),
        font=(family, 10),
        fg=COLORS["muted"],
        bg=COLORS["bg"],
        anchor="w",
        justify="left",
        wraplength=560,
    ).pack(fill="x", pady=(4, 10))

    photo = _load_guide_photo(STEAM_OVERLAY_GUIDE_IMAGE, max_width=560)
    if photo is not None:
        top._guide_photo = photo  # type: ignore[attr-defined]  # GC 防止
        img_box = tk.Frame(body, bg=COLORS["line"], padx=1, pady=1)
        img_box.pack(fill="x", pady=(0, 12))
        tk.Label(img_box, image=photo, bg="#1b222a", bd=0).pack()

    steps = tk.Frame(body, bg=COLORS["card"], highlightbackground=COLORS["line"], highlightthickness=1)
    steps.pack(fill="x")
    for n, line in enumerate(STEAM_OVERLAY_STEPS, 1):
        row = tk.Frame(steps, bg=COLORS["card"])
        row.pack(fill="x", padx=14, pady=(10 if n == 1 else 5, 10 if n == len(STEAM_OVERLAY_STEPS) else 0))
        tk.Label(
            row, text=str(n), width=2, font=(family, 10, "bold"), fg=COLORS["on_mint"], bg=COLORS["mint"]
        ).pack(side="left", anchor="n")
        tk.Label(
            row, text=nbsp(line), font=(family, 10), fg=COLORS["ink"], bg=COLORS["card"],
            anchor="w", justify="left", wraplength=490,
        ).pack(side="left", padx=(10, 0), fill="x")

    note = tk.Frame(body, bg=COLORS["warn_bg"], highlightbackground=COLORS["warn"], highlightthickness=1)
    note.pack(fill="x", pady=(10, 0))
    tk.Label(
        note,
        text=nbsp(f"※ {STEAM_OVERLAY_RESTART_NOTE}"),
        font=(family, 9),
        fg=COLORS["ink"],
        bg=COLORS["warn_bg"],
        anchor="w",
        justify="left",
        wraplength=536,
    ).pack(fill="x", padx=12, pady=8)

    buttons = tk.Frame(body, bg=COLORS["bg"])
    buttons.pack(fill="x", pady=(14, 0))
    if on_recheck is not None:
        status_var = tk.StringVar(value="")

        def recheck() -> None:
            on_recheck()
            status_var.set("確かめ直しました")

        ttk.Button(buttons, text="もう一度確かめる", style="Primary.TButton", command=recheck).pack(side="left")
        ttk.Button(buttons, text="閉じる", command=top.destroy).pack(side="left", padx=10)
        tk.Label(buttons, textvariable=status_var, font=(family, 9), fg=COLORS["ok"], bg=COLORS["bg"]).pack(
            side="left", padx=(4, 0)
        )
    else:
        ttk.Button(buttons, text="閉じる", style="Primary.TButton", command=top.destroy).pack(side="left")
    place_center(top, over=root)
    top.grab_set()
    return top


def open_vd_touch_guide(root, on_recheck=None, on_open_streamer=None):
    """Virtual Desktop Streamer の「Use touch input」をオフにする場所を、画像と 3 ステップで案内する。"""
    import tkinter as tk
    from tkinter import ttk

    family = pick_font_family(root)
    top = tk.Toplevel(root)
    top.title("Virtual Desktop の「Use touch input」をオフにする")
    top.configure(bg=COLORS["bg"])
    top.transient(root)
    top.resizable(False, False)
    body = tk.Frame(top, bg=COLORS["bg"])
    body.pack(fill="both", expand=True, padx=22, pady=18)
    tk.Label(
        body,
        text="Virtual Desktop の「Use touch input」をオフにする",
        font=(family, 13, "bold"),
        fg=COLORS["ink"],
        bg=COLORS["bg"],
        anchor="w",
    ).pack(fill="x")
    tk.Label(
        body,
        text=nbsp("借り手のスワイプ操作が Windows のタッチ入力として通り抜けるのを防ぐため、チェックを外します。"),
        font=(family, 10),
        fg=COLORS["muted"],
        bg=COLORS["bg"],
        anchor="w",
        justify="left",
        wraplength=560,
    ).pack(fill="x", pady=(4, 10))

    photo = _load_guide_photo(VD_TOUCH_GUIDE_IMAGE, max_width=560)
    if photo is not None:
        top._guide_photo = photo  # type: ignore[attr-defined]  # GC 防止
        img_box = tk.Frame(body, bg=COLORS["line"], padx=1, pady=1)
        img_box.pack(fill="x", pady=(0, 12))
        tk.Label(img_box, image=photo, bg="#181a1e", bd=0).pack()

    steps = tk.Frame(body, bg=COLORS["card"], highlightbackground=COLORS["line"], highlightthickness=1)
    steps.pack(fill="x")
    for n, line in enumerate(VD_TOUCH_STEPS, 1):
        row = tk.Frame(steps, bg=COLORS["card"])
        row.pack(fill="x", padx=14, pady=(10 if n == 1 else 5, 10 if n == len(VD_TOUCH_STEPS) else 0))
        tk.Label(
            row, text=str(n), width=2, font=(family, 10, "bold"), fg=COLORS["on_mint"], bg=COLORS["mint"]
        ).pack(side="left", anchor="n")
        tk.Label(
            row, text=nbsp(line), font=(family, 10), fg=COLORS["ink"], bg=COLORS["card"],
            anchor="w", justify="left", wraplength=490,
        ).pack(side="left", padx=(10, 0), fill="x")

    note = tk.Frame(body, bg=COLORS["warn_bg"], highlightbackground=COLORS["warn"], highlightthickness=1)
    note.pack(fill="x", pady=(10, 0))
    tk.Label(
        note,
        text=nbsp(f"※ {VD_TOUCH_NOTE}"),
        font=(family, 9),
        fg=COLORS["ink"],
        bg=COLORS["warn_bg"],
        anchor="w",
        justify="left",
        wraplength=536,
    ).pack(fill="x", padx=12, pady=8)

    buttons = tk.Frame(body, bg=COLORS["bg"])
    buttons.pack(fill="x", pady=(14, 0))
    if on_open_streamer is not None:
        ttk.Button(buttons, text="Streamer を開く", style="Card.TButton", command=on_open_streamer).pack(
            side="left", padx=(0, 8)
        )
    if on_recheck is not None:
        status_var = tk.StringVar(value="")

        def recheck() -> None:
            on_recheck()
            status_var.set("確かめ直しました")

        ttk.Button(buttons, text="もう一度確かめる", style="Primary.TButton", command=recheck).pack(side="left")
        ttk.Button(buttons, text="閉じる", command=top.destroy).pack(side="left", padx=10)
        tk.Label(buttons, textvariable=status_var, font=(family, 9), fg=COLORS["ok"], bg=COLORS["bg"]).pack(
            side="left", padx=(4, 0)
        )
    else:
        ttk.Button(buttons, text="閉じる", style="Primary.TButton", command=top.destroy).pack(side="left")
    place_center(top, over=root)
    top.grab_set()
    return top


def open_default_apps_guide(root, on_recheck=None):
    """Windows の「既定のアプリ」で HTTP / HTTPS に Geaspec (ブラウザは使えません) を選ぶ手順を画像付きで案内する。"""
    import tkinter as tk
    from tkinter import ttk

    family = pick_font_family(root)
    top = tk.Toplevel(root)
    top.title("既定のアプリで HTTP / HTTPS を変更する")
    top.configure(bg=COLORS["bg"])
    top.transient(root)
    top.resizable(False, False)
    body = tk.Frame(top, bg=COLORS["bg"])
    body.pack(fill="both", expand=True, padx=22, pady=18)
    tk.Label(
        body,
        text="既定のアプリで HTTP / HTTPS を変更する（1 回だけ）",
        font=(family, 13, "bold"),
        fg=COLORS["ink"],
        bg=COLORS["bg"],
        anchor="w",
    ).pack(fill="x")
    tk.Label(
        body,
        text=nbsp(
            "VRChat などのリンクから本物のブラウザが開かないように、"
            "HTTP と HTTPS の既定アプリに「Geaspec (ブラウザは使えません)」を選びます。"
        ),
        font=(family, 10),
        fg=COLORS["muted"],
        bg=COLORS["bg"],
        anchor="w",
        justify="left",
        wraplength=560,
    ).pack(fill="x", pady=(4, 10))

    photo = _load_guide_photo(DEFAULT_APPS_GUIDE_IMAGE, max_width=560)
    if photo is not None:
        top._guide_photo = photo  # type: ignore[attr-defined]  # GC 防止
        img_box = tk.Frame(body, bg=COLORS["line"], padx=1, pady=1)
        img_box.pack(fill="x", pady=(0, 12))
        tk.Label(img_box, image=photo, bg="#181a1e", bd=0).pack()

    steps = tk.Frame(body, bg=COLORS["card"], highlightbackground=COLORS["line"], highlightthickness=1)
    steps.pack(fill="x")
    for n, line in enumerate(DEFAULT_APPS_STEPS, 1):
        row = tk.Frame(steps, bg=COLORS["card"])
        row.pack(fill="x", padx=14, pady=(10 if n == 1 else 5, 10 if n == len(DEFAULT_APPS_STEPS) else 0))
        tk.Label(
            row, text=str(n), width=2, font=(family, 10, "bold"), fg=COLORS["on_mint"], bg=COLORS["mint"]
        ).pack(side="left", anchor="n")
        tk.Label(
            row, text=nbsp(line), font=(family, 10), fg=COLORS["ink"], bg=COLORS["card"],
            anchor="w", justify="left", wraplength=490,
        ).pack(side="left", padx=(10, 0), fill="x")

    note = tk.Frame(body, bg=COLORS["warn_bg"], highlightbackground=COLORS["warn"], highlightthickness=1)
    note.pack(fill="x", pady=(10, 0))
    tk.Label(
        note,
        text=nbsp(f"※ {DEFAULT_APPS_NOTE}"),
        font=(family, 9),
        fg=COLORS["ink"],
        bg=COLORS["warn_bg"],
        anchor="w",
        justify="left",
        wraplength=536,
    ).pack(fill="x", padx=12, pady=8)

    buttons = tk.Frame(body, bg=COLORS["bg"])
    buttons.pack(fill="x", pady=(14, 0))
    ttk.Button(
        buttons,
        text="Windows の既定のアプリを開く",
        style="Primary.TButton",
        command=lambda: open_uri("ms-settings:defaultapps"),
    ).pack(side="left", padx=(0, 8))
    if on_recheck is not None:
        status_var = tk.StringVar(value="")

        def recheck() -> None:
            on_recheck()
            status_var.set("確かめ直しました")

        ttk.Button(buttons, text="もう一度確かめる", style="Card.TButton", command=recheck).pack(side="left")
        ttk.Button(buttons, text="閉じる", command=top.destroy).pack(side="left", padx=10)
        tk.Label(buttons, textvariable=status_var, font=(family, 9), fg=COLORS["ok"], bg=COLORS["bg"]).pack(
            side="left", padx=(4, 0)
        )
    else:
        ttk.Button(buttons, text="閉じる", command=top.destroy).pack(side="left")
    place_center(top, over=root)
    top.grab_set()
    return top


def open_vd_videos_guide(root, other_user: str, raw_path: str, on_recheck=None, on_open_streamer=None):
    """Virtual Desktop の VideosRootPath が別ユーザーを指しているときの案内 (VD 設定ファイルは絶対に書き換えない)。"""
    import tkinter as tk
    from tkinter import ttk

    family = pick_font_family(root)
    top = tk.Toplevel(root)
    top.title("Virtual Desktop の Videos フォルダを変更する")
    top.configure(bg=COLORS["bg"])
    top.transient(root)
    top.resizable(False, False)
    body = tk.Frame(top, bg=COLORS["bg"])
    body.pack(fill="both", expand=True, padx=22, pady=18)
    tk.Label(
        body,
        text="Virtual Desktop の Videos フォルダを空のフォルダに変更する",
        font=(family, 13, "bold"),
        fg=COLORS["ink"],
        bg=COLORS["bg"],
        anchor="w",
    ).pack(fill="x")
    tk.Label(
        body,
        text=nbsp(
            f"Virtual Desktop Streamer の設定は PC 全体で共通のため、現在 Videos フォルダが別ユーザー（{other_user}）の"
            f"フォルダ（{raw_path}）を指しています。このユーザーの空の「ビデオ」フォルダ等に変更してください。"
        ),
        font=(family, 10),
        fg=COLORS["muted"],
        bg=COLORS["bg"],
        anchor="w",
        justify="left",
        wraplength=540,
    ).pack(fill="x", pady=(6, 12))
    steps_list = (
        "Virtual Desktop Streamer を開く",
        "上の「OPTIONS」タブを開く",
        "「Videos」の「Change location...」を押し、このユーザーの空の「ビデオ」フォルダ（または C:\\GeaspecEmptyVideos など）を選ぶ",
    )
    steps = tk.Frame(body, bg=COLORS["card"], highlightbackground=COLORS["line"], highlightthickness=1)
    steps.pack(fill="x")
    for n, line in enumerate(steps_list, 1):
        row = tk.Frame(steps, bg=COLORS["card"])
        row.pack(fill="x", padx=14, pady=(10 if n == 1 else 5, 10 if n == len(steps_list) else 0))
        tk.Label(
            row, text=str(n), width=2, font=(family, 10, "bold"), fg=COLORS["on_mint"], bg=COLORS["mint"]
        ).pack(side="left", anchor="n")
        tk.Label(
            row, text=nbsp(line), font=(family, 10), fg=COLORS["ink"], bg=COLORS["card"],
            anchor="w", justify="left", wraplength=470,
        ).pack(side="left", padx=(10, 0), fill="x")
    buttons = tk.Frame(body, bg=COLORS["bg"])
    buttons.pack(fill="x", pady=(14, 0))
    if on_open_streamer is not None:
        ttk.Button(buttons, text="Streamer を開く", style="Primary.TButton", command=on_open_streamer).pack(
            side="left", padx=(0, 8)
        )
    if on_recheck is not None:
        ttk.Button(buttons, text="もう一度確かめる", style="Card.TButton", command=on_recheck).pack(side="left")
    ttk.Button(buttons, text="閉じる", command=top.destroy).pack(side="left", padx=10)
    place_center(top, over=root)
    top.grab_set()
    return top


def validate_settings(server: str, token: str) -> str | None:
    if not server.startswith(("https://", "http://")):
        return "予約サイトの URL は http:// か https:// で始めてください"
    if not (token.startswith("pcvr_") and len(token) > 10):
        return "合言葉は pcvr_ で始まる文字です。運営から届いたものをそのまま貼り付けてください"
    return None


class AgentController:
    """画面に依存しない部分 (設定の読み書き、待機の開始・停止、状態の文章)。"""

    def __init__(
        self,
        config_path: Path | None = None,
        home: Path | None = None,
        *,
        registry: du.HkcuRegistry | None = None,
        token_guard: du.TokenDuplicateGuard | None = None,
    ) -> None:
        self.config_path = config_path or h.default_config_path()
        self.home = home or h.agent_home()
        self._registry: du.HkcuRegistry = registry if registry is not None else du.default_hkcu_registry()
        self._token_guard: du.TokenDuplicateGuard = token_guard if token_guard is not None else du.TokenDuplicateGuard()
        self.thread: threading.Thread | None = None
        self.stop_event = threading.Event()
        self.cleanup_thread: threading.Thread | None = None
        self._disk_checked_at = -1e9
        self._login_cache_sig: tuple[tuple[str, int, int] | None, str | None] | None = None
        self._login_cache_account: str | None = None
        self._login_cache_localconfig: Path | None = None
        self._overlay_cache_sig: tuple[str, int, int] | None = None
        self._overlay_cache_value: bool | None = None
        self._vd_touch_cache_sig: tuple[str, int, int] | None = None
        self._vd_touch_cache_value: bool | None = None
        self._vd_videos_cache_sig: tuple[str, int, int] | None = None
        self._vd_videos_cache_value: tuple[bool | None, str | None, str | None] = (None, None, None)
        self._browser_handler_status: dict[str, object] = {
            "http": None,
            "https": None,
            "http_ok": False,
            "https_ok": False,
            "ok": False,
            "status_text": "未設定",
        }
        self._duplicate_agent = False
        self._is_admin: bool | None = None
        self._ac_sleep_seconds: int | None = None
        self._pending_finished_checked_at = -1e9
        self._pending_finished_thread: threading.Thread | None = None
        self._pending_finished_auth_failed = False
        self.reload()

    def close(self) -> None:
        """終了時に重複検知ミューテックスを解放する。"""
        self._token_guard.close()

    # --- 設定 -----------------------------------------------------------

    def reload(self) -> None:
        self.config = h.load_config_file(self.config_path)
        args = h.parse_args(["--config", str(self.config_path), "--cleanup-only"])
        self.cfg = h.config_from_args(args)
        if not self.cfg.wipe_targets:
            self.cfg.wipe_targets = h.default_wipe_targets(self.cfg.keep_screenshots)
        self.poll_interval = float(self.config.get("poll_interval", POLL_INTERVAL_DEFAULT))
        self.cfg.ai_share = bool(self.config.get("ai_share", False))
        # 画面のあるアプリでは、この画面の幕 (CoverWindow) がデスクトップを覆う (host_agent の覆いは重ねない)
        self.cfg.cover_screen = False
        self.cfg.ai_model = str(self.config.get("ai_model", ""))

    @property
    def server(self) -> str:
        return self.config.get("server") or h.builtin_server()

    @property
    def token(self) -> str:
        return self.config.get("token", "")

    def needs_setup(self) -> bool:
        return not (self.server and self.token)

    def is_lending_user(self) -> bool:
        return h.is_confirmed_lending_user(self.config)

    def is_dedicated_lending_user(self) -> bool:
        """「このユーザーは貸し出し専用」スイッチ (既定オフ)。"""
        return bool(self.config.get("dedicated_lending_user", False))

    def set_dedicated_lending_user(self, enabled: bool) -> str | None:
        """「このユーザーは貸し出し専用」スイッチを切り替える。

        オンのときのみ HKCU の DisallowRun と「Geaspec (ブラウザは使えません)」ハンドラーを登録する。
        管理者アカウントではオンを必ず拒否する。失敗・拒否時は理由の文章を返す。
        """
        if enabled:
            admin = h.is_admin_account()
            err = du.enable_dedicated_user_browser_block(self._registry, is_admin=admin)
            if err:
                return err
            data = {**h.load_config_file(self.config_path), "dedicated_lending_user": True}
            h.save_config_file(self.config_path, data)
            self.reload()
            self.invalidate_disk_cache()
            h.log.info("「このユーザーは貸し出し専用」をオンにしました（ブラウザ起動防止を登録）")
            return None

        err = du.disable_dedicated_user_browser_block(self._registry)
        if err:
            return err
        data = {**h.load_config_file(self.config_path), "dedicated_lending_user": False}
        h.save_config_file(self.config_path, data)
        self.reload()
        self.invalidate_disk_cache()
        h.log.info("「このユーザーは貸し出し専用」をオフにしました（ブラウザ起動防止を解除）")
        return None

    def sync_dedicated_user_registration(self) -> str | None:
        """起動時に「このユーザーは貸し出し専用」がオンなら、管理者でないことを確認してパスを更新する。"""
        if not self.is_dedicated_lending_user():
            return None
        admin = h.is_admin_account()
        err = du.enable_dedicated_user_browser_block(self._registry, is_admin=admin)
        if err:
            h.log.warning("貸し出し専用ユーザー向けブラウザ遮断を適用しませんでした: %s", err)
        return err

    def browser_handler_status(self) -> dict[str, object]:
        """現在の HTTP / HTTPS UserChoice ProgId の確認結果を返す。"""
        self._browser_handler_status = du.browser_handler_readiness(self._registry)
        return dict(self._browser_handler_status)

    def browser_launch_block_active(self) -> bool:
        """DisallowRun (ブラウザの起動禁止) が実際に入っているか。標準ユーザーでは入らないことがある。"""
        return du.disallow_run_applied(self._registry)

    def vd_videos_issue(self) -> tuple[str, str] | None:
        """VD の VideosRootPath が別ユーザーを指しているとき (別ユーザー名, パス) を返す。問題なければ None。"""
        safe, other_user, raw_path = self._vd_videos_cache_value
        if safe is False and other_user and raw_path:
            return (other_user, raw_path)
        return None

    def save_settings(self, server: str, token: str, vpn: str, ai_share: bool | None = None,
                      launch_first: str | None = None) -> str | None:
        """launch_first は「先に起動するもの」のパス (複数は ; で区切る)。None なら変えない。"""
        server, token, vpn = server.strip().rstrip("/"), token.strip(), vpn.strip()
        if token.lower().startswith(h.CONNECTION_CODE_PREFIX):  # 管理画面の「接続コード」を貼った
            try:
                server, token = h.parse_connection_code(token)
            except ValueError as exc:
                return str(exc)
        error = validate_settings(server, token)
        if error:
            return error
        data = {**h.load_config_file(self.config_path), "server": server, "token": token}
        if vpn and vpn != "-":
            data["vpn_interface"] = vpn
        else:
            data.pop("vpn_interface", None)
        if ai_share is not None:
            data["ai_share"] = bool(ai_share)
        if launch_first is not None:
            paths = [h.clean_launch_path(p) for p in launch_first.split(";") if h.clean_launch_path(p)]
            for p in paths:
                problem = h.launch_path_error(p)
                if problem:
                    return f"「SteamVR より先に起動するもの」: {problem}（{p}）"
            if paths:
                data["launch_first"] = paths
            else:
                data.pop("launch_first", None)
        h.save_config_file(self.config_path, data)
        self.reload()
        self._pending_finished_auth_failed = False
        if h.STATUS.state == "auth_error":
            h.STATUS.state = "stopped"
        return None

    def login(self, email: str, password: str, server: str = "") -> tuple[str, bool]:
        """貸し手のメールアドレスとパスワードでこの PC を登録し、(PC の名前, 承認待ちか) を返す。

        問題があれば、画面にそのまま出せる文章の ValueError。
        """
        server = (server or self.server).strip().rstrip("/")
        email = email.strip()
        if not server.startswith(("https://", "http://")):
            raise ValueError("予約サイトのアドレスを入れてください（https:// で始まるもの）")
        if "@" not in email or not password:
            raise ValueError("メールアドレスとパスワードを入れてください")
        machine_id = self.config.get("machine_id") or uuid.uuid4().hex
        result = h.ServerClient(server, "", timeout=15).login(email, password, h.computer_name(), machine_id)
        if result is None:
            raise ValueError("予約サイトにつながりません。インターネットにつながっているか確認してください")
        if result.get("error") or not str(result.get("token", "")).startswith("pcvr_"):
            raise ValueError(str(result.get("error") or "ログインできませんでした"))
        data = {**h.load_config_file(self.config_path), "token": result["token"], "machine_id": machine_id}
        if server != h.builtin_server():
            data["server"] = server
        else:
            data.pop("server", None)
        h.save_config_file(self.config_path, data)
        self.reload()
        self._pending_finished_auth_failed = False
        if h.STATUS.state == "auth_error":
            h.STATUS.state = "stopped"
        h.STATUS.host_state = "pending" if result.get("pending") else "ok"
        return str(result.get("host") or "この PC"), bool(result.get("pending"))

    def client(self) -> h.ServerClient:
        return h.ServerClient(self.server, self.token)

    def register_lending_user(self) -> str:
        user = h.register_lending_user(self.config_path)
        self.reload()
        return user

    def confirm_steam_account(self, account: str | None) -> None:
        """いま Steam にログインしているアカウントを、貸し出し専用として記録する。"""
        if not account:
            return
        data = {**h.load_config_file(self.config_path), "lending_steam_account": account}
        h.save_config_file(self.config_path, data)
        self.reload()
        self.invalidate_disk_cache()

    def invalidate_disk_cache(self) -> None:
        """次回 readiness() 呼び出し時に、Steam 等のファイルを必ず読み直す。"""
        self._disk_checked_at = -1e9
        self._login_cache_sig = None
        self._overlay_cache_sig = None
        self._vd_touch_cache_sig = None
        self._vd_videos_cache_sig = None

    def lending_summary(self) -> str:
        return h.lending_user_summary(self.cfg.wipe_targets)

    def lending_warning(self) -> str:
        """Pictures\\VRChat などの削除対象が OneDrive などのクラウド同期フォルダ内にあるときの注意。なければ空。"""
        targets = list(self.cfg.wipe_targets)
        pics = h.pictures_dir()
        if pics is not None:
            vrc_pics = pics / "VRChat"
            if vrc_pics not in targets:
                targets.append(vrc_pics)
        synced = [root for t in targets if (root := h.cloud_sync_root_of(t))]
        if synced:
            return (
                f"VRChat の写真フォルダがクラウド同期フォルダ（{synced[0]}）の中にあります。"
                "OneDrive などと連携したふだん使いのユーザーではありませんか？"
                "クラウドの中の写真は消せないため、借りた人の写真が残ることがあります。"
            )
        return ""

    # --- 待機の開始・停止 -----------------------------------------------

    def can_start(self) -> bool:
        return not self.needs_setup() and self.is_lending_user()

    def running(self) -> bool:
        return bool(self.thread and self.thread.is_alive())

    def in_session(self) -> bool:
        return h.STATUS.state in ("session", "cleaning")

    def start(self) -> bool:
        if self.running() or not self.can_start():
            return False
        self.stop_event = threading.Event()
        client = h.ServerClient(self.server, self.token)
        cfg = self.cfg
        self.thread = threading.Thread(
            target=h.serve, args=(cfg, client, self.home, self.poll_interval, self.stop_event),
            name="geaspec-serve", daemon=True,
        )
        self.thread.start()
        return True

    def request_stop(self) -> None:
        """待機をやめる。利用中なら、今のセッションを終了して後片付けまで行う。"""
        self.stop_event.set()
        agent = h._current_agent
        if agent is not None:
            agent.request_stop("agent_closed")

    def cleanup_now(self) -> str | None:
        """「今すぐ削除」。問題があれば理由を返す。"""
        if self.in_session():
            return "利用中は削除できません"
        if not self.is_lending_user():
            return "このユーザーは貸し出し専用として登録されていません"
        if self.cleanup_thread and self.cleanup_thread.is_alive():
            return "削除中です"

        def run() -> None:
            agent = h.HostAgent(self.cfg, self.home)
            agent.end_reason = "cleanup_now"
            agent.cleanup_session()

        self.cleanup_thread = threading.Thread(target=run, name="geaspec-cleanup", daemon=True)
        self.cleanup_thread.start()
        return None

    # --- 貸し出せる状態かのチェックリスト ---------------------------------

    DISK_CHECK_SEC = 5.0

    def _refresh_disk(self, force: bool = False) -> None:
        """Steam や Streamer の状態を確かめる。VDF ファイルは更新時刻・サイズが変わったときだけ読み直す。"""
        root = h.steam_root()
        streamer_ok = self.cfg.streamer_path.is_file()
        steam_ok = root is not None
        vrchat_ok = h.is_steam_app_installed(root)

        login_path = (root / "config" / "loginusers.vdf") if root is not None else None
        auto_login = h.steam_auto_login_user()
        login_file_sig = _file_stat_sig(login_path)
        login_sig = (login_file_sig, auto_login) if (login_file_sig is not None or auto_login is not None) else None
        if not force and login_sig is not None and login_sig == self._login_cache_sig:
            steam_account = self._login_cache_account
            localconfig_path = self._login_cache_localconfig
        else:
            steam_account = h.steam_logged_in_account(root)
            localconfig_path = h.steam_localconfig_path(root)
            self._login_cache_sig = login_sig
            self._login_cache_account = steam_account
            self._login_cache_localconfig = localconfig_path

        lc_sig = _file_stat_sig(localconfig_path)
        if not force and lc_sig is not None and lc_sig == self._overlay_cache_sig:
            overlay_on = self._overlay_cache_value
        else:
            overlay_on = h.vrchat_steam_overlay_enabled(root)
            self._overlay_cache_sig = lc_sig
            self._overlay_cache_value = overlay_on

        vd_sig = _file_stat_sig(ll.VD_STREAMER_SETTINGS_DEFAULT)
        if not force and vd_sig is not None and vd_sig == self._vd_touch_cache_sig:
            vd_touch_on = self._vd_touch_cache_value
        else:
            vd_touch_on = h.vd_touch_input_enabled()
            self._vd_touch_cache_sig = vd_sig
            self._vd_touch_cache_value = vd_touch_on

        if not force and vd_sig is not None and vd_sig == self._vd_videos_cache_sig:
            vd_videos_check = self._vd_videos_cache_value
        else:
            vd_videos_check = h.vd_videos_path_check(
                ll.VD_STREAMER_SETTINGS_DEFAULT,
                current_user=h.current_windows_user(),
            )
            self._vd_videos_cache_sig = vd_sig
            self._vd_videos_cache_value = vd_videos_check

        self._is_admin = h.is_admin_account()
        self._browser_handler_status = du.browser_handler_readiness(self._registry)
        self._duplicate_agent = self._token_guard.sync(self.token)
        self._ac_sleep_seconds = windows_ac_sleep_timeout_seconds()
        self._disk = (
            streamer_ok,
            steam_ok,
            vrchat_ok,
            steam_account,
            overlay_on,
            vd_touch_on,
            vd_videos_check,
            self._is_admin,
        )

    def recheck_readiness(self, now: float | None = None) -> list[tuple[str, str, str]]:
        """「もう一度確かめる」用。キャッシュを捨てて今すぐファイルを読み直す。"""
        self.invalidate_disk_cache()
        return self.readiness(now=now, force=True)

    def readiness(self, now: float | None = None, force: bool = False) -> list[tuple[str, str, str]]:
        """貸し出せる状態かのチェックリスト [(項目, ok / ng / wait, できていないときのひとこと)]。すべて自動で確かめる。

        ログインと貸し出し専用ユーザーは、できていなければホームではなく設定の画面が出るので、ここには入れない。
        ファイルを見る項目 (Steam など) は 5 秒ごとに確かめ直し、VDF は更新時刻が変わったときだけ読み直す。
        """
        now = time.monotonic() if now is None else now
        if force or now - getattr(self, "_disk_checked_at", -1e9) >= self.DISK_CHECK_SEC:
            self._refresh_disk(force=force)
            self._disk_checked_at = now
        (
            streamer_ok,
            steam_ok,
            vrchat_ok,
            steam_account,
            overlay_on,
            vd_touch_on,
            vd_videos_check,
            admin,
        ) = self._disk
        st = h.STATUS
        items = []
        site = "予約サイトにつながっている"
        if st.state in ("idle", "session", "cleaning"):
            items.append((site, "ok", ""))
        elif st.state == "auth_error":
            items.append((site, "ng", "「その他」→「ログインし直す」"))
        elif st.state == "unreachable":
            items.append((site, "ng", "未接続"))
        else:
            items.append((site, "wait", "確認中"))
        if st.last_poll_at is None:
            items.append(("運営の承認", "wait", "確認中"))
        else:
            approval = {"pending": ("wait", "待機中"), "paused": ("ng", "停止中")}
            items.append(("運営の承認", *approval.get(st.host_state, ("ok", ""))))
        label = h.STREAMERS.get(self.cfg.streamer, {}).get("label", "Virtual Desktop")
        items.append((f"{label} Streamer が入っている", "ok" if streamer_ok else "ng", "この PC に入れてください"))
        items.append(("Steam が入っている", "ok" if steam_ok else "ng", "この PC に入れてください"))
        items.append(("VRChat が入っている", "ok" if vrchat_ok else "ng", "Steam で入れる"))
        # ふだんの Steam アカウントで貸すと、借りた人が VR の中から Steam を触れてしまう
        confirmed = self.config.get("lending_steam_account", "")
        label = "貸し出し専用の Steam アカウントを使っている"
        if not steam_ok:
            items.append((label, "ng", "先に Steam を入れてください"))
        elif not steam_account:
            items.append((label, "ng", "Steam にログインしてください"))
        elif not confirmed:
            items.append((label, "ng", "確かめる（作り方）"))
        elif confirmed.lower() != steam_account.lower():
            items.append((label, "ng", f"いまは {steam_account} でログインしています"))
        else:
            items.append((label, "ok", ""))
        # VRChat の購入 (VRChat+・クレジット) の確認は Steam オーバーレイに出る。止めておくと購入を完了できない
        if steam_ok and vrchat_ok and overlay_on is not None:
            items.append((STEAM_OVERLAY_LABEL, "ng" if overlay_on else "ok",
                          "オフにする" if overlay_on else ""))
        # Virtual Desktop の Use touch input がオンだとスワイプがタッチ入力として WH_MOUSE_LL をすり抜ける (読み取りのみ)
        if self.cfg.streamer == "vd" and streamer_ok and vd_touch_on is not None:
            items.append((VD_TOUCH_INPUT_LABEL, "ng" if vd_touch_on else "ok",
                          "オフにする" if vd_touch_on else ""))
        # Virtual Desktop の VideosRootPath は PC 共通設定。別ユーザーのフォルダを指していたら警告する (書き換えない)
        vd_videos_safe, vd_videos_other, _vd_videos_raw = vd_videos_check
        if self.cfg.streamer == "vd" and streamer_ok and vd_videos_safe is not None:
            items.append((
                VD_VIDEOS_PATH_LABEL,
                "ok" if vd_videos_safe else "ng",
                "" if vd_videos_safe else f"別ユーザー（{vd_videos_other}）を指しています",
            ))
        # 管理者アカウントでは別ユーザーのファイルが見えたり設定を変えられたりするため、標準ユーザーを必須とする
        items.append((
            "貸し出し用の標準ユーザーを使っている",
            {False: "ok", True: "ng", None: "wait"}[admin],
            "別に作ってください（やり方）" if admin else ("確認中" if admin is None else ""),
        ))
        # 「このユーザーは貸し出し専用」がオンのときは HTTP / HTTPS の既定アプリ設定も確認する
        if self.is_dedicated_lending_user():
            handler_ok = bool(self._browser_handler_status.get("ok"))
            items.append((DEFAULT_APPS_LABEL, "ok" if handler_ok else "ng", "" if handler_ok else "未設定"))
        if self._duplicate_agent:
            items.append((DUPLICATE_AGENT_LABEL, "ng", "普段のユーザー側を終了・アンインストールしてください"))
        return items

    def unsent_photos_notice(self, now: float | None = None) -> str:
        """送れずに PC に残っている借り手の写真の枚数と自動削除予定日 (ファイル名・中身は出さない)。"""
        h.purge_expired_unsent_photos(self.home, now=now, dry_run=self.cfg.dry_run)
        summary = h.unsent_photos_summary(self.home, now=now)
        count = int(summary.get("count") or 0)
        if count <= 0:
            return ""
        earliest = summary.get("earliest_expires_at")
        latest = summary.get("latest_expires_at")
        if earliest is None or latest is None:
            return ""
        d1 = dt.datetime.fromtimestamp(float(earliest)).strftime("%Y/%m/%d")
        d2 = dt.datetime.fromtimestamp(float(latest)).strftime("%Y/%m/%d")
        when = d1 if d1 == d2 else f"{d1}〜{d2}"
        return (
            f"送れなかった借り手の写真が {count} 枚この PC に残っています"
            f"（{when} に自動で削除されます）。プライバシー保護のため中身は開かずにそのままお待ちください"
        )

    def retry_pending_finished_if_needed(self, min_interval: float = 30.0) -> None:
        """非常停止などで待機が止まっている間も、未達の終了報告だけ裏で再送する。

        認証エラー (401) が起きたらログインし直すまで再送を止める。
        """
        if self.running() or self.needs_setup():
            return
        if self._pending_finished_auth_failed or h.STATUS.state == "auth_error":
            return
        if not (self.home / h.PENDING_FINISHED_FILE).exists():
            return
        now_mono = time.monotonic()
        if now_mono - self._pending_finished_checked_at < min_interval:
            return
        if self._pending_finished_thread and self._pending_finished_thread.is_alive():
            return
        self._pending_finished_checked_at = now_mono
        client = h.ServerClient(self.server, self.token)

        def run() -> None:
            try:
                h.flush_pending_finished(client, self.home)
            except h.AuthError as exc:
                h.log.error("保留中の終了報告で認証エラーのため、ログインし直すまで再送を止めます: %s", exc)
                self._pending_finished_auth_failed = True
                h.STATUS.state = "auth_error"
            except Exception:  # noqa: BLE001 - 次回また試す
                pass

        self._pending_finished_thread = threading.Thread(
            target=run, name="geaspec-pending-finished", daemon=True
        )
        self._pending_finished_thread.start()

    def session_warning(self) -> str:
        """利用中の注意 (Tailscale 未接続など)。なければ空。"""
        st = h.STATUS
        if st.state != "session":
            return ""
        return str(st.session_warning or "").strip()

    def sleep_warning(self, now: dt.datetime | None = None) -> str:
        """予約の前に PC のスリープ設定が短いときの注意文。問題なければ空。"""
        st = h.STATUS
        if self.in_session() or st.next_starts_at is None:
            return ""
        timeout = self._ac_sleep_seconds
        if timeout is None or timeout <= 0:
            return ""
        now = now or dt.datetime.now()
        until = max(0.0, (st.next_starts_at - now).total_seconds())
        # 1 時間以内、または次の予約開始より短い時間でスリープする設定なら注意を出す
        if timeout <= 3600 or timeout <= until:
            return (
                f"この PC は {format_sleep_timeout(timeout)} でスリープする設定です。"
                "スリープすると貸し出しが始まらないため、Windows の「電源とスリープ」で「なし」にしておくのがおすすめです"
            )
        return ""

    def home_summary(self, items: list[tuple[str, str, str]], now: dt.datetime) -> tuple[str, str, str, str]:
        """ホームのいちばん上に出す (見出しの上の小さな文字, 見出し, 説明, 色)。ほかの場所と同じことは書かない。"""
        st = h.STATUS
        if st.state == "session":
            end = f"{st.session_ends_at:%H:%M} まで" if st.session_ends_at else "準備中"
            return "いまの状態", f"貸し出し中（{end}）", "借りている人が VR で使っています。PC はつけたままにしてください", "busy"
        if st.state == "cleaning":
            return "いまの状態", "片づけ中", "借りた人のデータを消しています。電源は切らないでください", "warn"
        if st.state == "unreachable":
            return "いまの状態", "予約サイトにつながりません", "インターネットを確認してください。つながると自動で戻ります", "bad"
        if st.state == "auth_error":
            return "いまの状態", "ログインし直してください", "「その他」→「ログインし直す」から、もう一度ログインします", "bad"
        if st.last_poll_at is not None and st.host_state == "pending":
            return ("いまの状態", "運営の承認を待っています",
                    "承認されると予約を受けられるようになります。あなたがすることはありません", "warn")
        if st.last_poll_at is not None and st.host_state == "paused":
            return "いまの状態", "運営が受付を止めています", "くわしくは運営に聞いてください", "warn"
        missing = [label for label, state, _ in items if state == "ng"]
        if missing:
            return "いまの状態", f"準備があと {len(missing)} つ必要です", "下の ! の項目を確認してください", "bad"
        if any(state == "wait" for _, state, _ in items):
            return "いまの状態", "確認しています", "少し待つと表示が変わります", "muted"
        if st.next_starts_at:
            end = f"{st.next_ends_at:%H:%M}" if st.next_ends_at else ""
            left = (st.next_starts_at - now).total_seconds()
            when = f"あと {until_text(left)}で" if left > 60 else "まもなく"
            keep_open = "PC をつけたまま、この Geaspec Agent も起動したままにしてください（閉じると貸し出しが始まりません）"
            if st.next_meta_username and not st.next_vd_ready:
                return ("次の貸し出し", f"{day_label(st.next_starts_at)} {st.next_starts_at:%H:%M}〜{end}",
                        f"{when}自動で始まります。下の Meta ユーザー名を Streamer に貼ってください。\n{keep_open}", "warn")
            if st.next_meta_username and st.next_vd_ready:
                return ("次の貸し出し", f"{day_label(st.next_starts_at)} {st.next_starts_at:%H:%M}〜{end}",
                        f"{when}自動で始まります（Streamer 準備済み）。\n{keep_open}", "ok")
            return ("次の貸し出し", f"{day_label(st.next_starts_at)} {st.next_starts_at:%H:%M}〜{end}",
                    f"{when}自動で始まります。\n{keep_open}", "ok")
        return "いまの状態", "貸し出しの準備ができています", "Web サイトで貸し出す時間を決めると、予約を受けられます", "ok"

    # --- 次の借り手の Meta ユーザー名 (Virtual Desktop Streamer 手動設定ガイド) ---

    def vd_handoff_state(self) -> dict | None:
        """次の予約の借り手 Meta ユーザー名と Streamer 準備状態。表示不要なら None。"""
        st = h.STATUS
        if self.in_session() or not st.next_booking_id or not st.next_meta_username:
            return None
        metas = list(st.upcoming_meta_usernames)
        count = len(metas) if metas else 1
        max_users = h.VD_MAX_USERNAMES
        over_limit = count > max_users
        if over_limit:
            limit_note = (
                f"予約中の借り手が {count} 人います（Virtual Desktop Streamer の上限は最大 {max_users} 人まで）。"
                "入りきらないときは、使い終わった人の名前を消してから、次の人の名前を貼ってください。"
            )
        else:
            limit_note = (
                f"Streamer に登録できるのは最大 {max_users} 人までです（カンマ区切り）。"
                "上限を超えるときは、前の人の名前を消して入れ替えてください。"
            )
        return {
            "booking_id": st.next_booking_id,
            "meta_username": st.next_meta_username,
            "ready": bool(st.next_vd_ready),
            "starts_at": st.next_starts_at,
            "ends_at": st.next_ends_at,
            "upcoming_count": count,
            "max_usernames": max_users,
            "over_limit": over_limit,
            "prompt": f"次の人の Meta ユーザー名：{st.next_meta_username}。Streamer に貼ってください",
            "limit_note": limit_note,
        }

    def new_booking_notification(self) -> str:
        """新しい予約が入ったときの通知メッセージ。"""
        st = h.STATUS
        if st.next_meta_username and not st.next_vd_ready:
            return f"次の人の Meta ユーザー名：{st.next_meta_username}。Streamer に貼ってください"
        return "新しい予約が入りました。時間になると自動で準備します"

    def mark_next_vd_ready(self, ready: bool = True) -> str | None:
        """次の予約について「Streamer に貼り終わった ✓（準備済み）」をサーバーに返す。失敗時は理由を返す。"""
        booking_id = h.STATUS.next_booking_id
        if not booking_id:
            return "対象の予約がありません"
        resp = self.client().mark_vd_ready(booking_id, ready=ready)
        if resp is None:
            return "予約サイトにつながりませんでした。もう一度押してください"
        if resp.get("error"):
            return str(resp["error"])
        if resp.get("ok"):
            h.STATUS.next_vd_ready = bool(resp.get("vd_ready", ready))
            h.log.info(
                "予約 #%s の Virtual Desktop Streamer 準備状態を「%s」にしました",
                booking_id,
                "準備済み" if h.STATUS.next_vd_ready else "未確認",
            )
            return None
        return "準備済みを送れませんでした。もう一度押してください"

    def open_streamer(self) -> str | None:
        """Virtual Desktop Streamer の設定画面を開く（設定ファイルやレジストリは書き換えない）。"""
        return h.open_streamer_window(self.cfg.streamer_path)

    # --- 画面に出す文章 ---------------------------------------------------

    def status_text(self, now: dt.datetime | None = None) -> tuple[str, str, str]:
        """(見出し, 説明, 色の種類) を返す。"""
        now = now or dt.datetime.now()
        if self.needs_setup():
            return "はじめにログインしてください", "Geaspec のメールアドレスとパスワードを入れます", "warn"
        if not self.is_lending_user():
            return (
                "貸し出し専用ユーザーとして未登録",
                "このユーザーでは何も削除しません。登録すると予約の受付を始めます",
                "warn",
            )
        st = h.STATUS
        if st.state == "idle" and st.host_state == "pending":
            return (
                "運営の確認待ちです",
                "確認が終わると予約を受けられるようになります。先に Web サイトで貸し出す時間を決めておけます",
                "warn",
            )
        if st.state == "idle" and st.host_state == "paused":
            return "運営が受付を止めています", "くわしくは運営に聞いてください", "warn"
        title, tone = STATE_LABELS.get(st.state, (st.state, "warn"))
        last = st.last_poll_at.strftime("%H:%M:%S") if st.last_poll_at else "-"
        if st.state == "session":
            title = f"利用中 · 予約 #{st.booking_id}"
            if st.session_ends_at:
                left = max(0, int((st.session_ends_at - now).total_seconds()))
                detail = f"残り {left // 60:02d}:{left % 60:02d}（{st.session_ends_at:%H:%M} に自動で終了します）"
            else:
                detail = "セッションを準備しています"
        elif st.state == "cleaning":
            detail = f"予約 #{st.booking_id} の後片付けをしています"
        elif st.state == "idle" and st.next_starts_at:
            left = (st.next_starts_at - now).total_seconds()
            title = f"あと {until_text(left)}で貸し出しを開始します" if left > 60 else "まもなく貸し出しを開始します"
            detail = (
                f"予約 #{st.next_booking_id} · {day_label(st.next_starts_at)} "
                f"{st.next_starts_at:%H:%M}〜{st.next_ends_at:%H:%M}\n"
                "時間になると自動で準備します。PC とこのウィンドウは開いたままにしてください"
            )
            tone = "busy"
        elif st.state == "idle":
            detail = f"まだ予約はありません。貸し出す時間は Web サイトで決めます · 最終確認 {last}"
        elif st.state == "unreachable":
            detail = f"インターネットにつながっているか確認してください · {int(self.poll_interval)} 秒ごとに自動でやり直します"
        elif st.state == "auth_error":
            detail = "「ログインし直す」から、もう一度ログインしてください"
        else:
            detail = "開始しています…" if self.running() else "待機していません"
        return title, detail, tone


# ---------------------------------------------------------------------------
# 画面 (tkinter は Windows 版 Python に標準で入っている)
# ---------------------------------------------------------------------------

# Geaspec VR のサイトと同じ色: 落ち着いた灰色の面に、淡い青をひとつだけ使う (文字の青は読めるよう濃いめ)
COLORS = {
    "bg": "#f1f5f9",
    "card": "#ffffff",
    "ink": "#2f3537",
    "muted": "#687073",
    "line": "#dbe5ed",
    "primary": "#1f6aa3",
    "mint": "#9ccdf2",
    "on_mint": "#0e3352",
    "hover": "#e6edf3",
    "ok": "#2fae8a",
    "busy": "#1f6aa3",
    "warn": "#d9a520",
    "bad": "#d0464f",
    "warn_bg": "#fff3c2",
}


def pick_font_family(root) -> str:
    from tkinter import font

    families = set(font.families(root))
    for name in ("Yu Gothic UI", "Meiryo UI", "Segoe UI", "Noto Sans CJK JP", "WenQuanYi Zen Hei"):
        if name in families:
            return name
    return font.nametofont("TkDefaultFont").actual("family")


def pick_light_family(root, fallback: str) -> str:
    """幕の大きな数字に使う細い書体 (なければふだんの書体)。"""
    from tkinter import font

    families = set(font.families(root))
    for name in ("Segoe UI Light", "Yu Gothic UI Light", "Segoe UI Semilight", "Yu Gothic UI Semilight"):
        if name in families:
            return name
    return fallback


# Geaspec のロゴ (サイトの SVG と同じ形、88×48 の座標)。幕のいちばん上に描く
LOGO_FRAME = ((10, 4), (78, 4), (84, 10), (84, 38), (78, 44), (50, 44), (44, 39), (38, 44), (10, 44), (4, 38), (4, 10))
LOGO_GEARS = (
    ((30, 24), "41.18 21.32 44.44 22.64 44.44 25.36 41.18 26.68 40.62 28.40 42.48 31.38 40.88 33.59 37.47 32.74 "
               "36.01 33.81 35.76 37.31 33.16 38.15 30.90 35.46 29.10 35.46 26.84 38.15 24.24 37.31 23.99 33.81 "
               "22.53 32.74 19.12 33.59 17.52 31.38 19.38 28.40 18.82 26.68 15.56 25.36 15.56 22.64 18.82 21.32 "
               "19.38 19.60 17.52 16.62 19.12 14.41 22.53 15.26 23.99 14.19 24.24 10.69 26.84 9.85 29.10 12.54 "
               "30.90 12.54 33.16 9.85 35.76 10.69 36.01 14.19 37.47 15.26 40.88 14.41 42.48 16.62 40.62 19.60"),
    ((58, 24), "69.46 24.90 72.15 27.16 71.31 29.76 67.81 30.01 66.74 31.47 67.59 34.88 65.38 36.48 62.40 34.62 "
               "60.68 35.18 59.36 38.44 56.64 38.44 55.32 35.18 53.60 34.62 50.62 36.48 48.41 34.88 49.26 31.47 "
               "48.19 30.01 44.69 29.76 43.85 27.16 46.54 24.90 46.54 23.10 43.85 20.84 44.69 18.24 48.19 17.99 "
               "49.26 16.53 48.41 13.12 50.62 11.52 53.60 13.38 55.32 12.82 56.64 9.56 59.36 9.56 60.68 12.82 "
               "62.40 13.38 65.38 11.52 67.59 13.12 66.74 16.53 67.81 17.99 71.31 18.24 72.15 20.84 69.46 23.10"),
)


def draw_logo(canvas, cx: float, cy: float, width: float, color: str, bg: str) -> None:
    """キャンバスの (cx, cy) を中心に、幅 width でロゴを描く。"""
    k = width / 88
    x0, y0 = cx - 44 * k, cy - 24 * k

    def pt(x: float, y: float) -> tuple[float, float]:
        return x0 + x * k, y0 + y * k

    frame = [c for x, y in LOGO_FRAME + LOGO_FRAME[:1] for c in pt(x, y)]
    canvas.create_line(*frame, fill=color, width=max(1.0, 2.6 * k), joinstyle="round", capstyle="round")
    for (hx, hy), points in LOGO_GEARS:
        nums = [float(v) for v in points.split()]
        canvas.create_polygon(*[c for x, y in zip(nums[0::2], nums[1::2]) for c in pt(x, y)], fill=color, outline="")
        canvas.create_oval(*pt(hx - 4.2, hy - 4.2), *pt(hx + 4.2, hy + 4.2), fill=bg, outline="")


def should_cover(state: str, emergency: bool = False) -> bool:
    """利用中と後片付け中は、パソコンの画面 (デスクトップ) を覆って見せない (非常停止時は即消す)。"""
    if emergency:
        return False
    return state in ("session", "cleaning")


def virtual_screen(root) -> tuple[int, int, int, int]:
    """すべてのモニターを合わせた物理座標の範囲 (x, y, 幅, 高さ)。DPI 混在環境でもすき間を作らない。"""
    if sys.platform == "win32":
        rect = ll.all_monitors_virtual_rect()
        if rect is not None:
            return rect
        try:
            import ctypes

            metric = ctypes.windll.user32.GetSystemMetrics
            x, y, w, hgt = metric(76), metric(77), metric(78), metric(79)  # SM_*VIRTUALSCREEN
            if w > 0 and hgt > 0:
                return x, y, w, hgt
        except (AttributeError, OSError):
            pass
    return 0, 0, root.winfo_screenwidth(), root.winfo_screenheight()


COVER = {
    "bg": "#1a2127", "text": "#e6ecec", "muted": "#8f989a", "accent": "#a8d5f5",
    "primary": "#9ccdf2", "track": "#2c363e", "yellow": "#f3d27a", "mint": "#9ccdf2", "logo": "#e6ecec",
    "foot": "#c3cacb",
}
ENDING_SOON_SECONDS = 5 * 60


def countdown_text(seconds: float) -> str:
    """1 時間未満は 42:13、それ以上は 1:02:13。"""
    s = max(0, int(seconds))
    h_, rest = divmod(s, 3600)
    m, sec = divmod(rest, 60)
    return f"{h_}:{m:02d}:{sec:02d}" if h_ else f"{m}:{sec:02d}"


def cover_content(state: str, ends_at: dt.datetime | None, total_seconds: float,
                  now: dt.datetime, dots: int = 3, warning: str = "") -> dict:
    """幕に出す文言と色 (デザイン案: 利用中 / 残り 5 分 / 片づけ中)。"""
    warn = str(warning or "").strip()
    if state == "cleaning":
        return {
            "mode": "cleaning", "pill": "貸し出しは終了しました", "pill_bg": COVER["mint"], "pill_fg": COVER["bg"],
            "big": "データを片づけています" + "." * dots, "lines": ("ご利用ありがとうございました", "ふつうは数分で終わります"),
            "footer": "片づけが終わると、この画面は自動で消えます。電源は切らないでください",
            "warning": "",
        }
    if ends_at is None:
        return {
            "mode": "preparing", "pill": "Geaspec で貸し出し中", "pill_bg": COVER["primary"], "pill_fg": COVER["bg"],
            "big": "準備しています" + "." * dots, "lines": ("まもなく始まります", ""),
            "footer": "このパソコンは利用中のため操作できません",
            "warning": warn,
        }
    left = (ends_at - now).total_seconds()
    progress = max(0.0, min(1.0, left / total_seconds)) if total_seconds > 0 else 0.0
    ending = left <= ENDING_SOON_SECONDS
    color = COVER["yellow"] if ending else COVER["primary"]
    return {
        "mode": "ending" if ending else "running",
        "pill": "まもなく終了します" if ending else "Geaspec で貸し出し中",
        "pill_bg": color, "pill_fg": COVER["bg"],
        "countdown": countdown_text(left), "countdown_fg": COVER["yellow"] if ending else COVER["text"],
        "end_label": f"{ends_at:%H:%M} に終了", "progress": progress, "bar": color,
        "lines": ("写真の撮り忘れはありませんか？", "終わる時間になると、自動で終了します") if ending else
                 ("ゲームはそのまま続いています", "デスクトップ表示を閉じると、VR に戻れます"),
        "footer": f"このパソコンは貸し出し中です。{ends_at:%H:%M} に自動で元に戻ります",
        "warning": warn,
    }


class CoverWindow:
    """利用中にパソコンの画面全体を覆う幕。

    借り手が Virtual Desktop でパソコンの画面を開いても、見えるのはこの幕だけになる。
    VRChat の VR の映像は SteamVR が直接 Quest に送るので、幕の影響は受けない。
    幕の下で他のアプリを開いても、幕より前には出てこない。閉じるボタンはない。
    文言と配置はデザイン案どおり: 状態の札・大きな残り時間・終了時刻・残りのバー・ひとこと。
    """

    def __init__(self, window: "AgentWindow") -> None:
        tk = window.tk
        self.window = window
        top = self.top = tk.Toplevel(window.root)
        top.withdraw()
        top.overrideredirect(True)
        top.configure(bg=COVER["bg"], cursor="arrow")
        top.protocol("WM_DELETE_WINDOW", lambda: None)
        top.bind("<Alt-F4>", lambda e: "break")
        self.canvas = tk.Canvas(top, bg=COVER["bg"], highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.family = window.font[0]
        self.light = pick_light_family(window.root, self.family)
        self.visible = False
        self.styled = False
        self.size = (0, 0)
        self.rect: tuple[int, int, int, int] | None = None
        self.dots = 0
        self._hwnd = 0
        self._touch_shield = ll.WindowTouchShield()
        self._canvas_touch_shield = ll.WindowTouchShield()

    def cleanup(self) -> None:
        """root.destroy() の前に明示的に WndProc を元に戻してから解放する (WM_DESTROY 中の解放によるクラッシュ防止)。"""
        self._canvas_touch_shield.uninstall()
        self._touch_shield.uninstall()

    def _no_activate(self) -> None:
        """幕を出しても VRChat から入力を奪わず、Alt+Tab に出さず、親と子 Canvas の両方でタッチを吸い取る (Windows)。"""
        if self.styled or sys.platform != "win32":
            return
        self.styled = True
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.GetParent.argtypes = (wintypes.HWND,)
            user32.GetParent.restype = wintypes.HWND
            get_long = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
            get_long.argtypes = (wintypes.HWND, ctypes.c_int)
            get_long.restype = ctypes.c_ssize_t
            set_long = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
            set_long.argtypes = (wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t)
            set_long.restype = ctypes.c_ssize_t

            top_id = int(self.top.winfo_id())
            parent_hwnd = int(user32.GetParent(wintypes.HWND(top_id)) or 0)
            hwnd = parent_hwnd or top_id
            self._hwnd = hwnd
            GWL_EXSTYLE, WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE = -20, 0x80, 0x08000000
            style = int(get_long(wintypes.HWND(hwnd), GWL_EXSTYLE))
            set_long(wintypes.HWND(hwnd), GWL_EXSTYLE, ctypes.c_ssize_t(style | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE))
            # 親の Toplevel だけでなく、画面全体を覆う子の Canvas HWND にも RegisterTouchWindow + サブクラス化を入れる
            self._touch_shield.install(hwnd)
            canvas_hwnd = int(self.canvas.winfo_id())
            if canvas_hwnd and canvas_hwnd != hwnd:
                self._canvas_touch_shield.install(canvas_hwnd)
        except (AttributeError, OSError):
            pass

    def _apply_physical_bounds(self, x: int, y: int, w: int, hgt: int) -> None:
        """DPI が異なるモニター混在時でも Tk の座標変換に引きずられず物理座標いっぱいに覆う。"""
        if sys.platform != "win32" or not getattr(self, "_hwnd", 0):
            return
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            user32.SetWindowPos.argtypes = (
                wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT
            )
            HWND_TOPMOST = -1
            SWP_NOACTIVATE, SWP_SHOWWINDOW = 0x0010, 0x0040
            user32.SetWindowPos(
                wintypes.HWND(self._hwnd), wintypes.HWND(HWND_TOPMOST),
                int(x), int(y), int(w), int(hgt), SWP_NOACTIVATE | SWP_SHOWWINDOW,
            )
        except (AttributeError, OSError):
            pass

    def _round_rect(self, x1: float, y1: float, x2: float, y2: float, fill: str) -> None:
        r = (y2 - y1) / 2
        c = self.canvas
        c.create_oval(x1, y1, x1 + 2 * r, y2, fill=fill, outline="")
        c.create_oval(x2 - 2 * r, y1, x2, y2, fill=fill, outline="")
        c.create_rectangle(x1 + r, y1, x2 - r, y2, fill=fill, outline="")

    def _draw(self, content: dict) -> None:
        """1080p を基準に、画面の大きさに合わせて描く (全部のモニターをまとめた範囲の中央)。

        ロゴ・状態・残り時間・ひとこと、の順に、真ん中に縦に並べるだけにする (色はミントと黄色の 2 つだけ)。
        """
        c = self.canvas
        c.delete("all")
        w, hgt = self.size
        k = max(0.5, min(w / 1920, hgt / 1080))
        cx = w / 2

        def font(px: float, bold: bool = False, light: bool = False):
            family = self.light if light else self.family
            return (family, -max(8, int(px * k)), "bold") if bold else (family, -max(8, int(px * k)))

        ending = content["mode"] == "ending"
        accent = COVER["yellow"] if ending else COVER["accent"]
        y = hgt * 0.5 - 300 * k
        draw_logo(c, cx, y + 30 * k, 112 * k, COVER["logo"], COVER["bg"])
        y += 60 * k + 48 * k
        c.create_text(cx, y + 14 * k, text=content["pill"], font=font(28, True), fill=accent)
        y += 28 * k + 36 * k
        if "countdown" in content:
            c.create_text(cx, y + 12 * k, text="のこり", font=font(24), fill=COVER["muted"])
            y += 24 * k + 4 * k
            c.create_text(cx, y + 90 * k, text=content["countdown"], font=font(180, light=True),
                          fill=content["countdown_fg"])
            y += 180 * k + 28 * k
            bw, bh = 520 * k, max(2, 4 * k)
            self._round_rect(cx - bw / 2, y, cx + bw / 2, y + bh, COVER["track"])
            if content["progress"] > 0.01:
                self._round_rect(cx - bw / 2, y, cx - bw / 2 + bw * content["progress"], y + bh, accent)
            y += bh + 72 * k
        else:
            # 文字は中央に固定し、点だけを右に足す (点が増えても文字が左右に動かないように)
            words = content["big"].rstrip(".")
            item = c.create_text(cx, y + 30 * k, text=words, font=font(60, light=True), fill=COVER["text"])
            c.create_text(c.bbox(item)[2], y + 30 * k, text="." * (len(content["big"]) - len(words)),
                          font=font(60, light=True), fill=COVER["text"], anchor="w")
            y += 60 * k + 56 * k
        first, second = content["lines"]
        if first:
            c.create_text(cx, y + 16 * k, text=first, font=font(32), fill=COVER["text"])
            y += 32 * k * 1.5
        if second:
            c.create_text(cx, y + 13 * k, text=second, font=font(24), fill=COVER["muted"])
            y += 24 * k * 1.5
        if content.get("warning"):
            y += 16 * k
            c.create_text(cx, y + 16 * k, text=f"⚠ {content['warning']}", font=font(30, True), fill=COVER["yellow"])
        c.create_text(cx, hgt - 64 * k, text=content["footer"], font=font(28), fill=COVER["foot"])

    def show(self, state: str, ends_at: dt.datetime | None, total_seconds: float, warning: str = "") -> None:
        # 毎回 (0.5 秒ごと) 全部のモニターの範囲を測り直す。借り手が Virtual Desktop でつながると、
        # VD の仮想モニター (Virtual Desktop Monitor) が増えることがあり、最初の大きさのままだと
        # 増えたモニターにデスクトップが見えてしまう (2026-12-08 のテストで見えていた)
        rect = virtual_screen(self.window.root)
        if rect != self.rect:
            x, y, w, hgt = rect
            self.rect, self.size = rect, (w, hgt)
            self.top.geometry(f"{w}x{hgt}{x:+d}{y:+d}")
        if not self.visible:
            self.top.deiconify()
            self._no_activate()
            self.visible = True
        self.dots = self.dots % 3 + 1
        self._draw(cover_content(state, ends_at, total_seconds, dt.datetime.now(), self.dots, warning=warning))
        # ほかのウィンドウが前に出ても、毎回いちばん前に戻す (DPI 混在でも物理座標で隙間なく覆う)
        self.top.attributes("-topmost", True)
        self.top.lift()
        self._apply_physical_bounds(*rect)

    def hide(self) -> None:
        if self.visible:
            self.top.withdraw()
            self.visible = False


class QueueLogHandler(logging.Handler):
    def __init__(self, q: "queue.Queue[str]") -> None:
        super().__init__()
        self.q = q
        self.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.q.put_nowait(self.format(record))
        except Exception:  # noqa: BLE001
            pass


class AgentWindow:
    """Geaspec Agent のウィンドウ。はじめての設定も、ホームも、すべてこの 1 つのウィンドウの中で行う。"""

    MAX_LOG_LINES = 1000

    def __init__(self, controller: AgentController, log_queue: "queue.Queue[str]") -> None:
        import tkinter as tk
        from tkinter import ttk

        self.tk = tk
        self.c = controller
        self.log_queue = log_queue
        self.closing = False
        self.home: HomeView | None = None

        root = self.root = tk.Tk()
        root.title(WINDOW_TITLE)
        try:
            root.iconbitmap(default=str(tray.ICON_PATH))  # ウィンドウとタスクバーに Geaspec のロゴを出す (Windows)
        except tk.TclError:
            pass
        # 高さは中身に合わせる (たたんだり開いたりすると、ウィンドウもそれに合わせて伸び縮みする)
        root.minsize(600, 300)
        root.configure(bg=COLORS["bg"])
        family = pick_font_family(root)
        self.font = (family, 10)
        self.font_small = (family, 9)
        self.font_bold = (family, 10, "bold")
        self.font_title = (family, 16, "bold")
        self.font_brand = (family, 13, "bold")

        # ボタンや入力欄も Windows の標準の見た目ではなく、サイトと同じ色にそろえる (clam は色を変えられる)
        style = ttk.Style(root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        flat = {"borderwidth": 1, "relief": "flat", "focuscolor": COLORS["mint"]}
        style.configure("TButton", font=self.font, padding=(12, 6), background=COLORS["card"], foreground=COLORS["ink"],
                        bordercolor="#c9d0d1", lightcolor=COLORS["card"], darkcolor=COLORS["card"], **flat)
        style.map("TButton", background=[("disabled", COLORS["bg"]), ("active", COLORS["hover"])],
                  foreground=[("disabled", COLORS["muted"])], bordercolor=[("focus", COLORS["mint"])])
        # 白いカードの上の補助ボタン (境界が見分けやすいように薄い灰色の面と枠を付ける)
        style.configure("Card.TButton", font=self.font, padding=(12, 6), background=COLORS["bg"], foreground=COLORS["ink"],
                        bordercolor="#c9d0d1", lightcolor="#c9d0d1", darkcolor="#c9d0d1", borderwidth=1, relief="solid",
                        focuscolor=COLORS["mint"])
        style.map("Card.TButton", background=[("disabled", COLORS["bg"]), ("active", COLORS["hover"])],
                  foreground=[("disabled", COLORS["muted"])], bordercolor=[("focus", COLORS["mint"])])
        style.configure("Small.TButton", font=self.font_small, padding=(8, 2), background=COLORS["bg"], foreground=COLORS["primary"],
                        bordercolor=COLORS["line"], lightcolor=COLORS["line"], darkcolor=COLORS["line"], borderwidth=1, relief="solid",
                        focuscolor=COLORS["mint"])
        style.map("Small.TButton", background=[("disabled", COLORS["bg"]), ("active", COLORS["hover"])],
                  foreground=[("disabled", COLORS["muted"])], bordercolor=[("focus", COLORS["mint"])])
        for name, size, pad in (("Primary.TButton", 10, (14, 6)), ("Big.TButton", 12, (20, 10))):
            style.configure(name, font=(family, size, "bold"), padding=pad, background=COLORS["mint"],
                            foreground=COLORS["on_mint"], bordercolor=COLORS["mint"], lightcolor=COLORS["mint"],
                            darkcolor=COLORS["mint"])
            style.map(name, background=[("disabled", COLORS["line"]), ("active", "#86c0ec")],
                      bordercolor=[("active", "#86c0ec")], foreground=[("disabled", COLORS["muted"])])
        # 文字だけのボタン (補助の操作)
        style.configure("Link.TButton", font=self.font, padding=(6, 4), background=COLORS["bg"],
                        foreground=COLORS["primary"], bordercolor=COLORS["bg"], lightcolor=COLORS["bg"],
                        darkcolor=COLORS["bg"], relief="flat", borderwidth=0)
        style.map("Link.TButton", background=[("active", COLORS["hover"])], bordercolor=[("active", COLORS["hover"])],
                  foreground=[("disabled", COLORS["muted"])])
        style.configure("TCheckbutton", font=self.font, background=COLORS["bg"], foreground=COLORS["ink"],
                        indicatorbackground=COLORS["card"], indicatorforeground=COLORS["primary"])
        style.map("TCheckbutton", background=[("active", COLORS["bg"])])
        style.configure("Card.TCheckbutton", font=self.font_bold, background=COLORS["card"], foreground=COLORS["ink"],
                        indicatorbackground=COLORS["bg"], indicatorforeground=COLORS["primary"])
        style.map("Card.TCheckbutton", background=[("active", COLORS["card"])])
        for name in ("TEntry", "TSpinbox"):
            style.configure(name, fieldbackground=COLORS["card"], foreground=COLORS["ink"], bordercolor=COLORS["line"],
                            lightcolor=COLORS["card"], darkcolor=COLORS["card"], arrowcolor=COLORS["muted"],
                            background=COLORS["card"], padding=4)
            style.map(name, bordercolor=[("focus", COLORS["mint"])], lightcolor=[("focus", COLORS["mint"])])
        style.configure("TScrollbar", background=COLORS["line"], troughcolor=COLORS["bg"], bordercolor=COLORS["bg"],
                        lightcolor=COLORS["line"], darkcolor=COLORS["line"], arrowcolor=COLORS["muted"], relief="flat")
        style.configure("TMenubutton", font=self.font, padding=(10, 4), background=COLORS["bg"],
                        foreground=COLORS["primary"], bordercolor=COLORS["bg"], lightcolor=COLORS["bg"],
                        darkcolor=COLORS["bg"], arrowcolor=COLORS["primary"], relief="flat")
        style.map("TMenubutton", background=[("active", COLORS["hover"])])

        header = tk.Frame(root, bg=COLORS["bg"])
        header.pack(fill="x", padx=18, pady=(14, 6))
        tk.Label(header, text="Geaspec", font=self.font_brand, fg=COLORS["ink"], bg=COLORS["bg"]).pack(side="left")
        # Geaspec VR の貸し手のアプリだとわかるように、サイトと同じ「VR」の印を付ける
        tk.Label(header, text=" VR ", font=(family, 8, "bold"), fg=COLORS["on_mint"], bg=COLORS["mint"]).pack(
            side="left", padx=(6, 0))

        # ここに「はじめての設定」か「ホーム（時刻・次の貸し出し・準備のチェック）」のどちらかを入れる
        self.content = tk.Frame(root, bg=COLORS["bg"])
        self.content.pack(fill="both", expand=True)

        # 動きの記録は、画面に出していないときも集めておく
        self.log_lines: list[str] = []

        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.cover = CoverWindow(self)
        # 非常停止 (Ctrl+Alt+Shift+F12) が押されたら 500ms の tick を待たず即座に GUI の幕を消す
        h.STATUS.on_emergency_ui = self._on_emergency_ui
        self.seen_new_bookings = h.STATUS.new_bookings
        self.seen_session_warning = ""
        # 画面右下 (通知領域) のアイコン。ふだんはウィンドウを閉じて、ここで動き続ける
        self.tray = tray.Tray()
        self.told_about_tray = False
        if sys.platform == "win32":
            self.tray.start()
        self.show_start_page()
        place_center(root)  # 左上ではなく、画面の真ん中に出す
        self.tick()

    # --- 画面の切り替え -----------------------------------------------------

    def clear(self) -> None:
        for child in self.content.winfo_children():
            child.destroy()
        self.home = None

    def show_start_page(self) -> None:
        if self.c.needs_setup():
            self.show_setup()
        elif not self.c.is_lending_user():
            self.show_setup(step=1)
        else:
            self.show_home()
            self.restart_waiting()

    def show_setup(self, step: int = 0) -> None:
        self.clear()
        SetupView(self, step)

    def show_home(self) -> None:
        self.clear()
        self.home = HomeView(self)

    # --- 裏での処理 ---------------------------------------------------------

    def run_async(self, work, done) -> None:
        """通信などの時間がかかる処理を裏で行い、終わったら画面のスレッドで done(結果, 例外) を呼ぶ。"""
        box: dict = {}

        def worker() -> None:
            try:
                box["result"] = work()
            except Exception as exc:  # noqa: BLE001 - 画面に出す
                box["error"] = exc

        thread = threading.Thread(target=worker, name="geaspec-ui-work", daemon=True)
        thread.start()

        def check() -> None:
            if thread.is_alive():
                self.root.after(100, check)
            else:
                done(box.get("result"), box.get("error"))

        self.root.after(100, check)

    def tick(self) -> None:
        self.update_cover()
        if self.home is not None and not self.hidden():
            self.home.update_status()
        self.handle_tray()
        if h.STATUS.new_bookings != self.seen_new_bookings:
            self.seen_new_bookings = h.STATUS.new_bookings
            note = self.c.new_booking_notification()
            if self.hidden():
                self.tray.notify(note)
            else:
                if h.STATUS.next_meta_username and not h.STATUS.next_vd_ready:
                    self.tray.notify(note)
                self.bring_to_front()
        session_warn = self.c.session_warning()
        if session_warn != self.seen_session_warning:
            self.seen_session_warning = session_warn
            if session_warn:
                self.tray.notify(session_warn)
        self.drain_logs()
        if self.closing and not self.c.running():
            h.STATUS.on_emergency_ui = None
            self.c.close()
            self.cover.cleanup()
            self.tray.stop()
            self.root.destroy()
            return
        self.root.after(500, self.tick)

    # --- 通知領域のアイコン -------------------------------------------------

    def handle_tray(self) -> None:
        title, _detail, tone = self.c.status_text()
        self.tray.update(title, tone)
        for action in self.tray.poll():
            if action == "web":
                self.open_lend_page()
            elif action == "show":
                self.show_window()
            elif action == "log":
                self.show_window()
                if self.home is not None and not self.home.showing_log():
                    self.home.toggle_log()
            elif action == "quit":
                self.show_window()
                self.quit_app()

    def hidden(self) -> bool:
        try:
            return self.root.state() == "withdrawn"
        except self.tk.TclError:
            return False

    def hide_to_tray(self) -> None:
        self.root.withdraw()
        has_booking = h.STATUS.next_starts_at is not None
        if has_booking or not self.told_about_tray:
            self.told_about_tray = True
            if has_booking:
                self.tray.notify(
                    "画面右下のアイコンにしまいました。予約の時間までこのまま動き続けます（終了すると貸し出しが始まりません）"
                )
            else:
                self.tray.notify(
                    "画面右下のアイコンにしまいました。Geaspec はこのまま動き続けます。終了するときは、アイコンを右クリック →「終了」"
                )

    def show_window(self) -> None:
        try:
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()
            if self.home is not None:
                self.home.update_status()
        except self.tk.TclError:
            pass

    def open_lend_page(self) -> None:
        """貸し出す時間は Web サイトで決める (ログインしていれば、そのまま貸し出しページが開く)。"""
        import webbrowser

        if self.c.server:
            webbrowser.open(f"{self.c.server}/lend#schedule")

    def _on_emergency_ui(self) -> None:
        """非常停止スレッドから呼ばれる。Tk の UI スレッドへ即座に幕消去を投げる。"""
        try:
            self.root.after(0, self.cover.hide)
        except Exception:  # noqa: BLE001
            pass

    def update_cover(self) -> None:
        st = h.STATUS
        if not should_cover(st.state, st.emergency):
            self.cover.hide()
            return
        try:
            self.cover.show(st.state, st.session_ends_at, st.session_total_seconds, warning=self.c.session_warning())
        except self.tk.TclError:
            pass

    def drain_logs(self) -> None:
        lines = []
        while True:
            try:
                lines.append(self.log_queue.get_nowait())
            except queue.Empty:
                break
        if not lines:
            return
        self.log_lines = (self.log_lines + lines)[-self.MAX_LOG_LINES:]
        if self.home is not None:
            self.home.append_log(lines)

    def bring_to_front(self) -> None:
        """新しい予約が入ったら、ウィンドウを前に出して知らせる。"""
        if self.cover.visible:
            return  # 利用中は幕の前に出さない
        try:
            self.root.deiconify()
            self.root.lift()
            self.root.attributes("-topmost", True)
            self.root.after(2000, lambda: self.root.attributes("-topmost", False))
            self.root.bell()
        except self.tk.TclError:
            pass

    # --- 操作 ---------------------------------------------------------------

    def restart_waiting(self) -> None:
        """ログインし直したら、新しい設定で待機をやり直す。"""
        if self.c.running() and not self.c.in_session():
            self.c.request_stop()
            self.c.thread.join(timeout=5)
        if not self.c.running():
            self.c.start()

    def show_targets(self) -> None:
        self.info("消すもの（ここでは何も消しません）", self.c.lending_summary())

    def cleanup_now(self) -> None:
        from tkinter import messagebox

        if not messagebox.askyesno(
            "今すぐ削除", "VRChat などを閉じて、ログインの情報・一時ファイル・利用中に撮った写真を消します。\nよろしいですか？",
            icon="warning", default="no", parent=self.root,
        ):
            return
        error = self.c.cleanup_now()
        if error:
            messagebox.showwarning("今すぐ削除", error, parent=self.root)

    def open_log_folder(self) -> None:
        self.c.home.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(self.c.home)  # type: ignore[attr-defined]
        else:
            self.info("記録のフォルダ", str(self.c.home))

    def info(self, title: str, message: str) -> None:
        from tkinter import messagebox

        messagebox.showinfo(title, message, parent=self.root)

    def on_close(self) -> None:
        """ウィンドウの × は、アイコンだけにする (準備が終わっていれば)。終了はアイコンのメニューから。"""
        if self.closing:
            return
        if self.tray.active and self.home is not None:
            self.hide_to_tray()
            return
        self.quit_app()

    def quit_app(self) -> None:
        from tkinter import messagebox

        if self.closing:
            return
        st = h.STATUS
        message = quit_confirmation_message(
            running=self.c.running(),
            in_session=self.c.in_session(),
            next_starts_at=st.next_starts_at,
            next_ends_at=st.next_ends_at,
        )
        if message is None:
            h.STATUS.on_emergency_ui = None
            self.c.close()
            self.cover.cleanup()
            self.tray.stop()
            self.root.destroy()
            return
        if not messagebox.askyesno("Geaspec Agent を終了", message, icon="warning", default="no", parent=self.root):
            return
        self.closing = True
        if self.home is not None:
            self.home.headline.configure(text="終了しています…")
        self.c.request_stop()  # 後片付けが終わると tick() がウィンドウを閉じる


class SetupView:
    """はじめての設定 (ウィンドウの中に表示する)。① ログイン → ② 貸し出し専用ユーザーの確認。"""

    STEPS = ("ログイン", "ユーザーの確認")

    def __init__(self, window: AgentWindow, step: int = 0) -> None:
        tk = window.tk
        self.w = window
        frame = self.frame = tk.Frame(window.content, bg=COLORS["bg"])
        frame.pack(fill="both", expand=True, padx=28, pady=(8, 20))
        steps = tk.Frame(frame, bg=COLORS["bg"])
        steps.pack(fill="x", pady=(4, 8))
        for i, name in enumerate(self.STEPS):
            current = i == step
            color = COLORS["primary"] if current else (COLORS["ok"] if i < step else COLORS["muted"])
            tk.Label(
                steps, text=f"{'✓' if i < step else i + 1} {name}", font=window.font_bold if current else window.font,
                fg=color, bg=COLORS["bg"],
            ).pack(side="left")
            if i < len(self.STEPS) - 1:
                tk.Label(steps, text="  ―  ", font=window.font, fg=COLORS["line"], bg=COLORS["bg"]).pack(side="left")
        self.body = tk.Frame(frame, bg=COLORS["bg"])
        self.body.pack(fill="both", expand=True)
        (self.page_login if step == 0 else self.page_user)()

    def heading(self, title: str, text: str) -> None:
        tk = self.w.tk
        tk.Label(self.body, text=title, font=self.w.font_title, fg=COLORS["ink"], bg=COLORS["bg"], anchor="w").pack(
            fill="x", pady=(8, 6)
        )
        tk.Label(
            self.body, text=text, font=self.w.font, fg=COLORS["muted"], bg=COLORS["bg"], justify="left",
            anchor="w", wraplength=600,
        ).pack(fill="x", pady=(0, 14))

    def field(self, label: str, var, show: str = "") -> object:
        from tkinter import ttk

        tk = self.w.tk
        tk.Label(self.body, text=label, font=self.w.font_bold, fg=COLORS["ink"], bg=COLORS["bg"], anchor="w").pack(fill="x")
        entry = ttk.Entry(self.body, textvariable=var, width=48, font=self.w.font, show=show)
        entry.pack(anchor="w", pady=(2, 12), ipady=3)
        return entry

    # --- ① ログイン ---------------------------------------------------------

    def page_login(self) -> None:
        tk = self.w.tk
        from tkinter import ttk

        self.heading(
            "Geaspec のアカウントでログイン",
            "予約サイトで使っているメールアドレスとパスワードを入れてください。\n"
            "アカウントがまだない人は、「アカウントを作る」から作れます（Geaspec で PC を借りるときのアカウントがあれば、それで大丈夫です）。",
        )
        c = self.w.c
        self.server = tk.StringVar(value=c.server)
        self.email = tk.StringVar()
        self.password = tk.StringVar()
        if not c.server:
            # 予約サイトのアドレスがアプリに入っていないときだけ聞く
            self.field("予約サイトのアドレス（運営から教えてもらったもの）", self.server)
        first = self.field("メールアドレス", self.email)
        self.field("パスワード", self.password, show="•")
        first.focus_set()
        self.message = tk.Label(
            self.body, text="", font=self.w.font, bg=COLORS["bg"], fg=COLORS["muted"], justify="left", anchor="w",
            wraplength=600,
        )
        self.message.pack(fill="x")
        buttons = tk.Frame(self.body, bg=COLORS["bg"])
        buttons.pack(fill="x", pady=(10, 0))
        self.login_button = ttk.Button(buttons, text="ログイン", style="Primary.TButton", command=self.login)
        self.login_button.pack(side="left")
        ttk.Button(buttons, text="アカウントを作る", command=self.signup).pack(side="left", padx=10)
        ttk.Button(buttons, text="詳しい設定", style="Link.TButton",
                   command=lambda: SettingsDialog(self.w)).pack(side="right")
        self.w.root.bind("<Return>", lambda e: self.login())

    def say(self, text: str, tone: str = "muted") -> None:
        self.message.configure(text=text, fg=COLORS.get(tone, COLORS["muted"]))

    def signup(self) -> None:
        import webbrowser

        server = self.server.get().strip().rstrip("/")
        if not server.startswith(("https://", "http://")):
            self.say("先に予約サイトのアドレスを入れてください", "bad")
            return
        webbrowser.open(server + "/signup")

    def login(self) -> None:
        if not self.login_button.winfo_exists() or self.login_button.instate(["disabled"]):
            return
        email, password, server = self.email.get(), self.password.get(), self.server.get()
        self.say("ログインしています…")
        self.login_button.state(["disabled"])

        def done(result, error) -> None:
            if not self.frame.winfo_exists():
                return
            self.login_button.state(["!disabled"])
            if error:
                self.say(str(error), "bad")
                return
            self.w.root.unbind("<Return>")
            name, pending = result
            h.log.info("「%s」として予約サイトにログインしました%s", name, "（運営の確認待ち）" if pending else "")
            if self.w.c.is_lending_user():
                self.w.show_home()
                self.w.restart_waiting()
            else:
                self.w.show_setup(step=1)

        self.w.run_async(lambda: self.w.c.login(email, password, server), done)

    # --- ② 貸し出し専用ユーザー ---------------------------------------------

    def page_user(self) -> None:
        tk = self.w.tk
        from tkinter import ttk

        user = h.current_windows_user()
        admin = h.is_admin_account()
        self.heading(
            f"このユーザー（{user}）は貸し出しに使えません" if admin else f"Windows ユーザー「{user}」を貸し出し専用にします",
            "借りた人のデータを残さないよう、利用が終わるたびに、このユーザーの次のものを消します（元に戻せません）。",
        )
        for line in ("VRChat のログイン情報と設定", "VRChat のキャッシュと一時ファイル",
                     "VRChat で撮った写真（借りた人に届けてから消します）"):
            tk.Label(self.body, text=f"・{line}", font=self.w.font, fg=COLORS["ink"], bg=COLORS["bg"],
                     anchor="w").pack(fill="x", padx=(8, 0))
        link = tk.Label(self.body, text="消す場所をくわしく見る", font=self.w.font_small, fg=COLORS["primary"],
                        bg=COLORS["bg"], cursor="hand2", anchor="w")
        link.pack(fill="x", padx=(8, 0), pady=(2, 8))
        link.bind("<Button-1>", lambda e: self.w.show_targets())
        if admin is not None:
            kind = tk.Frame(self.body, bg=COLORS["bg"])
            kind.pack(fill="x", pady=(10, 0))
            tk.Label(kind, text="このユーザーの種類：", font=self.w.font, fg=COLORS["muted"], bg=COLORS["bg"]).pack(side="left")
            tk.Label(kind, text="管理者 ⚠" if admin else "標準ユーザー ✓", font=self.w.font_bold,
                     fg=COLORS["warn" if admin else "ok"], bg=COLORS["bg"]).pack(side="left")
            if admin:
                # 管理者のユーザーでは貸し出させない (借りる人が、ほかのユーザーのファイルも見られてしまうため)
                tk.Label(self.body, text="ふだん使っているユーザーとは別に、貸し出し用の「標準ユーザー」を作り、"
                         "そこで Agent を入れてください。", font=self.w.font, fg=COLORS["ink"], bg=COLORS["bg"],
                         anchor="w", justify="left", wraplength=560).pack(fill="x", pady=(2, 0))
                buttons = tk.Frame(self.body, bg=COLORS["bg"])
                buttons.pack(fill="x", pady=(14, 0))
                ttk.Button(buttons, text="やり方を見る", style="Primary.TButton",
                           command=lambda: open_user_settings(self.w.root)).pack(side="left")
                ttk.Button(buttons, text="アプリを閉じる", command=self.w.quit_app).pack(side="left", padx=10)
                return
        warning = self.w.c.lending_warning()
        if warning:
            tk.Label(self.body, text=f"⚠ {warning}", font=self.w.font, fg=COLORS["warn"], bg=COLORS["bg"],
                     anchor="w", justify="left", wraplength=600).pack(fill="x", pady=(10, 0))
        self.agree = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            self.body, text=f"「{user}」は貸し出し専用です。上のデータを毎回削除してかまいません",
            variable=self.agree, command=self.toggle_start,
        ).pack(anchor="w", pady=(12, 0))
        buttons = tk.Frame(self.body, bg=COLORS["bg"])
        buttons.pack(fill="x", pady=(14, 0))
        self.start_button = ttk.Button(buttons, text="登録してはじめる", style="Primary.TButton", command=self.register)
        self.start_button.pack(side="left")
        self.start_button.state(["disabled"])

    def toggle_start(self) -> None:
        self.start_button.state(["!disabled"] if self.agree.get() else ["disabled"])

    def register(self) -> None:
        user = self.w.c.register_lending_user()
        h.log.info("「%s」を貸し出し専用ユーザーとして登録しました", user)
        self.w.show_home()
        self.w.restart_waiting()


class HomeView:
    """ホーム: いまどうなっているか (1 枚)、準備のチェック、利用中の守り だけを出す。

    貸し出す時間を決めるのは Web サイト (このアプリではしない)。同じことを 2 か所に書かない。
    """

    MARKS = {"ok": ("✓", "ok"), "ng": ("!", "bad"), "wait": ("…", "muted")}
    GUARDS = (
        "キーボードとマウスの操作（Win キー・Alt+Tab・Ctrl+Esc を含む）を止めます（VR の操作はそのまま使えます）",
        "貸し出し中はタスクバーとスタートメニュー（explorer.exe）と通知を止め、終わったら自動で戻します",
        "画面を幕でかくして、パソコンの中を見せません（非常停止 Ctrl+Alt+Shift+F12 で即座に元に戻ります）",
        "終わったら VRChat から自動でログアウトして、借りた人のデータを消します",
        "借りる人は、標準ユーザーの外（あなたのファイル）には入れません",
        "VR の中の Steam のメニューを止めます。VRChat 以外のゲームが起動されたら閉じます",
        "PC のスピーカーとマイクを消音し、借りた人には VRChat の音だけを届けます",
    )

    def __init__(self, window: AgentWindow) -> None:
        tk = window.tk
        from tkinter import ttk

        self.w = window
        frame = self.frame = tk.Frame(window.content, bg=COLORS["bg"])
        frame.pack(fill="both", expand=True)
        self.middle = tk.Frame(frame, bg=COLORS["bg"])
        self.middle.pack(fill="both", expand=True)
        self.main = tk.Frame(self.middle, bg=COLORS["bg"])
        self.main.pack(fill="both", expand=True)

        # --- いまの状態 (1 枚だけ) ---
        hero = self.card(self.main)
        top = tk.Frame(hero, bg=COLORS["card"])
        top.pack(fill="x", padx=18, pady=(14, 0))
        self.kicker = tk.Label(top, text="", font=window.font_small, fg=COLORS["muted"], bg=COLORS["card"])
        self.kicker.pack(side="left")
        light = pick_light_family(window.root, window.font[0])
        self.clock = tk.Label(top, text="", font=(light, 11), fg=COLORS["muted"], bg=COLORS["card"])
        self.clock.pack(side="right")
        row = tk.Frame(hero, bg=COLORS["card"])
        row.pack(fill="x", padx=18, pady=(2, 0))
        self.dot = tk.Canvas(row, width=14, height=14, bg=COLORS["card"], highlightthickness=0)
        self.dot.pack(side="left", padx=(0, 8))
        self.dot_item = self.dot.create_oval(2, 2, 12, 12, fill=COLORS["warn"], outline="")
        self.headline = tk.Label(row, text="", font=(window.font[0], 16, "bold"), fg=COLORS["ink"], bg=COLORS["card"],
                                 anchor="w")
        self.headline.pack(side="left", fill="x")
        self.sub = tk.Label(hero, text="", font=window.font, fg=COLORS["muted"], bg=COLORS["card"], anchor="w",
                            justify="left", wraplength=560)
        self.sub.pack(fill="x", padx=(40, 18), pady=(2, 16))
        self.sleep_warn_frame = tk.Frame(hero, bg=COLORS["warn_bg"], highlightbackground=COLORS["warn"], highlightthickness=1)
        self.sleep_warn_label = tk.Label(
            self.sleep_warn_frame, text="", font=window.font_small, fg=COLORS["ink"], bg=COLORS["warn_bg"],
            anchor="w", justify="left", wraplength=480,
        )
        self.sleep_warn_label.pack(fill="x", padx=10, pady=(6, 2))
        self.sleep_warn_link = tk.Label(
            self.sleep_warn_frame, text="Windows の電源とスリープ設定を開く", font=window.font_small + ("underline",),
            fg=COLORS["primary"], bg=COLORS["warn_bg"], anchor="w", cursor="hand2",
        )
        self.sleep_warn_link.pack(fill="x", padx=10, pady=(0, 6))
        self.sleep_warn_link.bind("<Button-1>", lambda e: open_uri("ms-settings:powersleep"))
        self.session_warn_frame = tk.Frame(hero, bg=COLORS["warn_bg"], highlightbackground=COLORS["warn"], highlightthickness=1)
        self.session_warn_label = tk.Label(
            self.session_warn_frame, text="", font=window.font_bold, fg=COLORS["ink"], bg=COLORS["warn_bg"],
            anchor="w", justify="left", wraplength=480,
        )
        self.session_warn_label.pack(fill="x", padx=10, pady=8)
        self.unsent_photos_frame = tk.Frame(hero, bg=COLORS["warn_bg"], highlightbackground=COLORS["warn"], highlightthickness=1)
        self.unsent_photos_label = tk.Label(
            self.unsent_photos_frame, text="", font=window.font_small, fg=COLORS["ink"], bg=COLORS["warn_bg"],
            anchor="w", justify="left", wraplength=480,
        )
        self.unsent_photos_label.pack(fill="x", padx=10, pady=8)

        # --- 次の人の Meta ユーザー名 (予約があるときだけ出す。Streamer の設定ファイル等は書き換えない) ---
        vd = self.vd_card = tk.Frame(self.main, bg=COLORS["card"], highlightbackground=COLORS["warn"],
                                     highlightthickness=2)
        vd_top = tk.Frame(vd, bg=COLORS["card"])
        vd_top.pack(fill="x", padx=18, pady=(12, 4))
        self.vd_badge = tk.Label(vd_top, text="", font=window.font_bold, fg=COLORS["ink"], bg=COLORS["warn_bg"],
                                 padx=8, pady=2)
        self.vd_badge.pack(side="left")
        self.vd_prompt = tk.Label(vd, text="", font=window.font_bold, fg=COLORS["ink"], bg=COLORS["card"],
                                  anchor="w", justify="left", wraplength=540)
        self.vd_prompt.pack(fill="x", padx=18, pady=(4, 6))
        name_box = tk.Frame(vd, bg=COLORS["bg"], highlightbackground=COLORS["line"], highlightthickness=1)
        name_box.pack(fill="x", padx=18, pady=(0, 10))
        self.vd_name_label = tk.Label(name_box, text="", font=(window.font[0], 14, "bold"), fg=COLORS["ink"],
                                      bg=COLORS["bg"], anchor="w", padx=12, pady=8)
        self.vd_name_label.pack(side="left", fill="x", expand=True)
        vd_btns = tk.Frame(vd, bg=COLORS["card"])
        vd_btns.pack(fill="x", padx=18, pady=(0, 8))
        self.vd_copy_btn = ttk.Button(vd_btns, text="コピー", style="Primary.TButton", command=self.copy_meta_username)
        self.vd_copy_btn.pack(side="left")
        self.vd_ready_btn = ttk.Button(vd_btns, text="貼り終わった ✓", style="Primary.TButton",
                                       command=self.toggle_vd_ready)
        self.vd_ready_btn.pack(side="left", padx=(8, 0))
        self.vd_open_btn = ttk.Button(vd_btns, text="Streamer を開く", style="Card.TButton", command=self.open_streamer)
        self.vd_open_btn.pack(side="left", padx=(8, 0))
        self.vd_msg = tk.Label(vd, text="", font=window.font_small, fg=COLORS["muted"], bg=COLORS["card"],
                               anchor="w", justify="left", wraplength=540)
        self.vd_limit = tk.Label(vd, text="", font=window.font_small, fg=COLORS["muted"], bg=COLORS["card"],
                                 anchor="w", justify="left", wraplength=540, padx=10, pady=6)
        self.vd_limit.pack(fill="x", padx=18, pady=(2, 12))
        self._vd_sending = False
        self._vd_copy_reset_id: str | None = None
        self._vd_current_meta = ""
        self._vd_current_ready = False

        # --- 準備 (自動で確かめる)。全部できていれば 1 行にたたむ。貸し出し中は出さない ---
        checks = self.checks_card = self.card(self.main)
        self.check_head = tk.Label(checks, text="", font=window.font, fg=COLORS["ink"], bg=COLORS["card"], anchor="w",
                                   cursor="hand2")
        self.check_head.pack(fill="x", padx=18, pady=(12, 12))
        self.check_head.bind("<Button-1>", lambda e: self.toggle_checks())
        self.check_open: bool | None = None  # None: 自動 (問題があるときだけ開く)
        self.check_body = tk.Frame(checks, bg=COLORS["card"])
        self.check_rows_box = tk.Frame(self.check_body, bg=COLORS["card"])
        self.check_rows_box.pack(fill="x")
        self.check_rows: list[tuple] = []
        self._ensure_check_rows(len(window.c.readiness()))
        check_foot = tk.Frame(self.check_body, bg=COLORS["card"])
        check_foot.pack(fill="x", padx=18, pady=(8, 12))
        self.recheck_button = ttk.Button(
            check_foot, text="もう一度確かめる", style="Small.TButton", command=self.recheck_now
        )
        self.recheck_button.pack(side="left")
        self.recheck_msg = tk.Label(
            check_foot,
            text="画面を開いているあいだは 5 秒ごとに自動確認します",
            font=window.font_small,
            fg=COLORS["muted"],
            bg=COLORS["card"],
            anchor="w",
        )
        self.recheck_msg.pack(side="left", padx=(10, 0))

        # --- 貸し出し専用ユーザー設定（ブラウザ起動防止スイッチ。既定オフ・管理者ではオン不可） ---
        dedicated = self.dedicated_card = self.card(self.main)
        dedicated_top = tk.Frame(dedicated, bg=COLORS["card"])
        dedicated_top.pack(fill="x", padx=18, pady=(12, 4))
        self.dedicated_var = tk.BooleanVar(value=window.c.is_dedicated_lending_user())
        self.dedicated_check = ttk.Checkbutton(
            dedicated_top,
            text=DEDICATED_USER_SWITCH_LABEL,
            style="Card.TCheckbutton",
            variable=self.dedicated_var,
            command=self.toggle_dedicated_user,
        )
        self.dedicated_check.pack(side="left")
        self.dedicated_badge = tk.Label(
            dedicated_top, text="", font=window.font_small, fg=COLORS["muted"], bg=COLORS["card"]
        )
        self.dedicated_badge.pack(side="right")
        tk.Label(
            dedicated,
            text=nbsp(
                "初回セットアップ後にオンにすると、HTTP / HTTPS の既定アプリ用ハンドラーを登録し、"
                "Windows が許す場合は主要ブラウザの起動も止めます（管理者アカウントではオンにできません）。"
            ),
            font=window.font_small,
            fg=COLORS["muted"],
            bg=COLORS["card"],
            anchor="w",
            justify="left",
            wraplength=540,
        ).pack(fill="x", padx=18, pady=(0, 8))
        self.dedicated_status_frame = tk.Frame(dedicated, bg=COLORS["card"])
        self.dedicated_status_label = tk.Label(
            self.dedicated_status_frame, text="", font=window.font_small, fg=COLORS["ink"], bg=COLORS["card"], anchor="w",
            justify="left",
        )
        self.dedicated_status_label.pack(side="left")
        self.dedicated_guide_btn = ttk.Button(
            self.dedicated_status_frame,
            text="既定アプリの設定手順を見る",
            style="Small.TButton",
            command=lambda: open_default_apps_guide(self.w.root, on_recheck=self.recheck_now),
        )
        self.dedicated_guide_btn.pack(side="right")

        # --- 貸し出し中の守り (いつも自動で行う約束なので、チェックとは別の印。ふだんはたたむ) ---
        guard = self.guard_card = self.card(self.main)
        self.guard_head = tk.Label(guard, text="", font=window.font, fg=COLORS["primary"], bg=COLORS["card"],
                                   anchor="w", cursor="hand2")
        self.guard_head.pack(fill="x", padx=18, pady=(12, 12))
        self.guard_head.bind("<Button-1>", lambda e: self.toggle_guard())
        self.guard_body = tk.Frame(guard, bg=COLORS["card"])
        for text in self.GUARDS:
            tk.Label(self.guard_body, text=f"・{text}", font=window.font, fg=COLORS["ink"], bg=COLORS["card"],
                     anchor="w").pack(fill="x", padx=(26, 18), pady=1)
        tk.Frame(self.guard_body, height=12, bg=COLORS["card"]).pack()
        self.guard_open = False
        self.show_guard()

        # --- 動きの記録 (同じ場所に切り替えて出す) ---
        self.log_frame = tk.Frame(self.middle, bg=COLORS["line"])
        self.log_text = tk.Text(
            self.log_frame, wrap="word", font=window.font, bg=COLORS["card"], fg=COLORS["ink"],
            relief="flat", padx=10, pady=8, state="disabled",
        )
        scroll = ttk.Scrollbar(self.log_frame, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.log_text.pack(side="left", fill="both", expand=True, padx=1, pady=1)
        self.append_log(window.log_lines)

        # --- 操作: 貸し出す時間は Web サイトで決める。ふだん使わないものは「その他」 ---
        actions = tk.Frame(frame, bg=COLORS["bg"])
        actions.pack(fill="x", padx=18, pady=(2, 14))
        self.web_button = ttk.Button(actions, text="", style="Primary.TButton", command=window.open_lend_page)
        self.web_button.pack(side="left")
        more = ttk.Menubutton(actions, text="その他", width=6)
        self.menu = tk.Menu(more, tearoff=False, font=window.font, bg=COLORS["card"], fg=COLORS["ink"],
                            activebackground=COLORS["hover"], activeforeground=COLORS["ink"], relief="flat", bd=1)
        self.menu.add_command(label="動きの記録", command=self.toggle_log)
        self.log_index = self.menu.index("end")
        self.menu.add_command(label="消すものを確認", command=window.show_targets)
        self.menu.add_command(label="今すぐ削除", command=window.cleanup_now)
        self.cleanup_index = self.menu.index("end")
        self.menu.add_command(label="ログインし直す", command=self.relogin)
        self.menu.add_separator()
        self.menu.add_command(label=f"PC ユーザー: {h.current_windows_user()}", state="disabled")
        self.menu.add_command(label=f"バージョン {h.AGENT_VERSION}", state="disabled")
        more["menu"] = self.menu
        more.pack(side="right")
        if not window.tray.active:  # アイコンで動き続けられないときだけ、閉じると止まることを書いておく
            tk.Label(frame, text="ウィンドウを閉じると Agent も終了し、予約を受け付けなくなります。",
                     font=window.font_small, fg=COLORS["muted"], bg=COLORS["bg"], anchor="w").pack(
                fill="x", padx=18, pady=(0, 10))
        self.update_status()

    def card(self, parent, title: str = ""):
        tk = self.w.tk
        box = tk.Frame(parent, bg=COLORS["card"], highlightbackground=COLORS["line"], highlightthickness=1)
        box.pack(fill="x", padx=18, pady=(0, 12))
        if title:
            tk.Label(box, text=title, font=self.w.font_small, fg=COLORS["muted"], bg=COLORS["card"], anchor="w").pack(
                fill="x", padx=18, pady=(12, 6))
        return box

    def _ensure_check_rows(self, count: int) -> None:
        tk = self.w.tk
        from tkinter import ttk

        while len(self.check_rows) < count:
            wrap = tk.Frame(self.check_rows_box, bg=COLORS["card"])
            r = tk.Frame(wrap, bg=COLORS["card"])
            r.pack(fill="x", padx=18, pady=1)
            mark = tk.Label(r, text="", width=2, font=self.w.font_bold, bg=COLORS["card"])
            mark.pack(side="left")
            name = tk.Label(r, text="", font=self.w.font, fg=COLORS["ink"], bg=COLORS["card"], anchor="w")
            name.pack(side="left")
            guide_btn = ttk.Button(
                r,
                text="画像で見る",
                style="Small.TButton",
                command=lambda: open_steam_overlay_guide(self.w.root, on_recheck=self.recheck_now),
            )
            hint = tk.Label(r, text="", font=self.w.font_small, fg=COLORS["bad"], bg=COLORS["card"], anchor="e")
            hint.pack(side="right")
            sub_note = tk.Label(
                wrap, text="", font=self.w.font_small, fg=COLORS["muted"], bg=COLORS["card"],
                anchor="w", justify="left", wraplength=560,
            )
            self.check_rows.append((wrap, mark, name, guide_btn, hint, sub_note))

    def recheck_now(self) -> None:
        self.w.c.recheck_readiness()
        self.recheck_msg.configure(text=f"いま確かめました（{dt.datetime.now():%H:%M:%S}）", fg=COLORS["ok"])
        self.update_status()

    def update_status(self) -> None:
        c = self.w.c
        now = dt.datetime.now()
        items = c.readiness()
        kicker, headline, sub, tone = c.home_summary(items, now)
        self.kicker.configure(text=kicker)
        self.clock.configure(text=f"現在 {day_label(now)} {now:%H:%M:%S}")
        self.headline.configure(text=headline)
        self.sub.configure(text=nbsp(sub))
        self.dot.itemconfigure(self.dot_item, fill=COLORS.get(tone, COLORS["muted"]))
        sleep_warn = c.sleep_warning(now)
        if sleep_warn:
            self.sleep_warn_label.configure(text=nbsp("⚠ " + sleep_warn))
            if not self.sleep_warn_frame.winfo_ismapped():
                self.sleep_warn_frame.pack(fill="x", padx=(40, 18), pady=(0, 14))
        elif self.sleep_warn_frame.winfo_ismapped():
            self.sleep_warn_frame.pack_forget()
        session_warn = c.session_warning()
        if session_warn:
            self.session_warn_label.configure(text=nbsp("⚠ " + session_warn))
            if not self.session_warn_frame.winfo_ismapped():
                self.session_warn_frame.pack(fill="x", padx=(40, 18), pady=(0, 14))
        elif self.session_warn_frame.winfo_ismapped():
            self.session_warn_frame.pack_forget()
        unsent_notice = c.unsent_photos_notice()
        if unsent_notice:
            self.unsent_photos_label.configure(text=nbsp("⚠ " + unsent_notice))
            if not self.unsent_photos_frame.winfo_ismapped():
                self.unsent_photos_frame.pack(fill="x", padx=(40, 18), pady=(0, 14))
        elif self.unsent_photos_frame.winfo_ismapped():
            self.unsent_photos_frame.pack_forget()
        c.retry_pending_finished_if_needed()
        self.menu.entryconfigure(self.cleanup_index, state="disabled" if c.in_session() else "normal")
        busy = h.STATUS.state in ("session", "cleaning")
        self.web_button.configure(text="予約を Web で見る" if busy else "貸し出す時間を決める（Web サイト）",
                                  style="TButton" if any(state == "ng" for _, state, _ in items) else "Primary.TButton")
        handoff = c.vd_handoff_state()
        if handoff is not None:
            self._vd_current_meta = handoff["meta_username"]
            self._vd_current_ready = handoff["ready"]
            ready_now = handoff["ready"]
            self.vd_card.configure(
                highlightbackground=COLORS["ok"] if ready_now else COLORS["warn"],
                highlightthickness=1 if ready_now else 2,
            )
            if ready_now:
                self.vd_badge.configure(text="✓ 準備済み · Virtual Desktop Streamer", fg=COLORS["ok"], bg=COLORS["bg"])
                self.vd_prompt.configure(
                    text=nbsp(f"次の人の Meta ユーザー名：{handoff['meta_username']}\nStreamer に設定済みです")
                )
                self.vd_copy_btn.configure(style="Card.TButton")
                if not self._vd_sending:
                    self.vd_ready_btn.configure(text="未確認に戻す", style="Card.TButton")
            else:
                self.vd_badge.configure(text="Streamer に設定してください", fg=COLORS["ink"], bg=COLORS["warn_bg"])
                self.vd_prompt.configure(text=nbsp(handoff["prompt"].replace("。", "。\n", 1)))
                self.vd_copy_btn.configure(style="Primary.TButton")
                if not self._vd_sending:
                    self.vd_ready_btn.configure(text="貼り終わった ✓", style="Primary.TButton")
            self.vd_name_label.configure(text=handoff["meta_username"])
            if handoff["over_limit"]:
                self.vd_limit.configure(text=nbsp("⚠ " + handoff["limit_note"]), fg=COLORS["ink"], bg=COLORS["warn_bg"])
            else:
                self.vd_limit.configure(text=nbsp(handoff["limit_note"]), fg=COLORS["muted"], bg=COLORS["card"])
            if not self.vd_card.winfo_ismapped():
                target = self.checks_card if self.checks_card.winfo_ismapped() else self.guard_card
                self.vd_card.pack(fill="x", padx=18, pady=(0, 12), before=target)
        elif self.vd_card.winfo_ismapped():
            self.vd_card.pack_forget()
            self._set_vd_msg("")
        if busy == bool(self.checks_card.winfo_ismapped()):
            if busy:
                self.checks_card.pack_forget()
            else:
                target = self.dedicated_card if self.dedicated_card.winfo_ismapped() else self.guard_card
                self.checks_card.pack(fill="x", padx=18, pady=(0, 12), before=target)
        if busy == bool(self.dedicated_card.winfo_ismapped()):
            if busy:
                self.dedicated_card.pack_forget()
            else:
                self.dedicated_card.pack(fill="x", padx=18, pady=(0, 12), before=self.guard_card)
        dedicated_on = c.is_dedicated_lending_user()
        if bool(self.dedicated_var.get()) != dedicated_on:
            self.dedicated_var.set(dedicated_on)
        if dedicated_on:
            status = c._browser_handler_status
            handler_ok = bool(status.get("ok"))
            status_text = str(status.get("status_text") or ("OK" if handler_ok else "未設定"))
            self.dedicated_badge.configure(
                text=f"ブラウザ遮断: オン / 既定アプリ: {status_text}",
                fg=COLORS["ok"] if handler_ok else COLORS["bad"],
            )
            http_s = "OK" if status.get("http_ok") else "未設定"
            https_s = "OK" if status.get("https_ok") else "未設定"
            self.dedicated_status_label.configure(
                text=f"HTTP: {http_s} / HTTPS: {https_s}（既定のアプリ）\n"
                + ("ブラウザの起動禁止: 有効" if c.browser_launch_block_active()
                   else "ブラウザの起動禁止: Windows の制限で未適用（既定のアプリで防ぎます）"),
                fg=COLORS["ok"] if handler_ok else COLORS["bad"],
            )
            if not self.dedicated_status_frame.winfo_ismapped():
                self.dedicated_status_frame.pack(fill="x", padx=18, pady=(0, 10))
        else:
            self.dedicated_badge.configure(text="オフ", fg=COLORS["muted"])
            if self.dedicated_status_frame.winfo_ismapped():
                self.dedicated_status_frame.pack_forget()
        self._ensure_check_rows(len(items))
        for idx, (wrap, mark, name, guide_btn, hint, sub_note) in enumerate(self.check_rows):
            if idx >= len(items):
                if wrap.winfo_ismapped():
                    wrap.pack_forget()
                continue
            if not wrap.winfo_ismapped():
                wrap.pack(fill="x")
            label, state, tip = items[idx]
            symbol, color = self.MARKS[state]
            mark.configure(text=symbol, fg=COLORS[color])
            name.configure(text=label)
            is_overlay_ng = label == STEAM_OVERLAY_LABEL and state == "ng"
            is_vd_touch_ng = label == VD_TOUCH_INPUT_LABEL and state == "ng"
            is_default_apps_ng = label == DEFAULT_APPS_LABEL and state == "ng"
            is_vd_videos_ng = label == VD_VIDEOS_PATH_LABEL and state == "ng"
            is_dup_agent_ng = label == DUPLICATE_AGENT_LABEL and state == "ng"
            if is_overlay_ng or is_vd_touch_ng or is_default_apps_ng:
                if is_overlay_ng:
                    guide_btn.configure(command=lambda: open_steam_overlay_guide(self.w.root, on_recheck=self.recheck_now))
                elif is_vd_touch_ng:
                    guide_btn.configure(
                        command=lambda: open_vd_touch_guide(
                            self.w.root, on_recheck=self.recheck_now, on_open_streamer=self.open_streamer
                        )
                    )
                else:
                    guide_btn.configure(
                        command=lambda: open_default_apps_guide(self.w.root, on_recheck=self.recheck_now)
                    )
                if not guide_btn.winfo_ismapped():
                    guide_btn.pack(side="right", padx=(8, 0), before=hint)
            elif guide_btn.winfo_ismapped():
                guide_btn.pack_forget()
            hint.configure(text="" if state == "ok" else tip, fg=COLORS["bad" if state == "ng" else "muted"])
            action = self.fix_action(label) if state == "ng" else None
            hint.configure(cursor="hand2" if action else "", font=self.w.font_small + (("underline",) if action else ()))
            hint.unbind("<Button-1>")
            if action:
                hint.bind("<Button-1>", lambda e, run=action: run())
            if is_overlay_ng:
                sub_note.configure(text=nbsp(f"※ {STEAM_OVERLAY_CHECKLIST_NOTE}"))
                if not sub_note.winfo_ismapped():
                    sub_note.pack(fill="x", padx=(40, 18), pady=(0, 4))
            elif is_vd_touch_ng:
                sub_note.configure(text=nbsp("※ オフにしたら VD Streamer を閉じずにそのままでも反映されます"))
                if not sub_note.winfo_ismapped():
                    sub_note.pack(fill="x", padx=(40, 18), pady=(0, 4))
            elif is_default_apps_ng:
                status = c._browser_handler_status
                http_s = "OK" if status.get("http_ok") else "未設定"
                https_s = "OK" if status.get("https_ok") else "未設定"
                sub_note.configure(
                    text=nbsp(
                        f"※ HTTP: {http_s} / HTTPS: {https_s}。"
                        "設定 → アプリ → 既定のアプリ で両方に「Geaspec (ブラウザは使えません)」を選んでください"
                    )
                )
                if not sub_note.winfo_ismapped():
                    sub_note.pack(fill="x", padx=(40, 18), pady=(0, 4))
            elif is_vd_videos_ng:
                sub_note.configure(
                    text=nbsp("※ VD Streamer の OPTIONS → Videos → Change location... で空のフォルダに変えてください（Agent は VD 設定を書き換えません）")
                )
                if not sub_note.winfo_ismapped():
                    sub_note.pack(fill="x", padx=(40, 18), pady=(0, 4))
            elif is_dup_agent_ng:
                sub_note.configure(
                    text=nbsp("※ 普段のユーザー側をサインアウトし、普段のユーザーの Geaspec Agent をアンインストールしてください")
                )
                if not sub_note.winfo_ismapped():
                    sub_note.pack(fill="x", padx=(40, 18), pady=(0, 4))
            elif sub_note.winfo_ismapped():
                sub_note.pack_forget()
        all_ok = all(state == "ok" for _, state, _ in items)
        opened = (not all_ok) if self.check_open is None else self.check_open
        arrow = "▾" if opened else "▸"
        if all_ok:
            self.check_head.configure(text=f"{arrow} 貸し出しの準備：すべて OK（{len(items)} 項目）", fg=COLORS["ok"])
        else:
            ng = sum(state == "ng" for _, state, _ in items)
            wait = sum(state == "wait" for _, state, _ in items)
            parts = ([f"要対応 {ng} 件"] if ng else []) + ([f"確認中 {wait} 件"] if wait else [])
            self.check_head.configure(text=f"{arrow} 貸し出しの準備：{'・'.join(parts)}",
                                      fg=COLORS["bad"] if ng else COLORS["ink"])
        if opened != self.check_body.winfo_ismapped():
            if opened:
                self.check_body.pack(fill="x")
            else:
                self.check_body.pack_forget()

    def _set_vd_msg(self, text: str, tone: str = "muted") -> None:
        self.vd_msg.configure(text=nbsp(text) if text else "", fg=COLORS.get(tone, COLORS["muted"]))
        if text:
            if not self.vd_msg.winfo_ismapped():
                self.vd_msg.pack(fill="x", padx=18, pady=(0, 6), before=self.vd_limit)
        elif self.vd_msg.winfo_ismapped():
            self.vd_msg.pack_forget()

    def copy_meta_username(self) -> None:
        name = self._vd_current_meta
        if not name:
            return
        try:
            self.w.root.clipboard_clear()
            self.w.root.clipboard_append(name)
            self.w.root.update_idletasks()
        except self.w.tk.TclError:
            self._set_vd_msg("コピーできませんでした。上の名前を手で選択してください", "bad")
            return
        self.vd_copy_btn.configure(text="コピーしました ✓")
        self._set_vd_msg(
            "コピーしました。Virtual Desktop Streamer の「Oculus/Meta Username(s)」に貼って SAVE を押してください",
            "ok",
        )
        if self._vd_copy_reset_id is not None:
            try:
                self.w.root.after_cancel(self._vd_copy_reset_id)
            except self.w.tk.TclError:
                pass
        self._vd_copy_reset_id = self.w.root.after(2500, self._reset_copy_button)

    def _reset_copy_button(self) -> None:
        self._vd_copy_reset_id = None
        if self.vd_copy_btn.winfo_exists():
            self.vd_copy_btn.configure(text="コピー")

    def toggle_vd_ready(self) -> None:
        if self._vd_sending:
            return
        target = not self._vd_current_ready
        self._vd_sending = True
        self.vd_ready_btn.state(["disabled"])
        self.vd_ready_btn.configure(text="送信中…")
        self._set_vd_msg("")

        def done(error, exc) -> None:
            self._vd_sending = False
            if not self.frame.winfo_exists():
                return
            self.vd_ready_btn.state(["!disabled"])
            err = str(exc) if exc else error
            if err:
                self._set_vd_msg(err, "bad")
            else:
                self._set_vd_msg(
                    "サーバーに「準備済み」を送りました" if target else "準備済みを解除しました",
                    "ok" if target else "muted",
                )
            self.update_status()

        self.w.run_async(lambda: self.w.c.mark_next_vd_ready(target), done)

    def open_streamer(self) -> None:
        err = self.w.c.open_streamer()
        if err:
            self._set_vd_msg(err, "bad")
        else:
            self._set_vd_msg(
                "Virtual Desktop Streamer を開きました。「Oculus/Meta Username(s)」に貼って SAVE を押してください",
                "muted",
            )

    def toggle_dedicated_user(self) -> None:
        from tkinter import messagebox

        want = bool(self.dedicated_var.get())
        if self.w.c.in_session():
            self.dedicated_var.set(self.w.c.is_dedicated_lending_user())
            messagebox.showinfo(
                DEDICATED_USER_SWITCH_LABEL,
                "利用中は切り替えられません。終わってから変更してください。",
                parent=self.w.root,
            )
            return
        err = self.w.c.set_dedicated_lending_user(want)
        if err:
            self.dedicated_var.set(self.w.c.is_dedicated_lending_user())
            messagebox.showwarning(DEDICATED_USER_SWITCH_LABEL, err, parent=self.w.root)
            return
        self.update_status()
        if not want and self.w.c.browser_launch_block_active():
            messagebox.showwarning(
                DEDICATED_USER_SWITCH_LABEL,
                "ブラウザの起動禁止は管理者が設定したものが残っていて、このユーザーでは解除できません。",
                parent=self.w.root,
            )
        status = self.w.c.browser_handler_status()
        if want and not status.get("ok"):
            open_default_apps_guide(self.w.root, on_recheck=self.recheck_now)
        elif not want and (status.get("http_ok") or status.get("https_ok")):
            messagebox.showinfo(
                DEDICATED_USER_SWITCH_LABEL,
                "ブラウザ遮断をオフにしました。\n"
                "ブラウザを再び使う場合は、Windows の「設定 → アプリ → 既定のアプリ」で HTTP / HTTPS を Edge や Chrome に戻してください。",
                parent=self.w.root,
            )

    def fix_action(self, label: str):
        """その行で直せるもの (押すと開く)。"""
        if label.startswith("貸し出し用の標準ユーザー"):
            return lambda: open_user_settings(self.w.root)
        if label.startswith("貸し出し専用の Steam"):
            return lambda: open_steam_account(self.w.root, self.w.c, self.update_status)
        if label == STEAM_OVERLAY_LABEL:
            return lambda: open_steam_overlay_guide(self.w.root, on_recheck=self.recheck_now)
        if label == VD_TOUCH_INPUT_LABEL:
            return lambda: open_vd_touch_guide(
                self.w.root, on_recheck=self.recheck_now, on_open_streamer=self.open_streamer
            )
        if label == VD_VIDEOS_PATH_LABEL:
            issue = self.w.c.vd_videos_issue()
            if issue:
                other_user, raw_path = issue
                return lambda u=other_user, p=raw_path: open_vd_videos_guide(
                    self.w.root, u, p, on_recheck=self.recheck_now, on_open_streamer=self.open_streamer
                )
            return self.open_streamer
        if label == DEFAULT_APPS_LABEL:
            return lambda: open_default_apps_guide(self.w.root, on_recheck=self.recheck_now)
        if label.startswith("VRChat"):
            return lambda: open_uri("steam://store/438100")
        return None

    def toggle_checks(self) -> None:
        shown = bool(self.check_body.winfo_ismapped())
        self.check_open = not shown
        self.update_status()

    def show_guard(self) -> None:
        self.guard_head.configure(text=("▾ " if self.guard_open else "▸ ") + "貸し出し中のあなたの PC の守り方")
        if self.guard_open:
            self.guard_body.pack(fill="x")
        else:
            self.guard_body.pack_forget()

    def toggle_guard(self) -> None:
        self.guard_open = not self.guard_open
        self.show_guard()

    def append_log(self, lines: list[str]) -> None:
        if not lines:
            return
        self.log_text.configure(state="normal")
        self.log_text.insert("end", "\n".join(lines) + "\n")
        excess = int(self.log_text.index("end-1c").split(".")[0]) - AgentWindow.MAX_LOG_LINES
        if excess > 0:
            self.log_text.delete("1.0", f"{excess + 1}.0")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def showing_log(self) -> bool:
        return bool(self.log_frame.winfo_ismapped())

    def toggle_log(self) -> None:
        """ホームと動きの記録を切り替える (ウィンドウは増やさない)。"""
        if self.log_frame.winfo_ismapped():
            self.log_frame.pack_forget()
            self.main.pack(fill="both", expand=True)
            self.menu.entryconfigure(self.log_index, label="動きの記録")
        else:
            self.main.pack_forget()
            self.log_frame.pack(fill="both", expand=True, padx=18, pady=(0, 4))
            self.menu.entryconfigure(self.log_index, label="ホームに戻る")
            self.log_text.see("end")

    def relogin(self) -> None:
        from tkinter import messagebox

        if self.w.c.in_session():
            messagebox.showinfo("ログインし直す", "利用中はログインし直せません。終わってからもう一度押してください。", parent=self.w.root)
            return
        self.w.show_setup(step=0)


class SettingsDialog:
    """詳しい設定。ふつうは使わない (運営に言われたときだけ)。"""

    def __init__(self, window: AgentWindow) -> None:
        tk = window.tk
        from tkinter import ttk

        self.w = window
        top = self.top = tk.Toplevel(window.root)
        top.title("詳しい設定")
        top.configure(bg=COLORS["bg"])
        top.transient(window.root)
        top.resizable(False, False)
        body = tk.Frame(top, bg=COLORS["bg"])
        body.pack(fill="both", expand=True, padx=20, pady=16)
        tk.Label(
            body, text="ふつうはログインするだけで大丈夫です。運営に言われたときだけ、ここに入力してください。",
            font=window.font, bg=COLORS["bg"], fg=COLORS["muted"],
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 12))

        c = window.c
        self.server = tk.StringVar(value=c.server)
        self.token = tk.StringVar(value=c.token)
        self.vpn = tk.StringVar(value=c.config.get("vpn_interface", ""))
        self.launch_first = tk.StringVar(value="; ".join(c.config.get("launch_first", [])))
        fields = [
            ("予約サイトのアドレス", self.server, ""),
            ("合言葉（pcvr_ か geaspec1: で始まる文字）", self.token, "•"),
            ("VPN の名前（使っていなければ空のまま）", self.vpn, ""),
            ("SteamVR より先に起動するもの（内蔵 GPU の PC は ALVR Dashboard のパス。複数は ; で区切る）",
             self.launch_first, ""),
        ]
        self.entries = []
        for i, (label, var, show) in enumerate(fields, start=1):
            tk.Label(body, text=label, font=window.font_bold, bg=COLORS["bg"], fg=COLORS["ink"]).grid(
                row=i * 2 - 1, column=0, columnspan=2, sticky="w"
            )
            entry = ttk.Entry(body, textvariable=var, width=52, font=window.font, show=show)
            entry.grid(row=i * 2, column=0, columnspan=2, sticky="we", pady=(2, 10))
            self.entries.append(entry)
        self.ai_share = tk.BooleanVar(value=bool(c.config.get("ai_share", False)))
        ttk.Checkbutton(
            body, variable=self.ai_share,
            text="この PC の AI（Ollama）を Geaspec AI に貸す（試作）",
        ).grid(row=9, column=0, columnspan=2, sticky="w", pady=(0, 4))
        buttons = tk.Frame(body, bg=COLORS["bg"])
        buttons.grid(row=10, column=0, columnspan=2, sticky="e", pady=(8, 0))
        ttk.Button(buttons, text="キャンセル", command=top.destroy).pack(side="right")
        ttk.Button(buttons, text="保存", style="Primary.TButton", command=self.save).pack(side="right", padx=(0, 8))
        place_center(top, over=window.root)
        top.grab_set()

    def save(self) -> None:
        from tkinter import messagebox

        error = self.w.c.save_settings(self.server.get(), self.token.get(), self.vpn.get(), self.ai_share.get(),
                                       self.launch_first.get())
        if error:
            messagebox.showwarning("詳しい設定", error, parent=self.top)
            return
        self.top.destroy()
        h.log.info("詳しい設定を保存しました")
        self.w.show_start_page()


# ---------------------------------------------------------------------------


WINDOW_TITLE = f"Geaspec Agent {h.AGENT_VERSION}"


def acquire_single_instance() -> bool:
    """二重起動すると予約を二重に処理してしまうので、1 つだけにする。"""
    if sys.platform != "win32":
        return True
    import ctypes

    handle = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\GeaspecAgent")
    acquire_single_instance.handle = handle  # GC されないよう保持
    return ctypes.windll.kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS


URL_SCHEME_KEY = r"Software\Classes\geaspec"


def url_protocol_command(executable: str, script: str) -> str:
    """geaspec://open で開くときのコマンド。黒い窓が出ないよう、あれば pythonw.exe を使う。"""
    exe = Path(executable)
    windowed = exe.with_name("pythonw.exe")
    if exe.name.lower() == "python.exe" and windowed.exists():
        exe = windowed
    return f'"{exe}" "{script}" "%1"'


def register_url_protocol() -> None:
    """説明ページの「アプリに戻る」(geaspec://open) で開けるようにする。

    インストーラーも登録するが、zip で入れた人や古い版から上げた人のために、起動するたびに今の場所で登録し直す。
    """
    if sys.platform != "win32":
        return
    import winreg

    command = url_protocol_command(sys.executable, str(Path(__file__).resolve()))
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, URL_SCHEME_KEY) as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, "URL:Geaspec")
            winreg.SetValueEx(key, "URL Protocol", 0, winreg.REG_SZ, "")
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, URL_SCHEME_KEY + r"\shell\open\command") as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, command)
    except OSError as exc:
        h.log.warning("geaspec:// の登録に失敗しました: %s", exc)


def find_agent_window() -> int:
    """開いている Agent のウィンドウを探す。版が違っても見つかるよう、タイトルの頭で探す。"""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    hwnd = user32.FindWindowW(None, WINDOW_TITLE)
    if hwnd:
        return hwnd
    found: list[int] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(handle, _lparam):
        buffer = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(handle, buffer, 256)
        if buffer.value.startswith("Geaspec Agent ") and user32.IsWindowVisible(handle):
            found.append(handle)
            return False
        return True

    user32.EnumWindows(visit, 0)
    if found:
        return found[0]
    hidden: list[int] = []  # アイコンだけで動いているとき (ウィンドウを隠している)

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit_hidden(handle, _lparam):
        buffer = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(handle, buffer, 256)
        if buffer.value.startswith("Geaspec Agent "):
            hidden.append(handle)
            return False
        return True

    user32.EnumWindows(visit_hidden, 0)
    return hidden[0] if hidden else 0


def bring_existing_window_to_front() -> bool:
    """もう開いているウィンドウを前に出す。説明ページの「アプリに戻る」(geaspec://open) から開かれたときに使う。

    Windows はほかのアプリが勝手に前へ出るのを止めるので、いま前にあるウィンドウの入力に一時的に相乗りしてから前に出す。
    """
    if sys.platform != "win32":
        return False
    import ctypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    hwnd = find_agent_window()
    if not hwnd:
        return False
    user32.ShowWindow(hwnd, 9 if user32.IsIconic(hwnd) else 5)  # SW_RESTORE / SW_SHOW
    current = kernel32.GetCurrentThreadId()
    foreground = user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), None)
    attached = bool(foreground) and foreground != current and bool(user32.AttachThreadInput(foreground, current, True))
    try:
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    finally:
        if attached:
            user32.AttachThreadInput(foreground, current, False)
    if user32.GetForegroundWindow() != hwnd:
        user32.FlashWindow(hwnd, True)  # それでも前に出せなければ、タスクバーで光らせて知らせる
    return True


def main() -> int:
    if not acquire_single_instance():
        if bring_existing_window_to_front():
            return 0
        import tkinter as tk
        from tkinter import messagebox

        root = tk.Tk()
        root.withdraw()
        messagebox.showinfo("Geaspec Agent", "Geaspec Agent はすでに起動しています。画面右下のアイコンを確認してください。")
        return 0
    if sys.platform == "win32":
        # 異なる DPI のモニター混在 (本体 150% + VD 仮想モニター 100% 等) でも覆いにすき間を作らない
        ll.enable_per_monitor_dpi_awareness()
    controller = AgentController()
    h.setup_logging(controller.home, dry_run=False)
    for problem in h.recover_lockdown(controller.home):
        h.log.warning("起動時のデスクトップ回復で問題: %s", problem)
    register_url_protocol()
    controller.sync_dedicated_user_registration()
    log_queue: "queue.Queue[str]" = queue.Queue()
    h.log.addHandler(QueueLogHandler(log_queue))
    h.log.info("Geaspec Agent %s を起動しました", h.AGENT_VERSION)
    window = AgentWindow(controller, log_queue)
    # 準備が終わっていれば、ウィンドウは出さずにアイコンだけで動く (「アプリに戻る」から開いたときは出す)
    opened_by_link = any(arg.startswith("geaspec:") for arg in sys.argv[1:])
    if window.tray.active and window.home is not None and not opened_by_link:
        window.root.withdraw()
    try:
        window.root.mainloop()
    finally:
        controller.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
