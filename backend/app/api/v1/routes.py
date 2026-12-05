"""Public read/act API, version 1.

Every handler here is a thin projection over an existing service or internal
handler: the aggregation, detail, export, stats, guiding and mosaic logic is
reused unchanged and reshaped into the slim models in app/schemas/v1.py. The
projection is the point - it is what keeps filesystem paths, raw FITS
headers, merge bookkeeping, custom columns, insights and baselines off the
public surface even as the internal schemas grow.

Auth is structural: require_read_key is attached to the router below, so
every route is key-authed by default and write routes add require_write_key.

The router carries no /v1 prefix: it is included into the ``v1_app`` sub-
application (app/api/v1/__init__.py) which app.main mounts at /api/v1, so the
external paths are unchanged. Keeping the key dependency on the router rather
than on the sub-app is what leaves the sub-app's own /docs and /openapi.json
reachable without a key.
"""

import datetime as dt
import logging
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.security import HTTPBearer
from pydantic import BaseModel
from sqlalchemy import distinct, func, literal, null, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from app.api.v1.deps import require_read_key, require_write_key
from app.config import async_redis, settings as app_settings
from app.database import get_session
from app.models import Image, Target, UserSettings, SETTINGS_ROW_ID
from app.schemas.common import StatusResponse
from app.schemas.integration import IntegrationResponse
from app.schemas.stats_guiding import GuidingStatsResponse
from app.schemas.target import NotesUpdate
from app.schemas import v1 as s
from app.services import target_aggregation
from app.services.coordinates import frame_coords
from app.services.mosaic_stats import list_mosaic_summaries
from app.services.normalization import (
    expand_canonical, load_alias_maps, normalize_equipment, normalize_filter,
)
from app.services.path_safety import resolve_relative_under
from app.services.target_helpers import SIMBAD_CATEGORY_MAP

logger = logging.getLogger(__name__)

# Declared only so the generated OpenAPI carries an HTTPBearer security scheme
# and Swagger's Authorize button offers a token field. Runtime auth stays the
# manual header parsing in deps.require_read_key, so auto_error=False keeps
# this from ever raising or shadowing that dependency's 401/429 responses.
_bearer = HTTPBearer(auto_error=False, description="API key, e.g. glg_...")

router = APIRouter(
    tags=["v1"],
    dependencies=[Depends(_bearer), Depends(require_read_key)],
)

# list_targets_aggregated takes every dashboard filter as a required keyword.
# The public listing applies none of them; spelled out rather than derived
# from the signature so a new filter is a visible edit here, not a silent one.
_NO_FILTERS = dict(
    search=None, target_id=None, camera=None, telescope=None, filters=None,
    date_from=None, date_to=None, fits_key=None, fits_op=None, fits_val=None,
    object_type=None, hfr_min=None, hfr_max=None, fwhm_min=None, fwhm_max=None,
    eccentricity_min=None, eccentricity_max=None, stars_min=None, stars_max=None,
    guiding_rms_min=None, guiding_rms_max=None, adu_mean_min=None, adu_mean_max=None,
    focuser_temp_min=None, focuser_temp_max=None, ambient_temp_min=None,
    ambient_temp_max=None, humidity_min=None, humidity_max=None,
    airmass_min=None, airmass_max=None, catalog=None,
    include_custom=False, custom_filters=None,
    # Unresolved OBJECT-name groups carry an "obj:<name>" id that no other v1
    # route accepts, so they are excluded at the query, not after paging:
    # dropping them from a page would leave `total` counting rows a client
    # can never fetch, and short-change the page it did ask for.
    resolved_only=True,
)

# The only _NO_FILTERS keys a v1 caller may set. Everything else stays pinned,
# and that is a security boundary, not tidiness: fits_key/fits_op/fits_val and
# custom_filters test values this API never returns (raw FITS headers, custom
# columns), so exposing them would let a key read those out one yes/no answer
# at a time. search and target_id have their own routes.
_PUBLIC_FILTERS = frozenset({
    "camera", "telescope", "filters", "date_from", "date_to", "object_type",
    "catalog", "hfr_min", "hfr_max", "fwhm_min", "fwhm_max",
    "eccentricity_min", "eccentricity_max", "stars_min", "stars_max",
    "guiding_rms_min", "guiding_rms_max", "airmass_min", "airmass_max",
})
# Of those, the ones that narrow which frames are counted. The rest (object
# type, catalog, metric ranges) only choose targets and leave a chosen
# target's totals whole.
_FRAME_FILTERS = frozenset({"camera", "telescope", "filters", "date_from", "date_to"})

# Category names the object_type filter accepts. Only categories backed by a
# SIMBAD code: the listing service builds an empty SQL group, and so a 500,
# for a category with none ("Planet", a typo), so those are refused here.
TARGET_OBJECT_TYPES = tuple(dict.fromkeys(SIMBAD_CATEGORY_MAP.values()))

# The catalog_name values the catalog matchers write to
# target_catalog_memberships (services/caldwell.py, herschel400.py, arp.py,
# abell.py). Anything else could only ever match nothing.
TARGET_CATALOGS = ("abell", "arp", "caldwell", "herschel400")

_NIGHT = r"^\d{4}-\d{2}-\d{2}$"


def _listing_filters(**public) -> dict:
    """_NO_FILTERS with the caller's filters laid over the public keys only."""
    pinned = set(public) - _PUBLIC_FILTERS
    if pinned:
        raise RuntimeError(f"Not a public target filter: {sorted(pinned)}")
    return {**_NO_FILTERS, **public}


def _parse_night(value: str, name: str) -> dt.date:
    """A YYYY-MM-DD night as a date; 400 for one the calendar does not have.

    The Query pattern only checks the shape, and it is not applied at all
    when a handler is called as a plain function (the MCP tools do), so
    "2024-02-31" and friends are caught here rather than surfacing as a 500.
    """
    try:
        return dt.datetime.strptime(value, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"{name} must be YYYY-MM-DD")


async def _general_settings(session: AsyncSession) -> dict:
    row = await session.get(UserSettings, SETTINGS_ROW_ID)
    return (row.general if row else None) or {}


async def _filter_totals(session: AsyncSession, target_id: uuid.UUID) -> dict[str, float]:
    """Integration seconds per filter for one target.

    Same semantics as the list route's filter_totals, which gets these from
    the aggregation: LIGHT frames only, exposure_time summed, filter names
    run through the alias map so "Ha" and "H-alpha" land in one bucket.
    """
    from collections import defaultdict

    from app.services.normalization import load_alias_maps, normalize_filter

    filter_map, _, _ = await load_alias_maps(session)
    rows = (await session.execute(
        select(Image.filter_used, func.sum(Image.exposure_time))
        .where(Image.resolved_target_id == target_id, Image.image_type == "LIGHT")
        .group_by(Image.filter_used)
    )).all()

    totals: dict[str, float] = defaultdict(float)
    for raw_filter, seconds in rows:
        name = normalize_filter(raw_filter, filter_map)
        if name:
            totals[name] += float(seconds or 0)
    return dict(totals)


