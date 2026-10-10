import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api, ask, loadApiKey, saveApiKey } from './api.js'
import Composer from './components/Composer.jsx'
import FilingViewer from './components/FilingViewer.jsx'
import FilingsBrowser from './components/FilingsBrowser.jsx'
import Sidebar from './components/Sidebar.jsx'
import SourcesPanel from './components/SourcesPanel.jsx'
import Turn from './components/Turn.jsx'
import { Icon } from './components/ui.jsx'

const EXAMPLES = [
  "What was Apple's total net sales in fiscal 2024?",
  "What were JPMorgan Chase's total assets at December 31, 2024?",
  "What was Tesla's cash provided by operating activities in 2024?",
  "What risks does Intel describe about its foundry business?",
]
const DEFAULT_SETTINGS = { mode: 'hybrid', llm_sql: null, explain: true }
const NO_OVERRIDES = { ticker: null, form: null, fiscal_year: null }

function loadSettings() {
  try { return { ...DEFAULT_SETTINGS, ...JSON.parse(localStorage.getItem('edgar-settings') || '{}') } } catch { return DEFAULT_SETTINGS }
}

const newId = () => (crypto.randomUUID ? crypto.randomUUID() : String(Math.random()).slice(2))

// A stored turn (GET /api/sessions/{id}) in the shape the live stream builds.
function fromStored(sessionId, t) {
  const p = t.payload || {}
  return { id: `${sessionId}-${t.n}`, n: t.n, question: t.question, status: 'done', query: p.query,
           data: { plan: p.plan, evidence: p.evidence, hits: p.hits || [] }, answer: p.answer }
}

function Header({ tab, onTab, hasKey }) {
  const tabs = [['chat', 'Chat', 'chat'], ['filings', 'Filings', 'file']]
  return (
    <header className="flex h-16 shrink-0 items-center gap-4 bg-slate-900 px-5 text-white">
      <div className="flex items-center gap-3">
        <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-blue-600"><Icon name="logo" className="h-5 w-5" /></div>
        <div>
          <div className="text-base font-semibold leading-tight">EDGAR RAG</div>
          <div className="hidden text-xs text-slate-400 sm:block">Answers from validated XBRL facts, with sources</div>
        </div>
      </div>
      <nav className="ml-auto flex h-full items-stretch gap-1">
        {tabs.map(([key, label, icon]) => (
          <button key={key} onClick={() => onTab(key)}
                  className={`flex items-center gap-2 border-b-2 px-3 text-sm font-medium ${tab === key ? 'border-blue-400 text-white' : 'border-transparent text-slate-400 hover:text-white'}`}>
            <Icon name={icon} /> {label}
          </button>
        ))}
      </nav>
      <span title={hasKey ? 'Groq API key set for this tab' : 'No Groq API key in this tab: Facts mode only'}
            className={`hidden items-center gap-1.5 text-xs sm:flex ${hasKey ? 'text-slate-300' : 'text-amber-300'}`}>
        <span className={`h-2 w-2 rounded-full ${hasKey ? 'bg-emerald-400' : 'bg-amber-400'}`} />
        {hasKey ? 'LLM ready' : 'Facts only'}
      </span>
    </header>
  )
}

function CompanyDialog({ companies, onPick, onClose }) {
  const [text, setText] = useState('')
  const q = text.trim().toLowerCase()
  const matches = companies.filter((c) => !q || c.ticker.toLowerCase().startsWith(q) || c.name.toLowerCase().includes(q)).slice(0, 60)
  return (
    <div className="fixed inset-0 z-50 flex items-start justify-center bg-slate-900/40 p-4 pt-24" onClick={onClose}>
      <div className="w-full max-w-md overflow-hidden rounded-2xl bg-white shadow-2xl" onClick={(e) => e.stopPropagation()}>
        <div className="flex items-center gap-2 border-b border-slate-100 px-4 py-3">
          <Icon name="search" className="h-4 w-4 text-slate-400" />
          <input autoFocus value={text} onChange={(e) => setText(e.target.value)} placeholder="Which company? Ticker or name…"
                 onKeyDown={(e) => { if (e.key === 'Enter' && matches[0]) onPick(matches[0].ticker); if (e.key === 'Escape') onClose() }}
                 className="w-full text-sm outline-none" />
        </div>
        <ul className="scroll-thin max-h-80 overflow-y-auto py-1">
          {matches.map((c) => (
            <li key={c.ticker}>
              <button onClick={() => onPick(c.ticker)} className="flex w-full items-baseline gap-2 px-4 py-2 text-left text-sm hover:bg-slate-50">
                <span className="w-14 shrink-0 font-semibold">{c.ticker}</span><span className="truncate text-slate-500">{c.name}</span>
              </button>
            </li>
          ))}
        </ul>
      </div>
    </div>
  )
}

