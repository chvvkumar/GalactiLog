import { Component, For, JSX, Show, createMemo, createSignal, onCleanup, onMount } from "solid-js";
import { Portal } from "solid-js/web";
import { A } from "@solidjs/router";
import type { TargetAggregation } from "../api/types";
import FilterBadges from "./FilterBadges";
import { formatIntegration } from "../utils/format";
import { MosaicLink, isUncategorized, targetDisplayName, targetHref, targetLastSession } from "./targetParts";
import {
  DSS_PIN,
  SIZE_MAX,
  SIZE_MIN,
  filterPin,
  gridState,
  orderFilters,
  resolveThumbnail,
  setPin,
  updateGrid,
  type GridAspect,
} from "../lib/gridView";

/** Joined button group with one pressed option. */
export function Segmented<T extends string | number>(props: {
  label: string;
  options: { value: T; label: string }[];
  value: T;
  onChange: (value: T) => void;
}): JSX.Element {
  return (
    <span class="inline-flex" role="group" aria-label={props.label}>
      <For each={props.options}>
        {(opt) => (
          <button
            type="button"
            aria-pressed={props.value === opt.value}
            onClick={() => props.onChange(opt.value)}
            class={`-ml-px first:ml-0 first:rounded-l last:rounded-r px-2 py-1 text-xs border transition-colors ${
              props.value === opt.value
                ? "relative z-10 border-theme-accent bg-theme-accent/10 text-theme-accent font-medium"
                : "border-theme-border-em text-theme-text-secondary hover:text-theme-text-primary"
            }`}
          >
            {opt.label}
          </button>
        )}
      </For>
    </span>
  );
}

const SIZE_PRESETS = [
  { value: 150, label: "S" },
  { value: 220, label: "M" },
  { value: 300, label: "L" },
  { value: 400, label: "XL" },
];
const ASPECT_OPTIONS: { value: GridAspect; label: string }[] = [
  { value: "1/1", label: "1:1" },
  { value: "4/3", label: "4:3" },
  { value: "16/9", label: "16:9" },
];

/** Toolbar controls shown while the grid view is active. */
export const GridControls: Component<{ onOpenSettings: () => void }> = (props) => (
  <>
    <span class="inline-flex items-center gap-1.5">
      <span class="text-xs text-theme-text-tertiary">Size</span>
      <Segmented label="Card size preset" options={SIZE_PRESETS} value={gridState.size} onChange={(size) => updateGrid({ size })} />
      <input
        type="range"
        min={SIZE_MIN}
        max={SIZE_MAX}
        step={2}
        value={gridState.size}
        onInput={(e) => updateGrid({ size: Number(e.currentTarget.value) })}
        aria-label="Card width, fine adjustment"
        class="w-28 accent-theme-accent"
      />
      <span class="w-11 text-right text-xs text-theme-text-secondary tabular-nums">{gridState.size} px</span>
    </span>
    <span class="inline-flex items-center gap-1.5">
      <span class="text-xs text-theme-text-tertiary">Aspect</span>
      <Segmented label="Thumbnail aspect ratio" options={ASPECT_OPTIONS} value={gridState.aspect} onChange={(aspect) => updateGrid({ aspect })} />
    </span>
    <button
      type="button"
      aria-haspopup="dialog"
      onClick={props.onOpenSettings}
      class="px-2 py-1 text-xs rounded border border-theme-border-em text-theme-text-secondary hover:text-theme-text-primary transition-colors"
    >
      Grid settings
    </button>
  </>
);

const CheckIcon: Component = () => (
  <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" aria-hidden="true">
    <path d="m5 12 5 5 9-10" />
  </svg>
);

const MENU_WIDTH = 220;