async def _require_target(session: AsyncSession, target_id: uuid.UUID) -> Target:
    target = await session.get(Target, target_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Target not found")
    return target


# --- Targets ---------------------------------------------------------------

@router.get("/targets", response_model=s.TargetPage)
async def list_targets(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    sort_by: str = Query("integration", pattern="^(integration|lastSession|name|equipment)$"),
    sort_dir: str = Query("desc", pattern="^(asc|desc)$"),
    camera: str | None = Query(None, description="Camera name, as listed by /stats."),
    telescope: str | None = Query(None, description="Telescope name, as listed by /stats."),
    filters: str | None = Query(
        None, description="Comma-separated filter names; frames in any of them match.",
    ),
    date_from: str | None = Query(None, pattern=_NIGHT, description="First night, YYYY-MM-DD, inclusive."),
    date_to: str | None = Query(None, pattern=_NIGHT, description="Last night, YYYY-MM-DD, inclusive."),
    object_type: str | None = Query(
        None, description="Comma-separated categories, any of: " + ", ".join(TARGET_OBJECT_TYPES) + ".",
    ),
    catalog: str | None = Query(None, description="One of: " + ", ".join(TARGET_CATALOGS) + "."),
    hfr_min: float | None = Query(None, description="Average HFR, pixels."),
    hfr_max: float | None = Query(None),
    fwhm_min: float | None = Query(None, description="Average FWHM, arcseconds."),
    fwhm_max: float | None = Query(None),
    eccentricity_min: float | None = Query(None),
    eccentricity_max: float | None = Query(None),
    stars_min: float | None = Query(None, description="Average detected stars per frame."),
    stars_max: float | None = Query(None),
    guiding_rms_min: float | None = Query(None, description="Average guiding RMS, arcseconds."),
    guiding_rms_max: float | None = Query(None),
    airmass_min: float | None = Query(None),
    airmass_max: float | None = Query(None),
    session: AsyncSession = Depends(get_session),
):
    """Targets with cumulative totals. No per-session arrays - see
    GET /targets/{id}/sessions for those.

    Every filter is optional and they combine with AND. camera, telescope,
    filters and the date range pick frames: a target is listed if it has at
    least one matching frame, and its totals (integration, frames,
    filter_totals, equipment, first/last night) then describe the matching
    frames only, not the whole target. The page says which it is in
    `totals_scope`, because the field names are the same either way.
    object_type and catalog pick targets and leave their totals whole.

    The *_min / *_max ranges are inclusive and compare each target's AVERAGE
    over its matching frames, so they find targets, not frames; a target with
    no measurement for the metric is dropped. HFR is in pixels, FWHM and
    guiding RMS in arcseconds.

    A camera, telescope or filter name nobody used matches nothing rather
    than failing: names are free text from FITS headers, so there is no list
    to validate against. /stats lists the ones in use.
    """
    filter_map, cam_map, tel_map = await load_alias_maps(session)
    supplied: dict = {}

    # Names are folded to their canonical form before the service expands
    # them back out to every alias, so an alias selects the same frames as
    # the name it stands for.
    if camera:
        supplied["camera"] = normalize_equipment(camera.strip(), cam_map)
    if telescope:
        supplied["telescope"] = normalize_equipment(telescope.strip(), tel_map)
    if filters:
        names = [f.strip() for f in filters.split(",") if f.strip()]
        if names:
            supplied["filters"] = ",".join(normalize_filter(f, filter_map) for f in names)
    if date_from:
        supplied["date_from"] = _parse_night(date_from, "date_from").isoformat()
    if date_to:
        supplied["date_to"] = _parse_night(date_to, "date_to").isoformat()
    if object_type:
        types = [t.strip() for t in object_type.split(",")]
        unknown = [t for t in types if t not in TARGET_OBJECT_TYPES]
        if unknown:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown object_type {unknown[0]!r}. Allowed: " + ", ".join(TARGET_OBJECT_TYPES),
            )
        supplied["object_type"] = ",".join(types)
    if catalog:
        if catalog not in TARGET_CATALOGS:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown catalog {catalog!r}. Allowed: " + ", ".join(TARGET_CATALOGS),
            )
        supplied["catalog"] = catalog
    for name, value in (
        ("hfr_min", hfr_min), ("hfr_max", hfr_max),
        ("fwhm_min", fwhm_min), ("fwhm_max", fwhm_max),
        ("eccentricity_min", eccentricity_min), ("eccentricity_max", eccentricity_max),
        ("stars_min", stars_min), ("stars_max", stars_max),
        ("guiding_rms_min", guiding_rms_min), ("guiding_rms_max", guiding_rms_max),
        ("airmass_min", airmass_min), ("airmass_max", airmass_max),
    ):
        if value is not None:
            supplied[name] = value

    agg = await target_aggregation.list_targets_aggregated(
        session=session, sort_by=sort_by, sort_dir=sort_dir,
        page=page, page_size=page_size, **_listing_filters(**supplied),
    )

    rows = agg.targets
    ids = [uuid.UUID(t.target_id) for t in rows]
    identity = {}
    if ids:
        result = await session.execute(
            # aliases comes from the target row, not from the aggregation:
            # TargetAggregation.aliases is the set of distinct FITS OBJECT
            # strings the frames were shot under, which is a different thing
            # from the catalog aliases /targets/{id} and /search return under
            # this same name.
            select(
                Target.id, Target.catalog_id, Target.common_name,
                Target.ra, Target.dec, Target.object_type, Target.aliases,
            ).where(Target.id.in_(ids))
        )
        identity = {str(r.id): r for r in result.all()}

    items = []
    for t in rows:
        ident = identity.get(t.target_id)
        nights = sorted(x.session_date for x in t.sessions)
        items.append(s.TargetSummary(
            id=t.target_id,
            name=t.primary_name,
            other_names=(ident.aliases or []) if ident else [],
            catalog_id=ident.catalog_id if ident else None,
            common_name=ident.common_name if ident else None,
            position=s.Position(
                ra=ident.ra if ident else None,
                dec=ident.dec if ident else None,
            ),
            object_type=ident.object_type if ident else None,
            total_integration_seconds=t.total_integration_seconds,
            total_frames=t.total_frames,
            filter_totals=t.filter_distribution,
            equipment=t.equipment,
            first_night=nights[0] if nights else None,
            last_night=nights[-1] if nights else None,
        ))

    return s.TargetPage(
        items=items, page=agg.page, page_size=agg.page_size, total=agg.total_count,
        totals_scope="matching_frames" if _FRAME_FILTERS & set(supplied) else "all_frames",
    )


@router.get("/targets/{target_id}", response_model=s.TargetDetail)
async def get_target(
    target_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
):
    d = await target_aggregation.get_target_detail(str(target_id), session)
    ident = await _require_target(session, target_id)
    nights = sorted(x.session_date for x in d.sessions)
    filter_totals = await _filter_totals(session, target_id)
    return s.TargetDetail(
        id=d.target_id,
        name=d.primary_name,
        other_names=d.aliases,
        catalog_id=ident.catalog_id,
        common_name=ident.common_name,
        position=s.Position(ra=d.ra, dec=d.dec),
        object_type=d.object_type,
        total_integration_seconds=d.total_integration_seconds,
        total_frames=d.total_frames,
        filter_totals=filter_totals,
        equipment=d.equipment,
        first_night=nights[0] if nights else None,
        last_night=nights[-1] if nights else None,
        constellation=d.constellation,
        v_mag=d.v_mag,
        surface_brightness=d.surface_brightness,
        distance_pc=d.distance_pc,
        size_major=d.size_major,
        size_minor=d.size_minor,
        position_angle=d.position_angle,
        session_count=d.session_count,
        filters_used=d.filters_used,
        avg_hfr=d.avg_hfr,
        avg_hfr_arcsec=d.avg_hfr_arcsec,
        avg_fwhm_arcsec=d.avg_fwhm,
        avg_eccentricity=d.avg_eccentricity,
        avg_guiding_rms_arcsec=d.avg_guiding_rms_arcsec,
        avg_detected_stars=d.avg_detected_stars,
        catalog_description=d.sac_description,
        catalog_notes=d.sac_notes,
        notes=d.notes,
    )


@router.get("/targets/{target_id}/sessions", response_model=list[s.V1SessionSummary])
async def list_target_sessions(
    target_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
):
    d = await target_aggregation.get_target_detail(str(target_id), session)
    return [
        s.V1SessionSummary(
            date=o.session_date,
            frames=o.frame_count,
            integration_seconds=o.integration_seconds,
            filters=o.filters_used,
            equipment=[e for e in (o.telescope, o.camera) if e],
        )
        for o in d.sessions
    ]


