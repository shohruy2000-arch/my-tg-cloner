"""
core/ai_rewriter.py

Универсальный модуль взаимодействия с AI (Gemini / Zapro.su / OpenAI / OpenRouter)
с защитой от Rate Limit (429) и повторными попытками.

Поддерживает:
1. Zapro.su (агрегатор API ключей OpenAI/Gemini/Claude)
2. Google Gemini API (нативная интеграция)
3. Любые OpenAI-совместимые провайдеры (OpenRouter, VseGPT, etc.)
"""

import asyncio
import hashlib
import time
import logging
import os
import httpx
from typing import Optional, Tuple
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger("ai_rewriter")

# Семафор: не более 3 одновременных запросов к AI
ai_semaphore = asyncio.Semaphore(3)

# Короткие задержки между попытками: быстро перезапрашиваем, не подвешивая интерфейс
RETRY_DELAYS = [1, 2]

# Тайм-аут: соединение макс 5 сек, чтение макс 30 сек (нужно для reasoning-моделей вроде DeepSeek V4.1 Flash)
AI_HTTP_TIMEOUT = httpx.Timeout(timeout=30.0, connect=5.0)


import re

_cooldowns = {}


class AIRewriteError(Exception):
    """Исключение при неисправимой ошибке AI рерайта."""
    pass


class AIQuotaError(AIRewriteError):
    """The provider rejected this credential on quota grounds."""


def clean_ai_commentary(text: str) -> str:
    """Удаляет вводные фразы и мета-комментарии нейросети (почему этот текст, пояснения и т.д.)."""
    if not text:
        return text
    
    cleaned = text.strip()
    # Удаляем кавычки вокруг всего текста если модель обернула его в ""
    if (cleaned.startswith('"') and cleaned.endswith('"')) or (cleaned.startswith('«') and cleaned.endswith('»')):
        cleaned = cleaned[1:-1].strip()
        
    # Удаляем вводные фразы типа "Вот продающий вариант...", "Конечно, вот переписанный пост: "
    cleaned = re.sub(r'^(?:Вот\s+(?:готовый|продающий|переписанный|новый|отредактированный)\s+[^\n]+:|Конечно[^\n]*:|Вот\s+ваш\s+пост[^\n]*:)\s*\n*', '', cleaned, flags=re.I)
    
    # Удаляем мета-комментарии в конце поста ("### Почему этот текст...", "### Пояснения:", "---", etc.)
    cleaned = re.sub(r'\n+###?\s*(?:Почему этот текст|Пояснени|Обоснование|Комментари|Разбор|Что было изменено)[^\n]*[\s\S]*$', '', cleaned, flags=re.I)
    cleaned = re.sub(r'\n+\*?(?:Не забудьте прикрепить|Примечание:)[^\n]*\*?\s*$', '', cleaned, flags=re.I)
    
    return cleaned.strip()


async def _call_openai_compatible_api(
    api_key: str,
    text: str,
    prompt: str,
    system_prompt: Optional[str] = None,
    base_url: str = "https://po.zapro.su/v1",
    model_name: str = "gemini-3.6-flash",
    model_override: Optional[str] = None,
) -> Tuple[str, int]:
    """Запрос к OpenAI-совместимому API (Zapro.su, OpenRouter, Groq, VseGPT, OpenAI, etc.)."""
    endpoint = f"{base_url.rstrip('/')}/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    
    sys_content = system_prompt or "Ты профессиональный SMM-менеджер Telegram-канала."
    user_content = f"{prompt}\n\nИсходящий текст новости/поста:\n{text}"

    chosen_model = model_override or os.getenv("ZAPRO_MODEL", os.getenv("AI_MODEL", model_name))

    payload = {
        "model": chosen_model,
        "messages": [
            {"role": "system", "content": sys_content},
            {"role": "user", "content": user_content},
        ],
        "temperature": 0.85,
        "max_tokens": 2048,
    }

    logger.info(f"[AI Queue] Calling OpenAI-compatible API ({endpoint}) model={payload['model']}...")
    async with httpx.AsyncClient(timeout=AI_HTTP_TIMEOUT) as client:
        resp = await client.post(endpoint, json=payload, headers=headers)
        if resp.status_code != 200:
            logger.warning("AI HTTP %s", resp.status_code)
            raise AIRewriteError(f"API Error HTTP {resp.status_code}")
        
        data = resp.json()
        try:
            msg = data["choices"][0]["message"]
            rewritten = msg.get("content") or ""
            tokens_used = data.get("usage", {}).get("total_tokens", 0)
            return rewritten, tokens_used
        except (KeyError, IndexError, TypeError) as e:
            raise AIRewriteError("Invalid API response structure") from e


