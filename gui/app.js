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

  // ---- analytics & live readiness -----------------------------------------
  // Every value below comes from the backend payload. No threshold, target or
  // verdict is computed, assumed or hardcoded here: READY is displayed only
  // when the authoritative report says so, and LIVE BLOCKED is the default.
  function fmtNum(value, digits) {
    if (value === null || value === undefined || isUnknown(value)) { return UNKNOWN; }
    const n = Number(value);
    if (!isFinite(n)) { return UNKNOWN; }
    return n.toFixed(digits);
  }

  function fmtMoney(value) {
    if (value === null || value === undefined || isUnknown(value)) { return UNKNOWN; }
    const n = Number(value);
    if (!isFinite(n)) { return UNKNOWN; }
    return (n > 0 ? "+$" : (n < 0 ? "-$" : "$")) + Math.abs(n).toFixed(2);
  }

  function fmtPct(value) {
    if (value === null || value === undefined || isUnknown(value)) { return UNKNOWN; }
    const n = Number(value);
    if (!isFinite(n)) { return UNKNOWN; }
    return (n * 100).toFixed(1) + "%";
  }

  function fmtAge(seconds) {
    if (seconds === null || seconds === undefined) { return UNKNOWN; }
    const n = Number(seconds);
    if (!isFinite(n)) { return UNKNOWN; }
    const h = Math.floor(n / 3600);
    const m = Math.floor((n % 3600) / 60);
    return h > 0 ? (h + "h " + m + "m old") : (m + "m old");
  }

  // Only a number that is genuinely absent renders UNKNOWN; an explicit 0 is a
  // real value and is shown as 0.
  function tileNum(id, value, digits, kind) {
    const text = fmtNum(value, digits);
    tile(id, text, text === UNKNOWN ? "unknown" : (kind || "ok"));
  }

  // ---- CURRENT STRATEGY (authoritative epoch scope) -----------------------
  // Every value comes from a.epoch. Canonical numbers are NEVER substituted:
  // when the backend cannot supply a usable epoch block the whole panel says
  // so, because presenting historical progress as current-strategy progress
  // is exactly the confusion this panel exists to prevent.
  //
  // NO_VALUE is a mathematically UNDEFINED metric at this sample size (JSON
  // null). It is deliberately distinct from UNKNOWN (could not be read) and
  // must never render as 0.
  // Written as an escape so this source file stays pure ASCII: the em dash is
  // then correct regardless of how any tool reads or serves the file.
  const NO_VALUE = "\u2014";

  function epochNum(value, digits) {
    if (value === null || value === undefined) { return NO_VALUE; }
    const n = Number(value);
    if (!isFinite(n)) { return NO_VALUE; }
    return n.toFixed(digits);
  }

  function epochPct(value) {
    if (value === null || value === undefined) { return NO_VALUE; }
    const n = Number(value);
    if (!isFinite(n)) { return NO_VALUE; }
    return (n * 100).toFixed(1) + "%";
  }

  function epochInt(value) {
    return typeof value === "number" && isFinite(value) ? String(value) : NO_VALUE;
  }

  function epochTile(id, text) {
    tile(id, text, text === NO_VALUE || text === UNKNOWN ? "unknown" : "ok");
  }

  function renderCurrentStrategy(a) {
    const body = $("epochBody");
    const unavailable = $("epochUnavailable");
    const scopePill = $("epochScopePill");
    const e = a.epoch;

    // ---- fail closed: no usable epoch block -> no numbers at all.
    if (!e) {
      body.classList.add("hidden");
      unavailable.classList.remove("hidden");
      unavailable.textContent = a.epoch_status === "MALFORMED"
        ? ("CURRENT STRATEGY READINESS UNKNOWN - the readiness report does not "
           + "carry a usable current-strategy block. Historical diagnostics "
           + "below describe PAST configurations and are not current progress.")
        : ("CURRENT STRATEGY READINESS DATA NOT YET GENERATED - run the "
           + "analysis to produce it. Historical diagnostics below describe "
           + "PAST configurations and are not current progress.");
      $("epochName").textContent = NO_VALUE;
      $("epochSince").textContent = NO_VALUE;
      scopePill.classList.remove("hidden");
      scopePill.className = "pill pill--alert";
      scopePill.textContent = a.epoch_status === "MALFORMED"
        ? "READINESS UNKNOWN" : "NOT GENERATED";
      renderStrategySafety(a);
      renderEpochWarnings(a);
      return;
    }

    body.classList.remove("hidden");
    unavailable.classList.add("hidden");
    scopePill.classList.add("hidden");
    scopePill.textContent = "";

    $("epochName").textContent = e.strategy_epoch_display
      || e.strategy_epoch_id || UNKNOWN;
    $("epochSince").textContent = e.strategy_epoch_since_utc
      ? ("active since " + e.strategy_epoch_since_utc) : UNKNOWN;

    // ---- verdict. LIVE BLOCKED is the safe default and stays visually calm
    // when READY: live remains intentionally blocked elsewhere.
    const box = $("epochVerdict");
    const note = $("epochVerdictNote");
    const st = String(a.status || UNKNOWN).toUpperCase();
    if (st === "MISSING" || st === "MALFORMED") {
      box.className = "verdict verdict--unavailable";
      box.querySelector(".verdict__label").textContent = "REPORT UNAVAILABLE";
      note.textContent = "no usable readiness report - treated as blocked";
    } else if (a.is_stale === true || st === "STALE") {
      box.className = "verdict verdict--stale";
      box.querySelector(".verdict__label").textContent = "REPORT STALE";
      note.textContent = "epoch values below are historical; re-run analysis to refresh";
    } else if (a.verdict === "READY_FOR_REVIEW") {
      box.className = "verdict verdict--review";
      box.querySelector(".verdict__label").textContent = "READY FOR REVIEW";
      note.textContent = "gates cleared - human review required; live is not enabled";
    } else if (a.verdict === "LIVE_BLOCKED") {
      box.className = "verdict verdict--blocked";
      box.querySelector(".verdict__label").textContent = "LIVE BLOCKED";
      note.textContent = "the readiness report blocks live trading";
    } else {
      box.className = "verdict verdict--blocked";
      box.querySelector(".verdict__label").textContent = "LIVE BLOCKED";
      note.textContent = "no usable verdict - treated as blocked";
    }

    // ---- progress toward the CURRENT strategy target
    const achieved = e.r_eligible_trades;
    const target = e.target_r_eligible_trades;
    const haveBoth = typeof achieved === "number" && typeof target === "number"
                     && target > 0;
    $("epochProgressLabel").textContent = "R-eligible trades: "
      + epochInt(achieved) + " / " + epochInt(target);
    $("epochProgressRemaining").textContent = "remaining: "
      + epochInt(e.remaining_r_eligible_trades);
    $("epochProgressBar").style.width = haveBoth
      ? Math.max(0, Math.min(100, (achieved / target) * 100)) + "%"
      : "0%";

    epochTile("tileEpochTrades",
              epochInt(e.trades) + " closed / " + epochInt(e.r_eligible_trades) + " R-eligible");
    epochTile("tileEpochA",
              epochInt(e.a_trades) + " / " + epochInt(e.a_r_eligible_trades));
    epochTile("tileEpochB",
              epochInt(e.b_trades) + " / " + epochInt(e.b_r_eligible_trades));
    epochTile("tileEpochUnknownRank", epochInt(e.unknown_rank_trades));
    epochTile("tileEpochExpectancy", epochNum(e.expectancy_r, 4));
    epochTile("tileEpochProfitFactor", epochNum(e.profit_factor, 4));
    epochTile("tileEpochWinRate", epochPct(e.win_rate));
    const ddp = epochNum(e.max_drawdown_pct, 2);
    epochTile("tileEpochMaxDdPct", ddp === NO_VALUE ? NO_VALUE : ddp + "%");
    // 0 here is a REAL value: the longest losing run in an empty sequence is
    // defined as zero by the backend, so it must not render as a placeholder.
    epochTile("tileEpochLossStreak", epochInt(e.max_consecutive_losses));

    renderStrategySafety(a);
    renderEpochWarnings(a);
  }

  // ---- paper / strategy safety summary. Config-derived, never hardcoded.
  function renderStrategySafety(a) {
    const s = a.strategy_summary || {};
    const yesNo = function (v, yes, no) {
      if (v === true) { return yes; }
      if (v === false) { return no; }
      return UNKNOWN;
    };
    const pct = function (v) {
      return typeof v === "number" && isFinite(v) ? v.toFixed(3) + "%" : UNKNOWN;
    };
    const mult = function (v) {
      return typeof v === "number" && isFinite(v) ? v + "x" : UNKNOWN;
    };
    const atr = function (v) {
      return typeof v === "number" && isFinite(v) ? v + " ATR" : UNKNOWN;
    };
    const mode = typeof s.mode === "string" ? s.mode.toUpperCase() : UNKNOWN;
    renderKV($("strategySafety"), [
      ["mode", mode, mode === "PAPER" ? "v-ok" : "v-bad"],
      ["GO_LIVE", yesNo(s.go_live, "TRUE", "OFF"),
        s.go_live === false ? "v-ok" : "v-bad"],
      ["B-tier execution", yesNo(s.b_tier_trade_enabled, "ENABLED", "DISABLED")],
      ["B-tier size multiplier", mult(s.b_tier_size_mult)],
      ["A effective risk", pct(s.a_effective_risk_pct)],
      ["B effective risk", pct(s.b_effective_risk_pct)],
      ["stop", atr(s.sl_atr_mult)],
      ["take profit", atr(s.tp_atr_mult)],
      ["strategy epoch", s.strategy_epoch_id || UNKNOWN],
      ["epoch activation UTC", s.strategy_epoch_since_utc || UNKNOWN]
    ]);
  }

  function renderEpochWarnings(a) {
    const el = $("epochWarnings");
    const items = (a.warnings || []).filter(function (w) {
      return String(w).indexOf("EPOCH") === 0
             || String(w).indexOf("CURRENT STRATEGY") >= 0
             || String(w).indexOf("predates the strategy epoch") >= 0;
    });
    if (items.length) {
      el.classList.remove("hidden");
      el.textContent = "Current-strategy warnings: " + items.join(" | ");
    } else {
      el.classList.add("hidden");
      el.textContent = "";
    }
  }

  function renderAnalytics(a) {
    if (!a) { return; }
    renderCurrentStrategy(a);

    // ---- verdict. LIVE BLOCKED is the safe default.
    const box = $("analyticsVerdict");
    const label = box.querySelector(".verdict__label");
    const note = $("analyticsVerdictNote");
    const status = String(a.status || UNKNOWN).toUpperCase();
    const verdict = String(a.verdict || UNKNOWN).toUpperCase();

    let text = "LIVE BLOCKED";
    let kind = "blocked";
    let noteText = "";
    if (status === "MISSING" || status === "MALFORMED") {
      text = "REPORT UNAVAILABLE";
      kind = "unavailable";
      noteText = "no usable readiness report - treated as blocked";
    } else if (a.is_stale === true || status === "STALE") {
      text = "REPORT STALE";
      kind = "stale";
      noteText = "values below are historical; re-run analysis to refresh";
    } else if (verdict === "READY_FOR_REVIEW") {
      text = "READY FOR HUMAN REVIEW";
      kind = "review";
      noteText = "gates cleared in the report - human review required; "
               + "this panel grants no live-trading capability";
    } else if (verdict === "LIVE_BLOCKED") {
      noteText = "the readiness report blocks live trading";
    } else {
      text = "REPORT UNAVAILABLE";
      kind = "unavailable";
      noteText = "the report states no recognisable verdict - treated as blocked";
    }
    label.textContent = text;
    note.textContent = noteText;
    box.className = "verdict verdict--" + kind;

    // ---- freshness marker
    const pill = $("analyticsFreshness");
    if (a.is_stale === true) {
      pill.classList.remove("hidden");
      pill.className = "pill pill--alert";
      pill.textContent = "STALE";
    } else if (a.is_stale === null || a.is_stale === undefined) {
      pill.classList.remove("hidden");
      pill.className = "pill pill--readonly";
      pill.textContent = "FRESHNESS UNKNOWN";
    } else {
      pill.classList.add("hidden");
      pill.textContent = "";
    }
    $("analyticsAge").textContent = fmtAge(a.age_seconds);

    // ---- trade progress. Target comes from the backend payload only.
    const achieved = a.r_eligible_trades;
    const target = a.target_trades;
    const haveBoth = typeof achieved === "number" && typeof target === "number"
                     && target > 0;
    // Explicitly labelled CANONICAL so it can never be mistaken for progress
    // toward the current strategy's target (that lives in the panel above).
    $("progressLabel").textContent = "canonical R-valid trades: "
      + (typeof achieved === "number" ? achieved : UNKNOWN)
      + " / " + (typeof target === "number" ? target : UNKNOWN);
    $("progressRemaining").textContent = "canonical remaining: "
      + (typeof a.remaining_trades === "number" ? a.remaining_trades : UNKNOWN);
    $("progressBar").style.width = haveBoth
      ? Math.max(0, Math.min(100, (achieved / target) * 100)) + "%"
      : "0%";

    // ---- headline metrics
    const pnl = fmtMoney(a.net_pnl);
    tile("tileNetPnl", pnl, pnl === UNKNOWN ? "unknown"
         : (Number(a.net_pnl) > 0 ? "ok" : (Number(a.net_pnl) < 0 ? "bad" : "ok")));
    tileNum("tileExpectancy", a.expectancy_r, 4,
            Number(a.expectancy_r) > 0 ? "ok" : "bad");
    tileNum("tileProfitFactor", a.profit_factor, 4,
            Number(a.profit_factor) >= 1 ? "ok" : "bad");
    const wr = fmtPct(a.win_rate);
    tile("tileWinRate", wr, wr === UNKNOWN ? "unknown" : "warn");
    const dd = fmtMoney(a.max_drawdown);
    tile("tileMaxDd", dd, dd === UNKNOWN ? "unknown" : "bad");
    const ddp = fmtNum(a.max_drawdown_pct, 2);
    tile("tileMaxDdPct", ddp === UNKNOWN ? UNKNOWN : ddp + "%",
         ddp === UNKNOWN ? "unknown" : "bad");

    // ---- meta rows, each paired with its authoritative target
    const rows = [
      ["report status", status, status === "OK" ? "v-ok" : "v-bad"],
      ["generated at", a.generated_at || UNKNOWN],
      ["report age", fmtAge(a.age_seconds)],
      ["stale after", typeof a.stale_after_hours === "number"
        ? a.stale_after_hours + "h" : UNKNOWN],
      ["authoritative scope", a.authoritative_scope || UNKNOWN],
      ["diagnostic scope", a.scope || UNKNOWN],
      ["canonical history trades", typeof a.trades === "number" ? a.trades : UNKNOWN],
      ["full history trades", typeof a.full_history_trades === "number"
        ? a.full_history_trades : UNKNOWN],
      ["excluded trades", typeof a.excluded_trades === "number"
        ? a.excluded_trades : UNKNOWN],
      ["wins / losses",
        (typeof a.wins === "number" ? a.wins : UNKNOWN) + " / "
        + (typeof a.losses === "number" ? a.losses : UNKNOWN)],
      ["target trades", typeof a.target_trades === "number"
        ? a.target_trades : UNKNOWN],
      ["target expectancy R", fmtNum(a.target_expectancy_r, 2)],
      ["target profit factor", fmtNum(a.target_profit_factor, 2)],
      ["max drawdown limit", fmtNum(a.target_max_drawdown_pct, 2) === UNKNOWN
        ? UNKNOWN : fmtNum(a.target_max_drawdown_pct, 2) + "%"],
      ["max consecutive losses", typeof a.max_consecutive_losses === "number"
        ? a.max_consecutive_losses : UNKNOWN],
      ["pnl / drawdown scope", a.net_pnl_scope || a.max_drawdown_scope || UNKNOWN]
    ];
    renderKV($("analyticsMeta"), rows);

    // ---- gates. An absent list must never read as "all passed".
    renderGateList($("failedGates"), $("gatesCount"), a.failed_gates,
                   a.failed_gates_available, "g-fail",
                   "no failed gates reported");
    renderGateList($("passedGates"), $("passedGatesCount"), a.passed_gates,
                   a.passed_gates_available, "",
                   "the report does not enumerate passed gates");

    const warn = $("analyticsWarnings");
    const warnings = a.warnings || [];
    if (warnings.length) {
      warn.classList.remove("hidden");
      warn.textContent = "Report warnings: " + warnings.join(" | ");
    } else {
      warn.classList.add("hidden");
      warn.textContent = "";
    }
  }

  function renderGateList(listEl, countEl, items, available, cls, emptyNote) {
    listEl.innerHTML = "";
    if (available !== true) {
      // Not reported. Say UNKNOWN - never imply everything passed.
      countEl.textContent = UNKNOWN;
      const li = document.createElement("li");
      li.className = "g-none";
      li.textContent = UNKNOWN + " - " + emptyNote;
      listEl.appendChild(li);
      return;
    }
    const list = items || [];
    countEl.textContent = String(list.length);
    if (!list.length) {
      const li = document.createElement("li");
      li.className = "g-none";
      li.textContent = emptyNote;
      listEl.appendChild(li);
      return;
    }
    const frag = document.createDocumentFragment();
    list.forEach(function (item) {
      const li = document.createElement("li");
      if (cls) { li.className = cls; }
      li.textContent = String(item);
      frag.appendChild(li);
    });
    listEl.appendChild(frag);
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
      // Local report read folded into the EXISTING poll cycle - no extra timer
      // and no change to the polling interval.
      renderAnalytics(await a.get_analytics_status());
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
    renderAnalytics(await a.get_analytics_status());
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

  // Re-reads the existing report files through the read-only API and nothing
  // else. It never runs analysis, tests, verifiers, the bot or the broker, and
  // it alters no file.
  $("btnRefreshAnalytics").addEventListener("click", async function () {
    setFooter("re-reading analytics reports...");
    const res = await api().get_analytics_status();
    renderAnalytics(res);
    setFooter("analytics reports re-read (" + String(res.status) + ")");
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
