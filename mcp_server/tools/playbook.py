"""
MCP tool for retrieving curated rule playbooks by task type.

P0-C (rc.5 audit, 2026-05-13): playbooks are now PROJECT-SCOPED first.
The bundled rules under ``mcp_server/data/rules/`` are
Python/pytest-shaped and were being served verbatim to TS/JS/Go
projects, where they're at-best-irrelevant and at-worst-misleading
("use ruff", "run pytest", etc.). The new resolution chain:

1. ``<data_dir>/playbooks/<task_type>/*.md`` — project-specific overrides
2. ``<project_root>/.codevira/playbooks/<task_type>/*.md`` — in-repo
   overrides (committed; team-shared)
3. Bundled defaults — only served when the project's detected language
   matches the playbook's tag, AND only with a clear "this is a generic
   default; consider adding a project-specific playbook" warning.

Step 3 ensures that a TypeScript project asking for ``commit`` no longer
silently gets Python-flavoured rules. Instead it gets either the user's
own playbook or a clear empty-but-actionable response.
"""

from __future__ import annotations

import re
from pathlib import Path

from mcp_server.paths import get_package_data_dir
from mcp_server.storage.atomic import read_text_tolerant

_TASK_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def _rules_dir() -> Path:
    return get_package_data_dir() / "rules"


def _project_playbook_dirs() -> list[Path]:
    """P0-C (rc.5): override locations checked before bundled defaults."""
    dirs: list[Path] = []
    try:
        from mcp_server.paths import get_data_dir, get_project_root

        dirs.append(get_data_dir() / "playbooks")
        dirs.append(get_project_root() / ".codevira" / "playbooks")
    except Exception:
        pass
    return dirs


def _detect_project_language() -> str | None:
    """Read the language detected at init time. Returns None if unavailable."""
    try:
        from mcp_server.paths import get_data_dir
        import yaml

        cfg_path = get_data_dir() / "config.yaml"
        if not cfg_path.is_file():
            return None
        cfg = yaml.safe_load(read_text_tolerant(cfg_path)) or {}
        proj = cfg.get("project", cfg)
        lang = proj.get("language")
        return lang.lower() if isinstance(lang, str) else None
    except Exception:
        return None


# P0-C (rc.5): which bundled playbooks are language-agnostic vs Python-shaped.
# Files NOT in this list are treated as language-specific (currently Python).
_LANGUAGE_AGNOSTIC_RULES: set[str] = {
    "git_commits.md",
    "git-cicd-governance.md",
    "engineering-excellence.md",
    "incremental-updates.md",
    "master_rule.md",
    "multi-language.md",
    "smoke-testing.md",
    "resilience-observability.md",
}

# Task type → relevant rule files (ordered by importance)
# These map common development tasks to the rule files that govern them.
PLAYBOOKS: dict[str, list[str]] = {
    "add_tool": [
        "coding-standards.md",
        "testing-standards.md",
    ],
    "add_service": [
        "coding-standards.md",
        "resilience-observability.md",
    ],
    "add_schema": [
        "coding-standards.md",
        "persistence.md",
    ],
    "debug_pipeline": [
        "resilience-observability.md",
        "coding-standards.md",
    ],
    "commit": [
        "git_commits.md",
        "git-cicd-governance.md",
    ],
    "write_test": [
        "testing-standards.md",
        "smoke-testing.md",
    ],
}


