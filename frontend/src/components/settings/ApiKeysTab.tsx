import { Component, Show, createSignal, onMount } from "solid-js";
import { apiKeysApi, type ApiKey, type ApiKeyScope, type CreatedApiKey } from "../../api/apiKeys";
import { ApiError } from "../../api/unwrap";
import { showToast } from "../Toast";
import { formatDate, relativeTime } from "../../utils/dateTime";
import { useSettingsContext } from "../SettingsProvider";
import HelpPopover from "../HelpPopover";
import DataTable, { type DataTableColumn } from "../DataTable";
import Button from "../ui/Button";

const CopyIcon: Component = () => (
  <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
    <rect x="9" y="9" width="13" height="13" rx="2" ry="2" />
    <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" />
  </svg>
);

// The same list serves both kinds of key. Only the wording differs: what the
// key is for, and what "Allow actions" lets its holder do (an MCP key never
// points a telescope, so it must not say it can).
const COPY = {
  api: {
    title: "API Keys",
    noun: "API key",
    placeholder: "Observatory dashboard",
    actions: "(scans, pointing, notes)",
    empty: "No API keys yet",
  },
  mcp: {
    title: "MCP Keys",
    noun: "MCP key",
    placeholder: "Claude on my laptop",
    actions: "(start scans, edit notes)",
    empty: "No MCP keys yet",
  },
} as const;

