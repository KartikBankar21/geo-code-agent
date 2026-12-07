import os
import random
import threading
import time
from collections import deque

import groq
from groq import Groq

from packages.agent.llm.base import LLMProvider
from packages.observability.otel import get_meter, traced_span

DEFAULT_MODEL = "openai/gpt-oss-20b"

_meter = get_meter("geo-agent.llm")
_concurrent_llm_gauge = _meter.create_up_down_counter(
    name="geo_agent.llm.concurrent_requests",
    description="Active concurrent Groq API requests",
    unit="1",
)
_token_counter = _meter.create_counter(
    name="geo_agent.llm.tokens",
    description="LLM tokens consumed by direction (prompt vs completion)",
    unit="1",
)
_llm_duration = _meter.create_histogram(
    name="geo_agent.llm.duration_seconds",
    description="Groq API inference latency in seconds",
    unit="s",
)
_rate_limit_counter = _meter.create_counter(
    name="geo_agent.llm.rate_limits",
    description="Count of HTTP 429 rate-limit responses from Groq",
    unit="1",
)
_retry_counter = _meter.create_counter(
    name="geo_agent.llm.retries",
    description="Count of retry attempts on transient/rate-limit Groq errors",
    unit="1",
)


class GroqRateLimiter:
    """
    Thread-safe concurrency and sliding-window RPM/TPM rate controller.
    Limits are configured via environment variables so provider tier quotas
    are never hardcoded.
    """

    def __init__(
        self,
        max_concurrency: int | None = None,
        rpm_limit: int | None = None,
        tpm_limit: int | None = None,
    ):
        self.max_concurrency = max(
            1,
            max_concurrency
            if max_concurrency is not None
            else int(os.getenv("GROQ_MAX_CONCURRENCY", "2")),
        )
        self.rpm_limit = max(
            0,
            rpm_limit
            if rpm_limit is not None
            else int(os.getenv("GROQ_RPM_LIMIT", "0")),
        )
        self.tpm_limit = max(
            0,
            tpm_limit
            if tpm_limit is not None
            else int(os.getenv("GROQ_TPM_LIMIT", "0")),
        )

        self.semaphore = threading.BoundedSemaphore(self.max_concurrency)
        self._window_lock = threading.Lock()
        self._request_timestamps: deque[float] = deque()
        self._token_events: deque[tuple[float, int]] = deque()

    def _prune(self, now: float) -> None:
        cutoff = now - 60.0
        while self._request_timestamps and self._request_timestamps[0] <= cutoff:
            self._request_timestamps.popleft()
        while self._token_events and self._token_events[0][0] <= cutoff:
            self._token_events.popleft()

    def wait_for_budget(self, estimated_tokens: int) -> None:
        if self.rpm_limit <= 0 and self.tpm_limit <= 0:
            return

        while True:
            sleep_for = 0.0
            with self._window_lock:
                now = time.monotonic()
                self._prune(now)

                if self.rpm_limit > 0 and len(self._request_timestamps) >= self.rpm_limit:
                    sleep_for = max(sleep_for, (self._request_timestamps[0] + 60.0) - now)

                if self.tpm_limit > 0:
                    used_tokens = sum(t for _, t in self._token_events)
                    if used_tokens + estimated_tokens > self.tpm_limit and self._token_events:
                        sleep_for = max(sleep_for, (self._token_events[0][0] + 60.0) - now)

                if sleep_for <= 0.0:
                    self._request_timestamps.append(now)
                    if self.tpm_limit > 0:
                        self._token_events.append((now, estimated_tokens))
                    return

            time.sleep(min(sleep_for + 0.05, 5.0))

    def record_actual_tokens(self, estimated_tokens: int, actual_tokens: int) -> None:
        if self.tpm_limit <= 0:
            return
        delta = actual_tokens - estimated_tokens
        if delta != 0:
            with self._window_lock:
                self._token_events.append((time.monotonic(), delta))


def _parse_retry_after_seconds(exc: Exception) -> float | None:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if not headers:
        return None

    retry_after = headers.get("retry-after") or headers.get("Retry-After")
    if retry_after:
        try:
            return max(0.0, float(retry_after))
        except ValueError:
            pass

    reset_req = headers.get("x-ratelimit-reset-requests")
    if reset_req and reset_req.endswith("s"):
        try:
            return max(0.0, float(reset_req[:-1]))
        except ValueError:
            pass

    return None


