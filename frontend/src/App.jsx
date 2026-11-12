import { useEffect, useState } from 'react'
import { fetchDatabases } from './api.js'
import ChatPanel from './components/ChatPanel.jsx'
import DatabasePanel from './components/DatabasePanel.jsx'

export default function App() {
  const [databases, setDatabases] = useState([])
  const [dbId, setDbId] = useState('')
  const [leftWidth, setLeftWidth] = useState(48)

  useEffect(() => {
    fetchDatabases()
      .then((dbs) => {
        setDatabases(dbs)
        if (dbs.length) setDbId(dbs[0].db_id)
      })
      .catch(() => {})
  }, [])

  const startResize = (event) => {
    event.preventDefault()
    const layout = event.currentTarget.parentElement
    const rect = layout.getBoundingClientRect()

    const resize = (moveEvent) => {
      const next = ((moveEvent.clientX - rect.left) / rect.width) * 100
      setLeftWidth(Math.min(Math.max(next, 30), 72))
    }

    const stopResize = () => {
      window.removeEventListener('pointermove', resize)
      window.removeEventListener('pointerup', stopResize)
    }

    window.addEventListener('pointermove', resize)
    window.addEventListener('pointerup', stopResize)
  }

  return (
    <div className="app">
      <main className="layout" style={{ '--left-pane-width': `${leftWidth}%` }}>
        <section className="left-pane">
          <DatabasePanel databases={databases} dbId={dbId} onSelectDb={setDbId} />
        </section>
        <div
          className="pane-resizer"
          role="separator"
          aria-orientation="vertical"
          aria-label="Resize database and chat panes"
          onPointerDown={startResize}
        />
        <section className="right-pane">
          <ChatPanel dbId={dbId} />
        </section>
      </main>
    </div>
  )
}
