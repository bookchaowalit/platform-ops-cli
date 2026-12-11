#!/usr/bin/env python3
"""Run an approval-gated handoff loop for any registered Book-* domain.

The workflow reads the workspace registry, the Tasks cell and the local
free-resource catalog. Reports can use a cached knowledge snapshot when a
checkout is unavailable. Writing a handoff requires an owner checkout.

Examples:
    python3 portfolio_domain_loop.py --list
    python3 portfolio_domain_loop.py --all --json
    python3 portfolio_domain_loop.py --domain book-ai --json
    python3 portfolio_domain_loop.py --domain book-sales --write --queue-execution --json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import subprocess
import sys
from dataclasses import dataclass
from http.client import HTTPException
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

WORKFLOW_DIR = Path(__file__).resolve().parent
UTILS_DIR = WORKFLOW_DIR.parent / "utils"
DISCOVERY_DIR = WORKFLOW_DIR.parent / "discovery"
for _path in (UTILS_DIR, DISCOVERY_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import yaml  # noqa: E402

from _env import PROJECT_ROOT, ARCHITECTURE_ROOT, KNOWLEDGE_DOCS_ROOT, KNOWLEDGE_ROOT, SNAPSHOT_STAMP  # noqa: E402
from free_resource import load_registry  # noqa: E402
from task_store import ClientConfigError, open_task_store  # noqa: E402
from workspace_paths import EXTERNAL_WORKSPACE_PATHS, load_workspace_registry, registered_workspace_path  # noqa: E402

AUTOMATION_ID = "portfolio-reader"


CONTRACT = "solo-empire.book-dev-domain-loop.v2"
EXECUTION_CONTRACT = "solo-empire.book-dev-domain-loop-execution.v2"
REGISTRY_PATH = ARCHITECTURE_ROOT / "systems" / "architecture" / "book-dev-domain-workflows.yaml"
FREE_RESOURCE_REGISTRY = ARCHITECTURE_ROOT / "systems" / "cloud-platform" / "free-resource-index.json"
DEFAULT_OUTPUT_ROOT = PROJECT_ROOT / "data" / "runtime" / "agent-loop" / "domains"
RUNNABLE_STATUSES = {"todo", "in_progress", "waiting"}
MAX_CONTEXT_FILES = 8
MAX_STATUS_LINES = 20
MAX_FILE_SCAN = 5000
TASK_DATA_UNAVAILABLE = "Tasks cell read unavailable"


class TaskDataUnavailable(ValueError):
    """A task read failed before a complete result was available."""


@dataclass(frozen=True)
class WorkspaceCatalog:
    root: Path
    entries: dict[str, dict[str, str]]
    provenance: dict[str, Any]

    @property
    def from_snapshot(self) -> bool:
        return self.provenance["kind"] == "snapshot"


def load_portfolio_catalog(*, allow_snapshot: bool = True) -> WorkspaceCatalog:
    # Reports read KNOWLEDGE_DOCS_ROOT (the hosted snapshot unless SOLO_KNOWLEDGE_ROOT is set);
    # writes need the local owner checkout.
    root = (KNOWLEDGE_DOCS_ROOT if allow_snapshot else KNOWLEDGE_ROOT).resolve()
    registry = root / "projects/workspaces.yaml"
    if not registry.is_file():
        if not allow_snapshot:
            raise ValueError("writing a portfolio handoff requires an owner checkout with projects/workspaces.yaml")
        if os.environ.get("SOLO_KNOWLEDGE_ROOT"):
            raise ValueError("SOLO_KNOWLEDGE_ROOT does not contain projects/workspaces.yaml")
    stamp = root / SNAPSHOT_STAMP
    provenance: dict[str, Any] = {"kind": "checkout"}
    if stamp.exists() or stamp.is_symlink():
        if not allow_snapshot:
            raise ValueError("writing a portfolio handoff requires an owner checkout")
        try:
            if not stamp.resolve().is_relative_to(root):
                raise ValueError("snapshot stamp escapes its root")
            metadata = json.loads(stamp.read_text(encoding="utf-8"))
            pulled_at = metadata["pulled_at"]
            if (
                metadata["space"] != "knowledge-base" or type(pulled_at) not in (int, float)
                or not math.isfinite(pulled_at) or pulled_at <= 0
            ):
                raise ValueError("invalid snapshot stamp")
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            raise ValueError("knowledge snapshot is unavailable or invalid; refresh it or set SOLO_KNOWLEDGE_ROOT") from None
        provenance = {
            "kind": "snapshot", "pulled_at": pulled_at,
            "stale": datetime.now(timezone.utc).timestamp() - pulled_at > 24 * 3600,
        }
    if not registry.resolve().is_relative_to(root) or not registry.is_file():
        raise ValueError("workspace catalog projects/workspaces.yaml is unavailable within the selected knowledge root")
    try:
        entries = load_workspace_registry(registry)
    except yaml.YAMLError:
        raise ValueError("the selected workspace catalog contains invalid YAML") from None
    return WorkspaceCatalog(root, {row["slug"]: row for row in entries}, provenance)


def _clean(value: Any, limit: int = 320) -> str:
    return " ".join(str(value or "").split())[:limit].rstrip()


def _path_label(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(PROJECT_ROOT.resolve()))
    except ValueError:
        return str(path)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _as_string_list(value: Any, field: str, context: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError(f"{context}: {field} must be a list of non-empty strings")
    return [item.strip() for item in value]


def load_workflow_registry(path: Path = REGISTRY_PATH) -> dict[str, Any]:
    """Load and validate the human-editable domain adapter registry."""

    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"cannot read domain workflow registry {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("version") != 2:
        raise ValueError("domain workflow registry must be a version 2 mapping")
    packs = data.get("capability_packs")
    defaults = data.get("group_defaults")
    overrides = data.get("domain_overrides")
    if not isinstance(packs, dict) or not packs:
        raise ValueError("domain workflow registry must contain capability_packs")
    if not isinstance(defaults, dict) or not defaults:
        raise ValueError("domain workflow registry must contain group_defaults")
    if not isinstance(overrides, dict):
        raise ValueError("domain workflow registry domain_overrides must be a mapping")

    normalized_packs: dict[str, dict[str, Any]] = {}
    for pack_id, pack in packs.items():
        context = f"capability pack {pack_id}"
        if not isinstance(pack_id, str) or not pack_id.strip() or not isinstance(pack, dict):
            raise ValueError(f"{context} must be a mapping with a non-empty id")
        name = pack.get("name")
        workflow_id = pack.get("workflow_id")
        objective = pack.get("objective")
        if not all(isinstance(value, str) and value.strip() for value in (name, workflow_id, objective)):
            raise ValueError(f"{context}: name, workflow_id, and objective are required strings")
        stages = _as_string_list(pack.get("stages", []), "stages", context)
        evidence = _as_string_list(pack.get("evidence", []), "evidence", context)
        tools = pack.get("tools", [])
        if not isinstance(tools, list):
            raise ValueError(f"{context}: tools must be a list")
        normalized_tools: list[dict[str, str]] = []
        seen_tool_ids: set[str] = set()
        for tool_index, tool in enumerate(tools, 1):
            tool_context = f"{context} tool {tool_index}"
            if not isinstance(tool, dict):
                raise ValueError(f"{tool_context} must be a mapping")
            tool_id, purpose = tool.get("id"), tool.get("purpose")
            if not isinstance(tool_id, str) or not tool_id.strip() or not isinstance(purpose, str) or not purpose.strip():
                raise ValueError(f"{tool_context}: id and purpose are required strings")
            tool_id = tool_id.strip()
            if tool_id in seen_tool_ids:
                raise ValueError(f"{context}: duplicate tool id {tool_id!r}")
            seen_tool_ids.add(tool_id)
            normalized_tools.append({"id": tool_id, "purpose": _clean(purpose, 180)})
        normalized_packs[pack_id.strip()] = {
            "id": pack_id.strip(), "name": name.strip(), "workflow_id": workflow_id.strip(),
            "objective": _clean(objective, 240), "stages": stages, "evidence": evidence,
            "tools": normalized_tools,
        }

    normalized_defaults: dict[str, list[str]] = {}
    for group, pack_ids in defaults.items():
        if not isinstance(group, str) or not group.strip():
            raise ValueError("group_defaults keys must be non-empty strings")
        values = _as_string_list(pack_ids, "group_defaults", f"group {group}")
        unknown = [pack_id for pack_id in values if pack_id not in normalized_packs]
        if unknown:
            raise ValueError(f"group {group}: unknown capability packs: {', '.join(unknown)}")
        normalized_defaults[group.strip()] = values

    normalized_overrides: dict[str, dict[str, Any]] = {}
    for slug, override in overrides.items():
        context = f"domain override {slug}"
        if not isinstance(slug, str) or not slug.strip() or not isinstance(override, dict):
            raise ValueError(f"{context} must be a mapping with a non-empty slug")
        pack_ids = _as_string_list(override.get("packs", []), "packs", context)
        unknown = [pack_id for pack_id in pack_ids if pack_id not in normalized_packs]
        if unknown:
            raise ValueError(f"{context}: unknown capability packs: {', '.join(unknown)}")
        normalized_overrides[slug.strip()] = {
            "packs": pack_ids,
            "task_projects": _as_string_list(override.get("task_projects", []), "task_projects", context),
            "task_project_prefixes": _as_string_list(
                override.get("task_project_prefixes", []), "task_project_prefixes", context
            ),
            "title_prefixes": _as_string_list(override.get("title_prefixes", []), "title_prefixes", context),
        }
    return {
        "version": 2,
        "contract": data.get("contract", CONTRACT),
        "capability_packs": normalized_packs,
        "group_defaults": normalized_defaults,
        "domain_overrides": normalized_overrides,
    }


def _profile_map(registry: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return registry.get("domain_overrides", {})


def list_domains(registry: dict[str, Any] | None = None, *, catalog: WorkspaceCatalog | None = None) -> list[dict[str, Any]]:
    """List every active workspace and its composed capability packs."""

    registry = registry or load_workflow_registry()
    catalog = catalog or load_portfolio_catalog()
    result = []
    for record in catalog.entries.values():
        if record["status"] != "active":
            continue
        profile = load_profile(record["slug"], registry, catalog=catalog)
        result.append(
            {
                "slug": record["slug"], "name": record["name"], "bu": record["bu"],
                "group": record["group"], "path": record["path"], "adapter": profile["adapter"],
                "capability_packs": profile["capability_packs"], "workflow_id": profile["workflow_id"],
            }
        )
    return result


def load_profile(
    slug: str, registry: dict[str, Any] | None = None, *, catalog: WorkspaceCatalog | None = None,
) -> dict[str, Any]:
    """Compose a domain profile from workspace group defaults and small overrides."""

    slug = (slug or "").strip()
    if not slug:
        raise ValueError("domain slug must not be empty")
    catalog = catalog or load_portfolio_catalog()
    if slug not in catalog.entries:
        raise ValueError(f"unknown workspace slug {slug!r}")
    record = catalog.entries[slug]
    if record["status"] != "active":
        raise ValueError(f"workspace {slug!r} is registered as planned, not active")
    registry = registry or load_workflow_registry()
    override = _profile_map(registry).get(slug, {})
    pack_ids = override.get("packs") or registry["group_defaults"].get(record["group"], ["knowledge"])
    packs = [registry["capability_packs"][pack_id] for pack_id in pack_ids]
    stages: list[str] = []
    evidence: list[str] = []
    tools: list[dict[str, str]] = []
    seen_tools: set[str] = set()
    for pack in packs:
        for stage in pack["stages"]:
            if stage not in stages:
                stages.append(stage)
        for item in pack["evidence"]:
            if item not in evidence:
                evidence.append(item)
        for tool in pack["tools"]:
            if tool["id"] not in seen_tools:
                tools.append(dict(tool))
                seen_tools.add(tool["id"])
    profile = {
        "slug": slug, "name": record["name"], "task_projects": [slug],
        "task_project_prefixes": [], "title_prefixes": [f"[{record['name']}]"],
        "capability_packs": [pack["id"] for pack in packs], "pack_names": [pack["name"] for pack in packs],
        "workflow_id": "+".join(pack["workflow_id"] for pack in packs),
        "workflow_objective": " / ".join(pack["objective"] for pack in packs),
        "workflow_stages": stages, "evidence_patterns": evidence, "tools": tools,
        "adapter": "composed",
    }
    for key in ("task_projects", "task_project_prefixes", "title_prefixes"):
        if key in override and override[key]:
            profile[key] = list(override[key])
    profile.update(
        {
            "bu": record["bu"],
            "group": record["group"],
            "path": record["path"],
            "status": record["status"],
        }
    )
    return profile


def task_matches_profile(task: dict[str, Any], profile: dict[str, Any]) -> bool:
    title = str(task.get("title") or "").casefold()
    project = str(task.get("project") or "").casefold()
    exact_projects = {value.casefold() for value in profile.get("task_projects", [])}
    project_prefixes = [value.casefold() for value in profile.get("task_project_prefixes", [])]
    title_prefixes = [value.casefold() for value in profile.get("title_prefixes", [])]
    return (
        project in exact_projects
        or any(project.startswith(prefix) for prefix in project_prefixes)
        or any(title.startswith(prefix) for prefix in title_prefixes)
    )


def _read_task_rows() -> list[dict[str, Any]]:
    try:
        store = open_task_store(None, AUTOMATION_ID)
        tasks = store.list(include_archived=True)
    except (RuntimeError, ClientConfigError, OSError, HTTPException, json.JSONDecodeError) as exc:
        raise TaskDataUnavailable(TASK_DATA_UNAVAILABLE) from exc
    status_rank = {"in_progress": 0, "todo": 1, "waiting": 2, "blocked": 3}
    rows = [
        task for task in tasks
        if task["status"] not in ("done", "cancelled")
    ]
    rows.sort(key=lambda task: (
        status_rank.get(task["status"], 4),
        task["priority"] is not None, task["priority"] if task["priority"] is not None else 0,
        task["due_date"] is None, task["due_date"] or "",
        task["id"],
    ))
    return rows


def load_domain_tasks(profile: dict[str, Any], *, rows: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    fields = ("id", "title", "description", "status", "priority", "project", "due_date", "updated_at", "parent_task_id")
    return [
        {field: task[field] for field in fields}
        for task in (_read_task_rows() if rows is None else rows) if task_matches_profile(task, profile)
    ]


def _run_git_status(project_root: Path, relative_path: str) -> tuple[str, list[str], str | None]:
    try:
        result = subprocess.run(
            [
                "git", "--no-optional-locks", "-C", str(project_root), "status", "--porcelain=v1",
                "--untracked-files=normal", "--", relative_path,
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "unreadable", [], _clean(exc, 180)
    if result.returncode:
        return "unreadable", [], _clean(result.stderr, 180) or "git_status_failed"
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    return ("dirty" if lines else "clean"), lines[:MAX_STATUS_LINES], None


def inspect_workspace(
    workspace_root: Path, project_root: Path = PROJECT_ROOT, *,
    source: str = "checkout", reference: str | None = None,
) -> dict[str, Any]:
    """Collect bounded evidence without entering or modifying a workspace."""

    resolved_root = workspace_root.resolve()
    resolved_project_root = project_root.resolve()
    projects = resolved_project_root / "projects"
    if source != "local_tree" and not (resolved_root != projects and resolved_root.is_relative_to(projects)):
        raise ValueError("domain workspace must stay within the selected knowledge projects directory")
    label = reference if reference is not None else _path_label(resolved_root)
    if not resolved_root.is_dir():
        return {
            "path": label, "state": "missing", "exists": False,
            "readme": False, "file_count": 0, "top_level_directories": [],
            "git_status": [], "error_class": "workspace_missing",
        }

    if source == "checkout" and (resolved_project_root / ".git").exists():
        state, status_lines, error = _run_git_status(
            resolved_project_root, resolved_root.relative_to(resolved_project_root).as_posix(),
        )
    else:
        state, status_lines, error = ("unversioned" if source == "checkout" else source), [], None
    file_count = 0
    ignored = {".git", "node_modules", ".next", "dist", "build", "coverage"}
    for directory, subdirs, files in os.walk(resolved_root):
        folder = Path(directory)
        subdirs[:] = [name for name in subdirs if name not in ignored and not (folder / name).is_symlink()]
        for name in files:
            path = folder / name
            if name not in ignored and path.resolve().is_relative_to(resolved_root) and path.is_file():
                file_count += 1
                if file_count >= MAX_FILE_SCAN:
                    break
        if file_count >= MAX_FILE_SCAN:
            break
    return {
        "path": label, "state": state, "exists": True,
        "readme": (resolved_root / "README.md").is_file()
        and (resolved_root / "README.md").resolve().is_relative_to(resolved_root),
        "file_count": file_count, "file_scan_truncated": file_count >= MAX_FILE_SCAN,
        "top_level_directories": sorted(
            path.name for path in resolved_root.iterdir()
            if path.name != ".git" and not path.is_symlink() and path.is_dir()
        )[:40],
        "git_status": status_lines, "error_class": error,
    }


def recommend_tools(
    profile: dict[str, Any], free_registry: dict[str, Any], *, max_tools: int = 5
) -> tuple[list[dict[str, Any]], list[str]]:
    """Resolve curated free/open resources without making network calls."""

    resources = {item["id"]: item for item in free_registry.get("resources", [])}
    selected: list[dict[str, Any]] = []
    missing: list[str] = []
    for tool in profile.get("tools", [])[:max_tools]:
        resource = resources.get(tool["id"])
        if resource is None or resource.get("access_model") == "trial-credit":
            missing.append(tool["id"])
            continue
        selected.append(
            {
                "id": resource["id"], "name": resource["name"],
                "category": resource["category"], "access_model": resource["access_model"],
                "requires_account": resource["requires_account"],
                "official_url": resource["official_url"], "access_url": resource["access_url"],
                "purpose": tool["purpose"], "free_notes": resource["free_notes"],
                "limits": resource["limits"],
            }
        )
    return selected, missing


def _context_files(
    profile: dict[str, Any], workspace: dict[str, Any], *,
    workspace_root: Path | None = None, knowledge_root: Path = KNOWLEDGE_ROOT,
) -> list[str]:
    root = (workspace_root or (PROJECT_ROOT / workspace["path"])).resolve()
    candidates = []
    for evidence in ("README.md", *profile.get("evidence_patterns", [])):
        path = root / evidence
        if not path.resolve().is_relative_to(root):
            continue
        if path.is_file():
            candidates.append(f"{workspace['path']}/{evidence}")
        elif path.is_dir():
            candidates.append(f"{workspace['path']}/{evidence}/")
    candidates.extend(
        reference for base, reference in (
            (knowledge_root, "projects/workspaces.yaml"),
            (ARCHITECTURE_ROOT, "docs/WORKSPACE-LOCATION-MAP.md"),
            (ARCHITECTURE_ROOT, "systems/cloud-platform/free-resource-index.json"),
        ) if (base / reference).is_file() and (base / reference).resolve().is_relative_to(base.resolve())
    )
    return list(dict.fromkeys(candidates))[:MAX_CONTEXT_FILES]


def _task_payload(task: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": task.get("id"), "title": _clean(task.get("title")),
        "description": _clean(task.get("description"), 600), "status": task.get("status"),
        "priority": task.get("priority"), "project": _clean(task.get("project"), 120),
        "due_date": task.get("due_date"), "updated_at": task.get("updated_at"),
    }


def build_candidate(
    task: dict[str, Any], profile: dict[str, Any], workspace: dict[str, Any], tools: list[dict[str, Any]],
    *, context_files: list[str] | None = None,
) -> dict[str, Any]:
    task_payload = _task_payload(task)
    reference_only = workspace.get("read_only", False)
    return {
        "task": task_payload, "domain": profile["slug"],
        "target": {
            "kind": "workspace_reference" if reference_only else "workspace",
            "path": workspace["path"], "state": workspace["state"],
        },
        "workspace": workspace,
        "recommendation": (
            "Select the owner checkout before working on this candidate." if reference_only else
            "Inspect the domain workspace, then implement one bounded task inside it. "
            "Use shared infra only through an explicitly approved cross-domain task."
        ),
        "context_files": _context_files(profile, workspace) if context_files is None else context_files,
        "recommended_tools": [tool["id"] for tool in tools],
        "verification": [
            "Capture the exact domain-specific verification command and output.",
            "Check the final diff against the task acceptance evidence.",
            "Record blockers or missing external access instead of guessing.",
        ],
        "approval_gate": [
            "No external message, SaaS provisioning, spending, publish, delete, or production change without owner approval.",
            "No task status update, commit, push, merge, or deployment from the discovery workflow.",
        ],
        "agent_prompt": (
            f"ใช้ {workspace['path']} เป็นพาธอ้างอิง แล้วตรวจ checkout ของเจ้าของก่อนเริ่มงาน" if reference_only else
            f"ทำงานเฉพาะ task #{task_payload['id']} ใน domain {profile['slug']} "
            f"ภายใต้ {workspace['path']} อ่าน context files ก่อนแก้ไข "
            "ตรวจสถานะอีกครั้ง รักษางานที่ไม่เกี่ยวข้อง รัน verification ที่เหมาะสม "
            "และหยุดก่อน action ที่ต้องอนุมัติ"
        ),
        "source": "open_task",
    }


def build_report(
    profile: dict[str, Any], tasks: list[dict[str, Any]] | None, workspace: dict[str, Any],
    tools: list[dict[str, Any]], *, missing_tool_ids: Iterable[str] = (),
    generated_at: str | None = None, max_tasks: int = 5, context_files: list[str] | None = None,
) -> dict[str, Any]:
    missing = list(missing_tool_ids)
    task_data_available = tasks is not None
    tasks = tasks or []
    runnable = [task for task in tasks if task.get("status") in RUNNABLE_STATUSES]
    candidates = [
        build_candidate(task, profile, workspace, tools, context_files=context_files)
        for task in runnable[:max_tasks]
    ]
    report = {
        "contract": CONTRACT, "generated_at": generated_at or _now_iso(),
        "status": "ok" if task_data_available else "partial",
        "domain": {
            "slug": profile["slug"], "name": profile["name"], "bu": profile["bu"],
            "group": profile["group"], "adapter": profile["adapter"], "workspace": profile["path"],
            "capability_packs": profile["capability_packs"], "workflow_id": profile["workflow_id"],
        },
        "source": {
            "task_store": "tasks cell API", "workspace_registry": "projects/workspaces.yaml",
            "free_resource_registry": "systems/cloud-platform/free-resource-index.json",
            "task_selection": "explicit project or title-prefix adapter match",
        },
        "summary": {
            "open_task_count": len(tasks) if task_data_available else None,
            "runnable_task_count": len(runnable) if task_data_available else None,
            "blocked_task_count": (
                sum(task.get("status") == "blocked" for task in tasks) if task_data_available else None
            ),
            "candidate_count": len(candidates), "tool_recommendation_count": len(tools),
            "missing_tool_id_count": len(missing),
        },
        "workspace": {**workspace, "context_files": context_files or []},
        "tool_recommendations": tools, "missing_tool_ids": missing,
        "candidates": candidates,
        "workflow": {
            "id": profile["workflow_id"],
            "objective": profile["workflow_objective"],
            "stages": profile["workflow_stages"],
            "capability_packs": profile["capability_packs"],
            "moves": [
                "domain_selection", "bounded_task_discovery", "workspace_evidence",
                "free_tool_recommendation", "optional_execution_ticket",
                "human_approved_execution", "independent_verification",
            ],
            "ai_provider_call": False, "external_write": False,
        },
        "policy": {
            "read_only_discovery": True, "workspace_writes_by_workflow": False,
            "task_database_writes": False, "external_saas_provisioning": False,
            "trial_credit_resources_excluded": True, "automatic_status_updates": False,
            "human_approval_required_for_irreversible_actions": True, "max_tasks_per_run": max_tasks,
        },
        "next_action": (
            "ตรวจ checkout ของเจ้าของ workspace ก่อนจัดทำ execution ticket" if workspace.get("read_only") else
            f"อ่าน candidate แรกของ {profile['slug']} แล้วทำงานเฉพาะใน {profile['path']} "
            "พร้อมตรวจ official terms ของ tool ก่อนเปิดใช้"
        ),
    }
    if not task_data_available:
        report["task_data_error"] = TASK_DATA_UNAVAILABLE
        report["next_action"] = "ตรวจการเชื่อมต่อ Tasks API ก่อนจัดทำ execution ticket"
    return report


def render_markdown(report: dict[str, Any]) -> str:
    summary, domain = report["summary"], report["domain"]
    open_tasks = (
        f"**{summary['open_task_count']}** ({summary['blocked_task_count']} blocked)"
        if summary["open_task_count"] is not None else "unavailable"
    )
    lines = [
        f"# Book Dev Domain Loop — {domain['slug']}", "",
        "> Handoff นี้สร้างจาก task database, workspace registry และ free-resource registry แบบ local",
        "> ไม่อนุญาตให้ workflow แก้ไฟล์, เปลี่ยน task, provision SaaS, ส่งข้อความ หรือ deploy อัตโนมัติ",
        "", f"Generated: `{report['generated_at']}`  ", f"Contract: `{report['contract']}`  ",
        f"Workspace: `{domain['workspace']}` (`{domain['adapter']}` adapter)", "",
        "## Workflow lane",
        "",
        f"- Workflow: `{report['workflow']['id']}`",
        f"- Capability packs: {', '.join(f'`{item}`' for item in report['workflow']['capability_packs'])}",
        f"- Stages: {' → '.join(report['workflow']['stages'])}",
        f"- Objective: {report['workflow']['objective']}",
        "",
        "## สรุป", "", f"- Open tasks: {open_tasks}",
        f"- Candidates: **{summary['candidate_count']}**",
        f"- OSS/free recommendations: **{summary['tool_recommendation_count']}**", "",
        "## Workspace evidence", "", f"- State: `{report['workspace']['state']}`",
        f"- README: `{report['workspace']['readme']}`", f"- Files observed: `{report['workspace']['file_count']}`",
        f"- Git status lines: `{len(report['workspace'].get('git_status') or [])}`", "",
        "## OSS / free-tier recommendations", "",
        "รายการนี้เป็นข้อเสนอจาก registry ภายใน ไม่ใช่การยืนยันราคา/โควตาปัจจุบัน; ตรวจ official terms ก่อนใช้",
    ]
    if report["tool_recommendations"]:
        for tool in report["tool_recommendations"]:
            account = "ต้องมีบัญชี" if tool["requires_account"] else "ไม่ต้องมีบัญชี"
            lines.extend(
                [
                    f"- **{tool['name']}** (`{tool['access_model']}`, {account}) — {tool['purpose']}",
                    f"  Official: {tool['official_url']} | Access: {tool['access_url']}",
                    f"  ข้อจำกัด: {tool['limits']}",
                ]
            )
    else:
        lines.append("- ไม่มีรายการ tool ที่ resolve ได้จาก free-resource registry")
    lines.extend(["", "## Candidate queue", ""])
    if report.get("status") == "partial":
        lines.append("_ยังประเมินรายการงานไม่ได้_")
    elif not report["candidates"]:
        lines.append("_ไม่พบ runnable task ที่ match กับ domain adapter นี้_\n")
    else:
        for index, candidate in enumerate(report["candidates"], 1):
            task = candidate["task"]
            lines.extend(
                [
                    f"### {index}. #{task['id']} P{task['priority']} — {task['title']}", "",
                    f"- Status: `{task['status']}`", f"- Target: `{candidate['target']['path']}` (`{candidate['target']['state']}`)",
                    f"- Recommendation: {candidate['recommendation']}",
                    f"- Context: {', '.join(f'`{item}`' for item in candidate['context_files']) or 'none found'}", "",
                ]
            )
    lines.extend(
        [
            "## Safety", "", "1. ทำทีละ candidate และอยู่ใน workspace ที่ระบุ",
            "2. อ่าน context และตรวจ dirty work ก่อนแก้ไข",
            "3. หยุดก่อนส่งข้อความ, ใช้ credential, เปิด SaaS, ใช้เงินจริง, publish, deploy, commit หรือ push",
            "", f"Next action: {report['next_action']}", "",
        ]
    )
    return "\n".join(lines)


def write_outputs(report: dict[str, Any], output_dir: Path) -> dict[str, str]:
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path, markdown_path, state_path = output_dir / "latest.json", output_dir / "latest.md", output_dir / "state.json"
    report["outputs"] = {"json": _path_label(json_path), "markdown": _path_label(markdown_path), "state": _path_label(state_path)}
    payload = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    json_path.write_text(payload, encoding="utf-8")
    markdown_path.write_text(render_markdown(report), encoding="utf-8")
    state_path.write_text(
        json.dumps(
            {
                "contract": f"{CONTRACT}-state", "last_run_at": report["generated_at"],
                "latest_json": report["outputs"]["json"], "latest_markdown": report["outputs"]["markdown"],
                "sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
            }, ensure_ascii=False, indent=2
        ) + "\n", encoding="utf-8"
    )
    return report["outputs"]


def build_all_report(reports: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Build a compact portfolio index from per-domain read-only reports."""

    items = []
    for report in reports:
        domain, summary = report["domain"], report["summary"]
        items.append(
            {
                "slug": domain["slug"], "name": domain["name"], "group": domain["group"],
                "workspace": domain["workspace"], "capability_packs": domain["capability_packs"],
                "workflow_id": domain["workflow_id"], "workspace_state": report["workspace"]["state"],
                "candidate_count": summary["candidate_count"],
                "tool_recommendation_count": summary["tool_recommendation_count"],
                "blocked_task_count": summary["blocked_task_count"],
            }
        )
    items.sort(key=lambda item: item["slug"])
    blocked_counts = [item["blocked_task_count"] for item in items]
    partial = None in blocked_counts
    index = {
        "contract": f"{CONTRACT}-all",
        "generated_at": _now_iso(),
        "status": "partial" if partial else "ok",
        "summary": {
            "domain_count": len(items),
            "candidate_count": sum(item["candidate_count"] for item in items),
            "tool_recommendation_count": sum(item["tool_recommendation_count"] for item in items),
            "blocked_task_count": None if partial else sum(blocked_counts),
            "clean_workspace_count": sum(item["workspace_state"] == "clean" for item in items),
            "dirty_workspace_count": sum(item["workspace_state"] == "dirty" for item in items),
        },
        "domains": items,
        "policy": {
            "read_only_discovery": True,
            "external_saas_provisioning": False,
            "execution_ticket_mode": "one domain at a time; use --domain with --queue-execution",
        },
        "next_action": "เลือก domain เดียวเพื่อ queue execution ticket หลัง review portfolio index",
    }
    if partial:
        index["task_data_error"] = TASK_DATA_UNAVAILABLE
        index["next_action"] = "ตรวจการเชื่อมต่อ Tasks API ก่อนจัดทำ execution ticket"
    return index


