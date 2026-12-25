"""Cloud/local config validation, Decimal pricing normalization, and cost helpers (P2.1, FR-09)."""
from __future__ import annotations

import os
import re
import sqlite3
import time
import urllib.parse
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

_DATE_PAT = re.compile(r'^\d{4}-\d{2}-\d{2}$')

_ALLOWED_TOP_KEYS = {'schema_version', 'profiles', 'budget', 'batch', 'quality', 'reuse', 'transport'}
_ALLOWED_LOCAL_KEYS = {
    'base_url', 'model', 'context_tokens', 'max_output_tokens',
    'temperature', 'parallel', 'timeout_seconds', 'pricing',
}
_ALLOWED_CLOUD_KEYS = {
    'base_url', 'model', 'api_key_env', 'context_tokens', 'max_output_tokens',
    'temperature', 'parallel', 'timeout_seconds', 'pricing', 'pricing_date',
}
_ALLOWED_PRICING_KEYS = {'input', 'cached_input', 'output', 'reasoning', 'fee_per_request_usd', 'date'}
_ALLOWED_BUDGET_KEYS = {'allow_cloud', 'max_cost_usd'}
_ALLOWED_BATCH_KEYS = {'reserve_tokens', 'max_rows', 'prompt_tokens', 'prompt_overhead_tokens'}
_ALLOWED_QUALITY_KEYS = {'max_repair_attempts', 'sample_percent'}
_ALLOWED_REUSE_KEYS = {'templates', 'fuzzy_hints'}


def _reject_unknown_keys(obj: dict[str, Any], allowed: set[str], section: str) -> None:
    unknown = sorted(set(obj.keys()) - allowed)
    if unknown:
        raise ValueError(f'Unknown configuration parameter(s) in {section}: {", ".join(unknown)}')


def _parse_nonneg_decimal(value: Any, field: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f'{field} must be a non-negative decimal number')
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as ex:
        raise ValueError(f'{field} must be a non-negative decimal number') from ex
    if not dec.is_finite() or dec < 0:
        raise ValueError(f'{field} must be a non-negative finite decimal number')
    return dec


