"""multi_chat — an alternative chat surface for the normal webui chats.

The webui channel drives exactly one chat: one `Context`, one loaded chat, one
stream slot. This module adds a SECOND PATH to the same store, so several chats
can be worked on at once (and switch while one is streaming) without touching
core:

  * chats are the channel's own chats — the index and the
    `data/chats/<channel>/history/<id>.json` files. Nothing is copied, nothing
    is migrated: open a chat here, then open the SAME chat in the chat window and
    you see the same conversation, because it is the same file.
  * a turn runs through core's own machinery (API client, tool-call manager,
    prompt builders), bound to a per-session channel proxy so core's side
    effects land on this chat instead of the chat the window has open
    (see session.py).
  * ONE LIVE OWNER PER HISTORY FILE, resolved at every read/write (see store.py),
    so a session and the chat window can never clobber each other's messages.

What this is NOT: a replacement for the webui channel, and not multi-chat inside
the chat window. The sidebar keeps behaving exactly as before; the window still
cancels its turn when you switch chats. This panel is the alternative path.

Known limits (core-level, cannot be fixed from a module):
  * Stop is global: `API.cancel_request` is one flag, so a Stop pressed in the
    window also ends a running session (and vice versa). `/stop` cancels the
    session's own task, which is the only per-chat stop available.
  * sessions run on the chat's current model: core's follow-up request for a tool
    round carries no model argument (`core/toolcalls.py:313`).
  * tools that call `self.channel.push()` report into the chat window, because
    `module.channel` is one global pointer.
  * the panel polls `/api/ext/multi_chat/state` (core has no module -> browser
    push channel).

The AI has no tools from this module: it is a UI surface, not something the
model should drive.
"""

import time

import core

import channels.webui.api as webui
import channels.webui.chat_ops as chat_ops
import channels.webui.chat_listing as chat_listing

from .store import ChatStore, last_message_with_role
from .session import SessionChannel
from .events import EventBus
from .runner import ChatRunner, SessionBusy, SessionCancelled


