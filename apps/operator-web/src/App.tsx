const events = [
  { id: "EVT-001", risk: "높음", camera: "강남대로 CCTV-01", action: "관할 추천 대기" },
  { id: "EVT-002", risk: "중간", camera: "올림픽대로 CCTV-03", action: "확인 필요" },
];

export function App() {
  return (
    <main className="operator-shell">
      <section className="map-panel" aria-label="지도 중심 관제 영역">
        <div className="map-placeholder">지도 65% 영역 · CCTV 위험 이벤트</div>
      </section>
      <aside className="decision-panel" aria-label="영상/이벤트/조치 통합 패널">
        <h1>ABC Road CCTV 0.3</h1>
        <p>선택 CCTV의 영상, 이벤트, AI 추천 관할 조치를 한 화면에서 확인합니다.</p>
        <ul>
          {events.map((event) => (
            <li key={event.id}>
              <strong>{event.risk}</strong> · {event.camera} · {event.action}
            </li>
          ))}
        </ul>
      </aside>
    </main>
  );
}
