"use client";

// Главная аптечного экземпляра: блок цен (price-scoreboard.tsx), советы на
// сегодня и свёрнутый блок «Сбор цен и состояние системы».
import { useQuery } from "@tanstack/react-query";
import { AlertTriangle, ArrowRight, CheckCircle2, ChevronDown, ChevronRight } from "lucide-react";
import { useLocale, useTranslations } from "next-intl";
import { useState } from "react";
import { api, friendlyError, isVerifiedScanPendingError, type SystemStatus } from "@/lib/api";
import { Link } from "@/i18n/navigation";
import {
  ActionRow,
  LatestRunsBySitePanel,
  SiteStalenessPanel,
  SystemTruthPanel,
} from "@/components/overview-panels";
import { PriceScoreboard } from "@/components/price-scoreboard";
import { QuickActions } from "@/components/quick-actions";
import { homeActions } from "@/lib/scoreboard";
import { formatRelative } from "@/lib/utils";
import { useViewerSite } from "@/lib/viewer-site";

const HOME_ACTIONS = 5;

export function PharmacyHome() {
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
      {status ? (
        <CollectionDetails status={status} />
      ) : (
        <CollectionUnavailable
          failed={healthQ.isError && !healthQ.isFetching}
          onRetry={() => void healthQ.refetch()}
        />
      )}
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
  const items = homeActions(recommendationsQ.data?.items ?? []);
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
          // Один товар может получить два совета одного типа: номер держит ключ уникальным.
          <ActionRow key={`${a.type}|${a.product_name ?? a.title}|${i}`} action={a} />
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

/** Состояние системы ещё не пришло или не загрузилось: блок остаётся на месте. */
function CollectionUnavailable({ failed, onRetry }: { failed: boolean; onRetry: () => void }) {
  const t = useTranslations("overview");
  const tCommon = useTranslations("common");
  return (
    <section className="flex flex-wrap items-center gap-3 rounded-xl border border-border bg-card px-5 py-4">
      <div className="min-w-0 flex-1">
        <h2 className="font-semibold">{t("collect_title")}</h2>
        <p
          role={failed ? undefined : "status"}
          className={`text-sm ${failed ? "text-warning" : "text-muted-foreground"}`}
        >
          {failed ? t("collect_error") : tCommon("loading")}
        </p>
      </div>
      {failed && (
        <button
          type="button"
          onClick={onRetry}
          className="inline-flex min-h-11 items-center rounded-md border border-border px-3 text-sm font-medium hover:bg-secondary md:min-h-9"
        >
          {tCommon("retry")}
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
