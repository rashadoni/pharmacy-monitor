"""Separating isolation cases on real PostgreSQL: one SERIALIZABLE apply (required in CI)."""

import pytest
from sqlalchemy import func, select, text

from src import pharmonline_identity_resolution as resolution
from src import storage
from tests.test_identity_isolation_postgres import pg_factory  # noqa: F401
from tests.test_identity_resolution_postgres import _apply_serializable
from tests.test_pharmonline_identity_resolution import _isolate, _manifest
from tests.test_pharmonline_identity_separation import prepare_december


def _decisions(session):
    return sorted(session.scalars(select(storage.PharmonlineIdentityConflictResolution.decision)))


def test_december_cases_close_in_one_transaction(pg_factory):  # noqa: F811
    with pg_factory() as session:
        cards, source = prepare_december(session)
        approved = _manifest(session, source)

        _apply_serializable(session, source, approved)

        assert _decisions(session) == sorted(
            [resolution.RETIRED, resolution.RETIRED] + [resolution.SEPARATED, resolution.SEPARATED]
        )
        assert not session.scalar(
            select(storage.Product.id).where(storage.Product.identity_conflicted.is_(True))
        )
        trusted, partition, _, _ = _isolate(session, source)
        assert partition is None
        assert sum(len(r.products) for r in trusted) == len(source[0].products)
        for key in ("sintomisin", "kalsimiks_replacement"):
            assert cards[key].external_id.startswith("pharmonline-retired-")


def test_failed_apply_leaves_no_separation(pg_factory, monkeypatch):  # noqa: F811
    with pg_factory() as session:
        cards, source = prepare_december(session)
        approved = _manifest(session, source)
        before = session.scalar(select(func.count()).select_from(storage.Product))
        original = resolution.apply_resolutions

        def fail_after_writes(*args, **kwargs):
            original(*args, **kwargs)
            session.execute(text("SELECT 1 / 0"))

        monkeypatch.setattr(resolution, "apply_resolutions", fail_after_writes)
        with pytest.raises(Exception):
            _apply_serializable(session, source, approved)
        session.rollback()
        assert session.scalar(select(func.count()).select_from(storage.Product)) == before
        assert _decisions(session) == [resolution.RETIRED]  # 2026-10-30 only
        session.expire_all()
        for key in ("sintomisin", "kalsimiks_replacement", "amoksisillin"):
            assert cards[key].identity_conflicted
            assert not cards[key].external_id.startswith("pharmonline-retired-")
