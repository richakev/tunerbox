// ---------------------------------------------------------------- playback
function destroyPlayer() {
  clearTimeout(S.watchdog); hideBuffering();
  $("tapplay").classList.add("hidden");
  if (S.player) {
    const p = S.player; S.player = null;
    for (const step of ["pause", "unload", "detachMediaElement", "destroy"]) {
      try { if (typeof p[step] === "function") p[step](); } catch (e) { report(`destroy ${step}: ${e && e.message}`); }
    }
  }
  video.onerror = video.onplaying = video.onwaiting = null;
  video.removeAttribute("src");
  try { video.load(); } catch (_) {}
}

function showStatic(num, msg, sub) {
  $("static").classList.remove("hidden");
  $("nosig-num").textContent = num ?? "";
  $("nosig-msg").textContent = msg || "No Signal";
  $("nosig-sub").textContent = sub || "";
}
function hideStatic() { $("static").classList.add("hidden"); }
(function noise() {
  const c = $("noise"), ctx = c.getContext("2d"), img = ctx.createImageData(c.width, c.height);
  const loop = () => {
    if (!$("static").classList.contains("hidden")) {
      for (let i = 0; i < img.data.length; i += 4) {
        const v = Math.random() * 255 | 0; img.data[i] = img.data[i + 1] = img.data[i + 2] = v; img.data[i + 3] = 255;
      }
      ctx.putImageData(img, 0, 0);
    }
    setTimeout(() => requestAnimationFrame(loop), 50);
  };
  loop();
})();

