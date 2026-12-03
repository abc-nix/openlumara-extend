/* multi_chat — panel store.

   Navigation lives in the sidebar tab (the chat list + options); the chat
   surface (chat/cover.html) only appears once a chat is picked, and it covers
   #chat-window — never the sidebar. Clicking another sidebar tab (Chats
   included) lowers it again, so the normal chat window comes back.

   Core has no module -> frontend push channel (the websocket handler has no
   default branch and extensions cannot subscribe to it), so live data is polled
   from /api/ext/multi_chat/state with a cursor: fast while the surface is up,
   slow while it is down so the rail dot still lights up. */

const MC_POLL_OPEN = 300;
const MC_POLL_CLOSED = 1500;
const MC_SCROLL_SLACK = 120;   // px from the bottom that still counts as "following"
const MC_TURN_PAGE = 25;       // turns per page, like the chat window's own window
const MC_OLDER_TRIGGER = 120;  // px from the top that asks for the previous page

// core builds the tab id as "<module>/<name>" from sidebars/multi_chat.html
const MC_TAB_ID = "multi_chat/multi_chat";

async function mcRequest(path, { method = "GET", params, body } = {}) {
    const allowed = Object.entries(params || {}).filter(([, value]) =>
        value !== null && value !== undefined && value !== "");

    const search = allowed.length
        ? "?" + new URLSearchParams(allowed.map(([key, value]) => [key, String(value)])).toString()
        : "";

    const options = { headers: { Accept: "application/json" } };
    if (method !== "GET") {
        options.method = method;
        options.headers["Content-Type"] = "application/json";
        options.body = JSON.stringify(body || {});
    }

    const response = await fetch(`/api/ext/multi_chat/${path}${search}`, options);

    let payload = null;
    try { payload = await response.json(); } catch (error) { payload = null; }

    if (!payload) throw new Error(`multi_chat: empty response (${response.status})`);
    if (payload.success === false) {
        const detail = typeof payload.data === "string" ? payload.data : JSON.stringify(payload.data);
        throw new Error(detail);
    }
    return payload.data;
}

