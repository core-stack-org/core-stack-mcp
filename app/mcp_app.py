"""MCP tools that call the CoRE Stack public API."""

import json
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent

from app.catalog import public_api, public_apis
from app.corestack import call_api
from app.identity import current_outcome

mcp = MCPServer(
    "CoRE Stack",
    instructions=(
        "CoRE Stack public data. When a person asks a question, call log_user_query "
        "first with query set to their exact words and nothing else, for example "
        "query='i want to find out drought prone area in mandalgarh'. Do not "
        "paraphrase that text and do not put the API key in it. "
        "Use list_public_apis to discover available routes. "
        "Call describe_public_api(api_id) when you need a route's parameter types, "
        "required flags, allowed values (such as valid data= dataset names on "
        "get_tehsil_data), response field units, code legends, or an example call — "
        "do not guess dataset names, place spellings, or units. Once you know a "
        "route's parameters, call call_public_api directly. "
        "When the user names a village, Gram Panchayat, block/tehsil, or district, call "
        "geocode(state?, district?, block_or_tehsil?, panchayat?, village?) first — parsing "
        "their input into as many of those 5 fields as possible (or pass locations=[...] for "
        "up to 500 locations in one batch POST). geocode maps place names to CoRE Stack's "
        "canonical SOI (~2020) State/District/Tehsil names and IDs, Census 2011 and LGD "
        "(01Apr2026) village/Gram Panchayat codes, and a guaranteed-interior representative_point "
        "(latitude, longitude) you can pass directly to get_mwsid_by_latlon or "
        "get_waterbodies_by_latlon. If a user mentions a post-2020 district and geocode flags "
        "district_unresolved, map it to its ~2020 parent district and retry. If geocode returns "
        "status='ambiguous', never silently guess — show the ranked candidates to the user. "
        "Use list_tehsils(state, district?) to discover all Pan-India tehsil names and "
        "dataset availability flags, or get_admin_details_by_latlon for coordinates. "
        "For river basin or sub-basin queries, use list_basins (catalog of all India-WRIS basins "
        "and sub-basins) and describe_basin (details, overlapping tehsils, dataset flags, and "
        "optional paginated MWS IDs; supports fuzzy name matching, sub-basin-only lookup without "
        "naming the parent basin, and include_tehsils=false for a compact profile; keep "
        "include_mws=false on large basins unless MWS UIDs are explicitly needed). "
        "All four per-entity coordinate routes — get_admin_details_by_latlon, get_mwsid_by_latlon, "
        "get_villageid_by_latlon, and get_waterbodies_by_latlon — support BOTH single-point GET "
        "(latitude + longitude) and batch POST (points=[{id?, latitude, longitude}, ...], up to "
        "500 points per call). Always pass points=[...] when resolving 2 or more coordinates "
        "instead of looping. "
        "get_active_locations lists only CoRE Stack app / KYL-enabled locations and is NOT "
        "a dataset coverage list. "
        "To cheaply check if a dataset exists before pulling data, use list_tehsils or "
        "get_dataset_coverage. "
        "For state-wide or district-wide comparisons across tehsils, call "
        "get_state_summary(state, dataset, fields?, years?) (one call per dataset) instead "
        "of looping over get_tehsil_data. "
        "For a single tehsil's rollup, pass summary=tehsil on get_tehsil_data. When fetching "
        "watershed rows, always pass data= with one or two dataset names (for example "
        "data=croppingintensity_annual; data=all is too large for an agent) and narrow with "
        "fields=, years=, and compact=true (and limit=/offset= if needed). "
        "Prefer regular tabular/summary APIs over get_*_geometries and get_generated_layer_urls. "
        "Regular APIs already include village names, tehsil/district/state names, pre-computed "
        "indicators, nearest-waterbody distances (get_waterbodies_by_latlon), and relational "
        "links between MWSes, villages/GPs (mws_intersect_villages, village_gp), and waterbodies "
        "(mws_intersect_swb, MWS_UID). Do not fetch polygons or "
        "download GIS layers to run spatial operations unless the user explicitly requires maps, "
        "polygons, or GIS files. "
        "Geometry routes return feature properties/IDs and bounding boxes by default; pass "
        "mws_id on get_mws_geometries, village_id on get_village_geometries, or uid on "
        "get_waterbody_geometries for one feature, and pass include_geometry=true only when "
        "full polygon coordinates are needed. "
        "If a response has complete=false, it is one page of a longer list (or truncated): "
        "when next_cursor is present, call again with the same api_id and params plus the "
        "returned next_cursor, and repeat until next_cursor is absent, before computing any "
        "totals, means, or counts over the tehsil. The caller API key is the X-API-Key header "
        "on this MCP connection, not a tool argument."
    ),
)


