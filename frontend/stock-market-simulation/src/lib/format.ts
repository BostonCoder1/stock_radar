const usdFmt = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 2 });
const simFmt = new Intl.NumberFormat('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const intFmt = new Intl.NumberFormat('en-US', { maximumFractionDigits: 0 });

/** Real-world reference values (analyst targets, research quotes). */
export const usd = (n: number): string => usdFmt.format(n);

/** Virtual currency values: "SIM 12,345.67" */
export const sim = (n: number): string => `SIM ${simFmt.format(n)}`;

/** Signed virtual currency: "+SIM 12.30" / "−SIM 4.10" */
export const simSigned = (n: number): string => `${n >= 0 ? '+' : '−'}SIM ${simFmt.format(Math.abs(n))}`;

export const pct = (n: number, digits = 2): string => `${n >= 0 ? '+' : '−'}${Math.abs(n).toFixed(digits)}%`;

export const int = (n: number): string => intFmt.format(n);

export const time = (iso: string): string =>
  new Date(iso).toLocaleTimeString('en-US', { hour12: false, hour: '2-digit', minute: '2-digit', second: '2-digit' });

export const dateTime = (iso: string): string => new Date(iso).toLocaleString('en-US');

export const tone = (n: number): 'text-emerald-600' | 'text-rose-600' | 'text-ink-muted' =>
  n > 0 ? 'text-emerald-600' : n < 0 ? 'text-rose-600' : 'text-ink-muted';
