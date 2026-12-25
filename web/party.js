/* The owner's side of a watch party, in the player's bar of anime and west (the same file in both repos: change one,
   copy it). It tells the watch host what this page plays, so that people with the link see the same. The party belongs
   to the owner, not to a page: the next player opened in this browser goes on with it. Guest links have no party.

   Party.attach({slot, tone, media, state})   a player is open: slot is where the button goes, tone its class.
       media()   {kind: "file", url, hls, tracks, title, sub} or {kind: "embed", url (with "{t}" for the start), live, sandbox, referrer, title, sub}; null: not yet
       state()   {t, playing, rate}; {t: null}: this player tells nothing (then the owner gets a pause button for the guests)
       note()    what to know about this player's sync, or ""
       ready     a promise of true when this visitor is the owner
   Party.poke()     something changed: say so now
   Party.detach()   the player is closed
   Party.on         a party goes on from this page */
"use strict";
window.Party = (() => {
    const known = /^(west|anime)\./, able = known.test(location.hostname);
    const HOST = "https://" + location.host.replace(known, "watch.");
    const tab = Array.from(crypto.getRandomValues(new Uint8Array(12)), (x) => x.toString(16).padStart(2, "0")).join("");
    const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
    const css = `.pty-wrap{position:relative;display:inline-flex}
.pty{position:fixed;z-index:60;width:min(330px,calc(100vw - 24px));padding:14px;background:var(--panel);border:1px solid var(--line);border-radius:14px;box-shadow:0 20px 50px rgba(0,0,0,.6);color:var(--text);font-size:14px;line-height:1.45;text-align:left}
.pty h4{margin:0 0 8px;font-size:14px}.pty p{margin:0 0 10px;color:var(--text-2);font-size:13px}.pty .row{display:flex;gap:8px;margin-bottom:10px}
.pty input{flex:1;min-width:0;height:38px;padding:0 10px;border:1px solid var(--line);border-radius:10px;background:var(--bg);color:var(--text-2);font:13px var(--font)}
.pty button{min-height:38px;padding:0 14px;border:1px solid var(--line);border-radius:999px;background:var(--panel-2);color:var(--text);font:600 13.5px var(--font);cursor:pointer}
.pty button:hover{background:var(--hover)}.pty button.go{background:var(--accent);border-color:var(--accent);color:var(--on-accent)}.pty button.end{color:var(--bad)}
.pty-btn.pty-on{color:var(--accent)!important}`;
    const ICON = '<svg class="i" viewBox="0 0 24 24"><circle cx="9" cy="8" r="3.2"/><path d="M3 19c.6-3.4 3-5 6-5s5.400 1.600 6 5M16 5.300a3.200 3.200 0 0 1 0 5.400M17.500 14.300c2 .7 3.200 2.300 3.500 4.700"/></svg>';
    let src = null, key = "", party = { on: false }, btn = null, sheet = null, queue = Promise.resolve(), timer = 0, beat = 0, lag = 0, held = false, trouble = false, count = 0, leaving = 0;
    let last = null, claim = false;   // what was last told; a party of this browser that this page has yet to take over

    const here = () => party.on && party.here;
    const playing = () => { const s = src?.media() && src.state(); return !!s && (s.playing || s.t === null); };
    const link = () => `${HOST}/#${party.token}`;

    async function call(options) {
        const r = await fetch(HOST + "/host", { credentials: "include", cache: "no-store", referrerPolicy: "no-referrer", signal: AbortSignal.timeout?.(8000), ...options });
        const d = await r.json().catch(() => ({}));
        if (!r.ok) throw Object.assign(new Error("The watch party cannot be reached. Try again."), { status: r.status });
        return d;
    }
    async function look() {   // the gateway vouches for the owner on a GET only: it gives the key the POSTs need
        const d = await call({});
        key = d.key;
        party = { ...d, here: d.on && d.token === party.token && here() };
    }
    /** What is told, one after another so that an older word never lands on a newer one. */
    function tell(op, take = false) {
        const mine = src, rest = op === "rest" && last;   // rest: the player closed, everyone waits where it was
        if (rest) op = "play";
        return queue = queue.catch(() => {}).then(async () => {
            if (op === "play" && src !== mine && !rest) return;
            if (!key) await look();
            for (let again = 0; ; again++) {
                const body = { op, tab, key, n: ++count };
                if (rest) Object.assign(body, { media: rest.media, playing: false, rate: rest.rate, t: rest.t || 0 });
                else if (op !== "end") {
                    // Between two episodes there is nothing to show yet: everyone waits where the last one was.
                    const media = mine.media();
                    if (!media && !last) return;
                    const s = media ? mine.state() : { ...last, playing: false }, blind = s.t === null, playing = blind ? !held : s.playing;
                    last = { media: media || last.media, t: s.t, rate: s.rate || 1 };
                    Object.assign(body, { take, media: last.media, playing, rate: last.rate, t: Math.max(0, (s.t || 0) + (playing && !blind ? lag * last.rate : 0)) });
                }
                const sent = performance.now();
                try {
                    const d = await call({ method: "POST", headers: { "Content-Type": "text/plain" }, body: JSON.stringify(body) });   // plain: no question to the server before it
                    lag = Math.min(1, (performance.now() - sent) / 2000);
                    party = d; trouble = claim = false; draw();
                    return;
                } catch (e) {
                    if (e.status !== 403 || again) { trouble = true; draw(); throw e; }
                    await look();
                }
            }
        });
    }
    function poke() {
        if (!here() && !claim || timer) return;
        timer = setTimeout(() => { timer = 0; if (src && (here() || claim && src.media())) tell("play", claim).catch(() => {}); }, 60);
    }
    function goodbye() {
        clearTimeout(leaving);
        if (!here()) return;
        try { navigator.sendBeacon(HOST + "/host", JSON.stringify({ op: "leave", tab, key, n: ++count })); } catch {}
        party = { ...party, here: false };
    }

    // ---- the button and its sheet ----
    function draw() {
        if (!btn) return;
        btn.classList.toggle("pty-on", here());
        btn.querySelector(".lbl").textContent = here() ? `Party (${party.guests})` : "Watch party";
        btn.title = here() ? "Watch party: on" : "Watch party";
        if (sheet) fill();
    }
    function fill(copied = false) {
        const elsewhere = party.on && !party.here;
        const note = src?.note?.() || "", blind = src?.state().t === null;
        const html = (here()
            ? `<h4>Watch party: ${party.guests ? `${party.guests} watching` : "nobody here yet"}</h4><div class="row"><input readonly value="${esc(link())}" aria-label="Link"><button data-do="copy" class="go">${copied ? "Copied" : "Copy"}</button></div>`
                + `<p>Up to ${party.most} people, no account needed. They follow what you play, here and on ${/^west/.test(location.hostname) ? "Anime" : "West"}. It ends 15 minutes after you close the player.</p>`
            : elsewhere ? `<h4>Watch party</h4><p>It is going on in another window or device.</p>`
            : `<h4>Watch party</h4><p>Share a link and people watch along. You pause, skip and pick what is next.</p>`)
            + (note ? `<p>${esc(note)}</p>` : "") + (trouble ? `<p>The party cannot be reached right now.</p>` : "")
            + `<div class="row" style="margin:0">${here() ? (blind ? `<button data-do="hold">${held ? "Resume for guests" : "Pause for guests"}</button>` : "") : `<button data-do="start" class="go">${elsewhere ? "Move it here" : "Start and copy the link"}</button>`}`
            + (party.on ? `<button data-do="end" class="end">End party</button>` : "") + `</div>`;
        if (sheet.dataset.html === html) return;
        const focus = sheet.contains(document.activeElement) ? document.activeElement.dataset.do : null;
        sheet.innerHTML = html; sheet.dataset.html = html;
        if (focus) (sheet.querySelector(`[data-do="${focus}"]`) || sheet.querySelector("button"))?.focus();
        const at = btn.getBoundingClientRect(), h = sheet.offsetHeight, w = sheet.offsetWidth;
        sheet.style.left = Math.max(12, Math.min(innerWidth - w - 12, at.right - w)) + "px";
        sheet.style.top = (at.bottom + 8 + h < innerHeight ? at.bottom + 8 : Math.max(12, at.top - h - 8)) + "px";
    }
    function close() { sheet?.remove(); sheet = null; }
    async function copy() {
        try { await navigator.clipboard.writeText(link()); } catch { const i = sheet?.querySelector("input"); i?.select(); try { document.execCommand("copy"); } catch {} }
        if (sheet) { fill(true); setTimeout(() => sheet && fill(), 1500); }
    }
    async function press(what) {
        try {
            if (what === "copy") return await copy();
            if (what === "hold") { held = !held; await tell("play"); }
            if (what === "end") { await tell("end"); close(); }
            if (what === "start") {
                if (!src?.media()) { trouble = false; sheet.querySelector("p").textContent = "Wait until the video has started, then try again."; return; }
                held = false;
                await tell("start", true);
                if (here()) await copy();
            }
        } catch { if (sheet) fill(); }
    }
    function open() {
        if (sheet) return close();
        sheet = document.createElement("div");
        sheet.className = "pty";
        sheet.addEventListener("click", (e) => { e.stopPropagation(); const b = e.target.closest("[data-do]"); if (b) press(b.dataset.do); else if (e.target.matches("input")) e.target.select(); });
        document.body.append(sheet);
        fill();
        look().then(draw, () => {});
    }
    addEventListener("keydown", (e) => { if (e.key === "Escape" && sheet) { e.stopImmediatePropagation(); close(); btn?.focus(); } }, true);
    addEventListener("pointerdown", (e) => { if (sheet && !sheet.contains(e.target) && !btn?.contains(e.target)) close(); }, true);
    addEventListener("pagehide", goodbye);
    addEventListener("pageshow", (e) => { if (e.persisted && src) resume(); });

    /** A player has opened: does a party from this browser go on here? */
    async function resume() {
        const mine = src;
        try { await look(); } catch (e) { if (e.status !== 404) return; btn?.remove(); btn = null; return; }   // 404: not the owner
        if (src !== mine) return;
        claim = party.on && party.mine;
        draw(); poke();
    }
    async function attach(next) {
        if (!able) return;
        close();
        clearTimeout(leaving);
        src = next; held = claim = false;
        if (!here()) last = null;
        if (!(await Promise.resolve(next.ready).catch(() => false)) || src !== next) return;
        if (!document.getElementById("pty-css")) { const s = document.createElement("style"); s.id = "pty-css"; s.textContent = css; document.head.append(s); }
        btn?.remove();
        btn = document.createElement("button");
        btn.type = "button"; btn.className = `${next.tone || ""} pty-btn`.trim();
        btn.innerHTML = `${ICON}<span class="lbl"></span>`;
        btn.setAttribute("aria-label", "Watch party");
        btn.addEventListener("click", open);
        next.slot().prepend(btn);
        draw();
        resume();
        clearInterval(beat);
        beat = setInterval(() => {
            // Another tab of this browser took the party over and has closed: it goes on here, if something plays.
            if (!here() && party.on && party.mine && !claim) look().then(() => { claim = party.on && party.mine && party.away && playing(); draw(); poke(); }, () => {});
            else poke();
        }, 5000);
    }
    function detach() {
        if (!src) return;
        close();
        // Often the next player opens at once (another title, another source): only then has nobody left.
        if (here() && last) {
            const s = src.media() && src.state();
            if (s && s.t !== null) last.t = s.t;
            tell("rest").catch(() => {});
            leaving = setTimeout(goodbye, 10000);
        } else goodbye();
        src = null; claim = false; clearInterval(beat); btn?.remove(); btn = null;
    }
    return { attach, detach, poke, get on() { return here(); } };
})();
