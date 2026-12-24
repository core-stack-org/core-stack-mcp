import json
from pathlib import Path
import sys

import httpx
import pytest

from app.catalog import (
    _cli,
    extract_openapi_parameters,
    public_api,
    public_apis,
    refresh_catalog_from_openapi,
    reset_catalog,
    sync_catalog_from_openapi,
)
from app.corestack import _clean_params, call_api, set_http_client
from app.generated_docs import TEHSIL_DATA_ALIASES, TEHSIL_DATA_TYPE_DOCS
from app.identity import CallOutcome, RequestIdentity, identity_var, outcome_var
from app.mcp_app import describe_public_api, list_public_apis
from app.present import present_response


@pytest.fixture(autouse=True)
def _restore_catalog():
    yield
    reset_catalog()


def _set_test_identity(api_key: str = "test-key"):
    id_tok = identity_var.set(
        RequestIdentity(
            request_id="req-catalog",
            client_name="pytest",
            api_key=api_key,
            api_key_fingerprint="sha256:test",
            api_key_hint="test",
            source_ip="127.0.0.1",
            forwarded_for=None,
            user_agent="pytest",
            api_key_from_header=True,
        )
    )
    out_tok = outcome_var.set(CallOutcome())
    return id_tok, out_tok


def test_geometry_routes_allow_mws_id_and_village_id():
    mws = public_api("get_mws_geometries")
    assert "mws_id" in mws.parameters
    assert "mws_id" in mws.description

    village = public_api("get_village_geometries")
    assert "village_id" in village.parameters
    assert "village_id" in village.description

    assert _clean_params(
        mws,
        {"state": "TN", "district": "Tiruvannamalai", "tehsil": "Polur", "mws_id": "12_1001"},
    ) == {"state": "TN", "district": "Tiruvannamalai", "tehsil": "Polur", "mws_id": "12_1001"}

    assert _clean_params(
        village,
        {"state": "TN", "district": "Tiruvannamalai", "tehsil": "Polur", "village_id": "624443"},
    ) == {"state": "TN", "district": "Tiruvannamalai", "tehsil": "Polur", "village_id": "624443"}

    with pytest.raises(ValueError, match="Unexpected parameters"):
        _clean_params(mws, {"state": "TN", "village_id": "624443"})

    with pytest.raises(ValueError, match="Unexpected parameters"):
        _clean_params(village, {"state": "TN", "mws_id": "12_1001"})


@pytest.mark.asyncio
async def test_describe_public_api_has_rich_schema_for_every_route():
    listed = {item["id"]: item for item in await list_public_apis()}
    for api in public_apis():
        described = await describe_public_api(api.id)
        # Strictly richer than list_public_apis.
        assert described != listed[api.id]
        assert set(described.keys()) >= {"id", "path", "description", "parameters", "example_call", "response"}

        # Every parameter has name, type, required, description, matching api.parameters.
        param_names = [p["name"] for p in described["parameters"]]
        assert param_names == list(api.parameters)
        for p in described["parameters"]:
            assert isinstance(p["type"], str) and p["type"]
            assert isinstance(p["required"], bool)
            assert isinstance(p["description"], str) and p["description"]

        # Example call is valid against _clean_params.
        example = described["example_call"]
        assert example["api_id"] == api.id
        _clean_params(api, example.get("params"))

        # Response summary and fields with units/semantics are present.
        assert described["response"]["summary"]
        assert described["response"]["fields"]


