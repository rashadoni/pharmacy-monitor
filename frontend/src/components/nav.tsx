"use client";

import { Link, usePathname, useRouter } from "@/i18n/navigation";
import { useTranslations } from "next-intl";
import * as DropdownMenu from "@radix-ui/react-dropdown-menu";
import {
  BarChart3,
  Activity,
  Bell,
  Building2,
  Leaf,
  Link2,
  ListTree,
  LogOut,
  MoreHorizontal,
  Pill,
  Search,
  Settings,
  ShoppingBag,
  Sparkles,
  Star,
  TrendingUp,
} from "lucide-react";
import { api } from "@/lib/api";
import { cn } from "@/lib/utils";
import { LocaleSwitcher } from "@/components/locale-switcher";
import { PROFILE, SITES, siteDomain } from "@/lib/site-profile";

const NAV_OVERVIEW = [
  { href: "/overview", key: "overview", icon: TrendingUp },
  { href: "/runs", key: "runs", icon: Activity },
  { href: "/comparison", key: "comparison", icon: Search },
  { href: "/category-comparison", key: "category_comparison", icon: ListTree },
  { href: "/analytics", key: "analytics", icon: BarChart3 },
] as const;

// Сайты экземпляра — из профиля; значки — по месту сайта в списке (клиент первым).
const SITE_ICONS = [Pill, Building2, Leaf] as const;
const NAV_SITES = SITES.map((site, position) => ({
  href: `/site/${site}`,
  label: siteDomain(site),
  icon: SITE_ICONS[position % SITE_ICONS.length],
}));

// Закреплённые ссылки, ручное сопоставление и связки категорий построены на
// аптечной модели данных — у экземпляра другого профиля этих страниц в меню нет.
const NAV_ACTIONS = (
  [
    { href: "/alerts", key: "alerts", icon: Bell, pharmacyOnly: false },
    { href: "/watchlist", key: "watchlist", icon: Star, pharmacyOnly: true },
    { href: "/matcher", key: "matcher", icon: Sparkles, pharmacyOnly: true },
    { href: "/matches/review", key: "matches_review", icon: Link2, pharmacyOnly: true },
  ] as const
).filter((item) => PROFILE.pharmacyPages || !item.pharmacyOnly);

const NAV_SETTINGS = (
  [
    { href: "/categories", key: "categories", icon: ListTree, pharmacyOnly: true },
    { href: "/settings", key: "settings", icon: Settings, pharmacyOnly: false },
  ] as const
).filter((item) => PROFILE.pharmacyPages || !item.pharmacyOnly);

function NavLink({ href, icon: Icon, label, pathname }: {
  href: string; icon: React.ElementType; label: string; pathname: string | null;
}) {
  const active = pathname?.startsWith(href);
  return (
    <Link
      href={href}
      prefetch={false}
      className={cn(
        "flex min-h-11 items-center gap-3 rounded-md px-3 py-2 text-sm transition-colors",
        active
          ? "bg-sidebar-active text-sidebar-active-foreground font-medium"
          : "text-sidebar-foreground hover:bg-sidebar-hover",
      )}
      aria-current={active ? "page" : undefined}
    >
      <Icon className={cn("h-4 w-4", active && "text-sidebar-active-icon")} aria-hidden="true" />
      {label}
    </Link>
  );
}

function NavSection({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex flex-col gap-0.5">
      <div className="px-3 py-1 text-[10px] font-semibold uppercase tracking-wider text-sidebar-muted/70">
        {label}
      </div>
      {children}
    </div>
  );
}

/**
 * Знак аптечного экземпляра (тема graphite): капсула под углом, половина медная.
 * Рисуется здесь же, без файла: цвета берёт из палитры меню.
 */
export function BrandMark({ small = false }: { small?: boolean }) {
  const size = small ? 22 : 30;
  return (
    <svg width={size} height={size} viewBox="0 0 32 32" aria-hidden="true" className="shrink-0">
      <g transform="rotate(-45 16 16)">
        <rect x="4" y="10" width="24" height="12" rx="6" className="fill-sidebar-foreground" />
        <path d="M16 10h6a6 6 0 0 1 0 12h-6z" className="fill-sidebar-active-icon" />
        <rect x="15.25" y="10" width="1.5" height="12" className="fill-sidebar" />
      </g>
    </svg>
  );
}

