import { answerBadge, conceptLabel, fullValue, shortDate, splitAnswer } from '../format.js'
import TrendChart from './TrendChart.jsx'
import { Badge, Button, Collapsible, Icon, Spinner } from './ui.jsx'

// Explanation text with [n] citations turned into buttons that open passage n in the sources panel.
function CitedText({ text, onCite }) {
  const parts = text.split(/(\[\d+\](?:\[\d+\])*)/g)
  return (
    <p className="whitespace-pre-wrap text-[15px] leading-relaxed text-slate-700">
      {parts.map((part, i) => {
        const numbers = part.match(/\d+/g)
        if (!/^\[\d+\]/.test(part) || !numbers) return <span key={i}>{part}</span>
        return numbers.map((n) => (
          <button key={`${i}-${n}`} onClick={() => onCite(Number(n))}
                  className="mx-0.5 rounded bg-blue-50 px-1 text-xs font-semibold text-blue-700 ring-1 ring-blue-200 hover:bg-blue-100">
            {n}
          </button>
        ))
      })}
    </p>
  )
}

function Chip({ label, value, hint }) {
  return (
    <span className="inline-flex items-center gap-1 rounded-md border border-slate-200 bg-slate-50 px-2 py-0.5 text-xs text-slate-600" title={hint}>
      <span className="text-slate-400">{label}</span>
      <span className="font-medium text-slate-800">{value}</span>
    </span>
  )
}

function companyHint(source) {
  if (!source) return ''
  if (source === 'chosen') return 'chosen by you'
  if (source === 'conversation') return 'carried over from the conversation'
  if (source === 'llm') return 'picked by the LLM from the company list'
  return `found in the question (${source})`
}

