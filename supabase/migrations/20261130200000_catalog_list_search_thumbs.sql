create schema if not exists extensions;
create extension if not exists unaccent with schema extensions;
create extension if not exists pg_trgm with schema extensions;

create function public.f_unaccent(text)
returns text language sql immutable parallel safe strict
set search_path = pg_catalog
as $$
  select extensions.unaccent('extensions.unaccent'::regdictionary, $1)
$$;

-- Numeric is the canonical amount. Preserve the existing Python/checkout result
-- when binary float arithmetic lands on the other side of a half-unit boundary.
create function public.catalog_cop(amount numeric, python_amount double precision)
returns numeric language sql immutable parallel safe strict
as $$
  select case when round(amount)::double precision = floor(python_amount + 0.5)
    then round(amount)
    else floor(python_amount + 0.5)::numeric
  end
$$;

create function public.catalog_precio_venta(base numeric, margen numeric, margen_default numeric default 30)
returns numeric language sql immutable parallel safe
as $$
  select case when base > 0 and base < 'Infinity'::numeric and abs(rate) < 'Infinity'::numeric
    then public.catalog_cop(base * (1 + rate / 100),
      base::double precision * (1 + rate::double precision / 100))
  end
  from (select coalesce(margen, margen_default) as rate) rates
$$;

create function public.catalog_oferta(precio numeric, anterior numeric)
returns table (precio_anterior numeric, descuento numeric)
language sql immutable parallel safe
as $$
  select case when d > 0 then a end, case when d > 0 then d end
  from (select case when anterior > 0 and anterior < 'Infinity'::numeric
    then public.catalog_cop(anterior, anterior::double precision) end as a) rounded
  cross join lateral (
    select case when a > precio and a > 0 then public.catalog_cop(
      (a - precio) * 100 / a,
      (1 - precio::double precision / a::double precision) * 100
    ) end as d
  ) offer
$$;

create function public.catalog_product_vector(nombre text, marca text, categoria text, categoria_ml text)
returns tsvector language sql immutable parallel safe
as $$
  select setweight(to_tsvector('spanish', public.f_unaccent(coalesce(nombre, ''))), 'A')
    || setweight(to_tsvector('spanish', public.f_unaccent(
      coalesce(marca, '') || ' ' || coalesce(categoria, '') || ' ' || coalesce(categoria_ml, '')
    )), 'B')
$$;

create function public.catalog_variant_vector(clave text)
returns tsvector language sql immutable parallel safe
as $$
  select setweight(to_tsvector('spanish', public.f_unaccent(coalesce(clave, ''))), 'A')
$$;

create index products_catalog_visible_idx on public.products (id)
  where vendible is not false and estado is distinct from 'descartado';
create index products_catalog_category_idx on public.products (categoria_ml);
create index products_catalog_fts_idx on public.products using gin
  (public.catalog_product_vector(nombre, marca, categoria, categoria_ml));
create index product_variants_catalog_fts_idx on public.product_variants using gin
  (public.catalog_variant_vector(clave));
create index products_catalog_name_trgm_idx on public.products using gin
  (public.f_unaccent(nombre) extensions.gin_trgm_ops);
create index product_variants_catalog_key_trgm_idx on public.product_variants using gin
  (public.f_unaccent(clave) extensions.gin_trgm_ops);
create index product_images_catalog_product_order_idx on public.product_images (product_id, orden);

alter table public.product_images
  add column thumb_320 text,
  add column thumb_480 text;

create function public.catalog_reset_thumbs()
returns trigger language plpgsql
set search_path = pg_catalog
as $$
begin
  new.thumb_320 := null;
  new.thumb_480 := null;
  return new;
end
$$;

create trigger catalog_reset_thumbs before update of url on public.product_images
for each row when (old.url is distinct from new.url)
execute function public.catalog_reset_thumbs();

insert into storage.buckets (id, name, public)
values ('catalogo-thumbs', 'catalogo-thumbs', true)
on conflict (id) do update set public = true;

create policy catalog_thumbs_read on storage.objects for select to public
  using (bucket_id = 'catalogo-thumbs');
-- A restrictive policy also protects this bucket from broader write policies.
create policy catalog_thumbs_insert_guard on storage.objects as restrictive for insert to public
  with check (bucket_id <> 'catalogo-thumbs' or current_user = 'service_role');
create policy catalog_thumbs_update_guard on storage.objects as restrictive for update to public
  using (bucket_id <> 'catalogo-thumbs' or current_user = 'service_role')
  with check (bucket_id <> 'catalogo-thumbs' or current_user = 'service_role');
create policy catalog_thumbs_delete_guard on storage.objects as restrictive for delete to public
  using (bucket_id <> 'catalogo-thumbs' or current_user = 'service_role');

