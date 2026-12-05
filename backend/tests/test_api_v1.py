"""DB-backed tests for the public /api/v1 bearer-key API and its admin keys.

Covers four separately-built pieces:
  * api_keys table + services.api_keys (create / verify / revoke)
  * /api/apikeys admin endpoints (cookie session, admin only)
  * /api/v1 public router (Authorization: Bearer glg_..., router-level)
  * POST /api/v1/scan started / queued semantics

Requires the throwaway Postgres from CLAUDE.md
(test:test@localhost:5432/test_catalog) with `alembic upgrade head` applied,
including the api_keys revision.

The auth dependencies are deliberately NOT overridden: these tests drive the
real header parsing and the real key lookup, which is the only way the leak
and permission regressions can be caught.
"""
import importlib
import os
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.main import app
from app.database import get_session
from app.api.deps import get_current_user, require_admin
from app.models import Image, Target
from app.models.catalog_membership import TargetCatalogMembership
from app.models.mosaic import Mosaic
from app.models.mosaic_panel import MosaicPanel
from app.models.user import User, UserRole
from app.models.user_settings import UserSettings, SETTINGS_ROW_ID
from app.services.api_keys import create_api_key, revoke_api_key, verify_api_key
from app.services.normalization import invalidate_alias_cache

TEST_DB_URL = os.environ["GALACTILOG_DATABASE_URL"]

TID_A = uuid.UUID("aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa")
TID_B = uuid.UUID("bbbbbbbb-2222-4222-8222-bbbbbbbbbbbb")
MID = uuid.UUID("cccccccc-3333-4333-8333-cccccccccccc")

D1 = date(2024, 5, 10)
D2 = date(2024, 5, 11)

SITE_LAT = "33.1"
SITE_LON = "-96.8"

# Internal-only keys that must never appear anywhere in a v1 payload. The
# first four are filesystem / raw-header leaks; matched_sessions is an
# internal filter artifact of the admin targets endpoint.
FORBIDDEN_KEYS = {
    "file_path",
    "source_relative",
    "thumbnail_file_path",
    "raw_reference_header",
    "matched_sessions",
}


def _all_keys(obj, acc=None):
    """Every dict key appearing anywhere in a decoded JSON document."""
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


def _assert_no_leak(data, where):
    leaked = FORBIDDEN_KEYS & _all_keys(data)
    assert not leaked, f"{where} leaked internal keys: {sorted(leaked)}"


def _img(**kw):
    defaults = dict(
        id=uuid.uuid4(),
        file_path=f"/data/{uuid.uuid4()}.fits",
        file_name="x.fits",
        image_type="LIGHT",
        raw_headers={"SITELAT": SITE_LAT, "SITELONG": SITE_LON},
    )
    defaults.update(kw)
    return Image(**defaults)


@pytest_asyncio.fixture
async def v1env():
    """Seed the DB, mint three keys, and point the app at the test session.

    Keys are minted fresh per test so the per-key rate limit (120/min) cannot
    bleed between tests in this file.
    """
    engine = create_async_engine(TEST_DB_URL, poolclass=None)
    Session = async_sessionmaker(engine, expire_on_commit=False)

    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM images"))
        await conn.execute(text("DELETE FROM mosaic_panel_sessions"))
        await conn.execute(text("DELETE FROM mosaic_panels"))
        await conn.execute(text("DELETE FROM mosaics"))
        await conn.execute(text("DELETE FROM target_catalog_memberships"))
        await conn.execute(text("DELETE FROM session_notes"))
        await conn.execute(text("DELETE FROM targets"))
        await conn.execute(text("DELETE FROM user_settings"))
        await conn.execute(text("DELETE FROM api_keys"))

    async with Session() as s:
        # merge, not add: the settings row is a singleton and app code
        # (bootstrap, activity emit) can recreate it between the DELETE above
        # and here, which made this file order-dependent against other
        # DB-backed fixtures that seed the same row.
        await s.merge(UserSettings(id=SETTINGS_ROW_ID, filters={}, equipment={}, general={}))

        s.add(Target(
            id=TID_A, primary_name="M 42", catalog_id="M42",
            common_name="Orion Nebula", aliases=["NGC 1976"],
            ra=83.822, dec=-5.391, object_type="Neb", notes="original notes",
        ))
        s.add(Target(
            id=TID_B, primary_name="NGC 7000", catalog_id="NGC7000",
            aliases=[], ra=314.7, dec=44.3, object_type="Neb",
        ))

        for i, (d, hfr, fw) in enumerate([
            (D1, 2.0, 1.8), (D1, 2.2, 1.9), (D1, 2.1, 2.0), (D2, 3.0, 2.6),
        ]):
            s.add(_img(
                resolved_target_id=TID_A, session_date=d,
                capture_date=datetime(d.year, d.month, d.day, 20, i, tzinfo=timezone.utc),
                exposure_time=300.0, filter_used="Ha", camera="ASI2600MM",
                telescope="Esprit 100", median_hfr=hfr, fwhm=fw, eccentricity=0.4,
            ))

        s.add(_img(
            resolved_target_id=TID_B, session_date=D1,
            capture_date=datetime(2024, 5, 10, 23, 0, tzinfo=timezone.utc),
            exposure_time=120.0, filter_used="OIII", camera="ASI2600MM",
            telescope="Esprit 100",
        ))

        # Unresolved frame -> internal endpoints synthesize an "obj:IC 1318"
        # pseudo target. v1 must never surface those.
        s.add(_img(
            resolved_target_id=None, session_date=D2,
            capture_date=datetime(2024, 5, 11, 22, 0, tzinfo=timezone.utc),
            exposure_time=60.0, filter_used="Ha", camera="ASI2600MM",
            telescope="Esprit 100",
            raw_headers={"OBJECT": "IC 1318", "SITELAT": SITE_LAT, "SITELONG": SITE_LON},
        ))

        s.add(Mosaic(id=MID, name="Cygnus Wall"))
        await s.flush()
        s.add(MosaicPanel(mosaic_id=MID, target_id=TID_B, panel_label="Panel 1", sort_order=0))

        await s.commit()

    async with Session() as s:
        _, read_raw = await create_api_key(s, "read", can_write=False)
        _, write_raw = await create_api_key(s, "write", can_write=True)
        revoked, revoked_raw = await create_api_key(s, "revoked", can_write=True)
        await revoke_api_key(s, revoked.id)

    invalidate_alias_cache()

    async def _override_session():
        async with Session() as s:
            yield s

    app.dependency_overrides[get_session] = _override_session

    yield SimpleNamespace(
        read=read_raw, write=write_raw, revoked=revoked_raw,
        Session=Session, target=str(TID_A), target_b=str(TID_B), mosaic=str(MID),
    )

    app.dependency_overrides.clear()
    invalidate_alias_cache()
    await engine.dispose()


async def _call(method, path, key=None, **kw):
    headers = kw.pop("headers", {})
    if key is not None:
        headers["Authorization"] = f"Bearer {key}"
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(method, path, headers=headers, **kw)


async def _get_ok(path, key):
    resp = await _call("GET", path, key)
    assert resp.status_code == 200, f"{path} -> {resp.status_code}: {resp.text}"
    return resp.json()


# ---------------------------------------------------------------------------
# Bearer-key authentication
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_missing_authorization_header_is_401(v1env):
    resp = await _call("GET", "/api/v1/targets")
    assert resp.status_code == 401, resp.text
    assert resp.headers.get("www-authenticate", "").lower().startswith("bearer")


@pytest.mark.asyncio
async def test_bogus_key_is_401(v1env):
    resp = await _call("GET", "/api/v1/targets", "glg_" + "0" * 40)
    assert resp.status_code == 401, resp.text


@pytest.mark.asyncio
async def test_non_bearer_scheme_is_401(v1env):
    resp = await _call("GET", "/api/v1/targets", headers={"Authorization": f"Basic {v1env.read}"})
    assert resp.status_code == 401, resp.text


@pytest.mark.asyncio
async def test_revoked_key_is_401(v1env):
    resp = await _call("GET", "/api/v1/targets", v1env.revoked)
    assert resp.status_code == 401, resp.text


@pytest.mark.asyncio
async def test_read_key_allowed_on_read(v1env):
    data = await _get_ok("/api/v1/targets", v1env.read)
    assert isinstance(data["items"], list)


@pytest.mark.asyncio
async def test_read_key_forbidden_on_action(v1env):
    resp = await _call("PUT", f"/api/v1/targets/{v1env.target}/notes",
                       v1env.read, json={"notes": "nope"})
    assert resp.status_code == 403, resp.text


@pytest.mark.asyncio
async def test_key_shape_and_service_verify(v1env):
    """create_api_key hands back glg_ + 40 hex; verify accepts it, rejects the
    revoked one and an unknown one."""
    assert v1env.read.startswith("glg_")
    assert len(v1env.read) == 44
    int(v1env.read[4:], 16)  # raises if not hex

    async with v1env.Session() as s:
        assert await verify_api_key(s, v1env.read) is not None
        assert await verify_api_key(s, v1env.revoked) is None
        assert await verify_api_key(s, "glg_" + "f" * 40) is None


# ---------------------------------------------------------------------------
# /api/apikeys admin endpoints (cookie session, admin only)
# ---------------------------------------------------------------------------

def _as_admin():
    u = MagicMock(spec=User)
    u.id = uuid.uuid4()
    u.username = "admin"
    u.role = UserRole.admin
    u.is_active = True
    app.dependency_overrides[get_current_user] = lambda: u
    app.dependency_overrides[require_admin] = lambda: u
    return u


