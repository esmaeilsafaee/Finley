#!/usr/bin/env python3
"""Request tracing for Finley.

Collects per-call spans for one address lookup. Optionally persists the
full trace package to S3 (set S3_TRACES_BUCKET env var to enable).

Callers that want tracing:
    from finley.utils.Tracer import RequestTracer, set_tracer

    tracer = RequestTracer(address="123 Main St")
    set_tracer(tracer)
    result = await Calla().fetch(address)   # Calla calls get_tracer() internally
    await tracer.finalize(response_payload=result, success=True)

Callers that don't care: just don't call set_tracer(). All get_tracer()
calls return None and the tracing path is a no-op.
"""

import asyncio
import json
import os
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .Logger import log


_current_tracer: ContextVar[Optional["RequestTracer"]] = ContextVar(
    "finley_tracer", default=None
)


def get_tracer() -> Optional["RequestTracer"]:
    return _current_tracer.get()


def set_tracer(tracer: Optional["RequestTracer"]) -> None:
    _current_tracer.set(tracer)


@dataclass
class Span:
    source: str
    span_type: str
    started_at: str
    ended_at: str
    duration_ms: int
    input: Dict[str, Any]
    output: Dict[str, Any]
    model: Optional[str] = None
    tokens: Optional[Dict[str, int]] = None
    error: Optional[str] = None
    success: bool = True


class RequestTracer:
    def __init__(self, address: str = "", endpoint: str = "finley") -> None:
        self.trace_id = str(uuid.uuid4())
        self.endpoint = endpoint
        self.address = address
        self.started_at = datetime.now(timezone.utc).isoformat()
        self.spans: List[Span] = []
        self._start_time = time.time()
        self.response_payload: Optional[Dict[str, Any]] = None
        self.success = True
        self.error: Optional[str] = None
        self.total_duration_ms = 0
        self._finalized = False

    def add_span(
        self,
        source: str,
        span_type: str,
        input_data: Dict[str, Any],
        output_data: Dict[str, Any],
        *,
        model: Optional[str] = None,
        tokens: Optional[Dict[str, int]] = None,
        error: Optional[str] = None,
        started_at: Optional[str] = None,
        duration_ms: int = 0,
    ) -> Span:
        now = datetime.now(timezone.utc).isoformat()
        span = Span(
            source=source,
            span_type=span_type,
            started_at=started_at or now,
            ended_at=now,
            duration_ms=duration_ms,
            input=input_data,
            output=output_data,
            model=model,
            tokens=tokens,
            error=error,
            success=error is None,
        )
        self.spans.append(span)
        return span

    async def finalize(
        self,
        response_payload: Optional[Dict[str, Any]] = None,
        success: bool = True,
        error: Optional[str] = None,
    ) -> None:
        if self._finalized:
            return
        self._finalized = True
        self.total_duration_ms = int((time.time() - self._start_time) * 1000)
        self.response_payload = response_payload
        self.success = success
        self.error = error
        await self._save_to_s3()

    def _build_package(self) -> Dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "endpoint": self.endpoint,
            "address": self.address,
            "started_at": self.started_at,
            "total_duration_ms": self.total_duration_ms,
            "success": self.success,
            "error": self.error,
            "spans_count": len(self.spans),
            "spans": [
                {
                    "source": s.source,
                    "span_type": s.span_type,
                    "model": s.model,
                    "started_at": s.started_at,
                    "ended_at": s.ended_at,
                    "duration_ms": s.duration_ms,
                    "input": s.input,
                    "output": s.output,
                    "tokens": s.tokens,
                    "error": s.error,
                    "success": s.success,
                }
                for s in self.spans
            ],
            "response": self.response_payload,
        }

    async def _save_to_s3(self) -> Optional[str]:
        bucket = os.getenv("S3_TRACES_BUCKET")
        if not bucket:
            return None
        try:
            import boto3
            region = os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION", "us-west-1")
            env = os.getenv("ENVIRONMENT_NAME", "dev")
            now = datetime.now(timezone.utc)
            key = f"traces/finley/{env}/{now.year}/{now.month:02d}/{now.day:02d}/{self.trace_id}.json"
            data = json.dumps(self._build_package(), default=str, ensure_ascii=False).encode("utf-8")
            s3 = boto3.client("s3", region_name=region)
            await asyncio.to_thread(
                s3.put_object, Bucket=bucket, Key=key, Body=data, ContentType="application/json"
            )
            log.info(f"Trace {self.trace_id} → s3://{bucket}/{key}", "Tracer")
            return key
        except Exception as e:
            log.error(f"Trace S3 upload failed: {e}", "Tracer")
            return None
