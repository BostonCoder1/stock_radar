/**
 * The site has a single dark theme (burgundy canvas, warm cream text), so there is no theme switch.
 * Charts and widgets that draw with JS colours still ask for the resolved theme through this hook.
 */
export type ResolvedTheme = 'light' | 'dark';

export const useResolvedTheme = (): ResolvedTheme => 'dark';
