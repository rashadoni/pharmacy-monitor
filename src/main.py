"""CLI и оркестрация ежедневного прогона.

Команды:
    pharmacy-monitor init-db
    pharmacy-monitor run [--dry-run] [--limit N] [--site S]
    pharmacy-monitor scrape [--site S]
    pharmacy-monitor report [--run-id N]
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import sys
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from src._time import utcnow
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import click
import structlog
import yaml
from dotenv import load_dotenv
from sqlalchemy import desc, func, inspect, select, text
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import NO_VALUE

load_dotenv(override=True)

from src import analyzer, matcher, notifier, reporter, site_profile, storage, watchlist  # noqa: E402
from src import pharmonline_identity_recovery as identity_recovery  # noqa: E402
from src import pharmonline_identity_resolution as identity_resolution  # noqa: E402
from src.run_lock import SCRAPE_ADVISORY_LOCK_KEY  # noqa: E402
from src.scrapers.ai_crawler import AI_CRAWLER_BY_SITE  # noqa: E402
from src.scrapers.aloe import AloeScraper  # noqa: E402
from src.scrapers.aptekonline import AptekonlineScraper  # noqa: E402
from src.scrapers.base import (  # noqa: E402
    BaseScraper,
    ScrapedProduct,
    ScrapeResult,
    SiteScrapeFatalError,
    fatal_proxy_reason,
    site_fatal_error_message,
    site_fatal_result,
)
from src.scrapers.pharmonline import PharmonlineScraper  # noqa: E402

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "categories.yaml"


class FullCatalogVerificationError(RuntimeError):
    """A nominal full scan did not prove complete item-level coverage."""


class PharmonlineLegacyIdentityBridgeError(RuntimeError):
    """The legacy HTML path could not prove DDP-compatible product identity."""


class PharmonlinePublicAPIIdentityError(RuntimeError):
    """The public API catalog disagrees with the trusted DDP identity map."""


class PharmonlinePublicAPIReconciliationError(RuntimeError):
    """A one-time legacy-to-public-API identity transition is not proven safe."""


_PHARMONLINE_LEGACY_ID_BRIDGE_ENV = "PHARMONLINE_LEGACY_ID_BRIDGE"
_PHARMONLINE_PUBLIC_API_ENV = "PHARMONLINE_PUBLIC_API"
_PHARMONLINE_PUBLIC_API_AUTONOMOUS_MARKER_ENV = (
    "PHARMONLINE_PUBLIC_API_AUTONOMOUS_MARKER"
)
_PHARMONLINE_PUBLIC_API_AUTONOMOUS_MARKER_DEFAULT = Path(
    "/opt/pharmacy-monitor/data/pharmonline-public-api-autonomous-v1"
)
_PHARMONLINE_PUBLIC_API_AUTONOMOUS_MARKER_CONTENT = (
    "pharmonline_public_api_autonomous_v1\n"
)
# Транспорты, которыми автономному прогону разрешено ходить. Список закрытый:
# см. _enable_pharmonline_public_api_autonomous_mode.
_PHARMONLINE_AUTONOMOUS_TRANSPORTS = frozenset({"decodo", "direct"})
_PHARMONLINE_METEOR_ID_RE = re.compile(r"^[A-Za-z0-9]{17}$")
_PHARMONLINE_DDP_AVAILABILITY_SOURCE = "pharmonline_ddp_total_count"
_PHARMONLINE_PUBLIC_API_MIN_TRUSTED_COVERAGE = 0.98
_PHARMONLINE_PUBLIC_API_RECONCILIATION_PROOF_VERSION = "url_continuity_v1"
_PHARMONLINE_PUBLIC_API_REBIND_PROOF_VERSION = "native_id_url_continuity_v1"
_PHARMONLINE_PUBLIC_API_REDIRECT_REBIND_PROOF_VERSION = "native_id_redirect_continuity_v1"
_PHARMONLINE_PUBLIC_API_ADMISSION_PROOF_VERSION = "public_api_identity_admission_v1"
_PHARMONLINE_PUBLIC_API_QUARANTINE_PROOF_VERSION = "legacy_self_redirect_identity_split_v1"
_PHARMONLINE_PUBLIC_API_QUARANTINE_KIND = "legacy_self_redirect"
_PHARMONLINE_PUBLIC_API_QUARANTINE_AVAILABILITY_SOURCE = "pharmonline_identity_quarantine"
_PHARMONLINE_PUBLIC_API_ADMISSION_KINDS = frozenset(
    {"existing_native_id", "new_public_product", "quarantined_public_product"}
)
# Транспорты, которыми ходит ручная сверка (workflow с двумя чтениями каталога).
_PHARMONLINE_PUBLIC_API_WORKFLOW_PROOF_TRANSPORTS = frozenset(
    {"crawlbase", "decodo", "scraperapi", "firecrawl"}
)
# Допуск, который плановый сбор записал сам, без ручной сверки. У него своя
# версия доказательства, чтобы такие строки журнала нельзя было спутать с
# ручными, и свои правила:
#   * только два класса — оба не требуют свидетельства со стороны сайта;
#     разведение (quarantined_public_product) остаётся за ручной сверкой;
#   * транспорт — те, которыми сбор ходит без присмотра: decodo и direct у
#     ночного таймера, direct и запасной firecrawl у еженедельного сбора из
#     Actions (список ручной сверки старше прямого транспорта и его не знает);
#   * preflight_run_ref — номер прогона (runs.id), а не прогона Actions;
#   * source_manifest_sha256 — хеш плана, который этот прогон применил
#     (манифеста исходников у планового сбора нет).
# Код, не знающий этой версии, считает такие допуски недействительными и
# отказывает — см. docs/RUNBOOK.md «Сбор pharmonline: новые товары допускаются
# сами…», абзац «Откат».
_PHARMONLINE_PUBLIC_API_SCHEDULED_ADMISSION_PROOF_VERSION = "public_api_scheduled_admission_v1"
_PHARMONLINE_PUBLIC_API_SCHEDULED_PROOF_TRANSPORTS = frozenset({"decodo", "direct", "firecrawl"})
_PHARMONLINE_PUBLIC_API_SCHEDULED_ADMISSION_KINDS = frozenset(
    {"existing_native_id", "new_public_product"}
)
# Версия доказательства → (допустимые транспорты, допустимые классы допуска).
# Единственное место, где записано, что какой версии можно: по нему проверяется
# и запись допуска, и каждая строка журнала при чтении.
_PHARMONLINE_PUBLIC_API_ADMISSION_RULES_BY_PROOF = {
    _PHARMONLINE_PUBLIC_API_ADMISSION_PROOF_VERSION: (
        _PHARMONLINE_PUBLIC_API_WORKFLOW_PROOF_TRANSPORTS,
        _PHARMONLINE_PUBLIC_API_ADMISSION_KINDS,
    ),
    _PHARMONLINE_PUBLIC_API_SCHEDULED_ADMISSION_PROOF_VERSION: (
        _PHARMONLINE_PUBLIC_API_SCHEDULED_PROOF_TRANSPORTS,
        _PHARMONLINE_PUBLIC_API_SCHEDULED_ADMISSION_KINDS,
    ),
}
# Потолок автодопуска за один прогон. Недельный приток новых товаров за
# июнь–сентябрь 2026 — от 6 до ~60 (при сборе раз в неделю это и есть размер
# одного допуска); 150 покрывает две пропущенные недели. Больше — уже не «появились
# новые товары», а всплеск: массовый импорт, смена идентификаторов на сайте или
# долгий простой сбора. Его разбирает человек ручной сверкой.
_PHARMONLINE_PUBLIC_API_SCHEDULED_ADMISSION_LIMIT = 150
# Может только снизить потолок; 0 выключает автодопуск целиком (сбор снова
# отказывает на первом же новом товаре, как до 2026-10-08).
_PHARMONLINE_PUBLIC_API_SCHEDULED_ADMISSION_LIMIT_ENV = (
    "PHARMONLINE_PUBLIC_API_SCHEDULED_ADMISSION_LIMIT"
)
# Разовый потолок для одного ручного запуска `run --site pharmonline --force
# --pharmonline-admission-limit N`: всплеск, который человек просмотрел и
# признал законным (сайт за день завёл больше товаров, чем допускает ночной
# сбор). Таймер этот флаг не передаёт; переменная окружения его не задаёт.
_PHARMONLINE_PUBLIC_API_ONE_RUN_ADMISSION_LIMIT_MAX = 500
_pharmonline_one_run_admission_limit: int | None = None
_PHARMONLINE_PUBLIC_API_PROOF_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
# One-time bootstrap floor for a catalog that has never been baselined.  It
# only has to be low enough to reject a truncated first read, so it must stay
# well below the smallest catalog the source plausibly publishes.  The former
# value (9500) was set within 0.7% of the then-current catalog and was pinning
# the effective floor above the fraction rule; ordinary source churn then took
# the catalog under it and deadlocked both the run and its recovery path.
_PHARMONLINE_PUBLIC_API_BOOTSTRAP_MIN_PRODUCTS = 9000
_PHARMONLINE_PUBLIC_API_BASELINE_FRACTION_PER_THOUSAND = 980


def _pharmonline_legacy_id_bridge_enabled() -> bool:
    """Whether a guarded URL→Meteor-ID bridge is explicitly requested.

    The legacy HTML source must never silently use URL slugs as persistent IDs.
    This opt-in is for the documented recovery path only; it validates every
    legacy card against an existing DDP product before any Products are saved.
    """
    return os.environ.get(_PHARMONLINE_LEGACY_ID_BRIDGE_ENV, "").strip().lower() in {
        "1",
        "true",
        "yes",
        "required",
    }


def _pharmonline_public_api_enabled() -> bool:
    """Whether guarded public-API recovery is explicitly enabled."""
    return os.environ.get(_PHARMONLINE_PUBLIC_API_ENV, "").strip().lower() in {
        "1",
        "true",
        "yes",
        "required",
    }


def _pharmonline_public_api_autonomous_marker_path() -> Path:
    """Return the explicit on-host marker used by the Pharmonline timer.

    The generic production systemd unit predates the public-API recovery and
    can only execute ``pharmacy-monitor run --site pharmonline``.  A marker
    written by the guarded activation workflow is therefore the narrow,
    auditable opt-in that redirects *that exact auto-mode, single-site run* to
    the verified public API.  It does not change ordinary multi-site or manual
    category runs.  Since 2026-10-14 the same marker keeps pharmonline out of
    those runs (`_sites_without_pharmonline_catalog_scan`); they still never
    enter public_api.
    """
    configured = os.environ.get(_PHARMONLINE_PUBLIC_API_AUTONOMOUS_MARKER_ENV, "").strip()
    return Path(configured) if configured else _PHARMONLINE_PUBLIC_API_AUTONOMOUS_MARKER_DEFAULT


def _pharmonline_public_api_autonomous_mode_requested(
    sites: list[str], mode: str
) -> bool:
    """Whether the protected production timer may enter public-API mode.

    A missing, unreadable, or malformed marker is fail-closed.  The exact
    content prevents an unrelated empty file from silently changing scraper
    identity semantics.
    """
    if mode != "auto" or sites != ["pharmonline"]:
        return False
    return _pharmonline_public_api_autonomous_marker_present()


def _pharmonline_public_api_autonomous_marker_present() -> bool:
    """Стоит ли на хосте маркер автономного режима — ровно с нужным содержимым.

    Одно условие на оба решения: по нему ночной `run --site pharmonline` уходит
    в public_api, и по нему же сбор каталога pharmonline не берёт
    (`_sites_without_pharmonline_catalog_scan`). Разойтись они не могут.
    """
    try:
        return (
            _pharmonline_public_api_autonomous_marker_path().read_text(encoding="utf-8")
            == _PHARMONLINE_PUBLIC_API_AUTONOMOUS_MARKER_CONTENT
        )
    except OSError:
        return False


# Пометка в заявке кнопки и строка вывода, когда pharmonline убран из сбора
# каталога. Заявку видит админ: /runs, а у неудавшегося сбора — и плашка на
# странице категорий.
_PHARMONLINE_LEFT_TO_PUBLIC_API_NOTE = (
    "pharmonline не собирался: на этом сервере его каталог собирает только "
    "маршрут public_api — проверенный публичный API с проверкой личностей и "
    "автодопуском (ночью — таймер, `run --site pharmonline`). Собрать вне "
    "расписания — RUNBOOK «Сбор pharmonline: новые товары допускаются сами…»."
)


def _sites_without_pharmonline_catalog_scan(
    session: Session,
    sites: list[str],
    *,
    sites_named: bool,
    category_id: int | None,
) -> tuple[list[str], str | None, str | None]:
    """Сбор каталога на хосте, где pharmonline живёт в public_api, — без pharmonline.

    Сбор каталога (`--mode category`; так зовёт `run` вотчер кнопки «Запустить
    scrape») берёт pharmonline сборщиком из env — на сервере это DDP — и пишет
    его каталог по категориям по ходу сбора, мимо проверки личностей и
    автодопуска. Наблюдения DDP проверка личностей потом считает доверенной
    историей, а полная попытка решает доверие к каталогу сайта. Поэтому на хосте
    с маркером сбор каталога pharmonline не собирает никогда:

      * сайты не названы (кнопка «все» или категория, `run --force`) — pharmonline
        убирается, остальные собираются, вызывающий получает пометку;
      * у выбранной категории маршрут есть только на pharmonline — отказ;
      * pharmonline назван явно (`--site pharmonline`, заявка с выбранными
        сайтами) — отказ: явную просьбу молча не урезаем.

    Возвращает (сайты прогона, причина отказа, пометка).
    """
    if "pharmonline" not in sites:
        return sites, None, None
    refusal_tail = (
        "на этом сервере каталог pharmonline собирает только маршрут public_api — "
        "проверенный публичный API с проверкой личностей и автодопуском (ночью — "
        "таймер, `run --site pharmonline`). Сбор каталога (--mode category, кнопка "
        "«Запустить scrape») шёл бы мимо них. "
        "Собрать pharmonline вне расписания — RUNBOOK «Сбор pharmonline: новые товары "
        "допускаются сами…»."
    )
    if sites_named:
        return sites, "pharmonline этим запуском не собирается: " + refusal_tail, None
    others = [s for s in sites if s != "pharmonline"]
    if category_id is None:
        return others, None, _PHARMONLINE_LEFT_TO_PUBLIC_API_NOTE
    if not watchlist.categories_for_site(session, "pharmonline", only_category_id=category_id):
        # У категории нет маршрута на pharmonline — терять нечего, и пометка
        # была бы шумом.
        return others, None, None
    if not any(
        watchlist.categories_for_site(session, s, only_category_id=category_id) for s in others
    ):
        return (
            sites,
            f"категория #{category_id} есть только у pharmonline, а " + refusal_tail,
            None,
        )
    return others, None, _PHARMONLINE_LEFT_TO_PUBLIC_API_NOTE


def _enable_pharmonline_public_api_autonomous_mode() -> None:
    """Set process-local, fail-closed settings for the verified source.

    This is called only after the exact marker/scope test above.  It wins over
    the legacy DDP values inherited from the old parameterized systemd unit,
    without modifying its root-owned EnvironmentFile.
    """
    os.environ[_PHARMONLINE_PUBLIC_API_ENV] = "required"
    # Транспорт выбирает оператор через EnvironmentFile, а не эта функция.
    # Здесь стояло жёсткое "decodo", и оно молча перетирало выставленный
    # оператором direct — прогон уходил в decodo-ветку и падал на
    # _require_decodo_pharmonline_site(), потому что pharmonline из
    # DECODO_SITES к тому моменту намеренно убрали.
    #
    # Список закрытый, и пустое или незнакомое значение роняет прогон: дефолт
    # самого скрейпера — платный crawlbase, и тихо уехать туда хуже, чем
    # остановиться. Смысл функции при этом сохранён: устаревший root-овый
    # EnvironmentFile по-прежнему не может увести прогон куда попало.
    transport = os.environ.get("PHARMONLINE_PUBLIC_API_TRANSPORT", "").strip().lower()
    if transport not in _PHARMONLINE_AUTONOMOUS_TRANSPORTS:
        raise click.ClickException(
            "PHARMONLINE_PUBLIC_API_TRANSPORT must be one of "
            + ", ".join(sorted(_PHARMONLINE_AUTONOMOUS_TRANSPORTS))
            + " for the autonomous Pharmonline run"
        )
    os.environ["PHARMONLINE_PUBLIC_API_TRANSPORT"] = transport
    if transport == "decodo":
        # Флаг читают только внутри decodo-ветки, но взведённым при direct его
        # оставлять нельзя: любой возврат в ту ветку снова упрётся в
        # DECODO_SITES, из которого pharmonline убран, и воспроизведёт ровно
        # это падение.
        os.environ["PHARMONLINE_DECODO_BACKCONNECT_STICKY"] = "1"
    os.environ["PHARMONLINE_PUBLIC_API_REQUIRE_CATALOG_BASELINE"] = "required"
    os.environ["PHARMONLINE_USE_DDP"] = "0"
    os.environ["AI_FALLBACK_ENABLED"] = "0"
    os.environ["SCRAPE_REPORT_EMAIL"] = "0"


def _canonical_pharmonline_product_url(raw_url: str | None) -> str | None:
    """Canonical URL key shared by the public API and trusted DDP history."""
    if not raw_url:
        return None
    parsed = urlsplit(raw_url.strip())
    host = parsed.netloc.lower().removeprefix("www.")
    path = unquote(parsed.path).strip().rstrip("/")
    for locale in ("az", "en", "ru"):
        prefix = f"/{locale}/product/"
        if path.startswith(prefix):
            path = "/product/" + path[len(prefix) :]
            break
    if host not in {"", "pharmonline.az"} or not path.startswith("/product/"):
        return None
    slug = path[len("/product/") :].strip("/")
    if not slug or "/" in slug:
        return None
    return f"https://pharmonline.az/product/{quote(slug, safe='-._~')}"


@dataclass(frozen=True)
class _PharmonlinePublicAPIReconciliationAction:
    """A fully prevalidated in-place legacy identity continuity transition."""

    product_id: int
    legacy_external_id: str
    public_api_external_id: str
    legacy_canonical_url: str
    public_api_canonical_url: str
    proof_version: str


@dataclass(frozen=True)
class _PharmonlinePublicAPIIdentityAdmissionAction:
    """A current public identity which is safe to admit without a rekey."""

    product_id: int | None
    admission_kind: str
    public_api_external_id: str
    public_api_canonical_url: str
    public_product: ScrapedProduct


@dataclass(frozen=True)
class _PharmonlinePublicAPIRedirectProof:
    """A strict live first-party redirect witness for one native-ID URL move."""

    product_id: int
    public_api_external_id: str
    legacy_canonical_url: str
    public_api_canonical_url: str


@dataclass(frozen=True)
class _PharmonlinePublicAPILegacySelfRedirectProof:
    """Two fresh direct legacy-self redirects that contradict URL continuity."""

    product_id: int
    public_api_external_id: str
    legacy_canonical_url: str
    public_api_canonical_url: str


@dataclass(frozen=True)
class _PharmonlinePublicAPIIdentityQuarantineAction:
    """A fail-closed identity split that never inherits legacy history."""

    legacy_product_id: int
    legacy_external_id: str
    legacy_canonical_url: str
    public_api_external_id: str
    public_api_canonical_url: str
    public_product: ScrapedProduct
    retirement_kind: str | None = None
    prior_admission_sha256: str | None = None
    # Set only when the action closes a pending isolation case: the digest of
    # the exact case state it was planned against (pharmonline_identity_resolution).
    conflict_evidence_sha256: str | None = None


def _pharmonline_product_name_signature(value: str | None) -> str:
    """Return a strict display-name signature without dropping SKU details."""
    if not value:
        return ""
    from src.normalize import strip_accents

    return re.sub(r"[^a-z0-9]+", "", strip_accents(value).lower())


def _pharmonline_native_url_rebind_is_proven(
    stored: storage.Product,
    public_product: ScrapedProduct,
) -> bool:
    """Require two independent product signals before accepting a URL change.

    A stable native ID alone does not prove that a product path was renamed
    rather than reassigned. The public source must additionally carry the same
    non-empty numeric barcode and an exact display-name signature that retains
    dosage and pack information. If either signal is absent or differs, the
    transition remains fail-closed for manual review.
    """
    barcode_evidence, name_evidence = _pharmonline_native_url_rebind_evidence(
        stored,
        public_product,
    )
    return barcode_evidence == "barcode_match" and name_evidence == "name_match"


def _pharmonline_native_url_rebind_evidence(
    stored: storage.Product,
    public_product: ScrapedProduct,
) -> tuple[str, str]:
    """Return controlled aggregate-only two-signal evidence categories."""
    stored_barcode = str(stored.barcode or "").strip()
    public_barcode = str(public_product.barcode or "").strip()
    if not stored_barcode.isdigit():
        barcode_evidence = "stored_barcode_missing"
    elif not public_barcode.isdigit():
        barcode_evidence = "public_barcode_missing"
    elif stored_barcode != public_barcode:
        barcode_evidence = "barcode_mismatch"
    else:
        barcode_evidence = "barcode_match"

    stored_name = _pharmonline_product_name_signature(stored.name)
    public_name = _pharmonline_product_name_signature(public_product.name)
    if not stored_name:
        name_evidence = "stored_name_missing"
    elif not public_name:
        name_evidence = "public_name_missing"
    elif stored_name != public_name:
        name_evidence = "name_mismatch"
    else:
        name_evidence = "name_match"
    return barcode_evidence, name_evidence


def _pharmonline_public_api_identity_tables_available(session: Session) -> bool:
    """Whether the original immutable public-API evidence ledgers exist."""
    # Inspect through the Session's live connection.  Inspecting the Engine
    # obtains a second connection; with SQLite's StaticPool used by tests that
    # is the same DBAPI connection and its cleanup can roll back the active
    # session transaction behind SQLAlchemy's identity map.
    tables = set(inspect(session.connection()).get_table_names())
    return {
        "pharmonline_public_api_identity_reconciliations",
        "pharmonline_public_api_identity_admissions",
        "pharmonline_public_api_catalog_baselines",
    }.issubset(tables)


def _pharmonline_public_api_recovery_tables_available(session: Session) -> bool:
    """Avoid applying a split before its immutable audit migration exists."""
    return _pharmonline_public_api_identity_tables_available(session) and (
        "pharmonline_public_api_identity_quarantines"
        in set(inspect(session.connection()).get_table_names())
    )


def _public_api_identity_records(
    results: list[ScrapeResult],
) -> dict[str, tuple[str, ScrapedProduct]]:
    """Validate the current first-party ID→canonical-URL sequence once."""
    from src.scrapers.pharmonline_public_api import PUBLIC_API_AVAILABILITY_SOURCE

    pharmonline_results = [result for result in results if result.site == "pharmonline"]
    unexpected_results = len(results) - len(pharmonline_results)
    unexpected_promos = sum(len(result.promos) for result in pharmonline_results)
    if len(pharmonline_results) != 1 or unexpected_results or unexpected_promos:
        raise PharmonlinePublicAPIIdentityError(
            "public Pharmonline API identity proof refused persistence: "
            f"pharmonline_results={len(pharmonline_results)}, "
            f"unexpected_results={unexpected_results}, "
            f"unexpected_promos={unexpected_promos}"
        )

    records: dict[str, tuple[str, ScrapedProduct]] = {}
    urls: set[str] = set()
    invalid_api = 0
    duplicate_api_ids = 0
    duplicate_api_urls = 0
    for product in pharmonline_results[0].products:
        external_id = str(product.external_id)
        canonical_url = _canonical_pharmonline_product_url(product.url)
        if (
            product.site != "pharmonline"
            or not product.identity_verified
            or _PHARMONLINE_METEOR_ID_RE.fullmatch(external_id) is None
            or canonical_url is None
            or product.availability_source != PUBLIC_API_AVAILABILITY_SOURCE
        ):
            invalid_api += 1
            continue
        if external_id in records:
            duplicate_api_ids += 1
            continue
        if canonical_url in urls:
            duplicate_api_urls += 1
            continue
        records[external_id] = (canonical_url, product)
        urls.add(canonical_url)

    if invalid_api or duplicate_api_ids or duplicate_api_urls or not records:
        raise PharmonlinePublicAPIIdentityError(
            "public Pharmonline API identity proof refused persistence: "
            f"api_ids={len(records)}, invalid_api={invalid_api}, "
            f"duplicate_api_ids={duplicate_api_ids}, "
            f"duplicate_api_urls={duplicate_api_urls}"
        )
    return records


def _pharmonline_public_api_catalog_fingerprint(
    results: list[ScrapeResult],
) -> str:
    """Return a non-reversible audit fingerprint for a verified API identity set."""
    records = _public_api_identity_records(results)
    payload = "\n".join(
        f"{external_id}\t{canonical_url}"
        for external_id, (canonical_url, _) in sorted(records.items())
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _trusted_ddp_products_by_id(
    session: Session,
    products: list[storage.Product],
    *,
    tenant_id: int,
    quarantined_product_ids: set[int] | frozenset[int] = frozenset(),
) -> tuple[dict[str, storage.Product], set[int], int, int]:
    """Build only the historic DDP-derived portion of the identity map.

    A valid quarantine deliberately preserves legacy DDP observations on the
    archived row, but those observations must never make the archived ID a
    current public identity again.  Invalid or missing ledgers are not
    excluded: they remain an ``invalid_trusted`` failure instead.
    """
    trusted_history_product_ids = set(
        session.scalars(
            select(storage.OfferObservation.product_id)
            .where(
                storage.OfferObservation.tenant_id == tenant_id,
                storage.OfferObservation.availability_source
                == _PHARMONLINE_DDP_AVAILABILITY_SOURCE,
            )
            .distinct()
        ).all()
    )
    trusted_by_id: dict[str, storage.Product] = {}
    invalid_trusted = 0
    duplicate_trusted_ids = 0
    for stored in products:
        if stored.id in quarantined_product_ids:
            continue
        if (
            stored.availability_source != _PHARMONLINE_DDP_AVAILABILITY_SOURCE
            and stored.id not in trusted_history_product_ids
        ):
            continue
        external_id = str(stored.external_id)
        canonical_url = _canonical_pharmonline_product_url(stored.url)
        if _PHARMONLINE_METEOR_ID_RE.fullmatch(external_id) is None or canonical_url is None:
            invalid_trusted += 1
            continue
        if external_id in trusted_by_id:
            duplicate_trusted_ids += 1
            continue
        trusted_by_id[external_id] = stored
    return trusted_by_id, trusted_history_product_ids, invalid_trusted, duplicate_trusted_ids


def _valid_pharmonline_public_api_reconciliations(
    session: Session,
    products: list[storage.Product],
    *,
    tenant_id: int,
) -> tuple[dict[str, storage.Product], int]:
    """Return only immutable records that still exactly match a live Product."""
    if not _pharmonline_public_api_identity_tables_available(session):
        return {}, 0

    products_by_id = {product.id: product for product in products}
    reconciled_by_id: dict[str, storage.Product] = {}
    conflicting_ids: set[str] = set()
    records = (
        session.query(storage.PharmonlinePublicAPIIdentityReconciliation)
        .filter(storage.PharmonlinePublicAPIIdentityReconciliation.tenant_id == tenant_id)
        .all()
    )
    for record in records:
        product = products_by_id.get(record.product_id)
        invalid_reason = _pharmonline_public_api_reconciliation_invalid_reason(
            record,
            product,
        )
        if invalid_reason is not None:
            continue
        public_external_id = str(record.public_api_external_id)
        previous = reconciled_by_id.get(public_external_id)
        if previous is not None and previous.id != product.id:
            conflicting_ids.add(public_external_id)
            continue
        reconciled_by_id[public_external_id] = product
    for external_id in conflicting_ids:
        reconciled_by_id.pop(external_id, None)
    return reconciled_by_id, len(conflicting_ids)


def _pharmonline_public_api_reconciliation_invalid_reason(
    record: storage.PharmonlinePublicAPIIdentityReconciliation,
    product: storage.Product | None,
) -> str | None:
    """Return a stable aggregate-safe reason when an audit record is unusable."""
    if product is None:
        return "product_missing"
    public_external_id = str(record.public_api_external_id)
    canonical_url = _canonical_pharmonline_product_url(record.public_api_canonical_url)
    legacy_url = _canonical_pharmonline_product_url(record.legacy_canonical_url)
    exact_url_rekey = (
        record.proof_version == _PHARMONLINE_PUBLIC_API_RECONCILIATION_PROOF_VERSION
        and canonical_url == legacy_url
        and _PHARMONLINE_METEOR_ID_RE.fullmatch(str(record.legacy_external_id)) is None
    )
    native_url_rebind = (
        record.proof_version
        in {
            _PHARMONLINE_PUBLIC_API_REBIND_PROOF_VERSION,
            _PHARMONLINE_PUBLIC_API_REDIRECT_REBIND_PROOF_VERSION,
        }
        and canonical_url != legacy_url
        and str(record.legacy_external_id) == public_external_id
    )
    if not (exact_url_rekey or native_url_rebind):
        return "proof_shape"
    if _PHARMONLINE_METEOR_ID_RE.fullmatch(public_external_id) is None:
        return "public_id"
    if canonical_url is None or legacy_url is None:
        return "canonical_url"
    if _PHARMONLINE_PUBLIC_API_PROOF_SHA_RE.fullmatch(record.source_manifest_sha256) is None:
        return "source_manifest"
    if _PHARMONLINE_PUBLIC_API_PROOF_SHA_RE.fullmatch(record.catalog_fingerprint_sha256) is None:
        return "catalog_fingerprint"
    if record.source_transport not in _PHARMONLINE_PUBLIC_API_WORKFLOW_PROOF_TRANSPORTS:
        return "transport"
    if re.fullmatch(r"[0-9]{1,20}", str(record.preflight_run_ref)) is None:
        return "preflight_run"
    if str(product.external_id) != public_external_id:
        return "product_id"
    if _canonical_pharmonline_product_url(product.url) != canonical_url:
        return "product_url"
    return None


def _valid_pharmonline_public_api_identity_admissions(
    session: Session,
    products: list[storage.Product],
    *,
    tenant_id: int,
    quarantined_replacement_product_ids: set[int] | frozenset[int] = frozenset(),
) -> tuple[dict[str, storage.Product], int]:
    """Return only immutable public-source admissions matching live Products."""
    if not _pharmonline_public_api_identity_tables_available(session):
        return {}, 0

    products_by_id = {product.id: product for product in products}
    admitted_by_id: dict[str, storage.Product] = {}
    conflicting_ids: set[str] = set()
    records = (
        session.query(storage.PharmonlinePublicAPIIdentityAdmission)
        .filter(storage.PharmonlinePublicAPIIdentityAdmission.tenant_id == tenant_id)
        .all()
    )
    for record in records:
        product = products_by_id.get(record.product_id)
        if _pharmonline_public_api_admission_invalid_reason(record, product) is not None:
            continue
        if (
            record.admission_kind == "quarantined_public_product"
            and record.product_id not in quarantined_replacement_product_ids
        ):
            continue
        public_external_id = str(record.public_api_external_id)
        previous = admitted_by_id.get(public_external_id)
        if previous is not None and previous.id != product.id:
            conflicting_ids.add(public_external_id)
            continue
        admitted_by_id[public_external_id] = product
    for external_id in conflicting_ids:
        admitted_by_id.pop(external_id, None)
    return admitted_by_id, len(conflicting_ids)


def _pharmonline_public_api_admission_invalid_reason(
    record: storage.PharmonlinePublicAPIIdentityAdmission,
    product: storage.Product | None,
) -> str | None:
    """Return an aggregate-safe reason when a public admission is unusable."""
    if product is None:
        return "product_missing"
    public_external_id = str(record.public_api_external_id)
    canonical_url = _canonical_pharmonline_product_url(record.public_api_canonical_url)
    if record.admission_kind not in _PHARMONLINE_PUBLIC_API_ADMISSION_KINDS:
        return "admission_kind"
    rules = _PHARMONLINE_PUBLIC_API_ADMISSION_RULES_BY_PROOF.get(record.proof_version)
    if rules is None:
        return "proof_version"
    allowed_transports, allowed_kinds = rules
    if record.admission_kind not in allowed_kinds:
        # Плановый сбор не разводит личности: строка «разведение + допуск
        # планового сбора» может появиться только мимо кода.
        return "admission_kind"
    if _PHARMONLINE_METEOR_ID_RE.fullmatch(public_external_id) is None:
        return "public_id"
    if canonical_url is None:
        return "canonical_url"
    if _PHARMONLINE_PUBLIC_API_PROOF_SHA_RE.fullmatch(record.source_manifest_sha256) is None:
        return "source_manifest"
    if _PHARMONLINE_PUBLIC_API_PROOF_SHA_RE.fullmatch(record.catalog_fingerprint_sha256) is None:
        return "catalog_fingerprint"
    if record.source_transport not in allowed_transports:
        return "transport"
    if re.fullmatch(r"[0-9]{1,20}", str(record.preflight_run_ref)) is None:
        return "preflight_run"
    if (
        product.tenant_id != record.tenant_id
        or product.site != "pharmonline"
        or str(product.external_id) != public_external_id
        or _canonical_pharmonline_product_url(product.url) != canonical_url
    ):
        return "product_identity"
    return None


def _pharmonline_public_api_quarantined_external_id(
    *,
    product_id: int,
    legacy_external_id: str,
) -> str:
    """Return a deterministic non-native ID for an archived legacy row.

    The source-wide unique key is ``(site, external_id)``.  A split therefore
    needs a stable archival value before a distinct current Product can take
    the native ID.  The original ID stays only in the immutable ledger; the
    digest avoids exposing it through a currently selectable Product key.
    """
    payload = f"pharmonline-public-api-quarantine-v1:{product_id}:{legacy_external_id}"
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:20]
    return f"pharmonline-quarantine-{product_id}-{digest}"


def _pharmonline_public_api_quarantine_invalid_reason(
    record: storage.PharmonlinePublicAPIIdentityQuarantine,
    legacy_product: storage.Product | None,
    replacement_product: storage.Product | None,
) -> str | None:
    """Return why an immutable quarantine record cannot exclude DDP history."""
    if legacy_product is None or replacement_product is None:
        return "product_missing"
    if legacy_product.id == replacement_product.id:
        return "same_product"
    legacy_external_id = str(record.legacy_external_id)
    public_external_id = str(record.public_api_external_id)
    legacy_url = _canonical_pharmonline_product_url(record.legacy_canonical_url)
    public_url = _canonical_pharmonline_product_url(record.public_api_canonical_url)
    if (
        record.quarantine_kind != _PHARMONLINE_PUBLIC_API_QUARANTINE_KIND
        or record.proof_version != _PHARMONLINE_PUBLIC_API_QUARANTINE_PROOF_VERSION
    ):
        return "proof_shape"
    if (
        _PHARMONLINE_METEOR_ID_RE.fullmatch(legacy_external_id) is None
        or legacy_external_id != public_external_id
    ):
        return "native_id"
    if legacy_url is None or public_url is None or legacy_url == public_url:
        return "canonical_url"
    if str(record.archived_external_id) != _pharmonline_public_api_quarantined_external_id(
        product_id=legacy_product.id,
        legacy_external_id=legacy_external_id,
    ):
        return "archived_id"
    if (
        _PHARMONLINE_PUBLIC_API_PROOF_SHA_RE.fullmatch(record.source_manifest_sha256) is None
        or _PHARMONLINE_PUBLIC_API_PROOF_SHA_RE.fullmatch(record.catalog_fingerprint_sha256)
        is None
    ):
        return "proof_hash"
    if record.source_transport != "decodo":
        return "transport"
    if re.fullmatch(r"[0-9]{1,20}", str(record.preflight_run_ref)) is None:
        return "preflight_run"
    if (
        legacy_product.tenant_id != record.tenant_id
        or replacement_product.tenant_id != record.tenant_id
        or legacy_product.site != "pharmonline"
        or replacement_product.site != "pharmonline"
    ):
        return "product_tenant"
    if (
        str(legacy_product.external_id) != str(record.archived_external_id)
        or _canonical_pharmonline_product_url(legacy_product.url) != legacy_url
        or legacy_product.offer_availability_status != "unknown"
        or legacy_product.offer_quantity is not None
        or legacy_product.availability_source
        != _PHARMONLINE_PUBLIC_API_QUARANTINE_AVAILABILITY_SOURCE
        or legacy_product.availability_run_id is not None
        or legacy_product.availability_observed_at is None
    ):
        return "legacy_state"
    if (
        str(replacement_product.external_id) != public_external_id
        or _canonical_pharmonline_product_url(replacement_product.url) != public_url
    ):
        return "replacement_state"
    return None


def _pharmonline_public_api_quarantine_admission_matches(
    record: storage.PharmonlinePublicAPIIdentityQuarantine,
    admission: storage.PharmonlinePublicAPIIdentityAdmission | None,
) -> bool:
    """Whether the replacement has the exact immutable split admission."""
    return bool(
        admission is not None
        and admission.tenant_id == record.tenant_id
        and admission.product_id == record.replacement_product_id
        and admission.admission_kind == "quarantined_public_product"
        and str(admission.public_api_external_id) == str(record.public_api_external_id)
        and _canonical_pharmonline_product_url(admission.public_api_canonical_url)
        == _canonical_pharmonline_product_url(record.public_api_canonical_url)
        and admission.proof_version == _PHARMONLINE_PUBLIC_API_ADMISSION_PROOF_VERSION
        and admission.source_manifest_sha256 == record.source_manifest_sha256
        and admission.catalog_fingerprint_sha256 == record.catalog_fingerprint_sha256
        and admission.source_transport == record.source_transport
        and admission.preflight_run_ref == record.preflight_run_ref
    )


def _valid_pharmonline_public_api_identity_quarantines(
    session: Session,
    products: list[storage.Product],
    *,
    tenant_id: int,
) -> tuple[set[int], set[int], int]:
    """Return legacy Product IDs excluded by unambiguous immutable splits.

    Every malformed or contradictory ledger row keeps recovery fail-closed.
    It must not silently hide historic DDP observations from the verifier.
    """
    if not _pharmonline_public_api_recovery_tables_available(session):
        return set(), set(), 0

    products_by_id = {product.id: product for product in products}
    records = (
        session.query(storage.PharmonlinePublicAPIIdentityQuarantine)
        .filter(storage.PharmonlinePublicAPIIdentityQuarantine.tenant_id == tenant_id)
        .all()
    )
    admissions_by_product_id: dict[int, list[storage.PharmonlinePublicAPIIdentityAdmission]] = {}
    for admission in (
        session.query(storage.PharmonlinePublicAPIIdentityAdmission)
        .filter(storage.PharmonlinePublicAPIIdentityAdmission.tenant_id == tenant_id)
        .all()
    ):
        admissions_by_product_id.setdefault(admission.product_id, []).append(admission)
    valid_records: list[storage.PharmonlinePublicAPIIdentityQuarantine] = []
    invalid_records = 0
    for record in records:
        if (
            _pharmonline_public_api_quarantine_invalid_reason(
                record,
                products_by_id.get(record.legacy_product_id),
                products_by_id.get(record.replacement_product_id),
            )
            is not None
        ):
            invalid_records += 1
            continue
        replacement_admissions = admissions_by_product_id.get(record.replacement_product_id, [])
        if len(replacement_admissions) != 1 or not _pharmonline_public_api_quarantine_admission_matches(
            record,
            replacement_admissions[0],
        ):
            invalid_records += 1
            continue
        valid_records.append(record)

    seen_legacy: dict[int, int] = {}
    seen_replacement: dict[int, int] = {}
    seen_public_id: dict[str, int] = {}
    conflicting_records: set[int] = set()
    for record in valid_records:
        for seen, key in (
            (seen_legacy, record.legacy_product_id),
            (seen_replacement, record.replacement_product_id),
            (seen_public_id, str(record.public_api_external_id)),
        ):
            previous = seen.get(key)
            if previous is None:
                seen[key] = record.id
            elif previous != record.id:
                conflicting_records.update({previous, record.id})

    quarantined_product_ids = {
        record.legacy_product_id
        for record in valid_records
        if record.id not in conflicting_records
    }
    quarantined_replacement_product_ids = {
        record.replacement_product_id
        for record in valid_records
        if record.id not in conflicting_records
    }
    return (
        quarantined_product_ids,
        quarantined_replacement_product_ids,
        invalid_records + len(conflicting_records),
    )


def _pharmonline_public_api_redirect_challenges(
    session: Session,
    results: list[ScrapeResult],
    *,
    tenant_id: int,
) -> tuple[_PharmonlinePublicAPIRedirectProof, ...]:
    """Find only strict native-ID URL moves that need live redirect evidence.

    The return value deliberately stays in-process.  It contains canonical
    URLs only long enough for the reconciliation script to request the old
    first-party path through Decodo; callers must never log or serialize it.
    """
    api_records = _public_api_identity_records(results)
    all_site_products = session.scalars(
        select(storage.Product).where(storage.Product.site == "pharmonline")
    ).all()
    all_by_external_id: dict[str, list[storage.Product]] = {}
    for product in all_site_products:
        all_by_external_id.setdefault(str(product.external_id), []).append(product)

    challenges: list[_PharmonlinePublicAPIRedirectProof] = []
    for external_id, (canonical_url, public_product) in api_records.items():
        global_rows = all_by_external_id.get(external_id, [])
        tenant_rows = [row for row in global_rows if row.tenant_id == tenant_id]
        if len(global_rows) != 1 or len(tenant_rows) != 1:
            continue
        current = tenant_rows[0]
        current_url = _canonical_pharmonline_product_url(current.url)
        if (
            current_url is None
            or current_url == canonical_url
            or _pharmonline_native_url_rebind_is_proven(current, public_product)
        ):
            continue
        challenges.append(
            _PharmonlinePublicAPIRedirectProof(
                product_id=current.id,
                public_api_external_id=external_id,
                legacy_canonical_url=current_url,
                public_api_canonical_url=canonical_url,
            )
        )
    return tuple(challenges)


def _pharmonline_public_api_prior_audit_product_ids(
    session: Session,
    *,
    tenant_id: int,
) -> set[int]:
    """Return raw audit-linked Product IDs that must never be split again.

    A second transition would turn an append-only proof chain into a mutable
    identity graph.  The plan treats even malformed historical records as a
    blocker; a human must resolve them before another identity operation.
    """
    tables = set(inspect(session.connection()).get_table_names())
    product_ids: set[int] = set()
    if "pharmonline_public_api_identity_reconciliations" in tables:
        product_ids.update(
            session.scalars(
                select(storage.PharmonlinePublicAPIIdentityReconciliation.product_id).where(
                    storage.PharmonlinePublicAPIIdentityReconciliation.tenant_id == tenant_id
                )
            ).all()
        )
    if "pharmonline_public_api_identity_admissions" in tables:
        product_ids.update(
            session.scalars(
                select(storage.PharmonlinePublicAPIIdentityAdmission.product_id).where(
                    storage.PharmonlinePublicAPIIdentityAdmission.tenant_id == tenant_id
                )
            ).all()
        )
    if "pharmonline_public_api_identity_quarantines" in tables:
        quarantine_rows = session.execute(
            select(
                storage.PharmonlinePublicAPIIdentityQuarantine.legacy_product_id,
                storage.PharmonlinePublicAPIIdentityQuarantine.replacement_product_id,
            ).where(storage.PharmonlinePublicAPIIdentityQuarantine.tenant_id == tenant_id)
        ).all()
        for legacy_product_id, replacement_product_id in quarantine_rows:
            product_ids.update({legacy_product_id, replacement_product_id})
    if identity_recovery.available(session):
        for old_id, new_id in session.execute(
            select(
                storage.PharmonlinePublicAPIIdentityRetirement.legacy_product_id,
                storage.PharmonlinePublicAPIIdentityRetirement.replacement_product_id,
            )
        ):
            product_ids.update({old_id, new_id})
    return product_ids


def _pharmonline_public_api_reconciliation_plan(
    session: Session,
    results: list[ScrapeResult],
    *,
    tenant_id: int,
    allow_identity_retirement: bool = False,
    lock_products: bool = False,
    redirect_proofs: tuple[_PharmonlinePublicAPIRedirectProof, ...] = (),
    legacy_self_redirect_proofs: tuple[_PharmonlinePublicAPILegacySelfRedirectProof, ...] = (),
) -> tuple[
    list[_PharmonlinePublicAPIReconciliationAction],
    list[_PharmonlinePublicAPIIdentityAdmissionAction],
    list[_PharmonlinePublicAPIIdentityQuarantineAction],
    dict[str, int],
]:
    """Classify every current public identity into a strict recovery class.

    The plan is deliberately exhaustive: every verified public API identity
    must be either already trusted DDP/audit lineage, an exact legacy rekey, a
    two-signal or first-party-permanent-redirect native URL rebind, a
    first-party legacy-self-redirect identity split, an exact existing-native
    attestation, or a genuinely new public product. Anything outside those
    classes stays fail-closed and no mutation is possible.
    """
    api_records = _public_api_identity_records(results)
    product_statement = select(storage.Product).where(storage.Product.site == "pharmonline")
    if lock_products:
        # Блокировка строк ничего не стоит, если сами строки взяты из памяти
        # сессии: объект, оставшийся от чтения без блокировки, отдал бы прежние
        # идентификатор и адрес. Перечитываем из базы.
        product_statement = product_statement.with_for_update().execution_options(
            populate_existing=True
        )
    all_site_products = session.scalars(product_statement).all()
    tenant_products = [product for product in all_site_products if product.tenant_id == tenant_id]
    retired_product_ids, recovered_by_id, retirement_conflicts = identity_recovery.valid_state(
        session,
        tenant_products,
        tenant_id=tenant_id,
    )

    all_by_external_id: dict[str, list[storage.Product]] = {}
    tenant_by_external_id: dict[str, list[storage.Product]] = {}
    all_by_url: dict[str, list[storage.Product]] = {}
    tenant_by_url: dict[str, list[storage.Product]] = {}
    for product in all_site_products:
        if product.id in retired_product_ids:
            continue
        external_id = str(product.external_id)
        all_by_external_id.setdefault(external_id, []).append(product)
        canonical_url = _canonical_pharmonline_product_url(product.url)
        if canonical_url is not None:
            all_by_url.setdefault(canonical_url, []).append(product)
        if product.tenant_id != tenant_id:
            continue
        tenant_by_external_id.setdefault(external_id, []).append(product)
        if canonical_url is not None:
            tenant_by_url.setdefault(canonical_url, []).append(product)

    (
        quarantined_legacy_product_ids,
        quarantined_replacement_product_ids,
        quarantine_conflicts,
    ) = _valid_pharmonline_public_api_identity_quarantines(
        session,
        tenant_products,
        tenant_id=tenant_id,
    )
    ddp_by_id, trusted_history_product_ids, _, _ = _trusted_ddp_products_by_id(
        session,
        tenant_products,
        tenant_id=tenant_id,
        quarantined_product_ids=quarantined_legacy_product_ids | retired_product_ids,
    )
    reconciled_by_id, reconciliation_conflicts = _valid_pharmonline_public_api_reconciliations(
        session,
        tenant_products,
        tenant_id=tenant_id,
    )
    admitted_by_id, admission_conflicts = _valid_pharmonline_public_api_identity_admissions(
        session,
        tenant_products,
        tenant_id=tenant_id,
        quarantined_replacement_product_ids=quarantined_replacement_product_ids,
    )
    trusted_by_id = dict(ddp_by_id)
    trusted_identity_conflicts = 0
    for evidence_by_id in (reconciled_by_id, admitted_by_id, recovered_by_id):
        for external_id, product in evidence_by_id.items():
            trusted = trusted_by_id.get(external_id)
            if trusted is None:
                trusted_by_id[external_id] = product
            elif trusted.id != product.id:
                trusted_identity_conflicts += 1

    redirect_proof_keys = {
        (
            proof.product_id,
            proof.public_api_external_id,
            proof.legacy_canonical_url,
            proof.public_api_canonical_url,
        )
        for proof in redirect_proofs
    }
    legacy_self_redirect_proof_keys = {
        (
            proof.product_id,
            proof.public_api_external_id,
            proof.legacy_canonical_url,
            proof.public_api_canonical_url,
        )
        for proof in legacy_self_redirect_proofs
    }
    prior_audit_product_ids = _pharmonline_public_api_prior_audit_product_ids(
        session,
        tenant_id=tenant_id,
    )
    # Pending isolation cases are closed only by an explicit reviewed decision
    # (retirement v1, a shadow archive or a v2 separation). Without the opt-in no other action
    # may touch them: an older plan is not a way to lift isolation.
    conflict_index = identity_resolution.plan_index(session, all_site_products)

    actions: list[_PharmonlinePublicAPIReconciliationAction] = []
    admissions: list[_PharmonlinePublicAPIIdentityAdmissionAction] = []
    quarantines: list[_PharmonlinePublicAPIIdentityQuarantineAction] = []
    metrics = {
        "api_identities": len(api_records),
        "retired_admitted_identities": len(retired_product_ids),
        "recovered_identities": len(recovered_by_id),
        "identity_retirements_ready": 0,
        "retirement_record_conflict": retirement_conflicts,
        "trusted_ddp_identities": len(ddp_by_id),
        "reconciled_identities": len(reconciled_by_id),
        "admitted_identities": len(admitted_by_id),
        "quarantined_legacy_identities": len(quarantined_legacy_product_ids),
        "quarantined_current_identities": len(quarantined_replacement_product_ids),
        "retired_ddp_identities": len(set(ddp_by_id) - set(api_records)),
        "already_trusted_identities": 0,
        "legacy_rekeys_ready": 0,
        "existing_native_admissions_ready": 0,
        "new_public_product_admissions_ready": 0,
        "target_id_cross_tenant": 0,
        "target_id_duplicate": 0,
        "legacy_url_ambiguous": 0,
        "legacy_url_cross_tenant": 0,
        "legacy_row_has_ddp_lineage": 0,
        "legacy_row_has_native_id": 0,
        "admission_url_cross_tenant": 0,
        "admission_url_conflict": 0,
        "native_id_url_rebind": 0,
        "native_id_url_rebind_ready": 0,
        "native_id_url_rebind_redirect_ready": 0,
        "identity_splits_ready": 0,
        "identity_split_prior_audit": 0,
        "native_id_url_rebind_unproven": 0,
        "native_id_url_rebind_barcode_match": 0,
        "native_id_url_rebind_stored_barcode_missing": 0,
        "native_id_url_rebind_public_barcode_missing": 0,
        "native_id_url_rebind_barcode_mismatch": 0,
        "native_id_url_rebind_name_match": 0,
        "native_id_url_rebind_stored_name_missing": 0,
        "native_id_url_rebind_public_name_missing": 0,
        "native_id_url_rebind_name_mismatch": 0,
        "reconciliation_record_conflict": reconciliation_conflicts,
        "admission_record_conflict": admission_conflicts,
        "quarantine_record_conflict": quarantine_conflicts,
        "trusted_identity_conflict": trusted_identity_conflicts,
        "identity_conflict_cases": conflict_index.pending_count(tenant_id),
        "identity_conflict_retirements_ready": 0,
        "identity_conflict_shadows_ready": 0,
        "identity_conflict_confirmations_ready": 0,
        "identity_conflict_separations_ready": 0,
        "identity_conflict_pending": 0,
        "identity_conflict_unresolved": 0,
        "identity_conflict_record_conflict": int(conflict_index.broken),
    }
    for external_id, (canonical_url, public_product) in api_records.items():
        if conflict_index.touching(external_id, canonical_url):
            if not allow_identity_retirement:
                metrics["identity_conflict_pending"] += 1
                continue
            resolution_action = identity_resolution.plan_action(
                session,
                conflict_index,
                external_id=external_id,
                url=canonical_url,
                public_product=public_product,
                api_records=api_records,
                all_site_products=all_site_products,
                retired_ids=retired_product_ids,
                trusted_by_id=trusted_by_id,
                trusted_history_product_ids=trusted_history_product_ids,
                tenant_id=tenant_id,
            )
            if resolution_action is None:
                metrics["identity_conflict_unresolved"] += 1
            elif resolution_action.retirement_kind == identity_resolution.SHADOW_KIND:
                quarantines.append(resolution_action)
                metrics["identity_conflict_shadows_ready"] += 1
            elif resolution_action.retirement_kind == identity_resolution.CONFIRM_KIND:
                quarantines.append(resolution_action)
                metrics["identity_conflict_confirmations_ready"] += 1
            elif resolution_action.retirement_kind in identity_resolution.SEPARATION_KINDS:
                # A separation is a retirement without a v1 ledger: it is
                # counted with retirements so the catalog baseline sums stay.
                quarantines.append(resolution_action)
                metrics["identity_retirements_ready"] += 1
                metrics["identity_conflict_separations_ready"] += 1
            else:
                quarantines.append(resolution_action)
                metrics["identity_retirements_ready"] += 1
                metrics["identity_conflict_retirements_ready"] += 1
            continue
        trusted = trusted_by_id.get(external_id)
        if trusted is not None and _canonical_pharmonline_product_url(trusted.url) == canonical_url:
            metrics["already_trusted_identities"] += 1
            continue

        global_rows = all_by_external_id.get(external_id, [])
        tenant_rows = tenant_by_external_id.get(external_id, [])
        if global_rows and not tenant_rows:
            metrics["target_id_cross_tenant"] += 1
            continue
        if len(global_rows) > 1 or len(tenant_rows) > 1:
            metrics["target_id_duplicate"] += 1
            continue
        if tenant_rows:
            current = tenant_rows[0]
            if _canonical_pharmonline_product_url(current.url) != canonical_url:
                metrics["native_id_url_rebind"] += 1
                barcode_evidence, name_evidence = _pharmonline_native_url_rebind_evidence(
                    current,
                    public_product,
                )
                metrics[f"native_id_url_rebind_{barcode_evidence}"] += 1
                metrics[f"native_id_url_rebind_{name_evidence}"] += 1
                current_url = _canonical_pharmonline_product_url(current.url)
                if current_url is None:
                    metrics["native_id_url_rebind_unproven"] += 1
                    continue
                if barcode_evidence == "barcode_match" and name_evidence == "name_match":
                    proof_version = _PHARMONLINE_PUBLIC_API_REBIND_PROOF_VERSION
                    metrics["native_id_url_rebind_ready"] += 1
                elif (
                    current.id,
                    external_id,
                    current_url,
                    canonical_url,
                ) in redirect_proof_keys:
                    proof_version = _PHARMONLINE_PUBLIC_API_REDIRECT_REBIND_PROOF_VERSION
                    metrics["native_id_url_rebind_redirect_ready"] += 1
                elif (
                    current.id,
                    external_id,
                    current_url,
                    canonical_url,
                ) in legacy_self_redirect_proof_keys:
                    if current.id in prior_audit_product_ids:
                        retirement = None
                        if allow_identity_retirement:
                            retirement = identity_recovery.candidate(
                                session,
                                current,
                                public_product,
                                api_records,
                                all_site_products,
                                tenant_id=tenant_id,
                                kind=identity_recovery.URL_CHANGED,
                            )
                        if retirement is not None:
                            quarantines.append(retirement)
                            metrics["identity_retirements_ready"] += 1
                            continue
                        metrics["identity_split_prior_audit"] += 1
                        metrics["native_id_url_rebind_unproven"] += 1
                        continue
                    quarantines.append(
                        _PharmonlinePublicAPIIdentityQuarantineAction(
                            legacy_product_id=current.id,
                            legacy_external_id=str(current.external_id),
                            legacy_canonical_url=current_url,
                            public_api_external_id=external_id,
                            public_api_canonical_url=canonical_url,
                            public_product=public_product,
                        )
                    )
                    metrics["identity_splits_ready"] += 1
                    continue
                else:
                    metrics["native_id_url_rebind_unproven"] += 1
                    continue
                actions.append(
                    _PharmonlinePublicAPIReconciliationAction(
                        product_id=current.id,
                        legacy_external_id=str(current.external_id),
                        public_api_external_id=external_id,
                        legacy_canonical_url=current_url,
                        public_api_canonical_url=canonical_url,
                        proof_version=proof_version,
                    )
                )
            else:
                foreign_url_rows = [
                    row for row in all_by_url.get(canonical_url, []) if row.tenant_id != tenant_id
                ]
                conflicting_url_rows = [
                    row
                    for row in tenant_by_url.get(canonical_url, [])
                    if row.id != current.id
                    and (
                        _PHARMONLINE_METEOR_ID_RE.fullmatch(str(row.external_id)) is not None
                        or row.id in trusted_history_product_ids
                    )
                ]
                if foreign_url_rows:
                    metrics["admission_url_cross_tenant"] += 1
                elif conflicting_url_rows:
                    metrics["admission_url_conflict"] += 1
                else:
                    admissions.append(
                        _PharmonlinePublicAPIIdentityAdmissionAction(
                            product_id=current.id,
                            admission_kind="existing_native_id",
                            public_api_external_id=external_id,
                            public_api_canonical_url=canonical_url,
                            public_product=public_product,
                        )
                    )
                    metrics["existing_native_admissions_ready"] += 1
            continue

        url_rows = tenant_by_url.get(canonical_url, [])
        if not url_rows:
            foreign_url_rows = [
                row for row in all_by_url.get(canonical_url, []) if row.tenant_id != tenant_id
            ]
            if foreign_url_rows:
                metrics["admission_url_cross_tenant"] += 1
            else:
                admissions.append(
                    _PharmonlinePublicAPIIdentityAdmissionAction(
                        product_id=None,
                        admission_kind="new_public_product",
                        public_api_external_id=external_id,
                        public_api_canonical_url=canonical_url,
                        public_product=public_product,
                    )
                )
                metrics["new_public_product_admissions_ready"] += 1
            continue
        if any(row.tenant_id != tenant_id for row in all_by_url.get(canonical_url, [])):
            metrics["legacy_url_cross_tenant"] += 1
            continue
        if len(url_rows) != 1:
            metrics["legacy_url_ambiguous"] += 1
            continue
        legacy = url_rows[0]
        legacy_external_id = str(legacy.external_id)
        if allow_identity_retirement and _PHARMONLINE_METEOR_ID_RE.fullmatch(legacy_external_id):
            retirement = identity_recovery.candidate(
                session,
                legacy,
                public_product,
                api_records,
                all_site_products,
                tenant_id=tenant_id,
                kind=identity_recovery.ID_REPLACED,
            )
            if retirement is not None:
                quarantines.append(retirement)
                metrics["identity_retirements_ready"] += 1
                continue
        if (
            legacy.availability_source == _PHARMONLINE_DDP_AVAILABILITY_SOURCE
            or legacy.id in trusted_history_product_ids
        ):
            metrics["legacy_row_has_ddp_lineage"] += 1
            continue
        if _PHARMONLINE_METEOR_ID_RE.fullmatch(legacy_external_id) is not None:
            metrics["legacy_row_has_native_id"] += 1
            continue
        actions.append(
            _PharmonlinePublicAPIReconciliationAction(
                product_id=legacy.id,
                legacy_external_id=legacy_external_id,
                public_api_external_id=external_id,
                legacy_canonical_url=canonical_url,
                public_api_canonical_url=canonical_url,
                proof_version=_PHARMONLINE_PUBLIC_API_RECONCILIATION_PROOF_VERSION,
            )
        )
        metrics["legacy_rekeys_ready"] += 1
    metrics["classified_identities"] = (
        metrics["already_trusted_identities"]
        + metrics["legacy_rekeys_ready"]
        + metrics["existing_native_admissions_ready"]
        + metrics["new_public_product_admissions_ready"]
        + metrics["native_id_url_rebind_ready"]
        + metrics["native_id_url_rebind_redirect_ready"]
        + metrics["identity_splits_ready"]
        + metrics["identity_retirements_ready"]
        + metrics["identity_conflict_shadows_ready"]
        + metrics["identity_conflict_confirmations_ready"]
    )
    metrics["unclassified_api_identities"] = max(
        0,
        metrics["api_identities"] - metrics["classified_identities"],
    )
    return actions, admissions, quarantines, metrics


def _pharmonline_public_api_reconciliation_plan_manifest_sha256(
    actions: list[_PharmonlinePublicAPIReconciliationAction],
    admissions: list[_PharmonlinePublicAPIIdentityAdmissionAction],
    quarantines: list[_PharmonlinePublicAPIIdentityQuarantineAction],
    metrics: dict[str, int],
) -> str:
    """Hash the exact private candidate classification without disclosing it."""
    lines = ["pharmonline_public_api_reconciliation_plan_v4"]
    lines.extend(
        "reconcile\t{product_id}\t{legacy_external_id}\t{public_api_external_id}\t"
        "{legacy_canonical_url}\t{public_api_canonical_url}\t{proof_version}".format(
            product_id=action.product_id,
            legacy_external_id=action.legacy_external_id,
            public_api_external_id=action.public_api_external_id,
            legacy_canonical_url=action.legacy_canonical_url,
            public_api_canonical_url=action.public_api_canonical_url,
            proof_version=action.proof_version,
        )
        for action in sorted(
            actions,
            key=lambda item: (
                item.public_api_external_id,
                item.product_id,
                item.proof_version,
            ),
        )
    )
    lines.extend(
        "quarantine\t{legacy_product_id}\t{legacy_external_id}\t"
        "{public_api_external_id}\t{legacy_canonical_url}\t{public_api_canonical_url}\t"
        "{retirement_kind}\t{prior_admission_sha256}{conflict}".format(
            retirement_kind=action.retirement_kind or "legacy_quarantine",
            prior_admission_sha256=action.prior_admission_sha256 or "none",
            legacy_product_id=action.legacy_product_id,
            legacy_external_id=action.legacy_external_id,
            public_api_external_id=action.public_api_external_id,
            legacy_canonical_url=action.legacy_canonical_url,
            public_api_canonical_url=action.public_api_canonical_url,
            # Absent for every action that closes no isolation case: their
            # lines stay as they were (the new metric keys still change the hash).
            conflict=(
                f"\tconflict\t{action.conflict_evidence_sha256}"
                if action.conflict_evidence_sha256
                else ""
            ),
        )
        for action in sorted(
            quarantines,
            key=lambda item: (item.public_api_external_id, item.legacy_product_id),
        )
    )
    lines.extend(
        "admission\t{product_id}\t{admission_kind}\t{public_api_external_id}\t"
        "{public_api_canonical_url}".format(
            product_id=action.product_id if action.product_id is not None else "new",
            admission_kind=action.admission_kind,
            public_api_external_id=action.public_api_external_id,
            public_api_canonical_url=action.public_api_canonical_url,
        )
        for action in sorted(
            admissions,
            key=lambda item: (
                item.public_api_external_id,
                item.product_id if item.product_id is not None else -1,
                item.admission_kind,
            ),
        )
    )
    lines.extend(f"metric\t{key}\t{value}" for key, value in sorted(metrics.items()))
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


_PHARMONLINE_PUBLIC_API_UNSAFE_PLAN_METRICS = (
    "target_id_cross_tenant",
    "target_id_duplicate",
    "legacy_url_ambiguous",
    "legacy_url_cross_tenant",
    "legacy_row_has_ddp_lineage",
    "legacy_row_has_native_id",
    "admission_url_cross_tenant",
    "admission_url_conflict",
    "native_id_url_rebind_unproven",
    "reconciliation_record_conflict",
    "admission_record_conflict",
    "quarantine_record_conflict",
    "retirement_record_conflict",
    "trusted_identity_conflict",
    "identity_split_prior_audit",
    "identity_conflict_pending",
    "identity_conflict_unresolved",
    "identity_conflict_record_conflict",
    "unclassified_api_identities",
)


def _pharmonline_public_api_reconciliation_is_safe(metrics: dict[str, int]) -> bool:
    """Whether an exhaustive plan has no unproven or cross-tenant case."""
    if metrics.get("classified_identities") != metrics.get("api_identities"):
        return False
    return not any(metrics[key] for key in _PHARMONLINE_PUBLIC_API_UNSAFE_PLAN_METRICS)


def _require_pharmonline_public_api_reconciliation_proof(
    *,
    source_manifest_sha256: str,
    catalog_fingerprint_sha256: str,
    source_transport: str,
    preflight_run_ref: str,
    allowed_transports: frozenset[str] = _PHARMONLINE_PUBLIC_API_WORKFLOW_PROOF_TRANSPORTS,
) -> None:
    """Validate non-secret, immutable evidence supplied by the gated workflow."""
    if (
        _PHARMONLINE_PUBLIC_API_PROOF_SHA_RE.fullmatch(source_manifest_sha256) is None
        or _PHARMONLINE_PUBLIC_API_PROOF_SHA_RE.fullmatch(catalog_fingerprint_sha256) is None
        or source_transport not in allowed_transports
        or re.fullmatch(r"[0-9]{1,20}", preflight_run_ref) is None
    ):
        raise PharmonlinePublicAPIReconciliationError(
            "public Pharmonline reconciliation requires valid immutable workflow evidence"
        )


def _apply_pharmonline_public_api_reconciliation(
    session: Session,
    results: list[ScrapeResult],
    *,
    tenant_id: int,
    allow_identity_retirement: bool = False,
    source_manifest_sha256: str,
    catalog_fingerprint_sha256: str,
    source_transport: str,
    preflight_run_ref: str,
    redirect_proofs: tuple[_PharmonlinePublicAPIRedirectProof, ...] = (),
    legacy_self_redirect_proofs: tuple[_PharmonlinePublicAPILegacySelfRedirectProof, ...] = (),
    expected_plan_manifest_sha256: str | None = None,
    admission_proof_version: str,
) -> dict[str, int]:
    """Apply only a completely prevalidated identity recovery batch.

    Call this inside an explicit transaction owned by the dedicated recovery
    script.  It never deletes Products; legacy rekeys preserve every linked
    record on the same primary key, and public genesis is allowed only where
    no Product identity exists in any tenant.

    ``admission_proof_version`` — версия доказательства, с которой пишутся
    допуски; умолчания нет намеренно: вызывающий обязан назвать, от чьего имени
    пишет. Плановый сбор передаёт свою
    (`_PHARMONLINE_PUBLIC_API_SCHEDULED_ADMISSION_PROOF_VERSION`), и тогда
    функция применяет только допуски двух простых классов: перекодировку,
    смену адреса и разведение она с этой версией не выполняет.
    """
    scheduled = admission_proof_version == _PHARMONLINE_PUBLIC_API_SCHEDULED_ADMISSION_PROOF_VERSION
    rules = _PHARMONLINE_PUBLIC_API_ADMISSION_RULES_BY_PROOF.get(admission_proof_version)
    if rules is None:
        raise PharmonlinePublicAPIReconciliationError(
            "public Pharmonline reconciliation admission proof version is invalid"
        )
    allowed_transports, allowed_kinds = rules
    _require_pharmonline_public_api_reconciliation_proof(
        source_manifest_sha256=source_manifest_sha256,
        catalog_fingerprint_sha256=catalog_fingerprint_sha256,
        source_transport=source_transport,
        preflight_run_ref=preflight_run_ref,
        allowed_transports=allowed_transports,
    )
    if not _pharmonline_public_api_recovery_tables_available(session):
        raise PharmonlinePublicAPIReconciliationError(
            "public Pharmonline reconciliation audit schema is not migrated"
        )
    if catalog_fingerprint_sha256 != _pharmonline_public_api_catalog_fingerprint(results):
        raise PharmonlinePublicAPIReconciliationError("catalog fingerprint differs from source")
    if allow_identity_retirement and not identity_recovery.available(session):
        raise PharmonlinePublicAPIReconciliationError("identity retirement schema is not migrated")
    if allow_identity_retirement and (scheduled or source_transport != "decodo"):
        raise PharmonlinePublicAPIReconciliationError(
            "identity retirement requires manual Decodo proof"
        )
    actions, admissions, quarantines, metrics = _pharmonline_public_api_reconciliation_plan(
        session,
        results,
        tenant_id=tenant_id,
        lock_products=True,
        allow_identity_retirement=allow_identity_retirement,
        redirect_proofs=redirect_proofs,
        legacy_self_redirect_proofs=legacy_self_redirect_proofs,
    )
    plan_manifest_sha256 = _pharmonline_public_api_reconciliation_plan_manifest_sha256(
        actions,
        admissions,
        quarantines,
        metrics,
    )
    retirements = [action for action in quarantines if action.retirement_kind is not None]
    if retirements and expected_plan_manifest_sha256 is None:
        raise PharmonlinePublicAPIReconciliationError(
            "identity retirement requires a reviewed plan"
        )
    if expected_plan_manifest_sha256 is not None:
        if _PHARMONLINE_PUBLIC_API_PROOF_SHA_RE.fullmatch(expected_plan_manifest_sha256) is None:
            raise PharmonlinePublicAPIReconciliationError(
                "public Pharmonline reconciliation requires a valid plan manifest hash"
            )
        if plan_manifest_sha256 != expected_plan_manifest_sha256:
            raise PharmonlinePublicAPIReconciliationError(
                "public Pharmonline reconciliation source plan differs from its read-only proof"
            )
    if not _pharmonline_public_api_reconciliation_is_safe(metrics):
        diagnostic_text = ", ".join(f"{key}={value}" for key, value in sorted(metrics.items()))
        raise PharmonlinePublicAPIReconciliationError(
            "public Pharmonline reconciliation refused persistence: " + diagnostic_text
        )
    if quarantines and source_transport != "decodo":
        raise PharmonlinePublicAPIReconciliationError(
            "public Pharmonline quarantine split requires the Decodo transport"
        )
    if scheduled and (
        actions
        or quarantines
        or any(action.admission_kind not in allowed_kinds for action in admissions)
    ):
        # Вторая линия: вызывающий уже отказал бы такому плану. Здесь проверка
        # стоит у самой записи, чтобы версия планового сбора не могла попасть
        # на перекодировку, смену адреса или разведение ни при каком вызове.
        raise PharmonlinePublicAPIReconciliationError(
            "public Pharmonline scheduled admission is limited to plain admissions"
        )

    if retirements:
        identity_recovery.apply_retirements(
            session,
            [
                action
                for action in retirements
                if action.retirement_kind not in identity_resolution.RESOLUTION_ONLY_KINDS
            ],
            results,
            tenant_id=tenant_id,
            source_manifest_sha256=source_manifest_sha256,
            catalog_fingerprint_sha256=catalog_fingerprint_sha256,
            source_transport=source_transport,
            preflight_run_ref=preflight_run_ref,
        )
        # Retirement and shadow archives that close isolation cases record
        # their decisions in the same transaction, after the separation exists.
        identity_resolution.apply_resolutions(
            session,
            retirements,
            tenant_id=tenant_id,
            source_manifest_sha256=source_manifest_sha256,
            catalog_fingerprint_sha256=catalog_fingerprint_sha256,
            source_transport=source_transport,
            preflight_run_ref=preflight_run_ref,
        )
    quarantines = [action for action in quarantines if action.retirement_kind is None]

    reconciliation_rows: list[dict[str, object]] = []
    for action in actions:
        product = session.get(storage.Product, action.product_id)
        if (
            product is None
            or product.tenant_id != tenant_id
            or product.site != "pharmonline"
            or str(product.external_id) != action.legacy_external_id
            or _canonical_pharmonline_product_url(product.url) != action.legacy_canonical_url
        ):
            raise PharmonlinePublicAPIReconciliationError(
                "public Pharmonline reconciliation state changed before apply"
            )
        product.external_id = action.public_api_external_id
        product.url = action.public_api_canonical_url
        reconciliation_rows.append(
            {
                "tenant_id": tenant_id,
                "product_id": product.id,
                "legacy_external_id": action.legacy_external_id,
                "public_api_external_id": action.public_api_external_id,
                "legacy_canonical_url": action.legacy_canonical_url,
                "public_api_canonical_url": action.public_api_canonical_url,
                "proof_version": action.proof_version,
                "source_manifest_sha256": source_manifest_sha256,
                "catalog_fingerprint_sha256": catalog_fingerprint_sha256,
                "source_transport": source_transport,
                "preflight_run_ref": preflight_run_ref,
            }
        )
    session.flush()
    if reconciliation_rows:
        session.execute(
            storage.PharmonlinePublicAPIIdentityReconciliation.__table__.insert(),
            reconciliation_rows,
        )
        session.flush()

    admission_rows: list[dict[str, object]] = []
    quarantine_rows: list[dict[str, object]] = []
    for action in quarantines:
        legacy_product = session.get(storage.Product, action.legacy_product_id)
        if (
            legacy_product is None
            or legacy_product.tenant_id != tenant_id
            or legacy_product.site != "pharmonline"
            or str(legacy_product.external_id) != action.legacy_external_id
            or _canonical_pharmonline_product_url(legacy_product.url) != action.legacy_canonical_url
            or _PHARMONLINE_METEOR_ID_RE.fullmatch(action.legacy_external_id) is None
            or action.legacy_external_id != action.public_api_external_id
            or _canonical_pharmonline_product_url(action.public_api_canonical_url) is None
            or action.legacy_canonical_url == action.public_api_canonical_url
            or str(action.public_product.external_id) != action.public_api_external_id
            or _canonical_pharmonline_product_url(action.public_product.url)
            != action.public_api_canonical_url
            or not action.public_product.identity_verified
        ):
            raise PharmonlinePublicAPIReconciliationError(
                "public Pharmonline quarantine split state changed before apply"
            )
        if legacy_product.id in _pharmonline_public_api_prior_audit_product_ids(
            session,
            tenant_id=tenant_id,
        ):
            raise PharmonlinePublicAPIReconciliationError(
                "public Pharmonline quarantine split cannot chain prior audit evidence"
            )

        all_site_products = session.scalars(
            select(storage.Product).where(storage.Product.site == "pharmonline")
        ).all()
        target_id_rows = [
            product
            for product in all_site_products
            if str(product.external_id) == action.public_api_external_id
        ]
        target_url_rows = [
            product
            for product in all_site_products
            if _canonical_pharmonline_product_url(product.url) == action.public_api_canonical_url
        ]
        archived_external_id = _pharmonline_public_api_quarantined_external_id(
            product_id=legacy_product.id,
            legacy_external_id=action.legacy_external_id,
        )
        if (
            len(archived_external_id) > 200
            or _PHARMONLINE_METEOR_ID_RE.fullmatch(archived_external_id) is not None
            or len(target_id_rows) != 1
            or target_id_rows[0].id != legacy_product.id
            or target_url_rows
            or any(
                str(product.external_id) == archived_external_id for product in all_site_products
            )
        ):
            raise PharmonlinePublicAPIReconciliationError(
                "public Pharmonline quarantine split identity is not globally unique"
            )

        # Keep the original Product primary key and every linked historical
        # record untouched.  Its archived non-native ID makes it impossible
        # for a later public-API run to mistake that history for the current
        # product, while the replacement begins with no inherited history.
        legacy_product.external_id = archived_external_id
        legacy_product.offer_availability_status = "unknown"
        legacy_product.offer_quantity = None
        legacy_product.availability_source = _PHARMONLINE_PUBLIC_API_QUARANTINE_AVAILABILITY_SOURCE
        legacy_product.availability_observed_at = utcnow()
        legacy_product.availability_run_id = None
        session.flush()

        replacement_product = _new_pharmonline_public_api_identity_product(
            action.public_product,
            tenant_id=tenant_id,
            canonical_url=action.public_api_canonical_url,
        )
        session.add(replacement_product)
        session.flush()
        admission_rows.append(
            {
                "tenant_id": tenant_id,
                "product_id": replacement_product.id,
                "admission_kind": "quarantined_public_product",
                "public_api_external_id": action.public_api_external_id,
                "public_api_canonical_url": action.public_api_canonical_url,
                "proof_version": _PHARMONLINE_PUBLIC_API_ADMISSION_PROOF_VERSION,
                "source_manifest_sha256": source_manifest_sha256,
                "catalog_fingerprint_sha256": catalog_fingerprint_sha256,
                "source_transport": source_transport,
                "preflight_run_ref": preflight_run_ref,
            }
        )
        quarantine_rows.append(
            {
                "tenant_id": tenant_id,
                "legacy_product_id": legacy_product.id,
                "replacement_product_id": replacement_product.id,
                "quarantine_kind": _PHARMONLINE_PUBLIC_API_QUARANTINE_KIND,
                "legacy_external_id": action.legacy_external_id,
                "archived_external_id": archived_external_id,
                "legacy_canonical_url": action.legacy_canonical_url,
                "public_api_external_id": action.public_api_external_id,
                "public_api_canonical_url": action.public_api_canonical_url,
                "proof_version": _PHARMONLINE_PUBLIC_API_QUARANTINE_PROOF_VERSION,
                "source_manifest_sha256": source_manifest_sha256,
                "catalog_fingerprint_sha256": catalog_fingerprint_sha256,
                "source_transport": source_transport,
                "preflight_run_ref": preflight_run_ref,
            }
        )

    # Занятые идентификаторы и адреса читаем один раз на пачку и дополняем
    # своими же вставками. Раньше каталог перечитывался на каждый новый товар —
    # десятки секунд под блокировкой строк на пачке в сотню. Писатель в этой
    # транзакции один (замок сбора, блокировка строк), а от чужой вставки с тем
    # же идентификатором защищает уникальный ключ (site, external_id).
    taken_ids: set[str] | None = None
    taken_urls: set[str] = set()
    for action in admissions:
        if action.admission_kind not in _PHARMONLINE_PUBLIC_API_ADMISSION_KINDS:
            raise PharmonlinePublicAPIReconciliationError(
                "public Pharmonline reconciliation admission kind is invalid"
            )
        if action.product_id is None:
            if taken_ids is None:
                site_rows = session.execute(
                    select(storage.Product.external_id, storage.Product.url).where(
                        storage.Product.site == "pharmonline"
                    )
                ).all()
                taken_ids = {str(external_id) for external_id, _ in site_rows}
                taken_urls = {
                    canonical_url
                    for _, url in site_rows
                    if (canonical_url := _canonical_pharmonline_product_url(url)) is not None
                }
            if (
                action.public_api_external_id in taken_ids
                or action.public_api_canonical_url in taken_urls
            ):
                raise PharmonlinePublicAPIReconciliationError(
                    "public Pharmonline genesis identity exists before apply"
                )
            product = _new_pharmonline_public_api_identity_product(
                action.public_product,
                tenant_id=tenant_id,
                canonical_url=action.public_api_canonical_url,
            )
            session.add(product)
            session.flush()
            taken_ids.add(action.public_api_external_id)
            taken_urls.add(action.public_api_canonical_url)
        else:
            product = session.get(storage.Product, action.product_id)
            if (
                product is None
                or product.tenant_id != tenant_id
                or product.site != "pharmonline"
                or str(product.external_id) != action.public_api_external_id
                or _canonical_pharmonline_product_url(product.url)
                != action.public_api_canonical_url
            ):
                raise PharmonlinePublicAPIReconciliationError(
                    "public Pharmonline admission state changed before apply"
                )
        admission_rows.append(
            {
                "tenant_id": tenant_id,
                "product_id": product.id,
                "admission_kind": action.admission_kind,
                "public_api_external_id": action.public_api_external_id,
                "public_api_canonical_url": action.public_api_canonical_url,
                "proof_version": admission_proof_version,
                "source_manifest_sha256": source_manifest_sha256,
                "catalog_fingerprint_sha256": catalog_fingerprint_sha256,
                "source_transport": source_transport,
                "preflight_run_ref": preflight_run_ref,
            }
        )
    if admission_rows:
        session.execute(
            storage.PharmonlinePublicAPIIdentityAdmission.__table__.insert(),
            admission_rows,
        )
        session.flush()
    if quarantine_rows:
        session.execute(
            storage.PharmonlinePublicAPIIdentityQuarantine.__table__.insert(),
            quarantine_rows,
        )
        session.flush()
    return metrics


def _new_pharmonline_public_api_identity_product(
    public_product: ScrapedProduct,
    *,
    tenant_id: int,
    canonical_url: str,
) -> storage.Product:
    """Build the minimal current-product row required by a genesis admission.

    The subsequent verified public API run remains the only step that writes
    offer observations and price snapshots.  This narrow constructor merely
    establishes the new identity needed for that run and does not relabel it
    as a DDP-derived product.
    """
    from src import brand_resolver
    from src.brand_catalog import extract_brand
    from src.normalize import extract_dosage, extract_pack_size, normalize_name

    name = public_product.name
    return storage.Product(
        tenant_id=tenant_id,
        site="pharmonline",
        external_id=public_product.external_id,
        url=canonical_url,
        name=name,
        name_normalized=normalize_name(name),
        brand=public_product.brand or extract_brand(name),
        brand_verified=brand_resolver.brand_from_pharmonline_slug(canonical_url),
        manufacturer=public_product.manufacturer,
        manufacturer_country_raw=public_product.manufacturer_country_raw,
        country_source=public_product.country_source,
        category=public_product.category,
        dosage=public_product.dosage or extract_dosage(name),
        pack_size=public_product.pack_size or extract_pack_size(name),
        image_url=public_product.image_url,
        description=public_product.description,
        barcode=public_product.barcode,
    )


def _ensure_pharmonline_public_api_catalog_baseline(
    session: Session,
    results: list[ScrapeResult],
    *,
    tenant_id: int,
    verified_identity_count: int,
    trusted_ddp_item_count: int,
    retired_ddp_item_count: int,
    reconciled_item_count: int,
    source_manifest_sha256: str,
    catalog_fingerprint_sha256: str,
    source_transport: str,
    preflight_run_ref: str,
) -> int:
    """Create a one-time conservative floor, never automatically lower it."""
    _require_pharmonline_public_api_reconciliation_proof(
        source_manifest_sha256=source_manifest_sha256,
        catalog_fingerprint_sha256=catalog_fingerprint_sha256,
        source_transport=source_transport,
        preflight_run_ref=preflight_run_ref,
    )
    if not _pharmonline_public_api_recovery_tables_available(session):
        raise PharmonlinePublicAPIReconciliationError(
            "public Pharmonline catalog baseline schema is not migrated"
        )
    catalog_item_count = len(_public_api_identity_records(results))
    baselines = (
        session.query(storage.PharmonlinePublicAPICatalogBaseline)
        .filter(storage.PharmonlinePublicAPICatalogBaseline.tenant_id == tenant_id)
        .all()
    )
    existing_floor = max(
        (baseline.minimum_catalog_item_count for baseline in baselines),
        default=0,
    )
    if existing_floor:
        if catalog_item_count < existing_floor:
            raise PharmonlinePublicAPIReconciliationError(
                "public Pharmonline catalog is below its immutable recovery floor"
            )
        return existing_floor
    if catalog_item_count < _PHARMONLINE_PUBLIC_API_BOOTSTRAP_MIN_PRODUCTS:
        raise PharmonlinePublicAPIReconciliationError(
            "public Pharmonline catalog is below the one-time bootstrap floor"
        )
    minimum_catalog_item_count = max(
        _PHARMONLINE_PUBLIC_API_BOOTSTRAP_MIN_PRODUCTS,
        (catalog_item_count * _PHARMONLINE_PUBLIC_API_BASELINE_FRACTION_PER_THOUSAND + 999) // 1000,
    )
    session.execute(
        storage.PharmonlinePublicAPICatalogBaseline.__table__.insert().values(
            tenant_id=tenant_id,
            catalog_item_count=catalog_item_count,
            minimum_catalog_item_count=minimum_catalog_item_count,
            verified_identity_count=verified_identity_count,
            trusted_ddp_item_count=trusted_ddp_item_count,
            retired_ddp_item_count=retired_ddp_item_count,
            reconciled_item_count=reconciled_item_count,
            proof_version=_PHARMONLINE_PUBLIC_API_RECONCILIATION_PROOF_VERSION,
            source_manifest_sha256=source_manifest_sha256,
            catalog_fingerprint_sha256=catalog_fingerprint_sha256,
            source_transport=source_transport,
            preflight_run_ref=preflight_run_ref,
        )
    )
    session.flush()
    return minimum_catalog_item_count


def _bridge_pharmonline_legacy_ids(
    session: Session,
    results: list[ScrapeResult],
    *,
    tenant_id: int,
) -> int:
    """Replace legacy slug IDs with the existing DDP Meteor ID, fail closed.

    This runs before `persist_results()` and only for explicitly enabled
    recovery jobs. Every Pharmonline card — including a 17-character value
    supplied by old markup — must resolve to exactly one already stored
    17-character DDP product for the same tenant and canonical public URL.
    The existing row must carry the DDP-specific availability source rather
    than merely look like a Meteor ID.
    A direct rendered Meteor ID must agree with that mapping; a temporary URL
    slug may be replaced only after the mapping is proven. This prevents a
    coincidentally 17-character slug or a mismatched direct ID from bypassing
    the guard. Unknown or ambiguous items abort the run before a
    Product/snapshot write can happen.
    """
    legacy_products: list[tuple[ScrapedProduct, str | None]] = []
    for result in results:
        if result.site != "pharmonline":
            continue
        for product in result.products:
            legacy_products.append((product, _canonical_pharmonline_product_url(product.url)))
    if not legacy_products:
        return 0

    ddp_ids_by_url: dict[str, set[str]] = {}
    existing = session.scalars(
        select(storage.Product).where(
            storage.Product.site == "pharmonline",
            storage.Product.tenant_id == tenant_id,
        )
    ).all()
    for product in existing:
        external_id = str(product.external_id)
        canonical_url = _canonical_pharmonline_product_url(product.url)
        if (
            canonical_url
            and _PHARMONLINE_METEOR_ID_RE.fullmatch(external_id)
            and product.availability_source == _PHARMONLINE_DDP_AVAILABILITY_SOURCE
        ):
            ddp_ids_by_url.setdefault(canonical_url, set()).add(external_id)

    unresolved: set[str] = set()
    ambiguous: set[str] = set()
    mismatched: set[str] = set()
    replacements: list[tuple[ScrapedProduct, str]] = []
    for product, canonical_url in legacy_products:
        candidate_ids = ddp_ids_by_url.get(canonical_url or "", set())
        if len(candidate_ids) == 1:
            candidate_id = next(iter(candidate_ids))
            if product.identity_verified and product.external_id != candidate_id:
                mismatched.add(canonical_url or "<invalid_product_url>")
            else:
                replacements.append((product, candidate_id))
        elif len(candidate_ids) == 0:
            unresolved.add(canonical_url or "<invalid_product_url>")
        else:
            ambiguous.add(canonical_url or "<invalid_product_url>")

    if unresolved or ambiguous or mismatched:
        raise PharmonlineLegacyIdentityBridgeError(
            "legacy Pharmonline identity bridge refused persistence: "
            f"unresolved_urls={len(unresolved)}, ambiguous_urls={len(ambiguous)}, "
            f"mismatched_ids={len(mismatched)}"
        )

    for product, external_id in replacements:
        product.external_id = external_id
    log.info(
        "pharmonline_legacy_identity_bridged",
        products=len(replacements),
        unique_urls=len({url for _, url in legacy_products if url}),
    )
    return len(replacements)


_ALOE_ADOPT_QUERY_CHUNK = 500
# Предохранитель в базе: его ставит миграция 0024_aloe_product_numbers. Он же
# включает правило «товар aloe узнаётся по номеру» (см. ниже).
ALOE_NUMBER_IDENTITY_TRIGGER = "products_aloe_number_identity"


def _aloe_number_identity_active(session: Session) -> bool:
    """Включено ли правило «товар aloe узнаётся по номеру на сайте».

    Включает его миграция `0024_aloe_product_numbers`, а не выкладка кода: пока
    в базе нет её предохранителя, товары aloe пишутся под слагом, как раньше.
    Так правило и защита от кода, который его не знает, появляются одновременно:
    сбор, попавший между копированием кода и миграцией, ничего не переводит, а
    `alembic downgrade` выключает правило без выкладки прежнего кода.

    В SQLite (разработка, тесты) предохранителя нет и правило действует всегда.
    """
    if session.get_bind().dialect.name != "postgresql":
        return True
    return bool(
        session.scalar(
            text(
                "select exists (select 1 from pg_trigger where tgname = :name"
                " and tgrelid = to_regclass('products') and not tgisinternal"
                # Отключённый триггер ничего не охраняет: правило выключено.
                " and tgenabled <> 'D')"
            ),
            {"name": ALOE_NUMBER_IDENTITY_TRIGGER},
        )
    )


def _aloe_products_under_slug(
    session: Session, products: list[ScrapedProduct]
) -> list[ScrapedProduct]:
    """Товары aloe в том виде, в каком их писал сборщик до перехода на номер.

    Идентификатор — первые сто знаков слага, адрес — со слагом; товар без слага
    не пишется. Из нескольких товаров одного слага остаётся тот, что стоит
    первым в последнем разделе, где слаг встретился: прежний сборщик писал по
    разделам, и строка оставалась за ним. Нужно, пока правило «по номеру» не
    включено миграцией.

    Если товары этих слагов уже записаны под номером, а строки под слагом у
    них нет, запись отказывает: правило выключено не откатом, а потерей
    предохранителя, и запись под слагом завела бы каталог второй раз.
    """
    from src.scrapers.aloe import aloe_slug_address, aloe_slug_from_url

    legacy_of = {
        id(scraped): aloe_slug_address(scraped.url)
        for scraped in products
        if scraped.site == "aloe" and scraped.identity_verified
    }
    holder: dict[str, tuple[str | None, str]] = {}
    for scraped in products:
        legacy = legacy_of.get(id(scraped))
        if legacy is None:
            continue
        held = holder.get(legacy[0])
        if held is None or held[0] != scraped.category:
            holder[legacy[0]] = (scraped.category, scraped.external_id)

    kept: list[ScrapedProduct] = []
    for scraped in products:
        if id(scraped) in legacy_of:
            legacy = legacy_of[id(scraped)]
            if legacy is None or holder[legacy[0]][1] != scraped.external_id:
                continue
            scraped = replace(scraped, external_id=legacy[0], url=legacy[1])
        kept.append(scraped)

    slug_of = {legacy[0]: aloe_slug_from_url(legacy[1]) for legacy in legacy_of.values() if legacy}
    if slug_of:
        numbered_slugs = {
            aloe_slug_from_url(url)
            for url in session.scalars(
                select(storage.Product.url).where(
                    storage.Product.site == "aloe", storage.Product.url.like("%/#%")
                )
            )
        }
        suspects = sorted(key for key, slug in slug_of.items() if slug in numbered_slugs)
        under_slug: set[str] = set()
        for start in range(0, len(suspects), _ALOE_ADOPT_QUERY_CHUNK):
            under_slug.update(
                session.scalars(
                    select(storage.Product.external_id).where(
                        storage.Product.site == "aloe",
                        storage.Product.external_id.in_(
                            suspects[start : start + _ALOE_ADOPT_QUERY_CHUNK]
                        ),
                    )
                )
            )
        orphaned = [key for key in suspects if key not in under_slug]
        if orphaned:
            raise RuntimeError(
                f"aloe: {len(orphaned)} товаров уже записаны под номером, а правило «по номеру» "
                f"выключено (нет триггера {ALOE_NUMBER_IDENTITY_TRIGGER}); запись под слагом "
                f"завела бы им вторые строки, например {orphaned[0]!r}. docs/RUNBOOK.md, "
                "«Идентификаторы aloe: номер товара»"
            )
    return kept


def _aloe_claim(
    row: storage.Product,
    scraped: ScrapedProduct,
    last_snapshot: storage.PriceSnapshot | None,
) -> tuple[bool, bool, bool, int] | None:
    """Насколько товар из сбора похож на записанный в строке; None — страна другая."""
    from src.product_policy import COUNTRY_RESOLVED, country_resolution

    code, status = country_resolution(scraped.manufacturer_country_raw)
    row_code = row.manufacturer_country_code
    # Страна, которую сбор уже видел у этой строки один раз и держит на
    # проверке, — не чужая: сайт мог поправить подпись у того же товара.
    if (
        status == COUNTRY_RESOLVED
        and row_code
        and code not in (row_code, row.country_candidate_code)
    ):
        return None
    brand = (scraped.brand or "").strip().casefold()
    return (
        bool(row_code) and code == row_code,
        bool(brand) and brand == (row.brand_verified or "").strip().casefold(),
        last_snapshot is not None
        and (last_snapshot.price, last_snapshot.discount_price)
        == (scraped.price, scraped.discount_price),
        # При прочих равных — меньший номер: его открывает адрес, записанный в строке.
        -int(scraped.external_id),
    )


def _aloe_claim_is_proven(
    row: storage.Product,
    claim: tuple[bool, bool, bool, int],
    last_snapshot: storage.PriceSnapshot | None,
) -> bool:
    """Можно ли отдать строку товару, не видя остальных товаров сайта.

    Частичный сбор не знает, есть ли у слага другие товары. Строку он отдаёт
    только товару, который в ней и записан: совпало всё, что строка о товаре
    знает, — страна, бренд и последняя цена. Чего в строке нет, то не
    проверяется; строка без страны, бренда и цены достаётся пришедшему.
    Одного совпадения мало: у двух товаров слага цена бывает одинаковой, а
    бренд — общим.
    """
    country_same, brand_same, price_same, _ = claim
    if row.manufacturer_country_code and not country_same:
        return False
    if (row.brand_verified or "").strip() and not brand_same:
        return False
    return last_snapshot is None or price_same


def _adopt_aloe_product_numbers(
    session: Session, products: list[ScrapedProduct], *, whole_catalog: bool
) -> set[str]:
    """Строке aloe, записанной под слагом, дать номер товара на сайте — на месте.

    До 2026-10-08 товар aloe искался по слагу, а слаг сайт сам даёт нескольким
    товарам: они записывались одной строкой. Теперь идентификатор — номер
    товара (см. шапку `src/scrapers/aloe.py`). Товар, записанный по-старому, по
    номеру не находится: без этого шага каждый товар aloe получил бы вторую
    строку, а первая осталась бы с историей цен и местом в кластере.

    Строку под слагом получает один товар. Кому она достаётся, решается по всем
    товарам слага сразу, поэтому решает только полный сбор сайта
    (`whole_catalog`): тому, чью страну строка носит; при равенстве — чей бренд
    в ней записан; затем чья цена записана в ней последней; затем товару с
    меньшим номером. Товар другой страны строку не получает никогда: страна —
    часть того, какой это товар. Остальные товары слага получают свои строки.

    Частичный сбор (тик, раздел, страница товара) остальных товаров слага не
    видит. Он переводит строку, только когда пришедший товар в ней и записан
    (`_aloe_claim_is_proven`); иначе, пока строка под слагом свободна, товар в
    этом сборе не пишется вовсе и ждёт полного сбора — вторая строка для него
    была бы хуже пропущенного тика. Номера таких товаров функция возвращает.

    Шаг стоит в записи сбора, а не в миграции: номер товара знает только сбор.
    Сборы идут по одному (замок сбора). Вызывается из `persist_results` один
    раз на вызов, до разбивки на пачки; чтобы в полном сборе это был один раз
    на сайт, `run` пишет товары aloe в конце сбора, а не по разделам.

    Код без этой правки строку под номером не найдёт и попробует завести товару
    вторую — под слагом; на PostgreSQL такую вставку отвергает предохранитель
    миграции 0024. Откат — docs/RUNBOOK.md, «Идентификаторы aloe: номер товара».
    """
    numbered: dict[str, ScrapedProduct] = {}
    for scraped in products:
        # Номер прочитан у сайта, а не выведен из названия или адреса.
        if scraped.site == "aloe" and scraped.identity_verified:
            numbered.setdefault(scraped.external_id, scraped)
    if not numbered:
        return set()
    # Только теперь: запись сбора другого сайта не должна зависеть от модуля aloe.
    from src.scrapers.aloe import aloe_legacy_external_ids, aloe_slug_from_url

    def chunks(values: set[str] | dict[str, ScrapedProduct]) -> list[list[str]]:
        ordered = sorted(values)
        return [
            ordered[start : start + _ALOE_ADOPT_QUERY_CHUNK]
            for start in range(0, len(ordered), _ALOE_ADOPT_QUERY_CHUNK)
        ]

    known: set[str] = set()
    for chunk in chunks(numbered):
        known.update(
            session.scalars(
                select(storage.Product.external_id).where(
                    storage.Product.site == "aloe", storage.Product.external_id.in_(chunk)
                )
            )
        )
    claimants: dict[str, list[ScrapedProduct]] = {}
    for number, scraped in numbered.items():
        slug = aloe_slug_from_url(scraped.url)
        if number not in known and slug:
            claimants.setdefault(slug, []).append(scraped)
    if not claimants:
        return set()

    rows_by_slug: dict[str, list[storage.Product]] = {}
    for chunk in chunks({key for slug in claimants for key in aloe_legacy_external_ids(slug)}):
        for row in session.scalars(
            select(storage.Product).where(
                storage.Product.site == "aloe", storage.Product.external_id.in_(chunk)
            )
        ):
            # Обрезок слага общий у товаров с общим началом длинного названия:
            # строка принадлежит тому слагу, чей адрес в ней записан.
            slug = aloe_slug_from_url(row.url)
            if slug in claimants:
                rows_by_slug.setdefault(slug, []).append(row)

    # Цена нужна, когда претендентов несколько, а частичному сбору — всегда.
    priced = [
        row.id
        for slug, rows in rows_by_slug.items()
        if not whole_catalog or len(claimants[slug]) > 1
        for row in rows
    ]
    last_snapshots = storage.latest_snapshots_per_product(session, priced) if priced else {}

    adopted = other_country = 0
    deferred: set[str] = set()
    for slug, rows in rows_by_slug.items():
        free = list(claimants[slug])
        unproven: set[str] = set()
        taken = 0
        # Сначала строка, которую сбор видел последней.
        for row in sorted(rows, key=lambda r: (r.last_seen_at, r.id), reverse=True):
            if not free:
                break
            last = last_snapshots.get(row.id)
            claims = {
                scraped.external_id: claim
                for scraped in free
                if (claim := _aloe_claim(row, scraped, last)) is not None
            }
            if not claims:
                other_country += 1
                continue
            if not whole_catalog:
                proven = {
                    number: claim
                    for number, claim in claims.items()
                    if _aloe_claim_is_proven(row, claim, last)
                }
                unproven.update(claims.keys() - proven.keys())
                claims = proven
                if not claims:
                    continue
            heir = numbered[max(claims, key=claims.__getitem__)]
            free.remove(heir)
            # Номер и адрес — вместе: запись сбора коммитит пачками, и сбой
            # между пачками оставил бы строку с номером при адресе со слагом.
            row.external_id = heir.external_id
            row.url = heir.url
            adopted += 1
            taken += 1
        if taken < len(rows):
            # Кому из них достанется свободная строка, решит полный сбор; новая
            # строка сейчас отняла бы её у товара навсегда. Товар другой страны
            # не ждёт: эту строку он не получит никогда.
            deferred.update(unproven.intersection(scraped.external_id for scraped in free))
    if adopted:
        # Сразу, а не вместе со вставкой новых строк: порядок UPDATE и INSERT
        # внутри одного flush — внутреннее дело SQLAlchemy.
        session.flush()
    if adopted or other_country or deferred:
        log.info(
            "aloe_product_numbers_adopted",
            products=adopted,
            whole_catalog=whole_catalog,
            shared_slugs=sum(1 for slug in rows_by_slug if len(claimants[slug]) > 1),
            left_for_other_country=other_country,
            left_for_full_scan=len(deferred),
            # Кто именно ждёт: по счётчику товар не найти.
            waiting=sorted(deferred, key=int)[:30],
        )
    return deferred


def _verify_pharmonline_public_api_identities(
    session: Session,
    results: list[ScrapeResult],
    *,
    tenant_id: int,
    isolated_external_ids: frozenset[str] = frozenset(),
) -> int:
    """Require every current API ID→URL pair to have immutable lineage.

    Current IDs must resolve to prior DDP history, an exact append-only
    legacy-ID reconciliation, or an append-only public-source admission.  The
    historic DDP catalog can legitimately contain delisted SKUs after an
    outage, so catalog continuity is protected by a separate non-ratcheting
    public-API floor rather than by treating every retired DDP identity as a
    current-source defect.
    """
    api_records = _public_api_identity_records(results)
    if (
        not isolated_external_ids.issubset(api_records)
        or len(isolated_external_ids) > 25
        or len(isolated_external_ids) > len(api_records) * 0.01
    ):
        raise PharmonlinePublicAPIIdentityError("identity isolation exceeds bounded source partition")
    api_by_id = {
        external_id: canonical_url for external_id, (canonical_url, _) in api_records.items()
    }

    existing = session.scalars(
        select(storage.Product).where(
            storage.Product.site == "pharmonline",
            storage.Product.tenant_id == tenant_id,
        )
    ).all()
    (
        quarantined_legacy_product_ids,
        quarantined_replacement_product_ids,
        quarantine_conflicts,
    ) = _valid_pharmonline_public_api_identity_quarantines(
        session,
        existing,
        tenant_id=tenant_id,
    )
    retired_product_ids, recovered_by_id, retirement_conflicts = identity_recovery.valid_state(
        session,
        existing,
        tenant_id=tenant_id,
    )
    ddp_by_id, trusted_history_product_ids, invalid_trusted, duplicate_trusted_ids = (
        _trusted_ddp_products_by_id(
            session,
            existing,
            tenant_id=tenant_id,
            quarantined_product_ids=quarantined_legacy_product_ids | retired_product_ids,
        )
    )
    reconciled_by_id, reconciliation_conflicts = _valid_pharmonline_public_api_reconciliations(
        session,
        existing,
        tenant_id=tenant_id,
    )
    admitted_by_id, admission_conflicts = _valid_pharmonline_public_api_identity_admissions(
        session,
        existing,
        tenant_id=tenant_id,
        quarantined_replacement_product_ids=quarantined_replacement_product_ids,
    )
    trusted_by_id = dict(ddp_by_id)
    for evidence_by_id in (reconciled_by_id, admitted_by_id, recovered_by_id):
        for external_id, product in evidence_by_id.items():
            trusted = trusted_by_id.get(external_id)
            if trusted is not None and trusted.id != product.id:
                duplicate_trusted_ids += 1
                continue
            trusted_by_id[external_id] = product

    all_by_id: dict[str, list[storage.Product]] = {}
    all_by_url: dict[str, list[storage.Product]] = {}
    for stored in existing:
        external_id = str(stored.external_id)
        canonical_url = _canonical_pharmonline_product_url(stored.url)
        all_by_id.setdefault(external_id, []).append(stored)
        if canonical_url is not None:
            all_by_url.setdefault(canonical_url, []).append(stored)

    api_ids = set(api_by_id)
    trusted_ids = set(trusted_by_id)
    missing_trusted_ids = api_ids - trusted_ids - isolated_external_ids
    retired_trusted_ids = set(ddp_by_id) - api_ids
    trusted_product_ids = {product.id for product in trusted_by_id.values()}
    mismatched_urls = 0
    id_collisions = 0
    url_collisions = 0
    current_identity_matches = 0
    for external_id, canonical_url in api_by_id.items():
        if external_id in isolated_external_ids:
            continue
        trusted = trusted_by_id.get(external_id)
        trusted_matches_url = (
            trusted is not None and _canonical_pharmonline_product_url(trusted.url) == canonical_url
        )
        if trusted is not None and not trusted_matches_url:
            mismatched_urls += 1
        if trusted_matches_url:
            current_identity_matches += 1
        id_rows = all_by_id.get(external_id, [])
        if trusted is None or len(id_rows) != 1 or id_rows[0].id != trusted.id:
            id_collisions += 1
        # Legacy URL shadows are historical, non-trusted rows and do not alter
        # the target native product. A second trusted identity at the same URL
        # remains a hard failure.
        trusted_url_rows = [
            row for row in all_by_url.get(canonical_url, []) if row.id in trusted_product_ids
        ]
        if trusted is None or len(trusted_url_rows) != 1 or trusted_url_rows[0].id != trusted.id:
            url_collisions += 1

    catalog_floor = 0
    if _pharmonline_public_api_recovery_tables_available(session):
        baselines = (
            session.query(storage.PharmonlinePublicAPICatalogBaseline)
            .filter(storage.PharmonlinePublicAPICatalogBaseline.tenant_id == tenant_id)
            .all()
        )
        catalog_floor = max(
            (baseline.minimum_catalog_item_count for baseline in baselines),
            default=0,
        )
    require_catalog_floor = os.environ.get(
        "PHARMONLINE_PUBLIC_API_REQUIRE_CATALOG_BASELINE", ""
    ).strip().lower() in {"1", "true", "yes", "required"}
    catalog_floor_missing = require_catalog_floor and catalog_floor < 1
    catalog_floor_failed = bool(catalog_floor and len(api_ids) < catalog_floor)
    trusted_coverage = current_identity_matches / len(api_ids) if api_ids else 0.0
    if (
        invalid_trusted
        or duplicate_trusted_ids
        or reconciliation_conflicts
        or admission_conflicts
        or quarantine_conflicts
        or retirement_conflicts
        or missing_trusted_ids
        or mismatched_urls
        or id_collisions
        or url_collisions
        or catalog_floor_missing
        or catalog_floor_failed
        or trusted_coverage < _PHARMONLINE_PUBLIC_API_MIN_TRUSTED_COVERAGE
    ):
        raise PharmonlinePublicAPIIdentityError(
            "public Pharmonline API identity proof refused persistence: "
            f"api_ids={len(api_ids)}, trusted_ids={len(trusted_ids)}, "
            f"invalid_trusted={invalid_trusted}, "
            f"duplicate_trusted_ids={duplicate_trusted_ids}, "
            f"reconciliation_conflicts={reconciliation_conflicts}, "
            f"admission_conflicts={admission_conflicts}, "
            f"quarantine_conflicts={quarantine_conflicts}, "
            f"retirement_conflicts={retirement_conflicts}, "
            f"missing_trusted_ids={len(missing_trusted_ids)}, "
            f"retired_trusted_ids={len(retired_trusted_ids)}, "
            f"trusted_coverage={trusted_coverage:.4f}, "
            f"catalog_floor={catalog_floor}, "
            f"catalog_floor_missing={int(catalog_floor_missing)}, "
            f"catalog_floor_failed={int(catalog_floor_failed)}, "
            f"mismatched_urls={mismatched_urls}, id_collisions={id_collisions}, "
            f"url_collisions={url_collisions}"
        )

    log.info(
        "pharmonline_public_api_identity_partition_verified"
        if isolated_external_ids else "pharmonline_public_api_identity_verified",
        products=len(api_by_id) - len(isolated_external_ids),
        isolated=len(isolated_external_ids),
        trusted_coverage=round(trusted_coverage, 4),
        trusted_history_products=len(trusted_history_product_ids),
        reconciled_identities=len(reconciled_by_id),
        admitted_identities=len(admitted_by_id),
        recovered_identities=len(recovered_by_id),
        quarantined_legacy_identities=len(quarantined_legacy_product_ids),
        catalog_floor=catalog_floor or None,
        tenant_id=tenant_id,
    )
    return len(api_by_id) - len(isolated_external_ids)


def _pharmonline_public_api_scheduled_admission_limit() -> int:
    """Сколько товаров плановый сбор может допустить сам; 0 — автодопуск выключен.

    Переменная окружения может только снизить потолок. Нечитаемое значение
    выключает автодопуск: опечатка в настройке не должна ничего допускать.
    """
    # Разовый флаг ручного запуска заменяет только потолок по умолчанию.
    # Переменная окружения по-прежнему может лишь снизить его: сниженный
    # потолок и рубильник (0) — решение того, кто правил env, и флаг их не
    # пересиливает.
    ceiling = _PHARMONLINE_PUBLIC_API_SCHEDULED_ADMISSION_LIMIT
    if _pharmonline_one_run_admission_limit is not None:
        ceiling = min(
            _pharmonline_one_run_admission_limit,
            _PHARMONLINE_PUBLIC_API_ONE_RUN_ADMISSION_LIMIT_MAX,
        )
    raw = os.environ.get(_PHARMONLINE_PUBLIC_API_SCHEDULED_ADMISSION_LIMIT_ENV, "").strip()
    if not raw:
        return ceiling
    if not (raw.isascii() and raw.isdigit()):
        return 0
    return min(int(raw), ceiling)


def _admit_pharmonline_public_api_scheduled_identities(
    session: Session,
    results: list[ScrapeResult],
    *,
    tenant_id: int,
    run_id: int,
    source_transport: str,
    own_transaction: bool = True,
    verification_results: list[ScrapeResult] | None = None,
    isolated_external_ids: frozenset[str] = frozenset(),
) -> tuple[dict[str, object], list[_PharmonlinePublicAPIIdentityAdmissionAction]]:
    """Допустить новые товары планового сбора, если весь план — простые допуски.

    Ручная сверка допускает товар после двух одинаковых чтений каталога и
    одобренного человеком плана. Плановый сбор делает это сам, но только там,
    где свидетельство со стороны сайта не нужно вовсе:

    * ``new_public_product`` — ни идентификатора, ни адреса нет ни у одного
      тенанта: новой строке не с чем совпасть и нечью историю унаследовать;
    * ``existing_native_id`` — строка с этим идентификатором И этим адресом уже
      лежит у тенанта, и сайт сейчас называет ту же пару. Это строже, чем у
      нового товара: совпали обе половины личности.

    Вместо второго чтения:

    * допуск и запись сбора идут из ОДНОГО чтения — того, что уже прошло
      проверку полноты и сверку с sitemap; плану не с чем разойтись (ручная
      сверка читает каталог сама, а сбор через полчаса читает его заново);
    * план должен быть безопасен целиком и состоять только из этих допусков:
      одна перекодировка, смена адреса, конфликт записей или чужой тенант — и
      не допускается ничего;
    * не больше потолка за прогон (всплеск — отказ, а не допуск);
    * после допуска в той же транзакции идёт полная проверка личностей; не
      прошла — допуски откатываются.

    Транзакция та же, что у ручной сверки: SERIALIZABLE, строки товаров под
    блокировкой, план перед записью сверяется по хешу с тем, по которому
    принято решение.

    Допуск фиксируется до записи сбора. Если сбор после этого упадёт, останутся
    товар без цены и его допуск — то же состояние, что между ручной сверкой и
    следующим сбором: допуск утверждает только «сайт назвал эту личность, и в
    базе ей ничто не противоречило», а это верно и без цен. Следующий сбор
    увидит товар доверенным и запишет цену.

    Возвращает (сводка для run_quality, применённые допуски). Отказ — не
    исключение: прогон остановит проверка личностей, с точными счётчиками.
    """
    from collections import Counter

    from sqlalchemy.exc import SQLAlchemyError

    limit = _pharmonline_public_api_scheduled_admission_limit()
    summary: dict[str, object] = {
        "status": "nothing_to_admit",
        "reason": None,
        "new_public_product": 0,
        "existing_native_id": 0,
        "limit": limit,
    }
    if _pharmonline_one_run_admission_limit is not None and limit:
        # Видно в run_quality прогона и на /runs: потолок задал человек.
        summary["limit_set_for_this_run"] = True
    actions, admissions, quarantines, metrics = _pharmonline_public_api_reconciliation_plan(
        session,
        results,
        tenant_id=tenant_id,
    )
    by_kind = Counter(action.admission_kind for action in admissions)
    summary["new_public_product"] = by_kind.get("new_public_product", 0)
    summary["existing_native_id"] = by_kind.get("existing_native_id", 0)
    unsafe = {
        key: metrics[key] for key in _PHARMONLINE_PUBLIC_API_UNSAFE_PLAN_METRICS if metrics.get(key)
    }
    if not (actions or admissions or quarantines or unsafe):
        return summary, []

    def refused(reason: str) -> tuple[dict[str, object], list]:
        summary.update(status="refused", reason=reason)
        log.warning(
            "pharmonline_public_api_scheduled_admission_refused",
            run_id=run_id,
            tenant_id=tenant_id,
            reason=reason,
            candidates=len(admissions),
            limit=limit,
        )
        return summary, []

    if limit < 1:
        return refused(f"disabled:candidates={len(admissions)}")
    if unsafe:
        # unclassified_api_identities — сумма остальных счётчиков: каждый
        # небезопасный случай остаётся неразобранным. Называем сам случай, а
        # сумму — только если кроме неё сказать нечего.
        named = {
            key: value for key, value in unsafe.items() if key != "unclassified_api_identities"
        } or unsafe
        return refused(
            "plan_unsafe:" + ",".join(f"{key}={value}" for key, value in sorted(named.items()))
        )
    if actions or quarantines:
        return refused(
            "identity_transition_required:"
            f"legacy_rekeys={metrics['legacy_rekeys_ready']},"
            "url_rebinds="
            f"{metrics['native_id_url_rebind_ready'] + metrics['native_id_url_rebind_redirect_ready']},"
            f"splits={metrics['identity_splits_ready']}"
        )
    if any(
        action.admission_kind not in _PHARMONLINE_PUBLIC_API_SCHEDULED_ADMISSION_KINDS
        for action in admissions
    ):
        return refused("admission_kind")
    if len(admissions) > limit:
        return refused(f"limit_exceeded:candidates={len(admissions)},limit={limit}")
    if source_transport not in _PHARMONLINE_PUBLIC_API_SCHEDULED_PROOF_TRANSPORTS:
        return refused("transport")
    if not _pharmonline_public_api_recovery_tables_available(session):
        return refused("audit_schema_missing")
    # Строка с любой записью в журналах, которую проверка при этом не считает
    # доверенной, — это испорченное или незнакомое доказательство. Второй допуск
    # поверх него не пишем: такое разбирает человек.
    prior_audit_product_ids = _pharmonline_public_api_prior_audit_product_ids(
        session,
        tenant_id=tenant_id,
    )
    chained = sum(
        1
        for action in admissions
        if action.product_id is not None and action.product_id in prior_audit_product_ids
    )
    if chained:
        return refused(f"existing_identity_has_prior_audit={chained}")

    plan_manifest_sha256 = _pharmonline_public_api_reconciliation_plan_manifest_sha256(
        actions,
        admissions,
        quarantines,
        metrics,
    )
    catalog_fingerprint_sha256 = _pharmonline_public_api_catalog_fingerprint(results)
    # Решение принято на чтении без блокировок. Закрываем эту транзакцию и
    # применяем в новой: она перечитывает план под блокировкой строк и
    # откажет, если он успел измениться.
    if own_transaction:
        session.commit()
    try:
        if own_transaction and session.get_bind().dialect.name == "postgresql":
            session.execute(text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))
        _apply_pharmonline_public_api_reconciliation(
            session,
            results,
            tenant_id=tenant_id,
            source_manifest_sha256=plan_manifest_sha256,
            catalog_fingerprint_sha256=catalog_fingerprint_sha256,
            source_transport=source_transport,
            preflight_run_ref=str(run_id),
            expected_plan_manifest_sha256=plan_manifest_sha256,
            admission_proof_version=_PHARMONLINE_PUBLIC_API_SCHEDULED_ADMISSION_PROOF_VERSION,
        )
        _verify_pharmonline_public_api_identities(
            session,
            verification_results if verification_results is not None else results,
            tenant_id=tenant_id,
            isolated_external_ids=isolated_external_ids,
        )
        if own_transaction:
            session.commit()
    except PharmonlinePublicAPIIdentityError:
        if not own_transaction:
            raise
        # Дело не в новых товарах (нижняя граница каталога, конфликт записей…):
        # допуск ничего бы не исправил. Откатываем его; причину со счётчиками
        # назовёт проверка личностей у вызывающего.
        session.rollback()
        return refused("identity_proof_failed_after_admission")
    except PharmonlinePublicAPIReconciliationError as exc:
        if not own_transaction:
            raise
        session.rollback()
        return refused(f"apply_refused:{str(exc)[:120]}")
    except SQLAlchemyError as exc:
        if not own_transaction:
            raise
        # Текст ошибки базы в причину не кладём: в нём бывают значения строк.
        session.rollback()
        return refused(f"apply_failed:{type(exc).__name__}")
    except BaseException:
        # Что бы ни случилось между первой записью и фиксацией — откат здесь.
        # Иначе обработчик сбоя прогона, сохраняя статус, зафиксировал бы и
        # недописанный, непроверенный допуск.
        session.rollback()
        raise

    summary.update(
        status="admitted",
        proof_version=_PHARMONLINE_PUBLIC_API_SCHEDULED_ADMISSION_PROOF_VERSION,
        source_transport=source_transport,
        note=(
            f"Плановый сбор сам допустил {len(admissions)} тов. pharmonline без ручной "
            f"сверки: новых — {summary['new_public_product']}, вернувшихся под прежним "
            f"идентификатором и адресом — {summary['existing_native_id']}."
        ),
    )
    log.warning(
        "pharmonline_public_api_scheduled_admission",
        run_id=run_id,
        tenant_id=tenant_id,
        admitted=len(admissions),
        new_public_product=summary["new_public_product"],
        existing_native_id=summary["existing_native_id"],
        limit=limit,
        source_transport=source_transport,
        proof_version=_PHARMONLINE_PUBLIC_API_SCHEDULED_ADMISSION_PROOF_VERSION,
        catalog_fingerprint=catalog_fingerprint_sha256[:16],
        plan_manifest=plan_manifest_sha256[:16],
    )
    return summary, list(admissions)


def _mail_pharmonline_scheduled_admission_to_admins(
    session: Session,
    run: storage.Run,
    admitted: list[_PharmonlinePublicAPIIdentityAdmissionAction],
) -> dict[str, int]:
    """Автодопуск не бывает тихим: список допущенного — письмом администраторам.

    Допуски к этому моменту уже зафиксированы. Сбой почты сбор не роняет: то же
    самое записано в журнале (`pharmonline_public_api_scheduled_admission`), в
    run_quality прогона и в журнале допусков. Повторной отправки нет, поэтому
    итог возвращается и кладётся в run_quality: `{"email": писем, "failed":
    сбоев}`; оба нуля — писать было некому.
    """
    from src import notifications as notif_mod

    try:
        sent = notif_mod.mail_pharmonline_admission_to_admins(
            session,
            tenant_id=run.tenant_id,
            run_id=run.id,
            items=[
                (
                    action.admission_kind,
                    action.public_product.name,
                    action.public_api_canonical_url,
                )
                for action in admitted
            ],
        )
    except Exception as e:  # noqa: BLE001
        # Несохранённого в сессии здесь нет (допуски зафиксированы, проверка
        # только читала), а сбой чтения получателей оставил бы транзакцию
        # Postgres в состоянии «aborted» — и на ней упала бы запись сбора.
        session.rollback()
        log.warning(
            "pharmonline_scheduled_admission_mail_failed",
            run_id=run.id,
            error_type=type(e).__name__,
        )
        return {"email": 0, "failed": 1}
    if sent["failed"]:
        log.warning("pharmonline_scheduled_admission_mail_failed", run_id=run.id, **sent)
    elif sent["email"]:
        log.info("pharmonline_scheduled_admission_mailed", run_id=run.id, **sent)
    else:
        log.warning("pharmonline_scheduled_admission_mail_no_recipient", run_id=run.id)
    return sent


def _diagnose_pharmonline_public_api_identities(
    session: Session,
    results: list[ScrapeResult],
    *,
    tenant_id: int,
) -> dict[str, int]:
    """Return aggregate-only evidence for a refused public-API identity proof.

    This is deliberately diagnostic rather than a fallback policy: it never
    changes a Product or treats a legacy row as trusted.  The recovery
    preflight calls it only inside its read-only transaction after the strict
    lineage proof has refused persistence.  Counts are sufficient to separate
    stale duplicate URLs from genuinely unseen/rebound first-party IDs without
    logging customer catalog names, paths, or identifiers.
    """
    from src.scrapers.pharmonline_public_api import PUBLIC_API_AVAILABILITY_SOURCE

    api_by_id: dict[str, str] = {}
    api_by_url: dict[str, str] = {}
    invalid_api = 0
    duplicate_api_ids = 0
    duplicate_api_urls = 0
    for result in results:
        if result.site != "pharmonline":
            continue
        for product in result.products:
            external_id = str(product.external_id)
            canonical_url = _canonical_pharmonline_product_url(product.url)
            if (
                product.site != "pharmonline"
                or not product.identity_verified
                or _PHARMONLINE_METEOR_ID_RE.fullmatch(external_id) is None
                or canonical_url is None
                or product.availability_source != PUBLIC_API_AVAILABILITY_SOURCE
            ):
                invalid_api += 1
                continue
            if external_id in api_by_id:
                duplicate_api_ids += 1
                continue
            if canonical_url in api_by_url:
                duplicate_api_urls += 1
                continue
            api_by_id[external_id] = canonical_url
            api_by_url[canonical_url] = external_id

    existing = session.scalars(
        select(storage.Product).where(
            storage.Product.site == "pharmonline",
            storage.Product.tenant_id == tenant_id,
        )
    ).all()
    trusted_history_product_ids = set(
        session.scalars(
            select(storage.OfferObservation.product_id)
            .where(
                storage.OfferObservation.tenant_id == tenant_id,
                storage.OfferObservation.availability_source
                == _PHARMONLINE_DDP_AVAILABILITY_SOURCE,
            )
            .distinct()
        ).all()
    )
    trusted_by_id: dict[str, storage.Product] = {}
    all_by_id: dict[str, list[storage.Product]] = {}
    all_by_url: dict[str, list[storage.Product]] = {}
    invalid_trusted = 0
    duplicate_trusted_ids = 0
    for stored in existing:
        external_id = str(stored.external_id)
        canonical_url = _canonical_pharmonline_product_url(stored.url)
        all_by_id.setdefault(external_id, []).append(stored)
        if canonical_url is not None:
            all_by_url.setdefault(canonical_url, []).append(stored)
        if (
            stored.availability_source != _PHARMONLINE_DDP_AVAILABILITY_SOURCE
            and stored.id not in trusted_history_product_ids
        ):
            continue
        if _PHARMONLINE_METEOR_ID_RE.fullmatch(external_id) is None or canonical_url is None:
            invalid_trusted += 1
            continue
        if external_id in trusted_by_id:
            duplicate_trusted_ids += 1
            continue
        trusted_by_id[external_id] = stored

    api_ids = set(api_by_id)
    trusted_ids = set(trusted_by_id)
    missing_trusted_ids = api_ids - trusted_ids
    trusted_product_ids = {product.id for product in trusted_by_id.values()}

    exact_trusted_only = 0
    exact_trusted_with_extra_rows = 0
    no_stored_url_rows = 0
    unique_nonexact_url_rows = 0
    multiple_nonexact_url_rows = 0
    mismatched_urls = 0
    missing_id_existing_untrusted_row = 0
    missing_id_absent_from_existing = 0
    missing_id_no_url_row = 0
    missing_id_unique_url_row = 0
    missing_id_multiple_url_rows = 0
    missing_id_url_has_other_trusted_row = 0
    for external_id, canonical_url in api_by_id.items():
        trusted = trusted_by_id.get(external_id)
        trusted_matches_url = (
            trusted is not None and _canonical_pharmonline_product_url(trusted.url) == canonical_url
        )
        if trusted is not None and not trusted_matches_url:
            mismatched_urls += 1

        url_rows = all_by_url.get(canonical_url, [])
        if trusted_matches_url and len(url_rows) == 1 and url_rows[0].id == trusted.id:
            exact_trusted_only += 1
        elif trusted_matches_url and any(row.id == trusted.id for row in url_rows):
            exact_trusted_with_extra_rows += 1
        elif not url_rows:
            no_stored_url_rows += 1
        elif len(url_rows) == 1:
            unique_nonexact_url_rows += 1
        else:
            multiple_nonexact_url_rows += 1

        if external_id not in missing_trusted_ids:
            continue
        if all_by_id.get(external_id):
            missing_id_existing_untrusted_row += 1
        else:
            missing_id_absent_from_existing += 1
        if not url_rows:
            missing_id_no_url_row += 1
        elif len(url_rows) == 1:
            missing_id_unique_url_row += 1
        else:
            missing_id_multiple_url_rows += 1
        if any(row.id in trusted_product_ids for row in url_rows):
            missing_id_url_has_other_trusted_row += 1

    trusted_coverage_per_thousand = len(api_ids) * 1000 // len(trusted_ids) if trusted_ids else 0
    return {
        "api_ids": len(api_ids),
        "invalid_api": invalid_api,
        "duplicate_api_ids": duplicate_api_ids,
        "duplicate_api_urls": duplicate_api_urls,
        "trusted_ids": len(trusted_ids),
        "invalid_trusted": invalid_trusted,
        "duplicate_trusted_ids": duplicate_trusted_ids,
        "missing_trusted_ids": len(missing_trusted_ids),
        "retired_trusted_ids": len(trusted_ids - api_ids),
        "trusted_coverage_per_thousand": trusted_coverage_per_thousand,
        "mismatched_urls": mismatched_urls,
        "api_urls_exact_trusted_only": exact_trusted_only,
        "api_urls_exact_trusted_with_extra_rows": exact_trusted_with_extra_rows,
        "api_urls_without_stored_rows": no_stored_url_rows,
        "api_urls_unique_nonexact_rows": unique_nonexact_url_rows,
        "api_urls_multiple_nonexact_rows": multiple_nonexact_url_rows,
        "missing_id_existing_untrusted_row": missing_id_existing_untrusted_row,
        "missing_id_absent_from_existing": missing_id_absent_from_existing,
        "missing_id_no_url_row": missing_id_no_url_row,
        "missing_id_unique_url_row": missing_id_unique_url_row,
        "missing_id_multiple_url_rows": missing_id_multiple_url_rows,
        "missing_id_url_has_other_trusted_row": missing_id_url_has_other_trusted_row,
    }


def _diagnose_pharmonline_public_api_reconciliation(
    session: Session,
    results: list[ScrapeResult],
    *,
    tenant_id: int,
    allow_identity_retirement: bool = False,
    redirect_proofs: tuple[_PharmonlinePublicAPIRedirectProof, ...] = (),
    legacy_self_redirect_proofs: tuple[_PharmonlinePublicAPILegacySelfRedirectProof, ...] = (),
) -> dict[str, int]:
    """Return aggregate-only readiness evidence for the explicit rekey step."""
    _actions, _admissions, _quarantines, metrics = _pharmonline_public_api_reconciliation_plan(
        session,
        results,
        tenant_id=tenant_id,
        allow_identity_retirement=allow_identity_retirement,
        redirect_proofs=redirect_proofs,
        legacy_self_redirect_proofs=legacy_self_redirect_proofs,
    )
    schema_migrated = _pharmonline_public_api_recovery_tables_available(session)
    if allow_identity_retirement:
        schema_migrated = (
            schema_migrated
            and identity_recovery.available(session)
            and identity_resolution.available(session)
        )
    baselines: list[storage.PharmonlinePublicAPICatalogBaseline] = []
    if schema_migrated:
        baselines = (
            session.query(storage.PharmonlinePublicAPICatalogBaseline)
            .filter(storage.PharmonlinePublicAPICatalogBaseline.tenant_id == tenant_id)
            .all()
        )
    metrics.update(
        {
            "recovery_schema_migrated": int(schema_migrated),
            "catalog_baseline_records": len(baselines),
            "catalog_baseline_floor": max(
                (baseline.minimum_catalog_item_count for baseline in baselines),
                default=0,
            ),
            "reconciliation_safe": int(schema_migrated and _pharmonline_public_api_reconciliation_is_safe(metrics)),
        }
    )
    return metrics


# Phase 1c (2026-05-27) — pharmonline DDP path uses reverse-engineered Meteor
# protocol через WebSocket, обходит Cloudflare без Playwright. Opt-in via
# PHARMONLINE_USE_DDP=1. Когда выключено — используется legacy Playwright путь.
def _pharmonline_scraper_class() -> type[BaseScraper]:
    if _pharmonline_public_api_enabled():
        from src.scrapers.pharmonline_public_api import PharmonlinePublicAPIScraper

        return PharmonlinePublicAPIScraper
    if os.environ.get("PHARMONLINE_USE_DDP", "").lower() in ("1", "true", "yes"):
        from src.scrapers.pharmonline_ddp import PharmonlineDDPScraper

        return PharmonlineDDPScraper
    return PharmonlineScraper


def _scraper_classes() -> dict[str, type[BaseScraper]]:
    """Сборщики сайтов этого экземпляра — по его профилю (src/site_profile.py)."""
    if site_profile.is_pharmacy():
        return {
            "pharmonline": _pharmonline_scraper_class(),
            "aptekonline": AptekonlineScraper,
            "aloe": AloeScraper,
        }
    from src.scrapers.electronics import ELECTRONICS_SCRAPERS

    return dict(ELECTRONICS_SCRAPERS)


SCRAPER_CLASSES: dict[str, type[BaseScraper]] = _scraper_classes()
if set(SCRAPER_CLASSES) != set(site_profile.SITES):
    # Профиль без своих сборщиков — или сборщики чужого профиля: прогон
    # собирал бы не те сайты, что ждут все остальные реестры.
    raise RuntimeError(
        f"profile {site_profile.PROFILE.name!r} lists sites {sorted(site_profile.SITES)}, "
        f"scrapers exist for {sorted(SCRAPER_CLASSES)}"
    )


def _refuse_foreign_database(session_factory) -> None:
    """Команда, которая открывает базу мимо `init_db`, сверяет метку сама.

    `rematch` без PM_PROFILE в каталоге экземпляра электроники прогнал бы
    аптечные правила по чужим парам — ровно то, от чего метка базы защищает.
    """
    try:
        storage.refuse_database_of_another_profile(session_factory)
    except storage.DatabaseOfAnotherProfile as exc:
        raise click.ClickException(str(exc)) from exc


def _default_scrape_sites() -> list[str]:
    """Сайты команды без `--site`: все, кроме тех, чей каталог приходит файлом."""
    return [site for site in SCRAPER_CLASSES if site not in site_profile.IMPORTED_SITES]

# Phase 1.4 (2026-05-27) — AI crawler fallback orchestration.
#
# Primary scrapers (Playwright DOM / httpx JSON) могут отдать ~0 продуктов из-за
# IP-бана, ротации anti-bot, captcha. В таком случае пробуем AICrawler через
# sitemap-discovery + LLM extraction (платный, ~$5/site/run при cold sitemap).
#
# Триггер настраивается через env (умолчания агрессивно-консервативные):
#   AI_FALLBACK_ENABLED=1        включает (default off, чтобы не жечь Claude API)
#   AI_FALLBACK_RATIO=0.5        retry если primary yield < 50% от baseline
#   AI_FALLBACK_MIN_BASELINE=100 baseline ниже — игнор (слишком ненадёжный сигнал)
AI_FALLBACK_ENABLED_ENV = "AI_FALLBACK_ENABLED"
AI_FALLBACK_RATIO_ENV = "AI_FALLBACK_RATIO"
AI_FALLBACK_MIN_BASELINE_ENV = "AI_FALLBACK_MIN_BASELINE"
AI_FALLBACK_MAX_URLS_ENV = "AI_FALLBACK_MAX_URLS"


def _ai_fallback_enabled() -> bool:
    return os.environ.get(AI_FALLBACK_ENABLED_ENV, "").lower() in ("1", "true", "yes")


def _should_trigger_ai_fallback(primary_yield: int, baseline: int | None) -> bool:
    """Decide whether to invoke AI fallback after primary scraper returned.

    - Disabled by env → never
    - No baseline / baseline too small → don't trigger (signal unreliable)
    - primary_yield >= ratio * baseline → primary was good enough
    """
    if not _ai_fallback_enabled():
        return False
    if baseline is None:
        return False
    try:
        min_baseline = int(os.environ.get(AI_FALLBACK_MIN_BASELINE_ENV, "100"))
    except ValueError:
        min_baseline = 100
    if baseline < min_baseline:
        return False
    try:
        ratio = float(os.environ.get(AI_FALLBACK_RATIO_ENV, "0.5"))
    except ValueError:
        ratio = 0.5
    threshold = int(baseline * ratio)
    return primary_yield < threshold


# ── Полный email-отчёт скрейпа (reporter.py) — opt-out ────────────────────────
#
# HTML-отчёт + Excel-вложение (тема «Pharmacy Monitor DD.MM.YYYY — N undercuts»)
# шлётся в конце каждого НЕ-hourly прогона на EMAIL_TO/recipients. Это отдельный
# канал от мгновенных undercut-алертов (evaluate_rules → dispatch_event) и от
# daily/weekly дайджестов — управляется собственным флагом:
#   SCRAPE_REPORT_EMAIL=0   отключает письмо (default ON — обратная совместимость)
#
# NB полярность: это opt-OUT (default ON, гасим явным falsy) — в отличие от
# соседнего _ai_fallback_enabled, который opt-IN (default OFF, включаем явным
# truthy). Разные дефолты намеренны: отчёт исторически слался всегда (не ломаем
# существующее поведение), а AI-fallback жжёт деньги → по умолчанию выключен.
SCRAPE_REPORT_EMAIL_ENV = "SCRAPE_REPORT_EMAIL"


def _report_email_enabled() -> bool:
    """Слать ли полный email-отчёт скрейпа. Opt-out через SCRAPE_REPORT_EMAIL=0.

    Мгновенные undercut-алерты идут отдельным путём и этим флагом НЕ управляются.
    """
    return os.environ.get(SCRAPE_REPORT_EMAIL_ENV, "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


_SCRAPE_ADVISORY_LOCK_KEY = SCRAPE_ADVISORY_LOCK_KEY


def _acquire_matcher_lock(session: Session, *, wait: bool) -> bool:
    """Serialize matcher/rematch writes to products.canonical_id on Postgres."""
    return matcher.acquire_match_mutation_lock(session, wait=wait)


def _release_matcher_lock(session: Session) -> None:
    try:
        matcher.release_match_mutation_lock(session)
    except Exception as exc:
        log.warning("matcher_lock_release_failed", error=str(exc))


def _run_matching_stage(
    session: Session, *, fuzzy_threshold: int | None = None
) -> dict[str, int | None]:
    """Этап сопоставления — один и тот же в конце полного сбора и в `rematch`.

    Порядок: пересчёт выводимых полей по названию → замена давно не виденных
    членов кластеров их живыми двойниками → замена чужих по цене членов их
    соседями по сайту → `match_products` → `revalidate_split` → флаги
    подозрительной разницы цен.

    Раньше `rematch` делал только часть этого (без замены устаревших строк и без
    revalidate), и «прогнать сопоставление руками после выкладки» давало не тот
    результат, что обычный сбор. Замок сопоставления берёт вызывающий.

    Подготовительные шаги откатываются каждый к своей точке сохранения: сбой
    одного не отменяет ни второй, ни само сопоставление (в сводке — None).
    Сбой revalidate — ошибка этапа: после него в базе могут остаться пары,
    которые текущие правила запрещают.
    """
    summary: dict[str, int | None] = {"refreshed": None, "relinked": None, "reseated": None}
    if not site_profile.is_pharmacy():
        # Аптечные правила (доза, форма, страна) товарам другого профиля не
        # подходят: у электроники своё сопоставление — по модели.
        from src import electronics_matcher

        # Аптечных подготовительных шагов у этого сопоставления нет: ноль, а не
        # None — None читается как «шаг упал» (`rematch` на нём отказывает).
        summary.update(refreshed=0, relinked=0, reseated=0, revalidated=0, flagged=0)
        summary["clusters"] = electronics_matcher.match_products(session)
        return summary
    for key, prepare in (
        ("refreshed", matcher.refresh_derived_fields),
        ("relinked", matcher.relink_stale_members),
        ("reseated", matcher.replace_price_strangers),
    ):
        try:
            with session.begin_nested():
                result = prepare(session)
            summary[key] = result if isinstance(result, int) else len(result)
        except Exception:
            log.exception("matcher_preparation_failed", step=prepare.__name__)
            # Точка сохранения вернула базу, но не сессию: состав кластеров,
            # прочитанный упавшим шагом после его записей, остался бы прежним,
            # и проходы собрали бы кластер с двумя строками одного сайта.
            session.expire_all()
    if fuzzy_threshold is None:
        summary["clusters"] = matcher.match_products(session)
    else:
        summary["clusters"] = matcher.match_products(session, fuzzy_threshold=fuzzy_threshold)
    # Auto-revalidate: match_products линкует широко (bucket+fuzzy) и НЕ
    # блокирует guard-конфликты в primary-проходе → бренд/состав/вариант/сила
    # несоответствия пересоздаются каждый прогон. Чистим их сразу когерентным
    # split'ом (корень «whack-a-mole» — раньше требовался ручной rematch).
    try:
        split_actions = matcher.revalidate_split(session)
    except Exception as _re:
        log.error("revalidate_split_failed", error=str(_re))
        raise RuntimeError(f"identity revalidation failed: {type(_re).__name__}: {_re}") from _re
    summary["revalidated"] = len(split_actions)
    if split_actions:
        log.info("revalidate_split", clusters=len(split_actions))
    summary["flagged"] = None
    try:
        summary["flagged"] = matcher.flag_suspected_mismatches(session)
        if summary["flagged"]:
            log.info("price_mismatch_flags_updated", changed=summary["flagged"])
    except Exception as _fe:
        log.warning("flag_mismatches_failed", error=str(_fe))
    return summary


def _hold_scrape_lock_until_command_exit(SessionFactory, *, wait: bool) -> bool:
    """Hold one checked-out connection's session lock without an idle transaction."""
    bind = SessionFactory.kw.get("bind")
    if bind is None:
        raise RuntimeError("scrape lock requires a bound session factory")
    if not str(bind.url).startswith("postgresql"):
        return True

    connection = bind.connect()
    try:
        function = "pg_advisory_lock" if wait else "pg_try_advisory_lock"
        acquired = connection.scalar(
            text(f"SELECT {function}(hashtext(:key))"),
            {"key": _SCRAPE_ADVISORY_LOCK_KEY},
        )
        # Session-level advisory locks survive COMMIT. End the implicit
        # transaction immediately so a multi-hour scrape is never
        # idle-in-transaction, while this exact connection stays checked out.
        connection.commit()
    except Exception:
        connection.rollback()
        connection.close()
        raise
    if not wait and not acquired:
        connection.close()
        return False

    context = click.get_current_context(silent=True)
    if context is None:
        try:
            connection.scalar(
                text("SELECT pg_advisory_unlock(hashtext(:key))"),
                {"key": _SCRAPE_ADVISORY_LOCK_KEY},
            )
            connection.commit()
        finally:
            connection.close()
        raise RuntimeError("scrape lock requires an active Click command context")

    def release() -> None:
        try:
            connection.scalar(
                text("SELECT pg_advisory_unlock(hashtext(:key))"),
                {"key": _SCRAPE_ADVISORY_LOCK_KEY},
            )
            connection.commit()
        except Exception as exc:
            connection.rollback()
            log.warning("scrape_lock_release_failed", error=str(exc))
        finally:
            connection.close()

    context.call_on_close(release)
    return True


# Сайты, для которых прогон не сверяет число товаров с прошлыми прогонами.
# Заполняет только `catalog import --allow-shrink` на время своего прогона:
# человек сказал, что каталог и правда сократился.
_BASELINE_WAIVED_SITES: set[str] = set()


def baselines_for_sites(session: Session, sites: list[str]) -> dict[str, int | None]:
    """Pre-fetch products_per_site from latest ok run for each requested site.

    Используется в run_cmd для опционального AI fallback'а. Возвращает {} если
    раньше не было успешного прогона — fallback не активируется на первом запуске.
    """
    out: dict[str, int | None] = {site: None for site in sites}
    last_ok = session.scalars(
        select(storage.Run)
        .where(storage.Run.status == "ok")
        .order_by(desc(storage.Run.id))
        .limit(1)
    ).first()
    if last_ok is None or not last_ok.products_per_site:
        return out
    for site in sites:
        val = last_ok.products_per_site.get(site)
        if isinstance(val, int) and val > 0 and site not in _BASELINE_WAIVED_SITES:
            out[site] = val
    return out


def run_quality_baselines_for_sites(
    session: Session,
    sites: list[str],
    *,
    tenant_id: int = 1,
    history_limit: int = 100,
) -> dict[str, int | None]:
    """Return the median of recent confirmed full-run counts per site.

    New rows explicitly carry ``financially_eligible``. Legacy rows are only
    accepted when they contain a multi-category breakdown; this rejects hourly
    ticks/watchlists without letting an old inflated maximum poison the
    baseline forever.
    """
    candidates: dict[str, list[int]] = {site: [] for site in sites}
    # Сайт, у которого встретился прогон «каталог сократился по слову человека»:
    # всё, что старше, для него меркой больше не служит.
    reset: set[str] = set()
    recent = session.scalars(
        select(storage.Run)
        .where(
            storage.Run.status.in_(["ok", "degraded"]),
            storage.Run.tenant_id == tenant_id,
        )
        .order_by(desc(storage.Run.id))
        .limit(history_limit)
    ).all()
    for run in recent:
        if run.status == "degraded" and not storage.run_is_financially_eligible(run):
            continue
        quality = run.run_quality or {}
        per_site = run.products_per_site or {}
        for site in sites:
            if site in reset:
                continue
            if quality:
                if not quality.get("financially_eligible"):
                    continue
            else:
                legacy_categories = (run.products_per_site_category or {}).get(site) or {}
                if len(legacy_categories) < 2:
                    continue
            value = per_site.get(site)
            if isinstance(value, int) and value > 0:
                candidates[site].append(value)
                if site in (quality.get("baseline_reset_sites") or ()):
                    reset.add(site)
        if all(len(values) >= 5 for values in candidates.values()):
            break

    out: dict[str, int | None] = {}
    for site, values in candidates.items():
        if not values or site in _BASELINE_WAIVED_SITES:
            out[site] = None
            continue
        sample = sorted(values[:5])
        midpoint = len(sample) // 2
        if len(sample) % 2:
            out[site] = sample[midpoint]
        else:
            out[site] = round((sample[midpoint - 1] + sample[midpoint]) / 2)
    return out


def _setup_logging(level: str = "INFO") -> None:
    """Двойной output: цветной для terminal + JSON в файл logs/app.jsonl.

    Файл-логи читаются ELK / Loki / простым `jq`. Ротация — logrotate
    (см. provision_vps.sh — еженедельно, 8 архивов, gzip).
    """
    log_dir = Path("logs")
    log_dir.mkdir(parents=True, exist_ok=True)

    # File handler — JSONL
    file_handler = logging.FileHandler(log_dir / "app.jsonl", encoding="utf-8")
    file_handler.setLevel(level)
    file_handler.setFormatter(logging.Formatter("%(message)s"))

    # Stream handler — terminal
    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setLevel(level)
    stream_handler.setFormatter(logging.Formatter("%(message)s"))

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(file_handler)
    root.addHandler(stream_handler)
    root.setLevel(level)

    # Вывод команды бывает публичным: еженедельный сбор pharmonline идёт из
    # GitHub Actions, и журнал его шага открыт. Почтовый адрес из готовой
    # строки вырезается, что бы ни передал вызов журнала.
    from src.logging_setup import masking

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            # Дашборд / VPS — JSON; для интерактивного terminal — ConsoleRenderer
            masking(
                structlog.processors.JSONRenderer()
                if os.environ.get("PHARMACY_LOG_JSON") == "1"
                else structlog.dev.ConsoleRenderer(colors=False)
            ),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(getattr(logging, level)),
    )


log = structlog.get_logger()


def load_config() -> dict:
    """Загрузить настройки лимитов из YAML (категории теперь в БД)."""
    if not CONFIG_PATH.exists():
        return {}
    with open(CONFIG_PATH) as f:
        return yaml.safe_load(f) or {}


def categories_for_site_from_db(session, site: str) -> list[str]:
    """Slug'и активных категорий для сайта — из БД."""
    return watchlist.categories_for_site(session, site)


def maybe_seed_categories(session) -> None:
    """Если в БД нет ни одной категории — заполнить из YAML (миграция)."""
    existing = session.scalar(select(storage.Category).limit(1))
    if existing is None and CONFIG_PATH.exists():
        n = watchlist.seed_categories_from_yaml(session, CONFIG_PATH)
        if n > 0:
            log.info("categories_seeded_from_yaml", count=n, path=str(CONFIG_PATH))


def reap_stale_running_runs(
    session: Session,
    *,
    max_age_hours: float = 6.0,
    reason: str = "reaped stale unfinished run after interrupted/timeout process",
) -> int:
    """Fail and finish every stale run left without ``finished_at``.

    Callers must guard that no pharmacy-monitor scrape/rematch process is active.
    This is for DB rows left behind after a killed process, reboot, timeout, or
    a legacy error path that set ``status=failed`` without a completion stamp.
    A classified ``ok``/``degraded`` orphan is deliberately stripped of money
    trust: post-processing may have stopped after mutating Product/Match rows.
    """
    cutoff = utcnow() - timedelta(hours=max_age_hours)
    stale = session.scalars(
        select(storage.Run)
        .where(
            storage.Run.started_at < cutoff,
            storage.Run.finished_at.is_(None),
        )
        .order_by(storage.Run.started_at)
    ).all()
    if not stale:
        return 0
    recovered_at = utcnow()
    for run in stale:
        previous_status = run.status
        run.status = "failed"
        # Preserve historical ordering. Recovery today must not make a May
        # orphan newer than a healthy July run merely because its legacy row
        # lacked a completion stamp.
        run.finished_at = run.started_at
        if run.run_quality:
            quality = dict(run.run_quality)
            quality["full_catalog_verified"] = False
            quality["financially_eligible"] = False
            quality["recovery"] = {
                "reason": reason,
                "previous_status": previous_status,
                "recovered_at": recovered_at.isoformat(),
            }
            run.run_quality = quality
        recovery_note = (
            f"{reason} (previous_status={previous_status}, recovered_at={recovered_at.isoformat()})"
        )
        run.error_message = ((run.error_message or "") + f" | {recovery_note}").strip(" |")
    session.commit()
    return len(stale)


def count_duplicate_products(session: Session) -> int:
    """Count duplicate `(site, external_id)` product groups."""
    duplicate_groups = (
        select(storage.Product.site, storage.Product.external_id)
        .group_by(storage.Product.site, storage.Product.external_id)
        .having(func.count(storage.Product.id) > 1)
        .subquery()
    )
    return session.scalar(select(func.count()).select_from(duplicate_groups)) or 0


async def scrape_site(
    site: str,
    slugs: list[str],
    limit_per_category: int | None,
    *,
    ai_fallback_baseline: int | None = None,
    on_category=None,
    aloe_country_map: dict[str, dict[str, object]] | None = None,
) -> ScrapeResult:
    # The recovery source is selected at scrape time when (and only when) its
    # explicit environment flag is on.  This avoids a long-lived process
    # retaining the legacy class after recovery was enabled without changing
    # normal DDP/legacy dispatch or its injectable class registry.
    cls = (
        _pharmonline_scraper_class()
        if site == "pharmonline" and _pharmonline_public_api_enabled()
        else SCRAPER_CLASSES[site]
    )
    if not slugs:
        log.warning("no_categories_configured", site=site)
        return ScrapeResult(
            site=site,
            errors=["no_categories_configured"],
        )
    scraper_kwargs = (
        {"country_id_map": aloe_country_map or {}} if site == "aloe" else {}
    )
    try:
        async with cls(**scraper_kwargs) as s:
            result = await s.scrape(
                slugs, limit_per_category=limit_per_category, on_category=on_category
            )
            if site == "aloe":
                result.verified_country_mappings.update(
                    getattr(s, "verified_country_mappings", {})
                )
                result.fetch_retries = int(getattr(s, "fetch_retries", 0) or 0)
    except SiteScrapeFatalError as exc:
        log.error(
            "site_scrape_start_aborted",
            site=site,
            categories=len(slugs),
            error=site_fatal_error_message(exc),
        )
        return site_fatal_result(site, slugs, exc)

    # Phase 1.4 — optional AI crawler fallback when primary yield collapses.
    # Only kicks in if AI_FALLBACK_ENABLED=1 in env (off by default — costs $).
    # aloe — мимо: запасной сборщик называет товар aloe по-своему и завёл бы
    # ему вторую строку (товар aloe узнаётся по номеру, см. src/scrapers/aloe.py).
    if (
        site != "aloe"
        and not result.site_fatal
        and _should_trigger_ai_fallback(len(result.products), ai_fallback_baseline)
    ):
        ai_cls = AI_CRAWLER_BY_SITE.get(site)
        if ai_cls is None:
            log.warning("ai_fallback_no_subclass", site=site)
        else:
            log.warning(
                "ai_fallback_triggered",
                site=site,
                primary_yield=len(result.products),
                baseline=ai_fallback_baseline,
            )
            try:
                max_urls = int(os.environ.get(AI_FALLBACK_MAX_URLS_ENV, "500"))
            except ValueError:
                max_urls = 500
            try:
                async with ai_cls() as ai_s:
                    ai_result = await ai_s.crawl(max_urls=max_urls)
                # Merge: skip dups by external_id (primary wins).
                seen_ext = {p.external_id for p in result.products}
                added = 0
                for p in ai_result.products:
                    if p.external_id not in seen_ext:
                        result.products.append(p)
                        seen_ext.add(p.external_id)
                        added += 1
                log.info(
                    "ai_fallback_merged",
                    site=site,
                    primary=len(result.products) - added,
                    ai_added=added,
                    ai_errors=len(ai_result.errors),
                )
                if ai_result.errors:
                    result.errors.extend(f"ai_fallback: {e}" for e in ai_result.errors[:5])
            except SiteScrapeFatalError as e:
                message = site_fatal_error_message(e)
                result.site_fatal = True
                result.errors.append(f"site_fatal: ai_fallback: {message}")
                log.error("ai_fallback_aborted", site=site, error=message)
            except Exception as e:
                reason = fatal_proxy_reason(e)
                if reason is not None:
                    result.site_fatal = True
                    result.errors.append(f"site_fatal: ai_fallback: {reason}")
                    log.error("ai_fallback_aborted", site=site, error=reason)
                else:
                    log.error(
                        "ai_fallback_failed",
                        site=site,
                        error=f"{type(e).__name__}: {e}",
                    )
                    result.errors.append(f"ai_fallback: {type(e).__name__}: {e}")
    return result


async def scrape_all(
    sites_with_slugs: dict[str, list[str]],
    limit_per_category: int | None,
    *,
    ai_fallback_baselines: dict[str, int | None] | None = None,
    on_category=None,
    aloe_country_map: dict[str, dict[str, object]] | None = None,
) -> list[ScrapeResult]:
    baselines = ai_fallback_baselines or {}
    tasks = [
        scrape_site(
            site,
            slugs,
            limit_per_category,
            ai_fallback_baseline=baselines.get(site),
            on_category=on_category,
            aloe_country_map=aloe_country_map,
        )
        for site, slugs in sites_with_slugs.items()
    ]
    return await asyncio.gather(*tasks)


def load_aloe_country_map(session: Session, *, tenant_id: int = 1) -> dict[str, dict[str, object]]:
    rows = session.scalars(
        select(storage.AloeCountryMapping).where(
            storage.AloeCountryMapping.tenant_id == tenant_id
        )
    ).all()
    return {
        row.country_id: {
            "country_code": row.country_code,
            "country_raw": row.country_raw,
            "source_url": row.source_url,
            "sample_count": row.sample_count,
            "version": row.version,
        }
        for row in rows
    }


def persist_aloe_country_mappings(
    session: Session,
    results: list[ScrapeResult],
    *,
    tenant_id: int = 1,
) -> int:
    """Upsert detail-verified Aloe country dictionary discoveries.

    Коммитит сам: словарь проверен по карточкам и от судьбы записи сбора не
    зависит, а `persist_results`, упав, откатывает всё незакоммиченное.
    """
    changed = 0
    for result in results:
        if result.site != "aloe":
            continue
        for country_id, mapping in result.verified_country_mappings.items():
            country_code = str(mapping.get("country_code") or "").lower()
            country_raw = str(mapping.get("country_raw") or "").strip()
            source_url = str(mapping.get("source_url") or "").strip()
            if not country_code or not country_raw or not source_url:
                continue
            row = session.scalar(
                select(storage.AloeCountryMapping).where(
                    storage.AloeCountryMapping.tenant_id == tenant_id,
                    storage.AloeCountryMapping.country_id == str(country_id),
                )
            )
            if row is None:
                row = storage.AloeCountryMapping(
                    tenant_id=tenant_id,
                    country_id=str(country_id),
                    country_code=country_code,
                    country_raw=country_raw,
                    source_url=source_url,
                    sample_count=int(mapping.get("sample_count") or 1),
                    version=1,
                    verified_at=utcnow(),
                )
                session.add(row)
                changed += 1
            elif row.country_code != country_code or row.country_raw != country_raw:
                row.country_code = country_code
                row.country_raw = country_raw
                row.source_url = source_url
                row.sample_count = int(mapping.get("sample_count") or 1)
                row.version += 1
                row.verified_at = utcnow()
                changed += 1
    if changed:
        session.commit()
    return changed


async def scrape_watchlist_for_site(site: str, urls: list[str]) -> ScrapeResult:
    """Watchlist-режим: ходим по конкретным URL'ам товаров на одном сайте."""
    cls = (
        _pharmonline_scraper_class()
        if site == "pharmonline" and _pharmonline_public_api_enabled()
        else SCRAPER_CLASSES[site]
    )
    if not urls:
        return ScrapeResult(site=site, errors=["no_watchlist_urls"])
    result = ScrapeResult(site=site, items_expected=len(urls))
    try:
        async with cls() as s:

            def _record_url(url, product, error):
                if product is not None:
                    result.products.append(product)
                    result.items_completed += 1
                    result.item_results[url] = {"status": "ok", "products": 1}
                    return
                result.items_failed += 1
                result.item_results[url] = {
                    "status": "failed",
                    "products": 0,
                    "error": str(error or "product_not_found")[:500],
                    "error_kind": ("not_found" if error == "product_not_found" else "exception"),
                }
                result.errors.append(f"url={url}: {error or 'product_not_found'}")

            def _record_abort(current_url, remaining_urls, error):
                message = site_fatal_error_message(error)
                result.site_fatal = True
                result.items_failed += 1 + len(remaining_urls)
                result.item_results[current_url] = {
                    "status": "failed",
                    "products": 0,
                    "error": message,
                    "error_kind": "site_fatal",
                }
                for remaining_url in remaining_urls:
                    result.item_results[remaining_url] = {
                        "status": "skipped",
                        "products": 0,
                        "error": message,
                        "error_kind": "site_fatal",
                    }
                result.errors.append(f"site_fatal: {message}")

            try:
                await s.scrape_urls(urls, on_result=_record_url, on_abort=_record_abort)
            except SiteScrapeFatalError:
                return result
            try:
                result.promos = await s.scrape_promos()
            except SiteScrapeFatalError as e:
                message = site_fatal_error_message(e)
                result.site_fatal = True
                result.errors.append(f"site_fatal: promos: {message}")
                log.error("watchlist_promos_aborted", site=site, error=message)
            except Exception as e:
                reason = fatal_proxy_reason(e)
                if reason is not None:
                    message = reason
                    result.site_fatal = True
                    result.errors.append(f"site_fatal: promos: {message}")
                    log.error("watchlist_promos_aborted", site=site, error=message)
                else:
                    log.warning("promos_failed", site=site, error=str(e))
                    result.errors.append(f"promos: {type(e).__name__}: {e}")
            return result
    except SiteScrapeFatalError as exc:
        log.error(
            "watchlist_site_start_aborted",
            site=site,
            urls=len(urls),
            error=site_fatal_error_message(exc),
        )
        return site_fatal_result(site, urls, exc)


async def scrape_watchlist_all(urls_by_site: dict[str, list[str]]) -> list[ScrapeResult]:
    tasks = [scrape_watchlist_for_site(site, urls) for site, urls in urls_by_site.items()]
    return await asyncio.gather(*tasks)


def collect_watchlist_urls(
    session, *, tenant_id: int = 1
) -> dict[str, list[str]]:
    """Собрать pinned URLs из watchlist, сгруппированные по сайту."""
    out: dict[str, list[str]] = {site: [] for site in SCRAPER_CLASSES}
    for tp in watchlist.list_tracked(
        session, active_only=True, tenant_id=tenant_id
    ):
        for link in tp.links:
            if link.url and link.status == "confirmed" and link.site in out:
                out[link.site].append(link.url)
    return out


def auto_match_watchlist(session, *, tenant_id: int = 1) -> int:
    """Привязать Product'ы к Match-кластеру для каждого TrackedProduct.

    Логика: для каждой TrackedProduct → получить или создать Match (canonical_name,
    brand, etc.) → найти Product'ы по URL = TrackedProductLink.url и поставить им
    canonical_id. Это даёт мгновенный cross-site matching без эвристики.

    Возвращает кол-во привязанных Product'ов.
    """
    from sqlalchemy import select

    from src.product_policy import policy_identity_eligibility, policy_offer_eligibility

    matcher.acquire_match_mutation_xact_lock(session)
    linked = 0
    for tp in watchlist.list_tracked(
        session, active_only=True, tenant_id=tenant_id
    ):
        # Найти/создать Match для этого TrackedProduct
        match = session.scalar(
            select(storage.Match).where(
                storage.Match.canonical_name == tp.canonical_name,
                storage.Match.is_manual.is_(True),
                storage.Match.tenant_id == tenant_id,
            )
        )
        if not match:
            match = storage.Match(
                tenant_id=tenant_id,
                canonical_name=tp.canonical_name,
                canonical_brand=tp.brand,
                canonical_dosage=tp.dosage,
                canonical_pack_size=tp.pack_size,
                confidence=1.0,
                is_manual=True,  # помечаем как ручной чтобы автоматический matcher не перетёр
            )
            session.add(match)
            session.flush()

        # Привязать Product'ы по URL
        for link in tp.links:
            if not link.url:
                continue
            product = session.scalar(
                select(storage.Product).where(
                    storage.Product.site == link.site,
                    storage.Product.url == link.url,
                    storage.Product.tenant_id == tenant_id,
                )
            )
            if product is None and link.site == "aloe":
                # Адрес в строке aloe — с номером товара; закрепляют обычно
                # адрес со слагом, каким его показывает сайт.
                from src import match_actions

                found = match_actions.aloe_products_at_address(
                    session, link.url, tenant_id=tenant_id
                )
                if len(found) > 1:
                    log.warning(
                        "watchlist_aloe_address_names_several_products",
                        tracked_product_id=tp.id,
                        url=link.url,
                        products=[candidate.external_id for candidate in found],
                    )
                elif found:
                    product = found[0]
            if product and product.canonical_id != match.id:
                # Do not trust ``match.products`` here: this loop mutates
                # ``canonical_id`` directly and the already-loaded relationship
                # can stay stale until it is expired.  Query the current cohort
                # after an autoflush so every subsequent watchlist link is
                # checked against products linked earlier in this same call.
                cohort_members = list(
                    session.scalars(
                        select(storage.Product).where(
                            storage.Product.canonical_id == match.id,
                            storage.Product.tenant_id == tenant_id,
                            storage.Product.url_dead_at.is_(None),
                        )
                    ).all()
                )
                cohort = [
                    member
                    for member in cohort_members
                    if member.site != product.site and member.url_dead_at is None
                ] + [product]
                identity = policy_identity_eligibility(cohort)
                offer = policy_offer_eligibility(product)
                if not identity.eligible or not offer.eligible:
                    log.warning(
                        "watchlist_match_policy_rejected",
                        tracked_product_id=tp.id,
                        product_id=product.id,
                        identity_reason=identity.reason,
                        offer_reason=offer.reason,
                    )
                    continue
                product.canonical_id = match.id
                session.flush()
                linked += 1
    session.commit()
    return linked


def _per_category_breakdown(results: list) -> dict[str, int]:
    """Из списка ScrapeResult вернуть {category_label: count_products}.

    Используется для заполнения `Run.products_per_site_category` — клиент
    видит «по каким category-маршрутам скрейпер ходил, сколько товаров увидел».
    Если у product'а нет `category` (редкий случай), он попадает в `'(uncategorized)'`.
    """
    from collections import Counter

    breakdown: Counter[str] = Counter()
    for result in results:
        for sp in result.products:
            breakdown[sp.category or "(uncategorized)"] += 1
    return dict(breakdown)


_RUN_BASELINE_MIN_FRACTION = 0.50
_RUN_QUALITY_MAX_ITEMS = 500


class RunQualityFailure(RuntimeError):
    """Scrape phase produced no trustworthy site result."""


def classify_run_quality(
    results: list[ScrapeResult],
    requested_sites: list[str],
    *,
    mode: str,
    baselines: dict[str, int | None] | None = None,
    enforce_baseline: bool = False,
) -> tuple[str, dict]:
    """Classify a completed scrape phase as ok/degraded/failed.

    The classifier is deliberately conservative only for full category runs.
    A category-id, limit, watchlist or intraday run is intentionally partial and
    therefore is not compared with a full-catalog baseline. Unit-level failures
    (category or URL) are still visible and degrade the run in every mode.
    """
    baselines = baselines or {}
    by_site = {result.site: result for result in results}
    site_details: dict[str, dict] = {}

    for site in requested_sites:
        result = by_site.get(site)
        if result is None:
            site_details[site] = {
                "status": "failed",
                "products": 0,
                "distinct_products": 0,
                "items_expected": 0,
                "items_completed": 0,
                "items_failed": 0,
                "baseline_products": None,
                "baseline_fraction": None,
                "reasons": ["missing_site_result"],
                "errors": ["scraper returned no result for requested site"],
                "errors_truncated": 0,
                "items": {},
                "items_truncated": 0,
            }
            continue

        expected = max(0, int(result.items_expected or 0))
        completed = max(0, int(result.items_completed or 0))
        failed = max(0, int(result.items_failed or 0))
        if expected == 0 and result.route_statuses:
            expected = len(result.route_statuses)
            completed = sum(
                1
                for route in result.route_statuses.values()
                if route.complete and route.pages_skipped == 0 and route.item_failures == 0
            )
            failed = expected - completed
        products = len(result.products)
        # `products` — строки листинга: товар, стоящий в нескольких категориях
        # сайта, приходит из каждой (у aptekonline 96 тыс. строк на 27 тыс.
        # товаров). На этом числе стоят базы прогона, поэтому оно не меняется;
        # людям показывается число разных товаров — по ключу, под которым
        # `persist_results` пишет товар.
        distinct_products = len({product.external_id for product in result.products})
        baseline = baselines.get(site)
        reasons: list[str] = []
        ordered_items = list(result.item_results.items())
        ordered_items.sort(key=lambda item: item[1].get("status") == "ok")
        route_total = len(result.route_statuses)
        incomplete_route_details: dict[str, dict] = {}
        for slug, status in list(result.route_statuses.items())[:_RUN_QUALITY_MAX_ITEMS]:
            reason = _route_incomplete_reason(status)
            if reason is None:
                continue
            incomplete_route_details[str(slug)[:300]] = {
                "reason": reason[:200],
                **({"item_failures": int(status.item_failures)} if status.item_failures else {}),
                **({"pages_skipped": int(status.pages_skipped)} if status.pages_skipped else {}),
                **(
                    {"raw_items": int(status.raw_items), "parsed_items": int(status.parsed_items)}
                    if status.raw_items or status.parsed_items
                    else {}
                ),
            }

        persisted_items: dict[str, dict] = {}
        for index, (raw_key, raw_value) in enumerate(ordered_items[:_RUN_QUALITY_MAX_ITEMS]):
            key = str(raw_key)[:300]
            if key in persisted_items:
                suffix = f"~{index}"
                key = f"{key[: 300 - len(suffix)]}{suffix}"
            value = raw_value if isinstance(raw_value, dict) else {}
            persisted_items[key] = {
                "status": str(value.get("status") or "unknown")[:30],
                "products": max(0, int(value.get("products") or 0)),
                **({"error": str(value.get("error"))[:500]} if value.get("error") else {}),
                **(
                    {"error_kind": str(value.get("error_kind"))[:50]}
                    if value.get("error_kind")
                    else {}
                ),
            }

        if result.site_fatal:
            status = "failed"
            reasons.append("site_fatal")
        elif expected == 0:
            status = "failed"
            reasons.append("no_items_requested")
        elif products == 0:
            status = "failed"
            reasons.append("zero_products")
        else:
            status = "ok"
            if failed > 0 or completed < expected:
                status = "degraded"
                reasons.append("incomplete_items")
            if result.errors:
                status = "degraded"
                reasons.append("scraper_errors")
            if (
                enforce_baseline
                and isinstance(baseline, int)
                and baseline > 0
                and products < baseline * _RUN_BASELINE_MIN_FRACTION
            ):
                status = "degraded"
                reasons.append("below_baseline")

        site_details[site] = {
            "status": status,
            "products": products,
            "distinct_products": distinct_products,
            "items_expected": expected,
            "items_completed": completed,
            "items_failed": failed,
            "site_fatal": bool(result.site_fatal),
            "baseline_products": baseline if isinstance(baseline, int) and baseline > 0 else None,
            "baseline_fraction": (
                round(products / baseline, 4)
                if isinstance(baseline, int) and baseline > 0
                else None
            ),
            "reasons": reasons,
            "errors": [str(error)[:500] for error in result.errors[:20]],
            "errors_truncated": max(0, len(result.errors) - 20),
            "items": persisted_items,
            "items_truncated": max(0, len(ordered_items) - len(persisted_items)),
            # Route evidence is what full-catalog verification actually judges, and
            # it used to exist only in memory: `items_expected/completed` above are
            # counted from the requested slugs (base.py:748,830), NOT from
            # route_statuses, so a run could report 6/6 items completed while
            # verification failed all 6 routes — and nothing recorded why.
            # Only INCOMPLETE routes are persisted: a healthy 300-category run would
            # otherwise add ~63 KB of "complete: true" to every row, while a failing
            # run is exactly the one whose evidence must survive intact.
            "routes_incomplete": incomplete_route_details,
            "routes_complete_count": route_total - len(incomplete_route_details),
            # Повторные запросы страниц из-за сбоев сети. Прогон остаётся ok, но
            # рост этого числа от ночи к ночи — ранний признак, что сайт сдаёт.
            # Ключа нет у сайтов, чей скрейпер повторы не считает.
            **(
                {"fetch_retries": max(0, int(result.fetch_retries))}
                if result.fetch_retries is not None
                else {}
            ),
        }

    statuses = [row["status"] for row in site_details.values()]
    if not statuses or all(status == "failed" for status in statuses):
        overall = "failed"
    elif any(status != "ok" for status in statuses):
        overall = "degraded"
    else:
        overall = "ok"

    full_catalog_verified = (
        overall == "ok"
        and mode in {"category", "public_api"}
        and enforce_baseline
    )
    return overall, {
        "version": 1,
        "mode": mode,
        "baseline_enforced": enforce_baseline,
        "baseline_min_fraction": _RUN_BASELINE_MIN_FRACTION if enforce_baseline else None,
        "full_catalog_verified": full_catalog_verified,
        "financially_eligible": full_catalog_verified,
        "sites": site_details,
    }


def scope_category_run_sites(
    slugs_by_site: dict[str, list[str]],
    requested_sites: list[str],
    *,
    category_id: int | None,
) -> tuple[list[str], dict[str, list[str]]]:
    """Limit a single-category run to sites where that category has a route.

    A category can intentionally exist on only one or two sites. Treating the
    other requested sites as ``no_items_requested`` makes a successful partial
    category scan look degraded. Full-catalog runs stay fail-closed: an empty
    site configuration is preserved so the quality classifier can reject it.
    If a single-category row has no route anywhere, preserve the original scope
    as well so the run fails instead of becoming a vacuous success.
    """
    if category_id is None:
        return list(requested_sites), slugs_by_site

    configured = {
        site: slugs_by_site.get(site, []) for site in requested_sites if slugs_by_site.get(site)
    }
    if not configured:
        return list(requested_sites), slugs_by_site
    return list(configured), configured


def is_run_financially_eligible(run: storage.Run | None) -> bool:
    return storage.run_is_financially_eligible(run)


def run_quality_message(status: str, quality: dict) -> str | None:
    if status == "ok":
        return None
    fragments: list[str] = []
    for site, details in (quality.get("sites") or {}).items():
        if details.get("status") == "ok":
            continue
        reasons = ",".join(details.get("reasons") or ["unknown"])
        fragment = f"{site}={details.get('status')}({reasons})"
        # Site-fatal errors have already passed through
        # site_fatal_error_message/site_fatal_result.  Retain one bounded cause
        # in Run.error_message so operators can diagnose a failed producer
        # without recovering it from an exception traceback.
        if details.get("site_fatal"):
            errors = details.get("errors") or []
            if errors:
                fragment += f": {str(errors[0])[:500]}"
        fragments.append(fragment)
    if not fragments:
        fragments.append("no requested scrape work produced a valid result")
    return f"run quality {status}: " + "; ".join(fragments)


def mark_scrape_request_terminal(
    session: Session,
    request_id: int,
    run: storage.Run,
    *,
    note: str | None = None,
) -> storage.ScrapeRequest | None:
    """Copy the authoritative scrape-phase terminal state to the UI queue.

    `note` — то, что `run` записал в заявку до сбора (pharmonline убран из
    прогона): причина прогона её не затирает, а встаёт перед ней — первым
    админ должен видеть, что случилось со сбором.
    """
    request = session.get(storage.ScrapeRequest, request_id)
    if request is None or request.tenant_id != run.tenant_id:
        return None
    request.run_id = run.id
    request.status = run.status
    request.completed_at = utcnow()
    request.error_message = "; ".join(m for m in (run.error_message, note) if m) or None
    session.commit()
    return request


def _unsaved_column_values(instance) -> dict[str, object]:
    """Значения колонок, изменённые на объекте и ещё не отправленные в базу.

    То же, что записал бы flush: колонка, чьё значение не отличается от
    прочитанного из базы, сюда не попадает. После упавшего flush возвращать
    нечего — SQLAlchemy сам сбрасывает объекты сессии.
    """
    state = inspect(instance)
    values: dict[str, object] = {}
    for prop in state.mapper.column_attrs:
        attribute = state.attrs[prop.key]
        if attribute.history.has_changes() and attribute.loaded_value is not NO_VALUE:
            values[prop.key] = attribute.loaded_value
    return values


def _write_failed_run_outcome(session: Session, run: storage.Run, run_id: int, record) -> None:
    """Записать итог упавшего прогона — на чистой транзакции.

    Сначала откат, всегда. Шаг, упавший на ошибке базы, оставляет сессию с
    транзакцией, в которой итог не записать: обработчик сбоя падал на
    собственном commit, и прогон оставался `running`, пока его часов через
    шесть не закрывал вотчер очереди — задним числом и без причины. Шаг,
    упавший в коде, оставляет в сессии недоделанное, и commit итога сохранял бы
    эту половину вместе с `failed`.

    Откат стирает и то, что выставлено на самом прогоне прямо перед исключением
    (причина отказа, `run_quality`), поэтому несохранённые поля прогона
    переносятся через него: снимаются до отката и ставятся обратно после — до
    `record()`, чтобы статус, выставленный перед сбоем, уступил итогу. Если
    упал flush, переносить уже нечего: объекты сессии SQLAlchemy сбросил сам.
    `record()` выставляет итог — статус, причину, время, заявку; commit делает
    эта функция. `run_id` берётся у вызывающего: после упавшего flush объект
    прогона просрочен, и чтение `run.id` само упало бы.

    Попыток две: если база не приняла запись (в том числе перенесённое поле),
    вторая пишет итог один. Если не прошла и она, прогон остаётся `running`:
    отказ ложится в журнал строкой `run_failure_not_recorded`, а вызывающий
    выходит с причиной, по которой упал сам прогон.

    Строки журнала здесь не должны срывать запись: журнал пишет в stdout, и при
    оборванном выводе (ssh без терминала, отменённый workflow) строка падает.
    """
    try:
        unsaved = _unsaved_column_values(run)
        try:
            session.rollback()
        except Exception as rollback_error:
            # Обычно это потерянное соединение: до сервера откат не дошёл, но
            # свою транзакцию сессия закрыла, и следующая начнётся на новом.
            with suppress(Exception):
                log.warning(
                    "run_failure_rollback_failed",
                    run_id=run_id,
                    error=f"{type(rollback_error).__name__}: {rollback_error}",
                )
        try:
            for key, value in unsaved.items():
                setattr(run, key, value)
            record()
            session.commit()
        except Exception as write_error:
            with suppress(Exception):
                log.warning(
                    "run_failure_write_retried",
                    run_id=run_id,
                    dropped_fields=sorted(unsaved),
                    error=f"{type(write_error).__name__}: {write_error}",
                )
            with suppress(Exception):
                session.rollback()
            record()
            session.commit()
    except Exception:
        with suppress(Exception):
            log.exception("run_failure_not_recorded", run_id=run_id)


def run_tenant_id_for_request(session: Session, request_id: int | None) -> int:
    """Resolve CLI run ownership from an active queue request."""
    if request_id is None:
        return 1
    request = session.get(storage.ScrapeRequest, request_id)
    if request is None:
        raise click.ClickException(f"scrape request #{request_id} not found")
    if request.status not in {"pending", "running"}:
        raise click.ClickException(f"scrape request #{request_id} is already {request.status}")
    if request.tenant_id != 1:
        raise click.ClickException(
            "Server-side scraping is not enabled for non-pilot tenants; request blocked."
        )
    return request.tenant_id


_FULL_CATALOG_MIN_BASELINE_FRACTION = 0.90


_ROUTE_CAUSE_MAX_LEN = 40
_MAX_CAUSE_KINDS_PER_SITE = 3


def _route_incomplete_causes(status) -> list[str]:
    """Every condition that makes this route fail verification; [] if it passes.

    Non-empty exactly when `_verify_full_catalog_results` would reject the route
    — the `fails` expression below is the gate, restated once. Everything after
    it only explains; it can never change the verdict.

    Reports ALL firing causes, not the first, and puts the scraper's own
    `abort_reason` first. Ordering by field position is actively wrong here:
    aloe sets `pages_skipped=total_card_failures` AND `item_failures=
    total_card_failures` (src/scrapers/aloe.py:616,627) — the same card-failure
    count in both — so reading `pages_skipped` first reports a parse failure as
    a pagination gap. Those two need opposite fixes (under-fetch → fix the
    scraper; parse failures at 99.9% coverage → this check is too strict), so a
    confident wrong label is worse than the blank we had.
    """
    if status is None:
        return ["missing_route_status"]

    count_mismatch = status.expected_items is not None and (
        status.raw_items != status.expected_items or status.parsed_items != status.expected_items
    )
    fails = (
        not status.complete
        or status.pages_skipped > 0
        or status.item_failures > 0
        or count_mismatch
    )
    if not fails:
        return []

    causes: list[str] = []
    if status.abort_reason:
        causes.append(str(status.abort_reason)[:_ROUTE_CAUSE_MAX_LEN])
    if status.item_failures > 0:
        causes.append("item_parse_failures")
    if status.pages_skipped > 0:
        causes.append("pages_skipped")
    if count_mismatch:
        causes.append("item_count_mismatch")
    return causes or ["incomplete"]


def _route_incomplete_reason(status) -> str | None:
    """Human-readable detail for one route, or None if it passes."""
    causes = _route_incomplete_causes(status)
    if not causes:
        return None
    detail = "+".join(causes)
    if status is not None and status.expected_pages is not None:
        detail += f"(pages={status.visited_pages}/{status.expected_pages})"
    return detail


def _verify_full_catalog_results(
    results: list[ScrapeResult],
    *,
    sites: list[str],
    expected_slugs: dict[str, list[str]],
    baselines: dict[str, int | None],
) -> tuple[bool, str]:
    """Verify an unbounded category scan with fail-closed route evidence."""
    from collections import Counter

    by_site = {result.site: result for result in results}
    missing_sites = [site for site in sites if site not in by_site]
    failed_sites: list[str] = []
    coverage_failures: list[str] = []
    zero_categories: dict[str, int] = {}
    incomplete_routes: dict[str, list[str]] = {}
    for site in sites:
        result = by_site.get(site)
        slugs = [str(slug) for slug in expected_slugs.get(site, []) if slug is not None]
        if result is None:
            continue
        if not slugs or not result.products or bool(result.errors):
            failed_sites.append(site)
        baseline = baselines.get(site) or 0
        if baseline > 0 and len(result.products) < baseline * _FULL_CATALOG_MIN_BASELINE_FRACTION:
            coverage_failures.append(site)
        zero_count = sum(
            1
            for slug in slugs
            if int(result.category_counts.get(slug, 0)) == 0
            and not (
                (status := result.route_statuses.get(slug)) is not None
                and status.complete
                and status.expected_items == 0
            )
        )
        if zero_count:
            zero_categories[site] = zero_count
        # Single source of truth for "is this route complete", so the reason we
        # report can never drift from the condition we fail on.
        # Single source of truth for "is this route complete", so the reason we
        # report can never drift from the condition we fail on.
        incomplete = [
            (slug, causes)
            for slug in slugs
            if (causes := _route_incomplete_causes(result.route_statuses.get(slug)))
        ]
        if incomplete:
            incomplete_routes[site] = incomplete

    verified = not (
        missing_sites
        or failed_sites
        or coverage_failures
        or zero_categories
        or incomplete_routes
    )
    if verified:
        return True, "complete_nonzero_routes_coverage_ok"
    zero_summary = ",".join(
        f"{site}:{count}" for site, count in sorted(zero_categories.items())
    )
    # Report WHY, not just how many — `aloe:6` told nobody anything. Aggregate by
    # cause KIND (no embedded counts, or every route would be its own bucket) and
    # keep only the top few per site: the column is varchar(300), and a blind
    # `reason[:300]` used to drop whole trailing SITES, losing information the
    # bare `aloe:40,zeytun:6` form had kept.
    def _site_summary(site: str, routes: list) -> str:
        kinds = Counter(cause for _slug, causes in routes for cause in causes)
        shown = kinds.most_common(_MAX_CAUSE_KINDS_PER_SITE)
        body = ",".join(f"{kind}x{count}" for kind, count in shown)
        if len(kinds) > len(shown):
            body += f",+{len(kinds) - len(shown)}more"
        return f"{site}:{len(routes)}[{body}]"

    incomplete_summary = ",".join(
        _site_summary(site, routes) for site, routes in sorted(incomplete_routes.items())
    )
    reason = (
        f"missing={','.join(missing_sites) or '-'};"
        f"failed={','.join(failed_sites) or '-'};"
        f"coverage={','.join(coverage_failures) or '-'};"
        f"zero_categories={zero_summary or '-'};"
        f"incomplete_routes={incomplete_summary or '-'}"
    )
    return False, reason[:300]


def _smoke_test_per_site_coverage(
    session: Session, results: list, run: storage.Run, drop_threshold: float = 0.5
) -> None:
    """Если сайт собрал <drop_threshold × среднее за 5 прошлых ok-runs — write AlertEvent.

    Защита от silent regressions типа run #18 где pharmonline собрал 96 vs обычные 231.
    Не валит run, только записывает warning в alert_events.

    Baseline berëт `Run.products_scraped` по historical ok-runs того же сайта.
    `products_scraped` стабильный счётчик «обработанных ScrapedProduct'ов» — он
    не зависит от того, full persist или diff-only writing snapshots. (Раньше
    считали `COUNT(snapshots) per run, site` через JOIN — после diff-only
    (2026-05-09) historical days с full persist давали ~100K, а текущий
    day = 1-5K → ложные срабатывания site_drop. Текущая версия использует
    products_scraped, который стабилен между режимами.)
    """
    from src.storage import AlertEvent, AlertRule, Product, Run
    from sqlalchemy import func, select, desc

    for result in results:
        site = result.site
        current = len(result.products) if hasattr(result, "products") else 0
        if current == 0:
            continue

        # P0.5 (PO Audit 2026-05-17): if current < 10% of known site catalog,
        # this is almost certainly a partial/cancelled scrape (GH Actions
        # timeout, user-cancelled workflow, network failure mid-run), NOT a
        # genuine "site dropped 93% of products". Раньше cancelled GH runs
        # давали 119/249 prods → smoke генерил false-positive «-93%» alerts
        # которые шумели в /alerts и Sentry.
        catalog_size = (
            session.scalar(select(func.count()).select_from(Product).where(Product.site == site))
            or 0
        )
        if catalog_size > 0 and current < 0.10 * catalog_size:
            log.info(
                "smoke_test_skipped_partial_run",
                site=site,
                current=current,
                catalog_size=catalog_size,
                reason="current<10%_of_catalog — likely cancelled/partial scrape",
            )
            continue

        # Среднее за прошлые 5 ok-runs, где этот сайт участвовал. Берём
        # `products_per_site.get(site)` если есть (точная per-site метрика,
        # добавлена 2026-05-11), иначе fallback на `products_scraped`.
        prev_runs = session.scalars(
            select(Run)
            .where(Run.status == "ok", Run.id < run.id, Run.sites_completed.contains(site))
            .order_by(desc(Run.id))
            .limit(5)
        ).all()
        prev_counts: list[int] = []
        for r in prev_runs:
            per_site = (r.products_per_site or {}).get(site)
            if per_site is not None and per_site > 0:
                prev_counts.append(per_site)
            elif (r.products_scraped or 0) > 0:
                # legacy run без products_per_site — берём total как
                # лучшее приближение (точнее sites_completed fail-safe-фильтр уже)
                prev_counts.append(r.products_scraped)
        if len(prev_counts) < 2:
            continue  # недостаточно истории
        avg = sum(prev_counts) / len(prev_counts)
        if avg <= 0:
            continue
        ratio = current / avg
        if ratio < drop_threshold:
            log.warning(
                "smoke_test_site_drop",
                site=site,
                current=current,
                avg=round(avg, 1),
                ratio=round(ratio, 2),
            )
            # Find or create site_drop rule
            rule = session.scalar(
                select(AlertRule).where(AlertRule.rule_type == "site_drop_smoke").limit(1)
            )
            if not rule:
                rule = AlertRule(
                    name="smoke_site_drop",
                    rule_type="site_drop_smoke",
                    params={},
                    channels=[],
                    cooldown_hours=6,
                    is_active=True,
                )
                session.add(rule)
                session.flush()
            # NOTE: AlertEvent НЕ имеет поля `run_id` — раньше тут падало
            # `'run_id' is an invalid keyword argument`. run_id зашит в
            # `dedup_key`, этого достаточно для трассируемости.
            session.add(
                AlertEvent(
                    rule_id=rule.id,
                    rule_type="site_drop_smoke",
                    dedup_key=f"site_drop_smoke|run={run.id}|site={site}",
                    severity="warning",
                    title=f"Site {site} собрал на {round((1 - ratio) * 100)}% меньше обычного",
                    detail=(
                        f"В этом прогоне site={site} собрал {current} товаров. "
                        f"Среднее за прошлые {len(prev_counts)} ok-runs: {round(avg)}. "
                        f"Возможно сменилась вёрстка или rate-limit."
                    ),
                    payload={"site": site, "current": current, "avg": round(avg, 1)},
                )
            )
        else:
            log.info("smoke_test_ok", site=site, current=current, avg=round(avg, 1))
    session.commit()


class _ObservedEntries:
    """Записи сбора, для которых прогон уже сохранил наблюдение.

    Команда `run` отдаёт каждую запись в `persist_results` дважды: колбэк по
    категориям — сразу после категории, финальный проход — в конце целиком и в
    порядке категорий. Финальный проход нужен: он пишет то, что мимо колбэка
    прошло (раздел, оборвавшийся на середине, — у aloe так регулярно обрывается
    `dermanlar`), и оставляет товару категорию последнего раздела. Но строка
    `offer_observations` на запись сбора должна быть одна. До 2026-10-07 их было
    две: 3,1 млн лишних строк из 6,5 млн.

    Запись — это объект `ScrapedProduct`, а не товар: один товар приходит из
    нескольких категорий отдельными записями (у aptekonline в среднем 3,5 на
    товар), и у каждой своё наблюдение. Поэтому сверка по объекту, а не по
    `(site, external_id)`. Отсюда требование к сборщикам: на каждую запись —
    свой объект, и после выдачи он не меняется. Один объект, выданный дважды,
    получит одно наблюдение.

    Объекты удерживаются: адрес освободившегося объекта Python отдаёт
    следующему, а результат сайта при фатальном сбое заменяется целиком
    (`site_fatal_result`) — без ссылки чужая запись могла бы получить адрес
    уже учтённой и остаться без наблюдения.
    """

    def __init__(self) -> None:
        self._by_id: dict[int, ScrapedProduct] = {}

    def add(self, products: list[ScrapedProduct]) -> None:
        for product in products:
            self._by_id[id(product)] = product

    def __contains__(self, product: object) -> bool:
        return self._by_id.get(id(product)) is product


_PERSIST_CHUNK = 200
"""Размер чанка для pre-fetch / flush / commit. Для SSH-туннеля к prod Postgres
важно держать INSERT'ы небольшими — на 1000-row INSERT с RETURNING туннель
давал `psycopg.OperationalError: SSL error: unexpected eof while reading`
(см. run_id=43, 2026-05-08). 200 безопасно при ~50KB SQL текста."""


def _snapshot_payload_changed(last: dict | None, sp: ScrapedProduct) -> bool:
    """True если цена/скидка/акция отличаются от последнего snapshot'а.

    None last → всегда True (нет истории, надо записать).
    """
    if last is None:
        return True
    return (
        last["price"] != sp.price
        or last["discount_price"] != sp.discount_price
        or last["discount_percent"] != sp.discount_percent
        or last["is_on_sale"] != sp.is_on_sale
        or last["promo_label"] != sp.promo_label
    )


def persist_results(
    session: Session,
    run: storage.Run,
    results: list[ScrapeResult],
    *,
    aloe_whole_catalog: bool = False,
    trusted_identity_observations: bool = False,
    observed: _ObservedEntries | None = None,
) -> int:
    """Записать сбор пачками; что и как пишется — в `_persist_chunks`.

    Пачки коммитит сама функция, поэтому недописанную она сама и откатывает:
    после любого исключения сессия остаётся рабочей, закоммиченные пачки — в
    базе, от недописанной не остаётся ничего. Вместе с ней откатывается и то,
    что вызывающий не закоммитил до вызова.

    Раньше отката не было. Колбэк `run` зовёт запись на каждую категорию, а
    сборщик его исключение ловит и идёт дальше: после одного сбоя базы следующие
    категории и финальный проход падали на той же сессии, обработчик сбоя не мог
    записать итог, и прогон оставался `running`.
    """
    try:
        return _persist_chunks(
            session,
            run,
            results,
            aloe_whole_catalog=aloe_whole_catalog,
            trusted_identity_observations=trusted_identity_observations,
            observed=observed,
        )
    except Exception:
        try:
            session.rollback()
        except Exception as rollback_error:
            # Обычно это потерянное соединение: до сервера откат не дошёл, но
            # свою транзакцию сессия закрыла. Причина сбоя — исключение записи.
            with suppress(Exception):
                log.warning(
                    "persist_rollback_failed",
                    error=f"{type(rollback_error).__name__}: {rollback_error}",
                )
        raise


def _persist_chunks(
    session: Session,
    run: storage.Run,
    results: list[ScrapeResult],
    *,
    aloe_whole_catalog: bool = False,
    trusted_identity_observations: bool = False,
    observed: _ObservedEntries | None = None,
) -> int:
    """Сохранить ScrapedProduct/Promo в БД, обновить last_seen_at, добавить snapshots.

    Diff-only persist (2026-05-09): для существующих товаров pre-fetch'им
    последний snapshot одной агрегатной SELECT'ой на чанк, и **INSERT'им
    новый snapshot только если цена/скидка/промо реально изменились**.
    Цены аптек редко меняются — в типичный прогон ~95% товаров без
    изменений, и пишутся в `price_snapshots` только реальные дельты. БД
    остаётся в 30-50× худее, persist через SSH-туннель — секунды, а не
    минуты. `products.last_seen_at` обновляется всегда (это и есть
    «видели сегодня»). Analyzer (`src/analyzer.py`) обновлён под эту
    семантику в той же поставке.

    Bulk-optimized (2026-05-08, второй заход): чанки по 200 продуктов внутри
    каждого ScrapeResult (приходят по одному на сайт, не на категорию!).
    Per-chunk: pre-fetch existing → pre-fetch latest snapshots → ORM
    `add_all + flush` для новых продуктов (нужен RETURNING id для FK) →
    Core `insert` для diff-snapshots → commit.

    `aloe_whole_catalog` — результат aloe есть полный сбор сайта, которому
    система верит (все разделы пройдены, качество в норме). Только такой сбор
    решает, кому достаётся строка, записанная под общим слагом
    (`_adopt_aloe_product_numbers`); решение необратимо, поэтому признак
    считает вызывающий — `run`, до записи.

    `observed` — записи, для которых этот прогон уже сохранил наблюдение. Таким
    записям строка `offer_observations` повторно не добавляется; всё остальное
    (карточка товара, сравнение цены) делается как обычно. Записи каждого
    закоммиченного чанка добавляются в `observed`. Без `observed` наблюдение
    пишется на каждую запись каждого вызова. Проход с
    `trusted_identity_observations` пишет строку всегда: отметку доверия к
    личности нельзя потерять из-за того, что запись уже учтена без неё.

    Returns: общее число spарсенных продуктов (НЕ записанных snapshot'ов —
    после diff-only snapshots может быть существенно меньше, чем products).
    """
    from sqlalchemy import func
    from sqlalchemy import insert as sa_insert

    from src import brand_resolver
    from src.brand_catalog import extract_brand
    from src.normalize import extract_dosage, extract_pack_size, normalize_name
    from src.product_observations import apply_product_observation

    def _compute_brand_verified(sp) -> str | None:
        """Настоящий бренд из АВТОРИТЕТНОГО источника (см. brand_resolver):
        aloe — уже чистое поле brand; pharmonline — токен бренда из slug;
        aptekonline — None здесь (заполняется отдельным backfill через page-JSON,
        т.к. category-API бренд не отдаёт)."""
        if sp.site == "aloe":
            return sp.brand
        if sp.site == "pharmonline":
            return brand_resolver.brand_from_pharmonline_slug(sp.url)
        return None

    total = 0
    for result in results:
        if not result.products and not result.promos:
            continue

        products = result.products
        if result.site == "pharmonline":
            from src.pharmonline_identity_isolation import (
                exclude_pending_products,
                lock_identity_writes,
                require_native_identity_continuity,
            )

            products = exclude_pending_products(session, products)
        if result.site == "aloe" and any(sp.identity_verified for sp in products):
            if _aloe_number_identity_active(session):
                waiting = _adopt_aloe_product_numbers(
                    session, products, whole_catalog=aloe_whole_catalog
                )
                if waiting:
                    products = [
                        sp
                        for sp in products
                        if not (sp.identity_verified and sp.external_id in waiting)
                    ]
                    # Товар собран, хотя и не записан: счётчик прогона — о сборе.
                    total += len(result.products) - len(products)
            else:
                products = _aloe_products_under_slug(session, products)
                total += len(result.products) - len(products)

        # === Чанкуем продукты внутри одного ScrapeResult ===
        for chunk_start in range(0, len(products), _PERSIST_CHUNK):
            chunk_products = products[chunk_start : chunk_start + _PERSIST_CHUNK]
            if result.site == "pharmonline":
                # Re-read pending identities after the same transaction lock
                # used by isolation. An earlier partial scrape/filter may have
                # finished before the conflict transaction committed.
                lock_identity_writes(session)
                chunk_products = exclude_pending_products(session, chunk_products)
                if not chunk_products:
                    session.commit()
                    continue
                require_native_identity_continuity(
                    session, chunk_products, tenant_id=run.tenant_id
                )
            if not chunk_products:
                continue

            # === Pre-fetch existing для этого чанка ===
            ext_ids_by_site: dict[str, list[str]] = {}
            for sp in chunk_products:
                ext_ids_by_site.setdefault(sp.site, []).append(sp.external_id)

            existing_by_key: dict[tuple[str, str], storage.Product] = {}
            for site, ext_ids in ext_ids_by_site.items():
                unique_ext_ids = list(set(ext_ids))
                rows = session.scalars(
                    select(storage.Product).where(
                        storage.Product.site == site,
                        storage.Product.external_id.in_(unique_ext_ids),
                    )
                ).all()
                for p in rows:
                    existing_by_key[(p.site, p.external_id)] = p

            # === Process: update existing in-place, queue new ===
            new_products: list[storage.Product] = []
            prepared: list[tuple] = []  # (sp, normalized, brand, dosage, pack)

            for sp in chunk_products:
                normalized = normalize_name(sp.name)
                # Скрейпер pharmonline/aptekonline почти не достаёт brand из
                # вёрстки → фолбэк на извлечение из названия по каталогу.
                brand = sp.brand or extract_brand(sp.name)
                bverified = _compute_brand_verified(sp)
                # Дозировка/пакет: если скрейпер не вернул, извлечём из имени.
                dosage = sp.dosage or extract_dosage(sp.name)
                pack = sp.pack_size or extract_pack_size(sp.name)
                prepared.append((sp, normalized, brand, dosage, pack))

                existing = existing_by_key.get((sp.site, sp.external_id))
                if existing:
                    existing.name = sp.name
                    existing.name_normalized = normalized
                    existing.brand = brand or existing.brand
                    # brand_verified: pharmonline/aloe обновляем; aptek (None
                    # здесь) НЕ затираем backfill-значение через `or existing`.
                    existing.brand_verified = bverified or existing.brand_verified
                    existing.manufacturer = sp.manufacturer or existing.manufacturer
                    existing.dosage = dosage or existing.dosage
                    existing.pack_size = pack or existing.pack_size
                    existing.image_url = sp.image_url or existing.image_url
                    existing.category = sp.category or existing.category
                    # Регрессия 2026-05-27: existing.url не обновлялся → 6238
                    # pharmonline-продуктов застряли на '/True' после фикса
                    # `path` vs `postQuery` в pharmonline_ddp. Свежие прогоны
                    # с правильным slug должны перезаписать broken URL.
                    # Пустой/None от скрейпера — keep existing (defensive).
                    existing.url = sp.url or existing.url
                    # Phase 2.1 — barcode never overwrites existing non-null
                    # (some scrape runs may temporarily lack the field).
                    if sp.barcode and not existing.barcode:
                        existing.barcode = sp.barcode
                    existing.last_seen_at = utcnow()
                else:
                    product = storage.Product(
                        site=sp.site,
                        external_id=sp.external_id,
                        url=sp.url,
                        name=sp.name,
                        name_normalized=normalized,
                        brand=brand,
                        brand_verified=bverified,
                        manufacturer=sp.manufacturer,
                        category=sp.category,
                        dosage=dosage,
                        pack_size=pack,
                        image_url=sp.image_url,
                        description=sp.description,
                        barcode=sp.barcode,
                    )
                    new_products.append(product)
                    existing_by_key[(sp.site, sp.external_id)] = product

            # === Flush новых продуктов (нужен RETURNING id для FK) ===
            if new_products:
                session.add_all(new_products)
                session.flush()

            # Identity and website-offer history are independent from diff-only
            # price snapshots, so every explicit scrape observation is stored.
            # Stored once: the final pass of `run` replays entries the category
            # callback has already observed, and must not add a second row.
            observed_at = utcnow()
            observations: list[storage.OfferObservation] = []
            for sp, _, _, _, _ in prepared:
                product = existing_by_key[(sp.site, sp.external_id)]
                observation = apply_product_observation(
                    product,
                    sp,
                    run_id=run.id,
                    observed_at=observed_at,
                )
                if trusted_identity_observations or observed is None or sp not in observed:
                    observations.append(observation)
            if trusted_identity_observations:
                for observation in observations:
                    observation.identity_verified = True
            session.add_all(observations)

            # === Pre-fetch latest snapshots — для diff-only решения ===
            existing_product_ids = [p.id for p in existing_by_key.values() if p.id is not None]
            latest_snapshots: dict[int, dict] = {}
            if existing_product_ids:
                # Subquery: latest captured_at per product_id (одна агрегатная
                # SELECT на чанк). PG умеет это эффективно через
                # btree(product_id) index + sort на маленькой выборке.
                latest_at_subq = (
                    select(
                        storage.PriceSnapshot.product_id,
                        func.max(storage.PriceSnapshot.captured_at).label("max_at"),
                    )
                    .where(storage.PriceSnapshot.product_id.in_(existing_product_ids))
                    .group_by(storage.PriceSnapshot.product_id)
                    .subquery()
                )
                latest_rows = session.scalars(
                    select(storage.PriceSnapshot)
                    .join(
                        latest_at_subq,
                        (storage.PriceSnapshot.product_id == latest_at_subq.c.product_id)
                        & (storage.PriceSnapshot.captured_at == latest_at_subq.c.max_at),
                    )
                    .order_by(storage.PriceSnapshot.product_id, storage.PriceSnapshot.id.desc())
                ).all()
                for snap in latest_rows:
                    # При одинаковом max_at последней считается запись с большим
                    # id — как у читателей (`storage._latest_snapshot_stmt`) и у
                    # подтверждения цен. Иначе сравнение шло бы с одной записью,
                    # а доверие получала бы другая.
                    if snap.product_id not in latest_snapshots:
                        latest_snapshots[snap.product_id] = {
                            "price": snap.price,
                            "discount_price": snap.discount_price,
                            "discount_percent": snap.discount_percent,
                            "is_on_sale": snap.is_on_sale,
                            "promo_label": snap.promo_label,
                        }

            # === Diff-only snapshots: insert только при изменении цены/скидки/промо ===
            snapshot_rows: list[dict] = []
            now = utcnow()
            for sp, _, _, _, _ in prepared:
                product = existing_by_key[(sp.site, sp.external_id)]
                last_data = latest_snapshots.get(product.id)
                if not _snapshot_payload_changed(last_data, sp):
                    # Цена та же — last_seen_at уже обновлён, snapshot не нужен.
                    total += 1
                    continue
                snapshot_rows.append(
                    {
                        "run_id": run.id,
                        "product_id": product.id,
                        "price": sp.price,
                        "discount_price": sp.discount_price,
                        "discount_percent": sp.discount_percent,
                        "is_on_sale": sp.is_on_sale,
                        "promo_label": sp.promo_label,
                        "captured_at": now,
                    }
                )
                # Товар, стоящий в пачке дважды (два раздела сайта), сравнивается
                # уже с этой записью: одна смена цены — одна запись.
                latest_snapshots[product.id] = {
                    "price": sp.price,
                    "discount_price": sp.discount_price,
                    "discount_percent": sp.discount_percent,
                    "is_on_sale": sp.is_on_sale,
                    "promo_label": sp.promo_label,
                }
                total += 1
            if snapshot_rows:
                session.execute(sa_insert(storage.PriceSnapshot), snapshot_rows)

            # === Commit per chunk — bounds transaction, friendly to SSH tunnel ===
            session.commit()
            if observed is not None:
                observed.add(chunk_products)

        # === Promos обычно мало (десятки), один batch ОК ===
        if result.promos:
            for promo in result.promos:
                session.add(
                    storage.Promo(
                        run_id=run.id,
                        site=promo.site,
                        title=promo.title,
                        description=promo.description,
                        image_url=promo.image_url,
                        landing_url=promo.landing_url,
                        valid_until=promo.valid_until,
                        raw_data=promo.raw_data or None,
                    )
                )
            session.commit()

    return total


@click.group()
@click.option("--log-level", default="INFO")
@click.pass_context
def cli(ctx: click.Context, log_level: str) -> None:
    """Pharmacy Monitor CLI."""
    _setup_logging(log_level)
    if site_profile.is_mirrored() and ctx.invoked_subcommand not in _MIRRORED_COMMANDS:
        raise click.ClickException(
            f"the {site_profile.PROFILE.name!r} instance mirrors the catalogue of "
            f"{site_profile.PROFILE.mirror_of!r}: {ctx.invoked_subcommand} is not run here"
        )


# Команды экземпляра, чей каталог — зеркало (src/mirror.py). Список разрешённых,
# а не запрещённых: новая команда сбора не должна открыться здесь сама.
_MIRRORED_COMMANDS = frozenset(
    {"init-db", "mirror", "alert", "tenant", "recipient", "notify", "health-check", "api"}
)


@cli.group("mirror")
def mirror_group() -> None:
    """Каталог из базы другого экземпляра (src/mirror.py, docs/AVROMED.md)."""


@mirror_group.command("sync")
@click.option("--force", is_flag=True, help="Сверить всё, даже если новых сборов не было.")
def mirror_sync(force: bool) -> None:
    """Подтянуть каталог, пары и цены; пересчитать сигналы и рекомендации."""
    from src import mirror

    if not site_profile.is_mirrored():
        raise click.ClickException("this instance collects its own catalogue")
    source_url = os.environ.get(mirror.SOURCE_ENV, "").strip()
    target_url = os.environ.get("DATABASE_URL", "").strip()
    if not source_url or not target_url:
        raise click.ClickException(f"{mirror.SOURCE_ENV} and DATABASE_URL must both be set")
    try:
        # До первой записи: база обязана быть своей, а не базой источника.
        storage.init_db()
        result = mirror.sync(source_url, target_url, force=force)
        click.echo(f"mirror: {result.status}")
        for name, (added, changed, removed) in result.changes.items():
            if added or changed or removed:
                click.echo(f"  {name}: +{added} ~{changed} -{removed}")
        if result.status == "source_busy":
            return
        with storage.make_session()() as session:
            published = mirror.publish(session)
        if published["runs"]:
            click.echo(
                f"published: runs={published['runs']} alerts={published['alerts']} "
                f"recommendations={published['actions']}"
            )
    except (mirror.MirrorError, storage.DatabaseOfAnotherProfile) as exc:
        raise click.ClickException(str(exc)) from exc


@mirror_group.command("grants")
@click.option("--role", required=True, help="Роль PostgreSQL экземпляра с зеркалом.")
@click.option("--apply", "apply_", is_flag=True, help="Исполнить, а не напечатать.")
def mirror_grants(role: str, apply_: bool) -> None:
    """Права роли в базе-источнике; запускает экземпляр, чей это каталог."""
    from src import mirror

    if site_profile.is_mirrored():
        raise click.ClickException("grants are given by the instance that owns the catalogue")
    try:
        sql = mirror.grants_sql(role)
        if not apply_:
            click.echo(sql, nl=False)
            return
        mirror.apply_grants(os.environ.get("DATABASE_URL", "").strip(), role)
        click.echo(f"granted: {role} reads the catalogue columns only")
    except (mirror.MirrorError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc


@cli.command("init-db")
def init_db_cmd() -> None:
    """Создать схему БД."""
    storage.init_db()
    click.echo("DB initialized.")


@cli.command("db-check")
@click.option("--fix", is_flag=True, help="Автоматически чинить orphans (удалять)")
def db_check_cmd(fix: bool) -> None:
    """Проверить целостность БД: orphan matches, NULL prices, висящие references.

    Запуск:
        pharmacy-monitor db-check          # только репорт
        pharmacy-monitor db-check --fix    # удалить orphan'ов

    Exit-code: 0 = OK, 1 = найдены проблемы (без --fix), 2 = ошибка SQL
    """
    from sqlalchemy import select as _s, func as _f, text

    storage.init_db()
    Session = storage.make_session()
    issues_found = 0

    with Session() as s:
        # 1. SQLite integrity_check
        if storage.make_engine().url.drivername.startswith("sqlite"):
            result = s.execute(text("PRAGMA integrity_check")).scalar()
            if result != "ok":
                click.echo(f"❌ SQLite integrity_check: {result}")
                sys.exit(2)
            click.echo("✓ SQLite integrity_check: ok")

        # 2. Orphan matches (без products)
        orphan_matches = s.scalars(_s(storage.Match).where(~storage.Match.products.any())).all()
        if orphan_matches:
            issues_found += len(orphan_matches)
            click.echo(f"⚠️  Orphan matches (без products): {len(orphan_matches)}")
            if fix:
                for m in orphan_matches:
                    s.delete(m)
                s.commit()
                click.echo(f"   → Удалено {len(orphan_matches)}")

        # 3. Snapshots с product_id ссылающимися на удалённый Product
        stale_snaps = s.scalar(
            text("""
            SELECT COUNT(*) FROM price_snapshots ps
            LEFT JOIN products p ON p.id = ps.product_id
            WHERE p.id IS NULL
        """)
        )
        if stale_snaps:
            issues_found += stale_snaps
            click.echo(f"⚠️  Snapshots с битой product_id: {stale_snaps}")
            if fix:
                s.execute(
                    text("""
                    DELETE FROM price_snapshots
                    WHERE product_id NOT IN (SELECT id FROM products)
                """)
                )
                s.commit()
                click.echo(f"   → Удалено {stale_snaps}")

        # 4. Products с canonical_id указывающим на удалённый Match
        stale_canon = s.scalar(
            text("""
            SELECT COUNT(*) FROM products p
            LEFT JOIN matches m ON m.id = p.canonical_id
            WHERE p.canonical_id IS NOT NULL AND m.id IS NULL
        """)
        )
        if stale_canon:
            issues_found += stale_canon
            click.echo(f"⚠️  Products с битой canonical_id: {stale_canon}")
            if fix:
                s.execute(
                    text("""
                    UPDATE products SET canonical_id = NULL
                    WHERE canonical_id NOT IN (SELECT id FROM matches)
                """)
                )
                s.commit()
                click.echo(f"   → Обнулено canonical_id в {stale_canon}")

        # 5. NULL prices (более 80% snapshots без price — подозрительно)
        total_snaps = s.scalar(_s(_f.count(storage.PriceSnapshot.id))) or 0
        null_prices = (
            s.scalar(
                _s(_f.count(storage.PriceSnapshot.id)).where(storage.PriceSnapshot.price.is_(None))
            )
            or 0
        )
        if total_snaps > 0:
            null_pct = null_prices / total_snaps * 100
            if null_pct > 80:
                issues_found += null_prices
                click.echo(f"⚠️  NULL prices: {null_prices}/{total_snaps} ({null_pct:.0f}%)")
            else:
                click.echo(f"✓ NULL prices в норме: {null_prices}/{total_snaps} ({null_pct:.1f}%)")

        # 6. Дубликаты Products (same site + same external_id) — должно быть 0 за счёт UniqueConstraint
        dup_products = count_duplicate_products(s)
        if dup_products:
            click.echo(f"❌ Duplicate products (site, external_id): {dup_products}")
            issues_found += dup_products

        # 7. Counts summary
        click.echo("")
        click.echo("📊 Summary:")
        for table in ["runs", "products", "matches", "price_snapshots", "alert_events"]:
            n = s.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar()
            click.echo(f"   {table:20s} {n}")

    if issues_found and not fix:
        click.echo(f"\n⚠️  Найдено {issues_found} проблем. Используй --fix чтобы исправить.")
        sys.exit(1)
    elif issues_found and fix:
        click.echo(f"\n✓ Исправлено {issues_found} проблем.")
    else:
        click.echo("\n✓ DB целостность: OK")


@cli.command("reap-stale-runs")
@click.option(
    "--max-age-hours",
    type=float,
    default=6.0,
    help="Mark unfinished runs older than N hours as failed.",
)
@click.option(
    "--reason",
    default="reaped stale unfinished run after interrupted/timeout process",
    help="Reason appended to run.error_message.",
)
def reap_stale_runs_cmd(max_age_hours: float, reason: str) -> None:
    """Mark orphaned runs without ``finished_at`` as failed.

    Intended for server watcher use after it confirms no scrape/rematch process
    is active. Does not kill processes.
    """
    storage.init_db()
    Session = storage.make_session()
    if not _hold_scrape_lock_until_command_exit(Session, wait=False):
        raise click.ClickException(
            "recovery refused: an active scrape/rematch producer holds the run lock"
        )
    with Session() as s:
        count = reap_stale_running_runs(s, max_age_hours=max_age_hours, reason=reason)
    click.echo(f"reaped {count} stale running run(s)")


def _read_health_alert_state(path: str) -> dict | None:
    """Read the persisted health-email state, rejecting malformed payloads."""
    import json

    try:
        state = json.loads(Path(path).read_text())
    except (FileNotFoundError, ValueError, OSError):
        return None
    if not isinstance(state, dict):
        return None

    def valid_timestamp(value) -> bool:
        if not isinstance(value, str) or not value.strip():
            return False
        try:
            datetime.fromisoformat(value)
        except ValueError:
            return False
        return True

    version = state.get("version")
    if type(version) is int and version == 2:
        status = state.get("status")
        signature = state.get("signature")
        last_sent_at = state.get("last_sent_at")
        if not valid_timestamp(last_sent_at):
            return None
        if status == "active":
            if not isinstance(signature, str) or not signature.strip():
                return None
            normalized = {
                "version": 2,
                "status": "active",
                "signature": signature,
                "last_sent_at": last_sent_at,
            }
            incident_started_at = state.get("incident_started_at")
            if "incident_started_at" in state and not valid_timestamp(incident_started_at):
                return None
            if "incident_started_at" in state:
                normalized["incident_started_at"] = incident_started_at
            return normalized
        if status == "ok":
            if signature is not None:
                return None
            normalized = {
                "version": 2,
                "status": "ok",
                "signature": None,
                "last_sent_at": last_sent_at,
            }
            if "recovered_signature" in state:
                recovered_signature = state.get("recovered_signature")
                if recovered_signature is not None and not isinstance(recovered_signature, str):
                    return None
                normalized["recovered_signature"] = recovered_signature
            recovered_at = state.get("recovered_at")
            if "recovered_at" in state and not valid_timestamp(recovered_at):
                return None
            if "recovered_at" in state:
                normalized["recovered_at"] = recovered_at
            return normalized
        return None

    # Legacy v1 had no explicit version/status and stored only signature+sent_at.
    if "version" in state or "status" in state:
        return None
    signature = state.get("signature")
    sent_at = state.get("sent_at")
    if not isinstance(signature, str) or not signature.strip() or not valid_timestamp(sent_at):
        return None
    return {"signature": signature, "sent_at": sent_at}


def _write_health_alert_state(path: str, state: dict) -> None:
    """Atomically persist health-email state.

    The temporary file is created beside the destination, so ``os.replace`` is
    atomic on the same filesystem. A write failure remains fail-open: the next
    hourly check retries the notification instead of losing an incident.
    """
    import json
    import tempfile

    temp_path: Path | None = None
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=p.parent,
            prefix=f".{p.name}.",
            suffix=".tmp",
            delete=False,
        ) as temp_file:
            temp_path = Path(temp_file.name)
            json.dump(state, temp_file, sort_keys=True, separators=(",", ":"))
            temp_file.flush()
            os.fsync(temp_file.fileno())
        os.replace(temp_path, p)
        temp_path = None
    except OSError as e:
        log.warning("health_alert_state_write_failed", path=path, error=str(e))
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _dispatch_health_alert_email(
    report,
    *,
    alert_state_file: str,
    reminder_hours: float,
    now=None,
    min_severity: str = "critical",
) -> str | None:
    """Send one state-machine transition email and persist it after success.

    Письмо видит только проблемы не ниже `min_severity` (`alert_mail_view`);
    по умолчанию — только критические (решение владельца 2026-11-03).
    """
    from src.health import (
        HealthReport,
        alert_mail_view,
        alert_signature,
        alert_state_was_mailable,
        health_alert_decision,
        health_alert_state_after,
        render_alert_html,
    )

    transition_at = now or utcnow()
    last_state = _read_health_alert_state(alert_state_file)
    full_report = report
    report = alert_mail_view(full_report, min_severity)
    decision = health_alert_decision(
        report,
        last_state,
        now=transition_at,
        reminder_hours=reminder_hours,
    )
    if decision.action is None:
        return None
    if (
        decision.action == "incident"
        and isinstance(last_state, dict)
        and last_state.get("version") == 2
        and last_state.get("status") == "active"
        and last_state.get("signature") == alert_signature(full_report)
    ):
        # Тот же инцидент, только его подпись записал прежний порог (вместе с
        # предупреждениями). Переписать подпись, не отправляя письма: иначе
        # первая проверка после смены порога повторила бы письмо о том же.
        _write_health_alert_state(
            alert_state_file, {**last_state, "signature": decision.signature}
        )
        return None
    if decision.action == "recovery" and not alert_state_was_mailable(last_state, min_severity):
        # Инцидент из одних предупреждений открыл прежний порог: о нём больше не
        # пишем, значит и «восстановлено» слать не о чем. Состояние закрывается
        # молча; last_sent_at — время последнего настоящего письма.
        _write_health_alert_state(
            alert_state_file,
            {
                "version": 2,
                "status": "ok",
                "signature": None,
                "recovered_signature": decision.previous_signature,
                "recovered_at": transition_at.isoformat(),
                "last_sent_at": last_state.get("last_sent_at") or transition_at.isoformat(),
            },
        )
        return None

    subject = (
        f"{site_profile.APP_NAME} — RECOVERED"
        if decision.action == "recovery"
        else f"{site_profile.APP_NAME} — {report.status.upper()}"
    )
    html_body = render_alert_html(report)
    left_out = [i for i in full_report.issues if i not in report.issues]
    if decision.action == "recovery" and left_out:
        # Критического больше нет, а предупреждения остались: «All checks pass»
        # было бы неправдой — письмо их называет.
        html_body = render_alert_html(
            HealthReport(
                status="ok",
                issues=left_out,
                last_run_id=report.last_run_id,
                last_run_at=report.last_run_at,
                last_run_status=report.last_run_status,
            ),
            note="Критических проблем больше нет. Остались предупреждения — "
            "письмом о них не пишем:",
        )
    delivered = notifier.send_email(subject=subject, html_body=html_body)
    if delivered is not True:
        raise RuntimeError("health email was not delivered: SMTP is not configured")
    next_state = health_alert_state_after(decision, last_state, now=transition_at)
    _write_health_alert_state(alert_state_file, next_state)
    return decision.action


@cli.command("health-check")
@click.option(
    "--max-age-hours",
    type=int,
    default=26,
    help="Порог «данные устарели» для сайта без объявленного ритма (часы). Сайтам из "
    "src/cadence.py порог задаёт их ритм; тревогу «давно не было прогонов» опция "
    "может только отодвинуть.",
)
@click.option(
    "--min-products",
    type=int,
    default=1,
    help="Алерт если последний прогон собрал меньше N товаров",
)
@click.option(
    "--alert-email",
    is_flag=True,
    help="Отправить email-алерт получателям (с какой важности — --alert-min-severity)",
)
@click.option(
    "--alert-min-severity",
    type=click.Choice(["warning", "critical"]),
    default="critical",
    show_default=True,
    help="С какой важности проблема идёт письмом. Предупреждения по умолчанию "
    "письмом не идут (решение владельца 2026-11-03): они видны в выводе команды, "
    "на дашборде и в /status",
)
@click.option(
    "--quiet-on-ok",
    is_flag=True,
    help="Без вывода если статус ok (для cron — пишет только при проблемах)",
)
@click.option(
    "--alert-cooldown-hours",
    type=float,
    default=24.0,
    help="Напоминать о ТОМ ЖЕ активном инциденте раз в N часов (деф. 24)",
)
@click.option(
    "--alert-state-file",
    envvar="HEALTH_ALERT_STATE_FILE",
    default="data/health_alert_state.json",
    help="Файл состояния для дедупа алертов (env HEALTH_ALERT_STATE_FILE)",
)
def health_check_cmd(
    max_age_hours: int,
    min_products: int,
    alert_email: bool,
    alert_min_severity: str,
    quiet_on_ok: bool,
    alert_cooldown_hours: float,
    alert_state_file: str,
) -> None:
    """Проверить здоровье системы: stale/failed/empty/site-drop. Exit-code 0=ok, 1=warning, 2=critical."""
    from src.health import check_health

    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        report = check_health(s, max_age_hours=max_age_hours, min_products=min_products)

    quiet_healthy = report.status == "ok" and quiet_on_ok
    if not quiet_healthy:
        sev_emoji = {"ok": "✓", "warning": "⚠️", "critical": "🔴"}
        click.echo(
            f"{sev_emoji[report.status]} {report.status.upper()} — "
            f"last run #{report.last_run_id} ({report.last_run_status}) "
            f"at {report.last_run_at}"
        )
        for i in report.issues:
            click.echo(f"  [{i.severity}] {i.code}: {i.message}")

    # Do not return early on quiet+OK: an active incident still needs one
    # recovery email and an atomic transition to the healthy state.
    if alert_email:
        try:
            action = _dispatch_health_alert_email(
                report,
                alert_state_file=alert_state_file,
                reminder_hours=alert_cooldown_hours,
                min_severity=alert_min_severity,
            )
            if not quiet_healthy:
                if action == "incident":
                    click.echo("→ Email-алерт отправлен")
                elif action == "reminder":
                    click.echo("→ Email-напоминание отправлено")
                elif action == "recovery":
                    click.echo("→ Email о восстановлении отправлен")
                elif (
                    report.status != "ok"
                    and alert_min_severity == "critical"
                    and not any(i.severity == "critical" for i in report.issues)
                ):
                    click.echo("→ Email не отправляется: письмом идут только критические проблемы")
                elif report.status != "ok":
                    click.echo(
                        f"→ Email подавлен (напоминание раз в {alert_cooldown_hours}ч — "
                        "инцидент не изменился)"
                    )
        except Exception as e:
            click.echo(f"⚠️ Не удалось отправить health email: {e}", err=True)

    if quiet_healthy:
        return

    # Exit code для cron-логики
    sys.exit({"ok": 0, "warning": 1, "critical": 2}[report.status])


# ============================================================================
# API — REST для интеграции с ERP клиента
# ============================================================================


@cli.command("api")
@click.option("--port", type=int, default=8080)
@click.option("--host", default="127.0.0.1")
def api_cmd(port: int, host: str) -> None:
    """Запустить REST API (FastAPI + uvicorn) для интеграции с ERP.

    Endpoints:
      GET  /health
      GET  /api/v1/alerts/recent
      GET  /api/v1/products
      GET  /api/v1/comparisons
      GET  /api/v1/margin
      POST /api/v1/inventory/stock      (bulk push from ERP)
      POST /api/v1/inventory/prices     (bulk push from ERP)

    Auth: установить PHARMACY_API_KEY в .env, передавать как X-API-Key header.
    """
    import uvicorn

    storage.init_db()
    if not os.environ.get("PHARMACY_API_KEY"):
        click.echo(
            "⚠️  PHARMACY_API_KEY не задан в .env — API будет отказывать всем запросам "
            "с 503. Добавь любой случайный токен."
        )
    click.echo(f"🚀 API запущен на http://{host}:{port}")
    click.echo(f"   Docs (OpenAPI): http://{host}:{port}/docs")
    uvicorn.run("src.api:app", host=host, port=port, log_level="info")


# ============================================================================
# INVENTORY — остатки + закупочные цены + маржа
# ============================================================================


@cli.group("inventory")
def inventory_group() -> None:
    """Остатки на складе и закупочные цены — agency-mode."""


@inventory_group.command("import-stock")
@click.argument("csv_path", type=click.Path(exists=True, dir_okay=False))
@click.option("--source", default="manual_csv", help="Метка источника (для мульти-импорта)")
def inv_import_stock(csv_path: str, source: str) -> None:
    """Импорт CSV с остатками: sku,qty,name."""
    from pathlib import Path

    from src.inventory import import_stock_from_csv

    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        result = import_stock_from_csv(s, Path(csv_path), source=source)
    click.echo(
        f"OK: total={result.total} matched={result.matched_to_product} unmatched={result.unmatched}"
    )


@inventory_group.command("import-prices")
@click.argument("csv_path", type=click.Path(exists=True, dir_okay=False))
@click.option("--source", default="manual_csv")
def inv_import_prices(csv_path: str, source: str) -> None:
    """Импорт закупочных цен: sku,supplier_name,purchase_price,currency,name."""
    from pathlib import Path

    from src.inventory import import_supplier_prices_from_csv

    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        result = import_supplier_prices_from_csv(s, Path(csv_path), source=source)
    click.echo(
        f"OK: total={result.total} matched={result.matched_to_product} unmatched={result.unmatched}"
    )


@inventory_group.command("margin-report")
@click.option("--limit", type=int, default=20)
def inv_margin_report(limit: int) -> None:
    """Топ-товаров по марже (sale - purchase)."""
    from src.inventory import margin_report

    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        rows = margin_report(s)
        if not rows:
            click.echo("(нет данных — нужны и snapshots, и закупочные цены)")
            return
        for r in rows[:limit]:
            stock_emoji = "📦" if r.in_stock else "⏸️"
            click.echo(
                f"  {stock_emoji} {r.name[:50]:50s} "
                f"sale={r.sale_price:>7.2f}  buy={r.purchase_price:>7.2f}  "
                f"margin={r.margin_azn:>+6.2f} ({r.margin_pct:>+5.1f}%)"
            )


# ============================================================================
# TENANTS — multi-tenant скелет (Q2 SaaS-trek)
# ============================================================================


@cli.group("tenant")
def tenant_group() -> None:
    """Multi-tenant: тенанты, пользователи, magic-link auth (скелет Q2)."""


@tenant_group.command("init-default")
def tenant_init_default() -> None:
    """Создать default-тенант (pharmonline) если его нет.

    Backward-compat: все существующие данные (без tenant_id) принадлежат default.
    Запускается автоматически при `init-db`, но можно дёрнуть руками.
    """
    from src import tenants as t_mod

    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        t = t_mod.get_or_create_default(s)
        click.echo(f"OK: tenant #{t.id} {t.slug} ({t.name})")


@tenant_group.command("add")
@click.argument("slug")
@click.argument("name")
@click.option("--client-site", default=None)
@click.option("--plan", default="trial", type=click.Choice(["trial", "basic", "pro"]))
def tenant_add(slug: str, name: str, client_site: str | None, plan: str) -> None:
    """Создать нового тенанта."""
    from src import tenants as t_mod

    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        try:
            t = t_mod.create_tenant(s, slug, name, client_site=client_site, plan=plan)
            click.echo(f"OK: #{t.id} {t.slug} ({t.name}) plan={t.plan}")
        except ValueError as e:
            raise click.ClickException(str(e))


@tenant_group.command("list")
def tenant_list() -> None:
    """Список тенантов."""
    from src import tenants as t_mod

    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        rows = t_mod.list_tenants(s, active_only=False)
        if not rows:
            click.echo("(нет — запусти `tenant init-default`)")
            return
        for t in rows:
            mark = "✓" if t.is_active else "✗"
            click.echo(
                f"  [{mark}] #{t.id:3d} {t.slug:25s} {t.name:30s} "
                f"plan={t.plan:8s} site={t.client_site or '—'}"
            )


@tenant_group.command("add-user")
@click.argument("tenant_slug")
@click.argument("email")
@click.option("--name", default=None)
@click.option("--role", default="admin", type=click.Choice(["admin", "viewer"]))
def tenant_add_user(tenant_slug: str, email: str, name: str | None, role: str) -> None:
    """Добавить пользователя в тенант."""
    from src import tenants as t_mod

    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        t = t_mod.get_tenant(s, tenant_slug)
        if not t:
            raise click.ClickException(f"Tenant not found: {tenant_slug}")
        u = t_mod.add_user(s, t.id, email, name=name, role=role)
        click.echo(f"OK: user #{u.id} {u.email} role={u.role}")


@tenant_group.command("issue-token")
@click.argument("email")
@click.option("--ttl-min", type=int, default=30)
def tenant_issue_token(email: str, ttl_min: int) -> None:
    """Выпустить magic-link токен (для тестов SaaS-auth)."""
    from src import tenants as t_mod

    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        token = t_mod.issue_magic_token(s, email, ttl_minutes=ttl_min)
        if token:
            click.echo(f"Token: {token}")
            click.echo("(в продакшене — отправить ссылкой в email)")
        else:
            click.echo(f"Юзер {email} не найден или неактивен")


# ============================================================================
# ALERTS — правила + dispatch
# ============================================================================


@cli.group("alert")
def alert_group() -> None:
    """Управление алертами."""


_RULE_TYPES = (
    "undercut_threshold",
    "price_drop_pct",
    "price_change_pct",
    "new_product",
    "promo_started",
    "price_raise_opportunity",
)


@alert_group.command("add-rule")
@click.argument("rule_type", type=click.Choice(_RULE_TYPES))
@click.option("--name", default=None, help="Имя правила (по умолчанию = тип)")
@click.option("--min-pct", type=float, default=None, help="Порог % для threshold-правил")
@click.option(
    "--site",
    type=click.Choice(list(site_profile.SITES)),
    default=None,
    help="Ограничить правило одним сайтом",
)
@click.option(
    "--channels",
    default="email",
    help="Список каналов через запятую: email,telegram",
)
@click.option("--cooldown-hours", type=int, default=12)
def alert_add_rule(
    rule_type: str,
    name: str | None,
    min_pct: float | None,
    site: str | None,
    channels: str,
    cooldown_hours: int,
) -> None:
    """Создать новое правило алерта."""
    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        params: dict = {}
        if min_pct is not None:
            params["min_pct"] = min_pct
        if site:
            params["site"] = site
        rule = storage.AlertRule(
            name=name or rule_type,
            rule_type=rule_type,
            params=params,
            channels=[c.strip() for c in channels.split(",") if c.strip()],
            cooldown_hours=cooldown_hours,
            is_active=True,
        )
        s.add(rule)
        s.commit()
        click.echo(
            f"OK: rule #{rule.id} {rule.rule_type} params={rule.params} "
            f"channels={rule.channels} cooldown={cooldown_hours}h"
        )


@alert_group.command("list-rules")
@click.option("--all", "show_all", is_flag=True, help="Включая выключенные")
def alert_list_rules(show_all: bool) -> None:
    """Список настроенных правил."""
    storage.init_db()
    Session = storage.make_session()
    from sqlalchemy import select

    with Session() as s:
        stmt = select(storage.AlertRule).order_by(storage.AlertRule.id)
        if not show_all:
            stmt = stmt.where(storage.AlertRule.is_active.is_(True))
        rows = s.scalars(stmt).all()
        if not rows:
            click.echo("(нет правил — добавь через `alert add-rule TYPE`)")
            return
        for r in rows:
            mark = "✓" if r.is_active else "✗"
            click.echo(
                f"  [{mark}] #{r.id:3d} {r.rule_type:28s} {r.name:30s} "
                f"params={r.params} channels={r.channels} cd={r.cooldown_hours}h"
            )


@alert_group.command("remove-rule")
@click.argument("rule_id", type=int)
def alert_remove_rule(rule_id: int) -> None:
    """Удалить правило."""
    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        r = s.get(storage.AlertRule, rule_id)
        if not r:
            click.echo(f"Not found: #{rule_id}")
            return
        s.delete(r)
        s.commit()
        click.echo(f"OK: removed #{rule_id}")


@alert_group.command("evaluate")
@click.option(
    "--dispatch",
    is_flag=True,
    help="Не только посчитать, но и отправить по каналам (email/telegram)",
)
@click.option(
    "--rule-id",
    type=int,
    multiple=True,
    help="Прогнать только указанные правила (можно несколько)",
)
def alert_evaluate(dispatch: bool, rule_id: tuple[int, ...]) -> None:
    """Прогнать движок алертов вручную."""
    from src import alerts as alerts_mod

    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        fired = alerts_mod.evaluate_rules(s, rule_ids=list(rule_id) if rule_id else None)
        click.echo(f"Сработало: {len(fired)}")
        for ev in fired:
            click.echo(f"  [{ev.severity}] {ev.rule_type}: {ev.title[:80]}")
        if dispatch and fired:
            from src import notifications as notif_mod

            results = notif_mod.dispatch_events_batch(s, fired)
            click.echo(f"  → отправлено одним письмом: {results}")


@alert_group.command("recent")
@click.option("--limit", type=int, default=20)
def alert_recent(limit: int) -> None:
    """Последние сработавшие events."""
    from sqlalchemy import desc, select as sa_select

    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        events = s.scalars(
            sa_select(storage.AlertEvent).order_by(desc(storage.AlertEvent.created_at)).limit(limit)
        ).all()
        if not events:
            click.echo("(нет событий)")
            return
        for ev in events:
            click.echo(
                f"  {ev.created_at.strftime('%Y-%m-%d %H:%M')}  "
                f"[{ev.severity:8s}] {ev.rule_type:28s} {ev.title[:60]}"
            )


# ============================================================================
# TELEGRAM — registration helper + test send
# ============================================================================


@cli.group("telegram")
def telegram_group() -> None:
    """Telegram бот: регистрация, тест-отправка."""


@telegram_group.command("poll")
@click.option(
    "--once",
    is_flag=True,
    help="Один раз получить getUpdates и выйти (для register-flow)",
)
def telegram_poll(once: bool) -> None:
    """Poll Telegram bot — показать последние сообщения с chat_id'ами.

    Использование: попроси клиента написать боту любое сообщение, потом запусти
    эту команду чтобы увидеть его chat_id и привязать через `recipient update`.
    """
    from src import notifier

    updates = notifier.telegram_get_updates()
    if not updates:
        click.echo("Нет новых сообщений. Попроси клиента написать боту /start.")
        return
    for u in updates:
        msg = u.get("message") or u.get("edited_message") or {}
        chat = msg.get("chat") or {}
        from_ = msg.get("from") or {}
        text = msg.get("text") or "<no text>"
        click.echo(
            f"  chat_id={chat.get('id')}  "
            f"from={from_.get('username') or from_.get('first_name')}  "
            f"text={text[:60]!r}"
        )


@telegram_group.command("send-test")
@click.argument("chat_id")
@click.option("--text", default="🧪 Тест-сообщение от Pharmacy Monitor")
def telegram_send_test(chat_id: str, text: str) -> None:
    """Отправить тестовое сообщение по chat_id."""
    from src import notifier

    ok = notifier.send_telegram_message(chat_id, text)
    click.echo("OK" if ok else "FAIL — проверь TELEGRAM_BOT_TOKEN и chat_id")


@telegram_group.command("run-bot")
@click.option(
    "--timeout",
    type=int,
    default=30,
    help="Long-poll timeout (сек). На VPS ставь 30+",
)
def telegram_run_bot(timeout: int) -> None:
    """Запустить Telegram-бот в режиме long-polling.

    Слушает команды /start /today /alerts /status /help.
    Завершить: Ctrl+C. На VPS поднимается через systemd как отдельный сервис.
    """
    from src.telegram_bot import run_polling

    storage.init_db()
    click.echo("🤖 Telegram bot запущен. Ctrl+C для выхода.")
    run_polling(poll_timeout=timeout)


# ─── Standalone digest command ───────────────────────────────────────────────


@cli.command("digest")
@click.option(
    "--top", "top_n", type=int, default=20, show_default=True, help="Топ-N алертов в письме."
)
@click.option(
    "--window", "window_hours", type=int, default=24, show_default=True, help="Окно выборки, часов."
)
@click.option("--dry-run", is_flag=True, help="Вывести preview в stdout, не отправлять.")
def digest_cmd(top_n: int, window_hours: int, dry_run: bool) -> None:
    """Отправить daily digest (топ-N алертов за последние window_hours часов).

    Запускается systemd timer pharmacy-monitor-digest@daily.timer в 05:00 UTC
    (09:00 Baku). При 0 событий — письмо не отправляется.
    """
    from src.digest import send_daily_digest

    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        n = send_daily_digest(s, window_hours=window_hours, top_n=top_n, dry_run=dry_run)
        if n:
            click.echo(f"OK: digest sent, {n} events")
        else:
            click.echo("Skipped: no events in window" if not dry_run else f"[dry-run] {n} events")


# ─── Notifications: digest commands (W9) ─────────────────────────────────────


@cli.group("notify")
def notify_group() -> None:
    """Notification dispatch — daily/weekly digest, manual sends."""


@notify_group.command("digest")
@click.argument("kind", type=click.Choice(["daily", "weekly"]))
@click.option("--tenant-id", type=int, default=1, help="Send digest for this tenant only")
@click.option(
    "--dry-run",
    is_flag=True,
    help="Собрать письма и показать в логе тему, размер и число строк, ничего не отправляя; "
    "у суточного письма — ещё числа о разнице цен и размер вложения",
)
@click.option(
    "--only",
    "only_email",
    default=None,
    help="Отправить только этому получателю (из включивших дайджест) — посмотреть письмо, "
    "не трогая остальных",
)
@click.option(
    "--locale",
    type=click.Choice(["ru", "az", "en"]),
    default="ru",
    show_default=True,
    help="Язык Excel-вложения суточного письма. Текст письма всегда русский, как у всех "
    "писем системы; у недельного дайджеста вложения нет",
)
def notify_digest(
    kind: str, tenant_id: int, dry_run: bool, only_email: str | None, locale: str
) -> None:
    """Send digest email to opted-in users for the tenant.

    Daily — утреннее письмо: разница цен между сайтом клиента и конкурентами на
    сейчас (числа и Excel со страницы сравнения во вложении) и события за 24
    часа; уходит и без событий. Weekly — события за 7 дней. Получатели —
    `tenant_users` с daily_digest=True / weekly_digest=True.

    Суточное письмо кончается кодом 1, если отчёт о ценах не собрался (даже
    когда письмо с событиями ушло без него), почтовый сервер не принял письмо
    ни у одного получателя или `--only` не нашёл такого адреса среди включивших
    дайджест. Сначала отправляется всё, что можно.

    Расписание — systemd-таймеры infra/systemd/pharmacy-monitor-digest-daily.timer
    и pharmacy-monitor-digest-weekly.timer.
    """
    from src import notifications

    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        if kind == "weekly":
            sent = notifications.send_weekly_digest(
                s, tenant_id=tenant_id, only_email=only_email, dry_run=dry_run
            )
            if dry_run:
                click.echo(f"[dry-run] {kind} digest: {sent} recipients, nothing sent")
            else:
                click.echo(f"OK: {kind} digest sent to {sent} recipients")
            return

        outcome = notifications.send_daily_letter(
            s, tenant_id=tenant_id, only_email=only_email, dry_run=dry_run, locale=locale
        )
        if only_email is not None and outcome.no_recipients:
            # Опечатка в адресе не должна выглядеть как «письмо ушло». Сам адрес
            # не печатаем: вывод команды маска журнала не трогает.
            raise click.ClickException(
                "получателя с таким адресом среди включивших суточный дайджест нет — "
                "письмо не отправлено"
            )
        problems = outcome.problems
        got = f"принято у {outcome.accepted} из {outcome.recipients} получателей"
        if dry_run:
            summary = f"[dry-run] daily digest: {outcome.sent} recipients, nothing sent"
        elif not outcome.recipients:
            summary = "OK: daily digest sent to 0 recipients"
        elif outcome.accepted == outcome.recipients:
            summary = f"OK: daily digest: {got}"
        elif outcome.accepted:
            # Без «OK»: письмо ушло не всем. Код при этом 0 — письмо ушло; о
            # непринятых health скажет админу сам (daily_letter_partly_delivered).
            summary = f"daily digest: {got} — кому не ушло, см. digest_email_failed в журнале"
        else:
            summary = f"daily digest: {got}"
        click.echo(summary.removeprefix("OK: ") if problems else summary)
        if problems:
            # Ненулевой код: юнит таймера должен показать сбой, а не тихое утро.
            # Трассировка сбоя отчёта уже в журнале (digest_price_report_failed).
            raise click.ClickException("; ".join(problems))


@notify_group.command("test")
@click.option(
    "--email", "email_to", default=None, help="Override-получатель (default: DB/EMAIL_TO)"
)
@click.option(
    "--chat-id", "chat_id", default=None, help="Telegram chat_id (default: TELEGRAM_CHAT_ID)"
)
def notify_test(email_to: str | None, chat_id: str | None) -> None:
    """Smoke-тест доставки алертов: шлёт тест-письмо + Telegram, репортит каждый канал.

    Запускать ПОСЛЕ configure-integrations.sh для проверки ключей. Неконфигурированные
    каналы помечаются 'skipped' (не ошибка). Пример (на проде):
        pharmacy-monitor notify test
    """
    import os

    from src import notifier

    # ── Email ──
    if os.environ.get("SMTP_HOST"):
        try:
            notifier.send_email(
                subject="🧪 Pharmacy Monitor — тест доставки",
                html_body="<p>Если вы это видите — SMTP настроен корректно.</p>",
                to=[email_to] if email_to else None,
            )
            click.echo("email:    OK (отправлено)")
        except notifier.EmailDeliveryError as e:
            # Ответ сервера — только здесь, оператору в терминал; в журнале его
            # нет. Адреса из него вырезаны.
            click.echo(f"email:    FAIL — {e}: {e.server_reply}")
        except Exception as e:
            click.echo(f"email:    FAIL — {e}")
    else:
        click.echo("email:    skipped (SMTP_HOST не задан)")

    # ── Telegram ──
    cid = chat_id or os.environ.get("TELEGRAM_CHAT_ID")
    if not os.environ.get("TELEGRAM_BOT_TOKEN"):
        click.echo("telegram: skipped (TELEGRAM_BOT_TOKEN не задан)")
    elif not cid:
        click.echo("telegram: skipped (нет chat_id — задай TELEGRAM_CHAT_ID или --chat-id)")
    else:
        ok = notifier.send_telegram_message(
            cid, "🧪 Pharmacy Monitor — тест доставки. Если видите это — Telegram настроен."
        )
        click.echo("telegram: OK" if ok else "telegram: FAIL — проверь токен/chat_id")


@cli.command("ai-crawl")
@click.option(
    "--site",
    # Запасной обходчик написан только для аптечных сайтов: у экземпляра с
    # другим профилем выбирать не из чего.
    type=click.Choice([site for site in AI_CRAWLER_BY_SITE if site in site_profile.SITES]),
    required=True,
    help="Сайт для AI-обхода (sitemap + LLM extraction)",
)
@click.option(
    "--max-urls",
    type=int,
    default=200,
    help="Макс. URL за сессию (default 200; на больших сайтах >1000 = ~$1-3)",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Только discover URLs + heuristic-классификация, без LLM-extract (бесплатно).",
)
@click.option(
    "--budget-usd",
    type=float,
    default=None,
    help="Override env AI_CRAWL_BUDGET_USD. Crawl аборт когда лимит превышен.",
)
def ai_crawl_cmd(
    site: str,
    max_urls: int,
    dry_run: bool,
    budget_usd: float | None,
) -> None:
    """AI-driven crawl (Level 3) с LLM extraction.

    Discovery: /sitemap.xml + /robots.txt → set of URLs (cap 50K, фильтр по домену).
    Classify: heuristic (schema.org/Product, og:type=product, data-price), LLM fallback.
    Extract: gpt-4o-mini (default) → name/brand/price_azn/old_price_azn/pack_size/dosage/image_url.

    Provider/модель через env:
      AI_CRAWL_PROVIDER=openai|anthropic   (default openai)
      AI_CRAWL_MODEL=gpt-4o-mini|claude-haiku-4-5  (default gpt-4o-mini)
      OPENAI_API_KEY / ANTHROPIC_API_KEY     (required если не --dry-run)
      AI_CRAWL_BUDGET_USD=5.0                (default cap)
    """
    from src.scrapers.ai_crawler import AI_CRAWLER_BY_SITE

    if site == "aloe" and not dry_run:
        raise click.ClickException(
            "ai-crawl по aloe пока только с --dry-run: он называет товар по-своему и пишет "
            "адрес со слагом, а товар aloe узнаётся по номеру на сайте — запись завела бы "
            "товару вторую строку или затёрла адрес (CLAUDE.md, «Товар aloe узнаётся по номеру»)"
        )

    if budget_usd is not None:
        os.environ["AI_CRAWL_BUDGET_USD"] = str(budget_usd)

    if not dry_run:
        provider = os.getenv("AI_CRAWL_PROVIDER", "openai").lower()
        key_var = "ANTHROPIC_API_KEY" if provider == "anthropic" else "OPENAI_API_KEY"
        if not os.getenv(key_var):
            raise click.ClickException(
                f"{key_var} не задан. Запусти с --dry-run или экспортируй ключ "
                f"(см. /etc/pharmacy-monitor/env на сервере)."
            )

    storage.init_db()

    async def _run() -> ScrapeResult:
        cls = AI_CRAWLER_BY_SITE[site]
        async with cls() as scraper:
            return await scraper.crawl(max_urls=max_urls, dry_run=dry_run)

    if dry_run:
        try:
            result = asyncio.run(_run())
        except SiteScrapeFatalError as exc:
            raise click.ClickException(site_fatal_error_message(exc))
        click.echo(
            f"[dry-run] AI-crawl {site}: errors={len(result.errors)}. "
            "См. structlog 'ai_crawl_summary' (logs/app.jsonl) для visited/captcha/cost."
        )
        return

    Session = storage.make_session()
    if not _hold_scrape_lock_until_command_exit(Session, wait=False):
        raise click.ClickException("AI crawl blocked because another scrape run is active")
    with Session() as session:
        run = storage.Run(
            status="running",
            catalog_scope="partial",
            catalog_verified=False,
            catalog_verification_reason="ai_crawl_not_full_catalog",
        )
        session.add(run)
        session.commit()
        run_id = run.id
        try:
            try:
                result = asyncio.run(_run())
            except SiteScrapeFatalError as exc:
                result = site_fatal_result(site, ["ai_crawl"], exc)
            if result.items_expected == 0:
                result.items_expected = 1
                result.items_completed = 1 if result.products else 0
                result.items_failed = 1 if result.errors or not result.products else 0
                result.item_results = {
                    "ai_crawl": {
                        "status": (
                            "failed"
                            if not result.products
                            else "degraded"
                            if result.errors
                            else "ok"
                        ),
                        "products": len(result.products),
                        "error": "; ".join(result.errors[:5])[:500] or None,
                    }
                }
            count = persist_results(session, run, [result])
            run.products_scraped = count
            run.products_per_site = {site: len(result.products)}
            run.products_per_site_category = {site: _per_category_breakdown([result])}
            run.sites_completed = site
            quality_status, quality = classify_run_quality(
                [result],
                [site],
                mode="ai_crawl",
            )
            run.status = quality_status
            run.run_quality = quality
            run.error_message = run_quality_message(quality_status, quality)
            run.finished_at = utcnow()
            session.commit()
            if quality_status == "failed":
                raise RunQualityFailure(run.error_message or "run quality failed")
            click.echo(
                f"{quality_status}: AI-crawl {site} → run #{run.id}, "
                f"persisted {count} (из {len(result.products)} extracted), "
                f"errors={len(result.errors)}"
            )
        except RunQualityFailure as e:
            raise click.ClickException(str(e))
        except Exception as e:
            failure_message = f"{type(e).__name__}: {e}"

            def record_failure() -> None:
                run.status = "failed"
                run.error_message = failure_message
                run.finished_at = utcnow()

            _write_failed_run_outcome(session, run, run_id, record_failure)
            raise click.ClickException(str(e))


@cli.command("seed-demo")
@click.option("--force", is_flag=True, help="Стереть существующие Run/Product/Match данные")
def seed_demo_cmd(force: bool) -> None:
    """Подложить реалистичные fake-данные для демо/тестирования.

    Создаёт 30 товаров, 10 cross-site матчей, 2 прогона, 3 промо.
    Не трогает Categories / Recipients / TrackedProducts.
    """
    from src.demo import seed_demo

    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        try:
            summary = seed_demo(s, force=force)
        except RuntimeError as e:
            raise click.ClickException(str(e))
    click.echo(
        f"OK: создано {summary['runs']} прогонов, {summary['products']} товаров, "
        f"{summary['matches']} матчей, {summary['promos']} промо. "
        "Открой 🔍 Сравнение цен в дашборде."
    )


def _is_scheduled_full_scan(
    *,
    requested_mode: str,
    is_full_catalog: bool,
    dry_run: bool,
    request_id: int | None = None,
) -> bool:
    """Это плановый полный сбор каталога, который обязан уважать ритм?

    Решает то, во что прогон РАЗРЕШИЛСЯ (`is_full_catalog`), а не сырой
    `--mode`. Root-овый systemd-юнит зовёт `run --site %i` без `--mode`: режим
    `auto` становится category уже внутри `run`, а у pharmonline маркер уводит
    его в public_api. Гвард, смотревший на сырое значение, не сработал на проде
    ни разу — aloe собирался каждую ночь.

    Мимо ритма идёт только то, о чём человек попросил явно:
      * выбранная категория, `--limit`, watchlist- и hourly-тики — это не
        полный сбор, `is_full_catalog` у них False;
      * `--dry-run`;
      * `--request-id` — кнопка «Запустить scrape» в дашборде. Пропустить её
        молча — ровно тот класс бага, когда запрос навсегда виснет в `running`
        (чинили 2026-06-11). Нажали кнопку — собираем, ритм не спорит;
      * явный `--mode public_api` — guarded workflow pharmonline (с 2026-10-13
        только ручной): после запуска он проверяет, что появился новый прогон,
        и молчаливый пропуск уронил бы эту проверку;
      * `--force` — проверяется вызывающим.
    """
    return (
        is_full_catalog
        and requested_mode != "public_api"
        and not dry_run
        and request_id is None
    )


def _sites_due_for_full_scan(
    session,
    sites: list[str],
    *,
    tenant_id: int = 1,
    now: datetime | None = None,
) -> tuple[list[str], dict[str, float]]:
    """Какие сайты пора собирать полностью, а какие в этом окне ритма уже собраны.

    Ритм берётся из src/cadence.py — там же, откуда выводятся пороги «данные
    устарели», так что расписание и мониторинг не могут разъехаться.

    Зачем это нужно: будильник вправе звонить чаще ритма. За ночь их два —
    второй нужен только сайту, чей первый сбор не удался, — а при недельном
    ритме (2026-10-06…13) суточный будильник делал бы шесть лишних полных сборов
    в неделю. Фактическое расписание задаётся здесь: реально собирает первый
    запуск в каждом окне ритма (`cadence_window_start`), остальные выходят.

    Сайт собран, если его последняя полная попытка успешна (включая завершённый
    каталог с изолированными идентичностями) и началась в текущем окне.
    Упавший сбор окно не закрывает: повтор идёт на следующем же запуске.

    Возвращает (пора собирать, {уже собранный сайт: часов с конца сбора}).
    """
    from src.cadence import cadence_window_start

    current = now or utcnow()
    attempts = storage.latest_full_catalog_attempts_by_site(
        session, sites, tenant_id=tenant_id
    )
    due: list[str] = []
    covered: dict[str, float] = {}
    for site_name in sites:
        attempt = attempts.get(site_name)
        completed_partition = (
            attempt is not None
            and attempt.status == "degraded"
            and storage.run_is_financially_eligible(attempt)
        )
        if (
            attempt is None
            or (attempt.status != "ok" and not completed_partition)
            or attempt.started_at is None
        ):
            due.append(site_name)
            continue
        if attempt.started_at < cadence_window_start(site_name, current):
            due.append(site_name)
        else:
            completed_at = attempt.finished_at or attempt.started_at
            covered[site_name] = (current - completed_at).total_seconds() / 3600
    return due, covered


@cli.command("run")
@click.option(
    "--dry-run", is_flag=True, help="Не отправлять email, только сгенерировать отчёт в reports/"
)
@click.option(
    "--limit",
    type=int,
    default=None,
    help="Ограничить N товаров на категорию (только в category-режиме)",
)
@click.option(
    "--site",
    multiple=True,
    type=click.Choice(list(SCRAPER_CLASSES.keys())),
    help="Скрейпить только указанные сайты (можно несколько)",
)
@click.option(
    "--mode",
    type=click.Choice(["auto", "watchlist", "category", "public_api"]),
    default="auto",
    help="auto = category (сбор каталога); для `--site pharmonline` с маркером "
    "автономного режима — public_api. Содержимое watchlist на режим не влияет. "
    "watchlist — только закреплённые ссылки, задаётся явно. "
    "public_api — guarded Pharmonline recovery.",
)
@click.option(
    "--category-id",
    type=int,
    default=None,
    help="Скрейпить ТОЛЬКО эту категорию (по id из таблицы categories). Только в category-режиме.",
)
@click.option(
    "--hourly",
    is_flag=True,
    help="Ежечасный микро-прогон: только watchlist + только pinned URL'ы. Быстрый.",
)
@click.option(
    "--no-alerts",
    is_flag=True,
    help="Пропустить evaluation алертов после прогона (по умолчанию запускается)",
)
@click.option(
    "--force",
    is_flag=True,
    help="Собрать полный каталог, даже если сайт уже собран в пределах своего ритма "
    "(см. src/cadence.py). Без флага плановый полный сбор пропускается до срока.",
)
@click.option(
    "--request-id",
    type=int,
    default=None,
    help="ID строки в scrape_requests. Если задан — после persist (но ДО matcher) "
    "немедленно проставляем честный status ok/degraded/failed + run_id, чтобы UI "
    "не ждал медленных matcher/analyzer фаз.",
)
@click.option(
    "--pharmonline-admission-limit",
    type=click.IntRange(1, _PHARMONLINE_PUBLIC_API_ONE_RUN_ADMISSION_LIMIT_MAX),
    default=None,
    help="Только с `--site pharmonline --force`: на ЭТОТ запуск поднять потолок "
    "автодопуска новых товаров pharmonline (обычно 150). Для всплеска, который "
    "человек просмотрел; остальные условия допуска прежние.",
)
def run_cmd(
    dry_run: bool,
    limit: int | None,
    site: tuple[str, ...],
    mode: str,
    category_id: int | None,
    hourly: bool,
    no_alerts: bool,
    force: bool,
    request_id: int | None,
    pharmonline_admission_limit: int | None = None,
) -> None:
    """Полный прогон: scrape → match → analyze → report."""
    sites = list(site) if site else _default_scrape_sites()
    if pharmonline_admission_limit is not None:
        # Допуск есть только у сбора каталога public_api; в других режимах
        # флаг молча ничего бы не сделал.
        if (
            sites != ["pharmonline"]
            or not force
            or hourly
            or mode not in {"auto", "public_api"}
        ):
            raise click.ClickException(
                "--pharmonline-admission-limit works only with --site pharmonline --force "
                "(catalog run, no --hourly)"
            )
        global _pharmonline_one_run_admission_limit

        def _reset_one_run_admission_limit() -> None:
            global _pharmonline_one_run_admission_limit
            _pharmonline_one_run_admission_limit = None

        # Сначала сброс, потом значение: без контекста флаг не взводится.
        click.get_current_context().call_on_close(_reset_one_run_admission_limit)
        _pharmonline_one_run_admission_limit = pharmonline_admission_limit
    # Как режим задал вызывающий — до того, как его перепишут маркер ниже и
    # разбор режима. Нужен гварду ритма: явный public_api идёт мимо него.
    requested_mode = mode
    if _pharmonline_public_api_autonomous_mode_requested(sites, mode):
        _enable_pharmonline_public_api_autonomous_mode()
        # The root-owned generic systemd unit can only call ``run --site %i``.
        # Its protected marker is thus the sole automatic bridge to the
        # guarded full-catalog mode; manual category/multi-site commands never
        # enter it because they never satisfy the scope predicate above.  Below,
        # the same marker drops pharmonline from them
        # (`_sites_without_pharmonline_catalog_scan`).
        mode = "public_api"

    use_legacy_identity_bridge = _pharmonline_legacy_id_bridge_enabled()
    use_public_api = _pharmonline_public_api_enabled()
    if use_legacy_identity_bridge and use_public_api:
        raise click.ClickException(
            "PHARMONLINE_LEGACY_ID_BRIDGE and PHARMONLINE_PUBLIC_API cannot be enabled together"
        )
    if use_public_api and os.environ.get("PHARMONLINE_USE_DDP", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }:
        raise click.ClickException(
            "PHARMONLINE_PUBLIC_API recovery cannot be combined with PHARMONLINE_USE_DDP"
        )
    if use_public_api and _ai_fallback_enabled():
        raise click.ClickException(
            "PHARMONLINE_PUBLIC_API recovery cannot be combined with AI_FALLBACK_ENABLED"
        )
    if use_legacy_identity_bridge and set(sites) != {"pharmonline"}:
        raise click.ClickException(
            "PHARMONLINE_LEGACY_ID_BRIDGE is restricted to a Pharmonline-only run"
        )
    if mode == "public_api":
        if not use_public_api:
            raise click.ClickException("public_api mode requires PHARMONLINE_PUBLIC_API=required")
        if set(sites) != {"pharmonline"}:
            raise click.ClickException("public_api mode is restricted to --site pharmonline")
        if limit is not None or category_id is not None or hourly:
            raise click.ClickException(
                "public_api mode does not allow --limit, --category-id, or --hourly"
            )
    elif use_public_api and "pharmonline" in sites:
        raise click.ClickException(
            "PHARMONLINE_PUBLIC_API requires --mode public_api for pharmonline"
        )
    storage.init_db()

    Session = storage.make_session()
    # Full/manual runs wait for a short partial producer to finish. Conversely,
    # scrape-only/intraday producers below fail-fast while this lock is held.
    _hold_scrape_lock_until_command_exit(Session, wait=True)
    with Session() as session:
        maybe_seed_categories(session)

        run_tenant_id = run_tenant_id_for_request(session, request_id)

        # --hourly → форсируем watchlist mode + skip categories + skip report email
        if hourly:
            mode = "watchlist"

        # Режим по умолчанию — сбор каталога, что бы ни лежало в watchlist.
        # Раньше `auto` при непустом watchlist становился watchlist-прогоном, и
        # режим планового запуска решала таблица, а не команда: одна
        # подтверждённая ссылка на любом сайте — и юнит `run --site %i` навсегда
        # перестал бы собирать полный каталог. Молча — там, где ссылка лежит на
        # том же сайте (частичный прогон со статусом ok); на остальных сайтах
        # прогон падал бы каждую ночь. Закреплённые ссылки обновляет свой таймер
        # (`watchlist-tick`), он зовёт mode="watchlist" явно.
        if mode == "auto":
            mode = "category"

        # pharmonline на этом хосте собирает только public_api (маркер выше).
        # Сбор каталога его не берёт — ни кнопкой, ни руками. Обязательно ДО
        # гварда ритма и до строки прогона: полная попытка решает доверие к
        # каталогу сайта, а у pharmonline её делает только public_api.
        request_note: str | None = None
        # Маркер читается, только когда в прогоне есть pharmonline: таймерам
        # aloe и aptekonline до него дела нет, и испорченный файл не должен
        # ронять их сбор.
        if (
            mode == "category"
            and "pharmonline" in sites
            and _pharmonline_public_api_autonomous_marker_present()
        ):
            sites, refusal, request_note = _sites_without_pharmonline_catalog_scan(
                session,
                sites,
                sites_named=bool(site),
                category_id=category_id,
            )
            if refusal is not None:
                log.warning(
                    "run_refused_pharmonline_catalog_scan",
                    sites=sites,
                    category_id=category_id,
                    request_id=request_id,
                )
                if request_id is not None:
                    req = session.get(storage.ScrapeRequest, request_id)
                    req.status = "failed"
                    req.completed_at = utcnow()
                    req.error_message = refusal
                    session.commit()
                raise click.ClickException(refusal)
            if request_note is not None:
                click.echo(f"run: {request_note}")
                log.info(
                    "run_pharmonline_left_to_public_api",
                    sites=sites,
                    category_id=category_id,
                    request_id=request_id,
                )
                if request_id is not None:
                    req = session.get(storage.ScrapeRequest, request_id)
                    req.error_message = request_note
                    session.commit()

        # Определяем режим. Обязательно ДО гварда ритма: он решает по тому, во
        # что прогон разрешился.
        effective_mode = mode
        watchlist_urls = collect_watchlist_urls(session) if mode == "watchlist" else {}
        total_pinned = sum(len(urls) for urls in watchlist_urls.values())

        is_full_catalog = (
            effective_mode in {"category", "public_api"} and category_id is None and limit is None
        )

        if not force and _is_scheduled_full_scan(
            requested_mode=requested_mode,
            is_full_catalog=is_full_catalog,
            dry_run=dry_run,
            request_id=request_id,
        ):
            from src.cadence import cadence_window_start, site_cadence_hours

            now = utcnow()
            due, covered = _sites_due_for_full_scan(
                session, sites, tenant_id=run_tenant_id, now=now
            )
            if not due:
                click.echo(
                    "run: полный сбор пропущен — "
                    + ", ".join(sorted(covered))
                    + " в этом окне ритма уже собран. Собрать досрочно: --force"
                )
                log.info(
                    "run_skipped_within_cadence",
                    sites=sites,
                    covered_hours_ago={k: round(v, 1) for k, v in covered.items()},
                    next_window_utc={
                        k: (
                            cadence_window_start(k, now) + timedelta(hours=site_cadence_hours(k))
                        ).isoformat(timespec="minutes")
                        for k in covered
                    },
                    hint="--force чтобы собрать досрочно",
                )
                return
            sites = due

        run = storage.Run(status="running", tenant_id=run_tenant_id)
        session.add(run)
        session.commit()
        run_id = run.id

        run.catalog_scope = "full" if is_full_catalog else "partial"
        run.full_catalog_sites = ",".join(sites) if is_full_catalog else None
        run.catalog_verified = False
        run.catalog_verification_reason = (
            "pending" if is_full_catalog else "bounded_or_watchlist_run"
        )
        session.commit()

        log.info(
            "run_started",
            run_id=run_id,
            sites=sites,
            limit=limit,
            dry_run=dry_run,
            mode=effective_mode,
            watchlist_pinned=total_pinned,
            category_id=category_id,
        )

        trust_context = None
        observed_entries = _ObservedEntries()
        try:
            quality_sites: list[str] = list(sites)
            quality_baselines: dict[str, int | None] = {}
            enforce_quality_baseline = False
            if effective_mode == "watchlist":
                filtered = {s: urls for s, urls in watchlist_urls.items() if s in sites and urls}
                quality_sites = list(filtered)
                results = asyncio.run(scrape_watchlist_all(filtered))
            elif effective_mode == "public_api":
                # One synthetic route represents the public global catalog.
                # The scraper buffers every page and checks its sitemap before
                # yielding, while the pre-persist guard below independently
                # checks the resulting route evidence.
                from src.scrapers.pharmonline_public_api import PUBLIC_CATALOG_ROUTE

                slugs_by_site = {"pharmonline": [PUBLIC_CATALOG_ROUTE]}
                quality_sites = ["pharmonline"]
                baselines = baselines_for_sites(session, quality_sites)
                quality_baselines = run_quality_baselines_for_sites(
                    session,
                    quality_sites,
                    tenant_id=run.tenant_id,
                )
                enforce_quality_baseline = True
                results = asyncio.run(
                    scrape_all(
                        slugs_by_site,
                        None,
                        ai_fallback_baselines=baselines,
                        # Never incrementally persist the buffered recovery.
                        on_category=None,
                    )
                )
            else:
                # Категории из БД, опционально фильтр по одной category_id
                slugs_by_site = {
                    s: watchlist.categories_for_site(session, s, only_category_id=category_id)
                    for s in sites
                }
                quality_sites, slugs_by_site = scope_category_run_sites(
                    slugs_by_site,
                    sites,
                    category_id=category_id,
                )
                baselines = baselines_for_sites(session, sites)
                quality_baselines = run_quality_baselines_for_sites(
                    session,
                    sites,
                    tenant_id=run.tenant_id,
                )
                enforce_quality_baseline = limit is None and category_id is None

                # Incremental persist normally bounds data loss for a slow DDP
                # crawl. The guarded legacy recovery deliberately turns it off:
                # all URL→Meteor identity checks must succeed before the first
                # Product/snapshot write, otherwise an HTML markup change could
                # re-create the historical slug-ID duplicate catalog.
                on_category = None
                if not use_legacy_identity_bridge:

                    def _persist_category(site_name, slug, cat_products):
                        if site_name == "aloe":
                            # Пишется целиком в конце сбора: кому достаётся
                            # строка, записанная под общим слагом, решается по
                            # всем товарам сайта сразу (`_adopt_aloe_product_numbers`).
                            return
                        # Учёт наблюдений узнаёт запись по объекту: сборщик обязан
                        # отдавать на каждую запись свой объект (`BaseScraper.scrape`).
                        # Объект, уже учтённый в другой категории, — нарушение
                        # этого правила: его запись наблюдения не получит.
                        reused = sum(1 for product in cat_products if product in observed_entries)
                        if reused:
                            log.warning(
                                "observed_entry_object_reused",
                                site=site_name,
                                category=slug,
                                entries=reused,
                            )
                        persist_results(
                            session,
                            run,
                            [ScrapeResult(site=site_name, products=list(cat_products))],
                            observed=observed_entries,
                        )

                    on_category = _persist_category

                country_map = load_aloe_country_map(session)
                # Сбор идёт десятки минут, а aloe пишется только в его конце:
                # чтения выше не должны всё это время держать открытую
                # транзакцию (за ней встала бы любая правка схемы).
                session.commit()
                results = asyncio.run(
                    scrape_all(
                        slugs_by_site,
                        limit,
                        ai_fallback_baselines=baselines,
                        on_category=on_category,
                        aloe_country_map=country_map,
                    )
                )
                persist_aloe_country_mappings(session, results)

            quality_status: str | None = None
            quality: dict | None = None
            guarded_catalog_verified = False
            identity_partition = None
            persistence_results = results
            guarded_catalog_reason: str | None = None
            requires_pre_persist_catalog_guard = use_legacy_identity_bridge or use_public_api
            if requires_pre_persist_catalog_guard:
                if use_legacy_identity_bridge:
                    _bridge_pharmonline_legacy_ids(
                        session,
                        results,
                        tenant_id=run.tenant_id,
                    )
                # Manual recovery sources must prove the entire catalog before
                # the first Product/snapshot write.  The public API scraper
                # already buffers and verifies its data+sitemap; this second
                # guard makes that contract explicit at the persistence edge.
                quality_status, quality = classify_run_quality(
                    results,
                    quality_sites,
                    mode=effective_mode,
                    baselines=quality_baselines,
                    enforce_baseline=enforce_quality_baseline,
                )
                if is_full_catalog:
                    guarded_catalog_verified, guarded_catalog_reason = _verify_full_catalog_results(
                        results,
                        sites=sites,
                        expected_slugs=slugs_by_site,
                        baselines=baselines,
                    )
                    financial_ok = quality_status == "ok" and guarded_catalog_verified
                    quality["full_catalog_verified"] = financial_ok
                    quality["financially_eligible"] = financial_ok
                    quality["catalog_verification_reason"] = guarded_catalog_reason
                    if not financial_ok:
                        run.catalog_verified = False
                        run.catalog_verification_reason = guarded_catalog_reason
                        run.run_quality = quality
                        run.error_message = run_quality_message(quality_status, quality)
                        if quality_status == "failed":
                            raise RunQualityFailure(
                                run.error_message or "guarded catalog recovery failed"
                            )
                        raise FullCatalogVerificationError(
                            "guarded catalog recovery refused persistence: "
                            f"{guarded_catalog_reason or 'full catalog verification failed'}"
                        )
                if use_public_api:
                    from src.scrapers.pharmonline_public_api import (
                        configured_public_api_transport,
                    )

                    admission: dict[str, object] | None = None
                    admitted: list[_PharmonlinePublicAPIIdentityAdmissionAction] = []
                    try:
                        from src.pharmonline_identity_isolation import prepare_catalog

                        persistence_results, identity_partition, admission, admitted = (
                            prepare_catalog(
                                session,
                                results,
                                tenant_id=run.tenant_id,
                                run_id=run.id,
                                source_transport=configured_public_api_transport(),
                            )
                        )
                        quality["pharmonline_identity_admission"] = admission
                        if identity_partition is not None:
                            quality["identity_partition"] = identity_partition
                            guarded_catalog_verified = False
                            guarded_catalog_reason = (
                                "source_complete_with_isolated_identities:"
                                f"{identity_partition['isolated_count']}"
                            )
                    except PharmonlinePublicAPIIdentityError as exc:
                        # The API+sitemap catalog itself was complete, but its
                        # identities did not prove lineage to the trusted DDP
                        # catalog.  Do not leave this attempt marked verified.
                        guarded_catalog_verified = False
                        full_reason = (
                            f"public_api_identity_proof_failed:{str(exc).split(': ', 1)[-1]}"
                        )
                        # Почему сбор не допустил сам — рядом со счётчиками: по
                        # этой строке видно, что нужна ручная сверка и какой
                        # именно случай её требует.
                        admission_verdict = (
                            f"; scheduled_admission=refused({admission['reason']})"
                            if admission is not None and admission["status"] == "refused"
                            else ""
                        )
                        full_reason += admission_verdict
                        # Колонка catalog_verification_reason — varchar(300), и
                        # обрезка приходится ровно на хвост: mismatched_urls,
                        # id_collisions, url_collisions. Именно эти счётчики и
                        # различают причины отказа, а в БД от них не остаётся
                        # ничего — строка обрывается на catalog_floor_missing
                        # без значения, что читается как «отказ из-за floor»,
                        # хотя floor тут ни при чём. Полную причину кладём в
                        # run_quality: это JSON, без лимита длины.
                        guarded_catalog_reason = full_reason[:300]
                        run.catalog_verified = False
                        run.catalog_verification_reason = guarded_catalog_reason
                        quality["full_catalog_verified"] = False
                        quality["financially_eligible"] = False
                        quality["catalog_verification_reason"] = guarded_catalog_reason
                        quality["catalog_verification_reason_full"] = full_reason
                        run.run_quality = quality
                        if admission_verdict:
                            # Run.error_message (его показывают health и список
                            # прогонов) берётся из текста исключения.
                            raise PharmonlinePublicAPIIdentityError(
                                f"{exc}{admission_verdict}"
                            ) from exc
                        raise
                    if admitted:
                        # Письмо уходит и при --dry-run: флаг придерживает то,
                        # что читает клиент (алерты, отчёт), а это служебное
                        # сообщение о настоящей записи. С --dry-run зовут `run`
                        # и workflow ручной сверки — допуск, сделанный там, тоже
                        # не должен быть тихим.
                        admission["mail"] = _mail_pharmonline_scheduled_admission_to_admins(
                            session,
                            run,
                            admitted,
                        )
                        # Допуск зафиксирован, а запись сбора ещё впереди и может
                        # упасть. Прогон должен показывать допуск и тогда, поэтому
                        # отметка ставится сейчас; итог качества её заменит.
                        # Копия — полная (те же ключи, что у любого прогона) и
                        # отдельная: правка `quality` ниже не должна выглядеть
                        # для ORM как «значение не изменилось».
                        import copy

                        early_quality = copy.deepcopy(quality)
                        early_quality["full_catalog_verified"] = False
                        early_quality["financially_eligible"] = False
                        run.run_quality = early_quality
                        session.commit()
            # Оба вердикта о сборе считаются до записи, а не после: кому
            # достаётся строка aloe под общим слагом, решает только сбор,
            # которому система потом поверит, — раздать строки по сбору, где
            # сайт отдал половину товаров, уже не отменить.
            if quality_status is None or quality is None:
                quality_status, quality = classify_run_quality(
                    results,
                    quality_sites,
                    mode=effective_mode,
                    baselines=quality_baselines,
                    enforce_baseline=enforce_quality_baseline,
                )
            catalog_verified = guarded_catalog_verified
            catalog_verification_reason = guarded_catalog_reason
            if is_full_catalog and not requires_pre_persist_catalog_guard:
                catalog_verified, catalog_verification_reason = _verify_full_catalog_results(
                    results,
                    sites=sites,
                    expected_slugs=slugs_by_site,
                    baselines=baselines,
                )
            if is_full_catalog and not use_public_api and any(r.site == "pharmonline" for r in results):
                pending_identity = session.scalar(select(storage.Product.id).where(
                    storage.Product.site == "pharmonline",
                    storage.Product.identity_conflicted.is_(True),
                ).limit(1))
                if pending_identity is not None:
                    raise FullCatalogVerificationError("pending identities require complete public API proof")
            count = persist_results(
                session,
                run,
                persistence_results,
                trusted_identity_observations=identity_partition is not None,
                aloe_whole_catalog=is_full_catalog and quality_status == "ok" and catalog_verified,
                observed=observed_entries,
            )
            if identity_partition is not None:
                if count != identity_partition["trusted_count"]:
                    raise FullCatalogVerificationError("trusted partition persistence count differs")
                quality["persisted_trusted_products"] = count
                count = sum(len(result.products) for result in results)
            run.products_scraped = count
            run.products_per_site = {r.site: len(r.products) for r in results}
            run.products_per_site_category = {r.site: _per_category_breakdown([r]) for r in results}
            run.sites_completed = ",".join(r.site for r in results)
            if is_full_catalog:
                run.catalog_verified = catalog_verified
                run.catalog_verification_reason = catalog_verification_reason
                financial_ok = quality_status == "ok" and (
                    run.catalog_verified or identity_partition is not None
                )
                quality["full_catalog_verified"] = quality_status == "ok" and run.catalog_verified
                quality["financially_eligible"] = financial_ok
                quality["catalog_verification_reason"] = run.catalog_verification_reason
            run.run_quality = quality
            run.error_message = run_quality_message(quality_status, quality)
            if identity_partition is not None:
                run.error_message = (
                    f"Source catalog complete; {identity_partition['isolated_count']} "
                    "identities isolated pending review"
                )
            if (
                is_full_catalog
                and quality_status == "ok"
                and storage.run_has_publishable_catalog(run)
            ):
                run.status = "running"
            else:
                run.status = quality_status
            session.commit()

            # === Early-complete для UI-triggered bounded scrape (job queue) ===
            # Full-catalog runs stay running until matcher/alerts/analyzer/ROI
            # finish, because publishing ok earlier would expose untrusted money
            # output. Bounded/watchlist runs can surface scrape quality now.
            if request_id is not None and not is_full_catalog:
                req = mark_scrape_request_terminal(session, request_id, run, note=request_note)
                if req is not None:
                    log.info(
                        "scrape_request_marked_complete_early",
                        request_id=request_id,
                        run_id=run.id,
                        status=quality_status,
                        products_scraped=count,
                    )

            # A total producer failure is stronger than failed full-catalog
            # verification.  Handle it first so a one-site startup outage stays
            # ``failed``; a multi-site run with a healthy peer is ``degraded``
            # and follows the verification branch below.
            if quality_status == "failed":
                run.finished_at = utcnow()
                session.commit()
                log.error(
                    "run_quality_failed",
                    run_id=run.id,
                    quality=quality,
                )
                raise RunQualityFailure(run.error_message or "run quality failed")

            # A requested full scan that lost a page or even one source item is
            # not a successful producer.  Stop before matcher, alerts, reports,
            # or ROI publication; the exception handler records ``degraded``
            # (distinct from a crash) and fails the queue request explicitly.
            if is_full_catalog and not storage.run_has_publishable_catalog(run):
                quality_detail = f"; {run.error_message}" if run.error_message else ""
                raise FullCatalogVerificationError(
                    "full catalog verification failed: "
                    f"{run.catalog_verification_reason or 'unknown reason'}"
                    f"{quality_detail}"
                )

            if quality_status == "degraded":
                log.warning(
                    "run_quality_degraded",
                    run_id=run.id,
                    quality=quality,
                )

            # === Smoke-test: per-site coverage drop ===
            # Если конкретный сайт собрал <50% от среднего за последние 5 ok-runs —
            # пишем warning в alert_events. Защищает от silent regressions.
            try:
                _smoke_test_per_site_coverage(session, results, run)
            except Exception as e:
                log.warning("smoke_test_failed", error=str(e))

            lock_taken = False
            try:
                log.info("matcher_lock_wait", run_id=run.id)
                _acquire_matcher_lock(session, wait=True)
                lock_taken = True
                if effective_mode == "watchlist":
                    linked = auto_match_watchlist(session)
                    log.info("watchlist_auto_matched", linked=linked)
                # Поля, на которых стоит матчинг, пересчитываются по названию для
                # всего каталога, а не только для собранного сейчас сайта: иначе
                # после правки нормализации сайты неделю сравниваются в разной
                # записи. Весь порядок шагов — в _run_matching_stage; тот же этап
                # выполняет команда `rematch`.
                _run_matching_stage(session)
            finally:
                if lock_taken:
                    _release_matcher_lock(session)

            # Internal consumers must calculate against this exact verified
            # full Run before it is published as ``ok``.  External API calls
            # do not inherit this context and therefore remain fail-closed.
            if is_full_catalog and storage.run_has_publishable_catalog(run):
                from src.product_policy import finalizing_trusted_run

                trust_context = finalizing_trusted_run(run.id)
                trust_context.__enter__()

            # Diff-only не пишет snapshot, когда цена прежняя, поэтому за
            # проверенным сбором остаётся цена только изменившихся товаров.
            # Подтверждаем остальное до алертов и ROI: они читают только
            # доверенные записи — и свои, и чужих сайтов. Поэтому заодно
            # подтверждаются последние проверенные сборы всех сайтов, включая
            # предыдущий сбор своего: до 2026-10-07 проверенные сборы цен не
            # подтверждали, и первому сбору после выкладки иначе не с чем
            # сравнивать. Повтор ничего не меняет.
            if is_run_financially_eligible(run):
                confirmed = storage.confirm_prices_of_latest_verified_runs(session, run)
                session.commit()
                log.info("prices_confirmed_by_verified_runs", run_id=run.id, snapshots=confirmed)

            # === Real-time alerts ===
            alerts_allowed = is_run_financially_eligible(
                run
            ) or storage.run_is_watchlist_price_alert_eligible(run)
            if not no_alerts and alerts_allowed:
                from src import alerts as alerts_mod, notifications as notif_mod

                fired = alerts_mod.evaluate_rules(session, run.id)
                if fired and not dry_run:
                    # Одно письмо-сводка на прогон (вместо письма на событие) —
                    # переоценка целой линейки больше не топит инбокс.
                    try:
                        notif_mod.dispatch_events_batch(session, fired)
                    except Exception as e:
                        log.warning("alert_dispatch_failed", error=str(e))
                    log.info("alerts_dispatched", count=len(fired))
                elif fired:
                    log.info("alerts_dispatch_skipped_dry_run", count=len(fired))
            elif not no_alerts:
                log.warning(
                    "alerts_skipped_run_quality",
                    run_id=run.id,
                    status=run.status,
                    mode=effective_mode,
                )
            report = analyzer.analyze(session, run.id)

            html = reporter.render_html(report)
            xlsx = reporter.render_excel(report)
            subject = reporter.email_subject(report)

            reports_dir = Path("reports")
            reports_dir.mkdir(exist_ok=True)
            stamp = report.run_started_at.strftime("%Y-%m-%d_%H%M")
            html_path = reports_dir / f"report-{stamp}.html"
            xlsx_path = reports_dir / reporter.excel_filename(report)
            html_path.write_text(html, encoding="utf-8")
            xlsx_path.write_bytes(xlsx)
            log.info("report_saved", html=str(html_path), xlsx=str(xlsx_path))

            # В hourly режиме пропускаем большой email-отчёт (только alerts).
            # SCRAPE_REPORT_EMAIL=0 отключает его глобально (см. _report_email_enabled).
            report_inputs_ready = False
            if is_run_financially_eligible(run):
                from src import roi as roi_mod

                report_inputs_ready = roi_mod.financial_inputs_are_fresh(
                    session,
                    tenant_id=run.tenant_id,
                )
            if (
                report_inputs_ready
                and run.tenant_id == 1
                and not dry_run
                and not hourly
                and _report_email_enabled()
            ):
                notifier.send_email(
                    subject=subject,
                    html_body=html,
                    attachments=[
                        (
                            reporter.excel_filename(report),
                            xlsx,
                            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        )
                    ],
                )
            elif not dry_run and not hourly and _report_email_enabled():
                log.warning(
                    "scrape_report_email_skipped_unverified_inputs",
                    run_id=run.id,
                    status=run.status,
                )

            # P0.1 (PO Audit 2026-05-17): pre-compute ROI actions для всех 3
            # сайтов и сохранить в roi_actions_cache. HTTP-handler
            # /dash/roi/actions читает оттуда → <50мс latency вместо
            # 15-30с inline compute (timeout'ило с 408 на 4 экранах).
            # When all three sites form a trusted epoch, every cache slice must
            # refresh successfully before the current run is published.  If a
            # different site's latest full attempt already closed that global
            # gate, cache publication is deferred while this producer's own
            # verified status remains truthful.  Partial/watchlist runs never
            # publish a catalog epoch and therefore do not rewrite this cache.
            if is_full_catalog and storage.run_has_publishable_catalog(run):
                from src import roi as _roi

                if _roi.financial_inputs_are_fresh(
                    session,
                    tenant_id=run.tenant_id,
                ):
                    summary = _roi.refresh_all_cached_actions(
                        session,
                        run_id=run_id,
                        tenant_id=run.tenant_id,
                    )
                    log.info("roi_cache_refreshed", run_id=run_id, **summary)
                    failed_sites = [site for site, value in summary.items() if value < 0]
                    if failed_sites:
                        raise RuntimeError(
                            "ROI refresh failed for trusted epoch: "
                            + ",".join(sorted(failed_sites))
                        )
                else:
                    # A verified per-site producer remains successful even when
                    # another site's latest full attempt is degraded or stale.
                    # ROI reads independently fail closed on the same freshness
                    # guard; a later verified site run will refresh the cache
                    # once the complete three-site epoch is trustworthy again.
                    log.warning(
                        "roi_cache_refresh_deferred_unverified_inputs",
                        run_id=run_id,
                        tenant_id=run.tenant_id,
                    )
            else:
                log.warning(
                    "roi_cache_refresh_skipped_run_quality",
                    run_id=run_id,
                    status=run.status,
                )

            if trust_context is not None:
                trust_context.__exit__(None, None, None)
                trust_context = None

            if is_full_catalog and storage.run_has_publishable_catalog(run):
                run.status = "degraded" if identity_partition is not None else "ok"
            run.finished_at = utcnow()
            if request_id is not None:
                req = session.get(storage.ScrapeRequest, request_id)
                if req is not None:
                    req.run_id = run.id
                    req.status = run.status
                    req.completed_at = utcnow()
            session.commit()
            log.info(
                "run_finished",
                run_id=run_id,
                status=run.status,
                products=count,
            )
        except Exception as e:
            if trust_context is not None:
                trust_context.__exit__(*sys.exc_info())
                trust_context = None

            failure_status = "degraded" if isinstance(e, FullCatalogVerificationError) else "failed"
            failure_message = f"{type(e).__name__}: {e}"

            def record_failure() -> None:
                """Всё, что обработчик добавляет к итогу, ставится здесь:
                функция вызывается после отката, на чистой транзакции."""
                run.status = failure_status
                run.error_message = failure_message
                # A degraded partition is publishable only on successful
                # finalization. A later verification failure must revoke it.
                run.run_quality = {
                    **(run.run_quality or {}),
                    "financially_eligible": False,
                    "full_catalog_verified": False,
                }
                run.finished_at = utcnow()
                if request_id is not None:
                    req = session.get(storage.ScrapeRequest, request_id)
                    if req is not None:
                        req.run_id = run_id
                        req.status = failure_status
                        req.completed_at = utcnow()
                        if request_note is not None:
                            # Пометка о pharmonline стоит в заявке с начала
                            # сбора; без причины впереди плашка «Сбой» читалась
                            # бы как сбой из-за pharmonline.
                            req.error_message = f"{failure_message}; {request_note}"

            # Причина — в журнал до записи итога: если база не примет и итог,
            # строка останется. Сбой самой строки (оборванный вывод) запись
            # итога не срывает.
            with suppress(Exception):
                log.exception("run_failed", run_id=run_id)
            _write_failed_run_outcome(session, run, run_id, record_failure)
            # click печатает этот текст сам, мимо маски журнала.
            from src.logging_setup import mask_addresses

            raise click.ClickException(mask_addresses(str(e)))


@cli.command("scrape")
@click.option("--limit", type=int, default=None)
@click.option("--site", multiple=True, type=click.Choice(list(SCRAPER_CLASSES.keys())))
@click.option(
    "--category-id",
    type=int,
    default=None,
    help="Скрейпить ТОЛЬКО эту категорию (по id из таблицы categories).",
)
def scrape_cmd(limit: int | None, site: tuple[str, ...], category_id: int | None) -> int | None:
    """Только скрейпинг — без анализа и отправки.

    Возвращает id прогона (для `ctx.invoke`), None если сбор не состоялся.
    """
    sites = list(site) if site else _default_scrape_sites()
    if _pharmonline_public_api_enabled():
        raise click.ClickException(
            "PHARMONLINE_PUBLIC_API is recovery-only; use run --site pharmonline --mode public_api"
        )
    if _pharmonline_legacy_id_bridge_enabled() and set(sites) != {"pharmonline"}:
        raise click.ClickException(
            "PHARMONLINE_LEGACY_ID_BRIDGE is restricted to a Pharmonline-only scrape"
        )
    storage.init_db()

    Session = storage.make_session()
    if not _hold_scrape_lock_until_command_exit(Session, wait=False):
        click.echo("scrape: skipped because another scrape run is active")
        return
    with Session() as session:
        maybe_seed_categories(session)
        # Diagnostic producer only.  It intentionally cannot publish a trust
        # epoch because it does not run match revalidation, alerts or ROI
        # finalization.  ``run`` is the sole full-catalog publisher.
        run = storage.Run(
            status="running",
            catalog_scope="partial",
            full_catalog_sites=None,
            catalog_verified=False,
            catalog_verification_reason="scrape_command_diagnostic_non_publishing",
        )
        session.add(run)
        session.commit()
        run_id = run.id
        try:
            slugs_by_site = {
                s: watchlist.categories_for_site(session, s, only_category_id=category_id)
                for s in sites
            }
            quality_sites, slugs_by_site = scope_category_run_sites(
                slugs_by_site,
                sites,
                category_id=category_id,
            )
            baselines = baselines_for_sites(session, sites)
            quality_baselines = run_quality_baselines_for_sites(
                session,
                sites,
                tenant_id=run.tenant_id,
            )
            results = asyncio.run(
                scrape_all(
                    slugs_by_site,
                    limit,
                    ai_fallback_baselines=baselines,
                    aloe_country_map=load_aloe_country_map(session),
                )
            )
            persist_aloe_country_mappings(session, results)
            if _pharmonline_legacy_id_bridge_enabled():
                _bridge_pharmonline_legacy_ids(
                    session,
                    results,
                    tenant_id=run.tenant_id,
                )
            count = persist_results(session, run, results)
            run.products_scraped = count
            run.products_per_site = {r.site: len(r.products) for r in results}
            run.products_per_site_category = {r.site: _per_category_breakdown([r]) for r in results}
            run.sites_completed = ",".join(r.site for r in results)
            quality_status, quality = classify_run_quality(
                results,
                quality_sites,
                mode="category",
                baselines=quality_baselines,
                enforce_baseline=limit is None and category_id is None,
            )
            quality["full_catalog_verified"] = False
            quality["financially_eligible"] = False
            quality["catalog_verification_reason"] = (
                "scrape_command_diagnostic_non_publishing"
            )
            run.status = quality_status
            run.run_quality = quality
            run.error_message = run_quality_message(quality_status, quality)
            run.finished_at = utcnow()
            session.commit()
            if quality_status == "failed":
                raise RunQualityFailure(run.error_message or "run quality failed")
            click.echo(f"Scraped {count} products in run #{run.id} ({quality_status})")
            return run.id
        except RunQualityFailure as e:
            raise click.ClickException(str(e))
        except Exception as e:
            failure_message = str(e)

            def record_failure() -> None:
                run.status = "failed"
                run.error_message = failure_message
                run.finished_at = utcnow()

            _write_failed_run_outcome(session, run, run_id, record_failure)
            raise click.ClickException(str(e))


def _intraday_product_limit() -> int:
    """Bound an hourly point scan; full-catalog producers remain unlimited."""
    try:
        configured = int(os.environ.get("INTRADAY_PRODUCT_LIMIT", "600"))
    except ValueError:
        configured = 600
    return max(1, min(configured, 600))


def _watchlist_tick_url_limit() -> int:
    """Return an explicit bounded capacity for the scheduled priority list.

    The watchlist timer is for a curated client-critical list, not a hidden
    second full crawler.  Refuse to silently sample a larger list: an operator
    must raise the env value deliberately after checking proxy capacity.
    """
    try:
        configured = int(os.environ.get("WATCHLIST_TICK_MAX_URLS", "100"))
    except ValueError:
        configured = 100
    return max(1, min(configured, 500))


@cli.command("watchlist-tick")
def watchlist_tick_cmd() -> None:
    """Refresh confirmed priority URLs and send only safe local price alerts.

    A successful tick is intentionally a partial run.  It may notify about a
    price change of the exact pinned product, but it cannot publish cross-site
    undercuts or refresh ROI.  The full daily catalog jobs remain the source
    of truth for those outputs.
    """
    storage.init_db()
    Session = storage.make_session()

    with Session() as session:
        urls_by_site = collect_watchlist_urls(session)
        total_pinned = sum(len(urls) for urls in urls_by_site.values())
        if total_pinned == 0:
            click.echo("watchlist-tick: skipped (no confirmed pinned URLs)")
            return

        # The guarded Pharmonline public API deliberately exposes only a
        # verified whole-catalog route.  Falling back to an unproven HTML
        # product request here would weaken its identity contract.  Its daily
        # full run remains authoritative; the timer can still refresh pinned
        # URLs for Aloe/Aptekonline in the same environment.
        skipped_pharmonline = 0
        if _pharmonline_public_api_enabled():
            skipped_pharmonline = len(urls_by_site.get("pharmonline", []))
            urls_by_site["pharmonline"] = []
            if skipped_pharmonline:
                log.warning(
                    "watchlist_tick_pharmonline_deferred_to_full_catalog",
                    urls=skipped_pharmonline,
                )

        selected_sites = tuple(
            site for site, urls in urls_by_site.items() if urls
        )
        selected_urls = sum(len(urls_by_site[site]) for site in selected_sites)
        if selected_urls == 0:
            click.echo(
                "watchlist-tick: skipped (Pharmonline priority URLs wait for the "
                "verified daily public-API catalog)"
            )
            return

        limit = _watchlist_tick_url_limit()
        if selected_urls > limit:
            raise click.ClickException(
                "watchlist-tick refuses to sample a partial priority list: "
                f"{selected_urls} confirmed URLs exceed WATCHLIST_TICK_MAX_URLS={limit}"
            )

        click.echo(
            "watchlist-tick: refreshing "
            f"{selected_urls} confirmed URLs across {','.join(selected_sites)}"
            + (f"; {skipped_pharmonline} Pharmonline URLs deferred" if skipped_pharmonline else "")
        )

    # New Session / transaction: mirror intraday-tick and keep the lock held
    # by ``run`` for the entire scrape → matcher → alert sequence.
    ctx = click.get_current_context()
    ctx.invoke(
        run_cmd,
        dry_run=False,
        limit=None,
        site=selected_sites,
        mode="watchlist",
        category_id=None,
        hourly=True,
        no_alerts=False,
        request_id=None,
    )


@cli.command("intraday-tick")
@click.option(
    "--dry-run",
    is_flag=True,
    help="Только показать (site, category), которые бы взяли — без скрейпа.",
)
def intraday_tick_cmd(dry_run: bool) -> None:
    """Phase 5.1 (Вариант C) — supplemental hourly scrape of ONE category on ONE site.

    Каждый вызов:
      1. Берёт top-30 volatile категорий (по count(price_snapshots) за 7 дней)
         — только тех, у которых есть раздел на Aloe: другие сайты тик не
         обслуживает
      2. По Redis-rotation index смотрит, чья очередь
      3. Выбирает Aloe с per-site rate-limit 2ч; proxy-зависимые Pharmonline и
         Aptekonline обслуживаются только отдельными full-catalog таймерами
      4. Запускает scrape-only persist для этой категории и передаёт очередь
         следующей.

    Запускается из systemd timer ежечасно, 13 раз в день (05–17 по времени хоста).
    В журнал алертов тик ничего не пишет: `scrape` — только сбор. Смены цены,
    которые он увидел, уходят письмом только администраторам
    (`_mail_tick_price_changes_to_admins`).

    Skip-conditions (no-op, exit 0; причина — в выводе и в событии
    `intraday_skipped`, поле `reason`):
      - no_servable_category: за 7 дней цены не менялись ни в одной категории
        с разделом на Aloe (новый деплой, мало данных)
      - site_rate_limited: последний intraday на Aloe < 2ч назад; очередь
        категории сохраняется
      - rotation_state_unavailable: Redis недоступен, не настроен или не
        принимает запись

    Failures (exit 1):
      - Сам scrape упал (network, proxy и т.п.) — поднимаем error чтобы systemd
        пометил unit failed и алерт сработал.
    """
    from src import intraday

    storage.init_db()
    Session = storage.make_session()

    with Session() as session:
        # dry_run → preview mode (без INCR rotation idx и без SETNX lock'а).
        decision = intraday.pick_next_scrape_target(session, commit_state=not dry_run)
        if decision.target is None:
            click.echo(f"intraday-tick: skipped ({decision.skip_detail})")
            return

        site, cat = decision.target
        category_key = cat.key
        product_limit = _intraday_product_limit()
        click.echo(
            f"intraday-tick: site={site} category_id={cat.id} key={cat.key} "
            f"label={cat.label_ru!r} limit={product_limit}"
        )

        if dry_run:
            click.echo("--dry-run: skipping actual scrape (no state mutation)")
            return

    # Run в новой сессии — отдельная transaction. Intraday должен только
    # обновить цены/наличие выбранной категории; полный matcher/analyzer/report
    # остаётся за nightly/manual full run, иначе 20-минутный systemd timeout
    # убивает тик посреди matcher и оставляет Run в status='running'.
    ctx = click.get_current_context()
    run_id = ctx.invoke(
        scrape_cmd,
        limit=product_limit,
        site=(site,),
        category_id=cat.id,
    )
    if run_id is not None:
        _mail_tick_price_changes_to_admins(Session, run_id, site=site, category_key=category_key)


def _mail_tick_price_changes_to_admins(
    Session, run_id: int, *, site: str, category_key: str
) -> None:
    """Смены цены, которые увидел тик, — письмом только администраторам.

    Тик событий не публикует: журнал алертов и письмо о прогоне читает клиент.
    А проверенный сбор цену, записанную тиком, потом подтверждает молча, и
    алерта о таком изменении иначе не было бы вовсе. Сбой здесь тик не роняет:
    сбор уже записан.
    """
    from src import alerts as alerts_mod, notifications as notif_mod

    try:
        with Session() as session:
            events = alerts_mod.local_price_alerts_for_partial_run(session, run_id)
            if not events:
                return
            sent = notif_mod.mail_unstored_events_to_admins(
                session,
                events,
                note=(
                    f"Частичный сбор {site}, раздел {category_key}, прогон #{run_id}. "
                    "Письмо получают только администраторы: в журнал алертов и в "
                    "дайджест эти события не попадают."
                ),
            )
    except Exception as e:  # noqa: BLE001
        log.warning("intraday_price_alerts_failed", run_id=run_id, error=str(e))
        return

    # Событий нет в базе, повторной отправки не будет: что не ушло — потеряно,
    # и журнал должен говорить об этом прямо.
    if sent["failed"]:
        log.warning("intraday_price_alerts_failed", run_id=run_id, events=len(events), **sent)
    elif sent["email"] or sent["telegram"]:
        log.info("intraday_price_alerts_mailed", run_id=run_id, events=len(events), **sent)
    else:
        log.warning("intraday_price_alerts_no_recipient", run_id=run_id, events=len(events))


REMATCH_RESET_CONFIRM_FLAG = "--i-accept-full-rebuild"


@cli.command("rematch")
@click.option(
    "--reset",
    is_flag=True,
    default=False,
    help="Очистить все авто-матчи (canonical_id) перед пересчётом",
)
@click.option(
    "--threshold",
    type=int,
    default=None,
    help=f"Порог fuzzy (по умолчанию {matcher.FUZZY_THRESHOLD})",
)
@click.option(
    "--revalidate",
    is_flag=True,
    default=False,
    help="Точечно разбить существующие кластеры с конфликтом по текущим guard'ам",
)
@click.option(
    "--relink-dead",
    is_flag=True,
    default=False,
    help="Подменить мёртвые (url_dead_at) члены кластеров живой альтернативой того же спека",
)
@click.option(
    "--dry-run", is_flag=True, default=False, help="С --revalidate/--relink-dead: только показать"
)
@click.option(
    REMATCH_RESET_CONFIRM_FLAG,
    "accept_full_rebuild",
    is_flag=True,
    default=False,
    help="Обязателен вместе с --reset: подтверждает удаление всех автоматических пар",
)
def rematch_cmd(
    reset: bool,
    threshold: int | None,
    revalidate: bool,
    relink_dead: bool,
    dry_run: bool,
    accept_full_rebuild: bool,
) -> None:
    """Перезапустить матчинг (без скрейпинга). Полезно после изменения нормализации.

    Без флагов выполняет тот же этап, что и конец сбора: пересчёт выводимых
    полей, замена устаревших строк их живыми двойниками, сопоставление,
    revalidate, флаги цен. Пары не сбрасывает: уже сделанные назначения меняют
    только замена устаревшей строки и revalidate. Это штатный шаг после
    выкладки правок сопоставления. Пока идёт сбор, тик или другой rematch,
    команда не работает — выходит с сообщением, чтобы не делить строки товаров
    с записью прогона.

    С --reset: сначала удаляет ВСЕ автоматические пары и собирает их заново.
    На проде не запускать: меняются номера всех пар (а с ними пропадают
    привязанные к паре остатки и цены поставщиков), и с нуля собирается не то
    же самое (замер 2026-10-07: пару теряют 184 товара клиента из 4 099,
    получают 48, подробности — docs/RUNBOOK.md). Без второго флага
    --i-accept-full-rebuild команда откажет, ничего не тронув: так старый юнит
    или привычка не сотрут пары молча.
    С --revalidate: ТОЧЕЧНО разбивает только те существующие кластеры, где cross-site
    пара конфликтует по текущим guard'ам (закрывает «whack-a-mole» старых матчей без
    churn полного --reset). Ручные матчи (is_manual=True) никогда не трогаются.
    """
    from sqlalchemy import update as sa_update

    if dry_run and not (revalidate or relink_dead):
        raise click.UsageError(
            "--dry-run работает только с --revalidate или --relink-dead; "
            "обычный rematch и --reset пишут в базу."
        )
    if accept_full_rebuild and not reset:
        raise click.UsageError(f"{REMATCH_RESET_CONFIRM_FLAG} имеет смысл только вместе с --reset.")
    if reset and not accept_full_rebuild:
        raise click.UsageError(
            "--reset удаляет все автоматические пары и собирает их заново: меняются "
            "номера всех пар, часть пар с нуля не собирается. На проде не запускать. "
            f"Для копии базы или стенда добавь {REMATCH_RESET_CONFIRM_FLAG}."
        )

    if not site_profile.is_pharmacy() and (reset or revalidate or relink_dead or threshold):
        raise click.UsageError(
            "--reset, --revalidate, --relink-dead и --threshold — аптечные правила; у профиля "
            f"{site_profile.PROFILE.name!r} своё сопоставление, запускай rematch без флагов."
        )
    Session = storage.make_session()
    _refuse_foreign_database(Session)
    # Запись прогона и сопоставление правят одни и те же строки товаров. Сбор
    # держит этот замок всю команду, а замок сопоставления — только на сам этап,
    # так что без проверки rematch шёл бы одновременно с записью прогона.
    if not dry_run and not _hold_scrape_lock_until_command_exit(Session, wait=False):
        click.echo(
            "rematch: skipped because the run lock is busy (scrape, tick or another "
            "rematch); retry when it finishes."
        )
        return
    with Session() as session:
        lock_taken = _acquire_matcher_lock(session, wait=False)
        if not lock_taken:
            click.echo("Another matcher/rematch is already running; skipped.")
            return
        try:
            if relink_dead:
                plan = matcher.relink_dead_members(session, dry_run=dry_run)
                swaps = [r for r in plan if r["action"] == "swap"]
                skips = [r for r in plan if r["action"] != "swap"]
                click.echo(f"relink-dead: {len(swaps)} swap, {len(skips)} skip")
                for r in swaps:
                    click.echo(
                        f"  cl{r['match_id']} [{r['site']}] dead#{r['old']} → live#{r['new']} (score {r['score']})"
                    )
                for r in skips[:20]:
                    click.echo(f"  cl{r['match_id']} [{r['site']}] dead#{r['old']} — {r['action']}")
                if dry_run:
                    click.echo("(dry-run — ничего не изменено)")
                else:
                    click.echo(
                        f"applied {len(swaps)} swap'ов (swap_alternative → кластер is_manual)"
                    )
                return

            if revalidate:
                # Coherent split (keep largest spec-coherent cross-site group, eject
                # outliers; dissolve only if none). Same logic now auto-runs after
                # match_products in the scrape pipeline.
                actions = matcher.revalidate_split(session, dry_run=dry_run)
                for a in actions:
                    if a["action"] == "dissolve":
                        click.echo(
                            f"  cl{a['match_id']}: DISSOLVE {a['unmatched']}"
                        )
                    else:
                        click.echo(f"  cl{a['match_id']}: KEEP {a['keep']}, EJECT {a['eject']}")
                if dry_run:
                    click.echo(f"(dry-run — {len(actions)} кластеров, ничего не изменено)")
                else:
                    click.echo(f"revalidate: re-split {len(actions)} кластеров (+rejections)")
                return

            if reset:
                # Сброс canonical_id только у авто-матчей
                auto_match_ids = session.scalars(
                    select(storage.Match.id).where(storage.Match.is_manual.is_(False))
                ).all()
                if auto_match_ids:
                    session.execute(
                        sa_update(storage.Product)
                        .where(storage.Product.canonical_id.in_(auto_match_ids))
                        .values(canonical_id=None)
                    )
                    session.execute(
                        sa_update(storage.Match)
                        .where(storage.Match.is_manual.is_(False))
                        .values(needs_review=False)
                    )
                    # Удаляем авто-матчи из matches таблицы
                    for mid in auto_match_ids:
                        m = session.get(storage.Match, mid)
                        if m and not m.is_manual:
                            session.delete(m)
                    session.commit()
                    click.echo(f"Reset {len(auto_match_ids)} auto-matches.")

            # Тот же этап, что в конце полного сбора (см. _run_matching_stage):
            # пересчёт выводимых полей с учётом последних правок нормализации,
            # замена устаревших строк, сопоставление, revalidate, флаги цен.
            thr = threshold if threshold is not None else matcher.FUZZY_THRESHOLD
            click.echo(f"Running matching stage (threshold={thr})…")
            try:
                summary = _run_matching_stage(session, fuzzy_threshold=threshold)
            except RuntimeError as exc:
                # ClickException печатает одну строку — стек оставляем в журнале.
                log.exception("rematch_stage_failed")
                raise click.ClickException(str(exc)) from exc

            def _shown(value: int | None) -> str:
                return "FAILED, see log" if value is None else str(value)

            click.echo(f"Products re-normalized: {_shown(summary['refreshed'])}.")
            click.echo(f"Stale members relinked: {_shown(summary['relinked'])}.")
            click.echo(f"Price strangers reseated: {_shown(summary['reseated'])}.")
            click.echo(f"Matcher done: {summary['clusters']} clusters created/updated.")
            click.echo(f"Revalidate: re-split {summary['revalidated']} clusters.")
            click.echo(f"Price-spread flags changed: {_shown(summary['flagged'])}.")
            # В сборе сбой подготовки не отменяет прогон; здесь команду запустили
            # ради самого этапа, и молчаливый «успех» планового юнита скрыл бы,
            # что пересчёт полей или замена строк не выполнились.
            failed = [
                key for key in ("refreshed", "relinked", "reseated") if summary[key] is None
            ]
            if failed:
                raise click.ClickException(
                    "matching stage finished, but a preparation step failed: "
                    + ", ".join(failed)
                )
        finally:
            _release_matcher_lock(session)


_VALIDATE_CLIENT_SITE = site_profile.CLIENT_SITE  # сайт-клиент — валидировать только с --force


@cli.command("validate-links")
@click.option(
    "--site",
    default=site_profile.COMPETITOR_SITES[0],
    help=f"Сайт (по умолчанию {site_profile.COMPETITOR_SITES[0]}); сайт клиента только с --force",
)
@click.option("--limit", type=int, default=None, help="Макс. товаров (для smoke-теста)")
@click.option("--concurrency", default=5, help="Параллельных HTTP-запросов")
@click.option("--rate-per-sec", default=2.0, help="Лимит запросов/сек (анти-бан)")
@click.option("--matched-only/--all", default=True, help="Только matched товары (default)")
@click.option("--force", is_flag=True, help="Разрешить валидацию сайта-клиента")
def validate_links_cmd(
    site: str,
    limit: int | None,
    concurrency: int,
    rate_per_sec: float,
    matched_only: bool,
    force: bool,
) -> None:
    """HTTP-проверка URL товаров → помечает 404-страницы (Product.url_dead_at).

    aptekonline JSON API листит «фантомные» товары (в каталоге, но страница 404).
    Comparison скрывает помеченные. Запускать только через route, который имеет
    рабочий доступ к сайту (server/proxy path). Rate-limit + circuit-breaker +
    mass-dead cap защищают рабочий route от бана и comparison от обнуления.
    """
    import asyncio

    from sqlalchemy import func

    from src import link_validator
    from src._time import utcnow

    # Allow-list: валидация сайта-КЛИЕНТА скрыла бы его товары из comparison (фильтр
    # в dash_comparison роняет матч без клиента). Требуем явный --force.
    if site == _VALIDATE_CLIENT_SITE and not force:
        raise click.ClickException(
            f"validate-links на сайте-клиенте ({site}) скрыл бы товары клиента из "
            "comparison. Добавь --force если точно нужно."
        )

    Session = storage.make_session()
    _refuse_foreign_database(Session)
    with Session() as session:
        q = select(storage.Product).where(storage.Product.site == site)
        if matched_only:
            # matched ИЛИ ранее-помеченные мёртвыми — последним даём шанс на revival
            # (страница вернулась), даже если потеряли матч. Иначе url_dead_at завис
            # бы навсегда (аудит H2/TTL): revival только если товар ещё в check-set.
            q = q.where(
                storage.Product.canonical_id.is_not(None) | storage.Product.url_dead_at.is_not(None)
            )
        q = q.order_by(storage.Product.id)
        if limit:
            q = q.limit(limit)
        products = session.scalars(q).all()
        click.echo(
            f"validate-links: проверяю {len(products)} URL ({site}, "
            f"matched_only={matched_only}, rate={rate_per_sec}/s)…"
        )
        items = [(p.id, p.url) for p in products]
        results, meta = asyncio.run(
            link_validator.check_urls(items, concurrency=concurrency, rate_per_sec=rate_per_sec)
        )
        frac = link_validator.dead_fraction(results)
        # mass-dead guard: на реальном прогоне (≥100 URL) аномальная доля мёртвых =
        # смена URL-схемы / maintenance aptekonline → НЕ применяем (иначе обнулим
        # comparison целиком). На малых smoke-прогонах не срабатывает.
        if meta["checked"] >= 100 and frac > link_validator.MAX_DEAD_FRACTION:
            click.echo(
                f"ABORT: dead_fraction={frac:.0%} > {link_validator.MAX_DEAD_FRACTION:.0%} "
                f"на {meta['checked']} URL — аномалия (смена URL-схемы?). НЕ применяю.",
                err=True,
            )
            raise SystemExit(2)
        counts = link_validator.apply_results(session, results, utcnow())
        session.commit()
        total_dead = session.scalar(
            select(func.count(storage.Product.id)).where(
                storage.Product.site == site, storage.Product.url_dead_at.is_not(None)
            )
        )
        click.echo(
            f"checked={meta['checked']}/{len(items)} aborted={meta['aborted']} "
            f"newly_dead={counts['newly_dead']} revived={counts['revived']} "
            f"still_dead={counts['still_dead']} errors={counts['error']} "
            f"dead_frac={frac:.1%} | total_dead({site})={total_dead}"
        )
        if meta["aborted"]:
            click.echo(
                "WARN: circuit-breaker — серия ошибок (возможен бан/throttle), прогон неполный.",
                err=True,
            )
            raise SystemExit(3)


@cli.command("report")
@click.option("--run-id", type=int, default=None, help="ID прогона (по умолчанию — последний ok)")
@click.option("--send", is_flag=True, help="Отправить по email")
@click.option("--tenant-id", type=int, default=1, show_default=True)
def report_cmd(run_id: int | None, send: bool, tenant_id: int) -> None:
    """Перегенерировать отчёт по существующему прогону."""
    Session = storage.make_session()
    _refuse_foreign_database(Session)
    with Session() as session:
        run = None
        if run_id is None:
            recent = session.scalars(
                select(storage.Run)
                .where(
                    storage.Run.status.in_(["ok", "degraded"]),
                    storage.Run.tenant_id == tenant_id,
                )
                .order_by(storage.Run.id.desc())
                .limit(100)
            ).all()
            recent = [item for item in recent if item.status == "ok" or storage.run_is_financially_eligible(item)]
            run = (
                next(
                    (item for item in recent if storage.run_is_financially_eligible(item)),
                    None,
                )
                if send
                else (recent[0] if recent else None)
            )
            if not run:
                message = (
                    "No financially eligible full-catalog runs found."
                    if send
                    else "No successful runs found."
                )
                raise click.ClickException(message)
            run_id = run.id
        else:
            run = session.get(storage.Run, run_id)
            if run is None:
                raise click.ClickException(f"Run #{run_id} not found.")
            if run.tenant_id != tenant_id:
                raise click.ClickException(f"Run #{run_id} does not belong to tenant #{tenant_id}.")

        if send:
            from src import roi as roi_mod

            if tenant_id != 1:
                raise click.ClickException(
                    "Legacy scrape-report email delivery is only configured for tenant #1."
                )

            if not storage.run_is_financially_eligible(run):
                raise click.ClickException(
                    f"Run #{run_id} is not a verified full-catalog run; email blocked."
                )
            if not roi_mod.financial_inputs_are_fresh(
                session,
                tenant_id=run.tenant_id,
            ):
                raise click.ClickException(
                    "Fresh verified full-catalog inputs are missing for one or more sites; "
                    "email blocked."
                )

        report = analyzer.analyze(session, run_id)
        html = reporter.render_html(report)
        xlsx = reporter.render_excel(report)

        reports_dir = Path("reports")
        reports_dir.mkdir(exist_ok=True)
        stamp = report.run_started_at.strftime("%Y-%m-%d_%H%M")
        (reports_dir / f"report-{stamp}.html").write_text(html, encoding="utf-8")
        (reports_dir / reporter.excel_filename(report)).write_bytes(xlsx)
        click.echo(f"Saved report for run #{run_id} to reports/")

        if send:
            notifier.send_email(
                subject=reporter.email_subject(report),
                html_body=html,
                attachments=[
                    (
                        reporter.excel_filename(report),
                        xlsx,
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                ],
            )
            click.echo("Email sent.")


# ============================================================================
# CATEGORIES — CRUD категорий для category-режима
# ============================================================================


@cli.group("catalog")
def catalog_group() -> None:
    """Каталог сайта из файла (сайты, которые сборщиком не читаются)."""


@catalog_group.command("import")
@click.argument("path", type=click.Path(exists=True, dir_okay=False))
@click.option(
    "--site",
    "site",
    required=True,
    type=click.Choice(list(site_profile.IMPORTED_SITES)),
    help="Сайт, чей каталог лежит в файле.",
)
@click.option("--dry-run", is_flag=True, help="Прочитать файл и показать итог, ничего не записывая.")
@click.option("--no-alerts", is_flag=True, help="Загрузить без рассылки алертов по этому прогону.")
@click.option(
    "--allow-shrink",
    is_flag=True,
    help="Принять файл, в котором заметно меньше товаров, чем в прошлой загрузке.",
)
@click.pass_context
def catalog_import(
    ctx: click.Context, path: str, site: str, dry_run: bool, no_alerts: bool, allow_shrink: bool
) -> None:
    """Загрузить каталог сайта с ценами из файла CSV или XLSX.

    Файл идёт тем же путём, что ночной сбор: полный прогон сайта с проверкой
    полноты, сопоставлением, алертами и рекомендациями. Файл с ошибками не
    принимается вовсе — причины печатаются построчно.
    """
    from src import catalog_file, site_routes

    try:
        catalog = catalog_file.read_catalog_file(path, site)
    except catalog_file.CatalogFileError as exc:
        for problem in exc.problems:
            click.echo(f"  {problem}")
        raise click.ClickException(str(exc)) from exc

    priced = [product.price for product in catalog.products if product.price is not None]
    click.echo(
        f"{site}: строк {catalog.rows_read}, товаров {len(catalog.products)}, "
        f"повторов строк {catalog.duplicate_rows}, без цены {catalog.without_price}"
    )
    click.echo(
        "колонки: " + ", ".join(f"{column} ← «{title}»" for column, title in catalog.columns.items())
    )
    if priced:
        click.echo(f"цены: от {min(priced):.2f} до {max(priced):.2f}")
    for product in catalog.products[:3]:
        click.echo(f"  {product.external_id}  {product.price}  {product.name[:70]}")
    if catalog.ignored_columns:
        click.echo("не прочитаны колонки: " + ", ".join(f"«{c}»" for c in catalog.ignored_columns))
    if dry_run:
        click.echo("dry-run: ничего не записано; сравнение с прошлой загрузкой не делалось")
        return

    storage.init_db()
    Session = storage.make_session()
    with Session() as session:
        # У файла нет внешнего знаменателя: сколько товаров на сайте на самом
        # деле, он не говорит. Единственная мерка — прошлая принятая загрузка
        # этого же сайта. Общая проверка прогона для этого не годится: она
        # сравнивает с последним удачным прогоном любого сайта экземпляра.
        previous_count = next(
            (
                run.products_scraped
                for run in session.scalars(
                    select(storage.Run)
                    .where(
                        storage.Run.sites_completed == site,
                        storage.Run.catalog_scope == "full",
                        storage.Run.status == "ok",
                    )
                    .order_by(storage.Run.id.desc())
                    .limit(20)
                ).all()
                # Мерка — только загрузка, которой система поверила целиком.
                if storage.run_is_financially_eligible(run)
            ),
            None,
        )
        floor = catalog_file.MIN_FRACTION_OF_PREVIOUS
        if previous_count and len(catalog.products) < previous_count * floor and not allow_shrink:
            raise click.ClickException(
                f"catalog import: в файле {len(catalog.products)} товаров, в прошлой принятой "
                f"загрузке было {previous_count}. Меньше {floor:.0%} прежнего — скорее выгрузка "
                "неполная; ничего не записано. Если каталог и правда сократился, повторить с "
                "--allow-shrink"
            )
        # У сайта из файла один «раздел» — сам файл.
        plan = site_routes.plan_route_sync(session, site, [catalog_file.FILE_ROUTE])
        site_routes.apply_route_sync(session, plan, allow_shrink=True)
        session.commit()

    previous = SCRAPER_CLASSES.get(site)
    SCRAPER_CLASSES[site] = catalog_file.file_scraper(site, catalog)
    if allow_shrink:
        # Явное слово человека снимает и общие проверки прогона на число
        # товаров: иначе файл прошёл бы ворота здесь и был бы отвергнут там,
        # уже записав цены.
        _BASELINE_WAIVED_SITES.add(site)
    try:
        ctx.invoke(
            run_cmd,
            dry_run=False,
            limit=None,
            site=(site,),
            mode="auto",
            category_id=None,
            hourly=False,
            no_alerts=no_alerts,
            force=True,
            request_id=None,
        )
    finally:
        _BASELINE_WAIVED_SITES.discard(site)
        if previous is not None:
            SCRAPER_CLASSES[site] = previous
    if allow_shrink:
        # Каталог сократился по слову человека: мерка качества следующих
        # загрузок начинается с этой, а не с медианы прежних, больших. Иначе
        # следующий обычный файл был бы принят, но рекомендации молча закрыты.
        with Session() as session:
            run = session.scalars(
                select(storage.Run)
                .where(storage.Run.sites_completed == site, storage.Run.status == "ok")
                .order_by(storage.Run.id.desc())
                .limit(1)
            ).first()
            if run is not None and storage.run_is_financially_eligible(run):
                run.run_quality = {**(run.run_quality or {}), "baseline_reset_sites": [site]}
                session.commit()


@cli.group("wolt")
def wolt_group() -> None:
    """Аптеки на Wolt: отдельный раздел сравнения (src/wolt.py)."""


@wolt_group.command("sync")
@click.option(
    "--venue",
    "venues",
    multiple=True,
    help="Слаг заведения Wolt (можно несколько); без флага — все из src/wolt.py.",
)
@click.option(
    "--allow-shrink",
    is_flag=True,
    help="Записать каталог, даже если он меньше половины прошлого (проверено руками).",
)
def wolt_sync(venues: tuple[str, ...], allow_shrink: bool) -> None:
    """Собрать каталоги аптек Wolt. Код 1, если хоть одна аптека не собралась."""
    from src import site_profile, wolt

    if not site_profile.is_pharmacy():
        raise click.ClickException("wolt sync belongs to the pharmacy instance")
    if allow_shrink and not venues:
        raise click.ClickException("--allow-shrink needs --venue: decide it pharmacy by pharmacy")
    chosen = list(venues) or list(wolt.VENUES)
    unknown = [venue for venue in chosen if venue not in wolt.VENUES]
    if unknown:
        raise click.ClickException(f"unknown Wolt venue: {', '.join(unknown)}")
    storage.init_db()
    failed = []
    with wolt.make_client() as client, storage.make_session()() as session:
        for venue in chosen:
            attempt = wolt.sync_venue(session, venue, client=client, allow_shrink=allow_shrink)
            click.echo(f"{venue}: {attempt.status} items={attempt.items} {attempt.error or ''}")
            if attempt.status != "ok":
                failed.append(venue)
    if failed:
        raise click.ClickException(f"Wolt venues not collected: {', '.join(failed)}")


@cli.group("routes")
def routes_group() -> None:
    """Разделы сайта для полного сбора (сайты без колонки в categories)."""


def _route_sync_sites() -> list[str]:
    """Сайты, чьи разделы находит сам сборщик и хранит `site_routes`."""
    return [
        site
        for site, scraper in SCRAPER_CLASSES.items()
        if site not in watchlist.CATEGORY_SLUG_FIELDS and hasattr(scraper, "discover_categories")
    ]


@routes_group.command("sync")
@click.option("--site", "site", required=True, type=click.Choice(_route_sync_sites()))
@click.option("--dry-run", is_flag=True, help="Показать, что изменится, и ничего не записать.")
@click.option(
    "--allow-shrink",
    is_flag=True,
    help="Записать, даже если с сайта разом исчезла заметная часть разделов.",
)
def routes_sync(site: str, dry_run: bool, allow_shrink: bool) -> None:
    """Сверить список разделов сайта с самим сайтом и записать изменения.

    Обход разделов идёт по живому сайту. Он либо полон, либо отказывает:
    раздел, который не удалось прочитать, — ошибка, список при этом не меняется.
    """
    from src import site_routes

    async def discover() -> list[str]:
        async with SCRAPER_CLASSES[site]() as scraper:
            return await scraper.discover_categories()

    try:
        discovered = asyncio.run(discover())
    except Exception as exc:
        from src.logging_setup import mask_addresses

        raise click.ClickException(
            f"routes sync: обход разделов {site} не удался, список не менялся: "
            f"{type(exc).__name__}: {mask_addresses(str(exc))}"
        ) from exc

    storage.init_db()
    Session = storage.make_session()
    with Session() as session:
        plan = site_routes.plan_route_sync(session, site, discovered)
        click.echo(
            f"{site}: на сайте {len(plan.discovered)} разделов; новых {len(plan.added)}, "
            f"вернулись {len(plan.returned)}, пропали {len(plan.missing)}, "
            f"без изменений {len(plan.unchanged)}"
        )
        for label, slugs in (("+", plan.added), ("↺", plan.returned), ("−", plan.missing)):
            for slug in slugs:
                click.echo(f"  {label} {slug}")
        refusal = plan.refusal()
        if refusal is not None:
            click.echo(f"⚠ {refusal}")
        if dry_run:
            click.echo("dry-run: ничего не записано")
            return
        try:
            site_routes.apply_route_sync(session, plan, allow_shrink=allow_shrink)
        except site_routes.RouteSyncRefused as exc:
            session.rollback()
            raise click.ClickException(
                f"routes sync: отказ, список не менялся — {exc}. Если разделы и правда "
                "исчезли с сайта, повторить с --allow-shrink"
            ) from exc
        session.commit()
        log.info(
            "site_routes_synced",
            site=site,
            discovered=len(plan.discovered),
            added=len(plan.added),
            returned=len(plan.returned),
            missing=len(plan.missing),
        )
        click.echo("записано" if plan.changes else "изменений нет")


@routes_group.command("list")
@click.option("--site", "site", default=None, help="Только этот сайт.")
@click.option("--all", "show_all", is_flag=True, help="Показать и выключенные.")
def routes_list(site: str | None, show_all: bool) -> None:
    """Разделы, которые обходит полный сбор."""
    storage.init_db()
    Session = storage.make_session()
    with Session() as session:
        stmt = select(storage.SiteRoute).order_by(storage.SiteRoute.site, storage.SiteRoute.id)
        if site:
            stmt = stmt.where(storage.SiteRoute.site == site)
        if not show_all:
            stmt = stmt.where(storage.SiteRoute.is_active.is_(True))
        rows = session.scalars(stmt).all()
        for row in rows:
            mark = " " if row.is_active else "×"
            click.echo(f"{mark} {row.site}  {row.slug}  (виден {row.last_seen_at:%Y-%m-%d})")
        click.echo(f"всего: {len(rows)}")


@cli.group("category")
def category_group() -> None:
    """Управление категориями (для category-режима скрейпинга)."""


@category_group.command("add")
@click.argument("key")
@click.argument("label_ru")
@click.option("--label-az", default=None)
@click.option("--pharmonline-slug", default=None)
@click.option("--aptekonline-slug", default=None)
@click.option("--aloe-slug", default=None)
def category_add(
    key: str,
    label_ru: str,
    label_az: str | None,
    pharmonline_slug: str | None,
    aptekonline_slug: str | None,
    aloe_slug: str | None,
) -> None:
    """Добавить или обновить категорию."""
    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        cat = watchlist.add_category(
            s,
            key=key,
            label_ru=label_ru,
            label_az=label_az,
            pharmonline_slug=pharmonline_slug,
            aptekonline_slug=aptekonline_slug,
            aloe_slug=aloe_slug,
        )
        slugs = (
            f"ph={cat.pharmonline_slug or '—'} ap={cat.aptekonline_slug or '—'} "
            f"al={cat.aloe_slug or '—'}"
        )
        click.echo(f"OK: #{cat.id} {cat.key} ({cat.label_ru}) — {slugs}")


def _sync_pharmonline_categories(session, discovered: list[tuple[str, str]]) -> tuple[int, int]:
    """Upsert обнаруженных (slug, name) категорий pharmonline. Уже замапленные
    (по pharmonline_slug) пропускаются. key = `pharma_{slug}` (конвенция проекта).
    Возвращает (добавлено, пропущено). Чистая функция — тестируется без сети.
    """
    existing = {
        c.pharmonline_slug
        for c in session.scalars(
            select(storage.Category).where(storage.Category.pharmonline_slug.is_not(None))
        )
    }
    added = skipped = 0
    for slug, name in discovered:
        slug = (slug or "").strip()
        if not slug or slug in existing:
            skipped += 1
            continue
        watchlist.add_category(
            session,
            key=f"pharma_{slug}",
            label_ru=(name or slug),
            label_az=(name or slug),
            pharmonline_slug=slug,
        )
        existing.add(slug)
        added += 1
    return added, skipped


@category_group.command("sync-pharmonline")
@click.option("--dry-run", is_flag=True, help="Только показать, сколько добавится")
def category_sync_pharmonline(dry_run: bool) -> None:
    """Авто-обнаружить ВСЕ категории pharmonline через DDP `getFilterParam` и
    засеять недостающие в БД.

    Чинит неполное покрытие: было заведено 53 категории из 205 на сайте → ночной
    прогон видел ~половину каталога. После sync прогон покрывает весь pharmonline.
    Требует IPROYAL_* + PHARMONLINE_USE_DDP в окружении (residential-прокси для DDP).
    """
    import asyncio

    from src.scrapers.pharmonline_ddp import PharmonlineDDPScraper

    storage.init_db()

    async def _fetch() -> list[tuple[str, str]]:
        async with PharmonlineDDPScraper() as sc:
            flt = await sc._ddp.call(
                "getFilterParam",
                [{"query": {}, "sortBy": {"totalMinPrice": 1}, "productLimit": 24}, sc._locale],
                timeout=30.0,
            )
            return [
                (c.get("path"), c.get("name")) for c in (flt.get("category") or []) if c.get("path")
            ]

    discovered = asyncio.run(_fetch())
    click.echo(f"DDP getFilterParam вернул {len(discovered)} категорий pharmonline")

    Session = storage.make_session()
    with Session() as s:
        if dry_run:
            existing = {
                c.pharmonline_slug
                for c in s.scalars(
                    select(storage.Category).where(storage.Category.pharmonline_slug.is_not(None))
                )
            }
            new = [sl for sl, _ in discovered if sl and sl not in existing]
            click.echo(
                f"[dry-run] добавилось бы новых: {len(new)} (уже есть: {len(discovered) - len(new)})"
            )
            return
        added, skipped = _sync_pharmonline_categories(s, discovered)
        click.echo(f"Добавлено новых категорий: {added}, пропущено (уже замаплены): {skipped}")


@category_group.command("list")
@click.option("--all", "show_all", is_flag=True, help="Включая деактивированные")
def category_list(show_all: bool) -> None:
    """Список категорий."""
    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        maybe_seed_categories(s)
        rows = watchlist.list_categories(s, active_only=not show_all)
        if not rows:
            click.echo("(нет категорий — добавь через `category add` или `category seed`)")
            return
        for cat in rows:
            mark = "✓" if cat.is_active else "✗"
            click.echo(
                f"  [{mark}] #{cat.id:3d} {cat.key:30s} {cat.label_ru[:30]:30s}  "
                f"ph={cat.pharmonline_slug or '—':25s} "
                f"ap={cat.aptekonline_slug or '—':10s} "
                f"al={cat.aloe_slug or '—'}"
            )


@category_group.command("remove")
@click.argument("cat_id", type=int)
def category_remove(cat_id: int) -> None:
    """Удалить категорию."""
    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        ok = watchlist.remove_category(s, cat_id)
        click.echo("OK: removed" if ok else f"Not found: #{cat_id}")


@category_group.command("toggle")
@click.argument("cat_id", type=int)
def category_toggle(cat_id: int) -> None:
    """Активировать/деактивировать без удаления."""
    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        cat = watchlist.toggle_category(s, cat_id)
        if not cat:
            click.echo(f"Not found: #{cat_id}")
            return
        click.echo(f"OK: #{cat.id} {cat.key} is_active={cat.is_active}")


@category_group.command("seed")
def category_seed() -> None:
    """Импорт категорий из config/categories.yaml."""
    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        n = watchlist.seed_categories_from_yaml(s, CONFIG_PATH)
        click.echo(f"OK: seeded {n} categories from {CONFIG_PATH}")


# ============================================================================
# RECIPIENTS — CRUD получателей email-рассылки
# ============================================================================


@cli.group("recipient")
def recipient_group() -> None:
    """Управление получателями email-рассылки."""


@recipient_group.command("add")
@click.argument("email")
@click.option("--name", default=None, help="Имя получателя (опционально)")
def recipient_add(email: str, name: str | None) -> None:
    """Добавить или активировать получателя."""
    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        r = watchlist.add_recipient(s, email, name)
        click.echo(f"OK: {r.email} ({r.name or '—'}) is_active={r.is_active}")


@recipient_group.command("list")
@click.option("--active-only", is_flag=True, help="Только активные")
def recipient_list(active_only: bool) -> None:
    """Список получателей."""
    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        rows = watchlist.list_recipients(s, active_only=active_only)
        if not rows:
            click.echo("(нет получателей)")
            return
        for r in rows:
            mark = "✓" if r.is_active else "✗"
            click.echo(f"  [{mark}] {r.email}  {r.name or ''}")


@recipient_group.command("remove")
@click.argument("email")
def recipient_remove(email: str) -> None:
    """Удалить получателя."""
    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        ok = watchlist.remove_recipient(s, email)
        click.echo("OK: removed" if ok else f"Not found: {email}")


@recipient_group.command("toggle")
@click.argument("email")
def recipient_toggle(email: str) -> None:
    """Активировать/деактивировать получателя без удаления."""
    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        r = watchlist.toggle_recipient(s, email)
        if not r:
            click.echo(f"Not found: {email}")
            return
        click.echo(f"OK: {r.email} is_active={r.is_active}")


@recipient_group.command("update")
@click.argument("email")
@click.option("--new-email", default=None, help="Новый email")
@click.option("--name", default=None, help="Новое имя")
def recipient_update(email: str, new_email: str | None, name: str | None) -> None:
    """Изменить email или имя существующей записи."""
    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        r = watchlist.update_recipient(s, email, new_email=new_email, name=name)
        if not r:
            click.echo(f"Not found: {email}")
            return
        click.echo(f"OK: {r.email} ({r.name or '—'})")


# ============================================================================
# WATCHLIST — CRUD конкретных отслеживаемых SKU
# ============================================================================


@cli.group("watchlist")
def watchlist_group() -> None:
    """Управление списком конкретных товаров для отслеживания."""


@watchlist_group.command("add")
@click.argument("name")
@click.option("--brand", default=None)
@click.option("--dosage", default=None)
@click.option("--pack-size", default=None)
@click.option("--search-query", default=None, help="Текст для site search")
@click.option("--pharmonline-url", default=None)
@click.option("--aptekonline-url", default=None)
@click.option("--aloe-url", default=None)
@click.option("--notes", default=None)
def watchlist_add(name: str, **kw) -> None:
    """Добавить товар в watchlist."""
    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        tp = watchlist.add_tracked_product(s, name, **kw)
        click.echo(f"OK: tracked #{tp.id} — {tp.canonical_name}")


@watchlist_group.command("list")
@click.option("--all", "show_all", is_flag=True, help="Включая деактивированные")
def watchlist_list(show_all: bool) -> None:
    """Список отслеживаемых товаров."""
    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        rows = watchlist.list_tracked(s, active_only=not show_all)
        if not rows:
            click.echo(
                "(watchlist пуст — добавь товары через `watchlist add` или `watchlist import`)"
            )
            return
        for tp in rows:
            mark = "✓" if tp.is_active else "✗"
            urls = {link.site: link.url for link in tp.links}
            confirmed = sum(1 for link in tp.links if link.status == "confirmed" and link.url)
            click.echo(
                f"  [{mark}] #{tp.id} {tp.canonical_name}"
                + (f" ({tp.brand})" if tp.brand else "")
                + (f" {tp.dosage}" if tp.dosage else "")
                + f" — {confirmed}/3 sites linked"
            )


@watchlist_group.command("remove")
@click.argument("tracked_id", type=int)
def watchlist_remove(tracked_id: int) -> None:
    """Удалить запись из watchlist."""
    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        ok = watchlist.remove_tracked(s, tracked_id)
        click.echo("OK: removed" if ok else f"Not found: #{tracked_id}")


@watchlist_group.command("link")
@click.argument("tracked_id", type=int)
@click.option("--site", required=True, type=click.Choice(list(watchlist.SITES)))
@click.option("--url", required=True)
@click.option(
    "--status", default="confirmed", type=click.Choice(["pending", "confirmed", "not_found"])
)
def watchlist_link(tracked_id: int, site: str, url: str, status: str) -> None:
    """Привязать конкретный URL к товару на конкретном сайте."""
    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        link = watchlist.set_link_url(s, tracked_id, site, url, status=status)
        if not link:
            click.echo(f"Tracked product #{tracked_id} not found")
            return
        click.echo(f"OK: tracked #{tracked_id} on {site} → {url} ({status})")


@watchlist_group.command("import")
@click.argument("csv_path", type=click.Path(exists=True, dir_okay=False))
def watchlist_import(csv_path: str) -> None:
    """Массовый импорт из CSV."""
    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        n = watchlist.import_from_csv(s, Path(csv_path))
        click.echo(f"OK: imported {n} products from {csv_path}")


@watchlist_group.command("export")
@click.argument("csv_path", type=click.Path(dir_okay=False))
def watchlist_export(csv_path: str) -> None:
    """Экспорт текущего watchlist в CSV (для редактирования вручную)."""
    storage.init_db()
    Session = storage.make_session()
    with Session() as s:
        n = watchlist.export_to_csv(s, Path(csv_path))
        click.echo(f"OK: exported {n} products to {csv_path}")


if __name__ == "__main__":
    cli()
