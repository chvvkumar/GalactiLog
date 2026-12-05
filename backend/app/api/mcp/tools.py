"""The tools the MCP endpoint offers, each a thin call into /api/v1.

Every tool goes through a handler in app/api/v1/routes.py rather than a
service or a model, so an AI client can never see more than a /api/v1 key
could: the v1 projection is what keeps filesystem paths and raw FITS headers
off both surfaces. A field added to an internal schema reaches neither until
it is added to app/schemas/v1.py on purpose.

The v1 handlers are called as plain functions, so every parameter is passed
explicitly: their defaults are fastapi.Query objects, not values.

What differs from v1 is shaped for a model's context window rather than a
program's parser:

  * Free text (notes, catalog descriptions) is left out unless the caller asks
    for it with ``include_notes``. When something was left out the result says
    so in ``omitted_text_fields``, so the model knows there is more to fetch.
  * Long lists are opt-in the same way (``include_other_names``), and the
    per-frame tool takes the list of columns it should return.
  * Nulls are dropped and page sizes are capped lower than v1's.
"""

import logging
import uuid
from dataclasses import dataclass
from typing import Annotated, Any, Awaitable, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import routes as v1
from app.models.api_key import ApiKey
from app.schemas import v1 as s
from app.schemas.target import NotesUpdate
from app.services.activity import emit

logger = logging.getLogger(__name__)

# Longest free-text value handed to a model in one field. Notes are typed by a
# person and are normally a few lines; the cap only bounds the odd pasted log.
TEXT_LIMIT = 4000

_DATE = r"^\d{4}-\d{2}-\d{2}$"

_FRAME_FIELDS = tuple(f for f in s.Frame.model_fields if f != "id")
_DEFAULT_FRAME_FIELDS = (
    "capture_time", "session_date", "filter", "exposure_seconds", "hfr",
    "fwhm_arcsec", "eccentricity", "star_count", "guiding_rms_arcsec",
)
FrameField = Literal[*_FRAME_FIELDS]  # type: ignore[valid-type]

# Taken from the v1 route rather than repeated, so the names a model is
# offered are exactly the ones the route accepts.
FrameSort = Literal[*v1.FRAME_SORT_COLUMNS]  # type: ignore[valid-type]
FrameMetric = Literal[*v1.FRAME_METRICS]  # type: ignore[valid-type]
ObjectType = Literal[*v1.TARGET_OBJECT_TYPES]  # type: ignore[valid-type]
Catalog = Literal[*v1.TARGET_CATALOGS]  # type: ignore[valid-type]


def _dump(model: BaseModel) -> dict:
    return model.model_dump(mode="json", exclude_none=True)


def _text(data: dict, fields: tuple[str, ...], include: bool) -> dict:
    """Apply the caller's choice about free text to one result object.

    Left out: the field is removed and named in ``omitted_text_fields``.
    Included: returned, cut at TEXT_LIMIT with ``<field>_truncated`` set.
    """
    for name in fields:
        value = data.pop(name, None)
        if not value:
            continue
        if not include:
            data.setdefault("omitted_text_fields", []).append(name)
        elif len(value) > TEXT_LIMIT:
            data[name] = value[:TEXT_LIMIT]
            data[f"{name}_truncated"] = True
        else:
            data[name] = value
    return data


class _Args(BaseModel):
    # A misspelled argument is reported back to the model instead of being
    # silently ignored, so it can correct the call.
    model_config = ConfigDict(extra="forbid")


class NoArgs(_Args):
    pass


# --- Read tools ------------------------------------------------------------

class SearchTargetsArgs(_Args):
    query: str = Field(min_length=1, description="Name, alias or catalog id, e.g. 'M 31', 'Heart Nebula', 'NGC 7000'.")
    limit: int = Field(10, ge=1, le=50)


async def search_targets(a: SearchTargetsArgs, session: AsyncSession, key: ApiKey) -> dict:
    hits = await v1.search(q=a.query, limit=a.limit, session=session)
    return {"items": [_dump(h) for h in hits]}


