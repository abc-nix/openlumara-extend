"""multi_chat — a channel-shaped proxy bound to exactly ONE chat.

Core's turn machinery resolves "the chat" through `channel.context` at every
step (`tc_manager.process` compresses `self.channel.context`, records API usage
against it, drains `self.channel.queued_message`, and `push()`es into it). That
is what pins the framework to one chat at a time.

So each session gets its own proxy that looks like the webui channel to
everything it hands out, but carries:

  * its own `Context` (bound to this chat through a ChatView, see store.py),
  * its own `ToolcallManager` — built on the proxy, so every side effect of the
    tool loop (auto-compaction, token accounting, steering) lands in this
    session's context instead of the chat the window has open,
  * `queued_message` pinned to None, so a session can never steal the window's
    steering slot,
  * `push`/`push_stream` routed to the panel's live feed instead of the chat
    window.

Everything else (manager, API, tool loader, module registry, channel config) is
the real channel's, so prompts, tools and module hooks behave exactly as they do
for a normal turn.

Not solved by the proxy (module-level limits, documented in module.py):
`API.cancel_request` is one global flag, so Stop reaches every live session; and
`manager.channel` keeps pointing at whatever channel sent last, so a tool's
`self.channel.push()` lands in the window.
"""

import core


from collections.abc import Mapping


class _ModuleMap(Mapping):
    """`manager.modules`, minus the modules whose prompt hooks read the WINDOW's
    context (see PromptChannel). Delegates everything else, including `.get()` for
    tool lookups — those never go through this view."""

    def __init__(self, modules, hidden):
        self._modules = modules
        self._hidden = hidden

    def __getitem__(self, key):
        if key in self._hidden:
            raise KeyError(key)
        return self._modules[key]

    def __iter__(self):
        return (key for key in self._modules if key not in self._hidden)

    def __len__(self):
        return sum(1 for _ in self.__iter__())

    def get(self, key, default=None):
        if key in self._hidden:
            return default
        return self._modules.get(key, default)


class _ManagerView:
    """the manager as core's prompt builders see it: everything delegated, only
    `.modules` filtered."""

    def __init__(self, manager, hidden):
        self._manager = manager
        self._modules = _ModuleMap(manager.modules, hidden)

    def __getattr__(self, name):
        return getattr(self._manager, name)

    @property
    def modules(self):
        return self._modules


class PromptChannel:
    """what core's system/end prompt builders see for one session.

    `prompt`-time hooks run on module instances, and a module reads
    `self.channel` — the real webui channel, i.e. the chat the WINDOW has open.
    `token_threshold` is the concrete example: it reports "664.8% of the allowed
    tokens" for the window's chat, and a session inherited that line, which had
    nothing to do with the chat it was answering.

    So the view's channel is this thin façade, whose `.modules` hides the hooks
    that would report another chat's state. Tool lookups do not go through it:
    `ToolcallManager.process()` uses the session proxy's own `manager`.
    """

    def __init__(self, session):
        self._session = session
        self._hidden = session.hidden_prompt_modules

    @property
    def name(self):
        return self._session.name

    @property
    def manager(self):
        return _ManagerView(self._session.manager, self._hidden)

    async def on_system_prompt(self):
        return await self._session.on_system_prompt()

    def log(self, category, message):
        self._session.log(category, message)