@router.get("/targets/{target_id}/sessions/{date}", response_model=s.SessionDetail)
async def get_target_session(
    target_id: uuid.UUID,
    date: str,
    session: AsyncSession = Depends(get_session),
):
    try:
        d = await target_aggregation.get_session_detail(str(target_id), date, session)
    except ValueError:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")
    return s.SessionDetail(
        target_name=d.target_name,
        date=d.session_date,
        frames=d.frame_count,
        integration_seconds=d.integration_seconds,
        equipment=d.equipment,
        filters=[
            s.SessionFilter(
                filter=f.filter_name,
                frames=f.frame_count,
                integration_seconds=f.integration_seconds,
                exposure_seconds=f.exposure_time,
                median_hfr=f.median_hfr,
                median_eccentricity=f.median_eccentricity,
            )
            for f in d.filter_details
        ],
        gain=d.gain,
        offset=d.offset,
        sensor_temp=d.sensor_temp,
        exposure_seconds=d.exposure_times,
        first_frame_time=d.first_frame_time,
        last_frame_time=d.last_frame_time,
        median_hfr=d.median_hfr,
        hfr_arcsec=d.hfr_arcsec,
        fwhm_arcsec=d.fwhm_arcsec,
        median_eccentricity=d.median_eccentricity,
        median_detected_stars=d.median_detected_stars,
        median_guiding_rms_arcsec=d.median_guiding_rms,
        median_airmass=d.median_airmass,
        median_ambient_temp=d.median_ambient_temp,
        median_humidity=d.median_humidity,
        median_cloud_cover=d.median_cloud_cover,
        guiding=_session_guiding(d.phd2),
        notes=d.notes,
    )


def _session_guiding(g) -> s.SessionGuiding | None:
    """The night's PHD2 rollup, field by field.

    Spelled out rather than dumped across so a field added to the internal
    summary (it already carries the PHD2 profile names) stays internal.
    """
    if g is None:
        return None
    return s.SessionGuiding(
        session_count=g.session_count,
        gated_session_count=g.gated_session_count,
        frame_count=g.frame_count,
        rms_total_arcsec=g.rms_total_arcsec,
        rms_ra_arcsec=g.rms_ra_arcsec,
        rms_dec_arcsec=g.rms_dec_arcsec,
        drop_count=g.drop_count,
        max_drop_run=g.max_drop_run,
        unguided_seconds=g.unguided_seconds,
        dither_count=g.dither_count,
        settle_failed_count=g.settle_failed_count,
        settle_median_s=g.settle_median_s,
        cal_issues=g.cal_issues,
    )


_POINTING_KEYS = ("RA", "DEC", "OBJCTRA", "OBJCTDEC")

_FRAME_COLS = (
    Image.id, Image.capture_date, Image.session_date, Image.filter_used,
    Image.exposure_time, Image.telescope, Image.camera, Image.median_hfr,
    Image.hfr_stdev, Image.fwhm, Image.eccentricity, Image.eccentricity_source,
    Image.detected_stars, Image.guiding_rms_arcsec, Image.guiding_rms_ra_arcsec,
    Image.guiding_rms_dec_arcsec, Image.guiding_rms_source, Image.adu_mean,
    Image.adu_median, Image.adu_stdev, Image.sky_quality, Image.camera_gain,
    Image.sensor_temp, Image.focuser_position, Image.focuser_temp,
    Image.altitude_deg, Image.airmass, Image.ambient_temp, Image.humidity,
    Image.cloud_cover, Image.rotator_position,
    # Only the four pointing keys leave the database, never the whole header
    # blob; frame_coords turns them into the frame centre and nothing else
    # from raw_headers reaches the response.
    *(Image.raw_headers[k].label(f"hdr_{k.lower()}") for k in _POINTING_KEYS),
)

# Public name -> column for sort_by and metric. A fixed map: the caller's
# string only ever picks one of these columns and never reaches the SQL text.
# Keyed by the Frame field names, so what a client sorts by is what it reads.
FRAME_SORT_COLUMNS = {
    "capture_time": Image.capture_date,
    "hfr": Image.median_hfr,
    "fwhm_arcsec": Image.fwhm,
    "eccentricity": Image.eccentricity,
    "star_count": Image.detected_stars,
    "guiding_rms_arcsec": Image.guiding_rms_arcsec,
    "airmass": Image.airmass,
    "adu_mean": Image.adu_mean,
    "altitude_deg": Image.altitude_deg,
}
FRAME_METRICS = tuple(k for k in FRAME_SORT_COLUMNS if k != "capture_time")


def _frame_selection(
    target_id: uuid.UUID,
    *,
    night: dt.date | None,
    night_from: dt.date | None = None,
    night_to: dt.date | None = None,
    filter_names: list[str] | None,
    sort_by: str,
    sort_dir: str,
    metric: str | None,
    min_value: float | None,
    max_value: float | None,
) -> tuple[list, list]:
    """The WHERE and ORDER BY of the frames route, as (conditions, ordering).

    Unknown names are a 400 here, not only in the Query patterns, because the
    MCP tools call the handler as a plain function and skip those.
    """
    sort_col = FRAME_SORT_COLUMNS.get(sort_by)
    if sort_col is None:
        raise HTTPException(
            status_code=400, detail="sort_by must be one of: " + ", ".join(FRAME_SORT_COLUMNS),
        )
    if sort_dir not in ("asc", "desc"):
        raise HTTPException(status_code=400, detail="sort_dir must be asc or desc")
    if metric is None and (min_value is not None or max_value is not None):
        raise HTTPException(status_code=400, detail="min_value and max_value need metric")
    if metric is not None and metric not in FRAME_METRICS:
        raise HTTPException(
            status_code=400, detail="metric must be one of: " + ", ".join(FRAME_METRICS),
        )

    where = [Image.resolved_target_id == target_id, Image.image_type == "LIGHT"]
    if night is not None:
        where.append(Image.session_date == night)
    if night_from is not None:
        where.append(Image.session_date >= night_from)
    if night_to is not None:
        where.append(Image.session_date <= night_to)
    if filter_names is not None:
        where.append(Image.filter_used.in_(filter_names))
    if metric is not None:
        # A comparison is never true for NULL, so a range also drops the
        # frames that have no measurement for the metric.
        metric_col = FRAME_SORT_COLUMNS[metric]
        if min_value is not None:
            where.append(metric_col >= min_value)
        if max_value is not None:
            where.append(metric_col <= max_value)

    # NULLS LAST in both directions: Postgres would otherwise lead a DESC
    # sort with the frames that have no value. Capture time then id breaks
    # ties so a page boundary never repeats or skips a frame.
    ordered = sort_col.desc() if sort_dir == "desc" else sort_col.asc()
    order = [ordered.nullslast()]
    if sort_by != "capture_time":
        order.append(Image.capture_date.asc().nullslast())
    order.append(Image.id)
    return where, order


def _frame_pointing(r) -> dict:
    """ra / dec / rotator_angle for one frame row of _FRAME_COLS."""
    coords = frame_coords({k: getattr(r, f"hdr_{k.lower()}") for k in _POINTING_KEYS})
    return {
        "ra": coords[0] if coords else None,
        "dec": coords[1] if coords else None,
        "rotator_angle": r.rotator_position,
    }