class ListTargetsArgs(_Args):
    page: int = Field(1, ge=1)
    page_size: int = Field(25, ge=1, le=100)
    sort_by: Literal["integration", "lastSession", "name", "equipment"] = "integration"
    sort_dir: Literal["asc", "desc"] = "desc"
    include_other_names: bool = Field(
        False, description="Also return each target's aliases. Off by default: the lists are long.",
    )
    camera: str | None = Field(
        None, min_length=1, description="Only frames from this camera. Names are in get_library_stats.",
    )
    telescope: str | None = Field(
        None, min_length=1, description="Only frames from this telescope. Names are in get_library_stats.",
    )
    # No comma inside a name: the list travels to v1 comma-separated.
    filters: list[Annotated[str, Field(min_length=1, max_length=50, pattern=r"^[^,]+$")]] | None = Field(
        None, min_length=1, max_length=10,
        description="Only frames shot through any of these filters, e.g. ['Ha', 'OIII']. "
                    "Names are in get_library_stats.",
    )
    date_from: str | None = Field(None, pattern=_DATE, description="Only nights on or after this, YYYY-MM-DD.")
    date_to: str | None = Field(None, pattern=_DATE, description="Only nights on or before this, YYYY-MM-DD.")
    object_types: list[ObjectType] | None = Field(
        None, min_length=1, description="Only targets in any of these categories.",
    )
    catalog: Catalog | None = Field(None, description="Only targets that belong to this catalog.")
    avg_hfr_min: float | None = Field(None, description="Target's average HFR, in pixels, at least this.")
    avg_hfr_max: float | None = Field(None, description="Target's average HFR, in pixels, at most this.")
    avg_fwhm_arcsec_min: float | None = None
    avg_fwhm_arcsec_max: float | None = None
    avg_eccentricity_min: float | None = None
    avg_eccentricity_max: float | None = None
    avg_star_count_min: float | None = None
    avg_star_count_max: float | None = None
    avg_guiding_rms_arcsec_min: float | None = None
    avg_guiding_rms_arcsec_max: float | None = None
    avg_airmass_min: float | None = None
    avg_airmass_max: float | None = None


async def list_targets(a: ListTargetsArgs, session: AsyncSession, key: ApiKey) -> dict:
    page = await v1.list_targets(
        page=a.page, page_size=a.page_size, sort_by=a.sort_by,
        sort_dir=a.sort_dir,
        camera=a.camera, telescope=a.telescope,
        filters=",".join(a.filters) if a.filters else None,
        date_from=a.date_from, date_to=a.date_to,
        object_type=",".join(a.object_types) if a.object_types else None,
        catalog=a.catalog,
        hfr_min=a.avg_hfr_min, hfr_max=a.avg_hfr_max,
        fwhm_min=a.avg_fwhm_arcsec_min, fwhm_max=a.avg_fwhm_arcsec_max,
        eccentricity_min=a.avg_eccentricity_min, eccentricity_max=a.avg_eccentricity_max,
        stars_min=a.avg_star_count_min, stars_max=a.avg_star_count_max,
        guiding_rms_min=a.avg_guiding_rms_arcsec_min, guiding_rms_max=a.avg_guiding_rms_arcsec_max,
        airmass_min=a.avg_airmass_min, airmass_max=a.avg_airmass_max,
        session=session,
    )
    data = _dump(page)
    if not a.include_other_names:
        for item in data["items"]:
            item.pop("other_names", None)
    return data


class GetTargetArgs(_Args):
    target_id: uuid.UUID = Field(description="Target id from search_targets or list_targets.")
    include_notes: bool = Field(
        False, description="Also return the user's notes and the catalog description text.",
    )


async def get_target(a: GetTargetArgs, session: AsyncSession, key: ApiKey) -> dict:
    detail = await v1.get_target(target_id=a.target_id, session=session)
    return _text(_dump(detail), ("notes", "catalog_description", "catalog_notes"), a.include_notes)


