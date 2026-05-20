"""Tests for Koa reconciliation logic.

All tests are pure Python — no OpenAI calls, no network, no env vars required.
"""

import pytest
from src.Koa import (
    Koa,
    CONFIDENCE_HIGH,
    CONFIDENCE_MEDIUM,
    CONFIDENCE_LOW,
    CONFIDENCE_NONE,
    _values_agree,
    _resolve_field,
    _passthrough_identity,
    _resolve_last_sale,
    _DEFAULT_TOLERANCES,
)


# ---------------------------------------------------------------------------
# _values_agree
# ---------------------------------------------------------------------------

class TestValuesAgree:
    def test_exact_equal_numbers(self):
        assert _values_agree(3, 3.0, "exact", 0) is True

    def test_exact_unequal_numbers(self):
        assert _values_agree(3, 4, "exact", 0) is False

    def test_exact_equal_strings_case_insensitive(self):
        assert _values_agree("Single_Family", "single_family", "exact", 0) is True

    def test_exact_unequal_strings(self):
        assert _values_agree("condo", "townhouse", "exact", 0) is False

    def test_none_a_returns_false(self):
        assert _values_agree(None, 1800, "exact", 0) is False

    def test_none_b_returns_false(self):
        assert _values_agree(1800, None, "exact", 0) is False

    def test_both_none_returns_false(self):
        assert _values_agree(None, None, "exact", 0) is False

    def test_numeric_pct_within_tolerance(self):
        # 1800 vs 1890 = 5% diff — exactly at 5% boundary (inclusive)
        assert _values_agree(1800, 1890, "numeric_pct", 0.05) is True

    def test_numeric_pct_outside_tolerance(self):
        # 1800 vs 1980 = 10% — exceeds 5%
        assert _values_agree(1800, 1980, "numeric_pct", 0.05) is False

    def test_numeric_pct_both_zero(self):
        assert _values_agree(0, 0, "numeric_pct", 0.05) is True

    def test_numeric_pct_non_numeric_strings(self):
        assert _values_agree("abc", "abc", "numeric_pct", 0.05) is False

    def test_string_match_case_insensitive(self):
        assert _values_agree("Sunnybrook Estates", "sunnybrook estates", "string", 0) is True

    def test_string_mismatch(self):
        assert _values_agree("Sunnybrook", "Meadows", "string", 0) is False

    def test_string_strips_whitespace(self):
        assert _values_agree("  Single Family ", "single family", "string", 0) is True


# ---------------------------------------------------------------------------
# _resolve_field
# ---------------------------------------------------------------------------

_TOLERANCES = dict(_DEFAULT_TOLERANCES)


class TestResolveField:
    def _per(self, zillow=None, redfin=None):
        return {"zillow": zillow, "redfin": redfin}

    def test_no_sources_returns_none_confidence(self):
        value, source, confidence, conflict = _resolve_field(
            "sqft", "numeric_pct", self._per(), _TOLERANCES
        )
        assert value is None
        assert confidence == CONFIDENCE_NONE
        assert conflict is None

    def test_single_source_returns_medium(self):
        value, source, confidence, conflict = _resolve_field(
            "sqft", "numeric_pct",
            self._per(zillow={"sqft": 1800}),
            _TOLERANCES,
        )
        assert value == 1800
        assert confidence == CONFIDENCE_MEDIUM
        assert "zillow" in source
        assert conflict is None

    def test_two_sources_agree_returns_high(self):
        # 1800 vs 1810 is ~0.55% — well within 5%
        value, source, confidence, conflict = _resolve_field(
            "sqft", "numeric_pct",
            self._per(zillow={"sqft": 1800}, redfin={"sqft": 1810}),
            _TOLERANCES,
        )
        assert confidence == CONFIDENCE_HIGH
        assert conflict is None
        assert value == pytest.approx(1805.0)

    def test_two_sources_agree_value_is_mean(self):
        value, _, _, _ = _resolve_field(
            "sqft", "numeric_pct",
            self._per(zillow={"sqft": 1000}, redfin={"sqft": 1040}),
            _TOLERANCES,
        )
        assert value == pytest.approx(1020.0)

    def test_two_sources_disagree_returns_low(self):
        # 1800 vs 2200 = ~18% — well outside 5%
        value, source, confidence, conflict = _resolve_field(
            "sqft", "numeric_pct",
            self._per(zillow={"sqft": 1800}, redfin={"sqft": 2200}),
            _TOLERANCES,
        )
        assert confidence == CONFIDENCE_LOW
        assert conflict is not None
        assert conflict["field"] == "sqft"

    def test_conflict_winner_is_redfin(self):
        # Redfin has higher priority than Zillow on disagreement
        value, source, confidence, conflict = _resolve_field(
            "sqft", "numeric_pct",
            self._per(zillow={"sqft": 1800}, redfin={"sqft": 2200}),
            _TOLERANCES,
        )
        assert conflict["winner_source"] == "redfin"
        assert value == 2200

    def test_exact_field_integer_coercion(self):
        value, _, confidence, _ = _resolve_field(
            "beds", "exact",
            self._per(zillow={"beds": 3}, redfin={"beds": 3}),
            _TOLERANCES,
        )
        assert confidence == CONFIDENCE_HIGH
        assert value == 3
        assert isinstance(value, int)

    def test_string_field_exact_match(self):
        value, _, confidence, _ = _resolve_field(
            "property_subtype", "string",
            self._per(
                zillow={"property_subtype": "single_family"},
                redfin={"property_subtype": "Single_Family"},
            ),
            _TOLERANCES,
        )
        assert confidence == CONFIDENCE_HIGH

    def test_none_source_record_treated_as_absent(self):
        # If a source record is None (source failed), field is absent for that source
        value, source, confidence, _ = _resolve_field(
            "beds", "exact",
            {"zillow": None, "redfin": {"beds": 4}},
            _TOLERANCES,
        )
        assert confidence == CONFIDENCE_MEDIUM
        assert value == 4


