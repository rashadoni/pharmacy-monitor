"use client";

import {
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "next/navigation";
import {
  X,
  ChevronUp,
  ChevronDown,
  ChevronsUpDown,
  FileSpreadsheet,
  TrendingUp,
  TrendingDown,
} from "lucide-react";
import { useLocale, useTranslations } from "next-intl";
import { useRouter } from "@/i18n/navigation";
import {
  api,
  ApiError,
  isFullCatalogTrustError,
  type ComparisonRow,
  type ComparisonSearchResult,
} from "@/lib/api";
import { useDebounce } from "@/lib/use-debounce";
import { formatPrice, formatPct } from "@/lib/utils";
import { OnboardingTip } from "@/components/onboarding-tip";
import { Sparkline } from "@/components/sparkline";
import { TableSkeleton } from "@/components/skeleton";
import { OthersSection } from "./others-section";
import { MIN_SEARCH_CHARS, SearchBox } from "./search-box";
import { IS_PHARMACY, PROFILE, siteTitle } from "@/lib/site-profile";
import { useViewerSite, useViewerSites } from "@/lib/viewer-site";
import { SITES, type SiteName } from "./sites";

type SortKey = "name" | "brand" | "spread" | SiteName;

function initialMinSites(value: string | null): number {
  const parsed = Number(value);
  return [1, 2, 3].includes(parsed) ? parsed : 2;
}

function initialSort(value: string | null): { key: SortKey; dir: "asc" | "desc" } {
  const [key, dir] = (value ?? "spread:desc").split(":");
  return {
    key: (["name", "brand", "spread", ...SITES] as string[]).includes(key)
      ? (key as SortKey)
      : "spread",
    dir: dir === "asc" ? "asc" : "desc",
  };
}

// Сколько строк рисуем сразу и докладываем при прокрутке. Полный список —
// тысячи строк; отрисованные разом (и в таблице, и в мобильных карточках),
// они подвешивали страницу на каждом нажатии клавиши в поиске.
const PAGE_SIZE = 100;

export default function ComparisonPage() {
  const t = useTranslations("comparison");
  const tCommon = useTranslations("common");
  const locale = useLocale();
  const searchParams = useSearchParams();
  const router = useRouter();
  // Чьими глазами сравнение: «свой» сайт решает цвет разницы, порядок колонок
  // и фильтр категории (см. lib/viewer-site.ts).
  const viewerSite = useViewerSite();
  const viewerSites = useViewerSites();
  // Drill-down из /category-comparison: фильтр по категории товара-клиента.
  const category = searchParams.get("category");
  const urlSearch = searchParams.get("search") ?? "";
  const [search, setSearch] = useState(urlSearch);
  // Адрес обновляется с задержкой (ниже), поэтому из адреса в поле переносим
  // только то, что записали не мы сами: иначе наша же запоздавшая запись «kre»
  // стёрла бы уже набранное «kreon». Помним все свои записи, а не последнюю:
  // навигации могут завершиться не в том порядке, в каком были отправлены.
  const writtenSearches = useRef(new Set([urlSearch]));
  const lastWrittenSearch = useRef(urlSearch);
  useEffect(() => {
    if (urlSearch === lastWrittenSearch.current) {
      // Адрес догнал нашу последнюю запись — прежние больше не «в пути».
      // Иначе пустой поиск остался бы «своим» навсегда, и клик по пункту меню
      // «Сравнение» (адрес без поиска) не сбрасывал бы поле.
      writtenSearches.current = new Set([urlSearch]);
    } else if (!writtenSearches.current.has(urlSearch)) {
      writtenSearches.current = new Set([urlSearch]);
      lastWrittenSearch.current = urlSearch;
      setSearch(urlSearch);
    }
  }, [urlSearch]);
  const debouncedSearch = useDebounce(search, 250);
  const query = debouncedSearch.trim();
  const searching = query.length >= MIN_SEARCH_CHARS;
  const minSites = initialMinSites(searchParams.get("min_sites"));
  const diffOnly = searchParams.get("diff") === "1";
  // Наличие: «rival» — у конкурента закончился, у своего магазина есть;
  // «own» — закончился у своего, у конкурента есть.
  const stockParam = searchParams.get("stock");
  const stockFilter: "rival" | "own" | null =
    stockParam === "rival" || stockParam === "own" ? stockParam : null;
  const withAloe = IS_PHARMACY && searchParams.get("aloe") === "1";
  const [expandedId, setExpandedId] = useState<number | null>(null);
  const { key: sortKey, dir: sortDir } = initialSort(searchParams.get("sort"));
  const sort = useMemo(
    () => ({ key: sortKey, dir: sortDir }),
    [sortKey, sortDir],
  );
  const queryClient = useQueryClient();

  // Любая запись в адрес уносит с собой и текущий текст поиска. Иначе фильтр,
  // переключённый сразу после набора, записал бы адрес без поиска, а запоздавшая
  // запись поиска — без фильтра: обе собираются из адреса на момент вызова.
  function updateQuery(key: string | null, value: string | null = null) {
    const next = new URLSearchParams(searchParams.toString());
    search ? next.set("search", search) : next.delete("search");
    writtenSearches.current.add(search);
    lastWrittenSearch.current = search;
    if (key) value ? next.set(key, value) : next.delete(key);
    const target = next.toString();
    router.replace(target ? `/comparison?${target}` : "/comparison", { scroll: false });
  }

  // Поиск в адресе — чтобы ссылкой можно было поделиться, — но пишем его после
  // паузы в наборе: навигация на каждую букву перерисовывала всю страницу.
  useEffect(() => {
    if (debouncedSearch === lastWrittenSearch.current) return;
    updateQuery(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [debouncedSearch]);

  // Без запроса — весь список сопоставленных товаров. С запросом — поиск по
  // ВСЕМУ каталогу: строки сравнения плюс товары, у которых пары пока нет.
  const listQuery = useQuery({
    queryKey: ["comparison", "list", minSites, category, viewerSite],
    queryFn: () =>
      api.comparison({
        min_sites: minSites,
        category: category ?? undefined,
        client_site: viewerSite,
      }),
    enabled: !searching,
  });
  const searchQuery = useQuery({
    queryKey: ["comparison", "search", query, minSites, category, viewerSite],
    queryFn: () =>
      api.comparisonSearch({
        q: query,
        min_sites: minSites,
        category: category ?? undefined,
        client_site: viewerSite,
      }),
    enabled: searching,
    // Пока едет ответ на следующую букву, оставляем прежние результаты.
    placeholderData: keepPreviousData,
  });
  const data = searching ? searchQuery.data?.rows : listQuery.data;
  const others = searching ? (searchQuery.data?.others ?? []) : [];
  const othersTotal = searching ? (searchQuery.data?.others_total ?? 0) : 0;
  const { isLoading, isFetching, error } = searching ? searchQuery : listQuery;

  // Client-side filters + user sort. Дефолт: |spread_pct| desc — самое полезное
  // для PO (где конкурент бьёт по цене / где можем поднять). Клик по заголовку
  // колонки меняет ключ/направление сортировки.
  const filtered = useMemo(() => {
    if (!data) return data;
    const rows = data.filter((r) => {
      // «Цены разные» — буквально: min ≠ max среди сравнимых цен. То же
      // правило у первого листа Excel (comparison_export.has_price_difference);
      // прежний порог 0.5% давал на экране меньше строк, чем в файле.
      if (
        diffOnly &&
        (r.spread_pct == null ||
          r.min_price == null ||
          r.min_price === r.max_price)
      )
        return false;
      if (withAloe && !r.prices["aloe"]) return false;
      if (stockFilter) {
        const own = r.prices[viewerSite];
        const rivals = viewerSites.slice(1).map((s) => r.prices[s]).filter(Boolean);
        if (stockFilter === "rival") {
          // У меня есть, у кого-то из конкурентов закончился.
          if (!own || own.out_of_stock) return false;
          if (!rivals.some((p) => p.out_of_stock)) return false;
        } else {
          // У меня закончился, у кого-то из конкурентов есть.
          if (!own?.out_of_stock) return false;
          if (!rivals.some((p) => !p.out_of_stock)) return false;
        }
      }
      return true;
    });
    const dir = sortDir === "asc" ? 1 : -1;
    return [...rows].sort((a, b) => {
      if (sortKey === "name")
        return (a.name ?? "").localeCompare(b.name ?? "") * dir;
      if (sortKey === "brand")
        return (a.brand ?? "").localeCompare(b.brand ?? "") * dir;
      if (sortKey === "spread")
        return (
          (Math.abs(a.spread_pct ?? 0) - Math.abs(b.spread_pct ?? 0)) * dir
        );
      // per-site price: отсутствующая цена всегда внизу, независимо от dir
      // «Нет в наличии» — последняя известная цена, не действующая: внизу.
      const ap = a.prices[sortKey];
      const bp = b.prices[sortKey];
      const av = ap?.out_of_stock ? null : ap?.price;
      const bv = bp?.out_of_stock ? null : bp?.price;
      if (av == null && bv == null) return 0;
      if (av == null) return 1;
      if (bv == null) return -1;
      return (av - bv) * dir;
    });
  }, [data, diffOnly, withAloe, stockFilter, viewerSite, viewerSites, sortKey, sortDir]);

  // Рисуем первые PAGE_SIZE строк и добавляем по мере прокрутки. Сортировка и
  // фильтры при этом работают по всему набору — он целиком в памяти.
  const [visibleCount, setVisibleCount] = useState(PAGE_SIZE);
  useEffect(() => {
    setVisibleCount(PAGE_SIZE);
  }, [query, searching, minSites, category, diffOnly, withAloe, stockFilter, sortKey, sortDir]);
  const total = filtered?.length ?? 0;
  const shown = useMemo(
    () => filtered?.slice(0, visibleCount),
    [filtered, visibleCount],
  );
  const hasMore = total > visibleCount;
  const sentinelRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    const el = sentinelRef.current;
    if (!el || !hasMore || typeof IntersectionObserver === "undefined") return;
    // Наблюдатель пересоздаётся после каждой порции: если маркер конца списка
    // всё ещё на экране, новый observe() сообщит об этом сразу.
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          setVisibleCount((count) => count + PAGE_SIZE);
        }
      },
      { rootMargin: "800px 0px" },
    );
    observer.observe(el);
    return () => observer.disconnect();
  }, [hasMore, visibleCount]);

  function toggleSort(key: SortKey) {
    const next = sort.key === key
      ? { key, dir: sort.dir === "asc" ? "desc" : "asc" }
      : { key, dir: key === "name" || key === "brand" ? "asc" : "desc" };
    updateQuery("sort", next.key === "spread" && next.dir === "desc" ? null : `${next.key}:${next.dir}`);
  }

  // P1.2: auto-collapse колонок без данных в текущем срезе. Например когда
  // включён фильтр «Только различия» — почти все строки могут не иметь aloe.
  const visibleSites = useMemo(() => {
    if (!filtered) return viewerSites;
    return viewerSites.filter((s) => filtered.some((r) => r.prices[s] != null));
  }, [filtered, viewerSites]);

  // Excel собирает сервер по тем же фильтрам, что на экране. Раньше здесь был
  // CSV из браузера: в Excel он открывался одной колонкой и с битыми буквами.
  const [exporting, setExporting] = useState(false);
  const [exportFailed, setExportFailed] = useState(false);
  async function handleExportExcel() {
    setExporting(true);
    setExportFailed(false);
    try {
      const { blob, filename } = await api.comparisonExport({
        search: searching ? query : undefined,
        min_sites: minSites,
        category: category ?? undefined,
        with_aloe: withAloe,
        diff_only: diffOnly,
        locale,
        client_site: viewerSite,
        stock: stockFilter ?? undefined,
      });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      a.click();
      URL.revokeObjectURL(url);
    } catch {
      setExportFailed(true);
    } finally {
      setExporting(false);
    }
  }

  const rejectMutation = useMutation({
    mutationFn: (id: number) => api.rejectMatch(id),
    onMutate: async (id: number) => {
      // Optimistic: filter the row out immediately — и из полного списка, и из
      // результатов поиска. У них разные ключи и разная форма данных.
      await queryClient.cancelQueries({ queryKey: ["comparison"] });
      const prevLists = queryClient.getQueriesData<ComparisonRow[]>({
        queryKey: ["comparison", "list"],
      });
      const prevSearches = queryClient.getQueriesData<ComparisonSearchResult>({
        queryKey: ["comparison", "search"],
      });
      queryClient.setQueriesData<ComparisonRow[]>(
        { queryKey: ["comparison", "list"] },
        (old) => old?.filter((r) => r.canonical_id !== id),
      );
      queryClient.setQueriesData<ComparisonSearchResult>(
        { queryKey: ["comparison", "search"] },
        (old) =>
          old && {
            ...old,
            rows: old.rows.filter((r) => r.canonical_id !== id),
          },
      );
      return { prevLists, prevSearches };
    },
    onError: (_err, _id, ctx) => {
      // Rollback
      ctx?.prevLists.forEach(([key, value]) =>
        queryClient.setQueryData(key, value),
      );
      ctx?.prevSearches.forEach(([key, value]) =>
        queryClient.setQueryData(key, value),
      );
    },
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: ["comparison"] });
      queryClient.invalidateQueries({ queryKey: ["match-quality"] });
    },
  });

  function handleReject(row: ComparisonRow) {
    if (
      !confirm(t("reject_confirm", { name: row.name, brand: row.brand ?? "—" }))
    ) {
      return;
    }
    rejectMutation.mutate(row.canonical_id);
  }

  // Пока едет ответ на новый запрос, на экране результаты прежнего
  // (keepPreviousData) — по ним нельзя говорить «по запросу X ничего нет».
  const settled =
    !!data && !isLoading && !(searching && searchQuery.isPlaceholderData);
  // Считаем по отфильтрованному набору: галочки «только различия» / «с aloe»
  // тоже могут оставить страницу пустой, и тогда нужно сообщение, а не белый лист.
  const nothingToShow = settled && total === 0 && others.length === 0;
  const nothingFound = nothingToShow && (data?.length ?? 0) === 0;

  return (
    <div className="space-y-4">
      <OnboardingTip
        id="comparison-sort-v2"
        title={t("how_to_read_title")}
        description={t.rich("how_to_read", {
          green: (chunks) => <span className="text-success">{chunks}</span>,
          red: (chunks) => <span className="text-destructive">{chunks}</span>,
          b: (chunks) => <b>{chunks}</b>,
        })}
      />

      <div className="flex items-start justify-between gap-3">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight">
            {t("page_title")}
          </h1>
          <p className="text-sm text-muted-foreground">{t("page_subtitle")}</p>
        </div>
        <button
          onClick={handleExportExcel}
          disabled={exporting || !data || data.length === 0}
          className="shrink-0 inline-flex min-h-11 items-center gap-1.5 rounded-md border border-input bg-background px-3 py-2 text-sm font-medium hover:bg-muted/50 disabled:opacity-40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring md:min-h-9"
          title={t("export_excel_title")}
          data-testid="export-excel"
        >
          <FileSpreadsheet className="h-4 w-4" aria-hidden />
          {exporting ? t("export_excel_busy") : t("export_excel")}
        </button>
      </div>
      {exportFailed && (
        <div
          role="alert"
          className="rounded-md bg-destructive/10 border border-destructive/30 p-3 text-sm text-destructive"
          data-testid="export-error"
        >
          {t("export_excel_error")}
        </div>
      )}

      {/* Filters */}
      <div className="flex flex-col gap-2 md:flex-row md:flex-wrap">
        <SearchBox value={search} onChange={setSearch} />
        <select
          value={minSites}
          onChange={(e) => updateQuery("min_sites", e.target.value === "2" ? null : e.target.value)}
          aria-label={t("min_sites_label")}
          className="min-h-11 rounded-md border border-input bg-background px-3 py-2 text-sm md:min-h-9"
          data-testid="min-sites-select"
        >
          <option value={3}>{t("min_sites_3")}</option>
          <option value={2}>{t("min_sites_2")}</option>
          <option value={1}>{t("min_sites_1")}</option>
        </select>
        <select
          value={`${sort.key}:${sort.dir}`}
          onChange={(e) => {
            const [k, d] = e.target.value.split(":");
            updateQuery("sort", k === "spread" && d === "desc" ? null : `${k}:${d}`);
          }}
          className="min-h-11 rounded-md border border-input bg-background px-3 py-2 text-sm md:min-h-9"
          data-testid="sort-select"
          title={t("sort_label")}
          aria-label={t("sort_label")}
        >
          <optgroup label={t("sort_label")}>
            <option value="spread:desc">{t("th_spread")} ↓</option>
            <option value="spread:asc">{t("th_spread")} ↑</option>
            <option value="name:asc">{t("th_name")} ↑</option>
            <option value="name:desc">{t("th_name")} ↓</option>
            <option value="brand:asc">{t("th_brand")} ↑</option>
            <option value="brand:desc">{t("th_brand")} ↓</option>
            {viewerSites.flatMap((site) => [
              <option key={`${site}:asc`} value={`${site}:asc`}>
                {siteTitle(site)} ↑
              </option>,
              <option key={`${site}:desc`} value={`${site}:desc`}>
                {siteTitle(site)} ↓
              </option>,
            ])}
          </optgroup>
        </select>
        <label className="inline-flex min-h-11 cursor-pointer items-center gap-2 rounded-md border border-input bg-background px-3 py-2 text-sm md:min-h-9">
          <input
            type="checkbox"
            checked={diffOnly}
            onChange={(e) => updateQuery("diff", e.target.checked ? "1" : null)}
          />
          <span>{t("diff_only_filter")}</span>
        </label>
        <select
          value={stockFilter ?? ""}
          onChange={(e) => updateQuery("stock", e.target.value || null)}
          className="min-h-11 rounded-md border border-input bg-background px-3 py-2 text-sm md:min-h-9"
          title={t("stock_filter_label")}
          aria-label={t("stock_filter_label")}
        >
          <option value="">{t("stock_filter_all")}</option>
          <option value="rival">{t("stock_filter_rival")}</option>
          <option value="own">{t("stock_filter_own")}</option>
        </select>
        {/* «Только с aloe» — фильтр аптечного экземпляра: у aloe каталог
            заметно меньше двух других. У другого профиля его нет. */}
        {IS_PHARMACY ? (
          <label className="inline-flex min-h-11 cursor-pointer items-center gap-2 rounded-md border border-input bg-background px-3 py-2 text-sm md:min-h-9">
            <input
              type="checkbox"
              checked={withAloe}
              onChange={(e) => updateQuery("aloe", e.target.checked ? "1" : null)}
            />
            <span>{t("with_aloe_filter")}</span>
          </label>
        ) : null}
      </div>

      {/* Drill-down filter chip (из /category-comparison) */}
      {category && (
        <div
          className="flex items-center gap-2 text-sm"
          data-testid="category-filter-chip"
        >
          <span className="inline-flex items-center gap-1.5 rounded-full bg-primary/10 text-primary px-3 py-1">
            {t("category_filter", { category })}
            <button
              onClick={() => {
                const next = new URLSearchParams(searchParams.toString());
                next.delete("category");
                const target = next.toString();
                router.replace(target ? `/comparison?${target}` : "/comparison");
              }}
              aria-label={t("category_filter_clear")}
              title={t("category_filter_clear")}
              className="hover:text-primary/70"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </span>
        </div>
      )}

      {category && !PROFILE.catalogReadOnly && <CategoryProductAssigner categoryKey={category} />}

      {/* Status */}
      {(isLoading || isFetching) && (
        <div className="text-xs text-muted-foreground" data-testid="loading">
          {isLoading ? tCommon("loading") : tCommon("updating")}
        </div>
      )}
      {error && (
        <div
          className="rounded-md bg-destructive/10 border border-destructive/30 p-3 text-sm text-destructive"
          data-testid="error"
        >
          {isFullCatalogTrustError(error)
            ? tCommon("financial_data_paused")
            : tCommon("error")}
        </div>
      )}
      {nothingToShow && (
        <div
          className="text-muted-foreground rounded-lg border border-dashed border-border p-8 text-center"
          data-testid="empty"
        >
          {searching && nothingFound
            ? t("search_no_results", { query })
            : t("empty")}
        </div>
      )}
      {searching && settled && total === 0 && others.length > 0 && (
        <p className="text-sm text-muted-foreground" data-testid="search-no-rows">
          {t("search_no_rows")}
        </p>
      )}

      {/* Mobile: card list */}
      <div className="md:hidden space-y-2" data-testid="mobile-list">
        {shown?.map((row) => (
          <ComparisonCard
            key={row.canonical_id}
            row={row}
            onReject={handleReject}
          />
        ))}
      </div>

      {/* Desktop: table */}
      {total > 0 && (
        <div
          className="hidden md:block rounded-lg border border-border overflow-hidden"
          data-testid="desktop-table"
        >
          <table className="w-full text-sm">
            <thead className="bg-muted/50 text-muted-foreground">
              <tr>
                <SortableTh
                  label={t("th_name")}
                  col="name"
                  active={sort}
                  onClick={() => toggleSort("name")}
                  align="left"
                />
                <SortableTh
                  label={t("th_brand")}
                  col="brand"
                  active={sort}
                  onClick={() => toggleSort("brand")}
                  align="left"
                />
                {visibleSites.map((s) => (
                  <SortableTh
                    key={s}
                    label={siteTitle(s)}
                    col={s}
                    active={sort}
                    onClick={() => toggleSort(s)}
                    align="right"
                  />
                ))}
                <SortableTh
                  label={t("th_spread")}
                  col="spread"
                  active={sort}
                  onClick={() => toggleSort("spread")}
                  align="right"
                />
                <th className="px-3 py-2 w-10"></th>
                {!PROFILE.catalogReadOnly && <th className="px-3 py-2 w-10"></th>}
              </tr>
            </thead>
            <tbody>
              {shown?.map((row) => (
                <ComparisonRowDesktop
                  key={row.canonical_id}
                  row={row}
                  sites={visibleSites}
                  expanded={expandedId === row.canonical_id}
                  onToggleExpand={() =>
                    setExpandedId((id) =>
                      id === row.canonical_id ? null : row.canonical_id,
                    )
                  }
                  onReject={handleReject}
                />
              ))}
            </tbody>
          </table>
        </div>
      )}

      {total > 0 && (
        <div className="flex flex-col items-center gap-2">
          <div
            className="text-xs text-muted-foreground text-center"
            data-testid="result-count"
          >
            {t("shown_count", {
              shown: Math.min(visibleCount, total),
              total,
            })}
          </div>
          {hasMore && (
            <>
              <div ref={sentinelRef} aria-hidden />
              <button
                onClick={() => setVisibleCount((count) => count + PAGE_SIZE)}
                className="inline-flex min-h-11 items-center rounded-md border border-input bg-background px-4 py-2 text-sm font-medium hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring md:min-h-9"
                data-testid="show-more"
              >
                {t("show_more", {
                  count: Math.min(PAGE_SIZE, total - visibleCount),
                })}
              </button>
            </>
          )}
        </div>
      )}

      {others.length > 0 && <OthersSection others={others} total={othersTotal} />}
    </div>
  );
}

