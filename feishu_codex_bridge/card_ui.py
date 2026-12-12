"""Bind Feishu cards to local targets and coalesce updates off the RPC reader."""

from __future__ import annotations

import asyncio
import logging
from datetime import tzinfo

from . import cards
from .feishu import FeishuClient, FeishuError, Message
from .progress import Progress
from .state import CardBinding, State, Target

LOG = logging.getLogger(__name__)
_ACTIVE = {"active", "waitingOnApproval", "waitingOnUserInput"}


def progress_binding(title: str, progress: Progress) -> CardBinding:
    active = progress.status in _ACTIVE
    turn_id = progress.turn_id if active else None
    return CardBinding("progress", (Target(progress.thread_id, title, turn_id, active),))


class CardUI:
    def __init__(self, feishu: FeishuClient, state: State, zone: tzinfo | None):
        self.feishu = feishu
        self.state = state
        self.zone = zone
        self.live: dict[str, LiveCard] = {}

    async def show(self, message: Message, binding: CardBinding, view: dict, *, update: bool = False) -> str:
        if update:
            message_id = message.message_id
            await self.feishu.patch_card(message_id, view)
        else:
            message_id = await self.feishu.send_card(
                message.chat_id, view, request_id=message.event_id or message.message_id, key_suffix=binding.kind,
            )
        self.state.save_card(message_id, message.sender_id, message.chat_id, binding)
        return message_id

    async def notice(self, message: Message, title: str, detail: str, *, error: bool = False) -> None:
        await self.feishu.patch_card(message.message_id, cards.notice_card(title, detail, error=error))

    async def status(self, message: Message, title: str, progress: Progress, *, update: bool = False) -> None:
        binding = progress_binding(title, progress)
        view = cards.progress_card(title, progress, self.zone, binding.revision)
        await self.show(message, binding, view, update=update)


class LiveCard:
    """One writer per acknowledgement. Keep at most one unsent snapshot."""

    def __init__(self, ui: CardUI, message: Message, title: str):
        self.ui = ui
        self.message = message
        self.title = title
        self.message_id = ""
        self.latest: Progress | None = None
        self._wake = asyncio.Event()
        self._force = False
        self._closed = False
        self._writer: asyncio.Task[None] | None = None

    async def open(self) -> None:
        # A submitted form is already a bot-owned message. Replace it in place.
        view = cards.progress_card(self.title, Progress("", None, "starting"), self.ui.zone, "")
        if self.message.event_id:
            self.message_id = self.message.message_id
            await self.ui.feishu.patch_card(self.message_id, view)
        else:
            self.message_id = await self.ui.feishu.send_card(
                self.message.chat_id, view, request_id=self.message.message_id, key_suffix="accepted",
            )
        self.ui.live[self.message_id] = self
        self._writer = asyncio.create_task(self._run())

    def publish(self, progress: Progress) -> None:
        self.latest = progress
        self._wake.set()

    def refresh(self) -> None:
        self._force = True
        self._wake.set()

    async def close(self, reason: str, *, cancel: bool = False) -> None:
        try:
            if self._writer is None:
                if self.message.event_id and not cancel:
                    # A steer consumes its form without starting a new turn.
                    await self.ui.notice(self.message, self.title, reason)
                return
            self._closed = True
            self._wake.set()
            if cancel:
                self._writer.cancel()
            await self._writer
            if self.latest is None:
                await self.ui.feishu.patch_card(self.message_id, cards.notice_card(self.title, reason))
        except FeishuError:
            LOG.warning("Could not replace the starting card.")
        finally:
            self.ui.live.pop(self.message_id, None)

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        sent: Progress | None = None
        binding: CardBinding | None = None
        last_write = 0.0
        while True:
            await self._wake.wait()
            self._wake.clear()
            current = self.latest
            if current is None or (current == sent and not self._force):
                if self._closed:
                    return
                continue

            # Status changes (including completion) and user refreshes take
            # priority over the throttle for noisy tool activity.
            if not self._closed and not self._force and sent and current.status == sent.status:
                interval = 1 if (sent.plan, sent.commentary) != (current.plan, current.commentary) else 10
                delay = last_write + interval - loop.time()
                if delay > 0:
                    try:
                        await asyncio.wait_for(self._wake.wait(), delay)
                    except asyncio.TimeoutError:
                        self._wake.set()
                    continue

            if self._force:
                binding = None  # A manual refresh issues fresh action buttons.
            self._force = False
            next_binding = progress_binding(self.title, current)
            if binding is None or binding.targets != next_binding.targets:
                binding = next_binding
            view = cards.progress_card(self.title, current, self.ui.zone, binding.revision)
            for attempt in range(2):
                try:
                    await self.ui.feishu.patch_card(self.message_id, view)
                except FeishuError:
                    if attempt:
                        LOG.warning("Could not update the progress card. The turn is unaffected.")
                    elif current == self.latest:
                        await asyncio.sleep(0.25)
                        if current == self.latest:
                            continue
                else:
                    self.ui.state.save_card(self.message_id, self.message.sender_id, self.message.chat_id, binding)
                break
            last_write = loop.time()
            sent = current
            if self._closed and current == self.latest:
                return