# ---------------------------------------------------------------------------
# _passthrough_identity
# ---------------------------------------------------------------------------

class TestPassthroughIdentity:
    def _per(self, zillow=None, redfin=None):
        return {"zillow": zillow, "redfin": redfin}

    def test_redfin_preferred_over_zillow(self):
        # Priority list is redfin > zillow
        result = _passthrough_identity(
            "city",
            self._per(
                zillow={"city": "Nashville"},
                redfin={"city": "Mt. Juliet"},
            ),
        )
        assert result == "Mt. Juliet"

    def test_falls_back_to_zillow_when_redfin_absent(self):
        result = _passthrough_identity(
            "city",
            self._per(zillow={"city": "Nashville"}),
        )
        assert result == "Nashville"

    def test_returns_none_when_all_absent(self):
        result = _passthrough_identity("city", self._per())
        assert result is None


# ---------------------------------------------------------------------------
# _resolve_last_sale
# ---------------------------------------------------------------------------

class TestResolveLastSale:
    def test_no_sources_returns_none(self):
        price, date, source = _resolve_last_sale({"zillow": None, "redfin": None})
        assert price is None
        assert date is None
        assert source == "none"

    def test_single_source(self):
        price, date, source = _resolve_last_sale({
            "zillow": {"last_sale_date": "2022-06-15", "last_sale_price": 350000},
            "redfin": None,
        })
        assert price == 350000
        assert date == "2022-06-15"
        assert "zillow" in source

    def test_most_recent_date_wins(self):
        price, date, source = _resolve_last_sale({
            "zillow": {"last_sale_date": "2020-01-10", "last_sale_price": 300000},
            "redfin": {"last_sale_date": "2022-06-15", "last_sale_price": 350000},
        })
        assert date == "2022-06-15"
        assert price == 350000
        assert "redfin" in source

    def test_price_comes_from_same_source_as_date(self):
        # zillow has newer date but lower price; price should come from zillow
        price, date, source = _resolve_last_sale({
            "zillow": {"last_sale_date": "2023-03-01", "last_sale_price": 280000},
            "redfin": {"last_sale_date": "2021-11-20", "last_sale_price": 410000},
        })
        assert price == 280000
        assert date == "2023-03-01"

    def test_source_missing_date_is_excluded(self):
        # redfin has no date — should not win even if it has a price
        price, date, source = _resolve_last_sale({
            "zillow": {"last_sale_date": "2021-05-01", "last_sale_price": 200000},
            "redfin": {"last_sale_price": 999999},  # no last_sale_date
        })
        assert date == "2021-05-01"
        assert price == 200000


# ---------------------------------------------------------------------------
# Koa.resolve — integration
# ---------------------------------------------------------------------------

def _make_calla_result(zillow_rec, redfin_rec, address="123 Main St, Nashville, TN 37201"):
    return {
        "address": address,
        "address_canonical": address,
        "address_canonical_found": True,
        "zillow": zillow_rec,
        "redfin": redfin_rec,
        "fetch_meta": {
            "sources_attempted": ["zillow", "redfin"],
            "sources_succeeded": [s for s, r in [("zillow", zillow_rec), ("redfin", redfin_rec)] if r],
            "sources_failed": [],
            "fetched_at": "2026-01-01T00:00:00",
        },
    }


