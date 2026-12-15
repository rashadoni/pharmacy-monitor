"use client";

import { useState } from "react";
import { useTranslations } from "next-intl";
import { useRouter } from "@/i18n/navigation";
import { Lock, User } from "lucide-react";
import { AuthFrame } from "@/components/auth-frame";
import { PROFILE } from "@/lib/site-profile";

export default function LoginPage() {
  const router = useRouter();
  const t = useTranslations("auth");
  const tCabinet = useTranslations("cabinet");
  const [login, setLogin] = useState("");
  const [password, setPassword] = useState("");
  const [status, setStatus] = useState<"idle" | "loading" | "error">("idle");
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  async function onSubmit(e: React.FormEvent) {
    e.preventDefault();
    setStatus("loading");
    setErrorMsg(null);
    try {
      const res = await fetch("/auth/login", {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ login, password }),
      });
      if (!res.ok) {
        const data = await res.json().catch(() => ({}));
        throw new Error(data?.detail || t("login_error"));
      }
      // Cookie set, redirect to overview
      router.push("/overview");
      router.refresh();
    } catch (err) {
      setStatus("error");
      setErrorMsg(err instanceof Error ? err.message : t("login_error"));
    }
  }

  return (
    <AuthFrame
      icon={Lock}
      // У экземпляров со своим видом название стоит над формой, заголовок —
      // сам вход: «Вход в кабинет» у Avromed, «Вход» у аптечного.
      title={
        PROFILE.theme === "avromed"
          ? tCabinet("login_title")
          : PROFILE.theme === "graphite"
            ? t("title")
            : PROFILE.appName
      }
      subtitle={t("password_subtitle")}
      footer={
        <p className="text-center text-xs text-muted-foreground mt-6">
          {PROFILE.appName} · Production
        </p>
      }
    >
      <form onSubmit={onSubmit} className="space-y-4">
        {/* Login */}
        <div>
          <label htmlFor="login" className="text-sm font-medium block mb-1.5">
            {t("login_label")}
          </label>
          <div className="relative">
            <User className="absolute left-3 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground pointer-events-none" />
            <input
              id="login"
              type="text"
              required
              autoFocus
              autoComplete="username"
              value={login}
              onChange={(e) => setLogin(e.target.value)}
              placeholder="email@example.com"
              disabled={status === "loading"}
              className="w-full rounded-lg border border-input bg-background pl-9 pr-3 py-2.5 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:border-transparent transition-shadow"
            />
          </div>
        </div>

        {/* Password */}
        <div>
          <label htmlFor="password" className="text-sm font-medium block mb-1.5">
            {t("password_label")}
          </label>
          <div className="relative">
            <Lock className="absolute left-3 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground pointer-events-none" />
            <input
              id="password"
              type="password"
              required
              autoComplete="current-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder="••••••••"
              disabled={status === "loading"}
              className="w-full rounded-lg border border-input bg-background pl-9 pr-3 py-2.5 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:border-transparent transition-shadow"
            />
          </div>
        </div>

        {/* Error */}
        {errorMsg && (
          <div
            role="alert"
            className="rounded-lg bg-destructive/10 border border-destructive/30 px-3 py-2 text-sm text-destructive flex items-start gap-2"
          >
            <span className="leading-tight">{errorMsg}</span>
          </div>
        )}

        {/* Submit */}
        <button
          type="submit"
          disabled={status === "loading" || !login || !password}
          className="w-full rounded-lg bg-primary px-4 py-2.5 text-sm font-medium text-primary-foreground hover:bg-primary/90 disabled:opacity-50 disabled:cursor-not-allowed transition-all duration-150 active:scale-[0.99] shadow-sm"
        >
          {status === "loading" ? t("login_loading") : t("login_submit")}
        </button>
      </form>
    </AuthFrame>
  );
}
