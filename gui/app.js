/* Stock Bot Control Panel - GUI v2 dashboard frontend.

   Presentation layer only. Talks to Python exclusively through the pywebview
   js_api bridge; no network calls, no external assets, no live-trading control.

   Every value rendered here comes from an existing backend field. Where the
   backend does not expose a value, this file renders UNKNOWN - it never
   substitutes 0, NONE, or a client-side guess. */

(function () {
  "use strict";

  const UNKNOWN = "UNKNOWN";
  const POLL_INTERVAL_MS = 750;
  const MAX_CONSOLE_LINES = 5000;      // mirrors the Python-side buffer cap

  let cursor = 0;
  let launchAllowed = false;           // mirrors backend status.launch.allowed
  let pollTimer = null;
  let configSignature = null;
  let configHealthy = false;
  let lastAuthResult = null;           // only source of a CURRENT equity value
  let lastProcRunning = false;
  let lastRunFailed = false;

  // Retained line objects so the text filter can re-render without asking the
  // backend again. Bounded exactly like the DOM and the Python buffer.
  let consoleLines = [];
  let consoleFilter = "";

  const $ = (id) => document.getElementById(id);

  function api() {
    return (window.pywebview && window.pywebview.api) ? window.pywebview.api : null;
  }

  function setFooter(text) { $("footerStatus").textContent = text; }

  function isUnknown(value) {
    const s = String(value === null || value === undefined ? UNKNOWN : value);
    return s === UNKNOWN || s.indexOf(UNKNOWN) === 0;
  }

  // ---- confirmation dialog -------------------------------------------------
  let modalResolve = null;
  function confirmDialog(title, body) {
    $("modalTitle").textContent = title;
    $("modalBody").textContent = body;
    $("modal").classList.remove("hidden");
    return new Promise((resolve) => { modalResolve = resolve; });
  }
  function closeModal(value) {
    $("modal").classList.add("hidden");
    if (modalResolve) { modalResolve(value); modalResolve = null; }
  }
  $("modalCancel").addEventListener("click", () => closeModal(false));
  $("modalOk").addEventListener("click", () => closeModal(true));

  // ---- small render helpers ------------------------------------------------
  function badge(el, text, kind) {
    el.textContent = text;
    el.className = "badge badge--" + kind;
  }

  function chip(id, value, kind) {
    const el = $(id);
    el.querySelector(".chip__v").textContent = value;
    el.className = "chip chip--" + kind;
  }

  function tile(id, value, kind) {
    const el = $(id);
    el.querySelector(".tile__v").textContent = value;
    el.className = "tile tile--" + (kind || "unknown");
  }

  // A tri-state backend boolean: true -> OK, false -> FAILED, null -> UNKNOWN.
  function readableChip(id, flag) {
    if (flag === true) { chip(id, "OK", "ok"); }
    else if (flag === false) { chip(id, "FAILED", "bad"); }
    else { chip(id, UNKNOWN, "unknown"); }
  }

  // ---- header --------------------------------------------------------------
  function renderHeader(status) {
    const cfg = status.config || {};
    const paper = cfg.trading_mode === "paper";

    const banner = $("paperBanner");
    if (paper) {
      banner.classList.remove("paper-banner--alert");
      $("paperBannerText").textContent = "PAPER MODE";
    } else {
      banner.classList.add("paper-banner--alert");
      $("paperBannerText").textContent =
        "MODE: " + String(cfg.trading_mode || UNKNOWN).toUpperCase();
    }

    badge($("badgeGoLive"),
          "GO_LIVE " + (cfg.go_live === false ? "FALSE"
                        : String(cfg.go_live).toUpperCase()),
          cfg.go_live === false ? "ok" : "bad");
    badge($("badgeBTier"),
          "B-TIER " + (cfg.b_tier_enabled === false ? "DISABLED"
                       : String(cfg.b_tier_enabled).toUpperCase()),
          cfg.b_tier_enabled === false ? "ok" : "bad");

    const proc = status.process || {};
    const launch = status.launch || {};
    launchAllowed = launch.allowed === true;
    lastProcRunning = !!proc.running;

    // IDLE / RUNNING / BLOCKED / FAILED
    let state = "IDLE", kind = "neutral";
    if (proc.running) { state = "RUNNING"; kind = "run"; }
    else if (lastRunFailed) { state = "FAILED"; kind = "bad"; }
    else if (!launchAllowed) { state = "BLOCKED"; kind = "warn"; }
    badge($("badgeProc"),
          proc.running && proc.pid ? state + " pid=" + proc.pid : state, kind);

    $("strategyVersion").textContent = cfg.strategy_version || "";

    const warn = $("gateWarning");
    if (launch.allowed === false && (launch.reasons || []).length) {
      warn.classList.remove("hidden");
      warn.textContent = "Paper run blocked: " + launch.reasons.join(" | ");
    } else {
      warn.classList.add("hidden");
    }

    renderStrip(status);
    setBusy(!!proc.running);
  }

  // ---- safety status strip -------------------------------------------------
  function renderStrip(status) {
    const broker = status.broker || {};
    readableChip("chipAuth", broker.auth_ok);
    readableChip("chipAccount", broker.account_ok);
    readableChip("chipPositions", broker.positions_ok);
    readableChip("chipOrders", broker.orders_ok);

    const cfg = status.config || {};
    if (cfg.ok === true) { chip("chipConfig", cfg.status || "OK", "ok"); }
    else if (cfg.ok === false) { chip("chipConfig", cfg.status || "UNREADABLE", "bad"); }
    else { chip("chipConfig", UNKNOWN, "unknown"); }

    // Runtime state integrity: latch + generation barrier, as reported.
    const safety = status.safety || {};
    if (safety.entries_blocked === true) { chip("chipRuntime", "BLOCKED", "bad"); }
    else if (safety.latch_engaged === false
             && safety.generation_status === "OK") { chip("chipRuntime", "OK", "ok"); }
    else { chip("chipRuntime", UNKNOWN, "unknown"); }

    const launch = status.launch || {};
    if (launch.allowed === true) { chip("chipLaunch", "READY", "ok"); }
    else if (launch.allowed === false) { chip("chipLaunch", "BLOCKED", "warn"); }
    else { chip("chipLaunch", UNKNOWN, "unknown"); }
  }

  // ---- overview tiles ------------------------------------------------------
  const FAILURE_STATUSES = ["FAILED", "FAILED_BROKER_AUTH",
                            "FAILED_BROKER_STATE_UNKNOWN",
                            "CHILD_BROKER_AUTH_MISMATCH"];

  function statusKind(s) {
    const v = String(s || "").toUpperCase();
    if (FAILURE_STATUSES.indexOf(v) >= 0) { return "bad"; }
    if (v === "OK") { return "ok"; }
    if (v === "RUNNING" || v === "INCOMPLETE_SUMMARY") { return "warn"; }
    // NO_RUN is listed explicitly so the mapping is auditable rather than
    // relying on the fallthrough. Both reach the same non-success style.
    if (v === "NO_RUN") { return "unknown"; }
    return "unknown";                     // unknown status is never success
  }

  function statusClass(s) { return "v-" + statusKind(s); }

  function statusLabel(status) {
    const s = String(status || "").toUpperCase();
    // ASCII only: app.js is a separate file and must not depend on the host
    // honouring the document charset.
    if (s === "NO_RUN") { return "NO_RUN - no run yet"; }
    if (s === "INCOMPLETE_SUMMARY") {
      return "INCOMPLETE_SUMMARY - broker summary not observed";
    }
    return status;
  }

  function renderTiles(s) {
    if (!s) { return; }

    // CURRENT equity exists only on the test_authentication() probe result.
    // Until that probe has run this session it is genuinely UNKNOWN.
    if (lastAuthResult && lastAuthResult.ok && lastAuthResult.equity) {
      tile("tileEquity", String(lastAuthResult.equity), "ok");
    } else {
      tile("tileEquity", UNKNOWN, "unknown");
    }

    if (isUnknown(s.equity_delta)) {
      tile("tileDelta", UNKNOWN, "unknown");
    } else {
      const d = Number(s.equity_delta);
      tile("tileDelta", (d > 0 ? "+" : "") + s.equity_delta,
           d === 0 ? "ok" : (d > 0 ? "ok" : "bad"));
    }

    // A VERIFIED empty broker state reads NONE; anything unverified stays
    // UNKNOWN. The backend decides which - the frontend never converts one
    // into the other.
    tile("tilePositions", s.open_positions_display,
         s.positions_verified ? "ok" : "unknown");
    tile("tileOrders", s.open_orders_display,
         s.orders_verified ? "ok" : "unknown");

    tile("tileSubmitted",
         (s.orders_submitted === null || s.orders_submitted === undefined)
           ? UNKNOWN : String(s.orders_submitted),
         (s.orders_submitted === null || s.orders_submitted === undefined)
           ? "unknown" : "ok");

    tile("tileStatus", s.status || UNKNOWN, statusKind(s.status));
    tile("tileTime", s.ended_at || s.started_at || UNKNOWN,
         (s.ended_at || s.started_at) ? "ok" : "unknown");
    tile("tileExit",
         (s.exit_code === null || s.exit_code === undefined)
           ? UNKNOWN : String(s.exit_code),
         (s.exit_code === null || s.exit_code === undefined) ? "unknown"
           : (s.failed ? "bad" : (s.exit_code === 0 ? "ok" : "bad")));
  }

  // ---- key/value rendering -------------------------------------------------
  function classFor(value) {
    const s = String(value);
    if (isUnknown(s)) { return "v-unknown"; }
    if (s === "false" || s === "FALSE" || s === "DISABLED" || s === "OK") { return "v-ok"; }
    if (s === "true" || s === "TRUE" || s === "ENABLED" || s === "FAILED") { return "v-bad"; }
    return "";
  }

  function renderKV(el, rows) {
    el.innerHTML = "";
    const frag = document.createDocumentFragment();
    rows.forEach(function (row) {
      const dt = document.createElement("dt");
      dt.textContent = row[0];
      const dd = document.createElement("dd");
      const value = (row[1] === null || row[1] === undefined) ? UNKNOWN : row[1];
      dd.textContent = String(value);
      dd.className = row[2] || classFor(value);
      frag.appendChild(dt);
      frag.appendChild(dd);
    });
    el.appendChild(frag);
  }

  // ---- last-run section ----------------------------------------------------
  function renderSummary(s) {
    if (!s) { return; }
    lastRunFailed = s.failed === true;
    renderTiles(s);

    const warnings = (s.parser_warnings || []);
    renderKV($("summary"), [
      ["status", statusLabel(s.status), statusClass(s.status)],
      ["equity start", s.equity_start],
      ["equity end", s.equity_end],
      ["delta", s.equity_delta],
      ["open positions", s.open_positions_display,
        s.positions_verified ? "v-ok" : "v-unknown"],
      ["open orders", s.open_orders_display,
        s.orders_verified ? "v-ok" : "v-unknown"],
      ["submitted orders", s.orders_submitted],
      ["warnings", warnings.join(", ") || "none",
        warnings.length ? "v-warn" : "v-ok"],
      ["run log", s.run_log || UNKNOWN]
    ]);
  }

  // ---- read-only configuration --------------------------------------------
  // A config-read failure must NEVER look like a valid empty configuration.

  // A universe with no trade, no watch AND no disabled symbol is not a
  // configuration this bot can operate under. It is what the backend reports
  // when strategy_config.json could not be loaded and bot_config fell back to
  // built-in defaults - and that fallback is still reported as ok/OK. The panel
  // cannot verify such a universe, so it must not present it as a confident
  // "none".
  function universeIsEmpty(cfg) {
    const s = (cfg && cfg.symbols) || {};
    const len = (k) => (Array.isArray(s[k]) ? s[k].length : 0);
    return len("trade") === 0 && len("watch") === 0 && len("disabled") === 0;
  }

  // "none" is rendered ONLY when the backend says the config is readable, says
  // the symbols were verified, and the list is genuinely empty inside a
  // universe that is otherwise populated. Every other case is UNKNOWN.
  function symbolsFor(cfg, group) {
    if (cfg.ok !== true) { return UNKNOWN; }
    if (cfg.symbols_verified !== true) { return UNKNOWN; }
    const symbols = cfg.symbols;
    if (!symbols || typeof symbols !== "object") { return UNKNOWN; }
    const list = symbols[group];
    if (!Array.isArray(list)) { return UNKNOWN; }
    if (universeIsEmpty(cfg)) { return UNKNOWN; }
    return list.length ? list.join(", ") : "none";
  }

  function renderConfig(cfg) {
    if (!cfg) { return; }
    const healthy = cfg.ok === true;
    // "Readable but unusable": the backend reports OK yet declares no symbols
    // at all. Surfaced separately so it can never read as a healthy panel.
    const degraded = healthy && universeIsEmpty(cfg);
    const status = degraded
      ? "OK - EMPTY SYMBOL UNIVERSE (unverifiable)"
      : (cfg.status || (healthy ? "OK" : UNKNOWN));

    const pill = $("configStatus");
    if (healthy && !degraded) {
      pill.classList.add("hidden");
      pill.textContent = "";
    } else {
      pill.classList.remove("hidden");
      pill.textContent = degraded ? "CONFIG DEGRADED" : "CONFIG UNREADABLE";
    }

    const rows = [
      ["config status", status, (healthy && !degraded) ? "v-ok" : "v-bad"],
      ["trade symbols", symbolsFor(cfg, "trade")],
      ["watch symbols", symbolsFor(cfg, "watch")],
      ["disabled symbols", symbolsFor(cfg, "disabled")],
      ["risk per trade", healthy ? cfg.risk_per_trade : UNKNOWN],
      // SL/TP ATR multiples are not exposed by the current backend config
      // payload. Phase 1 is presentation-only, so they render UNKNOWN rather
      // than being sourced from anywhere else.
      ["SL ATR", UNKNOWN],
      ["TP ATR", UNKNOWN],
      ["data source", healthy ? cfg.data_source : UNKNOWN],
      ["B-tier state", healthy
        ? (cfg.b_tier_enabled === false ? "DISABLED" : "ENABLED")
        : UNKNOWN,
        cfg.b_tier_enabled === false ? "v-ok" : "v-bad"]
    ];
    if (!healthy && cfg.error) {
      rows.push(["config error", String(cfg.error), "v-bad"]);
    }
    if (degraded) {
      rows.push(["config warning",
                 "no trade/watch/disabled symbols were reported; the symbol "
                 + "universe could not be verified", "v-bad"]);
    }
    renderKV($("config"), rows);

    // A degraded config is treated as unhealthy for caching, so every later
    // poll re-checks it and a recovery is picked up immediately.
    configHealthy = healthy && !degraded;
    configSignature = configKey(cfg);
  }

  function configKey(cfg) {
    if (!cfg) { return "null"; }
    try { return JSON.stringify(cfg); } catch (e) { return String(cfg.status); }
  }

  // Re-render when the configuration CHANGED, or when the last render was a
  // failure - so a transient unreadable config recovers on a later poll.
  function maybeRenderConfig(cfg) {
    if (!cfg) { return; }
    if (!configHealthy || configSignature !== configKey(cfg)) {
      renderConfig(cfg);
    }
  }

  // ---- advanced diagnostics ------------------------------------------------
  function renderPaths(info) {
    if (!info) { return; }
    if (info.ok === false && (info.problems || []).length) {
      const box = $("gateWarning");
      box.classList.remove("hidden");
      box.textContent = "Launch blocked - path resolution failed: "
        + info.problems.join(" | ");
    }
    renderKV($("paths"), [
      ["frozen", String(info.frozen)],
      ["executable", info.executable_path],
      ["project root", info.project_root, info.project_root ? "v-ok" : "v-bad"],
      ["python interpreter", info.python_interpreter,
        info.python_interpreter ? "v-ok" : "v-bad"],
      ["bot script", info.bot_script, info.bot_script ? "v-ok" : "v-bad"],
      ["config file", info.config_file, info.config_file ? "v-ok" : "v-bad"],
      ["asset directory", info.asset_directory],
      ["child command", (info.child_command || []).join("  ") || UNKNOWN],
      ["cwd", info.cwd, info.cwd ? "v-ok" : "v-bad"],
      ["alpaca key present", String(info.alpaca_key_present),
        info.alpaca_key_present ? "v-ok" : "v-bad"],
      ["alpaca secret present", String(info.alpaca_secret_present),
        info.alpaca_secret_present ? "v-ok" : "v-bad"],
      ["problems", (info.problems || []).join(" | ") || "none",
        (info.problems || []).length ? "v-bad" : "v-ok"]
    ]);
  }

  function renderSafety(safety) {
    if (!safety) { return; }
    renderKV($("safety"), [
      ["entries blocked", String(safety.entries_blocked),
        safety.entries_blocked ? "v-bad" : "v-ok"],
      ["safety latch", safety.latch_engaged === false ? "not engaged"
        : (safety.latch_engaged === true ? "ENGAGED" : UNKNOWN),
        safety.latch_engaged === false ? "v-ok" : "v-bad"],
      ["latch reason", safety.latch_reason || "none"],
      ["generation state", safety.generation_status,
        safety.generation_status === "OK" ? "v-ok" : "v-unknown"]
    ]);
  }

  function renderVerifiers(summary) {
    const box = $("verifierBox");
    box.innerHTML = "";
    if (!summary || !summary.results) { return; }
    const head = document.createElement("div");
    const label = document.createElement("span");
    label.textContent = "verifiers";
    const score = document.createElement("span");
    score.textContent = summary.passed + " passed / " + summary.failed + " failed";
    head.appendChild(label);
    head.appendChild(score);
    box.appendChild(head);
    summary.results.forEach(function (r) {
      const row = document.createElement("div");
      const name = document.createElement("span");
      name.textContent = r.name;
      const verdict = document.createElement("span");
      verdict.className = r.ok ? "vp" : "vf";
      verdict.textContent = r.ok ? "PASS" : "FAIL exit=" + r.exit_code;
      row.appendChild(name);
      row.appendChild(verdict);
      box.appendChild(row);
    });
  }

  function renderAuth(result) {
    if (!result) { return; }
    lastAuthResult = result;
    if (result.ok) {
      chip("chipAuth", "OK", "ok");
      chip("chipAccount", (result.account_status || "READABLE").toUpperCase(), "ok");
    } else {
      chip("chipAuth", String(result.error_type || "FAILED").toUpperCase(), "bad");
      // Never render a failed broker query as an empty/zero state.
      chip("chipAccount", UNKNOWN, "unknown");
    }
  }

  // ---- console -------------------------------------------------------------
  function lineClass(text) {
    if (text.indexOf("[GUI][stderr]") === 0 || text.indexOf("[stderr]") >= 0) { return "l-err"; }
    if (text.indexOf("[GUI]") === 0) { return "l-gui"; }
    if (text.indexOf("[CRITICAL]") >= 0 || text.indexOf("ERROR") >= 0 ||
        text.indexOf("Traceback") >= 0 || text.indexOf("FAIL") >= 0) { return "l-err"; }
    if (text.indexOf("[SAFETY LATCH]") >= 0 || text.indexOf("WARN") >= 0) { return "l-warn"; }
    if (text.indexOf("PASS") >= 0 || text.indexOf("[SAFETY]") >= 0) { return "l-ok"; }
    return "";
  }

  function matchesFilter(text) {
    return !consoleFilter || text.toLowerCase().indexOf(consoleFilter) >= 0;
  }

  function lineNode(text) {
    const span = document.createElement("span");
    const cls = lineClass(text);
    if (cls) { span.className = cls; }
    span.textContent = text + "\n";
    return span;
  }

  function updateConsoleCount() {
    const shown = $("console").childNodes.length;
    $("consoleCount").textContent = consoleFilter
      ? (shown + " of " + consoleLines.length + " lines")
      : (shown + " lines");
  }

  function appendLines(lines) {
    if (!lines || !lines.length) { return; }
    const el = $("console");
    const stick = $("autoScroll").checked;
    const frag = document.createDocumentFragment();
    let appended = 0;
    lines.forEach(function (item) {
      const text = item.text;
      consoleLines.push(text);
      if (matchesFilter(text)) { frag.appendChild(lineNode(text)); appended += 1; }
    });
    while (consoleLines.length > MAX_CONSOLE_LINES) { consoleLines.shift(); }
    if (appended) { el.appendChild(frag); }
    // Bounded DOM: mirror the Python-side cap.
    while (el.childNodes.length > MAX_CONSOLE_LINES) { el.removeChild(el.firstChild); }
    updateConsoleCount();
    if (stick) { el.scrollTop = el.scrollHeight; }
  }

  // Presentation only: re-renders the retained lines through the filter.
  // Never contacts the backend and never alters the backend buffer.
  function renderConsole() {
    const el = $("console");
    el.innerHTML = "";
    const frag = document.createDocumentFragment();
    consoleLines.forEach(function (text) {
      if (matchesFilter(text)) { frag.appendChild(lineNode(text)); }
    });
    el.appendChild(frag);
    updateConsoleCount();
    if ($("autoScroll").checked) { el.scrollTop = el.scrollHeight; }
  }

  // ---- busy state ----------------------------------------------------------
  function setBusy(running) {
    ["btnAuth", "btnPytest", "btnVerify"].forEach(function (id) {
      $(id).disabled = running;
    });
    // The Run button obeys the BACKEND gate exactly: status.launch.allowed.
    // Nothing here re-derives or relaxes that decision.
    $("btnRun").disabled = running || !launchAllowed;
    $("btnRun").title = launchAllowed ? ""
      : "Blocked until paper mode, GO_LIVE=false, B-tier disabled, and a "
        + "verified broker (auth + account + positions + orders) are confirmed.";
    $("btnStop").disabled = !running;
  }

  // ---- polling -------------------------------------------------------------
  async function poll() {
    const a = api();
    if (!a) { return; }
    try {
      const out = await a.read_output(cursor);
      if (out) { cursor = out.cursor; appendLines(out.lines); }
      const status = await a.get_status();
      const summary = await a.get_last_run();
      renderSummary(summary);
      renderHeader(status);
      maybeRenderConfig(status.config);
      renderSafety(status.safety);
    } catch (e) {
      setFooter("poll error: " + e);
    }
  }

  async function refreshAll() {
    const a = api();
    if (!a) { return; }
    setFooter("refreshing...");
    const status = await a.get_status();
    renderSummary(await a.get_last_run());
    renderHeader(status);
    renderConfig(status.config);
    renderSafety(status.safety);
    renderPaths(status.paths);
    setFooter("updated " + (status.server_time || ""));
  }

  // ---- actions -------------------------------------------------------------
  $("btnRun").addEventListener("click", async function () {
    const ok = await confirmDialog(
      "Start a paper run?",
      "This launches stock_bot_1h.py once in PAPER mode. No live order can be " +
      "placed: GO_LIVE stays False and B-tier stays disabled. Continue?");
    if (!ok) { return; }
    setFooter("starting paper run...");
    const res = await api().start_paper_run();
    if (!res.ok) {
      setFooter("refused: " + res.error_type + " - " + res.message +
                ((res.reasons || []).length ? " (" + res.reasons.join("; ") + ")" : ""));
    } else {
      setFooter("paper run started (pid " + res.pid + ")");
      setBusy(true);
    }
  });

  $("btnStop").addEventListener("click", async function () {
    const ok = await confirmDialog(
      "Stop the current run?",
      "The GUI will gracefully terminate only the child process it started, " +
      "then force-kill that exact PID if it does not exit. Continue?");
    if (!ok) { return; }
    const res = await api().stop_run();
    setFooter(res.ok ? ("stopped pid " + res.pid + (res.escalated ? " (killed)" : ""))
                     : ("stop failed: " + res.message));
  });

  $("btnAuth").addEventListener("click", async function () {
    setFooter("testing Alpaca authentication (paper)...");
    const res = await api().test_authentication();
    renderAuth(res);
    await refreshAll();
    setFooter(res.ok
      ? ("broker verified - account " + res.account_status + ", equity " +
         res.equity + " (positions + orders readable)")
      : ("broker NOT verified - " + (res.error_type || "FAILED") +
         "; " + (res.failures || []).join("; ") + "; broker state UNKNOWN"));
  });

  $("btnPytest").addEventListener("click", async function () {
    setFooter("running pytest...");
    const res = await api().run_pytest();
    setFooter(res.ok ? "pytest running (pid " + res.pid + ")"
                     : ("pytest refused: " + res.message));
    if (res.ok) { setBusy(true); }
  });

  $("btnVerify").addEventListener("click", async function () {
    setFooter("running verifiers...");
    setBusy(true);
    const res = await api().run_verifiers();
    setBusy(false);
    renderVerifiers(res);
    setFooter(res.ok === undefined ? "verifiers finished"
      : (res.ok ? ("verifiers: " + res.passed + "/" + res.total + " passed")
                : ("verifiers: " + res.failed + " FAILED of " + res.total)));
  });

  $("btnRefresh").addEventListener("click", refreshAll);

  $("btnLogs").addEventListener("click", async function () {
    const res = await api().open_logs_folder();
    setFooter(res.ok ? ("opened " + res.path) : ("could not open logs: " + res.message));
  });

  // Clear VISIBLE output only. This is a presentation control: it empties the
  // DOM and the retained line list. It deliberately does NOT call any backend
  // method, so no log file and no backend buffer is truncated or modified.
  $("btnClear").addEventListener("click", function () {
    consoleLines = [];
    $("console").innerHTML = "";
    updateConsoleCount();
    setFooter("visible output cleared (no log file or backend buffer changed)");
  });

  $("consoleFilter").addEventListener("input", function (e) {
    consoleFilter = String(e.target.value || "").toLowerCase();
    renderConsole();
  });

  $("autoScroll").addEventListener("change", function () {
    if ($("autoScroll").checked) {
      const el = $("console");
      el.scrollTop = el.scrollHeight;
    }
  });

  // ---- boot ----------------------------------------------------------------
  function boot() {
    refreshAll().then(function () {
      if (pollTimer) { clearInterval(pollTimer); }
      // Exactly one recurring timer drives the whole panel.
      pollTimer = setInterval(poll, POLL_INTERVAL_MS);
    }).catch(function (e) { setFooter("startup error: " + e); });
  }

  if (window.pywebview && window.pywebview.api) { boot(); }
  else { window.addEventListener("pywebviewready", boot); }
})();
