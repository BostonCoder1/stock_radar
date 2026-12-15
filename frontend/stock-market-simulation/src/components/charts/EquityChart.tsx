'use client';

import { Area, AreaChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts';
import { chartPalette } from '@/lib/chartTheme';
import { sim, time } from '@/lib/format';
import { useResolvedTheme } from '@/store/useThemeStore';
import type { EquityPoint } from '@/store/useTradingStore';

/** `className` sets the height (e.g. responsive classes); otherwise `height` in px is used. */
export function EquityChart({ data, height = 230, className }: { data: EquityPoint[]; height?: number; className?: string }) {
  const box = className ? { className } : { style: { height } };
  const pal = chartPalette(useResolvedTheme());
  if (data.length < 2) {
    return (
      <div {...box} aria-busy="true">
        <div className="grid h-full place-items-center rounded-lg bg-gray-50 text-sm text-ink-dim">
          Waiting for live prices
        </div>
      </div>
    );
  }
  const first = data[0]?.equity ?? 0;
  const last = data[data.length - 1]?.equity ?? 0;
  const color = last >= first ? pal.accent : pal.down;

  return (
    <div {...box}>
      <ResponsiveContainer width="100%" height="100%">
        <AreaChart data={data} margin={{ top: 8, right: 8, left: 0, bottom: 0 }}>
          <CartesianGrid stroke={pal.grid} strokeDasharray="3 6" vertical={false} />
          <XAxis
            dataKey="t"
            type="number"
            domain={['dataMin', 'dataMax']}
            tickFormatter={(t: number) => time(new Date(t).toISOString())}
            stroke={pal.text}
            fontSize={14}
            tickLine={false}
            axisLine={false}
            minTickGap={60}
          />
          <YAxis
            domain={['auto', 'auto']}
            tickFormatter={(v: number) => `${(v / 1000).toFixed(1)}k`}
            stroke={pal.text}
            fontSize={14}
            width={58}
            tickLine={false}
            axisLine={false}
          />
          <Tooltip
            contentStyle={{ background: pal.tooltipBg, border: `1px solid ${pal.tooltipBorder}`, borderRadius: 12, color: pal.tooltipText, boxShadow: '0 12px 30px -12px rgba(0,0,0,.3)' }}
            labelFormatter={(t: number) => time(new Date(t).toISOString())}
            formatter={(v: number) => [sim(v), 'Total equity']}
          />
          <Area type="monotone" dataKey="equity" stroke={color} strokeWidth={2} fill={color} fillOpacity={0.08} isAnimationActive={false} />
        </AreaChart>
      </ResponsiveContainer>
    </div>
  );
}
