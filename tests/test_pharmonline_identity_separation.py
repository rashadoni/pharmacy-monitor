"""Separation (v2) of isolation cases retirement v1 cannot take (production shape of 2026-12-15).

Three source pairs stayed isolated every night from 2026-11-03 on:

* a card trusted only by DDP history kept its native ID at a new address, and
  an old slug-keyed row nobody ever observed shares its old address
  (Sintomisin, case 6);
* the replacement created by the reviewed retirement of 2026-10-30 got a new
  native ID at the same address (Kalsimiks, case 7) — a chain;
* an admitted card kept its native ID at a new address (Amoksisillin, case 8),
  which retirement v1 already closes.

The plan is all-or-nothing, so v1 alone closed none of them. These tests pin
that v2 closes the first two by separation, that the third still goes
through v1, that history stays where it was, and that every later scrape
trusts the decisions only while they still hold.
"""

from dataclasses import replace

import pytest
from sqlalchemy import select

from src import main as m
from src import pharmonline_identity_recovery as recovery
from src import pharmonline_identity_resolution as resolution
from src import product_policy, storage
from src.scrapers.pharmonline_public_api import PUBLIC_API_AVAILABILITY_SOURCE as PUBLIC_SOURCE
from tests.test_pharmonline_identity_resolution import (
    FILLER,
    KALSIMIKS,
    _admitted,
    _apply,
    _count,
    _isolate,
    _manifest,
    _plan,
    _rows,
)
from tests.test_pharmonline_scheduled_admission import (
    _api,
    _catalog_result,
    _meteor_id,
    _stored,
)

SINTOMISIN = "Sintomisin 10% 25 qr"
AMOKSISILLIN = "Amoksisillin 250 mq № 100 ( Kapsulalar)"
SLUG_ROW_ID = "sintomisin-10-25-qr-liniment-rusiya"


def _seed(session):
    history = storage.Run(tenant_id=1, status="ok")
    session.add(history)
    session.flush()
    session.add_all([_stored(i, f"item-{i}") for i in FILLER])
    cards = {
        "kalsimiks": _admitted(session, history, 0, "kalsimiks-turkiye", KALSIMIKS),
        "amoksisillin": _admitted(session, history, 6, "amoksisillin-chin", AMOKSISILLIN),
        # Trusted only by DDP history: no admission, no other ledger.
        "sintomisin": _stored(5, SLUG_ROW_ID, name=SINTOMISIN, availability_source=PUBLIC_SOURCE),
        # The June slug-keyed row at the same address: never observed.
        "slug_row": _stored(
            7,
            SLUG_ROW_ID,
            external_id=SLUG_ROW_ID,
            name=SINTOMISIN + " ( Liniment) ( Rusiya)",
            availability_source=None,
        ),
    }
    session.add_all([cards["sintomisin"], cards["slug_row"]])
    session.flush()
    session.add(
        storage.OfferObservation(
            tenant_id=1,
            run_id=history.id,
            product_id=cards["sintomisin"].id,
            availability_source=m._PHARMONLINE_DDP_AVAILABILITY_SOURCE,
        )
    )
    session.add(
        storage.PriceSnapshot(run_id=history.id, product_id=cards["sintomisin"].id, price=3.2)
    )
    session.add(
        storage.PriceSnapshot(run_id=history.id, product_id=cards["slug_row"].id, price=3.1)
    )
    session.commit()
    return cards


def _source(*, kalsimiks=None, sintomisin=None, amoksisillin=None, extra=()):
    products = [_api(i, f"item-{i}") for i in FILLER]
    products.append(kalsimiks or _api(0, "kalsimiks-italiya", name=KALSIMIKS))
    products.append(sintomisin or _api(5, SLUG_ROW_ID, name=SINTOMISIN))
    products.append(amoksisillin or _api(6, "amoksisillin-chin", name=AMOKSISILLIN))
    products.extend(extra)
    return [_catalog_result(*products)]


def _by_product(session):
    return {
        row.product_id: row
        for row in session.scalars(select(storage.PharmonlineIdentityConflictResolution))
    }


