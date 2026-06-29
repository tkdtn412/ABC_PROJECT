from pathlib import Path
import json
ROOT = Path(__file__).resolve().parents[1]
def test_required_files_exist():
    for rel in ['README.md','AGENTS.md','.gitignore','.env.example','harness/state.template.json','harness/runtime_nodes.template.json','apps/ops_dashboard/server.py']:
        assert (ROOT / rel).exists(), rel
def test_runtime_files_are_ignored():
    gi = (ROOT / '.gitignore').read_text()
    assert 'harness/state.json' in gi
    assert 'harness/runtime_nodes.json' in gi
    assert '.env.*' in gi
    assert 'data/initial_login.txt' in gi
def test_templates_are_valid_json_and_secret_free():
    for rel in ['harness/state.template.json','harness/runtime_nodes.template.json']:
        data = json.loads((ROOT / rel).read_text())
        txt = json.dumps(data)
        assert 'KAKAO_REST_API_KEY' not in txt
        assert 'AWS_SECRET_ACCESS_KEY' not in txt
