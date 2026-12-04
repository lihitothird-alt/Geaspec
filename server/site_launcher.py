"""Geaspec の予約サイトを、自分の Windows PC で動かしてインターネットに公開する。

「GeaspecSite.cmd」をダブルクリックすると、これが動く。

1. はじめてのときだけ、管理者のメールアドレスなどを聞いて保存する
2. 予約サイトを起動し、準備ができたらブラウザで開く (この黒い画面を閉じるとサイトも止まる)
3. Tailscale Funnel でこの PC のサイトを https://<PC名>.<tailnet>.ts.net として公開する

データ (予約・アカウント・写真) はアプリのフォルダではなく
%LocalAppData%\\GeaspecSite に置くので、新しい版に入れ替えても消えない。
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import webbrowser
from pathlib import Path

PORT = 8000
FIRST_WAIT_SEC = 60
LONG_WAIT_SEC = 600
HERE = Path(__file__).resolve().parent
# 動かしている Cloudflare のトンネル (新しい版に入れ替えるときに止める)
TUNNELS: list = []
TAILSCALE_PATHS = (r"C:\Program Files\Tailscale\tailscale.exe", r"C:\Program Files (x86)\Tailscale\tailscale.exe")


def listen_port() -> int:
    raw = os.environ.get("GEASPEC_PORT", "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else PORT


def app_env(config: dict | None = None) -> str:
    raw = os.environ.get("APP_ENV") or str((config or {}).get("app_env") or "production")
    return raw.strip().lower() or "production"


def is_staging(config: dict | None = None) -> bool:
    return app_env(config) not in ("", "production", "prod")


def default_production_data_dirs() -> list[Path]:
    """本番用の既定データフォルダ一覧。"""
    candidates = [Path.home() / "GeaspecSite"]
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        candidates.append(Path(local_app) / "GeaspecSite")
    dirs: list[Path] = []
    for p in candidates:
        try:
            dirs.append(p.resolve())
        except OSError:
            continue
    return dirs


def is_production_data_dir(path: Path) -> bool:
    """指定フォルダが本番のデータフォルダ (GeaspecSite) と同じかその配下・親なら True。"""
    resolved = path.resolve()
    for prod in default_production_data_dirs():
        if resolved == prod or prod in resolved.parents or resolved in prod.parents:
            return True
    return False


def validate_staging_launch(config: dict | None = None) -> str | None:
    """staging 起動時の安全チェック。問題があれば理由メッセージを返し、問題なければ None。"""
    if not is_staging(config):
        return None
    custom_dir = os.environ.get("GEASPEC_DATA_DIR", "").strip()
    if not custom_dir:
        return (
            "テスト環境 (APP_ENV=staging) では GEASPEC_DATA_DIR に本番とは別のフォルダを指定してください "
            "（手元での起動は `python server/staging.py` を推奨）。"
        )
    if is_production_data_dir(Path(custom_dir)):
        return f"テスト環境では本番のデータフォルダ ({custom_dir}) は使えません。"
    if listen_port() == PORT:
        return f"テスト環境では本番と同じポート ({PORT}) は使えません。GEASPEC_PORT=8001 などを指定してください。"
    return None


def data_dir() -> Path:
    custom = os.environ.get("GEASPEC_DATA_DIR", "").strip()
    if custom:
        return Path(custom)
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "GeaspecSite"


def load_config(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def public_site(config: dict) -> bool:
    """だれでもサイトを開ける。設定ファイルに "public": false と書くと、招待した人 (リンクか合言葉) だけに戻る。"""
    return config.get("public", True) is not False


def invite_mode(config: dict) -> bool:
    """Discord ボットがあれば、ボットが本人専用リンクを渡す (Meta ユーザー名とスレッドを引き継ぐため)。

    公開していないときは、このリンクを開いた人だけがサイトに入れる ("invite_only": false で合言葉に戻す)。
    """
    return (bool(str(config.get("discord_token") or "").strip()) and bool(config.get("secret_key"))
            and (public_site(config) or config.get("invite_only", True) is not False))


def site_gate(config: dict) -> tuple[str, bool]:
    """サイトの入口 (合言葉, 招待リンクの人だけか)。公開していれば、どちらもなし。"""
    if public_site(config):
        return "", False
    if invite_mode(config):
        return "", True
    return str(config.get("site_password") or ""), False


def clean_domain(raw: str) -> str:
    """「https://geaspec.com/」のように入れられても「geaspec.com」にする。"""
    raw = raw.strip().lower()
    for prefix in ("https://", "http://"):
        raw = raw.removeprefix(prefix)
    return raw.split("/")[0]


