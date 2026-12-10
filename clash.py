import asyncio
import base64
import html
import json
import logging
import os
import signal
import sys
import time
import hmac
import hashlib
import urllib.parse
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from io import BytesIO
from urllib.parse import quote

import requests
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramConflictError,
    TelegramForbiddenError,
    TelegramUnauthorizedError,
)
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    BufferedInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    ChatMemberUpdated,
    Message,
    ReplyKeyboardRemove,
    WebAppInfo,
)
from PIL import Image, ImageDraw, ImageFont
from settings import load_settings

try:
    import clashapi 
except Exception:  
    clashapi = None

try:
    import asyncpg
except Exception:
    asyncpg = None

def _load_local_env(filename: str = ".env") -> None:
    env_path = os.path.join(os.path.dirname(__file__), filename)
    if not os.path.exists(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                if not key or key in os.environ:
                    continue
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
                    value = value[1:-1]
                os.environ[key] = value
    except Exception:
        pass


_load_local_env()

_SETTINGS = load_settings()

TELEGRAM_BOT_TOKEN: str = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()

CLASH_EMAIL: str = (os.environ.get("CLASH_EMAIL") or "").strip()
CLASH_PASSWORD: str = (os.environ.get("CLASH_PASSWORD") or "").strip()

CLAN_TAG: str = _SETTINGS.clan_tag

CLAN_DISPLAY_NAME: str = _SETTINGS.clan_display_name

_CLAN_NAME_CACHED: str | None = None
_CLAN_WARLEAGUE_CACHED: str | None = None

OWNER_USER_ID: int = _SETTINGS.owner_user_id
CHAT_ID: int = _SETTINGS.chat_id
CHAT_MAIN_THREAD_ID: int = 0
CHAT_ADMIN_THREAD_ID: int = 0                                    
DATABASE_URL: str = (os.environ.get("DATABASE_URL") or "").strip()                                                                             
_RENDER_EXTERNAL_URL = (os.environ.get("RENDER_EXTERNAL_URL") or "").strip()
_RENDER_EXTERNAL_HOSTNAME = (os.environ.get("RENDER_EXTERNAL_HOSTNAME") or "").strip()
_PUBLIC_BASE_URL_ENV = (os.environ.get("PUBLIC_BASE_URL") or "").strip()
PUBLIC_BASE_URL: str = (
    _RENDER_EXTERNAL_URL
    or (f"https://{_RENDER_EXTERNAL_HOSTNAME}" if _RENDER_EXTERNAL_HOSTNAME else "")
    or _PUBLIC_BASE_URL_ENV
    or "http://localhost:10000"
)

_pg_pool: object | None = None
_links_cache: dict[str, int] = {}                               
_links_cache_loaded_at: float = 0.0
LINKS_CACHE_TTL_SECONDS: int = 300             
_tg_links_cache: dict[int, dict] = {}                                                        
_tg_links_cache_loaded_at: float = 0.0                                        
_BOT_INSTANCE: Bot | None = None
_BOT_USERNAME: str = ""
_poll_lock_conn: object | None = None                       
LOCAL_UTC_OFFSET_HOURS: int = 5
LOCAL_TZ = timezone(timedelta(hours=LOCAL_UTC_OFFSET_HOURS))
COC_API_BASE: str = "https://api.clashofclans.com/v1"
REQUEST_TIMEOUT: int = 10
TOKEN_RETRY_ATTEMPTS: int = 3
TOKEN_RETRY_DELAY: int = 10   
_clash_token: str = ""
_clash_token_source: str = "unset"                        
_notify_tasks: dict[int, asyncio.Task] = {}
_broadcast_sent: dict[str, dict[str, float]] = {}                                                            
SHUTDOWN_EVENT = asyncio.Event()
_restart_requested = False
PROCESS_STARTED_AT = time.monotonic()
HEAVY_REQUEST_LIMIT = 5
HEAVY_REQUEST_WINDOW_SECONDS = 60
_heavy_request_times: dict[int, deque[float]] = defaultdict(deque)
WAR_NOTIFICATION_MAX_ATTEMPTS = 10
WAR_NOTIFICATION_LEASE_SECONDS = 120
_startup_ready = False
_startup_error = "starting"
_bot_connected = False
logging.basicConfig(
    level=getattr(logging, (os.environ.get("LOG_LEVEL") or "INFO").upper(), logging.INFO),
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger("coc_bot")
def miniapp_url() -> str:
    base = (PUBLIC_BASE_URL or "").strip().rstrip("/")
    if not base:
        base = "http://localhost:10000"
    return f"{base}/webapp"
def miniapp_https_url() -> str | None:
    """
    Telegram Web Apps require HTTPS URLs.
    Returns HTTPS URL for WebApp button or None if unavailable (e.g. local http://).
    """
    url = miniapp_url().strip()
    if url.lower().startswith("https://"):
        return url
    return None
DEVPORTAL_BASE: str = "https://developer.clashofclans.com"
DEVPORTAL_SCOPE: str = "clash"
DEVPORTAL_KEY_NAME: str = "coc-telegram-bot"
DEVPORTAL_KEY_DESCRIPTION: str = "Auto-generated by telegram bot (clash.py)"
def _decode_jwt_payload(jwt_token: str) -> dict:
    """
    Decode the payload part of a JWT without verifying signature.
    Used only to extract the current IP provided by the CoC developer portal login.
    """
    parts = jwt_token.split(".")
    if len(parts) < 2:
        raise ValueError("Invalid JWT format (expected 3 parts).")

    payload_b64 = parts[1]
    padding = "=" * (-len(payload_b64) % 4)
    payload_bytes = base64.urlsafe_b64decode(payload_b64 + padding)
    payload = json.loads(payload_bytes.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("JWT payload is not a JSON object.")
    return payload
def _extract_ip_from_login_token(temporary_api_token: str) -> str:
    """
    Extract current public IP address from the developer portal temporary API token.
    """
    payload = _decode_jwt_payload(temporary_api_token)

    limits = payload.get("limits", [])
    if isinstance(limits, list):
        for limit in limits:
            if not isinstance(limit, dict):
                continue
            cidrs = limit.get("cidrs", [])
            if not isinstance(cidrs, list):
                continue
            for cidr in cidrs:
                if isinstance(cidr, str) and "/" in cidr:
                    ip = cidr.split("/", 1)[0].strip()
                    if ip:
                        return ip

    raise ValueError("Could not extract current IP from temporaryAPIToken payload.")
def _devportal_get_or_create_token() -> str:
    """
    Login to the CoC developer portal and ensure a key exists for the current IP.

    This replaces the unofficial `clashapi` behavior and fixes a common failure mode:
    when the account has zero keys, some wrappers return an empty list instead of creating one.
    """
    session = requests.Session()

    login = session.post(
        url=f"{DEVPORTAL_BASE}/api/login",
        json={"email": CLASH_EMAIL, "password": CLASH_PASSWORD},
        timeout=REQUEST_TIMEOUT,
    )
    if not login.ok:
        raise RuntimeError(f"Developer portal login failed (HTTP {login.status_code}).")

    login_json = login.json()
    temporary_token = login_json.get("temporaryAPIToken")
    if not isinstance(temporary_token, str) or not temporary_token:
        raise RuntimeError("Developer portal login did not return temporaryAPIToken.")

    current_ip = _extract_ip_from_login_token(temporary_token)

    keys_resp = session.post(
        url=f"{DEVPORTAL_BASE}/api/apikey/list",
        json={},
        timeout=REQUEST_TIMEOUT,
    )
    keys_json = keys_resp.json() if keys_resp.ok else {}
    keys = keys_json.get("keys", [])
    if not isinstance(keys, list):
        keys = []

                                                             
    for key in keys:
        if not isinstance(key, dict):
            continue
        cidr_ranges = key.get("cidrRanges", [])
        if (
            isinstance(cidr_ranges, list)
            and any(
                isinstance(cidr, str) and cidr.split("/", 1)[0] == current_ip
                for cidr in cidr_ranges
            )
            and isinstance(key.get("key"), str)
            and key.get("key")
        ):
            return key["key"]

                                                          
    created = session.post(
        url=f"{DEVPORTAL_BASE}/api/apikey/create",
        json={
            "cidrRanges": [current_ip],
            "description": DEVPORTAL_KEY_DESCRIPTION,
            "name": DEVPORTAL_KEY_NAME,
            "scopes": [DEVPORTAL_SCOPE],
        },
        timeout=REQUEST_TIMEOUT,
    )
    if not created.ok:
        raise RuntimeError(f"Failed to create developer portal key (HTTP {created.status_code}).")

                                                         
    keys_resp = session.post(
        url=f"{DEVPORTAL_BASE}/api/apikey/list",
        json={},
        timeout=REQUEST_TIMEOUT,
    )
    keys_json = keys_resp.json() if keys_resp.ok else {}
    keys = keys_json.get("keys", [])
    if not isinstance(keys, list):
        keys = []

    for key in keys:
        if not isinstance(key, dict):
            continue
        cidr_ranges = key.get("cidrRanges", [])
        if (
            isinstance(cidr_ranges, list)
            and any(
                isinstance(cidr, str) and cidr.split("/", 1)[0] == current_ip
                for cidr in cidr_ranges
            )
            and isinstance(key.get("key"), str)
            and key.get("key")
        ):
            return key["key"]

    raise RuntimeError("Developer portal key creation succeeded, but no key could be read back.")


def get_clash_token() -> str:
    """
    Retrieve a Clash of Clans API token.

    Uses `clashapi` (required) to keep keys updated for dynamic IP.
    If the developer account has no keys yet and `clashapi` returns an empty list,
    we create a key via the developer portal once, then `clashapi` can manage it.
    Retries up to TOKEN_RETRY_ATTEMPTS times on failure.

    Returns:
        str: A valid API bearer token.

    Raises:
        RuntimeError: If all retry attempts are exhausted.
    """
    global _clash_token, _clash_token_source

    if clashapi is None:
        logger.critical(
            "`clashapi` is required but could not be imported. Install it or fix your environment."
        )
        raise RuntimeError("clashapi is not installed")

    for attempt in range(1, TOKEN_RETRY_ATTEMPTS + 1):
        try:
            logger.info(
                "Attempting to fetch Clash of Clans API token "
                "(attempt %d/%d)...",
                attempt,
                TOKEN_RETRY_ATTEMPTS,
            )

                                                                
            tokens = clashapi.coc(CLASH_EMAIL, CLASH_PASSWORD)
            if isinstance(tokens, (list, tuple)) and tokens and isinstance(tokens[0], str) and tokens[0]:
                token = tokens[0]
            else:
                                                                                            
                logger.warning(
                    "clashapi returned no keys. Creating a developer portal key for this IP once..."
                )
                _devportal_get_or_create_token()
                tokens = clashapi.coc(CLASH_EMAIL, CLASH_PASSWORD)
                if not isinstance(tokens, (list, tuple)) or not tokens or not isinstance(tokens[0], str) or not tokens[0]:
                    raise ValueError(f"clashapi returned an unexpected response: {tokens!r}")
                token = tokens[0]

            _clash_token = token
            _clash_token_source = "clashapi"
            logger.info("Successfully retrieved Clash of Clans API token.")
            return _clash_token

        except Exception as exc:
            logger.error(
                "Failed to retrieve token on attempt %d/%d: %s",
                attempt,
                TOKEN_RETRY_ATTEMPTS,
                exc,
            )

            if attempt < TOKEN_RETRY_ATTEMPTS:
                logger.warning(
                    "Retrying in %d seconds...", TOKEN_RETRY_DELAY
                )
                time.sleep(TOKEN_RETRY_DELAY)
            else:
                logger.critical(
                    "All %d token retrieval attempts exhausted. "
                    "Cannot start the bot. "
                    "Fix: check developer portal credentials and make sure the account can create API keys.",
                    TOKEN_RETRY_ATTEMPTS,
                )
                raise RuntimeError("Clash of Clans API token could not be retrieved")

                                                          
    raise RuntimeError("Clash of Clans API token could not be retrieved")


def refresh_token() -> str:
    """
    Force-refresh the Clash of Clans API token.
    Called automatically when a 403 or 401 response is detected.

    Returns:
        str: A new valid API bearer token.
    """
    logger.warning("Token expired or unauthorized. Refreshing token...")
    return get_clash_token()
def encode_tag(tag: str) -> str:
    """
    Encode a Clash of Clans tag for use in URL paths.
    Replaces '#' with '%23' as required by the API.

    Args:
        tag: Raw clan/player tag (with or without #).

    Returns:
        str: URL-encoded tag string.
    """
    tag = tag.strip()

                                                             
    if tag.lower().startswith("%23"):
        tag = "#" + tag[3:]

    if not tag.startswith("#"):
        tag = "#" + tag
    return quote(tag, safe="")


def clash_get(endpoint: str, retry_on_auth: bool = True) -> dict | None:
    """
    Perform a GET request to the Clash of Clans API.
    Automatically injects the current bearer token.
    Handles token refresh on 401/403 responses.

    Args:
        endpoint: API endpoint path (e.g. '/clans/%23TAG').
        retry_on_auth: Whether to retry with a fresh token on auth errors.

    Returns:
        dict | None: Parsed JSON response, or None on failure.
    """
    global _clash_token

    if not _clash_token:
        get_clash_token()

    url = f"{COC_API_BASE}{endpoint}"
    headers = {
        "Authorization": f"Bearer {_clash_token}",
        "Accept": "application/json",
    }

    try:
        logger.info("GET %s", url)
        response = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT)

                                                         
        if response.status_code in (401, 403):
            if retry_on_auth:
                logger.warning(
                    "Auth error %d on %s. Refreshing token...",
                    response.status_code,
                    endpoint,
                )
                refresh_token()
                return clash_get(endpoint, retry_on_auth=False)
            else:
                logger.error(
                    "Auth error %d persists after token refresh: %s",
                    response.status_code,
                    endpoint,
                )
                return None

                              
        if response.status_code == 429:
            logger.warning("[COC_API] rate_limited endpoint=%s", endpoint)
            return {"_error": "rate_limit"}

                                           
        if response.status_code == 503:
            try:
                payload = response.json()
            except Exception:
                payload = {}
            reason = str(payload.get("reason", "") or "")
            if reason == "inMaintenance":
                logger.warning("Clash API maintenance mode (503). Endpoint: %s", endpoint)
                return {"_error": "maintenance"}
            logger.warning("Clash API service unavailable (503). Endpoint: %s", endpoint)
            return {"_error": "service_unavailable"}

                          
        if response.status_code == 404:
            logger.info("Resource not found: %s", endpoint)
            return {"_error": "not_found"}

                             
        if response.status_code != 200:
            logger.error(
                "API returned status %d for endpoint: %s | Body: %s",
                response.status_code,
                endpoint,
                response.text[:200],
            )
            return None

        return response.json()

    except requests.exceptions.Timeout:
        logger.error("Request timed out for endpoint: %s", endpoint)
        return {"_error": "timeout"}

    except requests.exceptions.ConnectionError as exc:
        logger.error("Connection error for endpoint %s: %s", endpoint, exc)
        return {"_error": "connection"}

    except requests.exceptions.RequestException as exc:
        logger.error("Request exception for endpoint %s: %s", endpoint, exc)
        return None

    except Exception as exc:
        logger.error("Unexpected error during GET %s: %s", endpoint, exc)
        return None


def get_clan_info(clan_tag: str) -> dict | None:
    """Fetch full clan information by tag."""
    encoded = encode_tag(clan_tag)
    return clash_get(f"/clans/{encoded}")


def get_clan_members(clan_tag: str) -> dict | None:
    """Fetch list of clan members by clan tag."""
    encoded = encode_tag(clan_tag)
    return clash_get(f"/clans/{encoded}/members")


def get_current_war(clan_tag: str) -> dict | None:
    """Fetch current war information for a clan."""
    encoded = encode_tag(clan_tag)
    return clash_get(f"/clans/{encoded}/currentwar")


def get_player_info(player_tag: str) -> dict | None:
    """Fetch player information by player tag."""
    encoded = encode_tag(player_tag)
    return clash_get(f"/players/{encoded}")
def get_error_message(error_key: str) -> str:
    """
    Return a user-friendly error message for known API error keys.

    Args:
        error_key: Error identifier from API response.

    Returns:
        str: Human-readable HTML-formatted error string.
    """
    messages = {
        "not_found": (
            "❌ <b>Не найдено</b>\n"
            "Клан/игрок с таким тегом не найден.\n"
            "Проверь тег и попробуй ещё раз."
        ),
        "rate_limit": (
            "⏳ <b>Слишком много запросов</b>\n"
            "Подожди немного и повтори попытку."
        ),
        "timeout": (
            "🌐 <b>Таймаут</b>\n"
            "Сервис отвечает слишком долго.\n"
            "Попробуй ещё раз через несколько секунд."
        ),
        "connection": (
            "🔌 <b>Нет соединения</b>\n"
            "Не удаётся подключиться к сервису.\n"
            "Попробуй позже."
        ),
        "maintenance": (
            "🛠 <b>Техработы</b>\n"
            "Сервис сейчас на обслуживании.\n"
            "Это не ошибка бота — попробуй позже."
        ),
        "service_unavailable": (
            "⚠️ <b>Сервис недоступен</b>\n"
            "Сервис временно недоступен.\n"
            "Попробуй ещё раз через пару минут."
        ),
    }
    return messages.get(
        error_key,
        "⚠️ <b>Ошибка</b>\nЧто-то пошло не так. Попробуй ещё раз.",
    )


def format_number(value: int | None) -> str:
    """Format a number with thousands separators, or return 'N/A'."""
    if value is None:
        return "N/A"
    return f"{value:,}"


def get_role_emoji(role: str) -> str:
    """Return an emoji representing a clan member's role."""
    role_map = {
        "leader": "👑",
        "coLeader": "⭐",
        "admin": "🔷",
        "elder": "🔹",
        "member": "👤",
    }
    return role_map.get(role, "👤")


def get_role_label(role: str) -> str:
    """Return a readable label for a clan member role."""
    role_map = {
        "leader": "Лидер",
        "coLeader": "Соруководитель",
        "admin": "Старейшина",
        "elder": "Старейшина",
        "member": "Участник",
    }
    return role_map.get(role, role.capitalize())


def get_war_state_emoji(state: str) -> str:
    """Return an emoji for the current war state."""
    state_map = {
        "notInWar": "😴",
        "preparation": "⚔️",
        "inWar": "🔥",
        "warEnded": "🏁",
    }
    return state_map.get(state, "❓")


def validate_tag(tag: str) -> bool:
    """
    Basic validation of a Clash of Clans tag.

    Args:
        tag: Raw tag string from user input.

    Returns:
        bool: True if tag appears valid, False otherwise.
    """
    raw = tag.strip()
    if raw.lower().startswith("%23"):
        raw = "#" + raw[3:]
    cleaned = raw.lstrip("#").upper()
    allowed_chars = set("0289PYLQGRJCUV")
    return 3 <= len(cleaned) <= 12 and all(c in allowed_chars for c in cleaned)


def check_api_error(data: dict | None, context: str = "") -> str | None:
    """
    Check if an API response contains an error.

    Args:
        data: API response dict.
        context: Human-readable context for logging.

    Returns:
        str | None: Formatted error message if error found, None otherwise.
    """
    if data is None:
        logger.warning("API returned None for: %s", context)
        return "⚠️ <b>Ошибка</b>\nНе удалось получить данные. Попробуй ещё раз."

    error_key = data.get("_error")
    if error_key:
        return get_error_message(error_key)

    return None
def extract_tag_arg(text: str, default_tag: str | None = None) -> str | None:
    """
    Extract a single tag argument from a command text.

    Supports tags like "#ABC" or "%23ABC". Returns:
    - default_tag if no argument provided
    - None if an argument is provided but invalid
    """
    parts = (text or "").split(maxsplit=1)
    if len(parts) < 2:
        return default_tag

    tag = parts[1].strip().split()[0]
    if not validate_tag(tag):
        return None
    return tag
def _registration_menu_button(chat_type: str) -> InlineKeyboardButton:
    """
    WebApp buttons are allowed only in private chats. In groups we must use a URL button.
    """
    ct = (chat_type or "").lower()
    wa_url = miniapp_https_url()
    if ct == "private" and wa_url:
        return InlineKeyboardButton(text="✅ Зарегистрироваться", web_app=WebAppInfo(url=wa_url))
    if ct == "private" and not wa_url:
        return InlineKeyboardButton(text="✅ Зарегистрироваться", callback_data="menu:webapp")

    uname = (_BOT_USERNAME or "").strip().lstrip("@")
    if uname:
        return InlineKeyboardButton(text="✅ Зарегистрироваться", url=f"https://t.me/{uname}?start=reg")
    return InlineKeyboardButton(text="✅ Зарегистрироваться", callback_data="menu:webapp")


def main_menu_keyboard(page: int = 1, chat_type: str = "supergroup") -> InlineKeyboardMarkup:
    if page == 2:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="🔎 Поиск", callback_data="menu:find"),
                    InlineKeyboardButton(text="🔗 Ссылка клана", callback_data="menu:link"),
                ],
                [_registration_menu_button(chat_type)],
                [InlineKeyboardButton(text="⬅️ Назад", callback_data="menu:back")],
            ]
        )

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🏰 Клан", callback_data="menu:clan"),
                InlineKeyboardButton(text="👥 Участники", callback_data="menu:members:1"),
            ],
            [
                InlineKeyboardButton(text="⚔️ Война", callback_data="menu:war"),
                InlineKeyboardButton(text="🏅 ЛВК", callback_data="menu:cwl"),
            ],
            [
                InlineKeyboardButton(text="🏆 Топ", callback_data="menu:top"),
                InlineKeyboardButton(text="🎁 Донаты", callback_data="menu:donations"),
            ],
            [
                InlineKeyboardButton(text="👑 Руководство", callback_data="menu:leaders"),
                InlineKeyboardButton(text="🔔 Уведомления", callback_data="menu:notify"),
            ],
            [
                InlineKeyboardButton(text="📜 Журнал войн", callback_data="menu:warlog"),
                InlineKeyboardButton(text="🏚️ Столица", callback_data="menu:capital"),
            ],
            [InlineKeyboardButton(text="📊 Статистика игрока", callback_data="menu:pstats")],
            [_registration_menu_button(chat_type)],
            [InlineKeyboardButton(text="➕ Ещё", callback_data="menu:more")],
        ]
    )
def menu_keyboard_for(user_id: int | None, page: int = 1, chat_type: str = "supergroup") -> InlineKeyboardMarkup:
    """
    Show admin-only buttons only for OWNER_USER_ID.
    """
    kb = main_menu_keyboard(page, chat_type=chat_type)
    try:
        uid = int(user_id or 0)
    except Exception:
        uid = 0
    if uid == int(OWNER_USER_ID):
        return kb
                                        
    filtered: list[list[InlineKeyboardButton]] = []
    for row in kb.inline_keyboard:
        new_row = [
            b
            for b in row
            if not (getattr(b, "callback_data", None) == "menu:notify")
        ]
        if new_row:
            filtered.append(new_row)
    return InlineKeyboardMarkup(inline_keyboard=filtered)
def back_to_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="⬅️ Меню", callback_data="menu:home")]]
    )
def _thread_id_from_message(message: Message | None) -> int | None:
    """
    Return Telegram forum topic thread id for this message, if any.
    In forum supergroups, sending without message_thread_id goes to "General".
    """
    if not message:
        return None
    try:
        tid = getattr(message, "message_thread_id", None)
        return int(tid) if tid is not None else None
    except Exception:
        return None
async def _answer_in_thread(message: Message, text: str, **kwargs):
    """
    Answer in the same topic thread (if chat has Topics enabled).
    """
    tid = _thread_id_from_message(message)
    if tid is not None and "message_thread_id" not in kwargs:
        kwargs["message_thread_id"] = tid
    return await message.answer(text, **kwargs)
async def _clear_legacy_reply_keyboard(message: Message) -> None:
    """
    If an old ReplyKeyboard is still shown (from older bot versions), hide it.
    Inline keyboards don't remove reply keyboards automatically.
    """
    try:
        tid = _thread_id_from_message(message)
        tmp = await message.bot.send_message(
            chat_id=message.chat.id,
            text=" ",
            reply_markup=ReplyKeyboardRemove(),
            message_thread_id=tid,
        )
        try:
            await message.bot.delete_message(message.chat.id, tmp.message_id)
        except Exception:
            pass
    except Exception:
        pass


def _group_startup_menu_text(bot_username: str | None) -> str:
    uname = (bot_username or "").strip()
    suffix = f"@{uname}" if uname and not uname.startswith("@") else (uname if uname else "")
    start_hint = f"<code>/start{suffix}</code>" if suffix else "<code>/start</code>"
    return (
        "📌 <b>Меню бота</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "Открывай меню кнопками ниже.\n"
        f"Если нужно вызвать командой — {start_hint}."
    )


