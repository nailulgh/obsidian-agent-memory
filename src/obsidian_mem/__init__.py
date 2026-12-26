"""Universal Multi-Agent Obsidian Memory engine (v3.2, zero external dependencies)."""

__version__ = "3.2.1"
APP_NAME = "obsidian-agent-memory"
MANAGED_BEGIN = "<!-- BEGIN OBSIDIAN-AGENT-MEMORY -->"
MANAGED_END = "<!-- END OBSIDIAN-AGENT-MEMORY -->"

# Slot anchors for non-destructive Markdown projection inside memory notes.
STATE_BEGIN = "<!-- BEGIN AI-MEMORY:STATE -->"
STATE_END = "<!-- END AI-MEMORY:STATE -->"
HISTORY_BEGIN = "<!-- BEGIN AI-MEMORY:HISTORY -->"
HISTORY_END = "<!-- END AI-MEMORY:HISTORY -->"
