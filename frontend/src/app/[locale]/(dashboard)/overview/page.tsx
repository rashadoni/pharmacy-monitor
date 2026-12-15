"use client";

import { useQuery } from "@tanstack/react-query";
import { ChevronDown, ChevronRight } from "lucide-react";
import { useLocale, useTranslations } from "next-intl";
import { useState } from "react";
import {
  api,
  friendlyError,
  isVerifiedScanPendingError,
  type RunBreakdown,
  type RunRow,
} from "@/lib/api";
import { OnboardingTip } from "@/components/onboarding-tip";
import {
  ActionRow,
  formatDuration,
  LatestRunsBySitePanel,
  SiteStalenessPanel,
  SystemTruthPanel,
} from "@/components/overview-panels";
import { PharmacyHome } from "@/components/pharmacy-home";
import { PositionHome } from "@/components/position-home";
import { QuickActions } from "@/components/quick-actions";
import { formatNumber, formatRelative } from "@/lib/utils";
import { categoryDisplayLabel } from "@/lib/category-label";
import { runProductCount, siteProductCount } from "@/lib/run-counts";
import { ProductCountText } from "@/components/product-count";
import {
  IsolatedIdentitiesNote,
  RunStatusBadge as StatusBadge,
} from "@/components/run-status";
import { MetricStrip } from "@/components/metric-strip";
import { PROFILE } from "@/lib/site-profile";
import { useViewerSite } from "@/lib/viewer-site";

export default function OverviewPage() {
  // Кабинет Avromed и аптечный экземпляр начинают с ответа о ценах; прогоны и
  // состояние системы у аптечного — свёрнутым блоком внизу. Электроника — как была.
  if (PROFILE.home === "position") return <PositionHome />;
  if (PROFILE.home === "scoreboard") return <PharmacyHome />;
  return <SystemOverview />;
}

