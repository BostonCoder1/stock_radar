import type { Metadata } from 'next';
import { LegalPage } from '@/components/layout/LegalPage';

export const metadata: Metadata = { title: 'Terms | Stock Radar' };

export default function TermsPage() {
  return (
    <LegalPage
      title="Terms of Use"
      updated="15 December 2026"
      sections={[
        {
          heading: 'Research purpose',
          body: <p>Stock Radar is an educational financial research and decision-support project. It does not provide personalized financial advice, execute brokerage trades, or guarantee investment outcomes. Browser-local paper orders are virtual simulations.</p>,
        },
        {
          heading: 'Data and results',
          body: <p>Displayed observations and controlled experiment results have the dates, sources, and limitations shown in the application. Synthetic fixtures are demonstrations and are not historical market performance. Canonical observations marked PIT_UNKNOWN are not certified for point-in-time decisions. Historical research can explicitly opt into separate research-assumed availability; those assumptions are not publication certification.</p>,
        },
        {
          heading: 'User responsibility',
          body: <p>Research outputs can be incomplete or incorrect. Users should independently verify information and consult a qualified professional before making financial decisions.</p>,
        },
        {
          heading: 'Availability',
          body: <p>This local academic application is provided as is. Access to stored data or model execution depends on the local backend configuration. Model-provider use may incur charges when explicitly enabled.</p>,
        },
      ]}
    />
  );
}
