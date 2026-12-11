"""
Integration tests for the tool layer.

Unlike test_server.py, these use a REAL FastMCP instance and go through
mcp.call_tool(), so they exercise argument validation, the SDK call
signatures, the summary/raw detail switch and the error translation. This is
the layer that catches "that SDK method does not take this keyword" — the
class of bug unit tests with a mocked FastMCP cannot see.
"""

import asyncio
import datetime

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from aclimatesdkpy.aclimate_api_error import AClimateAPIError
from aclimatesdkpy.aclimate_auth_error import AClimateAuthError
from aclimatesdkpy.aclimate_models import ClimateHistoricalDateRecord
from aclimatesdkpy.context_builder import ContextBuilder

from aclimate_mcp.tools import RAW_RECORD_LIMIT, register_tools


def make_daily_records(count, location_id=4, measure=("prec", "Precipitation", "mm")):
    short, name, unit = measure
    return [
        ClimateHistoricalDateRecord(
            id=i,
            location_id=location_id,
            location_name="Palmira",
            measure_id=1,
            measure_name=name,
            measure_short_name=short,
            measure_unit=unit,
            date=datetime.date(2024, 1, 1) + datetime.timedelta(days=i % 365),
            value=float(i % 40),
        )
        for i in range(count)
    ]


class FakeClient:
    """Records the arguments each SDK method was called with."""

    def __init__(self):
        self.calls = []
        self.daily_response = make_daily_records(10)
        self.indicator_response = None
        self.locations_response = []
        self.raw_get_response = [
            {
                "id": 11, "country_id": 6, "measure_id": 1,
                "spatial_forecast": False, "spatial_climate": True,
                "location_forecast": False, "location_climate": True,
                "spatial_climate_conf": [
                    {"temporality": "daily", "workspace": "climate", "store": "chirps_daily"},
                    {"temporality": "monthly", "workspace": "climate", "store": "chirps_monthly"},
                ],
            }
        ]
        self.polygon_response = None
        self.polygon_zip = b""
        self.layer_styles = None
        self.raise_on_call = None

    def _record(self, entry):
        if self.raise_on_call is not None:
            raise self.raise_on_call
        self.calls.append(entry)

    async def get_locations_by_search(self, q):
        self._record(("search", q))
        return self.locations_response

    async def get_historical_daily_by_date_range_all_measures(self, location_ids, start_date, end_date):
        self._record(("daily", location_ids, start_date, end_date))
        return self.daily_response

    async def get_climatology_by_month_range_location_ids_all_measures(self, location_ids, start_month, end_month):
        self._record(("climatology", location_ids, start_month, end_month))
        return []

    async def get_historical_daily_minmax_by_location(self, location_id):
        self._record(("minmax_daily", location_id))
        from aclimatesdkpy.aclimate_models import MinMaxDateRecord

        return [
            MinMaxDateRecord(
                id=1, name="prec", location_id=location_id, location_name="Palmira",
                min_value=0.0, min_date=datetime.datetime(2010, 1, 1),
                max_value=40.0, max_date=datetime.datetime(2024, 12, 31),
            )
        ]

    @staticmethod
    def make_indicator_records(location_id, spec):
        """spec: list of (indicator_id, name, unit, [(start, end, value), ...])"""
        from aclimatesdkpy.aclimate_models import ClimateHistoricalIndicatorRecord

        records, next_id = [], 1
        for indicator_id, name, unit, points in spec:
            for start, end, value in points:
                records.append(
                    ClimateHistoricalIndicatorRecord(
                        id=next_id, indicator_id=indicator_id, indicator_name=name,
                        indicator_unit=unit, location_id=location_id,
                        location_name="Palmira", value=value, period="monthly",
                        start_date=start, end_date=end,
                    )
                )
                next_id += 1
        return records

    async def get_indicator_by_location_id(self, location_id):
        self._record(("indicator_history", location_id))
        if self.indicator_response is not None:
            return self.indicator_response
        return self.make_indicator_records(location_id, [
            (9, "NDD", "days", [
                (datetime.datetime(2024, 1, 1), datetime.datetime(2024, 1, 31), 3.5),
                (datetime.datetime(2024, 2, 1), datetime.datetime(2024, 2, 28), 5.0),
            ]),
            (24, "Inicio de la canicula", "julian day", [
                (datetime.datetime(2024, 1, 1), datetime.datetime(2024, 12, 31), 190.0),
            ]),
        ])

    async def get_countries(self):
        self._record(("countries",))
        from aclimatesdkpy.aclimate_models import (
            Country,
            CountryClimateConf,
            CountryIndicatorConf,
        )

        def conf(short, name, unit):
            return CountryClimateConf(
                name=name, short_name=short, unit=unit,
                spatial_forecast=False, spatial_climate=True,
                location_forecast=False, location_climate=True,
            )

        return [
            Country(id=2, name="HONDURAS", iso2="HN"),
            Country(
                id=6, name="GUATEMALA", iso2="GT",
                conf_climate=[conf("prec", "Precipitation", "mm"), conf("tmax", "Max temperature", "C")],
                conf_indicator=[
                    CountryIndicatorConf(
                        type="climate", name="Dias frios", short_name="TX10p",
                        unit="% dias/anio", temporality="annual",
                        spatial_forecast=False, spatial_climate=False,
                        location_forecast=False, location_climate=True,
                    )
                ],
            ),
        ]

    async def get_climate_measures_by_country(self, country_id):
        self._record(("climate_measures", country_id))
        from aclimatesdkpy.aclimate_models import ClimateMeasure

        return [ClimateMeasure(id=1, name="Precipitation", short_name="prec", unit="mm", enable=True)]

    async def get_climate_measures_configuration_by_country(self, country_id):
        self._record(("measures_configuration", country_id))
        from aclimatesdkpy.aclimate_models import CountryClimateMeasure

        return [CountryClimateMeasure.model_validate(e) for e in self.raw_get_response]

    async def get_indicator_features_by_indicator_and_country(self, indicator_id, country_id, type):
        self._record(("features", indicator_id, country_id, type))
        return []

    async def get_geoserver_admin_layers(self):
        self._record(("admin_layers",))
        from aclimatesdkpy.aclimate_models import AdminAreaLayer

        return [
            AdminAreaLayer(layer="colombia_adm1", prefix="colombia", level=1),
            AdminAreaLayer(layer="el_salvador_adm2", prefix="el_salvador", level=2),
            AdminAreaLayer(layer="custom_boundaries", prefix=None, level=None),
        ]

    async def get_geoserver_admin_area_polygon(self, layer, description):
        self._record(("admin_polygon", layer, description))
        if self.polygon_response is not None:
            return self.polygon_response
        from aclimatesdkpy.aclimate_api_error import AClimateAPIError

        raise AClimateAPIError(404, "no polygon matches")

    async def get_geoserver_layer_styles(self, workspace, store):
        self._record(("layer_styles", workspace, store))
        from aclimatesdkpy.aclimate_models import LayerStylesResponse

        if self.layer_styles is not None:
            return LayerStylesResponse.model_validate(self.layer_styles)
        return LayerStylesResponse(workspace=workspace, store=store, styles=[])

    async def post_geoserver_polygon_data(self, request):
        self._record(("polygon_data", request.model_dump(mode="json")))
        return self.polygon_zip

    async def post_geoserver_point_data(self, request):
        self._record(("point_data", request.model_dump(mode="json")))
        from aclimatesdkpy.aclimate_models import PointDataResponse

        return PointDataResponse(total_results=0, data=[])


