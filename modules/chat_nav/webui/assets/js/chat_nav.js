/* -- AI GENERATED CODE (deepseek-v4.1-flash-1017-maya-s) :: 2026-11-01 harness:OpenLumara
   chat_nav: one search engine, two views.

   store chatNav      - index, query, filters, hits, jumping (shared)
   component panel    - sidebar outline + hit list (sidebars/chat_nav.html)
   component findbar  - floating Ctrl+F bar (chat/index.html, below_header)

   The chat keeps only a window of turns in memory (Alpine.store('chat')
   .turnHistory, from turnStart), which is why the browser's own find cannot
   reach the rest of a long session. Searching works on what is loaded, or on
   the whole chat when ALL pages it in; a jump fetches the one page holding the
   target, installs it through the chat store and places the turn directly.

   block  = one user message or one whole assistant chain (a turn).
   record = a piece of a block tagged with a kind; the chips pick which kinds
   count as a match.

   a query is matched as the string you typed, one hit per occurrence, the way
   the browser's own find works. two word-mode switches sit beside the kind
   chips: "AND" loosens the query to all-words - every word must appear in the
   message, and the hit is then the message, placed on the tightest run of text
   holding them all - and "MD" ignores the emphasis markers markdown renders
   away, so a phrase can span **bold** or _italics_ the way the page reads. */

const CHAT_NAV_CHIPS = [
    { kind: "user", label: "You", hint: "your own messages" },
    { kind: "answer", label: "AI", hint: "the assistant's final answers" },
    { kind: "process", label: "Step", hint: "reasoning and intermediate narration (noisy)" },
    { kind: "tools", label: "Tool", hint: "tool calls and tool results (noisy)" },
    { kind: "commands", label: "Cmd", hint: "slash commands and system notices" }
];

// chips group the six record kinds into five buttons
const RECORD_CHIP = {
    user: "user",
    answer: "answer",
    process: "process",
    tool_call: "tools",
    tool_result: "tools",
    command: "commands"
};

// user/answer hits already show their role on the left, so they carry no label
const RECORD_LABEL = {
    user: "",
    answer: "",
    process: "Step",
    tool_call: "Call",
    tool_result: "Result",
    command: "Cmd"
};

// per-turn cache: mergeTurnHistory() reuses unchanged turn objects across
// reloads and streams, so keying by object identity means only the turn that
// actually changed gets re-flattened. live turns are never cached.
const _turnCache = new WeakMap();

// heavy data stays out of Alpine's reactive proxy: blocks carry their records
const _index = { blocks: [] };

// outline state (panel only), kept outside reactivity so the indexing effect
// cannot depend on it and re-trigger itself
const _view = { active: 0, from: -1, to: -1, renderedGen: -1, query: "" };

// full-history cache for the outline, outside reactivity like _index/_view:
// core only keeps a window of turns in memory now (stores/chat.js turnStart,
// turnPageSize), so the rest of the chat is paged in through /api/chat/turns.
const _all = { chatId: "", turns: [], loading: false };

// the current hits grouped by the message (or block) they belong to, so one
// paint cycle can cover every match that is on screen right now
const _groups = { messages: new Map(), blocks: new Map() };

function flattenContent(content) {
    if (typeof content === "string") return content;
    if (!Array.isArray(content)) return "";

    const parts = [];
    for (const block of content) {
        // image/attachment blocks are not text; never index their payload
        if (block && block.type === "text" && typeof block.text === "string") {
            parts.push(block.text);
        }
    }
    return parts.join("\n");
}

function asText(value) {
    if (typeof value === "string") return value;
    if (value === undefined || value === null) return "";
    try {
        return JSON.stringify(value);
    } catch (error) {
        return String(value);
    }
}

function condense(text, limit = 90) {
    const flat = text.replace(/\s+/g, " ").trim();
    return flat.length > limit ? flat.slice(0, limit - 1) + "…" : flat;
}

// bold and italic markers are rendered away, so they must not stand between you
// and a match: * is always dropped, _ only when it is a marker - between two
// letters or digits it belongs to the word (chat_nav, user_modules).
function stripEmphasis(text) {
    if (!text.includes("*") && !text.includes("_")) return text;

    const word = /[\p{L}\p{N}]/u;
    let out = "";

    for (let i = 0; i < text.length; i++) {
        const character = text[i];

        if (character === "*") continue;
        if (character === "_") {
            const before = text[i - 1] || "";
            const after = text[i + 1] || "";
            if (!(word.test(before) && word.test(after))) continue;
        }

        out += character;
    }

    return out;
}

// the text a record is searched in: lowercased, with every run of whitespace
// collapsed to one space - what the rendered page shows, and therefore what the
// browser's own find matches. `plain` (the MD switch) also drops the emphasis
// markers markdown renders away. every position used for a hit (snippet centre,
// occurrence order) is a position in that copy, never in the raw text; both
// variants are cached because the switch can be flipped while a chat is open.
function recordFlat(record, plain) {
    const key = plain ? "flatPlain" : "flat";

    if (record[key] === undefined) {
        const text = plain ? stripEmphasis(record.text) : record.text;
        record[key] = text.replace(/\s+/g, " ").toLowerCase();
    }

    return record[key];
}

// the same rules applied to what you type, so the query and the copy it is
// matched against always speak the same language
function normalizeQuery(text, plain) {
    const value = plain ? stripEmphasis(text) : text;
    return value.replace(/\s+/g, " ").toLowerCase();
}

// "all words" mode: every occurrence of every term, in text order. that is the
// same order collectRanges() reports for the rendered message, so a hit's
// occurrence index can address one specific match when the chat is painted.
function termOffsets(flat, terms) {
    const marks = [];

    for (const term of terms) {
        let from = 0;
        while (true) {
            const at = flat.indexOf(term, from);
            if (at < 0) break;
            marks.push({ at, term, span: term.length });
            from = at + term.length;
        }
    }

    return marks.sort((a, b) => a.at - b.at);
}

// in "all words" mode a hit is the message itself, so it is placed on the
// tightest run of text that holds every term - what a reader calls "where the
// match is". returns {span, left, right, at} over marks (at is the run's start,
// left/right index the marks it covers), or null if a term is missing.
function tightestWindow(marks, terms) {
    const counts = new Map();
    let have = 0;
    let best = null;

    for (let right = 0, left = 0; right < marks.length; right++) {
        const term = marks[right].term;
        const seen = (counts.get(term) || 0) + 1;
        counts.set(term, seen);
        if (seen === 1) have += 1;

        while (have === terms.length) {
            const span = marks[right].at + marks[right].span - marks[left].at;
            if (!best || span < best.span) best = { span, left, right, at: marks[left].at };

            const leftTerm = marks[left].term;
            const rest = counts.get(leftTerm) - 1;
            counts.set(leftTerm, rest);
            if (rest === 0) have -= 1;
            left += 1;
        }
    }

    return best;
}

// a compaction handoff summary is recognisable by the marker compression stores
// right before it: {"_metadata": {"signal": "SUMMARIZATION_CUTOFF"}} (core's
// Context.SUMMARIZATION_CUTOFF). the marker itself has no role and no text - it
// exists so context.get() knows where to cut the history - and it shares a turn
// with the summary that follows it, which is what makes this check cheap: those
// turn objects are already indexed here, so no extra fetch and no server work.
function hasCompressionMarker(turn) {
    const messages = (turn && turn.messages) || [];
    return messages.some(message => (((message && message._metadata) || {}).signal) === "SUMMARIZATION_CUTOFF");
}

