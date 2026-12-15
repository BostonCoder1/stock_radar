import type { Metadata, Viewport } from 'next';
import { IBM_Plex_Mono, IBM_Plex_Sans } from 'next/font/google';
import type { ReactNode } from 'react';
import { Toast } from '@/components/ui/Toast';
import { THEME_INIT_SCRIPT } from '@/lib/theme';
import './globals.css';

// Self-hosted at build time by next/font (no runtime request to Google).
// Site type (self-hosted by next/font): IBM Plex Sans for headlines and UI, IBM Plex Mono for prices, tickers and numbers.
const plexSans = IBM_Plex_Sans({ subsets: ['latin'], weight: ['400', '500', '600'], display: 'swap', variable: '--font-plex' });
const plexMono = IBM_Plex_Mono({ subsets: ['latin'], weight: ['400', '500', '600'], display: 'swap', variable: '--font-plex-mono' });

export const metadata: Metadata = {
  title: 'Stock Radar | Financial Research',
  description: 'Evidence-aware financial research and risk-constrained agent analysis.',
};

export const viewport: Viewport = {
  themeColor: [
    { media: '(prefers-color-scheme: light)', color: '#14110f' },
    { media: '(prefers-color-scheme: dark)', color: '#14110f' },
  ],
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    // One dark theme for the whole site; THEME_INIT_SCRIPT keeps it applied before paint.
    <html lang="en" className={`dark theme-burgundy ${plexSans.variable} ${plexMono.variable}`} suppressHydrationWarning>
      <head>
        <script dangerouslySetInnerHTML={{ __html: THEME_INIT_SCRIPT }} />
      </head>
      <body className="min-h-screen bg-canvas font-sans text-ink antialiased">
        {children}
        <Toast />
      </body>
    </html>
  );
}
