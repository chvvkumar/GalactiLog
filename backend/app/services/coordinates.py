from __future__ import annotations


def _parse_coord(value) -> float | None:
    """Parse a coordinate value that may be numeric or sexagesimal.

    Handles:
    - Numeric (float/int): returned directly
    - RA sexagesimal 'HH MM SS.s': converted to degrees (* 15)
    - DEC sexagesimal '[+-]DD MM SS.s': converted to degrees
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    try:
        return float(s)
    except ValueError:
        pass
    # Sexagesimal parsing
    parts = s.lstrip("+-").split()
    if len(parts) != 3:
        return None
    try:
        d, m, sec = float(parts[0]), float(parts[1]), float(parts[2])
        deg = d + m / 60 + sec / 3600
        if s.startswith("-"):
            deg = -deg
        return deg
    except (ValueError, IndexError):
        return None


def _parse_ra(value) -> float | None:
    """Parse RA - if sexagesimal (HH MM SS), multiply by 15 for degrees."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    try:
        return float(s)
    except ValueError:
        pass
    parts = s.split()
    if len(parts) != 3:
        return None
    try:
        h, m, sec = float(parts[0]), float(parts[1]), float(parts[2])
        return (h + m / 60 + sec / 3600) * 15
    except (ValueError, IndexError):
        return None


def frame_coords(header: dict | None) -> tuple[float, float] | None:
    """Extract (ra_deg, dec_deg) from one frame's headers.

    Prefer decimal RA/DEC; fall back to sexagesimal OBJCTRA/OBJCTDEC.
    Returns None if neither pair yields a valid coordinate. Only the four
    keys RA, DEC, OBJCTRA and OBJCTDEC are read, so a caller may pass a dict
    holding just those.
    """
    if not header:
        return None
    ra = _parse_ra(header.get("RA"))
    dec = _parse_coord(header.get("DEC"))
    if ra is None:
        ra = _parse_ra(header.get("OBJCTRA"))
    if dec is None:
        dec = _parse_coord(header.get("OBJCTDEC"))
    if ra is None or dec is None:
        return None
    # Guard against obviously invalid values.
    if not (-90.0 <= dec <= 90.0):
        return None
    ra = ra % 360.0
    return ra, dec