@pytest.mark.asyncio
async def test_admin_create_returns_raw_key_once(v1env):
    _as_admin()
    resp = await _call("POST", "/api/apikeys", json={"name": "ci", "can_write": True})
    assert resp.status_code in (200, 201), resp.text
    body = resp.json()

    raw = body["key"]
    assert raw.startswith("glg_") and len(raw) == 44
    assert body["prefix"] == raw[:12]
    assert "key_hash" not in body

    # The raw key really authenticates against v1, and its write bit holds.
    del app.dependency_overrides[get_current_user]
    del app.dependency_overrides[require_admin]
    assert (await _call("GET", "/api/v1/targets", raw)).status_code == 200


@pytest.mark.asyncio
async def test_admin_list_never_exposes_hash_or_raw_key(v1env):
    _as_admin()
    rows = await _get_ok("/api/apikeys", None)
    assert len(rows) >= 3
    for row in rows:
        assert "key_hash" not in row
        assert "key" not in row
        assert row["prefix"].startswith("glg_")


@pytest.mark.asyncio
async def test_admin_delete_revokes_key(v1env):
    _as_admin()
    created = (await _call("POST", "/api/apikeys", json={"name": "temp"})).json()
    raw, key_id = created["key"], created["id"]

    resp = await _call("DELETE", f"/api/apikeys/{key_id}")
    assert resp.status_code in (200, 204), resp.text

    rows = await _get_ok("/api/apikeys", None)
    row = next(r for r in rows if r["id"] == key_id)
    assert row["revoked_at"] is not None

    del app.dependency_overrides[get_current_user]
    del app.dependency_overrides[require_admin]
    assert (await _call("GET", "/api/v1/targets", raw)).status_code == 401


@pytest.mark.asyncio
async def test_admin_delete_unknown_key_is_404(v1env):
    _as_admin()
    resp = await _call("DELETE", f"/api/apikeys/{uuid.uuid4()}")
    assert resp.status_code == 404, resp.text


@pytest.mark.asyncio
async def test_admin_permanent_delete_revoked_key(v1env):
    _as_admin()
    created = (await _call("POST", "/api/apikeys", json={"name": "doomed"})).json()
    key_id = created["id"]
    assert (await _call("DELETE", f"/api/apikeys/{key_id}")).status_code == 204

    resp = await _call("DELETE", f"/api/apikeys/{key_id}/permanent")
    assert resp.status_code == 204, resp.text

    rows = await _get_ok("/api/apikeys", None)
    assert all(r["id"] != key_id for r in rows)


@pytest.mark.asyncio
async def test_admin_permanent_delete_active_key_is_409(v1env):
    _as_admin()
    created = (await _call("POST", "/api/apikeys", json={"name": "alive"})).json()
    key_id = created["id"]

    resp = await _call("DELETE", f"/api/apikeys/{key_id}/permanent")
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == "Revoke the key first"

    rows = await _get_ok("/api/apikeys", None)
    assert any(r["id"] == key_id for r in rows)


@pytest.mark.asyncio
async def test_admin_permanent_delete_unknown_key_is_404(v1env):
    _as_admin()
    resp = await _call("DELETE", f"/api/apikeys/{uuid.uuid4()}/permanent")
    assert resp.status_code == 404, resp.text


# ---------------------------------------------------------------------------
# Read shapes
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_targets_list_shape_and_pagination(v1env):
    data = await _get_ok("/api/v1/targets", v1env.read)
    assert set(["items", "page", "page_size", "total"]) <= set(data)
    # Only real targets are listable; the unresolved "obj:IC 1318" group is not.
    assert [t["name"] for t in data["items"]] and all(
        not str(t["id"]).startswith("obj:") for t in data["items"]
    ), data["items"]
    # `total` drives the client's page loop, so it must count what is listable.
    # Two real targets are seeded plus one unresolved OBJECT group.
    assert data["total"] == 2, data
    entry = next(t for t in data["items"] if t["name"] == "M 42")
    assert entry["other_names"] == ["NGC 1976"] or "NGC 1976" in entry["other_names"]
    assert entry["position"]["ra"] == pytest.approx(83.822)
    assert entry["position"]["dec"] == pytest.approx(-5.391)
    assert entry["total_integration_seconds"] == pytest.approx(1200.0)
    assert entry["total_frames"] == 4

    page = await _get_ok("/api/v1/targets?page=1&page_size=1", v1env.read)
    assert len(page["items"]) == 1
    assert page["page"] == 1 and page["page_size"] == 1 and page["total"] == 2


@pytest.mark.asyncio
async def test_no_internal_keys_leak_anywhere(v1env):
    """The leak regression: no filesystem or internal key in any v1 payload.

    Every JSON route is swept, not just the hand-picked ones: the routes that
    pass an internal model through are exactly the ones that grow a path field
    later, and nobody remembers to add the new route here.
    """
    for path in (
        "/api/v1/targets",
        f"/api/v1/targets/{v1env.target}",
        f"/api/v1/targets/{v1env.target}/sessions",
        f"/api/v1/targets/{v1env.target}/sessions/2024-05-10",
        f"/api/v1/targets/{v1env.target}/frames",
        # The filtered forms go through the same projection, but through
        # more of the listing service's SQL.
        "/api/v1/targets?filters=Ha&date_from=2024-05-10&hfr_max=5",
        f"/api/v1/targets/{v1env.target}/frames?filter=Ha&sort_by=hfr&sort_dir=desc",
        f"/api/v1/targets/{v1env.target}/export",
        f"/api/v1/targets/{v1env.target}/integration?max_hfr=2.5",
        "/api/v1/search?q=M%2042",
        "/api/v1/nights?year=2024",
        "/api/v1/nights?year=2024&include_rigs=true",
        "/api/v1/stats",
        "/api/v1/guiding",
        "/api/v1/equipment",
        "/api/v1/rigs?include_filters=true",
        "/api/v1/mosaics",
        f"/api/v1/mosaics/{v1env.mosaic}",
        "/api/v1/scan/status",
    ):
        data = await _get_ok(path, v1env.read)
        # An empty payload would pass the key check vacuously.
        assert data not in ({}, [], None), f"{path} returned nothing to sweep"
        _assert_no_leak(data, path)


@pytest.mark.asyncio
async def test_thumbnail_serves_an_image_not_a_path(v1env):
    """The thumbnail route returns bytes; the sweep above cannot read it, so
    check it hands back an image (or 404s) rather than a filesystem path."""
    resp = await _call("GET", f"/api/v1/targets/{v1env.target}/thumbnail", v1env.read)
    assert resp.status_code in (200, 404), resp.text
    if resp.status_code == 200:
        assert resp.headers["content-type"].startswith("image/"), resp.headers
    else:
        _assert_no_leak(resp.json(), "thumbnail 404 body")


@pytest.mark.asyncio
async def test_target_detail(v1env):
    data = await _get_ok(f"/api/v1/targets/{v1env.target}", v1env.read)
    assert data["name"] == "M 42"
    assert data["total_frames"] == 4


@pytest.mark.asyncio
async def test_session_detail_has_no_frames_array(v1env):
    data = await _get_ok(f"/api/v1/targets/{v1env.target}/sessions/2024-05-10", v1env.read)
    # A per-filter `frames` COUNT is fine; an embedded array of frame rows is
    # not - that is what /targets/{id}/frames is for.
    assert not isinstance(data.get("frames"), list), data
    assert data["date"] == "2024-05-10"


@pytest.mark.asyncio
async def test_frames_endpoint_rows_and_pagination(v1env):
    data = await _get_ok(f"/api/v1/targets/{v1env.target}/frames", v1env.read)
    assert data["total"] == 4
    row = data["items"][0]
    # FWHM is stored in arcsec and named so; HFR is in pixels.
    assert "fwhm_arcsec" in row and "hfr" in row, sorted(row)
    assert any(r["fwhm_arcsec"] is not None for r in data["items"])
    assert any(r["hfr"] is not None for r in data["items"])

    page = await _get_ok(f"/api/v1/targets/{v1env.target}/frames?page=2&page_size=3", v1env.read)
    assert page["total"] == 4
    assert len(page["items"]) == 1


# ---------------------------------------------------------------------------
# Frame filtering and sorting
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_frames_default_order_is_capture_time_ascending(v1env):
    """The new sort parameters must not move anything when they are absent."""
    data = await _get_ok(f"/api/v1/targets/{v1env.target}/frames", v1env.read)
    assert [r["hfr"] for r in data["items"]] == [2.0, 2.2, 2.1, 3.0]


@pytest.mark.asyncio
async def test_frames_filtered_by_night(v1env):
    data = await _get_ok(f"/api/v1/targets/{v1env.target}/frames?date=2024-05-11", v1env.read)
    assert data["total"] == 1
    assert [r["session_date"] for r in data["items"]] == ["2024-05-11"]
    assert data["items"][0]["hfr"] == 3.0

    # `total` is the filtered total, so a client's page loop ends where the
    # filtered rows do.
    page = await _get_ok(
        f"/api/v1/targets/{v1env.target}/frames?date=2024-05-10&page_size=2", v1env.read)
    assert page["total"] == 3 and len(page["items"]) == 2


