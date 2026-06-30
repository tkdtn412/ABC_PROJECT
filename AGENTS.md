# ABC ROAD CCTV PROJECT ver 0.4 Agent Rules

Use only `/home/ubuntu/ABC_ROAD_CCTV_PROJECT_ver_0.4` as the active workspace.

Canonical plan: `사용자용_docs/00_ver0.4_통합_한눈에_계획서.md`

Do not read old ver0.2/ver0.3 harness docs, logs, runtime files, or dashboards as current implementation instructions. They are backups only.

Roles: Manager selects safe next work; Worker Runner modifies files; Check Worker verifies; Watcher monitors; Auditor accepts/rejects.

Hard gates: no GPU, no unauthenticated public access, no raw video storage, no fake product DB data, no secrets in git. GPU/cost/external-public actions require explicit user approval.

Slack reports must be Korean, concise, evidence-based, with KST times and user action needed status.


Current user approval (2026-06-30 KST): stop contract-only/skeleton-only repetition and proceed quickly with real user-visible implementation. Local product DB CRUD, operator UI behavior, tests, docs, dashboard/status changes, commits, and main pushes are approved. If GPU, real camera/sender, paid/cloud cost, or external public exposure becomes necessary, set `needs_user_action=true` immediately and request the exact action in Slack instead of substituting another fake/skeleton task. Fake/sample product rows, secrets in git, and raw video storage remain forbidden unless separately and explicitly scoped.