async def _prime_group_menu(bot: Bot) -> None:
    """
    Helps group usage when Privacy Mode is enabled:
    Telegram may deliver general commands only when this bot was the last bot to send a message.
    We post a single menu message with inline buttons to CHAT_ID so users can interact via callbacks.
    """
    try:
        if not isinstance(CHAT_ID, int) or int(CHAT_ID) == 0:
            return
        tid: int | None = None
        try:
            if int(CHAT_MAIN_THREAD_ID or 0) > 0:
                tid = int(CHAT_MAIN_THREAD_ID)
        except Exception:
            tid = None

        try:
            me = await bot.get_me()
            uname = getattr(me, "username", None)
        except Exception:
            uname = None

        await bot.send_message(
            CHAT_ID,
            _group_startup_menu_text(uname),
            parse_mode="HTML",
            disable_web_page_preview=True,
            disable_notification=True,
            reply_markup=menu_keyboard_for(None, 1, chat_type="supergroup"),
            message_thread_id=tid,
        )
    except Exception as exc:
        logger.warning("Group menu prime skipped (%s)", exc)


def members_pager_keyboard(page: int, total_pages: int, chunk: list[dict]) -> InlineKeyboardMarkup:
    nav_row: list[InlineKeyboardButton] = []
    if page > 1:
        nav_row.append(
            InlineKeyboardButton(text="⬅️", callback_data=f"menu:members:{page - 1}")
        )
    nav_row.append(InlineKeyboardButton(text=f"📄 {page}/{total_pages}", callback_data="noop"))
    if page < total_pages:
        nav_row.append(
            InlineKeyboardButton(text="➡️", callback_data=f"menu:members:{page + 1}")
        )

    keyboard: list[list[InlineKeyboardButton]] = []
    if nav_row:
        keyboard.append(nav_row)

                                         
    if chunk:
        row: list[InlineKeyboardButton] = []
        for idx, m in enumerate(chunk, start=1):
            tag = _norm_tag(m.get("tag")).lstrip("#")
            row.append(
                InlineKeyboardButton(
                    text=str(idx),
                    callback_data=f"menu:member:{page}:{tag}",
                )
            )
            if len(row) == 5:
                keyboard.append(row)
                row = []
        if row:
            keyboard.append(row)

    keyboard.append([InlineKeyboardButton(text="🔎 Поиск", callback_data="menu:find")])
    keyboard.append([InlineKeyboardButton(text="⬅️ Меню", callback_data="menu:home")])
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def cwl_rounds_keyboard(round_count: int) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for i in range(1, round_count + 1):
        row.append(InlineKeyboardButton(text=f"Раунд {i}", callback_data=f"cwl:round:{i}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text="⬅️ Меню", callback_data="menu:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _edit_or_send(message: Message, text: str, reply_markup: InlineKeyboardMarkup) -> None:
    try:
        await message.edit_text(
            text,
            parse_mode="HTML",
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
    except Exception:
        await _answer_in_thread(
            message,
            text,
            parse_mode="HTML",
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )


async def _api(func, *args, **kwargs):
    started = time.perf_counter()
    result = await asyncio.to_thread(func, *args, **kwargs)
    logger.debug("[COC_API] call=%s duration=%.3fs", getattr(func, "__name__", "unknown"), time.perf_counter() - started)
    return result


def _consume_heavy_request(telegram_user_id: int) -> int:
    now = time.monotonic()
    user_id = int(telegram_user_id or 0)
    bucket = _heavy_request_times[user_id]
    while bucket and now - bucket[0] >= HEAVY_REQUEST_WINDOW_SECONDS:
        bucket.popleft()
    if len(bucket) >= HEAVY_REQUEST_LIMIT:
        retry_after = max(1, int(HEAVY_REQUEST_WINDOW_SECONDS - (now - bucket[0])) + 1)
        logger.warning("[RATE_LIMIT] user_id=%s blocked retry_after=%ss", user_id, retry_after)
        return retry_after
    bucket.append(now)
    return 0


def _safe(s: object) -> str:
    return html.escape(str(s)) if s is not None else ""


def _extract_clan_war_league_name(clan_info: dict | None) -> str | None:
    if not isinstance(clan_info, dict):
        return None
    wl = clan_info.get("warLeague") or {}
    if not isinstance(wl, dict):
        return None
    name = str(wl.get("name") or "").strip()
    return name or None


def _mention_html(user_id: int, visible_name: str) -> str:
                                                                 
    return f'<a href="tg://user?id={int(user_id)}">{_safe(visible_name)}</a>'


def _tg_user_display(user: object) -> str:
    """
    Format human-friendly mention for aiogram User.
    Uses tg://user?id=... (works even without username).
    """
    try:
        uid = int(getattr(user, "id", 0) or 0)
        first_name = str(getattr(user, "first_name", "") or "пользователь")
        if uid > 0:
            return _mention_html(uid, first_name)
        return f"<b>{_safe(first_name)}</b>"
    except Exception:
        return "<b>пользователь</b>"


async def _pg_get_pool():
    global _pg_pool
    if asyncpg is None:
        raise RuntimeError("asyncpg is not installed")
    if _pg_pool is not None:
        return _pg_pool
    _pg_pool = await asyncpg.create_pool(
        dsn=DATABASE_URL,
        min_size=1,
        max_size=5,
        command_timeout=10,
    )
    return _pg_pool


async def _acquire_polling_lock() -> None:
    """
    Acquire a global advisory lock in Postgres to prevent multiple instances from polling Telegram.
    This avoids TelegramConflictError during Render rolling deploys.
    """
    global _poll_lock_conn
    if _poll_lock_conn is not None:
        return
    if asyncpg is None:
        return
    try:
        pool = await _pg_get_pool()
    except Exception:
        return
    try:
        conn = await pool.acquire()
                                                                               
        await conn.execute("SELECT pg_advisory_lock(734271234987654321)")
        _poll_lock_conn = conn
        logger.info("Polling lock acquired (Postgres advisory lock).")
    except Exception as exc:
        logger.warning("Polling lock not acquired (%s)", exc)
        try:
            if "conn" in locals() and conn:
                await pool.release(conn)
        except Exception:
            pass


async def _release_polling_lock() -> None:
    global _poll_lock_conn
    if _poll_lock_conn is None or asyncpg is None:
        _poll_lock_conn = None
        return
    try:
        pool = await _pg_get_pool()
        conn = _poll_lock_conn
        _poll_lock_conn = None
        try:
            await conn.execute("SELECT pg_advisory_unlock(734271234987654321)")
        except Exception:
            pass
        try:
            await pool.release(conn)
        except Exception:
            pass
        logger.info("Polling lock released.")
    except Exception:
        _poll_lock_conn = None


async def _pg_ensure_schema() -> None:
    pool = await _pg_get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS coc_links (
              telegram_user_id BIGINT PRIMARY KEY,
              coc_tag TEXT NOT NULL,
              coc_name TEXT NOT NULL DEFAULT '',
              tg_username TEXT NOT NULL DEFAULT '',
              tg_first_name TEXT NOT NULL DEFAULT '',
              verified_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
              updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE UNIQUE INDEX IF NOT EXISTS coc_links_coc_tag_uidx
              ON coc_links (coc_tag);

            CREATE TABLE IF NOT EXISTS group_nicks (
              chat_id BIGINT NOT NULL,
              telegram_user_id BIGINT NOT NULL,
              tg_name TEXT NOT NULL DEFAULT '',
              game_nick TEXT NOT NULL,
              created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
              updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
              PRIMARY KEY (chat_id, telegram_user_id)
            );

            CREATE TABLE IF NOT EXISTS war_notifications (
              war_id TEXT NOT NULL,
              notification_type TEXT NOT NULL,
              sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
              PRIMARY KEY (war_id, notification_type)
            );
            ALTER TABLE war_notifications ADD COLUMN IF NOT EXISTS chat_id BIGINT;
            ALTER TABLE war_notifications ADD COLUMN IF NOT EXISTS message_text TEXT NOT NULL DEFAULT '';
            ALTER TABLE war_notifications ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'sent';
            ALTER TABLE war_notifications ADD COLUMN IF NOT EXISTS attempt_count INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE war_notifications ADD COLUMN IF NOT EXISTS last_error TEXT NOT NULL DEFAULT '';
            ALTER TABLE war_notifications ADD COLUMN IF NOT EXISTS next_retry_at TIMESTAMPTZ;
            ALTER TABLE war_notifications ADD COLUMN IF NOT EXISTS processing_started_at TIMESTAMPTZ;
            ALTER TABLE war_notifications ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
            ALTER TABLE war_notifications ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
            ALTER TABLE war_notifications ALTER COLUMN sent_at DROP NOT NULL;
            ALTER TABLE war_notifications ALTER COLUMN sent_at DROP DEFAULT;
            CREATE INDEX IF NOT EXISTS war_notifications_delivery_idx
              ON war_notifications (chat_id, status, next_retry_at);
            CREATE INDEX IF NOT EXISTS war_notifications_processing_idx
              ON war_notifications (chat_id, status, processing_started_at);
            """
        )


class LinkAlreadyBoundError(RuntimeError):
    pass


async def _db_queue_war_notification(war_id: str, notification_type: str, chat_id: int, message_text: str) -> str | None:
    if not war_id or not notification_type or not message_text:
        return None
    try:
        await _pg_ensure_schema()
        pool = await _pg_get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO war_notifications (
                  war_id, notification_type, chat_id, message_text, status,
                  attempt_count, last_error, next_retry_at, created_at, updated_at, sent_at
                )
                VALUES ($1, $2, $3, $4, 'pending', 0, '', NOW(), NOW(), NOW(), NULL)
                ON CONFLICT (war_id, notification_type) DO NOTHING
                RETURNING status
                """,
                war_id,
                notification_type,
                int(chat_id),
                message_text,
            )
            if row is not None:
                logger.info("[WAR] notification_queued war_id=%s type=%s", war_id, notification_type)
                return "pending"
            existing = await conn.fetchrow(
                "SELECT status FROM war_notifications WHERE war_id=$1 AND notification_type=$2",
                war_id,
                notification_type,
            )
        return str(existing["status"] or "sent") if existing else None
    except Exception as exc:
        logger.warning("[DB] notification_queue_failed war_id=%s type=%s error=%s", war_id, notification_type, exc)
        return None


async def _db_claim_due_war_notifications(chat_id: int, limit: int = 10) -> list[dict]:
    try:
        await _pg_ensure_schema()
        pool = await _pg_get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                expired = await conn.execute(
                    """
                    UPDATE war_notifications
                    SET status=CASE WHEN attempt_count >= $2 THEN 'dead' ELSE 'failed' END,
                        last_error=CASE WHEN last_error='' THEN 'delivery lease expired' ELSE last_error END,
                        next_retry_at=CASE WHEN attempt_count >= $2 THEN NULL ELSE NOW() END,
                        processing_started_at=NULL,
                        updated_at=NOW()
                    WHERE chat_id=$1
                      AND status='processing'
                      AND processing_started_at <= NOW() - ($3 * INTERVAL '1 second')
                    """,
                    int(chat_id),
                    int(WAR_NOTIFICATION_MAX_ATTEMPTS),
                    int(WAR_NOTIFICATION_LEASE_SECONDS),
                )
                if expired != "UPDATE 0":
                    logger.warning("[WAR] notification_lease_recovered chat_id=%s rows=%s", chat_id, expired.split()[-1])
                rows = await conn.fetch(
                    """
                    WITH due AS (
                      SELECT war_id, notification_type
                      FROM war_notifications
                      WHERE chat_id=$1
                        AND status IN ('pending', 'failed')
                        AND attempt_count < $2
                        AND (next_retry_at IS NULL OR next_retry_at <= NOW())
                      ORDER BY COALESCE(next_retry_at, created_at), created_at
                      LIMIT $3
                      FOR UPDATE SKIP LOCKED
                    )
                    UPDATE war_notifications AS notification
                    SET status='processing',
                        attempt_count=notification.attempt_count + 1,
                        processing_started_at=NOW(),
                        next_retry_at=NULL,
                        updated_at=NOW()
                    FROM due
                    WHERE notification.war_id=due.war_id
                      AND notification.notification_type=due.notification_type
                    RETURNING notification.war_id, notification.notification_type, notification.chat_id,
                              notification.message_text, notification.status, notification.attempt_count
                    """,
                    int(chat_id),
                    int(WAR_NOTIFICATION_MAX_ATTEMPTS),
                    int(limit),
                )
        return [dict(row) for row in rows]
    except Exception as exc:
        logger.warning("[DB] notification_claim_failed chat_id=%s error=%s", chat_id, exc)
        return []


async def _db_mark_war_notification_sent(war_id: str, notification_type: str) -> bool:
    pool = await _pg_get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            """
            UPDATE war_notifications
            SET status='sent', sent_at=NOW(), last_error='', next_retry_at=NULL,
                processing_started_at=NULL, updated_at=NOW()
            WHERE war_id=$1 AND notification_type=$2 AND status='processing'
            """,
            war_id,
            notification_type,
        )
    return result == "UPDATE 1"


async def _db_mark_war_notification_failed(war_id: str, notification_type: str, error: object) -> tuple[str, int] | None:
    pool = await _pg_get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE war_notifications
            SET status=CASE WHEN attempt_count >= $4 THEN 'dead' ELSE 'failed' END,
                last_error=$3,
                next_retry_at=CASE
                  WHEN attempt_count >= $4 THEN NULL
                  ELSE NOW() + (
                    CASE LEAST(attempt_count, 6)
                      WHEN 1 THEN 60
                      WHEN 2 THEN 300
                      WHEN 3 THEN 900
                      WHEN 4 THEN 1800
                      ELSE 3600
                    END * INTERVAL '1 second'
                  )
                END,
                processing_started_at=NULL,
                updated_at=NOW()
            WHERE war_id=$1 AND notification_type=$2 AND status='processing'
            RETURNING status, attempt_count
            """,
            war_id,
            notification_type,
            str(error)[:500],
            int(WAR_NOTIFICATION_MAX_ATTEMPTS),
        )
    if row is None:
        return None
    return str(row["status"] or "failed"), int(row["attempt_count"] or 0)


async def _db_upsert_link(
    *,
    telegram_user_id: int,
    coc_tag: str,
    coc_name: str,
    tg_username: str = "",
    tg_first_name: str = "",
) -> bool:
    pool = await _pg_get_pool()
    uid = int(telegram_user_id)
    coc_tag_n = _norm_tag(coc_tag)
    async with pool.acquire() as conn:
        current = await conn.fetchrow(
            "SELECT coc_tag FROM coc_links WHERE telegram_user_id=$1",
            uid,
        )
        existing = await conn.fetchrow(
            "SELECT telegram_user_id FROM coc_links WHERE coc_tag=$1",
            coc_tag_n,
        )
        if existing and int(existing["telegram_user_id"]) != uid:
            raise LinkAlreadyBoundError("Этот Clash-аккаунт уже привязан к другому Telegram-профилю.")

        try:
            await conn.execute(
                """
                INSERT INTO coc_links (telegram_user_id, coc_tag, coc_name, tg_username, tg_first_name, verified_at, updated_at)
                VALUES ($1, $2, $3, $4, $5, NOW(), NOW())
                ON CONFLICT (telegram_user_id) DO UPDATE
                SET coc_tag = EXCLUDED.coc_tag,
                    coc_name = EXCLUDED.coc_name,
                    tg_username = EXCLUDED.tg_username,
                    tg_first_name = EXCLUDED.tg_first_name,
                    updated_at = NOW();
                """,
                uid,
                coc_tag_n,
                str(coc_name or ""),
                str(tg_username or ""),
                str(tg_first_name or ""),
            )
        except Exception as exc:
            msg = str(exc).lower()
            if "coc_links_coc_tag_uidx" in msg or ("duplicate key" in msg and "coc_tag" in msg):
                raise LinkAlreadyBoundError("Этот Clash-аккаунт уже привязан к другому Telegram-профилю.") from exc
            raise
        changed = not current or _norm_tag(current["coc_tag"]) != coc_tag_n
        logger.info("[DB] link_saved user_id=%s coc_tag=%s changed=%s", uid, coc_tag_n, changed)
        return changed


async def _refresh_links_cache(force: bool = False) -> None:
    global _links_cache_loaded_at, _links_cache
    now = time.time()
    if not force and (now - _links_cache_loaded_at) < LINKS_CACHE_TTL_SECONDS:
        return
    try:
        pool = await _pg_get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch("SELECT coc_tag, telegram_user_id FROM coc_links")
        new_map: dict[str, int] = {}
        for r in rows:
            try:
                new_map[_norm_tag(r["coc_tag"])] = int(r["telegram_user_id"])
            except Exception:
                continue
        _links_cache = new_map
        _links_cache_loaded_at = now
    except Exception as exc:
        logger.warning("Links cache refresh failed: %s", exc)


async def _refresh_tg_links_cache(force: bool = False) -> None:
    global _tg_links_cache_loaded_at, _tg_links_cache
    now = time.time()
    if not force and (now - _tg_links_cache_loaded_at) < LINKS_CACHE_TTL_SECONDS:
        return
    try:
        pool = await _pg_get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT telegram_user_id, coc_tag, coc_name, verified_at FROM coc_links"
            )
        new_map: dict[int, dict] = {}
        for r in rows:
            try:
                new_map[int(r["telegram_user_id"])] = {
                    "coc_tag": _norm_tag(r["coc_tag"]),
                    "coc_name": str(r["coc_name"] or ""),
                    "verified_at": str(r["verified_at"] or ""),
                }
            except Exception:
                continue
        _tg_links_cache = new_map
        _tg_links_cache_loaded_at = now
    except Exception as exc:
        logger.warning("TG links cache refresh failed: %s", exc)


async def is_user_registered(telegram_user_id: int) -> bool:
    if not telegram_user_id:
        return False
    await _refresh_tg_links_cache()
    return int(telegram_user_id) in _tg_links_cache


async def get_user_link(telegram_user_id: int) -> dict | None:
    if not telegram_user_id:
        return None
    await _refresh_tg_links_cache()
    return _tg_links_cache.get(int(telegram_user_id))


def _is_group_chat(message: Message) -> bool:
    return str(getattr(message.chat, "type", "") or "").lower() in {"group", "supergroup"}


def _telegram_name_for_storage(user: object) -> str:
    first = str(getattr(user, "first_name", "") or "").strip()
    last = str(getattr(user, "last_name", "") or "").strip()
    full = " ".join(part for part in (first, last) if part).strip()
    if full:
        return full
    username = str(getattr(user, "username", "") or "").strip()
    if username:
        return f"@{username.lstrip('@')}"
    return "пользователь"


def _parse_game_nick_command(text: str | None) -> str | None:
    raw = str(text or "").strip()
    if not raw.startswith("+"):
        return None
    body = raw[1:].strip()
    if not body:
        return ""
    parts = body.split(maxsplit=1)
    if parts and parts[0].strip().lower() == "ник":
        return parts[1].strip() if len(parts) > 1 else ""
    return body


def _parse_admin_reply_nick_command(text: str | None) -> str | None:
    raw = str(text or "").strip()
    if not raw.lower().startswith("это "):
        return None
    return raw[4:].strip()


def _validate_game_nick(nick: str) -> str | None:
    if not nick:
        return "Напиши ник после плюса. Пример: <code>+aboo</code> или <code>+ник aboo</code>."
    if any(ch in nick for ch in ("\n", "\r", "\t")):
        return "Ник должен быть в одну строку. Пример: <code>+aboo</code>."
    if len(nick) > 32:
        return "Ник слишком длинный. Сделай до 32 символов."
    return None


def group_nick_welcome_text(user: object) -> str:
    who = _tg_user_display(user) if user is not None else "<b>новичок</b>"
    return (
        f"👋 {who}, добро пожаловать!\n\n"
        "Запиши своё игровое имя в чате, чтобы ребята понимали, кто ты в игре.\n"
        "Примеры:\n"
        "<code>+aboo</code>\n"
        "<code>+ник aboo</code>\n\n"
        "Список записанных имён можно посмотреть командой <code>ники</code>."
    )


async def _db_upsert_group_nick(
    *,
    chat_id: int,
    telegram_user_id: int,
    tg_name: str,
    game_nick: str,
) -> tuple[bool, bool]:
    await _pg_ensure_schema()
    pool = await _pg_get_pool()
    cid = int(chat_id)
    uid = int(telegram_user_id)
    nick = str(game_nick or "").strip()
    async with pool.acquire() as conn:
        current = await conn.fetchrow(
            "SELECT game_nick FROM group_nicks WHERE chat_id=$1 AND telegram_user_id=$2",
            cid,
            uid,
        )
        await conn.execute(
            """
            INSERT INTO group_nicks (chat_id, telegram_user_id, tg_name, game_nick, created_at, updated_at)
            VALUES ($1, $2, $3, $4, NOW(), NOW())
            ON CONFLICT (chat_id, telegram_user_id) DO UPDATE
            SET tg_name = EXCLUDED.tg_name,
                game_nick = EXCLUDED.game_nick,
                updated_at = NOW();
            """,
            cid,
            uid,
            str(tg_name or ""),
            nick,
        )
        existed = current is not None
        changed = existed and str(current["game_nick"] or "") != nick
        return existed, changed


async def _db_get_group_nicks(chat_id: int) -> list[dict]:
    await _pg_ensure_schema()
    pool = await _pg_get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT telegram_user_id, tg_name, game_nick, created_at, updated_at
            FROM group_nicks
            WHERE chat_id=$1
            ORDER BY lower(tg_name), updated_at DESC
            """,
            int(chat_id),
        )
    result: list[dict] = []
    for row in rows:
        result.append(
            {
                "telegram_user_id": int(row["telegram_user_id"]),
                "tg_name": str(row["tg_name"] or ""),
                "game_nick": str(row["game_nick"] or ""),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
        )
    return result


async def _db_delete_group_nick(chat_id: int, telegram_user_id: int) -> bool:
    await _pg_ensure_schema()
    pool = await _pg_get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM group_nicks WHERE chat_id=$1 AND telegram_user_id=$2",
            int(chat_id),
            int(telegram_user_id),
        )
    return result.endswith("1")


def _normalize_game_nick_for_match(value: object) -> str:
    return " ".join(str(value or "").strip().casefold().split())


async def _group_nick_mention_map(chat_id: int) -> dict[str, int]:
    try:
        rows = await _db_get_group_nicks(int(chat_id))
    except Exception as exc:
        logger.warning("[NICKS] mention_map_failed chat_id=%s error=%s", chat_id, exc)
        return {}
    candidates: dict[str, list[int]] = {}
    for row in rows:
        nick = _normalize_game_nick_for_match(row.get("game_nick"))
        user_id = int(row.get("telegram_user_id") or 0)
        if nick and user_id:
            candidates.setdefault(nick, []).append(user_id)
    result: dict[str, int] = {}
    for nick, user_ids in candidates.items():
        unique_ids = sorted(set(user_ids))
        if len(unique_ids) == 1:
            result[nick] = unique_ids[0]
        else:
            logger.warning("[NICKS] ambiguous_nick chat_id=%s nick=%s user_ids=%s", chat_id, nick, unique_ids)
    return result


def _mention_from_group_nicks(name: str, mention_map: dict[str, int]) -> str:
    user_id = mention_map.get(_normalize_game_nick_for_match(name))
    if user_id:
        return _mention_html(user_id, name)
    return f"<b>{_safe(name)}</b>"


def registration_prompt_text(user) -> str:
    who = _tg_user_display(user) if user is not None else "<b>Привет</b>"
    return (
        f"{who}, чтобы пользоваться ботом, нужно один раз привязать аккаунт Clash of Clans.\n\n"
        "Это займёт пару минут: тег → подтверждение → токен из игры."
    )


def registration_keyboard() -> InlineKeyboardMarkup:
    return registration_keyboard_for(chat_type="private")


def registration_keyboard_for(chat_type: str, bot_username: str | None = None) -> InlineKeyboardMarkup:
    """
    Telegram forbids WebApp buttons in non-private chats (BUTTON_TYPE_INVALID).
    - In private chats: use web_app button.
    - In groups/supergroups: show a URL button that opens a private chat with the bot.
    """
    wa_url = miniapp_https_url()
    if (chat_type or "").lower() == "private":
        if wa_url:
            return InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="✅ Зарегистрироваться", web_app=WebAppInfo(url=wa_url))],
                ]
            )
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="✅ Зарегистрироваться", callback_data="menu:webapp")],
            ]
        )

                                                 
    uname = (bot_username or _BOT_USERNAME or "").strip().lstrip("@")
    if uname:
        url = f"https://t.me/{uname}?start=reg"
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="✅ Зарегистрироваться", url=url)],
            ]
        )
                                                           
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Зарегистрироваться", callback_data="menu:webapp")],
        ]
    )