// what's on screen: a numbered channel, or an event/PPV feed picked from Sports or Search
// in multiview, the tile with the focus
const curCh = () => mvFocusCh() || S.feedCh || S.channels[S.idx];
// extra stream cache (seconds): this device's choice from the Menu, else the server-wide setting
const BUFFERS = [0, 5, 10, 20, 30, 60];
function bufSecs() {
  const own = localStorage.getItem("tb.buffer");
  const v = own !== null && own !== "" ? +own : +(S.settings.stream_buffer || 0);
  return isNaN(v) ? 0 : v;
}
// `cid`: whose stream it is (a multiview tile has its own, so it only ever replaces its own stream)
function streamUrl(ch, alt, hls, mode = "", cid = CID) {
  const b = `&buf=${bufSecs()}` + (mode ? `&mode=${mode}` : "");
  if (ch.feed) return `${location.origin}/api/feed/${hls ? "hls" : "stream"}?key=${encodeURIComponent(ch.feed)}&client=${cid}${b}`;
  return `${location.origin}/api/${hls ? "hls" : "stream"}/${ch.number}?alt=${alt}&client=${cid}${b}`;
}
// A picture this browser can't decode (HEVC/H.265 without hardware support, MPEG-2): the server converts
// that channel / title to H.264 instead, and it's remembered for this visit. `key` names what's playing,
// `redo` starts it again. Returns a test for player errors: true when it took over.
const h264Keys = new Set();
// `el` / `mine()`: the video element it plays in and whether `p` still plays there (a multiview tile has its own)
function codecFallback(p, key, mode, redo, el = video, mine = () => S.player === p) {
  if (mode) return () => false;
  let done = false;
  const go = () => {
    if (done || !mine()) return done;
    done = true; h264Keys.add(key);
    toast("Converting the picture for this screen…", 3000);
    setTimeout(redo, 0);
    return true;
  };
  let watching = false;             // MEDIA_INFO can come again (resent headers): one watcher per player
  p.on(mpegts.Events.MEDIA_INFO, (mi) => {
    const c = mi && mi.videoCodec;
    if (!c || !/^(hvc1|hev1)/i.test(c)) return;
    if (window.MediaSource && MediaSource.isTypeSupported
        && !MediaSource.isTypeSupported(`video/mp4; codecs="${c}"`)) go();
    else if (slowHevc()[hevcKind(c)]) go();     // this screen choked on this kind lately: no need to watch
    else if (!watching) { watching = true; watchDecode(p, () => { rememberSlowHevc(hevcKind(c)); return go(); }, el, mine); }
  });
  return (type) => type === mpegts.ErrorTypes.MEDIA_ERROR && go();
}
// HEVC the browser says it supports can still be decoded too slowly (Chrome/Edge on a Mac with 10-bit x265):
// it plays, but drops frames. Watch the dropped-frame count while it plays and convert if it can't keep up.
const DECODE_DROP = 0.08, DECODE_BAD = 2;   // two seconds in a row with 8%+ of frames dropped
function watchDecode(p, go, el = video, mine = () => S.player === p) {
  if (!el.getVideoPlaybackQuality) return;
  let last = null, bad = 0;
  const t = setInterval(() => {
    if (!mine()) { clearInterval(t); return; }
    const q = el.getVideoPlaybackQuality(), cur = { total: q.totalVideoFrames, dropped: q.droppedVideoFrames };
    const prev = last; last = cur;
    // paused, buffering, hidden, just started or nearly out of data (the network, not the decoder): nothing to judge
    if (!prev || el.paused || el.readyState < 3 || document.hidden || bufferedAhead(el) < 1) { bad = 0; return; }
    const total = cur.total - prev.total, dropped = cur.dropped - prev.dropped;
    if (total < 12) { bad = 0; return; }
    bad = dropped / total >= DECODE_DROP ? bad + 1 : 0;
    if (bad >= DECODE_BAD) { clearInterval(t); console.warn(`dropping ${dropped}/${total} HEVC frames: converting`); go(); }
  }, 1000);
}
// Sound but no picture: a video codec the player can't decode and drops without an error (MPEG-2 from an
// antenna tuner: mpegts.js, hls.js and Safari's own HLS player play the audio and skip the video). Once it
// has played a few seconds with no picture size, the server converts it to H.264, as codecFallback does.
// A radio-style channel has no picture either: it's converted once (no video, so nothing to do) and left alone.
const NO_PICTURE_WAIT = 4000;
function noPictureFallback(key, mode, redo, mine, el = video) {
  if (mode) return;
  el.addEventListener("playing", () => {
    setTimeout(() => {
      if (!mine() || el.videoWidth > 0 || el.paused || el.readyState < 3) return;
      console.warn("playing with no picture: converting to H.264");
      h264Keys.add(key);
      toast("Converting the picture for this screen…", 3000);
      redo();
    }, NO_PICTURE_WAIT);
  }, { once: true });
}
// Which HEVC kinds this screen couldn't keep up with, remembered in this browser for SLOW_HEVC_DAYS (then it gets
// another chance, e.g. after a browser update): {"hvc1.2": when} where hvc1.2 = Main 10, hvc1.1 = Main.
const SLOW_HEVC_DAYS = 30;
const hevcKind = (c) => c.split(".").slice(0, 2).join(".").replace(/^hev1/i, "hvc1").toLowerCase();
function slowHevc() {
  try {
    const s = JSON.parse(localStorage.getItem("tb.slowHevc") || "{}"), cut = Date.now() - SLOW_HEVC_DAYS * 864e5;
    return Object.fromEntries(Object.entries(s && typeof s === "object" ? s : {}).filter(([, at]) => at > cut));
  } catch (e) { return {}; }
}
function rememberSlowHevc(kind) {
  try { localStorage.setItem("tb.slowHevc", JSON.stringify({ ...slowHevc(), [kind]: Date.now() })); } catch (e) { /* private window */ }
}
const bufferedAhead = (el = video) => {
  const b = el.buffered;
  return b.length ? b.end(b.length - 1) - Math.max(el.currentTime, b.start(b.length - 1)) : 0;
};
function hideBuffering() { clearInterval(S.bufTimer); S.bufTimer = null; $("buffering").classList.add("hidden"); }
// hold the picture until `secs` of video are cached, then play (a stall later rebuilds part of it)
function fillCache(p, secs, then) {
  hideBuffering();
  const t0 = Date.now();
  $("buf-text").textContent = "Buffering…"; $("buffering").classList.remove("hidden");
  S.bufTimer = setInterval(() => {
    if (S.player !== p) { hideBuffering(); return; }
    const have = bufferedAhead();
    $("buf-text").textContent = `Buffering ${Math.min(100, Math.round(have / secs * 100))}%`;
    // a live source only arrives in real time: never wait much longer than the cache size
    if (have >= secs || (have > 1 && Date.now() - t0 > (secs + 8) * 1000)) { hideBuffering(); then(); }
  }, 250);
}

