// ==UserScript==
// @name         Spotify web: keep playing the next episode
// @description  When an episode ends and Spotify loads the next one paused, press Play.
// @match        https://open.spotify.com/*
// @grant        none
// @run-at       document-idle
// ==/UserScript==

// Spotify's web player sometimes stops after a podcast episode with the next
// episode loaded but paused. Chrome then drops its Windows media session, so
// record_output.py can't resume it from outside; this script does it in-page.
(() => {
  if (window.__spotifyAutoplay) return; // already running (e.g. injected twice)
  window.__spotifyAutoplay = true;

  const NEAR_END = 15;    // seconds: "it was about to finish"
  const WINDOW = 30;      // seconds after the end in which we may resume
  const q = (id) => document.querySelector(`[data-testid="${id}"]`);
  const secs = (t) => (t || "").split(":").reduce((a, v) => a * 60 + Number(v), 0);

  let nearEndAt = 0;      // time we last saw it playing within NEAR_END of the end
  let endedTitle = null;

  setInterval(() => {
    const btn = q("control-button-playpause");
    if (!btn) return;
    const playing = btn.getAttribute("aria-label") === "Pause";
    const pos = secs(q("playback-position")?.textContent);
    const dur = secs(q("playback-duration")?.textContent);
    const title = navigator.mediaSession.metadata?.title || "";

    if (playing) {
      if (dur && dur - pos <= NEAR_END) {
        nearEndAt = Date.now();
        endedTitle = title;
      } else if (pos > NEAR_END) {
        nearEndAt = 0; // playing normally (or user seeked back)
      }
      return;
    }
    // Paused at the start of a (different) episode shortly after one ended.
    if (nearEndAt && Date.now() - nearEndAt < WINDOW * 1000 && pos <= 2 && title !== endedTitle) {
      console.log(`[spotify-autoplay] "${endedTitle}" ended, starting "${title}"`);
      nearEndAt = 0;
      btn.click();
    }
  }, 1000);
  console.log("[spotify-autoplay] active");
})();
