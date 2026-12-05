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

WRITE_TOOLS = {
    "append_target_note", "append_session_note",
    "set_target_notes", "set_session_notes", "start_scan",
}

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


def _call_msg(msg_id, name, arguments):
    return {"jsonrpc": "2.0", "id": msg_id, "method": "tools/call",
            "params": {"name": name, "arguments": arguments}}


@pytest.mark.asyncio
async def test_batch_at_the_size_limit_is_answered(env):
    from app.api.mcp import MAX_BATCH

    resp = await _http("POST", "/api/mcp", env.read, json=[
        {"jsonrpc": "2.0", "id": i, "method": "ping"} for i in range(MAX_BATCH)
    ])
    assert resp.status_code == 200, resp.text
    assert [r["id"] for r in resp.json()] == list(range(MAX_BATCH))
    assert all(r["result"] == {} for r in resp.json())


@pytest.mark.asyncio
async def test_oversize_batch_is_refused_whole_and_nothing_runs(env):
    from app.api.mcp import MAX_BATCH

    resp = await _http("POST", "/api/mcp", env.write, json=[
        _call_msg(i, "set_target_notes", {"target_id": env.target, "notes": "wiped"})
        for i in range(MAX_BATCH + 1)
    ])
    assert resp.status_code == 400, resp.text
    body = resp.json()
    # One error for the batch, not one per message.
    assert isinstance(body, dict)
    assert body["error"]["code"] == -32600
    assert str(MAX_BATCH) in body["error"]["message"]

    async with env.Session() as s:
        assert (await s.get(Target, TID)).notes == "original notes"


@pytest.mark.asyncio
async def test_batch_of_tool_calls_is_charged_per_call(env):
    """The rate limit counts HTTP requests, so each tool call after the first
    in a batch is charged on top: three calls cost three, as they would have
    sent one by one. Messages that are not tool calls cost nothing extra."""
    import app.api.v1.deps as deps

    hits = []

    async def spy(name, limit):
        hits.append(name)
        return False

    with patch.object(deps, "_count_hit", spy):
        resp = await _http("POST", "/api/mcp", env.read, json=[
            {"jsonrpc": "2.0", "id": "p", "method": "ping"},
            _call_msg("a", "get_target", {"target_id": env.target}),
            _call_msg("b", "get_target", {"target_id": env.target}),
            {"jsonrpc": "2.0", "id": "l", "method": "tools/list"},
            _call_msg("c", "get_target", {"target_id": env.target}),
        ])
        assert resp.status_code == 200, resp.text
        assert all("result" in r for r in resp.json()), resp.text
        assert len(hits) == 3 and len(set(hits)) == 1, hits

        # A request that is not a batch is charged once, as before.
        hits.clear()
        await _tool_ok(env.read, "get_target", {"target_id": env.target})
        assert len(hits) == 1, hits


@pytest.mark.asyncio
async def test_batch_stops_running_once_the_rate_limit_is_spent(env):
    import app.api.v1.deps as deps

    hits = []

    async def spy(name, limit):
        hits.append(name)
        # Hit 1 is the HTTP request, hit 2 the second tool call; the third
        # tool call is the one that finds the budget spent.
        return len(hits) >= 3

    with patch.object(deps, "_count_hit", spy):
        resp = await _http("POST", "/api/mcp", env.write, json=[
            _call_msg("a", "get_target", {"target_id": env.target}),
            _call_msg("b", "get_target", {"target_id": env.target}),
            _call_msg("c", "append_target_note", {"target_id": env.target, "text": "late"}),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": "d", "method": "ping"},
            _call_msg("e", "get_target", {"target_id": env.target}),
        ])
    assert resp.status_code == 200, resp.text
    replies = {r["id"]: r for r in resp.json()}
    assert list(replies) == ["a", "b", "c", "d", "e"]
    assert "result" in replies["a"] and "result" in replies["b"]
    for refused in ("c", "d", "e"):
        assert replies[refused]["error"] == {"code": -32000, "message": "Rate limit exceeded"}
    # Nothing is charged for what was refused, and the refused write did not run.
    assert len(hits) == 3, hits
    async with env.Session() as s:
        assert (await s.get(Target, TID)).notes == "original notes"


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


# Appending: the write a model is steered to, because it cannot remove text.

