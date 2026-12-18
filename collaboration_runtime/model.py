"""Configured model providers that use Chat Completions."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
import ipaddress
import json
import logging
import math
import os
import time
from pathlib import Path
import tomllib
from urllib.parse import urlsplit, urlunsplit
from uuid import NAMESPACE_URL, uuid4, uuid5

import httpx
from dotenv import dotenv_values

from .backpressure import retry_after


PROJECT_ENV = Path(__file__).resolve().parents[1] / ".env"
COURSE_SETTINGS = ("COURSE_API_BASE_URL", "COURSE_API_MODEL", "COURSE_API_KEY")
OPENCODE_DEEPSEEK_FLASH_MODEL = "deepseek-v4.1-flash"
PROVIDER_SETTINGS = {
    "deepseek": ("https://api.deepseek.com", "deepseek-flash", "DEEPSEEK_API_KEY"),
    "opencode": ("https://opencode.ai/inference/go/openai/v1", OPENCODE_DEEPSEEK_FLASH_MODEL, "OPENCODE_API_KEY"),
}
PROVIDER_LABELS = {"course": "Course API", "deepseek": "DeepSeek API", "opencode": "OpenCode Go API"}
logger = logging.getLogger(__name__)
model_request_context: ContextVar[dict] = ContextVar("model_request_context", default={})


class ModelError(Exception):
    """A model configuration, transport, or response error without secrets."""


class ContextOverflow(ModelError):
    """The request cannot fit the model's input window."""


def _context_rejected(response):
    """A generic 400/413/422 alone does not establish token overflow."""
    if response.status_code not in (400, 413, 422):
        return False
    try:
        data = response.json()
    except ValueError:
        data = response.text[:2048]
    error = data.get("error", data) if isinstance(data, dict) else data
    if isinstance(error, dict):
        for key in ("code", "type"):
            if str(error.get(key)).lower() in ("context_length_exceeded", "context_window_exceeded",
                                               "context_window_overflow", "prompt_too_long"):
                return True
        error = error.get("message")
    if not isinstance(error, str):
        return False
    message = error[:2048].lower()
    return ("maximum context length" in message and "token" in message
            or "context window exceeded" in message or "context length exceeded" in message
            or "exceeds the context window" in message or "prompt is too long" in message)


class ModelUnavailable(ModelError):
    """A transient provider failure after the retry limit or decision deadline."""


class ModelPaused(ModelError):
    """The provider requires operator action before scheduled work can continue."""


def _endpoint(base_url: str) -> str:
    if not isinstance(base_url, str) or not base_url.strip():
        raise ModelError("Course API base URL is required")
    try:
        parts = urlsplit(base_url.strip())
        host = parts.hostname
        port = parts.port  # Validate malformed ports before creating a client.
        del port
        if not host or parts.username is not None or parts.password is not None:
            raise ValueError
        if parts.query or parts.fragment:
            raise ValueError
        if parts.scheme == "http":
            try:
                loopback = ipaddress.ip_address(host).is_loopback
            except ValueError:
                loopback = host.lower() == "localhost"
            if not loopback:
                raise ValueError
        elif parts.scheme != "https":
            raise ValueError
        path = parts.path.rstrip("/")
        if not path.endswith("/chat/completions"):
            path += "/chat/completions"
        return urlunsplit((parts.scheme, parts.netloc, path, "", ""))
    except ValueError:
        raise ModelError("Course API URL must be HTTPS or loopback HTTP, without credentials, query, or fragment") from None


def _env_values(env_file: Path) -> dict:
    try:
        return dotenv_values(env_file, encoding="utf-8-sig", interpolate=False)
    except (OSError, UnicodeError):
        raise ModelError("Could not read the project .env as UTF-8") from None


def _required_settings(names, values):
    settings = [(os.environ.get(name, values.get(name)) or "").strip() for name in names]
    missing = [name for name, value in zip(names, settings) if not value]
    if missing:
        raise ModelError(f"Set {', '.join(missing)} in the project .env or process environment")
    return settings


def _timeout_options(values):
    options = {}
    for name, option in (("COURSE_API_TIMEOUT", "timeout"),
                         ("COURSE_MODEL_DECISION_TIMEOUT", "decision_timeout")):
        raw = os.environ.get(name, values.get(name))
        if raw is None:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            raise ModelError(f"{name} must be a positive finite number") from None
        if not math.isfinite(value) or value <= 0:
            raise ModelError(f"{name} must be a positive finite number")
        options[option] = value
    return options


