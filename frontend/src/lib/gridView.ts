// Dashboard grid view: thumbnail source resolution and per-device view state.

import { createStore } from "solid-js/store";
import type { TargetThumbnails } from "../api/types";
import { thumbnailUrl } from "../api/thumbnailUrl";

export type SourceId = "frame" | "dss";
export type GridAspect = "1/1" | "4/3" | "16/9";

export interface ThumbnailConfig {
  /** Tried in order; disabled entries are skipped. */
  sources: { id: SourceId; enabled: boolean }[];
  /** Filter order for the sub-frame source. Unlisted filters follow alphabetically. */
  filterPriority: string[];
}

export interface GridState extends ThumbnailConfig {
  view: "list" | "grid";
  /** Minimum card width in px. */
  size: number;
  aspect: GridAspect;
  /** target_id to pin: DSS_PIN or filterPin(name). */
  pins: Record<string, string>;
}

export interface ResolvedThumbnail {
  url: string;
  label: string;
  pinned: boolean;
}

export const DSS_PIN = "dss";
const FILTER_PIN_PREFIX = "filter:";
export const filterPin = (name: string) => `${FILTER_PIN_PREFIX}${name}`;
export const pinLabel = (pin: string) =>
  pin === DSS_PIN ? "DSS2 survey" : pin.startsWith(FILTER_PIN_PREFIX) ? pin.slice(FILTER_PIN_PREFIX.length) : pin;

export const SIZE_MIN = 130;
export const SIZE_MAX = 440;
const ASPECTS: GridAspect[] = ["1/1", "4/3", "16/9"];
const SOURCE_IDS: SourceId[] = ["frame", "dss"];

export function orderFilters(names: string[], priority: string[]): string[] {
  const rank = (n: string) => {
    const i = priority.indexOf(n);
    return i < 0 ? priority.length : i;
  };
  return [...names].sort((a, b) => rank(a) - rank(b) || a.localeCompare(b));
}

/**
 * Pick the image a card shows: a valid pin first, then the enabled sources in
 * order. Returns null when nothing resolves (the card draws its placeholder).
 * A pin whose image is gone (filter no longer present) falls back to the order.
 */
export function resolveThumbnail(
  thumbnails: TargetThumbnails | null | undefined,
  config: ThumbnailConfig,
  pin?: string | null,
): ResolvedThumbnail | null {
  if (!thumbnails) return null;
  const filters = thumbnails.filters ?? {};
  const dss = () => (thumbnails.reference_url ? { url: thumbnails.reference_url, label: "DSS2" } : null);
  const frame = (name: string | undefined) =>
    name && filters[name] ? { url: thumbnailUrl(filters[name]), label: name } : null;

  if (pin) {
    const hit =
      pin === DSS_PIN ? dss() : pin.startsWith(FILTER_PIN_PREFIX) ? frame(pin.slice(FILTER_PIN_PREFIX.length)) : null;
    if (hit) return { ...hit, pinned: true };
  }
  for (const source of config.sources) {
    if (!source.enabled) continue;
    const hit = source.id === "dss" ? dss() : frame(orderFilters(Object.keys(filters), config.filterPriority)[0]);
    if (hit) return { ...hit, pinned: false };
  }
  return null;
}

// ponytail: per-device localStorage; move source order and pins to server settings when cross-device sync matters
const STORAGE_KEY = "galactilog.dashboardGrid.v1";

export function defaultGridState(): GridState {
  return {
    view: "list",
    size: 220,
    aspect: "4/3",
    sources: SOURCE_IDS.map((id) => ({ id, enabled: true })),
    filterPriority: ["L", "Ha", "R", "G", "B", "OIII", "SII"],
    pins: {},
  };
}

const isStringArray = (v: unknown): v is string[] => Array.isArray(v) && v.every((x) => typeof x === "string");

/** Best-effort read: any missing or malformed field degrades to its default. */
export function loadGridState(): GridState {
  const state = defaultGridState();
  let p: Record<string, unknown>;
  try {
    const parsed: unknown = JSON.parse(localStorage.getItem(STORAGE_KEY) ?? "null");
    if (typeof parsed !== "object" || parsed === null) return state;
    p = parsed as Record<string, unknown>;
  } catch {
    return state;
  }
  if (p.view === "list" || p.view === "grid") state.view = p.view;
  if (typeof p.size === "number" && Number.isFinite(p.size)) {
    state.size = Math.min(SIZE_MAX, Math.max(SIZE_MIN, Math.round(p.size)));
  }
  if (ASPECTS.includes(p.aspect as GridAspect)) state.aspect = p.aspect as GridAspect;
  if (Array.isArray(p.sources)) {
    const sources = p.sources.flatMap((s: unknown) => {
      const r = s as { id?: unknown; enabled?: unknown } | null;
      return r && SOURCE_IDS.includes(r.id as SourceId) ? [{ id: r.id as SourceId, enabled: r.enabled !== false }] : [];
    });
    // Accept only a permutation of the known sources, so none can go missing.
    if (sources.length === SOURCE_IDS.length && new Set(sources.map((s) => s.id)).size === SOURCE_IDS.length) {
      state.sources = sources;
    }
  }
  if (isStringArray(p.filterPriority)) state.filterPriority = [...new Set(p.filterPriority)];
  if (typeof p.pins === "object" && p.pins !== null) {
    state.pins = Object.fromEntries(
      Object.entries(p.pins).filter((e): e is [string, string] => typeof e[1] === "string"),
    );
  }
  return state;
}

const [state, setState] = createStore<GridState>(loadGridState());

export const gridState = state;

export function updateGrid(patch: Partial<GridState>): void {
  setState(patch);
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
  } catch {
    // Quota exceeded or storage disabled: the setting holds for this session only.
  }
}

export function setPin(targetId: string, pin: string | null): void {
  const pins = { ...state.pins };
  if (pin) pins[targetId] = pin;
  else delete pins[targetId];
  updateGrid({ pins });
}
