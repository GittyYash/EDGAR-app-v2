import { useEffect, useMemo, useRef, useState } from 'react'
import { Icon } from './ui.jsx'

// Searchable company dropdown over the fact store's companies. value = ticker or null (detect).
export default function CompanyPicker({ companies, value, onChange, placeholder = 'Company: auto', openOnMount = false }) {
  const [open, setOpen] = useState(openOnMount)
  const [text, setText] = useState('')
  const box = useRef(null)

  useEffect(() => {
    const close = (e) => { if (box.current && !box.current.contains(e.target)) setOpen(false) }
    document.addEventListener('mousedown', close)
    return () => document.removeEventListener('mousedown', close)
  }, [])

  const matches = useMemo(() => {
    const q = text.trim().toLowerCase()
    return companies.filter((c) => !q || c.ticker.toLowerCase().startsWith(q) || c.name.toLowerCase().includes(q)).slice(0, 50)
  }, [companies, text])

  const pick = (ticker) => { onChange(ticker); setOpen(false); setText('') }
  return (
    <div ref={box} className="relative">
      <button type="button" onClick={() => setOpen(!open)}
              className={`inline-flex items-center gap-1 rounded-md border px-2 py-1 text-xs ${value ? 'border-blue-200 bg-blue-50 font-medium text-blue-700' : 'border-slate-200 bg-white text-slate-600 hover:border-slate-300'}`}>
        {value ? `Company: ${value}` : placeholder}
        {value && <span role="button" onClick={(e) => { e.stopPropagation(); pick(null) }} className="ml-0.5 text-blue-400 hover:text-blue-700">×</span>}
      </button>
      {open && (
        <div className="absolute bottom-full left-0 z-30 mb-1 w-72 overflow-hidden rounded-xl border border-slate-200 bg-white shadow-lg">
          <div className="flex items-center gap-2 border-b border-slate-100 px-3 py-2">
            <Icon name="search" className="h-4 w-4 text-slate-400" />
            <input autoFocus value={text} onChange={(e) => setText(e.target.value)} placeholder="Search by ticker or name…"
                   className="w-full text-sm outline-none placeholder:text-slate-400"
                   onKeyDown={(e) => { if (e.key === 'Enter' && matches[0]) pick(matches[0].ticker); if (e.key === 'Escape') setOpen(false) }} />
          </div>
          <ul className="scroll-thin max-h-64 overflow-y-auto py-1">
            <li><button onClick={() => pick(null)} className="w-full px-3 py-1.5 text-left text-sm text-slate-500 hover:bg-slate-50">Detect from the question</button></li>
            {matches.map((c) => (
              <li key={c.ticker}>
                <button onClick={() => pick(c.ticker)} className="flex w-full items-baseline gap-2 px-3 py-1.5 text-left text-sm hover:bg-slate-50">
                  <span className="w-14 shrink-0 font-semibold text-slate-800">{c.ticker}</span>
                  <span className="truncate text-slate-500">{c.name}</span>
                </button>
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  )
}
