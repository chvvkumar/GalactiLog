import { Component, For, Show } from "solid-js";
import type { TargetAggregation } from "../api/types";
import Dialog from "./Dialog";
import { targetDisplayName } from "./targetParts";
import { defaultGridState, gridState, pinLabel, setPin, updateGrid, type SourceId } from "../lib/gridView";

const SOURCE_INFO: Record<SourceId, { label: string; desc: string }> = {
  frame: {
    label: "Sub-frame",
    desc: "The sharpest light frame (lowest HFR) of the first filter in the priority below that the target has.",
  },
  dss: { label: "DSS2 survey", desc: "Cached DSS2 Red survey cutout of the target position." },
};

function moved<T>(list: readonly T[], index: number, delta: number): T[] {
  const out = [...list];
  const to = index + delta;
  if (to < 0 || to >= out.length) return out;
  [out[index], out[to]] = [out[to], out[index]];
  return out;
}

interface ReorderItem {
  key: string;
  label: string;
  desc?: string;
  /** Present when the row can be switched off. */
  enabled?: boolean;
}

const Chevron: Component<{ up?: boolean }> = (props) => (
  <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" aria-hidden="true">
    <path d={props.up ? "m6 15 6-6 6 6" : "m6 9 6 6 6-6"} />
  </svg>
);

/** Ordered list with up/down buttons; focus follows the moved row. */
const ReorderList: Component<{
  items: ReorderItem[];
  onMove: (index: number, delta: number) => void;
  onToggle?: (key: string, enabled: boolean) => void;
  lockedLast?: { label: string; desc: string };
}> = (props) => {
  let list!: HTMLOListElement;

  const move = (index: number, delta: number) => {
    const key = props.items[index].key;
    props.onMove(index, delta);
    queueMicrotask(() => {
      const row = Array.from(list.querySelectorAll<HTMLElement>("li[data-key]")).find((li) => li.dataset.key === key);
      const same = row?.querySelector<HTMLButtonElement>(`button[data-delta="${delta}"]:not(:disabled)`);
      (same ?? row?.querySelector<HTMLButtonElement>("button[data-delta]:not(:disabled)"))?.focus();
    });
  };

  const moveBtn = "grid h-6 w-6 place-items-center rounded border border-theme-border-em text-theme-text-secondary transition-colors hover:text-theme-text-primary disabled:opacity-30 disabled:cursor-default";

  return (
    <ol ref={list} class="flex flex-col gap-1.5">
      <For each={props.items}>
        {(item, i) => (
          <li
            data-key={item.key}
            class="flex items-start gap-2 rounded-[var(--radius-sm)] border border-theme-border-em bg-theme-elevated p-2"
            classList={{ "opacity-60": item.enabled === false }}
          >
            <span class="w-4 pt-0.5 text-right text-xs text-theme-text-secondary tabular-nums">{i() + 1}</span>
            <div class="min-w-0 flex-1">
              <Show when={props.onToggle && item.enabled !== undefined} fallback={<span class="text-xs text-theme-text-primary">{item.label}</span>}>
                <label class="inline-flex items-center gap-1.5 text-xs text-theme-text-primary cursor-pointer">
                  <input
                    type="checkbox"
                    checked={item.enabled}
                    onChange={(e) => props.onToggle!(item.key, e.currentTarget.checked)}
                    class="accent-theme-accent"
                  />
                  {item.label}
                </label>
              </Show>
              <Show when={item.desc}>
                <p class="mt-0.5 text-label leading-snug text-theme-text-secondary">{item.desc}</p>
              </Show>
            </div>
            <span class="flex gap-0.5">
              <button type="button" data-delta="-1" disabled={i() === 0} onClick={() => move(i(), -1)} aria-label={`Move ${item.label} up`} class={moveBtn}>
                <Chevron up />
              </button>
              <button type="button" data-delta="1" disabled={i() === props.items.length - 1} onClick={() => move(i(), 1)} aria-label={`Move ${item.label} down`} class={moveBtn}>
                <Chevron />
              </button>
            </span>
          </li>
        )}
      </For>
      <Show when={props.lockedLast}>
        {(locked) => (
          <li class="flex items-start gap-2 rounded-[var(--radius-sm)] border border-dashed border-theme-border-em p-2">
            <span class="w-4 pt-0.5 text-right text-xs text-theme-text-secondary tabular-nums">{props.items.length + 1}</span>
            <div class="min-w-0 flex-1">
              <span class="text-xs text-theme-text-primary">{locked().label}</span>
              <p class="mt-0.5 text-label leading-snug text-theme-text-secondary">{locked().desc}</p>
            </div>
          </li>
        )}
      </Show>
    </ol>
  );
};

