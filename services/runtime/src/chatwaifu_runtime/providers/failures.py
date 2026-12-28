"""Bounded failure categories at the provider boundary, without payloads or URLs."""

from __future__ import annotations

import re

import httpx2


class ModelRouteFailure(RuntimeError):
    """A request rejected by the model route, independent of one source message."""

    def __init__(self, code: str, retry_seconds: int = 0) -> None:
        if not re.fullmatch(
            r"http_[45][0-9]{2}|quota_exhausted|timeout|route_paused|provider_error", code
        ):
            code = "provider_error"
        self.code = code
        self.retry_seconds = retry_seconds
        super().__init__(code)


def model_failure_code(error: BaseException) -> str:
    if isinstance(error, ModelRouteFailure):
        return error.code
    if isinstance(error, (TimeoutError, httpx2.TimeoutException)):
        return "timeout"
    if isinstance(error, httpx2.HTTPStatusError):
        status = error.response.status_code
        if 400 <= status < 600:
            return f"http_{status}"
    return "provider_error"
