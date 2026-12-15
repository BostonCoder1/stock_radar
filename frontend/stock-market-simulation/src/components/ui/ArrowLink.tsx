import Link from 'next/link';
import type { ReactNode } from 'react';
import { IconArrowRight } from './icons';

/** Small "go to" link used in section headers. */
export function ArrowLink({ href, children, onClick }: { href: string; children: ReactNode; onClick?: () => void }) {
  return (
    <Link
      href={href}
      onClick={onClick}
      className="inline-flex items-center gap-1 rounded-md bg-blue-50 px-3 py-1.5 text-xs font-semibold text-blue-700 no-underline transition hover:bg-blue-600 hover:text-white"
    >
      {children} <IconArrowRight size={13} />
    </Link>
  );
}