class TargetIdArgs(_Args):
    target_id: uuid.UUID = Field(description="Target id from search_targets or list_targets.")


async def list_target_sessions(a: TargetIdArgs, session: AsyncSession, key: ApiKey) -> dict:
    nights = await v1.list_target_sessions(target_id=a.target_id, session=session)
    return {"items": [_dump(n) for n in nights]}


class GetSessionArgs(_Args):
    target_id: uuid.UUID
    date: str = Field(pattern=_DATE, description="Session night, YYYY-MM-DD, from list_target_sessions.")
    include_notes: bool = Field(False, description="Also return the user's notes for this night.")


async def get_session(a: GetSessionArgs, session: AsyncSession, key: ApiKey) -> dict:
    detail = await v1.get_target_session(target_id=a.target_id, date=a.date, session=session)
    return _text(_dump(detail), ("notes",), a.include_notes)


class ListTargetFramesArgs(_Args):
    target_id: uuid.UUID
    page: int = Field(1, ge=1)
    page_size: int = Field(100, ge=1, le=200)
    fields: list[FrameField] = Field(
        default_factory=lambda: list(_DEFAULT_FRAME_FIELDS),
        min_length=1,
        description=(
            "Columns to return per frame. Ask only for what the question needs: "
            "a target can have thousands of frames. Defaults to "
            + ", ".join(_DEFAULT_FRAME_FIELDS) + ". "
            "Pointing is available on request: ra / dec (frame centre, J2000 "
            "degrees) and rotator_angle (the rotator's mechanical angle from the "
            "header, not a plate-solved position angle); together they group "
            "frames into framings or mosaic panels."
        ),
    )
    date: str | None = Field(
        None, pattern=_DATE, description="Only this session night, YYYY-MM-DD, from list_target_sessions.",
    )
    date_from: str | None = Field(
        None, pattern=_DATE, description="Only nights on or after this, YYYY-MM-DD. Not with `date`.",
    )
    date_to: str | None = Field(
        None, pattern=_DATE, description="Only nights on or before this, YYYY-MM-DD. Not with `date`.",
    )
    filter: str | None = Field(None, min_length=1, max_length=50, description="Only this filter, e.g. 'Ha'.")
    sort_by: FrameSort = Field(
        "capture_time", description="Frames with no value for the sort column come last.",
    )
    sort_dir: Literal["asc", "desc"] = "asc"
    metric: FrameMetric | None = Field(
        None, description="The measurement min_value / max_value apply to.",
    )
    min_value: float | None = Field(None, description="Keep frames where `metric` is at least this.")
    max_value: float | None = Field(None, description="Keep frames where `metric` is at most this.")

    @model_validator(mode="after")
    def _range_needs_a_metric(self):
        if self.metric is None and (self.min_value is not None or self.max_value is not None):
            raise ValueError("min_value and max_value need `metric` to say what they bound")
        return self

    @model_validator(mode="after")
    def _one_night_or_a_range(self):
        if self.date is not None and (self.date_from is not None or self.date_to is not None):
            raise ValueError("give either `date` or `date_from` / `date_to`, not both")
        return self


async def list_target_frames(a: ListTargetFramesArgs, session: AsyncSession, key: ApiKey) -> dict:
    page = await v1.list_target_frames(
        target_id=a.target_id, page=a.page, page_size=a.page_size,
        date=a.date, date_from=a.date_from, date_to=a.date_to,
        filter=a.filter, sort_by=a.sort_by, sort_dir=a.sort_dir,
        metric=a.metric, min_value=a.min_value, max_value=a.max_value,
        session=session,
    )
    wanted = set(a.fields)
    # A result ordered or cut by a column the model cannot see reads as
    # arbitrary, so that column comes along even when `fields` left it out.
    if a.sort_by != "capture_time":
        wanted.add(a.sort_by)
    if a.metric is not None:
        wanted.add(a.metric)
    data = _dump(page)
    data["items"] = [{k: v for k, v in f.items() if k in wanted} for f in data["items"]]
    return data


