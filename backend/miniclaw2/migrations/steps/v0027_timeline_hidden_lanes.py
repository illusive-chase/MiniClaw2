from __future__ import annotations

from ..sdk import Migration, MigrationContext


def upgrade(context: MigrationContext) -> None:
    # `hidden_lanes` is an optional field on the watch list, so an existing
    # timeline.json already parses: the model defaults it to empty, which
    # reads as "every direction is shown" — exactly what a v26 file meant.
    # Nothing is rewritten here; raising the version only stops a still-v26
    # program from opening a store whose watch list may now carry the field.
    return


def verify(context: MigrationContext) -> None:
    from ...timeline import load_timeline

    if any(True for _ in context.paths("timeline.json")):
        load_timeline(context.root)


MIGRATION = Migration(
    source=26,
    target=27,
    scopes=("shared",),
    summary="时间线关注列表新增 hidden_lanes：被移除的方向可再恢复",
    contract="miniclaw2/store/v27:timeline-hidden-lanes-v1",
    upgrade=upgrade,
    verify=verify,
)
