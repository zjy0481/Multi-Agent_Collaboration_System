"""Read one Chat Completions SSE response. Only a validated, finished batch can leave this module."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from io import StringIO
import json
import logging
import math

import httpx


logger = logging.getLogger(__name__)
MAX_EVENT_BYTES = 2 * 1024 * 1024
MAX_OUTPUT_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True)
class StreamOptions:
    enabled: bool | None = None
    connect_seconds: float = 15
    write_seconds: float = 30
    first_output_seconds: float = 180
    idle_seconds: float = 180
    max_output_tokens: int | None = None

    @classmethod
    def parse(cls, settings):
        if not isinstance(settings, dict) or settings.keys() - cls.__dataclass_fields__.keys():
            raise ValueError("Invalid llm.toml [stream] configuration")
        for name, value in settings.items():
            if name == "enabled":
                valid = type(value) is bool
            elif name == "max_output_tokens":
                valid = type(value) is int and 0 < value <= 2**31 - 1
            else:
                valid = type(value) in (int, float) and 0 < value <= 2**31 - 1 and math.isfinite(value)
            if not valid:
                raise ValueError(f"Invalid llm.toml stream.{name}")
        return cls(**settings)


class StreamError(Exception):
    """Incomplete or malformed SSE. Never include provider-supplied data in this error."""


def _unique_keys(pairs):
    # Choosing either the first or the last duplicate could silently change the requested operation.
    result = dict(pairs)
    if len(pairs) != len(result):
        raise StreamError
    return result


def _validate_arguments(text):
    args = json.loads(text, object_pairs_hook=_unique_keys)
    if not isinstance(args, dict):
        raise StreamError
    # Reject non-finite numbers and unpaired escaped surrogates before persisting any part of the batch.
    json.dumps(args, ensure_ascii=False, allow_nan=False).encode("utf-8")


async def _chunks(response, check_deadline):
    # An already buffered response may yield many frames without ever suspending the task.
    count = 0
    async for chunk in response.aiter_bytes():
        for i in range(0, len(chunk), 65536):
            count += 1
            if count % 64 == 0:
                await asyncio.sleep(0)
            check_deadline()
            yield chunk[i:i + 65536]
    check_deadline()


async def _read_body(response, check_deadline):
    body = bytearray()
    async for chunk in _chunks(response, check_deadline):
        if len(body) + len(chunk) > MAX_OUTPUT_BYTES:
            raise StreamError
        body.extend(chunk)
    return bytes(body)


async def _events(response, check_deadline):
    """Bound unfinished lines too. Use strict UTF-8 so a torn character cannot change a tool argument."""
    pending = bytearray()
    size = 0
    data = []
    skip_lf = False
    first = True
    async for chunk in _chunks(response, check_deadline):
        for part in chunk.splitlines(keepends=True):
            if skip_lf and part == b"\n":
                skip_lf = False
                continue
            skip_lf = part.endswith(b"\r")
            if len(pending) + len(part) > MAX_EVENT_BYTES:
                raise StreamError
            pending.extend(part)
            if not part.endswith((b"\r", b"\n")):
                continue
            line = pending.rstrip(b"\r\n")
            pending.clear()
            if first:
                line = line.removeprefix(b"\xef\xbb\xbf")
                first = False
            if not line:
                if data:
                    yield b"\n".join(data).decode("utf-8")
                data.clear()
                size = 0
            elif line.startswith(b"data:"):
                size += len(line)
                if size > MAX_EVENT_BYTES:
                    raise StreamError
                data.append(line[5:].removeprefix(b" "))


class _Choice:
    """Assemble one choice; parallel calls can arrive interleaved or out of order."""

    def __init__(self):
        self.content = StringIO()
        self.reasoning = StringIO()
        self.calls = {}
        self.finish = None
        self.usage = {}
        self.size = 0

    def _fragment(self, target, text):
        if text is None:
            return False
        if not isinstance(text, str):
            raise StreamError
        self.size += len(text.encode("utf-8"))
        if self.size > MAX_OUTPUT_BYTES:
            raise StreamError
        target.write(text)
        return bool(text.strip())

    def _call(self, part):
        if not isinstance(part, dict) or part.get("type") not in ("function", None):
            raise StreamError
        index = part.get("index")
        if type(index) is not int or not 0 <= index < 256:
            raise StreamError
        if index not in self.calls:
            self.calls[index] = {"id": None, "name": StringIO(), "arguments": StringIO()}
        call = self.calls[index]
        ident = part.get("id")
        if ident is not None:
            if (not isinstance(ident, str) or not ident.strip() or len(ident.encode("utf-8")) > 1024
                    or call["id"] not in (None, ident)):
                raise StreamError
            call["id"] = ident
        function = part.get("function", {})
        if not isinstance(function, dict):
            raise StreamError
        name = function.get("name")
        # Some gateways repeat the complete id/name pair on every arguments chunk.
        changed = False if ident and name == call["name"].getvalue() else self._fragment(call["name"], name)
        return self._fragment(call["arguments"], function.get("arguments")) or changed

    def add(self, frame):
        if not isinstance(frame, dict) or frame.get("error") is not None:
            raise StreamError
        if isinstance(frame.get("usage"), dict):
            self.usage = frame["usage"]
        choices = frame.get("choices", [])
        if not choices:
            return [], ""
        if not isinstance(choices, list) or len(choices) != 1 or self.finish:
            raise StreamError
        choice = choices[0]
        if not isinstance(choice, dict) or choice.get("index", 0) != 0:
            raise StreamError
        delta = choice.get("delta", {})
        if not isinstance(delta, dict) or delta.get("role") not in (None, "assistant"):
            raise StreamError
        stages = []
        thought = delta.get("reasoning_content") or delta.get("reasoning")
        if self._fragment(self.reasoning, thought):
            stages.append("reasoning")
        if self._fragment(self.content, delta.get("content")):
            stages.append("answer")
        calls = delta.get("tool_calls")
        if calls is not None:
            if not isinstance(calls, list):
                raise StreamError
            for part in calls:
                if self._call(part):
                    stages.append("tool")
        self.finish = choice.get("finish_reason")
        if self.finish not in (None, "stop", "tool_calls", "length"):
            raise StreamError
        return stages, thought or ""

    def complete(self):
        if self.finish != ("tool_calls" if self.calls else "stop"):
            raise StreamError
        content = self.content.getvalue()
        message = {"role": "assistant", "content": content or None}
        if self.reasoning.tell():
            message["reasoning_content"] = self.reasoning.getvalue()
        if self.calls:
            tools = []
            ids = set()
            for index in range(len(self.calls)):
                part = self.calls.get(index)
                if not part or not part["id"] or part["id"] in ids:
                    raise StreamError
                ids.add(part["id"])
                name, args = part["name"].getvalue(), part["arguments"].getvalue()
                if not name.strip():
                    raise StreamError
                _validate_arguments(args)
                tools.append({"id": part["id"], "type": "function", "function": {"name": name, "arguments": args}})
            message["tool_calls"] = tools
        elif not content.strip():
            raise StreamError
        return {"choices": [{"message": message}], "usage": self.usage}


def _proxy_response(data, metrics):
    """Normalize a gateway's one-shot JSON reply through the same completion checks as SSE."""
    if (not isinstance(data["choices"], list) or len(data["choices"]) != 1
            or data.get("error") is not None):
        raise StreamError
    choice = data["choices"][0]
    message = choice["message"]
    if not isinstance(message, dict) or message.get("role") != "assistant":
        raise StreamError
    calls = message.get("tool_calls")
    end = choice.get("finish_reason")
    if end == "length":
        metrics["stream_failure"] = "length"
    if calls:
        # A proxy may omit indices in JSON. Never repair conflicting metadata or infer
        # completion of a side effect from a syntactically valid argument object.
        if not isinstance(calls, list) or end != "tool_calls":
            raise StreamError
        batch = []
        for index, call in enumerate(calls):
            if not isinstance(call, dict) or call.get("type") != "function":
                raise StreamError
            position = call.get("index", index)
            if type(position) is not int or position != index:
                raise StreamError
            batch.append({**call, "index": index})
        message = {**message, "tool_calls": batch}
    elif "finish_reason" not in choice:
        end = "stop"  # Some text-only gateways omit the field.
    result = _Choice()
    result.add({"choices": [{"index": choice.get("index", 0), "delta": message, "finish_reason": end}],
                "usage": data.get("usage")})
    return result.complete()


