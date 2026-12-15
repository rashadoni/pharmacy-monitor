"use client";

// Части главной, общие для аптечной главной (components/pharmacy-home.tsx) и
// главной электроники (app/[locale]/(dashboard)/overview/page.tsx): состояние
// системы, свежесть сайтов, последний прогон по сайтам, строка совета.
import { AlertCircle, AlertTriangle, CheckCircle2 } from "lucide-react";
import { useLocale, useTranslations } from "next-intl";
import type { HealthSite, LatestRunBySite, RoiAction, SystemStatus } from "@/lib/api";
import { showsUnitGap } from "@/lib/scoreboard";
import { formatAmount } from "@/lib/utils";
import { siteProductCount } from "@/lib/run-counts";
import { ProductCountText } from "@/components/product-count";
import { LatestSiteRunStatus } from "@/components/run-status";

export function LatestRunsBySitePanel({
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

export function SystemTruthPanel({ status }: { status: SystemStatus }) {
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

export function ActionRow({ action }: { action: RoiAction }) {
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
  const hasGap = showsUnitGap(action);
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

export function formatDuration(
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
export function SiteStalenessPanel({ sites }: { sites: HealthSite[] }) {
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
