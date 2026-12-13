from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from threading import Event, get_ident
from unittest.mock import patch

import pytest
from anyio import CancelScope
from fastapi.testclient import TestClient

import miniclaw2.sync as sync_module
import miniclaw2.migrations.sync_tree as sync_tree_module
from miniclaw2.app import create_app
from miniclaw2.domain import Node, NodeState, Project
from miniclaw2.global_config import load_global_config, save_global_config
from miniclaw2.registry import ProjectRegistry
from miniclaw2.store import Store
from miniclaw2.migrations.catalog import MINIMUM_VERSION, marker
from miniclaw2.migrations.errors import MigrationError
from miniclaw2.migrations.inventory import IGNORED_PATTERNS, scope_for
from miniclaw2.migrations.sync_tree import extract, merge_store_gitignore
from miniclaw2.sync import (
    SchemaConflictError,
    SyncError,
    bootstrap_store,
    ensure_store_gitignore,
)


LEGACY_MIGRATION_FILES = (
    ".migration.lock",
    "migrations/canonical-schema-v3.jsonl",
    "migrations/model-presets-v2.jsonl",
)


def _git(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("operation", ["query", "archive"])
def test_sync_tree_git_timeout_is_bounded_and_actionable(tmp_path: Path, operation: str) -> None:
    def timeout(command: list[str], **kwargs: object) -> None:
        assert kwargs["timeout"] == sync_tree_module.GIT_COMMAND_TIMEOUT_SECONDS
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    with patch.object(sync_tree_module.subprocess, "run", side_effect=timeout):
        with pytest.raises(MigrationError, match="120 秒") as error:
            if operation == "archive":
                extract(tmp_path, "HEAD", tmp_path / "snapshot")
            else:
                sync_tree_module.git(tmp_path, "merge-base", "HEAD", "origin/main")
    assert error.value.state == "schema_conflict"
    assert ("git archive HEAD" if operation == "archive" else "git merge-base HEAD origin/main") in str(error.value)


def test_sync_tree_git_timeout_override(tmp_path: Path) -> None:
    with patch.object(sync_tree_module.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "head\n", "")) as run:
        assert sync_tree_module.git(tmp_path, "rev-parse", "HEAD", timeout=7.0) == "head"
    assert run.call_args.kwargs["timeout"] == 7.0


def test_store_gitignore_is_canonical_regardless_of_upgrade_order(tmp_path: Path) -> None:
    stepwise, fresh = tmp_path / "stepwise", tmp_path / "fresh"
    for root in (stepwise, fresh):
        root.mkdir()
    # One host gained the newest patterns across two upgrades, appending each
    # time; the other received them all at once.
    newest = ["/codex_env.local.json", "/.sync-local/", "/daemon/"]
    older = [pattern for pattern in IGNORED_PATTERNS if pattern not in newest]
    (stepwise / ".gitignore").write_text(
        "\n".join([*older, "/.sync-local/", "/daemon/", "/codex_env.local.json", "", "private/"]) + "\n",
        encoding="utf-8",
    )
    (fresh / ".gitignore").write_text("private/\n", encoding="utf-8")

    ensure_store_gitignore(stepwise)
    ensure_store_gitignore(fresh)

    content = (stepwise / ".gitignore").read_text(encoding="utf-8")
    assert content == (fresh / ".gitignore").read_text(encoding="utf-8")
    assert content.splitlines() == [*IGNORED_PATTERNS, "private/"]


def test_store_gitignore_merges_as_a_line_set(tmp_path: Path) -> None:
    base, local, remote = (tmp_path / name for name in ("base", "local", "remote"))
    for root, lines in (
        (base, ["machine.json", "old/", "shared/"]),
        (local, ["machine.json", "shared/", "/daemon/", "/.sync-local/", "local-only/"]),
        (remote, ["machine.json", "old/", "shared/", "/.sync-local/", "/daemon/", "remote-only/"]),
    ):
        root.mkdir()
        (root / ".gitignore").write_text("\n".join(lines) + "\n", encoding="utf-8")

    merge_store_gitignore(base, local, remote)

    merged = (local / ".gitignore").read_text(encoding="utf-8")
    assert merged == (remote / ".gitignore").read_text(encoding="utf-8")
    # ``old/`` was removed locally; additions from either side survive.
    assert merged.splitlines() == [
        "machine.json", "/.sync-local/", "/daemon/", "shared/", "local-only/", "remote-only/",
    ]


@pytest.mark.parametrize("relative", LEGACY_MIGRATION_FILES)
def test_legacy_migration_files_are_not_managed_context(relative: str) -> None:
    assert scope_for(Path(relative)) is None
    assert scope_for(Path(relative), external=True) is None
    assert scope_for(Path("contextspace") / relative) == "shared"


@pytest.mark.parametrize("relative,symbolic_link", [
    ("machine.json", False),
    (".migration-local/state.json", False),
    ("projects/project/hosts/host/local.json", False),
    ("migrations/unknown.jsonl", False),
    (".migration.lock.bak", False),
    (".migration.lock/nested.json", False),
    *[(relative, True) for relative in LEGACY_MIGRATION_FILES],
])
def test_sync_extract_still_rejects_private_unknown_and_linked_files(
    tmp_path: Path, relative: str, symbolic_link: bool,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    _git("init", cwd=source)
    candidate = source / relative
    candidate.parent.mkdir(parents=True, exist_ok=True)
    if symbolic_link:
        candidate.symlink_to("missing-target")
    else:
        candidate.write_text("{}\n", encoding="utf-8")
    _git("add", "-A", cwd=source)
    _git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "不允许同步的文件", cwd=source)

    message = "链接或特殊文件" if symbolic_link else "本机私有或非受管路径"
    with pytest.raises(MigrationError, match=message) as error:
        extract(source, "HEAD", tmp_path / "destination")
    assert error.value.state == "schema_conflict"


class NonNativeProjectApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(self.root)
        self.project = Project(
            root_path="/path/only/valid/on/source",
            name="Remote project",
            machine_id="remote-machine-id",
            machine_label="alice-mbp",
        )
        self.store.create_project(self.project)
        self.store.create_node(
            Node(
                project_id=self.project.id,
                state=NodeState.RUNNING,
                model_preset_id=self.project.model_preset_id,
                prompt="stale remote state",
            )
        )
        (
            self.store.root
            / "projects"
            / self.project.id
            / "hosts"
            / self.store.machine.id
            / "local.json"
        ).unlink()
        self.registry = ProjectRegistry(self.store)
        self.client = TestClient(create_app(self.registry))

    def tearDown(self) -> None:
        self.client.close()
        self.temp.cleanup()

    def test_viewing_is_allowed_but_mutations_are_rejected(self) -> None:
        response = self.client.get(f"/sessions/{self.project.id}")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["read_only"])
        self.assertFalse(response.json()["bound_here"])
        self.assertEqual(response.json()["created_on_machine_label"], "alice-mbp")

        nodes = self.client.get(f"/sessions/{self.project.id}/nodes")
        self.assertEqual(nodes.status_code, 200, nodes.text)
        self.assertEqual(nodes.json()[0]["state"], "running")

        mutations = [
            self.client.patch(
                f"/sessions/{self.project.id}", json={"name": "changed"}
            ),
            self.client.patch(
                f"/sessions/{self.project.id}/node-layout",
                json={"updates": {"root": {"x": 1, "y": 2, "space": "canvas"}}},
            ),
            self.client.post(
                f"/sessions/{self.project.id}/virtuals",
                json={"prompt_draft": "should fail"},
            ),
            self.client.delete(f"/sessions/{self.project.id}"),
        ]
        for mutation in mutations:
            self.assertEqual(mutation.status_code, 403, mutation.text)
            self.assertIn("configure its path", mutation.json()["detail"])


class GitMetadataSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.remote = self.base / "remote.git"
        _git("init", "--bare", str(self.remote))
        _git(
            "--git-dir",
            str(self.remote),
            "config",
            "core.hooksPath",
            str(self.remote / "hooks"),
        )
        self.root_a = self.base / "machine-a"
        self.store_a = Store(self.root_a)
        self.project_a = self.store_a.create_project(
            Project(root_path="/machine-a/project", name="Project A")
        )
        self.store_a.sync.setup_existing_store(str(self.remote))
        _git(
            "--git-dir",
            str(self.remote),
            "symbolic-ref",
            "HEAD",
            "refs/heads/main",
        )

        self.root_b = self.base / "machine-b"
        bootstrap_store(self.root_b, str(self.remote))
        self.store_b = Store(self.root_b)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_ancestor_sync_skips_snapshot_extraction_and_normalization(self) -> None:
        self.store_a.create_project(Project(root_path="/machine-a/ahead", name="本机领先"))
        self.store_a.sync.commit_now("本机领先")
        self.assertNotEqual(_git("rev-parse", "HEAD", cwd=self.root_a).stdout,
                            _git("rev-parse", "origin/main", cwd=self.root_a).stdout)
        with patch.object(sync_tree_module, "extract", side_effect=AssertionError("不应抽取快照")) as extract_snapshot, \
             patch.object(sync_tree_module, "normalize", side_effect=AssertionError("不应迁移快照")) as normalize_snapshot:
            self.store_a.sync.sync_now()
        extract_snapshot.assert_not_called()
        normalize_snapshot.assert_not_called()
        self.assertEqual(_git("rev-parse", "HEAD", cwd=self.root_a).stdout,
                         _git("rev-parse", "origin/main", cwd=self.root_a).stdout)

    def test_equal_heads_sync_skips_snapshot_extraction_and_normalization(self) -> None:
        self.store_a.sync.sync_now()
        with patch.object(sync_tree_module, "extract", side_effect=AssertionError("不应抽取快照")) as extract_snapshot, \
             patch.object(sync_tree_module, "normalize", side_effect=AssertionError("不应迁移快照")) as normalize_snapshot:
            self.store_a.sync.sync_now()
        extract_snapshot.assert_not_called()
        normalize_snapshot.assert_not_called()

    def test_sync_progress_reports_fast_forward_and_resets_after_success(self) -> None:
        self.store_b.create_project(Project(root_path="/machine-b/ahead", name="远端领先"))
        self.store_b.sync.sync_now()
        manager = self.store_a.sync
        snapshots: list[dict[str, object]] = []
        set_progress = manager._set_progress

        def record_progress(phase: str) -> None:
            set_progress(phase)
            snapshots.append(manager.progress)

        with patch.object(manager, "_set_progress", side_effect=record_progress):
            manager.sync_now()
        self.assertEqual([snapshot["phase"] for snapshot in snapshots], [
            "preparing", "fetching", "merging", "normalizing_remote", "normalizing_local",
            "merging", "publishing", "pushing", "finishing", "idle",
        ])
        self.assertIsNotNone(snapshots[0]["started_at"])
        self.assertTrue(all(snapshot["started_at"] == snapshots[0]["started_at"] for snapshot in snapshots[:-1]))
        self.assertIsNone(manager.progress["started_at"])

    def test_sync_tree_timeout_releases_api_gate_and_resets_progress(self) -> None:
        manager = self.store_a.sync
        registry = ProjectRegistry(self.store_a)
        app = create_app(registry)
        with TestClient(app) as client, patch.object(sync_tree_module, "git", side_effect=MigrationError(
            "schema_conflict", "git merge-base 执行超时（120 秒）",
        )):
            response = client.post("/global-state/sync")
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn("git merge-base", response.json()["detail"])
        self.assertFalse(app.state.storage_syncing)
        self.assertFalse(registry._storage_sync_pending)
        self.assertEqual(manager.progress["phase"], "idle")
        self.assertTrue(manager.identity.sync_pending)
        with ThreadPoolExecutor(max_workers=1) as pool:
            self.assertIn("remote", pool.submit(manager.status).result(timeout=2))

    def test_sync_preparation_failure_resets_progress(self) -> None:
        manager = self.store_a.sync
        with patch.object(manager.coordinator, "assert_current", side_effect=MigrationError("migration_required", "需要迁移")):
            with self.assertRaises(MigrationError):
                manager.sync_now()
        self.assertEqual(manager.progress["phase"], "idle")

    def test_disjoint_projects_sync_and_remain_single_writer(self) -> None:
        registry_b = ProjectRegistry(self.store_b)
        synced_a = registry_b.get_project(self.project_a.id)
        assert synced_a is not None
        self.assertFalse(registry_b.is_native_project(synced_a))

        project_b = self.store_b.create_project(
            Project(root_path="/machine-b/project", name="Project B")
        )
        self.store_b.sync.sync_now()
        self.store_a.sync.sync_now()

        registry_a = ProjectRegistry(self.store_a)
        synced_b = registry_a.get_project(project_b.id)
        assert synced_b is not None
        self.assertFalse(registry_a.is_native_project(synced_b))
        self.assertTrue(registry_a.is_native_project(registry_a.get_project(self.project_a.id)))  # type: ignore[arg-type]

    def test_remote_status_is_derived_and_check_fetches_without_mutating_local_state(self) -> None:
        self.store_b.create_project(
            Project(root_path="/machine-b/remote-change", name="Remote change")
        )
        self.store_b.sync.sync_now()
        starting_head = _git("rev-parse", "HEAD", cwd=self.root_a).stdout.strip()
        machine_before = (self.root_a / "machine.json").read_text(encoding="utf-8")

        self.assertEqual(self.store_a.sync.status()["remote"]["behind"], 0)

        checked = self.store_a.sync.check_remote()

        self.assertEqual(checked["remote"]["ahead"], 0)
        self.assertGreater(checked["remote"]["behind"], 0)
        self.assertIsNotNone(checked["remote"]["ref_at"])
        self.assertIsNone(checked["remote"]["error"])
        self.assertEqual(
            _git("rev-parse", "HEAD", cwd=self.root_a).stdout.strip(),
            starting_head,
        )
        self.assertEqual(
            (self.root_a / "machine.json").read_text(encoding="utf-8"),
            machine_before,
        )

    def test_remote_status_reports_divergence(self) -> None:
        self.store_b.create_project(
            Project(root_path="/machine-b/remote-change", name="Remote change")
        )
        self.store_b.sync.sync_now()
        self.store_a.create_project(
            Project(root_path="/machine-a/local-change", name="Local change")
        )
        self.store_a.sync.commit_now("local metadata change")

        checked = self.store_a.sync.check_remote()

        self.assertGreater(checked["remote"]["ahead"], 0)
        self.assertGreater(checked["remote"]["behind"], 0)

    def test_remote_check_timeout_releases_the_manager_lock(self) -> None:
        manager = self.store_a.sync

        def timeout_fetch(command: list[str], **kwargs: object):
            raise SyncError("git fetch timed out: no progress for 60 seconds")

        with patch.object(sync_module, "_run_transfer", side_effect=timeout_fetch):
            with self.assertRaisesRegex(SyncError, "timed out"):
                manager.check_remote()

        self.assertTrue(manager._lock.acquire(blocking=False))
        manager._lock.release()
        self.assertIn("remote", manager.status())

    def test_sync_reports_transfer_progress_while_pushing(self) -> None:
        manager = self.store_a.sync
        self.store_a.create_project(Project(root_path="/machine-a/progress", name="Progress"))
        details: list[str] = []
        original_report = manager._report_transfer

        def record(line: str) -> None:
            original_report(line)
            details.append(manager.progress["detail"])

        with patch.object(manager, "_report_transfer", side_effect=record):
            manager.sync_now()

        self.assertTrue(any(detail.startswith("正在推送元数据：") for detail in details), details)
        self.assertEqual(manager.progress["phase"], "idle")

    def test_remote_check_endpoint_does_not_reload_the_registry(self) -> None:
        registry = ProjectRegistry(self.store_a)
        client = TestClient(create_app(registry))

        with patch.object(registry, "reload_from_store") as reload_from_store:
            response = client.post("/global-state/sync/check")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("remote", response.json()["sync"])
        reload_from_store.assert_not_called()

    def test_run_raw_normalizes_timeout_as_sync_error(self) -> None:
        timeout = subprocess.TimeoutExpired(["git", "fetch"], 0.01)
        with patch.object(sync_module.subprocess, "run", side_effect=timeout):
            with self.assertRaisesRegex(SyncError, "timed out after 0.01 seconds"):
                sync_module._run_raw(["git", "fetch"], timeout=0.01)

    def test_transfer_keeps_running_while_progress_continues(self) -> None:
        script = "import sys, time\nfor i in range(6):\n    sys.stderr.write(f'Writing objects: {i}%\\r'); sys.stderr.flush(); time.sleep(0.1)\nprint('done')"
        seen: list[str] = []
        result = sync_module._run_transfer(
            [sys.executable, "-c", script], label="git push",
            on_progress=seen.append, stall_timeout=0.4, total_timeout=10,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "done")
        self.assertEqual(seen[-1], "Writing objects: 5%")

    def test_transfer_stall_kills_the_whole_process_group(self) -> None:
        marker_path = self.base / "child-survived"
        child = f"import time, pathlib; time.sleep(1.5); pathlib.Path({str(marker_path)!r}).touch()"
        script = (
            "import subprocess, sys, time\n"
            f"subprocess.Popen([sys.executable, '-c', {child!r}])\n"
            "sys.stderr.write('Writing objects: 10%\\r'); sys.stderr.flush()\n"
            "time.sleep(30)"
        )
        with self.assertRaisesRegex(SyncError, r"git push timed out: no progress .*Writing objects: 10%"):
            sync_module._run_transfer(
                [sys.executable, "-c", script], label="git push",
                stall_timeout=0.5, total_timeout=10,
            )
        time.sleep(2)
        self.assertFalse(marker_path.exists())

    def test_global_conflict_preserves_both_sides_until_manual_resolution(self) -> None:
        config_a = load_global_config(self.root_a)
        save_global_config(
            config_a.model_copy(
                update={
                    "defaults": config_a.defaults.model_copy(
                        update={"preferred_language": "English"}
                    )
                }
            ),
            self.root_a,
        )
        self.store_a.sync.commit_now("set language on A")

        config_b = load_global_config(self.root_b)
        save_global_config(
            config_b.model_copy(
                update={
                    "defaults": config_b.defaults.model_copy(
                        update={"preferred_language": "Chinese"}
                    )
                }
            ),
            self.root_b,
        )
        self.store_b.sync.commit_now("set language on B")
        self.store_b.sync.sync_now()

        with self.assertRaises(SchemaConflictError):
            self.store_a.sync.sync_now()
        self.assertEqual(
            load_global_config(self.root_a).defaults.preferred_language,
            "English",
        )
        self.store_b.sync.sync_now()
        self.assertEqual(
            load_global_config(self.root_b).defaults.preferred_language,
            "Chinese",
        )

    def test_schema_conflict_is_a_hard_failure(self) -> None:
        schema_b = json.loads((self.root_b / "schema.json").read_text())
        schema_b["contract"] = "fork"
        (self.root_b / "schema.json").write_text(
            json.dumps(schema_b, indent=2) + "\n", encoding="utf-8"
        )
        self._push_unchecked_b()

        with self.assertRaises(SchemaConflictError):
            self.store_a.sync.sync_now()
        self.assertFalse((self.root_a / ".git" / "MERGE_HEAD").exists())
        self.assertEqual(self.store_a.sync.status()["status"], "changed")
        reloaded = Store(self.root_a)
        self.assertEqual(reloaded.sync.status()["status"], "changed")

    def test_tag_conflict_requires_manual_resolution(self) -> None:
        tag_a = self.store_a.create_tag("Machine A", "coral")
        self.store_a.sync.commit_now("create tag on A")

        self.store_b.create_tag("Machine B", "sage")
        self.store_b.sync.commit_now("create tag on B")
        self.store_b.sync.sync_now()

        with self.assertRaisesRegex(SyncError, "tags.json"):
            self.store_a.sync.sync_now()

        self.assertFalse((self.root_a / ".git" / "MERGE_HEAD").exists())
        self.assertEqual(self.store_a.list_tags(), [tag_a])
        self.assertEqual(self.store_a.sync.status()["status"], "changed")

    def test_shared_git_positions_converge_with_merging_side_preferred(self) -> None:
        from miniclaw2.domain import GitPosition
        from miniclaw2.migrations.transaction import atomic_json

        pid = self.project_a.id
        node_id = "commit:" + "a" * 40
        other_id = "commit:" + "b" * 40
        position = GitPosition(x=10, y=20, space="canvas")
        other_position = GitPosition(x=50, y=60, space="canvas")
        self.store_a.update_git_positions(pid, {node_id: position}, [])
        self.store_a.sync.sync_now()
        self.store_b.sync.sync_now()
        self.assertEqual(self.store_b.read_git_positions(pid), {node_id: position})
        atomic_json(self.root_b / "projects" / pid / "hosts" / self.store_b.machine.id / "local.json", {"root_path": "/machine-b/project"})
        self.store_a.update_git_positions(pid, {node_id: position.model_copy(update={"x": 100})}, [])
        self.store_a.sync.commit_now("本机修改 Git 横坐标")
        self.store_b.update_git_positions(pid, {
            node_id: position.model_copy(update={"y": 200}),
            other_id: other_position,
        }, [])
        self.store_b.sync.sync_now()
        self.store_a.sync.sync_now()
        self.assertEqual(self.store_a.read_git_positions(pid)[node_id].x, 100)
        self.assertEqual(self.store_a.read_git_positions(pid)[node_id].y, 20)
        self.assertEqual(self.store_a.read_git_positions(pid)[other_id], other_position)
        self.store_b.sync.sync_now()
        self.assertEqual(
            self.store_b.read_git_positions(pid),
            self.store_a.read_git_positions(pid),
        )

    def test_shared_context_layout_and_pins_converge_with_merging_side_preferred(self) -> None:
        from miniclaw2.domain import NodePosition
        from miniclaw2.migrations.transaction import atomic_json

        pid = self.project_a.id
        ctx_id = "ctx:project-root::context::CONTEXT.md"
        other_ctx_id = "ctx:contextspace::planspace::planspaces/lane/CONTEXT.md"
        position = NodePosition(x=400, y=800, space="canvas")
        other_position = NodePosition(x=700, y=900, space="planspace:lane")
        self.store_a.update_context_positions(pid, {ctx_id: position}, [])
        self.store_a.update_context_pins(pid, ["principles.shared"], [])
        self.store_a.sync.sync_now()
        self.store_b.sync.sync_now()
        atomic_json(self.root_b / "projects" / pid / "hosts" / self.store_b.machine.id / "local.json", {"root_path": "/machine-b/project"})
        self.store_a.update_context_positions(pid, {ctx_id: position.model_copy(update={"x": 120})}, [])
        self.store_a.update_context_pins(pid, ["principles.local-card"], [])
        self.store_a.sync.commit_now("本机修改上下文坐标与卡片")
        self.store_b.update_context_positions(pid, {
            ctx_id: position.model_copy(update={"y": 240}),
            other_ctx_id: other_position,
        }, [])
        self.store_b.update_context_pins(pid, ["skills.remote-card"], [])
        self.store_b.sync.sync_now()
        self.store_a.sync.sync_now()
        self.assertEqual(self.store_a.read_context_positions(pid)[ctx_id], position.model_copy(update={"x": 120}))
        self.assertEqual(self.store_a.read_context_positions(pid)[other_ctx_id], other_position)
        self.assertEqual(
            self.store_a.read_context_pins(pid),
            ["principles.shared", "principles.local-card", "skills.remote-card"],
        )
        self.store_b.sync.sync_now()
        self.assertEqual(self.store_b.read_context_positions(pid), self.store_a.read_context_positions(pid))
        self.assertEqual(self.store_b.read_context_pins(pid), self.store_a.read_context_pins(pid))

    def test_legacy_ghost_deletion_does_not_block_diverged_sync(self) -> None:
        from miniclaw2.migrations.transaction import atomic_json

        pid = self.project_a.id
        path_a = self.root_a / "projects" / pid / "git-layout.json"
        path_b = self.root_b / "projects" / pid / "git-layout.json"
        ghost = {"x": -64.0, "y": 36640.0, "space": "canvas"}
        left_id = "commit:" + "a" * 40
        right_id = "commit:" + "b" * 40
        position = {"x": 10.0, "y": 20.0, "space": "canvas"}

        atomic_json(path_a, {"schema_version": 1, "nodes": {"commit:ghost": ghost}})
        self.store_a.sync.commit_now("legacy shared ghost")
        self.store_a.sync.sync_now()

        # Reproduce a peer that received the old shared representation before
        # the canonicalizer was available.
        _git("fetch", "origin", cwd=self.root_b)
        _git("merge", "--ff-only", "origin/main", cwd=self.root_b)
        payload_b = json.loads(path_b.read_text())
        payload_b["nodes"].pop("commit:ghost")
        payload_b["nodes"][right_id] = position
        atomic_json(path_b, payload_b)
        self.store_b.sync.commit_now("peer removes ghost")
        self.store_b.sync.sync_now()

        payload_a = json.loads(path_a.read_text())
        payload_a["nodes"][left_id] = position
        atomic_json(path_a, payload_a)
        self.store_a.sync.commit_now("local retains ghost")
        self.store_a.sync.sync_now()

        nodes = json.loads(path_a.read_text())["nodes"]
        self.assertEqual(set(nodes), {left_id, right_id})

    def test_shared_lane_positions_converge_with_merging_side_preferred(self) -> None:
        from miniclaw2.domain import LanePosition
        from miniclaw2.migrations.transaction import atomic_json

        pid = self.project_a.id
        position = LanePosition(x=-1704, y=3480, space="canvas")
        self.store_a.update_lane_positions(pid, {"planspace:lane": position}, [])
        self.store_a.sync.sync_now()
        self.store_b.sync.sync_now()
        self.assertEqual(self.store_b.read_lane_positions(pid), {"planspace:lane": position})
        atomic_json(self.root_b / "projects" / pid / "hosts" / self.store_b.machine.id / "local.json", {"root_path": "/machine-b/project"})
        self.store_a.update_lane_positions(pid, {"planspace:lane": position.model_copy(update={"x": 100})}, [])
        self.store_a.sync.commit_now("本机修改方向横坐标")
        self.store_b.update_lane_positions(pid, {"planspace:lane": position.model_copy(update={"y": 200})}, [])
        self.store_b.sync.sync_now()
        self.store_a.sync.sync_now()
        self.assertEqual(self.store_a.read_lane_positions(pid)["planspace:lane"].x, 100)
        self.assertEqual(self.store_a.read_lane_positions(pid)["planspace:lane"].y, 3480)
        self.store_b.sync.sync_now()
        self.assertEqual(
            self.store_b.read_lane_positions(pid)["planspace:lane"],
            self.store_a.read_lane_positions(pid)["planspace:lane"],
        )

    def test_remote_schema_upgrade_is_refused_without_touching_live_store(self) -> None:
        schema_b = json.loads((self.root_b / "schema.json").read_text())
        schema_b["schema_version"] += 1
        (self.root_b / "schema.json").write_text(
            json.dumps(schema_b, indent=2) + "\n", encoding="utf-8"
        )
        self._push_unchecked_b()

        self.assertIsNone(self.store_a.read_only_reason)
        with self.assertRaisesRegex(SchemaConflictError, "新于程序"):
            self.store_a.sync.sync_now()
        self.assertIsNone(self.store_a.read_only_reason)
        self.store_a.create_project(Project(root_path="/machine-a/allowed", name="Allowed"))

    def _push_unchecked_b(self) -> None:
        _git("add", "-A", cwd=self.root_b)
        _git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "外部客户端写入", cwd=self.root_b)
        _git("push", "origin", "HEAD:main", cwd=self.root_b)

    def _write_legacy_migration_files(self, root: Path) -> None:
        for relative in LEGACY_MIGRATION_FILES:
            destination = root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text("旧版迁移本机记录\n", encoding="utf-8")

    def test_commit_ignores_untracked_legacy_migration_files(self) -> None:
        self._write_legacy_migration_files(self.root_a)
        self.store_a.sync.commit_now()
        tracked = _git("ls-files", cwd=self.root_a).stdout.splitlines()
        for relative in LEGACY_MIGRATION_FILES:
            self.assertNotIn(relative, tracked)
            self.assertTrue((self.root_a / relative).is_file())
            _git("check-ignore", relative, cwd=self.root_a)

    def test_commit_untracks_legacy_migration_files_without_deleting_local_copies(self) -> None:
        self._write_legacy_migration_files(self.root_a)
        _git("add", "--force", "--", *LEGACY_MIGRATION_FILES, cwd=self.root_a)
        _git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "旧版迁移记录", cwd=self.root_a)
        for relative in LEGACY_MIGRATION_FILES:
            (self.root_a / relative).write_text("本机修改需要保留\n", encoding="utf-8")

        self.store_a.sync.commit_now()

        tracked = _git("ls-files", cwd=self.root_a).stdout.splitlines()
        for relative in LEGACY_MIGRATION_FILES:
            self.assertNotIn(relative, tracked)
            self.assertEqual((self.root_a / relative).read_text(encoding="utf-8"), "本机修改需要保留\n")
        self.assertEqual(_git("status", "--porcelain", cwd=self.root_a).stdout, "")

    def test_remote_legacy_migration_files_are_filtered_before_fast_forward(self) -> None:
        remote = self.store_b.create_project(Project(root_path="/b/incoming", name="远端新增"))
        self._write_legacy_migration_files(self.root_b)
        _git("add", "--force", "--", *LEGACY_MIGRATION_FILES, cwd=self.root_b)
        self._push_unchecked_b()

        self.store_a.sync.sync_now()

        self.assertIn(remote.id, {project.id for project in self.store_a.list_projects()})
        for relative in LEGACY_MIGRATION_FILES:
            self.assertFalse((self.root_a / relative).exists())
        published = _git("--git-dir", str(self.remote), "ls-tree", "-r", "--name-only", "main").stdout.splitlines()
        self.assertTrue(set(LEGACY_MIGRATION_FILES).isdisjoint(published))
        self.store_a.sync.sync_now()

    def test_divergent_sync_filters_legacy_migration_files_in_common_ancestor(self) -> None:
        self._write_legacy_migration_files(self.root_b)
        _git("add", "--force", "--", *LEGACY_MIGRATION_FILES, cwd=self.root_b)
        self._push_unchecked_b()
        _git("fetch", "origin", cwd=self.root_a)
        _git("merge", "--ff-only", "origin/main", cwd=self.root_a)
        local = self.store_a.create_project(Project(root_path="/a/offline", name="本机新增"))
        remote = self.store_b.create_project(Project(root_path="/b/offline", name="远端新增"))
        (self.root_b / LEGACY_MIGRATION_FILES[1]).write_text("远端迁移记录\n", encoding="utf-8")
        self._push_unchecked_b()

        self.store_a.sync.sync_now()

        ids = {project.id for project in self.store_a.list_projects()}
        self.assertTrue({local.id, remote.id}.issubset(ids))
        for relative in LEGACY_MIGRATION_FILES:
            self.assertEqual((self.root_a / relative).read_text(encoding="utf-8"), "旧版迁移本机记录\n")
        tracked = _git("ls-files", cwd=self.root_a).stdout.splitlines()
        self.assertTrue(set(LEGACY_MIGRATION_FILES).isdisjoint(tracked))
        self.assertEqual(_git("status", "--porcelain", cwd=self.root_a).stdout, "")

    def test_supported_remote_is_normalized_before_divergent_merge(self) -> None:
        self.store_a.coordinator.apply(self.store_a.machine.id, accept_data_loss=True)
        local = self.store_a.create_project(Project(root_path="/a/offline", name="Offline A"))
        remote = self.store_b.create_project(Project(root_path="/b/offline", name="Offline B"))
        (self.root_b / "schema.json").write_text(json.dumps(marker(MINIMUM_VERSION)))
        self._push_unchecked_b()
        self.store_a.sync.sync_now()
        ids = {project.id for project in self.store_a.list_projects()}
        self.assertTrue({local.id, remote.id}.issubset(ids))
        self.assertEqual(json.loads((self.root_a / "schema.json").read_text()), marker())
        parents = _git("rev-list", "--parents", "-n", "1", "HEAD", cwd=self.root_a).stdout.split()
        self.assertEqual(len(parents), 3)

    def test_current_but_corrupt_remote_is_never_published(self) -> None:
        remote = self.store_b.create_project(Project(root_path="/b/corrupt"))
        path = self.root_b / "projects" / remote.id / "project.json"
        payload = json.loads(path.read_text())
        payload["unknown_schema_field"] = True
        path.write_text(json.dumps(payload))
        self._push_unchecked_b()
        original = _git("rev-parse", "HEAD", cwd=self.root_a).stdout
        with self.assertRaises(SchemaConflictError):
            self.store_a.sync.sync_now()
        self.assertEqual(_git("rev-parse", "HEAD", cwd=self.root_a).stdout, original)
        self.assertFalse((self.root_a / "projects" / remote.id).exists())

    def test_read_only_store_does_not_schedule_native_projects(self) -> None:
        registry = ProjectRegistry(self.store_a)
        schema = json.loads((self.root_a / "schema.json").read_text())
        schema["schema_version"] += 1
        (self.root_a / "schema.json").write_text(
            json.dumps(schema, indent=2) + "\n", encoding="utf-8"
        )

        with patch.object(registry, "_schedule_queued") as schedule_queued:
            registry.schedule_all()

        schedule_queued.assert_not_called()

    def test_failed_push_keeps_the_validated_local_merge(self) -> None:
        project_b = self.store_b.create_project(
            Project(root_path="/machine-b/queued", name="Queued on B")
        )
        self.store_b.sync.sync_now()
        self.store_a.create_project(
            Project(root_path="/machine-a/queued", name="Queued on A")
        )
        self.store_a.sync.commit_now("queue local project on A")
        starting_head = _git("rev-parse", "HEAD", cwd=self.root_a).stdout.strip()

        hook = self.remote / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)

        with self.assertRaises(SyncError):
            self.store_a.sync.sync_now()

        self.assertNotEqual(
            _git("rev-parse", "HEAD", cwd=self.root_a).stdout.strip(),
            starting_head,
        )
        self.assertTrue(
            (self.root_a / "projects" / project_b.id / "project.json").exists()
        )
        self.assertEqual(self.store_a.sync.status()["status"], "changed")

    def test_sync_preserves_ignored_files_but_applies_tracked_deletions(self) -> None:
        ignored = self.root_a / "contextspace" / "private-notes.md"
        ignored.parent.mkdir(exist_ok=True)
        ignored.write_text("仅保留在本机\n", encoding="utf-8")
        with (self.root_a / ".gitignore").open("a", encoding="utf-8") as stream:
            stream.write("\ncontextspace/private-notes.md\n")
        tracked = self.root_a / "contextspace" / "obsolete.md"
        tracked.write_text("待删除\n", encoding="utf-8")
        self.store_a.sync.sync_now()
        self.store_b.sync.sync_now()
        (self.root_b / "contextspace" / "obsolete.md").unlink()
        incoming = self.store_b.create_project(Project(root_path="/b/new", name="远端项目"))
        self.store_b.sync.sync_now()

        self.store_a.sync.sync_now()

        self.assertEqual(ignored.read_text(encoding="utf-8"), "仅保留在本机\n")
        self.assertFalse(tracked.exists())
        self.assertIn(incoming.id, {project.id for project in self.store_a.list_projects()})
        self.assertNotIn("contextspace/private-notes.md", _git("ls-files", cwd=self.root_a).stdout)

    def test_divergent_gitignore_order_does_not_block_sync(self) -> None:
        # Hosts on older builds appended the same patterns in the order they
        # upgraded; a raw push stands in for such a build, which never
        # canonicalized the file.
        def reorder(root: Path, tail: list[str]) -> None:
            lines = [line for line in (root / ".gitignore").read_text(encoding="utf-8").splitlines()
                     if line not in tail]
            (root / ".gitignore").write_text("\n".join([*lines, *tail]) + "\n", encoding="utf-8")
            _git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "legacy order", cwd=root)
            _git("push", "-q", "origin", "HEAD:main", cwd=root)

        reorder(self.root_a, ["/.sync-local/", "/daemon/", "/codex_env.local.json"])
        other = self.base / "older-host"
        _git("clone", "-q", str(self.remote), str(other))
        reorder(other, ["/codex_env.local.json", "/.sync-local/", "/daemon/"])
        self.store_a.create_project(Project(root_path="/a/order", name="本机"))

        self.store_a.sync.sync_now()

        expected = (self.root_a / ".gitignore").read_text(encoding="utf-8")
        self.assertEqual(expected.splitlines(), IGNORED_PATTERNS)
        self.assertEqual(_git("show", "origin/main:.gitignore", cwd=self.root_a).stdout, expected)
        self.assertIn("本机", {project.name for project in self.store_a.list_projects()})

    def test_remote_cannot_overwrite_ignored_local_file(self) -> None:
        relative = "contextspace/private-notes.md"
        for root in (self.root_a, self.root_b):
            (root / "contextspace").mkdir(exist_ok=True)
        (self.root_a / relative).write_text("本机私有", encoding="utf-8")
        with (self.root_a / ".git" / "info" / "exclude").open("a") as stream:
            stream.write(f"\n{relative}\n")
        (self.root_b / relative).write_text("远端内容", encoding="utf-8")
        self.store_b.sync.sync_now()

        with self.assertRaisesRegex(SchemaConflictError, "本机未跟踪文件冲突"):
            self.store_a.sync.sync_now()

        self.assertEqual((self.root_a / relative).read_text(encoding="utf-8"), "本机私有")
        self.store_a.assert_writable()

    def test_remote_cannot_write_below_ignored_local_file(self) -> None:
        relative = "contextspace/notes"
        ignored = self.root_a / relative
        ignored.parent.mkdir(exist_ok=True)
        ignored.write_text("本机私有", encoding="utf-8")
        with (self.root_a / ".git" / "info" / "exclude").open("a") as stream:
            stream.write(f"\n{relative}\n")
        incoming = self.root_b / relative / "nested" / "doc.md"
        incoming.parent.mkdir(parents=True)
        incoming.write_text("远端内容", encoding="utf-8")
        self.store_b.sync.sync_now()
        starting_head = _git("rev-parse", "HEAD", cwd=self.root_a).stdout
        generation = self.store_a.sync.publication_generation

        with self.assertRaisesRegex(SchemaConflictError, "本机未跟踪文件冲突"):
            self.store_a.sync.sync_now()

        self.assertEqual(ignored.read_text(encoding="utf-8"), "本机私有")
        self.assertEqual(_git("rev-parse", "HEAD", cwd=self.root_a).stdout, starting_head)
        self.assertEqual(self.store_a.sync.publication_generation, generation)
        self.assertFalse((self.root_a / ".migration-local" / "pending.json").exists())
        self.store_a.assert_writable()

        ignored.unlink()
        self.store_a.sync.sync_now()
        self.assertEqual(
            (self.root_a / relative / "nested" / "doc.md").read_text(encoding="utf-8"),
            "远端内容",
        )
        self.store_a.assert_writable()

    def test_failed_push_refreshes_live_projects_and_store_indexes(self) -> None:
        registry = ProjectRegistry(self.store_a)
        self.store_a.list_nodes(self.project_a.id)
        self.store_a._last_activity_index[self.project_a.id] = 0.0
        payload_path = self.root_b / "projects" / self.project_a.id / "project.json"
        payload = json.loads(payload_path.read_text())
        payload["name"] = "远端新名称"
        payload_path.write_text(json.dumps(payload))
        incoming = self.store_b.create_project(Project(root_path="/b/incoming", name="远端新增"))
        node = self.store_b.create_node(Node(project_id=self.project_a.id, state=NodeState.DONE, model_preset_id=self.project_a.model_preset_id))
        self.store_b.sync.sync_now()
        self.store_a.create_tag("本机未推送", "coral")
        hook = self.remote / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)

        with patch("miniclaw2.app.install_hooks"), TestClient(create_app(registry)) as client:
            response = client.post("/global-state/sync")
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(registry.get_project(self.project_a.id).name, "远端新名称")
            self.assertIsNotNone(registry.get_project(incoming.id))
            self.assertIsNotNone(self.store_a.load_node(self.project_a.id, node.id))
            self.assertGreater(self.store_a.project_last_activity_at(self.project_a.id), 0.0)
            changed = client.patch(f"/sessions/{self.project_a.id}/preferences", json={"concurrency": 2})
            self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(json.loads((self.root_a / "projects" / self.project_a.id / "project.json").read_text())["name"], "远端新名称")