@pytest.fixture
def harness():
    client = FakeClient()

    async def get_client():
        return client

    mcp = FastMCP("test-aclimate")
    register_tools(mcp=mcp, get_client=get_client, ctx=ContextBuilder("es"))
    return mcp, client


def call(mcp, name, args):
    return asyncio.run(mcp.call_tool(name, args))


def content_of(result):
    """Content blocks, whatever shape this mcp version returns them in."""
    if isinstance(result, tuple):
        return result[0]
    if isinstance(result, list):
        return result
    return result.content


def text_of(result):
    return content_of(result)[0].text


def structured_of(result):
    payload = result[1] if isinstance(result, tuple) else result.structuredContent
    return payload["result"] if "result" in payload else payload


# ── registration and naming ───────────────────────────────────────────────────

def test_expected_tools_register(harness):
    mcp, _ = harness
    names = {tool.name for tool in asyncio.run(mcp.list_tools())}
    assert "get_daily_climate" in names
    assert "search_locations_by_name" in names
    assert "get_available_climate_daily_date_ranges" in names, (
        "the misspelled 'daliy' tool name must stay fixed"
    )
    assert "get_available_climate_daliy_date_ranges" not in names


# ── SDK call signatures ───────────────────────────────────────────────────────

def test_search_locations_passes_q_not_name(harness):
    """The SDK signature is get_locations_by_search(q=...), not name=..."""
    mcp, client = harness
    call(mcp, "search_locations_by_name", {"name": "Palmira"})
    assert client.calls[-1] == ("search", "Palmira")


def test_point_data_posts_a_request_body_with_lon_lat_order(harness):
    """The API takes a POST body; coordinates are [longitude, latitude]."""
    mcp, client = harness
    call(
        mcp,
        "get_point_data_from_coordinates",
        {
            "lat": 3.54,
            "lon": -76.30,
            "workspace": "climate",
            "store": "chirps",
            "start_date": "2024-01-01",
            "end_date": "2024-06-30",
        },
    )
    kind, body = client.calls[-1]
    assert kind == "point_data"
    assert body["coordinates"] == [[-76.30, 3.54]]
    assert body["temporality"] == "daily", "the tool default follows the SDK default"


def test_point_data_climatology_takes_months_not_dates(harness):
    """With temporality='climatology' the API expects months in MM format
    ('01'..'12'), not calendar dates (verified against the live API,
    2026-12-02). The whole year is start='01', end='12'."""
    mcp, client = harness
    result = call(
        mcp,
        "get_point_data_from_coordinates",
        {
            "lat": 15.0,
            "lon": -90.0,
            "workspace": "climate_historical_climatology",
            "store": "climate_historical_climatology:climate_historical_climatology_gt_prec",
            "start_date": "01",
            "end_date": "12",
            "temporality": "climatology",
        },
    )
    kind, body = client.calls[-1]
    assert kind == "point_data"
    assert body["temporality"] == "climatology"
    assert body["start_date"] == "01" and body["end_date"] == "12"
    assert structured_of(result)["total_results"] == 0


