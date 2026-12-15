/** Lightweight SVG sparkline for dense HUD spots (no chart lib overhead). */
export function Sparkline({
  values,
  width = 120,
  height = 32,
  color,
  stretch = false,
}: {
  values: number[];
  width?: number;
  height?: number;
  /** Fixed stroke colour; defaults to green/rose by direction. */
  color?: string;
  /** Fill the parent width (CSS-sized) instead of using fixed pixel dimensions. */
  stretch?: boolean;
}) {
  if (values.length < 2) return <svg width={width} height={height} aria-hidden />;
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min || 1;
  const pts = values
    .map((v, i) => `${((i / (values.length - 1)) * width).toFixed(1)},${(height - ((v - min) / span) * (height - 4) - 2).toFixed(1)}`)
    .join(' ');
  const up = (values[values.length - 1] ?? 0) >= (values[0] ?? 0);
  return (
    <svg
      width={stretch ? '100%' : width}
      height={height}
      viewBox={`0 0 ${width} ${height}`}
      preserveAspectRatio={stretch ? 'none' : undefined}
      aria-hidden
    >
      <polyline
        points={pts}
        fill="none"
        stroke={color ?? (up ? 'rgb(var(--emerald-600))' : 'rgb(var(--rose-600))')}
        strokeWidth="1.8"
        strokeLinejoin="round"
        vectorEffect={stretch ? 'non-scaling-stroke' : undefined}
      />
    </svg>
  );
}
