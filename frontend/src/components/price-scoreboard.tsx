"use client";

// Блок цен на главной аптечного экземпляра. Числа те же, что у кабинета Avromed
// (GET /api/v1/dash/position, src/position.py), но вид свой: по карточке-счёту на
// каждого конкурента и одна общая таблица «где нас обходят» для сайтов и Wolt.
import { useQuery } from "@tanstack/react-query";
import { ArrowRight } from "lucide-react";
import { useLocale, useTranslations } from "next-intl";
import { QueryErrorState } from "@/components/query-error-state";
import { Link } from "@/i18n/navigation";
import {
  api,
  isFullCatalogTrustError,
  type BeatenRow,
  type PositionSide,
  type SystemStatus,
} from "@/lib/api";
import { SITES, siteDomain } from "@/lib/site-profile";
import { formatNumber, formatPrice, formatRelative } from "@/lib/utils";

type Rival = PositionSide["rivals"][number];
type Platform = "site" | "wolt";

// Сервер отдаёт по восемь строк на площадку (src/position.py, BEATEN_LIMIT): больше
// восьми из объединения могли бы оказаться не самыми большими разницами.
const BEATEN_ROWS = 8;

export function PriceScoreboard({ status }: { status?: SystemStatus }) {
  const t = useTranslations("overview");
  const tCabinet = useTranslations("cabinet");
  const tCommon = useTranslations("common");
  const locale = useLocale();
  const positionQ = useQuery({ queryKey: ["position"], queryFn: api.position });
  const data = positionQ.data;

  if (positionQ.isPending) return <ScoreboardSkeleton label={tCommon("loading")} />;
  if (positionQ.isError || !data) {
    return (
      <QueryErrorState
        message={
          isFullCatalogTrustError(positionQ.error)
            ? tCommon("financial_data_paused")
            : tCabinet("load_error")
        }
        retryLabel={tCommon("retry")}
        onRetry={() => void positionQ.refetch()}
      />
    );
  }

  const siteUpdated = (key: string) => {
    const info = status?.sites.find((item) => item.site === key);
    return info?.last_seen_at ? formatRelative(info.last_seen_at, locale) : null;
  };
  const woltUpdated = data.wolt.updated_at ? formatRelative(data.wolt.updated_at, locale) : null;
  const beaten = [
    ...data.sites.beaten.map((row) => ({ row, platform: "site" as Platform })),
    ...data.wolt.beaten.map((row) => ({ row, platform: "wolt" as Platform })),
  ]
    .sort((a, b) => b.row.gap_pct - a.row.gap_pct)
    .slice(0, BEATEN_ROWS);

  return (
    <div className="space-y-8">
      <RivalGroup
        heading={t("score_sites")}
        sub={t("score_sites_sub", { domain: siteDomain(data.sites.own) })}
        href="/comparison"
        linkLabel={tCabinet("sites_link")}
        rivals={data.sites.rivals}
        updated={(rival) => siteUpdated(rival.key)}
      />
      <RivalGroup
        heading={t("score_wolt")}
        sub={
          SITES.includes(data.wolt.own)
            ? tCabinet("wolt_own_site", { name: data.wolt.own_title })
            : tCabinet("wolt_own", { name: data.wolt.own_title })
        }
        href="/wolt"
        linkLabel={tCabinet("wolt_link")}
        rivals={data.wolt.rivals}
        updated={() => woltUpdated}
      />
      <BeatenTable rows={beaten} />
    </div>
  );
}

