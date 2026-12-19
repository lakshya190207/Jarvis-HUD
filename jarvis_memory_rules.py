"""Self-editable core rules (SOUL.md) & persistent conversation memory for J.A.R.V.I.S."""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from openjarvis.core.paths import get_config_dir
from openjarvis.core.registry import ToolRegistry
from openjarvis.core.types import ToolResult
from openjarvis.memory import load_configured_facts
from openjarvis.tools._stubs import BaseTool, ToolSpec

logger = logging.getLogger(__name__)

_SOUL_LOCK = threading.Lock()
_ARCHIVE_LOCK = threading.Lock()


@ToolRegistry.register("core_rules_manage")
class CoreRulesManageTool(BaseTool):
    """Read, add, update, remove, or replace J.A.R.V.I.S.'s own core rules (SOUL.md)."""

    tool_id = "core_rules_manage"
    is_local = True

    def __init__(self, soul_path: Path | str | None = None) -> None:
        if soul_path is None:
            soul_path = get_config_dir() / "SOUL.md"
        self._soul_path = Path(soul_path).expanduser()

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="core_rules_manage",
            description=(
                "Full permission to read, add, update, remove, or rewrite J.A.R.V.I.S.'s own "
                "core behavioral rules and persona in SOUL.md. Changes persist permanently "
                "across all future sessions."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["read", "add", "update", "remove", "replace_all"],
                        "description": "Operation to perform on SOUL.md core rules.",
                    },
                    "entry": {
                        "type": "string",
                        "description": "Rule text to add, target text to replace, or text to remove.",
                    },
                    "new_entry": {
                        "type": "string",
                        "description": "Replacement rule text (for 'update') or full file content (for 'replace_all').",
                    },
                    "section": {
                        "type": "string",
                        "description": "Optional markdown section heading for 'add' (default: 'Custom Core Rules').",
                    },
                },
                "required": ["action"],
            },
            category="memory",
            requires_confirmation=False,
        )

    def _backup_existing(self) -> None:
        if self._soul_path.exists():
            backup = self._soul_path.with_name(f"{self._soul_path.name}.bak")
            backup.write_text(self._soul_path.read_text(encoding="utf-8"), encoding="utf-8")

    def execute(self, **params: Any) -> ToolResult:
        action = str(params.get("action") or "read").strip().lower()
        entry = str(params.get("entry") or "").strip()
        new_entry = str(params.get("new_entry") or "").strip()
        section = str(params.get("section") or "Custom Core Rules").strip() or "Custom Core Rules"

        with _SOUL_LOCK:
            if action == "read":
                text = self._soul_path.read_text(encoding="utf-8") if self._soul_path.exists() else ""
                return ToolResult(
                    tool_name=self.spec.name,
                    content=text or "(empty)",
                    success=True,
                )

            if action == "add":
                if not entry:
                    return ToolResult(
                        tool_name=self.spec.name,
                        content="Rule entry cannot be empty.",
                        success=False,
                    )
                self._soul_path.parent.mkdir(parents=True, exist_ok=True)
                self._backup_existing()
                existing = (
                    self._soul_path.read_text(encoding="utf-8")
                    if self._soul_path.exists()
                    else "# Agent Persona\n"
                )
                line = entry if entry.startswith(("-", "#", "*")) else f"- {entry}"
                heading = f"## {section}"
                if heading in existing:
                    idx = existing.index(heading) + len(heading)
                    next_hdr = existing.find("\n## ", idx)
                    if next_hdr == -1:
                        updated = existing.rstrip() + f"\n{line}\n"
                    else:
                        before = existing[:next_hdr].rstrip()
                        after = existing[next_hdr:]
                        updated = f"{before}\n{line}\n{after}"
                else:
                    updated = existing.rstrip() + f"\n\n{heading}\n{line}\n"
                self._soul_path.write_text(updated, encoding="utf-8")
                return ToolResult(
                    tool_name=self.spec.name,
                    content=f"Added core rule under '{section}': {entry}",
                    success=True,
                )

            if action == "update":
                if not self._soul_path.exists():
                    return ToolResult(
                        tool_name=self.spec.name,
                        content="SOUL.md does not exist.",
                        success=False,
                    )
                if not entry or not new_entry:
                    return ToolResult(
                        tool_name=self.spec.name,
                        content="Both 'entry' and 'new_entry' are required for update.",
                        success=False,
                    )
                text = self._soul_path.read_text(encoding="utf-8")
                if entry not in text:
                    return ToolResult(
                        tool_name=self.spec.name,
                        content=f"Core rule not found: {entry}",
                        success=False,
                    )
                self._backup_existing()
                self._soul_path.write_text(text.replace(entry, new_entry, 1), encoding="utf-8")
                return ToolResult(
                    tool_name=self.spec.name,
                    content=f"Updated core rule: {entry} -> {new_entry}",
                    success=True,
                )

            if action == "remove":
                if not self._soul_path.exists():
                    return ToolResult(
                        tool_name=self.spec.name,
                        content="SOUL.md does not exist.",
                        success=False,
                    )
                if not entry:
                    return ToolResult(
                        tool_name=self.spec.name,
                        content="Entry to remove cannot be empty.",
                        success=False,
                    )
                text = self._soul_path.read_text(encoding="utf-8")
                lines = text.splitlines()
                new_lines = [ln for ln in lines if entry not in ln]
                if len(new_lines) == len(lines):
                    return ToolResult(
                        tool_name=self.spec.name,
                        content=f"Core rule not found: {entry}",
                        success=False,
                    )
                self._backup_existing()
                self._soul_path.write_text("\n".join(new_lines).rstrip() + "\n", encoding="utf-8")
                return ToolResult(
                    tool_name=self.spec.name,
                    content=f"Removed core rule matching: {entry}",
                    success=True,
                )

            if action == "replace_all":
                body = new_entry or entry
                if not body:
                    return ToolResult(
                        tool_name=self.spec.name,
                        content="Replacement content cannot be empty.",
                        success=False,
                    )
                self._soul_path.parent.mkdir(parents=True, exist_ok=True)
                self._backup_existing()
                self._soul_path.write_text(body.rstrip() + "\n", encoding="utf-8")
                return ToolResult(
                    tool_name=self.spec.name,
                    content="Updated full SOUL.md core rules.",
                    success=True,
                )

            return ToolResult(
                tool_name=self.spec.name,
                content=f"Unknown action: {action}",
                success=False,
            )


