# MCP Server

GalactiLog can act as a [Model Context Protocol](https://modelcontextprotocol.io) server, so an AI assistant such as Claude can answer questions from your library: what you have imaged, on which nights, with which equipment, and how the frames measured.

It is off by default.

## Turn it on

1. Open **Settings > MCP** (admin only).
2. Switch on **Allow AI clients to connect**.
3. Create an MCP key for each client. The full key is shown once.

The endpoint is `https://<your GalactiLog address>/api/mcp`. It is served by the same port as the rest of the app, so if GalactiLog is reachable through your reverse proxy, the MCP endpoint is too. Use HTTPS when it is reachable from the internet: the key travels in a request header.

## Connect a client

The Settings tab shows these with your address already filled in.

Claude Code:

```
claude mcp add --transport http galactilog https://galactilog.example.com/api/mcp \
  --header "Authorization: Bearer glg_mcp_..."
```

Any client that takes a URL and headers:

```json
{
  "mcpServers": {
    "galactilog": {
      "type": "http",
      "url": "https://galactilog.example.com/api/mcp",
      "headers": { "Authorization": "Bearer glg_mcp_..." }
    }
  }
}
```

Claude Desktop reaches remote servers through the `mcp-remote` bridge:

```json
{
  "mcpServers": {
    "galactilog": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "https://galactilog.example.com/api/mcp", "--header", "Authorization:${AUTH_HEADER}"],
      "env": { "AUTH_HEADER": "Bearer glg_mcp_..." }
    }
  }
}
```

Connectors added inside claude.ai (web and mobile) sign in with OAuth and cannot send a key, so they cannot connect.

## Tools

Every key:

| Tool | Returns |
|------|---------|
| `search_targets` | Targets matching a name, alias or catalog id |
| `list_targets` | Targets with integration totals, paged; can filter by camera, telescope, filter, dates, object type, catalog, and average quality |
| `get_target` | One target: catalog data, totals, average image quality |
| `list_target_sessions` | The nights a target was imaged |
| `get_session` | One night: per-filter breakdown, quality, PHD2 guiding, weather |
| `list_target_frames` | Per-frame measurements, paged; can narrow to a night or filter, sort, and range on a metric |
| `get_acquisition_export` | AstroBin-style acquisition table |
| `list_nights` | The imaging calendar, optionally for a date range and broken down per telescope and camera pair |
| `get_library_stats` | Whole-library totals, filters and equipment |
| `get_guiding_stats` | Guiding performance per telescope |
| `list_equipment` | Every camera, telescope and filter in the library |
| `get_rig_stats` | Usage and typical image quality per telescope and camera pair |
| `get_target_integration` | A target's integration per telescope, camera and filter, raw and after quality cuts (HFR, FWHM, eccentricity, stars, guiding RMS, airmass) |
| `list_mosaics`, `get_mosaic` | Mosaic projects and panel progress |
| `get_scan_status` | Whether a library scan is running, and a summary of the last one |

Keys created with **Allow actions**:

| Tool | Does |
|------|------|
| `append_target_note` | Adds a dated entry to a target's notes, keeping what is there |
| `append_session_note` | Adds a dated entry to one night's notes |
| `set_target_notes` | Replaces all the notes on a target |
| `set_session_notes` | Replaces all the notes on one night of a target |
| `start_scan` | Starts a library scan |

The assistant chooses how much it reads. Notes and catalog descriptions are left out unless it asks for them (`include_notes`), aliases unless it asks (`include_other_names`), and the frame tool returns only the columns it names (`fields`).

When `list_targets` is filtered by camera, telescope, filter or dates, each target's totals cover only the matching frames, and the result says so (`totals_scope`). HFR is in pixels, so it only compares between rigs with the same plate scale.

The append tools stamp each entry with the date and the key's name, so you can tell what an assistant wrote. An assistant is told to append and to replace notes only when you ask it to rewrite or clear them, but a key with **Allow actions** can still call the replace tools.

## Security

- **Three gates.** The Settings switch, an MCP key, and for the three write tools a key with **Allow actions**. While the switch is off the endpoint answers 404 to everyone.
- **Separate keys.** MCP keys (`glg_mcp_...`) are refused by `/api/v1`, and API keys are refused by the MCP endpoint. A browser login does not work here either.
- **Same data as the public API.** No file paths and no raw FITS headers. The tools are built on the `/api/v1` handlers, so nothing reaches an assistant that an API key could not read.
- **No hardware.** No tool points a telescope or planetarium, changes settings, or deletes anything.
- **Writes are logged.** Each write tool call appears in the Activity Log under `mcp:<key name>`.
- **Rate limits.** 120 tool calls a minute per key, and 30 rejected keys a minute per address, shared with the public API. A batch of calls in one request counts each call, and a batch of more than 20 messages is refused.
- **Filters cannot probe raw data.** Targets can be filtered by equipment, dates, type, catalog and average quality only. Filtering on FITS header values or custom columns is not offered, since a filter can be used to guess at data it never returns.
- **Untrusted text.** Target names come from FITS headers and notes are free text. The server tells the assistant to treat them as data, but that is advice to a model, not a guarantee. Prefer read-only keys, and give **Allow actions** only to clients you would trust to edit your notes.

Revoke a key in **Settings > MCP** to cut one client off immediately.
