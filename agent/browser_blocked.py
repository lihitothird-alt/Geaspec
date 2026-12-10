"""貸し出し専用ユーザー向け HTTP / HTTPS ハンドラー。

ブラウザの代わりに起動し、短い案内メッセージだけを出してすぐ終了する。
URL を開いたり、ブラウザを起動したり、引数の URL を保存したりは一切しない。
"""

from __future__ import annotations

import sys

TITLE = "Geaspec (ブラウザは使えません)"
MESSAGE = "このユーザーは貸し出し専用のため、ブラウザは使えません。"
AUTO_CLOSE_MS = 6000
MUTEX_NAME = "Local\\GeaspecBrowserBlocked"
ERROR_ALREADY_EXISTS = 183


def _acquire_mutex() -> tuple[bool, object | None]:
    """連打で小さな案内窓が大量に積み上がらないよう、1 つだけ表示する。"""
    if sys.platform != "win32":
        return True, None
    try:
        import ctypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = k32.CreateMutexW(None, False, MUTEX_NAME)
        if not handle:
            return True, None
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            k32.CloseHandle(handle)
            return False, None
        return True, (k32, handle)
    except Exception:  # noqa: BLE001 - 表示自体は止めない
        return True, None


def _release_mutex(token: object | None) -> None:
    if token is None:
        return
    try:
        k32, handle = token  # type: ignore[misc]
        k32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        pass


def show_blocked_message(
    title: str = TITLE,
    message: str = MESSAGE,
    *,
    auto_close_ms: int = AUTO_CLOSE_MS,
) -> None:
    """短い案内メッセージを出して終了する。"""
    try:
        import tkinter as tk
        from tkinter import ttk

        root = tk.Tk()
        root.title(title)
        root.resizable(False, False)
        root.configure(bg="#f1f5f9")
        body = tk.Frame(root, bg="#f1f5f9", padx=22, pady=18)
        body.pack(fill="both", expand=True)
        tk.Label(
            body,
            text=message,
            bg="#f1f5f9",
            fg="#2f3537",
            justify="left",
            wraplength=360,
        ).pack(anchor="w")
        btn = ttk.Button(body, text="OK", command=root.destroy)
        btn.pack(anchor="e", pady=(14, 0))
        btn.focus_set()
        root.bind("<Return>", lambda _e: root.destroy())
        root.bind("<Escape>", lambda _e: root.destroy())
        root.update_idletasks()
        w, hgt = root.winfo_reqwidth(), root.winfo_reqheight()
        x = max(0, (root.winfo_screenwidth() - w) // 2)
        y = max(0, (root.winfo_screenheight() - hgt) // 2 - 20)
        root.geometry(f"+{x}+{y}")
        if auto_close_ms > 0:
            root.after(auto_close_ms, root.destroy)
        root.mainloop()
        return
    except Exception:  # noqa: BLE001 - tkinter が使えないときだけ Win32 API へ
        pass

    if sys.platform == "win32":
        try:
            import ctypes

            MB_OK = 0x00000000
            MB_ICONINFORMATION = 0x00000040
            ctypes.windll.user32.MessageBoxW(0, message, title, MB_OK | MB_ICONINFORMATION)
        except Exception:  # noqa: BLE001
            pass


def main(_argv: list[str] | None = None) -> int:
    acquired, token = _acquire_mutex()
    if not acquired:
        return 0
    try:
        show_blocked_message()
    finally:
        _release_mutex(token)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
