from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PLAN_PATH = ROOT / "사용자용_docs" / "plan_0_3.md"
OUTPUT_PATH = ROOT / "사용자용_docs" / "processor_harness" / "generated_plan_backlog.json"

TASK_MAP: dict[str, dict[str, str]] = {
    "구현용 디렉터리/파일 구조 생성": {
        "id": "plan-next-implementation-structure",
        "title": "구현용 디렉터리/파일 구조 실행 문서 생성",
        "path": "사용자용_docs/processor_harness/generated/implementation_structure.md",
        "heading": "# 구현용 디렉터리/파일 구조",
        "commit_message": "Generate implementation structure task doc",
    },
    ".gitignore / .env.example / README 초안 작성": {
        "id": "plan-next-env-readme-draft",
        "title": ".gitignore/.env.example/README 실행 점검 문서 생성",
        "path": "사용자용_docs/processor_harness/generated/env_readme_draft.md",
        "heading": "# 환경/README 초안 작업",
        "commit_message": "Generate env and README task doc",
    },
    "PostgreSQL schema 초안 작성": {
        "id": "plan-next-postgresql-schema",
        "title": "PostgreSQL schema 초안 실행 문서 생성",
        "path": "사용자용_docs/processor_harness/generated/postgresql_schema.md",
        "heading": "# PostgreSQL schema 초안",
        "commit_message": "Generate PostgreSQL schema task doc",
    },
    "API contract 초안 작성": {
        "id": "plan-next-api-contract",
        "title": "API contract 초안 실행 문서 생성",
        "path": "사용자용_docs/processor_harness/generated/api_contract.md",
        "heading": "# API contract 초안",
        "commit_message": "Generate API contract task doc",
    },
    "첫 React/Vite 관제 화면 scaffold 작성": {
        "id": "plan-next-operator-web-scaffold",
        "title": "첫 React/Vite 관제 화면 scaffold 실행 문서 생성",
        "path": "사용자용_docs/processor_harness/generated/operator_web_scaffold.md",
        "heading": "# React/Vite 관제 화면 scaffold",
        "commit_message": "Generate operator web scaffold task doc",
    },
}


def extract_next_steps(plan_text: str) -> list[str]:
    marker = "## 18. 다음 단계 제안"
    start = plan_text.find(marker)
    if start == -1:
        return []
    tail = plan_text[start:]
    block_match = re.search(r"```text\n(?P<body>.*?)\n```", tail, flags=re.DOTALL)
    if not block_match:
        return []
    steps: list[str] = []
    for line in block_match.group("body").splitlines():
        match = re.match(r"\s*\d+\.\s*(?P<step>.+?)\s*$", line)
        if match:
            steps.append(match.group("step"))
    return steps


def task_for_step(step: str) -> dict[str, Any]:
    spec = TASK_MAP.get(step)
    if spec is None:
        slug = re.sub(r"[^a-z0-9]+", "-", step.lower()).strip("-") or "unknown"
        spec = {
            "id": f"plan-next-{slug[:48]}",
            "title": f"{step} 실행 문서 생성",
            "path": f"사용자용_docs/processor_harness/generated/{slug[:48]}.md",
            "heading": f"# {step}",
            "commit_message": f"Generate plan task doc for {slug[:32]}",
        }
    content = (
        f"{spec['heading']}\n\n"
        "## 출처\n\n"
        "- source_of_truth: `사용자용_docs/plan_0_3.md`\n"
        f"- plan_step: {step}\n"
        "- execution_layer: `사용자용_docs/processor_harness/`\n\n"
        "## 실행 원칙\n\n"
        "- 이 파일은 계획서 다음 단계를 Worker Runner가 안전하게 쪼개기 위한 중간 실행 문서다.\n"
        "- 실제 코드/DB/GPU/배포 변경은 별도 task JSON과 검증을 거쳐 수행한다.\n"
        "- 기존 문서와 충돌하면 `plan_0_3.md`를 우선하고 중단/보고한다.\n"
    )
    return {
        "id": spec["id"],
        "title": spec["title"],
        "type": "write_file",
        "goal": f"plan_0_3.md 다음 단계 '{step}'를 프로세서 실행 문서로 분리",
        "status": "pending",
        "path": spec["path"],
        "content": content,
        "overwrite": False,
        "run_pytest": True,
        "auto_commit": True,
        "commit_message": spec["commit_message"],
    }


def generate_plan_backlog(plan_path: Path = PLAN_PATH, output_path: Path = OUTPUT_PATH) -> list[dict[str, Any]]:
    plan_text = plan_path.read_text(encoding="utf-8")
    tasks = [task_for_step(step) for step in extract_next_steps(plan_text)]
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = output_path.with_suffix(output_path.suffix + ".tmp")
    tmp.write_text(json.dumps(tasks, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(output_path)
    return tasks


if __name__ == "__main__":
    generated = generate_plan_backlog()
    print(json.dumps({"generated": len(generated), "output": str(OUTPUT_PATH)}, ensure_ascii=False))
