'use client';

import { useEffect } from 'react';
import { cn } from '@/lib/cn';
import { useUiStore } from '@/store/useUiStore';

export function Toast() {
  const toast = useUiStore((s) => s.toast);
  const clear = useUiStore((s) => s.clearToast);

  useEffect(() => {
    if (!toast) return;
    const t = setTimeout(clear, 3500);
    return () => clearTimeout(t);
  }, [toast, clear]);

  if (!toast) return null;
  return (
    <div
      role="status"
      aria-live="polite"
      className={cn(
        'fixed inset-x-4 bottom-20 z-[70] rounded-xl border px-4 py-3 font-medium shadow-pop sm:inset-x-auto sm:bottom-6 sm:left-6 sm:max-w-[420px] sm:px-5 sm:py-3.5',
        toast.bad ? 'border-rose-200 bg-rose-50 text-rose-700' : 'border-line-strong bg-surface text-ink',
      )}
    >
      {toast.message}
    </div>
  );
}
