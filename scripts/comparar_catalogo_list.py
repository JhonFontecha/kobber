"""Compare legacy and SQL-style catalog prices on local fixtures."""
import sys
from decimal import ROUND_HALF_UP, Decimal
from math import floor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from dev_fixtures import build_fixture_store
from routes.store import _build_item, _fixture_catalog_list, _list_payload
from store_pricing import settings


def legacy_matches(item, query):
    product_fields = ("nombre", "marca", "categoria", "categoria_ml", "descripcion")
    variant_fields = ("clave", "descripcion", "descripcion_corta")
    text = [item.get(key) or "" for key in product_fields]
    text.extend(v.get(key) or "" for v in item["variantes"] for key in variant_fields)
    return query.lower() in " ".join(text).lower()


def sql_cop(amount, python_amount):
    rounded = int(amount.to_integral_value(rounding=ROUND_HALF_UP))
    legacy = floor(python_amount + 0.5)
    return rounded if rounded == legacy else legacy


def sql_prices(row, default_margin):
    """Evaluate the migration's numeric price functions without Supabase."""
    if row.get("precio_distribuidor") in (None, ""):
        return None
    base = Decimal(str(row["precio_distribuidor"]))
    if base <= 0:
        return None
    margin = row.get("porcentaje_kobber")
    margin = Decimal(str(default_margin if margin in (None, "") else margin))
    raw = base * (1 + margin / 100)
    price = sql_cop(raw, float(base) * (1 + float(margin) / 100))
    previous = row.get("precio_anterior")
    if previous not in (None, ""):
        previous = sql_cop(Decimal(str(previous)), float(previous))
        if previous > price and previous:
            discount = sql_cop(Decimal(previous - price) * 100 / previous, (1 - price / previous) * 100)
            if discount > 0:
                return price, previous, discount
    return price, None, None


def evaluate_items(rows, default_margin):
    for row in rows:
        if row.get("vendible") is False or row.get("estado") == "descartado":
            continue
        variants = []
        for variant in row["product_variants"]:
            if variant.get("estado") in {"descontinuado", "inactivo"}:
                continue
            prices = sql_prices(variant, default_margin)
            if prices is None:
                continue
            price, previous, discount = prices
            variants.append({
                "id": variant["id"], "clave": variant["clave"],
                "descripcion_corta": variant["descripcion"], "precio_venta": price,
                "precio_anterior": previous, "descuento": discount,
            })
        if variants:
            variants.sort(key=lambda v: (v["precio_venta"], v["id"]))
            primary = variants[0]
            yield {
                **row, "variantes": variants, "imagen": None, "plazo_envio": None,
                "precio": primary["precio_venta"], "precio_anterior": primary["precio_anterior"],
                "descuento": primary["descuento"],
            }


def price_signature(cards):
    return [
        (p["id"], p["precio"], p["precio_anterior"], p["descuento"], [
            (v["id"], v["precio_venta"], v["precio_anterior"], v["descuento"])
            for v in p["variantes"]
        ])
        for p in cards
    ]


def main():
    rows = build_fixture_store().tables["products"]
    margin = settings()["margen_default"]
    legacy = sorted(filter(None, map(_build_item, rows)), key=lambda item: item["nombre"].lower())
    evaluated = list(evaluate_items(rows, margin))
    # Also cover boundaries where binary float and exact decimal round differently.
    boundaries = [
        ({"precio_distribuidor": 50, "porcentaje_kobber": 15}, (57, None, None)),
        ({"precio_distribuidor": 18500, "porcentaje_kobber": 0, "precio_anterior": 20000}, (18500, 20000, 7)),
    ]
    differences = sum(sql_prices(variant, margin) != expected for variant, expected in boundaries)
    for query in ("", "truper", "alicate"):
        expected = [_list_payload(item) for item in legacy if legacy_matches(item, query)]
        for page in range(1, 5):
            params = {
                "p_q": query, "p_categorias": [], "p_marcas": [], "p_min_price": None,
                "p_max_price": None, "p_en_oferta": False, "p_orden": "nombre",
                "p_page": page, "p_page_size": 1,
            }
            actual = _fixture_catalog_list(evaluated, params)["productos"]
            if price_signature(expected[page - 1:page]) != price_signature(actual):
                print(f"Diferencia: búsqueda={query!r}, página={page}")
                differences += 1
    print(f"{differences} diferencias de precio en 12 páginas y 2 casos de redondeo.")
    return bool(differences)


if __name__ == "__main__":
    raise SystemExit(main())
