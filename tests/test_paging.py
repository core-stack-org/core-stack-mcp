import json

import httpx
import pytest

from app import corestack
from app.config import get_settings
from app.corestack import set_http_client
from app.identity import CallOutcome, RequestIdentity, identity_var, outcome_var
from app.mcp_app import call_public_api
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
