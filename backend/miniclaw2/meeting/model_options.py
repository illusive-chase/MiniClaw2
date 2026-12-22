"""Meeting brain model catalog: predefined providers with their model presets.

The global configuration's model presets are the single source of truth for
which ``(provider, model)`` pairs exist. This module reshapes them for the
meeting UI: providers in a fixed display order, each carrying its active
presets. ``model_preset_id`` stays the wire/storage key; the provider is
derived from it, so an existing config keeps working unchanged.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from ..model_catalog import default_model_preset_id, list_model_presets

PROVIDER_ORDER: tuple[str, ...] = ("claude", "tclaude", "codex", "agy")
PROVIDER_LABELS: dict[str, str] = {
    "claude": "Claude Code",
    "tclaude": "TClaude",
    "codex": "Codex",
    "agy": "Antigravity",
}


class MeetingModelOption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preset_id: str
    label: str
    model: str
    description: str = ""


class MeetingProviderOption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str
    label: str
    models: list[MeetingModelOption] = Field(default_factory=list)


class MeetingModelCatalog(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_model_preset_id: str = ""
    providers: list[MeetingProviderOption] = Field(default_factory=list)


def meeting_model_catalog(
    *, store_root: Path | None = None
) -> MeetingModelCatalog:
    """Group active model presets by their predefined provider."""
    grouped: dict[str, list[MeetingModelOption]] = {}
    for preset in list_model_presets(store_root=store_root):
        if preset.status != "active":
            continue
        grouped.setdefault(preset.provider, []).append(
            MeetingModelOption(
                preset_id=preset.id,
                label=preset.label,
                model=preset.model,
                description=preset.description,
            )
        )
    ordered = [
        provider
        for provider in PROVIDER_ORDER
        if provider in grouped
    ]
    ordered.extend(
        sorted(provider for provider in grouped if provider not in PROVIDER_ORDER)
    )
    return MeetingModelCatalog(
        default_model_preset_id=default_model_preset_id(store_root=store_root),
        providers=[
            MeetingProviderOption(
                provider=provider,
                label=PROVIDER_LABELS.get(provider, provider),
                models=grouped[provider],
            )
            for provider in ordered
        ],
    )
