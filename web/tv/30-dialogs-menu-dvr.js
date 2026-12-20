// ---------------------------------------------------------------- dialogs & lists
function listNav(listEl, key, onPick) {
  const items = [...listEl.querySelectorAll("li")];
  if (!items.length) return;
  let i = items.findIndex((li) => li.classList.contains("sel"));
  const at = i;
  if (key === "ArrowDown") i = (i + 1) % items.length;
  else if (key === "ArrowUp") i = (i - 1 + items.length) % items.length;
  else if (key === "ChannelDown") i = Math.min(items.length - 1, Math.max(0, i) + 8);
  else if (key === "ChannelUp") i = Math.max(0, i - 8);
  else if (key === "Enter") { if (i >= 0) onPick(items[i], i); return; }
  else return;
  // group titles (li.hdr) can't be highlighted: keep going the same way (back, if that runs off the end)
  const dir = key === "ArrowUp" || key === "ChannelUp" ? -1 : 1, n = items.length;
  const ok = (j) => j >= 0 && j < n && !items[j].classList.contains("hdr");
  if (!ok(i)) {
    let j = i;
    if (key.startsWith("Arrow")) { do j = (j + dir + n) % n; while (!ok(j) && j !== i); }
    else {                          // paging: on past the title, or back the other way at the very top / end
      while (j >= 0 && j < n && !ok(j)) j += dir;
      if (!ok(j)) { j = i; while (j >= 0 && j < n && !ok(j)) j -= dir; }
    }
    i = ok(j) ? j : at;
  }
  items.forEach((li) => li.classList.remove("sel"));
  items[i].classList.add("sel"); items[i].scrollIntoView({ block: "nearest" });
}
function fillList(listEl, entries, sel = 0) {
  listEl.innerHTML = entries.map((e, i) => `<li class="${i === sel ? "sel" : ""}${e.cls ? ` ${e.cls}` : ""}" data-i="${i}">${e.html ?? esc(e.label)}${e.right ? `<span class="r">${e.right}</span>` : ""}</li>`).join("");
}

let dlg = { entries: [], back: null };       // back: what Back does instead of closing (a step inside the dialog)
function openDialog(title, sub, entries) {
  dlg.entries = entries; dlg.back = null; $("dialog").classList.remove("pv-dlg", "mv-dlg", "mv-chans"); $("dlg-img").classList.add("hidden"); $("dlg-img").classList.remove("art"); $("dlg-img").dataset.key = "";
  $("dlg-title").textContent = title; $("dlg-sub").textContent = sub || "";
  fillList($("dlg-list"), entries);
  if (top() !== "dialog") S.layer.push("dialog");
  $("dialog").classList.remove("hidden");
}
function closeDialog() { dlg.back = null; S.layer = S.layer.filter((l) => l !== "dialog"); $("dialog").classList.add("hidden"); $("dlg-img").classList.add("hidden"); clearInterval(S.pairPoll); }