export const ApiKeysTab: Component<{ scope?: ApiKeyScope }> = (props) => {
  const scope = () => props.scope ?? "api";
  const copy = () => COPY[scope()];
  const settingsCtx = useSettingsContext();
  const [keys, setKeys] = createSignal<ApiKey[]>([]);
  const [loading, setLoading] = createSignal(true);
  const [error, setError] = createSignal<string | null>(null);
  const [newName, setNewName] = createSignal("");
  const [newCanWrite, setNewCanWrite] = createSignal(false);
  const [creating, setCreating] = createSignal(false);
  const [created, setCreated] = createSignal<CreatedApiKey | null>(null);
  // The pending key, not just its id: the confirmation is a banner above the
  // table, so it needs the name to say what it is about to revoke.
  const [confirmRevoke, setConfirmRevoke] = createSignal<ApiKey | null>(null);
  const [confirmDelete, setConfirmDelete] = createSignal<ApiKey | null>(null);

  const refresh = async () => {
    try {
      setKeys(await apiKeysApi.list(scope()));
      setError(null);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : `Failed to load ${copy().noun}s`);
    } finally {
      setLoading(false);
    }
  };

  onMount(refresh);

  const handleCreate = async (e: Event) => {
    e.preventDefault();
    setCreating(true);
    try {
      const key = await apiKeysApi.create(newName().trim(), newCanWrite(), scope());
      setCreated(key);
      setNewName("");
      setNewCanWrite(false);
      await refresh();
    } catch (err) {
      showToast(err instanceof ApiError ? err.message : `Failed to create ${copy().noun}`, "error");
    } finally {
      setCreating(false);
    }
  };

  const handleRevoke = async (k: ApiKey) => {
    setConfirmRevoke(null);
    try {
      await apiKeysApi.revoke(k.id);
      showToast(`Key "${k.name}" revoked`);
      await refresh();
    } catch (err) {
      showToast(err instanceof ApiError ? err.message : `Failed to revoke ${copy().noun}`, "error");
    }
  };

  const handleDelete = async (k: ApiKey) => {
    setConfirmDelete(null);
    try {
      await apiKeysApi.deletePermanent(k.id);
      showToast(`Key "${k.name}" deleted`);
      await refresh();
    } catch (err) {
      showToast(err instanceof ApiError ? err.message : `Failed to delete ${copy().noun}`, "error");
    }
  };

  const copyCreatedKey = async () => {
    const k = created();
    if (!k) return;
    try {
      await navigator.clipboard.writeText(k.key);
      showToast(`${copy().noun} copied to clipboard`);
    } catch {
      showToast("Could not copy to clipboard", "error");
    }
  };

  const isRevoked = (k: ApiKey) => k.revoked_at !== null;
  const dim = (k: ApiKey) => (isRevoked(k) ? "opacity-50" : "");

  const columns: DataTableColumn<ApiKey>[] = [
    {
      key: "name",
      label: "Name",
      alwaysVisible: true,
      render: (k) => <span class={`font-medium ${dim(k)}`}>{k.name}</span>,
    },
    {
      key: "prefix",
      label: "Key",
      alwaysVisible: true,
      render: (k) => (
        <span class={`font-mono text-xs text-theme-text-secondary ${dim(k)}`}>{k.prefix}...</span>
      ),
    },
    {
      key: "permission",
      label: "Permission",
      alwaysVisible: true,
      render: (k) => (
        <span
          class={`text-xs px-1.5 py-0.5 rounded ${dim(k)} ${
            k.can_write
              ? "bg-theme-warning/15 text-theme-warning border border-theme-warning/30"
              : "bg-theme-info/15 text-theme-info border border-theme-info/30"
          }`}
        >
          {k.can_write ? "Read + act" : "Read"}
        </span>
      ),
    },
    {
      key: "created",
      label: "Created",
      alwaysVisible: true,
      render: (k) => (
        <span class={`text-xs text-theme-text-secondary ${dim(k)}`}>
          {formatDate(k.created_at, settingsCtx.timezone())}
        </span>
      ),
    },
    {
      key: "last_used",
      label: "Last used",
      alwaysVisible: true,
      render: (k) => (
        <span
          class={`text-xs text-theme-text-secondary ${dim(k)}`}
          title={k.last_used_at ? formatDate(k.last_used_at, settingsCtx.timezone()) : undefined}
        >
          {relativeTime(k.last_used_at)}
        </span>
      ),
    },
    {
      key: "status",
      label: "Status",
      alwaysVisible: true,
      render: (k) => (
        <Show
          when={isRevoked(k)}
          fallback={<span class="text-xs text-theme-success">Active</span>}
        >
          <span class="text-xs text-theme-text-tertiary">
            Revoked {formatDate(k.revoked_at!, settingsCtx.timezone())}
          </span>
        </Show>
      ),
    },
    {
      key: "actions",
      label: "Actions",
      align: "right",
      alwaysVisible: true,
      render: (k) => (
        <div class="flex justify-end">
          <Show
            when={!isRevoked(k)}
            fallback={
              <Button variant="danger" size="sm" onClick={() => setConfirmDelete(k)}>
                Delete
              </Button>
            }
          >
            <Button variant="danger" size="sm" onClick={() => setConfirmRevoke(k)}>
              Revoke
            </Button>
          </Show>
        </div>
      ),
    },
  ];

  return (
    <div class="space-y-4">
      <div class="flex items-center gap-2">
        <h2 class="text-base font-medium text-theme-text-primary">{copy().title}</h2>
        <Show when={scope() === "mcp"}>
          <HelpPopover title="MCP Keys">
            <p>An MCP key lets one AI client connect to this library through the MCP endpoint. Create one per client, so each can be revoked on its own. It is sent as a bearer token: <code>Authorization: Bearer glg_mcp_...</code></p>
            <p>A read key can look up targets, sessions, frames, and statistics. A "Read + act" key can additionally start library scans and add to or replace notes on targets and sessions. No MCP key can point a telescope.</p>
            <p>MCP keys are separate from API keys: an MCP key is refused by /api/v1, and an API key is refused by the MCP endpoint.</p>
            <p>The full key is shown once, at creation. If it is lost, revoke it and create another. Revoking takes effect immediately.</p>
          </HelpPopover>
        </Show>
        <Show when={scope() === "api"}>
        <HelpPopover title="API Keys">
          <p>API keys authenticate programs against the public API at /api/v1, separately from browser logins. Send one as a bearer token: <code>Authorization: Bearer glg_...</code></p>
          <p>A read key can list targets, sessions, frames, and statistics. A "Read + act" key can additionally trigger scans, send coordinates to NINA or Stellarium, and write notes.</p>
          <p>The full key is shown once, at creation. Store it where the calling program can read it; if it is lost, revoke the key and create another.</p>
          <p>Revoking takes effect immediately. Revoked keys stay listed so you can see what existed and when it was last used, and can be deleted permanently once revoked.</p>
        </HelpPopover>
        </Show>
      </div>

      <Show when={created()}>
        {(k) => (
          <div class="bg-theme-warning/10 border border-theme-warning/40 rounded-[var(--radius-md)] p-4 space-y-3">
            <div class="flex items-start justify-between gap-3">
              <div>
                <p class="text-sm font-medium text-theme-warning">Copy your key now</p>
                <p class="text-xs text-theme-text-secondary mt-1">
                  This is the only time the full key for "{k().name}" is shown. It is stored hashed and cannot be displayed again.
                </p>
              </div>
              <Button variant="secondary" size="sm" onClick={() => setCreated(null)}>
                Dismiss
              </Button>
            </div>
            <div class="flex items-center gap-2 bg-theme-base border border-theme-border rounded-[var(--radius-sm)] pl-3 pr-2 py-2">
              <code class="flex-1 font-mono text-xs text-theme-text-primary overflow-x-auto whitespace-nowrap">
                {k().key}
              </code>
              <button
                onClick={copyCreatedKey}
                class="flex items-center gap-1.5 shrink-0 cursor-pointer text-xs px-2 py-1 rounded-[var(--radius-sm)] border border-theme-border bg-theme-surface text-theme-text-secondary hover:text-theme-text-primary hover:bg-theme-hover transition-colors"
                title="Copy key"
              >
                <CopyIcon />
                Copy
              </button>
            </div>
          </div>
        )}
      </Show>

      <form
        onSubmit={handleCreate}
        class="bg-theme-elevated border border-theme-border rounded-[var(--radius-md)] p-4 flex flex-wrap items-end gap-4"
      >
        <div class="flex-1 min-w-48 max-w-xs">
          <label for={`${scope()}-key-name`} class="block text-xs text-theme-text-secondary mb-1">
            Name
          </label>
          <input
            id={`${scope()}-key-name`}
            type="text"
            value={newName()}
            onInput={(e) => setNewName(e.currentTarget.value)}
            placeholder={copy().placeholder}
            class="w-full bg-theme-base border border-theme-border rounded-[var(--radius-sm)] px-2 py-1.5 text-sm text-theme-text-primary placeholder:text-theme-text-secondary/50 focus:outline-none focus:border-theme-accent"
            required
          />
        </div>
        <label class="flex items-center gap-2 text-sm text-theme-text-primary pb-1.5 cursor-pointer">
          <input
            type="checkbox"
            checked={newCanWrite()}
            onChange={(e) => setNewCanWrite(e.currentTarget.checked)}
            class="accent-[var(--color-accent)]"
          />
          Allow actions
          <span class="text-xs text-theme-text-secondary">{copy().actions}</span>
        </label>
        <Button type="submit" size="sm" class="mb-0.5" disabled={creating() || !newName().trim()}>
          {creating() ? "Creating..." : "Create Key"}
        </Button>
      </form>

      {/* Confirmation lives here, not in the Actions cell: DataTable marks
          right-aligned cells whitespace-nowrap, so a prompt inside one widened
          the table past its wrapper and clipped every Revoke button. */}
      <Show when={confirmRevoke()}>
        {(k) => (
          <div class="bg-theme-error/15 border border-theme-error/50 rounded-[var(--radius-md)] p-4 space-y-2">
            <p class="text-sm text-theme-error font-medium">Revoke "{k().name}"?</p>
            <p class="text-xs text-theme-text-secondary">
              Anything using this key stops working immediately. This cannot be undone; issue a new key instead.
            </p>
            <div class="flex gap-2 pt-1">
              <Button variant="danger" size="sm" onClick={() => handleRevoke(k())}>
                Yes, revoke
              </Button>
              <Button variant="secondary" size="sm" onClick={() => setConfirmRevoke(null)}>
                Cancel
              </Button>
            </div>
          </div>
        )}
      </Show>

      <Show when={confirmDelete()}>
        {(k) => (
          <div class="bg-theme-error/15 border border-theme-error/50 rounded-[var(--radius-md)] p-4 space-y-2">
            <p class="text-sm text-theme-error font-medium">Permanently delete "{k().name}"?</p>
            <p class="text-xs text-theme-text-secondary">
              This removes the key from the list for good, including its creation and last-used history. It cannot be undone.
            </p>
            <div class="flex gap-2 pt-1">
              <Button variant="danger" size="sm" onClick={() => handleDelete(k())}>
                Yes, delete permanently
              </Button>
              <Button variant="secondary" size="sm" onClick={() => setConfirmDelete(null)}>
                Cancel
              </Button>
            </div>
          </div>
        )}
      </Show>

      <div class="bg-theme-surface border border-theme-border rounded-[var(--radius-md)] overflow-x-auto">
        <DataTable
          columns={columns}
          rows={keys()}
          rowKey={(k) => k.id}
          loading={loading()}
          error={error()}
          emptyMessage={copy().empty}
        />
      </div>
    </div>
  );
};

export default ApiKeysTab;
