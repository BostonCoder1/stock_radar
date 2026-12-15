'use client';

import Link from 'next/link';
import { usePathname } from 'next/navigation';
import { useEffect, useState, useRef } from 'react';
import { useDialogFocus } from '@/hooks/useDialogFocus';
import { createPortal } from 'react-dom';
import { IconClose, IconMenu } from '@/components/ui/icons';
import { useBodyScrollLock } from '@/hooks/useMediaQuery';
import { cn } from '@/lib/cn';
import { Logo } from './Logo';

const btn = 'inline-flex min-h-[44px] items-center justify-center gap-1.5 whitespace-nowrap rounded-md px-5 text-base font-semibold no-underline transition-colors';
const primary = `${btn} bg-brand text-brand-fg hover:bg-brand-hover`;

/** Public navbar links ("Learn" lives in the footer). */
const LINKS = [
  { href: '/#workflow', label: 'Workflow' },
  { href: '/#evidence', label: 'Data coverage' },
];

/** Logo left; links and the Get started button on the right. Phones get Get started plus a full-screen menu. */
export function PublicNav() {
  const [open, setOpen] = useState(false);
  const pathname = usePathname();
  const dialogRef = useRef<HTMLDivElement>(null);
  useBodyScrollLock(open);
  useDialogFocus(open, dialogRef);

  // Close the phone menu on navigation and on Escape.
  useEffect(() => setOpen(false), [pathname]);
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && setOpen(false);
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open]);

  // Open the existing research workspace directly.
  const primaryAction = (
    <Link href="/overview" className={primary}>
      <span className="sm:hidden">Dashboard</span><span className="hidden sm:inline">Open dashboard</span>
    </Link>
  );

  return (
    <header className="relative">
      <div className="flex min-h-[76px] flex-wrap items-center justify-between gap-3 py-2">
        <Logo />

        {/* Desktop: links (32px apart), then 24px, then Get started. */}
        <div className="hidden items-center lg:flex">
          <nav aria-label="Main" className="flex items-center gap-[32px]">
            {LINKS.map((l) => {
              const active = pathname === l.href;
              return (
                <Link
                  key={l.href}
                  href={l.href}
                  aria-current={active ? 'page' : undefined}
                  className={cn(
                    'inline-flex min-h-[44px] items-center text-lg font-medium transition-colors',
                    // Active page: a thin gold underline, not colour alone.
                    active ? 'underline decoration-[#D9B26A] decoration-[1.5px] underline-offset-[10px]' : 'no-underline',
                  )}
                >
                  {l.label}
                </Link>
              );
            })}
          </nav>
          <div className="ml-[24px] flex items-center">{primaryAction}</div>
        </div>

        {/* Phones and tablets: Get started and a menu button. */}
        <div className="flex shrink-0 items-center gap-1 lg:hidden [&>a]:px-2 [&>a]:text-sm min-[375px]:[&>a]:px-4 min-[375px]:[&>a]:text-base">
          {primaryAction}
          <button
            type="button"
            onClick={() => setOpen(true)}
            aria-expanded={open}
            aria-controls="public-menu"
            aria-label="Open menu"
            className="grid h-11 w-11 place-items-center rounded-md text-ink hover:bg-gray-100"
          >
            <IconMenu size={22} />
          </button>
        </div>
      </div>

      {/* Full-screen menu on phones and tablets: the links and Get started. Rendered into <body>, because the sticky
          header's backdrop blur would otherwise confine a fixed element to the header. */}
      {open && createPortal(
        <div ref={dialogRef} tabIndex={-1} id="public-menu" role="dialog" aria-modal="true" aria-label="Menu" className="fixed inset-0 z-[60] flex flex-col bg-canvas px-5 lg:hidden">
          <div className="flex min-h-[76px] items-center justify-between">
            <Logo />
            <button
              type="button"
              onClick={() => setOpen(false)}
              aria-label="Close menu"
              className="grid h-11 w-11 place-items-center rounded-md text-ink hover:bg-gray-100"
              autoFocus
            >
              <IconClose size={22} />
            </button>
          </div>
          <nav aria-label="Main" className="mt-4 grid">
            {LINKS.map((l) => {
              const active = pathname === l.href;
              return (
                <Link
                  key={l.href}
                  href={l.href}
                  onClick={() => setOpen(false)}
                  aria-current={active ? 'page' : undefined}
                  className={cn(
                    'flex min-h-[60px] items-center border-b border-line text-2xl font-medium',
                    active ? 'underline decoration-[#D9B26A] decoration-[1.5px] underline-offset-[10px]' : 'no-underline',
                  )}
                >
                  {l.label}
                </Link>
              );
            })}
          </nav>
          <Link href="/overview" onClick={() => setOpen(false)} className={cn(primary, 'mt-8 min-h-[52px] w-full')}>
            <span className="sm:hidden">Dashboard</span><span className="hidden sm:inline">Open dashboard</span>
          </Link>
        </div>,
        document.body,
      )}
    </header>
  );
}

/**
 * Full-width sticky header used by every public page, so the nav never changes width between pages.
 * Translucent so the page's burgundy glow shows through and the bar matches the canvas.
 */
export function PublicHeader() {
  return (
    <div className="sticky top-0 z-40 border-b border-line page-gutter bg-canvas/60 backdrop-blur-md">
      <PublicNav />
    </div>
  );
}
