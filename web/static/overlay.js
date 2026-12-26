/**
 * Live SSE subscriber that updates custom graphics overlay, HDMI QR HUD,
 * standby screen text, and status badge in real time without dropping video.
 */
(function (global) {
  "use strict";

  const POS_CLASSES = ["pos-top-left", "pos-top-right", "pos-bottom-left", "pos-bottom-right"];

  function setCornerClass(el, position) {
    if (!el) return;
    POS_CLASSES.forEach((c) => el.classList.remove(c));
    el.classList.add(`pos-${position || "top-left"}`);
  }

  function viewerBaseUrl(hs) {
    const port = hs.viewer_port && hs.viewer_port !== 80 ? `:${hs.viewer_port}` : "";
    return `http://${hs.effective_ip || hs.ip || "10.42.0.1"}${port}`;
  }

  // Until the owner sets an admin password, the Pi's own screen shows the setup code in place of
  // the guest QR codes. The server refuses the code to every other device.
  async function applySetupHud(cfg) {
    const hud = document.getElementById("setup-hud");
    if (!hud) return;
    const needed = !(cfg.admin && cfg.admin.password_set);
    hud.dataset.needed = needed ? "1" : "0";
    if (!needed) {
      hud.classList.add("is-hidden");
      document.getElementById("setup-code").textContent = "";
      return;
    }
    let code = "";
    try {
      const resp = await fetch("/api/admin/setup-code");
      if (resp.ok) code = (await resp.json()).setup_code;
    } catch (_) {}
    if (!code || hud.dataset.needed !== "1") return;

    const net = cfg.network || {};
    document.getElementById("setup-wifi").textContent = !net.show_wifi_qr
      ? "Use the same Wi-Fi network as the Pi"
      : net.active_wifi_password
        ? `Join Wi-Fi ${net.active_wifi_ssid} · ${net.active_wifi_password}`
        : `Join Wi-Fi ${net.active_wifi_ssid}`;
    document.getElementById("setup-url").textContent = `${viewerBaseUrl(cfg.hotspot || {})}/admin`;
    document.getElementById("setup-code").textContent = code;
    setCornerClass(hud, (cfg.hdmi || {}).qr_position || "bottom-right");
    hud.classList.remove("is-hidden");
  }

  function applyConfig(cfg, isHdmi) {
    if (!cfg) return;
    const ov = cfg.overlay || {};
    const hs = cfg.hotspot || {};
    const hdmi = cfg.hdmi || {};

    document.documentElement.style.setProperty("--accent", ov.accent_color || "#00e5ff");

    const overlayLayer = document.getElementById("overlay-layer");
    if (overlayLayer) {
      overlayLayer.classList.toggle("is-hidden", !ov.enabled);
    }

    const frameLayer = document.getElementById("frame-layer");
    if (frameLayer) {
      frameLayer.className = `frame-layer frame-${ov.frame_style || "none"}`;
      const customFrame = document.getElementById("custom-frame-img");
      if (customFrame) {
        if (ov.frame_style === "custom" && ov.frame_filename) {
          customFrame.src = `/assets/${encodeURIComponent(ov.frame_filename)}`;
        } else {
          customFrame.removeAttribute("src");
        }
      }
    }

    const badge = document.getElementById("brand-badge");
    if (badge) {
      setCornerClass(badge, ov.logo_position || "top-left");
      const logoImg = document.getElementById("brand-logo");
      if (logoImg) {
        if (ov.logo_filename) {
          logoImg.src = `/assets/${encodeURIComponent(ov.logo_filename)}`;
          logoImg.style.width = `${ov.logo_size_px || 96}px`;
          logoImg.classList.add("has-src");
        } else {
          logoImg.removeAttribute("src");
          logoImg.classList.remove("has-src");
        }
      }
      const nameEl = document.getElementById("brand-name");
      const subEl = document.getElementById("brand-subtitle");
      if (nameEl) nameEl.textContent = ov.pilot_name || "";
      if (subEl) subEl.textContent = ov.subtitle || "";
      const hasContent = Boolean(ov.logo_filename || ov.pilot_name || ov.subtitle);
      badge.style.display = hasContent ? "inline-flex" : "none";
    }

    const statusPill = document.getElementById("status-pill");
    if (statusPill) {
      if (isHdmi && hdmi.show_status_badge === false) {
        statusPill.style.display = "none";
      } else {
        statusPill.style.display = "inline-flex";
        const conflict = (ov.logo_position || "top-left") === "top-right";
        statusPill.classList.toggle("shift-left", conflict && (ov.logo_position !== "top-left"));
      }
    }

    if (isHdmi) {
      applySetupHud(cfg);
      const qrHud = document.getElementById("qr-hud");
      if (!qrHud) return;
      const qrAllowed = Boolean(hdmi.show_qr && hs.qr_ready && cfg.admin && cfg.admin.password_set);
      qrHud.dataset.allowed = qrAllowed ? "1" : "0";
      if (!qrAllowed) {
        qrHud.classList.add("is-hidden");
        return;
      }

      setCornerClass(qrHud, hdmi.qr_position || "bottom-right");
      const net = cfg.network || {};
      const showWifiQr = Boolean(net.show_wifi_qr);
      const wifiCard = document.getElementById("qr-wifi-card");
      const viewerStep = document.getElementById("qr-viewer-step");
      if (wifiCard) {
        wifiCard.style.display = showWifiQr ? "flex" : "none";
      }
      if (viewerStep) {
        viewerStep.textContent = showWifiQr ? "2. Watch Live" : "Scan to Watch";
      }

      const wifiSsid = net.active_wifi_ssid || hs.ssid || "FPV-Live";
      const wifiPass = net.active_wifi_password !== undefined ? net.active_wifi_password : (hs.password || "");
      const ssidEl = document.getElementById("qr-ssid-meta");
      if (ssidEl) {
        ssidEl.textContent = showWifiQr ? (wifiPass ? `${wifiSsid} · ${wifiPass}` : wifiSsid) : "";
      }
      const urlEl = document.getElementById("qr-url-meta");
      const targetIp = hs.effective_ip || hs.ip || "10.42.0.1";
      if (urlEl) {
        urlEl.textContent = viewerBaseUrl(hs);
      }
      const wifiImg = document.getElementById("qr-wifi-img");
      const viewerImg = document.getElementById("qr-viewer-img");
      const stamp = encodeURIComponent(`${showWifiQr ? 1 : 0}|${wifiSsid}|${wifiPass}|${targetIp}|${hs.viewer_port}`);

      const revealIfReady = () => {
        const wifiOk = !showWifiQr || (wifiImg && wifiImg.complete && wifiImg.naturalWidth > 0);
        const viewerOk = Boolean(viewerImg && viewerImg.complete && viewerImg.naturalWidth > 0);
        if (qrHud.dataset.allowed === "1" && qrHud.dataset.stamp === stamp && wifiOk && viewerOk) {
          qrHud.classList.remove("is-hidden");
        }
      };

      if (qrHud.dataset.stamp !== stamp) {
        qrHud.dataset.stamp = stamp;
        qrHud.classList.add("is-hidden");
        if (wifiImg) {
          if (showWifiQr) {
            wifiImg.onload = revealIfReady;
            wifiImg.onerror = () => qrHud.classList.add("is-hidden");
            wifiImg.src = `/api/qr/wifi.svg?t=${stamp}`;
          } else {
            wifiImg.onload = null;
            wifiImg.onerror = null;
            wifiImg.removeAttribute("src");
          }
        }
        if (viewerImg) {
          viewerImg.onload = revealIfReady;
          viewerImg.onerror = () => qrHud.classList.add("is-hidden");
          viewerImg.src = `/api/qr/viewer.svg?t=${stamp}`;
        }
        revealIfReady();
      } else {
        revealIfReady();
      }
    }
  }

  function applyStatus(status) {
    if (!status) return;
    const dot = document.getElementById("status-dot");
    const text = document.getElementById("status-text");
    const standbyTitle = document.getElementById("standby-title");
    const standbyMsg = document.getElementById("standby-msg");

    if (dot) {
      dot.classList.toggle("is-live", status.state === "live");
      dot.classList.toggle("is-error", status.state === "error");
    }
    if (text) {
      if (status.state === "live") {
        const src = status.active_source === "usb" ? "USB" : status.active_source === "rtsp" ? "Wi-Fi RTSP" : "Demo";
        const viewers = status.viewer_count ? ` · ${status.viewer_count} watching` : "";
        text.textContent = `LIVE · ${src}${viewers}`;
      } else if (status.state === "connecting") {
        text.textContent = "CONNECTING…";
      } else if (status.state === "error") {
        text.textContent = "ERROR";
      } else {
        text.textContent = "STANDBY";
      }
    }
    if (standbyTitle) {
      standbyTitle.textContent =
        status.state === "connecting" ? "Connecting to Goggles…" :
        status.state === "error" ? "Signal Interrupted" :
        "Waiting for FPV Feed";
    }
    if (standbyMsg) {
      const base = status.source_detail || "Power on DJI Goggles 2 (USB cable or Wi-Fi RTSP).";
      standbyMsg.textContent = status.last_error ? `${base} — ${status.last_error}` : base;
    }
  }

  // Just after the feed starts, or on weak Wi-Fi, the HLS stream can take a while to load.
  const HLS_LOAD_TIMEOUT_MS = 20000;
  // How long iOS gets to open fullscreen once asked. It can ignore the request without an error.
  const FS_OPEN_TIMEOUT_MS = 2000;

  /**
   * iPhone native fullscreen. The tap opens the live WebRTC video itself: WebKit only
   * reliably allows fullscreen inside the tap, and this needs no second stream.
   *
   * If that is refused, HLS loads in its own hidden <video> while the live stream keeps
   * playing. WebRTC only stops once HLS fullscreen has really opened, so any failure
   * leaves the viewer on the normal stream.
   */
  function initIosNativeFullscreen(btn, liveVideo, player) {
    const label = btn.textContent;
    const hlsVideo = document.createElement("video");
    hlsVideo.id = "ios-native-video";
    hlsVideo.muted = true;
    hlsVideo.playsInline = true;
    hlsVideo.setAttribute("aria-hidden", "true");
    liveVideo.after(hlsVideo);

    // idle -> opening-live -> idle (WebRTC is untouched while the live video is fullscreen)
    // idle -> loading -> [ready: needs another tap ->] active (WebRTC stopped) -> idle
    let state = "idle";
    let liveRefused = false;
    let timer = null;
    let labelTimer = null;

    const setTimer = (fn, ms) => {
      clearTimeout(timer);
      timer = setTimeout(fn, ms);
    };

    const enterFullscreen = (video) => {
      try {
        video.webkitEnterFullscreen();
        return true;
      } catch (_) {
        return false;
      }
    };

    const finish = (message = "") => {
      const previous = state;
      state = "idle";
      clearTimeout(timer);
      btn.textContent = message || label;
      if (message) {
        labelTimer = setTimeout(() => { btn.textContent = label; }, 4000);
      }
      if (previous === "opening-live") return;
      if (hlsVideo.webkitDisplayingFullscreen) {
        try { hlsVideo.webkitExitFullscreen(); } catch (_) {}
      }
      hlsVideo.pause();
      hlsVideo.removeAttribute("src");
      hlsVideo.load();
      if (previous === "active") player.start();
    };

    // ---- Live video

    const openLive = () => {
      if (liveRefused || !liveVideo.srcObject || !liveVideo.videoWidth) return false;
      if (!enterFullscreen(liveVideo)) return false;
      state = "opening-live";
      setTimer(() => {
        if (!liveVideo.webkitDisplayingFullscreen) {
          // Ignored without an error. HLS needs a tap of its own to be allowed to open.
          liveRefused = true;
          finish("Tap again");
        } else {
          finish();
        }
      }, FS_OPEN_TIMEOUT_MS);
      return true;
    };

    liveVideo.addEventListener("webkitbeginfullscreen", () => {
      liveRefused = false;
      if (state === "opening-live") finish();
    });
    liveVideo.addEventListener("webkitendfullscreen", () => {
      // iOS pauses the video when its player closes, sometimes just after this event.
      const resume = () => {
        if (liveVideo.srcObject && liveVideo.paused) liveVideo.play().catch(() => {});
      };
      resume();
      setTimeout(resume, 600);
    });

    // ---- HLS fallback

    const hlsOpened = () => {
      if (state !== "loading" && state !== "ready") return;
      state = "active";
      clearTimeout(timer);
      btn.textContent = label;
      player.stop();
    };

    const openHls = () => {
      if (state !== "loading" || hlsVideo.webkitDisplayingFullscreen) return;
      enterFullscreen(hlsVideo);
      setTimer(() => {
        if (hlsVideo.webkitDisplayingFullscreen) {
          hlsOpened();
          return;
        }
        // The first tap no longer counts by now. The video is loaded, so a new one can open it.
        state = "ready";
        btn.textContent = "Tap to open";
        setTimer(() => finish(), HLS_LOAD_TIMEOUT_MS);
      }, FS_OPEN_TIMEOUT_MS);
    };

    const loadHls = () => {
      state = "loading";
      btn.textContent = "Loading…";
      setTimer(() => finish("Timed out"), HLS_LOAD_TIMEOUT_MS);
      hlsVideo.src = `/hls/index.m3u8?t=${Date.now()}`;
      // play() must run inside the tap: it is what lets WebKit allow fullscreen later.
      hlsVideo.play().catch(() => {});
    };

    hlsVideo.addEventListener("loadedmetadata", openHls);
    hlsVideo.addEventListener("webkitbeginfullscreen", hlsOpened);
    hlsVideo.addEventListener("webkitendfullscreen", () => {
      if (state === "active") finish();
    });
    hlsVideo.addEventListener("error", () => {
      if (state === "loading" || state === "ready" || state === "active") finish("No stream");
    });

    btn.addEventListener("click", () => {
      clearTimeout(labelTimer);
      if (state === "opening-live") return;
      if (state === "ready") {
        enterFullscreen(hlsVideo);
        setTimer(() => {
          if (hlsVideo.webkitDisplayingFullscreen) hlsOpened();
          else finish("Fullscreen blocked");
        }, FS_OPEN_TIMEOUT_MS);
      } else if (state !== "idle") {
        finish(); // a second tap while loading cancels
      } else if (!openLive()) {
        loadHls();
      }
    });
  }

  function initLiveFeedPage(opts = {}) {
    const isHdmi = Boolean(opts.hdmi);
    const videoEl = document.getElementById("fpv-video");
    const standbyEl = document.getElementById("standby");

    if (isHdmi) {
      document.body.classList.add("is-hdmi");
    } else {
      let idleTimer = null;
      const wake = () => {
        document.body.classList.remove("is-idle");
        if (idleTimer) clearTimeout(idleTimer);
        idleTimer = setTimeout(() => {
          document.body.classList.add("is-idle");
        }, 2500);
      };
      ["mousemove", "mousedown", "touchstart", "keydown"].forEach((ev) => {
        document.addEventListener(ev, wake, { passive: true });
      });
      wake();
    }

    const player = new global.WhepPlayer(videoEl, {
      endpoint: "/api/whep",
      onState(st) {
        if (standbyEl) {
          standbyEl.classList.toggle("is-hidden", st === "playing");
        }
      },
    });
    player.start();

    const fsBtn = document.getElementById("btn-fullscreen");
    const iosNativeBtn = document.getElementById("btn-ios-native");
    const rootEl = document.documentElement;
    const isIOS = /iPhone|iPod/i.test(navigator.userAgent);
    const isInFs = () => Boolean(document.fullscreenElement || document.webkitFullscreenElement);

    // iPhones can only show videos in fullscreen, not the page with its overlay.
    if (isIOS && !isHdmi && iosNativeBtn) {
      iosNativeBtn.style.display = "inline-flex";
      initIosNativeFullscreen(iosNativeBtn, videoEl, player);
    }

    const toggleFullscreen = () => {
      if (isIOS) {
        const filling = document.body.classList.toggle("is-fill-screen");
        if (fsBtn) fsBtn.textContent = filling ? "Exit Fill" : "Fullscreen";
        try { window.scrollTo(0, filling ? 1 : 0); } catch (_) {}
        return;
      }
      if (isInFs()) {
        const exit = document.exitFullscreen || document.webkitExitFullscreen;
        if (exit) {
          Promise.resolve(exit.call(document)).catch(() => {});
        }
        return;
      }
      const req = rootEl.requestFullscreen || rootEl.webkitRequestFullscreen;
      if (req) {
        try {
          const p = req.call(rootEl);
          if (p && typeof p.catch === "function") {
            p.catch(() => {
              if (videoEl && typeof videoEl.webkitEnterFullscreen === "function") {
                try { videoEl.webkitEnterFullscreen(); } catch (_) {}
              }
            });
          }
          return;
        } catch (_) {}
      }
      if (videoEl && typeof videoEl.webkitEnterFullscreen === "function") {
        try { videoEl.webkitEnterFullscreen(); } catch (_) {}
      }
    };

    const syncFsLabel = () => {
      if (fsBtn && !isIOS) {
        fsBtn.textContent = isInFs() ? "Exit Fullscreen" : "Fullscreen";
      }
    };
    document.addEventListener("fullscreenchange", syncFsLabel);
    document.addEventListener("webkitfullscreenchange", syncFsLabel);

    if (fsBtn) {
      fsBtn.addEventListener("click", toggleFullscreen);
    }
    if (!isHdmi) {
      const stage = document.querySelector(".stage");
      if (stage) {
        stage.addEventListener("dblclick", (e) => {
          if (e.target.closest(".viewer-controls")) return;
          toggleFullscreen();
        });
      }
    }

    const es = new EventSource("/api/events");
    es.addEventListener("config", (e) => {
      try { applyConfig(JSON.parse(e.data), isHdmi); } catch (_) {}
    });
    es.addEventListener("status", (e) => {
      try { applyStatus(JSON.parse(e.data)); } catch (_) {}
    });
  }

  global.FpvOverlay = { initLiveFeedPage, applyConfig, applyStatus };
})(window);