def test_point_data_climatology_rejects_iso_dates(harness):
    """An ISO date with climatology is the mistake an agent will make; the
    error must teach the month format before spending the API call."""
    mcp, client = harness
    with pytest.raises(ToolError, match="two-digit month"):
        call(
            mcp,
            "get_point_data_from_coordinates",
            {
                "lat": 15.0, "lon": -90.0, "workspace": "w", "store": "s",
                "start_date": "2000-01-01", "end_date": "2000-12-31",
                "temporality": "climatology",
            },
        )
    assert client.calls == []


@pytest.mark.parametrize("bad", ["0", "1", "13", "00", "enero"])
def test_point_data_climatology_rejects_invalid_months(harness, bad):
    mcp, client = harness
    with pytest.raises(ToolError, match="'01' to '12'"):
        call(
            mcp,
            "get_point_data_from_coordinates",
            {
                "lat": 15.0, "lon": -90.0, "workspace": "w", "store": "s",
                "start_date": bad, "end_date": "12",
                "temporality": "climatology",
            },
        )
    assert client.calls == []


def test_point_data_daily_still_requires_iso_dates(harness):
    """The month shorthand is only for climatology."""
    mcp, client = harness
    with pytest.raises(ToolError, match="YYYY-MM-DD"):
        call(
            mcp,
            "get_point_data_from_coordinates",
            {
                "lat": 15.0, "lon": -90.0, "workspace": "w", "store": "s",
                "start_date": "01", "end_date": "12",
                "temporality": "daily",
            },
        )
    assert client.calls == []


def test_point_data_rejects_unknown_temporality(harness):
    """The tool's own Literal still guards the input."""
    mcp, client = harness
    with pytest.raises(Exception):
        call(
            mcp,
            "get_point_data_from_coordinates",
            {
                "lat": 3.54, "lon": -76.30, "workspace": "climate", "store": "chirps",
                "start_date": "2024-01-01", "end_date": "2024-12-31",
                "temporality": "decadal",
            },
        )
    assert client.calls == []


def test_location_id_schema_is_strict(harness):
    """A list where a single int is expected must be rejected, not coerced."""
    mcp, _ = harness
    with pytest.raises(Exception):
        call(
            mcp,
            "get_daily_climate",
            {"location_id": [4], "start_date": "2024-01-01", "end_date": "2024-03-31"},
        )


# ── detail: summary vs raw ────────────────────────────────────────────────────

def test_summary_is_the_default_and_returns_a_narrative(harness):
    mcp, client = harness
    result = call(
        mcp,
        "get_daily_climate",
        {"location_id": 4, "start_date": "2024-01-01", "end_date": "2024-03-31"},
    )
    text = text_of(result)
    assert "Palmira" in text
    assert len(text) < 2000, "the summary must be compact, not the raw records"
    assert client.calls[-1] == ("daily", [4], "2024-01-01", "2024-03-31")


def test_raw_returns_grouped_series_when_under_the_cap(harness):
    """raw is grouped measure → [date, value] pairs with the location hoisted,
    not the SDK's flat records where every row repeats the metadata."""
    mcp, client = harness
    client.daily_response = make_daily_records(10)
    result = call(
        mcp,
        "get_daily_climate",
        {"location_id": 4, "start_date": "2024-01-01", "end_date": "2024-03-31", "detail": "raw"},
    )
    payload = structured_of(result)
    assert payload["location_id"] == 4
    assert payload["location_name"] == "Palmira"
    assert payload["total_points"] == 10
    measure = payload["measures"][0]
    assert measure["measure"] == "prec"
    assert measure["unit"] == "mm"
    assert measure["series"][0] == ["2024-01-01", 0.0]
    dates = [point[0] for point in measure["series"]]
    assert dates == sorted(dates)
    assert "id" not in measure, "database row ids must not travel to the agent"


def test_raw_groups_multiple_measures(harness):
    mcp, client = harness
    client.daily_response = make_daily_records(6) + make_daily_records(
        3, measure=("tmax", "Maximum temperature", "C")
    )
    result = call(
        mcp,
        "get_daily_climate",
        {"location_id": 4, "start_date": "2024-01-01", "end_date": "2024-03-31", "detail": "raw"},
    )
    payload = structured_of(result)
    assert payload["total_points"] == 9
    assert {m["measure"] for m in payload["measures"]} == {"prec", "tmax"}


def test_raw_with_no_data_returns_an_empty_grouping(harness):
    mcp, client = harness
    client.daily_response = []
    result = call(
        mcp,
        "get_daily_climate",
        {"location_id": 4, "start_date": "2024-01-01", "end_date": "2024-03-31", "detail": "raw"},
    )
    payload = structured_of(result)
    assert payload["location_id"] == 4
    assert payload["total_points"] == 0
    assert payload["measures"] == []


def test_raw_above_the_cap_is_rejected_with_guidance(harness):
    mcp, client = harness
    client.daily_response = make_daily_records(RAW_RECORD_LIMIT + 1)
    with pytest.raises(ToolError, match="summary"):
        asyncio.run(
            mcp.call_tool(
                "get_daily_climate",
                {"location_id": 4, "start_date": "2024-01-01", "end_date": "2024-12-31", "detail": "raw"},
            )
        )


