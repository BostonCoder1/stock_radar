import {
  IconChart,
  IconCode,
  IconList,
  IconOverview,
  IconResearch,
  IconBot,
  IconShield,
} from '@/components/ui/icons';

export const MAIN_NAV = [
  { href: '/overview', label: 'Dashboard', Icon: IconOverview },
  { href: '/research', label: 'Stock Research', Icon: IconResearch },
  { href: '/agents', label: 'Agent Analysis', Icon: IconBot },
  { href: '/autonomous-trading', label: 'Autonomous Trading', Icon: IconBot },
  { href: '/paper-trading', label: 'Paper Trading', Icon: IconResearch },
  { href: '/portfolios', label: 'Paper Portfolio', Icon: IconList },
  { href: '/backtesting', label: 'Experiments', Icon: IconChart },
  { href: '/data-quality', label: 'Data Quality', Icon: IconShield },
  { href: '/activity', label: 'Execution History', Icon: IconList },
] as const;

export const ACCOUNT_NAV = [
  { href: '/settings', label: 'Settings', Icon: IconCode },
] as const;

export const WORKSPACE_NAV = [...MAIN_NAV, ...ACCOUNT_NAV] as const;
