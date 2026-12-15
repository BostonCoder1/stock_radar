import type { ReactNode } from 'react';
import { PublicHeader } from './PublicNav';
import { SiteFooter } from './SiteFooter';

/** Shared layout for Terms of Service and Privacy Policy. */
export function LegalPage({ title, updated, sections }: { title: string; updated: string; sections: Array<{ heading: string; body: ReactNode }> }) {
  return (
    <>
      <PublicHeader />
      <main className="page-gutter pb-16 pt-12 lg:pt-20">
        <div className="w-full min-w-0">
          <div className="text-sm font-medium uppercase tracking-[0.08em] text-ink-dim">Legal</div>
          <h1 className="mt-4 font-display text-4xl leading-[0.95] tracking-[-0.02em] text-ink">{title}</h1>
          <p className="mt-5 text-base text-ink-dim">Last updated {updated}</p>

          <div className="mt-14 border-t border-line-strong">
            {sections.map((s, i) => (
              <section key={s.heading} className="grid gap-3 border-b border-line py-8 md:grid-cols-[minmax(0,1fr)_minmax(0,2fr)] md:gap-8">
                <h2 className="text-lg font-semibold text-ink">
                  <span className="mr-3 tabular-nums text-ink-dim">{String(i + 1).padStart(2, '0')}</span>
                  {s.heading}
                </h2>
                <div className="max-w-[75ch] space-y-3 text-base leading-relaxed text-ink-muted">{s.body}</div>
              </section>
            ))}
          </div>
        </div>
      </main>
      <SiteFooter />
    </>
  );
}