/** Per-target thumbnail pin menu, anchored to the card's source button. */
const PinMenu: Component<{
  target: TargetAggregation;
  anchor: HTMLElement;
  onClose: (refocus: boolean) => void;
}> = (props) => {
  let el!: HTMLDivElement;
  const rect = props.anchor.getBoundingClientRect();
  const left = Math.max(8, Math.min(rect.right - MENU_WIDTH, window.innerWidth - MENU_WIDTH - 8));
  // Open upward when the button sits in the lower part of the viewport.
  const upward = rect.bottom > window.innerHeight * 0.6;
  const position: JSX.CSSProperties = upward
    ? { bottom: `${window.innerHeight - rect.top + 4}px`, "max-height": `${Math.max(120, rect.top - 12)}px` }
    : { top: `${rect.bottom + 4}px`, "max-height": `${Math.max(120, window.innerHeight - rect.bottom - 12)}px` };

  const thumbs = () => props.target.thumbnails;
  const pin = () => gridState.pins[props.target.target_id];
  const shown = () => resolveThumbnail(thumbs(), gridState, pin());
  const auto = () => resolveThumbnail(thumbs(), gridState, null);
  const filters = () => orderFilters(Object.keys(thumbs()?.filters ?? {}), gridState.filterPriority);
  const isPinnedTo = (p: string) => !!shown()?.pinned && pin() === p;

  const choose = (p: string | null) => {
    setPin(props.target.target_id, p);
    props.onClose(true);
  };

  const items = () => Array.from(el.querySelectorAll<HTMLButtonElement>("button"));
  const onKeyDown = (e: KeyboardEvent) => {
    if (e.key === "Escape") {
      e.stopPropagation();
      props.onClose(true);
    } else if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      const all = items();
      const i = all.indexOf(document.activeElement as HTMLButtonElement);
      all[(i + (e.key === "ArrowDown" ? 1 : all.length - 1)) % all.length]?.focus();
    } else if (e.key === "Tab") {
      props.onClose(false);
    }
  };

  const onOutsideDown = (e: MouseEvent) => {
    const t = e.target as Node;
    if (!el.contains(t) && !props.anchor.contains(t)) props.onClose(false);
  };
  const onScroll = (e: Event) => {
    if (!el.contains(e.target as Node)) props.onClose(false);
  };
  onMount(() => {
    // The Portal mounts its content after this runs, so defer the focus move.
    queueMicrotask(() => (el?.querySelector<HTMLButtonElement>('[aria-checked="true"]') ?? items()[0])?.focus());
    document.addEventListener("mousedown", onOutsideDown);
    window.addEventListener("scroll", onScroll, true);
    window.addEventListener("resize", onScroll);
  });
  onCleanup(() => {
    document.removeEventListener("mousedown", onOutsideDown);
    window.removeEventListener("scroll", onScroll, true);
    window.removeEventListener("resize", onScroll);
  });

  const Item: Component<{ label: string; checked: boolean; extra?: string; onSelect: () => void }> = (p) => (
    <button
      type="button"
      role="menuitemradio"
      aria-checked={p.checked}
      onClick={p.onSelect}
      class="flex w-full items-center gap-2 rounded px-2 py-1.5 text-left text-xs text-theme-text-primary hover:bg-theme-hover focus-visible:bg-theme-hover"
    >
      <span class="w-3 flex-shrink-0 text-theme-accent">
        <Show when={p.checked}><CheckIcon /></Show>
      </span>
      <span class="truncate">{p.label}</span>
      <Show when={p.extra}>
        <span class="ml-auto whitespace-nowrap text-caption text-theme-text-secondary">{p.extra}</span>
      </Show>
    </button>
  );

  return (
    <Portal>
      <div
        ref={el}
        role="menu"
        aria-label={`Thumbnail for ${targetDisplayName(props.target)}`}
        class="glass-popover fixed z-40 overflow-y-auto rounded-[var(--radius-md)] border border-theme-border-em bg-theme-surface p-1 shadow-lg"
        style={{ left: `${left}px`, width: `${MENU_WIDTH}px`, ...position }}
        onKeyDown={onKeyDown}
      >
        <div class="px-2 pt-1.5 pb-2">
          <div class="text-label font-medium uppercase tracking-wider text-theme-text-tertiary">Thumbnail</div>
          <div class="truncate text-xs text-theme-text-primary">{targetDisplayName(props.target)}</div>
        </div>
        <Item
          label="Use default"
          checked={!shown()?.pinned}
          extra={auto() ? `now ${auto()!.label}` : undefined}
          onSelect={() => choose(null)}
        />
        <hr class="my-1 border-theme-border-em" />
        <For each={filters()}>
          {(name) => <Item label={name} checked={isPinnedTo(filterPin(name))} onSelect={() => choose(filterPin(name))} />}
        </For>
        <Show when={thumbs()?.reference_url}>
          <Item label="DSS2 survey" checked={isPinnedTo(DSS_PIN)} onSelect={() => choose(DSS_PIN)} />
        </Show>
      </div>
    </Portal>
  );
};