def render_all_markdown(index: dict[str, Any]) -> str:
    summary = index["summary"]
    lines = [
        "# Book Dev Domain Portfolio Index", "",
        "> ภาพรวมของ active Book-* workspaces ทั้งหมดจาก composed domain adapters",
        "> การรัน `--all` ไม่ queue execution ticket และไม่ทำ external write", "",
        f"Generated: `{index['generated_at']}`  ", f"Contract: `{index['contract']}`", "",
        "## Summary", "",
        f"- Domains: **{summary['domain_count']}**",
        f"- Candidates: **{summary['candidate_count']}**",
        f"- Tool recommendations: **{summary['tool_recommendation_count']}**",
        f"- Workspaces: **{summary['clean_workspace_count']} clean / {summary['dirty_workspace_count']} dirty**", "",
        "## Domains", "", "| Domain | Packs | Candidates | Tools | Workspace |", "|---|---|---:|---:|---|",
    ]
    for item in index["domains"]:
        lines.append(
            f"| `{item['slug']}` | {', '.join(f'`{pack}`' for pack in item['capability_packs'])} "
            f"| {item['candidate_count']} | {item['tool_recommendation_count']} "
            f"| `{item['workspace']}` ({item['workspace_state']}) |"
        )
    lines.extend(["", f"Next action: {index['next_action']}", ""])
    return "\n".join(lines)