def _maybe_mention_player(name: str, player_tag: str | None) -> str:
    tag = _norm_tag(player_tag)
    user_id = _links_cache.get(tag)
    if user_id:
        return _mention_html(user_id, name)
    return f"<b>{_safe(name)}</b>"


def _validate_webapp_init_data(init_data: str) -> dict | None:
    """
    Validate Telegram WebApp initData and return parsed user dict.
    Returns None if invalid/expired.
    """
    if not init_data or not isinstance(init_data, str):
        return None
    try:
        data = urllib.parse.parse_qs(init_data, strict_parsing=True)
    except Exception:
        return None
    if "hash" not in data:
        return None
    recv_hash = (data.get("hash") or [""])[0]
    pairs = []
    for k in sorted(data.keys()):
        if k == "hash":
            continue
        v = (data.get(k) or [""])[0]
        pairs.append(f"{k}={v}")
    data_check_string = "\n".join(pairs)
                                         
                                                       
                                                       
    secret_key = hmac.new(
        b"WebAppData",
        TELEGRAM_BOT_TOKEN.encode("utf-8"),
        hashlib.sha256,
    ).digest()
    calc_hash = hmac.new(
        secret_key,
        data_check_string.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(calc_hash, str(recv_hash).strip().lower()):
        return None
    try:
        auth_date = int((data.get("auth_date") or ["0"])[0])
    except Exception:
        auth_date = 0
    if auth_date and (time.time() - auth_date) > 24 * 3600:
        return None
    user_raw = (data.get("user") or [""])[0]
    try:
        user = json.loads(user_raw) if user_raw else None
    except Exception:
        user = None
    if not isinstance(user, dict) or "id" not in user:
        return None
    return user


def _is_owner(message: Message) -> bool:
    try:
        return bool(message.from_user) and int(message.from_user.id) == int(OWNER_USER_ID)
    except Exception:
        return False


def _normalize_state_label(state: str) -> str:
    return {
        "notInWar": "Не в войне",
        "preparation": "Подготовка",
        "inWar": "Война",
        "warEnded": "Война завершена",
    }.get(state, state)


def _format_time_utc(iso_str: str | None) -> str:
    if not iso_str:
        return "—"
    raw = str(iso_str).strip()
    dt = _parse_coc_time(raw)

    if not dt:
        s = raw
        s = s.replace("T", " ").replace(".000Z", "").replace("Z", "").strip()
        if s.upper().endswith("UTC"):
            s = s[:-3].strip()
        for fmt in ("%Y%m%d %H%M%S", "%Y-%m-%d %H:%M:%S"):
            try:
                dt = datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
                break
            except ValueError:
                continue
        if not dt:
            digits = "".join(ch for ch in s if ch.isdigit())
            if len(digits) >= 14:
                try:
                    dt = datetime.strptime(digits[:14], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
                except ValueError:
                    dt = None

    if not dt:
        return raw

    local = dt.astimezone(LOCAL_TZ)
    local_s = local.strftime("%d.%m.%Y %H:%M")
    sign = "+" if LOCAL_UTC_OFFSET_HOURS >= 0 else "−"
    off = abs(int(LOCAL_UTC_OFFSET_HOURS))
    return f"{local_s} (UTC{sign}{off})"


def _parse_coc_time(ts: str | None) -> datetime | None:
    if not ts:
        return None
    s = str(ts).strip()
    for fmt in ("%Y%m%dT%H%M%S.000Z", "%Y-%m-%dT%H:%M:%S.000Z"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _time_left(end_ts: str | None) -> str:
    end_dt = _parse_coc_time(end_ts)
    if not end_dt:
        return "—"
    now = datetime.now(timezone.utc)
    delta = end_dt - now
    seconds = int(delta.total_seconds())
    if seconds <= 0:
        return "0м"
    minutes = seconds // 60
    hours = minutes // 60
    days = hours // 24
    minutes = minutes % 60
    hours = hours % 24
    parts: list[str] = []
    if days:
        parts.append(f"{days}д")
    if hours:
        parts.append(f"{hours}ч")
    parts.append(f"{minutes}м")
    return " ".join(parts)


def _time_until(ts: str | None) -> str:
    dt = _parse_coc_time(ts)
    if not dt:
        return "—"
    now = datetime.now(timezone.utc)
    delta = dt - now
    seconds = int(delta.total_seconds())
    if seconds <= 0:
        return "0м"
    minutes = seconds // 60
    hours = minutes // 60
    days = hours // 24
    minutes = minutes % 60
    hours = hours % 24
    parts: list[str] = []
    if days:
        parts.append(f"{days}д")
    if hours:
        parts.append(f"{hours}ч")
    parts.append(f"{minutes}м")
    return " ".join(parts)


def build_home_text() -> str:
    display = (CLAN_DISPLAY_NAME or "").strip()
    real_name = (_CLAN_NAME_CACHED or "").strip()
    clan_title = _safe(display or real_name or "Клан")

    return (
        "Привет! 👋\n"
        f"Рад видеть тебя в меню клана <b>{clan_title}</b>.\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"Тег клана: <code>{_safe(CLAN_TAG)}</code>\n\n"
        "Выбирай раздел кнопками — всё обновляется прямо здесь, без лишних сообщений."
    )


def build_clan_text(data: dict) -> str:
    name = _safe(data.get("name", "—"))
    tag = _safe(data.get("tag", "—"))
    level = data.get("clanLevel", "—")
    description = _safe(data.get("description", ""))
    clan_points = format_number(data.get("clanPoints"))
    builder_points = format_number(data.get("clanVersusPoints"))
    member_count = data.get("members", 0)
    required_trophies = format_number(data.get("requiredTrophies"))
    war_frequency_raw = str(data.get("warFrequency", "—"))
    war_frequency = {
        "always": "Всегда",
        "moreThanOncePerWeek": "Чаще 1 раза в неделю",
        "oncePerWeek": "1 раз в неделю",
        "lessThanOncePerWeek": "Реже 1 раза в неделю",
        "never": "Никогда",
        "unknown": "—",
    }.get(war_frequency_raw, war_frequency_raw)

    war_wins = format_number(data.get("warWins"))
    war_ties = format_number(data.get("warTies"))
    war_losses = format_number(data.get("warLosses"))
    is_public = bool(data.get("isWarLogPublic", False))
    war_log_status = "🔓 Открыт" if is_public else "🔒 Закрыт"
    location = _safe(data.get("location", {}).get("name", "—"))

    type_map = {
        "open": "🟢 Открытый",
        "inviteOnly": "🟡 По приглашению",
        "closed": "🔴 Закрытый",
    }
    clan_type = type_map.get(data.get("type", ""), _safe(data.get("type", "—")))

    desc_block = f"\n\n📝 <b>Описание:</b>\n<i>{description[:300] or '—'}</i>" if description else ""

    url = clan_profile_url(tag)
    return (
        f"🏰 <b>{name}</b>\n"
        f"<code>{tag}</code>\n\n"
        f"⭐ Уровень: <b>{level}</b> • {location}\n"
        f"🔐 Тип: {clan_type}\n"
        f"{desc_block}\n\n"
        f"👥 Участники: <b>{member_count}/50</b>\n"
        f"🏆 Очки: <b>{clan_points}</b> • 🔨 Строитель: <b>{builder_points}</b>\n"
        f"🥇 Вход: <b>{required_trophies}</b>\n\n"
        f"⚔️ Войны: <b>{war_frequency}</b> • 📜 Журнал: <b>{war_log_status}</b>\n"
        f"✅ {war_wins} • 🤝 {war_ties} • ❌ {war_losses}\n\n"
        f"🔗 {url}"
    )


def build_members_text(members: list[dict], page: int, per_page: int) -> tuple[str, int, list[dict]]:
    total = len(members)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(1, min(page, total_pages))

    start = (page - 1) * per_page
    end = min(start + per_page, total)

    role_order = {"leader": 0, "coLeader": 1, "admin": 2, "elder": 2, "member": 3}
    members_sorted = sorted(
        members,
        key=lambda m: (
            role_order.get(m.get("role", "member"), 3),
            -m.get("trophies", 0),
        ),
    )
    chunk = members_sorted[start:end]

    lines: list[str] = []
    for idx, member in enumerate(chunk, start=start + 1):
        name = _safe(member.get("name", "—"))
        tag = _safe(member.get("tag", ""))
        role_emoji = get_role_emoji(member.get("role", "member"))
        th = member.get("townHallLevel", "?")
        trophies = format_number(member.get("trophies"))

        trophy_league = _safe((member.get("league") or {}).get("name", "—"))
        ranked_league = _safe((member.get("leagueTier") or {}).get("name", "—"))
        builder_league = _safe((member.get("builderBaseLeague") or {}).get("name", ""))

                                                       
        league_parts = [f"⚡ {ranked_league}", f"🏅 {trophy_league}"]
        if builder_league:
            league_parts.append(f"🔨 {builder_league}")
        league_line = " • ".join(league_parts)

        clan_rank = member.get("clanRank")
        prev_rank = member.get("previousClanRank")
        try:
            r = int(clan_rank) if clan_rank is not None else idx
        except Exception:
            r = idx
        try:
            p = int(prev_rank) if prev_rank is not None else r
        except Exception:
            p = r
        delta = p - r
        trend = f" ▲{delta}" if delta > 0 else (f" ▼{abs(delta)}" if delta < 0 else "")

        lines.append(
            f"{r:>2}{trend}. {role_emoji} <b>{name}</b> <code>{tag}</code>\n"
            f"    🏰 TH{th} • 🏆 {trophies} • {league_line}"
        )

    header = (
        f"👥 <b>Участники</b> • всего <b>{total}</b>\n"
        f"<code>{_safe(CLAN_TAG)}</code>\n\n"
        "<i>Цифра под списком откроет профиль.</i>\n\n"
    )
    body = "\n\n".join(lines) if lines else "<i>Участников не найдено.</i>"
    return header + body, total_pages, chunk


def player_stats_select_text_and_kb(members: list[dict]) -> tuple[str, InlineKeyboardMarkup]:
    """
    One-message full list (up to 50) + digit buttons to pick a player for stats.
    """
    header = (
        "📊 <b>Статистика игрока</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "Выбери игрока цифрой ниже — я соберу данные и сделаю понятную картинку с оценками.\n\n"
        "<i>Подсказка: это одно сообщение, без листания страниц.</i>\n\n"
    )
    lines: list[str] = []
    buttons: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    max_text_len = 3800

    def short_raw(value: object, limit: int) -> str:
        s = str(value or "")
        if len(s) <= limit:
            return s
        return s[: max(0, limit - 1)] + "…"

    for idx, m in enumerate([x for x in members if isinstance(x, dict)][:50], start=1):
        name = _safe(short_raw(m.get("name", "—"), 18))
        tag = _norm_tag(m.get("tag"))
        trophies = format_number(m.get("trophies"))
        trophy_league = _safe(short_raw((m.get("league") or {}).get("name", "—"), 24))
        role = m.get("role", "member")
        role_label = get_role_label(role)
        role_emoji = get_role_emoji(role)

        line = (
            f"{idx}. {role_emoji} <b>{name}</b> — 🏆 {trophies} • {trophy_league} • {role_label}\n"
            f"    <code>{_safe(tag)}</code>"
        )
        next_lines = lines + [line]
        if len(header + "\n\n".join(next_lines)) > max_text_len:
            break

        lines.append(line)

        tag_compact = tag.lstrip("#")
        row.append(InlineKeyboardButton(text=str(idx), callback_data=f"pstats:pick:{tag_compact}"))
        if len(row) == 5:
            buttons.append(row)
            row = []

    if row:
        buttons.append(row)

    buttons.append([InlineKeyboardButton(text="⬅️ Меню", callback_data="menu:home")])
    kb = InlineKeyboardMarkup(inline_keyboard=buttons)

    text = header + ("\n\n".join(lines) if lines else "<i>Нет участников для выбора.</i>")
    if len(lines) < len([x for x in members if isinstance(x, dict)][:50]):
        text += f"\n\n<i>Показаны первые {len(lines)} игроков, чтобы сообщение поместилось в Telegram.</i>"
    return text, kb


def _score_percent(n: float, d: float) -> int:
    if d <= 0:
        return 0
    v = int(round(max(0.0, min(1.0, n / d)) * 100))
    return v


def _completion_ratio(items: list[dict], village: str | None = None) -> tuple[float, float]:
    """
    Sum(level)/Sum(maxLevel) for lists like troops/heroes/spells/pets/equipment.
    """
    num = 0.0
    den = 0.0
    for it in items:
        if not isinstance(it, dict):
            continue
        if village is not None and str(it.get("village", "")).lower() != str(village).lower():
            continue
        try:
            lvl = float(it.get("level", it.get("lvl", 0)) or 0)
        except Exception:
            lvl = 0.0
        try:
            mx = float(it.get("maxLevel", it.get("max_level", 0)) or 0)
        except Exception:
            mx = 0.0
                                                                                                 
        if mx <= 0:
            mx = max(1.0, lvl)
        num += max(0.0, min(lvl, mx))
        den += mx
    return num, den


def _load_font(size: int) -> ImageFont.ImageFont:
    candidates = [
                        
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
                 
        "C:\\Windows\\Fonts\\arial.ttf",
        "C:\\Windows\\Fonts\\calibri.ttf",
    ]
    for p in candidates:
        try:
            return ImageFont.truetype(p, size=size)
        except Exception:
            continue
    return ImageFont.load_default()


def _text_w(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont) -> int:
    try:
        box = draw.textbbox((0, 0), text, font=font)
        return int(box[2] - box[0])
    except Exception:
        return len(text) * 10


def _radar_points(cx: int, cy: int, radius: int, values: list[int]) -> list[tuple[int, int]]:
    import math

    n = max(3, len(values))
    pts: list[tuple[int, int]] = []
    for i, v in enumerate(values):
        ang = (-math.pi / 2) + (2 * math.pi * i / n)
        r = radius * (max(0, min(100, int(v))) / 100)
        x = int(round(cx + math.cos(ang) * r))
        y = int(round(cy + math.sin(ang) * r))
        pts.append((x, y))
    return pts


def render_player_report_image(
    title: str,
    subtitle: str,
    scores: dict[str, int],
    updated_at: str,
) -> bytes:
    """
    Creates a clear, readable PNG with category bars (0..100%).
    """
    width, height = 1200, 720
                            
    bg = (12, 14, 18)            
    card = (20, 23, 30)
    card2 = (26, 30, 40)
    text_main = (230, 237, 243)
    text_sub = (150, 162, 175)
    muted = (120, 132, 145)
    track = (34, 44, 60)

    img = Image.new("RGB", (width, height), bg)
                                                                            
                                                                        
    gradient = ImageDraw.Draw(img)
    for y in range(height):
        t = y / max(1, height - 1)
        r = int(bg[0] * (1 - t) + 16 * t)
        g = int(bg[1] * (1 - t) + 18 * t)
        b = int(bg[2] * (1 - t) + 24 * t)
        gradient.line((0, y, width - 1, y), fill=(r, g, b))

    draw = ImageDraw.Draw(img)

    font_title = _load_font(44)
    font_sub = _load_font(24)
    font_label = _load_font(24)
    font_small = _load_font(18)

    pad = 48

                 
                             
    draw.rounded_rectangle((pad - 6, 22, width - pad + 6, 178), radius=28, fill=(16, 18, 24))
    draw.rounded_rectangle((pad, 28, width - pad, 172), radius=24, fill=card)
    draw.text((pad + 30, 48), title, font=font_title, fill=text_main)
    draw.text((pad + 30, 112), subtitle, font=font_sub, fill=text_sub)
    upd = f"Обновлено: {updated_at}"
    upd_x = (width - pad - 30) - _text_w(draw, upd, font_small)
    draw.text((upd_x, 122), upd, font=font_small, fill=muted)

               
    draw.rounded_rectangle((pad - 6, 190, width - pad + 6, height - 70), radius=28, fill=(16, 18, 24))
    draw.rounded_rectangle((pad, 196, width - pad, height - 76), radius=24, fill=card)

    order = [
        "Главная деревня",
        "Войны",
        "Стройбаза",
        "Столица",
        "Активность",
        "Донаты",
    ]
    items: list[tuple[str, int]] = []
    for k in order:
        if k in scores:
            items.append((k, int(scores.get(k, 0) or 0)))
                                 
    for k, v in scores.items():
        if k not in order:
            items.append((k, int(v or 0)))

                       
    radar_cx = pad + 260
    radar_cy = 420
    radar_r = 170

          
    for g in (20, 40, 60, 80, 100):
        pts = _radar_points(radar_cx, radar_cy, radar_r, [g] * len(items))
        draw.polygon(pts, outline=(38, 50, 68))
                   
    import math

    label_font = _load_font(18)
    for i, (name, _v) in enumerate(items):
        ang = (-math.pi / 2) + (2 * math.pi * i / max(3, len(items)))
        x2 = int(round(radar_cx + math.cos(ang) * (radar_r + 18)))
        y2 = int(round(radar_cy + math.sin(ang) * (radar_r + 18)))
        draw.line((radar_cx, radar_cy, x2, y2), fill=(38, 50, 68), width=2)

                        
        lx = int(round(radar_cx + math.cos(ang) * (radar_r + 42)))
        ly = int(round(radar_cy + math.sin(ang) * (radar_r + 42)))
                                         
        short = name.replace("Главная деревня", "Деревня").replace("Стройбаза", "База").replace("Активность", "Актив.")
        w = _text_w(draw, short, label_font)
        draw.text((lx - w // 2, ly - 10), short, font=label_font, fill=text_sub)

    vals = [v for _k, v in items]
    poly = _radar_points(radar_cx, radar_cy, radar_r, vals)
                                       
    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    d2 = ImageDraw.Draw(overlay)
                      
    d2.polygon(poly, fill=(90, 130, 180, 70), outline=(90, 130, 180, 210))
    for x, y in poly:
        d2.ellipse((x - 5, y - 5, x + 5, y + 5), fill=(90, 130, 180, 230))
    img_rgba = img.convert("RGBA")
    img_rgba.alpha_composite(overlay)
    img = img_rgba.convert("RGB")
    draw = ImageDraw.Draw(img)

                                  
    list_left = pad + 520
    top = 230
    bar_w = (width - pad) - list_left - 30
    row_h = 74
    for idx, (name, val) in enumerate(items[:7]):
        y0 = top + idx * row_h
        draw.rounded_rectangle((list_left, y0, list_left + bar_w, y0 + 54), radius=16, fill=card2)
        draw.text((list_left + 16, y0 + 14), name, font=font_label, fill=text_main)

        val_i = int(max(0, min(100, int(val))))
        pct_text = f"{val_i}%"
        pct_w = _text_w(draw, pct_text, font_label)
        pct_x = list_left + bar_w - 16 - pct_w
        draw.text((pct_x, y0 + 12), pct_text, font=font_label, fill=text_main)

        prog_x0 = list_left + 240
        prog_y0 = y0 + 18
        prog_h = 20
        prog_w = max(200, pct_x - 14 - prog_x0)
        draw.rounded_rectangle((prog_x0, prog_y0, prog_x0 + prog_w, prog_y0 + prog_h), radius=10, fill=track)
        filled = int(prog_w * val_i / 100)

        if val_i >= 80:
            color = (70, 170, 120)               
        elif val_i >= 60:
            color = (90, 130, 180)               
        elif val_i >= 40:
            color = (200, 170, 80)                
        else:
            color = (200, 90, 90)               

        if filled > 0:
            draw.rounded_rectangle((prog_x0, prog_y0, prog_x0 + filled, prog_y0 + prog_h), radius=10, fill=color)

    draw.text(
        (pad + 10, height - 42),
        "Нажми «Обновить», чтобы пересчитать по свежим данным.",
        font=font_small,
        fill=muted,
    )

    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def build_player_report_caption(
    player: dict,
    member: dict | None,
    context_label: str,
    scores: dict[str, int],
    capital_line: str,
    cwl_line: str,
    updated_at: str,
) -> str:
    name = _safe(player.get("name", "—"))
    tag = _safe(player.get("tag", "—"))
    th = player.get("townHallLevel", "—")
    exp = player.get("expLevel", "—")
    trophies = format_number(player.get("trophies"))
    league = _safe((player.get("league") or {}).get("name", "Без лиги"))
    role = get_role_label((member or {}).get("role", "member")) if isinstance(member, dict) else "—"
    donations = format_number(player.get("donations"))
    donations_received = format_number(player.get("donationsReceived"))
    bh = player.get("builderHallLevel", "—")
    bb_trophies = format_number(player.get("builderBaseTrophies", player.get("versusTrophies")))
    war_stars = format_number(player.get("warStars"))
    attack_wins = format_number(player.get("attackWins"))

                                  
    weights = {
        "Главная деревня": 0.35,
        "Войны": 0.20,
        "Стройбаза": 0.12,
        "Столица": 0.13,
        "Активность": 0.10,
        "Донаты": 0.10,
    }
    wsum = 0.0
    wtot = 0.0
    for k, v in scores.items():
        w = float(weights.get(k, 1.0 / max(1, len(scores))))
        wsum += w * float(v)
        wtot += w
    overall = int(round(wsum / max(0.01, wtot)))
    blocks = [
        f"👤 <b>{name}</b> <code>{tag}</code>",
        f"🏰 ТХ <b>{th}</b> • Уровень <b>{exp}</b>",
        f"🏆 {trophies} • {league} • Роль: <b>{_safe(role)}</b>",
        f"🔨 Стройбаза: БХ <b>{bh}</b> • 🏆 {bb_trophies}",
        "",
        f"📌 Оценка: <b>{overall}%</b> • {context_label}",
        "━━━━━━━━━━━━━━━━━━━━",
        "\n".join([f"• {k}: <b>{v}%</b>" for k, v in scores.items()]),
        "━━━━━━━━━━━━━━━━━━━━",
        f"⚔️ Войны: ⭐ <b>{war_stars}</b> • Победы атаки: <b>{attack_wins}</b>",
        cwl_line,
        capital_line,
        f"🎁 Донаты: <b>{donations}</b> • Получил: <b>{donations_received}</b>",
        "",
        f"<i>Обновлено: {updated_at}</i>",
    ]
    text = "\n".join([b for b in blocks if b is not None])
    if len(text) > 1000:
        text = text[:999] + "…"
    return text


def player_report_keyboard(tag_compact: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔄 Обновить", callback_data=f"pstats:refresh:{tag_compact}"),
            ],
            [InlineKeyboardButton(text="📊 Выбор игрока", callback_data="menu:pstats")],
            [InlineKeyboardButton(text="⬅️ Меню", callback_data="menu:home")],
        ]
    )


def _capital_member_from_seasons(seasons: dict | None, player_tag: str, max_items: int = 10) -> dict:
    """
    Extract aggregated capital raid stats for a player from last seasons (best-effort).
    """
    tag = _norm_tag(player_tag)
    items = (seasons or {}).get("items", []) if isinstance(seasons, dict) else []
    if not isinstance(items, list):
        return {}
    total_attacks = 0
    total_looted = 0
    total_stars = 0
    total_destr = 0
    total_attack_rows = 0
    counted = 0

    for season in items[:max(1, int(max_items))]:
        if not isinstance(season, dict):
            continue

                                                                                      
        members = season.get("members")
        if isinstance(members, list):
            for m in members:
                if not isinstance(m, dict):
                    continue
                if _norm_tag(m.get("tag")) != tag:
                    continue
                total_attacks += int(m.get("attacks", 0) or 0)
                total_looted += int(m.get("capitalResourcesLooted", 0) or 0)
                counted += 1
                break

                                                                                                       
        attack_log = season.get("attackLog")
        if isinstance(attack_log, list):
            for base in attack_log:
                if not isinstance(base, dict):
                    continue
                districts = base.get("districts") or []
                if not isinstance(districts, list):
                    continue
                for d in districts:
                    if not isinstance(d, dict):
                        continue
                    attacks = d.get("attacks") or []
                    if not isinstance(attacks, list):
                        continue
                                                                                                  
                    district_loot = int(d.get("totalLooted", 0) or 0)
                    district_total_attacks = max(1, int(d.get("attackCount", len(attacks)) or len(attacks) or 1))
                    for a in attacks:
                        if not isinstance(a, dict):
                            continue
                        attacker = a.get("attacker") or {}
                        if not isinstance(attacker, dict):
                            continue
                        if _norm_tag(attacker.get("tag")) != tag:
                            continue
                        total_attacks += 1
                        total_attack_rows += 1
                        total_stars += int(a.get("stars", 0) or 0)
                        total_destr += int(a.get("destructionPercent", a.get("destructionPercentage", 0)) or 0)
                                           
                        total_looted += int(round(district_loot / district_total_attacks))

    avg_stars = (total_stars / total_attack_rows) if total_attack_rows else 0.0
    avg_destr = (total_destr / total_attack_rows) if total_attack_rows else 0.0
    return {
        "attacks": total_attacks,
        "loot": total_looted,
        "seasons": counted,
        "avg_stars": avg_stars,
        "avg_destr": avg_destr,
    }


def _get_cwl_wars_for_clan() -> list[dict]:
    """
    Fetch CWL group and wars for this season (best-effort).
    """
    group = get_cwl_group()
    if not isinstance(group, dict) or group.get("_error"):
        return []
    rounds = group.get("rounds", []) or []
    war_tags: list[str] = []
    for r in rounds:
        if not isinstance(r, dict):
            continue
        for wt in (r.get("warTags") or []):
            if isinstance(wt, str) and wt and wt != "#0":
                war_tags.append(wt)
    wars: list[dict] = []
    for wt in war_tags:
        war = get_cwl_war(wt)
        if isinstance(war, dict) and not war.get("_error"):
            wars.append(war)
    return wars


def _cwl_player_stats(wars: list[dict], player_tag: str) -> dict:
    tag = _norm_tag(player_tag)
    our_tag = _norm_tag(CLAN_TAG)
    used = 0
    possible = 0
    stars = 0
    destr = 0
    attacks_rows = 0
    missed = 0

    for war in wars:
        if not isinstance(war, dict):
            continue
        state = str(war.get("state", ""))
        if state not in {"preparation", "inWar", "warEnded"}:
            continue
        apm = int(war.get("attacksPerMember", 2) or 2)
        clan_obj = war.get("clan") or {}
        opp_obj = war.get("opponent") or {}
        ctag = _norm_tag((clan_obj or {}).get("tag"))
        our_side = clan_obj if ctag == our_tag else opp_obj
        mems = (our_side or {}).get("members") or []
        if not isinstance(mems, list):
            continue
        member = None
        for m in mems:
            if isinstance(m, dict) and _norm_tag(m.get("tag")) == tag:
                member = m
                break
        if not member:
            continue
        attacks = member.get("attacks") or []
        if not isinstance(attacks, list):
            attacks = []
        used_here = len(attacks)
        used += used_here
        possible += apm
        missed += max(0, apm - used_here)
        for a in attacks:
            if not isinstance(a, dict):
                continue
            stars += int(a.get("stars", 0) or 0)
            destr += int(a.get("destructionPercentage", 0) or 0)
            attacks_rows += 1

    avg_stars = (stars / attacks_rows) if attacks_rows else 0.0
    avg_destr = (destr / attacks_rows) if attacks_rows else 0.0
    if possible <= 0:
        score = 0
    else:
        used_ratio = used / possible
        score = int(
            max(
                0,
                min(
                    100,
                    round(used_ratio * 55 + (avg_stars / 3) * 25 + (avg_destr / 100) * 20),
                ),
            )
        )
    return {
        "used": used,
        "possible": possible,
        "missed": missed,
        "avg_stars": avg_stars,
        "avg_destr": avg_destr,
        "score": score,
        "wars_count": len(wars),
    }


def _compute_player_scores(
    player: dict,
    member: dict | None,
    raid_seasons: dict | None,
    cwl_stats: dict | None,
) -> tuple[dict[str, int], str]:
    """
    Returns (scores, context_label)
    """
    context_label = "Свежие данные по кнопке «Обновить»"

                            
    troops = player.get("troops") or []
    spells = player.get("spells") or []
    heroes = player.get("heroes") or []
    pets = player.get("pets") or []
    equipment = player.get("heroEquipment") or player.get("equipment") or []
    if not isinstance(troops, list):
        troops = []
    if not isinstance(spells, list):
        spells = []
    if not isinstance(heroes, list):
        heroes = []
    if not isinstance(pets, list):
        pets = []
    if not isinstance(equipment, list):
        equipment = []

    tr_n, tr_d = _completion_ratio(troops, village="home")
    sp_n, sp_d = _completion_ratio(spells, village="home")
    he_n, he_d = _completion_ratio(heroes, village="home")
    pe_n, pe_d = _completion_ratio(pets, village=None)
    eq_n, eq_d = _completion_ratio(equipment, village=None)

    dev_num = he_n * 3 + tr_n * 2 + sp_n * 1.5 + pe_n * 1.5 + eq_n * 2
    dev_den = he_d * 3 + tr_d * 2 + sp_d * 1.5 + pe_d * 1.5 + eq_d * 2
    base_dev = _score_percent(dev_num, dev_den) if dev_den > 0 else 0
                                                                               
    development = int(min(100, round(base_dev * 0.90 + 10)))

                        
    bh = int(player.get("builderHallLevel", 0) or 0)
    bb_trophies = int(player.get("builderBaseTrophies", player.get("versusTrophies", 0)) or 0)
    bb_wins = int(player.get("versusBattleWins", 0) or 0)
                                                      
    bb_score = int(
        max(
            0,
            min(
                100,
                round(min(1.0, bh / 11) * 35 + min(1.0, bb_trophies / 6000) * 45 + min(1.0, bb_wins / 2500) * 20),
            ),
        )
    )

                                           
    cap = _capital_member_from_seasons(raid_seasons, str(player.get("tag", "")), max_items=10)
    cap_attacks = int(cap.get("attacks", 0) or 0)
    cap_loot = int(cap.get("loot", 0) or 0)
    cap_avg_destr = float(cap.get("avg_destr", 0.0) or 0.0)
                                                                                 
    cap_score = int(
        max(
            0,
            min(
                100,
                round(
                    min(1.0, cap_attacks / 18) * 60
                    + min(1.0, cap_loot / 120000) * 25
                    + min(1.0, cap_avg_destr / 100) * 15
                ),
            ),
        )
    )

                          
    don = int(player.get("donations", 0) or 0)
    rec = int(player.get("donationsReceived", 0) or 0)
    donation_score = int(min(100, round((don / 1200) * 100))) if don > 0 else 0
                              
    ratio_bonus = 0
    if don + rec > 0:
        ratio_bonus = int(round((don / (don + rec)) * 25))
    donation_score = max(0, min(100, donation_score + ratio_bonus))

                                                                                          
    war_stars = int(player.get("warStars", 0) or 0)
    base_war = int(max(0, min(100, round(min(1.0, war_stars / 3000) * 100))))
    cwl_score = int((cwl_stats or {}).get("score", 0) or 0) if isinstance(cwl_stats, dict) else 0
    war_score = int(round(base_war * 0.65 + cwl_score * 0.35)) if cwl_score else base_war

                            
    attack_wins = int(player.get("attackWins", 0) or 0)
    defense_wins = int(player.get("defenseWins", 0) or 0)
    activity = int(
        max(
            0,
            min(
                100,
                round(
                    min(1.0, war_stars / 1200) * 35
                    + min(1.0, attack_wins / 3000) * 55
                    + min(1.0, defense_wins / 1200) * 10
                ),
            ),
        )
    )

    scores = {
        "Главная деревня": development,
        "Войны": war_score,
        "Стройбаза": bb_score,
        "Столица": cap_score,
        "Активность": activity,
        "Донаты": donation_score,
    }
    return scores, context_label


async def _build_and_send_player_report(
    bot: Bot,
    chat_id: int,
    player_tag: str,
    reply_to_message: Message | None = None,
    edit_message_id: int | None = None,
    progress_message: Message | None = None,
) -> int | None:
    """
    Builds report (data -> image -> caption). If edit_message_id is provided, edits that photo message.
    Returns message_id of the report message (photo).
    """
    def _bar(step: int, total: int, width: int = 14) -> str:
        total = max(1, int(total))
        step = max(0, min(int(step), total))
        filled = int(round((step / total) * width))
        filled = max(0, min(width, filled))
        return "|" + ("🟥" * filled) + ("⬛" * (width - filled)) + "|"

    async def _progress(step: int, total: int, label: str) -> None:
        if not progress_message:
            return
        try:
            await progress_message.edit_text(
                f"⏳ <b>Готовлю отчёт</b>\n\n{_bar(step, total)}\n<i>{_safe(label)}</i>",
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception:
            pass

    report_started = time.perf_counter()
    total_steps = 6
    await _progress(0, total_steps, "Собираю данные игрока…")

    tag = _norm_tag(player_tag)
    player = await _api(get_player_info, tag)
    err = check_api_error(player, context="player stats report")
    if err:
        target_message = reply_to_message or progress_message
        if target_message:
            await _edit_or_send(target_message, err, main_menu_keyboard())
        return None

                                                                        
                                                                          
                                                                  
    await _progress(1, total_steps, "Собираю данные клана, столицы и ЛВК…")
    members_task = asyncio.create_task(_api(get_clan_members, CLAN_TAG))
    raids_task = asyncio.create_task(_api(get_capital_raid_seasons, 10))
    cwl_task = asyncio.create_task(asyncio.to_thread(_get_cwl_wars_for_clan))
    results = await asyncio.gather(members_task, raids_task, cwl_task, return_exceptions=True)
    members_data = results[0] if isinstance(results[0], dict) else None
    raids = results[1] if isinstance(results[1], dict) else None
    cwl_wars = results[2] if isinstance(results[2], list) else []

    await _progress(2, total_steps, "Сверяю участника клана…")
                                               
    members_err = check_api_error(members_data, context="player stats clan members")
    members = (members_data or {}).get("items", []) if isinstance(members_data, dict) else []
    member = None
    if isinstance(members, list):
        for m in members:
            if isinstance(m, dict) and _norm_tag(m.get("tag")) == tag:
                member = m
                break

    await _progress(3, total_steps, "Считаю столицу и ЛВК…")
    raids_err = check_api_error(raids, context="player stats capital raids")
    if raids_err:
        raids = None

    cwl_stats = _cwl_player_stats(cwl_wars, tag)

    await _progress(4, total_steps, "Считаю оценки…")
    scores, context_label = _compute_player_scores(player or {}, member, raids, cwl_stats)

            
    pname = _safe((player or {}).get("name", "Игрок"))
    th = (player or {}).get("townHallLevel", "—")
    league = _safe(((player or {}).get("league") or {}).get("name", "—"))
    trophies = format_number((player or {}).get("trophies"))
    updated = datetime.now(LOCAL_TZ).strftime("%d.%m.%Y %H:%M")
    title = "Статистика игрока"
    parts: list[str] = [pname, f"ТХ {th}", f"🏆 {trophies}"]
    if league and league not in {"—", "Без лиги"}:
        parts.append(league)
    subtitle = " • ".join(parts)

    await _progress(5, total_steps, "Рисую картинку…")
    img_bytes = await asyncio.to_thread(
        render_player_report_image,
        title,
        subtitle,
        scores,
        updated,
    )

    cap = _capital_member_from_seasons(raids if isinstance(raids, dict) else None, tag, max_items=10)
    cap_attacks = int(cap.get("attacks", 0) or 0)
    cap_loot = format_number(cap.get("loot"))
    cap_seasons = int(cap.get("seasons", 0) or 0)
    if cap_seasons > 0:
        capital_line = f"🏚️ Столица: атаки <b>{cap_attacks}</b> • лут <b>{cap_loot}</b> (посл. {cap_seasons} сезона)"
    else:
        capital_line = "🏚️ Столица: <i>нет данных за последние сезоны</i>"

    cwl_used = int((cwl_stats or {}).get("used", 0) or 0) if isinstance(cwl_stats, dict) else 0
    cwl_possible = int((cwl_stats or {}).get("possible", 0) or 0) if isinstance(cwl_stats, dict) else 0
    cwl_missed = int((cwl_stats or {}).get("missed", 0) or 0) if isinstance(cwl_stats, dict) else 0
    cwl_avg_stars = float((cwl_stats or {}).get("avg_stars", 0.0) or 0.0) if isinstance(cwl_stats, dict) else 0.0
    cwl_avg_destr = float((cwl_stats or {}).get("avg_destr", 0.0) or 0.0) if isinstance(cwl_stats, dict) else 0.0
    if cwl_possible > 0:
        cwl_line = (
            f"🏅 ЛВК (сезон): атаки <b>{cwl_used}/{cwl_possible}</b>"
            f" • пропуски <b>{cwl_missed}</b>"
            f" • ср.звёзды <b>{cwl_avg_stars:.2f}</b>"
            f" • ср.% <b>{cwl_avg_destr:.0f}%</b>"
        )
    else:
        cwl_line = "🏅 ЛВК (сезон): <i>данных нет</i>"

    caption = build_player_report_caption(
        player or {},
        member,
        context_label,
        scores,
        capital_line,
        cwl_line,
        updated,
    )

    await _progress(6, total_steps, "Готово.")

    tag_compact = tag.lstrip("#")
    kb = player_report_keyboard(tag_compact)

    if edit_message_id is not None:
        media = InputMediaPhoto(
            media=BufferedInputFile(img_bytes, filename=f"player_{tag_compact}.png"),
            caption=caption,
            parse_mode="HTML",
        )
        await bot.edit_message_media(
            chat_id=chat_id,
            message_id=edit_message_id,
            media=media,
            reply_markup=kb,
        )
        logger.info("[PHOTO] player_report tag=%s mode=edit duration=%.3fs", tag, time.perf_counter() - report_started)
        return edit_message_id

    sent = await bot.send_photo(
        chat_id=chat_id,
        photo=BufferedInputFile(img_bytes, filename=f"player_{tag_compact}.png"),
        caption=caption,
        parse_mode="HTML",
        reply_markup=kb,
    )
    logger.info("[PHOTO] player_report tag=%s mode=send duration=%.3fs", tag, time.perf_counter() - report_started)
    return sent.message_id


def build_war_text(data: dict, *, mode: str = "war", include_title: bool = True) -> str:
    state = str(data.get("state", "notInWar"))
    team_size = data.get("teamSize", "—")
    default_apm = 1 if mode == "cwl" else 2
    attacks_per_member = int(data.get("attacksPerMember", default_apm) or default_apm)
    if mode == "cwl":
                                                         
        attacks_per_member = 1

    our = data.get("clan", {}) or {}
    opp = data.get("opponent", {}) or {}

    our_name = _safe(our.get("name", "Мы"))
    opp_name = _safe(opp.get("name", "Соперник"))

    our_stars = int(our.get("stars", 0) or 0)
    opp_stars = int(opp.get("stars", 0) or 0)
    our_destr = float(our.get("destructionPercentage", 0.0) or 0.0)
    opp_destr = float(opp.get("destructionPercentage", 0.0) or 0.0)
    our_attacks = int(our.get("attacks", 0) or 0)
    opp_attacks = int(opp.get("attacks", 0) or 0)

    total_attacks = (
        int(team_size) * attacks_per_member if str(team_size).isdigit() else None
    )
    our_left = (total_attacks - our_attacks) if isinstance(total_attacks, int) else None
    opp_left = (total_attacks - opp_attacks) if isinstance(total_attacks, int) else None

    prep = _format_time_utc(data.get("preparationStartTime"))
    start = _format_time_utc(data.get("startTime"))
    end = _format_time_utc(data.get("endTime"))
    left = _time_left(data.get("endTime"))

    if state == "notInWar":
        return "😴 Сейчас войны нет."

    our_members = our.get("members", []) or []
    opp_members = opp.get("members", []) or []
    our_by_tag = {m.get("tag"): m for m in our_members if isinstance(m, dict)}
    opp_by_tag = {m.get("tag"): m for m in opp_members if isinstance(m, dict)}

    missing: list[str] = []
    for m in our_members:
        if not isinstance(m, dict):
            continue
        raw_name = str(m.get("name", "—") or "—")
        th = m.get("townhallLevel", "?")
        used = len(m.get("attacks", []) or [])
        if used < attacks_per_member:
            name_html = _maybe_mention_player(raw_name, m.get("tag"))
            missing.append(f"{name_html} (TH{th}) — {used}/{attacks_per_member}")

    opp_missing_count = 0
    for m in opp_members:
        if not isinstance(m, dict):
            continue
        used = len(m.get("attacks", []) or [])
        if used < attacks_per_member:
            opp_missing_count += 1

    attacks_flat: list[dict] = []
    for m in our_members:
        for a in (m.get("attacks") or []):
            if isinstance(a, dict):
                attacks_flat.append(a)
    attacks_flat.sort(key=lambda a: a.get("order", 10**9))

                         
                                              
                                                                                
    attack_limit = 25
    if str(team_size).isdigit() and int(team_size) <= 20:
        attack_limit = 200                     
    attacks_slice = attacks_flat[-attack_limit:]

    last_attacks_lines: list[str] = []
    for a in attacks_slice:
        attacker = our_by_tag.get(a.get("attackerTag")) or {}
        defender = opp_by_tag.get(a.get("defenderTag")) or {}
        attacker_raw = str(attacker.get("name") or a.get("attackerTag") or "—")
        attacker_name = _maybe_mention_player(attacker_raw, attacker.get("tag"))
        defender_name = _safe(defender.get("name", a.get("defenderTag", "—")))
        dpos = defender.get("mapPosition", "?")
        stars = int(a.get("stars", 0) or 0)
        destr = int(a.get("destructionPercentage", 0) or 0)
        stars_str = "⭐" * stars + "☆" * (3 - stars)
        last_attacks_lines.append(
            f"{attacker_name} → #{dpos} <b>{defender_name}</b> — {stars_str} — <b>{destr}%</b>"
        )

    if missing:
        label = "❌ <b>Кто не атаковал:</b>" if state == "warEnded" else "❌ <b>Кому ещё нужно атаковать:</b>"
        missing_block = "\n\n" + label + "\n" + "\n".join(
            f"{i}. {line}" for i, line in enumerate(missing, start=1)
        )
    else:
        missing_block = "\n\n✅ <b>По нашим — все атаки сделаны.</b>"
    last_attacks_block = ""
    if last_attacks_lines:
        last_attacks_block = "\n\n🧾 <b>Последние атаки:</b>\n" + "\n".join(
            f"{i}. {line}" for i, line in enumerate(last_attacks_lines, start=1)
        )

    left_line = ""
    if our_left is not None and opp_left is not None:
        left_line = (
            f"\nАтаки: <b>{our_attacks}/{total_attacks}</b> (осталось {our_left})"
            f" • Соперник <b>{opp_attacks}/{total_attacks}</b> (осталось {opp_left})"
        )

    time_block = f"⏳ Осталось: <b>{_safe(left)}</b>\n\n"
    if state == "warEnded":
        time_block = "\n\n"

    body = (
        f"Тег клана: <code>{_safe(CLAN_TAG)}</code>\n"
        f"Статус: <b>{_safe(_normalize_state_label(state))}</b>\n"
        f"Формат: <b>{team_size}×{team_size}</b> • атак на участника: <b>{attacks_per_member}</b>\n"
        f"🏁 Конец: <b>{_safe(end)}</b>\n"
        f"{time_block}"
        f"🏰 <b>{our_name}</b>: ⭐ <b>{our_stars}</b> • 💥 <b>{our_destr:.2f}%</b>\n"
        f"🟥 <b>{opp_name}</b>: ⭐ <b>{opp_stars}</b> • 💥 <b>{opp_destr:.2f}%</b>"
        f"{left_line}"
        f"\nБез атак: мы <b>{len(missing)}</b> • соперник <b>{opp_missing_count}</b>"
        f"{missing_block}"
        f"{last_attacks_block}"
    )
    if not include_title:
        return body
    title = (
        "🏅 <b>ЛВК — Война</b>\n━━━━━━━━━━━━━━━━━━━━\n\n"
        if mode == "cwl"
        else "⚔️ <b>Война</b>\n\n"
    )
    return title + body


def build_leaders_text(members: list[dict]) -> str:
    roles = {"leader", "coLeader", "admin", "elder"}
    role_order = {"leader": 0, "coLeader": 1, "admin": 2, "elder": 2}
    leaders = [m for m in members if isinstance(m, dict) and m.get("role") in roles]
    leaders.sort(key=lambda m: (role_order.get(m.get("role", ""), 9), -m.get("trophies", 0)))

    lines: list[str] = []
    for idx, m in enumerate(leaders, start=1):
        name = _safe(m.get("name", "—"))
        tag = _safe(m.get("tag", ""))
        th = m.get("townHallLevel", "?")
        trophy_league = _safe((m.get("league") or {}).get("name", "—"))
        ranked_league = _safe((m.get("leagueTier") or {}).get("name", "—"))
        role = m.get("role", "member")
        role_emoji = get_role_emoji(role)
        role_label = get_role_label(role)
        lines.append(
            f"{idx}. {role_emoji} <b>{role_label}:</b> <b>{name}</b> <code>{tag}</code>\n"
            f"    🏰 TH{th} • ⚡ {ranked_league} • 🏅 {trophy_league}"
        )

    body = "\n\n".join(lines) if lines else "<i>Нет данных.</i>"
    return (
        "👑 <b>Руководство клана</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"Клан: <code>{_safe(CLAN_TAG)}</code>\n\n"
        + body
    )


def build_warlog_text(data: dict) -> str:
    items = data.get("items", []) if isinstance(data, dict) else []
    if not isinstance(items, list) or not items:
        return (
            "📜 <b>Журнал войн</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "<i>Нет записей.</i>"
        )

    lines: list[str] = []
    for idx, it in enumerate(items[:5], start=1):
        if not isinstance(it, dict):
            continue
        result = str(it.get("result", "—"))
        result_ru = {"win": "Победа", "lose": "Поражение", "tie": "Ничья"}.get(result, result)
        end_time = _format_time_utc(it.get("endTime"))
        team_size = it.get("teamSize", "—")

        clan = it.get("clan", {}) or {}
        opp = it.get("opponent", {}) or {}
        opp_name = _safe(opp.get("name", "Соперник"))

        c_stars = int(clan.get("stars", 0) or 0)
        o_stars = int(opp.get("stars", 0) or 0)
        c_d = float(clan.get("destructionPercentage", 0.0) or 0.0)
        o_d = float(opp.get("destructionPercentage", 0.0) or 0.0)

        lines.append(
            f"{idx}. <b>{result_ru}</b> vs <b>{opp_name}</b> ({team_size}×{team_size})\n"
            f"  ⭐ <b>{c_stars}</b>:<b>{o_stars}</b> • 💥 <b>{c_d:.2f}%</b>:<b>{o_d:.2f}%</b>\n"
            f"  🕒 {_safe(end_time)}"
        )

    return (
        "📜 <b>Журнал войн (последние 5)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        + "\n\n".join(lines)
    )


def build_capital_text(data: dict) -> str:
    items = data.get("items", []) if isinstance(data, dict) else []
    if not isinstance(items, list) or not items:
        return (
            "🏚️ <b>Столица клана</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "<i>Нет данных по рейдам.</i>"
        )

    season = items[0] if isinstance(items[0], dict) else {}
    state = _safe(season.get("state", "—"))
    start = _safe(_format_time_utc(season.get("startTime")))
    end = _safe(_format_time_utc(season.get("endTime")))
    loot = format_number(season.get("capitalTotalLoot"))
    raids = season.get("raidsCompleted", 0)
    attacks = season.get("totalAttacks", 0)
    destroyed = season.get("enemyDistrictsDestroyed", 0)
    off = season.get("offensiveReward", 0)
    deff = season.get("defensiveReward", 0)

    members = season.get("members", []) or []
    if isinstance(members, list):
        members_sorted = sorted(
            [m for m in members if isinstance(m, dict)],
            key=lambda m: m.get("capitalResourcesLooted", 0),
            reverse=True,
        )
    else:
        members_sorted = []

    top_lines: list[str] = []
    for idx, m in enumerate(members_sorted[:10], start=1):
        name = _safe(m.get("name", "—"))
        tag = _safe(m.get("tag", ""))
        m_loot = format_number(m.get("capitalResourcesLooted"))
        used = m.get("attacks", 0)
        limit_ = m.get("attackLimit", 0)
        bonus = m.get("bonusAttackLimit", 0)
        top_lines.append(
            f"{idx}. <b>{name}</b> <code>{tag}</code>\n"
            f"   🪙 {m_loot} • ⚔️ {used}/{limit_}+{bonus}"
        )

    top_block = "\n\n".join(top_lines) if top_lines else "<i>Нет данных.</i>"

    return (
        "🏚️ <b>Столица клана — рейды</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"Статус: <b>{state}</b>\n"
        f"Период: <code>{start}</code> → <code>{end}</code>\n\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🪙 Лут: <b>{loot}</b>\n"
        f"🏰 Райдов завершено: <b>{raids}</b>\n"
        f"⚔️ Атак всего: <b>{attacks}</b>\n"
        f"💥 Районов уничтожено: <b>{destroyed}</b>\n"
        f"🎖 Награда (атака/защита): <b>{off}</b>/<b>{deff}</b>\n\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "<b>Топ 10 по луту:</b>\n\n"
        + top_block
    )


def clan_profile_url(clan_tag: str) -> str:
    tag = _norm_tag(clan_tag).lstrip("#")
    return f"https://link.clashofclans.com/en?action=OpenClanProfile&tag={tag}"


def player_profile_url(player_tag: str) -> str:
    tag = _norm_tag(player_tag).lstrip("#")
    return f"https://link.clashofclans.com/en?action=OpenPlayerProfile&tag={tag}"


def search_members(members: list[dict], query: str) -> list[dict]:
    q = (query or "").strip().lower()
    if not q:
        return []
    res: list[dict] = []
    for m in members:
        if not isinstance(m, dict):
            continue
        name = str(m.get("name", "")).lower()
        tag = str(m.get("tag", "")).lower()
        if q in name or q in tag:
            res.append(m)
    return res


def build_player_text(data: dict) -> str:
    name = _safe(data.get("name", "—"))
    tag = _safe(data.get("tag", "—"))
    th_level = data.get("townHallLevel", "—")
    bh_level = data.get("builderHallLevel", "—")
    exp_level = data.get("expLevel", "—")
    trophies = format_number(data.get("trophies"))
    best_trophies = format_number(data.get("bestTrophies"))
    war_stars = format_number(data.get("warStars"))
    attack_wins = format_number(data.get("attackWins"))
    defense_wins = format_number(data.get("defenseWins"))
    donations = format_number(data.get("donations"))
    donations_received = format_number(data.get("donationsReceived"))
    trophy_league = _safe(data.get("league", {}).get("name", "Без лиги"))
    ranked_league = _safe((data.get("leagueTier") or {}).get("name", "—"))
    league_group_tag = _safe(data.get("currentLeagueGroupTag", ""))
    league_season_id = data.get("currentLeagueSeasonId")
    league_season = _safe(league_season_id) if league_season_id is not None else ""

    clan_data = data.get("clan", {}) or {}
    clan_name = _safe(clan_data.get("name", "Нет клана"))
    clan_tag = _safe(clan_data.get("tag", ""))

    role = data.get("role", "member")
    role_label = get_role_label(role)
    role_emoji = get_role_emoji(role)

    def th_emoji(level: int | str) -> str:
        try:
            lvl = int(level)
            return "🏰" if lvl >= 12 else "🏠"
        except (ValueError, TypeError):
            return "🏠"

    link = player_profile_url(tag)

    text = (
        f"👤 <b>Профиль игрока</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n\n"
        f"🎮 <b>Ник:</b> {name}\n"
        f"Тег: <code>{tag}</code>\n"
        f"📊 <b>Уровень:</b> {exp_level}\n"
        f"⚡ <b>Ранг:</b> {ranked_league}\n"
        f"🏅 <b>Трофейная лига:</b> {trophy_league}\n\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"{th_emoji(th_level)} <b>ТХ:</b> {th_level}\n"
        f"🔨 <b>БХ:</b> {bh_level}\n\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🏆 <b>Трофеи:</b> {trophies}\n"
        f"🥇 <b>Лучшие:</b> {best_trophies}\n"
        f"⭐ <b>Звёзды войны:</b> {war_stars}\n"
        f"⚔️ <b>Победы атаки:</b> {attack_wins}\n"
        f"🛡 <b>Победы защиты:</b> {defense_wins}\n\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎁 <b>Отдал:</b> {donations}\n"
        f"📥 <b>Получил:</b> {donations_received}\n\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🏰 <b>Клан:</b> {clan_name}"
    )
    if clan_tag:
        text += f" <code>{clan_tag}</code>"
    text += f"\n{role_emoji} <b>Роль:</b> {role_label}\n\n🔗 {link}"
    if league_group_tag or league_season:
        text += "\n\n━━━━━━━━━━━━━━━━━━━━\n"
        if league_group_tag:
            text += f"Группа ранга: <code>{league_group_tag}</code>\n"
        if league_season:
            text += f"Сезон ранга: <code>{league_season}</code>"
    return text


def _norm_tag(tag: str | None) -> str:
    if not tag:
        return ""
    t = str(tag).strip()
    if t.lower().startswith("%23"):
        t = "#" + t[3:]
    if not t.startswith("#"):
        t = "#" + t
    return t.upper()


def get_cwl_group() -> dict | None:
    return clash_get(f"/clans/{encode_tag(CLAN_TAG)}/currentwar/leaguegroup")


def get_cwl_war(war_tag: str) -> dict | None:
    return clash_get(f"/clanwarleagues/wars/{encode_tag(war_tag)}")


def get_warlog() -> dict | None:
    return clash_get(f"/clans/{encode_tag(CLAN_TAG)}/warlog")


def get_capital_raid_seasons(limit: int = 1) -> dict | None:
    return clash_get(f"/clans/{encode_tag(CLAN_TAG)}/capitalraidseasons?limit={limit}")


def find_our_war_in_round(round_data: dict, clan_tag: str) -> tuple[str | None, dict | None]:
    tags = round_data.get("warTags", []) if isinstance(round_data, dict) else []
    for wt in tags:
        if not isinstance(wt, str) or wt == "#0":
            continue
        war = get_cwl_war(wt)
        if not isinstance(war, dict) or war.get("_error"):
            continue
        ctag = _norm_tag((war.get("clan") or {}).get("tag"))
        otag = _norm_tag((war.get("opponent") or {}).get("tag"))
        if ctag == clan_tag or otag == clan_tag:
            return wt, war
    return None, None


def get_current_cwl_war_for_clan() -> tuple[str | None, dict | None]:
    """
    Try to find an active CWL war for our clan.
    Returns (war_tag, war_data) or (None, None).
    """
    group = get_cwl_group()
    if not isinstance(group, dict) or group.get("_error"):
        return None, None

    rounds = group.get("rounds", []) or []
    our_tag = _norm_tag(CLAN_TAG)
    for r in rounds:
        if not isinstance(r, dict):
            continue
        tags = r.get("warTags", []) or []
        for wt in tags:
            if not isinstance(wt, str) or wt == "#0":
                continue
            war = get_cwl_war(wt)
            if not isinstance(war, dict):
                continue
            state = str(war.get("state", ""))
            if state not in {"preparation", "inWar"}:
                continue
            ctag = _norm_tag((war.get("clan") or {}).get("tag"))
            otag = _norm_tag((war.get("opponent") or {}).get("tag"))
            if ctag == our_tag or otag == our_tag:
                return wt, war

    return None, None


def get_war_missing_attacks(war: dict, clan_tag: str) -> tuple[str, list[str], str, str]:
    """
    Returns:
      title: "КВ" or "ЛВК"
      missing_lines: list of formatted lines with players missing attacks
      state: war state
      end_time: endTime string (API format)
    """
    state = str(war.get("state", "notInWar"))
                                                                                       
    deadline = war.get("endTime") if state == "inWar" else war.get("startTime")
    end_time = str(deadline or "")

    attacks_per_member = int(war.get("attacksPerMember", 2) or 2)
    clan = war.get("clan", {}) or {}
    opp = war.get("opponent", {}) or {}

    our_tag = _norm_tag(clan_tag)
    ctag = _norm_tag(clan.get("tag"))
    our_side = clan if ctag == our_tag else opp

    members = our_side.get("members", []) or []
    missing_lines: list[str] = []
    for m in members:
        if not isinstance(m, dict):
            continue
        used = len(m.get("attacks", []) or [])
        if used < attacks_per_member:
            raw_name = str(m.get("name", "—") or "—")
            th = m.get("townhallLevel", m.get("townHallLevel", "?"))
            name_html = _maybe_mention_player(raw_name, m.get("tag"))
            missing_lines.append(f"{name_html} (TH{th}) — {used}/{attacks_per_member}")

    return "Война", missing_lines, state, end_time


def _war_sides(war: dict, clan_tag: str) -> tuple[dict, dict]:
    clan = war.get("clan", {}) or {}
    opp = war.get("opponent", {}) or {}
    our_tag = _norm_tag(clan_tag)
    ctag = _norm_tag(clan.get("tag"))
    if ctag == our_tag:
        return clan, opp
    otag = _norm_tag(opp.get("tag"))
    if otag == our_tag:
        return opp, clan
    return clan, opp


def _war_id_kv(war: dict) -> str:
    start_time = str(war.get("startTime") or "")
    opp_tag = _norm_tag(((war.get("opponent") or {}).get("tag"))).lstrip("#")
    return f"kv|{start_time}|{opp_tag}"


def _war_result_label(our: dict, opp: dict) -> str:
    our_stars = int(our.get("stars", 0) or 0)
    opp_stars = int(opp.get("stars", 0) or 0)
    if our_stars != opp_stars:
        return "Победа" if our_stars > opp_stars else "Поражение"
    our_d = float(our.get("destructionPercentage", 0.0) or 0.0)
    opp_d = float(opp.get("destructionPercentage", 0.0) or 0.0)
    if abs(our_d - opp_d) >= 0.01:
        return "Победа" if our_d > opp_d else "Поражение"
    return "Ничья"


def _format_missing_block(missing: list[str], limit: int = 20) -> str:
    if not missing:
        return "✅ Все атаки сделаны."
    block = "\n".join(f"{i}. {line}" for i, line in enumerate(missing[:limit], start=1))
    if len(missing) > limit:
        block += f"\n…и ещё <b>{len(missing) - limit}</b>"
    return "Кому ещё нужно атаковать:\n" + block


def build_war_end_text(war: dict, *, kind: str, mention_player=None) -> str:
    """Create a readable final result for both regular wars and CWL wars."""
    our, opp = _war_sides(war, CLAN_TAG)
    result = _war_result_label(our, opp)
    our_name = _safe(our.get("name") or CLAN_DISPLAY_NAME or "Наш клан")
    opp_name = _safe(opp.get("name") or "Соперник")
    our_stars = int(our.get("stars", 0) or 0)
    opp_stars = int(opp.get("stars", 0) or 0)
    our_destr = float(our.get("destructionPercentage", 0.0) or 0.0)
    opp_destr = float(opp.get("destructionPercentage", 0.0) or 0.0)
    attacks_per_member = 1 if kind == "ЛВК" else int(war.get("attacksPerMember", 2) or 2)
    team_size = int(war.get("teamSize", 0) or 0)
    total_attacks = team_size * attacks_per_member if team_size else 0

    our_members = [m for m in (our.get("members") or []) if isinstance(m, dict)]
    opp_members = [m for m in (opp.get("members") or []) if isinstance(m, dict)]
    opp_by_tag = {_norm_tag(m.get("tag")): m for m in opp_members}
    used_attacks = sum(len(m.get("attacks", []) or []) for m in our_members)
    no_attack: list[str] = []
    attack_blocks: list[str] = []

    for member in our_members:
        raw_name = str(member.get("name") or "—")
        name = mention_player(raw_name) if mention_player else _maybe_mention_player(raw_name, member.get("tag"))
        attacks = [a for a in (member.get("attacks") or []) if isinstance(a, dict)]
        if not attacks:
            no_attack.append(name)
            continue

        hits: list[str] = []
        stars_total = 0
        destruction_total = 0.0
        for attack in attacks:
            stars = int(attack.get("stars", 0) or 0)
            destruction = float(attack.get("destructionPercentage", 0) or 0)
            stars_total += stars
            destruction_total += destruction
            defender = opp_by_tag.get(_norm_tag(attack.get("defenderTag"))) or {}
            target_name = _safe(defender.get("name") or attack.get("defenderTag") or "цель")
            target_pos = defender.get("mapPosition", "?")
            hits.append(f"↳ #{target_pos} <b>{target_name}</b> — ⭐{stars} • 💥{destruction:.0f}%")

        attack_blocks.append(
            f"👤 {name}\n"
            f"Атаки: <b>{len(attacks)}/{attacks_per_member}</b> • "
            f"⭐<b>{stars_total}</b> • 💥<b>{destruction_total:.0f}%</b>\n"
            + "\n".join(hits)
        )

    result_icon = {"Победа": "🏆", "Поражение": "💢", "Ничья": "🤝"}.get(result, "🏁")
    text = (
        f"🏁 <b>{kind} завершилась</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"{result_icon} Итог: <b>{result}</b>\n\n"
        "⭐ <b>Звёзды</b>\n"
        f"<b>{our_name}</b> — <b>{our_stars}</b>\n"
        f"<b>{opp_name}</b> — <b>{opp_stars}</b>\n\n"
        "💥 <b>Разрушение</b>\n"
        f"<b>{our_name}</b> — <b>{our_destr:.2f}%</b>\n"
        f"<b>{opp_name}</b> — <b>{opp_destr:.2f}%</b>\n\n"
        f"🎯 <b>Использовано атак:</b> <b>{used_attacks} из {total_attacks or '—'}</b>"
    )

    if no_attack:
        no_attack_lines: list[str] = []
        for name in no_attack:
            candidate = f"• {name}"
                                                                             
                                                                          
            if sum(len(line) + 1 for line in no_attack_lines) + len(candidate) > 1500:
                break
            no_attack_lines.append(candidate)
        text += "\n\n🚫 <b>Без атак:</b>\n" + "\n".join(no_attack_lines)
        if len(no_attack_lines) < len(no_attack):
            text += f"\n… и ещё <b>{len(no_attack) - len(no_attack_lines)}</b>."
    else:
        text += "\n\n✅ <b>Все участники атаковали.</b>"

    if not attack_blocks:
        return text

    text += "\n\n⚔️ <b>Результаты атак:</b>"
                                                                            
                                                                                 
    shown = 0
    for block in attack_blocks:
        candidate = f"\n\n{block}"
        if len(text) + len(candidate) > 3850:
            break
        text += candidate
        shown += 1
    if shown < len(attack_blocks):
        text += f"\n\n… подробности показаны для {shown} из {len(attack_blocks)} атаковавших."
    return text


async def _deliver_due_war_notifications(bot: Bot, chat_id: int, topic_tid: int | None) -> None:
    for row in await _db_claim_due_war_notifications(chat_id):
        war_id = str(row.get("war_id") or "")
        notification_type = str(row.get("notification_type") or "")
        attempts = int(row.get("attempt_count") or 0)
        if attempts > 1:
            logger.info("[WAR] notification_retry war_id=%s type=%s attempt=%s", war_id, notification_type, attempts)
        try:
            await bot.send_message(
                chat_id,
                str(row.get("message_text") or ""),
                parse_mode="HTML",
                disable_web_page_preview=True,
                message_thread_id=topic_tid,
            )
        except Exception as exc:
            try:
                failure = await _db_mark_war_notification_failed(war_id, notification_type, exc)
                if failure is None:
                    logger.warning("[WAR] notification_failure_state_lost war_id=%s type=%s error=%s", war_id, notification_type, exc)
                else:
                    status, attempt_count = failure
                    event = "notification_dead" if status == "dead" else "notification_failed"
                    logger.warning("[WAR] %s war_id=%s type=%s attempt=%s error=%s", event, war_id, notification_type, attempt_count, exc)
            except Exception as db_exc:
                logger.error("[DB] notification_failure_save_failed war_id=%s type=%s error=%s", war_id, notification_type, db_exc)
            continue
        try:
            if await _db_mark_war_notification_sent(war_id, notification_type):
                logger.info("[WAR] notification_sent war_id=%s type=%s", war_id, notification_type)
            else:
                logger.warning("[WAR] notification_sent_state_lost war_id=%s type=%s", war_id, notification_type)
        except Exception as exc:
            logger.error("[DB] notification_sent_mark_failed war_id=%s type=%s error=%s", war_id, notification_type, exc)


async def _broadcast_milestones_loop(bot: Bot, chat_id: int) -> None:
    """
    Auto broadcasts war/CWL milestone notifications as NEW messages (no spam):
    Exactly 4 key moments per war:
    - start (when war becomes inWar)
    - mid (примерно середина войны)
    - last hour (or final minutes)
    - end result
    """
                                                                   
    poll_seconds = 420             

    active_id: str | None = None
    active_kind: str | None = None                
    active_war_tag: str | None = None
    sent: set[str] = set()
    idle_misses = 0
                                                                   
    cwl_scan_cooldown_seconds = 600            
    cwl_next_scan_at: float = 0.0

                                                                              
                                                                   
    topic_tid: int | None = None
    try:
        if int(chat_id) == int(CHAT_ID) and int(CHAT_MAIN_THREAD_ID or 0) > 0:
            topic_tid = int(CHAT_MAIN_THREAD_ID)
    except Exception:
        topic_tid = None

    async def _send(text: str) -> None:
        await bot.send_message(
            chat_id,
            text,
            parse_mode="HTML",
            disable_web_page_preview=True,
            message_thread_id=topic_tid,
        )

    while True:
        try:
            await _refresh_links_cache()
            await _deliver_due_war_notifications(bot, chat_id, topic_tid)
            mention_map = await _group_nick_mention_map(chat_id)

            def _mention_war_player(name: str) -> str:
                return _mention_from_group_nicks(name, mention_map)

            now = datetime.now(timezone.utc)

            kind = ""
            war: dict | None = None
            war_id = ""
            war_tag = None

                                           
                                                                                      
                                                                                              
            cwl_tag: str | None = None
            cwl_war: dict | None = None
            if active_kind == "ЛВК" and active_war_tag:
                cw = await asyncio.to_thread(get_cwl_war, active_war_tag)
                if isinstance(cw, dict) and not cw.get("_error") and str(cw.get("state", "")) in {
                    "preparation",
                    "inWar",
                    "warEnded",
                }:
                    cwl_tag, cwl_war = active_war_tag, cw
                else:
                                                        
                    active_war_tag = None
                    active_kind = None

            if not cwl_tag and time.time() >= cwl_next_scan_at:
                cwl_tag, cwl_war = await asyncio.to_thread(get_current_cwl_war_for_clan)
                cwl_next_scan_at = time.time() + cwl_scan_cooldown_seconds
            if cwl_tag and isinstance(cwl_war, dict) and not cwl_war.get("_error"):
                kind = "ЛВК"
                war = cwl_war
                war_tag = str(cwl_tag)
                war_id = f"cwl|{_norm_tag(war_tag)}"
            else:
                kv = await asyncio.to_thread(get_current_war, CLAN_TAG)
                if isinstance(kv, dict) and not kv.get("_error"):
                    kind = "КВ"
                    war = kv
                    war_id = _war_id_kv(kv)

                                 
                                                                                                
            if not kind or not isinstance(war, dict):
                idle_misses += 1
                if idle_misses >= 6:               
                    active_id = None
                    active_kind = None
                    active_war_tag = None
                    sent.clear()
                await asyncio.sleep(poll_seconds)
                continue
            idle_misses = 0

            state = str(war.get("state", "notInWar"))
            if state not in {"preparation", "inWar", "warEnded"}:
                await asyncio.sleep(poll_seconds)
                continue

                                          
            if war_id != active_id:
                active_id = war_id
                active_kind = kind
                active_war_tag = war_tag
                sent.clear()

            our, opp = _war_sides(war, CLAN_TAG)
            opp_name = _safe(opp.get("name", "соперник"))
            team_size = war.get("teamSize", "—")

                    
            start_dt = _parse_coc_time(str(war.get("startTime") or ""))
            end_dt = _parse_coc_time(str(war.get("endTime") or ""))
            if not start_dt or not end_dt:
                await asyncio.sleep(poll_seconds)
                continue
            duration = max(1, int((end_dt - start_dt).total_seconds()))
            elapsed = int((now - start_dt).total_seconds())
            remaining = int((end_dt - now).total_seconds())
            if state == "inWar" and elapsed > poll_seconds * 2 and "start" not in sent:
                sent.add("start")

                                                  
            attacks_per_member = 1 if kind == "ЛВК" else int(war.get("attacksPerMember", 2) or 2)
            missing_lines: list[str] = []
            members = (our.get("members") or []) if isinstance(our.get("members"), list) else []
            for m in members:
                if not isinstance(m, dict):
                    continue
                used = len(m.get("attacks", []) or [])
                if used < attacks_per_member:
                    raw_name = str(m.get("name", "—") or "—")
                    th = m.get("townhallLevel", m.get("townHallLevel", "?"))
                    name_html = _mention_war_player(raw_name)
                    missing_lines.append(f"{name_html} (TH{th}) — {used}/{attacks_per_member}")
 
                                                          
            war_sent = _broadcast_sent.get(active_id or "", {})
            now_ts = time.time()

            def _can_send(key: str, cooldown_sec: int = 48 * 3600) -> bool:
                last = float(war_sent.get(key, 0.0) or 0.0)
                return (now_ts - last) >= cooldown_sec

            if state == "inWar":
                time_left = _time_left(str(war.get("endTime") or ""))

                                                                                        
                if "start" not in sent and _can_send("start"):
                    text = (
                        f"🔥 <b>{kind} началась!</b>\n"
                        "━━━━━━━━━━━━━━━━━━━━\n\n"
                        f"Против: <b>{opp_name}</b>\n"
                        f"Формат: <b>{team_size}×{team_size}</b> • атаки: <b>{attacks_per_member}</b>\n"
                        f"До конца: <b>{_safe(time_left)}</b>\n\n"
                        f"{_format_missing_block(missing_lines)}"
                    )
                    await _send(text)
                    sent.add("start")
                    war_sent["start"] = now_ts
                elif elapsed >= int(duration * 0.50) and "mid" not in sent and remaining > 3600 and _can_send("mid"):
                    text = (
                        f"⏱️ <b>{kind}: середина войны</b>\n"
                        "━━━━━━━━━━━━━━━━━━━━\n\n"
                        f"До конца: <b>{_safe(time_left)}</b>\n"
                        f"Против: <b>{opp_name}</b>\n\n"
                        f"{_format_missing_block(missing_lines)}"
                    )
                    await _send(text)
                    sent.add("mid")
                    war_sent["mid"] = now_ts
                elif remaining <= 3600 and remaining > 0 and "last_hour" not in sent and _can_send("last_hour"):
                    urgent_label = "финальные минуты" if remaining <= 600 else "последний час"
                    text = (
                        f"🚨 <b>{kind}: {urgent_label}!</b>\n"
                        "━━━━━━━━━━━━━━━━━━━━\n\n"
                        f"Осталось: <b>{_safe(time_left)}</b>\n\n"
                        f"{_format_missing_block(missing_lines)}"
                    )
                    await _send(text)
                    sent.add("last_hour")
                    war_sent["last_hour"] = now_ts

                if active_id:
                                
                    _broadcast_sent[active_id] = war_sent

                           
            if state == "warEnded" or remaining <= 0:
                if "end" not in sent and _can_send("end", 7 * 24 * 3600):
                    final_war = war
                    if kind == "ЛВК" and active_war_tag:
                        fw = await asyncio.to_thread(get_cwl_war, active_war_tag)
                        if isinstance(fw, dict) and not fw.get("_error"):
                            final_war = fw
                    text = build_war_end_text(final_war or {}, kind=kind, mention_player=_mention_war_player)
                    queue_status = await _db_queue_war_notification(active_id or war_id, "end", chat_id, text)
                    if queue_status in {"pending", "failed"}:
                        await _deliver_due_war_notifications(bot, chat_id, topic_tid)
                    elif queue_status is None:
                        await _send(text)
                        logger.warning("[WAR] notification_sent_without_outbox war_id=%s kind=%s", active_id or war_id, kind)
                    sent.add("end")
                    if active_id:
                        war_sent["end"] = now_ts
                        _broadcast_sent[active_id] = war_sent

                                                                  
                active_id = None
                active_kind = None
                active_war_tag = None
                sent.clear()

            await asyncio.sleep(poll_seconds)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Broadcast loop error for chat %s: %s", chat_id, exc)
            await asyncio.sleep(poll_seconds)

WEBAPP_DIR = os.path.join(os.path.dirname(__file__), "webapp")


def _json_error(message: str, status: int = 400) -> web.Response:
    return web.json_response({"ok": False, "error": str(message)}, status=status)


def _pick_player_public_fields(player: dict) -> dict:
    league = player.get("league") if isinstance(player.get("league"), dict) else {}
    clan = player.get("clan") if isinstance(player.get("clan"), dict) else {}
    return {
        "name": str(player.get("name") or ""),
        "tag": str(player.get("tag") or ""),
        "townHallLevel": player.get("townHallLevel"),
        "expLevel": player.get("expLevel"),
        "league": {"name": str(league.get("name") or "")} if league else {"name": ""},
        "clan": {"name": str(clan.get("name") or ""), "tag": str(clan.get("tag") or "")} if clan else {"name": "", "tag": ""},
    }


def _player_in_configured_clan(player: dict | None) -> bool:
    if not isinstance(player, dict):
        return False
    clan = player.get("clan")
    if not isinstance(clan, dict):
        return False
    return _norm_tag(clan.get("tag")) == _norm_tag(CLAN_TAG)


async def http_health(_: web.Request) -> web.Response:
    return web.Response(text="OK", content_type="text/plain")


async def http_ready(_: web.Request) -> web.Response:
    checks = {
        "startup": _startup_ready,
        "telegram": _bot_connected,
        "clash_token": bool(_clash_token),
        "database": False,
    }
    database_error = ""
    try:
        if asyncpg is None or not DATABASE_URL:
            database_error = "database is not configured"
        else:
            pool = await _pg_get_pool()
            async with pool.acquire() as conn:
                await conn.fetchval("SELECT 1")
            checks["database"] = True
    except Exception as exc:
        database_error = str(exc)
    ready = all(checks.values())
    status = 200 if ready else 503
    payload = {
        "ok": ready,
        "checks": checks,
        "uptime_seconds": int(time.monotonic() - PROCESS_STARTED_AT),
        "startup_error": _startup_error if not _startup_ready else "",
    }
    if database_error:
        payload["database_error"] = database_error[:180]
    logger.info("[READY] status=%s checks=%s", status, checks)
    return web.json_response(payload, status=status)


def _rate_limit_response(user: dict) -> web.Response | None:
    retry_after = _consume_heavy_request(int(user.get("id") or 0))
    if retry_after:
        return _json_error(f"Слишком много тяжёлых запросов. Попробуй через {retry_after} сек.", 429)
    return None


async def http_webapp_index(_: web.Request) -> web.StreamResponse:
    index_path = os.path.join(WEBAPP_DIR, "index.html")
    if not os.path.exists(index_path):
        return web.Response(text="webapp not found", status=404)
    return web.FileResponse(index_path, headers={"Cache-Control": "no-store"})


async def http_api_lookup(request: web.Request) -> web.Response:
    try:
        payload = await request.json()
    except Exception:
        return _json_error("Некорректный запрос.", 400)

    init_data = str((payload or {}).get("initData") or "")
    user = _validate_webapp_init_data(init_data)
    if not user:
        return _json_error("Открой это окно через кнопку в боте и попробуй ещё раз.", 403)
    limited = _rate_limit_response(user)
    if limited:
        return limited

    tag = str((payload or {}).get("tag") or "")
    if not validate_tag(tag):
        return _json_error("Тег выглядит неверно.", 400)
    tag = _norm_tag(tag)

    player = await asyncio.to_thread(get_player_info, tag)
    err = check_api_error(player, context="webapp lookup player")
    if err:
        return _json_error("Не получилось найти игрока. Проверь тег и попробуй ещё раз.", 404)
    if not _player_in_configured_clan(player):
        return _json_error("Этот игрок не состоит в нашем клане. Привязать можно только участника клана.", 403)

    return web.json_response({"ok": True, "player": _pick_player_public_fields(player or {})})


def verify_player_token(player_tag: str, token: str) -> dict | None:
    """
    POST /players/{playerTag}/verifytoken
    Returns dict like {"status":"ok"} or {"status":"invalid"}.
    """
    global _clash_token
    try:
        if not _clash_token:
            get_clash_token()
        encoded = encode_tag(player_tag)
        url = f"{COC_API_BASE}/players/{encoded}/verifytoken"
        headers = {
            "Authorization": f"Bearer {_clash_token}",
            "Accept": "application/json",
        }
        resp = requests.post(
            url,
            headers=headers,
            json={"token": str(token)},
            timeout=REQUEST_TIMEOUT,
        )
        if resp.status_code in (401, 403):
            refresh_token()
            headers["Authorization"] = f"Bearer {_clash_token}"
            resp = requests.post(
                url,
                headers=headers,
                json={"token": str(token)},
                timeout=REQUEST_TIMEOUT,
            )
        if resp.status_code == 200:
            return resp.json()
        if resp.status_code in (400, 404):
            try:
                return resp.json()
            except Exception:
                return {"status": "invalid"}
        if resp.status_code == 503:
            return {"_error": "maintenance"}
        return {"_error": "http", "status_code": resp.status_code}
    except Exception as exc:
        logger.error("verifytoken failed: %s", exc)
        return None


async def http_api_verify(request: web.Request) -> web.Response:
    try:
        payload = await request.json()
    except Exception:
        return _json_error("Некорректный запрос.", 400)

    init_data = str((payload or {}).get("initData") or "")
    user = _validate_webapp_init_data(init_data)
    if not user:
        return _json_error("Открой это окно через кнопку в боте и попробуй ещё раз.", 403)
    limited = _rate_limit_response(user)
    if limited:
        return limited

    tag = str((payload or {}).get("tag") or "")
    token = str((payload or {}).get("token") or "").strip()
    if not validate_tag(tag):
        return _json_error("Тег выглядит неверно.", 400)
    if not (6 <= len(token) <= 32) or not token.isalnum():
        return _json_error("Токен выглядит неверно.", 400)

    tag = _norm_tag(tag)

    res = await asyncio.to_thread(verify_player_token, tag, token)
    if res is None:
        return _json_error("Не удалось проверить токен. Попробуй ещё раз.", 502)
    if isinstance(res, dict) and res.get("_error") == "maintenance":
        return _json_error("Сейчас сервис недоступен. Попробуй чуть позже.", 503)

    status = str((res or {}).get("status") or "").lower()
    if status != "ok":
        return _json_error("Неверный токен или срок истёк.", 400)

    player = await asyncio.to_thread(get_player_info, tag)
    err = check_api_error(player, context="webapp verify player")
    if err:
        return _json_error("Проверка прошла, но данные игрока сейчас недоступны. Попробуй ещё раз.", 502)
    if not _player_in_configured_clan(player):
        return _json_error("Этот игрок не состоит в нашем клане. Привязать можно только участника клана.", 403)

    try:
        await _pg_ensure_schema()
        link_changed = await _db_upsert_link(
            telegram_user_id=int(user.get("id")),
            coc_tag=tag,
            coc_name=str((player or {}).get("name") or ""),
            tg_username=str(user.get("username") or ""),
            tg_first_name=str(user.get("first_name") or ""),
        )
                                               
        uid = int(user.get("id"))
        tag_n = _norm_tag(tag)
        for cached_tag, cached_uid in list(_links_cache.items()):
            if int(cached_uid) == uid and cached_tag != tag_n:
                _links_cache.pop(cached_tag, None)
        _links_cache[tag_n] = uid
        _tg_links_cache[uid] = {
            "coc_tag": _norm_tag(tag),
            "coc_name": str((player or {}).get("name") or ""),
            "verified_at": str(datetime.now(timezone.utc).isoformat()),
        }
    except LinkAlreadyBoundError as exc:
        logger.warning("DB link conflict for %s: %s", tag, exc)
        return _json_error(str(exc), 409)
    except Exception as exc:
        logger.error("DB upsert failed: %s", exc)
        return _json_error("Не удалось сохранить привязку. Попробуй ещё раз.", 502)

                                 
    try:
        if link_changed and _BOT_INSTANCE and isinstance(CHAT_ID, int) and CHAT_ID != 0:
            tg_name = str(user.get("first_name") or "игрок")
            mention = _mention_html(int(user.get("id")), tg_name)
            coc_name = _safe((player or {}).get("name") or "Игрок")
            await _BOT_INSTANCE.send_message(
                CHAT_ID,
                f"✅ {mention} привязал аккаунт: <b>{coc_name}</b> <code>{_safe(tag)}</code>",
                parse_mode="HTML",
                disable_web_page_preview=True,
                message_thread_id=(CHAT_MAIN_THREAD_ID if int(CHAT_MAIN_THREAD_ID or 0) > 0 else None),
            )
    except Exception:
        pass

    return web.json_response({"ok": True, "player": _pick_player_public_fields(player or {})})


async def http_api_me(request: web.Request) -> web.Response:
    try:
        payload = await request.json()
    except Exception:
        payload = {}

    init_data = str((payload or {}).get("initData") or "")
    user = _validate_webapp_init_data(init_data)
    if not user:
        return _json_error("Открой это окно через кнопку в боте и попробуй ещё раз.", 403)

    try:
        await _pg_ensure_schema()
        link = await get_user_link(int(user.get("id")))
        if not link:
            return web.json_response({"ok": True, "linked": False})
        tag = _norm_tag(link.get("coc_tag"))
        player = await asyncio.to_thread(get_player_info, tag)
        if isinstance(player, dict) and not player.get("_error"):
            return web.json_response(
                {
                    "ok": True,
                    "linked": True,
                    "player": _pick_player_public_fields(player),
                }
            )
        return web.json_response(
            {
                "ok": True,
                "linked": True,
                "player": {"name": str(link.get("coc_name") or ""), "tag": tag},
            }
        )
    except Exception as exc:
        logger.error("WebApp /api/me failed: %s", exc)
        return _json_error("Не удалось загрузить данные. Попробуй ещё раз.", 502)


async def http_api_unlink(request: web.Request) -> web.Response:
    try:
        payload = await request.json()
    except Exception:
        payload = {}

    init_data = str((payload or {}).get("initData") or "")
    user = _validate_webapp_init_data(init_data)
    if not user:
        return _json_error("Открой это окно через кнопку в боте и попробуй ещё раз.", 403)
    uid = int(user.get("id") or 0)
    if not uid:
        return _json_error("Не удалось определить профиль.", 400)
    if asyncpg is None:
        return _json_error("Сервис временно недоступен.", 503)

    try:
        pool = await _pg_get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT coc_tag, coc_name FROM coc_links WHERE telegram_user_id=$1", uid)
            if not row:
                _tg_links_cache.pop(uid, None)
                return web.json_response({"ok": True, "linked": False})
            await conn.execute("DELETE FROM coc_links WHERE telegram_user_id=$1", uid)
                       
        try:
            _tg_links_cache.pop(uid, None)
        except Exception:
            pass
        if row:
            try:
                _links_cache.pop(_norm_tag(row["coc_tag"]), None)
            except Exception:
                pass

                          
        try:
            if _BOT_INSTANCE and isinstance(CHAT_ID, int) and CHAT_ID != 0:
                mention = _mention_html(uid, str(user.get("first_name") or "игрок"))
                coc = _safe(str(row["coc_name"] or "Игрок"))
                tag = _safe(str(row["coc_tag"] or ""))
                await _BOT_INSTANCE.send_message(
                    CHAT_ID,
                    f"ℹ️ {mention} убрал привязку аккаунта: <b>{coc}</b> <code>{tag}</code>",
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                    message_thread_id=(CHAT_MAIN_THREAD_ID if int(CHAT_MAIN_THREAD_ID or 0) > 0 else None),
                )
        except Exception:
            pass

        return web.json_response({"ok": True, "linked": True})
    except Exception as exc:
        logger.error("Unlink failed: %s", exc)
        return _json_error("Не удалось удалить привязку. Попробуй ещё раз.", 502)


async def start_render_server() -> web.AppRunner:
    """
    Render web services expect the process to bind to $PORT.
    We serve both:
      - health check
      - Telegram Mini App (static)
      - API endpoints for verification
    """
    app = web.Application(client_max_size=2 * 1024 * 1024)
    app.router.add_get("/", http_health)
    app.router.add_get("/health", http_health)
    app.router.add_get("/ready", http_ready)
    app.router.add_get("/webapp", http_webapp_index)
    app.router.add_get("/webapp/", http_webapp_index)
    if os.path.isdir(WEBAPP_DIR):
        app.router.add_static("/webapp/", WEBAPP_DIR, show_index=False)
    app.router.add_post("/api/lookup", http_api_lookup)
    app.router.add_post("/api/verify", http_api_verify)
    app.router.add_post("/api/me", http_api_me)
    app.router.add_post("/api/unlink", http_api_unlink)

    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    port_s = os.environ.get("PORT", "10000")
    try:
        port = int(port_s)
    except ValueError:
        port = 10000
    site = web.TCPSite(runner, host="0.0.0.0", port=port)
    await site.start()
    return runner


router_dp = Dispatcher()


async def _ensure_registered_for_message(message: Message) -> bool:
    if _is_owner(message):
        return True
    try:
        uid = int(message.from_user.id) if message.from_user else 0
    except Exception:
        uid = 0
    if uid <= 0:
                                                                                            
        await _answer_in_thread(
            message,
            "⚠️ <b>Не вижу, кто отправил команду</b>\n\n"
            "Скорее всего, сообщение отправлено <b>анонимно</b> (от имени канала/админа).\n"
            "Отправь команду от своего аккаунта — и я сразу пришлю кнопку регистрации.",
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        return False
    if uid and await is_user_registered(uid):
        return True
    await _answer_in_thread(
        message,
        registration_prompt_text(message.from_user),
        parse_mode="HTML",
        reply_markup=registration_keyboard_for(getattr(message.chat, "type", "supergroup")),
        disable_web_page_preview=True,
    )
    return False


async def _ensure_registered_for_query(query: CallbackQuery) -> bool:
    try:
        uid = int(query.from_user.id) if query.from_user else 0
    except Exception:
        uid = 0
    if uid and uid == int(OWNER_USER_ID):
        return True
    if uid and await is_user_registered(uid):
        return True
    try:
        await query.answer()
    except Exception:
        pass
    await _edit_or_send(
        query.message,
        registration_prompt_text(query.from_user),
        registration_keyboard_for(getattr(query.message.chat, "type", "supergroup")),
    )
    return False


@router_dp.callback_query(F.data == "noop")
async def cb_noop(query: CallbackQuery) -> None:
    await query.answer()


@router_dp.callback_query(F.data == "menu:home")
async def cb_home(query: CallbackQuery) -> None:
    await query.answer()
    if not await _ensure_registered_for_query(query):
        return
    await _edit_or_send(
        query.message,
        build_home_text(),
        menu_keyboard_for(getattr(query.from_user, "id", None), 1, chat_type=getattr(query.message.chat, "type", "supergroup")),
    )


@router_dp.callback_query(F.data == "menu:more")
async def cb_more(query: CallbackQuery) -> None:
    await query.answer()
    if not await _ensure_registered_for_query(query):
        return
    await _edit_or_send(
        query.message,
        build_home_text(),
        menu_keyboard_for(getattr(query.from_user, "id", None), 2, chat_type=getattr(query.message.chat, "type", "supergroup")),
    )


@router_dp.callback_query(F.data == "menu:back")
async def cb_back(query: CallbackQuery) -> None:
    await query.answer()
    if not await _ensure_registered_for_query(query):
        return
    await _edit_or_send(
        query.message,
        build_home_text(),
        menu_keyboard_for(getattr(query.from_user, "id", None), 1, chat_type=getattr(query.message.chat, "type", "supergroup")),
    )


@router_dp.callback_query(F.data == "menu:webapp")
async def cb_webapp_info(query: CallbackQuery) -> None:
    await query.answer()
    text = (
        "✅ <b>Регистрация</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "Ошибка миним приложения обратитесь к <b>aboo</b>.\n\n"
        "Но сначало подождите минут 5-10 возможно сревер Clash не отвечает на запросы.\n\n"
    )
    await _edit_or_send(query.message, text, main_menu_keyboard())


@router_dp.callback_query(F.data == "menu:clan")
async def cb_clan(query: CallbackQuery) -> None:
    await query.answer()
    if not await _ensure_registered_for_query(query):
        return
    data = await _api(get_clan_info, CLAN_TAG)
    err = check_api_error(data, context="clan info (menu)")
    if err:
        await _edit_or_send(query.message, err, back_to_menu_keyboard())
        return

    text = build_clan_text(data)
    await _edit_or_send(query.message, text, main_menu_keyboard())


@router_dp.callback_query(F.data.startswith("menu:members:"))
async def cb_members(query: CallbackQuery) -> None:
    await query.answer()
    if not await _ensure_registered_for_query(query):
        return
    try:
        page = int(str(query.data).split(":")[-1])
    except Exception:
        page = 1

    data = await _api(get_clan_members, CLAN_TAG)
    err = check_api_error(data, context="clan members (menu)")
    if err:
        await _edit_or_send(query.message, err, back_to_menu_keyboard())
        return

    members: list[dict] = data.get("items", [])
    text, total_pages, chunk = build_members_text(members, page=page, per_page=10)
    await _edit_or_send(query.message, text, members_pager_keyboard(page, total_pages, chunk))


@router_dp.callback_query(F.data == "menu:war")
async def cb_war(query: CallbackQuery) -> None:
    await query.answer()
    if not await _ensure_registered_for_query(query):
        return
    data = await _api(get_current_war, CLAN_TAG)
    err = check_api_error(data, context="current war (menu)")
    if err:
        await _edit_or_send(query.message, err, back_to_menu_keyboard())
        return

    text = build_war_text(data)
    await _edit_or_send(query.message, text, main_menu_keyboard())


@router_dp.callback_query(F.data == "menu:top")
async def cb_top(query: CallbackQuery) -> None:
    await query.answer()
    if not await _ensure_registered_for_query(query):
        return
    data = await _api(get_clan_members, CLAN_TAG)
    err = check_api_error(data, context="top members (menu)")
    if err:
        await _edit_or_send(query.message, err, back_to_menu_keyboard())
        return

    members: list[dict] = data.get("items", [])
    if not members:
        await _edit_or_send(
            query.message,
            "🏆 <b>Топ по трофеям</b>\n━━━━━━━━━━━━━━━━━━━━\n\n<i>Нет данных.</i>",
            main_menu_keyboard(),
        )
        return

    members.sort(key=lambda m: m.get("trophies", 0), reverse=True)
    top10 = members[:10]
    medal_map = {1: "🥇", 2: "🥈", 3: "🥉"}

    lines: list[str] = []
    for idx, m in enumerate(top10, start=1):
        medal = medal_map.get(idx, f"<b>{idx}.</b>")
        name = _safe(m.get("name", "—"))
        tag = _safe(m.get("tag", ""))
        th = m.get("townHallLevel", "?")
        trophies = format_number(m.get("trophies"))
        trophy_league = _safe((m.get("league") or {}).get("name", "—"))
        ranked_league = _safe((m.get("leagueTier") or {}).get("name", "—"))
        lines.append(
            f"{medal} <b>{name}</b> <code>{tag}</code>\n"
            f"    🏰 TH{th} • 🏆 <b>{trophies}</b> • ⚡ {ranked_league} • 🏅 {trophy_league}"
        )

    text = (
        "🏆 <b>Топ 10 по трофеям</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        + "\n\n".join(lines)
    )
    await _edit_or_send(query.message, text, main_menu_keyboard())


@router_dp.callback_query(F.data == "menu:donations")
async def cb_donations(query: CallbackQuery) -> None:
    await query.answer()
    if not await _ensure_registered_for_query(query):
        return
    data = await _api(get_clan_members, CLAN_TAG)
    err = check_api_error(data, context="donations (menu)")
    if err:
        await _edit_or_send(query.message, err, back_to_menu_keyboard())
        return

    members: list[dict] = data.get("items", [])
    if not members:
        await _edit_or_send(
            query.message,
            "🎁 <b>Донаты</b>\n━━━━━━━━━━━━━━━━━━━━\n\n<i>Нет данных.</i>",
            main_menu_keyboard(),
        )
        return

    members.sort(key=lambda m: m.get("donations", 0), reverse=True)
    top10 = members[:10]
    medal_map = {1: "🥇", 2: "🥈", 3: "🥉"}

    lines: list[str] = []
    for idx, m in enumerate(top10, start=1):
        medal = medal_map.get(idx, f"<b>{idx}.</b>")
        name = _safe(m.get("name", "—"))
        tag = _safe(m.get("tag", ""))
        donated = format_number(m.get("donations"))
        received = format_number(m.get("donationsReceived"))
        role_emoji = get_role_emoji(m.get("role", "member"))
        lines.append(
            f"{medal} {role_emoji} <b>{name}</b> <code>{tag}</code>\n"
            f"    🎁 Отдал: <b>{donated}</b> • 📥 Получил: {received}"
        )

    text = (
        "🎁 <b>Топ донатеров (сезон)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        + "\n\n".join(lines)
    )
    await _edit_or_send(query.message, text, main_menu_keyboard())


@router_dp.callback_query(F.data.startswith("menu:member:"))
async def cb_member_profile(query: CallbackQuery) -> None:
    await query.answer()
    if not await _ensure_registered_for_query(query):
        return
    parts = str(query.data).split(":")
                                      
    page = 1
    tag = ""
    if len(parts) >= 4:
        try:
            page = int(parts[2])
        except Exception:
            page = 1
        tag = "#" + parts[3].strip().lstrip("#")

    if not validate_tag(tag):
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="⬅️ Участники", callback_data=f"menu:members:{page}"),
                    InlineKeyboardButton(text="⬅️ Меню", callback_data="menu:home"),
                ]
            ]
        )
        await _edit_or_send(query.message, "❌ <b>Не удалось открыть игрока</b> — неверный тег.", kb)
        return

    data = await _api(get_player_info, tag)
    err = check_api_error(data, context=f"member profile {tag}")
    if err:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="⬅️ Участники", callback_data=f"menu:members:{page}"),
                    InlineKeyboardButton(text="⬅️ Меню", callback_data="menu:home"),
                ]
            ]
        )
        await _edit_or_send(query.message, err, kb)
        return

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⬅️ Участники", callback_data=f"menu:members:{page}"),
                InlineKeyboardButton(text="⬅️ Меню", callback_data="menu:home"),
            ]
        ]
    )
    await _edit_or_send(query.message, build_player_text(data), kb)