class ExportArgs(_Args):
    target_id: uuid.UUID
    dates: list[str] | None = Field(
        None, description="Only these nights (YYYY-MM-DD). Omit for every night.",
    )


async def get_acquisition_export(a: ExportArgs, session: AsyncSession, key: ApiKey) -> dict:
    export = await v1.export_target(
        target_id=a.target_id,
        sessions=",".join(a.dates) if a.dates else None,
        session=session,
    )
    return _dump(export)


class ListNightsArgs(_Args):
    year: int | None = Field(
        None, ge=1990, le=2200,
        description="Only this year. With no year and no dates, the last 365 days.",
    )
    date_from: str | None = Field(None, pattern=_DATE, description="Only nights on or after this, YYYY-MM-DD.")
    date_to: str | None = Field(None, pattern=_DATE, description="Only nights on or before this, YYYY-MM-DD.")
    telescope: str | None = Field(
        None, min_length=1, max_length=255,
        description="Only frames from this telescope, by a name from list_equipment.",
    )
    camera: str | None = Field(
        None, min_length=1, max_length=255,
        description="Only frames from this camera, by a name from list_equipment.",
    )
    include_rigs: bool = Field(
        False, description="Also say what each telescope + camera pair got each night, per target.",
    )


async def list_nights(a: ListNightsArgs, session: AsyncSession, key: ApiKey) -> dict:
    nights = await v1.list_nights(
        year=a.year, date_from=a.date_from, date_to=a.date_to,
        telescope=a.telescope, camera=a.camera,
        include_rigs=a.include_rigs, session=session,
    )
    return {"items": [_dump(n) for n in nights]}


async def get_library_stats(a: NoArgs, session: AsyncSession, key: ApiKey) -> dict:
    return _dump(await v1.stats(session=session))


async def get_guiding_stats(a: NoArgs, session: AsyncSession, key: ApiKey) -> dict:
    return _dump(await v1.guiding(session=session))


async def list_equipment(a: NoArgs, session: AsyncSession, key: ApiKey) -> dict:
    return _dump(await v1.list_equipment(session=session))


class RigStatsArgs(_Args):
    telescope: str | None = Field(
        None, min_length=1, max_length=255,
        description="Only rigs with this telescope, by a name from list_equipment.",
    )
    camera: str | None = Field(
        None, min_length=1, max_length=255,
        description="Only rigs with this camera, by a name from list_equipment.",
    )
    include_filters: bool = Field(
        False, description="Also break each rig's numbers down per filter.",
    )


async def get_rig_stats(a: RigStatsArgs, session: AsyncSession, key: ApiKey) -> dict:
    rigs = await v1.list_rigs(
        telescope=a.telescope, camera=a.camera,
        include_filters=a.include_filters, session=session,
    )
    return {"items": [_dump(r) for r in rigs]}


class TargetIntegrationArgs(_Args):
    target_id: uuid.UUID = Field(description="Target id from search_targets or list_targets.")
    date_from: str | None = Field(None, pattern=_DATE, description="Only nights on or after this, YYYY-MM-DD.")
    date_to: str | None = Field(None, pattern=_DATE, description="Only nights on or before this, YYYY-MM-DD.")
    telescope: str | None = Field(
        None, min_length=1, max_length=255, description="Only this telescope, by a name from list_equipment.",
    )
    camera: str | None = Field(
        None, min_length=1, max_length=255, description="Only this camera, by a name from list_equipment.",
    )
    filter: str | None = Field(None, min_length=1, max_length=50, description="Only this filter, e.g. 'Ha'.")
    max_hfr: float | None = Field(
        None, description="Usable only at or below this HFR, in PIXELS: choose it per rig.",
    )
    max_fwhm: float | None = Field(None, description="Usable only at or below this FWHM, arcseconds.")
    max_eccentricity: float | None = Field(None, description="Usable only at or below this eccentricity.")
    min_stars: int | None = Field(None, description="Usable only with at least this many detected stars.")
    max_guiding_rms: float | None = Field(
        None, description="Usable only at or below this total guiding RMS, arcseconds.",
    )
    max_airmass: float | None = Field(None, description="Usable only at or below this airmass.")


