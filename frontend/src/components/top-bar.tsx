"use client";

// Меню экземпляра со своим видом (PROFILE.theme): панель во всю ширину сверху,
// на телефоне и планшете — вкладки снизу. Разделов мало, поэтому все на виду;
// страниц правки каталога здесь нет — каталог приходит зеркалом.
import * as DropdownMenu from "@radix-ui/react-dropdown-menu";
import {
  BarChart3,
  Bell,
  Globe,
  Home,
  ListTree,
  LogOut,
  MoreHorizontal,
  Settings,
  ShoppingBag,
} from "lucide-react";
import { useTranslations } from "next-intl";
import { LocaleSwitcher } from "@/components/locale-switcher";
import { Link, usePathname, useRouter } from "@/i18n/navigation";
import { api } from "@/lib/api";
import { CLIENT_SITE, siteTitle } from "@/lib/site-profile";
import { cn } from "@/lib/utils";

const SECTIONS = [
  { href: "/overview", key: "nav_home", icon: Home },
  { href: "/comparison", key: "nav_sites", icon: Globe },
  { href: "/wolt", key: "nav_wolt", icon: ShoppingBag },
  { href: "/alerts", key: "nav_signals", icon: Bell },
  { href: "/category-comparison", key: "nav_categories", icon: ListTree },
  { href: "/analytics", key: "nav_analytics", icon: BarChart3 },
] as const;

const TABS = SECTIONS.slice(0, 4);
const MORE = [...SECTIONS.slice(4), { href: "/settings", key: "nav_settings", icon: Settings }] as const;

function isActive(pathname: string | null, href: string): boolean {
  return pathname === href || !!pathname?.startsWith(`${href}/`);
}

function useLogout() {
  const router = useRouter();
  const tAuth = useTranslations("auth");
  return async () => {
    if (!confirm(tAuth("logout_confirm"))) return;
    await api.logout();
    router.push("/login");
  };
}

const ON_BAR_FOCUS =
  "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-primary-foreground";

export function TopBar() {
  const pathname = usePathname();
  const t = useTranslations("cabinet");
  const tAuth = useTranslations("auth");
  const logout = useLogout();
  const settingsActive = isActive(pathname, "/settings");

  return (
    <header className="sticky top-0 z-40 bg-primary text-primary-foreground">
      <div className="mx-auto flex h-14 w-full max-w-[1400px] items-stretch px-4 md:px-8">
        <Link
          href="/overview"
          prefetch={false}
          className={cn("mr-8 flex items-center text-xl font-bold", ON_BAR_FOCUS)}
        >
          {siteTitle(CLIENT_SITE)}
        </Link>

        <nav aria-label={t("nav_label")} className="hidden items-stretch lg:flex">
          {SECTIONS.map((item) => (
            <BarLink key={item.href} href={item.href} active={isActive(pathname, item.href)}>
              {t(item.key)}
            </BarLink>
          ))}
        </nav>

        <div className="ml-auto flex items-center">
          <LocaleSwitcher onBar />
          <div className="ml-3 hidden items-stretch self-stretch lg:flex">
            <BarLink href="/settings" active={settingsActive}>
              {t("nav_settings")}
            </BarLink>
            <button
              type="button"
              onClick={() => void logout()}
              className={cn(
                "px-3 text-sm text-primary-foreground/80 transition-colors hover:text-primary-foreground",
                ON_BAR_FOCUS,
              )}
            >
              {tAuth("logout")}
            </button>
          </div>
        </div>
      </div>
    </header>
  );
}

function BarLink({
  href,
  active,
  children,
}: {
  href: string;
  active: boolean;
  children: React.ReactNode;
}) {
  return (
    <Link
      href={href}
      prefetch={false}
      aria-current={active ? "page" : undefined}
      className={cn(
        "relative flex items-center whitespace-nowrap px-3 text-sm transition-colors",
        ON_BAR_FOCUS,
        active
          ? "font-semibold text-primary-foreground after:absolute after:inset-x-3 after:bottom-0 after:h-[3px] after:bg-primary-foreground"
          : "text-primary-foreground/80 hover:text-primary-foreground",
      )}
    >
      {children}
    </Link>
  );
}

const TAB_CLASS =
  "flex min-h-16 min-w-0 flex-col items-center justify-center gap-1 px-0.5 text-[11px] leading-tight transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring";

export function TopBarBottomNav() {
  const pathname = usePathname();
  const t = useTranslations("cabinet");
  const tNav = useTranslations("nav");
  const tAuth = useTranslations("auth");
  const logout = useLogout();
  const moreActive = MORE.some((item) => isActive(pathname, item.href));

  return (
    <nav
      aria-label={t("nav_label")}
      className="fixed inset-x-0 bottom-0 z-50 grid grid-cols-5 border-t border-border bg-card lg:hidden"
    >
      {TABS.map((item) => {
        const active = isActive(pathname, item.href);
        const Icon = item.icon;
        return (
          <Link
            key={item.href}
            href={item.href}
            prefetch={false}
            aria-current={active ? "page" : undefined}
            className={cn(TAB_CLASS, active ? "font-semibold text-primary" : "text-muted-foreground")}
          >
            <Icon className="h-5 w-5 shrink-0" aria-hidden="true" />
            {t(item.key)}
          </Link>
        );
      })}
      <DropdownMenu.Root>
        <DropdownMenu.Trigger asChild>
          <button
            type="button"
            className={cn(TAB_CLASS, moreActive ? "font-semibold text-primary" : "text-muted-foreground")}
          >
            <MoreHorizontal className="h-5 w-5 shrink-0" aria-hidden="true" />
            {tNav("more")}
          </button>
        </DropdownMenu.Trigger>
        <DropdownMenu.Portal>
          <DropdownMenu.Content
            side="top"
            align="end"
            sideOffset={8}
            collisionPadding={8}
            className="z-50 w-60 border border-border bg-card p-1 shadow-lg"
          >
            {MORE.map((item) => {
              const Icon = item.icon;
              const active = isActive(pathname, item.href);
              return (
                <DropdownMenu.Item key={item.href} asChild>
                  <Link
                    href={item.href}
                    prefetch={false}
                    aria-current={active ? "page" : undefined}
                    className={cn(
                      "flex min-h-11 items-center gap-3 px-3 text-sm outline-none data-[highlighted]:bg-secondary",
                      active && "font-semibold text-primary",
                    )}
                  >
                    <Icon className="h-4 w-4 shrink-0" aria-hidden="true" />
                    {t(item.key)}
                  </Link>
                </DropdownMenu.Item>
              );
            })}
            <DropdownMenu.Separator className="my-1 h-px bg-border" />
            <DropdownMenu.Item
              onSelect={() => void logout()}
              className="flex min-h-11 cursor-pointer items-center gap-3 px-3 text-sm outline-none data-[highlighted]:bg-secondary"
            >
              <LogOut className="h-4 w-4 shrink-0" aria-hidden="true" />
              {tAuth("logout")}
            </DropdownMenu.Item>
          </DropdownMenu.Content>
        </DropdownMenu.Portal>
      </DropdownMenu.Root>
    </nav>
  );
}
