"""Exercise the thumbnail backfill without a Supabase project or image server."""
import unittest
from io import BytesIO
from unittest.mock import Mock

from PIL import Image

from generar_thumbs_catalogo import BUCKET, backfill, thumb_paths


class CatalogThumbTests(unittest.TestCase):
    def setUp(self):
        self.db = Mock()
        self.bucket = self.db.storage.from_.return_value
        self.db.storage.from_.return_value.get_public_url.side_effect = lambda path: f"https://storage.example/{path}"
        table = self.db.table.return_value
        self.rows = table.select.return_value.order.return_value.limit.return_value.execute.return_value
        self.write = table.update
        self.write.return_value.eq.return_value.eq.return_value.execute.return_value.data = [{"id": "image-id"}]
        self.url = "https://www.truper.com/media/original.png"
        self.row = {"id": "image-id", "url": self.url, "thumb_320": None, "thumb_480": None}
        self.rows.data = [self.row]
        raw = BytesIO()
        Image.new("RGBA", (640, 320), (0, 0, 0, 128)).save(raw, "PNG")
        self.fetch = Mock(return_value=raw.getvalue())

    def test_default_dry_run_and_idempotency(self):
        self.assertEqual(backfill(self.db, self.fetch, limit=1), {"pendientes": 1})
        self.write.assert_not_called()
        self.fetch.assert_not_called()
        self.bucket.upload.assert_not_called()
        self.bucket.exists.assert_not_called()
        self.row.update({f"thumb_{width}": f"https://storage.example/{path}" for width, path in thumb_paths(self.url).items()})
        self.assertEqual(backfill(self.db, self.fetch, limit=1, dry_run=False), {"sin_cambios": 1})
        self.bucket.upload.assert_not_called()
        self.write.assert_not_called()

    def test_backfill_reuses_objects_and_updates_the_same_source_only(self):
        paths = thumb_paths(self.url)
        self.bucket.exists.side_effect = lambda path: path == paths[320]
        self.assertEqual(backfill(self.db, self.fetch, limit=1, dry_run=False), {"actualizadas": 1})
        self.db.storage.from_.assert_called_once_with(BUCKET)
        self.fetch.assert_called_once_with(self.url)
        self.bucket.upload.assert_called_once()
        path, webp, options = self.bucket.upload.call_args.args
        self.assertEqual(path, paths[480])
        self.assertEqual(options["content-type"], "image/webp")
        with Image.open(BytesIO(webp)) as photo:
            self.assertEqual((photo.format, photo.mode, photo.size), ("WEBP", "RGB", (480, 240)))
        self.write.assert_called_once_with({f"thumb_{w}": f"https://storage.example/{p}" for w, p in paths.items()})
        self.write.return_value.eq.assert_called_once_with("id", self.row["id"])
        self.write.return_value.eq.return_value.eq.assert_called_once_with("url", self.url)

    def test_force_regenerates_both_sizes(self):
        self.assertEqual(backfill(self.db, self.fetch, limit=1, dry_run=False, force=True), {"actualizadas": 1})
        self.bucket.exists.assert_not_called()
        self.assertEqual(self.bucket.upload.call_count, 2)