async def get_target_integration(a: TargetIntegrationArgs, session: AsyncSession, key: ApiKey) -> dict:
    out = await v1.get_target_integration(
        target_id=a.target_id, date_from=a.date_from, date_to=a.date_to,
        telescope=a.telescope, camera=a.camera, filter=a.filter,
        max_hfr=a.max_hfr, max_fwhm=a.max_fwhm, max_eccentricity=a.max_eccentricity,
        min_stars=a.min_stars, max_guiding_rms=a.max_guiding_rms, max_airmass=a.max_airmass,
        session=session,
    )
    data = _dump(out)
    # With no cuts the per-metric counts are empty on every group: noise.
    for obj in (data, *data.get("groups", [])):
        if not obj.get("unmeasured_by_metric"):
            obj.pop("unmeasured_by_metric", None)
    return data


class ListMosaicsArgs(_Args):
    include_notes: bool = Field(False, description="Also return each mosaic's notes.")


async def list_mosaics(a: ListMosaicsArgs, session: AsyncSession, key: ApiKey) -> dict:
    mosaics = await v1.list_mosaics(session=session)
    return {"items": [_text(_dump(m), ("notes",), a.include_notes) for m in mosaics]}


class GetMosaicArgs(_Args):
    mosaic_id: uuid.UUID = Field(description="Mosaic id from list_mosaics.")
    include_notes: bool = Field(False, description="Also return the mosaic's notes.")


async def get_mosaic(a: GetMosaicArgs, session: AsyncSession, key: ApiKey) -> dict:
    detail = await v1.get_mosaic(mosaic_id=a.mosaic_id, session=session)
    return _text(_dump(detail), ("notes",), a.include_notes)


async def get_scan_status(a: NoArgs, session: AsyncSession, key: ApiKey) -> dict:
    return _dump(await v1.scan_status())


# --- Write tools -----------------------------------------------------------

async def _record(session: AsyncSession, key: ApiKey, message: str, details: dict) -> None:
    """Put a write made through MCP in the activity log, attributed to the key.

    Best effort: the change has already been committed, so a failure to log it
    must not turn a successful tool call into an error the model would retry.
    """
    try:
        await emit(
            session, category="user_action", severity="info",
            event_type="mcp_tool_call", message=message,
            details={**details, "key_prefix": key.prefix},
            actor=f"mcp:{key.name}",
        )
    except Exception:
        logger.warning("Failed to record MCP tool call in the activity log", exc_info=True)


def _mcp_source(key: ApiKey) -> str:
    # Stamped on every entry an append tool writes, so the user can tell what
    # a model added from what they typed themselves.
    return f'MCP key "{key.name}"'


class AppendTargetNoteArgs(_Args):
    target_id: uuid.UUID
    text: s.NoteText = Field(
        description=(
            "The entry to add, 1 to 2000 characters. Stored after the existing "
            "notes with today's date and this key's name in front of it."
        ),
    )


async def append_target_note(a: AppendTargetNoteArgs, session: AsyncSession, key: ApiKey) -> dict:
    out = await v1.append_target_notes(
        target_id=a.target_id, body=s.NotesAppend(text=a.text),
        source=_mcp_source(key), session=session,
    )
    await _record(
        session, key, "Target notes appended to through MCP",
        {"tool": "append_target_note", "target_id": str(a.target_id), "chars": len(a.text)},
    )
    return _dump(out)


class AppendSessionNoteArgs(_Args):
    target_id: uuid.UUID
    date: str = Field(pattern=_DATE, description="Session night, YYYY-MM-DD, from list_target_sessions.")
    text: s.NoteText = Field(
        description=(
            "The entry to add, 1 to 2000 characters. Stored after the night's "
            "existing notes with today's date and this key's name in front of it."
        ),
    )