create function public.catalog_list(
  p_q text default null,
  p_categorias text[] default null,
  p_marcas text[] default null,
  p_min_price numeric default null,
  p_max_price numeric default null,
  p_en_oferta boolean default false,
  p_orden text default null,
  p_page int default 1,
  p_page_size int default 24,
  p_margen_default numeric default 30
) returns jsonb
language sql stable security definer
set search_path = public, extensions, pg_temp
set pg_trgm.strict_word_similarity_threshold = 0.5
as $$
  with input as (
    select nullif(trim(p_q), '') as q,
      greatest(1, coalesce(p_page, 1)) as page,
      least(48, greatest(1, coalesce(p_page_size, 24))) as page_size
  ), search as (
    -- Match a single misspelled token. A close match to one word cannot drop
    -- the other terms of a multi-word query.
    select *, (regexp_match(f_unaccent(q), '^[^[:alnum:]]*([[:alnum:]]{4,})[^[:alnum:]]*$'))[1] as needle,
      plainto_tsquery('spanish', f_unaccent(q)) as query,
      coalesce(p_orden, case when q is null then 'nombre' else 'relevancia' end) as orden
    from input
  ), terms as (
    -- Candidate lookup can match any term across the two indexed vectors.
    select *, replace(query::text, ' & ', ' | ')::tsquery as any_term
    from search
  ), candidates as (
    select p.id from products p cross join terms s
    where s.q is null
    union
    select p.id from products p cross join terms s
    where catalog_product_vector(p.nombre, p.marca, p.categoria, p.categoria_ml) @@ s.any_term
    union
    select v.product_id from product_variants v cross join terms s
    where catalog_variant_vector(v.clave) @@ s.any_term
    union
    select p.id from products p cross join terms s
    where s.needle is not null and f_unaccent(p.nombre) %>> s.needle
    union
    select v.product_id from product_variants v cross join terms s
    where s.needle is not null and f_unaccent(v.clave) %>> s.needle
  ), visible as materialized (
    select p.id, coalesce(p.nombre, '') as nombre, p.marca, p.categoria, p.categoria_ml,
      p.plazo_envio, primary_variant.id as variant_id, primary_variant.precio,
      offer.precio_anterior, offer.descuento,
      case when s.q is not null then
        catalog_product_vector(p.nombre, p.marca, p.categoria, p.categoria_ml)
          || variant_search.document end as document,
      case when s.q is not null then p.descripcion end as descripcion,
      variant_search.descripciones,
      case when s.q is not null and s.needle is not null then greatest(
        strict_word_similarity(s.needle, f_unaccent(p.nombre)), variant_search.similarity
      ) end as similarity
    from candidates c
    join products p using (id)
    cross join terms s
    cross join lateral (
      select v.id, v.precio_anterior,
        catalog_precio_venta(v.precio_distribuidor::numeric, v.porcentaje_kobber::numeric, p_margen_default) as precio
      from product_variants v
      where v.product_id = p.id and v.estado is distinct from 'descontinuado'
        and v.estado is distinct from 'inactivo'
        and catalog_precio_venta(v.precio_distribuidor::numeric, v.porcentaje_kobber::numeric, p_margen_default) is not null
      order by precio, v.id
      limit 1
    ) primary_variant
    cross join lateral catalog_oferta(primary_variant.precio, primary_variant.precio_anterior) offer
    left join lateral (
      select catalog_variant_vector(string_agg(v.clave, ' ')) as document,
        string_agg(v.descripcion, ' ') as descripciones,
        max(strict_word_similarity(s.needle, f_unaccent(v.clave))) as similarity
      from product_variants v
      where s.q is not null and v.product_id = p.id
        and v.estado is distinct from 'descontinuado' and v.estado is distinct from 'inactivo'
        and catalog_precio_venta(v.precio_distribuidor::numeric, v.porcentaje_kobber::numeric, p_margen_default) is not null
    ) variant_search on s.q is not null
    where p.vendible is not false and p.estado is distinct from 'descartado'
      and (coalesce(cardinality(p_categorias), 0) = 0 or p.categoria_ml = any(p_categorias))
      and (coalesce(cardinality(p_marcas), 0) = 0 or p.marca = any(p_marcas))
      and (p_min_price is null or primary_variant.precio >= p_min_price)
      and (p_max_price is null or primary_variant.precio <= p_max_price)
      and (not coalesce(p_en_oferta, false) or offer.descuento is not null)
  ), scored as (
    -- Descriptions can boost an A/B match. They cannot qualify a product for FTS.
    select v.*, v.document @@ s.query as fts,
      case when v.document @@ s.query then ts_rank(
        v.document || setweight(to_tsvector('spanish', f_unaccent(
          coalesce(v.descripcion, '') || ' ' || coalesce(v.descripciones, '')
        )), 'C'), s.query
      ) end as rank
    from visible v cross join terms s
  ), matched as materialized (
    select v.*
    from scored v cross join terms s
    where s.q is null or v.fts or (
      v.similarity >= 0.5 and not exists (select 1 from scored where fts)
    )
  ), page_rows as (
    select v.*, lower(v.nombre) as nombre_orden,
      case when s.orden = 'relevancia' then case when v.fts then v.rank else v.similarity end end as relevance,
      case when s.orden = 'precio-asc' then v.precio end as price_asc,
      case when s.orden = 'precio-desc' then v.precio end as price_desc,
      case when s.orden = 'descuento' then v.descuento end as discount_desc
    from matched v cross join terms s
    order by relevance desc nulls last, price_asc, price_desc desc nulls last,
      discount_desc desc nulls last, nombre_orden, v.id
    limit (select page_size from input)
    offset (select (page::bigint - 1) * page_size from input)
  ), cards as (
    select r.*, jsonb_build_object(
      'id', r.id, 'nombre', r.nombre, 'marca', r.marca, 'categoria', r.categoria,
      'categoria_ml', r.categoria_ml, 'precio', r.precio,
      'precio_anterior', r.precio_anterior, 'descuento', r.descuento,
      'disponible', true, 'plazo_envio', nullif(btrim(r.plazo_envio), ''),
      'imagen', photo.url, 'variantes', variants.items
    ) as payload
    from page_rows r
    cross join lateral (
      select jsonb_agg(jsonb_build_object(
        'id', v.id, 'clave', v.clave, 'descripcion', v.descripcion,
        'precio_venta', price.venta, 'precio_anterior', o.precio_anterior, 'descuento', o.descuento
      ) order by price.venta, v.id) as items
      from product_variants v
      cross join lateral (select catalog_precio_venta(
        v.precio_distribuidor::numeric, v.porcentaje_kobber::numeric, p_margen_default
      ) as venta) price
      cross join lateral catalog_oferta(price.venta, v.precio_anterior) o
      where v.product_id = r.id and v.estado is distinct from 'descontinuado'
        and v.estado is distinct from 'inactivo' and price.venta is not null
    ) variants
    left join lateral (
      select coalesce(nullif(i.thumb_480, ''), i.url) as url
      from product_images i
      where i.product_id = r.id and nullif(i.url, '') is not null
      order by case when i.variant_id = r.variant_id then 0 when i.variant_id is null then 1 else 2 end,
        coalesce(i.orden, 0), i.id
      limit 1
    ) photo on true
  ), totals as (
    select count(*) as total from matched
  )
  select jsonb_build_object(
    'productos', coalesce((select jsonb_agg(payload order by relevance desc nulls last,
      price_asc, price_desc desc nulls last, discount_desc desc nulls last, nombre_orden, id) from cards), '[]'::jsonb),
    'total', total, 'page', page, 'page_size', page_size, 'pages', (total + page_size - 1) / page_size
  )
  from input cross join totals
