# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""subs bot: a video without subtitles -> Whisper -> site cues (task 850).

The cutting rules (``cues``) live with the bot, not under ``svc/``: a bot
may not import a sibling minion (REQ-ARC-001), and bot-specific logic
lives with its bot (BLUEPRINT 6).
"""
