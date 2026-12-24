import { useCallback, useEffect, useState } from 'react'
import Pagination from '@cloudscape-design/components/pagination'
import { useToast } from '../../context.jsx'

const PAGE_SIZE = 25

/** A list read page by page; whether there is another one is guessed from a full page. `fetcher` has to stay the same. */
export default function usePaged(fetcher) {
  const toast = useToast()
  const [items, setItems] = useState([])
  const [loading, setLoading] = useState(true)
  const [page, setPage] = useState(1)
  const more = items.length === PAGE_SIZE
  const load = useCallback(() => {
    setLoading(true)
    fetcher({ limit: PAGE_SIZE, offset: (page - 1) * PAGE_SIZE }).then(setItems).catch(e => toast(e.message, 'error')).finally(() => setLoading(false))
  }, [fetcher, page, toast])
  useEffect(() => { load() }, [load])
  return { items, loading, load, pagination: <Pagination currentPageIndex={page} pagesCount={more ? page + 1 : page} openEnd={more} onChange={({ detail }) => setPage(detail.currentPageIndex)} /> }
}
