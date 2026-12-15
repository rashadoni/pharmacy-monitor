"use client";

// Главная кабинета: сначала ответ «где мы дешевле, где дороже», потом товары, по
// которым нас обходят. Сайты и Wolt — рядом и раздельно: это разные цены. Числа
// считает сервер (src/position.py), здесь только вид. Аптечный экземпляр ставит
// эту же главную и добавляет к ней своё через `aside`, `notices` и `children`.
import { useQuery } from "@tanstack/react-query";
import { ArrowRight } from "lucide-react";
import { useLocale, useTranslations } from "next-intl";
import { QueryErrorState } from "@/components/query-error-state";
import { Link } from "@/i18n/navigation";
import { api, isFullCatalogTrustError, type BeatenRow, type PositionSide } from "@/lib/api";
import { barShares } from "@/lib/position";
import { PROFILE, SITES, siteDomain } from "@/lib/site-profile";
import { formatNumber, formatPrice, formatRelative } from "@/lib/utils";

// У Avromed углы прямые (--radius 2px); аптечный вид скругляет карточки.
const ROUNDED = PROFILE.theme === "graphite";
const CARD = ROUNDED ? "rounded-xl overflow-hidden" : "";
const BAR = ROUNDED ? "rounded-[3px]" : "";

export function PositionHome({
  aside,
  notices,
  children,
}: {
  /** Справа от заголовка: кнопки действий. */
  aside?: React.ReactNode;
  /** Под заголовком: предупреждения о данных. */
  notices?: React.ReactNode;
  /** После двух площадок. */
  children?: React.ReactNode;
} = {}) {
  const t = useTranslations("cabinet");
  const tCommon = useTranslations("common");
  const locale = useLocale();
  const positionQ = useQuery({ queryKey: ["position"], queryFn: api.position });
  const statusQ = useQuery({
    queryKey: ["system-status"],
    queryFn: api.systemStatus,
    staleTime: 30_000,
  });
  const data = positionQ.data;
  // Одна шкала на обе площадки: полоски сравнимы между собой.
  const scale = data ? barShares([...data.sites.rivals, ...data.wolt.rivals]).max : 0;
  const siteFreshness = statusQ.data?.sites ?? [];

  return (
    <div className="space-y-6">
      <header className="flex items-start justify-between gap-3">
        <div className="space-y-1">
          <h1 className="text-2xl font-bold md:text-[1.75rem] md:leading-9">{t("title")}</h1>
          <p className="max-w-[70ch] text-sm text-muted-foreground">{t("subtitle")}</p>
        </div>
        {aside && <div className="shrink-0">{aside}</div>}
      </header>
      {notices}

      {positionQ.isPending && <HomeSkeleton label={tCommon("loading")} />}
      {positionQ.isError && (
        <QueryErrorState
          message={
            isFullCatalogTrustError(positionQ.error)
              ? tCommon("financial_data_paused")
              : t("load_error")
          }
          retryLabel={tCommon("retry")}
          onRetry={() => void positionQ.refetch()}
        />
      )}

      {data && (
        <div className="grid gap-6 xl:grid-cols-2">
          <Side
            side={data.sites}
            scale={scale}
            heading={t("sites_heading")}
            own={t("sites_own", { name: data.sites.own_title, domain: siteDomain(data.sites.own) })}
            href="/comparison"
            linkLabel={t("sites_link")}
            locale={locale}
          >
            {SITES.map((site) => {
              const info = siteFreshness.find((item) => item.site === site);
              const late =
                info?.hours_since != null && info.hours_since > info.max_age_hours;
              return (
                <li key={site}>
                  <Link
                    href={`/site/${site}`}
                    prefetch={false}
                    className="underline decoration-border underline-offset-4 hover:decoration-current"
                  >
                    {siteDomain(site)}
                  </Link>{" "}
                  <span className={late ? "font-medium text-warning" : undefined}>
                    {info?.last_seen_at
                      ? t("updated", { when: formatRelative(info.last_seen_at, locale) })
                      : ""}
                  </span>
                </li>
              );
            })}
          </Side>
          <Side
            side={data.wolt}
            scale={scale}
            heading={t("wolt_heading")}
            own={
              // Своей аптеки на Wolt может не быть: тогда рядом стоят цены с сайта.
              SITES.includes(data.wolt.own)
                ? t("wolt_own_site", { name: data.wolt.own_title })
                : t("wolt_own", { name: data.wolt.own_title })
            }
            href="/wolt"
            linkLabel={t("wolt_link")}
            locale={locale}
          >
            {data.wolt.updated_at && (
              <li>{t("updated", { when: formatRelative(data.wolt.updated_at, locale) })}</li>
            )}
          </Side>
        </div>
      )}
      {children}
    </div>
  );
}

