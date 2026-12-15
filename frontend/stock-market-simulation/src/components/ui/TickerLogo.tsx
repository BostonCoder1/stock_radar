import { cn } from '@/lib/cn';
import { TICKER_LOGOS } from '@/lib/tickerLogos';

/**
 * Round company logo for a ticker. Brand shapes come from `TICKER_LOGOS` (Simple Icons, CC0);
 * Microsoft's four squares are drawn here; anything else falls back to a monogram tile.
 * The tile is always white so brand colours read the same in light and dark mode.
 */
export function TickerLogo({ symbol, size = 32, className }: { symbol: string; size?: number; className?: string }) {
  const logo = TICKER_LOGOS[symbol];
  const box = cn('grid shrink-0 place-items-center overflow-hidden rounded-full border border-line', className);
  const inner = Math.round(size * 0.56);

  if (symbol === 'MSFT') {
    return (
      <span className={cn(box, 'bg-white')} style={{ width: size, height: size }} aria-hidden>
        <svg width={inner} height={inner} viewBox="0 0 24 24">
          <rect x="1" y="1" width="10.5" height="10.5" fill="#F25022" />
          <rect x="12.5" y="1" width="10.5" height="10.5" fill="#7FBA00" />
          <rect x="1" y="12.5" width="10.5" height="10.5" fill="#00A4EF" />
          <rect x="12.5" y="12.5" width="10.5" height="10.5" fill="#FFB900" />
        </svg>
      </span>
    );
  }
  if (logo) {
    return (
      <span className={cn(box, 'bg-white')} style={{ width: size, height: size }} aria-hidden>
        <svg width={inner} height={inner} viewBox="0 0 24 24" fill={logo.hex}>
          <path d={logo.path} />
        </svg>
      </span>
    );
  }
  return (
    <span
      className={cn(box, 'bg-gray-100 font-bold text-ink-muted')}
      style={{ width: size, height: size, fontSize: Math.max(9, Math.round(size * (symbol.length > 3 ? 0.26 : 0.32))) }}
      aria-hidden
    >
      {symbol.slice(0, 4)}
    </span>
  );
}
