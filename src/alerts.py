"""Real-time alerts: правила, dedup, доставка по каналам.

Архитектура:
1. Клиент создаёт `AlertRule` (через CLI или дашборд) — тип + параметры + каналы
2. После каждого прогона `evaluate_rules(session, run_id)` запускается:
   - Для каждого активного правила — соответствующий detector
   - Каждое детектированное событие проверяется на dedup (cooldown_hours)
   - Не-дубликаты создают `AlertEvent` и отправляются по всем `channels`

Поддерживаемые типы правил:
- `undercut_threshold` — конкурент дешевле клиента на ≥ params["min_pct"]
- `price_drop_pct` — клиент или любой сайт уронил цену на ≥ params["min_pct"] vs предыдущий прогон
- `price_change_pct` — цена конкретного товара изменилась на ≥ params["min_pct"] в любую сторону
- `new_product` — на сайте появился новый SKU (был не в предыдущем прогоне)
- `promo_started` — на конкуренте запустилась новая промо-кампания
- `price_raise_opportunity` — клиент дешевле всех на ≥ params["min_pct"]
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from src._time import utcnow
from src import site_profile
from typing import Any, Callable

import structlog
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from src.storage import (
    AlertEvent,
    AlertRule,
    Match,
    PriceSnapshot,
    Product,
    Promo,
    Run,
    has_unfinished_run,
    latest_financial_run_ids_by_site,
    run_is_financially_eligible,
    run_is_partial_price_alert_eligible,
    run_is_watchlist_price_alert_eligible,
)
from src.run_lock import try_shared_scrape_read_lock

log = structlog.get_logger()

CLIENT_SITE = site_profile.CLIENT_SITE
COMPETITOR_SITES = site_profile.COMPETITOR_SITES


@dataclass
class CandidateEvent:
    """Не-дедуплицированный детектированный события — кандидат на AlertEvent."""

    rule_type: str
    dedup_key: str
    severity: str  # info / warning / critical
    title: str
    detail: str
    payload: dict


# === DETECTORS ===


def _drop_is_promo(prev: PriceSnapshot, snap: PriceSnapshot) -> bool:
    """Цену к оплате снизила акция, а обычная цена не упала.

    Сборщики пишут обычную (перечёркнутую) цену в ``price``, акционную — в
    ``discount_price``. Если обычная цена осталась прежней или выросла, а цена к
    оплате упала, это началась или углубилась акция, а не подешевел товар.
    2026-11-02 тик раздела aloe «Uşaq dünyası» прислал 102 «Цена упала» (70
    critical): у всех 102 обычная цена не изменилась, а на сайте началась
    распродажа (прогон #1207, сверено с базой и с aloe.az).
    """
    # Ноль — не акция: цена к оплате (`discount_price or price`) его отбрасывает.
    if not snap.discount_price or snap.price is None or prev.price is None:
        return False
    if snap.discount_price >= snap.price:
        return False
    return snap.price >= prev.price - 0.005


def _promo_drop_copy(
    product: Product, prev_price: float, curr_price: float, regular: float, pct: float
) -> tuple[str, str]:
    return (
        f"Акция −{pct:.1f}%: {product.name[:60]}",
        (
            f"{product.site}: {prev_price:.2f} → {curr_price:.2f} ₼ по акции "
            f"(−{pct:.1f}%), обычная цена {regular:.2f} ₼."
        ),
    )


def _detect_undercut_threshold(session: Session, run_id: int, params: dict) -> list[CandidateEvent]:
    """Конкурент дешевле клиента на ≥ min_pct."""
    min_pct = float(params.get("min_pct", 5.0))
    out: list[CandidateEvent] = []
    current_run = session.get(Run, run_id)
    if current_run is None:
        return []
    matches = session.scalars(
        select(Match).where(Match.tenant_id == current_run.tenant_id)
    ).all()
    snapshots = _financial_snapshots_for_matches(
        session,
        matches,
        tenant_id=current_run.tenant_id,
        include_run_id=run_id,
    )
    for m in matches:
        prices = _prices_for_match(session, m, run_id, snapshots_cache=snapshots)
        client_price = prices.get(CLIENT_SITE)
        if client_price is None:
            continue
        for site in COMPETITOR_SITES:
            comp_price = prices.get(site)
            if comp_price is None or comp_price >= client_price:
                continue
            diff_pct = (client_price - comp_price) / client_price * 100
            if diff_pct < min_pct:
                continue
            sev = "critical" if diff_pct >= 10 else "warning"
            out.append(
                CandidateEvent(
                    rule_type="undercut_threshold",
                    dedup_key=f"undercut|m={m.id}|site={site}",
                    severity=sev,
                    title=f"{site} дешевле на {diff_pct:.1f}%: {m.canonical_name}",
                    detail=(
                        f"Клиент: {client_price:.2f} ₼, {site}: {comp_price:.2f} ₼ "
                        f"(−{diff_pct:.1f}%)."
                    ),
                    payload={
                        "match_id": m.id,
                        "site": site,
                        "client_price": client_price,
                        "competitor_price": comp_price,
                        "diff_pct": round(diff_pct, 2),
                    },
                )
            )
    return out


def _detect_price_drop(session: Session, run_id: int, params: dict) -> list[CandidateEvent]:
    """Любой сайт уронил цену на ≥ min_pct относительно предыдущего snapshot'а.

    Diff-only-aware (2026-05-09): «предыдущий» — последний snapshot из
    более ранних прогонов (не обязательно из соседнего ok-прогона; цена
    могла стоять стабильно неделю и не писаться в snapshots).
    """
    from src.storage import curr_and_prev_snapshots_for_run

    min_pct = float(params.get("min_pct", 10.0))
    site_filter = params.get("site")  # None = все сайты, иначе только указанный
    out: list[CandidateEvent] = []

    current_run = session.get(Run, run_id)
    if current_run is None:
        return []

    curr_snaps, prev_by_product = curr_and_prev_snapshots_for_run(
        session,
        current_run,
        financially_eligible_only=True,
    )

    for snap in curr_snaps:
        prev = prev_by_product.get(snap.product_id)
        if not prev:
            continue
        prev_price = prev.discount_price or prev.price
        curr_price = snap.discount_price or snap.price
        if prev_price is None or curr_price is None or prev_price <= 0:
            continue
        drop_pct = (prev_price - curr_price) / prev_price * 100
        if drop_pct < min_pct:
            continue
        product = snap.product
        from src.product_policy import policy_offer_eligibility

        if not policy_offer_eligibility(product).eligible:
            continue
        if site_filter and product.site != site_filter:
            continue
        sev = "warning" if drop_pct < 20 else "critical"
        payload = {
            "product_id": product.id,
            "site": product.site,
            "prev_price": prev_price,
            "curr_price": curr_price,
            "drop_pct": round(drop_pct, 2),
        }
        if _drop_is_promo(prev, snap):
            title, detail = _promo_drop_copy(product, prev_price, curr_price, snap.price, drop_pct)
            payload |= {"cause": "promo", "regular_price": snap.price}
        else:
            title = f"Цена упала на {drop_pct:.1f}%: {product.name[:60]}"
            detail = f"{product.site}: {prev_price:.2f} → {curr_price:.2f} ₼ (−{drop_pct:.1f}%)."
        out.append(
            CandidateEvent(
                rule_type="price_drop_pct",
                dedup_key=f"drop|p={product.id}",
                severity=sev,
                title=title,
                detail=detail,
                payload=payload,
            )
        )
    return out


def _detect_price_change(session: Session, run_id: int, params: dict) -> list[CandidateEvent]:
    """Любая заметная смена цены относительно последнего verified snapshot'а.

    В отличие от ``price_drop_pct`` это правило намеренно ловит и рост, и
    снижение. Для частичного watchlist-прогона базовая цена всё равно берётся
    только из предыдущего финансово-eligible полного каталога: короткий тик
    сообщает один локальный факт, а не строит вывод из двух неполных выборок.
    """
    from src.storage import curr_and_prev_snapshots_for_run

    min_pct = float(params.get("min_pct", 5.0))
    site_filter = params.get("site")
    out: list[CandidateEvent] = []

    current_run = session.get(Run, run_id)
    if current_run is None:
        return []

    curr_snaps, prev_by_product = curr_and_prev_snapshots_for_run(
        session,
        current_run,
        financially_eligible_only=True,
    )
    for snap in curr_snaps:
        prev = prev_by_product.get(snap.product_id)
        if prev is None:
            continue
        prev_price = prev.discount_price or prev.price
        curr_price = snap.discount_price or snap.price
        if prev_price is None or curr_price is None or prev_price <= 0:
            continue
        change_pct = (curr_price - prev_price) / prev_price * 100
        if abs(change_pct) < min_pct:
            continue
        product = snap.product
        from src.product_policy import policy_offer_eligibility

        if not policy_offer_eligibility(product).eligible:
            continue
        if site_filter and product.site != site_filter:
            continue
        direction = "up" if change_pct > 0 else "down"
        amount = abs(change_pct)
        change_word = "выросла" if direction == "up" else "снизилась"
        sign = "+" if direction == "up" else "−"
        severity = "critical" if amount >= 20 else "warning"
        payload = {
            "product_id": product.id,
            "site": product.site,
            "prev_price": prev_price,
            "curr_price": curr_price,
            "change_pct": round(change_pct, 2),
            "direction": direction,
        }
        if direction == "down" and _drop_is_promo(prev, snap):
            title, detail = _promo_drop_copy(product, prev_price, curr_price, snap.price, amount)
            payload |= {"cause": "promo", "regular_price": snap.price}
        else:
            title = f"Цена {change_word} на {amount:.1f}%: {product.name[:60]}"
            detail = (
                f"{product.site}: {prev_price:.2f} → {curr_price:.2f} ₼ ({sign}{amount:.1f}%)."
            )
        out.append(
            CandidateEvent(
                rule_type="price_change_pct",
                dedup_key=f"change|p={product.id}|direction={direction}",
                severity=severity,
                title=title,
                detail=detail,
                payload=payload,
            )
        )
    return out


def _detect_new_product(session: Session, run_id: int, params: dict) -> list[CandidateEvent]:
    """Появились товары впервые в БД (нет snapshot'ов до текущего прогона).

    Diff-only-aware (2026-05-09): «новый» = нет snapshot'ов до current_run.
    Плюс товар должен был появиться после прошлого проверенного сбора сайта —
    см. `storage.new_product_cutoffs_by_site`.
    """
    from src.storage import curr_and_prev_snapshots_for_run, new_product_cutoffs_by_site

    site_filter = params.get("site")
    out: list[CandidateEvent] = []

    current_run = session.get(Run, run_id)
    if current_run is None:
        return []

    curr_snaps, prev_by_product = curr_and_prev_snapshots_for_run(
        session,
        current_run,
        financially_eligible_only=True,
    )
    cutoffs = new_product_cutoffs_by_site(
        session, current_run, {snap.product.site for snap in curr_snaps}
    )
    for snap in curr_snaps:
        if snap.product_id in prev_by_product:
            continue
        product = snap.product
        if product.first_seen_at < cutoffs[product.site]:
            continue
        from src.product_policy import policy_offer_eligibility

        if not policy_offer_eligibility(product).eligible:
            continue
        if site_filter and product.site != site_filter:
            continue
        out.append(
            CandidateEvent(
                rule_type="new_product",
                dedup_key=f"new|p={product.id}",
                severity="info",
                title=f"Новый товар на {product.site}: {product.name[:60]}",
                detail=(f"Цена: {snap.price or '?'} ₼. Появился впервые на {product.site}."),
                payload={"product_id": product.id, "site": product.site},
            )
        )
    return out


def _detect_promo_started(session: Session, run_id: int, params: dict) -> list[CandidateEvent]:
    """Новые промо-кампании на конкурентах."""
    from sqlalchemy import and_, or_

    out: list[CandidateEvent] = []
    current_run = session.get(Run, run_id)
    if current_run is None:
        return []
    curr_promos = session.scalars(select(Promo).where(Promo.run_id == run_id)).all()
    current_sites = {promo.site for promo in curr_promos}
    previous_by_site = latest_financial_run_ids_by_site(
        session,
        current_sites,
        tenant_id=current_run.tenant_id,
        before_run_id=run_id,
    )
    if not previous_by_site:
        return []
    previous_promos = session.scalars(
        select(Promo).where(
            or_(
                *(
                    and_(Promo.site == site, Promo.run_id == previous_run_id)
                    for site, previous_run_id in previous_by_site.items()
                )
            )
        )
    ).all()
    prev_keys = {
        (promo.site, promo.title) for promo in previous_promos
    }
    for promo in curr_promos:
        if (promo.site, promo.title) in prev_keys:
            continue
        out.append(
            CandidateEvent(
                rule_type="promo_started",
                dedup_key=f"promo|{promo.site}|{promo.title[:80]}",
                severity="warning",
                title=f"Новая промо у {promo.site}: {promo.title[:60]}",
                detail=promo.title,
                payload={"site": promo.site, "title": promo.title, "url": promo.landing_url},
            )
        )
    return out


def _detect_price_raise_opportunity(
    session: Session, run_id: int, params: dict
) -> list[CandidateEvent]:
    """Клиент дешевле всех конкурентов на ≥ min_pct.

    Разрыв меряется от самого дешёвого конкурента, а не от медианы: при двух
    конкурентах медиана `sorted(...)[len // 2]` — это дорогой из двух, и алерт
    шёл клиенту, который равен дешёвому конкуренту или стоит между двумя
    (замер 2026-10-30 на копии каталога: «Neo-Rektol» 14.40 при aptekonline
    14.40 и aloe 15.90 — «+10.4%»). Совет ROI «подними цену»
    (`roi._price_raise_opportunities`) переводится на то же правило в PR #119.

    В payload — `cheapest_competitor` и `cheapest_competitor_site`. События,
    записанные до этой правки, несут `median_competitor`; фронтенд
    (`frontend/src/lib/alert-copy.ts`) читает оба.

    Конкурент с ценой 0 считается самым дешёвым и глушит алерт: с такой
    ценой «дешевле всех» не проверить. Так же ведёт себя совет ROI в #119.
    """
    min_pct = float(params.get("min_pct", 7.0))
    out: list[CandidateEvent] = []
    current_run = session.get(Run, run_id)
    if current_run is None:
        return []
    matches = session.scalars(
        select(Match).where(Match.tenant_id == current_run.tenant_id)
    ).all()
    snapshots = _financial_snapshots_for_matches(
        session,
        matches,
        tenant_id=current_run.tenant_id,
        include_run_id=run_id,
    )
    for m in matches:
        prices = _prices_for_match(session, m, run_id, snapshots_cache=snapshots)
        client_price = prices.get(CLIENT_SITE)
        if client_price is None or client_price <= 0:
            continue  # цена 0 → иначе деление на 0 в gap_pct
        comp_prices = [(s, p) for s, p in prices.items() if s in COMPETITOR_SITES and p is not None]
        if not comp_prices:
            continue
        cheapest_site, cheapest = min(comp_prices, key=lambda sp: (sp[1], sp[0]))
        if cheapest <= client_price:
            continue  # клиент не дешевле всех
        gap_pct = (cheapest - client_price) / client_price * 100
        if gap_pct < min_pct:
            continue
        out.append(
            CandidateEvent(
                rule_type="price_raise_opportunity",
                dedup_key=f"raise|m={m.id}",
                severity="info",
                title=f"Можно поднять: {m.canonical_name} (+{gap_pct:.1f}%)",
                detail=(
                    f"Клиент: {client_price:.2f} ₼. "
                    f"Самый дешёвый конкурент — {cheapest_site}: {cheapest:.2f} ₼."
                ),
                payload={
                    "match_id": m.id,
                    "client_price": client_price,
                    "cheapest_competitor": cheapest,
                    "cheapest_competitor_site": cheapest_site,
                    "gap_pct": round(gap_pct, 2),
                },
            )
        )
    return out


def _noop_detector(*_args, **_kwargs) -> list[CandidateEvent]:
    """No-op detector для правил, у которых события создаются вне dispatcher'а.

    `site_drop_smoke` — пример: events эмитятся напрямую из
    `_smoke_test_per_site_coverage` в `src/main.py` сразу после persist'а.
    Регистрируем no-op чтобы `evaluate_rules` не логировал
    `alerts_unknown_rule_type` warning'ом на каждый прогон.
    """
    return []


DETECTORS: dict[str, Callable[[Session, int, dict], list[CandidateEvent]]] = {
    "undercut_threshold": _detect_undercut_threshold,
    "price_drop_pct": _detect_price_drop,
    "price_change_pct": _detect_price_change,
    "new_product": _detect_new_product,
    "promo_started": _detect_promo_started,
    "price_raise_opportunity": _detect_price_raise_opportunity,
    "site_drop_smoke": _noop_detector,
}

# A confirmed watchlist URL is enough evidence for one local fact: the price
# of this very product changed relative to its last verified catalog value.
# It is *not* enough to publish a catalogue-wide undercut, assortment, promo,
# or price-raise recommendation, because the other side of that comparison may
# not have been refreshed in this short tick.
_WATCHLIST_REALTIME_RULE_TYPES = frozenset({"price_drop_pct", "price_change_pct"})


def _allowed_rule_types_for_run(run: Run | None) -> set[str] | None:
    """Return ``None`` for a full trusted run, or a narrow partial allowlist."""
    if run_is_financially_eligible(run):
        return None
    if run_is_watchlist_price_alert_eligible(run):
        return set(_WATCHLIST_REALTIME_RULE_TYPES)
    return set()


# === EVALUATION ENGINE ===


def evaluate_rules(
    session: Session,
    run_id: int | None = None,
    rule_ids: list[int] | None = None,
    *,
    tenant_id: int = 1,
    _shared_lock_held: bool = False,
) -> list[AlertEvent]:
    """Прогнать все активные правила, создать AlertEvent для не-дубликатов.

    `run_id=None` — внешний auto-select: только completed и не superseded
    full-catalog lineage. Явный `run_id` — внутренний in-pipeline путь,
    который может вычислять алерты до установки `finished_at`.

    `rule_ids` — если задан, прогоняются только указанные правила.
    """
    if run_id is None and not _shared_lock_held:
        with try_shared_scrape_read_lock(session) as acquired:
            if not acquired:
                log.warning("alerts_auto_select_scrape_in_progress", tenant_id=tenant_id)
                return []
            return evaluate_rules(
                session,
                run_id=None,
                rule_ids=rule_ids,
                tenant_id=tenant_id,
                _shared_lock_held=True,
            )

    run: Run | None = None
    if run_id is None:
        from src import roi as roi_mod

        if has_unfinished_run(session, tenant_id=tenant_id):
            log.warning(
                "alerts_auto_select_run_in_progress",
                tenant_id=tenant_id,
            )
            return []
        if not roi_mod.financial_inputs_are_fresh(session, tenant_id=tenant_id):
            log.warning(
                "alerts_auto_select_inputs_unverified",
                tenant_id=tenant_id,
            )
            return []
        recent = session.scalars(
            select(Run)
            .where(
                Run.status.in_(["ok", "degraded"]),
                Run.finished_at.is_not(None),
                Run.tenant_id == tenant_id,
            )
            .order_by(desc(Run.finished_at), desc(Run.id))
            .limit(100)
        ).all()
        run = next((item for item in recent if run_is_financially_eligible(item)), None)
        if run is not None:
            run_id = run.id
    else:
        run = session.get(Run, run_id)
        if run is not None:
            tenant_id = run.tenant_id

    allowed_rule_types = _allowed_rule_types_for_run(run)
    if not allowed_rule_types and not run_is_financially_eligible(run):
        log.warning(
            "alerts_run_not_eligible",
            run_id=run_id,
            status=run.status if run else None,
        )
        return []

    current_run = session.get(Run, run_id)
    from src.product_policy import policy_rollout_eligibility

    rollout = policy_rollout_eligibility(
        session,
        tenant_id=current_run.tenant_id if current_run is not None else 1,
    )
    if not rollout.eligible:
        log.warning("alerts_policy_gate_closed", run_id=run_id, reason=rollout.reason)
        return []

    stmt = select(AlertRule).where(AlertRule.is_active.is_(True))
    if rule_ids:
        stmt = stmt.where(AlertRule.id.in_(rule_ids))
    if allowed_rule_types is not None:
        stmt = stmt.where(AlertRule.rule_type.in_(allowed_rule_types))
    rules = session.scalars(stmt).all()

    fired: list[AlertEvent] = []
    for rule in rules:
        detector = DETECTORS.get(rule.rule_type)
        if detector is None:
            log.warning("alerts_unknown_rule_type", rule_type=rule.rule_type)
            continue
        try:
            candidates = detector(session, run_id, rule.params or {})
        except Exception as e:
            log.exception("alerts_detector_failed", rule_type=rule.rule_type, error=str(e))
            continue

        for cand in candidates:
            if _is_duplicate(
                session,
                cand.dedup_key,
                rule.cooldown_hours,
                tenant_id=tenant_id,
            ):
                continue
            event = AlertEvent(
                rule_id=rule.id,
                rule_type=cand.rule_type,
                dedup_key=cand.dedup_key,
                severity=cand.severity,
                title=cand.title,
                detail=cand.detail,
                payload={**(cand.payload or {}), "source_run_id": run_id},
                tenant_id=tenant_id,
            )
            session.add(event)
            session.flush()
            fired.append(event)

    session.commit()
    log.info("alerts_evaluated", run_id=run_id, fired=len(fired), rules=len(rules))
    # Prometheus metrics: count by severity + rule_type
    try:
        from src.observability import metrics

        for ev in fired:
            metrics.alert_events_total.labels(
                severity=ev.severity,
                rule_type=ev.rule_type or "unknown",
            ).inc()
    except Exception:
        pass
    return fired


# ─── Лавина ценовых событий одного сбора ─────────────────────────────────────
#
# 2026-11-02 один тик раздела aloe «Uşaq dünyası» (прогон #1207) прислал
# администратору письмо со 102 ценовыми событиями (70 critical). Сверка с базой
# и с aloe.az: у всех 102 обычная цена осталась прежней, на сайте началась
# распродажа раздела, и монитор записал её верно (`price` — обычная,
# `discount_price` — акционная). Ошибкой было не значение, а подача: сто строк
# про одну новость о разделе.
#
# Поэтому события одного сбора сворачиваются, когда их много, и отдельно по
# причине: акция (`payload.cause == "promo"`, см. `_drop_is_promo`) — это новость
# «в разделе распродажа», а массовое падение обычной цены — повод проверить
# раздел: аптека переписала цены или сменилась вёрстка и перечёркнутая цена
# перестала находиться. Смешивать их в одну сводку нельзя: второй текст про
# первые события неверен.
#
# Порог двойной: и число событий, и их доля среди товаров, у которых этот сбор
# застал цену к оплате сдвинувшейся в ту же сторону (для падений и акций — среди
# подешевевших, для «цена изменилась» — среди всех изменившихся). Одной доли
# мало — в разделе из трёх товаров она всегда единица; одного числа мало — на
# полном каталоге сотня настоящих падений возможна. Доля от всех изменившихся
# #1207 не ловила: 102 падения на 10% и больше из 207 изменившихся — 0.49; из
# 192 подешевевших — 0.53. «Подешевевшие» считаются от последней записи любого
# прогона, а события — от доверенной цены, поэтому товары самой группы в
# знаменатель добавляются всегда: доля не бывает больше единицы.
MASS_MOVE_MIN_EVENTS = 10
MASS_MOVE_MIN_SHARE = 0.5

_MASS_MOVE_WORDING = {"price_drop_pct": "падение", "price_change_pct": "изменение"}


def _is_mass_move(group: list[AlertEvent], *, moved_products: int) -> bool:
    if len(group) < MASS_MOVE_MIN_EVENTS or moved_products <= 0:
        return False
    return len(group) / moved_products >= MASS_MOVE_MIN_SHARE


def _event_cause(event: AlertEvent) -> str | None:
    cause = (event.payload or {}).get("cause")
    return cause if isinstance(cause, str) else None


def _mass_move_summary(
    rule_type: str, cause: str | None, group: list[AlertEvent]
) -> AlertEvent:
    """Одно событие вместо группы: сколько, насколько и куда смотреть.

    Товаров в payload намеренно нет: событие про раздел, а не про товар, и
    каждое из свёрнутых уже прошло политику в своём детекторе.
    """
    sites = sorted({(e.payload or {}).get("site") for e in group} - {None})
    where = ", ".join(sites) if sites else "сайт не указан"
    moves = sorted(
        abs(float((e.payload or {}).get("drop_pct") or (e.payload or {}).get("change_pct")))
        for e in group
        if (e.payload or {}).get("drop_pct") is not None
        or (e.payload or {}).get("change_pct") is not None
    )
    median = moves[len(moves) // 2] if moves else None
    spread = (
        f"Разброс от {moves[0]:.1f}% до {moves[-1]:.1f}%, медиана {median:.1f}%."
        if moves
        else None
    )
    if cause == "promo":
        title = f"Акция в разделе: {where}, {len(group)} товаров"
        lines = [
            "За один частичный сбор акция началась или углубилась сразу "
            f"у {len(group)} товаров ({where})."
        ]
        if spread:
            lines.append("Скидка к прежней цене к оплате: " + spread[0].lower() + spread[1:])
        lines.append(
            "Обычная цена у этих товаров не упала: на сайте распродажа, "
            "акционные цены записаны отдельно от обычных."
        )
    else:
        word = _MASS_MOVE_WORDING.get(rule_type, "изменение")
        title = f"Массовое {word} цен: {where}, {len(group)} товаров"
        lines = [f"За один частичный сбор цена изменилась сразу у {len(group)} товаров ({where})."]
        if spread:
            lines.append(spread)
        lines.append(
            "Столько сразу — это про раздел, а не про товары: аптека переписала "
            "цены раздела, или на сайте сменилась вёрстка и перечёркнутая цена "
            "перестала находиться — тогда акционный ценник записался как обычный. "
            "Раздел стоит открыть на сайте."
        )
    if group:
        lines.append("Например: " + "; ".join(e.title for e in group[:3]) + ".")
    source_run_id = (group[0].payload or {}).get("source_run_id")
    payload = {
        "collapsed": len(group),
        "sites": sites,
        "median_pct": median,
        "source_run_id": source_run_id,
    }
    if cause:
        payload["cause"] = cause
    return AlertEvent(
        rule_id=group[0].rule_id,
        rule_type=rule_type,
        dedup_key=f"mass|{rule_type}|{cause or 'price'}|run={source_run_id}|{where}",
        severity="critical" if any(e.severity == "critical" for e in group) else group[0].severity,
        title=title,
        detail=" ".join(lines),
        payload=payload,
        tenant_id=group[0].tenant_id,
        created_at=group[0].created_at,
    )


def collapse_mass_price_moves(
    events: list[AlertEvent],
    *,
    moved_products: int,
    fell_product_ids: set[int] | None = None,
) -> list[AlertEvent]:
    """Свернуть лавину ценовых событий сбора в одно сообщение на тип и причину.

    Группы, не дотянувшие до порога, возвращаются как есть — настоящее
    одиночное падение цены владелец должен видеть товаром, а не сводкой.
    """
    groups: dict[tuple[str, str | None], list[AlertEvent]] = {}
    for event in events:
        groups.setdefault((event.rule_type, _event_cause(event)), []).append(event)
    out: list[AlertEvent] = []
    for (rule_type, cause), group in groups.items():
        downward = rule_type == "price_drop_pct" or cause == "promo"
        if downward and fell_product_ids is not None:
            group_ids = {(e.payload or {}).get("product_id") for e in group} - {None}
            denominator = len(fell_product_ids | group_ids)
        else:
            denominator = moved_products
        if _is_mass_move(group, moved_products=denominator):
            out.append(_mass_move_summary(rule_type, cause, group))
        else:
            out.extend(group)
    return out


def local_price_alerts_for_partial_run(session: Session, run_id: int) -> list[AlertEvent]:
    """Смены цены, которые частичный сбор увидел сам, — БЕЗ записи в журнал.

    Частичный сбор (intraday-тик) событий не публикует: журнал алертов читают
    дашборд, дайджест и письмо о прогоне, то есть клиент. Но цену, которую тик
    записал первым, проверенный сбор потом подтверждает молча, и алерта о таком
    изменении не будет вовсе. Поэтому оно считается здесь и отдаётся вызывающему
    несохранёнными AlertEvent — их шлют только администраторам через
    `notifications.mail_unstored_events_to_admins`. В `dispatch_events_batch`
    их отдавать нельзя: та рассылка идёт всем ролям.

    Правила — как у watchlist-тика: только локальные ценовые
    (`_WATCHLIST_REALTIME_RULE_TYPES`), активные, со своими параметрами; база
    сравнения — последняя доверенная цена товара.

    Что не повторяется: событие с тем же ключом, уже лежащее в журнале в
    пределах cooldown правила, и товар, у которого цена к оплате с прошлого
    наблюдения не изменилась. Второе нужно потому, что snapshot пишется и при
    смене одной лишь метки акции или процента скидки — без этой проверки
    каждый такой тик повторял бы письмо о давнем падении. Сами события не
    хранятся, поэтому cooldown между тиками не действует: цена, которая за это
    время менялась несколько раз и осталась ниже доверенной, даст письмо на
    каждое изменение.
    """
    run = session.get(Run, run_id)
    if not run_is_partial_price_alert_eligible(run):
        log.warning(
            "alerts_partial_run_not_eligible",
            run_id=run_id,
            status=run.status if run else None,
        )
        return []

    from src.product_policy import policy_rollout_eligibility

    rollout = policy_rollout_eligibility(session, tenant_id=run.tenant_id)
    if not rollout.eligible:
        log.warning("alerts_policy_gate_closed", run_id=run_id, reason=rollout.reason)
        return []

    rules = session.scalars(
        select(AlertRule).where(
            AlertRule.is_active.is_(True),
            AlertRule.rule_type.in_(_WATCHLIST_REALTIME_RULE_TYPES),
        )
    ).all()

    from src.storage import curr_and_prev_snapshots_for_run

    def payable(snap: PriceSnapshot) -> float | None:
        return snap.discount_price or snap.price

    # Товары, чью цену к оплате этот прогон действительно застал изменившейся
    # (или увидел впервые) — против предыдущей записи любого прогона.
    curr_snaps, last_seen = curr_and_prev_snapshots_for_run(session, run)
    price_moved = {
        snap.product_id
        for snap in curr_snaps
        if snap.product_id not in last_seen or payable(last_seen[snap.product_id]) != payable(snap)
    }
    price_fell = {
        snap.product_id
        for snap in curr_snaps
        if snap.product_id in last_seen
        and payable(snap) is not None
        and payable(last_seen[snap.product_id]) is not None
        and payable(snap) < payable(last_seen[snap.product_id])
    }

    now = utcnow()
    found: list[AlertEvent] = []
    seen_keys: set[str] = set()
    for rule in rules:
        try:
            candidates = DETECTORS[rule.rule_type](session, run_id, rule.params or {})
        except Exception as e:
            log.exception("alerts_detector_failed", rule_type=rule.rule_type, error=str(e))
            continue
        for cand in candidates:
            if (cand.payload or {}).get("product_id") not in price_moved:
                continue
            if cand.dedup_key in seen_keys:
                continue
            seen_keys.add(cand.dedup_key)
            if _is_duplicate(
                session,
                cand.dedup_key,
                rule.cooldown_hours,
                tenant_id=run.tenant_id,
            ):
                continue
            # В сессию не добавляем: событие существует только на время письма.
            found.append(
                AlertEvent(
                    rule_id=rule.id,
                    rule_type=cand.rule_type,
                    dedup_key=cand.dedup_key,
                    severity=cand.severity,
                    title=cand.title,
                    detail=cand.detail,
                    payload={**(cand.payload or {}), "source_run_id": run_id},
                    tenant_id=run.tenant_id,
                    created_at=now,
                )
            )

    collapsed = collapse_mass_price_moves(
        found, moved_products=len(price_moved), fell_product_ids=price_fell
    )
    log.info(
        "alerts_partial_run_local",
        run_id=run_id,
        found=len(found),
        sent=len(collapsed),
        moved_products=len(price_moved),
        fell_products=len(price_fell),
        rules=len(rules),
    )
    return collapsed


def _is_duplicate(
    session: Session,
    dedup_key: str,
    cooldown_hours: int,
    *,
    tenant_id: int = 1,
) -> bool:
    """Был ли event с таким dedup_key за последние cooldown_hours."""
    cutoff = utcnow() - timedelta(hours=cooldown_hours)
    existing = session.scalar(
        select(AlertEvent.id)
        .where(
            AlertEvent.dedup_key == dedup_key,
            AlertEvent.created_at >= cutoff,
            AlertEvent.tenant_id == tenant_id,
        )
        .limit(1)
    )
    return existing is not None


def _financial_snapshots_for_matches(
    session: Session,
    matches: list[Match],
    *,
    tenant_id: int,
    include_run_id: int | None = None,
) -> dict[int, "PriceSnapshot"]:
    from src.storage import latest_snapshots_per_product

    product_ids = [product.id for match in matches for product in match.products]
    return latest_snapshots_per_product(
        session,
        product_ids,
        financially_eligible_only=True,
        tenant_id=tenant_id,
        include_run_id=include_run_id,
    )


def _prices_for_match(
    session: Session,
    match: Match,
    run_id: int,
    snapshots_cache: dict[int, "PriceSnapshot"] | None = None,
) -> dict[str, float | None]:
    """Цены на сайтах для конкретного match'а — берём latest snapshot per product.

    Diff-only-aware (2026-05-09): после оптимизации persist'а snapshot не
    пишется каждый прогон. `run_id` параметр сохранён для обратной
    совместимости с сигнатурой, но семантика теперь — «текущая (latest)
    цена», что и нужно для realtime undercut alerts.
    """
    out: dict[str, float | None] = {CLIENT_SITE: None, "aptekonline": None, "aloe": None}
    from src.product_policy import policy_identity_eligibility, policy_offer_eligibility

    if not policy_identity_eligibility(list(match.products)).eligible:
        return out
    if snapshots_cache is None:
        snaps = _financial_snapshots_for_matches(
            session,
            [match],
            tenant_id=match.tenant_id,
            include_run_id=run_id,
        )
    else:
        snaps = snapshots_cache
    for p in match.products:
        if not policy_offer_eligibility(p).eligible:
            continue
        snap = snaps.get(p.id)
        if snap is None:
            continue
        eff = snap.discount_price if snap.discount_price else snap.price
        if eff is not None:
            out[p.site] = eff
    return out


# === DELIVERY ===


def dispatch_event(session: Session, event: AlertEvent) -> dict:
    """Отправить event по каналам которые настроены в его правиле.

    Возвращает {channel: status} где status = 'sent' / 'skipped' / 'error: msg'.
    """
    rule = session.get(AlertRule, event.rule_id) if event.rule_id else None
    channels = (rule.channels if rule else None) or ["email"]
    results: dict[str, Any] = {}

    if "email" in channels:
        results["email"] = _send_email_alert(event)

    if "telegram" in channels:
        results["telegram"] = _send_telegram_alert(session, event)

    event.channels_sent = list(results.keys())
    session.commit()
    return results


def _send_email_alert(event: AlertEvent) -> str:
    """Отправить email-алерт. Использует существующий notifier."""
    try:
        from src import notifier

        sev_emoji = {"critical": "🔴", "warning": "⚠️", "info": "ℹ️"}.get(event.severity, "•")
        html = f"""
        <div style="font-family:-apple-system,Segoe UI,sans-serif;max-width:560px;
                    margin:24px auto;padding:18px 24px;background:#fff;
                    border-radius:12px;border:1px solid #e5e5e7;">
          <div style="font-size:11px;text-transform:uppercase;letter-spacing:.05em;
                      color:#86868b;font-weight:500;">
            Pharmacy Monitor — Alert
          </div>
          <div style="font-size:18px;font-weight:600;margin-top:6px;">
            {sev_emoji} {event.title}
          </div>
          <div style="font-size:14px;color:#3a3a3c;margin-top:10px;line-height:1.4;">
            {event.detail or ""}
          </div>
        </div>
        """
        notifier.send_email(
            subject=f"[{event.severity.upper()}] {event.title[:80]}",
            html_body=html,
        )
        return "sent"
    except Exception as e:
        from src.notifier import delivery_error_fields

        log.warning("alert_email_failed", **delivery_error_fields(e))
        return f"error: {e}"


def _send_telegram_alert(session: Session, event: AlertEvent) -> str:
    """Отправить Telegram-алерт всем активным получателям с привязанным chat_id."""
    try:
        from src import notifier, watchlist as wl

        recipients = wl.list_recipients(session, active_only=True)
        chat_ids = [r.telegram_chat_id for r in recipients if r.telegram_chat_id]
        if not chat_ids:
            return "skipped: no telegram chat_ids"
        sev_emoji = {"critical": "🔴", "warning": "⚠️", "info": "ℹ️"}.get(event.severity, "•")
        title = notifier.telegram_escape(event.title, "*")
        text = f"{sev_emoji} {title}\n\n{notifier.telegram_escape(event.detail)}"
        sent = 0
        for chat_id in chat_ids:
            ok = notifier.send_telegram_message(chat_id, text)
            if ok:
                sent += 1
        return f"sent to {sent}/{len(chat_ids)}"
    except Exception as e:
        from src.notifier import delivery_error_fields

        log.warning("alert_telegram_failed", **delivery_error_fields(e))
        return f"error: {e}"