@router_dp.callback_query(F.data == "menu:find")
async def cb_find(query: CallbackQuery) -> None:
    await query.answer()
    if not await _ensure_registered_for_query(query):
        return
    text = (
        "🔎 <b>Поиск игроков</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "Напиши команду:\n"
        "<code>/find #тег</code> — глобальный поиск\n"
        "<code>/find часть_ника</code> — поиск по клану\n\n"
        "Пример:\n"
        "<code>/find #QV8CUPJ92</code>"
    )
    await _edit_or_send(query.message, text, main_menu_keyboard(2))


@router_dp.callback_query(F.data == "menu:link")
async def cb_link(query: CallbackQuery) -> None:
    await query.answer()
    if not await _ensure_registered_for_query(query):
        return
    url = clan_profile_url(CLAN_TAG)
    text = (
        "🔗 <b>Ссылка на клан</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"Тег: <code>{_safe(CLAN_TAG)}</code>\n"
        f"{url}"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔗 Открыть клан", url=url)],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="menu:more")],
        ]
    )
    await _edit_or_send(query.message, text, kb)


@router_dp.callback_query(F.data == "menu:leaders")
async def cb_leaders(query: CallbackQuery) -> None:
    await query.answer()
    if not await _ensure_registered_for_query(query):
        return
    data = await _api(get_clan_members, CLAN_TAG)
    err = check_api_error(data, context="leaders (menu)")
    if err:
        await _edit_or_send(query.message, err, main_menu_keyboard())
        return
    members: list[dict] = data.get("items", [])
    await _edit_or_send(query.message, build_leaders_text(members), main_menu_keyboard())