def _full_record(**overrides):
    base = {
        "city": "Nashville", "state": "TN", "zip_code": "37201",
        "sqft": 1800, "beds": 3, "baths": 2.0,
        "year_built": 2005, "garage_spaces": 2, "lot_sqft": 7000,
        "property_subtype": "single_family", "subdivision": "Oakwood",
        "last_sale_price": 350000, "last_sale_date": "2021-06-01",
        "zestimate": None, "source_url": "https://zillow.com/homedetails/123",
        "address_confirmed": "123 Main St, Nashville, TN 37201",
    }
    base.update(overrides)
    return base


class TestKoaResolve:
    def test_all_sources_agree_high_confidence(self):
        calla = _make_calla_result(
            zillow_rec=_full_record(sqft=1800, zestimate=355000),
            redfin_rec=_full_record(sqft=1810, zestimate=None),
        )
        result = Koa().resolve(calla)
        assert result["sqft_confidence"] == CONFIDENCE_HIGH
        assert result["beds_confidence"] == CONFIDENCE_HIGH
        assert result["subject_specs_confidence"] == CONFIDENCE_HIGH
        assert result["spec_conflicts"] == []

    def test_one_source_missing_medium_confidence(self):
        calla = _make_calla_result(
            zillow_rec=_full_record(sqft=1800),
            redfin_rec=None,
        )
        result = Koa().resolve(calla)
        assert result["sqft_confidence"] == CONFIDENCE_MEDIUM

    def test_both_sources_missing_none_confidence(self):
        calla = _make_calla_result(zillow_rec=None, redfin_rec=None)
        result = Koa().resolve(calla)
        assert result["sqft_confidence"] == CONFIDENCE_NONE
        assert result["sqft"] is None
        assert result["subject_specs_confidence"] == CONFIDENCE_NONE

    def test_sources_disagree_low_confidence_and_conflict_recorded(self):
        calla = _make_calla_result(
            zillow_rec=_full_record(sqft=1800),
            redfin_rec=_full_record(sqft=2500),  # >5% diff
        )
        result = Koa().resolve(calla)
        assert result["sqft_confidence"] == CONFIDENCE_LOW
        assert any(c["field"] == "sqft" for c in result["spec_conflicts"])

    def test_rollup_is_minimum_confidence(self):
        # beds agree (HIGH), sqft disagrees (LOW) → rollup should be LOW
        calla = _make_calla_result(
            zillow_rec=_full_record(sqft=1800, beds=3),
            redfin_rec=_full_record(sqft=2500, beds=3),
        )
        result = Koa().resolve(calla)
        assert result["subject_specs_confidence"] == CONFIDENCE_LOW

    def test_caller_data_fills_none_fields(self):
        calla = _make_calla_result(zillow_rec=None, redfin_rec=None)
        result = Koa().resolve(calla, caller_data={"sqft": 1750, "beds": 4})
        assert result["sqft"] == 1750
        assert result["sqft_confidence"] == CONFIDENCE_LOW
        assert result["sqft_source"] == "caller_supplied"

    def test_caller_data_does_not_override_source(self):
        calla = _make_calla_result(
            zillow_rec=_full_record(sqft=1800),
            redfin_rec=None,
        )
        result = Koa().resolve(calla, caller_data={"sqft": 9999})
        assert result["sqft"] == 1800
        assert result["sqft_source"] != "caller_supplied"

    def test_address_passthrough(self):
        addr = "456 Elm Ave, Memphis, TN 38101"
        calla = _make_calla_result(
            zillow_rec=_full_record(), redfin_rec=_full_record(), address=addr
        )
        result = Koa().resolve(calla)
        assert result["address"] == addr

    def test_last_sale_resolved(self):
        calla = _make_calla_result(
            zillow_rec=_full_record(last_sale_date="2020-01-01", last_sale_price=300000),
            redfin_rec=_full_record(last_sale_date="2022-06-15", last_sale_price=380000),
        )
        result = Koa().resolve(calla)
        assert result["last_sale_date"] == "2022-06-15"
        assert result["last_sale_price"] == 380000

    def test_zestimate_comes_from_zillow(self):
        calla = _make_calla_result(
            zillow_rec=_full_record(zestimate=370000),
            redfin_rec=_full_record(zestimate=None),
        )
        result = Koa().resolve(calla)
        assert result["zestimate"] == 370000

    def test_resolution_meta_present(self):
        calla = _make_calla_result(zillow_rec=_full_record(), redfin_rec=None)
        result = Koa().resolve(calla)
        meta = result["resolution_meta"]
        assert "resolved_at" in meta
        assert "tolerances" in meta

    def test_custom_tolerance_overrides_default(self):
        # With 20% tolerance, 1800 vs 2100 (~16.7%) should agree → HIGH
        koa = Koa(tolerances={"sqft": 0.20})
        calla = _make_calla_result(
            zillow_rec=_full_record(sqft=1800),
            redfin_rec=_full_record(sqft=2100),
        )
        result = koa.resolve(calla)
        assert result["sqft_confidence"] == CONFIDENCE_HIGH
