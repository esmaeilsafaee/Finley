"""Tests for Calla helpers and constants.

All tests are pure Python — no OpenAI calls, no network, no env vars required.
"""

from src.Calla import (
    CALLA_SOURCES,
    CALLA_MODEL,
    CALLA_PER_SOURCE_TIMEOUT_S,
    SOURCE_RECORD_SCHEMA,
    _parse_addr,
    is_transient_error_string,
)


# ---------------------------------------------------------------------------
# Constants sanity checks
# ---------------------------------------------------------------------------

class TestConstants:
    def test_sources_contains_zillow_and_redfin(self):
        assert "zillow" in CALLA_SOURCES
        assert "redfin" in CALLA_SOURCES

    def test_source_domains_are_strings(self):
        for name, domain in CALLA_SOURCES.items():
            assert isinstance(domain, str), f"{name} domain should be a string"
            assert "." in domain, f"{name} domain looks invalid: {domain!r}"

    def test_timeout_is_positive(self):
        assert CALLA_PER_SOURCE_TIMEOUT_S > 0

    def test_model_is_non_empty_string(self):
        assert isinstance(CALLA_MODEL, str)
        assert len(CALLA_MODEL) > 0


# ---------------------------------------------------------------------------
# SOURCE_RECORD_SCHEMA
# ---------------------------------------------------------------------------

class TestSourceRecordSchema:
    def test_schema_is_object_type(self):
        assert SOURCE_RECORD_SCHEMA["type"] == "object"

    def test_required_fields_present(self):
        required = SOURCE_RECORD_SCHEMA["required"]
        for field in ("sqft", "beds", "baths", "year_built", "lot_sqft",
                      "garage_spaces", "property_subtype", "last_sale_price",
                      "last_sale_date", "subdivision", "source_url",
                      "address_confirmed", "city", "state", "zip_code"):
            assert field in required, f"{field!r} missing from SOURCE_RECORD_SCHEMA required"

    def test_additional_properties_forbidden(self):
        assert SOURCE_RECORD_SCHEMA.get("additionalProperties") is False

    def test_all_fields_nullable(self):
        props = SOURCE_RECORD_SCHEMA["properties"]
        for field, spec in props.items():
            if field == "property_subtype":
                assert None in spec.get("enum", []), \
                    "property_subtype enum should include null (None)"
            else:
                assert "null" in spec["type"], \
                    f"{field} should be nullable but type is {spec['type']!r}"


# ---------------------------------------------------------------------------
# _parse_addr
# ---------------------------------------------------------------------------

class TestParseAddr:
    def test_standard_address(self):
        city, state, zip_code = _parse_addr("123 Main St, Nashville, TN 37201")
        assert city == "Nashville"
        assert state == "TN"
        assert zip_code == "37201"

    def test_multi_word_city(self):
        city, state, zip_code = _parse_addr("102 Sunnymeade Dr, Mt. Juliet, TN 37122")
        assert city == "Mt. Juliet"
        assert state == "TN"
        assert zip_code == "37122"

    def test_no_match_returns_nones(self):
        city, state, zip_code = _parse_addr("not an address")
        assert city is None
        assert state is None
        assert zip_code is None

    def test_empty_string(self):
        city, state, zip_code = _parse_addr("")
        assert city is None

    def test_none_input(self):
        city, state, zip_code = _parse_addr(None)
        assert city is None


# ---------------------------------------------------------------------------
# is_transient_error_string
# ---------------------------------------------------------------------------

class TestIsTransientErrorString:
    def test_timeout(self):
        assert is_transient_error_string("timeout_120s") is True

    def test_connection_error(self):
        assert is_transient_error_string("ConnectionError: failed") is True

    def test_429(self):
        assert is_transient_error_string("HTTPStatusError 429") is True

    def test_503(self):
        assert is_transient_error_string("503 Service Unavailable") is True

    def test_rate_limit(self):
        assert is_transient_error_string("rate limit exceeded") is True

    def test_auth_error_is_not_transient(self):
        assert is_transient_error_string("AuthenticationError: invalid api key") is False

    def test_json_parse_error_is_not_transient(self):
        assert is_transient_error_string("json_parse: Expecting value") is False

    def test_empty_string_is_not_transient(self):
        assert is_transient_error_string("") is False

    def test_none_is_not_transient(self):
        assert is_transient_error_string(None) is False
