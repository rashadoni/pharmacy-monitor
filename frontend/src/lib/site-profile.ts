/**
 * Профиль экземпляра в интерфейсе: какие сайты он показывает и кто из них клиент.
 *
 * Зеркало `src/site_profile.py`. Один и тот же код обслуживает разных клиентов
 * отдельными экземплярами: у каждого своя сборка интерфейса, и профиль
 * вшивается в неё при сборке переменной `NEXT_PUBLIC_PM_PROFILE`. Без
 * переменной экземпляр аптечный — аптечная сборка её не задаёт, и для неё этот
 * модуль не меняет ничего.
 *
 * Модуль без импортов через `@/`: его читают и тесты vitest, у которых алиаса нет.
 */

export type SiteProfile = {
  name: string;
  /** Сайт клиента — первым: это порядок колонок сравнения. */
  sites: readonly string[];
  clientSite: string;
  /** Подпись сайта в меню и фильтрах — его адрес. */
  domains: Readonly<Record<string, string>>;
  /** Название магазина в тексте. */
  titles: Readonly<Record<string, string>>;
  appName: string;
  /** Файл окружения экземпляра на сервере — его называют подсказки настроек. */
  envFile: string;
  /**
   * Страницы, построенные на аптечной модели данных: связки категорий трёх
   * сайтов, закреплённые ссылки с колонкой на сайт, ручное сопоставление по
   * аптечным правилам. У другого профиля их нет в меню.
   */
  pharmacyPages: boolean;
  /** Страна производства — часть товара: значок страны у цены. Правило аптек. */
  drugCountry: boolean;
  /** Раздел «Аптеки на Wolt». */
  wolt: boolean;
  /**
   * На Wolt у клиента своя аптека: первая колонка раздела — она, а не цены его
   * сайта (`wolt_own_venue` в src/site_profile.py).
   */
  woltOwnVenue: boolean;
  /**
   * Каталог и пары приходят зеркалом другого экземпляра (`mirror_of`): править
   * их здесь нельзя, сервер отвечает отказом — кнопок правки на страницах нет.
   */
  catalogReadOnly: boolean;
  /** Экземпляр шлёт письма и алерты: без них настройки рассылки ничего не делают. */
  letters: boolean;
  /** Можно ли в настройках выбрать, чьими глазами показывать цены. */
  viewerSelectable: boolean;
  /**
   * Свой вид экземпляра: палитра и шрифт — `[data-theme]` в globals.css.
   * «avromed» — кабинет: меню верхней панелью. «graphite» — аптечный: боковое
   * меню, своя палитра, шрифт и вход. Пусто — общий вид. Какая главная и как
   * писать время — отдельные поля ниже, а не тема.
   */
  theme: "avromed" | "graphite" | null;
  /**
   * Главная: «position» — две площадки кабинета Avromed (components/position-home),
   * «scoreboard» — карточки по конкурентам аптечного (components/pharmacy-home),
   * «system» — прогоны и состояние системы.
   */
  home: "position" | "scoreboard" | "system";
  /**
   * Время на az словами («6 saat əvvəl»): Chromium az не знает и пишет «-6 h».
   * Поле не трогает запись чисел — у неё своё правило в lib/utils.ts.
   */
  azTimeWords: boolean;
};

export const PHARMACY: SiteProfile = {
  name: "pharmacy",
  sites: ["pharmonline", "aptekonline", "aloe"],
  clientSite: "pharmonline",
  domains: {
    pharmonline: "pharmonline.az",
    aptekonline: "aptekonline.az",
    aloe: "aloe.az",
  },
  titles: { pharmonline: "Pharmonline", aptekonline: "Aptekonline", aloe: "Aloe" },
  appName: "Pharmacy Monitor",
  envFile: "/etc/pharmacy-monitor/env",
  pharmacyPages: true,
  drugCountry: true,
  wolt: true,
  woltOwnVenue: false,
  catalogReadOnly: false,
  letters: true,
  viewerSelectable: false,
  theme: "graphite",
  home: "scoreboard",
  azTimeWords: true,
};

export const ELECTRONICS: SiteProfile = {
  name: "electronics",
  sites: ["kontakt", "irshad", "bakuelectronics"],
  clientSite: "kontakt",
  domains: {
    kontakt: "kontakt.az",
    irshad: "irshad.az",
    bakuelectronics: "bakuelectronics.az",
  },
  titles: { kontakt: "Kontakt Home", irshad: "Irshad", bakuelectronics: "Baku Electronics" },
  appName: "Price Monitor",
  envFile: "/etc/electro-monitor/env",
  pharmacyPages: false,
  drugCountry: false,
  wolt: false,
  woltOwnVenue: false,
  catalogReadOnly: false,
  letters: true,
  viewerSelectable: true,
  theme: null,
  home: "system",
  azTimeWords: false,
};

