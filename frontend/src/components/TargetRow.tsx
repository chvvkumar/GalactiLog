import { Component, Show, For, createMemo } from "solid-js";
import { useNavigate } from "@solidjs/router";
import { useMutation, useQueryClient } from "@tanstack/solid-query";
// TargetAggregation is the hand-written definition in `../api/types`
// (optional `user_defined`, present `catalog_id`) -- Slice 15 moved it
// there verbatim rather than aliasing the generated schema; `targetData()`
// (this component's data source, via DashboardFilterProvider.tsx) is typed
// against this shape.
import type { TargetAggregation } from "../api/types";
import { useCatalog } from "../store/catalog";
import { useSettingsContext } from "./SettingsProvider";
import { isColumnVisible } from "../utils/displaySettings";
import InlineEditCell from "./InlineEditCell";
import FilterBadges from "./FilterBadges";
import SessionTable from "./SessionTable";
import { formatIntegration } from "../utils/format";
import { apiClient } from "../api/generated/client";
import { unwrap } from "../api/unwrap";
import { MosaicLink, isUncategorized, targetDisplayName, targetHref, targetLastSession } from "./targetParts";

const TargetRow: Component<{
  target: TargetAggregation;
}> = (props) => {
  const { expandedTargets, toggleExpanded } = useCatalog();
  const navigate = useNavigate();
  const ctx = useSettingsContext();
  const queryClient = useQueryClient();
  const vis = () => ctx.columnVisibility();
  const targetCustomColumns = () => (ctx.customColumns() ?? []).filter(c => c.applies_to === "target");

  // Custom values are embedded in the target aggregation payload, so a save
  // invalidates the whole targets query (every page/filter/sort variant).
  const setCustomValueMutation = useMutation(() => ({
    mutationFn: (body: { column_id: string; target_id: string; value: string }) =>
      apiClient.PUT("/api/custom-columns/values", { body }).then(unwrap),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["targets"] });
    },
  }));

  const isOpen = () => expandedTargets().has(props.target.target_id);

  const displayName = () => targetDisplayName(props.target);

  const lastSession = createMemo(() => targetLastSession(props.target) ?? "\u2014");

  return (
    <>
      {/* Desktop table row -- hidden below md */}
      <tr
        class="border-b border-theme-border cursor-pointer hover:bg-theme-hover transition-colors duration-150 hidden md:table-row"
        onClick={() => navigate(targetHref(props.target))}
      >
        <td class={`py-2.5 px-3 hover:text-theme-accent transition-colors ${
          isUncategorized(props.target)
            ? "text-theme-text-tertiary italic"
            : "text-theme-text-primary"
        }`}>
          <span class="inline-flex items-center gap-1.5">
            {displayName()}
            <MosaicLink target={props.target} />
          </span>
        </td>
        <Show when={isColumnVisible(vis(), "dashboard", "builtin", "designation")}>
          <td class="py-2.5 px-3 font-mono text-theme-text-secondary text-xs">
            {isUncategorized(props.target) ? "" : props.target.primary_name}
          </td>
        </Show>
        <Show when={isColumnVisible(vis(), "dashboard", "builtin", "palette")}>
          <td class="py-2.5 px-3">
            <FilterBadges distribution={props.target.filter_distribution} compact />
          </td>
        </Show>
        <Show when={isColumnVisible(vis(), "dashboard", "builtin", "integration")}>
          <td class="py-2.5 px-3 text-theme-text-primary text-xs text-right">
            {formatIntegration(props.target.total_integration_seconds)}
          </td>
        </Show>
        <Show when={isColumnVisible(vis(), "dashboard", "builtin", "equipment")}>
          <td class="py-2.5 px-3 text-theme-accent text-xs">
            {props.target.equipment.join(" \u00b7 ")}
          </td>
        </Show>
        <Show when={isColumnVisible(vis(), "dashboard", "builtin", "last_session")}>
          <td class="py-2.5 px-3 text-theme-accent text-xs text-right">{lastSession()}</td>
        </Show>
        <For each={targetCustomColumns()}>
          {(col) => (
            <Show when={isColumnVisible(vis(), "dashboard", "custom", col.slug)}>
              <td class="py-2.5 px-3 text-right" onClick={(e) => e.stopPropagation()}>
                <InlineEditCell
                  columnType={col.column_type}
                  value={props.target.custom_values?.[col.slug]}
                  dropdownOptions={col.dropdown_options}
                  onSave={(val) => setCustomValueMutation.mutateAsync({
                    column_id: col.id,
                    target_id: props.target.target_id,
                    value: val,
                  }).then(() => undefined)}
                />
              </td>
            </Show>
          )}
        </For>
        <td class="py-2.5 px-3">
          <button
            class="px-2.5 py-1 border border-theme-border-em rounded text-label text-theme-text-secondary hover:text-theme-text-primary hover:border-theme-accent transition-colors"
            onClick={(e) => { e.stopPropagation(); toggleExpanded(props.target.target_id); }}
          >
            {isOpen() ? "Collapse" : "Expand"}
          </button>
        </td>
        <Show when={props.target.matched_sessions != null}>
          <td class="py-2.5 px-3 text-xs text-theme-warning">
            {props.target.matched_sessions} of {props.target.total_sessions} sessions
          </td>
        </Show>
      </tr>

      {/* Mobile card -- shown below md */}
      <tr
        class="md:hidden border-b border-theme-border cursor-pointer hover:bg-theme-hover transition-colors duration-150"
        onClick={() => navigate(targetHref(props.target))}
      >
        <td colspan="99" class="p-3">
          <div class="space-y-1.5">
            <div class="flex items-start justify-between gap-2">
              <span class={`text-sm hover:text-theme-accent transition-colors inline-flex items-center gap-1.5 ${
                isUncategorized(props.target)
                  ? "text-theme-text-tertiary italic"
                  : "text-theme-text-primary"
              }`}>
                {displayName()}
                <MosaicLink target={props.target} />
              </span>
              <button
                class="px-2 py-0.5 border border-theme-border-em rounded text-label text-theme-text-secondary hover:text-theme-text-primary hover:border-theme-accent transition-colors flex-shrink-0"
                onClick={(e) => { e.stopPropagation(); toggleExpanded(props.target.target_id); }}
              >
                {isOpen() ? "Collapse" : "Expand"}
              </button>
            </div>
            <Show when={!isUncategorized(props.target)}>
              <div class="font-mono text-theme-text-secondary text-xs">{props.target.primary_name}</div>
            </Show>
            <div class="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs">
              <span class="text-theme-text-primary">{formatIntegration(props.target.total_integration_seconds)}</span>
              <span class="text-theme-accent">{lastSession()}</span>
            </div>
            <FilterBadges distribution={props.target.filter_distribution} compact />
            <Show when={props.target.equipment.length > 0}>
              <div class="text-theme-accent text-xs">{props.target.equipment.join(" \u00b7 ")}</div>
            </Show>
            <Show when={props.target.matched_sessions != null}>
              <div class="text-xs text-theme-warning">
                {props.target.matched_sessions} of {props.target.total_sessions} sessions
              </div>
            </Show>
          </div>
        </td>
      </tr>

      {/* Expanded session table (both layouts) */}
      <Show when={isOpen()}>
        <tr class="bg-theme-surface">
          <td colspan="99" class="px-3 py-2">
            <SessionTable
              sessions={props.target.sessions}
              onDeepDive={(date) => {
                navigate(`/targets/${encodeURIComponent(props.target.target_id)}?session=${date}`);
              }}
            />
          </td>
        </tr>
      </Show>
    </>
  );
};

export default TargetRow;
