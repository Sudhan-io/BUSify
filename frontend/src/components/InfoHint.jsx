import React, { useId } from 'react';

export default function InfoHint({ text, className = '' }) {
  const tooltipId = useId();
  if (!text) return null;
  return (
    <span
      className={`info-hint ${className}`}
      tabIndex={0}
      aria-describedby={tooltipId}
    >
      <span className="hint-trigger" aria-hidden="true">?</span>
      <span id={tooltipId} role="tooltip" className="hint-box">{text}</span>
    </span>
  );
}
