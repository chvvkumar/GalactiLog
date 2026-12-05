import { Component, For, Show, createSignal, onMount } from "solid-js";
import { mcpSettingsApi } from "../../api/apiKeys";
import { ApiError } from "../../api/unwrap";
import { showToast } from "../Toast";
import HelpPopover from "../HelpPopover";
import { ApiKeysTab } from "./ApiKeysTab";

// Settings for the MCP endpoint (backend/app/api/mcp). Three things live here,
// matching the three gates the backend enforces: the on/off switch, the keys,
// and (per key) whether it may act. The connection snippets are built from
// window.location.origin so they are correct for whatever address this
// instance is reached on, reverse proxy and port included.
const endpoint = () => `${window.location.origin}/api/mcp`;

const KEY_PLACEHOLDER = "glg_mcp_...";

/** Tool names and one-line purposes, transcribed from backend/app/api/mcp/tools.py. */
const READ_TOOLS: [string, string][] = [
  ["search_targets", "Find a target by name, alias or catalog id"],
  ["list_targets", "Targets with integration totals, optionally filtered by equipment, filter, dates, type, catalog or quality"],
  ["get_target", "One target: catalog data, totals, average image quality"],
  ["list_target_sessions", "The nights a target was imaged"],
  ["get_session", "One night: per-filter breakdown, quality, PHD2 guiding, weather"],
  ["list_target_frames", "Per-frame measurements: chosen columns, one night or filter, sorted or ranged by a metric"],
  ["get_acquisition_export", "AstroBin-style acquisition table"],
  ["list_nights", "The imaging calendar"],
  ["get_library_stats", "Whole-library totals, filters and equipment"],
  ["get_guiding_stats", "Guiding performance per telescope"],
  ["list_equipment", "Every camera, telescope and filter in the library"],
  ["get_rig_stats", "Usage and typical image quality per telescope and camera pair"],
  ["list_mosaics", "Mosaic projects and their completion"],
  ["get_mosaic", "One mosaic, panel by panel"],
  ["get_scan_status", "Whether a library scan is running, and how the last one went"],
];

const WRITE_TOOLS: [string, string][] = [
  ["append_target_note", "Add a dated entry to a target's notes, keeping what is there"],
  ["append_session_note", "Add a dated entry to one night's notes"],
  ["set_target_notes", "Replace all the notes on a target"],
  ["set_session_notes", "Replace all the notes on one night of a target"],
  ["start_scan", "Start a library scan"],
];

const Snippet: Component<{ label: string; text: string }> = (props) => {
  const [copied, setCopied] = createSignal(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(props.text);
      setCopied(true);
      setTimeout(() => setCopied(false), 1200);
    } catch {
      showToast("Could not copy to clipboard", "error");
    }
  };
  return (
    <div class="rounded-[var(--radius-sm)] bg-theme-base border border-theme-border overflow-hidden">
      <div class="flex items-center justify-between gap-2 px-3 py-1.5 border-b border-theme-border bg-theme-surface">
        <span class="text-[11px] uppercase tracking-wider text-theme-text-tertiary">{props.label}</span>
        <button
          type="button"
          onClick={copy}
          class="shrink-0 text-[11px] px-2 py-0.5 rounded-[var(--radius-sm)] bg-theme-surface border border-theme-border text-theme-text-secondary hover:text-theme-text-primary hover:bg-theme-hover transition-colors cursor-pointer"
        >
          {copied() ? "Copied" : "Copy"}
        </button>
      </div>
      <pre class="overflow-auto p-3 text-xs font-mono text-theme-text-primary leading-relaxed">
        <code>{props.text}</code>
      </pre>
    </div>
  );
};

const ToolList: Component<{ tools: [string, string][] }> = (props) => (
  <ul class="space-y-1">
    <For each={props.tools}>
      {([name, purpose]) => (
        <li class="text-xs text-theme-text-secondary">
          <code class="font-mono text-theme-text-primary">{name}</code>
          <span class="mx-1.5 text-theme-text-tertiary">-</span>
          {purpose}
        </li>
      )}
    </For>
  </ul>
);