class StreamAttempt:
    """The idle timer and the activity view share one monotonic clock, independent of HTTP heartbeats."""

    def __init__(self, options, started, timestamp, callback, timeout=None):
        self.options = options
        self.started = started
        self.timestamp = timestamp
        self.callback = callback
        self.clock = asyncio.get_running_loop().time
        self.first = timeout or options.first_output_seconds
        self.idle = timeout or options.idle_seconds
        self.last = None
        self.longest = 0
        self.http_status = None
        self.metrics = {"streamed": True}
        self.usage = {}
        self.tail = ""
        self.pending_chars = 0

    def _notice(self, phase):
        if not self.callback:
            return
        try:
            self.callback({
                "phase": phase, "started_at": self.timestamp,
                "last_output_at": None if self.last is None else self.timestamp + (self.last - self.started),
                "idle_timeout_seconds": self.first if self.last is None else self.idle,
                "repetitive": self.metrics.get("repetitive", False),
            })
        except Exception:
            logger.warning("Could not update the stream activity indicator")
            self.callback = None

    def _progress(self, stages, thought, timer):
        now = self.clock()
        self.longest = max(self.longest, now - (self.last if self.last is not None else self.started))
        self.last = now
        timer.reschedule(now + self.idle)
        elapsed = round((now - self.started) * 1000, 2)
        self.metrics.setdefault("first_output_ms", elapsed)
        self.metrics["last_output_ms"] = elapsed
        for phase in stages:
            self.metrics.setdefault(f"first_{phase}_ms", elapsed)
        if thought and not self.metrics.get("repetitive"):
            # A bounded, advisory signal. Never stop valid output based on repetition alone.
            self.tail = (self.tail + thought)[-4096:]
            self.pending_chars += len(thought)
            if self.pending_chars >= 1024 and len(self.tail) == 4096:
                self.pending_chars = 0
                # Non-power-of-two periods (e.g. a repeated sentence) also qualify.
                if self.tail[:3072] in self.tail[1:]:
                    self.metrics["repetitive"] = True
        self._notice(stages[-1])

    async def request(self, client, url, payload, headers, deadline):
        timeout = httpx.Timeout(read=max(self.first, self.idle), connect=self.options.connect_seconds,
                                write=self.options.write_seconds, pool=self.options.connect_seconds)
        self._notice("waiting")
        timer = asyncio.timeout_at(self.started + self.first)
        choice = _Choice()

        def check_deadline():
            now = self.clock()
            if deadline is not None and now >= deadline and deadline <= timer.when():
                raise TimeoutError
            if now >= timer.when():
                raise httpx.ReadTimeout("Model stream idle")

        try:
            async with timer:
                async with client.stream("POST", url, json=payload, headers=headers, timeout=timeout) as response:
                    self.http_status = response.status_code
                    self.metrics["headers_ms"] = round((self.clock() - self.started) * 1000, 2)
                    check_deadline()
                    if not response.is_success:
                        if response.status_code in (400, 413, 422):
                            body = await _read_body(response, check_deadline)
                            return httpx.Response(response.status_code, content=body), None
                        return response, None
                    if "application/json" in response.headers.get("content-type", "").lower():
                        # Some compatible gateways ignore stream=true. Consume this response exactly once.
                        self.metrics["streamed"] = False
                        data = json.loads(await _read_body(response, check_deadline), object_pairs_hook=_unique_keys)
                        self.usage = data.get("usage")
                        return response, _proxy_response(data, self.metrics)
                    async for raw in _events(response, check_deadline):
                        check_deadline()
                        if raw.strip() == "[DONE]":
                            self.metrics["done_ms"] = round((self.clock() - self.started) * 1000, 2)
                            if choice.finish == "length":
                                self.metrics["stream_failure"] = "length"
                            return response, choice.complete()
                        if raw.strip():
                            stages, thought = choice.add(json.loads(raw, object_pairs_hook=_unique_keys))
                            if stages:
                                self._progress(stages, thought, timer)
                    self.metrics["stream_failure"] = "unexpected_eof"
                    raise StreamError
        except TimeoutError:
            if not timer.expired():
                raise
            raise httpx.ReadTimeout("Model stream idle") from None
        except (ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError):
            raise StreamError from None
        finally:
            if choice.usage:
                self.usage = choice.usage
            gap = self.clock() - (self.last if self.last is not None else self.started)
            self.metrics["max_silence_ms"] = round(max(self.longest, gap) * 1000, 2)
