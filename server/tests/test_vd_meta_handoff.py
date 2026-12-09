"""Virtual Desktop Streamer 向けの Meta ユーザー名引き継ぎ・準備済みフローのテスト。"""

from __future__ import annotations

import datetime as dt
import re
import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from app import clock  # noqa: E402
from app.config import Settings  # noqa: E402
from app.db import add_missing_columns, make_engine  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import Booking, BookingStatus, Host, Slot, User  # noqa: E402
from app.payments import FakePayments  # noqa: E402
from app.security import hash_token  # noqa: E402
from app.vpn import ManualVpn  # noqa: E402

NOW = dt.datetime(2026, 12, 7, 10, 0, 0)  # UTC = JST 19:00


@pytest.fixture
def now(monkeypatch):
    current = {"t": NOW}
    monkeypatch.setattr(clock, "utcnow", lambda: current["t"])
    return current


def _make_app(tmp_path: Path, *, vr_only: bool = True, free_mode: bool = True):
    settings = Settings(
        database_url=f"sqlite:///{(tmp_path / 'vd.db').as_posix()}",
        secret_key="test-secret",
        admin_emails=frozenset({"lender@example.com"}),
        agent_start_lead_seconds=120,
        media_dir=str(tmp_path / "media"),
        free_mode=free_mode,
        vr_only=vr_only,
    )
    return create_app(settings, payments={"fake": FakePayments()}, vpn=ManualVpn())


def _signup(client: TestClient, email: str, meta: str | None = "", nickname: str = ""):
    r = client.post("/signup", data={"email": email, "password": "password123", "agree": "1"}, follow_redirects=False)
    assert r.status_code == 303
    if meta:
        data = {"meta_username": meta}
        if nickname:
            data["nickname"] = nickname
        client.post("/account", data=data)


def _setup_lender_and_slots(app, slot_count: int = 1):
    """貸し手（オーナー）と PC・空き枠を作り、(lender_client, agent_client) を返す。"""
    lender = TestClient(app)
    _signup(lender, "lender@example.com", meta="lender_meta", nickname="貸し手さん")
    with app.state.Session() as db:
        owner = db.query(User).filter_by(email="lender@example.com").one()
        host = Host(
            name="コワーキングの PC",
            token_hash=hash_token("pcvr_test_token_12345"),
            owner_id=owner.id,
            active=True,
            pending=False,
        )
        db.add(host)
        db.flush()
        for i in range(slot_count):
            start = NOW + dt.timedelta(hours=1 + i)
            db.add(Slot(host=host, start_at=start, end_at=start + dt.timedelta(hours=1), price_yen=500))
        db.commit()
    agent = TestClient(app, headers={"Authorization": "Bearer pcvr_test_token_12345"})
    return lender, agent


