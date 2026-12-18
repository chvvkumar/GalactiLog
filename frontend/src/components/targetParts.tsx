// Pieces shared by the dashboard's list row (TargetRow) and grid card (TargetGrid).
import { Component, Show } from "solid-js";
import { A } from "@solidjs/router";
import type { TargetAggregation } from "../api/types";

export const isUncategorized = (t: TargetAggregation) => t.target_id === "obj:__uncategorized__";

export const targetDisplayName = (t: TargetAggregation) => t.aliases[0] || t.primary_name;

export const targetHref = (t: TargetAggregation) => `/targets/${encodeURIComponent(t.target_id)}?view=sessions`;

export function targetLastSession(t: TargetAggregation): string | undefined {
  return t.sessions.reduce<string | undefined>(
    (max, s) => (max === undefined || s.session_date > max ? s.session_date : max),
    undefined,
  );
}

export const MosaicLink: Component<{ target: TargetAggregation; class?: string }> = (props) => (
  <Show when={props.target.mosaic_id}>
    <A
      href={`/mosaics/${props.target.mosaic_id}`}
      class={`text-theme-accent ${props.class ?? ""}`}
      title={`Mosaic: ${props.target.mosaic_name}`}
      onClick={(e) => e.stopPropagation()}
    >
      <svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor">
        <rect x="2" y="2" width="9" height="9" rx="1" /><rect x="13" y="2" width="9" height="9" rx="1" />
        <rect x="2" y="13" width="9" height="9" rx="1" /><rect x="13" y="13" width="9" height="9" rx="1" />
      </svg>
    </A>
  </Show>
);
