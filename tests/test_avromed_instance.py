"""Кабинет Avromed: те же сайты, другой клиент, каталог — зеркалом.

Профиль читается при импорте, поэтому то, что от него зависит, проверяется в
отдельном процессе; запреты (команды, запросы) смотрят на профиль при вызове, и
их достаточно подменить.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from src import api as api_module
from src import main as main_module
from src import mirror, position, site_profile, storage

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def avromed(monkeypatch):
    monkeypatch.setattr(site_profile, "PROFILE", site_profile.AVROMED)


def _in_avromed(script: str, tmp_path: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in {"SENTRY_DSN", "REDIS_URL"}}
    env |= {
        site_profile.PROFILE_ENV: "avromed",
        "DATABASE_URL": f"sqlite:///{tmp_path / 'avromed.db'}",
        "PYTHONPATH": str(ROOT),
    }
    done = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-3000:]
    line = next(line for line in done.stdout.splitlines() if line.startswith("RESULT="))
    return json.loads(line.removeprefix("RESULT="))


def test_avromed_is_the_client_everywhere(tmp_path):
    seen = _in_avromed(
        """
import json
from src import (alerts, api, cadence, comparison_export, comparison_rows, main,
                 roi, site_profile, wolt)
print("RESULT=" + json.dumps({
    "sites": list(site_profile.SITES),
    "client": [alerts.CLIENT_SITE, roi.CLIENT_SITE, comparison_export.CLIENT_SITE],
    "competitors": list(roi.COMPETITOR_SITES),
    "titles": comparison_export.SITE_TITLES,
    "order": comparison_rows._SITE_ORDER,
    "pharmacy": site_profile.is_pharmacy(),
    "mirrored": site_profile.is_mirrored(),
    "cadence": cadence.SITE_SCRAPE_CADENCE_HOURS,
    "wolt": [wolt.OWNER, list(wolt.COLUMNS)],
}))
""",
        tmp_path,
    )
    assert seen == {
        "sites": ["aloe", "pharmonline", "aptekonline"],
        "client": ["aloe"] * 3,
        "competitors": ["pharmonline", "aptekonline"],
        "titles": {
            "aloe": "Avromed",
            "pharmonline": "Pharmonline",
            "aptekonline": "Aptekonline",
        },
        "order": {"aloe": 0, "pharmonline": 1, "aptekonline": 2},
        "pharmacy": True,
        "mirrored": True,
        "cadence": {"aloe": 24, "pharmonline": 24, "aptekonline": 24},
        "wolt": ["aptek5", ["aptek5", "aloe-aptek-ag-sheher", "kanon-tarqovaya"]],
    }


def test_on_wolt_avromed_is_buta_aptek(tmp_path):
    """Своя колонка — Buta Aptek: цены сайта в раздел Wolt не подмешиваются."""
    seen = _in_avromed(
        """
import json
from src import position, storage, wolt, wolt_export
from src._time import utcnow
storage.init_db()
BUTA, ALOE, KANON = wolt.VENUES
with storage.make_session()() as s:
    def item(venue, number, name, price, **kw):
        s.add(storage.WoltItem(venue=venue, item_id=number, name=name, price=price, **kw))
    item(BUTA, "1", "Betadin 10% 30 ml", 9.0)
    item(ALOE, "2", "Betadin 10% 30 ml", 6.0)
    item(BUTA, "3", "Duspatalin 200 mq N30", 15.0)
    item(KANON, "4", "Duspatalin 200 mq N30", 17.0)
    item(BUTA, "5", "Nurofen 200 mq N10", 5.0)
    item(ALOE, "6", "Nurofen 200 mq N10", 4.0, in_stock=False)
    for venue in wolt.VENUES:
        s.add(storage.WoltScrape(venue=venue, status="ok", items=1, finished_at=utcnow()))
    # Товар сайта Avromed с тем же названием: в раздел Wolt он попасть не должен.
    s.add(storage.Product(site="aloe", external_id="1", url="https://aloe.az/1/",
                          name="Betadin 10% 30 ml", name_normalized="betadin"))
    s.commit()
    data = wolt.comparison(s)
    answer = position.build([], data)
    book = wolt_export.build_workbook(data, locale="ru", generated_at=utcnow())
    import io
    from openpyxl import load_workbook
    title = load_workbook(io.BytesIO(book)).worksheets[2]["A1"].value
