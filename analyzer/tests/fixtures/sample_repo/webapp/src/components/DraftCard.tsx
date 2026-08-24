/** Presentational card for a single draft. */

import React from "react";

import type { Draft } from "../services/draftService";

export interface DraftCardProps {
  draft: Draft;
  onSelect?: (id: string) => void;
}

/** Render a weight in kilograms with one decimal. */
export function formatWeight(weightKg: number): string {
  return `${weightKg.toFixed(1)} kg`;
}

/** Card showing a draft's identifier and weight. */
export function DraftCard({ draft, onSelect }: DraftCardProps): React.ReactElement {
  const handleClick = (): void => {
    if (onSelect) {
      onSelect(draft.id);
    }
  };

  return (
    <article className="draft-card" onClick={handleClick}>
      <h3>{draft.id}</h3>
      <p>{formatWeight(draft.weightKg)}</p>
    </article>
  );
}

export default DraftCard;