def public_url(config: dict, funnel_address: str) -> str:
    """ほかの人に伝えるサイトのアドレス。自分のドメインがあればそれ、なければ Tailscale のアドレス。"""
    if is_staging(config):
        domain = clean_domain(str(config.get("staging_domain") or ""))
        return f"https://{domain}" if domain else funnel_address
    domain = str(config.get("domain") or "")
    return f"https://{domain}" if domain else funnel_address


def ask_first_settings(config: dict, input_fn=input, interactive: bool | None = None) -> dict:
    """はじめてのときだけ聞く。決まっているものは聞かない。

    interactive が False (クラウドのサーバーで自動で起動したとき) は、あとから足した質問は聞かない。
    """
    config = dict(config)
    if interactive is None:
        interactive = input_fn is not input or sys.stdin.isatty()
    config.setdefault("secret_key", secrets.token_hex(32))
    while "@" not in config.get("admin_email", ""):
        print()
        print("管理者（運営）のメールアドレスを入れてください。")
        print("このメールアドレスでサイトに登録すると「管理」画面が使えます。")
        config["admin_email"] = input_fn("メールアドレス: ").strip()
    if "site_password" not in config and not public_site(config) and not invite_mode(config):
        print()
        print("サイトの合言葉を決めてください。知っている人だけがサイトを見られるようになります。")
        print("（合言葉なしで公開する場合は、何も入れずに Enter）")
        config["site_password"] = input_fn("合言葉: ").strip()
    if "mail_user" not in config:
        print()
        print("予約が入ったときなどに、お知らせメールを送れます。送り元にする Gmail アドレスを入れてください。")
        print("（メールを送らない場合は、何も入れずに Enter。あとで設定ファイルを消すと、もう一度聞きます）")
        config["mail_user"] = input_fn("Gmail アドレス: ").strip()
        config["mail_password"] = ""
        if config["mail_user"]:
            print()
            print("Gmail の「アプリ パスワード」(16 文字) を入れてください。ふだんのパスワードではありません。")
            print("作り方: https://myaccount.google.com/apppasswords を開き、名前に Geaspec と入れて「作成」を押す")
            print("（2 段階認証をオンにしていないと、このページは使えません）")
            config["mail_password"] = input_fn("アプリ パスワード: ").replace(" ", "").strip()
    if "discord_token" not in config:
        print()
        print("テスター用の Discord ボットを使えます（テスターが Discord のボタンでテストを進め、記録が自動でたまります）。")
        print("ボットのトークンを入れてください。作り方は README の「テスター用 Discord ボット」にあります。")
        print("（使わない場合は、何も入れずに Enter）")
        config["discord_token"] = input_fn("Discord ボットのトークン: ").strip()
    if "domain" not in config and interactive:
        print()
        print("自分のドメイン（例: geaspec.com）でサイトを公開できます。Cloudflare で買ったドメインを入れてください。")
        print("Cloudflare の東京の入り口から届くので、速く開けます。（まだない場合は、何も入れずに Enter。次の起動でまた聞きます）")
        domain = clean_domain(input_fn("ドメイン: "))
        if domain:
            config["domain"] = domain
    config.setdefault("payment_providers", "fake")
    return config


def find_tailscale() -> str | None:
    found = shutil.which("tailscale")
    if found:
        return found
    return next((p for p in TAILSCALE_PATHS if Path(p).exists()), None)


def public_address(status: dict) -> str:
    """`tailscale status --json` から、この PC の公開アドレス (https://名前.ts.net) を作る。"""
    name = str((status.get("Self") or {}).get("DNSName") or "").rstrip(".")
    return f"https://{name}" if name else ""


def tailscale_status(tailscale: str) -> dict:
    try:
        out = subprocess.run([tailscale, "status", "--json"], capture_output=True, text=True, timeout=20, check=False)
        data = json.loads(out.stdout or "{}")
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def tailscale_running(status: dict) -> bool:
    """Tailscale がつながっているか (アプリでオフにしていると Stopped になる)。"""
    return status.get("BackendState") == "Running"


