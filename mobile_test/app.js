(() => {
  const statusEl = document.querySelector("#analysis-status");
  const summaryEl = document.querySelector("#risk-summary");
  const hazardFiltersEl = document.querySelector("#hazard-filters");
  const severityFiltersEl = document.querySelector("#severity-filters");
  const eventsEl = document.querySelector("#event-list");
  const detailEl = document.querySelector("#event-detail");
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

  const state = {
    data: null,
    hazard: "all",
    severity: "all",
    selectedEventId: null,
  };

  function setStatus(kind, text) {
    statusEl.className = `status ${kind}`;
    statusEl.textContent = text;
  }

  function escapeHtml(value) {
    return String(value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/\"/g, "&quot;")
      .replace(/'/g, "&#039;");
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

  function filteredIncidents() {
    const incidents = state.data && state.data.incidents ? state.data.incidents : [];
    return incidents.filter((event) => {
      const hazardMatches = state.hazard === "all" || event.hazard_type === state.hazard;
      const severityMatches = state.severity === "all" || event.severity === state.severity;
      return hazardMatches && severityMatches;
    });
  }

  function renderSummary(data) {
    const demo = data.synthetic_demo || {};
    const risk = data.risk_summary || {};
    const labels = demo.detections_by_label || {};
    const labelRows = Object.entries(labels)
      .map(([label, count]) => `<span class="chip" aria-label="${escapeHtml(labelKo[label] || label)} 감지 ${escapeHtml(count)}건">${escapeHtml(labelKo[label] || label)}: ${escapeHtml(count)}</span>`)
      .join("");

    summaryEl.innerHTML = `
      <article class="mini-card">
        <span class="mini-label">종합 위험도</span>
        <strong>${escapeHtml(severityKo[risk.overall_level] || risk.overall_level || "확인 중")}</strong>
      </article>
      <article class="mini-card">
        <span class="mini-label">감지 이벤트</span>
        <strong>${demo.detections || 0}건</strong>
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

  function filterButton(group, value, label, activeValue) {
    const pressed = value === activeValue ? "true" : "false";
    const activeClass = value === activeValue ? " active" : "";
    return `<button type="button" class="chip${activeClass}" data-filter-group="${group}" data-filter-value="${escapeHtml(value)}" aria-pressed="${pressed}">${escapeHtml(label)}</button>`;
  }

  function renderFilters(data) {
    const hazards = Array.from(new Set(data.incidents.map((event) => event.hazard_type)));
    const severities = ["high", "medium", "low"].filter((severity) => data.incidents.some((event) => event.severity === severity));

    hazardFiltersEl.innerHTML = [filterButton("hazard", "all", "전체", state.hazard)]
      .concat(hazards.map((hazard) => filterButton("hazard", hazard, labelKo[hazard] || hazard, state.hazard)))
      .join("");
    severityFiltersEl.innerHTML = [filterButton("severity", "all", "전체", state.severity)]
      .concat(severities.map((severity) => filterButton("severity", severity, severityKo[severity] || severity, state.severity)))
      .join("");
  }

  function selectFallbackEvent(incidents) {
    if (!incidents.length) {
      state.selectedEventId = null;
      return;
    }
    if (!incidents.some((event) => event.event_id === state.selectedEventId)) {
      state.selectedEventId = incidents[0].event_id;
    }
  }

  function renderEvents() {
    const incidents = filteredIncidents();
    selectFallbackEvent(incidents);

    if (!incidents.length) {
      eventsEl.innerHTML = '<div class="empty">선택한 필터에 해당하는 공개 가능 이벤트가 없습니다.</div>';
      renderDetail(null);
      renderPayload([]);
      return;
    }

    eventsEl.innerHTML = incidents.map((event) => {
      const selected = event.event_id === state.selectedEventId ? "true" : "false";
      return `
        <button type="button" class="event-card severity-${escapeHtml(event.severity)}" data-event-id="${escapeHtml(event.event_id)}" aria-pressed="${selected}">
          <div>
            <strong>${escapeHtml(labelKo[event.hazard_type] || event.hazard_type)}</strong>
            <p>${escapeHtml(event.road_segment_id)} · ${(event.timestamp_ms / 1000).toFixed(1)}초 지점 · 신뢰도 ${Math.round(event.confidence * 100)}%</p>
          </div>
          <span>${escapeHtml(actionKo[event.action] || event.action)}</span>
        </button>
      `;
    }).join("");

    const selectedEvent = incidents.find((event) => event.event_id === state.selectedEventId) || incidents[0];
    renderDetail(selectedEvent);
    renderPayload(incidents);
  }

  function renderDetail(event) {
    if (!event) {
      detailEl.innerHTML = '<h3>상세 정보</h3><p class="muted">필터를 변경해 이벤트를 선택하세요.</p>';
      return;
    }
    detailEl.innerHTML = `
      <h3>선택 이벤트 상세</h3>
      <dl>
        <dt>이벤트 ID</dt><dd>${escapeHtml(event.event_id)}</dd>
        <dt>위험 유형</dt><dd>${escapeHtml(labelKo[event.hazard_type] || event.hazard_type)}</dd>
        <dt>위험도</dt><dd>${escapeHtml(severityKo[event.severity] || event.severity)}</dd>
        <dt>권장 조치</dt><dd>${escapeHtml(actionKo[event.action] || event.action)}</dd>
        <dt>도로 구간</dt><dd>${escapeHtml(event.road_segment_id)}</dd>
        <dt>신뢰도</dt><dd>${Math.round(event.confidence * 100)}%</dd>
        <dt>공개 안전</dt><dd>publishable=${event.publishable}, camera_pixels=${event.contains_real_camera_pixels}</dd>
      </dl>
    `;
  }

  function renderPayload(incidents) {
    const risk = state.data.risk_summary;
    const payload = {
      contract_version: "road-hazard-events.v1",
      schema_version: state.data.schema_version,
      feed_type: "road_hazard_events",
      generated_at: state.data.generated_at,
      privacy: {
        mode: "synthetic_public_demo",
        synthetic_or_aggregate_only: true,
        contains_real_camera_pixels: false,
        contains_private_paths: false,
        publishable: true,
      },
      risk_summary: {
        overall_level: risk.overall_level,
        top_hazard: risk.top_hazard,
        incident_count: incidents.length,
      },
      events: incidents.map(({ event_id, road_segment_id, hazard_type, severity, confidence, timestamp_ms, source, action }) => ({
        event_id,
        road_segment_id,
        hazard_type,
        severity,
        confidence,
        timestamp_ms,
        source,
        action,
      })),
    };
    payloadEl.textContent = JSON.stringify(payload, null, 2);
  }

  function rerenderDashboard() {
    renderFilters(state.data);
    renderEvents();
  }

  function bindInteractions() {
    document.addEventListener("click", (event) => {
      const filterButtonEl = event.target.closest("[data-filter-group]");
      if (filterButtonEl) {
        const group = filterButtonEl.dataset.filterGroup;
        const value = filterButtonEl.dataset.filterValue;
        if (group === "hazard") state.hazard = value;
        if (group === "severity") state.severity = value;
        rerenderDashboard();
        return;
      }

      const eventButtonEl = event.target.closest("[data-event-id]");
      if (eventButtonEl) {
        state.selectedEventId = eventButtonEl.dataset.eventId;
        renderEvents();
      }
    });
  }

  async function main() {
    try {
      setStatus("loading", "집계 JSON을 불러오는 중입니다…");
      bindInteractions();
      const response = await fetch("privacy_safe_analysis.json", { cache: "no-store" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const data = await response.json();
      assertPrivacySafe(data);
      state.data = data;
      renderSummary(data);
      rerenderDashboard();
      setStatus("ok", `개인정보 안전 확인 완료 · schema ${data.schema_version} · 실제 카메라 프레임 0개 공개`);
    } catch (error) {
      setStatus("error", `대시보드 로드 실패: ${error.message}`);
      summaryEl.innerHTML = "";
      hazardFiltersEl.innerHTML = "";
      severityFiltersEl.innerHTML = "";
      eventsEl.innerHTML = "";
      detailEl.innerHTML = "";
      payloadEl.textContent = "";
    }
  }

  main();
})();