_STAMP = r'\[\d{4}-\d{2}-\d{2} via MCP key "claude-rw"\] '


async def _session_notes(env, d=D1):
    async with env.Session() as s:
        return (await s.execute(text(
            "SELECT notes FROM session_notes WHERE target_id = :t AND session_date = :d"
        ), {"t": TID, "d": d})).scalar_one_or_none()


@pytest.mark.asyncio
async def test_append_keeps_existing_target_notes_and_stamps_the_entry(env):
    import re

    out = await _tool_ok(env.write, "append_target_note",
                         {"target_id": env.target, "text": "  core is blown out  "})
    async with env.Session() as s:
        notes = (await s.get(Target, TID)).notes
    # Old text first and untouched, a blank line, then the stamped entry
    # naming the key, with the caller's surrounding whitespace dropped.
    assert re.fullmatch("original notes\n\n" + _STAMP + "core is blown out", notes), notes
    # The result reports the new length and never the notes themselves.
    assert out == {"status": "ok", "notes_length": len(notes)}


@pytest.mark.asyncio
async def test_append_to_empty_target_notes_has_no_leading_separator(env):
    import re

    for empty in (None, ""):
        async with env.Session() as s:
            (await s.get(Target, TID)).notes = empty
            await s.commit()
        await _tool_ok(env.write, "append_target_note",
                       {"target_id": env.target, "text": "first"})
        async with env.Session() as s:
            notes = (await s.get(Target, TID)).notes
        assert re.fullmatch(_STAMP + "first", notes), notes


@pytest.mark.asyncio
async def test_append_session_note_creates_the_row_then_adds_to_it(env):
    import re

    assert await _session_notes(env) is None
    out = await _tool_ok(env.write, "append_session_note",
                         {"target_id": env.target, "date": str(D1), "text": "thin cloud"})
    first = await _session_notes(env)
    assert re.fullmatch(_STAMP + "thin cloud", first), first
    assert out == {"status": "ok", "notes_length": len(first)}

    out = await _tool_ok(env.write, "append_session_note",
                         {"target_id": env.target, "date": str(D1), "text": "cleared by 2am"})
    both = await _session_notes(env)
    assert re.fullmatch(_STAMP + "thin cloud\n\n" + _STAMP + "cleared by 2am", both), both
    assert out["notes_length"] == len(both)

    # And it is the same text the read tool returns.
    seen = await _tool_ok(env.read, "get_session",
                          {"target_id": env.target, "date": str(D1), "include_notes": True})
    assert seen["notes"] == both


@pytest.mark.asyncio
async def test_two_target_appends_keep_both_entries(env):
    await _tool_ok(env.write, "append_target_note", {"target_id": env.target, "text": "one"})
    await _tool_ok(env.write, "append_target_note", {"target_id": env.target, "text": "two"})
    async with env.Session() as s:
        notes = (await s.get(Target, TID)).notes
    assert notes.startswith("original notes\n\n")
    assert notes.index("] one") < notes.index("] two")
    assert notes.count("\n\n") == 2


@pytest.mark.asyncio
async def test_read_key_cannot_see_or_call_the_append_tools(env):
    names = {t["name"] for t in (await _rpc(env.read, "tools/list"))["result"]["tools"]}
    assert not names & {"append_target_note", "append_session_note"}

    for name, arguments in (
        ("append_target_note", {"target_id": env.target, "text": "nope"}),
        ("append_session_note", {"target_id": env.target, "date": str(D1), "text": "nope"}),
    ):
        data = await _rpc(env.read, "tools/call", {"name": name, "arguments": arguments})
        assert data["error"]["code"] == -32602

    async with env.Session() as s:
        assert (await s.get(Target, TID)).notes == "original notes"
    assert await _session_notes(env) is None


@pytest.mark.asyncio
async def test_append_tools_are_write_but_not_destructive(env):
    tools = {t["name"]: t for t in (await _rpc(env.write, "tools/list"))["result"]["tools"]}
    for name in ("append_target_note", "append_session_note"):
        hints = tools[name]["annotations"]
        assert hints["readOnlyHint"] is False
        assert hints["destructiveHint"] is False
        assert hints["idempotentHint"] is False
    # Offered ahead of the replace tools, which say to prefer them.
    order = list(tools)
    assert order.index("append_target_note") < order.index("set_target_notes")
    assert "append_target_note" in tools["set_target_notes"]["description"]
    assert "append_session_note" in tools["set_session_notes"]["description"]