@router_dp.callback_query(F.data == "menu:pstats")
async def cb_player_stats_menu(query: CallbackQuery) -> None:
    await query.answer()
    if not await _ensure_registered_for_query(query):
        return
    data = await _api(get_clan_members, CLAN_TAG)
    err = check_api_error(data, context="player stats list")
    if err:
        await _edit_or_send(query.message, err, main_menu_keyboard())
        return
    members: list[dict] = (data or {}).get("items", []) if isinstance(data, dict) else []
    text, kb = player_stats_select_text_and_kb(members if isinstance(members, list) else [])
    await _edit_or_send(query.message, text, kb)


@router_dp.callback_query(F.data.startswith("pstats:pick:"))
async def cb_player_stats_pick(query: CallbackQuery) -> None:
    await query.answer()
    if not await _ensure_registered_for_query(query):
        return
    raw = str(query.data or "")
    parts = raw.split(":")
    if len(parts) < 3:
        return
    tag_compact = parts[2].strip().upper()
    player_tag = "#" + tag_compact.lstrip("#")

    status = await query.message.answer("⏳ <b>Готовлю отчёт</b>\n\n|⬛⬛⬛⬛⬛⬛⬛⬛⬛⬛⬛⬛⬛⬛|\n<i>Старт…</i>", parse_mode="HTML")
    try:
        msg_id = await _build_and_send_player_report(
            query.bot,
            chat_id=query.message.chat.id,
            player_tag=player_tag,
            reply_to_message=status,
            progress_message=status,
        )
        if msg_id:
            await status.delete()
    except Exception as exc:
        logger.warning("Build player stats failed: %s", exc)
        await status.edit_text(
            "❌ <b>Не удалось собрать отчёт</b>\n\nПопробуй ещё раз чуть позже.",
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(),
        )


