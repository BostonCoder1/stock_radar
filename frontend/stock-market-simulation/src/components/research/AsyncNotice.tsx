import { Card } from '@/components/ui/primitives';
export function LoadingNotice({ children = 'Loading backend data…' }: { children?: React.ReactNode }) {
  return <Card><p role="status" aria-live="polite" aria-busy="true" className="text-base text-ink-muted">{children}</p></Card>;
}
export function ErrorNotice({ message, retry }: { message: string; retry?: () => void }) {
  return <Card><p role="alert" className="text-base text-rose-600">{message}</p>{retry && <button type="button" className="mt-3 min-h-11 text-sm font-semibold underline" onClick={retry}>Retry</button>}</Card>;
}