def start_funnel(tailscale: str, port: int | None = None) -> bool:
    """この PC のポートをインターネットに公開する。初回は Tailscale がブラウザで許可を求めることがある。"""
    target_port = port or listen_port()
    print()
    print("Tailscale Funnel でサイトを公開します…")
    print("（はじめてのときは下にリンクが出ます。ブラウザで開いて「許可」を押すと続きます）")
    try:
        result = subprocess.run([tailscale, "funnel", "--bg", str(target_port)], timeout=600, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"公開できませんでした: {exc}")
        return False
    return result.returncode == 0


def site_environment(config: dict, address: str, data: Path, vr_address: str = "") -> dict[str, str]:
    password, invite_only = site_gate(config)
    port = listen_port()
    env_name = app_env(config)
    staging = env_name not in ("", "production", "prod")
    env = {
        "APP_ENV": env_name,
        "SECRET_KEY": config["secret_key"],
        "ADMIN_EMAILS": config["admin_email"],
        "SITE_PASSWORD": password,
        "INVITE_ONLY": "1" if invite_only else "0",
        "PAYMENT_PROVIDERS": config.get("payment_providers", "fake"),
        "DATABASE_URL": f"sqlite:///{(data / 'geaspec.db').as_posix()}",
        "MEDIA_DIR": str(data / "media"),
        # テストの記録は Discord ボットと同じファイル。予約ページで進めたテストも、ボットの集計に入る
        "TESTER_DB": str(data / "tester_bot.db"),
        "BASE_URL": address or f"http://localhost:{port}",
        # Geaspec VR を別の住所で見せる (Cloudflare につなげたときだけ)
        "VR_BASE_URL": vr_address,
        # テスト環境では SMTP を渡さない (app/mail.py 側でも二重に止める)
        "SMTP_USER": "" if staging else config.get("mail_user", ""),
        "SMTP_PASSWORD": "" if staging else config.get("mail_password", ""),
    }
    # Stripe・PayPal・Tailscale API などの鍵は、設定ファイルの "env" にそのまま書けば渡す
    extra = config.get("env")
    if isinstance(extra, dict):
        env.update({str(k): str(v) for k, v in extra.items()})
    if staging:
        env["APP_ENV"] = env_name
        env["PAYMENT_PROVIDERS"] = "fake"
        env["VR_BASE_URL"] = ""
        for blocked in (
            "SMTP_USER",
            "SMTP_PASSWORD",
            "STRIPE_SECRET_KEY",
            "STRIPE_WEBHOOK_SECRET",
            "PAYPAL_CLIENT_ID",
            "PAYPAL_CLIENT_SECRET",
            "TAILSCALE_API_KEY",
        ):
            env[blocked] = ""
    return env


def port_in_use(port: int) -> bool:
    import socket

    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def wait_until_ready(port: int, timeout: float = 60.0) -> bool:
    """サイトが返事をするようになるまで待つ (ブラウザを開くのが早すぎると「接続できません」になるため)。"""
    import socket
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return True
        except OSError:
            time.sleep(0.5)
    return False


# Geaspec VR を見せる別の住所 (例: vr.geaspec.com)。Cloudflare につなげたときだけ入る
VR_DOMAIN: list[str] = []


def vr_domain_for(config: dict) -> str:
    """VR の住所。設定の "vr_subdomain" (ふだんは "vr") を自分のドメインの前に付ける。空にすると分けない。"""
    domain = str(config.get("domain") or "")
    sub = str(config.get("vr_subdomain", "vr") or "").strip(".")
    return f"{sub}.{domain}" if domain and sub else ""


def tunnel_name_for(config: dict) -> str:
    """Cloudflare トンネル名。テスト環境は本番の geaspec-site と分ける。"""
    custom = str(config.get("tunnel_name") or "").strip()
    if custom:
        return custom
    env_name = app_env(config)
    return f"geaspec-site-{env_name}" if env_name not in ("", "production", "prod") else "geaspec-site"


PRODUCTION_DOMAINS = frozenset({"geaspec.com", "vr.geaspec.com", "www.geaspec.com"})


def cloudflare_domain_for(config: dict) -> str:
    """Cloudflare で公開するドメイン。staging では本番の domain は使わず staging_domain のみ許可する。"""
    if is_staging(config):
        domain = clean_domain(str(config.get("staging_domain") or ""))
        if not domain or domain in PRODUCTION_DOMAINS:
            return ""
        return domain
    return clean_domain(str(config.get("domain") or ""))


