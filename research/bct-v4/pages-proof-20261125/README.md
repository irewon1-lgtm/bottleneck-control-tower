# Independently read historical public Pages snapshot, 2026-11-25

This result records counts and public build provenance only. It is not the November 16 receipt and is not a current bottleneck signal. The original November 16 archive and its QA receipt expired. The retained copy of the November 25 published Pages asset was re-audited against the original workflow upload's full ZIP SHA-256 before generating these source-free files. Neither the original archive, public evidence details, article bodies nor private caches are committed here.

- Actions run 45602235365 at main commit `d14b99dc343666ce44815251da63b2e9a04ee36e`.
- Build job 139165246082 uploaded artifact 15017045413, ZIP SHA-256 `ad4f80ad8e08137d6da9a7630f116c5227c7cf66d2a54cd7c0a752856273ad71`, verified against the archived local ZIP.
- Deploy job 139166614951 reports success for both “Publish verified static pages” and exact live source-truth readback. A later dual-ranking verification step made the overall run fail; this audit does not certify that dual-ranking step.
- The readback audited 511 historical records, 1,703 public detail files, and 13,129 RSS records in that separate historical build. The individual evidence JSON IDs, categories and lengths were validated; no shortage, promotion, write, or new deployment was performed.
- The current S7 preview verifies the exact run and successful publishing/readback steps, compares both pinned source-free receipt hashes, and independently requeries the SQLite. The original ZIP is not used by the recurring workflow.
