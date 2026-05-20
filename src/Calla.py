#!/usr/bin/env python3
"""Calla — subject-property identity fetcher (Engine 1 of 2).

Companion to Koa (Koa.py). Calla goes out and asks each source what they
know; Koa reconciles their answers into a single resolved subject.

Design rules:
- Per-source raw evidence only. NO blending, NO first-wins, NO null-swallowing.
  If Zillow says 1816sf and Redfin says 1505sf, both numbers come back. Koa
  decides who wins.
- Three independent calls, one per domain, parallel. Domain isolation is
  enforced via OpenAI's `web_search` `allowed_domains` filter. This way one
  source's outage doesn't poison the others, and the model can't fabricate
  cross-source consensus.
- Strict JSON schema per source. Every field nullable, model emits null
  rather than guess.
- gpt-5.4, GA web_search tool, rate limiter, circuit breaker, tracer.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time as _time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from dotenv import load_dotenv

from .utils.Logger import log
from .utils.RateLimiter import (
    CircuitBreakerOpen,
    get_openai_circuit_breaker,
    get_openai_limiter,
    is_transient_error,
)
from .utils.Tracer import get_tracer

# Load Env/.env if present (optional — callers may manage env themselves).
_env_path = Path(__file__).resolve().parents[1] / "Env" / ".env"
if _env_path.exists():
    load_dotenv(_env_path)

OPENAI_API_KEY: Optional[str] = os.getenv("OPENAI_API_KEY")


# -----------------------------------------------------------------------------
# Constants
# -----------------------------------------------------------------------------

CALLA_MODEL = "gpt-5.4"

# Source name -> domain. Order matters for log readability only; reconciliation
# in Koa is order-independent.
#
# NOTE on Realtor.com: Move Inc.'s WAF (Akamai Bot Manager) blocks both OpenAI
# web_search and Exa web_fetch. Realtor is also listing-centric: off-market
# homes have sparse detail pages even when fetchable. Two-source it is.
CALLA_SOURCES: Dict[str, str] = {
    "zillow": "zillow.com",
    "redfin": "redfin.com",
}

# Per-call wall-clock cap. Identity lookup with reasoning=medium typically
# completes in 15-40s; 120s leaves plenty of headroom for slow rounds.
CALLA_PER_SOURCE_TIMEOUT_S = 120.0

# Address canonicalization wall-clock cap. One unfiltered web_search call to
# resolve sloppy address suffixes ('Oak Circle Dr' -> 'Oak Cir').
CALLA_CANONICALIZE_TIMEOUT_S = 30.0


_CANONICAL_ADDRESS_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["canonical", "found"],
    "properties": {
        "canonical": {"type": "string"},
        "found": {"type": "boolean"},
    },
}

# Strict schema for one source's read of the subject. Every field nullable;
# null beats fabrication.
SOURCE_RECORD_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "address_confirmed",
        "city",
        "state",
        "zip_code",
        "sqft",
        "beds",
        "baths",
        "year_built",
        "lot_sqft",
        "garage_spaces",
        "property_subtype",
        "last_sale_price",
        "last_sale_date",
        "zestimate",
        "subdivision",
        "source_url",
    ],
    "properties": {
        "address_confirmed": {"type": ["string", "null"]},
        "city": {"type": ["string", "null"]},
        "state": {"type": ["string", "null"]},
        "zip_code": {"type": ["string", "null"]},
        "sqft": {"type": ["number", "null"]},
        "beds": {"type": ["integer", "null"]},
        "baths": {"type": ["number", "null"]},
        "year_built": {"type": ["integer", "null"]},
        "lot_sqft": {"type": ["number", "null"]},
        "garage_spaces": {"type": ["integer", "null"]},
        "property_subtype": {
            "type": ["string", "null"],
            "enum": [
                "single_family", "manufactured", "condo",
                "townhouse", "multi_family", "other", None,
            ],
        },
        "last_sale_price": {"type": ["number", "null"]},
        "last_sale_date": {"type": ["string", "null"]},
        "zestimate": {"type": ["number", "null"]},
        "subdivision": {"type": ["string", "null"]},
        "source_url": {"type": ["string", "null"]},
    },
}


# -----------------------------------------------------------------------------
# Helpers
# -----------------------------------------------------------------------------

_ADDR_RE = re.compile(r",\s*([^,]+),\s*([A-Z]{2})\s*(\d{5})")


def _parse_addr(address: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Pull (city, state, zip) out of a 'Street, City, ST 12345' string."""
    m = _ADDR_RE.search(address or "")
    if not m:
        return None, None, None
    return m.group(1).strip(), m.group(2), m.group(3)