class MultiChat(core.module.Module):
    """A panel that drives several of the webui channel's own chats at once."""

    category = "core"

    settings = {
        "enable_webui_extension": {
            "default": True,
            "description": "Show the multi-chat button in the chat header and the panel it opens.",
        },
        "target_channel": {
            "default": "webui",
            "description": "Which channel's chats this panel drives. Its index and history files are used directly, so these are the same chats that channel's window shows.",
        },
        "max_rounds": {
            "type": "number",
            "default": 40,
            "description": "Tool rounds a single session turn may use before it is aborted.",
        },
        "max_parallel": {
            "type": "number",
            "default": 3,
            "min": 1,
            "max": 10,
            "description": "How many sessions may run at the same time. All of them use the chat's current model, since core's tool rounds re-request without a model argument.",
        },
        "hidden_prompt_modules": {
            "default": "token_threshold",
            "description": "Comma-separated module names whose prompt hooks are skipped for sessions. Default token_threshold: it reports the token use of the chat the WINDOW has open, so a session used to carry a warning about a different chat (the panel has its own context pill instead).",
        },
        "lock_chain": {
            "default": False,
            "description": "Keep the agentic chain collapsed in the panel: its header stops expanding, so reasoning and tool calls stay hidden. The core setting (enable_chain_expansion) is not readable from an extension template, hence this own switch.",
        },
        "verbose_logs": {
            "default": False,
            "description": "Log session diagnostics: start/stop timings, rounds, and the ownership changes the store makes.",
        },
    }

    # ------------------------------------------------------------- lifecycle
    async def on_ready(self):
        self.store = ChatStore(self)
        self.bus = EventBus()
        self.runner = ChatRunner(self, self.store, self.bus)

        # make sure a chat the window has open is never written by us
        self.store.drop_stale()

    async def on_shutdown(self):
        # a module reload must not leave a session writing into a dead store
        await self.runner.stop_all()

    # ----------------------------------------------------------------- helpers
    def _debug(self, message):
        if self.config.get("verbose_logs", False):
            self.log("multi_chat", message)

    def _max_parallel(self):
        try:
            return max(1, min(10, int(self.config.get("max_parallel", 3) or 3)))
        except (TypeError, ValueError):
            return 3

    def _channel(self):
        """the channel we drive, or None when it is not loaded"""
        channel = self.store.channel
        if channel is None or getattr(channel, "context", None) is None:
            return None
        return channel

    def _loaded_id(self):
        channel = self._channel()
        if channel is None or channel.context.chat.current is None:
            return None
        try:
            return str(channel.context.chat.get("id"))
        except Exception:
            return None

    def _pending_prompts(self):
        """the prompts the framework is waiting on (on_confirm / on_ask / wizard).

        Core renders those inside #chat-window, which this panel covers — so they
        would be invisible, and with several sessions running they pile up in a
        single browser slot (core's client keeps one `pendingConfirm`, so the
        second prompt silently orphans the first future). The server keeps them
        all, so the panel lists them from here.
        """
        channel = self._channel()
        manager = getattr(channel, "websocket_manager", None)
        if manager is None:
            return []

        prompts = []
        for prompt_id, ask in list(getattr(manager, "pending_asks", {}).items() or []):
            event = ask.get("event") or {}
            future = ask.get("future")
            if future is not None and future.done():
                continue

            prompts.append({
                "id": str(prompt_id),
                "kind": event.get("type") or "ask",
                "text": event.get("question") or event.get("prompt") or event.get("title") or "",
                "options": list(event.get("options") or []),
                "multiple_choice": bool(event.get("multiple_choice", False)),
            })
        return prompts

    async def _context_size(self, chat_id):
        """token use of one chat, the way the chat window builds its pill.

        Context.get_size() needs a Context bound to that chat, which is exactly
        what a SessionChannel is — reused while a run is live, otherwise built
        for this one call. It is never called from the poll (a full context build
        + token count), only when a chat is opened and when a run ends.
        """
        session = self.runner.session_for(chat_id)
        if session is None:
            session = SessionChannel(self, self.store, chat_id, self.bus)

        size = await session.context.get_size()

        tokens = int(size.get("total_tokens") or 0)
        budget = int(size.get("max_context") or 0)

        # the window the model actually advertises, when it says — the configured
        # budget (api.max_context) is often far smaller, so a chat can read 600%
        # of the budget while it is nowhere near the model's real capacity
        window = 0
        try:
            window = int(await session.context.channel.manager.API.get_model_context_length() or 0)
        except Exception:
            window = 0

        return {
            "tokens": tokens,
            "max": budget,
            "window": window,
            "percent": int(size.get("percent_full") or 0),
            "percent_window": int(round(tokens / window * 100)) if window else 0,
            "over_budget": bool(budget and tokens > budget),
            "compactions": int(size.get("compaction_count") or 0),
            "messages": int(size.get("message_count") or 0),
            "api_measured": bool(size.get("api_measured")),
        }

    def _precheck(self, chat_id):
        """why a session may not start in that chat right now, or None"""
        if self.store.view(chat_id) is None:
            return "no such chat"

        if self.store.busy_here(chat_id):
            return "a session is already running in that chat"

        if self.store.busy_in_window(chat_id):
            return "that chat is mid-turn in the chat window"

        if len(self.runner.runs) >= self._max_parallel():
            return f"all {self._max_parallel()} session slots are in use — wait for one to finish"

        return None

    # ------------------------------------------------------------------ routes
    @webui.route("sessions")
    async def _route_sessions(self, body=None, query=None):
        """the channel's chats, day-grouped like the sidebar, plus what is running.

        `tz_offset` is the browser's minutes-behind-UTC, so the groups match the
        sidebar's local days.
        """
        # cheap and important: a chat opened in the window since the last poll is
        # owned by core now, and we must drop our instance of its history file
        dropped = self.store.drop_stale()
        if dropped:
            self._debug(f"released {dropped} history file(s) now owned by the chat window")

        channel = self._channel()
        if channel is None:
            return self.result("the target channel is not loaded", success=False)

        try:
            tz_offset = int((query or {}).get("tz_offset") or 0)
        except (TypeError, ValueError):
            tz_offset = 0

        grouped = {}
        newest = {}
        for chat in chat_listing.chats_for_category(channel, None, None):
            updated = chat.get("updated", "") or ""
            key = chat_listing.group_key(updated, tz_offset)
            day = chat_listing.local_day(updated, tz_offset)
            grouped.setdefault(key, []).append(chat_listing.project_chat(chat))
            if day > newest.get(key, ""):
                newest[key] = day

        groups = [
            {
                "key": key,
                "label": chat_listing.day_label_from_key(key, tz_offset),
                "chats": chats,
            }
            for key, chats in grouped.items()
        ]
        groups.sort(key=lambda entry: newest.get(entry["key"], ""), reverse=True)

        return {
            "groups": groups,
            "total": sum(len(group["chats"]) for group in groups),
            "running": self.bus.running_ids(),
            "busy": list(self.store.claims),
            "loaded": self._loaded_id(),
            "model": self.runner._model(),
            "max_parallel": self._max_parallel(),
        }

    @webui.route("models")
    async def _route_models(self, body=None, query=None):
        """the models the inference server advertises, plus the current one.

        Every session runs on the single model core points at (its tool rounds
        re-request with no model argument), so this is a panel-wide choice, not a
        per-chat one.
        """
        try:
            available = await self._models_cached()
        except Exception as e:
            self._debug(f"model listing failed: {core.detail_error(e)}")
            available = []

        return {
            "current": self.runner._model(),
            "models": available,
            "running": len(self.runner.runs),
        }

    async def _models_cached(self):
        """list_models() hits the API, so keep the answer for a minute"""
        now = time.time()
        cached = getattr(self, "_models_cache", None)
        if cached and now - cached[0] < 60:
            return cached[1]

        models = await self.manager.API.list_models()
        self._models_cache = (now, models)
        return models

    @webui.route("set-model", method="POST")
    async def _route_set_model(self, body=None, query=None):
        """switch the model core points at (saved, like the chat header's switcher).

        Refused while more than one session runs: a session's tool rounds
        re-request with whatever model core currently points at, so swapping it
        mid-flight would silently move the other run.
        """
        name = str((body or {}).get("name") or "").strip()
        if not name:
            return self.result("name is required", success=False)

        if len(self.runner.runs) > 0:
            return self.result(
                "a session is running: stop it before switching the model",
                success=False,
            )

        self.manager.API.set_model(name)
        self._debug(f"model switched to {name}")
        return {"current": self.runner._model()}

    @webui.route("state")
    async def _route_state(self, body=None, query=None):
        """live events since a cursor, plus the feed of every running session.

        One monotonic cursor spans all sessions as well as each session's blocks,
        so a panel opened mid-run gets the whole feed from one poll.
        """
        self.store.drop_stale()

        events, seq = self.bus.since((query or {}).get("since"))
        return {
            "seq": seq,
            "events": events,
            "running": self.bus.running_list(),
            "busy": list(self.store.claims),
            "loaded": self._loaded_id(),
            "pending_prompts": self._pending_prompts(),
        }

    @webui.route("answer", method="POST")
    async def _route_answer(self, body=None, query=None):
        """answer a prompt the framework is waiting on.

        A tool that asks for confirmation (e.g. `host_shell_exec` -> on_confirm)
        blocks the session until the future resolves. Core's dialog for that lives
        inside #chat-window, which this surface covers, so the panel renders the
        prompt itself and answers it through core's own pending_asks entry — the
        same thing the websocket handler does for an `ask_answer` message.
        """
        data = body or {}
        prompt_id = str(data.get("id") or "").strip()
        answer = data.get("answer")

        if not prompt_id:
            return self.result("id is required", success=False)

        manager = getattr(self._channel(), "websocket_manager", None)
        ask = (getattr(manager, "pending_asks", {}) or {}).get(prompt_id) if manager else None
        if ask is None:
            return self.result("that prompt is no longer waiting", success=False)

        future = ask.get("future")
        if future is None or future.done():
            return self.result("that prompt was already answered", success=False)

        # core's on_confirm compares against "yes"; on_ask takes the answer as-is
        future.set_result(answer if answer is not None else "")
        self._debug(f"answered prompt {prompt_id}")
        return {"id": prompt_id, "answered": True}

    @webui.route("chat")
    async def _route_chat(self, body=None, query=None):
        """one chat's transcript, grouped exactly like the chat window groups it,
        plus whether it is running here or open in the window."""
        chat_id = str((query or {}).get("id") or "").strip()
        if not chat_id:
            return self.result("id is required", success=False)

        view = self.store.view(chat_id)
        if view is None:
            return self.result("no such chat", success=False)

        # one page of turns, newest first-of-page exclusive on `before` — the
        # same windowing the chat window does: a long chat must not ship (or
        # mount) thousands of turns at once
        try:
            limit = int((query or {}).get("limit") or 25)
        except (TypeError, ValueError):
            limit = 25
        limit = max(1, min(limit, 200))

        try:
            before = int((query or {}).get("before"))
        except (TypeError, ValueError):
            before = None

        channel = self._channel()
        try:
            history = [dict(message) for message in await view.messages.get()]
        except Exception as e:
            return self.result(f"could not read that chat: {core.detail_error(e)}", success=False)

        all_turns = await channel.turncollector.group_history(history) if channel else []
        total = len(all_turns)

        end = total if before is None else max(0, min(before, total))
        start = max(0, end - limit)
        page = all_turns[start:end]

        try:
            context_info = await self._context_size(chat_id)
        except Exception as e:
            self._debug(f"context size for {chat_id} failed: {core.detail_error(e)}")
            context_info = None

        entry = view.get()
        return {
            "chat": chat_listing.project_chat(entry or {}),
            "chat_id": chat_id,
            "context": context_info,
            "turns": page,
            "turn_page": {"start": start, "total": total, "has_more": start > 0},
            "messages": len(history),
            "running": chat_id in self.store.claims,
            "loaded_in_window": self.store.is_loaded(chat_id),
            "token_usage": int((entry or {}).get("token_usage") or 0),
            "feed": next(
                (job for job in self.bus.running_list() if job["chat_id"] == chat_id),
                None,
            ),
        }

    @webui.route("new", method="POST")
    async def _route_new(self, body=None, query=None):
        """create a chat in the channel's normal history (so it appears in the
        sidebar and opens in the chat window like any other chat)"""
        data = body or {}
        title = (data.get("title") or "").strip()
        category = (data.get("category") or "general").strip() or "general"

        tags = []
        for tag in (data.get("tags") or []):
            tag = str(tag).lstrip("#").strip()
            if tag and tag not in tags and len(tags) < 8 and len(tag) <= 32:
                tags.append(tag)

        chat_id = await self.store.create(
            title=title[:120] or "New chat", category=category, tags=tags
        )
        self._debug(f"created chat {chat_id} in the shared history")
        return {"chat_id": chat_id, "category": category}

    @webui.route("send", method="POST")
    async def _route_send(self, body=None, query=None):
        """start a turn in a chat. Returns at once: the panel follows the run
        through /state."""
        data = body or {}
        chat_id = str(data.get("chat_id") or "").strip()
        text = (data.get("text") or "").strip()

        if not chat_id:
            return self.result("chat_id is required", success=False)
        if not text:
            return self.result("message must not be blank", success=False)

        refusal = self._precheck(chat_id)
        if refusal:
            return self.result(refusal, success=False)

        self._spawn(chat_id, text)
        return {"chat_id": chat_id, "started": True}

    @webui.route("steer", method="POST")
    async def _route_steer(self, body=None, query=None):
        """queue a message into a session that is already running.

        Core's steering, per session: the text is held until the run reaches a
        tool-round boundary — a user message may not sit between a tool call and
        its response — then injected into this chat's history and answered in the
        same turn (or answered as a continuation if the chain already ended).
        """
        data = body or {}
        chat_id = str(data.get("chat_id") or "").strip()
        text = (data.get("text") or "").strip()

        if not chat_id or not text:
            return self.result("chat_id and text are required", success=False)

        session = self.runner.session_for(chat_id)
        if session is None:
            return self.result("that chat is not running here — send instead", success=False)

        descriptor = await session.queue_steering_message(text)
        if descriptor is None:
            return self.result("nothing to queue", success=False)

        self._debug(f"steering queued for {chat_id}")
        return {"chat_id": chat_id, "queued": True, "content": descriptor.get("content")}

    @webui.route("stop", method="POST")
    async def _route_stop(self, body=None, query=None):
        """stop the session running in a chat (its own task, not the global
        cancel — pressing Stop in the chat window also ends sessions)."""
        chat_id = str((body or {}).get("chat_id") or "").strip()
        if not chat_id:
            return self.result("chat_id is required", success=False)

        stopped = await self.runner.stop(chat_id)
        if not stopped:
            return self.result("that chat is not running here", success=False)
        return {"chat_id": chat_id, "stopped": True}

    def _spawn(self, chat_id, text):
        """start a session turn; the route has already answered, so a failure is
        only visible in the log and in that session's feed (bus.stop emits it)"""
        task = self.runner.start(chat_id, text)

        def _report(finished, chat_id=chat_id):
            if finished.cancelled():
                return
            error = finished.exception()
            if error is not None:
                self.log("multi_chat", f"session {chat_id} failed: {error}")

        task.add_done_callback(_report)
        return task

    async def _sync_window(self, chat_id):
        """tell the chat window to re-read when it has this chat open"""
        manager = getattr(self._channel(), "websocket_manager", None)
        if manager is None or not self.store.is_loaded(chat_id):
            return
        try:
            await manager.broadcast({"type": "sync"})
        except Exception as e:
            self._debug(f"could not sync the window: {core.detail_error(e)}")

    def _mutation_refusal(self, chat_id):
        """why this chat's history must not be edited right now"""
        if self.store.busy_here(chat_id):
            return "a session is running in that chat — stop it first"
        if self.store.busy_in_window(chat_id):
            return "that chat is mid-turn in the chat window"
        return None

    async def _stored_messages(self, chat_id):
        """(view, its message owner, the message list) or (None, None, None)"""
        view = self.store.view(chat_id)
        if view is None:
            return None, None, None

        stored = view.messages
        try:
            messages = list(await stored.get())
        except Exception as e:
            self.log("multi_chat", f"could not read {chat_id}: {core.detail_error(e)}")
            return view, stored, None

        return view, stored, messages

    @webui.route("edit", method="POST")
    async def _route_edit(self, body=None, query=None):
        """replace a user message's text in this chat's history.

        Only user messages: an assistant message can carry tool_calls, and
        editing its text without the matching rounds would corrupt the transcript
        (the chat window allows it there; the API does not).
        """
        data = body or {}
        chat_id = str(data.get("chat_id") or "").strip()
        content = data.get("content")

        try:
            index = int(data.get("index"))
        except (TypeError, ValueError):
            return self.result("index is required", success=False)

        if not chat_id or not isinstance(content, str):
            return self.result("chat_id and content are required", success=False)

        refusal = self._mutation_refusal(chat_id)
        if refusal:
            return self.result(refusal, success=False)

        view, stored, messages = await self._stored_messages(chat_id)
        if view is None:
            return self.result("no such chat", success=False)
        if messages is None:
            return self.result("could not read that chat", success=False)
        if index < 0 or index >= len(messages):
            return self.result("no message at that index", success=False)
        if messages[index].get("role") != "user":
            return self.result("only user messages can be edited here", success=False)

        message = dict(messages[index])
        message["content"] = content
        await stored.edit(index, message)
        await self._sync_window(chat_id)
        return {"chat_id": chat_id, "index": index}

    @webui.route("delete-from", method="POST")
    async def _route_delete_from(self, body=None, query=None):
        """delete one message and everything after it (core's `delete_from`)"""
        data = body or {}
        chat_id = str(data.get("chat_id") or "").strip()

        try:
            index = int(data.get("index"))
        except (TypeError, ValueError):
            return self.result("index is required", success=False)

        refusal = self._mutation_refusal(chat_id)
        if refusal:
            return self.result(refusal, success=False)

        view, stored, messages = await self._stored_messages(chat_id)
        if view is None:
            return self.result("no such chat", success=False)
        if messages is None:
            return self.result("could not read that chat", success=False)
        if index < 0 or index >= len(messages):
            return self.result("no message at that index", success=False)

        if hasattr(stored, "delete_from"):
            await stored.delete_from(index)
        else:
            await stored.truncate_at(index)

        await self._sync_window(chat_id)
        return {"chat_id": chat_id, "deleted_from": index}

    @webui.route("regenerate", method="POST")
    async def _route_regenerate(self, body=None, query=None):
        """re-run the turn that produced a message: drop it (and everything after
        it) and send the same user message again — the chat window's regenerate,
        scoped to this chat."""
        data = body or {}
        chat_id = str(data.get("chat_id") or "").strip()

        try:
            index = int(data.get("index"))
        except (TypeError, ValueError):
            return self.result("index is required", success=False)

        refusal = self._mutation_refusal(chat_id) or self._precheck(chat_id)
        if refusal:
            return self.result(refusal, success=False)

        view, stored, messages = await self._stored_messages(chat_id)
        if view is None:
            return self.result("no such chat", success=False)
        if messages is None:
            return self.result("could not read that chat", success=False)

        user_index = last_message_with_role(messages, "user", cutoff_index=index)
        if user_index < 0:
            return self.result("no user message to regenerate from", success=False)

        content = messages[user_index].get("content")
        if not isinstance(content, str):
            return self.result(
                "that message carries attachments — regenerate it in the chat window",
                success=False,
            )

        if hasattr(stored, "delete_from"):
            await stored.delete_from(user_index)
        else:
            await stored.truncate_at(user_index)

        self._spawn(chat_id, content)
        return {"chat_id": chat_id, "started": True}

    @webui.route("focus-window", method="POST")
    async def _route_focus_window(self, body=None, query=None):
        """load a chat into the normal chat window and step out of the way.

        This is the hand-over point between the two surfaces: core switches to
        the chat (`op_chat_switch`), which makes its own `Messages` the owner of
        that history file, and the panel's surface is lowered by the client.
        """
        chat_id = str((body or {}).get("chat_id") or "").strip()
        if not chat_id:
            return self.result("chat_id is required", success=False)

        if self.store.view(chat_id) is None:
            return self.result("no such chat", success=False)

        if self.store.busy_in_window(chat_id):
            return self.result("that chat is mid-turn in the chat window", success=False)

        await chat_ops.op_chat_switch(self.store.channel, chat_id)

        # the file is core's now: let go of our instance before the next write
        self.store.drop_stale()
        return {"chat_id": chat_id}

    @webui.route("rename", method="POST")
    async def _route_rename(self, body=None, query=None):
        """rename a chat (writes the shared index, so the sidebar agrees)"""
        data = body or {}
        chat_id = str(data.get("chat_id") or "").strip()
        title = (data.get("title") or "").strip()

        if not chat_id or not title:
            return self.result("chat_id and title are required", success=False)

        if not await self.store.rename(chat_id, title):
            return self.result("no such chat", success=False)
        return {"chat_id": chat_id, "title": title[:120]}

    @webui.route("delete", method="POST")
    async def _route_delete(self, body=None, query=None):
        """delete a chat and its history file. Refused while it is the chat the
        window has open, or while a session is running in it."""
        chat_id = str((body or {}).get("chat_id") or "").strip()
        if not chat_id:
            return self.result("chat_id is required", success=False)

        ok, error = await self.store.remove(chat_id)
        if not ok:
            return self.result(error, success=False)
        return {"deleted": chat_id}
