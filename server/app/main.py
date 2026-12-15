"""Web サイト・管理画面・Stripe Webhook・Agent API をまとめた FastAPI アプリ。

起動 (開発):
    uvicorn app.main:app --reload
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import logging
import asyncio
import hashlib
import hmac
import re
import secrets
import zipfile
from pathlib import Path
from typing import Iterator
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from fastapi.templating import Jinja2Templates
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from . import account_links, clock, feedback, invite, services, social, web_test
from .config import Settings
from .db import Base, add_missing_columns, make_engine, make_sessionmaker
from . import backup
from .models import AIConversation, AIJob, AIMessage, Booking, BookingStatus, Feedback, Host, Slot, TesterSignup, User, WaitlistEntry
from .payments import PROVIDER_LABELS, PaymentGateway, build_payments
from .security import connection_code, hash_password, hash_token, new_agent_token, verify_password
from .mail import Mailer, build_mailer
from .tester_store import MISSIONS, TesterStore
from .version import VERSION
from .vpn import VpnProvider, build_vpn

log = logging.getLogger(__name__)
HERE = Path(__file__).parent
REF_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
MACHINE_ID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
META_USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{2,64}$")
# 合言葉なしで通すパス。Agent・決済サービスからの通知は機械が呼ぶので、それぞれ別の方法で認証している
SITE_GATE_OPEN_PREFIXES = (
    "/site-login", "/join", "/guide", "/test", "/about", "/legal/", "/healthz", "/robots.txt", "/sitemap.xml", "/static/",
    "/api/agent/", "/api/bot/",
    "/stripe/webhook",
    # ホーム画面アプリの設定と裏方のスクリプト。ブラウザは合言葉の Cookie を付けずに読みに来る
    "/manifest.webmanifest", "/sw.js",
)
# Geaspec VR の住所で見せるページ (本体の住所で開いたら VR の住所へ送る)
VR_PREFIXES = ("/slots", "/bookings", "/lend", "/following", "/lenders", "/feedback", "/guide", "/test")
# 本体の住所だけで見せるページ (VR の住所で開いたら本体へ送る)
MAIN_ONLY_PATHS = ("/ai", "/gamedev", "/about")
MAIN_ONLY_PREFIXES = ("/admin", "/ai/", "/gamedev/")
# 検索エンジンに載せるページ (だれでも見られる案内だけ。アカウントや予約、管理のページは載せない)
INDEXABLE_PATHS = ("/", "/ai", "/gamedev", "/vrchat", "/en", "/en/vr", "/guide", "/about", "/slots", "/legal/terms", "/legal/privacy", "/legal/platforms")
LEGAL_PAGES = {"tokushoho": "特定商取引法に基づく表記", "terms": "利用規約", "privacy": "プライバシーポリシー",
               "platforms": "VRChat・Steam などの規約について"}


def create_app(
    settings: Settings | None = None,
    payments: dict[str, PaymentGateway] | None = None,
    vpn: VpnProvider | None = None,
    mailer: Mailer | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    engine = make_engine(settings.database_url)
    Base.metadata.create_all(engine)
    add_missing_columns(engine)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        backup.start_daily(settings.database_url)  # 1日1回、データベースのコピーを取る
        yield

    app = FastAPI(title=settings.service_name, docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.settings = settings
    Slot.turnover = dt.timedelta(minutes=max(0, settings.turnover_minutes))
    app.state.Session = make_sessionmaker(engine)
    app.state.payments = payments or build_payments(settings)
    app.state.vpn = vpn or build_vpn(settings)
    app.state.mailer = mailer or build_mailer(settings)
    # テストの記録 (Discord ボットと同じファイル)。ないときは、予約ページにテストのチェックリストを出さない
    app.state.tester_store = TesterStore(settings.tester_db) if settings.tester_db else None
    tester_shots = Path(settings.tester_db).parent / "tester_screenshots" if settings.tester_db else None
    media_root = Path(settings.media_dir)
    (media_root / "screenshots").mkdir(parents=True, exist_ok=True)
    public_host = urlsplit(settings.base_url).hostname if settings.secure_cookies else None
    vr_host = urlsplit(settings.vr_base_url).hostname if settings.vr_base_url else None
    # パスワードの再設定メールを最後に送った時刻 (ユーザー番号ごと)
    reset_sent: dict[int, float] = {}

    @app.middleware("http")
    async def force_https(request: Request, call_next):
        """http:// で来た人を https:// に送る。ログインのクッキーは https でしか送られないため。

        Cloudflare から来た通信は、元が http か https かを X-Forwarded-Proto で教えてくれる。
        この PC で開く localhost はそのまま。
        """
        visitor = request.headers.get("cf-visitor", "")  # Cloudflare が付ける {"scheme":"https"} (念のため、行ったり来たりを防ぐ)
        if (public_host and request.url.hostname in (public_host, vr_host) and request.url.scheme == "http"
                and '"https"' not in visitor):
            code = 301 if request.method in ("GET", "HEAD") else 308
            return RedirectResponse(str(request.url.replace(scheme="https", port=None)), status_code=code)
        return await call_next(request)

    def indexable(path: str) -> bool:
        """検索エンジンに載せてよいページか (テスト環境・合言葉・招待制のときは、どこも載せない)。"""
        return not settings.is_staging and not (settings.site_password or settings.invite_only) and path in INDEXABLE_PATHS

    @app.middleware("http")
    async def private_site(request: Request, call_next):
        """案内のページだけ検索エンジンに載せる。合言葉か招待リンクを使う設定なら、招待した人だけに見せる (ふだんは公開)。"""
        path = request.url.path
        if (settings.site_password or settings.invite_only) and not path.startswith(SITE_GATE_OPEN_PREFIXES):
            if not request.session.get("site_ok"):
                target = path + (f"?{request.url.query}" if request.url.query else "")
                return RedirectResponse(f"/site-login?next={target}", status_code=303)
        response = await call_next(request)
        if not indexable(path) and not path.startswith("/static/"):
            response.headers["X-Robots-Tag"] = "noindex, nofollow"
        if path.startswith("/static/") and response.status_code == 200:
            # サイトは家の PC から Tailscale Funnel 経由で届くので、CSS や画像は毎回取りに行かせない。
            # style.css は ?v=版 を付けて読むので、新しい版にすると読み直される
            response.headers["Cache-Control"] = "public, max-age=86400"
        return response

    def vr_address(path: str) -> str:
        """VR の住所でのこのページの住所 (中の名前 /vrchat・/en/vr を、VR の住所の / と /en に戻す)。"""
        return settings.vr_base_url + {"/vrchat": "/", "/en/vr": "/en"}.get(path, path)

    def public_address(path: str) -> str:
        """このページの正式な住所。VR を別の住所で見せているときは、VR のページは VR の住所。"""
        if settings.vr_base_url and (path in ("/vrchat", "/en/vr") or path.startswith(VR_PREFIXES)):
            return vr_address(path)
        return settings.base_url + path

    @app.middleware("http")
    async def vr_site(request: Request, call_next):
        """Geaspec VR を別の住所 (vr.geaspec.com) で見せる。

        VR の住所の「/」は VR の紹介ページ。本体の住所で VR のページ (空き枠・予約など) を開いた人は VR の住所へ送り、
        VR の住所で本体だけのページ (AI など) を開いた人は本体へ送る。ログインは両方の住所で共通。
        """
        if not vr_host or request.method not in ("GET", "HEAD"):
            return await call_next(request)
        path, query = request.url.path, (f"?{request.url.query}" if request.url.query else "")
        if request.url.hostname == vr_host:
            if path in ("/vrchat", "/en/vr"):
                return RedirectResponse(("/" if path == "/vrchat" else "/en") + query, status_code=301)
            if path == "/en":
                request.scope["path"] = "/en/vr"  # VR の住所の英語ページは、VR の英語の紹介
                return await call_next(request)
            if path in MAIN_ONLY_PATHS or path.startswith(MAIN_ONLY_PREFIXES):
                return RedirectResponse(settings.base_url + path + query, status_code=301)
            if path == "/":
                request.scope["path"] = "/vrchat"
            return await call_next(request)
        if path in ("/vrchat", "/en/vr"):
            return RedirectResponse(settings.vr_base_url + ("/" if path == "/vrchat" else "/en") + query, status_code=301)
        if path.startswith(VR_PREFIXES):
            return RedirectResponse(settings.vr_base_url + path + query, status_code=301)
        return await call_next(request)

    # HTML と CSS を圧縮して送る (Funnel 経由でも速く表示されるように)
    app.add_middleware(GZipMiddleware, minimum_size=1000)
    # SessionMiddleware を後から追加して外側にし、上の合言葉チェックでセッションを読めるようにする
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key,
        same_site="lax",
        https_only=settings.secure_cookies,
        # VR を別の住所で見せるときは、ログインを両方の住所で共通にする (名前を変えて、前の住所だけのクッキーと混ざらないように)
        **({"domain": public_host, "session_cookie": "geaspec_session"} if vr_host and public_host else {}),
        max_age=14 * 24 * 3600,
    )
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.filters["jst"] = lambda v, fmt="%Y/%m/%d %H:%M": clock.to_jst(v).strftime(fmt) if v else "-"
    templates.env.filters["yen"] = lambda v: f"{v:,}円"
    weekdays = "月火水木金土日"
    templates.env.filters["wday"] = lambda v: weekdays[clock.to_jst(v).weekday()]
    templates.env.filters["iso"] = services.iso_utc
    templates.env.filters["minutes_text"] = services.minutes_text
    templates.env.globals["until_text"] = services.until_text
    templates.env.globals["provider_labels"] = PROVIDER_LABELS
    templates.env.globals["trial_minutes"] = 0 if settings.free_mode else settings.trial_minutes
    # 表示は枠の終わり (例: 16:00) にして、片づけのぶん早く終わることを「(5分前に終了)」と添える
    templates.env.globals["turnover_minutes"] = settings.turnover_minutes
    templates.env.globals["free_mode"] = settings.free_mode
    css_hash = hashlib.sha256((HERE / "static" / "style.css").read_bytes()).hexdigest()[:8]
    templates.env.globals["asset_version"] = f"{VERSION}-{css_hash}"
    templates.env.globals["indexable"] = indexable

    def site_area(request: Request) -> str:
        """どのサイトのページか: "vr" (青)・"ai" (赤)・"gamedev" (紫)・"main" (緑、Geaspec 本体)。"""
        path = request.url.path
        if settings.vr_only and path not in ("/en",):  # VR だけを見せるときは、どのページも Geaspec VR の見た目にする
            return "vr"
        if (vr_host and request.url.hostname == vr_host) or path in ("/vrchat", "/en/vr") or path.startswith(VR_PREFIXES):
            return "vr"
        if path == "/ai" or path.startswith("/ai/"):
            return "ai"
        if path == "/gamedev" or path.startswith("/gamedev/"):
            return "gamedev"
        return "main"

    def page_url(request: Request) -> str:
        """このページの正式な住所 (検索エンジン・SNS 向け)。VR の住所で見ているときは VR の住所。"""
        return vr_address(request.url.path) if (vr_host and request.url.hostname == vr_host) else public_address(request.url.path)

    templates.env.globals["site_area"] = site_area
    templates.env.globals["vr_en_home"] = settings.vr_base_url + "/en" if settings.vr_base_url else "/en/vr"
    templates.env.globals["page_url"] = page_url
    # VR のサイトの入口と、本体の住所 (VR の住所から本体のページへ戻るリンクに付ける)
    templates.env.globals["vr_home"] = settings.vr_base_url + "/" if settings.vr_base_url else "/vrchat"
    templates.env.globals["main_url"] = settings.base_url if settings.vr_base_url else ""
    templates.env.globals["simple"] = settings.simple_mode
    templates.env.globals["vr_only"] = settings.vr_only
    templates.env.globals["mail_enabled"] = app.state.mailer.enabled
    templates.env.globals["is_staging"] = settings.is_staging
    templates.env.globals["app_env"] = settings.app_env

    # --- 共通 ---------------------------------------------------------------

    # --- お知らせメール -------------------------------------------------------

    def send_mail(to: str, subject: str, body: str) -> None:
        if not to:
            return
        footer = f"\n\n――\n{settings.service_name}\n{settings.base_url}\n（このメールは自動で送っています）"
        try:
            app.state.mailer.send(to, f"【{settings.service_name}】{subject}", body + footer)
        except Exception:  # noqa: BLE001 - メールが送れなくても予約などの処理は続ける
            log.exception("メールの準備に失敗しました: %s", subject)

    def needs_email_check(user: User) -> bool:
        """メールアドレスの確認がまだで、予約できない (メールを送れないサイトでは確かめようがないので求めない)。"""
        return app.state.mailer.enabled and not user.email_verified

    def send_verify_mail(user: User) -> None:
        link = f"{settings.base_url}/verify?t={account_links.verify_token(settings.secret_key, user.id, user.email, clock.utcnow())}"
        send_mail(user.email, "メールアドレスの確認",
                  f"{settings.service_name} に登録いただき、ありがとうございます。\n\n"
                  f"下のリンクを開くと、メールアドレスの確認が終わり、予約できるようになります（{account_links.VERIFY_DAYS} 日間有効）。\n{link}\n\n"
                  "心当たりがない場合は、このメールを無視してください。")

    def send_reset_mail(user: User) -> None:
        token = account_links.reset_token(settings.secret_key, user.id, user.password_hash, clock.utcnow())
        send_mail(user.email, "パスワードの再設定",
                  f"パスワードを再設定するには、下のリンクを開いて新しいパスワードを決めてください"
                  f"（{account_links.RESET_HOURS} 時間有効・1 回だけ使えます）。\n{settings.base_url}/reset?t={token}\n\n"
                  "心当たりがない場合は、このメールを無視してください（パスワードは変わりません）。")

    def booking_when(booking: Booking) -> str:
        s = booking.slot
        return f"{clock.to_jst(s.start_at):%m/%d}（{'月火水木金土日'[clock.to_jst(s.start_at).weekday()]}）{clock.to_jst(s.start_at):%H:%M}〜{clock.to_jst(s.end_at):%H:%M}"

    def confirm_and_notify(db: Session, booking: Booking, now: dt.datetime) -> None:
        """支払い完了 → 予約確定。はじめて確定したときだけ、借り手と貸し手にメールを送る。"""
        was = booking.status
        services.confirm_booking(db, booking, app.state.vpn, now)
        if was == BookingStatus.CONFIRMED or booking.status != BookingStatus.CONFIRMED:
            return
        when, host = booking_when(booking), booking.slot.host
        send_mail(
            booking.user.email,
            f"予約が確定しました {when}",
            f"ご予約ありがとうございます。\n\n日時: {when}\nPC: {host.name}\n\n"
            f"時間になったら Quest で Virtual Desktop を開いてください。くわしい手順は予約ページにあります。\n"
            f"{settings.base_url}/bookings/{booking.id}",
        )
        if host.owner and host.owner.email != booking.user.email:
            meta = booking.borrower_meta_username
            meta_text = (
                f"\n次の人の Meta ユーザー名: {meta}\n"
                "Geaspec アプリ（またはサイトの「貸し出し」ページ）からコピーして、"
                "Virtual Desktop Streamer の「Oculus/Meta Username(s)」に貼り、✓ を押してください。\n"
            ) if meta else "\n"
            send_mail(
                host.owner.email,
                f"新しい予約が入りました {when}",
                f"あなたの PC「{host.name}」に予約が入りました。\n\n日時: {when}{meta_text}\n"
                "時間になると、アプリが自動で準備します。PC の電源を入れ、貸し出し専用のユーザーでサインインしたままにしてください。",
            )

    def get_db(request: Request) -> Iterator[Session]:
        db = request.app.state.Session()
        try:
            yield db
        finally:
            db.close()

    def current_user(request: Request, db: Session) -> User | None:
        uid = request.session.get("uid")
        return db.get(User, uid) if uid else None

    def is_admin(user: User | None) -> bool:
        return bool(user and user.email.lower() in settings.admin_emails)

    def flash(request: Request, message: str, kind: str = "info") -> None:
        request.session.setdefault("flash", []).append({"kind": kind, "message": message})

    def render(request: Request, db: Session, name: str, status_code: int = 200, **ctx) -> HTMLResponse:
        user = current_user(request, db)
        messages = request.session.pop("flash", [])
        return templates.TemplateResponse(
            request,
            name,
            {
                "settings": settings, "user": user, "is_admin": is_admin(user), "messages": messages,
                "is_lender": bool(user and db.scalar(select(Host.id).where(Host.owner_id == user.id).limit(1))),
                "email_unverified": bool(user and needs_email_check(user)),
                **ctx,
            },
            status_code=status_code,
        )

    def redirect(url: str) -> RedirectResponse:
        return RedirectResponse(url, status_code=303)

    def require_user(request: Request, db: Session) -> User:
        user = current_user(request, db)
        if not user:
            raise HTTPException(status_code=303, headers={"Location": f"/login?next={request.url.path}"})
        return user

    def require_admin(request: Request, db: Session) -> User:
        user = require_user(request, db)
        if not is_admin(user):
            raise HTTPException(status_code=404)
        return user

    # --- 公開ページ ---------------------------------------------------------

    def landing(request: Request, db: Session, ref: str, template: str):
        # 広告などの流入元 (例: /?ref=himari-ryokan)。登録時にユーザーへ記録する
        if ref and REF_RE.match(ref):
            request.session["ref"] = ref
        slots = services.available_slots(db, clock.utcnow(), settings.hold_minutes)
        min_price = min((s.price_yen for s in slots), default=None)
        return render(request, db, template, slot_count=len(slots), min_price=min_price,
                      discord_url=settings.discord_invite_url, **test_choices)

    # VRAM の階層ごとに、向いている仕事 (AI の仕事を振り分ける目安)
    VRAM_TIERS = (
        ("8GB 級", 0, 12, "軽い推論（要約・分類・文字起こし・埋め込みの作成など）"),
        ("12〜16GB 級", 12, 24, "中くらいのモデル・画像生成"),
        ("24GB 級以上", 24, 10_000, "大きめのモデル・重い仕事"),
    )

    # 以前の「GPU をさがす」と「参加している PC」。いま登録されている PC はすべて Geaspec VR のホストなので、
    # AI 側に PC の一覧は出さない (VR の PC は Geaspec VR の空き枠で見られる)
    @app.get("/gpus")
    @app.get("/hosts")
    def hosts_moved():
        return RedirectResponse("/ai", status_code=301)

    # 準備中のサービス (Geaspec AI・ゲーム開発)。それぞれ「頼む」「依頼一覧」「貸し出し」のページを持つ
    SERVICES = {"ai": "Geaspec AI", "gamedev": "Geaspec Studio"}
    WAITLIST_ROLES = {"guest": "頼みたい", "host": "パソコンを貸したい"}

    def hidden_when_vr_only() -> None:
        """VR だけを見せる設定 (VR_ONLY=1) では、Geaspec AI・Studio のページはないものとして扱う (コードは残す)。"""
        if settings.vr_only:
            raise HTTPException(404)

    @app.get("/ai", response_class=HTMLResponse)
    def ai_page(request: Request, db: Session = Depends(get_db)):
        """Geaspec AI: AI の仕事を、何台ものパソコンに分けて頼む (準備中)。"""
        hidden_when_vr_only()
        return render(request, db, "ai.html", tiers=VRAM_TIERS, service="ai")

    @app.get("/gamedev", response_class=HTMLResponse)
    def gamedev_page(request: Request, db: Session = Depends(get_db)):
        """Geaspec Studio: ゲーム作りの作業を、役割を分けた AI のチームに頼む (準備中)。"""
        hidden_when_vr_only()
        return render(request, db, "gamedev.html", service="gamedev")

    def service_page(service: str, page: str):
        """依頼一覧 (requests) と貸し出し (host) のページ。どちらも準備中で、始まったら知らせる登録だけ。"""
        def handler(request: Request, db: Session = Depends(get_db)):
            hidden_when_vr_only()
            return render(request, db, "service_soon.html", service=service, page=page)
        return handler

    for _service in SERVICES:
        for _page in ("requests", "host"):
            app.add_api_route(f"/{_service}/{_page}", service_page(_service, _page), methods=["GET"],
                              response_class=HTMLResponse)

    @app.post("/waitlist")
    def waitlist_join(request: Request, email: str = Form(""), service: str = Form(""), role: str = Form(""),
                      note: str = Form(""), back: str = Form("/"), db: Session = Depends(get_db)):
        """「始まったら知らせる」に登録する (同じメール・サービス・立場なら書き直す)。"""
        email = email.strip().lower()
        if not back.startswith("/") or back.startswith("//"):
            back = "/"
        if service not in SERVICES or role not in WAITLIST_ROLES or not EMAIL_RE.match(email) or len(email) > 255:
            flash(request, "メールアドレスを確かめて、もう一度送ってください。", "error")
            return redirect(back)
        row = db.scalar(select(WaitlistEntry).where(WaitlistEntry.email == email, WaitlistEntry.service == service,
                                                    WaitlistEntry.role == role))
        if row is None:
            row = WaitlistEntry(email=email, service=service, role=role)
            db.add(row)
        row.note = note.strip()[:1000]
        db.commit()
        flash(request, f"登録しました。{SERVICES[service]}が始まったら、{email} にお知らせします。")
        return redirect(back)

    TEST_DEVICES = {"quest": "Quest など単体の VR ヘッドセット", "pcvr": "PC につなぐ VR ヘッドセット",
                    "desktop": "VR なし（パソコンの画面で VRChat）", "phone": "スマホ（VRChat のスマホ版）"}
    TEST_PCS = {"gaming": "ゲーミング PC がある", "normal": "ふつうの PC はある", "none": "PC はない"}  # 前の版の登録の表示用
    TEST_AREAS = {p: p for p in """北海道 青森県 岩手県 宮城県 秋田県 山形県 福島県 茨城県 栃木県 群馬県 埼玉県 千葉県 東京都 神奈川県 新潟県 富山県 石川県 福井県 山梨県 長野県 岐阜県 静岡県 愛知県 三重県 滋賀県 京都府 大阪府 兵庫県 奈良県 和歌山県 鳥取県 島根県 岡山県 広島県 山口県 徳島県 香川県 愛媛県 高知県 福岡県 佐賀県 長崎県 熊本県 大分県 宮崎県 鹿児島県 沖縄県""".split()}
    TEST_AREAS.update({"overseas": "海外", "tokyo": "東京23区", "nagano": "長野県", "other": "そのほか"})
    TEST_AREA_CHOICES = [p for p in TEST_AREAS if p not in ("tokyo", "nagano", "other")]
    _regions = [("北海道・東北", 7), ("関東", 7), ("中部", 9), ("近畿", 7), ("中国", 5), ("四国", 4), ("九州・沖縄", 8)]
    TEST_AREA_GROUPS, _i = [], 0
    for _name, _n in _regions:  # 選びやすいように地方ごとにまとめる
        TEST_AREA_GROUPS.append((_name, TEST_AREA_CHOICES[_i:_i + _n]))
        _i += _n
    TEST_AREA_GROUPS.append(("そのほか", TEST_AREA_CHOICES[_i:]))
    TEST_TIMES = {"morning": "朝（6〜12時）", "day": "昼（12〜17時）", "evening": "夕方（17〜20時）",
                  "night": "夜（20〜24時）", "late": "深夜（0〜6時）",
                  "weekday_day": "平日の昼", "weekday_night": "平日の夜", "holiday_day": "休日の昼",
                  "holiday_night": "休日の夜"}
    TEST_TIME_CHOICES = ["morning", "day", "evening", "night", "late"]
    test_choices = dict(devices=TEST_DEVICES, pcs=TEST_PCS, areas=TEST_AREAS, times=TEST_TIMES,
                        area_choices=TEST_AREA_CHOICES, area_groups=TEST_AREA_GROUPS,
                        time_choices=TEST_TIME_CHOICES)

    @app.get("/test", response_class=HTMLResponse)
    def test_page(request: Request, db: Session = Depends(get_db)):
        return render(request, db, "test.html", discord_url=settings.discord_invite_url, **test_choices)

    @app.post("/test")
    async def test_join(request: Request, db: Session = Depends(get_db)):
        form = await request.form()
        email = str(form.get("email", "")).strip().lower()
        device, area = (str(form.get(k, "")) for k in ("device", "area"))
        times = [t for t in form.getlist("times") if t in TEST_TIME_CHOICES]
        back = "/vrchat" if form.get("back") == "/vrchat" else "/test"
        if not (EMAIL_RE.match(email) and len(email) <= 255 and device in TEST_DEVICES
                and area in TEST_AREA_CHOICES and form.get("adult") and form.get("agree")):
            flash(request, "入っていない項目があります。たしかめて、もう一度送ってください。", "error")
            return redirect(f"{back}#register" if back == "/vrchat" else "/test")
        row = db.scalar(select(TesterSignup).where(TesterSignup.email == email))
        if row is None:
            row = TesterSignup(email=email)
            db.add(row)
        row.device, row.has_pc, row.area, row.times = device, "", area, ",".join(times)
        db.commit()
        for admin_email in sorted(settings.admin_emails):
            send_mail(admin_email, "Geaspec VR の先行登録がありました",
                      f"{TEST_AREAS[area]} / {TEST_DEVICES[device]}\n"
                      f"ふだんの VRChat の時間: {'、'.join(TEST_TIMES[t] for t in times) or 'なし'}\n\n一覧: /admin/testers")
        return redirect("/vrchat?registered=1#register" if back == "/vrchat" else "/test?done=1")

    @app.get("/admin/testers", response_class=HTMLResponse)
    def admin_testers(request: Request, db: Session = Depends(get_db)):
        require_admin(request, db)
        rows = db.scalars(select(TesterSignup).order_by(TesterSignup.created_at.desc())).all()
        return render(request, db, "admin/testers.html", rows=rows, **test_choices)

    @app.get("/admin/testers.csv")
    def admin_testers_csv(request: Request, db: Session = Depends(get_db)):
        require_admin(request, db)
        import csv
        import io
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["日時", "都道府県", "使う機器", "ふだんの時間", "メールアドレス"])
        for r in db.scalars(select(TesterSignup).order_by(TesterSignup.created_at)).all():
            w.writerow([templates.env.filters["jst"](r.created_at), TEST_AREAS.get(r.area, r.area),
                        TEST_DEVICES.get(r.device, r.device),
                        "、".join(TEST_TIMES.get(t, t) for t in r.times.split(",") if t), r.email])
        return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="geaspec-vr-preregistration.csv"'})

    @app.get("/admin/waitlist", response_class=HTMLResponse)
    def admin_waitlist(request: Request, db: Session = Depends(get_db)):
        require_admin(request, db)
        rows = db.scalars(select(WaitlistEntry).order_by(WaitlistEntry.created_at.desc())).all()
        return render(request, db, "admin/waitlist.html", rows=rows, services=SERVICES, roles=WAITLIST_ROLES)

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request, ref: str = "", db: Session = Depends(get_db)):
        """Geaspec 全体のトップ: 業務委託で AI の仕事を分散して処理する基盤。用途別のページへ案内する。

        VR だけを見せる設定 (VR_ONLY=1) では、Geaspec VR のページをトップにする。
        """
        return landing(request, db, ref, "vrchat.html" if settings.vr_only else "index.html")

    @app.get("/vrchat", response_class=HTMLResponse)
    def vrchat(request: Request, ref: str = "", db: Session = Depends(get_db)):
        """PC版VRChat を遊びたい人向けのページ (もとのトップページ)。"""
        return landing(request, db, ref, "vrchat.html")

    @app.get("/download/agent")
    def download_agent():
        """貸す人の Windows アプリ。サイトと同じ版のインストーラーに飛ばす (版が変わってもリンクはそのまま)。"""
        from .version import AGENT_SETUP_URL

        return RedirectResponse(AGENT_SETUP_URL, status_code=302)

    @app.get("/en", response_class=HTMLResponse)
    def index_en(request: Request, db: Session = Depends(get_db)):
        """英語の Geaspec 全体の紹介 (海外の人・会社向け)。"""
        return render(request, db, "index_en.html", page_lang="en")

    @app.get("/en/vr", response_class=HTMLResponse)
    def vrchat_en(request: Request, db: Session = Depends(get_db)):
        """英語の Geaspec VR の紹介 (VRChat などの会社・海外の人向け)。予約などのページは日本語のまま。"""
        slots = services.available_slots(db, clock.utcnow(), settings.hold_minutes)
        return render(request, db, "vrchat_en.html", slot_count=len(slots), page_lang="en")

    @app.get("/guide", response_class=HTMLResponse)
    def guide(request: Request, db: Session = Depends(get_db)):
        """画像つきの「はじめての方へ」。申し込む前にも読めるよう、招待リンクなしで見られる。

        ?for=lend で PC を貸す人向けの説明に切り替える (上のスイッチでいつでも切り替えられる)。
        """
        lend = request.query_params.get("for") == "lend"
        return render(request, db, "guide.html", lend=lend)

    @app.get("/about", response_class=HTMLResponse)
    def about(request: Request, db: Session = Depends(get_db)):
        """名前の由来。"""
        return render(request, db, "about.html")

    @app.get("/legal/{page}", response_class=HTMLResponse)
    def legal(page: str, request: Request, db: Session = Depends(get_db)):
        if page not in LEGAL_PAGES or (page == "tokushoho" and settings.free_mode):
            raise HTTPException(404)
        template = "platforms.html" if page == "platforms" else "legal.html"
        return render(request, db, template, page=page, title=LEGAL_PAGES[page])

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/robots.txt", response_class=PlainTextResponse)
    def robots():
        if site_gated() or settings.is_staging:
            return "User-agent: *\nDisallow: /\n"
        private = ("/admin", "/api/", "/account", "/bookings", "/join", "/site-login", "/login", "/signup")
        return "User-agent: *\n" + "".join(f"Disallow: {p}\n" for p in private) + \
            f"Allow: /\nSitemap: {settings.base_url}/sitemap.xml\n"

    @app.get("/sitemap.xml")
    def sitemap():
        if site_gated() or settings.is_staging:
            raise HTTPException(404)
        urls = "".join(f"<url><loc>{public_address(p)}</loc></url>" for p in INDEXABLE_PATHS)
        xml = f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>'
        return Response(xml, media_type="application/xml")

    # --- ホーム画面アプリ (iPhone / Android) --------------------------------

    @app.get("/manifest.webmanifest")
    def web_manifest():
        name = settings.service_name
        manifest = {
            "name": name,
            "short_name": name,
            "description": "VR ヘッドセットひとつで PC 版 VRChat を予約",
            "lang": "ja",
            "id": "/",
            "start_url": "/bookings?source=app",
            "scope": "/",
            "display": "standalone",
            "background_color": "#f3f5f5",
            "theme_color": "#f3f5f5",
            "icons": [
                {"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
                {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
                {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
            ],
        }
        return JSONResponse(manifest, media_type="application/manifest+json")

    @app.get("/sw.js")
    def service_worker():
        # サイト全体を範囲にするため /static/ ではなくここから配る。中身が変わっても古いものが残らないよう毎回確認させる
        return FileResponse(HERE / "static" / "sw.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})

    @app.get("/app", response_class=HTMLResponse)
    def app_install(request: Request, db: Session = Depends(get_db)):
        hidden_in_simple_mode()
        return render(request, db, "app.html")

    def hidden_in_simple_mode() -> None:
        """試作版では使わない機能 (フォロー・貸し手ページと評価・アプリとして使う) は、ないものとして扱う。"""
        if settings.simple_mode:
            raise HTTPException(404)

    def safe_next(next: str, default: str = "/") -> str:
        # オープンリダイレクト防止: サイト内のパスだけ許可
        return next if next.startswith("/") and not next.startswith("//") else default

    def site_gated() -> bool:
        return bool(settings.site_password or settings.invite_only)

    @app.get("/site-login", response_class=HTMLResponse)
    def site_login_form(request: Request, next: str = "/", db: Session = Depends(get_db)):
        if not site_gated():  # 公開しているサイトでは、入口はない (古いリンクから来ても、そのまま進める)
            return redirect(safe_next(next))
        return render(request, db, "site_login.html", next=safe_next(next))

    @app.get("/join")
    def join(request: Request, t: str = "", next: str = "", db: Session = Depends(get_db)):
        """Discord のボットが渡した本人専用リンク。開いた人はサイトに入れて、Meta ユーザー名も引き継ぐ。"""
        data = invite.read_token(settings.secret_key, t, clock.utcnow().replace(tzinfo=dt.timezone.utc))
        if data is None:
            if site_gated():
                return render(request, db, "site_login.html", status_code=400, next="/", expired=True)
            # 公開しているサイトなら、期限切れのリンクでもそのまま入れる (Meta ユーザー名とスレッドは引き継がない)
            flash(request, "リンクの期限が切れていたので、Discord のスレッドとはつながっていません。"
                           "スレッドの「サイトを開く」で新しいリンクを受け取れます", "error")
            return redirect("/slots" if current_user(request, db) else "/signup")
        request.session["site_ok"] = True
        if META_USERNAME_RE.match(data["meta"]):
            request.session["invite_meta"] = data["meta"]
        if data["thread"]:
            request.session["discord_thread"] = data["thread"]
            user = current_user(request, db)
            if user and user.discord_thread != data["thread"]:
                user.discord_thread = data["thread"]
                db.commit()
        if next:
            return redirect(safe_next(next))
        return redirect("/slots" if current_user(request, db) else "/signup")

    @app.post("/site-login")
    async def site_login(request: Request, password: str = Form(""), next: str = Form("/")):
        if settings.site_password and hmac.compare_digest(password.encode(), settings.site_password.encode()):
            request.session["site_ok"] = True
            return redirect(safe_next(next))
        await asyncio.sleep(1)  # 総当たりを遅くする
        db = request.app.state.Session()
        try:
            return render(
                request, db, "site_login.html", status_code=401,
                error="合言葉が違います", next=safe_next(next),
            )
        finally:
            db.close()

    # --- アカウント ---------------------------------------------------------

    @app.get("/signup", response_class=HTMLResponse)
    def signup_form(request: Request, db: Session = Depends(get_db)):
        return render(request, db, "signup.html")

    @app.post("/signup")
    def signup(
        request: Request,
        email: str = Form(...),
        password: str = Form(...),
        agree: str = Form(""),
        db: Session = Depends(get_db),
    ):
        email = email.strip().lower()
        error = None
        if not EMAIL_RE.match(email):
            error = "メールアドレスの形式が正しくありません"
        elif len(password) < 8:
            error = "パスワードは 8 文字以上にしてください"
        elif not agree:
            error = "利用規約とプライバシーポリシーへの同意が必要です"
        if error:
            return render(request, db, "signup.html", status_code=400, error=error, email=email)
        user = User(email=email, password_hash=hash_password(password), signup_ref=request.session.get("ref", ""),
                    meta_username=request.session.get("invite_meta", ""),
                    discord_thread=request.session.get("discord_thread", ""),
                    email_verified=not app.state.mailer.enabled or email in settings.admin_emails)
        db.add(user)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return render(
                request, db, "signup.html", status_code=400, error="このメールアドレスは登録済みです",
                email=email, registered=True,
            )
        request.session["uid"] = user.id
        if needs_email_check(user):
            send_verify_mail(user)
            request.session["verify_sent_at"] = clock.utcnow().timestamp()
            flash(request, f"登録しました。{email} に確認のメールを送りました。メールのリンクを開くと予約できるようになります")
            return redirect("/slots" if user.meta_username else "/account")
        if user.meta_username:
            flash(request, "登録しました。空き枠から好きな時間をえらんでください")
            return redirect("/slots")
        flash(request, "登録しました。Meta (Quest) のユーザー名を設定してください")
        return redirect("/account")

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request, next: str = "/slots", db: Session = Depends(get_db)):
        return render(request, db, "login.html", next=next)

    @app.post("/login")
    def login(
        request: Request,
        email: str = Form(...),
        password: str = Form(...),
        next: str = Form("/slots"),
        db: Session = Depends(get_db),
    ):
        user = db.scalar(select(User).where(User.email == email.strip().lower()))
        if not user or not verify_password(password, user.password_hash):
            return render(
                request, db, "login.html", status_code=400,
                error="メールアドレスかパスワードが違います", next=next, email=email,
            )
        site_ok, invite_meta = request.session.get("site_ok"), request.session.get("invite_meta")
        thread = request.session.get("discord_thread", "")
        request.session.clear()
        request.session["uid"] = user.id
        if site_ok:
            request.session["site_ok"] = True
        if invite_meta and not user.meta_username:
            user.meta_username = invite_meta
        if thread:
            request.session["discord_thread"] = thread
            user.discord_thread = thread
        db.commit()
        return redirect(safe_next(next, "/slots"))

    # --- パスワードの再設定・メールアドレスの確認 --------------------------------

    @app.get("/forgot", response_class=HTMLResponse)
    def forgot_form(request: Request, email: str = "", db: Session = Depends(get_db)):
        return render(request, db, "forgot.html", email=email)

    @app.post("/forgot", response_class=HTMLResponse)
    def forgot(request: Request, email: str = Form(""), db: Session = Depends(get_db)):
        email = email.strip().lower()
        if not app.state.mailer.enabled:
            return render(request, db, "forgot.html", email=email, no_mail=True)
        user = db.scalar(select(User).where(User.email == email)) if EMAIL_RE.match(email) else None
        now = clock.utcnow().timestamp()
        # 同じ人に何通も送らない (いたずら対策)。登録されているかどうかは、画面ではわからないようにする
        if user and now - reset_sent.get(user.id, 0) > 120:
            reset_sent[user.id] = now
            send_reset_mail(user)
        return render(request, db, "forgot.html", email=email, sent=True)

    def password_hash_of(db: Session):
        return lambda uid: (u.password_hash if (u := db.get(User, uid)) else None)

    @app.get("/reset", response_class=HTMLResponse)
    def reset_form(request: Request, t: str = "", db: Session = Depends(get_db)):
        valid = account_links.read_reset(settings.secret_key, t, clock.utcnow(), password_hash_of(db)) is not None
        return render(request, db, "reset.html", token=t, invalid=not valid, status_code=200 if valid else 400)

    @app.post("/reset", response_class=HTMLResponse)
    def reset(request: Request, t: str = Form(""), password: str = Form(""), db: Session = Depends(get_db)):
        uid = account_links.read_reset(settings.secret_key, t, clock.utcnow(), password_hash_of(db))
        if uid is None:
            return render(request, db, "reset.html", token=t, invalid=True, status_code=400)
        if len(password) < 8:
            return render(request, db, "reset.html", token=t, error="パスワードは 8 文字以上にしてください", status_code=400)
        user = db.get(User, uid)
        user.password_hash = hash_password(password)
        user.email_verified = True  # メールのリンクを開けた = そのアドレスの持ち主
        db.commit()
        site_ok = request.session.get("site_ok")
        request.session.clear()
        request.session["uid"] = user.id
        if site_ok:
            request.session["site_ok"] = True
        flash(request, "新しいパスワードにしました。ログインしています")
        return redirect("/slots")

    @app.get("/verify")
    def verify_email(request: Request, t: str = "", db: Session = Depends(get_db)):
        email_of = lambda uid: (u.email if (u := db.get(User, uid)) else None)  # noqa: E731
        uid = account_links.read_verify(settings.secret_key, t, clock.utcnow(), email_of)
        if uid is None:
            flash(request, "確認のリンクが古いか、正しくありません。ログインして「確認のメールをもう一度送る」を押してください", "error")
            return redirect("/slots" if current_user(request, db) else "/login")
        user = db.get(User, uid)
        if not user.email_verified:
            user.email_verified = True
            db.commit()
        flash(request, "メールアドレスを確認しました。予約できます")
        if not current_user(request, db):
            return redirect("/login?next=/slots")
        return redirect("/slots" if user.meta_username else "/account")

    @app.post("/verify/resend")
    def verify_resend(request: Request, next: str = Form("/slots"), db: Session = Depends(get_db)):
        user = require_user(request, db)
        if not needs_email_check(user):
            return redirect("/slots")
        now = clock.utcnow().timestamp()
        if now - request.session.get("verify_sent_at", 0) < 60:
            flash(request, "少し前に送りました。1 分ほど待ってから、もう一度押してください", "warn")
        else:
            request.session["verify_sent_at"] = now
            send_verify_mail(user)
            flash(request, f"{user.email} に確認のメールを送りました。届かないときは迷惑メールのフォルダも見てください")
        return redirect(safe_next(next, "/slots"))

    @app.post("/logout")
    def logout(request: Request):
        site_ok = request.session.get("site_ok")
        request.session.clear()
        if site_ok:
            request.session["site_ok"] = True
        return redirect("/")

    @app.get("/account", response_class=HTMLResponse)
    def account_form(request: Request, db: Session = Depends(get_db)):
        require_user(request, db)
        return render(request, db, "account.html")

    def safe_account_next(target: str) -> str:
        """アカウント設定・予約ページの Meta ユーザー名登録から戻ってよいページ。"""
        if target == "/slots" or re.fullmatch(r"/slots/\d+/confirm(\?until=\d+)?", target):
            return target
        return ""

    @app.post("/account")
    def account_save(
        request: Request, meta_username: str = Form(""), nickname: str | None = Form(None), next: str = Form(""),
        db: Session = Depends(get_db)
    ):
        user = require_user(request, db)
        meta_username = meta_username.strip()
        back = safe_account_next(next)
        if not META_USERNAME_RE.match(meta_username):
            err = "Meta のユーザー名は英数字と . _ - で 2〜64 文字です"
            if back:
                flash(request, err, "error")
                return redirect(back)
            return render(request, db, "account.html", status_code=400, error=err)
        if nickname is not None:
            nickname = " ".join(nickname.split())
            if len(nickname) > social.NICKNAME_MAX or "@" in nickname:
                err = f"ニックネームは {social.NICKNAME_MAX} 文字までで、メールアドレスは使えません"
                if back:
                    flash(request, err, "error")
                    return redirect(back)
                return render(request, db, "account.html", status_code=400, error=err)
            user.nickname = nickname
        user.meta_username = meta_username
        db.commit()
        flash(request, "Meta ユーザー名を保存しました" if back else "保存しました")
        # 予約ページや枠の確認画面から来た人は、そのまま戻る
        return redirect(back or "/slots")

    # --- 予約 ---------------------------------------------------------------

    @app.get("/slots", response_class=HTMLResponse)
    def slots(request: Request, view: str = "", host: int = 0, db: Session = Depends(get_db)):
        now = clock.utcnow()
        user = current_user(request, db)
        items = services.available_slots(db, now, settings.hold_minutes)
        # GPU の一覧から来たときは、その PC の枠だけ
        only_host = db.get(Host, host) if host > 0 else None
        if only_host:
            items = [s for s in items if s.host_id == only_host.id]
        followed = {u.id for u in social.following_lenders(db, user)} if user else set()
        if view == "following" and not settings.simple_mode:
            items = [s for s in items if s.host.owner_id in followed]
        lenders = {}
        for s in items:
            owner = s.host.owner
            if owner and owner.id not in lenders:
                lenders[owner.id] = {"user": owner, "rating": social.lender_rating(db, owner)}
        # 未ログインなら「初回無料」を案内するため True 扱い
        trial = services.trial_eligible(db, user, now, settings.hold_minutes) if user else True
        prices = {
            s.id: max(0, services.price_now(s, now)
                      - (services.trial_discount_yen(s, settings.trial_minutes) if trial else 0))
            for s in items
        }
        # 同じ PC で続けて空いている枠は「連続可能」と、何時までつなげられるかを出す
        chain_ends = {}
        for s in items:
            chain = services.following_slots(db, s, now, settings.hold_minutes, settings.max_booking_hours)
            if chain:
                chain_ends[s.id] = chain[-1].end_at
        return render(
            request, db, "slots.html", slots=items, trial_eligible=trial, trial_prices=prices,
            lenders=lenders, followed=followed, view=view, now=now, chain_ends=chain_ends, only_host=only_host,
        )

    @app.get("/slots/{slot_id}/confirm", response_class=HTMLResponse)
    def confirm_page(slot_id: int, request: Request, until: int = 0, db: Session = Depends(get_db)):
        user = require_user(request, db)
        if needs_email_check(user):
            flash(request, "予約の前に、メールアドレスの確認をお願いします（届いたメールのリンクを開いてください）", "error")
            return redirect("/slots")
        slot = db.get(Slot, slot_id) or _404()
        now = clock.utcnow()
        if not services.is_available(db, slot, now, settings.hold_minutes):
            flash(request, "この枠はすでに埋まっています", "error")
            return redirect("/slots")
        # 続いている空き枠があれば、「何時まで」をえらべる
        following = services.following_slots(db, slot, now, settings.hold_minutes, settings.max_booking_hours)
        try:
            chain = services.chain_until(db, slot, until, now, settings.hold_minutes, settings.max_booking_hours)
        except services.BookingError:
            chain = []
        amount, discount = services.quote(db, user, slot, now, settings.hold_minutes, settings.trial_minutes,
                                          settings.free_mode, chain)
        start_at = max(slot.start_at, now)
        end_at = chain[-1].end_at if chain else slot.end_at
        return render(
            request, db, "confirm.html", slot=slot, amount=amount, discount=discount,
            providers=list(request.app.state.payments), following=following,
            until=chain[-1].id if chain else 0, start_at=start_at, end_at=end_at,
            play_minutes=int((end_at - start_at).total_seconds() // 60),
            price=services.price_now(slot, now) + sum(s.price_yen for s in chain),
            now_slot=services.is_now_slot(slot, now),
            needs_meta=not user.meta_username,
        )

    @app.post("/slots/{slot_id}/book")
    def book(slot_id: int, request: Request, provider: str = Form(""), until: int = Form(0),
             meta_username: str = Form(""), db: Session = Depends(get_db)):
        user = require_user(request, db)
        if needs_email_check(user):
            flash(request, "予約の前に、メールアドレスの確認をお願いします（届いたメールのリンクを開いてください）", "error")
            return redirect("/slots")
        slot = db.get(Slot, slot_id) or _404()
        meta_input = meta_username.strip()
        if not user.meta_username and meta_input:
            if not META_USERNAME_RE.match(meta_input):
                flash(request, "Meta のユーザー名は英数字と . _ - で 2〜64 文字です", "error")
                return redirect(f"/slots/{slot_id}/confirm" + (f"?until={until}" if until else ""))
            user.meta_username = meta_input
            db.flush()
        gateways: dict[str, PaymentGateway] = request.app.state.payments
        now = clock.utcnow()
        try:
            chain = services.chain_until(db, slot, until, now, settings.hold_minutes, settings.max_booking_hours)
        except services.BookingError as exc:
            flash(request, str(exc), "error")
            return redirect(f"/slots/{slot_id}/confirm")
        if user.meta_username and services.is_available(db, slot, now, settings.hold_minutes):
            amount, _ = services.quote(db, user, slot, now, settings.hold_minutes, settings.trial_minutes,
                                       settings.free_mode, chain)
            if amount > 0 and provider not in gateways:
                if len(gateways) != 1:
                    # 支払い方法を選んでもらう
                    return redirect(f"/slots/{slot_id}/confirm" + (f"?until={until}" if until else ""))
                provider = next(iter(gateways))
        try:
            booking = services.create_booking(
                db, user, slot, now, settings.hold_minutes, settings.trial_minutes, settings.free_mode, chain
            )
        except services.BookingError as exc:
            flash(request, str(exc), "error")
            return redirect(f"/slots/{slot_id}/confirm" if not user.meta_username else "/slots")

        if booking.amount_yen == 0:
            booking.payment_provider = "free"
            confirm_and_notify(db, booking, now)
            flash(request, "予約が確定しました" if settings.free_mode or not booking.discount_yen
                  else f"予約が確定しました（初回 {settings.trial_minutes} 分無料）")
            return redirect(f"/bookings/{booking.id}")

        description = (
            f"{settings.service_name} {clock.to_jst(slot.start_at):%m/%d %H:%M}〜"
            f"{clock.to_jst(slot.end_at):%H:%M} ({slot.host.name})"
        )
        booking.payment_provider = provider
        try:
            checkout = gateways[provider].create_checkout(booking, description)
        except Exception:  # noqa: BLE001
            log.exception("決済ページの作成に失敗: booking=%s provider=%s", booking.id, provider)
            services.cancel_booking(db, booking, request.app.state.vpn, "決済ページの作成に失敗")
            flash(request, "決済ページを作成できませんでした。時間をおいて再度お試しください", "error")
            return redirect("/slots")

        if checkout is None:
            confirm_and_notify(db, booking, now)
            flash(request, "予約が確定しました")
            return redirect(f"/bookings/{booking.id}")
        url, payment_ref = checkout
        booking.payment_ref = payment_ref
        db.commit()
        return redirect(url)

    @app.get("/bookings", response_class=HTMLResponse)
    def my_bookings(request: Request, db: Session = Depends(get_db)):
        user = require_user(request, db)
        items = db.scalars(
            select(Booking).join(Slot).where(Booking.user_id == user.id).order_by(Slot.start_at.desc())
        ).all()
        # これからの予約だけを上に出す。終わった予約はたたんでおき、支払わずに期限が切れたものは出さない
        now = clock.utcnow()
        live = (BookingStatus.PENDING_PAYMENT, BookingStatus.CONFIRMED, BookingStatus.ACTIVE)
        upcoming = [b for b in reversed(items) if b.status in live and b.slot.end_at > now]
        past = [b for b in items if b not in upcoming and b.status != BookingStatus.EXPIRED]
        return render(request, db, "bookings.html", upcoming=upcoming, past=past)

    @app.get("/bookings/{booking_id}", response_class=HTMLResponse)
    def booking_detail(booking_id: int, request: Request, paid: int = 0, db: Session = Depends(get_db)):
        user = require_user(request, db)
        booking = db.get(Booking, booking_id)
        if not booking or (booking.user_id != user.id and not is_admin(user)):
            raise HTTPException(404)
        lender = booking.slot.host.owner
        return render(
            request, db, "booking.html", booking=booking, paid=paid, now=clock.utcnow(),
            lender=lender, my_review=social.my_review(db, booking, user),
            can_review=booking.user_id == user.id and social.can_review(db, booking, user, clock.utcnow()),
            following=bool(lender and (rel := social.relation(db, user, lender)) and rel.following),
            vpn_mode=settings.vpn_mode, hold_minutes=settings.hold_minutes,
            # 写真のダウンロードは借り手本人だけ (運営にも見せない)
            screenshots_ready=booking.user_id == user.id
            and services.screenshots_available(booking, media_root, clock.utcnow()),
            discord_url=invite.thread_url(user.discord_thread or request.session.get("discord_thread", ""))
            if booking.user_id == user.id else "",
            is_borrower=booking.user_id == user.id,
            test=test_context(booking) if booking.user_id == user.id else None,
        )

    def test_context(booking: Booking) -> dict | None:
        """予約ページのテストのチェックリスト。テストの記録がないサイトでは出さない。"""
        store = app.state.tester_store
        if store is None or booking.status in (BookingStatus.PENDING_PAYMENT, BookingStatus.CANCELLED,
                                               BookingStatus.EXPIRED):
            return None
        session = store.session_for_booking(booking.id)
        now = clock.utcnow()
        if session is None and booking.slot.play_end_at <= now:
            return None  # テストをしないまま終わった予約
        return {
            **web_test.state(session),
            "can_start": web_test.can_start(booking, now),
            "start_from": booking.slot.start_at - dt.timedelta(minutes=web_test.START_EARLY_MINUTES),
            "worlds": store.worlds(),
            "perf_world": store.worlds()[0] if store.worlds() else "",
            "core_questions": web_test.core_questions(),
            "extra_questions": web_test.extra_questions(),
            "mission_labels": MISSIONS,
            "max_photos": web_test.MAX_PHOTOS,
        }

    def test_event(booking: Booking, kind: str, text: str, *, session: dict | None = None, urgent: bool = False) -> None:
        app.state.tester_store.add_web_event(kind, f"{web_test.who(booking)} {text}", clock.utcnow(),
                                             session_id=session["id"] if session else None, urgent=urgent)

    def finish_test(booking: Booking, session: dict) -> None:
        """必要なものがそろったら、テストを終える (運営に結果が届く)。"""
        latest = app.state.tester_store.session(session["id"])
        st = web_test.state(latest)
        if st["done"] or st["status"] != "survey" or not st["survey"]:
            return
        if not st["perf"] and not latest["comment"].startswith("FPS・Ping: 表示できなかった"):
            return
        app.state.tester_store.complete(session["id"], clock.utcnow(), stuck=latest["stuck"], comment=latest["comment"])
        test_event(booking, "done", "のテストが完了しました（予約ページから）", session=session)

    async def save_test_photos(request: Request, form, store: TesterStore, session: dict) -> int:
        """テストのスクリーンショット (FPS と Ping が写ったもの) を、ボットと同じ場所に保存する。"""
        saved = 0
        for upload in form.getlist("photos"):
            if isinstance(upload, str) or not upload.filename:
                continue
            suffix = web_test.PHOTO_TYPES.get((upload.content_type or "").split(";")[0])
            if suffix is None:
                flash(request, f"{upload.filename} は写真として読めませんでした（PNG・JPEG・WebP）", "error")
                continue
            if len(json.loads(store.session(session["id"])["screenshots"])) >= web_test.MAX_PHOTOS:
                flash(request, f"写真は {web_test.MAX_PHOTOS} 枚までです", "error")
                break
            data = await upload.read(web_test.MAX_PHOTO_MB * 1024 * 1024 + 1)
            if len(data) > web_test.MAX_PHOTO_MB * 1024 * 1024:
                flash(request, f"{upload.filename} が大きすぎます（{web_test.MAX_PHOTO_MB}MB まで）", "error")
                continue
            tester_shots.mkdir(parents=True, exist_ok=True)
            path = tester_shots / f"test{session['id']:03d}-web{secrets.token_hex(4)}{suffix}"
            path.write_bytes(data)
            store.add_screenshot(session["id"], str(path))
            saved += 1
        return saved

    @app.post("/bookings/{booking_id}/test/{action}")
    async def booking_test(booking_id: int, action: str, request: Request, db: Session = Depends(get_db)):
        """予約ページのテストのチェックリストのボタン。"""
        user = require_user(request, db)
        booking = db.get(Booking, booking_id)
        store = app.state.tester_store
        if not booking or booking.user_id != user.id or store is None:
            raise HTTPException(404)
        back = redirect(f"/bookings/{booking.id}#test")
        form = await request.form()
        values = {key: [v for v in form.getlist(key) if isinstance(v, str)] for key in form.keys()}
        now = clock.utcnow()
        session = store.session_for_booking(booking.id)
        status = session["status"] if session else ""

        if action == "start":
            if not web_test.can_start(booking, now):
                flash(request, f"「テストを始める」は、開始の {web_test.START_EARLY_MINUTES} 分前から押せます", "error")
                return back
            uid, tid = web_test.identity(store, user)
            session, created = store.start_session(uid, tid, now, pc=booking.slot.host.name, booking_id=booking.id)
            if created:
                test_event(booking, "start", "がテストを始めました（予約ページから）", session=session)
            return back
        if action == "help":
            what = (values.get("what") or [""])[0].strip()[:300]
            step = web_test.help_step(session if status in ("connecting", "playing", "survey") else None)
            count = store.add_help(session["id"], step, now) if session and status != "dropped" else 1
            test_event(booking, "help", f"が困っています（{step}・{count}回目）" + (f"\n「{what}」" if what else ""),
                       session=session, urgent=True)
            for admin_email in sorted(settings.admin_emails):
                send_mail(admin_email, f"テスターが困っています（予約 #{booking.id}）",
                          f"{web_test.who(booking)} が困っています（{step}）。\n\n{what or '（書かれていません）'}\n\n"
                          f"{settings.base_url}/admin")
            flash(request, "運営を呼びました。すぐに連絡します。そのまま待っていてください")
            return back
        if session is None or status == "dropped":
            flash(request, "先に「テストを始める」を押してください", "error")
            return back

        if action == "entered":
            if status == "connecting":
                seconds = store.mark_entered(session["id"], now)
                test_event(booking, "entered", f"がワールドに入りました（{web_test.format_duration(seconds)}）",
                           session=session)
        elif action == "giveup":
            if status == "connecting":
                store.finish_play(session["id"], now, connected=False)
                test_event(booking, "giveup", "がつながりませんでした。連絡してあげてください", session=session,
                           urgent=True)
        elif action == "done":
            if status == "playing":
                store.finish_play(session["id"], now, connected=True)
        elif action == "survey":
            # 最後の画面: FPS・Ping・VD の遅れ (かならず)・アンケート 8問 (かならず)・写真とほかの質問 (時間があれば)
            if status != "survey" or not session["connected"]:
                return back
            no_perf = bool(values.get("no_perf"))
            try:
                fps, ping, latency = web_test.parse_performance(values, store.worlds(), required=not no_perf)
                answers = web_test.parse_survey(values)
            except web_test.WebTestError as exc:
                flash(request, str(exc), "error")
                return back
            if fps or ping is not None or latency is not None:
                store.set_performance(session["id"], fps_by_world={**web_test.state(session)["fps"], **fps},
                                      ping_ms=ping if ping is not None else session["ping_ms"],
                                      latency_ms=latency if latency is not None else session["latency_ms"])
            await save_test_photos(request, form, store, session)
            store.set_missions(session["id"], web_test.missions_from(values))
            for key, value in answers.items():
                store.answer(session["id"], key, value)
            stuck = (values.get("stuck") or [""])[0][:1000]
            comment = (values.get("comment") or [""])[0][:1000]
            if no_perf:
                comment = ("FPS・Ping: 表示できなかった" + (f" ／ {comment}" if comment else ""))[:1000]  # 集計で見分ける
            store.save_comment(session["id"], stuck=stuck, comment=comment)
            finish_test(booking, store.session(session["id"]))
        elif action == "stuck":
            # つながらなかった人は、どこで止まったかだけ聞いて終わる
            if status == "survey" and not session["connected"]:
                stuck = (values.get("stuck") or [""])[0][:1000]
                store.complete(session["id"], now, stuck=stuck)
                test_event(booking, "done", "のテストが完了しました（つながらなかった・予約ページから）", session=session)
        else:
            raise HTTPException(404)
        return back

    @app.post("/bookings/{booking_id}/review")
    def review_booking(
        booking_id: int, request: Request, stars: int = Form(0), comment: str = Form(""),
        db: Session = Depends(get_db),
    ):
        """利用が終わった予約を評価する (借り手は貸し手を、貸し手は借り手を)。"""
        hidden_in_simple_mode()
        user = require_user(request, db)
        booking = db.get(Booking, booking_id)
        if not booking or social.review_role(booking, user) is None:
            raise HTTPException(404)
        try:
            social.add_review(db, booking, user, stars, comment, clock.utcnow())
            flash(request, "評価を送りました。ありがとうございます")
        except social.SocialError as exc:
            flash(request, str(exc), "error")
        return redirect("/lend" if social.review_role(booking, user) == "lender" else f"/bookings/{booking.id}")

    # --- お得意さん関係 (フォロー・貸し手ページ) ---------------------------------

    @app.get("/lenders/{lender_id}", response_class=HTMLResponse)
    def lender_profile(lender_id: int, request: Request, db: Session = Depends(get_db)):
        hidden_in_simple_mode()
        lender = db.get(User, lender_id) or _404()
        hosts = social.lender_hosts(db, lender)
        if not hosts:
            raise HTTPException(404)
        user = current_user(request, db)
        rel = social.relation(db, user, lender) if user else None
        now = clock.utcnow()
        slots = [s for s in services.available_slots(db, now, settings.hold_minutes) if s.host in hosts]
        return render(
            request, db, "lender.html", lender=lender, hosts=hosts, slots=slots[:12],
            rating=social.lender_rating(db, lender), reviews=social.reviews_of_lender(db, lender),
            follower_count=social.follower_count(db, lender), following=bool(rel and rel.following),
        )

    @app.post("/lenders/{lender_id}/follow")
    def follow_lender(lender_id: int, request: Request, on: int = Form(1), next: str = Form(""),
                      db: Session = Depends(get_db)):
        hidden_in_simple_mode()
        user = require_user(request, db)
        lender = db.get(User, lender_id) or _404()
        try:
            social.set_following(db, user, lender, bool(on))
            flash(request, f"{lender.display_name} さんを{'フォローしました' if on else 'フォローから外しました'}")
        except social.SocialError as exc:
            flash(request, str(exc), "error")
        return redirect(safe_next(next, f"/lenders/{lender.id}"))

    @app.get("/following", response_class=HTMLResponse)
    def following_page(request: Request, db: Session = Depends(get_db)):
        hidden_in_simple_mode()
        user = require_user(request, db)
        lenders = social.following_lenders(db, user)
        return render(
            request, db, "following.html",
            lenders=[{"user": u, "rating": social.lender_rating(db, u)} for u in lenders],
        )

    @app.get("/lend", response_class=HTMLResponse)
    def lend_page(request: Request, db: Session = Depends(get_db)):
        """貸し手のページ: フォロワー・これからの予約・終わった予約の評価。"""
        user = require_user(request, db)
        hosts = social.lender_hosts(db, user)
        if not hosts:
            return render(
                request, db, "lend.html", hosts=[], followers=[], upcoming=[], finished=[],
                vd_max_usernames=services.VD_MAX_USERNAMES, over_limit_hosts=[],
            )
        now = clock.utcnow()
        upcoming = [b for b in social.lender_bookings(db, user, (BookingStatus.CONFIRMED, BookingStatus.ACTIVE))
                    if b.slot.end_at > now]
        finished = social.lender_bookings(db, user, (BookingStatus.COMPLETED,), limit=20)
        followers = social.followers(db, user)
        people = {b.user for b in upcoming + finished} | set(followers)
        ratings = {u.id: social.borrower_rating(db, u) for u in people}
        over_limit_hosts = []
        for h in hosts:
            metas = services.upcoming_meta_usernames([b for b in upcoming if b.slot.host_id == h.id], now)
            if len(metas) > services.VD_MAX_USERNAMES:
                over_limit_hosts.append({"host": h, "count": len(metas), "usernames": metas})
        return render(
            request, db, "lend.html", hosts=hosts, followers=followers, upcoming=upcoming, finished=finished,
            ratings=ratings, rating=social.lender_rating(db, user),
            reviewable={b.id for b in finished if social.can_review(db, b, user, now)},
            vd_max_usernames=services.VD_MAX_USERNAMES, over_limit_hosts=over_limit_hosts,
        )

    @app.post("/lend/bookings/{booking_id}/vd-ready")
    def lend_mark_vd_ready(
        booking_id: int, request: Request, ready: int = Form(1), db: Session = Depends(get_db)
    ):
        """貸し手が Web の「貸し出し」ページから、Streamer に貼り終わった ✓（準備済み）を切り替える。"""
        user = require_user(request, db)
        booking = db.get(Booking, booking_id)
        if not booking or (booking.slot.host.owner_id != user.id and not is_admin(user)):
            raise HTTPException(404)
        if services.mark_vd_ready(db, booking, clock.utcnow(), ready=bool(ready)):
            flash(request, "Virtual Desktop Streamer の準備済みにしました" if ready else "準備済みを解除しました")
        else:
            flash(request, "この予約は準備済みにできません", "error")
        return redirect("/lend#upcoming")

    @app.get("/bookings/{booking_id}/screenshots")
    def booking_screenshots(booking_id: int, request: Request, db: Session = Depends(get_db)):
        user = require_user(request, db)
        booking = db.get(Booking, booking_id)
        # 運営 (管理者) であっても、借り手本人以外にはダウンロードさせない
        if not booking or booking.user_id != user.id:
            raise HTTPException(404)
        if not services.screenshots_available(booking, media_root, clock.utcnow()):
            raise HTTPException(404)
        return FileResponse(
            media_root / booking.screenshots_file,
            media_type="application/zip",
            filename=f"geaspec-{booking.id}-screenshots.zip",
        )

    @app.post("/bookings/{booking_id}/end")
    def booking_end_now(booking_id: int, request: Request, db: Session = Depends(get_db)):
        """借りた人が「いま終わる」を押した。PC のアプリが、すぐにログイン情報を消す。"""
        user = require_user(request, db)
        booking = db.get(Booking, booking_id)
        if not booking or booking.user_id != user.id:
            raise HTTPException(404)
        if services.end_now(db, booking, request.app.state.vpn, clock.utcnow()):
            flash(request, "終わりにしました。1分ほどで VRChat が閉じて、PC からログイン情報が消えます")
        else:
            flash(request, "この予約は、いま利用中ではありません", "error")
        return redirect(f"/bookings/{booking.id}")

    @app.post("/bookings/{booking_id}/launch-vrchat")
    def booking_launch_vrchat(booking_id: int, request: Request, db: Session = Depends(get_db)):
        """借りた人が、Quest をつないだあとに「VRChat を起動」を押した (PC のアプリが VR モードで起動する)。"""
        user = require_user(request, db)
        booking = db.get(Booking, booking_id)
        if not booking or booking.user_id != user.id:
            raise HTTPException(404)
        if services.request_vrchat_launch(db, booking, clock.utcnow()):
            flash(request, "PC に伝えました。10〜30 秒ほどで VRChat が VR モードで起動します")
        else:
            flash(request, "この予約は、いま利用中ではありません", "error")
        return redirect(f"/bookings/{booking.id}")

    @app.post("/api/bot/bookings/{booking_id}/end")
    def bot_end_now(booking_id: int, request: Request, db: Session = Depends(get_db)):
        """Discord のボットから「いま終わる」。サイトと同じ SECRET_KEY の署名で確かめる。"""
        sig = request.headers.get("X-Geaspec-Signature", "")
        if not settings.secret_key or not hmac.compare_digest(sig, invite.bot_signature(settings.secret_key, booking_id)):
            raise HTTPException(403)
        booking = db.get(Booking, booking_id) or _404()
        return {"ok": services.end_now(db, booking, request.app.state.vpn, clock.utcnow())}

    def borrower_may_cancel(booking: Booking) -> bool:
        """テスト環境 (または VR_ONLY) の無料の予約は、開始前なら借り手が自分で取り消せる。本番の動きは変えない。"""
        return ((settings.is_staging or settings.vr_only) and booking.amount_yen == 0
                and booking.status == BookingStatus.CONFIRMED and booking.slot.start_at > clock.utcnow())

    templates.env.globals["borrower_may_cancel"] = borrower_may_cancel

    @app.post("/bookings/{booking_id}/cancel")
    def booking_cancel(booking_id: int, request: Request, db: Session = Depends(get_db)):
        user = require_user(request, db)
        booking = db.get(Booking, booking_id)
        if not booking or booking.user_id != user.id:
            raise HTTPException(404)
        if booking.status == BookingStatus.CONFIRMED and borrower_may_cancel(booking):
            services.cancel_booking(db, booking, request.app.state.vpn, "借り手がキャンセル（開始前）")
            flash(request, "キャンセルしました。枠は空きに戻りました")
        elif booking.status != BookingStatus.PENDING_PAYMENT:
            flash(request, "支払い後のキャンセルは運営へご連絡ください", "error")
        else:
            services.cancel_booking(db, booking, request.app.state.vpn, "借り手がキャンセル")
            flash(request, "キャンセルしました")
        return redirect("/bookings")

    # --- 決済の完了通知 -----------------------------------------------------

    @app.get("/payments/paypal/return")
    def paypal_return(request: Request, booking_id: int = 0, token: str = "", db: Session = Depends(get_db)):
        gateway = request.app.state.payments.get("paypal")
        booking = db.get(Booking, booking_id)
        if not gateway or not booking or booking.payment_provider != "paypal" or booking.payment_ref != token:
            raise HTTPException(404)
        target = f"/bookings/{booking.id}"
        if booking.status in services.TAKEN_STATUSES:
            return redirect(target)  # リロードなどで 2 回目
        if booking.status not in (BookingStatus.PENDING_PAYMENT, BookingStatus.EXPIRED):
            flash(request, "この予約はキャンセルされています", "error")
            return redirect(target)
        if services.taken_by_other(booking):
            # 売上確定 (capture) 前なので、お金は動いていない
            services.cancel_booking(db, booking, request.app.state.vpn, "支払い前に枠が埋まりました（未請求）")
            flash(request, "お支払いの前に枠が埋まってしまいました。代金は請求されていません", "error")
            return redirect("/slots")
        try:
            result = gateway.capture(token)
        except Exception:  # noqa: BLE001
            log.exception("PayPal の capture に失敗: booking=%s", booking.id)
            flash(request, "お支払いを確認できませんでした。時間をおいてこのページを再読み込みしてください", "error")
            return redirect(target)
        if not result.ok or result.amount_yen != booking.amount_yen or result.booking_id not in (None, booking.id):
            log.error("PayPal の支払い内容が一致しません: booking=%s result=%s", booking.id, result)
            booking.note = (booking.note + "\n" if booking.note else "") + f"PayPal の確認に失敗: {result}"
            db.commit()
            flash(request, "お支払いを確認できませんでした。運営までご連絡ください", "error")
            return redirect(target)
        confirm_and_notify(db, booking, clock.utcnow())
        flash(request, "お支払いが完了し、予約が確定しました")
        return redirect(target)

    @app.post("/stripe/webhook")
    async def stripe_webhook(request: Request):
        gateway = request.app.state.payments.get("stripe")
        if not gateway:
            raise HTTPException(404)
        payload = await request.body()
        signature = request.headers.get("stripe-signature", "")
        try:
            result = gateway.parse_webhook(payload, signature)
        except Exception:  # noqa: BLE001 - 署名不正など
            log.warning("Stripe Webhook の検証に失敗しました")
            return JSONResponse({"ok": False}, status_code=400)
        if result.kind == "ignored" or not result.booking_id:
            return {"ok": True}
        db = request.app.state.Session()
        try:
            booking = db.get(Booking, result.booking_id)
            if not booking or booking.payment_provider != "stripe" or booking.payment_ref != result.payment_ref:
                log.warning("Webhook と一致する予約がありません: %s", result)
                return {"ok": True}
            if result.kind == "paid":
                confirm_and_notify(db, booking, clock.utcnow())
            elif result.kind == "expired":
                services.expire_booking(db, booking)
            return {"ok": True}
        finally:
            db.close()

    # --- テストの評価フォーム -------------------------------------------------

    def feedback_page(request: Request, db: Session, t: str, error: str = "", values: dict | None = None,
                      status_code: int = 200) -> HTMLResponse:
        return render(
            request, db, "feedback.html", status_code=status_code, fb=feedback, t=t, error=error,
            values=values or {}, sections=feedback.SECTIONS,
        )

    @app.get("/feedback", response_class=HTMLResponse)
    def feedback_form(request: Request, t: str = "", db: Session = Depends(get_db)):
        return feedback_page(request, db, t[:20])

    @app.post("/feedback", response_class=HTMLResponse)
    async def feedback_submit(request: Request, db: Session = Depends(get_db)):
        form = await request.form()
        values = {k: [str(v) for v in form.getlist(k)] for k in form.keys()}
        t = (values.get("t") or [""])[0][:20]
        try:
            answers = feedback.parse(values)
        except feedback.FeedbackError as exc:
            return feedback_page(request, db, t, str(exc), values, status_code=400)
        user = current_user(request, db)
        ref = int(t) if t.isdigit() else None
        db.add(Feedback(session_ref=ref, user_id=user.id if user else None,
                        answers=json.dumps(answers, ensure_ascii=False), created_at=clock.utcnow()))
        db.commit()
        return render(request, db, "feedback.html", fb=feedback, done=True, sections=feedback.SECTIONS)

    def feedback_rows(db: Session) -> list[dict]:
        rows = db.scalars(select(Feedback).order_by(Feedback.id)).all()
        return [{"created_at": clock.to_jst(f.created_at).strftime("%Y/%m/%d %H:%M"), "session_ref": f.session_ref,
                 "answers": json.loads(f.answers or "{}")} for f in rows]

    @app.get("/admin/feedback", response_class=HTMLResponse)
    def admin_feedback(request: Request, db: Session = Depends(get_db)):
        require_admin(request, db)
        rows = feedback_rows(db)
        return render(request, db, "admin/feedback.html", fb=feedback, rows=rows, summary=feedback.summarize(rows))

    @app.get("/admin/feedback.csv")
    def admin_feedback_csv(request: Request, db: Session = Depends(get_db)):
        require_admin(request, db)
        body = feedback.to_csv(feedback_rows(db)).encode("utf-8-sig")  # Excel で文字化けしないように
        return Response(body, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="geaspec-feedback.csv"'})

    # --- 管理画面 -----------------------------------------------------------

    @app.get("/admin", response_class=HTMLResponse)
    def admin_index(request: Request, db: Session = Depends(get_db)):
        require_admin(request, db)
        now = clock.utcnow()
        hosts = db.scalars(select(Host).order_by(Host.id)).all()
        upcoming = db.scalars(select(Slot).where(Slot.end_at > now).order_by(Slot.start_at)).all()
        bookings = db.scalars(select(Booking).order_by(Booking.id.desc()).limit(50)).all()
        unverified = db.scalars(select(User).where(User.email_verified.is_(False)).order_by(User.id.desc()).limit(20)).all()
        return render(
            request, db, "admin/index.html", hosts=hosts, slots=upcoming, bookings=bookings, now=now,
            hold_minutes=settings.hold_minutes, unverified=unverified,
            admin_reset_hours=account_links.ADMIN_RESET_HOURS,
            reset_link=request.session.pop("admin_reset_link", ""), reset_for=request.session.pop("admin_reset_for", ""),
        )

    @app.post("/admin/users")
    def admin_user_tools(request: Request, email: str = Form(""), action: str = Form(""), db: Session = Depends(get_db)):
        require_admin(request, db)
        user = db.scalar(select(User).where(User.email == email.strip().lower()))
        if user is None:
            flash(request, f"{email} は登録されていません", "error")
        elif action == "reset":
            token = account_links.reset_token(settings.secret_key, user.id, user.password_hash, clock.utcnow(),
                                              hours=account_links.ADMIN_RESET_HOURS)
            request.session["admin_reset_link"] = f"{settings.base_url}/reset?t={token}"
            request.session["admin_reset_for"] = user.email
        elif action == "verify":
            user.email_verified = True
            db.commit()
            flash(request, f"{user.email} をメール確認済みにしました。予約できます")
        return redirect("/admin#accounts")

    @app.post("/admin/hosts", response_class=HTMLResponse)
    def admin_create_host(
        request: Request,
        name: str = Form(...),
        vpn_address: str = Form(""),
        vpn_borrower_tag: str = Form(""),
        db: Session = Depends(get_db),
    ):
        require_admin(request, db)
        token = new_agent_token()
        host = Host(
            name=name.strip(), token_hash=hash_token(token),
            vpn_address=vpn_address.strip(), vpn_borrower_tag=vpn_borrower_tag.strip(),
        )
        db.add(host)
        db.commit()
        return render_token(request, db, host, token)

    @app.post("/admin/hosts/{host_id}/token", response_class=HTMLResponse)
    def admin_rotate_token(host_id: int, request: Request, db: Session = Depends(get_db)):
        require_admin(request, db)
        host = db.get(Host, host_id) or _404()
        token = new_agent_token()
        host.token_hash = hash_token(token)
        db.commit()
        return render_token(request, db, host, token)

    def render_token(request: Request, db: Session, host: Host, token: str) -> HTMLResponse:
        return render(
            request, db, "admin/host_token.html", host=host, token=token,
            code=connection_code(settings.base_url, token),
            local_only="localhost" in settings.base_url or "127.0.0.1" in settings.base_url,
        )

    @app.post("/admin/hosts/{host_id}/approve")
    def admin_approve_host(
        host_id: int,
        request: Request,
        vpn_address: str = Form(""),
        vpn_borrower_tag: str = Form(""),
        db: Session = Depends(get_db),
    ):
        require_admin(request, db)
        host = db.get(Host, host_id) or _404()
        host.pending, host.active = False, True
        host.vpn_address, host.vpn_borrower_tag = vpn_address.strip(), vpn_borrower_tag.strip()
        db.commit()
        if host.owner:
            send_mail(
                host.owner.email,
                "PC の確認が終わりました",
                f"「{host.name}」を貸し出せるようになりました。\nアプリのカレンダーで、貸し出す時間を選んで「保存」を押してください。",
            )
        flash(request, f"「{host.name}」を承認しました。貸し出せるようになりました")
        return redirect("/admin")

    @app.post("/admin/hosts/{host_id}/vpn")
    def admin_host_vpn(
        host_id: int,
        request: Request,
        vpn_address: str = Form(""),
        vpn_borrower_tag: str = Form(""),
        db: Session = Depends(get_db),
    ):
        """承認済みの PC の接続先 (Tailscale の IP など) をあとから変える。空にすると直接接続の案内に戻る。"""
        require_admin(request, db)
        host = db.get(Host, host_id) or _404()
        host.vpn_address, host.vpn_borrower_tag = vpn_address.strip()[:255], vpn_borrower_tag.strip()[:255]
        db.commit()
        flash(request, f"「{host.name}」の接続先を{'「' + host.vpn_address + '」にしました' if host.vpn_address else '空にしました（直接接続）'}")
        return redirect("/admin")

    @app.post("/admin/test-mail")
    def admin_test_mail(request: Request, db: Session = Depends(get_db)):
        user = require_admin(request, db)
        if not app.state.mailer.enabled:
            flash(request, "メールの設定がまだです。サイトを起動する黒い画面で Gmail を設定してください", "warn")
            return redirect("/admin")
        send_mail(user.email, "テストメール", "このメールが届いていれば、お知らせメールの設定はできています。")
        flash(request, f"{user.email} にテストメールを送りました。届かないときは迷惑メールも見てください")
        return redirect("/admin")

    @app.post("/admin/hosts/{host_id}/toggle")
    def admin_toggle_host(host_id: int, request: Request, db: Session = Depends(get_db)):
        require_admin(request, db)
        host = db.get(Host, host_id) or _404()
        host.active = not host.active
        db.commit()
        return redirect("/admin")

    @app.post("/admin/slots")
    def admin_create_slot(
        request: Request,
        host_id: int = Form(...),
        date: str = Form(...),
        start_time: str = Form(...),
        minutes: int = Form(...),
        price_yen: int = Form(...),
        repeat_days: int = Form(1),
        db: Session = Depends(get_db),
    ):
        require_admin(request, db)
        host = db.get(Host, host_id) or _404()
        try:
            start_jst = dt.datetime.strptime(f"{date} {start_time}", "%Y-%m-%d %H:%M")
        except ValueError:
            flash(request, "日付と時刻の形式が正しくありません", "error")
            return redirect("/admin")
        created = 0
        for day in range(max(1, min(repeat_days, 31))):
            start = clock.jst_to_utc(start_jst + dt.timedelta(days=day))
            try:
                services.create_slot(db, host, start, start + dt.timedelta(minutes=minutes), price_yen)
                created += 1
            except services.BookingError as exc:
                db.rollback()
                flash(request, f"{clock.to_jst(start):%m/%d}: {exc}", "error")
        if created:
            flash(request, f"{created} 件の枠を作成しました")
        return redirect("/admin")

    @app.post("/admin/slots/{slot_id}/delete")
    def admin_delete_slot(slot_id: int, request: Request, db: Session = Depends(get_db)):
        require_admin(request, db)
        slot = db.get(Slot, slot_id) or _404()
        if slot.bookings:
            flash(request, "予約履歴のある枠は削除できません", "error")
        else:
            db.delete(slot)
            db.commit()
            flash(request, "枠を削除しました")
        return redirect("/admin")

    @app.get("/admin/hosts/{host_id}/schedule", response_class=HTMLResponse)
    def admin_schedule(host_id: int, request: Request, week: str = "", db: Session = Depends(get_db)):
        require_admin(request, db)
        host = db.get(Host, host_id) or _404()
        now = clock.utcnow()
        today = clock.to_jst(now).date()
        try:
            first = dt.date.fromisoformat(week) if week else today
        except ValueError:
            first = today
        start_jst = dt.datetime.combine(first, dt.time())
        start = clock.jst_to_utc(start_jst)
        end = start + dt.timedelta(days=7)
        cells: dict[dt.datetime, dict] = {}
        for item in services.host_schedule(db, host, start, end, now, settings.hold_minutes):
            s_jst = clock.to_jst(services.parse_iso_utc(item["start"])).replace(tzinfo=None)
            e_jst = clock.to_jst(services.parse_iso_utc(item["end"])).replace(tzinfo=None)
            t = s_jst.replace(minute=0, second=0, microsecond=0)
            while t < e_jst:
                cells[t] = item
                t += dt.timedelta(hours=1)
        now_jst = clock.to_jst(now).replace(tzinfo=None)
        days = [start_jst + dt.timedelta(days=d) for d in range(7)]
        return render(
            request, db, "admin/schedule.html", host=host, days=days, cells=cells, now_jst=now_jst,
            week=first, prev_week=first - dt.timedelta(days=7), next_week=first + dt.timedelta(days=7),
            today=today, price_yen=services.suggested_price(db, host), timedelta=dt.timedelta,
        )

    @app.post("/admin/hosts/{host_id}/schedule")
    def admin_schedule_save(
        host_id: int,
        request: Request,
        week: str = Form(...),
        price_yen: int = Form(...),
        starts: list[str] = Form([]),
        db: Session = Depends(get_db),
    ):
        require_admin(request, db)
        host = db.get(Host, host_id) or _404()
        try:
            first = dt.date.fromisoformat(week)
            chosen = {clock.jst_to_utc(dt.datetime.fromisoformat(v)) for v in starts}
        except ValueError:
            flash(request, "日時の形式が正しくありません", "error")
            return redirect(f"/admin/hosts/{host_id}/schedule")
        start = clock.jst_to_utc(dt.datetime.combine(first, dt.time()))
        try:
            result = services.set_hourly_slots(
                db, host, start, start + dt.timedelta(days=7), chosen, price_yen, clock.utcnow(), settings.hold_minutes
            )
        except services.BookingError as exc:
            db.rollback()
            flash(request, str(exc), "error")
        else:
            flash(request, f"保存しました（追加 {result['added']} 件・取り消し {result['removed']} 件）")
            for message in result["errors"]:
                flash(request, message, "error")
        return redirect(f"/admin/hosts/{host_id}/schedule?week={first.isoformat()}")

    @app.get("/admin/bookings/{booking_id}", response_class=HTMLResponse)
    def admin_booking(booking_id: int, request: Request, db: Session = Depends(get_db)):
        require_admin(request, db)
        booking = db.get(Booking, booking_id) or _404()
        report = json.loads(booking.report_json) if booking.report_json else None
        return render(request, db, "admin/booking.html", booking=booking, report=report)

    @app.post("/admin/bookings/{booking_id}/cancel")
    def admin_cancel_booking(booking_id: int, request: Request, db: Session = Depends(get_db)):
        require_admin(request, db)
        booking = db.get(Booking, booking_id) or _404()
        services.cancel_booking(db, booking, request.app.state.vpn, "運営がキャンセル")
        flash(request, "キャンセルしました。利用中の場合は Agent が次の確認時に終了処理を行います")
        return redirect(f"/admin/bookings/{booking_id}")

    # --- Agent API ----------------------------------------------------------

    def agent_host(request: Request, db: Session = Depends(get_db)) -> tuple[Host, Session]:
        auth = request.headers.get("authorization", "")
        token = auth.removeprefix("Bearer ").strip() if auth.startswith("Bearer ") else ""
        host = db.scalar(select(Host).where(Host.token_hash == hash_token(token))) if token else None
        if not host:
            raise HTTPException(401, "invalid token")
        return host, db

    def agent_booking(booking_id: int, ctx: tuple[Host, Session]) -> Booking:
        host, db = ctx
        booking = db.get(Booking, booking_id)
        if not booking or booking.slot.host_id != host.id:
            raise HTTPException(404)
        return booking

    # --- Geaspec AI の試作: 貸す人の PC の AI にチャットで聞く ------------------
    # Geaspec のサイトが入り口。会話はサイト (クラウド) に保存し、貸す人の PC は計算だけして何も残さない。
    AI_JOB_TIMEOUT = dt.timedelta(minutes=5)
    AI_HOST_FRESH = dt.timedelta(seconds=15)  # PC は3秒ごとに問い合わせる。止まったらすぐ台数から外す
    AI_HISTORY = 20  # 貸す人の PC に渡す、直近のやりとりの数
    AI_HISTORY_CHARS = 12000  # 渡す文字数の上限 (長すぎると PC の AI が遅くなり、覚えきれない)
    app.state.ai_hosts = {}  # host_id -> (最後に問い合わせてきた時刻, モデル名)

    def ai_hosts_online(db: Session) -> list[str]:
        """答えられる PC (最近問い合わせてきた PC と、いま答えを考えている PC)。"""
        now = clock.utcnow()
        busy = set(db.scalars(select(AIJob.host_id).where(AIJob.status == "running",
                                                         AIJob.started_at > now - AI_JOB_TIMEOUT)).all())
        return [m for hid, (t, m) in app.state.ai_hosts.items() if now - t < AI_HOST_FRESH or hid in busy]

    def fail_ai_job(db: Session, job: AIJob, message: str) -> None:
        """答えられなかった質問は会話から外す (送り直したときに、答えのない質問が AI に重ねて渡らないように)。"""
        job.status, job.answer, job.messages_json = "error", message, "[]"
        if job.conversation_id:
            last = db.scalar(select(AIMessage).where(AIMessage.conversation_id == job.conversation_id)
                             .order_by(AIMessage.id.desc()))
            if last and last.role == "user":
                db.delete(last)
        db.commit()

    def own_conversation(db: Session, user: User, cid: int | None) -> AIConversation | None:
        conv = db.get(AIConversation, cid) if cid else None
        return conv if conv and conv.user_id == user.id else None

    @app.get("/ai/chat", response_class=HTMLResponse)
    def ai_chat_page(request: Request, c: int = 0, db: Session = Depends(get_db)):
        hidden_when_vr_only()
        user = require_user(request, db)
        convs = db.scalars(select(AIConversation).where(AIConversation.user_id == user.id)
                           .order_by(AIConversation.updated_at.desc()).limit(50)).all()
        conv = own_conversation(db, user, c)
        msgs = db.scalars(select(AIMessage).where(AIMessage.conversation_id == conv.id)
                          .order_by(AIMessage.id)).all() if conv else []
        pending = db.scalar(select(AIJob).where(AIJob.conversation_id == conv.id,
                                                AIJob.status.in_(("queued", "running")))) if conv else None
        return render(request, db, "ai_chat.html", online=ai_hosts_online(db), convs=convs, conv=conv,
                      msgs=msgs, pending_id=pending.id if pending else 0)

    @app.post("/ai/chat")
    async def ai_chat_send(request: Request, db: Session = Depends(get_db)):
        hidden_when_vr_only()
        user = require_user(request, db)
        if not request.headers.get("content-type", "").startswith("application/json"):
            raise HTTPException(415)  # よそのサイトのフォームから送らせない
        try:
            body = await request.json()
        except ValueError:
            body = {}
        text = str(body.get("content", "")).strip()[:8000]
        if not text:
            return JSONResponse({"error": "メッセージを入れてください"}, status_code=400)
        busy = db.scalar(select(AIJob).where(AIJob.user_id == user.id, AIJob.status.in_(("queued", "running"))))
        if busy:
            return JSONResponse({"error": "前の質問の答えを待っています"}, status_code=429)
        conv = own_conversation(db, user, int(body.get("conversation_id") or 0))
        now = clock.utcnow()
        if conv is None:
            conv = AIConversation(user_id=user.id, title=text.splitlines()[0][:40], created_at=now)
            db.add(conv)
            db.flush()
        conv.updated_at = now
        db.add(AIMessage(conversation_id=conv.id, role="user", content=text, created_at=now))
        db.flush()
        recent = db.scalars(select(AIMessage).where(AIMessage.conversation_id == conv.id)
                            .order_by(AIMessage.id.desc()).limit(AI_HISTORY)).all()[::-1]
        history: list[dict] = []
        total = 0
        for m in reversed(recent):  # 新しい方から、上限に収まるぶんだけ (今回の質問は必ず入れる)
            if history and total + len(m.content) > AI_HISTORY_CHARS:
                break
            history.insert(0, {"role": m.role, "content": m.content})
            total += len(m.content)
        job = AIJob(user_id=user.id, conversation_id=conv.id,
                    messages_json=json.dumps(history, ensure_ascii=False))
        db.add(job)
        db.commit()
        return {"id": job.id, "conversation_id": conv.id, "online": len(ai_hosts_online(db))}

    @app.post("/ai/chat/{cid}/delete")
    def ai_chat_delete(cid: int, request: Request, db: Session = Depends(get_db)):
        hidden_when_vr_only()
        user = require_user(request, db)
        conv = own_conversation(db, user, cid)
        if conv:
            for m in db.scalars(select(AIMessage).where(AIMessage.conversation_id == cid)).all():
                db.delete(m)
            for j in db.scalars(select(AIJob).where(AIJob.conversation_id == cid)).all():
                if j.status in ("queued", "running"):
                    # 考えている途中の質問は取り消すだけにする (PC が答えを返しても捨てる)
                    j.status, j.answer, j.messages_json, j.conversation_id = "error", "会話を消しました。", "[]", None
                else:
                    db.delete(j)
            db.delete(conv)
            db.commit()
        return redirect("/ai/chat")

    @app.get("/ai/chat/jobs/{job_id}")
    def ai_chat_job(job_id: int, request: Request, db: Session = Depends(get_db)):
        hidden_when_vr_only()
        user = require_user(request, db)
        job = db.get(AIJob, job_id)
        if not job or job.user_id != user.id:
            raise HTTPException(404)
        now = clock.utcnow()
        if job.status == "running" and job.started_at and now - job.started_at > AI_JOB_TIMEOUT:
            fail_ai_job(db, job, "貸す人の PC から答えが返ってきませんでした。もう一度送ってください。")
        elif job.status == "queued" and now - job.created_at > AI_JOB_TIMEOUT:
            fail_ai_job(db, job, "いま答えられる PC がありません。少し待ってから送ってください。")
        return {"status": job.status, "answer": job.answer, "model": job.model, "online": len(ai_hosts_online(db))}

    @app.get("/api/agent/ai/next")
    def agent_ai_next(request: Request, model: str = "", ctx: tuple[Host, Session] = Depends(agent_host)):
        host, db = ctx
        now = clock.utcnow()
        if not host.active:  # 承認待ち・運営が止めている PC は、答えられる台数に数えない
            app.state.ai_hosts.pop(host.id, None)
            return {"job": None}
        app.state.ai_hosts[host.id] = (now, model[:100])
        # 2台が同時に問い合わせても、1つの質問を受け取るのは1台だけ (「まだ待っている」ときだけ書き換える)
        for _ in range(3):
            job = db.scalar(select(AIJob).where(AIJob.status == "queued",
                                                AIJob.created_at > now - AI_JOB_TIMEOUT).order_by(AIJob.id))
            if not job:
                return {"job": None}
            claimed = db.execute(update(AIJob).where(AIJob.id == job.id, AIJob.status == "queued").values(
                status="running", host_id=host.id, started_at=now, model=model[:100])).rowcount
            db.commit()
            if claimed:
                db.refresh(job)
                return {"job": {"id": job.id, "messages": json.loads(job.messages_json)}}
        return {"job": None}

    @app.post("/api/agent/ai/{job_id}/result")
    async def agent_ai_result(job_id: int, request: Request, ctx: tuple[Host, Session] = Depends(agent_host)):
        host, db = ctx
        job = db.get(AIJob, job_id)
        if not job or job.host_id != host.id:
            raise HTTPException(404)
        if job.status != "running":  # 途中で取り消された・時間切れになった質問。答えは捨てる
            return {"ok": True, "discarded": True}
        body = await request.json()
        if body.get("error"):
            fail_ai_job(db, job, "貸す人の PC の AI でエラーが起きました。もう一度送ってください。")
            return {"ok": True}
        else:
            job.status, job.answer = "done", str(body.get("answer", ""))[:20000]
            if job.conversation_id:
                db.add(AIMessage(conversation_id=job.conversation_id, role="assistant", content=job.answer,
                                 model=job.model))
        # 答えを返したら、貸す人の PC に渡した会話の写しは消す (会話そのものは会話の記録に残る)
        job.messages_json = "[]"
        db.commit()
        return {"ok": True}

    @app.get("/api/agent/poll")
    def agent_poll(request: Request, ctx: tuple[Host, Session] = Depends(agent_host)):
        host, db = ctx
        if not host.active:
            host.last_seen_at = clock.utcnow()
            db.commit()
            # 承認待ち・運営が止めている PC。アプリに理由を出す
            return {"action": "none", "next": None, "host_state": "pending" if host.pending else "paused"}
        services.purge_expired_screenshots(db, media_root, clock.utcnow())
        return services.agent_poll(
            db, host, clock.utcnow(), settings.agent_start_lead_seconds, request.app.state.vpn
        )

    @app.post("/api/agent/login")
    async def agent_login(request: Request, db: Session = Depends(get_db)):
        """貸し手がアプリにメールアドレスとパスワードを入れて、この PC を登録する。

        新しい PC は運営が承認するまで貸し出さない (運営自身の PC はすぐ使える)。
        同じ PC でログインし直したときは、同じ PC のまま合言葉 (トークン) だけ作り直す。
        """
        try:
            body = await request.json()
            email = str(body["email"]).strip().lower()
            password = str(body["password"])
            pc_name = str(body.get("pc_name") or "").strip()[:100]
            machine_id = str(body.get("machine_id") or "")
        except (KeyError, TypeError, ValueError):
            raise HTTPException(400, "invalid request")
        user = db.scalar(select(User).where(User.email == email))
        if not user or not verify_password(password, user.password_hash):
            return JSONResponse({"error": "メールアドレスかパスワードが違います"}, status_code=400)
        if not MACHINE_ID_RE.match(machine_id):
            machine_id = ""
        host = None
        if machine_id:
            host = db.scalar(select(Host).where(Host.owner_id == user.id, Host.machine_id == machine_id))
        token = new_agent_token()
        if host:
            host.token_hash = hash_token(token)
        else:
            admin = is_admin(user)
            host = Host(
                name=pc_name or f"{user.email} の PC", token_hash=hash_token(token), owner_id=user.id,
                machine_id=machine_id, pending=not admin, active=admin,
            )
            db.add(host)
            if host.pending:
                if app.state.tester_store is not None:  # Discord の運営チャンネルにも知らせる (ボットが伝える)
                    from . import booking_notice

                    thread = booking_notice.thread_id(user.discord_thread or "")
                    app.state.tester_store.add_web_event(
                        "lender_pc", f"貸し手の PC「{host.name}」が登録されました（Meta: {user.meta_username or '未設定'}）"
                        + (f" <#{thread}>" if thread else "")
                        + f"\n管理画面で「承認する」を押すと貸し出せるようになります: {settings.base_url}/admin",
                        clock.utcnow(), urgent=True)
                for admin_email in sorted(settings.admin_emails):
                    send_mail(
                        admin_email,
                        "新しい PC が確認待ちです",
                        f"{user.email} さんが PC「{host.name}」を登録しました。\n"
                        f"管理画面で「承認する」を押すと貸し出せるようになります。\n{settings.base_url}/admin",
                    )
        db.commit()
        return {"token": token, "host": host.name, "pending": host.pending}

    @app.post("/api/agent/specs")
    async def agent_specs(request: Request, ctx: tuple[Host, Session] = Depends(agent_host)):
        """貸し手のアプリが調べた PC の性能を受け取る。借りる人が空き枠の一覧で見られる。"""
        host, db = ctx
        try:
            body = await request.json()
        except ValueError:
            raise HTTPException(400, "invalid request")
        if not isinstance(body, dict):
            raise HTTPException(400, "invalid request")
        specs: dict = {}
        for key in ("gpu", "cpu"):
            if isinstance(body.get(key), str) and body[key].strip():
                specs[key] = " ".join(body[key].split())[:100]
        for key in ("vram_gb", "ram_gb"):
            if isinstance(body.get(key), int) and 0 < body[key] <= 4096:
                specs[key] = body[key]
        host.specs = json.dumps(specs, ensure_ascii=False)
        db.commit()
        return {"ok": True}

    @app.get("/api/agent/hello")
    def agent_hello(ctx: tuple[Host, Session] = Depends(agent_host)):
        """接続テスト。Agent の初期設定で、どの PC として登録されたかを表示する。"""
        host, _ = ctx
        return {"host": host.name, "service": settings.service_name}

    def schedule_range(start: str, days: int) -> tuple[dt.datetime, dt.datetime]:
        try:
            begin = services.parse_iso_utc(start)
        except ValueError:
            raise HTTPException(400, "start must be ISO 8601")
        if not 1 <= days <= services.SCHEDULE_MAX_DAYS:
            raise HTTPException(400, f"days must be 1..{services.SCHEDULE_MAX_DAYS}")
        return begin, begin + dt.timedelta(days=days)

    def schedule_response(host: Host, db: Session, begin: dt.datetime, end: dt.datetime) -> dict:
        now = clock.utcnow()
        return {
            "host": host.name,
            "now": services.iso_utc(now),
            "price_yen": services.suggested_price(db, host),
            "trial_minutes": settings.trial_minutes,
            "slots": services.host_schedule(db, host, begin, end, now, settings.hold_minutes),
        }

    @app.get("/api/agent/schedule")
    def agent_schedule(start: str, days: int = 7, ctx: tuple[Host, Session] = Depends(agent_host)):
        host, db = ctx
        begin, end = schedule_range(start, days)
        return schedule_response(host, db, begin, end)

    @app.put("/api/agent/schedule")
    async def agent_schedule_save(request: Request, ctx: tuple[Host, Session] = Depends(agent_host)):
        """貸し手が Agent のカレンダーで選んだ受付時間を保存する。"""
        host, db = ctx
        return await save_schedule(request, host, db)

    def owned_host(request: Request, db: Session, host_id: int) -> Host:
        """サイトにログインしている貸し手の PC (運営はどの PC でも)。"""
        user = require_user(request, db)
        host = db.get(Host, host_id)
        if not host or (host.owner_id != user.id and not is_admin(user)):
            raise HTTPException(404)
        return host

    @app.get("/lend/hosts/{host_id}/schedule")
    def lend_schedule(host_id: int, start: str, request: Request, days: int = 7, db: Session = Depends(get_db)):
        """貸し出しページのカレンダー (アプリのカレンダーと同じ中身)。"""
        host = owned_host(request, db, host_id)
        begin, end = schedule_range(start, days)
        return schedule_response(host, db, begin, end)

    @app.put("/lend/hosts/{host_id}/schedule")
    async def lend_schedule_save(host_id: int, request: Request, db: Session = Depends(get_db)):
        """貸し出しページのカレンダーで選んだ受付時間を保存する (アプリのカレンダーと同じ決まり)。"""
        host = owned_host(request, db, host_id)
        return await save_schedule(request, host, db)

    async def save_schedule(request: Request, host: Host, db: Session):
        try:
            body = await request.json()
            begin, end = schedule_range(str(body["start"]), int(body.get("days", 7)))
            price = int(body["price_yen"])
            raw_starts = body.get("starts", [])
            if not isinstance(raw_starts, list) or len(raw_starts) > 24 * services.SCHEDULE_MAX_DAYS:
                raise ValueError
            chosen = {services.parse_iso_utc(str(v)) for v in raw_starts}
        except (KeyError, TypeError, ValueError):
            raise HTTPException(400, "invalid schedule")
        try:
            result = services.set_hourly_slots(
                db, host, begin, end, chosen, price, clock.utcnow(), settings.hold_minutes
            )
        except services.BookingError as exc:
            db.rollback()
            return JSONResponse({"error": str(exc)}, status_code=400)
        if result["added"]:
            notify_followers(db, host)
        return {**result, **schedule_response(host, db, begin, end)}

    def notify_followers(db: Session, host: Host) -> None:
        """フォローしている貸し手が新しい時間を公開したら知らせる (同じ PC について 6 時間に 1 回まで)。"""
        now = clock.utcnow()
        if host.followers_notified_at and now - host.followers_notified_at < dt.timedelta(hours=6):
            return
        people = social.followers_to_notify(db, host)
        if not people:
            return
        host.followers_notified_at = now
        db.commit()
        lender = host.owner
        for person in people:
            send_mail(
                person.email,
                f"{lender.display_name} さんが新しい時間を公開しました",
                f"フォローしている {lender.display_name} さんの PC「{host.name}」に、新しく予約できる時間ができました。\n"
                f"{settings.base_url}/lenders/{lender.id}",
            )

    @contextlib.asynccontextmanager
    async def booking_screenshot_guard(booking_id: int):
        """同一予約へのスクリーンショット更新・完了処理をプロセス内外で直列化する。"""
        file_lock = services.ScreenshotFileLock(media_root, booking_id)
        try:
            await asyncio.to_thread(file_lock.acquire)
        except BaseException:
            file_lock.release()
            raise
        try:
            yield
        finally:
            # await を使うとタスクキャンセル時に解放が飛びうるため同期解放する
            file_lock.release()

    @app.post("/api/agent/bookings/{booking_id}/screenshots")
    async def agent_screenshots(
        booking_id: int,
        request: Request,
        append: bool = False,
        ctx: tuple[Host, Session] = Depends(agent_host),
    ):
        """セッション中に撮った写真 (zip) を受け取り、借り手だけがダウンロードできるよう保管する。

        append=1 のときは既存の zip に追加する (上限を超える分を分割して送るため)。
        利用開始済み (または開始時刻後の CONFIRMED) かつ /finished 前・自動公開前の予約だけ受け付ける。
        """
        booking = agent_booking(booking_id, ctx)
        if not services.booking_accepts_screenshots(booking, clock.utcnow()):
            raise HTTPException(409, "booking is not accepting screenshots")
        db = ctx[1]
        limit = settings.screenshot_max_mb * 1024 * 1024
        incoming_name = f"screenshots/booking-{booking.id}-{secrets.token_hex(8)}.zip"
        incoming_path = media_root / incoming_name
        merged_path: Path | None = None
        committed = False
        size = 0
        try:
            with incoming_path.open("wb") as f:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > limit:
                        raise HTTPException(413, "too large")
                    f.write(chunk)
            entries = await asyncio.to_thread(services.validate_screenshot_zip, incoming_path)
            async with booking_screenshot_guard(booking_id):
                # 他ワーカーのコミットを確実に読むためトランザクションを切り直してから再取得する
                db.rollback()
                booking = db.get(Booking, booking_id)
                now = clock.utcnow()
                if not services.booking_accepts_screenshots(booking, now):
                    raise HTTPException(409, "booking is not accepting screenshots")
                old_file = booking.screenshots_file
                old_path = (media_root / old_file) if old_file else None
                if append and old_path and old_path.is_file():
                    merged_name = f"screenshots/booking-{booking.id}-{secrets.token_hex(8)}.zip"
                    merged_path = media_root / merged_name
                    _, final_count, created_new = await asyncio.to_thread(
                        services.merge_screenshot_zips,
                        old_path,
                        incoming_path,
                        merged_path,
                        limit,
                        entries,
                    )
                    final_name = merged_name if created_new else old_file
                    incoming_path.unlink(missing_ok=True)
                else:
                    final_name = incoming_name
                    final_count = len({info.filename for info in entries})
                booking.screenshots_file = final_name
                booking.screenshots_count = final_count
                booking.screenshots_updated_at = now
                booking.screenshots_expires_at = now + dt.timedelta(days=settings.screenshot_days)
                db.commit()
                committed = True
                if old_file and old_file != final_name:
                    try:
                        (media_root / old_file).unlink(missing_ok=True)
                    except OSError:
                        log.warning("古いスクリーンショット zip を削除できませんでした: %s", old_file)
                return {"ok": True, "count": final_count, "append_supported": True}
        except services.ScreenshotUploadError as exc:
            if not committed:
                incoming_path.unlink(missing_ok=True)
                if merged_path is not None:
                    merged_path.unlink(missing_ok=True)
            raise HTTPException(exc.status_code, exc.detail) from exc
        except BaseException:
            if not committed:
                incoming_path.unlink(missing_ok=True)
                if merged_path is not None:
                    merged_path.unlink(missing_ok=True)
            raise

    @app.get("/api/agent/bookings/{booking_id}")
    def agent_booking_status(booking_id: int, ctx: tuple[Host, Session] = Depends(agent_host)):
        booking = agent_booking(booking_id, ctx)
        return {
            "booking_id": booking.id,
            "status": booking.status,
            # 借り手が予約ページで「VRChat を起動」を押した時刻。変わったら PC のアプリが VR モードで起動する
            "launch_request": booking.launch_requested_at.isoformat() if booking.launch_requested_at else "",
            "borrower_meta_username": booking.borrower_meta_username,
            "vd_ready": booking.vd_ready,
        }

    @app.post("/api/agent/bookings/{booking_id}/vd-ready")
    async def agent_vd_ready(
        booking_id: int, request: Request, ctx: tuple[Host, Session] = Depends(agent_host)
    ):
        """貸し手が Virtual Desktop Streamer に借り手の Meta ユーザー名を貼り終わった (準備済み) を受け取る。"""
        booking = agent_booking(booking_id, ctx)
        ready = True
        raw = await request.body()
        if raw:
            try:
                body = json.loads(raw)
            except ValueError:
                raise HTTPException(400, "invalid JSON")
            if not isinstance(body, dict):
                raise HTTPException(400, "body must be a JSON object")
            if "ready" in body:
                ready = bool(body["ready"])
        if not services.mark_vd_ready(ctx[1], booking, clock.utcnow(), ready=ready):
            return JSONResponse(
                {
                    "ok": False,
                    "error": "この予約は準備済みにできません",
                    "status": booking.status,
                    "vd_ready": booking.vd_ready,
                },
                status_code=400,
            )
        return {
            "ok": True,
            "booking_id": booking.id,
            "status": booking.status,
            "vd_ready": booking.vd_ready,
            "vd_ready_at": services.iso_utc(booking.vd_ready_at) if booking.vd_ready_at else None,
        }

    @app.post("/api/agent/bookings/{booking_id}/started")
    def agent_started(booking_id: int, ctx: tuple[Host, Session] = Depends(agent_host)):
        booking = agent_booking(booking_id, ctx)
        services.mark_started(ctx[1], booking, clock.utcnow())
        return {"ok": True, "status": booking.status}

    @app.post("/api/agent/bookings/{booking_id}/problem")
    async def agent_problem(
        booking_id: int, request: Request, ctx: tuple[Host, Session] = Depends(agent_host)
    ):
        """VRChat を起動できなかったなど、利用中の起動の問題を受け取る (空文字は「直った」)。"""
        booking = agent_booking(booking_id, ctx)
        try:
            body = await request.json()
            message = body.get("message", "") if isinstance(body, dict) else None
            if not isinstance(message, str):
                raise ValueError
        except ValueError:
            raise HTTPException(400, "message must be a string")
        services.set_launch_problem(ctx[1], booking, message)
        return {"ok": True}

    @app.post("/api/agent/bookings/{booking_id}/finished")
    async def agent_finished(
        booking_id: int, request: Request, ctx: tuple[Host, Session] = Depends(agent_host)
    ):
        booking = agent_booking(booking_id, ctx)
        try:
            report = await request.json()
            if not isinstance(report, dict):
                raise ValueError
        except ValueError:
            raise HTTPException(400, "report must be a JSON object")
        db = ctx[1]
        try:
            async with booking_screenshot_guard(booking_id):
                db.rollback()
                booking = db.get(Booking, booking_id)
                if not booking:
                    raise HTTPException(404)
                was = booking.status
                services.mark_finished(db, booking, report, request.app.state.vpn, clock.utcnow())
        except services.ScreenshotUploadError as exc:
            raise HTTPException(exc.status_code, exc.detail) from exc
        if was == BookingStatus.ACTIVE and booking.status == BookingStatus.COMPLETED:
            send_mail(
                booking.user.email,
                "ご利用ありがとうございました",
                f"{booking_when(booking)} のご利用が終わりました。\n"
                "PC に残っていたログイン情報やキャッシュは削除しました。\n"
                f"撮ったスクリーンショットは、予約ページからダウンロードできます（{settings.screenshot_days} 日間）。\n"
                "よろしければ、予約ページから貸し手の評価もお願いします。\n"
                f"{settings.base_url}/bookings/{booking.id}",
            )
        return {"ok": True, "status": booking.status}

    return app


def _404():
    raise HTTPException(404)


def _lazy_app() -> FastAPI:
    logging.basicConfig(level=logging.INFO)
    return create_app()


class _LazyApp:
    """`uvicorn app.main:app` で起動したときだけ環境変数から設定を読む (テストの import を軽くする)。"""

    _app: FastAPI | None = None

    async def __call__(self, scope, receive, send):
        if self._app is None:
            self._app = _lazy_app()
        await self._app(scope, receive, send)


app = _LazyApp()