function turnInfo(turn, toolLimit) {
    const cached = _turnCache.get(turn);
    if (cached && cached.toolLimit === toolLimit) return cached;

    const records = [];
    // msgIndex is set for the kinds the DOM can address per message (user
    // messages, assistant final messages); it is what lets a hit land on one
    // specific occurrence instead of the block's first one
    const push = (kind, text, cap, msgIndex) => {
        if (typeof text !== "string") return;
        const trimmed = text.trim();
        if (!trimmed) return;

        records.push({
            kind,
            text: cap > 0 && trimmed.length > cap ? trimmed.slice(0, cap) : trimmed,
            msgIndex
        });
    };

    let preview = "";
    let toolSteps = 0;
    const messages = turn.messages || [];

    if (turn.role === "user") {
        const message = messages[0] || {};
        const meta = message._metadata || {};
        const kind = meta.is_cmd || meta.ghost || meta.signal ? "command" : "user";
        const text = flattenContent(message.content);

        push(kind, text, 0, message.index);
        preview = text;
    } else {
        const finals = turn.final_messages || [];
        const answers = [];

        // one record per final message: they render as separate elements, so
        // an answer's occurrences must not be counted across all of them
        for (const message of finals) {
            const text = flattenContent(message && message.content);
            if (!text.trim()) continue;

            answers.push(text);
            push("answer", text, 0, message.index);
        }
        preview = answers.join("\n\n");

        const steps = turn.steps || [];
        const processParts = [];

        for (const step of steps) {
            if (step.reasoning_content) processParts.push(step.reasoning_content);
            if (step.content) processParts.push(step.content);

            for (const call of (step.tool_calls || [])) {
                toolSteps += 1;

                const meta = call._metadata || {};
                const func = call.function || {};
                const name = meta.display_name || func.name || "";

                // tool text is aggregated across steps and rendered as cards,
                // not as a markdown message: no per-occurrence addressing
                push("tool_call", name + " " + asText(func.arguments), toolLimit);
                push("tool_result", (meta.result_summary || "") + " " + asText(meta.response), toolLimit);
            }
        }
        push("process", processParts.join("\n\n"));
    }

    let chars = 0;
    for (const record of records) chars += record.text.length;

    // the outline preview is display only, so it never shows the emphasis
    // markers whatever the MD switch says
    const previewText = preview || (records.length ? records[0].text : "") || "empty block";

    const info = {
        toolLimit,
        records,
        chars,
        toolSteps,
        preview: condense(stripEmphasis(previewText))
    };

    if (turn.live !== true) _turnCache.set(turn, info);
    return info;
}

function escapeHtml(text) {
    return text.replace(/[&<>"']/g, character => ({
        "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
    })[character]);
}

function escapeRegExp(text) {
    return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

// a hit carries its block (jump target), its message anchor and which
// occurrence it is, a highlighted snippet and the needles that produced it, so
// the chat can be highlighted after the jump too. span is how many occurrences
// the match covers: 1 for the typed string, more for an "all words" window.
function makeHit(block, record, needles, position, sequence, occurrence, span, plain) {
    const text = recordFlat(record, plain);
    const start = Math.max(0, position - 45);
    const end = Math.min(text.length, position + 120);

    let html = escapeHtml(text.slice(start, end));
    const patterns = needles.map(term => escapeRegExp(escapeHtml(term))).filter(Boolean);
    if (patterns.length) {
        html = html.replace(new RegExp("(" + patterns.join("|") + ")", "gi"), "<mark>$1</mark>");
    }
    if (start > 0) html = "…" + html;
    if (end < text.length) html += "…";

    return {
        key: block.index + ":" + record.kind + ":" + sequence,
        block: block.index,
        ordinal: block.ordinal,
        summary: Boolean(block.summary),
        role: block.role === "user" ? "You" : "AI",
        kind: record.kind in RECORD_LABEL ? RECORD_LABEL[record.kind] : record.kind,
        msgIndex: record.msgIndex,
        occurrence,
        span: Math.max(1, span || 1),
        terms: needles,
        html
    };
}

// collapse every run of whitespace to one space, keeping the original index of
// every kept character, so a match found in the collapsed text can be turned
// back into an offset on the text it came from.
function collapseWithMap(text) {
    const flat = [];
    const map = [];
    let spaceAt = -1;

    for (let i = 0; i < text.length; i++) {
        const character = text[i];

        if (/\s/.test(character)) {
            if (spaceAt < 0) spaceAt = i;
            continue;
        }

        if (spaceAt >= 0 && flat.length) {
            map.push(spaceAt);
            flat.push(" ");
        }
        spaceAt = -1;

        map.push(i);
        flat.push(character);
    }

    return { flat: flat.join(""), map };
}

// every occurrence of the needles inside the given elements, in document order
// - the same order the index counted them in (ties keep the needles' order),
// which is what lets a hit's occurrence index address one specific range.
//
// the elements' text nodes are concatenated first and their whitespace
// collapsed across node edges, so the result lines up with the search copies
// and a match may cross an inline element (`**bold**`, a link, italics)
// exactly the way the rendered text reads. crossNode=false stops every match
// at a node boundary: that is the mode where the index still holds the markers,
// so a match spanning them was never counted and painting it would shift every
// later occurrence in the message.
function collectRanges(roots, needles, limit, crossNode) {
    const nodes = [];
    let raw = "";

    for (const root of roots) {
        const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, null);

        while (walker.nextNode()) {
            const node = walker.currentNode;
            const text = node.nodeValue;
            if (!text) continue;

            const lowered = text.toLowerCase();
            nodes.push({ node, from: raw.length });
            raw += lowered;
        }
    }

    if (!raw || !nodes.length) return [];

    const flat = collapseWithMap(raw);
    if (!flat.flat) return [];

    // flat offset -> the text node that holds it, and where inside that node
    const locate = offset => {
        let low = 0;
        let high = nodes.length - 1;

        while (low < high) {
            const middle = (low + high + 1) >> 1;
            if (nodes[middle].from <= offset) low = middle;
            else high = middle - 1;
        }

        return { node: nodes[low].node, offset: offset - nodes[low].from };
    };

    const found = [];

    for (const needle of needles) {
        if (!needle) continue;

        let from = 0;

        while (found.length < limit) {
            const at = flat.flat.indexOf(needle, from);
            if (at < 0) break;

            const start = flat.map[at];
            const last = flat.map[at + needle.length - 1];

            if (start === undefined || last === undefined || last < start) {
                from = at + needle.length;
                continue;
            }

            const head = locate(start);
            const tail = locate(last);

            if (!crossNode && head.node !== tail.node) {
                from = at + needle.length;
                continue;
            }

            const range = new Range();
            range.setStart(head.node, head.offset);
            range.setEnd(tail.node, tail.offset + 1);
            found.push({ at, range });

            from = at + needle.length;
        }
    }

    found.sort((a, b) => a.at - b.at);
    return found.map(item => item.range);
}

function messagesContainer() {
    return document.getElementById("messages");
}

// cheap-stream state (module setting). kept out of the reactive store: these are decided by
// chat_nav itself, not observed by the templates, and reading/writing them inside the effect
// below must not re-trigger it
const _cheap = { on: false, pinned: false, follow: false, lastUse: 0 };

// the switch only runs in the window where it can pay off and be corrected safely: chat_nav was
// used inside this window (so the session is being navigated and the loaded window is the one
// worth saving CPU on), and the tab is visible (the correction after the switch rides on
// requestAnimationFrame, which a hidden tab throttles - the clamp would stick and the chat would
// be found at the top of the window when it comes back)
const CHEAP_RECENT_MS = 10 * 60 * 1000;

// ---------------------------------------------------------------- the engine

