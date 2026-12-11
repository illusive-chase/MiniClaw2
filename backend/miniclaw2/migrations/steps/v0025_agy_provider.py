from __future__ import annotations

from ..sdk import Migration, MigrationContext


# Keep the upgrade deterministic across hosts and independent of later edits
# to the starter catalog. Existing user presets and defaults take precedence.
AGY_PRESETS = (
    {
        "id": "agy-gemini-4-neon-high",
        "label": "Gemini 4 Neon (High)",
        "provider": "agy",
        "model": "gemini-4-neon-high",
        "description": "Antigravity CLI preset for Gemini 4 Neon with high reasoning.",
        "model_provider": None,
        "service_tier": None,
        "reasoning_effort": None,
        "status": "active",
    },
    {
        "id": "agy-gemini-4-neon-xhigh",
        "label": "Gemini 4 Neon (XHigh)",
        "provider": "agy",
        "model": "gemini-4-neon-xhigh",
        "description": "Antigravity CLI preset for Gemini 4 Neon with xhigh reasoning.",
        "model_provider": None,
        "service_tier": None,
        "reasoning_effort": None,
        "status": "active",
    },
)


def upgrade(context: MigrationContext) -> None:
    for relative in context.paths("config.json"):
        config = context.read(relative)
        presets = config["model_presets"]
        existing = {preset["id"] for preset in presets}
        missing = [dict(preset) for preset in AGY_PRESETS if preset["id"] not in existing]
        if not missing:
            continue
        presets.extend(missing)
        context.replace(relative, config)


def verify(context: MigrationContext) -> None:
    from ...global_config import GlobalConfig

    for relative in context.paths("config.json"):
        GlobalConfig.model_validate(context.read(relative))


MIGRATION = Migration(
    source=24,
    target=25,
    scopes=("shared",),
    summary="支持 agy provider，并为已有模型目录补入 Gemini 4 Neon 预设",
    contract="miniclaw2/store/v25:agy-provider-v1",
    upgrade=upgrade,
    verify=verify,
)
