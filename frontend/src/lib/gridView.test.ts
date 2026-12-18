import { describe, it, expect, beforeEach } from "vitest";
import {
  DSS_PIN,
  defaultGridState,
  filterPin,
  loadGridState,
  orderFilters,
  resolveThumbnail,
  type ThumbnailConfig,
} from "./gridView";

const config = (over: Partial<ThumbnailConfig> = {}): ThumbnailConfig => ({
  sources: [
    { id: "frame", enabled: true },
    { id: "dss", enabled: true },
  ],
  filterPriority: ["L", "Ha", "R", "G", "B", "OIII", "SII"],
  ...over,
});

const REF = "/api/targets/abc/reference-thumbnail";
const sho = { reference_url: REF, filters: { SII: "/thumbnails/s.jpg", OIII: "/thumbnails/o.jpg", Ha: "/thumbnails/h.jpg" } };

describe("resolveThumbnail", () => {
  it("shows the first filter in priority order that the target has", () => {
    expect(resolveThumbnail(sho, config())).toEqual({ url: "/thumbnails/h.jpg", label: "Ha", pinned: false });
    expect(resolveThumbnail(sho, config({ filterPriority: ["OIII", "Ha"] }))?.label).toBe("OIII");
  });

  it("falls through priority filters the target lacks, then to unlisted filters alphabetically", () => {
    const t = { reference_url: null, filters: { Zeta: "/thumbnails/z.jpg", "No filter": "/thumbnails/n.jpg" } };
    expect(resolveThumbnail(t, config())?.label).toBe("No filter");
    expect(orderFilters(["Zeta", "SII", "Alpha", "L"], config().filterPriority)).toEqual(["L", "SII", "Alpha", "Zeta"]);
  });

  it("falls through to the next source when the first has nothing", () => {
    expect(resolveThumbnail({ reference_url: REF, filters: {} }, config())).toEqual({ url: REF, label: "DSS2", pinned: false });
  });

  it("follows source order and skips disabled sources", () => {
    const dssFirst = config({ sources: [{ id: "dss", enabled: true }, { id: "frame", enabled: true }] });
    expect(resolveThumbnail(sho, dssFirst)?.label).toBe("DSS2");
    const dssOff = config({ sources: [{ id: "dss", enabled: false }, { id: "frame", enabled: true }] });
    expect(resolveThumbnail(sho, dssOff)?.label).toBe("Ha");
    const frameOff = config({ sources: [{ id: "frame", enabled: false }, { id: "dss", enabled: true }] });
    expect(resolveThumbnail({ reference_url: null, filters: sho.filters }, frameOff)).toBeNull();
  });

  it("lets a pin win over the global order, even for a disabled source", () => {
    expect(resolveThumbnail(sho, config(), filterPin("SII"))).toEqual({ url: "/thumbnails/s.jpg", label: "SII", pinned: true });
    const dssOff = config({ sources: [{ id: "frame", enabled: true }, { id: "dss", enabled: false }] });
    expect(resolveThumbnail(sho, dssOff, DSS_PIN)).toEqual({ url: REF, label: "DSS2", pinned: true });
  });

  it("falls back to the default when the pinned image is gone", () => {
    expect(resolveThumbnail(sho, config(), filterPin("L"))).toEqual({ url: "/thumbnails/h.jpg", label: "Ha", pinned: false });
    expect(resolveThumbnail({ reference_url: null, filters: sho.filters }, config(), DSS_PIN)?.pinned).toBe(false);
  });

  it("returns null when nothing is available", () => {
    expect(resolveThumbnail(null, config())).toBeNull();
    expect(resolveThumbnail(undefined, config(), DSS_PIN)).toBeNull();
    expect(resolveThumbnail({ reference_url: null, filters: {} }, config(), filterPin("Ha"))).toBeNull();
  });
});

describe("loadGridState", () => {
  beforeEach(() => localStorage.clear());

  it("degrades to defaults on corrupt or foreign storage", () => {
    localStorage.setItem("galactilog.dashboardGrid.v1", "{not json");
    expect(loadGridState()).toEqual(defaultGridState());
    localStorage.setItem(
      "galactilog.dashboardGrid.v1",
      JSON.stringify({ view: "wall", size: 9999, aspect: "2/1", sources: [{ id: "dss", enabled: true }], pins: { a: 1 } }),
    );
    expect(loadGridState()).toEqual({ ...defaultGridState(), size: 440 });
  });

  it("keeps valid stored values", () => {
    const stored = {
      view: "grid",
      size: 300,
      aspect: "16/9",
      sources: [{ id: "dss", enabled: true }, { id: "frame", enabled: false }],
      filterPriority: ["Ha", "OIII"],
      pins: { "obj:m31": "filter:Ha" },
    };
    localStorage.setItem("galactilog.dashboardGrid.v1", JSON.stringify(stored));
    expect(loadGridState()).toEqual(stored);
  });
});