/**
 * P1.2 (PO Audit 2026-05-17): spread sign + arrow. PO ранее видел `+57.1%`
 * и не понимал — клиент дешевле или дороже. Теперь:
 *   ▲ красный  = у клиента (cheapest_site) самая высокая цена → конкурент дешевле
 *   ▼ зелёный  = у клиента самая низкая → у нас лучший price
 *   • muted    = нет cheapest_site (паритет / нет sites with price)
 */
function SpreadCell({ row }: { row: ComparisonRow }) {
  const t = useTranslations("comparison");
  const viewerSite = useViewerSite();
  if (row.spread_pct == null || row.cheapest_site == null) {
    return <span className="text-muted-foreground/70">—</span>;
  }
  const abs = Math.abs(row.spread_pct);
  // У своего магазина в строке нет сравнимой цены — разница только между
  // конкурентами: ни «мы дешевле», ни «конкурент дешевле» тут сказать нельзя.
  const own = row.prices[viewerSite];
  if (!own || own.stale || own.out_of_stock) {
    return (
      <span
        className="inline-flex items-center tabular-nums text-muted-foreground"
        title={t(own?.out_of_stock ? "spread_own_out_of_stock" : "spread_no_own_price", {
          site: siteTitle(viewerSite),
          pct: abs.toFixed(1),
        })}
      >
        {abs.toFixed(1)}%
      </span>
    );
  }
  // «Свой» сайт — выбранный в настройках (по умолчанию клиент профиля). Если
  // он cheapest → зелёный ▼; если cheapest другой → красный ▲ (конкурент бьёт
  // нас по цене). При равных ценах сервер ставит «свой» первым.
  const clientCheapest = row.cheapest_site === viewerSite;
  const Icon = clientCheapest
    ? () => <span aria-hidden>▼</span>
    : () => <span aria-hidden>▲</span>;
  const color = clientCheapest ? "text-success" : "text-destructive";
  const isUnit = row.spread_basis === "unit";
  return (
    <span
      className={`inline-flex items-center gap-0.5 tabular-nums ${color}`}
      title={
        (clientCheapest
          ? t("spread_we_cheaper", { pct: abs.toFixed(1) })
          : t("spread_they_cheaper", {
              site: siteTitle(row.cheapest_site),
              pct: abs.toFixed(1),
            })) + (isUnit ? ` · ${t("per_unit_note")}` : "")
      }
    >
      <Icon />
      {abs.toFixed(1)}%
      {isUnit && (
        <span
          className="text-[9px] font-normal text-muted-foreground ml-0.5"
          title={t("per_unit_note")}
        >
          /{t("unit_short")}
        </span>
      )}
    </span>
  );
}

