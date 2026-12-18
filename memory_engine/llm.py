"""Stateless LLM worker CLI (models, pipe, ask, search, map) for token-saving workflows."""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
import shutil
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from typing import Any
import urllib.error
import urllib.request

from .argparse_help import HelpfulArgumentParser

DEFAULT_RAW_DIR = Path("/tmp/myself-llm")
DEFAULT_THRESHOLD_LINES = 200
DEFAULT_THRESHOLD_BYTES = 8192
MAX_CHUNK_BYTES = 1_200_000
DEFAULT_OVERLAP_LINES = 40
DEFAULT_TIMEOUT = 90
DEFAULT_CONTEXT_TOKENS = 32_768
DEFAULT_MAX_OUTPUT_TOKENS = 8_192
BYTES_PER_TOKEN = 3
PROMPT_OVERHEAD_TOKENS = 2_048
API_KEY_CMD_TIMEOUT = 15
RAW_RETENTION_SECONDS = 86_400
USER_AGENT = "myself-llm/2.0"
MAX_IMAGE_BYTES = 20 * 1024 * 1024
PIPE_HEAD_LINES = 10
PIPE_MATCH_LINES = 30
PIPE_TAIL_LINES = 40
PIPE_LINE_CHARS = 200
PIPE_DEFAULT_PATTERN = re.compile(
    r"\b(?:errors?|fail(?:ed|ure|ures|s)?|fatal|exception|traceback|panic|warn(?:ing|ings)?|assert(?:ion)?)\b",
    re.IGNORECASE,
)
SEARCH_MAX_CANDIDATE_BYTES = 200_000
SEARCH_RG_MAX_COUNT = 50
SEARCH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "locations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "start": {"type": "integer"},
                    "end": {"type": "integer"},
                    "why": {"type": "string"},
                },
                "required": ["path", "start", "end", "why"],
            },
        }
    },
    "required": ["locations"],
}
ASK_BRIEF_SUFFIX = (
    "\n\nAnswer as briefly as the question allows. End with one line "
    "`Sources: <path>:L<start>-L<end>, ...` listing the ranges the answer relies on."
)

CONFIG_EXAMPLE = """default_provider = "local"

[providers.local]
base_url = "http://127.0.0.1:11434/v1"   # Ollama; llama.cpp :8080/v1, vLLM :8000/v1
timeout = 600
default_model = "qwen"

[providers.local.models.qwen]
id = "qwen3:8b"
context_tokens = 32768   # match server num_ctx (Ollama silently truncates prompts)
max_output_tokens = 8192

[providers.cloud]
base_url = "https://api.example.com/v1"
api_key_env = "EXAMPLE_API_KEY"   # or api_key_cmd = "pass show llm/example"
"""

_IMAGE_MIMES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

_SLICE_RE = re.compile(r"^(.*):(\d+)-(\d+)$")
_FILE_SPAN_RE = re.compile(r"^=== FILE: (.+) \(lines (\d+)\.\.(\d+) of \d+\) ===$", re.MULTILINE)
_CITE_RE = re.compile(r"([^\s`'\"()\[\],;]+):L(\d+)(?:\s*[-\u2013]\s*L?(\d+))?")
_FENCE_RE = re.compile(r"^```(?:json)?\s*\n?(.*?)\n?```$", re.DOTALL | re.IGNORECASE)
_EMBEDDED_FENCE_RE = re.compile(r"```(?:json)?\s*\n?(.*?)\n?```", re.DOTALL | re.IGNORECASE)
_TRANSIENT_HTTP = {429, 500, 502, 503, 504}


class LlmError(RuntimeError):
    """Sanitized operational error for the LLM worker."""


@dataclass(frozen=True)
class LlmConfig:
    api_key: str = field(repr=False)
    base_url: str
    model: str
    provider_id: str
    context_tokens: int = DEFAULT_CONTEXT_TOKENS
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS
    reasoning_efforts: tuple[str, ...] = ()
    timeout: int = DEFAULT_TIMEOUT


def _sanitize_error(text: str, secret: str | None) -> str:
    if secret and secret in text:
        return text.replace(secret, "<REDACTED>")
    return text


def config_path() -> Path:
    from .brand import env_get
    from .filesystem import config_dir

    override = env_get("LLM_CONFIG")
    if override:
        return Path(override).expanduser()
    primary = config_dir() / "llm.toml"
    if primary.is_file():
        return primary
    base = Path(os.environ.get("XDG_CONFIG_HOME", "").strip() or str(Path.home() / ".config")).expanduser()
    for alt_name in ("tymis", "myself"):
        alt = base / alt_name / "llm.toml"
        if alt.is_file():
            return alt
    return primary


def is_configured() -> bool:
    from .brand import env_get

    return bool(env_get("LLM_BASE_URL")) or config_path().is_file()