function RivalGroup({
  heading,
  sub,
  href,
  linkLabel,
  rivals,
  updated,
}: {
  heading: string;
  sub: string;
  href: string;
  linkLabel: string;
  rivals: Rival[];
  updated: (rival: Rival) => string | null;
}) {
  const tCabinet = useTranslations("cabinet");
  return (
    <section className="space-y-3">
      <div className="flex flex-wrap items-end justify-between gap-x-4 gap-y-1">
        <div>
          <h2 className="text-lg font-bold">{heading}</h2>
          <p className="text-sm text-muted-foreground">{sub}</p>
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
      {rivals.length === 0 ? (
        <p className="rounded-xl border border-border bg-card p-5 text-sm text-muted-foreground">
          {tCabinet("no_pairs")}
        </p>
      ) : (
        <ul className="grid gap-4 sm:grid-cols-2 xl:grid-cols-3">
          {rivals.map((rival) => (
            <li key={rival.key}>
              <RivalCard rival={rival} updated={updated(rival)} />
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

function RivalCard({ rival, updated }: { rival: Rival; updated: string | null }) {
  const t = useTranslations("overview");
  const tCabinet = useTranslations("cabinet");
  const locale = useLocale();
  const total = rival.own_cheaper + rival.same_price + rival.own_dearer;
  const pct = (part: number) => (total > 0 ? (part / total) * 100 : 0);
  const verdict =
    rival.own_cheaper > rival.own_dearer
      ? { text: t("verdict_we"), tone: "text-success" }
      : rival.own_dearer > rival.own_cheaper
        ? { text: t("verdict_they"), tone: "text-destructive" }
        : { text: t("verdict_even"), tone: "text-muted-foreground" };
  if (total === 0) {
    return (
      <article className="flex h-full flex-col rounded-xl border border-border bg-card p-5">
        <h3 className="font-semibold">{rival.title}</h3>
        <p className="mt-1 text-sm text-muted-foreground">{tCabinet("no_pairs")}</p>
      </article>
    );
  }
  const parts = [
    { value: rival.own_cheaper, label: t("legend_cheaper"), bar: "bg-success", text: "text-success" },
    { value: rival.same_price, label: t("legend_same"), bar: "bg-muted-foreground/35", text: "text-foreground" },
    { value: rival.own_dearer, label: t("legend_dearer"), bar: "bg-destructive", text: "text-destructive" },
  ];
  return (
    <article className="flex h-full flex-col rounded-xl border border-border bg-card p-5">
      <h3 className="font-semibold">{rival.title}</h3>
      <p className={`mt-1 text-lg font-bold ${verdict.tone}`}>{verdict.text}</p>
      <div className="mt-4 flex h-2.5 overflow-hidden rounded-full bg-secondary" aria-hidden="true">
        {parts.map((part) => (
          <span key={part.label} className={part.bar} style={{ width: `${pct(part.value)}%` }} />
        ))}
      </div>
      <dl className="mt-4 grid grid-cols-3 gap-2">
        {parts.map((part) => (
          <div key={part.label}>
            <dt className="text-xs text-muted-foreground">{part.label}</dt>
            <dd className={`text-xl font-semibold tabular-nums ${part.text}`}>
              {formatNumber(part.value, locale)}
            </dd>
          </div>
        ))}
      </dl>
      <p className="mt-auto pt-4 text-xs text-muted-foreground">
        {tCabinet("common_items", { count: rival.common })}
        {updated && <> · {tCabinet("updated", { when: updated })}</>}
      </p>
    </article>
  );
}

function BeatenTable({ rows }: { rows: { row: BeatenRow; platform: Platform }[] }) {
  const t = useTranslations("overview");
  const tCabinet = useTranslations("cabinet");
  const locale = useLocale();
  // Таблетка стоит копейки: до сотых две разные цены за штуку сошлись бы в одну.
  const price = (row: BeatenRow, value: number) => formatPrice(value, locale, row.per_unit ? 4 : 2);
  return (
    <section className="space-y-3" aria-labelledby="beaten-title">
      <div>
        <h2 id="beaten-title" className="text-lg font-bold">
          {t("beaten_title")}
        </h2>
        <p className="text-sm text-muted-foreground">{t("beaten_sub")}</p>
      </div>
      {rows.length === 0 ? (
        <p className="rounded-xl border border-border bg-card p-5 text-sm text-muted-foreground">
          {tCabinet("beaten_none")}
        </p>
      ) : (
        <div className="overflow-x-auto rounded-xl border border-border bg-card">
          <table className="w-full text-sm" aria-labelledby="beaten-title">
            <thead className="bg-secondary/60 text-xs text-muted-foreground">
              <tr>
                <th scope="col" className="px-4 py-2.5 text-left font-medium">{t("col_product")}</th>
                <th scope="col" className="hidden px-4 py-2.5 text-right font-medium md:table-cell">{t("col_ours")}</th>
                <th scope="col" className="hidden px-4 py-2.5 text-left font-medium md:table-cell">{t("col_rival")}</th>
                <th scope="col" className="hidden px-4 py-2.5 text-right font-medium md:table-cell">{t("col_their")}</th>
                <th scope="col" className="px-4 py-2.5 text-right font-medium">{t("col_gap")}</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border">
              {rows.map(({ row, platform }, index) => {
                const tag = platform === "site" ? t("platform_site") : t("platform_wolt");
                return (
                  <tr key={`${platform}|${row.id ?? row.own_url ?? row.name}|${index}`}>
                    <td className="px-4 py-3 align-top">
                      <span className="[overflow-wrap:anywhere]">{row.name}</span>
                      {row.per_unit && (
                        <span className="block text-xs text-muted-foreground">{tCabinet("per_unit")}</span>
                      )}
                      <span className="mt-0.5 block text-xs tabular-nums text-muted-foreground md:hidden">
                        <PriceLink url={row.own_url}>{tCabinet("own_price", { price: price(row, row.own_price) })}</PriceLink>
                        {" · "}
                        <PriceLink url={row.rival_url}>
                          {row.rival} ({tag}) {price(row, row.rival_price)}
                        </PriceLink>
                      </span>
                    </td>
                    <td className="hidden px-4 py-3 text-right align-top tabular-nums md:table-cell">
                      <PriceLink url={row.own_url}>{price(row, row.own_price)}</PriceLink>
                    </td>
                    <td className="hidden px-4 py-3 align-top md:table-cell">
                      {row.rival}
                      <span className="ml-2 rounded-full bg-secondary px-2 py-0.5 text-[11px] text-muted-foreground">
                        {tag}
                      </span>
                    </td>
                    <td className="hidden px-4 py-3 text-right align-top tabular-nums md:table-cell">
                      <PriceLink url={row.rival_url}>{price(row, row.rival_price)}</PriceLink>
                    </td>
                    <td className="whitespace-nowrap px-4 py-3 text-right align-top font-semibold tabular-nums text-destructive">
                      {t("gap_value", { pct: formatNumber(row.gap_pct, locale) })}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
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

function ScoreboardSkeleton({ label }: { label: string }) {
  return (
    <div role="status">
      <span className="sr-only">{label}</span>
      <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-3" aria-hidden="true">
        {[0, 1, 2].map((card) => (
          <div key={card} className="space-y-3 rounded-xl border border-border bg-card p-5">
            <div className="h-5 w-32 animate-pulse rounded bg-muted" />
            <div className="h-6 w-44 animate-pulse rounded bg-muted" />
            <div className="h-2.5 w-full animate-pulse rounded-full bg-muted" />
            <div className="h-10 w-full animate-pulse rounded bg-muted" />
          </div>
        ))}
      </div>
    </div>
  );
}
