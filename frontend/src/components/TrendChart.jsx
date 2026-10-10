import { useEffect, useState } from 'react'
import { api } from '../api.js'
import { compactValue, conceptLabel, fullValue, shortDate } from '../format.js'
import { Spinner } from './ui.jsx'

// One XBRL concept across the company's filings, straight from the fact store (no LLM).
// Q4 is derived (10-K year minus 10-Q nine months) and drawn lighter.
export default function TrendChart({ ticker, concept, dimsKey, highlightEnd, onOpenFiling }) {
  const [freq, setFreq] = useState('annual')
  const [data, setData] = useState(null)
  const [error, setError] = useState(null)
  const [hover, setHover] = useState(null)

  useEffect(() => {
    let live = true
    setData(null)
    setError(null)
    api.trend({ ticker, concept, dims_key: dimsKey || '', freq })
      .then((d) => live && setData(d))
      .catch((e) => live && setError(e.message))
    return () => { live = false }
  }, [ticker, concept, dimsKey, freq])

  const points = data?.points || []
  const W = 640, H = 220, padL = 8, padR = 8, padT = 22, padB = 34
  const max = Math.max(0, ...points.map((p) => p.value))
  const min = Math.min(0, ...points.map((p) => p.value))
  const span = max - min || 1
  const slot = points.length ? (W - padL - padR) / points.length : 0
  const barW = Math.max(6, Math.min(48, slot * 0.62))
  const y = (v) => padT + ((max - v) / span) * (H - padT - padB)
  const labelEvery = Math.ceil(points.length / 12)

  return (
    <div>
      <div className="mb-2 flex items-center justify-between gap-2">
        <div className="text-xs text-slate-500">
          {ticker} · {conceptLabel(concept)}{dimsKey ? ' · segment' : ''}
        </div>
        <div className="flex rounded-lg bg-slate-100 p-0.5 text-xs">
          {['annual', 'quarterly'].map((f) => (
            <button key={f} onClick={() => setFreq(f)}
                    className={`rounded-md px-2 py-0.5 capitalize ${freq === f ? 'bg-white text-slate-900 shadow-sm' : 'text-slate-500'}`}>
              {f}
            </button>
          ))}
        </div>
      </div>
      {error && <p className="text-sm text-red-600">{error}</p>}
      {!data && !error && <div className="flex h-40 items-center justify-center"><Spinner /></div>}
      {data && points.length === 0 && <p className="py-6 text-center text-sm text-slate-500">No {freq} values for this concept.</p>}
      {points.length > 0 && (
        <div className="relative">
          <svg viewBox={`0 0 ${W} ${H}`} className="w-full" role="img" aria-label={`${conceptLabel(concept)} trend`}>
            <line x1={padL} x2={W - padR} y1={y(0)} y2={y(0)} stroke="#cbd5e1" />
            {points.map((p, i) => {
              const cx = padL + slot * i + slot / 2
              const top = Math.min(y(p.value), y(0))
              const h = Math.max(1, Math.abs(y(p.value) - y(0)))
              const current = p.end_date === highlightEnd
              const fill = p.derived ? '#93c5fd' : current ? '#1d4ed8' : '#3b82f6'
              return (
                <g key={p.end_date} onMouseEnter={() => setHover(i)} onMouseLeave={() => setHover(null)}
                   onClick={() => onOpenFiling && onOpenFiling(p.accession)} className="cursor-pointer">
                  <rect x={cx - slot / 2} y={padT - 18} width={slot} height={H - padT + 18} fill="transparent" />
                  <rect x={cx - barW / 2} y={top} width={barW} height={h} rx="3" fill={fill}
                        opacity={hover === null || hover === i ? 1 : 0.55} />
                  {(points.length <= 8 || current || hover === i) && (
                    <text x={cx} y={top - 5} textAnchor="middle" fontSize="11" fill="#334155">{compactValue(p.value, p.unit)}</text>
                  )}
                  {i % labelEvery === 0 && (
                    <text x={cx} y={H - padB + 16} textAnchor="middle" fontSize="10.5" fill="#64748b">{p.label}</text>
                  )}
                </g>
              )
            })}
          </svg>
          {hover !== null && points[hover] && (
            <div className="pointer-events-none absolute right-0 top-0 rounded-md border border-slate-200 bg-white px-2.5 py-1.5 text-xs shadow-sm">
              <div className="font-medium text-slate-800">{points[hover].label} · {fullValue(points[hover].value, points[hover].unit)}</div>
              <div className="text-slate-500">
                {points[hover].derived ? `Derived: ${points[hover].derived}` : `${points[hover].form}, period ending ${shortDate(points[hover].end_date)}`}
              </div>
            </div>
          )}
          <div className="mt-1 flex gap-3 text-[11px] text-slate-500">
            <span className="flex items-center gap-1"><span className="h-2 w-2 rounded-sm bg-blue-500" />Reported</span>
            {points.some((p) => p.derived) && <span className="flex items-center gap-1"><span className="h-2 w-2 rounded-sm bg-blue-300" />Q4 derived</span>}
            <span>Click a bar to open its filing</span>
          </div>
        </div>
      )}
    </div>
  )
}
