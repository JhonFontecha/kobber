"""Check the public catalog path with mocked Supabase and local fixtures."""
import os
import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from dev_fixtures import build_fixture_store
from routes import store

PRODUCT_ID = "a2b20e1c-2c21-4c87-987c-a615a62fe2ad"
INTERNAL = ("precio_distribuidor", "porcentaje_kobber", "porcentaje_ml", "nc", "stock", "stock_ml", "stock_full")


class CatalogFastTests(unittest.TestCase):
    def setUp(self):
        store.clear_store_cache()
        self.addCleanup(store.clear_store_cache)
        app = FastAPI()
        app.include_router(store.router)
        self.client = TestClient(app)
        self.db = Mock()
        patcher = patch.object(store, "_db", return_value=self.db)
        self.get_db = patcher.start()
        self.addCleanup(patcher.stop)
        self.row = build_fixture_store().tables["products"][0]

    def test_list_forwards_filters_pagination_search_and_server_margin(self):
        card = store._list_payload(store._build_item(self.row))
        variant_id = card["variantes"][0]["id"]
        card.update(dict.fromkeys(INTERNAL, "private"), plazo_envio=None, variante_coincidente=variant_id)
        card["variantes"][0]["codigo"] = 44232
        card["variantes"][0].update(dict.fromkeys(INTERNAL, "private"))
        listing = Mock()
        listing.execute.return_value.data = {
            "productos": [card], "total": 49, "page": 2, "page_size": 48, "pages": 2,
        }
        filters = Mock()
        filters.execute.return_value.data = {"categorias": ["Manual"], "marcas": ["Truper"]}
        self.db.rpc.side_effect = lambda name, params: {
            "catalog_list": listing, "catalog_filters": filters,
        }[name]
        params = [
            ("q", "martilo"), ("categoria", "Manual"), ("categoria", "Otro"), ("marca", "Truper"),
            ("min_price", "100"), ("max_price", "20000"), ("en_oferta", "true"),
            ("page", "2"), ("page_size", "200"), ("margen", "-50"),
        ]
        with patch.dict(os.environ, {"KOBBER_MARGEN_DEFAULT": "35", "KOBBER_PLAZO_ENVIO": "Envío de prueba"}):
            response = self.client.get("/productos", params=params)
            self.assertEqual(self.client.get("/productos", params=params).status_code, 200)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "public, max-age=180")
        self.db.table.assert_not_called()
        self.assertEqual(self.db.rpc.call_count, 3)
        self.db.rpc.assert_any_call("catalog_filters", {"p_margen_default": 35})
        self.db.rpc.assert_any_call("catalog_list", {
            "p_q": "martilo", "p_categorias": ["Manual", "Otro"], "p_marcas": ["Truper"],
            "p_min_price": 100, "p_max_price": 20000, "p_en_oferta": True, "p_orden": "relevancia",
            "p_page": 2, "p_page_size": 48, "p_margen_default": 35,
        })
        body = response.json()
        self.assertEqual(set(body), {"productos", "total", "page", "page_size", "pages", "categorias", "marcas"})
        self.assertEqual((body["total"], body["page"], body["pages"], body["page_size"]), (49, 2, 2, 48))
        self.assertEqual(body["productos"][0]["plazo_envio"], "Envío de prueba")
        self.assertEqual(body["productos"][0]["variante_coincidente"], variant_id)
        self.assertEqual(body["productos"][0]["variantes"][0]["codigo"], 44232)
        for key in INTERNAL:
            self.assertNotIn(f'"{key}"', response.text)

    def test_detail_uses_one_id_and_prefers_thumb(self):
        self.row["id"] = PRODUCT_ID
        self.row["product_variants"][0]["codigo"] = 44232
        self.row["product_images"][0]["thumb_480"] = "https://storage.example/thumb.webp"
        self.row["product_attributes"].append({"nombre": "Oculto", "variant_id": "internal"})
        query = self.db.table.return_value.select.return_value
        query.eq.return_value.limit.return_value.execute.return_value.data = [self.row]
        with patch.object(store, "_has_col", return_value=True):
            response = self.client.get(f"/productos/{PRODUCT_ID}")
            self.assertEqual(response.status_code, 200, response.text)
            self.db.table.assert_called_once_with("products")
            query.eq.assert_called_once_with("id", PRODUCT_ID)
            query.eq.return_value.limit.assert_called_once_with(1)
            columns = self.db.table.return_value.select.call_args.args[0]
            self.assertIn("thumb_480", columns)
            self.assertIn("codigo", columns)
            self.assertEqual(response.json()["variantes"][0]["codigo"], 44232)
            self.assertEqual(response.headers["cache-control"], "public, max-age=180")
            self.assertEqual(response.json()["imagen"], "https://storage.example/thumb.webp")
            self.assertEqual(response.json()["variantes"][0]["imagenes"], ["https://storage.example/thumb.webp"])
            self.assertNotIn("Oculto", response.text)
            for key in INTERNAL:
                self.assertNotIn(f'"{key}"', response.text)
            for hidden in ({"vendible": False}, {"estado": "descartado"}, {"product_variants": []}):
                query.eq.return_value.limit.return_value.execute.return_value.data = [{**self.row, **hidden}]
                self.assertEqual(self.client.get(f"/productos/{PRODUCT_ID}").status_code, 404)
        self.db.rpc.assert_not_called()

    def test_fixture_search_excludes_description_only_hits_and_finds_typo(self):
        fixture = build_fixture_store()
        self.get_db.return_value = fixture
        self.row.update(id="martillo", nombre="Martíllo de acero")
        fixture.tables["products"].append(self.row)
        false_positives = (
            ("Alicate", "Tenaza, martillo", "Alicate de presión"),
            ("Combo rotomartillo", "Incluye rotomartillo", "Combo de herramientas"),
            ("Juego de destornilladores", "Destornilladores de impacto", "Para golpe de martillo"),
            ("Broca SDS", "Para perforadoras rotomartillo", "Broca para concreto"),
        )
        for index, (name, description, variant_description) in enumerate(false_positives):
            fixture.tables["products"].append({
                **self.row,
                "id": f"ficha-{index}",
                "nombre": name,
                "descripcion": description,
                "categoria_ml": "Solo ficha",
                "product_variants": [{
                    **self.row["product_variants"][0],
                    "clave": f"FP-{index}",
                    "descripcion": variant_description,
                    "descripcion_larga": "Martillo de acero",
                }],
            })

        for query in ("martillo", "martilo"):
            with self.subTest(query=query):
                results = self.client.get("/productos", params={"q": query}).json()["productos"]
                self.assertEqual([row["id"] for row in results], ["martillo"])
                results = self.client.get(
                    "/productos", params={"q": query, "categoria": "Solo ficha"},
                ).json()["productos"]
                self.assertEqual(results, [])

        alicate = fixture.tables["products"][1]
        alicate["marca"] = "Martillo"
        results = self.client.get("/productos", params={"q": "martillo"}).json()["productos"]
        self.assertEqual([row["id"] for row in results], ["martillo", "prod-oferta"])
        results = self.client.get("/productos", params={"q": "martillo", "orden": "nombre"}).json()["productos"]
        self.assertEqual([row["id"] for row in results], ["prod-oferta", "martillo"])

    def test_fixture_description_boosts_an_existing_match(self):
        fixture = build_fixture_store()
        self.get_db.return_value = fixture
        first, second = fixture.tables["products"][:2]
        first.update(nombre="Martillo A", descripcion="Mango de acero")
        second.update(nombre="Martillo B", descripcion="Martillo con mango de madera")
        results = self.client.get("/productos", params={"q": "martillo"}).json()["productos"]
        self.assertEqual([row["id"] for row in results], [second["id"], first["id"]])

        results = self.client.get("/productos", params={"q": "martillo madera"}).json()["productos"]
        self.assertEqual(results, [])

    def test_fixture_search_by_code_or_sku_selects_visible_non_primary_variant(self):
        fixture = build_fixture_store()
        self.get_db.return_value = fixture
        product = fixture.tables["products"][0]
        primary = product["product_variants"][0]
        primary["codigo"] = 11110
        product["product_variants"].extend([
            {**primary, "id": "var-secundaria", "codigo": 44232, "clave": "BAV-1/4", "precio_distribuidor": 12000},
            {**primary, "id": "var-oculta", "codigo": 17350, "clave": "PEX-8", "estado": "inactivo"},
            {**primary, "id": "var-sin-precio", "codigo": 17351, "clave": "PEX-9", "precio_distribuidor": None},
        ])

        for query in ("44232", "442", "232", "BAV-1/4", "bav-1/4", "bav-", "1/4"):
            with self.subTest(query=query):
                results = self.client.get("/productos", params={"q": query}).json()["productos"]
                self.assertEqual([row["id"] for row in results], [product["id"]])
                self.assertEqual(results[0]["variante_coincidente"], "var-secundaria")
                self.assertEqual([v["codigo"] for v in results[0]["variantes"]], [11110, 44232])

        for query in ("2", "17350", "17351", "PEX-8", "PEX-9"):
            with self.subTest(query=query):
                self.assertEqual(self.client.get("/productos", params={"q": query}).json()["productos"], [])

        for query in ("bav-%", "bav-_"):
            with self.subTest(query=query):
                results = self.client.get("/productos", params={"q": query}).json()["productos"]
                self.assertTrue(all(row["variante_coincidente"] is None for row in results))

    def test_fixture_identifier_ranking_respects_filters_and_explicit_sort(self):
        fixture = build_fixture_store()
        self.get_db.return_value = fixture
        exact, prefix, contains = fixture.tables["products"]
        exact["product_variants"][0].update(clave="AB-4", codigo=44232)
        prefix["product_variants"][0].update(clave="AB-40", codigo=442320)
        original = contains["product_variants"][0]
        original.update(clave="XAB-4", codigo=1442320)
        contains["product_variants"].append({**original, "id": "var-a", "precio_distribuidor": 12000})

        for query in ("ab-4", "44232"):
            with self.subTest(query=query):
                results = self.client.get("/productos", params={"q": query}).json()["productos"]
                self.assertEqual([row["id"] for row in results], [exact["id"], prefix["id"], contains["id"]])
                self.assertEqual(results[-1]["variante_coincidente"], "var-a")
                results = self.client.get("/productos", params={"q": query, "orden": "precio-asc"}).json()["productos"]
                self.assertEqual([row["id"] for row in results], [contains["id"], exact["id"], prefix["id"]])
                results = self.client.get(
                    "/productos", params={"q": query, "categoria": prefix["categoria_ml"]},
                ).json()["productos"]
                self.assertEqual([row["id"] for row in results], [prefix["id"]])

    def test_fixture_partial_sku_keeps_text_and_typo_matches(self):
        fixture = build_fixture_store()
        self.get_db.return_value = fixture
        text_match, sku_match = fixture.tables["products"][:2]
        text_match["nombre"] = "Martillo de acero"
        sku_match["product_variants"][0]["clave"] = "XMARTILOMARTILLOX"

        for query in ("martillo", "martilo"):
            with self.subTest(query=query):
                results = self.client.get("/productos", params={"q": query}).json()["productos"]
                self.assertEqual([row["id"] for row in results], [sku_match["id"], text_match["id"]])
                self.assertIsNone(results[1]["variante_coincidente"])