function PriceCell({ row, site }: { row: ComparisonRow; site: string }) {
  const t = useTranslations("comparison");
  const locale = useLocale();
  const p = row.prices[site];
  if (!p) return <span className="text-muted-foreground/50">—</span>;
  // Per-unit basis (2026-05-29): min/max/cheapest посчитаны на цене-за-штуку,
  // поэтому подсветку дешёвого/дорогого считаем по unit_price, а не pack price.
  const isUnit = row.spread_basis === "unit";
  const cmpVal = isUnit && p.unit_price != null ? p.unit_price : p.price;
  // Stale-цена (2026-05-29) НЕ участвует в spread → не подсвечиваем как min/max,
  // приглушаем и зачёркиваем, показываем бейдж «N дн. назад».
  const stale = p.stale === true;
  // Нет в наличии: цена — последняя известная, в расчёт строки не входит.
  const outOfStock = p.out_of_stock === true;
  const counted = !stale && !outOfStock;
  const isMin = counted && row.min_price === cmpVal;
  const isMax =
    counted && row.max_price === cmpVal && row.min_price !== row.max_price;
  const showUnit =
    counted &&
    isUnit &&
    p.pack_count != null &&
    p.pack_count > 1 &&
    p.unit_price != null;
  return (
    <a
      href={p.url}
      target="_blank"
      rel="noopener noreferrer"
      title={
        outOfStock
          ? t("out_of_stock_note")
          : stale && p.age_days != null
            ? t("stale_note", { days: p.age_days })
            : undefined
      }
      className={`inline-flex flex-col items-end tabular-nums hover:underline leading-tight ${
        !counted
          ? "text-muted-foreground/60"
          : isMin
            ? "text-success font-semibold"
            : isMax
              ? "text-destructive"
              : ""
      }`}
    >
      {p.price != null && (
        <span
          className={!counted ? "line-through decoration-muted-foreground/40" : ""}
        >
          {formatPrice(p.price, locale)}
        </span>
      )}
      {outOfStock && (
        <span className="text-[10px] font-normal text-amber-600 dark:text-amber-500 no-underline">
          {t("out_of_stock_badge")}
        </span>
      )}
      {/* Страна — аптечное правило идентичности товара; у электроники её нет. */}
      {PROFILE.drugCountry && (
        <span
          className={`mt-0.5 rounded-sm border px-1 py-px text-[9px] font-medium leading-none no-underline ${
            p.country_resolution_status === "resolved" && p.country_code
              ? "border-border text-muted-foreground"
              : "border-amber-300 bg-amber-50 text-amber-700 dark:border-amber-800 dark:bg-amber-950/30 dark:text-amber-400"
          }`}
          title={
            p.country_resolution_status === "resolved" && p.country_code
              ? t("country_verified", { code: p.country_code.toUpperCase() })
              : t("country_unverified")
          }
        >
          {p.country_resolution_status === "resolved" && p.country_code
            ? p.country_code.toUpperCase()
            : t("country_unknown_short")}
        </span>
      )}
      {stale && p.age_days != null && (
        <span className="text-[10px] font-normal text-amber-600 dark:text-amber-500">
          {t("stale_badge", { days: p.age_days })}
        </span>
      )}
      {showUnit && (
        <span className="text-[10px] font-normal text-muted-foreground">
          {formatPrice(p.unit_price!, locale)}/{t("unit_short")} ·{" "}
          {p.pack_count} {t("unit_short")}
        </span>
      )}
    </a>
  );
}

