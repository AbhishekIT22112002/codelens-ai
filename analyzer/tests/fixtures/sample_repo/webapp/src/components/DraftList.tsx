/** Container component that loads drafts and renders one `DraftCard` each. */

import React from "react";

import { DraftCard } from "./DraftCard";
import { draftService, type Draft } from "../services/draftService";

export interface DraftListProps {
  onSelect?: (id: string) => void;
}

/** List every draft returned by the drafts API. */
export function DraftList({ onSelect }: DraftListProps): React.ReactElement {
  const [drafts, setDrafts] = React.useState<Draft[]>([]);

  React.useEffect(() => {
    let cancelled = false;
    draftService.listDrafts().then((loaded) => {
      if (!cancelled) {
        setDrafts(loaded);
      }
    });
    return () => {
      cancelled = true;
    };
  }, []);

  return (
    <section className="draft-list">
      {drafts.map((draft) => (
        <DraftCard key={draft.id} draft={draft} onSelect={onSelect} />
      ))}
    </section>
  );
}

export default DraftList;
