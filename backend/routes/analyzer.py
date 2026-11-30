import io
import json
import os
import re
import subprocess
import sys
import zipfile
from collections import defaultdict
from typing import Optional

import anthropic
import openpyxl
from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.cell.cell import MergedCell
from openpyxl.utils import column_index_from_string, get_column_letter

from config import ANTHROPIC_API_KEY
from database import get_client

# scripts/ vive fuera de backend/, no está en sys.path por defecto
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../../scripts"))
from ml_chrome import ensure_kobber_chrome  # noqa: E402

router = APIRouter()

# Palabras que ML pone en "Modelo" pero que NO son claves de producto
_INVALID_MODELO = {
    "seleccionar", "escribe o elige un valor", "",
    "truper", "pretul", "lusqtoff", "lüsqtoff", "urrea", "nuevo", "nuevo ",
}


def _extract_codes_from_title(title: str) -> list[str]:
    """
    Extrae posibles códigos del título cuando el campo Modelo no sirve.
    Busca números de 4-6 dígitos (códigos Trupper como 19861)
    y claves alfanuméricas tipo PR-108, MAN-15X.
    """
    nums   = re.findall(r'\b\d{4,6}\b', title)
    claves = re.findall(r'\b[A-Z]{2,6}-[\w/\'"]+\b', title, re.IGNORECASE)
    return [c.lower() for c in nums + claves]


def _find_match(
    row: dict,
    kobber_index: dict,
    bd_variants: dict,
) -> tuple[str | None, dict | None]:
    """
    Intenta encontrar la variante de BD que corresponde a una fila del archivo ML.
    Estrategias en orden:
      1. Por modelo (si no es marca/placeholder)
      2. Por SKU
      3. Partes del modelo (cuando ML combina claves: "A y B")
      4. Códigos extraídos del título (número Trupper embebido)
    Devuelve (clave_matched, bd_info) o (None, None).
    """
    modelo = row.get("modelo", "").strip()
    sku    = row.get("sku",    "").strip()
    titulo = row.get("titulo", "")

    candidatos: list[str] = []

    # 1 y 2: modelo y sku directos (filtrando marcas y placeholders)
    for val in [modelo, sku]:
        val_l = val.lower()
        if val_l and val_l not in _INVALID_MODELO:
            candidatos.append(val_l)

    # 3: modelo compuesto "CLAVE1 y CLAVE2"
    for sep in [" y ", " / ", ",", ";"]:
        if sep in modelo:
            for part in modelo.split(sep):
                part_l = part.strip().lower()
                if part_l and part_l not in _INVALID_MODELO:
                    candidatos.append(part_l)

    # 4: extraer códigos del título como último recurso
    candidatos += _extract_codes_from_title(titulo)

    for c in candidatos:
        if c in kobber_index:
            return c, bd_variants.get(c)
        if c in bd_variants:
            return c, bd_variants[c]

    return None, None

ISSUE_LABELS = {
    "NO_ENCONTRADO":    "No encontrado en BD",
    "SIN_PRECIO":       "Sin precio en ML",
    "PRECIO_DIFERENTE": "Precio muy diferente al de BD",
    "FALTA_EAN":        "BD tiene NC pero ML no tiene EAN",
    "SIN_EAN":          "Sin EAN ni NC en BD",
    "TITULO_LARGO":     "Título supera 60 caracteres",
    "SIN_CODIGO_ML":    "Sin código de catálogo ML (publicación libre)",
    "SIN_STOCK":        "Sin stock",
    "SIN_DESC":         "Sin descripción (BD tiene una)",
    "NO_EN_OUTPUT":     "Variante enviada a ML pero no aparece en el output",
}


def _fotos_str_for_variant(images: list[dict], variant_id: str | None) -> str:
    propias = []
    compartidas = []
    for img in sorted(images or [], key=lambda i: i.get("orden") or 0):
        if not img.get("url"):
            continue
        owner = img.get("variant_id")
        if owner is None:
            compartidas.append(img["url"])
        elif owner == variant_id:
            propias.append(img["url"])
    return ",".join(list(dict.fromkeys(propias + compartidas))[:8])


def _detect_col(headers: list, keywords: list[str]) -> int | None:
    """Devuelve el índice (0-based) de la primera columna cuyo header contenga alguna keyword."""
    for i, h in enumerate(headers):
        h_low = str(h or "").lower()
        if any(k in h_low for k in keywords):
            return i
    return None


def _parse_kobber_file(content: bytes) -> dict:
    """
    Parsea el Excel generado por Kobber.
    Devuelve {clave_lower: {clave, variant_id, nombre, precio_dist, precio_venta}}.
    """
    wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        raise HTTPException(400, "El archivo de Kobber está vacío")

    headers = [str(h or "").lower() for h in rows[0]]
    col_clave   = _detect_col(headers, ["clave", "sku", "modelo"])
    col_vid     = _detect_col(headers, ["variante id", "variant"])
    col_nombre  = _detect_col(headers, ["nombre producto", "nombre"])
    col_pdist   = _detect_col(headers, ["precio distribuidor", "p. dist"])
    col_pventa  = _detect_col(headers, ["precio venta", "p. venta"])

    if col_clave is None:
        raise HTTPException(400, "No se encontró columna de Clave/SKU en el archivo de Kobber")

    index: dict = {}
    for row in rows[1:]:
        clave = str(row[col_clave] or "").strip()
        if not clave:
            continue
        index[clave.lower()] = {
            "clave":       clave,
            "variant_id":  str(row[col_vid] or "")   if col_vid   is not None else "",
            "nombre":      str(row[col_nombre] or "") if col_nombre is not None else "",
            "precio_dist": row[col_pdist]             if col_pdist  is not None else None,
            "precio_venta":row[col_pventa]            if col_pventa is not None else None,
        }
    return index


_ML_FIELD_KEYWORDS: dict[str, list[str]] = {
    "codigo_ml":        ["catálogo ml", "catalogo ml"],
    "titulo":           ["título"],
    "codigo_universal": ["código universal de producto", "codigo universal de producto"],
    "fotos":            ["fotos"],
    "sku":              ["sku"],
    "stock":            ["stock"],
    "precio":           ["precio [$]", "precio"],
    "descripcion":      ["descripción", "descripcion"],
    "condicion":        ["condición", "condicion"],
    "marca":            ["marca"],
    "modelo":           ["modelo"],
    "costo_envio":      ["costo de envío", "costo de envio"],
    "retiro_persona":   ["retiro en persona"],
    "formato_venta":    ["formato de venta"],
    "forma_envio":      ["forma de envío", "forma de envio"],
    "garantia_tipo":    ["tipo de garantía", "tipo de garantia"],
    "garantia_tiempo":  ["tiempo de garantía", "tiempo de garantia"],
}

_PACK_KEYWORDS_RE = re.compile(
    r"\b(kit|set|juego|combo|dueto|d[uú]o|tr[ií]o|paquete|pack|surtido)\b", re.IGNORECASE
)
_PACK_COUNT_RE = re.compile(r"\b(\d+)\s*(pzas?|piezas?|unidades?|pares?)\b", re.IGNORECASE)


def _limpiar_filas(ws, desde: int, hasta: int) -> None:
    """
    Vacía por completo las filas [desde, hasta] (inclusive) de una hoja. La
    plantilla en blanco de ML trae valores "fantasma" (ej. "Nuevo", "Escribe o
    elige un valor") precargados en muchas filas de datos aunque no haya
    producto — hay que borrarlos, no alcanza con no escribir nada encima.
    """
    for row in range(desde, hasta + 1):
        for col in range(1, ws.max_column + 1):
            ws.cell(row, col).value = None


def _coerce_numero(valor):
    """
    Si el valor es puramente numérico (ej. "27", "1.5"), lo devuelve como int/float
    para que Excel lo guarde como celda numérica de verdad — ML valida columnas como
    Largo o Cantidad como tipo decimal/entero y puede rechazarlas si llegan como
    texto. Si trae unidad u otro texto (ej. "27 mm"), se deja tal cual como string.
    """
    s = str(valor).strip()
    if not s:
        return valor
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    s_norm = s.replace(",", ".")
    if re.fullmatch(r"-?\d+\.\d+", s_norm):
        return float(s_norm)
    return valor


def _detectar_formato_venta(nombre: str) -> str:
    """
    Regla de negocio: por defecto se vende por Unidad. Sólo es Pack cuando el
    nombre indica explícitamente un set/kit/combo, o una cantidad >1 (ej. "3
    piezas"). Productos vendidos por peso/kilo (ej. soldadura, tornillos a
    granel) NO son Pack sólo por contener muchas piezas físicas — la unidad de
    venta sigue siendo la bolsa/rollo/kilo, no cada pieza individual.
    """
    if not nombre:
        return "Unidad"
    if _PACK_KEYWORDS_RE.search(nombre):
        return "Pack"
    m = _PACK_COUNT_RE.search(nombre)
    if m and int(m.group(1)) > 1:
        return "Pack"
    return "Unidad"


