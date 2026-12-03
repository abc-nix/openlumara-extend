"""multi_chat — one session turn, on one chat, through core's own machinery.

Shape (same as core's channel turn, only the target chat differs):

    user message  ->  chat history (the same file the chat window shows)
    request       ->  Context.get() built FROM that history
    tool rounds   ->  tc_manager.process(request) with no explicit context, so
                      core's own `raw_add` path appends to `proxy.context.chat`,
                      i.e. this chat's history — auto-compaction, token
                      accounting and steering all land on this session's proxy
                      instead of the chat window's context
    final message ->  this chat's history

Deliberately NOT re-implemented here: core's `Messages.add` semantics (the
OwnedHistory / core-Messages split in store.py decides who writes), the tool
loop (core's), the prompt builders (core's, bound to a ChatView).

Limits that belong to core, not to this file:
  * `API.cancel_request` is a single global flag: a Stop pressed in the chat
    window also ends a session, and vice versa. `stop()` cancels the session's
    own task, which is the only per-chat stop available.
  * a session runs on the model the chat window is on: core's follow-up request
    for a tool round carries no model argument (`core/toolcalls.py:313`), so a
    second model would leak into the window's requests.
"""

import asyncio
import json
import time

import core

from .session import SessionChannel
from .store import repair_history

PANEL_ARGS_LIMIT = 400
PANEL_TEXT_LIMIT = 1500


class SessionBusy(Exception):
    """the chat is already being driven (by a session or by the chat window)"""


class SessionCancelled(Exception):
    """Stop was pressed for this session"""


def _short(text, limit=PANEL_TEXT_LIMIT):
    value = "" if text is None else str(text)
    return value if len(value) <= limit else value[:limit] + " …"


def _unwrap_call(name, raw_args):
    """(display name, display args): most calls arrive as `tools_call` with the
    real tool inside the arguments, which would make every row read
    `tools_call({...})`. The stored messages keep the raw call; only the live
    feed uses this form."""
    name = str(name or "")
    if name != "tools_call":
        return name, raw_args

    try:
        payload = json.loads(raw_args or "{}")
    except (TypeError, ValueError):
        return name, raw_args
    if not isinstance(payload, dict):
        return name, raw_args

    target = payload.get("name")
    if not isinstance(target, str) or not target:
        return name, raw_args

    params = payload.get("params")
    if isinstance(params, str):
        return target, params
    return target, json.dumps(params if isinstance(params, dict) else {}, ensure_ascii=False)


