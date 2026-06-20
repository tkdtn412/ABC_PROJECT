# Next Actions

## Safe completed setup

- Created Hermes-readable harness docs.
- Confirmed manager profile exists, gateway running, Slack configured.
- Confirmed worker profiles exist.
- Confirmed no runnable dashboard code in this root yet.

## Recommended next implementation order

1. Decide whether to implement product dashboard and Hermes operations dashboard together or separately.
2. Create minimal API/DB skeleton: camera registration + events + status JSON endpoints.
3. Create local dashboard page showing status from `runtime/*.json` first.
4. Add camera sender skeleton and Windows run script.
5. Add YOLO inference wrapper with configurable model/confidence/FPS.
6. Add ROI config and event filtering.
7. Add Slack 3-hour report cron only after user approval.
8. Add AWS HTTPS external dashboard only after login/security plan is approved.

## User decisions needed before automation

- Should the manager create cron jobs now?
- Should the dashboard be local-only first or AWS-accessible first?
- Is paid AWS/GPU use approved for the next step?
- Is real video storage allowed, or event metadata only?
- Is GitHub push/deploy approved?

## Recommended answer defaults

If unsure:
- local dashboard first
- no paid GPU yet
- no real video storage yet
- no Git push yet
- metadata/events first, clips later
