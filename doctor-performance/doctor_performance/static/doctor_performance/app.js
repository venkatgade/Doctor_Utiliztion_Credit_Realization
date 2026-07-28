const state = {
    objectives: [],
    objectiveDetail: null,
    module1Meta: null,
    specialties: [],
    specialtyKpis: [],
    specialtyAnswer: null,
    selectedObjective: null,
    selectedSpecialty: null,
};

function $(id) { return document.getElementById(id); }

function showError(message) {
    const banner = $("errorBanner");
    if (!message) {
        banner.classList.add("hidden");
        banner.textContent = "";
        return;
    }
    banner.textContent = message;
    banner.classList.remove("hidden");
}

function slug(value) {
    return String(value || "").toLowerCase().trim().replace(/[^a-z0-9]+/g, "-").replace(/(^-|-$)/g, "");
}

function formatValue(value, unit) {
    if (value === null || value === undefined) return "-";
    if (unit === "INR") return `₹${Number(value).toLocaleString("en-IN")}`;
    if (typeof value === "number") return Number(value).toFixed(value % 1 === 0 ? 0 : 2);
    return String(value);
}

function statusTone(status) {
    const key = String(status || "").toUpperCase().replace(/\s+/g, "_");
    if (key === "MET") return "tone-bad";
    if (key === "AT_RISK") return "tone-warn";
    return "tone-bad";
}

async function fetchJson(url) {
    const response = await fetch(url, { headers: { Accept: "application/json" } });
    if (!response.ok) {
        throw new Error(`${response.status} ${response.statusText} · ${url}`);
    }
    return response.json();
}

function setNav(route) {
    $("nav-control").classList.toggle("active", !route.startsWith("/doctor-utilisation"));
    $("nav-module1").classList.toggle("active", route.startsWith("/doctor-utilisation"));
}

function renderObjectiveCards() {
    const host = $("objectiveCards");
    host.innerHTML = state.objectives.map((item) => `
        <button class="card-button ${state.selectedObjective === item.id ? "active" : ""}" data-objective="${item.id}">
            <div class="card-title">${item.metric}</div>
            <div class="card-value">${formatValue(item.value, item.unit)}</div>
            <div class="card-note">Goal ${formatValue(item.goal, item.unit)} · ${item.period}</div>
            <div class="card-note">Attainment ${formatValue(item.attainment)}%</div>
        </button>
    `).join("");
    host.querySelectorAll("[data-objective]").forEach((node) => {
        node.addEventListener("click", () => selectObjective(node.dataset.objective));
    });
}

function renderObjectiveDetail() {
    const detail = state.objectiveDetail;
    if (!detail) return;
    $("objectiveTitle").textContent = detail.metric;
    const status = $("objectiveStatus");
    status.textContent = String(detail.status || "").replace(/_/g, " ");
    status.className = `status-chip ${statusTone(detail.status)}`;
    $("objectivePeriod").textContent = `${detail.period} · ${detail.direction}`;
    $("objectiveStats").innerHTML = [
        ["Current", formatValue(detail.value, detail.unit)],
        ["Goal", formatValue(detail.goal, detail.unit)],
        ["Baseline", formatValue(detail.baseline, detail.unit)],
        ["Previous", formatValue(detail.lastMonth, detail.unit)],
        ["Attainment", `${formatValue(detail.attainment)}%`],
    ].map(([label, value]) => `<div class="stat alert"><span class="label">${label}</span><span class="value">${value}</span></div>`).join("");
    $("objectiveTrend").innerHTML = (detail.monthly || []).map((value, index) => `
        <div class="trend-point">
            <span class="month">${detail.monthLabels?.[index] || `P${index + 1}`}</span>
            <span class="metric">${formatValue(value, detail.unit)}</span>
        </div>
    `).join("");
    $("objectiveRootCause").innerHTML = detail.rootCause || "No root cause available.";
    $("objectiveRecommendation").textContent = detail.recommended?.text || "No recommendation available.";
}

async function selectObjective(objectiveId) {
    state.selectedObjective = objectiveId;
    renderObjectiveCards();
    state.objectiveDetail = await fetchJson(`/api/v1/objectives/kpis/${objectiveId}`);
    renderObjectiveDetail();
}

async function loadControlCentre() {
    if (!state.objectives.length) {
        const data = await fetchJson("/api/v1/objectives/kpis");
        state.objectives = data.items || [];
    }
    renderObjectiveCards();
    if (!state.selectedObjective && state.objectives.length) {
        state.selectedObjective = state.objectives[0].id;
    }
    if (state.selectedObjective) {
        await selectObjective(state.selectedObjective);
    }
}