def _build_prompt(source_name: str, domain: str, address: str) -> str:
    city, state, zip_code = _parse_addr(address)
    loc_line = ""
    if city and state and zip_code:
        loc_line = (
            f"It MUST be in {city}, {state} {zip_code}. If the page you find "
            f"is for a different city or zip, set every field to null and "
            f"`address_confirmed` to null. Do NOT guess.\n\n"
        )

    return (
        f"You are reading {domain} ONLY. Do not consult any other source.\n"
        f"Find and OPEN the property detail page for: {address}\n\n"
        f"ADDRESS NORMALIZATION — addresses in our pipeline are sometimes\n"
        f"sloppy. If the literal address gets no hit, try these variations\n"
        f"BEFORE returning null:\n"
        f"  1. Swap or drop street suffix: Dr <-> Cir, Way <-> Pl,\n"
        f"     Rd <-> Ln, Ct <-> Pl, Blvd <-> Ave. Also try dropping the\n"
        f"     suffix entirely (e.g. '247 Oak Circle Dr' may actually be\n"
        f"     '247 Oak Cir' on the listing).\n"
        f"  2. Drop a directional prefix (N/S/E/W) from the street name.\n"
        f"  3. Try just `<number> <first-word-of-street> <city> <state> <zip>`.\n"
        f"  4. Try abbreviation swaps: Mt. <-> Mount, St. <-> Saint.\n"
        f"Only return all-null after exhausting these variants. A correct\n"
        f"`address_confirmed` (the canonical form on the listing page)\n"
        f"closes the loop on which variant worked.\n\n"
        f"{loc_line}"
        f"You MUST land on the property's individual home-detail page on "
        f"{domain} (not a search results page, not a neighborhood page, not a "
        f"market-overview page). The detail page has a property facts panel "
        f"with at minimum: bedrooms, bathrooms, square footage, lot size, "
        f"year built. If you don't see that panel, you are not on the right "
        f"page — search again.\n\n"
        f"Read the facts panel and the price/tax history table and report "
        f"exactly what {domain} says. For any field that is not visible on "
        f"the page, return null. Do not infer from photos, do not derive "
        f"from comparable properties, do not blend prior knowledge.\n\n"
        f"CRITICAL — beds and baths are ALWAYS shown on a valid detail "
        f"page. If you returned null for `beds` or `baths`, you have not "
        f"opened the right page; null on these two fields means 'I could "
        f"not reach the listing,' not 'the field happened to be missing.' "
        f"Re-search if needed.\n\n"
        f"Where to find beds/baths/sqft on each site:\n"
        f"  - Zillow homedetails page: the property header at the top of "
        f"the page reads 'X bd | Y ba | Z sqft' or 'X beds | Y baths | "
        f"Z sqft' (sometimes with a Zestimate row above it). 'bd' = beds, "
        f"'ba' = baths (decimal, e.g. '1.5 ba' = 1.5). This format is on "
        f"EVERY Zillow detail page including off-market homes — read it "
        f"directly.\n"
        f"  - Redfin home page: the section right under the address shows "
        f"'X Beds | Y Baths | Z Sq Ft' or similar. Off-market homes still "
        f"display this header.\n\n"
        f"Same standard for `address_confirmed` — non-null means you read "
        f"a real detail page on {domain}.\n\n"
        f"Field notes:\n"
        f"  - sqft: above-grade living area in square feet (LivingArea / GLA). "
        f"Not lot size. Not basement-included unless the listing explicitly "
        f"includes it in the headline sqft.\n"
        f"  - beds: integer bedroom count from the facts panel.\n"
        f"  - baths: decimal (2.5 means 2 full + 1 half). On Zillow, the "
        f"'Bathrooms' row sometimes shows 'X full / Y half' separately — "
        f"convert to decimal: full + 0.5*half.\n"
        f"  - year_built: year the structure was built (facts panel).\n"
        f"  - lot_sqft: lot area in square feet. If the listing shows "
        f"acres, convert: 1 acre = 43560 sqft. WATCH OUT for Zillow's "
        f"stale '1.00 acre' default (43560) on suburban infill lots — if "
        f"the address is clearly suburban and the figure is exactly 43560, "
        f"return null rather than the placeholder.\n"
        f"  - garage_spaces: integer count of garage bays (0, 1, 2, ...). "
        f"Look in the 'Parking' / 'Parking Information' / 'Garage' section "
        f"of the facts panel. Use 0 ONLY when the listing explicitly says "
        f"'No Garage' / 'None' or shows 0 garage spaces. Use null when "
        f"the parking section is genuinely absent. 'Driveway' or 'Carport' "
        f"with no garage figure -> 0 (no garage). Attached or detached "
        f"garage with a number of spaces -> that number. If you returned "
        f"null without checking the Parking section, recheck.\n"
        f"  - property_subtype: 'single_family' | 'manufactured' | 'condo' "
        f"| 'townhouse' | 'multi_family' | 'other'. CRITICAL: if the "
        f"listing flags HUD tag, mobile/manufactured home, or steel-frame, "
        f"return 'manufactured'.\n"
        f"  - last_sale_price, last_sale_date: MOST RECENT closed sale from "
        f"the price/tax history table. ISO YYYY-MM-DD for the date. If "
        f"the table has multiple Sold events, pick the most recent one.\n"
        f"  - zestimate: ONLY populate this for zillow.com. Null elsewhere.\n"
        f"  - subdivision: neighborhood / community name from the facts panel.\n"
        f"  - source_url: the actual {domain} home-detail URL you opened.\n"
        f"  - address_confirmed: the address as displayed on the detail "
        f"page, or null if no matching detail page found on {domain}.\n"
    )