// this screen's colours: follow Setup's theme, or pick one just for this screen (kept in this browser)
function themeDialog() {
  const own = tbTheme.own(), def = S.settings.theme || "midnight";
  const set = (t) => { tbTheme.pick(t); closeDialog(); toast(`Theme: ${tbTheme.label(t || def)}`); };
  openDialog("Theme", "Colours for this screen. Setup › Settings › Screens sets the theme for every screen.", [
    { label: `Use the default (${tbTheme.label(def)})${own ? "" : "  ✓"}`, act: () => set("") },
    ...tbTheme.list.filter(([id]) => id !== "light")          // TV screens stay dark: text sits on pictures and video
      .map(([id, name]) => ({ label: `${name}${own === id ? "  ✓" : ""}`, act: () => set(id) })),
  ]);
}
// The other channels and event feeds showing the game that's on (Sports' places), looked up a moment
// after tuning so channel surfing doesn't ask; S.places: { key: gsKey of what it's for, game }.
function placesSoon() {
  clearTimeout(S.placesT); S.places = null;
  S.placesT = setTimeout(loadPlaces, 2500);
}
async function loadPlaces() {
  const ch = S.mode === "live" && curCh(), key = gsKey(ch);
  if (!key) return null;
  let r;
  try { r = await api(`/api/sports/places?${ch.feed ? `feed=${encodeURIComponent(ch.feed)}` : `ch=${encodeURIComponent(ch.number)}`}`); }
  catch (_) { return null; }
  if (gsKey(S.mode === "live" && curCh()) !== key) return null;        // changed channel meanwhile
  S.places = { key, game: r.game };
  return r.game;
}
// the places other than what's on now, as dialog entries (like the Sports screen's game picker)
function placeEntries(ch) {
  const g = S.places && S.places.key === gsKey(ch) && S.places.game;
  if (!g) return [];
  return gamePlaces(g, ch);
}
// a lineup channel with backup feeds is on, or a game that other channels / event feeds show too:
// the menu offers to switch between them
const liveAlts = () => {
  const ch = S.mode === "live" && curCh();
  return !!(ch && ((!S.feedCh && ch.alts > 0) || placeEntries(ch).length));
};
async function feedDialog() {
  const ch = curCh(); if (!ch) return;
  const key = gsKey(ch), isFeed = !!ch.feed;
  const [feeds, game] = await Promise.all([
    isFeed ? [] : api(`/api/channels/${ch.number}/feeds`).catch((e) => e),
    loadPlaces()]);
  if (gsKey(S.mode === "live" && curCh()) !== key) return;              // changed channel meanwhile
  const others = placeEntries(ch);
  if (feeds instanceof Error && !others.length) { toast(`Can't list the feeds: ${feeds.message}`); return; }
  const alts = Array.isArray(feeds) ? feeds : [];
  if (!isFeed && Array.isArray(feeds)) ch.alts = Math.max(0, alts.length - 1);   // Setup may have changed them since the channel list loaded
  const role = (f) => (f.alt ? `backup ${f.alt}` : "main feed");
  const own = alts.length > 1 ? alts : [];
  if (!own.length && !others.length) { toast(isFeed ? "Nothing else has this game" : "This channel has only one feed now"); return; }
  const pick = (f) => () => {
    closeDialog();
    if (f.alt === S.alt) return;
    toast(`${ch.number} ${ch.name}: ${role(f)}${f.source ? ` · ${f.source}` : ""}`);
    tune(S.byNum.get(ch.number), f.alt, true);
  };
  // playlist names often carry decorations ("##### NEWS #####"): leave those out
  const tidy = (n) => (n || "").replace(/#{2,}/g, " ").replace(/\s{2,}/g, " ").trim() || n;
  const entries = own.map((f) => {
    const tags = [f.alt === S.alt ? '<span class="ft on">▶ Watching</span>' : "",
                  f.status === "dead" ? '<span class="ft off">Failed last scan</span>' : ""].join("");
    return { cls: `feed${f.alt === S.alt ? " cur" : ""}`,
             html: `<span class="badge ${f.alt ? "bk" : "main"}">${f.alt ? `BACKUP ${f.alt}` : "MAIN"}</span>`
               + `<span class="fn">${esc(tidy(f.name))}</span>${tags}`,
             right: esc(f.source || ""), act: pick(f) };
  });
  if (others.length && own.length) others[0].cls = "sep";
  entries.push(...others);
  const what = game && game.name ? game.name : "this game";
  openDialog(`Switch feed · ${isFeed ? ch.name : `${ch.number} ${ch.name}`}`,
    own.length && others.length ? `Pick a feed of this channel, or another place showing ${what}. Setup › Channels sets which feed plays first.`
    : own.length ? "Pick a feed to watch it now. Setup › Channels sets which one plays first."
    : `${others.length === 1 ? "One other place has" : `${others.length} other places have`} ${what}. If this one doesn't work, try the next.`,
    entries);
  const cur = own.findIndex((f) => f.alt === S.alt);
  if (cur > 0) fillList($("dlg-list"), dlg.entries, cur);
}
function bufferDialog() {
  const cur = localStorage.getItem("tb.buffer");
  const set = (v) => {
    if (v === null) localStorage.removeItem("tb.buffer"); else localStorage.setItem("tb.buffer", v);
    closeDialog();
    toast(`Stream cache: ${bufSecs() ? bufSecs() + " seconds" : "Off"}`);
    if (S.mode === "live") { if (S.feedCh) { const f = S.feedCh; playFeed({ key: f.feed, name: f.name, group: f.group, logo: f.logo, kind: f.badge === "PPV" ? "ppv" : "events" }, true); } else if (S.idx >= 0) tune(S.idx, S.alt, true); }
    sendState(true);
  };
  const def = +(S.settings.stream_buffer || 0);
  openDialog("Stream cache", "Keeps more video in memory before and while playing, so a slow or hiccuping stream doesn't freeze. Bigger = smoother, but each channel change takes that long to start.", [
    { label: `Use the default (${def ? def + " seconds" : "Off"})${cur === null ? "  ✓" : ""}`, act: () => set(null) },
    ...BUFFERS.map((b) => ({ label: `${b ? b + " seconds" : "Off: fastest channel changes"}${cur !== null && +cur === b ? "  ✓" : ""}`, act: () => set(String(b)) })),
  ]);
}

async function pairDialog() {
  let p;
  try { p = await api("/api/pair/start", { method: "POST" }); }
  catch (e) {
    openDialog("Use a phone as the remote", "Pairing starts on the TunerBox PC: open TunerBox there, then Menu › Use a phone as the remote (or Setup › Phones).", [{ label: "OK", act: closeDialog }]);
    return;
  }
  const before = (await api("/api/pair/state").catch(() => ({ devices: [] }))).devices.length;
  openDialog(`Use a phone as the remote · code ${p.code.slice(0, 3)} ${p.code.slice(3)}`, `Scan with the phone's camera, or open ${p.address} and enter ${p.code.slice(0, 3)} ${p.code.slice(3)}`,
             [{ label: "Done", act: () => { api("/api/pair/cancel", { method: "POST" }).catch(() => {}); closeDialog(); } }]);
  if (p.qr) { $("dlg-img").src = p.qr; $("dlg-img").classList.remove("hidden"); }
  clearInterval(S.pairPoll);
  S.pairPoll = setInterval(async () => {
    const st = await api("/api/pair/state").catch(() => null);
    if (!st) return;
    if (st.devices.length > before) { closeDialog(); toast(`${st.devices[st.devices.length - 1].name} paired as a remote`, 4000); }
    else if (!st.active) { closeDialog(); toast("Pairing code expired"); }
  }, 1500);
}
$("dlg-list").addEventListener("click", (e) => { const li = e.target.closest("li"); if (li) dlg.entries[+li.dataset.i].act(); });

// what the DVR is doing with a show: {recording, rule} from the server, or null if it can't say
async function dvrStatus(num, p) {
  if (!dvrOn() || num == null) return null;
  try {
    const d = await api(`/api/recordings/for-program/${num}/${p.start}?stop=${p.stop}&title=${encodeURIComponent(p.title || "")}`);
    return d && typeof d === "object" && "recording" in d ? d : null;
  } catch (_) { return null; }
}
// why recording `id` failed ("" when it didn't, or the server can't say). /api/recordings: every TunerBox has it.
async function recFailure(id) {
  try {
    const r = (await api("/api/recordings")).find((y) => y.id === id);
    return r && r.status === "failed" ? (r.error || "the recording failed to start") : "";
  } catch (_) { return ""; }
}
// what the DVR is doing with a show from its recording list, for when /api/recordings/for-program can't say:
// "recording", "scheduled" or "". Needed for a show from /api/now (watching it, then Record), which has no `rec`.
async function recListed(num, p) {
  try {
    const r = (await api("/api/recordings")).find((y) => y.number === num && ["recording", "scheduled"].includes(y.status)
                                                    && y.start < p.stop && y.stop > p.start);
    return r ? r.status : "";
  } catch (_) { return ""; }
}
const fmtSize = (b) => (b >= 1e9 ? `${(b / 1e9).toFixed(1)} GB` : `${Math.max(1, Math.round(b / 1e6))} MB`);
const fmtMins = (s) => { const m = Math.max(0, Math.round(s / 60)); return m >= 60 ? `${m / 60 | 0} h ${m % 60} min` : `${m} min`; };
// the lines a dialog shows about it
function dvrStatusText(info, n0 = now()) {
  const r = info && info.recording, rule = info && info.rule, out = [];
  if (r && r.status === "recording") {
    const waiting = /^No connection free/.test(r.error || "");
    out.push(`● RECORDING NOW${waiting ? " (waiting for a connection)" : ""} · until ${fmtTime(r.rec_stop)}, ${fmtMins(r.rec_stop - n0)} left`);
    const more = [r.size ? `${fmtSize(r.size)} so far` : "", r.playlist ? `from ${r.playlist}` : ""].filter(Boolean);
    if (more.length) out.push(more.join(" · "));
    if (r.error) out.push(`⚠ ${r.error}`);
  } else if (r && r.status === "scheduled") {
    out.push(`⏺ Set to record · ${fmtDay(r.rec_start)} ${fmtTime(r.rec_start)} – ${fmtTime(r.rec_stop)}`
      + ` (${fmtMins(r.start - r.rec_start)} early, ${fmtMins(r.rec_stop - r.stop)} late)`);
    if (r.conflict) out.push(`⚠ CONFLICT: ${r.conflict}`);
  } else if (r) {
    out.push(`✓ Recorded${r.status === "cancelled" ? " (stopped early)" : ""}${r.size ? ` · ${fmtSize(r.size)}` : ""}`
      + (r.watched ? " · watched" : r.position > 60 ? ` · stopped at ${fmtDur(r.position)}` : ""));
    if (r.error) out.push(r.error);
  }
  if (rule) {
    out.push(["Series recording", rule.number == null ? "any channel" : `channel ${rule.number}`, rule.new_only ? "new episodes only" : "",
              rule.keep_last ? `keeps the newest ${rule.keep_last}` : "", rule.watched_days ? `deletes watched after ${rule.watched_days} day${rule.watched_days === 1 ? "" : "s"}` : ""]
      .filter(Boolean).join(" · "));
  }
  return out.join("\n");
}

// a show's dialog (OK on it in the guide or search): watch it, catch-up, On Demand, a reminder, favorites,
// and "Recording settings ›" into recordDialog
async function programDialog(ch, p) {
  const n0 = now();
  const sub = `${ch.number} ${ch.name}\n${fmtDay(p.start)} ${fmtTime(p.start)} – ${fmtTime(p.stop)}` + (p.subtitle ? `\n${p.subtitle}` : "");
  const entries = [];
  const ended = p.stop <= n0, cu = cuAvailable(ch, p, n0);
  if (p.start <= n0 && n0 < p.stop) entries.push({ label: "Watch now", act: () => { closeDialog(); G.close(); closeHome(); tune(S.byNum.get(ch.number)); } });
  if (cu) entries.push({ label: ended ? "↺ Watch (catch-up)" : "↺ Start over (from the beginning)", act: () => playCatchup(ch, p) });
  if (p.start > n0) {
    entries.push(findReminder(ch.number, p.start)
      ? { label: "🔕 Cancel reminder", act: () => { closeDialog(); toggleReminder(ch, p); } }
      : { label: "🔔 Remind me when it starts", act: () => { closeDialog(); toggleReminder(ch, p); } });
  }
  // "Recording settings ›" with what the DVR has for the show beside it: the guide's `rec` at first, then the
  // server's answer once it comes (so the dialog opens at once)
  const recSt = (status, rule) => ({ recording: "● Recording now", scheduled: "Set to record", done: "Recorded", cancelled: "Recorded" }[status] || (rule ? "Series" : ""));
  const recEntry = { label: "⏺ Recording settings ›", right: esc(recSt(p.rec)), act: () => recordDialog(ch, p, () => programDialog(ch, p)) };
  if (dvrOn() && !ended) entries.push(recEntry);
  entries.push({ label: S.favs.has(ch.number) ? `Remove ${ch.number} ${ch.name} from Favorites` : `★ Add ${ch.number} ${ch.name} to Favorites`,
                 act: () => { closeDialog(); toggleFav(ch); } });
  entries.push({ label: "Close", act: closeDialog });
  const gone = ended && !cu ? `\nThis show has ended${ch.catchup ? " and is no longer in the channel's archive" : ""}` : "";
  openDialog(p.title, sub + gone, entries);
  $("dlg-img").classList.add("art"); showArt($("dlg-img"), ch.number, p);
  const selected = () => Math.max(0, [...$("dlg-list").children].findIndex((li) => li.classList.contains("sel")));
  // the same movie or episode in On Demand: added under Watch now / Start over once the server finds it
  odForProgram(ch, p).then((m) => {
    const add = odProgramEntries(m, p);
    if (!add.length || top() !== "dialog" || dlg.entries !== entries) return;
    const sel = selected(), at = entries.findIndex((e) => !/^(Watch now|↺ )/.test(e.label));
    entries.splice(at < 0 ? 0 : at, 0, ...add);
    fillList($("dlg-list"), entries, sel >= at && at >= 0 ? sel + add.length : sel);
    if (gone && !m.show) $("dlg-sub").textContent = sub + "\nThis show has ended, but it's in On Demand";
  });
  const info = await dvrStatus(ch.number, p);
  if (!info || top() !== "dialog" || dlg.entries !== entries) return;
  const r = info.recording;
  recEntry.right = esc(recSt(r && r.status, info.rule));
  let sel = selected();
  if (!entries.includes(recEntry)) {          // an ended show: only when there's a recording of it to play
    if (!r || r.status === "scheduled") return;
    const at = entries.length - 2;            // before Favorites and Close
    entries.splice(at, 0, recEntry);
    if (sel >= at) sel++;
  }
  fillList($("dlg-list"), entries, sel);
}

// a show's recording settings (Record, R, or "Recording settings ›" in its dialog): what the DVR has for it
// and what can be done about it, nothing else. `back`: where Back goes (the show's dialog), else it closes.
async function recordDialog(ch, p, back) {
  const n0 = now();
  const info = await dvrStatus(ch.number, p);
  if (!info && dvrOn() && !p.rec) p = { ...p, rec: await recListed(ch.number, p) };
  const r = info ? info.recording : null, rule = info ? info.rule : null;
  const recLines = info ? dvrStatusText(info, n0) : "";
  const sub = `${ch.number} ${ch.name}\n${fmtDay(p.start)} ${fmtTime(p.start)} – ${fmtTime(p.stop)}` + (p.subtitle ? `\n${p.subtitle}` : "")
    + (recLines ? `\n\n${recLines}` : "");
  const ended = p.stop <= n0;
  // a movie (its guide category says Movie or Film, as for the guide's Movies filter): one recording, no series.
  // The guide sends `genre`; Record while watching gets the show from /api/now, which has only `category`.
  const movie = p.genre === "movies" || /movie|film/i.test(p.category || "");
  const redraw = () => { closeDialog(); G.forget(ch.number); if (top() === "guide") G.render(); };
  const rec = async (body, msg) => {
    try {
      const x = await api("/api/recordings", { method: "POST", body: { number: ch.number, start: p.start, ...body } });
      const clash = (x && x.conflicts) || [];
      // a show that's on now starts recording at once, and can fail at once (no stream mapped, disk full):
      // say so, rather than "scheduled" for a recording the guide and this dialog then leave out
      const failed = x && x.id && p.start <= now() ? await recFailure(x.id) : "";
      if (failed) toast(`Couldn't record ${p.title}: ${failed}`, 8000);
      else if (clash.length) toast(`${msg}. ⚠ ${clash.length > 1 ? `${clash.length} recordings won't get a connection. ` : ""}${clash[0]}`, 8000);
      else toast(msg);
    }
    catch (e) { toast(`Can't record: ${e.message}`); }
    redraw();
  };
  const stop = (id, msg) => async () => {
    try { await api(`/api/recordings/${id}`, { method: "DELETE" }); toast(msg); } catch (e) { toast(e.message); }
    redraw();
  };
  const entries = [];
  if (r && ["done", "cancelled"].includes(r.status)) {
    entries.push({ label: r.position > 60 && !r.watched ? `▶ Resume the recording from ${fmtDur(r.position)}` : "▶ Play the recording",
                   act: () => { closeDialog(); G.close(); closeHome(); playRecording(r, r.watched ? 0 : r.position); } });
  }
  if (ended) {
    // already aired: nothing to record
  } else if (r && r.status === "recording") {
    entries.push({ label: "■ Stop recording (keep what's recorded)", act: stop(r.id, `Recording stopped: ${p.title}`) });
  } else if (r && r.status === "scheduled") {
    entries.push({ label: "Cancel this recording", act: stop(r.id, "Recording cancelled") });
  } else if (!info && p.rec) {            // couldn't ask the server: what the guide says
    entries.push({ label: "Cancel this recording", act: async () => {
      const recs = await api("/api/recordings");
      const x = recs.find((y) => y.number === ch.number && ["recording", "scheduled"].includes(y.status)
                               && y.start < p.stop && y.stop > p.start);
      if (x) await api(`/api/recordings/${x.id}`, { method: "DELETE" });
      toast("Recording cancelled"); redraw();
    } });
  } else if (!(r && r.status === "done")) {
    // stopped earlier while it's still on: the server adds the rest to what it has (dvr.record_program)
    entries.push(r && r.status === "cancelled"
      ? { label: "⏺ Resume recording (adds to what's recorded)", act: () => rec({}, `Recording resumed: ${p.title}`) }
      : { label: movie ? "Record this movie" : "Record this episode", act: () => rec({}, `Recording scheduled: ${p.title}`) });
  }
  if (rule) {
    entries.push({ label: "Series settings…", act: () => dvRetention({ rule_id: rule.id }, redraw) });
    entries.push({ label: `Stop recording new episodes of ${rule.title}`, act: async () => {
      try { await api(`/api/rules/${rule.id}`, { method: "DELETE" }); toast(`Series recording cancelled: ${rule.title}`); } catch (e) { toast(e.message); }
      redraw();
    } });
  } else if (!ended && !movie) {
    entries.push({ label: "Record series (this channel)", act: () => rec({ series: true }, `Series recording set: ${p.title}`) });
    entries.push({ label: "Record series (new episodes, any channel)", act: () => rec({ series: true, new_only: true, any_channel: true }, `Series recording set: ${p.title}`) });
  }
  if (!entries.length) { toast(ended ? "This show has ended: there's nothing to record" : "Nothing to record"); return; }
  entries.push(back ? { label: "Back", act: back } : { label: "Close", act: closeDialog });
  openDialog(`⏺ ${p.title}`, sub, entries);
  if (back) dlg.back = back;
  $("dlg-img").classList.add("art"); showArt($("dlg-img"), ch.number, p);
}

// menu, in groups: { head } entries are the group titles ("" = just a dividing line), skipped by the highlight.
// homeOff: only when Home is turned off in Setup; otherwise Home's shortcuts (and V in the guide) reach them,
// and leaving them out keeps the menu short enough not to scroll.
const MENU = [
  // while one of your own titles plays: its audio tracks and subtitles (47-tracks.js)
  { head: "This title", av: true },
  { get label() { return `Audio: ${avAudioLabel()}`; }, av: "audio", act: () => { closeMenu(); pickAudio(); } },
  { get label() { return `Subtitles: ${S.vod && S.vod.sub ? S.vod.sub.label : "Off"}`; }, av: "subs", act: () => { closeMenu(); pickSubs(); } },
  { head: "Watch" },
  { label: "Home", needsHome: true, act: () => { closeMenu(); openHome(); } },
  { label: "TV Guide", act: () => { closeMenu(); G.open(); } },
  { label: "★ Favorites guide", homeOff: true, act: () => { closeMenu(); G.open(true); } },
  { label: "On Demand (movies & TV shows)", homeOff: true, feat: "vod", act: () => { closeMenu(); openOD(); } },
  { label: "Sports & Events", homeOff: true, act: () => { closeMenu(); openSports(); } },
  { label: "Search", homeOff: true, act: () => { closeMenu(); openSearch(); } },
  { label: "My Recordings (DVR)", homeOff: true, feat: "dvr", act: () => { closeMenu(); openDvr(); } },
  { head: "This channel",
    get headHtml() {
      const ch = cuLive() && curCh();
      return ch ? `This channel <span class="cu-head">· &#8634; Catch-up: ${cuDaysText(ch).toLowerCase()}</span>` : "";
    } },
  { get label() {
      const ch = S.mode === "live" && curCh();
      if (!ch || ch.feed) return "Add to Favorites (tune to a channel first)";
      return S.favs.has(ch.number) ? `Remove ${ch.number} ${ch.name} from Favorites` : `★ Add ${ch.number} ${ch.name} to Favorites`;
    },
    act: () => { const ch = S.mode === "live" && curCh(); closeMenu(); if (ch) toggleFav(ch); else toast("Tune to a channel first"); } },
  { get label() {
      const ch = cuLive() && curCh();
      return `↺ Start this show over${ch ? ` (or a show from the last ${cuDaysText(ch).toLowerCase()} in the Guide)` : ""}`;
    }, catchup: true, act: () => { closeMenu(); startOver(); } },
  { liveAlts: true, label: "Switch feed", act: () => { closeMenu(); feedDialog(); } },
  { label: "Game stats & live scores (X)", act: () => { closeMenu(); openStats(); } },
  { label: "Open in VLC / mpv (copy the stream address)", notPhone: true, act: async () => {
    const ch = curCh(); if (!ch) return;
    const url = ch.feed ? `${location.origin}/api/feed/stream?key=${encodeURIComponent(ch.feed)}` : `${location.origin}/api/stream/${ch.number}`;
    // navigator.clipboard only exists on https or this PC: on a plain-http LAN address use the old way
    let ok = false;
    try { await navigator.clipboard.writeText(url); ok = true; } catch (_) {
      const ta = document.createElement("textarea");
      ta.value = url; ta.setAttribute("readonly", ""); ta.style.cssText = "position:fixed;top:0;left:0;opacity:0";
      document.body.appendChild(ta); ta.select();
      try { ok = document.execCommand("copy"); } catch (_) {}
      ta.remove();
    }
    toast(ok ? `Stream URL copied: ${url}` : `Stream URL: ${url}`, 6000); closeMenu();
  } },
  { head: "Settings" },
  { get label() { return `Sleep timer & screensaver: ${sleepOn() ? plural(sleepH(), "hour") : "sleep off"} · ${saverOn() ? plural(saverM(), "min") : "saver off"}`; },
    act: () => { closeMenu(); sleepDialog(); } },
  { get label() { const b = bufSecs(); return `Stream cache: ${b ? b + " seconds" : "Off"}${localStorage.getItem("tb.buffer") === null ? " (default)" : " (this screen)"}`; },
    act: () => { closeMenu(); bufferDialog(); } },
  { needsTs: true, get label() { return `Pause live TV (Space): ${tsOwnOff() ? "Off" : `On, up to ${TS.min} min`} (this screen)`; },
    act: () => { closeMenu(); tsToggleOwn(); } },
  { id: "sstats", get label() { return `Stream stats: ${ssOn() ? ssWhere() : "Off"} (this screen)`; },
    act: () => { toggleStreamStats(); renderMenu(menuShown.indexOf(MENU_SSTATS)); } },
  { id: "cc", get label() { return `Closed captions (C): ${CC.on ? "On" : "Off"} (this screen)`; },
    act: () => { toggleCaptions(); renderMenu(menuShown.indexOf(MENU_CC)); } },
  { get label() { return `Live captions early: ${ccEarlyText()} (this screen)`; }, act: () => { closeMenu(); ccEarlyDialog(); } },
  { id: "homestart", needsHome: true, get label() { return `Start on Home: ${homeAtStart() ? "On" : "Off"} (this screen)`; },
    act: () => { try { localStorage.setItem("tb.homeStart", homeAtStart() ? "0" : "1"); } catch (_) {} renderMenu(menuShown.indexOf(MENU_HOMESTART)); } },
  { get label() { const own = tbTheme.own(); return `Theme: ${tbTheme.label(own || S.settings.theme)}${own ? " (this screen)" : " (default)"}`; },
    act: () => { closeMenu(); themeDialog(); } },
  { label: "Remote control setup", notPhone: true, act: () => { closeMenu(); openRemote(); } },
  { label: "Use a phone as the remote…", notPhone: true, act: () => { closeMenu(); pairDialog(); } },
  { id: "full", label: "Full screen", act: () => { toggleFull(); closeMenu(); } },
  { head: "Channels & guide" },
  { label: "Channel Setup (playlists, lineup, guide)", act: openSetup },
  { label: "Rescan channels", act: async () => { await api("/api/jobs/scan", { method: "POST" }); toast("Scanning channels in the background…"); closeMenu(); watchJob(); } },
  { label: "Refresh TV guide", act: async () => { await api("/api/jobs/epg", { method: "POST" }); toast("Updating guide in the background…"); closeMenu(); watchJob(); } },
  { head: "" },
  { label: "Turn off", act: () => { closeMenu(); powerOff(); } },
];
const MENU_HOMESTART = MENU.find((e) => e.id === "homestart");
const MENU_SSTATS = MENU.find((e) => e.id === "sstats");
const MENU_CC = MENU.find((e) => e.id === "cc");
// Android app: switch to another TunerBox PC (in place of Full screen)
if (window.TunerBoxApp) MENU.splice(MENU.findIndex((e) => e.id === "full"), 1, { label: "Change TunerBox server", act: () => window.TunerBoxApp.changeServer() });
// the entries shown right now: phones leave out the ones that only make sense on a TV / PC, and a
// group title goes when nothing is left under it
let menuShown = MENU;
function renderMenu(sel) {
  if (sel === undefined || sel < 0 || menuShown[sel].head !== undefined) sel = menuShown.findIndex((e) => e.head === undefined);
  fillList($("menu-list"), menuShown.map((e) => (e.head !== undefined ? { cls: e.head ? "hdr" : "hdr line", html: e.headHtml || esc(e.head) } : e)), sel);
}
function openMenu() {
  hideBanner();
  const t = S.mode === "vod" && S.vod && S.vod.tracks;
  const avOn = (e) => !e.av || (t && (e.av === true || (e.av === "audio" ? t.audio.length > 1 : t.subs.length > 0)));
  const items = MENU.filter((e) => avOn(e) && !(e.catchup && !cuLive()) && !(e.liveAlts && (!liveAlts() || S.mv.focus > 1)) && !(isPhone() && e.notPhone) && !(e.needsHome && !homeEnabled()) && !(e.needsTs && !(TS.min > 0)) && !(e.homeOff && homeEnabled()) && featOn(e));
  menuShown = items.filter((e, i) => e.head === undefined || (items[i + 1] && items[i + 1].head === undefined));
  renderMenu();
  S.layer.push("menu"); $("menu").classList.remove("hidden", "two");
  // still too tall for this screen (a short window, or Home off): two columns instead of scrolling
  const l = $("menu-list");
  if (!isPhone() && l.scrollHeight > l.clientHeight + 2) $("menu").classList.add("two");
  l.scrollTop = 0;
  menuOnDemand();
}
// the show on now, in On Demand: its entries go into This channel (under Start over) once the server finds
// it. The on-screen controls' On Demand button has the same choices, but keyboards and TV remotes need these.
async function menuOnDemand() {
  const ch = S.mode === "live" && curCh(), shown = menuShown;
  if (!ch || ch.feed || !vodOn()) return;
  let d;
  try { d = await nowNext(ch.number); } catch (_) { return; }
  const add = odProgramEntries(d.now && await odForProgram(ch, d.now), d.now);
  if (!add.length || top() !== "menu" || menuShown !== shown || curCh() !== ch) return;
  const head = shown.findIndex((e) => e.head === "This channel");
  if (head < 0) return;
  const cu = shown.findIndex((e) => e.catchup), at = (cu > head ? cu : head) + 1;
  const sel = Math.max(0, [...$("menu-list").children].findIndex((li) => li.classList.contains("sel")));
  menuShown = [...shown.slice(0, at), ...add, ...shown.slice(at)];
  renderMenu(sel >= at ? sel + add.length : sel);
  const l = $("menu-list");
  if (!isPhone() && l.scrollHeight > l.clientHeight + 2) $("menu").classList.add("two");
}
// two columns: ◀ ▶ go across to the item at about the same height in the other column
function menuAcross(k) {
  if (!$("menu").classList.contains("two")) return false;
  const items = [...$("menu-list").querySelectorAll("li:not(.hdr)")], cur = $("menu-list").querySelector("li.sel");
  if (!cur) return false;
  const others = items.filter((li) => (k === "ArrowRight" ? li.offsetLeft > cur.offsetLeft : li.offsetLeft < cur.offsetLeft));
  if (!others.length) return true;
  const to = others.reduce((a, b) => (Math.abs(b.offsetTop - cur.offsetTop) < Math.abs(a.offsetTop - cur.offsetTop) ? b : a));
  cur.classList.remove("sel"); to.classList.add("sel");
  return true;
}
function closeMenu() { S.layer = S.layer.filter((l) => l !== "menu"); $("menu").classList.add("hidden"); }
$("menu-list").addEventListener("click", (e) => { const li = e.target.closest("li"); const it = li && menuShown[+li.dataset.i]; if (it && it.act) it.act(); });

async function watchJob() {
  for (;;) {
    await new Promise((r) => setTimeout(r, 3000));
    const j = await api("/api/jobs");
    if (!j.running) {
      toast(j.message || "Done", 6000);
      await loadChannels(); G.cache.clear(); S.nowCache.clear();
      if (S.mode === "empty" && S.channels.length) tune(0);
      if (top() === "guide") G.render();
      return;
    }
  }
}

// a recorded show: resume, play, delete. `after` runs once it's deleted (redraw the list it came from)
function recDialog(r, after) {
  const resume = !r.watched && r.position > RESUME_MIN;
  const play = (from) => () => { closeDialog(); closeDvr(); playRecording(r, from); };
  const entries = [];
  if (resume) entries.push({ label: `Resume from ${fmtDur(r.position)}`, act: play(r.position) });
  entries.push({ label: resume ? "Play from the beginning" : "Play", act: play(0) });
  entries.push({ label: "Delete recording", act: async () => {
    try { await api(`/api/recordings/${r.id}?delete=1`, { method: "DELETE" }); } catch (e) { toast(`Can't delete: ${e.message}`); }
    closeDialog(); after();
  } });
  entries.push({ label: "Close", act: closeDialog });
  openDialog(r.title, `${r.number} ${r.channel_name || ""}\n${fmtDay(r.start)} ${fmtTime(r.start)} – ${fmtTime(r.stop)}`
    + (resume ? `\nYou stopped at ${fmtDur(r.position)}` : r.watched ? "\nWatched" : "") + (r.error ? "\n" + r.error : ""), entries);
  $("dlg-img").classList.add("art"); recArt($("dlg-img"), r);
}

function playRecording(r, from = 0) {
  vodLeave(); recLeave(); closeHome();
  destroyPlayer(); hideStatic(); hideBanner();
  S.mode = "playback"; mvStop();
  if (from > 0) video.addEventListener("loadedmetadata", () => { if (S.rec === r) video.currentTime = from; }, { once: true });
  if (r.file.endsWith(".ts") && window.mpegts) {
    S.player = mpegts.createPlayer({ type: "mpegts", isLive: false, url: `${location.origin}/api/recordings/${r.id}/file` });
    S.player.attachMediaElement(video); S.player.load(); S.player.play();
  } else {
    video.src = `/api/recordings/${r.id}/file`; video.play().catch(() => {});
  }
  $("pb-title").textContent = r.title + (r.subtitle ? ` · ${r.subtitle}` : "");
  S.rec = r;
  clearInterval(S.recSaveT); S.recSaveT = setInterval(recSave, 15000);
  showPlaybackBar();
}
// where playback of a recording got to, on the server, so any screen can resume it
function recSave(ended) {
  const r = S.rec, d = video.duration;
  if (!r || S.mode !== "playback" || !isFinite(d) || !d) return;
  const pos = ended ? d : video.currentTime;
  if (pos < 5) return;
  r.position = Math.round(pos); r.duration = Math.round(d);
  fetch(`/api/recordings/${r.id}/progress`, { method: "POST", headers: { "Content-Type": "application/json" }, keepalive: true,
                                              body: JSON.stringify({ position: pos, duration: d }) }).catch(() => {});
}
function recLeave(ended) { if (S.rec) recSave(ended); clearInterval(S.recSaveT); S.rec = null; }
// Info on a recording: the banner, filled from the recording instead of the live guide
function recInfo(full = false) {
  const r = S.rec; if (!r) return;
  const ch = S.channels[S.byNum.get(r.number)] || {};
  $("b-num").textContent = r.number; $("b-name").textContent = r.channel_name || ch.name || "";
  const logo = $("b-logo");
  if (ch.logo) { logo.src = safePic(ch.logo); logo.style.display = ""; } else logo.style.display = "none";
  recArt($("b-art"), r); $("b-art").dataset.ch = "";          // the live banner picks its own picture again
  $("b-title").textContent = r.title || "Recording";
  $("b-flags").innerHTML = '<span class="flag rec">RECORDING</span>';
  $("b-sub").textContent = [r.episode, r.subtitle].filter(Boolean).join("  ·  ");
  $("b-time").textContent = `Recorded ${fmtDay(r.start)}  ${fmtTime(r.start)} – ${fmtTime(r.stop)}`;
  const d = video.duration || 0;
  $("b-progress").style.width = d ? `${video.currentTime / d * 100}%` : "0";
  $("b-desc").textContent = r.descr || "";
  $("b-next-l").textContent = "Watched:";
  $("b-next").textContent = d ? `${fmtDur(video.currentTime)} of ${fmtDur(d)}` : "—";
  const b = $("banner"); b.classList.toggle("full", full); b.classList.remove("hidden");
  clearTimeout(S.bannerTimer); S.bannerTimer = setTimeout(hideBanner, full ? 12000 : 6000);
}
let pbTimer;
function showPlaybackBar() {
  hideBanner();                 // the bar and the info banner share the bottom of the screen
  $("playback").classList.remove("hidden");
  clearTimeout(pbTimer);
  pbTimer = setTimeout(function hide() {               // not while it's dragged or pointed at
    if ((S.mode === "playback" || tsActive()) && pbHeld()) { pbTimer = setTimeout(hide, 1500); return; }
    if (tsActive() && video.paused) return;             // a paused live channel keeps its bar up
    $("playback").classList.add("hidden");
  }, 4000);
}
const fmtDur = (s) => { s = Math.max(0, s | 0); const h = s / 3600 | 0, m = (s % 3600) / 60 | 0, x = s % 60; return (h ? h + ":" : "") + String(m).padStart(h ? 2 : 1, "0") + ":" + String(x).padStart(2, "0"); };
video.addEventListener("timeupdate", () => {
  if (S.mode !== "playback" || pbScrub) return;      // not while the bar is being dragged
  const d = video.duration || 0;
  $("pb-progress").style.width = d ? `${video.currentTime / d * 100}%` : "0";
  $("pb-time").textContent = `${fmtDur(video.currentTime)} / ${fmtDur(d)}${video.paused ? "   ❚❚ Paused" : ""}`;
});
video.addEventListener("ended", () => { if (S.mode === "playback") { recLeave(true); backToLive(); } });
function backToLive() { $("playback").classList.add("hidden"); hideBanner(); recLeave(); destroyPlayer(); if (S.idx >= 0) tune(S.idx); }

