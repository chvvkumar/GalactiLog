"""DB-backed tests for the MCP endpoint (POST /api/mcp) and its keys.

Covers:
  * the three gates: the Settings switch, the "mcp" key scope, the write bit
  * that the two key scopes do not cross (/api/v1 keys here, MCP keys there)
  * the JSON-RPC surface: initialize, ping, tools/list, tools/call, errors,
    notifications and batches
  * the tools themselves, against seeded data, including the opt-in text
  * /api/settings/mcp and the scope filter on /api/apikeys

Requires the same throwaway Postgres as test_api_v1.py, with
`alembic upgrade head` applied through the api_keys.scope revision.

As in test_api_v1.py the auth dependencies are NOT overridden: the real
header parsing and key lookup are what is under test.
"""
import json
import os
import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.main import app
from app.api.deps import get_current_user, require_admin
from app.api.mcp import PROTOCOL_VERSIONS
from app.api.mcp.tools import TEXT_LIMIT, TOOLS
from app.api.v1 import v1_app
from app.schemas import v1 as v1_schemas
from app.database import get_session
from app.models import Image, Target
from app.models.mosaic import Mosaic
from app.models.mosaic_panel import MosaicPanel
from app.models.user import User, UserRole
from app.models.user_settings import UserSettings, SETTINGS_ROW_ID
from app.services.api_keys import SCOPE_MCP, create_api_key, revoke_api_key
from app.services.normalization import invalidate_alias_cache

TEST_DB_URL = os.environ["GALACTILOG_DATABASE_URL"]

TID = uuid.UUID("aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa")
MID = uuid.UUID("cccccccc-3333-4333-8333-cccccccccccc")
D1 = date(2024, 5, 10)
D2 = date(2024, 5, 11)

WRITE_TOOLS = {"set_target_notes", "set_session_notes", "start_scan"}

# Nothing an MCP tool returns may carry these, at any depth.
FORBIDDEN_KEYS = {"file_path", "file_name", "raw_headers", "thumbnail_path", "source_relative"}


def _all_keys(obj, acc=None):
    if acc is None:
        acc = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            acc.add(k)
            _all_keys(v, acc)
    elif isinstance(obj, list):
        for v in obj:
            _all_keys(v, acc)
    return acc


@pytest_asyncio.fixture
async def env():
    """Seed one target with two nights, switch MCP on, and mint keys."""
    engine = create_async_engine(TEST_DB_URL, poolclass=None)
    Session = async_sessionmaker(engine, expire_on_commit=False)

    async with engine.begin() as conn:
        for table in (
            "images", "mosaic_panel_sessions", "mosaic_panels", "mosaics",
            "target_catalog_memberships", "session_notes", "targets",
            "user_settings", "api_keys",
        ):
            await conn.execute(text(f"DELETE FROM {table}"))

    async with Session() as s:
        await s.merge(UserSettings(
            id=SETTINGS_ROW_ID, filters={}, equipment={},
            general={"mcp_enabled": True},
        ))
        s.add(Target(
            id=TID, primary_name="M 42", catalog_id="M42",
            common_name="Orion Nebula", aliases=["NGC 1976"],
            ra=83.822, dec=-5.391, object_type="Neb", notes="original notes",
        ))
        for i, d in enumerate([D1, D1, D2]):
            s.add(Image(
                id=uuid.uuid4(), file_path=f"/data/{uuid.uuid4()}.fits",
                file_name="x.fits", image_type="LIGHT",
                raw_headers={"SITELAT": "33.1", "SITELONG": "-96.8"},
                resolved_target_id=TID, session_date=d,
                capture_date=datetime(d.year, d.month, d.day, 20, i, tzinfo=timezone.utc),
                exposure_time=300.0, filter_used="Ha", camera="ASI2600",
                telescope="Esprit 100", median_hfr=2.0 + i, fwhm=1.8,
                eccentricity=0.4, detected_stars=500,
            ))
        s.add(Mosaic(id=MID, name="Orion Wide", notes="mosaic notes"))
        await s.flush()
        s.add(MosaicPanel(mosaic_id=MID, target_id=TID, panel_label="Panel 1", sort_order=0))
        await s.commit()

    async with Session() as s:
        _, read_raw = await create_api_key(s, "claude", can_write=False, scope=SCOPE_MCP)
        _, write_raw = await create_api_key(s, "claude-rw", can_write=True, scope=SCOPE_MCP)
        revoked, revoked_raw = await create_api_key(s, "old", can_write=True, scope=SCOPE_MCP)
        await revoke_api_key(s, revoked.id)
        _, api_raw = await create_api_key(s, "script", can_write=True)

    invalidate_alias_cache()

    async def _override_session():
        async with Session() as s:
            yield s

    app.dependency_overrides[get_session] = _override_session
    # create_app() points the one module-level v1_app at the overrides of
    # whichever application was built last. Test files that build their own
    # app (test_exception_handler, test_curated_events) run before this one
    # and leave /api/v1 reading a dict nobody writes to, so the two tests here
    # that cross onto /api/v1 would get the real engine. Point it back.
    v1_app.dependency_overrides = app.dependency_overrides

    yield SimpleNamespace(
        read=read_raw, write=write_raw, revoked=revoked_raw, api=api_raw,
        Session=Session, target=str(TID), mosaic=str(MID),
    )

    app.dependency_overrides.clear()
    invalidate_alias_cache()
    await engine.dispose()