@pytest.mark.asyncio
async def test_append_rejects_blank_and_overlong_text(env):
    for bad in ("", "   \n\t ", "x" * 2001):
        result = await _tool(env.write, "append_target_note",
                             {"target_id": env.target, "text": bad})
        assert result["isError"] is True, bad[:10]
        assert "text" in result["content"][0]["text"]

        result = await _tool(env.write, "append_session_note",
                             {"target_id": env.target, "date": str(D1), "text": bad})
        assert result["isError"] is True, bad[:10]

    async with env.Session() as s:
        assert (await s.get(Target, TID)).notes == "original notes"
    assert await _session_notes(env) is None


@pytest.mark.asyncio
async def test_append_session_note_on_a_night_with_no_frames_is_a_tool_error(env):
    """A mistyped date must not leave a note attached to a night that does
    not exist."""
    result = await _tool(env.write, "append_session_note",
                         {"target_id": env.target, "date": "2024-05-12", "text": "wrong night"})
    assert result["isError"] is True
    assert "no session" in result["content"][0]["text"].lower()
    assert await _session_notes(env, date(2024, 5, 12)) is None

    result = await _tool(env.write, "append_session_note",
                         {"target_id": str(uuid.uuid4()), "date": str(D1), "text": "x"})
    assert result["isError"] is True
    assert "target not found" in result["content"][0]["text"].lower()

    result = await _tool(env.write, "append_target_note",
                         {"target_id": str(uuid.uuid4()), "text": "x"})
    assert result["isError"] is True
    assert "target not found" in result["content"][0]["text"].lower()


@pytest.mark.asyncio
async def test_append_stops_at_the_notes_ceiling_and_writes_nothing(env):
    from app.services.notes_append import NOTES_CEILING

    nearly_full = "x" * (NOTES_CEILING - 20)
    async with env.Session() as s:
        (await s.get(Target, TID)).notes = nearly_full
        await s.commit()
    await _tool_ok(env.write, "set_session_notes",
                   {"target_id": env.target, "date": str(D1), "notes": "y" * 20000})
    for _ in range(2):
        async with env.Session() as s:
            await s.execute(text(
                "UPDATE session_notes SET notes = notes || notes WHERE target_id = :t"
            ), {"t": TID})
            await s.commit()
    assert len(await _session_notes(env)) == 80000

    result = await _tool(env.write, "append_target_note",
                         {"target_id": env.target, "text": "one too many"})
    assert result["isError"] is True
    assert "full" in result["content"][0]["text"].lower()
    async with env.Session() as s:
        assert (await s.get(Target, TID)).notes == nearly_full

    result = await _tool(env.write, "append_session_note",
                         {"target_id": env.target, "date": str(D1), "text": "one too many"})
    assert result["isError"] is True
    assert len(await _session_notes(env)) == 80000


@pytest.mark.asyncio
async def test_append_is_recorded_without_the_note_text(env):
    await _tool_ok(env.write, "append_session_note",
                   {"target_id": env.target, "date": str(D1), "text": "secret seeing remark"})
    async with env.Session() as s:
        row = (await s.execute(text(
            "SELECT actor, details FROM activity_events "
            "WHERE event_type = 'mcp_tool_call' ORDER BY id DESC LIMIT 1"
        ))).one()
    assert row.actor == "mcp:claude-rw"
    assert row.details["tool"] == "append_session_note"
    assert row.details["target_id"] == env.target
    assert row.details["date"] == str(D1)
    assert row.details["chars"] == len("secret seeing remark")
    assert "seeing" not in json.dumps(row.details)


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
async def test_frames_by_night_sorted_show_the_sort_column(env):
    """`fields` did not ask for hfr, but the rows are ordered by it, so it is
    returned: an ordering the model cannot see would read as arbitrary."""
    out = await _tool_ok(env.read, "list_target_frames", {
        "target_id": env.target, "date": str(D1), "sort_by": "hfr",
        "sort_dir": "desc", "fields": ["session_date"],
    })
    assert out["total"] == 2
    assert out["items"] == [
        {"session_date": str(D1), "hfr": 3.0},
        {"session_date": str(D1), "hfr": 2.0},
    ]


