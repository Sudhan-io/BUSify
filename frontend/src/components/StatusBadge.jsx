import React from 'react';
import { Check, AlertCircle, AlertTriangle, HelpCircle, Clock } from 'lucide-react';

const STATUS_CONFIGS = {
  LOW: {
    label: 'Low Volume',
    badgeClass: 'badge-sage',
    icon: Check,
  },
  MODERATE: {
    label: 'Moderate',
    badgeClass: 'badge-yellow',
    icon: AlertCircle,
  },
  HIGH: {
    label: 'High Volume',
    badgeClass: 'badge-coral',
    icon: AlertTriangle,
  },
  BUSY: {
    label: 'High Volume',
    badgeClass: 'badge-coral',
    icon: AlertTriangle,
  },
  OVERCROWDED: {
    label: 'Overcrowded',
    badgeClass: 'badge-rose',
    icon: AlertTriangle,
  },
  OPERATIONAL: {
    label: 'Operational',
    badgeClass: 'badge-sage',
    icon: Check,
  },
  OPTIMAL: {
    label: 'Optimal',
    badgeClass: 'badge-sage',
    icon: Check,
  },
  CHECKING: {
    label: 'Checking…',
    badgeClass: 'badge-blue',
    icon: Clock,
  },
  UNKNOWN: {
    label: 'Unknown',
    badgeClass: 'badge-blue',
    icon: HelpCircle,
  },
};

export default function StatusBadge({ status, size = 'sm' }) {
  const normalized = status ? String(status).trim().toUpperCase() : 'UNKNOWN';
  const cfg = STATUS_CONFIGS[normalized] || {
    label: normalized || 'Unknown',
    badgeClass: 'badge-blue',
    icon: HelpCircle,
  };
  const Icon = cfg.icon;

  return (
    <span className={`badge ${cfg.badgeClass} ${size === 'lg' ? 'py-1 px-2.5 text-xs' : 'py-0.5 px-2 text-[10px]'}`}>
      <Icon className={size === 'lg' ? 'h-3.5 w-3.5' : 'h-3 w-3'} />
      <span>{cfg.label}</span>
    </span>
  );
}