function CalculationTrace({ derivation, facts, onShowFact }) {
  return (
    <div className="rounded-lg border border-slate-200 bg-slate-50/60 p-3">
      <div className="mb-2 flex items-center gap-2 text-sm font-medium text-slate-700">
        <Icon name="calc" className="h-4 w-4 text-slate-400" /> Calculation
      </div>
      <div className="font-mono text-sm text-slate-800">{derivation.formula}</div>
      <div className="mt-1 font-mono text-xs text-slate-500">{derivation.expression}</div>
      <table className="mt-2 w-full text-sm">
        <tbody>
          {Object.entries(derivation.inputs).map(([role, value]) => {
            const item = facts.find((f) => f.role === role)
            return (
              <tr key={role} className="border-t border-slate-200/70">
                <td className="py-1 pr-3 text-slate-500">{role}</td>
                <td className="py-1 pr-3 font-medium tabular-nums">{fullValue(value, item?.fact.unit)}</td>
                <td className="py-1 text-right">
                  {item ? (
                    <button onClick={() => onShowFact(item.fact)} className="text-xs text-blue-700 hover:underline">
                      {conceptLabel(item.fact.concept)} ↗
                    </button>
                  ) : <span className="text-xs text-slate-400">stated in the question</span>}
                </td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}

function SqlLog({ entries }) {
  return (
    <div className="space-y-3">
      {entries.map((e, i) => (
        <div key={i}>
          <div className="mb-1 flex items-center gap-2 text-xs">
            <span className="font-medium text-slate-700">Attempt {e.attempt} · {e.role}</span>
            {e.problem ? <Badge tone="amber">{e.problem}</Badge> : <Badge tone="green" icon="check">ok</Badge>}
          </div>
          <pre className="scroll-thin overflow-x-auto rounded-md bg-slate-900 p-2.5 text-xs leading-relaxed text-slate-100">
            {e.sql || `(no SQL) ${e.reply || ''}`}
          </pre>
        </div>
      ))}
    </div>
  )
}

export default function Turn({ turn, active, onSelect, onCite, onShowFact, onOpenFiling, onPickCompany }) {
  const { query, data, answer } = turn
  const evidence = data?.evidence
  const filing = evidence?.filing
  const facts = evidence?.facts || []
  const answerFact = facts.find((f) => f.role === 'answer') || (facts.length === 1 ? facts[0] : null)
  const { body, finalAnswer } = splitAnswer(answer?.answer)
  const headline = answer?.final_answer || evidence?.template_answer || finalAnswer
  const badge = answer ? answerBadge(answer.answer_source) : evidence?.template_answer ? answerBadge('template') : null
  const pending = turn.status === 'pending'

  return (
    <div className="space-y-3">
      <div className="flex justify-end">
        <div className="max-w-[80%] rounded-2xl rounded-tr-sm bg-blue-600 px-4 py-2.5 text-[15px] text-white shadow-sm">
          {turn.question}
        </div>
      </div>

      <div onClick={onSelect}
           className={`rounded-2xl rounded-tl-sm border bg-white p-4 shadow-sm transition-colors ${active ? 'border-blue-300 ring-1 ring-blue-100' : 'border-slate-200'}`}>
        {query?.rewritten && (
          <p className="mb-2 text-xs text-slate-500">Interpreted as: <span className="italic text-slate-700">{query.standalone}</span></p>
        )}
        {(query?.ticker || filing) && (
          <div className="mb-3 flex flex-wrap gap-1.5">
            {query?.ticker && <Chip label="Company" value={query.ticker} hint={companyHint(query.ticker_source)} />}
            {filing && <Chip label="Filing" value={`${filing.form} FY${filing.fiscal_year_focus}${filing.fiscal_period_focus && filing.fiscal_period_focus !== 'FY' ? ' ' + filing.fiscal_period_focus : ''}`}
                             hint={`period ending ${filing.period_end_date}, filed ${filing.filing_date}`} />}
            {filing && <Chip label="Period end" value={shortDate(filing.period_end_date)} />}
            {query?.mode && query.mode !== 'hybrid' && <Chip label="Mode" value={query.mode} />}
          </div>
        )}

        {turn.status === 'need_company' && (
          <div>
            <p className="text-sm text-slate-700">
              {turn.candidates?.length ? 'This question names more than one company. Which one should I look up?'
                : "I couldn't tell which company this is about. Pick one:"}
            </p>
            <div className="mt-2 flex flex-wrap gap-2">
              {turn.candidates?.map((t) => <Button key={t} variant="outline" onClick={() => onPickCompany(t)}>{t}</Button>)}
              <Button variant="ghost" onClick={() => onPickCompany(null)}><Icon name="search" /> Choose a company…</Button>
            </div>
          </div>
        )}

        {turn.status === 'error' && (
          <div className="flex items-start gap-2 rounded-lg bg-red-50 p-3 text-sm text-red-700">
            <Icon name="alert" className="mt-0.5 h-4 w-4 shrink-0" /> {turn.error}
          </div>
        )}

        {headline && (
          <div className="mb-3">
            <div className="flex flex-wrap items-center gap-2">
              {badge && <Badge tone={badge.tone} icon={badge.tone === 'green' ? 'check' : 'alert'}>{badge.label}</Badge>}
              {answerFact && filing && answerFact.fact.element_id && (
                <button onClick={(e) => { e.stopPropagation(); onShowFact(answerFact.fact) }}
                        className="inline-flex items-center gap-1 text-xs font-medium text-blue-700 hover:underline">
                  <Icon name="locate" className="h-3.5 w-3.5" /> Show in filing
                </button>
              )}
            </div>
            <div className="mt-1.5 text-2xl font-semibold tracking-tight text-slate-900 tabular-nums">{headline}</div>
            {answerFact && (
              <div className="mt-0.5 text-xs text-slate-500">
                {conceptLabel(answerFact.fact.concept)} · {answerFact.fact.period}
                {answerFact.fact.shown_as?.[0] ? ` · shown as “${answerFact.fact.shown_as[0]}”` : ''}
              </div>
            )}
          </div>
        )}

        {body && <CitedText text={body} onCite={onCite} />}

        {evidence?.issues?.length > 0 && answer && (
          <ul className="mt-3 space-y-1 rounded-lg bg-amber-50 px-3 py-2 text-xs text-amber-900">
            {evidence.issues.map((issue, i) => <li key={i}>Note: {issue}</li>)}
          </ul>
        )}
        {answer?.unsupported_numbers?.length > 0 && (
          <p className="mt-2 text-xs text-amber-700">
            The LLM explanation mentioned numbers the evidence doesn't support ({answer.unsupported_numbers.join(', ')}), so it was withheld.
          </p>
        )}

        {pending && (
          <div className="mt-2 flex items-center gap-2 text-sm text-slate-500">
            <Spinner /> {turn.statusMessage || 'Working…'}
          </div>
        )}

        {(evidence?.derivation || (answerFact && filing) || evidence?.sql?.length > 0) && (
          <div className="mt-4 space-y-2" onClick={(e) => e.stopPropagation()}>
            {evidence?.derivation && <CalculationTrace derivation={evidence.derivation} facts={facts} onShowFact={onShowFact} />}
            {answerFact && filing && answerFact.fact.dims_key != null && (
              <Collapsible title="Trend across filings" icon="chart">
                <TrendChart ticker={filing.ticker} concept={answerFact.fact.concept} dimsKey={answerFact.fact.dims_key}
                            highlightEnd={answerFact.fact.period?.split(' ').pop()} onOpenFiling={(a) => onOpenFiling(a)} />
              </Collapsible>
            )}
            {evidence?.sql?.length > 0 && (
              <Collapsible title={`LLM-written SQL (${evidence.sql.length} ${evidence.sql.length === 1 ? 'query' : 'queries'})`} icon="code">
                <SqlLog entries={evidence.sql} />
              </Collapsible>
            )}
          </div>
        )}
      </div>
    </div>
  )
}