@pytest.mark.asyncio
async def test_frames_by_filter_and_metric_range(env):
    out = await _tool_ok(env.read, "list_target_frames", {
        "target_id": env.target, "filter": "Ha", "metric": "hfr",
        "min_value": 3, "fields": ["session_date"],
    })
    assert out["total"] == 2
    assert [f["hfr"] for f in out["items"]] == [3.0, 4.0]  # capture order kept

    out = await _tool_ok(env.read, "list_target_frames",
                         {"target_id": env.target, "filter": "OIII"})
    assert out["total"] == 0 and out["items"] == []


@pytest.mark.asyncio
async def test_frames_reject_bad_sort_and_range_arguments(env):
    result = await _tool(env.read, "list_target_frames",
                         {"target_id": env.target, "sort_by": "file_path"})
    assert result["isError"] is True
    assert "sort_by" in result["content"][0]["text"]

    result = await _tool(env.read, "list_target_frames",
                         {"target_id": env.target, "min_value": 2})
    assert result["isError"] is True
    assert "metric" in result["content"][0]["text"]

    # The shape is right but the calendar has no such day: v1's 400, relayed.
    result = await _tool(env.read, "list_target_frames",
                         {"target_id": env.target, "date": "2024-02-31"})
    assert result["isError"] is True
    assert "YYYY-MM-DD" in result["content"][0]["text"]


@pytest.mark.asyncio
async def test_frames_by_night_range(env):
    out = await _tool_ok(env.read, "list_target_frames", {
        "target_id": env.target, "date_from": str(D2), "fields": ["session_date"],
    })
    assert out["total"] == 1 and out["items"] == [{"session_date": str(D2)}]

    out = await _tool_ok(env.read, "list_target_frames", {
        "target_id": env.target, "date_from": str(D1), "date_to": str(D1),
        "fields": ["session_date"],
    })
    assert out["total"] == 2

    out = await _tool_ok(env.read, "list_target_frames", {
        "target_id": env.target, "date_to": str(D2), "fields": ["session_date"],
    })
    assert out["total"] == 3


@pytest.mark.asyncio
async def test_frames_night_and_night_range_do_not_combine(env):
    result = await _tool(env.read, "list_target_frames", {
        "target_id": env.target, "date": str(D1), "date_from": str(D1),
    })
    assert result["isError"] is True
    assert "date_from" in result["content"][0]["text"]

    result = await _tool(env.read, "list_target_frames", {
        "target_id": env.target, "date": str(D1), "date_to": str(D2),
    })
    assert result["isError"] is True


@pytest.mark.asyncio
async def test_frames_pointing_is_opt_in_and_headers_stay_hidden(env):
    d3 = date(2024, 5, 12)
    async with env.Session() as s:
        for minute, headers, rotator in (
            (0, {"RA": 83.8221, "DEC": -5.3911, "SITELAT": "33.1"}, 90.0),
            (1, {"OBJCTRA": "05 35 17", "OBJCTDEC": "-05 23 28", "SITELAT": "33.1"}, 270.0),
            (2, {"SITELAT": "33.1", "SITELONG": "-96.8"}, None),
        ):
            s.add(Image(
                id=uuid.uuid4(), file_path=f"/data/{uuid.uuid4()}.fits",
                file_name="x.fits", image_type="LIGHT", raw_headers=headers,
                resolved_target_id=TID, session_date=d3,
                capture_date=datetime(2024, 5, 12, 21, minute, tzinfo=timezone.utc),
                exposure_time=300.0, filter_used="Ha", rotator_position=rotator,
            ))
        await s.commit()

    # Not in the default columns: a model asks for pointing when it needs it.
    default = await _tool_ok(env.read, "list_target_frames",
                             {"target_id": env.target, "date": str(d3)})
    assert all(not {"ra", "dec", "rotator_angle"} & set(f) for f in default["items"])

    out = await _tool_ok(env.read, "list_target_frames", {
        "target_id": env.target, "date": str(d3),
        "fields": ["ra", "dec", "rotator_angle"],
    })
    decimal, sexagesimal, bare = out["items"]
    assert decimal["ra"] == pytest.approx(83.8221)
    assert decimal["dec"] == pytest.approx(-5.3911)
    assert decimal["rotator_angle"] == 90.0
    assert sexagesimal["ra"] == pytest.approx((5 + 35 / 60 + 17 / 3600) * 15)
    assert sexagesimal["dec"] == pytest.approx(-(5 + 23 / 60 + 28 / 3600))
    assert sexagesimal["rotator_angle"] == 270.0
    # Nulls are dropped, so a frame with no pointing has none of the keys.
    assert bare == {}
    assert not _all_keys(out) & {"RA", "DEC", "OBJCTRA", "OBJCTDEC", "SITELAT", "SITELONG"}

    # The tool tells a model the pointing columns exist.
    schema = TOOLS["list_target_frames"].describe()["inputSchema"]
    assert "rotator_angle" in json.dumps(schema)