function Side({
  side,
  scale,
  heading,
  own,
  href,
  linkLabel,
  locale,
  children,
}: {
  side: PositionSide;
  scale: number;
  heading: string;
  own: string;
  href: string;
  linkLabel: string;
  locale: string;
  children?: React.ReactNode;
}) {
  const t = useTranslations("cabinet");
  const n = (value: number) => formatNumber(value, locale);
  const shares = barShares(side.rivals, scale);
  return (
    <section className={`flex min-w-0 flex-col border border-border bg-card ${CARD}`}>
      <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1 px-5 pb-4 pt-5">
        <div>
          <h2 className="text-lg font-bold">{heading}</h2>
          <p className="text-sm text-muted-foreground">{own}</p>
        </div>
        <Link
          href={href}
          prefetch={false}
          className="inline-flex min-h-11 items-center gap-1.5 text-sm font-semibold text-primary underline-offset-4 hover:underline md:min-h-0"
        >
          {linkLabel}
          <ArrowRight className="h-4 w-4" aria-hidden="true" />
        </Link>
      </div>

      {side.rivals.length === 0 ? (
        <p className="border-t border-border px-5 py-6 text-sm text-muted-foreground">
          {t("no_pairs")}
        </p>
      ) : (
        <table className="w-full border-t border-border text-sm">
          <caption className="sr-only">{t("table_caption", { heading })}</caption>
          <thead>
            <tr className="text-xs text-muted-foreground">
              <th scope="col" className="px-5 pb-1 pt-3 text-left font-medium">
                {t("rival")}
              </th>
              <th scope="col" className="w-[24%] pb-1 pr-2 pt-3 text-right font-medium sm:w-[28%]">
                {t("we_cheaper")}
              </th>
              <th
                scope="col"
                className="w-[24%] border-l border-foreground/40 pb-1 pl-2 pt-3 text-left font-medium sm:w-[28%]"
              >
                {t("we_dearer")}
              </th>
              <th
                scope="col"
                className="hidden px-5 pb-1 pt-3 text-right font-medium sm:table-cell"
              >
                {t("same")}
              </th>
            </tr>
          </thead>
          <tbody>
            {side.rivals.map((rival, index) => (
              <tr key={rival.key}>
                <th scope="row" className="px-5 py-2.5 text-left align-middle font-semibold">
                  {rival.title}
                  <span className="block text-xs font-normal text-muted-foreground">
                    {t("common_items", { count: rival.common })}
                  </span>
                </th>
                <td className="py-2.5 pr-0 align-middle">
                  <div className="flex items-center justify-end gap-2">
                    <span className="font-semibold tabular-nums text-success">
                      {n(rival.own_cheaper)}
                    </span>
                    <span
                      className={`h-5 shrink-0 bg-success ${BAR}`}
                      style={{ width: `${shares.rows[index].cheaper * 65}%` }}
                      aria-hidden="true"
                    />
                  </div>
                </td>
                <td className="border-l border-foreground/40 py-2.5 align-middle">
                  <div className="flex items-center gap-2">
                    <span
                      className={`h-5 shrink-0 bg-destructive ${BAR}`}
                      style={{ width: `${shares.rows[index].dearer * 65}%` }}
                      aria-hidden="true"
                    />
                    <span className="font-semibold tabular-nums text-destructive">
                      {n(rival.own_dearer)}
                    </span>
                  </div>
                </td>
                <td className="hidden px-5 py-2.5 text-right align-middle tabular-nums text-muted-foreground sm:table-cell">
                  {n(rival.same_price)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      <div className="mt-2 flex-1 border-t border-border px-5 pt-5">
        <h3 className="font-semibold">{t("beaten_heading")}</h3>
        {side.beaten.length === 0 ? (
          <p className="pb-5 pt-2 text-sm text-muted-foreground">{t("beaten_none")}</p>
        ) : (
          <BeatenList rows={side.beaten} locale={locale} />
        )}
      </div>

      {children && (
        <ul className="flex flex-wrap gap-x-5 gap-y-1 border-t border-border px-5 py-3 text-xs text-muted-foreground">
          {children}
        </ul>
      )}
    </section>
  );
}

function BeatenList({ rows, locale }: { rows: BeatenRow[]; locale: string }) {
  const t = useTranslations("cabinet");
  return (
    <ul className="divide-y divide-border pb-3 pt-1">
      {rows.map((row) => {
        // Таблетка стоит копейки: до сотых две разные цены за штуку сошлись бы в одну.
        const digits = row.per_unit ? 4 : 2;
        return (
          <li
            key={`${row.name}|${row.rival}`}
            className="grid grid-cols-[minmax(0,1fr)_auto] items-baseline gap-x-4 gap-y-0.5 py-2.5 text-sm"
          >
            <span className="min-w-0 break-words">{row.name}</span>
            <span className="text-right font-semibold tabular-nums text-destructive">
              {t("gap", { pct: `${formatNumber(row.gap_pct, locale)}` })}
            </span>
            <span className="col-span-2 text-xs tabular-nums text-muted-foreground">
              <PriceLink url={row.own_url}>
                {t("own_price", { price: formatPrice(row.own_price, locale, digits) })}
              </PriceLink>
              {" · "}
              <PriceLink url={row.rival_url}>
                {t("rival_price", { name: row.rival, price: formatPrice(row.rival_price, locale, digits) })}
              </PriceLink>
              {row.per_unit && <> · {t("per_unit")}</>}
            </span>
          </li>
        );
      })}
    </ul>
  );
}

function PriceLink({ url, children }: { url: string | null; children: React.ReactNode }) {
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

function HomeSkeleton({ label }: { label: string }) {
  return (
    <div role="status">
      <span className="sr-only">{label}</span>
      <div className="grid gap-6 xl:grid-cols-2" aria-hidden="true">
        {[0, 1].map((side) => (
          <div key={side} className={`space-y-4 border border-border bg-card p-5 ${CARD}`}>
            <div className="h-6 w-40 animate-pulse bg-muted" />
            {[0, 1, 2, 3, 4].map((line) => (
              <div key={line} className="h-5 w-full animate-pulse bg-muted" />
            ))}
          </div>
        ))}
      </div>
    </div>
  );
}
