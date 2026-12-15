"use client";

import { useQuery } from "@tanstack/react-query";
import {
  ArrowRight,
  ChevronDown,
  ChevronRight,
  CheckCircle2,
  AlertCircle,
  AlertTriangle,
} from "lucide-react";
import { useLocale, useTranslations } from "next-intl";
import { useState } from "react";
import {
  api,
  friendlyError,
  isVerifiedScanPendingError,
  type RunBreakdown,
  type RunRow,
  type RoiAction,
  type HealthSite,
  type LatestRunBySite,
  type SystemStatus,
} from "@/lib/api";
import { OnboardingTip } from "@/components/onboarding-tip";
import { PositionHome } from "@/components/position-home";
import { PriceScoreboard } from "@/components/price-scoreboard";
import { QuickActions } from "@/components/quick-actions";
import { formatAmount, formatNumber, formatRelative } from "@/lib/utils";
import { categoryDisplayLabel } from "@/lib/category-label";
import { runProductCount, siteProductCount } from "@/lib/run-counts";
import { ProductCountText } from "@/components/product-count";
import {
  IsolatedIdentitiesNote,
  LatestSiteRunStatus,
  RunStatusBadge as StatusBadge,
} from "@/components/run-status";
import { MetricStrip } from "@/components/metric-strip";
import { PROFILE } from "@/lib/site-profile";
import { Link } from "@/i18n/navigation";
import { useViewerSite } from "@/lib/viewer-site";

export default function OverviewPage() {
  // Кабинет Avromed и аптечный экземпляр начинают с ответа о ценах; прогоны и
  // состояние системы у аптечного — свёрнутым блоком внизу. Электроника — как была.
  if (PROFILE.theme === "avromed") return <PositionHome />;
  if (PROFILE.theme === "graphite") return <PharmacyHome />;
  return <SystemOverview />;
}

const HOME_ACTIONS = 5;

function PharmacyHome() {
  const t = useTranslations("overview");
  const tCommon = useTranslations("common");
  const healthQ = useQuery({
    queryKey: ["system-status"],
    queryFn: api.systemStatus,
    refetchInterval: 60_000,
    staleTime: 30_000,
  });
  const status = healthQ.data;
  return (
    <div className="space-y-8">
      <header className="flex items-start justify-between gap-3">
        <div className="space-y-1">
          <h1 className="text-2xl font-bold md:text-[1.75rem] md:leading-9">{t("score_title")}</h1>
          <p className="max-w-[70ch] text-sm text-muted-foreground">{t("score_subtitle")}</p>
        </div>
        <div className="shrink-0">
          <QuickActions />
        </div>
      </header>
      {/* «Финансовые данные на паузе» скажет сам блок цен: второй раз не повторяем. */}
      {status?.status === "degraded" && status?.product_policy?.policy_ready !== false && (
        <div className="rounded-lg border border-destructive/30 bg-destructive/10 p-3 text-sm text-destructive">
          {tCommon("system_degraded")}
        </div>
      )}
      <PriceScoreboard status={status} />
      <TodayActions limit={HOME_ACTIONS} />
      {status && <CollectionDetails status={status} />}
    </div>
  );
}

function TodayActions({ limit }: { limit: number }) {
  const t = useTranslations("overview");
  const tCommon = useTranslations("common");
  const locale = useLocale();
  const viewerSite = useViewerSite();
  const [all, setAll] = useState(false);
  const recommendationsQ = useQuery({
    queryKey: ["roi-recommendations", viewerSite, locale],
    queryFn: () => api.roiRecommendations(viewerSite, locale),
  });
  // «Конкурент дешевле» уже стоит выше, в таблице «где нас обходят»: здесь — остальное.
  const items = (recommendationsQ.data?.items ?? []).filter((a) => a.type !== "undercut");
  const shown = all ? items : items.slice(0, limit);
  return (
    <section aria-labelledby="today-actions" className="space-y-3">
      <div>
        <h2 id="today-actions" className="text-lg font-bold">
          {t("home_actions_title")}
        </h2>
        {recommendationsQ.data?.provenance.run_id != null && (
          <p className="text-xs text-muted-foreground">
            {t("recommendations_provenance", {
              run: recommendationsQ.data.provenance.run_id,
              completed: formatRelative(recommendationsQ.data.provenance.run_finished_at, locale),
            })}
          </p>
        )}
      </div>
      {recommendationsQ.isLoading && <div className="text-sm text-muted-foreground">{tCommon("loading")}</div>}
      {recommendationsQ.isError && (
        <div className="rounded-lg border border-warning/40 bg-warning/5 p-3 text-sm text-warning">
          {isVerifiedScanPendingError(recommendationsQ.error)
            ? t("recommendations_waiting_verified")
            : friendlyError(recommendationsQ.error, locale)}
        </div>
      )}
      {recommendationsQ.data && items.length === 0 && (
        <div className="text-sm text-muted-foreground">{t("home_actions_none")}</div>
      )}
      <div className="space-y-2">
        {shown.map((a, i) => (
          <ActionRow key={i} action={a} />
        ))}
      </div>
      {items.length > limit && (
        <button
          type="button"
          onClick={() => setAll(!all)}
          aria-expanded={all}
          className="inline-flex min-h-11 items-center gap-1 text-sm font-semibold text-primary underline-offset-4 hover:underline md:min-h-0"
        >
          {all ? t("actions_less") : t("actions_more", { count: items.length })}
        </button>
      )}
    </section>
  );
}