function SystemOverview() {
  const t = useTranslations("overview");
  const tCommon = useTranslations("common");
  const locale = useLocale();
  const viewerSite = useViewerSite();
  const matchQ = useQuery({ queryKey: ["match-quality"], queryFn: api.matchQuality });
  const normalizeQ = useQuery({ queryKey: ["normalize-stats"], queryFn: api.normalizeStats });
  const recommendationsQ = useQuery({
    queryKey: ["roi-recommendations", viewerSite, locale],
    queryFn: () => api.roiRecommendations(viewerSite, locale),
  });
  const runsQ = useQuery({ queryKey: ["runs"], queryFn: () => api.runs(5) });
  const latestBySiteQ = useQuery({
    queryKey: ["runs-latest-by-site"],
    queryFn: api.runsLatestBySite,
  });
  // Phase 5.6: live staleness panel. Refresh every 60s automatically.
  const healthQ = useQuery({
    queryKey: ["system-status"],
    queryFn: api.systemStatus,
    refetchInterval: 60_000,
    staleTime: 30_000,
  });
  const [expandedRun, setExpandedRun] = useState<number | null>(null);

  return (
    <div className="space-y-6">
      <OnboardingTip
        id="overview-welcome-v1"
        title={t("onboarding_title")}
        description={t("onboarding_desc")}
      />
      <div className="flex items-start justify-between gap-3">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight">
            {t("title")}
          </h1>
          <p className="text-sm text-muted-foreground">{t("subtitle")}</p>
        </div>
        <QuickActions />
      </div>

      {/* Phase 5.6 — Per-site staleness panel */}
      {healthQ.data && <SystemTruthPanel status={healthQ.data} />}
      {healthQ.data && <SiteStalenessPanel sites={healthQ.data.sites} />}
      {healthQ.data?.product_policy?.policy_ready === false && (
        <div className="rounded-md border border-amber-500/30 bg-amber-500/10 p-3 text-sm text-amber-800 dark:text-amber-300">
          {tCommon("financial_data_paused")}
        </div>
      )}
      {healthQ.data?.status === "degraded" &&
        healthQ.data?.product_policy?.policy_ready !== false && (
          <div className="rounded-md border border-destructive/30 bg-destructive/10 p-3 text-sm text-destructive">
            {tCommon("system_degraded")}
          </div>
        )}

      <section aria-label={t("subtitle")}>
        <MetricStrip
          items={[
            {
              label: t("kpi_matches"),
              value: matchQ.data?.total_matches ?? "—",
              loading: matchQ.isLoading,
            },
            {
              label: t("kpi_coverage"),
              value: matchQ.data ? `${matchQ.data.coverage_pct.toFixed(1)}%` : "—",
              loading: matchQ.isLoading,
            },
            {
              label: t("kpi_products"),
              value: matchQ.data?.products_total ?? "—",
              loading: matchQ.isLoading,
            },
            {
              label: t("kpi_price_review"),
              value: normalizeQ.data
                ? `${(
                    (normalizeQ.data.products_needing_review /
                      Math.max(1, normalizeQ.data.products_total)) *
                    100
                  ).toFixed(1)}%`
                : "—",
              loading: normalizeQ.isLoading,
              hint: normalizeQ.data
                ? t("kpi_price_review_hint", {
                    count: formatNumber(normalizeQ.data.products_needing_review, locale),
                    total: formatNumber(normalizeQ.data.products_total, locale),
                  })
                : t("kpi_price_review_empty"),
            },
          ]}
        />
      </section>

      {/* Today's actions */}
      <div>
        <h2 className="text-lg font-semibold mb-3">{t("today_actions")}</h2>
        {recommendationsQ.data?.provenance.run_id != null && (
          <p className="mb-3 text-xs text-muted-foreground">
            {t("recommendations_provenance", {
              run: recommendationsQ.data.provenance.run_id,
              completed: formatRelative(recommendationsQ.data.provenance.run_finished_at, locale),
            })}
          </p>
        )}
        {recommendationsQ.isLoading && <div className="text-muted-foreground">{tCommon("loading")}</div>}
        {recommendationsQ.isError && (
          <div className="rounded-md border border-warning/40 bg-warning/5 p-3 text-sm text-warning">
            {isVerifiedScanPendingError(recommendationsQ.error)
              ? t("recommendations_waiting_verified")
              : friendlyError(recommendationsQ.error, locale)}
          </div>
        )}
        {recommendationsQ.data && recommendationsQ.data.items.length === 0 && (
          <div className="text-muted-foreground">{t("no_actions")}</div>
        )}
        <div className="space-y-2">
          {recommendationsQ.data?.items.slice(0, 10).map((a, i) => (
            <ActionRow key={i} action={a} />
          ))}
        </div>
      </div>

      <LatestRunsBySitePanel
        items={latestBySiteQ.data ?? []}
        loading={latestBySiteQ.isLoading}
      />

      {/* Recent runs */}
      <div>
        <h2 className="text-lg font-semibold mb-3">{t("recent_runs")}</h2>
        <p className="text-xs text-muted-foreground mb-2">{t("runs_desc")}</p>
        <div className="rounded-lg border border-border overflow-hidden">
          <table className="w-full text-sm">
            <thead className="bg-muted/50 text-muted-foreground">
              <tr>
                <th className="px-3 py-2 w-6"></th>
                <th className="px-3 py-2 text-left">{t("th_id")}</th>
                <th className="px-3 py-2 text-left">{t("th_started")}</th>
                <th className="px-3 py-2 text-left hidden sm:table-cell">
                  {t("th_duration")}
                </th>
                <th className="px-3 py-2 text-left">{t("th_status")}</th>
                <th className="px-3 py-2 text-right">{t("th_products")}</th>
                <th className="px-3 py-2 text-left hidden md:table-cell">
                  {t("th_sites")}
                </th>
              </tr>
            </thead>
            <tbody>
              {runsQ.data?.map((r) => (
                <RunRowExpandable
                  key={r.id}
                  run={r}
                  isExpanded={expandedRun === r.id}
                  onToggle={() =>
                    setExpandedRun(expandedRun === r.id ? null : r.id)
                  }
                />
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}

function RunRowExpandable({
  run,
  isExpanded,
  onToggle,
}: {
  run: RunRow;
  isExpanded: boolean;
  onToggle: () => void;
}) {
  const t = useTranslations("overview");
  const breakdownQ = useQuery({
    queryKey: ["run-breakdown", run.id],
    queryFn: () => api.runBreakdown(run.id),
    enabled: isExpanded,
  });

  return (
    <>
      <tr
        className="border-t border-border cursor-pointer hover:bg-muted/30"
        onClick={onToggle}
      >
        <td className="px-3 py-2">
          {isExpanded ? (
            <ChevronDown className="h-4 w-4 text-muted-foreground" />
          ) : (
            <ChevronRight className="h-4 w-4 text-muted-foreground" />
          )}
        </td>
        <td className="px-3 py-2 font-mono text-xs">{run.id}</td>
        <td className="px-3 py-2 text-muted-foreground">
          {run.started_at?.slice(0, 16).replace("T", " ")}
        </td>
        <td className="px-3 py-2 text-muted-foreground hidden sm:table-cell tabular-nums">
          {formatDuration(run.started_at, run.finished_at, t)}
        </td>
        <td className="px-3 py-2">
          <div className="flex flex-col items-start gap-1">
            <StatusBadge status={run.status} />
            <IsolatedIdentitiesNote isolated={run.isolated_identities} />
          </div>
        </td>
        <td className="px-3 py-2 text-right">
          <ProductCountText count={runProductCount(run)} />
        </td>
        <td className="px-3 py-2 text-muted-foreground hidden md:table-cell">
          {run.sites_completed}
        </td>
      </tr>
      {isExpanded && (
        <tr className="border-t border-border bg-muted/10">
          <td colSpan={7} className="px-3 py-3">
            {breakdownQ.isLoading && (
              <div className="text-xs text-muted-foreground">
                {t("loading_breakdown")}
              </div>
            )}
            {breakdownQ.data && <RunBreakdownPanel data={breakdownQ.data} />}
          </td>
        </tr>
      )}
    </>
  );
}

function RunBreakdownPanel({
  data,
}: { data: RunBreakdown }) {
  const t = useTranslations("overview");
  const locale = useLocale();
  // Load categories один раз — нужно для локализованного маппинга slug → label.
  // Slug на каждом сайте свой (pharm: 'vitamin-ve-mineral-kompleks',
  // apt: '78', aloe: 'uşaq-qidası'), поэтому строим lookup-table per site.
  const catsQ = useQuery({ queryKey: ["categories"], queryFn: api.categories });
  const labelLookup = (site: string, slugOrId: string): string | null => {
    const cats = catsQ.data ?? [];
    const match = cats.find((c) => {
      if (site === "pharmonline") return c.pharmonline_slug === slugOrId;
      if (site === "aptekonline") return c.aptekonline_slug === slugOrId;
      if (site === "aloe") return c.aloe_slug === slugOrId;
      return false;
    });
    return match ? categoryDisplayLabel(match, locale, slugOrId) : null;
  };

  const sites = Object.keys(data.products_per_site_category).sort();
  if (sites.length === 0) {
    return (
      <div className="text-xs text-muted-foreground">
        {t("breakdown_legacy")}
      </div>
    );
  }

  return (
    <div className="space-y-3">
      {data.run_quality && (
        <div className="rounded-md border border-warning/40 bg-warning/5 p-3 text-xs">
          <div className="font-medium text-sm">{t("quality_title")}</div>
          <div className="mt-1 text-muted-foreground">
            {t("quality_mode", { mode: data.run_quality.mode })} ·{" "}
            {data.run_quality.financially_eligible
              ? t("quality_financial_yes")
              : t("quality_financial_no")}
          </div>
          <div className="mt-2 grid gap-2 md:grid-cols-2 lg:grid-cols-3">
            {Object.entries(data.run_quality.sites).map(([site, quality]) => (
              <div key={site} className="rounded border border-border bg-card px-2.5 py-2">
                <div className="flex items-center justify-between gap-2">
                  <span className="font-medium">{site}</span>
                  <StatusBadge status={quality.status} />
                </div>
                <div className="mt-1 text-muted-foreground">
                  {t("quality_items", {
                    completed: quality.items_completed,
                    expected: quality.items_expected,
                    failed: quality.items_failed,
                  })}
                </div>
                {quality.reasons.length > 0 && (
                  <div className="mt-1 font-mono text-[10px] text-warning">
                    {quality.reasons.join(", ")}
                  </div>
                )}
              </div>
            ))}
          </div>
        </div>
      )}
      <div className="flex flex-wrap gap-2">
        {sites.map((site) => (
          <div
            key={site}
            className="rounded-md border border-border bg-card px-3 py-1.5 text-xs"
          >
            <span className="font-medium">{site}:</span>{" "}
            <span className="font-semibold">
              <ProductCountText count={siteProductCount(data, site)} inline />
            </span>
          </div>
        ))}
      </div>

      <div className="grid gap-4 md:grid-cols-2 lg:grid-cols-3">
        {sites.map((site) => {
          const cats = data.products_per_site_category[site] || {};
          const sorted = Object.entries(cats).sort(([, a], [, b]) => b - a);
          return (
            <div
              key={site}
              className="rounded-md border border-border bg-card p-3"
            >
              <div className="font-medium text-sm mb-2">{site}</div>
              <div className="space-y-1.5">
                {sorted.map(([cat, count]) => {
                  const label = labelLookup(site, cat);
                  return (
                    <div
                      key={cat}
                      className="flex items-start justify-between gap-2 text-xs"
                    >
                      <div className="min-w-0 flex-1">
                        {label ? (
                          <>
                            <div className="truncate font-medium" title={label}>
                              {label}
                            </div>
                            <div className="truncate text-muted-foreground/70 font-mono text-[10px]">
                              {cat}
                            </div>
                          </>
                        ) : (
                          <div
                            className="truncate text-muted-foreground"
                            title={cat}
                          >
                            {cat}
                          </div>
                        )}
                      </div>
                      <span className="font-mono tabular-nums shrink-0">
                        {count}
                      </span>
                    </div>
                  );
                })}
                {sorted.length === 0 && (
                  <div className="text-xs text-muted-foreground">
                    {t("no_data")}
                  </div>
                )}
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );
}