/** Desktop side-nav (>= md). */
export function SideNav() {
  const pathname = usePathname();
  const router = useRouter();
  const t = useTranslations("nav");
  const tAuth = useTranslations("auth");

  async function handleLogout() {
    if (!confirm(tAuth("logout_confirm"))) return;
    await api.logout();
    router.push("/login");
  }

  return (
    <nav className="hidden md:flex flex-col w-56 shrink-0 border-r border-sidebar-border bg-sidebar p-4 gap-3 sticky top-0 h-screen self-start">
      <div className="mb-1 flex items-center gap-2.5 px-2 py-3">
        {PROFILE.theme === "graphite" && <BrandMark />}
        <div className="min-w-0">
          <div className="text-lg font-semibold leading-tight text-sidebar-foreground">{t("appName")}</div>
          <div className="text-xs text-sidebar-muted">{t("tagline")}</div>
        </div>
      </div>

      <div className="flex-1 min-h-0 flex flex-col gap-3 overflow-y-auto">
        <NavSection label={t("section_overview")}>
          {NAV_OVERVIEW.map((item) => (
            <NavLink key={item.href} href={item.href} icon={item.icon} label={t(item.key)} pathname={pathname} />
          ))}
        </NavSection>

        <NavSection label={t("section_sites")}>
          {NAV_SITES.map((item) => (
            <NavLink key={item.href} href={item.href} icon={item.icon} label={item.label} pathname={pathname} />
          ))}
          {PROFILE.wolt && (
            <NavLink href="/wolt" icon={ShoppingBag} label={t("wolt")} pathname={pathname} />
          )}
        </NavSection>

        <NavSection label={t("section_actions")}>
          {NAV_ACTIONS.map((item) => (
            <NavLink key={item.href} href={item.href} icon={item.icon} label={t(item.key)} pathname={pathname} />
          ))}
        </NavSection>

        <NavSection label={t("section_settings")}>
          {NAV_SETTINGS.map((item) => (
            <NavLink key={item.href} href={item.href} icon={item.icon} label={t(item.key)} pathname={pathname} />
          ))}
        </NavSection>
      </div>

      <div className="border-t border-sidebar-border pt-3 flex flex-col gap-2">
        <LocaleSwitcher inSidebar />
        <button
          type="button"
          onClick={handleLogout}
          className="flex min-h-11 items-center gap-3 rounded-md px-3 py-2 text-sm text-sidebar-danger transition-colors hover:bg-sidebar-danger/10"
        >
          <LogOut className="h-4 w-4" aria-hidden="true" />
          {tAuth("logout")}
        </button>
      </div>
    </nav>
  );
}

/** Mobile top bar keeps the active language visible and switchable. */
export function MobileHeader() {
  const t = useTranslations("nav");

  return (
    <header className="fixed inset-x-0 top-0 z-40 flex min-h-14 items-center justify-between border-b border-sidebar-border bg-sidebar/95 px-3 backdrop-blur supports-[backdrop-filter]:bg-sidebar/80 md:hidden">
      <span className="flex min-w-0 items-center gap-2 pr-2">
        {PROFILE.theme === "graphite" && <BrandMark small />}
        <span className="truncate text-sm font-semibold text-sidebar-foreground">{t("appName")}</span>
      </span>
      <LocaleSwitcher compact inSidebar />
    </header>
  );
}

