(() => {
  const statusEl = document.querySelector("#analysis-status");
  const summaryEl = document.querySelector("#risk-summary");
  const hazardFiltersEl = document.querySelector("#hazard-filters");
  const severityFiltersEl = document.querySelector("#severity-filters");
  const confidenceFiltersEl = document.querySelector("#confidence-filters");
  const mergeFiltersEl = document.querySelector("#merge-filters");
  const eventsEl = document.querySelector("#event-list");
  const detailEl = document.querySelector("#event-detail");
  const payloadEl = document.querySelector("#nav-payload-preview");
  const projectStatusMessageEl = document.querySelector("#project-status-message");
  const projectStatusSummaryEl = document.querySelector("#project-status-summary");
  const projectServiceListEl = document.querySelector("#project-service-list");
  const projectTaskListEl = document.querySelector("#project-task-list");
  const captureStatusEl = document.querySelector("#capture-status");
  const captureSummaryEl = document.querySelector("#capture-summary");

  const API_ENDPOINT = "/api/v1/road-hazard-events";
  const PROJECT_STATUS_ENDPOINT = "/api/v1/project-status";
  const PRIVATE_CAPTURE_STATUS_ENDPOINT = "/api/v1/private-capture-status";
  const ALLOWED_EVENT_PRIVACY_MODES = new Set(["synthetic_public_demo", "private_aggregate_only"]);
  const ALLOWED_EVENT_SOURCES = {
    synthetic_public_demo: "synthetic_public_demo",
    private_aggregate_only: "private_aggregate_adapter",
  };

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
    minConfidence: "0",
    mergeDuplicates: "false",
    selectedEventId: null,
  };

  function setStatus(kind, text) {
    statusEl.className = `status ${kind}`;
    statusEl.textContent = text;
  }

  function setProjectStatus(kind, text) {
    projectStatusMessageEl.className = `status ${kind}`;
    projectStatusMessageEl.textContent = text;
  }

  function statusLabel(value) {
    return {
      working: "작업 중",
      online: "온라인",
      in_progress: "진행 중",
      done: "완료",
      queued: "대기",
      clean: "깨끗함",
      dirty: "변경 있음",
      unconfigured: "미설정",
      missing: "폴더 없음",
      empty: "비어 있음",
      ready: "준비됨",
      error: "오류",
    }[value] || value;
  }

  function escapeHtml(value) {
    return String(value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/\"/g, "&quot;")
      .replace(/'/g, "&#039;");
  }

  function eventFeedModeLabel(data) {
    const mode = data?.privacy?.mode;
    if (mode === "private_aggregate_only") return "집계 이벤트 모드";
    if (mode === "synthetic_public_demo") return "합성 데모 모드";
    return "알 수 없는 모드";
  }

  function assertPrivacySafe(data) {
    const privacy = data.privacy || {};
    if (data.contract_version !== "road-hazard-events.v1") {
      throw new Error(`허용되지 않은 contract_version: ${data.contract_version}`);
    }
    if (!ALLOWED_EVENT_PRIVACY_MODES.has(privacy.mode)) {
      throw new Error(`허용되지 않은 privacy.mode: ${privacy.mode}`);
    }
    if (privacy.synthetic_or_aggregate_only !== true || privacy.contains_real_camera_pixels !== false || privacy.contains_private_paths !== false || privacy.publishable !== true) {
      throw new Error("공개 API 개인정보 안전 플래그가 올바르지 않습니다.");
    }
    if (!data.risk_summary || typeof data.risk_summary.incident_count !== "number") {
      throw new Error("risk_summary가 올바르지 않습니다.");
    }
    if (!Array.isArray(data.events) || !data.events.length) {
      throw new Error("공개 가능한 합성/집계 이벤트가 없습니다.");
    }
    const expectedSource = ALLOWED_EVENT_SOURCES[privacy.mode];
    if (!expectedSource || data.events.some((event) => event.source !== expectedSource)) {
      throw new Error("공개 가능한 합성/집계 이벤트만 렌더링할 수 있습니다.");
    }
  }

  function activeEvents() {
    return state.data && state.data.events ? state.data.events : [];
  }

  function filteredIncidents() {
    return activeEvents().filter((event) => {
      const hazardMatches = state.hazard === "all" || event.hazard_type === state.hazard;
      const severityMatches = state.severity === "all" || event.severity === state.severity;
      return hazardMatches && severityMatches;
    });
  }

  function countByHazard(events) {
    return events.reduce((counts, event) => {
      counts[event.hazard_type] = (counts[event.hazard_type] || 0) + 1;
      return counts;
    }, {});
  }

  function meanConfidence(events) {
    if (!events.length) return 0;
    return events.reduce((sum, event) => sum + event.confidence, 0) / events.length;
  }

  function renderSummary(data) {
    const events = data.events || [];
    const risk = data.risk_summary || {};
    const labels = countByHazard(events);
    const labelRows = Object.entries(labels)
      .map(([label, count]) => `<span class="chip" aria-label="${escapeHtml(labelKo[label] || label)} 감지 ${escapeHtml(count)}건">${escapeHtml(labelKo[label] || label)}: ${escapeHtml(count)}</span>`)
      .join("");

    summaryEl.innerHTML = `
      <article class="mini-card">
        <span class="mini-label">이벤트 모드</span>
        <strong>${escapeHtml(eventFeedModeLabel(data))}</strong>
      </article>
      <article class="mini-card">
        <span class="mini-label">종합 위험도</span>
        <strong>${escapeHtml(severityKo[risk.overall_level] || risk.overall_level || "확인 중")}</strong>
      </article>
      <article class="mini-card">
        <span class="mini-label">감지 이벤트</span>
        <strong>${events.length}건</strong>
      </article>
      <article class="mini-card">
        <span class="mini-label">평균 신뢰도</span>
        <strong>${Math.round(meanConfidence(events) * 100)}%</strong>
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
    const events = data.events || [];
    const hazards = Array.from(new Set(events.map((event) => event.hazard_type)));
    const severities = ["high", "medium", "low"].filter((severity) => events.some((event) => event.severity === severity));
    const thresholds = [
      ["0", "전체"],
      ["0.60", "60% 이상"],
      ["0.70", "70% 이상"],
      ["0.80", "80% 이상"],
    ];

    hazardFiltersEl.innerHTML = [filterButton("hazard", "all", "전체", state.hazard)]
      .concat(hazards.map((hazard) => filterButton("hazard", hazard, labelKo[hazard] || hazard, state.hazard)))
      .join("");
    severityFiltersEl.innerHTML = [filterButton("severity", "all", "전체", state.severity)]
      .concat(severities.map((severity) => filterButton("severity", severity, severityKo[severity] || severity, state.severity)))
      .join("");
    confidenceFiltersEl.innerHTML = thresholds
      .map(([value, label]) => filterButton("minConfidence", value, label, state.minConfidence))
      .join("");
    mergeFiltersEl.innerHTML = [
      filterButton("mergeDuplicates", "false", "원본 이벤트", state.mergeDuplicates),
      filterButton("mergeDuplicates", "true", "중복 병합", state.mergeDuplicates),
    ].join("");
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
        <dt>공개 안전</dt><dd>${escapeHtml(eventFeedModeLabel(state.data))} · source=${escapeHtml(event.source)}, camera_pixels=false</dd>
      </dl>
    `;
  }

  function renderPayload(incidents) {
    const counts = countByHazard(incidents);
    const topHazard = Object.entries(counts).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))[0]?.[0] || null;
    const payload = {
      ...state.data,
      risk_summary: {
        ...state.data.risk_summary,
        incident_count: incidents.length,
        top_hazard: topHazard,
      },
      events: incidents,
    };
    payloadEl.textContent = JSON.stringify(payload, null, 2);
  }

  function rerenderDashboard() {
    renderFilters(state.data);
    renderEvents();
  }

  function buildApiEndpoint() {
    const params = new URLSearchParams();
    if (state.minConfidence !== "0") params.set("min_confidence", state.minConfidence);
    if (state.mergeDuplicates === "true") params.set("merge_duplicates", "true");
    const query = params.toString();
    return query ? `${API_ENDPOINT}?${query}` : API_ENDPOINT;
  }

  async function refreshEventData() {
    setStatus("loading", "동일 출처 API에서 이벤트 JSON을 불러오는 중입니다…");
    const response = await fetch(buildApiEndpoint(), { cache: "no-store" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    assertPrivacySafe(data);
    state.data = data;
    renderSummary(data);
    rerenderDashboard();
    const thresholdLabel = state.minConfidence === "0" ? "전체 신뢰도" : `${Math.round(Number(state.minConfidence) * 100)}% 이상`;
    const mergeLabel = state.mergeDuplicates === "true" ? "중복 병합 켜짐" : "원본 이벤트";
    setStatus("ok", `개인정보 안전 API 확인 완료 · ${eventFeedModeLabel(data)} · ${thresholdLabel} · ${mergeLabel} · 실제 카메라 프레임 0개 공개`);
  }

  function assertProjectStatusSafe(data) {
    const privacy = data.privacy || {};
    if (data.schema_version !== "project-status.v1") {
      throw new Error(`허용되지 않은 status schema: ${data.schema_version}`);
    }
    if (privacy.contains_real_camera_pixels !== false || privacy.contains_private_paths !== false || privacy.publishable !== true) {
      throw new Error("프로젝트 상태 API 개인정보 안전 플래그가 올바르지 않습니다.");
    }
    if (!Array.isArray(data.tasks) || !Array.isArray(data.services)) {
      throw new Error("프로젝트 상태 목록이 올바르지 않습니다.");
    }
  }

  function renderProjectStatus(data) {
    const git = data.git || {};
    projectStatusSummaryEl.innerHTML = `
      <article class="mini-card">
        <span class="mini-label">현재 상태</span>
        <strong>${escapeHtml(statusLabel(data.overall_status))}</strong>
      </article>
      <article class="mini-card">
        <span class="mini-label">마지막 갱신</span>
        <strong>${escapeHtml(data.updated_at_kst || "확인 중")}</strong>
      </article>
      <article class="mini-card">
        <span class="mini-label">Git 브랜치</span>
        <strong>${escapeHtml(git.branch || "확인 중")}</strong>
      </article>
      <article class="mini-card">
        <span class="mini-label">작업트리</span>
        <strong>${escapeHtml(statusLabel(git.working_tree || "확인 중"))} · ${escapeHtml(git.changed_file_count ?? 0)}개</strong>
      </article>
      <article class="mini-card wide">
        <span class="mini-label">현재 포커스</span>
        <strong>${escapeHtml(data.current_focus || "작업 확인 중")}</strong>
      </article>
    `;

    projectServiceListEl.innerHTML = (data.services || []).map((service) => `
      <div class="status-row">
        <div><strong>${escapeHtml(service.name)}</strong><span>${escapeHtml(service.endpoint)}</span></div>
        <span class="badge ok">${escapeHtml(statusLabel(service.status))}</span>
      </div>
    `).join("");

    projectTaskListEl.innerHTML = (data.tasks || []).map((task) => `
      <article class="task-item" data-state="${escapeHtml(task.status)}">
        <strong>${escapeHtml(task.label)} <span>${escapeHtml(statusLabel(task.status))}</span></strong>
        <span class="muted">${escapeHtml(task.detail)}</span>
      </article>
    `).join("");
  }

  async function refreshProjectStatus() {
    try {
      const response = await fetch(PROJECT_STATUS_ENDPOINT, { cache: "no-store" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const data = await response.json();
      assertProjectStatusSafe(data);
      renderProjectStatus(data);
      setProjectStatus("ok", `작업 상태 갱신 완료 · ${statusLabel(data.overall_status)} · ${data.refresh_interval_seconds}초마다 자동 새로고침`);
      window.setTimeout(refreshProjectStatus, (data.refresh_interval_seconds || 10) * 1000);
    } catch (error) {
      setProjectStatus("error", `프로젝트 상태 로드 실패: ${error.message}`);
      window.setTimeout(refreshProjectStatus, 10000);
    }
  }

  function setCaptureStatus(kind, text) {
    captureStatusEl.className = `status ${kind}`;
    captureStatusEl.textContent = text;
  }

  function assertCaptureStatusPrivacySafe(data) {
    const privacy = data.privacy || {};
    const capture = data.capture_status || {};
    if (data.schema_version !== "private-capture-status.v1") {
      throw new Error(`허용되지 않은 capture status schema: ${data.schema_version}`);
    }
    if (privacy.synthetic_or_aggregate_only !== true || privacy.contains_real_camera_pixels !== false || privacy.contains_private_paths !== false || privacy.contains_private_filenames !== false || privacy.contains_private_media_urls !== false || privacy.contains_commands !== false || privacy.publishes_frame_files !== false || privacy.publishable !== true) {
      throw new Error("private 캡처 상태 개인정보 안전 플래그가 올바르지 않습니다.");
    }
    if (capture.path_redacted !== true || capture.published_pixels !== 0 || capture.public_media_files !== 0) {
      throw new Error("private 캡처 상태가 경로/픽셀 비공개 조건을 만족하지 않습니다.");
    }
    if (!Number.isInteger(capture.frame_count) || capture.frame_count < 0 || !Number.isInteger(capture.supported_image_count) || capture.supported_image_count < 0) {
      throw new Error("private 캡처 집계 수치가 올바르지 않습니다.");
    }
  }

  function renderCaptureStatus(data) {
    const capture = data.capture_status;
    const configuredLabel = capture.configured ? "설정됨" : "미설정";
    const folderLabel = capture.folder_available ? "확인됨" : "사용 불가/미설정";
    captureSummaryEl.innerHTML = `
      <article class="mini-card">
        <span class="mini-label">집계 상태</span>
        <strong>${escapeHtml(statusLabel(capture.status))}</strong>
      </article>
      <article class="mini-card">
        <span class="mini-label">Private 입력</span>
        <strong>${escapeHtml(configuredLabel)}</strong>
      </article>
      <article class="mini-card">
        <span class="mini-label">폴더 확인</span>
        <strong>${escapeHtml(folderLabel)}</strong>
      </article>
      <article class="mini-card">
        <span class="mini-label">집계 프레임 수</span>
        <strong>${escapeHtml(capture.frame_count)}개</strong>
      </article>
      <article class="mini-card wide">
        <span class="mini-label">공개 안전</span>
        <strong>경로/파일명/프레임 미노출 · 공개 픽셀 ${escapeHtml(capture.published_pixels)}개</strong>
      </article>
    `;
  }

  async function refreshCaptureStatus() {
    try {
      const response = await fetch(PRIVATE_CAPTURE_STATUS_ENDPOINT, { cache: "no-store" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const data = await response.json();
      assertCaptureStatusPrivacySafe(data);
      renderCaptureStatus(data);
      setCaptureStatus("ok", `private 캡처 집계 확인 완료 · ${statusLabel(data.capture_status.status)} · 실제 프레임 공개 0개`);
    } catch (error) {
      setCaptureStatus("error", `private 캡처 상태 로드 실패: ${error.message}`);
      captureSummaryEl.innerHTML = "";
    }
  }

  function bindInteractions() {
    document.addEventListener("click", (event) => {
      const filterButtonEl = event.target.closest("[data-filter-group]");
      if (filterButtonEl) {
        const group = filterButtonEl.dataset.filterGroup;
        const value = filterButtonEl.dataset.filterValue;
        if (group === "hazard") state.hazard = value;
        if (group === "severity") state.severity = value;
        if (group === "minConfidence") state.minConfidence = value;
        if (group === "mergeDuplicates") state.mergeDuplicates = value;
        state.selectedEventId = null;
        if (group === "minConfidence" || group === "mergeDuplicates") {
          refreshEventData().catch((error) => {
            setStatus("error", `대시보드 로드 실패: ${error.message}`);
          });
        } else {
          rerenderDashboard();
        }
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
      bindInteractions();
      await refreshEventData();
    } catch (error) {
      setStatus("error", `대시보드 로드 실패: ${error.message}`);
      summaryEl.innerHTML = "";
      hazardFiltersEl.innerHTML = "";
      severityFiltersEl.innerHTML = "";
      confidenceFiltersEl.innerHTML = "";
      mergeFiltersEl.innerHTML = "";
      eventsEl.innerHTML = "";
      detailEl.innerHTML = "";
      payloadEl.textContent = "";
    }
  }

  main();
  refreshProjectStatus();
  refreshCaptureStatus();
})();

(() => {
  const liveVideoEl = document.querySelector("#project-live-video");
  const detectionOverlayEl = document.querySelector("#detection-overlay");
  const startCameraButtonEl = document.querySelector("#start-camera-button");
  const stopCameraButtonEl = document.querySelector("#stop-camera-button");
  const cameraStatusEl = document.querySelector("#camera-status");
  const liveDetectionListEl = document.querySelector("#live-detection-list");
  const CCTV_STREAM_ENDPOINT = "/api/v1/cctv-stream";
  let animationFrameId = null;
  let streamRunning = false;
  function setCameraStatus(kind, text) { if (!cameraStatusEl) return; cameraStatusEl.className = `status ${kind}`; cameraStatusEl.textContent = text; }
  function resizeDetectionOverlay() { if (!liveVideoEl || !detectionOverlayEl) return false; const width = liveVideoEl.clientWidth || detectionOverlayEl.clientWidth || 1280; const height = liveVideoEl.clientHeight || detectionOverlayEl.clientHeight || 720; detectionOverlayEl.width = width; detectionOverlayEl.height = height; return width > 0 && height > 0; }
  function escapeLocal(value) { return String(value).replace(/[&<>"']/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#039;" }[ch])); }
  function currentDemoDetections() { const tick = Date.now() / 1000; return [{ label: "도로 파손 후보", confidence: 0.78, x: 0.12 + Math.sin(tick) * 0.015, y: 0.58, w: 0.22, h: 0.18, color: "#ff5470" }, { label: "낙하물 후보", confidence: 0.66, x: 0.58, y: 0.50, w: 0.18, h: 0.16, color: "#f59e0b" }, { label: "정차 차량 후보", confidence: 0.71, x: 0.35, y: 0.28, w: 0.20, h: 0.20, color: "#10b981" }]; }
  function drawLoop() { if (!detectionOverlayEl || !liveVideoEl || !streamRunning) return; if (!resizeDetectionOverlay()) { animationFrameId = requestAnimationFrame(drawLoop); return; } const ctx = detectionOverlayEl.getContext("2d"); const { width, height } = detectionOverlayEl; ctx.clearRect(0, 0, width, height); const detections = currentDemoDetections(); detections.forEach((box) => { const x = box.x * width, y = box.y * height, w = box.w * width, h = box.h * height; ctx.strokeStyle = box.color; ctx.lineWidth = Math.max(2, Math.round(width / 320)); ctx.strokeRect(x, y, w, h); ctx.fillStyle = box.color; ctx.fillRect(x, Math.max(0, y - 28), Math.min(190, width - x), 26); ctx.fillStyle = "#fff"; ctx.font = "14px Inter, system-ui"; ctx.fillText(`${box.label} ${Math.round(box.confidence * 100)}%`, x + 6, Math.max(18, y - 9)); }); if (liveDetectionListEl) liveDetectionListEl.innerHTML = detections.map((item) => `<div class="detection-pill"><span>${escapeLocal(item.label)}</span><span>${Math.round(item.confidence * 100)}%</span></div>`).join(""); setCameraStatus("ok", "작업 PC Logitech CCTV 표시 중 · 모바일 카메라 사용 안 함"); animationFrameId = requestAnimationFrame(drawLoop); }
  function startProjectCamera() { if (!liveVideoEl) return; streamRunning = true; liveVideoEl.src = `${CCTV_STREAM_ENDPOINT}?ts=${Date.now()}`; liveVideoEl.onload = () => { if (streamRunning) drawLoop(); }; liveVideoEl.onerror = () => { stopProjectCamera(); setCameraStatus("error", "작업 PC CCTV 스트림 연결 실패 · 서버를 --enable-live-camera 옵션으로 실행했는지 확인하세요."); }; setCameraStatus("loading", "작업 PC Logitech CCTV 스트림 연결 중… 휴대폰 카메라는 열지 않습니다."); drawLoop(); }
  function stopProjectCamera() { streamRunning = false; if (animationFrameId) cancelAnimationFrame(animationFrameId); animationFrameId = null; if (liveVideoEl) { liveVideoEl.removeAttribute("src"); liveVideoEl.onload = null; liveVideoEl.onerror = null; } if (detectionOverlayEl) detectionOverlayEl.getContext("2d")?.clearRect(0, 0, detectionOverlayEl.width, detectionOverlayEl.height); setCameraStatus("loading", "작업 PC CCTV 스트림 중지됨 · 다시 시작할 수 있습니다."); }
  if (startCameraButtonEl && stopCameraButtonEl) { startCameraButtonEl.addEventListener("click", startProjectCamera); stopCameraButtonEl.addEventListener("click", stopProjectCamera); }
})();
