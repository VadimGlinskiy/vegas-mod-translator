"""OpenAI-compatible HTTP client for local loopback servers (P1.2, FR-09, T12, T16)."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from translator.cost import normalize_provider_usage
from translator.transport import loads_strict_json, protect_text, restore_text


class ProviderConfigError(ValueError):
    """Non-retryable configuration/argument error (CLI exit code 2)."""


class ProviderUnavailableError(ConnectionError):
    """Local server unreachable or returned fatal transport failure (CLI exit code 4)."""


class ProviderAuthOrModelError(RuntimeError):
    """Non-retryable 401/403/404/model error (stops immediately without retry loops)."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url, code, f'Redirect blocked in local mode ({newurl})', headers, fp
        )


def validate_local_base_url(base_url: str) -> str:
    parsed = urllib.parse.urlparse(base_url or '')
    host = (parsed.hostname or '').lower()
    if parsed.scheme not in ('http', 'https') or host not in ('127.0.0.1', 'localhost', '::1'):
        raise ProviderConfigError(f'local profile base_url must use a loopback address, got: {base_url!r}')
    return base_url.rstrip('/')


class OpenAICompatClient:
    """Minimal stdlib OpenAI-compatible client restricted to loopback in local mode."""

    def __init__(
        self,
        *,
        base_url: str,
        timeout_seconds: float = 300.0,
        max_http_retries: int = 2,
        local_only: bool = True,
        api_key: str | None = None,
    ):
        if local_only:
            self.base_url = validate_local_base_url(base_url)
            self._api_key = None
        else:
            parsed = urllib.parse.urlparse(base_url or '')
            if parsed.scheme.lower() != 'https' or not parsed.hostname:
                raise ProviderConfigError(f'Cloud base_url must use HTTPS, got: {base_url!r}')
            self.base_url = base_url.rstrip('/')
            self._api_key = api_key
        self.timeout_seconds = float(timeout_seconds)
        self.max_http_retries = int(max_http_retries)
        self.structured_output_supported = True
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())

    def _request_json(self, method: str, path: str, payload: dict[str, Any] | None = None) -> tuple[dict[str, Any], int]:
        url = self.base_url + path
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8') if payload is not None else None
        headers = {'Accept': 'application/json'}
        if self._api_key:
            headers['Authorization'] = f'Bearer {self._api_key}'
        if body is not None:
            headers['Content-Type'] = 'application/json'

        last_err: Exception | None = None
        for attempt in range(self.max_http_retries + 1):
            req = urllib.request.Request(url, data=body, headers=headers, method=method)
            t0 = time.monotonic()
            try:
                with self._opener.open(req, timeout=self.timeout_seconds) as resp:
                    raw = resp.read().decode('utf-8', errors='replace')
                    latency_ms = int((time.monotonic() - t0) * 1000)
                    return json.loads(raw), latency_ms
            except urllib.error.HTTPError as ex:
                err_body = ''
                try:
                    err_body = ex.read().decode('utf-8', errors='replace')[:400]
                except Exception:
                    pass
                code = ex.code
                if code in (301, 302, 303, 307, 308):
                    raise ProviderUnavailableError(f'Blocked redirect HTTP {code} from {url}') from ex
                if code in (401, 403):
                    raise ProviderAuthOrModelError(f'HTTP {code} authentication error from {url}: {err_body}') from ex
                if code == 404:
                    raise ProviderAuthOrModelError(f'HTTP 404 endpoint/model not found at {url}: {err_body}') from ex
                if code in (400, 422):
                    raise ValueError(f'HTTP {code} from {url}: {err_body}') from ex
                if code == 429 or 500 <= code < 600:
                    last_err = ex
                    if attempt < self.max_http_retries:
                        retry_after = ex.headers.get('Retry-After') if ex.headers else None
                        try:
                            delay = min(5.0, max(0.05, float(retry_after))) if retry_after else min(2.0, 0.25 * (attempt + 1))
                        except ValueError:
                            delay = 0.25 * (attempt + 1)
                        time.sleep(delay)
                        continue
                    raise ProviderUnavailableError(f'HTTP {code} from {url} after {attempt + 1} attempt(s): {err_body}') from ex
                raise ProviderUnavailableError(f'HTTP {code} from {url}: {err_body}') from ex
            except (urllib.error.URLError, OSError, TimeoutError, json.JSONDecodeError) as ex:
                last_err = ex
                if attempt < self.max_http_retries:
                    time.sleep(0.1 * (attempt + 1))
                    continue
                raise ProviderUnavailableError(f'Server unavailable at {url}: {ex}') from ex
        raise ProviderUnavailableError(f'Server unavailable at {url}: {last_err}')

    def list_models(self) -> list[dict[str, Any]]:
        data, _ = self._request_json('GET', '/models')
        items = data.get('data') if isinstance(data, dict) else None
        if not isinstance(items, list):
            return []
        models = []
        for item in items:
            if not isinstance(item, dict) or not item.get('id'):
                continue
            ctx = (
                item.get('context_length')
                or item.get('max_context_length')
                or item.get('n_ctx')
                or item.get('loaded_context_length')
            )
            models.append({
                'id': str(item['id']),
                'context_tokens': int(ctx) if isinstance(ctx, int) and ctx > 0 else None,
            })
        return models

    def resolve_model(self, configured_model: str) -> tuple[str, int | None]:
        models = self.list_models()
        if configured_model and configured_model != 'auto':
            for m in models:
                if m['id'] == configured_model:
                    return m['id'], m['context_tokens']
            return configured_model, None
        if len(models) == 1:
            return models[0]['id'], models[0]['context_tokens']
        if not models:
            raise ProviderConfigError('model=auto selected, but /models returned no loaded models.')
        ids = ', '.join(m['id'] for m in models[:10])
        raise ProviderConfigError(
            f'model=auto is ambiguous ({len(models)} models loaded: {ids}). Specify profiles.local.model explicitly.'
        )

    def chat_completion(
        self,
        *,
        model: str,
        system_prompt: str,
        user_payload: str,
        max_tokens: int,
        temperature: float = 0.2,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            'model': model,
            'messages': [
                {'role': 'system', 'content': system_prompt},
                {'role': 'user', 'content': user_payload},
            ],
            'temperature': temperature,
            'max_tokens': max_tokens,
        }
        if self.structured_output_supported:
            payload['response_format'] = {'type': 'json_object'}

        try:
            data, latency_ms = self._request_json('POST', '/chat/completions', payload)
        except ValueError as ex:
            if self.structured_output_supported and 'response_format' in str(ex).lower() or '400' in str(ex) or '422' in str(ex):
                self.structured_output_supported = False
                payload.pop('response_format', None)
                data, latency_ms = self._request_json('POST', '/chat/completions', payload)
            else:
                raise

        choices = data.get('choices') if isinstance(data, dict) else None
        if not isinstance(choices, list) or not choices:
            raise ProviderUnavailableError('Model response missing choices array')
        choice = choices[0]
        message = choice.get('message') if isinstance(choice, dict) else {}
        content = message.get('content') if isinstance(message, dict) else ''
        finish_reason = str(choice.get('finish_reason') or 'stop')
        usage = normalize_provider_usage(data.get('usage') if isinstance(data.get('usage'), dict) else None)
        return {
            'content': content if isinstance(content, str) else '',
            'finish_reason': finish_reason,
            'usage': usage,
            'latency_ms': latency_ms,
        }

    def run_synthetic_probe(self, model: str, max_tokens: int = 256) -> dict[str, Any]:
        """Single synthetic capability & format probe before sending any mod text (FR-03a, P1.2)."""
        sample_2, markers_2 = protect_text('Wait here for %d hours.')
        system_prompt = (
            'Translate ONLY targets to Russian. Preserve markers verbatim. '
            'Do not include context. Return ONLY a JSON object with exact keys "1" and "2".'
        )
        user_payload = json.dumps(
            {
                'terms': {'Imperial City': 'Имперский город'},
                'context': ['Where is the gate?'],
                'targets': {
                    '1': 'Do not enter the Imperial City.',
                    '2': sample_2,
                },
            },
            ensure_ascii=False,
        )
        resp = self.chat_completion(
            model=model,
            system_prompt=system_prompt,
            user_payload=user_payload,
            max_tokens=min(256, max_tokens),
            temperature=0.0,
        )
        if resp['finish_reason'] == 'length':
            raise ProviderConfigError('Synthetic probe truncated (finish_reason=length).')
        try:
            parsed = loads_strict_json(resp['content'], 'synthetic_probe')
        except (json.JSONDecodeError, ValueError) as ex:
            raise ProviderConfigError(f'Synthetic probe did not return valid JSON: {ex}') from ex
        if not isinstance(parsed, dict) or set(parsed.keys()) != {'1', '2'}:
            raise ProviderConfigError(
                f'Synthetic probe returned wrong keys: expected {{"1", "2"}}, got {sorted(parsed) if isinstance(parsed, dict) else type(parsed).__name__}'
            )
        if not all(isinstance(parsed[k], str) and parsed[k].strip() for k in ('1', '2')):
            raise ProviderConfigError('Synthetic probe returned empty translation value.')
        restored, errs = restore_text(parsed['2'], markers_2)
        if errs or restored is None or '%d' not in restored:
            raise ProviderConfigError(f'Synthetic probe failed marker preservation: {errs}')
        return {
            'ok': True,
            'structured_output_supported': self.structured_output_supported,
            'usage': resp['usage'],
            'latency_ms': resp['latency_ms'],
        }