def prepare_december(session):
    """Seed, replay 2026-10-30 (Kalsimiks moved, retired by v1), isolate December."""
    cards = _seed(session)
    moved = _source()
    _isolate(session, moved)
    _apply(session, moved)
    retirement = session.scalar(select(storage.PharmonlinePublicAPIIdentityRetirement))
    cards["kalsimiks_replacement"] = session.get(storage.Product, retirement.replacement_product_id)
    assert cards["kalsimiks_replacement"].external_id == _meteor_id(0)
    source = _december()
    _, partition, _, _ = _isolate(session, source)
    assert partition["isolated_count"] == 3
    session.expire_all()
    for key in ("kalsimiks_replacement", "sintomisin", "amoksisillin"):
        assert cards[key].identity_conflicted
    assert not cards["slug_row"].identity_conflicted
    return cards, source


def _december(**overrides):
    """The catalog of 2026-11-07 on: all three moves at once."""
    moves = dict(
        kalsimiks=replace(
            _api(0, "kalsimiks-italiya", name=KALSIMIKS), external_id=_meteor_id(9001)
        ),
        sintomisin=_api(5, "sintomisin-10-25-qr", name=SINTOMISIN),
        amoksisillin=_api(6, "amoksisillin-250-mq-100-kapsulalar", name=AMOKSISILLIN),
    )
    moves.update(overrides)
    return _source(**moves)


@pytest.fixture
def december(db_session):
    return prepare_december(db_session)


def test_v1_alone_leaves_two_production_cases_open(db_session, december, monkeypatch):
    _, source = december
    monkeypatch.setattr(resolution, "separation_action", lambda *a, **k: None)
    metrics = _plan(db_session, source)[-1]
    assert metrics["identity_conflict_cases"] == 3
    assert metrics["identity_conflict_retirements_ready"] == 1
    assert metrics["identity_conflict_unresolved"] == 2
    assert not m._pharmonline_public_api_reconciliation_is_safe(metrics)


def test_plan_names_one_decision_for_each_december_case(db_session, december):
    cards, source = december
    _, _, quarantines, metrics = _plan(db_session, source)
    assert metrics["identity_conflict_cases"] == 3
    assert metrics["identity_conflict_retirements_ready"] == 1
    assert metrics["identity_conflict_separations_ready"] == 2
    assert metrics["identity_retirements_ready"] == 3
    assert metrics["identity_conflict_unresolved"] == metrics["identity_conflict_pending"] == 0
    assert metrics["unclassified_api_identities"] == 0
    assert m._pharmonline_public_api_reconciliation_is_safe(metrics)
    kinds = {action.legacy_product_id: action.retirement_kind for action in quarantines}
    assert kinds == {
        cards["amoksisillin"].id: recovery.URL_CHANGED,
        cards["sintomisin"].id: resolution.SEPARATE_URL_KIND,
        cards["kalsimiks_replacement"].id: resolution.SEPARATE_ID_KIND,
    }
    diagnostics = m._diagnose_pharmonline_public_api_reconciliation(
        db_session, source, tenant_id=1, allow_identity_retirement=True
    )
    assert diagnostics["reconciliation_safe"] == 1


