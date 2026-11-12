import { useState } from 'react'
import { Badge, ResultTable, Spinner, SqlBlock, SqlLineDiff } from './common.jsx'

const PHASES = [
  { id: 'probing', label: 'Probing' },
  { id: 'constraints', label: 'Constraints' },
  { id: 'generation', label: 'Generation' },
  { id: 'verification', label: 'Verification' },
  { id: 'final', label: 'Answer' },
]

function verifyActivity(run) {
  if (run.status !== 'running') return null
  const last = run.attempts[run.attempts.length - 1]

  if (run.phase === 'generation') {
    return { kind: 'generating', label: 'Generating SQL…' }
  }
  if (run.phase === 'verification') {
    if (run.pendingRepair) {
      return { kind: 'repairing', label: 'Repairing SQL…' }
    }
    if (last && !last.verification) {
      return { kind: 'verifying', label: 'Checking constraints…' }
    }
    if (last?.verification && !last.verification.passed) {
      return { kind: 'repairing', label: 'Repairing SQL…' }
    }
  }
  return null
}

export default function PipelineCard({ run }) {
  const phaseIdx = PHASES.findIndex((p) => p.id === run.phase)
  const nProbeRounds = run.probes.length
  return (
    <div className="pipeline-card">
      {run.interpreted && (
        <div className="interpreted-note">
          Follow-up interpreted as: <em>“{run.interpreted}”</em>
        </div>
      )}
      <PhaseStepper current={phaseIdx} done={run.status !== 'running'} failed={run.status === 'error'} />

      {run.probes.length > 0 && (
        <Stage
          title={
            <>
              Probing{' '}
              <span className="stage-subtitle">
                ({nProbeRounds} round{nProbeRounds === 1 ? '' : 's'})
              </span>
            </>
          }
        >
          <ProbeRounds probes={run.probes} live={run.status === 'running' && run.phase === 'probing'} />
          {run.grounding && <GroundingSummary grounding={run.grounding} />}
        </Stage>
      )}

      {(run.checklist || run.phase === 'constraints') && (
        <Stage
          title="Verification"
          badge={<VerifyBadge run={run} />}
        >
          {run.checklist ? (
            <VerificationView run={run} />
          ) : (
            <div className="card-running"><Spinner /> deriving constraints from probing insights…</div>
          )}
        </Stage>
      )}

      {run.error && <div className="result-error">Pipeline error: {run.error}</div>}

      {run.final && <FinalAnswer final={run.final} />}
    </div>
  )
}

function PhaseStepper({ current, done, failed }) {
  return (
    <div className="phase-stepper">
      {PHASES.map((p, i) => {
        let cls = 'pending'
        if (done || i < current) cls = 'done'
        else if (i === current) cls = 'active'
        if (failed && done && i === PHASES.length - 1) cls = 'failed'
        return (
          <div key={p.id} className={`phase-step ${cls}`}>
            <span className="phase-dot">
              {cls === 'done' ? '✓' : cls === 'active' ? <Spinner size={10} /> : i + 1}
            </span>
            <span className="phase-label">{p.label}</span>
            {i < PHASES.length - 1 && <span className="phase-line" />}
          </div>
        )
      })}
    </div>
  )
}

function Stage({ num, title, badge, children }) {
  const [open, setOpen] = useState(true)
  return (
    <section className="stage">
      <button className="stage-head" onClick={() => setOpen(!open)}>
        {num && <span className="stage-num">{num}</span>}
        <span className="stage-title">{title}</span>
        {badge}
        <span className="stage-spacer" />
        <span className="chevron">{open ? '▾' : '▸'}</span>
      </button>
      {open && <div className="stage-body">{children}</div>}
    </section>
  )
}

// ───────────────────────── Probing ─────────────────────────

