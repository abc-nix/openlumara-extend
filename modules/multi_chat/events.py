"""multi_chat — live feed for the panel (adapted from delegate's EventBus).

Core has no module -> browser push channel: the webui websocket handler has no
default branch and extensions cannot subscribe to it. So the panel polls
`/api/ext/multi_chat/state?since=<seq>` and this bus answers with what it has not
delivered yet, plus the live feed of every running session.

Two things are built here rather than in the browser:

  * the ring of events with one monotonic cursor across all sessions, so a panel
    needs a single `seq`;
  * the BLOCKS of each running session (thinking / text / tool / note), folded
    server-side by `emit()`. A panel opened mid-run, refreshed, or switched to
    another chat then gets the whole feed from one poll instead of only the part
    that arrived after it started looking.

Once a session finishes, its stored history is the canonical record (the panel
reloads the turns), so losing old events from the ring is harmless.
"""

import time
from collections import deque

MAX_EVENTS = 2000

# the panel polls this every 300 ms while it is open, so each block keeps only
# the tail of its text (the interesting end of a stream) - the full length still
# travels as `chars`, so the panel can say that it was cut.
BLOCK_TEXT_LIMIT = 8000
BLOCK_PHRASE_LIMIT = 90
MAX_BLOCKS = 400

PANEL_ARGS_LIMIT = 400
PANEL_TEXT_LIMIT = 1500


def _tail(text, limit):
    value = "" if text is None else str(text)
    if limit <= 0 or len(value) <= limit:
        return value
    return value[-limit:]


def _phrase(text, limit=BLOCK_PHRASE_LIMIT):
    """the last non-empty line of a thinking block, tail-capped at a word edge"""
    for line in reversed(str(text or "").splitlines()):
        line = line.strip()
        if not line:
            continue
        if len(line) <= limit:
            return line

        tail = line[-(limit - 1):]
        space = tail.find(" ")
        if space != -1 and len(tail) - space > 12:
            tail = tail[space + 1:]
        return "…" + tail
    return ""