def prepare_cloudflare(config: dict, data: Path):
    """自分のドメインがあれば、Cloudflare のトンネルを用意する。用意できたら cloudflared の場所を返す。

    サイトを起動する前に確かめる。用意できなかったときは、自分のドメインのリンクを配らない (開けないため)。
    """
    domain = cloudflare_domain_for(config)
    if not domain:
        if is_staging(config):
            print("テスト環境のため、本番ドメインの Cloudflare トンネルは起動しません（staging_domain 未設定）。")
        else:
            print("自分のドメインは設定されていません（次の起動で「ドメイン」と聞かれたら、geaspec.com のように入れてください）。")
        return None
    import cloudflare_tunnel as cf

    print(f"Cloudflare で https://{domain} に公開する準備をしています…")
    exe = cf.find_cloudflared(data)
    if exe is None or not cf.ensure_tunnel(exe, data, domain, tunnel_name=tunnel_name_for(config)):
        print(f"【注意】https://{domain} に公開できませんでした。しばらくは前のアドレスで動かします。")
        print_diagnosis(data, domain, exe)
        return None
    VR_DOMAIN.clear()
    if not is_staging(config):
        vr = vr_domain_for(config)
        if vr:
            if cf.route_dns(exe, data, vr):
                VR_DOMAIN.append(vr)
            else:
                print(f"【注意】https://{vr} をつなげませんでした。Geaspec VR は https://{domain}/vrchat で見せます。")
    return exe


def print_diagnosis(data: Path, domain: str, exe) -> None:
    import cloudflare_tunnel as cf

    print()
    for line in cf.diagnose(data, domain, exe):
        print(" " + line)
    print(f" （この内容は {cf.tunnel_dir(data) / 'diagnosis.txt'} にも保存しました。写真かファイルを運営（開発）に送ってください）")


def start_cloudflare(config: dict, data: Path, exe) -> bool:
    if exe is None:
        return False
    domain = cloudflare_domain_for(config)
    if not domain:
        return False
    import cloudflare_tunnel as cf

    # staging では taskkill による本番 cloudflared.exe の巻き込み停止を防ぐ
    if not is_staging(config):
        cf.stop_leftovers(exe)
    extra = () if is_staging(config) else tuple(VR_DOMAIN)
    proc = cf.start_tunnel(exe, data, domain, listen_port(), extra_hosts=extra)
    if proc is not None:
        TUNNELS.append(proc)
    return proc is not None


def reachable(url: str, attempts: int = 12, wait: float = 5.0) -> bool:
    """インターネット側から、本当にサイトが開けるか確かめる (トンネルがつながるまで少し待つ)。"""
    import time
    import urllib.request

    for _ in range(attempts):
        try:
            with urllib.request.urlopen(f"{url}/healthz", timeout=10) as r:  # noqa: S310 - 自分のサイトだけ
                if r.status == 200:
                    return True
        except OSError:
            pass
        time.sleep(wait)
    return False