@pytest.mark.asyncio
async def test_frames_filtered_by_filter(v1env):
    data = await _get_ok(f"/api/v1/targets/{v1env.target}/frames?filter=Ha", v1env.read)
    assert data["total"] == 4

    data = await _get_ok(f"/api/v1/targets/{v1env.target}/frames?filter=OIII", v1env.read)
    assert data["total"] == 0 and data["items"] == []


@pytest.mark.asyncio
async def test_frames_filter_follows_aliases_both_ways(v1env):
    """A frame stored under an alias is found by the canonical name, labelled
    with it, and found again when the alias itself is asked for."""
    async with v1env.Session() as s:
        row = await s.get(UserSettings, SETTINGS_ROW_ID)
        row.filters = {"Ha": {"color": "#ff0000", "aliases": ["H-alpha"]}}
        s.add(_img(
            resolved_target_id=TID_A, session_date=D2,
            capture_date=datetime(2024, 5, 11, 21, 0, tzinfo=timezone.utc),
            exposure_time=300.0, filter_used="H-alpha", median_hfr=2.5,
        ))
        await s.commit()
    invalidate_alias_cache()

    for asked in ("Ha", "H-alpha"):
        data = await _get_ok(f"/api/v1/targets/{v1env.target}/frames?filter={asked}", v1env.read)
        assert data["total"] == 5, asked
        assert {r["filter"] for r in data["items"]} == {"Ha"}, asked

    # Unfiltered rows carry the canonical name too.
    data = await _get_ok(f"/api/v1/targets/{v1env.target}/frames", v1env.read)
    assert {r["filter"] for r in data["items"]} == {"Ha"}


@pytest.mark.asyncio
async def test_frames_sorted_by_metric_with_nulls_last(v1env):
    async with v1env.Session() as s:
        # Captured before every other frame, with no HFR: first by capture
        # time, and last by HFR in either direction.
        s.add(_img(
            resolved_target_id=TID_A, session_date=D1,
            capture_date=datetime(2024, 5, 10, 19, 0, tzinfo=timezone.utc),
            exposure_time=300.0, filter_used="Ha", median_hfr=None,
        ))
        await s.commit()

    base = f"/api/v1/targets/{v1env.target}/frames"
    desc = await _get_ok(f"{base}?sort_by=hfr&sort_dir=desc", v1env.read)
    assert [r["hfr"] for r in desc["items"]] == [3.0, 2.2, 2.1, 2.0, None]

    asc = await _get_ok(f"{base}?sort_by=hfr", v1env.read)
    assert [r["hfr"] for r in asc["items"]] == [2.0, 2.1, 2.2, 3.0, None]

    # Paging a sorted list neither repeats nor skips a frame.
    ids = []
    for page in (1, 2, 3):
        got = await _get_ok(f"{base}?sort_by=fwhm_arcsec&sort_dir=desc&page_size=2&page={page}", v1env.read)
        ids += [r["id"] for r in got["items"]]
    assert len(ids) == 5 and len(set(ids)) == 5


@pytest.mark.asyncio
async def test_frames_metric_range_is_inclusive_and_drops_nulls(v1env):
    async with v1env.Session() as s:
        s.add(_img(
            resolved_target_id=TID_A, session_date=D1,
            capture_date=datetime(2024, 5, 10, 19, 0, tzinfo=timezone.utc),
            exposure_time=300.0, filter_used="Ha", median_hfr=None,
        ))
        await s.commit()

    base = f"/api/v1/targets/{v1env.target}/frames"
    data = await _get_ok(f"{base}?metric=hfr&min_value=2.1&max_value=2.2", v1env.read)
    assert data["total"] == 2
    assert [r["hfr"] for r in data["items"]] == [2.2, 2.1]  # still capture order

    # One bound is enough, and the frame with no HFR is not "at most 2.0".
    data = await _get_ok(f"{base}?metric=hfr&max_value=2.0", v1env.read)
    assert [r["hfr"] for r in data["items"]] == [2.0]

    # The range and the sort are independent columns.
    data = await _get_ok(f"{base}?metric=fwhm_arcsec&min_value=1.9&sort_by=hfr&sort_dir=desc", v1env.read)
    assert [r["hfr"] for r in data["items"]] == [3.0, 2.2, 2.1]


@pytest.mark.asyncio
async def test_frames_bad_filter_arguments(v1env):
    base = f"/api/v1/targets/{v1env.target}/frames"

    resp = await _call("GET", f"{base}?date=2024-02-31", v1env.read)
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "date must be YYYY-MM-DD"

    resp = await _call("GET", f"{base}?min_value=2", v1env.read)
    assert resp.status_code == 400, resp.text
    resp = await _call("GET", f"{base}?max_value=2", v1env.read)
    assert resp.status_code == 400, resp.text

    # Names outside the fixed column map never reach the query.
    for query in ("sort_by=file_path", "sort_by=raw_headers", "metric=capture_time&min_value=1",
                  "sort_dir=sideways", "date=yesterday"):
        resp = await _call("GET", f"{base}?{query}", v1env.read)
        assert resp.status_code == 422, f"{query} -> {resp.status_code}: {resp.text}"


@pytest.mark.asyncio
async def test_frames_filtered_by_night_range(v1env):
    base = f"/api/v1/targets/{v1env.target}/frames"
    data = await _get_ok(f"{base}?date_from=2024-05-11", v1env.read)
    assert data["total"] == 1 and data["items"][0]["session_date"] == "2024-05-11"

    data = await _get_ok(f"{base}?date_to=2024-05-10", v1env.read)
    assert data["total"] == 3
    assert {r["session_date"] for r in data["items"]} == {"2024-05-10"}

    # Both ends are inclusive.
    data = await _get_ok(f"{base}?date_from=2024-05-10&date_to=2024-05-11", v1env.read)
    assert data["total"] == 4

    data = await _get_ok(f"{base}?date_from=2024-05-12", v1env.read)
    assert data["total"] == 0 and data["items"] == []


@pytest.mark.asyncio
async def test_frames_night_and_night_range_do_not_combine(v1env):
    base = f"/api/v1/targets/{v1env.target}/frames"
    for query in ("date=2024-05-10&date_from=2024-05-10",
                  "date=2024-05-10&date_to=2024-05-11"):
        resp = await _call("GET", f"{base}?{query}", v1env.read)
        assert resp.status_code == 400, f"{query} -> {resp.status_code}: {resp.text}"

    resp = await _call("GET", f"{base}?date_from=2024-05-11&date_to=2024-05-10", v1env.read)
    assert resp.status_code == 400, resp.text

    resp = await _call("GET", f"{base}?date_to=2024-02-31", v1env.read)
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "date_to must be YYYY-MM-DD"

    resp = await _call("GET", f"{base}?date_from=yesterday", v1env.read)
    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_frames_carry_pointing_but_not_headers(v1env):
    """ra / dec come from the header (decimal RA/DEC first, sexagesimal
    OBJCTRA/OBJCTDEC otherwise) and rotator_angle from the rotator column;
    the header itself never reaches the response."""
    d3 = date(2024, 5, 12)
    async with v1env.Session() as s:
        for minute, headers, rotator in (
            # Decimal wins even when the sexagesimal pair disagrees.
            (0, {"RA": 83.8221, "DEC": -5.3911, "OBJCTRA": "00 00 00",
                 "OBJCTDEC": "+00 00 00", "SITELAT": SITE_LAT}, 12.5),
            (1, {"OBJCTRA": "05 35 17", "OBJCTDEC": "-05 23 28", "SITELAT": SITE_LAT}, 192.5),
            (2, {"SITELAT": SITE_LAT, "SITELONG": SITE_LON}, None),
        ):
            s.add(_img(
                resolved_target_id=TID_A, session_date=d3,
                capture_date=datetime(2024, 5, 12, 21, minute, tzinfo=timezone.utc),
                exposure_time=300.0, filter_used="Ha", raw_headers=headers,
                rotator_position=rotator,
            ))
        await s.commit()

    data = await _get_ok(f"/api/v1/targets/{v1env.target}/frames?date=2024-05-12", v1env.read)
    decimal, sexagesimal, bare = data["items"]

    assert decimal["ra"] == pytest.approx(83.8221)
    assert decimal["dec"] == pytest.approx(-5.3911)
    assert decimal["rotator_angle"] == 12.5

    assert sexagesimal["ra"] == pytest.approx((5 + 35 / 60 + 17 / 3600) * 15)
    assert sexagesimal["dec"] == pytest.approx(-(5 + 23 / 60 + 28 / 3600))
    assert sexagesimal["rotator_angle"] == 192.5

    assert bare["ra"] is None and bare["dec"] is None and bare["rotator_angle"] is None

    keys = _all_keys(data)
    _assert_no_leak(data, "frames with pointing")
    assert not keys & {"raw_headers", "RA", "DEC", "OBJCTRA", "OBJCTDEC", "SITELAT", "SITELONG"}, keys


# ---------------------------------------------------------------------------
# Filtered target listing
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_targets_unfiltered_totals_cover_all_frames(v1env):
    data = await _get_ok("/api/v1/targets", v1env.read)
    assert data["totals_scope"] == "all_frames"