def test_apply_separates_and_keeps_every_historical_row(db_session, december):
    cards, source = december
    before_prices = _rows(db_session, storage.PriceSnapshot)
    before_offers = _rows(db_session, storage.OfferObservation)
    before_admissions = _rows(db_session, storage.PharmonlinePublicAPIIdentityAdmission)
    before_retirements = _rows(db_session, storage.PharmonlinePublicAPIIdentityRetirement)
    slug_row = {c: getattr(cards["slug_row"], c) for c in ("external_id", "url", "name")}

    _apply(db_session, source)

    assert _rows(db_session, storage.PriceSnapshot) == before_prices
    assert _rows(db_session, storage.OfferObservation) == before_offers
    assert _rows(db_session, storage.PharmonlinePublicAPIIdentityAdmission) == before_admissions
    # v1 adds Amoksisillin's retirement; the Kalsimiks one stays verbatim.
    after_retirements = _rows(db_session, storage.PharmonlinePublicAPIIdentityRetirement)
    assert after_retirements[: len(before_retirements)] == before_retirements
    assert len(after_retirements) == len(before_retirements) + 1
    decisions = _by_product(db_session)
    assert decisions[cards["amoksisillin"].id].decision == resolution.RETIRED
    # The prior proof is anchored in the row: NULL = DDP history, else the chain's retirement.
    assert decisions[cards["sintomisin"].id].retirement_id is None
    assert before_retirements and decisions[cards["kalsimiks_replacement"].id].retirement_id == (
        db_session.scalar(
            select(storage.PharmonlinePublicAPIIdentityRetirement.id).where(
                storage.PharmonlinePublicAPIIdentityRetirement.replacement_product_id
                == cards["kalsimiks_replacement"].id
            )
        )
    )
    for key in ("sintomisin", "kalsimiks_replacement"):
        row = decisions[cards[key].id]
        assert row.decision == resolution.SEPARATED
        assert row.proof_version == resolution.SEPARATION_PROOF_VERSION
        product = cards[key]
        assert product.external_id == row.archived_external_id
        assert product.external_id.startswith("pharmonline-retired-")
        assert product_policy.identity_is_retired(product)
        assert not product.identity_conflicted
        current = db_session.get(storage.Product, row.current_product_id)
        assert current.external_id == row.public_api_external_id
        assert current.url == row.public_api_canonical_url
        assert not current.identity_conflicted
    # The old address keeps the archived card and the untouched slug row.
    assert {c: getattr(cards["slug_row"], c) for c in ("external_id", "url", "name")} == slug_row
    assert cards["sintomisin"].url == cards["slug_row"].url

    retired, replacements, conflicts = recovery.valid_state(
        db_session, db_session.scalars(select(storage.Product)).all(), tenant_id=1
    )
    assert conflicts == 0
    assert {
        cards["kalsimiks"].id,
        cards["kalsimiks_replacement"].id,
        cards["sintomisin"].id,
    } <= retired
    assert _meteor_id(0) not in replacements  # the chain link is retired, not current
    assert (
        replacements[_meteor_id(9001)].id
        == decisions[cards["kalsimiks_replacement"].id].current_product_id
    )
    assert replacements[_meteor_id(5)].id == decisions[cards["sintomisin"].id].current_product_id


def test_next_scrape_is_whole_again_and_publishes_to_the_new_cards(db_session, december):
    cards, source = december
    _apply(db_session, source)
    trusted, partition, _, _ = _isolate(db_session, source)
    assert partition is None
    run = storage.Run(
        tenant_id=1, status="running", catalog_scope="full", full_catalog_sites="pharmonline"
    )
    db_session.add(run)
    db_session.commit()
    assert m.persist_results(db_session, run, trusted) == len(source[0].products)
    db_session.expire_all()
    assert not db_session.scalar(
        select(storage.Product.id).where(storage.Product.identity_conflicted.is_(True))
    )
    decisions = _by_product(db_session)
    for key in ("sintomisin", "kalsimiks_replacement"):
        current = decisions[cards[key].id].current_product_id
        assert db_session.scalar(
            select(storage.PriceSnapshot.id).where(
                storage.PriceSnapshot.product_id == current,
                storage.PriceSnapshot.run_id == run.id,
            )
        )
        # Nothing new lands on the archived card.
        assert not db_session.scalar(
            select(storage.PriceSnapshot.id).where(
                storage.PriceSnapshot.product_id == cards[key].id,
                storage.PriceSnapshot.run_id == run.id,
            )
        )
    actions, admissions, quarantines, metrics = _plan(db_session, source)
    assert (actions, admissions, quarantines) == ([], [], [])
    assert metrics["identity_conflict_cases"] == 0
    assert m._pharmonline_public_api_reconciliation_is_safe(metrics)


