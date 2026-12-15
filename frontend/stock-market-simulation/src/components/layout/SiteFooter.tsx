import Link from 'next/link';
import { LogoMark } from '@/components/ui/icons';
import { cn } from '@/lib/cn';

const COLUMNS: Array<{ title: string; links: Array<{ href: string; label: string }> }> = [
  { title: 'Product', links: [{ href: '/overview', label: 'Dashboard' }, { href: '/agents', label: 'Agent Analysis' }, { href: '/backtesting', label: 'Experiments' }] },
  { title: 'Research', links: [{ href: '/research', label: 'Stock Research' }, { href: '/data-quality', label: 'Data Quality' }, { href: '/activity', label: 'Execution History' }] },
  { title: 'Legal', links: [{ href: '/terms', label: 'Terms of Service' }, { href: '/privacy', label: 'Privacy Policy' }] },
];

/**
 * Site footer (landing tone by default, used on every page). `tone="landing"` drops the footer background so the landing canvas shows through,
 * with cream headings and warm gray links.
 */
export function SiteFooter({ tone = 'landing' }: { tone?: 'default' | 'landing' }) {
  const landing = tone === 'landing';
  const rule = landing ? 'border-[#F4EFEA]/10' : 'border-line';
  return (
    <footer className={cn('border-t', rule, landing ? 'bg-transparent text-[#9E9599]' : 'bg-footer text-ink-muted')}>
      <div className="page-gutter grid w-full min-w-0 grid-cols-2 gap-8 py-12 sm:grid-cols-3 md:grid-cols-[1.6fr_repeat(3,1fr)]">
        <div className="col-span-2 sm:col-span-3 md:col-span-1">
          <div className="flex items-center gap-3">
            <LogoMark size={32} />
            <span className={cn('font-display text-xl leading-none', landing ? 'text-[#F4EFEA]' : 'text-ink')}>Stock Radar</span>
          </div>
          <p className="mt-5 max-w-[360px] text-base leading-relaxed">
            Evidence-aware financial research with risk constraints and auditable decisions.
          </p>
        </div>
        {COLUMNS.map((c) => (
          <div key={c.title}>
            <div className={cn('mb-4 text-sm font-medium uppercase tracking-[0.08em]', landing ? 'text-[#F4EFEA]' : 'text-ink-dim')}>{c.title}</div>
            <ul className="grid gap-2.5 text-base">
              {c.links.map((l) => (
                <li key={l.href}>
                  <Link
                    href={l.href}
                    className={cn('no-underline transition-colors', landing ? 'text-[#9E9599] hover:text-[#F4EFEA]' : 'text-ink-muted hover:text-ink')}
                  >
                    {l.label}
                  </Link>
                </li>
              ))}
            </ul>
          </div>
        ))}
      </div>
      <div className={cn('border-t', rule)}>
        <div className={cn('page-gutter flex w-full min-w-0 flex-wrap items-center justify-between gap-3 py-5 text-sm', landing ? 'text-[#9E9599]' : 'text-ink-dim')}>
          <span>© {new Date().getFullYear()} Stock Radar</span>
          <span>Research support only. Not investment advice or trade execution.</span>
        </div>
      </div>
    </footer>
  );
}
