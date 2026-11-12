import { useState } from 'react'

// ---- Tiny SQL syntax highlighter -------------------------------------------

const SQL_KEYWORDS = new Set(
  `select from where group by having order limit offset join inner left right outer
   cross on as and or not in is null distinct case when then else end union all
   with exists between like asc desc count sum avg min max cast real integer text
   round abs coalesce ifnull substr length strftime rank row_number dense_rank over
   partition values insert update delete`.split(/\s+/),
)

export function SqlBlock({ sql, label }) {
  const [copied, setCopied] = useState(false)
  if (!sql) return null
  const tokens = tokenizeSql(sql)
  const copy = () => {
    navigator.clipboard.writeText(sql)
    setCopied(true)
    setTimeout(() => setCopied(false), 1200)
  }
  return (
    <div className="sql-block">
      <div className="sql-block-head">
        <span className="sql-block-label">{label || 'SQL'}</span>
        <button className="copy-btn" onClick={copy}>{copied ? '✓ copied' : 'copy'}</button>
      </div>
      <pre className="sql-code">
        {tokens.map((t, i) => (
          <span key={i} className={t.cls}>{t.text}</span>
        ))}
      </pre>
    </div>
  )
}

export function SqlLineDiff({ oldSql, newSql, label = 'SQL Repair' }) {
  const [copied, setCopied] = useState(false)
  if (!newSql) return null
  const rows = buildLineDiff(oldSql || '', newSql)
  const copy = () => {
    navigator.clipboard.writeText(newSql)
    setCopied(true)
    setTimeout(() => setCopied(false), 1200)
  }
  return (
    <div className="sql-block">
      <div className="sql-block-head">
        <span className="sql-block-label">{label}</span>
        <button className="copy-btn" onClick={copy}>{copied ? '✓ copied' : 'copy'}</button>
      </div>
      <div className="line-diff">
        {rows.map((row, i) => (
          <div key={i} className={`line-diff-row line-diff-${row.type}`}>
            <span className="line-diff-sign">{row.type === 'add' ? '+' : row.type === 'del' ? '−' : ''}</span>
            <code className="line-diff-code">
              {tokenizeSql(row.text).map((t, j) => (
                <span key={j} className={t.cls}>{t.text}</span>
              ))}
            </code>
          </div>
        ))}
      </div>
    </div>
  )
}

function buildLineDiff(oldSql, newSql) {
  const oldLines = formatSqlLines(oldSql)
  const newLines = formatSqlLines(newSql)
  if (oldLines.join('\n') === newLines.join('\n')) {
    return newLines.map((text, i) => ({
      type: 'same', oldNum: i + 1, newNum: i + 1, text,
    }))
  }

  const ops = diffLineOps(oldLines, newLines)
  const rows = []
  let oldNum = 0
  let newNum = 0
  for (const op of ops) {
    if (op.type === 'same') {
      oldNum += 1
      newNum += 1
      rows.push({ type: 'same', oldNum, newNum, text: op.text })
    } else if (op.type === 'del') {
      oldNum += 1
      rows.push({ type: 'del', oldNum, newNum: null, text: op.text })
    } else {
      newNum += 1
      rows.push({ type: 'add', oldNum: null, newNum, text: op.text })
    }
  }
  return rows
}

function formatSqlLines(sql) {
  const normalized = sql.replace(/\s+/g, ' ').trim()
  if (!normalized) return []
  return normalized
    .replace(/,\s*/g, ',\n    ')
    .replace(/\b(SELECT|FROM|WHERE|GROUP BY|ORDER BY|HAVING|LIMIT|UNION ALL|UNION)\b/gi, '\n$1')
    .replace(/\b((?:LEFT|RIGHT|INNER|OUTER|CROSS)\s+JOIN|JOIN)\b/gi, '\n$1')
    .split('\n')
    .map((line) => line.trim())
    .filter(Boolean)
}

function diffLineOps(oldLines, newLines) {
  const m = oldLines.length
  const n = newLines.length
  const dp = Array.from({ length: m + 1 }, () => Array(n + 1).fill(0))
  for (let i = 1; i <= m; i++) {
    for (let j = 1; j <= n; j++) {
      dp[i][j] = oldLines[i - 1] === newLines[j - 1]
        ? dp[i - 1][j - 1] + 1
        : Math.max(dp[i - 1][j], dp[i][j - 1])
    }
  }

  const ops = []
  let i = m
  let j = n
  while (i > 0 || j > 0) {
    if (i > 0 && j > 0 && oldLines[i - 1] === newLines[j - 1]) {
      ops.unshift({ type: 'same', text: oldLines[i - 1] })
      i -= 1
      j -= 1
    } else if (j > 0 && (i === 0 || dp[i][j - 1] >= dp[i - 1][j])) {
      ops.unshift({ type: 'add', text: newLines[j - 1] })
      j -= 1
    } else {
      ops.unshift({ type: 'del', text: oldLines[i - 1] })
      i -= 1
    }
  }
  return ops
}

function tokenizeSql(sql) {
  const out = []
  const re = /('(?:[^']|'')*')|(`[^`]*`)|("[^"]*")|(\b\d+(?:\.\d+)?\b)|(\b[A-Za-z_][A-Za-z0-9_]*\b)|(--[^\n]*)|(\s+)|(.)/g
  let m
  while ((m = re.exec(sql)) !== null) {
    const [text, str, btick, dquote, num, word, comment] = m
    let cls = 'sql-punct'
    if (str) cls = 'sql-string'
    else if (btick || dquote) cls = 'sql-ident'
    else if (num) cls = 'sql-number'
    else if (comment) cls = 'sql-comment'
    else if (word) cls = SQL_KEYWORDS.has(word.toLowerCase()) ? 'sql-keyword' : 'sql-name'
    out.push({ text, cls })
  }
  return out
}

// ---- Result table ------------------------------------------------------------

export function ResultTable({ result, compact, error }) {
  if (error) return <div className="result-error">⚠ {error}</div>
  if (!result) return null
  const { columns, rows, row_count, truncated } = result
  if (!rows || rows.length === 0)
    return <div className="result-empty">Query returned no rows.</div>
  return (
    <div className={`result-table-wrap ${compact ? 'compact' : ''}`}>
      <table className="result-table">
        <thead>
          <tr>{columns.map((c, i) => <th key={i}>{c}</th>)}</tr>
        </thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={i}>
              {r.map((v, j) => (
                <td key={j} className={v === null ? 'null-cell' : typeof v === 'number' ? 'num-cell' : ''}>
                  {v === null ? 'NULL' : String(v)}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
      {(truncated || row_count > rows.length) && (
        <div className="result-foot">showing {rows.length} of {row_count} rows</div>
      )}
    </div>
  )
}

// ---- Misc primitives -----------------------------------------------------------

export function Badge({ kind, children }) {
  return <span className={`badge badge-${kind}`}>{children}</span>
}

export function Spinner({ size = 14 }) {
  return <span className="spinner" style={{ width: size, height: size }} />
}

export function Collapsible({ title, icon, badge, defaultOpen = true, children }) {
  const [open, setOpen] = useState(defaultOpen)
  return (
    <div className={`collapsible ${open ? 'open' : ''}`}>
      <button className="collapsible-head" onClick={() => setOpen(!open)}>
        <span className="chevron">{open ? '▾' : '▸'}</span>
        {icon && <span className="collapsible-icon">{icon}</span>}
        <span className="collapsible-title">{title}</span>
        {badge}
      </button>
      {open && <div className="collapsible-body">{children}</div>}
    </div>
  )
}