function ProbeRounds({ probes, live }) {
  return (
    <div className="probe-rounds">
      {probes.map((p) => (
        <div key={p.iteration} className="probe-round">
          {!p.action && live && (
            <div className="probe-head">
              <Badge kind="dim"><Spinner size={10} /> thinking…</Badge>
            </div>
          )}

          {p.thinking && (
            <div className="thinking-box">
              <span className="thinking-tag">Reasoning</span>
              <p>{p.thinking}</p>
            </div>
          )}

          {p.sql && <SqlBlock sql={p.sql} label="Probe SQL" />}

          {(p.result || p.resultError) && (
            <div className="probe-result">
              <span className="mini-label">Observation</span>
              <ResultTable result={p.result} error={p.resultError} compact />
            </div>
          )}

          {p.insight && (
            <div className="insight-box">
              <span className="insight-tag">Insight</span> {p.insight}
            </div>
          )}
        </div>
      ))}
    </div>
  )
}

function GroundingSummary({ grounding }) {
  const cols = grounding.relevantColumns || {}
  const maps = grounding.valueMappings || {}
  const hasCols = Object.keys(cols).length > 0
  const hasMaps = Object.keys(maps).length > 0
  if (!hasCols && !hasMaps) return null
  return (
    <div className="grounding-summary">
      <div className="mini-label">Grounding outcome</div>
      <div className="grounding-grid">
        {hasCols && (
          <div>
            <div className="grounding-sub">Relevant columns</div>
            {Object.entries(cols).map(([t, cs]) => (
              <div key={t} className="col-group">
                <span className="table-chip">{t}</span>
                {cs.map((c) => <span key={c} className="col-chip">{c}</span>)}
              </div>
            ))}
          </div>
        )}
        {hasMaps && (
          <div>
            <div className="grounding-sub">Value mappings</div>
            {Object.entries(maps).map(([k, v]) => (
              <div key={k} className="value-map">
                <span className="vm-term">“{k}”</span>
                <span className="vm-arrow">→</span>
                <span className="vm-value">{String(v)}</span>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  )
}

// ───────────────────────── Verification ─────────────────────────

function VerifyBadge({ run }) {
  const last = run.attempts[run.attempts.length - 1]
  const activity = verifyActivity(run)

  if (last?.verification && !activity) {
    return (
      <Badge kind={last.verification.passed ? 'ok' : 'fail'}>
        {verificationPassLabel(last.verification, run.checklist)}
      </Badge>
    )
  }
  if (activity) {
    const short = {
      generating: 'generating',
      verifying: 'checking',
      repairing: 'repairing',
    }[activity.kind]
    return <Badge kind="dim"><Spinner size={10} /> {short}</Badge>
  }
  if (run.converged) return <Badge kind="warn">converged with failures</Badge>
  if (run.checklist) return <Badge kind="info">{run.checklist.length} constraints</Badge>
  return null
}

// id -> [{round, status, detail}] across all verification rounds so far
function constraintHistory(run) {
  const hist = {}
  for (const a of run.attempts) {
    if (!a.verification) continue
    for (const ch of a.verification.checks) {
      ;(hist[ch.id] = hist[ch.id] || []).push({
        round: a.verification.round,
        status: ch.status,
        detail: ch.detail,
      })
    }
  }
  return hist
}

function VerificationView({ run }) {
  const hist = constraintHistory(run)
  const activity = verifyActivity(run)
  const checking = activity?.kind === 'verifying'

  return (
    <div className="verify-view">
      {activity && <VerifyActivityBar activity={activity} count={run.checklist.length} />}
      <div className={`constraint-board${checking ? ' is-checking' : ''}`}>
        <div className="constraint-board-head">
          <span className="mini-label">Constraints</span>
          <span>{run.checklist.length}</span>
        </div>
        {checking && <div className="constraint-board-progress" />}
        {run.checklist.map((c) => (
          <ConstraintRow key={c.id} c={c} history={hist[c.id] || []} checking={checking} />
        ))}
      </div>
      <Attempts run={run} activity={activity} pendingRepair={run.pendingRepair} />
      {run.converged && <div className="converged-note">{run.converged}</div>}
    </div>
  )
}

function VerifyActivityBar({ activity, count }) {
  return (
    <div className={`verify-activity verify-activity-${activity.kind}`}>
      <Spinner size={12} />
      <span className="verify-activity-label">{activity.label}</span>
      {activity.kind === 'verifying' && (
        <span className="verify-activity-meta">{count} total</span>
      )}
    </div>
  )
}

function ConstraintRow({ c, history, checking }) {
  const latest = history[history.length - 1]
  const status = latest ? latest.status : 'pending'
  const isChecking = checking && status === 'pending'
  const failedBefore = history.some((h) => h.status === 'fail')
  const fixedRound = status === 'pass' && failedBefore ? latest.round : null
  return (
    <div className={`constraint-row ${status}${isChecking ? ' checking' : ''}`}>
      <span className={`check-icon${isChecking ? ' checking' : ''}`}>
        {status === 'pass' ? '✓' : status === 'fail' ? '✕' : isChecking ? <Spinner size={10} /> : '·'}
      </span>
      <div className="constraint-text">
        <div className="constraint-name">
          {c.name}
          {fixedRound && <span className="fixed-tag">fixed by repair (round {fixedRound})</span>}
        </div>
        <div className="constraint-why">
          {status === 'fail' && latest?.detail ? latest.detail : c.rationale || c.requirement}
        </div>
      </div>
    </div>
  )
}

function cleanRepairReason(text) {
  return (text || '')
    .replace(/\s*[—–-]\s*rewriting the query to fix it\.?$/i, '')
    .replace(/\s*[—–-]\s*adjusting the query accordingly\.?$/i, '')
    .trim()
}

function inferRepairReason(run, prevAttempt) {
  const v = prevAttempt?.verification
  if (!v) return null
  const byId = Object.fromEntries((run.checklist || []).map((c) => [c.id, c]))
  const failed = v.checks.filter((c) => c.status === 'fail')
  if (!failed.length) return null
  const lead = failed[0]
  const name = byId[lead.id]?.name || lead.id
  const detail = lead.detail || byId[lead.id]?.requirement
  if (detail) return `${name} failed (${detail}).`
  return `${name} failed.`
}

function Attempts({ run, activity, pendingRepair }) {
  if (run.attempts.length === 0) {
    if (activity?.kind === 'generating') {
      return (
        <div className="verify-pending-sql">
          <Spinner size={12} />
          <span>Waiting for candidate SQL…</span>
        </div>
      )
    }
    return null
  }

  const normSql = (s) => (s || '').replace(/\s+/g, ' ').trim().toLowerCase()

  return (
    <div className="attempts">
      {run.attempts.map((a, i) => {
        const prevAttempt = i > 0 ? run.attempts[i - 1] : null
        const previousSql = a.repair?.previousSql ?? prevAttempt?.sql ?? null
        const isRepair = i > 0 && previousSql && normSql(previousSql) !== normSql(a.sql)
        const reason = cleanRepairReason(
          a.repair?.explanation ||
          run.repairReasons?.[a.attempt] ||
          inferRepairReason(run, prevAttempt),
        )
        const v = a.verification
        const verifying = !v && activity?.kind === 'verifying' && i === run.attempts.length - 1

        return (
          <div key={i} className="attempt-group">
            {isRepair && reason && (
              <div className="repair-reason">
                <span className="repair-reason-label">Reason</span>
                <p>{reason}</p>
              </div>
            )}
            <div className="attempt-block">
              {(v || verifying) && (
                <div className="attempt-head">
                  {v && <Badge kind={v.passed ? 'ok' : 'fail'}>{verificationPassLabel(v, run.checklist)}</Badge>}
                  {verifying && <Badge kind="dim"><Spinner size={10} /> checking</Badge>}
                </div>
              )}
              {isRepair ? (
                <SqlLineDiff oldSql={previousSql} newSql={a.sql} />
              ) : (
                <SqlBlock sql={a.sql} />
              )}
            </div>
          </div>
        )
      })}
      {pendingRepair && (
        <div className="repair-progress">
          <Spinner size={12} />
          <span>{cleanRepairReason(pendingRepair.explanation) || 'Repairing SQL…'}</span>
        </div>
      )}
    </div>
  )
}

function verificationPassLabel(verification, checklist) {
  const total = checklist?.length ?? verification.checks.length
  const passed = verification.checks.filter((c) => c.status === 'pass').length
  return `${passed}/${total} passed`
}

// ───────────────────────── Final answer ─────────────────────────

function FinalAnswer({ final }) {
  return (
    <div className="final-answer">
      <SqlBlock sql={final.sql} label="Final SQL" />
      <ResultTable result={final.result} error={final.error} />
    </div>
  )
}
