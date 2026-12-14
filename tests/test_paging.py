import json

import httpx
import pytest

from app import corestack
from app.config import get_settings
from app.corestack import clear_upstream_cache, set_http_client
from app.identity import CallOutcome, RequestIdentity, identity_var, outcome_var
from app.mcp_app import call_public_api, describe_public_api, list_public_apis, mcp
from app.present import parse_cursor, present_response
from tests.test_errors import _mcp_call_tool

YEARS = [str(y) for y in range(2017, 2026)]


def _ci_row(i: int) -> dict:
    return {
        "metadata": {"uid": f"12_{300000 + i}", "area": 2000.0 + i, "sum_area": 1800.0 + i},
        "metadata_units": {"area": "ha", "sum_area": "ha", "uid": "id"},
        "annual": {
            "time": YEARS,
            "cropping_intensity": [round(1.1 + (i + k) % 9 / 10, 2) for k in range(9)],
            "doubly_cropped_area": [1000.0 + i + k for k in range(9)],
            "single_cropped_area": [500.0 + i - k for k in range(9)],
            "triply_cropped_area": [200.0 + k for k in range(9)],
        },
        "annual_units": {"time": "agricultural_year", "cropping_intensity": "ratio"},
    }


def _tehsil_payload(n: int = 322) -> dict:
    return {
        "status": "success",
        "error_message": None,
        "data": {
            "tehsil_data": {"croppingintensity_annual": [_ci_row(i) for i in range(n)]},
            "tehsil_units": {"croppingintensity_annual": {"cropping_intensity": "ratio"}},
        },
    }


def _uids(result: dict) -> list[str]:
    rows = result["body"]["data"]["tehsil_data"]["croppingintensity_annual"]
    return [r["metadata"]["uid"] for r in rows]


def test_cursor_pages_reassemble_every_row_exactly_once():
    full = _tehsil_payload()
    limit = 60_000
    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        result = present_response(
            json.loads(json.dumps(full)), 200, max_response_chars=limit,
            api_id="get_tehsil_data", cursor=cursor,
        )
        pages += 1
        assert len(json.dumps(result["body"])) <= limit
        assert result["total_count"] == 322
        assert result["offset"] == len(seen)
        assert result["returned_count"] == len(_uids(result))
        seen.extend(_uids(result))
        cursor = result.get("next_cursor")
        if cursor is None:
            assert result["complete"] is True
            break
        assert result["complete"] is False
        assert result["truncated"] is True
        assert "cursor=" in result["hint"]
    expected = [r["metadata"]["uid"] for r in full["data"]["tehsil_data"]["croppingintensity_annual"]]
    assert seen == expected
    assert pages > 1


def test_paging_metadata_is_serialized_before_body():
    result = present_response(_tehsil_payload(), 200, max_response_chars=20_000, api_id="get_tehsil_data")
    keys = list(result)
    assert keys[-1] == "body"
    assert keys.index("next_cursor") < keys.index("body")
    text = json.dumps(result)
    assert text.index('"complete"') < text.index('"body"')


def test_first_page_cursor_points_at_trimmed_list():
    result = present_response(_tehsil_payload(), 200, max_response_chars=20_000, api_id="get_tehsil_data")
    field, offset = parse_cursor(result["next_cursor"])
    assert field == "data.tehsil_data.croppingintensity_annual"
    assert offset == result["returned_count"]


def test_small_response_has_no_paging_fields():
    result = present_response(_tehsil_payload(3), 200, max_response_chars=60_000, api_id="get_tehsil_data")
    assert set(result) == {"status_code", "body"}


@pytest.mark.parametrize("bad", ["nofield", "x@-1", "x@abc", "@5", "x@"])
def test_malformed_cursor_is_rejected(bad):
    with pytest.raises(ValueError):
        parse_cursor(bad)


def test_cursor_past_end_or_wrong_field_is_rejected():
    with pytest.raises(ValueError):
        present_response(_tehsil_payload(5), 200, max_response_chars=60_000, cursor="data.tehsil_data.croppingintensity_annual@6")
    with pytest.raises(ValueError):
        present_response(_tehsil_payload(5), 200, max_response_chars=60_000, cursor="data.tehsil_data.lulc_vector@0")


def test_last_page_reports_complete():
    result = present_response(
        _tehsil_payload(10), 200, max_response_chars=60_000,
        cursor="data.tehsil_data.croppingintensity_annual@7",
    )
    assert result["complete"] is True
    assert result["truncated"] is False
    assert result["offset"] == 7
    assert result["returned_count"] == 3
    assert "next_cursor" not in result