def _formatear_hoja(ws, header_row: int, last_data_row: int) -> None:
    """
    Limpieza visual final de una hoja ya rellenada:
    - Oculta las filas entre el header y la fila de ejemplo (8) — son texto de
      apoyo de ML (si la columna es obligatoria, descripción de la columna),
      no encabezados ni datos.
    - Borra la fila de ejemplo (8): ya se usó para sacar `default_vals`, no
      aporta nada en el archivo final.
    - Letra tamaño 8 en toda la hoja.
    - Columnas A y B fijas (freeze panes) para que queden siempre visibles al
      desplazarse hacia la derecha; su ancho se sigue ajustando al contenido
      de los productos. El resto de columnas van a ancho fijo 10, con el
      texto ajustado (wrap) para que no se corte.
    """
    for row in range(header_row + 1, 8):
        ws.row_dimensions[row].hidden = True

    ws.delete_rows(8, 1)
    last_data_row -= 1  # todo lo de acá para abajo también se corrió una fila

    for row in ws.iter_rows(min_row=1, max_row=last_data_row, max_col=ws.max_column):
        for cell in row:
            if isinstance(cell, MergedCell):
                continue
            f = cell.font
            cell.font = Font(
                name=f.name, size=8, bold=f.bold, italic=f.italic, color=f.color,
            )

    ws.freeze_panes = "C1"  # A y B siempre visibles al desplazarse a la derecha

    for col_idx in range(1, ws.max_column + 1):
        col_letter = get_column_letter(col_idx)

        if col_idx <= 2:  # A, B: ancho ajustado al contenido de los productos
            max_len = 0
            for row_idx in range(header_row + 1, last_data_row + 1):
                if ws.row_dimensions[row_idx].hidden:
                    continue
                cell = ws.cell(row_idx, col_idx)
                if isinstance(cell, MergedCell) or cell.value in (None, ""):
                    continue
                max_len = max(max_len, len(str(cell.value)))
            ws.column_dimensions[col_letter].width = min(max(max_len + 2, 8), 60)
            continue

        # Resto de columnas: ancho fijo 10, con el texto ajustado para que no
        # se corte con un ancho tan angosto.
        ws.column_dimensions[col_letter].width = 10
        for row_idx in range(1, last_data_row + 1):
            cell = ws.cell(row_idx, col_idx)
            if isinstance(cell, MergedCell):
                continue
            cell.alignment = Alignment(
                wrap_text=True, vertical="center", horizontal=cell.alignment.horizontal,
            )


def _ml_col_map(ws) -> dict[str, int]:
    """
    Detecta la fila de encabezados escaneando filas 2-5 y eligiendo
    la que más coincidencias tenga. Soporta templates antiguos (headers
    en fila 4) y nuevos (fila 3).
    """
    cols, _ = _ml_col_map_with_row(ws)
    return cols


def _ml_col_map_with_row(ws) -> tuple[dict[str, int], int]:
    """Igual que _ml_col_map pero también devuelve la fila de headers detectada."""
    best_map:  dict[str, int] = {}
    best_hits: int = 0
    best_row:  int = 4  # fallback razonable si no se detecta nada

    for row in range(2, 6):
        col_map: dict[str, int] = {}
        for col in range(1, ws.max_column + 1):
            header = str(ws.cell(row, col).value or "").lower().strip()
            if not header:
                continue
            for field, keywords in _ML_FIELD_KEYWORDS.items():
                if field not in col_map and any(kw in header for kw in keywords):
                    col_map[field] = col
                    break
        if len(col_map) > best_hits:
            best_hits = len(col_map)
            best_map  = col_map
            best_row  = row

    return best_map, best_row


_XM_F_RE   = re.compile(r"'([^']+)'!\$?([A-Z]+)\$?(\d+):\$?([A-Z]+)\$?(\d+)")
_SHEET_RE  = re.compile(r'<sheet[^>]*name="([^"]*)"[^>]*r:id="([^"]*)"')
_RELID_RE  = re.compile(r'<Relationship[^>]*Id="([^"]*)"[^>]*Target="([^"]*)"')


