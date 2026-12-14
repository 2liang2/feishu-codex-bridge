"""New-chat defaults and the model choices supplied by Codex."""

from dataclasses import dataclass

SANDBOX_LABELS = {
    "read-only": "只读",
    "workspace-write": "工作区可写",
    "danger-full-access": "完全访问",
}


@dataclass(frozen=True)
class ModelOption:
    model: str
    name: str
    efforts: tuple[str, ...]
    default_effort: str


@dataclass(frozen=True)
class NewSettings:
    model: str
    effort: str
    sandbox: str


@dataclass(frozen=True)
class ModelCatalog:
    options: tuple[ModelOption, ...]
    defaults: NewSettings

    def find(self, model: str) -> ModelOption | None:
        return next((option for option in self.options if option.model == model), None)

    def supports(self, settings: NewSettings) -> bool:
        option = self.find(settings.model)
        return bool(option and settings.effort in option.efforts and settings.sandbox in SANDBOX_LABELS)

    def describe(self, settings: NewSettings) -> str:
        option = self.find(settings.model)
        name = option.name if option else settings.model
        return f"{name} · {settings.effort.capitalize()} · {SANDBOX_LABELS[settings.sandbox]}"
