"use client";

import { useLocale, useTranslations } from "next-intl";
import { useTransition } from "react";
import { useSearchParams } from "next/navigation";
import { localeFlags, localeNames, locales, type Locale } from "@/i18n/config";
import { useRouter, usePathname } from "@/i18n/navigation";
import { pathWithSearch } from "@/lib/locale-path";
import { PROFILE } from "@/lib/site-profile";

// В тёмном меню graphite (шириной 14rem) — коды языков на всю ширину меню.
const CODES_IN_SIDEBAR = PROFILE.theme === "graphite";

/**
 * Phase 6.1 retry (2026-05-28) — URL-based locale switching без middleware.
 *
 * До этого: fetch /locale → cookie + window.location.reload(). Грязный
 * full page reload, ломал scroll position, deep-link sharing не работал.
 *
 * После: next-intl createNavigation router.replace({ locale }) → push same
 * pathname с новым locale-префиксом. Client-side навигация, no reload.
 * Deep links `/az/comparison` работают через share.
 */
export function LocaleSwitcher({
  compact = false,
  onBar = false,
  inSidebar = false,
}: {
  compact?: boolean;
  /** В боковом меню и шапке телефона: цвета меню (у темы graphite оно тёмное). */
  inSidebar?: boolean;
  /** На цветной верхней панели: коды языков без флагов. */
  onBar?: boolean;
}) {
  const current = useLocale() as Locale;
  const t = useTranslations("settings");
  const router = useRouter();
  const pathname = usePathname();
  const searchParams = useSearchParams();
  const [pending, startTransition] = useTransition();

  function changeLocale(next: Locale) {
    if (next === current) return;
    startTransition(() => {
      // router.replace принимает текущий pathname (без locale prefix —
      // createNavigation абстрагирует) + новый locale. Sub-pathname сохраняется:
      // если ты на /az/comparison → switch to en → /en/comparison.
      router.replace(pathWithSearch(pathname, searchParams.toString()), { locale: next });
    });
  }

  if (onBar) {
    return (
      <div className="inline-flex text-sm" role="group" aria-label={t("language")}>
        {locales.map((loc) => (
          <button
            key={loc}
            type="button"
            onClick={() => changeLocale(loc)}
            disabled={pending}
            aria-pressed={loc === current}
            aria-label={localeNames[loc]}
            lang={loc}
            className={
              "min-h-11 min-w-10 px-2 uppercase transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-primary-foreground " +
              (loc === current
                ? "font-semibold text-primary-foreground"
                : "text-primary-foreground/75 hover:text-primary-foreground")
            }
          >
            {loc}
          </button>
        ))}
      </div>
    );
  }

  return (
    <div
      className={
        "inline-flex overflow-hidden rounded-md border text-xs " +
        (inSidebar ? "border-sidebar-border" : "border-border") +
        (CODES_IN_SIDEBAR && inSidebar && !compact ? " w-full [&>button]:flex-1" : "")
      }
      role="group"
      aria-label={t("language")}
    >
      {locales.map((loc) => (
        <button
          key={loc}
          type="button"
          onClick={() => changeLocale(loc)}
          disabled={pending}
          aria-pressed={loc === current}
          aria-label={localeNames[loc]}
          className={
            "flex min-h-11 items-center justify-center gap-1 py-1.5 transition-colors md:min-h-8 " +
            (compact ? "min-w-11 px-2 " : "px-3 ") +
            (inSidebar
              ? loc === current
                ? "bg-sidebar-active text-sidebar-active-foreground font-semibold"
                : "bg-sidebar text-sidebar-muted hover:bg-sidebar-hover"
              : loc === current
                ? "bg-primary text-primary-foreground font-semibold"
                : "bg-card text-muted-foreground hover:bg-secondary")
          }
        >
          <span>{localeFlags[loc]}</span>
          {/* В меню шириной 14rem три полных названия не помещаются: код языка. */}
          {CODES_IN_SIDEBAR && inSidebar && !compact ? (
            <span className="uppercase">{loc}</span>
          ) : (
            <span className={compact ? "sr-only" : undefined}>{localeNames[loc]}</span>
          )}
        </button>
      ))}
    </div>
  );
}
