/* Smart Elevator Allocation System — Frontend Controller & Canvas Renderer */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);

  const CAR_PALETTE = [
    "#38bdf8", "#10b981", "#a78bfa", "#f59e0b",
    "#f472b6", "#2dd4bf", "#fb923c", "#60a5fa",
    "#34d399", "#c084fc",
  ];

  const ALG_COLORS = {
    smart: "#10b981",
    scan: "#38bdf8",
    fcfs: "#f43f5e",
  };

  // ---------------- Status badge & Tabs ----------------
  function setConn(state, text) {
    const b = $("connBadge");
    b.className = "conn-badge " + state;
    $("connText").textContent = text;
  }

  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab").forEach((b) => {
        b.classList.remove("active");
        b.setAttribute("aria-selected", "false");
      });
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      btn.setAttribute("aria-selected", "true");
      $("tab-" + btn.dataset.tab).classList.add("active");
      if (btn.dataset.tab === "live") renderLive();
      if (btn.dataset.tab === "replay") renderReplay();
      if (btn.dataset.tab === "benchmark" && lastBenchReport) renderBenchCharts(lastBenchReport);
    });
  });

  // ---------------- File helpers ----------------
  function readFileText(input) {
    return new Promise((resolve) => {
      const f = input && input.files && input.files[0];
      if (!f) return resolve(null);
      const r = new FileReader();
      r.onload = () => resolve(String(r.result));
      r.onerror = () => resolve(null);
      r.readAsText(f, "utf-8");
    });
  }

  function downloadText(filename, text) {
    const blob = new Blob([text], { type: "text/csv;charset=utf-8;" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  }

  // ---------------- Load datasets list ----------------
  async function loadDatasets() {
    try {
      const res = await fetch("/api/datasets");
      const data = await res.json();
      const selects = [$("liveConfigSelect"), $("replayConfigSelect"), $("benchConfigSelect")];
      selects.forEach((sel) => {
        sel.innerHTML = "";
        (data.configs || []).forEach((c) => {
          const opt = document.createElement("option");
          opt.value = c.name;
          opt.textContent = c.name + (c.contract_valid ? "" : " (flexible)");
          if (c.name === "example.config.json") opt.selected = true;
          sel.appendChild(opt);
        });
      });

      const outSel = $("replayOutputSelect");
      outSel.innerHTML = '<option value="">— none / upload —</option>';
      (data.outputs || []).forEach((o) => {
        const opt = document.createElement("option");
        opt.value = o;
        opt.textContent = o;
        outSel.appendChild(opt);
      });

      const trSel = $("replayTraceSelect");
      trSel.innerHTML = '<option value="">— none (reconstruct CSV) —</option>';
      (data.traces || []).forEach((t) => {
        const opt = document.createElement("option");
        opt.value = t;
        opt.textContent = t;
        trSel.appendChild(opt);
      });
      setConn("ok", "Server Ready");
    } catch (e) {
      setConn("err", "API unreachable");
    }
  }

  // ---------------- Shared Building Canvas Renderer ----------------
  function resizeCanvas(canvas) {
    const dpr = window.devicePixelRatio || 1;
    const rect = canvas.getBoundingClientRect();
    const w = Math.max(300, Math.round(rect.width));
    const h = Math.max(200, Math.round(rect.height));
    if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(h * dpr);
    }
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    return { ctx, w, h };
  }

  function drawBuilding(canvas, building, state) {
    const { ctx, w, h } = resizeCanvas(canvas);
    ctx.clearRect(0, 0, w, h);

    // Subtle grid background
    ctx.fillStyle = "#070c17";
    ctx.fillRect(0, 0, w, h);

    if (!building) {
      ctx.fillStyle = "#64748b";
      ctx.font = "600 15px Inter, Segoe UI, sans-serif";
      ctx.textAlign = "center";
      ctx.fillText("Select a building config and click Start Live or Generate & Replay", w / 2, h / 2);
      return;
    }

    const minF = building.min_floor;
    const maxF = building.max_floor;
    const numFloors = maxF - minF + 1;
    const elevs = building.elevators;
    const M = elevs.length;

    const padTop = 44;
    const padBottom = 26;
    const labelW = 54;
    const hallW = Math.min(240, Math.max(125, w * 0.25));
    const shaftAreaW = Math.max(120, w - labelW - hallW - 22);
    const colW = shaftAreaW / M;
    const carW = Math.max(26, Math.min(72, colW * 0.72));
    const floorH = (h - padTop - padBottom) / numFloors;
    const carH = Math.max(14, Math.min(40, floorH * 0.84));

    const floorY = (f) => padTop + (maxF - f + 0.5) * floorH;
    const floorTop = (f) => padTop + (maxF - f) * floorH;

    const hotspotSet = new Set((state.hotspots || []).map((x) => x[0]));
    const colorByEid = {};
    elevs.forEach((e, idx) => { colorByEid[e.id] = CAR_PALETTE[idx % CAR_PALETTE.length]; });

    // Floor bands & labels
    for (let f = minF; f <= maxF; f++) {
      const yTop = floorTop(f);
      const isLobby = f === building.lobby_floor;
      const isBase = f < 0;
      const isHot = hotspotSet.has(f);

      if (isHot) {
        ctx.fillStyle = "rgba(245, 158, 11, 0.14)";
        ctx.fillRect(labelW, yTop, w - labelW - 12, floorH);
      } else if (isLobby) {
        ctx.fillStyle = "rgba(56, 189, 248, 0.08)";
        ctx.fillRect(labelW, yTop, w - labelW - 12, floorH);
      } else if (isBase) {
        ctx.fillStyle = "rgba(99, 102, 241, 0.055)";
        ctx.fillRect(labelW, yTop, w - labelW - 12, floorH);
      } else if (f % 2 === 0) {
        ctx.fillStyle = "rgba(255, 255, 255, 0.015)";
        ctx.fillRect(labelW, yTop, w - labelW - 12, floorH);
      }

      // Horizontal floor divider
      ctx.strokeStyle = isLobby ? "rgba(56, 189, 248, 0.4)" : "rgba(148, 163, 184, 0.11)";
      ctx.lineWidth = isLobby ? 1.4 : 1;
      ctx.beginPath();
      ctx.moveTo(labelW, yTop + floorH);
      ctx.lineTo(w - 12, yTop + floorH);
      ctx.stroke();

      // Floor label (skip minor labels if huge skyscraper)
      const labelStep = numFloors > 40 ? 2 : 1;
      if (f % labelStep === 0 || isLobby || isHot || f === minF || f === maxF) {
        ctx.fillStyle = isHot ? "#fbbf24" : isLobby ? "#38bdf8" : isBase ? "#a5b4fc" : "#94a3b8";
        ctx.font = (isLobby || isHot ? "700 " : "500 ") + Math.min(12, Math.max(9, floorH * 0.55)) + "px JetBrains Mono, Consolas, monospace";
        ctx.textAlign = "right";
        ctx.textBaseline = "middle";
        const tag = isLobby ? `L(${f})` : f < 0 ? `B${Math.abs(f)}` : `${f}F`;
        ctx.fillText(tag, labelW - 8, floorY(f));
      }
      if (isHot && floorH >= 13) {
        ctx.fillStyle = "#f59e0b";
        ctx.font = "700 9px Inter, sans-serif";
        ctx.textAlign = "left";
        ctx.fillText("HOT", 4, floorY(f));
      }
    }

    // Shafts & unserved (express) floor hatching
    const liveById = {};
    (state.elevators || []).forEach((e) => { liveById[e.id] = e; });

    elevs.forEach((spec, idx) => {
      const cx = labelW + (idx + 0.5) * colW;
      const sx = cx - carW / 2 - 4;
      const sw = carW + 8;
      const served = new Set(spec.floors);
      const evState = liveById[spec.id] || { position: spec.initial_floor, status: "IDLE", persons: 0, max_persons: spec.max_persons };

      // Shaft column frame
      ctx.fillStyle = "rgba(15, 23, 42, 0.72)";
      ctx.fillRect(sx, padTop, sw, h - padTop - padBottom);
      ctx.strokeStyle = "rgba(100, 116, 139, 0.25)";
      ctx.lineWidth = 1;
      ctx.strokeRect(sx, padTop, sw, h - padTop - padBottom);

      // Unserved floors inside shaft (express markers)
      for (let f = minF; f <= maxF; f++) {
        if (!served.has(f)) {
          const yt = floorTop(f);
          ctx.fillStyle = "rgba(51, 65, 85, 0.32)";
          ctx.fillRect(sx + 1, yt + 1, sw - 2, floorH - 2);
          ctx.strokeStyle = "rgba(148, 163, 184, 0.14)";
          ctx.beginPath();
          ctx.moveTo(sx + 3, yt + floorH - 2);
          ctx.lineTo(sx + sw - 3, yt + 2);
          ctx.stroke();
        }
      }

      // Header label for shaft
      const accent = colorByEid[spec.id];
      ctx.fillStyle = accent;
      ctx.font = "700 12px JetBrains Mono, monospace";
      ctx.textAlign = "center";
      ctx.textBaseline = "bottom";
      ctx.fillText(spec.id, cx, padTop - 16);

      ctx.fillStyle = evState.dedicated_to != null ? "#fbbf24" : "#64748b";
      ctx.font = "600 9.5px Inter, sans-serif";
      const sub = evState.dedicated_to != null
        ? `★ ${evState.dedicated_to}F`
        : served.size < numFloors
          ? `EXP (${spec.max_persons})`
          : `cap ${spec.max_persons}`;
      ctx.fillText(sub, cx, padTop - 4);

      // Planned target line
      if (evState.target_floor != null && (evState.status === "MOVING" || evState.status === "PARKING")) {
        const ty = floorY(evState.target_floor);
        ctx.strokeStyle = evState.status === "PARKING" ? "rgba(129, 140, 248, 0.5)" : "rgba(56, 189, 248, 0.45)";
        ctx.setLineDash([3, 3]);
        ctx.beginPath();
        ctx.moveTo(cx, floorY(evState.position));
        ctx.lineTo(cx, ty);
        ctx.stroke();
        ctx.setLineDash([]);
        ctx.fillStyle = evState.status === "PARKING" ? "#818cf8" : "#38bdf8";
        ctx.beginPath();
        ctx.arc(cx, ty, 3, 0, Math.PI * 2);
        ctx.fill();
      }

      // Hoist cable
      const cy = floorY(evState.position);
      ctx.strokeStyle = "rgba(148, 163, 184, 0.25)";
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(cx, padTop);
      ctx.lineTo(cx, cy - carH / 2);
      ctx.stroke();

      // Car body color by status
      let body = "#334155";
      let stroke = "#64748b";
      if (evState.status === "MOVING") { body = "#0c4a6e"; stroke = "#38bdf8"; }
      else if (evState.status === "OPEN" || evState.status === "OPENING" || evState.status === "CLOSING") {
        body = "#064e3b"; stroke = "#10b981";
      } else if (evState.status === "BLOCKED") {
        body = "#7f1d1d"; stroke = "#ef4444";
      } else if (evState.status === "PARKING") {
        body = "#312e81"; stroke = "#818cf8";
      }

      const rx = cx - carW / 2;
      const ry = cy - carH / 2;
      ctx.fillStyle = body;
      ctx.strokeStyle = stroke;
      ctx.lineWidth = evState.status === "BLOCKED" ? 2.5 : 1.7;
      roundRect(ctx, rx, ry, carW, carH, 4);
      ctx.fill();
      ctx.stroke();

      // Door gap visual when open/opening/blocked
      if (evState.status === "OPEN" || evState.status === "BLOCKED") {
        const gw = carW * 0.46;
        ctx.fillStyle = evState.status === "BLOCKED" ? "rgba(239, 68, 68, 0.35)" : "rgba(16, 185, 129, 0.28)";
        ctx.fillRect(cx - gw / 2, ry + 2, gw, carH - 4);
      } else if (evState.status === "OPENING" || evState.status === "CLOSING") {
        const gw = carW * 0.22;
        ctx.fillStyle = "rgba(16, 185, 129, 0.25)";
        ctx.fillRect(cx - gw / 2, ry + 2, gw, carH - 4);
      }

      // Capacity fill strip along bottom of car
      const loadRatio = Math.min(1, (evState.persons || 0) / Math.max(1, spec.max_persons));
      if (loadRatio > 0) {
        ctx.fillStyle = loadRatio >= 0.95 ? "#ef4444" : loadRatio >= 0.7 ? "#f59e0b" : "#10b981";
        ctx.fillRect(rx + 2, ry + carH - 3.5, (carW - 4) * loadRatio, 2.5);
      }

      // Car occupancy & direction label
      const dirSym = evState.direction > 0 ? "▲" : evState.direction < 0 ? "▼" : "";
      ctx.fillStyle = "#f8fafc";
      ctx.font = "700 " + Math.min(11, Math.max(8, carH * 0.48)) + "px JetBrains Mono, monospace";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      const txt = evState.status === "BLOCKED"
        ? "BLK!"
        : `${evState.persons || 0}/${spec.max_persons}${dirSym}`;
      ctx.fillText(txt, cx, cy - 0.5);

      // Footer stop count
      ctx.fillStyle = "#64748b";
      ctx.font = "500 9.5px JetBrains Mono, monospace";
      ctx.textBaseline = "top";
      ctx.fillText(`${evState.stops_count || 0} stops`, cx, h - padBottom + 6);
    });

    // Waiting hallway passengers (right column)
    const hallX = labelW + shaftAreaW + 10;
    ctx.fillStyle = "#94a3b8";
    ctx.font = "700 11px Inter, sans-serif";
    ctx.textAlign = "left";
    ctx.textBaseline = "bottom";
    ctx.fillText("WAITING HALLWAY", hallX, padTop - 6);

    const waitingMap = state.waiting_by_floor || {};
    const pillH = Math.max(10, Math.min(18, floorH * 0.72));
    const pillW = 30;
    const maxPills = Math.max(1, Math.floor((w - hallX - 38) / (pillW + 3)));

    for (let f = minF; f <= maxF; f++) {
      const list = waitingMap[String(f)];
      if (!list || !list.length) continue;
      const cy = floorY(f);
      const show = list.slice(0, maxPills);
      show.forEach((p, i) => {
        const px = hallX + i * (pillW + 3);
        const py = cy - pillH / 2;
        const col = colorByEid[p.elevator_id] || "#38bdf8";
        const starving = (p.wait_s || 0) >= 60;
        ctx.fillStyle = starving ? "rgba(239, 68, 68, 0.35)" : "rgba(30, 41, 59, 0.95)";
        ctx.strokeStyle = starving ? "#ef4444" : col;
        ctx.lineWidth = starving ? 1.6 : 1.1;
        roundRect(ctx, px, py, pillW, pillH, 3);
        ctx.fill();
        ctx.stroke();

        ctx.fillStyle = "#f1f5f9";
        ctx.font = "700 " + Math.min(9.5, Math.max(7.5, pillH * 0.6)) + "px JetBrains Mono, monospace";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText(`→${p.dst}`, px + pillW / 2, cy + 0.5);
      });
      if (list.length > maxPills) {
        ctx.fillStyle = "#fbbf24";
        ctx.font = "700 10px JetBrains Mono, monospace";
        ctx.textAlign = "left";
        ctx.textBaseline = "middle";
        ctx.fillText(`+${list.length - maxPills}`, hallX + maxPills * (pillW + 3) + 2, cy);
      }
    }
  }

  function roundRect(ctx, x, y, w, h, r) {
    ctx.beginPath();
    ctx.moveTo(x + r, y);
    ctx.lineTo(x + w - r, y);
    ctx.quadraticCurveTo(x + w, y, x + w, y + r);
    ctx.lineTo(x + w, y + h - r);
    ctx.quadraticCurveTo(x + w, y + h, x + w - r, y + h);
    ctx.lineTo(x + r, y + h);
    ctx.quadraticCurveTo(x, y + h, x, y + h - r);
    ctx.lineTo(x, y + r);
    ctx.quadraticCurveTo(x, y, x + r, y);
    ctx.closePath();
  }

  // ---------------- Kinematic MotionSegment Evaluator (Client Replay) ----------------
  function evalMotionSegment(motion, elapsed) {
    if (!motion) return 0;
    const ph = motion.phases || [];
    if (elapsed <= 0) return motion.p0;
    if (!ph.length || elapsed >= motion.duration) return motion.target;
    let idx = 0;
    while (idx + 1 < ph.length && ph[idx + 1][0] <= elapsed) idx++;
    const [t0, s0, v0, acc] = ph[idx];
    const dt = elapsed - t0;
    const s = s0 + v0 * dt + 0.5 * acc * dt * dt;
    return motion.p0 + motion.direction * s;
  }

  // ==================== LIVE MODE (WebSocket) ====================
  let ws = null;
  let liveBuilding = null;
  let liveSnapshot = null;
  let livePaused = false;
  let liveSpeed = 2.0;
  let liveOutputCsv = null;

  $("liveAllocator").addEventListener("change", () => {
    const v = $("liveAllocator").value;
    $("espWifiField").classList.toggle("hidden", v !== "esp32_wifi");
    $("espBleField").classList.toggle("hidden", v !== "esp32_ble");
  });

  $("liveSpeedPills").querySelectorAll("button").forEach((b) => {
    b.addEventListener("click", () => {
      $("liveSpeedPills").querySelectorAll("button").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      liveSpeed = parseFloat(b.dataset.speed);
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ action: "speed", value: liveSpeed }));
      }
    });
  });

  function renderLive() {
    drawBuilding($("liveCanvas"), liveBuilding, liveSnapshot || {});
  }

  function updateLiveUI(snap, notice) {
    liveSnapshot = snap;
    $("liveClock").textContent = `t = ${snap.time_s.toFixed(1)} s`;
    const m = snap.metrics || {};
    $("kpiServed").textContent = `${m.num_served || 0} / ${m.num_requests || 0}`;
    $("kpiAvgTotal").textContent = `${(m.avg_total_time_s || 0).toFixed(1)} s`;
    $("kpiAvgWait").textContent = `${(m.avg_wait_time_s || 0).toFixed(1)} s`;
    $("kpiMaxWait").textContent = `${(m.max_wait_time_s || 0).toFixed(1)} s`;
    $("kpiP95Wait").textContent = `${(m.p95_wait_time_s || 0).toFixed(1)} s`;
    $("kpiStops").textContent = String(m.total_stops || 0);
    $("kpiRetries").textContent = String(m.num_retries || 0);
    const sc = snap.sync_counts || {};
    const totalSyncs = Object.values(sc).reduce((a, b) => a + b, 0);
    $("kpiSyncs").textContent = String(totalSyncs);
    $("liveSyncBreakdown").textContent =
      `idle: ${sc.idle || 0} · drift: ${sc.drift || 0} · blocked: ${sc.obstruction || 0} · full: ${sc.full_car || 0}`;

    const rhoPct = Math.round((snap.rho || 0) * 100);
    $("liveRhoBar").style.width = `${rhoPct}%`;
    $("liveRhoText").textContent = `${rhoPct}% · γ = ${(snap.gamma || 0).toFixed(2)}`;

    // Hotspots & dedications
    const hsEl = $("liveHotspots");
    const hs = snap.hotspots || [];
    const ded = snap.dedication || {};
    const chips = [];
    hs.forEach(([fl, cnt, share]) => {
      chips.push(`<span class="chip">Floor ${fl} (${cnt} calls · ${Math.round(share * 100)}%)</span>`);
    });
    Object.entries(ded).forEach(([eid, fl]) => {
      chips.push(`<span class="chip ded">${eid} → ${fl}F</span>`);
    });
    hsEl.innerHTML = chips.length ? chips.join("") : '<span class="muted">None detected in rolling 60s window</span>';

    // Update block-door button highlights
    (snap.elevators || []).forEach((ev) => {
      const btn = document.querySelector(`.block-btn[data-eid="${ev.id}"]`);
      if (btn) {
        btn.classList.toggle("is-blocked", !!ev.door_blocked);
        const tag = btn.querySelector(".st");
        if (tag) tag.textContent = ev.status === "BLOCKED" ? "BLOCKED" : ev.pending_block ? "ARMED" : "Block";
      }
    });

    // Event feed
    const logEl = $("liveEventLog");
    const evs = (snap.recent_events || []).slice().reverse();
    logEl.innerHTML = evs.map((e) => {
      const cls = e.type.startsWith("SYNC") || e.type.startsWith("DOOR") ? "SYNC" : e.type;
      return `<div class="ev-row ${cls}"><span class="t">${e.time_s.toFixed(1)}s</span><span class="tag">${e.type}</span><span>${e.elevator_id}@${e.floor}F ${e.detail}</span></div>`;
    }).join("");

    if (notice) $("liveNotice").textContent = notice;
    renderLive();
  }

  function buildBlockButtons(building) {
    const wrap = $("blockButtons");
    wrap.innerHTML = "";
    building.elevators.forEach((e) => {
      const btn = document.createElement("button");
      btn.className = "block-btn";
      btn.dataset.eid = e.id;
      btn.innerHTML = `<span>🚪 ${e.id}</span><span class="st">Block</span>`;
      btn.addEventListener("click", () => {
        if (ws && ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({
            action: "block_door",
            elevator_id: e.id,
            duration_s: parseFloat($("blockDuration").value),
          }));
        }
      });
      wrap.appendChild(btn);
    });
  }

  $("liveStartBtn").addEventListener("click", async () => {
    if (ws) { try { ws.close(); } catch (_) {} ws = null; }
    liveOutputCsv = null;
    $("liveExportBtn").disabled = true;
    $("liveNotice").textContent = "";

    const uploadedCfg = await readFileText($("liveConfigFile"));
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    ws = new WebSocket(`${proto}//${location.host}/ws/live`);
    setConn("busy", "Connecting...");

    ws.onopen = () => {
      setConn("ok", "Live Connected");
      const msg = {
        action: "start",
        config_name: $("liveConfigSelect").value,
        config_json: uploadedCfg ? uploadedCfg : null,
        strict: $("liveStrict").checked,
        allocator: $("liveAllocator").value,
        esp32_url: $("espWifiUrl").value.trim(),
        esp32_ble_address: $("espBleAddr").value.trim() || null,
        scenario: $("liveScenario").value,
        num_requests: parseInt($("liveCount").value, 10) || 60,
        duration_s: parseFloat($("liveDuration").value) || 240,
        enable_idle_parking: $("liveParking").checked,
        enable_door_sensor: $("liveDoorSensor").checked,
        speed: liveSpeed,
      };
      ws.send(JSON.stringify(msg));
    };

    ws.onmessage = (ev) => {
      const data = JSON.parse(ev.data);
      if (data.type === "started") {
        liveBuilding = data.building;
        livePaused = false;
        $("liveBuildingTitle").textContent = `${data.building.name} — ${data.allocator.toUpperCase()} (${data.building.elevators.length} cars)`;
        $("livePauseBtn").disabled = false;
        $("livePauseBtn").textContent = "Pause";
        $("liveStepBtn").disabled = false;
        $("liveStopBtn").disabled = false;
        $("injectBtn").disabled = false;
        $("injectSrc").value = data.building.lobby_floor;
        $("injectDst").value = data.building.max_floor;
        buildBlockButtons(data.building);
      } else if (data.type === "state") {
        livePaused = !!data.paused;
        $("livePauseBtn").textContent = livePaused ? "Resume" : "Pause";
        updateLiveUI(data.snapshot, data.notice);
      } else if (data.type === "finished") {
        liveOutputCsv = data.output_csv;
        $("liveExportBtn").disabled = !liveOutputCsv;
        $("livePauseBtn").disabled = true;
        if (data.snapshot) updateLiveUI(data.snapshot, "Completed — all passengers served!");
        setConn("ok", "Run Complete");
      } else if (data.type === "error") {
        $("liveNotice").textContent = "Error: " + data.message;
        setConn("err", "Error");
      }
    };

    ws.onerror = () => {
      setConn("err", "WebSocket Error");
      $("liveNotice").textContent = "WebSocket failed to connect — restart serve-ui (make sure 'websockets' is installed).";
    };

    ws.onclose = (ev) => {
      $("livePauseBtn").disabled = true;
      $("liveStepBtn").disabled = true;
      $("liveStopBtn").disabled = true;
      $("injectBtn").disabled = true;
      const cur = $("connText").textContent;
      if (cur === "Connecting...") {
        setConn("err", "WS Disconnected");
        $("liveNotice").textContent = `WebSocket closed before connecting (code ${ev.code}). Restart serve-ui and retry.`;
      } else if (cur === "Live Connected") {
        setConn("ok", "Disconnected");
      }
    };
  });

  $("livePauseBtn").addEventListener("click", () => {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    ws.send(JSON.stringify({ action: livePaused ? "resume" : "pause" }));
  });
  $("liveStepBtn").addEventListener("click", () => {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    ws.send(JSON.stringify({ action: "step" }));
  });
  $("liveStopBtn").addEventListener("click", () => {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    ws.send(JSON.stringify({ action: "stop" }));
  });
  $("injectBtn").addEventListener("click", () => {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    ws.send(JSON.stringify({
      action: "inject_call",
      src: parseInt($("injectSrc").value, 10),
      dst: parseInt($("injectDst").value, 10),
    }));
  });
  $("liveExportBtn").addEventListener("click", () => {
    if (liveOutputCsv) downloadText("output_live.csv", liveOutputCsv);
  });

  // ==================== REPLAY MODE ====================
  let replayData = null;
  let replayTime = 0;
  let replayPlaying = false;
  let replaySpeed = 2.0;
  let replayRaf = null;
  let replayLastTs = 0;

  $("replaySpeedPills").querySelectorAll("button").forEach((b) => {
    b.addEventListener("click", () => {
      $("replaySpeedPills").querySelectorAll("button").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      replaySpeed = parseFloat(b.dataset.speed);
    });
  });

  async function loadReplay(forceGenerate) {
    setConn("busy", "Loading replay...");
    const cfgTxt = await readFileText($("replayConfigFile"));
    const outTxt = forceGenerate ? null : await readFileText($("replayOutputFile"));
    const trTxt = forceGenerate ? null : await readFileText($("replayTraceFile"));
    const outName = forceGenerate ? null : ($("replayOutputSelect").value || null);
    const trName = forceGenerate ? null : ($("replayTraceSelect").value || null);

    const payload = {
      config_name: $("replayConfigSelect").value,
      config_json: cfgTxt,
      strict: $("replayStrict").checked,
      output_name: outTxt ? null : outName,
      output_csv: outTxt,
      trace_name: trTxt ? null : trName,
      trace_jsonl: trTxt,
      algorithm: $("replayAlgo").value,
      scenario: $("replayScenario").value,
      num_requests: 65,
      duration_s: 240,
      enable_idle_parking: true,
    };

    try {
      const res = await fetch("/api/replay/load", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Failed to load replay");
      replayData = data;
      replayTime = 0;
      replayPlaying = false;
      $("replayPlayBtn").textContent = "Play";
      $("replayPlayBtn").disabled = false;
      $("replayRewindBtn").disabled = false;
      $("replayExportBtn").disabled = !data.output_csv;
      const sl = $("replaySlider");
      sl.disabled = false;
      sl.max = String(Math.max(1, data.duration_s));
      sl.value = "0";

      $("replayBuildingTitle").textContent = `${data.building.name} (${data.building.elevators.length} elevators)`;
      $("replayModeBadge").textContent = data.has_trace ? "Exact trace.jsonl" : "Reconstructed from output.csv";

      const m = data.metrics || {};
      $("rkAvgTotal").textContent = `${(m.avg_total_time_s || 0).toFixed(1)} s`;
      $("rkAvgWait").textContent = `${(m.avg_wait_time_s || 0).toFixed(1)} s`;
      $("rkP95Wait").textContent = `${(m.p95_wait_time_s || 0).toFixed(1)} s`;
      $("rkMaxWait").textContent = `${(m.max_wait_time_s || 0).toFixed(1)} s`;
      $("rkExcess").textContent = `${(m.avg_excess_delay_s || 0).toFixed(1)} s`;
      $("rkStops").textContent = String(m.total_stops || 0);
      $("rkRetries").textContent = String(m.num_retries || 0);

      const warnEl = $("replayWarnings");
      if (data.contract_warnings && data.contract_warnings.length) {
        warnEl.classList.remove("hidden");
        warnEl.textContent = "Warnings: " + data.contract_warnings.slice(0, 3).join(" | ");
      } else {
        warnEl.classList.add("hidden");
      }

      setConn("ok", "Replay Ready");
      renderReplay();
    } catch (e) {
      setConn("err", "Replay Error");
      alert(e.message);
    }
  }

  function computeReplayState(t) {
    const b = replayData.building;
    const waiting_by_floor = {};
    const onboardCount = {};
    b.elevators.forEach((e) => { onboardCount[e.id] = 0; });

    let served = 0;
    for (const p of replayData.passengers) {
      if (p.assign_s == null || t < p.assign_s) continue;
      if (p.dropoff_s != null && t >= p.dropoff_s) {
        served++;
      } else if (p.pickup_s != null && t >= p.pickup_s) {
        onboardCount[p.elevator_id] = (onboardCount[p.elevator_id] || 0) + 1;
      } else {
        // Active assignment at time t (handles retries cleanly)
        let curEid = p.elevator_id;
        for (const a of (p.assignments || [])) {
          if (a.time_s <= t) curEid = a.elevator_id;
        }
        const key = String(p.src);
        (waiting_by_floor[key] = waiting_by_floor[key] || []).push({
          id: p.id,
          dst: p.dst,
          elevator_id: curEid,
          wait_s: t - p.assign_s,
        });
      }
    }

    const elevators = b.elevators.map((spec) => {
      const ivs = replayData.intervals[spec.id] || [];
      let pos = spec.initial_floor;
      let status = "IDLE";
      let direction = 0;
      let target_floor = null;
      let stops = 0;

      for (const iv of ivs) {
        if (iv.kind === "open" && iv.start_s <= t) stops++;
        if (t < iv.start_s) break;
        if (t <= iv.end_s) {
          if (iv.kind === "move" || iv.kind === "parking") {
            const dur = Math.max(1e-6, iv.end_s - iv.start_s);
            const ratio = Math.min(1, Math.max(0, (t - iv.start_s) / dur));
            if (iv.motion && iv.motion.duration > 0) {
              pos = evalMotionSegment(iv.motion, ratio * iv.motion.duration);
            } else {
              pos = iv.from_pos + (iv.to_floor - iv.from_pos) * ratio;
            }
            status = iv.kind === "parking" ? "PARKING" : "MOVING";
            direction = iv.to_floor > iv.from_pos ? 1 : iv.to_floor < iv.from_pos ? -1 : 0;
            target_floor = iv.to_floor;
          } else {
            pos = iv.floor;
            status = iv.kind.toUpperCase();
            direction = 0;
          }
          break;
        } else {
          pos = iv.kind === "move" || iv.kind === "parking" ? iv.to_floor : iv.floor;
        }
      }

      return {
        id: spec.id,
        position: pos,
        status,
        direction,
        target_floor,
        persons: onboardCount[spec.id] || 0,
        max_persons: spec.max_persons,
        stops_count: stops,
        dedicated_to: null,
      };
    });

    // Latest hotspot snapshot <= t
    let hotspots = [];
    let dedication = {};
    for (const h of (replayData.hotspot_timeline || [])) {
      if (h.time_s <= t) {
        hotspots = h.hotspots || [];
        dedication = h.dedication || {};
      } else break;
    }
    elevators.forEach((e) => { if (dedication[e.id] != null) e.dedicated_to = dedication[e.id]; });

    return { elevators, waiting_by_floor, hotspots, dedication, served };
  }

  function renderReplay() {
    if (!replayData) {
      drawBuilding($("replayCanvas"), null, {});
      return;
    }
    const st = computeReplayState(replayTime);
    drawBuilding($("replayCanvas"), replayData.building, st);
    $("replayClock").textContent = `${replayTime.toFixed(1)} / ${replayData.duration_s.toFixed(1)} s`;
    $("replaySlider").value = String(replayTime);
    $("rkServed").textContent = `${st.served} / ${replayData.passengers.length}`;

    const hsEl = $("replayHotspots");
    if (replayData.has_trace) {
      const chips = st.hotspots.map(([fl, c, sh]) => `<span class="chip">Floor ${fl} (${c} · ${Math.round(sh * 100)}%)</span>`);
      Object.entries(st.dedication).forEach(([eid, fl]) => chips.push(`<span class="chip ded">${eid} → ${fl}F</span>`));
      hsEl.innerHTML = chips.length ? chips.join("") : '<span class="muted">No active hotspots at this timestamp</span>';
    }

    // Recent events up to cursor
    const past = [];
    const evs = replayData.events || [];
    for (let i = evs.length - 1; i >= 0 && past.length < 18; i--) {
      if (evs[i].time_s <= replayTime) past.push(evs[i]);
    }
    $("replayEventLog").innerHTML = past.map((e) =>
      `<div class="ev-row ${e.type}"><span class="t">${e.time_s.toFixed(1)}s</span><span class="tag">${e.type}</span><span>${e.elevator_id}@${e.floor}F ${e.request_id} (${e.src}→${e.dst})</span></div>`
    ).join("");
  }

  function replayTick(ts) {
    if (!replayPlaying || !replayData) return;
    const dt = Math.min(0.1, (ts - replayLastTs) / 1000);
    replayLastTs = ts;
    replayTime += dt * replaySpeed;
    if (replayTime >= replayData.duration_s) {
      replayTime = replayData.duration_s;
      replayPlaying = false;
      $("replayPlayBtn").textContent = "Play";
    }
    renderReplay();
    if (replayPlaying) replayRaf = requestAnimationFrame(replayTick);
  }

  $("replayLoadBtn").addEventListener("click", () => loadReplay(false));
  $("replayQuickBtn").addEventListener("click", () => loadReplay(true));
  $("replayPlayBtn").addEventListener("click", () => {
    if (!replayData) return;
    if (replayTime >= replayData.duration_s) replayTime = 0;
    replayPlaying = !replayPlaying;
    $("replayPlayBtn").textContent = replayPlaying ? "Pause" : "Play";
    if (replayPlaying) {
      replayLastTs = performance.now();
      replayRaf = requestAnimationFrame(replayTick);
    } else if (replayRaf) {
      cancelAnimationFrame(replayRaf);
    }
  });
  $("replayRewindBtn").addEventListener("click", () => {
    replayTime = 0;
    renderReplay();
  });
  $("replaySlider").addEventListener("input", () => {
    replayTime = parseFloat($("replaySlider").value) || 0;
    renderReplay();
  });
  $("replayExportBtn").addEventListener("click", () => {
    if (replayData && replayData.output_csv) downloadText("output_replay.csv", replayData.output_csv);
  });

  // ==================== BENCHMARK MODE ====================
  let lastBenchReport = null;

  $("benchRunBtn").addEventListener("click", async () => {
    $("benchRunBtn").disabled = true;
    $("benchRunBtn").textContent = "Running...";
    setConn("busy", "Benchmarking...");

    const cfgTxt = await readFileText($("benchConfigFile"));
    const reqTxt = await readFileText($("benchReqFile"));
    const payload = {
      config_name: $("benchConfigSelect").value,
      config_json: cfgTxt,
      strict: $("benchStrict").checked,
      requests_csv: reqTxt,
      scenario: $("benchScenario").value,
      multi_scenario: $("benchMulti").checked && !reqTxt,
      num_requests: parseInt($("benchCount").value, 10) || 120,
      duration_s: parseFloat($("benchDuration").value) || 360,
      enable_idle_parking: $("benchParking").checked,
      enable_door_sensor: $("benchDoorSensor").checked,
      routing_mode: $("benchRouting").value,
      algorithms: ["smart", "scan", "fcfs"],
    };

    try {
      const res = await fetch("/api/benchmark", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Benchmark failed");
      lastBenchReport = data;
      renderBenchmark(data);
      setConn("ok", "Benchmark Done");
    } catch (e) {
      setConn("err", "Benchmark Error");
      alert(e.message);
    } finally {
      $("benchRunBtn").disabled = false;
      $("benchRunBtn").textContent = "Run Benchmark";
    }
  });

  function renderBenchmark(report) {
    const runs = report.scenarios || [report];
    $("benchTitle").textContent = `Benchmark — ${report.building} (M=${report.elevators}, seed=${report.seed})`;
    $("benchMarkdown").textContent = report.markdown || "";
    $("benchCopyMdBtn").disabled = false;

    // Summary delta cards (using first scenario or average across scenarios)
    const avgPct = (key, field) => {
      const vals = runs.map((r) => r.comparisons?.[key]?.[field]).filter((v) => v != null);
      return vals.length ? vals.reduce((a, b) => a + b, 0) / vals.length : 0;
    };
    const cards = [
      { lbl: "Smart vs FCFS · Avg Total", v: avgPct("smart_vs_fcfs", "avg_total_time_reduction_pct"), sub: "trip time reduction" },
      { lbl: "Smart vs FCFS · Avg Wait", v: avgPct("smart_vs_fcfs", "avg_wait_time_reduction_pct"), sub: "hall wait reduction" },
      { lbl: "Smart vs SCAN · Avg Total", v: avgPct("smart_vs_scan", "avg_total_time_reduction_pct"), sub: "trip time reduction" },
      { lbl: "Smart vs FCFS · Stops", v: avgPct("smart_vs_fcfs", "total_stops_reduction_pct"), sub: "fewer elevator stops" },
    ];
    $("benchDeltaRow").innerHTML = cards.map((c) => {
      const sign = c.v >= 0 ? "-" : "+";
      const cls = c.v >= 0 ? "" : "warn";
      return `<div class="delta-card ${cls}"><div class="lbl">${c.lbl}</div><div class="val">${sign}${Math.abs(c.v).toFixed(1)}%</div><div class="sub">${c.sub} (${runs.length} scenario${runs.length > 1 ? "s" : ""})</div></div>`;
    }).join("");

    // Metrics table
    const tbody = $("benchTable").querySelector("tbody");
    tbody.innerHTML = "";
    runs.forEach((sc) => {
      sc.algorithms.forEach((alg) => {
        const m = sc.results[alg];
        const tr = document.createElement("tr");
        tr.className = "alg-" + alg;
        tr.innerHTML = `
          <td>${sc.scenario}</td>
          <td>${alg.toUpperCase()}</td>
          <td>${m.avg_total_time_s.toFixed(2)}</td>
          <td>${m.avg_wait_time_s.toFixed(2)}</td>
          <td>${m.p95_wait_time_s.toFixed(2)}</td>
          <td>${m.max_wait_time_s.toFixed(2)}</td>
          <td>${m.avg_excess_delay_s.toFixed(2)}</td>
          <td>${m.total_stops}</td>
          <td>${m.sla_violations}</td>
          <td>${m.num_retries}</td>
          <td>${m.avg_alloc_ms.toFixed(3)}</td>
        `;
        tbody.appendChild(tr);
      });
    });

    renderBenchCharts(report);
  }

  function renderBenchCharts(report) {
    const runs = report.scenarios || [report];
    const first = runs[0];
    const algs = first.algorithms;

    if (runs.length === 1) {
      $("chartTimesTitle").textContent = `Time Metrics — ${first.scenario} (seconds, lower is better)`;
      drawGroupedBar(
        $("benchTimeChart"),
        ["Avg Total", "Avg Wait", "P95 Wait", "Max Wait", "Avg Excess"],
        algs.map((a) => ({
          label: a.toUpperCase(),
          color: ALG_COLORS[a] || "#94a3b8",
          values: [
            first.results[a].avg_total_time_s,
            first.results[a].avg_wait_time_s,
            first.results[a].p95_wait_time_s,
            first.results[a].max_wait_time_s,
            first.results[a].avg_excess_delay_s,
          ],
        }))
      );
      drawGroupedBar(
        $("benchStopsChart"),
        ["Total Stops"],
        algs.map((a) => ({
          label: a.toUpperCase(),
          color: ALG_COLORS[a] || "#94a3b8",
          values: [first.results[a].total_stops],
        }))
      );
    } else {
      $("chartTimesTitle").textContent = "Avg Total Time Across Scenarios (seconds, lower is better)";
      const labels = runs.map((r) => r.scenario.replace("_", " "));
      drawGroupedBar(
        $("benchTimeChart"),
        labels,
        algs.map((a) => ({
          label: a.toUpperCase(),
          color: ALG_COLORS[a] || "#94a3b8",
          values: runs.map((r) => r.results[a].avg_total_time_s),
        }))
      );
      drawGroupedBar(
        $("benchStopsChart"),
        labels,
        algs.map((a) => ({
          label: a.toUpperCase(),
          color: ALG_COLORS[a] || "#94a3b8",
          values: runs.map((r) => r.results[a].total_stops),
        }))
      );
    }

    drawHistogram($("benchHistChart"), first);
  }

  function drawGroupedBar(canvas, groups, series) {
    const { ctx, w, h } = resizeCanvas(canvas);
    ctx.fillStyle = "#070c17";
    ctx.fillRect(0, 0, w, h);

    const pad = { top: 34, right: 18, bottom: 40, left: 52 };
    const cw = w - pad.left - pad.right;
    const ch = h - pad.top - pad.bottom;

    let maxVal = 1;
    series.forEach((s) => s.values.forEach((v) => { if (v > maxVal) maxVal = v; }));
    maxVal *= 1.15;

    // Horizontal grid
    ctx.strokeStyle = "rgba(148, 163, 184, 0.14)";
    ctx.fillStyle = "#8ea1be";
    ctx.font = "10px JetBrains Mono, monospace";
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    for (let i = 0; i <= 4; i++) {
      const y = pad.top + ch - (ch * i) / 4;
      ctx.beginPath();
      ctx.moveTo(pad.left, y);
      ctx.lineTo(w - pad.right, y);
      ctx.stroke();
      ctx.fillText(((maxVal * i) / 4).toFixed(0), pad.left - 8, y);
    }

    // Legend
    let lx = pad.left;
    series.forEach((s) => {
      ctx.fillStyle = s.color;
      ctx.fillRect(lx, 10, 11, 11);
      ctx.fillStyle = "#e2e8f0";
      ctx.font = "700 11px Inter, sans-serif";
      ctx.textAlign = "left";
      ctx.textBaseline = "top";
      ctx.fillText(s.label, lx + 15, 9);
      lx += 78;
    });

    const gw = cw / groups.length;
    const bw = Math.max(8, Math.min(42, (gw * 0.72) / series.length));
    const totalBw = bw * series.length + (series.length - 1) * 4;

    groups.forEach((g, gi) => {
      const gx = pad.left + gi * gw + (gw - totalBw) / 2;
      series.forEach((s, si) => {
        const val = s.values[gi] || 0;
        const bh = (val / maxVal) * ch;
        const bx = gx + si * (bw + 4);
        const by = pad.top + ch - bh;
        ctx.fillStyle = s.color;
        roundRect(ctx, bx, by, bw, Math.max(2, bh), 3);
        ctx.fill();

        if (bh > 12 || bw >= 22) {
          ctx.fillStyle = "#f1f5f9";
          ctx.font = "600 9.5px JetBrains Mono, monospace";
          ctx.textAlign = "center";
          ctx.textBaseline = "bottom";
          ctx.fillText(val >= 100 ? val.toFixed(0) : val.toFixed(1), bx + bw / 2, by - 3);
        }
      });

      ctx.fillStyle = "#cbd5e1";
      ctx.font = "600 10.5px Inter, sans-serif";
      ctx.textAlign = "center";
      ctx.textBaseline = "top";
      ctx.fillText(g, pad.left + (gi + 0.5) * gw, pad.top + ch + 10);
    });
  }

  function drawHistogram(canvas, run) {
    const { ctx, w, h } = resizeCanvas(canvas);
    ctx.fillStyle = "#070c17";
    ctx.fillRect(0, 0, w, h);

    const algs = run.algorithms;
    // Compare smart & scan & fcfs bin profiles aligned to their individual ranges or common labels
    const refAlg = algs.includes("fcfs") ? "fcfs" : algs[0];
    const bins = (run.results[refAlg].wait_time_histogram || []).length;
    if (!bins) return;

    const smartH = run.results.smart?.wait_time_histogram || [];
    const scanH = run.results.scan?.wait_time_histogram || [];
    const fcfsH = run.results.fcfs?.wait_time_histogram || [];
    const pad = { top: 34, right: 20, bottom: 40, left: 48 };
    const cw = w - pad.left - pad.right;
    const ch = h - pad.top - pad.bottom;

    let maxC = 1;
    let maxT = 1;
    [smartH, scanH, fcfsH].forEach((arr) =>
      arr.forEach((b) => {
        if (b.count > maxC) maxC = b.count;
        if (b.to > maxT) maxT = b.to;
      })
    );
    maxC *= 1.18;

    ctx.strokeStyle = "rgba(148, 163, 184, 0.14)";
    ctx.fillStyle = "#8ea1be";
    ctx.font = "10px JetBrains Mono, monospace";
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    for (let i = 0; i <= 4; i++) {
      const y = pad.top + ch - (ch * i) / 4;
      ctx.beginPath();
      ctx.moveTo(pad.left, y);
      ctx.lineTo(w - pad.right, y);
      ctx.stroke();
      ctx.fillText(String(Math.round((maxC * i) / 4)), pad.left - 8, y);
    }

    // X-axis ticks (0 .. maxT seconds)
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    for (let i = 0; i <= 5; i++) {
      const x = pad.left + (cw * i) / 5;
      ctx.fillText(`${((maxT * i) / 5).toFixed(0)}s`, x, pad.top + ch + 10);
    }

    // Draw smooth density polylines on the shared time axis
    const items = [
      { key: "fcfs", label: "FCFS", data: fcfsH, color: ALG_COLORS.fcfs },
      { key: "scan", label: "SCAN", data: scanH, color: ALG_COLORS.scan },
      { key: "smart", label: "SMART", data: smartH, color: ALG_COLORS.smart },
    ];
    let lx = pad.left;
    items.forEach((it) => {
      if (!it.data.length) return;
      ctx.fillStyle = it.color;
      ctx.fillRect(lx, 10, 11, 11);
      ctx.fillStyle = "#e2e8f0";
      ctx.font = "700 11px Inter, sans-serif";
      ctx.textAlign = "left";
      ctx.textBaseline = "top";
      ctx.fillText(`${it.label} (${run.scenario})`, lx + 15, 9);
      lx += 165;

      ctx.beginPath();
      ctx.moveTo(pad.left, pad.top + ch);
      it.data.forEach((b) => {
        const mid = (b.from + b.to) / 2;
        const x = pad.left + (mid / maxT) * cw;
        const y = pad.top + ch - (b.count / maxC) * ch;
        ctx.lineTo(x, y);
      });
      const last = it.data[it.data.length - 1];
      ctx.lineTo(pad.left + (last.to / maxT) * cw, pad.top + ch);
      ctx.closePath();
      ctx.fillStyle = it.color + "26";
      ctx.fill();

      ctx.beginPath();
      it.data.forEach((b, i) => {
        const mid = (b.from + b.to) / 2;
        const x = pad.left + (mid / maxT) * cw;
        const y = pad.top + ch - (b.count / maxC) * ch;
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      ctx.strokeStyle = it.color;
      ctx.lineWidth = 2.2;
      ctx.stroke();
    });
  }

  $("benchCopyMdBtn").addEventListener("click", async () => {
    const txt = $("benchMarkdown").textContent;
    if (navigator.clipboard) {
      await navigator.clipboard.writeText(txt);
      $("benchCopyMdBtn").textContent = "Copied!";
      setTimeout(() => { $("benchCopyMdBtn").textContent = "Copy Markdown"; }, 1400);
    }
  });

  window.addEventListener("resize", () => {
    renderLive();
    renderReplay();
    if (lastBenchReport) renderBenchCharts(lastBenchReport);
  });

  // Boot
  loadDatasets();
  renderLive();
  renderReplay();
})();
