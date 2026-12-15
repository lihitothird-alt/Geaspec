import asyncio
import datetime as dt
import io
import json
import re
import zipfile
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import clock  # noqa: E402
from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import Booking, BookingStatus, Host, Slot, User  # noqa: E402
from app.payments import CaptureResult, FakePayments, PayPalPayments, WebhookResult  # noqa: E402
from app.vpn import TailscaleVpn, VpnGrant  # noqa: E402

NOW = dt.datetime(2026, 10, 10, 3, 0, 0)  # UTC = JST 12:00


class FakeVpn:
    def __init__(self):
        self.issued = []
        self.revoked = []

    def issue(self, tag, expiry_seconds, description):
        self.issued.append((tag, expiry_seconds))
        return VpnGrant(key_id=f"k{len(self.issued)}", auth_key=f"tskey-auth-{len(self.issued)}")

    def revoke(self, key_id, tag):
        self.revoked.append((key_id, tag))


class StubStripe(FakePayments):
    """Stripe の代わり: 決済 URL を返し、Webhook はテストから直接指定する。"""

    def __init__(self):
        self.next_event = None
        self.amounts = []

    def create_checkout(self, booking, description):
        self.amounts.append(booking.amount_yen)
        return f"https://checkout.example/{booking.id}", f"cs_{booking.id}"

    def parse_webhook(self, payload, signature):
        if signature != "good":
            raise ValueError("bad signature")
        return self.next_event


@pytest.fixture
def now(monkeypatch):
    current = {"t": NOW}
    monkeypatch.setattr(clock, "utcnow", lambda: current["t"])
    return current


class StubPayPal:
    def __init__(self):
        self.captured = []
        self.result = None

    def create_checkout(self, booking, description):
        return f"https://paypal.example/{booking.id}", f"ORDER{booking.id}"

    def capture(self, order_id):
        self.captured.append(order_id)
        return self.result


def make_app(tmp_path, payments=None, vpn=None, trial_minutes=0, screenshot_max_mb=250, site_password="", free_mode=False, invite_only=False, simple_mode=False, max_booking_hours=0, tester_db="", base_url="", vr_base_url=""):
    extra = {"base_url": base_url, "secure_cookies": base_url.startswith("https://")} if base_url else {}
    settings = Settings(
        **extra,
        vr_base_url=vr_base_url,
        tester_db=tester_db,
        max_booking_hours=max_booking_hours,
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        secret_key="test",
        admin_emails=frozenset({"admin@example.com"}),
        agent_start_lead_seconds=120,
        trial_minutes=trial_minutes,
        media_dir=str(tmp_path / "media"),
        screenshot_max_mb=screenshot_max_mb,
        site_password=site_password,
        free_mode=free_mode,
        invite_only=invite_only,
        simple_mode=simple_mode,
    )
    vpn = vpn or FakeVpn()
    if payments is None:
        payments = {"fake": FakePayments()}
    elif not isinstance(payments, dict):
        payments = {"stripe": payments}
    app = create_app(settings, payments=payments, vpn=vpn)
    return app, vpn


def signup(client, email, meta=""):
    meta = meta if meta is not None else None
    if meta == "":
        meta = "q_" + email.split("@")[0]
    r = client.post("/signup", data={"email": email, "password": "password123", "agree": "1"}, follow_redirects=False)
    assert r.status_code == 303
    if meta:
        client.post("/account", data={"meta_username": meta})


def admin_setup(client):
    """管理者で PC と枠を作り、Agent トークンを返す。"""
    signup(client, "admin@example.com")
    r = client.post("/admin/hosts", data={"name": "PC-1", "vpn_address": "100.64.0.1", "vpn_borrower_tag": "tag:borrower-pc1"})
    token = re.search(r"pcvr_[\w-]+", r.text).group(0)
    # JST 13:00〜14:00 = UTC 04:00〜05:00
    client.post("/admin/slots", data={"host_id": 1, "date": "2026-10-10", "start_time": "13:00", "minutes": 60, "price_yen": 500})
    client.post("/logout")
    return token


@pytest.fixture
def setup(tmp_path, now):
    app, vpn = make_app(tmp_path)
    admin = TestClient(app)
    token = admin_setup(admin)
    user = TestClient(app)
    signup(user, "user@example.com")
    agent = TestClient(app, headers={"Authorization": f"Bearer {token}"})
    return app, vpn, user, agent


def db(app):
    return app.state.Session()


def test_landing_page_renders(tmp_path, now):
    app, _ = make_app(tmp_path)
    c = TestClient(app)
    r = c.get("/")
    assert r.status_code == 200
    # トップは入口だけ: Geaspec AI と Geaspec VR へ分かれる (ゲーム開発はやめた)
    assert "みんなで使う、" in r.text and "必要な人と分け合う" in r.text and 'href="#lend"' in r.text and 'href="/ai"' in r.text and 'href="/vrchat"' in r.text and "準備中" in r.text
    assert 'href="/gamedev"' in r.text and "Geaspec Studio" in r.text
    # 本体の上のメニューには、サービスへのリンクを並べない (入口はページの中のカード)
    nav = r.text.split('<nav class="nav-desktop"', 1)[1].split("</nav>", 1)[0]
    assert 'href="/ai"' not in nav and 'href="/gamedev"' not in nav and 'href="/vrchat"' not in nav
    # レンタルの言葉や、VRAM を合算して 1 つのメモリに見せる表現は使わない
    assert "GPU をさがす" not in r.text and "VRAM増強" not in r.text and "28GB" not in r.text
    assert "だれかのパソコンの AI が答えます" in r.text and "1 つの大きなメモリにはなりません" in c.get("/ai").text
    # Geaspec AI: 頼む・依頼一覧・貸し出し (どれも準備中で、始まったら知らせる登録)
    for path in ("/ai", "/ai/requests", "/ai/host", "/gamedev", "/gamedev/requests", "/gamedev/host"):
        page = c.get(path)
        assert page.status_code == 200 and "準備中" in page.text and 'action="/waitlist"' in page.text, path
        base = "/" + path.split("/")[1]
        assert f'href="{base}/requests"' in page.text and f'href="{base}/host"' in page.text
    # カタカナの読みでも見つかるように (タイトル・説明・検索エンジン向けのサイト名)
    assert "<title>Geaspec（ギアスペック）" in r.text and '"alternateName": ["ギアスペック"]' in r.text
    # もとのトップページは /vrchat にそのまま残っている
    v = c.get("/vrchat")
    assert v.status_code == 200
    # Geaspec VR のページは淡い青 (ロゴも Geaspec VR)。トップはミントのまま
    assert 'class=" theme-vr"' in v.text and '<a class="logo-sub" href="/vrchat">VR</a>' in v.text and '<a class="logo" href="/"' in v.text
    assert "theme-vr" not in r.text and "theme-vr" in c.get("/slots").text
    assert "PC版VRChat</mark>を。" in v.text and "<title>Geaspec VR | PC版VRChat" in v.text and 'id="register"' in v.text and "準備中" in v.text and "必要なもの" in v.text


def test_slot_creation_converts_jst_to_utc(setup):
    app, *_ = setup
    slot = db(app).get(Slot, 1)
    assert slot.start_at == dt.datetime(2026, 10, 10, 4, 0)
    assert slot.end_at == dt.datetime(2026, 10, 10, 5, 0)


def test_non_admin_cannot_open_admin(setup):
    _, _, user, _ = setup
    assert user.get("/admin").status_code == 404


def test_booking_requires_meta_username(tmp_path, now):
    app, _ = make_app(tmp_path)
    admin_setup(TestClient(app))
    user = TestClient(app)
    signup(user, "nometa@example.com", meta=None)
    user.post("/slots/1/book")
    assert db(app).query(Booking).count() == 0


def test_full_session_flow(setup, now):
    app, vpn, user, agent = setup

    # 予約 (Fake 決済なので即確定し、VPN キーが発行される)
    r = user.post("/slots/1/book", follow_redirects=False)
    assert r.headers["location"] == "/bookings/1"
    booking_page = user.get("/bookings/1").text
    assert "tskey-auth-1" in booking_page
    assert "100.64.0.1" in booking_page
    assert vpn.issued == [("tag:borrower-pc1", 7200)]

    # 埋まった枠は一覧から消える
    assert '/confirm"' not in user.get("/slots").text  # 予約できる枠のボタンがない

    # 開始 2 分前より前は何もしない。次の予約だけ知らせる (Agent が「あと何分で開始」と Meta ユーザー名を出す)
    assert agent.get("/api/agent/poll").json() == {
        "action": "none",
        "next": {
            "booking_id": 1,
            "starts_at": "2026-10-10T04:00:00Z",
            "ends_at": "2026-10-10T04:55:00Z",
            "starts_in_seconds": 3600,
            "borrower_meta_username": "q_user",
            "vd_ready": False,
            "vd_ready_at": None,
            "upcoming_meta_usernames": ["q_user"],
            "vd_max_usernames": 4,
        },
    }
    assert "あと 1時間0分 で開始します" in booking_page

    # 開始 2 分前になると開始指示
    now["t"] = dt.datetime(2026, 10, 10, 3, 58, 30)
    job = agent.get("/api/agent/poll").json()
    assert job["action"] == "start"
    assert job["booking_id"] == 1
    assert job["borrower_meta_username"] == "q_user"
    assert job["remaining_seconds"] == 3390  # 13:58:30 から 13:55 (最後の 5 分は片づけと次の準備)

    assert agent.post("/api/agent/bookings/1/started").json()["status"] == "active"
    assert agent.get("/api/agent/bookings/1").json()["status"] == "active"

    now["t"] = dt.datetime(2026, 10, 10, 5, 0, 5)
    r = agent.post("/api/agent/bookings/1/finished", json={"clean": True, "end_reason": "duration_elapsed", "errors": []})
    assert r.json()["status"] == "completed"
    assert vpn.revoked == [("k1", "tag:borrower-pc1")]
    b = db(app).get(Booking, 1)
    assert b.clean is True and b.vpn_auth_key == ""


def test_agent_restart_resumes_or_cleans_up(setup, now):
    app, _, user, agent = setup
    user.post("/slots/1/book")
    now["t"] = dt.datetime(2026, 10, 10, 4, 0)
    agent.get("/api/agent/poll")
    agent.post("/api/agent/bookings/1/started")

    now["t"] = dt.datetime(2026, 10, 10, 4, 30)
    job = agent.get("/api/agent/poll").json()
    assert job["action"] == "start" and job["resume"] is True and job["remaining_seconds"] == 1500

    now["t"] = dt.datetime(2026, 10, 10, 5, 10)
    assert agent.get("/api/agent/poll").json() == {"action": "cleanup", "booking_id": 1}


def test_unstarted_booking_expires_and_revokes_vpn(setup, now):
    app, vpn, user, agent = setup
    user.post("/slots/1/book")
    now["t"] = dt.datetime(2026, 10, 10, 6, 0)  # PC がずっとオフラインだった
    assert agent.get("/api/agent/poll").json() == {"action": "none", "next": None}
    b = db(app).get(Booking, 1)
    assert b.status == BookingStatus.EXPIRED
    assert "返金" in b.note
    assert vpn.revoked


def test_admin_cancel_is_visible_to_agent(tmp_path, now):
    app, vpn = make_app(tmp_path)
    admin = TestClient(app)
    token = admin_setup(admin)
    user = TestClient(app)
    signup(user, "user@example.com")
    user.post("/slots/1/book")
    agent = TestClient(app, headers={"Authorization": f"Bearer {token}"})
    now["t"] = dt.datetime(2026, 10, 10, 4, 0)
    agent.get("/api/agent/poll")
    agent.post("/api/agent/bookings/1/started")

    admin.post("/login", data={"email": "admin@example.com", "password": "password123"})
    admin.post("/admin/bookings/1/cancel")
    assert agent.get("/api/agent/bookings/1").json()["status"] == "cancelled"
    assert "返金" in db(app).get(Booking, 1).note


def test_agent_api_rejects_bad_token_and_other_hosts_booking(setup, now):
    app, _, user, agent = setup
    assert TestClient(app).get("/api/agent/poll").status_code == 401
    bad = TestClient(app, headers={"Authorization": "Bearer pcvr_wrong"})
    assert bad.get("/api/agent/poll").status_code == 401

    user.post("/slots/1/book")
    s = db(app)
    other = Host(name="PC-2", token_hash="x" * 64)
    s.add(other)
    s.commit()
    from app.security import hash_token

    other.token_hash = hash_token("pcvr_other")
    s.commit()
    other_agent = TestClient(app, headers={"Authorization": "Bearer pcvr_other"})
    assert other_agent.get("/api/agent/bookings/1").status_code == 404


def test_stripe_flow_hold_and_webhook(tmp_path, now):
    stripe = StubStripe()
    app, vpn = make_app(tmp_path, payments=stripe)
    admin_setup(TestClient(app))
    a = TestClient(app)
    signup(a, "a@example.com")
    b = TestClient(app)
    signup(b, "b@example.com")

    r = a.post("/slots/1/book", follow_redirects=False)
    assert r.headers["location"] == "https://checkout.example/1"
    # 支払い待ちの間は他の人は予約できない
    b.post("/slots/1/book")
    assert db(app).query(Booking).count() == 1

    # 署名が不正な Webhook は拒否
    assert TestClient(app).post("/stripe/webhook", content=b"{}", headers={"stripe-signature": "bad"}).status_code == 400

    stripe.next_event = WebhookResult("paid", 1, "cs_1")
    hook = TestClient(app).post("/stripe/webhook", content=b"{}", headers={"stripe-signature": "good"})
    assert hook.status_code == 200
    assert db(app).get(Booking, 1).status == BookingStatus.CONFIRMED
    # 重複して届いても VPN キーは 1 回だけ
    TestClient(app).post("/stripe/webhook", content=b"{}", headers={"stripe-signature": "good"})
    assert len(vpn.issued) == 1


def test_late_payment_after_slot_taken_is_flagged_for_refund(tmp_path, now):
    stripe = StubStripe()
    app, _ = make_app(tmp_path, payments=stripe)
    admin_setup(TestClient(app))
    a = TestClient(app)
    signup(a, "a@example.com")
    b = TestClient(app)
    signup(b, "b@example.com")

    a.post("/slots/1/book")
    now["t"] = NOW + dt.timedelta(minutes=40)  # A の確保時間が切れた
    b.post("/slots/1/book")
    stripe.next_event = WebhookResult("paid", 2, "cs_2")
    TestClient(app).post("/stripe/webhook", content=b"{}", headers={"stripe-signature": "good"})
    stripe.next_event = WebhookResult("paid", 1, "cs_1")
    TestClient(app).post("/stripe/webhook", content=b"{}", headers={"stripe-signature": "good"})

    s = db(app)
    assert s.get(Booking, 2).status == BookingStatus.CONFIRMED
    late = s.get(Booking, 1)
    assert late.status == BookingStatus.CANCELLED and "返金" in late.note


def test_login_rejects_open_redirect(setup):
    app, *_ = setup
    c = TestClient(app)
    r = c.post("/login", data={"email": "user@example.com", "password": "password123", "next": "//evil.example"}, follow_redirects=False)
    assert r.headers["location"] == "/slots"


def test_overlapping_slot_is_rejected(setup):
    app, *_ = setup
    admin = TestClient(app)
    admin.post("/login", data={"email": "admin@example.com", "password": "password123"})
    admin.post("/admin/slots", data={"host_id": 1, "date": "2026-10-10", "start_time": "13:30", "minutes": 60, "price_yen": 500})
    assert db(app).query(Slot).count() == 1


def test_tailscale_provider_calls_api():
    calls = []

    def handler(request: httpx.Request):
        calls.append((request.method, request.url.path))
        if request.method == "POST":
            return httpx.Response(200, json={"id": "kid", "key": "tskey-auth-xyz"})
        if request.method == "GET":
            return httpx.Response(200, json={"devices": [
                {"id": "d1", "name": "quest", "tags": ["tag:borrower-pc1"]},
                {"id": "d2", "name": "lender-pc", "tags": ["tag:host"]},
            ]})
        return httpx.Response(200)

    client = httpx.Client(base_url=TailscaleVpn.API, transport=httpx.MockTransport(handler))
    ts = TailscaleVpn("tskey-api-x", client=client)
    grant = ts.issue("tag:borrower-pc1", 3600, "booking-1")
    assert grant.auth_key == "tskey-auth-xyz"
    ts.revoke("kid", "tag:borrower-pc1")
    assert ("DELETE", "/api/v2/tailnet/-/keys/kid") in calls
    assert ("DELETE", "/api/v2/device/d1") in calls
    assert ("DELETE", "/api/v2/device/d2") not in calls