// `direct`: tune the main picture itself. Otherwise, in multiview (or while picking a channel to add
// as a tile) the channel goes to the tile with the focus, or a new one, by way of multiview's planner.
function tune(idx, alt = 0, direct = false) {
  if (idx < 0 || idx >= S.channels.length) return;
  if (!direct && mvRoute({ idx })) return;
  if (!direct) S.gameRoute = null;
  clearTimeout(S.stepTimer); S.pendingIdx = undefined;
  vodLeave(); recLeave();        // leaving a movie or a recording: its position is saved
  const ch = S.channels[idx];
  if (S.idx !== idx && S.idx >= 0 && alt === 0 && !S.feedCh) S.lastIdx = S.idx;
  S.feedCh = null;
  if (S.gameFeed && S.gameFeed.idx !== idx) S.gameFeed = null;
  S.idx = idx; S.alt = alt; S.mode = "live";
  localStorage.setItem("tb.last", ch.number);
  if (alt === 0) noteRecent(ch.number);
  $("playback").classList.add("hidden");
  destroyPlayer();
  hideStatic();
  if (alt === 0) { showBanner(); placesSoon(); }
  if (!ch.mapped) { showStatic(ch.number, "Channel Not Available", ch.name); return; }
  play(ch, alt, () => failOver(idx, alt), () => tune(idx, alt, true));
}

// event / PPV feed: no channel number, no backups; Last/Back returns to the channel you were on
function playFeed(f, direct = false) {
  if (!direct && mvRoute({ feed: f })) return;
  if (!direct) S.gameRoute = null;
  vodLeave();
  if (S.idx >= 0 && !S.feedCh) S.lastIdx = S.idx;
  const ch = { number: "", badge: f.kind === "ppv" ? "PPV" : "LIVE", name: f.name, label: f.name, logo: f.logo || "",
               feed: f.key, group: f.group, mapped: true, alts: 0, epg: null };
  S.feedCh = ch; S.alt = 0; S.mode = "live";
  $("playback").classList.add("hidden");
  destroyPlayer(); hideStatic(); showBanner(); placesSoon();
  const fail = () => {
    if (S.feedCh !== ch) return;
    notePlaceFailure(`feed:${f.key}`);
    if (nextGamePlace(`feed:${f.key}`)) return;
    destroyPlayer();
    showStatic(ch.badge, "Event not on right now", `${ch.name}: this feed only carries video while the event is live. Press Last to go back.`);
    explainBusy({ key: f.key }, ch.badge, () => S.feedCh === ch);
  };
  play(ch, 0, fail, () => S.feedCh === ch && playFeed(f, true));
}

// Setup › Tuners › Stop ended this screen's stream: say so, rather than reconnecting or trying a backup
// feed (which would just take the connection again). Resolves true when it was stopped.
const STOPPED_LIVE = "Someone stopped this in Setup › Tuners. Pick a channel to watch again.";
async function stoppedFromSetup(badge, sub = STOPPED_LIVE) {
  const pl = S.player;
  let r;
  try { r = await api(`/api/stopped?client=${encodeURIComponent(CID)}`); } catch (_) { return false; }
  if (!r.stopped) return false;
  if (S.player === pl) { destroyPlayer(); showStatic(badge, "Stopped from Setup", sub); }
  return true;
}

function play(ch, alt, onFail, again) {
  // the first failure of this player decides (the check is async: an error and the end can both fire)
  const badge = ch.number || ch.badge || "", failed = onFail;
  let done = false;
  const once = () => !done && (done = true);
  onFail = () => { if (once()) stoppedFromSetup(badge).then((s) => { if (!s) failed(); }); };
  if (tsWanted() && !mvOn()) { tsPlay(ch, alt, onFail, failed, again, badge); return; }     // pausable (11-timeshift.js)
  if (useHls()) { playHls(ch, alt, onFail, again); return; }
  if (!window.mpegts || !mpegts.getFeatureList().mseLivePlayback) {
    showStatic(ch.number, "Playback not supported", "This browser can't play live video"); return;
  }
  const key = ch.feed ? `f:${ch.feed}` : `${ch.number}:${alt}`;
  const mode = h264Keys.has(key) ? "h264" : "";
  const p = mpegts.createPlayer({ type: "mpegts", isLive: true, url: streamUrl(ch, alt, false, mode) },
    { enableWorker: true, lazyLoad: false, enableStashBuffer: true, stashInitialSize: 256 * 1024,
      autoCleanupSourceBuffer: true, liveBufferLatencyChasing: false });
  S.player = p;
  p.attachMediaElement(video);
  const codecErr = codecFallback(p, key, mode, again);
  noPictureFallback(key, mode, again, () => S.player === p);
  p.on(mpegts.Events.ERROR, (type, detail) => {
    if (S.player !== p) return;
    console.warn("player error", type, detail);
    if (codecErr(type)) return;
    onFail();
  });
  let played = false;
  const onPlay = () => { played = true; S.retries = 0; };
  video.addEventListener("playing", onPlay, { once: true });
  p.on(mpegts.Events.LOADING_COMPLETE, () => {
    if (S.player !== p) return;
    if (!played) { onFail(); return; }
    // live feed dropped mid-show: reconnect like a cable box re-acquiring signal (unless Setup stopped it)
    if (!once()) return;
    stoppedFromSetup(badge).then((stopped) => {
      if (stopped || S.player !== p) return;
      S.retries = (S.retries || 0) + 1;
      if (S.retries <= 3) { toast("Reacquiring signal…"); setTimeout(() => S.player === p && again(), 1500); }
      else failed();
    });
  });
  p.load();
  const start = () => {
    const pr = p.play();
    if (pr && pr.catch) pr.catch((e) => { if (e && e.name === "NotAllowedError" && S.player === p) showTapPlay(); });
  };
  const secs = bufSecs();
  if (secs > 0) {
    fillCache(p, secs, start);
    // ran dry (provider hiccup): wait for a part of the cache to come back instead of stuttering
    video.onwaiting = () => {
      if (S.player !== p || !played || S.bufTimer) return;
      video.pause(); fillCache(p, Math.max(2, secs / 2), start);
    };
  } else start();
  S.watchdog = setTimeout(() => { if (S.player === p && video.readyState < 3) onFail(); }, 20000 + secs * 1000);
}