def test_case_drift_between_plan_and_apply_writes_nothing(db_session, december):
    _, source = december
    approved = _manifest(db_session, source)
    _isolate(db_session, source)  # a nightly run advances every case
    before = _rows(db_session, storage.Product)
    with pytest.raises(m.PharmonlinePublicAPIReconciliationError, match="read-only proof"):
        _apply(db_session, source, expected_plan_manifest_sha256=approved)
    db_session.rollback()
    assert _rows(db_session, storage.Product) == before
    assert _count(db_session, storage.PharmonlineIdentityConflictResolution) == 1  # 2026-10-30


def test_injected_failure_rolls_back_separations(db_session, december, monkeypatch):
    _, source = december
    approved = _manifest(db_session, source)
    before = _rows(db_session, storage.Product)
    real = resolution._apply_separation
    calls = []

    def boom(*args, **kwargs):
        calls.append(real(*args, **kwargs))
        if len(calls) == 2:
            raise RuntimeError("injected failure after one separation")
        return calls[-1]

    monkeypatch.setattr(resolution, "_apply_separation", boom)
    with pytest.raises(RuntimeError, match="injected"):
        _apply(db_session, source, expected_plan_manifest_sha256=approved)
    db_session.rollback()
    assert _rows(db_session, storage.Product) == before
    assert _count(db_session, storage.PharmonlineIdentityConflictResolution) == 1


def _plan_metrics(session, source):
    return _plan(session, source)[-1]


def test_slug_row_with_any_observation_blocks_the_separation(db_session, december):
    cards, source = december
    run = db_session.scalar(select(storage.Run).order_by(storage.Run.id))
    db_session.add(
        storage.OfferObservation(
            tenant_id=1, run_id=run.id, product_id=cards["slug_row"].id, availability_source=None
        )
    )
    db_session.commit()
    metrics = _plan_metrics(db_session, source)
    assert metrics["identity_conflict_separations_ready"] == 1
    assert metrics["identity_conflict_unresolved"] == 1
    assert not m._pharmonline_public_api_reconciliation_is_safe(metrics)


def test_native_looking_second_row_at_the_old_address_blocks_the_separation(db_session, december):
    cards, source = december
    cards["slug_row"].external_id = _meteor_id(7)
    db_session.commit()
    metrics = _plan_metrics(db_session, source)
    assert metrics["identity_conflict_unresolved"] >= 1
    assert not m._pharmonline_public_api_reconciliation_is_safe(metrics)


def test_renamed_card_is_not_separated(db_session, december):
    _, _ = december
    source = _december(sintomisin=_api(5, "sintomisin-10-25-qr", name=SINTOMISIN + " 2"))
    metrics = _plan_metrics(db_session, source)
    assert metrics["identity_conflict_separations_ready"] == 1
    assert metrics["identity_conflict_unresolved"] == 1


def test_card_without_any_prior_proof_is_not_separated(db_session, december):
    """Still trusted (its stored source says DDP), but no DDP observation backs it."""
    cards, source = december
    db_session.query(storage.OfferObservation).filter_by(product_id=cards["sintomisin"].id).delete()
    cards["sintomisin"].availability_source = m._PHARMONLINE_DDP_AVAILABILITY_SOURCE
    db_session.commit()
    metrics = _plan_metrics(db_session, source)
    assert metrics["identity_conflict_separations_ready"] == 1  # Kalsimiks only
    assert metrics["identity_conflict_unresolved"] == 1
    assert not m._pharmonline_public_api_reconciliation_is_safe(metrics)


def test_ddp_card_with_a_new_id_is_left_to_a_human(db_session):
    """DDP history proves a move of the same ID only.

    After an ID change nothing but the archive would still name the old ID,
    and the old ID coming back would be admitted as a brand-new product.
    """
    cards = _seed(db_session)
    cards["slug_row"].url = "https://pharmonline.az/product/unrelated-slug-row"
    db_session.commit()
    moved = _source()
    _isolate(db_session, moved)
    _apply(db_session, moved)
    recoded = _source(
        sintomisin=replace(_api(5, SLUG_ROW_ID, name=SINTOMISIN), external_id=_meteor_id(9005))
    )
    _, partition, _, _ = _isolate(db_session, recoded)
    assert partition["isolated_count"] == 1
    metrics = _plan_metrics(db_session, recoded)
    assert metrics["identity_conflict_separations_ready"] == 0
    assert metrics["identity_conflict_unresolved"] == 1
    assert not m._pharmonline_public_api_reconciliation_is_safe(metrics)


