'use client';

import { useEffect, useId, useRef, type ButtonHTMLAttributes, type InputHTMLAttributes, type ReactNode, type SelectHTMLAttributes } from 'react';
import { useDialogFocus } from '@/hooks/useDialogFocus';
import { cn } from '@/lib/cn';
import { useBodyScrollLock } from '@/hooks/useMediaQuery';
import { IconClose, IconInfo } from './icons';

/* ── Button ─────────────────────────────────────────────── */
type Variant = 'primary' | 'alt' | 'ghost' | 'danger' | 'success' | 'buy' | 'sell';
const variants: Record<Variant, string> = {
  primary: 'border-transparent bg-brand text-brand-fg hover:bg-brand-hover',
  alt: 'border-line-strong bg-surface text-ink hover:border-gray-300 hover:bg-gray-50',
  ghost: 'border-line-strong bg-surface text-blue-700 hover:bg-blue-50',
  danger: 'border-transparent bg-rose-600 text-white hover:bg-rose-700',
  success: 'border-transparent bg-emerald-600 text-white hover:bg-emerald-700',
  // Trade actions: Buy is green (deeper green on hover); Sell is neutral and turns red on hover.
  buy: 'border-transparent bg-emerald-600 text-white enabled:hover:bg-emerald-700',
  sell: 'border-line-strong bg-surface text-ink enabled:hover:border-transparent enabled:hover:bg-rose-600 enabled:hover:text-white',
};

export function Button({
  variant = 'primary',
  size = 'md',
  className,
  ...props
}: ButtonHTMLAttributes<HTMLButtonElement> & { variant?: Variant; size?: 'sm' | 'md' }) {
  return (
    <button
      {...props}
      className={cn(
        'inline-flex items-center justify-center gap-1.5 rounded-[10px] border font-semibold transition focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue-600 disabled:cursor-not-allowed disabled:opacity-45',
        size === 'sm' ? 'px-[11px] py-[7px] text-xs' : 'px-[15px] py-2.5 text-sm',
        variants[variant],
        className,
      )}
    />
  );
}

/** Compact table-row trade buttons, same hover rule as the Button 'buy' / 'sell' variants. */
export const buySoft =
  'rounded-lg border border-transparent bg-emerald-50 px-2.5 py-1 text-sm font-bold text-emerald-700 transition enabled:hover:bg-emerald-600 enabled:hover:text-white';
export const sellSoft =
  'rounded-lg border border-line-strong bg-surface px-2.5 py-1 text-sm font-bold text-ink transition enabled:hover:border-rose-600 enabled:hover:bg-rose-600 enabled:hover:text-white disabled:cursor-not-allowed disabled:opacity-40';

/* ── Card ───────────────────────────────────────────────── */
export function Card({ className, children, title }: { className?: string; children: ReactNode; title?: ReactNode }) {
  return (
    <div tabIndex={className?.includes('overflow-x-auto') ? 0 : undefined} role={className?.includes('overflow-x-auto') ? 'region' : undefined} aria-label={className?.includes('overflow-x-auto') ? 'Scrollable data table' : undefined} className={cn('min-w-0 rounded-xl border border-line bg-surface p-4 shadow-card sm:p-[19px]', className)}>
      {title && <h3 className="mb-3 flex items-center gap-2 text-base font-semibold text-ink">{title}</h3>}
      {children}
    </div>
  );
}

/* ── Tag ────────────────────────────────────────────────── */
type Tone = 'default' | 'info' | 'good' | 'warn' | 'bad';
const tones: Record<Tone, string> = {
  default: 'bg-gray-100 text-ink-muted',
  info: 'bg-blue-50 text-blue-700',
  good: 'bg-emerald-50 text-emerald-700',
  warn: 'bg-amber-50 text-amber-700',
  bad: 'bg-rose-50 text-rose-600',
};
export function Tag({ tone = 'default', children, className }: { tone?: Tone; children: ReactNode; className?: string }) {
  return <span className={cn('inline-block rounded-md px-2.5 py-1 text-sm font-semibold', tones[tone], className)}>{children}</span>;
}

