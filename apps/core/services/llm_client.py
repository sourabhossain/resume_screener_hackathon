import hashlib
import json
import logging
from json import JSONDecodeError
from typing import Dict, Any

from django.conf import settings
from django.core.cache import cache
from langchain_core.messages import HumanMessage, SystemMessage
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

logger = logging.getLogger(__name__)


def _is_transient_error(exc):
    if isinstance(exc, JSONDecodeError):
        return True
    name = type(exc).__name__
    return any(k in name for k in (
        'RateLimit', 'APIConnection', 'APITimeout', 'InternalServer',
        'ServiceUnavailable', 'ResourceExhausted',
    ))


class LLMClient:
    _instance = None
    _llm = None
    _llm_json = None
    _llm_json_minimal = None
    _needs_json_prompt = False

    CACHE_TIMEOUT = 3600
    REQUEST_TIMEOUT = 60
    MAX_RETRIES = 0

    _JSON_INSTRUCTION = "\n\nYou MUST respond with valid JSON only. No markdown, no explanation."

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self):
        if self._llm is not None:
            return

        provider = getattr(settings, 'LLM_PROVIDER', 'openai')
        api_key = (
            getattr(settings, 'LLM_API_KEY', '')
            or getattr(settings, 'OPENAI_API_KEY', '')
        )
        model = (
            getattr(settings, 'LLM_MODEL', '')
            or getattr(settings, 'OPENAI_MODEL', 'gpt-5-nano-2025-08-07')
        )
        base_url = getattr(settings, 'LLM_BASE_URL', '')

        if not api_key:
            logger.warning("LLM API key not configured (LLM_API_KEY / OPENAI_API_KEY)")
            return

        if provider == 'anthropic':
            self._init_anthropic(api_key, model)
        elif provider == 'google':
            self._init_google(api_key, model)
        elif provider == 'openrouter':
            self._init_openai(
                api_key, model,
                base_url=base_url or 'https://openrouter.ai/api/v1',
            )
        else:
            self._init_openai(api_key, model, base_url=base_url or None)

        logger.info("LLMClient initialized: provider=%s, model=%s", provider, model)

    def _init_openai(self, api_key, model, base_url=None):
        from langchain_openai import ChatOpenAI
        common = dict(
            model=model, temperature=0.0, api_key=api_key,
            timeout=self.REQUEST_TIMEOUT, max_retries=self.MAX_RETRIES,
        )
        if base_url:
            common['base_url'] = base_url
        self._llm = ChatOpenAI(**common)
        self._llm_json = ChatOpenAI(
            **common,
            model_kwargs={"response_format": {"type": "json_object"}},
        )
        self._llm_json_minimal = ChatOpenAI(
            **common, reasoning_effort="minimal",
            model_kwargs={"response_format": {"type": "json_object"}},
        )

    def _init_anthropic(self, api_key, model):
        from langchain_anthropic import ChatAnthropic
        self._llm = ChatAnthropic(
            model=model, temperature=0.0, api_key=api_key,
            default_request_timeout=self.REQUEST_TIMEOUT,
            max_retries=self.MAX_RETRIES,
        )
        self._llm_json = self._llm
        self._llm_json_minimal = self._llm
        self._needs_json_prompt = True

    def _init_google(self, api_key, model):
        from langchain_google_genai import ChatGoogleGenerativeAI
        self._llm = ChatGoogleGenerativeAI(
            model=model, temperature=0.0, google_api_key=api_key,
        )
        self._llm_json = ChatGoogleGenerativeAI(
            model=model, temperature=0.0, google_api_key=api_key,
        ).bind(response_mime_type="application/json")
        self._llm_json_minimal = self._llm_json

    def _get_cache_key(self, prompt: str) -> str:
        return f"llm_cache_{hashlib.md5(prompt.encode()).hexdigest()}"

    def _json_system_prompt(self, system_prompt: str) -> str:
        if self._needs_json_prompt:
            return system_prompt + self._JSON_INSTRUCTION
        return system_prompt

    _llm_retry = retry(
        retry=retry_if_exception(_is_transient_error),
        stop=stop_after_attempt(2),
        wait=wait_exponential(multiplier=1, min=4, max=30),
        reraise=True,
    )

    @_llm_retry
    def invoke_json(self, prompt: str, system_prompt: str = "You are a helpful assistant.",
                    fast: bool = False) -> Dict[str, Any]:
        llm = self._llm_json_minimal if fast else self._llm_json
        if not llm:
            raise RuntimeError("LLM not initialized. Check LLM_API_KEY / OPENAI_API_KEY.")

        effective_system = self._json_system_prompt(system_prompt)
        cache_key = self._get_cache_key(f"{'min:' if fast else ''}{effective_system}:{prompt}")
        cached = cache.get(cache_key)
        if cached:
            logger.debug("LLM cache hit")
            return cached

        messages = [
            SystemMessage(content=effective_system),
            HumanMessage(content=prompt),
        ]

        response = llm.invoke(messages)
        result = json.loads(response.content)
        cache.set(cache_key, result, self.CACHE_TIMEOUT)
        return result

    def discard_json(self, prompt: str, system_prompt: str = "You are a helpful assistant.",
                     fast: bool = False) -> None:
        effective_system = self._json_system_prompt(system_prompt)
        cache.delete(self._get_cache_key(f"{'min:' if fast else ''}{effective_system}:{prompt}"))

    @_llm_retry
    def invoke_text(self, prompt: str, system_prompt: str = "You are a helpful assistant.",
                    use_cache: bool = True) -> str:
        if not self._llm:
            raise RuntimeError("LLM not initialized. Check LLM_API_KEY / OPENAI_API_KEY.")

        cache_key = self._get_cache_key(f"text:{system_prompt}:{prompt}")
        if use_cache:
            cached = cache.get(cache_key)
            if cached:
                logger.debug("LLM text cache hit")
                return cached

        messages = [
            SystemMessage(content=system_prompt),
            HumanMessage(content=prompt),
        ]

        result = self._llm.invoke(messages).content
        if use_cache:
            cache.set(cache_key, result, self.CACHE_TIMEOUT)
        return result


llm_client = LLMClient()