class ChatRunner:
    def __init__(self, module, store, bus):
        self.module = module
        self.store = store
        self.bus = bus
        self.runs = {}              # chat_id -> asyncio.Task
        self.sessions = {}          # chat_id -> live SessionChannel (for steering)
        self._announced = set()     # call ids already sent to the panel (per run)

    # ------------------------------------------------------------------- config
    def _max_rounds(self):
        try:
            return max(1, int(self.module.config.get("max_rounds", 40) or 40))
        except (TypeError, ValueError):
            return 40

    def _model(self):
        try:
            return self.module.manager.API.get_model() or ""
        except Exception:
            return ""

    def _tools(self):
        try:
            return self.store.channel.tool_loader.active_tools
        except Exception:
            return self.module.manager.tools

    # --------------------------------------------------------------- lifecycle
    def session_for(self, chat_id):
        """the live SessionChannel of a run, or None"""
        return self.sessions.get(chat_id)

    def is_running(self, chat_id):
        task = self.runs.get(chat_id)
        return task is not None and not task.done()

    def start(self, chat_id, prompt):
        """start a turn; returns the asyncio task (already stored by chat id)."""
        task = asyncio.create_task(self.run(chat_id, prompt))
        self.runs[chat_id] = task

        def _forget(_task, chat_id=chat_id):
            if self.runs.get(chat_id) is _task:
                self.runs.pop(chat_id, None)

        task.add_done_callback(_forget)
        return task

    async def stop(self, chat_id):
        task = self.runs.get(chat_id)
        if task is None or task.done():
            return False

        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
        return True

    async def stop_all(self):
        for chat_id in list(self.runs):
            await self.stop(chat_id)

    # ------------------------------------------------------------------- emits
    def _emit_calls(self, chat_id, round_no, tool_calls):
        for call in tool_calls or []:
            function = call.get("function") or {}
            call_id = call.get("id", "")

            if call_id:
                if call_id in self._announced:
                    continue
                self._announced.add(call_id)

            name, args = _unwrap_call(
                function.get("name", ""), function.get("arguments", "")
            )
            self.bus.emit(
                chat_id, "tool_call",
                round=round_no, step=round_no, call_id=call_id,
                name=name, args=_short(args, PANEL_ARGS_LIMIT),
            )

    @staticmethod
    def _progress_label(content):
        """llama.cpp reports prefill as a dict ({processed, total, cache}).

        A raw repr reads like a bug in the panel, so it becomes "prefilling
        1200/14723 tokens" — anything unrecognised keeps its own text.
        """
        if isinstance(content, dict):
            processed = content.get("processed")
            total = content.get("total")
            if isinstance(processed, int) and isinstance(total, int) and total > 0:
                return f"prefilling {processed}/{total} tokens"
            return "prefilling…"

        text = str(content or "").strip()
        return text or "prefilling…"

    async def _repair_history(self, view):
        """make the stored history a valid prompt before a new turn starts.

        A turn that was cut mid tool-round leaves an assistant message whose calls
        were never answered — the API rejects a prompt like that. The trailing
        round is truncated away (core's `Messages.delete_from` when core owns the
        chat, our own `truncate_at` otherwise); what it produced is still on disk
        up to that point, and the note below tells the user it happened.
        """
        stored = view.messages
        messages = list(await stored.get())

        kept, dropped = repair_history(messages)
        if not dropped:
            return 0

        removed = len(messages) - len(kept)
        if hasattr(stored, "delete_from"):
            await stored.delete_from(len(kept))
        else:
            await stored.truncate_at(len(kept))

        self.module._debug(
            f"chat {view.chat_id}: dropped {removed} message(s) of an unfinished tool round"
        )
        return removed

    async def _store_partial(self, view, content, reasoning):
        """store what has been streamed so far as an assistant message.

        A step's text only reaches the history when the round ends, so a turn
        that is cut mid-step (Stop, a cancel raised from the chat window, an API
        error) has nothing in the chat yet — which is exactly why a stopped reply
        looked like its tokens had been purged. Core's own channel turn stores the
        partial message on cancel; this mirrors it, reasoning included.

        Returns the stored message, or None when there is nothing to store.
        """
        text = "".join(content or [])
        think = "".join(reasoning or [])

        if not text and not think:
            return None

        message = {"role": "assistant", "content": text}
        if think:
            message["reasoning_content"] = think

        try:
            await view.messages.add(message)
        except Exception as e:
            self.module.log(
                "multi_chat",
                f"could not store the partial message: {core.detail_error(e)}",
            )
            return None
        return message

    async def _sync_window(self, chat_id):
        """make the chat window re-read its view when a session wrote to the
        chat that window has open — the panel and the window then agree at once
        instead of on the window's next unrelated reload."""
        channel = self.store.channel
        manager = getattr(channel, "websocket_manager", None)
        if manager is None or not self.store.is_loaded(chat_id):
            return
        try:
            await manager.broadcast({"type": "sync"})
        except Exception as e:
            self.module.log("multi_chat", f"could not sync the chat window: {core.detail_error(e)}")

    # --------------------------------------------------------------------- run
    async def run(self, chat_id, prompt):
        store, bus, module = self.store, self.bus, self.module
        api = module.manager.API

        prompt = (prompt or "").strip()
        if not prompt:
            raise ValueError("prompt must not be blank")

        if store.view(chat_id) is None:
            raise ValueError("no such chat")

        # ---- chat locking: one writer per chat, whichever surface
        if store.busy_here(chat_id):
            raise SessionBusy("a session is already running in that chat")

        if store.busy_in_window(chat_id):
            raise SessionBusy("that chat is mid-turn in the chat window")

        lock = store.lock(chat_id)
        try:
            await asyncio.wait_for(lock.acquire(), timeout=2)
        except asyncio.TimeoutError:
            raise SessionBusy("that chat is already being driven")

        run_id = f"{chat_id}:{int(time.time() * 1000)}"
        store.claim(chat_id, run_id, preview=prompt)

        session = None
        started = time.monotonic()
        rounds = 0
        final_message = None
        answer = ""
        started_run = False

        # owned by run(), not by the stream block: a cancel can land anywhere, and
        # whatever was accumulated up to that point has to be stored instead of
        # vanishing with the exception (see _store_partial)
        content, reasoning = [], []
        finished = False

        try:
            session = SessionChannel(module, store, chat_id, bus)
            self.sessions[chat_id] = session      # the steer route reaches it here
            view = session.view
            ctx = session.context
            tc = session.tc_manager

            if view.refresh() is None:
                raise ValueError("that chat was deleted")

            model = self._model()
            self._announced = set()

            # a cut round must not be sent to the model as an invalid prompt
            dropped_messages = await self._repair_history(view)

            # the user message goes into the chat's own history, exactly as a
            # typed message would; `agentic_loop_start` is this message's index
            before = len(await view.messages.get())
            await view.messages.add({"role": "user", "content": prompt})
            session.agentic_loop_start = before

            bus.start(chat_id, model=model, rounds=0)
            started_run = True

            if dropped_messages:
                bus.emit(
                    chat_id, "run_note",
                    text=(f"dropped {dropped_messages} message(s) of an unfinished tool "
                          f"round so this turn starts from a valid history"),
                )

            await self._sync_window(chat_id)

            max_rounds = self._max_rounds()

            # compact this chat when it is over its threshold, exactly like the
            # chat window does when a user message is added. ctx.compress() writes
            # the cutoff marker + summary into THIS chat's history through the
            # session proxy, so both surfaces continue from the same point.
            try:
                if await ctx.is_over_threshold():
                    module._debug(f"chat {chat_id}: over threshold, compacting before the turn")
                    await ctx.compress()
            except Exception as e:
                module.log(
                    "multi_chat",
                    f"could not compact {chat_id}: {core.detail_error(e)}",
                )

            while True:   # one round; another pass only when a steering message arrived
                context = await ctx.get(system_prompt=True, end_prompt=True)
                if context is None:
                    raise RuntimeError(
                        "the system prompt alone does not fit this model's context window"
                    )

                content.clear()
                reasoning.clear()
                finished = False

                # core's `_request` copies every extra kwarg straight into the
                # payload, so an empty model would overwrite it with null
                kwargs = {"model": model} if model else {}
                stream = api.send_stream(context, tools=self._tools(), **kwargs)
                try:
                    async for token in stream:
                        if api.cancel_request:
                            raise SessionCancelled("stopped before the response finished")

                        token_type = token.get("type")

                        if token_type == "content":
                            chunk = token.get("content") or ""
                            content.append(chunk)
                            bus.emit(chat_id, "content", text=chunk, step=rounds + 1)
                        elif token_type == "reasoning":
                            chunk = token.get("content") or ""
                            reasoning.append(chunk)
                            bus.emit(chat_id, "reasoning", text=chunk, step=rounds + 1)
                        elif token_type == "prompt_progress":
                            bus.emit(chat_id, "progress",
                                     text=self._progress_label(token.get("content")))
                        elif token_type == "model_load_progress":
                            bus.emit(chat_id, "progress",
                                     text=str(token.get("content") or "loading the model…"))
                        elif token_type == "error":
                            raise RuntimeError(str(token.get("content") or "the API returned an error"))
                        elif token_type == "token_usage":
                            usage = token.get("content")
                            if token.get("source") == "API" and isinstance(usage, int) and usage > 0:
                                await ctx.record_api_usage(usage)
                            if isinstance(usage, int) and usage > 0:
                                # the panel's context pill follows the same numbers
                                bus.emit(chat_id, "token_usage", value=usage,
                                         source=token.get("source"))
                        elif token_type == "tool_calls":
                            rounds += 1
                            bus.set_rounds(chat_id, rounds)
                            if rounds > max_rounds:
                                raise RuntimeError(f"this session hit its round cap ({max_rounds})")

                            request = await tc._build_recursive_request(token, content, reasoning)
                            self._emit_calls(chat_id, rounds, request.get("tool_calls"))
                            content, reasoning = [], []

                            # context=None on purpose: core then appends the rounds'
                            # messages to proxy.context.chat -> this chat's history,
                            # and runs compaction/token accounting on this session
                            sub_stream = tc.process(request)
                            try:
                                async for sub_token in sub_stream:
                                    sub_type = sub_token.get("type")

                                    if sub_type == "final":
                                        message = sub_token.get("content")
                                        if message:
                                            await view.messages.add(message)
                                            final_message = message
                                            answer = message.get("content") or ""
                                            finished = True
                                            bus.emit(chat_id, "message_stored")
                                    elif sub_type == "tool_calls":
                                        rounds += 1
                                        bus.set_rounds(chat_id, rounds)
                                        if rounds > max_rounds:
                                            raise RuntimeError(
                                                f"this session hit its round cap ({max_rounds})"
                                            )
                                        repaired = await tc._repair_toolcall_token(sub_token)
                                        self._emit_calls(chat_id, rounds, repaired.get("tool_calls"))
                                    elif sub_type == "tool":
                                        bus.emit(
                                            chat_id, "tool_result",
                                            step=rounds,
                                            call_id=sub_token.get("tool_call_id", ""),
                                            text=_short(sub_token.get("content")),
                                        )
                                    elif sub_type == "content":
                                        bus.emit(chat_id, "content", text=sub_token.get("content") or "", step=rounds)
                                    elif sub_type == "reasoning":
                                        bus.emit(chat_id, "reasoning", text=sub_token.get("content") or "", step=rounds)
                                    elif sub_type == "queue_flushed":
                                        bus.emit(chat_id, "run_note",
                                                 text="steering message delivered")
                                    elif sub_type == "error":
                                        raise RuntimeError(
                                            str(sub_token.get("content") or "the API returned an error")
                                        )
                            finally:
                                close = getattr(sub_stream, "aclose", None)
                                if close is not None:
                                    try:
                                        await close()
                                    except Exception:
                                        pass

                            # core's process() runs the whole rest of the chain, so the
                            # outer stream has nothing left to say
                            break
                finally:
                    close = getattr(stream, "aclose", None)
                    if close is not None:
                        try:
                            await close()
                        except Exception:
                            pass

                # a plain answer: store it in the chat's history like core does
                # a steering message queued while this round ran must be answered
                # rather than dropped: core's own continuation loop does the same
                if not finished:
                    message = await self._store_partial(view, content, reasoning)
                    if message is not None:
                        final_message = message
                        answer = message.get("content") or ""

                if session.queued_message is not None:
                    flushed = await session.drain_queued_message()
                    if flushed:
                        bus.emit(chat_id, "run_note", text="steering message delivered")
                        answer = ""
                        final_message = None
                        continue

                if not answer.strip() and final_message is None:
                    raise RuntimeError("the session finished without a response")

                break       # round done and nothing queued: the turn is over

            bus.stop(chat_id)
            await self._sync_window(chat_id)
            module._debug(
                f"run {chat_id}: done in {time.monotonic() - started:.2f}s "
                f"({rounds} rounds, {len(answer)} chars)"
            )
            return answer

        except asyncio.CancelledError:
            # Stop, or the calling task was cancelled.
            #
            # The streamed text of the step in flight is NOT in the history yet
            # (it is only stored when the round ends), so it is written here —
            # core's own channel turn does the same on cancel, and without it a
            # stopped reply looks like it was never said. `bus.stop` is sync and
            # sits in a finally so the run cannot be left "running" forever even
            # if this coroutine is cancelled again during the write.
            if started_run:
                try:
                    if session is not None and not finished:
                        await self._store_partial(session.view, content, reasoning)
                finally:
                    bus.stop(chat_id, stopped=True)
                    try:
                        await self._sync_window(chat_id)
                    except asyncio.CancelledError:
                        pass
            module._debug(f"run {chat_id}: CANCELLED after {time.monotonic() - started:.2f}s")
            raise

        except SessionCancelled as error:
            # the model stream ended because cancel_request was set (a Stop in
            # any surface): a stop, not a failure — keep what was said, and do
            # not write an "Error:" message into the chat
            if started_run:
                try:
                    if session is not None and not finished:
                        await self._store_partial(session.view, content, reasoning)
                finally:
                    bus.stop(chat_id, stopped=True)
                    try:
                        await self._sync_window(chat_id)
                    except asyncio.CancelledError:
                        pass
            module._debug(f"run {chat_id}: {error}")
            raise

        except SessionBusy:
            if started_run:
                bus.stop(chat_id, error="could not start")
            raise

        except Exception as error:
            module.log(
                "multi_chat",
                f"run {chat_id}: FAILED after {time.monotonic() - started:.2f}s "
                f"({type(error).__name__}: {error})",
            )
            if started_run:
                bus.stop(chat_id, error=str(error))

            # keep what the model already said, THEN the error, so a cut reply is
            # not replaced by the error line alone (core's channel does the same)
            try:
                if session is not None and session.view.get("id"):
                    if not finished:
                        await self._store_partial(session.view, content, reasoning)
                    await session.view.messages.add({
                        "role": "assistant",
                        "content": f"Error: {core.detail_error(error)}",
                    })
            except Exception:
                pass
            raise

        finally:
            self.sessions.pop(chat_id, None)
            store.release(chat_id, run_id)
            if lock.locked():
                lock.release()