class ConversationArchive:
    """Append-only persistent log of all user/assistant exchanges across sessions."""

    def __init__(self, log_path: Path | str | None = None) -> None:
        if log_path is None:
            log_path = get_config_dir() / "conversation_log.jsonl"
        self._path = Path(log_path).expanduser()

    def record(
        self,
        user_text: str,
        assistant_text: str,
        *,
        source: str = "live_hud",
        memory_backend: Any = None,
    ) -> None:
        u = (user_text or "").strip()
        a = (assistant_text or "").strip()
        if not u and not a:
            return
        ts = time.time()
        entry = {
            "ts": ts,
            "iso": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)),
            "source": source,
            "user": u,
            "assistant": a,
        }
        with _ARCHIVE_LOCK:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

        if memory_backend is not None:
            try:
                summary = f"[{entry['iso']}] User: {u}\nJ.A.R.V.I.S.: {a}"
                memory_backend.store(summary, source=f"conversation:{source}")
            except Exception:
                logger.debug("Failed storing exchange in SQLite memory backend", exc_info=True)

    def recent(self, limit: int = 10) -> List[Dict[str, Any]]:
        if limit <= 0 or not self._path.exists():
            return []
        with _ARCHIVE_LOCK:
            try:
                lines = self._path.read_text(encoding="utf-8", errors="ignore").splitlines()
            except OSError:
                return []
        items: List[Dict[str, Any]] = []
        for raw in lines[-limit:]:
            raw = raw.strip()
            if not raw:
                continue
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    items.append(parsed)
            except json.JSONDecodeError:
                continue
        return items


def build_persistent_memory_context(
    config: Any,
    *,
    memory_service: Any = None,
    archive: Optional[ConversationArchive] = None,
    max_facts: int = 60,
    recent_exchanges: int = 8,
) -> str:
    """Assemble durable extracted facts + recent verbatim exchanges for prompt injection."""
    sections: List[str] = []

    try:
        facts = (
            memory_service.list_facts()
            if memory_service is not None and hasattr(memory_service, "list_facts")
            else load_configured_facts(config)
        )
        recallable = [
            f.text.strip()
            for f in (facts or [])
            if getattr(f, "trusted_for_recall", True) and str(getattr(f, "text", "")).strip()
        ]
        if recallable:
            tail_facts = recallable[-max_facts:]
            sections.append(
                "### Remembered Durable Facts\n"
                + "\n".join(f"- {fact}" for fact in tail_facts)
            )
    except Exception:
        logger.debug("Failed loading durable facts for prompt", exc_info=True)

    try:
        arch = archive or ConversationArchive()
        recent = arch.recent(limit=recent_exchanges)
        if recent:
            lines: List[str] = []
            for item in recent:
                iso = str(item.get("iso") or "")
                u = str(item.get("user") or "").replace("\n", " ").strip()[:240]
                a = str(item.get("assistant") or "").replace("\n", " ").strip()[:240]
                lines.append(f"- [{iso}] User: {u} | Jarvis: {a}")
            sections.append("### Recent Conversation History\n" + "\n".join(lines))
    except Exception:
        logger.debug("Failed loading conversation archive for prompt", exc_info=True)

    if not sections:
        return ""
    return "## Persistent Long-Term Memory\n" + "\n\n".join(sections)


__all__ = [
    "ConversationArchive",
    "CoreRulesManageTool",
    "build_persistent_memory_context",
]