# ── input validation ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("bad", ["01/03/2024", "2024-13-01", "ayer", "20240101"])
def test_invalid_dates_are_rejected_before_the_api_call(harness, bad):
    mcp, client = harness
    with pytest.raises(ToolError, match="YYYY-MM-DD"):
        asyncio.run(
            mcp.call_tool(
                "get_daily_climate",
                {"location_id": 4, "start_date": bad, "end_date": "2024-03-31"},
            )
        )
    assert client.calls == [], "the API must not be called with invalid dates"


def test_inverted_date_range_is_rejected(harness):
    mcp, client = harness
    with pytest.raises(ToolError, match="after"):
        asyncio.run(
            mcp.call_tool(
                "get_daily_climate",
                {"location_id": 4, "start_date": "2024-06-01", "end_date": "2024-01-01"},
            )
        )
    assert client.calls == []


@pytest.mark.parametrize("month", [0, 13])
def test_out_of_range_months_are_rejected(harness, month):
    mcp, client = harness
    with pytest.raises(ToolError, match="between 1 and 12"):
        asyncio.run(
            mcp.call_tool(
                "get_climatology",
                {"location_id": 4, "start_month": month, "end_month": 6},
            )
        )
    assert client.calls == []


# ── error translation ─────────────────────────────────────────────────────────

def test_404_becomes_an_actionable_message(harness):
    mcp, client = harness
    client.raise_on_call = AClimateAPIError(404, "not found")
    with pytest.raises(ToolError, match="get_available"):
        asyncio.run(mcp.call_tool("get_daily_climate", {
            "location_id": 999, "start_date": "2024-01-01", "end_date": "2024-03-31"}))


def test_server_errors_are_marked_transient(harness):
    mcp, client = harness
    client.raise_on_call = AClimateAPIError(503, "unavailable")
    with pytest.raises(ToolError, match="transient"):
        asyncio.run(mcp.call_tool("search_locations_by_name", {"name": "Palmira"}))


def test_auth_errors_never_leak_credential_details(harness):
    mcp, client = harness
    client.raise_on_call = AClimateAuthError(
        "Auth request failed (401): client_secret=super-secret-value"
    )
    with pytest.raises(ToolError) as excinfo:
        asyncio.run(mcp.call_tool("search_locations_by_name", {"name": "Palmira"}))
    assert "super-secret-value" not in str(excinfo.value)
    assert "server-side" in str(excinfo.value)


# ── output schema safety ──────────────────────────────────────────────────────
# The SDK types several date fields as datetime; pydantic serializes naive
# datetimes without a timezone, which strict RFC3339 client validators reject
# against a "date-time" format — every call fails with -32602. The MCP layer
# must therefore never advertise "date-time" in any output schema.

def test_no_tool_advertises_date_time_in_its_output_schema(harness):
    import json

    mcp, _ = harness
    offenders = [
        tool.name
        for tool in asyncio.run(mcp.list_tools())
        if "date-time" in json.dumps(tool.outputSchema or {})
    ]
    assert offenders == []


def test_date_range_tools_return_plain_iso_dates(harness):
    mcp, _ = harness
    result = call(mcp, "get_available_climate_daily_date_ranges", {"location_id": 4})
    row = structured_of(result)[0]
    assert row["min_date"] == "2010-01-01"
    assert row["max_date"] == "2024-12-31"
    # Bug S4: the API's min/max values are not series extremes; the renamed
    # fields must carry no such claim.
    assert "min_value" not in row and "max_value" not in row
    assert row["value_at_min_date"] == 0.0
    assert row["value_at_max_date"] == 40.0


def test_indicator_raw_is_grouped_with_plain_iso_dates(harness):
    mcp, _ = harness
    result = call(mcp, "get_indicator_history", {"location_id": 4, "detail": "raw"})
    payload = structured_of(result)
    assert payload["location_id"] == 4
    assert payload["total_points"] == 3
    by_id = {i["indicator_id"]: i for i in payload["indicators"]}
    assert set(by_id) == {9, 24}
    assert by_id[9]["name"] == "NDD"
    assert by_id[9]["unit"] == "days"
    assert by_id[9]["series"][0] == ["2024-01-01", "2024-01-31", 3.5]


def test_indicator_summary_survives_datetime_records(harness):
    """The SDK narrative slices start_date[:10]; with the raw SDK datetimes it
    crashes ('datetime' object is not subscriptable). The MCP conversion to
    plain strings must keep the summary working."""
    mcp, _ = harness
    result = call(mcp, "get_indicator_history", {"location_id": 4})
    assert "NDD" in text_of(result)


# ── bug-report fixes (S1, S2, S3, S5, S10) ────────────────────────────────────

def test_indicator_summary_is_per_indicator_not_pooled(harness):
    """Bug S1: one narrative per indicator, each with its own name, unit and
    record count, instead of pooling every indicator into one statistic."""
    mcp, _ = harness
    text = text_of(call(mcp, "get_indicator_history", {"location_id": 4}))
    assert "NDD" in text and "Inicio de la canicula" in text
    # two narratives, each counting only its own records
    assert text.count("Registros: ") == 2
    assert "Registros: 2 (monthly)" in text
    assert "Registros: 1 (monthly)" in text
    assert "Registros: 3" not in text, "records must not be pooled across indicators"


