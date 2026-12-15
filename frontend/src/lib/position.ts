// Полоски «дешевле / дороже» на главной кабинета (components/position-home.tsx).
// Без импортов через `@/`: модуль читает vitest, у которого алиаса нет.

export type RivalCounts = { common: number; own_cheaper: number; own_dearer: number };

/**
 * Длины полосок, 0…1. Считаются от доли общих товаров, а не от их числа: у одного
 * конкурента общих товаров тысячи, у другого сотни, и по числу второй всегда
 * выглядел бы безобидным. `max` — самая большая доля: она занимает всю длину.
 */
export function barShares(
  rivals: readonly RivalCounts[],
  max?: number,
): { max: number; rows: { cheaper: number; dearer: number }[] } {
  const share = (part: number, whole: number) => (whole > 0 ? part / whole : 0);
  const raw = rivals.map((rival) => ({
    cheaper: share(rival.own_cheaper, rival.common),
    dearer: share(rival.own_dearer, rival.common),
  }));
  const top = max ?? Math.max(0, ...raw.flatMap((row) => [row.cheaper, row.dearer]));
  const scaled = (value: number) => (top > 0 ? Math.min(1, value / top) : 0);
  return {
    max: top,
    rows: raw.map((row) => ({ cheaper: scaled(row.cheaper), dearer: scaled(row.dearer) })),
  };
}
