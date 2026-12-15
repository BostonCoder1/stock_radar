/**
 * The switchboard. UI code imports `tradingService` and nothing else from
 * /services. NEXT_PUBLIC_USE_MOCK_DATA decides which adapter is live.
 */
import { env } from '@/config/env';
import type { TradingAdapter } from './adapter';
import { fastApiAdapter } from './fastApiAdapter';
import { mockAdapter } from './mockAdapter';

export const tradingService: TradingAdapter = env.useMockData ? mockAdapter : fastApiAdapter;

export type { TradingAdapter } from './adapter';
