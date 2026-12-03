"""multi_chat — the shared chat store, and the rules that keep two drivers from
overwriting each other.

The webui channel owns one chat store per channel: an index
(`data/chats/<channel>/index.mp`) and one history file per chat
(`data/chats/<channel>/history/<chat_id>.json`). A chat opened in the panel has
to be the SAME chat the normal chat window shows, so this module never keeps a
store of its own: it works on the channel's index and on the same history files.

Two facts about core's storage drive everything below:

  * `StorageList.save()` writes the WHOLE in-memory list (`core/storage.py:130`),
    and `Messages.add()` appends + saves without reloading first. There is no
    merge anywhere: two live instances over one history file silently drop each
    other's messages (last writer wins).
  * `core.chat.Chat` keeps exactly one loaded chat: `chat.messages` is the only
    `Messages` instance that exists, for `chat.current`.

So the invariant this file enforces is ONE LIVE OWNER PER HISTORY FILE, resolved
at every access rather than at open time:

  * the chat that the core channel has loaded  -> core's own `chat.messages` is
    the owner. Ours is dropped immediately, and we route through core's.
  * any other chat                             -> we own it, through
    `OwnedHistory`, and core has no instance for that file (its `Messages` only
    ever exists for the loaded chat).

The second case is why we cannot simply build `core.messages.Messages` for the
other chats: `Messages.add()` calls `channel.context.is_over_threshold()/compress()`
(that would compact the ACTIVE chat) and `save()` -> `update_timestamp()` writes
`chat.data[chat.current]` (the wrong index entry). OwnedHistory does the same
file work — timestamp, title, save — against the right chat.

`ChatView` then presents ONE index entry as if it were `core.chat.Chat`, so the
core machinery that is written against `chat.current` / `chat.messages` /
`chat.data[current]` (Context.get, get_size, record_api_usage, get_total_tokens,
compress) works per chat instead of leaking into the active one. Its
`get_system_prompt` / `get_end_prompt` are core's own functions, bound to the
view: the prompt for a chat is built from that chat's metadata, character and
module hooks, and cached on the view (core caches it on the Chat object, which
is shared across chat ids and therefore wrong for this).
"""

import asyncio
import datetime
import os
import time
import types

import ulid

import core

DEFAULT_TITLE = "New chat"


def _now():
    return datetime.datetime.utcnow().isoformat()


def last_message_with_role(messages, role, cutoff_index=None):
    """index of the newest message with `role`, at or before `cutoff_index`.

    Core's `Messages.get_last_message_with_role`, over a plain list, so it works
    the same for the chat core owns and for one we own.
    """
    if not messages:
        return -1

    start = len(messages) - 1
    if cutoff_index is not None:
        start = min(int(cutoff_index), len(messages) - 1)

    for index in range(start, -1, -1):
        if messages[index].get("role") == role:
            return index
    return -1


def repair_history(messages):
    """drop an incomplete trailing tool round (a cut turn, crash or API error).

    OpenAI's message format requires every `tool_calls` id to be answered by a
    `tool` message right after the assistant message. A turn that dies mid-round
    leaves a dangling call, and the NEXT request built from that history would be
    invalid — so the cheapest valid fix is truncating at that assistant message.
    (Same rule delegate's store applies to its transcripts.)

    Returns (kept messages, dropped: bool).
    """
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message.get("role") != "assistant" or not message.get("tool_calls"):
            continue

        needed = {call.get("id") for call in message["tool_calls"] if call.get("id")}
        if not needed:
            return messages, False

        answered = {
            reply.get("tool_call_id")
            for reply in messages[index + 1:]
            if reply.get("role") == "tool"
        }
        if needed - answered:
            return messages[:index], True

        return messages, False

    return messages, False


