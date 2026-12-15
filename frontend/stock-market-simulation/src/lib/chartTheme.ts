import type { ResolvedTheme } from '@/store/useThemeStore';

/** Concrete colours for JS-drawn charts (canvas / SVG attributes cannot read CSS variables). */
export interface ChartPalette {
  background: string;
  text: string;
  grid: string;
  border: string;
  tooltipBg: string;
  tooltipBorder: string;
  tooltipText: string;
  accent: string;
  accentSoft: string;
  up: string;
  down: string;
  upVolume: string;
  downVolume: string;
  /** Alert price lines. */
  alert: string;
}

// Matches the CSS tokens in globals.css (editorial finance palette).
const LIGHT: ChartPalette = {
  background: '#fbfaf7',
  text: '#5f5e58',
  grid: '#ebe8e0',
  border: '#e2dfd6',
  tooltipBg: '#fbfaf7',
  tooltipBorder: '#cfcbc0',
  tooltipText: '#141413',
  accent: '#1f7a4f',
  accentSoft: '#1f7a4f',
  up: '#1f7a4f',
  down: '#b4412f',
  upVolume: 'rgba(31,122,79,.25)',
  downVolume: 'rgba(180,65,47,.25)',
  alert: '#b0781e',
};

// Site palette: warm near-black surfaces, cream text, gold highlights, up green / down coral.
const DARK: ChartPalette = {
  background: '#1d1916',
  text: '#a79e92',
  grid: '#2c2723',
  border: '#2c2723',
  tooltipBg: '#14110f',
  tooltipBorder: '#403a34',
  tooltipText: '#f3eee6',
  accent: '#d9b26a',
  accentSoft: '#d9b26a',
  up: '#6fbf8e',
  down: '#e07a5f',
  upVolume: 'rgba(111,191,142,.3)',
  downVolume: 'rgba(224,122,95,.3)',
  alert: '#d9b26a',
};

export const chartPalette = (theme: ResolvedTheme): ChartPalette => (theme === 'dark' ? DARK : LIGHT);