def _extract_dropdown_options(ml_bytes: bytes, sheet_name: str) -> dict[int, list[str]]:
    """
    Lee las listas desplegables reales de una hoja de categoría de la plantilla ML.
    openpyxl no soporta la extensión x14:dataValidation que usa ML (ver warning al
    cargar el workbook), así que se parsea el XML crudo del .xlsx directamente.

    Cada columna con dropdown define un <x14:dataValidation type="list"> cuyo
    formula1 apunta a una fila de la hoja oculta "extra info" (ej. "'extra info'!
    $A$2:$B$2") — ahí están los valores válidos reales. Devuelve {columna: [valores]}.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(ml_bytes)) as z:
            workbook_xml = z.read("xl/workbook.xml").decode("utf-8", errors="ignore")
            rels_xml     = z.read("xl/_rels/workbook.xml.rels").decode("utf-8", errors="ignore")

            rid_to_target = dict(_RELID_RE.findall(rels_xml))
            sheet_file = None
            for name, rid in _SHEET_RE.findall(workbook_xml):
                if name == sheet_name:
                    target = rid_to_target.get(rid)
                    if target:
                        sheet_file = "xl/" + target.lstrip("/")
                    break
            if not sheet_file or sheet_file not in z.namelist():
                return {}

            sheet_xml = z.read(sheet_file).decode("utf-8", errors="ignore")
    except Exception as e:
        print(f"[dropdown_options] no se pudo leer el xlsx: {e}")
        return {}

    # Hoja "extra info" — filas de valores válidos referenciadas por los dropdowns
    try:
        wb_extra = openpyxl.load_workbook(io.BytesIO(ml_bytes), data_only=True)
        ws_extra = wb_extra["extra info"] if "extra info" in wb_extra.sheetnames else None
    except Exception:
        ws_extra = None
    if ws_extra is None:
        return {}

    result: dict[int, list[str]] = {}
    blocks = re.findall(r"<x14:dataValidation\b.*?</x14:dataValidation>", sheet_xml, re.DOTALL)

    for block in blocks:
        if 'type="list"' not in block:
            continue
        sqref_m = re.search(r"<xm:sqref>(.*?)</xm:sqref>", block)
        f1_m    = re.search(r"<x14:formula1>(.*?)</x14:formula1>", block, re.DOTALL)
        if not sqref_m or not f1_m:
            continue

        ref_m = _XM_F_RE.search(f1_m.group(1))
        if not ref_m or ref_m.group(1) != "extra info":
            continue
        _, col_a, row_a, col_b, row_b = ref_m.groups()
        if row_a != row_b:
            continue  # sólo soportamos listas en una sola fila (el caso real de ML)

        c1 = column_index_from_string(col_a)
        c2 = column_index_from_string(col_b)
        valores = [
            str(ws_extra.cell(int(row_a), c).value).strip()
            for c in range(c1, c2 + 1)
            if ws_extra.cell(int(row_a), c).value not in (None, "")
        ]
        # Placeholders de ML, no son opciones reales
        _PLACEHOLDERS = {"escribe o elige un valor", "seleccionar"}
        valores = [v for v in valores if v.lower() not in _PLACEHOLDERS]
        if not valores:
            continue

        # sqref puede tener varios rangos separados por espacio ("D9:D16 F9:F16")
        for rango in sqref_m.group(1).split():
            col_letra = re.match(r"([A-Z]+)", rango)
            if col_letra:
                result[column_index_from_string(col_letra.group(1))] = valores

    return result


def _parse_ml_file(content: bytes) -> list[dict]:
    """
    Parsea el Excel generado por ML.
    Detecta columnas dinámicamente desde la fila 4 porque cada categoría
    puede tener un layout diferente. Devuelve filas con datos reales (fila >= 9).
    """
    wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True)
    hojas = [s for s in wb.sheetnames if s.lower() not in ["ayuda", "extra info"]]

    rows_out = []
    for hoja in hojas:
        ws   = wb[hoja]
        cols = _ml_col_map(ws)

        titulo_col = cols.get("titulo")
        if titulo_col is None:
            continue  # hoja sin columna de título reconocible

        def _cell(row_num: int, field: str, default=None):
            c = cols.get(field)
            if c is None:
                return default
            return ws.cell(row_num, c).value

        for row_num in range(9, ws.max_row + 1):
            titulo = str(ws.cell(row_num, titulo_col).value or "").strip()
            if not titulo:
                continue
            rows_out.append({
                "hoja":        hoja,
                "titulo":      titulo,
                "codigo_ml":   str(_cell(row_num, "codigo_ml") or "").strip(),
                "ean":         str(_cell(row_num, "ean")        or "").strip(),
                "sku":         str(_cell(row_num, "sku")        or "").strip(),
                "stock":       _cell(row_num, "stock"),
                "precio":      _cell(row_num, "precio"),
                "descripcion": str(_cell(row_num, "descripcion") or "").strip(),
                "condicion":   str(_cell(row_num, "condicion")   or "").strip(),
                "marca":       str(_cell(row_num, "marca")       or "").strip(),
                "modelo":      str(_cell(row_num, "modelo")      or "").strip(),
            })
    return rows_out


@router.post("/compare")
async def compare(
    kobber_file: UploadFile = File(...),
    ml_file:     UploadFile = File(...),
):
    kobber_bytes = await kobber_file.read()
    ml_bytes     = await ml_file.read()

    try:
        kobber_index = _parse_kobber_file(kobber_bytes)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, f"Error leyendo archivo Kobber: {e}")

    try:
        ml_rows = _parse_ml_file(ml_bytes)
    except Exception as e:
        raise HTTPException(400, f"Error leyendo archivo ML: {e}")

    # Cargar variantes de BD para complementar info
    db = get_client()
    bd_variants: dict = {}   # clave_lower o codigo_lower → info
    for p in db.table("products").select(
        "nombre, descripcion, product_variants(id, clave, codigo, nc, precio_distribuidor, stock)"
    ).execute().data:
        for v in (p.get("product_variants") or []):
            info = {
                "nombre":      p.get("nombre", ""),
                "descripcion": p.get("descripcion", ""),
                "nc":          str(v.get("nc") or "").strip(),
                "precio_dist": v.get("precio_distribuidor"),
                "stock":       v.get("stock"),
            }
            clave  = str(v.get("clave")  or "").strip().lower()
            codigo = str(v.get("codigo") or "").strip().lower()
            if clave:  bd_variants[clave]  = info
            if codigo: bd_variants[codigo] = info

    # Rastrear qué claves del kobber aparecen en el ML output
    claves_en_ml: set = set()
    resultados = []

    for row in ml_rows:
        matched_clave, _ = _find_match(row, kobber_index, bd_variants)

        if matched_clave:
            claves_en_ml.add(matched_clave)

        bd_info = bd_variants.get(matched_clave) if matched_clave else None
        issues  = []

        if not matched_clave:
            issues.append(("NO_ENCONTRADO",
                f'Modelo "{row["modelo"]}" no coincide con ninguna clave de BD'))
        else:
            # Precio — el archivo ML ya lleva precio de venta (con margen aplicado),
            # solo avisamos si está vacío
            precio_ml = row["precio"]
            if precio_ml is None:
                issues.append(("SIN_PRECIO", "Precio no llenado en ML"))

            # EAN / NC
            ean = row["ean"]
            nc_bd = bd_info.get("nc", "") if bd_info else ""
            ean_invalido = not ean or ean.lower() in ("escribe o elige un valor", "")
            if ean_invalido:
                if nc_bd and nc_bd not in ("", "2"):
                    issues.append(("FALTA_EAN", f"BD tiene NC={nc_bd} — agrégalo como EAN"))
                else:
                    issues.append(("SIN_EAN", "Sin EAN en ML ni NC útil en BD"))

            # Título largo
            if len(row["titulo"]) > 60:
                issues.append(("TITULO_LARGO", f"{len(row['titulo'])} chars (máx 60)"))

            # Sin código catálogo ML
            if not row["codigo_ml"]:
                issues.append(("SIN_CODIGO_ML", "Publicación libre"))

            # Sin stock
            if row["stock"] is None:
                issues.append(("SIN_STOCK", "Stock no llenado en ML"))

            # Sin descripción
            if not row["descripcion"]:
                desc_bd = bd_info.get("descripcion", "") if bd_info else ""
                if desc_bd:
                    issues.append(("SIN_DESC", "ML sin descripción — BD tiene una"))

        resultados.append({
            "hoja":        row["hoja"],
            "titulo":      row["titulo"],
            "modelo":      row["modelo"],
            "bd_nombre":   bd_info.get("nombre", "") if bd_info else "",
            "matched":     matched_clave is not None,
            "codigo_ml":   row["codigo_ml"],
            "precio_ml":   row["precio"],
            "precio_bd":   bd_info.get("precio_dist") if bd_info else None,
            "issues":      [{"tipo": t, "mensaje": m} for t, m in issues],
        })

    # Claves enviadas a ML pero que no aparecen en el output
    no_en_output = []
    for clave_l, entry in kobber_index.items():
        if clave_l not in claves_en_ml:
            no_en_output.append({
                "clave":  entry["clave"],
                "nombre": entry["nombre"],
                "issues": [{"tipo": "NO_EN_OUTPUT",
                            "mensaje": "Esta variante fue enviada a ML pero no aparece en el output"}],
            })

    # Resumen
    tipo_cnt: dict = defaultdict(int)
    for r in resultados:
        for iss in r["issues"]:
            tipo_cnt[iss["tipo"]] += 1
    for r in no_en_output:
        tipo_cnt["NO_EN_OUTPUT"] += 1

    total_issues = sum(1 for r in resultados if r["issues"])

    return {
        "resumen": {
            "total_ml":      len(ml_rows),
            "total_kobber":  len(kobber_index),
            "con_problemas": total_issues,
            "sin_problemas": len(resultados) - total_issues,
            "no_en_output":  len(no_en_output),
            "por_tipo":      dict(tipo_cnt),
        },
        "resultados":   resultados,
        "no_en_output": no_en_output,
        "issue_labels": ISSUE_LABELS,
    }


# ── Generador de variaciones de título ────────────────────────────────────────

VARIATION_PROMPT = """\
Eres experto en nomenclatura de productos de ferretería y herramientas para e-commerce \
en Colombia y México (MercadoLibre).

Para cada producto de la lista genera EXACTAMENTE 3 títulos alternativos que:
1. Usen sinónimos o formas distintas de llamar el producto en Colombia/México \
   (ej: "pinzas" → "alicates", "juego" → "kit" o "set", "pistola" → "rociador", \
   "llave" → "llave inglesa" o "ajustable", "cautín" → "soldador de estaño", etc.)
2. Varíen la estructura del título (orden, adjetivos, contexto de uso)
3. Sean términos que los compradores realmente buscarían
4. Terminen SIEMPRE con el código del producto al final (ya incluido en el campo "codigo")
5. Tengan MÁXIMO 60 caracteres cada uno

Productos (JSON):
{productos_json}

