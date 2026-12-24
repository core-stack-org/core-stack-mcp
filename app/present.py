"""Prepare upstream CoRE Stack responses for MCP clients without breaking JSON."""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
import re
from typing import Any

_GEOJSON_GEOMETRY_TYPES = frozenset(
    {
        "Point",
        "MultiPoint",
        "LineString",
        "MultiLineString",
        "Polygon",
        "MultiPolygon",
        "GeometryCollection",
    }
)

_WKT_PREFIX_RE = re.compile(
    r"^\s*(?:SRID=\d+\s*;\s*)?"
    r"(POINT|MULTIPOINT|LINESTRING|MULTILINESTRING|POLYGON|MULTIPOLYGON|GEOMETRYCOLLECTION)\b",
    re.IGNORECASE,
)
_WKT_PAIR_RE = re.compile(
    r"(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s+(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)"
)

_GEOMETRY_FIELD_NAMES = frozenset({"geometry", "geom"})
_MAX_OMITTED_KEYS_LISTED = 10
_MAX_DROPPED_KEYS_LISTED = 50
_TOP_LEVEL_PRESERVE_KEYS = ("request",)


@dataclass
class _TruncationInfo:
    truncated: bool = False
    returned_count: int | None = None
    total_count: int | None = None
    truncated_field: str | None = None
    omitted_keys: list[str] | None = None
    omitted_key_count: int | None = None
    dropped_keys: list[str] | None = None
    first_item_chars: int | None = None
    is_list: bool = False


