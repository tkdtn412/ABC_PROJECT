import { FormEvent, useEffect, useState } from "react";
import { plannedMenus } from "./plannedMenus";
import { roadEvents } from "./eventModel";
import { actionHistory } from "./actionHistory";
import { cameraRegistry } from "./camera_model";
import { jurisdictionSettings } from "./settings_model";
import { operatorWorkflow } from "./workflow_model";

type OpsSummary = {
  status?: string;
  current_work?: string;
  next_work?: string;
  user_action_required?: string;
  audit?: { status?: string };
  camera_gate?: { status?: string; frame_id?: string; note?: string; metrics?: { fps?: number; latency_ms?: number; duplicate_count?: number; width?: number; height?: number } };
};

type CameraReadiness = {
  actual_camera_connection?: string;
  server_receive_endpoint?: string;
  dashboard_status_endpoint?: string;
  gate_target?: string;
};

type GpuReadiness = {
  instance_id?: string;
  instance_type?: string;
  state?: string;
  expected_gpu?: string;
  yolo_analysis?: string;
  max_session_minutes?: number;
  next_allowed_step?: string;
};

type EventStats = {
  total: number;
  by_risk: Record<string, number>;
  by_status: Record<string, number>;
  by_camera: Record<string, number>;
};

type CameraForm = { camera_id: string; name: string; location: string; owner: string };