def write_all_index(index: dict[str, Any], output_dir: Path) -> dict[str, str]:
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path, markdown_path = output_dir / "index.json", output_dir / "index.md"
    index["outputs"] = {"json": _path_label(json_path), "markdown": _path_label(markdown_path)}
    json_path.write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    markdown_path.write_text(render_all_markdown(index), encoding="utf-8")
    return index["outputs"]


def _candidate_fingerprint(candidate: dict[str, Any]) -> str:
    payload = {"domain": candidate.get("domain"), "task": candidate.get("task"), "target": candidate.get("target"), "recommendation": candidate.get("recommendation")}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _render_execution_markdown(ticket: dict[str, Any]) -> str:
    candidate = ticket.get("selected") or {}
    task, target = candidate.get("task") or {}, candidate.get("target") or {}
    lines = [
        f"# Domain Execution Ticket — {ticket.get('domain')}", "",
        "> Ticket นี้ให้สิทธิ์ตรวจสอบและ implement งานที่ขอบเขตเท่านั้น",
        "> ไม่ให้สิทธิ์ commit, push, deploy, publish, provision SaaS หรือส่งข้อความภายนอก", "",
        f"Generated: `{ticket.get('generated_at')}`  ", f"Contract: `{ticket.get('contract')}`  ",
        f"Status: `{ticket.get('status')}`", "",
    ]
    if not candidate:
        lines.append("_ไม่พบ candidate ที่ปลอดภัยสำหรับ queue_\n")
        return "\n".join(lines)
    lines.extend(
        [
            "## Selected candidate", "", f"- Task: `#{task.get('id')}` — {task.get('title')}",
            f"- Domain: `{candidate.get('domain')}`", f"- Workspace: `{target.get('path')}` (`{target.get('state')}`)",
            f"- Context: {', '.join(f'`{item}`' for item in candidate.get('context_files') or []) or 'none found'}", "",
            "## Agent prompt", "", "```text", candidate.get("agent_prompt") or "", "```", "",
            "## Stop conditions", "",
        ]
    )
    lines.extend(f"- {item}" for item in ticket.get("stop_conditions") or [])
    lines.extend(["", f"Next action: {ticket.get('next_action')}", ""])
    return "\n".join(lines)


