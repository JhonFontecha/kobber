import io
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from routes import analyzer


class MLVariantExportTests(unittest.TestCase):
    def test_export_prepares_one_row_per_variant_with_own_fields_and_fallbacks(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Alicates"
        headers = [
            "Título", "Descripción", "Fotos", "SKU", "Stock", "Precio [$]", "Modelo",
            "Código interno", "Largo", "Unidad de Largo", "Material", "Varía por: Color",
        ]
        for col, header in enumerate(headers, 1):
            sheet.cell(3, col, header)
        sheet.cell(9, 12, "Escribe o elige un valor")
        template = io.BytesIO()
        workbook.save(template)

        family = {
            "id": "familia", "nombre": "Alicates de extensión", "categoria_ml": "Alicates",
            "descripcion": "Descripción de familia",
            "product_variants": [
                {"id": "8", "clave": "PEX-8", "codigo": "017350", "descripcion": '8"',
                 "descripcion_larga": "Detalle 8", "precio_distribuidor": 80, "stock_ml": 0,
                 "stock": 3, "titulos_sugeridos": ["Alternativo 1", "Alternativo 2"]},
                {"id": "10", "clave": "PEX-10", "codigo": "17351", "descripcion": '10"',
                 "descripcion_larga": "Detalle 10", "precio_distribuidor": 100,
                 "porcentaje_ml": 20, "stock_ml": 6},
                {"id": "12", "codigo": "17352", "precio_distribuidor": 120, "stock": 4},
            ],
            "product_images": [
                {"variant_id": None, "url": "https://example.test/shared", "orden": 1},
                {"variant_id": "8", "url": "https://example.test/8", "orden": 2},
                {"variant_id": "10", "url": "https://example.test/10", "orden": 1},
            ],
            "product_attributes": [
                {"variant_id": None, "nombre": "Material", "valor": "Acero"},
                {"variant_id": None, "nombre": "Largo", "valor": "12", "unidad": "pulgadas"},
                {"variant_id": "8", "nombre": "largo", "valor": "8", "unidad": "pulgadas"},
                {"variant_id": "10", "nombre": "LARGO", "valor": "25", "unidad": "cm"},
            ],
        }

        app = FastAPI()
        app.include_router(analyzer.router)
        with (
            patch.object(analyzer, "get_client") as get_client,
            patch.object(analyzer.anthropic, "Anthropic", return_value=None),
            patch.object(analyzer.os.path, "exists", return_value=False),
        ):
            table = get_client.return_value.table.return_value
            query = table.select.return_value.not_.is_.return_value.in_.return_value
            query.execute.return_value.data = [family]
            response = TestClient(app).post(
                "/fill-blank-template?margen=10",
                files={"ml_file": ("plantilla.xlsx", template.getvalue())},
                data={"product_ids": '["familia"]', "product_stocks": '{"familia": 99, "10": 2}'},
            )
            self.assertIn("descripcion_larga", table.select.call_args.args[0])
            table.update.assert_not_called()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["X-Filas"], "3")
        self.assertEqual(response.headers["X-Publicados"], "3")
        result = load_workbook(io.BytesIO(response.content)).active
        self.assertEqual([c.value for c in result[3]], headers)
        rows = [row for row in result.iter_rows(min_row=8, values_only=True) if row[0]]
        shared = "https://example.test/shared"
        self.assertEqual(rows, [
            ('Alicates de extensión 8"', "Detalle 8", f"https://example.test/8,{shared}",
             "PEX-8", 0, 88, "PEX-8", "017350", 8, "pulgadas", "Acero", None),
            ('Alicates de extensión 10"', "Detalle 10", f"https://example.test/10,{shared}",
             "PEX-10", 2, 120, "PEX-10", "17351", 25, "cm", "Acero", None),
            ("Alicates de extensión 17352", "Descripción de familia", shared,
             "17352", 4, 132, "17352", "17352", 12, "pulgadas", "Acero", None),
        ])

    def test_long_family_name_leaves_room_for_the_variant(self):
        nombre = "Alicates articulados de extensión para trabajos industriales de precisión"
        titulo = analyzer._ml_variant_title(nombre, {"descripcion": '12"'})
        self.assertLessEqual(len(titulo), 60)
        self.assertTrue(titulo.endswith(' 12"'))
