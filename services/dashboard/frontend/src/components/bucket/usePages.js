import { useCallback, useEffect, useState } from 'react'
import { useToast } from '../../context.jsx'

/**
 * A listing that comes in pages with `next_marker`. `fetchPage(marker)` answers {rows, next}; it must be stable (useCallback).
 * `pagination` goes into Cloudscape's <Pagination>; a page that has been seen keeps its marker, so going back works.
 */
export default function usePages(fetchPage) {
  const toast = useToast()
  const [state, setState] = useState({ rows: [], markers: [''], page: 1, more: false })
  const [loading, setLoading] = useState(true)

  const open = useCallback(async (page, markers) => {
    setLoading(true)
    try {
      const { rows, next } = await fetchPage(markers[page - 1])
      const seen = markers.slice(0, page)
      setState({ rows, page, more: !!next, markers: next ? [...seen, next] : seen })
    } catch (e) {
      toast(e.message, 'error')
    } finally {
      setLoading(false)
    }
  }, [fetchPage, toast])

  useEffect(() => { open(1, ['']) }, [open])

  return {
    rows: state.rows,
    loading,
    reload: () => open(1, ['']),
    pagination: {
      currentPageIndex: state.page,
      pagesCount: state.markers.length,
      onChange: ({ detail }) => open(detail.currentPageIndex, state.markers),
      disabled: loading,
    },
  }
}