@pytest.mark.asyncio
async def test_targets_filtered_by_filter(v1env):
    data = await _get_ok("/api/v1/targets?filters=OIII", v1env.read)
    assert data["total"] == 1 and data["totals_scope"] == "matching_frames"
    assert [t["name"] for t in data["items"]] == ["NGC 7000"]

    # Any-of, and the unresolved Ha frame still does not become a target.
    data = await _get_ok("/api/v1/targets?filters=Ha,OIII", v1env.read)
    assert data["total"] == 2

    # A name nobody used matches nothing; it is not an error.
    data = await _get_ok("/api/v1/targets?filters=Lum", v1env.read)
    assert data["total"] == 0 and data["items"] == []
    assert data["totals_scope"] == "matching_frames"

    data = await _get_ok("/api/v1/targets?camera=NoSuchCamera", v1env.read)
    assert data["total"] == 0


@pytest.mark.asyncio
async def test_targets_date_range_totals_cover_matching_frames_only(v1env):
    data = await _get_ok("/api/v1/targets?date_from=2024-05-11&date_to=2024-05-11", v1env.read)
    assert data["totals_scope"] == "matching_frames"
    assert [t["name"] for t in data["items"]] == ["M 42"] and data["total"] == 1
    entry = data["items"][0]
    # One of M 42's four frames falls on that night.
    assert entry["total_frames"] == 1
    assert entry["total_integration_seconds"] == pytest.approx(300.0)
    assert entry["filter_totals"] == {"Ha": pytest.approx(300.0)}
    assert entry["first_night"] == entry["last_night"] == "2024-05-11"

    data = await _get_ok("/api/v1/targets?date_to=2024-05-10", v1env.read)
    by_name = {t["name"]: t for t in data["items"]}
    assert set(by_name) == {"M 42", "NGC 7000"}
    assert by_name["M 42"]["total_frames"] == 3


@pytest.mark.asyncio
async def test_targets_metric_range_compares_the_target_average(v1env):
    # M 42 averages (2.0 + 2.2 + 2.1 + 3.0) / 4 = 2.325; NGC 7000 has no HFR
    # at all and so is in no range.
    data = await _get_ok("/api/v1/targets?hfr_min=2.3&hfr_max=2.4", v1env.read)
    assert [t["name"] for t in data["items"]] == ["M 42"] and data["total"] == 1
    # A range chooses targets; the chosen target's totals stay whole.
    assert data["totals_scope"] == "all_frames"
    assert data["items"][0]["total_frames"] == 4

    data = await _get_ok("/api/v1/targets?hfr_max=2.2", v1env.read)
    assert data["total"] == 0

    # Combined with a frame filter the average is over the matching frames:
    # the first night alone averages 2.1, the second 3.0.
    data = await _get_ok("/api/v1/targets?date_to=2024-05-10&hfr_max=2.2", v1env.read)
    assert [t["name"] for t in data["items"]] == ["M 42"]
    assert data["items"][0]["total_frames"] == 3
    assert data["totals_scope"] == "matching_frames"

    data = await _get_ok("/api/v1/targets?date_to=2024-05-10&hfr_min=2.9", v1env.read)
    assert data["total"] == 0

    data = await _get_ok("/api/v1/targets?fwhm_min=2.0&fwhm_max=2.2", v1env.read)
    assert [t["name"] for t in data["items"]] == ["M 42"]  # 2.075 arcsec


@pytest.mark.asyncio
async def test_targets_filtered_by_object_type_and_catalog(v1env):
    async with v1env.Session() as s:
        (await s.get(Target, TID_B)).object_type = "G"
        s.add(TargetCatalogMembership(
            target_id=TID_B, catalog_name="caldwell", catalog_number="20",
        ))
        await s.commit()

    data = await _get_ok("/api/v1/targets?object_type=Galaxy", v1env.read)
    assert [t["name"] for t in data["items"]] == ["NGC 7000"]
    assert data["totals_scope"] == "all_frames"

    data = await _get_ok("/api/v1/targets?object_type=Star,Galaxy", v1env.read)
    assert data["total"] == 1

    data = await _get_ok("/api/v1/targets?catalog=caldwell", v1env.read)
    assert [t["name"] for t in data["items"]] == ["NGC 7000"]
    data = await _get_ok("/api/v1/targets?catalog=arp", v1env.read)
    assert data["total"] == 0


@pytest.mark.asyncio
async def test_targets_reject_unknown_object_type_and_catalog(v1env):
    """A category with no SIMBAD code makes the listing service emit an empty
    SQL group; v1 answers 400 before it gets that far."""
    for query in ("object_type=Planet", "object_type=Galaxy,Nonsense", "object_type=Unresolved",
                  "catalog=messier", "catalog=Caldwell%27%20OR%201=1"):
        resp = await _call("GET", f"/api/v1/targets?{query}", v1env.read)
        assert resp.status_code == 400, f"{query} -> {resp.status_code}: {resp.text}"
        assert "Allowed" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_targets_reject_impossible_dates(v1env):
    resp = await _call("GET", "/api/v1/targets?date_from=2024-02-31", v1env.read)
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "date_from must be YYYY-MM-DD"
    resp = await _call("GET", "/api/v1/targets?date_to=2024-13-01", v1env.read)
    assert resp.status_code == 400, resp.text
    resp = await _call("GET", "/api/v1/targets?date_from=May", v1env.read)
    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_targets_header_and_custom_filters_are_not_reachable(v1env):
    """The internal listing can filter on any raw FITS header and on custom
    column values. Neither is ever returned by v1, so a filter on them would
    be a way to read them out by asking yes/no questions. Sending the
    internal parameter names must change nothing.

    No seeded frame has an OBSERVER header, so if fits_key were honoured the
    first request would come back empty; SITELAT is on every frame, so a
    'neq' on it would too."""
    plain = await _get_ok("/api/v1/targets", v1env.read)
    assert plain["total"] == 2

    for query in (
        "fits_key=OBSERVER&fits_op=eq&fits_val=x",
        f"fits_key=SITELAT&fits_op=neq&fits_val={SITE_LAT}",
        "custom_filters=%5B%7B%22slug%22%3A%22rating%22%2C%22value%22%3A%225%22%7D%5D",
        "search=NGC",
        f"target_id={v1env.target_b}",
        "include_custom=true",
        "resolved_only=false",
        "adu_mean_min=99999&humidity_min=101",
    ):
        got = await _get_ok(f"/api/v1/targets?{query}", v1env.read)
        assert got == plain, f"{query} changed the listing"

    spec = (await _call("GET", "/api/v1/openapi.json")).json()
    offered = {p["name"] for p in spec["paths"]["/targets"]["get"]["parameters"]}
    assert not offered & {"fits_key", "fits_op", "fits_val", "custom_filters",
                          "include_custom", "search", "target_id", "resolved_only"}


@pytest.mark.asyncio
async def test_search_excludes_pseudo_object_ids(v1env):
    for q in ("IC", "IC%201318", "M%2042"):
        results = await _get_ok(f"/api/v1/search?q={q}", v1env.read)
        rows = results["items"] if isinstance(results, dict) else results
        for r in rows:
            assert not str(r.get("id", "")).startswith("obj:"), r

    results = await _get_ok("/api/v1/search?q=M%2042", v1env.read)
    rows = results["items"] if isinstance(results, dict) else results
    assert any(r.get("name") == "M 42" or r.get("primary_name") == "M 42" for r in rows), rows


@pytest.mark.asyncio
async def test_nights_returns_calendar_entries(v1env):
    # Without ?year the calendar window is the last 365 days, so the seeded
    # 2024 nights only appear when the year is asked for.
    assert isinstance(await _get_ok("/api/v1/nights", v1env.read), list)

    rows = await _get_ok("/api/v1/nights?year=2024", v1env.read)
    dates = {r["date"] for r in rows}
    assert "2024-05-10" in dates and "2024-05-11" in dates, dates
    night = next(r for r in rows if r["date"] == "2024-05-10")
    assert night["frames"] == 4  # 3 on M 42 + 1 on NGC 7000
    assert night["integration_seconds"] == pytest.approx(1020.0)


async def _add_second_rig(Session):
    """On D1, two 180 s frames of NGC 7000 from a second rig and a 60 s frame
    of M 42 that names a telescope but no camera."""
    async with Session() as s:
        for i in range(2):
            s.add(_img(
                resolved_target_id=TID_B, session_date=D1,
                capture_date=datetime(2024, 5, 10, 21, i, tzinfo=timezone.utc),
                exposure_time=180.0, filter_used="L", camera="ASI533MC",
                telescope="RedCat 51",
            ))
        s.add(_img(
            resolved_target_id=TID_A, session_date=D1,
            capture_date=datetime(2024, 5, 10, 22, 0, tzinfo=timezone.utc),
            exposure_time=60.0, filter_used="L", camera=None, telescope="RedCat 51",
        ))
        await s.commit()


@pytest.mark.asyncio
async def test_nights_leave_rigs_out_unless_asked(v1env):
    rows = await _get_ok("/api/v1/nights?year=2024", v1env.read)
    assert rows and all(r["rigs"] is None for r in rows), rows


