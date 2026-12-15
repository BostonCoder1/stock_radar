'use client';

import Link from 'next/link';
import { usePathname } from 'next/navigation';
import type { ReactNode } from 'react';
import { LogoMark } from '@/components/ui/icons';
import { Sidebar } from '@/components/layout/Sidebar';
import { SiteFooter } from '@/components/layout/SiteFooter';
import { WORKSPACE_NAV } from '@/components/layout/nav';
import { IconMenu } from '@/components/ui/icons';
import { Tag } from '@/components/ui/primitives';
import { useUiStore } from '@/store/useUiStore';

/**
 * Workspace frame preserving the dashboard layout without simulator-only controls.
 */
export function WorkspaceShell({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const navOpen = useUiStore((s) => s.navOpen);
  const setNavOpen = useUiStore((s) => s.setNavOpen);

  const title = WORKSPACE_NAV.find((n) => n.href === pathname)?.label ?? 'Workspace';

  return (
    <div className="flex min-h-screen flex-col">
      <a
        href="#main"
        className="sr-only z-[80] rounded-lg bg-surface px-4 py-2 font-semibold text-blue-700 shadow-pop focus:not-sr-only focus:fixed focus:left-3 focus:top-3"
      >
        Skip to content
      </a>
      <div className="grid flex-1 lg:grid-cols-[18rem_minmax(0,1fr)]">
        <Sidebar />
        <main id="main" className="min-w-0">
          <header className="sticky top-0 z-40 flex h-14 items-center gap-3 border-b border-line bg-canvas/60 workspace-content backdrop-blur-md sm:h-16">
            <button
              onClick={() => setNavOpen(true)}
              className="-ml-1.5 grid h-10 w-10 place-items-center rounded-lg text-ink hover:bg-gray-100 lg:hidden"
              aria-label="Open menu"
              aria-controls="workspace-nav"
              aria-expanded={navOpen}
            >
              <IconMenu size={20} />
            </button>
            <Link href="/overview" className="lg:hidden" aria-label="Stock Radar home">
              <LogoMark size={30} />
            </Link>
            <div className="hidden text-sm text-ink-dim lg:block">
              Workspace <span className="px-1">/</span> <span className="font-medium text-ink">{title}</span>
            </div>
            <div className="ml-auto flex items-center gap-1.5 sm:gap-3">
              <Tag>Financial research</Tag>
            </div>
          </header>
          <div className="workspace-content w-full min-w-0 pb-12 pt-5 sm:pt-6">
            <h1 className="mb-4 font-display text-3xl font-normal leading-tight tracking-[-0.02em] text-ink sm:mb-5">{title}</h1>
            {children}
          </div>
        </main>
      </div>
      <SiteFooter />
    </div>
  );
}
