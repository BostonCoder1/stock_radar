/**
 * Synthetic fixtures. Every price, analyst target, firm attribution, date and
 * investor activity here is fabricated UI data: not real research.
 */
import type { Alert, InvestorActivity, Position, StockResearch } from '@/types/trading';

type Fixture = Omit<StockResearch, 'asOf'> & { price: number };

export const STOCK_FIXTURES: Record<string, Fixture> = {
  MSFT: {
    symbol: 'MSFT', name: 'Microsoft', price: 462.18,
    fundamentalScore: 88, technicalScore: 74, riskScore: 21, signal: 'BUY',
    fundamentalEvidence: [
      'Consistent operating cash flow and recurring revenue support quality.',
      'Cloud demand offers a multi-year growth driver.',
      'Valuation is above historical mid-cycle levels.',
    ],
    technicalEvidence: [
      'Price is above the illustrative 200-day moving average.',
      'Momentum is positive but not at a breakout confirmation.',
    ],
    critic: 'A premium valuation could compress if cloud growth slows.',
    analysts: [
      { firm: 'Morgan Stanley', rating: 'Overweight', target: 525, date: '2026-10-14' },
      { firm: 'Goldman Sachs', rating: 'Buy', target: 510, date: '2026-10-08' },
      { firm: 'JPMorgan', rating: 'Overweight', target: 540, date: '2026-10-19' },
      { firm: 'UBS', rating: 'Neutral', target: 470, date: '2026-10-09' },
      { firm: 'Barclays', rating: 'Overweight', target: 505, date: '2026-10-22' },
    ],
  },
  NVDA: {
    symbol: 'NVDA', name: 'NVIDIA', price: 185.42,
    fundamentalScore: 84, technicalScore: 81, riskScore: 47, signal: 'WATCH',
    fundamentalEvidence: [
      'High growth and margin strength in the illustrative model.',
      'Demand concentration and supply constraints raise uncertainty.',
    ],
    technicalEvidence: [
      'Positive relative strength is accompanied by higher volatility.',
      'Momentum is extended relative to the model baseline.',
    ],
    critic: 'The investment thesis is sensitive to capex cycles and crowded positioning.',
    analysts: [
      { firm: 'Goldman Sachs', rating: 'Buy', target: 220, date: '2026-10-09' },
      { firm: 'Morgan Stanley', rating: 'Overweight', target: 215, date: '2026-10-17' },
      { firm: 'JPMorgan', rating: 'Overweight', target: 205, date: '2026-10-11' },
      { firm: 'UBS', rating: 'Buy', target: 235, date: '2026-10-21' },
      { firm: 'Barclays', rating: 'Equal Weight', target: 180, date: '2026-10-03' },
    ],
  },
  GOOGL: {
    symbol: 'GOOGL', name: 'Alphabet', price: 218.65,
    fundamentalScore: 86, technicalScore: 68, riskScore: 30, signal: 'BUY',
    fundamentalEvidence: [
      'Strong advertising cash generation and infrastructure capabilities.',
      'AI investment increases capital expenditure.',
    ],
    technicalEvidence: ['Constructive long-term trend, mixed short-term momentum.'],
    critic: 'Regulatory and AI competition risks are material.',
    analysts: [
      { firm: 'JPMorgan', rating: 'Overweight', target: 250, date: '2026-10-12' },
      { firm: 'Morgan Stanley', rating: 'Overweight', target: 245, date: '2026-10-15' },
      { firm: 'UBS', rating: 'Buy', target: 260, date: '2026-10-21' },
      { firm: 'Barclays', rating: 'Equal Weight', target: 220, date: '2026-10-02' },
      { firm: 'Goldman Sachs', rating: 'Buy', target: 255, date: '2026-10-23' },
    ],
  },
  META: {
    symbol: 'META', name: 'Meta Platforms', price: 642.55,
    fundamentalScore: 82, technicalScore: 53, riskScore: 39, signal: 'WAIT',
    fundamentalEvidence: [
      'Advertising profitability remains attractive in the model.',
      'High infrastructure spending can weigh on near-term free cash flow.',
    ],
    technicalEvidence: ['Sideways momentum; no strong entry confirmation.'],
    critic: 'Regulation and aggressive capital allocation may change returns.',
    analysts: [
      { firm: 'Morgan Stanley', rating: 'Overweight', target: 740, date: '2026-10-18' },
      { firm: 'Goldman Sachs', rating: 'Buy', target: 725, date: '2026-10-11' },
      { firm: 'UBS', rating: 'Neutral', target: 660, date: '2026-10-20' },
      { firm: 'JPMorgan', rating: 'Overweight', target: 710, date: '2026-10-06' },
      { firm: 'Barclays', rating: 'Equal Weight', target: 680, date: '2026-10-22' },
    ],
  },
  AAPL: {
    symbol: 'AAPL', name: 'Apple', price: 238.4,
    fundamentalScore: 80, technicalScore: 61, riskScore: 26, signal: 'WAIT',
    fundamentalEvidence: [
      'Services revenue mix supports margin stability in the model.',
      'Hardware upgrade cycles drive uneven growth.',
    ],
    technicalEvidence: ['Range-bound price action near the illustrative 50-day average.'],
    critic: 'Growth depends on upgrade cycles and regulatory pressure on app-store fees.',
    analysts: [
      { firm: 'Morgan Stanley', rating: 'Overweight', target: 265, date: '2026-10-16' },
      { firm: 'Goldman Sachs', rating: 'Neutral', target: 240, date: '2026-10-10' },
      { firm: 'JPMorgan', rating: 'Overweight', target: 270, date: '2026-10-20' },
      { firm: 'UBS', rating: 'Neutral', target: 235, date: '2026-10-07' },
      { firm: 'Barclays', rating: 'Underweight', target: 205, date: '2026-10-21' },
    ],
  },
  AMZN: {
    symbol: 'AMZN', name: 'Amazon', price: 204.7,
    fundamentalScore: 83, technicalScore: 70, riskScore: 33, signal: 'BUY',
    fundamentalEvidence: [
      'Cloud and advertising segments lift blended margins in the model.',
      'Retail operating leverage is improving but remains cyclical.',
    ],
    technicalEvidence: ['Higher lows over the illustrative quarter; momentum positive.'],
    critic: 'Consumer slowdown and heavy capex could pressure free cash flow.',
    analysts: [
      { firm: 'Morgan Stanley', rating: 'Overweight', target: 240, date: '2026-10-13' },
      { firm: 'Goldman Sachs', rating: 'Buy', target: 245, date: '2026-10-09' },
      { firm: 'JPMorgan', rating: 'Overweight', target: 235, date: '2026-10-18' },
      { firm: 'UBS', rating: 'Buy', target: 250, date: '2026-10-22' },
      { firm: 'Barclays', rating: 'Overweight', target: 230, date: '2026-10-04' },
    ],
  },
  TSLA: {
    symbol: 'TSLA', name: 'Tesla', price: 251.9,
    fundamentalScore: 58, technicalScore: 64, riskScore: 71, signal: 'WATCH',
    fundamentalEvidence: [
      'Automotive margins have compressed in the illustrative model.',
      'Energy storage is a growing but small contributor.',
    ],
    technicalEvidence: ['High realized volatility; wide swings around the trend.'],
    critic: 'Valuation embeds optimistic autonomy assumptions; execution risk is high.',
    analysts: [
      { firm: 'Morgan Stanley', rating: 'Overweight', target: 310, date: '2026-10-15' },
      { firm: 'Goldman Sachs', rating: 'Neutral', target: 250, date: '2026-10-12' },
      { firm: 'JPMorgan', rating: 'Underweight', target: 160, date: '2026-10-19' },
      { firm: 'UBS', rating: 'Sell', target: 190, date: '2026-10-08' },
      { firm: 'Barclays', rating: 'Equal Weight', target: 255, date: '2026-10-23' },
    ],
  },
  AMD: {
    symbol: 'AMD', name: 'Advanced Micro Devices', price: 156.3,
    fundamentalScore: 76, technicalScore: 72, riskScore: 44, signal: 'WATCH',
    fundamentalEvidence: [
      'Data-center share gains support revenue growth in the model.',
      'Gross margin trails the segment leader.',
    ],
    technicalEvidence: ['Recovering from an illustrative pullback; momentum turning up.'],
    critic: 'Competitive intensity in accelerators may cap pricing power.',
    analysts: [
      { firm: 'Morgan Stanley', rating: 'Equal Weight', target: 170, date: '2026-10-14' },
      { firm: 'Goldman Sachs', rating: 'Buy', target: 190, date: '2026-10-11' },
      { firm: 'JPMorgan', rating: 'Overweight', target: 185, date: '2026-10-17' },
      { firm: 'UBS', rating: 'Buy', target: 195, date: '2026-10-20' },
      { firm: 'Barclays', rating: 'Overweight', target: 180, date: '2026-10-05' },
    ],
  },
};

