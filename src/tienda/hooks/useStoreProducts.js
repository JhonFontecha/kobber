import { useState, useEffect, useRef, useCallback } from 'react'

const EMPTY = { productos: [], total: 0, page: 1, pages: 0, page_size: 24, categorias: [], marcas: [] }
const PREFETCH_MAX_AGE = 120_000

async function fetchPage(query, page, signal) {
  const res = await window.fetch(`/api/store/productos?${query}&page=${page}`, { signal })
  if (!res.ok) throw new Error(`Error ${res.status}`)
  return res.json()
}

export function useStoreProducts({
  q = '',
  categorias = [],
  marcas = [],
  minPrice = '',
  maxPrice = '',
  soloStock = false,
  enOferta = false,
  orden,
  page = 1,
  pageSize = 24,
} = {}) {
  const [data, setData] = useState(EMPTY)
  const [settled, setSettled] = useState(null)
  const [revision, setRevision] = useState(0)
  const prefetch = useRef(null)
  const params = new URLSearchParams({ page_size: String(pageSize) })
  if (orden) params.set('orden', orden)
  if (q) params.set('q', q)
  categorias.forEach(c => params.append('categoria', c))
  marcas.forEach(m => params.append('marca', m))
  if (minPrice !== '' && minPrice != null) params.set('min_price', String(minPrice))
  if (maxPrice !== '' && maxPrice != null) params.set('max_price', String(maxPrice))
  if (soloStock) params.set('solo_stock', 'true')
  if (enOferta) params.set('en_oferta', 'true')
  const query = params.toString()
  const request = JSON.stringify([query, page, revision])

  useEffect(() => () => {
    prefetch.current?.controller.abort()
    prefetch.current = null
  }, [query, revision])

  useEffect(() => {
    const controller = new AbortController()
    const cached = prefetch.current
    if (cached && cached.page !== page) {
      cached.controller.abort()
      prefetch.current = null
    }

    async function load() {
      try {
        const prefetched = cached?.page === page && Date.now() < cached.expires
          ? await cached.promise
          : null
        if (controller.signal.aborted) return
        const result = prefetched || await fetchPage(query, page, controller.signal)
        if (controller.signal.aborted) return
        setData(result)
        setSettled({ request, error: null })

        prefetch.current?.controller.abort()
        prefetch.current = null
        if (result.page < result.pages) {
          const next = result.page + 1
          const nextController = new AbortController()
          prefetch.current = {
            page: next,
            controller: nextController,
            expires: Date.now() + PREFETCH_MAX_AGE,
            promise: fetchPage(query, next, nextController.signal).catch(() => null),
          }
        }
      } catch (error) {
        if (!controller.signal.aborted) setSettled({ request, error: error.message })
      }
    }

    load()
    return () => controller.abort()
  }, [query, page, request])

  const refetch = useCallback(() => setRevision(value => value + 1), [])
  const loading = settled?.request !== request
  return { ...data, loading, error: loading ? null : settled.error, refetch }
}

export async function fetchProductoDetalle(id) {
  const res = await window.fetch(`/api/store/productos/${encodeURIComponent(id)}`)
  if (!res.ok) throw new Error('Producto no encontrado')
  return res.json()
}