@pytest.mark.asyncio
async def test_list_targets_filtered_totals_cover_matching_frames(env):
    page = await _tool_ok(env.read, "list_targets")
    assert page["totals_scope"] == "all_frames"
    assert page["items"][0]["total_frames"] == 3

    page = await _tool_ok(env.read, "list_targets", {"filters": ["Ha"], "date_from": str(D2)})
    assert page["total"] == 1 and page["totals_scope"] == "matching_frames"
    assert page["items"][0]["total_frames"] == 1
    assert page["items"][0]["total_integration_seconds"] == 300.0

    page = await _tool_ok(env.read, "list_targets", {"filters": ["OIII"]})
    assert page["total"] == 0

    # Average HFR over the three frames is 3.0.
    page = await _tool_ok(env.read, "list_targets", {"avg_hfr_min": 2.5, "avg_hfr_max": 3.5})
    assert page["total"] == 1 and page["totals_scope"] == "all_frames"
    page = await _tool_ok(env.read, "list_targets", {"avg_hfr_max": 2.5, "camera": "ASI2600"})
    assert page["total"] == 0


@pytest.mark.asyncio
async def test_list_targets_cannot_filter_on_headers_or_custom_columns(env):
    """Raw FITS headers and custom columns are never returned, so a filter on
    them would be a way to read them out one yes/no answer at a time."""
    for name, value in (("fits_key", "OBSERVER"), ("custom_filters", "[]"), ("search", "M")):
        result = await _tool(env.read, "list_targets", {name: value})
        assert result["isError"] is True, name
        assert name in result["content"][0]["text"]

    schema = TOOLS["list_targets"].describe()["inputSchema"]["properties"]
    assert not any(p.startswith("fits_") or "custom" in p for p in schema)

    result = await _tool(env.read, "list_targets", {"object_types": ["Planet"]})
    assert result["isError"] is True
    result = await _tool(env.read, "list_targets", {"catalog": "messier"})
    assert result["isError"] is True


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


@pytest.mark.asyncio
async def test_list_equipment(env):
    """Unlike get_library_stats this reads the request session directly, so
    the seeded frames are what it counts."""
    usage = {"frame_count": 3, "integration_seconds": 900.0}
    assert await _tool_ok(env.read, "list_equipment") == {
        "cameras": [{"name": "ASI2600", "nights": 2, **usage}],
        "telescopes": [{"name": "Esprit 100", "nights": 2, **usage}],
        "filters": [{"name": "Ha", **usage}],
    }


@pytest.mark.asyncio
async def test_rig_stats(env):
    rigs = (await _tool_ok(env.read, "get_rig_stats"))["items"]
    # No guiding RMS on the seeded frames and no breakdown asked for: both
    # are dropped as nulls rather than sent.
    assert rigs == [{
        "telescope": "Esprit 100", "camera": "ASI2600", "frames": 3,
        "integration_seconds": 900.0, "nights": 2,
        "first_night": str(D1), "last_night": str(D2), "targets": 1,
        "median_hfr": 3.0, "median_fwhm_arcsec": 1.8, "fwhm_frame_count": 3,
        "median_eccentricity": 0.4,
    }]

    detailed = (await _tool_ok(env.read, "get_rig_stats", {
        "telescope": "Esprit 100", "camera": "ASI2600", "include_filters": True,
    }))["items"]
    assert detailed[0]["filters"] == [{
        "filter": "Ha", "frames": 3, "integration_seconds": 900.0,
        "median_hfr": 3.0, "median_fwhm_arcsec": 1.8, "median_eccentricity": 0.4,
    }]

    assert await _tool_ok(env.read, "get_rig_stats", {"camera": "No Such Camera"}) == {"items": []}

    result = await _tool(env.read, "get_rig_stats", {"scope": "Esprit 100"})
    assert result["isError"] is True
    assert "scope" in result["content"][0]["text"]


