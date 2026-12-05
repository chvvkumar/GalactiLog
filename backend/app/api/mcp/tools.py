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
from typing import Any, Awaitable, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field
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


async def list_targets(a: ListTargetsArgs, session: AsyncSession, key: ApiKey) -> dict:
    page = await v1.list_targets(
        page=a.page, page_size=a.page_size, sort_by=a.sort_by,
        sort_dir=a.sort_dir, session=session,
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
            + ", ".join(_DEFAULT_FRAME_FIELDS) + "."
        ),
    )


async def list_target_frames(a: ListTargetFramesArgs, session: AsyncSession, key: ApiKey) -> dict:
    page = await v1.list_target_frames(
        target_id=a.target_id, page=a.page, page_size=a.page_size, session=session,
    )
    wanted = set(a.fields)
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
    year: int | None = Field(None, ge=1990, le=2200, description="Only this year. Omit for every year.")


async def list_nights(a: ListNightsArgs, session: AsyncSession, key: ApiKey) -> dict:
    nights = await v1.list_nights(year=a.year, session=session)
    return {"items": [_dump(n) for n in nights]}


async def get_library_stats(a: NoArgs, session: AsyncSession, key: ApiKey) -> dict:
    return _dump(await v1.stats(session=session))


async def get_guiding_stats(a: NoArgs, session: AsyncSession, key: ApiKey) -> dict:
    return _dump(await v1.guiding(session=session))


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
         "Page through every imaged target with total integration time, frame "
         "count, per-filter seconds, equipment and first/last night.",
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
         "settings, image quality medians, guiding and weather.",
         GetSessionArgs, get_session),
    Tool("list_target_frames", "List a target's frames",
         "Per-frame measurements for a target's light frames in capture order, "
         "paged. Choose the columns with `fields`.",
         ListTargetFramesArgs, list_target_frames),
    Tool("get_acquisition_export", "Get acquisition table",
         "AstroBin-style acquisition summary for a target: one row per night "
         "and filter, plus calibration frame counts and Bortle class.",
         ExportArgs, get_acquisition_export),
    Tool("list_nights", "List imaging nights",
         "The imaging calendar: every night with integration seconds, targets "
         "and frames. Optionally one year.",
         ListNightsArgs, list_nights),
    Tool("get_library_stats", "Get library statistics",
         "Whole-library overview: totals, top targets, integration per filter, "
         "cameras, telescopes and observing site.",
         NoArgs, get_library_stats),
    Tool("get_guiding_stats", "Get guiding statistics",
         "Guiding performance per telescope from PHD2 logs: RMS total/RA/Dec, "
         "settle time, and RMS by altitude band.",
         NoArgs, get_guiding_stats),
    Tool("list_mosaics", "List mosaics",
         "Mosaic projects with panel count, totals and completion percentage.",
         ListMosaicsArgs, list_mosaics),
    Tool("get_mosaic", "Get mosaic",
         "One mosaic with per-panel integration, frames and filter totals.",
         GetMosaicArgs, get_mosaic),
    Tool("get_scan_status", "Get scan status",
         "Whether a library scan is running, and its progress.",
         NoArgs, get_scan_status),
    Tool("set_target_notes", "Set target notes",
         "Replace the notes on a target. This overwrites the existing notes: "
         "read them first with get_target(include_notes=true) and send the "
         "full text you want kept.",
         SetTargetNotesArgs, set_target_notes, write=True, destructive=True),
    Tool("set_session_notes", "Set session notes",
         "Replace the notes on one night of a target. This overwrites the "
         "existing notes: read them first with get_session(include_notes=true) "
         "and send the full text you want kept.",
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