def test_indicator_filters_by_indicator_id(harness):
    mcp, _ = harness
    result = call(mcp, "get_indicator_history", {"location_id": 4, "indicator_id": 24, "detail": "raw"})
    payload = structured_of(result)
    assert payload["total_points"] == 1
    assert [i["indicator_id"] for i in payload["indicators"]] == [24]
    text = text_of(call(mcp, "get_indicator_history", {"location_id": 4, "indicator_id": 24}))
    assert "Inicio de la canicula" in text and "NDD" not in text


def test_indicator_filters_by_dates(harness):
    mcp, _ = harness
    result = call(
        mcp, "get_indicator_history",
        {"location_id": 4, "start_date": "2024-02-01", "end_date": "2024-02-28", "detail": "raw"},
    )
    payload = structured_of(result)
    assert payload["total_points"] == 1
    assert payload["indicators"][0]["series"] == [["2024-02-01", "2024-02-28", 5.0]]


def test_indicator_invalid_filter_date_is_rejected(harness):
    mcp, client = harness
    with pytest.raises(ToolError, match="YYYY-MM-DD"):
        asyncio.run(mcp.call_tool("get_indicator_history", {"location_id": 4, "start_date": "febrero"}))
    assert client.calls == []


def test_indicator_raw_cap_applies_after_filtering(harness):
    """Bug S2: a station with more records than the raw limit must still be
    readable through the filters."""
    import datetime as dt

    mcp, client = harness
    big = [(dt.datetime(2000, 1, 1) + dt.timedelta(days=i), dt.datetime(2000, 1, 2) + dt.timedelta(days=i), float(i)) for i in range(RAW_RECORD_LIMIT + 1)]
    client.indicator_response = client.make_indicator_records(172, [
        (19, "Epoca lluviosa", "julian day", big),
        (24, "Inicio de la canicula", "julian day", [(dt.datetime(2024, 1, 1), dt.datetime(2024, 12, 31), 190.0)]),
    ])
    with pytest.raises(ToolError, match="indicator_id"):
        asyncio.run(mcp.call_tool("get_indicator_history", {"location_id": 172, "detail": "raw"}))
    result = call(mcp, "get_indicator_history", {"location_id": 172, "indicator_id": 24, "detail": "raw"})
    assert structured_of(result)["total_points"] == 1


def test_indicator_empty_after_filters_returns_guidance(harness):
    mcp, _ = harness
    text = text_of(call(mcp, "get_indicator_history", {"location_id": 4, "indicator_id": 999}))
    assert "No indicator data" in text and "filters" in text


def test_features_empty_result_is_explicit(harness):
    """Bug S10: an empty catalogue must say so instead of returning an empty body."""
    mcp, _ = harness
    text = text_of(call(mcp, "get_features_indicator", {"indicator_id": 7, "country_id": 5}))
    assert "No" in text and "not an error" in text


def test_list_raster_layers_exposes_workspace_and_store(harness):
    """Bug S5: get_point_data_from_coordinates was unusable because nothing
    listed valid workspace/store values."""
    mcp, client = harness
    result = call(mcp, "list_raster_layers", {"country_id": 6})
    layers = structured_of(result)
    assert {(l["workspace"], l["store"], l["temporality"]) for l in layers} == {
        ("climate", "chirps_daily", "daily"),
        ("climate", "chirps_monthly", "monthly"),
    }
    assert layers[0]["measure"] == "prec"
    assert ("measures_configuration", 6) in client.calls


def test_list_raster_layers_empty_is_explicit(harness):
    mcp, client = harness
    client.raw_get_response = []
    text = text_of(call(mcp, "list_raster_layers", {"country_id": 3}))
    assert "No raster layers" in text


def test_countries_resource_is_derived_from_stations(harness):
    """Bug S3: the countries resource must include every country that has
    stations (El Salvador was missing) and expose station counts so countries
    without stations are recognisable."""
    import json

    from aclimatesdkpy.aclimate_models import Location

    mcp, client = harness
    from aclimate_mcp.resources import register_resources

    async def get_client():
        return client

    register_resources(mcp=mcp, get_client=get_client)
    client.locations_response = [
        Location(id=100 + i, name=f"S{i}", country_id=5, country_name="EL SALVADOR", country_iso2="SV")
        for i in range(3)
    ] + [
        Location(id=200, name="G1", country_id=6, country_name="GUATEMALA", country_iso2="GT")
    ]
    contents = asyncio.run(mcp.read_resource("aclimate://countries"))
    payload = json.loads(list(contents)[0].content)
    by_id = {c["id"]: c for c in payload}
    assert by_id[5]["stations"] == 3 and by_id[5]["name"] == "EL SALVADOR"
    assert by_id[6]["stations"] == 1
    assert by_id[2]["stations"] == 0, "catalogue-only countries must show 0 stations"
    assert payload[0]["id"] == 5, "countries with stations come first"
    # Since the 2026-11 API update, /countries embeds the configured measures
    # and indicators; the resource surfaces the COMPLETE objects, not just
    # their names.
    measures = by_id[6]["climate_measures"]
    assert [m["short_name"] for m in measures] == ["prec", "tmax"]
    assert measures[0]["name"] == "Precipitation"
    assert measures[0]["unit"] == "mm"
    assert measures[0]["spatial_climate"] is True
    indicator = by_id[6]["indicators"][0]
    assert indicator["short_name"] == "TX10p"
    assert indicator["unit"] == "% dias/anio"
    assert indicator["temporality"] == "annual"
    assert indicator["type"] == "climate"
    assert by_id[5]["climate_measures"] == [], "a country the catalogue omits has no conf to surface"
    assert by_id[2]["climate_measures"] == []