@router_dp.callback_query(F.data.startswith("pstats:refresh:"))
async def cb_player_stats_refresh(query: CallbackQuery) -> None:
    await query.answer()
    if not await _ensure_registered_for_query(query):
        return
    raw = str(query.data or "")
    parts = raw.split(":")
    if len(parts) < 3:
        return
    tag_compact = parts[2].strip().upper()
    player_tag = "#" + tag_compact.lstrip("#")

    status: Message | None = None
    try:
        status = await query.message.answer(
            "⏳ <b>Обновляю отчёт</b>\n\n|⬛⬛⬛⬛⬛⬛⬛⬛⬛⬛⬛⬛⬛⬛|\n<i>Старт…</i>",
            parse_mode="HTML",
        )
        await _build_and_send_player_report(
            query.bot,
            chat_id=query.message.chat.id,
            player_tag=player_tag,
            edit_message_id=query.message.message_id,
            progress_message=status,
        )
        try:
            await status.delete()
        except Exception:
            pass
    except Exception as exc:
        logger.warning("Refresh player stats failed: %s", exc)
        if status:
            await status.edit_text(
                "❌ <b>Не удалось обновить отчёт</b>\n\nПопробуй ещё раз чуть позже.",
                parse_mode="HTML",
                reply_markup=main_menu_keyboard(),
            )