def validate_cloud_profile(
    profile: dict[str, Any],
    *,
    require_api_key: bool = False,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Validate a cloud profile (P2.1, section 3.1, FR-09).

    Enforces:
    - HTTPS base_url with non-empty host
    - explicit non-empty model (not 'auto')
    - api_key_env (never hardcoded api_key)
    - context_tokens >= 4096 and 0 < max_output_tokens < context_tokens
    - mandatory Decimal pricing rates (input, output) + pricing date (YYYY-MM-DD);
      cached_input defaults to input when omitted.
    """
    if not isinstance(profile, dict):
        raise ValueError('profiles.cloud must be a JSON object')
    if 'api_key' in profile:
        raise ValueError('profiles.cloud must use api_key_env, never store a literal api_key in config')
    _reject_unknown_keys(profile, _ALLOWED_CLOUD_KEYS, 'profiles.cloud')

    base_url = str(profile.get('base_url') or '').strip()
    parsed = urllib.parse.urlparse(base_url)
    if parsed.scheme.lower() != 'https' or not parsed.hostname:
        raise ValueError(f'profiles.cloud.base_url must use HTTPS with a valid host, got: {base_url!r}')

    model = str(profile.get('model') or '').strip()
    if not model or model.lower() == 'auto':
        raise ValueError('profiles.cloud.model must be an explicit model identifier (not empty or "auto")')

    api_key_env = str(profile.get('api_key_env') or '').strip()
    if not api_key_env or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', api_key_env):
        raise ValueError(f'profiles.cloud.api_key_env must be a valid environment variable name, got: {api_key_env!r}')

    api_key_value = None
    if require_api_key:
        environ = env if env is not None else os.environ
        api_key_value = str(environ.get(api_key_env) or '').strip()
        if not api_key_value:
            raise ValueError(f'Cloud API key environment variable {api_key_env!r} is missing or empty')

    try:
        context_tokens = int(profile['context_tokens'])
        max_output_tokens = int(profile['max_output_tokens'])
    except (KeyError, TypeError, ValueError) as ex:
        raise ValueError('profiles.cloud requires integer context_tokens and max_output_tokens') from ex
    if context_tokens < 4096:
        raise ValueError(f'profiles.cloud.context_tokens must be >= 4096, got {context_tokens}')
    if max_output_tokens <= 0 or max_output_tokens >= context_tokens:
        raise ValueError('profiles.cloud.max_output_tokens must be > 0 and < context_tokens')

    pricing = profile.get('pricing')
    if not isinstance(pricing, dict):
        raise ValueError('Paid cloud calls are prohibited without profiles.cloud.pricing rates (input, output, date)')
    _reject_unknown_keys(pricing, _ALLOWED_PRICING_KEYS, 'profiles.cloud.pricing')
    if 'input' not in pricing or 'output' not in pricing:
        raise ValueError('Paid cloud calls are prohibited without mandatory pricing.input and pricing.output rates')

    input_rate = _parse_nonneg_decimal(pricing['input'], 'profiles.cloud.pricing.input')
    output_rate = _parse_nonneg_decimal(pricing['output'], 'profiles.cloud.pricing.output')
    cached_rate = (
        _parse_nonneg_decimal(pricing['cached_input'], 'profiles.cloud.pricing.cached_input')
        if pricing.get('cached_input') is not None
        else input_rate
    )
    reasoning_rate = (
        _parse_nonneg_decimal(pricing['reasoning'], 'profiles.cloud.pricing.reasoning')
        if pricing.get('reasoning') is not None
        else output_rate
    )
    fee_per_req = (
        _parse_nonneg_decimal(pricing['fee_per_request_usd'], 'profiles.cloud.pricing.fee_per_request_usd')
        if pricing.get('fee_per_request_usd') is not None
        else Decimal('0')
    )

    pricing_date = str(pricing.get('date') or profile.get('pricing_date') or '').strip()
    if not _DATE_PAT.fullmatch(pricing_date):
        raise ValueError(
            f'profiles.cloud.pricing.date (YYYY-MM-DD) is required for paid cloud calls, got: {pricing_date!r}'
        )

    return {
        'base_url': base_url.rstrip('/'),
        'model': model,
        'api_key_env': api_key_env,
        'api_key': api_key_value,
        'context_tokens': context_tokens,
        'max_output_tokens': max_output_tokens,
        'temperature': float(profile.get('temperature', 0.2)),
        'parallel': int(profile.get('parallel', 1)),
        'timeout_seconds': float(profile.get('timeout_seconds', 300)),
        'pricing': {
            'input': input_rate,
            'cached_input': cached_rate,
            'output': output_rate,
            'reasoning': reasoning_rate,
            'fee_per_request_usd': fee_per_req,
            'date': pricing_date,
        },
    }


def validate_config_schema(
    loaded: dict[str, Any],
    *,
    require_cloud: bool = False,
    require_cloud_api_key: bool = False,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Validate full config JSON including unknown-key rejection and optional cloud profile."""
    if not isinstance(loaded, dict) or loaded.get('schema_version') != 1:
        raise ValueError('Config must be a JSON object with schema_version=1')
    _reject_unknown_keys(loaded, _ALLOWED_TOP_KEYS, 'config')

    profiles = loaded.get('profiles')
    if not isinstance(profiles, dict):
        raise ValueError('Config requires object section profiles')
    _reject_unknown_keys(profiles, {'local', 'cloud'}, 'profiles')
    if 'local' in profiles:
        if not isinstance(profiles['local'], dict):
            raise ValueError('profiles.local must be a JSON object')
        _reject_unknown_keys(profiles['local'], _ALLOWED_LOCAL_KEYS, 'profiles.local')
        if isinstance(profiles['local'].get('pricing'), dict):
            _reject_unknown_keys(profiles['local']['pricing'], _ALLOWED_PRICING_KEYS, 'profiles.local.pricing')

    if 'budget' in loaded:
        if not isinstance(loaded['budget'], dict):
            raise ValueError('budget must be a JSON object')
        _reject_unknown_keys(loaded['budget'], _ALLOWED_BUDGET_KEYS, 'budget')
    if 'batch' in loaded:
        if not isinstance(loaded['batch'], dict):
            raise ValueError('batch must be a JSON object')
        _reject_unknown_keys(loaded['batch'], _ALLOWED_BATCH_KEYS, 'batch')
    if 'quality' in loaded:
        if not isinstance(loaded['quality'], dict):
            raise ValueError('quality must be a JSON object')
        _reject_unknown_keys(loaded['quality'], _ALLOWED_QUALITY_KEYS, 'quality')
    if 'reuse' in loaded:
        if not isinstance(loaded['reuse'], dict):
            raise ValueError('reuse must be a JSON object')
        _reject_unknown_keys(loaded['reuse'], _ALLOWED_REUSE_KEYS, 'reuse')
    if 'transport' in loaded and loaded['transport'] not in ('json', 'compact'):
        raise ValueError(f"Unsupported transport {loaded['transport']!r}; expected 'json' or 'compact'")

    cloud_validated = None
    if 'cloud' in profiles:
        cloud_validated = validate_cloud_profile(
            profiles['cloud'],
            require_api_key=require_cloud_api_key,
            env=env,
        )
    elif require_cloud:
        raise ValueError('Cloud or hybrid mode requires a valid profiles.cloud section in config')

    return {'cloud': cloud_validated}


_ONE_MILLION = Decimal('1000000')


def normalize_provider_usage(raw_usage: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize provider-specific token usage payloads into a canonical structure (P2.2, FR-09).

    Returns:
      - input_tokens: total prompt/input tokens INCLUDING cached_input_tokens
      - cached_input_tokens: subset of input_tokens served from cache (0 <= K <= I)
      - output_tokens: completion/output tokens
      - reasoning_tokens: reported reasoning tokens (informational)
      - billable_extra_reasoning_tokens: reasoning tokens NOT already included in output_tokens
      - reliable: True when provider returned explicit token counts
    """
    if not isinstance(raw_usage, dict) or not raw_usage:
        return {
            'input_tokens': 0,
            'cached_input_tokens': 0,
            'output_tokens': 0,
            'reasoning_tokens': 0,
            'billable_extra_reasoning_tokens': 0,
            'reliable': False,
        }

    prompt_details = raw_usage.get('prompt_tokens_details') if isinstance(raw_usage.get('prompt_tokens_details'), dict) else {}
    completion_details = raw_usage.get('completion_tokens_details') if isinstance(raw_usage.get('completion_tokens_details'), dict) else {}

    has_prompt = raw_usage.get('prompt_tokens') is not None
    has_input = raw_usage.get('input_tokens') is not None
    has_output = (
        raw_usage.get('completion_tokens') is not None
        or raw_usage.get('output_tokens') is not None
    )
    reliable = (has_prompt or has_input) and has_output

    if has_prompt:
        input_tokens = max(0, int(raw_usage.get('prompt_tokens') or 0))
        cached_tokens = max(
            0,
            int(
                prompt_details.get('cached_tokens')
                or raw_usage.get('cached_input_tokens')
                or raw_usage.get('prompt_cache_hit_tokens')
                or 0
            ),
        )
    elif has_input:
        base_in = max(0, int(raw_usage.get('input_tokens') or 0))
        if raw_usage.get('cache_read_input_tokens') is not None:
            # Anthropic-style: input_tokens excludes cache_read_input_tokens
            cached_tokens = max(0, int(raw_usage.get('cache_read_input_tokens') or 0))
            input_tokens = base_in + cached_tokens
        else:
            input_tokens = base_in
            cached_tokens = max(
                0,
                int(
                    prompt_details.get('cached_tokens')
                    or raw_usage.get('cached_input_tokens')
                    or 0
                ),
            )
    else:
        input_tokens = 0
        cached_tokens = 0

    if cached_tokens > input_tokens:
        cached_tokens = input_tokens

    output_tokens = max(
        0,
        int(
            raw_usage.get('completion_tokens')
            if raw_usage.get('completion_tokens') is not None
            else (raw_usage.get('output_tokens') or 0)
        ),
    )

    # OpenAI puts reasoning_tokens inside completion_tokens_details (already included in completion_tokens).
    # Providers that bill reasoning separately either set reasoning_included_in_output=False or report thoughts_token_count.
    if completion_details.get('reasoning_tokens') is not None:
        reasoning_tokens = max(0, int(completion_details.get('reasoning_tokens') or 0))
        extra_reasoning = 0 if raw_usage.get('reasoning_included_in_output', True) else reasoning_tokens
    elif raw_usage.get('thoughts_token_count') is not None:
        reasoning_tokens = max(0, int(raw_usage.get('thoughts_token_count') or 0))
        extra_reasoning = reasoning_tokens
    elif raw_usage.get('reasoning_tokens') is not None:
        reasoning_tokens = max(0, int(raw_usage.get('reasoning_tokens') or 0))
        extra_reasoning = 0 if raw_usage.get('reasoning_included_in_output', True) else reasoning_tokens
    else:
        reasoning_tokens = 0
        extra_reasoning = 0

    return {
        'input_tokens': input_tokens,
        'cached_input_tokens': cached_tokens,
        'output_tokens': output_tokens,
        'reasoning_tokens': reasoning_tokens,
        'billable_extra_reasoning_tokens': extra_reasoning,
        'reliable': reliable,
    }


def calculate_call_cost(
    raw_usage: dict[str, Any] | None,
    pricing: dict[str, Any],
    *,
    fallback_input_tokens: int = 0,
    fallback_output_tokens: int = 0,
) -> dict[str, Any]:
    """Calculate exact Decimal USD cost for one call per FR-09 / T14.

    Formula:
      ((I - K) * P_input + K * P_cached + O * P_output + R_extra * P_reasoning) / 1_000_000 + fee
    """
    usage = (
        raw_usage
        if isinstance(raw_usage, dict) and 'reliable' in raw_usage and 'billable_extra_reasoning_tokens' in raw_usage
        else normalize_provider_usage(raw_usage)
    )
    estimated = not usage['reliable']
    if estimated:
        total_in = max(0, int(fallback_input_tokens))
        cached_in = 0
        total_out = max(0, int(fallback_output_tokens))
        extra_reasoning = 0
    else:
        total_in = usage['input_tokens']
        cached_in = usage['cached_input_tokens']
        total_out = usage['output_tokens']
        extra_reasoning = usage['billable_extra_reasoning_tokens']

    p_input = _parse_nonneg_decimal(pricing['input'], 'pricing.input')
    p_output = _parse_nonneg_decimal(pricing['output'], 'pricing.output')
    p_cached = (
        _parse_nonneg_decimal(pricing['cached_input'], 'pricing.cached_input')
        if pricing.get('cached_input') is not None
        else p_input
    )
    p_reasoning = (
        _parse_nonneg_decimal(pricing['reasoning'], 'pricing.reasoning')
        if pricing.get('reasoning') is not None
        else p_output
    )
    fee_usd = (
        _parse_nonneg_decimal(pricing['fee_per_request_usd'], 'pricing.fee_per_request_usd')
        if pricing.get('fee_per_request_usd') is not None
        else Decimal('0')
    )

    uncached_in = total_in - cached_in
    input_cost = (Decimal(uncached_in) * p_input) / _ONE_MILLION
    cached_cost = (Decimal(cached_in) * p_cached) / _ONE_MILLION
    output_cost = (Decimal(total_out) * p_output) / _ONE_MILLION
    reasoning_cost = (Decimal(extra_reasoning) * p_reasoning) / _ONE_MILLION
    total_cost = input_cost + cached_cost + output_cost + reasoning_cost + fee_usd

    return {
        'cost_usd': total_cost,
        'input_cost_usd': input_cost,
        'cached_cost_usd': cached_cost,
        'output_cost_usd': output_cost,
        'reasoning_cost_usd': reasoning_cost,
        'fee_usd': fee_usd,
        'estimated': estimated,
        'usage': {
            **usage,
            'input_tokens': total_in,
            'cached_input_tokens': cached_in,
            'output_tokens': total_out,
            'billable_extra_reasoning_tokens': extra_reasoning,
        },
    }


class BudgetExceededError(RuntimeError):
    """Raised before sending a paid call when spent + reserved + new_reserve > limit (CLI exit code 5)."""


def upper_bound_call_cost(
    max_input_tokens: int,
    max_output_tokens: int,
    pricing: dict[str, Any],
) -> Decimal:
    """Upper-bound USD cost assuming ZERO cache discount, full max_output_tokens, and fees (P2.3, FR-09)."""
    p_input = _parse_nonneg_decimal(pricing['input'], 'pricing.input')
    p_output = _parse_nonneg_decimal(pricing['output'], 'pricing.output')
    fee_usd = (
        _parse_nonneg_decimal(pricing['fee_per_request_usd'], 'pricing.fee_per_request_usd')
        if pricing.get('fee_per_request_usd') is not None
        else Decimal('0')
    )
    return (
        (Decimal(max(0, int(max_input_tokens))) * p_input) / _ONE_MILLION
        + (Decimal(max(0, int(max_output_tokens))) * p_output) / _ONE_MILLION
        + fee_usd
    )


def resolve_effective_budget(config_budget: dict[str, Any] | None, cli_max_cost_usd: Decimal | None) -> tuple[bool, Decimal]:
    """Return `(allow_cloud, effective_max_cost_usd)` applying the stricter limit when both are set."""
    cfg = config_budget if isinstance(config_budget, dict) else {}
    allow_cloud = bool(cfg.get('allow_cloud', False))
    cfg_limit = _parse_nonneg_decimal(cfg.get('max_cost_usd', 0), 'budget.max_cost_usd')
    if cli_max_cost_usd is not None:
        effective = min(cfg_limit, cli_max_cost_usd) if cfg_limit > 0 else cli_max_cost_usd
    else:
        effective = cfg_limit
    return allow_cloud, effective


class BudgetLedger:
    """SQLite-persisted budget & reservation ledger under `<work>/state/project.sqlite` (P2.3, T13, T14)."""

    def __init__(self, work_dir: Path):
        self.db_path = work_dir.resolve() / 'state' / 'project.sqlite'
        self._init_table()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA journal_mode=WAL')
        return conn

    def _init_table(self) -> None:
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    '''
                    CREATE TABLE IF NOT EXISTS budget_reservations (
                        request_id TEXT PRIMARY KEY,
                        profile TEXT NOT NULL,
                        stage TEXT NOT NULL,
                        reserved_usd TEXT NOT NULL,
                        actual_usd TEXT,
                        status TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        settled_at TEXT
                    )
                    '''
                )
        finally:
            conn.close()

    def totals(self) -> dict[str, Any]:
        conn = self._connect()
        try:
            rows = conn.execute(
                'SELECT profile, stage, reserved_usd, actual_usd, status FROM budget_reservations'
            ).fetchall()
        finally:
            conn.close()
        spent = Decimal('0')
        held = Decimal('0')
        held_timeout_count = 0
        by_profile: dict[str, Decimal] = {}
        by_stage: dict[str, Decimal] = {}
        for row in rows:
            st = row['status']
            if st == 'settled' and row['actual_usd'] is not None:
                amt = Decimal(row['actual_usd'])
                spent += amt
                by_profile[row['profile']] = by_profile.get(row['profile'], Decimal('0')) + amt
                by_stage[row['stage']] = by_stage.get(row['stage'], Decimal('0')) + amt
            elif st in ('reserved', 'held_timeout'):
                amt = Decimal(row['reserved_usd'])
                held += amt
                if st == 'held_timeout':
                    held_timeout_count += 1
        return {
            'spent_usd': spent,
            'held_reserved_usd': held,
            'committed_usd': spent + held,
            'held_timeout_count': held_timeout_count,
            'by_profile': {k: format(v, 'f') for k, v in sorted(by_profile.items())},
            'by_stage': {k: format(v, 'f') for k, v in sorted(by_stage.items())},
        }

    def reserve(
        self,
        *,
        request_id: str,
        profile: str,
        stage: str,
        reserve_usd: Decimal,
        limit_usd: Decimal,
    ) -> Decimal:
        now = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        conn = self._connect()
        try:
            with conn:
                rows = conn.execute('SELECT reserved_usd, actual_usd, status FROM budget_reservations').fetchall()
                committed = Decimal('0')
                for row in rows:
                    if row['status'] == 'settled' and row['actual_usd'] is not None:
                        committed += Decimal(row['actual_usd'])
                    elif row['status'] in ('reserved', 'held_timeout'):
                        committed += Decimal(row['reserved_usd'])
                if committed + reserve_usd > limit_usd:
                    raise BudgetExceededError(
                        f'Budget limit exceeded: committed={format(committed, "f")} USD + '
                        f'reserve={format(reserve_usd, "f")} USD > limit={format(limit_usd, "f")} USD'
                    )
                conn.execute(
                    '''
                    INSERT INTO budget_reservations (
                        request_id, profile, stage, reserved_usd, actual_usd, status, created_at, settled_at
                    ) VALUES (?, ?, ?, ?, NULL, 'reserved', ?, NULL)
                    ''',
                    (request_id, profile, stage, format(reserve_usd, 'f'), now),
                )
                return committed + reserve_usd
        finally:
            conn.close()

    def settle(self, request_id: str, actual_usd: Decimal) -> None:
        now = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    "UPDATE budget_reservations SET actual_usd = ?, status = 'settled', settled_at = ? WHERE request_id = ?",
                    (format(actual_usd, 'f'), now, request_id),
                )
        finally:
            conn.close()

    def hold_timeout(self, request_id: str) -> None:
        """Retain reservation after a timeout with unknown provider billing (FR-09, T14)."""
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    "UPDATE budget_reservations SET status = 'held_timeout' WHERE request_id = ? AND status = 'reserved'",
                    (request_id,),
                )
        finally:
            conn.close()

    def release(self, request_id: str) -> None:
        """Release reservation only when request definitely did NOT reach provider or was rejected pre-billing."""
        now = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    "UPDATE budget_reservations SET actual_usd = '0', status = 'released', settled_at = ? WHERE request_id = ?",
                    (now, request_id),
                )
        finally:
            conn.close()
