# ABC ROAD CCTV PROJECT ver 0.4 Agent Rules

Use only `/home/ubuntu/ABC_ROAD_CCTV_PROJECT_ver_0.4` as the active workspace.

Canonical plan: `사용자용_docs/00_ver0.4_통합_한눈에_계획서.md`

Do not read old ver0.2/ver0.3 harness docs, logs, runtime files, or dashboards as current implementation instructions. They are backups only.

Control model (2026-07-03): 구현/서버 제어는 **Claude가 사용자 지시형**으로 수행한다 — 노트북에서 코드 작성 → GitHub push → 서버가 pull. 서버 프로세스/포트 제어는 SSH + `~/abc_control.sh`. 자동 크론/데몬은 두지 않는다. (폐기됨: 기존 Hermes 다중 에이전트 하네스 Manager/Worker Runner/Check Worker/Watcher/Auditor 자동 루프.)

Hard gates: no GPU, no unauthenticated public access, no raw video storage, no fake product DB data, no secrets in git. GPU/cost/external-public actions require explicit user approval.

Slack reports must be Korean, concise, evidence-based, with KST times and user action needed status.


Current user approval (2026-06-30 KST): stop contract-only/skeleton-only repetition and proceed quickly with real user-visible implementation. Local product DB CRUD, operator UI behavior, tests, docs, dashboard/status changes, commits, and main pushes are approved. If GPU, real camera/sender, paid/cloud cost, or external public exposure becomes necessary, set `needs_user_action=true` immediately and request the exact action in Slack instead of substituting another fake/skeleton task. Fake/sample product rows, secrets in git, and raw video storage remain forbidden unless separately and explicitly scoped.
