/**
 * Zero-dependency WebRTC WHEP client for MediaMTX.
 * Connects via /api/whep (same-origin proxy to avoid mobile CORS issues)
 * and automatically reconnects when the goggles restart or switch USB <-> RTSP.
 */
(function (global) {
  "use strict";

  class WhepPlayer {
    constructor(videoEl, options = {}) {
      this.video = videoEl;
      this.endpoint = options.endpoint || "/api/whep";
      this.onState = options.onState || (() => {});
      this.pc = null;
      this.stopped = false;
      this.retryTimer = null;
      this.retryDelay = 1200;
    }

    start() {
      this.stopped = false;
      this._connect();
    }

    stop() {
      this.stopped = true;
      if (this.retryTimer) {
        clearTimeout(this.retryTimer);
        this.retryTimer = null;
      }
      this._closePc();
    }

    _closePc() {
      if (this.pc) {
        try {
          this.pc.ontrack = null;
          this.pc.onconnectionstatechange = null;
          this.pc.close();
        } catch (_) {}
        this.pc = null;
      }
    }

    _scheduleReconnect() {
      if (this.stopped) return;
      if (this.retryTimer) clearTimeout(this.retryTimer);
      this.onState("reconnecting");
      this.retryTimer = setTimeout(() => this._connect(), this.retryDelay);
      this.retryDelay = Math.min(5000, Math.round(this.retryDelay * 1.3));
    }

    async _connect() {
      if (this.stopped) return;
      this._closePc();
      this.onState("connecting");

      let pc = null;
      try {
        pc = new RTCPeerConnection({ iceServers: [] });
        this.pc = pc;
        pc.addTransceiver("video", { direction: "recvonly" });

        pc.ontrack = (evt) => {
          if (evt.receiver && "playoutDelayHint" in evt.receiver) {
            try { evt.receiver.playoutDelayHint = 0.06; } catch (_) {}
          }
          const stream = evt.streams && evt.streams[0] ? evt.streams[0] : new MediaStream([evt.track]);
          if (this.video.srcObject !== stream) {
            this.video.srcObject = stream;
          }
          const markPlaying = () => {
            if (this.video.videoWidth > 0) {
              this.video.classList.add("is-playing");
              this.retryDelay = 1200;
              this.onState("playing");
            }
          };
          this.video.onloadeddata = markPlaying;
          this.video.onplaying = markPlaying;
          this.video.play().catch(() => {});
          markPlaying();
        };

        pc.onconnectionstatechange = () => {
          const st = pc.connectionState;
          if (st === "connected") {
            this.retryDelay = 1200;
            if (this.video.videoWidth > 0) {
              this.onState("playing");
            }
          } else if (st === "failed" || st === "disconnected" || st === "closed") {
            this.video.classList.remove("is-playing");
            this._scheduleReconnect();
          }
        };

        const offer = await pc.createOffer();
        await pc.setLocalDescription(offer);

        await new Promise((resolve) => {
          if (pc.iceGatheringState === "complete") return resolve();
          const timeout = setTimeout(resolve, 1200);
          pc.addEventListener("icegatheringstatechange", () => {
            if (pc.iceGatheringState === "complete") {
              clearTimeout(timeout);
              resolve();
            }
          });
        });

        const resp = await fetch(this.endpoint, {
          method: "POST",
          headers: { "Content-Type": "application/sdp" },
          body: pc.localDescription.sdp,
        });

        if (!resp.ok) {
          throw new Error(`WHEP returned HTTP ${resp.status}`);
        }

        const answerSdp = await resp.text();
        await pc.setRemoteDescription({ type: "answer", sdp: answerSdp });
      } catch (err) {
        // Superseded by stop() or a newer attempt: don't tear down its connection.
        if (this.pc !== pc) return;
        this.video.classList.remove("is-playing");
        this._scheduleReconnect();
      }
    }
  }

  global.WhepPlayer = WhepPlayer;
})(window);
