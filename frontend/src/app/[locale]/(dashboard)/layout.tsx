import { redirect } from "next/navigation";
import { cookies } from "next/headers";
import { SideNav, BottomNav, MobileHeader } from "@/components/nav";
import { TopBar, TopBarBottomNav } from "@/components/top-bar";
import { NotificationsBanner } from "@/components/notifications-banner";
import { getTranslations } from "next-intl/server";
import { PROFILE } from "@/lib/site-profile";

/**
 * Protected layout: requires JWT cookie (`pm_session`). If absent → redirect to /login.
 * The actual JWT validation happens server-side in FastAPI on every API request;
 * this is just a UX shortcut.
 */
export default async function DashboardLayout({
  children,
  params,
}: {
  children: React.ReactNode;
  params: Promise<{ locale: string }>;
}) {
  const { locale } = await params;
  const t = await getTranslations({ locale, namespace: "common" });
  const cookieStore = await cookies();
  const session = cookieStore.get("pm_session");
  if (!session) {
    redirect("/login");
  }

  const skipLink = (
    <a
      href="#main-content"
      className="sr-only fixed left-3 top-3 z-[100] rounded-md bg-primary px-4 py-2 text-sm font-medium text-primary-foreground focus:not-sr-only"
    >
      {t("skip_to_content")}
    </a>
  );

  // Экземпляр со своим видом: меню — верхней панелью во всю ширину.
  if (PROFILE.theme === "avromed") {
    return (
      <div className="min-h-screen">
        {skipLink}
        <TopBar />
        <main id="main-content" className="pb-20 lg:pb-0" tabIndex={-1}>
          <div className="mx-auto w-full max-w-[1400px] px-4 py-6 md:px-8 md:py-8">
            {PROFILE.letters && <NotificationsBanner />}
            {children}
          </div>
        </main>
        <TopBarBottomNav />
      </div>
    );
  }

  return (
    // Полоса под меню во всю высоту: меню прилипает к верху окна, а у темы
    // graphite оно тёмное — без полосы под ним на длинной странице был бы просвет.
    <div className="flex min-h-screen md:bg-[linear-gradient(to_right,hsl(var(--sidebar))_14rem,transparent_14rem)]">
      {skipLink}
      <SideNav />
      <MobileHeader />
      <main id="main-content" className="min-w-0 flex-1 pb-16 pt-14 md:pb-0 md:pt-0" tabIndex={-1}>
        <div className="container py-4 md:py-8">
          {PROFILE.letters && <NotificationsBanner />}
          {children}
        </div>
      </main>
      <BottomNav />
    </div>
  );
}