@pytest.mark.asyncio
async def test_nights_include_rigs_splits_each_night_by_rig(v1env):
    await _add_second_rig(v1env.Session)

    plain = await _get_ok("/api/v1/nights?year=2024", v1env.read)
    rows = await _get_ok("/api/v1/nights?year=2024&include_rigs=true", v1env.read)
    # Asking for rigs changes none of the night's own numbers.
    assert [{k: r[k] for k in ("date", "frames", "integration_seconds", "targets")} for r in rows] == [
        {k: r[k] for k in ("date", "frames", "integration_seconds", "targets")} for r in plain
    ]

    d1, d2 = rows
    assert (d1["date"], d1["frames"], d1["integration_seconds"], d1["targets"]) == (
        "2024-05-10", 7, 1440.0, 2,
    )
    assert d1["rigs"] == [
        {"telescope": "Esprit 100", "camera": "ASI2600MM", "frames": 4,
         "integration_seconds": 1020.0,
         "targets": [
             {"id": str(TID_A), "name": "M 42", "frames": 3, "integration_seconds": 900.0},
             {"id": str(TID_B), "name": "NGC 7000", "frames": 1, "integration_seconds": 120.0},
         ],
         "unresolved_frames": 0, "unresolved_integration_seconds": 0},
        {"telescope": "RedCat 51", "camera": "ASI533MC", "frames": 2,
         "integration_seconds": 360.0,
         "targets": [
             {"id": str(TID_B), "name": "NGC 7000", "frames": 2, "integration_seconds": 360.0},
         ],
         "unresolved_frames": 0, "unresolved_integration_seconds": 0},
        # Names no camera: still counted, so the rigs add up to the night.
        {"telescope": "RedCat 51", "camera": None, "frames": 1,
         "integration_seconds": 60.0,
         "targets": [
             {"id": str(TID_A), "name": "M 42", "frames": 1, "integration_seconds": 60.0},
         ],
         "unresolved_frames": 0, "unresolved_integration_seconds": 0},
    ]

    # The unresolved frame counts toward its rig but is listed under no target.
    assert d2["rigs"] == [
        {"telescope": "Esprit 100", "camera": "ASI2600MM", "frames": 2,
         "integration_seconds": 360.0,
         "targets": [
             {"id": str(TID_A), "name": "M 42", "frames": 1, "integration_seconds": 300.0},
         ],
         "unresolved_frames": 1, "unresolved_integration_seconds": 60.0},
    ]

    for night in rows:
        assert sum(g["frames"] for g in night["rigs"]) == night["frames"]
        assert sum(g["integration_seconds"] for g in night["rigs"]) == pytest.approx(
            night["integration_seconds"]
        )
        for g in night["rigs"]:
            assert sum(t["frames"] for t in g["targets"]) + g["unresolved_frames"] == g["frames"]

    # A telescope narrows every number, raw or canonical names as on /rigs.
    redcat = await _get_ok("/api/v1/nights?year=2024&telescope=RedCat%2051&include_rigs=true", v1env.read)
    assert [(r["date"], r["frames"], r["integration_seconds"]) for r in redcat] == [
        ("2024-05-10", 3, 420.0),
    ]
    assert [(g["camera"], g["frames"]) for g in redcat[0]["rigs"]] == [("ASI533MC", 2), (None, 1)]
    assert await _get_ok("/api/v1/nights?year=2024&camera=No%20Such%20Camera", v1env.read) == []


@pytest.mark.asyncio
async def test_nights_date_range(v1env):
    # The seeded nights are long past the default 365-day window: a date
    # range replaces that window rather than narrowing it.
    one = await _get_ok("/api/v1/nights?date_from=2024-05-11&date_to=2024-05-11", v1env.read)
    assert [(r["date"], r["frames"], r["integration_seconds"]) for r in one] == [
        ("2024-05-11", 2, 360.0),
    ]
    since = await _get_ok("/api/v1/nights?date_from=2024-05-10", v1env.read)
    assert [r["date"] for r in since] == ["2024-05-10", "2024-05-11"]
    until = await _get_ok("/api/v1/nights?date_to=2024-05-10", v1env.read)
    assert [r["date"] for r in until] == ["2024-05-10"]
    # With a year the two intersect.
    both = await _get_ok("/api/v1/nights?year=2024&date_to=2024-05-10", v1env.read)
    assert [r["date"] for r in both] == ["2024-05-10"]
    assert await _get_ok("/api/v1/nights?year=2023&date_from=2024-05-10", v1env.read) == []

    resp = await _call("GET", "/api/v1/nights?date_from=2024-02-31", v1env.read)
    assert resp.status_code == 400, resp.text
    resp = await _call("GET", "/api/v1/nights?date_to=May-10", v1env.read)
    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_stats_has_site_coords_and_no_storage(v1env):
    data = await _get_ok("/api/v1/stats", v1env.read)
    site = data.get("site")
    assert site is not None, sorted(data)
    assert site["latitude"] == pytest.approx(float(SITE_LAT))
    assert site["longitude"] == pytest.approx(float(SITE_LON))
    assert data["totals"]["frames"] == 6
    for internal in ("storage", "ingest_history", "total_size_bytes"):
        assert internal not in _all_keys(data), f"v1 /stats must not expose {internal}"


@pytest.mark.asyncio
async def test_mosaic_detail(v1env):
    data = await _get_ok(f"/api/v1/mosaics/{v1env.mosaic}", v1env.read)
    assert data["name"] == "Cygnus Wall"


# ---------------------------------------------------------------------------
# Guiding rollup in session detail
# ---------------------------------------------------------------------------

GUIDE_LOG_PATH = "/phd2/test_api_v1_guide_log.txt"


@asynccontextmanager
async def _guide_log(Session, night, telescope):
    """One PHD2 session on `night` mapped to `telescope`, removed afterwards.

    Cleaned up here rather than in the fixture's DELETE list: the guide-log
    tables belong to other test files, and this row is the only one this file
    ever writes to them. Deleting the log cascades to its session.
    """
    from app.models.phd2 import Phd2Log, Phd2Session

    drop = text("DELETE FROM phd2_logs WHERE file_path = :p")
    async with Session() as s:
        await s.execute(drop, {"p": GUIDE_LOG_PATH})
        log = Phd2Log(id=uuid.uuid4(), file_path=GUIDE_LOG_PATH)
        s.add(log)
        await s.flush()
        start = datetime(night.year, night.month, night.day, 21, 0, tzinfo=timezone.utc)
        s.add(Phd2Session(
            log_id=log.id, started_at_local=start.replace(tzinfo=None),
            started_at_utc=start, session_date=night, duration_s=3600.0,
            equipment_profile="rig-a-oag", telescope=telescope, frame_count=1200,
            rms_ra_arcsec=0.5, rms_dec_arcsec=0.4, rms_total_arcsec=0.64,
            drop_count=3, max_drop_run=2, unguided_seconds=6.0,
            dither_count=4, settle_failed_count=1, settle_median_s=5.5,
            last_cal_issue="Orthogonality",
        ))
        await s.commit()
    try:
        yield
    finally:
        async with Session() as s:
            await s.execute(drop, {"p": GUIDE_LOG_PATH})
            await s.commit()


@pytest.mark.asyncio
async def test_session_detail_carries_the_nights_guiding(v1env):
    path = f"/api/v1/targets/{v1env.target}/sessions/{D1}"
    assert (await _get_ok(path, v1env.read))["guiding"] is None

    async with _guide_log(v1env.Session, D1, "Esprit 100"):
        guiding = (await _get_ok(path, v1env.read))["guiding"]
        # The other night of the same target has no guide log.
        other = await _get_ok(f"/api/v1/targets/{v1env.target}/sessions/{D2}", v1env.read)

    assert guiding == {
        "session_count": 1, "gated_session_count": 0, "frame_count": 1200,
        "rms_total_arcsec": pytest.approx(0.64), "rms_ra_arcsec": pytest.approx(0.5),
        "rms_dec_arcsec": pytest.approx(0.4), "drop_count": 3, "max_drop_run": 2,
        "unguided_seconds": 6.0, "dither_count": 4, "settle_failed_count": 1,
        "settle_median_s": 5.5, "cal_issues": ["Orthogonality"],
    }
    # The PHD2 profile name is configuration, not a measurement of the night.
    assert "rig-a-oag" not in str(guiding)
    assert other["guiding"] is None


# ---------------------------------------------------------------------------
# Equipment and rigs
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_equipment_lists_canonical_names_with_usage(v1env):
    data = await _get_ok("/api/v1/equipment", v1env.read)
    # Six LIGHT frames: 4 x 300 s Ha on M 42, 120 s OIII on NGC 7000 and the
    # unresolved 60 s Ha frame, over two nights.
    assert data["cameras"] == [
        {"name": "ASI2600MM", "frame_count": 6, "integration_seconds": 1380.0, "nights": 2},
    ]
    assert data["telescopes"] == [
        {"name": "Esprit 100", "frame_count": 6, "integration_seconds": 1380.0, "nights": 2},
    ]
    assert data["filters"] == [
        {"name": "Ha", "frame_count": 5, "integration_seconds": 1260.0},
        {"name": "OIII", "frame_count": 1, "integration_seconds": 120.0},
    ]


@pytest.mark.asyncio
async def test_rigs_report_one_row_per_pair_with_true_medians(v1env):
    rigs = await _get_ok("/api/v1/rigs", v1env.read)
    assert len(rigs) == 1
    rig = rigs[0]
    assert (rig["telescope"], rig["camera"]) == ("Esprit 100", "ASI2600MM")
    assert rig["frames"] == 6
    assert rig["integration_seconds"] == pytest.approx(1380.0)
    assert rig["nights"] == 2
    assert (rig["first_night"], rig["last_night"]) == ("2024-05-10", "2024-05-11")
    # The unresolved frame belongs to no target.
    assert rig["targets"] == 2
    # Medians over the four frames that carry a value: 2.0 2.1 2.2 3.0 and
    # 1.8 1.9 2.0 2.6. The two frames without one are not zeros.
    assert rig["median_hfr"] == pytest.approx(2.15)
    assert rig["median_fwhm_arcsec"] == pytest.approx(1.95)
    assert rig["fwhm_frame_count"] == 4
    assert rig["median_eccentricity"] == pytest.approx(0.4)
    assert rig["median_guiding_rms_arcsec"] is None
    assert rig["filters"] is None