# -----------------------------------------------------------------------------
# Calla — main class
# -----------------------------------------------------------------------------

class Calla:
    """Per-source subject-property fetcher.

    Returns raw, un-reconciled evidence from each source.
    Hand the result to Koa to reconcile.

    Usage:
        async with Calla() as calla:
            result = await calla.fetch("123 Main St, Nashville, TN 37201")
        resolved = Koa().resolve(result)
    """

    def __init__(self) -> None:
        self._async_client: Optional[Any] = None

    def _get_async_client(self) -> Any:
        if self._async_client is None:
            if not OPENAI_API_KEY:
                raise RuntimeError("OPENAI_API_KEY not set; Calla cannot operate.")
            import httpx
            import openai
            self._async_client = openai.AsyncOpenAI(
                api_key=OPENAI_API_KEY,
                timeout=httpx.Timeout(CALLA_PER_SOURCE_TIMEOUT_S, connect=10.0),
                max_retries=0,
            )
        return self._async_client

    async def close(self) -> None:
        """Close the underlying httpx connection pool.

        Call in a try/finally before the event loop closes to avoid
        'Event loop is closed' warnings from the AsyncOpenAI pool GC.
        Idempotent; swallows close errors.
        """
        if self._async_client is None:
            return
        try:
            await self._async_client.close()
        except Exception as e:
            log.debug(f"Calla close: {type(e).__name__}: {e}")
        finally:
            self._async_client = None

    async def __aenter__(self) -> "Calla":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def _canonicalize_address(self, address: str) -> Tuple[str, bool]:
        """Resolve a sloppy address to its canonical street form.

        One unfiltered web_search call (reasoning=low). On any failure falls
        back to the input address — canonicalization is best-effort.
        """
        client = self._get_async_client()
        prompt = (
            f"What is the canonical street address for: {address}?\n\n"
            f"Search any real estate site (Zillow, Redfin, Movoto, Realtor, "
            f"Trulia, county tax records) and return the address as it "
            f"appears on the property's listing/detail page header.\n\n"
            f"Common normalizations to apply:\n"
            f"  - Drop redundant suffixes: '247 Oak Circle Dr' is usually "
            f"'247 Oak Cir' on listings (Circle and Dr together is a "
            f"sloppy double-suffix).\n"
            f"  - Standardize directional prefixes (N./South. -> N/S).\n"
            f"  - Standardize abbreviations: Mt. -> Mount, St. -> Saint, "
            f"Hwy -> Highway when the listing uses the long form.\n"
            f"  - Preserve the exact unit / apartment number if present.\n\n"
            f"Return JSON: {{\"canonical\": \"<full address>\", \"found\": <bool>}}.\n"
            f"  - found=true means you confirmed the property on at least one listing site.\n"
            f"  - found=false: return the input address verbatim in `canonical`.\n"
        )

        try:
            async with get_openai_limiter().acquire():
                resp = await asyncio.wait_for(
                    client.responses.create(
                        model=CALLA_MODEL,
                        input=prompt,
                        tools=[{"type": "web_search"}],
                        text={
                            "format": {
                                "type": "json_schema",
                                "name": "CanonicalAddress",
                                "strict": True,
                                "schema": _CANONICAL_ADDRESS_SCHEMA,
                            }
                        },
                        reasoning={"effort": "low"},
                    ),
                    timeout=CALLA_CANONICALIZE_TIMEOUT_S,
                )
        except (asyncio.TimeoutError, CircuitBreakerOpen) as e:
            log.debug(f"Calla canonicalize: {type(e).__name__} — using input address")
            return address, False
        except Exception as e:
            log.debug(f"Calla canonicalize failed: {type(e).__name__}: {e} — using input address")
            return address, False

        text = getattr(resp, "output_text", "") or ""
        if not text:
            return address, False
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return address, False

        canonical = (data.get("canonical") or "").strip()
        found = bool(data.get("found"))
        if not canonical:
            return address, False
        if canonical.lower() != address.lower():
            log.info(f"Calla canonicalize: {address!r} -> {canonical!r} (found={found})")
        return canonical, found

    async def _fetch_one(
        self,
        source_name: str,
        domain: str,
        address: str,
    ) -> Tuple[str, Optional[Dict[str, Any]], Optional[str]]:
        """Returns (source_name, record | None, error_msg | None).

        Never raises. All transport/JSON failures degrade to a None record
        with an error string. Koa treats missing records as 'source unavailable'.
        """
        client = self._get_async_client()
        prompt = _build_prompt(source_name, domain, address)

        _, state, _ = _parse_addr(address)
        tool_spec: Dict[str, Any] = {
            "type": "web_search",
            "filters": {"allowed_domains": [domain]},
        }
        if state:
            tool_spec["user_location"] = {
                "type": "approximate",
                "country": "US",
                "region": state,
            }

        span_start = _time.time()
        span_started_at = datetime.now().isoformat()

        try:
            async with get_openai_limiter().acquire():
                response = await client.responses.create(
                    model=CALLA_MODEL,
                    input=prompt,
                    tools=[tool_spec],
                    text={
                        "format": {
                            "type": "json_schema",
                            "name": "CallaSourceRecord",
                            "strict": True,
                            "schema": SOURCE_RECORD_SCHEMA,
                        }
                    },
                    reasoning={"effort": "medium"},
                )
        except CircuitBreakerOpen:
            return source_name, None, "circuit_breaker_open"
        except Exception as e:
            return source_name, None, f"{type(e).__name__}: {e}"

        output_text = getattr(response, "output_text", "") or ""
        usage = getattr(response, "usage", None)

        tracer = get_tracer()
        if tracer:
            tracer.add_span(
                source="openai",
                span_type=f"calla_fetch_{source_name}",
                model=CALLA_MODEL,
                started_at=span_started_at,
                duration_ms=int((_time.time() - span_start) * 1000),
                input_data={"prompt": prompt, "model": CALLA_MODEL,
                            "address": address, "source": source_name},
                output_data={"response_text": output_text},
                tokens={
                    "input_tokens": getattr(usage, "input_tokens", None),
                    "output_tokens": getattr(usage, "output_tokens", None),
                } if usage else None,
            )

        if not output_text:
            return source_name, None, "empty_output"

        try:
            data = json.loads(output_text)
        except json.JSONDecodeError as e:
            return source_name, None, f"json_parse: {e}"

        data["_source"] = source_name
        data["_fetched_at"] = datetime.now().isoformat()
        return source_name, data, None

    async def fetch(self, address: str) -> Dict[str, Any]:
        """Run all source fetches in parallel; return a CallaResult dict.

        Always returns a dict — never raises. If every source fails, the
        per-source slots are null and `fetch_meta.sources_failed` lists
        each failure reason.
        """
        circuit_breaker = get_openai_circuit_breaker()
        if not circuit_breaker.allow_request():
            log.warning(
                f"Calla skipped: OpenAI circuit breaker open (stats: {circuit_breaker.stats})"
            )
            return _empty_result(address, "circuit_breaker_open")

        canonical_address, canonical_found = await self._canonicalize_address(address)
        fetch_address = canonical_address

        async def _bounded(
            name: str, domain: str
        ) -> Tuple[str, Optional[Dict[str, Any]], Optional[str]]:
            try:
                return await asyncio.wait_for(
                    self._fetch_one(name, domain, fetch_address),
                    timeout=CALLA_PER_SOURCE_TIMEOUT_S,
                )
            except asyncio.TimeoutError:
                return name, None, f"timeout_{int(CALLA_PER_SOURCE_TIMEOUT_S)}s"
            except Exception as e:
                return name, None, f"{type(e).__name__}: {e}"

        tasks = [_bounded(name, domain) for name, domain in CALLA_SOURCES.items()]
        gathered = await asyncio.gather(*tasks, return_exceptions=False)

        per_source: Dict[str, Optional[Dict[str, Any]]] = {n: None for n in CALLA_SOURCES}
        succeeded: List[str] = []
        failed: List[Dict[str, str]] = []

        for name, record, err in gathered:
            if record is None:
                failed.append({"name": name, "reason": err or "unknown"})
                if err and is_transient_error_string(err):
                    circuit_breaker.record_failure(RuntimeError(err))
            else:
                per_source[name] = record
                succeeded.append(name)
                circuit_breaker.record_success()

        log.info(
            f"Calla: address={address!r} "
            f"succeeded={succeeded} failed={[f['name'] for f in failed]}"
        )

        result: Dict[str, Any] = {
            "address": address,
            "address_canonical": canonical_address,
            "address_canonical_found": canonical_found,
            "fetch_meta": {
                "sources_attempted": list(CALLA_SOURCES.keys()),
                "sources_succeeded": succeeded,
                "sources_failed": failed,
                "fetched_at": datetime.now().isoformat(),
            },
        }
        for name in CALLA_SOURCES:
            result[name] = per_source[name]
        return result