@router.get("/targets/{target_id}/frames", response_model=s.FramePage)
async def list_target_frames(
    target_id: uuid.UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(200, ge=1, le=1000),
    date: str | None = Query(None, pattern=_NIGHT, description="Only this session night, YYYY-MM-DD."),
    date_from: str | None = Query(
        None, pattern=_NIGHT, description="First session night, YYYY-MM-DD, inclusive. Not with `date`.",
    ),
    date_to: str | None = Query(
        None, pattern=_NIGHT, description="Last session night, YYYY-MM-DD, inclusive. Not with `date`.",
    ),
    filter: str | None = Query(
        None, min_length=1, description="Only this filter. An alias selects the filter it stands for.",
    ),
    sort_by: str = Query("capture_time", pattern="^(" + "|".join(FRAME_SORT_COLUMNS) + ")$"),
    sort_dir: str = Query("asc", pattern="^(asc|desc)$"),
    metric: str | None = Query(
        None, pattern="^(" + "|".join(FRAME_METRICS) + ")$",
        description="The measurement min_value / max_value apply to.",
    ),
    min_value: float | None = Query(None, description="Inclusive lower bound on `metric`."),
    max_value: float | None = Query(None, description="Inclusive upper bound on `metric`."),
    session: AsyncSession = Depends(get_session),
):
    """A target's LIGHT frames, in capture order unless sorted otherwise.

    Optionally narrowed to one night (`date`) or a range of nights
    (`date_from` / `date_to`, inclusive, not combined with `date`), one
    filter, and a range on one metric; `total` counts the frames left after
    narrowing. Frames with no value for
    the sort column come last in either direction, and a metric range leaves
    them out altogether. `filter` in each row is the canonical filter name.

    Columns are projected explicitly (never `select(Image)`) so the raw_headers
    JSONB and file_path never leave the database for this route; of the
    headers only the pointing keys are selected, to derive ra / dec.
    """
    if date is not None and (date_from is not None or date_to is not None):
        raise HTTPException(status_code=400, detail="date cannot be combined with date_from or date_to")
    night_from = _parse_night(date_from, "date_from") if date_from is not None else None
    night_to = _parse_night(date_to, "date_to") if date_to is not None else None
    if night_from is not None and night_to is not None and night_from > night_to:
        raise HTTPException(status_code=400, detail="date_from must not be after date_to")
    await _require_target(session, target_id)
    filter_map, _, _ = await load_alias_maps(session)
    where, order = _frame_selection(
        target_id,
        night=_parse_night(date, "date") if date is not None else None,
        night_from=night_from, night_to=night_to,
        # Folded to canonical first, so asking by alias and asking by name
        # return the same frames, labelled the same way.
        filter_names=expand_canonical(normalize_filter(filter, filter_map), filter_map)
        if filter is not None else None,
        sort_by=sort_by, sort_dir=sort_dir,
        metric=metric, min_value=min_value, max_value=max_value,
    )

    total = await session.scalar(
        select(func.count(Image.id)).where(*where)
    )
    rows = (await session.execute(
        select(*_FRAME_COLS)
        .where(*where)
        .order_by(*order)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )).all()

    return s.FramePage(
        page=page, page_size=page_size, total=total or 0,
        items=[
            s.Frame(
                id=str(r.id),
                capture_time=r.capture_date.isoformat() if r.capture_date else None,
                session_date=str(r.session_date) if r.session_date else None,
                filter=normalize_filter(r.filter_used, filter_map),
                exposure_seconds=r.exposure_time,
                telescope=r.telescope,
                camera=r.camera,
                hfr=r.median_hfr,
                hfr_stdev=r.hfr_stdev,
                fwhm_arcsec=r.fwhm,
                eccentricity=r.eccentricity,
                eccentricity_source=r.eccentricity_source,
                star_count=r.detected_stars,
                guiding_rms_arcsec=r.guiding_rms_arcsec,
                guiding_rms_ra_arcsec=r.guiding_rms_ra_arcsec,
                guiding_rms_dec_arcsec=r.guiding_rms_dec_arcsec,
                guiding_rms_source=r.guiding_rms_source,
                adu_mean=r.adu_mean,
                adu_median=r.adu_median,
                adu_stdev=r.adu_stdev,
                sky_quality=r.sky_quality,
                gain=r.camera_gain,
                sensor_temp=r.sensor_temp,
                focuser_position=r.focuser_position,
                focuser_temp=r.focuser_temp,
                altitude_deg=r.altitude_deg,
                airmass=r.airmass,
                ambient_temp=r.ambient_temp,
                humidity=r.humidity,
                cloud_cover=r.cloud_cover,
                **_frame_pointing(r),
            )
            for r in rows
        ],
    )


@router.get("/targets/{target_id}/export", response_model=s.V1Export)
async def export_target(
    target_id: uuid.UUID,
    sessions: str | None = Query(None, description="Comma-separated dates to include"),
    session: AsyncSession = Depends(get_session),
):
    e = await target_aggregation.export_target(target_id, sessions, session)
    return s.V1Export(
        target_name=e.target_name,
        catalog_id=e.catalog_id,
        equipment=[
            s.V1ExportEquipment(telescope=q.telescope, camera=q.camera)
            for q in e.equipment
        ],
        dates=e.dates,
        rows=[
            s.V1ExportRow(
                date=r.date,
                filter=r.filter_name,
                astrobin_filter_id=r.astrobin_filter_id,
                frames=r.frames,
                exposure_seconds=r.exposure,
                total_seconds=r.total_seconds,
                gain=r.gain,
                sensor_temp=r.sensor_temp,
                fwhm_arcsec=r.fwhm,
                sky_quality=r.sky_quality,
                ambient_temp=r.ambient_temp,
            )
            for r in e.rows
        ],
        calibration=s.V1ExportCalibration(
            darks=e.calibration.darks,
            flats=e.calibration.flats,
            bias=e.calibration.bias,
        ),
        total_integration_seconds=e.total_integration_seconds,
        bortle=e.bortle,
    )