class OwnedHistory:
    """A chat history we own, in core's exact file format.

    Stands in for `core.messages.Messages` on a chat the core channel has NOT
    loaded, keeping the parts that matter (append + timestamp + title + save)
    and dropping the parts that would act on the active chat (auto-compression,
    index writes tied to `chat.current`).

    `revision` is kept because `Context.get_size()` caches on it.
    """

    def __init__(self, store, chat_id):
        self.store = store
        self.chat_id = chat_id
        self.channel = store.channel

        core_chat = store.core_chat
        # exactly the name core.messages.Messages builds (core/messages.py:12)
        self.path = os.path.join(core_chat.path, "history", chat_id)
        self.data = core.storage.StorageList(self.path, "json")
        self.data.pretty = False

        self.revision = 0
        self.mutated_below = None

    # ------------------------------------------------------------------ read
    async def get(self, index=None):
        """the history list, or one message. `load()` is mtime-gated, so a file
        rewritten by the chat window is picked up the next time we touch it."""
        self.data.load()

        if index is not None:
            if index >= len(self.data):
                raise Exception("Invalid message index")
            return self.data[index]

        return self.data

    # ----------------------------------------------------------------- write
    async def add(self, message: dict, cmd=False, ghost=False, hide=False):
        """append a message, mirroring core's Messages.add.

        The reload first is the load-bearing line: a save writes the WHOLE list,
        and our instance can be older than the file. That happens without any
        polling race — the user opens this chat in the window, replies, switches
        away again, and our instance is still holding the pre-reply list.

        The reload is forced rather than mtime-gated: `StorageList._file_changed`
        compares float mtimes, and two writes inside the same microsecond compare
        equal, which would skip the reload exactly when it matters (our own test
        suite reproduced it). Appends are one per message, so the cost is a parse
        per message, not per token.
        """
        self.data._last_modified = 0.0
        self.data.load()

        new_message = message.copy()
        new_message.setdefault("_metadata", {})

        title = None
        if (not self.store.title_of(self.chat_id) or self.store.title_of(self.chat_id) == DEFAULT_TITLE) \
                and message.get("role") == "user" and not cmd:
            content = self.channel._extract_content(new_message)
            if isinstance(content, str) and content:
                title = content[:100] + ".." if len(content) > 100 else content

        new_message["_metadata"]["timestamp"] = int(time.time())

        if ghost:
            new_message["_metadata"]["ghost"] = True
        if hide:
            new_message["_metadata"]["hide"] = True
        if cmd:
            new_message["_metadata"]["is_cmd"] = True

        # same hook core runs, so the AI sees the same injected text here
        injections = []
        if message.get("role") == "user":
            for module_name, module in self.channel.manager.modules.items():
                if hasattr(module, "on_message_inject"):
                    try:
                        injection = await module.on_message_inject(new_message.get("content"))
                        if injection:
                            injections.append(injection)
                    except Exception as e:
                        self.status(f"{module_name}: on_message_inject failed: {core.detail_error(e)}")

            if injections:
                new_message["_metadata"]["injection"] = "\n\n".join(injections)

        self.data.append(new_message)
        self.revision += 1
        await self.save()
        await self.store.touch(self.chat_id, title=title)
        return True

    async def save(self):
        # the history file only; the index is touched by touch()
        return await self.data.save_async()

    async def truncate_at(self, index):
        """drop everything from `index` on — core's Messages.delete_from, for a
        chat core does not have loaded (a dangling tool round, a cut turn)."""
        self.data.load()
        self.data.load(self.data[:max(0, int(index))])
        self.revision += 1
        await self.save()
        await self.store.touch(self.chat_id)
        return True

    async def edit(self, index, message):
        """replace one message — core's Messages.edit, for a chat we own"""
        self.data.load()

        if index < 0 or index >= len(self.data):
            return False

        self.data[index] = dict(message)
        self.revision += 1
        await self.save()
        await self.store.touch(self.chat_id)
        return True

    # ------------------------------------------------------------------ misc
    def status(self, message):
        self.store.log(f"multi_chat: {message}")


class ChatView:
    """One entry of the shared index, presented as `core.chat.Chat`.

    Only the surface core's Context actually uses is implemented: `current`
    (index into the shared list), `messages` (resolved live, see ChatStore),
    `data` (the SAME StorageList the channel uses), `get/set/save/
    update_timestamp`, plus core's own prompt builders bound onto it.
    """

    def __init__(self, store, chat_id, channel=None):
        self.store = store
        self.chat_id = chat_id

        core_chat = store.core_chat
        self.path = core_chat.path
        self.data = core_chat.data          # by reference, never a new list
        self.current_save_path = None
        self._cached_system_prompt = None
        self._index_cache = None
        self._channel = channel             # the session proxy, when there is one

        # core's prompt builders, bound to this view: they read `self.get(...)`
        # for the chat's metadata and `self._cached_system_prompt` for the
        # freeze, so the prompt belongs to THIS chat instead of the loaded one.
        self.get_system_prompt = types.MethodType(core.chat.Chat.get_system_prompt, self)
        self.get_end_prompt = types.MethodType(core.chat.Chat.get_end_prompt, self)

    # ------------------------------------------------------------- resolving
    @property
    def channel(self):
        """the session's channel proxy: same prompts, config and manager as the
        real channel, but its own context. Views built outside a turn (route
        handlers reading a transcript) fall back to the real channel."""
        return self._channel or self.store.session_channel or self.store.channel

    @property
    def current(self):
        """index of this chat in the shared list, resolved live: chats can be
        created or deleted from either surface while a turn is running, which
        shifts indices under a captured int."""
        index = self.store.index_of(self.chat_id, cached=self._index_cache)
        self._index_cache = index
        return index

    @property
    def messages(self):
        """resolved on every access, never captured: the owner can change
        mid-turn when the user opens this chat in the normal chat window."""
        return self.store.messages_for(self.chat_id)

    def refresh(self):
        """re-align with the shared index (chat may have been deleted)."""
        self.data = self.store.core_chat.data
        self._index_cache = None
        return self.current is not None

    # ------------------------------------------------------------- Chat-like
    def get(self, key=None, default=None, index=None):
        position = self.current
        if position is None or position >= len(self.data):
            return {} if key is None else default

        entry = self.data[position]
        if key is None:
            return entry
        return entry.get(key, default)

    async def set(self, key, value, index=None):
        self.refresh()
        if self.current is None:
            return False
        self.data[self.current][key] = value
        return True

    async def save(self):
        """saves the shared index (the channel's own object), like Chat.save"""
        await asyncio.to_thread(self.data.save)

    async def update_timestamp(self):
        await self.set("updated", _now())
        await self.save()

    async def add(self, message):
        """convenience: append a message to this chat's history"""
        return await self.messages.add(message)