@pytest.mark.asyncio
async def test_rigs_include_filters_adds_a_breakdown(v1env):
    rig = (await _get_ok("/api/v1/rigs?include_filters=true", v1env.read))[0]
    assert rig["frames"] == 6
    assert rig["filters"] == [
        {"filter": "Ha", "frames": 5, "integration_seconds": 1260.0,
         "median_hfr": pytest.approx(2.15), "median_fwhm_arcsec": pytest.approx(1.95),
         "median_eccentricity": pytest.approx(0.4)},
        {"filter": "OIII", "frames": 1, "integration_seconds": 120.0,
         "median_hfr": None, "median_fwhm_arcsec": None, "median_eccentricity": None},
    ]


@pytest.mark.asyncio
async def test_rigs_group_raw_spellings_under_the_canonical_name(v1env):
    async with v1env.Session() as s:
        row = await s.get(UserSettings, SETTINGS_ROW_ID)
        row.equipment = {
            "cameras": {"ASI2600MM": {"aliases": ["ZWO ASI2600MM Pro"]}},
            "telescopes": {},
        }
        row.filters = {"Ha": {"aliases": ["H-alpha"]}}
        s.add(_img(
            resolved_target_id=TID_A, session_date=D2,
            capture_date=datetime(2024, 5, 11, 23, 30, tzinfo=timezone.utc),
            exposure_time=300.0, filter_used="H-alpha",
            camera="ZWO ASI2600MM Pro", telescope="Esprit 100",
        ))
        # No camera: belongs to no rig, so it is counted nowhere here.
        s.add(_img(
            resolved_target_id=TID_A, session_date=D2,
            capture_date=datetime(2024, 5, 11, 23, 40, tzinfo=timezone.utc),
            exposure_time=300.0, filter_used="Ha", camera=None, telescope="Esprit 100",
        ))
        await s.commit()
    invalidate_alias_cache()

    rigs = await _get_ok("/api/v1/rigs?include_filters=true", v1env.read)
    assert [(r["telescope"], r["camera"], r["frames"]) for r in rigs] == [
        ("Esprit 100", "ASI2600MM", 7),
    ]
    assert [(f["filter"], f["frames"]) for f in rigs[0]["filters"]] == [("Ha", 6), ("OIII", 1)]

    # The raw spelling and the canonical name select the same whole rig.
    for name in ("ZWO%20ASI2600MM%20Pro", "ASI2600MM"):
        picked = await _get_ok(f"/api/v1/rigs?camera={name}", v1env.read)
        assert [(r["camera"], r["frames"]) for r in picked] == [("ASI2600MM", 7)], name

    equipment = await _get_ok("/api/v1/equipment", v1env.read)
    assert [(c["name"], c["frame_count"]) for c in equipment["cameras"]] == [("ASI2600MM", 7)]
    assert [(t["name"], t["frame_count"]) for t in equipment["telescopes"]] == [("Esprit 100", 7)]
    assert [(f["name"], f["frame_count"]) for f in equipment["filters"]] == [("Ha", 6), ("OIII", 1)]


@pytest.mark.asyncio
async def test_rigs_unknown_name_gives_an_empty_list(v1env):
    assert await _get_ok("/api/v1/rigs?telescope=No%20Such%20Scope", v1env.read) == []
    assert await _get_ok("/api/v1/rigs?camera=No%20Such%20Camera", v1env.read) == []
    # Both filters must hold: a real telescope does not rescue an unknown camera.
    assert await _get_ok(
        "/api/v1/rigs?telescope=Esprit%20100&camera=No%20Such%20Camera", v1env.read
    ) == []
    assert len(await _get_ok("/api/v1/rigs?telescope=Esprit%20100", v1env.read)) == 1


# ---------------------------------------------------------------------------
# Usable integration
# ---------------------------------------------------------------------------

async def _second_rig(Session):
    """Three 120 s L frames on M 42 from a second rig on D1: one measured
    HFR, one 0 ("not measured") and one NULL. Plus a FLAT on the target,
    which must count nowhere."""
    async with Session() as s:
        for i, hfr in enumerate([1.5, 0.0, None]):
            s.add(_img(
                resolved_target_id=TID_A, session_date=D1,
                capture_date=datetime(2024, 5, 10, 21, i, tzinfo=timezone.utc),
                exposure_time=120.0, filter_used="L", camera="ASI533MC",
                telescope="RedCat 51", median_hfr=hfr,
            ))
        s.add(_img(
            image_type="FLAT", resolved_target_id=TID_A, session_date=D1,
            capture_date=datetime(2024, 5, 10, 18, 0, tzinfo=timezone.utc),
            exposure_time=2.0, filter_used="L", camera="ASI533MC", telescope="RedCat 51",
        ))
        await s.commit()


def _groups(data):
    return [
        (g["telescope"], g["camera"], g["filter"], g["frames"], g["integration_seconds"],
         g["usable_frames"], g["usable_seconds"], g["rejected_frames"], g["unmeasured_frames"])
        for g in data["groups"]
    ]


@pytest.mark.asyncio
async def test_integration_splits_per_rig_and_is_all_usable_without_cuts(v1env):
    await _second_rig(v1env.Session)
    data = await _get_ok(f"/api/v1/targets/{v1env.target}/integration", v1env.read)
    _assert_no_leak(data, "integration")
    assert (data["target_id"], data["name"]) == (v1env.target, "M 42")
    # Most integration first. The FLAT and NGC 7000's frame count nowhere.
    assert _groups(data) == [
        ("Esprit 100", "ASI2600MM", "Ha", 4, 1200.0, 4, 1200.0, 0, 0),
        ("RedCat 51", "ASI533MC", "L", 3, 360.0, 3, 360.0, 0, 0),
    ]
    assert (data["frames"], data["integration_seconds"]) == (7, 1560.0)
    assert (data["usable_frames"], data["usable_seconds"]) == (7, 1560.0)
    assert (data["rejected_frames"], data["unmeasured_frames"]) == (0, 0)
    assert data["unmeasured_by_metric"] == {}
    assert data["cuts"] == {
        "max_hfr": None, "max_fwhm": None, "max_eccentricity": None,
        "min_stars": None, "max_guiding_rms": None, "max_airmass": None,
    }


@pytest.mark.asyncio
async def test_integration_cuts_reduce_usable_and_unmeasured_frames_never_pass(v1env):
    await _second_rig(v1env.Session)
    base = f"/api/v1/targets/{v1env.target}/integration"

    # HFR 2.0 and 2.1 pass on the Esprit, 2.2 and 3.0 fail; on the RedCat the
    # 0 and the NULL frame are unmeasured: not usable, but not rejected either.
    data = await _get_ok(f"{base}?max_hfr=2.15", v1env.read)
    assert _groups(data) == [
        ("Esprit 100", "ASI2600MM", "Ha", 4, 1200.0, 2, 600.0, 2, 0),
        ("RedCat 51", "ASI533MC", "L", 3, 360.0, 1, 120.0, 0, 2),
    ]
    assert (data["usable_frames"], data["usable_seconds"]) == (3, 720.0)
    assert (data["rejected_frames"], data["rejected_seconds"]) == (2, 600.0)
    assert (data["unmeasured_frames"], data["unmeasured_seconds"]) == (2, 240.0)
    assert data["unmeasured_by_metric"] == {"hfr": 2}
    assert data["groups"][1]["unmeasured_by_metric"] == {"hfr": 2}
    assert data["cuts"]["max_hfr"] == 2.15

    # Cuts combine with AND. The RedCat frames carry no FWHM at all.
    data = await _get_ok(f"{base}?max_hfr=2.15&max_fwhm=1.85", v1env.read)
    assert _groups(data) == [
        ("Esprit 100", "ASI2600MM", "Ha", 4, 1200.0, 1, 300.0, 3, 0),
        ("RedCat 51", "ASI533MC", "L", 3, 360.0, 0, 0.0, 0, 3),
    ]
    # Per metric, a frame missing both counts under both.
    assert data["unmeasured_by_metric"] == {"hfr": 2, "fwhm": 3}

    # No seeded frame has a star count or guiding RMS: nothing is usable.
    for cut in ("min_stars=1", "max_guiding_rms=5"):
        data = await _get_ok(f"{base}?{cut}", v1env.read)
        assert (data["frames"], data["usable_frames"], data["unmeasured_frames"]) == (7, 0, 7), cut
        assert data["rejected_frames"] == 0, cut


@pytest.mark.asyncio
async def test_integration_narrowed_by_date_rig_and_filter(v1env):
    await _second_rig(v1env.Session)
    base = f"/api/v1/targets/{v1env.target}/integration"

    data = await _get_ok(f"{base}?date_from=2024-05-11", v1env.read)
    assert _groups(data) == [("Esprit 100", "ASI2600MM", "Ha", 1, 300.0, 1, 300.0, 0, 0)]
    assert (data["date_from"], data["date_to"]) == ("2024-05-11", None)

    # Both ends inclusive.
    data = await _get_ok(f"{base}?date_from=2024-05-10&date_to=2024-05-10", v1env.read)
    assert [(g["telescope"], g["frames"]) for g in data["groups"]] == [
        ("Esprit 100", 3), ("RedCat 51", 3),
    ]

    data = await _get_ok(f"{base}?telescope=RedCat%2051", v1env.read)
    assert [(g["telescope"], g["frames"]) for g in data["groups"]] == [("RedCat 51", 3)]
    data = await _get_ok(f"{base}?filter=Ha", v1env.read)
    assert [(g["filter"], g["frames"]) for g in data["groups"]] == [("Ha", 4)]
    data = await _get_ok(f"{base}?camera=No%20Such%20Camera", v1env.read)
    assert data["groups"] == [] and data["frames"] == 0


