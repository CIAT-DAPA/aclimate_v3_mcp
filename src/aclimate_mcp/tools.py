from __future__ import annotations

import functools
from datetime import date, datetime
from typing import Any, Awaitable, Callable, Literal

import httpx
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.fastmcp.utilities.types import Image
from pydantic import BaseModel, Field

from aclimatesdkpy import AClimateClient
from aclimatesdkpy.aclimate_api_error import AClimateAPIError
from aclimatesdkpy.aclimate_auth_error import AClimateAuthError
from aclimatesdkpy.aclimate_models import (
    Admin1,
    Admin2,
    AdminAreaLayer,
    IndicatorFeature,
    Location,
    MinMaxDateRecord,
    MinMaxMonthRecord,
    PointDataRequest,
    PointDataResponse,
    PolygonDataRequest,
)
from aclimatesdkpy.context_builder import ContextBuilder
from aclimate_mcp.models import (
    _IndicatorPoint,
    AdminAreaMatch,
    AdminAreaSearchResult,
    AvailableDateRange,
    PolygonAreaStats,
    ClimateMeasureSeries,
    ClimatologyResponse,
    ClimatologyMeasureSeries,
    ClimateSeriesResponse,
    IndicatorSeries,
    IndicatorHistoryResponse,
    RasterLayer,
)

# Lazy provider: resolves the shared client inside the running event loop.
GetClient = Callable[[], Awaitable[AClimateClient]]

# Raw time-series responses are capped so a single tool call cannot flood the
# agent's context window (one year of daily data for one location is ~74k
# tokens as raw JSON; the summary of the same data is ~170 tokens).
RAW_RECORD_LIMIT = 2000

Detail = Literal["summary", "raw"]

_DETAIL_HINT = (
    " Set detail='summary' (default) for a compact statistical narrative, or "
    "detail='raw' for the full series grouped by measure "
    f"(rejected above {RAW_RECORD_LIMIT} data points — narrow the range or "
    "use the summary)."
)

# ── OUTPUT MODELS ─────────────────────────────────────────────────────────────
# The SDK models type several date fields as datetime. Pydantic serializes
# naive datetimes without a timezone ("2024-01-01T00:00:00"), which strict
# RFC3339 validators on the MCP client side reject against the advertised
# "date-time" format (error -32602 on every call). Everything the MCP returns
# therefore carries plain YYYY-MM-DD strings — always valid, and directly
# usable as the start_date/end_date inputs of the climate tools.
def _date_str(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)[:10]

def _to_date_range(record) -> AvailableDateRange:
    return AvailableDateRange(
        id=record.id,
        name=record.name,
        location_id=record.location_id,
        location_name=record.location_name,
        min_date=_date_str(record.min_date),
        value_at_min_date=record.min_value,
        max_date=_date_str(record.max_date),
        value_at_max_date=record.max_value,
    )

def _to_indicator_point(record) -> _IndicatorPoint:
    return _IndicatorPoint(
        indicator_id=record.indicator_id,
        indicator_name=record.indicator_name,
        indicator_short_name=record.indicator_short_name,
        indicator_unit=record.indicator_unit,
        location_id=record.location_id,
        location_name=record.location_name,
        value=record.value,
        period=record.period,
        start_date=_date_str(record.start_date),
        end_date=_date_str(record.end_date),
    )

def _group_climate_records(location_id: int, records) -> ClimateSeriesResponse:
    measures: dict[str, ClimateMeasureSeries] = {}
    location_name = None
    for record in records:
        location_name = location_name or record.location_name
        key = record.measure_short_name or record.measure_name or str(record.measure_id)
        measure = measures.get(key)
        if measure is None:
            measure = ClimateMeasureSeries(
                measure=record.measure_short_name,
                name=record.measure_name,
                unit=record.measure_unit,
            )
            measures[key] = measure
        measure.series.append((record.date.isoformat(), record.value))
    for measure in measures.values():
        measure.series.sort(key=lambda point: point[0])
    return ClimateSeriesResponse(
        location_id=location_id,
        location_name=location_name,
        total_points=len(records),
        measures=list(measures.values()),
    )

def _group_climatology_records(location_id: int, records) -> ClimatologyResponse:
    measures: dict[str, ClimatologyMeasureSeries] = {}
    location_name = None
    for record in records:
        location_name = location_name or record.location_name
        key = record.measure_short_name or record.measure_name or str(record.measure_id)
        measure = measures.get(key)
        if measure is None:
            measure = ClimatologyMeasureSeries(
                measure=record.measure_short_name,
                name=record.measure_name,
                unit=record.measure_unit,
            )
            measures[key] = measure
        measure.series.append((record.month, record.value))
    for measure in measures.values():
        measure.series.sort(key=lambda point: point[0])
    return ClimatologyResponse(
        location_id=location_id,
        location_name=location_name,
        total_points=len(records),
        measures=list(measures.values()),
    )

