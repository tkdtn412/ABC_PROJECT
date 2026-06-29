#!/usr/bin/env python3
from pathlib import Path
import json, sys
ROOT = Path(__file__).resolve().parents[1]
required = ['README.md','AGENTS.md','.gitignore','.env.example','harness/README.md','harness/state.template.json','harness/runtime_nodes.template.json','apps/ops_dashboard/server.py','scripts/init_login_db.py']
missing=[p for p in required if not (ROOT/p).exists()]
for rel in ['harness/state.template.json','harness/runtime_nodes.template.json']:
    json.loads((ROOT/rel).read_text())
if missing:
    print('MISSING '+', '.join(missing)); sys.exit(1)
print('OK harness baseline files present and JSON templates valid')
