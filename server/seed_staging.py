"""テスト環境（staging）のデータを 1 コマンドで初期化・再投入するスクリプト。

使い方:
    python server/seed_staging.py
    python server/seed_staging.py --env-file .env.staging
    python server/seed_staging.py --pilot   # 実際に人が試す用 (杉井さん・友だちのアカウント、コワーキングの PC、予約枠)

安全装置:
    - APP_ENV=production が指定されているときは実行を拒否します。
    - 本番用の既定パス (~/GeaspecSite/geaspec.db など) は上書きしません。
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import os
import struct
import sys
import tempfile
import zipfile
import zlib
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent
REPO_ROOT = SERVER_DIR.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from app import clock  # noqa: E402
from app.backup import sqlite_path  # noqa: E402
from app.config import Settings  # noqa: E402
from app.db import Base, add_missing_columns, make_engine, make_sessionmaker  # noqa: E402
from app.models import Booking, BookingStatus, Host, Slot, User  # noqa: E402
from app.security import connection_code, hash_password, hash_token, new_agent_token  # noqa: E402
from app.tester_store import TesterStore  # noqa: E402

# テスト環境専用の固定アカウント・トークン（本番では絶対に使わない値）
STAGING_ADMIN_EMAIL = "admin@staging.geaspec.local"
STAGING_ADMIN_PASSWORD = "staging-admin-pass"
STAGING_USER_PASSWORD = "staging-pass-123"

STAGING_USERS = (
    {
        "role": "admin",
        "email": STAGING_ADMIN_EMAIL,
        "password": STAGING_ADMIN_PASSWORD,
        "meta_username": "staging_admin",
        "nickname": "運営テスト",
    },
    {
        "role": "lender",
        "email": "lender1@staging.geaspec.local",
        "password": STAGING_USER_PASSWORD,
        "meta_username": "staging_lender1",
        "nickname": "テスト貸し手A",
    },
    {
        "role": "lender",
        "email": "lender2@staging.geaspec.local",
        "password": STAGING_USER_PASSWORD,
        "meta_username": "staging_lender2",
        "nickname": "テスト貸し手B",
    },
    {
        "role": "borrower",
        "email": "borrower1@staging.geaspec.local",
        "password": STAGING_USER_PASSWORD,
        "meta_username": "staging_borrower1",
        "nickname": "テスト借り手1",
    },
    {
        "role": "borrower",
        "email": "borrower2@staging.geaspec.local",
        "password": STAGING_USER_PASSWORD,
        "meta_username": "staging_borrower2",
        "nickname": "テスト借り手2",
    },
)

STAGING_HOST_TOKENS = {
    "pc1": "pcvr_staging_host_1",
    "pc2": "pcvr_staging_host_2",
    "pc3": "pcvr_staging_host_3",
}


# --- 実際に人が試す用 (pilot) ----------------------------------------------------
# 公開リポジトリに書かれた固定パスワードは使わず、毎回ランダムに作る。
# 結果は DB と同じフォルダの pilot_credentials.txt に書き出す (コミットしない)。
PILOT_OWNER_EMAIL = "sugii@test.geaspec.local"
PILOT_FRIEND_COUNT = 5
PILOT_HOST_NAME = "コワーキングの PC"
JST = dt.timedelta(hours=9)
# 予約枠: 今日は今から 24 時まで、明日・明後日は 10〜24 時 (JST・1 時間ずつ)
PILOT_DAY_HOURS = (10, 24)
PILOT_EXTRA_DAYS = 2


def _readable_password() -> str:
    """スマホや Quest でも打ちやすい合言葉 (紛らわしい文字を除く)。"""
    import secrets

    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    return "-".join("".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(3))


def pilot_slot_starts(now_utc: dt.datetime) -> list[dt.datetime]:
    """pilot の予約枠の開始時刻 (UTC・naive)。今日の残り + 翌日以降 PILOT_EXTRA_DAYS 日ぶん。"""
    now_jst = now_utc + JST
    starts: list[dt.datetime] = []
    today = now_jst.replace(hour=0, minute=0, second=0, microsecond=0)
    first_today = now_jst.replace(minute=0, second=0, microsecond=0) + dt.timedelta(hours=1)
    h = first_today
    while h < today + dt.timedelta(days=1):
        starts.append(h - JST)
        h += dt.timedelta(hours=1)
    for d in range(1, PILOT_EXTRA_DAYS + 1):
        day = today + dt.timedelta(days=d)
        for hour in range(*PILOT_DAY_HOURS):
            starts.append(day + dt.timedelta(hours=hour) - JST)
    return starts


def _seed_pilot(Session, settings: Settings, cur: dt.datetime, out_dir: Path) -> dict:
    accounts = [{"role": "owner", "email": PILOT_OWNER_EMAIL, "nickname": "杉井", "password": _readable_password()}]
    for i in range(1, PILOT_FRIEND_COUNT + 1):
        accounts.append({"role": "friend", "email": f"friend{i}@test.geaspec.local", "nickname": f"友だち{i}",
                         "password": _readable_password()})
    token = new_agent_token()
    with Session() as db:
        users: dict[str, User] = {}
        for a in accounts:
            # Meta ユーザー名は本人が「アカウント」で入れる (空なら予約の前に入力画面へ案内される)
            u = User(email=a["email"], password_hash=hash_password(a["password"]), meta_username="",
                     nickname=a["nickname"], email_verified=True)
            db.add(u)
            users[a["email"]] = u
        db.flush()
        host = Host(name=PILOT_HOST_NAME, token_hash=hash_token(token), vpn_address="", vpn_borrower_tag="",
                    active=True, pending=False, owner_id=users[PILOT_OWNER_EMAIL].id, machine_id="",
                    last_seen_at=None)
        db.add(host)
        db.flush()
        starts = pilot_slot_starts(cur)
        for s in starts:
            db.add(Slot(host=host, start_at=s, end_at=s + dt.timedelta(hours=1), price_yen=0))
        db.commit()
        host_id = host.id
    code = connection_code(settings.base_url, token)
    result = {
        "pilot": True,
        "database_url": settings.database_url,
        "media_dir": settings.media_dir,
        "tester_db": settings.tester_db,
        "base_url": settings.base_url,
        "users": [{"role": a["role"], "email": a["email"], "password": a["password"], "meta_username": ""}
                  for a in accounts],
        "hosts": [{"id": host_id, "name": PILOT_HOST_NAME, "token": token, "state": "waiting-agent",
                   "connection_code": code}],
        "slots": [(s + JST).strftime("%m/%d %H:%M") for s in starts],
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        "Geaspec テスト環境 (pilot) のアカウント・接続コード  ※人に見せない・コミットしない",
        f"URL: {settings.base_url}",
        f"サイトの合言葉 (SITE_PASSWORD): {settings.site_password or '(未設定)'}",
        f"管理者にするには ADMIN_EMAILS={PILOT_OWNER_EMAIL} で起動",
        "",
    ]
    lines += [f"{a['nickname']}\t{a['email']}\t{a['password']}" for a in accounts]
    lines += ["", f"貸し手 PC「{PILOT_HOST_NAME}」の接続コード (Agent に貼る):", code, "",
              f"予約枠: {len(starts)} 件 ({result['slots'][0]} 〜 {result['slots'][-1]} JST)" if starts else "予約枠: なし"]
    cred = out_dir / "pilot_credentials.txt"
    cred.write_text("\n".join(lines) + "\n", encoding="utf-8")
    result["credentials_file"] = str(cred)
    return result


def load_env_file(path: Path) -> dict[str, str]:
    """シンプルな .env ファイルを読み込む（標準ライブラリのみ）。"""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def make_tiny_png(rgb: tuple[int, int, int] = (46, 160, 120), size: int = 8) -> bytes:
    """標準ライブラリだけで有効な極小 PNG 画像を作る（サンプル写真 zip 用）。"""
    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

    row = b"\x00" + bytes(rgb) * size
    raw = row * size
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def make_sample_screenshots_zip(count: int = 2) -> bytes:
    """VRChat スクリーンショット風の小さな偽 zip を作る。"""
    palette = ((46, 160, 120), (70, 140, 205), (210, 130, 60))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for i in range(max(1, count)):
            zf.writestr(f"VRChat_staging_{i + 1:02d}.png", make_tiny_png(palette[i % len(palette)]))
    return buf.getvalue()


def _production_dirs() -> list[Path]:
    """本番データが置かれうるディレクトリ一覧。"""
    dirs = [Path.home() / "GeaspecSite", Path("/opt/geaspec")]
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        dirs.append(Path(local_app) / "GeaspecSite")
    out: list[Path] = []
    for d in dirs:
        try:
            out.append(d.resolve())
        except OSError:
            continue
    return out


def _looks_like_production_path(path: Path) -> bool:
    """指定パス（またはその配下・親）が本番ディレクトリに該当すれば True。"""
    resolved = path.resolve()
    for prod_dir in _production_dirs():
        if resolved == prod_dir or prod_dir in resolved.parents or resolved in prod_dir.parents:
            return True
    return False


def _staging_root_from_env() -> Path | None:
    """GEASPEC_DATA_DIR が明示指定されていれば、その解決済みパスを返す。"""
    raw = os.environ.get("GEASPEC_DATA_DIR", "").strip()
    if not raw:
        return None
    try:
        return Path(raw).resolve()
    except OSError:
        return None


def _is_staging_dir(directory: Path) -> bool:
    """ディレクトリ自体が staging 専用の場所（またはテスト用一時フォルダ）にあるか。

    ファイル名は一切判定に使わず、ディレクトリ部分のパスだけで判定する。
    """
    resolved = directory.resolve()
    # ホームディレクトリ直下やルートディレクトリ直下は常に不可
    try:
        if resolved == Path.home().resolve() or resolved.parent == resolved:
            return False
    except OSError:
        pass

    env_root = _staging_root_from_env()
    if env_root is not None:
        if _looks_like_production_path(env_root):
            return False
        try:
            if env_root == Path.home().resolve() or env_root.parent == env_root:
                return False
        except OSError:
            pass
        return resolved == env_root or env_root in resolved.parents

    parts_lower = [p.lower() for p in resolved.parts]
    if any(
        marker in part
        for part in parts_lower
        for marker in ("staging_data", "geaspecsite-staging", "staging", "pytest")
    ):
        return True
    try:
        tmp_root = Path(tempfile.gettempdir()).resolve()
        if tmp_root in resolved.parents:
            return True
    except OSError:
        pass
    return False


def validate_staging_paths(settings: Settings) -> tuple[Path | None, Path, Path | None]:
    """削除処理の前に DB・MEDIA_DIR・TESTER_DB と各親フォルダをすべて検証する。

    ファイル名ではなく親フォルダが staging 専用の場所にあることを必須にし、
    1 つでも本番パスまたは staging 以外の場所なら例外を投げて一切削除しない。
    """
    db_file = sqlite_path(settings.database_url)
    media_root = Path(settings.media_dir)
    tester_path = Path(settings.tester_db) if settings.tester_db else None

    # 本番ディレクトリ（およびその親・配下）との衝突チェック
    prod_targets: list[tuple[str, Path]] = [
        ("MEDIA_DIR", media_root),
        ("MEDIA_DIR の親フォルダ", media_root.parent),
    ]
    if db_file is not None:
        prod_targets.insert(0, ("DATABASE_URL の親フォルダ", db_file.parent))
        prod_targets.insert(0, ("DATABASE_URL", db_file))
    if tester_path is not None:
        prod_targets.append(("TESTER_DB", tester_path))
        prod_targets.append(("TESTER_DB の親フォルダ", tester_path.parent))

    for label, target in prod_targets:
        if _looks_like_production_path(target):
            raise RuntimeError(f"本番用パスとみられる {label} ({target}) があるため初期化を中止しました")

    # 親フォルダが staging 専用の場所にあることを必須化（ファイル名は判定に使わない）
    dir_targets: list[tuple[str, Path]] = [("MEDIA_DIR の親フォルダ", media_root.parent)]
    if db_file is not None:
        dir_targets.insert(0, ("DATABASE_URL の親フォルダ", db_file.parent))
    if tester_path is not None:
        dir_targets.append(("TESTER_DB の親フォルダ", tester_path.parent))

    for label, directory in dir_targets:
        if not _is_staging_dir(directory):
            raise RuntimeError(
                f"{label} ({directory}) がテスト環境用のフォルダ（staging_data / GeaspecSite-staging / GEASPEC_DATA_DIR 等）ではないため初期化を中止しました"
            )

    return db_file, media_root, tester_path


def _remove_sqlite_files(db_file: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        target = Path(f"{db_file}{suffix}")
        target.unlink(missing_ok=True)


def _remove_db_backups(db_file: Path) -> None:
    """この DB 自身のバックアップファイルだけを削除する（無関係なファイルには触れない）。"""
    backups_dir = db_file.parent / "backups"
    if not backups_dir.is_dir():
        return
    for pattern in (f"{db_file.stem}-*.db", f"{db_file.stem}-*.tmp"):
        for item in backups_dir.glob(pattern):
            if item.is_file():
                item.unlink(missing_ok=True)
    try:
        backups_dir.rmdir()
    except OSError:
        pass


def _clear_staging_screenshots(shots_dir: Path) -> None:
    """screenshots フォルダ内の Geaspec スクリーンショット zip のみを削除する。"""
    if not shots_dir.is_dir():
        return
    for item in shots_dir.glob("*.zip"):
        if item.is_file():
            item.unlink(missing_ok=True)


def _clear_tester_screenshots(tester_shots_dir: Path) -> None:
    """tester_screenshots フォルダ内のテスト用画像のみを削除する。"""
    if not tester_shots_dir.is_dir():
        return
    for ext in ("*.png", "*.jpg", "*.jpeg", "*.webp"):
        for item in tester_shots_dir.glob(ext):
            if item.is_file():
                item.unlink(missing_ok=True)
    try:
        tester_shots_dir.rmdir()
    except OSError:
        pass


def reset_and_seed(
    settings: Settings,
    *,
    now: dt.datetime | None = None,
    pilot: bool = False,
) -> dict:
    """テスト環境の DB・メディア・テスター DB を初期化し、サンプルデータを投入する。"""
    if not settings.is_staging:
        raise RuntimeError(
            f"APP_ENV={settings.app_env!r} ではテストデータ初期化を実行できません（APP_ENV=staging にしてください）"
        )

    # 削除を始める前に、DB・MEDIA_DIR・TESTER_DB の親フォルダをすべて検証する（1 つでも NG なら何も消さない）
    db_file, media_root, tester_path = validate_staging_paths(settings)

    if db_file is not None:
        db_file.parent.mkdir(parents=True, exist_ok=True)
        _remove_sqlite_files(db_file)
        _remove_db_backups(db_file)

    shots_dir = media_root / "screenshots"
    _clear_staging_screenshots(shots_dir)
    shots_dir.mkdir(parents=True, exist_ok=True)

    if tester_path is not None:
        tester_path.parent.mkdir(parents=True, exist_ok=True)
        _remove_sqlite_files(tester_path)
        _clear_tester_screenshots(tester_path.parent / "tester_screenshots")
        store = TesterStore(str(tester_path))
        store.close()

    engine = make_engine(settings.database_url)
    Base.metadata.create_all(engine)
    add_missing_columns(engine)
    Session = make_sessionmaker(engine)

    cur = now or clock.utcnow()
    cur = cur.replace(microsecond=0)
    hour_floor = cur.replace(minute=0, second=0, microsecond=0)

    if pilot:
        try:
            out_dir = db_file.parent if db_file is not None else media_root
            return _seed_pilot(Session, settings, cur, out_dir)
        finally:
            engine.dispose()

    try:
        with Session() as db:
            users: dict[str, User] = {}
            for spec in STAGING_USERS:
                user = User(
                    email=spec["email"],
                    password_hash=hash_password(spec["password"]),
                    meta_username=spec["meta_username"],
                    nickname=spec["nickname"],
                    email_verified=True,
                )
                db.add(user)
                users[spec["email"]] = user
            db.flush()

            lender1 = users["lender1@staging.geaspec.local"]
            lender2 = users["lender2@staging.geaspec.local"]
            borrower1 = users["borrower1@staging.geaspec.local"]
            borrower2 = users["borrower2@staging.geaspec.local"]

            pc1 = Host(
                name="テストPC-1 (RTX 4070)",
                token_hash=hash_token(STAGING_HOST_TOKENS["pc1"]),
                vpn_address="100.64.0.101",
                vpn_borrower_tag="tag:staging-pc1",
                active=True,
                pending=False,
                owner_id=lender1.id,
                machine_id="staging-machine-pc1",
                last_seen_at=cur,
                specs=json.dumps(
                    {"gpu": "NVIDIA GeForce RTX 4070", "vram_gb": 12, "cpu": "AMD Ryzen 7 7700", "ram_gb": 32},
                    ensure_ascii=False,
                ),
            )
            pc2 = Host(
                name="テストPC-2 (RTX 4090 / オフライン)",
                token_hash=hash_token(STAGING_HOST_TOKENS["pc2"]),
                vpn_address="100.64.0.102",
                vpn_borrower_tag="tag:staging-pc2",
                active=True,
                pending=False,
                owner_id=lender2.id,
                machine_id="staging-machine-pc2",
                last_seen_at=None,
                specs=json.dumps(
                    {"gpu": "NVIDIA GeForce RTX 4090", "vram_gb": 24, "cpu": "Intel Core i9-14900K", "ram_gb": 64},
                    ensure_ascii=False,
                ),
            )
            pc3 = Host(
                name="テストPC-3 (承認待ち)",
                token_hash=hash_token(STAGING_HOST_TOKENS["pc3"]),
                vpn_address="",
                vpn_borrower_tag="",
                active=False,
                pending=True,
                owner_id=lender2.id,
                machine_id="staging-machine-pc3",
                last_seen_at=None,
                specs=json.dumps(
                    {"gpu": "NVIDIA GeForce RTX 4060 Ti", "vram_gb": 16, "cpu": "Intel Core i5-14600K", "ram_gb": 32},
                    ensure_ascii=False,
                ),
            )
            db.add_all([pc1, pc2, pc3])
            db.flush()

            # 1) 過去の完了済み予約（スクリーンショット zip 付き）
            past_slot = Slot(
                host=pc1,
                start_at=hour_floor - dt.timedelta(hours=2),
                end_at=hour_floor - dt.timedelta(hours=1),
                price_yen=500,
            )
            db.add(past_slot)
            db.flush()

            sample_zip_rel = f"screenshots/staging-sample-past.zip"
            (media_root / sample_zip_rel).write_bytes(make_sample_screenshots_zip(count=2))
            past_report = {
                "session_id": f"booking-sample-past",
                "host": pc1.name,
                "started_at": (past_slot.start_at).isoformat(timespec="seconds"),
                "ended_at": (past_slot.play_end_at).isoformat(timespec="seconds"),
                "planned_duration_min": 55.0,
                "end_reason": "duration_elapsed",
                "streamer": "vd",
                "clean": True,
                "errors": [],
                "warnings": [],
                "dry_run": True,
                "simulated": True,
            }
            past_booking = Booking(
                slot=past_slot,
                user=borrower1,
                status=BookingStatus.COMPLETED,
                created_at=past_slot.start_at - dt.timedelta(minutes=30),
                paid_at=past_slot.start_at - dt.timedelta(minutes=30),
                started_at=past_slot.start_at,
                finished_at=past_slot.play_end_at,
                payment_provider="free",
                amount_yen=0,
                end_reason="duration_elapsed",
                clean=True,
                report_json=json.dumps(past_report, ensure_ascii=False),
                screenshots_file=sample_zip_rel,
                screenshots_count=2,
                screenshots_expires_at=cur + dt.timedelta(days=settings.screenshot_days),
            )
            db.add(past_booking)

            # 2) まもなく開始する予約（シミュレーター起動後すぐ拾えるように lead 時間内）
            imminent_start = cur + dt.timedelta(minutes=2)
            imminent_end = imminent_start + dt.timedelta(hours=1)
            imminent_slot = Slot(host=pc1, start_at=imminent_start, end_at=imminent_end, price_yen=500)
            db.add(imminent_slot)
            db.flush()
            imminent_booking = Booking(
                slot=imminent_slot,
                user=borrower1,
                status=BookingStatus.CONFIRMED,
                created_at=cur - dt.timedelta(minutes=10),
                paid_at=cur - dt.timedelta(minutes=10),
                payment_provider="free",
                amount_yen=0,
            )
            db.add(imminent_booking)

            # 3) PC-1 の今後の 1 時間枠（正時区切り）: うち 1 つは borrower2 の予約済み、残りは空き枠
            first_future_hour = imminent_end.replace(minute=0, second=0, microsecond=0) + dt.timedelta(hours=1)
            pc1_future_slots: list[Slot] = []
            for offset in range(6):
                s = first_future_hour + dt.timedelta(hours=offset)
                slot = Slot(host=pc1, start_at=s, end_at=s + dt.timedelta(hours=1), price_yen=500)
                db.add(slot)
                pc1_future_slots.append(slot)
            # 明日分も 4 枠
            tomorrow_base = first_future_hour + dt.timedelta(days=1)
            for offset in range(4):
                s = tomorrow_base + dt.timedelta(hours=offset)
                db.add(Slot(host=pc1, start_at=s, end_at=s + dt.timedelta(hours=1), price_yen=500))
            db.flush()

            future_booking = Booking(
                slot=pc1_future_slots[1],
                user=borrower2,
                status=BookingStatus.CONFIRMED,
                created_at=cur - dt.timedelta(minutes=5),
                paid_at=cur - dt.timedelta(minutes=5),
                payment_provider="free",
                amount_yen=0,
            )
            db.add(future_booking)

            # 4) PC-2（オフライン PC）の空き枠 4 つ
            for offset in range(4):
                s = first_future_hour + dt.timedelta(hours=offset)
                db.add(Slot(host=pc2, start_at=s, end_at=s + dt.timedelta(hours=1), price_yen=700))

            db.commit()

            return {
                "database_url": settings.database_url,
                "media_dir": str(media_root),
                "tester_db": settings.tester_db,
                "users": [
                    {
                        "role": spec["role"],
                        "email": spec["email"],
                        "password": spec["password"],
                        "meta_username": spec["meta_username"],
                    }
                    for spec in STAGING_USERS
                ],
                "hosts": [
                    {"id": pc1.id, "name": pc1.name, "token": STAGING_HOST_TOKENS["pc1"], "state": "online"},
                    {"id": pc2.id, "name": pc2.name, "token": STAGING_HOST_TOKENS["pc2"], "state": "offline"},
                    {"id": pc3.id, "name": pc3.name, "token": STAGING_HOST_TOKENS["pc3"], "state": "pending"},
                ],
                "bookings": {
                    "past_completed_id": past_booking.id,
                    "imminent_confirmed_id": imminent_booking.id,
                    "future_confirmed_id": future_booking.id,
                },
            }
    finally:
        engine.dispose()


def resolve_staging_env(env_file: Path | None = None) -> dict[str, str]:
    """テスト環境用の環境変数をまとめる（既存の環境変数が優先）。"""
    staging_dir = SERVER_DIR / "staging_data"
    defaults = {
        "APP_ENV": "staging",
        "BASE_URL": "http://localhost:8001",
        "DATABASE_URL": f"sqlite:///{(staging_dir / 'geaspec.db').as_posix()}",
        "MEDIA_DIR": str(staging_dir / "media"),
        "TESTER_DB": str(staging_dir / "tester_bot.db"),
        "ADMIN_EMAILS": STAGING_ADMIN_EMAIL,
        "SECRET_KEY": "staging-local-seed-key",
        "FREE_MODE": "1",
        "SIMPLE_MODE": "1",
        "VR_ONLY": "1",
        "PAYMENT_PROVIDERS": "fake",
        "VPN_MODE": "manual",
    }
    candidates = [env_file] if env_file else [REPO_ROOT / ".env.staging", SERVER_DIR / ".env.staging"]
    file_vals: dict[str, str] = {}
    for path in candidates:
        if path and path.is_file():
            file_vals = load_env_file(path)
            break
    merged = {**defaults, **file_vals}
    for key, value in os.environ.items():
        if value != "":
            if key in ("DATABASE_URL", "MEDIA_DIR", "TESTER_DB") and key in file_vals and file_vals[key] != value:
                print(
                    f"注意: 環境変数 {key} が .env.staging の設定を上書きしています（{value}）",
                    file=sys.stderr,
                )
            merged[key] = value
    # 相対パスは server/ 基準に統一し、リポジトリ直下から実行しても同じ場所を指すようにする
    db_url = merged.get("DATABASE_URL", "")
    if db_url.startswith("sqlite:///./"):
        rel = db_url[len("sqlite:///./"):]
        merged["DATABASE_URL"] = f"sqlite:///{(SERVER_DIR / rel).resolve().as_posix()}"
    for key in ("MEDIA_DIR", "TESTER_DB"):
        raw = merged.get(key, "")
        if raw and not Path(raw).is_absolute():
            merged[key] = str((SERVER_DIR / raw).resolve())
    return merged


def print_summary(result: dict) -> None:
    print("=" * 64)
    print(" Geaspec テスト環境データを初期化しました")
    print("=" * 64)
    print(f" DB:        {result['database_url']}")
    print(f" Media:     {result['media_dir']}")
    if result["tester_db"]:
        print(f" Tester DB: {result['tester_db']}")
    print()
    if result.get("pilot"):
        print(" [pilot] 杉井さん・友だちのアカウント、コワーキングの PC、予約枠を作りました。")
        print(f"  予約枠: {len(result['slots'])} 件")
        print(f"  パスワードと接続コードはこのファイルにあります（人に見せない）: {result['credentials_file']}")
        print("=" * 64)
        return
    print(" [テスト用アカウント]")
    for u in result["users"]:
        print(f"  - ({u['role']:8s}) {u['email']}  /  パスワード: {u['password']}  (Meta: {u['meta_username']})")
    print()
    print(" [テスト用 PC と Agent トークン]")
    for h in result["hosts"]:
        print(f"  - #{h['id']} {h['name']} [{h['state']}] -> トークン: {h['token']}")
    print()
    b = result["bookings"]
    print(" [初期予約]")
    print(f"  - 予約 #{b['imminent_confirmed_id']}: まもなく開始 (confirmed, PC-1, borrower1) ← シミュレーターですぐ拾えます")
    print(f"  - 予約 #{b['future_confirmed_id']}: 今後の予約 (confirmed, PC-1, borrower2)")
    print(f"  - 予約 #{b['past_completed_id']}: 終了済み + 写真 zip あり (completed, PC-1, borrower1)")
    print("=" * 64)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Geaspec テスト環境データを初期化・再投入します。")
    parser.add_argument("--env-file", type=Path, default=None, help="読み込む .env.staging ファイルのパス")
    parser.add_argument("--json", action="store_true", help="結果を JSON で出力する")
    parser.add_argument("--pilot", action="store_true",
                        help="実際に人が試す用のデータにする (ランダムなパスワード・コワーキングの PC・今日から 3 日分の枠)")
    args = parser.parse_args(argv)

    env = resolve_staging_env(args.env_file)
    old_env = dict(os.environ)
    try:
        os.environ.update(env)
        settings = Settings.from_env()
        result = reset_and_seed(settings, pilot=args.pilot)
    except RuntimeError as exc:
        print(f"エラー: {exc}", file=sys.stderr)
        return 1
    finally:
        os.environ.clear()
        os.environ.update(old_env)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print_summary(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