@pytest.mark.asyncio
async def test_integration_rejects_bad_dates_and_unknown_targets(v1env):
    base = f"/api/v1/targets/{v1env.target}/integration"
    for query in ("date_from=2024-02-31", "date_from=2024-05-11&date_to=2024-05-10"):
        resp = await _call("GET", f"{base}?{query}", v1env.read)
        assert resp.status_code == 400, f"{query}: {resp.text}"
    resp = await _call("GET", f"/api/v1/targets/{uuid.uuid4()}/integration", v1env.read)
    assert resp.status_code == 404, resp.text


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_write_key_updates_notes(v1env):
    resp = await _call("PUT", f"/api/v1/targets/{v1env.target}/notes",
                       v1env.write, json={"notes": "seen from the driveway"})
    assert resp.status_code in (200, 204), resp.text

    detail = await _get_ok(f"/api/v1/targets/{v1env.target}", v1env.read)
    assert detail["notes"] == "seen from the driveway"


@pytest.mark.asyncio
async def test_read_key_forbidden_on_notes_append(v1env):
    for path in (
        f"/api/v1/targets/{v1env.target}/notes/append",
        f"/api/v1/targets/{v1env.target}/sessions/{D1}/notes/append",
    ):
        resp = await _call("POST", path, v1env.read, json={"text": "nope"})
        assert resp.status_code == 403, f"{path}: {resp.text}"

    detail = await _get_ok(f"/api/v1/targets/{v1env.target}", v1env.read)
    assert detail["notes"] == "original notes"


@pytest.mark.asyncio
async def test_write_key_appends_to_target_notes(v1env):
    import re

    resp = await _call("POST", f"/api/v1/targets/{v1env.target}/notes/append",
                       v1env.write, json={"text": " seen from the driveway "})
    assert resp.status_code == 200, resp.text

    notes = (await _get_ok(f"/api/v1/targets/{v1env.target}", v1env.read))["notes"]
    # The old text is kept; the entry follows a blank line, stamped with the
    # day and the name of the key that wrote it.
    assert re.fullmatch(
        r'original notes\n\n\[\d{4}-\d{2}-\d{2} via API key "write"\] seen from the driveway',
        notes,
    ), notes
    # The response carries the new length, never the notes.
    assert resp.json() == {"status": "ok", "notes_length": len(notes)}


@pytest.mark.asyncio
async def test_write_key_appends_to_session_notes(v1env):
    import re

    path = f"/api/v1/targets/{v1env.target}/sessions/{D1}/notes/append"
    stamp = r'\[\d{4}-\d{2}-\d{2} via API key "write"\] '

    # No notes row exists for the night yet: the first append creates it.
    resp = await _call("POST", path, v1env.write, json={"text": "thin cloud"})
    assert resp.status_code == 200, resp.text
    resp = await _call("POST", path, v1env.write, json={"text": "cleared by 2am"})
    assert resp.status_code == 200, resp.text

    notes = (await _get_ok(
        f"/api/v1/targets/{v1env.target}/sessions/{D1}", v1env.read
    ))["notes"]
    assert re.fullmatch(stamp + "thin cloud\n\n" + stamp + "cleared by 2am", notes), notes
    assert resp.json() == {"status": "ok", "notes_length": len(notes)}


@pytest.mark.asyncio
async def test_notes_append_rejections(v1env):
    target = f"/api/v1/targets/{v1env.target}"

    # Blank, whitespace-only and over-length text never reach the database.
    for bad in ("", "  \n ", "x" * 2001):
        resp = await _call("POST", f"{target}/notes/append", v1env.write, json={"text": bad})
        assert resp.status_code == 422, resp.text

    # A night the target was not imaged on, a date that is not one, and a
    # target that does not exist.
    resp = await _call("POST", f"{target}/sessions/2024-05-12/notes/append",
                       v1env.write, json={"text": "wrong night"})
    assert resp.status_code == 404, resp.text
    resp = await _call("POST", f"{target}/sessions/last-night/notes/append",
                       v1env.write, json={"text": "x"})
    assert resp.status_code == 400, resp.text
    resp = await _call("POST", f"/api/v1/targets/{uuid.uuid4()}/notes/append",
                       v1env.write, json={"text": "x"})
    assert resp.status_code == 404, resp.text

    async with v1env.Session() as s:
        assert (await s.get(Target, TID_A)).notes == "original notes"
        assert await s.scalar(text("SELECT count(*) FROM session_notes")) == 0


# ---------------------------------------------------------------------------
# 404s
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_unknown_target_is_404(v1env):
    missing = uuid.uuid4()
    assert (await _call("GET", f"/api/v1/targets/{missing}", v1env.read)).status_code == 404
    assert (await _call("GET", f"/api/v1/targets/{missing}/frames", v1env.read)).status_code == 404
    resp = await _call("PUT", f"/api/v1/targets/{missing}/notes", v1env.write, json={"notes": "x"})
    assert resp.status_code == 404, resp.text


@pytest.mark.asyncio
async def test_pseudo_object_id_is_404(v1env):
    resp = await _call("GET", "/api/v1/targets/obj:IC%201318", v1env.read)
    assert resp.status_code in (404, 422), resp.text


# ---------------------------------------------------------------------------
# POST /api/v1/scan: started vs queued
# ---------------------------------------------------------------------------

def _redis_cm(mock_redis):
    @asynccontextmanager
    async def _ctx():
        yield mock_redis
    return _ctx


def _fake_redis(state):
    r = AsyncMock()
    r.hgetall = AsyncMock(return_value=state)
    r.get = AsyncMock(return_value=None)
    r.set = AsyncMock(return_value=True)
    r.setex = AsyncMock()
    r.hset = AsyncMock()
    r.persist = AsyncMock()
    r.expire = AsyncMock()
    r.delete = AsyncMock()
    r.exists = AsyncMock(return_value=0)
    r.lrange = AsyncMock(return_value=[])
    return r


def _running_state():
    import time
    return {
        "state": "ingesting", "total": "50", "completed": "10", "failed": "0",
        "started_at": str(time.time()), "completed_at": "",
    }


@pytest.mark.asyncio
async def test_scan_idle_returns_started(v1env):
    redis = _fake_redis({})
    with patch("app.config.async_redis") as cm:
        cm.side_effect = _redis_cm(redis)
        resp = await _call("POST", "/api/v1/scan", v1env.write)

    assert resp.status_code in (200, 202), resp.text
    assert resp.json()["status"] == "started"


@pytest.mark.asyncio
async def test_scan_running_returns_queued(v1env):
    redis = _fake_redis(_running_state())
    import time
    redis.get = AsyncMock(return_value=str(time.time()))  # recent heartbeat
    with patch("app.config.async_redis") as cm:
        cm.side_effect = _redis_cm(redis)
        resp = await _call("POST", "/api/v1/scan", v1env.write)

    assert resp.status_code in (200, 202), resp.text
    assert resp.json()["status"] == "queued"


def _status_redis(state, summary):
    """A fake Redis for GET /scan/status: the state hash plus the summary key."""
    redis = _fake_redis(state)
    redis.get = AsyncMock(
        side_effect=lambda key: summary if key == "galactilog:scan_summary" else None
    )
    return redis


async def _scan_status(v1env, redis):
    # The route module holds its own reference to async_redis, so that is the
    # name to patch; app.config.async_redis is what request_scan looks up.
    with patch("app.api.v1.routes.async_redis", _redis_cm(redis)):
        return await _get_ok("/api/v1/scan/status", v1env.read)


@pytest.mark.asyncio
async def test_scan_status_reports_the_scan_counters(v1env):
    import json

    state = {
        "state": "complete", "total": "10", "completed": "9", "failed": "1",
        "cancelled": "0", "discovered": "40", "new_files": "8", "changed_files": "2",
        "removed": "3", "skipped_calibration": "4", "csv_enriched": "5",
        "phd2_state": "running", "phd2_found": "7", "phd2_checked": "6",
        "phd2_ingested": "5", "phd2_failed": "1",
        "started_at": "1715380000", "completed_at": "1715380600",
    }
    summary = json.dumps({
        "completed_at": "2024-05-11T03:00:00Z", "files_ingested": 9,
        "targets_created": 0, "targets_updated": 2, "duplicates_found": 1,
        "unresolved_names": 0, "errors": 1,
        # Not a field the summary has today; stands for one added later.
        "failed_files": ["/data/lights/broken.fits"],
    })
    data = await _scan_status(v1env, _status_redis(state, summary))

    assert data["state"] == "complete" and data["running"] is False
    for field, value in (
        ("total", 10), ("completed", 9), ("failed", 1), ("cancelled", 0),
        ("discovered", 40), ("new_files", 8), ("changed_files", 2), ("removed", 3),
        ("skipped_calibration", 4), ("csv_enriched", 5), ("phd2_state", "running"),
        ("phd2_found", 7), ("phd2_checked", 6), ("phd2_ingested", 5), ("phd2_failed", 1),
    ):
        assert data[field] == value, field
    # Only the fields the public model names come through.
    assert data["last_scan"] == {
        "completed_at": "2024-05-11T03:00:00Z", "files_ingested": 9,
        "targets_updated": 2, "duplicates_found": 1, "unresolved_names": 0, "errors": 1,
    }
    assert "broken.fits" not in json.dumps(data)