export default function App() {
  const [apiKey, setApiKey] = useState(loadApiKey)
  const [companies, setCompanies] = useState([])
  const [tab, setTab] = useState('chat')
  const [sessions, setSessions] = useState([])
  const [sessionId, setSessionId] = useState(null)
  const [turns, setTurns] = useState([])
  const [context, setContext] = useState(null)
  const [selectedId, setSelectedId] = useState(null)
  const [focusPassage, setFocusPassage] = useState(null)
  const [settings, setSettings] = useState(loadSettings)
  const [overrides, setOverrides] = useState(NO_OVERRIDES)
  const [viewer, setViewer] = useState(null)
  const [picking, setPicking] = useState(null)       // turn waiting for "Choose a company…"
  const [busy, setBusy] = useState(false)
  const [composerFocus, setComposerFocus] = useState(0)
  const bottom = useRef(null)

  useEffect(() => {
    api.companies().then(setCompanies).catch(() => setCompanies([]))
    api.sessions().then(setSessions).catch(() => {})
  }, [])
  useEffect(() => { try { localStorage.setItem('edgar-settings', JSON.stringify(settings)) } catch { /* private mode */ } }, [settings])
  // Follow the newest turn as it streams in (new question, its evidence, its answer).
  const last = turns[turns.length - 1]
  useEffect(() => { bottom.current?.scrollIntoView({ behavior: 'smooth', block: 'end' }) },
            [turns.length, last?.status, Boolean(last?.data), Boolean(last?.answer)])

  const selected = turns.find((t) => t.id === selectedId) || turns[turns.length - 1]

  const openSession = async (id) => {
    if (busy) return
    const s = await api.session(id)
    setSessionId(id)
    setTurns(s.turns.map((t) => fromStored(id, t)))
    setContext(s.context)
    setSelectedId(null)
    setOverrides(NO_OVERRIDES)
    setTab('chat')
  }
  const newChat = () => {
    if (busy) return
    setSessionId(null); setTurns([]); setContext(null); setSelectedId(null); setOverrides(NO_OVERRIDES)
    setComposerFocus((n) => n + 1)
  }
  const deleteSession = async (id) => {
    await api.deleteSession(id)
    setSessions((list) => list.filter((s) => s.id !== id))
    if (id === sessionId) newChat()
  }

  const send = async (question, extra = {}, replaceId = null) => {
    let sid = sessionId
    if (!sid) {
      sid = (await api.newSession()).id
      setSessionId(sid)
    }
    const id = newId()
    const turn = { id, question, status: 'pending', statusMessage: 'Starting…' }
    setTurns((ts) => (replaceId ? ts.map((t) => (t.id === replaceId ? turn : t)) : [...ts, turn]))
    setSelectedId(id)
    setBusy(true)
    const update = (patch) => setTurns((ts) => ts.map((t) => (t.id === id ? { ...t, ...(typeof patch === 'function' ? patch(t) : patch) } : t)))
    const body = {
      question, mode: settings.mode, explain: settings.explain,
      llm_sql: settings.mode === 'vector' ? null : settings.llm_sql,
      ticker: overrides.ticker, form: overrides.form, fiscal_year: overrides.fiscal_year, ...extra,
    }
    try {
      await ask(sid, body, (event, data) => {
        if (event === 'status') update({ statusMessage: data.message })
        else if (event === 'query') update({ query: data })
        else if (event === 'need_company') update({ status: 'need_company', candidates: data.candidates })
        else if (event === 'evidence') update({ data })
        else if (event === 'answer') update({ answer: data })
        else if (event === 'done') { update({ status: 'done', n: data.turn }); setContext(data.context) }
        else if (event === 'error') update({ status: 'error', error: data.message })
      }, apiKey)
      update((t) => (t.status === 'pending' ? { status: 'error', error: 'The answer stream ended early.' } : {}))
    } catch (e) {
      update({ status: 'error', error: e.message })
    } finally {
      setBusy(false)
      api.sessions().then(setSessions).catch(() => {})
    }
  }

  // Title and sec.gov link for a filing seen anywhere in this conversation.
  const filingInfo = useCallback((accession) => {
    for (const t of turns) {
      const f = t.data?.evidence?.filing
      if (f?.accession === accession)
        return { title: `${f.company_name} · ${f.form} FY${f.fiscal_year_focus}`, sourceUrl: f.source_url }
      const m = (t.data?.hits || []).find((h) => h.metadata?.accession === accession)?.metadata
      if (m) return { title: `${m.company_name} · ${m.form} FY${m.fiscal_year}`, sourceUrl: m.source_url }
    }
    return { title: `Filing ${accession}` }
  }, [turns])

  const openFiling = (accession, info) => setViewer({ accession, ...(info || filingInfo(accession)) })
  const showFact = (turn) => (fact) => {
    const f = turn.data?.evidence?.filing
    if (f) setViewer({ accession: f.accession, fact, ...filingInfo(f.accession) })
  }
  const askAbout = (f) => {
    setOverrides({ ticker: f.ticker, form: f.form, fiscal_year: f.fiscal_year_focus })
    setTab('chat')
    setComposerFocus((n) => n + 1)
  }
  const closeViewer = useCallback(() => setViewer(null), [])
  const pickCompany = (turn) => (ticker) => {
    if (ticker) send(turn.question, { ticker }, turn.id)
    else setPicking(turn)
  }

  const empty = turns.length === 0
  const examples = useMemo(() => EXAMPLES, [])
  return (
    <div className="flex h-full flex-col">
      <Header tab={tab} onTab={setTab} hasKey={Boolean(apiKey)} />
      <div className="flex min-h-0 flex-1">
        {tab === 'filings' ? (
          <FilingsBrowser companies={companies} onAskAbout={askAbout}
                          onOpenFiling={(f) => openFiling(f.accession, { title: `${f.company_name} · ${f.form} FY${f.fiscal_year_focus}`, sourceUrl: f.source_url })} />
        ) : (
          <>
            <div className="hidden md:flex">
              <Sidebar sessions={sessions} currentId={sessionId} onSelect={openSession} onNew={newChat} onDelete={deleteSession}
                       settings={settings} onSettings={setSettings} context={context}
                       apiKey={apiKey} onApiKey={(key) => { saveApiKey(key); setApiKey(key) }} />
            </div>
            <main className="flex min-w-0 flex-1 flex-col">
              <div className="scroll-thin flex-1 overflow-y-auto">
                <div className="mx-auto max-w-3xl space-y-6 px-4 py-6">
                  {empty && (
                    <div className="pt-10 text-center">
                      <div className="mx-auto flex h-12 w-12 items-center justify-center rounded-2xl bg-blue-600 text-white"><Icon name="logo" className="h-6 w-6" /></div>
                      <h1 className="mt-4 text-2xl font-semibold text-slate-900">Ask about any 10-K or 10-Q</h1>
                      <p className="mx-auto mt-2 max-w-lg text-sm text-slate-500">
                        {companies.length || 138} companies, five years of filings. Numbers come from the filings' validated XBRL facts,
                        and every one links back to where it's printed.
                      </p>
                      <div className="mt-6 grid gap-2 text-left sm:grid-cols-2">
                        {examples.map((q) => (
                          <button key={q} onClick={() => send(q)} disabled={busy}
                                  className="rounded-xl border border-slate-200 bg-white p-3 text-sm text-slate-700 hover:border-blue-300 hover:text-blue-800">
                            {q}
                          </button>
                        ))}
                      </div>
                    </div>
                  )}
                  {turns.map((t) => (
                    <Turn key={t.id} turn={t} active={selected?.id === t.id} onSelect={() => setSelectedId(t.id)}
                          onCite={(n) => { setSelectedId(t.id); setFocusPassage({ turnId: t.id, n, nonce: Date.now() }) }}
                          onShowFact={showFact(t)} onOpenFiling={(a) => openFiling(a)} onPickCompany={pickCompany(t)} />
                  ))}
                  <div ref={bottom} />
                </div>
              </div>
              <div className="mx-auto w-full max-w-3xl px-4 pb-4">
                <Composer companies={companies} overrides={overrides} onOverrides={setOverrides} onSend={(q) => send(q)}
                          busy={busy} focusKey={composerFocus} />
              </div>
            </main>
            <aside className="hidden w-[400px] shrink-0 border-l border-slate-200 bg-slate-50 lg:block">
              <SourcesPanel turn={selected} focusPassage={focusPassage} onShowFact={selected ? showFact(selected) : () => {}}
                            onOpenFiling={(a) => openFiling(a)} />
            </aside>
          </>
        )}
      </div>
      {viewer && <FilingViewer viewer={viewer} onClose={closeViewer} />}
      {picking && (
        <CompanyDialog companies={companies} onClose={() => setPicking(null)}
                       onPick={(ticker) => { const t = picking; setPicking(null); send(t.question, { ticker }, t.id) }} />
      )}
    </div>
  )
}
