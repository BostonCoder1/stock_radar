/** Copy only the six public final research audits; never modify source evidence. */
import { readFile, writeFile, mkdir } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
const frontend = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const input = path.resolve(frontend, '../../docs/final_project/openai');
const output = path.join(frontend, 'public/research-audits');
await mkdir(output, { recursive: true });
const index = [];
for (const stem of ['E1_baseline', 'E2_generalist', 'E3_multi_agent', 'E4_critic', 'E4_challenge', 'E4_portfolio_trim']) {
  const bytes = await readFile(path.join(input, stem + '.json'));
  const raw = JSON.parse(bytes); const e = raw.execution ?? raw;
  const decisions = e.executions.map((row) => row.decision);
  index.push({ id: 'recorded-openai-' + stem, source: 'bundled_recorded_audit', status: e.status, scenario: e.scenario, arms: decisions.map((d) => d.arm), actions: decisions.map((d) => d.explanation?.action ?? null), risks: decisions.map((d) => d.risk?.status ?? null), gates: decisions.map((d) => d.gate?.status ?? null), coverage: decisions.map((d) => e.scores?.find((score) => score.summary?.arm === d.arm)?.summary?.coverage_rate ?? null), returns: decisions.map((d) => e.scores?.find((score) => score.summary?.arm === d.arm)?.summary?.cumulative_return ?? e.portfolio?.find((row) => row.arm === d.arm)?.net_return ?? null), critic_revisions: e.executions.map((row) => row.revision?.audit?.revision_count ?? null) });
  await writeFile(path.join(output, stem + '.json'), bytes);
}
await writeFile(path.join(output, 'index.json'), JSON.stringify(index, null, 2) + '\n');
console.log('Copied six unchanged recorded audits and generated their index.');
