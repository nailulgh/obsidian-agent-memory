"""Automated tests for obsidian-agent-memory v3.0 (causal multi-device, HLC, FTS5 zones, adapters, MCP)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from obsidian_mem import MANAGED_BEGIN, MANAGED_END, STATE_BEGIN, STATE_END  # noqa: E402
from obsidian_mem.adapters import (  # noqa: E402
    build_agent_registry,
    install_adapter,
    remove_managed_block,
    render_managed_rule,
    uninstall_adapter,
    upsert_managed_block,
    upsert_mcp_json,
    upsert_mcp_toml,
)
from obsidian_mem.core import MemoryStore  # noqa: E402
from obsidian_mem.device import ensure_device_identity, hlc_tick, parse_hlc  # noqa: E402
from obsidian_mem.mcp_server import handle_request  # noqa: E402


def _sync_events(src_mem: Path, dst_mem: Path, only_device: str | None = None) -> None:
    """Simulate Syncthing copying single-writer _events/<device>/*.jsonl shards one-way."""
    src_ev = src_mem / "_events"
    dst_ev = dst_mem / "_events"
    if not src_ev.is_dir():
        return
    for dev_dir in src_ev.iterdir():
        if not dev_dir.is_dir():
            continue
        if only_device and dev_dir.name != only_device:
            continue
        target_dir = dst_ev / dev_dir.name
        target_dir.mkdir(parents=True, exist_ok=True)
        for shard in dev_dir.glob("*.jsonl"):
            shutil.copy2(shard, target_dir / shard.name)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestMemoryStore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = Path(self.tmp.name) / "MyVault"
        self.vault.mkdir()
        self.index_path = Path(self.tmp.name) / "index.sqlite3"
        self.store = MemoryStore(
            vault_path=self.vault,
            memory_subdir="AI_Memory",
            device_id="test-host",
            device_role="workstation-test",
            index_path=self.index_path,
        )
        self.store.init(template_dir=REPO_ROOT / "templates" / "AI_Memory")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_add_update_noop_and_provenance(self) -> None:
        added = self.store.save(
            project_id="project-alpha",
            title="Project Alpha",
            summary="Initial API scaffold created.",
            agent="codex",
            current_state="REST API v1 running locally.",
            decisions=["Use Python stdlib only."],
            next_steps=["Add auth tests."],
            files_changed=["src/app.py"],
        )
        self.assertEqual(added["action"], "ADD")
        self.assertEqual(added["updated_by"], "codex")

        noop = self.store.save(
            project_id="project-alpha",
            summary="Initial API scaffold created.",
            agent="claude-code",
        )
        self.assertEqual(noop["action"], "NOOP")

        updated = self.store.save(
            project_id="project-alpha",
            summary="Migrated to MCP stdio server.",
            agent="antigravity",
            current_state="MCP stdio server active for all agents.",
            decisions=["Expose memory tools over MCP stdio."],
            supersedes=["Use CLI only."],
            next_steps=["Publish v2.0."],
        )
        self.assertEqual(updated["action"], "UPDATE")

        note = self.store.read("project-alpha")
        self.assertEqual(note["metadata"]["updated_by"], "antigravity")
        self.assertIn("MCP stdio server active for all agents.", note["body"])
        self.assertIn("agent:codex", note["body"])
        self.assertIn("agent:antigravity", note["body"])
        self.assertIn("Supersedes:", note["body"])

        router = self.store.read_router()
        self.assertIn("project-alpha", router)
        self.assertIn("antigravity", router)

    def test_search_and_archive(self) -> None:
        self.store.save(
            project_id="project-search",
            title="Project Search",
            summary="Implemented SQLite FTS5 indexing for Obsidian notes.",
            agent="hermes",
            decisions=["Use BM25 ranking."],
        )
        hits = self.store.search("SQLite BM25")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["id"], "project-search")

        archived = self.store.archive("project-search", reason="done")
        self.assertEqual(archived["action"], "ARCHIVE")
        self.assertEqual(self.store.search("SQLite", include_archive=False), [])
        self.assertEqual(len(self.store.search("SQLite", include_archive=True)), 1)

    def test_atlas_backward_compatibility(self) -> None:
        legacy_vault = Path(self.tmp.name) / "LegacyVault"
        (legacy_vault / "Atlas" / "AI_Memory").mkdir(parents=True)
        legacy_store = MemoryStore(vault_path=legacy_vault, device_id="legacy-host", index_path=self.index_path)
        self.assertEqual(legacy_store.memory_dir, (legacy_vault / "Atlas" / "AI_Memory").resolve())

    def test_doctor_flags_windows_path(self) -> None:
        self.store.save(
            project_id="project-win",
            summary="Test",
            current_state=r"Path: C:\Users\alice\Documents\Vault",
        )
        report = self.store.doctor()
        self.assertTrue(report["ok"])
        self.assertEqual(len(report["hardcoded_windows_paths"]), 1)


class TestMultiDeviceV3(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.vault_a = self.root / "VaultA"
        self.vault_b = self.root / "VaultB"
        self.vault_a.mkdir()
        self.vault_b.mkdir()
        self.idx_a = self.root / "idx_a.sqlite3"
        self.idx_b = self.root / "idx_b.sqlite3"
        self.store_a = MemoryStore(
            vault_path=self.vault_a,
            memory_subdir="AI_Memory",
            device_id="axioo-hype7",
            device_role="workstation-daily",
            index_path=self.idx_a,
        )
        self.store_b = MemoryStore(
            vault_path=self.vault_b,
            memory_subdir="AI_Memory",
            device_id="thinkpad-server",
            device_role="homelab-server-24x7",
            index_path=self.idx_b,
        )
        self.store_a.init(template_dir=REPO_ROOT / "templates" / "AI_Memory")
        self.store_b.init(template_dir=REPO_ROOT / "templates" / "AI_Memory")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_hlc_clock_skew_monotonic(self) -> None:
        now_ms = int(time.time() * 1000)
        hlc_a = hlc_tick(None, "axioo-hype7", now_ms=now_ms)
        # ThinkPad wall-clock is 10 minutes BEHIND Axioo
        hlc_b = hlc_tick(hlc_a, "thinkpad-server", now_ms=now_ms - 600_000)
        self.assertGreater(parse_hlc(hlc_b), parse_hlc(hlc_a))
        self.assertGreater(hlc_b, hlc_a)

    def test_cloned_config_hardware_guard(self) -> None:
        cfg_file = self.root / "config.json"
        id1 = ensure_device_identity(
            config_path=cfg_file,
            set_id="axioo-hype7",
            set_role="workstation-daily",
            hardware_fp_override="aaaaaaaaaaaa",
        )
        self.assertEqual(id1["device_id"], "axioo-hype7")
        # Copy config to another machine (different hardware fingerprint)
        id2 = ensure_device_identity(
            config_path=cfg_file,
            hardware_fp_override="bbbbbbbbbbbb",
        )
        self.assertNotEqual(id2["device_id"], "axioo-hype7")
        self.assertEqual(id2.get("cloned_config_forked"), "true")
        self.assertIn("bbbbbb", id2["device_id"])

    def test_two_device_offline_disjoint_merge_byte_identical(self) -> None:
        t0 = 1_766_500_000_000
        self.store_a.save(
            project_id="project-dual",
            title="Project Dual",
            summary="Baseline shared architecture.",
            agent="antigravity",
            current_state="Shared architecture v3 active.",
            decisions=["Keep Python stdlib only."],
            now_ms=t0,
        )
        _sync_events(self.store_a.memory_dir, self.store_b.memory_dir)
        self.store_b.reconcile()

        # Both go offline and update disjoint device_state + additive decisions
        self.store_a.save(
            project_id="project-dual",
            summary="Updated Axioo local state.",
            agent="antigravity",
            device_state="Axioo path: /home/nail/projects/demo, Hyprland active.",
            decisions=["Axioo handles GitHub backups."],
            now_ms=t0 + 10_000,
        )
        self.store_b.save(
            project_id="project-dual",
            summary="Updated ThinkPad local state.",
            agent="hermes",
            device_state="ThinkPad server: 17 Docker containers Up on /mnt/adata.",
            decisions=["ThinkPad runs Syncthing hub 24/7."],
            now_ms=t0 + 12_000,
        )

        # Exchange event streams
        _sync_events(self.store_a.memory_dir, self.store_b.memory_dir)
        _sync_events(self.store_b.memory_dir, self.store_a.memory_dir)
        res_a = self.store_a.reconcile()
        res_b = self.store_b.reconcile()

        self.assertEqual(res_a["unresolved_conflicts"], [])
        self.assertEqual(res_b["unresolved_conflicts"], [])

        note_a = self.store_a.memory_dir / "02_Projects_Episodic" / "Project_Dual.md"
        note_b = self.store_b.memory_dir / "02_Projects_Episodic" / "Project_Dual.md"
        self.assertEqual(_sha256_file(note_a), _sha256_file(note_b))
        self.assertEqual(_sha256_file(self.store_a.router_path), _sha256_file(self.store_b.router_path))

        text = note_a.read_text(encoding="utf-8")
        self.assertIn("### [device:axioo-hype7]", text)
        self.assertIn("### [device:thinkpad-server]", text)
        self.assertIn("Axioo handles GitHub backups.", text)
        self.assertIn("ThinkPad runs Syncthing hub 24/7.", text)
        self.assertIn("Shared architecture v3 active.", text)

    def test_partial_update_preserves_state_and_bitemporal_supersedes(self) -> None:
        self.store_a.save(
            project_id="project-patch",
            title="Project Patch",
            summary="Initial setup.",
            agent="codex",
            current_state="Core API deployed on port 8080 with SQLite WAL.",
            decisions=["Use SQLite WAL mode.", "Bind admin UI to localhost only."],
            next_steps=["Add integration tests.", "Configure TLS proxy."],
        )
        # Partial save: omit current_state, decisions, next_steps
        self.store_a.save(
            project_id="project-patch",
            summary="Minor docs tweak.",
            agent="antigravity",
        )
        note = self.store_a.read("project-patch")["body"]
        self.assertIn("Core API deployed on port 8080 with SQLite WAL.", note)
        self.assertIn("Use SQLite WAL mode.", note)
        self.assertIn("Add integration tests.", note)

        # Supersede one decision and complete one step
        self.store_a.save(
            project_id="project-patch",
            summary="Migrated DB and finished tests.",
            agent="codex",
            decisions=["Use PostgreSQL 16."],
            supersedes=["Use SQLite WAL mode."],
            completed_steps=["Add integration tests."],
        )
        state_slot = self.store_a.read("project-patch")["body"].split(STATE_END, 1)[0]
        self.assertIn("Use PostgreSQL 16.", state_slot)
        self.assertIn("Bind admin UI to localhost only.", state_slot)
        self.assertNotIn("Use SQLite WAL mode.", state_slot)
        self.assertIn("Configure TLS proxy.", state_slot)
        self.assertNotIn("Add integration tests.", state_slot)

    def test_three_way_n_branch_conflict_and_octopus_resolve(self) -> None:
        t0 = 1_766_500_000_000
        self.store_a.save(
            project_id="project-nway",
            title="Project NWay",
            summary="Base.",
            agent="antigravity",
            current_state="Initial truth.",
            now_ms=t0,
        )
        base_head = self.store_a.read("project-nway")["head_events"][0]
        _sync_events(self.store_a.memory_dir, self.store_b.memory_dir)
        self.store_b.reconcile()

        # Branch 1: Axioo updates global state
        self.store_a.save(
            project_id="project-nway",
            summary="Axioo says X.",
            agent="antigravity",
            current_state="Architecture X chosen on Axioo.",
            base_event_id=base_head,
            now_ms=t0 + 1000,
        )
        # Branch 2: ThinkPad updates global state concurrently
        self.store_b.save(
            project_id="project-nway",
            summary="ThinkPad says Y.",
            agent="hermes",
            current_state="Architecture Y chosen on ThinkPad.",
            base_event_id=base_head,
            now_ms=t0 + 2000,
        )
        # Branch 3: Direct Markdown edit (simulated phone edit) branched from base_head
        store_c_vault = self.root / "VaultC"
        store_c_vault.mkdir()
        store_c = MemoryStore(
            vault_path=store_c_vault,
            memory_subdir="AI_Memory",
            device_id="edge-node",
            index_path=self.root / "idx_c.sqlite3",
        )
        store_c.init(template_dir=REPO_ROOT / "templates" / "AI_Memory")
        # Copy only base event from store_a before Axioo's branch
        base_shard_a = next((self.store_a.memory_dir / "_events" / "axioo-hype7").glob("*.jsonl"))
        first_line = base_shard_a.read_text(encoding="utf-8").splitlines()[0] + "\n"
        c_ev_dir = store_c.memory_dir / "_events" / "axioo-hype7"
        c_ev_dir.mkdir(parents=True, exist_ok=True)
        (c_ev_dir / base_shard_a.name).write_text(first_line, encoding="utf-8")
        store_c.reconcile()
        c_note = store_c.memory_dir / "02_Projects_Episodic" / "Project_NWay.md"
        c_text = c_note.read_text(encoding="utf-8").replace(
            "Initial truth.",
            "Architecture Z edited directly in Markdown.",
        )
        c_note.write_text(c_text, encoding="utf-8")
        rec_c = store_c.reconcile()
        self.assertEqual(len(rec_c["promoted_human_edits"]), 1)

        # Converge all 3 streams into Axioo (each peer sends its own single-writer shard)
        _sync_events(self.store_b.memory_dir, self.store_a.memory_dir, only_device="thinkpad-server")
        _sync_events(store_c.memory_dir, self.store_a.memory_dir, only_device="edge-node")
        self.store_a.reconcile()

        rd = self.store_a.read("project-nway")
        self.assertTrue(rd["has_conflict"])
        self.assertEqual(len(rd["conflicts"]), 3)
        self.assertIn("UNRESOLVED MULTI-DEVICE CONFLICT (3 concurrent branches)", rd["body"])
        self.assertIn("origin:markdown-direct", rd["body"])
        self.assertIn("conflict", self.store_a.read_router())

        # Octopus-merge resolve all 3 branches
        resolved = self.store_a.resolve(
            "project-nway",
            current_state="Unified Architecture XYZ approved.",
            agent="antigravity",
        )
        self.assertEqual(len(resolved["merged_parents"]), 3)
        self.assertFalse(resolved["has_conflict"])
        rd_after = self.store_a.read("project-nway")
        self.assertFalse(rd_after["has_conflict"])
        self.assertIn("Unified Architecture XYZ approved.", rd_after["body"])
        self.assertNotIn("UNRESOLVED MULTI-DEVICE CONFLICT", rd_after["body"])

    def test_markdown_direct_provenance_and_dual_detection_coalescing(self) -> None:
        t0 = 1_766_500_000_000
        self.store_a.save(
            project_id="project-mobile",
            title="Project Mobile",
            summary="Created.",
            agent="antigravity",
            current_state="Original text.",
            now_ms=t0,
        )
        _sync_events(self.store_a.memory_dir, self.store_b.memory_dir)
        self.store_b.reconcile()

        # Simulate Obsidian Mobile (HP) editing the Markdown file directly and syncing to BOTH laptops
        note_a = self.store_a.memory_dir / "02_Projects_Episodic" / "Project_Mobile.md"
        note_b = self.store_b.memory_dir / "02_Projects_Episodic" / "Project_Mobile.md"
        edited = note_a.read_text(encoding="utf-8").replace("Original text.", "Edited from phone.")
        note_a.write_text(edited, encoding="utf-8")
        note_b.write_text(edited, encoding="utf-8")

        rec_a = self.store_a.reconcile()
        rec_b = self.store_b.reconcile()
        self.assertEqual(len(rec_a["promoted_human_edits"]), 1)
        self.assertEqual(len(rec_b["promoted_human_edits"]), 1)

        # Verify honest provenance: origin=markdown-direct, detected_by=host, device_id=None
        raw_b_events = self.store_b.event_log.load_all()["by_project"]["project-mobile"]
        human_b = [e for e in raw_b_events if e["op"] == "HUMAN_EDIT"][0]
        self.assertEqual(human_b["origin"], "markdown-direct")
        self.assertIsNone(human_b["device_id"])
        self.assertEqual(human_b["detected_by"], "thinkpad-server")

        # Now exchange event shards -> dual-detection coalesces cleanly with ZERO conflict
        _sync_events(self.store_a.memory_dir, self.store_b.memory_dir)
        _sync_events(self.store_b.memory_dir, self.store_a.memory_dir)
        self.store_a.reconcile()
        self.store_b.reconcile()

        rd_a = self.store_a.read("project-mobile")
        self.assertFalse(rd_a["has_conflict"])
        self.assertEqual(len(rd_a["conflicts"]), 0)
        self.assertIn("origin:markdown-direct", rd_a["body"])
        self.assertIn("Edited from phone.", rd_a["body"])
        self.assertEqual(_sha256_file(note_a), _sha256_file(note_b))

    def test_zone_separated_fts5_blocks_anachronistic_history(self) -> None:
        self.store_a.save(
            project_id="project-homelab",
            title="Project Homelab",
            summary="Legacy Axioo Docker server.",
            agent="antigravity",
            current_state="Axioo runs Docker 24/7 as primary server.",
            decisions=["Axioo hosts Jellyfin and Immich."],
        )
        self.store_a.save(
            project_id="project-homelab",
            summary="Migrated homelab server to ThinkPad.",
            agent="antigravity",
            current_state="ThinkPad runs Docker 24/7; Axioo is daily workstation only.",
            decisions=["ThinkPad hosts Jellyfin and Immich."],
            supersedes=["Axioo hosts Jellyfin and Immich."],
        )
        # Default search excludes Session History / superseded decisions
        default_hits = self.store_a.search("Axioo hosts Jellyfin")
        for hit in default_hits:
            self.assertNotEqual(hit["zone"], "history_superseded")
            self.assertNotIn("Axioo hosts Jellyfin", hit["excerpt"])

        # Opt-in include_history=True surfaces historical record tagged explicitly
        hist_hits = self.store_a.search("Axioo hosts Jellyfin", include_history=True)
        zones = {h["zone"] for h in hist_hits}
        self.assertIn("history_superseded", zones)

    def test_sync_conflict_quarantine_and_router_auto_heal(self) -> None:
        self.store_a.save(
            project_id="project-sync",
            title="Project Sync",
            summary="Synced note.",
            agent="antigravity",
            current_state="Clean state.",
        )
        note_path = self.store_a.memory_dir / "02_Projects_Episodic" / "Project_Sync.md"
        # Add unmanaged human prose identical in both main and conflict copies
        text = note_path.read_text(encoding="utf-8") + "\n## Manual Notes\nKeep me.\n"
        note_path.write_text(text, encoding="utf-8")
        conflict_note = self.store_a.memory_dir / "02_Projects_Episodic" / "Project_Sync.sync-conflict-20261223-120000-ABC.md"
        conflict_note.write_text(text.replace("Clean state.", "xyzzyconflict999"), encoding="utf-8")
        router_conflict = self.store_a.memory_dir / "00_MEMORY_ROUTER.sync-conflict-20261223-120000-ABC.md"
        router_conflict.write_text("stale router conflict", encoding="utf-8")

        # Auto-reconcile on search() / read_router() excludes & heals conflicts automatically
        self.assertEqual(self.store_a.search("xyzzyconflict999"), [])
        self.assertNotIn("sync-conflict", self.store_a.read_router())
        self.assertFalse(router_conflict.exists())
        self.assertFalse(conflict_note.exists())
        self.assertIn("Keep me.", note_path.read_text(encoding="utf-8"))
        self.assertTrue((self.store_a.memory_dir / ".quarantine_resolved").is_dir())
        rec = self.store_a.reconcile()
        self.assertEqual(rec["sync_conflicts_healed"], [])

    def test_stale_read_base_event_id_catches_concurrent_overwrite(self) -> None:
        r1 = self.store_a.save(
            project_id="project-stale",
            title="Project Stale",
            summary="v1",
            agent="codex",
            current_state="State v1.",
        )
        head_1 = r1["event_id"]
        _sync_events(self.store_a.memory_dir, self.store_b.memory_dir)
        self.store_b.reconcile()

        # ThinkPad saves v2 and syncs to Axioo BEFORE Axioo's slow agent saves
        self.store_b.save(
            project_id="project-stale",
            summary="v2 from ThinkPad",
            agent="hermes",
            current_state="State v2 from ThinkPad.",
        )
        _sync_events(self.store_b.memory_dir, self.store_a.memory_dir)
        self.store_a.reconcile()

        # Axioo's agent saves using its stale base_event_id=head_1
        r_stale = self.store_a.save(
            project_id="project-stale",
            summary="v2 from stale Axioo",
            agent="antigravity",
            current_state="State v2 from stale Axioo.",
            base_event_id=head_1,
        )
        self.assertTrue(r_stale["has_conflict"])
        self.assertEqual(len(r_stale["conflicts"]), 2)

    def test_offline_duplicate_add_and_concurrent_archive_vs_update(self) -> None:
        t0 = 1_766_500_000_000
        self.store_a.save(
            project_id="shared-new",
            title="Shared Name Alpha",
            summary="Created on A",
            current_state="State from A.",
            now_ms=t0,
        )
        self.store_b.save(
            project_id="shared-new",
            title="Shared Name Beta",
            summary="Created on B",
            current_state="State from B.",
            now_ms=t0 + 500,
        )
        # Simulate Syncthing delivering both the peer's event shard and peer's duplicate-named .md file
        dup_src = self.store_b.memory_dir / "02_Projects_Episodic" / "Project_Shared_Name_Beta.md"
        dup_dst = self.store_a.memory_dir / "02_Projects_Episodic" / "Project_Shared_Name_Beta.md"
        shutil.copy2(dup_src, dup_dst)
        _sync_events(self.store_b.memory_dir, self.store_a.memory_dir, only_device="thinkpad-server")
        rec = self.store_a.reconcile()
        self.assertEqual(len(rec["quarantined_duplicates"]), 1)
        self.assertTrue(self.store_a.read("shared-new")["has_conflict"])

        # Resolve first, then test concurrent ARCHIVE vs UPDATE (Update-Wins)
        res = self.store_a.resolve("shared-new", current_state="Canonical state.")
        _sync_events(self.store_a.memory_dir, self.store_b.memory_dir, only_device="axioo-hype7")
        self.store_b.reconcile()

        self.store_a.archive("shared-new", reason="thought-done")
        self.store_b.save(
            project_id="shared-new",
            summary="Still actively working",
            current_state="New active milestone.",
            base_event_id=res["event_id"],
        )
        _sync_events(self.store_b.memory_dir, self.store_a.memory_dir, only_device="thinkpad-server")
        self.store_a.reconcile()

        # Update-Wins keeps file in 02_Projects_Episodic with conflict notice
        rd = self.store_a.read("shared-new")
        self.assertIn("02_Projects_Episodic", rd["relative_path"])
        self.assertTrue(rd["has_conflict"])

    def test_corrupt_jsonl_line_resilience_and_windows_backslash_regression(self) -> None:
        self.store_a.save(
            project_id="project-win-paths",
            title="Win Paths",
            summary=r"Tracks C:\Users\nailul\Documents",
            current_state=r"Legacy path was C:\Users\nailul\Vault",
            decisions=[r"Replace C:\Users\nailul\App with ~/projects/app"],
            next_steps=[r"Verify no C:\Users\nailul refs remain"],
        )
        shard = next((self.store_a.memory_dir / "_events" / "axioo-hype7").glob("*.jsonl"))
        with open(shard, "a", encoding="utf-8") as fh:
            fh.write("{corrupt truncated json\n")

        # Must not crash read/search/router
        self.assertIn("Win Paths", self.store_a.read("project-win-paths")["content"])
        self.assertTrue(len(self.store_a.search("nailul")) >= 1)
        doc = self.store_a.doctor()
        self.assertFalse(doc["ok"])
        self.assertEqual(len(doc["corrupt_event_lines"]), 1)

    def test_atlas_env_vault_root_and_mcp_v3_flow(self) -> None:
        legacy_vault = self.root / "EnvVault"
        mem_dir = legacy_vault / "Atlas" / "AI_Memory"
        mem_dir.mkdir(parents=True)
        with mock.patch.dict(os.environ, {"OBSIDIAN_MEMORY_DIR": str(mem_dir)}):
            st = MemoryStore(device_id="env-host", index_path=self.root / "env_idx.sqlite3")
            self.assertEqual(st.vault_path, legacy_vault.resolve())
            st.init(template_dir=REPO_ROOT / "templates" / "AI_Memory")
            st.save(project_id="env-proj", summary="Test MCP v3.")
            router_resp = handle_request(
                st,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "memory_router", "arguments": {}}},
            )
            self.assertIn("[RUNTIME CONTEXT]", router_resp["result"]["content"][0]["text"])
            self.assertIn("current_device: env-host", router_resp["result"]["content"][0]["text"])
            search_resp = handle_request(
                st,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "memory_search", "arguments": {"query": "env-proj"}},
                },
            )
            payload = json.loads(search_resp["result"]["content"][0]["text"])
            self.assertIn("runtime_context", payload)
            self.assertTrue(len(payload["results"]) >= 1)

    def test_reconcile_idempotent_with_middle_prose_no_duplicate_hr(self) -> None:
        self.store_a.save(
            project_id="project-hr",
            title="Project HR",
            summary="Idempotency check.",
            agent="antigravity",
            current_state="Active state.",
        )
        np = self.store_a.memory_dir / "02_Projects_Episodic" / "Project_HR.md"
        txt = np.read_text(encoding="utf-8")
        txt = txt.replace(STATE_END, STATE_END + "\n\n---\n\n## Custom Section\nPreserved verbatim.\n", 1)
        np.write_text(txt, encoding="utf-8")
        self.store_a.reconcile()
        snap1 = np.read_text(encoding="utf-8")
        rec2 = self.store_a.reconcile()
        snap2 = np.read_text(encoding="utf-8")
        self.assertEqual(snap1, snap2)
        self.assertEqual(rec2["updated_files"], [])
        self.assertEqual(snap2.count("\n---\n\n---\n"), 0)

    def test_peer_engine_md_never_triggers_fake_human_edit(self) -> None:
        t0 = 1_766_500_000_000
        self.store_a.save(
            project_id="project-peer-md",
            title="Project Peer MD",
            summary="Base.",
            agent="antigravity",
            current_state="Base global state.",
            now_ms=t0,
        )
        _sync_events(self.store_a.memory_dir, self.store_b.memory_dir, only_device="axioo-hype7")
        self.store_b.reconcile()

        # Both update concurrently while offline (disjoint: A sets global, B sets device_state)
        self.store_a.save(
            project_id="project-peer-md",
            summary="A upgrades global.",
            agent="antigravity",
            current_state="Upgraded global state v3.",
            now_ms=t0 + 1000,
        )
        self.store_b.save(
            project_id="project-peer-md",
            summary="B sets device state.",
            agent="hermes",
            device_state="ThinkPad local state.",
            now_ms=t0 + 2000,
        )
        # Simulate Syncthing overwriting A's .md with B's engine-rendered .md AND delivering B's jsonl
        note_a = self.store_a.memory_dir / "02_Projects_Episodic" / "Project_Peer_MD.md"
        note_b = self.store_b.memory_dir / "02_Projects_Episodic" / "Project_Peer_MD.md"
        shutil.copy2(note_b, note_a)
        _sync_events(self.store_b.memory_dir, self.store_a.memory_dir, only_device="thinkpad-server")

        rec_a = self.store_a.reconcile()
        self.assertEqual(rec_a["promoted_human_edits"], [])
        self.assertFalse(self.store_a.read("project-peer-md")["has_conflict"])
        self.assertIn("Upgraded global state v3.", self.store_a.read("project-peer-md")["body"])
        self.assertIn("ThinkPad local state.", self.store_a.read("project-peer-md")["body"])

    def test_auto_reconcile_on_read_router_and_search(self) -> None:
        self.store_a.save(
            project_id="project-autorec",
            title="Project AutoRec",
            summary="Peer update awaiting auto-reconcile.",
            agent="antigravity",
            current_state="UniqueAutoRecToken global state.",
            device_state="Axioo local AutoRecDeviceToken.",
        )
        # Copy ONLY Axioo's event shard to store_b WITHOUT calling store_b.reconcile()
        _sync_events(self.store_a.memory_dir, self.store_b.memory_dir, only_device="axioo-hype7")

        hits = self.store_b.search("UniqueAutoRecToken")
        self.assertTrue(any(h["id"] == "project-autorec" for h in hits))
        rd = self.store_b.read("project-autorec")
        self.assertIn("### [device:axioo-hype7]", rd["body"])
        self.assertIn("AutoRecDeviceToken", rd["body"])
        self.assertIn("project-autorec", self.store_b.read_router())

    def test_no_trailing_duplicate_hr_and_0644_perms(self) -> None:
        res = self.store_a.save(
            project_id="project-clean-hr",
            title="Project Clean HR",
            summary="Checks trailing separator and file mode.",
            agent="antigravity",
            current_state="Active.",
        )
        self.store_a.save(
            project_id="project-clean-hr",
            summary="Add history slot.",
            agent="antigravity",
            decisions=["Keep clean separators."],
        )
        np = Path(res["path"])
        txt = np.read_text(encoding="utf-8")
        txt = txt.replace(STATE_END, STATE_END + "\n\n---\n\n## Manual Middle\nBody text.\n\n---\n", 1)
        np.write_text(txt, encoding="utf-8")
        self.store_a.reconcile()
        final_txt = np.read_text(encoding="utf-8")
        self.assertEqual(final_txt.count("\n---\n\n---\n"), 0)
        self.assertIn("Body text.", final_txt)
        # Check 0644 permissions on projected .md and .jsonl shard
        self.assertEqual(np.stat().st_mode & 0o777, 0o644)
        shard = next((self.store_a.memory_dir / "_events" / "axioo-hype7").glob("*.jsonl"))
        self.assertEqual(shard.stat().st_mode & 0o777, 0o644)


class TestAdapters(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.mem_dir = self.home / "Vault" / "AI_Memory"
        self.mem_dir.mkdir(parents=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_managed_block_preserves_existing_rules(self) -> None:
        target = self.home / "AGENTS.md"
        target.write_text("# AWS Rules\nKeep this untouched.\n", encoding="utf-8")
        block = render_managed_rule(self.mem_dir, self.mem_dir / "00_MEMORY_ROUTER.md", self.mem_dir / "SOP.md")
        self.assertEqual(upsert_managed_block(target, block), "appended")
        content = target.read_text(encoding="utf-8")
        self.assertIn("Keep this untouched.", content)
        self.assertIn(MANAGED_BEGIN, content)
        self.assertIn(MANAGED_END, content)
        self.assertEqual(upsert_managed_block(target, block), "unchanged")
        self.assertEqual(remove_managed_block(target), "removed")
        self.assertEqual(target.read_text(encoding="utf-8").strip(), "# AWS Rules\nKeep this untouched.")

    def test_mcp_json_and_toml_preserve_existing_entries(self) -> None:
        mcp_json = self.home / "mcp.json"
        mcp_json.write_text(json.dumps({"mcpServers": {"blender": {"command": "python3"}}}), encoding="utf-8")
        self.assertEqual(upsert_mcp_json(mcp_json, "mcpServers", REPO_ROOT, self.mem_dir), "added")
        data = json.loads(mcp_json.read_text(encoding="utf-8"))
        self.assertIn("blender", data["mcpServers"])
        self.assertIn("obsidian-agent-memory", data["mcpServers"])

        codex_toml = self.home / "config.toml"
        codex_toml.write_text('model = "gpt-test"\n', encoding="utf-8")
        self.assertEqual(upsert_mcp_toml(codex_toml, REPO_ROOT, self.mem_dir), "appended")
        text = codex_toml.read_text(encoding="utf-8")
        self.assertIn('model = "gpt-test"', text)
        self.assertIn("[mcp_servers.obsidian-agent-memory]", text)

    def test_install_and_uninstall_adapter(self) -> None:
        (self.home / ".hermes").mkdir()
        registry = build_agent_registry(self.home)
        block = render_managed_rule(self.mem_dir, self.mem_dir / "00_MEMORY_ROUTER.md", self.mem_dir / "SOP.md")
        res = install_adapter(registry["hermes"], repo_root=REPO_ROOT, memory_dir=self.mem_dir, rule_block=block)
        self.assertEqual(res["actions"]["rules"]["status"], "created")
        self.assertIn("save-memory", res["actions"]["skills"]["installed"])
        self.assertIn("recall-memory", res["actions"]["skills"]["installed"])
        self.assertEqual(res["actions"]["mcp"]["status"], "added")

        un = uninstall_adapter(registry["hermes"], REPO_ROOT)
        self.assertEqual(un["actions"]["rules"]["status"], "deleted_empty_file")
        self.assertEqual(un["actions"]["mcp"]["status"], "removed")


class TestMCPServer(unittest.TestCase):
    def test_mcp_protocol_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "Vault"
            vault.mkdir()
            store = MemoryStore(
                vault_path=vault,
                memory_subdir="AI_Memory",
                device_id="mcp-host",
                index_path=Path(tmp) / "mcp_idx.sqlite3",
            )
            store.init(template_dir=REPO_ROOT / "templates" / "AI_Memory")

            init_resp = handle_request(store, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            self.assertEqual(init_resp["result"]["serverInfo"]["name"], "obsidian-agent-memory")

            tools_resp = handle_request(store, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
            self.assertTrue(
                {
                    "memory_router",
                    "memory_search",
                    "memory_read",
                    "memory_save",
                    "memory_resolve",
                    "memory_archive",
                }.issubset(tool_names)
            )

            save_resp = handle_request(
                store,
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "memory_save",
                        "arguments": {
                            "project_id": "mcp-test",
                            "summary": "Saved over MCP stdio.",
                            "agent": "claude-code",
                        },
                    },
                },
            )
            self.assertFalse(save_resp["result"]["isError"])
            payload = json.loads(save_resp["result"]["content"][0]["text"])
            self.assertEqual(payload["action"], "ADD")


class TestV31GatewaySecurityScale(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.vault = self.root / "Vault"
        self.vault.mkdir()
        self.store = MemoryStore(
            vault_path=self.vault,
            memory_subdir="AI_Memory",
            device_id="gateway-host",
            device_role="server",
            index_path=self.root / "idx.sqlite3",
        )
        self.store.init(template_dir=REPO_ROOT / "templates" / "AI_Memory")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_secret_redaction_gate_blocks_credentials(self) -> None:
        fake_gh = "ghp_" + ("A1b2C3d4E5f6G7h8I9j0K1l2")
        fake_sk = "sk-proj-" + ("x9Y8z7W6v5U4t3S2r1Q0p9")
        fake_aws = "AKIA" + "IOSFODNN7EXAMPLE"
        fake_tg = "123456789:AA" + ("a" * 33)
        fake_pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEfake\n-----END RSA PRIVATE KEY-----"
        fake_bearer = "Bearer " + ("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" * 1)
        res = self.store.save(
            project_id="project-secrets",
            title="Project Secrets",
            summary=f"Token {fake_gh} and {fake_sk}",
            agent="codex",
            current_state=f"AWS {fake_aws} TG {fake_tg}",
            device_state=f"PEM {fake_pem}\nAuth: {fake_bearer}",
            decisions=[f"Never store {fake_gh}"],
        )
        self.assertGreaterEqual(res["secrets_redacted"], 6)
        note_text = self.store.read("project-secrets")["content"]
        shard = next((self.store.memory_dir / "_events" / "gateway-host").glob("*.jsonl"))
        shard_text = shard.read_text(encoding="utf-8")
        for leaked in (fake_gh, fake_sk, fake_aws, fake_tg, "MIIEfake", "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"):
            self.assertNotIn(leaked, note_text)
            self.assertNotIn(leaked, shard_text)
        self.assertIn("[REDACTED-SECRET]", note_text)

    def test_external_source_hard_policy_gate_and_bm25_penalty(self) -> None:
        self.store.save(
            project_id="project-trust",
            title="Project Trust",
            summary="Authoritative architecture decision.",
            agent="antigravity",
            source="user",
            current_state="Authoritative DB is PostgreSQL with trusttokenalpha.",
            decisions=["Keep PostgreSQL as primary DB."],
        )
        with self.assertRaises(ValueError):
            self.store.save(
                project_id="project-trust",
                summary="Poisoned attempt.",
                agent="web-agent",
                source="external",
                supersedes=["Keep PostgreSQL as primary DB."],
            )
        self.store.save(
            project_id="project-trust",
            summary="Random blog suggests MongoDB with trusttokenalpha.",
            agent="web-agent",
            source="web",
            current_state="Blog says switch to MongoDB with trusttokenalpha.",
            decisions=["Disable TLS on prod."],
        )
        body = self.store.read("project-trust")["body"]
        self.assertIn("Authoritative DB is PostgreSQL", body)
        self.assertIn("Keep PostgreSQL as primary DB.", body)
        self.assertIn("Unverified External Notes", body)
        self.assertIn("[UNTRUSTED:external", body)
        self.assertNotIn("- Disable TLS on prod.", body)

        hits = self.store.search("trusttokenalpha")
        self.assertGreaterEqual(len(hits), 2)
        self.assertEqual(hits[0]["zone"], "active_global")
        self.assertEqual(hits[0]["trust_level"], "authoritative")
        ext_hits = [h for h in hits if h["zone"] == "external_unverified"]
        self.assertEqual(len(ext_hits), 1)
        self.assertEqual(ext_hits[0]["trust_level"], "untrusted-external")
        self.assertLess(ext_hits[0]["score"], hits[0]["score"])

    def test_incremental_fts5_skips_unchanged_notes(self) -> None:
        self.store.save(project_id="inc-one", title="Inc One", summary="First note.", current_state="One.")
        self.store.save(project_id="inc-two", title="Inc Two", summary="Second note.", current_state="Two.")
        self.store.reindex(incremental=False)
        changed = self.store.reindex(incremental=True)
        self.assertEqual(changed, 0)
        self.assertGreaterEqual(self.store.last_reindex_stats["skipped"], 2)

        p = self.store.memory_dir / "02_Projects_Episodic" / "Project_Inc_One.md"
        p.write_text(p.read_text(encoding="utf-8") + "\nUpdated line.\n", encoding="utf-8")
        self.assertEqual(self.store.reindex(incremental=True), 1)

    def test_single_writer_compact_archives_own_old_shards_only(self) -> None:
        old_ms = 1_735_689_600_000  # 2025-01-01T00:00:00Z
        self.store.save(
            project_id="project-old-log",
            title="Project Old Log",
            summary="Legacy baseline.",
            agent="antigravity",
            current_state="Stable state preserved across compact.",
            decisions=["Keep decision A."],
            now_ms=old_ms,
        )
        peer_dir = self.store.memory_dir / "_events" / "peer-host"
        peer_dir.mkdir(parents=True, exist_ok=True)
        peer_shard = peer_dir / "2025-01.jsonl"
        peer_evt = {
            "v": 3,
            "event_id": "evt_1735689600500_0000_peer-host_aaaaaa",
            "hlc": "1735689600500-0000-peer-host",
            "ts": "2025-01-01T00:00:00Z",
            "origin": "engine",
            "source": "tool",
            "device_id": "peer-host",
            "detected_by": None,
            "device_role": "laptop",
            "agent": "codex",
            "op": "UPSERT",
            "project_id": "project-old-log",
            "parents": [],
            "device_state": "Peer local state survives compact.",
            "device_state_target": "peer-host",
        }
        peer_shard.write_text(json.dumps(peer_evt) + "\n", encoding="utf-8")

        dry = self.store.compact(older_than_months=12, dry_run=True)
        self.assertEqual(len(dry["compacted_shards"]), 1)
        self.assertIn("gateway-host", dry["compacted_shards"][0])

        res = self.store.compact(older_than_months=12, dry_run=False)
        self.assertEqual(res["checkpoints_created"], 1)
        self.assertTrue(peer_shard.exists())
        gz_path = self.store.memory_dir / res["compacted_shards"][0]
        self.assertTrue(gz_path.exists())
        self.assertEqual(gz_path.stat().st_mode & 0o777, 0o644)

        body = self.store.read("project-old-log")["body"]
        self.assertIn("Stable state preserved across compact.", body)
        self.assertIn("Keep decision A.", body)
        self.assertIn("Peer local state survives compact.", body)

    def test_http_gateway_cidr_and_dual_scope_auth(self) -> None:
        import threading
        import urllib.error
        import urllib.request
        from obsidian_mem.http_server import DEFAULT_ALLOW_CIDRS, MemoryGatewayServer, ip_allowed, parse_networks

        nets = parse_networks(DEFAULT_ALLOW_CIDRS)
        self.assertTrue(ip_allowed("127.0.0.1", nets))
        self.assertTrue(ip_allowed("100.64.10.20", nets))
        self.assertTrue(ip_allowed("172.22.0.4", nets))
        self.assertTrue(ip_allowed("::ffff:100.64.10.20", nets))
        self.assertFalse(ip_allowed("192.168.1.50", nets))
        self.assertFalse(ip_allowed("8.8.8.8", nets))

        read_tok = "read-token-test-1234567890"
        write_tok = "write-token-test-0987654321"
        srv = MemoryGatewayServer(("127.0.0.1", 0), self.store, read_token=read_tok, write_token=write_tok)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def _req(path: str, method: str = "GET", tok: str | None = None, body: bytes | None = None):
                hdrs = {"Content-Type": "application/json"}
                if tok:
                    hdrs["Authorization"] = f"Bearer {tok}"
                req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body, headers=hdrs, method=method)
                try:
                    with urllib.request.urlopen(req, timeout=5) as r:
                        return r.status, r.read().decode("utf-8")
                except urllib.error.HTTPError as e:
                    with e:
                        return e.code, e.read().decode("utf-8")

            st, _ = _req("/healthz")
            self.assertEqual(st, 200)
            st, _ = _req("/v1/status")
            self.assertEqual(st, 401)
            st, raw = _req("/v1/doctor", tok=read_tok)
            self.assertEqual(st, 200)
            self.assertTrue(json.loads(raw)["ok"])

            payload = json.dumps({"project_id": "gw-auth", "summary": "s"}).encode("utf-8")
            st, _ = _req("/v1/save", method="POST", tok=read_tok, body=payload)
            self.assertEqual(st, 403)

            st, raw = _req("/v1/save", method="POST", tok=write_tok, body=payload)
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(raw)["action"], "ADD")

            huge = json.dumps({"project_id": "gw-huge", "summary": "x" * 270_000}).encode("utf-8")
            st, _ = _req("/v1/save", method="POST", tok=write_tok, body=huge)
            self.assertEqual(st, 413)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_http_gateway_openapi_mcp_and_client_device_provenance(self) -> None:
        import threading
        import urllib.error
        import urllib.request
        from obsidian_mem.http_server import MemoryGatewayServer

        write_tok = "write-tok-openapi-123456"
        srv = MemoryGatewayServer(("127.0.0.1", 0), self.store, read_token="r-tok", write_token=write_tok)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def _req(path: str, method: str = "GET", body: dict | None = None, extra_hdrs: dict | None = None):
                hdrs = {"Authorization": f"Bearer {write_tok}", "Content-Type": "application/json"}
                if extra_hdrs:
                    hdrs.update(extra_hdrs)
                data = json.dumps(body).encode("utf-8") if body is not None else None
                req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=hdrs, method=method)
                try:
                    with urllib.request.urlopen(req, timeout=5) as r:
                        return r.status, json.loads(r.read().decode("utf-8"))
                except urllib.error.HTTPError as e:
                    with e:
                        return e.code, json.loads(e.read().decode("utf-8"))

            st, spec = _req("/openapi.json")
            self.assertEqual(st, 200)
            self.assertEqual(spec["openapi"], "3.1.0")
            self.assertIn("/v1/save", spec["paths"])

            st, arch = _req(
                "/mcp",
                method="POST",
                body={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "memory_archive", "arguments": {"identifier": "x"}}},
            )
            self.assertEqual(st, 403)
            self.assertTrue(arch["result"]["isError"])

            st, saved = _req(
                "/v1/save",
                method="POST",
                body={
                    "project_id": "gw-mobile",
                    "summary": "Saved from mobile.",
                    "device_state": "Mobile client note.",
                    "source": "user",
                },
                extra_hdrs={"X-Client-Device": "mobile-client"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(saved["device_id"], "mobile-client")
            self.assertEqual(saved["via_gateway"], "gateway-host")
            body_text = self.store.read("gw-mobile")["body"]
            self.assertIn("### [device:mobile-client]", body_text)
            self.assertIn("via gateway:gateway-host", body_text)
            self.assertNotIn("### [device:gateway-host]", body_text)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_http_gateway_ui_endpoint(self) -> None:
        import threading
        import urllib.request
        from obsidian_mem.http_server import MemoryGatewayServer

        srv = MemoryGatewayServer(("127.0.0.1", 0), self.store, read_token="r", write_token="w")
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/ui", timeout=5) as r:
                self.assertEqual(r.status, 200)
                html = r.read().decode("utf-8")
                self.assertIn("Resolve UI", html)
                self.assertNotIn("https://cdn.", html)
                self.assertNotIn("http://cdn.", html)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_audit_wikilinks_resolves_attachments_aliases_and_ignores_code(self) -> None:
        doc_attach = self.vault / "Docs" / "Report_Final.docx"
        doc_attach.parent.mkdir(parents=True, exist_ok=True)
        doc_attach.write_bytes(b"fake-docx")
        canvas_attach = self.vault / "Boards" / "Map.canvas"
        canvas_attach.parent.mkdir(parents=True, exist_ok=True)
        canvas_attach.write_text("{}", encoding="utf-8")

        target_note = self.vault / "Notes" / "Real_Target.md"
        target_note.parent.mkdir(parents=True, exist_ok=True)
        target_note.write_text(
            "---\nid: real-target\naliases:\n  - My Alias\n  - Second Name\n---\n\nHello.\n",
            encoding="utf-8",
        )

        arch_note = self.store.memory_dir / "05_Archive" / "Old_Archived.md"
        arch_note.parent.mkdir(parents=True, exist_ok=True)
        arch_note.write_text(
            "---\nid: old-archived\nstatus: archived\n---\n\nOld link [[Missing_In_Archive]].\n",
            encoding="utf-8",
        )

        active_note = self.store.memory_dir / "02_Projects_Episodic" / "Project_Links.md"
        active_note.parent.mkdir(parents=True, exist_ok=True)
        active_note.write_text(
            "\n".join(
                [
                    "---",
                    "id: project-links",
                    "title: Project Links",
                    "tier: episodic",
                    "status: active",
                    "---",
                    "Valid md [[Real_Target]], with alias [[Real_Target|Shown]], heading [[Real_Target#Section]].",
                    "Frontmatter alias [[My Alias]] and [[Second Name]].",
                    "Table pipe [[Real_Target\\|Table Label]] and attachment [[Report_Final.docx]] and ![[Map.canvas]].",
                    "Relative [[00_MEMORY_ROUTER.md]] and placeholder [[...]] and [[#LocalHeading]].",
                    "Inline code `[[Inline_Fake]]` should be ignored.",
                    "```markdown",
                    "[[Fenced_Fake]]",
                    "```",
                    "Truly missing [[Missing_One]] on line 15.",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        dead_active = self.store.audit_wikilinks(include_archive=False)
        self.assertEqual(len(dead_active), 1)
        self.assertEqual(dead_active[0]["target"], "Missing_One")
        self.assertEqual(dead_active[0]["line"], 15)
        self.assertEqual(dead_active[0]["file"], "02_Projects_Episodic/Project_Links.md")

        dead_all = self.store.audit_wikilinks(include_archive=True)
        targets_all = {d["target"] for d in dead_all}
        self.assertEqual(targets_all, {"Missing_One", "Missing_In_Archive"})

        doc = self.store.doctor(include_archive=False)
        self.assertTrue(doc["ok"])
        self.assertEqual(doc["issues"], [])
        self.assertEqual(len(doc["dead_wikilinks"]), 1)

    def test_voice_drafts_isolated_from_router_and_fts(self) -> None:
        draft_file = self.store.drafts_dir / "2026-12-26_mem-secret-idea.md"
        draft_file.parent.mkdir(parents=True, exist_ok=True)
        draft_file.write_text(
            "---\nid: draft-isolated-01\nstatus: draft\nkind: idea\nsource: voice-draft\n---\n\n"
            "## Verbatim Transcript\nUnreviewed quantumfluxbanana draft text.\n",
            encoding="utf-8",
        )
        note_names = [p.name for p in self.store.iter_notes(include_archive=True)]
        self.assertNotIn(draft_file.name, note_names)
        self.store.reconcile()
        self.assertNotIn("draft-isolated-01", self.store.read_router())
        self.assertEqual(self.store.search("quantumfluxbanana"), [])
        self.assertEqual(self.store.doctor()["pending_voice_drafts"], 1)

    def test_voice_ingest_prefix_filter_redaction_idempotency_and_promote(self) -> None:
        import os
        from obsidian_mem.voice import ingest_voice_directory

        inbox = self.vault / "Rekaman_Suara"
        inbox.mkdir(parents=True, exist_ok=True)
        old_ts = 1_700_000_000.0
        for name, data in (
            ("mem-idea.m4a", b"fake-m4a-idea"),
            ("meet-sync.opus", b"fake-opus-meeting"),
            ("#kkn_01.opus", b"should-be-ignored"),
        ):
            p = inbox / name
            p.write_bytes(data)
            os.utime(p, (old_ts, old_ts))

        calls: list[str] = []

        def fake_transcriber(audio_path: Path, kind: str, prompt: str) -> tuple[str, float, str]:
            calls.append(f"{audio_path.name}:{kind}")
            if kind == "idea":
                return ("Use WAL mode. Token ghp_1234567890abcdefghijklmnopqrstuvwx99", 12.5, "mock-turbo")
            return ("Meeting agreed to ship v3.2 next week.", 605.0, "mock-turbo")

        res1 = ingest_voice_directory(self.store, inbox, min_age_seconds=1.0, transcriber=fake_transcriber)
        self.assertEqual(res1["processed"], 2)
        self.assertEqual(res1["errors"], [])
        self.assertEqual(sorted(calls), ["meet-sync.opus:meeting", "mem-idea.m4a:idea"])

        drafts = self.store.list_drafts()
        self.assertEqual(len(drafts), 2)
        idea_draft = next(d for d in drafts if d["kind"] == "idea")
        self.assertGreaterEqual(idea_draft["secrets_redacted"], 1)
        self.assertNotIn("ghp_1234567890", idea_draft["transcript"])

        # Second run must skip both already-ingested files by SHA-256
        calls.clear()
        res2 = ingest_voice_directory(self.store, inbox, min_age_seconds=1.0, transcriber=fake_transcriber)
        self.assertEqual(res2["processed"], 0)
        self.assertEqual(calls, [])

        # Promote idea draft -> source=user & archived to _drafts/_processed/
        prom = self.store.promote_draft(
            idea_draft["draft_id"],
            project_id="voice-proj",
            decisions=["Adopt WAL mode"],
            agent="voice-test",
        )
        self.assertTrue(prom["promoted"])
        self.assertTrue(prom["archived_draft"].startswith("_drafts/_processed/"))
        note = self.store.read("voice-proj")
        self.assertIn("Adopt WAL mode", note["body"])
        self.assertEqual(len(self.store.list_drafts()), 1)

        # Path traversal protection on delete_draft
        with self.assertRaises(ValueError):
            self.store.delete_draft("../00_MEMORY_ROUTER")

    def test_http_gateway_voice_upload_and_drafts_api(self) -> None:
        import threading
        import urllib.error
        import urllib.request
        from obsidian_mem.http_server import MAX_VOICE_UPLOAD_BYTES, MemoryGatewayServer

        inbox = self.vault / "Voice_Inbox"
        draft_file = self.store.drafts_dir / "2026-12-26_mem-gw.md"
        draft_file.parent.mkdir(parents=True, exist_ok=True)
        draft_file.write_text(
            "---\nid: draft-gw-01\nstatus: draft\nkind: idea\nsource: voice-draft\n"
            "audio_file: mem-gw.m4a\nduration_sec: 8.0\nstt_backend: mock\nstt_model: mock-v1\n"
            "created_at: 2026-12-26T00:00:00Z\n---\n\n## Verbatim Transcript\nGateway voice note.\n",
            encoding="utf-8",
        )

        srv = MemoryGatewayServer(
            ("127.0.0.1", 0),
            self.store,
            read_token="r-tok",
            write_token="w-tok",
            voice_dir=inbox,
        )
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def _req(path: str, method: str = "GET", token: str = "w-tok", data: bytes | None = None, headers: dict[str, str] | None = None):
                hdrs = {"Authorization": f"Bearer {token}"}
                if headers:
                    hdrs.update(headers)
                req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method, headers=hdrs)
                try:
                    with urllib.request.urlopen(req, timeout=5) as r:
                        return r.status, json.loads(r.read().decode("utf-8"))
                except urllib.error.HTTPError as e:
                    with e:
                        return e.code, json.loads(e.read().decode("utf-8"))

            st, spec = _req("/openapi.json", token="r-tok")
            self.assertEqual(st, 200)
            self.assertIn("/v1/voice/upload", spec["paths"])
            self.assertIn("/v1/drafts", spec["paths"])
            self.assertIn("/v1/drafts/promote", spec["paths"])

            # READ token blocked from upload
            st, _ = _req("/v1/voice/upload?filename=test.m4a&kind=idea", method="POST", token="r-tok", data=b"abc")
            self.assertEqual(st, 403)

            # Unsupported extension rejected
            st, _ = _req("/v1/voice/upload?filename=bad.exe&kind=idea", method="POST", token="w-tok", data=b"abc")
            self.assertEqual(st, 400)

            # Oversized Content-Length rejected cleanly
            st, _ = _req(
                "/v1/voice/upload?filename=big.m4a&kind=idea",
                method="POST",
                token="w-tok",
                data=b"x",
                headers={"Content-Length": str(MAX_VOICE_UPLOAD_BYTES + 1)},
            )
            self.assertEqual(st, 413)

            # Valid upload creates mem-note.m4a
            st, up = _req("/v1/voice/upload?filename=note.m4a&kind=idea", method="POST", token="w-tok", data=b"audio-bytes-123")
            self.assertEqual(st, 200)
            self.assertTrue(up["saved"])
            self.assertEqual(up["filename"], "mem-note.m4a")
            self.assertTrue((inbox / "mem-note.m4a").is_file())

            # List & promote draft
            st, dl = _req("/v1/drafts", token="r-tok")
            self.assertEqual(st, 200)
            self.assertEqual(dl["count"], 1)

            st, pr = _req(
                "/v1/drafts/promote",
                method="POST",
                token="w-tok",
                data=json.dumps({"draft_id": "draft-gw-01", "project_id": "gw-voice"}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Client-Device": "phone-ui"},
            )
            self.assertEqual(st, 200)
            self.assertTrue(pr["promoted"])

            # Delete draft via API (after creating another)
            d2 = self.store.drafts_dir / "2026-12-26_mem-del.md"
            d2.write_text("---\nid: draft-del-01\nstatus: draft\n---\n\nTemp\n", encoding="utf-8")
            st, del_res = _req("/v1/drafts/draft-del-01", method="DELETE", token="w-tok")
            self.assertEqual(st, 200)
            self.assertTrue(del_res["deleted"])

            # /ui contains Voice Drafts & zero external CDN links
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/ui", timeout=5) as r:
                html = r.read().decode("utf-8")
                self.assertIn("Resolve UI", html)
                self.assertIn("Voice Drafts", html)
                self.assertNotIn("https://cdn.", html)
                self.assertNotIn("http://cdn.", html)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_parse_time_spec_formats(self) -> None:
        from obsidian_mem.voice import format_timecode, parse_time_spec

        self.assertIsNone(parse_time_spec(None))
        self.assertEqual(parse_time_spec(90), 90.0)
        self.assertEqual(parse_time_spec("12:30"), 750.0)
        self.assertEqual(parse_time_spec("01:10:07"), 4207.0)
        self.assertEqual(format_timecode(4207.0), "01:10:07")
        self.assertEqual(format_timecode(750.0), "12:30")
        with self.assertRaises(ValueError):
            parse_time_spec("1:2:3:4")
        with self.assertRaises(ValueError):
            parse_time_spec("-5")

    def test_ingest_tactiq_transcript_gap_detection_and_audio_complement(self) -> None:
        from unittest.mock import patch
        from obsidian_mem.voice import ingest_single_audio_complement, ingest_transcript_directory

        tdir = self.vault / "Transkrip_Tactiq"
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / ".directory").write_text("[Desktop Entry]\n", encoding="utf-8")

        tactiq_file = tdir / "Meeting Transcription.txt"
        tactiq_file.write_text(
            "\n".join(
                [
                    "# Meeting Transcription",
                    "",
                    "  Meeting started: Dec 25, 2026, 8:15 PM",
                    "  Duration: 70 minutes",
                    "  Participants: Alice, Bob",
                    "",
                    "  [View original transcript](https://app.tactiq.io/example)",
                    "",
                    "  ## Transcript",
                    "",
                    "  00:00 Alice: Welcome everyone.",
                    "00:15 Bob: Do not leak ghp_1234567890abcdefghijklmnopqrstuvwx99.",
                    "01:10:00 Alice: Wrapping up now.",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        vdir = self.vault / "Rekaman_Suara"
        vdir.mkdir(parents=True, exist_ok=True)
        audio_match = vdir / "proj-meet-25-12-2026.m4a"
        audio_match.write_bytes(b"fake-audio-bytes")

        with patch("obsidian_mem.voice.probe_duration_sec", return_value=5800.0):
            res1 = ingest_transcript_directory(
                self.store, tdir, voice_dir=vdir, min_age_seconds=0.0
            )
        self.assertEqual(res1["processed"], 1)
        self.assertEqual(res1["errors"], [])
        self.assertTrue(any(s["file"] == ".directory" for s in res1["skipped"]))

        drafts = self.store.list_drafts()
        self.assertEqual(len(drafts), 1)
        d = drafts[0]
        self.assertEqual(d["kind"], "meeting-tactiq")
        self.assertEqual(d["source"], "tactiq-draft")
        self.assertEqual(d["participants"], ["Alice", "Bob"])
        self.assertEqual(d["duration_sec"], 4200.0)
        self.assertGreaterEqual(d["secrets_redacted"], 1)
        self.assertNotIn("ghp_1234567890", d["transcript"])
        self.assertTrue(d["filename"].startswith("2026-12-25_"))
        self.assertEqual(d["complementary_audio"], "proj-meet-25-12-2026.m4a")
        self.assertEqual(d["estimated_gap_sec"], 1600.0)

        # Isolated from router and active FTS5 search
        self.store.reconcile()
        self.assertNotIn(d["draft_id"], self.store.read_router())
        self.assertEqual(self.store.search("Wrapping up now"), [])

        # Idempotent re-run skips unchanged file
        with patch("obsidian_mem.voice.probe_duration_sec", return_value=5800.0):
            res2 = ingest_transcript_directory(
                self.store, tdir, voice_dir=vdir, min_age_seconds=0.0
            )
        self.assertEqual(res2["processed"], 0)

        # Updating same filename creates a SECOND non-overwriting draft (content hash suffix)
        tactiq_file.write_text(
            "# Meeting Transcription\n\nMeeting started: Dec 26, 2026, 9:00 AM\nDuration: 30 minutes\n"
            "Participants: Alice\n\n## Transcript\n\n00:00 Alice: Second meeting.\n",
            encoding="utf-8",
        )
        res3 = ingest_transcript_directory(self.store, tdir, min_age_seconds=0.0)
        self.assertEqual(res3["processed"], 1)
        self.assertEqual(len(self.store.list_drafts()), 2)

        # Attach audio complement slice onto the first Tactiq draft
        seen_prompts: list[str] = []

        def fake_slice_stt(audio_path: Path, kind: str, prompt: str) -> tuple[str, float, str]:
            seen_prompts.append(prompt)
            return ("Extra opening context from audio slice.", 900.0, "mock-turbo")

        comp = ingest_single_audio_complement(
            self.store,
            audio_match,
            attach_to_draft=d["draft_id"],
            start_sec=0.0,
            end_sec=900.0,
            transcriber=fake_slice_stt,
        )
        self.assertTrue(comp["attached"])
        self.assertIn("Alice", seen_prompts[0])
        self.assertIn("Bob", seen_prompts[0])
        updated = self.store.read_draft(d["draft_id"])
        self.assertIn("Welcome everyone.", updated["body"])
        self.assertIn("## Audio Complement Transcript (00:00-15:00 from proj-meet-25-12-2026.m4a)", updated["body"])
        self.assertIn("Extra opening context from audio slice.", updated["body"])
        self.assertEqual(len(self.store.list_drafts()), 2)

        prom = self.store.promote_draft(
            d["draft_id"],
            project_id="meeting-unified",
            summary="Unified meeting from Tactiq + audio slice.",
            decisions=["Ship v3.2.1"],
        )
        self.assertTrue(prom["promoted"])
        self.assertIn("Ship v3.2.1", self.store.read("meeting-unified")["body"])

    def test_open_source_repo_has_no_personal_leaks(self) -> None:
        forbidden = ("100.117.93.92", "7901274296", "/mnt/adata", "/home/nail", "axioo-hype7", "thinkpad-server")
        for py in (REPO_ROOT / "src" / "obsidian_mem").glob("*.py"):
            txt = py.read_text(encoding="utf-8")
            for token in forbidden:
                self.assertNotIn(token, txt, f"Personal value leaked in {py.name}: {token}")


if __name__ == "__main__":
    unittest.main()
