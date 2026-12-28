"""Leased indexing with cancellation, policy fencing and compensating index cleanup."""

from __future__ import annotations

import asyncio
import logging
from typing import Protocol

from chatwaifu_protocol.base import JsonObject

from chatwaifu_runtime.knowledge.contracts import Projection, Record
from chatwaifu_runtime.providers.admission import guard_model_send, work_class
from chatwaifu_runtime.providers.failures import (
    ModelInputChanged,
    ModelRouteFailure,
    model_failure_code,
)
from chatwaifu_runtime.providers.metering import ModelTrace, model_scope

PROVIDER_BACKOFF_CODES = (
    "ExtractionRateLimited",
    "provider_http_401",
    "provider_http_403",
    "provider_http_429",
    "provider_http_408",
    "provider_quota_exhausted",
    "provider_timeout",
    "provider_route_paused",
    "provider_invalid_output",
    "provider_error",
    "knowledge_embedding_changed_rebuild_required",
    "embedding_route_changed",
)


INVALID_PROJECTION_CODES = (
    "knowledge_model_schema_invalid",
    "knowledge_embedding_invalid",
    "knowledge_embedding_dimension_changed",
    "projection_missing_current_evidence",
    "projection_unknown_endpoint",
    "projection_outside_room",
)


def _failure_code(error: Exception) -> str:
    code = model_failure_code(error)
    if code != "provider_error" or isinstance(error, ModelRouteFailure):
        return code if code == "provider_error" else "provider_" + code
    if str(error) in (*PROVIDER_BACKOFF_CODES, *INVALID_PROJECTION_CODES):
        return str(error)
    return type(error).__name__[:80]


def _retry_seconds(error: Exception) -> int:
    if isinstance(error, ModelRouteFailure):
        return error.retry_seconds
    headers = getattr(getattr(error, "response", None), "headers", {})
    try:
        return int(headers.get("retry-after", 0))
    except (TypeError, ValueError):
        return 0


class GraphIndex(Protocol):
    async def close(self) -> None: ...
    async def index(self, owner: str, record: Record) -> Projection: ...
    async def remove(self, owner: str, record: Record) -> None: ...
    async def search(
        self, owner: str, question: str, rooms: list[str], limit: int = 30
    ) -> list[str]: ...


class IndexJobs(Protocol):
    async def claim(self) -> JsonObject | None: ...
    async def renew(self, job: JsonObject) -> bool: ...
    async def publish(self, job: JsonObject, projection: Projection) -> bool: ...
    async def complete_removal(self, job: JsonObject) -> bool: ...
    async def fail(
        self,
        job: JsonObject,
        cancelled: bool = False,
        error_code: str = "index_failed",
        *,
        retry_seconds: int = 0,
    ) -> None: ...
    async def versions(self, owner: str, record_id: str) -> list[Record]: ...


class KnowledgeIndexer:
    def __init__(self, jobs: IndexJobs, index: GraphIndex, *, lease_interval: float = 30) -> None:
        self.jobs, self.index = jobs, index
        self.lease_interval = lease_interval
        self.last_error_code: str | None = None

    async def run_once(self) -> bool:
        self.last_error_code = None
        job = await self.jobs.claim()
        if job is None:
            return False
        record = Record.model_validate(job["record"])
        owner = str(job["owner"])
        current = asyncio.current_task()
        assert current is not None

        lease_lost = False

        async def check_lease() -> None:
            if not await self.jobs.renew(job):
                raise ModelInputChanged("graph_lease_changed")

        async def process() -> None:
            work_class.set("historical" if job.get("historical") else "background")
            if job["action"] == "remove":
                for previous in await self.jobs.versions(owner, record.record_id):
                    await self.index.remove(owner, previous)
                if not await self.jobs.complete_removal(job):
                    await self.jobs.fail(job, cancelled=True)
            else:
                with guard_model_send(check_lease):
                    projection = await self.index.index(owner, record)
                if not await self.jobs.publish(job, projection):
                    await self.index.remove(owner, record)
                    # A stale secondary citation must not cause an immediate paid retry loop.
                    await self.jobs.fail(job, error_code="projection_not_current")

        # A revoked lease cancels only its episode, never the long-running worker task.
        with model_scope(ModelTrace(owner=owner, job_id=str(job["job_id"]))):
            episode = asyncio.create_task(process())

        async def renew() -> None:
            nonlocal lease_lost
            while True:
                await asyncio.sleep(self.lease_interval)
                try:
                    renewed = await self.jobs.renew(job)
                except Exception as error:
                    # An uncertain lease cannot authorize more work. Release only our
                    # own active ticket; fail() is a no-op after a successful commit.
                    logging.getLogger(__name__).warning(
                        "knowledge_lease_renewal_failed",
                        extra={"error_code": type(error).__name__, "job_id": job["job_id"]},
                    )
                    renewed = False
                if not renewed:
                    lease_lost = True
                    episode.cancel()
                    return

        heartbeat = asyncio.create_task(renew())
        try:
            await episode
            return True
        except ModelInputChanged:
            await self.jobs.fail(job, cancelled=True)
            return True
        except asyncio.CancelledError:
            # External shutdown still propagates, including a race with policy revocation.
            await asyncio.shield(self.jobs.fail(job, cancelled=True))
            if not lease_lost or current.cancelling():
                raise
            return True
        except Exception as error:
            self.last_error_code = _failure_code(error)
            logging.getLogger(__name__).warning(
                "knowledge_index_failed",
                extra={"error_code": self.last_error_code, "job_id": job["job_id"]},
            )
            await self.jobs.fail(
                job, error_code=self.last_error_code, retry_seconds=_retry_seconds(error)
            )
            return True
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)