/* ── Additional symbols (compact synthetic fixtures) ────────────────────── */

const FIRMS = ['Morgan Stanley', 'Goldman Sachs', 'JPMorgan', 'UBS', 'Barclays'] as const;
const RATING = { BUY: 'Buy', WATCH: 'Overweight', WAIT: 'Neutral', SELL: 'Underweight' } as const;

/** Builds a fixture with illustrative analyst targets spread around `upside`. */
function compact(
  symbol: string,
  name: string,
  price: number,
  [fundamentalScore, technicalScore, riskScore]: [number, number, number],
  signal: Fixture['signal'],
  thesis: string,
  technical: string,
  critic: string,
  upside: number,
): Fixture {
  const spread = [1.04, 0.98, 1.08, 0.94, 1.0];
  return {
    symbol, name, price, fundamentalScore, technicalScore, riskScore, signal,
    fundamentalEvidence: [thesis, 'Illustrative model inputs only; replace with backend factor data.'],
    technicalEvidence: [technical],
    critic,
    analysts: FIRMS.map((firm, i) => ({
      firm,
      rating: i === 3 ? 'Neutral' : RATING[signal],
      target: Math.round(price * (1 + upside) * (spread[i] ?? 1)),
      date: `2026-10-${String(6 + i * 4).padStart(2, '0')}`,
    })),
  };
}