Responde ÚNICAMENTE con un JSON array. Cada elemento es un array de 3 strings (los títulos).
Sin explicaciones, sin markdown. Solo el JSON.
Ejemplo de formato: [["título1a COD","título1b COD","título1c COD"],["título2a COD","título2b COD","título2c COD"]]"""


def _generate_variations_batch(client: anthropic.Anthropic, batch: list[dict]) -> list[list[str]]:
    """Llama a Claude para generar 3 variaciones de título por producto en el batch."""
    productos_input = [
        {"titulo": r["titulo"], "marca": r["marca"], "modelo": r["modelo"],
         "hoja": r["hoja"], "codigo": r["modelo"] or r["sku"]}
        for r in batch
    ]
    prompt = VARIATION_PROMPT.format(productos_json=json.dumps(productos_input, ensure_ascii=False))

    msg = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=2000,
        messages=[{"role": "user", "content": prompt}],
    )
    raw = msg.content[0].text.strip()

    # Limpiar posible markdown
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]

    parsed = json.loads(raw)
    # Garantizar que tenemos una lista del mismo largo que el batch
    result = []
    for i, item in enumerate(parsed[:len(batch)]):
        if isinstance(item, list):
            vars3 = [str(v)[:60] for v in item[:3]]
            while len(vars3) < 3:
                vars3.append(batch[i]["titulo"][:60])
            result.append(vars3)
        else:
            result.append([batch[i]["titulo"][:60]] * 3)
    return result


@router.post("/generate-variations")
async def generate_variations(ml_file: UploadFile = File(...)):
    """
    Recibe el archivo ML, genera 3 variaciones de título por fila usando Claude
    y devuelve un Excel con 3× las filas listas para subir a ML.
    """
    ml_bytes = await ml_file.read()
    try:
        ml_rows = _parse_ml_file(ml_bytes)
    except Exception as e:
        raise HTTPException(400, f"Error leyendo archivo ML: {e}")

    if not ml_rows:
        raise HTTPException(400, "No se encontraron productos en el archivo ML")

    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

    # Procesar en batches de 10
    BATCH = 10
    all_variations: list[list[str]] = []
    for i in range(0, len(ml_rows), BATCH):
        batch = ml_rows[i:i + BATCH]
        try:
            vars_batch = _generate_variations_batch(client, batch)
        except Exception:
            # Si Claude falla en un batch, repetir el título original
            vars_batch = [[r["titulo"][:60]] * 3 for r in batch]
        all_variations.extend(vars_batch)

    # ── Construir Excel de salida ──────────────────────────────────────────────
    from datetime import datetime
    from io import BytesIO

    COPPER  = "C8762C"
    WHITE   = "FFFFFF"
    thin    = Side(style="thin", color="D4CEC5")
    border  = Border(left=thin, right=thin, top=thin, bottom=thin)
    h_font  = Font(bold=True, color=WHITE, size=10, name="Calibri")
    d_font  = Font(color="1A1510",         size=10, name="Calibri")
    h_fill  = PatternFill("solid", fgColor=COPPER)
    fills   = [PatternFill(), PatternFill("solid", fgColor="FDF1E4")]
    center  = Alignment(horizontal="center", vertical="center")
    left    = Alignment(horizontal="left",   vertical="center", wrap_text=True)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Variaciones ML"

    headers = [
        ("Título",          50), ("Hoja ML",       22), ("Modelo / Clave", 16),
        ("Marca",           14), ("Precio [$]",     14), ("EAN",            14),
        ("Stock",            8), ("Condición",      10), ("Variación #",     5),
    ]
    ws.row_dimensions[1].height = 22
    for col, (h, w) in enumerate(headers, 1):
        c = ws.cell(1, col, h)
        c.font = h_font; c.fill = h_fill; c.border = border; c.alignment = center
        ws.column_dimensions[c.column_letter].width = w

    row_idx = 2
    for row, variations in zip(ml_rows, all_variations):
        for var_num, titulo in enumerate(variations, 1):
            fill = fills[row_idx % 2]
            data = [
                titulo,
                row["hoja"],
                row["modelo"] or row["sku"],
                row["marca"],
                row["precio"],
                row["ean"] if row["ean"] not in ("", "Escribe o elige un valor") else "",
                row["stock"],
                row.get("condicion") or "Nuevo",
                var_num,
            ]
            ws.row_dimensions[row_idx].height = 16
            for col, val in enumerate(data, 1):
                c = ws.cell(row_idx, col, val)
                c.border = border; c.fill = fill
                c.font = d_font
                c.alignment = center if col in (2, 3, 4, 5, 7, 8, 9) else left
            row_idx += 1

    ws.freeze_panes = "A2"

    buf = BytesIO()
    wb.save(buf); buf.seek(0)

    fname = f"kobber_variaciones_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


# ── Análisis completo + variaciones ───────────────────────────────────────────

@router.post("/full-report")
async def full_report(
    kobber_file: UploadFile = File(...),
    ml_file:     UploadFile = File(...),
):
    """
    Analiza el archivo ML contra la BD Y genera 3 variaciones de título por producto.
    Devuelve un Excel con dos hojas:
      - Resumen: estadísticas globales
      - Detalle: cada producto × 3 variaciones con estado y problemas marcados
    """
    from datetime import datetime
    from io import BytesIO

    kobber_bytes = await kobber_file.read()
    ml_bytes     = await ml_file.read()

    # ── Parsear archivos ───────────────────────────────────────────────────────
    try:
        kobber_index = _parse_kobber_file(kobber_bytes)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, f"Error leyendo archivo Kobber: {e}")

    try:
        ml_rows = _parse_ml_file(ml_bytes)
    except Exception as e:
        raise HTTPException(400, f"Error leyendo archivo ML: {e}")

    # ── Cargar BD ──────────────────────────────────────────────────────────────
    db = get_client()
    bd_variants: dict = {}
    for p in db.table("products").select(
        "nombre, descripcion, product_variants(id, clave, codigo, nc, precio_distribuidor, stock)"
    ).execute().data:
        for v in (p.get("product_variants") or []):
            info = {
                "nombre":      p.get("nombre", ""),
                "descripcion": p.get("descripcion", ""),
                "nc":          str(v.get("nc") or "").strip(),
                "precio_dist": v.get("precio_distribuidor"),
            }
            clave  = str(v.get("clave")  or "").strip().lower()
            codigo = str(v.get("codigo") or "").strip().lower()
            if clave:  bd_variants[clave]  = info
            if codigo: bd_variants[codigo] = info

    # ── Análisis ───────────────────────────────────────────────────────────────
    analyzed = []
    claves_en_ml = set()
    for row in ml_rows:
        matched_clave, bd_info = _find_match(row, kobber_index, bd_variants)
        if matched_clave:
            claves_en_ml.add(matched_clave)

        issues = []
        if not matched_clave:
            issues.append(f"No encontrado en BD (modelo: {row['modelo']})")
        else:
            if row["precio"] is None:
                issues.append("Sin precio en ML")
            ean = row["ean"]
            nc_bd = bd_info.get("nc", "") if bd_info else ""
            ean_invalido = not ean or ean.lower() in ("escribe o elige un valor", "")
            if ean_invalido:
                if nc_bd and nc_bd not in ("", "2"):
                    issues.append(f"BD tiene NC={nc_bd} — falta EAN")
                else:
                    issues.append("Sin EAN ni NC útil en BD")
            if len(row["titulo"]) > 60:
                issues.append(f"Título largo ({len(row['titulo'])} chars)")
            if not row["codigo_ml"]:
                issues.append("Sin código catálogo ML (publicación libre)")
            if row["stock"] is None:
                issues.append("Sin stock")

        analyzed.append({
            "row":      row,
            "bd_info":  bd_info,
            "matched":  matched_clave,
            "issues":   issues,
        })

    no_en_output = [
        {"clave": e["clave"], "nombre": e["nombre"]}
        for clave_l, e in kobber_index.items()
        if clave_l not in claves_en_ml
    ]

    # ── Generar variaciones con Claude ─────────────────────────────────────────
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    BATCH = 10
    all_variations: list[list[str]] = []
    for i in range(0, len(ml_rows), BATCH):
        batch = ml_rows[i:i + BATCH]
        try:
            all_variations.extend(_generate_variations_batch(client, batch))
        except Exception:
            all_variations.extend([[r["titulo"][:60]] * 3 for r in batch])

    # ── Construir Excel ────────────────────────────────────────────────────────
    COPPER = "C8762C"; WHITE = "FFFFFF"
    thin   = Side(style="thin", color="D4CEC5")
    medium = Side(style="medium", color="D4CEC5")
    b_data = Border(left=thin,   right=thin,   top=thin,   bottom=thin)
    b_head = Border(left=medium, right=medium, top=medium, bottom=medium)

    h_font   = Font(bold=True, color=WHITE, size=10, name="Calibri")
    d_font   = Font(color="1A1510",         size=10, name="Calibri")
    ok_fill  = PatternFill("solid", fgColor="E8F5E9")   # verde suave
    warn_fill= PatternFill("solid", fgColor="FFF8E1")   # amarillo suave
    err_fill = PatternFill("solid", fgColor="FFEBEE")   # rojo suave
    alt_ok   = PatternFill("solid", fgColor="D4EDDA")
    alt_warn = PatternFill("solid", fgColor="FFF3CD")
    alt_err  = PatternFill("solid", fgColor="F8D7DA")
    h_fill   = PatternFill("solid", fgColor=COPPER)
    center   = Alignment(horizontal="center", vertical="center")
    left     = Alignment(horizontal="left",   vertical="center", wrap_text=True)

    wb = openpyxl.Workbook()

    # ── Hoja 1: Resumen ────────────────────────────────────────────────────────
    ws_res = wb.active
    ws_res.title = "Resumen"

    total   = len(analyzed)
    con_iss = sum(1 for a in analyzed if a["issues"])
    sin_iss = total - con_iss

    resumen_rows = [
        ("Total filas en ML",        total),
        ("✅ Sin problemas",          sin_iss),
        ("⚠  Con problemas",         con_iss),
        ("👻 No aparecen en output", len(no_en_output)),
    ]
    issue_counts: dict = defaultdict(int)
    for a in analyzed:
        for iss in a["issues"]:
            key = iss.split("(")[0].strip()[:35]
            issue_counts[key] += 1

    ws_res.column_dimensions["A"].width = 38
    ws_res.column_dimensions["B"].width = 12

    ws_res.cell(1, 1, "RESUMEN DEL ANÁLISIS").font = Font(bold=True, size=12, name="Calibri")
    ws_res.cell(1, 1).fill = h_fill
    ws_res.cell(1, 1).font = Font(bold=True, color=WHITE, size=12, name="Calibri")
    ws_res.merge_cells("A1:B1")

    for i, (label, val) in enumerate(resumen_rows, 2):
        ws_res.cell(i, 1, label).font = d_font
        ws_res.cell(i, 2, val).font   = Font(bold=True, size=10, name="Calibri")
        ws_res.cell(i, 2).alignment   = center
        for c in [ws_res.cell(i,1), ws_res.cell(i,2)]:
            c.border = b_data

    ws_res.cell(7, 1, "Problemas encontrados").font = Font(bold=True, size=10, name="Calibri")
    ws_res.cell(7, 1).fill = PatternFill("solid", fgColor="F5F5F5")
    ws_res.merge_cells("A7:B7")

    for i, (label, cnt) in enumerate(sorted(issue_counts.items(), key=lambda x: -x[1]), 8):
        ws_res.cell(i, 1, label).font = d_font
        ws_res.cell(i, 2, cnt).font   = d_font
        ws_res.cell(i, 2).alignment   = center
        for c in [ws_res.cell(i,1), ws_res.cell(i,2)]:
            c.border = b_data

    # ── Hoja 2: Detalle ────────────────────────────────────────────────────────
    ws_det = wb.create_sheet("Detalle")
    det_headers = [
        ("Estado",          10), ("Var #",      6),  ("Título propuesto",  48),
        ("Título original", 48), ("Hoja ML",    20), ("Clave / Modelo",    16),
        ("Nombre en BD",    40), ("Marca",       14), ("Precio ML [$]",     14),
        ("EAN",             15), ("Stock",        8), ("Problemas",         55),
    ]
    ws_det.row_dimensions[1].height = 22
    ws_det.freeze_panes = "A2"

    for col, (h, w) in enumerate(det_headers, 1):
        c = ws_det.cell(1, col, h)
        c.font = h_font; c.fill = h_fill; c.border = b_head; c.alignment = center
        ws_det.column_dimensions[c.column_letter].width = w

    row_idx = 2
    for prod_idx, (entry, variations) in enumerate(zip(analyzed, all_variations)):
        row     = entry["row"]
        bd_info = entry["bd_info"]
        issues  = entry["issues"]

        # Elegir color según gravedad
        is_alt = prod_idx % 2 == 1
        if not issues:
            base_fill = alt_ok   if is_alt else ok_fill
            estado    = "✅ OK"
        elif any("No encontrado" in i or "Sin precio" in i for i in issues):
            base_fill = alt_err  if is_alt else err_fill
            estado    = "🔴 Error"
        else:
            base_fill = alt_warn if is_alt else warn_fill
            estado    = "⚠ Revisar"

        issues_str = " | ".join(issues) if issues else ""
        ean_val    = row["ean"] if row["ean"] not in ("", "Escribe o elige un valor") else ""

        for var_num, titulo in enumerate(variations, 1):
            data = [
                estado if var_num == 1 else "",
                var_num,
                titulo,
                row["titulo"] if var_num == 1 else "",
                row["hoja"]   if var_num == 1 else "",
                (row["modelo"] or row["sku"]) if var_num == 1 else "",
                (bd_info.get("nombre","") if bd_info else "") if var_num == 1 else "",
                row["marca"]  if var_num == 1 else "",
                row["precio"] if var_num == 1 else "",
                ean_val       if var_num == 1 else "",
                row["stock"]  if var_num == 1 else "",
                issues_str    if var_num == 1 else "",
            ]
            ws_det.row_dimensions[row_idx].height = 16
            for col, val in enumerate(data, 1):
                c = ws_det.cell(row_idx, col, val)
                c.border = b_data
                c.fill   = base_fill
                c.font   = d_font
                c.alignment = left if col in (3, 4, 7, 12) else center
            row_idx += 1

    buf = BytesIO()
    wb.save(buf); buf.seek(0)

    fname = f"kobber_analisis_ML_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


# ── Llenar archivo ML con datos de BD ─────────────────────────────────────────
#
# Columnas relevantes en el archivo ML (0-based → 1-based para openpyxl):
#   row[1]  → col 2  (B): Título          — se mantiene del archivo ML
#   row[4]  → col 5  (E): EAN             — se llena con NC de BD
#   row[6]  → col 7  (G): SKU             — se llena con clave de BD
#   row[7]  → col 8  (H): Stock           — se llena con stock de BD
#   row[8]  → col 9  (I): Precio          — se llena con precio_distribuidor de BD
#   row[9]  → col 10 (J): Descripción     — se llena con descripcion de BD
#   row[19] → col 20 (T): Marca           — se llena con marca de BD
#   row[20] → col 21 (U): Modelo          — se llena con clave de BD

@router.post("/generate-from-ml")
async def generate_from_ml(
    ml_file: UploadFile = File(...),
    margen:  float = 0,
):
    """
    Toma el archivo ML como plantilla, busca cada producto en la BD por modelo/SKU
    y llena las celdas (EAN, SKU, stock, precio, descripción, marca) con datos reales.
    Devuelve el mismo archivo con el formato original de ML, listo para subir.
    """
    from datetime import datetime
    from io import BytesIO

    ml_bytes = await ml_file.read()

    # Cargar el workbook preservando formato para modificarlo y devolverlo
    try:
        wb = openpyxl.load_workbook(io.BytesIO(ml_bytes))
    except Exception as e:
        raise HTTPException(400, f"Error leyendo archivo ML: {e}")

    # Cargar variantes de BD indexadas por clave y código
    db = get_client()
    bd_variants: dict = {}

    for p in db.table("products").select(
        "id, nombre, descripcion, marca, "
        "product_variants(id, clave, codigo, nc, precio_distribuidor, stock)"
    ).execute().data:
        for v in (p.get("product_variants") or []):
            info = {
                "descripcion": p.get("descripcion", ""),
                "marca":       p.get("marca", ""),
                "nc":          str(v.get("nc") or "").strip(),
                "precio_dist": v.get("precio_distribuidor"),
                "stock":       v.get("stock") or 0,
                "clave":       str(v.get("clave")  or "").strip(),
            }
            clave  = str(v.get("clave")  or "").strip().lower()
            codigo = str(v.get("codigo") or "").strip().lower()
            if clave:  bd_variants[clave]  = info
            if codigo: bd_variants[codigo] = info

    hojas = [s for s in wb.sheetnames if s.lower() not in ["ayuda", "extra info"]]

    total   = 0
    matches = 0

    for hoja in hojas:
        ws   = wb[hoja]
        cols = _ml_col_map(ws)   # posiciones reales de cada campo en esta hoja

        titulo_col = cols.get("titulo")
        if titulo_col is None:
            continue

        for row_num in range(9, ws.max_row + 1):
            titulo = str(ws.cell(row_num, titulo_col).value or "").strip()
            if not titulo:
                continue

            total += 1

            row_data = {
                "titulo": titulo,
                "modelo": str(ws.cell(row_num, cols["modelo"]).value or "").strip() if "modelo" in cols else "",
                "sku":    str(ws.cell(row_num, cols["sku"]).value    or "").strip() if "sku"    in cols else "",
            }

            _, bd = _find_match(row_data, {}, bd_variants)
            if not bd:
                continue

            matches += 1

            precio = bd["precio_dist"]
            if precio and margen:
                precio = round(precio * (1 + margen / 100), 2)

            # Es producto de catálogo ML si tiene código MCO... en col codigo_ml
            es_catalogo = bool(
                cols.get("codigo_ml") and
                str(ws.cell(row_num, cols["codigo_ml"]).value or "").strip()
            )

            # EAN / NC
            nc = bd["nc"]
            if nc and nc not in ("", "2") and "ean" in cols:
                ws.cell(row_num, cols["ean"]).value = nc

            # SKU / Clave
            if bd["clave"] and "sku" in cols:
                ws.cell(row_num, cols["sku"]).value = bd["clave"]

            # Stock
            if "stock" in cols:
                ws.cell(row_num, cols["stock"]).value = bd["stock"]

            # Para productos libres (sin código ML): también precio, descripción, marca, modelo
            if not es_catalogo:
                if precio is not None and "precio" in cols:
                    ws.cell(row_num, cols["precio"]).value = precio

                if bd["descripcion"] and "descripcion" in cols:
                    ws.cell(row_num, cols["descripcion"]).value = bd["descripcion"]

                if bd["marca"] and "marca" in cols:
                    ws.cell(row_num, cols["marca"]).value = bd["marca"]

                if bd["clave"] and "modelo" in cols:
                    ws.cell(row_num, cols["modelo"]).value = bd["clave"]

    buf = BytesIO()
    wb.save(buf); buf.seek(0)

    fname = f"kobber_ML_listo_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f"attachment; filename={fname}",
            "X-Total":   str(total),
            "X-Matches": str(matches),
        },
    )


# ── Descargar plantilla ML via scraper ────────────────────────────────────────

@router.post("/download-template")
async def download_template(body: dict):
    """
    Recibe una lista de product_ids, obtiene sus categorías ML de la BD y
    ejecuta el scraper para AGREGAR esas categorías en la planilla de ML.

    No descarga el archivo automáticamente: la elección de categoría de ML
    no siempre es la más indicada (ver TOP_LEVEL_EXCLUIDOS en el scraper), así
    que el scraper deja la pestaña abierta en Chrome para que el usuario la
    revise/corrija y descargue manualmente — luego la sube en el paso 3.
    Devuelve un resumen de qué categoría quedó agregada por producto.
    """
    product_ids = body.get("product_ids", [])
    if not product_ids:
        raise HTTPException(400, "Se requieren product_ids")

    db = get_client()
    productos = db.table("products").select("id, nombre, categoria_ml") \
        .in_("id", product_ids).execute().data

    con_categoria = [p for p in productos if p.get("categoria_ml")]
    if not con_categoria:
        raise HTTPException(400, "Los productos seleccionados no tienen categoria_ml asignada")

    nombres_file = "/tmp/ml_productos_seleccionados.txt"
    with open(nombres_file, "w") as f:
        f.write("\n".join(f'{p["categoria_ml"]}\t{p["nombre"]}' for p in con_categoria))

    # Ejecutar el scraper como subprocess
    script = os.path.join(os.path.dirname(__file__), "../../scripts/ml_scrape_template.py")
    script = os.path.abspath(script)
    venv_python = os.path.join(os.path.dirname(__file__), "../../backend/venv/bin/python3")
    venv_python = os.path.abspath(venv_python)

    try:
        result = subprocess.run(
            [venv_python, script, "--file", nombres_file],
            # ML a veces pide una verificación de seguridad manual en la
            # ventana del scraper antes de continuar (ver ml_scrape_template.py)
            capture_output=True, text=True, timeout=300,
            cwd=os.path.dirname(script),
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "El scraper tardó demasiado. Reintenta.")
    except Exception as e:
        raise HTTPException(500, f"Error ejecutando scraper: {e}")

    if result.returncode != 0:
        raise HTTPException(500, f"Error en el scraper:\n{result.stderr[-500:]}")

    # Solo informativo acá — el usuario puede corregir la categoría a mano
    # antes de descargar, así que categoria_ml se sincroniza de verdad en
    # fill-blank-template, con el archivo que efectivamente se sube.
    resumen = []
    plan_path = "/tmp/ml_category_plan.json"
    if os.path.exists(plan_path):
        try:
            with open(plan_path) as f:
                plan = json.load(f)
            for item in plan:
                resumen.append({
                    "producto": item.get("producto"),
                    "categoria_sugerida": item.get("category_name"),
                    "categoria_agregada": item.get("etiqueta_real"),
                })
        except Exception as e:
            print(f"[download_template] no se pudo leer el plan: {e}")

    return {
        "ok": True,
        "message": "Categorías agregadas en ML. Revisa la pestaña de Chrome, corrige si hace falta y descarga manualmente — luego súbela en el paso 3.",
        "resumen": resumen,
    }


# ── Sesión ML (Chrome real, perfil propio de Kobber) ──────────────────────────
#
# Chrome bloquea --remote-debugging-port en el perfil normal del usuario (para
# evitar que procesos externos secuestren sesiones ya logueadas), así que no
# podemos conectarnos al Chrome que el usuario ya tiene abierto. Usamos un
# perfil PROPIO de Kobber lanzado aparte (scripts/ml_chrome.py) y solo nos
# conectamos por CDP — nunca lo lanzamos desde acá. Login con ml_login.py.

ML_KOBBER_CDP_URL = "http://localhost:9223"


@router.get("/ml-session-status")
async def ml_session_status():
    """Verifica si el Chrome de Kobber está corriendo y con sesión ML activa."""
    from playwright.async_api import async_playwright

    async def check():
        async with async_playwright() as p:
            try:
                browser = await p.chromium.connect_over_cdp(ML_KOBBER_CDP_URL)
            except Exception:
                return {"active": False, "reason": "no_session"}
            ctx  = browser.contexts[0] if browser.contexts else await browser.new_context()
            page = await ctx.new_page()
            try:
                await page.goto(
                    "https://www.mercadolibre.com.co/publicar-masivamente/categories",
                    wait_until="domcontentloaded", timeout=20_000,
                )
                url = page.url
            except Exception as e:
                return {"active": False, "reason": str(e)}
            finally:
                await page.close()  # cerrar solo la pestaña que abrimos
            if "login" in url or "registration" in url:
                return {"active": False, "reason": "expired"}
            return {"active": True, "url": url}

    return await check()


@router.post("/ml-login")
async def ml_login():
    """
    Asegura que el Chrome del perfil de Kobber esté corriendo (lo lanza si
    hace falta) y abre una pestaña ahí para que el usuario se loguee a mano —
    equivalente a scripts/ml_login.py pero disparado desde el panel, sin
    terminal. Bloquea hasta 3 minutos esperando a que se llegue a la página
    de categorías.
    """
    import asyncio
    from playwright.async_api import async_playwright

    ML_URL = "https://www.mercadolibre.com.co/publicar-masivamente/categories"

    try:
        await asyncio.to_thread(ensure_kobber_chrome)
    except RuntimeError as e:
        raise HTTPException(500, str(e))

    async with async_playwright() as p:
        try:
            browser = await p.chromium.connect_over_cdp(ML_KOBBER_CDP_URL)
        except Exception as e:
            raise HTTPException(500, f"No se pudo conectar al Chrome de Kobber: {e}")

        ctx  = browser.contexts[0] if browser.contexts else await browser.new_context()
        page = await ctx.new_page()
        try:
            await page.goto(ML_URL)
            await page.wait_for_url("**/publicar-masivamente/categories**", timeout=180_000)
            return {"ok": True, "message": "Sesión guardada correctamente"}
        except Exception as e:
            raise HTTPException(504, f"No se completó el login a tiempo: {e}")
        finally:
            await page.close()  # solo la pestaña — la ventana queda abierta


# Alternativa por terminal: `python3 scripts/ml_login.py` (misma sesión).


# ── Inferencia de atributos faltantes con Claude ──────────────────────────────

ATTR_INFER_PROMPT = """\
Eres experto en ferreteria y herramientas de las marcas Truper, Pretul y FIERO \
para MercadoLibre Colombia. Conoces las especificaciones tecnicas tipicas que \
publica el fabricante para estas lineas de producto.

