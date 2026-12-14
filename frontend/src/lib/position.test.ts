import { describe, expect, it } from "vitest";

import { barShares } from "./position";

describe("полоски «дешевле / дороже»", () => {
  it("считаются от доли общих товаров, самая большая — во всю длину", () => {
    const { max, rows } = barShares([
      { common: 1000, own_cheaper: 100, own_dearer: 200 },
      { common: 100, own_cheaper: 40, own_dearer: 10 },
    ]);
    expect(max).toBeCloseTo(0.4);
    expect(rows[0].cheaper).toBeCloseTo(0.25);
    expect(rows[0].dearer).toBeCloseTo(0.5);
    expect(rows[1].cheaper).toBeCloseTo(1);
    expect(rows[1].dearer).toBeCloseTo(0.25);
  });

  it("общая шкала двух площадок; без общих товаров и без разницы — нули", () => {
    expect(barShares([{ common: 10, own_cheaper: 2, own_dearer: 0 }], 0.4).rows[0].cheaper).toBeCloseTo(0.5);
    expect(barShares([{ common: 0, own_cheaper: 0, own_dearer: 0 }]).rows).toEqual([{ cheaper: 0, dearer: 0 }]);
    expect(barShares([]).max).toBe(0);
  });
});
