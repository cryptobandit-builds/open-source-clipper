(() => {
  const $ = (id) => document.getElementById(id);
  const dz = $("dropzone"), fileInput = $("file"), urlInput = $("url"), startBtn = $("start");
  let file = null, pollTimer = null, gridApi = null, gridView = "jobs";
  let cfgClippay = null, renderedKey = null, activeJob = null;

  const fmt = (s) => {
    s = Math.max(0, Math.round(s));
    return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
  };
  const show = (el, on = true) => { el.hidden = !on; };
  const showError = (el, msg) => { el.textContent = msg || ""; show(el, !!msg); };
  const refreshStart = () => { startBtn.disabled = !(file || urlInput.value.trim()); };

  async function loadConfig() {
    const cfg = await (await fetch("/api/config")).json();
    $("version").textContent = "v" + cfg.version;
    $("min_seconds").value = cfg.min_seconds;
    $("max_seconds").value = cfg.max_seconds;
    $("max_clips").value = cfg.max_clips;
    $("captions").checked = cfg.captions;
    const wm = $("whisper_model");
    cfg.whisper_models.forEach((m) => wm.add(new Option(m, m, false, m === cfg.whisper_model)));
    if (!cfg.whisper_models.includes(cfg.whisper_model)) wm.add(new Option(cfg.whisper_model, cfg.whisper_model, true, true));
    const prov = $("provider");
    [...prov.options].forEach((o) => {
      if (cfg.public_demo && o.value === "ollama") { o.remove(); return; }
      if (!cfg.providers[o.value]) { o.disabled = true; o.text += " – not configured"; }
    });
    prov.value = cfg.provider;
    $("picker").value = cfg.picker || "single";
    $("tavily").checked = !!cfg.tavily;
    if (!cfg.features || !cfg.features.tavily) { $("tavily").disabled = true; $("tavily-row").title = "TAVILY_API_KEY not set"; }
    const ages = $("audience_age");
    (cfg.audience_ages || []).forEach((a) => ages.add(new Option(a.replace(/_/g, " "), a)));
    const aud = cfg.audience || {};
    $("audience_fit").checked = !!aud.enabled;
    ages.value = aud.age || "";
    $("audience_gender").value = aud.gender || "";
    $("audience_location").value = aud.location || "";
    $("audience_ids").value = (aud.ids || []).join(",");
    if (!cfg.features || !cfg.features.qloo) {
      $("audience_fit").checked = false;
      $("audience_fit").disabled = true;
      $("audience-note").textContent = "Audience fit needs a Qloo API key (QLOO_API_KEY) on the server. There is no offline fallback.";
    }
    if (!cfg.allow_url) { show($("url-block"), false); urlInput.value = ""; }
    if (cfg.public_demo) {
      const mins = cfg.max_video_seconds ? Math.round(cfg.max_video_seconds / 60) : null;
      $("demo-note").textContent = `Public demo: upload a video you own (max ${cfg.max_upload_mb} MB` +
        (mins ? `, ${mins} min` : "") + "). Links are disabled; files are deleted after a short while.";
      show($("demo-note"));
    }
    cfgClippay = cfg.clippay || { enabled: false, payouts: false };
    const payoutBtn = $("pay-clippers");
    if (cfgClippay.payouts) {
      $("payout-note").textContent =
        `Sandbox payouts only, capped at ${cfgClippay.currency || "USD"} ${cfgClippay.payout_max}. ` +
        "Receivers must be on the server allowlist.";
      payoutBtn.disabled = false;
    } else {
      $("payout-note").textContent =
        "Pay clippers stays off until sandbox keys and PAYPAL_PAYOUT_ALLOWLIST are set. Amounts stay capped.";
      payoutBtn.disabled = true;
    }
    if (cfgClippay.enabled) {
      show($("clippay-box"));
      const cur = cfgClippay.currency || "USD";
      $("clippay-blurb").textContent =
        `Optional sandbox checkout. ${cur} ${cfgClippay.base} plus ${cfgClippay.per_minute}/min and ` +
        `${cfgClippay.per_clip}/clip, between ${cfgClippay.min} and ${cfgClippay.max}. ` +
        "Make clips is free unless you check Pay with PayPal.";
      if (cfgClippay.warning) $("clippay-blurb").textContent += " " + cfgClippay.warning;
    }
    refreshPayChoice();
    const params = new URLSearchParams(location.search);
    if (params.get("job")) poll(params.get("job"));
  }

  async function refreshQuote() {
    if (!cfgClippay || !cfgClippay.enabled) return;
    let seconds = null;
    if (file) seconds = await localDuration(file);
    else if ($("duration_seconds").value) seconds = Number($("duration_seconds").value);
    if (!seconds || !Number.isFinite(seconds) || seconds <= 0) {
      show($("clippay-quote"), false);
      return;
    }
    const res = await fetch("/api/clippay/quote", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ duration_seconds: seconds, max_clips: Number($("max_clips").value || 0) }),
    });
    const data = await res.json();
    if (!res.ok) { show($("clippay-quote"), false); return; }
    $("clippay-quote").textContent = `${data.currency} ${data.amount} — ${data.formula}` + (data.capped ? " (capped)" : "");
    show($("clippay-quote"));
  }

  function localDuration(f) {
    return new Promise((resolve) => {
      const url = URL.createObjectURL(f);
      const v = document.createElement("video");
      v.preload = "metadata";
      v.onloadedmetadata = () => { const d = v.duration; URL.revokeObjectURL(url); resolve(Number.isFinite(d) ? d : null); };
      v.onerror = () => { URL.revokeObjectURL(url); resolve(null); };
      v.src = url;
    });
  }

  function setFile(f) {
    if (!f) return;
    file = f;
    urlInput.value = "";
    $("dz-text").textContent = `${f.name} (${(f.size / 1048576).toFixed(1)} MB)`;
    dz.classList.add("has-file");
    show($("duration-row"), false);
    refreshStart();
    refreshQuote().catch(() => {});
  }

  dz.addEventListener("click", () => fileInput.click());
  dz.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); fileInput.click(); } });
  fileInput.addEventListener("change", () => setFile(fileInput.files[0]));
  ["dragenter", "dragover"].forEach((ev) => dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.add("over"); }));
  ["dragleave", "drop"].forEach((ev) => dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.remove("over"); }));
  dz.addEventListener("drop", (e) => setFile(e.dataTransfer.files[0]));
  window.addEventListener("dragover", (e) => e.preventDefault());
  window.addEventListener("drop", (e) => e.preventDefault());
  urlInput.addEventListener("input", () => {
    if (urlInput.value.trim() && file) {
      file = null; fileInput.value = "";
      $("dz-text").textContent = "Drag & drop a video here";
      dz.classList.remove("has-file");
    }
    refreshPayChoice();
    refreshStart();
    refreshQuote().catch(() => {});
  });
  function refreshPayChoice() {
    const paying = !!(cfgClippay && cfgClippay.enabled && $("pay").checked);
    startBtn.textContent = paying ? "Continue to PayPal" : "Make clips";
    show($("duration-row"), !!(paying && !file && urlInput.value.trim()));
  }

  $("pay").addEventListener("change", () => { refreshPayChoice(); refreshQuote().catch(() => {}); });
  $("duration_seconds").addEventListener("input", () => refreshQuote().catch(() => {}));
  $("max_clips").addEventListener("input", () => refreshQuote().catch(() => {}));

  startBtn.addEventListener("click", () => {
    showError($("form-error"), "");
    const fd = new FormData();
    if (file) fd.append("video", file);
    else {
      fd.append("url", urlInput.value.trim());
      if ($("duration_seconds").value) fd.append("duration_seconds", $("duration_seconds").value);
    }
    if ($("payee").value.trim()) fd.append("payee", $("payee").value.trim());
    if ($("pay").checked) fd.append("pay", "true");
    ["min_seconds", "max_seconds", "max_clips", "whisper_model", "provider"].forEach((k) => fd.append(k, $(k).value));
    fd.append("captions", $("captions").checked ? "on" : "off");
    fd.append("picker", $("picker").value);
    fd.append("tavily", $("tavily").checked ? "on" : "off");
    fd.append("audience_fit", $("audience_fit").checked ? "on" : "off");
    ["audience_age", "audience_gender", "audience_location", "audience_ids"].forEach((k) => fd.append(k, $(k).value));

    startBtn.disabled = true;
    show($("status-card"));
    show($("results"), false);
    showError($("job-error"), "");
    $("stage-label").textContent = file ? "Uploading…" : "Starting…";
    $("source-label").textContent = file ? file.name : urlInput.value.trim();

    // XHR (not fetch) so we can show upload progress for big files.
    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/jobs");
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) setBar(e.loaded / e.total * 0.1, `Uploading… ${Math.round(e.loaded / e.total * 100)}%`);
    };
    xhr.onload = () => {
      let data = {};
      try { data = JSON.parse(xhr.responseText); } catch (_) {}
      if (xhr.status >= 400) {
        show($("status-card"), false);
        showError($("form-error"), data.error || (xhr.status === 413 ? "That file is too large." : `Error ${xhr.status}`));
        refreshStart();
        return;
      }
      activeJob = data.id;
      renderedKey = null;
      poll(data.id);
    };
    xhr.onerror = () => { showError($("form-error"), "Could not reach the Clipper server. Is it still running?"); refreshStart(); };
    xhr.send(fd);
  });

  function setBar(fraction, label) {
    const pct = Math.round(fraction * 100);
    $("bar-fill").style.width = pct + "%";
    $("percent").textContent = pct + "%";
    if (label) $("stage-label").textContent = label;
  }

  function showPay(job) {
    const link = $("pay-link");
    const waiting = job.payment_status === "awaiting_payment" && job.approval_url;
    if (waiting) { link.href = job.approval_url; }
    show($("pay-row"), !!waiting);
    const canPreview = cfgClippay && cfgClippay.enabled && !job.webhook_verified
      && job.status !== "queued" && job.status !== "running" && job.status !== "done";
    show($("preview"), !!canPreview);
  }

  function poll(id) {
    clearTimeout(pollTimer);
    activeJob = id;
    show($("status-card"));
    fetch(`/api/jobs/${id}`).then((r) => r.json()).then((job) => {
      setBar(job.progress, job.stage_label);
      $("log").textContent = job.logs.map((l) => `[${l.t}] ${l.level.padEnd(4)} ${l.msg}`).join("\n");
      if (job.amount) $("source-label").textContent =
        `${job.source_label || ""} · ${job.currency || ""} ${job.amount} · ${job.payment_status}`.trim();
      const paymentNote = $("payment-note");
      const paymentDown = job.payment_status === "unavailable";
      paymentNote.textContent = paymentDown
        ? (job.payment_warning || "PayPal checkout is unavailable. This clip is processing free.")
        : "";
      show(paymentNote, paymentDown);
      showPay(job);
      const terminal = job.status === "done" || (job.status === "preview_ready" && job.webhook_verified);
      if (job.status === "done" || job.status === "preview_ready") renderResults(job);
      if (job.status === "error" || job.status === "cancelled") {
        showError($("job-error"), job.error);
        refreshStart();
        return;
      }
      const free = job.payment_status === "not_required" || job.payment_status === "unavailable";
      if (terminal && (free || job.webhook_verified)) {
        refreshStart();
        return;
      }
      pollTimer = setTimeout(() => poll(id), 1500);
    }).catch(() => { pollTimer = setTimeout(() => poll(id), 3000); });
  }

  function renderResults(job) {
    const key = [job.status, job.webhook_verified, job.results.length, job.payment_status].join(":");
    if (renderedKey === key) return;
    renderedKey = key;
    const box = $("clips");
    box.innerHTML = "";
    if (!job.results.length) box.innerHTML = "<p class='muted'>No clips met the quality bar for this video.</p>";
    job.results.forEach((c, i) => {
      const el = document.createElement("div");
      el.className = "clip";
      el.innerHTML = `
        <video controls preload="metadata"></video>
        <div>
          <h3></h3>
          <p class="muted"></p>
          <p class="desc"></p>
          <div class="tags"></div>
          <div class="actions">
            <a class="dl-video">⬇ Download clip</a>
            <a class="dl-json">⬇ Captions (JSON)</a>
          </div>
        </div>`;
      const video = el.querySelector("video");
      if (c.video_url) video.src = c.video_url;
      else { video.remove(); const locked = document.createElement("p"); locked.className = "locked";
        locked.textContent = c.watermarked ? "Watermarked preview is not ready." : "Locked until PayPal verifies the webhook.";
        el.insertBefore(locked, el.firstChild); }
      el.querySelector("h3").textContent = `${i + 1}. ${c.title}${c.watermarked ? " (watermarked preview)" : ""}`;
      el.querySelector(".muted").textContent = `From ${fmt(c.start)} to ${fmt(c.end)} (${Math.round(c.end - c.start)}s)`;
      el.querySelector(".desc").textContent = c.description;
      el.querySelector(".tags").textContent = c.hashtags.join(" ");
      const videoLink = el.querySelector(".dl-video");
      const jsonLink = el.querySelector(".dl-json");
      if (c.video_url) videoLink.href = c.video_url + "?download=1"; else videoLink.remove();
      if (c.sidecar_url) jsonLink.href = c.sidecar_url + "?download=1"; else jsonLink.remove();
      const info = el.querySelector(".actions");
      const note = (cls, label, text) => {
        const p = document.createElement("p");
        p.className = "note " + cls;
        const b = document.createElement("strong");
        b.textContent = label + " ";
        p.append(b, document.createTextNode(text));
        info.before(p);
        return p;
      };
      if (c.audience_fit) {
        const fit = c.audience_fit;
        note("why", `Why ${fit.audience} cares (fit ${Math.round((fit.score || 0) * 100)}%):`, fit.why || "");
        const ents = (fit.entities || []).filter((e) => e.affinity > 0)
          .map((e) => `${e.name} ${Math.round(e.affinity * 100)}%`).join(" · ");
        if (ents) note("ents", "Qloo affinity:", ents);
      }
      if (c.agent && c.agent.critique) note("critic", `Critic (${c.agent.critic}, ${c.agent.score}/10):`, c.agent.critique);
      if (c.enrichment) {
        const en = c.enrichment;
        const p = note("enrich", `Web check${en.fact_check ? " (" + en.fact_check + ")" : ""}:`, en.note || "");
        (en.sources || []).forEach((src) => {
          if (!/^https?:\/\//.test(src.url || "")) return;
          const a = document.createElement("a");
          a.href = src.url; a.target = "_blank"; a.rel = "noopener noreferrer";
          a.textContent = " [" + (src.title || "source").slice(0, 40) + "]";
          p.appendChild(a);
        });
      }
      box.appendChild(el);
    });
    show($("results"));
    refreshStart();
  }

  $("preview").addEventListener("click", () => {
    if (!activeJob) return;
    $("preview").disabled = true;
    fetch(`/api/jobs/${activeJob}/preview`, { method: "POST" }).then((r) => r.json()).then((job) => {
      $("preview").disabled = false;
      if (job.error && !job.id) { showError($("job-error"), job.error); return; }
      renderedKey = null;
      poll(activeJob);
    }).catch(() => { $("preview").disabled = false; });
  });

  const money = (p) => p.value ? `${p.data.currency || ""} ${p.value}`.trim() : "";

  function jobColumns() {
    return [
      { field: "id", headerName: "Job", minWidth: 130 },
      { field: "source", headerName: "Source", minWidth: 140 },
      { field: "status", headerName: "Status" },
      { field: "payee", headerName: "Clipper", minWidth: 160 },
      { field: "payment_status", headerName: "Payment" },
      { field: "amount", headerName: "Amount", valueFormatter: money },
      { field: "payout_amount", headerName: "Payout", valueFormatter: money },
      { field: "paypal_order_id", headerName: "PayPal order", minWidth: 150 },
      { field: "payout_batch_id", headerName: "Batch", minWidth: 140 },
      { field: "payout_batch_status", headerName: "Batch status" },
      { field: "payout_item_id", headerName: "Item", minWidth: 140 },
      { field: "payout_item_status", headerName: "Item status" },
      { field: "created_at", headerName: "Created", valueFormatter: (p) => p.value ? new Date(p.value * 1000).toLocaleString() : "" },
    ];
  }

  function earningColumns() {
    return [
      { field: "payee", headerName: "Clipper", minWidth: 180 },
      { field: "jobs", headerName: "Jobs" },
      { field: "earned", headerName: "Earned", valueFormatter: money },
      { field: "paid_out", headerName: "Paid out", valueFormatter: money },
      { field: "payout_batch_status", headerName: "Batch status" },
      { field: "payout_item_status", headerName: "Item status" },
    ];
  }

  function loadJobsGrid() {
    const earnings = gridView === "earnings";
    fetch(earnings ? "/api/clippay/earnings" : "/api/clippay/jobs").then((r) => r.json()).then((rows) => {
      const host = $("jobs-grid");
      const dark = window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches === false;
      host.className = dark ? "ag-theme-quartz-dark" : "ag-theme-quartz";
      if (!window.agGrid || !agGrid.createGrid || !Array.isArray(rows)) return;
      if (gridApi && gridApi.__view !== gridView) {
        gridApi.destroy();
        gridApi = null;
      }
      if (!gridApi) {
        const options = {
          columnDefs: earnings ? earningColumns() : jobColumns(),
          rowData: rows,
          defaultColDef: { sortable: true, filter: true, resizable: true, flex: 1, minWidth: 110 },
          animateRows: true,
          getRowId: (p) => earnings ? p.data.payee : p.data.id,
          overlayNoRowsTemplate: earnings ? "No clipper earnings yet" : "No jobs yet",
        };
        if (!earnings) {
          options.rowSelection = {
            mode: "multiRow", checkboxes: true, headerCheckbox: true, enableClickSelection: false,
          };
          options.onRowClicked = (ev) => {
            if (ev.data && ev.data.id) { renderedKey = null; poll(ev.data.id); }
          };
        }
        gridApi = agGrid.createGrid(host, options);
        gridApi.__view = gridView;
      } else {
        gridApi.setGridOption("rowData", rows);
      }
    }).catch(() => {});
  }

  $("view-jobs").addEventListener("click", () => { gridView = "jobs"; loadJobsGrid(); });
  $("view-earnings").addEventListener("click", () => { gridView = "earnings"; loadJobsGrid(); });
  $("pay-clippers").addEventListener("click", () => {
    showError($("payout-error"), "");
    if (!cfgClippay || !cfgClippay.payouts) {
      showError($("payout-error"), "Creator payouts are off on this server.");
      return;
    }
    if (gridView !== "jobs" || !gridApi || !gridApi.getSelectedRows) {
      showError($("payout-error"), "Switch to Jobs and select rows to pay.");
      return;
    }
    const ids = gridApi.getSelectedRows().map((row) => row.id).filter(Boolean);
    if (!ids.length) {
      showError($("payout-error"), "Select one or more jobs first.");
      return;
    }
    const button = $("pay-clippers");
    button.disabled = true;
    fetch("/api/clippay/payouts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ job_ids: ids }),
    }).then(async (res) => {
      let data = {};
      try { data = await res.json(); } catch (_) {}
      if (!res.ok) {
        const extra = (data.errors || []).map((item) => item.error).filter(Boolean).join("; ");
        showError($("payout-error"), [data.error, extra].filter(Boolean).join(" ") || `Error ${res.status}`);
        return;
      }
      const count = (data.rows || []).length;
      $("payout-note").textContent = `Sent ${count} sandbox payout${count === 1 ? "" : "s"}. Status updates in the grid.`;
      if (data.errors && data.errors.length) {
        showError($("payout-error"), data.errors.map((item) => item.error).filter(Boolean).join("; "));
      }
      loadJobsGrid();
    }).catch(() => {
      showError($("payout-error"), "Could not reach the Clipper server.");
    }).finally(() => { button.disabled = !(cfgClippay && cfgClippay.payouts); });
  });

  $("again").addEventListener("click", () => {
    file = null; fileInput.value = ""; urlInput.value = "";
    $("dz-text").textContent = "Drag & drop a video here";
    dz.classList.remove("has-file");
    show($("results"), false); show($("status-card"), false);
    refreshStart();
    window.scrollTo({ top: 0, behavior: "smooth" });
  });

  loadConfig().then(loadJobsGrid).catch(() => showError($("form-error"), "Could not load settings from the Clipper server."));
  setInterval(loadJobsGrid, 4000);
})();
