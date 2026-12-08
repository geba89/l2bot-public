"""chat_responder.py -- whispers: human first, Claude as fallback.

Flow for every incoming whisper (non-GM; GM whispers pause the bot via events.py and are never
answered automatically):
  1. publish 'chat_pending' -> the panel shows the message with a reply box (and Telegram gets it).
  2. wait up to `handover_wait_s` for a human answer (POST /chat/answer).
  3. no answer -> ask Claude for ONE line, wait a human-shaped delay, hand the text to the
     sender callback.

The model only ever produces text. Python decides whether and when to send it, so a "jailbreak"
whisper can at worst produce a silly line, never a game action. The Anthropic SDK is imported
lazily: without it (or without ANTHROPIC_API_KEY) the human path still works and the automatic
reply is simply off.
"""
from __future__ import annotations

import logging
import random
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field

log = logging.getLogger("l2bot.copilot.chat")

DEFAULT_MODEL = "claude-haiku-4-5-20251001"
MAX_LINE = 100                # the client's own limit on one chat line (queue_say truncates at 100)

SYSTEM_PROMPT = """You are an auto-reply for {owner}, a Lineage 2 player who is away from the keyboard.
Reply in the same language the other player uses (Polish or English).
One short casual line, no emoji, no exclamation marks. Sound like a tired adult, not a chatbot.
Typical situations: someone asks for a party, asks where an item came from, says hi, asks
if you're there. Say you're busy / will be back in a bit. You cannot trade, party or move right now.
If directly asked whether you are a bot, deflect casually ("just afk for a moment") -- do not
explain what you are. Never share account details, passwords, location or anything technical.
Never write more than one line and never more than 90 characters.{extra}"""


@dataclass
class PendingWhisper:
    id: int
    sender: str
    text: str
    deadline: float
    _event: threading.Event = field(default_factory=threading.Event, repr=False)
    human_answer: str | None = None