const CHAT_NAV_STORE = {
    // module settings, mirrored from the find bar's data attributes
    maxResults: 200,
    toolLimit: 4000,
    highlight: true,
    highlightSeconds: 0,
    takeoverCtrlF: true,
    perOccurrence: true,

    query: "",
    filters: { user: true, answer: true, process: false, tools: false, commands: false },
    // "all words" is a filter, not a kind: a query searches for the string you
    // typed (the browser's find), and this switch loosens that to AND instead,
    // while the second switch decides whether the emphasis markers markdown
    // renders away (bold, italics) stand between you and a match
    andMode: false,
    markdownMode: true,
    // the ALL switch: search the whole chat (paging older turns in) or only the
    // turns the chat already has loaded
    searchAllTurns: false,

    // how many turns a jump brings in: the picked turn plus this many around it.
    // small on purpose - a jump installs one page and scrolls, it does not grow a
    // window while the reader watches
    jumpWindow: 20,

    // mark compaction handoff summaries in the outline (module setting)
    markSummaries: true,

    // hand the turns back to core's content-visibility: auto while a reply streams and the
    // reader is following it at the bottom (module setting cheap_layout_while_streaming). the
    // loaded window is laid out for real otherwise, which is what the jumps need - and what
    // costs every streamed frame in a long session (see chat_nav.css)
    cheapStream: false,

    // where a jump lands the turn (module setting navigation_arrival): "top" puts its first
    // line under the header, "middle" centres it, "bottom" puts its last line at the bottom
    arrival: "top",

    // one jump at a time: a second click during a jump would install a second page
    // over the one the first click already placed
    _jumping: false,
    chips: CHAT_NAV_CHIPS,
    counts: {},
    results: [],
    activeHit: -1,
    // the hit a jump is currently landing on, kept until a search pass can find it again
    _pendingHit: null,

    // bookkeeping the panel watches
    blockCount: 0,
    generation: 0,
    chatId: "",

    _total: 0,
    _shown: 0,
    _hidden: 0,
    _follow: false,
    _configured: false,
    _ready: false,
    _searchTimer: null,
    _highlightTimer: null,
    _repaintTimer: null,

    configure() {
        if (this._configured) return;
        this._configured = true;

        const layer = document.querySelector(".cn-find-layer");
        const data = (layer && layer.dataset) || {};

        this.maxResults = Number(data.maxResults) > 0 ? Number(data.maxResults) : 200;
        this.toolLimit = data.toolLimit === undefined ? 4000 : Math.max(0, Number(data.toolLimit) || 0);
        this.highlight = data.highlight !== "0";
        this.takeoverCtrlF = data.ctrlF !== "0";
        this.perOccurrence = data.perOccurrence !== "0";

        // seconds the highlight stays; 0 keeps it until the search changes
        const seconds = Number(data.highlightSeconds);
        this.highlightSeconds = Number.isFinite(seconds) && seconds >= 0 ? seconds : 0;

        for (const chip of CHAT_NAV_CHIPS) {
            const saved = localStorage.getItem("chatNavFilter_" + chip.kind);
            const key = "default" + chip.kind.charAt(0).toUpperCase() + chip.kind.slice(1);
            this.filters[chip.kind] = saved === null ? data[key] === "1" : saved === "1";
        }

        // the two word-mode switches, remembered like the chips; the module
        // settings decide their starting state
        const savedAnd = localStorage.getItem("chatNavAnd");
        this.andMode = savedAnd === null ? data.defaultAnd === "1" : savedAnd === "1";

        const savedMarkdown = localStorage.getItem("chatNavMarkdown");
        this.markdownMode = savedMarkdown === null ? data.defaultMarkdown === "1" : savedMarkdown === "1";

        // the third switch: whole-chat search or loaded-window search
        const savedSearchAll = localStorage.getItem("chatNavSearchAll");
        this.searchAllTurns = savedSearchAll === null ? data.defaultSearchAll === "1" : savedSearchAll === "1";

        // module setting, not a switch: marking summaries is a presentation
        // choice, so it lives with the other module options
        this.markSummaries = data.markSummaries !== "0";

        this.cheapStream = data.cheapStream === "1";

        // where a jump lands the turn, also a module setting (navigation_arrival)
        const arrival = data.arrival || "top";
        this.arrival = ["top", "middle", "bottom"].includes(arrival) ? arrival : "top";
    },

    // rebuilds the index whenever the chat or its turn list actually changes.
    // the effect reads the chat store and writes elsewhere only, so it cannot
    // re-trigger itself.
    ensureReady() {
        if (this._ready) return;
        this._ready = true;

        let signature = null;
        Alpine.effect(() => {
            const chat = Alpine.store("chat");
            const turns = chat.turnHistory || [];
            const tail = turns.length ? (turns[turns.length - 1].hash || "live") : "";
            // turnStart is part of the signature: paging older turns changes
            // which slice is loaded, and the outline has to follow it
            const next = (chat.selectedChat || "") + "|" + (chat.turnStart || 0) + "|" + turns.length + "|" + tail;
            if (next === signature) return;

            signature = next;
            this.reindex(chat.selectedChat || "");
        });

        // turns are not unmounted/recycled anymore (core renders everything it
        // has loaded), so a permanent highlight only has to be re-applied when
        // the loaded window changes: paging older turns, or another chat.
        // (ui.turnMounted is gone - reading turnStart/length is the signal now.)
        Alpine.effect(() => {
            const chat = Alpine.store("chat");
            void (chat.turnStart || 0);
            void (chat.turnHistory || []).length;

            if (this.highlightSeconds === 0) this.queueRepaint();
        });

        this._limitPrefetch();
        this._watchCheapStream();
    },

    // core's older-turn prefetch is an unbounded while-loop: as long as the sentinel stays
    // inside its 600px zone it keeps loading, and it only clears on a `leave` that often never
    // arrives. measured (recording 20261126-184511-3c46): 20+ `?before=…&limit=5` pages back to
    // back over 4s as soon as the reader scrolled up, i.e. the whole history above.
    //
    // core may not be changed, so the store method is wrapped here: three pages per approach,
    // then stop. the prepended pages push the sentinel out of its zone, so the next scroll up
    // re-arms it and loads three more - incremental loading that follows the reader instead of
    // racing ahead of them.
    _limitPrefetch() {
        const chat = Alpine.store("chat");
        if (!chat || chat._chatNavBounded) return;
        chat._chatNavBounded = true;

        // the intersect enter is only a hint now: one page, then stop. the real driver is the
        // reader's own scrolling (below), so loading follows them instead of racing ahead.
        chat.loadOlderTurnsFromIntersect = async function () {
            if (!this.hasMoreOlder || this.loadingOlder) return;
            await this.loadOlderTurns();
        };

        const el = document.getElementById("messages");
        if (!el || el._chatNavScrollBound) return;
        el._chatNavScrollBound = true;

        let lastLoad = 0;
        let loadedAt = -1;

        // one page per approach while the reader is near the top of the window. measured
        // (recording 20261126-184511-3c46): core's loop issued 20+ pages back to back over 4s
        // as soon as someone scrolled up; this loads one per scroll burst and stops when the
        // scrolling stops, so parking at the top no longer pulls the whole history in.
        //
        // the 100px guard is what stops a cascade at the very top: a prepend there leaves
        // scrollTop untouched, so the scroll event it causes would otherwise qualify again and
        // again (measured: 3 pages in 3s while parked, start 255 -> 243). after a load the
        // reader has to actually move before another page is fetched.
        el.addEventListener("scroll", () => {
            const chatStore = Alpine.store("chat");
            if (!chatStore || !chatStore.hasMoreOlder || chatStore.loadingOlder) return;
            if (el.scrollTop > chatStore.olderTriggerPx) return;
            if (performance.now() - lastLoad < 200) return;
            if (loadedAt >= 0 && Math.abs(el.scrollTop - loadedAt) < 100) return;

            lastLoad = performance.now();
            loadedAt = el.scrollTop;
            chatStore.loadOlderTurns();
        }, { passive: true });
    },

    /* ------------------- cheap streaming (setting) --------------------- */

    // while a reply streams and the reader is following it at the bottom, nothing measures the
    // chat: core pins the view to the newest token (ui._lerpHop re-reads the bottom on every
    // hop), so the loaded window does not need real heights there. handing the turns back to
    // core's content-visibility: auto for that window is what a long agentic session can
    // afford - the override costs 5-7ms per streamed frame at a 28-turn window and the gap
    // grows with the window (see chat_nav.css).
    //
    // two things this must not do, both measured: decide from ui.shouldScroll (that flag is
    // derived from the layout, and the switch itself changes the layout, so it flips while the
    // switch happens - on -> off -> on inside one stream), and decide from the position at the
    // stream's first token (the content has just grown, so the view sits above the bottom for a
    // moment even when the reader is following). so "following" is latched while the override
    // is on, and both edges are judged on that.
    // called by everything that uses the navigator: a jump, a search hit, a search, the find bar
    // being opened. it is what puts the session inside the window the switch is allowed in (see
    // CHEAP_RECENT_MS), so a chat where chat_nav is never touched never switches at all.
    _touchUse() {
        _cheap.lastUse = performance.now();
    },

    _cheapAllowed() {
        if (document.visibilityState !== "visible") return false;
        if (!_cheap.lastUse) return false;   // nothing has used the navigator since the page loaded
        return performance.now() - _cheap.lastUse < CHEAP_RECENT_MS;
    },

    _watchCheapStream() {
        if (!this.cheapStream) return;

        const el = document.getElementById("messages");
        if (!el) return;

        // "following" is latched from where the view actually is, sampled on scroll events. the
        // content growing at a stream's first token moves the bottom away from the view without
        // any scroll, and ui.shouldScroll is recomputed from the layout right there - so both
        // would read "not following" at exactly the moment the switch is decided (measured: a
        // stream that started at the bottom never took the class). frozen while the override is
        // on, because in that state the position says nothing about the real content.
        if (!el._cnCheapBound) {
            el._cnCheapBound = true;
            _cheap.follow = Alpine.store("ui").shouldScroll === true;

            el.addEventListener("scroll", () => {
                if (_cheap.on) return;
                _cheap.follow = el.scrollTop + el.clientHeight >= el.scrollHeight - 6;
            }, { passive: true });
        }

        let last = null;
        Alpine.effect(() => {
            const chat = Alpine.store("chat");
            const streaming = (chat.turnHistory || []).some(turn => turn && turn.live === true);

            if (!streaming) this._unpinRealLayout();

            const on = streaming && _cheap.follow && !_cheap.pinned && this._cheapAllowed();

            if (on === last) return;
            last = on;
            this._toggleCheapStream(on);
        });
    },

    _toggleCheapStream(on) {
        const el = document.getElementById("messages");
        if (!el) return;
        if (el.classList.contains("cn-cheap-stream") === on) { _cheap.on = on; return; }

        // a jump in flight owns the position: it holds the real heights itself and settles its
        // own landing, and the next effect pass re-decides this
        if (this._jumping) return;

        // going back to core only while the reader is following (latched from the scroll): a
        // stream that starts while they are reading higher up keeps the real heights, because
        // those are the ones they read. a jump or a search always takes them back for its own
        // measurement.
        if (on && !_cheap.follow) return;

        // the restore is judged on where they are now: they may have scrolled away from the
        // bottom during the stream. a skipped turn has no box, so a switch re-lays out the
        // container and scrollTop clamps (measured across a jump window: 8386 -> 0) - hence the
        // bottom or the anchor below.
        const atBottom = el.scrollTop + el.clientHeight >= el.scrollHeight - 6;
        const anchor = (on || atBottom) ? null : this._anchorAt(el);

        el.classList.toggle("cn-cheap-stream", on);
        _cheap.on = on;

        if (on || atBottom) {
            // the bottom is where the stream is: forcing the layout first applies the clamp, then
            // the bottom is set in this same task, before the frame paints
            void el.scrollHeight;
            el.scrollTop = el.scrollHeight - el.clientHeight;
            this._settleBottom(el, 0);
            return;
        }

        if (anchor) this._restoreAnchor(el, anchor.turn, anchor.offset, 0);
    },

    // the switch re-lays out the container in steps as turns near the viewport get their box
    // back, so one assignment leaves the view above the newest content (measured two frames
    // after a stream started: 502px above the bottom, the live turn off screen - which is the
    // "it jumps up and does not scroll down" the reader sees). re-assert the bottom while they
    // are following; core's own pump takes over from there.
    _settleBottom(el, pass) {
        if (pass >= 5 || this._jumping || !_cheap.follow) return;

        if (el.scrollTop + el.clientHeight < el.scrollHeight - 4) {
            el.scrollTop = el.scrollHeight - el.clientHeight;
        }

        requestAnimationFrame(() => this._settleBottom(el, pass + 1));
    },

    // a jump while a reply streams pins the real heights until the stream ends: the landing is
    // what the reader is now looking at, and handing the window back to core there would
    // collapse it, and the view with it. the lease class is already on when this runs, so
    // nothing collapses in between.
    _pinRealLayout() {
        if (!_cheap.on) return;

        _cheap.pinned = true;
        _cheap.on = false;

        const el = document.getElementById("messages");
        if (el) el.classList.remove("cn-cheap-stream");
    },

    _unpinRealLayout() {
        if (!_cheap.pinned) return;
        _cheap.pinned = false;

        const el = document.getElementById("messages");
        if (!el || el._cnRealLayout) return;   // a measurement is still holding it
        el.classList.remove("cn-real-layout");
    },

    // the turn at the top of the viewport: its index and how far its top sits from the
    // container's top
    _anchorAt(el) {
        const top = el.getBoundingClientRect().top;

        for (const turn of el.querySelectorAll("[data-turn-index]")) {
            const box = turn.getBoundingClientRect();
            if (box.bottom > top) return { turn: Number(turn.dataset.turnIndex), offset: box.top - top };
        }

        return null;
    },

    // put the anchor turn back at the offset it had before the switch. the turns are laid out for
    // real again on the restore, so one correction lands it (measured: 2263px of drift back to
    // the same offset in one pass); the following frames only confirm, and cover markdown or
    // images still settling.
    _restoreAnchor(el, turnIndex, offset, pass) {
        // a jump owns the position from the moment it starts: its placement must not be pulled
        // back by a correction left over from the switch
        if (this._jumping) return;

        const turn = el.querySelector(`[data-turn-index="${turnIndex}"]`);
        if (!turn) return;

        const delta = (turn.getBoundingClientRect().top - el.getBoundingClientRect().top) - offset;
        if (Math.abs(delta) > 1) el.scrollTop = Math.max(0, el.scrollTop + delta);

        if (pass >= 6) return;
        requestAnimationFrame(() => this._restoreAnchor(el, turnIndex, offset, pass + 1));
    },

    /* ------------------- real heights while measuring --------------------- */

    // in cheap-stream mode the turns are skipped again, and a skipped turn reports no box, so a
    // rect-based placement takes the real heights for its own duration - a jump, or a hit's own
    // in-view check. outside that mode the class changes nothing (the override is already on).
    // the count keeps a nested scope (openHit -> jumpToTurn) from dropping it early.
    _realLayoutEnter() {
        const el = document.getElementById("messages");
        if (!el) return null;

        el._cnRealLayout = (el._cnRealLayout || 0) + 1;
        el.classList.add("cn-real-layout");
        return el;
    },

    _realLayoutLeave(el) {
        if (!el || !el._cnRealLayout) return;

        el._cnRealLayout -= 1;
        if (el._cnRealLayout > 0) return;
        if (_cheap.pinned) return;   // pinned for the rest of the stream: the heights stay on

        // dropping the class inside cheap-stream mode leaves the turns skipped again, which
        // collapses the container: the reader's place goes back the same way a toggle restores it
        const anchor = el.classList.contains("cn-cheap-stream") ? this._anchorAt(el) : null;
        el.classList.remove("cn-real-layout");

        if (anchor) this._restoreAnchor(el, anchor.turn, anchor.offset, 0);
    },
    reindex(chatId) {
        const chat = Alpine.store("chat");
        const windowTurns = chat.turnHistory || [];
        const start = Number(chat.turnStart) || 0;
        const serverTotal = Number(chat.totalTurns) || 0;
        const total = Math.max(serverTotal, start + windowTurns.length);

        // the outline covers the WHOLE chat. core switched to absolute turn
        // indexes (a window of turns is kept in memory, data-turn-index is
        // turnStart + position), so building blocks from the full history keeps
        // block position == absolute turn index: the DOM selector, scrollToTurn
        // and every hit line up again with no translation anywhere.
        if (_all.chatId !== chatId) {
            _all.chatId = chatId;
            _all.turns = [];
        }

        const turns = _all.turns.slice();
        if (turns.length < total) turns.length = total;

        // the loaded window is the freshest data (it carries the live turn), so
        // it wins over whatever the pages said
        for (let i = 0; i < windowTurns.length; i++) turns[start + i] = windowTurns[i];

        const blocks = new Array(turns.length);
        let maxChars = 1;

        for (let i = 0; i < turns.length; i++) {
            const turn = turns[i];

            if (!turn) {
                // a turn whose page has not arrived yet: the slot keeps the
                // outline complete and fills in when the page lands
                blocks[i] = {
                    index: i,
                    ordinal: i + 1,
                    role: "",
                    preview: "",
                    tools: 0,
                    chars: 0,
                    records: [],
                    summary: false,
                    width: "8.0%"
                };
                continue;
            }

            const info = turnInfo(turn, this.toolLimit);
            if (info.chars > maxChars) maxChars = info.chars;

            blocks[i] = {
                index: i,
                ordinal: i + 1,
                role: turn.role,
                preview: info.preview,
                tools: info.toolSteps,
                chars: info.chars,
                records: info.records,
                // compaction boundary: the row is tinted and gets a chip
                summary: this.markSummaries && hasCompressionMarker(turn),
                width: ""
            };
        }

        // relative block size, sqrt-normalised so short blocks stay visible
        for (const block of blocks) {
            if (!block.records.length) continue;
            block.width = (8 + 92 * Math.sqrt(block.chars / maxChars)).toFixed(1) + "%";
        }

        _index.blocks = blocks;

        // a reindex caused by a jump keeps the hit list: the query is re-run against the
        // new window below, and runSearch puts the cursor back on the same hit. only a
        // different chat drops it, because those hits belong to another chat's turns.
        const chatChanged = this.chatId !== chatId;

        this.blockCount = blocks.length;
        this.chatId = chatId;
        this.generation += 1;

        if (chatChanged) {
            this.results = [];
            this.activeHit = -1;
            this.counts = {};
            this._total = 0;
            this._shown = 0;
            this._hidden = 0;
            this.highlightClear();
        }

        if (_view.query) this.scheduleSearch(0, false);

        // only the ALL switch pages the history in: off keeps the outline at
        // ordinals-with-no-preview for unloaded turns (block count stays right)
        // and never fetches an older page
        if (this.searchAllTurns && _all.turns.length < serverTotal) this.ensureFullHistory(chatId);
    },

    /* ------------------- full history (paging) --------------------- */

    // one page of the currently open chat's turns, or null when the chat
    // changed underneath the request
    async _fetchPage(chatId, before, limit) {
        const url = before === null
            ? `/api/chat/turns?limit=${limit}`
            : `/api/chat/turns?before=${before}&limit=${limit}`;

        const result = await simpleApiFetch(url);
        if (!result) return null;
        if (Alpine.store("chat").selectedChat !== chatId) return null;

        return {
            turns: result.turns || [],
            start: Number(result.start) || 0,
            total: Number(result.total) || 0
        };
    },

    // walks the chat backwards page by page; the core caps one page at 200 turns
    async _fetchAllPages(chatId) {
        const limit = 200;
        let collected = [];
        let before = null;

        for (let guard = 0; guard < 100; guard++) {
            const page = await this._fetchPage(chatId, before, limit);
            if (!page) return null;

            collected = page.turns.concat(collected);
            if (!page.turns.length || page.start <= 0) break;
            before = page.start;
        }

        return collected;
    },

    async ensureFullHistory(chatId) {
        if (_all.loading || _all.chatId !== chatId) return;

        _all.loading = true;
        try {
            if (_all.turns.length === 0) {
                const everything = await this._fetchAllPages(chatId);
                if (everything) _all.turns = everything;
            } else {
                // cheap top-up after new turns: the newest page, spliced in at
                // its own start index (older entries stay as they are)
                const page = await this._fetchPage(chatId, null, 200);
                if (page) {
                    for (let i = 0; i < page.turns.length; i++) {
                        _all.turns[page.start + i] = page.turns[i];
                    }
                }
            }
        } finally {
            _all.loading = false;
        }

        if (Alpine.store("chat").selectedChat === chatId) this.reindex(chatId);
    },

    // the whole jump, as basic as it gets: install the one page that holds the target,
    // wait for the render, then let core scroll to it. /api/chat/turns returns
    // {turns, start, total, has_more} - the shape core's own paging installs with
    // applyTurnPage() - and before=target+1+tail puts half the window after the target.
    // the offset that puts the turn where the module setting asks for it: its first line under
    // the header ("top"), centred ("middle"), or its last line at the bottom of the viewport
    // ("bottom"). core has no such choice - scrollToTurn() always centres, which on a tall turn
    // shows its middle (measured: turn 259, ~4400px tall, top 1904px above the viewport) - so
    // the offset is computed from real rects (the turns are laid out for real inside #messages,
    // see chat_nav.css).
    _arrivalOffset(node) {
        const el = document.getElementById("messages");
        if (!el) return 0;

        const frame = el.getBoundingClientRect();
        const box = node.getBoundingClientRect();

        if (this.arrival === "middle") return box.top - frame.top - frame.height / 2 + box.height / 2;
        if (this.arrival === "bottom") return box.bottom - frame.bottom;

        const chat = Alpine.store("chat");
        const inset = typeof chat.headerInset === "function" ? chat.headerInset(el) : 0;
        return box.top - frame.top - inset;
    },

    // scroll by that offset, re-measuring while an in-flight page load changes the height above
    // the turn. a scroll that cannot move is an edge (first/last turn, or a chat that fits),
    // which is the closest landing available.
    async _placeTurn(absIndex) {
        const el = document.getElementById("messages");
        if (!el) return false;

        const ui = Alpine.store("ui");
        if (ui && typeof ui._stopPump === "function") ui._stopPump();

        const find = () => el.querySelector(`[data-turn-index="${absIndex}"]`);

        for (let attempt = 0; attempt < 4; attempt += 1) {
            const node = find();
            if (!node) return false;

            const offset = this._arrivalOffset(node);
            if (Math.abs(offset) <= 2) return true;

            const before = el.scrollTop;
            el.scrollTop = Math.max(0, before + offset);

            // clamped at an edge: nothing better is possible, accept only if it is close
            if (Math.abs(el.scrollTop - before) <= 1) return Math.abs(this._arrivalOffset(node)) <= 8;

            await new Promise(resolve => requestAnimationFrame(resolve));
        }

        const node = find();
        if (!node) return false;

        return Math.abs(this._arrivalOffset(node)) <= 4;
    },

    async jumpToTurn(absIndex) {
        if (this._jumping) return false;
        if (!Number.isFinite(absIndex) || absIndex < 0) return false;
        this._jumping = true;
        this._touchUse();

        const chat = Alpine.store("chat");

        // real heights for the length of this jump: in cheap-stream mode the turns are skipped
        // while a reply streams, and the arrival offset is measured against the turns above the
        // target - which report no box then. outside that mode this changes nothing.
        const layout = this._realLayoutEnter();
        this._pinRealLayout();

        try {
            const el = document.getElementById("messages");

            // already on screen: move to it, but only if the landing will leave enough loaded
            // content above the turn. at the top of the scroll range the browser cannot anchor
            // a prepend (measured: top 46 stayed 46 while scrollHeight grew 5951), so the
            // sentinel stays inside its 600px zone, leave never fires, the trim cannot drop (the
            // first turn is on screen) and every page it loads drifts the content: 26 pages,
            // 72307px of visible motion, 0 installs. installing a page instead lands the turn
            // deeper (measured 1133-4513 for the same targets), where prepends and trims are
            // compensated exactly (dTtop = dSh, 0px of content motion).
            if (el) {
                const node = el.querySelector(`[data-turn-index="${absIndex}"]`);
                if (node) {
                    const box = node.getBoundingClientRect();
                    const frame = el.getBoundingClientRect();
                    const onScreen = box.bottom > frame.top + 1 && box.top < frame.bottom - 1;
                    const loadedAbove = Math.round(box.top - frame.top + el.scrollTop);

                    if (onScreen && loadedAbove > 700) {
                        return await this._placeTurn(absIndex);
                    }
                }
            }

            // a turn that is merely loaded but out of view still needs the page installed:
            // with only a scroll, core's trim drops the turns above the fold without moving
            // scrollTop, the view slides up and the target goes with it.
            const tail = Math.floor(this.jumpWindow / 2);
            let page = null;

            try {
                page = await simpleApiFetch(
                    `/api/chat/turns?before=${absIndex + 1 + tail}&limit=${this.jumpWindow}`
                );
            } catch (error) {
                return false;
            }

            if (!page || !Array.isArray(page.turns) || !page.turns.length) return false;

            // hide the container while the page is installed and the view is moved: without
            // it the reset below is visible as "up, then down" when the reader is already on
            // the turn (measured on a second click on the same row). core hides it the same
            // way while it loads a chat (see anchorToBottom), and its trim steps aside while
            // the class is on.
            if (el) el.classList.add("anchor-hidden");

            try {
                chat.applyTurnPage({
                    turn_history: page.turns,
                    turn_page: { start: page.start, total: page.total, has_more: page.has_more }
                }, false);

                await Alpine.nextTick();

                // the container still holds the OLD scroll position, so the freshly installed
                // page's first turns are instantly far above the fold and core's trim drops
                // them (the target goes with them: measured 20 turns -> 5, start 251 -> 266).
                // reset the position before the trim runs, then let core place the turn.
                if (el) el.scrollTop = 0;

                // the store is updated synchronously but the x-for mounts on a later tick, and
                // core's scrollToTurn() does nothing at all when the node is missing (measured:
                // one click installed the page and left the target 3406px below the fold, so
                // it took another click to place it). waiting for the mount is the module's
                // job; the scrolling stays core's.
                const deadline = performance.now() + 600;
                while (performance.now() < deadline) {
                    if (!el || el.querySelector(`[data-turn-index="${absIndex}"]`)) break;
                    await new Promise(resolve => requestAnimationFrame(resolve));
                }

                // mounted is not enough: the x-for keeps inserting the turns above the target,
                // so an offset read at that moment is measured against a half-built list
                // (measured: mount-only wait, target still 3406px below the fold). wait until
                // the height holds still, then hand placement over.
                let lastHeight = -1;
                let stable = 0;
                while (performance.now() < deadline && stable < 2) {
                    await new Promise(resolve => requestAnimationFrame(resolve));
                    const height = el ? el.scrollHeight : -1;
                    stable = height === lastHeight ? stable + 1 : 0;
                    lastHeight = height;
                }

                return await this._placeTurn(absIndex);
            } finally {
                if (el) el.classList.remove("anchor-hidden");
            }
        } finally {
            this._realLayoutLeave(layout);
            this._jumping = false;
        }
    },

    /* ---------------------------- searching ---------------------------- */

    setQuery(value, follow) {
        this.query = value;
        _view.query = value;
        this.scheduleSearch(120, follow === true);
    },

    scheduleSearch(delay, follow) {
        if (follow) this._follow = true;
        if (this._searchTimer) clearTimeout(this._searchTimer);

        this._searchTimer = setTimeout(() => {
            this._searchTimer = null;
            this.runSearch();
        }, delay === undefined ? 120 : delay);
    },

    toggle(kind) {
        this.filters[kind] = !this.filters[kind];
        localStorage.setItem("chatNavFilter_" + kind, this.filters[kind] ? "1" : "0");
        if (_view.query) this.runSearch();
    },

    // the panel's own switch: the whole query is matched as typed, or every
    // word in it must be present somewhere in the message
    toggleAnd() {
        this.andMode = !this.andMode;
        localStorage.setItem("chatNavAnd", this.andMode ? "1" : "0");
        if (_view.query) this.runSearch();
    },

    // whether the markers that markdown renders away are searched as if they
    // were not there; off means the raw text, markers included
    toggleMarkdown() {
        this.markdownMode = !this.markdownMode;
        localStorage.setItem("chatNavMarkdown", this.markdownMode ? "1" : "0");
        if (_view.query) this.runSearch();
    },

    // ALL: page the whole history in and search all of it. off (default) keeps
    // the loaded window as the searchable copy, so searching never pulls older
    // pages off the backend; switching it on loads whatever is missing and the
    // search re-runs over everything (see ensureFullHistory).
    toggleAll() {
        this.searchAllTurns = !this.searchAllTurns;
        localStorage.setItem("chatNavSearchAll", this.searchAllTurns ? "1" : "0");

        const chatId = Alpine.store("chat").selectedChat || "";

        if (this.searchAllTurns) {
            this.ensureFullHistory(chatId);
        } else if (_all.turns.length) {
            // drop the cached pages: "off" must mean loaded-only, even in a
            // session where ALL was on before
            _all.turns = [];
            this.reindex(chatId);
        }

        if (_view.query) this.runSearch();
    },

    clear() {
        this.setQuery("", false);
        this.runSearch();
    },

    runSearch() {
        const query = _view.query.trim();
        const follow = this._follow;
        this._follow = false;

        // the query is searched as the string you typed, like the browser's
        // find: runs of whitespace count as one space because that is what the
        // rendered page shows, and with the MD switch on the emphasis markers
        // that markdown renders away count as nothing. AND mode splits it into
        // terms that must all be present instead, and then a hit is the message.
        const plain = this.markdownMode;
        const needle = normalizeQuery(query, plain);
        const andMode = this.andMode;

        // empty, or nothing left after the markers were dropped
        if (!needle) {
            this.results = [];
            this.counts = {};
            this.activeHit = -1;
            this._total = 0;
            this._shown = 0;
            this._hidden = 0;
            this.highlightClear();
            return;
        }

        const needles = andMode ? [...new Set(needle.split(" "))].filter(Boolean) : [needle];

        const perOccurrence = this.perOccurrence;
        const enabled = new Set(CHAT_NAV_CHIPS.filter(chip => this.filters[chip.kind]).map(chip => chip.kind));

        this._touchUse();

        const hits = [];
        const counts = {};
        let total = 0;
        let shown = 0;
        let hidden = 0;
        let sequence = 0;

        for (const block of _index.blocks) {
            for (const record of block.records) {
                const flat = recordFlat(record, plain);

                // where the match is, in this record's own text: `at` places the
                // snippet, `occurrence` picks the painted range, `span` says how
                // many occurrences the match covers
                const matches = [];

                if (andMode) {
                    // every term must be present, not necessarily together; the
                    // hit lands on the tightest run that holds all of them
                    const window_ = tightestWindow(termOffsets(flat, needles), needles);
                    if (!window_) continue;

                    matches.push({
                        at: window_.at,
                        occurrence: window_.left,
                        span: window_.right - window_.left + 1
                    });
                } else {
                    let from = 0;
                    while (true) {
                        const at = flat.indexOf(needle, from);
                        if (at < 0) break;
                        matches.push({ at, occurrence: matches.length, span: 1 });
                        from = at + needle.length;
                    }
                    if (!matches.length) continue;
                }

                // records the DOM cannot address per message keep one hit, and
                // so does the whole search when per-occurrence is off
                if (!andMode && (!perOccurrence || record.msgIndex === undefined)) matches.length = 1;

                const chip = RECORD_CHIP[record.kind] || record.kind;
                const isEnabled = enabled.has(chip);

                total += matches.length;
                counts[chip] = (counts[chip] || 0) + matches.length;

                if (!isEnabled) {
                    hidden += matches.length;
                    continue;
                }

                shown += matches.length;

                for (const match of matches) {
                    if (hits.length >= this.maxResults) break;
                    hits.push(makeHit(block, record, needles, match.at, sequence++, match.occurrence, match.span, plain));
                }
            }
        }

        // a jump replaces the window and makes this run again; keep the cursor on the hit
        // that was opened (pending) or on the one that was active (same block, message and
        // occurrence) instead of resetting it, so next/previous continues from the reader.
        const wanted = this._pendingHit || (this.activeHit >= 0 ? this.results[this.activeHit] : null);
        const matches = (other) => other
            && other.block === wanted.block
            && other.msgIndex === wanted.msgIndex
            && other.occurrence === wanted.occurrence;

        this.counts = counts;
        this.results = hits;
        this.activeHit = wanted ? hits.findIndex(matches) : -1;
        if (this.activeHit >= 0) this._pendingHit = null;
        this._total = total;
        this._shown = shown;
        this._hidden = hidden;

        this.groupHits();

        // find bar semantics: a fresh query lands on its first match, and
        // either way every match that is currently rendered gets painted
        if (follow && hits.length) {
            this.openHit(0);
        } else {
            this.paintSearch(false);
        }
    },

    // index the hits by message (or block) so a paint cycle can walk only the
    // elements that actually hold matches
    groupHits() {
        _groups.messages.clear();
        _groups.blocks.clear();

        for (const hit of this.results) {
            const anchored = hit.msgIndex !== undefined;
            const by = anchored ? _groups.messages : _groups.blocks;
            const key = anchored ? hit.msgIndex : hit.block;

            let list = by.get(key);
            if (!list) by.set(key, list = []);
            list.push(hit);
        }
    },

    next(backwards) {
        const count = this.results.length;
        if (!count) return;

        let index;
        if (this.activeHit < 0) {
            index = backwards ? count - 1 : 0;
        } else {
            index = backwards ? (this.activeHit - 1 + count) % count : (this.activeHit + 1) % count;
        }
        this.openHit(index);
    },

    async openHit(index) {
        const hit = this.results[index];
        if (!hit) return;

        this._touchUse();

        // mark the cursor BEFORE jumping: a jump that replaces the window re-runs the
        // query, and runSearch resolves this target by identity whenever that pass runs,
        // so the cursor survives the reindex and next/previous continues from here
        this.activeHit = index;
        this._pendingHit = { block: hit.block, msgIndex: hit.msgIndex, occurrence: hit.occurrence };

        // only jump when the turn is not already in view. a hit in the turn you are
        // reading (the usual next/previous case) needs no jump at all: paintSearch(true)
        // scrolls just enough to show that occurrence, instead of re-centring the turn
        // and throwing the view around.
        //
        // the check reads a rect, so it takes the real heights for its own duration in
        // cheap-stream mode (a skipped turn reports no box) and drops them before any jump,
        // which takes its own scope.
        const el = document.getElementById("messages");
        const layout = this._realLayoutEnter();
        const node = el && el.querySelector(`[data-turn-index="${hit.block}"]`);
        const frame = el && el.getBoundingClientRect();
        const box = node && node.getBoundingClientRect();
        const inView = !!(box && frame) && box.bottom > frame.top + 1 && box.top < frame.bottom - 1;
        this._realLayoutLeave(layout);

        if (!inView) {
            // a jump already in flight returns false: do not move the cursor to a place
            // we never went
            const landed = await this.jumpToTurn(hit.block);
            if (!landed) return;
        }

        this.flash(hit.block);

        this.paintSearch(true);
    },

    /* ----------------------------- jumping ----------------------------- */

    async jumpTo(blockIndex) {
        // block index is the absolute turn index now; load it before scrolling
        const landed = await this.jumpToTurn(blockIndex);
        if (!landed) return;
        this.flash(blockIndex);
    },

    flash(index) {
        const element = document.querySelector('#messages [data-turn-index="' + index + '"]');
        if (!element) return;

        element.classList.add("cn-flash");
        setTimeout(() => element.classList.remove("cn-flash"), 1000);
    },

    // paint every hit the DOM can show right now: the exact occurrences inside
    // each rendered message, plus the active one in its own colour. Called
    // after a search, after a jump and whenever the chat re-mounts turns while
    // scrolling - that is what lights up messages that were not rendered yet.
    paintSearch(scroll) {
        this.highlightClear();

        if (!this.highlight) return;
        if (!window.CSS || !CSS.highlights || typeof Highlight === "undefined") return;
        if (!this.results.length) return;

        const active = this.activeHit >= 0 ? this.results[this.activeHit] : null;
        // every hit of one search carries the same needles: the typed string,
        // or the words of an AND query. matches may cross an inline element
        // only when the index dropped the markers too, so painting and counts
        // always describe the same text.
        const needles = (active || this.results[0]).terms || [];
        if (!needles.length) return;

        const crossNode = this.markdownMode;

        const others = [];
        let activeRange = null;
        let scrollTarget = null;

        // 1) message-anchored hits: occurrences are in document order, so a
        // hit's occurrence index picks its own range. a match covers `span`
        // consecutive occurrences (1 for the typed string, the words of the
        // tightest window for an "all words" query)
        for (const [msgIndex, hits] of _groups.messages) {
            const anchor = document.querySelector('#messages [data-cn-msg="' + msgIndex + '"]');
            if (!anchor || !anchor.parentElement) continue;

            const bodies = anchor.parentElement.querySelectorAll("[x-md]");
            const roots = bodies.length ? Array.from(bodies) : [anchor.parentElement];
            const ranges = collectRanges(roots, needles, 400, crossNode);
            if (!ranges.length) continue;

            for (const hit of hits) {
                const first = hit.occurrence || 0;
                const span = Math.max(1, hit.span || 1);

                for (let index = first; index < first + span && index < ranges.length; index++) {
                    const range = ranges[index];

                    if (hit === active && !activeRange) {
                        activeRange = range;
                        if (scroll) scrollTarget = range;
                        continue;
                    }
                    if (others.length < 400) others.push(range);
                }
            }
        }

        // 2) block-level hits (process, tool calls) have no addressable
        // occurrence: the active one paints its whole block, as before
        if (active && active.msgIndex === undefined) {
            const element = document.querySelector('#messages [data-turn-index="' + active.block + '"]');
            if (element) {
                const blockRanges = collectRanges([element], needles, 40, crossNode);

                for (const range of blockRanges) {
                    if (others.length >= 400) break;
                    others.push(range);
                }
                if (scroll && blockRanges.length) scrollTarget = blockRanges[0];
            }
        }

        this.applyHighlights(others, activeRange);

        if (scroll && scrollTarget) this.scrollToRange([scrollTarget]);
    },

    applyHighlights(others, active) {
        if (!this.highlight) return;
        if (!window.CSS || !CSS.highlights || typeof Highlight === "undefined") return;

        if (others.length) CSS.highlights.set("chat-nav-hit", new Highlight(...others));
        if (active) CSS.highlights.set("chat-nav-current", new Highlight(active));

        // 0 means "keep it", until the query changes, the bar closes or another
        // hit is picked
        if (this.highlightSeconds > 0) {
            this._highlightTimer = setTimeout(() => this.highlightClear(), this.highlightSeconds * 1000);
        }
    },

    // the webui recycles message DOM while scrolling (stores/ui.js unmounts
    // turns that drift away), which kills the nodes a highlight's ranges point
    // at. a permanent highlight is re-applied to whatever is mounted now.
    queueRepaint() {
        if (this._repaintTimer) return;

        this._repaintTimer = setTimeout(() => {
            this._repaintTimer = null;
            this.repaint();
        }, 120);
    },

    repaint() {
        if (this.highlightSeconds !== 0) return;   // timed flashes are not re-armed
        if (!this.results.length) return;

        this.paintSearch(false);
    },

    scrollToRange(ranges) {
        const container = messagesContainer();
        if (!container) return;

        // a match inside a collapsed chain has no layout box; take the first
        // occurrence that is actually laid out, and otherwise keep the block
        // jump that scrollToTurn already made
        let rect = null;
        for (const range of ranges) {
            const candidate = range.getBoundingClientRect();
            if (candidate && candidate.height) {
                rect = candidate;
                break;
            }
        }
        if (!rect) return;

        const containerRect = container.getBoundingClientRect();
        const offset = rect.top - containerRect.top - containerRect.height * 0.35;
        if (Math.abs(offset) > 8) container.scrollTo({ top: container.scrollTop + offset, behavior: "instant" });
    },

    highlightClear() {
        if (this._highlightTimer) {
            clearTimeout(this._highlightTimer);
            this._highlightTimer = null;
        }
        if (window.CSS && CSS.highlights) {
            CSS.highlights.delete("chat-nav-hit");
            CSS.highlights.delete("chat-nav-current");
        }
    },

    /* -------------------------- template text -------------------------- */

    counterText() {
        if (!this.results.length) return "0 / 0";
        return (this.activeHit < 0 ? 0 : this.activeHit + 1) + " / " + this.results.length;
    },

    statusText() {
        const total = this._total;
        let text = total + (total === 1 ? " match" : " matches");

        if (this._hidden) text += " · " + this._hidden + " hidden";
        if (this._shown > this.results.length) text += " · first " + this.results.length;

        return text;
    },

    emptyText() {
        if (!_index.blocks.length) return "No messages in this chat yet.";
        if (this._hidden) return "Nothing in the enabled kinds — " + this._hidden + " matches in the hidden ones.";
        return "No matches.";
    }
};