Para cada producto de la lista, completa TODOS los atributos vacios de la plantilla \
ML que puedas inferir con tu conocimiento tecnico real de la linea — no te limites \
a lo que esta escrito literal en la descripcion, usa lo que sabes de productos \
Truper/Pretul/FIERO reales de esa categoria, esas caracteristicas y esos atributos \
ya conocidos. Devuelve null UNICAMENTE para atributos que genuinamente no apliquen \
a este tipo de producto (ej. "color de mango" en una herramienta sin mango) — no \
por falta de certeza absoluta, una estimacion tecnica razonable es mejor que dejarlo \
vacio.

Algunas columnas tienen una lista de valores permitidos (van junto al nombre de la \
columna abajo). Si una columna tiene lista, tu respuesta para esa columna DEBE ser \
exactamente uno de esos valores, copiado tal cual — no lo traduzcas, no lo abrevies, \
no inventes uno nuevo. Si ninguno describe perfecto el producto, elegi el mas \
cercano en vez de devolver null.

Columnas a completar — cada una con su lista de opciones validas si la tiene, o \
"texto libre" si no:
{attr_specs}

Productos (en el mismo orden en que debes responder):
{products_json}

Responde UNICAMENTE con un JSON array, un objeto por producto, en el mismo orden.
Cada objeto usa como llaves los nombres exactos de las columnas y como valores \
los datos inferidos (string) o null.
Sin markdown, sin explicaciones.
"""


def _fill_attrs_claude(
    ws,
    rows: list[dict],
    attr_cols: dict[str, int],
    client: anthropic.Anthropic,
    attr_options: dict[str, list[str]] | None = None,
) -> None:
    """
    Llena columnas de atributos vacías usando Claude. No sobreescribe celdas con
    valor. `attr_options` (nombre de atributo → lista de valores válidos, extraída
    de los dropdowns reales de la plantilla) restringe la respuesta a esos valores
    cuando existen — evita que Claude invente un string que ML no acepta.
    """
    if not rows or not attr_cols:
        return

    attr_options = attr_options or {}
    attr_names   = list(attr_cols.keys())
    attr_specs   = {
        name: attr_options.get(name) or "texto libre (numero, medida u otro valor breve)"
        for name in attr_names
    }
    # Sets en minúsculas para validar contra la lista real sin problemas de mayúsculas
    valid_lower = {
        name: {v.lower() for v in opts}
        for name, opts in attr_options.items()
    }
    BATCH = 8

    for i in range(0, len(rows), BATCH):
        batch = rows[i : i + BATCH]
        products_input = [
            {
                "nombre":       r["nombre"],
                "marca":        r["marca"],
                "categoria":    r["categoria"],
                "clave":        r.get("clave", ""),
                "descripcion":  r["descripcion"],
                "caracteristicas": r.get("caracteristicas") or [],
                "atributos_ya_conocidos": r.get("atributos_conocidos") or {},
            }
            for r in batch
        ]
        prompt = ATTR_INFER_PROMPT.format(
            attr_specs=json.dumps(attr_specs, ensure_ascii=False),
            products_json=json.dumps(products_input, ensure_ascii=False),
        )

        inferred: list[dict] | None = None
        for intento in range(2):
            try:
                msg = client.messages.create(
                    model="claude-haiku-4-5-20251001",
                    max_tokens=3000,
                    messages=[{"role": "user", "content": prompt}],
                )
                raw = msg.content[0].text.strip()
                if raw.startswith("```"):
                    raw = re.sub(r"```(?:json)?", "", raw).strip().rstrip("`").strip()
                inferred = json.loads(raw)
                break
            except Exception as e:
                print(f"[fill_attrs_claude] batch {i} intento {intento+1}: {e}")

        if inferred is None:
            print(f"[fill_attrs_claude] batch {i}: se perdieron {len(batch)} productos tras reintentar")
            continue

        for row_ctx, attrs in zip(batch, inferred):
            if not isinstance(attrs, dict):
                continue
            for attr_name, value in attrs.items():
                if value is None or str(value).strip().lower() in ("null", "no aplica", ""):
                    continue
                value = str(value).strip()
                # Si la columna tiene lista de valores válidos, exigir que coincida
                opciones = valid_lower.get(attr_name)
                if opciones is not None and value.lower() not in opciones:
                    continue
                col = attr_cols.get(attr_name)
                if col and not ws.cell(row_ctx["row_num"], col).value:
                    ws.cell(row_ctx["row_num"], col).value = _coerce_numero(value)


# ── Rellenar plantilla vacía con productos de BD ──────────────────────────────

@router.post("/fill-blank-template")
async def fill_blank_template(
    ml_file:        UploadFile = File(...),
    margen:         float = 0,
    product_ids:    Optional[str] = Form(None),
    product_stocks: Optional[str] = Form(None),  # JSON {variant_id: stock}
):
    """
    Recibe una plantilla vacía de ML (descargada del scraper).
    Usa categoria_ml de la BD para saber qué productos van en cada hoja.
    Si se pasan product_ids, solo incluye esos productos.
    """
    from datetime import datetime
    from io import BytesIO

    ml_bytes = await ml_file.read()
    try:
        wb = openpyxl.load_workbook(io.BytesIO(ml_bytes))
    except Exception as e:
        raise HTTPException(400, f"Error leyendo archivo: {e}")

    hojas = [s for s in wb.sheetnames if s.lower() not in ["ayuda", "extra info"]]
    if not hojas:
        raise HTTPException(400, "No se encontraron hojas de categorías en el archivo")

    ids_filter = None
    if product_ids:
        try:
            ids_filter = json.loads(product_ids)
        except ValueError:
            ids_filter = [i.strip() for i in product_ids.split(",") if i.strip()]

    stocks_map = {}
    if product_stocks:
        try:
            parsed_stocks = json.loads(product_stocks)
            if isinstance(parsed_stocks, dict):
                stocks_map = parsed_stocks
        except ValueError:
            pass

    db = get_client()
    query = db.table("products").select(
        "id, nombre, descripcion, marca, categoria_ml, caracteristicas, "
        "product_attributes(nombre, valor, unidad, variant_id), "
        "product_variants(id, clave, codigo, descripcion, descripcion_larga, "
        "precio_distribuidor, stock, stock_ml, porcentaje_ml), "
        "product_images(url, orden, variant_id)"
    ).not_.is_("categoria_ml", "null")

    if ids_filter:
        query = query.in_("id", ids_filter)

    productos_bd = query.execute().data
    # Respetar la categoría del scraper para este Excel sin modificar el catálogo.
    plan_path = "/tmp/ml_category_plan.json"
    if os.path.exists(plan_path):
        try:
            with open(plan_path) as f:
                plan = json.load(f)
            categorias = {
                item.get("producto"): item.get("etiqueta_real") or item.get("category_name")
                for item in plan
            }
            for producto in productos_bd:
                categoria = categorias.get(producto["nombre"])
                if categoria in hojas:
                    producto["categoria_ml"] = categoria
        except (OSError, ValueError, AttributeError, TypeError) as e:
            print(f"[fill_blank_template] no se pudo aplicar el plan de categorías: {e}")

    resumen_data = render_ml_variant_template(
        wb, ml_bytes, productos_bd, margen, stocks_map,
        ai_client=anthropic.Anthropic(api_key=ANTHROPIC_API_KEY),
    )

    import base64
    resumen = base64.b64encode(json.dumps(resumen_data, ensure_ascii=False).encode()).decode()
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)

    fname = f"kobber_ML_completo_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition":    f"attachment; filename={fname}",
            "X-Filas":                str(len(resumen_data["publicados"])),
            "X-Hojas":                str(len(resumen_data["hojas"])),
            "X-Publicados":           str(len(resumen_data["publicados"])),
            "X-Faltantes":            str(len(resumen_data["faltantes"])),
            "X-Resumen":              resumen,
            "Access-Control-Expose-Headers": "X-Filas,X-Hojas,X-Publicados,X-Faltantes,X-Resumen",
        },
    )


def _ml_variant_title(nombre: str, variante: dict) -> str:
    nombre = nombre.strip()
    etiqueta = next((
        str(valor).strip() for valor in (
            variante.get("descripcion"), variante.get("clave"), variante.get("codigo"),
        ) if valor and str(valor).strip()
    ), "")
    if not etiqueta or not nombre:
        return (nombre or etiqueta)[:60]
    # Reservar parte del título para la etiqueta cuando el nombre es largo.
    etiqueta_max = max(16, 59 - len(nombre))
    if len(etiqueta) > etiqueta_max:
        limite = etiqueta[:etiqueta_max].rfind(" ")
        etiqueta = etiqueta[:limite if limite > 0 else etiqueta_max].rstrip()
    return f"{nombre[:59 - len(etiqueta)].rstrip()} {etiqueta}"


def render_ml_variant_template(
    wb, ml_bytes: bytes, productos_bd: list[dict], margen: float = 0,
    stocks_map: dict | None = None, *, ai_client=None,
) -> dict:
    """Rellena la plantilla en memoria y devuelve el resumen de filas preparadas."""
    stocks_map = stocks_map or {}
    hojas = [s for s in wb.sheetnames if s.lower() not in ("ayuda", "extra info")]

    # Mapa directo: categoria_ml → lista de productos
    cat_to_products: dict = {}
    for p in productos_bd:
        cat = p.get("categoria_ml")
        if cat:
            cat_to_products.setdefault(cat, []).append(p)

    # ── Detectar columnas de atributos en una hoja ─────────────────────────────
    _SKIP_COLS = {"buybox_formula", "hidden_pictures", "cantidad de caracteres",
                  "cargo por vender", "costo por ofrecer cuotas"}

    def _attr_col_maps(ws, header_row) -> tuple[dict, dict, list]:
        """
        Retorna (attr_cols, unit_cols, native_variant_cols):
          attr_cols: nombre_atributo_lower → col (columna de valor)
          unit_cols: nombre_atributo_lower → col (columna de unidad)
        """
        attr_cols: dict = {}
        unit_cols: dict = {}

        native_variant_cols = []

        for col in range(1, ws.max_column + 1):
            header = str(ws.cell(header_row, col).value or "").strip()
            if not header:
                continue
            header_l = header.lower()
            if any(skip in header_l for skip in _SKIP_COLS):
                continue
            # Columna de unidad: "Unidad de X"
            if header_l.startswith("unidad de "):
                attr_name = header_l[len("unidad de "):].strip()
                unit_cols[attr_name] = col
            # Columna de variante: "Varía por: X"
            elif header_l.startswith("varía por:") or header_l.startswith("varia por:"):
                native_variant_cols.append(col)
            # Columna de atributo normal (no estándar)
            elif not any(kw in header_l for kws in _ML_FIELD_KEYWORDS.values() for kw in kws):
                attr_cols[header_l] = col

        return attr_cols, unit_cols, native_variant_cols

    # ── Detectar faltantes: productos sin hoja coincidente ────────────────────
    hojas_set = set(hojas)
    publicados: list = []   # {nombre, clave, hoja}
    faltantes:  list = []   # {product_id, nombre, clave, categoria_ml, razon}

    for cat, prods in cat_to_products.items():
        if cat not in hojas_set:
            for p in prods:
                for v in (p.get("product_variants") or []):
                    faltantes.append({
                        "product_id":   p["id"],
                        "nombre":       p["nombre"][:60],
                        "clave":        v.get("clave") or v.get("codigo") or "—",
                        "categoria_ml": cat,
                        "razon":        f'Hoja "{cat}" no existe en la plantilla descargada',
                    })

    # ── Rellenar cada hoja ─────────────────────────────────────────────────────
    for hoja in hojas:
        ws = wb[hoja]
        cols, header_row = _ml_col_map_with_row(ws)
        if "titulo" not in cols:
            continue

        attr_cols, unit_cols, native_variant_cols = _attr_col_maps(ws, header_row)
        codigo_col = next((
            cell.column for cell in ws[header_row]
            if str(cell.value or "").strip().lower() in {"código", "codigo", "código interno", "codigo interno"}
        ), None)
        if codigo_col:
            attr_cols = {name: col for name, col in attr_cols.items() if col != codigo_col}

        # Opciones válidas de dropdown (columna → valores) → nombre de atributo → valores
        dropdown_by_col = _extract_dropdown_options(ml_bytes, hoja)
        attr_options = {
            name: dropdown_by_col[col]
            for name, col in attr_cols.items()
            if col in dropdown_by_col
        }
        attr_template_cols = set(attr_cols.values()) | set(unit_cols.values())

        rows_for_inference: list = []   # filas escritas en esta hoja para inferencia Claude

        # Primera fila vacía de datos
        first_empty = max(
            (row for row in range(9, ws.max_row + 1) if ws.cell(row, cols["titulo"]).value),
            default=8,
        ) + 1

        # Copiar valores por defecto de la fila de ejemplo (fila 8)
        default_vals: dict = {}
        for field, col in cols.items():
            v = ws.cell(8, col).value
            if v and field not in ("titulo", "ean", "sku", "stock", "precio", "descripcion"):
                default_vals[col] = v

        productos_hoja = cat_to_products.get(hoja, [])

        for p_idx, p in enumerate(productos_hoja):
            imagenes_producto = p.get("product_images") or []

            # Atributos de familia (variant_id = None)
            familia_attrs = {
                a["nombre"].strip().casefold(): a
                for a in (p.get("product_attributes") or [])
                if a.get("variant_id") is None
            }

            attrs_por_variante = defaultdict(dict)
            for attr in p.get("product_attributes") or []:
                if attr.get("variant_id") is not None:
                    attrs_por_variante[attr["variant_id"]][attr["nombre"].strip().casefold()] = attr

            variantes_p = p.get("product_variants") or []
            for v_idx, v in enumerate(variantes_p):
                clave  = str(v.get("clave") or "").strip()
                codigo = str(v.get("codigo") or "").strip()
                precio = v.get("precio_distribuidor")
                pct_ml = v.get("porcentaje_ml")
                pct_ml = pct_ml if pct_ml is not None else margen
                if precio and pct_ml:
                    precio = round(precio * (1 + pct_ml / 100), 2)

                all_attrs = {**familia_attrs, **attrs_por_variante.get(v.get("id"), {})}
                fotos_str = _fotos_str_for_variant(imagenes_producto, v.get("id"))
                titulo = _ml_variant_title(p.get("nombre") or "", v)
                descripcion = v.get("descripcion_larga") or p.get("descripcion") or ""

                # Valores por defecto de la fila ejemplo
                for col, val in default_vals.items():
                    ws.cell(first_empty, col).value = val

                def w(field, val):
                    if field in cols and val not in (None, ""):
                        ws.cell(first_empty, cols[field]).value = val

                w("titulo",           titulo)
                w("sku",              clave or codigo)
                if codigo_col and codigo:
                    ws.cell(first_empty, codigo_col).value = codigo
                w("modelo",           clave or codigo)
                w("marca",            p.get("marca", ""))
                w("descripcion",      descripcion)
                stock_val = stocks_map.get(str(v.get("id")))
                if stock_val is None and len(variantes_p) == 1:
                    stock_val = stocks_map.get(str(p["id"]), stocks_map.get(p["id"]))
                if stock_val in (None, ""):
                    stock_val = v.get("stock_ml")
                if stock_val is None:
                    stock_val = v.get("stock")
                if stock_val is None:
                    stock_val = 100
                w("stock", int(stock_val))
                w("condicion",        "Nuevo")
                w("formato_venta",    _detectar_formato_venta(p.get("nombre", "")))
                # ML rechaza la fila si se manda cualquier valor que no sea un código
                # real o esta opción exacta — nunca "Otra razón".
                w("codigo_universal", "El producto no tiene código registrado")
                w("costo_envio",      "A cargo del comprador")
                w("forma_envio",      "Mercado Envíos")
                w("garantia_tipo",    "Garantía del vendedor")
                w("garantia_tiempo",  30)
                w("retiro_persona",   "No acepto")
                if precio is not None:
                    w("precio", precio)
                if "fotos" in cols:
                    ws.cell(first_empty, cols["fotos"]).value = fotos_str or None
                for col in native_variant_cols:
                    ws.cell(first_empty, col).value = None
                for col in attr_template_cols:
                    cell = ws.cell(first_empty, col)
                    if isinstance(cell.value, str) and cell.value.strip().lower() in {
                        "seleccionar", "escribe o elige un valor",
                    }:
                        cell.value = None

                # "Cuotas" no es un campo estándar (no está en `cols`, se detecta
                # como atributo dinámico) — regla de negocio: siempre "Cuotas extra",
                # no "Cuotas". Escribirlo acá evita que quede a criterio de Claude.
                if "cuotas" in attr_cols:
                    ws.cell(first_empty, attr_cols["cuotas"]).value = "Cuotas extra"

                # Atributos específicos de la categoría
                for attr_name_l, attr in all_attrs.items():
                    attr_name_l = attr_name_l.replace("_", " ")
                    if attr_name_l == "largo total" and "largo total" not in attr_cols:
                        attr_name_l = "largo"
                    valor = str(attr["valor"]).strip() if attr.get("valor") is not None else ""
                    unidad = str(attr.get("unidad") or "").strip()
                    if not valor:
                        continue
                    target_col = attr_cols.get(attr_name_l)
                    if not target_col:
                        for col_name, col_num in attr_cols.items():
                            if col_name.startswith(attr_name_l + " "):
                                target_col = col_num
                                break
                    if target_col:
                        ws.cell(first_empty, target_col).value = _coerce_numero(valor)
                        unit_col = unit_cols.get(attr_name_l)
                        if not unit_col:
                            unit_col = next((
                                col_num for col_name, col_num in unit_cols.items()
                                if col_name.startswith(attr_name_l + " ")
                            ), None)
                        if unit_col:
                            ws.cell(first_empty, unit_col).value = unidad or None

                atributos_conocidos = {
                    attr.get("nombre", attr_name_l): (
                        f"{attr.get('valor', '')} {attr.get('unidad', '')}".strip()
                    )
                    for attr_name_l, attr in all_attrs.items()
                    if attr.get("valor")
                }
                rows_for_inference.append({
                    "row_num":    first_empty,
                    "nombre":     p.get("nombre", ""),
                    "marca":      p.get("marca", ""),
                    "categoria":  p.get("categoria_ml", ""),
                    "clave":      clave,
                    "descripcion": descripcion,
                    "caracteristicas": p.get("caracteristicas") or [],
                    "atributos_conocidos": atributos_conocidos,
                })
                first_empty += 1

                publicados.append({
                    "nombre": titulo,
                    "clave":  clave or codigo,
                    "hoja":   hoja,
                })

                # Fila en blanco separadora entre CADA variante — vaciarla, la
                # plantilla trae valores fantasma precargados ahí. Cuando además
                # es la última variante del producto (frontera con el siguiente
                # producto) se resalta en amarillo para que la división entre
                # productos se note a simple vista.
                _limpiar_filas(ws, first_empty, first_empty)
                es_frontera_producto = (
                    v_idx == len(variantes_p) - 1 and p_idx < len(productos_hoja) - 1
                )
                if es_frontera_producto:
                    for col in range(1, ws.max_column + 1):
                        ws.cell(first_empty, col).fill = PatternFill("solid", fgColor="FFF9C4")
                first_empty += 1

        # Todo lo que quede después del último producto real de esta hoja también
        # trae valores fantasma de la plantilla — vaciar hasta el final de lo usado
        if ws.max_row >= first_empty:
            _limpiar_filas(ws, first_empty, ws.max_row)

        # Inferir atributos vacíos con Claude para todas las filas de esta hoja
        if ai_client is not None:
            _fill_attrs_claude(ws, rows_for_inference, attr_cols, ai_client, attr_options)

        _formatear_hoja(ws, header_row, first_empty)

    return {"publicados": publicados, "faltantes": faltantes, "hojas": hojas}
