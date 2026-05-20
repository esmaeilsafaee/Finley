"""Finley public client — shared entry points for all Mevlo engines.

Provides async and sync wrappers so any engine can call Finley with a
single function call regardless of whether it runs an event loop.

Quick start:
    # Full spec fetch (async)
    from Finley.src.client import fetch_subject_specs
    result = await fetch_subject_specs("123 Main St, Nashville, TN 37201")
    sqft       = result.get("sqft")
    confidence = result.get("sqft_confidence")  # "HIGH"|"MEDIUM"|"LOW"|"NONE"

    # Full spec fetch (sync, for engines without an event loop)
    from Finley.src.client import fetch_subject_specs_sync
    result = fetch_subject_specs_sync("123 Main St, Nashville, TN 37201")

    # Address canonicalization only (faster — no per-source spec fetch)
    from Finley.src.client import canonicalize_address_sync
    canonical, found = canonicalize_address_sync("247 Oak Circle Dr, Nashville, TN 37201")
    # → ("247 Oak Cir, Nashville, TN 37201", True)

ResolvedSubject keys returned by fetch_subject_specs / fetch_subject_specs_sync:
    address, address_canonical,
    city, state, zip_code,
    sqft, sqft_source, sqft_confidence,
    beds, beds_source, beds_confidence,
    baths, baths_source, baths_confidence,
    year_built, year_built_source, year_built_confidence,
    garage_spaces, garage_spaces_source, garage_spaces_confidence,
    lot_sqft, lot_sqft_source, lot_sqft_confidence,
    property_subtype, property_subtype_source, property_subtype_confidence,
    subdivision, subdivision_source, subdivision_confidence,
    last_sale_price, last_sale_date, last_sale_source,
    zestimate,
    subject_specs_confidence,   # rollup: min of all field confidences
    spec_conflicts,             # list of {field, values, winner_source, ...}
    resolution_meta
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, Optional, Tuple

from .Calla import Calla
from .Koa import Koa


async def fetch_subject_specs(
    address: str,
    caller_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run Calla + Koa; return a ResolvedSubject dict.

    Always returns a dict — never raises. If both Zillow and Redfin fail,
    all spec fields are None with confidence NONE.

    Args:
        address:     Full property address including city, state, ZIP.
        caller_data: Optional fallback values for any field Calla couldn't
                     find. Only applied when Calla returns null for that field.
    """
    async with Calla() as calla:
        calla_result = await calla.fetch(address)
    return Koa().resolve(calla_result, caller_data=caller_data)


def fetch_subject_specs_sync(
    address: str,
    caller_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Sync wrapper around fetch_subject_specs.

    Creates a one-shot event loop. Do NOT call from within an already-running
    asyncio event loop (use the async version instead).
    """
    return asyncio.run(fetch_subject_specs(address, caller_data))


async def canonicalize_address(address: str) -> Tuple[str, bool]:
    """Resolve a sloppy address to its verified canonical form.

    Runs only Calla's canonicalization step (one reasoning=low web_search,
    ~5-15s) — does NOT do the full per-source Zillow/Redfin fetch.
    Use this when you only need the canonical address, not full property specs.

    Returns:
        (canonical_address, found): canonical is the verified form;
        found=True means confirmed on at least one listing site.
        On any failure returns (address, False).
    """
    async with Calla() as calla:
        return await calla._canonicalize_address(address)


def canonicalize_address_sync(address: str) -> Tuple[str, bool]:
    """Sync wrapper around canonicalize_address.

    Creates a one-shot event loop. Do NOT call from within a running loop.
    """
    return asyncio.run(canonicalize_address(address))


__all__ = [
    "fetch_subject_specs",
    "fetch_subject_specs_sync",
    "canonicalize_address",
    "canonicalize_address_sync",
]