class ChatResponder:
    def __init__(self, bus, send_whisper, log_fn, *, model: str = DEFAULT_MODEL, enabled: bool = True,
                 handover_wait_s: float = 25.0, reply_delay_ms: float = 6000.0,
                 max_per_min: int = 6, per_sender_cooldown_s: float = 20.0,
                 owner_name: str | None = None, extra_prompt: str = "",
                 is_gm=None, client=None, sleep=time.sleep):
        """
        send_whisper(name, text) -- hands the line to whoever really sends it (the brain thread).
        log_fn(event, **fields)  -- SessionLog.log.
        model                    -- Haiku is plenty for one-liners; 'claude-sonnet-5' if you want sharper.
        is_gm(name) -> bool      -- senders matching it are never answered automatically.
        client                   -- an Anthropic-like client (tests inject a fake); None = create lazily.
        """
        self.bus = bus
        self.send = send_whisper
        self.log = log_fn
        self.model = model
        self.enabled = enabled
        self.handover_wait_s = handover_wait_s
        self.reply_delay_ms = reply_delay_ms
        self.max_per_min = max_per_min
        self.per_sender_cooldown_s = per_sender_cooldown_s
        self.owner_name = owner_name
        self.extra_prompt = extra_prompt
        self.is_gm = is_gm or (lambda name: False)
        self._client = client
        self._client_error: str | None = None
        self._sleep = sleep
        self.history = defaultdict(lambda: deque(maxlen=6))
        self.pending: dict[int, PendingWhisper] = {}
        self._next_id = 1
        self._last_reply: dict[str, float] = {}
        self._minute: deque = deque()
        self._lock = threading.Lock()
        self.replies = {"human": 0, "claude": 0, "skipped": 0}
        bus.subscribe("whisper", self.on_whisper)

    # -- entry point ----------------------------------------------------------

    def on_whisper(self, ev):
        sender, text = ev.data.get("sender") or "", ev.data.get("text") or ""
        self.log("whisper_in", sender=sender, text=text)
        if not sender or self.is_gm(sender):
            return                                   # the detector paused the bot; a human answers
        with self._lock:
            self.history[sender].append({"role": "user", "content": text})
            p = PendingWhisper(self._next_id, sender, text, time.time() + self.handover_wait_s)
            self._next_id += 1
            self.pending[p.id] = p
        self.bus.publish("chat_pending", id=p.id, sender=sender, text=text, deadline=p.deadline)
        # Don't block the bot loop / the frame pump.
        threading.Thread(target=self._resolve, args=(p,), daemon=True, name=f"whisper-{p.id}").start()

    def human_answer(self, whisper_id: int, text: str) -> bool:
        """Called by the API when the human types a reply in the panel."""
        p = self.pending.get(int(whisper_id))
        if not p:
            return False
        p.human_answer = (text or "").strip()
        p._event.set()
        return True

    def pending_list(self) -> list:
        now = time.time()
        with self._lock:
            return [{"id": p.id, "sender": p.sender, "text": p.text,
                     "left": max(0, int(p.deadline - now))} for p in self.pending.values()]

    # -- internals ------------------------------------------------------------

    def _resolve(self, p: PendingWhisper) -> None:
        try:
            got_human = p._event.wait(self.handover_wait_s)
            if got_human and p.human_answer:
                self._send(p.sender, p.human_answer, source="human")
            elif got_human:
                self.replies["skipped"] += 1         # an empty answer = "don't reply"
                self.log("whisper_skip", to=p.sender, why="human chose not to reply")
            elif self.enabled and self._allowed(p.sender):
                reply = self._ask_claude(p.sender)
                if reply:
                    # human-shaped pause: you were mid-fight, then typed
                    self._sleep(random.lognormvariate(0, 0.4) * self.reply_delay_ms / 1000)
                    self._send(p.sender, reply, source="claude")
            else:
                self.replies["skipped"] += 1
        finally:
            with self._lock:
                self.pending.pop(p.id, None)

    def _allowed(self, sender: str) -> bool:
        now = time.time()
        while self._minute and now - self._minute[0] > 60:
            self._minute.popleft()
        if len(self._minute) >= self.max_per_min:
            return False
        return now - self._last_reply.get(sender, 0) > self.per_sender_cooldown_s

    def reset_client(self) -> None:
        """Forget the client and any earlier failure so the next reply builds a fresh one -- called
        when the API key is set or removed from the console."""
        self._client = None
        self._client_error = None

    def _get_client(self):
        if self._client is not None:
            return self._client
        if self._client_error:
            return None
        try:
            from anthropic import Anthropic                 # pip install anthropic
            self._client = Anthropic()                      # ANTHROPIC_API_KEY from env / .env
        except Exception as e:                              # noqa: BLE001
            self._client_error = str(e)
            log.warning("automatic whisper replies OFF: %s", e)
            self.log("claude_error", error=str(e))
        return self._client

    def _system_prompt(self) -> str:
        extra = ("\n" + self.extra_prompt.strip()) if self.extra_prompt else ""
        return SYSTEM_PROMPT.format(owner=self.owner_name or "the player", extra=extra)

    def _ask_claude(self, sender: str) -> str | None:
        client = self._get_client()
        if client is None:
            return None
        try:
            resp = client.messages.create(
                model=self.model,
                max_tokens=60,                              # hard length cap, whatever the prompt says
                system=self._system_prompt(),
                messages=list(self.history[sender]),
            )
            text = "".join(getattr(c, "text", "") for c in resp.content).strip()
            line = text.splitlines()[0].strip() if text else ""
            line = line.strip('"').replace("\t", " ")
            return line[:MAX_LINE] if line else None          # one line, always
        except Exception as e:                              # noqa: BLE001
            log.warning("claude reply failed: %s", e)
            self.log("claude_error", error=str(e))
            return None

    def _send(self, to: str, text: str, *, source: str) -> None:
        text = text[:MAX_LINE]
        with self._lock:
            self.history[to].append({"role": "assistant", "content": text})
            self._last_reply[to] = time.time()
            self._minute.append(time.time())
            self.replies[source] = self.replies.get(source, 0) + 1
        self.send(to, text)
        self.log("whisper_out", to=to, text=text, source=source)
        self.bus.publish("whisper_out", to=to, text=text, source=source)
