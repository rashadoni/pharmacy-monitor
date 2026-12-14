"use client";

// Рамка страниц входа и создания пароля: вид зависит от экземпляра
// (PROFILE.theme), сама форма — одна.
import type { LucideIcon } from "lucide-react";
import { useTranslations } from "next-intl";
import { Suspense } from "react";
import { LocaleSwitcher } from "@/components/locale-switcher";
import { CLIENT_SITE, PROFILE, siteTitle } from "@/lib/site-profile";

export function AuthFrame({
  icon: Icon,
  title,
  subtitle,
  footer,
  children,
}: {
  icon: LucideIcon;
  title: string;
  subtitle: string;
  footer?: React.ReactNode;
  children: React.ReactNode;
}) {
  if (PROFILE.theme === "avromed") {
    return (
      <CabinetAuthFrame title={title} subtitle={subtitle}>
        {children}
      </CabinetAuthFrame>
    );
  }
  return (
    <div className="min-h-screen relative flex items-center justify-center px-4 overflow-hidden bg-gradient-to-br from-slate-50 via-white to-slate-100 dark:from-slate-950 dark:via-slate-900 dark:to-slate-950">
      {/* Subtle decorative gradient blobs */}
      <div className="pointer-events-none absolute inset-0 overflow-hidden" aria-hidden>
        <div className="absolute -top-40 -left-40 h-96 w-96 rounded-full bg-primary/10 blur-3xl" />
        <div className="absolute -bottom-40 -right-40 h-96 w-96 rounded-full bg-blue-400/10 blur-3xl" />
      </div>

      <div className="relative w-full max-w-md">
        {/* Card */}
        <div className="rounded-2xl border border-border bg-card/95 backdrop-blur-sm shadow-xl shadow-black/5 dark:shadow-black/20 p-8 md:p-10">
          {/* Logo / Brand */}
          <div className="mb-8 text-center">
            <div className="inline-flex h-14 w-14 items-center justify-center rounded-2xl bg-primary/10 mb-4">
              <Icon className="h-7 w-7 text-primary" />
            </div>
            <h1 className="text-2xl font-semibold tracking-tight">{title}</h1>
            <p className="text-sm text-muted-foreground mt-1.5">{subtitle}</p>
          </div>
          {children}
        </div>
        {footer}
      </div>
    </div>
  );
}

/** Вход в кабинет: синее поле с названием и белая половина с формой. */
function CabinetAuthFrame({
  title,
  subtitle,
  children,
}: {
  title: string;
  subtitle: string;
  children: React.ReactNode;
}) {
  const t = useTranslations("cabinet");
  const name = siteTitle(CLIENT_SITE);
  return (
    <div className="flex min-h-screen flex-col bg-card lg:grid lg:grid-cols-[5fr_7fr]">
      <div className="flex flex-col justify-between gap-6 bg-primary px-6 py-5 text-primary-foreground lg:px-12 lg:py-10">
        <div className="flex items-center justify-between gap-4">
          <span className="text-2xl font-bold lg:text-3xl">{name}</span>
          {/* Переключатель читает адрес, а эти страницы собираются статикой:
              без Suspense сборка экземпляра падает. */}
          <Suspense>
            <LocaleSwitcher onBar />
          </Suspense>
        </div>
        <p className="max-w-[34ch] text-base leading-relaxed lg:text-xl lg:leading-relaxed">
          {t("login_subtitle", { name })}
        </p>
      </div>
      <main className="flex flex-1 items-start px-6 py-10 lg:items-center lg:px-20">
        <div className="w-full max-w-sm">
          <h1 className="text-2xl font-bold">{title}</h1>
          <p className="mb-8 mt-1.5 text-sm text-muted-foreground">{subtitle}</p>
          {children}
        </div>
      </main>
    </div>
  );
}
