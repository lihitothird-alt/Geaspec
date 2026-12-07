"""『はじめての準備』(/prepare)・『買う前に試したい人』の案内・『PC を貸したい人へ』(/lend/about) のテスト。"""

from __future__ import annotations

import sys
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import WaitlistEntry  # noqa: E402


def _settings(tmp_path: Path, **kw) -> Settings:
    tmp_path.mkdir(parents=True, exist_ok=True)
    base = dict(
        database_url=f"sqlite:///{(tmp_path / 'g.db').as_posix()}",
        media_dir=str(tmp_path / "media"),
        secret_key="test-secret",
    )
    base.update(kw)
    return Settings(**base)


def test_prepare_page_has_onboarding_checklist_and_try_before_buy(tmp_path):
    app = create_app(_settings(tmp_path, vr_only=True, app_env="staging"))
    with TestClient(app) as client:
        r = client.get("/prepare")
        assert r.status_code == 200
        text = r.text
        assert 'class=" theme-vr"' in text
        # 1) VRChat アカウント作成（メール・年齢の確認）
        assert "VRChat のアカウントを作る" in text
        assert "https://vrchat.com/home/register" in text
        assert "メールアドレス" in text and "生年月日（年齢の確認）" in text
        # 2) Virtual Desktop 購入（2,490 円）
        assert "Virtual Desktop" in text and "2,490 円" in text and "Meta ストア" in text
        # 3) Meta ユーザー名の確かめ方（スマホの Meta Horizon アプリ）
        assert "Meta Horizon" in text
        assert "/static/guide/meta-1-app.webp" in text
        assert "/static/guide/meta-2-home.webp" in text
        assert "/static/guide/meta-3-profile.webp" in text
        # 4) 5GHz Wi-Fi・VPN オフのチェックリスト & 予約への導線
        assert "5GHz" in text and "VPN" in text
        assert 'data-prep-checklist' in text
        assert 'href="/slots"' in text
        # 買う前に試したい方の案内（体験会・友だちの Quest・Meta 公式返金条件）
        assert 'id="try-before-buy"' in text
        assert "体験会" in text
        assert "友だちの Quest" in text
        assert "14 日以内" in text and "2 時間未満" in text
        assert "https://www.meta.com/jp/legal/quest/quest-rift-content-refund-policy/" in text
        # 内部名や検証用 PC 名を出さない
        assert "home-pc" not in text


def test_vr_only_top_and_slots_link_to_prepare_try_and_lender_page(tmp_path):
    app = create_app(_settings(tmp_path, vr_only=True, app_env="staging"))
    with TestClient(app) as client:
        top = client.get("/")
        assert top.status_code == 200
        assert 'href="/prepare"' in top.text
        assert 'href="/prepare#try-before-buy"' in top.text
        assert 'href="/lend/about"' in top.text
        assert "PC を貸したい人へ" in top.text
        assert "Geaspec AI" not in top.text and "Geaspec Studio" not in top.text

        slots = client.get("/slots")
        assert slots.status_code == 200
        assert 'href="/prepare"' in slots.text
        assert 'href="/prepare#try-before-buy"' in slots.text


def test_lender_about_page_and_waitlist_registration(tmp_path):
    app = create_app(_settings(tmp_path, vr_only=True, admin_emails=("admin@example.com",)))
    with TestClient(app) as client:
        r = client.get("/lend/about")
        assert r.status_code == 200
        text = r.text
        assert 'class=" theme-vr"' in text
        assert "PC を貸したい人へ" in text
        # 貸し手の得と準備（docs/pilot/lender-pc-coworking.md の内容をやさしく）
        assert "スリープしない" in text
        assert "貸し出し専用の Windows ユーザー" in text
        assert "SteamVR" in text and "VRChat" in text
        assert "Virtual Desktop Streamer" in text and "Allow remote connections" in text
        assert "Geaspec Agent" in text
        assert 'href="/guide?for=lend"' in text
        # 内部情報・home-pc は出さない
        assert "home-pc" not in text
        assert "pilot_credentials" not in text
        # 事前登録フォーム（VR 貸し手）
        assert 'action="/waitlist"' in text
        assert 'name="service" value="vr"' in text
        assert 'name="role" value="host"' in text

        # 事前登録を送信できる
        post = client.post(
            "/waitlist",
            data={
                "email": "Lender@Example.com",
                "service": "vr",
                "role": "host",
                "note": "RTX 4070・平日の昼",
                "back": "/lend/about",
            },
            follow_redirects=False,
        )
        assert post.status_code == 303
        assert post.headers["location"] == "/lend/about"
        after = client.get("/lend/about")
        assert "lender@example.com にお知らせします" in after.text

        with app.state.Session() as db:
            row = db.scalar(select(WaitlistEntry).where(WaitlistEntry.email == "lender@example.com"))
            assert row is not None
            assert row.service == "vr" and row.role == "host" and row.note == "RTX 4070・平日の昼"

    # 管理画面のお知らせ登録一覧にも Geaspec VR として表示される
    with TestClient(app) as admin:
        admin.post("/signup", data={"email": "admin@example.com", "password": "password123", "agree": "1"})
        wl = admin.get("/admin/waitlist")
        assert wl.status_code == 200
        assert "Geaspec VR" in wl.text
        assert "パソコンを貸したい" in wl.text
        assert "lender@example.com" in wl.text


def test_prepare_and_lend_about_work_with_site_gate_and_seo(tmp_path):
    # 合言葉ありでも /prepare・/lend/about・/waitlist は読める（noindex になる）
    gated = create_app(_settings(tmp_path / "gated", site_password="secret", vr_only=True))
    with TestClient(gated) as client:
        for path in ("/prepare", "/lend/about"):
            r = client.get(path, follow_redirects=False)
            assert r.status_code == 200, path
            assert r.headers["x-robots-tag"] == "noindex, nofollow"
        post = client.post(
            "/waitlist",
            data={"email": "host2@example.com", "service": "vr", "role": "host", "back": "/lend/about"},
            follow_redirects=False,
        )
        assert post.status_code == 303 and post.headers["location"] == "/lend/about"

    # 公開サイト（本番相当）では検索対象・sitemap に載り、VR サブドメインでは VR 側へ送る
    pub = create_app(_settings(tmp_path / "pub", vr_base_url="https://vr.geaspec.test"))
    with TestClient(pub) as client:
        sitemap = client.get("/sitemap.xml").text
        assert "<loc>https://vr.geaspec.test/prepare</loc>" in sitemap
        assert "<loc>https://vr.geaspec.test/lend/about</loc>" in sitemap
        for path in ("/prepare", "/lend/about"):
            r = client.get(path, follow_redirects=False)
            assert r.status_code == 301
            assert r.headers["location"] == f"https://vr.geaspec.test{path}"
