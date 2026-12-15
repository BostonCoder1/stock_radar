import type { Config } from 'tailwindcss';

/**
 * Stock Simulation theme: clean fintech, light + dark.
 *
 * Semantic tokens (canvas, surface, ink, line, navy) and the light tint / text
 * shades used across the UI are CSS variables (see globals.css), so the same
 * class names render correctly in both themes. `.dark` on <html> switches them.
 * Every shade the UI uses is listed below, so nothing falls back to Tailwind's
 * default palette; add a shade here (and in globals.css) before using a new one.
 */
const v = (name: string) => `rgb(var(--${name}) / <alpha-value>)`;
const shades = (color: string, keys: number[]) => Object.fromEntries(keys.map((k) => [k, v(`${color}-${k}`)]));

const config: Config = {
  darkMode: 'class',
  content: ['./src/**/*.{ts,tsx}'],
  theme: {
    // Shared readable type scale. Supporting text never drops below 14px.
    fontSize: {
      xs: ['0.875rem', { lineHeight: '1.5' }],
      sm: ['0.875rem', { lineHeight: '1.5' }],
      base: ['1rem', { lineHeight: '1.5' }],
      lg: ['1.125rem', { lineHeight: '1.5' }],
      xl: ['1.25rem', { lineHeight: '1.4' }],
      '2xl': ['1.5rem', { lineHeight: '1.3' }],
      '3xl': ['2rem', { lineHeight: '1.25' }],
      '4xl': ['2.5rem', { lineHeight: '1.15' }],
      '5xl': ['3rem', { lineHeight: '1.1' }],
      '6xl': ['3.75rem', { lineHeight: '1.1' }],
      '7xl': ['4.5rem', { lineHeight: '1.1' }],
      '8xl': ['6rem', { lineHeight: '1.1' }],
      '9xl': ['8rem', { lineHeight: '1.1' }],
    },
    // Crisp corners: nothing softer than 8px (full stays for dots, avatars and round logos).
    borderRadius: { none: '0', sm: '2px', DEFAULT: '4px', md: '4px', lg: '6px', xl: '6px', '2xl': '8px', '3xl': '8px', full: '9999px' },
    extend: {
      colors: {
        canvas: v('canvas'),
        accent: v('accent'),
        brand: { DEFAULT: v('brand'), hover: v('brand-hover'), soft: v('brand-soft'), fg: v('brand-fg') },
        surface: v('surface'),
        navy: { DEFAULT: v('navy'), soft: v('navy-soft') },
        footer: v('footer'),
        ink: { DEFAULT: v('ink'), muted: v('ink-muted'), dim: v('ink-dim') },
        line: { DEFAULT: v('line'), strong: v('line-strong') },
        gray: shades('gray', [50, 100, 200, 300, 900]),
        slate: shades('slate', [100, 300, 700]),
        blue: shades('blue', [50, 100, 200, 300, 500, 600, 700, 800]),
        emerald: shades('emerald', [50, 100, 200, 300, 400, 500, 600, 700, 800]),
        rose: shades('rose', [50, 100, 200, 300, 400, 500, 600, 700]),
        amber: shades('amber', [50, 200, 300, 500, 700]),
        sky: shades('sky', [50, 300, 700]),
        violet: shades('violet', [500]),
      },
      fontFamily: {
        sans: ['var(--font-plex)', 'IBM Plex Sans', 'system-ui', 'Segoe UI', 'sans-serif'],
        // Headlines use the same IBM Plex Sans (no serif on the site).
        display: ['var(--font-plex)', 'IBM Plex Sans', 'system-ui', 'sans-serif'],
        mono: ['var(--font-plex-mono)', 'IBM Plex Mono', 'ui-monospace', 'Consolas', 'monospace'],
      },
      boxShadow: {
        // No drop shadows: separation comes from hairline borders.
        card: 'none',
        pop: 'none',
      },
      keyframes: {
        flashUp: { '0%': { backgroundColor: 'rgba(31,122,79,.12)' }, '100%': { backgroundColor: 'transparent' } },
        flashDown: { '0%': { backgroundColor: 'rgba(180,65,47,.12)' }, '100%': { backgroundColor: 'transparent' } },
      },
      animation: {
        'flash-up': 'flashUp .5s ease-out',
        'flash-down': 'flashDown .5s ease-out',
      },
    },
  },
  plugins: [],
};

export default config;