@router.get("/targets/{target_id}/integration", response_model=s.TargetIntegration)
async def get_target_integration(
    target_id: uuid.UUID,
    date_from: str | None = Query(None, pattern=_NIGHT, description="First night, YYYY-MM-DD, inclusive."),
    date_to: str | None = Query(None, pattern=_NIGHT, description="Last night, YYYY-MM-DD, inclusive."),
    telescope: str | None = Query(None, min_length=1, description="Only this telescope. A raw or a canonical name."),
    camera: str | None = Query(None, min_length=1, description="Only this camera. A raw or a canonical name."),
    filter: str | None = Query(
        None, min_length=1, description="Only this filter. An alias selects the filter it stands for.",
    ),
    max_hfr: float | None = Query(None, description="Usable only at or below this HFR, pixels."),
    max_fwhm: float | None = Query(None, description="Usable only at or below this FWHM, arcseconds."),
    max_eccentricity: float | None = Query(None, description="Usable only at or below this eccentricity."),
    min_stars: int | None = Query(None, description="Usable only with at least this many detected stars."),
    max_guiding_rms: float | None = Query(
        None, description="Usable only at or below this total guiding RMS, arcseconds.",
    ),
    max_airmass: float | None = Query(None, description="Usable only at or below this airmass."),
    session: AsyncSession = Depends(get_session),
):
    """A target's LIGHT integration per telescope + camera + filter, raw and
    after quality cuts.

    Split per rig because HFR is in pixels: one HFR cut means different
    seeing on rigs with different plate scales. usable_frames and
    usable_seconds count frames passing EVERY cut given. Every frame is
    exactly one of usable, rejected (measured on every cut's metric, failed
    at least one) or unmeasured (no value for at least one cut's metric: not
    known to be good, so not usable). Rigs that never recorded a metric show
    up as unmeasured, not rejected; unmeasured_by_metric says which metric
    each was missing. A 0 HFR, FWHM, eccentricity or guiding RMS means "not
    measured". Bounds are inclusive. Names are canonical; frames with no
    telescope, camera or filter form groups with that name null.
    """
    from sqlalchemy import and_, false, or_, true

    from app.services.equipment_aliases import _norm_case

    target = await _require_target(session, target_id)
    first = _parse_night(date_from, "date_from") if date_from is not None else None
    last = _parse_night(date_to, "date_to") if date_to is not None else None
    if first is not None and last is not None and first > last:
        raise HTTPException(status_code=400, detail="date_from must not be after date_to")

    filter_map, cam_map, tel_map = await load_alias_maps(session)
    where = [Image.resolved_target_id == target_id, Image.image_type == "LIGHT"]
    if first is not None:
        where.append(Image.session_date >= first)
    if last is not None:
        where.append(Image.session_date <= last)
    # A raw spelling and the canonical name select the same frames: fold to
    # canonical, then match every spelling stored under it.
    if telescope is not None:
        canonical = normalize_equipment(telescope.strip(), tel_map)
        where.append(Image.telescope.in_(expand_canonical(canonical, tel_map)))
    if camera is not None:
        canonical = normalize_equipment(camera.strip(), cam_map)
        where.append(Image.camera.in_(expand_canonical(canonical, cam_map)))
    if filter is not None:
        canonical = normalize_filter(filter.strip(), filter_map)
        where.append(Image.filter_used.in_(expand_canonical(canonical, filter_map)))

    # (name, metric, bound, is_upper). Zeros are nulled as in the rig stats: a 0
    # HFR would otherwise pass any max_hfr cut. Star counts and airmass keep
    # 0, which a real cut rejects on its own.
    cuts = [
        ("hfr", func.nullif(Image.median_hfr, 0), max_hfr, True),
        # The same column FRAME_SORT_COLUMNS calls fwhm_arcsec.
        ("fwhm", func.nullif(Image.fwhm, 0), max_fwhm, True),
        ("eccentricity", func.nullif(Image.eccentricity, 0), max_eccentricity, True),
        ("stars", Image.detected_stars, min_stars, False),
        ("guiding_rms", func.nullif(Image.guiding_rms_arcsec, 0), max_guiding_rms, True),
        ("airmass", Image.airmass, max_airmass, True),
    ]
    applied = [(name, col, bound, upper) for name, col, bound, upper in cuts if bound is not None]
    # A comparison with NULL is NULL, so a frame missing any cut metric is
    # never counted by the FILTER below: the conservative reading.
    usable = and_(*[
        col <= bound if upper else col >= bound for _, col, bound, upper in applied
    ]) if applied else true()
    missing = or_(*[col.is_(None) for _, col, _, _ in applied]) if applied else false()

    # Canonical names are computed in a subquery and grouped on outside: the
    # alias CASE carries bound parameters, and Postgres would not see the
    # SELECT and GROUP BY copies of it as the same expression.
    f = (
        select(
            _norm_case(Image.telescope, tel_map).label("telescope"),
            _norm_case(Image.camera, cam_map).label("camera"),
            _norm_case(Image.filter_used, filter_map).label("filter"),
            func.coalesce(Image.exposure_time, 0).label("exposure"),
            usable.label("usable"),
            missing.label("missing"),
            *[col.is_(None).label(f"no_{name}") for name, col, _, _ in applied],
        )
        .where(*where)
        .subquery()
    )
    rows = (await session.execute(
        select(
            f.c.telescope, f.c.camera, f.c.filter,
            func.count().label("frames"),
            func.coalesce(func.sum(f.c.exposure), 0).label("seconds"),
            func.count().filter(f.c.usable).label("usable_frames"),
            func.coalesce(func.sum(f.c.exposure).filter(f.c.usable), 0).label("usable_seconds"),
            func.count().filter(f.c.missing).label("missing"),
            func.coalesce(func.sum(f.c.exposure).filter(f.c.missing), 0).label("missing_seconds"),
            *[func.count().filter(f.c[f"no_{name}"]).label(f"no_{name}") for name, _, _, _ in applied],
        ).group_by(f.c.telescope, f.c.camera, f.c.filter)
    )).all()

    names = [name for name, _, _, _ in applied]
    groups = [
        s.IntegrationGroup(
            telescope=r.telescope, camera=r.camera, filter=r.filter,
            frames=r.frames, integration_seconds=float(r.seconds),
            usable_frames=r.usable_frames, usable_seconds=float(r.usable_seconds),
            # Whatever is neither usable nor unmeasured was measured and failed.
            rejected_frames=r.frames - r.usable_frames - r.missing,
            rejected_seconds=round(float(r.seconds) - float(r.usable_seconds) - float(r.missing_seconds), 3),
            unmeasured_frames=r.missing,
            unmeasured_seconds=float(r.missing_seconds),
            unmeasured_by_metric={n: r._mapping[f"no_{n}"] for n in names},
        )
        for r in sorted(rows, key=lambda r: (
            -float(r.seconds), r.telescope or "", r.camera or "", r.filter or "",
        ))
    ]
    return s.TargetIntegration(
        target_id=str(target.id),
        name=target.primary_name,
        date_from=first.isoformat() if first else None,
        date_to=last.isoformat() if last else None,
        cuts=s.IntegrationCuts(
            max_hfr=max_hfr, max_fwhm=max_fwhm, max_eccentricity=max_eccentricity,
            min_stars=min_stars, max_guiding_rms=max_guiding_rms, max_airmass=max_airmass,
        ),
        frames=sum(g.frames for g in groups),
        integration_seconds=sum(g.integration_seconds for g in groups),
        usable_frames=sum(g.usable_frames for g in groups),
        usable_seconds=sum(g.usable_seconds for g in groups),
        rejected_frames=sum(g.rejected_frames for g in groups),
        rejected_seconds=sum(g.rejected_seconds for g in groups),
        unmeasured_frames=sum(g.unmeasured_frames for g in groups),
        unmeasured_seconds=sum(g.unmeasured_seconds for g in groups),
        unmeasured_by_metric={n: sum(g.unmeasured_by_metric[n] for g in groups) for n in names},
        groups=groups,
    )


@router.get("/targets/{target_id}/thumbnail", response_class=FileResponse)
async def get_target_thumbnail(
    target_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
):
    """The target's most recent frame thumbnail, falling back to the survey
    reference image. Addressed by target id: no path reaches the client."""
    target = await _require_target(session, target_id)
    root = Path(app_settings.thumbnails_path).resolve()

    latest = await session.scalar(
        select(Image.thumbnail_path)
        .where(
            Image.resolved_target_id == target_id,
            Image.image_type == "LIGHT",
            Image.thumbnail_path.isnot(None),
        )
        .order_by(Image.capture_date.desc().nullslast())
        .limit(1)
    )

    candidates = []
    if latest:
        candidates.append(Path(latest).name)
    if target.reference_thumbnail_path:
        candidates.append(f"reference/{target.reference_thumbnail_path}")

    for rel in candidates:
        try:
            full = resolve_relative_under(root, rel)
        except ValueError:
            continue
        if full.is_file():
            return FileResponse(str(full), media_type="image/jpeg")

    raise HTTPException(status_code=404, detail="Thumbnail not found")


# --- Search ----------------------------------------------------------------

@router.get("/search", response_model=list[s.SearchHit])
async def search(
    q: str = Query(..., min_length=1),
    limit: int = Query(10, ge=1, le=50),
    session: AsyncSession = Depends(get_session),
):
    hits = await target_aggregation.search_targets(q, limit, session)
    return [
        s.SearchHit(
            id=str(h.id),
            name=h.primary_name,
            other_names=h.aliases,
            match=h.match_source,
            score=h.similarity_score,
        )
        # Unresolved OBJECT-name pseudo-rows carry an "obj:<name>" id that no
        # other v1 route accepts, so they are not offered here.
        for h in hits
        if not h.unresolved and not str(h.id).startswith("obj:")
    ]


# --- Nights ----------------------------------------------------------------