function renderSpecialtyCards() {
    const host = $("specialtyCards");
    host.innerHTML = state.specialties.map((item) => `
        <button class="specialty-card ${state.selectedSpecialty === item.id ? "active" : ""}" data-specialty="${item.id}">
            <div class="section-head">
                <div>
                    <div class="card-title">${item.n}</div>
                    <div class="card-note">Demand ${item.demand} · Capacity ${item.cap}</div>
                </div>
                <span class="status-chip tone-bad">${item.status}</span>
            </div>
            <div class="specialty-meta">
                <div><span>Utilisation</span><strong>${formatValue(item.util)}%</strong></div>
                <div><span>No-show</span><strong>${formatValue(item.ns)}%</strong></div>
                <div><span>Charge SLA</span><strong>${formatValue(item.chargeSla)}%</strong></div>
            </div>
        </button>
    `).join("");
    host.querySelectorAll("[data-specialty]").forEach((node) => {
        node.addEventListener("click", () => selectSpecialty(node.dataset.specialty));
    });
}

function renderSpecialtyKpis() {
    const selected = state.selectedSpecialty;
    const items = state.specialtyKpis.filter((item) => slug(item.scopeId) === selected).slice(0, 8);
    $("specialtyKpis").innerHTML = items.map((item) => `
        <article class="kpi-item">
            <div class="kpi-head">
                <div>
                    <div class="kpi-name">${item.metric}</div>
                    <div class="kpi-sub">${item.direction}</div>
                </div>
                <span class="status-chip ${statusTone(item.status)}">${String(item.status || "").replace(/_/g, " ")}</span>
            </div>
            <div class="kpi-metrics">
                <span>Current ${formatValue(item.value, item.unit)}</span>
                <span>Goal ${formatValue(item.goal, item.unit)}</span>
                <span>Previous ${formatValue(item.lastMonth, item.unit)}</span>
                <span>Attainment ${formatValue(item.attainment)}%</span>
            </div>
        </article>
    `).join("") || `<article class="kpi-item">No KPI records found for this specialty.</article>`;
}

function renderSpecialtyAnswer() {
    const answer = state.specialtyAnswer;
    if (!answer) return;
    $("specialtyTitle").textContent = answer.name || state.selectedSpecialty;
    $("specialtyStatus").textContent = "Attention";
    $("specialtyStats").innerHTML = [
        ["Owner", answer.owner],
        ["Value", answer.value],
        ["Utilisation", answer.kpis?.[0]?.v || "-"],
        ["No-shows", answer.kpis?.[1]?.v || "-"],
    ].map(([label, value]) => `<div class="stat alert"><span class="label">${label}</span><span class="value">${value || "-"}</span></div>`).join("");
    $("specialtyAnswer").innerHTML = [
        ["Observe", answer.observe],
        ["Compare", answer.compare],
        ["Explain", answer.explain],
        ["Impact", answer.impact],
        ["Predict", answer.predict],
        ["Recommend", answer.recommend],
    ].map(([label, value]) => `<div class="answer-item"><strong>${label}</strong><span>${value || "-"}</span></div>`).join("");
}

async function selectSpecialty(specialtyId) {
    state.selectedSpecialty = specialtyId;
    renderSpecialtyCards();
    renderSpecialtyKpis();
    state.specialtyAnswer = await fetchJson(`/api/v1/module1/specialties/${specialtyId}/answer`);
    renderSpecialtyAnswer();
}

async function loadDoctorUtilisation() {
    if (!state.module1Meta) {
        const [meta, specialties, kpis] = await Promise.all([
            fetchJson("/api/v1/module1/meta"),
            fetchJson("/api/v1/module1/specialties"),
            fetchJson("/api/v1/module1/specialties/kpis"),
        ]);
        state.module1Meta = meta;
        state.specialties = specialties.items || [];
        state.specialtyKpis = kpis.items || [];
    }
    $("module1Title").textContent = state.module1Meta?.hero?.title || "Doctor Utilisation";
    $("module1Description").textContent = state.module1Meta?.hero?.description || "";
    if (!state.selectedSpecialty && state.specialties.length) {
        state.selectedSpecialty = state.specialties[0].id;
    }
    renderSpecialtyCards();
    renderSpecialtyKpis();
    if (state.selectedSpecialty) {
        await selectSpecialty(state.selectedSpecialty);
    }
}

async function renderRoute() {
    const route = (window.location.hash || "#/").slice(1);
    setNav(route);
    showError("");
    $("controlView").classList.toggle("hidden", route.startsWith("/doctor-utilisation"));
    $("module1View").classList.toggle("hidden", !route.startsWith("/doctor-utilisation"));
    try {
        if (route.startsWith("/doctor-utilisation")) {
            await loadDoctorUtilisation();
        } else {
            await loadControlCentre();
        }
    } catch (error) {
        console.error(error);
        showError(error.message || "Unable to load the requested view.");
    }
}

window.addEventListener("hashchange", renderRoute);
window.addEventListener("DOMContentLoaded", renderRoute);
