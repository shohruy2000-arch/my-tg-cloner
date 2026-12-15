"""
server.py — FastAPI backend для MyBotAi11

Endpoints:
  GET  /health                    — статус сервера
  GET  /status                    — статус Telegram авторизации

  POST /auth/request_code         — запросить SMS-код
  POST /auth/login                — войти по коду
  POST /auth/logout               — выйти

  POST /batch/fetch               — получить посты из канала
  POST /batch/send                — отправить пост в канал

  POST /api/ai/rewrite            — AI рерайт текста (Gemini)
  POST /api/ai/generate-prompt    — сгенерировать system prompt

  POST /api/projects              — создать проект
  GET  /api/projects              — список проектов
  GET  /api/projects/{id}         — детали проекта
  PUT  /api/projects/{id}         — обновить проект
  DELETE /api/projects/{id}       — удалить проект
  POST /api/projects/{id}/start   — запустить автомониторинг
  POST /api/projects/{id}/stop    — остановить автомониторинг
  GET  /api/projects/{id}/logs    — последние публикации проекта
"""

import logging
import os
import sys
import subprocess
import shutil
import uuid
import tempfile
from core.store_stream import channel_key, delivery_key, next_article_code, collect_posts, follow, new_posts, read_retry, snapshot, unique_channels
import asyncio
from contextlib import asynccontextmanager
from typing import Optional, Literal, List

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Depends, Response, Cookie, Request, Header
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, ValidationError
from core.product_pricing import PriceSettings, prices as calc_prices, base_price
from core.supplier_matches import image_keys, compare as compare_suppliers
from core.store_cards import category as card_category
from core.store_rewrite import UnsafeCard, prepare_card, source_body, checked_card
from sqlalchemy import select, and_, func, delete
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from telethon.errors import (
    UsernameNotOccupiedError,
    UsernameInvalidError,
    ChannelPrivateError,
    ChatAdminRequiredError,
    FloodWaitError,
)
from telegram_service.client import tg_manager, user_clients
from core import recovery
from database.session import async_session as recovery_db
from database.session import init_db, get_db, get_system_user_id
from database.models import Project, Donor, ProjectDonor, Post, User, ArticleItem, OrderBotConfig, Order, ParsedPostItem
from core.ai_rewriter import call_gemini_with_retry, AIRewriteError, AIQuotaError
from core.auth import get_current_user, create_access_token, COOKIE_NAME, COOKIE_MAX_AGE
from core.pin_auth import normalize_phone, validate_pin, hash_pin, verify_pin

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("server")

# ---------- Конфигурация CORS ----------
_raw_origins = os.getenv(
    "ALLOWED_ORIGINS", 
    "https://branchbistro.ru,http://localhost:3000,http://localhost:5173"
)
ALLOWED_ORIGINS = [
    o.strip() for o in _raw_origins.split(",") 
    if o.strip() and o.strip() != "*"
]
logger.info(f"CORS allowed origins: {ALLOWED_ORIGINS}")

def get_default_ai_key() -> str:
    pref = os.getenv("AI_PROVIDER", "").lower().strip()
    if pref == "tooken" and os.getenv("TOOKEN_API_KEY", "").strip():
        return os.getenv("TOOKEN_API_KEY", "").strip()
    if pref == "openrouter" and os.getenv("OPENROUTER_API_KEY", "").strip():
        return os.getenv("OPENROUTER_API_KEY", "").strip()
    if pref == "groq" and os.getenv("GROQ_API_KEY", "").strip():
        return os.getenv("GROQ_API_KEY", "").strip()
    if pref == "openai" and os.getenv("OPENAI_API_KEY", "").strip():
        return os.getenv("OPENAI_API_KEY", "").strip()
    if pref == "gemini" and os.getenv("GEMINI_API_KEY", "").strip():
        return os.getenv("GEMINI_API_KEY", "").strip()
    if pref == "zapro" and os.getenv("ZAPRO_API_KEY", "").strip():
        return os.getenv("ZAPRO_API_KEY", "").strip()

    return (
        os.getenv("TOOKEN_API_KEY", "").strip() or
        os.getenv("ZAPRO_API_KEY", "").strip() or
        os.getenv("OPENAI_API_KEY", "").strip() or
        os.getenv("GEMINI_API_KEY", "").strip() or
        os.getenv("OPENROUTER_API_KEY", "").strip() or
        os.getenv("GROQ_API_KEY", "").strip()
    )

GEMINI_API_KEY = get_default_ai_key()
if not GEMINI_API_KEY:
    logger.warning("AI_API_KEY не установлен в .env. /api/ai/rewrite вернёт 503.")

# Автомониторинг: источник правды — Project.is_active в БД (переживает рестарты),
# листенеры перерегистрируются через _restart_listeners().


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    logger.info("Database initialized.")
    restored = await tg_manager.restore()
    if restored:
        logger.info("Telegram: authorized and ready.")
    else:
        logger.info("Telegram: waiting for credentials from the website.")

    # Авто-старт бота заказов если токен настроен
    try:
        if os.getenv("ORDER_BOT_AUTOSTART", "true").lower() == "true":
            start_order_bot_subprocess()
        else:
            logger.info("[OrderBot] Automatic start disabled for this process.")
    except Exception as ob_err:
        logger.warning(f"Could not auto-start order bot: {ob_err}")

    if os.getenv("STORE_AUTO_RECOVERY", "true").lower() in ("1", "true", "yes"):
        await restore_store_jobs()
    try:
        yield
    finally:
        # A server shutdown suspends jobs. Only an explicit stop deletes the checkpoint.
        tasks = list(BACKGROUND_BATCH_WORKERS.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    if ORDER_BOT_PROCESS and ORDER_BOT_PROCESS.poll() is None:
        try:
            ORDER_BOT_PROCESS.terminate()
        except Exception:
            pass

    await tg_manager.disconnect_all()
    await user_clients.disconnect_all()
    logger.info("Shutdown complete.")


app = FastAPI(title="MyBotAi11 API", version="0.2.0", lifespan=lifespan)
from core.product_images import router as product_images_router
app.include_router(product_images_router)
from core.product_parser import router as product_parser_router
app.include_router(product_parser_router)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept", "X-Requested-With"],
)

os.makedirs("temp_media", exist_ok=True)
app.mount("/temp_media", StaticFiles(directory="temp_media"), name="temp_media")


# ============================================================
# Rate limiting (in-memory, скользящее окно по IP)
# ============================================================
# Без этого /auth/request_code превращается в SMS-бомбинг через наш сервер,
# а Telegram отвечает FloodWait-ами на api_id. Для 200 пользователей хватит
# одного процесса; при масштабировании на несколько воркеров → Redis.
import time as _time
import collections as _collections

_RATE_BUCKETS: dict[str, _collections.deque] = {}
_RATE_LIMITS = {
    # endpoint -> (max_requests, window_seconds)
    "/auth/request_code": (3, 3600),   # 3 SMS в час с одного IP
    "/auth/quick_login": (5, 300),
    "/auth/login": (10, 3600),         # 10 попыток входа в час
    "/batch/fetch": (30, 300),         # 30 чтений канала за 5 минут
    "/batch/send": (20, 300),          # 20 публикаций за 5 минут
}


def _client_ip(request) -> str:
    """IP клиента с учётом обратного прокси (nginx и т.п.)."""
    fwd = request.headers.get("x-forwarded-for")
    if fwd and os.getenv("TRUST_PROXY_HEADERS", "false").lower() == "true":
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def check_rate_limit(request, bucket_key: Optional[str] = None, identity: Optional[str] = None) -> Optional[int]:
    """
    Возвращает retry_after в секундах, если лимит превышен, иначе None.
    bucket_key по умолчанию — путь эндпоинта.
    """
    if request is None:
        return None  # Trusted internal background calls have no HTTP client request.
    key = bucket_key or request.url.path
    limit_cfg = _RATE_LIMITS.get(key.rstrip("/"))
    if not limit_cfg:
        return None
    max_req, window = limit_cfg

    bucket_key_full = f"{key}:{identity or _client_ip(request)}"
    now = _time.monotonic()
    bucket = _RATE_BUCKETS.setdefault(bucket_key_full, _collections.deque())

    while bucket and now - bucket[0] > window:
        bucket.popleft()

    if len(bucket) >= max_req:
        retry_after = int(window - (now - bucket[0])) + 1
        return max(retry_after, 1)

    bucket.append(now)

    # Не даём словарю расти бесконечно между IPP
    if len(_RATE_BUCKETS) > 10_000:
        stale = [k for k, v in _RATE_BUCKETS.items() if not v]
        for k in stale:
            _RATE_BUCKETS.pop(k, None)
    return None


# ============================================================
# Pydantic схемы запросов/ответов
# ============================================================

class AuthCodeRequest(BaseModel):
    api_id: str
    api_hash: str
    phone: str


class LoginRequest(BaseModel):
    phone: str
    code: str
    password: Optional[str] = None


class QuickLoginRequest(BaseModel):
    phone: str
    pin: str


class FetchRequest(BaseModel):
    channel: str
    limit: int = 10


class SendRequest(BaseModel):
    destination: str
    text: str
    source_channel: Optional[str] = None
    msg_id: Optional[int] = None
    download_media: Optional[bool] = True
    article_code: Optional[str] = None
    bot_username: Optional[str] = None
    generate_video: Optional[bool] = False
    video_aspect_ratio: Optional[str] = "9:16"
    product_price: Optional[str] = None
    video_provider: Optional[str] = "builtin"
    video_api_key: Optional[str] = None
    video_motion_style: Optional[str] = "trending_cinematic"
    video_auto_prompt: Optional[bool] = True
    vton_enabled: Optional[bool] = False
    brand_badge_text: Optional[str] = None
    watermark_position: Optional[str] = "auto"



class RewriteRequest(BaseModel):
    text: str
    prompt: str
    system_prompt: Optional[str] = None
    mode: Literal["news", "product"] = "news"
    project_id: Optional[str] = None  # Если указан, используем AiKeyManager


class ProjectCreateRequest(BaseModel):
    name: str
    donor_channel_id: str          # @username или числовой ID канала-донора
    target_channel_id: str         # куда публиковать
    rewrite_prompt: Optional[str] = None
    rewrite_enabled: bool = True
    remove_links: bool = True
    use_original_on_error: bool = False
    duplicate_threshold: float = 0.85
    check_interval: int = 60       # секунды
    vton_enabled: bool = False     # Виртуальная примерка на фирменную модель
    pricing_enabled: bool = False
    pricing_wholesale_pct: float = 10.0
    pricing_drop_pct: float = 30.0
    pricing_retail_pct: float = 50.0
    pricing_currency: str = "₽"
    # AI провайдер
    ai_provider: str = "platform"  # "platform" | "own_gemini" | "own_openrouter"
    ai_api_key: Optional[str] = None  # Приходит в plaintext, шифруется на сервере


class ProjectUpdateRequest(BaseModel):
    name: Optional[str] = None
    donor_channel_id: Optional[str] = None
    target_channel_id: Optional[str] = None
    rewrite_prompt: Optional[str] = None
    rewrite_enabled: Optional[bool] = None
    remove_links: Optional[bool] = None
    use_original_on_error: Optional[bool] = None
    duplicate_threshold: Optional[float] = None
    check_interval: Optional[int] = None
    vton_enabled: Optional[bool] = None  # Виртуальная примерка на фирменную модель
    pricing_enabled: Optional[bool] = None
    pricing_wholesale_pct: Optional[float] = None
    pricing_drop_pct: Optional[float] = None
    pricing_retail_pct: Optional[float] = None
    pricing_currency: Optional[str] = None
    # AI провайдер
    ai_provider: Optional[str] = None  # "platform" | "own_gemini" | "own_openrouter"
    ai_api_key: Optional[str] = None   # plaintext, шифруется на сервере


def _project_to_dict(project: Project, donor_channel_id: str = "") -> dict:
    """Сериализует Project ORM в JSON-совместимый словарь."""
    return {
        "id": project.id,
        "name": project.name,
        "donor_channel_id": donor_channel_id,
        "target_channel_id": project.target_channel_id,
        "rewrite_enabled": project.rewrite_enabled,
        "rewrite_prompt": project.rewrite_prompt,
        "remove_links": project.remove_links,
        "use_original_on_error": getattr(project, "use_original_on_error", False),
        "duplicate_threshold": project.duplicate_threshold,
        "check_interval": project.check_interval,
        "vton_enabled": getattr(project, "vton_enabled", False),
        "ai_provider": getattr(project, "ai_provider", "platform"),
        "has_own_ai_key": bool(getattr(project, "ai_api_key_encrypted", None)),  # не возвращаем сам ключ
        "pricing_enabled": project.pricing_enabled,
        "pricing_wholesale_pct": project.pricing_wholesale_pct,
        "pricing_drop_pct": project.pricing_drop_pct,
        "pricing_retail_pct": project.pricing_retail_pct,
        "pricing_currency": project.pricing_currency,
        "is_active": project.is_active,
        "created_at": project.created_at.isoformat() if project.created_at else None,
        "updated_at": project.updated_at.isoformat() if project.updated_at else None,
    }


# ============================================================
# Служебные endpoints
# ============================================================

# ============================================================
# Служебные endpoints
# ============================================================

@app.get("/status")
async def status(
    access_token: Optional[str] = Cookie(default=None),
    authorization: Optional[str] = Header(default=None),
):
    # Статус строится по JWT-cookie или Authorization header
    try:
        current_user = await get_current_user(access_token, authorization)
    except HTTPException:
        current_user = None
    if current_user and await user_clients.is_authorized(current_user):
        return {
            "status": "authenticated",
            "user": current_user.username or current_user.full_name or current_user.phone_number,
            "user_details": {
                "id": current_user.id,
                "phone_number": current_user.phone_number,
                "telegram_user_id": current_user.telegram_user_id,
                "username": current_user.username,
                "full_name": current_user.full_name,
                "subscription_tier": current_user.subscription_tier,
                "is_admin": current_user.is_admin,
                "total_posts_processed": current_user.total_posts_processed,
            }
        }
    return {"status": "unauthorized"}


@app.get("/api/me")
async def get_current_user_profile(
    response: Response,
    current_user: User = Depends(get_current_user),
    access_token: Optional[str] = Cookie(default=None)
):
    if not access_token and current_user:
        token = create_access_token(current_user.id, current_user.phone_number)
        response.set_cookie(
            key=COOKIE_NAME,
            value=token,
            httponly=True,
            samesite="lax",
            max_age=COOKIE_MAX_AGE,
            secure=os.getenv("COOKIE_SECURE", "false").lower() in ("1", "true", "yes"),
        )
    return {
        "id": current_user.id,
        "phone_number": current_user.phone_number,
        "telegram_user_id": current_user.telegram_user_id,
        "username": current_user.username,
        "full_name": current_user.full_name,
        "is_admin": current_user.is_admin,
        "subscription_tier": current_user.subscription_tier,
        "total_posts_processed": current_user.total_posts_processed,
        "total_time_saved_minutes": current_user.total_time_saved_minutes,
        "created_at": current_user.created_at.isoformat() if current_user.created_at else None,
        "last_login_at": current_user.last_login_at.isoformat() if current_user.last_login_at else None,
    }


@app.get("/health")
async def health():
    from database.session import async_session
    active_count = 0
    try:
        async with async_session() as s:
            from sqlalchemy import func as sa_func
            r = await s.execute(sa_func.count().select_from(Project).where(Project.is_active == True))
            active_count = r.scalar() or 0
    except Exception:
        pass
    return {
        "status": "ok",
        "telegram_authorized": await tg_manager.is_authorized(),
        "user_clients_connected": len(user_clients._clients),
        "gemini_configured": bool(GEMINI_API_KEY),
        "active_monitors": active_count,
    }


# ============================================================
# Авторизация Telegram
# ============================================================

@app.post("/auth/request_code")
async def request_code(req: AuthCodeRequest, request: Request):
    retry = check_rate_limit(request)
    if retry:
        raise HTTPException(
            status_code=429,
            detail=f"Слишком много запросов кода. Попробуйте через {retry} секунд.",
            headers={"Retry-After": str(retry)},
        )
    try:
        return await tg_manager.request_code(req.api_id, req.api_hash, req.phone)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"request_code failed: {e}")
        raise HTTPException(status_code=500, detail=f"Ошибка Telegram: {e}")