@pytest.mark.asyncio
async def test_describe_tehsil_data_and_kyl_include_allowed_values_units_and_legends():
    tehsil = await describe_public_api("get_tehsil_data")
    params_by_name = {p["name"]: p for p in tehsil["parameters"]}
    assert params_by_name["state"]["required"] is True
    assert params_by_name["data"]["required"] is False
    allowed = params_by_name["data"]["allowed_values"]
    assert len(allowed) == len(TEHSIL_DATA_TYPE_DOCS)
    assert "croppingintensity_annual" in allowed
    assert "change_detection_tree_cover_decrease" in allowed
    assert params_by_name["data"]["aliases"] == TEHSIL_DATA_ALIASES
    assert tehsil["response"]["fields"]["delta_g"] == "mm"
    assert "cropping_intensity" in tehsil["response"]["code_legends"]

    kyl = await describe_public_api("get_mws_kyl_indicators")
    assert kyl["response"]["fields"]["avg_precipitation"] == "mm"
    assert kyl["response"]["fields"]["avg_single_cropped"] == "% of cropped area"
    assert kyl["response"]["fields"]["trend_g"] == "code"
    assert kyl["response"]["code_legends"]

    latlon = await describe_public_api("get_admin_details_by_latlon")
    latlon_params = {p["name"]: p for p in latlon["parameters"]}
    assert latlon["method"] == "GET|POST"
    assert latlon_params["latitude"]["type"] == "number"
    assert latlon_params["latitude"]["required"] is False
    assert latlon_params["longitude"]["type"] == "number"
    assert latlon_params["points"]["type"] == "array"


@pytest.mark.asyncio
async def test_catalog_count_waterbody_geometries_and_updated_fields():
    apis = public_apis()
    assert len(apis) == 21
    api_ids = {api.id for api in apis}
    assert {
        "geocode",
        "list_tehsils",
        "list_basins",
        "describe_basin",
        "get_villageid_by_latlon",
        "get_dataset_coverage",
        "get_state_summary",
        "get_waterbodies_by_latlon",
        "get_waterbody_geometries",
    } <= api_ids
    assert "list_basin_tehsils" not in api_ids
    assert "batch_lookup_by_latlon" not in api_ids

    wb_latlon = await describe_public_api("get_waterbodies_by_latlon")
    assert wb_latlon["path"] == "/api/v2/get_waterbodies_by_latlon/"
    assert wb_latlon["method"] == "GET|POST"
    wb_latlon_params = {p["name"]: p for p in wb_latlon["parameters"]}
    assert list(wb_latlon_params) == ["latitude", "longitude", "limit", "points"]
    assert wb_latlon_params["latitude"]["type"] == "number"
    assert wb_latlon_params["latitude"]["required"] is False
    assert wb_latlon_params["longitude"]["type"] == "number"
    assert wb_latlon_params["longitude"]["required"] is False
    assert wb_latlon_params["limit"]["type"] == "integer"
    assert wb_latlon_params["limit"]["required"] is False
    assert wb_latlon_params["points"]["type"] == "array"
    assert wb_latlon_params["points"]["required"] is False
    assert wb_latlon["response"]["fields"]["area"].startswith("ha ")
    assert wb_latlon["response"]["fields"]["distance_m"].startswith("m ")
    assert wb_latlon["response"]["fields"]["distance_km"].startswith("km ")
    assert wb_latlon["response"]["fields"]["latitude"].startswith("degrees ")
    assert wb_latlon["response"]["fields"]["longitude"].startswith("degrees ")

    wb_geom = await describe_public_api("get_waterbody_geometries")
    assert wb_geom["path"] == "/api/v2/get_waterbody_geometries/"
    params_by_name = {p["name"]: p for p in wb_geom["parameters"]}
    assert list(params_by_name) == ["state", "district", "tehsil", "uid", "layer"]
    assert params_by_name["uid"]["required"] is False
    assert params_by_name["layer"]["required"] is False
    assert set(params_by_name["layer"]["allowed_values"]) == {"waterbody", "zoi"}
    assert wb_geom["response"]["fields"]["zoi_radius"].startswith("m ")
    assert wb_geom["response"]["fields"]["zoi_area"].startswith("ha ")
    assert wb_geom["response"]["fields"]["area_ored"].startswith("ha ")

    wb_admin = await describe_public_api("get_waterbodies_data_by_admin")
    wb_fields = wb_admin["response"]["fields"]
    assert wb_fields["zoi_radius"].startswith("m ")
    assert wb_fields["zoi_area"].startswith("ha ")
    assert wb_fields["area_ored"].startswith("ha ")
    assert "water_body_name" in wb_fields
    assert "zoi" not in wb_fields
    assert all("zoi_properties" not in desc for desc in wb_fields.values())

    mws_data = await describe_public_api("get_mws_data")
    assert "14-day" in mws_data["response"]["summary"]
    assert "14_days" in mws_data["response"]["fields"]["time"]
    assert "15-day" not in mws_data["response"]["summary"]
    fields_param = {p["name"]: p for p in mws_data["parameters"]}["fields"]
    assert all("14-day" in desc for desc in fields_param["allowed_values"].values())

    layers = await describe_public_api("get_generated_layer_urls")
    assert "signed local" in layers["description"].lower()
    assert "expires_at" in layers["description"]
    assert "signed local" in layers["response"]["summary"].lower()

    tehsil = await describe_public_api("get_tehsil_data")
    tehsil_data_param = {p["name"]: p for p in tehsil["parameters"]}["data"]
    for dataset in ("forest_fire", "solar_power", "wind_power", "ndvi", "village_gp"):
        assert dataset in tehsil_data_param["allowed_values"]
    assert tehsil_data_param["aliases"]["drought"] == "croppingdrought_kharif"
    assert tehsil_data_param["aliases"]["ndvi_shrub"] == "ndvi"


