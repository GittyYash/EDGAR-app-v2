import { useEffect, useMemo, useState } from 'react'
import { api } from '../api.js'
import { shortDate } from '../format.js'
import { Button, Icon, Spinner } from './ui.jsx'

// Companies and their 10-K / 10-Q filings from the fact store.
export default function FilingsBrowser({ companies, onOpenFiling, onAskAbout }) {
  const [query, setQuery] = useState('')
  const [ticker, setTicker] = useState(null)
  const [filings, setFilings] = useState(null)
  const [form, setForm] = useState('all')

  const shown = useMemo(() => {
    const q = query.trim().toLowerCase()
    return companies.filter((c) => !q || c.ticker.toLowerCase().includes(q) || c.name.toLowerCase().includes(q))
  }, [companies, query])

  useEffect(() => { if (!ticker && companies.length) setTicker(companies[0].ticker) }, [companies, ticker])
  useEffect(() => {
    if (!ticker) return
    let live = true
    setFilings(null)
    api.filings(ticker).then((f) => live && setFilings(f))
    return () => { live = false }
  }, [ticker])

  const company = companies.find((c) => c.ticker === ticker)
  const rows = (filings || []).filter((f) => form === 'all' || f.form === form)
  return (
    <div className="flex h-full min-h-0 w-full">
      <aside className="flex w-72 shrink-0 flex-col border-r border-slate-200 bg-white">
        <div className="border-b border-slate-100 p-3">
          <div className="flex items-center gap-2 rounded-lg border border-slate-200 px-2.5 py-1.5">
            <Icon name="search" className="h-4 w-4 text-slate-400" />
            <input value={query} onChange={(e) => setQuery(e.target.value)} placeholder="Search by ticker or name…"
                   className="w-full text-sm outline-none placeholder:text-slate-400" />
          </div>
          <p className="mt-2 text-xs text-slate-500">{companies.length} companies in the fact store</p>
        </div>
        <ul className="scroll-thin flex-1 overflow-y-auto py-1">
          {shown.map((c) => (
            <li key={c.ticker}>
              <button onClick={() => setTicker(c.ticker)}
                      className={`flex w-full items-baseline gap-2 px-3 py-2 text-left text-sm ${c.ticker === ticker ? 'bg-blue-50 text-blue-800' : 'hover:bg-slate-50'}`}>
                <span className="w-14 shrink-0 font-semibold">{c.ticker}</span>
                <span className="truncate text-slate-500">{c.name}</span>
              </button>
            </li>
          ))}
        </ul>
      </aside>
      <section className="scroll-thin min-w-0 flex-1 overflow-y-auto p-6">
        {company && (
          <>
            <div className="flex flex-wrap items-end justify-between gap-3">
              <div>
                <h2 className="text-xl font-semibold text-slate-900">{company.name}</h2>
                <p className="text-sm text-slate-500">
                  {company.ticker} · {company.annual} 10-K, {company.quarterly} 10-Q · periods {shortDate(company.first_period)} – {shortDate(company.last_period)}
                </p>
              </div>
              <div className="flex rounded-lg bg-slate-100 p-0.5 text-sm">
                {['all', '10-K', '10-Q'].map((f) => (
                  <button key={f} onClick={() => setForm(f)}
                          className={`rounded-md px-3 py-1 ${form === f ? 'bg-white text-slate-900 shadow-sm' : 'text-slate-500'}`}>{f === 'all' ? 'All' : f}</button>
                ))}
              </div>
            </div>
            <div className="mt-4 overflow-hidden rounded-xl border border-slate-200 bg-white">
              {!filings ? <div className="flex justify-center p-10"><Spinner /></div> : (
                <table className="w-full text-sm">
                  <thead className="bg-slate-50 text-left text-xs uppercase tracking-wide text-slate-500">
                    <tr>
                      <th className="px-4 py-2.5 font-medium">Form</th>
                      <th className="px-4 py-2.5 font-medium">Fiscal period</th>
                      <th className="px-4 py-2.5 font-medium">Period end</th>
                      <th className="hidden px-4 py-2.5 font-medium md:table-cell">Filed</th>
                      <th className="hidden px-4 py-2.5 text-right font-medium lg:table-cell">XBRL facts</th>
                      <th className="px-4 py-2.5" />
                    </tr>
                  </thead>
                  <tbody>
                    {rows.map((f) => (
                      <tr key={f.accession} className="border-t border-slate-100 hover:bg-slate-50/60">
                        <td className="px-4 py-2.5"><span className={`rounded px-1.5 py-0.5 text-xs font-semibold ${f.form === '10-K' ? 'bg-indigo-50 text-indigo-700' : 'bg-teal-50 text-teal-700'}`}>{f.form}</span></td>
                        <td className="px-4 py-2.5 text-slate-700">FY{f.fiscal_year_focus} {f.fiscal_period_focus !== 'FY' ? f.fiscal_period_focus : ''}</td>
                        <td className="px-4 py-2.5 text-slate-700">{shortDate(f.period_end_date)}</td>
                        <td className="hidden px-4 py-2.5 text-slate-500 md:table-cell">{shortDate(f.filing_date)}</td>
                        <td className="hidden px-4 py-2.5 text-right tabular-nums text-slate-500 lg:table-cell">{f.n_facts?.toLocaleString()}</td>
                        <td className="px-4 py-2.5">
                          <div className="flex justify-end gap-1">
                            <Button onClick={() => onOpenFiling(f)}>View</Button>
                            <Button variant="outline" onClick={() => onAskAbout(f)}>Ask about it</Button>
                          </div>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </div>
          </>
        )}
      </section>
    </div>
  )
}