function ComparisonRowDesktop({
  row,
  sites,
  expanded,
  onToggleExpand,
  onReject,
}: {
  row: ComparisonRow;
  sites: readonly SiteName[];
  expanded: boolean;
  onToggleExpand: () => void;
  onReject: (r: ComparisonRow) => void;
}) {
  const t = useTranslations("comparison");
  return (
    <>
      <tr className="border-t border-border hover:bg-muted/30 group">
        <td className="px-3 py-2 max-w-md truncate">
          <span className="inline-flex items-center gap-1">
            {row.name}
            {/* Зеркалу пару не поправить — вместо кнопки правки только пометка. */}
            {row.needs_review && PROFILE.catalogReadOnly && (
              <span className="text-xs text-warning">
                {t("needs_review_tooltip")}
              </span>
            )}
            {row.needs_review && !PROFILE.catalogReadOnly && (
              <button
                onClick={onToggleExpand}
                className="text-amber-500 text-xs leading-none inline-flex items-center gap-0.5 rounded hover:text-amber-600 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                title={t("relink_title")}
                aria-label={t("relink_title")}
                aria-expanded={expanded}
                data-testid={`fix-${row.canonical_id}`}
              >
                ⚠{" "}
                <span className="underline decoration-dotted">
                  {t("relink_title")}
                </span>
              </button>
            )}
            {row.confidence < 0.95 && (
              <span
                className="text-muted-foreground/60 text-[10px] tabular-nums leading-none"
                title={t("match_confidence", {
                  pct: Math.round(row.confidence * 100),
                })}
              >
                {Math.round(row.confidence * 100)}%
              </span>
            )}
          </span>
        </td>
        <td className="px-3 py-2 text-muted-foreground">{row.brand ?? "—"}</td>
        {sites.map((s) => (
          <td key={s} className="px-3 py-2 text-right">
            <PriceCell row={row} site={s} />
          </td>
        ))}
        <td className="px-3 py-2 text-right tabular-nums">
          <SpreadCell row={row} />
        </td>
        <td className="px-3 py-2">
          <button
            onClick={onToggleExpand}
            title={expanded ? t("trend_hide") : t("trend_show")}
            aria-label={expanded ? t("trend_hide") : t("trend_show")}
            aria-expanded={expanded}
            className="text-muted-foreground hover:text-foreground p-0.5 rounded focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            data-testid={`expand-${row.canonical_id}`}
          >
            {expanded ? (
              <ChevronUp className="h-4 w-4" />
            ) : (
              <ChevronDown className="h-4 w-4" />
            )}
          </button>
        </td>
        {!PROFILE.catalogReadOnly && (
          <td className="px-3 py-2">
            <button
              onClick={() => onReject(row)}
              title={t("reject_tooltip")}
              aria-label={t("reject_tooltip")}
              className="opacity-0 group-hover:opacity-100 focus-visible:opacity-100 transition-opacity text-muted-foreground hover:text-destructive rounded focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              data-testid={`reject-${row.canonical_id}`}
            >
              <X className="h-4 w-4" />
            </button>
          </td>
        )}
      </tr>
      {expanded && (
        <tr className="bg-muted/20 border-t border-border">
          <td colSpan={sites.length + 3} className="px-3 py-3">
            <TrendPanel row={row} />
            {!PROFILE.catalogReadOnly && <RelinkPanel row={row} />}
          </td>
        </tr>
      )}
    </>
  );
}

