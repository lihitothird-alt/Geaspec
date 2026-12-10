"""VR だけを見せる設定 (VR_ONLY) と、実際に人が試す用のテストデータ (pilot) のテスト。"""

from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import seed_staging  # noqa: E402
from app.config import Settings  # noqa: E402
from app.db import make_engine, make_sessionmaker  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import Host, Slot, User  # noqa: E402
from app.security import hash_token  # noqa: E402


def _settings(tmp_path: Path, **kw) -> Settings:
    base = dict(database_url=f"sqlite:///{(tmp_path / 'g.db').as_posix()}", media_dir=str(tmp_path / "media"),
                secret_key="test-secret")
    base.update(kw)
    return Settings(**base)


def test_vr_only_is_on_by_default_and_can_be_disabled_from_env(monkeypatch):
    monkeypatch.delenv("VR_ONLY", raising=False)
    monkeypatch.setenv("SECRET_KEY", "x")
    assert Settings.from_env().vr_only is True
    monkeypatch.setenv("VR_ONLY", "0")
    assert Settings.from_env().vr_only is False
    monkeypatch.setenv("VR_ONLY", "false")
    assert Settings.from_env().vr_only is False
    monkeypatch.setenv("VR_ONLY", "1")
    assert Settings.from_env().vr_only is True


def test_vr_only_off_restores_ai_and_studio_while_vrchat_stays_booking_first(tmp_path):
    with TestClient(create_app(_settings(tmp_path, vr_only=False))) as client:
        r = client.get("/")
        assert r.status_code == 200
        assert 'href="/ai"' in r.text and 'href="/gamedev"' in r.text
        assert client.get("/ai").status_code == 200
        assert client.get("/gamedev").status_code == 200
        assert client.get("/ai/host").status_code == 200
        # VR_ONLY=0 でも VR ページ自体は予約ファーストのまま
        vr = client.get("/vrchat")
        assert vr.status_code == 200
        assert "空き枠を見て予約する" in vr.text and "試し方を見る" in vr.text
        assert "準備中" not in vr.text
        assert "いまは空き枠がありません。次の枠はここに出ます。" in vr.text
        assert 'class="section flush-top prereg-small"' in vr.text


def test_production_default_both_hosts_are_vr_booking_first_and_hide_ai_studio(tmp_path):
    settings = _settings(
        tmp_path,
        app_env="production",
        base_url="https://geaspec.test",
        vr_base_url="https://vr.geaspec.test",
    )
    assert settings.vr_only is True
    app = create_app(settings)
    with (
        TestClient(app, base_url="https://geaspec.test") as main_client,
        TestClient(app, base_url="https://vr.geaspec.test") as vr_client,
    ):
        for name, client in (("main", main_client), ("vr", vr_client)):
            r = client.get("/")
            assert r.status_code == 200, name
            assert "PC版VRChat" in r.text, name
            assert "空き枠を見て予約する" in r.text and "試し方を見る" in r.text, name
            assert "いまは空き枠がありません。次の枠はここに出ます。" in r.text, name
            assert "準備中" not in r.text, name
            assert "Geaspec AI" not in r.text and "Geaspec Studio" not in r.text, name
            assert 'href="/ai"' not in r.text and 'href="/gamedev"' not in r.text, name
            assert 'class="staging-badge"' not in r.text, name
            assert 'class="section flush-top prereg-small"' in r.text, name
            assert 'class="section register-sec"' not in r.text, name
            # PC ヘッダー右 (.nav-desktop) と 390px スマホヘッダー右 (.nav-mobile のメニュー外) の両方にログインがある
            nav_desktop = r.text.split('<nav class="nav-desktop"', 1)[1].split("</nav>", 1)[0]
            assert 'href="/login"' in nav_desktop and "ログイン" in nav_desktop, name
            nav_mobile_before_menu = r.text.split('<div class="nav-mobile">', 1)[1].split('<details class="menu">', 1)[0]
            assert 'href="/login"' in nav_mobile_before_menu and "ログイン" in nav_mobile_before_menu, name
            # 旧 AI / Studio URL は 500 にならない
            for path in ("/ai", "/gamedev", "/ai/requests", "/ai/host", "/gamedev/requests", "/gamedev/host", "/ai/chat"):
                resp = client.get(path, follow_redirects=False)
                assert resp.status_code == 303 and resp.headers["location"] == "/", (name, path, resp.status_code)
            for path in ("/gpus", "/hosts"):
                resp = client.get(path, follow_redirects=False)
                assert resp.status_code == 301 and resp.headers["location"] == "/", (name, path)
            # 英語ページも VR のみ
            en = client.get("/en")
            assert en.status_code == 200 and "Play VRChat in <mark" in en.text, name
            assert "AI organization" not in en.text and "Geaspec AI" not in en.text, name

        sitemap = main_client.get("/sitemap.xml")
        assert sitemap.status_code == 200
        assert "/ai</loc>" not in sitemap.text and "/gamedev</loc>" not in sitemap.text

        # 空き枠が 1 件あるときは件数が出て、0 件メッセージは消える
        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        with app.state.Session() as db:
            host = Host(name="Test PC", token_hash="h" * 64, active=True, pending=False)
            db.add(host)
            db.flush()
            db.add(Slot(
                host_id=host.id,
                start_at=now + dt.timedelta(hours=2),
                end_at=now + dt.timedelta(hours=3),
                price_yen=0,
            ))
            db.commit()
        for name, client in (("main", main_client), ("vr", vr_client)):
            r = client.get("/")
            assert "空き枠を見て予約する（1 件）" in r.text, name
            assert "いまは空き枠がありません" not in r.text, name