@app.post("/auth/login")
async def login(req: LoginRequest, response: Response, request: Request):
    retry = check_rate_limit(request)
    if retry:
        raise HTTPException(
            status_code=429,
            detail=f"Слишком много попыток входа. Попробуйте через {retry} секунд.",
            headers={"Retry-After": str(retry)},
        )
    try:
        result = await tg_manager.sign_in(req.phone, req.code, req.password)
        me_info = result.get("me") or {}

        # Регистрация / обновление профиля в БД
        from database.session import get_or_create_user
        db_user = await get_or_create_user(
            phone_number=me_info.get("phone_number") or req.phone,
            telegram_user_id=me_info.get("telegram_user_id"),
            username=me_info.get("username"),
            full_name=me_info.get("full_name"),
            tg_session_string=me_info.get("session_string"),
            tg_api_id=me_info.get("api_id"),
            tg_api_hash=me_info.get("api_hash"),
        )
        if not db_user.is_active:
            raise HTTPException(401, "Пользователь деактивирован")

        # Выдаём JWT в httpOnly cookie — JS не имеет к нему доступа
        # COOKIE_SECURE=true в проде за HTTPS, иначе браузер не примет cookie по http
        token = create_access_token(db_user.id, db_user.phone_number)
        response.set_cookie(
            key=COOKIE_NAME,
            value=token,
            httponly=True,
            samesite="lax",
            max_age=COOKIE_MAX_AGE,
            secure=os.getenv("COOKIE_SECURE", "false").lower() in ("1", "true", "yes"),
        )

        # Кладём сессию в кэш per-user клиентов — без обращения к global tg_manager
        await user_clients.register_session(
            db_user.id,
            me_info.get("session_string"),
            me_info.get("api_id"),
            me_info.get("api_hash"),
        )

        await _restart_listeners()

        return {
            "status": "authenticated",
            "user": db_user.username or db_user.full_name or db_user.phone_number,
            "user_id": db_user.id,
            "subscription_tier": db_user.subscription_tier,
            "is_admin": db_user.is_admin,
        }
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"login failed: {e}")
        raise HTTPException(status_code=500, detail=f"Ошибка входа: {e}")


@app.post("/auth/quick_login")
async def quick_login(req: QuickLoginRequest, response: Response, request: Request):
    retry = check_rate_limit(request)
    if retry:
        raise HTTPException(429, "Слишком много попыток входа", headers={"Retry-After": str(retry)})
    try:
        digits = normalize_phone(req.phone)
    except ValueError:
        raise HTTPException(401, "Неверный номер телефона или PIN-код")
    retry = check_rate_limit(request, identity=f"phone:{digits}")
    if retry:
        raise HTTPException(429, "Слишком много попыток входа", headers={"Retry-After": str(retry)})

    from database.session import async_session
    from sqlalchemy import or_
    async with async_session() as session:
        result = await session.execute(select(User).where(or_(
            User.phone_number == req.phone.strip(),
            User.phone_number == f"+{digits}",
            User.phone_number == digits,
        )))
        matches = result.scalars().all()
        user = matches[0] if len(matches) == 1 else None
        if not user or not user.is_active or not await asyncio.to_thread(verify_pin, req.pin, user.pin_hash):
            raise HTTPException(401, "Неверный номер телефона или PIN-код")
        from datetime import datetime
        user.last_login_at = datetime.utcnow()
        await session.commit()
        token = create_access_token(user.id, user.phone_number)
        response.set_cookie(
            key=COOKIE_NAME, value=token, httponly=True, samesite="lax",
            max_age=COOKIE_MAX_AGE,
            secure=os.getenv("COOKIE_SECURE", "false").lower() in ("1", "true", "yes"),
        )
        return {
            "status": "authenticated", "token": token,
            "user": user.username or user.full_name or user.phone_number,
            "phone": user.phone_number, "user_id": user.id,
            "subscription_tier": user.subscription_tier, "is_admin": user.is_admin,
        }


@app.get("/api/user/pin")
async def get_user_pin(current_user: User = Depends(get_current_user)):
    return {"pin_configured": bool(current_user.pin_hash)}