export function DemoBadge({ children = 'MOCK DATA' }: { children?: ReactNode }) {
  return <span className="rounded-md border border-amber-200 bg-amber-50 px-3 py-[5px] text-sm font-semibold tracking-wide text-amber-700">{children}</span>;
}

/* ── Notice (formerly a boxed banner) ───────────────────── */
/**
 * Quiet inline context line: small info icon + muted text, no box.
 * Used for disclaimers that must stay visible without dominating the page.
 */
export function Banner({ children, className }: { children: ReactNode; className?: string }) {
  return (
    <p className={cn('flex items-start gap-2 text-sm leading-relaxed text-ink-muted [&_b]:font-semibold [&_b]:text-ink', className)}>
      <IconInfo size={15} className="mt-[3px] shrink-0 text-ink-dim" />
      <span>{children}</span>
    </p>
  );
}

/* ── Section header ─────────────────────────────────────── */
export function Section({ title, action }: { title: ReactNode; action?: ReactNode }) {
  return (
    <div className="mb-[13px] mt-[25px] flex flex-wrap items-center justify-between gap-x-3 gap-y-2">
      <h2 className="text-lg font-bold tracking-tight text-ink">{title}</h2>
      {action}
    </div>
  );
}

/* ── Stat card ──────────────────────────────────────────── */
export function StatCard({ label, value, sub, valueClass }: { label: ReactNode; value: ReactNode; sub?: ReactNode; valueClass?: string }) {
  return (
    <Card className="relative overflow-hidden [container-type:inline-size]">
      <div className="break-words text-sm font-semibold uppercase tracking-wider text-ink-dim">{label}</div>
      {/* Scales with the card width so long SIM values never wrap. */}
      <div className={cn('mt-2 break-words text-2xl font-bold leading-tight tracking-tight tabular-nums text-ink', valueClass)}>
        {value}
      </div>
      {sub && <div className="mt-1.5 text-xs text-ink-muted">{sub}</div>}
    </Card>
  );
}

export function ScoreBar({ value }: { value: number }) {
  return (
    <div className="h-2 overflow-hidden rounded-lg bg-gray-100">
      <span className="block h-full bg-brand" style={{ width: `${Math.max(0, Math.min(100, value))}%` }} />
    </div>
  );
}

/* ── Form fields ────────────────────────────────────────── */
const inputCls =
  'w-full rounded-[10px] border border-line-strong bg-canvas p-[11px] text-base text-ink outline-none focus:border-blue-600 focus:ring-2 focus:ring-blue-100 tabular-nums';

export function Field({ label, children, className, htmlFor }: { label: ReactNode; children: ReactNode; className?: string; htmlFor?: string }) {
  return (
    <div className={cn('mb-3.5 grid gap-[7px]', className)}>
      <label htmlFor={htmlFor} className="text-sm font-medium text-ink">
        {label}
      </label>
      {children}
    </div>
  );
}

export function Input(props: InputHTMLAttributes<HTMLInputElement>) {
  return <input {...props} className={cn(inputCls, props.className)} />;
}

export function Select(props: SelectHTMLAttributes<HTMLSelectElement>) {
  return <select {...props} className={cn(inputCls, props.className)} />;
}

export function Segmented<T extends string>({
  value,
  options,
  onChange,
  className,
}: {
  value: T;
  options: Array<{ value: T; label: ReactNode; activeClass?: string }>;
  onChange: (v: T) => void;
  className?: string;
}) {
  return (
    <div className={cn('flex gap-1.5 overflow-x-auto pb-0.5 [scrollbar-width:none]', className)} role="tablist">
      {options.map((o) => (
        <button
          key={o.value}
          role="tab"
          aria-selected={value === o.value}
          onClick={() => onChange(o.value)}
          className={cn(
            'shrink-0 whitespace-nowrap rounded-lg border px-[13px] py-[9px] text-sm transition',
            value === o.value ? (o.activeClass ?? 'border-transparent bg-ink text-surface') : 'border-line-strong bg-surface text-ink-muted hover:bg-gray-50 hover:text-ink',
          )}
        >
          {o.label}
        </button>
      ))}
    </div>
  );
}

