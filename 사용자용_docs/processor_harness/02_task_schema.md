# Task Schema

All Manager-created tasks are JSON objects. Machine fields use English snake_case; human-visible fields may be Korean.

## Required fields

```json
{
  "id": "unique-stable-id",
  "title": "Korean human title",
  "type": "safe_patch | append_text_once | write_file | append_autonomous_log",
  "goal": "Korean goal",
  "status": "pending",
  "run_pytest": true,
  "auto_commit": true,
  "commit_message": "English commit message"
}
```

## safe_patch

Requires `patches[]` with `path`, `old`, `new`. `old` must be unique.

## append_text_once

Requires `path`, `marker`, `text`. If marker exists, task is treated as already reflected.

## write_file

Requires `path`, `content`, `overwrite`. Use `overwrite=false` unless replacing a generated file is explicitly intended.

## Approval-gated tasks

Do not create executable GPU/camera/external-deploy tasks without explicit user approval.