@router_dp.callback_query(F.data == "menu:notify")
async def cb_notify(query: CallbackQuery) -> None:
    await query.answer()
    if not (query.from_user and int(query.from_user.id) == int(OWNER_USER_ID)):
        await _edit_or_send(
            query.message,
            "⛔ <b>Нет доступа</b>\n\nЭта кнопка доступна только администратору.",
            menu_keyboard_for(getattr(query.from_user, "id", None), 1),
        )
        return
    if not await _ensure_registered_for_query(query):
        return

    source_chat = query.message.chat
    target_chat_id = int(CHAT_ID) if isinstance(CHAT_ID, int) and CHAT_ID != 0 else source_chat.id

    if target_chat_id in _notify_tasks and not _notify_tasks[target_chat_id].done():
        _notify_tasks[target_chat_id].cancel()
        _notify_tasks.pop(target_chat_id, None)
        text = (
            "🔕 <b>Уведомления выключены</b>\n\n"
            "Оповещения остановлены."
        )
        await _edit_or_send(query.message, text, menu_keyboard_for(getattr(query.from_user, "id", None), 1))
        return

    bot = query.bot
    task = asyncio.create_task(_broadcast_milestones_loop(bot, target_chat_id))
    _notify_tasks[target_chat_id] = task

    if getattr(source_chat, "type", "") not in {"group", "supergroup"} and target_chat_id == source_chat.id:
        text = (
            "🔔 <b>Уведомления</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "Эта функция работает <b>в группе/супергруппе клана</b>.\n"
            "Либо укажи ID группы в <code>CHAT_ID</code> в clash.py, либо нажми кнопку в группе."
        )
        await _edit_or_send(query.message, text, main_menu_keyboard())
                                            
        _notify_tasks[target_chat_id].cancel()
        _notify_tasks.pop(target_chat_id, None)
        return

                                                                                               
    try:
        test_tid = None
        try:
            if int(target_chat_id) == int(CHAT_ID) and int(CHAT_MAIN_THREAD_ID or 0) > 0:
                test_tid = int(CHAT_MAIN_THREAD_ID)
        except Exception:
            test_tid = None
        test_msg = await bot.send_message(
            target_chat_id,
            "🔔 Уведомления включены",
            parse_mode="HTML",
            disable_web_page_preview=True,
            disable_notification=True,
            message_thread_id=test_tid,
        )
        try:
            await bot.delete_message(target_chat_id, test_msg.message_id)
        except Exception:
            pass
    except (TelegramForbiddenError, TelegramBadRequest) as exc:
        logger.warning("Cannot post broadcast to chat %s: %s", target_chat_id, exc)
        _notify_tasks[target_chat_id].cancel()
        _notify_tasks.pop(target_chat_id, None)
        await _edit_or_send(
            query.message,
            "⚠️ <b>Не получилось включить уведомления</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "Похоже, я не могу писать в выбранный чат.\n\n"
            "Проверь:\n"
            "• бот добавлен в группу\n"
            "• у бота есть право отправлять сообщения",
            main_menu_keyboard(),
        )
        return

    text = (
        "🔔 <b>Уведомления включены</b>\n\n"
        "Я напишу <b>4 уведомления</b> за КВ/ЛВК:\n"
        "• старт\n"
        "• середина\n"
        "• последний час\n"
        "• итог\n\n"
        "<i>Нажми кнопку ещё раз, чтобы выключить.</i>"
    )
    await _edit_or_send(query.message, text, main_menu_keyboard())


@router_dp.callback_query(F.data == "menu:warlog")
async def cb_warlog(query: CallbackQuery) -> None:
    await query.answer()
    if not await _ensure_registered_for_query(query):
        return

    info = await _api(get_clan_info, CLAN_TAG)
    info_err = check_api_error(info, context="warlog clan info (menu)")
    if info_err:
        await _edit_or_send(query.message, info_err, main_menu_keyboard())
        return
    if not bool((info or {}).get("isWarLogPublic", False)):
        text = (
            "📜 <b>Журнал войн</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "Журнал войн у клана <b>закрыт</b> (Private).\n"
            "<i>Откройте War Log в настройках клана, чтобы бот мог показать историю.</i>"
        )
        await _edit_or_send(query.message, text, main_menu_keyboard())
        return

    data = await _api(get_warlog)
    err = check_api_error(data, context="warlog (menu)")
    if err:
        await _edit_or_send(query.message, err, main_menu_keyboard())
        return

    await _edit_or_send(query.message, build_warlog_text(data), main_menu_keyboard())


@router_dp.callback_query(F.data == "menu:capital")
async def cb_capital(query: CallbackQuery) -> None:
    await query.answer()
    if not await _ensure_registered_for_query(query):
        return
    data = await _api(get_capital_raid_seasons, 1)
    err = check_api_error(data, context="capital raids (menu)")
    if err:
        await _edit_or_send(query.message, err, main_menu_keyboard())
        return
    await _edit_or_send(query.message, build_capital_text(data), main_menu_keyboard())


@router_dp.callback_query(F.data == "menu:cwl")
async def cb_cwl(query: CallbackQuery) -> None:
    await query.answer()
    if not await _ensure_registered_for_query(query):
        return
    global _CLAN_WARLEAGUE_CACHED
    data = await _api(get_cwl_group)
    if isinstance(data, dict) and data.get("_error") == "not_found":
        text = (
            "🏅 <b>Лига войн клана (ЛВК)</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "ЛВК сейчас <b>ещё не началась</b> или клан <b>не участвует</b>.\n"
            "<i>Когда начнётся — здесь появятся раунды и войны.</i>"
        )
        await _edit_or_send(query.message, text, main_menu_keyboard())
        return

    err = check_api_error(data, context="cwl league group (menu)")
    if err:
        await _edit_or_send(query.message, err, back_to_menu_keyboard())
        return

    state = str(data.get("state", "unknown"))
    if state == "notInWar":
        text = (
            "🏅 <b>Лига войн клана (ЛВК)</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "ЛВК сейчас <b>ещё не началась</b> или клан <b>не участвует</b>."
        )
        await _edit_or_send(query.message, text, main_menu_keyboard())
        return

    league = data.get("league") or data.get("clanWarLeague") or {}
    season = _safe(data.get("season", "—"))
    league_name_raw = ""
    if isinstance(league, dict):
        league_name_raw = str(league.get("name") or "").strip()
    if not league_name_raw:
        league_name_raw = str(data.get("leagueName") or "").strip()
    if not league_name_raw:
        league_name_raw = str((_CLAN_WARLEAGUE_CACHED or "")).strip()
    if not league_name_raw:
        clan_info = await _api(get_clan_info, CLAN_TAG)
        info_err = check_api_error(clan_info, context="cwl clan info for warLeague")
        if not info_err:
            wl = _extract_clan_war_league_name(clan_info)
            if wl:
                _CLAN_WARLEAGUE_CACHED = wl
                league_name_raw = wl
    league_name = _safe(league_name_raw or "—")
    clans = data.get("clans", []) or []
    rounds = data.get("rounds", []) or []

    clan_lines: list[str] = []
    for c in clans:
        if not isinstance(c, dict):
            continue
        cname = _safe(c.get("name", "—"))
        ctag = _safe(c.get("tag", ""))
        lvl = c.get("clanLevel", "—")
        mark = "⭐ " if _norm_tag(ctag) == _norm_tag(CLAN_TAG) else ""
        clan_lines.append(f"• {mark}<b>{cname}</b> <code>{ctag}</code> (ур. {lvl})")

    our_tag = _norm_tag(CLAN_TAG)

    round_lines: list[str] = []
    for i, r in enumerate(rounds, start=1):
        war_tag, war = find_our_war_in_round(r, our_tag)
        if not war_tag or not isinstance(war, dict):
            round_lines.append(f"• Раунд {i}: <i>нет данных</i>")
            continue

        w_state = str(war.get("state", "—"))
        w_state_ru = _normalize_state_label(w_state)
        w_clan = war.get("clan", {}) or {}
        w_opp = war.get("opponent", {}) or {}

                                                                                                  
        ctag = _norm_tag(w_clan.get("tag"))
        our_side = w_clan if ctag == our_tag else w_opp
        opp_side = w_opp if ctag == our_tag else w_clan

        opp_name = _safe(opp_side.get("name", "Соперник"))
        our_stars = int(our_side.get("stars", 0) or 0)
        opp_stars = int(opp_side.get("stars", 0) or 0)
        our_att = int(our_side.get("attacks", 0) or 0)
        team_size = war.get("teamSize", "—")
        total_att = int(team_size) * 1 if str(team_size).isdigit() else None
        left = (total_att - our_att) if isinstance(total_att, int) else None

        state_icon = {"Подготовка": "🟡", "Война": "🟢", "Война завершена": "⚪"}.get(
            w_state_ru, "🔹"
        )
        left_str = f"{left}" if left is not None else "—"
        total_str = f"{total_att}" if isinstance(total_att, int) else "—"
        round_lines.append(
            f"{state_icon} <b>Раунд {i}</b> • <b>{w_state_ru}</b> • vs <b>{opp_name}</b>\n"
            f"   ⭐ <b>{our_stars}</b>:<b>{opp_stars}</b> • ⚔️ <b>{our_att}/{total_str}</b> (осталось {left_str}) • <code>{_safe(war_tag)}</code>"
        )

    group_block = "\n".join(clan_lines) if clan_lines else "<i>Нет данных.</i>"
    rounds_block = "\n\n".join(round_lines) if round_lines else "<i>Нет данных.</i>"

    text = (
        "🏅 <b>Лига войн клана (ЛВК)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"Сезон: <b>{season}</b>\n"
        f"Лига: <b>{league_name}</b>\n"
        f"Статус: <b>{_safe(_normalize_state_label(state))}</b>\n"
        "Формат: <b>1 атака</b> на участника в день войны\n\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "<b>Группа (8 кланов):</b>\n"
        f"{group_block}\n\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "<b>Наши раунды</b> (кнопки снизу):\n\n"
        f"{rounds_block}"
    )
    await _edit_or_send(query.message, text, cwl_rounds_keyboard(len(rounds)))


@router_dp.callback_query(F.data.startswith("cwl:round:"))
async def cb_cwl_round(query: CallbackQuery) -> None:
    await query.answer()
    if not await _ensure_registered_for_query(query):
        return
    try:
        round_num = int(str(query.data).split(":")[-1])
    except Exception:
        round_num = 1

    group = await _api(get_cwl_group)
    if isinstance(group, dict) and group.get("_error") == "not_found":
        text = (
            "🏅 <b>Лига войн клана (ЛВК)</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "ЛВК сейчас <b>ещё не началась</b> или клан <b>не участвует</b>."
        )
        await _edit_or_send(query.message, text, main_menu_keyboard())
        return

    err = check_api_error(group, context="cwl league group (round)")
    if err:
        await _edit_or_send(query.message, err, back_to_menu_keyboard())
        return

    rounds = group.get("rounds", []) or []
    if not (1 <= round_num <= len(rounds)):
        await _edit_or_send(
            query.message,
            "🏅 <b>ЛВК</b>\n━━━━━━━━━━━━━━━━━━━━\n\n<i>Раунд не найден.</i>",
            cwl_rounds_keyboard(len(rounds)),
        )
        return

    our_tag = _norm_tag(CLAN_TAG)
    war_tag, war = find_our_war_in_round(rounds[round_num - 1], our_tag)
    if not war_tag or not isinstance(war, dict):
        await _edit_or_send(
            query.message,
            f"🏅 <b>ЛВК — Раунд {round_num}</b>\n━━━━━━━━━━━━━━━━━━━━\n\n<i>Нет данных по войне этого раунда.</i>",
            cwl_rounds_keyboard(len(rounds)),
        )
        return

                                         
    text = (
        f"🏅 <b>ЛВК — Раунд {round_num}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"Тег войны: <code>{_safe(war_tag)}</code>\n"
        "Формат: <b>1 атака</b> на участника\n\n"
        + build_war_text(war, mode="cwl", include_title=False)
    )
    await _edit_or_send(query.message, text, cwl_rounds_keyboard(len(rounds)))


@router_dp.message(Command("start", ignore_mention=True))
async def handle_start(message: Message) -> None:
    """Главное меню бота."""
    logger.info("User %s triggered /start in chat %s", getattr(message.from_user, "id", "—"), message.chat.id)
    await _clear_legacy_reply_keyboard(message)
    try:
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) > 1 and parts[1].strip().lower() == "reg":
            await handle_reg(message)
            return
    except Exception:
        pass
    if not await _ensure_registered_for_message(message):
        return
    await _answer_in_thread(
        message,
        build_home_text(),
        parse_mode="HTML",
        reply_markup=menu_keyboard_for(getattr(message.from_user, "id", None), 1, chat_type=getattr(message.chat, "type", "supergroup")),
    )
    logger.info("User %s triggered /start", getattr(message.from_user, "id", "—"))


@router_dp.message(Command("reg", ignore_mention=True))
async def handle_reg(message: Message) -> None:
    """Показать кнопку регистрации (Mini App)."""
    logger.info("User %s triggered /reg in chat %s", getattr(message.from_user, "id", "—"), message.chat.id)
    await _clear_legacy_reply_keyboard(message)
    try:
        uid = int(message.from_user.id) if message.from_user else 0
    except Exception:
        uid = 0
    if uid and await is_user_registered(uid):
        link = await get_user_link(uid)
        tag = _safe((link or {}).get("coc_tag") or "")
        name = _safe((link or {}).get("coc_name") or "Игрок")
        text = (
            "✅ <b>Регистрация</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            f"У тебя уже есть привязка: <b>{name}</b> <code>{tag}</code>\n\n"
            "Если нужно — можешь открыть мини‑приложение и изменить привязку."
        )
        await _answer_in_thread(
            message,
            text,
            parse_mode="HTML",
            reply_markup=registration_keyboard_for(getattr(message.chat, "type", "supergroup")),
        )
        return
    await _answer_in_thread(
        message,
        registration_prompt_text(message.from_user),
        parse_mode="HTML",
        reply_markup=registration_keyboard_for(getattr(message.chat, "type", "supergroup")),
        disable_web_page_preview=True,
    )


@router_dp.message(Command("json", ignore_mention=True))
async def handle_json(message: Message) -> None:
    """Отправить владельцу JSON со всеми регистрациями."""
    if not _is_owner(message):
        return
    if asyncpg is None:
        await message.answer("⚠️ asyncpg не установлен.", parse_mode="HTML")
        return
    try:
        await _pg_ensure_schema()
        pool = await _pg_get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT telegram_user_id, coc_tag, coc_name, tg_username, tg_first_name, verified_at, updated_at FROM coc_links ORDER BY updated_at DESC"
            )
        data = []
        for r in rows:
            data.append(
                {
                    "telegram_user_id": int(r["telegram_user_id"]),
                    "coc_tag": str(r["coc_tag"]),
                    "coc_name": str(r["coc_name"]),
                    "tg_username": str(r["tg_username"]),
                    "tg_first_name": str(r["tg_first_name"]),
                    "verified_at": str(r["verified_at"]),
                    "updated_at": str(r["updated_at"]),
                }
            )
        payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        file = BufferedInputFile(payload, filename="registrations.json")
        target = int(OWNER_USER_ID)
        try:
            await message.bot.send_document(target, file, caption="Регистрации (JSON)")
        except Exception:
            await message.answer_document(file, caption="Регистрации (JSON)")
    except Exception as exc:
        await message.answer(f"⚠️ Не удалось собрать JSON: {_safe(exc)}", parse_mode="HTML")


@router_dp.message(Command("reset", ignore_mention=True))
async def handle_reset(message: Message) -> None:
    """Owner-only, graceful full process restart for Render."""
    if not _is_owner(message):
        await message.answer(
            "⛔ <b>Нет доступа</b>\n\nЭта команда доступна только владельцу бота.",
            parse_mode="HTML",
        )
        return

    await message.answer(
        "♻️ <b>Запускаю полный безопасный перезапуск.</b>\n\n"
        "Бот закроет polling, веб-сервер, фоновые задачи и соединение с БД, "
        "после чего Render автоматически поднимет чистый процесс. "
        "Привязки и настройки в базе не затрагиваются.",
        parse_mode="HTML",
    )
    asyncio.create_task(_request_safe_restart())


@router_dp.message(Command("diagnostic", ignore_mention=True))
async def handle_diagnostic(message: Message) -> None:
    if not _is_owner(message):
        return
    started = time.perf_counter()
    db_ok = False
    db_time = 0.0
    db_error = ""
    try:
        db_started = time.perf_counter()
        pool = await _pg_get_pool()
        async with pool.acquire() as conn:
            await conn.fetchval("SELECT 1")
        db_ok = True
        db_time = time.perf_counter() - db_started
    except Exception as exc:
        db_error = str(exc)[:120]

    coc_ok = False
    coc_time = 0.0
    coc_error = ""
    try:
        coc_started = time.perf_counter()
        clan = await _api(get_clan_info, CLAN_TAG)
        coc_time = time.perf_counter() - coc_started
        coc_ok = isinstance(clan, dict) and not clan.get("_error")
        if not coc_ok:
            coc_error = str((clan or {}).get("_error") or "no data")
    except Exception as exc:
        coc_error = str(exc)[:120]

    uptime = int(time.monotonic() - PROCESS_STARTED_AT)
    tasks = sum(1 for task in _notify_tasks.values() if not task.done())
    text = (
        "🩺 <b>Диагностика бота</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"{'✅' if _bot_connected else '❌'} Telegram: {'подключён' if _bot_connected else 'нет соединения'}\n"
        f"{'✅' if _clash_token else '❌'} Clash token: {'получен' if _clash_token else 'отсутствует'}\n"
        f"{'✅' if coc_ok else '❌'} Clash API: {'доступен' if coc_ok else _safe(coc_error or 'недоступен')}"
        f"{' • ' + f'{coc_time:.2f} сек' if coc_time else ''}\n"
        f"{'✅' if db_ok else '❌'} Supabase: {'подключена' if db_ok else _safe(db_error or 'недоступна')}"
        f"{' • ' + f'{db_time:.2f} сек' if db_ok else ''}\n"
        f"{'✅' if _startup_ready else '⚠️'} Готовность: {'ready' if _startup_ready else _safe(_startup_error)}\n"
        f"✅ HTTP: <code>/health</code> жив • <code>/ready</code> проверяет зависимости\n"
        f"✅ Уведомления: активных задач <b>{tasks}</b>\n"
        f"⏱ Аптайм: <b>{uptime // 3600}ч {(uptime % 3600) // 60}м</b>\n"
        f"⏱ Диагностика: <b>{time.perf_counter() - started:.2f} сек</b>"
    )
    logger.info("[DIAGNOSTIC] owner_id=%s db_ok=%s coc_ok=%s duration=%.3fs", message.from_user.id if message.from_user else 0, db_ok, coc_ok, time.perf_counter() - started)
    await message.answer(text, parse_mode="HTML", disable_web_page_preview=True)


async def _request_safe_restart() -> None:
    """Let the active update finish, then enter main()'s graceful cleanup path."""
    global _restart_requested
    await asyncio.sleep(1)
    _restart_requested = True
    logger.warning("Full restart requested by owner; stopping polling gracefully.")
    SHUTDOWN_EVENT.set()
    try:
        await router_dp.stop_polling()
    except RuntimeError:
                                                                                 
        pass
    except Exception as exc:
        logger.warning("Could not stop polling cleanly during restart: %s", exc)


@router_dp.message(Command("chatid", ignore_mention=True))
async def handle_chatid(message: Message) -> None:
    """Показать ID текущего чата (для настройки CHAT_ID)."""
    if not _is_owner(message):
        return
    chat = message.chat
    text = (
        "🆔 <b>ID чата</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"Тип: <b>{_safe(getattr(chat, 'type', '—'))}</b>\n"
        f"ID: <code>{chat.id}</code>"
    )
    await _answer_in_thread(message, text, parse_mode="HTML", reply_markup=main_menu_keyboard())


@router_dp.message(Command("threadid", ignore_mention=True))
async def handle_threadid(message: Message) -> None:
    """Показать ID темы (topic) в группах с Topics, чтобы настроить CHAT_*_THREAD_ID."""
    if not _is_owner(message):
        return
    tid = _thread_id_from_message(message)
    chat = message.chat
    if tid is None:
        text = (
            "🧵 <b>ID темы</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "Сейчас это <b>не тема</b> (Topics выключены или ты в «General» без thread id).\n\n"
            f"Чат: <code>{chat.id}</code>"
        )
    else:
        text = (
            "🧵 <b>ID темы</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            f"Чат: <code>{chat.id}</code>\n"
            f"Тема (message_thread_id): <code>{tid}</code>\n\n"
            "Подставь это число в <code>CHAT_MAIN_THREAD_ID</code> или <code>CHAT_ADMIN_THREAD_ID</code> в <code>clash.py</code>."
        )
    await _answer_in_thread(message, text, parse_mode="HTML", reply_markup=main_menu_keyboard())


@router_dp.message(Command("find", ignore_mention=True))
async def handle_find(message: Message) -> None:
    """Глобальный поиск по тегу или поиск по участникам клана по нику."""
    if not await _ensure_registered_for_message(message):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await _answer_in_thread(
            message,
            "🔎 <b>Поиск</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "Напиши:\n"
            "<code>/find #тег</code> — глобально\n"
            "<code>/find часть_ника</code> — по клану\n\n"
            "Пример:\n"
            "<code>/find #QV8CUPJ92</code>",
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(2),
        )
        return

    query = parts[1].strip()
    first_arg = query.split()[0]
    if validate_tag(first_arg):
        data = await _api(get_player_info, first_arg)
        err = check_api_error(data, context=f"global player find {first_arg}")
        if err:
            await _answer_in_thread(message, err, parse_mode="HTML", reply_markup=main_menu_keyboard(2))
            return

        tag_no_hash = _norm_tag((data or {}).get("tag")).lstrip("#")
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="👤 Открыть профиль", callback_data=f"menu:member:1:{tag_no_hash}")],
                [InlineKeyboardButton(text="⬅️ Меню", callback_data="menu:home")],
            ]
        )
        await _answer_in_thread(
            message,
            "🔎 <b>Глобальный поиск</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            + build_player_text(data),
            parse_mode="HTML",
            reply_markup=kb,
        )
        return

    data = await _api(get_clan_members, CLAN_TAG)
    err = check_api_error(data, context="find members")
    if err:
        await _answer_in_thread(message, err, parse_mode="HTML", reply_markup=main_menu_keyboard(2))
        return

    members: list[dict] = data.get("items", [])
    matches = search_members(members, query)[:20]
    if not matches:
        await _answer_in_thread(
            message,
            "🔎 <b>Поиск</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            f"Ничего не найдено по запросу: <code>{_safe(query)}</code>",
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(2),
        )
        return

    lines: list[str] = []
    buttons: list[InlineKeyboardButton] = []
    for idx, m in enumerate(matches, start=1):
        name = _safe(m.get("name", "—"))
        tag = _safe(m.get("tag", ""))
        th = m.get("townHallLevel", "?")
        trophies = format_number(m.get("trophies"))
        trophy_league = _safe((m.get("league") or {}).get("name", "—"))
        ranked_league = _safe((m.get("leagueTier") or {}).get("name", "—"))
        lines.append(
            f"{idx}. <b>{name}</b> <code>{tag}</code> — TH{th} — 🏆 {trophies} — ⚡ {ranked_league} — 🏅 {trophy_league}"
        )

        if idx <= 10:
            tag_no_hash = _norm_tag(m.get("tag")).lstrip("#")
            buttons.append(
                InlineKeyboardButton(text=str(idx), callback_data=f"menu:member:1:{tag_no_hash}")
            )

    kb_rows: list[list[InlineKeyboardButton]] = []
    if buttons:
        kb_rows.append(buttons[:5])
        if len(buttons) > 5:
            kb_rows.append(buttons[5:10])
    kb_rows.append([InlineKeyboardButton(text="⬅️ Меню", callback_data="menu:home")])
    kb = InlineKeyboardMarkup(inline_keyboard=kb_rows)

    text = (
        "🔎 <b>Результаты поиска</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"Запрос: <code>{_safe(query)}</code>\n"
        f"Найдено: <b>{len(matches)}</b>\n\n"
        + "\n".join(lines)
        + "\n\n<i>Нажми цифру, чтобы открыть профиль.</i>"
    )
    await _answer_in_thread(message, text, parse_mode="HTML", reply_markup=kb)


