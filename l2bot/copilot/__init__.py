"""The co-pilot layer: the bot grinds, anything unusual stops it and hands over to a human.

Modules (framework-agnostic, wired together by `layer.CopilotLayer`):

  events          EventBus (pub/sub), BotController (the pause switch), AnomalyDetector
                  (teleport / GM visible / GM whisper / player nearby / death / unknown mob)
  alerts          fan-out to the browser panel (SSE queues) + Telegram, rate-limited per kind
  chat_responder  whispers: the human gets N seconds to answer from the panel, then Claude
                  writes ONE line of text and Python decides whether/when to send it
  humanize        log-normal delays, walk-target offsets, weighted target choice, session rhythm
                  (breaks, micro-pauses), `Paranoia` profiles
  session_log     append-only JSONL of everything the bot does (audited by tools/audit.py)
  profile         per-server settings (`servers/<name>.yaml`) + a tiny .env loader
  layer           CopilotLayer: owns all of the above and is the ONE object the brain and the
                  web server talk to

Nothing in here touches the game directly. Every game read comes from the shared frame the
brain already polls, and the only game write is a whisper, sent through the frame's existing
Say2 command by the brain thread (never by the LLM, never by a web request thread).
"""