@app.post("/api/user/pin")
async def set_user_pin(data: dict, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    try:
        new_pin = validate_pin(str(data.get("pin_code") or "").strip())
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    # get_current_user returns a detached ORM instance: load the row in this session.
    user = await db.get(User, current_user.id)
    if not user or not user.is_active:
        raise HTTPException(401, "Пользователь не найден или деактивирован")
    user.pin_hash = await asyncio.to_thread(hash_pin, new_pin)
    user.pin_code = None
    await db.commit()
    return {"status": "ok", "pin_configured": True}


# ── СИНХРОНИЗАЦИЯ И АВТОНОМНОЕ ВЫПОЛНЕНИЕ ЗАДАЧ НА СЕРВЕРЕ (ПК ↔ ТЕЛЕФОН) ──────────────────────
from core.task_manager import task_managers

BACKGROUND_BATCH_WORKERS: Dict[str, asyncio.Task] = {}


async def restore_store_jobs():
    for job in await recovery.recoverable(recovery_db):
        uid = job.owner
        if uid in BACKGROUND_BATCH_WORKERS:
            continue
        manager = task_managers.for_user(uid)
        manager.start(module="store", targets=job.settings.get("targets", []))
        for receipt in await recovery.unconfirmed(recovery_db, uid):
            manager.add_log("Проверьте отправку", "", "error", {
                "donor": receipt["source"], "id": receipt["id"],
                "detail": f'{receipt["target"]}: нет подтверждения. Автоповтор отключён.'})
        BACKGROUND_BATCH_WORKERS[uid] = asyncio.create_task(
            _run_autonomous_batch_worker(uid, job.settings, job))
        logger.info("Resuming store monitor for %s", uid)


async def _run_autonomous_batch_worker(user_id: str, payload: dict, job=None):
    """
    Полностью автономный фоновый воркер парсинга на сервере.
    Работает независимо от браузера: можно закрыть вкладку, выйти с сайта или выключить телефон —
    сервер продолжит парсить все N постов с интервалом и при необходимости перейдёт в живой мониторинг!
    """
    manager = task_managers.for_user(user_id)
    module = payload.get("module", "store")
    donors_raw = payload.get("donors") or ([payload.get("donor")] if payload.get("donor") else [])
    donors = [clean_channel_identifier(d) for d in donors_raw if d and str(d).strip()]
    targets = [clean_channel_identifier(t) for t in (payload.get("targets") or []) if t and str(t).strip()]
    limit = int(payload.get("limit") or payload.get("total") or 5)
    interval_seconds = int(payload.get("interval_seconds") or 0)
    custom_prompt = (payload.get("prompt") or "").strip()
    filter_ads = bool(payload.get("filter_ads", True))
    download_photos = bool(payload.get("download_photos", True))
    create_articles = bool(payload.get("create_articles", True)) if module == "store" else False
    sync_to_miniapp = bool(payload.get("sync_to_miniapp", False)) if module == "store" else False
    article_prefix = (payload.get("article_prefix") or "ART").strip()
    live_monitoring = bool(payload.get("live_monitoring", False))

    # Ценообразование для магазина
    currency = payload.get("currency", "₽")

    # Медиа / AI HD Upscale & Очистка / Видео
    vton_enabled = bool(payload.get("vton_enabled", False))
    brand_badge_text = payload.get("brand_badge_text") or None
    watermark_position = payload.get("watermark_position") or "auto"
    enable_video_gen = bool(payload.get("enable_video_gen", False))
    video_aspect_ratio = payload.get("video_aspect_ratio") or "9:16"
    video_provider = payload.get("video_provider") or "builtin"
    video_api_key = payload.get("video_api_key") or None
    video_motion_style = payload.get("video_motion_style") or "trending_cinematic"

    try:
        from database.session import async_session
        async with async_session() as db:
            user = await db.get(User, user_id)
            if not user or not user.is_active:
                manager.update_state({"is_running": False, "status_message": "❌ Пользователь не найден"})
                return

        if not donors or not targets:
            manager.update_state({"is_running": False, "status_message": "❌ Не указаны доноры или целевые каналы"})
            return

        donors, targets = unique_channels(donors), unique_channels(targets)
        donor_clean = donors[0]
        manager.update_state({
            "is_running": True,
            "module": module,
            "donor": donor_clean,
            "targets": targets,
            "current": 0,
            "total": limit,
            "countdown_sec": 0,
            "status_message": f"Загрузка {limit} постов из канала {donor_clean}...",
        })

        # Keep each post paired with its own donor for media, dedup and orders.
        sources = list(dict.fromkeys(donors)) if module == "store" else [donor_clean]
        messages, cursors = [], {}
        store_live = module == "store" and live_monitoring
        if store_live:
            client = await user_clients.get_client(user)
        if job and job.cursors:
            cursors = dict(job.cursors)
            messages = job.pending[job.position:]
        else:
            for source in sources:
                if store_live:
                    batch, cursors[source] = await snapshot(client, source, limit)
                else:
                    batch = await batch_fetch(FetchRequest(channel=source, limit=limit), user, None)
                messages.extend((source, post) for post in batch)
            if job:
                await recovery.save_page(recovery_db, job, cursors, messages)
        total_msgs = len(messages)
        manager.update_state({"total": total_msgs})

        # Получаем username бота заказов
        bot_username = ""
        try:
            async with async_session() as db:
                cfg_res = await db.execute(select(OrderBotConfig).limit(1))
                cfg_obj = cfg_res.scalar_one_or_none()
                if cfg_obj and cfg_obj.bot_username:
                    bot_username = cfg_obj.bot_username.replace("@", "").strip()
        except Exception:
            pass

        # 2. Последовательный цикл по каждому посту (выполняется на сервере!)
        from core.donor_sanitizer import sanitize_donor_text
        p_req = PriceSettings.model_validate(payload) if module == "store" else None
        skipped_prices = 0

        async def message_stream():
            nonlocal total_msgs
            for item in messages:
                yield item
                if job:
                    await recovery.advance(recovery_db, job)
            if not store_live:
                return
            # Reuse the store worker, including card settings, instead of creating
            # a generic project that drops all markups after the first batch.
            async def fetch_latest(channel, cursor):
                posts, end = await new_posts(client, channel, cursor)
                if job and end > cursor:
                    await recovery.save_page(recovery_db, job, {**cursors, channel: end},
                                             [(channel, post) for post in posts])
                return posts, end
            async for item in follow(sources, messages, fetch_latest, manager,
                                     max(60, interval_seconds), cursors=cursors):
                total_msgs += 1
                manager.update_state({"total": total_msgs})
                yield item
                if job:
                    await recovery.advance(recovery_db, job)

        i = -1
        async for donor_clean, msg in message_stream():
            if manager.get_state()["should_stop"]:
                break
            i += 1
            manager.update_state({"donor": donor_clean})
            raw_text = msg.get("text") or ""
            msg_id = msg.get("id")
            item_label = "Товар" if module == "store" else "Пост"

            pending_targets = []
            for target in targets:
                key = delivery_key(user.id, target, donor_clean, msg_id)
                status = "sent" if key in PUBLISHED_POST_KEYS else await recovery.delivery_state(recovery_db, key)
                if status == "unknown":
                    manager.add_log(item_label, raw_text, "error", {"id": msg_id, "donor": donor_clean,
                                    "detail": f"{target}: нет подтверждения Telegram. Проверьте канал вручную."})
                elif not status:
                    pending_targets.append(target)
            if not pending_targets:
                continue

            # Фильтр рекламы
            if filter_ads and any(w in raw_text.lower() for w in ("реклама", "подпишись")):
                manager.add_log(
                    f"{item_label} #{i + 1}",
                    raw_text,
                    "skipped_ad",
                    {"id": msg_id, "donor": donor_clean, "detail": "Пропущен (реклама)"}
                )
                continue

            manager.update_state({
                "current": i + 1,
                "countdown_sec": 0,
                "status_message": f"Обработка {item_label.lower()}а {i + 1} из {total_msgs} — AI рерайт и подготовка..."
            })

            if manager.get_state()["should_stop"]:
                break

            # Расчёт цен для интернет-магазина
            calculated = calc_prices(raw_text, p_req) if module == "store" else {}
            clean_input = sanitize_donor_text(raw_text, allowed_bot=bot_username)
            if p_req:
                if not calculated:
                    skipped_prices += 1
                    manager.add_log(f"Товар #{i + 1}", raw_text, "skipped",
                                    {"id": msg_id, "donor": donor_clean, "detail": "Цена отсутствует или неоднозначна"})
                    continue
            processed_text = clean_input

            if job and job.prepared:
                processed_text = job.prepared["text"]
                article_code = job.prepared["article"]
            else:
                # Формируем промпт для AI рерайта
                anti_donor_rules = (
                    "СТРОЖАЙШИЙ ЗАПРЕТ НА ДАННЫЕ И КОНТАКТЫ ДОНОРА:\n"
                    "1. Удали любые номера телефонов, ссылки, чужие аккаунты (@...) и контакты менеджеров.\n"
                    "2. Удали названия рынков, корпусов, линий и павильонов (Садовод, ТЯК, Люблино и т.д.).\n"
                    "3. Верни ТОЛЬКО готовый текст поста от первого лица нашего магазина без вступлений."
                )

                if module == "store":
                    try:
                        processed_text = await prepare_card(raw_text, p_req, calculated,
                                                            store_editor(custom_prompt, user))
                    except UnsafeCard as exc:
                        manager.add_log(f"Товар #{i + 1}", raw_text, "skipped",
                                        {"id": msg_id, "donor": donor_clean, "detail": str(exc)})
                        continue
                else:
                    base_p = custom_prompt or "Перепиши этот пост для Telegram-канала. Сделай его ярким, вовлекающим и уникальным."
                    try:
                        async with async_session() as db:
                            rw_res = await ai_rewrite(RewriteRequest(
                                text=clean_input, prompt=f"{base_p}\n\n{anti_donor_rules}", mode="news"), db, user)
                            if rw_res and rw_res.get("rewritten_text"):
                                processed_text = sanitize_donor_text(rw_res["rewritten_text"], allowed_bot=bot_username)
                    except Exception as ai_err:
                        logger.warning(f"[AutonomousWorker] AI rewrite fallback for post {msg_id}: {type(ai_err).__name__}")

                if manager.get_state()["should_stop"]:
                    break

                # Создание артикула (для магазина)
                article_code = ""
                if module == "store" and create_articles:
                    try:
                        async with async_session() as db:
                            art_res = await create_article(
                                ArticleCreateRequest(
                                    title=processed_text.split("\n")[0][:120] or f"Товар #{i + 1}",
                                    description=processed_text,
                                    original_text=raw_text,
                                    price=f"{calculated['retail']} {currency}" if calculated.get("retail") else None,
                                    wholesale_price=f"{calculated['wholesale']} {currency}" if calculated.get("wholesale") else None,
                                    drop_price=f"{calculated['drop']} {currency}" if calculated.get("drop") else None,
                                    currency=currency,
                                    source_channel=donor_clean,
                                    target_channel=targets[0],
                                    category=card_category(raw_text) or "Товар",
                                    article_prefix=article_prefix or "ART",
                                    source_msg_id=msg_id,
                                ),
                                db,
                                user
                            )
                            article_code = art_res.get("article_code") or ""
                    except Exception as art_err:
                        logger.warning(f"[AutonomousWorker] Failed to create article: {art_err}")
                    if not article_code:
                        manager.add_log(item_label, raw_text, "error", {"id": msg_id, "donor": donor_clean,
                                        "detail": "Не удалось создать артикул. Публикация отменена."})
                        continue

                if article_code:
                    processed_text += f"\n\n🏷️ **Артикул:** `{article_code}`"
                    if bot_username:
                        processed_text += f"\n👉 [🛒 Чтобы заказать — нажмите сюда](https://t.me/{bot_username}?start={article_code})"

                if job:
                    await recovery.write(recovery_db, job, prepared={"text": processed_text, "article": article_code})

            if manager.get_state()["should_stop"]:
                break

            # Отправка во все целевые каналы
            last_media_count = 0
            is_skipped = False
            skip_detail = "Пропущен (дубликат)"
            publish_success = False
            sent_targets = []

            for target in pending_targets:
                if manager.get_state()["should_stop"]:
                    break
                manager.update_state({
                    "status_message": f"Публикация {item_label.lower()}а {i + 1}/{total_msgs} в канал {target}..."
                })
                try:
                    send_req = SendRequest(
                        destination=target,
                        text=processed_text,
                        source_channel=donor_clean,
                        msg_id=msg_id,
                        download_media=download_photos,
                        article_code=article_code or None,
                        bot_username=bot_username or None,
                        generate_video=enable_video_gen,
                        video_aspect_ratio=video_aspect_ratio,
                        product_price=f"{calculated['retail']} {currency}" if calculated.get("retail") else None,
                        video_provider=video_provider,
                        video_api_key=video_api_key,
                        video_motion_style=video_motion_style,
                        video_auto_prompt=True,
                        vton_enabled=vton_enabled,
                        brand_badge_text=brand_badge_text,
                        watermark_position=watermark_position,
                    )
                    send_res = await batch_send(send_req, user, None)
                    if send_res and send_res.get("status") == "skipped":
                        is_skipped = True
                        skip_detail = send_res.get("detail") or "Пропущен (дубликат)"
                    elif send_res:
                        publish_success = True
                        sent_targets.append(target)
                        last_media_count = send_res.get("media_count") or (1 if send_res.get("has_media") else 0)
                except Exception as send_err:
                    logger.warning(f"[AutonomousWorker] Failed sending to {target}: {send_err}")
                    manager.add_log(item_label, raw_text, "error", {"id": msg_id, "donor": donor_clean,
                                    "detail": f"{target}: отправка не подтверждена. Проверьте канал перед повтором."})

            if manager.get_state()["should_stop"]:
                break

            if is_skipped and not publish_success:
                manager.add_log(
                    f"{item_label} #{i + 1}",
                    raw_text,
                    "skipped_duplicate",
                    {"id": msg_id, "donor": donor_clean, "detail": skip_detail}
                )
                continue

            if not publish_success:
                manager.add_log(item_label, raw_text, "error", {"id": msg_id, "donor": donor_clean,
                                "detail": "Не удалось опубликовать товар"})
                continue

            # Синхронизация с Mini App
            if module == "store" and sync_to_miniapp and publish_success:
                try:
                    from database.models import MiniAppPost
                    async with async_session() as db:
                        for destination in sent_targets:
                            db.add(MiniAppPost(
                                title=processed_text.split("\n")[0][:120] or f"Товар #{i + 1}",
                                text=processed_text,
                                price=f"{calculated['retail']} {currency}" if calculated.get("retail") else None,
                                source_channel=donor_clean,
                                target_channel=destination,
                                category=card_category(raw_text) or "Store",
                                media_urls=[]
                            ))
                        await db.commit()
                except Exception as ma_err:
                    logger.warning(f"[AutonomousWorker] MiniApp sync error: {ma_err}")

            prices_log = None
            if calculated and calculated.get("retail"):
                prices_log = {
                    "opt": calculated.get("wholesale") or calculated.get("retail"),
                    "drop": calculated.get("drop") or calculated.get("retail"),
                    "retail": calculated.get("retail"),
                }

            manager.add_log(
                f"{item_label} #{i + 1}",
                raw_text,
                "published",
                {
                    "id": msg_id, "donor": donor_clean,
                    "original": raw_text,
                    "processed": processed_text,
                    "prices": prices_log,
                    "mediaCount": last_media_count,
                }
            )

            # Обратный отсчёт паузы между постами на сервере
            if interval_seconds > 0 and (i < total_msgs - 1 or store_live):
                for sec in range(interval_seconds, 0, -1):
                    if manager.get_state()["should_stop"]:
                        break
                    mins, rem_s = divmod(sec, 60)
                    fmt_time = f"{mins} мин {rem_s:02d} сек" if mins > 0 else f"{rem_s} сек"
                    manager.update_state({
                        "current": i + 1,
                        "countdown_sec": sec,
                        "status_message": f"Опубликовано {i + 1}/{total_msgs}. Пауза до следующего поста: {fmt_time}"
                    })
                    await asyncio.sleep(1)

            if manager.get_state()["should_stop"]:
                break

        # 3. Переход в живой мониторинг или завершение
        if not manager.get_state()["should_stop"] and live_monitoring and not store_live:
            try:
                async with async_session() as db:
                    proj_req = ProjectCreateRequest(
                        name=f"{'Магазин' if module == 'store' else 'Парсер'}: {donor_clean} ➔ {', '.join(targets)}",
                        donor_channel_id=donor_clean,
                        target_channel_id=", ".join(targets),
                        rewrite_enabled=True,
                        rewrite_prompt=custom_prompt or "Стильное продающее описание товара",
                        remove_links=True,
                        vton_enabled=vton_enabled,
                        check_interval=max(60, interval_seconds),
                    )
                    proj_dict = await create_project(proj_req, db, user)
                    if proj_dict and proj_dict.get("id"):
                        await start_project(proj_dict["id"], db, user)
            except Exception as lm_err:
                logger.warning(f"[AutonomousWorker] Could not start live monitoring project: {lm_err}")

            manager.update_state({
                "is_running": True,
                "is_live_monitoring": True,
                "countdown_sec": 0,
                "status_message": f"✅ Пакетный импорт {total_msgs} постов завершён! Включён ЖИВОЙ АВТО-МОНИТОРИНГ для {', '.join(targets)}..."
            })
        elif not manager.get_state()["should_stop"]:
            manager.update_state({
                "is_running": False,
                "is_live_monitoring": False,
                "countdown_sec": 0,
                "status_message": f"Обработано {total_msgs}. Пропущено по цене: {skipped_prices}. Каналы: {', '.join(targets)}!"
            })

    except asyncio.CancelledError:
        manager.update_state({
            "is_running": False,
            "is_live_monitoring": False,
            "countdown_sec": 0,
            "status_message": "⏹ Процесс переноса остановлен"
        })
    except Exception as exc:
        logger.error(f"[AutonomousWorker] Error for user {user_id}: {exc}")
        if not manager.get_state()["should_stop"]:
            manager.update_state({
                "is_running": False,
                "is_live_monitoring": False,
                "countdown_sec": 0,
                "status_message": f"Ошибка переноса: {exc}"
            })
    finally:
        if BACKGROUND_BATCH_WORKERS.get(str(user_id)) is asyncio.current_task():
            BACKGROUND_BATCH_WORKERS.pop(str(user_id), None)


class StorePreview(PriceSettings):
    source: str = Field(min_length=1, max_length=4096)
    body: Optional[str] = Field(default=None, max_length=8192)


@app.post("/api/store/preview")
async def store_preview(req: StorePreview, current_user: User = Depends(get_current_user)):
    # No AI calls, article creation, downloads or Telegram requests.
    amounts = calc_prices(req.source, req)
    if not amounts:
        return {"error": "Цена отсутствует или неоднозначна. Публикация будет пропущена."}
    try:
        text = checked_card(source_body(req.source, req.card), req.source, req, amounts, req.body)
    except UnsafeCard as exc:
        return {"error": str(exc)}
    return {"text": text,
            "base": base_price(req.source, req.currency), "prices": amounts}


@app.get("/api/tasks/status")
async def get_tasks_status(current_user: User = Depends(get_current_user)):
    """Получает статус текущей активной задачи парсинга (для телефона и ПК)."""
    state = task_managers.for_user(current_user.id).get_state()
    if not state["is_running"]:
        state["unconfirmed"] = await recovery.unconfirmed(recovery_db, str(current_user.id))
    return state


@app.post("/api/tasks/start")
async def start_tasks(data: dict = None, current_user: User = Depends(get_current_user)):
    from core.product_parser import start_lock
    async with start_lock:
        return await _start_tasks(data, current_user)


async def _start_tasks(data: dict = None, current_user: User = Depends(get_current_user)):
    """
    Запускает автономную задачу парсинга на сервере (или сбрасывает флаг остановки).
    Если передан run_on_server=True, задача выполняется полностью в фоне на сервере!
    """
    from core.product_parser import workers
    uid = str(current_user.id)
    if uid in workers:
        raise HTTPException(409, "Сначала остановите или дождитесь фонового переноса фото.")

    if data and data.get("module", "store") == "store" and data.get("run_on_server"):
        try:
            PriceSettings.model_validate(data)
        except ValidationError:
            raise HTTPException(422, "Проверьте наценки, валюту и порядок порогов.")
    old_worker = BACKGROUND_BATCH_WORKERS.get(uid)
    if old_worker and not old_worker.done():
        raise HTTPException(409, "Сначала остановите активное задание.")

    payload = data or {}
    task_manager = task_managers.for_user(current_user.id)
    donors_list = payload.get("donors") or ([payload.get("donor")] if payload.get("donor") else [])
    donor_first = donors_list[0] if donors_list else ""
    total_limit = int(payload.get("limit") or payload.get("total") or 0)

    if payload.get("run_on_server") and (not donors_list or not payload.get("targets")):
        raise HTTPException(422, "Укажите источники и целевые каналы.")
    job = await recovery.configure(recovery_db, uid, payload)
    task_manager.start(
        module=payload.get("module", "store"),
        donor=donor_first,
        targets=payload.get("targets", []),
        total=total_limit
    )

    if payload.get("run_on_server"):
        worker_task = asyncio.create_task(_run_autonomous_batch_worker(uid, payload, job))
        BACKGROUND_BATCH_WORKERS[uid] = worker_task
        logger.info(f"[TaskManager] Autonomous server batch worker started for user {current_user.phone_number} (module: {payload.get('module')}, limit: {total_limit})")
    else:
        logger.info(f"[TaskManager] Task started for user {current_user.phone_number} (module: {payload.get('module')})")

    return {"status": "started", "state": task_manager.get_state()}


@app.post("/api/tasks/sync")
async def sync_tasks_status(data: dict, current_user: User = Depends(get_current_user)):
    """Синхронизирует состояние выполнения задачи с сервером."""
    from core.product_parser import workers
    uid = str(current_user.id)
    if uid not in workers and uid not in BACKGROUND_BATCH_WORKERS:
        task_managers.for_user(current_user.id).update_state(data)
    return {"status": "synced"}


@app.post("/api/tasks/stop")
async def stop_tasks(current_user: User = Depends(get_current_user)):
    from core.product_parser import start_lock
    async with start_lock:
        return await _stop_tasks(current_user)


async def _stop_tasks(current_user: User = Depends(get_current_user)):
    """Мгновенно останавливает активную задачу с любого устройства (ПК или телефон)."""
    uid = str(current_user.id)
    task_manager = task_managers.for_user(current_user.id)
    task_manager.stop()
    bg_worker = BACKGROUND_BATCH_WORKERS.pop(uid, None)
    if bg_worker and not bg_worker.done():
        bg_worker.cancel()
        await asyncio.gather(bg_worker, return_exceptions=True)
    await recovery.configure(recovery_db, uid)
    logger.info(f"[TaskManager] Task stopped by user {current_user.phone_number}")
    return {"status": "stopped", "state": task_manager.get_state()}


@app.post("/auth/logout")
async def logout(
    response: Response,
    access_token: Optional[str] = Cookie(default=None),
    authorization: Optional[str] = Header(default=None),
):
    # Стираем cookie + отключаем Telegram-клиента ТОЛЬКО этого пользователя.
    # Глобальная системная сессия (для бота заказов) не трогается.
    response.delete_cookie(key=COOKIE_NAME, samesite="lax")
    try:
        current_user = await get_current_user(access_token, authorization)
        await stop_tasks(current_user)
        await user_clients.disconnect_user(current_user.id)
    except HTTPException:
        pass
    await _restart_listeners()
    return {"status": "logged_out"}


def clean_channel_identifier(channel_str: str) -> str:
    """Очищает любой ввод канала в чистый идентификатор, который понимает Telethon."""
    if not channel_str:
        return ""
    s = channel_str.strip()
    if s.startswith("@http://") or s.startswith("@https://") or s.startswith("@t.me/"):
        s = s[1:]
    if "t.me/" in s:
        parts = s.split("t.me/")[-1].strip("/")
        if not (parts.startswith("c/") or parts.startswith("+") or parts.startswith("joinchat/")):
            username = parts.split("/")[0].split("?")[0]
            return f"@{username}"
        return s
    if not s.startswith("@") and not s.startswith("-") and not s.isdigit():
        return f"@{s}"
    return s


# ============================================================
# ДЕДУПЛИКАЦИЯ: Память опубликованных постов
# ============================================================

SEND_LOCKS = [asyncio.Lock() for _ in range(128)]
PUBLISHED_POST_KEYS = set()
PUBLISHED_TEXT_HASHES = set()  # Хэши текстов
PUBLISHED_IMAGE_HASHES: List[dict] = []  # [{"time": datetime, "hash": ImageHash, "key": str}]

def get_simple_hash(text: str) -> str:
    """Генерирует MD5 хеш очищенного текста для обнаружения повторных постов."""
    import hashlib, re
    if not text:
        return ""
    clean = re.sub(r'\s+', '', text.lower())
    return hashlib.md5(clean.encode('utf-8')).hexdigest()


def is_visual_duplicate(image_path: str, max_age_hours: int = 24, max_distance: int = 8, *, scope) -> bool:
    """
    Проверяет, выкладывалось ли визуально идентичное фото за последние 24 часа.
    Использует dhash/phash через ImageHash.
    """
    if not os.path.exists(image_path):
        return False
    # Проверяем только графические файлы
    ext = os.path.splitext(image_path)[1].lower()
    if ext not in ['.jpg', '.jpeg', '.png', '.webp']:
        return False
    try:
        import imagehash
        from PIL import Image
        from datetime import datetime, timedelta

        with Image.open(image_path) as img:
            new_hash = imagehash.phash(img)

        now = datetime.utcnow()
        cutoff = now - timedelta(hours=max_age_hours)

        global PUBLISHED_IMAGE_HASHES
        PUBLISHED_IMAGE_HASHES = [item for item in PUBLISHED_IMAGE_HASHES if item["time"] > cutoff]

        for item in PUBLISHED_IMAGE_HASHES:
            if item["scope"] != scope:
                continue
            distance = new_hash - item["hash"]
            if distance <= max_distance:
                logger.info(f"[Visual Deduplication] Duplicate photo detected! Distance {distance} <= {max_distance} (key: {item.get('key')})")
                return True
        return False
    except Exception as e:
        logger.warning(f"[Visual Deduplication] Could not process image {image_path}: {e}")
        return False


def register_image_hash(image_path: str, key: str = "", *, scope):
    """Регистрирует хэш фото в глобальной памяти за последние 24 часа."""
    if not os.path.exists(image_path):
        return
    ext = os.path.splitext(image_path)[1].lower()
    if ext not in ['.jpg', '.jpeg', '.png', '.webp']:
        return
    try:
        import imagehash
        from PIL import Image
        from datetime import datetime

        with Image.open(image_path) as img:
            h = imagehash.phash(img)
        PUBLISHED_IMAGE_HASHES.append({"time": datetime.utcnow(), "hash": h, "key": key, "scope": scope})
        logger.info(f"[Visual Deduplication] Registered photo hash for key: {key}")
    except Exception as e:
        logger.warning(f"[Visual Deduplication] Failed to register image hash for {image_path}: {e}")



# ============================================================
# Batch операции с каналами
# ============================================================

@app.post("/batch/fetch")
async def batch_fetch(req: FetchRequest, current_user: User = Depends(get_current_user), request: Request = None):
    retry = check_rate_limit(request)
    if retry:
        raise HTTPException(status_code=429, detail=f"Слишком много запросов. Подождите {retry}с.", headers={"Retry-After": str(retry)})
    try:
        client = await user_clients.get_client(current_user)
    except ValueError as e:
        raise HTTPException(status_code=401, detail=str(e))
    try:
        clean_target = clean_channel_identifier(req.channel)
        entity = await client.get_entity(clean_target)

        # Сканируем сообщения канала (с запасом для склейки фото + текст)
        scan_limit = max(req.limit * 12, 100)
        raw_msgs = []
        async for msg in client.iter_messages(entity, limit=scan_limit):
            raw_msgs.append(msg)

        # Сортируем по ID по возрастанию (хронологический порядок: старые -> новые)
        raw_msgs.sort(key=lambda m: m.id)

        result = collect_posts(raw_msgs, clean_target)

        # Сохраняем фото последнего запарсенного поста для примерки
        try:
            for m in reversed(raw_msgs):
                if m.photo:
                    temp_dl = os.path.join(os.getcwd(), "temp_media", f"tmp_batch_{m.id}.jpg")
                    dl = await client.download_media(m, file=temp_dl)
                    if dl and _is_valid_image_file(dl):
                        latest_pin = os.path.join(os.getcwd(), "temp_media", "latest_parsed_garment.jpg")
                        shutil.copy(dl, latest_pin)
                        try:
                            os.remove(dl)
                        except Exception:
                            pass
                        logger.info(f"[batch_fetch] Cached latest parsed garment photo from msg {m.id} to {latest_pin}")
                        break
        except Exception as p_err:
            logger.warning(f"[batch_fetch] Failed to cache latest garment: {p_err}")

        # Возвращаем от самых свежих к старым
        result.reverse()
        return result[:req.limit]
    except FloodWaitError as e:
        raise HTTPException(status_code=429, detail=f"Telegram ограничил запросы. Подождите {e.seconds} секунд.", headers={"Retry-After": str(e.seconds)})
    except Exception as e:
        logger.error(f"batch_fetch failed: {e}")
        err_str = str(e)
        if "UsernameInvalidError" in type(e).__name__ or "Nobody is using this username" in err_str:
            detail = f"Канал '{clean_target}' не существует в Telegram. Проверьте правильность написания юзернейма."
        elif "ChannelPrivateError" in type(e).__name__ or "private" in err_str.lower():
            detail = f"Канал '{clean_target}' является приватным. Для доступа аккаунт должен быть подписан на этот канал."
        elif "ChatAdminRequiredError" in type(e).__name__:
            detail = f"Недостаточно прав для чтения канала '{clean_target}'."
        else:
            detail = f"Не удалось прочитать канал '{clean_target}': {err_str}"
        raise HTTPException(status_code=400, detail=detail)


@app.post("/batch/send")
async def batch_send(req: SendRequest, current_user: User = Depends(get_current_user), request: Request = None):
    retry = check_rate_limit(request)
    if retry:
        raise HTTPException(status_code=429, detail=f"Слишком много запросов. Подождите {retry}с.", headers={"Retry-After": str(retry)})
    try:
        client = await user_clients.get_client(current_user)
    except ValueError as e:
        raise HTTPException(status_code=401, detail=str(e))
    dest = clean_channel_identifier(req.destination)
    scope = (str(current_user.id), channel_key(dest))
    async with SEND_LOCKS[hash(scope) % len(SEND_LOCKS)]:
        return await _send_once(req, client, scope)


async def _send_once(req, client, scope):
    scratch = None
    try:
        clean_dest = clean_channel_identifier(req.destination)
        clean_src = clean_channel_identifier(req.source_channel) if req.source_channel else ""
        
        # 🛡️ Абсолютная зачистка текста от телефонов, контактов и павильонов донора
        from core.donor_sanitizer import sanitize_donor_text
        req.text = sanitize_donor_text(req.text, allowed_bot=req.bot_username)

        # 1. Защита от дубликатов: Проверка по ID поста и хешу текста
        msg_key = delivery_key(scope[0], scope[1], clean_src, req.msg_id) if clean_src and req.msg_id else None
        digest = get_simple_hash(req.text)
        text_hash = (scope, digest) if digest else None

        if msg_key and msg_key in PUBLISHED_POST_KEYS:
            logger.info(f"[Deduplication] Skip duplicate post key: {msg_key}")
            return {"status": "skipped", "reason": "duplicate", "detail": "Пост с таким ID уже публиковался ранее"}

        if msg_key:
            state = await recovery.delivery_state(recovery_db, msg_key)
            if state == "sent":
                return {"status": "skipped", "reason": "duplicate", "detail": "Уже отправлено в этот канал"}
            if state == "unknown":
                raise ValueError("Нет подтверждения Telegram. Проверьте целевой канал перед повтором.")
        if text_hash and text_hash in PUBLISHED_TEXT_HASHES:
            logger.info(f"[Deduplication] Skip duplicate text hash")
            return {"status": "skipped", "reason": "duplicate", "detail": "Идентичный пост уже публиковался ранее"}

        # Подготовка кнопки Telegram (если передан бот и артикул)
        from telethon import Button
        buttons = None
        if req.bot_username and req.article_code:
            clean_bot = req.bot_username.lstrip('@')
            buttons = [Button.url(f"🛒 Заказать ({req.article_code})", f"https://t.me/{clean_bot}?start={req.article_code}")]

        # 2. Если переданы source_channel и msg_id, скачиваем медиа (полная поддержка альбомов/галерей!)
        if clean_src and req.msg_id and req.download_media:
            try:
                src_entity = await client.get_entity(clean_src)
                src_msg = await read_retry(client.get_messages, src_entity, ids=req.msg_id)
                if not src_msg:
                    raise ValueError("Исходное сообщение недоступно")
                if src_msg.media:
                    temp_dir = os.path.join(os.getcwd(), "temp_media")
                    os.makedirs(temp_dir, exist_ok=True)
                    scratch = tempfile.TemporaryDirectory(dir=temp_dir)
                    grouped_msgs = [src_msg]
                    gid = getattr(src_msg, "grouped_id", None)
                    if gid:
                        ids = list(range(max(1, src_msg.id - 15), src_msg.id + 16))
                        nearby = await read_retry(client.get_messages, src_entity, ids=ids)
                        grouped_msgs = sorted((m for m in nearby if m and getattr(m, "grouped_id", None) == gid),
                                              key=lambda m: m.id)
                        if not any(m.id == src_msg.id for m in grouped_msgs) or any(not m.media for m in grouped_msgs):
                            raise ValueError("Не удалось получить полный альбом")
                    media_files = []
                    for m in grouped_msgs:
                        path = await read_retry(client.download_media, m, file=scratch.name)
                        if not path or not os.path.isfile(path) or not os.path.getsize(path):
                            raise ValueError(f"Не удалось скачать файл {m.id}")
                        media_files.append(path)

                    if media_files:
                        supplier_keys = await asyncio.to_thread(image_keys, media_files) if req.article_code else []
                        try:
                            latest_pin = os.path.join(temp_dir, "latest_parsed_garment.jpg")
                            for mf in media_files:
                                if _is_valid_image_file(mf):
                                    shutil.copy(mf, latest_pin)
                                    break
                        except Exception:
                            pass
                        try:
                            # 🔍 ПРОВЕРКА НА ВИЗУАЛЬНЫЙ ДУБЛИКАТ ПО ФОТО (24 ЧАСА) (только для товаров магазина с артикулом)
                            if req.article_code:
                                is_photo_dup = False
                                for f_path in media_files:
                                    if is_visual_duplicate(f_path, max_age_hours=24, max_distance=8, scope=scope):
                                        is_photo_dup = True
                                        break

                                if is_photo_dup:
                                    logger.info(f"[Visual Deduplication] Skipping duplicate product photo for msg {req.msg_id}")
                                    return {
                                        "status": "skipped",
                                        "reason": "visual_duplicate",
                                        "detail": "Товар с аналогичным фото уже выкладывался за последние 24 часа"
                                    }

                            # 💎 AI HD Upscale & Очистка фото перед публикацией
                            if req.vton_enabled and media_files:
                                try:
                                    from core.vton_engine import vton_engine
                                    custom_badge = req.brand_badge_text.strip() if req.brand_badge_text and req.brand_badge_text.strip() else None
                                    pos = req.watermark_position or "auto"
                                    logger.info(f"[BatchSend] AI HD Upscale & Clean enabled for {clean_dest}. Processing {len(media_files)} photos...")
                                    media_files = await vton_engine.process_post_media(
                                        media_files,
                                        garment_description=req.text,
                                        brand_text=custom_badge,
                                        mode="hybrid" if custom_badge else "inpaint",
                                        position=pos
                                    )
                                except Exception as wm_err:
                                    logger.warning(f"[BatchSend] Media enhancement failed: {wm_err}, proceeding with original media")

                            # Публикация в канал (единым постом/альбомом с описанием)
                            if len(media_files) != len(grouped_msgs):
                                raise ValueError("Неполный альбом после обработки")
                            if len(media_files) == 1:
                                sent_res = await recovery.send_guarded(recovery_db, msg_key, client.send_file, clean_dest, media_files[0], caption=req.text, buttons=buttons)
                            else:
                                sent_res = await recovery.send_guarded(recovery_db, msg_key, client.send_file, clean_dest, media_files, caption=req.text)

                            sent_msg_ids = []
                            sent_msg_id = None
                            if sent_res:
                                if isinstance(sent_res, list) and len(sent_res) > 0:
                                    sent_msg_ids = [getattr(m, 'id', None) for m in sent_res if getattr(m, 'id', None)]
                                    sent_msg_id = sent_msg_ids[0]
                                elif hasattr(sent_res, 'id'):
                                    sent_msg_id = getattr(sent_res, 'id', None)
                                    sent_msg_ids = [sent_msg_id] if sent_msg_id else []

                            if not sent_msg_id or len(sent_msg_ids) != len(media_files):
                                raise ValueError("Telegram не подтвердил отправку всего альбома")
                            if msg_key:
                                PUBLISHED_POST_KEYS.add(msg_key)
                            if text_hash:
                                PUBLISHED_TEXT_HASHES.add(text_hash)
                            clean_ch_name = clean_dest.lstrip('@')
                            post_url = f"https://t.me/{clean_ch_name}/{sent_msg_id}" if sent_msg_id else None

                            # Привязываем ID отправленного сообщения в НАШЕМ канале к артикулу
                            if req.article_code and sent_msg_id:
                                try:
                                    from database.session import async_session
                                    async with async_session() as s_art:
                                        art_res = await s_art.execute(select(ArticleItem).where(ArticleItem.article_code == req.article_code))
                                        art_obj = art_res.scalar_one_or_none()
                                        if art_obj:
                                            art_obj.supplier_hashes = supplier_keys
                                            art_obj.target_channel = clean_dest
                                            art_obj.target_msg_id = sent_msg_id
                                            if sent_msg_ids:
                                                art_obj.media_urls = [str(x) for x in sent_msg_ids]
                                            art_obj.telegram_post_url = post_url
                                            await s_art.commit()
                                            logger.info(f"[Article Link] Linked {req.article_code} to our channel: {post_url} (album msgs: {sent_msg_ids})")
                                except Exception as upd_err:
                                    logger.warning(f"[Article Link] Could not update target_msg_id for article {req.article_code}: {upd_err}")

                            # 📝 Логируем в таблицу parsed_posts (Архив запарсенных постов)
                            try:
                                from database.session import async_session
                                donor_url = f"https://t.me/{clean_src.lstrip('@')}/{req.msg_id}" if clean_src and req.msg_id else f"https://t.me/{clean_src.lstrip('@')}" if clean_src else None
                                first_line = req.text.strip().split('\n')[0][:120] if req.text else "Без названия"

                                async with async_session() as s_p:
                                    p_item = ParsedPostItem(
                                        title=first_line,
                                        original_text=req.text,
                                        processed_text=req.text,
                                        source_channel=clean_src,
                                        source_msg_id=req.msg_id,
                                        target_channel=clean_dest,
                                        target_msg_id=sent_msg_id,
                                        donor_post_url=donor_url,
                                        target_post_url=post_url,
                                        media_count=len(media_files),
                                        status="published"
                                    )
                                    s_p.add(p_item)
                                    await s_p.commit()
                            except Exception as p_log_err:
                                logger.warning(f"Could not log to parsed_posts: {p_log_err}")

                            # 🎬 ОПЦИЯ VIP: AI Генерация промо-видео из тех же фото и публикация отдельного видео-поста
                            video_sent_id = None
                            video_post_url = None
                            if req.generate_video and media_files:
                                try:
                                    from core.video_generator import video_generator
                                    first_line_title = req.text.strip().split('\n')[0][:80] if req.text else "Товар"
                                    video_path = await video_generator.generate_product_video(
                                        image_paths=media_files,
                                        title=first_line_title,
                                        price=req.product_price,
                                        article_code=req.article_code,
                                        duration_per_slide=2.5,
                                        aspect_ratio=req.video_aspect_ratio or "9:16",
                                        provider=req.video_provider or "builtin",
                                        api_key=req.video_api_key,
                                        motion_style=req.video_motion_style or "trending_cinematic",
                                        auto_prompt_ai=True if req.video_auto_prompt is None else req.video_auto_prompt
                                    )

                                    if video_path and os.path.exists(video_path):
                                        logger.info(f"[VIP Video Post] Publishing generated video review for {req.article_code or 'post'} to {clean_dest}")
                                        sent_vid_res = await client.send_file(
                                            clean_dest,
                                            video_path,
                                            caption=req.text,
                                            buttons=buttons
                                        )
                                        video_sent_id = getattr(sent_vid_res, 'id', None)
                                        if video_sent_id:
                                            video_post_url = f"https://t.me/{clean_ch_name}/{video_sent_id}"
                                            logger.info(f"[VIP Video Post] Published successfully: {video_post_url}")

                                            # Логируем видео-пост в архив
                                            try:
                                                async with async_session() as s_vid:
                                                    v_item = ParsedPostItem(
                                                        title=f"🎬 [Видео-обзор] {first_line_title}",
                                                        original_text=req.text,
                                                        processed_text=req.text,
                                                        source_channel=clean_src,
                                                        source_msg_id=req.msg_id,
                                                        target_channel=clean_dest,
                                                        target_msg_id=video_sent_id,
                                                        donor_post_url=donor_url,
                                                        target_post_url=video_post_url,
                                                        media_count=1,
                                                        status="published"
                                                    )
                                                    s_vid.add(v_item)
                                                    await s_vid.commit()
                                            except Exception:
                                                pass

                                        try:
                                            if os.path.exists(video_path):
                                                os.remove(video_path)
                                        except Exception:
                                            pass
                                except Exception as vid_err:
                                    logger.warning(f"[VIP Video Post] Video generation/send failed: {vid_err}")

                            logger.info(f"Published media ({len(media_files)} files) for msg {req.msg_id} to {clean_dest}")

                            # Регистрируем в памяти дубликатов (текст + ID + хэш картинок)
                            for f_path in media_files:
                                register_image_hash(f_path, scope=scope, key=msg_key or req.article_code or "")

                            return {"status": "sent", "has_media": True, "media_count": len(media_files), "sent_msg_id": sent_msg_id, "telegram_post_url": post_url}
                        finally:
                            for f_path in media_files:
                                try:
                                    if os.path.exists(f_path):
                                        os.remove(f_path)
                                except Exception:
                                    pass
            except Exception:
                logger.warning("Ошибка обработки медиа %s. Повторная отправка отключена.", req.msg_id)
                raise

        sent_txt_res = await recovery.send_guarded(recovery_db, msg_key, client.send_message, clean_dest, req.text, buttons=buttons)
        sent_msg_id = getattr(sent_txt_res, "id", None)
        if not sent_msg_id:
            raise ValueError("Telegram не подтвердил отправку")
        if msg_key:
            PUBLISHED_POST_KEYS.add(msg_key)
        if text_hash:
            PUBLISHED_TEXT_HASHES.add(text_hash)
        clean_ch_name = clean_dest.lstrip('@')
        post_url = f"https://t.me/{clean_ch_name}/{sent_msg_id}" if sent_msg_id else None

        if req.article_code and sent_msg_id:
            try:
                from database.session import async_session
                async with async_session() as s_art:
                    art_res = await s_art.execute(select(ArticleItem).where(ArticleItem.article_code == req.article_code))
                    art_obj = art_res.scalar_one_or_none()
                    if art_obj:
                        art_obj.target_channel = clean_dest
                        art_obj.target_msg_id = sent_msg_id
                        art_obj.telegram_post_url = post_url
                        await s_art.commit()
            except Exception:
                pass

        # 📝 Логируем в таблицу parsed_posts (Архив запарсенных постов)
        try:
            from database.session import async_session
            donor_url = f"https://t.me/{clean_src.lstrip('@')}/{req.msg_id}" if clean_src and req.msg_id else f"https://t.me/{clean_src.lstrip('@')}" if clean_src else None
            first_line = req.text.strip().split('\n')[0][:120] if req.text else "Без названия"

            async with async_session() as s_p:
                p_item = ParsedPostItem(
                    title=first_line,
                    original_text=req.text,
                    processed_text=req.text,
                    source_channel=clean_src,
                    source_msg_id=req.msg_id,
                    target_channel=clean_dest,
                    target_msg_id=sent_msg_id,
                    donor_post_url=donor_url,
                    target_post_url=post_url,
                    media_count=0,
                    status="published"
                )
                s_p.add(p_item)
                await s_p.commit()
        except Exception as p_log_err:
            logger.warning(f"Could not log to parsed_posts: {p_log_err}")


        return {"status": "sent", "has_media": False, "sent_msg_id": sent_msg_id, "telegram_post_url": post_url}
    except FloodWaitError as e:
        raise HTTPException(status_code=429, detail=f"Telegram ограничил отправку. Подождите {e.seconds} секунд.", headers={"Retry-After": str(e.seconds)})
    except (UsernameNotOccupiedError, UsernameInvalidError) as e:
        raise HTTPException(
            status_code=400,
            detail=f"Канал '{req.destination}' не существует в Telegram. Введите юзернейм вашего существующего канала (например @my_real_channel)."
        )
    except (ChannelPrivateError, ChatAdminRequiredError) as e:
        raise HTTPException(
            status_code=400,
            detail=f"Канал '{req.destination}' приватный или ваш аккаунт не является администратором в нём."
        )
    except Exception as e:
        logger.error(f"batch_send failed: {e}")
        raise HTTPException(status_code=400, detail=f"Не удалось отправить в канал '{req.destination}': {e}")
    finally:
        if scratch is not None:
            scratch.cleanup()


# ============================================================
# Virtual Try-On (VTON) endpoints
# ============================================================

def _is_valid_image_file(path: str) -> bool:
    """Проверяет, что файл существует, не пустой и открывается Pillow как изображение (не видео!)."""
    if not path or not os.path.exists(path) or os.path.isdir(path):
        return False
    try:
        if os.path.getsize(path) < 1000:
            return False
        from PIL import Image
        with Image.open(path) as img:
            img.verify()
        return True
    except Exception:
        return False


async def get_latest_parsed_garment(channel: Optional[str] = None) -> Optional[str]:
    """
    Находит последнюю запарсенную картинку товара:
    1. Если указан канал-донор — скачивает самое свежее ФОТО (пропуская видео и текстовые посты).
    2. Проверяет специальный кэш temp_media/latest_parsed_garment.jpg на валидность.
    3. Сканирует temp_media/ на предмет самых свежих валидных картинок.
    4. Fallback на качественное студийное фото товара.
    """
    import glob
    temp_dir = os.path.join(os.getcwd(), "temp_media")
    os.makedirs(temp_dir, exist_ok=True)
    latest_pin = os.path.join(temp_dir, "latest_parsed_garment.jpg")

    # 1. Если передан канал — скачиваем фото из самого последнего поста канала
    if channel and tg_manager.client and await tg_manager.is_authorized():
        try:
            clean_ch = channel.lstrip('@').strip()
            ch_entity = int(clean_ch) if clean_ch.lstrip('-').isdigit() else clean_ch
            async for msg in tg_manager.client.iter_messages(ch_entity, limit=20):
                if msg.photo:
                    temp_dl = os.path.join(temp_dir, f"dl_garment_{msg.id}.jpg")
                    dl = await tg_manager.client.download_media(msg, file=temp_dl)
                    if dl and _is_valid_image_file(dl):
                        shutil.copy(dl, latest_pin)
                        try:
                            os.remove(dl)
                        except Exception:
                            pass
                        logger.info(f"[VTON] Downloaded latest garment photo from channel '{channel}': {latest_pin} ({os.path.getsize(latest_pin)} bytes)")
                        return latest_pin
                    elif dl and os.path.exists(dl):
                        try:
                            os.remove(dl)
                        except Exception:
                            pass
        except Exception as dl_err:
            logger.warning(f"[VTON] Could not fetch latest photo directly from channel '{channel}': {dl_err}")

    # 2. Если есть зафиксированный файл последней запарсенной вещи — проверяем его валидность
    if _is_valid_image_file(latest_pin):
        return latest_pin
    elif os.path.exists(latest_pin):
        try:
            os.remove(latest_pin)
        except Exception:
            pass

    # 3. Сканируем папки temp_media на предмет самых свежих картинок
    search_dirs = [
        os.path.join(os.getcwd(), "temp_media"),
        os.path.join(os.getcwd(), "temp_media", "article_thumbs"),
        os.path.join(os.getcwd(), "temp_media", "bot_preview"),
    ]
    candidates = []
    for s_dir in search_dirs:
        if not os.path.exists(s_dir):
            continue
        for ext in ("*.jpg", "*.jpeg", "*.png", "*.webp"):
            for f in glob.glob(os.path.join(s_dir, ext)):
                f_norm = f.replace("\\", "/")
                if "vton_results" in f_norm or "model_base" in f_norm or "test_sample" in f_norm or "dl_garment_" in f_norm:
                    continue
                try:
                    candidates.append((f, os.path.getmtime(f), os.path.getsize(f)))
                except Exception:
                    pass

    if candidates:
        candidates.sort(key=lambda x: x[1], reverse=True)
        for path, _, size in candidates:
            if size > 10000 and _is_valid_image_file(path):
                try:
                    shutil.copy(path, latest_pin)
                except Exception:
                    pass
                return path

    # 4. Fallback на демо фото
    fallback = os.path.join(os.getcwd(), "temp_media", "bot_preview", "photo_2026-08-14_20-26-49 (1).jpg")
    if _is_valid_image_file(fallback):
        return fallback

    return None


class WatermarkPreviewRequest(BaseModel):
    garment_path: Optional[str] = "latest"
    description: Optional[str] = "НАШ МАГАЗИН"
    channel: Optional[str] = None
    mode: Optional[str] = "hybrid"
    brand_text: Optional[str] = "НАШ МАГАЗИН"
    position: Optional[str] = "auto"


@app.post("/api/watermark/preview")
@app.post("/api/vton/preview")
async def watermark_preview(
    req: WatermarkPreviewRequest,
):
    """
    Очищает последнее запарсенное фото из канала-донора от водяных знаков
    и накладывает стильный шильдик магазина с сохранением 100% качества.
    """
    target_path = None
    if req.garment_path and req.garment_path not in ("latest", "", "default"):
        p = os.path.abspath(req.garment_path)
        if os.path.exists(p):
            target_path = p
        else:
            p_rel = os.path.join(os.getcwd(), req.garment_path)
            if os.path.exists(p_rel):
                target_path = p_rel

    if not target_path:
        target_path = await get_latest_parsed_garment(req.channel)

    if not target_path or not os.path.exists(target_path):
        raise HTTPException(status_code=404, detail="Нет запарсенных изображений для очистки. Укажите канал-донор или спарсите посты.")

    logger.info(f"[Watermark Preview] Cleaning latest parsed image: {target_path}")

    from core.watermark_cleaner import watermark_cleaner
    brand_name = req.brand_text if req.brand_text is not None else req.description
    result = watermark_cleaner.clean_image(
        target_path,
        mode=req.mode or "hybrid",
        brand_text=brand_name,
        position=req.position or "auto"
    )
    if not result or not os.path.exists(result):
        raise HTTPException(status_code=500, detail="Ошибка очистки водяного знака")

    filename = os.path.basename(result)
    rel_garment = os.path.relpath(target_path, os.getcwd()).replace("\\", "/")
    return {
        "status": "success",
        "result_path": result,
        "preview_url": f"/api/vton/result/{filename}",
        "garment_url": f"/{rel_garment}"
    }


@app.get("/api/watermark/result/{filename}")
@app.get("/api/vton/result/{filename}")
async def get_cleaned_or_vton_result(filename: str):
    """Отдаёт очищенное фото или результат обработки для браузера."""
    import glob
    safe_name = os.path.basename(filename)
    search_dirs = [
        os.path.join(os.getcwd(), "temp_media", "cleaned_results"),
        os.path.join(os.getcwd(), "temp_media", "vton_results"),
    ]
    for d in search_dirs:
        p = os.path.join(d, safe_name)
        if os.path.exists(p):
            return FileResponse(p)

    raise HTTPException(status_code=404, detail="Изображение не найдено")


# ============================================================
# AI endpoints
# ============================================================

@app.post("/api/ai/rewrite")
async def ai_rewrite(
    req: RewriteRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if not req.text or not req.text.strip():
        raise HTTPException(status_code=400, detail="Текст не может быть пустым")

    # Определяем ключ через AiKeyManager если есть project_id
    resolved_key: Optional[str] = None
    if req.project_id:
        try:
            project_res = await db.execute(
                select(Project).where(and_(Project.id == req.project_id, Project.user_id == current_user.id))
            )
            project_obj = project_res.scalar_one_or_none()
            if project_obj:
                from core.ai_key_manager import AiKeyManager
                resolved_key, _ = await AiKeyManager.resolve_key(project_obj, current_user, db)
        except ValueError as e:
            err = str(e)
            if err.startswith("QUOTA_EXCEEDED"):
                parts = err.split("|")
                used, limit, tier = parts[1], parts[2], parts[3]
                raise HTTPException(
                    status_code=429,
                    detail=f"Дневной лимит исчерпан ({used}/{limit} рерайтов на тарифе {tier}). Упгрейдите тариф или подождите до завтра.",
                )
            raise HTTPException(status_code=403, detail=err.split("|", 1)[-1])
        except RuntimeError as e:
            err = str(e)
            if "NO_PLATFORM_KEY" in err:
                # Фолбэк на дефолтный ключ из .env
                default_key = get_default_ai_key()
                if not default_key:
                    raise HTTPException(status_code=503, detail="AI-ключи не настроены. Добавьте TOOKEN_API_KEY, ZAPRO_API_KEY или GEMINI_API_KEY в .env.")
                resolved_key = default_key
            else:
                raise HTTPException(status_code=503, detail=err.split("|", 1)[-1])

    # Фолбэк: если ключ не резолвился — берём дефолтный AI-ключ из .env
    if not resolved_key:
        default_key = get_default_ai_key()
        if not default_key:
            raise HTTPException(status_code=503, detail="AI API не настроен. Добавьте TOOKEN_API_KEY, ZAPRO_API_KEY или GEMINI_API_KEY в .env.")
        resolved_key = default_key

    try:
        rewritten, tokens_used = await call_gemini_with_retry(
            text=req.text,
            prompt=req.prompt,
            system_prompt=req.system_prompt,
            mode=req.mode,
            api_key=resolved_key,
        )
        from core.donor_sanitizer import sanitize_donor_text
        clean_rewritten = sanitize_donor_text(rewritten)
        return {"rewritten_text": clean_rewritten, "tokens_used": tokens_used}

    except AIQuotaError:
        raise HTTPException(status_code=429, detail="Лимит запросов AI исчерпан", headers={"Retry-After": "60"})
    except AIRewriteError as e:
        logger.error(f"AI rewrite error after retries: {e}")
        raise HTTPException(status_code=503, detail=f"AI сервис временно недоступен: {e}")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        error_msg = str(e)
        logger.error(f"AI error: {error_msg}")
        if "API_KEY_INVALID" in error_msg or "invalid" in error_msg.lower():
            raise HTTPException(status_code=401, detail="Неверный API ключ")
        if "quota" in error_msg.lower() or "rate" in error_msg.lower() or "429" in error_msg:
            raise HTTPException(status_code=503, detail=f"Лимит запросов AI превышен: {error_msg}")
        if "SAFETY" in error_msg:
            raise HTTPException(status_code=422, detail="AI отклонил запрос по политике безопасности")
        raise HTTPException(status_code=503, detail=f"Ошибка AI рерайта: {error_msg}")



@app.post("/api/ai/generate-prompt")
async def generate_prompt(data: dict, current_user: User = Depends(get_current_user)):
    intent = (data.get("user_intent") or "").strip()
    if not intent:
        raise HTTPException(status_code=400, detail="Опишите желаемый стиль")
    generated = (
        f"Ты — профессиональный SMM-редактор Telegram-канала.\n"
        f"Твоя задача — переписывать входящие новости в стиле: {intent}.\n\n"
        f"Правила:\n"
        f"1. Сохраняй все факты, цифры и имена из оригинала.\n"
        f"2. Пиши структурировано, добавляй уместные эмодзи.\n"
        f"3. Удаляй внешние ссылки и упоминания чужих каналов.\n"
        f"4. Верни только готовый текст поста, без вступлений и кавычек."
    )
    return {"generated_system_prompt": generated}


@app.post("/api/ai/test-key")
async def test_own_ai_key(
    data: dict,
    current_user: User = Depends(get_current_user),
):
    """
    Проверяет работоспособность личного AI-ключа пользователя.
    Доступно только на тарифах Pro и Business.
    """
    allowed_tiers = {"pro", "business"}
    if current_user.subscription_tier not in allowed_tiers:
        raise HTTPException(status_code=403, detail="Личный AI ключ доступен только на тарифах Pro и Business")

    api_key = (data.get("api_key") or "").strip()
    provider = (data.get("provider") or "gemini").strip()

    if not api_key:
        raise HTTPException(status_code=400, detail="Укажите API ключ")

    try:
        rewritten, _ = await call_gemini_with_retry(
            text="Напиши одно слово: Привет",
            prompt="Ответь одним словом",
            system_prompt=None,
            mode="news",
            api_key=api_key,
        )
        return {"status": "ok", "message": "✅ Ключ работает!", "provider": provider}
    except AIQuotaError:
        raise HTTPException(status_code=429, detail="Лимит запросов AI исчерпан", headers={"Retry-After": "60"})
    except AIRewriteError as e:
        logger.error(f"test_own_ai_key failed: {e}")
        raise HTTPException(status_code=429, detail=f"Ошибка проверки ключа: {e}")
    except Exception as e:
        err = str(e)
        if "API_KEY_INVALID" in err or "invalid" in err.lower() or "400" in err:
            raise HTTPException(status_code=401, detail="❌ Ключ недействителен или неверный формат")
        raise HTTPException(status_code=503, detail=f"Ошибка проверки: {err}")


@app.get("/api/user/ai-limits")
async def get_user_ai_limits(current_user: User = Depends(get_current_user)):
    """Текущие лимиты рерайтов пользователя по тарифу."""
    from core.ai_key_manager import AiKeyManager
    return AiKeyManager.get_tier_info(
        current_user.subscription_tier,
        current_user.ai_rewrites_today or 0,
    )


# ============================================================
# Admin: управление ключами платформы
# ============================================================

class PlatformAiKeyRequest(BaseModel):
    provider: str                   # "gemini" | "openrouter"
    label: Optional[str] = None    # Название для UI
    api_key: str                    # plaintext — шифруем на сервере
    daily_limit: Optional[int] = None
    priority: int = 0


@app.post("/api/admin/ai-keys", status_code=201)
async def admin_add_ai_key(
    req: PlatformAiKeyRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """[ADMIN] Добавить ключ AI-провайдера в пул платформы."""
    _require_admin(current_user)

    from database.models import PlatformAiKey
    from core.crypto import encrypt

    encrypted = encrypt(req.api_key)
    prefix = req.api_key[:8] if len(req.api_key) >= 8 else req.api_key

    key = PlatformAiKey(
        provider=req.provider,
        label=req.label or f"{req.provider} #{prefix}",
        key_encrypted=encrypted,
        key_prefix=prefix,
        is_active=True,
        priority=req.priority,
        daily_limit=req.daily_limit,
    )
    db.add(key)
    await db.commit()
    await db.refresh(key)

    logger.info(f"Admin {current_user.id} added platform AI key: {prefix}... [{req.provider}]")
    return {
        "id": key.id,
        "provider": key.provider,
        "label": key.label,
        "prefix": key.key_prefix,
        "daily_limit": key.daily_limit,
        "priority": key.priority,
        "is_active": key.is_active,
        "created_at": key.created_at.isoformat(),
    }


@app.get("/api/admin/ai-keys")
async def admin_list_ai_keys(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """[ADMIN] Список всех ключей платформы с метриками (без секретов)."""
    _require_admin(current_user)

    from database.models import PlatformAiKey
    result = await db.execute(
        select(PlatformAiKey).order_by(PlatformAiKey.priority.desc(), PlatformAiKey.created_at)
    )
    keys = result.scalars().all()
    return [
        {
            "id": k.id,
            "provider": k.provider,
            "label": k.label,
            "prefix": k.key_prefix,
            "is_active": k.is_active,
            "priority": k.priority,
            "daily_limit": k.daily_limit,
            "requests_today": k.requests_today,
            "last_error_at": k.last_error_at.isoformat() if k.last_error_at else None,
            "created_at": k.created_at.isoformat() if k.created_at else None,
        }
        for k in keys
    ]


@app.patch("/api/admin/ai-keys/{key_id}")
async def admin_update_ai_key(
    key_id: str,
    data: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """[ADMIN] Активировать/деактивировать или изменить приоритет ключа."""
    _require_admin(current_user)

    from database.models import PlatformAiKey
    result = await db.execute(select(PlatformAiKey).where(PlatformAiKey.id == key_id))
    key = result.scalar_one_or_none()
    if not key:
        raise HTTPException(status_code=404, detail="Ключ не найден")

    allowed = {"is_active", "priority", "daily_limit", "label"}
    for field, value in data.items():
        if field in allowed:
            setattr(key, field, value)

    await db.commit()
    return {"status": "updated", "key_id": key_id}


@app.delete("/api/admin/ai-keys/{key_id}", status_code=204)
async def admin_delete_ai_key(
    key_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """[ADMIN] Удалить ключ из пула платформы."""
    _require_admin(current_user)

    from database.models import PlatformAiKey
    result = await db.execute(select(PlatformAiKey).where(PlatformAiKey.id == key_id))
    key = result.scalar_one_or_none()
    if not key:
        raise HTTPException(status_code=404, detail="Ключ не найден")
    await db.delete(key)
    await db.commit()
    logger.info(f"Admin {current_user.id} deleted platform AI key {key_id}")


# ============================================================
# CRUD для проектов
# ============================================================

@app.post("/api/projects", status_code=201)
async def create_project(
    req: ProjectCreateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Создаёт проект + донора + связь ProjectDonor."""
    user_id = current_user.id

    # 1. Найти или создать донора
    donor_channel = req.donor_channel_id.strip()
    result = await db.execute(select(Donor).where(Donor.telegram_id == donor_channel))
    donor = result.scalar_one_or_none()

    if not donor:
        donor = Donor(telegram_id=donor_channel, username=donor_channel)
        db.add(donor)
        await db.flush()  # получить ID

    # Шифруем личный AI ключ если указан
    ai_api_key_encrypted = None
    if req.ai_api_key and req.ai_provider != "platform":
        allowed_tiers = {"pro", "business"}
        if current_user.subscription_tier not in allowed_tiers:
            raise HTTPException(status_code=403, detail="Личный AI ключ доступен только на тарифах Pro и Business")
        from core.crypto import encrypt
        ai_api_key_encrypted = encrypt(req.ai_api_key)

    # 2. Создать проект
    project = Project(
        id=str(uuid.uuid4()),
        user_id=user_id,
        name=req.name,
        target_channel_id=req.target_channel_id.strip(),
        rewrite_enabled=req.rewrite_enabled,
        rewrite_prompt=req.rewrite_prompt,
        remove_links=req.remove_links,
        use_original_on_error=req.use_original_on_error,
        duplicate_threshold=req.duplicate_threshold,
        check_interval=req.check_interval,
        ai_provider=req.ai_provider,
        ai_api_key_encrypted=ai_api_key_encrypted,
        pricing_enabled=req.pricing_enabled,
        pricing_wholesale_pct=req.pricing_wholesale_pct,
        pricing_drop_pct=req.pricing_drop_pct,
        pricing_retail_pct=req.pricing_retail_pct,
        pricing_currency=req.pricing_currency,
        vton_enabled=req.vton_enabled,
        is_active=False,
    )
    db.add(project)
    await db.flush()

    # 3. Связать проект с донором
    link = ProjectDonor(project_id=project.id, donor_id=donor.id)
    db.add(link)
    await db.commit()

    logger.info(f"Project created: {project.id} | donor: {donor_channel} | ai: {req.ai_provider}")
    return _project_to_dict(project, donor_channel)


@app.get("/api/projects")
async def list_projects(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Возвращает проекты текущего пользователя (защита от IDOR)."""
    result = await db.execute(
        select(Project)
        .where(Project.user_id == current_user.id)
        .options(selectinload(Project.donors))
        .order_by(Project.created_at.desc())
    )
    projects = result.scalars().all()

    output = []
    for p in projects:
        donor_id = p.donors[0].telegram_id if p.donors else ""
        output.append(_project_to_dict(p, donor_id))
    return output


@app.get("/api/projects/{project_id}")
async def get_project(
    project_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(Project)
        .where(and_(Project.id == project_id, Project.user_id == current_user.id))
        .options(selectinload(Project.donors))
    )
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Проект не найден")
    donor_id = project.donors[0].telegram_id if project.donors else ""
    return _project_to_dict(project, donor_id)


@app.put("/api/projects/{project_id}")
async def update_project(
    project_id: str,
    req: ProjectUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(Project)
        .where(and_(Project.id == project_id, Project.user_id == current_user.id))
        .options(selectinload(Project.donors))
    )
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Проект не найден")

    # Обновляем только переданные поля
    update_fields = req.model_dump(exclude_none=True)

    # Обработка смены донора
    donor_channel_id = update_fields.pop("donor_channel_id", None)
    if donor_channel_id:
        donor_channel = donor_channel_id.strip()
        res = await db.execute(select(Donor).where(Donor.telegram_id == donor_channel))
        donor = res.scalar_one_or_none()
        if not donor:
            donor = Donor(telegram_id=donor_channel, username=donor_channel)
            db.add(donor)
            await db.flush()

        # Удаляем старые связи и создаём новую
        await db.execute(
            ProjectDonor.__table__.delete().where(ProjectDonor.project_id == project_id)
        )
        db.add(ProjectDonor(project_id=project_id, donor_id=donor.id))

    # Обработка личного AI ключа — шифруем перед сохранением
    raw_ai_key = update_fields.pop("ai_api_key", None)
    if raw_ai_key:
        new_provider = update_fields.get("ai_provider") or project.ai_provider
        if new_provider != "platform":
            allowed_tiers = {"pro", "business"}
            if current_user.subscription_tier not in allowed_tiers:
                raise HTTPException(status_code=403, detail="Личный AI ключ доступен только на тарифах Pro и Business")
            from core.crypto import encrypt
            project.ai_api_key_encrypted = encrypt(raw_ai_key)
    elif update_fields.get("ai_provider") == "platform":
        # Если переключились обратно на платформу — стираем личный ключ
        project.ai_api_key_encrypted = None

    for field, value in update_fields.items():
        if hasattr(project, field):
            setattr(project, field, value)

    from datetime import datetime
    project.updated_at = datetime.utcnow()

    await db.commit()
    await db.refresh(project)

    # Если проект активен — перезапускаем listener с новыми донорами
    if project.is_active:
        await _restart_listeners()

    donor_id = project.donors[0].telegram_id if project.donors else (donor_channel_id or "")
    logger.info(f"Project updated: {project_id}")
    return _project_to_dict(project, donor_id)


@app.delete("/api/projects/{project_id}", status_code=204)
async def delete_project(
    project_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(Project).where(and_(Project.id == project_id, Project.user_id == current_user.id))
    )
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Проект не найден")

    # Останавливаем мониторинг если активен
    await _restart_listeners()

    await db.delete(project)
    await db.commit()
    logger.info(f"Project deleted: {project_id}")


@app.post("/api/projects/{project_id}/start")
async def start_project(
    project_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Включает автомониторинг проекта."""
    if not await user_clients.is_authorized(current_user):
        raise HTTPException(
            status_code=401,
            detail="Сначала авторизуйтесь в Telegram",
        )

    result = await db.execute(
        select(Project)
        .where(and_(Project.id == project_id, Project.user_id == current_user.id))
        .options(selectinload(Project.donors))
    )
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Проект не найден")

    project.is_active = True
    from datetime import datetime
    project.updated_at = datetime.utcnow()
    await db.commit()

    await _restart_listeners()

    logger.info(f"Project {project_id} monitoring started")
    return {"status": "started", "project_id": project_id}


@app.post("/api/projects/{project_id}/stop")
async def stop_project(
    project_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Останавливает автомониторинг проекта."""
    result = await db.execute(
        select(Project).where(and_(Project.id == project_id, Project.user_id == current_user.id))
    )
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Проект не найден")

    project.is_active = False
    from datetime import datetime
    project.updated_at = datetime.utcnow()
    await db.commit()

    await _restart_listeners()

    logger.info(f"Project {project_id} monitoring stopped")
    return {"status": "stopped", "project_id": project_id}


@app.get("/api/projects/{project_id}/logs")
async def get_project_logs(
    project_id: str,
    limit: int = 50,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Последние публикации проекта (только своего — защита от IDOR)."""
    # Сначала проверяем, что проект принадлежит текущему пользователю
    proj_check = await db.execute(
        select(Project.id).where(and_(Project.id == project_id, Project.user_id == current_user.id))
    )
    if not proj_check.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Проект не найден")

    result = await db.execute(
        select(Post)
        .where(Post.project_id == project_id)
        .order_by(Post.created_at.desc())
        .limit(limit)
    )
    posts = result.scalars().all()
    return [
        {
            "id": p.id,
            "status": p.status,
            "original_text": (p.original_text or "")[:200],
            "processed_text": (p.processed_text or "")[:300],
            "media_type": p.media_type,
            "created_at": p.created_at.isoformat() if p.created_at else None,
        }
        for p in posts
    ]


# ============================================================
# API Keys — генерация, просмотр, ротация
# ============================================================

import hashlib
import secrets as _secrets
from database.models import ApiKey


class ApiKeyCreateRequest(BaseModel):
    name: str
    expires_days: Optional[int] = None  # None = бессрочный


@app.post("/api/keys", status_code=201)
async def create_api_key(
    req: ApiKeyCreateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Генерирует новый API-ключ для текущего пользователя.
    Возвращает ключ ОДИН РАЗ — потом только хэш хранится.
    """
    raw_key = f"mbai_{_secrets.token_urlsafe(32)}"
    key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
    key_prefix = raw_key[:8]

    from datetime import timedelta
    expires_at = None
    if req.expires_days:
        expires_at = datetime.utcnow() + timedelta(days=req.expires_days)

    api_key = ApiKey(
        user_id=current_user.id,
        name=req.name,
        key_hash=key_hash,
        key_prefix=key_prefix,
        is_active=True,
        expires_at=expires_at,
    )
    db.add(api_key)
    await db.commit()
    await db.refresh(api_key)

    logger.info(f"API key created: {key_prefix}... for user {current_user.id}")
    return {
        "id": api_key.id,
        "name": api_key.name,
        "key": raw_key,          # ← показываем ТОЛЬКО один раз
        "prefix": key_prefix,
        "expires_at": api_key.expires_at.isoformat() if api_key.expires_at else None,
        "warning": "Сохраните ключ — повторно он показан не будет!",
    }


@app.get("/api/keys")
async def list_api_keys(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Список API-ключей текущего пользователя (без секретов)."""
    result = await db.execute(
        select(ApiKey)
        .where(ApiKey.user_id == current_user.id)
        .order_by(ApiKey.created_at.desc())
    )
    keys = result.scalars().all()
    return [
        {
            "id": k.id,
            "name": k.name,
            "prefix": k.key_prefix,
            "is_active": k.is_active,
            "last_used_at": k.last_used_at.isoformat() if k.last_used_at else None,
            "expires_at": k.expires_at.isoformat() if k.expires_at else None,
            "created_at": k.created_at.isoformat() if k.created_at else None,
        }
        for k in keys
    ]


@app.delete("/api/keys/{key_id}", status_code=204)
async def revoke_api_key(
    key_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Отзывает (деактивирует) API-ключ. Только свой."""
    result = await db.execute(
        select(ApiKey).where(and_(ApiKey.id == key_id, ApiKey.user_id == current_user.id))
    )
    key = result.scalar_one_or_none()
    if not key:
        raise HTTPException(status_code=404, detail="Ключ не найден")
    key.is_active = False
    await db.commit()
    logger.info(f"API key revoked: {key.key_prefix}... by user {current_user.id}")


# ============================================================
# Admin endpoints — только для is_admin=True
# ============================================================

def _require_admin(current_user: User):
    """Проверяет is_admin флаг, бросает 403 если нет."""
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Требуются права администратора")


@app.get("/api/admin/users")
async def admin_list_users(
    limit: int = 50,
    offset: int = 0,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """[ADMIN] Список всех пользователей платформы."""
    _require_admin(current_user)
    from database.models import User as UserModel
    result = await db.execute(
        select(UserModel).order_by(UserModel.created_at.desc()).limit(limit).offset(offset)
    )
    users = result.scalars().all()
    return [
        {
            "id": u.id,
            "phone_number": u.phone_number,
            "username": u.username,
            "full_name": u.full_name,
            "is_admin": u.is_admin,
            "is_active": u.is_active,
            "subscription_tier": u.subscription_tier,
            "total_posts_processed": u.total_posts_processed,
            "created_at": u.created_at.isoformat() if u.created_at else None,
            "last_login_at": u.last_login_at.isoformat() if u.last_login_at else None,
        }
        for u in users
    ]


@app.patch("/api/admin/users/{user_id}")
async def admin_update_user(
    user_id: str,
    data: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """[ADMIN] Изменить подписку, статус или права пользователя."""
    _require_admin(current_user)
    from database.models import User as UserModel

    result = await db.execute(select(UserModel).where(UserModel.id == user_id))
    target = result.scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404, detail="Пользователь не найден")

    allowed_fields = {"subscription_tier", "is_active", "is_admin", "subscription_expires_at"}
    for field, value in data.items():
        if field in allowed_fields and hasattr(target, field):
            setattr(target, field, value)

    await db.commit()
    await db.refresh(target)
    logger.info(f"Admin {current_user.id} updated user {user_id}: {data}")
    return {"status": "updated", "user_id": user_id}


@app.get("/api/admin/stats")
async def admin_stats(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """[ADMIN] Общая статистика платформы."""
    _require_admin(current_user)
    from sqlalchemy import func
    from database.models import User as UserModel

    total_users = (await db.execute(select(func.count()).select_from(UserModel))).scalar()
    total_projects = (await db.execute(select(func.count()).select_from(Project))).scalar()
    total_posts = (await db.execute(select(func.count()).select_from(Post))).scalar()
    active_monitors = (
        await db.execute(select(func.count()).select_from(Project).where(Project.is_active == True))
    ).scalar()

    return {
        "total_users": total_users,
        "total_projects": total_projects,
        "total_posts_processed": total_posts,
        "active_monitors_now": active_monitors,
    }


# ============================================================
# Артикулы и Бот Заказов — API Endpoints
# ============================================================

def extract_sizes_and_product_type(text: str, category_hint: str = "") -> tuple[dict, str]:
    """
    Автоматически извлекает размеры из текста поста донора
    и определяет тип товара: "shoes" (обувь) или "clothing" (одежда).
    """
    import re
    if not text:
        text = ""

    full_txt = (text + " " + (category_hint or "")).lower()

    shoe_keywords = ["обувь", "кроссовки", "кеды", "ботинки", "туфли", "слайды", "сникеры", "лоферы", "сапоги", "shoes", "sneakers", "nike", "adidas", "jordan", "puma", "reebok", "new balance"]
    clothing_keywords = ["одежда", "футболка", "худи", "свитшот", "штаны", "брюки", "куртка", "пальто", "джинсы", "шорты", "кофта", "платье", "костюм", "clothing", "t-shirt", "hoodie"]

    is_shoe = any(w in full_txt for w in shoe_keywords)
    is_clothing = any(w in full_txt for w in clothing_keywords)

    if re.search(r"\b(?:размер\s+едины[йи]|едины[йи]\s+размер|one[ -]size)\b", full_txt):
        return {"one_size": 1}, "shoes" if is_shoe else "clothing"

    if is_shoe:
        product_type = "shoes"
    elif is_clothing:
        product_type = "clothing"
    else:
        product_type = "shoes" if re.search(r'\b(36|37|38|39|40|41|42|43|44|45|46)\b', text) else "clothing"

    parsed_sizes = {}
    if product_type == "shoes":
        found = re.findall(r'\b(3[5-9]|4[0-7])\b', text)
        if found:
            seen = set()
            for s in found:
                if s not in seen:
                    seen.add(s)
                    parsed_sizes[s] = 1
        else:
            parsed_sizes = {"40": 1, "41": 1, "42": 1, "43": 1, "44": 1, "45": 1}
    else:
        letter_found = re.findall(r'\b(XXS|XS|S|M|L|XL|XXL|3XL|4XL|46|48|50|52|54|56)\b', text, re.IGNORECASE)
        if letter_found:
            seen = set()
            for s in letter_found:
                sz = s.upper()
                if sz not in seen:
                    seen.add(sz)
                    parsed_sizes[sz] = 1
        else:
            parsed_sizes = {"S": 1, "M": 1, "L": 1, "XL": 1}

    return parsed_sizes, product_type


class ArticleCreateRequest(BaseModel):
    title: str
    description: Optional[str] = None
    original_text: Optional[str] = None
    price: Optional[str] = None
    wholesale_price: Optional[str] = None
    drop_price: Optional[str] = None
    currency: Optional[str] = "₽"
    source_channel: Optional[str] = None
    target_channel: Optional[str] = None
    media_urls: List[str] = []
    category: Optional[str] = "Товар"
    product_type: Optional[str] = None    # "shoes" | "clothing"
    article_prefix: Optional[str] = "ART"
    telegram_post_url: Optional[str] = None
    source_msg_id: Optional[int] = None   # ID сообщения в канале-доноре

class ArticleStockUpdateRequest(BaseModel):
    stock: dict  # {"41": 3, "42": 5} или {"one_size": 10}

class OrderBotConfigRequest(BaseModel):
    bot_token: str
    bot_username: Optional[str] = None       # @username бота (если знаешь заранее)
    manager_chat_id: Optional[str] = None
    manager_username: Optional[str] = None
    welcome_message: Optional[str] = None
    article_prefix: Optional[str] = "ART"

class OrderStatusUpdateRequest(BaseModel):
    status: str  # new | confirmed | shipped | done | cancelled


async def _generate_article_code(db: AsyncSession, prefix: str = "ART") -> str:
    """Генерирует уникальный артикул вида ART-0001, ART-0002, ..."""
    result = await db.execute(
        select(ArticleItem.article_code).where(ArticleItem.article_code.startswith(prefix + "-", autoescape=True))
    )
    return next_article_code(prefix, result.scalars())


@app.post("/api/articles")
async def create_article(req: ArticleCreateRequest, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Создать товар с уникальным артикулом при копировании поста."""
    article_code = await _generate_article_code(db, req.article_prefix or "ART")
    
    # Извлекаем имеющиеся в посте размеры и определяем тип товара (обувь / одежда)
    raw_text = (req.description or "") + " " + (req.original_text or "")
    auto_sizes, auto_type = extract_sizes_and_product_type(raw_text, req.category or "")

    final_product_type = req.product_type or auto_type
    final_stock = auto_sizes if auto_sizes else {"one_size": 1}

    from core.donor_sanitizer import sanitize_donor_text
    clean_desc = sanitize_donor_text(req.description or "")
    clean_title = sanitize_donor_text(req.title or article_code)

    article = ArticleItem(
        supplier_owner=str(current_user.id),
        article_code=article_code,
        title=clean_title,
        description=clean_desc,
        original_text=req.original_text,
        price=req.price,
        wholesale_price=req.wholesale_price,
        drop_price=req.drop_price,
        currency=req.currency or "₽",
        source_channel=req.source_channel,
        target_channel=req.target_channel,
        media_urls=req.media_urls,
        category=req.category or "Товар",
        product_type=final_product_type,
        stock=final_stock,
        telegram_post_url=req.telegram_post_url,
        source_msg_id=req.source_msg_id
    )
    from sqlalchemy.exc import IntegrityError
    for attempt in range(3):
        db.add(article)
        try:
            await db.commit()
            break
        except IntegrityError:
            await db.rollback()
            if attempt == 2:
                raise
            candidate = await _generate_article_code(db, req.article_prefix or "ART")
            if candidate == article_code:
                raise
            article.article_code = article_code = candidate
    await db.refresh(article)
    logger.info(f"Created article {article_code} | Type: {final_product_type} | Sizes: {list(final_stock.keys())}")
    # Получаем username бота из конфига (если настроен)
    bot_username_val = "YourOrderBot"
    try:
        from sqlalchemy import text as sa_text
        cfg_result = await db.execute(select(OrderBotConfig).limit(1))
        cfg = cfg_result.scalar_one_or_none()
        if cfg and cfg.bot_username:
            bot_username_val = cfg.bot_username.replace('@', '')
    except Exception:
        pass
    return {
        "status": "ok",
        "article_code": article_code,
        "article_id": article.id,
        "bot_deeplink": f"https://t.me/{bot_username_val}?start={article_code}"
    }


@app.get("/api/store/suppliers")
async def supplier_matches(db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    rows = (await db.execute(select(ArticleItem).where(
        ArticleItem.supplier_owner == str(current_user.id), ArticleItem.is_active.is_(True),
        ArticleItem.source_channel.isnot(None)
    ).order_by(ArticleItem.created_at.desc()).limit(300))).scalars().all()
    return {"scanned": len(rows), "pairs": await asyncio.to_thread(compare_suppliers, rows)}


@app.get("/api/articles")
async def list_articles(db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Получить список всех товаров-артикулов с ссылками на донора и целевой канал."""
    result = await db.execute(
        select(ArticleItem).order_by(ArticleItem.created_at.desc()).limit(200)
    )
    items = result.scalars().all()
    return {
        "status": "ok",
        "count": len(items),
        "articles": [
            {
                "id": a.id,
                "article_code": a.article_code,
                "title": a.title,
                "description": a.description,
                "price": a.price,
                "wholesale_price": a.wholesale_price,
                "drop_price": a.drop_price,
                "currency": a.currency,
                "source_channel": a.source_channel,
                "source_msg_id": a.source_msg_id,
                "target_channel": a.target_channel,
                "target_msg_id": a.target_msg_id,
                "donor_post_url": (
                    f"https://t.me/{a.source_channel.lstrip('@')}/{a.source_msg_id}"
                    if a.source_channel and a.source_msg_id
                    else (f"https://t.me/{a.source_channel.lstrip('@')}" if a.source_channel else None)
                ),
                "telegram_post_url": (
                    a.telegram_post_url
                    or (f"https://t.me/{a.target_channel.lstrip('@')}/{a.target_msg_id}" if a.target_channel and a.target_msg_id else None)
                ),
                "stock": a.stock or {},
                "category": a.category,
                "product_type": getattr(a, "product_type", "shoes") or "shoes",
                "is_active": a.is_active,
                "orders_count": a.orders_count,
                "media_urls": a.media_urls or [],
                "created_at": a.created_at.isoformat() if a.created_at else None
            }
            for a in items
        ]
    }


# ============================================================
# Parsed Posts (Архив запарсенных постов / новостей)
# ============================================================

@app.get("/api/parsed_posts")
async def list_parsed_posts(
    limit: int = 100,
    offset: int = 0,
    source_channel: Optional[str] = None,
    target_channel: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Возвращает список всех запарсенных новостей/постов с прямыми ссылками на донора и наш канал."""
    query = select(ParsedPostItem).order_by(ParsedPostItem.created_at.desc())
    if source_channel:
        query = query.where(ParsedPostItem.source_channel.ilike(f"%{source_channel}%"))
    if target_channel:
        query = query.where(ParsedPostItem.target_channel.ilike(f"%{target_channel}%"))

    result = await db.execute(query.limit(limit).offset(offset))
    items = result.scalars().all()

    count_res = await db.execute(select(func.count(ParsedPostItem.id)))
    total_count = count_res.scalar_one() or 0

    return {
        "status": "ok",
        "total": total_count,
        "count": len(items),
        "posts": [
            {
                "id": p.id,
                "title": p.title,
                "original_text": p.original_text,
                "processed_text": p.processed_text,
                "source_channel": p.source_channel,
                "source_msg_id": p.source_msg_id,
                "target_channel": p.target_channel,
                "target_msg_id": p.target_msg_id,
                "donor_post_url": (
                    p.donor_post_url
                    or (f"https://t.me/{p.source_channel.lstrip('@')}/{p.source_msg_id}" if p.source_channel and p.source_msg_id else (f"https://t.me/{p.source_channel.lstrip('@')}" if p.source_channel else None))
                ),
                "telegram_post_url": (
                    p.target_post_url
                    or (f"https://t.me/{p.target_channel.lstrip('@')}/{p.target_msg_id}" if p.target_channel and p.target_msg_id else (f"https://t.me/{p.target_channel.lstrip('@')}" if p.target_channel else None))
                ),
                "media_count": p.media_count,
                "status": p.status,
                "created_at": p.created_at.isoformat() if p.created_at else None
            }
            for p in items
        ]
    }


@app.delete("/api/parsed_posts/{post_id}")
async def delete_parsed_post(post_id: str, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Удалить запись о запарсенном посте из архива."""
    result = await db.execute(select(ParsedPostItem).where(ParsedPostItem.id == post_id))
    post = result.scalar_one_or_none()
    if not post:
        raise HTTPException(status_code=404, detail="Пост не найден")
    await db.delete(post)
    await db.commit()
    return {"status": "ok", "deleted_id": post_id}


@app.delete("/api/parsed_posts")
async def clear_all_parsed_posts(db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Очистить весь архив запарсенных постов."""
    await db.execute(delete(ParsedPostItem))
    await db.commit()
    return {"status": "ok", "message": "Архив запарсенных постов очищен"}


class VideoPromptTestRequest(BaseModel):
    title: str = "Кроссовки Nike Air Max"
    motion_style: str = "trending_cinematic"


@app.post("/api/video/test_prompt")
async def test_video_prompt(req: VideoPromptTestRequest, current_user: User = Depends(get_current_user)):
    """Тестовая генерация кинематографичного промта через Gemini Vision."""
    from core.video_generator import video_generator
    # Если локального тестового файла нет — создаем временный пустой кадр
    temp_test = os.path.join(os.getcwd(), "temp_media", "test_sample.jpg")
    os.makedirs(os.path.dirname(temp_test), exist_ok=True)
    if not os.path.exists(temp_test):
        from PIL import Image, ImageDraw
        im = Image.new("RGB", (600, 600), (40, 40, 40))
        d = ImageDraw.Draw(im)
        d.text((100, 280), req.title, fill=(255, 255, 255))
        im.save(temp_test)

    prompt = await video_generator.generate_ai_motion_prompt(
        image_path=temp_test,
        title=req.title,
        motion_style=req.motion_style
    )
    return {
        "status": "ok",
        "title": req.title,
        "motion_style": req.motion_style,
        "generated_prompt": prompt
    }



@app.put("/api/articles/{article_id}/stock")
async def update_article_stock(article_id: str, req: ArticleStockUpdateRequest, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Обновить остатки товара по размерам."""
    result = await db.execute(select(ArticleItem).where(ArticleItem.id == article_id))
    article = result.scalar_one_or_none()
    if not article:
        raise HTTPException(status_code=404, detail="Article not found")
    article.stock = req.stock
    await db.commit()
    return {"status": "ok", "article_code": article.article_code, "stock": article.stock}


@app.get("/api/get_album_msg_ids")
async def get_album_msg_ids(
    channel: Optional[str] = None,
    msg_id: Optional[int] = None,
    article_code: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Возвращает список ID всех сообщений альбома (всех фото) из Telegram-канала без скачивания медиа.
    Отрабатывает за 0.05 сек.
    """
    try:
        art_obj = None
        if article_code:
            res_art = await db.execute(select(ArticleItem).where(ArticleItem.article_code == article_code))
            art_obj = res_art.scalar_one_or_none()
            if art_obj:
                channel = channel or art_obj.target_channel or art_obj.source_channel
                msg_id = msg_id or art_obj.target_msg_id or art_obj.source_msg_id
                # Если в media_urls уже сохранён список ID отправленных сообщений альбома
                if art_obj.media_urls and isinstance(art_obj.media_urls, list) and len(art_obj.media_urls) > 0:
                    try:
                        cached_ids = [int(x) for x in art_obj.media_urls if str(x).isdigit()]
                        if cached_ids:
                            return {"msg_ids": cached_ids, "channel": channel}
                    except Exception:
                        pass

        if not channel or not msg_id:
            return {"msg_ids": [msg_id] if msg_id else []}

        clean_ch = channel.lstrip('@').strip()
        ch_entity = int(clean_ch) if clean_ch.lstrip('-').isdigit() else clean_ch

        if not tg_manager.client:
            return {"msg_ids": [msg_id]}

        # Получаем сообщения вокруг msg_id (±10) чтобы найти все фото одного альбома
        neighbor_ids = list(range(max(1, msg_id - 10), msg_id + 11))
        around_msgs_raw = await tg_manager.client.get_messages(ch_entity, ids=neighbor_ids)
        around_msgs = [m for m in around_msgs_raw if m is not None]

        src_msg = next((m for m in around_msgs if m.id == msg_id), None)
        if not src_msg:
            return {"msg_ids": [msg_id]}

        grouped_id = getattr(src_msg, "grouped_id", None)
        if grouped_id:
            album = [m for m in around_msgs if getattr(m, "grouped_id", None) == grouped_id]
            if album:
                album_ids = sorted([m.id for m in album])
                return {"msg_ids": album_ids, "channel": channel}

        return {"msg_ids": [msg_id], "channel": channel}
    except Exception as e:
        logger.error(f"[get_album_msg_ids] error: {e}")
        return {"msg_ids": [msg_id] if msg_id else []}


@app.get("/api/fetch_article_media")
async def fetch_article_media(
    channel: Optional[str] = None,
    msg_id: Optional[int] = None,
    article_code: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Скачивает фотографии товара из нашего канала или канала-донора.
    Если msg_id не известен, автоматически ищет пост по артикулу в канале.
    Возвращает список путей к временным файлам.
    """
    try:
        temp_dir = os.path.join(os.getcwd(), "temp_media", "bot_preview")
        os.makedirs(temp_dir, exist_ok=True)

        art_obj = None
        if article_code:
            res_art = await db.execute(select(ArticleItem).where(ArticleItem.article_code == article_code))
            art_obj = res_art.scalar_one_or_none()
            if art_obj:
                channel = channel or art_obj.target_channel or art_obj.source_channel
                msg_id = msg_id or art_obj.target_msg_id or art_obj.source_msg_id

        if not channel:
            return {"files": [], "detail": "channel not specified"}

        clean_ch = channel.lstrip('@').strip()
        ch_entity = int(clean_ch) if clean_ch.lstrip('-').isdigit() else clean_ch

        # Если msg_id не указан — ищем пост с этим артикулом в Telegram канале
        if (not msg_id or msg_id == 0) and article_code and tg_manager.client:
            try:
                search_res = await tg_manager.client.get_messages(ch_entity, search=article_code, limit=5)
                for sm in search_res:
                    if sm:
                        msg_id = sm.id
                        if art_obj:
                            art_obj.target_msg_id = sm.id
                            await db.commit()
                            logger.info(f"[fetch_article_media] Found and linked {article_code} to msg {sm.id} in {clean_ch}")
                        break
            except Exception as search_err:
                logger.warning(f"[fetch_article_media] Search for {article_code} in {clean_ch} failed: {search_err}")

        if not msg_id:
            return {"files": [], "detail": "msg_id not found"}

        # Получаем сообщения вокруг msg_id (±5) чтобы найти полный альбом
        neighbor_ids = list(range(max(1, msg_id - 5), msg_id + 6))
        around_msgs_raw = await tg_manager.client.get_messages(ch_entity, ids=neighbor_ids)
        around_msgs = [m for m in around_msgs_raw if m is not None]

        # Находим целевое сообщение
        src_msg = next((m for m in around_msgs if m.id == msg_id), None)

        # Если целевое без медиа — ищем соседнее с медиа
        if src_msg and not src_msg.media:
            for m in sorted(around_msgs, key=lambda x: abs(x.id - msg_id)):
                if m and m.media:
                    src_msg = m
                    break

        if not src_msg or not src_msg.media:
            return {"files": [], "detail": "no media found"}

        # Собираем альбом
        grouped_msgs = [src_msg]
        grouped_id = getattr(src_msg, "grouped_id", None)
        if grouped_id:
            album = [
                m for m in around_msgs
                if getattr(m, "grouped_id", None) == grouped_id and m.media
            ]
            if album:
                grouped_msgs = sorted(album, key=lambda m: m.id)

        # Скачиваем 1 главное фото для быстрого ответа бота
        file_paths = []
        for m in grouped_msgs[:1]:
            try:
                fp = await tg_manager.client.download_media(m, file=temp_dir)
                if fp and os.path.exists(fp):
                    file_paths.append(fp)
            except Exception as dl_err:
                logger.warning(f"[fetch_article_media] download failed: {dl_err}")

        return {"files": file_paths, "count": len(file_paths)}

    except Exception as e:
        logger.error(f"[fetch_article_media] error: {e}")
        return {"files": [], "detail": str(e)}


@app.get("/api/articles/{article_id}/image")
async def get_article_image(article_id: str, db: AsyncSession = Depends(get_db)):
    """
    Возвращает превью/фотографию товара по ID артикула.
    Кэширует фото на диске в temp_media/article_thumbs/{article_id}.jpg.
    """
    result = await db.execute(select(ArticleItem).where(ArticleItem.id == article_id))
    article = result.scalar_one_or_none()
    if not article:
        raise HTTPException(status_code=404, detail="Article not found")

    thumb_dir = os.path.join(os.getcwd(), "temp_media", "article_thumbs")
    os.makedirs(thumb_dir, exist_ok=True)
    cached_path = os.path.join(thumb_dir, f"{article.id}.jpg")

    if os.path.exists(cached_path) and os.path.getsize(cached_path) > 0:
        return FileResponse(cached_path, media_type="image/jpeg")

    # Если кэша нет, пробуем скачать фото из канала донора
    if article.source_channel and article.source_msg_id and await tg_manager.is_authorized():
        try:
            clean_ch = clean_channel_identifier(article.source_channel)
            neighbor_ids = list(range(max(1, article.source_msg_id - 5), article.source_msg_id + 6))
            around_msgs = await tg_manager.client.get_messages(clean_ch, ids=neighbor_ids)
            valid_msgs = [m for m in around_msgs if m is not None]

            src_msg = next((m for m in valid_msgs if m.id == article.source_msg_id), None)
            if src_msg and not src_msg.media:
                for m in sorted(valid_msgs, key=lambda x: abs(x.id - article.source_msg_id)):
                    if m and m.media:
                        src_msg = m
                        break

            if src_msg and src_msg.media:
                dl_path = await tg_manager.client.download_media(src_msg, file=cached_path)
                if dl_path and os.path.exists(dl_path):
                    return FileResponse(dl_path, media_type="image/jpeg")
        except Exception as e:
            logger.warning(f"Failed to download image for article {article.article_code}: {e}")

    raise HTTPException(status_code=404, detail="No image available for this article")


@app.get("/api/articles/code/{article_code}/image")
async def get_article_image_by_code(article_code: str, db: AsyncSession = Depends(get_db)):
    """Возвращает фотографию товара по артикулу (например ART-0001)."""
    norm_code = article_code.strip().upper().translate(str.maketrans("АВЕКМНОРСТУХ", "ABEKMHOPCTYX"))
    result = await db.execute(select(ArticleItem).where(ArticleItem.article_code == norm_code))
    article = result.scalar_one_or_none()
    if not article:
        raise HTTPException(status_code=404, detail="Article not found")
    return await get_article_image(article.id, db)


@app.put("/api/articles/{article_id}/toggle")
async def toggle_article(article_id: str, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Активировать / деактивировать товар."""
    result = await db.execute(select(ArticleItem).where(ArticleItem.id == article_id))
    article = result.scalar_one_or_none()
    if not article:
        raise HTTPException(status_code=404, detail="Article not found")
    article.is_active = not article.is_active
    await db.commit()
    return {"status": "ok", "is_active": article.is_active}


@app.delete("/api/articles/{article_id}")
async def delete_article(article_id: str, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Удалить товар."""
    result = await db.execute(select(ArticleItem).where(ArticleItem.id == article_id))
    article = result.scalar_one_or_none()
    if not article:
        raise HTTPException(status_code=404, detail="Article not found")
    if await db.scalar(select(Order.id).where(Order.article_id == article.id, Order.items.isnot(None)).limit(1)):
        raise HTTPException(409, "С этим артикулом связана заявка. Снимите товар с продажи, чтобы сохранить историю.")
    await db.delete(article)
    await db.commit()
    return {"status": "deleted"}


# ── Order Bot Config ──────────────────────────────────────────

@app.post("/api/orderbot/setup")
async def setup_order_bot(req: OrderBotConfigRequest, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Сохранить/обновить конфигурацию бота заказов.
    Автоматически запрашивает @username бота через Telegram Bot API.
    """
    import httpx as _httpx

    # Авто-определяем @username бота через Telegram Bot API
    resolved_username = req.bot_username or ""
    try:
        async with _httpx.AsyncClient(timeout=10) as hclient:
            tg_resp = await hclient.get(f"https://api.telegram.org/bot{req.bot_token}/getMe")
            if tg_resp.status_code == 200:
                tg_data = tg_resp.json()
                if tg_data.get("ok"):
                    resolved_username = tg_data["result"].get("username", resolved_username)
                    logger.info(f"[OrderBot] Resolved bot username: @{resolved_username}")
            else:
                logger.warning(f"[OrderBot] getMe failed: {tg_resp.text}")
    except Exception as e:
        logger.warning(f"[OrderBot] Could not resolve bot username: {e}")

    result = await db.execute(select(OrderBotConfig).limit(1))
    existing = result.scalar_one_or_none()
    if existing:
        existing.bot_token = req.bot_token
        existing.bot_username = resolved_username
        existing.manager_chat_id = req.manager_chat_id
        existing.manager_username = req.manager_username
        if req.welcome_message:
            existing.welcome_message = req.welcome_message
        existing.article_prefix = req.article_prefix or "ART"
        existing.is_active = True
        await db.commit()
    else:
        cfg = OrderBotConfig(
            bot_token=req.bot_token,
            bot_username=resolved_username,
            manager_chat_id=req.manager_chat_id,
            manager_username=req.manager_username,
            welcome_message=req.welcome_message or "Привет! Введите артикул товара для заказа (например: ART-0001)",
            article_prefix=req.article_prefix or "ART",
            is_active=True
        )
        db.add(cfg)
        await db.commit()
        await db.refresh(cfg)

    # Автоматически перезапускаем процесс бота заказов
    start_order_bot_subprocess()

    return {"status": "saved", "bot_username": resolved_username, "is_active": True}


@app.get("/api/orderbot/config")
async def get_order_bot_config(db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Получить текущую конфигурацию бота заказов."""
    result = await db.execute(select(OrderBotConfig).limit(1))
    cfg = result.scalar_one_or_none()
    if not cfg:
        return {"status": "not_configured", "config": None}
    return {
        "status": "ok",
        "config": {
            "id": cfg.id,
            "bot_username": cfg.bot_username,
            "manager_chat_id": cfg.manager_chat_id,
            "manager_username": cfg.manager_username,
            "welcome_message": cfg.welcome_message,
            "article_prefix": cfg.article_prefix,
            "is_active": cfg.is_active
        }
    }


ORDER_BOT_PROCESS = None

def start_order_bot_subprocess():
    """Запускает или перезапускает фоновый процесс order_bot_handler.py."""
    global ORDER_BOT_PROCESS
    if ORDER_BOT_PROCESS is not None and ORDER_BOT_PROCESS.poll() is None:
        try:
            ORDER_BOT_PROCESS.terminate()
            ORDER_BOT_PROCESS.wait(timeout=2)
        except Exception:
            pass
    try:
        # The child checks the active configuration in the configured database.
        bot_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "order_bot_handler.py")
        ORDER_BOT_PROCESS = subprocess.Popen([sys.executable, bot_script])
        logger.info(f"[OrderBot] Started order bot background process (PID {ORDER_BOT_PROCESS.pid})")
    except Exception as e:
        logger.error(f"[OrderBot] Failed to spawn order bot: {e}")


@app.post("/api/orderbot/start")
async def start_order_bot(db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Запустить Telegram-бота для приёма заказов."""
    result = await db.execute(select(OrderBotConfig).limit(1))
    cfg = result.scalar_one_or_none()
    if not cfg or not cfg.bot_token:
        raise HTTPException(status_code=400, detail="Order bot not configured. Call /api/orderbot/setup first.")
    cfg.is_active = True
    await db.commit()

    start_order_bot_subprocess()

    return {"status": "started", "message": "Order bot activated and running."}


@app.post("/api/orderbot/stop")
async def stop_order_bot(db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Остановить бота заказов."""
    global ORDER_BOT_PROCESS
    result = await db.execute(select(OrderBotConfig).limit(1))
    cfg = result.scalar_one_or_none()
    if not cfg:
        raise HTTPException(status_code=400, detail="Bot not configured")
    cfg.is_active = False
    await db.commit()

    if ORDER_BOT_PROCESS and ORDER_BOT_PROCESS.poll() is None:
        try:
            ORDER_BOT_PROCESS.terminate()
            ORDER_BOT_PROCESS = None
            logger.info("[OrderBot] Stopped order bot process.")
        except Exception as e:
            logger.warning(f"[OrderBot] Could not stop bot process: {e}")

    return {"status": "stopped"}


# ── Orders ────────────────────────────────────────────────────

def visible_orders(user):
    # A cart can only contain products from the same owner. Legacy unassigned
    # products are available to admins or a single active shop account.
    query = select(Order).join(ArticleItem, Order.article_id == ArticleItem.id)
    if user.is_admin:
        return query
    other_active = select(User.id).where(User.is_active.is_(True), User.id != user.id).exists()
    return query.where((ArticleItem.supplier_owner == str(user.id)) |
                       (ArticleItem.supplier_owner.is_(None) & ~other_active))


@app.get("/api/orders")
async def list_orders(db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Получить все заказы."""
    result = await db.execute(
        visible_orders(current_user).order_by(Order.created_at.desc()).limit(200)
    )
    orders = result.scalars().all()
    return {
        "status": "ok",
        "count": len(orders),
        "orders": [
            {
                "id": o.id,
                "article_code": o.article_code,
                "customer_name": o.customer_name,
                "customer_phone": o.customer_phone,
                "customer_username": o.customer_username,
                "selected_size": o.selected_size,
                "selected_color": o.selected_color,
                "purchase_mode": o.purchase_mode,
                "items": o.items,
                "shipment": o.shipment,
                "order_total": o.order_total,
                "foot_size_cm": o.foot_size_cm,
                "height_weight": o.height_weight,
                "supplier_message": o.supplier_message,
                "quantity": o.quantity,
                "price_at_order": o.price_at_order,
                "comment": o.comment,
                "status": o.status,
                "created_at": o.created_at.isoformat() if o.created_at else None
            }
            for o in orders
        ]
    }


@app.put("/api/orders/{order_id}/status")
async def update_order_status(order_id: str, req: OrderStatusUpdateRequest, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Обновить статус заказа."""
    result = await db.execute(visible_orders(current_user).where(Order.id == order_id))
    order = result.scalar_one_or_none()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    valid_statuses = ["new", "confirmed", "shipped", "done", "cancelled"]
    if req.status not in valid_statuses:
        raise HTTPException(status_code=400, detail=f"Invalid status. Use: {valid_statuses}")
    order.status = req.status
    await db.commit()
    return {"status": "ok", "order_id": order_id, "new_status": req.status}


# ── Unified Activity History ──────────────────────────────────

@app.get("/api/activity/history")
async def get_activity_history(db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    """
    Возвращает объединённую историю действий пользователя из базы данных:
    - Опубликованные товары и артикулы
    - Поступившие заказы
    - Обработанные посты
    """
    history_items = []

    # 1. Товарные артикулы
    res_articles = await db.execute(
        select(ArticleItem).order_by(ArticleItem.created_at.desc()).limit(100)
    )
    articles = res_articles.scalars().all()
    for a in articles:
        dt = a.created_at or datetime.utcnow()
        ch_info = f" в {a.target_channel}" if a.target_channel else ""
        price_info = f" • {a.price}" if a.price else ""
        history_items.append({
            "id": f"art-{a.id}",
            "action": f"📦 Опубликован товар {a.article_code}",
            "details": f"{a.title}{price_info}{ch_info}",
            "type": "success",
            "time": dt.strftime("%H:%M:%S"),
            "date": dt.strftime("%d.%m.%Y"),
            "timestamp": dt.timestamp()
        })

    # 2. Заказы покупателей
    res_orders = await db.execute(
        visible_orders(current_user).order_by(Order.created_at.desc()).limit(50)
    )
    orders = res_orders.scalars().all()
    for o in orders:
        dt = o.created_at or datetime.utcnow()
        size_str = f", разм: {o.selected_size}" if o.selected_size else ""
        color_str = f", цвет: {o.selected_color}" if getattr(o, 'selected_color', None) else ""
        history_items.append({
            "id": f"ord-{o.id}",
            "action": f"🛍️ Заявка #{o.id[-6:].upper()} · {o.quantity or 1} шт.",
            "details": f"Покупатель: {o.customer_name or 'Клиент'} ({o.customer_phone or 'тел. не указан'}{size_str}{color_str})",
            "type": "success",
            "time": dt.strftime("%H:%M:%S"),
            "date": dt.strftime("%d.%m.%Y"),
            "timestamp": dt.timestamp()
        })

    # 3. Опубликованные посты
    res_posts = await db.execute(
        select(Post).order_by(Post.created_at.desc()).limit(50)
    )
    posts = res_posts.scalars().all()
    for p in posts:
        dt = p.created_at or datetime.utcnow()
        status_type = "success" if p.status == "published" else ("error" if p.status == "failed" else "warning")
        action_name = "📝 Опубликован пост" if p.status == "published" else ("⚠️ Пропущен пост" if p.status == "duplicate" else "🤖 Обработан пост")
        details_text = p.summary or (p.processed_text[:90] + "..." if p.processed_text else "Пост обработан")
        history_items.append({
            "id": f"post-{p.id}",
            "action": action_name,
            "details": details_text,
            "type": status_type,
            "time": dt.strftime("%H:%M:%S"),
            "date": dt.strftime("%d.%m.%Y"),
            "timestamp": dt.timestamp()
        })

    # Сортируем по времени (свежие сверху)
    history_items.sort(key=lambda x: x.get("timestamp", 0), reverse=True)

    return {
        "status": "ok",
        "count": len(history_items),
        "history": history_items[:150]
    }


# ============================================================
# Telegram Mini App Sync API Endpoints
# ============================================================

class MiniAppPublishRequest(BaseModel):
    title: Optional[str] = "Новый товар/пост"
    text: str
    price: Optional[str] = None
    original_price: Optional[str] = None
    media_urls: List[str] = []
    source_channel: Optional[str] = None
    target_channel: Optional[str] = None
    category: Optional[str] = "Store"

@app.post("/api/miniapp/publish")
async def publish_to_miniapp(req: MiniAppPublishRequest, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Публикует переписанный пост/товар напрямую в БД Telegram Mini App."""
    from database.models import MiniAppPost
    new_item = MiniAppPost(
        title=req.title or (req.text[:40] + "..."),
        text=req.text,
        price=req.price,
        original_price=req.original_price,
        media_urls=req.media_urls,
        source_channel=req.source_channel,
        target_channel=req.target_channel,
        category=req.category or "Store"
    )
    db.add(new_item)
    await db.commit()
    await db.refresh(new_item)
    return {"status": "ok", "miniapp_post_id": new_item.id, "item": {
        "id": new_item.id,
        "title": new_item.title,
        "price": new_item.price,
        "text": new_item.text,
        "media_urls": new_item.media_urls,
        "published_at": new_item.published_at.isoformat() if new_item.published_at else None
    }}

@app.get("/api/miniapp/feed")
async def get_miniapp_feed(db: AsyncSession = Depends(get_db)):
    """Возвращает список товаров/постов для ленты Telegram Mini App."""
    from database.models import MiniAppPost
    result = await db.execute(select(MiniAppPost).order_by(MiniAppPost.published_at.desc()).limit(50))
    posts = result.scalars().all()
    return {
        "status": "ok",
        "count": len(posts),
        "feed": [
            {
                "id": p.id,
                "title": p.title,
                "text": p.text,
                "price": p.price,
                "original_price": p.original_price,
                "media_urls": p.media_urls or [],
                "source_channel": p.source_channel,
                "target_channel": p.target_channel,
                "category": p.category,
                "views_count": p.views_count,
                "published_at": p.published_at.isoformat() if p.published_at else None
            }
            for p in posts
        ]
    }

@app.delete("/api/miniapp/feed/{post_id}")
async def delete_miniapp_post(post_id: str, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Удаляет пост из Mini App."""
    from database.models import MiniAppPost
    result = await db.execute(select(MiniAppPost).where(MiniAppPost.id == post_id))
    post = result.scalar_one_or_none()
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")
    await db.delete(post)
    await db.commit()
    return {"status": "deleted", "id": post_id}


# ============================================================
# Внутренняя функция: перезапуск listener
# ============================================================

async def _restart_listeners():
    """
    Читает все активные проекты из БД, группирует их по владельцам (user_id)
    и регистрирует event handlers на КЛИЕНТЕ КАЖДОГО пользователя.
    Пользователи больше не делят один Telegram-аккаунт.
    Безопасно вызывать многократно — каждый раз очищает старые handlers.
    """
    from database.session import async_session
    from telegram_service.listener import register_listeners
    from core.brain import brain  # noqa: F401 (импорт нужен для регистрации pipeline)

    async with async_session() as session:
        result = await session.execute(
            select(Project)
            .where(Project.is_active == True)
            .options(selectinload(Project.donors))
        )
        active_projects = result.scalars().all()

    if not active_projects:
        logger.info("No active projects — listener not started.")
        return

    # Группируем каналы-доноры по владельцу проекта
    by_user: dict = {}
    for project in active_projects:
        channels = by_user.setdefault(project.user_id, [])
        for donor in project.donors:
            if donor.telegram_id not in channels:
                channels.append(donor.telegram_id)

    from database.models import User as UserModel

    for user_id, donor_channels in by_user.items():
        try:
            async with async_session() as s:
                u_res = await s.execute(select(UserModel).where(UserModel.id == user_id))
                user = u_res.scalar_one_or_none()
            if not user:
                logger.warning(f"[Listeners] Project owner {user_id} not found in DB — skip")
                continue
            try:
                client = await user_clients.get_client(user)
            except ValueError as e:
                logger.warning(f"[Listeners] No Telegram session for user {user_id}: {e}")
                continue

            # Очищаем старые handlers ТОЛЬКО этого клиента и ставим новые
            try:
                for handler, _ in list(client.list_event_handlers()):
                    client.remove_event_handler(handler)
            except Exception as e:
                logger.warning(f"[Listeners] Could not clear handlers for user {user_id}: {e}")
            await register_listeners(client, chat_ids=donor_channels)
            logger.info(
                f"[Listeners] Registered {len(donor_channels)} donor(s) for user {user_id}"
            )
        except Exception as e:
            logger.error(f"[Listeners] Failed to register for user {user_id}: {e}")


# ============================================================
# Точка входа
# ============================================================

async def fetch_product_parser_posts(donor, limit, user):
    return await batch_fetch(FetchRequest(channel=donor, limit=limit), user, None)


def store_editor(prompt, user):
    async def edit(title, rule):
        from database.session import async_session
        async with async_session() as db:
            return await ai_rewrite(RewriteRequest(text=title, prompt=f"{prompt or ''}\n\n{rule}",
                                                   mode="product"), db, user)
    return edit


async def prepare_product_parser_post(req, post, donor, user):
    from core.donor_sanitizer import sanitize_donor_text
    from core.product_pricing import prices
    from database.session import async_session
    calculated = prices(post["text"], req) if req.module == "store" else {}
    if req.module == "store":
        if not calculated:
            raise UnsafeCard("Цена отсутствует или неоднозначна")
        editor = store_editor(req.prompt, user) if req.prompt.strip() else None
        text = await prepare_card(post["text"], req, calculated, editor)
    else:
        text = sanitize_donor_text(post["text"])
        if req.prompt.strip() and text:
            async with async_session() as db:
                result = await ai_rewrite(RewriteRequest(text=text, prompt=req.prompt, mode="news"), db, user)
                text = result["rewritten_text"]
    article_id = None
    if req.module == "store" and req.create_articles:
        async with async_session() as db:
            result = await create_article(ArticleCreateRequest(
                title=text.splitlines()[0][:120], description=text, original_text=post["text"],
                price=f"{calculated['retail']} {req.currency}" if calculated else None,
                wholesale_price=f"{calculated['wholesale']} {req.currency}" if "wholesale" in calculated else None,
                drop_price=f"{calculated['drop']} {req.currency}" if "drop" in calculated else None,
                currency=req.currency, source_channel=donor, target_channel=req.targets[0],
                category=card_category(post["text"]) or "Товар", source_msg_id=post["id"], article_prefix=req.article_prefix), db, user)
            article_id = result["article_id"]
            text += f"\n\n🏷️ Артикул: {result['article_code']}"
            bot_config = (await db.execute(select(OrderBotConfig).limit(1))).scalar_one_or_none()
            if bot_config and bot_config.bot_username:
                text += f"\n👉 [🛒 Заказать](https://t.me/{bot_config.bot_username.lstrip('@')}?start={result['article_code']})"
    if not text.strip():
        raise ValueError("После очистки описание пустое. Товар не опубликован.")
    return text, article_id


from core.product_parser import configure as configure_product_parser
configure_product_parser(fetch_product_parser_posts, prepare_product_parser_post, clean_channel_identifier)


if __name__ == "__main__":
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host=host, port=port, reload=False)