@router_dp.message(Command("help", ignore_mention=True))
async def handle_help(message: Message) -> None:
    """Краткая справка (русский интерфейс)."""
    if not await _ensure_registered_for_message(message):
        return
    text = (
        "ℹ️ <b>Справка</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "Основные разделы доступны через кнопки в меню.\n\n"
        "Дополнительно (по желанию):\n"
        "👤 <b>/player #ТЕГ</b> — информация об игроке\n\n"
        "Теги можно писать с <code>#</code> или без него."
    )
    await message.answer(text, parse_mode="HTML", reply_markup=back_to_menu_keyboard())
    logger.info("User %s triggered /help", getattr(message.from_user, "id", "—"))


@router_dp.message(Command("clan", ignore_mention=True))
async def handle_clan(message: Message) -> None:
    """Показать информацию о клане (по умолчанию — CLAN_TAG)."""
    logger.info("User %s triggered /clan", getattr(message.from_user, "id", "—"))
    if not await _ensure_registered_for_message(message):
        return

    clan_tag = extract_tag_arg(message.text, default_tag=CLAN_TAG)
    if clan_tag is None:
        await message.answer(
            "❌ <b>Неверный тег клана</b>\n\n"
            "✅ <b>Пример:</b> /clan <code>#2GY08VJV2</code>",
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(),
        )
        return

    data = await _api(get_clan_info, clan_tag)
    err = check_api_error(data, context="clan info")
    if err:
        await message.answer(err, parse_mode="HTML", reply_markup=main_menu_keyboard())
        return

    await message.answer(build_clan_text(data), parse_mode="HTML", reply_markup=main_menu_keyboard())


@router_dp.message(Command("player", ignore_mention=True))
async def handle_player(message: Message) -> None:
    """
    Показать информацию об игроке по тегу.
    Пример: /player #2PP
    """
    logger.info("User %s triggered /player", getattr(message.from_user, "id", "—"))
    if not await _ensure_registered_for_message(message):
        return

    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        await message.answer(
            "❗ <b>Пример:</b> /player <code>#2PP</code>",
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(),
        )
        return

    raw_tag = args[1].strip()

    if not validate_tag(raw_tag):
        await message.answer(
            "❌ <b>Неверный формат тега</b>\n\n"
            "Разрешённые символы: <code>0289PYLQGRJCUV</code>\n"
            "Длина: 3–12 символов.\n\n"
            "<i>Пример: /player #2PP</i>",
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(),
        )
        return

    status = await message.answer("🔍 <i>Секунду…</i>", parse_mode="HTML")

    data = await _api(get_player_info, raw_tag)
    err = check_api_error(data, context=f"player {raw_tag}")
    if err:
        await status.edit_text(err, parse_mode="HTML", reply_markup=main_menu_keyboard())
        return

    await status.edit_text(build_player_text(data), parse_mode="HTML", reply_markup=main_menu_keyboard())


@router_dp.message(Command("war", ignore_mention=True))
async def handle_war(message: Message) -> None:
    """Показать текущую войну клана (CLAN_TAG)."""
    logger.info("User %s triggered /war", getattr(message.from_user, "id", "—"))
    if not await _ensure_registered_for_message(message):
        return

    data = await _api(get_current_war, CLAN_TAG)
    err = check_api_error(data, context="current war")
    if err:
        await message.answer(err, parse_mode="HTML", reply_markup=main_menu_keyboard())
        return

    await message.answer(build_war_text(data), parse_mode="HTML", reply_markup=main_menu_keyboard())


@router_dp.message(Command("members", ignore_mention=True))
async def handle_members(message: Message) -> None:
    """Показать участников клана (страница 1)."""
    logger.info("User %s triggered /members", getattr(message.from_user, "id", "—"))
    if not await _ensure_registered_for_message(message):
        return

    data = await _api(get_clan_members, CLAN_TAG)
    err = check_api_error(data, context="clan members")
    if err:
        await message.answer(err, parse_mode="HTML", reply_markup=main_menu_keyboard())
        return

    members: list[dict] = data.get("items", [])
    text, total_pages, chunk = build_members_text(members, page=1, per_page=10)
    await message.answer(text, parse_mode="HTML", reply_markup=members_pager_keyboard(1, total_pages, chunk))


@router_dp.message(Command("top", ignore_mention=True))
async def handle_top(message: Message) -> None:
    """Топ 10 участников клана по трофеям."""
    logger.info("User %s triggered /top", getattr(message.from_user, "id", "—"))
    if not await _ensure_registered_for_message(message):
        return

    data = await _api(get_clan_members, CLAN_TAG)
    err = check_api_error(data, context="top members")
    if err:
        await message.answer(err, parse_mode="HTML", reply_markup=main_menu_keyboard())
        return

    members: list[dict] = data.get("items", [])

    if not members:
        await message.answer(
            "🏆 <b>Топ по трофеям</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "<i>Нет данных.</i>",
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(),
        )
        return

    members.sort(key=lambda m: m.get("trophies", 0), reverse=True)
    top10 = members[:10]

    medal_map = {1: "🥇", 2: "🥈", 3: "🥉"}

    lines: list[str] = []
    for idx, member in enumerate(top10, start=1):
        medal = medal_map.get(idx, f"<b>{idx}.</b>")
        name = _safe(member.get("name", "—"))
        tag = _safe(member.get("tag", ""))
        trophies = format_number(member.get("trophies"))
        th_level = member.get("townHallLevel", "?")
        trophy_league = _safe((member.get("league") or {}).get("name", "—"))
        ranked_league = _safe((member.get("leagueTier") or {}).get("name", "—"))

        lines.append(
            f"{medal} <b>{name}</b> <code>{tag}</code>\n"
            f"    🏰 TH{th_level} • 🏆 <b>{trophies}</b> • ⚡ {ranked_league} • 🏅 {trophy_league}"
        )

    text = (
        "🏆 <b>Топ 10 по трофеям</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        + "\n\n".join(lines)
    )

    await message.answer(text, parse_mode="HTML", reply_markup=main_menu_keyboard())


@router_dp.message(Command("donations", ignore_mention=True))
async def handle_donations(message: Message) -> None:
    """Топ донатеров клана за сезон."""
    logger.info("User %s triggered /donations", getattr(message.from_user, "id", "—"))
    if not await _ensure_registered_for_message(message):
        return

    data = await _api(get_clan_members, CLAN_TAG)
    err = check_api_error(data, context="donations")
    if err:
        await message.answer(err, parse_mode="HTML", reply_markup=main_menu_keyboard())
        return

    members: list[dict] = data.get("items", [])

    if not members:
        await message.answer(
            "🎁 <b>Донаты</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "<i>Нет данных.</i>",
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(),
        )
        return

    members.sort(key=lambda m: m.get("donations", 0), reverse=True)
    top10 = members[:10]

    medal_map = {1: "🥇", 2: "🥈", 3: "🥉"}

    lines: list[str] = []
    for idx, member in enumerate(top10, start=1):
        medal = medal_map.get(idx, f"<b>{idx}.</b>")
        name = _safe(member.get("name", "—"))
        tag = _safe(member.get("tag", ""))
        donations = format_number(member.get("donations"))
        received = format_number(member.get("donationsReceived"))
        role_emoji = get_role_emoji(member.get("role", "member"))
        ranked_league = _safe((member.get("leagueTier") or {}).get("name", "—"))

        lines.append(
            f"{medal} {role_emoji} <b>{name}</b> <code>{tag}</code>\n"
            f"    🎁 Отдал: <b>{donations}</b> • 📥 Получил: {received} • ⚡ {ranked_league}"
        )

    text = (
        "🎁 <b>Топ донатеров (сезон)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        + "\n\n".join(lines)
    )

    await message.answer(text, parse_mode="HTML", reply_markup=main_menu_keyboard())


@router_dp.message(F.new_chat_members)
async def handle_new_chat_members(message: Message) -> None:
    """Show nickname registration rules when a new user joins a group."""
    if not _is_group_chat(message):
        return
    members = getattr(message, "new_chat_members", None) or []
    for member in members:
        try:
            if bool(getattr(member, "is_bot", False)):
                continue
            await _answer_in_thread(
                message,
                group_nick_welcome_text(member),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception as exc:
            logger.warning("Failed to send group nick welcome: %s", exc)


@router_dp.chat_member()
async def handle_chat_member_update(update: ChatMemberUpdated) -> None:
    chat = getattr(update, "chat", None)
    if str(getattr(chat, "type", "") or "").lower() not in {"group", "supergroup"}:
        return
    new_member = getattr(update, "new_chat_member", None)
    status = str(getattr(new_member, "status", "") or "").lower()
    if status not in {"left", "kicked"}:
        return
    user = getattr(new_member, "user", None)
    user_id = int(getattr(user, "id", 0) or 0)
    chat_id = int(getattr(chat, "id", 0) or 0)
    if not user_id or not chat_id:
        return
    try:
        if await _db_delete_group_nick(chat_id, user_id):
            logger.info("[NICKS] removed_on_leave chat_id=%s user_id=%s status=%s", chat_id, user_id, status)
    except Exception as exc:
        logger.warning("[NICKS] remove_on_leave_failed chat_id=%s user_id=%s error=%s", chat_id, user_id, exc)


@router_dp.message(lambda message: isinstance(getattr(message, "text", None), str) and message.text.strip().lower().startswith("это "))
async def handle_admin_reply_nick_set(message: Message) -> None:
    """Hidden owner-only reply command for assigning a group nickname to another user."""
    if not _is_group_chat(message) or not _is_owner(message):
        return

    replied = getattr(message, "reply_to_message", None)
    target_user = getattr(replied, "from_user", None) if replied else None
    if not target_user or bool(getattr(target_user, "is_bot", False)):
        return

    nick = _parse_admin_reply_nick_command(message.text)
    if nick is None:
        return
    error = _validate_game_nick(nick)
    if error:
        await _answer_in_thread(message, f"❗ {error}", parse_mode="HTML")
        return

    try:
        target_uid = int(target_user.id)
    except Exception:
        target_uid = 0
    if target_uid <= 0:
        return

    try:
        existed, changed = await _db_upsert_group_nick(
            chat_id=int(message.chat.id),
            telegram_user_id=target_uid,
            tg_name=_telegram_name_for_storage(target_user),
            game_nick=nick,
        )
    except Exception as exc:
        logger.error(
            "Failed to save admin group nick for user %s in chat %s: %s",
            target_uid,
            message.chat.id,
            exc,
        )
        await _answer_in_thread(
            message,
            "⚠️ Список ников временно недоступен. Попробуй ещё раз чуть позже.",
            parse_mode="HTML",
        )
        return

    if not existed:
        text = "✅ Имя добавлено."
    elif changed:
        text = "✅ Имя изменено."
    else:
        text = "✅ Имя уже записано."
    await _answer_in_thread(message, text, parse_mode="HTML")


@router_dp.message(F.text.startswith("+"))
async def handle_group_nick_set(message: Message) -> None:
    """Save or update a user's in-game nickname for the current group."""
    if not _is_group_chat(message):
        await message.answer(
            "Эта команда работает в группе. Там напиши <code>+aboo</code> или <code>+ник aboo</code>.",
            parse_mode="HTML",
        )
        return

    nick = _parse_game_nick_command(message.text)
    if nick is None:
        return
    error = _validate_game_nick(nick)
    if error:
        await _answer_in_thread(message, f"❗ {error}", parse_mode="HTML")
        return

    try:
        uid = int(message.from_user.id) if message.from_user else 0
    except Exception:
        uid = 0
    if uid <= 0:
        await _answer_in_thread(
            message,
            "⚠️ Не вижу, кто отправил сообщение. Напиши ник от своего Telegram-аккаунта.",
            parse_mode="HTML",
        )
        return

    tg_name = _telegram_name_for_storage(message.from_user)
    try:
        existed, changed = await _db_upsert_group_nick(
            chat_id=int(message.chat.id),
            telegram_user_id=uid,
            tg_name=tg_name,
            game_nick=nick,
        )
    except Exception as exc:
        logger.error("Failed to save group nick for user %s in chat %s: %s", uid, message.chat.id, exc)
        await _answer_in_thread(
            message,
            "⚠️ Список ников временно недоступен. Попробуй ещё раз чуть позже.",
            parse_mode="HTML",
        )
        return

    action = "обновлено" if existed and changed else ("уже записано" if existed else "записано")
    await _answer_in_thread(
        message,
        f"✅ Игровое имя {action}: <b>{_safe(nick)}</b>",
        parse_mode="HTML",
    )


@router_dp.message(lambda message: isinstance(getattr(message, "text", None), str) and message.text.strip().lower() in {"ники", "ники очистить"})
async def handle_group_nicks_list(message: Message) -> None:
    """Show saved in-game nicknames for the current group."""
    if not _is_group_chat(message):
        await message.answer(
            "Команда <code>ники</code> работает в группе и показывает список игровых имён этого чата.",
            parse_mode="HTML",
        )
        return

    try:
        rows = await _db_get_group_nicks(int(message.chat.id))
    except Exception as exc:
        logger.error("Failed to load group nicks for chat %s: %s", message.chat.id, exc)
        await _answer_in_thread(
            message,
            "⚠️ Список ников временно недоступен. Попробуй ещё раз чуть позже.",
            parse_mode="HTML",
        )
        return

    command = str(message.text or "").strip().lower()
    if command == "ники очистить":
        if not _is_owner(message):
            await _answer_in_thread(message, "⛔ Очистка списка доступна только владельцу бота.", parse_mode="HTML")
            return
        checked = 0
        removed = 0
        unresolved = 0
        for row in rows:
            user_id = int(row.get("telegram_user_id") or 0)
            if not user_id:
                continue
            checked += 1
            try:
                member = await message.bot.get_chat_member(message.chat.id, user_id)
                status = str(getattr(member, "status", "") or "").lower()
                if status in {"left", "kicked"} and await _db_delete_group_nick(int(message.chat.id), user_id):
                    removed += 1
                    logger.info("[NICKS] removed_by_cleanup chat_id=%s user_id=%s status=%s", message.chat.id, user_id, status)
            except Exception as exc:
                unresolved += 1
                logger.warning("[NICKS] cleanup_check_failed chat_id=%s user_id=%s error=%s", message.chat.id, user_id, exc)
            await asyncio.sleep(0.05)
        await _answer_in_thread(
            message,
            "🧹 <b>Очистка ников завершена</b>\n\n"
            f"Проверено: <b>{checked}</b>\n"
            f"Удалено: <b>{removed}</b>\n"
            f"Не удалось проверить: <b>{unresolved}</b>",
            parse_mode="HTML",
        )
        return

    if not rows:
        await _answer_in_thread(
            message,
            "📋 <b>Ники игроков</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "Пока никто не записался.\n"
            "Пример: <code>+aboo</code> или <code>+ник aboo</code>.",
            parse_mode="HTML",
        )
        return

    lines: list[str] = []
    for idx, row in enumerate(rows, start=1):
        uid = int(row.get("telegram_user_id") or 0)
        tg_name = str(row.get("tg_name") or "пользователь")
        game_nick = str(row.get("game_nick") or "—")
        tg_display = _mention_html(uid, tg_name) if uid > 0 else f"<b>{_safe(tg_name)}</b>"
        lines.append(f"{idx}. {tg_display} → <b>{_safe(game_nick)}</b>")

    text = (
        "📋 <b>Ники игроков</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        + "\n".join(lines)
    )
    await _answer_in_thread(message, text, parse_mode="HTML", disable_web_page_preview=True)


@router_dp.message(F.text.startswith("#") & ~F.text.startswith("#!"))
async def handle_raw_tag(message: Message) -> None:
    """
    Если пользователь прислал просто #ТЕГ — автоматически покажем краткую карточку игрока.
    """
    if not await _ensure_registered_for_message(message):
        return

    raw_tag = message.text.strip().split()[0]

    if not validate_tag(raw_tag):
        return                                              

    logger.info(
        "User %s sent raw tag %s — auto-looking up player",
        getattr(message.from_user, "id", "—"),
        raw_tag,
    )

    status = await message.answer("🔍 <i>Секунду…</i>", parse_mode="HTML")

    data = await _api(get_player_info, raw_tag)
    err = check_api_error(data, context=f"auto-tag {raw_tag}")
    if err:
        await status.edit_text(err, parse_mode="HTML", reply_markup=main_menu_keyboard())
        return

    name = _safe(data.get("name", "—"))
    tag = _safe(data.get("tag", raw_tag))
    th_level = data.get("townHallLevel", "N/A")
    trophies = format_number(data.get("trophies"))
    war_stars = format_number(data.get("warStars"))
    donations = format_number(data.get("donations"))
    clan_name = _safe(data.get("clan", {}).get("name", "Нет клана"))

    text = (
        f"👤 <b>{name}</b> <code>{tag}</code>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🏰 <b>ТХ{th_level}</b> • 🏆 {trophies}\n"
        f"⭐ Звёзды войны: {war_stars} • 🎁 Отдал: {donations}\n"
        f"🏰 Клан: {clan_name}\n\n"
        f"<i>Полный профиль: /player {tag}</i>"
    )

    await status.edit_text(text, parse_mode="HTML", reply_markup=main_menu_keyboard())
async def main() -> None:
    """
    Main entry point for the bot.
    1. Validates environment configuration.
    2. Retrieves the Clash of Clans API token.
    3. Starts the aiogram polling loop.
    """

                             
    if not TELEGRAM_BOT_TOKEN:
        logger.critical(
            "TELEGRAM_BOT_TOKEN не задан. Завершение."
        )
        sys.exit(1)

    if CLASH_EMAIL == "your_email@example.com" or CLASH_PASSWORD == "your_password":
        logger.warning(
            "Похоже, у тебя стоят дефолтные учётные данные Clash. "
            "Проверь CLASH_EMAIL и CLASH_PASSWORD в clash.py."
        )

    if CLAN_TAG.strip().upper() in {"#YOUR_CLAN_TAG", "YOUR_CLAN_TAG", "#CLAN_TAG"}:
        logger.warning(
            "CLAN_TAG похож на плейсхолдер. Укажи тег клана в clash.py (CLAN_TAG = '#...')."
        )

    global _startup_ready, _startup_error, _bot_connected, _CLAN_NAME_CACHED
    token_prefix = (TELEGRAM_BOT_TOKEN.split(":", 1)[0] if TELEGRAM_BOT_TOKEN else "—")
    logger.info("[STARTUP] creating_bot bot_id=%s", token_prefix)
    bot = Bot(token=TELEGRAM_BOT_TOKEN)
    global _BOT_INSTANCE
    _BOT_INSTANCE = bot
    global _BOT_USERNAME
    dp = router_dp

    server_runner = await start_render_server()
    logger.info("[RENDER] server_ready port=%s", os.environ.get("PORT", "10000"))

    try:
        public_url = (os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
        if not public_url:
            public_url = (PUBLIC_BASE_URL or "").strip().rstrip("/")
        logger.info("[RENDER] public_url=%s", public_url or "—")
        if public_url:
            logger.info("[RENDER] miniapp_url=%s/webapp", public_url)
    except Exception:
        pass

    try:
        await _pg_ensure_schema()
        await _refresh_links_cache(force=True)
        await _refresh_tg_links_cache(force=True)
        logger.info("[DB] connected")
    except Exception as exc:
        logger.warning("[DB] unavailable error=%s", exc)

    try:
        await _acquire_polling_lock()
    except Exception:
        pass

    def _shutdown() -> None:
        if not SHUTDOWN_EVENT.is_set():
            SHUTDOWN_EVENT.set()
            logger.info("Получен сигнал завершения. Останавливаю бота...")

    try:
        loop = asyncio.get_running_loop()
        try:
            loop.add_signal_handler(signal.SIGTERM, _shutdown)
            loop.add_signal_handler(signal.SIGINT, _shutdown)
        except Exception:
                                                           
            pass

        try:
            me = await bot.get_me()
            _bot_connected = True
            _BOT_USERNAME = str(getattr(me, "username", "") or "").strip()
        except TelegramUnauthorizedError as exc:
            logger.critical(
                "Telegram Unauthorized: токен бота неверный или был сброшен в BotFather. (%s)",
                exc,
            )
            sys.exit(1)

        try:
            await bot.delete_webhook(drop_pending_updates=False)
        except Exception:
            pass

        try:
            logger.info("[STARTUP] initializing_clash_api clan_tag=%s", CLAN_TAG)
            await _api(get_clash_token)
            clan = await _api(get_clan_info, CLAN_TAG)
            if not isinstance(clan, dict) or clan.get("_error"):
                raise RuntimeError(str((clan or {}).get("_error") or "clan data unavailable"))
            cname = str(clan.get("name") or "").strip()
            if cname:
                _CLAN_NAME_CACHED = cname
            _startup_ready = True
            _startup_error = ""
            logger.info("[STARTUP] ready clan=%s", cname or CLAN_TAG)
        except Exception as exc:
            _startup_ready = False
            _startup_error = f"Clash API: {exc}"[:180]
            logger.warning("[STARTUP] clash_api_unavailable error=%s", exc)

        try:
            if isinstance(CHAT_ID, int) and CHAT_ID != 0:
                await bot.get_chat(CHAT_ID)
                await _prime_group_menu(bot)
                _notify_tasks[CHAT_ID] = asyncio.create_task(_broadcast_milestones_loop(bot, CHAT_ID))
                logger.info("[WAR] notifications_enabled chat_id=%s", CHAT_ID)
        except Exception as exc:
            logger.warning("[WAR] notifications_disabled chat_id=%s error=%s", CHAT_ID, exc)

        logger.info("[STARTUP] polling_started")

        while not SHUTDOWN_EVENT.is_set():
            try:
                await dp.start_polling(
                    bot,
                    allowed_updates=["message", "callback_query", "chat_member"],
                    drop_pending_updates=False,
                )
                if not SHUTDOWN_EVENT.is_set():
                    logger.warning("Polling завершился. Перезапуск через 3 секунды...")
                    await asyncio.sleep(3)
            except TelegramUnauthorizedError as exc:
                logger.critical(
                    "Telegram Unauthorized: токен бота неверный или был сброшен в BotFather. "
                    "Обнови токен и перезапусти сервис. (%s)",
                    exc,
                )
                raise
            except TelegramConflictError as exc:
                if SHUTDOWN_EVENT.is_set():
                    break
                                                                                                             
                logger.warning(
                    "Telegram Conflict (getUpdates already used elsewhere). "
                    "Жду 60 секунд и пробую снова. (%s)",
                    exc,
                )
                await asyncio.sleep(60)
            except Exception as exc:
                if SHUTDOWN_EVENT.is_set():
                    break
                logger.error("Ошибка polling: %s. Перезапуск через 5 секунд...", exc)
                await asyncio.sleep(5)
    finally:
        SHUTDOWN_EVENT.set()
        for chat_id, task in list(_notify_tasks.items()):
            try:
                task.cancel()
            except Exception:
                pass
        _notify_tasks.clear()

        try:
            await server_runner.cleanup()
        except Exception:
            pass
        try:
            await _release_polling_lock()
        except Exception:
            pass
        try:
            global _pg_pool
            if _pg_pool is not None:
                await _pg_pool.close()
                _pg_pool = None
        except Exception:
            pass
        await bot.session.close()
        logger.info("Bot session closed.")
        if _restart_requested:
                                                                            
                                                                       
            logger.warning("Graceful cleanup completed; exiting for Render restart.")
            raise SystemExit(75)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Bot stopped by user (KeyboardInterrupt).")
    except SystemExit as exc:
        logger.info("Bot exited with code: %s", exc.code)
        sys.exit(exc.code)
