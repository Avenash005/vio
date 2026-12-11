"""Command Space API routes for persistent projects, conversations, and Chief AI Coordinator."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from app.api.dependencies import (
    get_app_settings,
    get_command_store,
    get_coordinator,
    get_task_scheduler,
)
from app.core.config import AppSettings
from app.orchestrator.coordinator import ChiefCoordinator, CommandTurnResponse
from app.orchestrator.permissions import PermissionDeniedError
from app.orchestrator.scheduler import TaskScheduler
from app.orchestrator.schemas import TaskRecord
from app.storage.store import (
    CommandMessageRecord,
    CommandSpaceStore,
    ConversationRecord,
    ProjectRecord,
)

router = APIRouter(prefix="/command", tags=["command"])


class ProjectCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=4000)
    repo_path: str = Field(default="", max_length=500)


class ProjectListResponse(BaseModel):
    count: int
    projects: list[ProjectRecord]


class ConversationCreateRequest(BaseModel):
    project_id: str = Field(min_length=1)
    title: str = Field(min_length=1, max_length=160)


class ConversationListResponse(BaseModel):
    count: int
    conversations: list[ConversationRecord]


class ConversationDetailResponse(BaseModel):
    project: ProjectRecord
    conversation: ConversationRecord
    messages: list[CommandMessageRecord]
    tasks: list[TaskRecord]


class SendCommandMessageRequest(BaseModel):
    content: str = Field(min_length=1, max_length=32000)
    target_agent_id: str = Field(default="coordinator", min_length=1, max_length=80)
    create_tasks: bool = True


@router.get("/projects", response_model=ProjectListResponse, summary="List persistent projects")
async def list_projects(
    store: CommandSpaceStore = Depends(get_command_store),
) -> ProjectListResponse:
    projects = await store.list_projects()
    return ProjectListResponse(count=len(projects), projects=projects)


@router.post(
    "/projects",
    response_model=ProjectRecord,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new project workspace",
)
async def create_project(
    request: ProjectCreateRequest,
    store: CommandSpaceStore = Depends(get_command_store),
    settings: AppSettings = Depends(get_app_settings),
) -> ProjectRecord:
    raw_repo = request.repo_path.strip()
    if raw_repo:
        if ".." in Path(raw_repo).parts or (
            len(raw_repo) >= 2 and raw_repo[1] == ":" and not Path(raw_repo).is_absolute()
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="repo_path cannot contain '..' or drive-relative prefixes",
            )
    if raw_repo and Path(raw_repo).is_absolute():
        resolved = Path(raw_repo).resolve()
        root = settings.project_root.resolve()
        ws = settings.workspace_dir.resolve()
        if not (resolved.is_relative_to(root) or resolved.is_relative_to(ws)):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="repo_path must remain inside permitted workspace or repository root",
            )
    return await store.create_project(
        name=request.name.strip(),
        description=request.description.strip(),
        repo_path=raw_repo,
    )


@router.get(
    "/conversations",
    response_model=ConversationListResponse,
    summary="List conversations (optionally filtered by project_id)",
)
async def list_conversations(
    project_id: str | None = Query(default=None),
    store: CommandSpaceStore = Depends(get_command_store),
) -> ConversationListResponse:
    conversations = await store.list_conversations(project_id=project_id)
    return ConversationListResponse(count=len(conversations), conversations=conversations)


@router.post(
    "/conversations",
    response_model=ConversationRecord,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new project conversation",
)
async def create_conversation(
    request: ConversationCreateRequest,
    store: CommandSpaceStore = Depends(get_command_store),
) -> ConversationRecord:
    try:
        return await store.create_conversation(
            project_id=request.project_id,
            title=request.title.strip(),
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get(
    "/conversations/{conversation_id}",
    response_model=ConversationDetailResponse,
    summary="Get full conversation history, project metadata, and linked tasks",
)
async def get_conversation_detail(
    conversation_id: str,
    store: CommandSpaceStore = Depends(get_command_store),
    scheduler: TaskScheduler = Depends(get_task_scheduler),
) -> ConversationDetailResponse:
    conv = await store.get_conversation(conversation_id)
    if conv is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Conversation '{conversation_id}' not found",
        )
    project = await store.get_project(conv.project_id)
    if project is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Project '{conv.project_id}' not found",
        )
    messages = await store.list_messages(conversation_id)
    tasks = await scheduler.list_tasks(conversation_id=conversation_id)
    return ConversationDetailResponse(
        project=project,
        conversation=conv,
        messages=messages,
        tasks=tasks,
    )


@router.post(
    "/conversations/{conversation_id}/messages",
    response_model=CommandTurnResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Send instruction to Chief AI Coordinator or direct message to an agent",
)
async def send_command_message(
    conversation_id: str,
    request: SendCommandMessageRequest,
    coordinator: ChiefCoordinator = Depends(get_coordinator),
) -> CommandTurnResponse:
    cleaned = request.content.strip()
    if not cleaned:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Message content cannot be empty",
        )
    try:
        return await coordinator.handle_user_message(
            conversation_id=conversation_id,
            content=cleaned,
            target_agent_id=request.target_agent_id,
            create_tasks=request.create_tasks,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PermissionDeniedError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
