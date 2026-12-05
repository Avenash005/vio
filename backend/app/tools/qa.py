"""Structured QA test reporting tool for verification and remediation workflows."""

from __future__ import annotations

from pydantic import BaseModel, Field

from app.tools.base import BaseTool
from app.tools.schemas import ToolExecutionContext


class QAReportResultInput(BaseModel):
    passed: bool
    summary: str = Field(min_length=1, max_length=2000)
    commands_run: list[str] = Field(default_factory=list)
    failed_checks: list[str] = Field(default_factory=list)
    responsible_agent_id: str | None = None


class QAReportResultOutput(BaseModel):
    passed: bool
    summary: str
    commands_run: list[str]
    failed_checks: list[str]
    responsible_agent_id: str | None = None


class QAReportResultTool(BaseTool):
    """Allows QA Engineer to emit structured pass/fail test reports."""

    id = "qa.report_result"
    name = "Report QA Test Result"
    category = "qa"
    description = (
        "Record structured QA verification outcomes (passed/failed checks and responsible agent)."
    )
    input_model = QAReportResultInput
    output_model = QAReportResultOutput
    required_permissions = ("tests:run",)
    allowed_agent_ids = ("qa_engineer",)
    default_timeout_seconds = 10.0

    async def run(
        self, validated_input: BaseModel, context: ToolExecutionContext
    ) -> QAReportResultOutput:
        assert isinstance(validated_input, QAReportResultInput)
        return QAReportResultOutput(
            passed=validated_input.passed,
            summary=validated_input.summary,
            commands_run=list(validated_input.commands_run),
            failed_checks=list(validated_input.failed_checks),
            responsible_agent_id=validated_input.responsible_agent_id,
        )