@router.get("/nights", response_model=list[s.Night])
async def list_nights(
    year: int | None = Query(None, description="Only nights in this year."),
    date_from: str | None = Query(None, pattern=_NIGHT, description="First night, YYYY-MM-DD, inclusive."),
    date_to: str | None = Query(None, pattern=_NIGHT, description="Last night, YYYY-MM-DD, inclusive."),
    telescope: str | None = Query(None, description="Only frames from this telescope. A raw or a canonical name."),
    camera: str | None = Query(None, description="Only frames from this camera. A raw or a canonical name."),
    include_rigs: bool = Query(False, description="Add what each telescope + camera pair got each night."),
    session: AsyncSession = Depends(get_session),
):
    """The imaging calendar: LIGHT frames per night, oldest night first.

    The same rules as the dashboard calendar (app.api.stats.get_calendar):
    a frame belongs to its session_date night, frames without one are left
    out, and with no year and no dates the window is the last 365 days by
    capture time. year, date_from and date_to combine as an intersection,
    and any of them replaces the 365-day window.

    telescope / camera narrow every number to that equipment's frames, as on
    GET /rigs; an unknown name gives an empty list. include_rigs adds each
    night's per-rig totals with the targets imaged; a night's rigs add up to
    its own frames and seconds (see NightRig).
    """
    first = _parse_night(date_from, "date_from") if date_from is not None else None
    last = _parse_night(date_to, "date_to") if date_to is not None else None

    f = await _rig_frames(session, telescope, camera, named_rigs_only=False)
    where = [f.c.night.isnot(None)]
    if year:
        where.append(func.extract("year", f.c.night) == year)
    if first is not None:
        where.append(f.c.night >= first)
    if last is not None:
        where.append(f.c.night <= last)
    if not year and first is None and last is None:
        # get_calendar's default window, kept to the letter (naive UTC).
        cutoff = dt.datetime.utcnow() - dt.timedelta(days=365)
        where.append(f.c.captured >= cutoff)

    if include_rigs:
        # Night totals, rig totals and per-target rows from one scan.
        # GROUPING() is 1 where a column is rolled up, which is what tells a
        # night row from the rig row of frames naming no telescope or camera,
        # and a rig row from the per-target row of unresolved frames (all of
        # those carry nulls).
        tel_col, cam_col, target_col = f.c.telescope, f.c.camera, f.c.target_id
        is_night = func.grouping(f.c.telescope)
        is_rig = func.grouping(f.c.target_id)
        grouping = [func.grouping_sets(
            tuple_(f.c.night),
            tuple_(f.c.night, f.c.telescope, f.c.camera),
            tuple_(f.c.night, f.c.telescope, f.c.camera, f.c.target_id),
        )]
    else:
        tel_col = cam_col = target_col = null()
        is_night = is_rig = literal(1)
        grouping = [f.c.night]

    rows = (await session.execute(
        select(
            f.c.night,
            tel_col.label("telescope"),
            cam_col.label("camera"),
            target_col.label("target_id"),
            is_night.label("is_night"),
            is_rig.label("is_rig"),
            func.count().label("frames"),
            func.coalesce(func.sum(f.c.exposure), 0).label("seconds"),
            func.count(distinct(f.c.target_id)).label("targets"),
        ).where(*where).group_by(*grouping)
    )).all()

    names: dict = {}
    target_ids = {r.target_id for r in rows if r.target_id is not None}
    if target_ids:
        names = dict((await session.execute(
            select(Target.id, Target.primary_name).where(Target.id.in_(target_ids))
        )).all())

    rigs: dict[tuple, s.NightRig] = {}
    for r in rows:
        if r.is_night:
            continue
        key = (r.night, r.telescope, r.camera)
        rig = rigs.get(key)
        if rig is None:
            rig = rigs[key] = s.NightRig(
                telescope=r.telescope, camera=r.camera, frames=0, integration_seconds=0,
            )
        if r.is_rig:
            rig.frames = r.frames
            rig.integration_seconds = float(r.seconds)
        elif r.target_id is None:
            rig.unresolved_frames = r.frames
            rig.unresolved_integration_seconds = float(r.seconds)
        else:
            rig.targets.append(s.NightRigTarget(
                id=str(r.target_id),
                name=names.get(r.target_id) or str(r.target_id),
                frames=r.frames,
                integration_seconds=float(r.seconds),
            ))

    by_night: dict = {}
    for (night, _, _), rig in rigs.items():
        rig.targets.sort(key=lambda t: (-t.frames, t.name))
        by_night.setdefault(night, []).append(rig)

    return [
        s.Night(
            date=str(r.night),
            integration_seconds=float(r.seconds),
            targets=r.targets,
            frames=r.frames,
            rigs=sorted(
                by_night.get(r.night, []),
                key=lambda g: (-g.frames, g.telescope or "", g.camera or ""),
            ) if include_rigs else None,
        )
        for r in sorted((r for r in rows if r.is_night), key=lambda r: r.night)
    ]


# --- Stats -----------------------------------------------------------------

@router.get("/stats", response_model=s.StatsOverview)
async def stats(session: AsyncSession = Depends(get_session)):
    """Slim library overview. No storage or ingest-history sections."""
    import json

    from app.api.stats import get_stats

    raw = await get_stats(session=session, user=None)
    # get_stats returns a raw JSON Response on a cache hit, a model otherwise.
    data = json.loads(raw.body) if isinstance(raw, Response) else raw.model_dump(mode="json")

    nights = await session.scalar(
        select(func.count(distinct(Image.session_date))).where(
            Image.image_type == "LIGHT", Image.session_date.isnot(None)
        )
    )

    overview = data["overview"]
    coords = data.get("site_coords") or {}
    general = await _general_settings(session)
    site = s.StatsSite(
        latitude=coords.get("latitude"),
        longitude=coords.get("longitude"),
        bortle=general.get("astrobin_bortle"),
    )

    def _equipment(items):
        return [
            s.EquipmentCount(
                name=i["name"],
                frame_count=i["frame_count"],
                integration_seconds=i.get("integration_seconds") or 0,
            )
            for i in items
        ]

    return s.StatsOverview(
        totals=s.StatsTotals(
            targets=overview["target_count"],
            frames=overview["total_frames"],
            integration_seconds=overview["total_integration_seconds"],
            nights=nights or 0,
        ),
        top_targets=[s.V1TopTarget(**t) for t in data["top_targets"]],
        filter_usage=data["filter_usage"],
        cameras=_equipment(data["equipment"]["cameras"]),
        telescopes=_equipment(data["equipment"]["telescopes"]),
        site=site if (site.latitude is not None or site.bortle is not None) else None,
    )


@router.get("/guiding", response_model=s.V1Guiding)
async def guiding(session: AsyncSession = Depends(get_session)):
    from app.api.stats_guiding import get_guiding_stats

    # get_guiding_stats returns the cached dict, so validate back into the
    # internal model before projecting: a shape change upstream then fails
    # here loudly instead of reshaping the public response.
    g = GuidingStatsResponse.model_validate(
        await get_guiding_stats(session=session, user=None)
    )
    return s.V1Guiding(
        unmapped_session_count=g.unmapped_session_count,
        rigs=[
            s.V1GuidingRig(
                telescope=r.telescope,
                session_count=r.session_count,
                gated_session_count=r.gated_session_count,
                guided_hours=r.guided_hours,
                rms_total_arcsec=r.rms_total_arcsec,
                rms_ra_arcsec=r.rms_ra_arcsec,
                rms_dec_arcsec=r.rms_dec_arcsec,
                rms_total_filtered_arcsec=r.rms_total_filtered_arcsec,
                ra_dec_ratio=r.ra_dec_ratio,
                settle_median_s=r.settle_median_s,
                exposure_ms_values=r.exposure_ms_values,
            )
            for r in g.rigs
        ],
        altitude_bands=[
            s.V1GuidingAltitudeBand(
                telescope=b.telescope,
                band=b.band,
                session_count=b.session_count,
                rms_total_arcsec=b.rms_total_arcsec,
                rms_ra_arcsec=b.rms_ra_arcsec,
                rms_dec_arcsec=b.rms_dec_arcsec,
            )
            for b in g.altitude_bands
        ],
    )


# --- Equipment -------------------------------------------------------------
# Queried directly on the request session rather than read out of the cached
# /stats response: that handler fans out over the application's own engine on
# a cache miss and serves from Redis otherwise, so neither its cost nor its
# freshness is this route's to control.

_RIG_LIMIT = 50


def _rounded(value) -> float | None:
    return round(float(value), 2) if value is not None else None


async def _rig_frames(
    session: AsyncSession, telescope: str | None = None, camera: str | None = None,
    named_rigs_only: bool = True,
):
    """LIGHT frames naming both a telescope and a camera, as a subquery whose
    telescope, camera and filter columns are already canonical names.

    named_rigs_only=False keeps the frames that name neither or only one
    (their telescope / camera column is null). A telescope or camera filter
    still drops those, as it can only match a name.

    The alias map is applied per frame here and the callers group on the
    result, so several raw spellings of one rig aggregate as one group and a
    median is one percentile over all of its frames, not a blend of the
    medians of each spelling. Zeros are nulled like the internal stats do: a
    metric of 0 means "not measured" and would drag a median down.
    """
    from app.services.equipment_aliases import _norm_case
    from app.services.normalization import (
        expand_canonical, load_alias_maps, normalize_equipment,
    )

    filter_map, cam_map, tel_map = await load_alias_maps(session)
    where = [Image.image_type == "LIGHT"]
    if named_rigs_only:
        where += [Image.telescope.isnot(None), Image.camera.isnot(None)]
    # A raw spelling and the canonical name both select the whole rig: fold
    # to canonical, then match every spelling stored under it.
    if telescope is not None:
        canonical = normalize_equipment(telescope, tel_map)
        where.append(Image.telescope.in_(expand_canonical(canonical, tel_map)))
    if camera is not None:
        canonical = normalize_equipment(camera, cam_map)
        where.append(Image.camera.in_(expand_canonical(canonical, cam_map)))

    return (
        select(
            _norm_case(Image.telescope, tel_map).label("telescope"),
            _norm_case(Image.camera, cam_map).label("camera"),
            _norm_case(Image.filter_used, filter_map).label("filter"),
            Image.exposure_time.label("exposure"),
            Image.session_date.label("night"),
            Image.capture_date.label("captured"),
            Image.resolved_target_id.label("target_id"),
            func.nullif(Image.median_hfr, 0).label("hfr"),
            # Already arcseconds at rest; never plate-scaled.
            func.nullif(Image.fwhm, 0).label("fwhm"),
            func.nullif(Image.eccentricity, 0).label("ecc"),
            func.nullif(Image.guiding_rms_arcsec, 0).label("guide"),
        )
        .where(*where)
        .subquery()
    )


