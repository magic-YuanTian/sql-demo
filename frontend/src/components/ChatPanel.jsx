import { useEffect, useRef, useState } from 'react'
import { applyEvent, newRun, streamQuery } from '../api.js'
import PipelineCard from './PipelineCard.jsx'
import { Spinner } from './common.jsx'

export default function ChatPanel({ dbId }) {
  const [messages, setMessages] = useState([])
  const [question, setQuestion] = useState('')
  const [busy, setBusy] = useState(false)
  const scrollRef = useRef(null)
  const stopRef = useRef(null)
  const prevDbRef = useRef(dbId)

  useEffect(() => {
    const el = scrollRef.current
    if (el) el.scrollTop = el.scrollHeight
  }, [messages])

  useEffect(() => () => stopRef.current?.(), [])

  // Declare a context switch in the chat when the database changes mid-conversation
  useEffect(() => {
    const prev = prevDbRef.current
    if (prev && dbId && prev !== dbId) {
      setMessages((m) =>
        m.length === 0 ? m : [...m, { role: 'system', kind: 'db_switch', from: prev, to: dbId }],
      )
    }
    prevDbRef.current = dbId
  }, [dbId])

  const newSession = () => {
    stopRef.current?.()
    setMessages([])
    setBusy(false)
  }

  // Conversation memory: completed turns since the last database switch
  const buildHistory = (msgs) => {
    const lastSwitch = msgs.map((m) => m.role).lastIndexOf('system')
    return msgs
      .slice(lastSwitch + 1)
      .filter((m) => m.role === 'assistant')
      .map((m) => {
        if (m.run.reply) return { question: m.run.question, summary: m.run.reply, sql: '' }
        if (m.run.final && !m.run.final.error)
          return {
            question: m.run.interpreted || m.run.question,
            summary: m.run.summary || '',
            sql: m.run.final.sql,
          }
        return null
      })
      .filter(Boolean)
      .slice(-5)
  }

  const ask = (text, { silent = false, skipConfirm = false } = {}) => {
    const qq = (text ?? question).trim()
    if (!qq || busy || !dbId) return
    if (!silent) setQuestion('')
    setBusy(true)

    const history = buildHistory(messages)

    let run = newRun({ question: qq, evidence: '', dbId })
    setMessages((m) =>
      silent
        ? [...m, { role: 'assistant', run }]
        : [...m, { role: 'user', question: qq }, { role: 'assistant', run }],
    )

    const update = () => {
      const snapshot = run
      setMessages((m) => {
        const copy = [...m]
        copy[copy.length - 1] = { role: 'assistant', run: snapshot }
        return copy
      })
    }

    stopRef.current = streamQuery(
      { dbId, question: qq, evidence: '', history, skipConfirm },
      (event) => {
        run = applyEvent(run, event)
        update()
      },
      (err) => {
        setBusy(false)
        if (err && run.status === 'running') {
          run = { ...run, status: 'error', error: run.error || err }
          update()
        }
      },
    )
  }

  const handleConfirm = (idx) => {
    setMessages((m) =>
      m.map((msg, i) =>
        i === idx ? { ...msg, run: { ...msg.run, confirmHandled: 'run' } } : msg,
      ),
    )
    const standalone = messages[idx].run.confirm.standalone
    ask(standalone, { silent: true, skipConfirm: true })
  }

  return (
    <div className="chat-panel">
      {messages.length > 0 && (
        <div className="chat-toolbar">
          <button className="new-session-btn" onClick={newSession} title="Clear the conversation and start over">
            ⟳ New session
          </button>
        </div>
      )}
      <div className="chat-scroll" ref={scrollRef}>
        {messages.length === 0 && dbId && (
          <div className="assistant-msg">
            <div className="assistant-bubble">
              Hi! I’m PV-SQL, your data agent for <b>{dbId}</b>. Ask me anything about the data.
            </div>
          </div>
        )}
        {messages.map((m, i) => {
          if (m.role === 'system')
            return (
              <div key={i} className="chat-divider">
                <span>
                  Switched to <b>{m.to}</b> — context from {m.from} won’t carry over
                </span>
              </div>
            )
          if (m.role === 'user')
            return (
              <div key={i} className="user-msg">
                <div className="user-bubble">{m.question}</div>
              </div>
            )
          const run = m.run
          // Interpretation confirmation — the router expanded the question
          if (run.confirm)
            return (
              <div key={i} className="assistant-msg">
                <div className="assistant-bubble">
                  <p className="confirm-text">
                    I understood that as: <em>“{run.confirm.standalone}”</em>
                  </p>
                  {!run.confirmHandled ? (
                    <div className="confirm-footer">
                      <button className="confirm-ok" onClick={() => handleConfirm(i)} title="Run this query" aria-label="Confirm and run">
                        <svg className="confirm-ok-icon" viewBox="0 0 16 16" aria-hidden="true">
                          <path
                            d="M3.25 8.25L6.5 11.5L12.75 4.75"
                            fill="none"
                            stroke="currentColor"
                            strokeWidth="2"
                            strokeLinecap="round"
                            strokeLinejoin="round"
                          />
                        </svg>
                      </button>
                      <span className="confirm-hint">or explain below</span>
                    </div>
                  ) : (
                    <div className="confirm-resolved">running…</div>
                  )}
                </div>
              </div>
            )
          // Direct reply (chat / schema / clarify) — plain assistant bubble
          if (run.reply)
            return (
              <div key={i} className="assistant-msg">
                <div className="assistant-bubble">{run.reply}</div>
              </div>
            )
          // Still routing — the pipeline hasn't been triggered (and may never be)
          if (!run.phase || run.phase === 'routing') {
            if (run.error)
              return <div key={i} className="result-error">Pipeline error: {run.error}</div>
            return (
              <div key={i} className="assistant-msg">
                <div className="assistant-bubble thinking">
                  <Spinner size={12} /> thinking…
                </div>
              </div>
            )
          }
          return (
            <div key={i}>
              <PipelineCard run={run} />
              {run.final && run.summary && (
                <div className="assistant-msg">
                  <div className="assistant-bubble answer-summary">{run.summary}</div>
                </div>
              )}
            </div>
          )
        })}
      </div>

      <div className="composer">
        <div className="composer-row">
          <input
            className="question-input"
            placeholder={dbId ? `Ask a question about ${dbId}…` : 'Loading…'}
            value={question}
            disabled={busy}
            onChange={(e) => setQuestion(e.target.value)}
            onKeyDown={(e) => e.key === 'Enter' && ask()}
          />
          <button className="send-btn" disabled={busy || !question.trim()} onClick={() => ask()}>
            {busy ? 'Running…' : 'Ask'}
          </button>
        </div>
      </div>
    </div>
  )
}