def _load_config_file(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as handle:
            raw = tomllib.load(handle)
    except FileNotFoundError:
        raise LlmError(
            f"LLM worker is not configured: create {path} (or set MYSELF_LLM_BASE_URL + MYSELF_LLM_MODEL).\n"
            f"Example:\n{CONFIG_EXAMPLE}"
        ) from None
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise LlmError(f"Failed to read {path}: {exc}") from None
    providers = raw.get("providers")
    if not isinstance(providers, dict) or not providers or not all(isinstance(v, dict) for v in providers.values()):
        raise LlmError(f"{path} must contain at least one [providers.<name>] table")
    return raw


_KEY_CACHE: dict[str, str] = {}
_KEY_LOCK = threading.Lock()


def _run_api_key_cmd(cmd: str, provider: str) -> str:
    with _KEY_LOCK:
        if cmd in _KEY_CACHE:
            return _KEY_CACHE[cmd]
        try:
            proc = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=API_KEY_CMD_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise LlmError(f"api_key_cmd for provider '{provider}' failed to run ({exc.__class__.__name__})") from None
        key = proc.stdout.strip()
        if proc.returncode != 0 or not key:
            raise LlmError(f"api_key_cmd for provider '{provider}' failed (exit {proc.returncode}, stdout {'non-empty' if key else 'empty'})")
        _KEY_CACHE[cmd] = key
        return key


def _provider_api_key(name: str, prov: dict[str, Any]) -> str:
    env_name = prov.get("api_key_env")
    if isinstance(env_name, str) and env_name.strip():
        value = os.environ.get(env_name.strip(), "").strip()
        if value:
            return value
    cmd = prov.get("api_key_cmd")
    if isinstance(cmd, str) and cmd.strip():
        return _run_api_key_cmd(cmd.strip(), name)
    return ""


def _model_entries(prov: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    models = prov.get("models")
    if not isinstance(models, dict):
        return []
    return [(str(key), entry if isinstance(entry, dict) else {}) for key, entry in models.items()]


def _match_model(prov: dict[str, Any], requested: str) -> tuple[str, dict[str, Any]] | None:
    low = requested.lower()
    for key, entry in _model_entries(prov):
        model_id = str(entry.get("id") or key)
        aliases = [a for a in entry.get("aliases", []) if isinstance(a, str)]
        if any(name.lower() == low for name in (key, model_id, *aliases)):
            return model_id, entry
    return None


def _positive_int(value: Any, default: int) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else default


def resolve_config(*, provider_id: str | None = None, model: str | None = None) -> LlmConfig:
    from .brand import env_get

    requested = (model or env_get("LLM_MODEL") or "").strip() or None
    env_base = env_get("LLM_BASE_URL")
    if env_base and not provider_id:
        if not requested:
            raise LlmError("TYMIS_LLM_BASE_URL / MYSELF_LLM_BASE_URL requires LLM_MODEL or -m/--model")
        return LlmConfig(
            api_key=env_get("LLM_API_KEY"),
            base_url=env_base.rstrip("/"),
            model=requested,
            provider_id="env",
        )

    path = config_path()
    raw = _load_config_file(path)
    providers: dict[str, dict[str, Any]] = raw["providers"]
    if provider_id:
        if provider_id not in providers:
            raise LlmError(f"Provider '{provider_id}' not found in {path}; available: {', '.join(providers)}")
        order = [provider_id]
    else:
        default = raw.get("default_provider")
        order = ([default] if default in providers else []) + [n for n in providers if n != default]

    name = order[0]
    if requested:
        for candidate in order:
            hit = _match_model(providers[candidate], requested)
            if hit:
                name = candidate
                break
        model_id, entry = hit or (requested, {})
    else:
        prov = providers[name]
        default_model = prov.get("default_model")
        if isinstance(default_model, str) and default_model.strip():
            model_id, entry = _match_model(prov, default_model.strip()) or (default_model.strip(), {})
        else:
            entries = _model_entries(prov)
            if not entries:
                raise LlmError(f"Provider '{name}' has no default_model or [providers.{name}.models.<alias>]")
            key, entry = entries[0]
            model_id = str(entry.get("id") or key)

    prov = providers[name]
    base_url = prov.get("base_url")
    if not isinstance(base_url, str) or not base_url.strip():
        raise LlmError(f"Provider '{name}' is missing base_url in {path}")
    efforts = entry.get("reasoning_efforts", prov.get("reasoning_efforts", ()))
    if not isinstance(efforts, list | tuple) or any(e not in REASONING_EFFORT_CHOICES for e in efforts):
        raise LlmError(f"reasoning_efforts for model '{model_id}' must be a subset of {', '.join(REASONING_EFFORT_CHOICES)}")
    return LlmConfig(
        api_key=_provider_api_key(name, prov),
        base_url=base_url.strip().rstrip("/"),
        model=model_id,
        provider_id=name,
        context_tokens=_positive_int(entry.get("context_tokens", prov.get("context_tokens")), DEFAULT_CONTEXT_TOKENS),
        max_output_tokens=_positive_int(entry.get("max_output_tokens", prov.get("max_output_tokens")), DEFAULT_MAX_OUTPUT_TOKENS),
        reasoning_efforts=tuple(efforts),
        timeout=_positive_int(prov.get("timeout"), DEFAULT_TIMEOUT),
    )


def chunk_bytes_for(config: LlmConfig, max_tokens: int) -> int:
    """Input budget per call in bytes, leaving room for output and prompt scaffolding inside context_tokens."""
    out_tokens = min(config.max_output_tokens, max(256, int(max_tokens)))
    input_tokens = config.context_tokens - out_tokens - PROMPT_OVERHEAD_TOKENS
    if input_tokens < 1024:
        raise LlmError(
            f"context_tokens {config.context_tokens} for model '{config.model}' is too small for {out_tokens} output tokens; "
            "increase context_tokens in config or lower --max-tokens"
        )
    return min(MAX_CHUNK_BYTES, input_tokens * BYTES_PER_TOKEN)


def _strip_json_fences(text: str) -> str:
    stripped = text.strip()
    match = _FENCE_RE.match(stripped)
    return match.group(1).strip() if match else stripped


def _parse_json_object(text: str) -> Any:
    cleaned = _strip_json_fences(text)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        embedded = _EMBEDDED_FENCE_RE.search(text)
        if embedded:
            return json.loads(embedded.group(1).strip())
        raise


def _normalize_strict_schema(node: Any) -> Any:
    if isinstance(node, list):
        return [_normalize_strict_schema(item) for item in node]
    if not isinstance(node, dict):
        return node
    out: dict[str, Any] = {}
    for key, val in node.items():
        if key == "properties" and isinstance(val, dict):
            out[key] = {k: _normalize_strict_schema(v) for k, v in val.items()}
        elif key in ("$defs", "definitions") and isinstance(val, dict):
            out[key] = {k: _normalize_strict_schema(v) for k, v in val.items()}
        elif key in ("items", "additionalProperties") and isinstance(val, (dict, list)):
            out[key] = _normalize_strict_schema(val)
        elif key in ("anyOf", "oneOf", "allOf") and isinstance(val, list):
            out[key] = [_normalize_strict_schema(item) for item in val]
        else:
            out[key] = val
    node_type = out.get("type")
    is_obj = node_type == "object" or (isinstance(node_type, list) and "object" in node_type)
    if is_obj and "properties" in out and "additionalProperties" not in out:
        out["additionalProperties"] = False
    return out


def load_json_schema_arg(spec: str | dict[str, Any]) -> dict[str, Any]:
    raw_obj: Any
    if isinstance(spec, dict):
        raw_obj = spec
    elif isinstance(spec, str):
        cleaned = spec.strip()
        if not cleaned:
            raise LlmError("--json-schema argument is empty")
        if cleaned.startswith("@"):
            schema_path = Path(cleaned[1:]).expanduser()
            try:
                raw_text = schema_path.read_text(encoding="utf-8")
            except OSError as exc:
                raise LlmError(f"Failed to read schema file '{schema_path}': {exc}") from None
        else:
            raw_text = cleaned
        try:
            raw_obj = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise LlmError(f"Invalid JSON Schema: {exc}") from None
    else:
        raise LlmError("JSON Schema must be an object or a JSON string / @path")

    if not isinstance(raw_obj, dict):
        raise LlmError("JSON Schema must be a JSON object")

    name = "response"
    schema_body: Any = raw_obj
    if isinstance(raw_obj.get("json_schema"), dict):
        wrapper = raw_obj["json_schema"]
        name = str(wrapper.get("name") or name)
        schema_body = wrapper.get("schema")
    elif "schema" in raw_obj and isinstance(raw_obj["schema"], dict) and "type" not in raw_obj:
        name = str(raw_obj.get("name") or name)
        schema_body = raw_obj["schema"]

    if not isinstance(schema_body, dict):
        raise LlmError("Field 'schema' in JSON Schema must be an object")

    return {
        "type": "json_schema",
        "json_schema": {
            "name": name,
            "strict": True,
            "schema": _normalize_strict_schema(schema_body),
        },
    }


def _http_json(
    url: str,
    *,
    api_key: str,
    payload: dict[str, Any] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    headers = {"User-Agent": USER_AGENT}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    data: bytes | None = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        msg = _sanitize_error(f"HTTP {exc.code}: {err_body or exc.reason}", api_key)
        err = LlmError(msg)
        err.http_status = exc.code  # type: ignore[attr-defined]
        hdrs = getattr(exc, "headers", None)
        if hdrs is not None:
            retry_after = hdrs.get("Retry-After")
            if isinstance(retry_after, str):
                try:
                    val = float(retry_after.strip())
                    if 0 < val <= 15:
                        err.retry_after = val  # type: ignore[attr-defined]
                except ValueError:
                    pass
        raise err from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        msg = _sanitize_error(f"Network/timeout error: {exc}", api_key)
        err = LlmError(msg)
        err.transient = True  # type: ignore[attr-defined]
        raise err from None

    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as exc:
        raise LlmError(f"API response is not valid JSON: {exc}") from None
    if not isinstance(parsed, dict):
        raise LlmError("API response is not a JSON object")
    return parsed


def fetch_live_models_detail(config: LlmConfig, *, timeout: int = 15) -> list[dict[str, Any]]:
    data = _http_json(f"{config.base_url}/models", api_key=config.api_key, timeout=timeout)
    items = data.get("data", [])
    by_id: dict[str, dict[str, Any]] = {}
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                continue
            mid = item["id"]
            entry: dict[str, Any] = {"id": mid}
            if isinstance(item.get("owned_by"), str):
                entry["owned_by"] = item["owned_by"]
            created = item.get("created")
            if isinstance(created, (int, float)) and created > 0:
                entry["created"] = int(created)
                try:
                    entry["created_date"] = datetime.fromtimestamp(int(created), tz=timezone.utc).strftime("%Y-%m-%d")
                except (OSError, OverflowError, ValueError):
                    pass
            for extra_key in ("context_length", "max_model_len", "max_output_tokens", "shutdown_date"):
                if extra_key in item and item[extra_key] is not None:
                    entry[extra_key] = item[extra_key]
            by_id[mid] = entry
    return [by_id[k] for k in sorted(by_id)]


def list_live_models(config: LlmConfig, *, timeout: int = 15) -> list[str]:
    return [item["id"] for item in fetch_live_models_detail(config, timeout=timeout)]


TRUNCATED_MARKER = "[truncated: model token limit reached; narrow the prompt/files or increase --max-tokens]"
REASONING_EFFORT_CHOICES = ("none", "low", "medium", "high", "max")


def normalize_reasoning_effort(
    allowed: tuple[str, ...],
    effort: str | None,
    *,
    default: str | None = None,
) -> str | None:
    """Map effort onto the model's configured levels (nearest, ties upward); unconfigured models pass through."""
    raw = effort.strip().lower() if isinstance(effort, str) and effort.strip() else None
    if raw is None:
        raw = default.strip().lower() if isinstance(default, str) and default.strip() else None
    if raw is None or not allowed or raw in allowed or raw not in REASONING_EFFORT_CHOICES:
        return raw
    rank = REASONING_EFFORT_CHOICES.index
    return min(allowed, key=lambda level: (abs(rank(level) - rank(raw)), -rank(level)))


def _step_down_effort(allowed: tuple[str, ...], effort: str | None) -> str:
    levels = sorted((lvl for lvl in (allowed or REASONING_EFFORT_CHOICES) if lvl != "none"), key=REASONING_EFFORT_CHOICES.index)
    if not levels:
        return "low"
    norm = normalize_reasoning_effort(allowed, effort)
    if norm in levels:
        return levels[max(0, levels.index(norm) - 1)]
    return levels[0]


def _extract_reasoning_tokens(usage: Any) -> int:
    if not isinstance(usage, dict):
        return 0
    if isinstance(usage.get("reasoning_tokens"), int):
        return usage["reasoning_tokens"]
    ctd = usage.get("completion_tokens_details")
    if isinstance(ctd, dict) and isinstance(ctd.get("reasoning_tokens"), int):
        return ctd["reasoning_tokens"]
    return 0


def _merge_usage(acc: dict[str, int], usage: Any) -> dict[str, int]:
    if not isinstance(usage, dict) or not usage:
        return dict(acc)
    out = dict(acc)
    ptd = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
    ctd = usage.get("completion_tokens_details") if isinstance(usage.get("completion_tokens_details"), dict) else {}
    fields = {
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "total_tokens": usage.get("total_tokens"),
        "cached_tokens": usage.get("cached_tokens", ptd.get("cached_tokens")),
        "reasoning_tokens": usage.get("reasoning_tokens", ctd.get("reasoning_tokens")),
        "image_tokens": usage.get("image_tokens", ptd.get("image_tokens")),
    }
    saw_any = bool(out)
    for key, val in fields.items():
        if isinstance(val, int):
            out[key] = out.get(key, 0) + val
            saw_any = True
    if saw_any:
        for base_key in ("prompt_tokens", "completion_tokens", "total_tokens", "cached_tokens", "reasoning_tokens"):
            out.setdefault(base_key, 0)
        if out.get("total_tokens", 0) == 0 and (out.get("prompt_tokens", 0) or out.get("completion_tokens", 0)):
            out["total_tokens"] = out["prompt_tokens"] + out["completion_tokens"]
    return out


def _message_text(msg: dict[str, Any]) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        )
    return ""


def _post_chat_with_transport_retry(
    config: LlmConfig,
    payload: dict[str, Any],
    *,
    timeout: int,
    retry_delay: float,
    max_transport_retries: int = 2,
) -> tuple[dict[str, Any], bool, bool]:
    """Post chat payload with transport-only retries and HTTP 400 feature fallbacks.

    Returns (response_dict, effort_supported, schema_supported).
    """
    effort_supported = True
    schema_supported = True
    t_attempt = 0
    while True:
        try:
            resp = _http_json(
                f"{config.base_url}/chat/completions",
                api_key=config.api_key,
                payload=payload,
                timeout=timeout,
            )
            return resp, effort_supported, schema_supported
        except LlmError as exc:
            status = getattr(exc, "http_status", None)
            err_lower = str(exc).lower()
            if (
                status == 400
                and "reasoning_effort" in payload
                and effort_supported
                and any(tok in err_lower for tok in ("reasoning_effort", "unknown", "unsupported", "unrecognized"))
            ):
                effort_supported = False
                payload.pop("reasoning_effort", None)
                continue
            rf = payload.get("response_format")
            if (
                status == 400
                and isinstance(rf, dict)
                and rf.get("type") == "json_schema"
                and schema_supported
                and any(tok in err_lower for tok in ("json_schema", "response_format", "strict", "unsupported", "unknown"))
            ):
                schema_supported = False
                schema_spec = rf.get("json_schema", {}).get("schema")
                payload["response_format"] = {"type": "json_object"}
                if isinstance(schema_spec, dict):
                    payload["messages"] = [
                        {
                            "role": "system",
                            "content": "Respond with a valid JSON object strictly conforming to this JSON Schema:\n"
                            + json.dumps(schema_spec, ensure_ascii=False),
                        },
                        *payload["messages"],
                    ]
                continue
            transient = getattr(exc, "transient", False) or (status in _TRANSIENT_HTTP)
            if transient and t_attempt < max_transport_retries:
                wait = getattr(exc, "retry_after", None)
                if wait is None:
                    wait = retry_delay * (t_attempt + 1)
                if wait and wait > 0:
                    time.sleep(wait)
                t_attempt += 1
                continue
            raise


def call_chat(
    config: LlmConfig,
    messages: list[dict[str, Any]],
    *,
    max_tokens: int = 4096,
    json_mode: bool = False,
    json_schema: dict[str, Any] | str | None = None,
    timeout: int | None = None,
    temperature: float = 0.0,
    retry_delay: float = 1.0,
    reasoning_effort: str | None = None,
) -> dict[str, Any]:
    timeout = timeout or config.timeout
    max_cap = config.max_output_tokens
    capped_tokens = max(min(256, max_cap), min(max_cap, int(max_tokens)))
    active_effort = normalize_reasoning_effort(config.reasoning_efforts, reasoning_effort)
    effort_supported = True
    response_format: dict[str, Any] | None = None
    if json_schema is not None:
        json_mode = True
        response_format = load_json_schema_arg(json_schema)
    elif json_mode:
        response_format = {"type": "json_object"}

    working_messages = [dict(m) for m in messages]
    if json_mode and response_format and response_format.get("type") == "json_object":
        has_json_sys = any(
            m.get("role") == "system" and "json" in _message_text(m).lower()
            for m in working_messages
        )
        if not has_json_sys:
            working_messages.insert(0, {"role": "system", "content": "Respond with a valid JSON object only."})

    total_usage: dict[str, int] = {}
    last_error: Exception | None = None
    for attempt in range(2):
        payload: dict[str, Any] = {
            "model": config.model,
            "messages": working_messages,
            "max_tokens": capped_tokens,
            "temperature": temperature,
        }
        if response_format is not None:
            payload["response_format"] = response_format
        if active_effort and effort_supported:
            payload["reasoning_effort"] = active_effort

        resp, req_effort_ok, req_schema_ok = _post_chat_with_transport_retry(
            config,
            payload,
            timeout=timeout,
            retry_delay=retry_delay,
        )
        if not req_effort_ok:
            effort_supported = False
        if not req_schema_ok:
            response_format = {"type": "json_object"}
            working_messages = list(payload["messages"])

        total_usage = _merge_usage(total_usage, resp.get("usage"))
        choices = resp.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LlmError("chat/completions response has no choices")
        choice = choices[0]
        message = choice.get("message", {}) if isinstance(choice, dict) else {}
        content = message.get("content") if isinstance(message, dict) else None
        content_text = content.strip() if isinstance(content, str) else ""
        finish_reason = choice.get("finish_reason") if isinstance(choice, dict) else None

        if not content_text or finish_reason == "length":
            if attempt == 0:
                before_tokens = capped_tokens
                reasoning_toks = _extract_reasoning_tokens(resp.get("usage"))
                reasoning_heavy = reasoning_toks >= int(before_tokens * 0.75) if reasoning_toks > 0 else False
                if before_tokens < max_cap and content_text and not reasoning_heavy:
                    capped_tokens = max_cap
                else:
                    capped_tokens = min(max_cap, max(before_tokens * 2, 16_384))
                    if content_text and not reasoning_heavy and before_tokens >= max_cap:
                        active_effort = _step_down_effort(config.reasoning_efforts, active_effort)
                    else:
                        active_effort = normalize_reasoning_effort(config.reasoning_efforts, "low")
                        working_messages = [
                            {"role": "system", "content": "Keep internal reasoning brief; output the final answer directly."},
                            *working_messages,
                        ]
                continue
            if json_mode and finish_reason == "length":
                raise LlmError(
                    f"JSON output truncated at max_tokens ({capped_tokens}); "
                    "narrow the input/schema or increase --max-tokens."
                )
            if content_text:
                content_text += f"\n{TRUNCATED_MARKER}"
            else:
                raise LlmError(
                    f"Model returned empty content (finish_reason={finish_reason}); "
                    "try increasing --max-tokens or reducing the input."
                )

        parsed_obj: Any = None
        if json_mode:
            try:
                parsed_obj = _parse_json_object(content_text)
            except json.JSONDecodeError as exc:
                last_error = LlmError(f"Model output is not valid JSON: {exc}")
                if attempt == 0:
                    working_messages = [
                        *working_messages,
                        {"role": "assistant", "content": content_text[:1000]},
                        {
                            "role": "user",
                            "content": "The previous output was not valid JSON. Return ONLY a single valid JSON object with no extra text or markdown.",
                        },
                    ]
                    continue
                raise last_error from None

        result: dict[str, Any] = {
            "content": content_text,
            "model": str(resp.get("model") or config.model),
            "usage": total_usage,
            "finish_reason": finish_reason,
        }
        if json_mode:
            result["parsed"] = parsed_obj
        return result

    raise LlmError(str(last_error or "Failed to call chat/completions"))


_FILE_HEADER_PREFIX = "=== FILE: "
_FILE_FOOTER_PREFIX = "=== END FILE: "

EXTRACTION_SYSTEM_PROMPT = (
    "You are a read-only technical extraction worker. Answer concisely, factually, and precisely based only on the input.\n"
    "Required rules:\n"
    f"1. Include exact source locations for every important finding: `<path>:L<start>-L<end>` when input includes a `{_FILE_HEADER_PREFIX}<path>` header, "
    "`STDIN:L<start>-L<end>` for `=== STDIN ===` blocks, `INPUT:L<start>-L<end>` for `=== INPUT ===` blocks, or `L<start>-L<end>` for a single stream. "
    "Cite complete block ranges (the relevant function/class/section, not just a single heading line) so follow-up reads take a single pass.\n"
    "2. Copy identifiers, symbols, paths, error codes, and numbers LITERALLY from the source text (never round, estimate, or paraphrase).\n"
    "3. Separate written facts from missing information; state clearly when something is not in the input and never fabricate."
)

DIRECT_ASK_SYSTEM_PROMPT = (
    "You are a precise technical assistant. Answer concisely, accurately, and directly to the question. "
    "Copy visible numbers, codes, symbols, and text literally; state clearly if any detail is uncertain or not visible."
)


def number_lines(text: str, *, start_line: int = 1) -> str:
    lines = text.splitlines()
    return "\n".join(f"L{start_line + idx}: {line}" for idx, line in enumerate(lines))


def is_image_spec(spec: str) -> bool:
    cleaned = spec.strip()
    if not cleaned:
        return False
    if cleaned.startswith(("http://", "https://", "data:image/")):
        return True
    candidate = cleaned
    match = _SLICE_RE.match(cleaned)
    if match and not Path(cleaned).expanduser().exists():
        candidate = match.group(1)
    return Path(candidate).suffix.lower() in _IMAGE_MIMES


def read_image_part(spec: str) -> tuple[str, dict[str, Any]]:
    cleaned = spec.strip()
    if cleaned.startswith(("http://", "https://", "data:image/")):
        return cleaned[:80], {"type": "image_url", "image_url": {"url": cleaned}}
    if _SLICE_RE.match(cleaned) and not Path(cleaned).expanduser().exists():
        raise LlmError(f"Line ranges do not apply to image files: '{cleaned}'")
    path = Path(cleaned).expanduser()
    mime = _IMAGE_MIMES.get(path.suffix.lower())
    if not mime:
        raise LlmError(f"Unsupported image format: '{path.name}' (supported: {', '.join(sorted(_IMAGE_MIMES))})")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise LlmError(f"Failed to read image '{path}': {exc}") from None
    if not raw:
        raise LlmError(f"Image file is empty: '{path}'")
    if len(raw) > MAX_IMAGE_BYTES:
        raise LlmError(f"Image file too large ({len(raw)} B > limit {MAX_IMAGE_BYTES} B): '{path}'")
    encoded = base64.b64encode(raw).decode("ascii")
    return str(path), {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}}


def read_file_spec(spec: str) -> str:
    match = _SLICE_RE.match(spec)
    start_line: int | None = None
    end_line: int | None = None
    path_str = spec
    if match:
        candidate = Path(match.group(1)).expanduser()
        if candidate.exists() or not Path(spec).expanduser().exists():
            path_str = match.group(1)
            start_line = int(match.group(2))
            end_line = int(match.group(3))
            if start_line < 1 or end_line < start_line:
                raise LlmError(f"Invalid line range in '{spec}' (must satisfy 1 <= start <= end)")

    path = Path(path_str).expanduser()
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise LlmError(f"Failed to read file '{path}': {exc}") from None

    if b"\x00" in raw_bytes[:8192]:
        raise LlmError(
            f"Binary file is not supported directly as text ({path.name}); "
            "use 'myself.py doc read' for PDF/Office files or pass an image (.png/.jpg/.webp/.gif)."
        )

    raw = raw_bytes.decode("utf-8", errors="replace")
    all_lines = raw.splitlines()
    total = len(all_lines)
    if start_line is not None and end_line is not None:
        s = min(start_line, total + 1)
        e = min(end_line, total)
        sliced = all_lines[s - 1 : e]
        header = f"{_FILE_HEADER_PREFIX}{path} (lines {s}..{e} of {total}) ==="
        body = "\n".join(f"L{s + idx}: {line}" for idx, line in enumerate(sliced))
    else:
        header = f"{_FILE_HEADER_PREFIX}{path} (lines 1..{total} of {total}) ==="
        body = "\n".join(f"L{idx + 1}: {line}" for idx, line in enumerate(all_lines))
    footer = f"{_FILE_FOOTER_PREFIX}{path} ==="
    return f"{header}\n{body}\n{footer}" if body else f"{header}\n{footer}"


def chunk_text(
    text: str,
    *,
    max_bytes: int = MAX_CHUNK_BYTES,
    overlap_lines: int = DEFAULT_OVERLAP_LINES,
    add_line_numbers: bool = False,
) -> list[dict[str, Any]]:
    max_bytes = max(1024, int(max_bytes))
    lines = text.splitlines()
    if not lines:
        return [{"index": 1, "total": 1, "start_line": 1, "end_line": 0, "text": ""}]

    formatted = [f"L{idx + 1}: {line}" for idx, line in enumerate(lines)] if add_line_numbers else lines
    full_joined = "\n".join(formatted)
    if len(full_joined.encode("utf-8")) <= max_bytes:
        return [
            {
                "index": 1,
                "total": 1,
                "start_line": 1,
                "end_line": len(lines),
                "text": full_joined,
            }
        ]

    chunks: list[dict[str, Any]] = []
    n = len(formatted)
    file_header: list[str | None] = []
    current: str | None = None
    for line in formatted:
        if line.startswith(_FILE_HEADER_PREFIX):
            current = line
        file_header.append(current)
        if line.startswith(_FILE_FOOTER_PREFIX):
            current = None
    idx = 0
    while idx < n:
        start = idx
        buf: list[str] = []
        used = 0
        while idx < n:
            line = formatted[idx]
            line_bytes = len(line.encode("utf-8")) + (1 if buf else 0)
            if buf and used + line_bytes > max_bytes:
                break
            if not buf and line_bytes > max_bytes:
                # Single line exceeds budget: truncate safely on UTF-8 boundary so loop always advances.
                truncated = line.encode("utf-8")[: max_bytes - 32].decode("utf-8", errors="ignore") + " ...[truncated]"
                buf.append(truncated)
                idx += 1
                break
            buf.append(line)
            used += line_bytes
            idx += 1

        end = idx
        header = file_header[start]
        if header and not formatted[start].startswith(_FILE_HEADER_PREFIX):
            buf.insert(0, f"{header} (continued)")
        chunks.append(
            {
                "index": len(chunks) + 1,
                "total": 0,
                "start_line": start + 1,
                "end_line": end,
                "text": "\n".join(buf),
            }
        )
        if idx >= n:
            break
        if overlap_lines > 0 and (end - start) > 1:
            next_idx = max(start + 1, end - overlap_lines)
            idx = next_idx

    total_chunks = len(chunks)
    for item in chunks:
        item["total"] = total_chunks
    return chunks


def _get_raw_dir() -> Path:
    from .brand import env_get

    override = env_get("LLM_RAW_DIR")
    return Path(override).expanduser() if override else DEFAULT_RAW_DIR


def save_raw_spill(raw_text: str, *, raw_dir: Path | None = None) -> Path:
    target_dir = raw_dir or _get_raw_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(target_dir, 0o700)

    now = time.time()
    for old in target_dir.glob("llm-*.raw.txt"):
        try:
            if now - old.stat().st_mtime > RAW_RETENTION_SECONDS:
                old.unlink(missing_ok=True)
        except OSError:
            pass

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    pid = os.getpid()
    dest = target_dir / f"llm-{stamp}-{pid}.raw.txt"
    counter = 1
    while dest.exists():
        dest = target_dir / f"llm-{stamp}-{pid}-{counter}.raw.txt"
        counter += 1

    fd, tmp_name = tempfile.mkstemp(prefix=".llm-raw-", dir=str(target_dir))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(raw_text)
            handle.flush()
        os.replace(tmp_name, dest)
        os.chmod(dest, 0o600)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return dest


def _extract_over_chunks(
    config: LlmConfig,
    *,
    instruction: str,
    text: str,
    chunk_bytes: int | None,
    concurrency: int,
    max_tokens: int,
    json_mode: bool,
    timeout: int | None,
    add_line_numbers: bool = False,
    reasoning_effort: str | None = None,
    json_schema: dict[str, Any] | str | None = None,
    temperature: float = 0.0,
    image_parts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    chunk_bytes = chunk_bytes or chunk_bytes_for(config, max_tokens)
    effective_json = bool(json_mode or json_schema is not None)
    json_suffix = (
        " Output ONLY a single valid JSON object; for integer/number fields, "
        "write standard JSON numbers without underscores or thousands separators."
        if effective_json
        else ""
    )
    has_text = bool(text.strip())
    has_images = bool(image_parts)

    if has_images:
        text_chunks = chunk_text(text, max_bytes=chunk_bytes, add_line_numbers=add_line_numbers) if has_text else []
        if len(text_chunks) > 1:
            raise LlmError(
                f"Text input is too large to combine with images ({len(text_chunks)} chunks); "
                "increase --chunk-bytes or reduce the text file."
            )
        base_prompt = EXTRACTION_SYSTEM_PROMPT if has_text else DIRECT_ASK_SYSTEM_PROMPT
        sys_prompt = base_prompt + json_suffix
        text_body = f"Instruction:\n{instruction}\n\nInput:\n{text_chunks[0]['text']}" if text_chunks else instruction
        user_content: list[dict[str, Any]] = [{"type": "text", "text": text_body}, *(image_parts or [])]
        res = call_chat(
            config,
            [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_content}],
            max_tokens=max_tokens,
            json_mode=effective_json,
            json_schema=json_schema,
            timeout=timeout,
            temperature=temperature,
            reasoning_effort=reasoning_effort,
        )
        res["chunk_count"] = 1
        return res

    if not has_text:
        sys_prompt = DIRECT_ASK_SYSTEM_PROMPT + json_suffix
        res = call_chat(
            config,
            [{"role": "system", "content": sys_prompt}, {"role": "user", "content": instruction}],
            max_tokens=max_tokens,
            json_mode=effective_json,
            json_schema=json_schema,
            timeout=timeout,
            temperature=temperature,
            reasoning_effort=reasoning_effort,
        )
        res["chunk_count"] = 1
        return res

    chunks = chunk_text(text, max_bytes=chunk_bytes, add_line_numbers=add_line_numbers)
    map_system_prompt = EXTRACTION_SYSTEM_PROMPT
    final_system_prompt = EXTRACTION_SYSTEM_PROMPT + json_suffix

    if len(chunks) == 1:
        chunk = chunks[0]
        user_msg = f"Instruction:\n{instruction}\n\nInput:\n{chunk['text']}"
        res = call_chat(
            config,
            [{"role": "system", "content": final_system_prompt}, {"role": "user", "content": user_msg}],
            max_tokens=max_tokens,
            json_mode=effective_json,
            json_schema=json_schema,
            timeout=timeout,
            temperature=temperature,
            reasoning_effort=reasoning_effort,
        )
        res["chunk_count"] = 1
        return res

    def _run_chunk(chunk: dict[str, Any]) -> dict[str, Any]:
        span = f" (lines L{chunk['start_line']}..L{chunk['end_line']})" if add_line_numbers else ""
        chunk_prompt = (
            f"This is part {chunk['index']}/{chunk['total']}{span}.\n"
            f"Instruction:\n{instruction}\n"
            "Extract all relevant findings from this part concisely, literally, and completely with exact locations; "
            "if there are no relevant findings in this part, write briefly 'no relevant findings'.\n\n"
            f"Input:\n{chunk['text']}"
        )
        res = call_chat(
            config,
            [{"role": "system", "content": map_system_prompt}, {"role": "user", "content": chunk_prompt}],
            max_tokens=min(max_tokens, 8192),
            json_mode=False,
            timeout=timeout,
            temperature=temperature,
            reasoning_effort=reasoning_effort,
        )
        return {
            "chunk": chunk["index"],
            "start_line": chunk["start_line"],
            "end_line": chunk["end_line"],
            "content": res["content"],
            "usage": res.get("usage", {}),
        }

    workers = max(1, min(int(concurrency), len(chunks)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        chunk_results = list(pool.map(_run_chunk, chunks))

    combined = "\n\n".join(
        f"--- Part {r['chunk']}/{len(chunks)} ---\n{r['content']}"
        for r in chunk_results
    )
    reduce_prompt = (
        f"Merge the findings from the following {len(chunks)} parts into one concise final result "
        "without duplication, preserving exact locations (`<path>:L<start>-L<end>` or L<start>-L<end>) and literal numbers/symbols.\n"
        f"Original instruction:\n{instruction}\n\nFindings by part:\n{combined}"
    )
    reduced = call_chat(
        config,
        [{"role": "system", "content": final_system_prompt}, {"role": "user", "content": reduce_prompt}],
        max_tokens=max_tokens,
        json_mode=effective_json,
        json_schema=json_schema,
        timeout=timeout,
        temperature=temperature,
        reasoning_effort=reasoning_effort,
    )
    agg_usage: dict[str, int] = {}
    for r in chunk_results:
        agg_usage = _merge_usage(agg_usage, r.get("usage"))
    agg_usage = _merge_usage(agg_usage, reduced.get("usage"))
    reduced["usage"] = agg_usage
    reduced["chunk_count"] = len(chunks)
    return reduced


def _print_stats(usage: dict[str, Any], *, model: str, elapsed_ms: int) -> None:
    prompt = usage.get("prompt_tokens", 0)
    cached = usage.get("cached_tokens", 0)
    comp = usage.get("completion_tokens", 0)
    reas = usage.get("reasoning_tokens", 0)
    img = usage.get("image_tokens", 0)
    extra_img = f" img={img}" if img else ""
    print(
        f"[llm stats] model={model} prompt={prompt} (cached={cached}{extra_img}) "
        f"completion={comp} (reasoning={reas}) time={elapsed_ms}ms",
        file=sys.stderr,
    )


def _configured_models(provider_id: str) -> dict[str, str]:
    if provider_id == "env":
        return {}
    prov = _load_config_file(config_path())["providers"].get(provider_id, {})
    return {key: str(entry.get("id") or key) for key, entry in _model_entries(prov)}


def cmd_models(args: Any) -> int:
    config = resolve_config(provider_id=args.provider)
    configured = _configured_models(config.provider_id)
    live_error: str | None = None
    live_detail: list[dict[str, Any]] = []
    try:
        live_detail = fetch_live_models_detail(config, timeout=args.timeout)
    except LlmError as exc:
        live_error = str(exc)

    payload = {
        "ok": live_error is None,
        "provider": config.provider_id,
        "base_url": config.base_url,
        "default_model": config.model,
        "context_tokens": config.context_tokens,
        "max_output_tokens": config.max_output_tokens,
        "reasoning_efforts": list(config.reasoning_efforts),
        "configured_models": configured,
        "live_models": [item["id"] for item in live_detail],
        "live_models_detail": live_detail,
    }
    if live_error:
        payload["error"] = live_error

    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0 if live_error is None else 1

    aliases_by_model: dict[str, list[str]] = {}
    for alias, target in configured.items():
        aliases_by_model.setdefault(target, []).append(alias)

    print(f"Provider : {config.provider_id} ({config.base_url})")
    print(f"Default  : {config.model} (context {config.context_tokens}, max output {config.max_output_tokens})")
    if live_detail:
        print("Live API :")
        for item in live_detail:
            mid = item["id"]
            tags: list[str] = []
            if mid == config.model:
                tags.append("default")
            if item.get("created_date"):
                tags.append(f"created {item['created_date']}")
            if mid in aliases_by_model:
                tags.append("alias: " + "/".join(aliases_by_model[mid]))
            suffix = f" ({'; '.join(tags)})" if tags else ""
            print(f"  - {mid}{suffix}")
    elif live_error:
        print(f"Live API : ERROR ({live_error})", file=sys.stderr)
    if configured:
        print("Config   : " + ", ".join(f"{k}={v}" for k, v in configured.items()))
    return 0 if live_error is None else 1


def _pipe_preview(raw: str, patterns: list[re.Pattern[str]]) -> dict[str, Any]:
    lines = raw.splitlines()
    n = len(lines)

    def fmt(i: int) -> str:
        text = lines[i]
        if len(text) > PIPE_LINE_CHARS:
            text = text[:PIPE_LINE_CHARS] + " ..."
        return f"L{i + 1}: {text}"

    head_end = min(PIPE_HEAD_LINES, n)
    tail_start = max(head_end, n - PIPE_TAIL_LINES)
    matches: list[str] = []
    seen: set[str] = set()
    more = 0
    for i in range(head_end, tail_start):
        if not any(p.search(lines[i]) for p in patterns):
            continue
        key = lines[i].strip()
        if key in seen:
            continue
        seen.add(key)
        if len(matches) < PIPE_MATCH_LINES:
            matches.append(fmt(i))
        else:
            more += 1
    return {
        "head": [fmt(i) for i in range(head_end)],
        "matches": matches,
        "more_matches": more,
        "tail": [fmt(i) for i in range(tail_start, n)],
    }


def _render_pipe_preview(preview: dict[str, Any], raw_path: Path) -> str:
    out = list(preview["head"])
    if preview["matches"]:
        more = f"; {preview['more_matches']} more: rg -n on {raw_path}" if preview["more_matches"] else ""
        out.append(f"-- matching lines (error/fail/warn/traceback + -g{more})")
        out.extend(preview["matches"])
    if preview["tail"]:
        out.append(f"-- last {len(preview['tail'])} lines")
        out.extend(preview["tail"])
    return "\n".join(out)


def cmd_pipe(args: Any) -> int:
    raw = sys.stdin.read()
    raw_bytes = len(raw.encode("utf-8"))
    raw_lines = raw.count("\n") + (1 if raw and not raw.endswith("\n") else 0)

    if raw_lines < args.threshold_lines and raw_bytes < args.threshold_bytes:
        if args.json:
            print(
                json.dumps(
                    {
                        "mode": "passthrough",
                        "lines": raw_lines,
                        "bytes": raw_bytes,
                        "content": raw,
                    },
                    ensure_ascii=False,
                )
            )
        else:
            sys.stdout.write(raw)
        return 0

    raw_path = save_raw_spill(raw)
    try:
        patterns = [PIPE_DEFAULT_PATTERN, *(re.compile(g) for g in args.grep or [])]
    except re.error as exc:
        raise LlmError(f"Invalid -g regex: {exc}") from None
    preview = _pipe_preview(raw, patterns)
    if not args.query:
        if args.json:
            print(json.dumps({"mode": "spilled", "lines": raw_lines, "bytes": raw_bytes,
                              "raw_path": str(raw_path), **preview}, indent=2, ensure_ascii=False))
        else:
            print(
                f"[myself.py llm pipe | input: {raw_lines} lines ({raw_bytes} B) | full raw: {raw_path} "
                f"(rg -n / sed -n 'A,Bp' on it; add -q \"<question>\" for an LLM digest)]"
            )
            print(_render_pipe_preview(preview, raw_path))
        return 0
    query = args.query
    t0 = time.monotonic()
    try:
        config = resolve_config(provider_id=args.provider, model=args.model)
        result = _extract_over_chunks(
            config,
            instruction=query,
            text=raw,
            chunk_bytes=args.chunk_bytes,
            concurrency=args.concurrency,
            max_tokens=args.max_tokens,
            json_mode=args.json,
            timeout=args.timeout,
            add_line_numbers=True,
            reasoning_effort=args.reasoning_effort,
            temperature=args.temperature,
        )
    except LlmError as exc:
        excerpt = _render_pipe_preview(preview, raw_path)
        if args.json:
            print(
                json.dumps(
                    {
                        "mode": "fallback",
                        "error": str(exc),
                        "lines": raw_lines,
                        "bytes": raw_bytes,
                        "raw_path": str(raw_path),
                        "excerpt": excerpt,
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
        else:
            print(
                f"[myself.py llm pipe | FALLBACK ({exc}) | input: {raw_lines} lines ({raw_bytes} B) "
                f"| full raw: {raw_path} (inspect ranges via sed -n 'A,Bp' / read_file)]"
            )
            print(excerpt)
        return 0

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    if args.stats:
        _print_stats(result.get("usage") or {}, model=result["model"], elapsed_ms=elapsed_ms)

    if args.json:
        print(
            json.dumps(
                {
                    "mode": "digested",
                    "model": result["model"],
                    "lines": raw_lines,
                    "bytes": raw_bytes,
                    "chunk_count": result.get("chunk_count", 1),
                    "raw_path": str(raw_path),
                    "usage": result.get("usage") or {},
                    "result": result.get("parsed", result["content"]),
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    print(
        f"[myself.py llm pipe | input: {raw_lines} lines ({raw_bytes} B) -> digested via {result['model']} "
        f"({result.get('chunk_count', 1)} chunks) | full raw: {raw_path} "
        f"(inspect specific ranges via sed -n 'A,Bp' / read_file)]"
    )
    print(result["content"])
    return 0


def cmd_ask(args: Any) -> int:
    t0 = time.monotonic()
    config = resolve_config(provider_id=args.provider, model=args.model)
    parts: list[str] = []
    image_parts: list[dict[str, Any]] = []
    for spec in args.file or []:
        if is_image_spec(spec):
            _, img_part = read_image_part(spec)
            image_parts.append(img_part)
        else:
            parts.append(read_file_spec(spec))
    for img_spec in args.image or []:
        _, img_part = read_image_part(img_spec)
        image_parts.append(img_part)

    read_stdin = args.stdin or (not parts and not image_parts and not sys.stdin.isatty())
    if read_stdin:
        stdin_text = sys.stdin.read()
        if stdin_text:
            parts.append("=== STDIN ===\n" + number_lines(stdin_text) + "\n=== END STDIN ===")

    schema_obj = load_json_schema_arg(args.json_schema) if args.json_schema else None
    json_mode = bool(args.json or schema_obj is not None)
    combined = "\n\n".join(parts)
    spans = {m.group(1): (int(m.group(2)), int(m.group(3))) for m in _FILE_SPAN_RE.finditer(combined)}
    result = _extract_over_chunks(
        config,
        instruction=args.prompt + (ASK_BRIEF_SUFFIX if spans and not json_mode else ""),
        text=combined,
        chunk_bytes=args.chunk_bytes,
        concurrency=args.concurrency,
        max_tokens=args.max_tokens,
        json_mode=json_mode,
        json_schema=schema_obj,
        timeout=args.timeout,
        add_line_numbers=False,
        reasoning_effort=args.reasoning_effort,
        temperature=args.temperature,
        image_parts=image_parts or None,
    )
    elapsed_ms = int((time.monotonic() - t0) * 1000)
    if args.stats:
        _print_stats(result.get("usage") or {}, model=result["model"], elapsed_ms=elapsed_ms)
    if json_mode:
        print(json.dumps(result["parsed"], indent=2, ensure_ascii=False))
        return 0
    print(result["content"])
    bad = _out_of_span_citations(result["content"], spans)
    if bad:
        print(f"[myself.py llm ask | citation check: {', '.join(bad)} outside the lines sent; verify before reading]")
    return 0


def _match_input_path(cited: str, known: dict[str, Any]) -> str | None:
    if cited in known:
        return cited
    tail = "/" + cited.lstrip("./")
    return next((k for k in known if k.endswith(tail)), None)


def _out_of_span_citations(content: str, spans: dict[str, tuple[int, int]]) -> list[str]:
    bad: list[str] = []
    for m in _CITE_RE.finditer(content):
        key = _match_input_path(m.group(1), spans)
        if key is None:
            continue
        start, end = int(m.group(2)), int(m.group(3) or m.group(2))
        lo, hi = spans[key]
        if start > end or start < lo or end > hi:
            bad.append(f"{m.group(1)}:L{start}-L{end} (sent L{lo}-L{hi})")
    return list(dict.fromkeys(bad))


def _count_lines(path: Path) -> int:
    with path.open("rb") as fh:
        return sum(1 for _ in fh)


def _rg_candidates(paths: list[str], keywords: list[str], context: int) -> tuple[str, int]:
    """Numbered rg excerpts grouped per file, best files first, within SEARCH_MAX_CANDIDATE_BYTES."""
    if not shutil.which("rg"):
        raise LlmError("llm search -k needs ripgrep (rg) on PATH")
    cmd = ["rg", "--json", "-i", "-F", "-C", str(context), "-m", str(SEARCH_RG_MAX_COUNT), "--max-columns", "300"]
    for kw in keywords:
        cmd += ["-e", kw]
    proc = subprocess.run([*cmd, "--", *paths], capture_output=True, text=True, errors="replace")
    if proc.returncode not in (0, 1):
        raise LlmError(f"rg failed: {proc.stderr.strip()[:300]}")
    files: dict[str, dict[str, Any]] = {}
    for raw_line in proc.stdout.splitlines():
        try:
            msg = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        kind = msg.get("type")
        if kind not in ("match", "context"):
            continue
        data = msg["data"]
        path = (data.get("path") or {}).get("text")
        text = (data.get("lines") or {}).get("text")
        if path is None or text is None:
            continue
        entry = files.setdefault(path, {"lines": {}, "hits": 0, "terms": set()})
        entry["lines"][data["line_number"]] = text.rstrip("\n")
        if kind == "match":
            entry["hits"] += 1
            entry["terms"].update(sm["match"]["text"].casefold() for sm in data.get("submatches") or [] if "text" in sm["match"])
    ranked = sorted(files.items(), key=lambda kv: (len(kv[1]["terms"]), kv[1]["hits"]), reverse=True)
    blocks: list[str] = []
    used = skipped = 0
    for path, entry in ranked:
        body: list[str] = []
        prev = None
        for num in sorted(entry["lines"]):
            if prev is not None and num != prev + 1:
                body.append("...")
            body.append(f"L{num}: {entry['lines'][num]}")
            prev = num
        block = f"{_FILE_HEADER_PREFIX}{path} ===\n" + "\n".join(body) + f"\n{_FILE_FOOTER_PREFIX}{path} ==="
        size = len(block.encode("utf-8"))
        if blocks and used + size > SEARCH_MAX_CANDIDATE_BYTES:
            skipped += 1
            continue
        blocks.append(block)
        used += size
    return "\n\n".join(blocks), skipped


def cmd_search(args: Any) -> int:
    t0 = time.monotonic()
    config = resolve_config(provider_id=args.provider, model=args.model)
    skipped = 0
    if args.keyword:
        text, skipped = _rg_candidates(args.paths, args.keyword, args.context)
        if not text:
            print(f"[myself.py llm search | no rg match for {', '.join(args.keyword)} in {' '.join(args.paths)}]")
            return 1
    else:
        dirs = [p for p in args.paths if Path(p).expanduser().is_dir()]
        if dirs:
            raise LlmError(f"Directories need -k keywords for the rg prefilter: {' '.join(dirs)}")
        text = "\n\n".join(read_file_spec(p) for p in args.paths)
    instruction = (
        f"Question: {args.query}\n"
        f"Return at most {args.limit} locations in the input that answer the question, most relevant first. "
        "Each range covers the complete relevant block (function, class, section, or log stanza) using the L<n> "
        "numbers shown, at most 150 lines. Copy `path` exactly from a `=== FILE: <path>` header, without the "
        "surrounding text. In rg excerpts `...` marks skipped lines. "
        "`why` is at most 15 words. Return an empty list when the input does not answer the question."
    )
    result = _extract_over_chunks(
        config,
        instruction=instruction,
        text=text,
        chunk_bytes=None,
        concurrency=4,
        max_tokens=args.max_tokens,
        json_mode=True,
        json_schema=load_json_schema_arg(SEARCH_SCHEMA),
        timeout=args.timeout,
        reasoning_effort=args.reasoning_effort,
    )
    known: dict[str, int] = {}
    for m in re.finditer(r"^=== FILE: (.+?)(?: \(lines \d+\.\.\d+ of \d+\))? ===$", text, re.MULTILINE):
        try:
            known[m.group(1)] = _count_lines(Path(m.group(1)).expanduser())
        except OSError:
            pass
    locations: list[dict[str, Any]] = []
    dropped: list[str] = []
    for loc in (result.get("parsed") or {}).get("locations") or []:
        key = _match_input_path(re.sub(r"\s*\(.*\)$", "", str(loc.get("path") or "").strip()), known)
        start, end = int(loc.get("start") or 0), int(loc.get("end") or 0)
        if key is None or start < 1 or start > known[key] or end < start:
            dropped.append(f"{loc.get('path')}:L{start}-L{end}")
            continue
        locations.append({"path": key, "start": start, "end": min(end, known[key]), "why": str(loc.get("why") or "")})
    locations = locations[: args.limit]
    if args.stats:
        _print_stats(result.get("usage") or {}, model=result["model"], elapsed_ms=int((time.monotonic() - t0) * 1000))
    if args.json:
        print(json.dumps({"locations": locations, "dropped": dropped, "skipped_files": skipped}, indent=2, ensure_ascii=False))
        return 0
    notes = []
    if skipped:
        notes.append(f"{skipped} lower-ranked files over budget skipped; narrow -k or paths")
    if dropped:
        notes.append(f"dropped invalid: {', '.join(dropped)}")
    print(f"[myself.py llm search | {len(locations)} locations via {result['model']}" + "".join(f" | {n}" for n in notes) + "]")
    for loc in locations:
        print(f"{loc['path']}:L{loc['start']}-L{loc['end']}  {loc['why']}")
    return 0


def _load_map_jobs(spec_arg: str) -> list[dict[str, Any]]:
    if spec_arg == "-":
        raw = sys.stdin.read()
    else:
        path = Path(spec_arg).expanduser()
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise LlmError(f"Failed to read spec '{path}': {exc}") from None

    jobs: list[dict[str, Any]] = []
    for lineno, line in enumerate(raw.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise LlmError(f"Invalid JSONL at line {lineno}: {exc}") from None
        if not isinstance(obj, dict):
            raise LlmError(f"Spec line {lineno} is not a JSON object")
        jobs.append(obj)
    if not jobs:
        raise LlmError("JSONL spec is empty; no jobs to run")
    return jobs


def cmd_map(args: Any) -> int:
    t0 = time.monotonic()
    base_config = resolve_config(provider_id=args.provider, model=args.model)
    jobs = _load_map_jobs(args.spec)
    default_schema = load_json_schema_arg(args.json_schema) if args.json_schema else None
    base_json_mode = bool(args.json or default_schema is not None)

    def _run_job(idx_job: tuple[int, dict[str, Any]]) -> dict[str, Any]:
        idx, job = idx_job
        job_id = str(job.get("id") or f"item-{idx + 1}")
        prompt = str(job.get("prompt") or args.prompt or "").strip()
        if not prompt:
            return {"id": job_id, "ok": False, "error": "Field 'prompt' is empty and --prompt was not provided"}

        parts: list[str] = []
        image_parts: list[dict[str, Any]] = []
        try:
            file_specs: list[str] = []
            if isinstance(job.get("file"), str) and job["file"].strip():
                file_specs.append(job["file"].strip())
            if isinstance(job.get("files"), list):
                for spec in job["files"]:
                    if isinstance(spec, str) and spec.strip():
                        file_specs.append(spec.strip())
            for spec in file_specs:
                if is_image_spec(spec):
                    _, img_part = read_image_part(spec)
                    image_parts.append(img_part)
                else:
                    parts.append(read_file_spec(spec))

            img_specs: list[str] = []
            if isinstance(job.get("image"), str) and job["image"].strip():
                img_specs.append(job["image"].strip())
            if isinstance(job.get("images"), list):
                for spec in job["images"]:
                    if isinstance(spec, str) and spec.strip():
                        img_specs.append(spec.strip())
            for spec in img_specs:
                _, img_part = read_image_part(spec)
                image_parts.append(img_part)

            if isinstance(job.get("input"), str) and job["input"]:
                parts.append("=== INPUT ===\n" + number_lines(job["input"]) + "\n=== END INPUT ===")

            job_config = base_config
            if isinstance(job.get("model"), str) and job["model"].strip():
                job_config = resolve_config(provider_id=args.provider, model=job["model"].strip())
            job_max_tokens = int(job["max_tokens"]) if isinstance(job.get("max_tokens"), int) else args.max_tokens
            job_effort = str(job.get("reasoning_effort") or args.reasoning_effort or "").strip() or None
            job_schema = load_json_schema_arg(job["json_schema"]) if job.get("json_schema") is not None else default_schema
            job_json_mode = bool(base_json_mode or job_schema is not None)

            combined = "\n\n".join(parts)
            res = _extract_over_chunks(
                job_config,
                instruction=prompt,
                text=combined,
                chunk_bytes=args.chunk_bytes,
                concurrency=1,
                max_tokens=job_max_tokens,
                json_mode=job_json_mode,
                json_schema=job_schema,
                timeout=args.timeout,
                add_line_numbers=False,
                reasoning_effort=job_effort,
                temperature=args.temperature,
                image_parts=image_parts or None,
            )
            return {
                "id": job_id,
                "ok": True,
                "model": res["model"],
                "chunk_count": res.get("chunk_count", 1),
                "usage": res.get("usage") or {},
                "result": res["parsed"] if job_json_mode else res["content"],
            }
        except LlmError as exc:
            return {"id": job_id, "ok": False, "error": str(exc)}

    workers = max(1, min(int(args.concurrency), len(jobs)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(_run_job, enumerate(jobs)))

    total_usage: dict[str, int] = {}
    for item in results:
        if item.get("ok"):
            total_usage = _merge_usage(total_usage, item.get("usage"))
    elapsed_ms = int((time.monotonic() - t0) * 1000)
    if args.stats:
        _print_stats(total_usage, model=base_config.model, elapsed_ms=elapsed_ms)

    if args.jsonl:
        for item in results:
            print(json.dumps(item, ensure_ascii=False))
        return 0 if all(r["ok"] for r in results) else 1

    succeeded = sum(1 for r in results if r["ok"])
    failed = len(results) - succeeded
    summary = {
        "ok": failed == 0,
        "total": len(results),
        "succeeded": succeeded,
        "failed": failed,
        "model": base_config.model,
        "total_usage": total_usage,
        "results": results,
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0 if failed == 0 else 1


def build_parser(prog: str = "myself.py llm") -> HelpfulArgumentParser:
    parser = HelpfulArgumentParser(
        prog=prog,
        description=(
            "Stateless token-saving LLM worker (models, thresholded pipe, single-pass/auto-chunk ask, parallel map) "
            "for any OpenAI-compatible endpoint. Config: $MYSELF_LLM_CONFIG or ~/.config/myself/llm.toml; "
            "without a config file: MYSELF_LLM_BASE_URL + MYSELF_LLM_MODEL [+ MYSELF_LLM_API_KEY]."
        ),
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_models = sub.add_parser("models", help="Show live endpoint models and models configured in llm.toml")
    p_models.add_argument("--provider", help="Provider name in llm.toml (default: default_provider)")
    p_models.add_argument("--timeout", type=int, default=15, help="HTTP timeout in seconds (default 15)")
    p_models.add_argument("--json", action="store_true", help="JSON output")
    p_models.set_defaults(func=cmd_models)

    p_pipe = sub.add_parser(
        "pipe",
        help="Safety pipe: pass through below threshold; above it spill raw and print head, error/warn lines and tail (LLM digest only with -q)",
    )
    p_pipe.add_argument("-q", "--query", default="", help="Ask the LLM worker this question about large input instead of the deterministic preview")
    p_pipe.add_argument("-g", "--grep", action="append", help="Extra regex for the preview's matching lines (repeatable)")
    p_pipe.add_argument(
        "--threshold-lines",
        type=int,
        default=DEFAULT_THRESHOLD_LINES,
        help=f"Line threshold above which raw is spilled (default {DEFAULT_THRESHOLD_LINES})",
    )
    p_pipe.add_argument(
        "--threshold-bytes",
        type=int,
        default=DEFAULT_THRESHOLD_BYTES,
        help=f"Byte threshold above which raw is spilled (default {DEFAULT_THRESHOLD_BYTES})",
    )
    p_pipe.add_argument(
        "--chunk-bytes",
        type=int,
        default=None,
        help=f"Maximum bytes per chunk (default: derived from model context_tokens, max {MAX_CHUNK_BYTES})",
    )
    p_pipe.add_argument("--concurrency", type=int, default=4, help="Parallel worker count for multi-chunk runs")
    p_pipe.add_argument("--max-tokens", type=int, default=8192, help="Maximum output+reasoning tokens (capped by model max_output_tokens)")
    p_pipe.add_argument(
        "--reasoning-effort",
        choices=REASONING_EFFORT_CHOICES,
        default="low",
        help="Internal model reasoning budget (default low for pipe; normalized automatically per model)",
    )
    p_pipe.add_argument("--temperature", type=float, default=0.0, help="Sampling temperature (default 0.0)")
    p_pipe.add_argument("-m", "--model", help="Model alias/ID in llm.toml or raw model ID")
    p_pipe.add_argument("--provider", help="Provider name in llm.toml (default: default_provider)")
    p_pipe.add_argument("--timeout", type=int, default=None, help="HTTP timeout in seconds (default: provider timeout, 90)")
    p_pipe.add_argument("--json", action="store_true", help="Structured JSON output")
    p_pipe.add_argument("--stats", action="store_true", help="Print token/cache/timing summary to stderr")
    p_pipe.add_argument("--keep-raw", action="store_true", help="Compatibility flag; raw is always saved when threshold is exceeded")
    p_pipe.set_defaults(func=cmd_pipe)

    p_ask = sub.add_parser("ask", help="Explicit query over files/images/stdin (single-pass within model context, auto-chunk if larger)")
    p_ask.add_argument("-p", "--prompt", required=True, help="Extraction or analysis instruction")
    p_ask.add_argument(
        "-f",
        "--file",
        nargs="+",
        action="extend",
        help="Text file (optional path:start-end) or image (.png/.jpg/.webp/.gif); supports -f A B or -f A -f B",
    )
    p_ask.add_argument(
        "-i",
        "--image",
        nargs="+",
        action="extend",
        help="Additional image inputs (local path or https:// / data:image/ URL)",
    )
    p_ask.add_argument("--stdin", action="store_true", help="Include stdin as additional input")
    p_ask.add_argument(
        "--chunk-bytes",
        type=int,
        default=None,
        help=f"Maximum bytes per chunk (default: derived from model context_tokens, max {MAX_CHUNK_BYTES})",
    )
    p_ask.add_argument("--concurrency", type=int, default=4, help="Parallel worker count for multi-chunk runs")
    p_ask.add_argument("--max-tokens", type=int, default=16384, help="Maximum output+reasoning tokens (capped by model max_output_tokens)")
    p_ask.add_argument(
        "--reasoning-effort",
        choices=REASONING_EFFORT_CHOICES,
        default="max",
        help="Internal model reasoning budget (default max for highest accuracy and precision)",
    )
    p_ask.add_argument("--temperature", type=float, default=0.0, help="Sampling temperature (default 0.0)")
    p_ask.add_argument("-m", "--model", help="Model alias/ID in llm.toml or raw model ID")
    p_ask.add_argument("--provider", help="Provider name in llm.toml (default: default_provider)")
    p_ask.add_argument("--timeout", type=int, default=None, help="HTTP timeout in seconds (default: provider timeout, 90)")
    p_ask.add_argument("--json", action="store_true", help="Require valid JSON output (auto-retries once if malformed)")
    p_ask.add_argument(
        "--json-schema",
        help="Strict JSON Schema (inline JSON or @path/schema.json); automatically enables --json",
    )
    p_ask.add_argument("--stats", action="store_true", help="Print token/cache/timing summary to stderr")
    p_ask.set_defaults(func=cmd_ask)

    p_search = sub.add_parser(
        "search",
        help="Locate where something is: returns verified path:Lstart-Lend ranges (rg prefilter with -k, or whole files)",
    )
    p_search.add_argument("-q", "--query", required=True, help="What to locate, e.g. 'where is the OAuth token refreshed'")
    p_search.add_argument("-k", "--keyword", action="append", help="Literal, case-insensitive rg keyword (repeatable); required for directories")
    p_search.add_argument("paths", nargs="+", help="Files, or directories/files when -k is given")
    p_search.add_argument("-C", "--context", type=int, default=6, help="Context lines around each rg hit (default 6)")
    p_search.add_argument("--limit", type=int, default=8, help="Maximum locations returned (default 8)")
    p_search.add_argument("--max-tokens", type=int, default=16384, help="Maximum output+reasoning tokens (capped by model max_output_tokens)")
    p_search.add_argument(
        "--reasoning-effort",
        choices=REASONING_EFFORT_CHOICES,
        default="max",
        help="Internal model reasoning budget (default max; normalized automatically per model)",
    )
    p_search.add_argument("-m", "--model", help="Model alias/ID in llm.toml or raw model ID")
    p_search.add_argument("--provider", help="Provider name in llm.toml (default: default_provider)")
    p_search.add_argument("--timeout", type=int, default=None, help="HTTP timeout in seconds (default: provider timeout, 90)")
    p_search.add_argument("--json", action="store_true", help="JSON output")
    p_search.add_argument("--stats", action="store_true", help="Print token/cache/timing summary to stderr")
    p_search.set_defaults(func=cmd_search)

    p_map = sub.add_parser("map", help="Parallel JSONL fan-out (Zero-Derailment, candidate triage, etc.)")
    p_map.add_argument(
        "--spec",
        required=True,
        help=(
            "Path to jobs JSONL file or '-' for stdin "
            '(schema: {"id":"...","file":"path[:A-B]","files":[...],"image":"...","images":[...],"input":"...","prompt":"...","model":"...","max_tokens":8192,"reasoning_effort":"high|max|low","json_schema":{...}})'
        ),
    )
    p_map.add_argument("-p", "--prompt", default="", help="Shared prompt when a JSONL item omits 'prompt'")
    p_map.add_argument(
        "--chunk-bytes",
        type=int,
        default=None,
        help=f"Maximum bytes per chunk per item (default: derived from model context_tokens, max {MAX_CHUNK_BYTES})",
    )
    p_map.add_argument("--concurrency", type=int, default=4, help="Parallel worker count (default 4)")
    p_map.add_argument("--max-tokens", type=int, default=8192, help="Maximum tokens per item (capped by model max_output_tokens)")
    p_map.add_argument(
        "--reasoning-effort",
        choices=REASONING_EFFORT_CHOICES,
        default="high",
        help="Internal model reasoning budget per item (default high)",
    )
    p_map.add_argument("--temperature", type=float, default=0.0, help="Sampling temperature (default 0.0)")
    p_map.add_argument("-m", "--model", help="Model alias/ID in llm.toml or raw model ID")
    p_map.add_argument("--provider", help="Provider name in llm.toml (default: default_provider)")
    p_map.add_argument("--timeout", type=int, default=None, help="HTTP timeout in seconds (default: provider timeout, 90)")
    p_map.add_argument("--json", action="store_true", help="Require each item to produce a valid JSON object")
    p_map.add_argument(
        "--json-schema",
        help="Shared strict JSON Schema (inline JSON or @path/schema.json); automatically enables --json",
    )
    p_map.add_argument("--jsonl", action="store_true", help="Print results one JSONL line per item instead of a summary object")
    p_map.add_argument("--stats", action="store_true", help="Print token/cache/timing summary to stderr")
    p_map.set_defaults(func=cmd_map)

    return parser


def main(argv: list[str] | None = None, *, prog: str = "myself.py llm") -> int:
    parser = build_parser(prog=prog)
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except LlmError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
