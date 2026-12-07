(function () {
  "use strict";

  // ---------- DATA ----------

  // instance must match the `instance` label Prometheus actually attaches to
  // each series, not the scrape address. monitoring.nix's "node" job sets
  // labels.instance = <hostname> per static_config (see fleet-hosts.nix) —
  // it is not derived from __address__ — so these are plain hostnames, not
  // ip:port. Keying this on ip:port silently matched nothing and every host
  // fell into the "unavailable" branch below.
  var HOSTS = [
    { name: "mgmt", instance: "mgmt" },
    { name: "media", instance: "media" },
    { name: "hacktop", instance: "hacktop" },
    { name: "cloud1", instance: "cloud1" }
  ];

  var SERVICE_DATA = [
    {
      category: "Security",
      services: [
        { name: "AdGuard Home", desc: "DNS filtering for the LAN", href: "https://adguard.mgmt.lan", probe: "https://adguard.mgmt.lan" }
      ]
    },
    {
      category: "Observability",
      services: [
        { name: "Grafana", desc: "Metrics dashboards (Prometheus)", href: "https://grafana.mgmt.lan", probe: "https://grafana.mgmt.lan" },
        { name: "Kibana", desc: "Elastic: fleet logs + SIEM (shadow of Loki)", href: "https://kibana.mgmt.lan", probe: "https://kibana.mgmt.lan" },
        { name: "Logs (Discover)", desc: "Search fleet journals in Elastic", href: "https://kibana.mgmt.lan/app/discover", probe: "https://kibana.mgmt.lan" },
        { name: "Alertmanager", desc: "Fired alerts, silences, routing", href: "https://alerts.mgmt.lan", probe: "https://alerts.mgmt.lan" },
        { name: "ntfy", desc: "Push alerts — subscribe /homelab-alerts", href: "https://ntfy.mgmt.lan", probe: "https://ntfy.mgmt.lan" },
      ]
    },
    {
      category: "Infrastructure",
      services: [
        { name: "NetBox", desc: "IPAM & network documentation", href: "https://netbox.mgmt.lan", probe: "https://netbox.mgmt.lan" },
        { name: "Forgejo", desc: "Git hosting", href: "https://git.mgmt.lan", probe: "https://git.mgmt.lan" },
        { name: "Budget", desc: "Paycheck-aware expense planner", href: "https://budget.mgmt.lan", probe: "https://budget.mgmt.lan" },
        { name: "Root CA cert", desc: "Trust *.mgmt.lan on devices", href: "https://ca.mgmt.lan/root.crt", probe: "https://ca.mgmt.lan" },
        { name: "Nix cache pubkey", desc: "Binary cache at cache.mgmt.lan", href: "https://cache.mgmt.lan/pubkey", probe: "https://cache.mgmt.lan" }
      ]
    },
    {
      category: "Media",
      services: [
        { name: "Jellyfin", desc: "Media streaming", href: "http://192.168.1.189:8096" },
        { name: "Radarr", desc: "Movies", href: "http://192.168.1.189:7878" },
        { name: "Sonarr", desc: "TV shows", href: "http://192.168.1.189:8989" },
        { name: "Prowlarr", desc: "Indexer manager", href: "http://192.168.1.189:9696" },
        { name: "Bazarr", desc: "Subtitles", href: "http://192.168.1.189:6767" },
        { name: "NZBGet", desc: "Usenet downloader", href: "http://192.168.1.189:6789" },
        { name: "Kavita", desc: "Books, comics & manga", href: "http://192.168.1.189:5000" },
        { name: "Kapowarr", desc: "Comic/manga download manager", href: "https://kapowarr.mgmt.lan", probe: "https://kapowarr.mgmt.lan" },
        { name: "Newspaper", desc: "Morning e-ink RSS edition", href: "https://news.mgmt.lan", probe: "https://news.mgmt.lan" }
      ]
    },
  ];
  // Games used to be a tile here (one hard-coded pack). The Game servers
  // panel now shows every server on hacktop, its state and how to connect.

  // ---------- CLOCK ----------

  var clockEl = document.getElementById("clock");
  function tick() {
    clockEl.textContent = new Date().toLocaleTimeString([], {
      hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: true
    });
  }
  tick();
  setInterval(tick, 1000);

  // ---------- TABS ----------

  // The tab lives in the URL hash (#overview, #games, #media), so a reload or
  // a bookmark lands on the same tab. Panels that poll fast only do so while
  // their tab is showing.

  var TABS = ["overview", "games", "media"];
  var activeTab = "overview";
  var tabListeners = [];

  function onTabShown(fn) { tabListeners.push(fn); }

  function showTab() {
    var want = (location.hash || "").replace("#", "");
    activeTab = TABS.indexOf(want) >= 0 ? want : "overview";
    Array.prototype.forEach.call(document.querySelectorAll(".tab-panel"), function (el) {
      el.hidden = el.getAttribute("data-panel") !== activeTab;
    });
    Array.prototype.forEach.call(document.querySelectorAll(".tab"), function (el) {
      var on = el.getAttribute("data-tab") === activeTab;
      el.classList.toggle("active", on);
      el.setAttribute("aria-selected", on ? "true" : "false");
    });
    tabListeners.forEach(function (fn) { fn(activeTab); });
  }

  function tabVisible(name) {
    return activeTab === name && document.visibilityState === "visible";
  }

  window.addEventListener("hashchange", showTab);

  // ---------- COLOUR PICKER ----------
  // The <head> script applies the saved choice before paint; this wires the
  // top-bar buttons. Choice is per-browser (localStorage).

  function applyTheme(name) {
    if (name === "pink") document.documentElement.setAttribute("data-theme", "pink");
    else document.documentElement.removeAttribute("data-theme");
    Array.prototype.forEach.call(document.querySelectorAll(".theme-opt"), function (b) {
      b.setAttribute("aria-pressed", b.getAttribute("data-theme-opt") === (name === "pink" ? "pink" : "blue") ? "true" : "false");
    });
  }

  Array.prototype.forEach.call(document.querySelectorAll(".theme-opt"), function (b) {
    b.addEventListener("click", function () {
      var name = b.getAttribute("data-theme-opt");
      try { localStorage.setItem("theme", name); } catch (e) {}
      applyTheme(name);
    });
  });
  applyTheme(document.documentElement.getAttribute("data-theme") || "blue");

  // ---------- API HELPERS ----------

  var PROM_BASE = "/api/prometheus";
  var AM_BASE = "/api/alertmanager";

  function promQuery(q) {
    return fetch(PROM_BASE + "/api/v1/query?query=" + encodeURIComponent(q))
      .then(function (r) { return r.json(); })
      .then(function (d) { return d.status === "success" ? d.data.result : []; })
      .catch(function () { return []; });
  }

  function promQueryRange(q) {
    return fetch(PROM_BASE + "/api/v1/query?query=" + encodeURIComponent(q))
      .then(function (r) { return r.json(); })
      .then(function (d) { return d.status === "success" ? d.data.result : []; })
      .catch(function () { return []; });
  }

  function getAlerts() {
    return fetch(AM_BASE + "/api/v2/alerts?active=true&silenced=false&inhibited=false")
      .then(function (r) { return r.json(); })
      .catch(function () { return []; });
  }

  // ---------- FLEET HEALTH ----------

  var healthEl = document.getElementById("health-bars");

  function barColor(pct) {
    if (pct >= 85) return "red";
    if (pct >= 70) return "yellow";
    return "green";
  }

  function renderHealth(cpu, mem, disk) {
    healthEl.classList.remove("loading");
    var html = "";
    HOSTS.forEach(function (h) {
      var c = cpu[h.instance], m = mem[h.instance], d = disk[h.instance];
      html += '<div class="health-row">';
      html += '<span class="health-host">' + h.name + '</span>';
      html += '<div class="health-metrics">';

      if (c !== undefined && m !== undefined && d !== undefined) {
        html += metricHtml("CPU", c);
        html += metricHtml("MEM", m);
        html += metricHtml("DSK", d);
      } else {
        html += '<span class="health-unavailable">unavailable</span>';
      }

      html += '</div></div>';
    });
    healthEl.innerHTML = html;
  }

  function metricHtml(label, pct) {
    var color = barColor(pct);
    return '<div class="metric">' +
      '<span class="metric-label">' + label + '</span>' +
      '<div class="bar-container"><div class="bar-fill ' + color + '" style="width:' + pct + '%"></div></div>' +
      '<span class="metric-value">' + Math.round(pct) + '%</span>' +
      '</div>';
  }

  function fetchHealth() {
    var cpuQ = 'avg by(instance) (100 - (rate(node_cpu_seconds_total{mode="idle"}[5m]) * 100))';
    var memQ = '(1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes) * 100';
    var dskQ = '(1 - node_filesystem_avail_bytes{mountpoint="/"} / node_filesystem_size_bytes{mountpoint="/"}) * 100';

    Promise.all([promQuery(cpuQ), promQuery(memQ), promQuery(dskQ)]).then(function (results) {
      var cpu = {}, mem = {}, disk = {};
      results[0].forEach(function (r) { cpu[r.metric.instance] = parseFloat(r.value[1]); });
      results[1].forEach(function (r) { mem[r.metric.instance] = parseFloat(r.value[1]); });
      results[2].forEach(function (r) { disk[r.metric.instance] = parseFloat(r.value[1]); });
      renderHealth(cpu, mem, disk);
    });
  }

  // ---------- ALERTS ----------

  var alertsEl = document.getElementById("alerts-content");

  function renderAlerts(alerts) {
    alertsEl.classList.remove("loading");
    if (alerts.length === 0) {
      alertsEl.innerHTML = '<span class="alerts-clear">All clear</span>';
      return;
    }
    var html = '<span class="alerts-firing">' + alerts.length + ' firing</span>';
    alerts.forEach(function (a) {
      var host = a.labels.host || a.labels.instance || "";
      html += '<div class="alert-item"><span class="alert-name">' + a.labels.alertname + '</span>';
      if (host) html += '<span class="alert-host">' + host + '</span>';
      html += '</div>';
    });
    alertsEl.innerHTML = html;
  }

  function fetchAlerts() {
    getAlerts().then(function (alerts) { renderAlerts(alerts); });
  }

  // ---------- DOWNLOADS ----------

  // NZBGet's JSON-RPC, through two read-only exact-match proxies in
  // landing-page.nix (nginx adds the credentials). Release names come from
  // indexers, so everything rendered from them goes through esc().

  var NZB_BASE = "/api/nzbget";
  var MAX_DOWNLOAD_ROWS = 5;
  var downloadsEl = document.getElementById("downloads-content");

  function nzbCall(method) {
    return fetch(NZB_BASE + "/" + method)
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(function (d) { return d.result; });
  }

  function esc(s) {
    return String(s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function fmtSize(mb) {
    return mb >= 1024 ? (mb / 1024).toFixed(1) + " GB" : Math.round(mb) + " MB";
  }

  function fmtEta(sec) {
    if (!isFinite(sec) || sec <= 0) return "";
    var h = Math.floor(sec / 3600), m = Math.round((sec % 3600) / 60);
    return h > 0 ? h + "h " + m + "m" : m + "m";
  }

  // NZBGet group states, collapsed to what is worth showing.
  function stageLabel(status) {
    if (status === "DOWNLOADING" || status === "FETCHING") return "downloading";
    if (status === "QUEUED") return "queued";
    if (status === "PAUSED") return "paused";
    if (status.indexOf("PP_") === 0 || /PARS|VERIFY|REPAIR|RENAM|UNPACK|MOVING|SCRIPT/.test(status)) return "processing";
    return status.toLowerCase();
  }

  function renderDownloads(status, groups) {
    downloadsEl.classList.remove("loading");
    var rate = status.DownloadRate / 1048576;
    var left = status.RemainingSizeMB;
    var summary;
    if (status.DownloadPaused) {
      summary = '<span class="dl-state paused">Paused</span>';
    } else if (groups.length === 0) {
      summary = '<span class="alerts-clear">Idle</span>';
    } else {
      summary = '<span class="dl-state active">' + rate.toFixed(1) + ' MB/s</span>';
    }
    if (groups.length > 0) {
      summary += '<span class="dl-meta">' + groups.length + ' item' + (groups.length > 1 ? 's' : '') +
        ' · ' + fmtSize(left) + ' left';
      var eta = rate > 0 ? fmtEta(left / rate) : "";
      if (eta) summary += ' · ' + eta;
      summary += '</span>';
    }

    var html = '<div class="dl-summary">' + summary + '</div>';
    groups.slice(0, MAX_DOWNLOAD_ROWS).forEach(function (g) {
      var pct = g.FileSizeMB > 0 ? 100 * (g.FileSizeMB - g.RemainingSizeMB) / g.FileSizeMB : 0;
      var stage = stageLabel(g.Status);
      html += '<div class="dl-row">';
      html += '<span class="dl-name" title="' + esc(g.NZBName) + '">' + esc(g.NZBName) + '</span>';
      html += '<span class="dl-stage ' + stage + '">' + esc(g.Category || stage) + '</span>';
      html += '<div class="bar-container"><div class="bar-fill ' + (stage === "paused" ? "yellow" : "green") +
        '" style="width:' + pct.toFixed(1) + '%"></div></div>';
      html += '<span class="dl-size">' + Math.floor(pct) + '% of ' + fmtSize(g.FileSizeMB) + '</span>';
      html += '</div>';
    });
    if (groups.length > MAX_DOWNLOAD_ROWS) {
      html += '<div class="dl-more">+' + (groups.length - MAX_DOWNLOAD_ROWS) + ' more</div>';
    }
    downloadsEl.innerHTML = html;
  }

  function fetchDownloads() {
    Promise.all([nzbCall("status"), nzbCall("listgroups")])
      .then(function (r) { renderDownloads(r[0], r[1]); })
      .catch(function () {
        downloadsEl.classList.remove("loading");
        downloadsEl.innerHTML = '<span class="health-unavailable">NZBGet unavailable</span>';
      });
  }

  // ---------- GAME SERVERS ----------

  // hacktop's game-control daemon, proxied at /api/games/ (landing-page.nix).
  // A button runs the same <alias>-up / <alias>-down an operator would type,
  // so starting one server stops whichever other one is running, and
  // stopping one keeps it down across reboots.

  var GAMES_BASE = "/api/games";
  var gamesEl = document.getElementById("games-content");
  var gamesState = null;
  var gamesNotice = "";

  function gameStatus(s) {
    if (s.state === "active" && s.ready) return { key: "running", text: "Running" };
    if (s.state === "active" || s.state === "activating") return { key: "starting", text: "Starting…" };
    if (s.state === "deactivating") return { key: "starting", text: "Stopping…" };
    if (s.state === "failed") return { key: "failed", text: "Failed" };
    return { key: "stopped", text: "Stopped" };
  }

  function isUp(s) {
    return s.state === "active" || s.state === "activating";
  }

  function renderGames(st) {
    gamesEl.classList.remove("loading");
    var running = st.servers.filter(isUp);
    var html = '<div class="dl-summary">';
    if (st.busy) {
      html += '<span class="dl-state paused">Working: ' + esc(st.running_action) + '…</span>';
    } else if (running.length === 0) {
      html += '<span class="dl-meta">Nothing running</span>';
    } else {
      html += '<span class="dl-meta">' + running.map(function (s) { return esc(s.label); }).join(", ") + ' up</span>';
    }
    if (gamesNotice) html += '<span class="game-notice">' + esc(gamesNotice) + '</span>';
    html += '</div>';

    st.servers.forEach(function (s) {
      var g = gameStatus(s);
      var up = isUp(s);
      html += '<div class="game-row">';
      html += '<span class="game-dot ' + g.key + '"></span>';
      html += '<span class="game-name">' + esc(s.label) +
        '<span class="game-alias">' + esc(s.alias) + '</span></span>';
      html += '<span class="game-state ' + g.key + '">' + g.text + '</span>';
      html += '<span class="game-connect">' + (up ? esc(s.connect) : (s.autostart ? 'boots on restart' : '')) + '</span>';
      html += '<button class="game-btn ' + (up ? 'stop' : 'start') + '" data-alias="' + esc(s.alias) +
        '" data-action="' + (up ? 'down' : 'up') + '"' + (st.busy ? ' disabled' : '') + '>' +
        (up ? 'Stop' : 'Start') + '</button>';
      html += '</div>';
    });
    gamesEl.innerHTML = html;
  }

  function fetchGames() {
    fetch(GAMES_BASE + "/status", { cache: "no-store" })
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(function (st) { gamesState = st; renderGames(st); onGamesStatus(st); })
      .catch(function () {
        gamesEl.classList.remove("loading");
        gamesEl.innerHTML = '<span class="health-unavailable">hacktop game control unavailable</span>';
      });
  }

  gamesEl.addEventListener("click", function (e) {
    var btn = e.target.closest(".game-btn");
    if (!btn || btn.disabled || !gamesState) return;
    var alias = btn.getAttribute("data-alias");
    var action = btn.getAttribute("data-action");
    var target = gamesState.servers.filter(function (s) { return s.alias === alias; })[0];
    if (!target) return;

    var msg;
    if (action === "up") {
      // Every server here shares the box's RAM, so starting one stops the rest.
      var others = gamesState.servers.filter(function (s) { return s.alias !== alias && isUp(s); });
      msg = "Start " + target.label + "?";
      if (others.length) msg += "\n\nThis stops " + others.map(function (s) { return s.label; }).join(", ") + ".";
    } else {
      msg = "Stop " + target.label + "?\n\nIt stays down across reboots until started again.";
    }
    if (!window.confirm(msg)) return;

    btn.disabled = true;
    fetch(GAMES_BASE + "/" + action + "/" + encodeURIComponent(alias), {
      method: "POST",
      headers: { "X-Alcove-Action": "1" }
    })
      .then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (d) {
          gamesNotice = r.ok ? "" : (d.error || ("HTTP " + r.status));
        });
      })
      .catch(function () { gamesNotice = "request failed"; })
      .then(fetchGames);
  });

  // ---------- CONSOLE ----------

  // One server's console for its current run (or last run, if stopped), as
  // the journal on hacktop has it - the same lines `journalctl -fu <unit>`
  // shows. Input goes through mc-console on hacktop and runs as server admin;
  // Dragonwilds has no console input, so its view is read-only.

  var CONSOLE_POLL_MS = 2000;
  var CONSOLE_MAX_LINES = 3000;
  var consoleLogEl = document.getElementById("console-log");
  var consolePickerEl = document.getElementById("console-picker");
  var consoleMetaEl = document.getElementById("console-meta");
  var consoleFollowEl = document.getElementById("console-follow");
  var consoleFormEl = document.getElementById("console-form");
  var consoleInputEl = document.getElementById("console-input");
  var consoleNoticeEl = document.getElementById("console-notice");

  var con = {
    alias: null,     // server being shown
    pinned: false,   // true once someone picks a server by hand
    inv: null,       // systemd invocation = the session being shown
    cursor: null,    // journal position of the last line shown
    inFlight: false,
    history: [],
    histPos: 0
  };

  function serverByAlias(alias) {
    if (!gamesState) return null;
    return gamesState.servers.filter(function (s) { return s.alias === alias; })[0] || null;
  }

  // Unless someone chose a server, show the one that is up, or else the
  // Minecraft pack that is selected to run next.
  function defaultConsoleAlias(st) {
    var up = st.servers.filter(isUp)[0];
    if (up) return up.alias;
    var sel = st.servers.filter(function (s) { return s.kind === "minecraft" && s.selected; })[0];
    return (sel || st.servers[0] || {}).alias || null;
  }

  function selectConsole(alias, pinned) {
    if (pinned) con.pinned = true;
    if (alias === con.alias) return;
    con.alias = alias;
    con.inv = null;
    con.cursor = null;
    consoleLogEl.textContent = "";
    consoleNoticeEl.textContent = "";
    renderConsoleChrome();
    pollConsole();
  }

  function renderConsoleChrome() {
    if (!gamesState) return;
    var html = "";
    gamesState.servers.forEach(function (s) {
      var g = gameStatus(s);
      html += '<button type="button" class="console-pick' + (s.alias === con.alias ? ' active' : '') +
        '" data-alias="' + esc(s.alias) + '"><span class="game-dot ' + g.key + '"></span>' +
        esc(s.label) + '</button>';
    });
    consolePickerEl.innerHTML = html;

    var s = serverByAlias(con.alias);
    var canSend = !!(s && s.kind === "minecraft" && isUp(s));
    consoleInputEl.disabled = !canSend;
    consoleFormEl.querySelector("button").disabled = !canSend;
    consoleFormEl.hidden = !!(s && s.kind !== "minecraft");
    if (s && !canSend && s.kind === "minecraft") {
      consoleInputEl.placeholder = "server is not running";
    } else {
      consoleInputEl.placeholder = "command (runs as server admin)";
    }
    var meta = "";
    if (s) {
      meta = gameStatus(s).text;
      if (s.kind !== "minecraft") meta += " · read-only";
    }
    consoleMetaEl.textContent = meta;
  }

  consolePickerEl.addEventListener("click", function (e) {
    var b = e.target.closest(".console-pick");
    if (b) selectConsole(b.getAttribute("data-alias"), true);
  });

  function lineClass(l) {
    if (l.p <= 3 || /\b(ERROR|FATAL|SEVERE)\b/.test(l.m)) return "err";
    if (l.p === 4 || /\bWARN(ING)?\b/.test(l.m)) return "warn";
    return "";
  }

  function nearBottom() {
    return consoleLogEl.scrollHeight - consoleLogEl.scrollTop - consoleLogEl.clientHeight < 40;
  }

  function appendLines(lines, cls) {
    if (!lines.length) return;
    var stick = consoleFollowEl.checked && nearBottom();
    var frag = document.createDocumentFragment();
    lines.forEach(function (l) {
      var span = document.createElement("span");
      var c = cls || lineClass(l);
      if (c) span.className = c;
      if (l.t) span.title = new Date(l.t).toLocaleString();
      span.textContent = l.m + "\n";
      frag.appendChild(span);
    });
    consoleLogEl.appendChild(frag);
    while (consoleLogEl.childNodes.length > CONSOLE_MAX_LINES) {
      consoleLogEl.removeChild(consoleLogEl.firstChild);
    }
    if (stick) consoleLogEl.scrollTop = consoleLogEl.scrollHeight;
  }

  function pollConsole() {
    if (!con.alias || con.inFlight || !tabVisible("games")) return;
    var alias = con.alias;
    var q = (con.inv && con.cursor)
      ? "?inv=" + encodeURIComponent(con.inv) + "&after=" + encodeURIComponent(con.cursor)
      : "";
    con.inFlight = true;
    fetch(GAMES_BASE + "/console/" + encodeURIComponent(alias) + q, { cache: "no-store" })
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(function (d) {
        if (alias !== con.alias) return; // switched server mid-request
        if (d.reset) {
          // New session (the server restarted) or first load: start over.
          consoleLogEl.textContent = "";
          con.inv = d.invocation;
          if (!d.invocation) {
            appendLines([{ m: "No console output yet - this server has not run since the journal began." }], "dim");
          } else if (d.truncated || d.lines.length >= 1000) {
            appendLines([{ m: "… earlier lines of this session are in Kibana → Discover" }], "dim");
          }
          consoleLogEl.scrollTop = consoleLogEl.scrollHeight;
        } else if (d.truncated) {
          appendLines([{ m: "… lines skipped (output was faster than the page)" }], "dim");
        }
        con.cursor = d.cursor;
        var stickFirst = d.reset;
        appendLines(d.lines);
        if (stickFirst) consoleLogEl.scrollTop = consoleLogEl.scrollHeight;
      })
      .catch(function () {
        if (alias === con.alias) consoleNoticeEl.textContent = "console unavailable";
      })
      .then(function () { con.inFlight = false; });
  }

  consoleFormEl.addEventListener("submit", function (e) {
    e.preventDefault();
    var cmd = consoleInputEl.value.trim();
    var s = serverByAlias(con.alias);
    if (!cmd || !s) return;
    consoleNoticeEl.textContent = "";
    consoleInputEl.disabled = true;
    fetch(GAMES_BASE + "/console/" + encodeURIComponent(s.alias), {
      method: "POST",
      headers: { "X-Alcove-Action": "1", "Content-Type": "application/json" },
      body: JSON.stringify({ command: cmd })
    })
      .then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (d) {
          if (!r.ok) throw new Error(d.error || ("HTTP " + r.status));
          // Minecraft does not echo console input, so show what was sent.
          appendLines([{ m: "> " + d.sent, t: Date.now() }], "cmd");
          if (con.history[con.history.length - 1] !== cmd) con.history.push(cmd);
          con.histPos = con.history.length;
          consoleInputEl.value = "";
          setTimeout(pollConsole, 300);
        });
      })
      .catch(function (err) { consoleNoticeEl.textContent = err.message || "send failed"; })
      .then(function () { renderConsoleChrome(); consoleInputEl.focus(); });
  });

  // Up/down walks back through commands sent from this page.
  consoleInputEl.addEventListener("keydown", function (e) {
    if (e.key !== "ArrowUp" && e.key !== "ArrowDown") return;
    if (!con.history.length) return;
    e.preventDefault();
    con.histPos += e.key === "ArrowUp" ? -1 : 1;
    con.histPos = Math.max(0, Math.min(con.history.length, con.histPos));
    consoleInputEl.value = con.history[con.histPos] || "";
  });

  // Game status feeds the console: which server to show, and whether it can
  // take input right now.
  function onGamesStatus(st) {
    if (!con.pinned || !serverByAlias(con.alias)) {
      var want = defaultConsoleAlias(st);
      if (want !== con.alias) { selectConsole(want, false); return; }
    }
    renderConsoleChrome();
  }

  // ---------- UPTIME ----------

  var uptimeStatusEl = document.getElementById("uptime-status");
  var uptimeBarsEl = document.getElementById("uptime-bars");
  var slideoutOpen = false;

  // Build flat list of all services with their probe targets
  var allServices = [];
  SERVICE_DATA.forEach(function (cat) {
    cat.services.forEach(function (svc) {
      allServices.push({ name: svc.name, category: cat.category, probe: svc.probe || null });
    });
  });

  function toggleSlideout() {
    slideoutOpen = !slideoutOpen;
    var el = document.getElementById("uptime-slideout");
    var chev = document.getElementById("chevron");
    if (slideoutOpen) {
      el.classList.add("visible");
      chev.classList.add("open");
    } else {
      el.classList.remove("visible");
      chev.classList.remove("open");
    }
  }

  document.getElementById("uptime-summary").addEventListener("click", toggleSlideout);

  function uptimeColor(pct, isDown) {
    if (isDown) return "down";
    if (pct === null) return "healthy";
    if (pct < 95) return "degraded";
    return "healthy";
  }

  function renderUptime(probeStatus, probeUptime, activeAlertNames) {
    // Build lookup: probe target -> current status
    var statusMap = {};
    probeStatus.forEach(function (r) {
      var target = r.metric.instance;
      statusMap[target] = parseFloat(r.value[1]);
    });

    // Build lookup: probe target -> 30d uptime
    var uptimeMap = {};
    probeUptime.forEach(function (r) {
      var target = r.metric.instance;
      uptimeMap[target] = parseFloat(r.value[1]) * 100;
    });

    // Count issues
    var issueCount = 0;
    var rowsByCategory = {};

    allServices.forEach(function (svc) {
      var isDown = false;
      var pct = null;

      if (svc.probe && statusMap[svc.probe] !== undefined) {
        var current = statusMap[svc.probe];
        pct = uptimeMap[svc.probe] !== undefined ? uptimeMap[svc.probe] : null;
        if (current === 0) isDown = true;
      }

      // Check if any active alert mentions this service
      var hasAlert = false;
      activeAlertNames.forEach(function (aName) {
        if (svc.name.toLowerCase().indexOf(aName.toLowerCase()) !== -1 ||
            aName.toLowerCase().indexOf(svc.name.toLowerCase()) !== -1) {
          hasAlert = true;
        }
      });

      var hasIssue = isDown || hasAlert || (pct !== null && pct < 95);
      if (hasIssue) issueCount++;

      var color = uptimeColor(pct, isDown);

      if (!rowsByCategory[svc.category]) rowsByCategory[svc.category] = [];
      rowsByCategory[svc.category].push({
        name: svc.name,
        pct: pct,
        color: color,
        hasIssue: hasIssue,
        isDown: isDown
      });
    });

    // Summary line
    uptimeStatusEl.classList.remove("loading");
    if (issueCount === 0) {
      uptimeStatusEl.innerHTML = '<span class="alerts-clear">All services healthy</span>';
    } else {
      uptimeStatusEl.innerHTML = '<span class="alerts-firing">' + issueCount + ' service' + (issueCount > 1 ? 's' : '') + ' degraded</span>';
    }

    // Slideout content
    var html = "";
    SERVICE_DATA.forEach(function (cat) {
      var rows = rowsByCategory[cat.category];
      if (!rows) return;
      html += '<div class="uptime-category">';
      html += '<div class="uptime-category-title">' + cat.category + '</div>';
      rows.forEach(function (r) {
        html += '<div class="uptime-row">';
        html += '<span class="uptime-name' + (r.hasIssue ? ' has-issue' : '') + '">' + r.name + '</span>';
        html += '<span class="uptime-indicator ' + r.color + '"></span>';
        if (r.pct !== null) {
          var barColor = r.color === "down" ? "red" : r.color === "degraded" ? "yellow" : "green";
          html += '<div class="uptime-bar-container"><div class="uptime-bar-fill" style="width:' + r.pct + '%; background:var(--' + barColor + ')"></div></div>';
          html += '<span class="uptime-pct">' + r.pct.toFixed(1) + '%</span>';
        } else {
          html += '<span class="uptime-no-data">—</span>';
        }
        html += '</div>';
      });
      html += '</div>';
    });
    uptimeBarsEl.innerHTML = html;
  }

  function fetchUptime() {
    var statusQ = 'probe_success{job="blackbox-tls"}';
    var uptimeQ = 'avg_over_time(probe_success{job="blackbox-tls"}[30d]) * 100';

    Promise.all([promQuery(statusQ), promQuery(uptimeQ), getAlerts()]).then(function (results) {
      var alertNames = results[2].map(function (a) { return a.labels.alertname; });
      renderUptime(results[0], results[1], alertNames);
    });
  }

  // ---------- SERVICE TILES ----------

  function renderTiles(el, only) {
    var html = "";
    SERVICE_DATA.forEach(function (cat) {
      if (only && cat.category !== only) return;
      html += '<div class="tile-category">';
      html += '<div class="tile-category-title">' + cat.category + '</div>';
      html += '<div class="tiles-grid">';
      cat.services.forEach(function (svc) {
        html += '<a class="tile" href="' + svc.href + '">';
        html += '<span class="tile-name">' + svc.name + '</span>';
        html += '<span class="tile-desc">' + svc.desc + '</span>';
        html += '</a>';
      });
      html += '</div></div>';
    });
    el.innerHTML = html;
  }

  // ---------- INIT ----------

  renderTiles(document.getElementById("tiles-container"));
  renderTiles(document.getElementById("media-tiles"), "Media");
  fetchHealth();
  fetchAlerts();
  fetchUptime();
  fetchGames();

  // Refresh a panel the moment its tab is opened instead of on the next tick.
  onTabShown(function (tab) {
    if (tab === "media") fetchDownloads();
    if (tab === "games") { fetchGames(); pollConsole(); }
  });
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible") showTab();
  });
  showTab();

  // Game state stays live on every tab: Overview has no games panel, but the
  // console picker and a fresh Games tab both want current state.
  setInterval(fetchGames, 5000);
  setInterval(function () { if (tabVisible("media")) fetchDownloads(); }, 5000);
  setInterval(pollConsole, CONSOLE_POLL_MS);

  setInterval(function () {
    fetchHealth();
    fetchAlerts();
    fetchUptime();
  }, 30000);

})();
