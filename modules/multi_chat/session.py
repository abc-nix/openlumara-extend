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
        self.view = store.view(chat_id, channel=self)
        self.context.chat = self.view
        self.context.invalidate_size_cache()

        # a tool-call manager that points at THIS proxy, not at the real channel
        self.tc_manager = core.toolcalls.ToolcallManager(self)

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
        if content:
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

    async def drain_queued_message(self):
        """no steering queue for sessions: the window's slot is not ours"""
        return []
