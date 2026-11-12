const json = (r) => {
  if (!r.ok) return r.json().then((e) => Promise.reject(e.error || r.statusText))
  return r.json()
}

export const fetchDatabases = () => fetch('/api/databases').then(json)
export const fetchSchema = (db) => fetch(`/api/databases/${db}/schema`).then(json)
export const fetchExamples = (db) => fetch(`/api/databases/${db}/examples`).then(json)
export const fetchTableRows = (db, table, page, pageSize) =>
  fetch(`/api/databases/${db}/tables/${encodeURIComponent(table)}?page=${page}&page_size=${pageSize}`).then(json)
export const runConsoleSql = (db, sql) =>
  fetch(`/api/databases/${db}/sql`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ sql }),
  }).then(json)

export function streamQuery({ dbId, question, evidence, history, skipConfirm }, onEvent, onEnd) {
  const ctrl = new AbortController()
  ;(async () => {
    try {
      const res = await fetch('/api/query/stream', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          db_id: dbId,
          question,
          evidence: evidence || '',
          history: history || [],
          skip_confirm: !!skipConfirm,
        }),
        signal: ctrl.signal,
      })
      if (!res.ok || !res.body) throw new Error(`HTTP ${res.status}`)
      const reader = res.body.getReader()
      const decoder = new TextDecoder()
      let buf = ''
      for (;;) {
        const { done, value } = await reader.read()
        if (done) break
        buf += decoder.decode(value, { stream: true })
        let idx
        while ((idx = buf.indexOf('\n\n')) >= 0) {
          const chunk = buf.slice(0, idx)
          buf = buf.slice(idx + 2)
          for (const line of chunk.split('\n')) {
            if (!line.startsWith('data: ')) continue
            const ev = JSON.parse(line.slice(6))
            if (ev.type === 'stream_end') {
              onEnd?.()
              return
            }
            onEvent(ev)
          }
        }
      }
      onEnd?.()
    } catch (e) {
      if (e?.name !== 'AbortError') onEnd?.(e?.message || 'connection lost')
    }
  })()
  return () => ctrl.abort()
}

// ---- Run state: fold the SSE event stream into a renderable structure ----

export function newRun({ question, evidence, dbId }) {
  return {
    question,
    evidence,
    dbId,
    status: 'running',
    phase: null,
    phaseLabel: '',
    probes: [],
    grounding: null,
    constraints: null,
    checklist: null,
    attempts: [], // [{attempt, sql, verification, repair}]
    repairReasons: {}, // attempt -> explanation
    converged: null,
    final: null,
    error: null,
  }
}

export function applyEvent(run, ev) {
  const r = { ...run }
  switch (ev.type) {
    case 'start':
      r.model = ev.model
      break
    case 'phase':
      r.phase = ev.phase
      r.phaseLabel = ev.label
      break
    case 'route':
      r.intent = ev.intent
      break
    case 'reply':
      r.reply = ev.text
      r.status = 'done'
      break
    case 'confirm_rewrite':
      r.confirm = { original: ev.original, standalone: ev.standalone }
      r.status = 'done'
      break
    case 'contextualized':
      r.interpreted = ev.changed ? ev.standalone : null
      break
    case 'summary':
      r.summary = ev.text
      break
    case 'probe_round_start':
      r.probes = [...r.probes, { iteration: ev.iteration, status: 'thinking' }]
      break
    case 'probe_thinking':
      r.probes = patchProbe(r.probes, ev.iteration, { thinking: ev.thinking })
      break
    case 'probe_insight':
      r.probes = patchProbe(r.probes, ev.iteration, { insight: ev.insight })
      break
    case 'probe_decision':
      r.probes = patchProbe(r.probes, ev.iteration, {
        action: ev.action,
        purpose: ev.purpose,
        newColumns: ev.new_relevant_columns,
        newMappings: ev.new_value_mappings,
        status: ev.action === 'probe' ? 'probing' : 'done',
      })
      break
    case 'probe_sql':
      r.probes = patchProbe(r.probes, ev.iteration, { sql: ev.sql })
      break
    case 'probe_result':
      r.probes = patchProbe(r.probes, ev.iteration, {
        result: ev.result,
        resultError: ev.error,
        status: 'done',
      })
      break
    case 'grounding_done':
      r.grounding = {
        relevantColumns: ev.relevant_columns,
        valueMappings: ev.value_mappings,
        numProbes: ev.num_probes,
      }
      break
    case 'constraints':
      r.checklist = ev.checklist
      break
    case 'sql_generated': {
      const prevSql = ev.previous_sql || (ev.attempt > 0 ? r.attempts.at(-1)?.sql : null)
      const explanation =
        ev.repair_explanation ||
        r.pendingRepair?.explanation ||
        r.repairReasons?.[ev.attempt] ||
        null
      const repairMeta =
        ev.attempt > 0 && prevSql
          ? { attempt: ev.attempt, explanation, previousSql: prevSql }
          : null
      if (explanation) {
        r.repairReasons = { ...r.repairReasons, [ev.attempt]: explanation }
      }
      r.attempts = [
        ...r.attempts.filter((a) => a.attempt !== ev.attempt),
        {
          attempt: ev.attempt,
          sql: ev.sql,
          verification: null,
          repair: repairMeta,
        },
      ]
      r.pendingRepair = null
      break
    }
    case 'verification': {
      const idx = r.attempts.length - 1
      r.attempts = r.attempts.map((a, i) =>
        i === idx ? { ...a, verification: { round: ev.round, checks: ev.checks, passed: ev.passed } } : a,
      )
      break
    }
    case 'repair_start':
      r.pendingRepair = { attempt: ev.attempt }
      break
    case 'repair_explanation':
      r.repairReasons = { ...r.repairReasons, [ev.attempt]: ev.explanation }
      r.pendingRepair = { ...(r.pendingRepair || { attempt: ev.attempt }), explanation: ev.explanation }
      break
    case 'repair_converged':
      r.converged = ev.message
      break
    case 'final':
      r.final = ev
      r.status = ev.error ? 'error' : 'done'
      break
    case 'error':
      r.error = ev.message
      r.status = 'error'
      break
    default:
      break
  }
  return r
}

function patchProbe(probes, iteration, patch) {
  return probes.map((p) => (p.iteration === iteration ? { ...p, ...patch } : p))
}