// registered before the core stores because extension scripts load first;
// nothing here reads another store at registration time
document.addEventListener("alpine:init", () => {
    Alpine.store("chatNav", CHAT_NAV_STORE);
});

// --------------------------------------------------------- sidebar tab setting

// core builds a tab for every sidebars/*.html it finds, so a module setting
// cannot stop that discovery: "show_sidebar_tab: false" renders only a marker,
// and the tab (plus its now-empty panel) is hidden here.
const HIDE_TAB_CSS = ".sidebar-tab[data-cn-hidden], .sidebar-panel[data-cn-hidden] { display: none !important; }";

function hideChatNavSidebarTab() {
    const marker = document.querySelector('[data-cn-sidebar-tab="off"]');
    if (!marker) return;

    if (!document.getElementById("cn-hide-tab-style")) {
        const style = document.createElement("style");
        style.id = "cn-hide-tab-style";
        style.textContent = HIDE_TAB_CSS;
        document.head.appendChild(style);
    }

    const panel = marker.closest(".sidebar-panel");
    if (panel) panel.dataset.cnHidden = "1";

    const tab = document.querySelector('.sidebar-tab[data-tab="chat_nav/chat_nav"]');
    if (!tab) return;
    tab.dataset.cnHidden = "1";

    // a saved selection pointing at a hidden tab would leave the sidebar empty.
    // the selection now lives in $store.ui (it used to be a field of the
    // .sidebar-shell component, so $data(shell).sidebarTab reads undefined and
    // the stale value survived); setSidebarTab() persists '' for us.
    if (window.Alpine && Alpine.store("ui")) {
        const ui = Alpine.store("ui");
        if (ui.sidebarTab === "chat_nav/chat_nav") ui.setSidebarTab("");
    }
}

