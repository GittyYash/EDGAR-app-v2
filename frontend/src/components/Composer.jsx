import { useEffect, useRef, useState } from 'react'
import CompanyPicker from './CompanyPicker.jsx'
import { Icon } from './ui.jsx'

// Question box with optional filing filters. Empty filters = detected from the question.
export default function Composer({ companies, overrides, onOverrides, onSend, busy, focusKey }) {
  const [text, setText] = useState('')
  const area = useRef(null)
  useEffect(() => { area.current?.focus() }, [focusKey])

  const send = () => {
    const question = text.trim()
    if (!question || busy) return
    onSend(question)
    setText('')
  }
  const set = (key) => (value) => onOverrides({ ...overrides, [key]: value })
  return (
    <div className="rounded-2xl border border-slate-200 bg-white p-2 shadow-sm focus-within:border-blue-300 focus-within:ring-2 focus-within:ring-blue-100">
      <textarea ref={area} value={text} rows={2} onChange={(e) => setText(e.target.value)}
                onKeyDown={(e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send() } }}
                placeholder="Ask about a 10-K or 10-Q, e.g. “What was Microsoft's net income in fiscal 2025?”"
                className="w-full resize-none px-2 py-1.5 text-[15px] outline-none placeholder:text-slate-400" />
      <div className="flex flex-wrap items-center gap-1.5 px-1">
        <CompanyPicker companies={companies} value={overrides.ticker} onChange={set('ticker')} />
        <select value={overrides.form || ''} onChange={(e) => set('form')(e.target.value || null)}
                className={`rounded-md border px-1.5 py-1 text-xs outline-none ${overrides.form ? 'border-blue-200 bg-blue-50 font-medium text-blue-700' : 'border-slate-200 text-slate-600'}`}>
          <option value="">Form: auto</option>
          <option value="10-K">10-K</option>
          <option value="10-Q">10-Q</option>
        </select>
        <input type="number" min="2000" max="2100" value={overrides.fiscal_year || ''} placeholder="Year: auto"
               onChange={(e) => set('fiscal_year')(e.target.value ? Number(e.target.value) : null)}
               className={`w-24 rounded-md border px-1.5 py-1 text-xs outline-none ${overrides.fiscal_year ? 'border-blue-200 bg-blue-50 font-medium text-blue-700' : 'border-slate-200 text-slate-600'}`} />
        <span className="ml-auto hidden text-[11px] text-slate-400 sm:inline">Enter to send · Shift+Enter for a new line</span>
        <button onClick={send} disabled={busy || !text.trim()} aria-label="Send"
                className="ml-2 flex h-8 w-8 items-center justify-center rounded-lg bg-blue-600 text-white hover:bg-blue-700 disabled:bg-slate-200 disabled:text-slate-400">
          <Icon name="send" />
        </button>
      </div>
    </div>
  )
}