async def _call_gemini_native(
    api_key: str,
    text: str,
    prompt: str,
    system_prompt: Optional[str] = None,
    attempt: int = 1,
) -> Tuple[str, int]:
    """Нативный вызов Google Gemini API с поддержкой актуальных моделей 3.6/3.5."""
    import google.generativeai as genai
    genai.configure(api_key=api_key)

    full_prompt = f"{prompt}\n\nТекст для обработки:\n{text}"

    gemini_models = ["gemini-3.6-flash", "gemini-3.5-flash", "gemini-flash-latest"]
    m_name = gemini_models[(attempt - 1) % len(gemini_models)]
    model = genai.GenerativeModel(
        model_name=m_name,
        system_instruction=system_prompt or "Ты профессиональный SMM-менеджер.",
        generation_config=genai.GenerationConfig(
            temperature=0.85,
            max_output_tokens=2048,
        ),
    )

    loop = asyncio.get_running_loop()
    response = await asyncio.wait_for(
        loop.run_in_executor(None, lambda: model.generate_content(full_prompt)),
        timeout=12.0
    )

    rewritten = response.text or ""
    tokens_used = 0
    try:
        tokens_used = response.usage_metadata.total_token_count
    except Exception:
        pass

    return rewritten, tokens_used


async def call_gemini_with_retry(
    text: str,
    prompt: str,
    system_prompt: Optional[str] = None,
    mode: str = "news",
    api_key: Optional[str] = None,
) -> Tuple[str, int]:
    """
    Выполняет запрос к AI с авто-выбором провайдера (Zapro.su / OpenRouter / Groq / VseGPT / OpenAI / Gemini).
    """
    tooken_key = os.getenv("TOOKEN_API_KEY", "").strip()
    tooken_url = os.getenv("TOOKEN_BASE_URL", "https://tooken.club/v1").strip()
    tooken_model = os.getenv("TOOKEN_MODEL", "deepseek-v4.1-flash").strip()

    zapro_key = os.getenv("ZAPRO_API_KEY", "").strip()
    openai_key = os.getenv("OPENAI_API_KEY", "").strip()
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    openrouter_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    vsegpt_key = os.getenv("VSEGPT_API_KEY", "").strip()

    zapro_url = os.getenv("ZAPRO_BASE_URL", os.getenv("AI_BASE_URL", "https://po.zapro.su/v1")).strip()

    resolved_key = (api_key or "").strip()
    provider = "auto"
    base_url = zapro_url

    pref = os.getenv("AI_PROVIDER", "").lower().strip()

    # Если в конфиге включен tooken, а ключ пустой или равен старому ключу zapro/gemini — переключаем на tooken
    if pref == "tooken" and tooken_key and (not resolved_key or resolved_key in (zapro_key, gemini_key)):
        resolved_key, provider, base_url = tooken_key, "tooken", tooken_url

    if not resolved_key:
        if pref == "tooken" and tooken_key:
            resolved_key, provider, base_url = tooken_key, "tooken", tooken_url
        elif pref == "openrouter" and openrouter_key:
            resolved_key, provider, base_url = openrouter_key, "openrouter", "https://openrouter.ai/api/v1"
        elif pref == "groq" and groq_key:
            resolved_key, provider, base_url = groq_key, "groq", "https://api.groq.com/openai/v1"
        elif pref == "vsegpt" and vsegpt_key:
            resolved_key, provider, base_url = vsegpt_key, "vsegpt", "https://api.vsegpt.ru/v1"
        elif pref == "gemini" and gemini_key:
            resolved_key, provider = gemini_key, "gemini"
        elif pref == "zapro" and zapro_key:
            resolved_key, provider, base_url = zapro_key, "zapro", zapro_url
        elif pref == "openai" and openai_key:
            resolved_key, provider, base_url = openai_key, "openai", "https://api.openai.com/v1"
        elif tooken_key:
            resolved_key, provider, base_url = tooken_key, "tooken", tooken_url
        elif zapro_key:
            resolved_key, provider, base_url = zapro_key, "zapro", zapro_url
        elif openrouter_key:
            resolved_key, provider, base_url = openrouter_key, "openrouter", "https://openrouter.ai/api/v1"
        elif groq_key:
            resolved_key, provider, base_url = groq_key, "groq", "https://api.groq.com/openai/v1"
        elif gemini_key:
            resolved_key, provider = gemini_key, "gemini"
        elif openai_key:
            resolved_key, provider, base_url = openai_key, "openai", "https://api.openai.com/v1"

    if resolved_key:
        if resolved_key.startswith("tc_live_") or (tooken_key and resolved_key == tooken_key):
            provider, base_url = "tooken", tooken_url

    if not resolved_key:
        raise ValueError("AI_API_KEY_MISSING")

    is_openai_compatible = (
        provider in ("tooken", "zapro", "openai", "openrouter", "groq", "vsegpt") or
        resolved_key.startswith("tc_live_") or
        resolved_key.startswith("zp-") or
        resolved_key.startswith("sk-") or
        resolved_key.startswith("gsk_")
    )

    key_id = hashlib.sha256(resolved_key.encode()).digest()
    max_attempts = len(RETRY_DELAYS) + 1

    if provider == "tooken":
        candidate_models = [
            tooken_model or "deepseek-v4.1-flash",
            "deepseek-v4-flash",
            "glm-5.3-flash"
        ]
    elif provider == "groq":
        candidate_models = ["llama-3.3-70b-versatile", "mixtral-8x7b-32768"]
    elif provider == "openrouter":
        candidate_models = ["google/gemini-2.0-flash-exp:free", "meta-llama/llama-3.3-70b-instruct:free"]
    else:
        candidate_models = [
            os.getenv("ZAPRO_MODEL", "gemini-3.6-flash"),
            "gemini-3.6-flash",
            "claude-haiku-4-5-20251001",
            "gpt-4o-mini"
        ]

    for attempt in range(1, max_attempts + 1):
        try:
            async with ai_semaphore:
                if _cooldowns.get(key_id, 0) > time.monotonic():
                    raise AIQuotaError()
                target_model = candidate_models[(attempt - 1) % len(candidate_models)]
                logger.info(f"[AI Queue] Attempt {attempt}/{max_attempts} (provider: {provider}, model: {target_model})...")

                if is_openai_compatible:
                    rewritten, tokens = await _call_openai_compatible_api(
                        api_key=resolved_key,
                        text=text,
                        prompt=prompt,
                        system_prompt=system_prompt,
                        base_url=base_url,
                        model_override=target_model,
                    )
                else:
                    rewritten, tokens = await _call_gemini_native(
                        api_key=resolved_key,
                        text=text,
                        prompt=prompt,
                        system_prompt=system_prompt,
                        attempt=attempt,
                    )

                clean_text = clean_ai_commentary(rewritten)
                if not clean_text or not clean_text.strip():
                    raise AIRewriteError("Empty response")
                logger.info(f"[AI Queue] Attempt {attempt}/{max_attempts} SUCCESS | tokens={tokens}")
                return clean_text, tokens

        except AIQuotaError:
            raise
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"
            if re.search(r"\b429\b|quota|resource.?exhausted|rate.?limit", reason, re.I):
                now = time.monotonic()
                for expired in [k for k, until in _cooldowns.items() if until <= now]:
                    del _cooldowns[expired]
                _cooldowns[key_id] = now + 60
                raise AIQuotaError() from exc
            if attempt >= max_attempts or re.search(r"HTTP 40[013]|API_KEY_INVALID|PermissionDenied", reason, re.I):
                raise AIRewriteError(f"AI unavailable after {attempt} attempts ({type(exc).__name__})") from exc
            # Wait outside the shared queue. Cancellation drops this retry, never replays delivery.
            logger.warning("AI retry %s (%s)", attempt, type(exc).__name__)
            await asyncio.sleep(RETRY_DELAYS[attempt - 1])
