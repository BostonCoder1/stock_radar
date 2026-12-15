'use client';

import { create } from 'zustand';
import type { Side } from '@/types/trading';

interface Toast {
  id: number;
  message: string;
  bad: boolean;
}

interface OrderTicket {
  symbol: string;
  side: Side;
  qty?: number;
}

export type OverlayTab = 'portfolio' | 'watchlist';

interface UiState {
  overlayOpen: boolean;
  /** Mobile / tablet navigation drawer. */
  navOpen: boolean;
  overlayMinimized: boolean;
  overlayTab: OverlayTab;
  selectedSymbol: string;
  orderTicket: OrderTicket | null;
  upgradeFeature: string | null;
  toast: Toast | null;

  setOverlayOpen: (open: boolean) => void;
  setNavOpen: (open: boolean) => void;
  toggleOverlay: () => void;
  toggleMinimized: () => void;
  setOverlayTab: (tab: OverlayTab) => void;
  selectSymbol: (symbol: string) => void;
  openOrder: (ticket: OrderTicket) => void;
  closeOrder: () => void;
  showUpgrade: (feature: string) => void;
  closeUpgrade: () => void;
  notify: (message: string, bad?: boolean) => void;
  clearToast: () => void;
}

export const useUiStore = create<UiState>((set) => ({
  // Closed by default; WorkspaceShell opens it on wide screens after mount.
  overlayOpen: false,
  navOpen: false,
  overlayMinimized: false,
  overlayTab: 'portfolio',
  selectedSymbol: 'MSFT',
  orderTicket: null,
  upgradeFeature: null,
  toast: null,

  setOverlayOpen: (overlayOpen) => set({ overlayOpen }),
  setNavOpen: (navOpen) => set({ navOpen }),
  toggleOverlay: () => set((s) => ({ overlayOpen: !s.overlayOpen })),
  toggleMinimized: () => set((s) => ({ overlayMinimized: !s.overlayMinimized })),
  setOverlayTab: (overlayTab) => set({ overlayTab, overlayMinimized: false }),
  selectSymbol: (selectedSymbol) => set({ selectedSymbol }),
  openOrder: (orderTicket) => set({ orderTicket }),
  closeOrder: () => set({ orderTicket: null }),
  showUpgrade: (upgradeFeature) => set({ upgradeFeature }),
  closeUpgrade: () => set({ upgradeFeature: null }),
  notify: (message, bad = false) => set({ toast: { id: Date.now(), message, bad } }),
  clearToast: () => set({ toast: null }),
}));