def _group_indicator_points(location_id: int, points: list[_IndicatorPoint]) -> IndicatorHistoryResponse:
    indicators: dict[int, IndicatorSeries] = {}
    location_name = None
    for point in points:
        location_name = location_name or point.location_name
        indicator = indicators.get(point.indicator_id)
        if indicator is None:
            indicator = IndicatorSeries(
                indicator_id=point.indicator_id,
                indicator=point.indicator_short_name,
                name=point.indicator_name,
                unit=point.indicator_unit,
                period=point.period,
            )
            indicators[point.indicator_id] = indicator
        indicator.series.append((point.start_date, point.end_date, point.value))
    for indicator in indicators.values():
        indicator.series.sort(key=lambda point: point[0] or "")
    return IndicatorHistoryResponse(
        location_id=location_id,
        location_name=location_name,
        total_points=len(points),
        indicators=list(indicators.values()),
    )

# ── GEOMETRY SUMMARY ──────────────────────────────────────────────────────────
def _walk_positions(coordinates):
    """Yield every [lon, lat] position in a GeoJSON coordinates array."""
    if not isinstance(coordinates, (list, tuple)):
        return
    if coordinates and isinstance(coordinates[0], (int, float)):
        yield coordinates
        return
    for part in coordinates:
        yield from _walk_positions(part)


def _summarize_feature(feature: dict) -> AdminAreaMatch:
    geometry = feature.get("geometry") or {}
    west = south = east = north = None
    vertices = 0
    for position in _walk_positions(geometry.get("coordinates")):
        if len(position) < 2:
            continue
        lon, lat = position[0], position[1]
        vertices += 1
        west = lon if west is None else min(west, lon)
        east = lon if east is None else max(east, lon)
        south = lat if south is None else min(south, lat)
        north = lat if north is None else max(north, lat)
    return AdminAreaMatch(
        properties=feature.get("properties") or {},
        geometry_type=geometry.get("type"),
        vertices=vertices,
        bbox=None if west is None else [west, south, east, north],
    )


# ── ZONAL STATISTICS ──────────────────────────────────────────────────────────
def _extract_area_names(features) -> list[str]:
    """Best-effort display names for the matched areas (keys vary per layer)."""
    names: list[str] = []
    for feature in features:
        properties = feature.get("properties") or {}
        name = None
        for key, value in properties.items():
            if isinstance(value, str) and "name" in key.lower():
                name = value
                break
        if name is None:
            name = next((v for v in properties.values() if isinstance(v, str)), None)
        if name and name not in names:
            names.append(name)
    return names


def _zonal_stats_from_zip(zip_bytes: bytes) -> list[tuple[str, float, float, float, float, int]]:
    """Per-date statistics from the API's ZIP of clipped GeoTIFFs ({date}.tif).

    The API has already clipped each raster to the polygon (outside pixels are
    nodata), so no geometry work is needed here: read each band masked and
    reduce it. Dates with no valid pixel are skipped."""
    import io
    import zipfile

    # Imported lazily: rasterio is only needed by this tool, and keeping it out
    # of module import keeps `mcp run` startup light.
    from rasterio.io import MemoryFile

    rows: list[tuple[str, float, float, float, float, int]] = []
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
        for name in sorted(archive.namelist()):
            if not name.lower().endswith((".tif", ".tiff")):
                continue
            with MemoryFile(archive.read(name)) as memory, memory.open() as src:
                band = src.read(1, masked=True)
                valid = int(band.count())
                if valid == 0:
                    continue
                stem = name.rsplit("/", 1)[-1].rsplit(".", 1)[0]
                rows.append(
                    (
                        stem,
                        round(float(band.mean()), 4),
                        float(band.min()),
                        float(band.max()),
                        round(float(band.std()), 4),
                        valid,
                    )
                )
    return rows


MAX_MAPS_PER_CALL = 12


