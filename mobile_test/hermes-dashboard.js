(() => {
  const statusMessageEl = document.querySelector("#project-status-message");
  const summaryEl = document.querySelector("#project-status-summary");
  const automationListEl = document.querySelector("#project-automation-list");
  const serviceListEl = document.querySelector("#project-service-list");
  const taskListEl = document.querySelector("#project-task-list");
  const PROJECT_STATUS_ENDPOINT = "/api/v1/project-status";

  const labelMap = {
    working: "작업 중",
    paused: "자동작업 중지",
    idle: "대기",
    unknown: "확인 불가",
    online: "온라인",
    in_progress: "진행 중",
    done: "완료",
    queued: "대기",
    clean: "깨끗함",
    dirty: "변경 있음",
    ok: "정상",
    error: "오류",
  };

  function statusLabel(value) {
    return labelMap[value] || value || "확인 중";
  }

  function statusClass(value) {
    if (value === "paused" || value === "queued" || value === "idle") return "paused";
    if (value === "error" || value === "unknown") return "error";
    return "ok";
  }

  function escapeHtml(value) {
    return String(value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/\"/g, "&quot;")
      .replace(/'/g, "&#039;");
  }

  function setStatus(kind, text) {
    statusMessageEl.className = `status ${kind}`;
    statusMessageEl.textContent = text;
  }

  function assertStatusSafe(data) {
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

  function renderStatus(data) {
    const git = data.git || {};
    const automation = data.automation || {};
    const overall = data.overall_status || "unknown";
    summaryEl.innerHTML = `
      <article class="mini-card">
        <span class="mini-label">현재 상태</span>
        <strong>${escapeHtml(statusLabel(overall))}</strong>
      </article>
      <article class="mini-card">
        <span class="mini-label">자동작업</span>
        <strong>active ${escapeHtml(automation.active_count ?? 0)} · paused ${escapeHtml(automation.paused_count ?? 0)}</strong>
      </article>
      <article class="mini-card">
        <span class="mini-label">최근 오류 Job</span>
        <strong>${escapeHtml(automation.error_count ?? 0)}개</strong>
      </article>
      <article class="mini-card">
        <span class="mini-label">Git</span>
        <strong>${escapeHtml(git.branch || "확인 중")} · ${escapeHtml(statusLabel(git.working_tree))}</strong>
      </article>
      <article class="mini-card wide">
        <span class="mini-label">현재 포커스</span>
        <strong>${escapeHtml(data.current_focus || "확인 중")}</strong>
      </article>
    `;

    automationListEl.innerHTML = (automation.jobs || []).map((job) => `
      <div class="status-row">
        <div><strong>${escapeHtml(job.name)}</strong><span>${escapeHtml(job.schedule)} · last=${escapeHtml(statusLabel(job.last_status))}</span></div>
        <span class="badge ${statusClass(job.state)}">${escapeHtml(statusLabel(job.state))}</span>
      </div>
    `).join("");

    serviceListEl.innerHTML = (data.services || []).map((service) => `
      <div class="status-row">
        <div><strong>${escapeHtml(service.name)}</strong><span>${escapeHtml(service.endpoint)}</span></div>
        <span class="badge ${statusClass(service.status)}">${escapeHtml(statusLabel(service.status))}</span>
      </div>
    `).join("");

    taskListEl.innerHTML = (data.tasks || []).map((task) => `
      <article class="task-item" data-state="${escapeHtml(task.status)}">
        <strong>${escapeHtml(task.label)} <span>${escapeHtml(statusLabel(task.status))}</span></strong>
        <span class="muted">${escapeHtml(task.detail)}</span>
      </article>
    `).join("");
  }

  async function refresh() {
    try {
      const response = await fetch(PROJECT_STATUS_ENDPOINT, { cache: "no-store" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const data = await response.json();
      assertStatusSafe(data);
      renderStatus(data);
      setStatus(statusClass(data.overall_status), `작업 상태 갱신 완료 · ${statusLabel(data.overall_status)} · ${data.refresh_interval_seconds}초마다 자동 새로고침`);
      window.setTimeout(refresh, (data.refresh_interval_seconds || 10) * 1000);
    } catch (error) {
      setStatus("error", `헤르메스 작업 상태 로드 실패: ${error.message}`);
      window.setTimeout(refresh, 10000);
    }
  }

  if (statusMessageEl && summaryEl && automationListEl && serviceListEl && taskListEl) {
    refresh();
  }
})();
