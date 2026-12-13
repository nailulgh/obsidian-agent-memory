"""Automated tests for obsidian-agent-memory v2.0 (core, adapters, CLI, and MCP stdio)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from obsidian_mem import MANAGED_BEGIN, MANAGED_END  # noqa: E402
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
from obsidian_mem.mcp_server import handle_request  # noqa: E402


class TestMemoryStore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = Path(self.tmp.name) / "MyVault"
        self.vault.mkdir()
        self.store = MemoryStore(vault_path=self.vault, memory_subdir="AI_Memory")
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
        legacy_store = MemoryStore(vault_path=legacy_vault)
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
            store = MemoryStore(vault_path=vault, memory_subdir="AI_Memory")
            store.init(template_dir=REPO_ROOT / "templates" / "AI_Memory")

            init_resp = handle_request(store, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            self.assertEqual(init_resp["result"]["serverInfo"]["name"], "obsidian-agent-memory")

            tools_resp = handle_request(store, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
            self.assertTrue({"memory_router", "memory_search", "memory_read", "memory_save", "memory_archive"}.issubset(tool_names))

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


if __name__ == "__main__":
    unittest.main()