const MORE: Fixture[] = [
  compact('NFLX', 'Netflix', 712.4, [79, 72, 33], 'WATCH', 'Subscriber growth and pricing power support margins.', 'Trend is up with periodic sharp pullbacks.', 'Content spend could pressure free cash flow.', 0.08),
  compact('AVGO', 'Broadcom', 172.3, [83, 78, 38], 'BUY', 'Diversified semiconductor and software cash flows.', 'Momentum is positive above the illustrative 50-day average.', 'Acquisition integration adds execution risk.', 0.12),
  compact('ORCL', 'Oracle', 168.9, [76, 69, 30], 'WATCH', 'Cloud infrastructure backlog is growing in the model.', 'Price is consolidating near prior highs.', 'Capex intensity is rising faster than revenue.', 0.07),
  compact('CRM', 'Salesforce', 312.6, [74, 61, 29], 'WAIT', 'Recurring revenue with improving operating margin.', 'Range-bound price action without clear direction.', 'Seat-based growth may slow as AI tools change pricing.', 0.06),
  compact('ADBE', 'Adobe', 498.2, [77, 52, 27], 'WAIT', 'High gross margins and sticky creative subscriptions.', 'Below the illustrative 200-day moving average.', 'Generative AI competition could compress pricing.', 0.1),
  compact('INTC', 'Intel', 24.8, [48, 41, 63], 'SELL', 'Turnaround plan depends on foundry execution.', 'Downtrend remains intact in the model.', 'Market share losses could continue during the transition.', -0.04),
  compact('JPM', 'JPMorgan Chase', 241.7, [82, 71, 24], 'BUY', 'Diversified earnings and strong capital ratios.', 'Steady uptrend with low realized volatility.', 'Credit costs could rise in a slowdown.', 0.07),
  compact('BAC', 'Bank of America', 44.9, [71, 63, 31], 'WATCH', 'Deposit base benefits from higher rates.', 'Price is testing resistance in the model.', 'Net interest income is sensitive to rate cuts.', 0.08),
  compact('V', 'Visa', 318.4, [87, 70, 18], 'BUY', 'Network effects and high incremental margins.', 'Trend is positive with shallow pullbacks.', 'Regulatory pressure on interchange fees.', 0.09),
  compact('MA', 'Mastercard', 528.1, [86, 68, 19], 'BUY', 'Cross-border volume growth supports revenue.', 'Momentum is positive but extended.', 'Valuation already reflects steady growth.', 0.08),
  compact('WMT', 'Walmart', 92.6, [78, 75, 16], 'BUY', 'Scale advantages and growing e-commerce mix.', 'Strong relative strength versus the market.', 'Thin retail margins leave little room for error.', 0.06),
  compact('COST', 'Costco', 941.3, [84, 66, 20], 'WATCH', 'Membership fee income is highly predictable.', 'Price is near highs with slowing momentum.', 'Premium valuation limits upside.', 0.05),
  compact('KO', 'Coca-Cola', 69.8, [73, 55, 14], 'WAIT', 'Global brand with stable dividend coverage.', 'Low-volatility sideways trend.', 'Currency headwinds affect reported growth.', 0.05),
  compact('DIS', 'Walt Disney', 112.5, [66, 58, 36], 'WAIT', 'Parks and streaming profitability are improving.', 'Recovering from a long downtrend.', 'Linear TV decline offsets streaming gains.', 0.12),
  compact('XOM', 'Exxon Mobil', 118.2, [70, 57, 34], 'WAIT', 'Low-cost production supports cash returns.', 'Tracks commodity prices; no clear trend.', 'Earnings are exposed to oil price swings.', 0.06),
  compact('JNJ', 'Johnson & Johnson', 158.7, [75, 50, 17], 'WAIT', 'Diversified healthcare with a strong balance sheet.', 'Below the illustrative 200-day average.', 'Litigation outcomes remain uncertain.', 0.07),
];
for (const fx of MORE) STOCK_FIXTURES[fx.symbol] = fx;

