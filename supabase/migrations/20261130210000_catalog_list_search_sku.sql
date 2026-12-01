-- The previous migration already indexes f_unaccent(clave) for ILIKE and typo search.
create index product_variants_catalog_code_trgm_idx on public.product_variants using gin
  ((codigo::text) extensions.gin_trgm_ops)
  where estado is distinct from 'descontinuado' and estado is distinct from 'inactivo';

create or replace function public.catalog_list(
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
  ), escaped as (
    select q, replace(replace(replace(f_unaccent(q), chr(92), chr(92) || chr(92)),
      '%', chr(92) || '%'), '_', chr(92) || '_') as literal
    from terms where q is not null
  ), patterns as (
    select literal, case when char_length(q) >= 2 then '%' || literal || '%' else literal end as pattern
    from escaped
  ), identifier_hits as (
    -- Keep both lookups indexable and preserve punctuation in the search term.
    select v.product_id, v.id,
      case when v.codigo::text like s.literal then 3
        when v.codigo::text like s.literal || '%' then 2 else 1 end as rank
    from product_variants v cross join patterns s
    where v.codigo::text like s.pattern
      and v.estado is distinct from 'descontinuado' and v.estado is distinct from 'inactivo'
      and catalog_precio_venta(v.precio_distribuidor::numeric, v.porcentaje_kobber::numeric, p_margen_default) is not null
    union all
    select v.product_id, v.id,
      case when f_unaccent(v.clave) ilike s.literal then 3
        when f_unaccent(v.clave) ilike s.literal || '%' then 2 else 1 end as rank
    from product_variants v cross join patterns s
    where f_unaccent(v.clave) ilike s.pattern
      and v.estado is distinct from 'descontinuado' and v.estado is distinct from 'inactivo'
      and catalog_precio_venta(v.precio_distribuidor::numeric, v.porcentaje_kobber::numeric, p_margen_default) is not null
  ), best_identifier as materialized (
    select distinct on (product_id) product_id, id, rank
    from identifier_hits
    order by product_id, rank desc, id
  ), candidates as (
    select p.id from products p cross join terms s
    where s.q is null
    union
    select product_id from best_identifier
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
      hit.id as variante_coincidente, hit.rank as identifier_rank,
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
    left join best_identifier hit on hit.product_id = p.id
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
    where s.q is null or v.identifier_rank is not null or v.fts or (
      v.similarity >= 0.5 and not exists (select 1 from scored where fts)
    )
  ), page_rows as (
    select v.*, lower(v.nombre) as nombre_orden,
      case when s.orden = 'relevancia' then v.identifier_rank end as identifier_relevance,
      case when s.orden = 'relevancia' then case when v.fts then v.rank else v.similarity end end as relevance,
      case when s.orden = 'precio-asc' then v.precio end as price_asc,
      case when s.orden = 'precio-desc' then v.precio end as price_desc,
      case when s.orden = 'descuento' then v.descuento end as discount_desc
    from matched v cross join terms s
    order by identifier_relevance desc nulls last, relevance desc nulls last, price_asc, price_desc desc nulls last,
      discount_desc desc nulls last, nombre_orden, v.id
    limit (select page_size from input)
    offset (select (page::bigint - 1) * page_size from input)
  ), cards as (
    select r.*, jsonb_build_object(
      'id', r.id, 'nombre', r.nombre, 'marca', r.marca, 'categoria', r.categoria,
      'categoria_ml', r.categoria_ml, 'precio', r.precio,
      'precio_anterior', r.precio_anterior, 'descuento', r.descuento,
      'disponible', true, 'plazo_envio', nullif(btrim(r.plazo_envio), ''),
      'imagen', photo.url, 'variantes', variants.items, 'variante_coincidente', r.variante_coincidente
    ) as payload
    from page_rows r
    cross join lateral (
      select jsonb_agg(jsonb_build_object(
        'id', v.id, 'clave', v.clave, 'codigo', v.codigo, 'descripcion', v.descripcion,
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
    'productos', coalesce((select jsonb_agg(payload order by identifier_relevance desc nulls last, relevance desc nulls last,
      price_asc, price_desc desc nulls last, discount_desc desc nulls last, nombre_orden, id) from cards), '[]'::jsonb),
    'total', total, 'page', page, 'page_size', page_size, 'pages', (total + page_size - 1) / page_size
  )
  from input cross join totals
$$;