# ── administrative areas (SDK v0.2.0) ─────────────────────────────────────────

GEOJSON_VALLE = {
    "type": "FeatureCollection",
    "features": [
        {
            "type": "Feature",
            "properties": {"NAME_1": "Valle del Cauca", "GID_1": "COL.29_1"},
            "geometry": {
                "type": "Polygon",
                "coordinates": [[[-77.0, 3.0], [-76.0, 3.0], [-76.0, 4.5], [-77.0, 4.5], [-77.0, 3.0]]],
            },
        },
        {
            "type": "Feature",
            "properties": {"NAME_1": "Valle de Aburra", "GID_1": "COL.02_9"},
            "geometry": {
                "type": "MultiPolygon",
                "coordinates": [
                    [[[-75.6, 6.1], [-75.5, 6.1], [-75.5, 6.4], [-75.6, 6.1]]],
                    [[[-75.7, 6.0], [-75.65, 6.0], [-75.65, 6.05], [-75.7, 6.0]]],
                ],
            },
        },
    ],
}


def test_list_admin_area_layers(harness):
    mcp, client = harness
    result = call(mcp, "list_admin_area_layers", {})
    layers = structured_of(result)
    assert [l["layer"] for l in layers] == ["colombia_adm1", "el_salvador_adm2", "custom_boundaries"]
    assert layers[0]["prefix"] == "colombia" and layers[0]["level"] == 1
    assert layers[2]["prefix"] is None, "layers outside the naming convention still appear"
    assert ("admin_layers",) in client.calls


def test_find_admin_area_summary_has_no_coordinates(harness):
    mcp, client = harness
    client.polygon_response = GEOJSON_VALLE
    result = call(mcp, "find_admin_area", {"layer": "colombia_adm1", "description": "valle"})
    payload = structured_of(result)
    assert payload["total_matches"] == 2
    first = payload["matches"][0]
    assert first["properties"]["NAME_1"] == "Valle del Cauca"
    assert first["geometry_type"] == "Polygon"
    assert first["vertices"] == 5
    assert first["bbox"] == [-77.0, 3.0, -76.0, 4.5]
    assert "coordinates" not in str(payload), "summary must not carry geometry"
    # multipolygon: bbox covers both parts
    second = payload["matches"][1]
    assert second["geometry_type"] == "MultiPolygon"
    assert second["vertices"] == 8
    assert second["bbox"] == [-75.7, 6.0, -75.5, 6.4]
    assert ("admin_polygon", "colombia_adm1", "valle") in client.calls


def test_find_admin_area_raw_returns_full_geojson(harness):
    mcp, client = harness
    client.polygon_response = GEOJSON_VALLE
    result = call(mcp, "find_admin_area", {"layer": "colombia_adm1", "description": "valle", "detail": "raw"})
    payload = structured_of(result)
    assert payload["type"] == "FeatureCollection"
    assert payload["features"][0]["geometry"]["coordinates"], "raw keeps every vertex"


def test_find_admin_area_no_match_is_explicit(harness):
    """The API answers 404 for no-match; the agent must get guidance, not the
    generic 404 message that talks about location_id."""
    mcp, client = harness
    client.polygon_response = None  # FakeClient raises AClimateAPIError(404)
    text = text_of(call(mcp, "find_admin_area", {"layer": "colombia_adm1", "description": "xyz"}))
    assert "No administrative area" in text
    assert "list_admin_area_layers" in text
    assert "location_id" not in text


def test_find_admin_area_empty_collection_is_explicit(harness):
    mcp, client = harness
    client.polygon_response = {"type": "FeatureCollection", "features": []}
    text = text_of(call(mcp, "find_admin_area", {"layer": "colombia_adm1", "description": "xyz"}))
    assert "No administrative area" in text


# ── polygon climate stats (/geoserver/polygon-data) ───────────────────────────

def make_zip_of_tifs(entries, nodata=-9999.0):
    """entries: {filename: 2D list of values}; nodata marks outside-polygon pixels."""
    import io
    import zipfile

    import numpy as np
    from rasterio.io import MemoryFile
    from rasterio.transform import from_origin

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for name, values in entries.items():
            arr = np.array(values, dtype="float32")
            with MemoryFile() as memory:
                with memory.open(
                    driver="GTiff", height=arr.shape[0], width=arr.shape[1], count=1,
                    dtype="float32", nodata=nodata, crs="EPSG:4326",
                    transform=from_origin(-90.5, 15.5, 0.05, 0.05),
                ) as dst:
                    dst.write(arr, 1)
                archive.writestr(name, memory.read())
    return buf.getvalue()


POLYGON_ARGS = {
    "layer": "guatemala_adm1",
    "description": "alta verapaz",
    "workspace": "climate_historical_climatology",
    "store": "climate_historical_climatology:climate_historical_climatology_gt_prec",
}


