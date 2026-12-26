(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  let currentCfg = null;
  let toastTimer = null;
  let sseSource = null;
  let fanTimer = null;
  let eventsWired = false;
  let selectedNetMode = "hotspot";

  function toast(msg) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.add("is-visible");
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("is-visible"), 2600);
  }

  function renderStatus(st) {
    if (!st) return;
    if (st.version && $("app-version")) {
      $("app-version").textContent = `v${st.version}`;
    }
    const dot = $("st-dot");
    dot.classList.toggle("is-live", st.state === "live");
    dot.classList.toggle("is-error", st.state === "error");

    const stateLabel =
      st.state === "live" ? "Live" :
      st.state === "connecting" ? "Connecting" :
      st.state === "error" ? "Error" : "Standby";
    $("st-state").textContent = stateLabel;

    const srcMap = { usb: "Fast USB", rtsp: "Wi-Fi RTSP", demo: "Demo", none: "Waiting" };
    $("st-source").textContent = srcMap[st.active_source] || st.active_source;
    $("st-viewers").textContent = String(st.viewer_count ?? 0);
    const temp = st.system_stats && st.system_stats.cpu_temp_c;
    $("st-temp").textContent = temp != null ? `${temp} °C` : "—";

    const errBanner = $("st-error-banner");
    if (errBanner) {
      if (st.last_error) {
        errBanner.textContent = st.last_error;
        errBanner.style.display = "block";
      } else {
        errBanner.textContent = "";
        errBanner.style.display = "none";
      }
    }
  }

  function setActiveButtons(containerId, dataAttr, value) {
    document.querySelectorAll(`#${containerId} .seg-btn`).forEach((btn) => {
      btn.classList.toggle("is-active", btn.dataset[dataAttr] === value);
    });
  }

  function populateForm(cfg) {
    currentCfg = cfg;
    const hs = cfg.hotspot || {};
    const net = cfg.network || {};
    const inp = cfg.input || {};
    const st = cfg.stream || {};
    const hdmi = cfg.hdmi || {};
    const ov = cfg.overlay || {};

    setActiveButtons("preset-buttons", "preset", st.preset || "friends");
    setActiveButtons("input-mode-buttons", "mode", inp.mode || "auto");
    setNetworkModeUi(net.mode || "hotspot");
    $("net-client-ssid").value = net.client_ssid || "";
    $("net-client-pass").value = "";
    $("net-client-pass").placeholder = net.client_password_set
      ? "Saved (leave blank to keep)"
      : "Leave empty for open Wi-Fi";
    $("net-fallback").checked = net.fallback_to_hotspot !== false;

    $("gathering-bitrate").value = st.gathering_bitrate_kbps ?? 2200;
    $("gathering-fps").value = st.gathering_fps ?? 30;
    $("gathering-height").value = String(st.gathering_height ?? 720);
    $("demo-mode").checked = Boolean(st.demo_mode);

    $("usb-bitrate").value = String(inp.usb_bitrate_mbps ?? 20);
    $("rtsp-url").value = inp.rtsp_url || "";
    $("usb-osd").checked = inp.usb_osd !== false;
    $("usb-screen-share").checked = Boolean(inp.usb_screen_share);

    $("hdmi-show-qr").checked = hdmi.show_qr !== false;
    $("hdmi-show-status").checked = hdmi.show_status_badge !== false;
    $("hdmi-qr-position").value = hdmi.qr_position || "bottom-right";
    $("hs-ssid").value = hs.ssid || "FPV-Live";
    $("hs-password").value = hs.password || "";
    $("hs-ip").value = hs.ip || "10.42.0.1";
    $("hs-band").value = hs.band || "2.4ghz";

    $("ov-enabled").checked = ov.enabled !== false;
    $("ov-pilot-name").value = ov.pilot_name || "";
    $("ov-subtitle").value = ov.subtitle || "";
    $("ov-accent").value = ov.accent_color || "#00e5ff";
    $("ov-logo-pos").value = ov.logo_position || "top-left";
    $("ov-logo-size").value = ov.logo_size_px ?? 96;
    $("ov-frame-style").value = ov.frame_style || "corners";
    $("ov-burn-in").checked = Boolean(ov.burn_in_rtsp);

    const lp = $("logo-preview");
    const rl = $("btn-remove-logo");
    if (ov.logo_filename) {
      lp.src = `/assets/${encodeURIComponent(ov.logo_filename)}`;
      lp.style.display = "block";
      rl.style.display = "inline-block";
    } else {
      lp.removeAttribute("src");
      lp.style.display = "none";
      rl.style.display = "none";
    }

    const fp = $("frame-preview");
    const rf = $("btn-remove-frame");
    if (ov.frame_filename) {
      fp.src = `/assets/${encodeURIComponent(ov.frame_filename)}`;
      fp.style.display = "block";
      rf.style.display = "inline-block";
    } else {
      fp.removeAttribute("src");
      fp.style.display = "none";
      rf.style.display = "none";
    }
  }

  function setNetworkModeUi(mode) {
    selectedNetMode = mode === "client" ? "client" : "hotspot";
    setActiveButtons("network-mode-buttons", "netmode", selectedNetMode);
    $("net-client-fields").style.display = selectedNetMode === "client" ? "grid" : "none";
  }

  async function refreshNetworkStatus() {
    try {
      const resp = await fetch("/api/network/status");
      if (!resp.ok) return;
      const st = await resp.json();
      const note = $("net-status-note");
      if (!st.nmcli_available) {
        note.textContent = `Live switching runs on Raspberry Pi 4B (current IP: ${st.ip || "—"}).`;
      } else if (st.connected_ssid) {
        note.textContent = `Connected to '${st.connected_ssid}' (${st.ip || "—"})`;
      } else {
        note.textContent = `Mode: ${st.configured_mode} (${st.ip || "—"})`;
      }
    } catch (_) {}
  }

  async function scanWifi() {
    const btn = $("btn-net-scan");
    btn.disabled = true;
    btn.textContent = "Scanning…";
    try {
      const resp = await fetch("/api/network/scan");
      if (resp.status === 401) {
        showLoginGate("Session expired — please sign in again.");
        return;
      }
      const data = await resp.json();
      const sel = $("net-scan-select");
      sel.innerHTML = "";
      if (!data.nmcli_available) {
        const opt = document.createElement("option");
        opt.value = "";
        opt.textContent = "Wi-Fi scan available on Raspberry Pi 4B";
        sel.appendChild(opt);
        toast("Wi-Fi scan runs on the Raspberry Pi 4B");
      } else if (!data.networks || data.networks.length === 0) {
        const opt = document.createElement("option");
        opt.value = "";
        opt.textContent = "No networks found";
        sel.appendChild(opt);
      } else {
        const placeholder = document.createElement("option");
        placeholder.value = "";
        placeholder.textContent = "Select a Wi-Fi network…";
        sel.appendChild(placeholder);
        data.networks.forEach((n) => {
          const opt = document.createElement("option");
          opt.value = n.ssid;
          opt.textContent = `${n.ssid} (${n.signal}% · ${n.security})`;
          sel.appendChild(opt);
        });
        toast(`Found ${data.networks.length} network(s)`);
      }
    } catch (err) {
      toast(`Scan failed: ${err.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = "Scan Nearby Wi-Fi";
    }
  }

  async function applyNetworkMode() {
    const payload = {
      hotspot: {
        ssid: $("hs-ssid").value,
        password: $("hs-password").value,
        ip: $("hs-ip").value,
        band: $("hs-band").value,
      },
      network: {
        mode: selectedNetMode,
        client_ssid: $("net-client-ssid").value,
        fallback_to_hotspot: $("net-fallback").checked,
      },
    };
    const newClientPw = $("net-client-pass").value;
    if (newClientPw) {
      payload.network.client_password = newClientPw;
    }
    try {
      const resp = await fetch("/api/network/apply", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (resp.status === 401) {
        showLoginGate("Session expired — please sign in again.");
        return;
      }
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || `HTTP ${resp.status}`);
      }
      const data = await resp.json();
      populateForm(data.config);
      toast(data.message || "Wi-Fi mode saved");
      refreshNetworkStatus();
    } catch (err) {
      toast(`Apply failed: ${err.message}`);
    }
  }

  // Exactly one of: "setup" (no admin password yet), "login", or "main".
  function showView(view) {
    $("admin-setup-gate").style.display = view === "setup" ? "grid" : "none";
    $("admin-login-gate").style.display = view === "login" ? "grid" : "none";
    $("admin-main").style.display = view === "main" ? "grid" : "none";
    $("btn-logout").style.display = view === "main" ? "inline-flex" : "none";
    $("btn-restart").style.display = view === "main" ? "inline-flex" : "none";
  }

  function showGateError(id, message) {
    const el = $(id);
    el.textContent = message || "";
    el.style.display = message ? "block" : "none";
  }

  function showLoginGate(message) {
    showView("login");
    showGateError("login-error", message);
    $("login-password").focus();
  }

  function passwordProblem(password, confirmation) {
    if (password.length < 8) return "Password must be at least 8 characters";
    if (password !== confirmation) return "Passwords do not match";
    return "";
  }

  function showUpdateResult(state, message, offerReload) {
    const el = $("update-result");
    el.hidden = false;
    el.classList.toggle("is-ok", state === "succeeded");
    el.classList.toggle("is-failed", state === "failed");
    $("update-result-text").textContent = message;
    $("btn-update-reload").hidden = !offerReload;
    $("btn-upload-update").disabled = state === "running";
  }

  async function loadLastUpdate() {
    const resp = await fetch("/api/system/update/status");
    if (!resp.ok) return;
    const st = await resp.json();
    if (st.state === "running") {
      await followUpdate("");
    } else if (st.state !== "none") {
      const when = new Date(st.time * 1000).toLocaleString();
      const label = st.state === "succeeded" ? "Last update succeeded" : "Last update failed";
      showUpdateResult(st.state, `${label} (${when}). ${st.message}`, false);
    }
  }

  // Polls until the update ends. The server restarts on the way, so failed requests are expected.
  async function followUpdate(updateId) {
    const url = `/api/system/update/status?id=${encodeURIComponent(updateId)}`;
    const deadline = Date.now() + 5 * 60 * 1000;
    showUpdateResult("running", "Installing the update. Keep the Pi powered on…", false);
    while (Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, 2000));
      let resp;
      let st;
      try {
        resp = await fetch(url, { signal: AbortSignal.timeout(5000) });
        st = await resp.json();
      } catch (_) {
        showUpdateResult("running", "The Pi is restarting FPVFeedShare…", false);
        continue;
      }
      if (resp.status === 401) {
        showUpdateResult("", "FPVFeedShare restarted. Reload and sign in to see the result.", true);
        return;
      }
      if (resp.status === 404) {
        showUpdateResult("", "FPVFeedShare restarted with a version that cannot report the result. Reload to check the version number.", true);
        return;
      }
      if (!resp.ok) continue;
      if (st.state === "succeeded") {
        showUpdateResult("succeeded", `Update succeeded. ${st.message} Reload the page and sign in again.`, true);
        return;
      }
      if (st.state === "failed") {
        showUpdateResult("failed", `Update failed. ${st.message}`, false);
        return;
      }
    }
    showUpdateResult("failed", "The Pi did not report a result within 5 minutes. Check that you are still on its Wi-Fi, then reload this page. If it does not load, restart the Pi.", true);
  }

  async function doSetup() {
    const new_password = $("setup-new").value;
    const problem = passwordProblem(new_password, $("setup-confirm").value);
    showGateError("setup-error", problem);
    if (problem) return;
    try {
      const resp = await fetch("/api/admin/setup", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ setup_code: $("setup-code").value, new_password }),
      });
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || `HTTP ${resp.status}`);
      }
      $("setup-code").value = "";
      $("setup-new").value = "";
      $("setup-confirm").value = "";
      await loadAdminDashboard();
      toast("Admin password saved");
    } catch (err) {
      showGateError("setup-error", err.message);
    }
  }

  function renderSshStatus(st) {
    $("ssh-panel").style.display = st.available ? "grid" : "none";
    $("ssh-status").textContent = st.password_set
      ? `Password login is on for user '${st.user}'. It is separate from the Wi-Fi and admin passwords.`
      : `Password login is off for user '${st.user}'. Set a password here only if you want to use SSH.`;
  }

  async function refreshSshStatus() {
    try {
      const resp = await fetch("/api/system/ssh");
      if (resp.ok) renderSshStatus(await resp.json());
    } catch (_) {}
  }

  async function refreshFanStatus() {
    try {
      const resp = await fetch("/api/system/fan");
      if (resp.ok) $("fan-status").textContent = (await resp.json()).message;
    } catch (_) {}
  }

  async function doFanTest() {
    const btn = $("btn-fan-test");
    btn.disabled = true;
    try {
      const resp = await fetch("/api/system/fan/test", { method: "POST" });
      if (resp.status === 401) {
        showLoginGate("Session expired — please sign in again.");
        return;
      }
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
      $("fan-status").textContent = "Testing the fan…";
      // A test can first have to find the case again.
      await new Promise((resolve) => setTimeout(resolve, 3000));
      await refreshFanStatus();
      await new Promise((resolve) => setTimeout(resolve, 8000));
      await refreshFanStatus();
    } catch (err) {
      toast(`Fan test failed: ${err.message}`);
    } finally {
      btn.disabled = false;
    }
  }

  async function doSetSshPassword() {
    const password = $("ssh-new").value;
    const problem = passwordProblem(password, $("ssh-confirm").value);
    if (problem) {
      toast(problem);
      return;
    }
    try {
      const resp = await fetch("/api/system/ssh", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password }),
      });
      if (resp.status === 401) {
        showLoginGate("Session expired — please sign in again.");
        return;
      }
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
      $("ssh-new").value = "";
      $("ssh-confirm").value = "";
      renderSshStatus(data);
      toast("SSH password saved");
    } catch (err) {
      toast(`SSH password not saved: ${err.message}`);
    }
  }

  async function savePatch(patch, message) {
    try {
      const resp = await fetch("/api/config", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
      });
      if (resp.status === 401) {
        showLoginGate("Session expired — please sign in again.");
        return;
      }
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || `HTTP ${resp.status}`);
      }
      const data = await resp.json();
      populateForm(data.config);
      toast(message || (data.ingest_restarted ? "Saved — restarting stream" : "Saved live"));
    } catch (err) {
      toast(`Save failed: ${err.message}`);
    }
  }

  function gatherPatch() {
    return {
      hotspot: {
        ssid: $("hs-ssid").value,
        password: $("hs-password").value,
        ip: $("hs-ip").value,
        band: $("hs-band").value,
      },
      input: {
        rtsp_url: $("rtsp-url").value,
        usb_bitrate_mbps: Number($("usb-bitrate").value),
        usb_osd: $("usb-osd").checked,
        usb_screen_share: $("usb-screen-share").checked,
      },
      stream: {
        gathering_bitrate_kbps: Number($("gathering-bitrate").value),
        gathering_fps: Number($("gathering-fps").value),
        gathering_height: Number($("gathering-height").value),
        demo_mode: $("demo-mode").checked,
      },
      hdmi: {
        show_qr: $("hdmi-show-qr").checked,
        show_status_badge: $("hdmi-show-status").checked,
        qr_position: $("hdmi-qr-position").value,
      },
      overlay: {
        enabled: $("ov-enabled").checked,
        pilot_name: $("ov-pilot-name").value,
        subtitle: $("ov-subtitle").value,
        accent_color: $("ov-accent").value,
        logo_position: $("ov-logo-pos").value,
        logo_size_px: Number($("ov-logo-size").value),
        frame_style: $("ov-frame-style").value,
        burn_in_rtsp: $("ov-burn-in").checked,
      },
    };
  }

  async function uploadAsset(kind, file) {
    if (!file) return;
    const fd = new FormData();
    fd.append("file", file);
    try {
      const resp = await fetch(`/api/assets/${kind}`, { method: "POST", body: fd });
      if (resp.status === 401) {
        showLoginGate("Session expired — please sign in again.");
        return;
      }
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || `HTTP ${resp.status}`);
      }
      const data = await resp.json();
      populateForm(data.config);
      toast(`${kind === "logo" ? "Logo" : "Frame"} uploaded`);
    } catch (err) {
      toast(`Upload failed: ${err.message}`);
    }
  }

  async function deleteAsset(kind) {
    try {
      const resp = await fetch(`/api/assets/${kind}`, { method: "DELETE" });
      if (resp.status === 401) {
        showLoginGate("Session expired — please sign in again.");
        return;
      }
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || `HTTP ${resp.status}`);
      }
      const data = await resp.json();
      populateForm(data.config);
      toast(`${kind === "logo" ? "Logo" : "Frame"} removed`);
    } catch (err) {
      toast(`Remove failed: ${err.message}`);
    }
  }

  async function doLogin() {
    const pw = $("login-password").value;
    const errEl = $("login-error");
    errEl.style.display = "none";
    try {
      const resp = await fetch("/api/admin/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password: pw }),
      });
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        errEl.textContent = err.detail || "Incorrect password";
        errEl.style.display = "block";
        return;
      }
      $("login-password").value = "";
      await loadAdminDashboard();
    } catch (err) {
      errEl.textContent = `Login failed: ${err.message}`;
      errEl.style.display = "block";
    }
  }

  async function doLogout() {
    await fetch("/api/admin/logout", { method: "POST" });
    if (sseSource) {
      sseSource.close();
      sseSource = null;
    }
    showLoginGate("");
  }

  async function doSetPassword() {
    const current_password = $("pw-current").value;
    const new_password = $("pw-new").value;
    const problem = passwordProblem(new_password, $("pw-confirm").value);
    if (problem) {
      toast(problem);
      return;
    }
    try {
      const resp = await fetch("/api/admin/password", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ current_password, new_password }),
      });
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || `HTTP ${resp.status}`);
      }
      $("pw-current").value = "";
      $("pw-new").value = "";
      $("pw-confirm").value = "";
      toast("Admin password saved");
    } catch (err) {
      toast(`Password update failed: ${err.message}`);
    }
  }

  function wireEvents() {
    if (eventsWired) return;
    eventsWired = true;

    $("btn-login").addEventListener("click", doLogin);
    $("login-password").addEventListener("keydown", (e) => {
      if (e.key === "Enter") doLogin();
    });
    $("btn-logout").addEventListener("click", doLogout);
    $("btn-pw-save").addEventListener("click", doSetPassword);
    $("btn-setup").addEventListener("click", doSetup);
    $("setup-confirm").addEventListener("keydown", (e) => {
      if (e.key === "Enter") doSetup();
    });
    $("btn-ssh-save").addEventListener("click", doSetSshPassword);
    $("btn-fan-test").addEventListener("click", doFanTest);

    async function doSystemPower(action) {
      const label = action === "shutdown" ? "shut down" : "reboot";
      if (!window.confirm(`Are you sure you want to ${label} the Raspberry Pi 4B?`)) return;
      try {
        const resp = await fetch("/api/system/power", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action }),
        });
        if (resp.status === 401) {
          showLoginGate("Session expired — please sign in again.");
          return;
        }
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
        toast(data.message || `Pi ${label} requested`);
      } catch (err) {
        toast(`Power command failed: ${err.message}`);
      }
    }
    $("btn-sys-reboot").addEventListener("click", () => doSystemPower("reboot"));
    $("btn-sys-shutdown").addEventListener("click", () => doSystemPower("shutdown"));

    $("btn-update-reload").addEventListener("click", () => window.location.reload());
    $("btn-upload-update").addEventListener("click", () => $("update-file").click());
    $("update-file").addEventListener("change", async (e) => {
      const file = e.target.files[0];
      e.target.value = "";
      if (!file) return;
      const fd = new FormData();
      fd.append("file", file);
      showUpdateResult("running", "Uploading the update…", false);
      try {
        const resp = await fetch("/api/system/update/upload", { method: "POST", body: fd });
        if (resp.status === 401) {
          showLoginGate("Session expired — please sign in again.");
          return;
        }
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
        if (data.applied_live) await followUpdate(data.update_id);
        else showUpdateResult("", data.message, false);
      } catch (err) {
        showUpdateResult("failed", `Update failed. ${err.message}`, false);
      }
    });

    document.querySelectorAll("#network-mode-buttons .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => setNetworkModeUi(btn.dataset.netmode));
    });
    $("btn-net-scan").addEventListener("click", scanWifi);
    $("net-scan-select").addEventListener("change", (e) => {
      if (e.target.value) $("net-client-ssid").value = e.target.value;
    });
    $("btn-net-apply").addEventListener("click", applyNetworkMode);

    document.querySelectorAll("#preset-buttons .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        savePatch({ stream: { preset: btn.dataset.preset } }, `Switched to ${btn.dataset.preset === "friends" ? "Friends HQ" : "Gathering (10+)"}`);
      });
    });

    document.querySelectorAll("#input-mode-buttons .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        savePatch({ input: { mode: btn.dataset.mode } }, `Input mode: ${btn.dataset.mode.toUpperCase()}`);
      });
    });

    $("btn-save").addEventListener("click", () => savePatch(gatherPatch()));
    $("hdmi-show-qr").addEventListener("change", () => savePatch({ hdmi: { show_qr: $("hdmi-show-qr").checked } }));
    $("ov-enabled").addEventListener("change", () => savePatch({ overlay: { enabled: $("ov-enabled").checked } }));
    $("demo-mode").addEventListener("change", () => savePatch({ stream: { demo_mode: $("demo-mode").checked } }));

    $("btn-restart").addEventListener("click", async () => {
      const resp = await fetch("/api/restart", { method: "POST" });
      if (resp.status === 401) {
        showLoginGate("Session expired — please sign in again.");
        return;
      }
      toast("Restarting stream…");
    });

    $("btn-upload-logo").addEventListener("click", () => $("logo-file").click());
    $("logo-file").addEventListener("change", (e) => {
      uploadAsset("logo", e.target.files[0]);
      e.target.value = "";
    });
    $("btn-remove-logo").addEventListener("click", () => deleteAsset("logo"));

    $("btn-upload-frame").addEventListener("click", () => $("frame-file").click());
    $("frame-file").addEventListener("change", (e) => {
      uploadAsset("frame", e.target.files[0]);
      e.target.value = "";
    });
    $("btn-remove-frame").addEventListener("click", () => deleteAsset("frame"));
  }

  async function loadAdminDashboard() {
    showView("main");
    const cfg = await (await fetch("/api/config")).json();
    populateForm(cfg);
    const st = await (await fetch("/api/status")).json();
    refreshFanStatus();
    if (fanTimer) clearInterval(fanTimer);
    fanTimer = setInterval(refreshFanStatus, 10000);
    renderStatus(st);
    refreshNetworkStatus();
    refreshSshStatus();
    loadLastUpdate().catch((err) => console.warn("Could not load the last update result:", err));

    if (sseSource) sseSource.close();
    sseSource = new EventSource("/api/events");
    sseSource.addEventListener("status", (e) => {
      try { renderStatus(JSON.parse(e.data)); } catch (_) {}
    });
  }

  async function init() {
    wireEvents();
    const auth = await (await fetch("/api/admin/auth")).json();
    if (!auth.password_set) {
      showView("setup");
      return;
    }
    if (!auth.authenticated) {
      showLoginGate("");
      return;
    }
    await loadAdminDashboard();
  }

  init();
})();
