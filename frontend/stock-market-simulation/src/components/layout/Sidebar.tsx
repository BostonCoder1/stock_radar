'use client';
import { useDialogFocus } from '@/hooks/useDialogFocus';

import Link from 'next/link';
import { usePathname } from 'next/navigation';
import { useEffect, useRef, type ComponentType } from 'react';
import { IconClose } from '@/components/ui/icons';
import { useBodyScrollLock, useMediaQuery, BREAKPOINTS } from '@/hooks/useMediaQuery';
import { cn } from '@/lib/cn';
import { useUiStore } from '@/store/useUiStore';
import { Logo } from './Logo';
import { ACCOUNT_NAV, MAIN_NAV } from './nav';

const item =
  'flex min-h-[40px] items-center gap-3 min-w-0 rounded-lg px-3 py-2 text-sm font-medium no-underline transition focus-visible:outline focus-visible:outline-2 focus-visible:outline-blue-600';

function NavGroup({ label, links }: { label: string; links: ReadonlyArray<{ href: string; label: string; Icon: ComponentType<{ size?: number }> }> }) {
  const pathname = usePathname();
  return (
    <div className="grid gap-0.5">
      <div className="mb-1 px-3 text-sm font-medium text-ink-dim">{label}</div>
      {links.map(({ href, label: text, Icon }) => {
        const active = pathname === href;
        return (
          <Link
            key={href}
            href={href}
            aria-current={active ? 'page' : undefined}
            className={cn(item, active ? 'bg-gray-100 font-semibold text-ink' : 'text-ink-muted hover:bg-gray-50 hover:text-ink')}
          >
            <span className="shrink-0"><Icon size={17} /></span>
            <span className="min-w-0 break-words">{text}</span>
          </Link>
        );
      })}
    </div>
  );
}

/**
 * Workspace navigation.
 * - lg and up: sticky column beside the content.
 * - below lg: off-canvas drawer opened from the header menu button.
 */
export function Sidebar() {
  const pathname = usePathname();
  const open = useUiStore((s) => s.navOpen);
  const setOpen = useUiStore((s) => s.setNavOpen);
  const isDesktop = useMediaQuery(`(min-width: ${BREAKPOINTS.lg}px)`);
  const drawerOpen = open && !isDesktop;

  const dialogRef = useRef<HTMLElement>(null);
  useBodyScrollLock(drawerOpen);
  useDialogFocus(drawerOpen, dialogRef);

  // Close the drawer on navigation, on Escape, and when the screen grows to desktop.
  useEffect(() => setOpen(false), [pathname, setOpen]);
  useEffect(() => {
    if (isDesktop) setOpen(false);
  }, [isDesktop, setOpen]);
  useEffect(() => {
    if (!drawerOpen) return;
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && setOpen(false);
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [drawerOpen, setOpen]);

  return (
    <>
      <div
        className={cn('fixed inset-0 z-[55] bg-black/50 transition-opacity lg:hidden', drawerOpen ? 'opacity-100' : 'pointer-events-none opacity-0')}
        onClick={() => setOpen(false)}
        aria-hidden
      />
      <aside
        ref={dialogRef}
        inert={!isDesktop && !drawerOpen}
        role={drawerOpen ? 'dialog' : undefined}
        aria-modal={drawerOpen ? true : undefined}
        tabIndex={-1}
        id="workspace-nav"
        aria-label="Workspace navigation"
        className={cn(
          'flex min-w-0 flex-col gap-5 overflow-y-auto border-r border-line bg-surface px-3 py-5',
          'fixed inset-y-0 left-0 z-[56] w-[18rem] max-w-[90vw] transition-transform duration-200',
          drawerOpen ? 'translate-x-0 shadow-pop' : '-translate-x-full',
          'lg:sticky lg:top-0 lg:z-auto lg:h-screen lg:w-auto lg:max-w-none lg:translate-x-0 lg:shadow-none',
        )}
      >
        <div className="flex items-center justify-between">
          <Logo href="/overview" compact />
          <button
            onClick={() => setOpen(false)}
            className="grid h-10 w-10 place-items-center rounded-lg text-ink-muted hover:bg-gray-100 hover:text-ink lg:hidden"
            aria-label="Close menu"
          >
            <IconClose size={18} />
          </button>
        </div>
        <NavGroup label="Menu" links={MAIN_NAV} />
        <NavGroup label="Account" links={ACCOUNT_NAV} />
        <div className="mt-auto rounded-lg border border-line bg-gray-50 p-3 text-xs text-ink-muted">
          <div className="font-semibold text-ink">Local research workspace</div>
          <div className="mt-1">Backend status is shown in Settings.</div>
        </div>
      </aside>
    </>
  );
}