def test_slots_and_confirm_prompt_meta_username_inline_preserving_nickname(tmp_path, now):
    """Meta ユーザー名が未入力の借り手は、予約ページ（空き枠・確認画面）で先に入力でき、ニックネームも消えない。"""
    app = _make_app(tmp_path, vr_only=True, free_mode=True)
    _setup_lender_and_slots(app, slot_count=1)

    borrower = TestClient(app)
    _signup(borrower, "friend1@example.com", meta=None)
    with app.state.Session() as db:
        u = db.query(User).filter_by(email="friend1@example.com").one()
        u.nickname = "友だち1"
        db.commit()

    # 空き枠ページで inline 入力フォームが出る
    slots_html = borrower.get("/slots").text
    assert "先に Meta（Quest）のユーザー名を入れてください" in slots_html
    assert 'name="meta_username"' in slots_html
    assert 'name="next" value="/slots"' in slots_html

    # 枠の確認ページでも、/account に飛ばずその場で入力できる
    confirm_html = borrower.get("/slots/1/confirm").text
    assert "先に Meta（Quest）のユーザー名を入れてください" in confirm_html
    assert 'name="next" value="/slots/1/confirm"' in confirm_html
    assert "無料で予約する" not in confirm_html

    # 不正な Meta ユーザー名は確認画面にエラーを出して戻る
    bad = borrower.post("/account", data={"meta_username": "x", "next": "/slots/1/confirm"}, follow_redirects=False)
    assert bad.status_code == 303 and bad.headers["location"] == "/slots/1/confirm"

    # 正しい Meta ユーザー名を入れると確認画面に戻り、ニックネームも残る
    ok = borrower.post("/account", data={"meta_username": "friend_one.vr", "next": "/slots/1/confirm"}, follow_redirects=False)
    assert ok.status_code == 303 and ok.headers["location"] == "/slots/1/confirm"
    with app.state.Session() as db:
        u = db.query(User).filter_by(email="friend1@example.com").one()
        assert u.meta_username == "friend_one.vr"
        assert u.nickname == "友だち1"

    # 確認画面に予約ボタンが出て予約できる
    confirm_ready = borrower.get("/slots/1/confirm").text
    assert "friend_one.vr" in confirm_ready
    assert "無料で予約する" in confirm_ready


