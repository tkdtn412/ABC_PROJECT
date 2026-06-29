# ver0.4 Harness

Machine execution layer derived from the canonical plan.

- `harness/state.template.json`: committed state schema.
- `harness/state.json`: local runtime state, gitignored.
- `harness/runtime_nodes.template.json`: committed server/node schema.
- `harness/runtime_nodes.json`: local runtime node facts, gitignored.
- `harness/backlog.json`: safe starter backlog.
- `scripts/harness_status.py`: conservative status validator.

Runtime files must never contain API tokens, raw private keys, DB passwords, Kakao keys, or employee plaintext passwords.
