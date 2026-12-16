from __future__ import annotations

from ..sdk import Migration, MigrationContext


def upgrade(context: MigrationContext) -> None:
    # Both new records start absent: the watch list is seeded on first read,
    # and schedule entries exist only once a user writes one. Creating either
    # here would make the shared chain depend on runtime state, while sync
    # normalizes remote and ancestor snapshots with this same step.
    return


def verify(context: MigrationContext) -> None:
    from ...timeline import load_entry_file, load_timeline

    if any(True for _ in context.paths("timeline.json")):
        load_timeline(context.root)
    for relative in context.paths("schedule/*.json"):
        load_entry_file(context.path(relative))


MIGRATION = Migration(
    source=25,
    target=26,
    scopes=("shared",),
    summary="新增多项目时间线：关注列表 timeline.json 与日程条目 schedule/<id>.json",
    contract="miniclaw2/store/v26:timeline-schedule-v1",
    upgrade=upgrade,
    verify=verify,
)
