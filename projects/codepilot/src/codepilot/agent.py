"""The first model-driven CodePilot loop.

The model can inspect the repository and propose a patch. Applying that patch
is an agent-controlled side effect guarded by an explicit approval callback.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_shared import (
    ModelClient,
    ModelRequest,
    ModelResponse,
    ToolCall,
    ToolRegistry,
    ToolResult,
    ToolSpec,
    TraceRecorder,
)

from .session_store import SqliteApprovalSessionStore
from .state import CodePilotPhase, CodePilotState
from .tools import apply_patch, get_git_diff, read_file, read_file_lines, run_tests, search_code
from .workspace import compute_final_diff, create_workspace, remove_workspace

SYSTEM_PROMPT = """You are CodePilot, a cautious coding assistant.

Work only inside the provided repository. First inspect relevant code before
proposing a change. Use propose_patch with a standard unified diff and an
explicit list of relative paths. Never claim tests passed unless run_tests
returned a successful result. Keep changes narrowly scoped.
After a patch is applied, run the tests before proposing any additional patch.
If the tests fail, read the failure output and propose a follow-up patch against
the current file contents; the earlier patch is already on disk.
"""


@dataclass(frozen=True)
class AgentRun:
    state: CodePilotState
    final_message: str = ""
    session: AgentSession | None = None
    trace_events: tuple[dict[str, Any], ...] = ()

    @property
    def approval_required(self) -> bool:
        return self.session is not None

    @property
    def session_id(self) -> str | None:
        return self.session.session_id if self.session is not None else None


ApprovalCallback = Callable[[CodePilotState], bool]
ToolRegistryFactory = Callable[[CodePilotState], ToolRegistry]


class AgentSession:
    """Continuation for a run paused at patch approval."""

    def __init__(
        self,
        agent: CodePilotAgent,
        state: CodePilotState,
        messages: list[dict[str, Any]],
        registry: ToolRegistry,
        next_step: int,
        tool_message_index: int,
        session_id: str,
        session_store: SqliteApprovalSessionStore | None,
        created_by: str | None = None,
    ) -> None:
        self._agent = agent
        self._state = state
        self._messages = messages
        self._registry = registry
        self._next_step = next_step
        self._tool_message_index = tool_message_index
        self.session_id = session_id
        self._session_store = session_store
        # The task submitter; follow-up approval sessions inherit it so the
        # four-eyes rule also applies to later review rounds.
        self.created_by = created_by
        self._closed = False

    def approve(
        self,
        approved: bool,
        *,
        resolved_by: str | None = None,
        comment: str | None = None,
    ) -> AgentRun:
        """Approve or reject the pending patch and continue the same run."""

        return self.decide(
            "approve" if approved else "reject", resolved_by=resolved_by, comment=comment
        )

    def decide(
        self,
        decision: str,
        *,
        resolved_by: str | None = None,
        comment: str | None = None,
    ) -> AgentRun:
        """Record a review decision and continue the run in this process."""

        if self._closed:
            raise RuntimeError("approval session has already been resolved")
        validate_decision(decision, comment)
        if self._session_store is not None:
            self._session_store.resolve(
                self.session_id, decision, resolved_by=resolved_by, comment=comment
            )
        return self.continue_with(decision, resolved_by=resolved_by, comment=comment)

    def continue_with(
        self,
        decision: str,
        *,
        resolved_by: str | None = None,
        comment: str | None = None,
    ) -> AgentRun:
        """Continue the run for a decision that has already been recorded."""

        if self._closed:
            raise RuntimeError("approval session has already been resolved")
        self._closed = True
        if self._session_store is not None and not self._session_store.claim_continuation(
            self.session_id
        ):
            raise RuntimeError(
                f"approval session continuation has already started: {self.session_id}"
            )
        try:
            completed = self._run_decision(decision, resolved_by, comment)
        except Exception as exc:  # noqa: BLE001 - the decision is persisted; settle the run
            # The decision is recorded and an approved patch may be on disk, so an
            # exception here (model outage, store error) must still end the run.
            self._state.fail(f"agent continuation failed after {decision}: {exc}")
            self._agent.trace.record("agent.continuation_failed", error=str(exc))
            completed = self._agent._complete(self._state)
        if self._session_store is not None:
            self._session_store.update_state(self.session_id, completed.state)
        return completed

    def _run_decision(
        self,
        decision: str,
        resolved_by: str | None,
        comment: str | None,
    ) -> AgentRun:
        state = self._state
        agent = self._agent
        entry = state.current_patch_entry()
        if entry is not None:
            entry.update(
                decision=decision,
                decided_by=resolved_by,
                comment=comment,
                decided_at=_now(),
            )
        if state.cancel_requested:
            state.cancel("run cancelled before the review decision was applied")
            return agent._complete(state)

        if decision == "reject":
            reason = "patch rejected by reviewer"
            state.fail(f"{reason}: {comment}" if comment else reason)
            agent.trace.record("approval.rejected", paths=state.relevant_files)
            return agent._complete(state)

        if decision == "request_changes":
            agent.trace.record("approval.changes_requested", paths=state.relevant_files)
            state.patch = None
            state.patch_paths = []
            state.attempts += 1
            if not state.can_retry():
                state.fail(
                    f"fix attempts exhausted ({state.attempts}/{state.max_attempts}) "
                    "after the reviewer requested changes"
                )
                return agent._complete(state)
            state.phase = CodePilotPhase.FIXING
            self._messages[self._tool_message_index]["content"] = json.dumps(
                {
                    "status": "changes_requested",
                    "reviewer_comment": comment,
                    "message": "The patch was NOT applied. Revise it according to the "
                    "reviewer comment and call propose_patch again.",
                },
                ensure_ascii=False,
            )
            return agent._continue(
                state,
                self._messages,
                self._registry,
                start_step=self._next_step,
                created_by=self.created_by,
            )

        result = agent._apply_patch_to_state(state)
        agent.trace.record("approval.granted", paths=state.relevant_files, ok=result.ok)
        if not result.ok:
            if self._session_store is not None:
                self._session_store.mark_failed(self.session_id)
            state.fail(f"apply_patch: {result.error}")
            return agent._complete(state)
        self._messages[self._tool_message_index]["content"] = json.dumps(
            result.as_message(), ensure_ascii=False
        )
        return agent._continue(
            state,
            self._messages,
            self._registry,
            start_step=self._next_step,
            created_by=self.created_by,
        )

    def cancel(self, *, resolved_by: str | None = None) -> AgentRun:
        """Cancel a pending approval without applying its patch."""

        if self._closed:
            raise RuntimeError("approval session has already been resolved")
        if self._session_store is not None:
            self._session_store.cancel(self.session_id, resolved_by=resolved_by)
        self._closed = True
        self._state.cancel("run cancelled by approval session")
        if self._session_store is not None:
            self._session_store.update_state(self.session_id, self._state)
        self._agent.trace.record("approval.cancelled", paths=self._state.relevant_files)
        return self._agent._complete(self._state)


REVIEW_DECISIONS = frozenset({"approve", "reject", "request_changes"})
MAX_REVIEW_COMMENT_CHARS = 4_000


def validate_decision(decision: str, comment: str | None) -> None:
    """Reject unknown decisions and change requests without an explanation."""

    if decision not in REVIEW_DECISIONS:
        raise ValueError(f"unknown review decision: {decision}")
    if comment is not None and len(comment) > MAX_REVIEW_COMMENT_CHARS:
        raise ValueError(f"comment must be at most {MAX_REVIEW_COMMENT_CHARS} characters")
    if decision == "request_changes" and not (comment or "").strip():
        raise ValueError("request_changes requires a reviewer comment")


def _now() -> str:
    return datetime.now(UTC).isoformat()


class CodePilotAgent:
    def __init__(
        self,
        model: ModelClient,
        *,
        max_steps: int = 20,
        approval_callback: ApprovalCallback | None = None,
        trace: TraceRecorder | None = None,
        system_prompt: str = SYSTEM_PROMPT,
        tool_registry_factory: ToolRegistryFactory | None = None,
        session_store: SqliteApprovalSessionStore | None = None,
        workspace_root: str | Path | None = None,
        test_sandbox: str | None = None,
        context_char_budget: int = 150_000,
    ) -> None:
        if max_steps <= 0:
            raise ValueError("max_steps must be positive")
        if not system_prompt.strip():
            raise ValueError("system_prompt must not be empty")
        self.model = model
        self.max_steps = max_steps
        self.approval_callback = approval_callback
        self.trace = trace or TraceRecorder()
        self.system_prompt = system_prompt
        self.tool_registry_factory = tool_registry_factory
        self.session_store = session_store
        if context_char_budget < 2_000:
            raise ValueError("context_char_budget must be at least 2000")
        # With a workspace root every run patches and tests an isolated copy; the
        # original repository only changes when a human merges the final diff.
        self.workspace_root = Path(workspace_root) if workspace_root is not None else None
        self.test_sandbox = test_sandbox
        self.context_char_budget = context_char_budget

    def run(
        self,
        issue: str,
        repo_path: str | Path,
        *,
        created_by: str | None = None,
        state_callback: Callable[[CodePilotState], None] | None = None,
    ) -> AgentRun:
        if not issue.strip():
            raise ValueError("issue must not be empty")
        root = Path(repo_path).resolve()
        if not root.is_dir():
            raise NotADirectoryError(str(repo_path))

        state = CodePilotState(issue=issue, repo_path=root)
        if self.workspace_root is not None:
            state.workspace_path = create_workspace(root, self.workspace_root)
        if state_callback is not None:
            state_callback(state)
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": f"Repository: {root}\nIssue: {issue}"},
        ]
        registry = self._create_tool_registry(state)
        return self._continue(state, messages, registry, start_step=1, created_by=created_by)

    def resume(self, session_id: str) -> AgentRun:
        """Restore a pending approval session after a process restart."""

        if self.session_store is None:
            raise RuntimeError("resume requires a SqliteApprovalSessionStore")
        record = self.session_store.get(session_id)
        if record is None:
            raise KeyError(f"approval session not found: {session_id}")
        if record.status != "pending":
            raise RuntimeError(f"approval session has already been resolved: {session_id}")
        root = Path(record.repo_path).resolve()
        if not root.is_dir():
            raise NotADirectoryError(record.repo_path)
        state = self.session_store.restore_state(record)
        state.repo_path = root
        self._require_workspace(state)
        registry = self._create_tool_registry(state)
        return AgentRun(
            state,
            session=AgentSession(
                self,
                state,
                record.messages,
                registry,
                record.next_step,
                record.tool_message_index,
                record.session_id,
                self.session_store,
                created_by=record.created_by,
            ),
            trace_events=tuple(self.trace.events()),
        )

    def continue_decided(
        self,
        session_id: str,
        *,
        state_callback: Callable[[CodePilotState], None] | None = None,
    ) -> AgentRun:
        """Continue a run whose review decision was recorded by another process.

        The API records the decision; a worker calls this to apply it. The
        store's continuation claim makes a redelivered message a no-op error
        instead of a second execution.
        """

        if self.session_store is None:
            raise RuntimeError("continue_decided requires a SqliteApprovalSessionStore")
        record = self.session_store.get(session_id)
        if record is None:
            raise KeyError(f"approval session not found: {session_id}")
        decision = record.decision
        if decision is None:
            raise RuntimeError(
                f"approval session has no recorded review decision ({record.status}): {session_id}"
            )
        root = Path(record.repo_path).resolve()
        if not root.is_dir():
            raise NotADirectoryError(record.repo_path)
        state = self.session_store.restore_state(record)
        state.repo_path = root
        self._require_workspace(state)
        if state_callback is not None:
            state_callback(state)
        session = AgentSession(
            self,
            state,
            record.messages,
            self._create_tool_registry(state),
            record.next_step,
            record.tool_message_index,
            record.session_id,
            self.session_store,
            created_by=record.created_by,
        )
        return session.continue_with(
            decision, resolved_by=record.resolved_by, comment=record.comment
        )

    @staticmethod
    def _require_workspace(state: CodePilotState) -> None:
        if state.workspace_path is not None and not state.workspace_path.is_dir():
            raise NotADirectoryError(f"run workspace is gone: {state.workspace_path}")

    def _compact(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Shrink old tool results when the history exceeds the context budget.

        Works on a copy, so the persisted conversation stays complete.
        """

        total = len(json.dumps(messages, ensure_ascii=False))
        if total <= self.context_char_budget:
            return messages
        compacted = [dict(message) for message in messages]
        recent_from = max(0, len(compacted) - 6)
        for index, message in enumerate(compacted[:recent_from]):
            if total <= self.context_char_budget:
                break
            content = message.get("content")
            if message.get("role") != "tool" or not isinstance(content, str) or len(content) <= 400:
                continue
            omitted = len(content) - 300
            message["content"] = (
                content[:300] + f"... [older tool result compacted: {omitted} chars omitted]"
            )
            total -= omitted
        self.trace.record("context.compacted", chars=total, budget=self.context_char_budget)
        return compacted

    def _continue(
        self,
        state: CodePilotState,
        messages: list[dict[str, Any]],
        registry: ToolRegistry,
        *,
        start_step: int,
        created_by: str | None = None,
    ) -> AgentRun:
        final_message = ""
        for step in range(start_step, self.max_steps + 1):
            if self._cancel_if_requested(state):
                break
            self.trace.record("agent.step.started", step=step, phase=state.phase.value)
            response = self.model.complete(
                ModelRequest(
                    messages=tuple(self._compact(messages)), tools=tuple(registry.schemas())
                )
            )
            messages.append(self._assistant_message(response))
            self.trace.record(
                "model.completed",
                step=step,
                tool_call_count=len(response.tool_calls),
                input_tokens=response.input_tokens,
                output_tokens=response.output_tokens,
            )
            if self._cancel_if_requested(state):
                break

            if not response.tool_calls:
                final_message = response.content
                if state.patch_applied and not state.awaiting_tests and state.tests_passed is True:
                    state.phase = CodePilotPhase.COMPLETED
                elif state.phase != CodePilotPhase.WAITING_APPROVAL:
                    state.fail("model stopped before a successful test result")
                break

            state.phase = CodePilotPhase.SEARCHING
            for call_index, tool_call in enumerate(response.tool_calls):
                if self._cancel_if_requested(state):
                    break
                tool_result, should_pause = self._execute_tool(tool_call, registry, state)
                messages.append(self._tool_message(tool_call, tool_result))
                if should_pause:
                    approval_message_index = len(messages) - 1
                    # OpenAI-compatible APIs reject a history in which any tool_call
                    # lacks a tool response, so answer the calls skipped by the pause.
                    for skipped in response.tool_calls[call_index + 1 :]:
                        messages.append(
                            self._tool_message(
                                skipped,
                                {
                                    "error": "not executed: the run paused for patch approval; "
                                    "call this tool again if it is still needed"
                                },
                            )
                        )
                    session_id = uuid.uuid4().hex
                    if self.session_store is not None:
                        try:
                            self.session_store.create(
                                session_id=session_id,
                                state=state,
                                messages=messages,
                                next_step=step + 1,
                                tool_message_index=approval_message_index,
                                created_by=created_by,
                            )
                        except RuntimeError as exc:
                            state.fail(f"approval session persistence failed: {exc}")
                            self.trace.record("approval.persistence_failed", error=str(exc))
                            return self._complete(state)
                    self.trace.record(
                        "agent.paused",
                        reason="approval_required",
                        touched_paths=state.relevant_files,
                    )
                    return AgentRun(
                        state,
                        session=AgentSession(
                            self,
                            state,
                            messages,
                            registry,
                            step + 1,
                            approval_message_index,
                            session_id,
                            self.session_store,
                            created_by=created_by,
                        ),
                        trace_events=tuple(self.trace.events()),
                    )
                if state.phase in {CodePilotPhase.FAILED, CodePilotPhase.CANCELLED}:
                    break
            if state.phase in {CodePilotPhase.FAILED, CodePilotPhase.CANCELLED}:
                break
        else:
            state.fail(f"agent exceeded max_steps={self.max_steps}")

        return self._complete(state, final_message)

    def _create_tool_registry(self, state: CodePilotState) -> ToolRegistry:
        if self.tool_registry_factory is not None:
            return self.tool_registry_factory(state)
        return self._build_tool_registry(state)

    def _complete(self, state: CodePilotState, final_message: str = "") -> AgentRun:
        self._settle_workspace(state)
        self.trace.record("agent.run.completed", phase=state.phase.value, errors=state.errors)
        return AgentRun(state, final_message, trace_events=tuple(self.trace.events()))

    def _settle_workspace(self, state: CodePilotState) -> None:
        """Record the final diff once the run ends and drop the scratch copy."""

        workspace = state.workspace_path
        if workspace is None or state.phase not in {
            CodePilotPhase.COMPLETED,
            CodePilotPhase.FAILED,
            CodePilotPhase.CANCELLED,
        }:
            return
        try:
            if workspace.is_dir() and state.patch_applied:
                paths = [p for entry in state.patch_history if entry.get("applied") for p in entry["paths"]]
                state.final_diff = compute_final_diff(state.repo_path, workspace, paths) or None
        except (OSError, UnicodeDecodeError) as exc:
            state.errors.append(f"could not compute the final diff: {exc}")
        remove_workspace(workspace)
        state.workspace_path = None

    def _cancel_if_requested(self, state: CodePilotState) -> bool:
        if not state.cancel_requested:
            return False
        if state.phase != CodePilotPhase.CANCELLED:
            state.cancel()
        self.trace.record("agent.cancelled", phase=state.phase.value)
        return True

    def _build_tool_registry(self, state: CodePilotState) -> ToolRegistry:
        return ToolRegistry(
            [
                ToolSpec(
                    "search_code",
                    "Search UTF-8 source files for a case-insensitive query.",
                    {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string"},
                            "max_results": {"type": "integer", "minimum": 1, "maximum": 20},
                        },
                        "required": ["query"],
                        "additionalProperties": False,
                    },
                    lambda arguments: self._search_code(arguments, state),
                ),
                ToolSpec(
                    "read_file",
                    "Read one repository-relative UTF-8 file, optionally only a 1-based "
                    "inclusive line range (start_line/end_line) to save context.",
                    {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "start_line": {"type": "integer", "minimum": 1},
                            "end_line": {"type": "integer", "minimum": 1},
                        },
                        "required": ["path"],
                        "additionalProperties": False,
                    },
                    lambda arguments: self._read_file(arguments, state),
                ),
                ToolSpec(
                    "get_git_diff",
                    "Read the current Git diff without changing files.",
                    {
                        "type": "object",
                        "properties": {"paths": {"type": "array", "items": {"type": "string"}}},
                        "required": [],
                        "additionalProperties": False,
                    },
                    lambda arguments: self._get_git_diff(arguments, state),
                ),
                ToolSpec(
                    "propose_patch",
                    "Propose a standard unified diff. This pauses for human approval before writing.",
                    {
                        "type": "object",
                        "properties": {
                            "patch": {"type": "string"},
                            "paths": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                        },
                        "required": ["patch", "paths"],
                        "additionalProperties": False,
                    },
                    lambda arguments: self._propose_patch(arguments, state),
                ),
                ToolSpec(
                    "run_tests",
                    "Run an allow-listed pytest command as an argument array.",
                    {
                        "type": "object",
                        "properties": {
                            "command": {"type": "array", "items": {"type": "string"}, "minItems": 1}
                        },
                        "required": ["command"],
                        "additionalProperties": False,
                    },
                    lambda arguments: self._run_tests(arguments, state),
                ),
            ]
        )

    def _execute_tool(
        self,
        tool_call: ToolCall,
        registry: ToolRegistry,
        state: CodePilotState,
    ) -> tuple[dict[str, Any], bool]:
        name = tool_call.name
        if tool_call.parse_error is not None:
            error = f"{tool_call.parse_error}; resend the call with a valid JSON object"
            state.errors.append(f"{name}: {error}")
            self.trace.record("tool.completed", tool_name=name, ok=False, error=error)
            return {"error": error}, False
        self.trace.record(
            "tool.started",
            tool_name=name,
            arguments=self._safe_arguments(tool_call.arguments),
        )
        result = registry.execute(name, tool_call.arguments)
        if not result.ok:
            state.errors.append(f"{name}: {result.error}")
            self.trace.record("tool.completed", tool_name=name, ok=False, error=result.error)
            return result.as_message(), False
        self.trace.record("tool.completed", tool_name=name, ok=True, paused=result.pause)
        return result.as_message(), result.pause

    def _search_code(self, arguments: dict[str, Any], state: CodePilotState) -> ToolResult:
        state.phase = CodePilotPhase.SEARCHING
        hits = search_code(
            state.work_path,
            self._required_string(arguments, "query"),
            max_results=self._optional_int(arguments, "max_results", 20),
        )
        return ToolResult.success({"hits": [hit.__dict__ for hit in hits]})

    def _read_file(self, arguments: dict[str, Any], state: CodePilotState) -> ToolResult:
        state.phase = CodePilotPhase.SEARCHING
        path = self._required_string(arguments, "path")
        start = arguments.get("start_line")
        end = arguments.get("end_line")
        total_lines: int | None = None
        if start is not None or end is not None:
            start_line = self._optional_int(arguments, "start_line", 1)
            end_line = self._optional_int(arguments, "end_line", start_line + 199)
            content, total_lines = read_file_lines(state.work_path, path, start_line, end_line)
        else:
            content = read_file(state.work_path, path)
        state.relevant_files = list(dict.fromkeys([*state.relevant_files, path]))
        payload: dict[str, Any] = {
            "path": path,
            "content": content[:30_000],
            "truncated": len(content) > 30_000,
        }
        if total_lines is not None:
            payload.update(start_line=start_line, end_line=end_line, total_lines=total_lines)
        return ToolResult.success(payload)

    def _get_git_diff(self, arguments: dict[str, Any], state: CodePilotState) -> ToolResult:
        paths = self._optional_paths(arguments)
        if state.workspace_path is not None:
            # The isolated copy has no git history; diff it against the original instead.
            applied = [p for entry in state.patch_history if entry.get("applied") for p in entry["paths"]]
            diff = compute_final_diff(state.repo_path, state.workspace_path, paths or applied)
            return ToolResult.success(
                {"diff": diff, "note": "diff of the isolated workspace against the original repository"}
            )
        try:
            return ToolResult.success({"diff": get_git_diff(state.work_path, paths)})
        except RuntimeError as exc:
            if "not a git repository" in str(exc).lower():
                return ToolResult.success({"diff": "", "note": "not a git repository; no diff available"})
            raise

    def _propose_patch(self, arguments: dict[str, Any], state: CodePilotState) -> ToolResult:
        if state.awaiting_tests:
            return ToolResult.failure(
                "the applied patch has not been tested; call run_tests before proposing another patch"
            )
        state.patch = self._required_string(arguments, "patch")
        paths = self._required_paths(arguments)
        state.patch_paths = paths
        state.relevant_files = list(dict.fromkeys([*state.relevant_files, *paths]))
        state.phase = CodePilotPhase.WAITING_APPROVAL
        state.patch_history.append(
            {
                "round": len(state.patch_history) + 1,
                "patch": state.patch,
                "paths": list(paths),
                "proposed_at": _now(),
                "decision": None,
                "decided_by": None,
                "comment": None,
                "applied": False,
                "apply_error": None,
                "tests_passed": None,
                "test_command": None,
                "test_output_tail": None,
            }
        )
        self.trace.record("approval.requested", paths=state.relevant_files, patch_size=len(state.patch))
        if self.approval_callback is None:
            return ToolResult.success(
                {
                    "status": "waiting_approval",
                    "paths": state.relevant_files,
                    "message": "Human approval is required before applying this patch.",
                },
                pause=True,
            )
        approved = self.approval_callback(state)
        entry = state.current_patch_entry()
        if entry is not None:
            entry.update(
                decision="approve" if approved else "reject",
                decided_by="approval_callback",
                decided_at=_now(),
            )
        if not approved:
            state.fail("patch rejected by approval callback")
            return ToolResult.failure(state.errors[-1])
        return self._apply_patch_to_state(state)

    def _apply_patch_to_state(self, state: CodePilotState) -> ToolResult:
        """Apply the state patch through the single approval-controlled path."""

        if state.awaiting_tests:
            return ToolResult.failure("the applied patch has not been tested yet")
        if not state.patch:
            return ToolResult.failure("no patch is pending approval")
        entry = state.current_patch_entry()
        try:
            applied = apply_patch(
                state.work_path,
                state.patch,
                approved=True,
                allowed_paths=state.patch_paths,
            )
        except (OSError, ValueError) as exc:
            if entry is not None:
                entry["apply_error"] = str(exc)
            return ToolResult.failure(str(exc))
        if entry is not None:
            entry["applied"] = True
        state.patch_applied = True
        state.awaiting_tests = True
        state.tests_passed = None
        state.phase = CodePilotPhase.TESTING
        return ToolResult.success(
            {
                "status": "applied",
                "touched_paths": applied.touched_paths,
                "message": "Patch applied. Run tests before declaring success.",
            }
        )

    def _run_tests(self, arguments: dict[str, Any], state: CodePilotState) -> ToolResult:
        command = self._required_command(arguments)
        state.phase = CodePilotPhase.TESTING
        test_result = run_tests(
            state.work_path,
            command,
            cancel_check=lambda: state.cancel_requested,
            sandbox=self.test_sandbox,
        )
        state.tests_passed = test_result.passed
        state.test_output = "\n".join(part for part in (test_result.stdout, test_result.stderr) if part)
        entry = state.current_patch_entry()
        if entry is not None and entry.get("applied") and not test_result.cancelled:
            entry.update(
                tests_passed=test_result.passed,
                test_command=list(command),
                test_output_tail=state.test_output[-2_000:],
            )
        if test_result.cancelled:
            state.cancel(test_result.error or "test command cancelled")
        else:
            state.awaiting_tests = False
            if not test_result.passed and state.patch_applied:
                # Only failures after a patch consume fix attempts; baseline runs are free.
                state.attempts += 1
                if state.can_retry():
                    state.phase = CodePilotPhase.FIXING
                else:
                    state.fail(f"tests still failing after {state.attempts} patch attempts")
        return ToolResult.success(
            {
                "passed": test_result.passed,
                "returncode": test_result.returncode,
                "stdout": test_result.stdout[-20_000:],
                "stderr": test_result.stderr[-20_000:],
                "timed_out": test_result.timed_out,
                "cancelled": test_result.cancelled,
                "error": test_result.error,
            }
        )

    @staticmethod
    def _tool_message(tool_call: ToolCall, content: dict[str, Any]) -> dict[str, Any]:
        return {
            "role": "tool",
            "tool_call_id": tool_call.id,
            "name": tool_call.name,
            "content": json.dumps(content, ensure_ascii=False),
        }

    @staticmethod
    def _assistant_message(response: ModelResponse) -> dict[str, Any]:
        message: dict[str, Any] = {"role": "assistant", "content": response.content or None}
        if response.tool_calls:
            message["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": json.dumps(call.arguments, ensure_ascii=False),
                    },
                }
                for call in response.tool_calls
            ]
        return message

    @staticmethod
    def _required_string(arguments: dict[str, Any], key: str) -> str:
        value = arguments.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} must be a non-empty string")
        return value

    @staticmethod
    def _optional_int(arguments: dict[str, Any], key: str, default: int) -> int:
        value = arguments.get(key, default)
        if not isinstance(value, int) or isinstance(value, bool):
            raise TypeError(f"{key} must be an integer")
        return value

    @staticmethod
    def _required_paths(arguments: dict[str, Any]) -> list[str]:
        paths = arguments.get("paths")
        if not isinstance(paths, list) or not paths or not all(isinstance(path, str) for path in paths):
            raise ValueError("paths must be a non-empty string array")
        return list(dict.fromkeys(paths))

    @staticmethod
    def _optional_paths(arguments: dict[str, Any]) -> list[str]:
        paths = arguments.get("paths", [])
        if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
            raise TypeError("paths must be a string array")
        return list(dict.fromkeys(paths))

    @staticmethod
    def _required_command(arguments: dict[str, Any]) -> list[str]:
        command = arguments.get("command")
        if not isinstance(command, list) or not command or not all(isinstance(part, str) for part in command):
            raise ValueError("command must be a non-empty string array")
        return command

    @staticmethod
    def _safe_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
        safe = dict(arguments)
        if "patch" in safe and isinstance(safe["patch"], str):
            safe["patch"] = f"<unified diff: {len(safe['patch'])} chars>"
        return safe
