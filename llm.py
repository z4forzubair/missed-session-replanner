"""Thin Claude client: one key from .env, model checked against the API, timeouts, token counts."""
import os
import time
from functools import lru_cache
from pathlib import Path

import anthropic
from dotenv import dotenv_values
from pydantic import ValidationError

PREFERRED_MODEL = "claude-haiku-5-5"
TIMEOUT_S = 45.0


class ConfigError(RuntimeError):
    """The key or model is wrong. Retrying cannot help, so the run stops."""


class LLMError(RuntimeError):
    """One call failed (timeout, rate limit, bad output). The pipeline may try again."""

    def __init__(self, kind, message, meta=None):
        super().__init__(message)
        self.kind, self.meta = kind, meta or {}


def api_key():
    env = Path(__file__).with_name(".env")
    key = (dotenv_values(env).get("ANTHROPIC_API_KEY") if env.exists() else None) or os.getenv("ANTHROPIC_API_KEY")
    if not key or not key.strip():
        raise ConfigError("No ANTHROPIC_API_KEY found. Add it to .env")
    return key.strip()


@lru_cache(maxsize=1)
def client():
    return anthropic.Anthropic(api_key=api_key(), base_url="https://api.anthropic.com", timeout=TIMEOUT_S, max_retries=1)


@lru_cache(maxsize=1)
def pick_model():
    """Ask the API which models this key can call instead of trusting a hardcoded name."""
    try:
        available = [m.id for m in client().models.list(limit=100)]
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as e:
        raise ConfigError(f"The API rejected the key ({e.status_code})") from None
    except anthropic.APIError as e:
        raise ConfigError(f"Could not list models: {type(e).__name__}") from None
    if PREFERRED_MODEL in available:
        return PREFERRED_MODEL
    haikus = [m for m in available if "haiku" in m]  # the API lists newest first
    if not haikus:
        raise ConfigError("This key cannot call any Haiku model")
    return haikus[0]


def call(system, user, schema=None, effort="medium", max_tokens=16000):
    """Returns (output, meta). Output is a dict when a schema is given, otherwise text."""
    model, started = pick_model(), time.perf_counter()
    args = dict(model=model, max_tokens=max_tokens, system=system, messages=[{"role": "user", "content": user}],
                output_config={"effort": effort})

    def meta(resp=None):
        u = getattr(resp, "usage", None)
        return {"model": model, "ms": round((time.perf_counter() - started) * 1000),
                "tokens": {"input": u.input_tokens if u else 0, "output": u.output_tokens if u else 0}}

    try:
        resp = client().messages.parse(**args, output_format=schema) if schema else client().messages.create(**args)
    except ValidationError as e:
        raise LLMError("schema", f"output did not match the schema: {e.error_count()} error(s): {e.errors()[0]['msg']}", meta()) from None
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError, anthropic.NotFoundError, anthropic.BadRequestError) as e:
        raise ConfigError(f"The API refused the request ({e.status_code}): {e.message}") from None
    except anthropic.APITimeoutError:
        raise LLMError("timeout", f"no answer within {TIMEOUT_S:g}s", meta()) from None
    except anthropic.RateLimitError:
        raise LLMError("rate_limit", "rate limited by the API", meta()) from None
    except anthropic.APIError as e:
        raise LLMError("api_error", type(e).__name__, meta()) from None
    if resp.stop_reason != "end_turn":
        raise LLMError("stopped", f"unusable output, stop_reason={resp.stop_reason}", meta(resp))
    if schema:
        if resp.parsed_output is None:
            raise LLMError("schema", "empty structured output", meta(resp))
        return resp.parsed_output.model_dump(), meta(resp)
    text = "".join(b.text for b in resp.content if b.type == "text").strip()
    if not text:
        raise LLMError("empty", "empty answer", meta(resp))
    return text, meta(resp)