@pytest.mark.asyncio
async def test_list_nights_by_date_with_rigs(env):
    plain = (await _tool_ok(env.read, "list_nights", {"date_from": str(D1), "date_to": str(D1)}))["items"]
    # Without include_rigs there is no rigs key at all, not a null.
    assert plain == [{"date": str(D1), "integration_seconds": 600.0, "targets": 1, "frames": 2}]

    async with env.Session() as s:
        s.add(Image(
            id=uuid.uuid4(), file_path=f"/data/{uuid.uuid4()}.fits",
            file_name="x.fits", image_type="LIGHT", raw_headers={},
            resolved_target_id=TID, session_date=D1,
            capture_date=datetime(2024, 5, 10, 22, 0, tzinfo=timezone.utc),
            exposure_time=120.0, filter_used="L", camera="ASI533MC", telescope="RedCat 51",
        ))
        await s.commit()

    nights = (await _tool_ok(env.read, "list_nights", {
        "date_from": str(D1), "date_to": str(D1), "include_rigs": True,
    }))["items"]
    assert nights == [{
        "date": str(D1), "integration_seconds": 720.0, "targets": 1, "frames": 3,
        "rigs": [
            {"telescope": "Esprit 100", "camera": "ASI2600", "frames": 2,
             "integration_seconds": 600.0,
             "targets": [{"id": env.target, "name": "M 42", "frames": 2, "integration_seconds": 600.0}],
             "unresolved_frames": 0, "unresolved_integration_seconds": 0},
            {"telescope": "RedCat 51", "camera": "ASI533MC", "frames": 1,
             "integration_seconds": 120.0,
             "targets": [{"id": env.target, "name": "M 42", "frames": 1, "integration_seconds": 120.0}],
             "unresolved_frames": 0, "unresolved_integration_seconds": 0},
        ],
    }]
    rigs = nights[0]["rigs"]
    assert sum(g["frames"] for g in rigs) == nights[0]["frames"]
    assert sum(g["integration_seconds"] for g in rigs) == nights[0]["integration_seconds"]

    redcat = (await _tool_ok(env.read, "list_nights", {"year": 2024, "telescope": "RedCat 51"}))["items"]
    assert [(n["date"], n["frames"]) for n in redcat] == [(str(D1), 1)]

    result = await _tool(env.read, "list_nights", {"date_from": "10 May 2024"})
    assert result["isError"] is True


@pytest.mark.asyncio
async def test_rig_stats_descriptions_carry_the_unit_caveats():
    """A model comparing two rigs reads only the description, so the two
    things that make the comparison wrong have to be in it."""
    description = TOOLS["get_rig_stats"].description
    assert "pixels" in description and "plate scale" in description
    assert "fwhm_frame_count" in description


@pytest.mark.asyncio
async def test_target_integration(env):
    assert "get_target_integration" in {
        t["name"] for t in (await _rpc(env.read, "tools/list"))["result"]["tools"]
    }

    # HFR 2, 3 and 4: the inclusive cut keeps two. Unset cuts are dropped.
    data = await _tool_ok(env.read, "get_target_integration", {
        "target_id": env.target, "max_hfr": 3.0,
    })
    group = {
        "telescope": "Esprit 100", "camera": "ASI2600", "filter": "Ha",
        "frames": 3, "integration_seconds": 900.0,
        "usable_frames": 2, "usable_seconds": 600.0,
        "rejected_frames": 1, "rejected_seconds": 300.0,
        "unmeasured_frames": 0, "unmeasured_seconds": 0.0,
        "unmeasured_by_metric": {"hfr": 0},
    }
    assert data == {
        "target_id": env.target, "name": "M 42", "cuts": {"max_hfr": 3.0},
        **{k: v for k, v in group.items() if k not in ("telescope", "camera", "filter")},
        "groups": [group],
    }

    # One night; every frame has 500 stars, so min_stars=600 passes none.
    data = await _tool_ok(env.read, "get_target_integration", {
        "target_id": env.target, "date_from": str(D2), "date_to": str(D2), "min_stars": 600,
    })
    assert (data["frames"], data["usable_frames"], data["rejected_frames"], data["unmeasured_frames"]) == (1, 0, 1, 0)

    # No guiding RMS was seeded: unmeasured frames are never usable.
    data = await _tool_ok(env.read, "get_target_integration", {
        "target_id": env.target, "max_guiding_rms": 1.0,
    })
    assert (data["usable_frames"], data["rejected_frames"], data["unmeasured_frames"]) == (0, 0, 3)
    assert data["unmeasured_by_metric"] == {"guiding_rms": 3}

    result = await _tool(env.read, "get_target_integration", {"target_id": str(uuid.uuid4())})
    assert result["isError"] is True
    assert "not found" in result["content"][0]["text"].lower()


