#!/usr/bin/env bash
# Geaspec のテスト環境（staging）を、本番サーバー (Ubuntu / Google Cloud VM など) に
# 2 つ目の systemd サービスとして追加するスクリプト。
#
# 本番環境との分離:
#   本番:   /opt/geaspec          / ~/GeaspecSite          / port 8000 / geaspec-site.service
#   テスト: /opt/geaspec-staging  / ~/GeaspecSite-staging  / port 8001 / geaspec-staging.service
#
# 本番のファイル・DB・systemd サービス・Tailscale 443 番ポートには一切触れません。
# テスト環境では APP_ENV=staging が設定され、以下が自動で有効になります:
#   - 画面最上部に「テスト環境」の赤い帯を常時表示
#   - メール送信 (SMTP) を抑止
#   - Discord ボットを起動しない
#   - Tailscale VPN API 呼び出しを抑止
#   - 検索エンジン登録を拒否 (noindex, robots.txt Disallow: /)
#
# 使い方 (本番サーバーに SSH して実行):
#   bash server/deploy/setup-staging-linux.sh [ブランチ名 or タグ名] [公開URL]
# 例:
#   bash server/deploy/setup-staging-linux.sh main https://staging.geaspec.com
#   bash server/deploy/setup-staging-linux.sh main https://lg.<your-tailnet>.ts.net:8443
set -euo pipefail

REPO="https://github.com/lihitothird-alt/Geaspec"
REF="${1:-main}"
PUBLIC_URL="${2:-http://127.0.0.1:8001}"
PORT="${GEASPEC_STAGING_PORT:-8001}"
ME="$(id -un)"
APP="/opt/geaspec-staging"
DATA="$HOME/GeaspecSite-staging"
SERVICE="geaspec-staging"
ENV_FILE="$DATA/.env.staging"

say() { printf '\n=== %s\n' "$*"; }

if [ "$DATA" = "$HOME/GeaspecSite" ] || [ "$APP" = "/opt/geaspec" ] || [ "$PORT" = "8000" ]; then
  echo "エラー: 本番のパスまたはポート 8000 が指定されています。中止します。"
  exit 1
fi

say "1/5 必要なソフトを確認します"
sudo apt-get update -y -qq
sudo apt-get install -y -qq python3-venv git curl >/dev/null

say "2/5 Geaspec のコード ($REF) をテスト環境用フォルダ ($APP) に配置します"
sudo mkdir -p "$APP"
sudo chown "$ME" "$APP"
rm -rf "$APP/src.new"
git -c advice.detachedHead=false clone -q --depth 1 --branch "$REF" "$REPO.git" "$APP/src.new"
[ -d "$APP/venv" ] || python3 -m venv "$APP/venv"
"$APP/venv/bin/pip" install -q --upgrade pip
"$APP/venv/bin/pip" install -q -r "$APP/src.new/server/requirements.txt"
rm -rf "$APP/src.old"
[ -d "$APP/src" ] && mv "$APP/src" "$APP/src.old"
mv "$APP/src.new" "$APP/src"

say "3/5 テスト環境のデータ・設定ファイル ($ENV_FILE) を用意します"
mkdir -p "$DATA/media"
if [ ! -f "$ENV_FILE" ]; then
  SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
  SITE_PASSWORD="$(python3 -c 'import secrets; print("test-" + secrets.token_hex(6))')"
  cat > "$ENV_FILE" <<EOF
APP_ENV=staging
STAGING_BANNER_LABEL=テスト環境
PORT=$PORT
BASE_URL=$PUBLIC_URL
VR_BASE_URL=
SERVICE_NAME=Geaspec
SECRET_KEY=$SECRET_KEY
ADMIN_EMAILS=admin@staging.geaspec.local
SITE_PASSWORD=$SITE_PASSWORD
DATABASE_URL=sqlite:///$DATA/geaspec.db
MEDIA_DIR=$DATA/media
TESTER_DB=$DATA/tester_bot.db
FREE_MODE=1
SIMPLE_MODE=1
PAYMENT_PROVIDERS=fake
VPN_MODE=manual
TURNOVER_MINUTES=5
AGENT_START_LEAD_SECONDS=300
MAX_BOOKING_HOURS=0
SCREENSHOT_DAYS=7
SCREENSHOT_MAX_MB=250
SMTP_USER=
SMTP_PASSWORD=
DISCORD_INVITE_URL=
EOF
  chmod 600 "$ENV_FILE"
  echo "新しい設定ファイルを作りました: $ENV_FILE"
  echo "初期の合言葉 (SITE_PASSWORD): $SITE_PASSWORD"
else
  echo "既存の設定ファイルをそのまま使います: $ENV_FILE"
fi

say "4/5 テスト用データを初期化します（初回のみ）"
if [ ! -f "$DATA/geaspec.db" ]; then
  (
    set -a
    # shellcheck disable=SC1090
    source "$ENV_FILE"
    set +a
    cd "$APP/src/server"
    "$APP/venv/bin/python" seed_staging.py
  )
else
  echo "既存のテスト DB があるため初期化はスキップしました（入れ直すときは seed_staging.py を実行してください）"
fi

say "5/5 systemd サービス ($SERVICE.service) を登録して起動します"
sudo tee "/etc/systemd/system/$SERVICE.service" >/dev/null <<UNIT
[Unit]
Description=Geaspec staging booking site (APP_ENV=staging)
After=network-online.target
Wants=network-online.target

[Service]
User=$ME
WorkingDirectory=$APP/src/server
Environment=PYTHONUNBUFFERED=1
EnvironmentFile=$ENV_FILE
ExecStart=$APP/venv/bin/uvicorn app.main:app --host 127.0.0.1 --port $PORT --proxy-headers --forwarded-allow-ips 127.0.0.1
StandardInput=null
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT

sudo systemctl daemon-reload
sudo systemctl enable -q "$SERVICE"
sudo systemctl restart "$SERVICE"

ok=""
for _ in $(seq 1 20); do
  sleep 2
  if curl -fsS -o /dev/null "http://127.0.0.1:$PORT/healthz"; then ok=1; break; fi
done

if [ -n "$ok" ]; then
  echo
  echo "テスト環境が起動しました (http://127.0.0.1:$PORT)"
  echo "公開URL設定: $PUBLIC_URL"
  echo
  echo "次のどちらかを選んで公開してください（本番の 443 番や geaspec.com には触れません）:"
  echo "  [方法A・推奨] Tailscale Serve (自分の Tailnet 内だけ公開):"
  echo "    tailscale serve --bg --https=8443 http://127.0.0.1:$PORT"
  echo "  [方法B] Tailscale Funnel (インターネット公開・ポート 8443):"
  echo "    tailscale funnel --bg --https=8443 http://127.0.0.1:$PORT"
  echo "  [方法C] Cloudflare Tunnel (staging.geaspec.com を追加):"
  echo "    docs/staging.md の「Cloudflare Tunnel で staging.geaspec.com を公開する」を参照してください"
else
  echo "テスト環境が起動しませんでした。ログを確認してください:"
  sudo journalctl -u "$SERVICE" -n 40 --no-pager
  exit 1
fi
