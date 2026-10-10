// Display helpers. The answer's own number is always the backend's template text; these only format
// chart axes, trend points and labels.

export function compactValue(value, unit) {
  if (value == null) return '-'
  const sign = value < 0 ? '-' : ''
  const v = Math.abs(value)
  if (unit === 'iso4217:USD') {
    if (v >= 1e9) return `${sign}$${(v / 1e9).toFixed(v >= 1e11 ? 0 : 1)}B`
    if (v >= 1e6) return `${sign}$${(v / 1e6).toFixed(0)}M`
    return `${sign}$${v.toLocaleString()}`
  }
  if (unit === 'iso4217:USD/xbrli:shares') return `${sign}$${v.toFixed(2)}`
  if (unit === 'xbrli:shares') return v >= 1e6 ? `${sign}${(v / 1e6).toFixed(0)}M sh` : `${sign}${v.toLocaleString()} sh`
  if (unit === 'xbrli:pure') return `${(value * 100).toFixed(1)}%`
  return `${sign}${v.toLocaleString()}`
}

export function fullValue(value, unit) {
  if (value == null) return '-'
  const n = Number(value).toLocaleString('en-US', { maximumFractionDigits: 4 })
  if (unit === 'iso4217:USD') return `$${n}`
  if (unit === 'xbrli:pure') return `${(Number(value) * 100).toFixed(2)}%`
  return `${n} ${unit ? unit.replace(/^(iso4217|xbrli):/, '') : ''}`.trim()
}

// "us-gaap:NetIncomeLoss" -> "Net Income Loss"
export function conceptLabel(concept) {
  const name = (concept || '').split(':').pop()
  return name.replace(/([a-z0-9])([A-Z])/g, '$1 $2').replace(/([A-Z]+)([A-Z][a-z])/g, '$1 $2')
}

export function shortDate(iso) {
  if (!iso) return ''
  const d = new Date(iso.length === 10 ? iso + 'T00:00:00' : iso)
  return d.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' })
}

export function relativeTime(iso) {
  if (!iso) return ''
  const d = new Date(iso)
  const days = Math.floor((Date.now() - d) / 86400000)
  const time = d.toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit' })
  if (days < 1 && new Date().getDate() === d.getDate()) return `Today, ${time}`
  if (days < 2) return `Yesterday, ${time}`
  return d.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' })
}

// The answer text without the template "Final answer:" line and the "Note:" lines (shown separately).
export function splitAnswer(text) {
  const lines = (text || '').split('\n')
  const finalLine = lines.find((l) => l.trim().toLowerCase().startsWith('final answer:'))
  const body = lines
    .filter((l) => !l.trim().toLowerCase().startsWith('final answer:') && !l.trim().startsWith('Note:'))
    .join('\n')
    .trim()
  return { body, finalAnswer: finalLine ? finalLine.replace(/^\s*final answer:\s*/i, '').trim() : null }
}

// How the answer was produced -> badge text and colour.
export function answerBadge(source) {
  const s = source || ''
  if (s.startsWith('template') && s.includes('calculation'))
    return { label: s.includes('ambiguous') ? 'Calculated · ambiguous input' : 'Calculated from XBRL facts', tone: s.includes('ambiguous') ? 'amber' : 'green' }
  if (s.startsWith('template'))
    return { label: s.includes('ambiguous') ? 'XBRL fact · ambiguous' : 'Verified XBRL fact', tone: s.includes('ambiguous') ? 'amber' : 'green' }
  if (s.startsWith('llm')) return { label: 'From filing text (LLM)', tone: 'amber' }
  return { label: 'Not resolved', tone: 'slate' }
}