// iPad/iPhone Safari (and anything else without Media Source Extensions) plays the
// server's HLS output natively. ?hls in the address forces it, for testing.
function useHls() {
  if (S.hls === undefined) {
    const mse = !!(window.mpegts && mpegts.getFeatureList().mseLivePlayback);
    const native = !!video.canPlayType("application/vnd.apple.mpegurl");
    S.hls = native && (!mse || new URLSearchParams(location.search).has("hls"));
  }
  return S.hls;
}
function playHls(ch, alt, onFail, again) {
  const token = {};
  const key = ch.feed ? `f:${ch.feed}` : `${ch.number}:${alt}`;
  const mode = h264Keys.has(key) ? "h264" : "";
  S.player = { destroy() {}, token };
  let played = false;
  video.onplaying = () => { played = true; S.retries = 0; };
  video.onerror = () => { if (S.player && S.player.token === token) onFail(); };
  if (again) noPictureFallback(key, mode, again, () => !!S.player && S.player.token === token);
  video.src = streamUrl(ch, alt, true, mode);
  const pr = video.play();
  if (pr && pr.catch) pr.catch((e) => { if (e && e.name === "NotAllowedError" && S.player && S.player.token === token) showTapPlay(); });
  S.watchdog = setTimeout(() => { if (S.player && S.player.token === token && !played && video.readyState < 3) onFail(); }, 35000 + bufSecs() * 1000);
}

function failOver(idx, alt) {
  if (S.feedCh || S.idx !== idx || S.alt !== alt) return;
  const ch = S.channels[idx];
  if (alt >= (ch.alts || 0)) notePlaceFailure(`ch:${ch.number}`);
  if (alt < (ch.alts || 0)) { toast(`Trying backup feed ${alt + 2}…`); tune(idx, alt + 1, true); }
  else if (nextGamePlace(`ch:${ch.number}`)) return;
  else if (S.gameFeed && S.gameFeed.idx === idx && now() < S.gameFeed.until) {
    // tuned for a game that an event feed carries too (Sports screen): watch it there instead
    const f = S.gameFeed.feed; S.gameFeed = null;
    toast(`No signal on ${ch.number}. Trying ${f.group || "the event feed"}…`, 4000); playFeed(f, true);
  } else { destroyPlayer(); showStatic(ch.number, "No Signal", ch.name); explainBusy({ number: ch.number }, ch.number, () => S.idx === idx && !S.feedCh); }
}