class GroqProvider(LLMProvider):
    """Groq implementation with bounded concurrency, RPM/TPM control, and 429 backoff."""

    def __init__(self, rate_limiter: GroqRateLimiter | None = None):
        api_key = os.getenv("GROQ_API_KEY")
        if not api_key:
            raise RuntimeError("GROQ_API_KEY is not set")

        self.client = Groq(api_key=api_key, max_retries=0)
        self.model = os.getenv("GROQ_MODEL", DEFAULT_MODEL)
        self.max_tokens = int(os.getenv("GROQ_MAX_TOKENS", "1024"))
        self.max_retries = max(0, int(os.getenv("GROQ_MAX_RETRIES", "4")))
        self.backoff_base = float(os.getenv("GROQ_BACKOFF_BASE_SECONDS", "1.0"))
        self.backoff_max = float(os.getenv("GROQ_BACKOFF_MAX_SECONDS", "30.0"))
        self.rate_limiter = rate_limiter or GroqRateLimiter()

    def _is_retryable(self, exc: Exception) -> tuple[bool, bool]:
        """Return (is_retryable, is_rate_limit)."""
        if isinstance(exc, groq.RateLimitError):
            return True, True
        if isinstance(exc, (groq.APITimeoutError, groq.APIConnectionError)):
            return True, False
        if isinstance(exc, groq.APIStatusError):
            status = getattr(exc, "status_code", None)
            if status == 429:
                return True, True
            if status in {500, 502, 503, 504}:
                return True, False
        return False, False

    def generate(self, prompt: str) -> str:
        kwargs = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": self.max_tokens,
        }

        if "gpt-oss" in self.model:
            kwargs["reasoning_effort"] = "low"

        estimated_tokens = max(1, len(prompt) // 4) + self.max_tokens

        with traced_span("llm.groq.generate", {"gen_ai.request.model": self.model}) as span:
            for attempt in range(self.max_retries + 1):
                self.rate_limiter.wait_for_budget(estimated_tokens)

                with self.rate_limiter.semaphore:
                    _concurrent_llm_gauge.add(1, {"model": self.model})
                    start = time.perf_counter()
                    try:
                        response = self.client.chat.completions.create(**kwargs)
                    except Exception as exc:
                        elapsed = time.perf_counter() - start
                        _llm_duration.record(elapsed, {"model": self.model, "status": "error"})
                        retryable, is_rate_limit = self._is_retryable(exc)
                        if is_rate_limit:
                            _rate_limit_counter.add(1, {"model": self.model})

                        if not retryable or attempt >= self.max_retries:
                            raise

                        _retry_counter.add(
                            1,
                            {
                                "model": self.model,
                                "reason": "rate_limit" if is_rate_limit else "transient",
                            },
                        )
                        header_wait = _parse_retry_after_seconds(exc)
                        exp_backoff = min(
                            self.backoff_max,
                            self.backoff_base * (2 ** attempt),
                        )
                        jitter = random.uniform(0.0, min(0.5, exp_backoff * 0.25))
                        delay = max(header_wait or 0.0, exp_backoff) + jitter
                    else:
                        elapsed = time.perf_counter() - start
                        _llm_duration.record(elapsed, {"model": self.model, "status": "ok"})

                        usage = getattr(response, "usage", None)
                        if usage is not None:
                            prompt_tokens = getattr(usage, "prompt_tokens", 0) or 0
                            completion_tokens = getattr(usage, "completion_tokens", 0) or 0
                            span.set_attribute("gen_ai.usage.input_tokens", prompt_tokens)
                            span.set_attribute("gen_ai.usage.output_tokens", completion_tokens)
                            _token_counter.add(
                                prompt_tokens, {"model": self.model, "type": "prompt"}
                            )
                            _token_counter.add(
                                completion_tokens, {"model": self.model, "type": "completion"}
                            )
                            self.rate_limiter.record_actual_tokens(
                                estimated_tokens, prompt_tokens + completion_tokens
                            )

                        text = response.choices[0].message.content
                        if not text:
                            raise RuntimeError("Groq returned an empty response.")

                        return text.strip()
                    finally:
                        _concurrent_llm_gauge.add(-1, {"model": self.model})

                # Sleep OUTSIDE the concurrency semaphore so waiting retries
                # do not block other workflows' live requests.
                time.sleep(delay)

            raise RuntimeError("Groq request exhausted retries.")