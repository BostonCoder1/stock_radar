/** Shared (server + client) theme constants. */

/** Inline <head> script: the site has one dark theme, so it is always applied before first paint. */
export const THEME_INIT_SCRIPT = `document.documentElement.classList.add('dark','theme-burgundy');`;