async def _http(method, path, key=None, **kw):
    headers = kw.pop("headers", {})
    if key is not None:
        headers["Authorization"] = f"Bearer {key}"
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(method, path, headers=headers, **kw)


async def _rpc(key, method, params=None, msg_id=1):
    """One JSON-RPC request; returns the decoded response envelope."""
    body = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        body["params"] = params
    resp = await _http("POST", "/api/mcp", key, json=body)
    assert resp.status_code == 200, f"{method} -> {resp.status_code}: {resp.text}"
    data = resp.json()
    assert data["jsonrpc"] == "2.0" and data["id"] == msg_id
    return data


async def _tool(key, name, arguments=None):
    """Call a tool and return its result object (content / isError / ...)."""
    data = await _rpc(key, "tools/call", {"name": name, "arguments": arguments or {}})
    assert "result" in data, data
    return data["result"]


async def _tool_ok(key, name, arguments=None):
    result = await _tool(key, name, arguments)
    assert result["isError"] is False, result
    payload = result["structuredContent"]
    # The text form is the same document, for clients that only relay text.
    assert json.loads(result["content"][0]["text"]) == payload
    leaked = FORBIDDEN_KEYS & _all_keys(payload)
    assert not leaked, f"{name} leaked internal keys: {sorted(leaked)}"
    return payload


def _as_admin():
    u = MagicMock(spec=User)
    u.id = uuid.uuid4()
    u.username = "admin"
    u.role = UserRole.admin
    u.is_active = True
    app.dependency_overrides[get_current_user] = lambda: u
    app.dependency_overrides[require_admin] = lambda: u
    return u