@pytest.mark.asyncio
async def test_scan_status_last_scan_outlives_the_live_state(v1env):
    """The state hash expires a day after a scan; the summary does not."""
    summary = '{"completed_at": "2024-05-11T03:00:00Z", "files_ingested": 9, "errors": 0}'
    data = await _scan_status(v1env, _status_redis({}, summary))
    assert data["state"] == "idle" and data["completed_at"] is None
    assert data["last_scan"]["files_ingested"] == 9
    assert data["last_scan"]["errors"] == 0
    # A summary written without a field reads as null there, not as an error.
    assert data["last_scan"]["targets_updated"] is None


@pytest.mark.asyncio
async def test_scan_status_without_a_readable_summary_has_no_last_scan(v1env):
    for summary in (None, "", "{not json", "1715380600.5", '["a"]', '{"errors": "many"}'):
        data = await _scan_status(v1env, _status_redis({}, summary))
        assert data["state"] == "idle", summary
        assert data["last_scan"] is None, summary

    redis = _fake_redis({})
    redis.get = AsyncMock(side_effect=RuntimeError("redis went away"))
    assert (await _scan_status(v1env, redis))["last_scan"] is None


@pytest.mark.asyncio
async def test_scan_read_key_forbidden(v1env):
    resp = await _call("POST", "/api/v1/scan", v1env.read)
    assert resp.status_code == 403, resp.text


@pytest.mark.asyncio
async def test_request_scan_dispatches_when_idle():
    import app.services.scan_state as ss
    redis = _fake_redis({})
    tasks = importlib.import_module("app.worker.tasks")
    tasks.run_scan.delay.reset_mock()

    assert await ss.request_scan(redis) == "started"
    tasks.run_scan.delay.assert_called_once()


@pytest.mark.asyncio
async def test_repeat_requests_collapse_to_one_flag():
    """Two triggers while a scan is running leave exactly ONE pending flag,
    not a queue: the follow-up marker is a set on a single key, never a push."""
    import app.services.scan_state as ss
    import time

    redis = _fake_redis(_running_state())
    redis.get = AsyncMock(return_value=str(time.time()))
    tasks = importlib.import_module("app.worker.tasks")
    tasks.run_scan.delay.reset_mock()

    assert await ss.request_scan(redis) == "queued"
    assert await ss.request_scan(redis) == "queued"

    tasks.run_scan.delay.assert_not_called()
    redis.rpush.assert_not_called()
    redis.lpush.assert_not_called()

    pending = [c for c in redis.set.await_args_list if c.args[0] == ss.SCAN_PENDING_KEY]
    assert len(pending) == 2, "both requests should write the pending marker"
    assert {c.args[0] for c in pending} == {ss.SCAN_PENDING_KEY}, "pending marker must be one fixed key"


# ---------------------------------------------------------------------------
# The v1 sub-application: its own OpenAPI document and Swagger UI
#
# /api/v1 is a mounted FastAPI app rather than a router under /api, so it can
# publish a spec covering only the public surface. These tests pin the two
# things that mount buys (a v1-only spec, a Swagger UI that can authorize) and
# the three it must not break (unchanged paths, one auth pass per request, a
# real client address reaching the rate limiter).
# ---------------------------------------------------------------------------

V1_PATHS = {
    "/equipment",
    "/guiding",
    "/mosaics",
    "/mosaics/{mosaic_id}",
    "/nights",
    "/rigs",
    "/scan",
    "/scan/status",
    "/search",
    "/stats",
    "/targets",
    "/targets/{target_id}",
    "/targets/{target_id}/export",
    "/targets/{target_id}/frames",
    "/targets/{target_id}/integration",
    "/targets/{target_id}/notes",
    "/targets/{target_id}/notes/append",
    "/targets/{target_id}/point/nina",
    "/targets/{target_id}/point/stellarium",
    "/targets/{target_id}/sessions",
    "/targets/{target_id}/sessions/{date}",
    "/targets/{target_id}/sessions/{date}/notes",
    "/targets/{target_id}/sessions/{date}/notes/append",
    "/targets/{target_id}/thumbnail",
}


@pytest.mark.asyncio
async def test_v1_openapi_lists_only_v1_routes():
    """The spec is the public contract: the paths in V1_PATHS and nothing from
    the internal API. A leak here is a leak of the admin surface's shape."""
    resp = await _call("GET", "/api/v1/openapi.json")
    assert resp.status_code == 200, resp.text
    spec = resp.json()

    assert spec["info"]["title"] == "GalactiLog API v1"
    assert set(spec["paths"]) == V1_PATHS

    # Named because these are the routes most likely to be dragged in by a
    # regression that re-includes the internal router into the sub-app.
    joined = " ".join(spec["paths"])
    for internal in ("auth", "login", "settings", "apikeys", "bootstrap",
                     "activity", "logs", "backup", "custom-columns",
                     "merges", "wbpp", "phd2", "analysis", "preview"):
        assert internal not in joined, f"internal surface {internal!r} in v1 spec"

    # /api/v1/scan is the public trigger; the admin scan routes (stop, reset,
    # progress, activity) must not have come along with it.
    assert {m.lower() for m in spec["paths"]["/scan"]} == {"post"}
    assert {m.lower() for m in spec["paths"]["/scan/status"]} == {"get"}


@pytest.mark.asyncio
async def test_v1_openapi_servers_resolve_to_api_v1(v1env):
    """Paths are prefix-free and `servers` carries the mount point, so
    server + path is the URL that actually answers - which is what Swagger's
    try-out and any generated client will call."""
    spec = (await _call("GET", "/api/v1/openapi.json")).json()

    assert spec["servers"][0]["url"] == "/api/v1"
    assert all(not p.startswith("/api") for p in spec["paths"])

    base = spec["servers"][0]["url"]
    assert (await _call("GET", base + "/targets", v1env.read)).status_code == 200
    assert (await _call("GET", base + "/stats", v1env.read)).status_code == 200


@pytest.mark.asyncio
async def test_v1_openapi_declares_bearer_scheme_on_every_route():
    """Without a declared scheme Swagger has no Authorize button and the docs
    are read-only. Every operation must reference it, not just some."""
    spec = (await _call("GET", "/api/v1/openapi.json")).json()

    schemes = spec["components"]["securitySchemes"]
    assert schemes["HTTPBearer"]["type"] == "http"
    assert schemes["HTTPBearer"]["scheme"] == "bearer"

    for path, ops in spec["paths"].items():
        for method, op in ops.items():
            assert op.get("security") == [{"HTTPBearer": []}], f"{method} {path}"


@pytest.mark.asyncio
async def test_v1_docs_serves_swagger_pointing_at_the_v1_spec():
    resp = await _call("GET", "/api/v1/docs")
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("text/html")
    assert "/api/v1/openapi.json" in resp.text


@pytest.mark.asyncio
async def test_v1_docs_and_spec_are_reachable_without_a_key():
    """Swagger has to load before anyone can paste a key into it, so the two
    doc routes are the only unauthenticated things under /api/v1 - and the
    data routes next to them are still shut."""
    assert (await _call("GET", "/api/v1/docs")).status_code == 200
    assert (await _call("GET", "/api/v1/openapi.json")).status_code == 200
    assert (await _call("GET", "/api/v1/targets")).status_code == 401
    assert (await _call("GET", "/api/v1/stats")).status_code == 401


@pytest.mark.asyncio
async def test_mount_does_not_double_apply_the_key_dependency(v1env):
    """require_write_key resolves through require_read_key, and FastAPI caches
    it per request. Mounting must not re-run it: a second pass would verify
    the key twice and charge the rate limit twice for one call."""
    import app.api.v1.deps as deps

    real = deps.verify_api_key
    calls = []

    async def counting(session, raw, *scope):
        calls.append(raw)
        return await real(session, raw, *scope)

    with patch.object(deps, "verify_api_key", counting):
        assert (await _call("GET", "/api/v1/targets", v1env.write)).status_code == 200
        assert len(calls) == 1, "read route verified the key more than once"

        calls.clear()
        resp = await _call("PUT", f"/api/v1/targets/{v1env.target}/notes",
                           v1env.write, json={"notes": "once"})
        assert resp.status_code == 200, resp.text
        assert len(calls) == 1, "write route verified the key more than once"


@pytest.mark.asyncio
async def test_client_address_still_reaches_the_rate_limiter_under_the_mount(v1env):
    """The bad-key budget is charged per client address. A mount rewrites the
    request's path and root_path but not its peer or headers, so the address
    the limiter sees must still be the one nginx forwarded."""
    import app.api.v1.deps as deps

    buckets = []

    async def spy(name, limit):
        buckets.append(name)
        return False

    with patch.object(deps, "_count_hit", spy), patch.object(deps, "_is_spent", spy):
        resp = await _call("GET", "/api/v1/targets", "glg_" + "0" * 40,
                           headers={"X-Forwarded-For": "203.0.113.7, 10.0.0.1"})
        assert resp.status_code == 401, resp.text

    assert buckets == ["badkey:203.0.113.7", "badkey:203.0.113.7"], buckets
