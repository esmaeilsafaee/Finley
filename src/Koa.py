#!/usr/bin/env python3
"""Koa — subject-spec reconciler (Engine 2 of 2).

Companion to Calla (Calla.py). Calla goes out and asks each source what
they know; Koa decides who is right.

Reconciliation rule (v1: equal-vote):
    For each spec field —
      - If >=2 sources agree within tolerance -> HIGH confidence,
        winner = the agreed value (mean for numerics, first-seen for strings).
      - If only 1 source returned a value     -> MEDIUM confidence,
        winner = that single value.
      - If >=2 sources disagree beyond tol    -> LOW confidence,
        winner = highest-priority source's value (redfin > zillow),
        every disagreeing source recorded in `spec_conflicts`.
      - If no source returned a value         -> NONE, value is null.

Tolerances (override-able when constructing Koa):
    sqft           : +/-5%
    lot_sqft       : +/-10%
    last_sale_price: +/-2%
    beds, baths, year_built, garage_spaces : exact match
    property_subtype, subdivision           : case-insensitive string match

Caller-supplied `caller_data` is the LAST resort: only fills fields that no
Calla source returned. It does NOT override sources that responded.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from .utils.Logger import log
from .Calla import CALLA_SOURCES


# -----------------------------------------------------------------------------
# Constants
# -----------------------------------------------------------------------------

CONFIDENCE_HIGH = "HIGH"
CONFIDENCE_MEDIUM = "MEDIUM"
CONFIDENCE_LOW = "LOW"
CONFIDENCE_NONE = "NONE"

_CONFIDENCE_RANK = {
    CONFIDENCE_HIGH: 3,
    CONFIDENCE_MEDIUM: 2,
    CONFIDENCE_LOW: 1,
    CONFIDENCE_NONE: 0,
}

# Redfin first: operates as a brokerage with direct MLS access in most markets.
# Zillow last: Zestimate-pipeline drift on derived fields (esp. lot_sqft) is
# well-documented.
_SOURCE_PRIORITY = ["redfin", "zillow"]

_DEFAULT_TOLERANCES: Dict[str, float] = {
    "sqft": 0.05,
    "lot_sqft": 0.10,
    "last_sale_price": 0.02,
}

# Spec fields Koa reconciles + their type (drives equality logic).
_SPEC_FIELDS: List[Tuple[str, str]] = [
    ("sqft", "numeric_pct"),
    ("beds", "exact"),
    ("baths", "exact"),
    ("year_built", "exact"),
    ("garage_spaces", "exact"),
    ("lot_sqft", "numeric_pct"),
    ("property_subtype", "string"),
    ("subdivision", "string"),
]

# Identity fields passed through without a confidence label (first non-null wins).
_IDENTITY_FIELDS = ["city", "state", "zip_code"]


# -----------------------------------------------------------------------------
# Field-level reconciliation helpers
# -----------------------------------------------------------------------------

def _values_agree(a: Any, b: Any, kind: str, tol: float) -> bool:
    if a is None or b is None:
        return False
    if kind == "exact":
        try:
            return float(a) == float(b)
        except (TypeError, ValueError):
            return str(a).strip().lower() == str(b).strip().lower()
    if kind == "numeric_pct":
        try:
            af, bf = float(a), float(b)
        except (TypeError, ValueError):
            return False
        if af == 0 and bf == 0:
            return True
        denom = max(abs(af), abs(bf))
        return abs(af - bf) / denom <= tol
    if kind == "string":
        return str(a).strip().lower() == str(b).strip().lower()
    return False


def _mean(values: List[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _resolve_field(
    field: str,
    kind: str,
    per_source: Dict[str, Optional[Dict[str, Any]]],
    tolerances: Dict[str, float],
) -> Tuple[Any, str, str, Optional[Dict[str, Any]]]:
    """Reconcile one field across sources.

    Returns (value, source_label, confidence, conflict_record_or_none).
    conflict_record is populated only when confidence == LOW.
    """
    tol = tolerances.get(field, 0.0)
    raw_by_source: Dict[str, Any] = {
        name: (rec.get(field) if rec else None)
        for name, rec in per_source.items()
    }
    present = {n: v for n, v in raw_by_source.items() if v is not None}

    if not present:
        return None, "none", CONFIDENCE_NONE, None

    if len(present) == 1:
        only_source, only_value = next(iter(present.items()))
        return only_value, f"{only_source}_only", CONFIDENCE_MEDIUM, None

    names = list(present.keys())
    groups: List[List[str]] = []
    for n in names:
        placed = False
        for g in groups:
            if _values_agree(present[n], present[g[0]], kind, tol):
                g.append(n)
                placed = True
                break
        if not placed:
            groups.append([n])

    largest = max(groups, key=len)
    if len(largest) >= 2:
        if kind == "numeric_pct":
            value = round(_mean([float(present[n]) for n in largest]), 2)
        elif kind == "exact":
            try:
                v = float(present[largest[0]])
                value = int(v) if v == int(v) else v
            except (TypeError, ValueError):
                value = present[largest[0]]
        else:
            value = present[largest[0]]
        source_label = "+".join(sorted(largest))
        disagreeing = [n for n in names if n not in largest]
        if disagreeing:
            log.debug(
                f"Koa: {field} HIGH (winners={largest}) but "
                f"{disagreeing} disagreed: { {n: present[n] for n in disagreeing} }"
            )
        return value, source_label, CONFIDENCE_HIGH, None

    winner = next((n for n in _SOURCE_PRIORITY if n in present), names[0])
    conflict = {
        "field": field,
        "values": {n: present[n] for n in names},
        "winner_source": winner,
        "winner_value": present[winner],
        "tolerance_kind": kind,
        "tolerance": tol if kind == "numeric_pct" else None,
    }
    return present[winner], f"{winner}_disputed", CONFIDENCE_LOW, conflict


def _passthrough_identity(
    field: str,
    per_source: Dict[str, Optional[Dict[str, Any]]],
) -> Optional[Any]:
    """First non-null value across sources (priority order). For city/state/zip."""
    for n in _SOURCE_PRIORITY:
        rec = per_source.get(n)
        if rec and rec.get(field):
            return rec[field]
    return None


def _resolve_last_sale(
    per_source: Dict[str, Optional[Dict[str, Any]]],
) -> Tuple[Optional[float], Optional[str], str]:
    """Most-recent sale wins. Price and date come from the SAME source — we
    never split them across sources.
    """
    candidates: List[Tuple[str, str, Optional[float]]] = []
    for name, rec in per_source.items():
        if not rec:
            continue
        d = rec.get("last_sale_date")
        if not d:
            continue
        candidates.append((name, str(d)[:10], rec.get("last_sale_price")))

    if not candidates:
        return None, None, "none"

    candidates.sort(key=lambda x: x[1], reverse=True)
    winner_name, winner_date, winner_price = candidates[0]
    label = winner_name if len(candidates) == 1 else f"{winner_name}_most_recent"
    return winner_price, winner_date, label


# -----------------------------------------------------------------------------
# Koa — main class
# -----------------------------------------------------------------------------

class Koa:
    """Reconciles Calla's per-source evidence into a single resolved subject."""

    def __init__(self, tolerances: Optional[Dict[str, float]] = None) -> None:
        self.tolerances = {**_DEFAULT_TOLERANCES, **(tolerances or {})}

    def resolve(
        self,
        calla_result: Dict[str, Any],
        caller_data: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Take a CallaResult + optional caller-supplied subject_data;
        return a single ResolvedSubject dict.

        caller_data is LAST resort: fills fields no source returned. Does
        not override Calla evidence.
        """
        per_source: Dict[str, Optional[Dict[str, Any]]] = {
            name: calla_result.get(name) for name in CALLA_SOURCES
        }

        resolved: Dict[str, Any] = {
            "address": calla_result.get("address"),
            "address_canonical": calla_result.get("address_canonical"),
        }

        for f in _IDENTITY_FIELDS:
            resolved[f] = _passthrough_identity(f, per_source)
            if resolved[f] is None and caller_data:
                resolved[f] = caller_data.get(f)

        spec_conflicts: List[Dict[str, Any]] = []
        confidences: List[str] = []
        for field, kind in _SPEC_FIELDS:
            value, source_label, confidence, conflict = _resolve_field(
                field, kind, per_source, self.tolerances,
            )
            if value is None and caller_data and caller_data.get(field) is not None:
                value = caller_data[field]
                source_label = "caller_supplied"
                confidence = CONFIDENCE_LOW

            resolved[field] = value
            resolved[f"{field}_source"] = source_label
            resolved[f"{field}_confidence"] = confidence
            if conflict is not None:
                spec_conflicts.append(conflict)
            confidences.append(confidence)

        last_price, last_date, last_source = _resolve_last_sale(per_source)
        resolved["last_sale_price"] = last_price
        resolved["last_sale_date"] = last_date
        resolved["last_sale_source"] = last_source

        zillow_rec = per_source.get("zillow")
        resolved["zestimate"] = zillow_rec.get("zestimate") if zillow_rec else None

        rollup = (
            min(confidences, key=lambda c: _CONFIDENCE_RANK[c])
            if confidences
            else CONFIDENCE_NONE
        )
        resolved["subject_specs_confidence"] = rollup
        resolved["spec_conflicts"] = spec_conflicts
        resolved["resolution_meta"] = {
            "resolved_at": datetime.now().isoformat(),
            "calla_fetch_meta": calla_result.get("fetch_meta"),
            "tolerances": self.tolerances,
        }

        log.info(
            f"Koa: address={resolved['address']!r} "
            f"sqft={resolved.get('sqft')} ({resolved.get('sqft_confidence')}) "
            f"beds={resolved.get('beds')} ({resolved.get('beds_confidence')}) "
            f"baths={resolved.get('baths')} ({resolved.get('baths_confidence')}) "
            f"garage={resolved.get('garage_spaces')} ({resolved.get('garage_spaces_confidence')}) "
            f"rollup={rollup} conflicts={len(spec_conflicts)}"
        )
        return resolved


__all__ = [
    "Koa",
    "CONFIDENCE_HIGH",
    "CONFIDENCE_MEDIUM",
    "CONFIDENCE_LOW",
    "CONFIDENCE_NONE",
]


# -----------------------------------------------------------------------------
# CLI smoke test — Calla -> Koa end-to-end
# -----------------------------------------------------------------------------

if __name__ == "__main__":
    import asyncio
    import json
    import sys

    from .Calla import Calla

    addr = sys.argv[1] if len(sys.argv) > 1 else "102 Sunnymeade Dr, Mt. Juliet, TN 37122"

    async def _main() -> None:
        async with Calla() as calla:
            calla_result = await calla.fetch(addr)
        resolved = Koa().resolve(calla_result)
        print(json.dumps(resolved, indent=2, default=str))

    asyncio.run(_main())