def _step(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _pretty_tool(name):
    """`browser_evaluate` -> `Browser: evaluate` (the chat's chip style)"""
    head, _, rest = str(name or "").partition("_")
    if not rest:
        return str(name or "tool")
    return f"{head[:1].upper() + head[1:]}: {rest.replace('_', ' ')}"


def _arg_field(raw, field):
    """a top-level string field of an argument blob, via regex: the event's args
    are already truncated, so json.loads could fail on a long call."""
    import re
    match = re.search(r'"%s"\s*:\s*"([^"]+)"' % re.escape(field), str(raw or ""))
    return match.group(1) if match else ""


def _tool_label(name, args):
    """display label for one call, unwrapping core's meta tools so a session's
    rows read like the chat's chips instead of `tools_call({...})`"""
    name = str(name or "")
    raw = str(args or "")

    if name == "tools_call":
        target = _arg_field(raw, "name")
        return _pretty_tool(target) if target else "tools_call"
    if name == "tools_load":
        return "Load tools"
    return _pretty_tool(name)


class BlockBuilder:
    """one session's live feed, folded from the events as they are emitted.

    thinking  reasoning of one assistant message; collapses to a dot when the
              message moves on
    text      the model's spoken text; never collapses
    tool      one round's calls (one row per call); collapses when all answered
    note      a pushed/steering line
    """

    THINKING, TEXT, TOOL, NOTE = "thinking", "text", "tool", "note"

    def __init__(self, text_limit=BLOCK_TEXT_LIMIT, max_blocks=MAX_BLOCKS,
                 phrase_limit=BLOCK_PHRASE_LIMIT):
        self._text_limit = max(1, int(text_limit))
        self._max_blocks = max(1, int(max_blocks))
        self._phrase_limit = max(1, int(phrase_limit))
        self._blocks = []
        self._next_id = 1
        self._dropped = 0
        self._thinking = None
        self._text = None
        self._tool = None

    # ------------------------------------------------------------- building
    def _open(self, kind, step=0):
        block = {
            "id": self._next_id,
            "kind": kind,
            "step": _step(step),
            "state": "streaming",
            "text": "",
            "chars": 0,
            "truncated": False,
        }
        if kind == self.TOOL:
            block["calls"] = []
        elif kind == self.THINKING:
            block["phrase"] = ""

        self._next_id += 1
        self._blocks.append(block)
        self._trim()
        return block

    def _trim(self):
        while len(self._blocks) > self._max_blocks:
            dropped = self._blocks.pop(0)
            self._dropped += 1
            for name in ("_thinking", "_text", "_tool"):
                if getattr(self, name) is dropped:
                    setattr(self, name, None)

    def _close(self, block):
        if block is None:
            return
        block["state"] = "done" if block["kind"] == self.TEXT else "collapsed"

    def _append(self, block, chunk):
        text = "" if chunk is None else str(chunk)
        if not text:
            return

        block["chars"] += len(text)
        merged = block["text"] + text
        if len(merged) > self._text_limit:
            merged = merged[-self._text_limit:]
            block["truncated"] = True
        block["text"] = merged

        if block["kind"] == self.THINKING:
            block["phrase"] = _phrase(block["text"], self._phrase_limit)

    def _retire_tool(self, step):
        """a tool block ends once the run moved to a later step (covers a round
        that never answered: Stop, an error)"""
        if self._tool is not None and self._tool["step"] < _step(step):
            self._close(self._tool)
            self._tool = None

    @staticmethod
    def _all_done(block):
        calls = block.get("calls") or []
        return bool(calls) and all(call.get("done") for call in calls)

    def _find_call(self, call_id):
        for block in reversed(self._blocks):
            if block["kind"] != self.TOOL:
                continue
            for call in reversed(block.get("calls") or []):
                if not call.get("done") and (not call_id or call["call_id"] == call_id):
                    return block, call
        return None, None

    # ---------------------------------------------------------------- events
    def apply(self, event):
        kind = event.get("kind")
        step = _step(event.get("step"))

        if kind == "reasoning":
            if self._text is not None:
                self._close(self._text)
                self._text = None
            self._retire_tool(step)

            if self._thinking is None or self._thinking["step"] != step:
                self._close(self._thinking)
                self._thinking = self._open(self.THINKING, step)
            self._append(self._thinking, event.get("text"))
            return

        if kind == "content":
            if self._thinking is not None:
                self._close(self._thinking)
                self._thinking = None
            self._retire_tool(step)

            if self._text is None or self._text["step"] != step:
                self._close(self._text)
                self._text = self._open(self.TEXT, step)
            self._append(self._text, event.get("text"))
            return

        if kind == "tool_call":
            if self._thinking is not None:
                self._close(self._thinking)
                self._thinking = None
            self._retire_tool(step)

            if self._tool is None:
                self._tool = self._open(self.TOOL, step)

            raw_name = str(event.get("name") or "")
            raw_args = _tail(event.get("args"), self._text_limit)
            self._tool["calls"].append({
                "call_id": str(event.get("call_id") or ""),
                "name": raw_name,
                "label": _tool_label(raw_name, raw_args),
                "args": raw_args,
                "result": "",
                "done": False,
            })
            return

        if kind == "tool_result":
            block, call = self._find_call(str(event.get("call_id") or ""))
            if call is None:
                return
            call["result"] = _tail(event.get("text"), self._text_limit)
            call["done"] = True
            if self._all_done(block):
                self._close(block)
                if self._tool is block:
                    self._tool = None
            return

        if kind == "run_note":
            block = self._open(self.NOTE, 0)
            self._append(block, event.get("text"))
            block["state"] = "done"
            return

    # ------------------------------------------------------------ reading it
    def steps(self):
        return len({block["step"] for block in self._blocks if block["step"] > 0})

    def running_step(self):
        live = [
            block["step"]
            for block in (self._thinking, self._text, self._tool)
            if block is not None and block["state"] == "streaming"
        ]
        return max(live) if live else 0

    def export(self):
        blocks = []
        for block in self._blocks:
            copy = dict(block)
            if "calls" in copy:
                copy["calls"] = [dict(call) for call in block["calls"]]
            blocks.append(copy)

        steps = self.steps()
        running = self.running_step()
        return {
            "blocks": blocks,
            "steps": steps,
            "steps_done": steps - 1 if running else steps,
            "step": running,
            "dropped": self._dropped,
        }


class EventBus:
    def __init__(self, cap=MAX_EVENTS):
        self._seq = 0
        self._events = deque(maxlen=cap)
        self.running = {}          # chat_id -> run state (feed included)

    # ---------------------------------------------------------------- jobs
    def start(self, chat_id, model="", rounds=0):
        self.running[chat_id] = {
            "chat_id": chat_id,
            "model": model,
            "rounds": rounds,
            "started": int(time.time()),
            "progress": "",        # prefill / model-load line, while nothing streams
            "feed": BlockBuilder(),
        }
        self.emit(chat_id, "run_start", model=model, rounds=rounds)

    def stop(self, chat_id, error=None, stopped=False):
        """end a run: `stopped` is a user stop (not a failure), `error` a failure"""
        self.running.pop(chat_id, None)

        if stopped:
            self.emit(chat_id, "run_stopped")
        elif error:
            self.emit(chat_id, "run_error", text=str(error))
        else:
            self.emit(chat_id, "run_end")

    def set_rounds(self, chat_id, rounds):
        job = self.running.get(chat_id)
        if job is not None:
            job["rounds"] = rounds

    def running_ids(self):
        return list(self.running.keys())

    def running_list(self):
        jobs = []
        for job in self.running.values():
            entry = {
                key: job[key]
                for key in ("chat_id", "model", "rounds", "started", "progress")
            }
            feed = job.get("feed")
            if feed is not None:
                entry.update(feed.export())
            jobs.append(entry)
        return jobs

    # -------------------------------------------------------------- events
    def emit(self, chat_id, kind, **payload):
        self._seq += 1
        event = {
            "seq": self._seq,
            "chat_id": chat_id,
            "kind": kind,
            "ts": int(time.time()),
        }
        event.update(payload)
        self._events.append(event)

        job = self.running.get(chat_id)
        if job is not None:
            if kind == "progress":
                # prefill / model-load: one line that replaces itself, not a block
                job["progress"] = str(payload.get("text") or "")[:160]
            elif kind in ("content", "reasoning", "tool_call", "tool_result"):
                job["progress"] = ""      # something is streaming now

            feed = job.get("feed")
            if feed is not None:
                feed.apply(event)
        return event

    def since(self, cursor):
        """(events newer than the cursor, current seq)"""
        try:
            cursor = max(0, int(cursor or 0))
        except (TypeError, ValueError):
            cursor = 0
        return [event for event in self._events if event["seq"] > cursor], self._seq