export function App() {
  const [summary, setSummary] = useState<OpsSummary | null>(null);
  const [apiEvents, setApiEvents] = useState(roadEvents);
  const [apiCameras, setApiCameras] = useState(cameraRegistry);
  const [apiSettings, setApiSettings] = useState(jurisdictionSettings);
  const [apiWorkflow, setApiWorkflow] = useState(operatorWorkflow);
  const [eventStats, setEventStats] = useState<EventStats | null>(null);
  const [cameraReadiness, setCameraReadiness] = useState<CameraReadiness | null>(null);
  const [gpuReadiness, setGpuReadiness] = useState<GpuReadiness | null>(null);
  const [cameraForm, setCameraForm] = useState<CameraForm>({ camera_id: "CAM-NEW-001", name: "신규 CCTV", location: "위치 입력", owner: "server-manager" });
  const [cameraSubmitStatus, setCameraSubmitStatus] = useState("등록 대기");

  const load = () => {
    fetch("/api/ops/summary")
      .then((response) => response.json())
      .then((data: OpsSummary) => setSummary(data))
      .catch(() => setSummary({ status: "API 연결 확인 필요" }));
    fetch("/api/events")
      .then((response) => response.json())
      .then((data: { events?: Array<{ id: string; risk: "높음" | "중간" | "낮음"; camera: string; location: string; recommended_action?: string; status: "신규" | "확인 중" | "처리 완료" }> }) => {
        if (data.events) setApiEvents(data.events.map((event) => ({ ...event, recommendedAction: event.recommended_action ?? "확인 필요" })));
      })
      .catch(() => setApiEvents(roadEvents));
    fetch("/api/events/stats")
      .then((response) => response.json())
      .then((data: EventStats) => setEventStats(data))
      .catch(() => setEventStats(null));
    fetch("/api/cameras")
      .then((response) => response.json())
      .then((data: { cameras?: Array<{ camera_id: string; name: string; location?: string; sender?: { gate?: { status?: string } } }> }) => {
        if (data.cameras) {
          setApiCameras(data.cameras.map((camera) => ({ id: camera.camera_id, name: `${camera.name} · ${camera.location ?? "위치 미지정"}`, status: camera.sender?.gate?.status ?? "상태 확인 중", target: "1920x1080 30fps" })));
        }
      })
      .catch(() => setApiCameras(cameraRegistry));
    fetch("/api/settings/jurisdictions")
      .then((response) => response.json())
      .then((data: { jurisdictions?: typeof jurisdictionSettings }) => {
        if (data.jurisdictions) setApiSettings(data.jurisdictions);
      })
      .catch(() => setApiSettings(jurisdictionSettings));
    fetch("/api/workflow")
      .then((response) => response.json())
      .then((data: { steps?: string[] }) => {
        if (data.steps) setApiWorkflow(data.steps);
      })
      .catch(() => setApiWorkflow(operatorWorkflow));
    fetch("/api/camera/readiness")
      .then((response) => response.json())
      .then((data: CameraReadiness) => setCameraReadiness(data))
      .catch(() => setCameraReadiness({ actual_camera_connection: "API 확인 필요" }));
    fetch("/api/gpu/readiness")
      .then((response) => response.json())
      .then((data: GpuReadiness) => setGpuReadiness(data))
      .catch(() => setGpuReadiness({ yolo_analysis: "API 확인 필요" }));
  };

  useEffect(() => {
    load();
    const timer = window.setInterval(load, 5000);
    return () => window.clearInterval(timer);
  }, []);

  const submitCamera = (event: FormEvent) => {
    event.preventDefault();
    setCameraSubmitStatus("등록 요청 중");
    fetch("/api/cameras", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...cameraForm, target: "1920x1080 30fps" }),
    })
      .then((response) => response.json())
      .then((data: { ok?: boolean; camera?: { camera_id?: string } }) => {
        setCameraSubmitStatus(data.ok ? `등록 완료: ${data.camera?.camera_id}` : "등록 실패");
        load();
      })
      .catch(() => setCameraSubmitStatus("등록 실패: API 연결 확인 필요"));
  };

  return (
    <main className="operator-shell">
      <section className="map-panel" aria-label="지도 중심 관제 영역">
        <div className="map-placeholder">지도 65% 영역 · CCTV 위험 이벤트</div>
        <div className="live-status">
          <span>자동화 상태</span>
          <strong>{summary?.status ?? "불러오는 중"}</strong>
          <small>{summary?.current_work ?? "현재 작업 확인 중"}</small>
        </div>
      </section>
      <aside className="decision-panel" aria-label="영상/이벤트/조치 통합 패널">
        <h1>ABC Road CCTV 0.3</h1>
        <p>선택 CCTV의 영상, 이벤트, AI 추천 관할 조치를 한 화면에서 확인합니다.</p>
        <div className="summary-card">
          <b>다음 작업</b>
          <span>{summary?.next_work ?? "대기"}</span>
          <b>사용자 조치</b>
          <span>{summary?.user_action_required ?? "확인 중"}</span>
          <b>검증</b>
          <span>{summary?.audit?.status ?? "확인 중"}</span>
          <b>카메라 Gate</b>
          <span>{summary?.camera_gate?.status ?? "대기"}</span>
        </div>
        <div className="camera-gate-card">
          <strong>카메라 수신</strong>
          <span>{summary?.camera_gate?.frame_id ?? "sender 프레임 대기"}</span>
          <small>{summary?.camera_gate?.note ?? "실제 카메라 루프 반복 검증 전까지 통과 아님"}</small>
          <small>FPS {summary?.camera_gate?.metrics?.fps ?? "-"} · 지연 {summary?.camera_gate?.metrics?.latency_ms ?? "-"}ms · 중복 {summary?.camera_gate?.metrics?.duplicate_count ?? "-"}</small>
        </div>
        <section className="operator-answer-panel" aria-label="질문 답변 위치 안내">
          <h2>어디서 보나</h2>
          <p><strong>카메라 등록</strong> · 아래 `카메라 등록` 폼 → POST /api/cameras</p>
          <p><strong>카메라 조회</strong> · `카메라` 패널과 GET /api/cameras</p>
          <p><strong>이벤트 조회</strong> · `이벤트` 목록과 GET /api/events</p>
          <p><strong>이벤트 통계</strong> · `이벤트 통계` 카드와 GET /api/events/stats</p>
        </section>
        <section className="stats-panel" aria-label="이벤트 통계">
          <h2>이벤트 통계</h2>
          <p><strong>총 이벤트</strong> {eventStats?.total ?? "-"}</p>
          <p><strong>위험도</strong> 높음 {eventStats?.by_risk?.["높음"] ?? 0} · 중간 {eventStats?.by_risk?.["중간"] ?? 0} · 낮음 {eventStats?.by_risk?.["낮음"] ?? 0}</p>
          <p><strong>상태</strong> 신규 {eventStats?.by_status?.["신규"] ?? 0} · 확인 중 {eventStats?.by_status?.["확인 중"] ?? 0} · 처리 완료 {eventStats?.by_status?.["처리 완료"] ?? 0}</p>
        </section>
        <section className="camera-register-panel" aria-label="카메라 등록">
          <h2>카메라 등록</h2>
          <form onSubmit={submitCamera}>
            <input value={cameraForm.camera_id} onChange={(event) => setCameraForm({ ...cameraForm, camera_id: event.target.value })} aria-label="카메라 ID" />
            <input value={cameraForm.name} onChange={(event) => setCameraForm({ ...cameraForm, name: event.target.value })} aria-label="카메라 이름" />
            <input value={cameraForm.location} onChange={(event) => setCameraForm({ ...cameraForm, location: event.target.value })} aria-label="위치" />
            <input value={cameraForm.owner} onChange={(event) => setCameraForm({ ...cameraForm, owner: event.target.value })} aria-label="소유/담당" />
            <button type="submit">등록/갱신</button>
          </form>
          <small>{cameraSubmitStatus}</small>
        </section>
        <div className="readiness-panel" aria-label="GPU와 카메라 준비 상태">
          <h2>연결 전 준비 상태</h2>
          <p><strong>GPU YOLO 분석</strong> · {gpuReadiness?.yolo_analysis ?? "보류 상태 확인 중"}</p>
          <p>{gpuReadiness?.instance_type ?? "g5.2xlarge"} · {gpuReadiness?.expected_gpu ?? "A10G 24GB급"} · {gpuReadiness?.state ?? "stopped"}</p>
          <p><strong>카메라 연결</strong> · {cameraReadiness?.actual_camera_connection ?? "실제 노트북 sender 연결 전"}</p>
          <p>수신 {cameraReadiness?.server_receive_endpoint ?? "/api/camera/frame"} · 상태 {cameraReadiness?.dashboard_status_endpoint ?? "/api/camera/status"}</p>
          <small>실제 연결/YOLO 실행 성공으로 표시하려면 별도 승인과 반복 Gate 검증이 필요합니다.</small>
        </div>
        <nav className="planned-menu" aria-label="계획된 관제 메뉴">
          {plannedMenus.map((menu) => (
            <button key={menu.id} type="button">
              <strong>{menu.label}</strong>
              <span>{menu.status}</span>
              <small>{menu.description}</small>
            </button>
          ))}
        </nav>
        <ul>
          {apiEvents.map((event) => (
            <li key={event.id}>
              <strong>{event.risk}</strong> · {event.camera} · {event.location} · {event.recommendedAction} · {event.status}
            </li>
          ))}
        </ul>
        <section className="history-panel" aria-label="처리 이력">
          <h2>처리 이력</h2>
          {actionHistory.map((item) => (
            <p key={item.id}>
              <strong>{item.eventId}</strong> · {item.operator} · {item.decision} · {item.result}
            </p>
          ))}
        </section>
        <section className="ops-grid" aria-label="카메라 설정 관제 흐름">
          <div>
            <h2>카메라</h2>
            {apiCameras.map((camera) => (
              <p key={camera.id}><strong>{camera.name}</strong> · {camera.status} · {camera.target}</p>
            ))}
          </div>
          <div>
            <h2>관할 설정</h2>
            {apiSettings.map((item) => (
              <p key={item.id}><strong>{item.name}</strong> · {item.contact} · {item.priority}</p>
            ))}
          </div>
          <div>
            <h2>관제 흐름</h2>
            <ol>{apiWorkflow.map((step) => <li key={step}>{step}</li>)}</ol>
          </div>
        </section>
      </aside>
    </main>
  );
}