/** Прогоны и состояние системы — одной строкой, подробности по нажатию. */
function CollectionDetails({ status }: { status: SystemStatus }) {
  const t = useTranslations("overview");
  const late = status.sites.some(
    (site) => site.hours_since == null || site.hours_since > site.max_age_hours,
  );
  const ok =
    status.status === "up" &&
    status.full_catalog_verified &&
    status.db_ping_ms != null &&
    status.redis_ping_ms != null &&
    !late;
  // Когда что-то не так, блок открыт сразу; дальше открывает и закрывает человек.
  const [open, setOpen] = useState<boolean | null>(null);
  const expanded = open ?? !ok;
  const latestBySiteQ = useQuery({
    queryKey: ["runs-latest-by-site"],
    queryFn: api.runsLatestBySite,
    enabled: expanded,
  });
  const Icon = ok ? CheckCircle2 : AlertTriangle;
  return (
    <section className="rounded-xl border border-border bg-card" aria-labelledby="collection-title">
      <h2>
      <button
        type="button"
        onClick={() => setOpen(!expanded)}
        aria-expanded={expanded}
        aria-controls="collection-body"
        className="flex w-full items-center gap-3 px-5 py-4 text-left"
      >
        <Icon className={`h-5 w-5 shrink-0 ${ok ? "text-success" : "text-warning"}`} aria-hidden="true" />
        <span className="min-w-0 flex-1">
          <span id="collection-title" className="block font-semibold">
            {t("collect_title")}
          </span>
          <span className={`block text-sm ${ok ? "text-muted-foreground" : "text-warning"}`}>
            {ok ? t("collect_ok") : t("collect_attention")}
          </span>
        </span>
        <span className="hidden text-sm font-semibold text-primary sm:inline">
          {expanded ? t("collect_hide") : t("collect_show")}
        </span>
        {expanded ? (
          <ChevronDown className="h-4 w-4 text-muted-foreground" aria-hidden="true" />
        ) : (
          <ChevronRight className="h-4 w-4 text-muted-foreground" aria-hidden="true" />
        )}
      </button>
      </h2>
      {expanded && (
        <div id="collection-body" className="space-y-6 border-t border-border p-5">
          <SystemTruthPanel status={status} />
          <SiteStalenessPanel sites={status.sites} />
          <LatestRunsBySitePanel
            items={latestBySiteQ.data ?? []}
            loading={latestBySiteQ.isLoading}
          />
          <Link
            href="/runs"
            prefetch={false}
            className="inline-flex min-h-11 items-center gap-1.5 text-sm font-semibold text-primary underline-offset-4 hover:underline md:min-h-0"
          >
            {t("all_runs")}
            <ArrowRight className="h-4 w-4" aria-hidden="true" />
          </Link>
        </div>
      )}
    </section>
  );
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

function LatestRunsBySitePanel({
  items,
  loading,
}: {
  items: LatestRunBySite[];
  loading: boolean;
}) {
  const t = useTranslations("overview");
  const tCommon = useTranslations("common");

  return (
    <div>
      <h2 className="text-lg font-semibold mb-1">{t("latest_by_site")}</h2>
      <p className="text-xs text-muted-foreground mb-2">
        {t("latest_by_site_desc")}
      </p>
      {loading ? (
        <div className="text-sm text-muted-foreground">
          {tCommon("loading")}
        </div>
      ) : (
        <div className="rounded-lg border border-border overflow-hidden">
          <table className="w-full text-sm">
            <thead className="bg-muted/50 text-muted-foreground">
              <tr>
                <th className="px-3 py-2 text-left">{t("th_sites")}</th>
                <th className="px-3 py-2 text-left">{t("th_id")}</th>
                <th className="px-3 py-2 text-left">{t("th_started")}</th>
                <th className="px-3 py-2 text-left hidden sm:table-cell">
                  {t("th_duration")}
                </th>
                <th className="px-3 py-2 text-left">{t("th_status")}</th>
                <th className="px-3 py-2 text-right">{t("th_products")}</th>
              </tr>
            </thead>
            <tbody>
              {items.map((item) => {
                const run = item.run;
                const siteProducts = siteProductCount(run, item.site);
                return (
                  <tr key={item.site} className="border-t border-border">
                    <td className="px-3 py-2 font-medium">{item.site}</td>
                    <td className="px-3 py-2 font-mono text-xs">
                      {run?.id ?? "—"}
                    </td>
                    <td className="px-3 py-2 text-muted-foreground">
                      {run?.started_at
                        ? run.started_at.slice(0, 16).replace("T", " ")
                        : "—"}
                    </td>
                    <td className="px-3 py-2 text-muted-foreground hidden sm:table-cell tabular-nums">
                      {run
                        ? formatDuration(run.started_at, run.finished_at, t)
                        : "—"}
                    </td>
                    <td className="px-3 py-2">
                      <LatestSiteRunStatus item={item} />
                    </td>
                    <td className="px-3 py-2 text-right">
                      <ProductCountText count={siteProducts} />
                    </td>
                  </tr>
                );
              })}
              {items.length === 0 && (
                <tr className="border-t border-border">
                  <td
                    colSpan={6}
                    className="px-3 py-4 text-center text-muted-foreground"
                  >
                    {t("no_data")}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

function SystemTruthPanel({ status }: { status: SystemStatus }) {
  const t = useTranslations("overview");
  const degraded = status.status !== "up";
  const queueSize = status.queue.pending + status.queue.running;
  const cells = [
    {
      label: t("system_api"),
      value: degraded ? t("system_degraded") : t("system_up"),
      ok: !degraded,
    },
    {
      label: t("system_storage"),
      value:
        status.db_ping_ms == null || status.redis_ping_ms == null
          ? t("system_unavailable")
          : t("system_latency", {
              db: status.db_ping_ms.toFixed(1),
              redis: status.redis_ping_ms.toFixed(1),
            }),
      ok: status.db_ping_ms != null && status.redis_ping_ms != null,
    },
    {
      label: t("system_catalog"),
      value: status.full_catalog_verified
        ? t("system_catalog_verified")
        : status.full_catalog_source_complete && (status.isolated_identity_count ?? 0) > 0
          ? t("system_catalog_isolated", {
              trusted: status.trusted_identity_count ?? 0,
              isolated: status.isolated_identity_count ?? 0,
            })
          : t("system_catalog_unverified"),
      ok: status.full_catalog_verified,
    },
    {
      label: t("system_queue"),
      value: queueSize === 0 ? t("system_queue_empty") : t("system_queue_count", { count: queueSize }),
      ok: status.queue.running <= 1,
    },
  ];
  return (
    <section className="rounded-lg border border-border bg-card p-4" aria-label={t("system_status_title")}>
      <div className="mb-3 flex items-center justify-between gap-3">
        <div>
          <h2 className="text-sm font-semibold">{t("system_status_title")}</h2>
          <p className="text-xs text-muted-foreground">{t("system_status_desc")}</p>
        </div>
        <span className={`rounded-full px-2.5 py-1 text-xs font-medium ${degraded ? "bg-warning/10 text-warning" : "bg-success/10 text-success"}`}>
          {degraded ? t("system_degraded") : t("system_up")}
        </span>
      </div>
      <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 xl:grid-cols-4">
        {cells.map((cell) => (
          <div key={cell.label} className="rounded-md border border-border bg-background p-3">
            <div className="text-xs text-muted-foreground">{cell.label}</div>
            <div className={`mt-1 text-sm font-medium ${cell.ok ? "text-foreground" : "text-warning"}`}>{cell.value}</div>
          </div>
        ))}
      </div>
    </section>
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

function ActionRow({ action }: { action: RoiAction }) {
  const t = useTranslations("overview");
  const locale = useLocale();
  const tone =
    action.severity === "critical"
      ? "border-destructive/40 bg-destructive/5"
      : action.severity === "warning"
        ? "border-warning/40 bg-warning/5"
        : action.severity === "opportunity"
          ? "border-success/40 bg-success/5"
          : "border-border bg-card";
  // Показываем РЕАЛЬНЫЕ цифры: разница на единицу + % спред.
  // Раньше тут было «{impact}/мес», но impact = unit_gap × 30 (placeholder
  // volume без основания) — вводило в заблуждение. Объёмов продаж у нас нет.
  const hasGap = action.unit_gap_azn != null && action.unit_gap_azn !== 0 && action.spread_pct != null;
  const gapPositive = (action.unit_gap_azn ?? 0) > 0;
  return (
    <div className={`rounded-lg border ${tone} p-3`}>
      <div className="flex items-start justify-between gap-2">
        <div className="flex-1 min-w-0">
          <div className="font-medium text-sm">{action.title}</div>
          <div className="text-xs text-muted-foreground mt-0.5">
            {action.detail}
          </div>
        </div>
        {hasGap && (
          <div className="shrink-0 text-right">
            <div
              className={`text-sm font-semibold tabular-nums ${
                gapPositive ? "text-success" : "text-destructive"
              }`}
              title={t("unit_gap_hint")}
            >
              {gapPositive ? "+" : ""}
              {formatAmount(action.unit_gap_azn ?? 0, locale)}{" "}
              {t("unit_gap_label")}
            </div>
            <div className="text-[11px] text-muted-foreground tabular-nums">
              {(action.spread_pct ?? 0).toFixed(1)} {t("spread_label")}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

function formatDuration(
  startedAt: string | null,
  finishedAt: string | null,
  t: (key: string, values?: Record<string, string | number>) => string,
): string {
  if (!startedAt) return "—";
  const start = new Date(startedAt).getTime();
  const end = finishedAt ? new Date(finishedAt).getTime() : Date.now();
  const seconds = Math.max(0, Math.floor((end - start) / 1000));
  if (seconds < 60) return t("duration_sec", { n: seconds });
  const mins = Math.floor(seconds / 60);
  if (mins < 60) {
    const s = seconds % 60;
    return s > 0
      ? t("duration_min_sec", { n: mins, s })
      : t("duration_min", { n: mins });
  }
  const hours = Math.floor(mins / 60);
  const m = mins % 60;
  return t("duration_hour", { h: hours, m });
}

/** Phase 5.6 — Per-site freshness panel using /health staleness data. */
function SiteStalenessPanel({ sites }: { sites: HealthSite[] }) {
  const t = useTranslations("staleness");
  if (!sites.length) return null;

  return (
    <div className="rounded-lg border border-border bg-card p-4">
      <div className="flex items-center justify-between mb-3">
        <h2 className="text-sm font-semibold text-muted-foreground">
          {t("title")}
        </h2>
        <span className="text-xs text-muted-foreground">
          {t("auto_refresh")}
        </span>
      </div>
      <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
        {sites.map((s) => (
          <SiteStalenessCell key={s.site} site={s} />
        ))}
      </div>
    </div>
  );
}

function SiteStalenessCell({ site }: { site: HealthSite }) {
  const t = useTranslations("staleness");
  const hours = site.hours_since;
  const maxAgeHours = site.max_age_hours;
  // Каждый сайт красится по СВОЕМУ расписанию — ритм приходит с сервера
  // (`cadence_hours`, src/cadence.py; с 2026-10-13 все три сайта суточные, до
  // того были недельные). Пока срок сайта не наступил, он просто идёт по
  // графику, и любой «тревожный» цвет клиент читает как поломку. Старое правило
  // (жёлтый с 8ч / с 75% порога) красило недельный сайт в предупреждение за
  // два дня до планового сбора.
  const cadenceHours = site.cadence_hours ?? Math.min(24, maxAgeHours);
  // Threshold rules:
  //   green:  следующий сбор ещё не наступил — всё по расписанию
  //   yellow: срок наступил, сбора пока нет (в пределах запаса на retry)
  //   red:    пропущен целый цикл сбора, либо данных нет вовсе
  let tone: "green" | "yellow" | "red" = "green";
  let Icon = CheckCircle2;
  if (hours === null) {
    tone = "red";
    Icon = AlertCircle;
  } else if (hours > maxAgeHours) {
    tone = "red";
    Icon = AlertCircle;
  } else if (hours >= cadenceHours) {
    tone = "yellow";
    Icon = AlertTriangle;
  }
  const toneClasses = {
    green:
      "bg-green-500/10 text-green-700 dark:text-green-400 border-green-500/20",
    yellow:
      "bg-yellow-500/10 text-yellow-700 dark:text-yellow-400 border-yellow-500/20",
    red: "bg-red-500/10 text-red-700 dark:text-red-400 border-red-500/20",
  };

  const ageText =
    hours === null
      ? t("no_data")
      : hours < 1
        ? t("minutes_ago", { n: Math.round(hours * 60) })
        : hours < 24
          ? t("hours_ago", { n: Math.round(hours) })
          : t("days_ago", { n: Math.round(hours / 24) });

  return (
    <div
      className={`flex items-center gap-3 rounded-md border p-3 ${toneClasses[tone]}`}
    >
      <Icon className="h-5 w-5 shrink-0" />
      <div className="min-w-0 flex-1">
        <div className="font-medium text-sm truncate">{site.site}.az</div>
        <div className="text-xs opacity-80">{ageText}</div>
      </div>
    </div>
  );
}