@pytest.mark.asyncio
async def test_call_api_forwards_mws_id_and_village_id_to_backend():
    seen_queries: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_queries.append(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {"uid": "12_1001"},
                        "geometry": {
                            "type": "Polygon",
                            "coordinates": [[[80.0, 12.0], [80.1, 12.0], [80.1, 12.1], [80.0, 12.0]]],
                        },
                    }
                ],
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as mock_client:
        set_http_client(mock_client)
        id_tok, out_tok = _set_test_identity()
        try:
            res_mws = await call_api(
                "get_mws_geometries",
                {"state": "TN", "district": "D", "tehsil": "T", "mws_id": "12_1001"},
                include_geometry=True,
            )
            res_village = await call_api(
                "get_village_geometries",
                {"state": "TN", "district": "D", "tehsil": "T", "village_id": "624443"},
                include_geometry=True,
            )
            res_wb = await call_api(
                "get_waterbody_geometries",
                {
                    "state": "Karnataka",
                    "district": "Mysuru",
                    "tehsil": "Mysuru",
                    "uid": "1132021",
                    "layer": "zoi",
                },
                include_geometry=False,
            )
            assert res_mws["status_code"] == 200
            assert res_village["status_code"] == 200
            assert res_wb["status_code"] == 200
            assert res_wb["geometry_omitted"] is True
            assert "bbox" in res_wb["body"]["features"][0]
            assert seen_queries[0]["mws_id"] == "12_1001"
            assert seen_queries[1]["village_id"] == "624443"
            assert seen_queries[2]["uid"] == "1132021"
            assert seen_queries[2]["layer"] == "zoi"
        finally:
            identity_var.reset(id_tok)
            outcome_var.reset(out_tok)
            set_http_client(None)


def test_geometry_truncation_hints_suggest_mws_id_and_village_id():
    fc = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {"uid": f"id_{i}"},
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [[[80.0, 12.0 + j * 0.001] for j in range(30)]],
                },
            }
            for i in range(10)
        ],
    }

    mws_res = present_response(
        fc, 200, max_response_chars=1_200, api_id="get_mws_geometries", include_geometry=True
    )
    assert "mws_id=" in mws_res["hint"]

    village_res = present_response(
        fc, 200, max_response_chars=1_200, api_id="get_village_geometries", include_geometry=True
    )
    assert "village_id=" in village_res["hint"]

    wb_full_res = present_response(
        fc, 200, max_response_chars=1_200, api_id="get_waterbody_geometries", include_geometry=True
    )
    assert "uid=" in wb_full_res["hint"]
    assert "include_geometry=false" in wb_full_res["hint"]

    wb_compact_res = present_response(
        fc, 200, max_response_chars=300, api_id="get_waterbody_geometries", include_geometry=False
    )
    assert "uid=" in wb_compact_res["hint"]
    assert "waterbody or ZOI" in wb_compact_res["hint"]