def _style_colormap(styles_response):
    """(cmap, norm, vmin, vmax, style_name) from the layer's GeoServer style.

    Uses the first style (the default one, per the API contract) that has a
    usable color map: at least two entries with numeric quantities. Honors the
    SLD semantics: "ramp" interpolates between breaks; "intervals"/"values"
    paint flat bands between consecutive breaks. Entry opacity becomes alpha
    (styles often mark their lowest break fully transparent). Returns None
    when no style qualifies, so the caller falls back to the heuristic."""
    from matplotlib.colors import (
        BoundaryNorm,
        LinearSegmentedColormap,
        ListedColormap,
        Normalize,
        to_rgba,
    )

    for style in (styles_response.styles if styles_response else []) or []:
        entries = [e for e in style.color_map if e.quantity is not None and e.color]
        if len(entries) < 2:
            continue
        entries.sort(key=lambda e: e.quantity)
        quantities = [float(e.quantity) for e in entries]
        vmin, vmax = quantities[0], quantities[-1]
        if vmax <= vmin:
            continue
        colors = [
            to_rgba(e.color, alpha=1.0 if e.opacity is None else float(e.opacity))
            for e in entries
        ]
        if style.color_map_type == "ramp" or style.color_map_type is None:
            positions = [(q - vmin) / (vmax - vmin) for q in quantities]
            cmap = LinearSegmentedColormap.from_list(
                style.name, list(zip(positions, colors))
            )
            norm = Normalize(vmin=vmin, vmax=vmax)
        else:  # "intervals" / "values": flat band up to each break
            cmap = ListedColormap(colors[1:], name=style.name)
            norm = BoundaryNorm(quantities, ncolors=len(colors) - 1)
        cmap = cmap.copy()
        cmap.set_bad(alpha=0)  # nodata (outside the polygon) stays transparent
        return cmap, norm, vmin, vmax, style.name
    return None


def _palette_for(store: str, workspace: str) -> str:
    """Colormap heuristic from the layer naming; generic fallback."""
    text = f"{workspace} {store}".lower()
    if "prec" in text or "rain" in text or "lluvia" in text:
        return "YlGnBu"
    if "tmax" in text or "temp" in text or "heat" in text:
        return "YlOrRd"
    if "tmin" in text:
        return "PuBu"
    if "srad" in text or "solar" in text or "rad" in text:
        return "YlOrBr"
    return "viridis"


def _rasters_from_zip(zip_bytes: bytes):
    """[(date, masked_array, extent)] from the API's ZIP of clipped GeoTIFFs."""
    import io
    import zipfile

    from rasterio.io import MemoryFile

    rasters = []
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
        for name in sorted(archive.namelist()):
            if not name.lower().endswith((".tif", ".tiff")):
                continue
            with MemoryFile(archive.read(name)) as memory, memory.open() as src:
                band = src.read(1, masked=True)
                if int(band.count()) == 0:
                    continue
                stem = name.rsplit("/", 1)[-1].rsplit(".", 1)[0]
                bounds = src.bounds
                rasters.append(
                    (stem, band, [bounds.left, bounds.right, bounds.bottom, bounds.top])
                )
    return rasters


def _render_map_png(band, extent, title: str, cmap, norm) -> bytes:
    """One styled PNG from a clipped raster: transparent nodata, shared scale.

    Uses matplotlib's object-oriented API (no pyplot) so no global state leaks
    between concurrent tool calls. Imported lazily, like rasterio."""
    import io

    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    figure = Figure(figsize=(6.4, 4.4), dpi=110)
    FigureCanvasAgg(figure)
    ax = figure.add_subplot()
    image = ax.imshow(band, cmap=cmap, norm=norm, extent=extent, origin="upper")
    colorbar = figure.colorbar(image, ax=ax, shrink=0.85, pad=0.02)
    ax.set_title(title, fontsize=10)
    ax.set_xlabel("Longitude", fontsize=8)
    ax.set_ylabel("Latitude", fontsize=8)
    ax.tick_params(labelsize=7)
    ax.grid(alpha=0.2, linewidth=0.4)
    figure.tight_layout()
    buffer = io.BytesIO()
    figure.savefig(buffer, format="png", facecolor="white")
    return buffer.getvalue()


# ── ERROR TRANSLATION ─────────────────────────────────────────────────────────
# The SDK raises transport/auth/API errors that mean nothing to the calling
# agent. Translate them into messages that say what to do next, and never
# forward auth details (they could echo server credentials back to the caller).
def _tool_errors(func):
    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        try:
            return await func(*args, **kwargs)
        except ToolError:
            raise
        except AClimateAuthError as exc:
            raise ToolError(
                "The AClimate MCP server could not authenticate against the "
                "AClimate API. This is a server-side configuration problem "
                "(ACLIMATE_CLIENT_ID / ACLIMATE_CLIENT_SECRET); it cannot be "
                "fixed from this conversation. Report it to the operator."
            ) from exc
        except AClimateAPIError as exc:
            if exc.status_code == 404:
                raise ToolError(
                    "The AClimate API has no data for these parameters. Check "
                    "the location_id with search_locations_by_name and the "
                    "valid ranges with the get_available_* tools, then retry."
                ) from exc
            if exc.status_code >= 500:
                raise ToolError(
                    f"The AClimate API failed with a server error "
                    f"({exc.status_code}). This is usually transient — retry "
                    "once; if it persists, the service is down."
                ) from exc
            raise ToolError(
                f"The AClimate API rejected the request: {exc}. "
                "Review the parameters and retry."
            ) from exc
        except httpx.TransportError as exc:
            raise ToolError(
                "Could not reach the AClimate API (network error or timeout). "
                "This is usually transient — retry once; if it persists, the "
                "service is unreachable."
            ) from exc

    return wrapper


