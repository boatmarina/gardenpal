"""Record the tokens every Claude call uses, so the admin view can show what AI costs per user.

Build clients with ``metered_client(...)`` instead of ``anthropic.Anthropic(...)``. Each
``messages.create`` / ``messages.stream`` call then notes its usage on the current request,
tagged with the signed-in user and the Flask endpoint (the feature). ``flush_ai_usage(db)``
writes the notes to ``ai_usage_log``; web.py calls it after every request, and explicitly
at the end of streamed responses, which finish after the request's own hooks have run.
"""

from datetime import datetime

import anthropic
from flask import g, has_request_context, request

# List prices in US dollars per million tokens: (input, output). Matched by prefix, so
# dated model ids ("claude-haiku-4-5-20251001") use their family's price. Cache reads are
# billed at 10% of the input price and 5-minute cache writes at 125%.
AI_PRICES_PER_MTOK = {
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-sonnet-4-6": (3.00, 15.00),
    "claude-haiku-4-5": (1.00, 5.00),
}


def price_for(model):
    """(input, output) dollars per million tokens for a model id, or None if unknown."""
    for prefix, price in AI_PRICES_PER_MTOK.items():
        if (model or "").startswith(prefix):
            return price
    return None


def estimate_cost(model, input_tokens, output_tokens, cache_read_tokens=0, cache_write_tokens=0):
    """Estimated dollars for some usage of one model, or None if the model's price is unknown."""
    price = price_for(model)
    if price is None:
        return None
    inp, out = price
    return (
        (input_tokens or 0) * inp
        + (output_tokens or 0) * out
        + (cache_read_tokens or 0) * inp * 0.1
        + (cache_write_tokens or 0) * inp * 1.25
    ) / 1_000_000


def _note(model, usage):
    if usage is None or not has_request_context():
        return
    user = g.get("user")
    try:
        user_id = user["id"] if user else None
    except (KeyError, TypeError):
        user_id = None
    entries = g.get("_ai_usage")
    if entries is None:
        entries = g._ai_usage = []
    entries.append({
        "user_id": user_id,
        "feature": request.endpoint or "unknown",
        "model": model or getattr(usage, "model", None) or "unknown",
        "input_tokens": int(getattr(usage, "input_tokens", 0) or 0),
        "output_tokens": int(getattr(usage, "output_tokens", 0) or 0),
        "cache_read_tokens": int(getattr(usage, "cache_read_input_tokens", 0) or 0),
        "cache_write_tokens": int(getattr(usage, "cache_creation_input_tokens", 0) or 0),
    })


def flush_ai_usage(db):
    """Write the usage noted on this request to ai_usage_log and commit. Never raises."""
    if not has_request_context():
        return
    entries = g.pop("_ai_usage", None)
    if not entries:
        return
    now = datetime.utcnow().isoformat(timespec="seconds")
    try:
        for e in entries:
            db.execute(
                "INSERT INTO ai_usage_log (user_id, feature, model, input_tokens, output_tokens,"
                " cache_read_tokens, cache_write_tokens, logged_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (e["user_id"], e["feature"], e["model"], e["input_tokens"], e["output_tokens"],
                 e["cache_read_tokens"], e["cache_write_tokens"], now),
            )
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


class _MeteredStream:
    """Wraps messages.stream(): notes the final message's usage when the block exits."""

    def __init__(self, manager, model):
        self._manager = manager
        self._model = model
        self._stream = None

    def __enter__(self):
        self._stream = self._manager.__enter__()
        return self._stream

    def __exit__(self, *exc):
        if exc[0] is None:
            try:
                final = self._stream.get_final_message()
                _note(self._model, getattr(final, "usage", None))
            except Exception:
                pass
        return self._manager.__exit__(*exc)


class _MeteredMessages:
    def __init__(self, inner):
        self._inner = inner

    def create(self, **kwargs):
        resp = self._inner.create(**kwargs)
        _note(kwargs.get("model"), getattr(resp, "usage", None))
        return resp

    def stream(self, **kwargs):
        return _MeteredStream(self._inner.stream(**kwargs), kwargs.get("model"))

    def __getattr__(self, name):
        return getattr(self._inner, name)


class _MeteredClient:
    def __init__(self, inner):
        self._inner = inner
        self.messages = _MeteredMessages(inner.messages)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def metered_client(**kwargs):
    """An Anthropic client whose message calls are recorded for the admin cost view."""
    return _MeteredClient(anthropic.Anthropic(**kwargs))