def test_retirement_replacement_with_ddp_history_is_ambiguous(db_session, december):
    cards, source = december
    run = db_session.scalar(select(storage.Run).order_by(storage.Run.id))
    db_session.add(
        storage.OfferObservation(
            tenant_id=1,
            run_id=run.id,
            product_id=cards["kalsimiks_replacement"].id,
            availability_source=m._PHARMONLINE_DDP_AVAILABILITY_SOURCE,
        )
    )
    db_session.commit()
    metrics = _plan_metrics(db_session, source)
    assert metrics["identity_conflict_separations_ready"] == 1
    assert metrics["identity_conflict_unresolved"] == 1


def test_new_id_already_named_by_a_ledger_is_not_separated(db_session, december):
    cards, source = december
    db_session.add(
        storage.PharmonlinePublicAPIIdentityAdmission(
            tenant_id=1,
            product_id=db_session.scalar(
                select(storage.Product.id).where(storage.Product.external_id == _meteor_id(10))
            ),
            admission_kind="existing_native_id",
            public_api_external_id=_meteor_id(9001),
            public_api_canonical_url="https://pharmonline.az/product/elsewhere",
            proof_version=m._PHARMONLINE_PUBLIC_API_ADMISSION_PROOF_VERSION,
            source_manifest_sha256="a" * 64,
            catalog_fingerprint_sha256="b" * 64,
            source_transport="decodo",
            preflight_run_ref="1",
        )
    )
    db_session.commit()
    metrics = _plan_metrics(db_session, source)
    assert metrics["identity_conflict_unresolved"] >= 1
    assert not m._pharmonline_public_api_reconciliation_is_safe(metrics)


@pytest.mark.parametrize("tamper", ["version", "marker", "moved", "deleted", "second_proof"])
def test_tampered_separation_refuses_the_next_catalog(db_session, december, tamper):
    cards, source = december
    _apply(db_session, source)
    row = _by_product(db_session)[cards["sintomisin"].id]
    current = db_session.get(storage.Product, row.current_product_id)
    if tamper == "version":
        row.proof_version = resolution.PROOF_VERSION
    elif tamper == "marker":
        cards["sintomisin"].availability_source = PUBLIC_SOURCE
    elif tamper == "moved":
        current.url = "https://pharmonline.az/product/sintomisin-elsewhere"
    elif tamper == "deleted":
        db_session.delete(row)
    else:
        db_session.add(
            storage.PharmonlinePublicAPIIdentityAdmission(
                tenant_id=1,
                product_id=current.id,
                admission_kind="existing_native_id",
                public_api_external_id=current.external_id,
                public_api_canonical_url=current.url,
                proof_version=m._PHARMONLINE_PUBLIC_API_ADMISSION_PROOF_VERSION,
                source_manifest_sha256="a" * 64,
                catalog_fingerprint_sha256="b" * 64,
                source_transport="decodo",
                preflight_run_ref="1",
            )
        )
    db_session.commit()
    with pytest.raises(m.PharmonlinePublicAPIIdentityError):
        m._verify_pharmonline_public_api_identities(db_session, source, tenant_id=1)


def test_separated_replacement_is_not_separated_again(db_session, december):
    """v2 stops a chain at its own replacements: they have no prior proof."""
    cards, source = december
    _apply(db_session, source)
    again = _december(
        sintomisin=replace(
            _api(5, "sintomisin-10-25-qr", name=SINTOMISIN), external_id=_meteor_id(9005)
        )
    )
    _, partition, _, _ = _isolate(db_session, again)
    assert partition["isolated_count"] == 1
    metrics = _plan_metrics(db_session, again)
    assert metrics["identity_conflict_cases"] == 1
    assert metrics["identity_conflict_unresolved"] == 1
    assert not m._pharmonline_public_api_reconciliation_is_safe(metrics)


