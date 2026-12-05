"""Append an entry to a target's or a night's notes without reading them first.

Exists for callers that should be able to add to notes but not wipe them: an
AI client holding a write key, or a script. The replace routes need the caller
to read the notes, splice the new text in and send everything back, and a
caller that skips the read (or reads a truncated copy) destroys what was
there. Here the old text never leaves the database: each append is one
statement that concatenates in place, so two concurrent appends both land and
nothing a caller sends can shorten the notes.

The stored entry is built here, not by the caller: a stamp with today's UTC
date and who wrote it, then the text. The stamp is how the user later tells
their own notes from what a key added.
"""

import uuid
from datetime import date, datetime, timezone

from sqlalchemy import case, exists, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Image, Target
from app.models.session_note import SessionNote

# Longest the notes on one target or one night may grow to by appending.
# Appends cannot remove anything, so without a ceiling a looping client would
# grow a row without bound.
NOTES_CEILING = 50_000

# Between the existing notes and a new entry: a blank line, so entries read as
# separate paragraphs in the notes editor.
SEPARATOR = "\n\n"


class NotesTooLong(Exception):
    """The append would take the notes past NOTES_CEILING. Nothing was written."""


def build_entry(text: str, source: str, today: date | None = None) -> str:
    """The text as it is stored: ``[2026-12-04 via <source>] <text>``."""
    text = text.strip()
    if not text:
        raise ValueError("text must not be empty")
    day = today or datetime.now(timezone.utc).date()
    # The source carries a key name typed by an admin. Collapsing whitespace
    # keeps the stamp on one line whatever the name holds.
    return f"[{day.isoformat()} via {' '.join(source.split())}] {text}"


def target_append_stmt(target_id: uuid.UUID, entry: str):
    appended = case(
        (func.coalesce(Target.notes, "") == "", entry),
        else_=Target.notes + SEPARATOR + entry,
    )
    return (
        update(Target)
        # The ceiling is part of the WHERE, so it is judged against the notes
        # as they are when the row is locked, not as some earlier read saw them.
        .where(Target.id == target_id, func.char_length(appended) <= NOTES_CEILING)
        .values(notes=appended)
        .returning(func.char_length(Target.notes))
        # The session's copy of the row is refreshed by hand below; the ORM
        # cannot evaluate this expression in Python to do it itself.
        .execution_options(synchronize_session=False)
    )


def session_append_stmt(target_id: uuid.UUID, session_date: date, entry: str):
    combined = SessionNote.notes + SEPARATOR + entry
    return (
        pg_insert(SessionNote)
        .values(id=uuid.uuid4(), target_id=target_id, session_date=session_date, notes=entry)
        .on_conflict_do_update(
            constraint="uq_session_notes_target_date",
            set_={
                # SessionNote.notes here is the row already in the table.
                "notes": case((SessionNote.notes == "", entry), else_=combined),
                # The column's onupdate only fires for an UPDATE statement,
                # not for the conflict branch of an INSERT.
                "updated_at": func.now(),
            },
            where=func.char_length(combined) <= NOTES_CEILING,
        )
        .returning(func.char_length(SessionNote.notes))
    )


def _forget_notes(session: AsyncSession) -> None:
    """Drop the session's cached copies of the rows an append just changed.

    Sessions here do not expire on commit, and one MCP batch shares a session,
    so a Target or SessionNote loaded earlier would otherwise keep its old
    notes. Only those two kinds are expired, not everything: the request's
    ApiKey lives in the same session and is read again after the append (for
    the activity record, and for the next message of a batch), and touching
    an expired attribute outside an awaited load raises under asyncio.
    """
    for obj in list(session.identity_map.values()):
        if isinstance(obj, (Target, SessionNote)):
            session.expire(obj)


async def append_to_target_notes(
    session: AsyncSession, target_id: uuid.UUID, text: str, source: str,
) -> int | None:
    """Append one stamped entry to a target's notes; returns the new length.

    None when there is no such target. Raises NotesTooLong at the ceiling.
    """
    entry = build_entry(text, source)
    length = (await session.execute(target_append_stmt(target_id, entry))).scalar_one_or_none()
    if length is None:
        # No row updated: either the target is missing or the ceiling refused it.
        found = await session.scalar(select(Target.id).where(Target.id == target_id))
        await session.rollback()
        if found is None:
            return None
        raise NotesTooLong()
    await session.commit()
    _forget_notes(session)
    return length


async def night_has_frames(
    session: AsyncSession, target_id: uuid.UUID, session_date: date,
) -> bool:
    """Whether the target has a light frame on that night, i.e. the night exists."""
    return bool(await session.scalar(select(exists().where(
        Image.resolved_target_id == target_id,
        Image.session_date == session_date,
        Image.image_type == "LIGHT",
    ))))


async def append_to_session_notes(
    session: AsyncSession, target_id: uuid.UUID, session_date: date, text: str, source: str,
) -> int:
    """Append one stamped entry to a night's notes; returns the new length.

    Creates the notes row when the night has none. The caller checks that the
    target and the night exist. Raises NotesTooLong at the ceiling.
    """
    entry = build_entry(text, source)
    length = (await session.execute(
        session_append_stmt(target_id, session_date, entry)
    )).scalar_one_or_none()
    if length is None:
        # A fresh row is always within the ceiling, so no row back means the
        # conflict branch's WHERE refused the update.
        await session.rollback()
        raise NotesTooLong()
    await session.commit()
    _forget_notes(session)
    return length