const Placeholder: Component = () => (
  <div class="absolute inset-0 grid place-items-center bg-theme-base text-theme-text-tertiary" role="img" aria-label="No image available">
    <svg width="34%" viewBox="0 0 48 48" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" aria-hidden="true" style={{ "max-width": "72px" }}>
      <circle cx="24" cy="24" r="15" stroke-dasharray="4 5" />
      <path d="M18 24h12M24 18v12" />
    </svg>
  </div>
);

const TargetCard: Component<{
  target: TargetAggregation;
  menuOpen: boolean;
  onToggleMenu: (anchor: HTMLElement) => void;
}> = (props) => {
  const t = () => props.target;
  const name = () => targetDisplayName(t());
  const resolved = createMemo(() => resolveThumbnail(t().thumbnails, gridState, gridState.pins[t().target_id]));
  // An image that fails to load drops to the placeholder instead of a broken icon.
  const [failedUrl, setFailedUrl] = createSignal<string>();
  const image = () => {
    const r = resolved();
    return r && r.url !== failedUrl() ? r : null;
  };
  const hasChoices = () => {
    const th = t().thumbnails;
    return !!th && (!!th.reference_url || Object.keys(th.filters ?? {}).length > 0);
  };

  return (
    <article
      class="@container group relative flex flex-col overflow-hidden rounded-[var(--radius-md)] border border-theme-border-em bg-theme-base transition-colors hover:border-theme-accent/60 has-[.card-link:focus-visible]:outline-2 has-[.card-link:focus-visible]:outline-offset-2 has-[.card-link:focus-visible]:outline-theme-accent"
    >
      <div class="relative bg-black" style={{ "aspect-ratio": "var(--thumb-ar)" }}>
        <Show when={image()} fallback={<Placeholder />}>
          {(img) => (
            <>
              <img
                src={img().url}
                alt={`${name()}, ${img().label}`}
                loading="lazy"
                decoding="async"
                class="absolute inset-0 h-full w-full object-cover"
                onError={() => setFailedUrl(img().url)}
              />
              <span class="absolute bottom-1.5 left-1.5 inline-flex max-w-[calc(100%-0.75rem)] items-center gap-1 overflow-hidden whitespace-nowrap rounded-full bg-black/75 px-1.5 py-0.5 text-caption font-medium text-white">
                <Show when={img().pinned}>
                  <span class="h-1.5 w-1.5 flex-shrink-0 rounded-full bg-theme-accent" aria-hidden="true" />
                  <span class="@max-[240px]:sr-only">Pinned</span>
                </Show>
                {img().label}
              </span>
            </>
          )}
        </Show>
        <Show when={hasChoices()}>
          <button
            type="button"
            aria-haspopup="menu"
            aria-expanded={props.menuOpen}
            aria-label={`Thumbnail for ${name()}`}
            title="Choose thumbnail"
            onClick={(e) => props.onToggleMenu(e.currentTarget)}
            class="absolute right-1.5 top-1.5 z-10 grid h-7 w-7 place-items-center rounded border border-white/30 bg-black/70 text-white opacity-0 transition-opacity focus-visible:opacity-100 group-hover:opacity-100 group-focus-within:opacity-100 aria-expanded:opacity-100 [@media(hover:none)]:opacity-100"
          >
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round" aria-hidden="true">
              <path d="M12 3 2 8l10 5 10-5-10-5z" /><path d="m2 13 10 5 10-5" />
            </svg>
          </button>
        </Show>
      </div>

      {/* Narrow cards drop fields (container queries on the card width); text never shrinks. */}
      <div class="flex flex-col gap-1.5 px-2.5 py-2 @max-[185px]:px-2 @max-[185px]:py-1.5">
        <div class="flex items-baseline justify-between gap-2 @max-[185px]:flex-col @max-[185px]:gap-0.5">
          <span class="inline-flex min-w-0 max-w-full items-center gap-1.5">
            {/* Stretched link: its ::after covers the card, so the whole card navigates like a list row. */}
            <A
              href={targetHref(t())}
              title={name()}
              class={`card-link min-w-0 truncate text-sm transition-colors outline-none! after:absolute after:inset-0 after:content-[''] group-hover:text-theme-accent ${
                isUncategorized(t()) ? "italic text-theme-text-tertiary" : "text-theme-text-primary"
              }`}
            >
              {name()}
            </A>
            <MosaicLink target={t()} class="relative z-10 flex-shrink-0" />
          </span>
          <span class="whitespace-nowrap text-xs text-theme-text-primary tabular-nums">
            {formatIntegration(t().total_integration_seconds)}
          </span>
        </div>
        <Show when={!isUncategorized(t())}>
          <div class="truncate font-mono text-xs text-theme-text-secondary @max-[185px]:hidden">{t().primary_name}</div>
        </Show>
        <div class="@max-[185px]:hidden">
          <FilterBadges distribution={t().filter_distribution} compact />
        </div>
        <div class="flex justify-between gap-2 whitespace-nowrap text-xs text-theme-accent @max-[185px]:hidden">
          <span class="truncate @max-[240px]:hidden" title={t().equipment.join(" · ")}>{t().equipment.join(" · ")}</span>
          <span class="ml-auto tabular-nums">{targetLastSession(t())}</span>
        </div>
        <Show when={t().matched_sessions != null}>
          <div class="text-xs text-theme-warning tabular-nums @max-[185px]:hidden">
            {t().matched_sessions} of {t().total_sessions} sessions
          </div>
        </Show>
      </div>
    </article>
  );
};

const TargetGrid: Component<{ targets: TargetAggregation[] }> = (props) => {
  const [menu, setMenu] = createSignal<{ target: TargetAggregation; anchor: HTMLElement } | null>(null);

  const closeMenu = (refocus: boolean) => {
    const m = menu();
    setMenu(null);
    if (refocus && m?.anchor.isConnected) m.anchor.focus();
  };

  return (
    <>
      <div
        class="grid gap-3"
        style={{
          "--card-w": `${gridState.size}px`,
          "--thumb-ar": gridState.aspect,
          "grid-template-columns": "repeat(auto-fill, minmax(min(var(--card-w), 100%), 1fr))",
        }}
      >
        <For each={props.targets}>
          {(target) => (
            <TargetCard
              target={target}
              menuOpen={menu()?.target === target}
              onToggleMenu={(anchor) => (menu()?.target === target ? closeMenu(false) : setMenu({ target, anchor }))}
            />
          )}
        </For>
      </div>
      <Show when={menu()} keyed>
        {(m) => <PinMenu target={m.target} anchor={m.anchor} onClose={closeMenu} />}
      </Show>
    </>
  );
};

export default TargetGrid;