def _json_len(value: Any) -> int:
    return len(json.dumps(value))


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_geojson_geometry(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    geom_type = value.get("type")
    if geom_type not in _GEOJSON_GEOMETRY_TYPES:
        return False
    if geom_type == "GeometryCollection":
        return isinstance(value.get("geometries"), list)
    return "coordinates" in value


def _geometry_bbox(geom: dict[str, Any]) -> list[float] | None:
    """Compute [min_lon, min_lat, max_lon, max_lat] for a GeoJSON geometry."""
    existing = _valid_bbox(geom.get("bbox"))
    if existing is not None:
        return existing

    geom_stack: list[dict[str, Any]] = [geom]
    coord_stack: list[Any] = []
    found = False
    min_x = min_y = max_x = max_y = 0.0

    while geom_stack or coord_stack:
        if coord_stack:
            item = coord_stack.pop()
            if isinstance(item, (list, tuple)) and item:
                first = item[0]
                if _is_number(first):
                    if len(item) >= 2 and _is_number(item[1]):
                        x = float(first) if isinstance(first, float) else first
                        y = float(item[1]) if isinstance(item[1], float) else item[1]
                        if not found:
                            min_x = max_x = x
                            min_y = max_y = y
                            found = True
                        else:
                            if x < min_x:
                                min_x = x
                            elif x > max_x:
                                max_x = x
                            if y < min_y:
                                min_y = y
                            elif y > max_y:
                                max_y = y
                else:
                    coord_stack.extend(item)
            continue

        current = geom_stack.pop()
        if not isinstance(current, dict):
            continue
        if current.get("type") == "GeometryCollection":
            geometries = current.get("geometries")
            if isinstance(geometries, list):
                geom_stack.extend(g for g in geometries if isinstance(g, dict))
        else:
            coords = current.get("coordinates")
            if coords is not None:
                coord_stack.append(coords)

    if not found:
        return None
    return [min_x, min_y, max_x, max_y]


def _wkt_info(value: str) -> tuple[str, list[float] | None] | None:
    match = _WKT_PREFIX_RE.match(value)
    if not match:
        return None
    geom_type = match.group(1).upper()
    found = False
    min_x = min_y = max_x = max_y = 0.0
    for x_text, y_text in _WKT_PAIR_RE.findall(value[match.end() :]):
        x = float(x_text)
        y = float(y_text)
        if not (math.isfinite(x) and math.isfinite(y)):
            continue
        if not found:
            min_x = max_x = x
            min_y = max_y = y
            found = True
        else:
            if x < min_x:
                min_x = x
            elif x > max_x:
                max_x = x
            if y < min_y:
                min_y = y
            elif y > max_y:
                max_y = y
    return geom_type, ([min_x, min_y, max_x, max_y] if found else None)


def _valid_bbox(value: Any) -> list[float] | None:
    if isinstance(value, list) and len(value) in (4, 6) and all(_is_number(v) for v in value):
        if len(value) == 6:
            return [value[0], value[1], value[3], value[4]]
        return list(value)
    return None


def compact_geometries(payload: Any) -> tuple[Any, bool]:
    """Replace GeoJSON/WKT shapes with bounding boxes while preserving IDs and properties."""
    omitted = False

    def _walk(node: Any) -> Any:
        nonlocal omitted
        if isinstance(node, list):
            return [_walk(item) for item in node]
        if not isinstance(node, dict):
            return node

        # GeoJSON Feature: remove geometry coordinates, keep id/properties and add bbox.
        if node.get("type") == "Feature" and "geometry" in node:
            geom = node.get("geometry")
            if _is_geojson_geometry(geom):
                omitted = True
                bbox = _valid_bbox(node.get("bbox")) or _geometry_bbox(geom)
                compacted = {
                    k: _walk(v)
                    for k, v in node.items()
                    if k not in {"geometry", "bbox"}
                }
                compacted["geometry_type"] = geom["type"]
                if bbox is not None:
                    compacted["bbox"] = bbox
                return compacted
            if isinstance(geom, str):
                parsed = _wkt_info(geom)
                if parsed is not None:
                    omitted = True
                    geom_type, bbox = parsed
                    compacted = {
                        k: _walk(v)
                        for k, v in node.items()
                        if k not in {"geometry", "bbox"}
                    }
                    compacted["geometry_type"] = geom_type
                    if bbox is not None:
                        compacted["bbox"] = bbox
                    return compacted

        # Standalone GeoJSON geometry dict.
        if _is_geojson_geometry(node):
            omitted = True
            bbox = _geometry_bbox(node)
            result: dict[str, Any] = {"type": node["type"]}
            if bbox is not None:
                result["bbox"] = bbox
            return result

        # Generic dict (including FeatureCollection and tabular rows).
        new_dict: dict[str, Any] = {}
        for key, value in node.items():
            if key in _GEOMETRY_FIELD_NAMES and isinstance(value, str):
                parsed = _wkt_info(value)
                if parsed is not None:
                    omitted = True
                    geom_type, bbox = parsed
                    summary: dict[str, Any] = {"type": geom_type}
                    if bbox is not None:
                        summary["bbox"] = bbox
                    new_dict[key] = summary
                    continue
            new_dict[key] = _walk(value)
        return new_dict

    return _walk(payload), omitted


def _truncate_list(items: list[Any], budget: int) -> tuple[list[Any], _TruncationInfo]:
    kept: list[Any] = []
    used = 2  # "[]"
    first_item_chars: int | None = None
    for index, item in enumerate(items):
        item_len = _json_len(item)
        sep = 2 if kept else 0  # ", "
        if used + sep + item_len <= budget:
            kept.append(item)
            used += sep + item_len
        else:
            if index == 0:
                first_item_chars = item_len
            break
    return kept, _TruncationInfo(
        truncated=True,
        returned_count=len(kept),
        total_count=len(items),
        first_item_chars=first_item_chars,
        is_list=True,
    )


def _truncate_json_string(value: str, budget: int) -> str:
    """Shorten a string so json.dumps(result) fits in budget."""
    if budget <= 2:
        return ""
    if _json_len(value) <= budget:
        return value
    low, high = 0, len(value)
    while low < high:
        mid = (low + high + 1) // 2
        if _json_len(value[:mid]) <= budget:
            low = mid
        else:
            high = mid - 1
    return value[:low]


def _prefix_field(prefix: str, child: str | None) -> str:
    return f"{prefix}.{child}" if child else prefix


def _find_dominant_container_key(mapping: dict[str, Any], budget: int) -> str | None:
    """Identify a wrapper dict's main container key (e.g. 'features', 'data', 'results')."""
    if mapping.get("type") == "FeatureCollection" and isinstance(mapping.get("features"), list):
        return "features"

    if len(mapping) > 30:
        return None

    container_sizes: list[tuple[int, str]] = []
    for key, value in mapping.items():
        if isinstance(value, (list, dict)):
            container_sizes.append((_json_len(value), key))

    if not container_sizes:
        return None

    container_sizes.sort(reverse=True)
    largest_size, largest_key = container_sizes[0]
    second_size = container_sizes[1][0] if len(container_sizes) > 1 else 0

    # Treat as a wrapper dict only if one container clearly dominates and everything else
    # is small metadata leaving at least half the budget for the main container.
    if largest_size > budget // 2 and second_size <= budget // 4:
        return largest_key
    return None


def _truncate_dict(
    mapping: dict[str, Any],
    budget: int,
    *,
    preserve_keys: tuple[str, ...] = (),
) -> tuple[dict[str, Any], _TruncationInfo]:
    if budget < 2:
        all_keys = [str(k) for k in mapping]
        return {}, _TruncationInfo(
            truncated=True,
            returned_count=0,
            total_count=len(mapping),
            omitted_keys=all_keys[:_MAX_OMITTED_KEYS_LISTED] if all_keys else None,
            omitted_key_count=len(all_keys) if all_keys else None,
            dropped_keys=all_keys[:_MAX_DROPPED_KEYS_LISTED] if all_keys else None,
        )

    # 1. Wrapper dict with one dominant container key (FeatureCollection, {"data": [...]}, etc.).
    dominant_key = _find_dominant_container_key(mapping, budget)
    if dominant_key is not None:
        empty_placeholder: Any = [] if isinstance(mapping[dominant_key], list) else {}
        skeleton = {
            k: (empty_placeholder if k == dominant_key else v) for k, v in mapping.items()
        }
        skeleton_len = _json_len(skeleton)
        if skeleton_len <= budget and (
            dominant_key == "features" or skeleton_len <= budget // 2
        ):
            remaining = budget - (skeleton_len - 2)
            trimmed_value, sub = _truncate_json(mapping[dominant_key], remaining)
            skeleton[dominant_key] = trimmed_value
            sub.truncated_field = _prefix_field(str(dominant_key), sub.truncated_field)
            return skeleton, sub

    # Reserve small mandatory envelope keys (such as top-level "request") so they are never dropped.
    preserved: dict[str, Any] = {}
    preserved_overhead = 0
    if preserve_keys:
        for pkey in preserve_keys:
            if pkey in mapping:
                candidate = {**preserved, pkey: mapping[pkey]}
                cand_len = _json_len(candidate)
                if cand_len <= budget // 2:
                    preserved[pkey] = mapping[pkey]
                    preserved_overhead = cand_len - 2

    remaining_items = [(k, v) for k, v in mapping.items() if k not in preserved]

    # 2. General mapping dict: pack as many complete key-value pairs as fit.
    kept: dict[str, Any] = dict(preserved)
    used = 2 + preserved_overhead
    kept_non_preserved = 0
    for key, value in remaining_items:
        key_len = len(json.dumps(key))
        val_len = _json_len(value)
        entry_len = key_len + 2 + val_len  # '": '
        sep = 2 if kept else 0  # ", "
        if used + sep + entry_len <= budget:
            kept[key] = value
            used += sep + entry_len
            kept_non_preserved += 1
        else:
            break

    if kept_non_preserved > 0:
        omitted = [str(k) for k, _ in remaining_items[kept_non_preserved:]]
        return kept, _TruncationInfo(
            truncated=True,
            returned_count=len(kept),
            total_count=len(mapping),
            omitted_keys=omitted[:_MAX_OMITTED_KEYS_LISTED],
            omitted_key_count=len(omitted),
            dropped_keys=omitted[:_MAX_DROPPED_KEYS_LISTED],
        )

    # 3. Even the very first non-preserved entry exceeded the remaining budget: shrink it structurally.
    first_key, first_value = remaining_items[0]
    sep_overhead = 2 if preserved else 0
    key_overhead = 2 + preserved_overhead + sep_overhead + len(json.dumps(first_key)) + 2
    remaining = budget - key_overhead
    omitted = [str(k) for k, _ in remaining_items[1:]]
    if isinstance(first_value, (list, dict)) and remaining >= 2:
        trimmed_first, sub = _truncate_json(first_value, remaining)
        sub.truncated_field = _prefix_field(str(first_key), sub.truncated_field)
        if omitted:
            sub.omitted_keys = omitted[:_MAX_OMITTED_KEYS_LISTED]
            sub.omitted_key_count = len(omitted)
            sub.dropped_keys = omitted[:_MAX_DROPPED_KEYS_LISTED]
        return {**preserved, first_key: trimmed_first}, sub

    if isinstance(first_value, str) and remaining >= 2:
        trimmed_str = _truncate_json_string(first_value, remaining)
        return {**preserved, first_key: trimmed_str}, _TruncationInfo(
            truncated=True,
            returned_count=len(preserved) + (1 if len(remaining_items) == 1 else 0),
            total_count=len(mapping),
            truncated_field=str(first_key),
            omitted_keys=omitted[:_MAX_OMITTED_KEYS_LISTED] if omitted else None,
            omitted_key_count=len(omitted) if omitted else None,
            dropped_keys=omitted[:_MAX_DROPPED_KEYS_LISTED] if omitted else None,
        )

    all_omitted = [str(k) for k, _ in remaining_items]
    return preserved, _TruncationInfo(
        truncated=True,
        returned_count=len(preserved),
        total_count=len(mapping),
        first_item_chars=_json_len(first_value),
        omitted_keys=all_omitted[:_MAX_OMITTED_KEYS_LISTED],
        omitted_key_count=len(all_omitted),
        dropped_keys=all_omitted[:_MAX_DROPPED_KEYS_LISTED],
    )


def _truncate_json(
    value: Any,
    budget: int,
    *,
    preserve_keys: tuple[str, ...] = (),
) -> tuple[Any, _TruncationInfo]:
    if _json_len(value) <= budget:
        return value, _TruncationInfo(truncated=False)
    if isinstance(value, list):
        return _truncate_list(value, budget)
    if isinstance(value, dict):
        return _truncate_dict(value, budget, preserve_keys=preserve_keys)
    if isinstance(value, str):
        return _truncate_json_string(value, budget), _TruncationInfo(truncated=True)
    return value, _TruncationInfo(truncated=True)


def _get_lockstep_tehsil_data(payload: Any) -> tuple[dict[str, Any], list[str]] | None:
    """Return (tehsil_data, list_keys) when payload has multi-dataset data.tehsil_data."""
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    tehsil_data = data.get("tehsil_data")
    if not isinstance(tehsil_data, dict):
        return None
    list_keys = [k for k, v in tehsil_data.items() if isinstance(v, list)]
    if len(list_keys) <= 1:
        return None
    return tehsil_data, list_keys


def _truncate_lockstep_tehsil_data(
    payload: dict[str, Any],
    tehsil_data: dict[str, Any],
    list_keys: list[str],
    budget: int,
) -> tuple[dict[str, Any], _TruncationInfo] | None:
    """Slice every list in data.tehsil_data in lockstep so no dataset is ever dropped."""
    max_rows = max((len(tehsil_data[k]) for k in list_keys), default=0)

    def _slice(k: int) -> dict[str, Any]:
        sliced_td = {
            key: (val[:k] if key in list_keys else val) for key, val in tehsil_data.items()
        }
        sliced_data = {**payload["data"], "tehsil_data": sliced_td}
        return {**payload, "data": sliced_data}

    if _json_len(_slice(0)) > budget:
        return None

    low, high = 0, max_rows
    while low < high:
        mid = (low + high + 1) // 2
        if _json_len(_slice(mid)) <= budget:
            low = mid
        else:
            high = mid - 1

    body = _slice(low)
    if low == max_rows:
        return body, _TruncationInfo(
            truncated=False,
            returned_count=max_rows,
            total_count=max_rows,
            truncated_field="data.tehsil_data",
            is_list=True,
        )

    first_item_chars = _json_len(_slice(1)) if low == 0 and max_rows > 0 else None
    return body, _TruncationInfo(
        truncated=True,
        returned_count=low,
        total_count=max_rows,
        truncated_field="data.tehsil_data",
        first_item_chars=first_item_chars,
        is_list=True,
    )


def _route_hint(api_id: str | None, *, include_geometry: bool) -> str:
    if api_id == "get_tehsil_data":
        return (
            "Call again with one dataset name in data= "
            "(e.g. data='croppingintensity_annual'), "
            "or narrow with summary='tehsil', fields=, years=, mws_id=, or limit=/offset=."
        )
    if api_id == "get_state_summary":
        return "Narrow the response by passing district=, fields=, or years= (e.g. years='latest')."
    if api_id == "list_tehsils":
        return "Narrow the response by passing district= or specific dataset= keys."
    if api_id == "list_basins":
        return "Narrow the response by passing include_sub_basins=false, or call describe_basin for one basin."
    if api_id == "describe_basin":
        return (
            "Narrow the response by passing sub_basin=, state=, district=, include_tehsils=false, "
            "or keeping include_datasets=false and include_mws=false (or paging MWS with limit=/offset=)."
        )
    if api_id == "geocode":
        return (
            "Narrow the response by passing a smaller limit= (default 5) "
            "or splitting locations into smaller batch chunks (max 500 per request)."
        )
    if api_id in {
        "get_admin_details_by_latlon",
        "get_mwsid_by_latlon",
        "get_villageid_by_latlon",
    }:
        return "For batch POST calls, split points into smaller chunks (max 500 per request)."
    if api_id == "get_active_locations":
        return "Narrow the response by passing state, district, or tehsil in params."
    if api_id == "get_mws_data":
        return "Narrow the response by passing specific fields= (e.g. fields='et,runoff')."
    if api_id == "get_mws_kyl_indicators":
        return "Narrow the response by passing specific fields=."
    if api_id == "get_waterbodies_data_by_admin":
        return "Call get_waterbody_data with a specific uid= to inspect one waterbody in full."
    if api_id == "get_waterbodies_by_latlon":
        return "Narrow the response by passing a smaller limit= (default 5, max 50)."
    if api_id == "get_mws_geometries":
        if include_geometry:
            return (
                "Full polygon shapes exceeded the size limit. Call again with mws_id= "
                "for one micro-watershed shape, or with include_geometry=false (default) "
                "to get all IDs and bounding boxes."
            )
        return (
            "Only a subset of micro-watersheds fit in one response; pass mws_id= "
            "for a single micro-watershed or use get_mwsid_by_latlon for a point."
        )
    if api_id == "get_village_geometries":
        if include_geometry:
            return (
                "Full polygon shapes exceeded the size limit. Call again with village_id= "
                "for one village shape, or with include_geometry=false (default) "
                "to get all IDs and bounding boxes."
            )
        return (
            "Only a subset of villages fit in one response; pass village_id= "
            "to fetch a specific village."
        )
    if api_id == "get_waterbody_geometries":
        if include_geometry:
            return (
                "Full polygon shapes exceeded the size limit. Call again with uid= "
                "for one waterbody/ZOI shape, or with include_geometry=false (default) "
                "to get all UIDs and bounding boxes."
            )
        return (
            "Only a subset of waterbodies fit in one response; pass uid= "
            "to fetch a specific waterbody or ZOI polygon."
        )
    return (
        "Call again with narrower query parameters (such as mws_id=, village_id=, uid=, "
        "one dataset in data=, or specific fields= where supported by the route)."
    )


def _format_dropped_keys_hint(info: _TruncationInfo) -> str | None:
    if not info.omitted_key_count:
        return None
    listed = info.dropped_keys or info.omitted_keys or []
    sample = ", ".join(listed)
    loc = f" in '{info.truncated_field}'" if info.truncated_field else ""
    if info.omitted_key_count > len(listed):
        return f"Dropped {info.omitted_key_count} keys{loc} (e.g. {sample})."
    if sample:
        return f"Dropped keys{loc}: {sample}."
    return None


def _build_truncation_hint(
    info: _TruncationInfo,
    api_id: str | None,
    *,
    include_geometry: bool,
) -> str:
    parts: list[str] = []
    if info.returned_count is not None and info.total_count is not None:
        target = f" in '{info.truncated_field}'" if info.truncated_field else ""
        parts.append(f"Showing {info.returned_count} of {info.total_count} items{target}.")
        if info.returned_count == 0 and info.first_item_chars is not None:
            parts.append(f"The first item alone is {info.first_item_chars} characters.")
    dropped_msg = _format_dropped_keys_hint(info)
    if dropped_msg:
        parts.append(dropped_msg)
    parts.append(_route_hint(api_id, include_geometry=include_geometry))
    return " ".join(parts)


_CURSOR_SEPARATOR = "@"


def parse_cursor(cursor: str) -> tuple[str, int]:
    field, sep, offset_text = cursor.rpartition(_CURSOR_SEPARATOR)
    if not sep or not field or not offset_text.isdigit():
        raise ValueError(
            f"Invalid cursor {cursor!r}. Pass the next_cursor value from the previous response unchanged."
        )
    return field, int(offset_text)


def _format_cursor(field: str, offset: int) -> str:
    return f"{field}{_CURSOR_SEPARATOR}{offset}"


def _apply_cursor(payload: Any, cursor: str) -> tuple[Any, str, int, int]:
    field, offset = parse_cursor(cursor)
    parts = field.split(".")
    node = payload
    for part in parts[:-1]:
        if not isinstance(node, dict) or part not in node:
            raise ValueError(f"Cursor field {field!r} is not present in this response.")
        node = node[part]
    leaf = parts[-1]
    if not isinstance(node, dict) or leaf not in node:
        raise ValueError(f"Cursor field {field!r} is not present in this response.")
    target = node[leaf]
    if isinstance(target, list):
        if offset > len(target):
            raise ValueError(f"Cursor offset {offset} is past the end ({len(target)} items).")
        node[leaf] = target[offset:]
        return payload, field, offset, len(target)
    if isinstance(target, dict) and field == "data.tehsil_data":
        list_keys = [k for k, v in target.items() if isinstance(v, list)]
        if len(list_keys) > 1:
            total = max((len(target[k]) for k in list_keys), default=0)
            if offset > total:
                raise ValueError(f"Cursor offset {offset} is past the end ({total} items).")
            for k in list_keys:
                target[k] = target[k][offset:]
            return payload, field, offset, total
    raise ValueError(f"Cursor field {field!r} is not a list in this response.")


_GEOMETRY_OMITTED_HINT = (
    "Geometry coordinates omitted; feature properties/IDs and bbox "
    "[min_lon, min_lat, max_lon, max_lat] returned instead. "
    "Call again with include_geometry=true to request full shapes."
)


def present_response(
    payload: Any,
    status_code: int,
    *,
    max_response_chars: int,
    api_id: str | None = None,
    include_geometry: bool = False,
    cursor: str | None = None,
) -> dict[str, Any]:
    """Format an upstream payload within max_response_chars without ever cutting inside JSON."""
    if isinstance(payload, str):
        total_chars = len(payload)
        if total_chars <= max_response_chars:
            return {"status_code": status_code, "body": payload}
        return {
            "status_code": status_code,
            "body": payload[:max_response_chars],
            "truncated": True,
            "returned_chars": max_response_chars,
            "total_chars": total_chars,
            "hint": (
                f"Plain-text response trimmed to {max_response_chars} of {total_chars} characters. "
                + _route_hint(api_id, include_geometry=include_geometry)
            ),
        }

    geometry_omitted = False
    if not include_geometry:
        payload, geometry_omitted = compact_geometries(payload)

    page_field: str | None = None
    page_offset = 0
    page_total: int | None = None
    if cursor:
        payload, page_field, page_offset, page_total = _apply_cursor(payload, cursor)

    lockstep = _get_lockstep_tehsil_data(payload)
    if lockstep is not None and _json_len(payload) > max_response_chars:
        lockstep_result = _truncate_lockstep_tehsil_data(
            payload, lockstep[0], lockstep[1], max_response_chars
        )
        if lockstep_result is not None:
            body, info = lockstep_result
        else:
            body, info = _truncate_json(
                payload, max_response_chars, preserve_keys=_TOP_LEVEL_PRESERVE_KEYS
            )
    else:
        body, info = _truncate_json(
            payload, max_response_chars, preserve_keys=_TOP_LEVEL_PRESERVE_KEYS
        )

    result: dict[str, Any] = {"status_code": status_code}

    hints: list[str] = []
    if geometry_omitted:
        result["geometry_omitted"] = True
        hints.append(_GEOMETRY_OMITTED_HINT)

    has_dropped_keys = bool(info.omitted_key_count)
    list_trimmed = (
        info.truncated
        and info.is_list
        and info.truncated_field is not None
        and not has_dropped_keys
    )
    paged_field = info.truncated_field if list_trimmed else page_field
    truncated_field = info.truncated_field if info.truncated_field is not None else page_field

    if page_field is not None and paged_field == page_field and not has_dropped_keys:
        returned = info.returned_count if info.truncated else page_total - page_offset
        total = page_total
    elif page_field is None and list_trimmed:
        returned = info.returned_count
        total = info.total_count
    else:
        paged_field = None
        returned = info.returned_count
        total = info.total_count

    next_offset = page_offset + (returned or 0)
    has_more = (
        paged_field is not None
        and total is not None
        and bool(returned)
        and next_offset < total
        and not has_dropped_keys
    )

    if info.truncated or page_field is not None or has_dropped_keys:
        result["complete"] = not info.truncated and not has_more and not has_dropped_keys
        result["truncated"] = info.truncated or has_more or has_dropped_keys
        if truncated_field is not None:
            result["truncated_field"] = truncated_field
        if returned is not None:
            result["returned_count"] = returned
        if total is not None:
            result["total_count"] = total
        if paged_field is not None and total is not None:
            result["offset"] = page_offset
        if has_more:
            result["next_cursor"] = _format_cursor(paged_field, next_offset)
        if info.dropped_keys:
            result["dropped_keys"] = info.dropped_keys
        if info.omitted_keys:
            result["omitted_keys"] = info.omitted_keys
            if info.omitted_key_count is not None:
                result["omitted_key_count"] = info.omitted_key_count
        if has_more:
            hints.append(
                f"Showing {returned} of {total} items in '{paged_field}' "
                f"(offset {page_offset}). "
                f"Call again with the same api_id and params plus cursor='{result['next_cursor']}' "
                "for the next page; repeat until next_cursor is absent. "
                "Do not compute totals or averages from a partial page."
            )
            if info.truncated:
                hints.append(_route_hint(api_id, include_geometry=include_geometry))
        elif info.truncated or has_dropped_keys:
            hints.append(
                _build_truncation_hint(info, api_id, include_geometry=include_geometry)
            )

    if hints:
        result["hint"] = " ".join(hints)

    result["body"] = body
    return result
