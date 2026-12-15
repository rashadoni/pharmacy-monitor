/**
 * Знак аптечного экземпляра (тема graphite): капсула под углом, половина медная.
 * Нарисован кодом, без файла картинки: цвета берёт из палитры меню. Им
 * пользуются и меню, и страница входа.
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