@router.get("/equipment", response_model=s.EquipmentList)
async def list_equipment(session: AsyncSession = Depends(get_session)):
    """Cameras, telescopes and filters by canonical name, with usage.

    LIGHT frames only, and only frames that name both a telescope and a
    camera, so these names are exactly the ones GET /rigs accepts.
    """
    f = await _rig_frames(session)
    # One scan, three groupings. Telescope and camera are never null in the
    # subquery, so whichever name column a row carries says which grouping it
    # belongs to; the row carrying none is the frames with no filter.
    rows = (await session.execute(
        select(
            f.c.camera, f.c.telescope, f.c.filter,
            func.count().label("frames"),
            func.coalesce(func.sum(f.c.exposure), 0).label("seconds"),
            func.count(distinct(f.c.night)).label("nights"),
        ).group_by(func.grouping_sets(
            tuple_(f.c.camera), tuple_(f.c.telescope), tuple_(f.c.filter),
        ))
    )).all()

    out = s.EquipmentList()
    busiest_first = sorted(
        rows, key=lambda r: (-r.frames, r.camera or r.telescope or r.filter or ""),
    )
    for r in busiest_first:
        usage = dict(frame_count=r.frames, integration_seconds=float(r.seconds))
        if r.camera is not None:
            out.cameras.append(s.EquipmentNights(name=r.camera, nights=r.nights, **usage))
        elif r.telescope is not None:
            out.telescopes.append(s.EquipmentNights(name=r.telescope, nights=r.nights, **usage))
        elif r.filter is not None:
            out.filters.append(s.EquipmentCount(name=r.filter, **usage))
    return out


@router.get("/rigs", response_model=list[s.RigStats])
async def list_rigs(
    telescope: str | None = Query(None, description="Only rigs with this telescope. A raw or a canonical name."),
    camera: str | None = Query(None, description="Only rigs with this camera. A raw or a canonical name."),
    include_filters: bool = Query(False, description="Add a per-filter breakdown to each rig."),
    session: AsyncSession = Depends(get_session),
):
    """Usage and image-quality medians per telescope + camera pair.

    LIGHT frames that name both. median_hfr is in pixels, so it only compares
    rigs that share a plate scale; median_fwhm_arcsec rests on the
    fwhm_frame_count frames that carry a FWHM. Busiest rigs first, at most 50.
    An unknown telescope or camera name gives an empty list.
    """
    f = await _rig_frames(session, telescope, camera)

    def _median(col):
        return func.percentile_cont(0.5).within_group(col)

    if include_filters:
        # Rig totals and their per-filter rows from one scan. GROUPING() is 1
        # on a total row, which is what tells it from the per-filter row of
        # the frames that have no filter (both carry a null filter).
        filter_col, is_total = f.c.filter, func.grouping(f.c.filter)
        grouping = [func.grouping_sets(
            tuple_(f.c.telescope, f.c.camera),
            tuple_(f.c.telescope, f.c.camera, f.c.filter),
        )]
    else:
        filter_col, is_total = null(), literal(1)
        grouping = [f.c.telescope, f.c.camera]

    rows = (await session.execute(
        select(
            f.c.telescope, f.c.camera,
            filter_col.label("filter"),
            is_total.label("is_total"),
            func.count().label("frames"),
            func.coalesce(func.sum(f.c.exposure), 0).label("seconds"),
            func.count(distinct(f.c.night)).label("nights"),
            func.min(f.c.night).label("first_night"),
            func.max(f.c.night).label("last_night"),
            func.count(distinct(f.c.target_id)).label("targets"),
            _median(f.c.hfr).label("med_hfr"),
            _median(f.c.fwhm).label("med_fwhm"),
            func.count(f.c.fwhm).label("fwhm_n"),
            _median(f.c.ecc).label("med_ecc"),
            _median(f.c.guide).label("med_guide"),
        ).group_by(*grouping)
    )).all()

    breakdown: dict[tuple[str, str], list[s.RigFilterStats]] = {}
    for r in sorted(rows, key=lambda r: (-r.frames, r.filter or "")):
        if r.is_total or r.filter is None:
            continue
        breakdown.setdefault((r.telescope, r.camera), []).append(s.RigFilterStats(
            filter=r.filter,
            frames=r.frames,
            integration_seconds=float(r.seconds),
            median_hfr=_rounded(r.med_hfr),
            median_fwhm_arcsec=_rounded(r.med_fwhm),
            median_eccentricity=_rounded(r.med_ecc),
        ))

    totals = sorted(
        (r for r in rows if r.is_total),
        key=lambda r: (-r.frames, r.telescope, r.camera),
    )
    return [
        s.RigStats(
            telescope=r.telescope,
            camera=r.camera,
            frames=r.frames,
            integration_seconds=float(r.seconds),
            nights=r.nights,
            first_night=str(r.first_night) if r.first_night else None,
            last_night=str(r.last_night) if r.last_night else None,
            targets=r.targets,
            median_hfr=_rounded(r.med_hfr),
            median_fwhm_arcsec=_rounded(r.med_fwhm),
            fwhm_frame_count=r.fwhm_n,
            median_eccentricity=_rounded(r.med_ecc),
            median_guiding_rms_arcsec=_rounded(r.med_guide),
            filters=breakdown.get((r.telescope, r.camera), []) if include_filters else None,
        )
        for r in totals[:_RIG_LIMIT]
    ]


# --- Mosaics ---------------------------------------------------------------

@router.get("/mosaics", response_model=list[s.V1MosaicSummary])
async def list_mosaics(session: AsyncSession = Depends(get_session)):
    return [
        s.V1MosaicSummary(
            id=m.id, name=m.name, notes=m.notes, panel_count=m.panel_count,
            total_integration_seconds=m.total_integration_seconds,
            total_frames=m.total_frames, completion_pct=m.completion_pct,
            first_session=m.first_session, last_session=m.last_session,
        )
        for m in await list_mosaic_summaries(session)
    ]


@router.get("/mosaics/{mosaic_id}", response_model=s.MosaicDetail)
async def get_mosaic(
    mosaic_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
):
    from app.api.mosaics import get_mosaic_detail

    d = await get_mosaic_detail(mosaic_id=mosaic_id, session=session, user=None)
    return s.MosaicDetail(
        id=d.id,
        name=d.name,
        notes=d.notes,
        total_integration_seconds=d.total_integration_seconds,
        total_frames=d.total_frames,
        available_filters=d.available_filters,
        panels=[
            s.MosaicPanel(
                panel_id=p.panel_id,
                target_id=p.target_id,
                target_name=p.target_name,
                panel_label=p.panel_label,
                sort_order=p.sort_order,
                position=s.Position(ra=p.ra, dec=p.dec),
                total_integration_seconds=p.total_integration_seconds,
                total_frames=p.total_frames,
                filter_totals=p.filter_distribution,
                last_session_date=p.last_session_date,
            )
            for p in d.panels
        ],
    )


# --- Scan ------------------------------------------------------------------

# Written when a scan that ingested files completes (scan_state.
# check_complete_sync) and never expired, unlike the live state hash, which
# goes 24 hours after completion.
_SCAN_SUMMARY_KEY = "galactilog:scan_summary"


