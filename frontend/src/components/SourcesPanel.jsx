import { useEffect, useRef, useState } from 'react'
import { conceptLabel, fullValue, shortDate } from '../format.js'
import { Badge, Icon } from './ui.jsx'

const SOURCE_LABELS = { vector: 'Similar text', fact: 'Shows the fact', facts: 'Shows the fact', text_block: 'Note text block' }

function FilingCard({ filing, onOpenFiling }) {
  return (
    <div className="rounded-xl border border-slate-200 bg-white p-3">
      <div className="flex items-start gap-3">
        <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-red-50 text-red-600">
          <Icon name="file" className="h-5 w-5" />
        </div>
        <div className="min-w-0 flex-1">
          <div className="truncate text-sm font-semibold text-slate-800">{filing.company_name}</div>
          <div className="text-xs text-slate-500">
            {filing.form} · FY{filing.fiscal_year_focus} {filing.fiscal_period_focus !== 'FY' ? filing.fiscal_period_focus : ''} ·
            period ending {shortDate(filing.period_end_date)} · filed {shortDate(filing.filing_date)}
          </div>
          <div className="mt-2 flex gap-3 text-xs">
            <button onClick={() => onOpenFiling(filing.accession)} className="font-medium text-blue-700 hover:underline">Open filing</button>
            <a href={filing.source_url} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1 text-slate-500 hover:text-slate-800">
              sec.gov <Icon name="external" className="h-3 w-3" />
            </a>
          </div>
        </div>
      </div>
    </div>
  )
}

function FactCard({ item, onShowFact }) {
  const f = item.fact
  const v = f.validation || {}
  const failed = Object.entries(v.checks || {}).filter(([, s]) => !String(s).startsWith('ok') && !String(s).startsWith('n/a') && s !== 'complete')
  return (
    <div className="rounded-xl border border-slate-200 bg-white p-3">
      <div className="flex items-center justify-between gap-2">
        <span className="text-xs font-medium uppercase tracking-wide text-slate-400">{item.role}</span>
        {v.valid ? <Badge tone="green" icon="check">Valid</Badge> : <Badge tone="red" icon="alert">Invalid</Badge>}
      </div>
      <div className="mt-1 text-sm font-semibold text-slate-800">{conceptLabel(f.concept)}</div>
      <div className="break-all font-mono text-[11px] text-slate-400">{f.concept}</div>
      <dl className="mt-2 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-xs">
        <dt className="text-slate-400">Value</dt><dd className="font-medium tabular-nums text-slate-800">{fullValue(f.value, f.unit)}</dd>
        <dt className="text-slate-400">As printed</dt><dd className="text-slate-700">{f.displayed}{f.scale && f.scale !== '0' ? ` (scale 10^${f.scale})` : ''}</dd>
        <dt className="text-slate-400">Period</dt><dd className="text-slate-700">{f.period}</dd>
        <dt className="text-slate-400">Dimensions</dt><dd className="text-slate-700">{f.dimensions}</dd>
        {f.shown_as?.length > 0 && (<><dt className="text-slate-400">Row</dt><dd className="text-slate-700">{f.shown_as.join('; ')}</dd></>)}
        {f.section && (<><dt className="text-slate-400">Section</dt><dd className="text-slate-700">{f.section}</dd></>)}
        <dt className="text-slate-400">Shown</dt><dd className="text-slate-700">{f.occurrences} time{f.occurrences === 1 ? '' : 's'} in the filing</dd>
      </dl>
      {(failed.length > 0 || v.warnings?.length > 0 || v.errors?.length > 0) && (
        <ul className="mt-2 space-y-0.5 text-xs text-amber-800">
          {failed.map(([k, s]) => <li key={k}>{k}: {String(s)}</li>)}
          {[...(v.errors || []), ...(v.warnings || [])].map((m, i) => <li key={i}>{m}</li>)}
        </ul>
      )}
      {f.element_id && (
        <button onClick={() => onShowFact(f)} className="mt-2 inline-flex items-center gap-1 text-xs font-medium text-blue-700 hover:underline">
          <Icon name="locate" className="h-3.5 w-3.5" /> Show in filing
        </button>
      )}
    </div>
  )
}

