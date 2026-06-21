(() => {
  const statusEl = document.querySelector("#analysis-status");
  const summaryEl = document.querySelector("#risk-summary");
  const hazardFiltersEl = document.querySelector("#hazard-filters");
  const severityFiltersEl = document.querySelector("#severity-filters");
  const confidenceFiltersEl = document.querySelector("#confidence-filters");
  const roiFiltersEl = document.querySelector("#roi-filters");
  const mergeFiltersEl = document.querySelector("#merge-filters");
  const eventsEl = document.querySelector("#event-list");
  const detailEl = document.querySelector("#event-detail");
  const payloadEl = document.querySelector("#nav-payload-preview");
  const partnerAlertStatusEl = document.querySelector("#partner-alert-status");
  const partnerAlertSummaryEl = document.querySelector("#partner-alert-summary");
  const partnerAlertListEl = document.querySelector("#partner-alert-list");
  const partnerAlertPayloadEl = document.querySelector("#partner-alert-payload-preview");
  const captureStatusEl = document.querySelector("#capture-status");
  const captureSummaryEl = document.querySelector("#capture-summary");
  const modelStatusEl = document.querySelector("#model-status");
  const modelSummaryEl = document.querySelector("#model-summary");

  const API_ENDPOINT = "/api/v1/road-hazard-events";
  const PARTNER_ALERTS_ENDPOINT = "/api/v1/partner-road-alerts";
  const PRIVATE_CAPTURE_STATUS_ENDPOINT = "/api/v1/private-capture-status";
  const MODEL_STATUS_ENDPOINT = "/api/v1/model-status";
  const ALLOWED_EVENT_PRIVACY_MODES = new Set(["synthetic_public_demo", "private_aggregate_only"]);
  const ALLOWED_EVENT_SOURCES = {
    synthetic_public_demo: "synthetic_public_demo",
    private_aggregate_only: "private_aggregate_adapter",
  };

  const labelKo = {
    pothole: "포트홀/도로 파손",
    fallen_object: "낙하물/장애물",
    stopped_vehicle: "정차/사고 의심 차량",
    trash: "쓰레기/적재물",
    wild_animal: "야생동물",
    road_damage: "도로 파손",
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

  const authorityActionKo = {
    inspect_when_available: "순찰 시 확인",
    dispatch_road_crew: "도로 보수팀 출동",
    dispatch_tow_or_police: "견인/경찰 연계",
    clear_obstacle: "장애물 수거",
    clean_roadway: "노면 청소",
    coordinate_wildlife_response: "야생동물 대응 연계",
    urgent_repair: "긴급 보수",
  };

  const priorityKo = {
    p1: "P1 긴급",
    p2: "P2 주의",
    p3: "P3 관찰",
  };

  const state = {
    data: null,
    hazard: "all",
    severity: "all",
    minConfidence: "0",
    roadRoi: "all",
    mergeDuplicates: "false",
    selectedEventId: null,
  };

  function setStatus(kind, text) {
    statusEl.className = `status ${kind}`;
    statusEl.textContent = text;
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
      model_unconfigured: "모델 미설정",
      opencv_unavailable: "OpenCV 미사용",
      opencv_dnn_unavailable: "DNN 미지원",
      model_file_missing: "모델 파일 없음",
      model_load_failed: "모델 로드 실패",
      model_ready_local_only: "모델 준비됨",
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
    const roiFilter = data.roi_filter || {};
    if (roiFilter.schema_version !== "redacted-road-roi-filter.v1" || roiFilter.contains_roi_geometry !== false || roiFilter.contains_bounding_boxes !== false || roiFilter.contains_private_paths !== false || roiFilter.contains_media_references !== false) {
      throw new Error("도로 ROI 필터 공개 안전 플래그가 올바르지 않습니다.");
    }
    if (!Array.isArray(data.events) || !data.events.length) {
      throw new Error("공개 가능한 합성/집계 이벤트가 없습니다.");
    }
    const expectedSource = ALLOWED_EVENT_SOURCES[privacy.mode];
    if (!expectedSource || data.events.some((event) => event.source !== expectedSource)) {
      throw new Error("공개 가능한 합성/집계 이벤트만 렌더링할 수 있습니다.");
    }
  }

  function assertPartnerAlertsPrivacySafe(data) {
    const privacy = data.privacy || {};
    if (data.contract_version !== "partner-road-alerts.v1") {
      throw new Error(`허용되지 않은 partner contract_version: ${data.contract_version}`);
    }
    if (!ALLOWED_EVENT_PRIVACY_MODES.has(privacy.mode)) {
      throw new Error(`허용되지 않은 partner privacy.mode: ${privacy.mode}`);
    }
    if (privacy.synthetic_or_aggregate_only !== true || privacy.contains_real_camera_pixels !== false || privacy.contains_private_paths !== false || privacy.contains_private_filenames !== false || privacy.contains_private_media_urls !== false || privacy.contains_precise_gps !== false || privacy.publishable !== true) {
      throw new Error("파트너 알림 개인정보 안전 플래그가 올바르지 않습니다.");
    }
    if (!data.summary || typeof data.summary.alert_count !== "number") {
      throw new Error("partner summary가 올바르지 않습니다.");
    }
    if (!Array.isArray(data.alerts) || !data.alerts.length) {
      throw new Error("공개 가능한 파트너 알림이 없습니다.");
    }
  }

  function setPartnerAlertStatus(kind, text) {
    if (!partnerAlertStatusEl) return;
    partnerAlertStatusEl.className = `status ${kind}`;
    partnerAlertStatusEl.textContent = text;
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
    const roiFilter = data.roi_filter || {};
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
      <article class="mini-card">
        <span class="mini-label">도로 ROI 필터</span>
        <strong>${escapeHtml(roiFilter.applied ? roiFilter.scope : "전체")}</strong>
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
    const roiPresets = [
      ["all", "전체 화면"],
      ["lower_road", "하단 도로"],
      ["center_lane", "중앙 차로"],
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
    roiFiltersEl.innerHTML = roiPresets
      .map(([value, label]) => filterButton("roadRoi", value, label, state.roadRoi))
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
    if (state.hazard !== "all") params.set("hazard_type", state.hazard);
    if (state.severity !== "all") params.set("severity", state.severity);
    if (state.minConfidence !== "0") params.set("min_confidence", state.minConfidence);
    if (state.roadRoi !== "all") params.set("road_roi", state.roadRoi);
    if (state.mergeDuplicates === "true") params.set("merge_duplicates", "true");
    const query = params.toString();
    return query ? `${API_ENDPOINT}?${query}` : API_ENDPOINT;
  }

  function buildPartnerAlertsEndpoint() {
    const params = new URLSearchParams();
    params.set("audience", "all");
    params.set("min_severity", state.severity === "all" ? "low" : state.severity);
    params.set("merge_duplicates", "true");
    params.set("limit", "5");
    if (state.hazard !== "all") params.set("hazard_type", state.hazard);
    if (state.minConfidence !== "0") params.set("min_confidence", state.minConfidence);
    if (state.roadRoi !== "all") params.set("road_roi", state.roadRoi);
    return `${PARTNER_ALERTS_ENDPOINT}?${params.toString()}`;
  }

  function renderPartnerAlertSummary(data) {
    if (!partnerAlertSummaryEl) return;
    const summary = data.summary || {};
    partnerAlertSummaryEl.innerHTML = `
      <article class="mini-card"><span class="mini-label">알림 수</span><strong>${escapeHtml(summary.alert_count || 0)}건</strong></article>
      <article class="mini-card"><span class="mini-label">최고 위험도</span><strong>${escapeHtml(severityKo[summary.highest_severity] || summary.highest_severity || "확인 중")}</strong></article>
      <article class="mini-card"><span class="mini-label">주요 위험</span><strong>${escapeHtml(labelKo[summary.top_hazard] || summary.top_hazard || "-" )}</strong></article>
      <article class="mini-card"><span class="mini-label">대상</span><strong>${escapeHtml(data.audience || "all")}</strong></article>
      <article class="mini-card wide"><span class="mini-label">공개 안전</span><strong>synthetic/aggregate-only · precise_gps=false · camera_pixels=false</strong></article>
    `;
  }

  function renderPartnerAlerts(data) {
    if (!partnerAlertListEl || !partnerAlertPayloadEl) return;
    const alerts = data.alerts || [];
    partnerAlertListEl.innerHTML = alerts.map((alert) => `
      <article class="event-card severity-${escapeHtml(alert.severity)}">
        <div>
          <strong>${escapeHtml(labelKo[alert.hazard_type] || alert.hazard_type)} · ${escapeHtml(priorityKo[alert.priority] || alert.priority)}</strong>
          <p>${escapeHtml(alert.road_segment_id)} · TTL ${escapeHtml(alert.ttl_seconds)}초 · 신뢰도 ${Math.round(Number(alert.confidence || 0) * 100)}%</p>
          <p>${escapeHtml(alert.public_message)}</p>
        </div>
        <span>${escapeHtml(actionKo[alert.navigation_action] || alert.navigation_action)} / ${escapeHtml(authorityActionKo[alert.authority_action] || alert.authority_action)}</span>
      </article>
    `).join("");
    partnerAlertPayloadEl.textContent = JSON.stringify(data, null, 2);
  }

  async function refreshPartnerAlerts() {
    setPartnerAlertStatus("loading", "파트너 알림 API를 확인하는 중입니다…");
    const response = await fetch(buildPartnerAlertsEndpoint(), { cache: "no-store" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    assertPartnerAlertsPrivacySafe(data);
    renderPartnerAlertSummary(data);
    renderPartnerAlerts(data);
    const severityLabel = state.severity === "all" ? "전체 위험도" : `${severityKo[state.severity] || state.severity} 이상`;
    setPartnerAlertStatus("ok", `파트너 알림 확인 완료 · ${severityLabel} · 최대 5건 · 실제 GPS/카메라 프레임 0개 공개`);
  }

  async function refreshDashboardData() {
    await refreshEventData();
    await refreshPartnerAlerts();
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
    const roiLabel = state.roadRoi === "all" ? "ROI 전체" : `ROI ${state.roadRoi}`;
    setStatus("ok", `개인정보 안전 API 확인 완료 · ${eventFeedModeLabel(data)} · ${thresholdLabel} · ${roiLabel} · ${mergeLabel} · 실제 카메라 프레임 0개 공개`);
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

  function setModelStatus(kind, text) {
    if (!modelStatusEl) return;
    modelStatusEl.className = `status ${kind}`;
    modelStatusEl.textContent = text;
  }

  function assertModelStatusPrivacySafe(data) {
    const privacy = data.privacy || {};
    const checks = data.checks || {};
    if (data.schema_version !== "model-inference-status.v1") {
      throw new Error(`허용되지 않은 model status schema: ${data.schema_version}`);
    }
    if (privacy.contains_real_camera_pixels !== false || privacy.contains_private_paths !== false || privacy.contains_private_filenames !== false || privacy.contains_private_media_urls !== false || privacy.contains_commands !== false || privacy.publishes_frame_files !== false || privacy.publishable !== true) {
      throw new Error("모델 상태 개인정보 안전 플래그가 올바르지 않습니다.");
    }
    if (checks.model_path_redacted !== true) {
      throw new Error("모델 경로가 공개되지 않아야 합니다.");
    }
  }

  function renderModelStatus(data) {
    if (!modelSummaryEl) return;
    const checks = data.checks || {};
    modelSummaryEl.innerHTML = `
      <article class="mini-card"><span class="mini-label">모델 상태</span><strong>${escapeHtml(statusLabel(data.status))}</strong></article>
      <article class="mini-card"><span class="mini-label">OpenCV DNN</span><strong>${checks.opencv_dnn_available ? "사용 가능" : "대기"}</strong></article>
      <article class="mini-card"><span class="mini-label">모델 파일</span><strong>${checks.model_file_present ? "확인됨" : "미설정/없음"}</strong></article>
      <article class="mini-card"><span class="mini-label">신뢰도 기준</span><strong>${Math.round(Number(checks.confidence_threshold || 0) * 100)}%</strong></article>
      <article class="mini-card wide"><span class="mini-label">공개 안전</span><strong>모델 경로/파일명/프레임 미노출 · 실제 픽셀 공개 0개</strong></article>
    `;
  }

  async function refreshModelStatus() {
    try {
      const response = await fetch(MODEL_STATUS_ENDPOINT, { cache: "no-store" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const data = await response.json();
      assertModelStatusPrivacySafe(data);
      renderModelStatus(data);
      const ok = data.status === "model_ready_local_only";
      setModelStatus(ok ? "ok" : "loading", `로컬 모델 상태: ${statusLabel(data.status)} · 실제 프레임 공개 0개`);
    } catch (error) {
      setModelStatus("error", `모델 상태 로드 실패: ${error.message}`);
      if (modelSummaryEl) modelSummaryEl.innerHTML = "";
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
        refreshDashboardData().catch((error) => {
          setStatus("error", `대시보드 로드 실패: ${error.message}`);
          setPartnerAlertStatus("error", `파트너 알림 로드 실패: ${error.message}`);
        });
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
      await refreshDashboardData();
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
      setPartnerAlertStatus("error", `파트너 알림 로드 실패: ${error.message}`);
      if (partnerAlertSummaryEl) partnerAlertSummaryEl.innerHTML = "";
      if (partnerAlertListEl) partnerAlertListEl.innerHTML = "";
      if (partnerAlertPayloadEl) partnerAlertPayloadEl.textContent = "";
    }
  }

  main();
  refreshCaptureStatus();
  refreshModelStatus();
})();

(() => {
  const liveVideoEl = document.querySelector("#project-live-video");
  const detectionOverlayEl = document.querySelector("#detection-overlay");
  const startCameraButtonEl = document.querySelector("#start-camera-button");
  const stopCameraButtonEl = document.querySelector("#stop-camera-button");
  const cameraStatusEl = document.querySelector("#camera-status");
  const liveDetectionListEl = document.querySelector("#live-detection-list");
  const CCTV_STREAM_ENDPOINT = "/api/v1/cctv-stream";
  const LIVE_DETECTIONS_ENDPOINT = "/api/v1/live-detections";
  const colorByHazard = { stopped_vehicle: "#10b981", fallen_object: "#f59e0b", wild_animal: "#a78bfa", object_candidate: "#60a5fa", pothole: "#ff5470", road_damage: "#ff5470", trash: "#f59e0b" };
  const labelByHazard = { stopped_vehicle: "정차 차량", fallen_object: "낙하물", wild_animal: "야생동물", object_candidate: "객체 후보", pothole: "포트홀", road_damage: "도로 파손", trash: "쓰레기/적재물" };
  let animationFrameId = null;
  let detectionTimerId = null;
  let streamRunning = false;
  let latestDetections = [];
  let latestStats = { stream: {}, detector: {}, status: "idle" };
  let latestDetectionsReceivedAt = 0;
  let latestFrameMeta = { fresh: false, frameId: null, streamFrameId: null, detectorFrameId: null };
  const STALE_OVERLAY_MS = 1600;

  function setCameraStatus(kind, text) { if (!cameraStatusEl) return; cameraStatusEl.className = `status ${kind}`; cameraStatusEl.textContent = text; }
  function escapeLocal(value) { return String(value).replace(/[&<>"']/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#039;" }[ch])); }
  function formatPercent(value) { return `${Math.round(Number(value || 0) * 100)}%`; }
  function displayLabel(item) {
    const hazard = item.hazard_type || "object_candidate";
    const base = item.risk_label || labelByHazard[hazard] || hazard;
    return item.model_class ? `${base} (${item.model_class})` : base;
  }
  function displayAction(item) {
    const action = item.recommended_action || "caution";
    const labels = { monitor: "관찰", caution: "주의", slow_down: "감속", slow_down_watch: "감속·주시", avoid_object: "회피", lane_change_alert: "차선 변경 주의" };
    return labels[action] || action;
  }
  function resizeDetectionOverlay() { if (!liveVideoEl || !detectionOverlayEl) return false; const width = liveVideoEl.clientWidth || detectionOverlayEl.clientWidth || 1280; const height = liveVideoEl.clientHeight || detectionOverlayEl.clientHeight || 720; if (detectionOverlayEl.width !== width) detectionOverlayEl.width = width; if (detectionOverlayEl.height !== height) detectionOverlayEl.height = height; return width > 0 && height > 0; }
  function renderedImageRect() {
    const canvasWidth = detectionOverlayEl?.width || liveVideoEl?.clientWidth || 0;
    const canvasHeight = detectionOverlayEl?.height || liveVideoEl?.clientHeight || 0;
    const naturalWidth = liveVideoEl?.naturalWidth || canvasWidth;
    const naturalHeight = liveVideoEl?.naturalHeight || canvasHeight;
    if (!canvasWidth || !canvasHeight || !naturalWidth || !naturalHeight) return { x: 0, y: 0, width: canvasWidth, height: canvasHeight };
    const fit = window.getComputedStyle(liveVideoEl).objectFit || "fill";
    if (fit === "contain" || fit === "cover") {
      const scale = fit === "cover" ? Math.max(canvasWidth / naturalWidth, canvasHeight / naturalHeight) : Math.min(canvasWidth / naturalWidth, canvasHeight / naturalHeight);
      const width = naturalWidth * scale;
      const height = naturalHeight * scale;
      return { x: (canvasWidth - width) / 2, y: (canvasHeight - height) / 2, width, height };
    }
    return { x: 0, y: 0, width: canvasWidth, height: canvasHeight };
  }
  function renderDetectionPanel() {
    if (!liveDetectionListEl) return;
    const streamFps = Number(latestStats.stream?.output_fps || latestStats.stream?.stream_fps || 0).toFixed(1);
    const sourceFps = Number(latestStats.stream?.source_fps || latestStats.stream?.stream_fps || 0).toFixed(1);
    const detectionFps = Number(latestStats.detector?.detection_fps || 0).toFixed(1);
    const inferenceMs = Number(latestStats.detector?.inference_ms || 0).toFixed(0);
    const ageMs = Number(latestStats.detector?.updated_age_ms || 0);
    const thresholdPercent = Math.round(Number(latestStats.detector?.confidence_threshold || 0.6) * 100);
    const inputSize = Number(latestStats.detector?.input_size || 640);
    const targetFps = Number(latestStats.detector?.target_fps || 0).toFixed(1);
    const freshness = latestFrameMeta.fresh ? "fresh" : "cleared";
    const framePair = latestFrameMeta.detectorFrameId || latestFrameMeta.streamFrameId ? `${latestFrameMeta.detectorFrameId || "-"} / ${latestFrameMeta.streamFrameId || "-"}` : "-";
    const header = `<div class="detection-pill"><span>영상 송출 FPS</span><span>${streamFps}</span></div><div class="detection-pill"><span>원본 수신 FPS</span><span>${sourceFps}</span></div><div class="detection-pill"><span>탐지 FPS</span><span>${detectionFps}/${targetFps} · ${inferenceMs}ms</span></div><div class="detection-pill"><span>모델 설정</span><span>${thresholdPercent}% · ${inputSize}px</span></div><div class="detection-pill"><span>탐지 최신성</span><span>${freshness} · ${ageMs}ms · ${framePair}</span></div>`;
    const rows = latestDetections.length ? latestDetections.map((item, idx) => `<div class="detection-pill"><span>${idx + 1}. ${escapeLocal(displayLabel(item))}</span><span>${escapeLocal(displayAction(item))} · ${formatPercent(item.confidence)}</span></div>`).join("") : `<div class="detection-pill"><span>${thresholdPercent}% 이상 실시간 감지 없음</span><span>0</span></div>`;
    liveDetectionListEl.innerHTML = header + rows;
  }
  async function refreshLiveDetections() {
    if (!streamRunning) return;
    try {
      const params = new URLSearchParams({ ts: String(Date.now()) });
      if (state.roadRoi && state.roadRoi !== "all") params.set("road_roi", state.roadRoi);
      const response = await fetch(`${LIVE_DETECTIONS_ENDPOINT}?${params.toString()}`, { cache: "no-store" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const payload = await response.json();
      if (payload.schema_version !== "live-detections.v1") throw new Error("invalid live detections schema");
      latestFrameMeta = {
        fresh: payload.fresh === true,
        frameId: payload.frame_id ?? null,
        streamFrameId: payload.stream_frame_id ?? null,
        detectorFrameId: payload.detector_frame_id ?? null,
      };
      latestDetections = latestFrameMeta.fresh && Array.isArray(payload.detections) ? payload.detections : [];
      latestStats = { stream: payload.stream || {}, detector: payload.detector || {}, status: payload.status || "unknown" };
      latestDetectionsReceivedAt = Date.now();
      renderDetectionPanel();
    } catch (error) {
      latestDetections = [];
      latestStats = { stream: {}, detector: {}, status: "error" };
      latestFrameMeta = { fresh: false, frameId: null, streamFrameId: null, detectorFrameId: null };
      latestDetectionsReceivedAt = 0;
      if (liveDetectionListEl) liveDetectionListEl.innerHTML = `<div class="detection-pill"><span>실제 탐지 대기</span><span>${escapeLocal(error.message)}</span></div>`;
    } finally {
      if (streamRunning) detectionTimerId = setTimeout(refreshLiveDetections, 500);
    }
  }
  function drawLoop() {
    if (!detectionOverlayEl || !liveVideoEl || !streamRunning) return;
    if (!resizeDetectionOverlay()) { animationFrameId = requestAnimationFrame(drawLoop); return; }
    const ctx = detectionOverlayEl.getContext("2d");
    const { width, height } = detectionOverlayEl;
    ctx.clearRect(0, 0, width, height);
    const detectorAgeMs = Number(latestStats.detector?.updated_age_ms || 0);
    const payloadAgeMs = latestDetectionsReceivedAt ? Date.now() - latestDetectionsReceivedAt : Number.POSITIVE_INFINITY;
    const visibleDetections = (latestFrameMeta.fresh && payloadAgeMs <= STALE_OVERLAY_MS && detectorAgeMs <= STALE_OVERLAY_MS) ? latestDetections : [];
    const imageRect = renderedImageRect();
    ctx.font = "700 16px system-ui, -apple-system, Segoe UI, sans-serif";
    ctx.lineWidth = 3;
    visibleDetections.forEach((item) => {
      const bbox = Array.isArray(item.bbox_norm) ? item.bbox_norm : null;
      if (!bbox || bbox.length !== 4) return;
      const rawX = imageRect.x + Number(bbox[0]) * imageRect.width;
      const rawY = imageRect.y + Number(bbox[1]) * imageRect.height;
      const rawW = Number(bbox[2]) * imageRect.width;
      const rawH = Number(bbox[3]) * imageRect.height;
      if (rawW < 2 || rawH < 2 || rawX + rawW <= 0 || rawY + rawH <= 0 || rawX >= width || rawY >= height) return;
      const x = Math.max(0, rawX);
      const y = Math.max(0, rawY);
      const w = Math.min(width - x, rawW - Math.max(0, -rawX));
      const h = Math.min(height - y, rawH - Math.max(0, -rawY));
      if (w < 2 || h < 2) return;
      const color = colorByHazard[item.hazard_type] || colorByHazard.object_candidate;
      const text = `${displayLabel(item)} ${formatPercent(item.confidence)}`;
      ctx.strokeStyle = color;
      ctx.fillStyle = color;
      ctx.strokeRect(x, y, w, h);
      const textWidth = Math.min(width - x, Math.max(120, ctx.measureText(text).width + 18));
      const labelY = Math.max(0, y - 28);
      ctx.fillRect(x, labelY, textWidth, 28);
      ctx.fillStyle = "#ffffff";
      ctx.fillText(text, x + 8, labelY + 20);
    });
    const statusText = visibleDetections.length
      ? "작업 PC Logitech CCTV 표시 중 · 현재 프레임 기준 fresh 탐지 오버레이"
      : "작업 PC Logitech CCTV 표시 중 · fresh 탐지 없음, 오버레이 비움";
    setCameraStatus("ok", statusText);
    animationFrameId = requestAnimationFrame(drawLoop);
  }
  function startProjectCamera() { if (!liveVideoEl) return; streamRunning = true; latestDetections = []; latestStats = { stream: {}, detector: {}, status: "starting" }; latestFrameMeta = { fresh: false, frameId: null, streamFrameId: null, detectorFrameId: null }; latestDetectionsReceivedAt = 0; liveVideoEl.src = `${CCTV_STREAM_ENDPOINT}?ts=${Date.now()}`; liveVideoEl.onload = () => { if (streamRunning) drawLoop(); }; liveVideoEl.onerror = () => { stopProjectCamera(); setCameraStatus("error", "작업 PC CCTV 스트림 연결 실패 · Windows bridge URL/카메라 점유/프레임 반환 상태를 확인하세요."); }; setCameraStatus("loading", "작업 PC Logitech CCTV 스트림 연결 중… 실제 객체탐지를 준비합니다."); renderDetectionPanel(); refreshLiveDetections(); drawLoop(); }
  function stopProjectCamera() { streamRunning = false; if (animationFrameId) cancelAnimationFrame(animationFrameId); if (detectionTimerId) clearTimeout(detectionTimerId); animationFrameId = null; detectionTimerId = null; latestDetections = []; latestStats = { stream: {}, detector: {}, status: "stopped" }; latestFrameMeta = { fresh: false, frameId: null, streamFrameId: null, detectorFrameId: null }; latestDetectionsReceivedAt = 0; if (liveVideoEl) { liveVideoEl.removeAttribute("src"); liveVideoEl.onload = null; liveVideoEl.onerror = null; } if (detectionOverlayEl) detectionOverlayEl.getContext("2d")?.clearRect(0, 0, detectionOverlayEl.width, detectionOverlayEl.height); if (liveDetectionListEl) liveDetectionListEl.innerHTML = ""; setCameraStatus("loading", "작업 PC CCTV 스트림 중지됨 · 다시 시작할 수 있습니다."); }
  if (startCameraButtonEl && stopCameraButtonEl) { startCameraButtonEl.addEventListener("click", startProjectCamera); stopCameraButtonEl.addEventListener("click", stopProjectCamera); }
  const autoStartCamera = new URLSearchParams(window.location.search).get("autostart") === "1";
  if (autoStartCamera) {
    window.setTimeout(startProjectCamera, 300);
  }
})();
