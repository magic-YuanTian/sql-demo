import { useEffect, useRef, useState } from 'react'
import { fetchSchema, fetchTableRows } from '../api.js'
import { ResultTable, Spinner } from './common.jsx'

export default function DatabasePanel({ databases, dbId, onSelectDb }) {
  const [schema, setSchema] = useState(null)
  const [selected, setSelected] = useState(null)
  const tableTabsRef = useRef(null)

  useEffect(() => {
    setSchema(null)
    setSelected(null)
    if (!dbId) return
    fetchSchema(dbId).then((s) => {
      setSchema(s)
      setSelected(s.tables[0]?.name || null)
    })
  }, [dbId])

  const table = schema?.tables.find((t) => t.name === selected)
  const slideTables = (direction) => {
    tableTabsRef.current?.scrollBy({
      left: direction * 260,
      behavior: 'smooth',
    })
  }

  return (
    <div className="db-panel">
      <div className="db-main">
        <div className="db-toolbar">
          <select
            className="db-select"
            value={dbId}
            onChange={(e) => onSelectDb(e.target.value)}
          >
            {databases.map((d) => (
              <option key={d.db_id} value={d.db_id}>{d.db_id}</option>
            ))}
          </select>
          {schema && (
            <div className="table-tabs-wrap">
              <button className="table-slide" onClick={() => slideTables(-1)} aria-label="Previous tables">
                ‹
              </button>
              <div className="table-tabs" ref={tableTabsRef} role="tablist" aria-label="Tables">
                {schema.tables.map((t) => (
                  <button
                    key={t.name}
                    className={`table-tab ${t.name === selected ? 'active' : ''}`}
                    onClick={() => setSelected(t.name)}
                    role="tab"
                    aria-selected={t.name === selected}
                  >
                    {t.name}
                  </button>
                ))}
              </div>
              <button className="table-slide" onClick={() => slideTables(1)} aria-label="Next tables">
                ›
              </button>
            </div>
          )}
        </div>
        {!schema && <div className="placeholder"><Spinner size={18} /></div>}
        {schema && table && <DataGrid dbId={dbId} table={table} />}
      </div>
    </div>
  )
}

function DataGrid({ dbId, table }) {
  const [page, setPage] = useState(1)
  const [data, setData] = useState(null)
  const [loading, setLoading] = useState(false)
  const pageSize = 25

  useEffect(() => { setPage(1) }, [table.name])
  useEffect(() => {
    setLoading(true)
    fetchTableRows(dbId, table.name, page, pageSize)
      .then(setData)
      .catch(() => {}) // stale fetch racing a database switch — ignore
      .finally(() => setLoading(false))
  }, [dbId, table.name, page])

  if (!data) return <div className="placeholder"><Spinner size={18} /></div>
  const pages = Math.max(Math.ceil(data.total / pageSize), 1)

  return (
    <div className={`data-grid ${loading ? 'loading' : ''}`}>
      <ResultTable result={{ columns: data.columns, rows: data.rows, row_count: data.total }} />
      <div className="pager">
        <button disabled={page <= 1} onClick={() => setPage(page - 1)}>‹ Prev</button>
        <span>page {data.page} / {pages.toLocaleString()} · {data.total.toLocaleString()} rows</span>
        <button disabled={page >= pages} onClick={() => setPage(page + 1)}>Next ›</button>
      </div>
    </div>
  )
}
