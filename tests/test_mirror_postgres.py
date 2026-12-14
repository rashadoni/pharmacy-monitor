"""Зеркало каталога: две настоящие базы PostgreSQL и настоящая команда.

Источник — база аптечного экземпляра, приёмник — база кабинета Avromed. Схему
обеим ставит `init_db`, права роли — `mirror grants`, а сама команда идёт
отдельным процессом с профилем `avromed`, как на сервере. Без PostgreSQL в
`DATABASE_URL` тесты пропускаются; в CI пропуск — ошибка.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from src import mirror, storage
from src._time import utcnow

ROOT = Path(__file__).resolve().parent.parent
PASSWORD = "mirror-test"


def _postgres_url() -> str:
    url = os.environ.get("DATABASE_URL", "")
    if not url.startswith("postgresql"):
        if os.environ.get("CI"):
            pytest.fail("the mirror tests need PostgreSQL in DATABASE_URL")
        pytest.skip("needs PostgreSQL in DATABASE_URL")
    return url


def _url(base: str, database: str, user: str | None = None, password: str | None = None) -> str:
    url = make_url(base).set(database=database)
    if user:
        url = url.set(username=user, password=password)
    return url.render_as_string(hide_password=False)


@pytest.fixture
def databases():
    """(источник, приёмник, роль): роль владеет приёмником, в источнике — только чтение."""
    base = _postgres_url()
    tag = uuid.uuid4().hex[:8]
    source, target, role = f"mirror_src_{tag}", f"mirror_dst_{tag}", f"mirror_role_{tag}"
    admin = create_engine(base, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f"CREATE ROLE {role} LOGIN PASSWORD '{PASSWORD}'"))
        connection.execute(text(f"CREATE DATABASE {source}"))
        connection.execute(text(f"CREATE DATABASE {target} OWNER {role}"))
    try:
        owner = create_engine(_url(base, source))
        storage.Base.metadata.create_all(owner)
        with owner.begin() as connection:
            # Прежнее право, которого список больше не даёт: должно быть отозвано.
            connection.execute(text(f"GRANT SELECT ON supplier_prices, runs TO {role}"))
        mirror.apply_grants(_url(base, source), role)
        with Session(owner) as session:
            # Метка базы: аптечный экземпляр.
            session.add(storage.Tenant(slug="default", name="x", client_site="pharmonline"))
            session.commit()
        yield owner, _url(base, source, role, PASSWORD), _url(base, target, role, PASSWORD)
        owner.dispose()
    finally:
        with admin.connect() as connection:
            for name in (source, target):
                connection.execute(text(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)"))
            connection.execute(text(f"DROP ROLE IF EXISTS {role}"))
        admin.dispose()


def _mirror(source: str, target: str, tmp_path: Path, *args: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in {"SENTRY_DSN", "REDIS_URL"}}
    env |= {
        "PM_PROFILE": "avromed",
        "DATABASE_URL": target,
        mirror.SOURCE_ENV: source,
        mirror.STATE_ENV: str(tmp_path / "mirror_state.json"),
        "PYTHONPATH": str(ROOT),
    }
    return subprocess.run(
        [sys.executable, "-m", "src.main", "mirror", "sync", *args],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


def _run(site: str, **over) -> storage.Run:
    now = utcnow()
    fields = {
        "status": "ok",
        "started_at": now - timedelta(hours=1),
        "finished_at": now - timedelta(minutes=30),
        "sites_completed": site,
        "catalog_scope": "full",
        "full_catalog_sites": site,
        "catalog_verified": True,
        "run_quality": {"financially_eligible": True, "sites": {site: {"status": "ok"}}},
        "products_per_site": {site: 1},
    }
    return storage.Run(**{**fields, **over})


PRICES = {"aloe": 10.0, "pharmonline": 8.0, "aptekonline": 12.0}


def _seed(engine: Engine) -> None:
    """Один товар на трёх сайтах: у aloe 10, у pharmonline 8, у aptekonline 12."""
    now = utcnow()
    with Session(engine) as session:
        runs = {site: _run(site) for site in ("pharmonline", "aptekonline", "aloe")}
        runs["aloe"].error_message = "внутренняя причина"
        session.add_all(runs.values())
        match = storage.Match(canonical_name="Nurofen 200 mq N10")
        session.add(match)
        session.flush()
        for site, price in PRICES.items():
            product = storage.Product(
                site=site,
                external_id="101" if site == "aloe" else f"{site}-1",
                url="https://aloe.az/101/#nurofen" if site == "aloe" else f"https://{site}.az/1",
                name="Nurofen 200 mq N10",
                name_normalized="nurofen",
                canonical_id=match.id,
                last_seen_at=now,
                manufacturer_country_code="TR",
                country_resolution_status="resolved",
                offer_availability_status="in_stock",
                availability_observed_at=now,
                manual_category_key="operator-choice",
            )
            session.add(product)
            session.flush()
            session.add(
                storage.PriceSnapshot(
                    run_id=runs[site].id, product_id=product.id, price=price, captured_at=now
                )
            )
            session.add(
                storage.OfferObservation(
                    run_id=runs[site].id,
                    product_id=product.id,
                    country_code="TR",
                    country_resolution_status="resolved",
                    availability_status="in_stock",
                    identity_verified=True,
                )
            )
        # То, что принадлежит аптечному экземпляру и за его пределы не выходит.
        session.add(storage.TenantUser(tenant_id=1, email="owner@example.test", role="admin"))
        session.add(
            storage.SupplierPrice(canonical_id=match.id, supplier_name="x", purchase_price=3.5)
        )
        session.add(
            storage.WoltItem(venue="aptek5", item_id="w1", name="Nurofen 200 mq N10", price=9)
        )
        session.add(
            storage.WoltScrape(
                venue="aptek5", status="ok", items=1, started_at=now, finished_at=now
            )
        )
        session.commit()


def _target(url: str) -> Engine:
    return create_engine(url)


def test_the_cabinet_receives_the_catalogue_and_counts_it_with_its_own_eyes(databases, tmp_path):
    owner, source, target = databases
    _seed(owner)

    done = _mirror(source, target, tmp_path)
    assert done.returncode == 0, done.stderr[-3000:]
    assert "mirror: synced" in done.stdout

    with Session(_target(target)) as session:
        assert session.scalar(select(func.count()).select_from(storage.Product)) == 3
        assert session.scalar(select(func.count()).select_from(storage.PriceSnapshot)) == 3
        assert session.scalar(select(func.count()).select_from(storage.OfferObservation)) == 3
        assert session.scalar(select(func.count()).select_from(storage.WoltItem)) == 1
        # База кабинета помечена его клиентом, а не аптечным.
        assert session.scalar(select(storage.Tenant.client_site)) == "aloe"
        # Чужого нет: ни учётных записей, ни закупочных цен, ни внутренних полей.
        assert session.scalar(select(func.count()).select_from(storage.TenantUser)) == 0
        assert session.scalar(select(func.count()).select_from(storage.SupplierPrice)) == 0
        assert session.scalars(select(storage.Run.error_message)).all() == [None] * 3
        assert session.scalars(select(storage.Product.manual_category_key)).all() == [None] * 3
        # Сигналы — глазами Avromed: pharmonline дешевле его на 20%.
        undercut = session.scalars(
            select(storage.AlertEvent).where(storage.AlertEvent.rule_type == "undercut_threshold")
        ).all()
        assert [(e.payload["site"], e.payload["client_price"]) for e in undercut] == [
            ("pharmonline", 10.0)
        ]
        cached = session.scalars(select(storage.RoiActionsCache.client_site)).all()
        assert "aloe" in cached

    again = _mirror(source, target, tmp_path)
    assert again.returncode == 0 and "mirror: unchanged" in again.stdout
    assert "published" not in again.stdout


def test_the_next_mirror_carries_only_what_changed(databases, tmp_path):
    owner, source, target = databases
    _seed(owner)
    assert _mirror(source, target, tmp_path).returncode == 0
    with Session(owner) as session:
        run = _run("pharmonline", started_at=utcnow(), finished_at=utcnow())
        session.add(run)
        products = {p.site: p for p in session.scalars(select(storage.Product))}
        session.flush()
        session.add(
            storage.PriceSnapshot(run_id=run.id, product_id=products["pharmonline"].id, price=7.0)
        )
        # Два товара обменялись идентификаторами между зеркалами.
        for site, number in (("aptekonline", "swap-a"), ("aptekonline", "swap-b")):
            session.add(
                storage.Product(
                    site=site, external_id=number, url="u", name=number, name_normalized=number
                )
            )
        # Пара распущена, её товар ушёл с сайта вместе с ценой.
        gone = products["aptekonline"]
        session.execute(text("DELETE FROM price_snapshots WHERE product_id = :id"), {"id": gone.id})
        session.delete(gone)
        session.commit()
    second = _mirror(source, target, tmp_path)
    assert second.returncode == 0, second.stderr[-3000:]
    assert "products: +2 ~0 -1" in second.stdout
    # Наблюдения прошлого сбора pharmonline больше ничему не нужны.
    assert "offer_observations: +0 ~0 -2" in second.stdout

    with Session(owner) as session:
        a, b = session.scalars(
            select(storage.Product)
            .where(storage.Product.name.like("swap-%"))
            .order_by(storage.Product.id)
        )
        a.external_id, b.external_id = "tmp", "swap-a"
        session.flush()
        a.external_id = "swap-b"
        session.add(_run("aloe", started_at=utcnow(), finished_at=utcnow()))
        session.commit()
    third = _mirror(source, target, tmp_path)
    assert third.returncode == 0, third.stderr[-3000:]
    with Session(_target(target)) as session:
        numbers = session.scalars(
            select(storage.Product.external_id)
            .where(storage.Product.name.like("swap-%"))
            .order_by(storage.Product.id)
        ).all()
        assert numbers == ["swap-b", "swap-a"]


def test_the_mirror_waits_for_a_running_scrape(databases, tmp_path):
    owner, source, target = databases
    _seed(owner)
    with Session(owner) as session:
        session.add(_run("aloe", status="running", finished_at=None))
        session.commit()
    done = _mirror(source, target, tmp_path)
    assert done.returncode == 0, done.stderr[-2000:]
    assert "source_busy" in done.stdout
    with Session(_target(target)) as session:
        assert session.scalar(select(func.count()).select_from(storage.Product)) == 0


def test_an_abandoned_source_run_is_not_waited_for_in_silence(databases, tmp_path):
    owner, source, target = databases
    _seed(owner)
    with Session(owner) as session:
        session.add(
            _run(
                "aloe", status="running", finished_at=None, started_at=utcnow() - timedelta(hours=4)
            )
        )
        session.commit()
    done = _mirror(source, target, tmp_path)
    assert done.returncode != 0 and "has not finished" in done.stderr


def test_edits_between_scrapes_arrive_and_lost_costs_are_reported(databases, tmp_path):
    owner, source, target = databases
    _seed(owner)
    assert _mirror(source, target, tmp_path).returncode == 0
    with owner.begin() as connection:
        connection.execute(text("UPDATE matches SET canonical_name = 'Другое имя'"))
    renamed = _mirror(source, target, tmp_path)
    assert "mirror: synced" in renamed.stdout and "matches: +0 ~1 -0" in renamed.stdout
    assert "mirror: unchanged" in _mirror(source, target, tmp_path).stdout

    # Колонка, которой модель не знает и на которую прав нет, зеркало не останавливает.
    with owner.begin() as connection:
        connection.execute(text("ALTER TABLE categories ADD COLUMN later_addition text"))
    assert "mirror: unchanged" in _mirror(source, target, tmp_path).stdout

    with Session(_target(target)) as session:
        product_id = session.scalar(select(storage.Product.id).order_by(storage.Product.id))
        session.add(
            storage.SupplierPrice(product_id=product_id, supplier_name="y", purchase_price=1)
        )
        session.commit()
    with owner.begin() as connection:
        connection.execute(text("UPDATE matches SET canonical_name = 'Третье имя'"))
    kept = _mirror(source, target, tmp_path)
    assert "mirror: synced" in kept.stdout
    assert "mirror_own_rows_lost" not in kept.stdout + kept.stderr

    with Session(_target(target)) as session:
        match_id = session.scalar(select(storage.Match.id))
        session.add(
            storage.SupplierPrice(canonical_id=match_id, supplier_name="x", purchase_price=2)
        )
        session.commit()
    with owner.begin() as connection:
        connection.execute(text("DELETE FROM supplier_prices"))
        connection.execute(text("UPDATE products SET canonical_id = NULL"))
        connection.execute(text("DELETE FROM matches"))
    dissolved = _mirror(source, target, tmp_path)
    assert dissolved.returncode == 0, dissolved.stderr[-3000:]
    assert "mirror_own_rows_lost" in dissolved.stdout + dissolved.stderr


def test_a_hollow_source_does_not_empty_the_cabinet(databases, tmp_path):
    owner, source, target = databases
    _seed(owner)
    assert _mirror(source, target, tmp_path).returncode == 0
    with owner.begin() as connection:
        connection.execute(text("TRUNCATE products, price_snapshots CASCADE"))
    done = _mirror(source, target, tmp_path)
    assert done.returncode != 0 and "not mirrored" in done.stderr
    with Session(_target(target)) as session:
        assert session.scalar(select(func.count()).select_from(storage.Product)) == 3


def test_the_cabinet_role_cannot_read_what_is_not_mirrored(databases):
    _owner, source, _target_url = databases
    engine = create_engine(source)
    for statement in (
        "SELECT email FROM tenant_users",
        "SELECT purchase_price FROM supplier_prices",
        "SELECT error_message FROM runs",
        "SELECT catalog_verification_reason FROM runs",
        "SELECT error FROM wolt_scrapes",
        "SELECT count(*) FROM stock_levels",
        "DELETE FROM products",
    ):
        with engine.connect() as connection, pytest.raises(Exception, match="permission denied"):
            connection.execute(text(statement))
    engine.dispose()


def test_the_command_refuses_the_pharmacy_database_as_its_own(databases, tmp_path):
    owner, _source, _target_url = databases
    _seed(owner)
    own = owner.url.render_as_string(hide_password=False)
    done = _mirror(own, own, tmp_path)
    assert done.returncode != 0
    assert "belongs to a 'pharmacy' instance" in done.stderr
    with Session(owner) as session:
        assert session.scalar(select(func.count()).select_from(storage.Product)) == 3


def test_the_aloe_number_guard_does_not_stop_the_mirror(databases, tmp_path):
    """Триггер миграции 0024 в базе кабинета: слаг и номер одного слага рядом."""
    import importlib.util

    owner, source, target = databases
    _seed(owner)
    with Session(owner) as session:
        # Строка под слагом появилась в источнике позже той, что под номером.
        session.add(
            storage.Product(
                site="aloe",
                external_id="nurofen",
                url="https://aloe.az/nurofen/",
                name="старая строка",
                name_normalized="старая строка",
            )
        )
        session.commit()
    spec = importlib.util.spec_from_file_location(
        "m0024", ROOT / "migrations/versions/0024_aloe_product_numbers.py"
    )
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = _target(target)
    storage.Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql(migration._CREATE_FUNCTION)
        connection.exec_driver_sql(
            f"CREATE TRIGGER {migration._TRIGGER} BEFORE INSERT ON products "
            f"FOR EACH ROW EXECUTE FUNCTION {migration._TRIGGER}()"
        )
    done = _mirror(source, target, tmp_path)
    assert done.returncode == 0, done.stderr[-2000:]
    assert "products: +4" in done.stdout
    engine.dispose()