function ComparisonCard({
  row,
  onReject,
}: {
  row: ComparisonRow;
  onReject: (r: ComparisonRow) => void;
}) {
  const t = useTranslations("comparison");
  const viewerSites = useViewerSites();
  return (
    <div className="rounded-lg border border-border bg-card p-3 relative">
      {!PROFILE.catalogReadOnly && (
        <button
          onClick={() => onReject(row)}
          className="absolute top-2 right-2 text-muted-foreground hover:text-destructive p-1"
          title={t("reject_tooltip")}
          data-testid={`reject-mobile-${row.canonical_id}`}
        >
          <X className="h-4 w-4" />
        </button>
      )}
      <div className="font-medium text-sm pr-8 inline-flex items-center gap-1 flex-wrap">
        {row.name}
        {row.needs_review && (
          <span
            className="text-amber-500 text-xs leading-none"
            title={t("suspicious_spread")}
            aria-label={t("needs_review_tooltip")}
          >
            ⚠
          </span>
        )}
        {row.confidence < 0.95 && (
          <span
            className="text-muted-foreground/60 text-[10px] tabular-nums leading-none"
            title={t("match_confidence", {
              pct: Math.round(row.confidence * 100),
            })}
          >
            {Math.round(row.confidence * 100)}%
          </span>
        )}
      </div>
      <div className="text-xs text-muted-foreground mt-0.5 flex items-center gap-1.5">
        <span>
          {row.brand ?? "—"} · {t("sites_spread", { n: row.sites_with_price })}
        </span>
        <SpreadCell row={row} />
      </div>
      <div className="grid grid-cols-3 gap-2 mt-3">
        {viewerSites.map((s) => (
          <div key={s} className="text-center">
            <div className="text-[10px] text-muted-foreground uppercase">
              {siteTitle(s)}
            </div>
            <div className="mt-0.5">
              <PriceCell row={row} site={s} />
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}

function TrendPanel({ row }: { row: ComparisonRow }) {
  const t = useTranslations("comparison");
  const locale = useLocale();
  const viewerSites = useViewerSites();
  const sitesWithPrice = viewerSites.filter((s) => row.prices[s]);
  // Batch fetch: 1 запрос вместо N×3. Сортируем ids для стабильного queryKey.
  const productIds = useMemo(
    () =>
      sitesWithPrice.map((s) => row.prices[s].product_id).sort((a, b) => a - b),
    [row, sitesWithPrice],
  );
  const { data, isLoading, error } = useQuery({
    queryKey: ["price-history-batch", productIds, 30],
    queryFn: () => api.productPriceHistoryBatch(productIds, 30),
    staleTime: 60_000,
    enabled: productIds.length > 0,
  });

  return (
    <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
      {sitesWithPrice.map((s) => {
        const pid = row.prices[s].product_id;
        const ph = data?.[String(pid)];
        // Codex review fix (2026-05-28): отличаем batch-level error от
        // "продукт отсутствует в ответе" (missing pid). При batch-error все
        // сайты показывали no_data, маскируя partial успешные данные.
        return (
          <div key={s} className="flex items-center gap-2 text-xs">
            <span className="text-[10px] uppercase tracking-wide text-muted-foreground w-20 shrink-0">
              {siteTitle(s)}
            </span>
            {isLoading ? (
              <span className="text-muted-foreground">…</span>
            ) : error ? (
              <span
                className="text-destructive/80 text-[11px]"
                title={String(error)}
              >
                {t("load_error")}
              </span>
            ) : !ph ? (
              <span className="text-muted-foreground/70">{t("no_data")}</span>
            ) : ph.points.filter((p) => p.price != null).length < 2 ? (
              <span className="text-muted-foreground/70 text-[11px]">
                {ph.current != null
                  ? t("stable_price", {
                      price: formatPrice(ph.current, locale),
                    })
                  : "—"}
              </span>
            ) : (
              <div className="flex items-center gap-2 flex-1">
                <Sparkline
                  points={ph.points}
                  delta_pct={ph.delta_pct}
                  width={90}
                  height={24}
                />
                {ph.delta_pct != null && Math.abs(ph.delta_pct) >= 0.5 && (
                  <span
                    className={`inline-flex items-center gap-0.5 text-[11px] ${
                      ph.delta_pct > 0 ? "text-destructive" : "text-success"
                    }`}
                  >
                    {ph.delta_pct > 0 ? (
                      <TrendingUp className="h-3 w-3" />
                    ) : (
                      <TrendingDown className="h-3 w-3" />
                    )}
                    {ph.delta_pct > 0 ? "+" : ""}
                    {ph.delta_pct.toFixed(1)}%
                  </span>
                )}
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}

// Ручной override матча по URL (2026-05-29): матчер ошибся → пользователь
// вставляет ссылку на правильный товар сайта. swap_alternative на бэкенде:
// старый товар сайта отвязывается (+rejection), новый привязывается, is_manual.
function RelinkPanel({ row }: { row: ComparisonRow }) {
  const t = useTranslations("comparison");
  const viewerSites = useViewerSites();
  const queryClient = useQueryClient();
  const [msg, setMsg] = useState<{
    site: string;
    ok: boolean;
    text: string;
  } | null>(null);

  const mutation = useMutation({
    mutationFn: ({ site, url }: { site: string; url: string }) =>
      api.matchRelink(row.canonical_id, site, url),
    onSuccess: (res, vars) => {
      setMsg({
        site: vars.site,
        ok: true,
        text: t("relink_ok", { name: res.name }),
      });
      queryClient.invalidateQueries({ queryKey: ["comparison"] });
      queryClient.invalidateQueries({ queryKey: ["match-quality"] });
    },
    onError: (err: unknown, vars) => {
      const text =
        err instanceof ApiError && err.message
          ? err.message
          : t("relink_error");
      setMsg({ site: vars.site, ok: false, text });
    },
  });

  const relink = (site: string, url: string) => {
    if (url.trim()) mutation.mutate({ site, url: url.trim() });
  };

  return (
    <div className="mt-3 pt-3 border-t border-border/50">
      <p className="text-xs font-medium text-foreground mb-0.5">
        {t("relink_title")}
      </p>
      <p className="text-[11px] text-muted-foreground mb-2">
        {t("relink_hint")}
      </p>
      <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
        {viewerSites.map((s) => (
          <RelinkSite
            key={s}
            row={row}
            site={s}
            onRelink={relink}
            busy={mutation.isPending && mutation.variables?.site === s}
            msg={msg?.site === s ? msg : null}
          />
        ))}
      </div>
    </div>
  );
}

function RelinkSite({
  row,
  site,
  onRelink,
  busy,
  msg,
}: {
  row: ComparisonRow;
  site: string;
  onRelink: (site: string, url: string) => void;
  busy: boolean;
  msg: { ok: boolean; text: string } | null;
}) {
  const t = useTranslations("comparison");
  const [val, setVal] = useState("");
  const [showAlts, setShowAlts] = useState(false);
  const cur = row.prices[site];
  const altsQ = useQuery({
    queryKey: ["alternatives", row.canonical_id, site],
    queryFn: () => api.matchAlternatives(row.canonical_id, site),
    enabled: showAlts,
    staleTime: 60_000,
  });

  return (
    <div className="flex flex-col gap-1 rounded-md border border-border/60 p-2">
      <span className="text-[10px] uppercase tracking-wide text-muted-foreground font-medium">
        {site}
      </span>
      {cur ? (
        <a
          href={cur.url}
          target="_blank"
          rel="noopener noreferrer"
          className="text-[10px] text-muted-foreground/70 truncate hover:underline"
          title={cur.url}
        >
          {t("relink_current")}: {cur.url.split("/").filter(Boolean).pop()}
        </a>
      ) : (
        <span className="text-[10px] text-muted-foreground/60">
          {t("relink_no_product")}
        </span>
      )}

      {/* «сначала — другие варианты» */}
      <button
        onClick={() => setShowAlts((v) => !v)}
        className="text-[11px] text-primary hover:underline self-start"
        data-testid={`alts-toggle-${site}-${row.canonical_id}`}
      >
        {showAlts ? t("alts_hide") : t("alts_show")}
      </button>
      {showAlts && (
        <div className="flex flex-col gap-1">
          {altsQ.isLoading && (
            <span className="text-[10px] text-muted-foreground">…</span>
          )}
          {altsQ.data && altsQ.data.items.length === 0 && (
            <span className="text-[10px] text-muted-foreground">
              {t("alts_none")}
            </span>
          )}
          {altsQ.data?.items.map((a) => (
            <div
              key={a.product_id}
              className="flex items-center justify-between gap-1 rounded bg-background/60 px-1.5 py-1"
            >
              <div className="min-w-0 flex-1">
                <a
                  href={a.url ?? "#"}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="text-[11px] hover:underline truncate block"
                  title={a.name}
                >
                  {a.name}
                </a>
                <span className="text-[9px] text-muted-foreground tabular-nums">
                  {a.price != null ? `${a.price.toFixed(2)} ₼ · ` : ""}
                  {a.score}%
                </span>
              </div>
              <button
                onClick={() => a.url && onRelink(site, a.url)}
                disabled={busy || !a.url}
                className="px-1.5 py-0.5 text-[10px] rounded bg-primary text-primary-foreground disabled:opacity-40 whitespace-nowrap"
                data-testid={`alts-pick-${a.product_id}`}
              >
                {t("alts_pick")}
              </button>
            </div>
          ))}
        </div>
      )}

      {/* «или свой — ссылка» */}
      <div className="flex gap-1 mt-0.5">
        <input
          type="url"
          value={val}
          onChange={(e) => setVal(e.target.value)}
          placeholder={t("relink_placeholder")}
          className="flex-1 min-w-0 px-2 py-1 text-xs border border-border rounded bg-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          data-testid={`relink-input-${site}-${row.canonical_id}`}
        />
        <button
          onClick={() => {
            onRelink(site, val);
            setVal("");
          }}
          disabled={busy || !val.trim()}
          className="px-2 py-1 text-xs rounded bg-secondary text-secondary-foreground disabled:opacity-40 whitespace-nowrap"
          data-testid={`relink-apply-${site}-${row.canonical_id}`}
        >
          {busy ? "…" : t("relink_apply")}
        </button>
      </div>
      {msg && (
        <span
          className={`text-[10px] ${msg.ok ? "text-success" : "text-destructive"}`}
        >
          {msg.text}
        </span>
      )}
    </div>
  );
}

function CategoryProductAssigner({ categoryKey }: { categoryKey: string }) {
  const t = useTranslations("category_comparison");
  const tCommon = useTranslations("common");
  const [search, setSearch] = useState("");
  const queryClient = useQueryClient();
  const { data: suggestions, isFetching } = useQuery({
    queryKey: ["category-product-suggestions", search],
    queryFn: () => api.categoryProductSuggestions(search),
    enabled: search.trim().length >= 2,
  });
  const assignment = useMutation({
    mutationFn: (productId: number) =>
      api.assignProductCategory(productId, categoryKey),
    onSuccess: async () => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["comparison"] }),
        queryClient.invalidateQueries({ queryKey: ["category-comparison"] }),
        queryClient.invalidateQueries({
          queryKey: ["category-comparison-catalog"],
        }),
        queryClient.invalidateQueries({
          queryKey: ["category-product-suggestions"],
        }),
      ]);
    },
  });

  return (
    <section className="rounded-lg border border-primary/30 bg-primary/5 p-4">
      <h2 className="text-sm font-medium">
        {t("manual_add_to", { category: categoryKey })}
      </h2>
      <p className="mt-1 text-xs text-muted-foreground">{t("manual_hint")}</p>
      <input
        value={search}
        onChange={(event) => setSearch(event.target.value)}
        placeholder={t("manual_search_placeholder")}
        className="mt-3 min-h-10 w-full rounded-md border border-input bg-background px-3 text-sm"
      />
      {search.trim().length >= 2 && (
        <div className="mt-2 divide-y divide-border rounded-md border border-border bg-background">
          {isFetching && (
            <div className="p-3 text-xs text-muted-foreground">
              {tCommon("loading")}
            </div>
          )}
          {suggestions?.map((product) => (
            <div
              key={product.id}
              className="flex items-center justify-between gap-3 p-3"
            >
              <div className="min-w-0">
                <div className="truncate text-sm font-medium">{product.name}</div>
                <div className="truncate text-xs text-muted-foreground">
                  {product.manual_category_key
                    ? t("manual_current", {
                        category: product.manual_category_key,
                      })
                    : product.source_category || t("manual_uncategorized")}
                </div>
              </div>
              <button
                type="button"
                disabled={assignment.isPending}
                onClick={() => assignment.mutate(product.id)}
                className="shrink-0 rounded-md bg-primary px-3 py-2 text-xs text-primary-foreground disabled:opacity-40"
              >
                {assignment.isPending ? tCommon("loading") : t("manual_assign")}
              </button>
            </div>
          ))}
          {!isFetching && suggestions?.length === 0 && (
            <div className="p-3 text-xs text-muted-foreground">
              {t("manual_no_results")}
            </div>
          )}
        </div>
      )}
    </section>
  );
}

/** Кликабельный заголовок-сортировщик для таблицы сравнения (как в category-comparison). */
function SortableTh({
  label,
  col,
  active,
  onClick,
  align,
}: {
  label: string;
  col: SortKey;
  active: { key: SortKey; dir: "asc" | "desc" };
  onClick: () => void;
  align: "left" | "right";
}) {
  const isActive = active.key === col;
  return (
    <th
      className={`px-3 py-2 font-medium ${align === "right" ? "text-right" : "text-left"}`}
    >
      <button
        onClick={onClick}
        className={`inline-flex cursor-pointer items-center gap-1 rounded px-1.5 py-1 hover:bg-muted hover:text-foreground ${
          align === "right" ? "flex-row-reverse" : ""
        } ${isActive ? "text-foreground" : "text-muted-foreground"}`}
      >
        {label}
        {isActive ? (
          active.dir === "asc" ? (
            <ChevronUp className="h-3 w-3" />
          ) : (
            <ChevronDown className="h-3 w-3" />
          )
        ) : (
          <ChevronsUpDown className="h-3.5 w-3.5 opacity-60" />
        )}
      </button>
    </th>
  );
}
