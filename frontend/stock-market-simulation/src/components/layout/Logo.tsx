import Link from 'next/link';
import { LogoMark } from '@/components/ui/icons';
import { cn } from '@/lib/cn';

/**
 * Logo tile + wordmark. `compact` is the smaller size for the workspace sidebar; the full size shrinks on phones
 * so the public navbar (logo, Get started, menu) fits a 375px screen.
 */
export function Logo({ href = '/', compact = false }: { href?: string; compact?: boolean }) {
  return (
    <Link href={href} className={cn('flex shrink-0 items-center no-underline', compact ? 'gap-2.5 px-2 py-1.5' : 'gap-2 py-1.5 sm:gap-2.5 sm:px-2')}>
      <span className={compact ? '' : 'sm:hidden'}>
        <LogoMark size={compact ? 30 : 28} />
      </span>
      {!compact && (
        <span className="hidden sm:inline">
          <LogoMark size={36} />
        </span>
      )}
      <span className={cn('whitespace-nowrap font-display font-medium leading-none tracking-[-0.01em] text-ink', 'text-xl')}>
        Stock Radar
      </span>
    </Link>
  );
}