@pytest.mark.asyncio
async def test_call_api_get_waterbodies_by_latlon_forwards_params_and_truncation_hint():
    seen_requests: list[httpx.Request] = []
    sample_waterbodies = [
        {
            "UID": f"13060{i:02d}",
            "MWS_UID": "12_91477",
            "waterbody_name": f"Talab {i}",
            "area": 2.56,
            "distance_m": 100.0 + i * 25.0,
            "distance_km": round((100.0 + i * 25.0) / 1000.0, 2),
            "latitude": 25.901,
            "longitude": 82.451,
        }
        for i in range(10)
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        return httpx.Response(
            200,
            json={
                "status": "success",
                "error_message": None,
                "data": {
                    "location": {
                        "State": "Uttar Pradesh",
                        "District": "Jaunpur",
                        "Tehsil": "Badlapur",
                    },
                    "query_point": {"latitude": 25.9, "longitude": 82.45},
                    "waterbodies": sample_waterbodies[:2],
                    "waterbody_units": {
                        "UID": "id",
                        "MWS_UID": "id",
                        "waterbody_name": "name",
                        "area": "ha",
                        "distance_m": "m",
                        "distance_km": "km",
                        "latitude": "degrees",
                        "longitude": "degrees",
                    },
                },
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as mock_client:
        set_http_client(mock_client)
        id_tok, out_tok = _set_test_identity()
        try:
            res = await call_api(
                "get_waterbodies_by_latlon",
                {"latitude": 25.9, "longitude": 82.45, "limit": 2},
            )
            assert res["status_code"] == 200
            assert len(res["body"]["data"]["waterbodies"]) == 2
            assert seen_requests[0].url.path == "/api/v2/get_waterbodies_by_latlon/"
            assert dict(seen_requests[0].url.params) == {
                "latitude": "25.9",
                "longitude": "82.45",
                "limit": "2",
            }
        finally:
            identity_var.reset(id_tok)
            outcome_var.reset(out_tok)
            set_http_client(None)

    with pytest.raises(ValueError, match="Unexpected parameters"):
        _clean_params(
            public_api("get_waterbodies_by_latlon"),
            {"latitude": 25.9, "longitude": 82.45, "state": "Uttar Pradesh"},
        )

    truncated = present_response(
        {"status": "success", "error_message": None, "data": {"waterbodies": sample_waterbodies}},
        200,
        max_response_chars=450,
        api_id="get_waterbodies_by_latlon",
        include_geometry=False,
    )
    assert truncated["truncated"] is True
    assert "limit=" in truncated["hint"]


def test_extract_and_sync_from_openapi3_spec():
    spec = {
        "openapi": "3.0.3",
        "components": {
            "parameters": {
                "StateParam": {"name": "state", "in": "query", "required": True},
            }
        },
        "paths": {
            "/api/v2/get_village_geometries": {  # no trailing slash
                "parameters": [
                    {"$ref": "#/components/parameters/StateParam"},
                    {"name": "X-API-Key", "in": "header"},
                ],
                "get": {
                    "parameters": [
                        {"name": "district", "in": "query", "required": True},
                        {"name": "tehsil", "in": "query", "required": True},
                        {"name": "village_id", "in": "query", "required": False},
                        {
                            "name": "simplify",
                            "in": "query",
                            "required": False,
                            "description": "Simplify tolerance",
                            "schema": {"type": "number"},
                        },
                    ]
                },
            },
            "/api/v2/not_whitelisted/": {
                "get": {"parameters": [{"name": "foo", "in": "query"}]}
            },
        },
    }

    extracted = extract_openapi_parameters(spec)
    assert extracted == {
        "get_village_geometries": ("state", "district", "tehsil", "village_id", "simplify")
    }

    changed = sync_catalog_from_openapi(spec)
    assert changed == ["get_village_geometries"]
    assert public_api("get_village_geometries").parameters == (
        "state",
        "district",
        "tehsil",
        "village_id",
        "simplify",
    )
    specs = {p.name: p for p in public_api("get_village_geometries").parameter_specs}
    assert specs["simplify"].type == "number"
    assert specs["simplify"].description == "Simplify tolerance"
    # Non-whitelisted paths are never added; untouched routes keep static fallback params.
    with pytest.raises(KeyError):
        public_api("not_whitelisted")
    assert public_api("get_mws_geometries").parameters == (
        "state",
        "district",
        "tehsil",
        "mws_id",
    )


def test_extract_from_swagger2_with_base_path():
    spec = {
        "swagger": "2.0",
        "basePath": "/api/v2",
        "parameters": {
            "TehsilParam": {"name": "tehsil", "in": "query"},
        },
        "paths": {
            "/get_mws_geometries/": {
                "get": {
                    "parameters": [
                        {"name": "state", "in": "query"},
                        {"name": "district", "in": "query"},
                        {"$ref": "#/parameters/TehsilParam"},
                        {"name": "mws_id", "in": "query"},
                        {"name": "format", "in": "query"},
                    ]
                }
            }
        },
    }

    extracted = extract_openapi_parameters(spec)
    assert extracted == {
        "get_mws_geometries": ("state", "district", "tehsil", "mws_id", "format")
    }


@pytest.mark.asyncio
async def test_refresh_catalog_from_openapi_updates_mcp_tools_and_preserves_allowed_values():
    spec = {
        "openapi": "3.1.0",
        "paths": {
            "/api/v2/get_tehsil_data/": {
                "get": {
                    "parameters": [
                        {"name": "state", "in": "query", "required": True},
                        {"name": "district", "in": "query", "required": True},
                        {"name": "tehsil", "in": "query", "required": True},
                        {"name": "data", "in": "query", "required": False},
                        {"name": "mws_id", "in": "query", "required": False, "description": "Filter by MWS"},
                    ]
                }
            }
        },
    }

    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=spec))
    async with httpx.AsyncClient(transport=transport) as client:
        changed = await refresh_catalog_from_openapi(client, "https://example.test/openapi.json")
        assert changed == ["get_tehsil_data"]

    listed = {item["id"]: item for item in await list_public_apis()}
    assert "mws_id" in listed["get_tehsil_data"]["parameters"]

    described = await describe_public_api("get_tehsil_data")
    params_by_name = {p["name"]: p for p in described["parameters"]}
    assert "mws_id" in params_by_name
    assert params_by_name["mws_id"]["description"] == "Filter by MWS"
    # Curated dataset allowed_values and aliases are preserved when OpenAPI does not supply an enum.
    assert "croppingdrought_kharif" in params_by_name["data"]["allowed_values"]
    assert params_by_name["data"]["aliases"]["drought"] == "croppingdrought_kharif"


def test_catalog_cli_reports_drift_and_ok(tmp_path):
    spec_file = tmp_path / "openapi.json"
    spec_file.write_text(
        json.dumps(
            {
                "openapi": "3.0.0",
                "paths": {
                    "/api/v2/get_mws_geometries/": {
                        "get": {
                            "parameters": [
                                {"name": "state", "in": "query"},
                                {"name": "district", "in": "query"},
                                {"name": "tehsil", "in": "query"},
                                {"name": "mws_id", "in": "query"},
                            ]
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    assert _cli(["catalog", str(spec_file)]) == 0

    spec_file.write_text(
        json.dumps(
            {
                "openapi": "3.0.0",
                "paths": {
                    "/api/v2/get_mws_geometries/": {
                        "get": {
                            "parameters": [
                                {"name": "state", "in": "query"},
                                {"name": "district", "in": "query"},
                                {"name": "tehsil", "in": "query"},
                                {"name": "mws_id", "in": "query"},
                                {"name": "new_filter", "in": "query"},
                            ]
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    assert _cli(["catalog", str(spec_file)]) == 1


def test_generate_catalog_docs_parses_backend_files(tmp_path):
    scripts_dir = Path(__file__).resolve().parents[1] / "scripts"
    sys.path.insert(0, str(scripts_dir))
    try:
        import generate_catalog_docs
    finally:
        sys.path.remove(str(scripts_dir))

    sources = {
        "public_api/dataset_filters.py": (
            'TEHSIL_DATA_TYPE_DOCS = [("all", "Everything"), ("drought", "Drought weeks")]\n'
            'TEHSIL_DATA_ALIASES = {"old_name": "drought"}\n'
        ),
        "public_api/swagger_schemas.py": (
            "from drf_yasg import openapi\n"
            'latitude_param = openapi.Parameter("latitude", openapi.IN_QUERY, '
            'description="Lat", type=openapi.TYPE_NUMBER, required=True)\n'
            'auth_param = openapi.Parameter("X-API-Key", openapi.IN_HEADER, '
            'description="Key", type=openapi.TYPE_STRING, required=True)\n'
        ),
        "utilities/openmeteo_format.py": (
            'KYL_INDICATOR_UNIT_OVERRIDES = {"avg_precipitation": "mm"}\n'
            'GENERATED_LAYER_FIELD_UNITS = {"layer_url": "url"}\n'
            'ACTIVE_LOCATION_FIELD_HINTS = {"label": "display_name"}\n'
            'ADMIN_DETAIL_FIELD_HINTS = {"State": "state_name"}\n'
            'MWS_BY_LATLON_FIELD_HINTS = {"uid": "mws_identifier"}\n'
            'MWS_REPORT_FIELD_HINTS = {"Mws_report_url": "url"}\n'
            'METADATA_FIELD_UNITS = {"area": "ha"}\n'
            'ANNUAL_METRIC_UNIT_OVERRIDES = {"delta_g": "mm"}\n'
        ),
    }

    output = generate_catalog_docs.generate_module(sources, "test-backend")
    ns: dict = {}
    exec(compile(output, "<generated>", "exec"), ns)
    assert ns["TEHSIL_DATA_TYPE_DOCS"] == {"all": "Everything", "drought": "Drought weeks"}
    assert ns["TEHSIL_DATA_ALIASES"] == {"old_name": "drought"}
    assert "latitude_param" in ns["SWAGGER_QUERY_PARAMS"]
    assert ns["SWAGGER_QUERY_PARAMS"]["latitude_param"]["type"] == "number"
    assert "auth_param" not in ns["SWAGGER_QUERY_PARAMS"]
    assert ns["KYL_INDICATOR_UNITS"] == {"avg_precipitation": "mm"}

    # Also verify starred TEHSIL_SHEET_SPECS expansion from stats_generator/sheet_names.py.
    sources_with_specs = {
        **sources,
        "stats_generator/sheet_names.py": (
            'TEHSIL_SHEET_SPECS = (\n'
            '    ("forest_fire", "forest_fire", "Forest fire frequency"),\n'
            '    ("solar_power", "solar_power", "India solar power tracker "),\n'
            ')\n'
        ),
        "public_api/dataset_filters.py": (
            "from stats_generator.sheet_names import TEHSIL_SHEET_SPECS\n"
            "TEHSIL_DATA_TYPE_DOCS = [\n"
            '    ("all", "Everything"),\n'
            "    *[(api_key, description) for _, api_key, description in TEHSIL_SHEET_SPECS],\n"
            "]\n"
            'TEHSIL_DATA_ALIASES = {"drought": "croppingdrought_kharif"}\n'
        ),
    }
    output_specs = generate_catalog_docs.generate_module(sources_with_specs, "test-backend-specs")
    ns_specs: dict = {}
    exec(compile(output_specs, "<generated-specs>", "exec"), ns_specs)
    assert ns_specs["TEHSIL_DATA_TYPE_DOCS"] == {
        "all": "Everything",
        "forest_fire": "Forest fire frequency",
        "solar_power": "India solar power tracker",
    }
    assert ns_specs["TEHSIL_DATA_ALIASES"] == {"drought": "croppingdrought_kharif"}


@pytest.mark.asyncio
async def test_basin_village_and_dual_get_post_dispatch():
    listed = {item["id"]: item for item in await list_public_apis()}
    assert listed["list_basins"]["method"] == "GET"
    assert listed["describe_basin"]["method"] == "GET"
    for route_id in (
        "get_admin_details_by_latlon",
        "get_mwsid_by_latlon",
        "get_villageid_by_latlon",
        "get_waterbodies_by_latlon",
    ):
        assert listed[route_id]["method"] == "GET|POST"

    basins_desc = await describe_public_api("list_basins")
    assert basins_desc["path"] == "/api/v2/list_basins/"
    assert basins_desc["method"] == "GET"
    assert [p["name"] for p in basins_desc["parameters"]] == ["include_sub_basins"]

    describe_desc = await describe_public_api("describe_basin")
    assert describe_desc["path"] == "/api/v2/describe_basin/"
    assert describe_desc["method"] == "GET"
    desc_param_names = [p["name"] for p in describe_desc["parameters"]]
    assert "sub_basin" in desc_param_names
    assert "include_tehsils" in desc_param_names
    assert "include_mws" in desc_param_names

    village_desc = await describe_public_api("get_villageid_by_latlon")
    assert village_desc["path"] == "/api/v2/get_villageid_by_latlon/"
    assert village_desc["method"] == "GET|POST"
    assert [p["name"] for p in village_desc["parameters"]] == ["latitude", "longitude", "points"]

    # GET route rejects nested list/dict values
    with pytest.raises(ValueError, match="must be a string or number"):
        _clean_params(public_api("describe_basin"), {"basin": ["Godavari"]})

    # Dual route rejects unknown keys and mixing latitude/longitude with points
    with pytest.raises(ValueError, match="Unexpected parameters"):
        _clean_params(public_api("get_mwsid_by_latlon"), {"points": [], "bogus": 1})
    with pytest.raises(ValueError, match="Do not mix"):
        _clean_params(
            public_api("get_mwsid_by_latlon"),
            {"latitude": 25.2, "longitude": 75.0, "points": [{"latitude": 25.2, "longitude": 75.0}]},
        )

    # Dual route auto-dispatches GET for lat/lon and POST JSON body for points=[...]
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "error_message": None,
                    "data": {
                        "total_points": len(body["points"]),
                        "resolved_count": len(body["points"]),
                        "error_count": 0,
                        "tehsils_touched": 1,
                        "results": [
                            {
                                "id": p.get("id", str(i)),
                                "latitude": p["latitude"],
                                "longitude": p["longitude"],
                                "status": "ok",
                                "village_id": "97412",
                                "village_name": "Kachhola",
                            }
                            for i, p in enumerate(body["points"])
                        ],
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "status": "success",
                "error_message": None,
                "data": {
                    "village_details": {
                        "State": "Rajasthan",
                        "District": "Bhilwara",
                        "Tehsil": "Mandalgarh",
                        "village_id": "97412",
                        "village_name": "Kachhola",
                    }
                },
            },
        )

    batch_payload = {
        "points": [
            {"id": "p1", "latitude": 25.202316, "longitude": 75.086864},
            {"id": "p2", "latitude": 25.2105, "longitude": 75.0912},
        ],
    }
    id_tok, out_tok = _set_test_identity()
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            set_http_client(client)
            r_get = await call_api("get_villageid_by_latlon", {"latitude": 25.2, "longitude": 75.08})
            r_post1 = await call_api("get_villageid_by_latlon", batch_payload)
            r_post2 = await call_api("get_villageid_by_latlon", batch_payload)
    finally:
        set_http_client(None)
        identity_var.reset(id_tok)
        outcome_var.reset(out_tok)

    assert len(seen) == 2  # 1 GET + 1 POST (second POST served from upstream cache)
    assert seen[0].method == "GET"
    assert seen[0].url.path == "/api/v2/get_villageid_by_latlon/"
    assert dict(seen[0].url.params) == {"latitude": "25.2", "longitude": "75.08"}
    assert seen[1].method == "POST"
    assert seen[1].url.path == "/api/v2/get_villageid_by_latlon/"
    assert dict(seen[1].url.params) == {}
    assert json.loads(seen[1].content.decode("utf-8")) == batch_payload
    assert r_get["body"]["data"]["village_details"]["village_id"] == "97412"
    assert r_post1["body"]["data"]["total_points"] == 2
    assert r_post2["body"] == r_post1["body"]


def test_openapi_sync_supports_dual_get_post_schema():
    swagger2_spec = {
        "swagger": "2.0",
        "basePath": "/api",
        "paths": {
            "/v2/get_waterbodies_by_latlon/": {
                "get": {
                    "parameters": [
                        {"name": "latitude", "in": "query", "required": True, "type": "number"},
                        {"name": "longitude", "in": "query", "required": True, "type": "number"},
                        {"name": "limit", "in": "query", "required": False, "type": "integer"},
                    ]
                },
                "post": {
                    "parameters": [
                        {
                            "name": "data",
                            "in": "body",
                            "required": True,
                            "schema": {
                                "type": "object",
                                "required": ["points"],
                                "properties": {
                                    "points": {"type": "array", "description": "Coords"},
                                    "limit": {"type": "integer"},
                                },
                            },
                        }
                    ]
                },
            }
        },
    }
    extracted = extract_openapi_parameters(swagger2_spec)
    assert extracted["get_waterbodies_by_latlon"] == ("latitude", "longitude", "limit", "points")
    sync_catalog_from_openapi(swagger2_spec)
    assert public_api("get_waterbodies_by_latlon").parameters == (
        "latitude",
        "longitude",
        "limit",
        "points",
    )


@pytest.mark.asyncio
async def test_geocode_dual_get_post_dispatch_and_validation():
    geo = await describe_public_api("geocode")
    assert geo["path"] == "/api/v2/geocode/"
    assert geo["method"] == "GET|POST"
    params_by_name = {p["name"]: p for p in geo["parameters"]}
    assert list(params_by_name) == [
        "state",
        "district",
        "block_or_tehsil",
        "panchayat",
        "village",
        "query",
        "limit",
        "locations",
    ]
    assert params_by_name["locations"]["type"] == "array"

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "error_message": None,
                    "data": {
                        "total": len(body["locations"]),
                        "resolved": len(body["locations"]),
                        "ambiguous": 0,
                        "partial": 0,
                        "not_found": 0,
                        "errors": 0,
                        "results": [
                            {
                                "id": loc.get("id", str(idx)),
                                "status": "exact",
                                "candidates": [{"names": {"village": loc.get("village")}}],
                            }
                            for idx, loc in enumerate(body["locations"])
                        ],
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "status": "success",
                "error_message": None,
                "data": {
                    "status": "exact",
                    "candidates": [
                        {
                            "score": 1.0,
                            "codes": {"tehsil_soi_id": 3067, "village_lgd_code": 96173},
                            "names": {
                                "state": "Rajasthan",
                                "district": "Bhilwara",
                                "tehsil": "Mandalgarh",
                                "village": "Barundni",
                            },
                            "representative_point": {"latitude": 25.160392, "longitude": 74.94348},
                            "is_active": True,
                        }
                    ],
                },
            },
        )

    batch_payload = {
        "locations": [
            {
                "id": "loc_1",
                "state": "Rajasthan",
                "district": "Bhilwara",
                "block_or_tehsil": "Mandalgarh",
                "village": "Barundni",
            },
            {"id": "loc_2", "query": "Birai Nawadih"},
        ]
    }
    id_tok, out_tok = _set_test_identity()
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            set_http_client(client)
            r_get = await call_api(
                "geocode",
                {
                    "state": "Rajasthan",
                    "district": "Bhilwara",
                    "block_or_tehsil": "Mandalgarh",
                    "village": "Barundni",
                },
            )
            r_post = await call_api("geocode", batch_payload)
            with pytest.raises(ValueError, match="Do not mix top-level location fields"):
                await call_api(
                    "geocode",
                    {"state": "Rajasthan", "locations": batch_payload["locations"]},
                )
    finally:
        set_http_client(None)
        identity_var.reset(id_tok)
        outcome_var.reset(out_tok)

    assert len(seen) == 2
    assert seen[0].method == "GET"
    assert seen[0].url.path == "/api/v2/geocode/"
    assert dict(seen[0].url.params) == {
        "state": "Rajasthan",
        "district": "Bhilwara",
        "block_or_tehsil": "Mandalgarh",
        "village": "Barundni",
    }
    assert seen[1].method == "POST"
    assert seen[1].url.path == "/api/v2/geocode/"
    assert dict(seen[1].url.params) == {}
    assert json.loads(seen[1].content.decode("utf-8")) == batch_payload
    assert r_get["body"]["data"]["candidates"][0]["codes"]["village_lgd_code"] == 96173
    assert r_post["body"]["data"]["total"] == 2