@pytest.mark.asyncio
async def test_target_integration_description_explains_the_per_rig_split():
    description = TOOLS["get_target_integration"].description
    assert "pixels" in description and "per rig" in description
    assert "list_target_frames" in description and "unmeasured" in description


@pytest.mark.asyncio
async def test_session_carries_guiding_when_a_guide_log_covers_the_night(env):
    from app.models.phd2 import Phd2Log, Phd2Session

    args = {"target_id": env.target, "date": str(D1)}
    assert "guiding" not in await _tool_ok(env.read, "get_session", args)

    # The guide-log tables are not in the fixture's DELETE list (other files
    # own them), so this one row is removed here; the session goes with it.
    log_path = "/phd2/test_mcp_guide_log.txt"
    drop = text("DELETE FROM phd2_logs WHERE file_path = :p")
    start = datetime(D1.year, D1.month, D1.day, 21, 0, tzinfo=timezone.utc)
    async with env.Session() as s:
        await s.execute(drop, {"p": log_path})
        log = Phd2Log(id=uuid.uuid4(), file_path=log_path)
        s.add(log)
        await s.flush()
        s.add(Phd2Session(
            log_id=log.id, started_at_local=start.replace(tzinfo=None),
            started_at_utc=start, session_date=D1, duration_s=3600.0,
            equipment_profile="rig-a-oag", telescope="Esprit 100", frame_count=1200,
            rms_ra_arcsec=0.5, rms_dec_arcsec=0.4, rms_total_arcsec=0.64,
            drop_count=3, dither_count=4, settle_median_s=5.5,
        ))
        await s.commit()
    try:
        detail = await _tool_ok(env.read, "get_session", args)
    finally:
        async with env.Session() as s:
            await s.execute(drop, {"p": log_path})
            await s.commit()

    guiding = detail["guiding"]
    assert guiding["session_count"] == 1 and guiding["frame_count"] == 1200
    assert guiding["rms_total_arcsec"] == pytest.approx(0.64)
    assert guiding["drop_count"] == 3 and guiding["dither_count"] == 4
    assert guiding["settle_median_s"] == 5.5
    assert "profiles" not in guiding and "rig-a-oag" not in json.dumps(detail)


@pytest.mark.asyncio
async def test_scan_status_carries_counters_and_the_last_scan(env):
    from contextlib import asynccontextmanager

    redis = AsyncMock()
    redis.hgetall = AsyncMock(return_value={
        "state": "complete", "total": "4", "completed": "3", "failed": "1",
        "new_files": "4", "phd2_found": "2", "phd2_ingested": "2",
        "completed_at": "1715380600",
    })
    redis.exists = AsyncMock(return_value=0)
    redis.get = AsyncMock(return_value=json.dumps({
        "completed_at": "2024-05-11T03:00:00Z", "files_ingested": 3,
        "targets_created": 0, "targets_updated": 1, "duplicates_found": 0,
        "unresolved_names": 0, "errors": 1,
    }))

    @asynccontextmanager
    async def _redis():
        yield redis

    with patch("app.api.v1.routes.async_redis", _redis):
        status = await _tool_ok(env.read, "get_scan_status")

    assert status["state"] == "complete" and status["running"] is False
    assert status["new_files"] == 4 and status["failed"] == 1
    assert status["phd2_found"] == 2 and status["phd2_ingested"] == 2
    assert status["last_scan"] == {
        "completed_at": "2024-05-11T03:00:00Z", "files_ingested": 3,
        "targets_updated": 1, "duplicates_found": 0, "unresolved_names": 0, "errors": 1,
    }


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