def after_start(tailscale: str | None, address: str, data: Path, bot_on: bool = False,
                config: dict | None = None, cloudflared=None, open_browser: bool = True) -> None:
    """サイトが動き出してから行うこと: ブラウザを開き、インターネットに公開する。

    公開の許可 (はじめの 1 回だけ) を待っている間も、この PC ではサイトを使えるようにする。
    """
    port = listen_port()
    # 新しい版をはじめて起動したときは、Windows のウイルス検査などで数分かかることがある。すぐにあきらめない
    if not wait_until_ready(port, FIRST_WAIT_SEC):
        print("サイトの起動に時間がかかっています。もう少し待ちます（はじめて起動したときは数分かかることがあります）…")
        if not wait_until_ready(port, LONG_WAIT_SEC):
            print("サイトを起動できませんでした。この画面の写真を運営に送ってください。")
            return
        print("サイトが起動しました。")
    # Linux はクラウドのサーバー (画面がない) で動かすので、ブラウザは開かない。自動で新しい版にしたあとも開かない
    if sys.platform != "linux" and open_browser:
        webbrowser.open(f"http://localhost:{port}")
    # 自分のドメインを先に動かす (Tailscale の許可待ちで、Cloudflare が後回しにならないように)
    on_domain = start_cloudflare(config or {}, data, cloudflared)
    # 自分のドメインがあっても Funnel は続ける (前の版の貸し手のアプリは、Tailscale のアドレスにつなぐため)
    # ただしテスト環境では 443 番の Funnel を上書きして本番を壊さないよう、自動では起動しない
    skip_funnel = is_staging(config) or bool((config or {}).get("disable_funnel"))
    published = (not skip_funnel) and bool(tailscale and address) and start_funnel(tailscale, port)
    print()
    print("-" * 60)
    print(f" この PC で開くアドレス: http://localhost:{port}")
    if on_domain:
        url = public_url(config or {}, address)
        if reachable(url):
            print(f" サイトのアドレス（ほかの人に伝える）: {url}  ← インターネットから開けることを確かめました")
            for vr in VR_DOMAIN:
                ok = reachable(f"https://{vr}", attempts=6)
                print(f" Geaspec VR のアドレス: https://{vr}" + ("  ← 開けることを確かめました" if ok else "  【注意】まだ開けません"))
        else:
            print(f" 【注意】{url} がまだ開けません。")
            print_diagnosis(data, str((config or {}).get("domain") or ""), cloudflared)
        if published:
            print(f" 前の版の貸し手のアプリ用: {address}")
    elif published:
        print(f" サイトのアドレス（ほかの人に伝える）: {address}")
    elif tailscale and address:
        print(" インターネットへの公開はまだです。上にリンクが出ていたら、ブラウザで開いて許可してから、")
        print(" この画面を閉じてもう一度起動してください。")
    print(f" 設定とデータの場所: {data}")
    if bot_on:
        print(" テスター用の Discord ボットも動いています（記録: tester_bot.db、スクショ: tester_screenshots）。")
    print(" この黒い画面を閉じると、サイトも止まります。")
    if (config or {}).get("_auto_update"):
        print(" 新しい版が出たら、予約のない時間に自動で入れ替えます（1 分ほど止まって、自動で起動し直します）。")
    print("-" * 60)


def start_discord_bot(config: dict, address: str, data: Path) -> bool:
    """トークンが設定されていれば、テスター用の Discord ボットを動かす。動かせなくてもサイトは動かす。"""
    if is_staging(config):
        print("テスト環境のため、Discord ボットは起動しません（本番サーバーへの誤送信を防ぐため）。")
        return False
    token = str(config.get("discord_token") or "").strip()
    if not token:
        return False
    try:
        from app.tester_bot import start_tester_bot
    except ImportError as exc:
        print(f"Discord ボットを読み込めませんでした: {exc}")
        return False
    port = listen_port()
    # サイトに入るためのリンク (または合言葉) は、準備ができたテスターの専用スレッド (本人と運営だけが見られる) で伝える
    # 「いま終わる」は、同じ PC で動くサイトに直接頼む (SECRET_KEY の署名つき)
    api = {"site_api": f"http://127.0.0.1:{port}", "api_secret": str(config.get("secret_key") or "")}
    if invite_mode(config):
        start_tester_bot(token, data, address or f"http://localhost:{port}", invite_secret=config["secret_key"], **api)
    else:
        start_tester_bot(token, data, address or f"http://localhost:{port}", site_gate(config)[0], **api)
    return True


def trust_bundled_certificates() -> None:
    """https の相手を確かめるときに、Windows の証明書の一覧に加えて、同梱の一覧 (certifi) も使う。

    Windows の一覧には、ブラウザが自動で取りに行く証明書が入っていないことがあり、そのままだと
    自分のドメイン (Cloudflare) の確認や、新しい版の確認・ダウンロードが「CERTIFICATE_VERIFY_FAILED」で失敗する。
    """
    try:
        import certifi
    except ImportError:
        return
    os.environ.setdefault("SSL_CERT_FILE", certifi.where())