@pytest.mark.asyncio
async def test_call_public_api_walks_all_pages_against_upstream(monkeypatch):
    monkeypatch.setattr(get_settings(), "max_response_chars", 30_000)
    payload = _tehsil_payload()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_client:
        set_http_client(mock_client)
        id_tok = identity_var.set(
            RequestIdentity(
                request_id="req-paging", client_name="pytest", api_key="k",
                api_key_fingerprint="sha256:t", api_key_hint="t", source_ip="127.0.0.1",
                forwarded_for=None, user_agent="pytest", api_key_from_header=True,
            )
        )
        out_tok = outcome_var.set(CallOutcome())
        try:
            params = {"state": "Bihar", "district": "Jamui", "tehsil": "Jamui", "data": "croppingintensity_annual"}
            seen: list[str] = []
            cursor = None
            while True:
                result = await call_public_api("get_tehsil_data", params, cursor=cursor)
                seen.extend(_uids(result))
                cursor = result.get("next_cursor")
                if cursor is None:
                    break
            assert len(seen) == 322 == len(set(seen))
        finally:
            identity_var.reset(id_tok)
            outcome_var.reset(out_tok)
            set_http_client(None)


def test_mcp_text_content_is_compact_and_within_budget(http_client, monkeypatch):
    limit = 30_000
    monkeypatch.setattr(get_settings(), "max_response_chars", limit)
    payload = _tehsil_payload()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    prev_client = corestack._client
    set_http_client(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    try:
        rpc = _mcp_call_tool(
            http_client,
            "call_public_api",
            {
                "api_id": "get_tehsil_data",
                "params": {"state": "Bihar", "district": "Jamui", "tehsil": "Jamui", "data": "croppingintensity_annual"},
            },
            headers={"X-API-Key": "test-key"},
        )
        text = rpc["result"]["content"][0]["text"]
        assert "\n" not in text
        assert len(text) < limit + 2_000
        parsed = json.loads(text)
        assert parsed["complete"] is False
        assert text.index('"next_cursor"') < text.index('"body"')
    finally:
        set_http_client(prev_client)


def _multi_dataset_tehsil_payload(n: int = 148) -> dict:
    hydro_rows = [
        {
            "metadata": {"uid": f"12_{400000 + i}", "area": 1500.0 + i},
            "annual": {
                "time": YEARS,
                "precipitation": [round(500.0 + i + k * 10, 2) for k in range(9)],
                "et": [round(320.0 + i + k * 5, 2) for k in range(9)],
                "runoff": [round(80.0 + k * 3, 2) for k in range(9)],
                "delta_g": [round(-15.0 + k * 2.5, 2) for k in range(9)],
            },
        }
        for i in range(n)
    ]
    drought_rows = [
        {
            "metadata": {"uid": f"12_{400000 + i}", "area": 1500.0 + i},
            "annual": {
                "time": YEARS,
                "kharif_cropped_area": [round(88.5 + (i + k) % 15, 2) for k in range(9)],
                "severe": [k % 3 for k in range(9)],
                "moderate": [(k + 1) % 4 for k in range(9)],
                "dry_spell": [(i + k) % 5 for k in range(9)],
            },
        }
        for i in range(n)
    ]
    return {
        "status": "success",
        "error_message": None,
        "request": {
            "state": "Punjab",
            "district": "Bathinda",
            "tehsil": "Bathinda",
            "data": "hydrological_annual,croppingdrought_kharif",
        },
        "data": {
            "tehsil_data": {
                "hydrological_annual": hydro_rows,
                "croppingdrought_kharif": drought_rows,
            },
            "tehsil_units": {
                "hydrological_annual": {"precipitation": "mm", "et": "mm", "runoff": "mm", "delta_g": "mm"},
                "croppingdrought_kharif": {
                    "kharif_cropped_area": "% of 2017-2024 normal kharif area",
                    "severe": "weeks",
                },
            },
        },
    }


def test_multi_dataset_oversized_tehsil_data_never_silently_drops_dataset():
    full = _multi_dataset_tehsil_payload(148)
    limit = 60_000
    assert len(json.dumps(full)) > limit

    seen_hydro: list[str] = []
    seen_drought: list[str] = []
    cursor = None
    pages = 0
    while True:
        result = present_response(
            json.loads(json.dumps(full)),
            200,
            max_response_chars=limit,
            api_id="get_tehsil_data",
            cursor=cursor,
        )
        pages += 1
        assert len(json.dumps(result["body"])) <= limit
        # Top-level request echo block is preserved on every page.
        assert result["body"]["request"] == full["request"]

        tehsil_data = result["body"]["data"]["tehsil_data"]
        # Both sheets are always present — croppingdrought_kharif is never silently dropped.
        assert set(tehsil_data) == {"hydrological_annual", "croppingdrought_kharif"}
        assert len(tehsil_data["hydrological_annual"]) == len(tehsil_data["croppingdrought_kharif"])
        assert result["truncated_field"] == "data.tehsil_data"
        assert result["total_count"] == 148
        assert result["offset"] == len(seen_hydro)
        assert result["returned_count"] == len(tehsil_data["hydrological_annual"])

        seen_hydro.extend(r["metadata"]["uid"] for r in tehsil_data["hydrological_annual"])
        seen_drought.extend(r["metadata"]["uid"] for r in tehsil_data["croppingdrought_kharif"])

        cursor = result.get("next_cursor")
        if cursor is None:
            assert result["complete"] is True
            assert result["truncated"] is False
            break
        assert result["complete"] is False
        assert result["truncated"] is True
        field, _ = parse_cursor(cursor)
        assert field == "data.tehsil_data"

    expected = [r["metadata"]["uid"] for r in full["data"]["tehsil_data"]["hydrological_annual"]]
    assert seen_hydro == expected
    assert seen_drought == expected
    assert pages > 1


def test_truncated_dict_always_reports_dropped_keys_and_preserves_request():
    # Nested dict (non-list) where the second key does not fit in budget.
    payload = {
        "status": "success",
        "error_message": None,
        "request": {"state": "Punjab", "district": "Patiala", "tehsil": "Patiala"},
        "data": {
            "section_a": {"blob": "a" * 350},
            "section_b": {"blob": "b" * 350},
        },
    }
    limit = 650
    result = present_response(payload, 200, max_response_chars=limit, api_id="get_tehsil_data")

    assert len(json.dumps(result["body"])) <= limit
    assert result["body"]["request"] == payload["request"]
    assert result["complete"] is False
    assert result["truncated"] is True
    assert result["truncated_field"] == "data"
    assert result["dropped_keys"] == ["section_b"]
    assert result["returned_count"] == 1
    assert result["total_count"] == 2
    # is_list=False omits next_cursor without suppressing complete=False / truncated=True / hint.
    assert "next_cursor" not in result
    assert "section_b" in result["hint"]


def test_top_level_dict_truncation_preserves_request_even_when_request_is_last():
    payload = {
        "alpha": {"blob": "x" * 300},
        "beta": {"blob": "y" * 300},
        "request": {"state": "Punjab", "tehsil": "Gurdaspur"},
    }
    limit = 500
    result = present_response(payload, 200, max_response_chars=limit, api_id="get_tehsil_data")

    assert len(json.dumps(result["body"])) <= limit
    assert result["body"]["request"] == payload["request"]
    assert result["complete"] is False
    assert result["truncated"] is True
    assert result["dropped_keys"] == ["beta"]
    assert "beta" in result["hint"]


@pytest.mark.asyncio
async def test_auto_compact_and_request_echo_and_cache(monkeypatch):
    monkeypatch.setattr(get_settings(), "max_response_chars", 30_000)
    monkeypatch.setattr(get_settings(), "upstream_cache_ttl_seconds", 60.0)
    seen_queries: list[dict[str, str]] = []
    full = _tehsil_payload(120)
    full["request"] = {
        "state": "Bihar",
        "district": "Jamui",
        "tehsil": "Jamui",
        "data": "croppingintensity_annual",
        "compact": "true",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        seen_queries.append(dict(request.url.params))
        return httpx.Response(200, json=full)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_client:
        set_http_client(mock_client)
        id_tok = identity_var.set(
            RequestIdentity(
                request_id="req-auto-compact",
                client_name="pytest",
                api_key="cache-key-1",
                api_key_fingerprint="sha256:t",
                api_key_hint="t",
                source_ip="127.0.0.1",
                forwarded_for=None,
                user_agent="pytest",
                api_key_from_header=True,
            )
        )
        out_tok = outcome_var.set(CallOutcome())
        try:
            # 1. Default call injects compact="true", preserves body["request"], and caches across pages.
            params = {
                "state": "Bihar",
                "district": "Jamui",
                "tehsil": "Jamui",
                "data": "croppingintensity_annual",
            }
            page1 = await call_public_api("get_tehsil_data", params)
            assert page1["body"]["request"] == full["request"]
            assert seen_queries[0]["compact"] == "true"
            assert page1["complete"] is False

            # Walking page 2 reuses the 60s upstream cache (still only 1 upstream HTTP call).
            page2 = await call_public_api("get_tehsil_data", params, cursor=page1["next_cursor"])
            assert page2["body"]["request"] == full["request"]
            assert len(seen_queries) == 1

            # 2. Explicit compact="false" is NOT overridden.
            await call_public_api("get_tehsil_data", {**params, "compact": "false"})
            assert len(seen_queries) == 2
            assert seen_queries[1]["compact"] == "false"

            # 3. summary="tehsil" does NOT auto-inject compact="true".
            await call_public_api("get_tehsil_data", {**params, "summary": "tehsil"})
            assert len(seen_queries) == 3
            assert "compact" not in seen_queries[2]
            assert seen_queries[2]["summary"] == "tehsil"

            # 4. Clearing cache forces a fresh upstream hit.
            clear_upstream_cache()
            await call_public_api("get_tehsil_data", params)
            assert len(seen_queries) == 4
        finally:
            identity_var.reset(id_tok)
            outcome_var.reset(out_tok)
            set_http_client(None)


@pytest.mark.asyncio
async def test_catalog_has_new_v2_routes_params_and_updated_guidance():
    listed = {item["id"]: item for item in await list_public_apis()}
    assert {"list_tehsils", "get_dataset_coverage", "get_state_summary"} <= set(listed)

    assert listed["list_tehsils"]["path"] == "/api/v2/list_tehsils/"
    assert listed["list_tehsils"]["parameters"] == ["state", "district", "dataset"]
    assert listed["get_dataset_coverage"]["path"] == "/api/v2/get_dataset_coverage/"
    assert listed["get_dataset_coverage"]["parameters"] == ["dataset", "state", "district"]
    assert listed["get_state_summary"]["path"] == "/api/v2/get_state_summary/"
    assert listed["get_state_summary"]["parameters"] == ["state", "dataset", "district", "fields", "years"]

    # get_active_locations explicitly states it is NOT a dataset coverage list.
    active = await describe_public_api("get_active_locations")
    assert "not a dataset coverage list" in active["description"].lower()
    assert "list_tehsils" in active["description"]
    assert "get_dataset_coverage" in active["description"]

    # get_tehsil_data exposes the 7 new optional query parameters and updated metadata notes.
    tehsil = await describe_public_api("get_tehsil_data")
    tehsil_params = {p["name"]: p for p in tehsil["parameters"]}
    for name in ("summary", "fields", "years", "mws_id", "compact", "limit", "offset"):
        assert name in tehsil_params
        assert tehsil_params[name]["required"] is False
    notes_text = " ".join(tehsil["notes"])
    assert "kharif_cropped_area" in notes_text
    assert "2017-2024 normal kharif area" in notes_text
    assert "lulc_vector" in notes_text
    assert "12-class" in notes_text
    assert "Plantation" not in notes_text
    assert "Plantation" not in str(tehsil["response"]["code_legends"])
    assert "missing_datasets" in notes_text

    # Geometry and layer routes include tabular-first guidance, and layer URLs note Level 3 LULC.
    for route_id in (
        "get_mws_geometries",
        "get_village_geometries",
        "get_waterbody_geometries",
        "get_generated_layer_urls",
    ):
        desc = await describe_public_api(route_id)
        assert "when to use" in desc["description"].lower()
        assert "get_state_summary" in desc["description"]
    layers = await describe_public_api("get_generated_layer_urls")
    assert "level 3" in layers["description"].lower()
    assert "LULC_level_1" in layers["description"]

    # Server instructions reflect new discovery, shortcuts, and tabular-first workflow.
    instructions = mcp.instructions or ""
    assert "list_tehsils" in instructions
    assert "get_dataset_coverage" in instructions
    assert "get_state_summary" in instructions
    assert "summary=tehsil" in instructions
    assert "NOT a dataset coverage list" in instructions
    assert "Prefer regular tabular/summary APIs" in instructions
