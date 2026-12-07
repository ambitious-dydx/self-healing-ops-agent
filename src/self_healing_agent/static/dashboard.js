(() => {
  "use strict";

  const SCENARIO_DEFAULTS = {
    latency_spike: "payment-service",
    error_burst: "inventory-service",
    cpu_saturation: "search-service",
    bad_deploy: "notification-service",
  };

  const state = {
    health: null,
    services: [],
    approvals: [],
    actions: [],
    audit: [],
    analysis: null,
    cycle: null,
    loading: false,
  };

  const $ = (id) => document.getElementById(id);
  const API_KEY_STORAGE = "self-healing-api-key";

  // ---------------------------------------------------------------------------
  // Formatting and safety helpers
  // ---------------------------------------------------------------------------
  const escapeHtml = (value) =>
    String(value ?? "").replace(
      /[&<>"']/g,
      (char) =>
        ({
          "&": "&amp;",
          "<": "&lt;",
          ">": "&gt;",
          '"': "&quot;",
          "'": "&#039;",
        })[char],
    );

  const humanize = (value) =>
    String(value ?? "")
      .replace(/[_-]+/g, " ")
      .replace(/\b\w/g, (char) => char.toUpperCase());

  const clamp = (value, min = 0, max = 1) => {
    const number = Number(value);
    if (!Number.isFinite(number)) return min;
    return Math.min(max, Math.max(min, number));
  };

  const percent = (value, digits = 0) => `${(clamp(value) * 100).toFixed(digits)}%`;

  const latency = (value) => {
    const number = Number(value);
    if (!Number.isFinite(number)) return "–";
    return number >= 1000 ? `${(number / 1000).toFixed(2)}s` : `${Math.round(number)}ms`;
  };

  const formatTime = (value) => {
    if (!value) return "–";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    return date.toLocaleString([], {
      month: "short",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  };

  const shortId = (value, length = 12) => {
    const text = String(value ?? "");
    return text.length > length ? `${text.slice(0, length)}…` : text;
  };

  const metricValue = (value) => {
    if (typeof value === "number") {
      return Number.isInteger(value) ? String(value) : value.toFixed(3).replace(/0+$/, "").replace(/\.$/, "");
    }
    return String(value ?? "–");
  };

  const statusKey = (status) =>
    ["healthy", "degraded", "protected"].includes(status) ? status : "neutral";

  const riskKey = (risk) => (["low", "medium", "high"].includes(risk) ? risk : "");

  const actionStatusKey = (status) =>
    [
      "proposed",
      "awaiting_approval",
      "approved",
      "rejected",
      "dry_run",
      "executed",
      "failed",
      "rolled_back",
    ].includes(status)
      ? status
      : "";

  const meterClass = (value, warm = 0.6, hot = 0.8) => {
    const number = clamp(value);
    if (number >= hot) return "is-hot";
    if (number >= warm) return "is-warm";
    return "";
  };

  const eventClass = (event) => {
    const text = String(event ?? "").toLowerCase();
    if (text.includes("fail")) return "failure";
    if (text.includes("approval")) return "approval";
    if (
      text.includes("execut") ||
      text.includes("rollback") ||
      text.includes("snapshot") ||
      text.includes("dry_run")
    ) {
      return "execution";
    }
    return "";
  };

  function toast(message, type = "info") {
    const region = $("toastRegion");
    const item = document.createElement("div");
    item.className = `toast ${type}`;
    item.textContent = message;
    region.append(item);
    window.setTimeout(() => item.remove(), 5200);
  }

  // ---------------------------------------------------------------------------
  // API
  // ---------------------------------------------------------------------------
  async function api(path, { method = "GET", body, headers = {} } = {}) {
    const init = {
      method,
      headers: { Accept: "application/json", ...headers },
    };
    const apiKey = $("apiKey")?.value.trim();
    if (apiKey) init.headers["X-API-Key"] = apiKey;
    if (body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }
    const response = await fetch(path, init);
    const contentType = response.headers.get("content-type") || "";
    const payload = contentType.includes("application/json")
      ? await response.json()
      : await response.text();
    if (!response.ok) {
      const detail =
        payload && typeof payload === "object" ? payload.detail : payload;
      throw new Error(detail || `Request failed with ${response.status}`);
    }
    return payload;
  }

  async function withBusy(button, task) {
    if (!button || button.disabled) return undefined;
    const original = button.textContent;
    button.disabled = true;
    button.textContent = "Working…";
    try {
      return await task();
    } finally {
      button.disabled = false;
      button.textContent = original;
    }
  }

  const operator = () => $("operatorName").value.trim() || "dashboard-operator";

  // ---------------------------------------------------------------------------
  // Rendering
  // ---------------------------------------------------------------------------
  function renderBadges() {
    const health = state.health;
    const target = $("systemBadges");
    if (!health) {
      target.innerHTML = '<span class="badge badge-muted">API unavailable</span>';
      return;
    }
    const badges = [
      {
        label: health.dry_run ? "Dry run" : "Live mutations",
        className: health.dry_run ? "badge-warn" : "badge-danger",
      },
      {
        label: health.auto_execute
          ? `Auto ≤ ${health.auto_execute_max_risk}`
          : "Auto off",
        className: health.auto_execute ? "badge-info" : "badge-muted",
      },
      {
        label: health.llm_available ? "LLM planner" : "Rules only",
        className: health.llm_available ? "badge-info" : "badge-muted",
      },
      {
        label: health.auth_enabled ? "API key on" : "API key off",
        className: health.auth_enabled ? "badge-good" : "badge-warn",
      },
    ];
    target.innerHTML = badges
      .map(
        (badge) =>
          `<span class="badge ${badge.className}">${escapeHtml(badge.label)}</span>`,
      )
      .join("");
  }

  function renderKpis() {
    $("kpiServices").textContent = String(state.services.length);
    $("kpiDegraded").textContent = String(
      state.services.filter((service) => service.status === "degraded").length,
    );
    $("kpiApprovals").textContent = String(state.approvals.length);
    $("kpiExecuted").textContent = String(
      state.actions.filter((action) => action.status === "executed").length,
    );
  }

  function renderServices() {
    const target = $("serviceGrid");
    if (!state.services.length) {
      target.innerHTML = '<div class="empty-state compact">No services returned.</div>';
      return;
    }
    target.innerHTML = state.services
      .map((service) => {
        const cpu = clamp(service.cpu);
        const errorRate = clamp(service.error_rate);
        const status = service.circuit_breaker_open ? "protected" : service.status;
        const key = statusKey(status);
        const cardClass =
          key === "degraded" ? "is-degraded" : key === "protected" ? "is-protected" : "";
        return `
          <article class="service-card ${cardClass}">
            <div class="service-top">
              <div>
                <span class="service-name">${escapeHtml(service.name)}</span>
                <span class="service-version">v${escapeHtml(service.version)}</span>
              </div>
              <span class="status-pill status-${key}">${escapeHtml(status)}</span>
            </div>
            <div class="service-facts">
              <span>replicas <strong>${escapeHtml(service.replicas)}</strong></span>
              <span>latency <strong>${escapeHtml(latency(service.latency_ms))}</strong></span>
              <span>errors <strong>${escapeHtml(percent(errorRate))}</strong></span>
            </div>
            <div class="meter-row">
              <span>CPU</span>
              <progress class="${meterClass(cpu)}" max="1" value="${cpu}"></progress>
              <span>${escapeHtml(percent(cpu))}</span>
            </div>
            <div class="meter-row">
              <span>Errors</span>
              <progress class="${meterClass(errorRate, 0.2, 0.5)}" max="1" value="${errorRate}"></progress>
              <span>${escapeHtml(percent(errorRate))}</span>
            </div>
          </article>`;
      })
      .join("");
    $("clusterUpdated").textContent = `Updated ${new Date().toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    })}`;
  }

  function renderServiceOptions() {
    const select = $("faultService");
    const previous = select.value;
    const scenario = document.querySelector('input[name="scenario"]:checked')?.value;
    select.innerHTML = state.services
      .map(
        (service) =>
          `<option value="${escapeHtml(service.name)}">${escapeHtml(service.name)}</option>`,
      )
      .join("");
    const preferred = previous || SCENARIO_DEFAULTS[scenario];
    if (preferred && state.services.some((service) => service.name === preferred)) {
      select.value = preferred;
    }
  }

  function renderAnalysis(analysis, primaryCauseId) {
    const causeTarget = $("causeList");
    const summary = $("cycleSummary");
    if (!analysis) {
      causeTarget.innerHTML = `
        <div class="empty-state">
          <strong>No analysis yet.</strong>
          <span>Inject a fault, then run a cycle or analyze the signals.</span>
        </div>`;
      summary.hidden = true;
      return;
    }

    const causes = (analysis.root_causes || []).slice(0, 5);
    if (!causes.length) {
      causeTarget.innerHTML =
        '<div class="empty-state compact">No candidates in this window.</div>';
    } else {
      causeTarget.innerHTML = causes
        .map((cause, index) => {
          const score = clamp(cause.score, 0, 1.25);
          const scorePercent = Math.min(100, score * 100);
          const isPrimary = cause.id === primaryCauseId || (!primaryCauseId && index === 0);
          const reasons = (cause.reasons || [])
            .slice(0, 4)
            .map((reason) => `<li>${escapeHtml(reason)}</li>`)
            .join("");
          const evidence = (cause.evidence || [])
            .slice(0, 7)
            .map(
              (item) => `
                <span class="evidence-chip" title="${escapeHtml(item.detail)}">
                  <strong>${escapeHtml(item.signal)}</strong>
                  ${escapeHtml(metricValue(item.value))}
                </span>`,
            )
            .join("");
          return `
            <article class="cause-card ${isPrimary ? "is-primary" : ""}">
              <div class="cause-rank">#${index + 1}</div>
              <div>
                <div class="cause-head">
                  <span class="cause-service">${escapeHtml(cause.service)}</span>
                  <span class="cause-type">${escapeHtml(humanize(cause.cause_type))}</span>
                  <span class="cause-score">score ${score.toFixed(2)}</span>
                </div>
                <div class="cause-meter">
                  <progress max="100" value="${scorePercent.toFixed(1)}"></progress>
                </div>
                <ul class="cause-reasons">${reasons}</ul>
                <div class="evidence-row">${evidence}</div>
              </div>
            </article>`;
        })
        .join("");
    }

    const cycleAction = state.cycle?.action;
    if (cycleAction) {
      summary.hidden = false;
      summary.innerHTML = `
        <span class="badge badge-info">${escapeHtml(humanize(cycleAction.action_type))}</span>
        <span>${escapeHtml(cycleAction.service)}</span>
        <span class="risk-pill risk-${escapeHtml(riskKey(cycleAction.risk))}">${escapeHtml(cycleAction.risk)} risk</span>
        <span class="status-chip ${escapeHtml(actionStatusKey(cycleAction.status))}">${escapeHtml(humanize(cycleAction.status))}</span>
        <span>${escapeHtml(analysis.summary)}</span>`;
    } else {
      summary.hidden = false;
      summary.innerHTML = `
        <span class="badge badge-info">${escapeHtml(analysis.services_analyzed)} services</span>
        <span>${escapeHtml(analysis.summary)}</span>`;
    }
  }

  function actionForApproval(approval) {
    return state.actions.find((action) => action.id === approval.action_id);
  }

  function renderApprovals() {
    $("approvalCount").textContent = String(state.approvals.length);
    const target = $("approvalList");
    if (!state.approvals.length) {
      target.innerHTML = '<div class="empty-state compact">No approvals waiting.</div>';
      return;
    }
    target.innerHTML = state.approvals
      .map((approval) => {
        const action = actionForApproval(approval);
        const risk = action?.risk || "unknown";
        return `
          <article class="approval-card risk-${escapeHtml(riskKey(risk))}">
            <div class="card-top">
              <div>
                <span class="card-title">${escapeHtml(humanize(action?.action_type || "action"))} · ${escapeHtml(action?.service || "unknown service")}</span>
                <span class="card-subtitle">${escapeHtml(shortId(approval.id))} · ${escapeHtml(formatTime(approval.requested_at))}</span>
              </div>
              <span class="risk-pill risk-${escapeHtml(riskKey(risk))}">${escapeHtml(risk)}</span>
            </div>
            <p class="card-rationale">${escapeHtml(action?.rationale || "Approval requested by the agent.")}</p>
            <div class="card-meta">
              <span>action ${escapeHtml(shortId(approval.action_id))}</span>
              <span>status ${escapeHtml(approval.status)}</span>
            </div>
            <div class="card-actions">
              <button class="btn btn-small btn-approve" type="button" data-approve="${escapeHtml(approval.id)}">Approve</button>
              <button class="btn btn-small btn-reject" type="button" data-reject="${escapeHtml(approval.id)}">Reject</button>
            </div>
          </article>`;
      })
      .join("");
  }

  function renderActions() {
    const target = $("actionList");
    if (!state.actions.length) {
      target.innerHTML = '<div class="empty-state compact">No actions recorded.</div>';
      return;
    }
    target.innerHTML = state.actions
      .slice(0, 40)
      .map((action) => {
        const risk = action.risk;
        const canRollback = action.status === "executed";
        return `
          <article class="action-card risk-${escapeHtml(riskKey(risk))}">
            <div class="card-top">
              <div>
                <span class="card-title">${escapeHtml(humanize(action.action_type))} · ${escapeHtml(action.service)}</span>
                <span class="card-subtitle">${escapeHtml(shortId(action.id))} · ${escapeHtml(formatTime(action.created_at))}</span>
              </div>
              <span class="status-chip ${escapeHtml(actionStatusKey(action.status))}">${escapeHtml(humanize(action.status))}</span>
            </div>
            <p class="card-rationale">${escapeHtml(action.rationale)}</p>
            <div class="card-meta">
              <span class="risk-pill risk-${escapeHtml(riskKey(risk))}">${escapeHtml(risk)} risk</span>
              <span>${action.dry_run ? "dry run" : "live"}</span>
              <span>${escapeHtml(action.source)}</span>
              ${action.executed_at ? `<span>exec ${escapeHtml(formatTime(action.executed_at))}</span>` : ""}
            </div>
            ${
              canRollback
                ? `<div class="card-actions">
                     <button class="btn btn-small btn-rollback" type="button" data-rollback="${escapeHtml(action.id)}">Rollback</button>
                   </div>`
                : ""
            }
          </article>`;
      })
      .join("");
  }

  function renderAudit() {
    const body = $("auditBody");
    const empty = $("auditEmpty");
    if (!state.audit.length) {
      body.innerHTML = "";
      empty.hidden = false;
      return;
    }
    empty.hidden = true;
    body.innerHTML = state.audit
      .map(
        (record) => `
          <tr>
            <td class="mono">${escapeHtml(formatTime(record.timestamp))}</td>
            <td><span class="event ${escapeHtml(eventClass(record.event_type))}">${escapeHtml(record.event_type)}</span></td>
            <td>${escapeHtml(record.actor)}</td>
            <td title="${escapeHtml(record.message)}">${escapeHtml(record.message)}</td>
            <td class="mono" title="${escapeHtml(record.action_id || "")}">${escapeHtml(shortId(record.action_id || "–", 16))}</td>
          </tr>`,
      )
      .join("");
  }

  function renderAll() {
    renderKpis();
    renderServices();
    renderServiceOptions();
    renderApprovals();
    renderActions();
    renderAudit();
    renderAnalysis(state.analysis, state.cycle?.cause?.id);
  }

  // ---------------------------------------------------------------------------
  // Loading
  // ---------------------------------------------------------------------------
  async function loadHealth() {
    state.health = await api("/healthz");
    renderBadges();
  }

  async function refreshDashboard({ announce = false } = {}) {
    const requests = [
      ["services", "/demo/services"],
      ["approvals", "/approvals?status=pending"],
      ["actions", "/actions?limit=100"],
      ["audit", "/audit?limit=30"],
    ];
    const results = await Promise.allSettled(
      requests.map(([, path]) => api(path)),
    );
    const errors = [];
    results.forEach((result, index) => {
      const key = requests[index][0];
      if (result.status === "fulfilled") {
        state[key] = result.value;
      } else {
        errors.push(`${key}: ${result.reason?.message || result.reason}`);
      }
    });
    renderAll();
    if (errors.length) {
      const message = `Refresh failed for ${errors.join("; ")}`;
      if (announce) toast(message, "error");
      console.error(message);
    } else if (announce) {
      toast("Dashboard refreshed.", "success");
    }
  }

  // ---------------------------------------------------------------------------
  // Actions
  // ---------------------------------------------------------------------------
  async function runCycle(button) {
    await withBusy(button, async () => {
      try {
        const result = await api("/agent/cycle", { method: "POST" });
        state.cycle = result;
        state.analysis = result.analysis;
        renderAnalysis(result.analysis, result.cause.id);
        const approval = result.approval ? " Approval requested." : "";
        toast(
          `Cycle complete: ${humanize(result.action.action_type)} is ${humanize(result.action.status)}.${approval}`,
          result.approval ? "warn" : "success",
        );
        await refreshDashboard();
      } catch (error) {
        toast(`Cycle failed: ${error.message}`, "error");
      }
    });
  }

  async function analyzeOnly(button) {
    await withBusy(button, async () => {
      try {
        const analysis = await api("/agent/analyze", { method: "POST" });
        state.analysis = analysis;
        state.cycle = null;
        renderAnalysis(analysis, analysis.root_causes?.[0]?.id);
        toast("Signals analyzed. No remediation was proposed.", "success");
      } catch (error) {
        toast(`Analysis failed: ${error.message}`, "error");
      }
    });
  }

  async function injectFault(button) {
    const scenario = document.querySelector('input[name="scenario"]:checked')?.value;
    const service = $("faultService").value || null;
    if (!scenario) {
      toast("Choose a fault scenario.", "warn");
      return;
    }
    await withBusy(button, async () => {
      try {
        const result = await api("/demo/fault", {
          method: "POST",
          body: {
            scenario,
            service,
            seed_telemetry: $("seedTelemetry").checked,
            reset_telemetry: $("resetTelemetry").checked,
          },
        });
        $("faultResult").textContent = `${humanize(scenario)} injected into ${result.service}. Seeded ${result.seeded_spans} spans and ${result.seeded_metrics} metrics.`;
        toast(`Injected ${humanize(scenario)} into ${result.service}.`, "warn");
        await refreshDashboard();
        try {
          const analysis = await api("/agent/analyze", { method: "POST" });
          state.analysis = analysis;
          state.cycle = null;
          renderAnalysis(analysis, analysis.root_causes?.[0]?.id);
        } catch (error) {
          toast(`Fault injected, but analysis failed: ${error.message}`, "error");
        }
      } catch (error) {
        toast(`Fault injection failed: ${error.message}`, "error");
      }
    });
  }

  async function decideApproval(approvalId, decision, button) {
    if (decision === "approve" && !window.confirm("Approve this action and let the executor apply it?")) {
      return;
    }
    await withBusy(button, async () => {
      try {
        const result = await api(
          `/approvals/${encodeURIComponent(approvalId)}/${decision}`,
          {
            method: "POST",
            body: {
              decided_by: operator(),
              note: `${decision === "approve" ? "Approved" : "Rejected"} from the dashboard`,
            },
          },
        );
        toast(
          `Approval ${decision === "approve" ? "approved" : "rejected"}. Action is now ${humanize(result.action.status)}.`,
          decision === "approve" ? "success" : "warn",
        );
        await refreshDashboard();
      } catch (error) {
        toast(`Approval failed: ${error.message}`, "error");
      }
    });
  }

  async function rollbackAction(actionId, button) {
    if (!window.confirm("Restore the snapshot recorded before this action?")) return;
    await withBusy(button, async () => {
      try {
        const action = await api(`/actions/${encodeURIComponent(actionId)}/rollback`, {
          method: "POST",
          body: {
            actor: operator(),
            note: "Rollback requested from the dashboard",
          },
        });
        toast(`Action ${humanize(action.status)}. Snapshot restored.`, "success");
        await refreshDashboard();
      } catch (error) {
        toast(`Rollback failed: ${error.message}`, "error");
      }
    });
  }

  // ---------------------------------------------------------------------------
  // Events and startup
  // ---------------------------------------------------------------------------
  function bindEvents() {
    $("apiKey").addEventListener("input", (event) => {
      const value = event.currentTarget.value.trim();
      if (value) sessionStorage.setItem(API_KEY_STORAGE, value);
      else sessionStorage.removeItem(API_KEY_STORAGE);
    });
    $("refreshBtn").addEventListener("click", (event) =>
      withBusy(event.currentTarget, async () => {
        await Promise.allSettled([loadHealth(), refreshDashboard({ announce: true })]);
      }),
    );
    $("runCycleBtn").addEventListener("click", (event) => runCycle(event.currentTarget));
    $("analyzeBtn").addEventListener("click", (event) => analyzeOnly(event.currentTarget));
    $("faultForm").addEventListener("submit", (event) => {
      event.preventDefault();
      injectFault($("injectFaultBtn"));
    });
    document.querySelectorAll('input[name="scenario"]').forEach((input) => {
      input.addEventListener("change", () => {
        const service = SCENARIO_DEFAULTS[input.value];
        if (service && state.services.some((item) => item.name === service)) {
          $("faultService").value = service;
        }
      });
    });
    $("approvalList").addEventListener("click", (event) => {
      const approve = event.target.closest("[data-approve]");
      const reject = event.target.closest("[data-reject]");
      if (approve) decideApproval(approve.dataset.approve, "approve", approve);
      if (reject) decideApproval(reject.dataset.reject, "reject", reject);
    });
    $("actionList").addEventListener("click", (event) => {
      const rollback = event.target.closest("[data-rollback]");
      if (rollback) rollbackAction(rollback.dataset.rollback, rollback);
    });
    window.setInterval(() => {
      if (!document.hidden && !state.loading) {
        refreshDashboard().catch((error) => console.error(error));
      }
    }, 20_000);
  }

  async function boot() {
    $("apiKey").value = sessionStorage.getItem(API_KEY_STORAGE) || "";
    bindEvents();
    await Promise.allSettled([loadHealth(), refreshDashboard()]);
    if (!state.services.length) {
      toast("The agent API is not returning services yet.", "warn");
    }
  }

  document.addEventListener("DOMContentLoaded", boot);
})();
