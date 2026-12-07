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


def test_vr_only_is_off_by_default_and_from_env(monkeypatch):
    monkeypatch.delenv("VR_ONLY", raising=False)
    monkeypatch.setenv("SECRET_KEY", "x")
    assert Settings.from_env().vr_only is False
    monkeypatch.setenv("VR_ONLY", "1")
    assert Settings.from_env().vr_only is True


def test_production_top_keeps_ai_and_studio(tmp_path):
    with TestClient(create_app(_settings(tmp_path))) as client:
        r = client.get("/")
        assert r.status_code == 200
        assert 'href="/ai"' in r.text and 'href="/gamedev"' in r.text
        assert client.get("/ai").status_code == 200
        assert client.get("/gamedev").status_code == 200
        assert client.get("/ai/host").status_code == 200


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
        # テスト環境の帯は残す
        assert 'class="staging-bar"' in r.text
        for path in ("/ai", "/gamedev", "/ai/requests", "/ai/host", "/gamedev/host", "/ai/chat"):
            assert client.get(path).status_code == 404, path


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