const sectionTitle = "mb-1 text-label font-medium uppercase tracking-wider text-theme-text-secondary";
const sectionHelp = "mb-2 text-xs leading-relaxed text-theme-text-secondary";
const linkBtn = "text-xs text-theme-accent hover:text-theme-accent-hover";

const GridSettingsPanel: Component<{
  open: boolean;
  onClose: () => void;
  /** Current page, used to show names for pinned targets. */
  targets: TargetAggregation[];
}> = (props) => {
  const pinEntries = () => Object.entries(gridState.pins);
  const targetName = (id: string) => {
    const t = props.targets.find((x) => x.target_id === id);
    return t ? targetDisplayName(t) : id;
  };

  return (
    <Dialog open={props.open} onClose={props.onClose} aria-labelledby="grid-settings-title" class="items-stretch! justify-end!">
      <aside
        class="flex h-full w-[min(420px,100vw)] flex-col border-l border-theme-border-em bg-theme-surface shadow-lg"
        onClick={(e) => e.stopPropagation()}
      >
        <header class="flex items-center justify-between border-b border-theme-border-em px-4 py-3">
          <h2 id="grid-settings-title" class="text-sm font-semibold text-theme-text-primary">Grid settings</h2>
          <button
            type="button"
            onClick={props.onClose}
            class="px-2 py-1 text-xs rounded border border-theme-border-em text-theme-text-secondary hover:text-theme-text-primary transition-colors"
          >
            Close
          </button>
        </header>

        <div class="flex-1 space-y-5 overflow-y-auto p-4">
          <section>
            <h3 class={sectionTitle}>Thumbnail source order</h3>
            <p class={sectionHelp}>
              Each card shows the first enabled source that has an image for its target. A per-target pin overrides this order.
            </p>
            <ReorderList
              items={gridState.sources.map((s) => ({ key: s.id, enabled: s.enabled, ...SOURCE_INFO[s.id] }))}
              onMove={(i, d) => updateGrid({ sources: moved(gridState.sources, i, d).map((s) => ({ ...s })) })}
              onToggle={(key, enabled) =>
                updateGrid({ sources: gridState.sources.map((s) => (s.id === key ? { ...s, enabled } : { ...s })) })
              }
              lockedLast={{ label: "Placeholder", desc: "Shown when no enabled source has an image. Always last." }}
            />
          </section>

          <section>
            <h3 class={sectionTitle}>Filter priority</h3>
            <p class={sectionHelp}>
              The Sub-frame source shows the first filter in this order that the target has. Filters not listed here come after, alphabetically.
            </p>
            <ReorderList
              items={gridState.filterPriority.map((name) => ({ key: name, label: name }))}
              onMove={(i, d) => updateGrid({ filterPriority: moved(gridState.filterPriority, i, d) })}
            />
          </section>

          <section>
            <h3 class={sectionTitle}>Per-target pins</h3>
            <Show
              when={pinEntries().length > 0}
              fallback={<p class={sectionHelp}>None. Use the layers button on a card to pin one image for that target.</p>}
            >
              <ul class="mb-2 text-xs">
                <For each={pinEntries()}>
                  {([id, pin]) => (
                    <li class="flex items-center justify-between gap-2 border-b border-theme-border-em py-1.5">
                      <span class="min-w-0 truncate text-theme-text-primary" title={id}>{targetName(id)}</span>
                      <span class="flex flex-shrink-0 items-center gap-2 text-theme-text-secondary">
                        {pinLabel(pin)}
                        <button type="button" class={linkBtn} onClick={() => setPin(id, null)} aria-label={`Clear pin for ${targetName(id)}`}>
                          Clear
                        </button>
                      </span>
                    </li>
                  )}
                </For>
              </ul>
              <button type="button" class={linkBtn} onClick={() => updateGrid({ pins: {} })}>Clear all pins</button>
            </Show>
          </section>

          <section>
            <h3 class={sectionTitle}>Reset</h3>
            <p class={sectionHelp}>Size, aspect, view, source order, filter priority and pins are stored in this browser only.</p>
            <button
              type="button"
              onClick={() => updateGrid({ ...defaultGridState(), view: gridState.view })}
              class="px-2 py-1 text-xs rounded border border-theme-border-em text-theme-text-secondary hover:text-theme-text-primary transition-colors"
            >
              Reset grid settings
            </button>
          </section>
        </div>
      </aside>
    </Dialog>
  );
};

export default GridSettingsPanel;
