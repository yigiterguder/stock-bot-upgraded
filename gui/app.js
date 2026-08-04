/* Stock Bot Control Panel - frontend.
   Talks to Python only through the pywebview js_api bridge. No network calls,
   no external assets, no live-trading control. */

(function () {
  "use strict";

  const UNKNOWN = "UNKNOWN";
  let cursor = 0;
  let busy = false;
  let launchAllowed = false;
  let pollTimer = null;
  // Configuration render state. renderConfig() must be reachable from the poll
  // loop, not only from refreshAll(), so a transient config-read failure can
  // recover on a later successful poll without restarting the GUI.
  let configSignature = null;
  let configHealthy = false;

  const $ = (id) => document.getElementById(id);

  function api() {
    return (window.pywebview && window.pywebview.api) ? window.pywebview.api : null;
  }

  function setFooter(text) { $("footerStatus").textContent = text; }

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

  // ---- badges --------------------------------------------------------------
  function badge(el, label, value, kind) {
    el.textContent = label + ": " + value;
    el.className = "badge badge--" + kind;
  }

  function renderHeader(status) {
    const cfg = status.config || {};
    const paper = cfg.trading_mode === "paper";

    const banner = $("paperBanner");
    if (paper) {
      banner.classList.remove("paper-banner--alert");
      banner.querySelector("strong").textContent = "PAPER MODE";
    } else {
      banner.classList.add("paper-banner--alert");
      banner.querySelector("strong").textContent =
        "MODE: " + String(cfg.trading_mode || UNKNOWN).toUpperCase();
    }

    badge($("badgeMode"), "MODE", String(cfg.trading_mode || UNKNOWN).toUpperCase(),
          paper ? "ok" : "bad");
    badge($("badgeGoLive"), "GO_LIVE",
          cfg.go_live === false ? "FALSE" : String(cfg.go_live).toUpperCase(),
          cfg.go_live === false ? "ok" : "bad");
    badge($("badgeBTier"), "B-TIER",
          cfg.b_tier_enabled === false ? "DISABLED" : String(cfg.b_tier_enabled).toUpperCase(),
          cfg.b_tier_enabled === false ? "ok" : "bad");

    const broker = status.broker || {};
    if (broker.state === "READABLE") {
      badge($("badgeAuth"), "ALPACA AUTH", "OK", "ok");
      badge($("badgeBroker"), "BROKER", "READABLE", "ok");
    } else if (broker.auth_ok === null || broker.auth_ok === undefined) {
      badge($("badgeAuth"), "ALPACA AUTH", UNKNOWN, "warn");
      badge($("badgeBroker"), "BROKER", UNKNOWN, "warn");
    } else {
      badge($("badgeAuth"), "ALPACA AUTH",
            String(broker.error_type || "FAILED").toUpperCase(), "bad");
      badge($("badgeBroker"), "BROKER", UNKNOWN, "bad");
    }

    const proc = status.process || {};
    badge($("badgeProc"), "BOT",
          proc.running ? ("RUNNING pid=" + proc.pid) : "IDLE",
          proc.running ? "warn" : "neutral");

    $("strategyVersion").textContent = cfg.strategy_version || "";

    const launch = status.launch || {};
    const warn = $("gateWarning");
    if (launch.allowed === false && (launch.reasons || []).length) {
      warn.classList.remove("hidden");
      warn.textContent = "Paper run blocked: " + launch.reasons.join(" | ");
    } else {
      warn.classList.add("hidden");
    }
    launchAllowed = launch.allowed === true;
    setBusy(!!proc.running);
  }

  function renderAuth(result) {
    if (!result) { return; }
    if (result.ok) {
      badge($("badgeAuth"), "ALPACA AUTH", "OK", "ok");
      badge($("badgeBroker"), "BROKER",
            (result.account_status || "READABLE").toUpperCase(), "ok");
    } else {
      badge($("badgeAuth"), "ALPACA AUTH",
            String(result.error_type || "FAILED").toUpperCase(), "bad");
      // Never render a failed broker query as an empty/zero state.
      badge($("badgeBroker"), "BROKER", UNKNOWN, "bad");
    }
  }

  // ---- key/value rendering -------------------------------------------------
  const FAILURE_STATUSES = ["FAILED", "FAILED_BROKER_AUTH",
                            "FAILED_BROKER_STATE_UNKNOWN",
                            "CHILD_BROKER_AUTH_MISMATCH"];
  // Not failures, but never success either: no run has happened, or a run
  // happened whose broker summary could not be verified.
  const UNVERIFIED_STATUSES = ["NO_RUN", "INCOMPLETE_SUMMARY"];

  function statusClass(status) {
    const s = String(status || "").toUpperCase();
    if (FAILURE_STATUSES.indexOf(s) >= 0) { return "v-bad"; }
    if (s === "OK") { return "v-ok"; }
    if (s === "RUNNING") { return "v-warn"; }
    if (s === "INCOMPLETE_SUMMARY") { return "v-warn"; }
    if (s === "NO_RUN") { return "v-unknown"; }
    return "v-unknown";
  }

  function statusLabel(status) {
    const s = String(status || "").toUpperCase();
    // ASCII only: app.js is loaded as a separate file and must not depend on
    // the host honouring the document charset.
    if (s === "NO_RUN") { return "NO_RUN - no run yet"; }
    if (s === "INCOMPLETE_SUMMARY") {
      return "INCOMPLETE_SUMMARY - broker summary not observed";
    }
    return status;
  }

  function classFor(value) {
    const s = String(value);
    if (s === UNKNOWN || s.indexOf(UNKNOWN) === 0) { return "v-unknown"; }
    if (s === "false" || s === "FALSE" || s === "DISABLED" || s === "OK" ||
        s === "true_ok") { return "v-ok"; }
    if (s === "true" || s === "TRUE" || s === "ENABLED" || s === "FAILED") { return "v-bad"; }
    return "";
  }

  function renderKV(el, rows) {
    el.innerHTML = "";
    rows.forEach(function (row) {
      const dt = document.createElement("dt");
      dt.textContent = row[0];
      const dd = document.createElement("dd");
      const value = (row[1] === null || row[1] === undefined) ? UNKNOWN : row[1];
      dd.textContent = String(value);
      dd.className = row[2] || classFor(value);
      el.appendChild(dt);
      el.appendChild(dd);
    });
  }

  // A config-read failure must NEVER look like a valid empty configuration.
  // When the read failed, every symbol group reads UNKNOWN - never "none".
  function symbolsFor(cfg, group) {
    if (cfg.ok !== true) { return UNKNOWN; }
    const syms = cfg.symbols || {};
    const list = syms[group] || [];
    return list.length ? list.join(", ") : "none";
  }

  function renderConfig(cfg) {
    if (!cfg) { return; }
    const healthy = cfg.ok === true;
    const status = cfg.status || (healthy ? "OK" : UNKNOWN);

    const pill = $("configStatus");
    if (pill) {
      if (healthy) {
        pill.classList.add("hidden");
        pill.textContent = "";
      } else {
        pill.classList.remove("hidden");
        pill.textContent = "CONFIG: " + status;
      }
    }

    const rows = [
      ["config status", status, healthy ? "v-ok" : "v-bad"],
      ["trading mode", cfg.trading_mode, cfg.trading_mode === "paper" ? "v-ok" : "v-bad"],
      ["go_live", String(cfg.go_live), cfg.go_live === false ? "v-ok" : "v-bad"],
      ["B-tier enabled", String(cfg.b_tier_enabled),
        cfg.b_tier_enabled === false ? "v-ok" : "v-bad"],
      ["risk per trade", cfg.risk_per_trade],
      ["max portfolio slots", cfg.max_portfolio_slots],
      ["data source", cfg.data_source],
      ["pending age limit (h)", cfg.pending_age_limit_hours],
      ["trade symbols", symbolsFor(cfg, "trade")],
      ["watch symbols", symbolsFor(cfg, "watch")],
      ["disabled symbols", symbolsFor(cfg, "disabled")]
    ];
    if (!healthy && cfg.error) {
      rows.push(["config error", String(cfg.error), "v-bad"]);
    }
    renderKV($("config"), rows);

    configHealthy = healthy;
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

  function renderPaths(info) {
    if (!info) { return; }
    const box = $("gateWarning");
    if (info.ok === false && (info.problems || []).length) {
      box.classList.remove("hidden");
      box.textContent = "Launch blocked - path resolution failed: "
        + info.problems.join(" | ");
    }
    renderKV($("paths"), [
      ["frozen", String(info.frozen)],
      ["executable", info.executable_path],
      ["project root", info.project_root,
        info.project_root ? "v-ok" : "v-bad"],
      ["python interpreter", info.python_interpreter,
        info.python_interpreter ? "v-ok" : "v-bad"],
      ["bot script", info.bot_script, info.bot_script ? "v-ok" : "v-bad"],
      ["cwd", info.cwd, info.cwd ? "v-ok" : "v-bad"],
      ["alpaca key present", String(info.alpaca_key_present),
        info.alpaca_key_present ? "v-ok" : "v-bad"],
      ["alpaca secret present", String(info.alpaca_secret_present),
        info.alpaca_secret_present ? "v-ok" : "v-bad"]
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

  function renderSummary(s) {
    if (!s) { return; }
    const auth = (s.auth_errors || []).length;
    const brok = (s.broker_errors || []).length;
    renderKV($("summary"), [
      ["run start", s.started_at],
      ["run end", s.ended_at],
      ["exit code", s.exit_code === null || s.exit_code === undefined ? UNKNOWN : s.exit_code,
        // exit_code 0 alone is NOT success; a semantic failure paints it red.
        s.failed ? "v-bad"
                 : (s.exit_code === 0 ? "v-ok"
                    : (s.exit_code === null ? "v-unknown" : "v-bad"))],
      ["status", statusLabel(s.status), statusClass(s.status)],
      ["manually stopped", String(!!s.manually_stopped)],
      ["equity start", s.equity_start],
      ["equity end", s.equity_end],
      ["equity delta", s.equity_delta],
      ["parser warnings", (s.parser_warnings || []).join(", ") || "none",
        (s.parser_warnings || []).length ? "v-warn" : "v-ok"],
      ["orders submitted", s.orders_submitted],
      // The backend decides how a broker state may be rendered: only a
      // VERIFIED empty state is allowed to read "NONE".
      ["open positions", s.open_positions_display,
        s.positions_verified ? "v-ok" : "v-unknown"],
      ["open orders", s.open_orders_display,
        s.orders_verified ? "v-ok" : "v-unknown"],
      ["pending orders", Array.isArray(s.pending_orders)
        ? (s.pending_orders.join(", ") || "none") : s.pending_orders],
      ["closest symbol", s.closest_symbol],
      ["auth errors", auth, auth ? "v-bad" : "v-ok"],
      ["broker errors", brok, brok ? "v-bad" : "v-ok"],
      ["cached data used", String(!!s.cached_data_used)],
      ["run log", s.run_log || UNKNOWN],
      ["child cwd", s.cwd || UNKNOWN],
      ["alpaca key present", s.credentials
        ? String(s.credentials.alpaca_key_present) : UNKNOWN,
        (s.credentials && s.credentials.alpaca_key_present) ? "v-ok" : "v-bad"],
      ["alpaca secret present", s.credentials
        ? String(s.credentials.alpaca_secret_present) : UNKNOWN,
        (s.credentials && s.credentials.alpaca_secret_present) ? "v-ok" : "v-bad"]
    ]);
  }

  function renderVerifiers(summary) {
    const box = $("verifierBox");
    box.innerHTML = "";
    if (!summary || !summary.results) { return; }
    const head = document.createElement("div");
    head.innerHTML = "<span>verifiers</span><span>" + summary.passed +
      " passed / " + summary.failed + " failed</span>";
    box.appendChild(head);
    summary.results.forEach(function (r) {
      const row = document.createElement("div");
      row.innerHTML = "<span>" + r.name + "</span><span class='" +
        (r.ok ? "vp" : "vf") + "'>" + (r.ok ? "PASS" : "FAIL exit=" + r.exit_code) +
        "</span>";
      box.appendChild(row);
    });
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

  function appendLines(lines) {
    if (!lines || !lines.length) { return; }
    const el = $("console");
    const stick = $("autoScroll").checked;
    const frag = document.createDocumentFragment();
    lines.forEach(function (item) {
      const span = document.createElement("span");
      const cls = lineClass(item.text);
      if (cls) { span.className = cls; }
      span.textContent = item.text + "\n";
      frag.appendChild(span);
    });
    el.appendChild(frag);
    // Bounded DOM: mirror the Python-side cap.
    while (el.childNodes.length > 5000) { el.removeChild(el.firstChild); }
    $("consoleCount").textContent = el.childNodes.length + " lines";
    if (stick) { el.scrollTop = el.scrollHeight; }
  }

  // ---- busy state ----------------------------------------------------------
  function setBusy(running) {
    busy = running;
    ["btnAuth", "btnPytest", "btnVerify"].forEach(function (id) {
      $(id).disabled = running;
    });
    // Run requires BOTH "nothing running" AND a fully verified broker.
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
      renderHeader(status);
      // Configuration is re-rendered from the poll loop too, so a panel that
      // came up before the first successful config read cannot stay stale.
      maybeRenderConfig(status.config);
      renderSafety(status.safety);
      const summary = await a.get_last_run();
      renderSummary(summary);
    } catch (e) {
      setFooter("poll error: " + e);
    }
  }

  async function refreshAll() {
    const a = api();
    if (!a) { return; }
    setFooter("refreshing…");
    const status = await a.get_status();
    renderHeader(status);
    renderConfig(status.config);
    renderSafety(status.safety);
    renderPaths(status.paths);
    renderSummary(await a.get_last_run());
    setFooter("updated " + (status.server_time || ""));
  }

  // ---- actions -------------------------------------------------------------
  $("btnRun").addEventListener("click", async function () {
    const ok = await confirmDialog(
      "Start a paper run?",
      "This launches stock_bot_1h.py once in PAPER mode. No live order can be " +
      "placed: GO_LIVE stays False and B-tier stays disabled. Continue?");
    if (!ok) { return; }
    setFooter("starting paper run…");
    const res = await api().start_paper_run();
    if (!res.ok) {
      setFooter("refused: " + res.error_type + " — " + res.message +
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
    setFooter("testing Alpaca authentication (paper)…");
    const res = await api().test_authentication();
    renderAuth(res);
    await refreshAll();
    setFooter(res.ok
      ? ("broker verified — account " + res.account_status + ", equity " +
         res.equity + " (positions + orders readable)")
      : ("broker NOT verified — " + (res.error_type || "FAILED") +
         "; " + (res.failures || []).join("; ") + "; broker state UNKNOWN"));
  });

  $("btnPytest").addEventListener("click", async function () {
    setFooter("running pytest…");
    const res = await api().run_pytest();
    setFooter(res.ok ? "pytest running (pid " + res.pid + ")"
                     : ("pytest refused: " + res.message));
    if (res.ok) { setBusy(true); }
  });

  $("btnVerify").addEventListener("click", async function () {
    setFooter("running verifiers…");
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

  $("btnClear").addEventListener("click", async function () {
    await api().clear_output();
    $("console").innerHTML = "";
    $("consoleCount").textContent = "0 lines";
    setFooter("console cleared");
  });

  // ---- boot ----------------------------------------------------------------
  function boot() {
    refreshAll().then(function () {
      if (pollTimer) { clearInterval(pollTimer); }
      pollTimer = setInterval(poll, 750);
    }).catch(function (e) { setFooter("startup error: " + e); });
  }

  if (window.pywebview && window.pywebview.api) { boot(); }
  else { window.addEventListener("pywebviewready", boot); }
})();
