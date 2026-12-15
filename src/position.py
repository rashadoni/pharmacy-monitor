"""Где клиент дешевле и где дороже — ответ, с которого начинается главная.

Две площадки считаются отдельно и не складываются: сайты (строки сравнения,
`comparison_rows`) и аптеки Wolt (`wolt.comparison`). По каждому конкуренту —
сколько общих товаров, у скольких клиент дешевле, у скольких дороже, у скольких
цена та же. Своих правил цен здесь нет: числа берутся из тех же пар, что пишет
Excel (`comparison_export.pair_summary`) и показывает раздел Wolt.

Отдаёт `GET /api/v1/dash/position`; страница есть у экземпляра Avromed.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from src import site_profile

# Товаров в списке «нас обходят».
BEATEN_LIMIT = 8
# Разница больше этой доли своей цены — почти всегда не тот товар в паре
# (docs/RUNBOOK.md, «В сравнении цена не та, что на сайте»): на главную такая
# строка не попадает, на странице сравнения она есть.
MAX_GAP_SHARE = 0.5


def rivals(pairs: Iterable[dict[str, Any]], own: str, titles: dict[str, str]) -> list[dict]:
    """Пары со «своей» колонкой — глазами клиента, в порядке колонок."""
    out = []
    for pair in pairs:
        if own not in (pair["a"], pair["b"]):
            continue
        own_first = pair["a"] == own
        key = pair["b"] if own_first else pair["a"]
        cheaper, dearer = pair["a_cheaper"], pair["b_cheaper"]
        if not own_first:
            cheaper, dearer = dearer, cheaper
        out.append(
            {
                "key": key,
                "title": titles.get(key, key),
                "common": pair["common"],
                "own_cheaper": cheaper,
                "same_price": pair["same_price"],
                "own_dearer": dearer,
            }
        )
    return out


def _gap(own_price: float, rival_price: float) -> float | None:
    """Доля своей цены, на которую дешевле конкурент; None — в список не годится."""
    if own_price <= 0 or rival_price <= 0 or rival_price >= own_price:
        return None
    share = (own_price - rival_price) / own_price
    return share if share < MAX_GAP_SHARE else None


def _largest_gap(
    own_price: float, offers: Iterable[tuple[str, float]]
) -> tuple[str, float, float] | None:
    """(конкурент, его цена, доля) — самый дешёвый из тех, чья цена правдоподобна."""
    fits = [(gap, key, price) for key, price in offers if (gap := _gap(own_price, price))]
    if not fits:
        return None
    gap, key, price = max(fits)
    return key, price, gap


def _top(found: list[dict]) -> list[dict]:
    found.sort(key=lambda item: (-item["gap_pct"], item["name"].lower()))
    return found[:BEATEN_LIMIT]


def beaten_on_sites(rows: Iterable[dict[str, Any]], own: str) -> list[dict]:
    from src.comparison_export import _comparable, _compared_value

    found = []
    for row in rows:
        mine = row["prices"].get(own)
        if mine is None or not _comparable(mine) or mine.get("price") is None:
            continue
        if row.get("needs_review"):
            continue
        others = [
            (site, entry)
            for site, entry in row["prices"].items()
            if site != own and _comparable(entry) and entry.get("price") is not None
        ]
        if not others:
            continue
        own_value = _compared_value(row, mine)
        found_gap = _largest_gap(own_value, [(site, _compared_value(row, e)) for site, e in others])
        if found_gap is None:
            continue
        site, value, gap = found_gap
        # Фасовки разные — сравнивались цены за штуку, их и показывать: цена пачки
        # конкурента может быть выше, и «дешевле» рядом с ней читалось бы ошибкой.
        per_unit = row.get("spread_basis") == "unit"
        best = row["prices"][site]
        found.append(
            {
                "id": row["canonical_id"],
                "name": mine.get("name") or row["name"],
                "own_price": round(own_value, 4) if per_unit else mine["price"],
                "rival": site_profile.SITE_TITLES[site],
                "rival_price": round(value, 4) if per_unit else best["price"],
                "per_unit": per_unit,
                "gap_pct": round(gap * 100, 1),
                "own_url": mine.get("url"),
                "rival_url": best.get("url"),
            }
        )
    return _top(found)


def beaten_on_wolt(rows: Iterable[dict[str, Any]], own: str, titles: dict[str, str]) -> list[dict]:
    found = []
    for row in rows:
        mine = row["prices"].get(own)
        if mine is None or not mine["in_stock"]:
            continue
        others = [(v, o) for v, o in row["prices"].items() if v != own and o["in_stock"]]
        if not others:
            continue
        found_gap = _largest_gap(mine["price"], [(venue, o["price"]) for venue, o in others])
        if found_gap is None:
            continue
        venue, _, gap = found_gap
        best = row["prices"][venue]
        found.append(
            {
                "id": None,
                "name": mine["name"],
                "own_price": mine["price"],
                "rival": titles.get(venue, venue),
                "rival_price": best["price"],
                "per_unit": False,
                "gap_pct": round(gap * 100, 1),
                "own_url": mine["url"],
                "rival_url": best["url"],
            }
        )
    return _top(found)


def build(site_rows: list[dict[str, Any]], wolt_data: dict[str, Any]) -> dict[str, Any]:
    """Ответ главной. `wolt_data` — `wolt.comparison` без поиска."""
    from src import wolt
    from src.comparison_export import pair_summary

    own_site = site_profile.CLIENT_SITE
    venue_titles = {venue["venue"]: venue["title"] for venue in wolt_data["venues"]}
    site_pairs = pair_summary(site_rows, site_profile.SITES)
    return {
        "sites": {
            "own": own_site,
            "own_title": site_profile.SITE_TITLES[own_site],
            "rivals": rivals(site_pairs, own_site, site_profile.SITE_TITLES),
            "beaten": beaten_on_sites(site_rows, own_site),
        },
        "wolt": {
            "own": wolt.OWNER,
            "own_title": wolt.OWNER_TITLE,
            "rivals": rivals(wolt_data["pairs"], wolt.OWNER, venue_titles),
            "beaten": beaten_on_wolt(wolt_data["rows"], wolt.OWNER, venue_titles),
            "updated_at": min(
                (v["last_ok_at"] for v in wolt_data["venues"] if v["last_ok_at"]), default=None
            ),
        },
    }
