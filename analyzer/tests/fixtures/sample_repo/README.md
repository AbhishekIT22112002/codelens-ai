# sample_repo

A miniature, deliberately *un-runnable* repository used as the golden input for the
CodeLens analyzer test suite. Nothing here is imported or executed — the analyzer only
parses it.

It is small on purpose but covers the shapes the engine must handle:

| Shape                                   | Where                                                     |
| --------------------------------------- | --------------------------------------------------------- |
| Class hierarchy (3 levels)              | `pyapp/models/base.py` -> `draft.py` (`BaseModel` -> `Draft` -> `PriorityDraft`) |
| Cross-file imports                      | `pyapp/services/*`, `webapp/src/**`                       |
| Import cycle                            | `pyapp/services/draft_service.py` <-> `pyapp/services/notifier.py` |
| FastAPI router                          | `pyapp/api/routes.py`                                     |
| Express router                          | `webapp/src/server/routes.ts`                             |
| React component used by another         | `webapp/src/components/DraftCard.tsx` used by `DraftList.tsx` |
| TypeScript class hierarchy              | `webapp/src/services/apiClient.ts` (`BaseClient` -> `ApiClient`) |
| Tests linked to their targets           | `tests/test_draft_service.py`, `webapp/src/__tests__/DraftCard.test.tsx` |
| Symbol-less file (file-window chunking) | `webapp/package.json`, `pyapp/models/__init__.py`         |
