"""FastAPI web server, cookie auth + CSRF protection, Telegram & channel manager APIs, and SSE logs."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from app import __version__
from app.config import AppConfig, load_config
from app.database import Database
from app.logging_hub import LogHub, setup_logging
from app.mirror_engine import MirrorEngine
from app.rate_limiter import RateLimiter
from app.schemas import (
    ChangeCredentialsRequest,
    ChannelCreateRequest,
    ChannelEditRequest,
    ChannelInspectRequest,
    LoginRequest,
    MirrorPairCreate,
    MirrorPairUpdate,
    ResetCursorRequest,
    RetryMessageRequest,
    RuntimeSettingsUpdate,
    SetupRequest,
    TelegramCodeRequest,
    TelegramConfigRequest,
    TelegramPasswordRequest,
    TelegramVerifyCodeRequest,
)
from app.security import LoginRateLimiter, SecretBox, constant_time_equals
from app.telegram_auth import TelegramSessionManager

log = logging.getLogger("mirror.web")

SESSION_COOKIE_NAME = "mirror_session"
STATIC_DIR = Path(__file__).resolve().parent / "static"


@dataclass
class AppContainer:
    """Holds shared singleton services for the running web + mirror application."""

    config: AppConfig
    db: Database
    log_hub: LogHub
    rate_limiter: RateLimiter
    tg: TelegramSessionManager
    engine: MirrorEngine
    login_limiter: LoginRateLimiter


def build_container(
    config: Optional[AppConfig] = None,
    client_factory: Optional[Any] = None,
) -> AppContainer:
    cfg = config or load_config()
    log_hub = setup_logging(cfg.log_level)
    secret_box = SecretBox(cfg.secret_key)
    db = Database(cfg.db_path, secret_box)
    db.bootstrap_from_config(cfg)

    runtime_cfg = db.get_runtime_settings()
    logging.getLogger().setLevel(getattr(logging, runtime_cfg["log_level"], logging.INFO))

    rate_limiter = RateLimiter(
        cooldown_seconds=runtime_cfg["min_interval_seconds"],
        max_per_minute=runtime_cfg["max_messages_per_minute"],
    )
    tg_manager = TelegramSessionManager(
        db=db,
        session_path=cfg.session_path,
        client_factory=client_factory,
    )
    engine = MirrorEngine(db=db, tg_manager=tg_manager, rate_limiter=rate_limiter)
    login_limiter = LoginRateLimiter(max_attempts=6, window_seconds=300, lockout_seconds=300)

    return AppContainer(
        config=cfg,
        db=db,
        log_hub=log_hub,
        rate_limiter=rate_limiter,
        tg=tg_manager,
        engine=engine,
        login_limiter=login_limiter,
    )


def _client_ip(request: Request, trust_proxy: bool) -> str:
    if trust_proxy:
        forwarded = request.headers.get("x-forwarded-for", "").strip()
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _set_session_cookie(response: Response, token: str, config: AppConfig) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=config.web_session_ttl_hours * 3600,
        httponly=True,
        secure=config.web_cookie_secure,
        samesite="lax",
        path="/",
    )


def _clear_session_cookie(response: Response, config: AppConfig) -> None:
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        httponly=True,
        secure=config.web_cookie_secure,
        samesite="lax",
        path="/",
    )


def create_app(container: Optional[AppContainer] = None) -> FastAPI:
    """Create and wire the FastAPI application."""
    owns_container = container is None
    app_container = container or build_container()

    async def maybe_auto_start_engine() -> None:
        runtime_cfg = app_container.db.get_runtime_settings()
        if (
            app_container.tg.is_authorized
            and runtime_cfg["auto_start_mirror"]
            and not app_container.engine.is_running
        ):
            try:
                await app_container.engine.start()
            except Exception as exc:
                log.warning("Auto-start mirror skipped: %s", exc)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
        loop = asyncio.get_running_loop()
        app_container.log_hub.attach_loop(loop)
        log.info(
            "Telegram Channel Mirror v%s ready at http://%s:%d",
            __version__,
            app_container.config.web_host,
            app_container.config.web_port,
        )
        if not app_container.db.has_users():
            log.info("First run detected: open the web panel in your browser to create the admin account.")

        creds = app_container.db.get_telegram_credentials()
        if creds["api_id"] and creds["api_hash"] and app_container.tg.get_status()["telethon_installed"]:
            await app_container.tg.connect()
            await maybe_auto_start_engine()
        try:
            yield
        finally:
            log.info("Shutting down mirror engine and Telegram connection...")
            await app_container.engine.stop()
            await app_container.tg.disconnect()
            if owns_container:
                app_container.db.close()

    app = FastAPI(
        title="Telegram Channel Mirror",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.container = app_container

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next: Any) -> Response:
        response: Response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com data:; "
            "img-src 'self' data:; "
            "connect-src 'self'; "
            "object-src 'none'; "
            "base-uri 'self'; "
            "frame-ancestors 'none'"
        )
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    def require_auth(request: Request) -> Dict[str, Any]:
        token = request.cookies.get(SESSION_COOKIE_NAME, "")
        session = app_container.db.get_session(token)
        if not session:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="نشست کاربری نامعتبر یا منقضی شده است. لطفاً دوباره وارد شوید.",
            )
        return session

    def require_csrf(
        request: Request,
        session: Dict[str, Any] = Depends(require_auth),
    ) -> Dict[str, Any]:
        provided = request.headers.get("x-csrf-token", "")
        expected = str(session.get("csrf_token", ""))
        if not provided or not expected or not constant_time_equals(provided, expected):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="توکن امنیتی CSRF نامعتبر است. صفحه را بازنشانی کنید.",
            )
        return session

    def enrich_pairs() -> list[Dict[str, Any]]:
        pairs = app_container.db.list_pairs()
        for pair in pairs:
            pair["runtime"] = app_container.engine.get_pair_runtime(int(pair["id"]))
        return pairs

    # ------------------------------------------------------------------
    # Public / Health / Static
    # ------------------------------------------------------------------

    @app.get("/health")
    async def health() -> Dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "engine_running": app_container.engine.is_running,
            "telegram_authorized": app_container.tg.is_authorized,
        }

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> Response:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    # ------------------------------------------------------------------
    # Authentication Endpoints
    # ------------------------------------------------------------------

    @app.get("/api/auth/state")
    async def auth_state(request: Request) -> Dict[str, Any]:
        needs_setup = not app_container.db.has_users()
        token = request.cookies.get(SESSION_COOKIE_NAME, "")
        session = app_container.db.get_session(token) if token else None
        if not session:
            return {
                "needs_setup": needs_setup,
                "authenticated": False,
                "user": None,
                "csrf_token": None,
                "version": __version__,
            }
        return {
            "needs_setup": False,
            "authenticated": True,
            "user": {"id": session["user_id"], "username": session["username"]},
            "csrf_token": session["csrf_token"],
            "version": __version__,
        }

    @app.post("/api/auth/setup", status_code=status.HTTP_201_CREATED)
    async def auth_setup(payload: SetupRequest, request: Request, response: Response) -> Dict[str, Any]:
        if app_container.db.has_users():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="حساب مدیر قبلاً ایجاد شده است. از صفحه ورود استفاده کنید.",
            )
        try:
            user = app_container.db.create_user(payload.username, payload.password)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

        ip = _client_ip(request, app_container.config.web_trust_proxy)
        ua = request.headers.get("user-agent", "")
        raw_token, csrf_token, _ = app_container.db.create_session(
            user_id=user["id"],
            ttl_hours=app_container.config.web_session_ttl_hours,
            ip_address=ip,
            user_agent=ua,
        )
        _set_session_cookie(response, raw_token, app_container.config)
        log.info("Initial admin user '%s' created via web setup.", user["username"])
        return {
            "authenticated": True,
            "user": {"id": user["id"], "username": user["username"]},
            "csrf_token": csrf_token,
        }

    @app.post("/api/auth/login")
    async def auth_login(payload: LoginRequest, request: Request, response: Response) -> Dict[str, Any]:
        if not app_container.db.has_users():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="هنوز حساب مدیری ساخته نشده است. ابتدا راه‌اندازی اولیه را انجام دهید.",
            )

        ip = _client_ip(request, app_container.config.web_trust_proxy)
        allowed, retry_after = app_container.login_limiter.check(ip)
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"تعداد تلاش‌های ناموفق زیاد بود. لطفاً {retry_after} ثانیه دیگر امتحان کنید.",
                headers={"Retry-After": str(retry_after)},
            )

        user = app_container.db.authenticate_user(payload.username, payload.password)
        if not user:
            lockout = app_container.login_limiter.record_failure(ip)
            log.warning("Failed web login attempt for username='%s' from %s", payload.username, ip)
            if lockout:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=f"به دلیل تلاش‌های ناموفق متعدد، ورود تا {lockout} ثانیه محدود شد.",
                    headers={"Retry-After": str(lockout)},
                )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="نام کاربری یا رمز عبور اشتباه است.",
            )

        app_container.login_limiter.record_success(ip)
        ua = request.headers.get("user-agent", "")
        raw_token, csrf_token, _ = app_container.db.create_session(
            user_id=user["id"],
            ttl_hours=app_container.config.web_session_ttl_hours,
            ip_address=ip,
            user_agent=ua,
        )
        _set_session_cookie(response, raw_token, app_container.config)
        log.info("Web login succeeded for user '%s' from %s", user["username"], ip)
        return {
            "authenticated": True,
            "user": {"id": user["id"], "username": user["username"]},
            "csrf_token": csrf_token,
        }

    @app.post("/api/auth/logout")
    async def auth_logout(
        request: Request,
        response: Response,
        _session: Dict[str, Any] = Depends(require_csrf),
    ) -> Dict[str, Any]:
        token = request.cookies.get(SESSION_COOKIE_NAME, "")
        app_container.db.delete_session(token)
        _clear_session_cookie(response, app_container.config)
        return {"ok": True}

    @app.post("/api/auth/credentials")
    async def change_credentials(
        payload: ChangeCredentialsRequest,
        request: Request,
        response: Response,
        session: Dict[str, Any] = Depends(require_csrf),
    ) -> Dict[str, Any]:
        if not payload.new_username and not payload.new_password:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="نام کاربری جدید یا رمز عبور جدید را وارد کنید.",
            )
        try:
            updated_user = app_container.db.update_user_credentials(
                user_id=int(session["user_id"]),
                current_password=payload.current_password,
                new_username=payload.new_username,
                new_password=payload.new_password,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

        new_csrf = session["csrf_token"]
        if payload.new_password:
            old_token = request.cookies.get(SESSION_COOKIE_NAME, "")
            app_container.db.delete_session(old_token)
            if payload.revoke_other_sessions:
                app_container.db.delete_all_user_sessions(int(session["user_id"]))
            ip = _client_ip(request, app_container.config.web_trust_proxy)
            ua = request.headers.get("user-agent", "")
            raw_token, new_csrf, _ = app_container.db.create_session(
                user_id=int(session["user_id"]),
                ttl_hours=app_container.config.web_session_ttl_hours,
                ip_address=ip,
                user_agent=ua,
            )
            _set_session_cookie(response, raw_token, app_container.config)
        elif payload.revoke_other_sessions:
            app_container.db.delete_all_user_sessions(
                int(session["user_id"]),
                except_token_hash=str(session["token_hash"]),
            )

        log.info("Admin credentials updated for user '%s'.", updated_user["username"])
        return {
            "user": {"id": updated_user["id"], "username": updated_user["username"]},
            "csrf_token": new_csrf,
        }

    @app.get("/api/auth/sessions")
    async def list_sessions(session: Dict[str, Any] = Depends(require_auth)) -> Dict[str, Any]:
        items = app_container.db.list_user_sessions(
            user_id=int(session["user_id"]),
            current_token_hash=str(session["token_hash"]),
        )
        return {"sessions": items}

    @app.delete("/api/auth/sessions/{session_prefix}")
    async def revoke_session(
        session_prefix: str,
        session: Dict[str, Any] = Depends(require_csrf),
    ) -> Dict[str, Any]:
        deleted = app_container.db.revoke_session_by_prefix(int(session["user_id"]), session_prefix)
        if not deleted:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="نشست پیدا نشد.")
        return {"ok": True}

    @app.post("/api/auth/sessions/revoke-others")
    async def revoke_other_sessions(session: Dict[str, Any] = Depends(require_csrf)) -> Dict[str, Any]:
        count = app_container.db.delete_all_user_sessions(
            user_id=int(session["user_id"]),
            except_token_hash=str(session["token_hash"]),
        )
        return {"revoked": count}

    # ------------------------------------------------------------------
    # Dashboard & 24/7 Engine
    # ------------------------------------------------------------------

    @app.get("/api/dashboard")
    async def get_dashboard(_session: Dict[str, Any] = Depends(require_auth)) -> Dict[str, Any]:
        return {
            "stats": app_container.db.get_overview_stats(),
            "telegram": app_container.tg.get_status(),
            "engine": app_container.engine.get_status(),
            "settings": app_container.db.get_runtime_settings(),
            "pairs": enrich_pairs(),
            "managed_channels": app_container.db.list_managed_channels(),
            "recent_messages": app_container.db.list_messages(page=1, page_size=10)["items"],
        }

    @app.post("/api/engine/start")
    async def start_engine(_session: Dict[str, Any] = Depends(require_csrf)) -> Dict[str, Any]:
        try:
            engine_status = await app_container.engine.start()
        except Exception as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        return {"engine": engine_status}

    @app.post("/api/engine/stop")
    async def stop_engine(_session: Dict[str, Any] = Depends(require_csrf)) -> Dict[str, Any]:
        engine_status = await app_container.engine.stop()
        return {"engine": engine_status}

    @app.post("/api/engine/check-now")
    async def check_now(_session: Dict[str, Any] = Depends(require_csrf)) -> Dict[str, Any]:
        try:
            result = await app_container.engine.check_now_all()
        except Exception as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        return {"result": result, "engine": app_container.engine.get_status()}

    # ------------------------------------------------------------------
    # Telegram Auth (In-Site Login with OTP + 2FA Password & Hint)
    # ------------------------------------------------------------------

    @app.get("/api/telegram/status")
    async def telegram_status(_session: Dict[str, Any] = Depends(require_auth)) -> Dict[str, Any]:
        return {"telegram": app_container.tg.get_status()}

    @app.put("/api/telegram/config")
    async def telegram_config(
        payload: TelegramConfigRequest,
        _session: Dict[str, Any] = Depends(require_csrf),
    ) -> Dict[str, Any]:
        try:
            tg_status = await app_container.tg.save_credentials(
                api_id=payload.api_id,
                api_hash=payload.api_hash,
                phone=payload.phone,
            )
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        return {"telegram": tg_status}

    @app.post("/api/telegram/connect")
    async def telegram_connect(_session: Dict[str, Any] = Depends(require_csrf)) -> Dict[str, Any]:
        tg_status = await app_container.tg.connect()
        if tg_status["authorized"]:
            await maybe_auto_start_engine()
        return {"telegram": tg_status, "engine": app_container.engine.get_status()}

    @app.post("/api/telegram/send-code")
    async def telegram_send_code(
        payload: TelegramCodeRequest,
        _session: Dict[str, Any] = Depends(require_csrf),
    ) -> Dict[str, Any]:
        try:
            tg_status = await app_container.tg.send_login_code(
                phone=payload.phone,
                api_id=payload.api_id,
                api_hash=payload.api_hash,
            )
            if tg_status["authorized"]:
                await maybe_auto_start_engine()
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        return {"telegram": tg_status}

    @app.post("/api/telegram/verify-code")
    async def telegram_verify_code(
        payload: TelegramVerifyCodeRequest,
        _session: Dict[str, Any] = Depends(require_csrf),
    ) -> Dict[str, Any]:
        try:
            tg_status = await app_container.tg.verify_login_code(payload.code)
            if tg_status["authorized"]:
                await maybe_auto_start_engine()
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        return {"telegram": tg_status, "engine": app_container.engine.get_status()}

    @app.post("/api/telegram/verify-password")
    async def telegram_verify_password(
        payload: TelegramPasswordRequest,
        _session: Dict[str, Any] = Depends(require_csrf),
    ) -> Dict[str, Any]:
        try:
            tg_status = await app_container.tg.verify_2fa_password(payload.password)
            if tg_status["authorized"]:
                await maybe_auto_start_engine()
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        return {"telegram": tg_status, "engine": app_container.engine.get_status()}

    @app.post("/api/telegram/reset-login")
    async def telegram_reset_login(_session: Dict[str, Any] = Depends(require_csrf)) -> Dict[str, Any]:
        tg_status = await app_container.tg.reset_login_flow()
        return {"telegram": tg_status}

    @app.post("/api/telegram/disconnect")
    async def telegram_disconnect(_session: Dict[str, Any] = Depends(require_csrf)) -> Dict[str, Any]:
        await app_container.engine.stop()
        tg_status = await app_container.tg.disconnect()
        return {"telegram": tg_status, "engine": app_container.engine.get_status()}

    @app.post("/api/telegram/logout")
    async def telegram_logout(_session: Dict[str, Any] = Depends(require_csrf)) -> Dict[str, Any]:
        await app_container.engine.stop()
        tg_status = await app_container.tg.logout()
        return {"telegram": tg_status, "engine": app_container.engine.get_status()}

    @app.get("/api/telegram/dialogs")
    async def telegram_dialogs(
        limit: int = Query(default=150, ge=1, le=300),
        _session: Dict[str, Any] = Depends(require_auth),
    ) -> Dict[str, Any]:
        try:
            dialogs = await app_container.tg.list_dialogs(limit=limit)
        except Exception as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        return {"dialogs": dialogs}

    # ------------------------------------------------------------------
    # In-Site Telegram Channel Creator & Manager
    # ------------------------------------------------------------------

    @app.get("/api/channels")
    async def list_channels(_session: Dict[str, Any] = Depends(require_auth)) -> Dict[str, Any]:
        return {"channels": app_container.db.list_managed_channels()}

    @app.post("/api/channels/inspect")
    async def inspect_channel(
        payload: ChannelInspectRequest,
        _session: Dict[str, Any] = Depends(require_csrf),
    ) -> Dict[str, Any]:
        try:
            info = await app_container.tg.inspect_channel(payload.ref)
        except Exception as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        return {"channel": info}

    @app.post("/api/channels/create", status_code=status.HTTP_201_CREATED)
    async def create_channel(
        payload: ChannelCreateRequest,
        _session: Dict[str, Any] = Depends(require_csrf),
    ) -> Dict[str, Any]:
        try:
            channel = await app_container.tg.create_channel(title=payload.title, about=payload.about)
        except Exception as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        return {"channel": channel}

    @app.put("/api/channels/{peer_id}")
    async def edit_channel(
        peer_id: int,
        payload: ChannelEditRequest,
        _session: Dict[str, Any] = Depends(require_csrf),
    ) -> Dict[str, Any]:
        try:
            channel = await app_container.tg.edit_channel(
                peer_id=peer_id,
                title=payload.title,
                about=payload.about,
            )
        except Exception as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        return {"channel": channel}

    @app.post("/api/channels/{peer_id}/invite")
    async def export_channel_invite(
        peer_id: int,
        _session: Dict[str, Any] = Depends(require_csrf),
    ) -> Dict[str, Any]:
        try:
            res = await app_container.tg.export_channel_invite(peer_id)
        except Exception as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        return res

    @app.delete("/api/channels/{peer_id}")
    async def delete_channel(
        peer_id: int,
        _session: Dict[str, Any] = Depends(require_csrf),
    ) -> Dict[str, Any]:
        try:
            await app_container.tg.delete_channel(peer_id)
        except Exception as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        return {"ok": True}

    # ------------------------------------------------------------------
    # Mirror Pairs Management (Supports Auto-Creating Destination Channel!)
    # ------------------------------------------------------------------

    @app.get("/api/pairs")
    async def list_pairs(_session: Dict[str, Any] = Depends(require_auth)) -> Dict[str, Any]:
        return {"pairs": enrich_pairs()}

    @app.post("/api/pairs", status_code=status.HTTP_201_CREATED)
    async def create_pair(
        payload: MirrorPairCreate,
        _session: Dict[str, Any] = Depends(require_csrf),
    ) -> Dict[str, Any]:
        data = payload.model_dump()
        created_channel: Optional[Dict[str, Any]] = None

        if payload.create_destination_channel:
            title = (payload.new_channel_title or "").strip()
            if not title:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="برای ساخت کانال مقصد جدید، نام کانال را وارد کنید.",
                )
            try:
                created_channel = await app_container.tg.create_channel(
                    title=title,
                    about=(payload.new_channel_about or "").strip(),
                )
            except Exception as exc:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
            data["destination_ref"] = str(created_channel["peer_id"])
            data["destination_peer_id"] = int(created_channel["peer_id"])
            data["destination_title"] = created_channel["title"]
            if not data.get("name"):
                data["name"] = f"{payload.source_ref} → {created_channel['title']}"
        else:
            if not (data.get("destination_ref") or "").strip():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="کانال مقصد را انتخاب کنید یا گزینه ساخت کانال جدید را بزنید.",
                )

        try:
            pair = app_container.db.create_pair(data)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

        # Ensure engine runs immediately if Telegram is connected and pair is enabled
        if pair["enabled"] and app_container.tg.is_authorized:
            if not app_container.engine.is_running:
                await app_container.engine.start()
            else:
                await app_container.engine.reload_pair(int(pair["id"]))
        pair["runtime"] = app_container.engine.get_pair_runtime(int(pair["id"]))
        return {"pair": pair, "created_channel": created_channel}

    @app.put("/api/pairs/{pair_id}")
    async def update_pair(
        pair_id: int,
        payload: MirrorPairUpdate,
        _session: Dict[str, Any] = Depends(require_csrf),
    ) -> Dict[str, Any]:
        try:
            pair = app_container.db.update_pair(pair_id, payload.model_dump(exclude_unset=True))
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        if not pair:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="قانون آینه‌سازی پیدا نشد.")
        await app_container.engine.reload_pair(pair_id)
        pair["runtime"] = app_container.engine.get_pair_runtime(pair_id)
        return {"pair": pair}

    @app.delete("/api/pairs/{pair_id}")
    async def delete_pair(
        pair_id: int,
        _session: Dict[str, Any] = Depends(require_csrf),
    ) -> Dict[str, Any]:
        existing = app_container.db.get_pair(pair_id)
        if not existing:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="قانون آینه‌سازی پیدا نشد.")
        app_container.db.delete_pair(pair_id)
        await app_container.engine.reload_pair(pair_id)
        return {"ok": True}

    @app.post("/api/pairs/{pair_id}/toggle")
    async def toggle_pair(
        pair_id: int,
        _session: Dict[str, Any] = Depends(require_csrf),
    ) -> Dict[str, Any]:
        existing = app_container.db.get_pair(pair_id)
        if not existing:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="قانون آینه‌سازی پیدا نشد.")
        updated = app_container.db.update_pair(pair_id, {"enabled": not existing["enabled"]})
        if updated and updated["enabled"] and app_container.tg.is_authorized and not app_container.engine.is_running:
            await app_container.engine.start()
        else:
            await app_container.engine.reload_pair(pair_id)
        if updated:
            updated["runtime"] = app_container.engine.get_pair_runtime(pair_id)
        return {"pair": updated}

    @app.post("/api/pairs/{pair_id}/sync")
    async def sync_pair(
        pair_id: int,
        _session: Dict[str, Any] = Depends(require_csrf),
    ) -> Dict[str, Any]:
        try:
            rt = await app_container.engine.trigger_sync(pair_id)
        except Exception as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        return {"runtime": rt}

    @app.post("/api/pairs/{pair_id}/reset-cursor")
    async def reset_pair_cursor(
        pair_id: int,
        payload: ResetCursorRequest,
        _session: Dict[str, Any] = Depends(require_csrf),
    ) -> Dict[str, Any]:
        updated = app_container.db.reset_pair_cursor(
            pair_id,
            new_last_id=payload.last_message_id,
            clear_history=payload.clear_history,
        )
        if not updated:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="قانون آینه‌سازی پیدا نشد.")
        await app_container.engine.reload_pair(pair_id)
        updated["runtime"] = app_container.engine.get_pair_runtime(pair_id)
        return {"pair": updated}

    @app.post("/api/pairs/{pair_id}/retry-failed")
    async def retry_pair_failed(
        pair_id: int,
        _session: Dict[str, Any] = Depends(require_csrf),
    ) -> Dict[str, Any]:
        try:
            result = await app_container.engine.retry_failed_for_pair(pair_id)
        except Exception as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        return result

    # ------------------------------------------------------------------
    # Message History & Retry
    # ------------------------------------------------------------------

    @app.get("/api/messages")
    async def list_messages(
        pair_id: Optional[int] = Query(default=None),
        msg_status: Optional[str] = Query(default=None, alias="status"),
        search: Optional[str] = Query(default=None, max_length=120),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=50, ge=1, le=200),
        _session: Dict[str, Any] = Depends(require_auth),
    ) -> Dict[str, Any]:
        return app_container.db.list_messages(
            pair_id=pair_id,
            status=msg_status,
            search=search,
            page=page,
            page_size=page_size,
        )

    @app.post("/api/messages/retry")
    async def retry_message(
        payload: RetryMessageRequest,
        _session: Dict[str, Any] = Depends(require_csrf),
    ) -> Dict[str, Any]:
        try:
            result = await app_container.engine.retry_single_message(
                pair_id=payload.pair_id,
                source_message_id=payload.source_message_id,
            )
        except Exception as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        return result

    # ------------------------------------------------------------------
    # Runtime Settings & Live Logs (SSE)
    # ------------------------------------------------------------------

    @app.get("/api/settings")
    async def get_settings(_session: Dict[str, Any] = Depends(require_auth)) -> Dict[str, Any]:
        return {
            "settings": app_container.db.get_runtime_settings(),
            "rate_limit": app_container.engine.get_status()["rate_limit"],
        }

    @app.put("/api/settings")
    async def update_settings(
        payload: RuntimeSettingsUpdate,
        _session: Dict[str, Any] = Depends(require_csrf),
    ) -> Dict[str, Any]:
        updated = app_container.db.save_runtime_settings(
            min_interval_seconds=payload.min_interval_seconds,
            max_messages_per_minute=payload.max_messages_per_minute,
            track_interval_seconds=payload.track_interval_seconds,
            auto_start_mirror=payload.auto_start_mirror,
            log_level=payload.log_level,
        )
        app_container.rate_limiter.update(
            cooldown_seconds=updated["min_interval_seconds"],
            max_per_minute=updated["max_messages_per_minute"],
        )
        logging.getLogger().setLevel(getattr(logging, updated["log_level"], logging.INFO))
        log.info(
            "Runtime settings updated: cooldown=%.2fs, max/min=%d, track=%ds, auto_start=%s",
            updated["min_interval_seconds"],
            updated["max_messages_per_minute"],
            updated["track_interval_seconds"],
            updated["auto_start_mirror"],
        )
        return {
            "settings": updated,
            "rate_limit": app_container.engine.get_status()["rate_limit"],
        }

    @app.get("/api/logs")
    async def get_logs(
        limit: int = Query(default=200, ge=1, le=1000),
        level: str = Query(default="ALL"),
        since_seq: int = Query(default=0, ge=0),
        _session: Dict[str, Any] = Depends(require_auth),
    ) -> Dict[str, Any]:
        return {"entries": app_container.log_hub.recent(limit=limit, level=level, since_seq=since_seq)}

    @app.delete("/api/logs")
    async def clear_logs(_session: Dict[str, Any] = Depends(require_csrf)) -> Dict[str, Any]:
        app_container.log_hub.clear()
        return {"ok": True}

    @app.get("/api/logs/stream")
    async def stream_logs(
        request: Request,
        _session: Dict[str, Any] = Depends(require_auth),
    ) -> StreamingResponse:
        try:
            queue = app_container.log_hub.subscribe()
        except RuntimeError as exc:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=str(exc),
            ) from exc

        async def event_generator() -> AsyncGenerator[str, None]:
            try:
                yield "event: connected\ndata: {}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        entry = await asyncio.wait_for(queue.get(), timeout=15.0)
                        payload = json.dumps(entry.to_dict(), ensure_ascii=False)
                        yield f"event: log\ndata: {payload}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                app_container.log_hub.unsubscribe(queue)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    return app
