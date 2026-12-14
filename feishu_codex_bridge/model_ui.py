"""Edit defaults in Feishu without writing Codex configuration or starting a turn."""

from dataclasses import replace
from pathlib import Path

from . import cards
from .card_ui import CardUI
from .codex import CodexClient, CodexError
from .feishu import CardAction, FeishuError, Message, card_fits
from .models import ModelCatalog, NewSettings, SANDBOX_LABELS
from .state import CardBinding, State

_CHANGED = "新会话设置已变化，请重新发送 /model 查看最新设置。"
_UNAVAILABLE = "已保存的模型或思考强度不再可用，请发送 /model 重新选择。"


class ModelUI:
    def __init__(self, state: State, codex: CodexClient, cwd: Path):
        self.state = state
        self.codex = codex
        self.cwd = cwd
        # Keep unsent form text out of SQLite, including card bindings.
        self._drafts: dict[str, str] = {}

    async def _current(self, message: Message) -> tuple[ModelCatalog, NewSettings, int]:
        catalog = await self.codex.model_catalog(self.cwd)
        saved, version = self.state.new_settings(message.sender_id, message.chat_id)
        return catalog, saved or catalog.defaults, version

    async def validate(self, settings: NewSettings) -> None:
        if not (await self.codex.model_catalog(self.cwd)).supports(settings):
            raise CodexError(_UNAVAILABLE)

    async def open(self, message: Message, ui: CardUI | None, *, new: bool = False) -> None:
        catalog, current, version = await self._current(message)
        if ui is None:
            details = catalog.describe(current) if catalog.supports(current) else "已保存的设置不可用"
            raise CodexError(f"新会话设置 · {details}。修改设置需要启用飞书卡片回调。")
        if new:
            await self._new_form(ui, message, catalog, current, version)
        else:
            try:
                await self._editor(ui, message, catalog, current, version)
            except FeishuError as error:
                raise CodexError("设置卡片发送未确认，当前设置未更改。请稍后重新发送 /model。") from error

    async def _new_form(
        self, ui: CardUI, message: Message, catalog: ModelCatalog, current: NewSettings, version: int,
        *, update: bool = False, draft: str = "", title: str = "新会话",
    ) -> None:
        if not catalog.supports(current):
            raise CodexError(_UNAVAILABLE)
        form = CardBinding("form", selection=current, settings_version=version)
        view = cards.prompt_card(title, form.revision, new=True, profile=catalog.describe(current), draft=draft)
        await ui.show(message, form, view, update=update)
        if update:
            self._drafts.pop(message.message_id, None)

    async def _editor(
        self, ui: CardUI, message: Message, catalog: ModelCatalog, selected: NewSettings, version: int,
        *, update: bool = False, editing_new: bool = False, resetting: bool = False,
    ) -> None:
        warning = ""
        if not catalog.supports(selected):
            # Let the user repair a removed model without broadening permissions.
            sandbox = selected.sandbox if selected.sandbox in SANDBOX_LABELS else "read-only"
            selected = replace(catalog.defaults, sandbox=sandbox)
            warning = "原设置已不可用，请选择新的配置并保存。"
        card = CardBinding("new_model" if editing_new else "model", selection=selected,
                           settings_version=version, resetting=resetting)
        view = cards.model_card(catalog.options, selected, card.revision, editing_new=editing_new,
                                resetting=resetting, warning=warning)
        if not card_fits(view):
            raise CodexError("模型设置卡片过大，未更改当前设置。")
        await ui.show(message, card, view, update=update)

    async def action(
        self, ui: CardUI, message: Message, card: CardBinding, event: CardAction,
    ) -> NewSettings | None:
        """Only a confirmed new-chat form can return settings for launching a job."""
        try:
            return await self._handle(ui, message, card, event)
        except (CodexError, FeishuError) as error:
            # A standalone dropdown changes locally before the card patch.
            # Never allow the previous model to be saved after a failed refresh.
            if event.action == "pick_model" and card.kind in ("model", "new_model"):
                if self.state.card(message.message_id, message.sender_id, message.chat_id) == card:
                    self.state.save_card(message.message_id, message.sender_id, message.chat_id,
                                         replace(card, selection=None))
                raise CodexError("模型切换未确认，未更改设置。请重新打开 /model。") from error
            raise

    async def _handle(
        self, ui: CardUI, message: Message, card: CardBinding, event: CardAction,
    ) -> NewSettings | None:
        action = event.action
        key = message.message_id
        if action == "cancel" and card.kind != "new_model":
            self.state.forget_card(key)
            await ui.notice(message, "已取消", "没有执行任何操作。")
            return None

        catalog, current, version = await self._current(message)
        # Catalog reads can yield to another action. Check the binding again
        # before consuming the form or writing a new revision.
        if self.state.card(key, message.sender_id, message.chat_id) != card:
            raise CodexError("卡片已更新，请使用最新的按钮。")

        if card.kind == "form":
            if action == "edit_model":
                await self._editor(ui, message, catalog, current, version, update=True, editing_new=True)
                if len(self._drafts) >= 64:
                    self._drafts.pop(next(iter(self._drafts)))
                self._drafts[key] = event.prompt
            elif action == "submit":
                if not 0 < len(event.prompt.strip()) <= 1000:
                    raise CodexError("请先填写任务内容，最多 1000 字。")
                if card.settings_version != version or card.selection != current:
                    await self._new_form(ui, message, catalog, current, version, update=True, draft=event.prompt,
                                         title="设置已变化，请核对后重新发送")
                elif not catalog.supports(current):
                    raise CodexError(_UNAVAILABLE)
                else:
                    self.state.forget_card(key)
                    return current
            return None

        editing_new = card.kind == "new_model"
        draft = self._drafts.get(key, "")
        draft_notice = "" if key in self._drafts else "草稿已过期，请重新填写任务"
        if action == "cancel":
            await self._new_form(ui, message, catalog, current, version, update=True, draft=draft,
                                 title=draft_notice or "新会话")
            return None
        if card.settings_version != version or card.selection is None:
            raise CodexError(_CHANGED)
        selected = card.selection
        if action == "pick_model":
            option = catalog.find(event.fields.get("model", ""))
            if not option:
                raise CodexError("模型不可用，请重新打开 /model。")
            effort = selected.effort if selected.effort in option.efforts else option.default_effort
            selected = replace(selected, model=option.model, effort=effort)
            await self._editor(ui, message, catalog, selected, version, update=True, editing_new=editing_new)
        elif action == "reset_model":
            await self._editor(ui, message, catalog, catalog.defaults, version,
                               update=True, editing_new=editing_new, resetting=True)
        elif action == "save_model":
            if set(event.fields) != {"effort", "sandbox"}:
                raise CodexError("请完整选择思考强度和权限。")
            chosen = NewSettings(selected.model, event.fields["effort"], event.fields["sandbox"])
            if not catalog.supports(chosen):
                raise CodexError("模型、思考强度或权限无效，请重新选择。")
            if card.resetting and selected != catalog.defaults:
                raise CodexError("Codex 默认值已变化，请重新点「恢复默认」核对。")
            saved = None if card.resetting and chosen == catalog.defaults else chosen
            if not self.state.save_new_settings(message.sender_id, message.chat_id, saved, version):
                raise CodexError(_CHANGED)
            title = "已恢复默认设置" if saved is None else "已保存新会话设置"
            detail = catalog.describe(chosen)
            try:
                if editing_new:
                    if draft_notice:
                        title += " · " + draft_notice
                    await self._new_form(ui, message, catalog, chosen, version + 1, update=True, draft=draft, title=title)
                else:
                    self.state.forget_card(key)
                    await ui.notice(message, title, f"{detail}\n仅用于之后在飞书新建的会话。")
            except FeishuError as error:
                raise CodexError(f"{title} · {detail}。卡片未能更新，请重新打开。") from error
        return None
