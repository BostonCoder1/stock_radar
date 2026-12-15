'use client';

import { useState } from 'react';
import { Card } from '@/components/ui/primitives';
import type { PriceRecord } from '@/services/stockRadarApi';
import { CartesianGrid, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts';

export function HistoricalPriceChart({ records }: { records: PriceRecord[] }) {
  const [axisWidth, setAxisWidth] = useState(72);
  if (records.length === 0) return <Card title="Historical close">No stored observations are available for this security.</Card>;
  const label = records[0]?.data_label;
  return (
    <Card title="Historical close">
      <div className="h-[280px] w-full sm:h-[340px]" role="region" aria-label="Historical closing prices in USD">
        <ResponsiveContainer width="100%" height="100%" onResize={() => setAxisWidth(Math.ceil(Number.parseFloat(getComputedStyle(document.documentElement).fontSize) * 4.5))}>
          <LineChart accessibilityLayer data={records} margin={{ top: 8, right: 14, bottom: 8, left: 0 }}>
            <CartesianGrid strokeDasharray="3 3" stroke="rgb(var(--line))" />
            <XAxis dataKey="session_date" tick={{ fontSize: '0.875rem' }} minTickGap={20} />
            <YAxis domain={['auto', 'auto']} tick={{ fontSize: '0.875rem' }} width={axisWidth} />
            <Tooltip formatter={(value) => [`$${Number(value).toFixed(2)}`, 'Close']} />
            <Line type="monotone" dataKey="close" stroke="rgb(var(--brand))" strokeWidth={2} dot={{ r: 3 }} isAnimationActive={false} />
          </LineChart>
        </ResponsiveContainer>
      </div>
      <p className="mt-2 text-xs text-ink-muted">{label ? `${label}. The prices are actual stored observations; availability and identity are provisional assumptions, not certified evidence.` : 'Prices are unadjusted stored observations, not live quotes. Canonical PIT_UNKNOWN rows are not certified historical evidence; research assumptions are separate.'}</p>
    </Card>
  );
}