/** Кабинет партнёра Biznesdoktor: клиент Avromed, его сайт — aloe.az (docs/AVROMED.md). */
export const AVROMED: SiteProfile = {
  name: "avromed",
  sites: ["aloe", "pharmonline", "aptekonline"],
  clientSite: "aloe",
  domains: PHARMACY.domains,
  titles: { aloe: "Avromed", pharmonline: "Pharmonline", aptekonline: "Aptekonline" },
  appName: "Avromed Price Monitor",
  envFile: "/etc/avromed-monitor/env",
  pharmacyPages: false,
  drugCountry: true,
  wolt: true,
  woltOwnVenue: true,
  catalogReadOnly: true,
  letters: false,
  viewerSelectable: false,
  theme: "avromed",
  home: "position",
  azTimeWords: true,
};

const PROFILES: Readonly<Record<string, SiteProfile>> = {
  [PHARMACY.name]: PHARMACY,
  [ELECTRONICS.name]: ELECTRONICS,
  [AVROMED.name]: AVROMED,
};

/**
 * Профиль по значению переменной; пусто — аптечный, незнакомое имя — отказ.
 * Отказ, а не аптечный по умолчанию: сборка экземпляра электроники с опечаткой
 * в переменной показывала бы аптечные сайты поверх чужих данных.
 */
export function profileFromEnvironment(value: string | undefined): SiteProfile {
  const name = (value ?? "").trim().toLowerCase() || PHARMACY.name;
  const profile = PROFILES[name];
  if (!profile) {
    throw new Error(
      `NEXT_PUBLIC_PM_PROFILE=${JSON.stringify(name)} is not a known profile ` +
        `(known: ${Object.keys(PROFILES).sort().join(", ")})`,
    );
  }
  return profile;
}

export const PROFILE: SiteProfile = profileFromEnvironment(process.env.NEXT_PUBLIC_PM_PROFILE);

export const SITES: readonly string[] = PROFILE.sites;
export const CLIENT_SITE: string = PROFILE.clientSite;
export const COMPETITOR_SITES: readonly string[] = PROFILE.sites.filter(
  (site) => site !== PROFILE.clientSite,
);
export const IS_PHARMACY: boolean = PROFILE.name === PHARMACY.name;

export function isProfileSite(site: string, profile: SiteProfile = PROFILE): boolean {
  return profile.sites.includes(site);
}

/** Адрес сайта для меню и фильтров; незнакомый сайт подписывается своим именем. */
export function siteDomain(site: string, profile: SiteProfile = PROFILE): string {
  return profile.domains[site] ?? site;
}

/** Название магазина; незнакомый сайт подписывается своим именем. */
export function siteTitle(site: string, profile: SiteProfile = PROFILE): string {
  return profile.titles[site] ?? site;
}

type Messages = { [key: string]: string | Messages };

/**
 * Тексты интерфейса написаны для аптечного экземпляра и называют его сайты
 * прямо («pharmonline дешевле остальных на 5%»). Для другого профиля имена
 * заменяются по порядку сайтов: клиент на клиента, первый конкурент на первого.
 * `viewerSite` — «свой магазин» (lib/viewer-site.ts): тексты о клиенте называют
 * его, конкуренты — остальные сайты в порядке профиля. Аптечному профилю тексты
 * возвращаются как есть.
 */
export function messagesForProfile<T>(
  messages: T,
  profile: SiteProfile = PROFILE,
  viewerSite: string = profile.clientSite,
): T {
  if (profile.name === PHARMACY.name) return messages;

  const client = profile.sites.includes(viewerSite) ? viewerSite : profile.clientSite;
  const order = [client, ...profile.sites.filter((site) => site !== client)];
  // Порядок — порядок вариантов в выражении: адрес раньше имени
  // («pharmonline.az» не должен стать «Kontakt Home.az»).
  const replacements = new Map<string, string>([
    [PHARMACY.envFile, profile.envFile],
    [PHARMACY.appName, profile.appName],
  ]);
  const patterns = [escapeRegExp(PHARMACY.envFile), escapeRegExp(PHARMACY.appName)];
  PHARMACY.sites.forEach((pharmacySite, position) => {
    const site = order[position];
    if (!site) return;
    const domain = PHARMACY.domains[pharmacySite];
    replacements.set(domain, profile.domains[site]);
    replacements.set(pharmacySite, profile.titles[site]);
    patterns.push(escapeRegExp(domain), `\\b${escapeRegExp(pharmacySite)}\\b`);
  });
  // Одним проходом, а не заменами друг за другом: у профиля avromed сайты те же,
  // только в другом порядке, и вторая замена меняла бы то, что вписала первая.
  const names = new RegExp(patterns.join("|"), "gi");
  const lowered = new Map([...replacements].map(([from, to]) => [from.toLowerCase(), to]));

  const rewrite = (value: string | Messages): string | Messages => {
    if (typeof value === "string") {
      const named = value.replace(names, (found) => lowered.get(found.toLowerCase()) ?? found);
      // Значок-эмодзи в начале заголовка — приём аптечного интерфейса; у кабинета
      // со своей темой знаки рисованные или их нет вовсе.
      return profile.theme ? named.replace(LEADING_EMOJI, "") : named;
    }
    return Object.fromEntries(Object.entries(value).map(([key, inner]) => [key, rewrite(inner)]));
  };
  return rewrite(messages as unknown as Messages) as unknown as T;
}

const LEADING_EMOJI = /^\p{Extended_Pictographic}\uFE0F?\s+/u;

function escapeRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}
