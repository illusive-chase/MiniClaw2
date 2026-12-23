from __future__ import annotations

from ..sdk import Migration, MigrationContext


def upgrade(context: MigrationContext) -> None:
    # Plans and per-project timeline metadata start absent and are created on
    # first write. Legacy schedule entries are left where they are: they stop
    # being read, but the files stay valid so an existing store keeps
    # validating and syncing.
    return


def verify(context: MigrationContext) -> None:
    from ...timeline import load_meta_file, load_plan_file

    for relative in context.paths("timeline/plans/*.json"):
        load_plan_file(context.path(relative))
    for relative in context.paths("timeline/meta/*.json"):
        load_meta_file(context.path(relative))


MIGRATION = Migration(
    source=27,
    target=28,
    scopes=("shared",),
    summary="时间线改为 Plan 存储：新增 timeline/plans 与 timeline/meta，旧 schedule 条目不再读取",
    contract="miniclaw2/store/v28:timeline-plans-v1",
    upgrade=upgrade,
    verify=verify,
)