def read_llm_config(env_file: Path | None = None) -> dict:
    config_file = (PROJECT_ENV if env_file is None else env_file).with_name("llm.toml")
    try:
        return tomllib.loads(config_file.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        raise ModelError("Could not read llm.toml as UTF-8 TOML") from None


def _provider_config(config: dict) -> tuple[str, dict]:
    if config.keys() - {"provider", "runtime", *PROVIDER_SETTINGS}:
        raise ModelError("llm.toml supports only provider, [deepseek], [opencode] and [runtime]; put API keys in .env")
    provider = config.get("provider", "hkgai")
    if not isinstance(provider, str) or (provider != "hkgai" and provider not in PROVIDER_SETTINGS):
        raise ModelError("llm.toml provider must be hkgai, deepseek or opencode")
    models = {}
    for name in PROVIDER_SETTINGS.keys() & config.keys():
        section = config[name]
        if not isinstance(section, dict) or section.keys() - {"model"}:
            raise ModelError(f"llm.toml [{name}] supports only model; put API keys in .env")
        if "model" in section:
            model = section["model"]
            if not isinstance(model, str) or not model.strip():
                raise ModelError(f"llm.toml {name}.model must be a non-empty string")
            models[name] = model.strip()
    return provider, models


class ChatCompletionsModel:
    supports_compaction = True

    def __init__(self, base_url: str, model: str, api_key: str, *, mode: str, timeout: float | None = None, decision_timeout: float | None = None):
        self._label = PROVIDER_LABELS[mode]
        self._url = _endpoint(base_url)
        if not isinstance(model, str) or not model.strip():
            raise ModelError(f"{self._label} model is required")
        if not isinstance(api_key, str) or not api_key.strip():
            raise ModelError(f"{self._label} key is required")
        self._explicit_timeout = timeout is not None
        self._explicit_decision_timeout = decision_timeout is not None
        if timeout is None:
            timeout = 60
        self._request_timeout = timeout
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
            raise ModelError(f"{self._label} timeout must be a positive finite number")
        if decision_timeout is None:
            decision_timeout = max(240, timeout)
        if (not isinstance(decision_timeout, (int, float)) or isinstance(decision_timeout, bool)
                or not math.isfinite(decision_timeout) or decision_timeout <= 0):
            raise ModelError(f"{self._label} decision timeout must be a positive finite number")
        self._decision_timeout = decision_timeout
        self._mode = mode
        self._model = model.strip()
        self.paused_reason: str | None = None
        parts = urlsplit(self._url)
        self.identity = {"mode": mode, "endpoint": urlunsplit((parts.scheme, parts.netloc, "", "", "")), "model": self._model}
        self._client = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
        )

    def resume(self) -> None:
        self.paused_reason = None

    async def complete(self, messages: list[dict], tools: list[dict]) -> dict:
        return await self._complete(messages, tools)

    async def _complete(self, messages: list[dict], tools: list[dict], *, headers=None) -> dict:
        context = model_request_context.get()
        profile = context.get("profile")
        summarizing = profile == "compaction"
        profiled = profile in ("coordination", "work", "compaction")
        request_timeout = self._request_timeout if self._explicit_timeout or not profiled else (45 if profile == "coordination" else 180)
        decision_timeout = self._decision_timeout if self._explicit_decision_timeout or not profiled else (90 if profile == "coordination" else 240)
        if summarizing:
            request_timeout = min(30, request_timeout)
            decision_timeout = min(30, decision_timeout)
        budget = context.get("decision_budget")
        if budget is not None:
            decision_timeout = min(decision_timeout, budget)
            request_timeout = min(request_timeout, decision_timeout)
        payload = {"model": self._model, "messages": messages}
        if summarizing:
            payload["max_tokens"] = min(2048, context.get("output_reserve_tokens", 2048))
        if tools:
            payload["tools"] = tools
        if self._mode == "opencode" and self._model == OPENCODE_DEEPSEEK_FLASH_MODEL:
            if profile == "coordination" or summarizing:
                payload["thinking"] = {"type": "disabled"}
            else:
                payload["thinking"] = {"type": "enabled"}
                payload["reasoning_effort"] = "max"
        elif profile == "work" and (self._mode == "deepseek" or (self._mode == "opencode" and self._model.startswith("deepseek-"))):
            payload["thinking"] = {"type": "enabled"}
            payload["reasoning_effort"] = "max"
        elif self._mode == "deepseek" or (self._mode == "opencode" and self._model.startswith("deepseek-")):
            payload["thinking"] = {"type": "disabled"}
        deadline = time.monotonic() + decision_timeout
        for attempt in range(3):
            if self.paused_reason is not None:
                raise ModelPaused(self.paused_reason)
            started = time.monotonic()
            timestamp = time.time()
            status = "request_error"
            http_status = None
            provider_wait = None
            usage = {}
            response_received = None
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise asyncio.TimeoutError
                request_options = {"timeout": httpx.Timeout(request_timeout)} if profiled or budget is not None else {}
                response = await asyncio.wait_for(
                    self._client.post(self._url, json=payload, headers=headers, **request_options), timeout=remaining)
                response_received = time.monotonic()
                http_status = response.status_code
                status = "http_error"
                if 200 <= response.status_code < 300:
                    status = "success"
                    try:
                        raw_usage = response.json().get("usage", {})
                        if isinstance(raw_usage, dict):
                            usage = {key: raw_usage[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens")
                                     if isinstance(raw_usage.get(key), int) and not isinstance(raw_usage[key], bool) and raw_usage[key] >= 0}
                            for parent, child, label in (("prompt_tokens_details", "cached_tokens", "cached_tokens"),
                                                         ("completion_tokens_details", "reasoning_tokens", "reasoning_tokens")):
                                details = raw_usage.get(parent)
                                if isinstance(details, dict):
                                    value = details.get(child)
                                    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                                        usage[label] = value
                    except (ValueError, TypeError, AttributeError):
                        pass
                    break
                error = f"{self._label} returned HTTP {response.status_code}"
                if _context_rejected(response):
                    raise ContextOverflow(f"{self._label} rejected the request as exceeding its context window")
                if response.status_code == 402:
                    self.paused_reason = "Course model paused after provider HTTP 402"
                    raise ModelPaused(self.paused_reason)
                retryable = response.status_code in (408, 429, 500, 502, 503, 504)
                if http_status in (429, 503):
                    provider_wait = retry_after(response.headers.get("retry-after"))
                    if profiled and (http_status == 429 or provider_wait):
                        # The host persists this wait. Do not occupy a slot sleeping in the HTTP client.
                        raise ModelUnavailable(error)
            except asyncio.CancelledError:
                status = "cancelled"
                raise
            except asyncio.TimeoutError:
                status = "decision_timeout"
                error = f"{self._label} model decision timed out"
                retryable = True
            except httpx.TimeoutException as exc:
                status = "timeout"
                error = f"{self._label} request timed out"
                retryable = not (profiled and isinstance(exc, httpx.ReadTimeout))
            except httpx.RequestError:
                error = f"{self._label} request failed"
                retryable = True
            except (ValueError, TypeError):
                raise ModelError(f"{self._label} request failed") from None
            finally:
                record = {
                    "goal_id": context.get("goal_id"), "turn_id": context.get("turn_id"),
                    "attempt": attempt + 1, "duration_ms": round((time.monotonic() - started) * 1000, 2),
                    "status": status, "http_status": http_status, "usage": usage,
                    "decision_timeout_ms": round(decision_timeout * 1000, 2),
                    "decision_remaining_ms": round(max(0, deadline - time.monotonic()) * 1000, 2),
                    "timestamp": timestamp,
                }
                recorded_at = time.monotonic()
                record["request_wait_ms"] = round(((response_received or recorded_at) - started) * 1000, 2)
                if response_received is not None:
                    record["response_handling_ms"] = round((recorded_at - response_received) * 1000, 2)
                if provider_wait:
                    record["retry_after_seconds"] = provider_wait
                logger.info("Course model request attempt", extra=record)
                callback = context.get("record_attempt")
                if callable(callback):
                    try:
                        callback(dict(record, usage=dict(usage)))
                    except Exception:
                        logger.warning("Course model attempt recorder failed")
            if summarizing or not retryable or attempt == 2 or status == "decision_timeout":
                raise (ModelUnavailable(error) if retryable or status == "timeout" else ModelError(error)) from None
            delay = max(0.5 * (2 ** attempt), provider_wait or 0)
            if deadline - time.monotonic() <= delay:
                logger.info("Course model decision budget exhausted before retry", extra={
                    "goal_id": model_request_context.get().get("goal_id"),
                    "turn_id": model_request_context.get().get("turn_id"),
                    "attempt": attempt + 1, "decision_timeout_ms": round(decision_timeout * 1000, 2),
                })
                raise ModelUnavailable(f"{self._label} model decision timed out") from None
            logger.warning("Course model request retry %s after %s; waiting %.1f seconds", attempt + 1, error, delay)
            await asyncio.sleep(delay)
        try:
            data = response.json()
            message = data["choices"][0]["message"]
            if not isinstance(message, dict) or message.get("role") != "assistant":
                raise ValueError
            content = message.get("content")
            if content is not None and not isinstance(content, str):
                raise ValueError
            calls = message.get("tool_calls")
            if calls is not None:
                if not isinstance(calls, list):
                    raise ValueError
                ids = set()
                for call in calls:
                    if not isinstance(call, dict) or call.get("type") != "function":
                        raise ValueError
                    call_id, function = call.get("id"), call.get("function")
                    if not isinstance(call_id, str) or not call_id or call_id in ids or not isinstance(function, dict):
                        raise ValueError
                    if not isinstance(function.get("name"), str) or not function["name"] or not isinstance(function.get("arguments"), str):
                        raise ValueError
                    ids.add(call_id)
            if "reasoning_content" in message and message["reasoning_content"] is not None and not isinstance(message["reasoning_content"], str):
                raise ValueError
            return {**message, "content": content}
        except (ValueError, TypeError, KeyError, IndexError):
            raise ModelError(f"{self._label} returned an invalid Chat Completions response") from None

    async def aclose(self) -> None:
        await self._client.aclose()


class CourseModel(ChatCompletionsModel):
    def __init__(self, base_url: str, model: str, api_key: str, *, timeout: float | None = None, decision_timeout: float | None = None):
        super().__init__(base_url, model, api_key, mode="course", timeout=timeout, decision_timeout=decision_timeout)

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> CourseModel:
        values = _env_values(PROJECT_ENV if env_file is None else env_file)
        return cls(*_required_settings(COURSE_SETTINGS, values), **_timeout_options(values))


class OpenCodeModel(ChatCompletionsModel):
    def __init__(self, base_url: str, model: str, api_key: str, *, timeout: float | None = None, decision_timeout: float | None = None):
        super().__init__(base_url, model, api_key, mode="opencode", timeout=timeout, decision_timeout=decision_timeout)
        self._standalone_session = uuid4().hex

    async def complete(self, messages: list[dict], tools: list[dict]) -> dict:
        return await self.complete_for_session(messages, tools, session_id=self._standalone_session)

    async def complete_for_session(self, messages: list[dict], tools: list[dict], *, session_id: str) -> dict:
        return await self._complete(messages, tools, headers={
            "User-Agent": "multi-agent-collaboration/1.0",
            "X-OpenCode-Session": f"ses_{uuid5(NAMESPACE_URL, session_id).hex}",
        })


async def complete_model(model, messages: list[dict], tools: list[dict], *, session_id: str) -> dict:
    complete_for_session = getattr(model, "complete_for_session", None)
    if complete_for_session is not None:
        return await complete_for_session(messages, tools, session_id=session_id)
    return await model.complete(messages, tools)


class MockModel:
    """Explicit offline substitute; it does not contact a model provider."""

    def __init__(self):
        self.identity = {"mode": "mock", "endpoint": None, "model": "offline-mock"}

    async def complete(self, messages: list[dict], tools: list[dict]) -> dict:
        if any(tool["function"]["name"] == "finish_team_setup" for tool in tools):
            return {"role": "assistant", "content": None, "tool_calls": [{
                "id": "offline-team-setup", "type": "function", "function": {
                    "name": "finish_team_setup",
                    "arguments": json.dumps({"role_id": None, "reason": "Offline mock uses the default Lead"}),
                },
            }]}
        return {"role": "assistant", "content": "离线模拟回复：未调用课程模型。"}

    async def aclose(self) -> None:
        pass


def load_model(env_file: Path | None = None, *, config: dict | None = None) -> ChatCompletionsModel | MockModel:
    """Read the selected provider and only its credentials; never fall back on errors."""
    env_file = PROJECT_ENV if env_file is None else env_file
    values = _env_values(env_file)
    configured = os.environ.get("COLLABORATION_MODEL_MODE", values.get("COLLABORATION_MODEL_MODE"))
    mode = "course" if configured is None else configured.strip()
    if mode == "mock":
        return MockModel()
    if mode != "course":
        raise ModelError("COLLABORATION_MODEL_MODE must be course or mock")
    provider, models = _provider_config(read_llm_config(env_file) if config is None else config)
    timeout = _timeout_options(values)
    if provider == "hkgai":
        return CourseModel(*_required_settings(COURSE_SETTINGS, values), **timeout)
    base_url, default_model, key_name = PROVIDER_SETTINGS[provider]
    api_key, = _required_settings((key_name,), values)
    selected_model = models.get(provider, default_model)
    if provider == "opencode":
        return OpenCodeModel(base_url, selected_model, api_key, **timeout)
    return ChatCompletionsModel(base_url, selected_model, api_key, mode=provider, **timeout)