def test_trial_makes_first_30_minutes_free(tmp_path, now):
    stripe = StubStripe()
    app, _ = make_app(tmp_path, payments=stripe, trial_minutes=30)
    admin = TestClient(app)
    admin_setup(admin)  # 60分 500円
    admin.post("/login", data={"email": "admin@example.com", "password": "password123"})
    # 30分 300円の枠 → 初回は全額無料
    admin.post("/admin/slots", data={"host_id": 1, "date": "2026-10-11", "start_time": "13:00", "minutes": 30, "price_yen": 300})

    user = TestClient(app)
    signup(user, "new@example.com", meta="newbie_quest")
    page = user.get("/slots/1/confirm").text
    assert "250円" in page and "初回 30 分無料" in page

    # 60分枠: 前半30分ぶん (250円) 引いて 250円をカードで
    r = user.post("/slots/1/book", follow_redirects=False)
    assert r.headers["location"] == "https://checkout.example/1"
    assert stripe.amounts == [250]

    # 支払い待ちの間は、2件目に無料は付かない
    assert "無料で予約する" not in user.get("/slots/2/confirm").text


def test_trial_free_slot_skips_payment_and_is_once_per_meta_username(tmp_path, now):
    stripe = StubStripe()
    app, vpn = make_app(tmp_path, payments=stripe, trial_minutes=30)
    admin = TestClient(app)
    admin_setup(admin)
    admin.post("/login", data={"email": "admin@example.com", "password": "password123"})
    admin.post("/admin/slots", data={"host_id": 1, "date": "2026-10-11", "start_time": "13:00", "minutes": 30, "price_yen": 300})

    first = TestClient(app)
    signup(first, "first@example.com", meta="Same_Quest")
    r = first.post("/slots/2/book", follow_redirects=False)
    assert r.headers["location"] == "/bookings/1"
    b = db(app).get(Booking, 1)
    assert (b.status, b.amount_yen, b.discount_yen, b.payment_provider) == ("confirmed", 0, 300, "free")
    assert vpn.issued  # 無料でも VPN キーは発行される

    # 別のメールアドレスでも、同じ Meta ユーザー名なら無料は 1 回だけ
    second = TestClient(app)
    signup(second, "second@example.com", meta="same_quest")
    second.post("/slots/1/book")
    assert stripe.amounts == [500]


def test_multiple_providers_ask_for_payment_method(tmp_path, now):
    stripe, paypal = StubStripe(), StubPayPal()
    app, _ = make_app(tmp_path, payments={"stripe": stripe, "paypal": paypal})
    admin_setup(TestClient(app))
    user = TestClient(app)
    signup(user, "u@example.com")
    r = user.post("/slots/1/book", follow_redirects=False)
    assert r.headers["location"] == "/slots/1/confirm"
    page = user.get("/slots/1/confirm").text
    assert "クレジットカードで支払う" in page and "PayPalで支払う" in page
    assert db(app).query(Booking).count() == 0  # 選ぶまでは枠を確保しない


def test_paypal_return_captures_and_confirms(tmp_path, now):
    paypal = StubPayPal()
    app, vpn = make_app(tmp_path, payments={"paypal": paypal})
    admin_setup(TestClient(app))
    user = TestClient(app)
    signup(user, "u@example.com")
    r = user.post("/slots/1/book", data={"provider": "paypal"}, follow_redirects=False)
    assert r.headers["location"] == "https://paypal.example/1"

    # token が違えば 404
    assert user.get("/payments/paypal/return?booking_id=1&token=WRONG").status_code == 404

    paypal.result = CaptureResult(False, detail="status=APPROVED")
    user.get("/payments/paypal/return?booking_id=1&token=ORDER1")
    assert db(app).get(Booking, 1).status == BookingStatus.PENDING_PAYMENT

    paypal.result = CaptureResult(True, 500, 1)
    r = user.get("/payments/paypal/return?booking_id=1&token=ORDER1", follow_redirects=False)
    assert r.headers["location"] == "/bookings/1"
    assert db(app).get(Booking, 1).status == BookingStatus.CONFIRMED
    # リロードしても二重に capture しない
    user.get("/payments/paypal/return?booking_id=1&token=ORDER1")
    assert paypal.captured == ["ORDER1", "ORDER1"]
    assert len(vpn.issued) == 1


def test_paypal_does_not_capture_when_slot_was_taken(tmp_path, now):
    paypal = StubPayPal()
    app, _ = make_app(tmp_path, payments={"paypal": paypal, "fake": FakePayments()})
    admin_setup(TestClient(app))
    a = TestClient(app)
    signup(a, "a@example.com")
    a.post("/slots/1/book", data={"provider": "paypal"})
    now["t"] = NOW + dt.timedelta(minutes=40)  # A の確保時間が切れ、B が先に確定
    b = TestClient(app)
    signup(b, "b@example.com")
    b.post("/slots/1/book", data={"provider": "fake"})

    a.get("/payments/paypal/return?booking_id=1&token=ORDER1")
    assert paypal.captured == []  # お金は動かない
    late = db(app).get(Booking, 1)
    assert late.status == BookingStatus.CANCELLED and "未請求" in late.note


def test_paypal_gateway_against_api():
    calls = []

    def handler(request: httpx.Request):
        calls.append((request.method, request.url.path))
        if request.url.path == "/v1/oauth2/token":
            return httpx.Response(200, json={"access_token": "A"})
        if request.url.path == "/v2/checkout/orders":
            body = json.loads(request.content)
            assert body["purchase_units"][0]["amount"] == {"currency_code": "JPY", "value": "800"}
            return httpx.Response(201, json={"id": "O1", "links": [{"rel": "payer-action", "href": "https://paypal/approve"}]})
        if request.url.path == "/v2/checkout/orders/O1/capture":
            return httpx.Response(201, json={"status": "COMPLETED", "purchase_units": [{"payments": {"captures": [
                {"status": "COMPLETED", "custom_id": "5", "amount": {"currency_code": "JPY", "value": "800"}}]}}]})
        return httpx.Response(404)

    settings = Settings(paypal_client_id="id", paypal_client_secret="secret")
    gw = PayPalPayments(settings, client=httpx.Client(base_url="https://api", transport=httpx.MockTransport(handler)))

    class B:
        id = 5
        amount_yen = 800

    assert gw.create_checkout(B(), "test") == ("https://paypal/approve", "O1")
    assert gw.capture("O1") == CaptureResult(True, 800, 5)


def test_signup_records_ad_source(tmp_path, now):
    app, _ = make_app(tmp_path)
    c = TestClient(app)
    c.get("/?ref=himari-ryokan")
    signup(c, "from-ad@example.com")
    from app.models import User

    assert db(app).query(User).filter_by(email="from-ad@example.com").one().signup_ref == "himari-ryokan"


def test_early_end_by_lender_is_flagged_for_refund(setup, now):
    app, _, user, agent = setup
    user.post("/slots/1/book")
    now["t"] = dt.datetime(2026, 10, 10, 4, 0)
    agent.get("/api/agent/poll")
    agent.post("/api/agent/bookings/1/started")
    now["t"] = dt.datetime(2026, 10, 10, 4, 20)
    agent.post("/api/agent/bookings/1/finished", json={"clean": True, "end_reason": "keyboard_interrupt"})
    assert "35 分前に終了" in db(app).get(Booking, 1).note  # 使える終わり (13:55) まで


def test_borrower_can_end_now_and_the_pc_cleans_up_right_away(setup, now):
    """早く遊び終わったら「いま終わる」。PC のアプリは予約が終わったことに気づいて、すぐにログイン情報を消す。"""
    from app import invite

    app, _, user, agent = setup
    user.post("/slots/1/book")
    # 始まる前は押せない
    user.post("/bookings/1/end")
    assert db(app).get(Booking, 1).status == "confirmed"
    now["t"] = dt.datetime(2026, 10, 10, 4, 0)
    agent.get("/api/agent/poll")
    agent.post("/api/agent/bookings/1/started")
    page = user.get("/bookings/1").text
    assert 'action="/bookings/1/end"' in page and "いま終わる" in page

    now["t"] = dt.datetime(2026, 10, 10, 4, 20)
    user.post("/bookings/1/end")
    b = db(app).get(Booking, 1)
    assert b.status == "completed" and b.end_reason == "borrower_ended" and "残り 35 分" in b.note
    # PC のアプリは予約の状態を見て止まり、いつもの終了処理のあとに報告する
    assert agent.get("/api/agent/bookings/1").json()["status"] == "completed"
    agent.post("/api/agent/bookings/1/finished", json={"clean": True, "end_reason": "server_cancelled"})
    b = db(app).get(Booking, 1)
    assert b.end_reason == "borrower_ended" and "返金" not in b.note and b.finished_at is not None


def test_discord_bot_ends_a_booking_only_with_the_signature(setup, now):
    from app import invite

    app, _, user, agent = setup
    user.post("/slots/1/book")
    now["t"] = dt.datetime(2026, 10, 10, 4, 0)
    agent.get("/api/agent/poll")
    agent.post("/api/agent/bookings/1/started")
    bot = TestClient(app)  # 合言葉や Cookie なしで呼ぶ
    assert bot.post("/api/bot/bookings/1/end").status_code == 403
    assert bot.post("/api/bot/bookings/1/end", headers={"X-Geaspec-Signature": "x"}).status_code == 403
    secret = app.state.settings.secret_key
    r = bot.post("/api/bot/bookings/1/end", headers={"X-Geaspec-Signature": invite.bot_signature(secret, 1)})
    assert r.json() == {"ok": True} and db(app).get(Booking, 1).status == "completed"
    # もう終わっている
    r = bot.post("/api/bot/bookings/1/end", headers={"X-Geaspec-Signature": invite.bot_signature(secret, 1)})
    assert r.json() == {"ok": False}


def make_zip(names):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for n in names:
            zf.writestr(n, b"\x89PNG fake " + n.encode())
    return buf.getvalue()


def finish_session(setup, now):
    app, vpn, user, agent = setup
    user.post("/slots/1/book")
    now["t"] = dt.datetime(2026, 10, 10, 4, 0)
    agent.get("/api/agent/poll")
    agent.post("/api/agent/bookings/1/started")
    now["t"] = dt.datetime(2026, 10, 10, 5, 0, 5)
    return app, user, agent


def test_screenshots_reach_only_the_borrower(setup, now, tmp_path):
    app, user, agent = finish_session(setup, now)
    data = make_zip(["2026-10/VRChat_1.png", "2026-10/VRChat_2.png"])
    r = agent.post("/api/agent/bookings/1/screenshots?count=2", content=data, headers={"Content-Type": "application/zip"})
    assert r.json() == {"ok": True, "count": 2, "append_supported": True}
    agent.post("/api/agent/bookings/1/finished", json={"clean": True, "end_reason": "duration_elapsed"})

    page = user.get("/bookings/1").text
    assert "スクリーンショット 2 枚をダウンロード" in page
    dl = user.get("/bookings/1/screenshots")
    assert dl.status_code == 200 and dl.content == data
    assert "attachment" in dl.headers["content-disposition"]

    # 運営 (管理者) でもダウンロードできない。管理画面には枚数だけ
    admin = TestClient(app)
    admin.post("/login", data={"email": "admin@example.com", "password": "password123"})
    assert admin.get("/bookings/1/screenshots").status_code == 404
    assert "2 枚" in admin.get("/admin/bookings/1").text
    assert "ダウンロード（zip）" not in admin.get("/bookings/1").text

    other = TestClient(app)
    signup(other, "other@example.com")
    assert other.get("/bookings/1/screenshots").status_code == 404


def test_screenshots_expire_after_seven_days(setup, now, tmp_path):
    app, user, agent = finish_session(setup, now)
    agent.post("/api/agent/bookings/1/screenshots", content=make_zip(["a.png"]))
    files = list((tmp_path / "media" / "screenshots").iterdir())
    assert len(files) == 1

    now["t"] = dt.datetime(2026, 10, 17, 5, 1)  # 7日後
    agent.get("/api/agent/poll")  # 定期的な問い合わせのついでに掃除される
    assert list((tmp_path / "media" / "screenshots").iterdir()) == []
    assert user.get("/bookings/1/screenshots").status_code == 404
    assert "ダウンロード（zip）" not in user.get("/bookings/1").text


def test_screenshot_upload_rejects_non_images_and_other_hosts(setup, now, tmp_path):
    app, user, agent = finish_session(setup, now)
    assert agent.post("/api/agent/bookings/1/screenshots", content=b"not a zip").status_code == 400
    assert agent.post("/api/agent/bookings/1/screenshots", content=make_zip(["evil.exe"])).status_code == 400
    assert agent.post("/api/agent/bookings/1/screenshots", content=make_zip(["../evil.png"])).status_code == 400
    assert agent.post("/api/agent/bookings/1/screenshots", content=make_zip(["/abs.png"])).status_code == 400
    assert agent.post("/api/agent/bookings/1/screenshots", content=make_zip(["C:/evil.png"])).status_code == 400
    assert agent.post("/api/agent/bookings/1/screenshots", content=make_zip(["C:\\evil.png"])).status_code == 400
    assert agent.post("/api/agent/bookings/1/screenshots", content=make_zip(["a/./b.png"])).status_code == 400
    assert list((tmp_path / "media" / "screenshots").iterdir()) == []
    assert TestClient(app).post("/api/agent/bookings/1/screenshots", content=make_zip(["a.png"])).status_code == 401

    # 別の貸し手トークン (PC-2) は PC-1 の予約にアップロードも append もできない (404)
    admin = TestClient(app)
    admin.post("/login", data={"email": "admin@example.com", "password": "password123"})
    r = admin.post("/admin/hosts", data={"name": "PC-2", "vpn_address": "100.64.0.2", "vpn_borrower_tag": "tag:borrower-pc2"})
    other_token = re.search(r"pcvr_[\w-]+", r.text).group(0)
    other_agent = TestClient(app, headers={"Authorization": f"Bearer {other_token}"})
    assert other_agent.post("/api/agent/bookings/1/screenshots", content=make_zip(["a.png"])).status_code == 404
    assert other_agent.post("/api/agent/bookings/1/screenshots?append=1", content=make_zip(["a.png"])).status_code == 404
    assert list((tmp_path / "media" / "screenshots").iterdir()) == []


def test_screenshot_upload_rejects_unstarted_finished_cancelled_and_expired_bookings(setup, now, tmp_path):
    app, vpn, user, agent = setup
    user.post("/slots/1/book")
    # 開始時刻前の未開始 (CONFIRMED) にはアップロードできない
    now["t"] = dt.datetime(2026, 10, 10, 3, 59)
    assert agent.post("/api/agent/bookings/1/screenshots", content=make_zip(["a.png"])).status_code == 409
    assert agent.post("/api/agent/bookings/1/screenshots?append=1", content=make_zip(["a.png"])).status_code == 409

    # 開始後は OK。/finished 完了後は上書きも append も 409 で拒否され、既存 zip と期限は変わらない
    now["t"] = dt.datetime(2026, 10, 10, 4, 0)
    agent.post("/api/agent/bookings/1/started")
    assert agent.post("/api/agent/bookings/1/screenshots", content=make_zip(["a.png"])).status_code == 200
    assert agent.post("/api/agent/bookings/1/finished", json={"clean": True, "end_reason": "duration_elapsed"}).status_code == 200
    before = db(app).get(Booking, 1)
    before_file, before_exp = before.screenshots_file, before.screenshots_expires_at

    now["t"] = dt.datetime(2026, 10, 11, 4, 0)
    assert agent.post("/api/agent/bookings/1/screenshots", content=make_zip(["overwrite.png"])).status_code == 409
    assert agent.post("/api/agent/bookings/1/screenshots?append=1", content=make_zip(["extra.png"])).status_code == 409
    after = db(app).get(Booking, 1)
    assert (after.screenshots_file, after.screenshots_count, after.screenshots_expires_at) == (before_file, 1, before_exp)

    # キャンセル済み / 期限切れ / 支払い待ちも 409
    for st in (BookingStatus.CANCELLED, BookingStatus.EXPIRED, BookingStatus.PENDING_PAYMENT):
        with db(app) as s:
            b = s.get(Booking, 1)
            b.status = st
            b.finished_at = None
            s.commit()
        assert agent.post("/api/agent/bookings/1/screenshots", content=make_zip(["x.png"])).status_code == 409
        assert agent.post("/api/agent/bookings/1/screenshots?append=1", content=make_zip(["x.png"])).status_code == 409