def _empty_result(address: str, reason: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "address": address,
        "address_canonical": address,
        "address_canonical_found": False,
        "fetch_meta": {
            "sources_attempted": list(CALLA_SOURCES.keys()),
            "sources_succeeded": [],
            "sources_failed": [{"name": n, "reason": reason} for n in CALLA_SOURCES],
            "fetched_at": datetime.now().isoformat(),
        },
    }
    for name in CALLA_SOURCES:
        out[name] = None
    return out


def is_transient_error_string(s: str) -> bool:
    """Does this error string look like a transient failure worth tripping the breaker?"""
    s = (s or "").lower()
    return any(t in s for t in ("timeout", "connection", "rate", "429", "500", "502", "503", "504"))


__all__ = [
    "Calla",
    "CALLA_MODEL",
    "CALLA_SOURCES",
    "SOURCE_RECORD_SCHEMA",
    "CALLA_PER_SOURCE_TIMEOUT_S",
]


# -----------------------------------------------------------------------------
# CLI smoke test
# -----------------------------------------------------------------------------

if __name__ == "__main__":
    import sys

    addr = sys.argv[1] if len(sys.argv) > 1 else "102 Sunnymeade Dr, Mt. Juliet, TN 37122"

    async def _main() -> None:
        async with Calla() as calla:
            result = await calla.fetch(addr)
        print(json.dumps(result, indent=2, default=str))

    asyncio.run(_main())