def get_playbook(task_type: str) -> dict:
    """
    Return curated rule content for a specific task type.
    Serves only the relevant 2-3 rule files, not all of them.

    Args:
        task_type: One of add_tool | add_service | add_schema |
                   debug_pipeline | commit | write_test

    Returns:
        Dict with task_type, rules (list of {file, content}), token_note.
    """
    task_type = task_type.lower().strip()
    not_found = {
        "found": False,
        "task_type": task_type,
        "available_task_types": sorted(PLAYBOOKS.keys()),
        "hint": "Use get_node() for file-specific rules embedded in the context graph.",
    }
    # A task type becomes a directory name below, so it must be a plain name.
    if not _TASK_TYPE_RE.match(task_type):
        return not_found

    # P0-C (rc.5): project-scoped overrides first, then language-aware default.
    rules: list[dict] = []
    sources: list[str] = []
    seen_filenames: set[str] = set()

    # 1. Project-specific overrides (~/.codevira/projects/<slug>/playbooks/<task>/
    #    OR <project>/.codevira/playbooks/<task>/). Any task type may have
    #    one — promote_skill_to_playbook writes custom ones here.
    for override_dir in _project_playbook_dirs():
        task_dir = override_dir / task_type
        if task_dir.is_dir():
            for md in sorted(task_dir.glob("*.md")):
                if md.name in seen_filenames:
                    continue
                seen_filenames.add(md.name)
                rules.append(
                    {
                        "file": md.name,
                        "source": "project_override",
                        "content": read_text_tolerant(md).strip(),
                    }
                )
            sources.append(f"project_override({task_dir})")

    if task_type not in PLAYBOOKS and not rules:
        return not_found

    # 2. Bundled defaults — but filter out language-specific rules when the
    #    project's detected language doesn't match.
    # 2026-05-18 v2.1.2 Item 31: per-language variants. For each
    # language-specific rule file (e.g. coding-standards.md), we now look
    # for `<stem>-<language>.md` (e.g. coding-standards-typescript.md)
    # first when the project's language matches. Falls through to the
    # Python-flavoured default for backward compat.
    project_language = _detect_project_language() or "unknown"
    rule_files = PLAYBOOKS.get(task_type, [])
    skipped: list[str] = []
    for filename in rule_files:
        if filename in seen_filenames:
            continue
        is_agnostic = filename in _LANGUAGE_AGNOSTIC_RULES

        # Try the language-suffixed variant first.
        if not is_agnostic and project_language not in (None, "unknown", "python"):
            stem, _dot, ext = filename.rpartition(".")
            if stem and ext:
                suffixed = f"{stem}-{project_language}.{ext}"
                suffixed_path = _rules_dir() / suffixed
                if suffixed_path.exists():
                    rules.append(
                        {
                            "file": suffixed,
                            "source": "bundled_default_per_language",
                            "content": read_text_tolerant(suffixed_path).strip(),
                        }
                    )
                    seen_filenames.add(filename)  # mark Python default as covered
                    continue
                # Fall back to the generic variant if it exists.
                generic_path = _rules_dir() / f"{stem}-generic.{ext}"
                if generic_path.exists():
                    rules.append(
                        {
                            "file": f"{stem}-generic.{ext}",
                            "source": "bundled_default_generic",
                            "content": read_text_tolerant(generic_path).strip(),
                        }
                    )
                    seen_filenames.add(filename)
                    continue

        # Language tagging: assume bundled defaults are Python-shaped unless
        # explicitly marked agnostic. Skip with a clear note when the project
        # isn't Python AND no per-language / generic variant was found above.
        if not is_agnostic and project_language not in (None, "unknown", "python"):
            skipped.append(filename)
            continue
        path = _rules_dir() / filename
        if path.exists():
            rules.append(
                {
                    "file": filename,
                    "source": "bundled_default",
                    "content": read_text_tolerant(path).strip(),
                }
            )
            seen_filenames.add(filename)

    response: dict = {
        "found": bool(rules),
        "task_type": task_type,
        "project_language_detected": project_language,
        "rules": rules,
    }
    if skipped:
        response["skipped_language_specific_rules"] = skipped
        response["warning"] = (
            f"Skipped {len(skipped)} bundled rule(s) "
            f"({', '.join(skipped)}) because they're Python-flavoured and your "
            f"project's detected language is '{project_language}'. To override, "
            f"drop your own playbook files into "
            f"~/.codevira/projects/<slug>/playbooks/{task_type}/ or "
            f"<project>/.codevira/playbooks/{task_type}/."
        )
    if not rules:
        response["hint"] = (
            f"No playbook content for '{task_type}' in this project. The "
            f"bundled defaults are Python-shaped; create your own at "
            f"<project>/.codevira/playbooks/{task_type}/<rule>.md so this tool "
            f"returns rules tailored to your stack."
        )
    elif sources:
        response["note"] = (
            f"Serving {len(rules)} rule file(s) for '{task_type}'. "
            f"Sources: {', '.join(sources) if sources else 'bundled_default'}. "
            f"Project-specific rules under get_node().rules take precedence."
        )
    else:
        response["note"] = (
            f"Serving {len(rules)} bundled rule file(s) for '{task_type}'. "
            f"Add project-specific playbooks at "
            f"<project>/.codevira/playbooks/{task_type}/ to override."
        )
    return response
