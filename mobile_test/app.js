(() => {
  const statusEl = document.querySelector("#analysis-status");
  const summaryEl = document.querySelector("#risk-summary");
  const eventsEl = document.querySelector("#event-list");
  const payloadEl = document.querySelector("#nav-payload-preview");

  const labelKo = {
    pothole: "포트홀/도로 파손",
    fallen_object: "낙하물/장애물",
    stopped_vehicle: "정차/사고 의심 차량",
  };

  const severityKo = {
    low: "낮음",
    medium: "주의",
    high: "높음",
  };

  const actionKo = {
    slow_down: "감속 안내",
    monitor: "관찰 유지",
    caution: "주의 안내",
    avoid_object: "장애물 회피 안내",
    lane_change_alert: "차로 변경 경고",
  };

  function setStatus(kind, text) {
    statusEl.className = `status ${kind}`;
    statusEl.textContent = text;
  }

  function assertPrivacySafe(data) {
    if (data.privacy_mode !== "synthetic_public_demo") {
      throw new Error(`허용되지 않은 privacy_mode: ${data.privacy_mode}`);
    }
    if (data.public_artifacts_contain_real_camera_frames !== false) {
      throw new Error("공개 산출물에 실제 카메라 프레임 포함 플래그가 감지되었습니다.");
    }
    if (!data.risk_summary || data.risk_summary.contains_real_camera_pixels !== false) {
      throw new Error("risk_summary 개인정보 안전 플래그가 올바르지 않습니다.");
    }
    if (!Array.isArray(data.incidents) || data.incidents.some((event) => event.contains_real_camera_pixels !== false || event.publishable !== true)) {
      throw new Error("공개 가능한 합성 이벤트만 렌더링할 수 있습니다.");
    }
  }

  function renderSummary(data) {
    const demo = data.synthetic_demo || {};
    const risk = data.risk_summary || {};
    const labels = demo.detections_by_label || {};
    const labelRows = Object.entries(labels)
      .map(([label, count]) => `<span class="chip">${labelKo[label] || label}: ${count}</span>`)
      .join("");

    summaryEl.innerHTML = `
      <article class="mini-card">
        <span class="mini-label">종합 위험도</span>
        <strong>${severityKo[risk.overall_level] || risk.overall_level || "확인 중"}</strong>
      </article>
      <article class="mini-card">
        <span class="mini-label">감지 이벤트</span>
        <strong>${demo.detections ?? 0}건</strong>
      </article>
      <article class="mini-card">
        <span class="mini-label">평균 신뢰도</span>
        <strong>${Math.round((demo.mean_confidence || 0) * 100)}%</strong>
      </article>
      <article class="mini-card wide">
        <span class="mini-label">위험 유형</span>
        <div class="chips">${labelRows}</div>
      </article>
    `;
  }

  function renderEvents(data) {
    const incidents = data.incidents || [];
    eventsEl.innerHTML = incidents.map((event) => `
      <article class="event-card severity-${event.severity}">
        <div>
          <strong>${labelKo[event.hazard_type] || event.hazard_type}</strong>
          <p>${event.road_segment_id} · ${(event.timestamp_ms / 1000).toFixed(1)}초 지점 · 신뢰도 ${Math.round(event.confidence * 100)}%</p>
        </div>
        <span>${actionKo[event.action] || event.action}</span>
      </article>
    `).join("");
  }

  function renderPayload(data) {
    const risk = data.risk_summary;
    const payload = {
      schema_version: data.schema_version,
      feed_type: "road_hazard_event_preview",
      privacy: "synthetic_or_aggregate_only_no_camera_pixels",
      risk_summary: risk,
      events: data.incidents.map(({ event_id, road_segment_id, hazard_type, severity, confidence, timestamp_ms, action }) => ({
        event_id,
        road_segment_id,
        hazard_type,
        severity,
        confidence,
        timestamp_ms,
        action,
      })),
    };
    payloadEl.textContent = JSON.stringify(payload, null, 2);
  }

  async function main() {
    try {
      setStatus("loading", "집계 JSON을 불러오는 중입니다…");
      const response = await fetch("privacy_safe_analysis.json", { cache: "no-store" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const data = await response.json();
      assertPrivacySafe(data);
      renderSummary(data);
      renderEvents(data);
      renderPayload(data);
      setStatus("ok", `개인정보 안전 확인 완료 · schema ${data.schema_version} · 실제 카메라 프레임 0개 공개`);
    } catch (error) {
      setStatus("error", `대시보드 로드 실패: ${error.message}`);
      summaryEl.innerHTML = "";
      eventsEl.innerHTML = "";
      payloadEl.textContent = "";
    }
  }

  main();
})();
