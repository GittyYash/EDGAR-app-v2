import { useState } from 'react'
import { relativeTime } from '../format.js'
import { Button, Icon } from './ui.jsx'

// The Groq key is kept in this tab's sessionStorage only (see api.js); it is gone when the tab closes.
function ApiKeyField({ apiKey, onApiKey }) {
  const [draft, setDraft] = useState('')
  if (apiKey) {
    return (
      <div className="flex items-center justify-between rounded-md bg-emerald-50 px-2 py-1.5 text-xs text-emerald-800">
        <span>Key set for this tab · …{apiKey.slice(-4)}</span>
        <button onClick={() => onApiKey('')} className="font-medium hover:underline">Remove</button>
      </div>
    )
  }
  const save = () => { if (draft.trim()) { onApiKey(draft.trim()); setDraft('') } }
  return (
    <div>
      <div className="flex gap-1.5">
        <input type="password" value={draft} onChange={(e) => setDraft(e.target.value)} placeholder="gsk_…" autoComplete="off"
               onKeyDown={(e) => e.key === 'Enter' && save()}
               className="min-w-0 flex-1 rounded-md border border-slate-200 px-2 py-1 text-xs outline-none focus:border-blue-300" />
        <Button variant="outline" className="px-2 py-1 text-xs" onClick={save}>Use</Button>
      </div>
      <p className="mt-1 text-[11px] leading-snug text-slate-500">
        Kept only in this browser tab, never saved to disk. Get one at console.groq.com/keys. Facts mode needs no key.
      </p>
    </div>
  )
}

function Segmented({ options, value, onChange }) {
  return (
    <div className="flex rounded-lg bg-slate-100 p-0.5 text-xs">
      {options.map(([key, label]) => (
        <button key={String(key)} onClick={() => onChange(key)}
                className={`flex-1 rounded-md px-2 py-1 ${value === key ? 'bg-white font-medium text-slate-900 shadow-sm' : 'text-slate-500 hover:text-slate-700'}`}>
          {label}
        </button>
      ))}
    </div>
  )
}

const MODE_HELP = {
  hybrid: 'Numbers from validated XBRL facts; the LLM explains them with passages.',
  facts: 'XBRL facts only. No passages, no LLM, no API key needed.',
  vector: 'v1: vector search + LLM answer, for comparison.',
}

export default function Sidebar({ sessions, currentId, onSelect, onNew, onDelete, settings, onSettings, context, apiKey, onApiKey }) {
  const set = (key) => (value) => onSettings({ ...settings, [key]: value })
  const usage = context ? Math.min(100, (100 * context.tokens) / context.max_tokens) : 0
  return (
    <aside className="flex w-72 shrink-0 flex-col border-r border-slate-200 bg-white">
      <div className="p-4">
        <Button variant="primary" className="w-full py-2" onClick={onNew}><Icon name="plus" /> New chat</Button>
      </div>
      <div className="px-4 pb-1 text-xs font-semibold uppercase tracking-wide text-slate-400">Recent conversations</div>
      <ul className="scroll-thin min-h-0 flex-1 overflow-y-auto px-2">
        {sessions.length === 0 && <li className="px-2 py-3 text-sm text-slate-400">No conversations yet.</li>}
        {sessions.map((s) => (
          <li key={s.id} className="group relative">
            <button onClick={() => onSelect(s.id)}
                    className={`flex w-full items-start gap-2.5 rounded-lg px-2.5 py-2 text-left ${s.id === currentId ? 'bg-blue-50' : 'hover:bg-slate-50'}`}>
              <Icon name="chat" className={`mt-0.5 h-4 w-4 shrink-0 ${s.id === currentId ? 'text-blue-600' : 'text-slate-400'}`} />
              <span className="min-w-0 pr-5">
                <span className="block truncate text-sm text-slate-800">{s.title}</span>
                <span className="block text-xs text-slate-400">{relativeTime(s.updated_at)}</span>
              </span>
            </button>
            <button onClick={() => onDelete(s.id)} title="Delete conversation"
                    className="absolute right-2 top-2.5 hidden rounded p-1 text-slate-400 hover:bg-red-50 hover:text-red-600 group-hover:block">
              <Icon name="trash" className="h-3.5 w-3.5" />
            </button>
          </li>
        ))}
      </ul>

      <div className="space-y-3 border-t border-slate-200 p-4">
        <div>
          <div className="mb-1.5 text-xs font-semibold uppercase tracking-wide text-slate-400">Mode</div>
          <Segmented options={[['hybrid', 'Hybrid'], ['facts', 'Facts'], ['vector', 'Vector']]} value={settings.mode} onChange={set('mode')} />
          <p className="mt-1 text-[11px] leading-snug text-slate-500">{MODE_HELP[settings.mode]}</p>
        </div>
        {settings.mode !== 'vector' && (
          <div>
            <div className="mb-1.5 text-xs font-semibold uppercase tracking-wide text-slate-400">LLM-written SQL</div>
            <Segmented options={[[null, 'Off'], ['fallback', 'Fallback'], ['always', 'Always']]} value={settings.llm_sql} onChange={set('llm_sql')} />
          </div>
        )}
        {settings.mode === 'hybrid' && (
          <label className="flex items-center justify-between text-sm text-slate-700">
            LLM explanation
            <input type="checkbox" checked={settings.explain} onChange={(e) => set('explain')(e.target.checked)} className="h-4 w-4 accent-blue-600" />
          </label>
        )}
        <div>
          <div className="mb-1.5 text-xs font-semibold uppercase tracking-wide text-slate-400">Groq API key</div>
          <ApiKeyField apiKey={apiKey} onApiKey={onApiKey} />
        </div>
        {context && (
          <div title="The conversation history the LLM may see. Past the limit, older turns are compacted to one-line digests.">
            <div className="mb-1 flex justify-between text-[11px] text-slate-500">
              <span>Session context</span>
              <span className="tabular-nums">{(context.tokens / 1000).toFixed(1)}k / {context.max_tokens / 1000}k tokens</span>
            </div>
            <div className="h-1.5 overflow-hidden rounded-full bg-slate-100">
              <div className={`h-full rounded-full ${usage > 85 ? 'bg-amber-500' : 'bg-blue-500'}`} style={{ width: `${usage}%` }} />
            </div>
            {(context.digest_turns > 0 || context.dropped_turns > 0) && (
              <p className="mt-1 text-[11px] text-slate-500">
                Compacted: {context.digest_turns} turn{context.digest_turns === 1 ? '' : 's'} as digests
                {context.dropped_turns > 0 ? `, ${context.dropped_turns} dropped` : ''}
              </p>
            )}
          </div>
        )}
      </div>
    </aside>
  )
}