def test_polygon_stats_computes_per_date_statistics(harness):
    """The ZIP of clipped GeoTIFFs becomes compact per-date zonal statistics;
    nodata pixels (outside the polygon) are excluded."""
    mcp, client = harness
    client.polygon_response = GEOJSON_VALLE
    client.polygon_zip = make_zip_of_tifs({
        "2024-01-02.tif": [[10.0, -9999.0], [30.0, 20.0]],
        "2024-01-01.tif": [[1.0, 2.0], [3.0, -9999.0]],
    })
    result = call(mcp, "get_polygon_climate_stats", {
        **POLYGON_ARGS, "start_date": "2024-01-01", "end_date": "2024-01-02",
    })
    payload = structured_of(result)
    assert payload["total_dates"] == 2
    assert payload["matched_areas"] == ["Valle del Cauca", "Valle de Aburra"]
    first, second = payload["stats"]
    assert first == ["2024-01-01", 2.0, 1.0, 3.0, pytest.approx(0.8165, abs=1e-4), 3]
    assert second[0] == "2024-01-02" and second[1] == 20.0 and second[5] == 3
    # el poligono viajo al API tal cual, sin pasar por el agente
    kind, body = client.calls[-1]
    assert kind == "polygon_data"
    assert body["polygon"]["type"] == "FeatureCollection"
    assert body["temporality"] == "daily"


def test_polygon_stats_climatology_takes_months(harness):
    mcp, client = harness
    client.polygon_response = GEOJSON_VALLE
    client.polygon_zip = make_zip_of_tifs({"01.tif": [[5.0]], "12.tif": [[7.0]]})
    result = call(mcp, "get_polygon_climate_stats", {
        **POLYGON_ARGS, "start_date": "01", "end_date": "12", "temporality": "climatology",
    })
    payload = structured_of(result)
    assert [row[0] for row in payload["stats"]] == ["01", "12"]
    kind, body = client.calls[-1]
    assert body["start_date"] == "01" and body["end_date"] == "12"


def test_polygon_stats_rejects_iso_dates_with_climatology(harness):
    mcp, client = harness
    with pytest.raises(ToolError, match="two-digit month"):
        call(mcp, "get_polygon_climate_stats", {
            **POLYGON_ARGS, "start_date": "2024-01-01", "temporality": "climatology",
        })
    assert client.calls == []


def test_polygon_stats_single_date_omits_end_date(harness):
    mcp, client = harness
    client.polygon_response = GEOJSON_VALLE
    client.polygon_zip = make_zip_of_tifs({"2024-05-01.tif": [[4.0]]})
    call(mcp, "get_polygon_climate_stats", {**POLYGON_ARGS, "start_date": "2024-05-01"})
    kind, body = client.calls[-1]
    assert body["end_date"] is None, "the API defaults end_date to start_date"


def test_polygon_stats_no_admin_match_is_explicit(harness):
    mcp, client = harness
    client.polygon_response = None  # FakeClient raises AClimateAPIError(404)
    text = text_of(call(mcp, "get_polygon_climate_stats", {
        **POLYGON_ARGS, "start_date": "2024-01-01",
    }))
    assert "No administrative area" in text and "list_admin_area_layers" in text


def test_polygon_stats_all_nodata_is_explicit(harness):
    mcp, client = harness
    client.polygon_response = GEOJSON_VALLE
    client.polygon_zip = make_zip_of_tifs({"2024-01-01.tif": [[-9999.0, -9999.0]]})
    text = text_of(call(mcp, "get_polygon_climate_stats", {
        **POLYGON_ARGS, "start_date": "2024-01-01",
    }))
    assert "no valid pixels" in text


# ── polygon climate maps (ImageContent) ───────────────────────────────────────

def test_polygon_map_returns_text_plus_png_images(harness):
    """One PNG per date as MCP ImageContent, preceded by a text summary the
    text-only agent can narrate."""
    import base64

    mcp, client = harness
    client.polygon_response = GEOJSON_VALLE
    client.polygon_zip = make_zip_of_tifs({
        "01.tif": [[1.0, 2.0], [3.0, -9999.0]],
        "02.tif": [[10.0, -9999.0], [30.0, 20.0]],
    })
    result = call(mcp, "get_polygon_climate_map", {
        **POLYGON_ARGS, "start_date": "01", "end_date": "02", "temporality": "climatology",
    })
    content = content_of(result)
    assert content[0].type == "text"
    text = content[0].text
    assert "2 climate map(s)" in text
    assert "01 to 02" in text
    assert "1.0 to 30.0" in text, "the summary states the shared color scale"
    assert "No usable GeoServer style" in text, "no style configured -> fallback declared"
    images = [c for c in content if c.type == "image"]
    assert len(images) == 2
    for image in images:
        assert image.mimeType == "image/png"
        png = base64.b64decode(image.data)
        assert png[:8] == b"\x89PNG\r\n\x1a\n", "valid PNG payload"
        assert len(png) > 5000, "a styled map, not an empty canvas"


def test_polygon_map_caps_the_number_of_maps(harness):
    mcp, client = harness
    client.polygon_response = GEOJSON_VALLE
    client.polygon_zip = make_zip_of_tifs({
        f"2024-01-{d:02d}.tif": [[float(d)]] for d in range(1, 14)
    })
    with pytest.raises(ToolError, match="get_polygon_climate_stats"):
        call(mcp, "get_polygon_climate_map", {
            **POLYGON_ARGS, "start_date": "2024-01-01", "end_date": "2024-01-13",
        })