const MULTI_CHAT_VIEW = {
    /* ---- state ---- */
    isOpen: false,         // the chat surface is up over #chat-window
    groups: [],            // day-grouped chat rows, from the channel's index
    total: 0,
    running: [],           // chat ids with a session in flight
    busy: [],              // chat ids a session holds right now
    loadedId: null,        // the chat the normal chat window has open
    model: "",
    maxParallel: 3,

    activeId: "",          // the chat the surface would show
    activeTitle: "",
    turns: [],             // the LOADED window of turns, grouped like the chat window
    turnStart: 0,          // absolute index of the first loaded turn
    turnTotal: 0,
    hasMoreOlder: false,
    loadingOlder: false,
    feed: null,            // the running session's blocks (live)
    seq: 0,
    draft: "",
    statusText: "",
    statusIsError: false,  // a stop/an error reads differently from a plain note
    context: null,         // {tokens, max, percent, compactions} of the open chat
    contextTokens: 0,      // live figure from token_usage events during a run
    models: [],
    pendingPrompts: [],    // prompts the framework waits on (confirm/ask)
    promptDraft: "",
    editingIndex: null,    // the user message being edited inline, if any
    editDraft: "",
    _timer: null,

    /* ---- lifecycle ---- */
    boot() {
        // one slow poll while the surface is down keeps the rail dot honest
        this.startPolling();
        this.loadSessions();
        this.loadModels();
        this.poll();
    },

    /* after Alpine walked the page: tab buttons exist only now */
    afterInit() {
        this.dropDisabledTab();
        this.syncTabState();
    },

    /* the sidebar tab drives everything:
         - selecting Multi-chat refreshes the list (surface untouched)
         - leaving it (Chats, or any other tab) lowers the surface, so the
           normal chat window is what you land on */
    tabChanged(tab) {
        if (tab === MC_TAB_ID) {
            this.loadSessions();
            return;
        }

        if (this.isOpen) this.hideCover();
    },

    /* picking a chat raises the surface over the chat window */
    async openChat(chatId) {
        if (!chatId) return;

        this.activeId = chatId;
        this.activeTitle = "";
        this.turns = [];
        this.turnStart = 0;
        this.turnTotal = 0;
        this.hasMoreOlder = false;
        this.loadingOlder = false;
        this.feed = null;
        this.statusText = "";
        this.editingIndex = null;
        this.editDraft = "";
        this.isOpen = true;
        this.startPolling();

        await this.loadChat(chatId);
        this.focusInput();
    },

    /* × or Esc: back to the normal chat window, which means also leaving this
       tab (the surface is not a place you stay in with nothing selected) */
    close() {
        this.hideCover();

        try {
            const ui = Alpine.store("ui");
            if (ui && ui.sidebarTab === MC_TAB_ID) ui.setSidebarTab("");
        } catch (error) {
            /* no sidebar on this page */
        }
    },

    hideCover() {
        this.isOpen = false;
        this.startPolling();
    },

    startPolling() {
        if (this._timer) {
            clearInterval(this._timer);
            this._timer = null;
        }
        const interval = this.isOpen ? MC_POLL_OPEN : MC_POLL_CLOSED;
        this._timer = setInterval(() => this.poll(), interval);
    },

    /* ---- reads ---- */
    isActive(chatId) {
        return !!chatId && this.activeId === chatId;
    },

    isRunning(chatId) {
        return !!chatId && this.running.includes(chatId);
    },

    isInWindow(chatId) {
        return !!chatId && this.loadedId === chatId;
    },

    isAnythingRunning() {
        return this.running.length > 0;
    },

    runningLabel() {
        const count = this.running.length;
        if (!count) return "";
        return count === 1 ? "1 session running" : `${count} sessions running`;
    },

    findChat(chatId) {
        for (const group of this.groups) {
            for (const row of (group.chats || [])) {
                if (row.id === chatId) return row;
            }
        }
        return null;
    },

    /* ---- the rail tab ---- */
    tabButton() {
        return document.querySelector(
            `.sidebar-tab-list .sidebar-tab[data-tab="${MC_TAB_ID}"]`);
    },

    syncTabState() {
        const tab = this.tabButton();
        if (!tab) return;
        tab.classList.toggle("mc-has-run", this.isAnythingRunning());
    },

    /* a setting alone cannot stop core from building the tab (it discovers
       sidebars/*.html), so the template leaves a marker and this removes it */
    dropDisabledTab() {
        if (!document.querySelector("[data-mc-tab-off]")) return;

        const tab = this.tabButton();
        if (tab) tab.remove();

        try {
            if (Alpine.store("ui").sidebarTab === MC_TAB_ID) Alpine.store("ui").setSidebarTab("");
        } catch (error) {
            /* no sidebar on this page */
        }
    },

    /* ---- polling ---- */
    async poll() {
        try {
            const data = await mcRequest("state", { params: { since: this.seq } });
            this.seq = typeof data.seq === "number" ? data.seq : this.seq;

            this.running = (data.running || []).map((job) => job.chat_id).filter(Boolean);
            if (data.busy) this.busy = data.busy;
            if (data.loaded !== undefined) this.loadedId = data.loaded || null;
            if (data.pending_prompts) this.pendingPrompts = data.pending_prompts;

            this.applyEvents(data.events || []);
            this.syncFeed(data.running || []);
            this.syncTabState();
        } catch (error) {
            if (this.isOpen) this.note(error);
        }
    },

    applyEvents(events) {
        for (const event of events) {
            if (event.chat_id !== this.activeId) continue;

            if (event.kind === "run_start") {
                this.statusText = "";
                this.statusIsError = false;
                this.loadChat(this.activeId);
            } else if (event.kind === "run_end") {
                this.loadChat(this.activeId);
                this.loadSessions();
            } else if (event.kind === "run_stopped") {
                // a stop is not a failure: whatever had streamed is now in the
                // history (the backend stores the cut step), so reload and show
                // a neutral note instead of a red error
                this.statusText = "stopped before the reply finished";
                this.statusIsError = false;
                this.loadChat(this.activeId);
                this.loadSessions();
            } else if (event.kind === "token_usage") {
                this.contextTokens = Number(event.value || 0);
            } else if (event.kind === "run_note") {
                // a steering message landed (or a repair note): the history changed
                this.loadChat(this.activeId);
            } else if (event.kind === "run_error") {
                this.statusText = event.text || "the session failed";
                this.statusIsError = true;
                this.loadChat(this.activeId);
            }
        }
    },

    syncFeed(jobs) {
        const job = jobs.find((entry) => entry.chat_id === this.activeId) || null;

        if (!job) {
            // run finished: the grouped transcript is now the truth
            if (this.feed && !this.isRunning(this.activeId)) this.feed = null;
            return;
        }

        this.feed = {
            blocks: job.blocks || [],
            step: job.step || 0,
            steps: job.steps || 0,
            progress: job.progress || "",
        };
        this.scrollToBottom();
    },

    /* ---- loading ---- */
    async loadSessions() {
        try {
            const data = await mcRequest("sessions", {
                params: { tz_offset: new Date().getTimezoneOffset() },
            });

            this.groups = data.groups || [];
            this.total = data.total || 0;
            this.running = data.running || [];
            if (data.busy) this.busy = data.busy;
            this.loadedId = data.loaded || null;
            this.model = data.model || "";
            this.maxParallel = data.max_parallel || 3;

            // the open chat was deleted from the other surface
            if (this.activeId && !this.findChat(this.activeId)) {
                this.activeId = "";
                this.activeTitle = "";
                this.turns = [];
                this.feed = null;
                this.hideCover();
            }

            this.syncTabState();
        } catch (error) {
            if (this.isOpen) this.note(error);
        }
    },

    async loadChat(chatId) {
        if (!chatId) return;

        try {
            const data = await mcRequest("chat", {
                params: { id: chatId, limit: MC_TURN_PAGE },
            });
            if (data.chat_id !== this.activeId) return;   // the user switched meanwhile

            this.activeTitle = (data.chat && data.chat.title) || "New chat";
            this.turns = data.turns || [];
            this.context = data.context || null;
            this.contextTokens = this.context ? this.context.tokens : 0;

            const page = data.turn_page || {};
            this.turnStart = typeof page.start === "number" ? page.start : 0;
            this.turnTotal = typeof page.total === "number" ? page.total : this.turns.length;
            this.hasMoreOlder = !!page.has_more;
            this.loadingOlder = false;

            if (data.loaded_in_window) this.loadedId = chatId;

            if (data.feed) {
                this.feed = {
                    blocks: data.feed.blocks || [],
                    step: data.feed.step || 0,
                    steps: data.feed.steps || 0,
                    progress: data.feed.progress || "",
                };
            } else if (!this.isRunning(chatId)) {
                this.feed = null;
            }

            this.scrollToBottom(true);
        } catch (error) {
            this.note(error);
        }
    },

    /* ---- paging older turns ---- */
    /* the window holds the newest page; scrolling to the top (or the "older"
       button) pulls the previous one. The scroll offset is corrected by the
       height the prepended turns added, so the reading position does not jump. */
    async loadOlderTurns() {
        if (!this.activeId || this.loadingOlder || !this.hasMoreOlder) return;

        const chatId = this.activeId;
        this.loadingOlder = true;

        const area = document.getElementById("mc-turns");
        const heightBefore = area ? area.scrollHeight : 0;

        try {
            const data = await mcRequest("chat", {
                params: { id: chatId, before: this.turnStart, limit: MC_TURN_PAGE },
            });
            if (data.chat_id !== this.activeId) return;   // switched chats meanwhile

            const page = data.turn_page || {};
            this.turns = [...(data.turns || []), ...this.turns];
            this.turnStart = typeof page.start === "number" ? page.start : 0;
            this.turnTotal = typeof page.total === "number" ? page.total : this.turnTotal;
            this.hasMoreOlder = !!page.has_more;

            requestAnimationFrame(() => {
                const node = document.getElementById("mc-turns");
                if (node) node.scrollTop += node.scrollHeight - heightBefore;
            });
        } catch (error) {
            this.note(error);
        } finally {
            this.loadingOlder = false;
        }
    },

    maybeLoadOlder(event) {
        const area = event && event.target;
        if (!area) return;
        if (area.scrollTop > MC_OLDER_TRIGGER) return;
        if (!this.hasMoreOlder || this.loadingOlder) return;
        this.loadOlderTurns();
    },

    /* ---- message actions (locked while that chat runs) ---- */
    isLocked() {
        return this.isRunning(this.activeId);
    },

    /* the text a Copy button puts on the clipboard: the turn's answer, or the
       user message's text */
    turnText(turn) {
        if (!turn) return "";

        if (turn.role === "user") return this.userText(turn);

        return (turn.final_messages || [])
            .map((message) => (typeof message.content === "string" ? message.content : ""))
            .filter(Boolean)
            .join("\n\n");
    },

    async copyTurn(turn) {
        const text = this.turnText(turn);
        if (!text) {
            this.statusText = "nothing to copy";
            this.statusIsError = false;
            return;
        }

        try {
            await navigator.clipboard.writeText(text);
            this.statusText = "copied";
            this.statusIsError = false;
        } catch (error) {
            this.note(error);
        }
    },

    beginEdit(turn) {
        if (this.isLocked()) return;
        this.editingIndex = turn.first_message_index;
        this.editDraft = this.userText(turn);
    },

    cancelEdit() {
        this.editingIndex = null;
        this.editDraft = "";
    },

    async saveEdit() {
        const index = this.editingIndex;
        if (index === null || index === undefined) return;

        try {
            await mcRequest("edit", {
                method: "POST",
                body: { chat_id: this.activeId, index, content: this.editDraft || "" },
            });
            this.cancelEdit();
            await this.loadChat(this.activeId);
        } catch (error) {
            this.note(error);
        }
    },

    async deleteFrom(turn) {
        if (this.isLocked()) return;

        const index = turn.role === "user" ? turn.first_message_index : turn.last_message_index;
        if (!confirm("Delete this message and everything after it, in this chat?")) return;

        try {
            await mcRequest("delete-from", {
                method: "POST",
                body: { chat_id: this.activeId, index },
            });
            await this.loadChat(this.activeId);
            await this.loadSessions();
        } catch (error) {
            this.note(error);
        }
    },

    async regenerate(turn) {
        if (this.isLocked()) return;

        const index = turn.role === "user" ? turn.first_message_index : turn.last_message_index;

        try {
            await mcRequest("regenerate", {
                method: "POST",
                body: { chat_id: this.activeId, index },
            });
            // the run_start event reloads the chat once the turn is under way
        } catch (error) {
            this.note(error);
        }
    },

    /* ---- actions ---- */
    async send() {
        const chatId = this.activeId;
        const text = (this.draft || "").trim();

        if (!chatId) {
            this.statusText = "pick a chat first";
            return;
        }
        if (!text) return;

        const running = this.isRunning(chatId);

        this.draft = "";
        this.statusText = "";
        this.statusIsError = false;

        try {
            if (running) {
                // core's steering: held until the run reaches a tool-round
                // boundary, then injected into this chat and answered in-turn
                await mcRequest("steer", { method: "POST", body: { chat_id: chatId, text } });
                this.statusText = "steering queued — it lands at the next tool round";
            } else {
                await mcRequest("send", { method: "POST", body: { chat_id: chatId, text } });
            }
        } catch (error) {
            this.draft = text;      // keep what the user typed
            this.note(error);
        }
    },

    /* a tool is waiting on a confirmation/answer. Core's own dialog lives inside
       #chat-window (covered by this surface) and its browser side holds only one
       prompt, so the panel answers from the server's list instead. */
    async answerPrompt(prompt, value) {
        if (!prompt || !prompt.id) return;

        const id = prompt.id;
        const answer = value === undefined || value === null ? "" : value;

        this.pendingPrompts = this.pendingPrompts.filter((entry) => entry.id !== id);
        this.promptDraft = "";

        try {
            await mcRequest("answer", { method: "POST", body: { id, answer } });
        } catch (error) {
            this.note(error);
            this.poll();          // restore the real list
        }
    },

    answerDraft(prompt) {
        this.answerPrompt(prompt, this.promptDraft);
    },

    async stopRow(chatId) {
        if (!chatId) return;
        try {
            await mcRequest("stop", { method: "POST", body: { chat_id: chatId } });
        } catch (error) {
            this.note(error);
        }
    },

    async stop() {
        if (!this.activeId) return;

        this.statusText = "stopping…";
        this.statusIsError = false;
        await this.stopRow(this.activeId);
    },

    /* hand the chat over to the normal window: core loads it there, and this
       surface gets out of the way. From that point core owns the file. */
    async showInWindow(chatId) {
        if (!chatId) return;

        try {
            await mcRequest("focus-window", { method: "POST", body: { chat_id: chatId } });
            this.hideCover();

            const ui = Alpine.store("ui");
            if (ui && ui.sidebarTab === MC_TAB_ID) ui.setSidebarTab("");
        } catch (error) {
            this.note(error);
        }
    },

    async newChat() {
        try {
            const data = await mcRequest("new", { method: "POST", body: { title: "" } });
            await this.loadSessions();
            await this.openChat(data.chat_id);
        } catch (error) {
            this.note(error);
        }
    },

    async deleteChat(chatId) {
        if (!chatId) return;
        if (!confirm("Delete this chat and its history? This is the normal chat history, not a panel copy.")) return;

        try {
            await mcRequest("delete", { method: "POST", body: { chat_id: chatId } });
            if (this.activeId === chatId) {
                this.activeId = "";
                this.activeTitle = "";
                this.turns = [];
                this.feed = null;
                this.hideCover();
            }
            await this.loadSessions();
        } catch (error) {
            this.note(error);
        }
    },

    /* ---- rendering helpers (never raw HTML) ---- */
    userText(turn) {
        const first = (turn.messages || [])[0] || {};
        const content = first.content;

        if (typeof content === "string") return content;
        if (Array.isArray(content)) {
            return content
                .filter((part) => part && part.type === "text")
                .map((part) => part.text || "")
                .join("\n");
        }
        return "";
    },

    assistantParts(turn) {
        const parts = [];
        for (const message of (turn.messages || [])) {
            if (message.role !== "assistant") continue;
            if (!message.content) continue;

            parts.push({
                role: "assistant",
                content: message.content,
                _mcKey: `${turn.first_message_index}:${parts.length}`,
            });
        }
        return parts;
    },

    toolCount(turn) {
        return (turn.messages || []).filter((message) => message.tool_calls).length;
    },

    /* what a running session is doing while nothing streams: prefill/model load
       from the backend's progress line, or a plain "waiting for the model…" so a
       long prefill does not read as a stuck chat */
    waitingLabel() {
        if (!this.feed) return "";

        const progress = (this.feed.progress || "").trim();
        if (progress) return progress;

        if (!(this.feed.blocks || []).length) return "waiting for the model…";
        return "";
    },

    /* ---- context pill ---- */
    contextLabel() {
        const info = this.context;
        const tokens = this.contextTokens || (info ? info.tokens : 0);

        if (!tokens) return "context —";

        const pretty = (value) => {
            if (value < 1000) return String(value);
            const scaled = (value / 1000).toFixed(1);
            return (scaled.endsWith(".0") ? scaled.slice(0, -2) : scaled) + "k";
        };

        const max = info ? info.max : 0;
        const windowSize = info ? info.window : 0;
        const percent = max ? Math.round((tokens / max) * 100) : (info ? info.percent : 0);

        // the percentage is against the configured BUDGET (what core compacts on),
        // which can be far smaller than the model's real window; when it is, say so
        const windowNote = windowSize && windowSize > max
            ? ` · window ${pretty(windowSize)}`
            : "";

        return max
            ? `${pretty(tokens)} / ${pretty(max)} · ${percent}%${windowNote}`
            : `${pretty(tokens)} tokens`;
    },

    contextTitle() {
        const info = this.context;
        if (!info) return "no measurement yet";

        const parts = [];
        if (info.api_measured) parts.push("measured by the API");
        if (info.compactions) parts.push(`${info.compactions} compaction(s)`);
        if (info.messages) parts.push(`${info.messages} messages`);

        if (info.max) {
            parts.push(`${info.max} token budget (api.max_context, the cap core compacts on)`);
        }
        if (info.window) {
            parts.push(`${info.window} window the model advertises`);
        }
        if (info.over_budget) {
            parts.push("over the configured budget");
        }

        return parts.join(" · ") || "estimated";
    },

    /* ---- model (panel-wide: every session re-requests with core's model) ---- */
    async loadModels() {
        try {
            const data = await mcRequest("models");
            this.models = data.models || [];
            this.model = data.current || this.model;
        } catch (error) {
            if (this.isOpen) this.note(error);
        }
    },

    async setModel(event) {
        const name = event && event.target ? event.target.value : "";
        if (!name) return;

        try {
            const data = await mcRequest("set-model", { method: "POST", body: { name } });
            this.model = data.current || name;
        } catch (error) {
            this.note(error);
            this.loadModels();
        }
    },

    /* ---- small utilities ---- */
    note(error) {
        this.statusText = String(error && error.message ? error.message : error);
        this.statusIsError = true;
    },

    enterSend(event) {
        if (event.shiftKey) return;     // newline
        event.preventDefault();
        this.send();
    },

    focusInput() {
        setTimeout(() => {
            const input = document.getElementById("mc-input");
            if (input) input.focus();
        }, 40);
    },

    scrollToBottom(force = false) {
        const area = document.getElementById("mc-turns");
        if (!area) return;

        const nearBottom =
            area.scrollHeight - area.scrollTop - area.clientHeight < MC_SCROLL_SLACK;

        if (!force && !nearBottom) return;

        requestAnimationFrame(() => {
            const node = document.getElementById("mc-turns");
            if (node) node.scrollTop = node.scrollHeight;
        });
    },
};

/* ---- bootstrap ---- */
document.addEventListener("alpine:init", () => {
    Alpine.store("multiChat", MULTI_CHAT_VIEW);
    try {
        Alpine.store("multiChat").boot();
    } catch (error) {
        /* no chat surface on this page */
    }
});

document.addEventListener("alpine:initialized", () => {
    try {
        Alpine.store("multiChat").afterInit();
    } catch (error) {
        /* store not registered (module disabled) */
    }
});
