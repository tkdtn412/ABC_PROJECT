# -*- coding: utf-8 -*-
"""VLM 이벤트 지능화 모듈 (Gemini on Vertex AI).

구조:
  YOLO/시연모델이 이벤트객체를 지속(오탐방지 게이트) 이상 탐지 → 이벤트 확정
  → 그 카메라 프레임 1장을 이 모듈이 Gemini(Vertex)에 보내 분석
  → 단순 "야생동물/사고" 라벨을 넘어 종·상태·상황·추천대응을 한국어로 서술
  → 이벤트 레코드(data_json)에 첨부

원칙:
  - 이벤트 확정 시 1회만 호출(프레임마다 X). 비용 = 토큰(무료 크레딧 차감).
  - 일일 호출 상한(VLM_DAILY_CAP)으로 폭주 방지.
  - 비동기 호출 권장(파이프라인 블로킹 방지) — 호출측에서 thread로.
  - 실패해도 이벤트 자체는 유지(분석은 보조).

환경변수(.env.local):
  LLM_BACKEND=vertex_gemini
  GEMINI_MODEL=gemini-3.5-flash (기본 gemini-2.5-flash)
  VERTEX_PROJECT_ID / VERTEX_REGION
  GOOGLE_APPLICATION_CREDENTIALS=/.../gcp-vertex.json
  VLM_DAILY_CAP=300 (기본)
"""
from __future__ import annotations
import os, json, threading, datetime

# ── 이벤트 유형별 대응 플레이북 (검수·수정 대상) ──
PLAYBOOK = {
    'animal_appearance': "가변전광판 '야생동물 주의' 표출 → 순찰차 서행 유도 → 반복 출몰 구간이면 유도울타리·생태통로 점검 요청",
    'animal_dead':       "도로관리청 로드킬 수거 요청 → 해당 차로 임시 통제/주의 → 2차 유인(다른 동물) 방지",
    'accident':          "2차 사고 방지 조치(후방 경고) → 부상·규모에 따라 119·경찰 통보 → 갓길·우회 유도",
    'obstacle':          "도로관리청 낙하물 수거 요청 → 해당 차로 임시 통제/서행 유도 → 대형이면 순찰 급파",
    'pothole':           "도로보수 접수 → 위험도 높으면 해당 차로 통제/라바콘 → 야간·우천 시 주의표출",
    'road_damage':       "도로보수 접수 → 파손 규모 확대 여부 모니터 → 위험시 차로 통제",
    'construction':      "공사구간 표지·유도 확인 → 미승인 점용이면 관리청 통보",
    'other':             "상황 확인 후 관제사 판단에 따라 조치",
}

# ── 유형별 분석 초점(프롬프트 힌트) ──
_FOCUS = {
    'animal_appearance': "어떤 동물(종 추정: 고라니/멧돼지/너구리/개/고양이/조류 등)인지, 도로 위 위치와 상태(배회/횡단/정지), 로드킬 아님 확인",
    'animal_dead':       "사체(로드킬)인지, 종 추정, 도로 위 위치와 차로 점유",
    'accident':          "실제 사고/파손/전복인지(정상 정차와 구분), 차량 수·손상 정도, 차로 점유, 2차사고 위험",
    'obstacle':          "낙하물 종류(타이어/박스/파렛트/화물/미상), 크기, 도로 위 위치와 차로 점유",
    'pothole':           "포트홀/노면파손 위치와 규모(추정), 차량 회피 여부, 위험도",
    'road_damage':       "노면 파손/균열/붕괴 위치와 규모, 확대 위험",
    'construction':      "라바콘/공사 표지/작업 여부, 차로 점유",
    'other':             "도로 상 이상 상황의 종류와 위치",
}

_KO_TYPE = {
    'animal_appearance': '야생동물', 'animal_dead': '로드킬', 'accident': '사고차량',
    'obstacle': '낙하물', 'pothole': '포트홀', 'road_damage': '도로파손',
    'construction': '공사/라바콘', 'other': '이상상황',
}

_SCHEMA = {
    "type": "object",
    "properties": {
        "객체": {"type": "string", "description": "구체 객체/종 추정 (예: 고라니, 전복 승용차, 타이어)"},
        "상태": {"type": "string", "description": "상태 (예: 도로 배회, 로드킬, 전복·파손, 2차로 점유)"},
        "상황": {"type": "string", "description": "관제사용 한 문장 상황 요약(한국어)"},
        "심각도": {"type": "string", "enum": ["낮음", "중간", "높음"]},
        "추천대응": {"type": "string", "description": "플레이북 기반 구체 조치(한국어)"},
        "실제위험": {"type": "boolean", "description": "실제 위험 이벤트로 판단되면 true(정상/오탐이면 false)"},
    },
    "required": ["객체", "상태", "상황", "심각도", "추천대응", "실제위험"],
}

