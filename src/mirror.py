"""Зеркало каталога: экземпляр показывает собранное другим экземпляром.

Кабинет Avromed (``docs/AVROMED.md``) смотрит на те же три сайта и те же аптеки
Wolt, что аптечный экземпляр. Собирать их второй раз незачем: это вдвое больше
запросов к сайтам и второй платный прокси ради тех же цен. Поэтому каталог,
пары, цены и прогоны копируются из аптечной базы как есть, со своими номерами,
а всё, что принадлежит клиенту, — пользователи, получатели писем, сигналы,
закупочные цены, остатки, правила — у каждого экземпляра своё и сюда не
попадает.

Что нельзя ломать:

* **Читается только белый список** (``TABLES``): таблицы и колонки. Роль
  PostgreSQL, под которой живёт экземпляр, имеет в базе-источнике права ровно
  на него (``grants_sql``). Новую таблицу добавлять сюда осознанно: закупочные
  цены и учётные записи другого клиента здесь не появляются никогда.
* **Зеркало — один моментальный снимок и одна транзакция.** Источник читается
  в REPEATABLE READ, запись — вся или никакая: страница не увидит новые цены
  при старых парах.
* **Пока у источника идёт сбор, зеркало ждёт** следующего запуска: половина
  сбора — не каталог.
* **Опустевший источник не зеркалится**: меньше половины своих товаров — отказ.

Экземпляр сам ничего не собирает и каталог не правит: команды сбора и правки
закрыты в ``main.cli``, запросы — в ``api`` (``site_profile.is_mirrored``).
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from dataclasses import dataclass, field
from pathlib import Path

import structlog
from sqlalchemy import Connection, select, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool
from sqlalchemy.types import JSON

from src._time import utcnow
from src import site_profile, storage

log = structlog.get_logger()

SOURCE_ENV = "MIRROR_SOURCE_DATABASE_URL"
STATE_ENV = "MIRROR_STATE_FILE"
DEFAULT_STATE_FILE = "data/mirror_state.json"
# Источник, в котором осталось меньше этой доли прошлых товаров, не зеркалится.
MIN_SHARE_OF_CURRENT = 0.5
# Ночь сборов трёх сайтов — около часа. Прогон, который не закрыт дольше этого, —
# оборванный: зеркало стоит из-за него молча, поэтому команда отказывает, и юнит
# видно в `failed`.
STUCK_RUN_HOURS = 3
_LOCK_KEY = "price_monitor_catalogue_mirror"
# Сигналы, которые экземпляр считает сам по отзеркаленным сборам. Каналов нет:
# письма включают получателю отдельно, в настройках.
DEFAULT_ALERT_RULES: tuple[tuple[str, dict], ...] = (
    ("undercut_threshold", {"min_pct": 5.0}),
    ("price_raise_opportunity", {"min_pct": 5.0}),
    ("price_drop_pct", {"min_pct": 10.0}),
)
DEFAULT_ALERT_COOLDOWN_HOURS = 168


class MirrorError(RuntimeError):
    """Зеркало не обновлено; база экземпляра осталась прежней."""


@dataclass(frozen=True)
class MirroredTable:
    model: type[storage.Base]
    # Колонки, которые источник не отдаёт (и роль на них не имеет прав).
    withheld: frozenset[str] = frozenset()
    # Колонка уникального ключа, которую можно на время освободить: две строки
    # источника могли обменяться значениями между зеркалами.
    unique_text: str | None = None
    unique_scope: tuple[str, ...] = ()
    # Порядок вставки новых строк (SQL), если он важен.
    insert_order: str = "id"
    # Готовый запрос к источнику вместо «вся таблица»; `{columns}` — колонки.
    query: str | None = None

    @property
    def name(self) -> str:
        return self.model.__table__.name

    @property
    def columns(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.model.__table__.columns if c.name not in self.withheld)


# Наблюдений в источнике миллионы, а читают их в двух местах: покрытие
# последнего полного сбора сайта (`product_policy.full_catalog_trust_report`) и
# доверие цене сбора с изолированной частью каталога
# (`storage.trusted_snapshot_filter`). Копируется ровно это.
_OBSERVATIONS_QUERY = """
WITH full_runs AS (
    SELECT r.id, r.catalog_verified, s.site
    FROM runs r
    CROSS JOIN LATERAL unnest(string_to_array(r.full_catalog_sites, ',')) AS s(site)
    WHERE r.catalog_scope = 'full'
), latest AS (
    SELECT max(id) AS id FROM full_runs GROUP BY site
), partitions AS (
    SELECT DISTINCT id FROM full_runs WHERE NOT catalog_verified
), wanted AS (
    SELECT o.id FROM offer_observations o WHERE o.run_id IN (SELECT id FROM latest)
    UNION
    SELECT o.id
    FROM price_snapshots p
    JOIN offer_observations o
      ON o.product_id = p.product_id AND o.run_id IN (p.run_id, p.confirmed_run_id)
    WHERE o.identity_verified
      AND (p.run_id IN (SELECT id FROM partitions)
           OR p.confirmed_run_id IN (SELECT id FROM partitions))
)
SELECT {columns} FROM offer_observations WHERE id IN (SELECT id FROM wanted)
"""

# Родители раньше детей: так идёт вставка, удаление — в обратном порядке.
TABLES: tuple[MirroredTable, ...] = (
    MirroredTable(storage.Category, unique_text="key"),
    MirroredTable(
        storage.AloeCountryMapping, unique_text="country_id", unique_scope=("tenant_id",)
    ),
    MirroredTable(storage.Match),
    # Причина сбоя сбора — внутреннее дело источника.
    MirroredTable(
        storage.Run, withheld=frozenset({"error_message", "catalog_verification_reason"})
    ),
    MirroredTable(
        storage.Product,
        # Ручная категория — правка оператора источника, а не каталог.
        withheld=frozenset({"manual_category_key"}),
        unique_text="external_id",
        unique_scope=("site",),
        # Триггер миграции 0024 не пускает строку aloe под слагом, когда товар
        # этого слага уже записан под номером: слаги вставляются первыми.
        insert_order="(external_id ~ '^[0-9]+$'), id",
    ),
    MirroredTable(storage.PriceSnapshot),
    MirroredTable(storage.Promo),
    MirroredTable(storage.OfferObservation, query=_OBSERVATIONS_QUERY),
    MirroredTable(storage.WoltItem, unique_text="item_id", unique_scope=("venue",)),
    MirroredTable(storage.WoltPriceChange),
    MirroredTable(storage.WoltScrape, withheld=frozenset({"error"})),
)

# Отпечаток каталога: одинаковый у источника и зеркала — копировать нечего.
# `products.canonical_id` и свёртки строк в нём ради правок оператора, сделанных
# между сборами: пары, их названия и отметки, ярлыки категорий. Колонки названы
# поимённо: строка целиком требует прав на каждую колонку и зависит от их порядка.
_FINGERPRINT = text(
    """
    SELECT (SELECT max(id) FROM runs),
           (SELECT count(*) FROM runs WHERE finished_at IS NOT NULL),
           (SELECT max(finished_at) FROM runs),
           (SELECT max(id) FROM price_snapshots),
           (SELECT count(*) FROM products),
           (SELECT max(last_seen_at) FROM products),
           (SELECT sum(id::bigint * (canonical_id % 1000003 + 1)) FROM products
             WHERE canonical_id IS NOT NULL),
           (SELECT count(url_dead_at) FROM products),
           (SELECT count(*) FROM matches),
           (SELECT sum(hashtext(concat_ws('|', id, canonical_name, needs_review, is_manual))
                       ::bigint) FROM matches),
           (SELECT count(*) FROM categories),
           (SELECT sum(hashtext(concat_ws('|', id, key, label_ru, label_az, pharmonline_slug,
                                          aptekonline_slug, aloe_slug, is_active))
                       ::bigint) FROM categories),
           (SELECT max(id) FROM wolt_scrapes),
           (SELECT max(finished_at) FROM wolt_scrapes)
    """
)


@dataclass(frozen=True)
class MirrorResult:
    status: str  # synced / unchanged / source_busy
    # {таблица: (вставлено, изменено, удалено)} — только у synced.
    changes: dict[str, tuple[int, int, int]] = field(default_factory=dict)


def grants_sql(role: str) -> str:
    """Права роли экземпляра в базе-источнике: чтение колонок белого списка.

    Исполняет владелец таблиц источника (``mirror grants --apply`` в его
    окружении, зовёт infra/avromed/sync.sh). Сначала всё отзывается: колонка или
    таблица, ушедшая из списка, не должна остаться доступной. Отзывается у
    таблиц самого владельца: на чужих (ручные копии, заведённые postgres)
    команда упала бы, а прав на них он и не выдавал.
    """
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", role):
        raise ValueError("role must be a plain lowercase identifier")
    lines = [
        "DO $$ DECLARE item record; BEGIN",
        "  FOR item IN SELECT tablename FROM pg_tables",
        "      WHERE schemaname = 'public' AND tableowner = current_user LOOP",
        f"""    EXECUTE 'REVOKE ALL ON public.' || quote_ident(item.tablename)
      || ' FROM "{role}"';""",
        "  END LOOP;",
        "END $$;",
        f'GRANT USAGE ON SCHEMA public TO "{role}";',
    ]
    for table in TABLES:
        columns = ", ".join(f'"{column}"' for column in table.columns)
        lines.append(f'GRANT SELECT ({columns}) ON public."{table.name}" TO "{role}";')
    return "\n".join(["BEGIN;", *lines, "COMMIT;", ""])


def _engine(url: str):
    if not url.startswith("postgresql"):
        raise MirrorError("the mirror works between PostgreSQL databases only")
    return storage.create_engine_hiding_statement_data(url, future=True, poolclass=NullPool)


def apply_grants(url: str, role: str) -> None:
    """Исполнить `grants_sql` в базе-источнике от имени владельца её таблиц."""
    if not url:
        raise MirrorError("DATABASE_URL must be set")
    sql = grants_sql(role)
    engine = _engine(url)
    try:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            if not connection.scalar(
                text("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :role)"), {"role": role}
            ):
                raise MirrorError(f"role {role} does not exist")
            connection.exec_driver_sql(sql)
    finally:
        engine.dispose()


@contextmanager
def _source_connection(url: str) -> Iterator[Connection]:
    engine = _engine(url)
    try:
        with engine.connect().execution_options(
            isolation_level="REPEATABLE READ", postgresql_readonly=True
        ) as connection:
            yield connection
    finally:
        engine.dispose()


def _refuse_missing_columns(source: Connection) -> None:
    """Код ждёт колонку, которой у источника нет (или на неё нет прав)."""
    visible = {
        (row.table_name, row.column_name)
        for row in source.execute(
            text(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_schema = 'public'"
            )
        )
    }
    missing = [
        f"{table.name}.{column}"
        for table in TABLES
        for column in table.columns
        if (table.name, column) not in visible
    ]
    if missing:
        raise MirrorError(
            "the source does not show these columns (older schema, or the role lacks "
            f"rights — run `mirror grants`): {', '.join(missing[:10])}"
        )


def _copy_to_staging(source: Connection, target: Connection, table: MirroredTable) -> None:
    import psycopg

    columns = ", ".join(f'"{column}"' for column in table.columns)
    staging = f"mirror_{table.name}"
    target.execute(
        text(
            f'CREATE TEMP TABLE "{staging}" ON COMMIT DROP AS '
            f'SELECT {columns} FROM "{table.name}" WITH NO DATA'
        )
    )
    query = (table.query or f'SELECT {{columns}} FROM "{table.name}"').format(columns=columns)
    read = source.connection.driver_connection.cursor()
    write = target.connection.driver_connection.cursor()
    try:
        with (
            read.copy(f"COPY ({query}) TO STDOUT") as outgoing,
            write.copy(f'COPY "{staging}" ({columns}) FROM STDIN') as incoming,
        ):
            for block in outgoing:
                incoming.write(block)
    except psycopg.Error as exc:
        # Текст ошибки сервера цитирует строку таблицы; в журнал — класс и код.
        raise MirrorError(
            f"copying {table.name} failed: {type(exc).__name__} {exc.sqlstate or ''}".strip()
        ) from None
    finally:
        read.close()
        write.close()
    target.execute(text(f'CREATE INDEX ON "{staging}" (id)'))
    target.execute(text(f'ANALYZE "{staging}"'))


def _comparable(table: MirroredTable, alias: str) -> str:
    # У типа json нет сравнения на равенство.
    parts = []
    for column in table.columns:
        is_json = isinstance(table.model.__table__.columns[column].type, JSON)
        parts.append(f'{alias}."{column}"' + ("::text" if is_json else ""))
    return f"ROW({', '.join(parts)})"


def _upsert(target: Connection, table: MirroredTable) -> tuple[int, int]:
    staging = f"mirror_{table.name}"
    if table.unique_text:
        same = " AND ".join(
            f's."{column}" = t."{column}"' for column in (*table.unique_scope, table.unique_text)
        )
        target.execute(
            text(
                f'UPDATE "{table.name}" t SET "{table.unique_text}" = \'~\' || t.id '
                f'WHERE NOT EXISTS (SELECT 1 FROM "{staging}" s WHERE s.id = t.id AND {same})'
            )
        )
    assignments = ", ".join(f'"{c}" = s."{c}"' for c in table.columns if c != "id")
    changed = target.execute(
        text(
            f'UPDATE "{table.name}" t SET {assignments} FROM "{staging}" s '
            f"WHERE s.id = t.id AND {_comparable(table, 't')} IS DISTINCT FROM "
            f"{_comparable(table, 's')}"
        )
    ).rowcount
    columns = ", ".join(f'"{column}"' for column in table.columns)
    added = target.execute(
        text(
            f'INSERT INTO "{table.name}" ({columns}) SELECT {columns} FROM "{staging}" s '
            f'WHERE NOT EXISTS (SELECT 1 FROM "{table.name}" t WHERE t.id = s.id) '
            f"ORDER BY {table.insert_order}"
        )
    ).rowcount
    return added, changed


def _delete_gone(target: Connection, table: MirroredTable) -> int:
    return target.execute(
        text(
            f'DELETE FROM "{table.name}" t WHERE NOT EXISTS '
            f'(SELECT 1 FROM "mirror_{table.name}" s WHERE s.id = t.id)'
        )
    ).rowcount


def _report_lost_own_rows(target: Connection) -> None:
    """Пару распустил оператор источника — уходят и свои закупочные цены на ней.

    Переносить их не к чему: пары больше нет. Но молча это не проходит.
    """
    for model in (storage.SupplierPrice, storage.StockLevel):
        name = model.__table__.name
        # Привязка бывает к паре или к товару; пустая ссылка — не потеря.
        lost = target.scalar(
            text(
                f'SELECT count(*) FROM "{name}" own WHERE '
                "(own.canonical_id IS NOT NULL AND NOT EXISTS "
                "(SELECT 1 FROM mirror_matches s WHERE s.id = own.canonical_id)) OR "
                "(own.product_id IS NOT NULL AND NOT EXISTS "
                "(SELECT 1 FROM mirror_products s WHERE s.id = own.product_id))"
            )
        )
        if lost:
            log.warning("mirror_own_rows_lost", table=name, rows=lost)


def _refuse_hollow_source(source: Connection, target: Connection) -> None:
    count = text("SELECT count(*) FROM products")
    theirs, ours = source.scalar(count) or 0, target.scalar(count) or 0
    if theirs == 0 or theirs < ours * MIN_SHARE_OF_CURRENT:
        raise MirrorError(f"the source holds {theirs} products, this instance {ours}: not mirrored")


def sync(source_url: str, target_url: str, *, force: bool = False) -> MirrorResult:
    """Привести каталог экземпляра к каталогу источника. Одна транзакция."""
    target_engine = _engine(target_url)
    try:
        with _source_connection(source_url) as source, target_engine.begin() as target:
            where = text("SELECT current_database(), inet_server_port()")
            if tuple(source.execute(where).one()) == tuple(target.execute(where).one()):
                raise MirrorError("the source and this instance are the same database")
            if not target.scalar(
                text("SELECT pg_try_advisory_xact_lock(hashtext(:key))"), {"key": _LOCK_KEY}
            ):
                raise MirrorError("another mirror run is still going")
            _refuse_missing_columns(source)
            if source.scalar(text("SELECT EXISTS (SELECT 1 FROM runs WHERE finished_at IS NULL)")):
                log.info("mirror_source_busy")
                stuck = source.scalar(
                    text(
                        "SELECT min(id) FROM runs WHERE finished_at IS NULL AND started_at < :since"
                    ),
                    {"since": utcnow() - timedelta(hours=STUCK_RUN_HOURS)},
                )
                if stuck is not None:
                    raise MirrorError(
                        f"source run #{stuck} has not finished for over {STUCK_RUN_HOURS} hours: "
                        "nothing is mirrored until it is closed"
                    )
                return MirrorResult("source_busy")
            theirs = tuple(source.execute(_FINGERPRINT).one())
            if not force and theirs == tuple(target.execute(_FINGERPRINT).one()):
                log.info("mirror_unchanged")
                return MirrorResult("unchanged")
            _refuse_hollow_source(source, target)
            for table in TABLES:
                _copy_to_staging(source, target, table)
            written = {table.name: _upsert(target, table) for table in TABLES}
            _report_lost_own_rows(target)
            removed = {table.name: _delete_gone(target, table) for table in reversed(TABLES)}
    finally:
        target_engine.dispose()
    changes = {name: (*written[name], removed[name]) for name in written}
    log.info(
        "mirror_synced",
        **{name: "/".join(map(str, counts)) for name, counts in changes.items() if any(counts)},
    )
    return MirrorResult("synced", changes)


# ─── После зеркала: то, что экземпляр считает сам ───────────────────────────


def _state_file() -> Path:
    return Path(os.getenv(STATE_ENV) or DEFAULT_STATE_FILE)


def _last_published_run() -> int | None:
    try:
        return int(json.loads(_state_file().read_text(encoding="utf-8"))["published_run_id"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _remember_published_run(run_id: int) -> None:
    path = _state_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=path.name)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump({"published_run_id": run_id}, handle)
    os.replace(temporary, path)


def ensure_default_alert_rules(session: Session) -> int:
    """Правила сигналов нового экземпляра; уже настроенные не трогаются."""
    if session.scalar(select(storage.AlertRule.id).limit(1)) is not None:
        return 0
    for rule_type, params in DEFAULT_ALERT_RULES:
        session.add(
            storage.AlertRule(
                name=rule_type,
                rule_type=rule_type,
                params=params,
                channels=[],
                cooldown_hours=DEFAULT_ALERT_COOLDOWN_HOURS,
                is_active=True,
            )
        )
    session.commit()
    return len(DEFAULT_ALERT_RULES)


def publish(session: Session) -> dict[str, int]:
    """Сигналы и рекомендации глазами клиента экземпляра — по новым сборам.

    Отметка «до какого сбора посчитано» пишется последней: упавший расчёт
    повторит следующий запуск, даже если зеркалить уже нечего. Первый запуск
    считает один последний сбор, а не всю историю.
    """
    from src import alerts, roi

    eligible = sorted(storage.financially_eligible_run_ids(session))
    if not eligible:
        return {"runs": 0, "alerts": 0, "actions": 0}
    done = _last_published_run()
    fresh = eligible[-1:] if done is None else [run_id for run_id in eligible if run_id > done]
    if not fresh:
        return {"runs": 0, "alerts": 0, "actions": 0}
    ensure_default_alert_rules(session)
    fired = sum(len(alerts.evaluate_rules(session, run_id=run_id)) for run_id in fresh)
    actions = 0
    if roi.financial_inputs_are_fresh(session, tenant_id=1):
        counts = roi.refresh_all_cached_actions(session, run_id=fresh[-1])
        if any(count < 0 for count in counts.values()):
            raise MirrorError("recommendations were not recalculated (roi_actions_cache_failed)")
        actions = counts[site_profile.CLIENT_SITE]
    _remember_published_run(fresh[-1])
    log.info("mirror_published", runs=len(fresh), alerts=fired, actions=actions)
    return {"runs": len(fresh), "alerts": fired, "actions": actions}