document.addEventListener("alpine:initialized", hideChatNavSidebarTab);

// ----------------------------------------------------------- the find bar

const CHAT_NAV_FINDBAR = {
    open: false,
    _inited: false,
    _root: null,

    init() {
        if (this._inited) return;
        this._inited = true;

        this._root = document.querySelector(".cn-find-layer");

        const nav = Alpine.store("chatNav");
        nav.configure();
        nav.ensureReady();

        document.addEventListener("keydown", event => this.onKeydown(event));
    },

    async openBar() {
        if (!this.open) this.open = true;

        Alpine.store("chatNav")._touchUse();

        // x-show (and its transition) may not have painted yet; without this
        // the focus lands on nothing and the field stays empty-looking
        await Alpine.nextTick();

        const input = this._root && this._root.querySelector(".cn-find-input");
        if (!input) return;

        input.focus();
        input.select();

        if (document.activeElement !== input) {
            requestAnimationFrame(() => {
                input.focus();
                input.select();
            });
        }

        // reopening on a leftover query: position on the first match, the way
        // a find bar normally behaves
        const nav = Alpine.store("chatNav");
        if (nav.results.length && nav.activeHit < 0) nav.openHit(0);
    },

    closeBar() {
        this.open = false;
        Alpine.store("chatNav").highlightClear();
    },

    // Ctrl+F replaces the browser's find across the chat window, including
    // while the composer has focus (the browser cannot search the chat
    // anyway). The sidebar and modals keep the native one: there it still
    // has a job.
    onKeydown(event) {
        const nav = Alpine.store("chatNav");
        if (!nav.takeoverCtrlF) return;
        if (!(event.ctrlKey || event.metaKey) || event.altKey || event.shiftKey) return;
        if (event.key.toLowerCase() !== "f") return;
        if (!this.shouldTakeOver(event.target)) return;

        event.preventDefault();
        this.openBar();
    },

    shouldTakeOver(target) {
        // libreta owns Ctrl+F while its cover is open: it has its own
        // find/replace bar for the document being edited
        if (document.body && document.body.dataset.lb) return false;
        if (!(target instanceof Element)) return true;
        return !target.closest("#sidebar, #modals, .lb-cover");
    }
};