@pytest.mark.parametrize("endpoint", ["/global-state/sync", "/global-state/sync/setup"])
def test_sync_worker_keeps_loop_responsive_and_gates_storage(tmp_path: Path, endpoint: str) -> None:
    registry = ProjectRegistry(Store(tmp_path))
    project = registry.create_project(name="并发同步", cwd=str(tmp_path))
    entered, release = Event(), Event()
    worker_threads: list[int] = []

    def slow_git(*_arguments: object) -> None:
        worker_threads.append(get_ident())
        with registry.store.sync._lock:
            registry.store.sync._set_progress("preparing")
            registry.store.sync._set_progress("normalizing_remote")
            entered.set()
            assert release.wait(10)
            raise SyncError("模拟远端失败")

    method = "setup_existing_store" if endpoint.endswith("setup") else "sync_now"
    app = create_app(registry)
    with patch.object(registry.store.sync, method, side_effect=slow_git), patch("miniclaw2.app.install_hooks"):
        with TestClient(app) as client, ThreadPoolExecutor(max_workers=2) as pool:
            with client.websocket_connect(f"/ws/{project.id}") as websocket:
                syncing = pool.submit(client.post, endpoint, json={"remote_url": "/unused", "privacy_acknowledged": True})
                try:
                    assert entered.wait(5)
                    health = pool.submit(client.get, "/health").result(timeout=2)
                    assert health.json()["status"] == "maintenance"
                    status = pool.submit(client.get, "/migrations/status").result(timeout=2)
                    assert status.status_code == 200
                    assert status.json()["state"] == "waiting_for_idle"
                    assert status.json()["sync_progress"]["phase"] == "normalizing_remote"
                    assert status.json()["sync_progress"]["started_at"] is not None
                    assert client.patch(f"/sessions/{project.id}", json={"name": "不应写入"}).status_code == 503
                    assert client.post("/global-state/sync").status_code == 503
                    websocket.send_json({"type": "user_message", "text": "不应启动"})
                    assert websocket.receive_json()["type"] == "error"
                    assert registry._runtimes[project.id].runner_tasks == {}
                    assert not registry.prepare_self_update()
                    assert client.portal.call(get_ident) not in worker_threads
                finally:
                    release.set()
                assert syncing.result(timeout=5).status_code == 409
            assert client.get("/health").json()["status"] == "ok"
            assert client.get(f"/sessions/{project.id}").json()["name"] == "并发同步"
            assert not registry._storage_sync_pending


