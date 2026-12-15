// Расчёты блока цен аптечной главной (components/price-scoreboard.tsx) и советов
// на ней (components/pharmacy-home.tsx). Без импортов через `@/`: модуль читает
// vitest, у которого алиаса нет; типы стираются до исполнения.
import type { BeatenRow, RivalPosition, RoiAction } from "./api";

export type Verdict = "we" | "they" | "even" | "none";
export type Platform = "site" | "wolt";

/** Кто чаще дешевле; «none» — общих товаров нет, сравнивать нечего. */
export function verdict(rival: RivalPosition): Verdict {
  const total = rival.own_cheaper + rival.same_price + rival.own_dearer;
  if (total === 0) return "none";
  if (rival.own_cheaper > rival.own_dearer) return "we";
  if (rival.own_dearer > rival.own_cheaper) return "they";
  return "even";
}

/** Доли полосы в процентах: мы дешевле, цена та же, мы дороже. */
export function shares(rival: RivalPosition): [number, number, number] {
  const total = rival.own_cheaper + rival.same_price + rival.own_dearer;
  if (total === 0) return [0, 0, 0];
  return [rival.own_cheaper, rival.same_price, rival.own_dearer].map(
    (part) => (part / total) * 100,
  ) as [number, number, number];
}

/** Сайты и Wolt одной таблицей, по размеру разницы. */
export function mergeBeaten(
  sites: readonly BeatenRow[],
  wolt: readonly BeatenRow[],
  limit: number,
): { row: BeatenRow; platform: Platform }[] {
  return [
    ...sites.map((row) => ({ row, platform: "site" as const })),
    ...wolt.map((row) => ({ row, platform: "wolt" as const })),
  ]
    .sort((a, b) => b.row.gap_pct - a.row.gap_pct)
    .slice(0, limit);
}

/** «Конкурент дешевле» на главной уже стоит в таблице выше: в советах — остальное. */
export function homeActions<T extends Pick<RoiAction, "type">>(items: readonly T[]): T[] {
  return items.filter((item) => item.type !== "undercut");
}

/** Разница за единицу показывается, только если она есть и не ноль. */
export function showsUnitGap(action: Pick<RoiAction, "unit_gap_azn" | "spread_pct">): boolean {
  return action.unit_gap_azn != null && action.unit_gap_azn !== 0 && action.spread_pct != null;
}