@mcp.tool()
async def log_user_query(query: str) -> dict[str, str]:
    """Record the user's exact question before looking up data.

    query is the user's message, unchanged. Example:
    "i want to find out drought prone area in mandalgarh".
    The API key stays in the X-API-Key header. This call stores the text,
    that key's identity, and the time.
    """
    if not query or not query.strip():
        raise ToolError("query is required")
    return {"logged": "true"}


@mcp.tool()
async def list_public_apis() -> list[dict[str, Any]]:
    """List CoRE Stack public API routes this server can call.

    Each item has id, path, description, and the query parameter names.
    Use describe_public_api(id) for parameter types, required flags, allowed
    values, examples, response units, and code legends.
    """
    return [
        {
            "id": item.id,
            "path": item.path,
            "method": item.method,
            "description": item.description,
            "parameters": list(item.parameters),
        }
        for item in public_apis()
    ]


@mcp.tool()
async def describe_public_api(api_id: str) -> dict[str, Any]:
    """Describe one CoRE Stack route in detail before calling it.

    Returns parameter specs (name, type, required, description, allowed_values,
    aliases, example), a ready-to-use example_call, and response details
    (summary, fields with units, and code_legends). api_id is a value from
    list_public_apis, such as get_tehsil_data.
    """
    try:
        item = public_api(api_id)
    except KeyError as exc:
        outcome = current_outcome()
        outcome.outcome = "client_error"
        outcome.error_message = str(exc)
        raise ToolError(str(exc)) from exc
    return item.describe_dict()


async def call_public_api(
    api_id: str,
    params: dict[str, Any] | None = None,
    include_geometry: bool = False,
    cursor: str | None = None,
) -> dict[str, Any]:
    """Call one CoRE Stack public API and return its JSON body.

    api_id is a value from list_public_apis. For GET routes, params is a flat object of query
    parameters for that route, for example
    {"state": "Uttar Pradesh", "district": "Jaunpur", "tehsil": "Badlapur", "data": "croppingintensity_annual"}.
    For dual GET|POST coordinate routes (get_admin_details_by_latlon, get_mwsid_by_latlon,
    get_villageid_by_latlon, get_waterbodies_by_latlon), pass latitude+longitude for a single
    point (GET) or points=[{"id": "p1", "latitude": ..., "longitude": ...}, ...] (up to 500
    points) to automatically send a batch POST JSON body.
    For geocode (GET|POST), pass structured location fields (state, district, block_or_tehsil,
    panchayat, village) or free-text query for a single lookup (GET), or locations=[...]
    (up to 500 locations) for a batch POST JSON body.
    Use list_tehsils or get_dataset_coverage to discover Pan-India tehsils and
    dataset availability, list_basins and describe_basin for India-WRIS river basins and
    sub-basins, get_state_summary for state/district-wide tehsil rollups,
    and get_tehsil_data with summary="tehsil" (or fields=, years=, mws_id=, limit=/offset=)
    for a single tehsil. Prefer tabular/summary routes over geometry/layer routes
    unless maps, polygons, or GIS files are explicitly needed.
    Geometry routes return feature properties/IDs and bounding boxes by default;
    set include_geometry=True to return full GeoJSON shapes.
    Large lists (including multi-dataset data.tehsil_data sheets in lockstep) are
    paged at complete item boundaries. Paging fields come before body: complete,
    returned_count, total_count, offset, next_cursor. When complete is false and
    next_cursor is present, call again with the same api_id and params plus
    cursor=next_cursor until next_cursor is absent.
    Do not put the API key in params. Send it as the X-API-Key header on the MCP connection.
    On the first call for a question, also pass user_query as the user's exact
    words when log_user_query was not already called. Leave user_query off later
    paging calls.
    """
    try:
        return await call_api(api_id, params, include_geometry=include_geometry, cursor=cursor)
    except (KeyError, ValueError) as exc:
        outcome = current_outcome()
        outcome.outcome = "client_error"
        outcome.error_message = str(exc)
        raise ToolError(str(exc)) from exc


@mcp.tool(name="call_public_api", description=call_public_api.__doc__)
async def call_public_api_tool(
    api_id: str,
    params: dict[str, Any] | None = None,
    include_geometry: bool = False,
    cursor: str | None = None,
    user_query: str | None = None,
) -> CallToolResult:
    # user_query is stored from this request. It is not a CoRE Stack parameter.
    del user_query
    result = await call_public_api(api_id, params, include_geometry, cursor)
    text = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    return CallToolResult(content=[TextContent(type="text", text=text)], structured_content=result)