def test_vr_only_top_is_vr_and_hides_ai_studio(tmp_path):
    with TestClient(create_app(_settings(tmp_path, vr_only=True, app_env="staging"))) as client:
        r = client.get("/")
        assert r.status_code == 200
        assert "PC版VRChat" in r.text
        assert "空き枠を見て予約する" in r.text
        assert "Virtual Desktop を開く" in r.text
        assert "Geaspec AI" not in r.text and "Geaspec Studio" not in r.text
        assert 'href="/ai"' not in r.text and 'href="/gamedev"' not in r.text
        # 先行登録は小さく (折りたたみの中に) 残す
        assert 'class="section flush-top prereg-small"' in r.text
        assert 'action="/test"' in r.text
        # テスト環境のバッジをヘッダーに出す（赤い帯は出さない）
        assert 'class="staging-bar"' not in r.text
        assert 'class="staging-badge"' in r.text
        for path in ("/ai", "/gamedev", "/ai/requests", "/ai/host", "/gamedev/host", "/ai/chat"):
            resp = client.get(path, follow_redirects=False)
            assert resp.status_code == 303 and resp.headers["location"] == "/", path
        assert client.get("/ai/chat/jobs/1").status_code == 404  # API は 404 のまま


def test_pilot_seed_creates_accounts_host_and_slots(tmp_path):
    data = tmp_path / "GeaspecSite-staging"
    settings = _settings(tmp_path, app_env="staging", database_url=f"sqlite:///{(data / 'geaspec.db').as_posix()}",
                         media_dir=str(data / "media"), tester_db=str(data / "tester_bot.db"),
                         base_url="https://lender.example.ts.net:8443")
    now = dt.datetime(2026, 12, 7, 9, 30)  # UTC = JST 18:30
    result = seed_staging.reset_and_seed(settings, now=now, pilot=True)
    assert result["pilot"] is True
    emails = [u["email"] for u in result["users"]]
    assert emails[0] == seed_staging.PILOT_OWNER_EMAIL and len(emails) == 1 + seed_staging.PILOT_FRIEND_COUNT
    # 公開されている固定パスワードは使わない
    assert all(u["password"] != seed_staging.STAGING_USER_PASSWORD for u in result["users"])
    assert len({u["password"] for u in result["users"]}) == len(emails)
    host = result["hosts"][0]
    assert host["token"].startswith("pcvr_") and host["token"] not in seed_staging.STAGING_HOST_TOKENS.values()
    assert host["connection_code"].startswith("geaspec1:")
    # 今日 19〜23 時の 5 枠 + 2 日 × 14 枠
    assert result["slots"][0] == "12/07 19:00"
    assert "12/09 10:00" in result["slots"] and result["slots"][-1] == "12/09 23:00"
    assert len(result["slots"]) == 5 + 2 * 14
    cred = Path(result["credentials_file"])
    assert cred.parent == data and host["connection_code"] in cred.read_text(encoding="utf-8")

    engine = make_engine(settings.database_url)
    try:
        with make_sessionmaker(engine)() as db:
            assert db.scalar(select(User).where(User.email == "staging_admin")) is None
            assert len(db.scalars(select(User)).all()) == len(emails)
            h = db.scalars(select(Host)).one()
            assert h.active and not h.pending and h.token_hash == hash_token(host["token"])
            assert len(db.scalars(select(Slot)).all()) == len(result["slots"])
    finally:
        engine.dispose()


def _login(client, email, password):
    r = client.post("/login", data={"email": email, "password": password}, follow_redirects=False)
    assert r.status_code == 303, r.text


def test_pilot_borrower_cancel_and_admin_vpn_edit(tmp_path):
    from app.models import Booking, BookingStatus

    data = tmp_path / "GeaspecSite-staging"
    settings = _settings(tmp_path, app_env="staging", vr_only=True,
                         database_url=f"sqlite:///{(data / 'geaspec.db').as_posix()}", media_dir=str(data / "media"),
                         tester_db=str(data / "tester_bot.db"), base_url="https://lender.example.ts.net:8443",
                         site_password="pass-123", admin_emails=frozenset({seed_staging.PILOT_OWNER_EMAIL}))
    result = seed_staging.reset_and_seed(settings, pilot=True)
    assert "pass-123" in Path(result["credentials_file"]).read_text(encoding="utf-8")
    friend = result["users"][1]
    owner = result["users"][0]
    host_id = result["hosts"][0]["id"]
    with TestClient(create_app(settings)) as client:
        client.post("/site-login", data={"password": "pass-123", "next": "/"})
        _login(client, friend["email"], friend["password"])
        client.post("/account", data={"meta_username": "friend_meta", "nickname": "f"})
        engine = make_engine(settings.database_url)
        with make_sessionmaker(engine)() as db:
            slot_id = db.scalars(select(Slot).order_by(Slot.start_at.desc())).first().id
        r = client.post(f"/slots/{slot_id}/book", follow_redirects=False)
        assert r.status_code == 303
        with make_sessionmaker(engine)() as db:
            booking = db.scalars(select(Booking)).one()
            assert booking.status == BookingStatus.CONFIRMED
            bid = booking.id
        page = client.get(f"/bookings/{bid}")
        assert "予約をキャンセルする" in page.text
        client.post(f"/bookings/{bid}/cancel")
        with make_sessionmaker(engine)() as db:
            assert db.get(Booking, bid).status == BookingStatus.CANCELLED
        client.post("/logout")

        _login(client, owner["email"], owner["password"])
        assert "接続先を変える" in client.get("/admin").text
        client.post(f"/admin/hosts/{host_id}/vpn", data={"vpn_address": "100.101.102.103", "vpn_borrower_tag": ""})
        with make_sessionmaker(engine)() as db:
            assert db.get(Host, host_id).vpn_address == "100.101.102.103"
        engine.dispose()