def test_polygon_map_no_admin_match_is_explicit(harness):
    mcp, client = harness
    client.polygon_response = None  # FakeClient raises AClimateAPIError(404)
    text = text_of(call(mcp, "get_polygon_climate_map", {
        **POLYGON_ARGS, "start_date": "2024-01-01",
    }))
    assert "No administrative area" in text


def test_palette_heuristic_follows_the_variable():
    from aclimate_mcp.tools import _palette_for

    assert _palette_for("chirps_gt_prec", "climate") == "YlGnBu"
    assert _palette_for("era5_tmax_daily", "climate") == "YlOrRd"
    assert _palette_for("something_else", "workspace") == "viridis"


# ── official GeoServer styles on maps ─────────────────────────────────────────

PREC_STYLE = {
    "workspace": "climate_historical_climatology",
    "store": "climate_historical_climatology:climate_historical_climatology_gt_prec",
    "styles": [
        {
            "name": "prec_official",
            "title": "Precipitacion",
            "is_default": True,
            "color_map_type": "ramp",
            "color_map": [
                {"color": "#000000", "quantity": 0.0, "opacity": 0.0, "label": "0"},
                {"color": "#0000ff", "quantity": 10.0, "label": "10"},
                {"color": "#ff0000", "quantity": 40.0, "label": "40 mm"},
            ],
        }
    ],
}


def test_polygon_map_uses_the_official_geoserver_style(harness):
    """The maps use the layer's own SLD color map: the summary names the style
    and its official scale (from the quantities, not from the data), and the
    rendered pixels follow the style's colors."""
    import base64
    import io

    from PIL import Image as PILImage

    mcp, client = harness
    client.polygon_response = GEOJSON_VALLE
    client.layer_styles = PREC_STYLE
    client.polygon_zip = make_zip_of_tifs({"06.tif": [[40.0, 40.0], [40.0, -9999.0]]})
    result = call(mcp, "get_polygon_climate_map", {
        **POLYGON_ARGS, "start_date": "06", "temporality": "climatology",
    })
    content = content_of(result)
    text = content[0].text
    assert "Official GeoServer style 'prec_official'" in text
    assert "0.0 to 40.0" in text, "scale comes from the style quantities"
    assert ("layer_styles", POLYGON_ARGS["workspace"], POLYGON_ARGS["store"]) in client.calls
    # pixel check: values at the top break must render red (#ff0000)
    png = base64.b64decode(content[1].data)
    image = PILImage.open(io.BytesIO(png)).convert("RGBA")
    reds = sum(
        1
        for x in range(0, image.width, 5)
        for y in range(0, image.height, 5)
        if (lambda px: px[0] > 180 and px[1] < 80 and px[2] < 80 and px[3] > 200)(image.getpixel((x, y)))
    )
    assert reds > 20, "data pixels at the top break should be painted red by the style"


def test_polygon_map_survives_a_failing_styles_endpoint(harness):
    """Styling must never break the maps: if the styles call fails, the tool
    falls back to the heuristic palette and says so."""
    mcp, client = harness
    client.polygon_response = GEOJSON_VALLE
    client.polygon_zip = make_zip_of_tifs({"06.tif": [[5.0]]})

    async def boom(workspace, store):
        raise RuntimeError("styles endpoint down")

    client.get_geoserver_layer_styles = boom
    result = call(mcp, "get_polygon_climate_map", {
        **POLYGON_ARGS, "start_date": "06", "temporality": "climatology",
    })
    text = content_of(result)[0].text
    assert "No usable GeoServer style" in text
    assert len([c for c in content_of(result) if c.type == "image"]) == 1


def test_style_colormap_semantics():
    """ramp interpolates with the official vmin/vmax; intervals paints flat
    bands; styles without usable numeric breaks are skipped."""
    from aclimatesdkpy.aclimate_models import LayerStylesResponse

    from aclimate_mcp.tools import _style_colormap

    ramp = _style_colormap(LayerStylesResponse.model_validate(PREC_STYLE))
    assert ramp is not None
    cmap, norm, vmin, vmax, name = ramp
    assert (vmin, vmax, name) == (0.0, 40.0, "prec_official")
    r, g, b, a = cmap(norm(40.0))
    assert r > 0.9 and g < 0.1 and b < 0.1, "top break renders the style's red"
    assert cmap(norm(0.0))[3] == 0.0, "opacity 0 on the lowest break is honored"

    intervals = _style_colormap(LayerStylesResponse.model_validate({
        "workspace": "w", "store": "s",
        "styles": [{"name": "bands", "color_map_type": "intervals", "color_map": [
            {"color": "#111111", "quantity": 0.0},
            {"color": "#00ff00", "quantity": 10.0},
            {"color": "#0000ff", "quantity": 20.0},
        ]}],
    }))
    assert intervals is not None
    cmap, norm, vmin, vmax, name = intervals
    assert (vmin, vmax) == (0.0, 20.0)
    r, g, b, a = cmap(norm(5.0))
    assert g > 0.9 and r < 0.1, "values in the first band paint the first band color"

    assert _style_colormap(LayerStylesResponse.model_validate({
        "workspace": "w", "store": "s",
        "styles": [{"name": "empty", "color_map_type": None, "color_map": []}],
    })) is None