# ── INPUT VALIDATION ──────────────────────────────────────────────────────────
# Reject malformed parameters before spending an API round trip, with messages
# that say exactly what to send instead.
def _iso_date(value: str, field: str) -> date:
    # Canonical YYYY-MM-DD only. fromisoformat() alone is not enough: Python
    # 3.11+ also accepts compact forms like "20240101" that 3.10 rejects and
    # that would travel verbatim to the API.
    try:
        parsed = date.fromisoformat(value)
        if value != parsed.isoformat():
            raise ValueError
        return parsed
    except ValueError:
        raise ToolError(
            f"{field} must be an ISO date in YYYY-MM-DD format, got {value!r}."
        ) from None


def _validate_date_range(start_date: str, end_date: str) -> None:
    start = _iso_date(start_date, "start_date")
    end = _iso_date(end_date, "end_date")
    if start > end:
        raise ToolError(
            f"start_date ({start_date}) is after end_date ({end_date}). "
            "Swap them or fix the range."
        )


_CLIMATOLOGY_MONTHS = tuple(f"{m:02d}" for m in range(1, 13))


def _validate_climatology_months(start_date: str, end_date: str) -> None:
    """With temporality='climatology' the API takes months, not dates."""
    for field, value in (("start_date", start_date), ("end_date", end_date)):
        if value not in _CLIMATOLOGY_MONTHS:
            raise ToolError(
                f"With temporality='climatology', {field} must be a two-digit "
                f"month from '01' to '12', got {value!r}. Example: "
                "start_date='01', end_date='12' for the whole year."
            )


def _validate_month(value: int, field: str) -> None:
    if not 1 <= value <= 12:
        raise ToolError(f"{field} must be a month between 1 and 12, got {value}.")


def _cap_raw(records: list, tool: str) -> list:
    if len(records) > RAW_RECORD_LIMIT:
        raise ToolError(
            f"{tool} returned {len(records)} records, above the raw limit of "
            f"{RAW_RECORD_LIMIT}. Narrow the range with the tool filters "
            "(start_date/end_date, and indicator_id where available), or call "
            "again with detail='summary'."
        )
    return records