def test_separated_replacement_with_ddp_history_is_not_separated_again(db_session, december):
    """DDP observations on a replacement (a DDP scrape from the dashboard) prove nothing:
    the decision made it, and the plan must not promise what apply cannot keep."""
    cards, source = december
    _apply(db_session, source)
    row = _by_product(db_session)[cards["sintomisin"].id]
    run = db_session.scalar(select(storage.Run).order_by(storage.Run.id))
    db_session.add(
        storage.OfferObservation(
            tenant_id=1,
            run_id=run.id,
            product_id=row.current_product_id,
            availability_source=m._PHARMONLINE_DDP_AVAILABILITY_SOURCE,
        )
    )
    db_session.commit()
    m._verify_pharmonline_public_api_identities(db_session, source, tenant_id=1)
    again = _december(sintomisin=_api(5, "sintomisin-10-25-qr-v3", name=SINTOMISIN))
    _, partition, _, _ = _isolate(db_session, again)
    assert partition["isolated_count"] == 1
    metrics = _plan_metrics(db_session, again)
    assert metrics["identity_conflict_separations_ready"] == 0
    assert metrics["identity_conflict_unresolved"] == 1
    assert not m._pharmonline_public_api_reconciliation_is_safe(metrics)


def test_superseded_separation_authenticates_nothing(db_session, december):
    cards, source = december
    _apply(db_session, source)
    row = _by_product(db_session)[cards["sintomisin"].id]
    row.case_last_run_id = row.case_last_run_id + 999
    db_session.commit()
    products = db_session.scalars(select(storage.Product)).all()
    retired, replacements, _links = resolution.valid_separations(
        db_session, {p.id: p for p in products}, tenant_id=1
    )
    assert cards["sintomisin"].id not in retired
    assert _meteor_id(5) not in replacements
    assert cards["kalsimiks_replacement"].id in retired  # the other row is untouched


@pytest.mark.parametrize("tamper", ["row_deleted", "anchor_cleared", "anchor_moved", "unarchived"])
def test_tampered_chain_refuses_the_next_catalog(db_session, december, tamper):
    cards, source = december
    _apply(db_session, source)
    chained = cards["kalsimiks_replacement"]
    row = _by_product(db_session)[chained.id]
    model = storage.PharmonlinePublicAPIIdentityRetirement
    prior = db_session.scalar(select(model).where(model.replacement_product_id == chained.id))
    if tamper == "row_deleted":
        db_session.delete(row)
    elif tamper == "anchor_cleared":
        row.retirement_id = None  # would read as a DDP prior, which an ID change cannot have
    elif tamper == "anchor_moved":
        other = db_session.scalar(
            select(model).where(model.id != prior.id).order_by(model.id.desc())
        )
        row.retirement_id = other.id
    else:
        chained.external_id = prior.public_api_external_id
    db_session.commit()
    with pytest.raises(m.PharmonlinePublicAPIIdentityError):
        m._verify_pharmonline_public_api_identities(db_session, source, tenant_id=1)


def test_later_ddp_rows_do_not_reopen_a_closed_chain(db_session, december):
    """Verification checks the anchored prior only: an unrelated later write
    (a DDP scrape from the dashboard) must not refuse the whole catalog."""
    cards, source = december
    _apply(db_session, source)
    run = db_session.scalar(select(storage.Run).order_by(storage.Run.id))
    db_session.add(
        storage.OfferObservation(
            tenant_id=1,
            run_id=run.id,
            product_id=cards["kalsimiks_replacement"].id,
            availability_source=m._PHARMONLINE_DDP_AVAILABILITY_SOURCE,
        )
    )
    db_session.commit()
    m._verify_pharmonline_public_api_identities(db_session, source, tenant_id=1)
