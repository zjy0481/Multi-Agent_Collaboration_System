"""Route-aware input accounting. Estimates are never reported as billed tokens."""
from dataclasses import dataclass
import json
import math


# DeepSeek V4 routes advertised with a 1M context. Unknown proxies use a
# conservative fallback unless the operator supplies their actual limits.
_DEEPSEEK_WINDOWS = {
    "deepseek": {"deepseek-flash", "deepseek-v4.1-flash", "deepseek-v4-flash",
                 "deepseek-v4-flash-vision-exp", "deepseek-v4-pro"},
    "opencode": {"deepseek-v4.1-flash", "deepseek-v4-pro", "deepseek-v4-flash"},
}


@dataclass(frozen=True)
class ContextPolicy:
    window: int
    output: int
    work_context_tokens: int | None = None

    @classmethod
    def for_model(cls, model, context_window_tokens=None, output_reserve_tokens=None, work_context_tokens=None):
        route = getattr(model, "identity", {})
        large = route.get("model") in _DEEPSEEK_WINDOWS.get(route.get("mode"), ())
        window = context_window_tokens if context_window_tokens is not None else (1_000_000 if large else 65_536)
        if type(window) is not int or not 0 < window < 2**31:
            raise ValueError("runtime.context_window_tokens must be a positive 32-bit integer")
        output = output_reserve_tokens
        if output is None:
            output = 393_216 if large and window >= 1_000_000 else min(65_536, max(1, window // 4))
        if type(output) is not int or not 0 < output < window - cls.headroom(window):
            raise ValueError("runtime.output_reserve_tokens must leave room for input and safety headroom")
        if work_context_tokens is not None and (
                type(work_context_tokens) is not int or not 0 < work_context_tokens <= window):
            raise ValueError("runtime.work_context_tokens must be a positive integer within the model window")
        return cls(window, output, work_context_tokens)

    @property
    def work_target(self):
        """Working-set cost target including tool schemas. Never relax the model limit."""
        if self.work_context_tokens is None and self.window < 1_000_000:
            return None
        return min(self.trigger, self.work_context_tokens or 256 * 1024)

    @staticmethod
    def headroom(window):
        return min(65_536, max(1, window // 16))

    @property
    def limit(self):
        return self.window - self.output - self.headroom(self.window)

    @property
    def trigger(self):
        # DeepSeek Harness compaction-basic pressure policy.
        return min(self.window * 4 // 5, self.limit)


class TokenMeter:
    """One turn on one model. Bound the effect of missing or atypical usage."""

    def __init__(self, policy):
        self.policy = policy
        self.scale = None

    @staticmethod
    def units(items):
        if not items:
            return 0
        # UTF-8 gives CJK more weight than ASCII. Allow for per-message framing.
        raw = json.dumps(items, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return (len(raw) + 2) // 3 + len(items) * 4

    def estimate(self, items):
        return math.ceil(self.units(items) * (self.scale or 1.0))

    def observe(self, prompt_tokens, messages, tools):
        if type(prompt_tokens) is int and 0 < prompt_tokens <= self.policy.window:
            units = self.units(messages) + self.units(tools)
            if units:
                sample = min(2.0, max(0.8, prompt_tokens / units))
                self.scale = sample if self.scale is None else (self.scale + sample) / 2

    def measures(self, messages, tools):
        tool_tokens = self.estimate(tools)
        return {"context_window_tokens": self.policy.window, "output_reserve_tokens": self.policy.output,
                "input_limit_tokens": self.policy.limit, "tool_tokens": tool_tokens,
                "estimated_input_tokens": self.estimate(messages) + tool_tokens, "calibrated": self.scale is not None}