print("RESULT=" + json.dumps({
    "venues": [[v["venue"], v["is_owner"], v["items"]] for v in data["venues"]],
    "columns": sorted({c for row in data["rows"] for c in row["prices"]}),
    "wolt": answer["wolt"], "title": title,
}))
""",
        tmp_path,
    )
    assert seen["venues"] == [
        ["aptek5", True, 3],
        ["aloe-aptek-ag-sheher", False, 2],
        ["kanon-tarqovaya", False, 1],
    ]
    assert "aloe" not in seen["columns"]
    assert seen["title"] == "Аптеки на Wolt — сравнение цен"
    own = seen["wolt"]
    assert (own["own"], own["own_title"]) == ("aptek5", "Buta Aptek — Kral")
    assert [(r["key"], r["common"], r["own_cheaper"], r["own_dearer"]) for r in own["rivals"]] == [
        ("aloe-aptek-ag-sheher", 1, 0, 1),
        ("kanon-tarqovaya", 1, 1, 0),
    ]
    # Нас обходят на одном товаре; закончившийся у Aloe дешёвый не в счёт.
    assert [(b["name"], b["rival_price"], b["gap_pct"]) for b in own["beaten"]] == [
        ("Betadin 10% 30 ml", 6.0, 33.3)
    ]


# ─── Метка базы ─────────────────────────────────────────────────────────────


def _database_of(client_site: str):
    class _Session:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def scalar(self, _statement):
            return client_site

    return _Session


def test_the_cabinet_never_takes_the_pharmacy_database_for_its_own(avromed, monkeypatch):
    # Сайты у аптечного профиля и avromed одни: различает их только клиент.
    monkeypatch.setattr(site_profile, "CLIENT_SITE", "aloe")
    with pytest.raises(storage.DatabaseOfAnotherProfile, match="'pharmacy'"):
        storage.refuse_database_of_another_profile(_database_of("pharmonline"))
    storage.refuse_database_of_another_profile(_database_of("aloe"))


def test_a_pharmacy_command_never_writes_into_the_cabinet_database(db_session):
    # Команда, запущенная в каталоге кабинета без его окружения, — аптечная:
    # она начала бы собирать сайты прямо в зеркало.
    db_session.add(storage.Tenant(slug="default", name="Default (aloe)", client_site="aloe"))
    db_session.commit()
    with pytest.raises(storage.DatabaseOfAnotherProfile, match="PM_PROFILE=avromed"):
        storage.refuse_database_of_another_profile(lambda: db_session)


# ─── Каталог не собирается и не правится ────────────────────────────────────


def test_every_collecting_command_is_closed(avromed):
    allowed = main_module._MIRRORED_COMMANDS
    assert allowed <= set(main_module.cli.commands)
    for name in set(main_module.cli.commands) - allowed:
        result = CliRunner().invoke(main_module.cli, [name, "--no-such-option"])
        assert result.exit_code == 1, name
        assert "mirrors the catalogue" in result.output, name
    for collecting in ("run", "scrape", "rematch", "wolt", "category", "catalog"):
        assert collecting not in allowed


def test_the_mirror_command_exists_only_where_the_catalogue_is_a_mirror():
    result = CliRunner().invoke(main_module.cli, ["mirror", "sync"])
    assert result.exit_code == 1 and "collects its own catalogue" in result.output


WRITABLE = {
    "/api/v1/dash/me/password",
    "/api/v1/dash/me/notifications",
    "/api/v1/dash/digest/send-test",
    "/api/v1/dash/recipients",
    "/api/v1/dash/alerts/bulk",
    "/api/v1/dash/alerts/mark-all-read",
    "/api/v1/dash/settings/pricing",
    "/api/v1/dash/settings/costs/import",
    "/api/v1/inventory/stock",
    "/api/v1/inventory/prices",
}


def test_catalogue_edits_are_refused_before_anything_is_read(avromed):
    client = TestClient(api_module.app)
    refused, open_paths = set(), set()
    for route in api_module.app.routes:
        for method in set(getattr(route, "methods", None) or ()) - {"GET", "HEAD", "OPTIONS"}:
            if not route.path.startswith("/api/"):
                continue
            path = route.path.replace("{", "").replace("}", "")
            status = client.request(method, path).status_code
            (refused if status == 409 else open_paths).add(route.path)
    assert "/api/v1/dash/scrape/trigger" in refused
    assert not {p for p in open_paths if "/matches/" in p or "categor" in p or "watchlist" in p}
    assert WRITABLE <= open_paths
    # Вход к каталогу отношения не имеет.
    assert client.post("/auth/logout").status_code != 409


def test_the_pharmacy_instance_is_not_read_only():
    client = TestClient(api_module.app)
    assert client.post("/api/v1/dash/scrape/trigger").status_code != 409


# ─── Что уходит из базы источника ───────────────────────────────────────────


def test_grants_name_only_the_catalogue():
    sql = mirror.grants_sql("avromed_monitor")
    granted = {table.name for table in mirror.TABLES}
    assert granted == {
        "categories",
        "aloe_country_mappings",
        "matches",
        "runs",
        "products",
        "price_snapshots",
        "promos",
        "offer_observations",
        "wolt_items",
        "wolt_price_changes",
        "wolt_scrapes",
    }
    for private in ("tenant_users", "recipients", "supplier_prices", "stock_levels", "password"):
        assert private not in sql
    assert '"error_message"' not in sql and '"manual_category_key"' not in sql
    with pytest.raises(ValueError):
        mirror.grants_sql('x"; DROP TABLE runs; --')


def test_grants_are_given_by_the_owner_of_the_catalogue(monkeypatch):
    # Аптечный экземпляр права даёт, но зеркалить ему нечего; кабинет — наоборот.
    runner = CliRunner()
    printed = runner.invoke(main_module.cli, ["mirror", "grants", "--role", "avromed_monitor"])
    assert printed.exit_code == 0 and printed.output.startswith("BEGIN;")
    refused = runner.invoke(main_module.cli, ["mirror", "sync"])
    assert refused.exit_code != 0 and "collects its own catalogue" in refused.output
    monkeypatch.setattr(site_profile, "PROFILE", site_profile.AVROMED)
    own = runner.invoke(main_module.cli, ["mirror", "grants", "--role", "avromed_monitor"])
    assert own.exit_code != 0 and "owns the catalogue" in own.output


# ─── Где дешевле, где дороже ────────────────────────────────────────────────


def _row(number: int, *, review: bool = False, **prices) -> dict:
    values = [p for p in prices.values() if p is not None]
    return {
        "canonical_id": number,
        "name": f"Товар {number}",
        "needs_review": review,
        "spread_basis": "raw",
        "min_price": min(values),
        "max_price": max(values),
        "prices": {
            site: {"price": p, "url": f"https://{site}/{number}"} for site, p in prices.items()
        },
    }


def test_rivals_are_counted_from_the_clients_side_whatever_the_column_order():
    pair = {"a": "x", "b": "me", "common": 10, "same_price": 1, "a_cheaper": 7, "b_cheaper": 2}
    (rival,) = position.rivals([pair, {**pair, "b": "y"}], "me", {"x": "Икс"})
    assert rival == {
        "key": "x",
        "title": "Икс",
        "common": 10,
        "own_cheaper": 2,
        "same_price": 1,
        "own_dearer": 7,
    }


def test_beaten_list_keeps_real_gaps_and_drops_suspicious_pairs():
    rows = [
        _row(1, pharmonline=10.0, aloe=9.0, aptekonline=8.0),
        _row(2, pharmonline=10.0, aloe=10.0),
        _row(3, pharmonline=10.0, aloe=2.0),  # впятеро — почти всегда не тот товар
        _row(4, review=True, pharmonline=10.0, aloe=7.0),
        _row(5, aloe=7.0, aptekonline=6.0),  # своего товара нет
        _row(6, pharmonline=10.0, aloe=7.0),
    ]
    rows[5]["prices"]["aloe"]["out_of_stock"] = True
    (item,) = position.beaten_on_sites(rows, "pharmonline")
    assert (item["id"], item["rival"], item["rival_price"], item["gap_pct"]) == (
        1,
        "Aptekonline",
        8.0,
        20.0,
    )
    # Самый дешёвый конкурент неправдоподобен — берётся следующий.
    (item,) = position.beaten_on_sites(
        [_row(7, pharmonline=10.0, aloe=2.0, aptekonline=8.0)], "pharmonline"
    )
    assert (item["rival"], item["gap_pct"]) == ("Aptekonline", 20.0)
    # Фасовки разные: сравнивались штуки — показываются цены штук, а не пачек.
    packs = _row(8, pharmonline=10.0, aloe=21.0)
    packs["spread_basis"] = "unit"
    packs["prices"]["pharmonline"]["unit_price"] = 0.5
    packs["prices"]["aloe"]["unit_price"] = 0.35
    (item,) = position.beaten_on_sites([packs], "pharmonline")
    assert (item["own_price"], item["rival_price"], item["per_unit"]) == (0.5, 0.35, True)
    assert item["gap_pct"] == 30.0
    many = [_row(n, pharmonline=10.0, aloe=10.0 - n / 10) for n in range(1, 20)]
    shown = position.beaten_on_sites(many, "pharmonline")
    assert len(shown) == position.BEATEN_LIMIT
    assert [item["id"] for item in shown][:2] == [19, 18]


def test_position_endpoint_needs_a_login_and_a_pharmacy_instance(monkeypatch):
    client = TestClient(api_module.app)
    assert client.get("/api/v1/dash/position").status_code == 401
    monkeypatch.setattr(
        site_profile, "PROFILE", SimpleNamespace(kind="electronics", mirror_of=None)
    )
    assert site_profile.is_pharmacy() is False


def test_the_medicines_of_the_client_stay_in_the_category_comparison(tmp_path):
    # «Лекарства» aloe.az — слишком широкий раздел, чтобы показывать его рядом с
    # разделами чужого сайта, но у Avromed это и есть каталог.
    seen = _in_avromed(
        """
import json, os
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from src import analytics, storage
engine = create_engine(os.environ["DATABASE_URL"])
storage.Base.metadata.create_all(engine)
with Session(engine) as s:
    run = storage.Run(status="ok")
    match = storage.Match(canonical_name="Nurofen", confidence=1.0)
    s.add_all([run, match]); s.flush()
    for site, price in (("aloe", 10), ("pharmonline", 8)):
        item = storage.Product(site=site, external_id="1", url="u" + site, name="Nurofen",
                               name_normalized="nurofen", canonical_id=match.id,
                               category="dermanlar" if site == "aloe" else "agrikesiciler")
        s.add(item); s.flush()
        s.add(storage.PriceSnapshot(run_id=run.id, product_id=item.id, price=price))
    s.commit()
    def keys(site):
        return [row.category for row in
                analytics.category_comparison(s, client_site=site, canonical=True)]
    print("RESULT=" + json.dumps({"own": keys("aloe")}))
""",
        tmp_path,
    )
    assert seen["own"] == ["dermanlar"]
