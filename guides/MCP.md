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
| `list_targets` | All targets with integration totals, paged |
| `get_target` | One target: catalog data, totals, average image quality |
| `list_target_sessions` | The nights a target was imaged |
| `get_session` | One night: per-filter breakdown, quality, guiding, weather |
| `list_target_frames` | Per-frame measurements, paged |
| `get_acquisition_export` | AstroBin-style acquisition table |
| `list_nights` | The imaging calendar |
| `get_library_stats` | Whole-library totals, filters and equipment |
| `get_guiding_stats` | Guiding performance per telescope |
| `list_mosaics`, `get_mosaic` | Mosaic projects and panel progress |
| `get_scan_status` | Whether a library scan is running |

Keys created with **Allow actions**:

| Tool | Does |
|------|------|
| `set_target_notes` | Replaces the notes on a target |
| `set_session_notes` | Replaces the notes on one night of a target |
| `start_scan` | Starts a library scan |

The assistant chooses how much it reads. Notes and catalog descriptions are left out unless it asks for them (`include_notes`), aliases unless it asks (`include_other_names`), and the frame tool returns only the columns it names (`fields`).

## Security

- **Three gates.** The Settings switch, an MCP key, and for the three write tools a key with **Allow actions**. While the switch is off the endpoint answers 404 to everyone.
- **Separate keys.** MCP keys (`glg_mcp_...`) are refused by `/api/v1`, and API keys are refused by the MCP endpoint. A browser login does not work here either.
- **Same data as the public API.** No file paths and no raw FITS headers. The tools are built on the `/api/v1` handlers, so nothing reaches an assistant that an API key could not read.
- **No hardware.** No tool points a telescope or planetarium, changes settings, or deletes anything.
- **Writes are logged.** Each write tool call appears in the Activity Log under `mcp:<key name>`.
- **Rate limits.** 120 requests a minute per key, and 30 rejected keys a minute per address, shared with the public API.
- **Untrusted text.** Target names come from FITS headers and notes are free text. The server tells the assistant to treat them as data, but that is advice to a model, not a guarantee. Prefer read-only keys, and give **Allow actions** only to clients you would trust to edit your notes.

Revoke a key in **Settings > MCP** to cut one client off immediately.