// Nothing played: if that's because the playlist's connections are all in use (a recording, another TV),
// say what's using them and offer to watch that instead. `q`: { number } | { key } | { vod_id }.
// `still()`: false once the screen has moved on, so a late answer doesn't pop up over something else.
async function explainBusy(q, badge, still) {
  let r;
  try { r = await api(`/api/busy?${new URLSearchParams({ ...q, client: CID })}`); } catch (_) { return false; }
  if (!r.full || !r.full.length || !still()) return false;
  const f = r.full[0];
  const using = r.full.flatMap((x) => x.using);
  const who = (u) => u.viewers.map((v) => v.name).join(", ");
  const lim = `${f.source} allows ${f.limit} connection${f.limit === 1 ? "" : "s"} at a time`;
  const what = using.map((u) => (u.viewers.some((v) => v.kind === "dvr") ? `recording ${u.title}` : u.title));
  showStatic(badge, "All connections in use", `${lim}: ${what.join(", ") || "in use"}.`);
  const entries = [];
  for (const u of using) {
    const i = u.number != null ? S.byNum.get(u.number) : undefined;
    if (i !== undefined) entries.push({ label: `Watch ${u.title} instead`, right: esc(who(u)), act: () => { closeDialog(); tune(i); } });
    else if (u.feed) entries.push({ label: `Watch ${u.title} instead`, right: esc(who(u)),
                                    act: () => { closeDialog(); playFeed({ key: u.feed, name: u.title, kind: "events" }); } });
    else entries.push({ label: u.title, right: esc(who(u)), act: () => {} });
  }
  entries.push({ label: "OK", act: closeDialog });
  openDialog("All connections in use", `${lim}, and ${f.limit === 1 ? "it's" : "they're all"} being used. Channels that are already on can be watched on this screen too.`, entries);
  const first = entries.findIndex((e) => e.label.startsWith("Watch"));
  fillList($("dlg-list"), entries, first < 0 ? entries.length - 1 : first);
  return true;
}
video.addEventListener("playing", () => { clearTimeout(S.watchdog); hideStatic(); });

function chStep(d) {
  if (!S.channels.length) return;
  const n = S.channels.length;
  const t = mvTile(S.mv.focus), tIdx = t && !t.ch.feed ? S.byNum.get(t.ch.number) : undefined;
  const from = S.pendingIdx !== undefined ? S.pendingIdx : tIdx !== undefined ? tIdx
    : (S.feedCh || S.idx < 0 ? Math.max(0, S.idx) : S.idx);
  const to = (((from + d) % n) + n) % n;
  S.pendingIdx = to;
  peekBanner(S.channels[to]);
  clearTimeout(S.stepTimer);
  // like a real cable box: flicking through channels doesn't start (and kill) a stream per press
  S.stepTimer = setTimeout(() => { const i = S.pendingIdx; S.pendingIdx = undefined; tune(i); }, 350);
}
function peekBanner(ch) {
  showArt($("b-art"), null); $("b-art").dataset.ch = "";
  $("b-num").textContent = ch.number; $("b-name").textContent = ch.name;
  const logo = $("b-logo");
  if (ch.logo) { logo.src = safePic(ch.logo); logo.style.display = ""; } else logo.style.display = "none";
  $("b-title").textContent = ch.name; $("b-sub").textContent = ""; $("b-flags").innerHTML = "";
  $("b-time").textContent = ""; $("b-next-l").textContent = "Next:"; $("b-next").textContent = "—"; $("b-desc").textContent = ""; $("b-progress").style.width = "0";
  $("banner").classList.remove("full"); $("banner").classList.remove("hidden");
  clearTimeout(S.bannerTimer);
  S.bannerTimer = setTimeout(hideBanner, 6000);
}

// ---------------------------------------------------------------- banner
async function nowNext(num, force) {
  const c = S.nowCache.get(num);
  if (c && !force && Date.now() - c.t < 60000 && (!c.d.now || c.d.now.stop > now())) return c.d;
  const d = await api(`/api/now/${num}`);
  S.nowCache.set(num, { t: Date.now(), d });
  return d;
}
// a show's picture from the guide (shrunk and cached by the server); hidden when there's none or it
// won't load. Keyed by the original picture, so other airings of the same show don't reload it.
function showArt(img, num, p) {
  const key = p && p.image && num ? p.image : "";
  loadArt(img, key, key && `/api/art/${num}/${p.start}`);
}
// a recording's picture (kept with the recording, so it outlasts the guide), else the guide's for that airing
function recArt(img, r) {
  if (!r) { loadArt(img, ""); return; }
  if (r.art || r.image) loadArt(img, `rec:${r.id}`, `/api/recordings/${r.id}/art`);
  else loadArt(img, `${r.number}/${r.start}`, `/api/art/${r.number}/${r.start}`);
}
function loadArt(img, key, url) {
  if (key && img.dataset.key === key) return;
  img.dataset.key = key;
  img.classList.add("hidden");
  if (!key) { img.removeAttribute("src"); return; }
  img.onload = () => { if (img.dataset.key === key) img.classList.remove("hidden"); };
  img.onerror = () => { if (img.dataset.key === key) img.classList.add("hidden"); };
  img.src = safePic(url);
}

