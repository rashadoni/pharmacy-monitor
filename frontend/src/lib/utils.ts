import { type ClassValue, clsx } from "clsx";
import { twMerge } from "tailwind-merge";
import { PROFILE } from "./site-profile";

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}

/** AZN-formatted price. Returns "—" if null/0. */
export function formatPrice(
  value: number | null | undefined,
  locale: string,
  maxDigits = 2,
): string {
  if (value == null || value === 0) return "—";
  return new Intl.NumberFormat(numberLocale(locale), {
    style: "currency",
    currency: "AZN",
    minimumFractionDigits: 2,
    maximumFractionDigits: maxDigits,
  }).format(value);
}

/** Percentage with sign: "+44.9%" / "-15.9%". */
export function formatPct(value: number | null | undefined): string {
  if (value == null) return "—";
  const sign = value > 0 ? "+" : "";
  return `${sign}${value.toFixed(1)}%`;
}

export function intlLocale(locale: string): string {
  if (locale === "az") return "az-AZ";
  if (locale === "en") return "en-GB";
  return "ru-RU";
}

/**
 * Chromium числа и время az знает только по имени: пишет «AZN 43.26» и «-2 min».
 * Запись чисел в az та же, что в ru, поэтому кабинет Avromed берёт её. Слова о
 * времени — `azRelative`, у обоих экземпляров со своим видом. Электроника пишет
 * как писала.
 */
function numberLocale(locale: string): string {
  return PROFILE.theme === "avromed" && locale === "az" ? "ru-RU" : intlLocale(locale);
}

const AZ_TIME_BY_HAND = PROFILE.theme !== null;

const AZ_UNITS = { second: "saniyə", minute: "dəqiqə", hour: "saat", day: "gün" } as const;

/** «2 dəqiqə əvvəl»: после числа существительное в az не меняется. */
export function azRelative(value: number, unit: keyof typeof AZ_UNITS): string {
  if (value === 0) return unit === "day" ? "bu gün" : "indicə";
  return `${Math.abs(value)} ${AZ_UNITS[unit]} ${value < 0 ? "əvvəl" : "sonra"}`;
}

export function formatNumber(value: number, locale: string): string {
  return new Intl.NumberFormat(numberLocale(locale)).format(value);
}

/** Сумма без знака валюты — для подписей, где валюта уже стоит в единице («₼/ед»). */
export function formatAmount(value: number, locale: string, digits = 2): string {
  return new Intl.NumberFormat(numberLocale(locale), {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  }).format(value);
}

export function formatClock(value: Date, locale: string): string {
  return value.toLocaleTimeString(intlLocale(locale), {
    hour: "2-digit",
    minute: "2-digit",
  });
}

/** ISO timestamp formatted in the active UI locale. */
export function formatTime(iso: string | null | undefined, locale = "ru"): string {
  if (!iso) return "—";
  const d = new Date(iso);
  return d.toLocaleString(intlLocale(locale), {
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
  });
}

/** ISO timestamp formatted as a locale-aware relative time. */
export function formatRelative(iso: string | null | undefined, locale = "ru"): string {
  if (!iso) return "—";
  const d = new Date(iso);
  const diff = d.getTime() - Date.now();
  const abs = Math.abs(diff);
  const relative =
    AZ_TIME_BY_HAND && locale === "az"
      ? { format: azRelative }
      : new Intl.RelativeTimeFormat(intlLocale(locale), { numeric: "auto" });
  if (abs < 60_000) return relative.format(0, "second");
  if (abs < 3_600_000) return relative.format(Math.round(diff / 60_000), "minute");
  if (abs < 86_400_000) return relative.format(Math.round(diff / 3_600_000), "hour");
  if (abs < 7 * 86_400_000) return relative.format(Math.round(diff / 86_400_000), "day");
  return formatTime(iso, locale);
}
