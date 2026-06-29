# ABC ROAD CCTV PROJECT ver 0.4 Agent Rules

Use only `/home/ubuntu/ABC_ROAD_CCTV_PROJECT_ver_0.4` as the active workspace.

Canonical plan: `사용자용_docs/00_ver0.4_통합_한눈에_계획서.md`

Do not read old ver0.2/ver0.3 harness docs, logs, runtime files, or dashboards as current implementation instructions. They are backups only.

Roles: Manager selects safe next work; Worker Runner modifies files; Check Worker verifies; Watcher monitors; Auditor accepts/rejects.

Hard gates: no GPU, no unauthenticated public access, no raw video storage, no fake product DB data, no secrets in git. GPU/cost/external-public actions require explicit user approval.

Slack reports must be Korean, concise, evidence-based, with KST times and user action needed status.
