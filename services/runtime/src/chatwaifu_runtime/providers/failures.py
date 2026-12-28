"""Bounded failure categories at the provider boundary, without payloads or URLs."""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass
from typing import cast

import httpx2


class ModelRouteFailure(RuntimeError):
    """A request rejected by the model route, independent of one source message."""

    def __init__(self, code: str, retry_seconds: int = 0) -> None:
        if not re.fullmatch(
            r"http_[45][0-9]{2}|quota_exhausted|timeout|route_paused|provider_error|invalid_output",
            code,
        ):
            code = "provider_error"
        self.code = code
        self.retry_seconds = retry_seconds
        super().__init__(code)


class ModelInputTooLarge(ValueError):
    """The input must be split or reduced, not retried unchanged."""


class ModelInputChanged(RuntimeError):
    """The exact sources or grants admitted for this request no longer apply."""


@dataclass(frozen=True)
class RoutePause:
    code: str
    retry_at: int | None

    @property
    def manual(self) -> bool:
        return self.retry_at is None

    @property
    def remaining(self) -> int:
        # Recheck manual holds without automatically admitting the next request.
        return 3600 if self.retry_at is None else max(0, math.ceil(self.retry_at - time.time()))


def extraction_error(response: httpx2.Response) -> ModelRouteFailure | ModelInputTooLarge:
    """Use only machine-readable categories. Never persist the error body."""
    status = response.status_code
    reasons: set[str] = set()
    if len(response.content) <= 8192:
        try:
            data: object = response.json()
        except ValueError:
            data = None
        if isinstance(data, dict):
            error = cast(dict[str, object], data).get("error")
            if isinstance(error, dict):
                for key in ("type", "code"):
                    value = cast(dict[str, object], error).get(key)
                    if isinstance(value, str):
                        reasons.add(value.casefold())
    if status == 413 or reasons & {"context_length_exceeded", "input_too_long"}:
        return ModelInputTooLarge("extraction_input_too_large")
    if status == 402 or reasons & {
        "insufficient_quota",
        "credit_balance_exhausted",
        "quota_exhausted",
        "billing_hard_limit_reached",
        "insufficient_balance",
    }:
        return ModelRouteFailure("quota_exhausted")
    if status == 429 or status == 408 or status >= 500:
        raw = response.headers.get("retry-after", "").strip()
        delay = int(raw) if raw.isdecimal() and len(raw) <= 9 else 300 if status == 429 else 60
        return ModelRouteFailure(f"http_{status}", min(3600, max(60, delay)))
    return ModelRouteFailure(f"http_{status}")


def model_failure_code(error: BaseException) -> str:
    if isinstance(error, ModelInputChanged):
        return "input_changed"
    if isinstance(error, ModelRouteFailure):
        return error.code
    if isinstance(error, (TimeoutError, httpx2.TimeoutException)):
        return "timeout"
    if isinstance(error, httpx2.HTTPStatusError):
        status = error.response.status_code
        if 400 <= status < 600:
            return f"http_{status}"
    return "provider_error"
