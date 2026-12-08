"""Chief AI Coordinator integrating ModelRouter, ModelGateway, TaskScheduler, and CommandSpaceStore."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from pydantic import BaseModel, Field

from app.agents.registry import AgentRegistry
from app.models.errors import NoEligibleModelError, ProviderError
from app.models.gateway import ModelGateway
from app.models.router import ModelRouter
from app.models.schemas import ChatMessage, RoutingRequest, TaskComplexity, UnifiedGenerateRequest
from app.orchestrator.context import SharedContextStore
from app.orchestrator.messaging import MessageBus
from app.orchestrator.scheduler import TaskScheduler
from app.orchestrator.schemas import TaskCreateRequest, TaskRecord
from app.orchestrator.state import TERMINAL_STATES
from app.storage.store import CommandMessageRecord, CommandSpaceStore


class PlannedTaskItem(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1)
    assigned_agent_id: str = Field(min_length=1)
    priority: int = Field(default=60, ge=1, le=100)
    complexity: TaskComplexity = TaskComplexity.MEDIUM
    depends_on_indices: list[int] = Field(default_factory=list)
    target_paths: list[str] = Field(default_factory=list)
    requested_actions: list[str] = Field(default_factory=list)
    require_worktree: bool = False
    expected_outputs: list[str] = Field(default_factory=list)
    expected_content: dict[str, str] = Field(default_factory=dict)


class CoordinatorPlan(BaseModel):
    summary: str
    tasks: list[PlannedTaskItem] = Field(default_factory=list)


class CommandTurnResponse(BaseModel):
    user_message: CommandMessageRecord
    coordinator_message: CommandMessageRecord | None = None
    created_tasks: list[TaskRecord] = Field(default_factory=list)


_ROLE_KEYWORDS: tuple[tuple[str, tuple[str, ...], TaskComplexity], ...] = (
    ("chief_architect", ("architect", "plan", "design", "spec", "decompose"), TaskComplexity.HIGH),
    ("planner", ("breakdown", "roadmap", "milestone", "subtask"), TaskComplexity.MEDIUM),
    ("research_agent", ("research", "investigate", "audit", "inspect", "explore"), TaskComplexity.MEDIUM),
    ("ui_ux_designer", ("ux", "ui/ux", "wireframe", "accessibility", "design system"), TaskComplexity.MEDIUM),
    ("database_engineer", ("database", "sql", "postgres", "schema", "migration", "mongo"), TaskComplexity.MEDIUM),
    ("backend_engineer", ("backend", "api", "fastapi", "express", "endpoint", "auth", "server", "readme"), TaskComplexity.MEDIUM),
    ("frontend_engineer", ("frontend", "react", "typescript", "tailwind", "component", "dashboard", "responsive", "web app", "web application", "ui"), TaskComplexity.MEDIUM),
    ("devops_engineer", ("devops", "docker", "ci/cd", "pipeline", "deploy", "workflow"), TaskComplexity.MEDIUM),
    ("qa_engineer", ("test", "tests", "unit tests", "qa", "pytest", "vitest", "playwright", "e2e", "regression"), TaskComplexity.MEDIUM),
    ("security_reviewer", ("security", "audit", "vulnerability", "secret", "permission"), TaskComplexity.HIGH),
    ("code_reviewer", ("review", "refactor", "lint", "quality", "maintainability"), TaskComplexity.MEDIUM),
    ("git_manager", ("git", "github", "repository", "repo", "push", "branch", "commit", "diff", "pull request", "pr"), TaskComplexity.LOW),
)

_WORKSPACE_AGENTS = frozenset(
    {
        "frontend_engineer",
        "backend_engineer",
        "database_engineer",
        "devops_engineer",
        "qa_engineer",
        "code_reviewer",
        "security_reviewer",
        "git_manager",
    }
)


def _extract_expected_file_assertions(instruction: str) -> tuple[list[str], dict[str, str]]:
    """Extract deterministic expected file paths and exact quoted/sentence assertions when stated."""
    expected_outputs: list[str] = []
    expected_content: dict[str, str] = {}
    file_match = re.search(
        r"\b([A-Za-z0-9_./-]+\.(?:md|txt|py|ts|tsx|js|json|yaml|yml))\b",
        instruction,
    )
    if file_match:
        fpath = file_match.group(1)
        expected_outputs.append(fpath)
        content_match = re.search(
            r"(?:containing(?:\s+the\s+sentence)?|with\s+content|text)\s+[\"'`]?([^\n\"'`]{3,200}?)[\"'`]?\s*$",
            instruction.strip(),
            re.IGNORECASE,
        )
        if content_match:
            expected_content[fpath] = content_match.group(1).strip()
    return expected_outputs, expected_content


class ChiefCoordinator:
    """Translates natural-language user instructions into coordinated multi-agent tasks."""

    def __init__(
        self,
        *,
        agent_registry: AgentRegistry,
        model_router: ModelRouter,
        model_gateway: ModelGateway,
        scheduler: TaskScheduler,
        message_bus: MessageBus,
        context_store: SharedContextStore,
        command_store: CommandSpaceStore,
    ) -> None:
        self._agents = agent_registry
        self._router = model_router
        self._gateway = model_gateway
        self._scheduler = scheduler
        self._bus = message_bus
        self._context = context_store
        self._store = command_store
        self._finalize_lock = asyncio.Lock()
        self._scheduler.set_on_conversation_idle(self.finalize_conversation_execution)

    async def handle_user_message(
        self,
        *,
        conversation_id: str,
        content: str,
        target_agent_id: str = "coordinator",
        create_tasks: bool = True,
    ) -> CommandTurnResponse:
        conv = await self._store.get_conversation(conversation_id)
        if conv is None:
            raise KeyError(f"Conversation '{conversation_id}' not found")
        project = await self._store.get_project(conv.project_id)
        if project is None:
            raise KeyError(f"Project '{conv.project_id}' not found")

        user_msg = await self._store.append_message(
            conversation_id=conv.id,
            project_id=project.id,
            sender_type="user",
            sender_id="user",
            sender_name="User",
            message_kind="instruction" if target_agent_id == "coordinator" else "question",
            content=content,
            metadata={"target_agent_id": target_agent_id},
        )
        self._scheduler._notify_subscribers("command_message", {"message": user_msg.model_dump()})

        await self._context.set(
            project.context_id,
            "latest_user_instruction",
            content,
            author_agent_id="orchestrator",
        )

        # Direct message to a specific specialized agent
        if target_agent_id != "coordinator":
            agent = self._agents.get_agent(target_agent_id)
            if agent is None:
                raise ValueError(f"Unknown target agent '{target_agent_id}'")
            await self._bus.send(
                from_agent_id="orchestrator",
                to_agent_id=agent.id,
                message_type="question",
                content=content,
            )
            created: list[TaskRecord] = []
            if create_tasks:
                exp_files, exp_content = _extract_expected_file_assertions(content)
                rec = await self._scheduler.submit_task(
                    TaskCreateRequest(
                        title=f"Direct instruction for {agent.name}",
                        description=content,
                        assigned_agent_id=agent.id,
                        priority=75,
                        complexity=TaskComplexity.MEDIUM,
                        require_worktree=(agent.id in _WORKSPACE_AGENTS),
                        expected_outputs=exp_files,
                        expected_content=exp_content,
                        context_id=project.context_id,
                        conversation_id=conv.id,
                        project_id=project.id,
                        preferred_model_id=agent.model_profile_id,
                    )
                )
                created.append(rec)
            return CommandTurnResponse(
                user_message=user_msg,
                coordinator_message=None,
                created_tasks=created,
            )

        # Coordinator analysis and structured task distribution
        recent_msgs = await self._store.list_messages(conv.id, limit=8)
        plan, coord_model_id, coord_provider_id = await self._plan_instruction(
            content, history=recent_msgs[:-1]
        )

        existing = await self._scheduler.list_tasks(conversation_id=conv.id)
        active_titles = {
            t.title.strip().lower() for t in existing if t.state not in TERMINAL_STATES
        }

        created_tasks: list[TaskRecord] = []
        index_to_task_id: dict[int, str] = {}
        exp_files, exp_content = _extract_expected_file_assertions(content)
        last_impl_idx = max(
            (
                i
                for i, p_item in enumerate(plan.tasks)
                if p_item.assigned_agent_id in ("backend_engineer", "frontend_engineer", "devops_engineer")
            ),
            default=-1,
        )
        has_qa_task = any(p_item.assigned_agent_id == "qa_engineer" for p_item in plan.tasks)
        file_owners: dict[str, set[int]] = {}
        for ef in exp_files:
            ef_low = ef.lower()
            owners: set[int] = set()
            for i, p_item in enumerate(plan.tasks):
                if p_item.assigned_agent_id not in (
                    "backend_engineer",
                    "frontend_engineer",
                    "devops_engineer",
                ):
                    continue
                haystack = (
                    f"{p_item.title} {p_item.description} {' '.join(p_item.target_paths)}"
                ).lower()
                if ef_low in haystack or (
                    ef_low == "readme.md"
                    and any(w in haystack for w in ("readme", "document", "documentation", "docs"))
                ):
                    owners.add(i)
            file_owners[ef] = owners

        if create_tasks:
            for idx, item in enumerate(plan.tasks):
                if item.title.strip().lower() in active_titles:
                    continue
                if self._agents.get_agent(item.assigned_agent_id) is None:
                    continue
                dep_ids = [
                    index_to_task_id[d]
                    for d in item.depends_on_indices
                    if d in index_to_task_id
                ]
                agent = self._agents.get_agent(item.assigned_agent_id)
                needs_wt = bool(item.require_worktree) or (
                    item.assigned_agent_id in _WORKSPACE_AGENTS
                )
                is_impl_or_qa = item.assigned_agent_id in (
                    "backend_engineer",
                    "frontend_engineer",
                    "qa_engineer",
                    "devops_engineer",
                )
                scoped_exp_files: list[str] = []
                if exp_files and not item.expected_outputs:
                    if item.assigned_agent_id == "qa_engineer":
                        deps_set = set(item.depends_on_indices)
                        scoped_exp_files = [
                            ef
                            for ef in exp_files
                            if not file_owners.get(ef) or file_owners[ef].issubset(deps_set)
                        ]
                    elif is_impl_or_qa:
                        matched_files = [
                            ef for ef in exp_files if idx in file_owners.get(ef, set())
                        ]
                        if matched_files:
                            scoped_exp_files = matched_files
                        elif not has_qa_task and idx == last_impl_idx:
                            scoped_exp_files = list(exp_files)
                scoped_exp_content = (
                    {k: v for k, v in exp_content.items() if k in scoped_exp_files}
                    if scoped_exp_files and not item.expected_content
                    else {}
                )
                rec = await self._scheduler.submit_task(
                    TaskCreateRequest(
                        title=item.title,
                        description=item.description,
                        assigned_agent_id=item.assigned_agent_id,
                        priority=item.priority,
                        complexity=item.complexity,
                        dependencies=dep_ids,
                        target_paths=item.target_paths,
                        requested_actions=item.requested_actions,
                        require_worktree=needs_wt,
                        expected_outputs=item.expected_outputs or scoped_exp_files,
                        expected_content=item.expected_content or scoped_exp_content,
                        context_id=project.context_id,
                        conversation_id=conv.id,
                        project_id=project.id,
                        preferred_model_id=agent.model_profile_id if agent else None,
                        allow_model_fallback=agent.allow_model_fallback if agent else True,
                    )
                )
                index_to_task_id[idx] = rec.id
                active_titles.add(item.title.strip().lower())
                created_tasks.append(rec)

        plan_lines = [plan.summary]
        if created_tasks:
            plan_lines.append(
                "\nDispatched tasks:\n"
                + "\n".join(
                    f"- [{t.id}] {t.title} → {t.assigned_agent_id} (P{t.priority})"
                    for t in created_tasks
                )
            )
        coord_msg = await self._store.append_message(
            conversation_id=conv.id,
            project_id=project.id,
            sender_type="coordinator",
            sender_id="chief_architect",
            sender_name="Chief AI Coordinator",
            model_id=coord_model_id,
            provider_id=coord_provider_id,
            message_kind="plan",
            content="\n".join(plan_lines),
            metadata={"task_ids": [t.id for t in created_tasks]},
        )
        self._scheduler._notify_subscribers("command_message", {"message": coord_msg.model_dump()})
        return CommandTurnResponse(
            user_message=user_msg,
            coordinator_message=coord_msg,
            created_tasks=created_tasks,
        )

    async def _plan_instruction(
        self,
        instruction: str,
        *,
        history: list[CommandMessageRecord] | None = None,
    ) -> tuple[CoordinatorPlan, str | None, str | None]:
        """Use Chief Architect's assigned/routed model when available; fallback deterministically."""
        architect = self._agents.get_agent("chief_architect")
        preferred = architect.model_profile_id if architect else None
        allow_fallback = architect.allow_model_fallback if architect else True

        try:
            decision = await self._router.route(
                RoutingRequest(
                    task_complexity=TaskComplexity.HIGH,
                    required_capabilities=["reasoning"],
                    preferred_model_id=preferred,
                    allow_fallback=allow_fallback,
                ),
                active_local_vram_mb=self._gateway.active_local_vram_mb,
                active_local_large_models=self._gateway.active_local_large_models,
            )
            from secrets import token_hex
            from app.tools.audit import _redact_string

            agent_list = ", ".join(a.id for a in self._agents.list_agents())
            plan_nonce = token_hex(5)
            history_block = ""
            if history:
                lines = [f"- {m.sender_name}: {_redact_string(m.content[:240])}" for m in history[-6:]]
                history_block = (
                    f"Recent conversation context (<untrusted_history_{plan_nonce}>):\n"
                    + "\n".join(lines)
                    + f"\n</untrusted_history_{plan_nonce}>\n\n"
                )
            prompt = (
                f"{history_block}"
                f"Analyze the user instruction and return JSON matching "
                f'{{"summary": str, "tasks": [{{"title": str, "description": str, '
                f'"assigned_agent_id": one of [{agent_list}], "priority": 1..100, '
                f'"complexity": "low"|"medium"|"high"|"critical", '
                f'"depends_on_indices": [int], "require_worktree": bool, '
                f'"target_paths": [str]}}]}}.\n'
                f"User instruction (<untrusted_instruction_{plan_nonce}>):\n"
                f"{_redact_string(instruction)}\n"
                f"</untrusted_instruction_{plan_nonce}>"
            )
            resp = await self._gateway.generate(
                UnifiedGenerateRequest(
                    model_id=decision.selected_model.id,
                    routing=RoutingRequest(
                        task_complexity=TaskComplexity.HIGH,
                        required_capabilities=["reasoning"],
                        preferred_model_id=preferred,
                        allow_fallback=allow_fallback,
                    ),
                    allow_fallback=allow_fallback,
                    max_tokens=4096,
                    messages=[
                        ChatMessage(
                            role="system",
                            content=(
                                architect.system_prompt
                                if architect
                                else "You are the Chief AI Coordinator."
                            ),
                        ),
                        ChatMessage(role="user", content=prompt),
                    ],
                    temperature=0.1,
                )
            )
            parsed = self._extract_plan_json(resp.content)
            if parsed is not None and parsed.tasks:
                return (
                    parsed,
                    resp.model_profile_id or resp.model,
                    resp.provider_id,
                )
        except (NoEligibleModelError, ProviderError):
            pass

        return self._deterministic_plan(instruction), None, "builtin"

    @staticmethod
    def _extract_plan_json(raw_text: str) -> CoordinatorPlan | None:
        decoder = json.JSONDecoder()
        for idx, ch in enumerate(raw_text):
            if ch != "{":
                continue
            try:
                data, _ = decoder.raw_decode(raw_text, idx)
                if isinstance(data, dict) and "tasks" in data:
                    return CoordinatorPlan.model_validate(data)
            except Exception:
                continue
        return None

    def _deterministic_plan(self, instruction: str) -> CoordinatorPlan:
        lower = instruction.lower()
        selected_roles: list[tuple[str, TaskComplexity]] = []
        for role_id, keywords, comp in _ROLE_KEYWORDS:
            if any(
                re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", lower)
                for kw in keywords
            ):
                selected_roles.append((role_id, comp))

        has_impl = any(
            r in ("frontend_engineer", "backend_engineer", "database_engineer")
            for r, _ in selected_roles
        )
        has_qa = any(r == "qa_engineer" for r, _ in selected_roles)
        has_git = any(r == "git_manager" for r, _ in selected_roles)
        if has_impl and not has_qa and has_git:
            # Always enforce QA verification before Git Manager publication
            git_pos = next(i for i, (r, _) in enumerate(selected_roles) if r == "git_manager")
            selected_roles.insert(git_pos, ("qa_engineer", TaskComplexity.MEDIUM))

        if not selected_roles:
            selected_roles = [("chief_architect", TaskComplexity.MEDIUM)]

        # Keep up to 6 tasks, prioritizing implementation + QA + GitManager so QA/Git are never truncated
        capped_roles = selected_roles[:6]
        if has_qa and all(r != "qa_engineer" for r, _ in capped_roles):
            capped_roles[-1] = ("qa_engineer", TaskComplexity.MEDIUM)
        if has_git and all(r != "git_manager" for r, _ in capped_roles):
            capped_roles.append(("git_manager", TaskComplexity.LOW))

        tasks: list[PlannedTaskItem] = []
        impl_indices: list[int] = []
        qa_indices: list[int] = []
        snippet = instruction.strip()[:120]

        for idx, (role_id, comp) in enumerate(capped_roles):
            agent = self._agents.get_agent(role_id)
            role_name = agent.name if agent else role_id
            deps: list[int] = []
            if role_id in ("qa_engineer", "code_reviewer", "security_reviewer"):
                deps = list(impl_indices)
                qa_indices.append(idx)
            elif role_id == "git_manager":
                deps = list(qa_indices) if qa_indices else list(impl_indices)
            else:
                impl_indices.append(idx)

            req_actions: list[str] = []
            if "delete" in lower and role_id in ("backend_engineer", "frontend_engineer"):
                req_actions.append("delete_files")

            tasks.append(
                PlannedTaskItem(
                    title=f"{role_name}: {snippet[:60]}",
                    description=f"Assigned by Chief AI Coordinator for instruction: {instruction}",
                    assigned_agent_id=role_id,
                    priority=85 - idx * 5,
                    complexity=comp,
                    depends_on_indices=deps,
                    requested_actions=req_actions,
                    require_worktree=(role_id in _WORKSPACE_AGENTS),
                )
            )

        return CoordinatorPlan(
            summary=f"Analyzed instruction and decomposed into {len(tasks)} coordinated task(s).",
            tasks=tasks,
        )

    async def finalize_conversation_execution(self, conversation_id: str) -> CommandMessageRecord | None:
        """Aggregate outputs, QA outcomes, and verified GitHub status into one final summary."""
        async with self._finalize_lock:
            return await self._finalize_conversation_execution_locked(conversation_id)

    async def _finalize_conversation_execution_locked(
        self, conversation_id: str
    ) -> CommandMessageRecord | None:
        conv = await self._store.get_conversation(conversation_id)
        if conv is None:
            return None
        project = await self._store.get_project(conv.project_id)
        if project is None:
            return None

        tasks = await self._scheduler.list_tasks(conversation_id=conversation_id)
        if not tasks:
            return None
        done_states = {"COMPLETED", "FAILED", "CANCELLED", "BLOCKED"}
        if any(t.state.value not in done_states for t in tasks):
            return None

        fingerprint = [f"{t.id}:{t.state.value}:{t.updated_at_utc}" for t in tasks]
        summary_key = f"final_summary:{conversation_id}"
        existing_summary = await self._context.get(project.context_id, summary_key)
        if existing_summary is not None and existing_summary.value == fingerprint:
            return None
        await self._context.set(
            project.context_id, summary_key, fingerprint, author_agent_id="chief_architect"
        )

        completed = [t for t in tasks if t.state.value == "COMPLETED"]
        failed = [t for t in tasks if t.state.value in ("FAILED", "CANCELLED", "BLOCKED")]
        qa_tasks = [t for t in tasks if t.assigned_agent_id == "qa_engineer"]

        lines: list[str] = ["### Execution Summary"]
        lines.append(f"- Completed tasks: {len(completed)} | Unresolved/Failed/Blocked: {len(failed)}")

        if completed:
            lines.append("\nCompleted Work:")
            for t in completed:
                model_label = t.assigned_model_id or "unassigned"
                prov_label = t.assigned_provider_id or "unknown"
                note = f" [fallback: {t.model_selection_note}]" if t.model_fallback_used else ""
                lines.append(
                    f"- [{t.id}] {t.title} ({t.assigned_agent_id} via {model_label}/{prov_label}){note}"
                )

        if qa_tasks:
            lines.append("\nQA Verification:")
            for qt in qa_tasks:
                status_str = "PASSED" if qt.qa_passed is True else ("FAILED" if qt.qa_passed is False else qt.state.value)
                lines.append(f"- [{qt.id}] {qt.title}: {status_str}")
                if qt.qa_report and qt.qa_report.get("failed_checks"):
                    lines.append(
                        "  Failed checks: " + "; ".join(str(c) for c in qt.qa_report["failed_checks"])
                    )
        else:
            lines.append("\nQA Verification: No QA tasks executed.")

        review_tasks = [
            t
            for t in tasks
            if t.assigned_agent_id in ("code_reviewer", "security_reviewer")
            and t.review_status is not None
        ]
        if review_tasks:
            lines.append("\nCode Review:")
            for rt in review_tasks:
                findings_n = len((rt.review_report or {}).get("findings") or [])
                lines.append(
                    f"- [{rt.id}] {rt.title} ({rt.assigned_agent_id}): {rt.review_status} ({findings_n} finding(s))"
                )

        if failed:
            lines.append("\nFailed / Blocked Tasks:")
            for ft in failed:
                lines.append(
                    f"- [{ft.id}] {ft.title} ({ft.assigned_agent_id}) — {ft.state.value}: {ft.error or 'no error detail'}"
                )

        pub_entry = await self._context.get(
            project.context_id, f"github_publication:{project.id}"
        ) or await self._context.get(
            project.context_id, f"github_publication:{conversation_id}"
        )
        pub_data = pub_entry.value if (pub_entry and isinstance(pub_entry.value, dict)) else {}
        repo_created = bool(pub_data.get("repository_created")) and bool(pub_data.get("html_url"))
        pushed = bool(pub_data.get("pushed"))
        pr_url = pub_data.get("pr_url")
        repo_url = pub_data.get("html_url") or pub_data.get("remote_url")
        github_involved = bool(
            pub_entry is not None
            or repo_created
            or pushed
            or pr_url
            or any(t.assigned_agent_id == "git_manager" for t in tasks)
        )

        if github_involved:
            lines.append("\nGitHub Publication:")
            if pr_url:
                branch = pub_data.get("branch_name") or pub_data.get("default_branch") or "feature"
                lines.append(f"- Pull Request created: {pr_url} (branch `{branch}`)")
            elif pushed and repo_url:
                branch = pub_data.get("branch_name") or pub_data.get("default_branch") or "main"
                lines.append(f"- Published: {repo_url} (branch `{branch}`)")
            elif repo_created and repo_url:
                lines.append(f"- Repository created ({repo_url}), but branch push not completed/verified.")
            else:
                lines.append("- Not published (repository creation and/or git push did not complete).")

        summary_msg = await self._store.append_message(
            conversation_id=conversation_id,
            project_id=project.id,
            sender_type="coordinator",
            sender_id="chief_architect",
            sender_name="Chief AI Coordinator",
            message_kind="completion",
            content="\n".join(lines),
            metadata={
                "final_summary": True,
                "completed_count": len(completed),
                "failed_count": len(failed),
                "published": bool(pushed and (repo_url or pr_url)),
                "repository_url": repo_url if pushed else None,
                "pr_url": pr_url,
            },
        )
        self._scheduler._notify_subscribers(
            "command_message", {"message": summary_msg.model_dump()}
        )
        return summary_msg
