"""テスト環境（staging）・テストデータ初期化・Agent シミュレーターの自動テスト。"""

from __future__ import annotations

import datetime as dt
import io
import sys
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SERVER_DIR = REPO_ROOT / "server"
AGENT_DIR = REPO_ROOT / "agent"
for p in (SERVER_DIR, AGENT_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import seed_staging  # noqa: E402
import simulator as sim_mod  # noqa: E402
import site_launcher  # noqa: E402
import staging as staging_cli  # noqa: E402
from app import clock  # noqa: E402
from app.config import Settings  # noqa: E402
from app.mail import StagingMailer, build_mailer  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import Booking, BookingStatus, Host, Slot, User  # noqa: E402
from app.payments import FakePayments, build_payments  # noqa: E402
from app.vpn import ManualVpn, build_vpn  # noqa: E402

BASE_NOW = dt.datetime(2026, 11, 1, 3, 0, 0)  # UTC = JST 12:00


def make_testclient_transport(client: TestClient) -> sim_mod.Transport:
    """FastAPI TestClient 経由で AgentSimulator の HTTP 通信を行うトランスポート。"""
    def transport(method, path, body, raw, content_type, token):
        headers = {"Content-Type": content_type}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if raw is not None:
            resp = client.request(method, path, content=raw, headers=headers)
        elif body is not None:
            resp = client.request(method, path, json=body, headers=headers)
        else:
            resp = client.request(method, path, headers=headers)
        try:
            data = resp.json() if resp.content else {}
        except ValueError:
            data = None
        return resp.status_code, data

    return transport


def make_staging_settings(tmp_path: Path, **overrides) -> Settings:
    defaults = dict(
        app_env="staging",
        database_url=f"sqlite:///{(tmp_path / 'staging.db').as_posix()}",
        media_dir=str(tmp_path / "media"),
        tester_db=str(tmp_path / "tester_bot.db"),
        secret_key="staging-test-secret",
        admin_emails=frozenset({seed_staging.STAGING_ADMIN_EMAIL}),
        free_mode=True,
        simple_mode=True,
        agent_start_lead_seconds=300,
    )
    defaults.update(overrides)
    return Settings(**defaults)


@pytest.fixture
def frozen_now(monkeypatch):
    state = {"t": BASE_NOW}
    monkeypatch.setattr(clock, "utcnow", lambda: state["t"])
    return state


def login_as(client: TestClient, email: str, password: str) -> None:
    r = client.post("/login", data={"email": email, "password": password}, follow_redirects=False)
    assert r.status_code == 303


def test_e2e_booking_start_active_screenshots_and_finish_via_simulator(tmp_path, frozen_now):
    """予約 → シミュレーター開始 → 利用中 → 写真 zip 送信 → 片づけ終了報告 → 借り手 DL まで通しで通る。"""
    settings = make_staging_settings(tmp_path)
    seed_staging.reset_and_seed(settings, now=frozen_now["t"])
    app = create_app(settings)

    with TestClient(app) as client:
        # 1. 借り手が空き枠を選んで予約する
        login_as(client, "borrower2@staging.geaspec.local", seed_staging.STAGING_USER_PASSWORD)
        with app.state.Session() as db:
            pc1 = db.scalar(select(Host).where(Host.machine_id == "staging-machine-pc1"))
            open_slot = next(
                s for s in db.scalars(select(Slot).where(Slot.host_id == pc1.id).order_by(Slot.start_at)).all()
                if not s.bookings and s.start_at > frozen_now["t"]
            )
            slot_id = open_slot.id
            slot_start = open_slot.start_at

        r = client.post(f"/slots/{slot_id}/book", data={"provider": "fake"}, follow_redirects=False)
        assert r.status_code == 303
        booking_id = int(r.headers["location"].split("/bookings/")[1].split("?")[0])

        # 既存の直前予約を先に完了状態にして、今回作った予約をシミュレーターが拾う時刻まで進める
        with app.state.Session() as db:
            for b in db.scalars(select(Booking).where(Booking.id != booking_id, Booking.status == BookingStatus.CONFIRMED)):
                if b.slot.start_at < slot_start:
                    b.status = BookingStatus.COMPLETED
            db.commit()

        frozen_now["t"] = slot_start - dt.timedelta(minutes=2)

        # 2. Agent シミュレーター (online) を実行
        sim_client = sim_mod.SimulatorClient(
            "http://testserver",
            token=seed_staging.STAGING_HOST_TOKENS["pc1"],
            transport=make_testclient_transport(client),
        )
        sim = sim_mod.AgentSimulator(
            sim_client,
            sim_mod.SimulatorConfig(
                scenario="online",
                session_seconds=2.0,
                watch_interval=1.0,
                screenshot_count=2,
                once=True,
                max_polls=3,
            ),
            sleep=lambda _s: None,
            now_fn=lambda: frozen_now["t"],
        )
        result = sim.run()

        assert result.completed_bookings == [booking_id]
        event_names = [e["event"] for e in result.events]
        assert "hello" in event_names
        assert "specs_sent" in event_names
        assert "start_received" in event_names
        assert "started" in event_names
        assert "screenshots_uploaded" in event_names
        assert "finished" in event_names

        # 3. サーバー側の予約状態・レポート・スクリーンショット zip を確認
        with app.state.Session() as db:
            booking = db.get(Booking, booking_id)
            assert booking.status == BookingStatus.COMPLETED
            assert booking.clean is True
            assert booking.end_reason == "duration_elapsed"
            assert booking.screenshots_count == 2

        # 借り手本人がスクリーンショット zip をダウンロードでき、中身が有効な PNG である
        dl = client.get(f"/bookings/{booking_id}/screenshots")
        assert dl.status_code == 200
        with zipfile.ZipFile(io.BytesIO(dl.content)) as zf:
            names = zf.namelist()
            assert len(names) == 2
            assert all(n.endswith(".png") for n in names)
            assert zf.read(names[0]).startswith(b"\x89PNG\r\n\x1a\n")

        # テスト環境のため、メールは外部送信されず StagingMailer.sent に記録されている
        assert isinstance(app.state.mailer, StagingMailer)
        assert app.state.mailer.enabled is False
        assert len(app.state.mailer.sent) >= 2


def test_simulator_crash_restart_resumes_and_cleans_up(tmp_path, frozen_now):
    """途中で落ちて再起動 (crash-restart): 時間内なら再開、終了時刻後なら cleanup を完了できる。"""
    settings = make_staging_settings(tmp_path)
    seeded = seed_staging.reset_and_seed(settings, now=frozen_now["t"])
    imminent_id = seeded["bookings"]["imminent_confirmed_id"]
    app = create_app(settings)

    with TestClient(app) as client:
        sim_client = sim_mod.SimulatorClient(
            "http://testserver",
            token=seed_staging.STAGING_HOST_TOKENS["pc1"],
            transport=make_testclient_transport(client),
        )
        # ケース A: 時間内に再起動 → resume=True で再開して完了
        sim = sim_mod.AgentSimulator(
            sim_client,
            sim_mod.SimulatorConfig(scenario="crash-restart", session_seconds=1.0, restart_delay=0.1, once=True, max_polls=3),
            sleep=lambda _s: None,
            now_fn=lambda: frozen_now["t"],
        )
        res = sim.run()
        assert res.completed_bookings == [imminent_id]
        starts = [e for e in res.events if e["event"] == "start_received"]
        assert len(starts) == 2 and starts[0]["resume"] is False and starts[1]["resume"] is True
        assert any(e["event"] == "crashed" for e in res.events)
        assert any(e["event"] == "restarted" for e in res.events)

        with app.state.Session() as db:
            b = db.get(Booking, imminent_id)
            assert b.status == BookingStatus.COMPLETED and b.clean is True

        # ケース B: 落ちている間に終了時刻を過ぎた → 再起動後に action="cleanup" を受けて片づけ完了
        future_id = seeded["bookings"]["future_confirmed_id"]
        with app.state.Session() as db:
            future_b = db.get(Booking, future_id)
            future_start = future_b.slot.start_at
            future_end = future_b.slot.end_at
        frozen_now["t"] = future_start - dt.timedelta(minutes=1)

        def advance_past_end(_bid: int) -> None:
            frozen_now["t"] = future_end + dt.timedelta(minutes=1)

        res2 = sim.run(on_crash=advance_past_end)
        assert res2.completed_bookings == [future_id]
        assert any(e["event"] == "cleanup_requested" for e in res2.events)
        with app.state.Session() as db:
            b2 = db.get(Booking, future_id)
            assert b2.status == BookingStatus.COMPLETED
            assert b2.end_reason == "server_cleanup"
            assert b2.clean is True


def test_simulator_cancel_detects_server_cancellation_and_finishes(tmp_path, frozen_now):
    """キャンセルシナリオ: 利用中に運営がキャンセルするとシミュレーターが検知して片づけ報告を送る。"""
    settings = make_staging_settings(tmp_path)
    seeded = seed_staging.reset_and_seed(settings, now=frozen_now["t"])
    imminent_id = seeded["bookings"]["imminent_confirmed_id"]
    app = create_app(settings)

    with TestClient(app) as client:
        login_as(client, seed_staging.STAGING_ADMIN_EMAIL, seed_staging.STAGING_ADMIN_PASSWORD)

        def trigger_admin_cancel(bid: int) -> None:
            r = client.post(f"/admin/bookings/{bid}/cancel", follow_redirects=False)
            assert r.status_code == 303

        sim_client = sim_mod.SimulatorClient(
            "http://testserver",
            token=seed_staging.STAGING_HOST_TOKENS["pc1"],
            transport=make_testclient_transport(client),
        )
        sim = sim_mod.AgentSimulator(
            sim_client,
            sim_mod.SimulatorConfig(
                scenario="cancel",
                watch_interval=0.1,
                cancel_wait_timeout=1.0,
                once=True,
                max_polls=3,
            ),
            sleep=lambda _s: None,
            now_fn=lambda: frozen_now["t"],
        )
        res = sim.run(on_active=trigger_admin_cancel)

        assert res.completed_bookings == [imminent_id]
        assert any(e["event"] == "server_stopped" and e["status"] == "cancelled" for e in res.events)
        with app.state.Session() as db:
            b = db.get(Booking, imminent_id)
            assert b.status == BookingStatus.CANCELLED
            assert b.finished_at is not None
            assert b.clean is True


def test_simulator_cancel_detects_borrower_end_now(tmp_path, frozen_now):
    """借り手が「いま終わる」を押すと、シミュレーターが検知して写真送信・終了報告し end_reason=borrower_ended を保つ。"""
    settings = make_staging_settings(tmp_path)
    seeded = seed_staging.reset_and_seed(settings, now=frozen_now["t"])
    imminent_id = seeded["bookings"]["imminent_confirmed_id"]
    app = create_app(settings)

    with app.state.Session() as db:
        start_at = db.get(Booking, imminent_id).slot.start_at
    # 開始時刻の直後に進める（「いま終わる」は開始後に押せる）
    frozen_now["t"] = start_at + dt.timedelta(minutes=5)

    with TestClient(app) as client:
        login_as(client, "borrower1@staging.geaspec.local", seed_staging.STAGING_USER_PASSWORD)

        def borrower_clicks_end_now(bid: int) -> None:
            r = client.post(f"/bookings/{bid}/end", follow_redirects=False)
            assert r.status_code == 303

        sim_client = sim_mod.SimulatorClient(
            "http://testserver",
            token=seed_staging.STAGING_HOST_TOKENS["pc1"],
            transport=make_testclient_transport(client),
        )
        sim = sim_mod.AgentSimulator(
            sim_client,
            sim_mod.SimulatorConfig(
                scenario="cancel",
                watch_interval=0.1,
                cancel_wait_timeout=1.0,
                screenshot_count=1,
                once=True,
                max_polls=3,
            ),
            sleep=lambda _s: None,
            now_fn=lambda: frozen_now["t"],
        )
        res = sim.run(on_active=borrower_clicks_end_now)

        assert res.completed_bookings == [imminent_id]
        assert any(e["event"] == "server_stopped" and e["status"] == "completed" for e in res.events)
        with app.state.Session() as db:
            b = db.get(Booking, imminent_id)
            assert b.status == BookingStatus.COMPLETED
            assert b.end_reason == "borrower_ended"
            assert b.screenshots_count == 1
            assert b.clean is True


def test_simulator_offline_leaves_missed_booking_expired_on_reconnect(tmp_path, frozen_now):
    """オフラインシナリオ: PC が応答しないまま終了時刻を過ぎると復帰時に予約が期限切れになる。"""
    settings = make_staging_settings(tmp_path)
    seeded = seed_staging.reset_and_seed(settings, now=frozen_now["t"])
    imminent_id = seeded["bookings"]["imminent_confirmed_id"]
    app = create_app(settings)

    with app.state.Session() as db:
        end_at = db.get(Booking, imminent_id).slot.end_at

    with TestClient(app) as client:
        sim_client = sim_mod.SimulatorClient(
            "http://testserver",
            token=seed_staging.STAGING_HOST_TOKENS["pc1"],
            transport=make_testclient_transport(client),
        )
        sim = sim_mod.AgentSimulator(
            sim_client,
            sim_mod.SimulatorConfig(scenario="offline", offline_seconds=1.0, reconnect_after_offline=True),
            sleep=lambda _s: None,
            now_fn=lambda: frozen_now["t"],
        )
        res = sim.run(on_offline=lambda: frozen_now.__setitem__("t", end_at + dt.timedelta(minutes=5)))

        assert any(e["event"] == "offline" for e in res.events)
        assert any(e["event"] == "reconnected" for e in res.events)
        with app.state.Session() as db:
            assert db.get(Booking, imminent_id).status == BookingStatus.EXPIRED


def test_staging_banner_noindex_and_notification_guards(tmp_path):
    """APP_ENV=staging では帯表示・検索拒否・メール/VPN/Discord 抑止が働き、本番では帯が出ない。"""
    staging_settings = make_staging_settings(
        tmp_path,
        smtp_user="real-prod@gmail.com",
        smtp_password="real-app-password",
        vpn_mode="tailscale",
        tailscale_api_key="tskey-api-fake",
    )
    assert staging_settings.is_staging is True
    assert isinstance(build_mailer(staging_settings), StagingMailer)
    assert build_mailer(staging_settings).enabled is False
    assert isinstance(build_vpn(staging_settings), ManualVpn)

    staging_app = create_app(staging_settings)
    with TestClient(staging_app) as client:
        r = client.get("/")
        assert r.status_code == 200
        assert 'class="staging-bar"' not in r.text
        assert 'class="staging-badge"' in r.text
        assert "テスト環境" in r.text
        assert "<title>[テスト環境] " in r.text
        assert r.headers.get("X-Robots-Tag") == "noindex, nofollow"
        assert client.get("/robots.txt").text == "User-agent: *\nDisallow: /\n"
        assert client.get("/sitemap.xml").status_code == 404

    prod_settings = Settings(
        app_env="production",
        database_url=f"sqlite:///{(tmp_path / 'prod.db').as_posix()}",
        media_dir=str(tmp_path / "prod_media"),
        secret_key="prod-test-secret",
    )
    assert prod_settings.is_staging is False
    prod_app = create_app(prod_settings)
    with TestClient(prod_app) as client:
        r = client.get("/")
        assert 'class="staging-bar"' not in r.text
        assert 'class="staging-badge"' not in r.text
        assert "<title>[テスト環境]" not in r.text


def test_site_launcher_disables_discord_and_smtp_in_staging(tmp_path, monkeypatch):
    """site_launcher は staging で Discord/SMTP/決済/本番フォルダ/本番 Cloudflare/taskkill を防ぐ。"""
    import cloudflare_tunnel as cf

    prod_root = tmp_path / "localapp"
    staging_dir = tmp_path / "GeaspecSite-staging"
    monkeypatch.setenv("LOCALAPPDATA", str(prod_root))
    monkeypatch.setenv("APP_ENV", "staging")
    monkeypatch.delenv("GEASPEC_DATA_DIR", raising=False)
    monkeypatch.delenv("GEASPEC_PORT", raising=False)

    # GEASPEC_DATA_DIR が未設定なら拒否
    assert site_launcher.validate_staging_launch() is not None
    # 本番フォルダと同じなら拒否
    monkeypatch.setenv("GEASPEC_DATA_DIR", str(prod_root / "GeaspecSite"))
    monkeypatch.setenv("GEASPEC_PORT", "8001")
    assert site_launcher.validate_staging_launch() is not None
    # 本番と同じポート 8000 なら拒否
    monkeypatch.setenv("GEASPEC_DATA_DIR", str(staging_dir))
    monkeypatch.setenv("GEASPEC_PORT", "8000")
    assert site_launcher.validate_staging_launch() is not None
    # 別フォルダ + 別ポートなら許可
    monkeypatch.setenv("GEASPEC_PORT", "8001")
    assert site_launcher.validate_staging_launch() is None

    config = {
        "secret_key": "k",
        "admin_email": "admin@staging.geaspec.local",
        "mail_user": "prod@gmail.com",
        "mail_password": "secret",
        "discord_token": "prod-discord-token",
        "allow_staging_discord": True,
        "domain": "geaspec.com",
        "payment_providers": "stripe,paypal",
        "env": {
            "STRIPE_SECRET_KEY": "sk_live_should_be_stripped",
            "PAYPAL_CLIENT_SECRET": "pp_secret",
            "TAILSCALE_API_KEY": "ts_key",
        },
    }
    env = site_launcher.site_environment(config, "", staging_dir, "https://vr.geaspec.com")
    assert env["APP_ENV"] == "staging"
    assert env["BASE_URL"] == "http://localhost:8001"
    assert env["VR_BASE_URL"] == ""
    assert env["PAYMENT_PROVIDERS"] == "fake"
    assert env["SMTP_USER"] == ""
    assert env["SMTP_PASSWORD"] == ""
    assert env["STRIPE_SECRET_KEY"] == ""
    assert env["PAYPAL_CLIENT_SECRET"] == ""
    assert env["TAILSCALE_API_KEY"] == ""
    assert site_launcher.tunnel_name_for(config) == "geaspec-site-staging"
    # allow_staging_discord があっても staging では絶対に起動しない
    assert site_launcher.start_discord_bot(config, "", staging_dir) is False
    # 本番ドメイン (domain=geaspec.com) は無視して Cloudflare を起動しない
    assert site_launcher.public_url(config, "") == ""
    assert site_launcher.prepare_cloudflare(config, staging_dir) is None
    assert site_launcher.start_cloudflare(config, staging_dir, Path("cloudflared.exe")) is False

    # staging_domain を明示しても stop_leftovers (taskkill) は絶対に呼ばない
    stopped = []
    started = []
    monkeypatch.setattr(cf, "stop_leftovers", lambda exe: stopped.append(exe))
    monkeypatch.setattr(cf, "start_tunnel", lambda exe, data, domain, port, extra_hosts=(): started.append((domain, port, extra_hosts)) or object())
    staging_cf_cfg = {**config, "staging_domain": "staging.geaspec.com"}
    assert site_launcher.start_cloudflare(staging_cf_cfg, staging_dir, Path("cloudflared.exe")) is True
    assert stopped == []
    assert started == [("staging.geaspec.com", 8001, ())]


def test_seed_staging_refuses_production_and_resets_cleanly(tmp_path, frozen_now, monkeypatch):
    """seed_staging は production や本番パス (DB/MEDIA_DIR/TESTER_DB) では何も消さずに拒否する。"""
    prod_settings = Settings(
        app_env="production",
        database_url=f"sqlite:///{(tmp_path / 'prod.db').as_posix()}",
        media_dir=str(tmp_path / "prod_media"),
        secret_key="x",
    )
    with pytest.raises(RuntimeError, match="APP_ENV"):
        seed_staging.reset_and_seed(prod_settings)

    # 本番ディレクトリ配下の MEDIA_DIR / TESTER_DB が 1 つでも混ざっていたら、DB を含めて一切削除せずに止まる
    prod_root = tmp_path / "fake_localapp"
    prod_dir = prod_root / "GeaspecSite"
    (prod_dir / "media" / "screenshots").mkdir(parents=True)
    prod_shot = prod_dir / "media" / "screenshots" / "important.zip"
    prod_shot.write_bytes(b"prod-photo")
    prod_tester_db = prod_dir / "tester_bot.db"
    prod_tester_db.write_bytes(b"prod-tester")
    monkeypatch.setenv("LOCALAPPDATA", str(prod_root))

    staging_dir = tmp_path / "staging_data"
    staging_dir.mkdir()
    staging_db = staging_dir / "geaspec.db"
    staging_db.write_bytes(b"keep-me-when-aborted")

    # ケース 1: TESTER_DB が本番パス → DB も tester_bot.db も消えない
    bad_tester = make_staging_settings(
        tmp_path,
        database_url=f"sqlite:///{staging_db.as_posix()}",
        media_dir=str(staging_dir / "media"),
        tester_db=str(prod_tester_db),
    )
    with pytest.raises(RuntimeError, match="TESTER_DB"):
        seed_staging.reset_and_seed(bad_tester, now=frozen_now["t"])
    assert staging_db.read_bytes() == b"keep-me-when-aborted"
    assert prod_tester_db.read_bytes() == b"prod-tester"

    # ケース 2: MEDIA_DIR が本番パス → DB も写真も消えない
    bad_media = make_staging_settings(
        tmp_path,
        database_url=f"sqlite:///{staging_db.as_posix()}",
        media_dir=str(prod_dir / "media"),
        tester_db=str(staging_dir / "tester_bot.db"),
    )
    with pytest.raises(RuntimeError, match="MEDIA_DIR"):
        seed_staging.reset_and_seed(bad_media, now=frozen_now["t"])
    assert staging_db.read_bytes() == b"keep-me-when-aborted"
    assert prod_shot.read_bytes() == b"prod-photo"

    # ケース 3: ファイル名に "staging" があっても親フォルダが通常フォルダやホーム直下なら拒否する
    plain_dir = Path.home() / "geaspec_unrelated_dir"
    assert seed_staging._is_staging_dir(plain_dir) is False
    bad_non_staging = make_staging_settings(
        staging_dir,
        database_url=f"sqlite:///{(plain_dir / 'staging.db').as_posix()}",
    )
    with pytest.raises(RuntimeError, match="テスト環境用のフォルダ"):
        seed_staging.reset_and_seed(bad_non_staging, now=frozen_now["t"])

    # ケース 4: DATABASE_URL=~/staging.db のようにホーム直下に置かれた場合も拒否する（親の backups などを消さない）
    bad_home_db = make_staging_settings(
        staging_dir,
        database_url=f"sqlite:///{(Path.home() / 'staging.db').as_posix()}",
    )
    with pytest.raises(RuntimeError, match="DATABASE_URL の親フォルダ"):
        seed_staging.reset_and_seed(bad_home_db, now=frozen_now["t"])

    # ケース 5: GEASPEC_DATA_DIR を明示した場合、その配下以外は拒否し、配下のみ許可する
    custom_root = tmp_path / "custom_env_dir"
    custom_root.mkdir()
    monkeypatch.setenv("GEASPEC_DATA_DIR", str(custom_root))
    outside_settings = make_staging_settings(staging_dir)
    with pytest.raises(RuntimeError, match="テスト環境用のフォルダ"):
        seed_staging.reset_and_seed(outside_settings, now=frozen_now["t"])
    custom_settings = make_staging_settings(custom_root)
    custom_res = seed_staging.reset_and_seed(custom_settings, now=frozen_now["t"])
    assert len(custom_res["hosts"]) == 3
    monkeypatch.delenv("GEASPEC_DATA_DIR")

    # 正常系: すべて安全な staging パスなら何度でも初期化でき、無関係なファイルは消さない
    staging_settings = make_staging_settings(staging_dir)
    first = seed_staging.reset_and_seed(staging_settings, now=frozen_now["t"])
    (staging_dir / "backups").mkdir(exist_ok=True)
    own_backup = staging_dir / "backups" / "staging-2026-11-01.db"
    other_file = staging_dir / "backups" / "unrelated-note.txt"
    own_backup.write_bytes(b"old-backup")
    other_file.write_text("keep", encoding="utf-8")
    second = seed_staging.reset_and_seed(staging_settings, now=frozen_now["t"])
    assert len(second["users"]) == len(seed_staging.STAGING_USERS)
    assert len(second["hosts"]) == 3
    assert first["bookings"]["imminent_confirmed_id"] == second["bookings"]["imminent_confirmed_id"]
    assert (staging_dir / "tester_bot.db").is_file()
    assert not own_backup.exists()
    assert other_file.read_text(encoding="utf-8") == "keep"


def test_payments_blocked_or_forced_fake_in_staging(tmp_path):
    """staging では Stripe/PayPal を fake に強制し、本番決済キーが入っていれば起動を拒否する。"""
    test_stripe = make_staging_settings(
        tmp_path,
        payment_providers=("stripe", "paypal"),
        stripe_secret_key="sk_test_123",
        stripe_webhook_secret="whsec_test",
        paypal_env="sandbox",
    )
    gateways = build_payments(test_stripe)
    assert list(gateways.keys()) == ["fake"]
    assert isinstance(gateways["fake"], FakePayments)

    live_stripe = make_staging_settings(tmp_path, stripe_secret_key="sk_live_real_secret")
    with pytest.raises(RuntimeError, match="sk_live_"):
        build_payments(live_stripe)

    live_paypal = make_staging_settings(
        tmp_path,
        paypal_env="live",
        paypal_client_id="live-id",
        paypal_client_secret="live-secret",
    )
    with pytest.raises(RuntimeError, match="PayPal"):
        build_payments(live_paypal)


def test_staging_cli_requires_site_password_for_non_localhost(monkeypatch, capsys):
    """staging.py は 127.0.0.1 以外で待ち受けるとき SITE_PASSWORD を必須にする。"""
    monkeypatch.delenv("SITE_PASSWORD", raising=False)
    rc = staging_cli.main(["start", "--host", "0.0.0.0"])
    assert rc == 1
    assert "SITE_PASSWORD" in capsys.readouterr().err


def test_simulator_blocks_production_hosts_and_ignores_pcvr_agent_token(monkeypatch, capsys):
    """simulator は本番ホストへの誤接続と PCVR_AGENT_TOKEN の誤流用を防ぐ。"""
    with pytest.raises(RuntimeError, match="本番ホスト"):
        sim_mod.check_target_server("https://geaspec.com")
    with pytest.raises(RuntimeError, match="本番ホスト"):
        sim_mod.check_target_server("https://vr.geaspec.com")
    with pytest.raises(RuntimeError, match="Tailscale"):
        sim_mod.check_target_server("https://lg.tail0f59a0.ts.net")

    # テスト環境 URL は許可
    sim_mod.check_target_server("http://localhost:8001")
    sim_mod.check_target_server("https://staging.geaspec.com")
    sim_mod.check_target_server("https://lg.tail0f59a0.ts.net:8443")
    sim_mod.check_target_server("https://geaspec.com", allow_production=True)

    # PCVR_AGENT_TOKEN が環境にあっても simulator は流用しない
    monkeypatch.setenv("PCVR_AGENT_TOKEN", "pcvr_real_lender_secret")
    monkeypatch.delenv("GEASPEC_SIM_TOKEN", raising=False)
    rc = sim_mod.main(["--server", "http://localhost:8001", "--once"])
    assert rc == 2
    assert "--token" in capsys.readouterr().err
