"""Finley — subject-property identity engine.

Two-engine pipeline:
  Calla  fetches raw evidence from Zillow and Redfin in parallel.
  Koa    reconciles the evidence into a single resolved subject with
         per-field confidence levels and conflict audit trail.

Minimal usage:
    import asyncio
    from finley.src import Calla, Koa

    async def main():
        async with Calla() as calla:
            calla_result = await calla.fetch("123 Main St, Nashville, TN 37201")
        subject = Koa().resolve(calla_result)
        print(subject["sqft"], subject["sqft_confidence"])

    asyncio.run(main())

With tracing (optional):
    from finley.src import Calla, Koa, RequestTracer, set_tracer

    tracer = RequestTracer(address="123 Main St, Nashville, TN 37201")
    set_tracer(tracer)
    async with Calla() as calla:
        result = await calla.fetch(tracer.address)
    await tracer.finalize(response_payload=result, success=True)
"""

from .Calla import (
    Calla,
    CALLA_MODEL,
    CALLA_SOURCES,
    CALLA_PER_SOURCE_TIMEOUT_S,
    SOURCE_RECORD_SCHEMA,
)
from .Koa import (
    Koa,
    CONFIDENCE_HIGH,
    CONFIDENCE_MEDIUM,
    CONFIDENCE_LOW,
    CONFIDENCE_NONE,
)
from .utils.Tracer import RequestTracer, get_tracer, set_tracer
from .client import (
    fetch_subject_specs,
    fetch_subject_specs_sync,
    canonicalize_address,
    canonicalize_address_sync,
)

__all__ = [
    # Fetch engine
    "Calla",
    "CALLA_MODEL",
    "CALLA_SOURCES",
    "CALLA_PER_SOURCE_TIMEOUT_S",
    "SOURCE_RECORD_SCHEMA",
    # Reconciliation engine
    "Koa",
    "CONFIDENCE_HIGH",
    "CONFIDENCE_MEDIUM",
    "CONFIDENCE_LOW",
    "CONFIDENCE_NONE",
    # Tracing (optional)
    "RequestTracer",
    "get_tracer",
    "set_tracer",
    # One-shot client functions
    "fetch_subject_specs",
    "fetch_subject_specs_sync",
    "canonicalize_address",
    "canonicalize_address_sync",
]