def keep_running_when_clicked() -> None:
    """Windows: 黒い画面の中をクリックしても、サイトが一時停止しないようにする (簡易編集モードを切る)。

    簡易編集モードだと、クリックしただけで画面への書き込みが止まり、サイトもボットも返事をしなくなる。
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-10)  # 入力
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            # 0x40 = 簡易編集モード、0x80 = その設定を変えるときに付ける
            kernel32.SetConsoleMode(handle, (mode.value & ~0x40) | 0x80)
    except Exception:  # noqa: BLE001 - できなくてもサイトは動かす
        pass


def main() -> int:
    import threading

    sys.path.insert(0, str(HERE))
    from app.version import VERSION

    keep_running_when_clicked()
    trust_bundled_certificates()
    print("=" * 60)
    print(f" Geaspec 予約サイト {VERSION}")
    print("=" * 60)
    err = validate_staging_launch()
    if err:
        print(f"エラー: {err}")
        return 1
    port = listen_port()
    if port_in_use(port):
        # 前の版の黒い画面が開いたままだと、新しい版はサイトもボットも動かせない (前の版が動き続ける)
        print()
        print("前に起動した Geaspec の黒い画面がまだ開いています。")
        print("タスクバーで前の黒い画面を探して閉じてから、もう一度 GeaspecSite.cmd を起動してください。")
        return 1
    import auto_update

    # 自動で新しい版にしたあと: 新しい質問は聞かない (だれも画面の前にいないかもしれない)、ブラウザも開かない
    args = sys.argv[1:]
    update_failed = "--update-failed" in args
    after_update = "--after-update" in args or update_failed
    if update_failed:
        # 何度も止まらないように、この起動の間はもう入れ替えない (次に起動したときにまた試す)
        print("新しい版に入れ替えられませんでした（ファイルが使われていたなど）。いまの版のまま動かします。")
        print("この画面を閉じて、もう一度 GeaspecSite.cmd を起動すると、もう一度試します。")
    elif after_update:
        print("新しい版に入れ替えました。")
    data = data_dir()
    config_path = data / "site_config.json"
    existing_config = load_config(config_path)
    err = validate_staging_launch(existing_config)
    if err:
        print(f"エラー: {err}")
        return 1
    data.mkdir(parents=True, exist_ok=True)
    config = ask_first_settings(existing_config, interactive=False if after_update else None)
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    if "--setup" in sys.argv[1:]:  # サーバーに入れるとき: 設定と Cloudflare の許可だけ済ませて終わる (あとは自動で起動する)
        print(f"設定を保存しました: {config_path}")
        cf_domain = cloudflare_domain_for(config)
        if cf_domain:
            import cloudflare_tunnel as cf

            exe = cf.find_cloudflared(data)
            if exe is None or not cf.ensure_tunnel(exe, data, cf_domain, tunnel_name=tunnel_name_for(config)):
                return 1
            print(f"Cloudflare の準備ができました: https://{cf_domain}")
        return 0

    address = ""
    tailscale = find_tailscale()
    if not tailscale and config.get("domain"):
        pass  # 自分のドメイン (Cloudflare) で公開するので、Tailscale はなくてよい
    elif not tailscale:
        print()
        print("Tailscale が見つかりません。この PC の中だけでサイトを動かします（インターネットには公開されません）。")
    else:
        status = tailscale_status(tailscale)
        if tailscale_running(status):
            address = public_address(status)
        elif not config.get("domain"):
            print()
            print("Tailscale がオフになっています。この PC の中だけでサイトを動かします。")
            print("公開するときは、画面右下のタスクバーにある Tailscale のアイコンを右クリックして「Connect」を押し、")
            print("この画面を閉じてから、もう一度起動してください。")

    cloudflared = prepare_cloudflare(config, data)
    # 自分のドメインに公開できたときだけ、そのアドレスをリンクに使う (できなければ Tailscale のアドレス)
    site_url = public_url(config, address) if cloudflared else address
    vr_url = f"https://{VR_DOMAIN[0]}" if cloudflared and VR_DOMAIN else ""
    os.environ.update(site_environment(config, site_url, data, vr_url))
    bot_on = start_discord_bot(config, site_url, data)
    print()
    print("サイトを起動しています…")
    updating = (not is_staging(config)) and auto_update.enabled(config, HERE, sys.platform) and not update_failed
    threading.Thread(target=after_start, args=(tailscale, address, data, bot_on, {**config, "_auto_update": updating},
                                               cloudflared, not after_update), daemon=True).start()

    import uvicorn

    server = uvicorn.Server(uvicorn.Config(
        "app.main:app", host="127.0.0.1", port=port, proxy_headers=True, forwarded_allow_ips="127.0.0.1",
        log_level="warning",
    ))
    updater = None
    if updating:
        updater = auto_update.Updater(HERE, VERSION, data / "geaspec.db", lambda: setattr(server, "should_exit", True))
        updater.start()
    server.run()
    if updater and updater.restarting:
        for proc in TUNNELS:
            proc.terminate()
        # Discord ボットなどの動いている部品を待たずに終わる (GeaspecSite.cmd がすぐ入れ替えて起動し直す)
        sys.stdout.flush()
        os._exit(auto_update.EXIT_UPDATE)
    return 0


if __name__ == "__main__":
    sys.exit(main())