def queue_execution(report: dict[str, Any], execution_dir: Path, *, write: bool = True, force: bool = False) -> dict[str, Any]:
    if write and report.get("status") == "partial":
        raise TaskDataUnavailable(TASK_DATA_UNAVAILABLE)
    if write and report.get("workspace", {}).get("read_only"):
        raise ValueError("writing an execution ticket requires an owner checkout")
    candidates = report.get("candidates") or []
    candidate = candidates[0] if candidates else None
    current_path = execution_dir / "current.json"
    previous: dict[str, Any] | None = None
    if current_path.is_file():
        try:
            loaded = json.loads(current_path.read_text(encoding="utf-8"))
            previous = loaded if isinstance(loaded, dict) else None
        except (OSError, json.JSONDecodeError):
            previous = None
    if candidate is None:
        ticket = {
            "contract": EXECUTION_CONTRACT, "domain": (report.get("domain") or {}).get("slug"),
            "generated_at": _now_iso(), "status": "skipped_no_candidate", "selected": None,
            "policy": {"max_candidates": 1, "automatic_external_writes": False},
            "next_action": "รอ task ที่ match domain adapter หรือเพิ่ม adapter mapping ที่ตรวจสอบแล้ว",
        }
    else:
        fingerprint = _candidate_fingerprint(candidate)
        if not force and previous and previous.get("status") in {"queued", "in_progress"} and previous.get("fingerprint") == fingerprint:
            ticket = dict(previous)
            ticket["status"], ticket["generated_at"] = "skipped_existing_open", _now_iso()
        else:
            ticket = {
                "contract": EXECUTION_CONTRACT, "domain": (report.get("domain") or {}).get("slug"),
                "generated_at": _now_iso(), "status": "queued", "fingerprint": fingerprint,
                "selected": candidate,
                "policy": {
                    "max_candidates": 1, "automatic_external_writes": False,
                    "task_database_writes": False, "human_approval_required_for_irreversible_actions": True,
                },
                "stop_conditions": [
                    "ทำงานเพียง candidate เดียว", "หยุดเมื่อ verification เสร็จหรือมี blocker",
                    "หยุดก่อน external write, credential use, spending, publish, deploy, commit หรือ push",
                ],
                "next_action": f"อ่าน ticket และทำงานใน {candidate['target']['path']} เท่านั้น",
            }
    if not write:
        return ticket
    execution_dir.mkdir(parents=True, exist_ok=True)
    history_dir = execution_dir / "history"
    history_dir.mkdir(parents=True, exist_ok=True)
    json_path, markdown_path, state_path = execution_dir / "current.json", execution_dir / "current.md", execution_dir / "state.json"
    payload = json.dumps(ticket, ensure_ascii=False, indent=2) + "\n"
    json_path.write_text(payload, encoding="utf-8")
    markdown_path.write_text(_render_execution_markdown(ticket), encoding="utf-8")
    history_path = history_dir / f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json"
    history_path.write_text(payload, encoding="utf-8")
    ticket["outputs"] = {
        "json": _path_label(json_path), "markdown": _path_label(markdown_path),
        "state": _path_label(state_path), "history": _path_label(history_path),
    }
    json_path.write_text(json.dumps(ticket, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    state_path.write_text(
        json.dumps(
            {
                "contract": f"{EXECUTION_CONTRACT}-state", "status": ticket.get("status"),
                "domain": ticket.get("domain"), "fingerprint": ticket.get("fingerprint"),
                "current_json": ticket["outputs"]["json"], "current_markdown": ticket["outputs"]["markdown"],
            }, ensure_ascii=False, indent=2
        ) + "\n", encoding="utf-8"
    )
    return ticket


def _validate_report_limits(max_tasks: int, max_tools: int) -> None:
    if not 1 <= max_tasks <= 20:
        raise ValueError("max_tasks must be between 1 and 20")
    if not 1 <= max_tools <= 20:
        raise ValueError("max_tools must be between 1 and 20")


def _read_report_task_rows(*, write: bool) -> list[dict[str, Any]] | None:
    try:
        return _read_task_rows()
    except TaskDataUnavailable:
        if write:
            raise
        return None


def _domain_report(
    profile: dict[str, Any], catalog: WorkspaceCatalog, resources: dict[str, Any], *,
    max_tasks: int, max_tools: int, task_rows: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    workspace_root = registered_workspace_path(profile, catalog.root)
    source = "local_tree" if profile["path"] in EXTERNAL_WORKSPACE_PATHS else catalog.provenance["kind"]
    workspace = inspect_workspace(
        workspace_root, catalog.root, source=source,
        reference=profile["path"] if catalog.from_snapshot else None,
    )
    workspace["read_only"] = catalog.from_snapshot
    context_files = _context_files(profile, workspace, workspace_root=workspace_root, knowledge_root=catalog.root)
    tools, missing_tool_ids = recommend_tools(profile, resources, max_tools=max_tools)
    tasks = None if task_rows is None else load_domain_tasks(profile, rows=task_rows)
    report = build_report(
        profile, tasks, workspace, tools, missing_tool_ids=missing_tool_ids,
        max_tasks=max_tasks, context_files=context_files,
    )
    report["workspace_catalog"] = catalog.provenance
    return report


def run_loop(
    *, domain: str, output_dir: Path | None = None,
    config_path: Path = REGISTRY_PATH, free_resource_path: Path = FREE_RESOURCE_REGISTRY,
    max_tasks: int = 5, max_tools: int = 5, write: bool = False,
    queue_execution_ticket: bool = False, force_execution: bool = False,
) -> dict[str, Any]:
    _validate_report_limits(max_tasks, max_tools)
    if queue_execution_ticket and not write:
        raise ValueError("--queue-execution requires --write")
    catalog = load_portfolio_catalog(allow_snapshot=not write)
    registry = load_workflow_registry(config_path)
    profile = load_profile(domain, registry, catalog=catalog)
    resources = load_registry(free_resource_path)
    report = _domain_report(
        profile, catalog, resources, max_tasks=max_tasks, max_tools=max_tools,
        task_rows=_read_report_task_rows(write=write),
    )
    if write:
        target_dir = output_dir or (DEFAULT_OUTPUT_ROOT / domain)
        report["outputs"] = write_outputs(report, target_dir)
        if queue_execution_ticket:
            ticket = queue_execution(report, target_dir / "execution", write=True, force=force_execution)
            report["execution"] = {
                "status": ticket.get("status"), "outputs": ticket.get("outputs"),
                "task_id": ((ticket.get("selected") or {}).get("task") or {}).get("id"),
            }
    return report


def run_all(
    *, output_dir: Path | None = None,
    config_path: Path = REGISTRY_PATH, free_resource_path: Path = FREE_RESOURCE_REGISTRY,
    max_tasks: int = 5, max_tools: int = 5, write: bool = False,
) -> dict[str, Any]:
    """Run every active domain without queuing execution tickets."""

    if output_dir is not None and not write:
        raise ValueError("--output-dir with --all requires --write")
    _validate_report_limits(max_tasks, max_tools)
    catalog = load_portfolio_catalog(allow_snapshot=not write)
    registry = load_workflow_registry(config_path)
    resources = load_registry(free_resource_path)
    reports = []
    target_root = output_dir or DEFAULT_OUTPUT_ROOT
    active = [row["slug"] for row in catalog.entries.values() if row["status"] == "active"]
    rows = _read_report_task_rows(write=write) if active else []
    for slug in active:
        profile = load_profile(slug, registry, catalog=catalog)
        report = _domain_report(
            profile, catalog, resources, max_tasks=max_tasks, max_tools=max_tools, task_rows=rows,
        )
        if write:
            report["outputs"] = write_outputs(report, target_root / slug)
        reports.append(report)
    index = build_all_report(reports)
    index["workspace_catalog"] = catalog.provenance
    if catalog.from_snapshot and index["status"] == "ok":
        index["next_action"] = "เลือก owner checkout สำหรับ domain ก่อนจัดทำ execution ticket"
    if write:
        index["outputs"] = write_all_index(index, target_root)
    return index


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the Book Dev domain adapter loop")
    parser.add_argument("--domain", help="registered workspace slug, for example book-ai")
    parser.add_argument("--list", action="store_true", help="list active domains and adapter status")
    parser.add_argument("--all", dest="run_all", action="store_true", help="run a read-only portfolio scan for every active domain")
    parser.add_argument("--write", action="store_true", help="write the local handoff packet")
    parser.add_argument("--queue-execution", action="store_true", help="queue one candidate execution ticket")
    parser.add_argument("--force-execution", action="store_true", help="replace an open ticket")
    parser.add_argument("--json", action="store_true", help="emit JSON")
    parser.add_argument("--max-tasks", type=int, default=5)
    parser.add_argument("--max-tools", type=int, default=5)
    parser.add_argument("--config", type=Path, default=REGISTRY_PATH)
    parser.add_argument("--free-resource-registry", type=Path, default=FREE_RESOURCE_REGISTRY)
    parser.add_argument("--output-dir", type=Path)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        if sum(bool(value) for value in (args.list, args.run_all, args.domain)) > 1:
            raise ValueError("use only one of --list, --all, or --domain")
        if args.queue_execution and (not args.domain or not args.write):
            raise ValueError("--queue-execution requires one --domain with --write")
        if args.list:
            if args.write:
                raise ValueError("--list is a read-only command")
            catalog = load_portfolio_catalog()
            payload: Any = {
                "contract": CONTRACT, "workspace_catalog": catalog.provenance,
                "domains": list_domains(load_workflow_registry(args.config), catalog=catalog),
            }
        elif args.run_all:
            payload = run_all(
                output_dir=args.output_dir,
                config_path=args.config, free_resource_path=args.free_resource_registry,
                max_tasks=args.max_tasks, max_tools=args.max_tools, write=args.write,
            )
        else:
            if not args.domain:
                raise ValueError("--domain is required unless --list is used")
            payload = run_loop(
                domain=args.domain, output_dir=args.output_dir,
                config_path=args.config, free_resource_path=args.free_resource_registry,
                max_tasks=args.max_tasks, max_tools=args.max_tools, write=args.write,
                queue_execution_ticket=args.queue_execution, force_execution=args.force_execution,
            )
    except (OSError, KeyError, ValueError, yaml.YAMLError) as exc:
        print(json.dumps({"contract": CONTRACT, "status": "error", "error": str(exc)}, ensure_ascii=False))
        return 1

    partial = payload.get("status") == "partial"
    if not args.json:
        if payload["workspace_catalog"]["kind"] == "snapshot":
            stale = " (stale)" if payload["workspace_catalog"]["stale"] else ""
            print(f"Using a cached knowledge snapshot{stale}.", file=sys.stderr)
        if partial:
            print("Workspace evidence is partial because the Tasks cell is unavailable.", file=sys.stderr)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif args.list:
        print("Book Dev domain adapters:")
        for item in payload["domains"]:
            print(f"- {item['slug']}: {item['name']} [{item['adapter']}] -> {item['path']}")
    elif args.run_all:
        summary = payload["summary"]
        print(
            f"Book Dev domain portfolio: {summary['domain_count']} domain(s) | "
            f"{summary['candidate_count']} candidate(s) | "
            f"{summary['tool_recommendation_count']} free/OSS recommendation(s)"
        )
        if args.write:
            print(json.dumps(payload.get("outputs", {}), ensure_ascii=False))
    else:
        summary = payload["summary"]
        print(
            f"Book Dev domain loop: {payload['domain']['slug']} | "
            f"{summary['candidate_count']} candidate(s) | "
            f"{summary['tool_recommendation_count']} free/OSS tool(s)"
        )
        if args.write:
            print(json.dumps(payload.get("outputs", {}), ensure_ascii=False))
        if payload.get("execution"):
            print(json.dumps(payload["execution"], ensure_ascii=False))
    return 1 if partial else 0


if __name__ == "__main__":
    raise SystemExit(main())
