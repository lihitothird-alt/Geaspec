"""偽の貸し手 PC（Geaspec Agent シミュレーター）。

本物の Windows ゲーミング PC や VRChat なしで、予約サイトの Agent API に対して
「ポーリング → 開始 → 利用中 → スクリーンショット zip 送信 → 終了報告」を再現する。
Python 標準ライブラリのみで動作する（OS 不問）。

シナリオ (--scenario):
    online        通常フロー: 予約を拾って開始 → 利用中（キャンセル監視あり） → 写真 zip 送信 → 終了報告
    offline       オフライン: ポーリングを止めて無応答を再現（--reconnect で復帰後に期限切れ確認も可）
    crash-restart 途中で落ちて再起動: 開始直後に強制終了を再現し、再起動後に再開 (resume) または後片付け (cleanup)
    cancel        キャンセル待ち: 開始後にサーバー側のキャンセル / 「いま終わる」を監視して途中終了報告

使い方:
    python agent/simulator.py --server http://localhost:8001 --token pcvr_staging_host_1 --scenario online --once
    python agent/simulator.py --server http://localhost:8001 --token pcvr_staging_host_1 --scenario crash-restart --once
    python agent/simulator.py --server http://localhost:8001 --token pcvr_staging_host_1 --scenario cancel --once
    python agent/simulator.py --server http://localhost:8001 --token pcvr_staging_host_2 --scenario offline --reconnect
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import logging
import os
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from dataclasses import dataclass, field
from typing import Callable

log = logging.getLogger("GeaspecSimulator")

SIMULATOR_USER_AGENT = "GeaspecAgentSimulator/1.0"
SCENARIOS = ("online", "offline", "crash-restart", "cancel")

# (method, path, body_dict, raw_bytes, content_type, token) -> (status_code, json_dict_or_none)
Transport = Callable[
    [str, str, dict | None, bytes | None, str, str],
    tuple[int, dict | None],
]


class SimulatorAuthError(RuntimeError):
    """Agent トークンが無効 (HTTP 401)。"""


def make_fake_png(rgb: tuple[int, int, int] = (52, 168, 128), size: int = 16) -> bytes:
    """標準ライブラリのみで有効な小さな PNG 画像を生成する。"""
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


def make_fake_screenshots_zip(count: int = 2) -> bytes:
    """偽のスクリーンショット画像が入った小さな zip を生成する。"""
    palette = ((52, 168, 128), (74, 144, 210), (224, 140, 64), (156, 98, 200))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for i in range(max(1, count)):
            zf.writestr(f"VRChat_sim_{i + 1:02d}.png", make_fake_png(palette[i % len(palette)]))
    return buf.getvalue()


def make_http_transport(base_url: str, timeout: float = 15.0) -> Transport:
    root = base_url.rstrip("/")

    def transport(
        method: str,
        path: str,
        body: dict | None,
        raw: bytes | None,
        content_type: str,
        token: str,
    ) -> tuple[int, dict | None]:
        data = raw if raw is not None else (
            json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        )
        headers = {
            "Content-Type": content_type,
            "User-Agent": SIMULATOR_USER_AGENT,
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(root + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = resp.read()
                return resp.status, (json.loads(payload) if payload else {})
        except urllib.error.HTTPError as exc:
            payload = exc.read()
            parsed = None
            if payload:
                try:
                    parsed = json.loads(payload)
                except ValueError:
                    parsed = None
            return exc.code, parsed
        except (urllib.error.URLError, OSError) as exc:
            log.warning("サーバーに接続できません (%s %s): %s", method, path, exc)
            return 0, None

    return transport


class SimulatorClient:
    """予約サイトの Agent API クライアント。"""

    def __init__(self, base_url: str, token: str = "", transport: Transport | None = None, timeout: float = 15.0):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self._transport = transport or make_http_transport(self.base_url, timeout=timeout)

    def _call(
        self,
        method: str,
        path: str,
        *,
        body: dict | None = None,
        raw: bytes | None = None,
        content_type: str = "application/json",
    ) -> dict | None:
        status, data = self._transport(method, path, body, raw, content_type, self.token)
        if status == 401:
            raise SimulatorAuthError("Agent トークンが無効です (401)")
        if 200 <= status < 300:
            return data if data is not None else {}
        if status > 0:
            log.error("サーバーエラー: %s %s -> HTTP %s (%s)", method, path, status, data)
        return None

    def login(self, email: str, password: str, pc_name: str, machine_id: str) -> dict | None:
        status, data = self._transport(
            "POST",
            "/api/agent/login",
            {"email": email, "password": password, "pc_name": pc_name, "machine_id": machine_id},
            None,
            "application/json",
            "",
        )
        if status == 200 and isinstance(data, dict) and data.get("token"):
            self.token = str(data["token"])
            return data
        log.error("ログインに失敗しました: HTTP %s (%s)", status, data)
        return data

    def hello(self) -> dict | None:
        return self._call("GET", "/api/agent/hello")

    def send_specs(self, specs: dict) -> dict | None:
        return self._call("POST", "/api/agent/specs", body=specs)

    def poll(self) -> dict | None:
        return self._call("GET", "/api/agent/poll")

    def booking_status(self, booking_id: int) -> str | None:
        resp = self._call("GET", f"/api/agent/bookings/{booking_id}")
        return str(resp["status"]) if resp and "status" in resp else None

    def started(self, booking_id: int) -> dict | None:
        return self._call("POST", f"/api/agent/bookings/{booking_id}/started", body={})

    def mark_vd_ready(self, booking_id: int, ready: bool = True) -> dict | None:
        return self._call("POST", f"/api/agent/bookings/{booking_id}/vd-ready", body={"ready": bool(ready)})

    def upload_screenshots(self, booking_id: int, zip_bytes: bytes, count: int) -> dict | None:
        return self._call(
            "POST",
            f"/api/agent/bookings/{booking_id}/screenshots?count={count}",
            raw=zip_bytes,
            content_type="application/zip",
        )

    def finished(self, booking_id: int, report: dict) -> dict | None:
        return self._call("POST", f"/api/agent/bookings/{booking_id}/finished", body=report)


@dataclass
class SimulatorConfig:
    scenario: str = "online"
    host_label: str = "SIMULATED-PC"
    poll_interval: float = 3.0
    session_seconds: float | None = 5.0  # None ならサーバーの remaining_seconds を使う
    watch_interval: float = 1.0
    restart_delay: float = 3.0
    offline_seconds: float = 5.0
    reconnect_after_offline: bool = False
    cancel_wait_timeout: float = 60.0
    screenshot_count: int = 2
    dirty_cleanup: bool = False
    once: bool = True
    max_polls: int | None = None
    specs: dict = field(
        default_factory=lambda: {
            "gpu": "NVIDIA GeForce RTX 4070 (Simulated)",
            "vram_gb": 12,
            "cpu": "AMD Ryzen 7 7700",
            "ram_gb": 32,
        }
    )


@dataclass
class SimulationResult:
    scenario: str
    events: list[dict] = field(default_factory=list)
    completed_bookings: list[int] = field(default_factory=list)
    last_report: dict | None = None
    last_poll: dict | None = None


class AgentSimulator:
    """シナリオに従って Agent API とやり取りするシミュレーター本体。"""

    def __init__(
        self,
        client: SimulatorClient,
        cfg: SimulatorConfig | None = None,
        *,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        now_fn: Callable[[], dt.datetime] | None = None,
    ) -> None:
        self.client = client
        self.cfg = cfg or SimulatorConfig()
        self.sleep = sleep
        self.monotonic = monotonic
        self.now_fn = now_fn or (lambda: dt.datetime.now(dt.timezone.utc))

    def _build_report(
        self,
        booking_id: int,
        *,
        started_at: dt.datetime | None,
        ended_at: dt.datetime,
        planned_duration_min: float | None,
        end_reason: str,
        warnings: list[str] | None = None,
    ) -> dict:
        errors = ["[simulated] VRChat キャッシュの削除に失敗しました"] if self.cfg.dirty_cleanup else []
        return {
            "session_id": f"booking-{booking_id}",
            "host": self.cfg.host_label,
            "started_at": started_at.isoformat(timespec="seconds") if started_at else None,
            "ended_at": ended_at.isoformat(timespec="seconds"),
            "planned_duration_min": planned_duration_min,
            "end_reason": end_reason,
            "streamer": "vd",
            "clean": not errors,
            "errors": errors,
            "warnings": list(warnings or []),
            "dry_run": True,
            "simulated": True,
        }

    def _upload_fake_screenshots(self, booking_id: int, result: SimulationResult) -> int:
        if self.cfg.screenshot_count <= 0:
            return 0
        payload = make_fake_screenshots_zip(self.cfg.screenshot_count)
        resp = self.client.upload_screenshots(booking_id, payload, self.cfg.screenshot_count)
        uploaded = int(resp.get("count", 0)) if resp else 0
        result.events.append({"event": "screenshots_uploaded", "booking_id": booking_id, "count": uploaded})
        log.info("予約 #%s: 偽スクリーンショット zip を送信しました (%d 枚)", booking_id, uploaded)
        return uploaded

    def _finish_booking(
        self,
        booking_id: int,
        *,
        started_at: dt.datetime | None,
        planned_duration_min: float | None,
        end_reason: str,
        result: SimulationResult,
        warnings: list[str] | None = None,
    ) -> dict | None:
        self._upload_fake_screenshots(booking_id, result)
        report = self._build_report(
            booking_id,
            started_at=started_at,
            ended_at=self.now_fn(),
            planned_duration_min=planned_duration_min,
            end_reason=end_reason,
            warnings=warnings,
        )
        resp = self.client.finished(booking_id, report)
        result.last_report = report
        result.completed_bookings.append(booking_id)
        result.events.append(
            {
                "event": "finished",
                "booking_id": booking_id,
                "end_reason": end_reason,
                "clean": report["clean"],
                "server_status": (resp or {}).get("status"),
            }
        )
        log.info(
            "予約 #%s: 片づけ報告を送信しました (reason=%s, clean=%s, server=%s)",
            booking_id,
            end_reason,
            report["clean"],
            (resp or {}).get("status"),
        )
        return resp

    def _wait_active_session(
        self,
        booking_id: int,
        duration_sec: float,
        *,
        result: SimulationResult,
        on_active: Callable[[int], None] | None = None,
        require_server_stop: bool = False,
    ) -> str:
        """利用中をシミュレートしながら、サーバー側のキャンセル / 「いま終わる」を監視する。"""
        if on_active is not None:
            on_active(booking_id)
        elapsed = 0.0
        step = max(0.05, min(self.cfg.watch_interval, duration_sec if duration_sec > 0 else self.cfg.watch_interval))
        while elapsed < duration_sec:
            wait = min(step, duration_sec - elapsed)
            self.sleep(wait)
            elapsed += wait
            status = self.client.booking_status(booking_id)
            if status is not None and status not in ("active", "confirmed"):
                log.info("予約 #%s: サーバー側で状態が %s になったため途中終了します", booking_id, status)
                result.events.append({"event": "server_stopped", "booking_id": booking_id, "status": status})
                return "server_cancelled"
        if require_server_stop:
            # タイムアウト直前にもう 1 回だけ確認する
            status = self.client.booking_status(booking_id)
            if status is not None and status not in ("active", "confirmed"):
                result.events.append({"event": "server_stopped", "booking_id": booking_id, "status": status})
                return "server_cancelled"
            log.warning("予約 #%s: キャンセルを待ちましたがタイムアウトしました", booking_id)
        return "duration_elapsed"

    def _handle_job(
        self,
        job: dict,
        result: SimulationResult,
        *,
        scenario_override: str | None = None,
        on_active: Callable[[int], None] | None = None,
        on_crash: Callable[[int], None] | None = None,
    ) -> bool:
        action = job.get("action")
        if action not in ("start", "cleanup"):
            return False
        booking_id = int(job["booking_id"])
        scenario = scenario_override or self.cfg.scenario

        if action == "cleanup":
            log.info("予約 #%s: サーバーから後片付け (cleanup) を指示されました", booking_id)
            result.events.append({"event": "cleanup_requested", "booking_id": booking_id})
            self._finish_booking(
                booking_id,
                started_at=None,
                planned_duration_min=None,
                end_reason="server_cleanup",
                result=result,
            )
            return True

        remaining = int(job.get("remaining_seconds", 0))
        resume = bool(job.get("resume"))
        borrower_meta = str(job.get("borrower_meta_username") or "")
        log.info(
            "予約 #%s: %s指示を受信 (残り %d 秒, borrower_meta=%s)",
            booking_id,
            "再開" if resume else "開始",
            remaining,
            borrower_meta or "未設定",
        )
        result.events.append(
            {
                "event": "start_received",
                "booking_id": booking_id,
                "resume": resume,
                "remaining_seconds": remaining,
                "borrower_meta_username": borrower_meta,
            }
        )

        if remaining <= 0:
            return self._handle_job({"action": "cleanup", "booking_id": booking_id}, result)

        started_at = self.now_fn()
        if not resume:
            resp = self.client.started(booking_id)
            result.events.append({"event": "started", "booking_id": booking_id, "server_status": (resp or {}).get("status")})
            log.info("予約 #%s: 開始報告 (/started) を送信しました", booking_id)

        if scenario == "crash-restart" and not resume:
            log.warning("予約 #%s: [crash-restart] 利用中に異常終了をシミュレートします（/finished は送りません）", booking_id)
            result.events.append({"event": "crashed", "booking_id": booking_id})
            if on_crash is not None:
                on_crash(booking_id)
            self.sleep(self.cfg.restart_delay)
            log.info("予約 #%s: [crash-restart] 再起動してサーバーへ再ポーリングします", booking_id)
            result.events.append({"event": "restarted", "booking_id": booking_id})
            next_job = self.client.poll()
            result.last_poll = next_job
            if next_job and next_job.get("action") in ("start", "cleanup"):
                return self._handle_job(next_job, result, scenario_override="online", on_active=on_active)
            return True

        if scenario == "cancel":
            log.info("予約 #%s: [cancel] サーバーからのキャンセルまたは「いま終わる」を監視しています…", booking_id)
            end_reason = self._wait_active_session(
                booking_id,
                self.cfg.cancel_wait_timeout,
                result=result,
                on_active=on_active,
                require_server_stop=True,
            )
        else:
            duration = float(remaining) if self.cfg.session_seconds is None else float(self.cfg.session_seconds)
            end_reason = self._wait_active_session(
                booking_id,
                duration,
                result=result,
                on_active=on_active,
                require_server_stop=False,
            )

        self._finish_booking(
            booking_id,
            started_at=started_at,
            planned_duration_min=round(remaining / 60.0, 2),
            end_reason=end_reason,
            result=result,
        )
        return True

    def run(
        self,
        *,
        on_active: Callable[[int], None] | None = None,
        on_crash: Callable[[int], None] | None = None,
        on_offline: Callable[[], None] | None = None,
    ) -> SimulationResult:
        """設定されたシナリオを実行する。"""
        result = SimulationResult(scenario=self.cfg.scenario)

        if self.cfg.scenario == "offline":
            log.info("[offline] PC オフラインをシミュレートします（%s 秒間ポーリングしません）", self.cfg.offline_seconds)
            result.events.append({"event": "offline", "seconds": self.cfg.offline_seconds})
            if on_offline is not None:
                on_offline()
            if self.cfg.offline_seconds > 0:
                self.sleep(self.cfg.offline_seconds)
            if self.cfg.reconnect_after_offline:
                log.info("[offline] 復帰して 1 回ポーリングします（開始できなかった予約は期限切れになります）")
                job = self.client.poll()
                result.last_poll = job
                result.events.append({"event": "reconnected", "poll": job})
                if job and job.get("action") in ("start", "cleanup"):
                    self._handle_job(job, result, scenario_override="online", on_active=on_active)
            return result

        hello = self.client.hello()
        if hello:
            log.info("接続確認 OK: host=%s service=%s", hello.get("host"), hello.get("service"))
            result.events.append({"event": "hello", "host": hello.get("host")})
        if self.cfg.specs:
            self.client.send_specs(self.cfg.specs)
            result.events.append({"event": "specs_sent"})

        polls = 0
        while True:
            polls += 1
            job = self.client.poll()
            result.last_poll = job
            if job is None:
                log.warning("ポーリング失敗 (試行 %d)", polls)
            else:
                action = job.get("action")
                if action in ("start", "cleanup"):
                    handled = self._handle_job(job, result, on_active=on_active, on_crash=on_crash)
                    if handled and self.cfg.once:
                        return result
                else:
                    nxt = job.get("next")
                    state = job.get("host_state")
                    if state:
                        log.info("待機中 (host_state=%s)", state)
                    elif nxt:
                        log.info("次の予約待機中: booking=#%s (あと %s 秒)", nxt.get("booking_id"), nxt.get("starts_in_seconds"))
                    else:
                        log.info("待機中: 次の予約はありません")
            if self.cfg.max_polls is not None and polls >= self.cfg.max_polls:
                return result
            self.sleep(self.cfg.poll_interval)


PRODUCTION_HOSTS = frozenset({"geaspec.com", "vr.geaspec.com", "www.geaspec.com"})


def check_target_server(server_url: str, *, allow_production: bool = False) -> None:
    """本番サーバーへの誤送信を防ぐガード。"""
    if allow_production:
        return
    parsed = urllib.parse.urlsplit(server_url)
    host = (parsed.hostname or "").strip().lower()
    if host in PRODUCTION_HOSTS:
        raise RuntimeError(
            f"本番ホスト ({host}) への接続は既定でブロックされています。"
            "テスト環境の URL を指定するか、意図的な場合は --i-know-this-is-production を付けてください。"
        )
    is_default_port = parsed.port in (None, 80, 443)
    if host.endswith(".ts.net") and is_default_port and "staging" not in host and "test" not in host:
        raise RuntimeError(
            f"本番用の可能性がある Tailscale アドレス ({server_url}) への接続は既定でブロックされています。"
            "テスト環境はポート 8443 等を使うか、意図的な場合は --i-know-this-is-production を付けてください。"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Geaspec 偽貸し手 PC（Agent シミュレーター）")
    parser.add_argument("--server", default=os.environ.get("GEASPEC_STAGING_URL", "http://localhost:8001"),
                        help="接続先サーバー URL (既定: http://localhost:8001)")
    parser.add_argument("--token", default=os.environ.get("GEASPEC_SIM_TOKEN", ""),
                        help="テスト用 Agent トークン (例: pcvr_staging_host_1。環境変数 GEASPEC_SIM_TOKEN でも可)")
    parser.add_argument("--i-know-this-is-production", action="store_true",
                        help="本番ホストへの接続ガードを明示的に解除する（通常は使わない）")
    parser.add_argument("--login-email", default="", help="トークンの代わりに貸し手メールでログインする")
    parser.add_argument("--login-password", default="", help="--login-email のパスワード")
    parser.add_argument("--pc-name", default="シミュレーターPC", help="--login-email で登録する PC 名")
    parser.add_argument("--machine-id", default="sim-machine-0001", help="--login-email 用の machine_id")
    parser.add_argument("--scenario", choices=SCENARIOS, default="online", help="実行シナリオ (既定: online)")
    parser.add_argument("--once", action="store_true", help="予約を 1 件処理したら終了する")
    parser.add_argument("--max-polls", type=int, default=None, help="最大ポーリング回数")
    parser.add_argument("--poll-interval", type=float, default=3.0, help="ポーリング間隔（秒）")
    parser.add_argument("--session-seconds", type=float, default=5.0,
                        help="利用中の模擬時間（秒）。--realtime 指定時はサーバーの残り時間を使う")
    parser.add_argument("--realtime", action="store_true", help="サーバーから返された remaining_seconds どおり待つ")
    parser.add_argument("--watch-interval", type=float, default=1.0, help="キャンセル監視の間隔（秒）")
    parser.add_argument("--restart-delay", type=float, default=3.0, help="crash-restart の再起動待ち（秒）")
    parser.add_argument("--offline-seconds", type=float, default=5.0, help="offline シナリオの無応答時間（秒）")
    parser.add_argument("--reconnect", action="store_true", help="offline 後に 1 回だけ復帰ポーリングする")
    parser.add_argument("--cancel-timeout", type=float, default=60.0, help="cancel シナリオの待機上限（秒）")
    parser.add_argument("--screenshots", type=int, default=2, help="終了時に送る偽スクリーンショット枚数 (0 で送らない)")
    parser.add_argument("--dirty-cleanup", action="store_true", help="片づけエラー (clean=false) を模擬する")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")

    try:
        check_target_server(args.server, allow_production=args.i_know_this_is_production)
    except RuntimeError as exc:
        print(f"エラー: {exc}", file=sys.stderr)
        return 2

    client = SimulatorClient(args.server, args.token)
    if not client.token:
        if args.login_email and args.login_password:
            resp = client.login(args.login_email, args.login_password, args.pc_name, args.machine_id)
            if not resp or not client.token:
                return 1
            log.info("ログイン完了: host=%s pending=%s", resp.get("host"), resp.get("pending"))
        else:
            print("エラー: --token (例: pcvr_staging_host_1) または --login-email / --login-password を指定してください。",
                  file=sys.stderr)
            return 2

    cfg = SimulatorConfig(
        scenario=args.scenario,
        poll_interval=args.poll_interval,
        session_seconds=None if args.realtime else args.session_seconds,
        watch_interval=args.watch_interval,
        restart_delay=args.restart_delay,
        offline_seconds=args.offline_seconds,
        reconnect_after_offline=args.reconnect,
        cancel_wait_timeout=args.cancel_timeout,
        screenshot_count=args.screenshots,
        dirty_cleanup=args.dirty_cleanup,
        once=args.once,
        max_polls=args.max_polls,
    )
    sim = AgentSimulator(client, cfg)
    try:
        sim.run()
    except KeyboardInterrupt:
        log.info("シミュレーターを終了しました (Ctrl+C)")
    except SimulatorAuthError as exc:
        log.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