def test_book_saves_meta_username_on_booking_and_accepts_inline_field(tmp_path, now):
    """予約に Meta ユーザー名がスナップショット保存され、後からプロフィールを変えても予約時の名前が残る。"""
    app = _make_app(tmp_path)
    _setup_lender_and_slots(app, slot_count=1)
    borrower = TestClient(app)
    _signup(borrower, "b@example.com", meta=None)

    # POST /slots/1/book に直接 meta_username を渡しても保存して予約できる
    r = borrower.post("/slots/1/book", data={"meta_username": "quest_taro"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/bookings/1"

    with app.state.Session() as db:
        b = db.get(Booking, 1)
        assert b.meta_username == "quest_taro"
        assert b.borrower_meta_username == "quest_taro"
        assert b.vd_ready is False

    # ユーザーがプロフィールを変えても、確定済み予約の名前はそのまま
    borrower.post("/account", data={"meta_username": "other_name"})
    with app.state.Session() as db:
        b = db.get(Booking, 1)
        assert b.borrower_meta_username == "quest_taro"


def test_agent_poll_and_vd_ready_flow_and_permissions(tmp_path, now):
    """Agent API で次の人の Meta ユーザー名を受け取り、貼り終わったら ✓（準備済み）をサーバーへ返せる。"""
    app = _make_app(tmp_path)
    lender, agent = _setup_lender_and_slots(app, slot_count=1)

    borrower = TestClient(app)
    _signup(borrower, "guest@example.com", meta="guest_quest_99")
    borrower.post("/slots/1/book")

    # 予約詳細ではまだ貸し手の準備待ち
    page_before = borrower.get("/bookings/1").text
    assert "guest_quest_99" in page_before
    assert "登録するのを待っています" in page_before

    # Agent poll で次の人の Meta ユーザー名と未準備状態が渡される
    poll = agent.get("/api/agent/poll").json()
    assert poll["action"] == "none"
    nxt = poll["next"]
    assert nxt["booking_id"] == 1
    assert nxt["borrower_meta_username"] == "guest_quest_99"
    assert nxt["vd_ready"] is False
    assert nxt["vd_ready_at"] is None
    assert nxt["upcoming_meta_usernames"] == ["guest_quest_99"]
    assert nxt["vd_max_usernames"] == 4

    # 別ホスト・未認証は拒否される
    assert TestClient(app).post("/api/agent/bookings/1/vd-ready").status_code == 401
    with app.state.Session() as db:
        db.add(Host(name="別PC", token_hash=hash_token("pcvr_other_host_999"), active=True))
        db.commit()
    other_agent = TestClient(app, headers={"Authorization": "Bearer pcvr_other_host_999"})
    assert other_agent.post("/api/agent/bookings/1/vd-ready").status_code == 404

    # Agent が「貼り終わった ✓」を送る
    res = agent.post("/api/agent/bookings/1/vd-ready", json={"ready": True})
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True and body["vd_ready"] is True and body["vd_ready_at"] is not None

    # poll・booking status・借り手ページ・貸し手ページすべてに反映される
    assert agent.get("/api/agent/poll").json()["next"]["vd_ready"] is True
    status_resp = agent.get("/api/agent/bookings/1").json()
    assert status_resp["vd_ready"] is True and status_resp["borrower_meta_username"] == "guest_quest_99"
    assert "launch_request" in status_resp
    assert "準備が完了しています" in borrower.get("/bookings/1").text
    assert "Streamer 準備済み" in lender.get("/lend").text

    # 準備済みを解除もできる
    undo = agent.post("/api/agent/bookings/1/vd-ready", json={"ready": False})
    assert undo.status_code == 200 and undo.json()["vd_ready"] is False

    # Web の /lend からも「貼り終わった ✓」を押せる
    r = lender.post("/lend/bookings/1/vd-ready", data={"ready": "1"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/lend#upcoming"
    assert agent.get("/api/agent/poll").json()["next"]["vd_ready"] is True

    # 開始時刻直前の start ペイロードにも vd_ready が入る
    now["t"] = NOW + dt.timedelta(minutes=59)
    start_job = agent.get("/api/agent/poll").json()
    assert start_job["action"] == "start"
    assert start_job["borrower_meta_username"] == "guest_quest_99"
    assert start_job["vd_ready"] is True

    # 完了後の予約は vd-ready を 400 で断る
    agent.post("/api/agent/bookings/1/started")
    agent.post("/api/agent/bookings/1/finished", json={"clean": True, "end_reason": "duration_elapsed"})
    assert agent.post("/api/agent/bookings/1/vd-ready", json={"ready": True}).status_code == 400


def test_over_four_distinct_borrowers_triggers_limit_guidance(tmp_path, now):
    """異なる 5 人の予約が入ると、Agent API の人数と /lend の 4 人上限案内が出る。"""
    app = _make_app(tmp_path)
    lender, agent = _setup_lender_and_slots(app, slot_count=6)

    names = ["alice_vr", "bob_vr", "carol_vr", "dave_vr", "erin_vr", "Alice_VR"]
    for idx, meta in enumerate(names, start=1):
        c = TestClient(app)
        _signup(c, f"u{idx}@example.com", meta=meta)
        r = c.post(f"/slots/{idx}/book", follow_redirects=False)
        assert r.status_code == 303

    poll = agent.get("/api/agent/poll").json()
    nxt = poll["next"]
    # 大文字小文字違いの重複は 1 人として数える (5 人)
    assert nxt["upcoming_meta_usernames"] == ["alice_vr", "bob_vr", "carol_vr", "dave_vr", "erin_vr"]
    assert len(nxt["upcoming_meta_usernames"]) == 5

    lend_html = lender.get("/lend").text
    assert "5 人分の予約があります" in lend_html
    assert "最大 4 人まで" in lend_html


def test_add_missing_columns_migrates_legacy_bookings_table(tmp_path):
    """古い bookings テーブルにも meta_username / vd_ready_at 列が自動で足される。"""
    db_path = tmp_path / "legacy.db"
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE bookings (id INTEGER PRIMARY KEY, slot_id INTEGER, user_id INTEGER, status VARCHAR)")
    con.commit()
    con.close()

    engine = make_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        add_missing_columns(engine)
        con = sqlite3.connect(db_path)
        cols = {row[1] for row in con.execute("PRAGMA table_info(bookings)").fetchall()}
        con.close()
        assert "meta_username" in cols
        assert "vd_ready_at" in cols
        assert "launch_problem" in cols
        assert "launch_requested_at" in cols
    finally:
        engine.dispose()
