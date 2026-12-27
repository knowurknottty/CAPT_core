"""Narrow OpenRouter Chat Completions text SSE collector.

Only visible content enters the quarantine callback. This parser is not a
provider billing verifier or a completion authority, and never reconnects.
"""
from __future__ import annotations

import json
from . import provider_attempts as pa

TRANSPORT = "openrouter_sse_text_v1"
MAX_EVENT_BYTES = 256 * 1024
MAX_TEXT_BYTES = 2 * 1024 * 1024
MAX_EVENTS = 100_000
MAX_CAPTURES = 100_000
FINISH = {"stop", "length", "content_filter"}


class StreamInvalid(ValueError):
    pass


def _pairs(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise StreamInvalid("PROVIDER_SSE_DUPLICATE_FIELD")
        out[k] = v
    return out


class TextStream:
    def __init__(self, generation, emit, *, credential="", on_usage=None):
        self.generation = generation
        self.emit = emit
        self.on_usage = on_usage
        self.credential = credential
        self.pending = ""
        self.parts = []
        self.text_bytes = 0
        self.buffer = bytearray()
        self.lines = []
        self.event_size = 0
        self.events = 0
        self.done = False
        self.finish = None
        self.usage = None

    def _persist(self, text):
        if not text:
            return
        # Reject unpaired Unicode surrogates and bound the exact UTF-8 output.
        n = len(text.encode("utf-8"))
        if self.text_bytes + n > MAX_TEXT_BYTES:
            raise StreamInvalid("PROVIDER_SSE_TEXT_LIMIT")
        self.emit(text)
        self.text_bytes += n
        self.parts.append(text)

    def _visible(self, text):
        combined = self.pending + text
        self.pending = ""
        secret = self.credential
        if secret:
            # Known bearer key cannot cross the capture boundary, including
            # when split across events. Hold back only a possible key prefix.
            if secret in combined:
                raise StreamInvalid("PROVIDER_SSE_CREDENTIAL_ECHO")
            for n in range(min(len(secret)-1, len(combined)), 0, -1):
                if combined.endswith(secret[:n]):
                    self.pending = combined[-n:]
                    combined = combined[:-n]
                    break
        self._persist(combined)

    def _event(self):
        if not self.lines:
            return
        raw = b"\n".join(self.lines)
        self.lines.clear()
        self.event_size = 0
        self.events += 1
        if self.events > MAX_EVENTS or self.done:
            raise StreamInvalid("PROVIDER_SSE_EVENT_LIMIT_OR_AFTER_DONE")
        if raw == b"[DONE]":
            if self.finish is None:
                raise StreamInvalid("PROVIDER_SSE_DONE_WITHOUT_FINISH")
            self.done = True
            # A possible, incomplete credential prefix is not a full secret;
            # on normal termination it can be released. On interruption the
            # held suffix intentionally stays unpersisted.
            self._persist(self.pending)
            self.pending = ""
            return
        try:
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs)
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise StreamInvalid("PROVIDER_SSE_INVALID_JSON") from exc
        if not isinstance(data, dict) or data.get("error") is not None:
            raise StreamInvalid("PROVIDER_SSE_UPSTREAM_ERROR")
        if "id" in data:
            ident = pa.generation_id(data["id"])
            if ident is None or (self.generation is not None and ident != self.generation):
                raise StreamInvalid("PROVIDER_SSE_GENERATION_CONFLICT")
            self.generation = ident
        choices = data.get("choices")
        if not isinstance(choices, list) or len(choices) > 1:
            raise StreamInvalid("PROVIDER_SSE_CHOICE_INVALID")
        has_usage = data.get("usage") is not None
        if choices:
            ch = choices[0]
            if not isinstance(ch, dict) or type(ch.get("index", 0)) is not int or ch.get("index", 0) != 0:
                raise StreamInvalid("PROVIDER_SSE_CHOICE_INVALID")
            delta = ch.get("delta")
            if not isinstance(delta, dict) or any(delta.get(k) is not None for k in ("tool_calls", "function_call", "audio", "images", "refusal")):
                raise StreamInvalid("PROVIDER_SSE_NON_TEXT_DELTA")
            if delta.get("role") not in (None, "assistant"):
                raise StreamInvalid("PROVIDER_SSE_ROLE_INVALID")
            content = delta.get("content")
            if content is not None and not isinstance(content, str):
                raise StreamInvalid("PROVIDER_SSE_CONTENT_INVALID")
            finish = ch.get("finish_reason")
            if finish is not None and (not isinstance(finish, str) or finish not in FINISH):
                raise StreamInvalid("PROVIDER_SSE_FINISH_INVALID")
            if self.finish is not None:
                # OpenRouter repeats the finish in its content-free usage frame.
                if not has_usage or content or finish != self.finish:
                    raise StreamInvalid("PROVIDER_SSE_AFTER_FINISH")
            if content:
                self._visible(content)
            if finish is not None:
                self.finish = finish
        elif not has_usage:
            raise StreamInvalid("PROVIDER_SSE_EMPTY_CHOICE")
        if has_usage:
            usage = data["usage"]
            if self.finish is None or not isinstance(usage, dict) or self.usage is not None:
                raise StreamInvalid("PROVIDER_SSE_USAGE_INVALID")
            # Only allowlisted reported accounting fields, no raw metadata.
            self.usage = {"prompt_tokens": pa.token_count(usage.get("prompt_tokens")),
                          "completion_tokens": pa.token_count(usage.get("completion_tokens")),
                          "cost": pa.reported_cost(usage.get("cost", usage.get("cost_usd")))}
            if self.on_usage is not None:
                self.on_usage(self.usage)

    def feed(self, chunk):
        self.buffer.extend(chunk)
        while True:
            end = self.buffer.find(b"\n")
            if end < 0:
                if len(self.buffer) + self.event_size > MAX_EVENT_BYTES:
                    raise StreamInvalid("PROVIDER_SSE_FRAME_LIMIT")
                return
            line = bytes(self.buffer[:end])
            del self.buffer[:end+1]
            if line.endswith(b"\r"):
                line = line[:-1]
            if b"\r" in line or len(line) + self.event_size > MAX_EVENT_BYTES:
                raise StreamInvalid("PROVIDER_SSE_FRAME_INVALID")
            if not line:
                self._event()
            elif line.startswith(b":"):
                continue
            elif line.startswith(b"data:"):
                value = line[5:]
                if value.startswith(b" "):
                    value = value[1:]
                self.event_size += len(line) + 1
                self.lines.append(value)
            else:
                # Narrow data-only protocol; no event IDs/reconnect semantics.
                raise StreamInvalid("PROVIDER_SSE_FIELD_UNSUPPORTED")

    def result(self):
        # Conservative: a normal HTTP EOF, even with a finish, does not
        # substitute for the documented terminal sentinel in this transport.
        if self.buffer or self.lines or not self.done:
            raise StreamInvalid("PROVIDER_SSE_INCOMPLETE")
        if self.finish == "content_filter":
            raise StreamInvalid("PROVIDER_SSE_CONTENT_FILTERED")
        return {"id": self.generation,
                "choices": [{"message": {"content": "".join(self.parts)}, "finish_reason": self.finish}],
                "usage": self.usage or {}}
