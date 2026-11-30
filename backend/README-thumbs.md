# Job de miniaturas del catálogo

Usa Python 3.14 y un proyecto Supabase de pruebas con la migración
`20261130200000_catalog_list_search_thumbs.sql` aplicada. Desde la raíz del
repositorio, instala las dependencias del job y carga en el entorno la URL y la
service key de ese proyecto.

```sh
python3.14 -m venv /tmp/kobber-thumbs-venv
/tmp/kobber-thumbs-venv/bin/python -m pip install 'supabase==2.30.0' 'httpx==0.28.1' 'Pillow==12.3.0'
export SUPABASE_URL='https://<proyecto-de-pruebas>.supabase.co'
# Carga SUPABASE_SERVICE_KEY desde tu gestor de secretos.
/tmp/kobber-thumbs-venv/bin/python backend/generar_thumbs_catalogo.py --dry-run --limit 20
/tmp/kobber-thumbs-venv/bin/python backend/generar_thumbs_catalogo.py --apply --limit 20
/tmp/kobber-thumbs-venv/bin/python backend/generar_thumbs_catalogo.py --apply
```

Por defecto el job revisa las filas y cuenta las pendientes. `--apply` genera
WebP de 320 y 480 px, reutiliza los objetos existentes de `catalogo-thumbs` y
actualiza `thumb_320` y `thumb_480`. El límite cuenta filas revisadas, incluidas
las ya completas. Usa `--apply --force` si el servidor de origen cambió el
archivo bajo la misma URL. Si cambia la URL de la fila, la base limpia las
miniaturas anteriores.

Los orígenes HTTPS permitidos por defecto son `www.truper.com`,
`images.unsplash.com` y el host de `SUPABASE_URL`. Para otras fotos manuales,
indica cada host de confianza con `--allow-host imagenes.example.com`. El
mismo límite se aplica a las redirecciones. El job indica las filas con errores,
continúa con las demás y termina con código 1 si alguna falló.