class ChatStore:
    """The one place that decides who writes which chat history file."""

    def __init__(self, module):
        self.module = module
        self._owned = {}            # chat_id -> OwnedHistory (only when we own it)
        self._locks = {}            # chat_id -> asyncio.Lock
        self.claims = {}            # chat_id -> {run_id, since, preview}
        self.session_channel = None  # set by session.py once the proxy exists

    # ------------------------------------------------------------ core access
    @property
    def channel(self):
        """the channel whose chats we drive — the webui one, never
        `manager.channel` (that flips to whichever channel last sent)."""
        manager = self.module.manager
        name = str(self.module.config.get("target_channel") or "webui")

        for pool in (getattr(manager, "channels", {}) or {},
                     getattr(manager, "user_channels", {}) or {}):
            channel = pool.get(name)
            if channel is not None and getattr(channel, "context", None) is not None:
                return channel

        # fall back to whatever is loaded, so the module still works if the
        # channel was renamed or the setting is wrong
        return manager.channel

    @property
    def core_chat(self):
        return self.channel.context.chat

    def index_of(self, chat_id, cached=None):
        """position of a chat id in the shared index. `cached` is the last known
        position: verified before it is trusted, because chats inserted or
        deleted from either surface shift it."""
        data = self.core_chat.data
        wanted = str(chat_id)

        if cached is not None and 0 <= cached < len(data):
            if str(data[cached].get("id")) == wanted:
                return cached

        for position, entry in enumerate(data):
            if str(entry.get("id")) == wanted:
                return position
        return None

    def title_of(self, chat_id):
        index = self.index_of(chat_id)
        if index is None:
            return None
        return self.core_chat.data[index].get("title")

    def is_loaded(self, chat_id):
        """True when the core channel has this chat loaded (so core owns the
        file and its context/engine is the one attached to it)."""
        chat = self.core_chat
        try:
            if chat.current is None:
                return False
            return str(chat.get("id")) == str(chat_id)
        except Exception:
            return False

    def log(self, message):
        try:
            self.module.log("multi_chat", message)
        except Exception:
            pass

    # ------------------------------------------------------------ ownership
    def messages_for(self, chat_id):
        """the ONE live instance allowed to write this chat's history file.

        Called on every read/write (ChatView.messages is a property) so a turn
        that started while we owned a chat keeps working after the user opens
        that chat in the normal window, and vice versa.
        """
        if self.is_loaded(chat_id):
            # core owns it now: drop ours, never two instances on one file
            self._owned.pop(chat_id, None)
            return self.core_chat.messages

        owned = self._owned.get(chat_id)
        if owned is None:
            owned = OwnedHistory(self, chat_id)
            self._owned[chat_id] = owned
        return owned

    def drop_owned(self, chat_id):
        """forget our instance for a chat (its file is owned by core now)"""
        self._owned.pop(chat_id, None)

    def drop_stale(self):
        """drop every instance whose chat the core channel has loaded in the
        meantime. Cheap enough to run from every panel poll."""
        if not self._owned:
            return 0

        loaded = None
        if self.core_chat.current is not None:
            try:
                loaded = str(self.core_chat.get("id"))
            except Exception:
                loaded = None

        dropped = 0
        for chat_id in list(self._owned):
            if loaded is not None and str(chat_id) == loaded:
                self._owned.pop(chat_id, None)
                dropped += 1
        return dropped

    def view(self, chat_id, channel=None):
        if self.index_of(chat_id) is None:
            return None
        return ChatView(self, chat_id, channel=channel)

    # --------------------------------------------------------------- locks
    def lock(self, chat_id):
        lock = self._locks.get(chat_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[chat_id] = lock
        return lock

    def claim(self, chat_id, run_id, preview=""):
        self.claims[chat_id] = {
            "run_id": run_id,
            "since": int(time.time()),
            "preview": str(preview or "")[:80],
        }

    def release(self, chat_id, run_id=None):
        held = self.claims.get(chat_id)
        if held is None:
            return
        if run_id is not None and held.get("run_id") != run_id:
            return
        self.claims.pop(chat_id, None)

    def busy_here(self, chat_id):
        """True when a multi_chat turn is already running in that chat"""
        return chat_id in self.claims

    def busy_in_window(self, chat_id):
        """True when the core channel is mid-turn in that chat. Core has no
        per-chat lock: `sending_message` plus the loaded chat id is all we get."""
        channel = self.channel
        if not getattr(channel, "sending_message", False):
            return False
        try:
            return self.is_loaded(chat_id) and channel.context.chat.get("id") is not None
        except Exception:
            return False

    # ----------------------------------------------------------- mutations
    async def touch(self, chat_id, title=None):
        """bump a chat's `updated` (and optionally its title) in the shared
        index. The channel's own StorageList object, so the window and the
        sidebar see the change without reloading anything."""
        index = self.index_of(chat_id)
        if index is None:
            return False

        entry = self.core_chat.data[index]
        entry["updated"] = _now()
        if title:
            entry["title"] = title

        await asyncio.to_thread(self.core_chat.data.save)
        return True

    async def create(self, title=DEFAULT_TITLE, category="general", tags=None, metadata=None):
        """create a chat in the channel's normal history (NOT the panel's own
        store), exactly like core's Chat.new — without stealing `current`."""
        core_chat = self.core_chat
        now = _now()

        chat_id = str(ulid.ULID())[-8:]
        while core_chat._find_index(chat_id) is not None:
            chat_id = str(ulid.ULID())[-8:]

        core_chat.data.append({
            "id": chat_id,
            "title": (title or "").strip() or DEFAULT_TITLE,
            "category": category or "general",
            "tags": list(tags or []),
            "token_usage": 0,
            "token_usage_mark": 0,
            "metadata": dict(metadata or {}),
            "created": now,
            "updated": now,
        })
        await asyncio.to_thread(core_chat.data.save)
        return chat_id

    async def rename(self, chat_id, title):
        title = (title or "").strip()
        if not title:
            return False
        return await self.touch(chat_id, title=title[:120])

    async def set_category(self, chat_id, category):
        index = self.index_of(chat_id)
        if index is None:
            return False
        self.core_chat.data[index]["category"] = category or "general"
        await asyncio.to_thread(self.core_chat.data.save)
        return True

    async def set_tags(self, chat_id, tags):
        index = self.index_of(chat_id)
        if index is None:
            return False
        self.core_chat.data[index]["tags"] = list(tags or [])
        await asyncio.to_thread(self.core_chat.data.save)
        return True

    async def remove(self, chat_id):
        """delete a chat and its history file.

        Every refusal is checked BEFORE anything is removed: deleting through
        the panel must not leave the channel pointing at a missing chat.
        """
        if self.is_loaded(chat_id):
            return False, "that chat is open in the chat window — switch away from it first"

        if self.busy_here(chat_id):
            return False, "a session is running in that chat — stop it first"

        index = self.index_of(chat_id)
        if index is None:
            return False, "no such chat"

        core_chat = self.core_chat
        # `current` is a position, so removing an earlier entry shifts the
        # loaded chat's index; core's own Chat.delete re-derives it (and
        # rewrites the autoload file, so a restart agrees). Swapping the loaded
        # chat's Messages under a live turn is not worth it, so that case is
        # refused up front instead of bailing half way.
        shifts_loaded = core_chat.current is not None and index < core_chat.current
        if shifts_loaded and getattr(self.channel, "sending_message", False):
            return False, "a turn is running in the chat window — delete this chat when it is idle"

        path = core.get_data_path(
            os.path.join(core_chat.path, "history", f"{chat_id}.json")
        )
        try:
            os.remove(path)
        except FileNotFoundError:
            pass

        self.drop_owned(chat_id)
        core_chat.data.pop(index)

        if shifts_loaded:
            await core_chat._set_current(core_chat.current - 1)

        await asyncio.to_thread(core_chat.data.save)
        return True, None

    # ------------------------------------------------------------- listing
    def all(self):
        """every chat in the channel's index, newest first (Chat.get_all)"""
        return self.core_chat.get_all()