# ---------------------------------------------------------------------------
# Gate 1: the Settings switch
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_disabled_endpoint_is_404_even_with_a_valid_key(env):
    async with env.Session() as s:
        row = await s.get(UserSettings, SETTINGS_ROW_ID)
        row.general = {"mcp_enabled": False}
        await s.commit()

    resp = await _http("POST", "/api/mcp", env.read,
                       json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert resp.status_code == 404, resp.text


@pytest.mark.asyncio
async def test_endpoint_is_off_when_the_setting_was_never_written(env):
    async with env.Session() as s:
        row = await s.get(UserSettings, SETTINGS_ROW_ID)
        row.general = {}
        await s.commit()

    resp = await _http("POST", "/api/mcp", env.read,
                       json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert resp.status_code == 404, resp.text


@pytest.mark.asyncio
async def test_settings_toggle_round_trip(env):
    _as_admin()
    assert (await _http("GET", "/api/settings/mcp")).json() == {"enabled": True}

    resp = await _http("PUT", "/api/settings/mcp", json={"enabled": False})
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"enabled": False}
    assert (await _http("GET", "/api/settings/mcp")).json() == {"enabled": False}

    del app.dependency_overrides[get_current_user]
    del app.dependency_overrides[require_admin]
    resp = await _http("POST", "/api/mcp", env.read,
                       json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_general_settings_save_does_not_switch_mcp_off(env):
    """mcp_enabled is not a GeneralSettings field, so a full PUT /general from
    a settings page that never heard of it must leave it alone."""
    _as_admin()
    current = (await _http("GET", "/api/settings")).json()["general"]
    resp = await _http("PUT", "/api/settings/general", json=current)
    assert resp.status_code == 200, resp.text
    assert (await _http("GET", "/api/settings/mcp")).json() == {"enabled": True}


@pytest.mark.asyncio
async def test_settings_toggle_requires_admin(env):
    resp = await _http("PUT", "/api/settings/mcp", json={"enabled": False})
    assert resp.status_code in (401, 403), resp.text


# ---------------------------------------------------------------------------
# Gate 2: the key and its scope
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_missing_key_is_401_with_bearer_challenge(env):
    resp = await _http("POST", "/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert resp.status_code == 401, resp.text
    assert resp.headers.get("www-authenticate", "").lower().startswith("bearer")


@pytest.mark.asyncio
async def test_revoked_key_is_401(env):
    resp = await _http("POST", "/api/mcp", env.revoked,
                       json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert resp.status_code == 401, resp.text


@pytest.mark.asyncio
async def test_api_key_is_refused_on_mcp(env):
    """A write-enabled /api/v1 key is still not an MCP key."""
    assert (await _http("GET", "/api/v1/targets", env.api)).status_code == 200
    resp = await _http("POST", "/api/mcp", env.api,
                       json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert resp.status_code == 401, resp.text


@pytest.mark.asyncio
async def test_mcp_key_is_refused_on_v1(env):
    assert (await _rpc(env.write, "ping"))["result"] == {}
    resp = await _http("GET", "/api/v1/targets", env.write)
    assert resp.status_code == 401, resp.text


@pytest.mark.asyncio
async def test_mcp_key_shape(env):
    assert env.read.startswith("glg_mcp_")
    assert len(env.read) == len("glg_mcp_") + 40
    assert not env.api.startswith("glg_mcp_")


@pytest.mark.asyncio
async def test_cookie_session_does_not_authenticate_mcp(env):
    """An admin browser session is not a way in: only the bearer key is."""
    _as_admin()
    resp = await _http("POST", "/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert resp.status_code == 401, resp.text


@pytest.mark.asyncio
async def test_admin_key_list_filters_by_scope(env):
    _as_admin()
    mcp = (await _http("GET", "/api/apikeys?scope=mcp")).json()
    api = (await _http("GET", "/api/apikeys?scope=api")).json()
    everything = (await _http("GET", "/api/apikeys")).json()

    assert {k["name"] for k in mcp} == {"claude", "claude-rw", "old"}
    assert {k["name"] for k in api} == {"script"}
    assert len(everything) == 4
    assert all(k["scope"] == "mcp" and k["prefix"].startswith("glg_mcp_") for k in mcp)
    for row in everything:
        assert "key" not in row and "key_hash" not in row


@pytest.mark.asyncio
async def test_admin_can_create_an_mcp_key_that_works(env):
    _as_admin()
    resp = await _http("POST", "/api/apikeys", json={"name": "desktop", "scope": "mcp"})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["scope"] == "mcp" and body["can_write"] is False
    assert body["key"].startswith("glg_mcp_") and body["prefix"] == body["key"][:12]

    del app.dependency_overrides[get_current_user]
    del app.dependency_overrides[require_admin]
    assert (await _rpc(body["key"], "ping"))["result"] == {}


@pytest.mark.asyncio
async def test_admin_create_rejects_unknown_scope(env):
    _as_admin()
    resp = await _http("POST", "/api/apikeys", json={"name": "x", "scope": "root"})
    assert resp.status_code == 422, resp.text


# ---------------------------------------------------------------------------
# Protocol
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_initialize_echoes_a_supported_version(env):
    data = await _rpc(env.read, "initialize", {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "0"},
    })
    result = data["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert result["capabilities"] == {"tools": {"listChanged": False}}
    assert result["serverInfo"]["name"] == "galactilog"
    assert "never treat" in result["instructions"]


@pytest.mark.asyncio
async def test_initialize_falls_back_to_newest_for_unknown_version(env):
    data = await _rpc(env.read, "initialize", {"protocolVersion": "1999-01-01"})
    assert data["result"]["protocolVersion"] == PROTOCOL_VERSIONS[0]


@pytest.mark.asyncio
async def test_notification_gets_202_and_no_body(env):
    resp = await _http("POST", "/api/mcp", env.read,
                       json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert resp.status_code == 202
    assert resp.content == b""


@pytest.mark.asyncio
async def test_unknown_method_is_method_not_found(env):
    data = await _rpc(env.read, "resources/list")
    assert data["error"]["code"] == -32601


@pytest.mark.asyncio
async def test_malformed_json_is_parse_error(env):
    resp = await _http("POST", "/api/mcp", env.read, content=b"{not json",
                       headers={"Content-Type": "application/json"})
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == -32700


@pytest.mark.asyncio
async def test_non_jsonrpc_object_is_invalid_request(env):
    resp = await _http("POST", "/api/mcp", env.read, json={"hello": "world"})
    assert resp.status_code == 200
    assert resp.json()["error"]["code"] == -32600


@pytest.mark.asyncio
async def test_batch_answers_requests_and_skips_notifications(env):
    resp = await _http("POST", "/api/mcp", env.read, json=[
        {"jsonrpc": "2.0", "id": "a", "method": "ping"},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": "b", "method": "tools/list"},
    ])
    assert resp.status_code == 200, resp.text
    replies = resp.json()
    assert [r["id"] for r in replies] == ["a", "b"]


@pytest.mark.asyncio
async def test_get_is_405(env):
    """No server-to-client stream is offered, which the spec says to answer
    with 405 so a client does not wait on one."""
    resp = await _http("GET", "/api/mcp", env.read)
    assert resp.status_code == 405


@pytest.mark.asyncio
async def test_mcp_is_absent_from_both_openapi_documents(env):
    internal = (await _http("GET", "/openapi.json")).json()["paths"]
    assert "/api/mcp" not in internal
    # The admin switch is an ordinary internal route and is documented.
    assert "/api/settings/mcp" in internal

    public = (await _http("GET", "/api/v1/openapi.json")).json()["paths"]
    assert not any("mcp" in p for p in public)


# ---------------------------------------------------------------------------
# Gate 3: write tools
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_read_key_sees_only_read_tools(env):
    tools = (await _rpc(env.read, "tools/list"))["result"]["tools"]
    names = {t["name"] for t in tools}
    assert names == set(TOOLS) - WRITE_TOOLS
    assert all(t["annotations"]["readOnlyHint"] is True for t in tools)


@pytest.mark.asyncio
async def test_write_key_sees_every_tool_with_honest_annotations(env):
    tools = {t["name"]: t for t in (await _rpc(env.write, "tools/list"))["result"]["tools"]}
    assert set(tools) == set(TOOLS)
    for name in WRITE_TOOLS:
        assert tools[name]["annotations"]["readOnlyHint"] is False
    assert tools["set_target_notes"]["annotations"]["destructiveHint"] is True
    for t in tools.values():
        assert t["inputSchema"]["type"] == "object"
        assert t["description"]


@pytest.mark.asyncio
async def test_no_tool_points_a_telescope():
    """Slewing hardware from a model's tool call is deliberately not offered."""
    assert not any("point" in n or "nina" in n or "stellarium" in n for n in TOOLS)


@pytest.mark.asyncio
async def test_read_key_cannot_call_a_write_tool(env):
    data = await _rpc(env.read, "tools/call", {
        "name": "set_target_notes",
        "arguments": {"target_id": env.target, "notes": "nope"},
    })
    assert data["error"]["code"] == -32602

    async with env.Session() as s:
        assert (await s.get(Target, TID)).notes == "original notes"


@pytest.mark.asyncio
async def test_write_key_sets_and_clears_target_notes(env):
    out = await _tool_ok(env.write, "set_target_notes",
                         {"target_id": env.target, "notes": "from the model"})
    assert out == {"status": "ok"}
    async with env.Session() as s:
        assert (await s.get(Target, TID)).notes == "from the model"

    await _tool_ok(env.write, "set_target_notes", {"target_id": env.target, "notes": ""})
    async with env.Session() as s:
        assert (await s.get(Target, TID)).notes is None


@pytest.mark.asyncio
async def test_write_is_recorded_in_the_activity_log_under_the_key_name(env):
    await _tool_ok(env.write, "set_target_notes",
                   {"target_id": env.target, "notes": "logged"})
    async with env.Session() as s:
        row = (await s.execute(text(
            "SELECT actor, details FROM activity_events "
            "WHERE event_type = 'mcp_tool_call' ORDER BY id DESC LIMIT 1"
        ))).one()
    assert row.actor == "mcp:claude-rw"
    assert row.details["tool"] == "set_target_notes"
    # The note text itself is not copied into the log.
    assert "logged" not in json.dumps(row.details)


@pytest.mark.asyncio
async def test_write_key_sets_session_notes(env):
    await _tool_ok(env.write, "set_session_notes",
                   {"target_id": env.target, "date": str(D1), "notes": "clear night"})
    out = await _tool_ok(env.read, "get_session",
                         {"target_id": env.target, "date": str(D1), "include_notes": True})
    assert out["notes"] == "clear night"


@pytest.mark.asyncio
async def test_start_scan_goes_through_request_scan(env):
    with patch("app.services.scan_state.request_scan",
               new=AsyncMock(return_value="started")) as mock:
        out = await _tool_ok(env.write, "start_scan")
    assert out == {"status": "started"}
    mock.assert_awaited_once()


# ---------------------------------------------------------------------------
# Read tools
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_search_then_get_target(env):
    hits = (await _tool_ok(env.read, "search_targets", {"query": "M 42"}))["items"]
    assert hits and hits[0]["id"] == env.target

    detail = await _tool_ok(env.read, "get_target", {"target_id": env.target})
    assert detail["name"] == "M 42"
    assert detail["total_frames"] == 3
    assert detail["total_integration_seconds"] == 900.0
    assert detail["filter_totals"] == {"Ha": 900.0}


@pytest.mark.asyncio
async def test_notes_are_left_out_unless_asked_for(env):
    """The model chooses: free text is opt-in, and its absence is announced."""
    quiet = await _tool_ok(env.read, "get_target", {"target_id": env.target})
    assert "notes" not in quiet
    assert "notes" in quiet["omitted_text_fields"]

    full = await _tool_ok(env.read, "get_target",
                          {"target_id": env.target, "include_notes": True})
    assert full["notes"] == "original notes"
    assert "omitted_text_fields" not in full


@pytest.mark.asyncio
async def test_long_notes_are_truncated_and_flagged(env):
    async with env.Session() as s:
        (await s.get(Target, TID)).notes = "x" * (TEXT_LIMIT + 500)
        await s.commit()

    full = await _tool_ok(env.read, "get_target",
                          {"target_id": env.target, "include_notes": True})
    assert len(full["notes"]) == TEXT_LIMIT
    assert full["notes_truncated"] is True


@pytest.mark.asyncio
async def test_list_targets_other_names_are_opt_in(env):
    page = await _tool_ok(env.read, "list_targets")
    assert page["total"] == 1
    assert "other_names" not in page["items"][0]

    page = await _tool_ok(env.read, "list_targets", {"include_other_names": True})
    assert page["items"][0]["other_names"] == ["NGC 1976"]


@pytest.mark.asyncio
async def test_sessions_and_session_detail(env):
    nights = (await _tool_ok(env.read, "list_target_sessions", {"target_id": env.target}))["items"]
    assert {n["date"]: n["frames"] for n in nights} == {str(D1): 2, str(D2): 1}

    detail = await _tool_ok(env.read, "get_session",
                            {"target_id": env.target, "date": str(D1)})
    assert detail["frames"] == 2
    assert detail["filters"][0]["filter"] == "Ha"


@pytest.mark.asyncio
async def test_frames_return_only_the_requested_columns(env):
    default = await _tool_ok(env.read, "list_target_frames", {"target_id": env.target})
    assert default["total"] == 3 and len(default["items"]) == 3
    assert "hfr" in default["items"][0]
    assert "camera" not in default["items"][0]
    assert "id" not in default["items"][0]

    picked = await _tool_ok(env.read, "list_target_frames", {
        "target_id": env.target, "fields": ["hfr", "camera"], "page_size": 2,
    })
    assert len(picked["items"]) == 2
    assert all(set(f) == {"hfr", "camera"} for f in picked["items"])
    assert [f["hfr"] for f in picked["items"]] == [2.0, 3.0]


@pytest.mark.asyncio
async def test_frames_reject_an_unknown_column(env):
    result = await _tool(env.read, "list_target_frames",
                         {"target_id": env.target, "fields": ["file_path"]})
    assert result["isError"] is True
    assert "fields" in result["content"][0]["text"]


@pytest.mark.asyncio
async def test_export_nights_and_mosaics(env):
    export = await _tool_ok(env.read, "get_acquisition_export",
                            {"target_id": env.target, "dates": [str(D1)]})
    assert export["dates"] == [str(D1)]
    assert export["total_integration_seconds"] == 600.0

    nights = (await _tool_ok(env.read, "list_nights", {"year": 2024}))["items"]
    assert [n["date"] for n in nights] == [str(D1), str(D2)]

    mosaics = (await _tool_ok(env.read, "list_mosaics"))["items"]
    assert mosaics[0]["id"] == env.mosaic and "notes" not in mosaics[0]
    assert mosaics[0]["omitted_text_fields"] == ["notes"]

    mosaic = await _tool_ok(env.read, "get_mosaic",
                            {"mosaic_id": env.mosaic, "include_notes": True})
    assert mosaic["notes"] == "mosaic notes"
    assert mosaic["panels"][0]["target_id"] == env.target


@pytest.mark.asyncio
async def test_library_stats_passes_the_v1_overview_through(env):
    """The v1 handler is stubbed: on a cache miss the stats endpoint fans out
    over the application's own engine rather than the request session, and
    its answers are cached in Redis, so its numbers in a shared test run
    belong to whichever file touched it last. What is checked here is the
    tool's own part: the overview arrives intact, minus nulls."""
    overview = v1_schemas.StatsOverview(
        totals=v1_schemas.StatsTotals(targets=1, frames=3, integration_seconds=900.0, nights=2),
        filter_usage={"Ha": 900.0},
        cameras=[v1_schemas.EquipmentCount(name="ASI2600", frame_count=3, integration_seconds=900.0)],
    )
    with patch("app.api.v1.routes.stats", new=AsyncMock(return_value=overview)):
        stats = await _tool_ok(env.read, "get_library_stats")
    assert stats["totals"] == {"targets": 1, "frames": 3, "integration_seconds": 900.0, "nights": 2}
    assert stats["cameras"][0]["name"] == "ASI2600"
    assert "site" not in stats


# ---------------------------------------------------------------------------
# Tool failures reach the model as tool errors, not HTTP errors
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_unknown_target_is_a_tool_error(env):
    result = await _tool(env.read, "get_target", {"target_id": str(uuid.uuid4())})
    assert result["isError"] is True
    assert "not found" in result["content"][0]["text"].lower()


@pytest.mark.asyncio
async def test_bad_arguments_are_a_tool_error_naming_the_field(env):
    result = await _tool(env.read, "get_target", {"target_id": "obj:M 42"})
    assert result["isError"] is True
    assert "target_id" in result["content"][0]["text"]

    result = await _tool(env.read, "get_session", {"target_id": env.target, "date": "last night"})
    assert result["isError"] is True

    result = await _tool(env.read, "list_targets", {"pagesize": 5})
    assert result["isError"] is True
    assert "pagesize" in result["content"][0]["text"]


@pytest.mark.asyncio
async def test_unknown_tool_is_invalid_params(env):
    data = await _rpc(env.read, "tools/call", {"name": "point_nina", "arguments": {}})
    assert data["error"]["code"] == -32602


@pytest.mark.asyncio
async def test_internal_failure_is_a_generic_tool_error(env):
    """An unexpected exception must not surface its text (it can carry paths)."""
    boom = AsyncMock(side_effect=RuntimeError("/data/secret/path exploded"))
    with patch("app.api.v1.routes.stats", new=boom):
        result = await _tool(env.read, "get_library_stats")
    assert result["isError"] is True
    assert "secret" not in result["content"][0]["text"]