class SessionChannel:
    """One chat's channel façade: own context + own tool-call manager."""

    def __init__(self, module, store, chat_id, feed):
        self.module = module
        self.store = store
        self.chat_id = chat_id
        self._feed = feed
        self._real = store.channel

        # the name is the REAL channel's on purpose: core builds the system
        # prompt header from it ("# Current channel: <name>"), and a session must
        # produce byte-identical prompts to the same chat in the chat window.
        self.name = getattr(self._real, "name", "webui")

        # per-session turn state (core keeps these on the channel, which is why
        # two turns on one channel used to overwrite each other)
        self.agentic_loop_start = -1
        self.override_tools = None     # None: use the normally loaded tool set
        self.force_disable_tools = False
        self.sending_message = False
        self.queued_message = None     # never drain the window's steering slot

        # `Context.__init__` builds a throwaway Chat for the channel it is given.
        # That Chat only loads the INDEX (its `.messages` stays None until
        # autoload()), so the cost is one decode and nothing is written. Doing it
        # this way — instead of copying `Context.__init__`'s attribute list —
        # keeps this working if core adds context state later.
        self.context = core.context.Context(self)

        # the view's channel is NOT `self`: core's prompt builders iterate module
        # hooks, and some of those report the WINDOW's chat state (see PromptChannel)
        self.hidden_prompt_modules = self._hidden_modules()
        self.view = store.view(chat_id, channel=PromptChannel(self))
        self.context.chat = self.view
        self.context.invalidate_size_cache()

        # a tool-call manager that points at THIS proxy, not at the real channel
        self.tc_manager = core.toolcalls.ToolcallManager(self)

    def _hidden_modules(self):
        """module names whose prompt hooks are skipped for sessions.

        `token_threshold` reports the WINDOW's chat token use, so a session used to
        carry a warning about a different chat ("664.8% of the allowed tokens"
        while this chat was at 86%). The panel has its own context pill instead.
        """
        raw = self.module.config.get("hidden_prompt_modules", "token_threshold")
        if isinstance(raw, (list, tuple, set)):
            names = raw
        else:
            names = str(raw or "").split(",")

        return {str(name).strip() for name in names if str(name).strip()}

    # ------------------------------------------------------- real-channel passthrough
    @property
    def manager(self):
        return self._real.manager

    @property
    def config(self):
        return self._real.config

    @property
    def tool_loader(self):
        return self._real.tool_loader

    @property
    def turncollector(self):
        return self._real.turncollector

    # ------------------------------------------------------------------- events
    def log(self, category, message):
        try:
            self.module.log(category, message)
        except Exception:
            pass

    def log_error(self, message, e):
        self.log("multi_chat", f"{message}: {core.detail_error(e)}")

    async def on_system_prompt(self):
        """delegate to the real channel, so the prompt matches the window's"""
        return await self._real.on_system_prompt()

    def _extract_content(self, message_dict):
        """core's own helper (plain function, but it lives on the channel class)"""
        return self._real._extract_content(message_dict)

    # ------------------------------------------------------------------- pushes
    async def push(self, message, defer=True):
        """a module/tool pushed a message while THIS session ran.

        It must not appear in the chat window (the window belongs to another
        chat), so it becomes a note in this session's live feed instead. With
        defer=False the note is also part of the conversation, exactly like
        core's Channel.push adds it to context immediately.
        """
        if not isinstance(message, dict):
            message = {"role": "assistant", "content": str(message)}

        content = message.get("content") or ""
        if content and defer:
            # a pushed message is rendered in the panel; defer=False is part of the
            # transcript already (steering / core's push), so a note would duplicate it
            self._feed.emit(self.chat_id, "run_note", text=str(content))

        if not defer:
            await self.context.chat.messages.add(message)

        return True

    async def push_stream(self, stream):
        """core's contract: consume the stream (for display) and return the final
        message object. Used by Context.compress() for its summarization text."""
        content, reasoning = [], []

        async for token in stream:
            token_type = token.get("type")
            if token_type == "content":
                chunk = token.get("content") or ""
                content.append(chunk)
                self._feed.emit(self.chat_id, "content", text=chunk, step=0)
            elif token_type == "reasoning":
                chunk = token.get("content") or ""
                reasoning.append(chunk)
                self._feed.emit(self.chat_id, "reasoning", text=chunk, step=0)

        message = {"role": "assistant"}
        if reasoning:
            message["reasoning_content"] = "".join(reasoning)
        if content:
            message["content"] = "".join(content)
        return message

    # ---------------------------------------------------------------- steering
    async def queue_steering_message(self, message, files=None, commands_authorized=False):
        """hold a message until this run reaches a tool-round boundary.

        Core's own steering slot, but per session: `ToolcallManager.process()`
        drains it between a round's tool responses and the next request (the only
        safe point — a user message can never sit between a tool call and its
        response), and the runner drains it after a chain ends. Without a slot of
        its own a session would either steal the window's queue or lose steering
        entirely.
        """
        if isinstance(message, dict):
            message = message.get("content", "")

        text = str(message or "").strip()
        if not text:
            return None

        current = self.queued_message

        if current is None:
            self.queued_message = {"role": "user", "content": text}
        else:
            # consecutive steering stacks into one message, like core's merge
            joined = f"{current.get('content', '')}\n\n{text}".strip()
            self.queued_message = {"role": "user", "content": joined}

        return {"content": self.queued_message["content"], "is_cmd": False}

    async def drain_queued_message(self):
        """inject the queued steering message into this chat's history.

        `push(..., defer=False)` adds it to the context synchronously (so the next
        `Context.get()` sees it) and shows it in the panel straight away.
        """
        if self.queued_message is None:
            return []

        queued = self.queued_message
        self.queued_message = None

        await self.push(queued, defer=False)
        content = self._extract_content(queued) if isinstance(queued, dict) else str(queued)
        return [{"content": content, "is_cmd": False}]