async def append_session_note(a: AppendSessionNoteArgs, session: AsyncSession, key: ApiKey) -> dict:
    out = await v1.append_session_notes(
        target_id=a.target_id, date=a.date, body=s.NotesAppend(text=a.text),
        source=_mcp_source(key), session=session,
    )
    await _record(
        session, key, f"Session notes for {a.date} appended to through MCP",
        {
            "tool": "append_session_note", "target_id": str(a.target_id),
            "date": a.date, "chars": len(a.text),
        },
    )
    return _dump(out)


class SetTargetNotesArgs(_Args):
    target_id: uuid.UUID
    notes: str = Field(
        max_length=20000,
        description="The complete new notes. Replaces what is there; an empty string clears it.",
    )


async def set_target_notes(a: SetTargetNotesArgs, session: AsyncSession, key: ApiKey) -> dict:
    await v1.put_target_notes(
        target_id=a.target_id, body=NotesUpdate(notes=a.notes), session=session,
    )
    await _record(
        session, key, "Target notes updated through MCP",
        {"tool": "set_target_notes", "target_id": str(a.target_id)},
    )
    return {"status": "ok"}


class SetSessionNotesArgs(_Args):
    target_id: uuid.UUID
    date: str = Field(pattern=_DATE, description="Session night, YYYY-MM-DD.")
    notes: str = Field(
        max_length=20000,
        description="The complete new notes. Replaces what is there; an empty string clears it.",
    )


async def set_session_notes(a: SetSessionNotesArgs, session: AsyncSession, key: ApiKey) -> dict:
    await v1.put_session_notes(
        target_id=a.target_id, date=a.date, body=NotesUpdate(notes=a.notes),
        session=session,
    )
    await _record(
        session, key, f"Session notes for {a.date} updated through MCP",
        {"tool": "set_session_notes", "target_id": str(a.target_id), "date": a.date},
    )
    return {"status": "ok"}


async def start_scan(a: NoArgs, session: AsyncSession, key: ApiKey) -> dict:
    accepted = await v1.start_scan()
    await _record(
        session, key, "Library scan requested through MCP",
        {"tool": "start_scan", "status": accepted.status},
    )
    return _dump(accepted)


# --- Registry --------------------------------------------------------------

@dataclass(frozen=True)
class Tool:
    name: str
    title: str
    description: str
    args: type[_Args]
    handler: Callable[[Any, AsyncSession, ApiKey], Awaitable[dict]]
    # A write tool is offered to, and callable by, write-enabled keys only.
    write: bool = False
    # Whether repeating the call changes nothing further (MCP idempotentHint).
    idempotent: bool = True
    # Whether the call can overwrite existing data (MCP destructiveHint).
    destructive: bool = False

    def describe(self) -> dict:
        schema = self.args.model_json_schema()
        schema.pop("title", None)
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": schema,
            "annotations": {
                "title": self.title,
                "readOnlyHint": not self.write,
                "destructiveHint": self.destructive,
                "idempotentHint": self.idempotent,
                # Every tool reads or writes this one library, nothing beyond it.
                "openWorldHint": False,
            },
        }


