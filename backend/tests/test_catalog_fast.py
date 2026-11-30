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
        card.update(dict.fromkeys(INTERNAL, "private"), plazo_envio=None)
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
        for key in INTERNAL:
            self.assertNotIn(f'"{key}"', response.text)

    def test_detail_uses_one_id_and_prefers_thumb(self):
        self.row["id"] = PRODUCT_ID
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
            self.assertIn("thumb_480", self.db.table.return_value.select.call_args.args[0])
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
