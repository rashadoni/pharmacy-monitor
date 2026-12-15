// Ссылка на цену у товара на сайте и запись цены строки «нас обходят» — общие
// для главной кабинета Avromed (position-home.tsx) и аптечной (price-scoreboard.tsx).
import type { BeatenRow } from "@/lib/api";
import { formatPrice } from "@/lib/utils";

export function PriceLink({ url, children }: { url: string | null; children: React.ReactNode }) {
  if (!url) return <>{children}</>;
  return (
    <a
      href={url}
      target="_blank"
      rel="noopener noreferrer"
      className="underline decoration-border underline-offset-4 hover:text-foreground hover:decoration-current"
    >
      {children}
    </a>
  );
}

/** Таблетка стоит копейки: до сотых две разные цены за штуку сошлись бы в одну. */
export function beatenPrice(row: BeatenRow, value: number, locale: string): string {
  return formatPrice(value, locale, row.per_unit ? 4 : 2);
}
