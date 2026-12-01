"""
API de la tienda pública.

- Nunca devuelve precio de distribuidor ni acepta un margen por query string.
- Lista paginada y liviana; el detalle trae descripción y atributos.
- Los pedidos se valoran de nuevo en el servidor y se guardan en Supabase.
- El precio publicado ya incluye IVA. El envío se suma aparte; el IVA no.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlparse
from uuid import UUID

import httpx
from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from catalog_search import search_score
from memory_store import MemoryStore
from store_pricing import (
    CAMPOS_TARJETA,
    METODOS_PAGO,
    PASARELAS,
    oferta,
    precio_venta,
    settings,
    totales,
)

router = APIRouter()
log = logging.getLogger("kobber.store")

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_FILTER_TTL = 8 * 60
_CATALOG_MAX_AGE = 180
_WIDTHS = (320, 480, 800, 1200)
_IMAGE_HOST = "www.truper.com"
_IMAGE_PREFIX = "/media/"

_col_cache: dict[tuple[str, str], bool] = {}
_cache_lock = threading.Lock()
_filter_cache = None
_fixture_store = None
_fixture_announced = False

_VARIANT_BASE = (
    "id, product_id, clave, descripcion, precio_distribuidor, porcentaje_kobber, "
    "unidades_caja, estado"
)


def clear_store_cache():
    global _fixture_store, _filter_cache
    _col_cache.clear()
    _fixture_store = None
    with _cache_lock:
        _filter_cache = None


def _fixtures_enabled() -> bool:
    return (
        os.getenv("KOBBER_ENV", "development") == "development"
        and os.getenv("KOBBER_DEV_FIXTURES") == "1"
    )


def _db():
    global _fixture_store, _fixture_announced
    if _fixtures_enabled():
        if _fixture_store is None:
            from dev_fixtures import build_fixture_store
            _fixture_store = build_fixture_store()
            if not _fixture_announced:
                log.warning("Tienda usando catálogo de prueba en memoria (KOBBER_DEV_FIXTURES).")
                _fixture_announced = True
        return _fixture_store
    from database import get_client
    return get_client()


def _has_col(db, table: str, column: str) -> bool:
    key = (table, column)
    if key not in _col_cache:
        try:
            db.table(table).select(column).limit(1).execute()
            _col_cache[key] = True
        except Exception:
            _col_cache[key] = False
            log.info("%s.%s no existe todavía.", table, column)
    return _col_cache[key]


def _variant_cols(db) -> str:
    cols = _VARIANT_BASE
    for col in ("precio_anterior", "descripcion_larga", "codigo"):
        if _has_col(db, "product_variants", col):
            cols += f", {col}"
    return cols


def _product_extra(db) -> str:
    extras = [col for col in ("vendible", "plazo_envio") if _has_col(db, "products", col)]
    return (", " + ", ".join(extras)) if extras else ""


# 'descontinuado' es el valor que acepta product_variants_estado_check.
# 'inactivo' quedó en una versión anterior del script y la base lo rechaza.
_ESTADOS_OCULTOS = {"descontinuado", "inactivo"}


def _filas(value) -> list:
    """PostgREST manda un array. Si llega otra cosa, no tumbes el catálogo."""
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    return []


def _orden_foto(img: dict) -> int:
    try:
        return int(img.get("orden") or 0)
    except (TypeError, ValueError):
        return 0


def _plazo(row: dict) -> str:
    propio = row.get("plazo_envio")
    if isinstance(propio, str) and propio.strip():
        return propio.strip()
    return settings()["plazo_envio"]


def _public_variant(variant: dict, venta: int, anterior, descuento, descripcion, imagenes) -> dict:
    """Campos de variante que sí puede ver la tienda. Sin costo ni inventario."""
    return {
        "id": variant.get("id"),
        "clave": variant.get("clave"),
        "codigo": variant.get("codigo"),
        "descripcion": variant.get("descripcion_larga") or descripcion,
        "descripcion_corta": variant.get("descripcion"),
        "imagenes": imagenes,
        "precio_venta": venta,
        "precio_anterior": anterior,
        "descuento": descuento,
        "unidades_caja": variant.get("unidades_caja"),
    }


def _build_item(row: dict) -> dict | None:
    if not isinstance(row, dict) or row.get("vendible") is False or row.get("estado") == "descartado":
        return None
    fotos = [
        dict(img, url=img.get("thumb_480") or img["url"])
        for img in sorted(_filas(row.get("product_images")), key=_orden_foto)
        if img.get("url")
    ]
    compartidas = [img["url"] for img in fotos if img.get("url") and img.get("variant_id") is None]
    urls = list(dict.fromkeys(compartidas + [img["url"] for img in fotos if img.get("url")]))
    atributos = []
    atributos_variante = {}
    for attr in _filas(row.get("product_attributes")):
        owner = attr.get("variant_id")
        public_attr = {key: attr.get(key) for key in ("nombre", "valor", "unidad")}
        if owner is None:
            atributos.append(public_attr)
        else:
            atributos_variante.setdefault(owner, []).append(public_attr)

    variantes = []
    for variant in _filas(row.get("product_variants")):
        if variant.get("estado") in _ESTADOS_OCULTOS:
            continue
        try:
            venta = precio_venta(variant.get("precio_distribuidor"), variant.get("porcentaje_kobber"))
            anterior, descuento = oferta(venta, variant.get("precio_anterior"))
        except (TypeError, ValueError, OverflowError):
            continue
        if venta is None:
            continue
        variant_id = variant.get("id")
        propias = [
            img["url"] for img in fotos
            if img.get("url") and variant_id is not None and img.get("variant_id") == variant_id
        ]
        public_variant = _public_variant(
            variant, venta, anterior, descuento, row.get("descripcion"), propias + compartidas,
        )
        public_variant["atributos"] = atributos_variante.get(variant_id, [])
        variantes.append(public_variant)
    if not variantes:
        return None

    variantes.sort(key=lambda v: (v["precio_venta"], str(v["id"])))
    primaria = variantes[0]

    return {
        "id": row["id"],
        "nombre": row.get("nombre") or "",
        "descripcion": row.get("descripcion"),
        "marca": row.get("marca"),
        "categoria": row.get("categoria"),
        "categoria_ml": row.get("categoria_ml"),
        "caracteristicas": row.get("caracteristicas") or [],
        "atributos": atributos,
        "variantes": variantes,
        "imagenes": urls,
        "imagen": next(iter(primaria["imagenes"] or urls), None),
        "precio": primaria["precio_venta"],
        "precio_anterior": primaria["precio_anterior"],
        "descuento": primaria["descuento"],
        "disponible": True,
        "plazo_envio": _plazo(row),
    }


def _list_payload(item: dict, matching_variant=None) -> dict:
    return {
        "id": item["id"],
        "nombre": item["nombre"],
        "marca": item["marca"],
        "categoria": item["categoria"],
        "categoria_ml": item["categoria_ml"],
        "precio": item["precio"],
        "precio_anterior": item["precio_anterior"],
        "descuento": item["descuento"],
        "imagen": item["imagen"],
        "disponible": True,
        "plazo_envio": item["plazo_envio"],
        "variante_coincidente": matching_variant,
        "variantes": [
            {
                "id": v["id"],
                "clave": v["clave"],
                "codigo": v["codigo"],
                "descripcion": v["descripcion_corta"],
                "precio_venta": v["precio_venta"],
                "precio_anterior": v["precio_anterior"],
                "descuento": v["descuento"],
            }
            for v in item["variantes"]
        ],
    }


def _detail_payload(item: dict) -> dict:
    payload = _list_payload(item)
    familia = item.get("atributos") or []
    variantes = []
    for variante in item["variantes"]:
        por_nombre = {
            (a["nombre"] or "").strip().casefold(): a
            for a in familia + variante["atributos"]
        }
        variantes.append({**variante, "atributos": list(por_nombre.values())})
    payload.update({
        "descripcion": item.get("descripcion"),
        "caracteristicas": item.get("caracteristicas") or [],
        "atributos": familia,
        "imagenes": item.get("imagenes") or [],
        "variantes": variantes,
    })
    return payload


def _fixture_items(db):
    items = []
    for row in _filas(db.table("products").select("*").execute().data):
        try:
            item = _build_item(row)
        except (KeyError, TypeError, ValueError):
            log.warning("Producto de prueba omitido del catálogo")
            continue
        if item:
            items.append(item)
    return items


def _fixture_catalog_list(items, params):
    rows = [
        item for item in items
        if (not params["p_categorias"] or item["categoria_ml"] in params["p_categorias"])
        and (not params["p_marcas"] or item["marca"] in params["p_marcas"])
        and (params["p_min_price"] is None or item["precio"] >= params["p_min_price"])
        and (params["p_max_price"] is None or item["precio"] <= params["p_max_price"])
        and (not params["p_en_oferta"] or item["descuento"] is not None)
    ]
    scores = {}
    matches = {}
    if params["p_q"]:
        for item in rows:
            scores[item["id"]], matches[item["id"]] = search_score(item, params["p_q"])
        has_fts = any(fts for _, fts, _ in scores.values())
        rows = [
            item for item in rows
            if (score := scores[item["id"]])[0] or score[1] or (not has_fts and score[2] >= 0.5)
        ]

    rows.sort(key=lambda item: (item["nombre"].lower(), item["id"]))
    orden = params["p_orden"]
    if orden in {"precio-asc", "precio-desc"}:
        rows.sort(key=lambda item: item["precio"], reverse=orden == "precio-desc")
    elif orden == "descuento":
        rows.sort(key=lambda item: item["descuento"] or 0, reverse=True)
    elif orden == "relevancia" and scores:
        rows.sort(key=lambda item: scores[item["id"]], reverse=True)
    page, size = params["p_page"], params["p_page_size"]
    start = (page - 1) * size
    return {
        "productos": [_list_payload(item, matches.get(item["id"])) for item in rows[start:start + size]],
        "total": len(rows), "page": page, "page_size": size,
        "pages": (len(rows) + size - 1) // size,
    }


def _catalog_filters(db, margen, fixture_items=None):
    global _filter_cache
    with _cache_lock:
        if _filter_cache:
            cached_db, cached_margen, exp, filters = _filter_cache
            if cached_db is db and cached_margen == margen and time.monotonic() < exp:
                return filters
        if fixture_items is None:
            filters = db.rpc("catalog_filters", {"p_margen_default": margen}).execute().data
        else:
            filters = {
                name: sorted({item[key] for item in fixture_items if isinstance(item[key], str)})
                for name, key in (("categorias", "categoria_ml"), ("marcas", "marca"))
            }
        _filter_cache = (db, margen, time.monotonic() + _FILTER_TTL, filters)
        return filters


def _rpc_card(card, plazo_default):
    # Keep the HTTP allowlist independent of the database function's output.
    fields = (
        "id", "nombre", "marca", "categoria", "categoria_ml", "precio",
        "precio_anterior", "descuento", "imagen",
    )
    variant_fields = ("id", "clave", "descripcion", "precio_venta", "precio_anterior", "descuento")
    return {
        **{key: card[key] for key in fields},
        "disponible": True,
        "plazo_envio": card.get("plazo_envio") or plazo_default,
        "variante_coincidente": card.get("variante_coincidente"),
        "variantes": [
            {**{key: v[key] for key in variant_fields}, "codigo": v.get("codigo")}
            for v in card["variantes"]
        ],
    }


def _cache_header(response: Response):
    response.headers["Cache-Control"] = f"public, max-age={_CATALOG_MAX_AGE}"


@router.get("/productos")
def list_productos(
    response: Response,
    q: str | None = None,
    categoria: list[str] = Query(default=[]),
    marca: list[str] = Query(default=[]),
    min_price: float | None = None,
    max_price: float | None = None,
    en_oferta: bool = False,
    orden: str | None = None,
    page: int = 1,
    page_size: int = 24,
):
    cfg = settings()
    q = (q or "").strip() or None
    if orden not in {"nombre", "precio-asc", "precio-desc", "descuento", "relevancia"}:
        orden = "relevancia" if q else "nombre"
    params = {
        "p_q": q, "p_categorias": categoria, "p_marcas": marca,
        "p_min_price": min_price, "p_max_price": max_price,
        "p_en_oferta": en_oferta, "p_orden": orden,
        "p_page": max(page, 1), "p_page_size": min(max(page_size, 1), 48),
        "p_margen_default": cfg["margen_default"],
    }
    try:
        db = _db()
        if isinstance(db, MemoryStore):
            items = _fixture_items(db)
            payload = _fixture_catalog_list(items, params)
            filters = _catalog_filters(db, cfg["margen_default"], items)
        else:
            payload = db.rpc("catalog_list", params).execute().data
            filters = _catalog_filters(db, cfg["margen_default"])
        result = {key: payload[key] for key in ("total", "page", "page_size", "pages")}
        result.update({key: filters[key] for key in ("categorias", "marcas")})
        result["productos"] = [_rpc_card(card, cfg["plazo_envio"]) for card in payload["productos"]]
    except Exception:
        log.exception("No se pudo leer el catálogo")
        raise HTTPException(status_code=503, detail="No se pudo cargar el catálogo.")
    _cache_header(response)
    return result


@router.get("/productos/{product_id}")
def get_producto(product_id: str, response: Response):
    try:
        db = _db()
        image_columns = "url, orden, variant_id"
        if not isinstance(db, MemoryStore):
            try:
                product_id = str(UUID(product_id))
            except ValueError:
                raise HTTPException(status_code=404, detail="Producto no encontrado")
            image_columns += ", thumb_480"
        select = (
            "id, nombre, descripcion, marca, categoria, categoria_ml, caracteristicas, estado"
            f"{_product_extra(db)}, product_variants({_variant_cols(db)}), "
            f"product_images({image_columns}), product_attributes(nombre, valor, unidad, variant_id)"
        )
        rows = db.table("products").select(select).eq("id", product_id).limit(1).execute().data
        row = next(iter(_filas(rows)), None)
        item = _build_item(row)
    except HTTPException:
        raise
    except Exception:
        log.exception("No se pudo leer el producto")
        raise HTTPException(status_code=503, detail="No se pudo cargar el producto.")
    if not item:
        raise HTTPException(status_code=404, detail="Producto no encontrado")
    _cache_header(response)
    return _detail_payload(item)


@router.get("/pagos")
def listar_pagos():
    cfg = settings()
    return {
        "metodos": [
            {key: value for key, value in metodo.items() if key != "requiere_pasarela" or True}
            for metodo in METODOS_PAGO.values()
        ],
        "iva_incluido": True,
        "iva": cfg["iva"],
        "envio": {
            "costo": cfg["envio"],
            "gratis_desde": cfg["envio_gratis_desde"],
        },
        "pasarela": None,
    }


class ItemIn(BaseModel):
    variant_id: str
    cantidad: int = Field(ge=1, le=99)


class ClienteIn(BaseModel):
    nombre: str = Field(min_length=3, max_length=160)
    email: str = Field(min_length=5, max_length=160)
    telefono: str = Field(min_length=7, max_length=40)


class EnvioIn(BaseModel):
    direccion: str = Field(min_length=4, max_length=240)
    ciudad: str = Field(min_length=2, max_length=80)
    departamento: str = Field(min_length=2, max_length=80)
    codigo_postal: str | None = Field(default=None, max_length=16)
    notas: str | None = Field(default=None, max_length=500)


class FacturaIn(BaseModel):
    mismo_envio: bool = True
    razon_social: str | None = Field(default=None, max_length=160)
    documento: str | None = Field(default=None, max_length=32)
    direccion: str | None = Field(default=None, max_length=240)
    ciudad: str | None = Field(default=None, max_length=80)


class PedidoIn(BaseModel):
    items: list[ItemIn] = Field(min_length=1, max_length=30)
    metodo_pago: str
    cliente: ClienteIn
    envio: EnvioIn
    factura: FacturaIn | None = None
    acepta_terminos: bool = False


def _rechazar_tarjeta(raw: dict):
    encontrados = []

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if str(key).lower() in CAMPOS_TARJETA:
                    encontrados.append(str(key))
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(raw)
    if encontrados:
        raise HTTPException(
            status_code=400,
            detail="No recibimos datos de tarjeta. Elegí contra entrega o transferencia.",
        )


def _public_order(order: dict, items: list[dict]) -> dict:
    metodo = METODOS_PAGO.get(order.get("metodo_pago") or "", {})
    return {
        "numero": order.get("numero"),
        "estado": order.get("estado"),
        "pago_estado": order.get("pago_estado"),
        "metodo_pago": order.get("metodo_pago"),
        "metodo_label": metodo.get("label"),
        "instrucciones": metodo.get("descripcion"),
        "pasarela": order.get("pasarela"),
        "redirect_url": None,
        "correo_enviado": False,
        "created_at": order.get("created_at"),
        "totales": {
            "subtotal": order.get("subtotal"),
            "iva_incluido": order.get("iva_incluido"),
            "envio": order.get("envio"),
            "total": order.get("total"),
            "moneda": order.get("moneda") or "COP",
            "iva_ya_incluido": True,
        },
        "items": [
            {
                "nombre": item.get("nombre"),
                "clave": item.get("clave"),
                "cantidad": item.get("cantidad"),
                "precio_unitario": item.get("precio_unitario"),
                "subtotal": item.get("subtotal"),
            }
            for item in items
        ],
        "mensaje": (
            "Pedido recibido. No enviamos un correo automático: guardá el número de pedido. "
            "Te contactamos al teléfono que dejaste para coordinar el pago y la entrega."
        ),
    }


def _load_variants(db, ids: list[str]) -> list[dict]:
    parent = "nombre, marca, estado"
    if _has_col(db, "products", "vendible"):
        parent += ", vendible"
    cols = _variant_cols(db) + f", products({parent})"
    try:
        return db.table("product_variants").select(cols).in_("id", ids).execute().data or []
    except Exception:
        log.exception("No se pudieron leer las variantes del pedido")
        raise HTTPException(status_code=503, detail="No se pudo valuar el pedido.")


@router.post("/pedidos")
async def crear_pedido(request: Request):
    try:
        raw = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="El pedido no tiene un formato válido.")
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail="El pedido no tiene un formato válido.")
    _rechazar_tarjeta(raw)
    body = PedidoIn.model_validate(raw)

    if not body.acepta_terminos:
        raise HTTPException(status_code=400, detail="Tenés que aceptar los términos y la política de privacidad.")
    if not _EMAIL.match(body.cliente.email.strip()):
        raise HTTPException(status_code=400, detail="El correo no parece válido.")

    metodo = METODOS_PAGO.get(body.metodo_pago)
    if metodo is None:
        raise HTTPException(status_code=400, detail="Ese método de pago no está disponible.")
    if metodo["requiere_pasarela"] and body.metodo_pago not in PASARELAS:
        raise HTTPException(status_code=501, detail="Esa forma de pago todavía no está conectada.")

    factura = body.factura or FacturaIn()
    if not factura.mismo_envio and not (factura.razon_social and factura.documento):
        raise HTTPException(status_code=400, detail="Completá la razón social y el documento de facturación.")

    db = _db()
    ids = [item.variant_id for item in body.items]
    rows = _load_variants(db, ids)
    by_id = {str(row.get("id")): row for row in rows}

    lineas = []
    subtotal = 0
    for item in body.items:
        row = by_id.get(str(item.variant_id))
        if not row or row.get("estado") in _ESTADOS_OCULTOS:
            raise HTTPException(status_code=400, detail="Hay un producto que ya no está disponible.")
        parent = row.get("products") or {}
        if isinstance(parent, list):
            parent = parent[0] if parent else {}
        if parent.get("estado") == "descartado" or parent.get("vendible") is False:
            raise HTTPException(status_code=400, detail="Hay un producto que ya no está disponible.")
        venta = precio_venta(row.get("precio_distribuidor"), row.get("porcentaje_kobber"))
        if venta is None:
            raise HTTPException(status_code=400, detail="Hay un producto sin precio de venta.")
        linea_total = venta * item.cantidad
        subtotal += linea_total
        extra = f" · {row['descripcion']}" if row.get("descripcion") else ""
        lineas.append({
            "variant_id": row.get("id"),
            "product_id": row.get("product_id"),
            "clave": row.get("clave"),
            "nombre": f"{parent.get('nombre') or 'Producto'}{extra}",
            "cantidad": item.cantidad,
            "precio_unitario": venta,
            "subtotal": linea_total,
        })

    montos = totales(subtotal)
    numero = "KOB-" + secrets.token_hex(4).upper()
    pedido = {
        "numero": numero,
        "estado": "recibido",
        "metodo_pago": body.metodo_pago,
        "pago_estado": "pendiente",
        "pasarela": None,
        "pasarela_ref": None,
        "cliente_nombre": body.cliente.nombre.strip(),
        "cliente_email": body.cliente.email.strip().lower(),
        "cliente_telefono": body.cliente.telefono.strip(),
        "envio_direccion": body.envio.direccion.strip(),
        "envio_ciudad": body.envio.ciudad.strip(),
        "envio_departamento": body.envio.departamento.strip(),
        "envio_cp": (body.envio.codigo_postal or "").strip() or None,
        "envio_notas": (body.envio.notas or "").strip() or None,
        "factura_mismo_envio": factura.mismo_envio,
        "factura_razon_social": (factura.razon_social or "").strip() or None,
        "factura_documento": (factura.documento or "").strip() or None,
        "factura_direccion": (factura.direccion or "").strip() or None,
        "factura_ciudad": (factura.ciudad or "").strip() or None,
        "subtotal": montos["subtotal"],
        "iva_incluido": montos["iva_incluido"],
        "envio": montos["envio"],
        "total": montos["total"],
        "moneda": "COP",
    }

    try:
        inserted = db.table("orders").insert(pedido).execute().data or []
    except Exception:
        log.exception("No se pudo guardar el pedido")
        raise HTTPException(
            status_code=503,
            detail="No se pudo guardar el pedido. Si acabás de actualizar la tienda, falta aplicar la migración de pedidos en Supabase.",
        )
    if not inserted:
        raise HTTPException(status_code=503, detail="No se pudo guardar el pedido.")
    saved = inserted[0]
    for linea in lineas:
        linea["order_id"] = saved["id"]
    try:
        db.table("order_items").insert(lineas).execute()
    except Exception:
        log.exception("El pedido %s quedó sin ítems", numero)
        raise HTTPException(status_code=503, detail="No se pudieron guardar los productos del pedido.")

    # Punto de extensión: un adaptador en PASARELAS completa pasarela/redirect
    # después de persistir el pedido. Hoy ningún método lo usa.
    if metodo["requiere_pasarela"]:
        extra = PASARELAS[body.metodo_pago](saved, lineas)
        saved["pasarela"] = extra.get("pasarela")
        saved["pasarela_ref"] = extra.get("pasarela_ref")
        order = _public_order(saved, lineas)
        order["redirect_url"] = extra.get("redirect_url")
        return order

    return _public_order(saved, lineas)


@router.get("/pedidos/{numero}")
def obtener_pedido(numero: str, email: str):
    if not _EMAIL.match(email.strip()):
        raise HTTPException(status_code=400, detail="El correo no parece válido.")
    db = _db()
    try:
        rows = db.table("orders").select("*").eq("numero", numero.strip()).limit(1).execute().data or []
    except Exception:
        log.exception("No se pudo consultar el pedido")
        raise HTTPException(status_code=503, detail="No se pudo consultar el pedido.")
    if not rows or (rows[0].get("cliente_email") or "").lower() != email.strip().lower():
        raise HTTPException(status_code=404, detail="No encontramos un pedido con esos datos.")
    order = rows[0]
    items = db.table("order_items").select("*").eq("order_id", order["id"]).execute().data or []
    return _public_order(order, items)


def _snap_width(width: int) -> int:
    width = int(width or 480)
    for allowed in _WIDTHS:
        if width <= allowed:
            return allowed
    return _WIDTHS[-1]


def _safe_image_url(src: str) -> str:
    parsed = urlparse(src)
    if parsed.scheme != "https" or parsed.hostname != _IMAGE_HOST:
        raise HTTPException(status_code=400, detail="Origen de imagen no permitido.")
    if parsed.port not in (None, 443) or parsed.username or parsed.password:
        raise HTTPException(status_code=400, detail="Origen de imagen no permitido.")
    if not parsed.path.startswith(_IMAGE_PREFIX):
        raise HTTPException(status_code=400, detail="Origen de imagen no permitido.")
    return f"https://{_IMAGE_HOST}{parsed.path}"


def _fetch_upstream(url: str) -> bytes:
    current = url
    headers = {"User-Agent": "KobberTienda/1.0", "Accept": "image/*"}
    with httpx.Client(timeout=15.0, follow_redirects=False) as client:
        for _ in range(3):
            response = client.get(current, headers=headers)
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("location")
                if not location:
                    break
                current = _safe_image_url(location if location.startswith("http") else f"https://{_IMAGE_HOST}{location}")
                continue
            if response.status_code != 200:
                raise HTTPException(status_code=502, detail="No se pudo obtener la imagen.")
            content_type = (response.headers.get("content-type") or "").split(";")[0].strip().lower()
            if not content_type.startswith("image/"):
                raise HTTPException(status_code=502, detail="La respuesta no es una imagen.")
            if len(response.content) > 8 * 1024 * 1024:
                raise HTTPException(status_code=502, detail="La imagen es demasiado grande.")
            return response.content
    raise HTTPException(status_code=502, detail="No se pudo obtener la imagen.")


@router.get("/imagen")
def imagen(src: str, w: int = 480):
    """Redimensiona fotos de truper.com. El navegador cachea el resultado."""
    url = _safe_image_url(src)
    width = _snap_width(w)
    digest = hashlib.sha256(f"{url}|{width}".encode()).hexdigest()
    cache_dir = Path(os.getenv("IMAGE_CACHE_DIR", "/tmp/kobber-image-cache"))
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / f"{digest}.webp"
    if not target.exists():
        from store_thumbnails import thumbnail_webp

        raw = _fetch_upstream(url)
        try:
            target.write_bytes(thumbnail_webp(raw, width))
        except HTTPException:
            raise
        except Exception:
            log.exception("No se pudo procesar %s", url)
            raise HTTPException(status_code=502, detail="No se pudo procesar la imagen.")

    return FileResponse(
        target,
        media_type="image/webp",
        headers={"Cache-Control": "public, max-age=604800"},
    )


def _site_url() -> str:
    return os.getenv("PUBLIC_SITE_URL", "https://kobber-tienda.onrender.com").rstrip("/")


@router.get("/sitemap.xml")
def sitemap():
    base = _site_url()
    paths = [
        "/",
        "/tienda/catalogo",
        "/tienda/ofertas",
        "/tienda/contacto",
        "/tienda/terminos",
        "/tienda/privacidad",
        "/tienda/cookies",
        "/tienda/nosotros",
    ]
    try:
        db = _db()
        if isinstance(db, MemoryStore):
            ids = [item["id"] for item in _fixture_items(db)]
        else:
            ids = db.rpc("catalog_filters", {
                "p_margen_default": settings()["margen_default"], "p_include_ids": True,
            }).execute().data
        paths.extend(f"/tienda/producto/{product_id}" for product_id in ids)
    except Exception:
        log.exception("No se pudo leer el catálogo del sitemap")
    urls = "\n".join(f"  <url><loc>{base}{path}</loc></url>" for path in paths)
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{urls}\n</urlset>\n"
    )
    return Response(content=xml, media_type="application/xml", headers={"Cache-Control": "public, max-age=3600"})
