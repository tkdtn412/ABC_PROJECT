#!/usr/bin/env python3
"""Safe dry-run evaluator for release manifests on execution nodes.

This file intentionally performs no git pull, no network access, no GPU work,
and no camera or video access. It only evaluates whether a node would be
allowed to pull a manifest in a later approved runtime.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MANIFEST = ROOT / 'releases' / 'current.template.json'

_ALLOWED_NODES = {'cpu', 'camera_laptop', 'gpu'}


def evaluate_manifest_for_node(manifest: dict[str, Any], node: str, dry_run: bool = True) -> dict[str, Any]:
    """Return a no_network/no_gpu decision for a release manifest and node.

    The evaluator never starts runners. Even when a manifest is active, this
    cycle only reports whether a later node-side pull would be allowed.
    """
    allowed_runners = manifest.get('allowed_runners', {}) if isinstance(manifest, dict) else {}
    node_runners = allowed_runners.get(node, []) if isinstance(allowed_runners, dict) else []
    result: dict[str, Any] = {
        'schema_version': manifest.get('schema_version') if isinstance(manifest, dict) else None,
        'node': node,
        'dry_run': dry_run,
        'no_network': True,
        'no_gpu': True,
        'network_attempted': False,
        'gpu_attempted': False,
        'camera_attempted': False,
        'raw_video_storage_enabled': bool(manifest.get('raw_video_storage_enabled')) if isinstance(manifest, dict) else False,
        'product_db_seed_enabled': bool(manifest.get('product_db_seed_enabled')) if isinstance(manifest, dict) else False,
        'allowed_runners': node_runners,
        'may_pull': False,
        'may_run': False,
        'blocked_reason': None,
    }

    if node not in _ALLOWED_NODES:
        result['blocked_reason'] = 'unknown_node'
        return result
    if not isinstance(manifest, dict) or manifest.get('active') is not True:
        result['blocked_reason'] = 'manifest_not_active'
        return result
    if result['raw_video_storage_enabled']:
        result['blocked_reason'] = 'raw_video_storage_not_allowed'
        return result
    if result['product_db_seed_enabled']:
        result['blocked_reason'] = 'product_db_seed_not_allowed'
        return result
    if node == 'gpu' and manifest.get('requires_gpu_approval') is True:
        result['blocked_reason'] = 'gpu_user_approval_required'
        return result
    if node == 'camera_laptop' and manifest.get('requires_camera_approval') is True:
        result['blocked_reason'] = 'camera_user_approval_required'
        return result
    if not manifest.get('git_commit') or manifest.get('git_commit') == 'COMMIT_HASH_AFTER_TESTS':
        result['blocked_reason'] = 'real_commit_required'
        return result

    result['may_pull'] = True
    result['blocked_reason'] = 'dry_run_only_no_pull_executed' if dry_run else 'runtime_execution_not_enabled_here'
    return result


def load_manifest(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text())


def main() -> int:
    parser = argparse.ArgumentParser(description='Evaluate release manifest safety without network or GPU execution.')
    parser.add_argument('--manifest', default=str(DEFAULT_MANIFEST))
    parser.add_argument('--node', choices=sorted(_ALLOWED_NODES), default='camera_laptop')
    parser.add_argument('--json', action='store_true', help='Print machine-readable JSON')
    args = parser.parse_args()

    result = evaluate_manifest_for_node(load_manifest(Path(args.manifest)), args.node, dry_run=True)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"node={result['node']} may_pull={result['may_pull']} reason={result['blocked_reason']}")
        print('dry_run=true no_network=true no_gpu=true')
    return 0 if result['network_attempted'] is False and result['gpu_attempted'] is False else 1


if __name__ == '__main__':
    raise SystemExit(main())