# ── 상태(비용 가드) ──
_LOCK = threading.Lock()
_state = {"day": None, "count": 0}
_client = None


def _today():
    # 서버 로컬시각 기준 일자 문자열
    return datetime.datetime.now().strftime("%Y-%m-%d")


def _get_client():
    global _client
    if _client is not None:
        return _client
    from google import genai  # 지연 임포트
    _client = genai.Client(
        vertexai=True,
        project=os.environ["VERTEX_PROJECT_ID"],
        location=os.environ.get("VERTEX_REGION", "global"),
    )
    return _client


def enabled() -> bool:
    return os.getenv("LLM_BACKEND", "") == "vertex_gemini" and bool(os.getenv("VERTEX_PROJECT_ID"))


def _budget_ok() -> bool:
    cap = int(os.getenv("VLM_DAILY_CAP", "300"))
    with _LOCK:
        d = _today()
        if _state["day"] != d:
            _state["day"] = d
            _state["count"] = 0
        if _state["count"] >= cap:
            return False
        _state["count"] += 1
        return True


def analyze_event_frame(event_type: str, image_bytes: bytes,
                        camera_label: str = "", model: str = None) -> dict | None:
    """이벤트 확정 프레임 1장을 Gemini로 분석 → 구조화 결과(dict) 반환.

    실패/비활성/상한초과 시 None. 호출측은 None이면 기존 라벨만 사용.
    """
    if not enabled():
        return None
    if image_bytes is None or len(image_bytes) < 1000:
        return None
    if not _budget_ok():
        return {"_skipped": "daily_cap_reached"}

    et = event_type if event_type in PLAYBOOK else 'other'
    ko = _KO_TYPE.get(et, '이상상황')
    focus = _FOCUS.get(et, _FOCUS['other'])
    playbook = PLAYBOOK[et]
    mdl = model or os.getenv("GEMINI_MODEL", "gemini-2.5-flash")

    prompt = (
        f"당신은 도로 CCTV 관제 보조 분석가입니다. 첨부한 CCTV 프레임을 보고 판단하세요.\n"
        f"카메라: {camera_label or '미상'} / 1차 AI 분류: {ko}\n"
        f"분석 초점: {focus}\n"
        f"대응 기준(플레이북): {playbook}\n\n"
        "규칙:\n"
        "- 프레임에 실제로 보이는 것만 판단(추정은 '추정'으로 표기).\n"
        "- 정상 통행/정차 등 오탐으로 보이면 실제위험=false.\n"
        "- 저조도·흐림·원거리면 불확실성을 상황에 명시.\n"
        "- 모든 텍스트는 한국어. 관제사가 바로 읽고 조치할 수 있게 간결하게.\n"
        "지정한 JSON 스키마로만 답하세요."
    )

    try:
        from google.genai import types
        client = _get_client()
        resp = client.models.generate_content(
            model=mdl,
            contents=[
                types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"),
                prompt,
            ],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=_SCHEMA,
                temperature=0.2,
            ),
        )
        txt = (resp.text or "").strip()
        data = json.loads(txt)
        data["_model"] = mdl
        data["_event_type"] = et
        return data
    except Exception as exc:  # 분석 실패는 이벤트에 영향 X
        return {"_error": str(exc)[:200], "_event_type": et}


# 표시용 한 줄 요약(대시보드 카드용)
def summary_line(vlm: dict) -> str:
    if not vlm or vlm.get("_error") or vlm.get("_skipped"):
        return ""
    obj = vlm.get("객체", ""); st = vlm.get("상태", ""); sev = vlm.get("심각도", "")
    return f"{obj} · {st} · 심각도 {sev}".strip(" ·")


if __name__ == "__main__":
    # 단독 테스트: python vlm_enrich.py <event_type> <image.jpg>
    import sys
    et = sys.argv[1] if len(sys.argv) > 1 else "animal_appearance"
    img = open(sys.argv[2], "rb").read() if len(sys.argv) > 2 else None
    print("enabled:", enabled())
    r = analyze_event_frame(et, img, camera_label="테스트")
    print(json.dumps(r, ensure_ascii=False, indent=2))