export const INITIAL_POSITIONS: Position[] = [
  { symbol: 'MSFT', shares: 12, avgCost: 420 },
  { symbol: 'GOOGL', shares: 18, avgCost: 196 },
  { symbol: 'NVDA', shares: 20, avgCost: 160 },
];

export const INVESTOR_ACTIVITY: InvestorActivity[] = [
  { investor: 'Berkshire Hathaway', change: 'Illustrative increase', period: '2026 Q2', filed: '2026-08-14', interpretation: 'Reported share-count increase; motive unknown' },
  { investor: 'Pershing Square', change: 'Illustrative decrease', period: '2026 Q2', filed: '2026-08-14', interpretation: 'Reported share-count decrease; motive unknown' },
  { investor: 'Value-focused fund', change: 'Illustrative unchanged', period: '2026 Q2', filed: '2026-08-14', interpretation: 'No reported change in sampled holdings' },
];

export const INITIAL_ALERTS: Alert[] = [
  { id: 'al_1', symbol: 'MSFT', condition: 'Fundamental score ≥ 85', reason: 'Quality factor crossed the demonstration threshold.', date: 'Oct 31, 2026', triggered: true },
  { id: 'al_2', symbol: 'NVDA', condition: 'Risk score > 40', reason: 'High concentration and volatility triggered the demo risk gate.', date: 'Oct 30, 2026', triggered: true },
];

export const BACKTEST_RETURNS: Record<string, number> = {
  'Buy and hold': 13.4,
  'Moving-average crossover': 15.2,
  'RSI mean reversion': 11.8,
  Momentum: 18.6,
};