@pytest.mark.parametrize("task_done", [False, True])
def test_sync_waits_for_runner_finalizers(tmp_path: Path, task_done: bool) -> None:
    registry = ProjectRegistry(Store(tmp_path))
    project = registry.create_project(name="终结写入", cwd=str(tmp_path))
    task: Future[None] = Future()
    if task_done:
        task.set_result(None)
    runtime = registry._runtimes[project.id]
    with patch.object(runtime, "runner_tasks", {"node": task}), patch.object(registry.store.sync, "sync_now") as sync_now:
        response = TestClient(create_app(registry)).post("/global-state/sync")
    assert response.status_code == 409
    sync_now.assert_not_called()
    assert not registry._storage_sync_pending


def test_sync_waits_for_admitted_http_requests(tmp_path: Path) -> None:
    registry = ProjectRegistry(Store(tmp_path))
    app = create_app(registry)
    entered, release = Event(), Event()

    @app.get("/slow-storage-request")
    def slow_request() -> dict[str, bool]:
        entered.set()
        assert release.wait(10)
        return {"done": True}

    with patch("miniclaw2.app.install_hooks"), patch.object(registry.store.sync, "sync_now") as sync_now:
        with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as pool:
            reading = pool.submit(client.get, "/slow-storage-request")
            try:
                assert entered.wait(5)
                assert client.post("/global-state/sync").status_code == 409
                sync_now.assert_not_called()
            finally:
                release.set()
            assert reading.result(timeout=5).status_code == 200