function Passage({ n, hit, focused, onOpenFiling }) {
  const [open, setOpen] = useState(false)
  const ref = useRef(null)
  useEffect(() => {   // focused is a nonce, so citing the same passage twice scrolls again
    if (focused) {
      setOpen(true)
      ref.current?.scrollIntoView({ block: 'nearest', behavior: 'smooth' })
    }
  }, [focused])
  const m = hit.metadata || {}
  const text = hit.text || ''
  return (
    <div ref={ref} className={`rounded-xl border bg-white p-3 transition-colors ${focused ? 'border-blue-400 ring-2 ring-blue-100' : 'border-slate-200'}`}>
      <div className="flex items-center gap-2 text-xs">
        <span className="flex h-5 w-5 items-center justify-center rounded bg-slate-100 font-semibold text-slate-600">{n}</span>
        <span className="font-medium text-slate-700">{m.ticker} {m.form} FY{m.fiscal_year}{m.fiscal_period && m.fiscal_period !== 'FY' ? ' ' + m.fiscal_period : ''}</span>
        <Badge tone={hit.source === 'vector' ? 'slate' : 'blue'}>{SOURCE_LABELS[hit.source] || hit.source}</Badge>
        {hit.score != null && <span className="ml-auto text-slate-400 tabular-nums">{hit.score.toFixed(2)}</span>}
      </div>
      <p className={`mt-2 whitespace-pre-wrap text-xs leading-relaxed text-slate-600 ${open ? '' : 'line-clamp-4'}`}>{text}</p>
      <div className="mt-1.5 flex gap-3 text-xs">
        {text.length > 300 && <button onClick={() => setOpen(!open)} className="text-slate-500 hover:text-slate-800">{open ? 'Less' : 'More'}</button>}
        {m.accession && <button onClick={() => onOpenFiling(m.accession)} className="font-medium text-blue-700 hover:underline">Open filing</button>}
      </div>
    </div>
  )
}

export default function SourcesPanel({ turn, focusPassage, onShowFact, onOpenFiling }) {
  const [tab, setTab] = useState('facts')
  const evidence = turn?.data?.evidence
  const facts = evidence?.facts || []
  const hits = turn?.data?.hits || []

  useEffect(() => { setTab(facts.length ? 'facts' : 'passages') }, [turn?.id, facts.length])
  useEffect(() => { if (focusPassage) setTab('passages') }, [focusPassage])

  if (!turn) {
    return <div className="p-6 text-sm text-slate-500">Sources for an answer appear here: the filing, the validated XBRL facts and the passages the answer used.</div>
  }
  const tabs = [['facts', `Facts (${facts.length})`], ['passages', `Passages (${hits.length})`]]
  return (
    <div className="flex h-full flex-col">
      <div className="flex gap-1 border-b border-slate-200 px-4 pt-3">
        {tabs.map(([key, label]) => (
          <button key={key} onClick={() => setTab(key)}
                  className={`-mb-px border-b-2 px-3 pb-2 text-sm font-medium ${tab === key ? 'border-blue-600 text-blue-700' : 'border-transparent text-slate-500 hover:text-slate-800'}`}>
            {label}
          </button>
        ))}
      </div>
      <div className="scroll-thin flex-1 space-y-3 overflow-y-auto p-4">
        {evidence?.filing && <FilingCard filing={evidence.filing} onOpenFiling={onOpenFiling} />}
        {evidence?.text_block && <p className="text-xs text-slate-500">Narrative question routed to the note: {evidence.text_block}</p>}
        {tab === 'facts' && (facts.length
          ? facts.map((item, i) => <FactCard key={i} item={item} onShowFact={onShowFact} />)
          : <p className="text-sm text-slate-500">
              {turn.status === 'pending' ? 'Waiting for the answer…'
                : `No XBRL fact was used for this answer${evidence?.status ? ` (status: ${evidence.status})` : ''}.`}
            </p>)}
        {tab === 'passages' && (hits.length
          ? hits.map((hit, i) => <Passage key={hit.id} n={i + 1} hit={hit} focused={focusPassage?.n === i + 1 && focusPassage?.turnId === turn.id ? focusPassage.nonce : null}
                                          onOpenFiling={onOpenFiling} />)
          : <p className="text-sm text-slate-500">
              {turn.status === 'pending' ? 'Waiting for the answer…' : 'No passages for this answer (facts mode reads the fact store only).'}
            </p>)}
      </div>
    </div>
  )
}
