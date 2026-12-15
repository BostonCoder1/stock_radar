import path from 'node:path';
import { fileURLToPath } from 'node:url';

const isDev = process.env.NODE_ENV !== 'production';
const publicApi = process.env.NEXT_PUBLIC_API_BASE_URL;
const upstream = new URL(process.env.STOCK_RADAR_API_BASE_URL ?? (publicApi?.startsWith('http') ? publicApi : 'http://127.0.0.1:8000/v1'));
if (!['http:', 'https:'].includes(upstream.protocol) || upstream.username || upstream.password) throw new Error('Configure an HTTP(S) backend URL without embedded credentials.');
if (upstream.pathname === '/') upstream.pathname = '/v1';
const backendApi = upstream.toString().replace(/\/$/, '');

/** Origin (scheme + host) of a URL, or null if it is not a valid absolute URL. */
const originOf = (url) => {
  try {
    return new URL(url).origin;
  } catch {
    return null;
  }
};

// The active research views always use the configured API, including its default origin.
const backend = [originOf(backendApi), originOf(process.env.NEXT_PUBLIC_WS_BASE_URL ?? 'ws://localhost:8000/v1/ws')].filter(Boolean);

// TradingView's Advanced Chart widget: one script, then an iframe it opens.
const tradingViewScript = 'https://s3.tradingview.com';
const tradingViewFrames = 'https://s.tradingview.com https://www.tradingview.com https://www.tradingview-widget.com';

/**
 * Content-Security-Policy. Scripts and styles still allow 'unsafe-inline' because the App Router
 * streams inline hydration scripts and the theme script in layout.tsx runs inline; a nonce-based policy
 * would need middleware and would make every page dynamic. Everything else is limited to this site.
 */
const csp = [
  "default-src 'self'",
  `script-src 'self' 'unsafe-inline'${isDev ? " 'unsafe-eval'" : ''} ${tradingViewScript}`,
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data: blob:",
  "font-src 'self' data:",
  `connect-src 'self'${isDev ? ' ws: wss:' : ''}${backend.length ? ` ${backend.join(' ')}` : ''}`,
  `frame-src ${tradingViewFrames}`,
  "frame-ancestors 'none'",
  "object-src 'none'",
  "base-uri 'self'",
  "form-action 'self'",
  ...(isDev ? [] : ['upgrade-insecure-requests']),
].join('; ');

const securityHeaders = [
  { key: 'Content-Security-Policy', value: csp },
  // Never show this site inside another site's frame (clickjacking).
  { key: 'X-Frame-Options', value: 'DENY' },
  { key: 'X-Content-Type-Options', value: 'nosniff' },
  { key: 'Referrer-Policy', value: 'strict-origin-when-cross-origin' },
  // The app never needs these browser features.
  { key: 'Permissions-Policy', value: 'camera=(), microphone=(), geolocation=(), payment=(), usb=(), interest-cohort=()' },
  { key: 'Strict-Transport-Security', value: 'max-age=63072000; includeSubDomains' },
  { key: 'Cross-Origin-Opener-Policy', value: 'same-origin' },
];

/** @type {import('next').NextConfig} */
const nextConfig = {
  reactStrictMode: true,
  env: { NEXT_PUBLIC_HOSTED_DEMO: String(upstream.hostname === 'stock-radar-api-one.vercel.app') },
  poweredByHeader: false,
  // Pin the project root (a stray lockfile in the home folder otherwise confuses Next's root detection).
  outputFileTracingRoot: path.dirname(fileURLToPath(import.meta.url)),
  async rewrites() {
    return [{ source: '/api/stock-radar/v1/:path*', destination: `${backendApi}/:path*` }];
  },
  async headers() {
    return [{ source: '/:path*', headers: securityHeaders }];
  },
};

export default nextConfig;
