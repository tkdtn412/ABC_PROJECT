# Release manifest 계약

이 폴더는 CPU/background server에서 검증된 코드 기준을 노트북/GPU 실행 노드에 공유하기 위한 release manifest 계약을 둔다.

현재 안전 구현 범위:

- 실제 노드 pull 실행 없음
- GPU 실행 없음
- 외부 공개 변경 없음
- secret/deploy key/private key 값 저장 금지
- 노트북/GPU 서버는 코드 수정 금지, 지정 commit만 pull

파일 역할:

- `current.template.json`: 실제 배포 전 manifest 형태와 안전 기본값을 검증하기 위한 템플릿
- `current.json`: 향후 검증 완료 commit을 가리키는 활성 manifest. 생성 시 secret 없이 commit hash와 허용 runner만 기록
- `history/`: 과거 manifest 보관 위치
- `scripts/node_pull_agent.py`: 노트북/GPU 실행 노드가 manifest를 해석하기 전 안전 조건을 dry-run으로 점검하는 로컬 평가기

`node_pull_agent.py` 현재 범위:

- dry-run 평가만 수행
- 네트워크 pull 실행 없음
- GPU 실행 없음
- 카메라 sender 실행 없음
- 원본 영상 저장 없음
- 제품 DB seed 또는 제품 행 생성 없음

활성 manifest 생성 전 요구 조건:

1. 기준 commit이 테스트를 통과해야 한다.
2. `git_commit`은 실제 commit hash여야 한다.
3. `rollback_commit`은 복구 가능한 commit hash여야 한다.
4. `requires_gpu_approval=true`인 runner는 사용자 승인 전 실행하지 않는다.
5. 노드별 read-only deploy key의 private key 값은 각 노드 local secret에만 둔다.
