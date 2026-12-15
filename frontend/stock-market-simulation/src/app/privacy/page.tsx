import type { Metadata } from 'next';
import { LegalPage } from '@/components/layout/LegalPage';

export const metadata: Metadata = { title: 'Privacy | Stock Radar' };

export default function PrivacyPage() {
  return (
    <LegalPage
      title="Privacy Notice"
      updated="15 December 2026"
      sections={[
        {
          heading: 'Local data flow',
          body: <p>In the documented local setup, the browser sends requests to the Stock Radar API running on the user&apos;s machine. The API reads the configured SQLite database in read-only mode. Research run history is held in backend process memory and is lost when that process stops.</p>,
        },
        {
          heading: 'Model providers',
          body: <p>Fixture mode uses scripted scenarios and does not require an external model provider. OpenAI or local-model execution occurs only after a user explicitly selects that mode and starts a run. Provider credentials remain on the backend; any provider processing is subject to that provider&apos;s terms and privacy practices.</p>,
        },
        {
          heading: 'Browser storage and external services',
          body: <p>Paper portfolio balances and virtual orders are stored in browser local storage. Clearing site data removes them. Market-reference charts may load TradingView scripts and frames, which communicate with that external service. These charts do not supply paper-order prices. The application makes no claim about hosting practices beyond this local configuration.</p>,
        },
      ]}
    />
  );
}