_TOOLS = [
    Tool("search_targets", "Search targets",
         "Find imaged targets by name, alias or catalog id. Start here to turn "
         "a name into the target_id the other tools take.",
         SearchTargetsArgs, search_targets),
    Tool("list_targets", "List targets",
         "Page through imaged targets with total integration time, frame "
         "count, per-filter seconds, equipment and first/last night. Can be "
         "filtered by camera, telescope, filters, date range, object type, "
         "catalog and image-quality ranges; camera, telescope and filter names "
         "come from get_library_stats, and one nobody used matches nothing. "
         "With a camera, telescope, filter or date filter each target's totals "
         "cover only the matching frames, and the result says so in "
         "totals_scope. The avg_* ranges compare each target's average over "
         "those frames, so they pick targets, not frames.",
         ListTargetsArgs, list_targets),
    Tool("get_target", "Get target",
         "One target in full: coordinates, catalog data, totals and average "
         "image quality (HFR, FWHM, eccentricity, guiding RMS).",
         GetTargetArgs, get_target),
    Tool("list_target_sessions", "List a target's nights",
         "Every night a target was imaged, with frames, integration seconds, "
         "filters and equipment per night.",
         TargetIdArgs, list_target_sessions),
    Tool("get_session", "Get one night of a target",
         "One night's detail for a target: per-filter breakdown, camera "
         "settings, image quality medians and weather. `guiding` is the "
         "night's PHD2 rollup for that telescope (RMS total/RA/Dec in "
         "arcseconds, dropped frames, dithers, settle time, calibration "
         "warnings); it is absent when no guide log covers the night.",
         GetSessionArgs, get_session),
    Tool("list_target_frames", "List a target's frames",
         "Per-frame measurements for a target's light frames, paged, in "
         "capture order unless `sort_by` says otherwise. Narrow to one night "
         "with `date` or a range of nights with `date_from` / `date_to`, to "
         "one filter with `filter`, and to a range of one "
         "measurement with `metric` plus `min_value` / `max_value`; a range "
         "drops frames where that measurement is null. Choose the columns "
         "with `fields`; ra, dec and rotator_angle give each frame's pointing "
         "for grouping frames into framings.",
         ListTargetFramesArgs, list_target_frames),
    Tool("get_acquisition_export", "Get acquisition table",
         "AstroBin-style acquisition summary for a target: one row per night "
         "and filter, plus calibration frame counts and Bortle class.",
         ExportArgs, get_acquisition_export),
    Tool("list_nights", "List imaging nights",
         "The imaging calendar: every night with integration seconds, targets "
         "and frames, oldest first. Without `year` or dates it covers the last "
         "365 days; `year`, `date_from` and `date_to` (YYYY-MM-DD, inclusive) "
         "combine, so date_from = date_to picks one night. `telescope` / "
         "`camera` count only that equipment's frames. `include_rigs` adds "
         "`rigs` per night: frames and integration seconds per telescope + "
         "camera pair, with the targets each imaged. A rig without a "
         "`telescope` or `camera` is frames that do not name one; "
         "`unresolved_frames` are frames matched to no target. A night's "
         "rigs add up to its totals.",
         ListNightsArgs, list_nights),
    Tool("get_library_stats", "Get library statistics",
         "Whole-library overview: totals, top targets, integration per filter, "
         "cameras, telescopes and observing site.",
         NoArgs, get_library_stats),
    Tool("get_guiding_stats", "Get guiding statistics",
         "Guiding performance per telescope from PHD2 logs: RMS total/RA/Dec, "
         "settle time, and RMS by altitude band.",
         NoArgs, get_guiding_stats),
    Tool("list_equipment", "List equipment",
         "Every camera, telescope and filter in the library by its canonical "
         "name, with frames, integration seconds and (cameras, telescopes) "
         "nights used. Counts light frames that name both a telescope and a "
         "camera. Use these names with get_rig_stats.",
         NoArgs, list_equipment),
    Tool("get_rig_stats", "Get rig statistics",
         "Usage and image quality per telescope + camera pair: frames, "
         "integration seconds, nights, first/last night, targets, and median "
         "HFR, FWHM, eccentricity and guiding RMS, busiest rig first (at most "
         "50). Light frames that name both a telescope and a camera. "
         "median_hfr is in pixels, so it is not comparable between rigs with "
         "different plate scales; median_fwhm_arcsec is, but only some frames "
         "carry a FWHM and fwhm_frame_count says how many the median rests "
         "on. Narrow with `telescope` / `camera` (an unknown name gives an "
         "empty list); `include_filters` adds a per-filter breakdown.",
         RigStatsArgs, get_rig_stats),
    Tool("get_target_integration", "Get a target's usable integration",
         "A target's light-frame integration per telescope + camera + filter, "
         "raw and after quality cuts: frames and seconds, then usable_frames "
         "and usable_seconds for the frames passing EVERY cut given (max_hfr, "
         "max_fwhm, max_eccentricity, min_stars, max_guiding_rms, "
         "max_airmass), plus overall totals. This is the tool for 'how many "
         "usable hours' questions; do not page list_target_frames to count "
         "them. HFR is in pixels, so the same value means different seeing on "
         "rigs with different plate scales: that is why results are per rig, "
         "and a max_hfr cut is best chosen for one rig (narrow with "
         "`telescope` / `camera`). FWHM and guiding RMS are arcseconds. Every "
         "frame is exactly one of usable, rejected (measured, failed a cut) or "
         "unmeasured (no value for a cut's metric, so NOT counted as usable). "
         "Rigs that never recorded a metric show up as unmeasured, not "
         "rejected: report those as unmeasured rather than bad. "
         "unmeasured_by_metric names the metric each was missing. A 0 HFR, "
         "FWHM, eccentricity or guiding RMS counts as no value. Narrow with "
         "date_from / date_to (inclusive) and `filter`.",
         TargetIntegrationArgs, get_target_integration),
    Tool("list_mosaics", "List mosaics",
         "Mosaic projects with panel count, totals and completion percentage.",
         ListMosaicsArgs, list_mosaics),
    Tool("get_mosaic", "Get mosaic",
         "One mosaic with per-panel integration, frames and filter totals.",
         GetMosaicArgs, get_mosaic),
    Tool("get_scan_status", "Get scan status",
         "Whether a library scan is running and how far it is: files "
         "discovered, new, changed, ingested, failed, removed and skipped, "
         "plus the PHD2 guide-log pass (phd2_state is 'pending' or 'running' "
         "until its counts are final). The live counters expire a day after "
         "a scan; `last_scan` keeps the counts of the last scan that "
         "ingested files and completed, so a later scan that found nothing "
         "new or was stopped does not replace it. Counts only, no file names.",
         NoArgs, get_scan_status),
    Tool("append_target_note", "Add to target notes",
         "Add an entry to the end of a target's notes. Existing notes are kept "
         "untouched and the entry is stamped with today's date and this key's "
         "name. This is the tool to use for writing notes on a target.",
         AppendTargetNoteArgs, append_target_note, write=True, idempotent=False),
    Tool("append_session_note", "Add to session notes",
         "Add an entry to the end of the notes on one night of a target. "
         "Existing notes are kept untouched and the entry is stamped with "
         "today's date and this key's name. This is the tool to use for "
         "writing notes on a night.",
         AppendSessionNoteArgs, append_session_note, write=True, idempotent=False),
    Tool("set_target_notes", "Replace target notes",
         "Replace ALL the notes on a target, discarding what is there. Only "
         "when the user explicitly asks to rewrite or clear the notes; to add "
         "something use append_target_note. Read the notes first with "
         "get_target(include_notes=true) and send the full text to keep.",
         SetTargetNotesArgs, set_target_notes, write=True, destructive=True),
    Tool("set_session_notes", "Replace session notes",
         "Replace ALL the notes on one night of a target, discarding what is "
         "there. Only when the user explicitly asks to rewrite or clear the "
         "notes; to add something use append_session_note. Read the notes "
         "first with get_session(include_notes=true) and send the full text "
         "to keep.",
         SetSessionNotesArgs, set_session_notes, write=True, destructive=True),
    Tool("start_scan", "Start a library scan",
         "Scan the FITS library for new files. If a scan is already running, "
         "one more is queued to follow it. Check progress with get_scan_status.",
         NoArgs, start_scan, write=True, idempotent=False),
]

TOOLS: dict[str, Tool] = {t.name: t for t in _TOOLS}


def tools_for(key: ApiKey) -> list[Tool]:
    """The tools a key may see and call: write tools need a write-enabled key."""
    return [t for t in _TOOLS if key.can_write or not t.write]