/* ── Modal ──────────────────────────────────────────────── */
export function Modal({
  title,
  onClose,
  children,
  footer,
  width = 460,
}: {
  title: ReactNode;
  onClose: () => void;
  children: ReactNode;
  footer?: ReactNode;
  width?: number;
}) {
  const titleId = useId();
  const dialogRef = useRef<HTMLDivElement>(null);
  useBodyScrollLock(true);
  useDialogFocus(true, dialogRef);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && onClose();
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose]);

  return (
    <div
      className="fixed inset-0 z-[60] flex items-end justify-center bg-black/50 sm:items-center sm:p-5"
      onMouseDown={(e) => e.target === e.currentTarget && onClose()}
      role="dialog"
      aria-modal="true"
      aria-labelledby={titleId}
    >
      <div ref={dialogRef} tabIndex={-1} className="max-h-[92dvh] w-full overflow-y-auto rounded-t-2xl border border-line bg-surface p-5 pb-[max(1.25rem,env(safe-area-inset-bottom))] shadow-pop sm:rounded-2xl sm:p-6" style={{ maxWidth: width }}>
        <div className="mx-auto -mt-1 mb-3 h-1 w-10 rounded-full bg-gray-200 sm:hidden" aria-hidden />
        <div className="mb-3 flex items-start justify-between gap-3">
          <h2 id={titleId} className="text-lg font-bold text-ink sm:text-xl">{title}</h2>
          <button onClick={onClose} aria-label="Close" className="-m-1.5 grid h-10 w-10 shrink-0 place-items-center rounded-lg text-ink-dim hover:bg-gray-100 hover:text-ink">
            <IconClose />
          </button>
        </div>
        {children}
        {footer && <div className="mt-[18px] flex flex-col-reverse gap-2.5 sm:flex-row sm:flex-wrap sm:justify-end [&>*]:w-full sm:[&>*]:w-auto">{footer}</div>}
      </div>
    </div>
  );
}

export function Note({ children, className }: { children: ReactNode; className?: string }) {
  return <p className={cn('mt-2 text-sm leading-[1.7] text-ink-dim', className)}>{children}</p>;
}

export function Divider() {
  return <hr className="my-[15px] border-0 border-t border-line" />;
}

/** Numbered sequence with a thin connecting rail. */
export function Steps({ items }: { items: Array<ReactNode> }) {
  return (
    <ol className="relative grid gap-4">
      <span className="absolute bottom-3 left-[11px] top-3 w-px bg-line-strong" aria-hidden />
      {items.map((x, i) => (
        <li key={i} className="relative flex items-start gap-3">
          <span className="z-[1] grid h-6 w-6 shrink-0 place-items-center rounded-full border border-line-strong bg-surface text-sm font-semibold tabular-nums text-ink-muted">
            {i + 1}
          </span>
          <span className="pt-0.5 leading-relaxed text-ink">{x}</span>
        </li>
      ))}
    </ol>
  );
}

/** One evidence point: plain text rows separated by hairlines; risk points carry a text label. */
export function Reason({ children, warn }: { children: ReactNode; warn?: boolean }) {
  return (
    <div className="border-b border-line py-3 leading-relaxed text-ink last:border-0">
      {warn && <span className="mr-2 text-sm font-semibold uppercase tracking-[0.06em] text-amber-700">Risk</span>}
      {children}
    </div>
  );
}

/* ── Table helpers ──────────────────────────────────────── */
export const th = 'border-b border-line px-2.5 py-3 text-left text-sm font-semibold uppercase tracking-wider text-ink-dim whitespace-nowrap';
export const td = 'border-b border-line px-2.5 py-3 whitespace-nowrap';
