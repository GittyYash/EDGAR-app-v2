import { useEffect, useState } from 'react'
import { conceptLabel } from '../format.js'
import { Button, Icon, Spinner } from './ui.jsx'

// The filing's own HTML (served from data/raw) in a sandboxed frame; the backend injects a script that
// highlights the fact's inline-XBRL element and reports whether it is visible.
export default function FilingViewer({ viewer, onClose }) {
  const [result, setResult] = useState(null)
  const [loaded, setLoaded] = useState(false)
  const { accession, fact, title, sourceUrl } = viewer

  useEffect(() => {
    setResult(null)
    setLoaded(false)
    const onMessage = (e) => { if (e.data?.type === 'highlight-result') setResult(e.data) }
    const onKey = (e) => { if (e.key === 'Escape') onClose() }
    window.addEventListener('message', onMessage)
    window.addEventListener('keydown', onKey)
    return () => { window.removeEventListener('message', onMessage); window.removeEventListener('keydown', onKey) }
  }, [accession, fact?.element_id, onClose])

  const src = `/api/filings/${accession}/document${fact?.element_id ? `?highlight=${encodeURIComponent(fact.element_id)}` : ''}`
  return (
    <div className="fixed inset-0 z-50 flex flex-col bg-slate-900/60 p-3 backdrop-blur-[1px] sm:p-6" onClick={onClose}>
      <div className="mx-auto flex h-full w-full max-w-6xl flex-col overflow-hidden rounded-2xl bg-white shadow-2xl" onClick={(e) => e.stopPropagation()}>
        <div className="flex items-center gap-3 border-b border-slate-200 px-4 py-3">
          <Icon name="file" className="h-5 w-5 text-red-600" />
          <div className="min-w-0 flex-1">
            <div className="truncate text-sm font-semibold text-slate-800">{title || 'Filing'}</div>
            <div className="truncate text-xs text-slate-500">
              {fact ? <>Highlighting <span className="font-medium text-slate-700">{conceptLabel(fact.concept)}</span> · {fact.period} · element {fact.element_id}</> : `Accession ${accession}`}
            </div>
          </div>
          {/* Some browsers / extensions block framed pages; the same highlighted page opens in a tab. */}
          <a href={src} target="_blank" rel="noreferrer" className="hidden items-center gap-1 text-xs text-slate-500 hover:text-slate-800 sm:inline-flex">
            New tab <Icon name="external" className="h-3 w-3" />
          </a>
          {sourceUrl && (
            <a href={sourceUrl} target="_blank" rel="noreferrer" className="hidden items-center gap-1 text-xs text-slate-500 hover:text-slate-800 sm:inline-flex">
              sec.gov <Icon name="external" className="h-3 w-3" />
            </a>
          )}
          <Button onClick={onClose} aria-label="Close"><Icon name="close" /></Button>
        </div>
        {fact && result && !result.visible && (
          <div className="flex items-center gap-2 bg-amber-50 px-4 py-2 text-xs text-amber-900">
            <Icon name="alert" className="h-4 w-4" />
            {result.found ? "This fact is in the filing's hidden XBRL data, so it isn't printed on the page."
              : 'This fact was not found in the document.'}
          </div>
        )}
        <div className="relative flex-1 bg-slate-100">
          {!loaded && <div className="absolute inset-0 flex items-center justify-center gap-2 text-sm text-slate-500"><Spinner /> Loading the filing…</div>}
          <iframe key={src} src={src} title="Filing document" sandbox="allow-scripts" onLoad={() => setLoaded(true)}
                  className="h-full w-full border-0 bg-white" />
        </div>
      </div>
    </div>
  )
}