def _last_scan(raw) -> s.ScanLastSummary | None:
    """The stored last-scan summary, or None for anything unreadable.

    Only the model's own fields are copied out, so a key added to the stored
    document later does not reach the public response by default.
    targets_created is left behind on purpose: nothing ever updates it from
    the 0 it is written with, so publishing it would state that no scan has
    ever created a target.
    """
    import json

    if not raw:
        return None
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            return None
        return s.ScanLastSummary(
            **{k: data.get(k) for k in s.ScanLastSummary.model_fields}
        )
    except (TypeError, ValueError):
        return None


@router.get("/scan/status", response_model=s.ScanStatus)
async def scan_status():
    """Live scan progress, plus counts from the last scan that completed.

    Counts only: the list of files that failed (paths and error text) stays
    on the admin API.
    """
    from app.services.scan_state import get_scan_state

    async with async_redis() as r:
        snap = await get_scan_state(r)
        try:
            summary = _last_scan(await r.get(_SCAN_SUMMARY_KEY))
        except Exception:
            # The summary is a courtesy next to the live state just read; it
            # must not turn a status poll into an error.
            logger.debug("v1 scan_status: could not read the scan summary", exc_info=True)
            summary = None
    return s.ScanStatus(
        state=snap.state,
        running=snap.state in ("scanning", "ingesting", "stalled"),
        pending_rescan=snap.pending_rescan,
        started_at=snap.started_at,
        completed_at=snap.completed_at,
        discovered=snap.discovered,
        total=snap.total,
        completed=snap.completed,
        failed=snap.failed,
        cancelled=snap.cancelled,
        new_files=snap.new_files,
        changed_files=snap.changed_files,
        removed=snap.removed,
        skipped_calibration=snap.skipped_calibration,
        csv_enriched=snap.csv_enriched,
        phd2_state=snap.phd2_state,
        phd2_found=snap.phd2_found,
        phd2_checked=snap.phd2_checked,
        phd2_ingested=snap.phd2_ingested,
        phd2_failed=snap.phd2_failed,
        percent=snap.percent,
        message=snap.message,
        last_scan=summary,
    )


@router.post(
    "/scan",
    response_model=s.ScanAccepted,
    status_code=202,
    dependencies=[Depends(require_write_key)],
)
async def start_scan():
    """Start a scan, or record a rescan to run after the one in flight."""
    from app.services.scan_state import request_scan

    return s.ScanAccepted(status=await request_scan())


# --- Act: point a telescope / planetarium ----------------------------------

class PointRequest(BaseModel):
    # Which configured instance to drive. Defaults to the first enabled one.
    instance: str | None = None


async def _instance_url(session: AsyncSession, kind: str, name: str | None) -> str:
    general = await _general_settings(session)
    instances = [
        i for i in general.get(f"{kind}_instances", [])
        if i.get("enabled") and i.get("url")
    ]
    if name:
        instances = [i for i in instances if i.get("name") == name]
    if not instances:
        raise HTTPException(
            status_code=404,
            detail=f"No enabled {kind} instance named {name!r}" if name
            else f"No enabled {kind} instance configured",
        )
    return instances[0]["url"]


async def _pointable(session: AsyncSession, target_id: uuid.UUID) -> Target:
    target = await _require_target(session, target_id)
    if target.ra is None or target.dec is None:
        raise HTTPException(status_code=409, detail="Target has no coordinates")
    return target


@router.post(
    "/targets/{target_id}/point/nina",
    response_model=IntegrationResponse,
    response_model_exclude_none=True,
    dependencies=[Depends(require_write_key)],
)
async def point_nina(
    target_id: uuid.UUID,
    body: PointRequest | None = None,
    session: AsyncSession = Depends(get_session),
):
    from app.api.integrations import NinaRequest, send_to_nina

    target = await _pointable(session, target_id)
    url = await _instance_url(session, "nina", (body or PointRequest()).instance)
    return await send_to_nina(
        NinaRequest(
            url=url, ra=target.ra, dec=target.dec,
            position_angle=target.position_angle,
        ),
        current_user=None,
    )


@router.post(
    "/targets/{target_id}/point/stellarium",
    response_model=IntegrationResponse,
    response_model_exclude_none=True,
    dependencies=[Depends(require_write_key)],
)
async def point_stellarium(
    target_id: uuid.UUID,
    body: PointRequest | None = None,
    session: AsyncSession = Depends(get_session),
):
    from app.api.integrations import StellariumRequest, send_to_stellarium

    target = await _pointable(session, target_id)
    url = await _instance_url(session, "stellarium", (body or PointRequest()).instance)
    return await send_to_stellarium(
        StellariumRequest(
            url=url, ra=target.ra, dec=target.dec,
            target_name=target.primary_name,
        ),
        current_user=None,
    )


# --- Act: notes ------------------------------------------------------------

@router.put(
    "/targets/{target_id}/notes",
    response_model=StatusResponse,
    dependencies=[Depends(require_write_key)],
)
async def put_target_notes(
    target_id: uuid.UUID,
    body: NotesUpdate,
    session: AsyncSession = Depends(get_session),
):
    from app.api.targets import update_target_notes

    await _require_target(session, target_id)
    return await update_target_notes(
        target_id=str(target_id), body=body, session=session, user=None,
    )


@router.put(
    "/targets/{target_id}/sessions/{date}/notes",
    response_model=StatusResponse,
    dependencies=[Depends(require_write_key)],
)
async def put_session_notes(
    target_id: uuid.UUID,
    date: str,
    body: NotesUpdate,
    session: AsyncSession = Depends(get_session),
):
    from app.api.targets import update_session_notes

    await _require_target(session, target_id)
    try:
        return await update_session_notes(
            target_id=str(target_id), date=date, body=body,
            session=session, user=None,
        )
    except ValueError:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")


# Appending is the write to prefer for anything automated: it cannot remove
# or replace what is already in the notes, where the PUT routes above can.

def _api_key_source(key=Depends(require_write_key)) -> str:
    """Who an appended entry is stamped as written by, for a /api/v1 call.

    A dependency rather than something the handlers work out from the request,
    so the MCP tools, which call the handlers as plain functions, pass their
    own source string in its place.
    """
    return f'API key "{key.name}"'


def _notes_too_long() -> HTTPException:
    from app.services.notes_append import NOTES_CEILING

    return HTTPException(
        status_code=409,
        detail=f"Notes are full: appending would pass the {NOTES_CEILING} character limit",
    )


@router.post(
    "/targets/{target_id}/notes/append",
    response_model=s.NotesAppended,
    dependencies=[Depends(require_write_key)],
)
async def append_target_notes(
    target_id: uuid.UUID,
    body: s.NotesAppend,
    source: str = Depends(_api_key_source),
    session: AsyncSession = Depends(get_session),
):
    """Add a dated entry to the end of a target's notes.

    The existing notes are neither returned nor replaceable through this
    route; the response carries only their new total length.
    """
    from app.services.notes_append import NotesTooLong, append_to_target_notes

    try:
        length = await append_to_target_notes(session, target_id, body.text, source)
    except NotesTooLong:
        raise _notes_too_long()
    if length is None:
        raise HTTPException(status_code=404, detail="Target not found")
    return s.NotesAppended(status="ok", notes_length=length)


@router.post(
    "/targets/{target_id}/sessions/{date}/notes/append",
    response_model=s.NotesAppended,
    dependencies=[Depends(require_write_key)],
)
async def append_session_notes(
    target_id: uuid.UUID,
    date: str,
    body: s.NotesAppend,
    source: str = Depends(_api_key_source),
    session: AsyncSession = Depends(get_session),
):
    """Add a dated entry to the end of one night's notes for a target."""
    from datetime import date as date_type

    from app.services.notes_append import (
        NotesTooLong, append_to_session_notes, night_has_frames,
    )

    try:
        session_date = date_type.fromisoformat(date)
    except ValueError:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")
    await _require_target(session, target_id)
    # Notes rows are keyed by date alone, so without this a mistyped date
    # would create a note for a night that no page ever shows.
    if not await night_has_frames(session, target_id, session_date):
        raise HTTPException(status_code=404, detail="No session on that date for this target")
    try:
        length = await append_to_session_notes(
            session, target_id, session_date, body.text, source,
        )
    except NotesTooLong:
        raise _notes_too_long()
    return s.NotesAppended(status="ok", notes_length=length)
