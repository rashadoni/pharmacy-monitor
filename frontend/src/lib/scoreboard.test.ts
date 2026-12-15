import { describe, expect, it } from "vitest";
import type { BeatenRow, RivalPosition } from "./api";
import { homeActions, mergeBeaten, shares, showsUnitGap, verdict } from "./scoreboard";

const rival = (own_cheaper: number, same_price: number, own_dearer: number): RivalPosition => ({
  key: "r",
  title: "R",
  common: own_cheaper + same_price + own_dearer,
  own_cheaper,
  same_price,
  own_dearer,
});

const beaten = (name: string, gap_pct: number): BeatenRow => ({
  id: null,
  name,
  own_price: 10,
  rival: "R",
  rival_price: 8,
  per_unit: false,
  gap_pct,
  own_url: null,
  rival_url: null,
});

describe("price scoreboard", () => {
  it("says who is cheaper more often, and says nothing without shared products", () => {
    expect(verdict(rival(55, 101, 78))).toBe("they");
    expect(verdict(rival(73, 40, 70))).toBe("we");
    expect(verdict(rival(5, 10, 5))).toBe("even");
    expect(verdict(rival(0, 0, 0))).toBe("none");
  });

  it("splits the bar into shares that add up to the whole", () => {
    const [cheaper, same, dearer] = shares(rival(1, 2, 1));
    expect([cheaper, same, dearer]).toEqual([25, 50, 25]);
    expect(shares(rival(0, 0, 0))).toEqual([0, 0, 0]);
  });

  it("merges websites and Wolt by gap and keeps the limit", () => {
    const rows = mergeBeaten(
      [beaten("a", 41.2), beaten("b", 30)],
      [beaten("c", 36), beaten("d", 20)],
      3,
    );
    expect(rows.map(({ row, platform }) => `${row.name}:${platform}`)).toEqual([
      "a:site",
      "c:wolt",
      "b:site",
    ]);
  });

  it("leaves undercut advice out of the home tips, the table above already has it", () => {
    const items = [{ type: "undercut" }, { type: "price_raise" }, { type: "assortment_gap" }];
    expect(homeActions(items).map((item) => item.type)).toEqual(["price_raise", "assortment_gap"]);
  });

  it("does not show a zero per-unit gap", () => {
    expect(showsUnitGap({ unit_gap_azn: 0, spread_pct: 0 })).toBe(false);
    expect(showsUnitGap({ unit_gap_azn: null, spread_pct: 3 })).toBe(false);
    expect(showsUnitGap({ unit_gap_azn: -4.21, spread_pct: -40 })).toBe(true);
  });
});
