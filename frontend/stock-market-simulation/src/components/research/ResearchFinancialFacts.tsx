import { Card, td, th } from '@/components/ui/primitives';
import { object, rows, text } from '@/lib/researchPresentation';

/** Display the backend's cutoff-selected facts without recalculating or inferring values. */
export function ResearchFinancialFacts({ inputs }: { inputs: unknown }) {
  const data = object(inputs);
  const facts = rows(data.financial_facts).map(object);
  return <Card className="mt-4 overflow-x-auto">
    <details><summary className="min-h-11 cursor-pointer font-semibold">Research financial observations ({facts.length})</summary>
      {!facts.length ? <p className="mt-3 text-base text-ink-muted">Financial information unavailable at this cutoff.</p> : <table className="mt-3 w-full border-collapse">
        <caption className="pb-2 text-left text-sm text-ink-muted">Backend-selected facts under the declared research availability policy. Assumed availability is not certified PIT evidence.</caption>
        <thead><tr>{['Concept', 'Value and unit', 'Reporting period', 'Basis', 'Available at', 'Accession'].map((label) => <th key={label} scope="col" className={th}>{label}</th>)}</tr></thead>
        <tbody>{facts.map((fact, index) => <tr key={text(fact.observation_id, String(index))}>
          <td className={td}>{text(fact.concept)}</td><td className={td}>{text(fact.value)} {text(fact.unit)}</td>
          <td className={td}>{fact.period_start ? `${text(fact.period_start)} to ` : 'Instant: '}{text(fact.period_end)}</td>
          <td className={td}>{text(fact.research_period_type ?? fact.period_kind)}</td>
          <td className={td}>{text(fact.research_available_at)}</td><td className={`${td} break-all`}>{text(fact.accession_number)}</td>
        </tr>)}</tbody>
      </table>}
    </details>
  </Card>;
}
