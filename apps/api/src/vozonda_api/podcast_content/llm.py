"""LLM access for the content layer.

Three states, kept apart everywhere (offline-first contract):

``simulated``
    No network. The caller passes a deterministic builder and the client uses
    it. The run report says "simulated"; this is not proof of model quality.

``local`` / ``external``
    A real OpenAI-compatible chat endpoint. Credentials come from an env var
    named by settings, never from code or the database. Known failures (429,
    5xx, connect errors) retry a limited number of times. A read timeout is an
    unknown outcome: the provider may have billed the request, so the client
    raises ``ProviderUnknown`` and does not retry.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable
from typing import Any, TypeVar

import httpx

from .config import ContentSettings
from .errors import ProviderError, ProviderUnknown, ValidationError
from .ids import stable_id

T = TypeVar("T")

_REPAIRABLE = (json.JSONDecodeError, ValidationError)


def extract_first_json(text: str) -> Any:
    """Return the first JSON value in a model answer, tolerating prose around it."""
    decoder = json.JSONDecoder()
    for idx, char in enumerate(text or ""):
        if char not in "[{":
            continue
        try:
            value, _end = decoder.raw_decode(text[idx:])
        except json.JSONDecodeError:
            continue
        return value
    raise ValidationError("model answer has no JSON value")


def should_retry_status(status: int) -> bool:
    """Known transient failures retry; 4xx (except 429) and unknown do not."""
    return status == 429 or status >= 500


class LLMClient:
    """JSON-mode chat client with deterministic simulation support."""

    def __init__(
        self,
        settings: ContentSettings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Any] | None = None,
        store: Any = None,
        run_id: str | None = None,
    ) -> None:
        self.settings = settings
        self._transport = transport
        self._sleep = sleep or asyncio.sleep
        self._store = store
        self._run_id = run_id
        self.calls = 0
        self.simulated_calls = 0

    @property
    def simulated(self) -> bool:
        return self.settings.llm_state == "simulated"

    async def call_json(
        self,
        *,
        task: str,
        prompt: str,
        system: str,
        validate: Callable[[Any], T],
        fallback: Callable[[], Any] | None = None,
    ) -> T:
        """Return validated JSON; never silently accept an empty answer."""
        if self.simulated:
            if fallback is None:
                raise ValidationError(f"task {task} needs a simulated fallback")
            self.simulated_calls += 1
            return validate(fallback())

        self.calls += 1
        payload_raw = await self._request(task, prompt, system)
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                return validate(extract_first_json(payload_raw))
            except _REPAIRABLE as exc:
                last_error = exc
                if attempt == 0:
                    payload_raw = await self._request(
                        task,
                        prompt + "\nReturn valid JSON only. Your previous answer was invalid.",
                        system,
                        retry_invalid=True,
                    )
        raise ValidationError(f"task {task} returned invalid JSON: {last_error}")

    async def _request(
        self,
        task: str,
        prompt: str,
        system: str,
        *,
        retry_invalid: bool = False,
    ) -> str:
        base = (self.settings.llm_base or os.environ.get("VOZONDA_CONTENT_LLM_BASE") or "").strip()
        model = (self.settings.llm_model or os.environ.get("VOZONDA_CONTENT_LLM_MODEL") or "").strip()
        key_env = (
            self.settings.llm_key_env or os.environ.get("VOZONDA_CONTENT_LLM_KEY_ENV") or ""
        ).strip()
        if not base or not model:
            raise ProviderError(
                "content LLM state is external/local, but VOZONDA_CONTENT_LLM_BASE or "
                "VOZONDA_CONTENT_LLM_MODEL is empty"
            )
        key = os.environ.get(key_env, "") if key_env else ""
        request_id = stable_id("REQ", task, base, model, prompt, system, width=16)
        if self._store is not None and self._run_id:
            cached = self._store.response_for_request(request_id)
            if cached is not None:
                return cached
        if (self._store is not None and self._run_id
                and not self._store.reserve_request(request_id, self._run_id, task)):
            # Another worker can finish between our cache read and reservation.
            cached = self._store.response_for_request(request_id)
            if cached is not None:
                return cached
            raise ProviderUnknown(
                f"task {task}: request {request_id} is pending, UNKNOWN, or done without a saved answer; "
                "confirm it with the provider before sending it again"
            )
        # Gateway extra headers (client identity, tenant hints) come from settings;
        # the credential itself is always set here and never read from them.
        headers = dict(self.settings.llm_headers)
        if key:
            headers["Authorization"] = f"Bearer {key}"
        headers["Idempotency-Key"] = request_id
        body = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.2,
            "max_tokens": self.settings.llm_max_tokens,
            "response_format": {"type": "json_object"},
        }
        attempts = 1 if retry_invalid else max(1, self.settings.llm_retries + 1)
        url = f"{base.rstrip('/')}/chat/completions"

        async with httpx.AsyncClient(
            timeout=self.settings.llm_timeout_s, transport=self._transport
        ) as client:
            for attempt in range(attempts):
                try:
                    response = await client.post(url, json=body, headers=headers)
                except asyncio.CancelledError:
                    self._record_request(request_id, task, "UNKNOWN")
                    raise
                except (httpx.ReadTimeout, httpx.ReadError, httpx.WriteTimeout,
                        httpx.WriteError, httpx.RemoteProtocolError) as exc:
                    self._record_request(request_id, task, "UNKNOWN")
                    raise ProviderUnknown(
                        f"task {task}: {type(exc).__name__}, outcome unknown; not retried"
                    ) from exc
                except httpx.HTTPError as exc:
                    if attempt + 1 >= attempts:
                        self._record_request(request_id, task, "failed")
                        raise ProviderError(f"task {task}: {exc}") from exc
                    await self._sleep(min(2.0 * (attempt + 1), 10.0))
                    continue
                if response.status_code == 200:
                    try:
                        data = response.json()
                        content = data["choices"][0]["message"]["content"]
                        if not isinstance(content, str) or not content.strip():
                            raise ValueError("missing textual content")
                    except (KeyError, IndexError, TypeError, ValueError) as exc:
                        self._record_request(request_id, task, "failed")
                        raise ProviderError(
                            f"task {task}: provider returned an unexpected body or empty text content"
                        ) from exc
                    if self._store is not None and self._run_id:
                        self._store.complete_request(request_id, content)
                    return content
                if should_retry_status(response.status_code) and attempt + 1 < attempts:
                    await self._sleep(min(2.0 * (attempt + 1), 10.0))
                    continue
                self._record_request(request_id, task, "failed")
                detail = response.text[:400].replace("\n", " ")
                raise ProviderError(
                    f"task {task}: provider answered HTTP {response.status_code}: {detail}"
                )
        raise ProviderError(f"task {task}: no answer after retries")

    def _record_request(self, request_id: str, task: str, status: str) -> None:
        if self._store is None or not self._run_id:
            return
        self._store.record_request(request_id, self._run_id, task, status)


def speaker_names(settings: ContentSettings) -> list[str]:
    """Single speaker is the default; dialogue only when configured."""
    if (settings.speaker_mode or "single").lower() in ("dialog", "multi", "two"):
        return ["a", "b"]
    return ["solo"]
