"""Backfill catalog thumbnails. See README-thumbs.md for commands and environment."""
from __future__ import annotations

import argparse
import hashlib
import logging
import os
from collections import Counter
from urllib.parse import urljoin, urlsplit

import httpx
from storage3.exceptions import StorageApiError
from supabase import create_client

from store_thumbnails import thumbnail_webp

BUCKET = "catalogo-thumbs"
WIDTHS = (320, 480)
MAX_BYTES = 8 * 1024 * 1024
LOG = logging.getLogger("kobber.thumbs")


def image_rows(db, limit):
    remaining = limit
    after = None
    while remaining is None or remaining > 0:
        size = min(200, remaining) if remaining is not None else 200
        query = db.table("product_images").select("id,url,thumb_320,thumb_480")
        if after is not None:
            query = query.gt("id", after)
        rows = query.order("id").limit(size).execute().data
        if not rows:
            return
        yield from rows
        if remaining is not None:
            remaining -= len(rows)
        after = rows[-1]["id"]


def fetch_image(client, url, allowed_hosts):
    for _ in range(4):
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https" or parsed.hostname not in allowed_hosts
            or parsed.port not in (None, 443) or parsed.username is not None
            or parsed.password is not None
        ):
            raise ValueError("Origen HTTPS de imagen no permitido")
        with client.stream("GET", url) as response:
            if response.is_redirect:
                url = urljoin(url, response.headers["location"])
                continue
            response.raise_for_status()
            if not response.headers.get("content-type", "").lower().startswith("image/"):
                raise ValueError("La respuesta no es una imagen")
            data = bytearray()
            for chunk in response.iter_bytes(chunk_size=64 * 1024):
                data.extend(chunk)
                if len(data) > MAX_BYTES:
                    raise ValueError("La imagen supera 8 MiB")
            return bytes(data)
    raise ValueError("La imagen supera el límite de redirecciones")


def thumb_paths(url):
    digest = hashlib.sha256(url.encode()).hexdigest()
    return {width: f"{digest}/{width}.webp" for width in WIDTHS}


def object_exists(bucket, path):
    try:
        return bucket.exists(path)
    except StorageApiError as error:
        if str(error.status) == "404":
            return False
        raise


def backfill(db, fetch, *, dry_run=True, limit=None, force=False):
    bucket = db.storage.from_(BUCKET)
    counts = Counter()
    for row in image_rows(db, limit):
        if not row["url"]:
            counts["omitidas"] += 1
            continue
        try:
            paths = thumb_paths(row["url"])
            urls = {f"thumb_{width}": bucket.get_public_url(path) for width, path in paths.items()}
            if not force and all(row[key] == url for key, url in urls.items()):
                counts["sin_cambios"] += 1
                continue
            if dry_run:
                counts["pendientes"] += 1
                continue

            missing = [width for width, path in paths.items() if force or not object_exists(bucket, path)]
            if missing:
                raw = fetch(row["url"])
                for width in missing:
                    bucket.upload(paths[width], thumbnail_webp(raw, width), {
                        "content-type": "image/webp", "cache-control": "86400", "upsert": "true",
                    })
            # Another process may edit the original while its thumbnails are being generated.
            updated = db.table("product_images").update(urls).eq("id", row["id"]).eq("url", row["url"]).execute()
            counts["actualizadas" if updated.data else "origen_cambiado"] += 1
        except Exception as error:
            counts["errores"] += 1
            # Avoid logging source URLs or connection details.
            LOG.error("Imagen %s: %s", row["id"], type(error).__name__)
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Solo cuenta filas pendientes (por defecto)")
    mode.add_argument("--apply", action="store_true", help="Escribe archivos y URLs en el proyecto configurado")
    parser.add_argument("--limit", type=int, help="Máximo de filas a revisar")
    parser.add_argument("--force", action="store_true", help="Regenera archivos aunque ya existan")
    parser.add_argument("--allow-host", action="append", default=[], help="Hostname HTTPS adicional de origen")
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit debe ser mayor que cero")
    url = os.getenv("SUPABASE_URL")
    service_key = os.getenv("SUPABASE_SERVICE_KEY")
    if not url or not service_key:
        parser.error("Define SUPABASE_URL y SUPABASE_SERVICE_KEY")

    allowed_hosts = {"www.truper.com", "images.unsplash.com", urlsplit(url).hostname}
    allowed_hosts.update(host.lower() for host in args.allow_host)
    db = create_client(url, service_key)
    with httpx.Client(timeout=15, headers={"User-Agent": "KobberTienda/1.0", "Accept": "image/*"}) as client:
        counts = backfill(
            db, lambda source: fetch_image(client, source, allowed_hosts),
            dry_run=not args.apply, limit=args.limit, force=args.force,
        )
    print(" ".join(f"{name}={count}" for name, count in sorted(counts.items())) or "Sin filas.")
    return int(bool(counts["errores"]))


if __name__ == "__main__":
    raise SystemExit(main())