def test_screenshot_upload_confirmed_before_start_rejected_and_after_start_accepted(setup, now, tmp_path):
    """/started が失敗して CONFIRMED のままでも、開始時刻前なら 409・開始時刻後なら受け付ける。"""
    app, vpn, user, agent = setup
    user.post("/slots/1/book")
    now["t"] = dt.datetime(2026, 10, 10, 3, 59, 59)
    assert agent.post("/api/agent/bookings/1/screenshots", content=make_zip(["early.png"])).status_code == 409

    # 開始時刻 (04:00) を過ぎたら /started 未到達の CONFIRMED のままでも受け付ける
    now["t"] = dt.datetime(2026, 10, 10, 4, 0, 0)
    r1 = agent.post("/api/agent/bookings/1/screenshots?count=1", content=make_zip(["p1.png"]))
    assert r1.status_code == 200 and r1.json() == {"ok": True, "count": 1, "append_supported": True}
    r2 = agent.post("/api/agent/bookings/1/screenshots?count=1&append=1", content=make_zip(["p2.png"]))
    assert r2.status_code == 200 and r2.json() == {"ok": True, "count": 2, "append_supported": True}
    agent.post("/api/agent/bookings/1/finished", json={"clean": True, "end_reason": "duration_elapsed"})
    with zipfile.ZipFile(io.BytesIO(user.get("/bookings/1/screenshots").content)) as zf:
        assert zf.namelist() == ["p1.png", "p2.png"]


def test_screenshots_fallback_after_30min_without_finished_and_blocks_late_append(setup, now, tmp_path):
    """/finished 不達でも、貸し出し終了時刻と最終写真受信の両方から 30 分たてば公開し以降の追記を 409 で遮断する。"""
    app, vpn, user, agent = setup
    user.post("/slots/1/book")
    now["t"] = dt.datetime(2026, 10, 10, 4, 0)
    agent.post("/api/agent/bookings/1/started")
    # 枠の終了時刻は 05:00。04:55 に 1 回目、05:05 に 2 回目を受信 (/finished は届かない)
    now["t"] = dt.datetime(2026, 10, 10, 4, 55)
    assert agent.post("/api/agent/bookings/1/screenshots?count=1", content=make_zip(["p1.png"])).status_code == 200
    now["t"] = dt.datetime(2026, 10, 10, 5, 5)
    assert agent.post("/api/agent/bookings/1/screenshots?count=1&append=1", content=make_zip(["p2.png"])).status_code == 200

    # 終了時刻 (05:00) から 34 分後でも、最終写真受信 (05:05) から 29 分なのでまだ非公開
    now["t"] = dt.datetime(2026, 10, 10, 5, 34)
    assert user.get("/bookings/1/screenshots").status_code == 404
    assert "ダウンロード（zip）" not in user.get("/bookings/1").text

    # 両方から 30 分経過 (05:35) で、finished_at が None のままでも予約ページ表示 & ダウンロード可
    now["t"] = dt.datetime(2026, 10, 10, 5, 35)
    assert "スクリーンショット 2 枚をダウンロード" in user.get("/bookings/1").text
    dl = user.get("/bookings/1/screenshots")
    assert dl.status_code == 200
    with zipfile.ZipFile(io.BytesIO(dl.content)) as zf:
        assert zf.namelist() == ["p1.png", "p2.png"]

    # 受け取れるようになった後の追記・上書きは競合防止のため 409 で拒否される
    assert agent.post("/api/agent/bookings/1/screenshots?append=1", content=make_zip(["late.png"])).status_code == 409
    assert agent.post("/api/agent/bookings/1/screenshots", content=make_zip(["late2.png"])).status_code == 409


def test_agent_finished_returns_503_when_lock_busy_and_purge_cleans_unused_locks(setup, now, tmp_path, monkeypatch):
    from app import services

    app, user, agent = finish_session(setup, now)
    assert agent.post("/api/agent/bookings/1/screenshots", content=make_zip(["a.png"])).status_code == 200
    lock_file = tmp_path / "media" / ".locks" / "booking-1.lock"
    assert lock_file.exists()

    # /finished のロック待ち切れは 500 ではなく 503 を返す
    def busy_acquire(self):
        raise services.ScreenshotUploadError(503, "screenshot lock busy")

    monkeypatch.setattr(services.ScreenshotFileLock, "acquire", busy_acquire)
    r503 = agent.post("/api/agent/bookings/1/finished", json={"clean": True, "end_reason": "duration_elapsed"})
    assert r503.status_code == 503
    monkeypatch.undo()

    # 使用中のロックファイルは掃除で消さない
    held = services.ScreenshotFileLock(tmp_path / "media", 1)
    held.acquire()
    try:
        assert services.cleanup_booking_lock(tmp_path / "media", 1) is False
        assert lock_file.exists()
    finally:
        held.release()

    # 期限切れ掃除で使用中でないロックファイルも片づく
    assert agent.post("/api/agent/bookings/1/finished", json={"clean": True, "end_reason": "duration_elapsed"}).status_code == 200
    now["t"] = dt.datetime(2026, 10, 17, 5, 1)
    agent.get("/api/agent/poll")
    assert list((tmp_path / "media" / "screenshots").iterdir()) == []
    assert not lock_file.exists()


def test_screenshots_allowed_after_borrower_end_now_and_hidden_until_finished(setup, now, tmp_path):
    app, vpn, user, agent = setup
    user.post("/slots/1/book")
    now["t"] = dt.datetime(2026, 10, 10, 4, 0)
    agent.post("/api/agent/bookings/1/started")
    now["t"] = dt.datetime(2026, 10, 10, 4, 20)
    # 借り手が「いま終わる」を押すと status=COMPLETED, finished_at=None になる
    assert user.post("/bookings/1/end", follow_redirects=False).status_code == 303
    assert db(app).get(Booking, 1).status == BookingStatus.COMPLETED
    assert db(app).get(Booking, 1).finished_at is None

    # 分割送信中 (/finished 前) はアップロードできるが、借り手からはまだ見えず 404
    assert agent.post("/api/agent/bookings/1/screenshots?count=1", content=make_zip(["p1.png"])).status_code == 200
    assert user.get("/bookings/1/screenshots").status_code == 404
    assert "ダウンロード（zip）" not in user.get("/bookings/1").text

    assert agent.post("/api/agent/bookings/1/screenshots?count=1&append=1", content=make_zip(["p2.png"])).status_code == 200
    assert user.get("/bookings/1/screenshots").status_code == 404

    # /finished 後に全枚数が 1 つの zip として公開される
    assert agent.post("/api/agent/bookings/1/finished", json={"clean": True, "end_reason": "borrower_ended"}).status_code == 200
    assert "スクリーンショット 2 枚をダウンロード" in user.get("/bookings/1").text
    dl = user.get("/bookings/1/screenshots")
    assert dl.status_code == 200
    with zipfile.ZipFile(io.BytesIO(dl.content)) as zf:
        assert zf.namelist() == ["p1.png", "p2.png"]


def test_screenshot_upload_size_limit(tmp_path, now):
    app, _ = make_app(tmp_path, screenshot_max_mb=0)
    token = admin_setup(TestClient(app))
    user = TestClient(app)
    signup(user, "u@example.com")
    user.post("/slots/1/book")
    agent = TestClient(app, headers={"Authorization": f"Bearer {token}"})
    agent.post("/api/agent/bookings/1/started")
    assert agent.post("/api/agent/bookings/1/screenshots", content=make_zip(["a.png"])).status_code == 413
    assert list((tmp_path / "media" / "screenshots").iterdir()) == []


def test_screenshots_append_merges_multiple_batches_and_is_idempotent(setup, now, tmp_path):
    app, user, agent = finish_session(setup, now)
    part1 = make_zip(["2026-10/VRChat_1.png", "2026-10/VRChat_2.png"])
    part2 = make_zip(["2026-10/VRChat_3.jpg", "2026-10/VRChat_4.webp"])
    part3 = make_zip(["2026-10/VRChat_5.png"])

    r1 = agent.post("/api/agent/bookings/1/screenshots?count=2", content=part1)
    assert r1.status_code == 200 and r1.json() == {"ok": True, "count": 2, "append_supported": True}
    # 分割送信途中は借り手には公開しない
    assert user.get("/bookings/1/screenshots").status_code == 404

    r2 = agent.post("/api/agent/bookings/1/screenshots?count=2&append=1", content=part2)
    assert r2.status_code == 200 and r2.json() == {"ok": True, "count": 4, "append_supported": True}
    # 同じバッチの再送 (通信タイムアウト後のリトライ) でも重複追加しない
    r2_retry = agent.post("/api/agent/bookings/1/screenshots?count=2&append=1", content=part2)
    assert r2_retry.status_code == 200 and r2_retry.json() == {"ok": True, "count": 4, "append_supported": True}
    r3 = agent.post("/api/agent/bookings/1/screenshots?count=1&append=1", content=part3)
    assert r3.status_code == 200 and r3.json() == {"ok": True, "count": 5, "append_supported": True}

    # 中間ファイルは消され、最新の 1 ファイルだけが残る
    files = list((tmp_path / "media" / "screenshots").iterdir())
    assert len(files) == 1

    # /finished 前の append=0 (既定) は置き換え、再度全バッチを入れて /finished する
    r_replace = agent.post("/api/agent/bookings/1/screenshots?count=2", content=part1)
    assert r_replace.status_code == 200 and r_replace.json() == {"ok": True, "count": 2, "append_supported": True}
    assert agent.post("/api/agent/bookings/1/screenshots?count=2&append=1", content=part2).status_code == 200
    assert agent.post("/api/agent/bookings/1/screenshots?count=1&append=1", content=part3).status_code == 200
    assert len(list((tmp_path / "media" / "screenshots").iterdir())) == 1

    agent.post("/api/agent/bookings/1/finished", json={"clean": True, "end_reason": "duration_elapsed"})
    assert "スクリーンショット 5 枚をダウンロード" in user.get("/bookings/1").text

    dl = user.get("/bookings/1/screenshots")
    assert dl.status_code == 200
    with zipfile.ZipFile(io.BytesIO(dl.content)) as zf:
        expected = [
            "2026-10/VRChat_1.png",
            "2026-10/VRChat_2.png",
            "2026-10/VRChat_3.jpg",
            "2026-10/VRChat_4.webp",
            "2026-10/VRChat_5.png",
        ]
        assert zf.namelist() == expected
        for name in expected:
            assert zf.read(name) == b"\x89PNG fake " + name.encode()


def test_screenshots_append_without_existing_zip_creates_new(setup, now, tmp_path):
    app, user, agent = finish_session(setup, now)
    r = agent.post("/api/agent/bookings/1/screenshots?count=1&append=1", content=make_zip(["only_part2.png"]))
    assert r.status_code == 200 and r.json() == {"ok": True, "count": 1, "append_supported": True}
    agent.post("/api/agent/bookings/1/finished", json={"clean": True, "end_reason": "duration_elapsed"})
    with zipfile.ZipFile(io.BytesIO(user.get("/bookings/1/screenshots").content)) as zf:
        assert zf.namelist() == ["only_part2.png"]


def test_screenshots_append_413_400_and_zip_bomb_preserve_existing_zip(tmp_path, now):
    app, _ = make_app(tmp_path, screenshot_max_mb=1)
    token = admin_setup(TestClient(app))
    user = TestClient(app)
    signup(user, "u@example.com")
    user.post("/slots/1/book")
    agent = TestClient(app, headers={"Authorization": f"Bearer {token}"})
    agent.post("/api/agent/bookings/1/started")

    def make_sized_zip(name: str, payload: bytes, compression=zipfile.ZIP_STORED) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=compression) as zf:
            zf.writestr(name, payload)
        return buf.getvalue()

    part1 = make_sized_zip("p1.png", b"a" * (600 * 1024))
    part2 = make_sized_zip("p2.png", b"b" * (600 * 1024))  # 合計 1.2 MB > 1 MB
    # 送信サイズは数 KB でも展開すると 2 MB になる高圧縮 zip (zip bomb 相当)
    deflated_bomb = make_sized_zip("bomb.png", b"\x00" * (2 * 1024 * 1024), compression=zipfile.ZIP_DEFLATED)
    assert len(deflated_bomb) < 50 * 1024

    assert agent.post("/api/agent/bookings/1/screenshots?count=1", content=part1).status_code == 200
    assert agent.post("/api/agent/bookings/1/screenshots?count=1&append=1", content=part2).status_code == 413
    assert agent.post("/api/agent/bookings/1/screenshots?count=1&append=1", content=deflated_bomb).status_code == 413
    assert agent.post("/api/agent/bookings/1/screenshots?count=1&append=1", content=make_zip(["bad.exe"])).status_code == 400
    assert agent.post("/api/agent/bookings/1/screenshots?count=1&append=1", content=b"not a zip").status_code == 400

    # 失敗しても一時ファイルは残らず、/finished 後に最初のバッチがそのままダウンロードできる
    assert len(list((tmp_path / "media" / "screenshots").iterdir())) == 1
    agent.post("/api/agent/bookings/1/finished", json={"clean": True, "end_reason": "duration_elapsed"})
    dl = user.get("/bookings/1/screenshots")
    assert dl.status_code == 200
    with zipfile.ZipFile(io.BytesIO(dl.content)) as zf:
        assert zf.namelist() == ["p1.png"]
        assert zf.read("p1.png") == b"a" * (600 * 1024)


def test_screenshots_concurrent_append_across_multiple_app_instances(tmp_path, now):
    """別アプリインスタンス (複数ワーカー相当) からの並列 append=1 でもロストアップデートしない。"""
    from concurrent.futures import ThreadPoolExecutor

    app1, _ = make_app(tmp_path)
    token = admin_setup(TestClient(app1))
    user = TestClient(app1)
    signup(user, "u@example.com")
    user.post("/slots/1/book")
    agent1 = TestClient(app1, headers={"Authorization": f"Bearer {token}"})
    agent1.post("/api/agent/bookings/1/started")
    assert agent1.post("/api/agent/bookings/1/screenshots?count=1", content=make_zip(["base.png"])).status_code == 200

    # 同じ DB・同じ media_dir を共有する別アプリインスタンス (= 別ワーカー) を作って並列 append
    app2, _ = make_app(tmp_path)

    def send_batch(idx: int) -> int:
        target_app = app1 if idx % 2 == 0 else app2
        with TestClient(target_app, headers={"Authorization": f"Bearer {token}"}) as client:
            r = client.post(
                f"/api/agent/bookings/1/screenshots?count=1&append=1",
                content=make_zip([f"2026-10/p_{idx}.png"]),
            )
            return r.status_code

    with ThreadPoolExecutor(max_workers=4) as pool:
        codes = list(pool.map(send_batch, range(6)))
    assert codes == [200] * 6

    agent1.post("/api/agent/bookings/1/finished", json={"clean": True, "end_reason": "duration_elapsed"})
    dl = user.get("/bookings/1/screenshots")
    assert dl.status_code == 200
    with zipfile.ZipFile(io.BytesIO(dl.content)) as zf:
        assert set(zf.namelist()) == {"base.png", *(f"2026-10/p_{i}.png" for i in range(6))}
    assert len(list((tmp_path / "media" / "screenshots").iterdir())) == 1