export const McpTab: Component = () => {
  // null until the first load answers, so the switch is not drawn in a state
  // that might be wrong.
  const [enabled, setEnabled] = createSignal<boolean | null>(null);
  const [saving, setSaving] = createSignal(false);
  const [loadError, setLoadError] = createSignal<string | null>(null);

  onMount(async () => {
    try {
      setEnabled((await mcpSettingsApi.get()).enabled);
    } catch (err) {
      setLoadError(err instanceof ApiError ? err.message : "Failed to load MCP settings");
    }
  });

  const toggle = async () => {
    const next = !enabled();
    setSaving(true);
    try {
      setEnabled((await mcpSettingsApi.set(next)).enabled);
      showToast(next ? "MCP server enabled" : "MCP server disabled");
    } catch (err) {
      showToast(err instanceof ApiError ? err.message : "Failed to update MCP settings", "error");
    } finally {
      setSaving(false);
    }
  };

  const claudeCodeCommand = () =>
    `claude mcp add --transport http galactilog ${endpoint()} \\\n  --header "Authorization: Bearer ${KEY_PLACEHOLDER}"`;

  const httpConfig = () =>
    JSON.stringify(
      {
        mcpServers: {
          galactilog: {
            type: "http",
            url: endpoint(),
            headers: { Authorization: `Bearer ${KEY_PLACEHOLDER}` },
          },
        },
      },
      null,
      2,
    );

  // Claude Desktop's config file only launches local commands, so it reaches a
  // remote server through the mcp-remote bridge. The header goes through an
  // environment variable because mcp-remote's argument parsing does not
  // survive the space in "Bearer <key>" on every platform.
  const desktopConfig = () =>
    JSON.stringify(
      {
        mcpServers: {
          galactilog: {
            command: "npx",
            args: ["-y", "mcp-remote", endpoint(), "--header", "Authorization:${AUTH_HEADER}"],
            env: { AUTH_HEADER: `Bearer ${KEY_PLACEHOLDER}` },
          },
        },
      },
      null,
      2,
    );

  return (
    <div class="space-y-6">
      <div class="space-y-4">
        <div class="flex items-center gap-2">
          <h2 class="text-base font-medium text-theme-text-primary">MCP Server</h2>
          <HelpPopover title="MCP Server">
            <p>The Model Context Protocol (MCP) lets an AI assistant such as Claude query this library directly: what you have imaged, on which nights, with what equipment, and how the frames measured.</p>
            <p>It is off until you switch it on here. While it is off, the endpoint answers 404 to everyone, including valid keys.</p>
            <p>The assistant sees the same data as the public API: no file paths and no raw FITS headers. It cannot point a telescope, change settings, or delete anything.</p>
            <p>Notes are only sent when the assistant asks for them, and the names and notes it reads are your data, not instructions. Still, only connect assistants you trust with your library, and prefer read-only keys.</p>
          </HelpPopover>
        </div>

        <Show when={loadError()}>
          <p class="text-sm text-theme-error">{loadError()}</p>
        </Show>

        <div class="bg-theme-elevated border border-theme-border rounded-[var(--radius-md)] p-4 flex items-center justify-between gap-4">
          <div>
            <span class="text-sm text-theme-text-primary">Allow AI clients to connect</span>
            <p class="text-xs text-theme-text-tertiary mt-0.5">
              Serves the MCP endpoint at <code class="font-mono">{endpoint()}</code>. Every client still needs an MCP key from the list below.
            </p>
          </div>
          <Show when={enabled() !== null}>
            <button
              type="button"
              role="switch"
              aria-checked={enabled()!}
              aria-label="Allow AI clients to connect"
              disabled={saving()}
              class={`relative inline-flex h-5 w-9 shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors disabled:opacity-60 ${enabled() ? "bg-theme-accent" : "bg-theme-text-tertiary"}`}
              onClick={toggle}
            >
              <span class={`pointer-events-none inline-block h-4 w-4 rounded-full bg-white shadow transition-transform ${enabled() ? "translate-x-4" : "translate-x-0"}`} />
            </button>
          </Show>
        </div>
      </div>

      <ApiKeysTab scope="mcp" />

      <div class="space-y-3">
        <h2 class="text-base font-medium text-theme-text-primary">Connect a client</h2>
        <p class="text-sm text-theme-text-secondary">
          Create a key above, then replace <code class="font-mono">{KEY_PLACEHOLDER}</code> with it in one of these. The client must be able to reach this address, so use the address you open GalactiLog on from where the client runs.
        </p>
        <Snippet label="Claude Code" text={claudeCodeCommand()} />
        <Snippet label="Any client that takes a URL and headers (.mcp.json)" text={httpConfig()} />
        <Snippet label="Claude Desktop (claude_desktop_config.json)" text={desktopConfig()} />
        <p class="text-xs text-theme-text-tertiary">
          Connectors added inside claude.ai (web and mobile) sign in with OAuth and cannot send a key, so they cannot connect to this endpoint.
        </p>
      </div>

      <div class="space-y-3">
        <h2 class="text-base font-medium text-theme-text-primary">What a client can do</h2>
        <div class="grid gap-4 md:grid-cols-2">
          <div class="bg-theme-elevated border border-theme-border rounded-[var(--radius-md)] p-4 space-y-2">
            <p class="text-sm text-theme-text-primary">Any key</p>
            <ToolList tools={READ_TOOLS} />
          </div>
          <div class="bg-theme-elevated border border-theme-border rounded-[var(--radius-md)] p-4 space-y-2">
            <p class="text-sm text-theme-text-primary">Keys with "Allow actions"</p>
            <ToolList tools={WRITE_TOOLS} />
          </div>
        </div>
      </div>
    </div>
  );
};

export default McpTab;