def register_tools(mcp, get_client: GetClient, ctx: ContextBuilder) -> None:
    # ═══════════════════════════════════════════════════════════════════════════
    # ADMINISTRATIVE REGIONS AND LOCATIONS
    # ═══════════════════════════════════════════════════════════════════════════
    """
    @mcp.tool(name="find_administrative_region_level_1",
            description="Search for administrative regions level 1 (departments, states) by name.")
    @_tool_errors
    async def find_administrative_region_level_1(name: str) -> list[Admin1]:
        client = await get_client()
        return await client.get_admin1_by_name(name)

    @mcp.tool(name="find_administrative_region_level_2",
            description="Search for administrative regions level 2 (municipalities, counties) by name.")
    @_tool_errors
    async def find_administrative_region_level_2(name: str) -> list[Admin2]:
        client = await get_client()
        return await client.get_admin2_by_name(name)

    """
    
    @mcp.tool(name="search_locations_by_name",
            description="Search monitoring locations by name. Always use this first: every climate and indicator tool needs the location_id values this returns.")
    @_tool_errors
    async def search_locations_by_name(name: str) -> list[Location]:
        client = await get_client()
        return await client.get_locations_by_search(q=name)

    # ═══════════════════════════════════════════════════════════════════════════
    # HISTORICAL CLIMATE
    # ═══════════════════════════════════════════════════════════════════════════

    @mcp.tool(name="get_daily_climate",
            description="Historical daily climate data for one location over a date range. Variables vary by station (precipitation, temperatures, solar radiation, streamflow, relative humidity, ET); get_available_climate_daily_date_ranges lists the variables each station serves. Dates are ISO YYYY-MM-DD; check valid ranges first with get_available_climate_daily_date_ranges." + _DETAIL_HINT)
    @_tool_errors
    async def get_daily_climate(
        location_id: int,
        start_date: str,
        end_date: str,
        detail: Detail = "summary",
    ) -> str | ClimateSeriesResponse:
        _validate_date_range(start_date, end_date)
        client = await get_client()
        data = await client.get_historical_daily_by_date_range_all_measures(
            location_ids=[location_id],
            start_date=start_date,
            end_date=end_date,
        )
        if detail == "raw":
            return _group_climate_records(location_id, _cap_raw(data, "get_daily_climate"))
        return ctx.daily_climate_summary(data)

    @mcp.tool(name="get_monthly_climate",
            description="Historical monthly climate data for one location over a date range. Variables vary by station; get_available_climate_monthly_date_ranges lists the variables each station serves. Dates are ISO YYYY-MM-DD; check valid ranges first with get_available_climate_monthly_date_ranges." + _DETAIL_HINT)
    @_tool_errors
    async def get_monthly_climate(
        location_id: int,
        start_date: str,
        end_date: str,
        detail: Detail = "summary",
    ) -> str | ClimateSeriesResponse:
        _validate_date_range(start_date, end_date)
        client = await get_client()
        data = await client.get_historical_monthly_by_date_range_all_measures(
            location_ids=[location_id],
            start_date=start_date,
            end_date=end_date,
        )
        if detail == "raw":
            return _group_climate_records(location_id, _cap_raw(data, "get_monthly_climate"))
        return ctx.monthly_climate_summary(data)

    @mcp.tool(name="get_climatology",
            description="Historical climate normals (long-term monthly averages) for one location over a month range. Months are 1-12." + _DETAIL_HINT)
    @_tool_errors
    async def get_climatology(
        location_id: int,
        start_month: int,
        end_month: int,
        detail: Detail = "summary",
    ) -> str | ClimatologyResponse:
        _validate_month(start_month, "start_month")
        _validate_month(end_month, "end_month")
        client = await get_client()
        data = await client.get_climatology_by_month_range_location_ids_all_measures(
            location_ids=[location_id],
            start_month=start_month,
            end_month=end_month,
        )
        if detail == "raw":
            return _group_climatology_records(location_id, _cap_raw(data, "get_climatology"))
        return ctx.climatology_narrative(data)

    @mcp.tool(name="get_available_climate_daily_date_ranges",
            description="Available date range for daily climate data at one location. Call this before get_daily_climate to pick valid start and end dates.")
    @_tool_errors
    async def get_available_climate_daily_date_ranges(location_id: int) -> list[AvailableDateRange]:
        client = await get_client()
        data = await client.get_historical_daily_minmax_by_location(location_id=location_id)
        return [_to_date_range(r) for r in data]

    @mcp.tool(name="get_available_climate_monthly_date_ranges",
            description="Available date range for monthly climate data at one location. Call this before get_monthly_climate to pick valid start and end dates.")
    @_tool_errors
    async def get_available_climate_monthly_date_ranges(location_id: int) -> list[AvailableDateRange]:
        client = await get_client()
        data = await client.get_historical_monthly_minmax_by_location(location_id=location_id)
        return [_to_date_range(r) for r in data]

    @mcp.tool(name="get_available_climate_climatology_date_ranges",
            description="Available month range for climatology data at one location. Call this before get_climatology.")
    @_tool_errors
    async def get_available_climate_climatology_date_ranges(location_id: int) -> list[MinMaxMonthRecord]:
        client = await get_client()
        return await client.get_climatology_minmax_by_location(location_id=location_id)

    # ═══════════════════════════════════════════════════════════════════════════
    # INDICATORS
    # ═══════════════════════════════════════════════════════════════════════════

    @mcp.tool(name="get_indicator_history",
            description="Historical values of agroclimatic indicators for one location, summarised per indicator. Optional filters: indicator_id (from the aclimate://indicators/{country_id} resource), and start_date/end_date (ISO YYYY-MM-DD, applied to the period start of each record). Check valid ranges first with get_available_indicator_date_ranges." + _DETAIL_HINT)
    @_tool_errors
    async def get_indicator_history(
        location_id: int,
        indicator_id: int | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        detail: Detail = "summary",
    ) -> str | IndicatorHistoryResponse:
        if start_date is not None and end_date is not None:
            _validate_date_range(start_date, end_date)
        elif start_date is not None:
            _iso_date(start_date, "start_date")
        elif end_date is not None:
            _iso_date(end_date, "end_date")
        client = await get_client()
        data = await client.get_indicator_by_location_id(location_id=location_id)
        points = [_to_indicator_point(r) for r in data]
        # Filter BEFORE the raw cap, so narrow queries over large archives stay
        # retrievable (bug S2: stations with >limit records had no raw access).
        if indicator_id is not None:
            points = [p for p in points if p.indicator_id == indicator_id]
        if start_date is not None:
            points = [p for p in points if p.start_date is not None and p.start_date >= start_date]
        if end_date is not None:
            points = [p for p in points if p.start_date is not None and p.start_date <= end_date]
        if detail == "raw":
            return _group_indicator_points(location_id, _cap_raw(points, "get_indicator_history"))
        if not points:
            return (
                f"No indicator data for location {location_id} with these filters. "
                "Check get_available_indicator_date_ranges for the valid window, "
                "or drop the indicator_id/date filters."
            )
        # One narrative PER indicator (bug S1: pooling every indicator into one
        # statistic produced meaningless numbers labelled with the first
        # indicator name). The SDK narrative gets the flattened points: it
        # slices start_date[:10], which crashes on the SDK model datetime but
        # works on our plain strings.
        groups: dict[int, list[_IndicatorPoint]] = {}
        for point in points:
            groups.setdefault(point.indicator_id, []).append(point)
        return "\n\n".join(ctx.indicator_narrative(group) for group in groups.values())

    @mcp.tool(name="get_available_indicator_date_ranges",
            description="Available date range for indicator data at one location. Call this before get_indicator_history.")
    @_tool_errors
    async def get_available_indicator_date_ranges(location_id: int) -> list[AvailableDateRange]:
        client = await get_client()
        data = await client.get_indicator_minmax_by_location(location_id=location_id)
        return [_to_date_range(r) for r in data]

    @mcp.tool(name="get_features_indicator",
            description="Features or recommendations attached to one indicator in one country. Get indicator_id from the aclimate://indicators/{country_id} resource and country_id from aclimate://countries. feature_type is 'recommendation' or 'feature'.")
    @_tool_errors
    async def get_features_indicator(
        indicator_id: int,
        country_id: int,
        feature_type: str = "recommendation",
    ) -> str | list[IndicatorFeature]:
        client = await get_client()
        data = await client.get_indicator_features_by_indicator_and_country(
            indicator_id=indicator_id,
            country_id=country_id,
            type=feature_type,
        )
        if not data:
            # An empty body is indistinguishable from a failed call for the
            # agent (bug S10) — say explicitly that nothing is registered.
            return (
                f"No {feature_type!r} entries are registered for indicator "
                f"{indicator_id} in country {country_id}. This is an empty "
                "catalogue, not an error."
            )
        return data

    # ═══════════════════════════════════════════════════════════════════════════
    # SPATIAL DATA
    # ═══════════════════════════════════════════════════════════════════════════

    @mcp.tool(name="list_raster_layers",
            description="List the GeoServer raster layers available for one country: for each climate measure, the workspace, store and temporality that get_point_data_from_coordinates requires. Get country_id from the aclimate://countries resource.")
    @_tool_errors
    async def list_raster_layers(country_id: int) -> str | list[RasterLayer]:
        client = await get_client()
        config = await client.get_climate_measures_configuration_by_country(country_id)
        # Measure names enrich the layers; degrade gracefully if unavailable.
        measures = {}
        try:
            measures = {m.id: m for m in await client.get_climate_measures_by_country(country_id)}
        except Exception:  # noqa: BLE001 - names are optional enrichment
            pass
        layers: list[RasterLayer] = []
        for entry in config or []:
            measure = measures.get(entry.measure_id)
            for conf in entry.spatial_climate_conf or []:
                if conf.workspace and conf.store:
                    layers.append(
                        RasterLayer(
                            measure_id=entry.measure_id,
                            measure=measure.short_name if measure else None,
                            name=measure.name if measure else None,
                            unit=measure.unit if measure else None,
                            workspace=conf.workspace,
                            store=conf.store,
                            temporality=conf.temporality,
                        )
                    )
        if not layers:
            return (
                f"No raster layers are configured for country {country_id}. "
                "Spatial point queries are not available there; use the "
                "station tools instead."
            )
        return layers

    @mcp.tool(name="list_admin_area_layers",
            description="List the GeoServer layers of administrative areas (countries and their subdivisions). Each entry has the layer name to pass to find_admin_area, plus prefix (country) and level (0=country, 1=department/state, 2=municipality) when the layer follows the {prefix}_adm{level} naming convention.")
    @_tool_errors
    async def list_admin_area_layers() -> list[AdminAreaLayer]:
        client = await get_client()
        return await client.get_geoserver_admin_layers()

    @mcp.tool(name="find_admin_area",
            description="Search administrative areas (departments, municipalities...) by name in one GeoServer layer. The search is partial and case-insensitive over every text attribute of the layer. Get the layer name from list_admin_area_layers. detail='summary' (default) returns each match's attributes, bounding box and vertex count without coordinates; detail='raw' returns the full GeoJSON FeatureCollection (EPSG:4326), which can be very large.")
    @_tool_errors
    async def find_admin_area(
        layer: str,
        description: str,
        detail: Detail = "summary",
    ) -> str | AdminAreaSearchResult | dict[str, Any]:
        client = await get_client()
        try:
            geojson = await client.get_geoserver_admin_area_polygon(
                layer=layer, description=description
            )
        except AClimateAPIError as exc:
            if exc.status_code == 404:
                # The API answers 404 both for an unknown layer and for a
                # search with no matches; the generic 404 message talks about
                # location_id and would mislead here.
                return (
                    f"No administrative area in layer {layer!r} matches "
                    f"{description!r}. Check the layer name with "
                    "list_admin_area_layers, or try a shorter search text "
                    "(the match is partial and case-insensitive)."
                )
            raise
        features = (geojson or {}).get("features") or []
        if not features:
            return (
                f"No administrative area in layer {layer!r} matches "
                f"{description!r}. Try a shorter search text (the match is "
                "partial and case-insensitive)."
            )
        if detail == "raw":
            return geojson
        return AdminAreaSearchResult(
            layer=layer,
            description=description,
            total_matches=len(features),
            matches=[_summarize_feature(f) for f in features],
        )

    @mcp.tool(name="get_polygon_climate_stats",
            description="Zonal climate statistics for an administrative area: finds the area's polygon (same search as find_admin_area), clips the raster time series to it server-side, and returns per-date statistics (mean, min, max, std, valid pixels) over the area. The polygon never travels through the conversation. Get the layer from list_admin_area_layers and workspace/store from list_raster_layers. start_date/end_date are ISO YYYY-MM-DD dates, EXCEPT with temporality='climatology', where they are two-digit months '01'..'12'. Omitting end_date means a single date. If several areas match the description, the statistics cover all of them together - refine the search text for a single area.")
    @_tool_errors
    async def get_polygon_climate_stats(
        layer: str,
        description: str,
        workspace: str,
        store: str,
        start_date: str,
        end_date: str | None = None,
        temporality: Literal["daily", "monthly", "annual", "climatology"] = "daily",
    ) -> str | PolygonAreaStats:
        if temporality == "climatology":
            _validate_climatology_months(start_date, end_date if end_date is not None else start_date)
        elif end_date is None:
            _iso_date(start_date, "start_date")
        else:
            _validate_date_range(start_date, end_date)
        client = await get_client()
        try:
            geojson = await client.get_geoserver_admin_area_polygon(
                layer=layer, description=description
            )
        except AClimateAPIError as exc:
            if exc.status_code == 404:
                return (
                    f"No administrative area in layer {layer!r} matches "
                    f"{description!r}. Check the layer name with "
                    "list_admin_area_layers, or try a shorter search text "
                    "(the match is partial and case-insensitive)."
                )
            raise
        features = (geojson or {}).get("features") or []
        if not features:
            return (
                f"No administrative area in layer {layer!r} matches "
                f"{description!r}. Try a shorter search text (the match is "
                "partial and case-insensitive)."
            )
        request = PolygonDataRequest(
            polygon=geojson,
            start_date=start_date,
            end_date=end_date,
            workspace=workspace,
            store=store,
            temporality=temporality,
        )
        zip_bytes = await client.post_geoserver_polygon_data(request)
        stats = _cap_raw(_zonal_stats_from_zip(zip_bytes), "get_polygon_climate_stats")
        if not stats:
            return (
                "The clipped rasters contain no valid pixels for these "
                "parameters. The area may fall outside the raster coverage, or "
                "there is no data for these dates; check the layer/store with "
                "list_raster_layers."
            )
        return PolygonAreaStats(
            layer=layer,
            description=description,
            matched_areas=_extract_area_names(features),
            workspace=workspace,
            store=store,
            temporality=temporality,
            total_dates=len(stats),
            stats=stats,
        )

    @mcp.tool(name="get_polygon_climate_map",
            description="Rendered climate maps for an administrative area: finds the area's polygon (same search as find_admin_area), clips the raster time series to it server-side, and returns one map image per date (PNG, shared color scale across dates, nodata transparent) plus a text summary. The polygon never travels through the conversation. Get the layer from list_admin_area_layers and workspace/store from list_raster_layers. start_date/end_date are ISO YYYY-MM-DD dates, EXCEPT with temporality='climatology', where they are two-digit months '01'..'12' (the full year '01'-'12' yields 12 monthly maps). At most "
            + str(MAX_MAPS_PER_CALL)
            + " maps per call - narrow the range, or use get_polygon_climate_stats for long series.")
    @_tool_errors
    async def get_polygon_climate_map(
        layer: str,
        description: str,
        workspace: str,
        store: str,
        start_date: str,
        end_date: str | None = None,
        temporality: Literal["daily", "monthly", "annual", "climatology"] = "daily",
    ):
        if temporality == "climatology":
            _validate_climatology_months(start_date, end_date if end_date is not None else start_date)
        elif end_date is None:
            _iso_date(start_date, "start_date")
        else:
            _validate_date_range(start_date, end_date)
        client = await get_client()
        try:
            geojson = await client.get_geoserver_admin_area_polygon(
                layer=layer, description=description
            )
        except AClimateAPIError as exc:
            if exc.status_code == 404:
                return (
                    f"No administrative area in layer {layer!r} matches "
                    f"{description!r}. Check the layer name with "
                    "list_admin_area_layers, or try a shorter search text "
                    "(the match is partial and case-insensitive)."
                )
            raise
        features = (geojson or {}).get("features") or []
        if not features:
            return (
                f"No administrative area in layer {layer!r} matches "
                f"{description!r}. Try a shorter search text (the match is "
                "partial and case-insensitive)."
            )
        request = PolygonDataRequest(
            polygon=geojson,
            start_date=start_date,
            end_date=end_date,
            workspace=workspace,
            store=store,
            temporality=temporality,
        )
        zip_bytes = await client.post_geoserver_polygon_data(request)
        rasters = _rasters_from_zip(zip_bytes)
        if not rasters:
            return (
                "The clipped rasters contain no valid pixels for these "
                "parameters. The area may fall outside the raster coverage, or "
                "there is no data for these dates; check the layer/store with "
                "list_raster_layers."
            )
        if len(rasters) > MAX_MAPS_PER_CALL:
            raise ToolError(
                f"The range produces {len(rasters)} maps, above the limit of "
                f"{MAX_MAPS_PER_CALL} per call. Narrow start_date/end_date, or "
                "use get_polygon_climate_stats for long series."
            )
        # Official GeoServer style for this layer: same colors and breaks the
        # AClimate viewers use. Falls back to the heuristic palette with a
        # data-driven scale when the layer has no usable style.
        styled = None
        try:
            styled = _style_colormap(
                await client.get_geoserver_layer_styles(workspace=workspace, store=store)
            )
        except Exception:  # noqa: BLE001 - styling must never break the maps
            styled = None
        if styled is not None:
            cmap, norm, vmin, vmax, style_name = styled
            scale_note = (
                f"Official GeoServer style '{style_name}': scale "
                f"{round(vmin, 2)} to {round(vmax, 2)}, shared by all maps."
            )
        else:
            from matplotlib import colormaps
            from matplotlib.colors import Normalize

            vmin = min(float(band.min()) for _, band, _ in rasters)
            vmax = max(float(band.max()) for _, band, _ in rasters)
            cmap = colormaps[_palette_for(store, workspace)].copy()
            cmap.set_bad(alpha=0)
            norm = Normalize(vmin=vmin, vmax=vmax)
            scale_note = (
                "No usable GeoServer style for this layer; heuristic palette "
                f"with data-driven scale {round(vmin, 2)} to {round(vmax, 2)}, "
                "shared by all maps."
            )
        area_names = _extract_area_names(features)
        area_label = ", ".join(area_names) if area_names else description
        images = [
            Image(
                data=_render_map_png(
                    band, extent, f"{area_label} - {date}", cmap, norm
                ),
                format="png",
            )
            for date, band, extent in rasters
        ]
        dates = [date for date, _, _ in rasters]
        summary = (
            f"{len(images)} climate map(s) for {area_label} "
            f"(layer {layer}, store {store}, {temporality}): dates "
            f"{dates[0]} to {dates[-1]}. {scale_note} Pixels outside the "
            "area are transparent."
        )
        return [summary, *images]

    @mcp.tool(name="get_point_data_from_coordinates",
            description="Raster time series for a geographic point (latitude/longitude). Call list_raster_layers first to obtain valid workspace and store values. start_date/end_date are ISO YYYY-MM-DD dates, EXCEPT with temporality='climatology', where they are two-digit months from '01' to '12' (e.g. '01' to '12' for the whole year).")
    @_tool_errors
    async def get_point_data_from_coordinates(
        lat: float,
        lon: float,
        workspace: str,
        store: str,
        start_date: str,
        end_date: str,
        temporality: Literal["daily", "monthly", "annual", "climatology"] = "daily",
    ) -> PointDataResponse:
        # The date semantics follow the temporality (same as the API and the
        # SDK model): calendar dates for daily/monthly/annual, months in MM
        # format for climatology (normals have no years).
        if temporality == "climatology":
            _validate_climatology_months(start_date, end_date)
        else:
            _validate_date_range(start_date, end_date)
        client = await get_client()
        # The API expects a POST body with coordinates as [longitude, latitude] pairs.
        request = PointDataRequest(
            coordinates=[[lon, lat]],
            workspace=workspace,
            store=store,
            start_date=start_date,
            end_date=end_date,
            temporality=temporality,
        )
        return await client.post_geoserver_point_data(request)