def test_end_to_end_agent_deliver_splits_and_server_merges(setup, now, tmp_path, monkeypatch):
    pytest.importorskip("psutil")
    PIL = pytest.importorskip("PIL.Image")
    import urllib.error
    from urllib.parse import urlsplit

    agent_dir = str(Path(__file__).resolve().parents[2] / "agent")
    if agent_dir not in sys.path:
        sys.path.insert(0, agent_dir)
    import host_agent  # noqa: E402

    app, user, agent_http = finish_session(setup, now)
    shots = tmp_path / "Pictures" / "VRChat"
    (shots / "2026-10").mkdir(parents=True)
    # 通常の写真 3 枚 + 1 枚で上限を超える本物の PNG 1 枚
    for i in range(1, 4):
        (shots / "2026-10" / f"VRChat_{i}.png").write_bytes(bytes([i]) * 25_000)
    big_png = shots / "2026-10" / "VRChat_8k.png"
    pixels = bytes((i * 53 + (i // 3) * 17) % 256 for i in range(256 * 256 * 3))
    PIL.frombytes("RGB", (256, 256), pixels).save(big_png, format="PNG", compress_level=0)
    assert big_png.stat().st_size > 150_000

    # 本物の ServerClient.upload_screenshots を通し、urllib.request.urlopen だけを TestClient へ橋渡しする
    calls = []

    class FakeHttpResponse:
        def __init__(self, body: bytes):
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=None):
        parts = urlsplit(req.full_url)
        path_and_query = parts.path + (f"?{parts.query}" if parts.query else "")
        body = req.data or b""
        if "/screenshots" in parts.path:
            assert len(body) <= 45_000
        resp = agent_http.request(
            req.get_method(),
            path_and_query,
            content=body,
            headers=dict(req.header_items()),
        )
        calls.append((path_and_query, len(body), resp.status_code))
        if resp.status_code >= 400:
            raise urllib.error.HTTPError(
                req.full_url, resp.status_code, "error", {}, io.BytesIO(resp.content)
            )
        return FakeHttpResponse(resp.content)

    monkeypatch.setattr(host_agent.urllib.request, "urlopen", fake_urlopen)
    token = agent_http.headers["Authorization"].removeprefix("Bearer ")
    real_client = host_agent.ServerClient("http://testserver", token)

    cfg = host_agent.AgentConfig(duration_min=None, wipe_targets=[shots], screenshot_dir=shots)
    agent = host_agent.HostAgent(cfg, home=tmp_path / "agent_home")
    agent.photos_since = 0.0
    host_agent.deliver_screenshots(agent, real_client, 1, max_bytes=45_000)

    # 複数回に分けて送られ、初回 append なし、2 回目以降 append=1
    assert len(calls) >= 3
    assert "append=1" not in calls[0][0]
    assert all("append=1" in c[0] for c in calls[1:])
    assert all(c[2] == 200 for c in calls)
    # 送れた 4 枚すべてが delivered_photos に記録されている
    assert len(agent.delivered_photos) == 4

    # /finished 前はダウンロード不可、/finished 後に 4 枚すべて 1 つの zip でダウンロードできる
    assert user.get("/bookings/1/screenshots").status_code == 404
    agent_http.post("/api/agent/bookings/1/finished", json={"clean": True, "end_reason": "duration_elapsed"})
    assert app.state.mailer.enabled is False  # 実際のメール送信は行わない
    assert "スクリーンショット 4 枚をダウンロード" in user.get("/bookings/1").text
    dl = user.get("/bookings/1/screenshots")
    assert dl.status_code == 200
    with zipfile.ZipFile(io.BytesIO(dl.content)) as zf:
        names = set(zf.namelist())
        assert names == {
            "2026-10/VRChat_1.png",
            "2026-10/VRChat_2.png",
            "2026-10/VRChat_3.png",
            "2026-10/VRChat_8k.jpg",
        }
        assert zf.read("2026-10/VRChat_1.png") == bytes([1]) * 25_000
        assert zf.read("2026-10/VRChat_2.png") == bytes([2]) * 25_000
        assert zf.read("2026-10/VRChat_3.png") == bytes([3]) * 25_000


def test_site_password_gates_every_page_but_machines(tmp_path, now, monkeypatch):
    monkeypatch.setattr("app.main.asyncio.sleep", lambda s, _orig=asyncio.sleep: _orig(0))
    app, _ = make_app(tmp_path, site_password="geaspec-secret")
    c = TestClient(app)
    for path in ("/", "/slots", "/signup", "/bookings/1"):
        r = c.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/site-login"), path
    # 機械が呼ぶところは合言葉なしで届く (それぞれ別の認証がある)
    assert c.get("/healthz").status_code == 200
    assert c.get("/api/agent/poll").status_code == 401
    assert c.get("/robots.txt").text == "User-agent: *\nDisallow: /\n"

    r = c.post("/site-login", data={"password": "wrong", "next": "/slots"})
    assert r.status_code == 401 and "合言葉が違います" in r.text
    r = c.post("/site-login", data={"password": "geaspec-secret", "next": "/slots"}, follow_redirects=False)
    assert r.headers["location"] == "/slots"
    assert c.get("/slots").status_code == 200

    # ログイン・ログアウトしても合言葉は聞き直さない
    signup(c, "u@example.com")
    c.post("/logout")
    assert c.get("/slots", follow_redirects=False).status_code == 200
    c.post("/login", data={"email": "u@example.com", "password": "password123"})
    assert c.get("/bookings", follow_redirects=False).status_code == 200


def test_site_login_rejects_open_redirect(tmp_path, now, monkeypatch):
    monkeypatch.setattr("app.main.asyncio.sleep", lambda s, _orig=asyncio.sleep: _orig(0))
    app, _ = make_app(tmp_path, site_password="x")
    r = TestClient(app).post("/site-login", data={"password": "x", "next": "//evil.example"}, follow_redirects=False)
    assert r.headers["location"] == "/"


def test_only_public_pages_are_indexed(tmp_path, now):
    app, _ = make_app(tmp_path)
    c = TestClient(app)
    for path in ("/", "/ai", "/vrchat", "/en", "/about", "/guide"):
        r = c.get(path)
        assert "x-robots-tag" not in r.headers, path
        assert 'name="robots"' not in r.text and f'rel="canonical" href="http://localhost:8000{path}"' in r.text, path
    r = c.get("/login")
    assert r.headers["x-robots-tag"] == "noindex, nofollow"
    assert '<meta name="robots" content="noindex, nofollow">' in r.text
    robots = c.get("/robots.txt").text
    assert "Disallow: /admin\n" in robots and "Disallow: /account\n" in robots and "Allow: /\n" in robots
    assert "Sitemap: http://localhost:8000/sitemap.xml" in robots
    sitemap = c.get("/sitemap.xml")
    assert sitemap.headers["content-type"].startswith("application/xml")
    assert "<loc>http://localhost:8000/about</loc>" in sitemap.text and "/admin" not in sitemap.text


def test_gated_site_is_never_indexed(tmp_path, now):
    app, _ = make_app(tmp_path, invite_only=True)
    c = TestClient(app)
    r = c.get("/guide")
    assert r.headers["x-robots-tag"] == "noindex, nofollow" and '<meta name="robots" content="noindex, nofollow">' in r.text
    assert c.get("/robots.txt").text == "User-agent: *\nDisallow: /\n"
    assert c.get("/sitemap.xml").status_code == 404


def test_connection_code_carries_url_and_token(tmp_path, now):
    import base64

    app, _ = make_app(tmp_path)
    admin = TestClient(app)
    signup(admin, "admin@example.com")
    r = admin.post("/admin/hosts", data={"name": "PC-1"})
    code = re.search(r"geaspec1:[\w-]+", r.text).group(0)
    raw = code.removeprefix("geaspec1:")
    data = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    assert data["server"] == "http://localhost:8000"
    assert data["token"].startswith("pcvr_")
    assert "BASE_URL" in r.text  # localhost のままだと貸し手 PC から届かない、と警告する
    agent = TestClient(app, headers={"Authorization": f"Bearer {data['token']}"})
    assert agent.get("/api/agent/hello").json()["host"] == "PC-1"


def test_agent_calendar_adds_and_removes_hourly_slots(setup, now):
    app, _, user, agent = setup
    user.post("/slots/1/book")  # UTC 04:00〜05:00 は予約あり
    start = "2026-10-09T15:00:00Z"  # JST 10/10 0:00
    r = agent.get("/api/agent/schedule", params={"start": start, "days": 7}).json()
    assert r["price_yen"] == 500
    assert [(s["start"], s["state"], s["editable"]) for s in r["slots"]] == [("2026-10-10T04:00:00Z", "booked", False)]

    body = {"start": start, "days": 7, "price_yen": 800,
            "starts": ["2026-10-10T05:00:00Z", "2026-10-10T06:00:00Z", "2026-10-10T04:00:00Z"]}
    r = agent.put("/api/agent/schedule", json=body).json()
    assert r["added"] == 2 and r["errors"] == []
    states = {s["start"]: (s["state"], s["price_yen"]) for s in r["slots"]}
    assert states == {
        "2026-10-10T04:00:00Z": ("booked", 500),  # 予約ありの枠には触らない
        "2026-10-10T05:00:00Z": ("open", 800),
        "2026-10-10T06:00:00Z": ("open", 800),
    }
    assert len(re.findall(r'href="/slots/\d+/confirm"', user.get("/slots").text)) == 2

    # 外した枠は消える。予約ありの枠は外しても残る
    body["starts"] = ["2026-10-10T06:00:00Z"]
    r = agent.put("/api/agent/schedule", json=body).json()
    assert r["removed"] == 1
    assert {s["start"] for s in r["slots"]} == {"2026-10-10T04:00:00Z", "2026-10-10T06:00:00Z"}

    # 過去・範囲外・中途半端な時刻は受け付けない
    bad = {**body, "starts": ["2026-10-10T06:30:00Z"]}
    assert agent.put("/api/agent/schedule", json=bad).status_code == 400
    assert agent.put("/api/agent/schedule", json={**body, "price_yen": 10}).status_code == 400
    r = agent.put("/api/agent/schedule", json={**body, "starts": ["2026-10-10T02:00:00Z"]}).json()
    assert r["added"] == 0  # 過去の時間には作らない

    # 始まっている時間も、20 分以上遊べるなら作れる (すぐに試したいとき)。残りが短ければ作らない
    now["t"] = dt.datetime(2026, 10, 10, 3, 30)
    r = agent.put("/api/agent/schedule", json={**body, "starts": ["2026-10-10T03:00:00Z", "2026-10-10T06:00:00Z"]}).json()
    assert r["errors"] == [] and {"2026-10-10T03:00:00Z", "2026-10-10T06:00:00Z"} <= {x["start"] for x in r["slots"]}
    now["t"] = dt.datetime(2026, 10, 10, 7, 40)
    r = agent.put("/api/agent/schedule", json={**body, "starts": ["2026-10-10T07:00:00Z"]}).json()
    assert r["added"] == 0


def test_removed_slot_with_history_is_closed_not_deleted(setup, now):
    app, vpn, user, agent = setup
    user.post("/slots/1/book")
    with db(app) as s:
        s.get(Booking, 1).status = BookingStatus.CANCELLED
        s.commit()
    start = "2026-10-09T15:00:00Z"
    r = agent.put("/api/agent/schedule", json={"start": start, "days": 1, "price_yen": 500, "starts": []}).json()
    assert r["removed"] == 1
    assert [(s["state"], s["editable"]) for s in r["slots"]] == [("closed", True)]
    assert '/confirm"' not in user.get("/slots").text  # 予約できる枠のボタンがない
    # もう一度選ぶと受付を再開する
    r = agent.put("/api/agent/schedule", json={
        "start": start, "days": 1, "price_yen": 500, "starts": ["2026-10-10T04:00:00Z"]}).json()
    assert [s["state"] for s in r["slots"]] == ["open"]


def test_admin_calendar_saves_checked_hours(tmp_path, now):
    app, _ = make_app(tmp_path)
    admin = TestClient(app)
    signup(admin, "admin@example.com")
    admin.post("/admin/hosts", data={"name": "PC-1"})
    page = admin.get("/admin/hosts/1/schedule?week=2026-10-10").text
    assert 'value="2026-10-10T13:00"' in page
    assert 'value="2026-10-10T11:00"' not in page  # JST 12:00 現在、過ぎた時間は選べない
    r = admin.post("/admin/hosts/1/schedule", data={
        "week": "2026-10-10", "price_yen": 600, "starts": ["2026-10-10T13:00", "2026-10-11T20:00"]})
    assert r.status_code == 200
    slots = db(app).query(Slot).order_by(Slot.start_at).all()
    assert [(s.start_at, s.end_at, s.price_yen) for s in slots] == [
        (dt.datetime(2026, 10, 10, 4, 0), dt.datetime(2026, 10, 10, 5, 0), 600),
        (dt.datetime(2026, 10, 11, 11, 0), dt.datetime(2026, 10, 11, 12, 0), 600),
    ]
    assert 'value="2026-10-10T13:00" checked' in admin.get("/admin/hosts/1/schedule?week=2026-10-10").text


def test_until_text():
    from app.services import until_text

    assert until_text(30) == "1分"
    assert until_text(23 * 60) == "23分"
    assert until_text(83 * 60) == "1時間23分"
    assert until_text(2 * 86400 + 3 * 3600) == "2日3時間"


def test_old_database_gets_new_columns(tmp_path, now):
    import sqlite3

    con = sqlite3.connect(tmp_path / "test.db")
    con.execute("CREATE TABLE slots (id INTEGER PRIMARY KEY, host_id INTEGER, start_at DATETIME, end_at DATETIME,"
                " price_yen INTEGER, created_at DATETIME)")
    con.execute("CREATE TABLE hosts (id INTEGER PRIMARY KEY, name VARCHAR(100), token_hash VARCHAR(64),"
                " vpn_address VARCHAR(255), vpn_borrower_tag VARCHAR(100), active BOOLEAN, last_seen_at DATETIME,"
                " created_at DATETIME)")
    con.commit()
    con.close()
    make_app(tmp_path)
    con = sqlite3.connect(tmp_path / "test.db")
    assert "closed" in [row[1] for row in con.execute("PRAGMA table_info(slots)")]
    assert {"pending", "owner_id", "machine_id"} <= {row[1] for row in con.execute("PRAGMA table_info(hosts)")}
    con.close()


def test_lender_logs_in_from_app_and_waits_for_approval(tmp_path, now):
    app, _ = make_app(tmp_path)
    lender = TestClient(app)
    signup(lender, "lender@example.com")
    api = TestClient(app)
    body = {"email": "Lender@example.com", "password": "password123", "pc_name": "LENDER-PC", "machine_id": "abcdef0123456789"}
    assert api.post("/api/agent/login", json={**body, "password": "wrong"}).json() == {
        "error": "メールアドレスかパスワードが違います"}
    r = api.post("/api/agent/login", json=body).json()
    assert r["host"] == "LENDER-PC" and r["pending"] is True
    agent = TestClient(app, headers={"Authorization": f"Bearer {r['token']}"})
    assert agent.get("/api/agent/poll").json() == {"action": "none", "next": None, "host_state": "pending"}

    # 承認前でもカレンダーは作れるが、借り手には見えない
    agent.put("/api/agent/schedule", json={"start": "2026-10-09T15:00:00Z", "days": 1, "price_yen": 500,
                                          "starts": ["2026-10-10T10:00:00Z"]})
    user = TestClient(app)
    signup(user, "user@example.com")
    assert "/confirm" not in user.get("/slots").text

    # 同じ PC でログインし直しても PC は増えず、古い合言葉は使えなくなる
    r2 = api.post("/api/agent/login", json=body).json()
    assert db(app).query(Host).count() == 1
    assert agent.get("/api/agent/poll").status_code == 401

    admin = TestClient(app)
    signup(admin, "admin@example.com")
    page = admin.get("/admin").text
    assert "承認待ち" in page and "lender@example.com" in page
    admin.post("/admin/hosts/1/approve", data={"vpn_address": "100.64.0.9", "vpn_borrower_tag": "tag:borrower-x"})
    host = db(app).get(Host, 1)
    assert (host.pending, host.active, host.vpn_address) == (False, True, "100.64.0.9")
    agent2 = TestClient(app, headers={"Authorization": f"Bearer {r2['token']}"})
    assert agent2.get("/api/agent/poll").json() == {"action": "none", "next": None}
    assert "/confirm" in user.get("/slots").text


def test_admin_pc_from_app_needs_no_approval(tmp_path, now):
    app, _ = make_app(tmp_path)
    admin = TestClient(app)
    signup(admin, "admin@example.com")
    r = TestClient(app).post("/api/agent/login", json={"email": "admin@example.com", "password": "password123"}).json()
    assert r["pending"] is False and r["host"] == "admin@example.com の PC"


def test_home_screen_app_files_open_without_site_password(tmp_path):
    client = TestClient(make_app(tmp_path, site_password="secret")[0])
    manifest = client.get("/manifest.webmanifest")
    assert manifest.status_code == 200
    assert manifest.headers["content-type"].startswith("application/manifest+json")
    data = manifest.json()
    assert data["display"] == "standalone"
    assert {i["sizes"] for i in data["icons"]} >= {"192x192", "512x512"}
    for icon in data["icons"]:
        assert client.get(icon["src"]).status_code == 200
    sw = client.get("/sw.js")
    assert sw.status_code == 200 and "javascript" in sw.headers["content-type"]
    assert client.get("/static/offline.html").status_code == 200
    # 案内ページ自体は合言葉の内側
    assert client.get("/app", follow_redirects=False).status_code == 303


def test_app_page_and_head_tags(tmp_path):
    client = TestClient(make_app(tmp_path)[0])
    page = client.get("/app")
    assert page.status_code == 200
    assert "ホーム画面に追加" in page.text
    assert 'rel="manifest"' in page.text and "apple-touch-icon" in page.text


def test_notification_mails(tmp_path, now):
    app, _ = make_app(tmp_path)
    mails = app.state.mailer.sent
    assert app.state.mailer.enabled is False  # 設定がなければ送らず、記録だけ
    admin = TestClient(app)
    signup(admin, "admin@example.com")
    lender = TestClient(app)
    signup(lender, "lender@example.com")
    body = {"email": "lender@example.com", "password": "password123", "pc_name": "LG", "machine_id": "machine-0001"}
    token = TestClient(app).post("/api/agent/login", json=body).json()["token"]
    assert [(to, subj) for to, subj, _ in mails] == [("admin@example.com", "【Geaspec】新しい PC が確認待ちです")]

    admin.post("/admin/hosts/1/approve", data={})
    assert mails[-1][:2] == ("lender@example.com", "【Geaspec】PC の確認が終わりました")

    admin.post("/admin/slots", data={"host_id": 1, "date": "2026-10-10", "start_time": "13:00", "minutes": 60, "price_yen": 500})
    borrower = TestClient(app)
    signup(borrower, "user@example.com")
    del mails[:]
    borrower.post("/slots/1/book")
    assert [(to, subj) for to, subj, _ in mails] == [
        ("user@example.com", "【Geaspec】予約が確定しました 10/10（土）13:00〜14:00"),
        ("lender@example.com", "【Geaspec】新しい予約が入りました 10/10（土）13:00〜14:00"),
    ]
    assert "/bookings/1" in mails[0][2]

    agent = TestClient(app, headers={"Authorization": f"Bearer {token}"})
    now["t"] = dt.datetime(2026, 10, 10, 4, 0)
    agent.get("/api/agent/poll")
    agent.post("/api/agent/bookings/1/started")
    now["t"] = dt.datetime(2026, 10, 10, 5, 0)
    agent.post("/api/agent/bookings/1/finished", json={"end_reason": "duration_elapsed", "clean": True})
    assert mails[-1][:2] == ("user@example.com", "【Geaspec】ご利用ありがとうございました")
    assert len(mails) == 3

    # テストメールのボタン: 未設定なら案内だけ
    r = admin.post("/admin/test-mail")
    assert "メールの設定がまだです" in r.text and len(mails) == 3


def test_smtp_mailer_sends_with_gmail_settings(monkeypatch):
    from app import mail

    sent = []

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            sent.append(("connect", host, port))
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def starttls(self, context):
            sent.append(("tls",))
        def login(self, user, password):
            sent.append(("login", user, password))
        def send_message(self, msg):
            sent.append(("send", msg["To"], msg["Subject"], msg["From"]))

    monkeypatch.setattr(mail.smtplib, "SMTP", FakeSMTP)
    settings = Settings(smtp_user="geaspec@gmail.com", smtp_password="abcdefghijklmnop")
    m = mail.build_mailer(settings)
    assert m.enabled
    assert m._send("user@example.com", "件名", "本文") is True
    assert sent[0] == ("connect", "smtp.gmail.com", 587)
    assert sent[2] == ("login", "geaspec@gmail.com", "abcdefghijklmnop")
    assert sent[3][:3] == ("send", "user@example.com", "件名")
    assert "geaspec@gmail.com" in sent[3][3]


def test_last_minutes_of_a_slot_are_for_turnover(setup, now):
    """1 時間の枠は 00〜55 分が利用時間。最後の 5 分で片づけ、次の人の準備をする。"""
    app, _, user, agent = setup
    user.post("/slots/1/book")
    page = user.get("/bookings/1").text
    # 見やすいように枠の終わり (14:00) を出し、片づけのぶん早く終わることを添える
    assert "14:00" in page and "5分前に終了" in page and "13:55" not in page
    now["t"] = dt.datetime(2026, 10, 10, 4, 0)
    agent.get("/api/agent/poll")
    agent.post("/api/agent/bookings/1/started")
    # 13:55 を過ぎたら、利用中の予約は片づける
    now["t"] = dt.datetime(2026, 10, 10, 4, 55, 1)
    assert agent.get("/api/agent/poll").json() == {"action": "cleanup", "booking_id": 1}
    # 短い枠 (10 分以下) は削らない
    s = db(app).get(Slot, 1)
    s.end_at = s.start_at + dt.timedelta(minutes=10)
    assert s.play_end_at == s.end_at


def test_free_mode_never_takes_money(tmp_path, now):
    """無料の実験として動かすときは、枠に値段があっても支払いなしで確定し、料金を見せない。"""
    stripe = StubStripe()
    app, _ = make_app(tmp_path, payments=stripe, trial_minutes=30, free_mode=True)
    admin = TestClient(app)
    admin_setup(admin)  # 60分 500円の枠
    user = TestClient(app)
    signup(user, "user@example.com")

    home = user.get("/").text
    assert "実験段階" in home and "コミュニティ限定" not in home and "500円" not in home and "初回" not in home
    slots = user.get("/slots").text
    assert "無料" in slots and "500円" not in slots
    page = user.get("/slots/1/confirm").text
    assert "無料で予約する" in page and "500円" not in page

    r = user.post("/slots/1/book", follow_redirects=False)
    assert r.headers["location"] == "/bookings/1"
    b = db(app).get(Booking, 1)
    assert (b.status, b.amount_yen, b.payment_provider) == ("confirmed", 0, "free")
    assert stripe.amounts == []
    assert "無料" in user.get("/bookings/1").text

    # 実験中の規約と、売り買いの表記を出さないこと
    terms = user.get("/legal/terms").text
    assert "実験のあいだは、お金もうけをしません" in terms and "有料のサービスにする予定" in terms and "AGPL-3.0" in terms and "ひな形" not in terms
    assert "集める情報" in user.get("/legal/privacy").text
    assert user.get("/legal/tokushoho").status_code == 404
    assert "特定商取引法" not in home


def test_free_mode_is_on_unless_turned_off(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "x")
    monkeypatch.delenv("FREE_MODE", raising=False)
    assert Settings.from_env().free_mode is True
    monkeypatch.setenv("FREE_MODE", "0")
    assert Settings.from_env().free_mode is False


def test_invite_link_lets_testers_in_and_carries_the_meta_username(tmp_path, now):
    """合言葉の代わりに、Discord のボットが渡す本人専用リンクで入る。Meta ユーザー名は入れ直さなくてよい。"""
    from app import invite

    app, _ = make_app(tmp_path, invite_only=True, free_mode=True)
    admin = TestClient(app)
    admin.get(f"/join?t={invite.make_token('test', meta='', discord_id=9, now=clock_now(now))}")
    admin_setup(admin)

    stranger = TestClient(app)
    r = stranger.get("/slots", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/site-login")
    page = stranger.get("/site-login").text
    assert "招待制" in page and "合言葉" not in page
    assert "使えません" in stranger.get("/join?t=broken.token").text

    tester = TestClient(app)
    token = invite.make_token("test", meta="hikari_quest", discord_id=1, now=clock_now(now))
    r = tester.get(f"/join?t={token}", follow_redirects=False)
    assert r.headers["location"] == "/signup"
    assert "hikari_quest" in tester.get("/signup").text
    r = tester.post("/signup", data={"email": "hikari@example.com", "password": "password123", "agree": "1"},
                    follow_redirects=False)
    assert r.headers["location"] == "/slots"
    user = next(u for u in db(app).query(User).all() if u.email == "hikari@example.com")
    assert user.meta_username == "hikari_quest"
    assert tester.post("/slots/1/book", follow_redirects=False).headers["location"] == "/bookings/1"

    # 評価フォームへのリンクも、同じしくみで直接開ける
    other = TestClient(app)
    r = other.get(f"/join?t={token}&next=%2Ffeedback%3Ft%3D3", follow_redirects=False)
    assert r.headers["location"] == "/feedback?t=3"


def test_booking_page_sends_testers_back_to_their_discord_thread(tmp_path, now):
    """予約できたら、予約ページから Discord の自分のスレッドに戻って「予約した」を押してもらう。"""
    from app import invite

    app, _ = make_app(tmp_path, invite_only=True, free_mode=True)
    admin = TestClient(app)
    admin.get(f"/join?t={invite.make_token('test', meta='', discord_id=9, now=clock_now(now))}")
    admin_setup(admin)

    tester = TestClient(app)
    token = invite.make_token("test", meta="hikari_quest", discord_id=1, now=clock_now(now), thread="555/777")
    tester.get(f"/join?t={token}")
    tester.post("/signup", data={"email": "hikari@example.com", "password": "password123", "agree": "1"})
    user = next(u for u in db(app).query(User).all() if u.email == "hikari@example.com")
    assert user.discord_thread == "555/777"
    tester.post("/slots/1/book")
    page = tester.get("/bookings/1").text
    assert "https://discord.com/channels/555/777" in page and "「予約した」" in page

    # 別のブラウザでログインし直しても、アカウントに残っているので戻れる
    phone = TestClient(app)
    phone.get(f"/join?t={invite.make_token('test', meta='hikari_quest', discord_id=1, now=clock_now(now))}")
    phone.post("/login", data={"email": "hikari@example.com", "password": "password123"})
    assert "https://discord.com/channels/555/777" in phone.get("/bookings/1").text

    # Discord から来ていない人には出さない
    plain = TestClient(app)
    plain.get(f"/join?t={invite.make_token('test', meta='q2', discord_id=2, now=clock_now(now))}")
    plain.post("/signup", data={"email": "q2@example.com", "password": "password123", "agree": "1"})
    plain.post("/slots/2/book")
    assert "discord.com/channels" not in plain.get("/bookings/2").text


def test_public_site_opens_for_anyone_and_still_takes_discord_links(tmp_path, now):
    """公開しているサイトは、リンクがなくても開ける。Discord のリンクから来た人は、これまでどおり引き継ぐ。"""
    from app import invite

    app, _ = make_app(tmp_path, free_mode=True)
    admin = TestClient(app)
    admin_setup(admin)

    stranger = TestClient(app)
    assert stranger.get("/slots", follow_redirects=False).status_code == 200
    r = stranger.get("/site-login?next=/slots", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/slots"
    # 期限切れのリンクでも、行き止まりにしない
    r = stranger.get("/join?t=broken.token", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/signup"
    assert "期限が切れていた" in stranger.get("/signup").text

    tester = TestClient(app)
    token = invite.make_token("test", meta="hikari_quest", discord_id=1, now=clock_now(now), thread="555/777")
    tester.get(f"/join?t={token}")
    tester.post("/signup", data={"email": "hikari@example.com", "password": "password123", "agree": "1"})
    user = next(u for u in db(app).query(User).all() if u.email == "hikari@example.com")
    assert user.meta_username == "hikari_quest" and user.discord_thread == "555/777"
    tester.post("/slots/1/book")
    assert "https://discord.com/channels/555/777" in tester.get("/bookings/1").text


def core_answers():
    """かならず答える質問の答え (どれも最初の選択肢)。"""
    from app import web_test

    return {q["key"]: [q["options"][0][0]] if q.get("multi") else q["options"][0][0] for q in web_test.core_questions()}


def test_testers_run_the_whole_test_on_the_booking_page(tmp_path, now):
    """Discord に戻らなくても、予約ページのチェックリストだけでテストを最後まで進められる。"""
    from app.tester_store import TesterStore

    app, _ = make_app(tmp_path, free_mode=True, tester_db=str(tmp_path / "tester_bot.db"))
    admin = TestClient(app)
    admin_setup(admin)  # JST 13:00〜14:00 の枠 (いまは 12:00)
    user = TestClient(app)
    signup(user, "hikari@example.com", meta="hikari_quest")
    user.post("/slots/1/book")
    store = TesterStore(tmp_path / "tester_bot.db")

    page = user.get("/bookings/1").text
    assert "テストのチェックリスト" in page and "12:50 から押せます" in page and "Discord に戻ってください" not in page
    user.post("/bookings/1/test/start")  # 早すぎる
    assert store.session_for_booking(1) is None

    now["t"] = NOW + dt.timedelta(minutes=52)
    user.post("/bookings/1/test/start")
    user.post("/bookings/1/test/start")  # 2 回押しても 1 回
    s = store.session_for_booking(1)
    assert s["user_id"] < 0 and s["pc"] == "PC-1" and s["status"] == "connecting"
    page = user.get("/bookings/1").text
    assert "「PC-1」を選んで" in page and "ワールドに入れた" in page

    # 困った → 運営に届く (急ぎ) ・管理者にメール
    user.post("/bookings/1/test/help", data={"what": "Virtual Desktop に PC が出てこない"})
    now["t"] += dt.timedelta(minutes=3)
    user.post("/bookings/1/test/entered")
    s = store.session_for_booking(1)
    assert s["help_count"] == 1 and s["status"] == "playing"
    assert "入るまで 3分00秒" in user.get("/bookings/1").text

    # 遊び終わった → 最後の画面で FPS と Ping (かならず)・アンケート 5問 (かならず)・写真とほかの質問 (時間があれば)
    user.post("/bookings/1/test/done")
    page = user.get("/bookings/1").text
    assert "FPS・Ping・遅れ（かならず）" in page and "時間があれば、こちらも" in page and "送ってテストを終える" in page
    answers = core_answers()
    assert len(answers) == 8
    # FPS と Ping がないと送れない
    r = user.post("/bookings/1/test/survey", data=answers)
    assert "Virtual Desktop の遅れを入れてください" in r.text and store.session_for_booking(1)["status"] == "survey"
    assert "数字を確かめて" in user.post("/bookings/1/test/survey", data={**answers, "fps_0": "999", "ping": "40", "latency": "25"}).text
    # アンケートに答えていない質問があると送れない
    r = user.post("/bookings/1/test/survey", data={**answers, "price": "", "fps_0": "72", "ping": "40", "latency": "25"})
    assert "1時間いくらなら払いますか？" in r.text and store.session_for_booking(1)["status"] == "survey"
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 100
    r = user.post("/bookings/1/test/survey",
                  data={**answers, "fps_0": "72", "fps_1": "", "ping": "40", "latency": "25", "mission": ["heavy", "photo"],
                        "when": ["event", "photo"], "comment": "楽しかった"},
                  files=[("photos", ("shot.png", png, "image/png")), ("photos", ("note.txt", b"x", "text/plain"))])
    assert r.status_code == 200
    s = store.session_for_booking(1)
    assert s["status"] == "done" and s["comment"] == "楽しかった"
    assert TesterStore.world_fps(s) == {"日本語話者向け集会場": 72} and s["ping_ms"] == 40 and s["latency_ms"] == 25
    assert json.loads(s["missions"]) == {"heavy": True, "crowd": False, "photo": True}
    assert json.loads(s["answers"]) == {**answers, "when": ["event", "photo"]}
    shots = json.loads(s["screenshots"])
    assert len(shots) == 1 and Path(shots[0]).read_bytes() == png
    assert Path(shots[0]).parent == tmp_path / "tester_screenshots"
    assert "テストは完了です" in user.get("/bookings/1").text
    assert "3日後" not in user.get("/bookings/1").text

    # 運営へのお知らせ (ボットが運営チャンネルに伝える)。名前やメールアドレスは書かない
    events = store.pending_web_events()
    assert [e["kind"] for e in events] == ["start", "help", "entered", "done"]
    assert events[1]["urgent"] == 1 and "PC が出てこない" in events[1]["text"] and "Meta: hikari_quest" in events[1]["text"]
    assert all("hikari@example.com" not in e["text"] for e in events)
    # ボットの集計にもそのまま入る
    assert store.summary()["done"] == 1 and store.summary()["connected_rate"] == 1.0

    # ほかの人は押せない
    other = TestClient(app)
    signup(other, "other@example.com")
    assert other.post("/bookings/1/test/start").status_code == 404
    store.close()


def test_booking_page_test_for_a_discord_tester_and_one_who_could_not_connect(tmp_path, now):
    """Discord のスレッドから来た人は、ボットと同じテスターとして記録する。つながらなかったら、理由だけ聞いて終える。"""
    from app import invite
    from app.tester_store import TesterStore

    store = TesterStore(tmp_path / "tester_bot.db")
    store.apply(42, "hikari", vrchat="v", meta="hikari_quest", gear="Quest 3", region="関東", schedule="", now=NOW)
    store.set_thread(42, 777)
    app, _ = make_app(tmp_path, free_mode=True, tester_db=str(tmp_path / "tester_bot.db"))
    admin = TestClient(app)
    admin_setup(admin)
    user = TestClient(app)
    user.get(f"/join?t={invite.make_token('test', meta='hikari_quest', discord_id=42, now=clock_now(now), thread='555/777')}")
    user.post("/signup", data={"email": "hikari@example.com", "password": "password123", "agree": "1"})
    user.post("/slots/1/book")
    page = user.get("/bookings/1").text
    assert "テストのチェックリスト" in page and "スレッドを開く" in page

    now["t"] = NOW + dt.timedelta(minutes=55)
    user.post("/bookings/1/test/start")
    s = store.session_for_booking(1)
    assert (s["user_id"], s["thread_id"]) == (42, 777)
    user.post("/bookings/1/test/giveup")
    assert "どこで止まったか" in user.get("/bookings/1").text
    user.post("/bookings/1/test/stuck", data={"stuck": "VR の画面が真っ暗"})
    s = store.session_for_booking(1)
    assert s["status"] == "done" and s["connected"] == 0 and s["stuck"] == "VR の画面が真っ暗"
    events = store.pending_web_events()
    assert [e["kind"] for e in events] == ["start", "giveup", "done"] and "<#777>" in events[0]["text"]
    store.close()


def test_test_needs_fps_and_ping_unless_they_could_not_be_shown(tmp_path, now):
    """FPS と Ping はかならず集める。どうしても表示できなかった人は、そう答えて終えられる。"""
    from app.tester_store import TesterStore

    app, _ = make_app(tmp_path, free_mode=True, tester_db=str(tmp_path / "tester_bot.db"))
    admin = TestClient(app)
    admin_setup(admin)
    user = TestClient(app)
    signup(user, "hikari@example.com")
    user.post("/slots/1/book")
    now["t"] = NOW + dt.timedelta(minutes=55)
    for step in ("start", "entered", "done"):
        user.post(f"/bookings/1/test/{step}")
    store = TesterStore(tmp_path / "tester_bot.db")
    user.post("/bookings/1/test/survey", data=core_answers())
    assert store.session_for_booking(1)["status"] == "survey"  # FPS と Ping がまだ
    # どうしても表示できなかったときは、チェックして送れる (記録に残る)
    user.post("/bookings/1/test/survey", data={**core_answers(), "no_perf": "1"})
    s = store.session_for_booking(1)
    assert s["status"] == "done" and s["comment"] == "FPS・Ping: 表示できなかった" and s["ping_ms"] is None
    assert [e["kind"] for e in store.pending_web_events()][-1] == "done"
    store.close()


def test_booking_page_has_no_test_checklist_without_the_tester_record(tmp_path, now):
    app, _ = make_app(tmp_path, free_mode=True)
    admin = TestClient(app)
    admin_setup(admin)
    user = TestClient(app)
    signup(user, "hikari@example.com")
    user.post("/slots/1/book")
    assert "テストのチェックリスト" not in user.get("/bookings/1").text
    assert user.post("/bookings/1/test/start").status_code == 404


def test_lenders_set_their_hours_on_the_website(tmp_path, now):
    """貸せる時間は、アプリを開かなくても貸し出しページのカレンダーで決められる (アプリと同じ決まり)。"""
    app, _ = make_app(tmp_path, free_mode=True)
    lender = TestClient(app)
    signup(lender, "lender@example.com")
    body = {"email": "lender@example.com", "password": "password123", "pc_name": "LENDER-PC",
            "machine_id": "abcdef0123456789"}
    host_id = 1
    assert TestClient(app).post("/api/agent/login", json=body).json()["host"] == "LENDER-PC"

    page = lender.get("/lend").text
    assert "貸し出す時間" in page and f'data-host="{host_id}"' in page and "確認待ち" in page
    start = "2026-10-09T15:00:00Z"  # JST 10/10 0:00
    r = lender.get(f"/lend/hosts/{host_id}/schedule", params={"start": start}).json()
    assert r["host"] == "LENDER-PC" and r["slots"] == []
    r = lender.put(f"/lend/hosts/{host_id}/schedule",
                   json={"start": start, "days": 7, "price_yen": r["price_yen"],
                         "starts": ["2026-10-10T05:00:00Z", "2026-10-10T06:00:00Z"]}).json()
    assert r["added"] == 2 and [s["state"] for s in r["slots"]] == ["open", "open"]
    # 外すと消える
    r = lender.put(f"/lend/hosts/{host_id}/schedule",
                   json={"start": start, "days": 7, "price_yen": 500, "starts": ["2026-10-10T06:00:00Z"]}).json()
    assert [s["start"] for s in r["slots"]] == ["2026-10-10T06:00:00Z"]
    assert lender.put(f"/lend/hosts/{host_id}/schedule", json={"start": "x"}).status_code == 400

    # ほかの人の PC は見えない・変えられない
    other = TestClient(app)
    signup(other, "other@example.com")
    assert other.get(f"/lend/hosts/{host_id}/schedule", params={"start": start}).status_code == 404
    assert other.put(f"/lend/hosts/{host_id}/schedule",
                     json={"start": start, "days": 7, "price_yen": 500, "starts": []}).status_code == 404


def test_new_lender_pc_reaches_the_ops_channel(tmp_path, now):
    """貸し手がアプリでログインして PC が確認待ちになったら、Discord の運営チャンネルにも知らせる (ボットが伝える)。"""
    from app.tester_store import TesterStore

    app, _ = make_app(tmp_path, tester_db=str(tmp_path / "tester_bot.db"))
    lender = TestClient(app)
    signup(lender, "lender@example.com", meta="lend_meta")
    body = {"email": "lender@example.com", "password": "password123", "pc_name": "MY-PC", "machine_id": "abcdef0123456789"}
    assert TestClient(app).post("/api/agent/login", json=body).json()["pending"] is True
    store = TesterStore(tmp_path / "tester_bot.db")
    events = store.pending_web_events()
    assert [e["kind"] for e in events] == ["lender_pc"] and events[0]["urgent"] == 1
    assert "MY-PC" in events[0]["text"] and "lend_meta" in events[0]["text"] and "/admin" in events[0]["text"]
    TestClient(app).post("/api/agent/login", json=body)  # 同じ PC でログインし直しても、2 回は知らせない
    assert len(store.pending_web_events()) == 1
    store.close()


def clock_now(now):
    return now["t"].replace(tzinfo=dt.timezone.utc)


def test_guide_and_terms_are_readable_before_joining(tmp_path):
    app, _ = make_app(tmp_path, invite_only=True)
    client = TestClient(app)
    page = client.get("/guide", follow_redirects=False)
    assert page.status_code == 200 and "Meta ユーザー名の見つけ方" in page.text
    for img in ("meta-1-app", "meta-2-home", "meta-3-profile", "fps-1-setting", "fps-2-shown"):
        assert f"/static/guide/{img}.webp" in page.text
        assert client.get(f"/static/guide/{img}.webp").status_code == 200
    assert client.get("/legal/terms", follow_redirects=False).status_code == 200
    about = client.get("/about", follow_redirects=False)
    assert about.status_code == 200 and "ギアスをかけて、スペックを上げる" in about.text
    rules = client.get("/legal/platforms", follow_redirects=False)
    assert rules.status_code == 200 and "Steam 利用契約" in rules.text and "自分のアカウント" in rules.text
    assert "/legal/platforms" in client.get("/legal/terms").text
    # 貸す人向けの説明に切り替えられる
    lend = client.get("/guide?for=lend")
    assert "貸せる時間を決める" in lend.text and "geaspec://open" in lend.text and "Meta ユーザー名の見つけ方" not in lend.text
    assert client.get("/slots", follow_redirects=False).status_code == 303


def test_simple_mode_hides_follow_reviews_and_the_app_page(tmp_path, now):
    """試作版では、フォロー・貸し手ページと評価・「アプリとして使う」を出さない。"""
    app, _ = make_app(tmp_path, simple_mode=True)
    admin = TestClient(app)
    admin_setup(admin)
    user = TestClient(app)
    signup(user, "user@example.com")
    for page in ("/", "/slots", "/account"):
        html = user.get(page).text
        assert "フォロー中" not in html and 'href="/app"' not in html and "/lenders/" not in html, page
    # 貸し出しのページには、Streamer のダウンロードと「時間の登録はアプリから」の案内を出す
    lend = user.get("/lend").text
    assert "https://www.vrdesktop.net/" in lend and "貸せる時間はこのページで決められます" in lend
    assert user.get("/following").status_code == 404
    assert user.get("/app").status_code == 404
    assert user.get("/lenders/1").status_code == 404
    assert user.post("/lenders/1/follow", data={"on": 1}).status_code == 404
    assert user.post("/bookings/1/review", data={"stars": 5}).status_code == 404
    # 予約そのものはこれまでどおりできる
    assert user.post("/slots/1/book", follow_redirects=False).status_code == 303


def test_lender_pc_specs_are_shown_to_borrowers(tmp_path, now):
    app, _ = make_app(tmp_path)
    admin = TestClient(app)
    token = admin_setup(admin)
    agent = TestClient(app, headers={"Authorization": f"Bearer {token}"})
    # アプリが調べた性能を送る。長すぎる文字や変な値は捨てる
    body = {"gpu": "NVIDIA GeForce RTX 4070", "vram_gb": 12, "cpu": "AMD Ryzen 7 7700  8-Core", "ram_gb": 32,
            "extra": "x", "os": 1}
    assert agent.post("/api/agent/specs", json=body).json() == {"ok": True}
    assert TestClient(app).post("/api/agent/specs", json=body).status_code == 401
    user = TestClient(app)
    signup(user, "user@example.com")
    line = "NVIDIA GeForce RTX 4070（12GB）・AMD Ryzen 7 7700 8-Core・メモリ 32GB"
    assert line in user.get("/slots").text
    # VR の PC は Geaspec VR の中だけに出す (AI 側に PC の一覧は出さない)
    assert user.get("/gpus", follow_redirects=False).headers["location"] == "/ai"
    assert user.get("/hosts", follow_redirects=False).headers["location"] == "/ai"
    assert "RTX 4070" not in user.get("/").text and "RTX 4070" not in user.get("/ai").text
    assert "の空き枠だけを表示しています" in user.get("/slots?host=1").text
    assert agent.post("/api/agent/specs", json={"gpu": "x" * 500, "ram_gb": -1}).json() == {"ok": True}
    assert "x" * 100 in user.get("/slots").text and "x" * 101 not in user.get("/slots").text


def test_pages_are_compressed_and_static_files_cached(tmp_path):
    app, _ = make_app(tmp_path)
    client = TestClient(app)
    page = client.get("/guide", headers={"Accept-Encoding": "gzip"})
    assert page.headers.get("content-encoding") == "gzip"
    assert "/static/style.css?v=" in page.text
    css = client.get("/static/style.css")
    assert "max-age=86400" in css.headers["cache-control"]
    assert "cache-control" not in client.get("/guide").headers  # ページそのものは毎回新しく


def add_hours(agent, *starts):
    # 13:00 (UTC 04:00) の枠は admin_setup で作ったもの。外すと消えるので必ず入れる
    body = {"start": "2026-10-09T15:00:00Z", "days": 7, "price_yen": 500,
            "starts": ["2026-10-10T04:00:00Z", *starts]}
    r = agent.put("/api/agent/schedule", json=body).json()
    return {s["start"]: s for s in r["slots"]}


def test_consecutive_hours_are_booked_as_one_long_session(setup, now):
    app, vpn, user, agent = setup
    slots = add_hours(agent, "2026-10-10T05:00:00Z", "2026-10-10T06:00:00Z", "2026-10-10T08:00:00Z")
    six = slots["2026-10-10T06:00:00Z"]["id"]

    # 続いて空いている 05:00・06:00 は「何時まで」でえらべる。すき間のある 08:00 はえらべない
    page = user.get("/slots/1/confirm").text
    assert "何時まで使いますか" in page
    assert "16:00 まで（3時間）" in page and "18:00" not in page
    page = user.get(f"/slots/1/confirm?until={six}").text
    assert "3時間" in page and "16:00" in page and "5分前に終了" in page

    r = user.post("/slots/1/book", data={"until": six}, follow_redirects=False)
    assert r.headers["location"] == "/bookings/1"
    slot = db(app).get(Slot, 1)
    assert (slot.start_at, slot.end_at, slot.price_yen, slot.merged) == (
        dt.datetime(2026, 10, 10, 4), dt.datetime(2026, 10, 10, 7), 1500, True)
    assert vpn.issued == [("tag:borrower-pc1", 4 * 3600)]
    # 一覧には 08:00 だけが残る。貸し手のカレンダーでは 3 時間ぶんが予約ありになる
    assert len(re.findall(r'href="/slots/\d+/confirm"', user.get("/slots").text)) == 1
    states = add_hours(agent, "2026-10-10T05:00:00Z", "2026-10-10T06:00:00Z", "2026-10-10T08:00:00Z")
    assert states["2026-10-10T04:00:00Z"]["end"] == "2026-10-10T07:00:00Z"
    assert states["2026-10-10T04:00:00Z"]["state"] == "booked"

    # Agent には 1 回の長い利用として渡る (途中でデータ消去やログアウトが入らない)
    now["t"] = dt.datetime(2026, 10, 10, 3, 58)
    job = agent.get("/api/agent/poll").json()
    assert job["action"] == "start" and job["remaining_seconds"] == (2 * 60 + 55) * 60 + 120

    # 始まる前にキャンセルされたら、1 時間ずつの枠に戻る
    now["t"] = NOW
    with db(app) as s:
        from app import services
        services.cancel_booking(s, s.get(Booking, 1), vpn, "テスト")
    with db(app) as s:
        hours = [(x.start_at.hour, x.end_at.hour, x.price_yen, x.merged) for x in s.query(Slot).order_by(Slot.start_at)]
    assert hours == [(4, 5, 500, False), (5, 6, 500, False), (6, 7, 500, False), (8, 9, 500, False)]
    assert len(re.findall(r'href="/slots/\d+/confirm"', user.get("/slots").text)) == 4


def test_long_bookings_can_be_limited(tmp_path, now):
    app, vpn = make_app(tmp_path, max_booking_hours=2)
    admin = TestClient(app)
    token = admin_setup(admin)
    agent = TestClient(app, headers={"Authorization": f"Bearer {token}"})
    slots = add_hours(agent, "2026-10-10T05:00:00Z", "2026-10-10T06:00:00Z")
    user = TestClient(app)
    signup(user, "user@example.com")
    page = user.get("/slots/1/confirm").text
    assert "15:00 まで" in page and "16:00 まで" not in page
    r = user.post("/slots/1/book", data={"until": slots["2026-10-10T06:00:00Z"]["id"]}, follow_redirects=False)
    assert r.headers["location"] == "/slots/1/confirm"
    assert db(app).get(Slot, 1).end_at == dt.datetime(2026, 10, 10, 5)


def test_a_started_slot_can_be_booked_right_now_while_the_pc_is_on(setup, now):
    app, vpn, user, agent = setup
    now["t"] = dt.datetime(2026, 10, 10, 4, 20)  # 13:00 の枠が始まって 20 分
    assert "今すぐ入る" not in user.get("/slots").text  # PC のアプリから連絡がない間は出さない
    agent.get("/api/agent/poll")
    page = user.get("/slots").text
    assert "今すぐ入る" in page and "あと35分" in page

    r = user.post("/slots/1/book", follow_redirects=False)
    assert r.headers["location"] == "/bookings/1"
    job = agent.get("/api/agent/poll").json()
    assert job["action"] == "start" and job["remaining_seconds"] == 35 * 60


def test_a_started_slot_needs_twenty_minutes_left(setup, now):
    app, vpn, user, agent = setup
    now["t"] = dt.datetime(2026, 10, 10, 4, 40)
    agent.get("/api/agent/poll")
    assert "今すぐ入る" not in user.get("/slots").text
    assert user.post("/slots/1/book", follow_redirects=False).headers["location"] == "/slots"


def test_started_slot_price_is_only_the_time_left(tmp_path, now):
    stripe = StubStripe()
    app, _ = make_app(tmp_path, payments=stripe)
    admin = TestClient(app)
    token = admin_setup(admin)
    agent = TestClient(app, headers={"Authorization": f"Bearer {token}"})
    now["t"] = dt.datetime(2026, 10, 10, 4, 22)  # 残り 33 / 55 分
    agent.get("/api/agent/poll")
    user = TestClient(app)
    signup(user, "user@example.com")
    user.post("/slots/1/book", follow_redirects=False)
    assert stripe.amounts == [300]


def test_slot_list_marks_slots_that_can_run_on(setup, now):
    app, vpn, user, agent = setup
    add_hours(agent, "2026-10-10T05:00:00Z", "2026-10-10T06:00:00Z", "2026-10-10T08:00:00Z")
    page = user.get("/slots").text
    # 13:00〜16:00 は続けて空いている。続きのない 15:00 と、すき間のあとの 17:00 には出さない
    assert "連続可能 最大3時間（〜16:00）" in page
    assert "連続可能 最大2時間（〜16:00）" in page
    assert page.count("連続可能 最大") == 2


def test_own_domain_sends_http_visitors_to_https(tmp_path):
    """ログインのクッキーは https でしか送られないので、http://geaspec.com で来た人は https に送る。"""
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'test.db'}", secret_key="test",
                        media_dir=str(tmp_path / "media"), base_url="https://geaspec.com", secure_cookies=True)
    app = create_app(settings, payments={"fake": FakePayments()}, vpn=FakeVpn())
    c = TestClient(app, base_url="http://geaspec.com")
    r = c.get("/login?next=/lend", follow_redirects=False)
    assert r.status_code == 301
    assert r.headers["location"] == "https://geaspec.com/login?next=/lend"
    r = c.post("/login", data={"email": "a@example.com", "password": "x"}, follow_redirects=False)
    assert r.status_code == 308  # 入力した内容ごと https に送り直す
    # Cloudflare 経由で https から来た通信は、そのまま通す (X-Forwarded-Proto は uvicorn が https に直す)
    https = TestClient(app, base_url="https://geaspec.com")
    assert https.get("/healthz", follow_redirects=False).status_code == 200
    assert c.get("/healthz", headers={"cf-visitor": '{"scheme":"https"}'}, follow_redirects=False).status_code == 200
    # この PC で開く localhost は http のまま使える
    local = TestClient(app, base_url="http://localhost:8000")
    assert local.get("/healthz", follow_redirects=False).status_code == 200


class SentMailer:
    """送ったことにして、中身を残す (メールを送れるサイトのつもり)。"""

    enabled = True

    def __init__(self):
        self.sent = []

    def send(self, to, subject, body):
        self.sent.append((to, subject, body))


def mail_app(tmp_path):
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'test.db'}", secret_key="test",
                        admin_emails=frozenset({"admin@example.com"}), media_dir=str(tmp_path / "media"),
                        base_url="http://testserver")
    mailer = SentMailer()
    app = create_app(settings, payments={"fake": FakePayments()}, vpn=FakeVpn(), mailer=mailer)
    return app, mailer


def link_in(mail, path):
    return re.search(rf"http://testserver({path}\?t=[\w.\-]+)", mail[2]).group(1)


def test_forgotten_password_can_be_reset_by_mail(tmp_path, now):
    app, mailer = mail_app(tmp_path)
    c = TestClient(app)
    signup(c, "user@example.com")
    c.post("/logout")
    assert "パスワードを忘れた方" in c.get("/login").text
    mailer.sent.clear()
    r = c.post("/forgot", data={"email": "User@Example.com"})
    assert "パスワードを再設定するメールを送りました" in r.text
    assert [m[0] for m in mailer.sent] == ["user@example.com"]
    link = link_in(mailer.sent[0], "/reset")
    # 登録していないアドレスでも同じ画面 (登録されているかどうかを知られないように)。メールは送らない
    r = c.post("/forgot", data={"email": "nobody@example.com"})
    assert "パスワードを再設定するメールを送りました" in r.text and len(mailer.sent) == 1
    # 続けて押しても、同じ人に何通も送らない
    c.post("/forgot", data={"email": "user@example.com"})
    assert len(mailer.sent) == 1

    assert "新しいパスワードを決めてください" in c.get(link).text
    t = link.split("t=")[1]
    assert "8 文字以上" in c.post("/reset", data={"t": t, "password": "short"}).text
    r = c.post("/reset", data={"t": t, "password": "newpassword1"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/slots"
    assert c.get("/account").status_code == 200  # そのままログインしている
    # 1 回使ったリンクは、もう使えない
    assert "期限が切れたか、すでに使われています" in c.get(link).text
    c.post("/logout")
    assert c.post("/login", data={"email": "user@example.com", "password": "password123"}).status_code == 400
    r = c.post("/login", data={"email": "user@example.com", "password": "newpassword1"}, follow_redirects=False)
    assert r.status_code == 303


def test_reset_link_expires(tmp_path, now):
    app, mailer = mail_app(tmp_path)
    c = TestClient(app)
    signup(c, "user@example.com")
    c.post("/forgot", data={"email": "user@example.com"})
    link = link_in(mailer.sent[-1], "/reset")
    now["t"] = NOW + dt.timedelta(hours=1, minutes=1)
    assert "期限が切れたか" in c.get(link).text


def test_new_accounts_confirm_their_mail_before_booking(tmp_path, now):
    app, mailer = mail_app(tmp_path)
    admin = TestClient(app)
    admin_setup(admin)
    c = TestClient(app)
    signup(c, "fake@example.com")
    assert mailer.sent[-1][0] == "fake@example.com" and "メールアドレスの確認" in mailer.sent[-1][1]
    page = c.get("/slots").text
    assert "メールアドレスの確認がまだです" in page
    # 確認するまでは予約できない
    r = c.post("/slots/1/book", follow_redirects=False)
    assert r.headers["location"] == "/slots"
    assert c.get("/slots/1/confirm", follow_redirects=False).headers["location"] == "/slots"
    # すぐにもう一度は送らない
    before = len(mailer.sent)
    c.post("/verify/resend", data={"next": "/slots"})
    assert len(mailer.sent) == before
    # 届いたリンクを開くと予約できる
    link = link_in(mailer.sent[-1], "/verify")
    r = c.get(link, follow_redirects=False)
    assert r.headers["location"] == "/slots"
    assert "メールアドレスの確認がまだです" not in c.get("/slots").text
    r = c.post("/slots/1/book", follow_redirects=False)
    assert r.headers["location"].startswith("/bookings/")


def test_verify_link_does_not_work_for_another_account(tmp_path, now):
    app, mailer = mail_app(tmp_path)
    a, b = TestClient(app), TestClient(app)
    signup(a, "a@example.com")
    signup(b, "b@example.com")
    link = link_in(mailer.sent[0], "/verify")
    forged = link.replace("t=", "t=x")
    assert b.get(forged, follow_redirects=False).headers["location"] == "/slots"
    from app.models import User

    assert not db(app).query(User).filter_by(email="b@example.com").one().email_verified
    assert not db(app).query(User).filter_by(email="a@example.com").one().email_verified


def test_a_taken_address_points_to_password_reset(tmp_path, now):
    app, _ = mail_app(tmp_path)
    c = TestClient(app)
    signup(c, "user@example.com")
    c.post("/logout")
    r = c.post("/signup", data={"email": "user@example.com", "password": "password123", "agree": "1"})
    assert "登録済み" in r.text and "/forgot?email=user%40example.com" in r.text


def test_admin_can_make_a_reset_link_or_mark_mail_confirmed(tmp_path, now):
    app, mailer = mail_app(tmp_path)
    admin = TestClient(app)
    signup(admin, "admin@example.com")
    from app.models import User

    assert db(app).query(User).filter_by(email="admin@example.com").one().email_verified  # 運営は確認しなくてよい
    user = TestClient(app)
    signup(user, "user@example.com")
    page = admin.get("/admin").text
    assert "user@example.com" in page  # 確認がまだの人
    r = admin.post("/admin/users", data={"email": "user@example.com", "action": "reset"})
    link = re.search(r"http://testserver(/reset\?t=[\w.\-]+)", r.text).group(1)
    assert "新しいパスワードを決めてください" in TestClient(app).get(link).text
    admin.post("/admin/users", data={"email": "user@example.com", "action": "verify"})
    assert db(app).query(User).filter_by(email="user@example.com").one().email_verified
    assert "登録されていません" in admin.post("/admin/users", data={"email": "x@example.com", "action": "reset"}).text
    # 管理者でなければ使えない
    assert user.post("/admin/users", data={"email": "user@example.com", "action": "verify"}).status_code == 404


def test_without_mail_nobody_is_asked_to_confirm(tmp_path, now):
    app, _ = make_app(tmp_path)
    c = TestClient(app)
    signup(c, "user@example.com")
    assert "メールアドレスの確認がまだです" not in c.get("/slots").text
    c.post("/logout")
    assert "運営がパスワードを再設定するリンクを作ります" in c.post("/forgot", data={"email": "user@example.com"}).text


def test_people_from_before_count_as_confirmed(tmp_path):
    """列を足す前からいる人は、いきなり予約できなくならない。"""
    import sqlite3

    from app.db import add_missing_columns, make_engine

    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, email VARCHAR, password_hash VARCHAR, meta_username VARCHAR,"
                " signup_ref VARCHAR, nickname VARCHAR NOT NULL DEFAULT '', discord_thread VARCHAR NOT NULL DEFAULT '',"
                " created_at DATETIME)")
    con.execute("INSERT INTO users (email, password_hash) VALUES ('old@example.com', 'x')")
    con.commit()
    con.close()
    add_missing_columns(make_engine(f"sqlite:///{path}"))
    con = sqlite3.connect(path)
    assert con.execute("SELECT email_verified FROM users").fetchone() == (1,)
    con.close()


def test_english_top_page(tmp_path, now):
    """海外の人・会社に見せる英語のトップページ。ヘッダーとフッターも英語になる。"""
    app, _ = make_app(tmp_path)
    c = TestClient(app)
    # 英語の Geaspec 全体の紹介と、英語の Geaspec VR の紹介 (VR の英語は青)
    r = c.get("/en")
    assert r.status_code == 200 and '<html lang="en">' in r.text and "AI organization" in r.text
    assert "geaspec.contact@gmail.com" in r.text and 'href="/"' in r.text and 'href="/en/vr"' in r.text
    r = c.get("/en/vr")
    assert r.status_code == 200
    assert '<html lang="en">' in r.text and "Play VRChat in <mark" in r.text and "Create account" in r.text and "theme-vr" in r.text
    assert "geaspec.contact@gmail.com" in r.text and 'href="/vrchat"' in r.text  # 日本語の VR へ戻るリンク
    ja = c.get("/").text
    assert '<html lang="ja">' in ja and 'href="/en"' in ja and "アカウントを作る" in ja


def test_agent_download_button_points_to_this_version(tmp_path, now):
    from app.version import VERSION

    app, _ = make_app(tmp_path)
    c = TestClient(app)
    r = c.get("/download/agent", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"].endswith(f"/agent-v{VERSION}/GeaspecAgent-Setup-{VERSION}.exe")
    assert 'href="/download/agent"' in c.get("/guide?for=lend").text


def test_bookings_list_shows_upcoming_first_and_folds_the_past(setup, now):
    app, _, user, _ = setup
    assert "これからの予約はありません" in user.get("/bookings").text
    user.post("/slots/1/book")
    page = user.get("/bookings").text
    assert "予約 #1" in page and "終わった予約" not in page  # まだ始まっていない予約は上に出す

    session = db(app)
    booking = session.get(Booking, 1)
    booking.status = BookingStatus.COMPLETED
    session.commit()
    page = user.get("/bookings").text
    assert "これからの予約はありません" in page
    assert "終わった予約（1 件）" in page and "予約 #1" in page

    booking.status = BookingStatus.EXPIRED  # 支払わずに期限が切れた予約は出さない
    session.commit()
    page = user.get("/bookings").text
    assert "予約 #1" not in page and "終わった予約" not in page


def test_geaspec_vr_has_its_own_address(tmp_path, now):
    """Geaspec VR は vr.geaspec.com で見せる。本体で VR のページを開いたら VR の住所へ、その逆も送る。ログインは共通。"""
    app, _ = make_app(tmp_path, base_url="https://geaspec.test", vr_base_url="https://vr.geaspec.test")
    main = TestClient(app, base_url="https://geaspec.test")
    vr = TestClient(app, base_url="https://vr.geaspec.test")
    for path, to in (("/vrchat", "https://vr.geaspec.test/"), ("/slots", "https://vr.geaspec.test/slots"),
                     ("/guide?for=lend", "https://vr.geaspec.test/guide?for=lend"),
                     ("/bookings/3", "https://vr.geaspec.test/bookings/3")):
        r = main.get(path, follow_redirects=False)
        assert r.status_code == 301 and r.headers["location"] == to, path
    assert main.get("/en/vr", follow_redirects=False).headers["location"] == "https://vr.geaspec.test/en"
    assert "Play VRChat in <mark" in vr.get("/en").text and "AI organization" in main.get("/en").text
    for path, to in (("/ai", "https://geaspec.test/ai"), ("/vrchat", "/"), ("/en/vr", "/en")):
        r = vr.get(path, follow_redirects=False)
        assert r.status_code == 301 and r.headers["location"] == to, path

    home = vr.get("/")
    assert home.status_code == 200 and "PC版VRChat</mark>を。" in home.text and "theme-vr" in home.text
    assert '<link rel="canonical" href="https://vr.geaspec.test/">' in home.text
    # Geaspec のマークはどこからでもトップへ。横の「VR」は VR の入口へ
    assert '<a class="logo" href="https://geaspec.test/"' in home.text
    assert '<a class="logo-sub" href="https://vr.geaspec.test/">VR</a>' in home.text
    assert "theme-vr" in vr.get("/slots").text and "theme-vr" in vr.get("/login").text

    top = main.get("/").text
    assert "theme-" not in top.split("<body", 1)[1].split(">", 1)[0]
    assert 'href="https://vr.geaspec.test/"' in top and 'href="https://geaspec.test/ai"' in top
    assert 'href="/slots"' not in top  # 予約まわりは VR のサイトの中だけ
    assert "<loc>https://vr.geaspec.test/</loc>" in main.get("/sitemap.xml").text

    # ログインのクッキーは本体のドメイン全体 (VR の住所にも届く) に付ける
    r = main.post("/signup", data={"email": "user@example.com", "password": "password123", "agree": "1"},
                  follow_redirects=False)
    cookie = r.headers["set-cookie"]
    assert cookie.startswith("geaspec_session=") and "domain=geaspec.test" in cookie.lower() and "secure" in cookie.lower()
    vr.cookies.set("geaspec_session", main.cookies.get("geaspec_session"), domain=".geaspec.test")
    assert vr.get("/account", follow_redirects=False).status_code == 200


def test_each_service_has_its_own_colour(tmp_path, now):
    app, _ = make_app(tmp_path)
    c = TestClient(app)
    body = lambda path: c.get(path).text.split("<body", 1)[1].split(">", 1)[0]
    assert "theme-ai" in body("/ai") and "theme-ai" in body("/ai/host") and "theme-vr" in body("/vrchat")
    assert "theme-gamedev" in body("/gamedev") and "theme-gamedev" in body("/gamedev/host")
    assert "theme-" not in body("/") and "theme-" not in body("/about")


def test_waitlist_for_services_that_are_not_ready(tmp_path, now):
    """準備中の Geaspec AI に「始まったら知らせて」と登録できる。同じ人の 2 回目は書き直し。管理画面で見られる。"""
    app, _ = make_app(tmp_path)
    c = TestClient(app)
    r = c.post("/waitlist", data={"email": "Guest@Example.com", "service": "ai", "role": "guest",
                                   "note": "会議の録音をまとめたい", "back": "/ai"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/ai"
    assert "guest@example.com にお知らせします" in c.get("/ai").text
    c.post("/waitlist", data={"email": "guest@example.com", "service": "ai", "role": "guest", "note": "毎週", "back": "/ai"})
    c.post("/waitlist", data={"email": "host@example.com", "service": "ai", "role": "host", "note": "RTX 4070", "back": "/ai/host"})
    # おかしな値は登録しない・よそのサイトへは戻さない
    assert c.post("/waitlist", data={"email": "x", "service": "ai", "role": "guest", "back": "/ai"},
                  follow_redirects=False).status_code == 303
    r = c.post("/waitlist", data={"email": "a@b.co", "service": "xyz", "role": "guest", "back": "//evil.example"},
               follow_redirects=False)
    assert r.headers["location"] == "/"
    from app.models import WaitlistEntry
    rows = db(app).query(WaitlistEntry).order_by(WaitlistEntry.id).all()
    assert [(w.email, w.role, w.note) for w in rows] == [("guest@example.com", "guest", "毎週"), ("host@example.com", "host", "RTX 4070")]
    admin = TestClient(app)
    signup(admin, "admin@example.com")
    page = admin.get("/admin/waitlist").text
    assert "お知らせの登録（2 件）" in page and "host@example.com" in page and "パソコンを貸したい" in page
    assert TestClient(app).get("/admin/waitlist", follow_redirects=False).status_code in (303, 401, 403)


def test_footer_has_contact_and_discord(tmp_path, now):
    app, _ = make_app(tmp_path)
    page = TestClient(app).get("/").text
    assert 'href="mailto:geaspec.contact@gmail.com"' in page and "Discord へ" not in page  # 招待リンクがなければ出さない



def test_tester_signup(tmp_path, now):
    """先行テストに申し込める。18歳と同意のチェックがないと受け付けない。管理画面で見られる。"""
    app, _ = make_app(tmp_path)
    c = TestClient(app)
    page = c.get("/test").text
    assert "最初にお知らせ" in page and "18歳以上" in page and 'name="agree"' in page
    base = {"email": "Tester@Example.com", "device": "quest", "area": "長野県",
            "times": ["night", "late", "bogus"]}
    r = c.post("/test", data=base, follow_redirects=False)
    assert r.headers["location"] == "/test"
    r = c.post("/test", data={**base, "adult": "1", "agree": "1"}, follow_redirects=False)
    assert r.headers["location"] == "/test?done=1"
    assert "先行登録が完了しました" in c.get("/test?done=1").text
    from app.models import TesterSignup
    rows = db(app).query(TesterSignup).all()
    assert [(t.email, t.area, t.times) for t in rows] == [("tester@example.com", "長野県", "night,late")]
    assert "開始したらメールで知らせてもらう" in c.get("/vrchat").text
    # Geaspec VR の入口にもフォームがあり、そこから送ると入口に戻る
    r = c.post("/test", data={**base, "email": "vr@example.com", "adult": "1", "agree": "1", "back": "/vrchat"},
               follow_redirects=False)
    assert r.headers["location"] == "/vrchat?registered=1#register"
    assert 'name="adult"' in c.get("/vrchat").text and "先行登録が完了しました" in c.get("/vrchat?registered=1").text
    admin = TestClient(app)
    signup(admin, "admin@example.com")
    page = admin.get("/admin/testers").text
    assert "先行登録（2 件）" in page and "長野県" in page and "夜（20〜24時）" in page
    assert TestClient(app).get("/admin/testers", follow_redirects=False).status_code in (303, 401, 403)
    # 表計算ソフトに持ち出せる (Excel で文字化けしないよう BOM 付き)。管理者だけ
    csv_text = admin.get("/admin/testers.csv").content.decode("utf-8")
    assert csv_text.startswith("\ufeff日時,都道府県") and "長野県" in csv_text and "tester@example.com" in csv_text
    assert TestClient(app).get("/admin/testers.csv", follow_redirects=False).status_code in (303, 401, 403)


def test_daily_database_backup(tmp_path):
    """データベースのコピーを backups/ に取り、古いものは決まった数だけ残す。"""
    import datetime as dt
    import sqlite3
    from app import backup
    db_file = tmp_path / "geaspec.db"
    con = sqlite3.connect(db_file)
    con.execute("create table t (x)")
    con.execute("insert into t values (1)")
    con.commit()
    con.close()
    url = f"sqlite:///{db_file.as_posix()}"
    for day in range(1, 5):
        path = backup.backup_once(url, today=dt.date(2026, 11, day), keep=2)
    assert path.name == "geaspec-2026-11-04.db"
    assert sorted(p.name for p in (tmp_path / "backups").glob("*.db")) == ["geaspec-2026-11-03.db", "geaspec-2026-11-04.db"]
    con = sqlite3.connect(path)
    assert con.execute("select x from t").fetchall() == [(1,)]
    con.close()
    assert backup.backup_once("postgresql://x") is None


def test_ai_chat_prototype(setup):
    """借りる人がサイトで聞いた質問を、貸す人の PC (Agent) が受け取って答える。会話はサイトに残る。"""
    app, _vpn, user, agent = setup
    assert "いま答えられるパソコンはありません" in user.get("/ai/chat").text
    # よそのサイトのフォームからは送れない
    assert user.post("/ai/chat", data={"content": "x"}).status_code == 415
    r = user.post("/ai/chat", json={"content": "こんにちは"}).json()
    job_id, cid = r["id"], r["conversation_id"]
    assert user.post("/ai/chat", json={"content": "もう1つ", "conversation_id": cid}).status_code == 429
    assert user.get(f"/ai/chat/jobs/{job_id}").json()["status"] == "queued"
    got = agent.get("/api/agent/ai/next", params={"model": "qwen2.5"}).json()["job"]
    assert got["id"] == job_id and got["messages"] == [{"role": "user", "content": "こんにちは"}]
    assert agent.get("/api/agent/ai/next").json()["job"] is None
    agent.post(f"/api/agent/ai/{job_id}/result", json={"answer": "こんにちは！"})
    assert user.get(f"/ai/chat/jobs/{job_id}").json() == {"status": "done", "answer": "こんにちは！", "model": "qwen2.5", "online": 1}
    # 同じ答えを2回送っても、2回目は捨てる。PC に渡した会話の写しは消える
    assert agent.post(f"/api/agent/ai/{job_id}/result", json={"answer": "x"}).json()["discarded"] is True
    assert user.get(f"/ai/chat/jobs/{job_id}").json()["answer"] == "こんにちは！"
    from app.models import AIJob
    assert db(app).get(AIJob, job_id).messages_json == "[]"
    # 続けて聞くと、前のやりとりも一緒に PC に渡る。会話はサイトに残っていて、開き直しても見える
    job2 = user.post("/ai/chat", json={"content": "元気？", "conversation_id": cid}).json()["id"]
    got = agent.get("/api/agent/ai/next", params={"model": "qwen2.5"}).json()["job"]
    assert got["id"] == job2 and [m["content"] for m in got["messages"]] == ["こんにちは", "こんにちは！", "元気？"]
    agent.post(f"/api/agent/ai/{job2}/result", json={"answer": "元気です"})
    page = user.get(f"/ai/chat?c={cid}").text
    assert "元気です" in page and "いま答えられるパソコン: 1 台" in page and '>こんにちは</a>' in page
    # ほかの人の会話や質問は見られない。ログインしていなければログインへ
    other = TestClient(app)
    signup(other, "other@example.com")
    assert other.get(f"/ai/chat/jobs/{job_id}").status_code == 404
    assert "元気です" not in other.get(f"/ai/chat?c={cid}").text
    assert TestClient(app).get("/ai/chat", follow_redirects=False).status_code == 303
    # 会話を消すと、サイトからも消える
    user.post(f"/ai/chat/{cid}/delete")
    assert "元気です" not in user.get(f"/ai/chat?c={cid}").text


def test_footer_has_lender_app_download(tmp_path, now):
    app, _ = make_app(tmp_path)
    c = TestClient(app)
    for path in ("/", "/vrchat", "/ai", "/en"):
        assert '/download/agent">' in c.get(path).text, path


def test_vr_entrance_links_testers_to_slots_when_there_are_slots(setup, now):
    """VR は準備中でも、空き枠があるときはテストの人が予約へ進める。"""
    app, _vpn, user, _agent = setup
    page = user.get("/vrchat").text
    assert "テストに参加している方は" in page and 'href="/slots"' in page


def test_meta_username_then_back_to_the_chosen_slot(tmp_path, now):
    """枠を選んでから Meta のユーザー名を入れた人は、その枠の確認画面に戻る。よそのページへは戻さない。"""
    app, _ = make_app(tmp_path)
    admin_setup(TestClient(app))
    c = TestClient(app)
    signup(c, "new@example.com", meta=None)
    # 確認画面を開くと、そのまま予約ページ内で Meta ユーザー名の入力を求められる
    r = c.get("/slots/1/confirm", follow_redirects=False)
    assert r.status_code == 200
    assert 'name="meta_username"' in r.text and 'name="next" value="/slots/1/confirm"' in r.text
    assert 'name="next" value="/slots/1/confirm"' in c.get("/account?next=/slots/1/confirm").text
    r = c.post("/account", data={"meta_username": "new.quest", "next": "/slots/1/confirm"}, follow_redirects=False)
    assert r.headers["location"] == "/slots/1/confirm"
    r = c.post("/account", data={"meta_username": "new.quest", "next": "https://evil.example"}, follow_redirects=False)
    assert r.headers["location"] == "/slots"


def test_launch_problem_from_the_pc_shows_on_booking_and_admin_pages(tmp_path, now):
    """貸し手 PC のアプリが VRChat を起動できなかったら、予約ページと管理画面に分かる言葉で出す。"""
    app, _ = make_app(tmp_path)
    admin = TestClient(app)
    token = admin_setup(admin)
    user = TestClient(app)
    signup(user, "user@example.com")
    agent = TestClient(app, headers={"Authorization": f"Bearer {token}"})
    user.post("/slots/1/book")
    now["t"] = dt.datetime(2026, 10, 10, 4, 0)
    agent.get("/api/agent/poll")
    agent.post("/api/agent/bookings/1/started")
    assert "PC からのお知らせ" not in user.get("/bookings/1").text

    r = agent.post("/api/agent/bookings/1/problem", json={"message": "VR モードで VRChat を起動できませんでした"})
    assert r.status_code == 200
    page = user.get("/bookings/1").text
    assert "PC からのお知らせ：VR モードで VRChat を起動できませんでした" in page and "自動でやり直しています" in page
    admin.post("/login", data={"email": "admin@example.com", "password": "password123"})
    admin_page = admin.get("/admin/bookings/1").text
    assert "起動の問題" in admin_page and "VR モードで VRChat を起動できませんでした" in admin_page
    assert "PC のアプリから: VR モードで VRChat を起動できませんでした" in db(app).get(Booking, 1).note

    # 直ったら消える
    agent.post("/api/agent/bookings/1/problem", json={"message": ""})
    assert "PC からのお知らせ" not in user.get("/bookings/1").text
    assert "解消しました" in db(app).get(Booking, 1).note
    assert agent.post("/api/agent/bookings/1/problem", json={"message": 3}).status_code == 400
    assert TestClient(app).post("/api/agent/bookings/1/problem", json={"message": "x"}).status_code == 401

    # 終了の報告に問題が残っていれば、終わったあとも出す
    agent.post("/api/agent/bookings/1/finished",
               json={"clean": True, "end_reason": "duration_elapsed", "problem": "SteamVR を起動できませんでした"})
    b = db(app).get(Booking, 1)
    assert b.launch_problem == "SteamVR を起動できませんでした"
    assert "SteamVR を起動できませんでした" in user.get("/bookings/1").text


def test_borrower_can_ask_the_pc_to_launch_vrchat(setup, now):
    """Quest をつないでも VRChat が映らないとき、借り手が予約ページの「VRChat を起動」を押す。PC のアプリが API で気づく。"""
    app, _, user, agent = setup
    user.post("/slots/1/book")
    assert agent.get("/api/agent/bookings/1").json()["launch_request"] == ""
    # 始まる前は押せない
    user.post("/bookings/1/launch-vrchat")
    assert db(app).get(Booking, 1).launch_requested_at is None
    now["t"] = dt.datetime(2026, 10, 10, 4, 0)
    agent.get("/api/agent/poll")
    agent.post("/api/agent/bookings/1/started")
    page = user.get("/bookings/1").text
    assert 'action="/bookings/1/launch-vrchat"' in page and "VRChat を起動" in page
    r = user.post("/bookings/1/launch-vrchat", follow_redirects=True)
    assert "VR モードで起動します" in r.text
    first = agent.get("/api/agent/bookings/1").json()["launch_request"]
    assert first.startswith("2026-10-10T04:00")
    now["t"] = dt.datetime(2026, 10, 10, 4, 5)
    user.post("/bookings/1/launch-vrchat")
    assert agent.get("/api/agent/bookings/1").json()["launch_request"] != first
    # ほかの人は押せない
    other = TestClient(app)
    signup(other, "other@example.com")
    assert other.post("/bookings/1/launch-vrchat").status_code == 404


def test_tailscale_warning_shows_tailscale_guidance_on_booking_page(setup, now):
    """Tailscale 経由でない VD 接続を Agent が知らせたとき、予約ページに案内が出て、直れば消える。"""
    _, _, user, agent = setup
    user.post("/slots/1/book")
    now["t"] = dt.datetime(2026, 10, 10, 4, 0)
    agent.get("/api/agent/poll")
    agent.post("/api/agent/bookings/1/started")

    msg = "Quest の Tailscale をオンにしてからつなぎ直してください"
    r = agent.post("/api/agent/bookings/1/problem", json={"message": msg})
    assert r.status_code == 200
    page = user.get("/bookings/1").text
    assert f"PC からのお知らせ：{msg}" in page
    assert "音が大きく遅れたり途切れたり" in page
    assert "自動でやり直しています" not in page

    agent.post("/api/agent/bookings/1/problem", json={"message": ""})
    assert msg not in user.get("/bookings/1").text


def test_exhausted_retry_problem_says_could_not_auto_retry_on_booking_page(setup, now):
    """再起動の上限に達したときは「自動でやり直しています」ではなく「やり直せませんでした」と出す。"""
    _, _, user, agent = setup
    user.post("/slots/1/book")
    now["t"] = dt.datetime(2026, 10, 10, 4, 0)
    agent.get("/api/agent/poll")
    agent.post("/api/agent/bookings/1/started")

    msg = "Steam を再起動しても VRChat を起動できませんでした（少し待ってから予約ページの「VRChat を起動」を押すか、運営に連絡してください）"
    r = agent.post("/api/agent/bookings/1/problem", json={"message": msg})
    assert r.status_code == 200
    page = user.get("/bookings/1").text
    assert f"PC からのお知らせ：{msg}" in page
    assert "自動でやり直せませんでした" in page
    assert "自動でやり直しています" not in page
