"""手元の PC で 1 コマンドで Geaspec のテスト環境（staging）を起動するランチャー。

使い方:
    python server/staging.py              # テスト環境を起動（初回はテストデータを自動投入）
    python server/staging.py --reset      # テストデータを入れ直してから起動
    python server/staging.py reset        # テストデータだけ初期化して終了
    python server/staging.py --port 8002  # ポートを変えて起動
    python server/staging.py --reset --pilot  # 実際に人が試す用のデータで起動 (SITE_PASSWORD と BASE_URL が必要)

本番のデータベースや設定には触れず、server/staging_data/ と port 8001 を使います。
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent
REPO_ROOT = SERVER_DIR.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from app.backup import sqlite_path  # noqa: E402
from app.config import Settings  # noqa: E402
from seed_staging import (  # noqa: E402
    STAGING_HOST_TOKENS,
    print_summary,
    reset_and_seed,
    resolve_staging_env,
)


def _ensure_secret_key(env: dict[str, str], staging_dir: Path) -> None:
    placeholder = ("", "staging-local-seed-key", "replace-with-staging-only-random-hex-key")
    if env.get("SECRET_KEY", "") not in placeholder:
        return
    staging_dir.mkdir(parents=True, exist_ok=True)
    key_file = staging_dir / ".secret_key"
    if key_file.is_file():
        env["SECRET_KEY"] = key_file.read_text(encoding="utf-8").strip()
    else:
        key = secrets.token_hex(32)
        key_file.write_text(key, encoding="utf-8")
        env["SECRET_KEY"] = key


def _resolve_relative_paths(env: dict[str, str]) -> None:
    """相対パスを server/ 基準の絶対パスにそろえる（リポジトリ直下から実行しても同じ場所を指すように）。"""
    db_url = env.get("DATABASE_URL", "")
    if db_url.startswith("sqlite:///./"):
        rel = db_url[len("sqlite:///./"):]
        env["DATABASE_URL"] = f"sqlite:///{(SERVER_DIR / rel).resolve().as_posix()}"
    for key in ("MEDIA_DIR", "TESTER_DB"):
        raw = env.get(key, "")
        if raw and not Path(raw).is_absolute():
            env[key] = str((SERVER_DIR / raw).resolve())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Geaspec テスト環境（staging）を手元で起動します。")
    parser.add_argument("command", nargs="?", default="start", choices=("start", "reset"), help="start (既定) / reset")
    parser.add_argument("--env-file", type=Path, default=None, help="読み込む .env.staging ファイル")
    parser.add_argument("--host", default="127.0.0.1", help="リッスンするアドレス (既定: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="リッスンするポート (既定: .env.staging の PORT または 8001)")
    parser.add_argument("--reset", action="store_true", help="起動前にテストデータを初期化する")
    parser.add_argument("--reload", action="store_true", help="コード変更時に自動リロードする")
    parser.add_argument("--pilot", action="store_true",
                        help="初期化するとき、実際に人が試す用のデータにする (ランダムなパスワード・コワーキングの PC)")
    args = parser.parse_args(argv)

    env = resolve_staging_env(args.env_file)
    _resolve_relative_paths(env)
    port = args.port or int(env.get("PORT") or "8001")
    env["PORT"] = str(port)
    if args.port:
        env["BASE_URL"] = f"http://localhost:{port}"
    _ensure_secret_key(env, SERVER_DIR / "staging_data")

    # テスト環境ランチャーでは必ず APP_ENV=staging 以上にし、本番への誤送信を防ぐ
    if env.get("APP_ENV", "").strip().lower() in ("", "production", "prod"):
        print("エラー: staging.py は APP_ENV=production では起動できません。", file=sys.stderr)
        return 1

    # テスト用アカウントは公開リポジトリに書かれた固定パスワードを使うため、外部公開時は合言葉を必須にする
    if args.command == "start" and args.host not in ("127.0.0.1", "localhost", "::1") and not env.get("SITE_PASSWORD", "").strip():
        print(
            "エラー: 127.0.0.1 以外 (--host "
            f"{args.host}) で待ち受ける場合は、.env.staging または環境変数で SITE_PASSWORD を設定してください。",
            file=sys.stderr,
        )
        return 1

    # 人に試してもらう (外から開ける) ときは、合言葉と公開 URL を必須にする
    if args.pilot:
        if not env.get("SITE_PASSWORD", "").strip():
            print("エラー: --pilot では SITE_PASSWORD（サイトの合言葉）を設定してください。", file=sys.stderr)
            return 1
        if env.get("BASE_URL", "").startswith("http://localhost"):
            print("エラー: --pilot では BASE_URL に公開 URL（例: https://<PC名>.<tailnet>.ts.net:8443）を設定してください。",
                  file=sys.stderr)
            return 1

    os.environ.update(env)
    settings = Settings.from_env()
    db_file = sqlite_path(settings.database_url)

    need_seed = args.command == "reset" or args.reset or (db_file is not None and not db_file.exists())
    if need_seed:
        result = reset_and_seed(settings, pilot=args.pilot)
        print_summary(result)
        if args.command == "reset":
            return 0

    print()
    print(f" Geaspec テスト環境を起動します: http://localhost:{port}  (APP_ENV={settings.app_env})")
    print(" 外部メール・Discord 通知・Tailscale VPN API は無効化されています。")
    print(f" シミュレーターの例:")
    print(f"   python agent/simulator.py --server http://localhost:{port} --token {STAGING_HOST_TOKENS['pc1']} --scenario online")
    print()

    import uvicorn

    os.chdir(SERVER_DIR)
    uvicorn.run(
        "app.main:app",
        host=args.host,
        port=port,
        reload=args.reload,
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