$$;

create function public.catalog_filters(p_margen_default numeric default 30, p_include_ids boolean default false)
returns jsonb language sql stable security definer
set search_path = public, pg_temp
as $$
  select case when p_include_ids
    then coalesce(jsonb_agg(p.id order by p.id), '[]'::jsonb)
    else jsonb_build_object(
      'categorias', coalesce(jsonb_agg(distinct p.categoria_ml order by p.categoria_ml)
        filter (where p.categoria_ml is not null), '[]'::jsonb),
      'marcas', coalesce(jsonb_agg(distinct p.marca order by p.marca)
        filter (where p.marca is not null), '[]'::jsonb)
    ) end
  from products p
  where p.vendible is not false and p.estado is distinct from 'descartado'
    and exists (
      select 1 from product_variants v
      where v.product_id = p.id and v.estado is distinct from 'descontinuado'
        and v.estado is distinct from 'inactivo'
        and catalog_precio_venta(v.precio_distribuidor::numeric, v.porcentaje_kobber::numeric, p_margen_default) is not null
    )
$$;

revoke all on function public.catalog_list(text, text[], text[], numeric, numeric, boolean, text, int, int, numeric),
  public.catalog_filters(numeric, boolean), public.catalog_precio_venta(numeric, numeric, numeric),
  public.catalog_cop(numeric, double precision), public.catalog_oferta(numeric, numeric), public.catalog_reset_thumbs(),
  public.f_unaccent(text), public.catalog_product_vector(text, text, text, text),
  public.catalog_variant_vector(text)
  from public, anon, authenticated;
grant execute on function public.catalog_list(text, text[], text[], numeric, numeric, boolean, text, int, int, numeric),
  public.catalog_filters(numeric, boolean) to service_role;

-- The backend also maintains the expression indexes when editing the catalog.
grant execute on function public.f_unaccent(text), public.catalog_product_vector(text, text, text, text),
  public.catalog_variant_vector(text) to service_role;