/** Mobile bottom-tab nav (< md). */
export function BottomNav() {
  const pathname = usePathname();
  const t = useTranslations("nav");
  const visible = (
    [
      { href: "/overview", key: "overview", icon: TrendingUp, pharmacyOnly: false },
      { href: "/comparison", key: "comparison", icon: Search, pharmacyOnly: false },
      { href: "/matcher", key: "matcher_short", icon: Sparkles, pharmacyOnly: true },
      { href: "/alerts", key: "alerts", icon: Bell, pharmacyOnly: false },
    ] as const
  ).filter((item) => PROFILE.pharmacyPages || !item.pharmacyOnly);
  const moreActive = !visible.some((item) => pathname?.startsWith(item.href));
  const moreGroups = [
    {
      label: t("section_overview"),
      items: [
        { href: "/runs", label: t("runs"), icon: Activity },
        { href: "/category-comparison", label: t("category_comparison"), icon: ListTree },
        { href: "/analytics", label: t("analytics"), icon: BarChart3 },
      ],
    },
    {
      label: t("section_sites"),
      items: [
        ...NAV_SITES.map((item) => ({ href: item.href, label: item.label, icon: item.icon })),
        ...(PROFILE.wolt ? [{ href: "/wolt", label: t("wolt"), icon: ShoppingBag }] : []),
      ],
    },
    {
      label: t("section_actions"),
      items: PROFILE.pharmacyPages
        ? [
            { href: "/watchlist", label: t("watchlist"), icon: Star },
            { href: "/matches/review", label: t("matches_review"), icon: Link2 },
          ]
        : [],
    },
    {
      label: t("section_settings"),
      items: [
        ...(PROFILE.pharmacyPages
          ? [{ href: "/categories", label: t("categories"), icon: ListTree }]
          : []),
        { href: "/settings", label: t("settings"), icon: Settings },
      ],
    },
  ].filter((group) => group.items.length > 0);

  return (
    <nav
      className={cn(
        "fixed bottom-0 left-0 right-0 z-50 grid border-t border-border bg-background/95 backdrop-blur supports-[backdrop-filter]:bg-background/80 md:hidden",
        // Ячеек — видимые пункты и «Ещё»: у аптечного экземпляра пять.
        visible.length === 4 ? "grid-cols-5" : "grid-cols-4",
      )}
    >
      {visible.map((item) => {
        const active = pathname?.startsWith(item.href);
        const Icon = item.icon;
        return (
          <Link
            key={item.href}
            href={item.href}
            prefetch={false}
            className={cn(
              "flex min-h-16 min-w-0 flex-col items-center justify-center gap-0.5 px-0.5 py-2.5 text-[10px] transition-colors",
              active ? "text-primary font-semibold" : "text-muted-foreground",
            )}
            aria-current={active ? "page" : undefined}
          >
            <Icon className="h-5 w-5 shrink-0" aria-hidden="true" />
            <span className="max-w-full text-center leading-tight break-words">{t(item.key)}</span>
          </Link>
        );
      })}

      <DropdownMenu.Root>
        <DropdownMenu.Trigger asChild>
          <button
            type="button"
            className={cn(
              "flex min-h-16 min-w-0 flex-col items-center justify-center gap-0.5 px-1 py-2.5 text-[11px] transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring",
              moreActive ? "font-semibold text-primary" : "text-muted-foreground",
            )}
            aria-label={t("more")}
          >
            <MoreHorizontal className="h-5 w-5 shrink-0" aria-hidden="true" />
            <span className="leading-tight">{t("more")}</span>
          </button>
        </DropdownMenu.Trigger>
        <DropdownMenu.Portal>
          <DropdownMenu.Content
            side="top"
            align="end"
            sideOffset={8}
            collisionPadding={8}
            className="z-50 max-h-[70vh] w-64 overflow-y-auto rounded-lg border border-border bg-card p-1 shadow-lg"
          >
            {moreGroups.map((group, groupIndex) => (
              <div key={group.label}>
                {groupIndex > 0 && <DropdownMenu.Separator className="my-1 h-px bg-border" />}
                <DropdownMenu.Label className="px-2 py-1 text-xs font-medium text-muted-foreground">
                  {group.label}
                </DropdownMenu.Label>
                {group.items.map((item) => {
                  const Icon = item.icon;
                  const active = pathname?.startsWith(item.href);
                  return (
                    <DropdownMenu.Item key={item.href} asChild>
                      <Link
                        href={item.href}
                        prefetch={false}
                        className={cn(
                          "flex min-h-11 cursor-pointer items-center gap-3 rounded-md px-2 py-2 text-sm outline-none hover:bg-muted/50 focus-visible:bg-muted/50 focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring",
                          active ? "font-medium text-primary" : "text-foreground",
                        )}
                        aria-current={active ? "page" : undefined}
                      >
                        <Icon className="h-4 w-4 shrink-0" aria-hidden="true" />
                        <span>{item.label}</span>
                      </Link>
                    </DropdownMenu.Item>
                  );
                })}
              </div>
            ))}
          </DropdownMenu.Content>
        </DropdownMenu.Portal>
      </DropdownMenu.Root>
    </nav>
  );
}
