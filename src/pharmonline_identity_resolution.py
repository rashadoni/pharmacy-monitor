"""Reviewed closure of pending Pharmonline identity isolation cases.

Isolation (``pharmonline_identity_isolation``) keeps a disputed card out of
prices and pairs, and by design no scheduled scrape ever closes a case. This
module is the only way to close one, and only inside the manual Decodo
reconciliation: two identical complete catalogs, a read-only plan the owner
approves by its manifest hash, a backup, then one SERIALIZABLE apply.

Every decision is separation, never continuity: history stays on the Product
it was recorded for. Three decisions, each bound to the exact case state:

* ``retired`` — the case Product is separated by the existing retirement v1
  ledger (same native ID at a new address whose old address left the catalog,
  or a new native ID at the same address). A new Product starts empty.
* ``shadow_archived`` — a historic row with a native-looking ID that no run
  ever observed, with no audit lineage, which only shares the address of the
  trusted Product the source still names exactly. It is archived like a
  retired row and keeps its history.
* ``current_confirmed`` — the case of a trusted Product whose stored pair is
  exactly the current pair and that nothing competes with any more: together
  with its shadow, or alone when the case only stays open because of pairs
  from an earlier episode (an address that changed and came back).
* ``separated`` (v2) — the same move as ``retired`` (same native ID at a new
  address, or a new native ID at the same address) for a Product that
  retirement v1 cannot take because it has no admission of its own: it is
  trusted by DDP history, or it is itself the replacement of an earlier
  retirement (a chain). The case Product is archived with its history and a
  new empty Product is created for the current pair; the decision row is the
  only proof of that new Product. Retirement ledgers are not written, so an
  earlier retirement that made the case Product stays exactly as it was.

A decision holds only while the case's ``last_run_id`` and variant digest are
the ones it names. A later isolation of the same Product advances the case and
reopens it; the old decision stays as history. Variants are append-only, so a
decision looks at the pairs of the case's latest episode only (those the run
that last isolated it saw) and requires exactly one.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

from sqlalchemy import inspect, or_, select

from src import storage
from src._time import utcnow

PROOF_VERSION = "identity_conflict_resolution_v1"
# ``separated`` decisions carry their own version: code that predates them must
# refuse such a row instead of reading it as a v1 decision.
SEPARATION_PROOF_VERSION = "identity_conflict_resolution_v2"
RETIRED = "retired"
SHADOW = "shadow_archived"
CONFIRMED = "current_confirmed"
SEPARATED = "separated"
DECISIONS = frozenset({RETIRED, SHADOW, CONFIRMED, SEPARATED})
# ``retirement_kind`` of plan actions that only record a decision: archive a
# shadow (and confirm its current card), or confirm a current card alone.
SHADOW_KIND = "isolated_url_shadow"
CONFIRM_KIND = "isolated_current_confirmed"
DECISION_ONLY_KINDS = frozenset({SHADOW_KIND, CONFIRM_KIND})
# ``retirement_kind`` of a separation: the same two moves as retirement v1.
SEPARATE_URL_KIND = "isolated_separation_url_changed"
SEPARATE_ID_KIND = "isolated_separation_id_replaced"
SEPARATION_KINDS = frozenset({SEPARATE_URL_KIND, SEPARATE_ID_KIND})
# Every kind written by ``apply_resolutions`` alone; retirement v1 skips them.
RESOLUTION_ONLY_KINDS = DECISION_ONLY_KINDS | SEPARATION_KINDS
_PRIOR_DDP = "ddp_history"
_PRIOR_RETIREMENT = "retirement_replacement"
TABLE = storage.PharmonlineIdentityConflictResolution.__table__.name

_SHA_RE = re.compile(r"[0-9a-f]{64}")
_Resolution = storage.PharmonlineIdentityConflictResolution
_Case = storage.PharmonlineIdentityConflict
_Variant = storage.PharmonlineIdentityConflictVariant


def available(session) -> bool:
    tables = set(inspect(session.connection()).get_table_names())
    return {TABLE, _Case.__table__.name, _Variant.__table__.name}.issubset(tables)


def variant_digest(pairs) -> str:
    payload = "\n".join(f"{external_id}\t{url}" for external_id, url in sorted(pairs))
    return hashlib.sha256(f"identity_conflict_variants_v1\n{payload}".encode()).hexdigest()


def shadow_archived_id(product_id: int, external_id: str) -> str:
    payload = f"{PROOF_VERSION}:shadow:{product_id}:{external_id}"
    return f"pharmonline-retired-{product_id}-{hashlib.sha256(payload.encode()).hexdigest()[:20]}"


def separation_archived_id(product_id: int, external_id: str) -> str:
    payload = f"{SEPARATION_PROOF_VERSION}:separated:{product_id}:{external_id}"
    return f"pharmonline-retired-{product_id}-{hashlib.sha256(payload.encode()).hexdigest()[:20]}"


@dataclass
class CaseState:
    """Every isolation case, its source pairs and the decisions still in force."""

    cases: dict[int, _Case]
    variants: dict[int, frozenset[tuple[str, str]]]
    # Pairs seen by the run that last isolated the case (its latest episode).
    episode: dict[int, frozenset[tuple[str, str]]] = field(default_factory=dict)
    current: dict[int, _Resolution] = field(default_factory=dict)

    @property
    def pending(self) -> list[_Case]:
        return [case for case_id, case in sorted(self.cases.items()) if case_id not in self.current]

    @property
    def pending_by_product(self) -> dict[int, _Case]:
        return {case.product_id: case for case in self.pending}

    @property
    def cases_by_product(self) -> dict[int, _Case]:
        return {case.product_id: case for case in self.cases.values()}


def _canonical(url):
    from src.main import _canonical_pharmonline_product_url

    return _canonical_pharmonline_product_url(url)


def _retired_product_ids(session, products_by_id, tenants) -> set[int]:
    from src import pharmonline_identity_recovery as recovery

    retired: set[int] = set()
    for tenant in sorted(tenants):
        tenant_products = [p for p in products_by_id.values() if p.tenant_id == tenant]
        ids, _, _ = recovery.valid_state(session, tenant_products, tenant_id=tenant)
        retired |= ids
    return retired


def load_case_state(session, products_by_id) -> CaseState:
    """Read and validate the whole ledger; any contradiction fails closed.

    ``products_by_id`` must hold every Pharmonline Product. A Product is
    marked ``identity_conflicted`` exactly while one of its cases is pending.
    """
    from src.main import PharmonlinePublicAPIIdentityError

    cases = {
        case.id: case
        for case in session.scalars(select(_Case).execution_options(populate_existing=True))
    }
    grouped: dict[int, set[tuple[str, str]]] = {case_id: set() for case_id in cases}
    latest: dict[int, set[tuple[str, str]]] = {case_id: set() for case_id in cases}
    for variant in session.scalars(select(_Variant).execution_options(populate_existing=True)):
        case = cases.get(variant.conflict_id)
        if case is None:
            raise PharmonlinePublicAPIIdentityError("identity variant has no conflict case")
        pair = (str(variant.external_id), variant.canonical_url)
        grouped[case.id].add(pair)
        if variant.last_run_id == case.last_run_id:
            latest[case.id].add(pair)
    state = CaseState(
        cases,
        {case_id: frozenset(pairs) for case_id, pairs in grouped.items()},
        {case_id: frozenset(pairs) for case_id, pairs in latest.items()},
    )
    rows = (
        session.scalars(
            select(_Resolution).order_by(_Resolution.id).execution_options(populate_existing=True)
        ).all()
        if available(session)
        else []
    )
    for row in rows:
        case = cases.get(row.conflict_id)
        if case is None or case.product_id != row.product_id or case.tenant_id != row.tenant_id:
            raise PharmonlinePublicAPIIdentityError(
                "identity conflict resolution has no matching case"
            )
        if row.case_last_run_id != case.last_run_id or row.variant_set_sha256 != variant_digest(
            state.variants[case.id]
        ):
            continue  # superseded: the Product was isolated again after this decision
        if case.id in state.current:
            raise PharmonlinePublicAPIIdentityError("identity conflict case has two decisions")
        state.current[case.id] = row
    if state.current:
        retired = _retired_product_ids(
            session, products_by_id, {row.tenant_id for row in state.current.values()}
        )
        for row in state.current.values():
            reason = _decision_invalid_reason(session, row, state, products_by_id, retired)
            if reason is not None:
                raise PharmonlinePublicAPIIdentityError(
                    f"identity conflict resolution is invalid: {reason}"
                )
    for case in cases.values():
        product = products_by_id.get(case.product_id)
        if (
            product is None
            or product.tenant_id != case.tenant_id
            or bool(product.identity_conflicted) != (case.id not in state.current)
        ):
            raise PharmonlinePublicAPIIdentityError("identity conflict ledger is inconsistent")
    pending_products = set(state.pending_by_product)
    if any(p.identity_conflicted and p.id not in pending_products for p in products_by_id.values()):
        raise PharmonlinePublicAPIIdentityError("identity conflict evidence is missing")
    return state


def _decision_invalid_reason(session, row, state, products_by_id, retired) -> str | None:
    from src.main import _PHARMONLINE_METEOR_ID_RE

    expected_version = SEPARATION_PROOF_VERSION if row.decision == SEPARATED else PROOF_VERSION
    if row.proof_version != expected_version or row.decision not in DECISIONS:
        return "proof_shape"
    if not all(
        _SHA_RE.fullmatch(value or "")
        for value in (
            row.variant_set_sha256,
            row.evidence_sha256,
            row.source_manifest_sha256,
            row.catalog_fingerprint_sha256,
        )
    ):
        return "proof_hash"
    if row.source_transport != "decodo":
        return "transport"
    if re.fullmatch(r"[0-9]{1,20}", str(row.preflight_run_ref)) is None:
        return "preflight_run"
    public_id, stored_url = str(row.public_api_external_id), row.public_api_canonical_url
    # Re-canonicalize like the other ledgers: a later canonicalizer change must
    # not turn every stored decision into a refusal.
    public_url = _canonical(stored_url)
    if _PHARMONLINE_METEOR_ID_RE.fullmatch(public_id) is None or public_url is None:
        return "public_pair"
    if _PHARMONLINE_METEOR_ID_RE.fullmatch(str(row.legacy_external_id)) is None:
        return "legacy_id"
    if state.episode.get(row.conflict_id) != frozenset({(public_id, stored_url)}):
        return "variants"
    product = products_by_id.get(row.product_id)
    current = products_by_id.get(row.current_product_id)
    if product is None or current is None:
        return "product_missing"
    if (
        product.tenant_id != row.tenant_id
        or current.tenant_id != row.tenant_id
        or product.site != "pharmonline"
        or current.site != "pharmonline"
    ):
        return "product_tenant"
    # The decision does not re-check the current Product's later life: a case
    # stays closed until isolation reopens it. (``retired`` still depends on
    # its retirement record staying valid, which retirement v1 enforces anyway.)
    if row.decision == RETIRED:
        retirement = (
            session.get(storage.PharmonlinePublicAPIIdentityRetirement, row.retirement_id)
            if row.retirement_id is not None
            else None
        )
        if (
            retirement is None
            or row.archived_external_id is not None
            or product.id == current.id
            or product.id not in retired
            or retirement.legacy_product_id != product.id
            or retirement.replacement_product_id != current.id
            or str(retirement.legacy_external_id) != str(row.legacy_external_id)
            or str(retirement.public_api_external_id) != public_id
            or _canonical(retirement.public_api_canonical_url) != public_url
        ):
            return "retirement"
    elif row.decision == SHADOW:
        if (
            row.retirement_id is not None
            or product.id not in retired
            or str(row.legacy_external_id) == public_id
            or not _shadow_archive_ok(row, product, current)
        ):
            return "shadow"
    elif row.decision == SEPARATED:
        # ``valid_separations`` (through ``retired``) checks the archive, the
        # move, the anchored prior proof and both Products; a row it rejects
        # leaves its Product out.
        if (
            row.archived_external_id
            != separation_archived_id(product.id, str(row.legacy_external_id))
            or product.id == current.id
            or product.id not in retired
        ):
            return "separation"
    elif (
        row.retirement_id is not None
        or row.archived_external_id is not None
        or product.id != current.id
        or str(row.legacy_external_id) != public_id
    ):
        return "confirmation"
    return None


def _shadow_archive_ok(row, product, current) -> bool:
    """One predicate for an archived shadow, shared by both validators."""
    from src import pharmonline_identity_recovery as recovery

    return bool(
        product.id != current.id
        and row.archived_external_id == shadow_archived_id(product.id, str(row.legacy_external_id))
        and str(product.external_id) == row.archived_external_id
        and _canonical(product.url) is not None
        and _canonical(product.url) == _canonical(row.public_api_canonical_url)
        and product.availability_source == recovery.AVAILABILITY_SOURCE
        and product.offer_availability_status == "unknown"
        and product.offer_quantity is None
        and product.availability_run_id is None
        and product.availability_observed_at is not None
    )


def valid_shadow_product_ids(session, products_by_id, *, tenant_id) -> set[int]:
    """Archived shadows that a single intact decision authenticates.

    Called by ``pharmonline_identity_recovery.valid_state``: an archive marker
    without such a decision stays a hard verification failure there.
    """
    if not available(session):
        return set()
    rows = session.scalars(
        select(_Resolution)
        .where(_Resolution.decision == SHADOW)
        .execution_options(populate_existing=True)
    ).all()
    counts: dict[int, int] = {}
    for row in rows:
        counts[row.product_id] = counts.get(row.product_id, 0) + 1
    valid: set[int] = set()
    for row in rows:
        product = products_by_id.get(row.product_id)
        current = products_by_id.get(row.current_product_id)
        case = session.get(_Case, row.conflict_id)
        if (
            counts[row.product_id] != 1
            or row.proof_version != PROOF_VERSION
            or row.source_transport != "decodo"
            or not all(
                _SHA_RE.fullmatch(value or "")
                for value in (
                    row.variant_set_sha256,
                    row.evidence_sha256,
                    row.source_manifest_sha256,
                    row.catalog_fingerprint_sha256,
                )
            )
            or re.fullmatch(r"[0-9]{1,20}", str(row.preflight_run_ref)) is None
            or product is None
            or current is None
            or case is None
            or case.product_id != product.id
            or row.tenant_id != tenant_id
            or product.tenant_id != tenant_id
            or current.tenant_id != tenant_id
            or product.site != "pharmonline"
            or not _shadow_archive_ok(row, product, current)
        ):
            continue
        valid.add(product.id)
    return valid


def _archive_marker_ok(product) -> bool:
    """The fields every archive (retirement, shadow, separation) leaves behind."""
    from src import pharmonline_identity_recovery as recovery

    return bool(
        product.availability_source == recovery.AVAILABILITY_SOURCE
        and product.offer_availability_status == "unknown"
        and product.offer_quantity is None
        and product.availability_run_id is None
        and product.availability_observed_at is not None
    )


def _separation_prior(session, product, *, external_id: str, kind: str):
    """What made ``product`` trusted before its case, when that is not an admission.

    Exactly one of: DDP history (observations from the historic DDP scrape)
    or being the replacement of one retirement that introduced ``external_id``.
    Any other audit edge leaves the case to v1 or to a human.

    DDP history proves only a move of the same native ID
    (``SEPARATE_URL_KIND``): after an ID change nothing but the archived row
    would still name the old ID, and a returning old ID would be admitted as
    a brand-new product. A Product that a decision made current is the
    product of that decision, not of DDP history: only the chain's own v1
    retirement decision may name it.
    """
    from src import main as core
    from src import pharmonline_identity_recovery as recovery

    for model in (
        storage.PharmonlinePublicAPIIdentityAdmission,
        storage.PharmonlinePublicAPIIdentityReconciliation,
    ):
        if session.scalar(select(model.id).where(model.product_id == product.id).limit(1)):
            return None
    quarantine = storage.PharmonlinePublicAPIIdentityQuarantine
    if session.scalar(
        select(quarantine.id)
        .where(
            or_(
                quarantine.legacy_product_id == product.id,
                quarantine.replacement_product_id == product.id,
            )
        )
        .limit(1)
    ):
        return None
    retirements = []
    if recovery.available(session):
        model = storage.PharmonlinePublicAPIIdentityRetirement
        retirements = session.scalars(
            select(model)
            .where(
                or_(
                    model.legacy_product_id == product.id,
                    model.replacement_product_id == product.id,
                )
            )
            .execution_options(populate_existing=True)
        ).all()
    ddp = (
        session.scalar(
            select(storage.OfferObservation.id)
            .where(
                storage.OfferObservation.product_id == product.id,
                storage.OfferObservation.availability_source
                == core._PHARMONLINE_DDP_AVAILABILITY_SOURCE,
            )
            .limit(1)
        )
        is not None
    )
    made_current = (
        session.scalars(
            select(_Resolution)
            .where(_Resolution.current_product_id == product.id)
            .where(_Resolution.product_id != product.id)
            .execution_options(populate_existing=True)
        ).all()
        if available(session)
        else []
    )
    if not retirements:
        if not ddp or made_current or kind != SEPARATE_URL_KIND:
            return None
        return (_PRIOR_DDP, 0)
    if (
        ddp
        or len(retirements) != 1
        or retirements[0].replacement_product_id != product.id
        or str(retirements[0].public_api_external_id) != external_id
        or any(
            row.decision != RETIRED or row.product_id != retirements[0].legacy_product_id
            for row in made_current
        )
    ):
        return None
    return (_PRIOR_RETIREMENT, retirements[0].id)


def _separation_move_ok(product, *, legacy_external_id, public_id, public_url) -> bool:
    url = _canonical(product.url)
    if url is None:
        return False
    if legacy_external_id == public_id:
        return url != public_url
    return url == public_url


def _only_proof_is_the_decision(session, product) -> bool:
    """A separated replacement is authenticated by its decision row alone."""
    for model in (
        storage.PharmonlinePublicAPIIdentityAdmission,
        storage.PharmonlinePublicAPIIdentityReconciliation,
    ):
        if session.scalar(select(model.id).where(model.product_id == product.id).limit(1)):
            return False
    for model in (
        storage.PharmonlinePublicAPIIdentityQuarantine,
        storage.PharmonlinePublicAPIIdentityRetirement,
    ):
        if session.scalar(
            select(model.id)
            .where(
                or_(
                    model.legacy_product_id == product.id,
                    model.replacement_product_id == product.id,
                )
            )
            .limit(1)
        ):
            return False
    return True


def _anchored_prior(session, row, product, *, legacy_external_id: str, kind: str):
    """The prior proof a separation recorded, re-checked as an anchor only.

    The plan refuses ambiguity (``_separation_prior``); at verify time only the
    recorded anchor must still hold, so an unrelated later write (a DDP
    observation, a new decision) cannot turn a closed case into a refusal of
    the whole catalog. ``retirement_id`` names the chain's retirement; NULL
    means DDP history, which proves a same-ID address move only.
    """
    from src import main as core

    if row.retirement_id is not None:
        retirement = session.get(storage.PharmonlinePublicAPIIdentityRetirement, row.retirement_id)
        if (
            retirement is None
            or retirement.tenant_id != row.tenant_id
            or retirement.replacement_product_id != product.id
            or str(retirement.public_api_external_id) != legacy_external_id
        ):
            return None
        return (_PRIOR_RETIREMENT, retirement.id)
    if kind != SEPARATE_URL_KIND:
        return None
    ddp = session.scalar(
        select(storage.OfferObservation.id)
        .where(
            storage.OfferObservation.product_id == product.id,
            storage.OfferObservation.availability_source
            == core._PHARMONLINE_DDP_AVAILABILITY_SOURCE,
        )
        .limit(1)
    )
    return (_PRIOR_DDP, 0) if ddp is not None else None


def _case_pairs(session, case_id):
    # A copy of ``load_case_state``'s "still the current decision" rule:
    # ``valid_separations`` must not call ``load_case_state`` (it would recurse
    # through ``_retired_product_ids`` -> ``recovery.valid_state``).
    return {
        (str(variant.external_id), variant.canonical_url)
        for variant in session.scalars(
            select(_Variant)
            .where(_Variant.conflict_id == case_id)
            .execution_options(populate_existing=True)
        )
    }


def valid_separations(session, products_by_id, *, tenant_id):
    """Separated Products, their current replacements, and retirement links.

    Called by ``pharmonline_identity_recovery.valid_state``. Returns the IDs
    of archived case Products, ``{public_id: replacement}`` for their
    replacements, and the IDs of retirement replacements a separation archived
    (their retirement stays valid with the archived ID).
    A row failing any check authenticates nothing, so its archive marker stays
    a hard verification failure there.
    """
    from src.main import _PHARMONLINE_METEOR_ID_RE

    if not available(session):
        return set(), {}, set()
    rows = session.scalars(
        select(_Resolution)
        .where(_Resolution.decision == SEPARATED)
        .order_by(_Resolution.id)
        .execution_options(populate_existing=True)
    ).all()
    by_product: dict[int, int] = {}
    by_current: dict[int, int] = {}
    for row in rows:
        by_product[row.product_id] = by_product.get(row.product_id, 0) + 1
        by_current[row.current_product_id] = by_current.get(row.current_product_id, 0) + 1
    structural = []
    for row in rows:
        product = products_by_id.get(row.product_id)
        current = products_by_id.get(row.current_product_id)
        case = session.get(_Case, row.conflict_id)
        legacy_id, public_id = str(row.legacy_external_id), str(row.public_api_external_id)
        public_url = _canonical(row.public_api_canonical_url)
        if (
            by_product[row.product_id] != 1
            or by_current[row.current_product_id] != 1
            or row.proof_version != SEPARATION_PROOF_VERSION
            or row.source_transport != "decodo"
            or not all(
                _SHA_RE.fullmatch(value or "")
                for value in (
                    row.variant_set_sha256,
                    row.evidence_sha256,
                    row.source_manifest_sha256,
                    row.catalog_fingerprint_sha256,
                )
            )
            or re.fullmatch(r"[0-9]{1,20}", str(row.preflight_run_ref)) is None
            or _PHARMONLINE_METEOR_ID_RE.fullmatch(legacy_id) is None
            or _PHARMONLINE_METEOR_ID_RE.fullmatch(public_id) is None
            or public_url is None
            or product is None
            or current is None
            or case is None
            or product.id == current.id
            or case.product_id != product.id
            or row.case_last_run_id != case.last_run_id
            or row.variant_set_sha256 != variant_digest(_case_pairs(session, case.id))
            or product.identity_conflicted
            or case.tenant_id != tenant_id
            or row.tenant_id != tenant_id
            or product.tenant_id != tenant_id
            or current.tenant_id != tenant_id
            or product.site != "pharmonline"
            or current.site != "pharmonline"
            or row.archived_external_id != separation_archived_id(product.id, legacy_id)
            or str(product.external_id) != row.archived_external_id
            or not _archive_marker_ok(product)
            or not _separation_move_ok(
                product, legacy_external_id=legacy_id, public_id=public_id, public_url=public_url
            )
            or not _only_proof_is_the_decision(session, current)
        ):
            continue
        kind = SEPARATE_URL_KIND if legacy_id == public_id else SEPARATE_ID_KIND
        prior = _anchored_prior(session, row, product, legacy_external_id=legacy_id, kind=kind)
        if prior is None:
            continue
        structural.append((row, product, current, public_id, public_url, prior))
    retired: set[int] = set()
    replacements: dict = {}
    retirement_links: set[int] = set()
    for _row, product, current, public_id, public_url, prior in structural:
        # The replacement's only proof is this row, so it must still hold the
        # pair. (A separated replacement has no prior proof a later separation
        # could name: v2 deliberately stops a chain there.)
        if (
            str(current.external_id) != public_id
            or _canonical(current.url) != public_url
            or public_id in replacements
        ):
            continue
        replacements[public_id] = current
        retired.add(product.id)
        if prior[0] == _PRIOR_RETIREMENT:
            retirement_links.add(product.id)
    return retired, replacements, retirement_links


def _dead_legacy_row(
    session, row, *, tenant_id, trusted_history_product_ids, retired_ids, trusted_ids
):
    """A pre-native slug row nobody ever observed: it claims no identity.

    Such rows survive from the June 2026 slug-keyed scrape and may share the
    old address of a card that moved. The nightly verifier already treats
    non-native URL shadows as history; a separation leaves them untouched.
    """
    from src import main as core
    from src import pharmonline_identity_recovery as recovery

    external_id = str(row.external_id)
    return bool(
        row.tenant_id == tenant_id
        and core._PHARMONLINE_METEOR_ID_RE.fullmatch(external_id) is None
        and not external_id.startswith("pharmonline-retired-")
        and row.availability_source
        not in {core._PHARMONLINE_DDP_AVAILABILITY_SOURCE, recovery.AVAILABILITY_SOURCE}
        and not row.identity_conflicted
        and row.id not in trusted_history_product_ids
        and row.id not in retired_ids
        and row.id not in trusted_ids
        and not _has_lineage(session, row.id)
    )


def separation_evidence_sha256(state, legacy, *, legacy_external_id, prior, tolerated) -> str:
    """Bind a separation to the case state, its prior proof and the rows it tolerates."""
    base = evidence_sha256(
        state, [(legacy, legacy_external_id)] + [(row, None) for row in tolerated]
    )
    payload = f"identity_conflict_separation_evidence_v2\n{base}\nprior\t{prior[0]}\t{prior[1]}"
    return hashlib.sha256(payload.encode()).hexdigest()


def _tolerated_rows(all_products, legacy, old_url):
    return sorted(
        (row for row in all_products if row.id != legacy.id and _canonical(row.url) == old_url),
        key=lambda row: row.id,
    )


def separation_action(
    session,
    index,
    *,
    legacy,
    public_product,
    api_records,
    all_site_products,
    retired_ids,
    trusted_by_id,
    trusted_history_product_ids,
    tenant_id,
    kind,
):
    """Close a case retirement v1 cannot take: no admission, DDP or chain proof."""
    from src import main as core
    from src import pharmonline_identity_recovery as recovery

    if (
        index.broken
        or not available(session)
        or legacy.tenant_id != tenant_id
        or legacy.site != "pharmonline"
        or not legacy.identity_conflicted
    ):
        return None
    old_id, new_id = str(legacy.external_id), str(public_product.external_id)
    old_url, new_url = _canonical(legacy.url), _canonical(public_product.url)
    if (
        not old_url
        or not new_url
        or core._PHARMONLINE_METEOR_ID_RE.fullmatch(old_id) is None
        or core._PHARMONLINE_METEOR_ID_RE.fullmatch(new_id) is None
    ):
        return None
    if kind == recovery.URL_CHANGED:
        # Same native ID at a new address: the old address must have left the
        # complete catalog, otherwise two live cards claim one lineage.
        if old_id != new_id or old_url == new_url:
            return None
        if any(url == old_url for url, _ in api_records.values()):
            return None
        action_kind = SEPARATE_URL_KIND
    elif kind == recovery.ID_REPLACED:
        if old_id == new_id or old_url != new_url or old_id in api_records:
            return None
        action_kind = SEPARATE_ID_KIND
    else:
        return None
    state = index.state
    case = state.pending_by_product.get(legacy.id)
    if case is None or state.episode[case.id] != frozenset({(new_id, new_url)}):
        return None
    for other in state.pending:
        if other.id != case.id and any(
            external_id in {old_id, new_id} or url in {old_url, new_url}
            for external_id, url in state.variants[other.id]
        ):
            return None
    name = core._pharmonline_product_name_signature(legacy.name)
    if not name or name != core._pharmonline_product_name_signature(public_product.name):
        return None
    trusted = trusted_by_id.get(old_id)
    if trusted is None or trusted.id != legacy.id:
        return None
    prior = _separation_prior(session, legacy, external_id=old_id, kind=action_kind)
    if prior is None:
        return None
    archived = separation_archived_id(legacy.id, old_id)
    trusted_ids = {product.id for product in trusted_by_id.values()}
    tolerated = []
    for row in all_site_products:
        if row.id == legacy.id:
            continue
        if str(row.external_id) in {old_id, new_id, archived}:
            return None
        url = _canonical(row.url)
        if url == new_url:
            return None
        if url == old_url:
            if kind != recovery.URL_CHANGED or not _dead_legacy_row(
                session,
                row,
                tenant_id=tenant_id,
                trusted_history_product_ids=trusted_history_product_ids,
                retired_ids=retired_ids,
                trusted_ids=trusted_ids,
            ):
                return None
            tolerated.append(row)
    # The new Product must start with no ledger anywhere claiming its ID. The
    # only exception is the case Product's own lineage when the ID does not
    # change: the retirement that made it, and decisions that closed its
    # earlier cases.
    ledgers = [
        storage.PharmonlinePublicAPIIdentityAdmission,
        storage.PharmonlinePublicAPIIdentityReconciliation,
        storage.PharmonlinePublicAPIIdentityQuarantine,
    ]
    if recovery.available(session):
        ledgers.append(storage.PharmonlinePublicAPIIdentityRetirement)
    for model in ledgers:
        found = set(session.scalars(select(model.id).where(model.public_api_external_id == new_id)))
        if (
            model is storage.PharmonlinePublicAPIIdentityRetirement
            and prior[0] == _PRIOR_RETIREMENT
        ):
            found.discard(prior[1])
        if found:
            return None
    if session.scalar(
        select(_Resolution.id)
        .where(
            _Resolution.public_api_external_id == new_id,
            _Resolution.current_product_id != legacy.id,
        )
        .limit(1)
    ):
        return None
    return core._PharmonlinePublicAPIIdentityQuarantineAction(
        legacy_product_id=legacy.id,
        legacy_external_id=old_id,
        legacy_canonical_url=old_url,
        public_api_external_id=new_id,
        public_api_canonical_url=new_url,
        public_product=public_product,
        retirement_kind=action_kind,
        conflict_evidence_sha256=separation_evidence_sha256(
            state, legacy, legacy_external_id=old_id, prior=prior, tolerated=tolerated
        ),
    )


def _fact(product, *, external_id=None) -> str:
    return "\t".join(
        (
            "product",
            str(product.id),
            str(product.tenant_id),
            str(external_id if external_id is not None else product.external_id),
            str(_canonical(product.url)),
        )
    )


def evidence_sha256(state: CaseState, facts) -> str:
    """Bind a decision to the exact Products and pending case state it closes.

    ``facts`` is ``[(product, external_id_or_None)]``; an explicit ID lets the
    apply step re-derive the digest after retirement archived the row.
    """
    pending = state.pending_by_product
    lines = ["identity_conflict_resolution_evidence_v1"]
    for product, external_id in sorted(facts, key=lambda item: item[0].id):
        lines.append(_fact(product, external_id=external_id))
        case = pending.get(product.id)
        if case is not None:
            lines.append(
                f"case\t{case.id}\t{case.tenant_id}\t{case.first_run_id}\t{case.last_run_id}\t"
                f"{variant_digest(state.variants[case.id])}"
            )
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def retirement_evidence(
    session, legacy, *, new_id, new_url, all_products, api_records, kind
) -> str | None:
    """Allow retirement v1 of a pending Product only when its case is exactly this move."""
    from src import pharmonline_identity_recovery as recovery
    from src.main import PharmonlinePublicAPIIdentityError

    if not available(session):
        return None
    try:
        state = load_case_state(session, {p.id: p for p in all_products})
    except PharmonlinePublicAPIIdentityError:
        return None
    case = state.pending_by_product.get(legacy.id)
    if case is None or state.episode[case.id] != frozenset({(new_id, new_url)}):
        return None
    for other in state.pending:
        if other.id != case.id and any(
            external_id == new_id or url == new_url for external_id, url in state.variants[other.id]
        ):
            return None
    if kind == recovery.URL_CHANGED:
        # Same native ID at a new address: the old address must have left the
        # complete catalog, otherwise two live cards claim one lineage.
        old_url = _canonical(legacy.url)
        if any(url == old_url for url, _ in api_records.values()):
            return None
    return evidence_sha256(state, [(legacy, None)])


@dataclass
class PlanIndex:
    """Pending cases visible to one reconciliation plan."""

    state: CaseState | None
    by_variant_id: dict[str, set[int]] = field(default_factory=dict)
    by_variant_url: dict[str, set[int]] = field(default_factory=dict)
    flagged_by_id: dict[str, set[int]] = field(default_factory=dict)
    flagged_by_url: dict[str, set[int]] = field(default_factory=dict)

    @property
    def broken(self) -> bool:
        return self.state is None

    def touching(self, external_id: str, url: str) -> set[int]:
        return (
            self.by_variant_id.get(external_id, set())
            | self.by_variant_url.get(url, set())
            | self.flagged_by_id.get(external_id, set())
            | self.flagged_by_url.get(url, set())
        )

    def pending_count(self, tenant_id: int) -> int:
        if self.state is None:
            return 0
        return sum(1 for case in self.state.pending if case.tenant_id == tenant_id)


def plan_index(session, all_site_products) -> PlanIndex:
    from src.main import PharmonlinePublicAPIIdentityError

    index = PlanIndex(state=None)
    for product in all_site_products:
        if product.identity_conflicted:
            index.flagged_by_id.setdefault(str(product.external_id), set()).add(product.id)
            index.flagged_by_url.setdefault(_canonical(product.url), set()).add(product.id)
    if not {_Case.__table__.name, _Variant.__table__.name}.issubset(
        set(inspect(session.connection()).get_table_names())
    ):
        index.state = CaseState({}, {}) if not index.flagged_by_id else None
        return index
    try:
        index.state = load_case_state(session, {p.id: p for p in all_site_products})
    except PharmonlinePublicAPIIdentityError:
        return index
    for case in index.state.pending:
        for external_id, url in index.state.variants[case.id]:
            index.by_variant_id.setdefault(external_id, set()).add(case.product_id)
            index.by_variant_url.setdefault(url, set()).add(case.product_id)
    return index


def plan_action(
    session,
    index: PlanIndex,
    *,
    external_id,
    url,
    public_product,
    api_records,
    all_site_products,
    retired_ids,
    trusted_by_id,
    trusted_history_product_ids,
    tenant_id,
):
    """Return the one decision that closes every case this source pair touches."""
    from src import pharmonline_identity_recovery as recovery

    if index.broken or not available(session):
        return None
    touched = index.touching(external_id, url)
    pending = index.state.pending_by_product
    if not touched or any(product_id not in pending for product_id in touched):
        return None
    live = [p for p in all_site_products if p.id not in retired_ids]
    with_id = [p for p in live if str(p.external_id) == external_id]
    at_url = [p for p in live if _canonical(p.url) == url]
    touched_rows = [p for p in all_site_products if p.id in touched]
    if len(with_id) > 1 or any(p.tenant_id != tenant_id for p in with_id + at_url + touched_rows):
        return None
    current = with_id[0] if with_id else None
    if current is not None and _canonical(current.url) == url:
        return _shadow_action(
            session,
            index,
            current=current,
            at_url=at_url,
            touched=touched,
            external_id=external_id,
            url=url,
            public_product=public_product,
            api_records=api_records,
            all_site_products=all_site_products,
            trusted_by_id=trusted_by_id,
            trusted_history_product_ids=trusted_history_product_ids,
        )
    if len(touched_rows) != 1:
        return None
    legacy = touched_rows[0]
    legacy_url = _canonical(legacy.url)
    if str(legacy.external_id) != external_id and legacy_url == url:
        kind = recovery.ID_REPLACED
    elif str(legacy.external_id) == external_id and legacy_url != url:
        kind = recovery.URL_CHANGED
    else:
        return None
    retirement = recovery.candidate(
        session,
        legacy,
        public_product,
        api_records,
        all_site_products,
        tenant_id=tenant_id,
        kind=kind,
    )
    if retirement is not None:
        return retirement
    return separation_action(
        session,
        index,
        legacy=legacy,
        public_product=public_product,
        api_records=api_records,
        all_site_products=all_site_products,
        retired_ids=retired_ids,
        trusted_by_id=trusted_by_id,
        trusted_history_product_ids=trusted_history_product_ids,
        tenant_id=tenant_id,
        kind=kind,
    )


def _has_lineage(session, product_id: int) -> bool:
    """Any observation or audit edge makes a row more than a forgotten shadow."""
    checks = [
        select(storage.OfferObservation.id).where(
            storage.OfferObservation.product_id == product_id
        ),
        select(storage.PharmonlinePublicAPIIdentityAdmission.id).where(
            storage.PharmonlinePublicAPIIdentityAdmission.product_id == product_id
        ),
        select(storage.PharmonlinePublicAPIIdentityReconciliation.id).where(
            storage.PharmonlinePublicAPIIdentityReconciliation.product_id == product_id
        ),
        select(_Resolution.id).where(
            or_(_Resolution.product_id == product_id, _Resolution.current_product_id == product_id)
        ),
    ]
    for model in (
        storage.PharmonlinePublicAPIIdentityQuarantine,
        storage.PharmonlinePublicAPIIdentityRetirement,
    ):
        checks.append(
            select(model.id).where(
                or_(
                    model.legacy_product_id == product_id,
                    model.replacement_product_id == product_id,
                )
            )
        )
    return any(session.scalar(query.limit(1)) is not None for query in checks)


def _shadow_action(
    session,
    index,
    *,
    current,
    at_url,
    touched,
    external_id,
    url,
    public_product,
    api_records,
    all_site_products,
    trusted_by_id,
    trusted_history_product_ids,
):
    from src import main as core

    shadows = [p for p in at_url if p.id != current.id]
    if len(shadows) > 1:
        return None
    shadow = shadows[0] if shadows else None
    # Every touched Product is decided here: the shadow (when there is one)
    # and the current card itself.
    expected = {current.id} | ({shadow.id} if shadow is not None else set())
    if touched - expected or (shadow is not None and shadow.id not in touched):
        return None
    pair = frozenset({(external_id, url)})
    pending = index.state.pending_by_product
    for product in (shadow, current):
        case = pending.get(product.id) if product is not None else None
        if case is not None and index.state.episode[case.id] != pair:
            return None
    # The current card must already be trusted for exactly this pair and keep
    # its strict display name: the decision asserts nothing new about it.
    trusted = trusted_by_id.get(external_id)
    if trusted is None or trusted.id != current.id:
        return None
    name = core._pharmonline_product_name_signature(current.name)
    if not name or name != core._pharmonline_product_name_signature(public_product.name):
        return None
    if shadow is None:
        # Nothing competes any more; the case stays open only because of pairs
        # from an earlier episode. Close it without touching any row.
        if current.id not in touched:
            return None
        return core._PharmonlinePublicAPIIdentityQuarantineAction(
            legacy_product_id=current.id,
            legacy_external_id=external_id,
            legacy_canonical_url=url,
            public_api_external_id=external_id,
            public_api_canonical_url=url,
            public_product=public_product,
            retirement_kind=CONFIRM_KIND,
            conflict_evidence_sha256=evidence_sha256(index.state, [(current, None)]),
        )
    legacy_id = str(shadow.external_id)
    if (
        core._PHARMONLINE_METEOR_ID_RE.fullmatch(legacy_id) is None
        or legacy_id == external_id
        or legacy_id in api_records
        or shadow.id in trusted_history_product_ids
        or shadow.availability_source == core._PHARMONLINE_DDP_AVAILABILITY_SOURCE
        or _has_lineage(session, shadow.id)
    ):
        return None
    archived = shadow_archived_id(shadow.id, legacy_id)
    if any(str(p.external_id) == archived for p in all_site_products):
        return None
    return core._PharmonlinePublicAPIIdentityQuarantineAction(
        legacy_product_id=shadow.id,
        legacy_external_id=legacy_id,
        legacy_canonical_url=url,
        public_api_external_id=external_id,
        public_api_canonical_url=url,
        public_product=public_product,
        retirement_kind=SHADOW_KIND,
        conflict_evidence_sha256=evidence_sha256(index.state, [(shadow, None), (current, None)]),
    )


def _apply_separation(session, core, recovery, action, legacy, products, state, changed, tenant_id):
    """Archive the case Product and create the empty current one.

    Returns the new Product and the prior proof the decision row anchors.

    The plan was recomputed under row locks in this same transaction and its
    manifest matched the approved one; these checks only refuse drift.
    """
    old_id, old_url = action.legacy_external_id, action.legacy_canonical_url
    new_id, new_url = action.public_api_external_id, action.public_api_canonical_url
    if str(legacy.external_id) != old_id or _canonical(legacy.url) != old_url:
        raise changed()
    prior = _separation_prior(session, legacy, external_id=old_id, kind=action.retirement_kind)
    tolerated = (
        _tolerated_rows(products, legacy, old_url)
        if action.retirement_kind == SEPARATE_URL_KIND
        else []
    )
    if (
        prior is None
        or separation_evidence_sha256(
            state, legacy, legacy_external_id=old_id, prior=prior, tolerated=tolerated
        )
        != action.conflict_evidence_sha256
        or any(
            p.id != legacy.id and (str(p.external_id) == new_id or _canonical(p.url) == new_url)
            for p in products
        )
    ):
        raise changed()
    legacy.external_id = separation_archived_id(legacy.id, old_id)
    legacy.offer_availability_status = "unknown"
    legacy.offer_quantity = None
    legacy.availability_source = recovery.AVAILABILITY_SOURCE
    legacy.availability_observed_at = utcnow()
    legacy.availability_run_id = None
    session.flush()
    replacement = core._new_pharmonline_public_api_identity_product(
        action.public_product, tenant_id=tenant_id, canonical_url=new_url
    )
    if str(replacement.external_id) != new_id:
        raise changed()
    session.add(replacement)
    session.flush()
    products.append(replacement)
    return replacement, prior


def apply_resolutions(
    session,
    actions,
    *,
    tenant_id,
    source_manifest_sha256,
    catalog_fingerprint_sha256,
    source_transport,
    preflight_run_ref,
) -> dict[str, int]:
    """Write the decisions of an approved plan inside the caller's transaction.

    Retirements of conflicted Products must already be applied by
    ``pharmonline_identity_recovery.apply_retirements``. Any drift from the
    approved evidence raises and the caller rolls the whole batch back.
    """
    from src import main as core
    from src import pharmonline_identity_recovery as recovery

    actions = [action for action in actions if action.conflict_evidence_sha256 is not None]
    counts = {RETIRED: 0, SHADOW: 0, CONFIRMED: 0, SEPARATED: 0}
    if not actions:
        return counts
    if not available(session):
        raise core.PharmonlinePublicAPIReconciliationError(
            "identity conflict resolution schema is not migrated"
        )
    if source_transport != "decodo":
        raise core.PharmonlinePublicAPIReconciliationError(
            "identity conflict resolution requires manual Decodo proof"
        )

    def changed():
        return core.PharmonlinePublicAPIReconciliationError(
            "identity conflict resolution evidence changed"
        )

    products = session.scalars(
        select(storage.Product)
        .where(storage.Product.site == "pharmonline")
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    by_id = {product.id: product for product in products}
    try:
        state = load_case_state(session, by_id)
    except core.PharmonlinePublicAPIIdentityError as exc:
        raise changed() from exc
    pending = state.pending_by_product
    proof = dict(
        tenant_id=tenant_id,
        source_manifest_sha256=source_manifest_sha256,
        catalog_fingerprint_sha256=catalog_fingerprint_sha256,
        source_transport=source_transport,
        preflight_run_ref=preflight_run_ref,
    )

    def record(
        action,
        case,
        decision,
        *,
        product,
        current,
        legacy_external_id,
        evidence,
        proof_version=PROOF_VERSION,
        **extra,
    ):
        session.add(
            _Resolution(
                conflict_id=case.id,
                product_id=product.id,
                case_last_run_id=case.last_run_id,
                decision=decision,
                current_product_id=current.id,
                legacy_external_id=legacy_external_id,
                public_api_external_id=action.public_api_external_id,
                public_api_canonical_url=action.public_api_canonical_url,
                variant_set_sha256=variant_digest(state.variants[case.id]),
                evidence_sha256=evidence,
                **proof,
                proof_version=proof_version,
                **extra,
            )
        )
        product.identity_conflicted = False
        counts[decision] += 1

    closed: set[int] = set()
    for action in actions:
        pair = frozenset({(action.public_api_external_id, action.public_api_canonical_url)})
        legacy = by_id.get(action.legacy_product_id)
        case = pending.get(action.legacy_product_id)
        if (
            legacy is None
            or case is None
            or case.id in closed
            or legacy.tenant_id != tenant_id
            or state.episode[case.id] != pair
        ):
            raise changed()
        if action.retirement_kind in (recovery.URL_CHANGED, recovery.ID_REPLACED):
            retirement = session.scalar(
                select(storage.PharmonlinePublicAPIIdentityRetirement).where(
                    storage.PharmonlinePublicAPIIdentityRetirement.legacy_product_id == legacy.id
                )
            )
            evidence = evidence_sha256(state, [(legacy, action.legacy_external_id)])
            if (
                retirement is None
                or evidence != action.conflict_evidence_sha256
                or str(retirement.public_api_external_id) != action.public_api_external_id
                or _canonical(retirement.public_api_canonical_url)
                != action.public_api_canonical_url
            ):
                raise changed()
            replacement = by_id.get(retirement.replacement_product_id) or session.get(
                storage.Product, retirement.replacement_product_id
            )
            record(
                action,
                case,
                RETIRED,
                product=legacy,
                current=replacement,
                legacy_external_id=action.legacy_external_id,
                evidence=evidence,
                retirement_id=retirement.id,
            )
            closed.add(case.id)
            continue
        if action.retirement_kind == CONFIRM_KIND:
            if (
                str(legacy.external_id) != action.public_api_external_id
                or _canonical(legacy.url) != action.public_api_canonical_url
                or evidence_sha256(state, [(legacy, None)]) != action.conflict_evidence_sha256
            ):
                raise changed()
            record(
                action,
                case,
                CONFIRMED,
                product=legacy,
                current=legacy,
                legacy_external_id=action.public_api_external_id,
                evidence=action.conflict_evidence_sha256,
            )
            closed.add(case.id)
            continue
        if action.retirement_kind in SEPARATION_KINDS:
            replacement, prior = _apply_separation(
                session, core, recovery, action, legacy, products, state, changed, tenant_id
            )
            by_id[replacement.id] = replacement
            record(
                action,
                case,
                SEPARATED,
                product=legacy,
                current=replacement,
                legacy_external_id=action.legacy_external_id,
                evidence=action.conflict_evidence_sha256,
                archived_external_id=str(legacy.external_id),
                proof_version=SEPARATION_PROOF_VERSION,
                retirement_id=prior[1] if prior[0] == _PRIOR_RETIREMENT else None,
            )
            closed.add(case.id)
            continue
        if action.retirement_kind != SHADOW_KIND:
            raise changed()
        current = [
            p
            for p in products
            if str(p.external_id) == action.public_api_external_id
            and _canonical(p.url) == action.public_api_canonical_url
        ]
        if (
            len(current) != 1
            or str(legacy.external_id) != action.legacy_external_id
            or _canonical(legacy.url) != action.public_api_canonical_url
            or _has_lineage(session, legacy.id)
            or evidence_sha256(state, [(legacy, None), (current[0], None)])
            != action.conflict_evidence_sha256
        ):
            raise changed()
        current = current[0]
        archived = shadow_archived_id(legacy.id, action.legacy_external_id)
        legacy.external_id = archived
        legacy.offer_availability_status = "unknown"
        legacy.offer_quantity = None
        legacy.availability_source = recovery.AVAILABILITY_SOURCE
        legacy.availability_observed_at = utcnow()
        legacy.availability_run_id = None
        session.flush()
        record(
            action,
            case,
            SHADOW,
            product=legacy,
            current=current,
            legacy_external_id=action.legacy_external_id,
            evidence=action.conflict_evidence_sha256,
            archived_external_id=archived,
        )
        closed.add(case.id)
        current_case = pending.get(current.id)
        if current_case is not None:
            if current_case.id in closed or state.episode[current_case.id] != pair:
                raise changed()
            record(
                action,
                current_case,
                CONFIRMED,
                product=current,
                current=current,
                legacy_external_id=action.public_api_external_id,
                evidence=action.conflict_evidence_sha256,
            )
            closed.add(current_case.id)
    session.flush()
    # The written decisions must pass the very validation every later scrape
    # applies before it trusts a closed case.
    try:
        after = load_case_state(session, by_id)
    except core.PharmonlinePublicAPIIdentityError as exc:
        raise changed() from exc
    if not closed <= set(after.current):
        raise changed()
    return counts