// ---------------------------------------------------------- the sidebar

const CHAT_NAV_PANEL = {
    activeBlock: 0,
    visibleBlocks: [],

    _span: 150,
    // a chat up to this many turns lists every one of them: a windowed outline hid
    // the far ends, so a jump target outside active ± 150 could not be clicked at
    // all. past this size the outline goes back to a window around the reader.
    _fullListMax: 1000,
    _inited: false,
    _spyAttached: false,
    _spyTimer: null,
    _seenGen: -1,
    _seenChat: null,
    _root: null,

    init() {
        if (this._inited) return;
        this._inited = true;

        // this.$root, not the first .chat-nav in the page: two hosts can
        // render the panel at once (dock + sidebar)
        this._root = this.$root || document.querySelector(".chat-nav");

        const nav = Alpine.store("chatNav");
        nav.configure();
        nav.ensureReady();

        // the engine rebuilds the index; the panel only owns what is on screen
        Alpine.effect(() => {
            const store = Alpine.store("chatNav");
            const generation = store.generation;
            const chatId = store.chatId;

            if (generation === this._seenGen && chatId === this._seenChat) return;

            const switched = this._seenChat !== null && this._seenChat !== chatId;
            this._seenGen = generation;
            this._seenChat = chatId;

            if (switched) _view.active = 0;
            _view.from = -1;
            _view.to = -1;
            this.activeBlock = _view.active;
            this.refreshWindow();
        });

        requestAnimationFrame(() => this.attachScrollSpy());
    },

    // x-intersect: fired whenever this tab becomes visible
    opened() {
        this.attachScrollSpy();
        this.refreshWindow();
        this.spy();
        this.scrollActiveIntoView();

        // one pass is not enough. x-intersect fires before the panel is laid out
        // when a host switches in (the dock's search tab, a sidebar tab):
        // scrollActiveIntoView() bails on isOpen() because offsetParent is still
        // null, and the row of the active block that spy() just recomputed may
        // not be rendered yet either. measured: opening the dock after scrolling
        // to turn 3 left the outline parked at the old scrollTop with the active
        // row off screen. re-run once layout and the window are actually there.
        requestAnimationFrame(() => this.scrollActiveIntoView());
        Alpine.nextTick(() => this.scrollActiveIntoView());
    },

    refreshWindow() {
        const blocks = _index.blocks;
        if (!blocks.length) {
            _view.from = -1;
            _view.to = -1;
            this.visibleBlocks = [];
            this.activeBlock = 0;
            return;
        }

        const active = Math.min(Math.max(_view.active, 0), blocks.length - 1);
        // every turn is listed while the outline stays cheap; a jump must be
        // possible from anywhere, not only from within a slice around the reader
        const fullList = blocks.length <= this._fullListMax;
        const from = fullList ? 0 : Math.max(0, active - this._span);
        const to = fullList ? blocks.length : Math.min(blocks.length, active + this._span + 1);
        const generation = Alpine.store("chatNav").generation;

        if (from === _view.from && to === _view.to && generation === _view.renderedGen) return;

        const rows = new Array(to - from);
        for (let i = from; i < to; i++) {
            const block = blocks[i];
            rows[i - from] = {
                index: block.index,
                ordinal: block.ordinal,
                role: block.role,
                preview: block.preview,
                tools: block.tools,
                summary: block.summary,
                width: block.width
            };
        }

        _view.from = from;
        _view.to = to;
        _view.renderedGen = generation;
        this.visibleBlocks = rows;
        this.activeBlock = _view.active;
    },

    setActive(index) {
        _view.active = index;
        this.activeBlock = index;
        this.refreshWindow();
        this.scrollActiveIntoView();
    },

    attachScrollSpy() {
        if (this._spyAttached) return;

        const container = document.getElementById("messages");
        if (!container) return;

        this._spyAttached = true;
        container.addEventListener("scroll", () => this.queueSpy(), { passive: true });
    },

    queueSpy() {
        if (this._spyTimer) return;

        this._spyTimer = setTimeout(() => {
            this._spyTimer = null;
            this.spy();
        }, 100);
    },

    // every loaded turn is in the DOM now (no lazy mounting) and data-turn-index carries
    // the absolute turn index, so the active block is the first turn whose bottom edge is
    // inside the viewport - the same rule the outline's own jump uses for its target, which
    // is what stops the highlighted row from pointing somewhere else than the reader.
    spy() {
        if (!_index.blocks.length || !this.isOpen()) return;

        const container = document.getElementById("messages");
        if (!container) return;

        const elements = container.querySelectorAll("[data-turn-index]");
        if (!elements.length) return;

        const top = container.getBoundingClientRect().top + 4;

        let active = Number(elements[0].dataset.turnIndex);
        for (const element of elements) {
            active = Number(element.dataset.turnIndex);
            if (element.getBoundingClientRect().bottom > top) break;
        }

        if (Number.isFinite(active) && active !== _view.active) this.setActive(active);
    },

    scrollActiveIntoView() {
        if (!this.isOpen() || _view.query || !this._root) return;

        const row = this._root.querySelector('.cn-block[data-block="' + _view.active + '"]');
        if (row) row.scrollIntoView({ block: "nearest" });
    },

    isOpen() {
        return !!this._root && this._root.offsetParent !== null;
    },

    emptyOutlineText() {
        return this.visibleBlocks.length ? "" : "No messages in this chat yet.";
    }
};