@pytest.mark.parametrize("cancellation", ["once", "repeated", "scope"])
@pytest.mark.parametrize("publish", [False, True])
def test_cancelled_sync_holds_gate_until_worker_finishes(
    tmp_path: Path, cancellation: str, publish: bool,
) -> None:
    registry = ProjectRegistry(Store(tmp_path))
    entered, release, finished = Event(), Event(), Event()
    incoming = Project(root_path=str(tmp_path / "incoming"), name="取消后完成同步的项目")
    app = create_app(registry)
    endpoint = next(route.endpoint for route in app.routes if route.path == "/global-state/sync")
    reload_from_store = registry.reload_from_store

    def slow_sync() -> None:
        entered.set()
        assert release.wait(10)
        if publish:
            registry.store.create_project(incoming)
            registry.store.sync.publication_generation += 1
        finished.set()

    def reload_after_sync() -> None:
        assert finished.is_set()
        assert app.state.storage_syncing
        assert registry._storage_sync_pending
        reload_from_store()

    async def cancel_sync() -> None:
        scope = CancelScope()

        async def scoped_sync() -> None:
            with scope:
                await endpoint()

        syncing = asyncio.create_task(scoped_sync())
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            for _attempt in range(3 if cancellation == "repeated" else 1):
                if cancellation == "scope":
                    scope.cancel()
                else:
                    syncing.cancel()
                await asyncio.sleep(0.01)
                assert not syncing.done()
                assert app.state.storage_syncing
                assert registry._storage_sync_pending
        finally:
            release.set()
            try:
                await syncing
            except asyncio.CancelledError:
                pass
            assert await asyncio.to_thread(finished.wait, 5)
        if cancellation == "scope":
            assert scope.cancelled_caught
        else:
            assert syncing.cancelled()
        assert not app.state.storage_syncing
        assert not registry._storage_sync_pending
        if publish:
            assert registry.get_project(incoming.id) is not None
            reload_mock.assert_called_once_with()
        else:
            reload_mock.assert_not_called()

    with (
        patch.object(registry.store.sync, "sync_now", side_effect=slow_sync),
        patch.object(registry, "reload_from_store", side_effect=reload_after_sync) as reload_mock,
    ):
        asyncio.run(cancel_sync())


if __name__ == "__main__":
    unittest.main()