async function showBanner(full = false) {
  const ch = curCh(); if (!ch) return;
  // the on-screen controls show this channel too: keep them in step when a key changes channel under them
  if (!$("remote").classList.contains("hidden")) remoteSync();
  const b = $("banner");
  const art = $("b-art");
  if (art.dataset.ch !== String(ch.number) || ch.feed) showArt(art, null);   // another channel's picture
  art.dataset.ch = ch.number;
  $("b-num").textContent = ch.badge || ch.number;
  $("b-name").textContent = ch.name;
  const logo = $("b-logo");
  if (ch.logo) { logo.src = safePic(ch.logo); logo.style.display = ""; } else logo.style.display = "none";
  logo.onerror = () => (logo.style.display = "none");
  $("b-title").textContent = ch.epg ? "…" : ch.name; $("b-sub").textContent = ""; $("b-flags").innerHTML = "";
  $("b-time").textContent = ""; $("b-next-l").textContent = "Next:"; $("b-next").textContent = "—"; $("b-desc").textContent = ""; $("b-progress").style.width = "0";
  b.classList.toggle("full", full); b.classList.remove("hidden");
  clearTimeout(S.bannerTimer);
  S.bannerTimer = setTimeout(() => b.classList.add("hidden"), full ? 12000 : 6000);
  if (ch.feed) { $("b-sub").textContent = ch.group || "Live event"; $("b-next").textContent = "—"; return; }
  try {
    const d = await nowNext(ch.number);
    if (curCh() !== ch) return;
    const p = d.now;
    if (p) {
      $("b-title").textContent = p.title || ch.name;
      $("b-flags").innerHTML = flags(p) + (ch.catchup && !ch.feed
        ? `<span class="flag cu" title="Start over, or watch earlier shows: Menu, or OK on a show in the Guide">&#8634; CATCH-UP ${cuDaysText(ch)}</span>` : "");
      $("b-sub").textContent = [p.episode, p.subtitle].filter(Boolean).join("  ·  ");
      $("b-time").textContent = `${fmtTime(p.start)} – ${fmtTime(p.stop)}`;
      $("b-progress").style.width = `${Math.min(100, (now() - p.start) / (p.stop - p.start) * 100)}%`;
      $("b-desc").textContent = p.descr || "";
    } else {
      $("b-title").textContent = ch.name; $("b-sub").textContent = ch.epg ? "No information available" : "";
    }
    showArt(art, ch.number, p);
    if (d.next) $("b-next").textContent = `${fmtTime(d.next.start)}  ${d.next.title}`;
  } catch (_) {}
}
function hideBanner() { $("banner").classList.add("hidden"); }

let clockShown = "";
function tickClock() {
  const d = new Date();
  // the text only changes once a minute: don't format it and rewrite ten elements every second on a TV
  const minute = `${d.getFullYear()}-${d.getMonth()}-${d.getDate()} ${d.getHours()}:${d.getMinutes()}`;
  if (minute === clockShown) return;
  clockShown = minute;
  const t = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  const day = d.toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" });
  $("b-clock").textContent = t; $("g-clock").textContent = t; $("b-date").textContent = day; $("g-date").textContent = day;
  $("od-clock").textContent = t; $("od-date").textContent = day;
  $("hm-clock").textContent = t; $("hm-date").textContent = day;
  $("dv-clock").textContent = t; $("dv-date").textContent = day;
}
setInterval(tickClock, 1000); tickClock();

// ---------------------------------------------------------------- digit entry
function digit(d) {
  S.digits = (S.digits + d).slice(-5);
  $("digits").textContent = S.digits;
  $("digits").classList.remove("hidden");
  clearTimeout(S.digitTimer);
  S.digitTimer = setTimeout(commitDigits, S.digits.length >= 5 ? 300 : 1800);
}
function commitDigits() {
  clearTimeout(S.digitTimer);
  const num = parseInt(S.digits, 10); S.digits = "";
  $("digits").classList.add("hidden");
  if (isNaN(num)) return;
  if (top() === "guide") { G.jump(num); return; }
  if (S.byNum.has(num)) tune(S.byNum.get(num));
  else { toast(`Channel ${num} is not available`); }
}

