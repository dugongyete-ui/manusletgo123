from typing import Optional, AsyncGenerator, List, Deque
from collections import deque
import asyncio
import base64
import logging
import os
try:
    import debugpy
except ImportError:
    debugpy = None
from pydantic import TypeAdapter
from app.domain.models.message import Message, VisionImage, is_vision_capable
from app.domain.services import file_extractor
from app.domain.models.event import (
    BaseEvent,
    ErrorEvent,
    TitleEvent,
    MessageEvent,
    MessageChunkEvent,
    DoneEvent,
    ToolEvent,
    WaitEvent,
    FileToolContent,
    ShellToolContent,
    SearchToolContent,
    BrowserToolContent,
    ImageToolContent,
    ToolStatus,
    AgentEvent,
    McpToolContent,
    PlanEvent,
    PlanStatus,
    StepEvent,
    StepStatus,
)
from app.domain.services.flows.plan_act import PlanActFlow
from app.domain.services.flows.plan_act_graph import PlanActGraphFlow
from app.domain.services.agents.zip_delivery import drop_zip_member_attachments
from app.domain.services.agents.delivery_hygiene import (
    drop_junk_attachments,
    fold_loose_files_into_archive,
)
from app.core.config import get_settings
from app.domain.external.sandbox import Sandbox
from app.domain.external.browser import Browser
from app.domain.external.search import SearchEngine
from app.domain.external.file import FileStorage
from app.domain.repositories.agent_repository import AgentRepository
from app.domain.external.task import TaskRunner, Task
from app.domain.repositories.session_repository import SessionRepository
from app.domain.repositories.mcp_repository import MCPRepository
from app.domain.models.session import SessionStatus
from app.domain.models.plan import ExecutionStatus
from app.domain.services.agents.intent import (
    looks_like_stop_request,
    stop_acknowledgement,
    stopped_by_button_notice,
)
from app.domain.models.file import FileInfo
from app.domain.services.tools.mcp import MCPToolkit
from app.domain.models.tool_result import ToolResult
from app.domain.models.search import SearchResults

logger = logging.getLogger(__name__)

# How many panel-preview screenshots to keep per task. Each is ~0.2–1.5 MB in
# GridFS; 5 keeps the most recent steps visually browsable while bounding
# storage on the 512 MB Atlas free tier (older steps show the graceful
# "Screenshot unavailable" placeholder in the UI).
SCREENSHOT_KEEP_COUNT = 5


def _friendly_task_error(exc: Exception) -> str:
    """Translate raw provider exceptions into a clear, actionable message.

    Raw exceptions like ``Error code: 401 - {'error': {'message': ...}}`` are
    meaningless to end users. Map the common provider failures to short,
    actionable guidance while the full traceback still goes to the server log.
    """
    # Runtime-contract wall-clock guard (runtime.config.json
    # agent.task_timeout_ms) — must surface its own clear message, never the
    # generic "Task error: ..." fallback.
    if isinstance(exc, _TaskTimeoutError):
        return str(exc)

    import openai as _openai

    if isinstance(exc, _openai.AuthenticationError):
        return (
            "API key ditolak oleh provider (401). Periksa kecocokan API_KEY dan "
            "API_BASE — key NVIDIA (nvapi-…) hanya untuk "
            "https://integrate.api.nvidia.com/v1, key OpenRouter (sk-or-…) hanya "
            "untuk https://openrouter.ai/api/v1. / The API key was rejected: make "
            "sure API_KEY matches API_BASE, then restart the app."
        )
    if isinstance(exc, _openai.RateLimitError):
        return (
            "Model provider sedang membatasi permintaan (429 / kuota habis). "
            "Tunggu beberapa saat lalu coba lagi, atau ganti API key/provider. / "
            "Rate limit reached — wait a moment or switch to another API key."
        )
    if isinstance(exc, _openai.PermissionDeniedError):
        return (
            "API key tidak memiliki akses ke model ini (403). Periksa MODEL_NAME "
            "dan paket kuota akun Anda. / The API key cannot access this model — "
            "check MODEL_NAME and your account quota."
        )
    if isinstance(exc, _openai.NotFoundError) and "model" in str(exc).lower():
        return (
            "Model tidak ditemukan (404). MODEL_NAME mungkin sudah tidak tersedia "
            "di provider — ganti ke model yang aktif. / Model not found — update "
            "MODEL_NAME to an available model and restart."
        )
    # Context-overflow (NVIDIA 400/1261 "Prompt exceeds max length") that
    # survived even the agent's emergency compaction ladder — e.g. a single
    # tool result larger than the whole context window.
    _text = str(exc).lower()
    if (
        "1261" in _text
        or "exceeds max length" in _text
        or "prompt is too long" in _text
        or "context length" in _text
        or "too many input tokens" in _text
    ):
        return (
            "Konteks percakapan agent melebihi batas panjang prompt model "
            "(error 1261) dan tidak cukup ter-padatkan otomatis. Coba jalankan "
            "ulang task ini di sesi baru, atau pecah menjadi beberapa task "
            "yang lebih kecil. / The agent conversation exceeded the model's "
            "prompt-length limit even after emergency compaction — retry in a "
            "new session or split the task into smaller steps."
        )
    return f"Task error: {exc}"


class _TaskTimeoutError(Exception):
    """Raised when an agent run exceeds the runtime-contract wall clock."""


class AgentTaskRunner(TaskRunner):
    """Agent task that can be cancelled"""
    def __init__(
        self,
        session_id: str,
        agent_id: str,
        user_id: str,
        sandbox: Sandbox,
        browser: Browser,
        agent_repository: AgentRepository,
        session_repository: SessionRepository,
        file_storage: FileStorage,
        mcp_repository: MCPRepository,
        search_engine: Optional[SearchEngine] = None,
        project_instruction: Optional[str] = None,
        knowledge: Optional[list] = None,
        agent_persona: Optional[str] = None,
        knowledge_repository=None,
    ):
        self._session_id = session_id
        self._agent_id = agent_id
        self._user_id = user_id
        self._sandbox = sandbox
        self._browser = browser
        self._search_engine = search_engine
        self._repository = agent_repository
        self._session_repository = session_repository
        self._file_storage = file_storage
        self._mcp_repository = mcp_repository
        self._knowledge_repository = knowledge_repository
        self._mcp_tool = MCPToolkit()
        # Pre-edit snapshots per tool_call_id so the UI can show the Diff /
        # Original / Modified tabs (official Manus text_editor behaviour):
        # captured when a file_write / file_str_replace CALLING event arrives,
        # consumed when the matching CALLED event is enriched with content.
        self._file_old_by_call: Dict[str, str] = {}
        # Circuit breaker for panel-preview screenshots: when the browser VM is
        # under load each failed capture costs a full 10 s deadline. After a
        # timeout, skip further attempts for a while so tool events keep
        # flowing at full speed (the VNC takeover view still shows the page).
        self._screenshot_skip_until: float = 0.0
        # Newest screenshot file ids for this task (retention: keep the last
        # SCREENSHOT_KEEP_COUNT previews and delete older ones — see
        # _get_browser_screenshot). Keeping a few means the user can scroll
        # a handful of steps back and still SEE the panel preview instead of
        # a placeholder; older ones are freed to guard the 512 MB Atlas tier.
        self._recent_screenshot_ids: Deque[str] = deque(maxlen=SCREENSHOT_KEEP_COUNT)

        # Orchestration engine switch (data-driven, no code edit needed):
        #   AGENT_FLOW_ENGINE=langgraph → LangGraph StateGraph driver (default)
        #   AGENT_FLOW_ENGINE=custom    → original hand-rolled while-loop
        # Both classes share the SAME agents, prompts, tools and event
        # contract — see flows/plan_act_graph.py.
        _flow_cls = (
            PlanActGraphFlow
            if get_settings().agent_flow_engine == "langgraph"
            else PlanActFlow
        )
        self._flow = _flow_cls(
            self._agent_id,
            self._repository,
            self._session_id,
            self._session_repository,
            self._sandbox,
            self._browser,
            self._mcp_tool,
            self._search_engine,
            project_instruction=project_instruction,
            knowledge=knowledge,
            agent_persona=agent_persona,
        )
        # The Task currently being pumped by run(). The rate-limit notice
        # callback (fired from inside the agents' retry loops) needs it to
        # stream "waiting for the provider" messages into the chat.
        self._active_task = None
        # Wire the agents' patient-retry notices into the chat stream so a
        # multi-minute provider rate limit shows as a friendly waiting
        # message instead of a frozen screen.
        for _agent in (self._flow.planner, self._flow.executor):
            _agent.rate_limit_notice = self._emit_rate_limit_notice

        # ── Agent orchestrator contract v1.0: per-run task context ─────
        # The ManusGate / notification event bus / global confirmation
        # store key everything by (task_id, session_id, user_id). One chat
        # message = one contract "task" = one run id, stamped onto BOTH
        # agents (planner + executor) so the gate can attribute every
        # tool call, event and confirmation to this run.
        import uuid as _uuid
        self._run_task_id = _uuid.uuid4().hex[:12]
        self._run_failed = False
        # Set True by the run-level watchdog (run()) when the wall clock
        # breaches — the impl's CancelledError handler then finalizes the
        # session as an auto-stop (resumable) instead of a user stop.
        self._timed_out = False
        for _agent in (self._flow.planner, self._flow.executor):
            _agent.task_context = {
                "task_id": self._run_task_id,
                "session_id": self._session_id,
                "user_id": self._user_id,
            }

    async def _emit_rate_limit_notice(self, text: str) -> None:
        """User-facing notice while the agent waits out a provider rate limit.

        Called (and awaited) from BaseAgent's patient 429 retry loop. Emits a
        progress message into the live chat stream and persists it, so both
        live viewers and replay users see that the task is waiting, not dead.
        Best-effort: a failure here must never break the retry loop itself.
        """
        task = self._active_task
        if task is None:
            return
        try:
            await self._put_and_add_event(
                task, MessageEvent(role="assistant", message=text, is_progress=True)
            )
        except Exception:
            logger.debug("rate-limit notice could not be emitted", exc_info=True)

    async def _propose_learnings(self, task, user_message: str) -> None:
        """Post-task learning distillation (Manus knowledge loop, auto-accept).

        Distils durable learnings from the finished run and saves them
        directly as ACTIVE knowledge items — accepted automatically, they
        ride along in future sessions with ZERO user interaction. Nothing is
        emitted into the chat: the pending accept/reject card read as
        unprofessional to end users (product decision — same call as hiding
        the validation gate card). A failed per-item save simply skips that
        item (reject-on-error, also silent). Strictly best-effort overall:
        no repo, a discuss turn, an empty plan, or any failure means no
        learning is stored.
        """
        try:
            if self._knowledge_repository is None:
                return
            # Only real work teaches anything: require a plan with steps and
            # an executor that actually ran (memory beyond its system prompt).
            plan = getattr(self._flow, "plan", None)
            if plan is None or not plan.steps:
                return
            executor_memory = getattr(self._flow.executor, "memory", None)
            if executor_memory is None or len(executor_memory.get_messages()) < 3:
                return

            # Compact run digest: user request + step outcomes + final summary.
            lines: list[str] = [f"User request: {user_message[:800]}"]
            for step in plan.steps:
                outcome = step.result or step.error or ""
                lines.append(
                    f"Step '{step.description[:200]}': {step.status.value}"
                    + (f" — {outcome[:300]}" if outcome else "")
                )
            try:
                for msg in executor_memory.get_messages()[-6:]:
                    content = msg.content
                    if isinstance(content, list):
                        content = "".join(
                            b.get("text", "") for b in content if isinstance(b, dict)
                        )
                    text = (content or "").strip()
                    if text and msg.type in ("ai", "human"):
                        lines.append(f"{msg.type}: {text[:500]}")
            except Exception:
                pass
            digest = "\n".join(lines)

            from app.domain.services.agents.knowledge_learner import propose_learnings
            from app.domain.models.knowledge import (
                KnowledgeItem,
                KnowledgeKind,
                KnowledgeStatus,
            )

            items = await propose_learnings(digest, user_message)
            if not items:
                return

            # Auto-accept: lessons land ACTIVE and ride along silently. A
            # save error skips just that item — reject-on-error, no chat.
            saved = 0
            for text in items:
                try:
                    item = KnowledgeItem(
                        user_id=self._user_id,
                        content=text,
                        kind=KnowledgeKind.LEARNING,
                        status=KnowledgeStatus.ACTIVE,
                        source_session_id=self._session_id,
                    )
                    await self._knowledge_repository.save(item)
                    saved += 1
                except Exception:
                    logger.debug(
                        "auto-accepted learning could not be saved — skipped",
                        exc_info=True,
                    )

            # Deliberately NO KnowledgeEvent: the chat must stay clean.
            if saved:
                logger.info(
                    "Session %s: auto-accepted %d learning(s) for future sessions",
                    self._session_id, saved,
                )
        except Exception:
            logger.debug("learning proposal skipped", exc_info=True)

    async def _put_and_add_event(self, task: Task, event: AgentEvent) -> None:
        event_id = await task.output_stream.put(event.model_dump_json())
        event.id = event_id
        # MessageChunkEvents are transient streaming tokens — stream them to the
        # client in real time but do NOT persist them to the session history.
        if not isinstance(event, MessageChunkEvent):
            await self._session_repository.add_event(self._session_id, event)
    
    async def _pop_event(self, task: Task) -> Optional[AgentEvent]:
        event_id, event_str = await task.input_stream.pop()
        if event_str is None:
            logger.warning(f"Agent {self._agent_id} received empty message from input stream")
            return None
        event = TypeAdapter(AgentEvent).validate_json(event_str)
        event.id = event_id
        return event
    
    async def _get_browser_screenshot(self) -> str:
        """Capture the current page for the tool panel — strictly best-effort.

        The browser may be busy rendering a heavy page (or the CDP websocket
        may go silent) right after a click/navigation. The agent task must
        NEVER stall on a panel preview: short deadline, swallow every failure
        and return "" so the tool event still flows through immediately.
        """
        try:
            import time as _time
            if _time.monotonic() < self._screenshot_skip_until:
                # A recent capture timed out — the browser is busy/thrashing;
                # skip preview attempts until the breaker window expires.
                return ""
            screenshot = await asyncio.wait_for(
                self._browser.screenshot(), timeout=10.0
            )
        except asyncio.TimeoutError:
            import time as _time
            self._screenshot_skip_until = _time.monotonic() + 120.0
            logger.warning(
                "Browser screenshot timed out (10s) — skipping panel preview "
                "for 120s (circuit breaker)"
            )
            return ""
        except Exception as e:
            logger.warning(f"Browser screenshot failed — skipping panel preview: {e}")
            return ""
        try:
            result = await self._file_storage.upload_file(screenshot, "screenshot.png", self._user_id)
            # Retention: browser screenshots are transient panel previews.
            # Keeping every one (~1.5MB each, dozens per task) exhausted the
            # 512MB Atlas free tier mid-task and blocked ALL writes (task
            # died). Keep only the SCREENSHOT_KEEP_COUNT newest per session:
            # delete the oldest overflow entry now that the new upload
            # succeeded.
            self._recent_screenshot_ids.append(result.file_id)
            if len(self._recent_screenshot_ids) == self._recent_screenshot_ids.maxlen:
                evicted = self._recent_screenshot_ids[0]
                if evicted != result.file_id:
                    try:
                        await self._file_storage.delete_file(evicted, self._user_id)
                    except Exception as del_exc:
                        # Best-effort only — a stale preview lingering in GridFS
                        # is harmless compared to breaking the tool event flow.
                        logger.debug(f"Old screenshot {evicted} cleanup skipped: {del_exc}")
            return result.file_id
        except Exception as e:
            logger.warning(f"Browser screenshot upload failed: {e}")
            return ""

    # Hard cap on any single file synced to GridFS. The storage tier is
    # 512MB TOTAL — one runaway archive (426MB "chatgpt-clone.zip" with
    # node_modules inside) exhausted it and blocked writes cluster-wide.
    # Legitimate deliverables in a chat context stay far below this.
    _SYNC_MAX_FILE_BYTES = 100 * 1024 * 1024

    def _manual_root_files(self) -> frozenset:
        """Filenames of the scaffolded manual at project/ root (cached)."""
        try:
            from app.infrastructure.external.sandbox.workspace_scaffold import (
                manual_root_filenames,
            )
            return manual_root_filenames()
        except Exception:
            return frozenset()

    def _is_protected_delivery_path(self, file_path: str) -> bool:
        """Paths that must NEVER be synced as a user deliverable.

        The manual scaffolding lives at {home}/project/ — its ROOT files
        (exact scaffold set: AGENTS.md, WORKFLOW.md, …) and project/skills/**
        are platform files, not task output. Builds intentionally live in
        subfolders (project/<app-name>/**) and MUST sync. Two zones are
        protected:

          * {home}/project/<manual root file> + {home}/project/skills/**
            — the manual itself. A model that file_read's or re-writes its
            own manual must not leak it into the session's file list (live
            incident: AGENTS.md delivered to the user as a chat file).
          * {home}/upload   — the landing zone for files the USER sent;
            re-delivering the user's own uploads back to them is noise.
        A task-produced document at project/report.md (not in the scaffold
        set) is NOT blocked — only the manual's own filenames are.
        """
        home = getattr(self._sandbox, "user_home", None)
        if not home or not file_path:
            return False
        p = file_path.rstrip("/")
        up = f"{home}/upload"
        if p == up or p.startswith(up + "/"):
            return True
        proj = f"{home}/project"
        if p == proj:
            return True  # the manual dir itself is never a deliverable
        if p.startswith(proj + "/"):
            rel = p[len(proj) + 1:]
            first = rel.split("/", 1)[0]
            if "/" not in rel and first in self._manual_root_files():
                return True  # the manual's own root files
            if first == "skills":
                return True  # skill playbooks
        return False

    async def _sync_file_to_storage(
        self, file_path: str, *, add_to_session: bool = True
    ) -> Optional[FileInfo]:
        """Upload or update file and return FileInfo.

        ``add_to_session=False`` uploads to GridFS WITHOUT linking the file
        into the session's visible file list. Used for every mid-task sync
        (tool read-backs, artifact sweeps, step attachments): those uploads
        are *candidates* — the file becomes user-visible ONLY when the final
        summary's merge decides it is a deliverable (single zip for builds,
        the file itself for documents). This is what makes the session file
        list match the delivery contract instead of showing every
        intermediate version the tools ever touched.
        """
        import mimetypes
        try:
            if self._is_protected_delivery_path(file_path):
                logger.info(
                    "Agent %s refused to sync protected path %s "
                    "(manual/upload zone — never a deliverable)",
                    self._agent_id, file_path,
                )
                return None
            file_info = (
                await self._session_repository.get_file_by_path(self._session_id, file_path)
                if add_to_session else None
            )
            file_data = await self._sandbox.file_download(file_path)
            # Quota protection: refuse to push runaway-huge files into the
            # shared 512MB storage tier. The sanitize/auto-bundle layers
            # normally shrink bloated archives long before this point —
            # this is the last line of defence for any other path.
            try:
                data_size = file_data.getbuffer().nbytes
            except Exception:
                data_size = 0
            if data_size > self._SYNC_MAX_FILE_BYTES:
                logger.warning(
                    "Agent %s refused to sync %s (%.0fMB > %dMB cap) — "
                    "storage quota protected",
                    self._agent_id, file_path, data_size / 1048576,
                    self._SYNC_MAX_FILE_BYTES // 1048576,
                )
                return None
            if file_info:
                await self._session_repository.remove_file(self._session_id, file_info.file_id)
            file_name = file_path.split("/")[-1]
            content_type, _ = mimetypes.guess_type(file_name)
            file_info = await self._file_storage.upload_file(file_data, file_name, self._user_id, content_type=content_type)
            file_info.file_path = file_path
            if add_to_session:
                await self._session_repository.add_file(self._session_id, file_info)
            return file_info
        except Exception as e:
            # Concise one-line warning — a full traceback here floods the
            # console and looks broken to users watching the logs. Missing
            # files are common when the model *claims* an output before the
            # command that creates it has run; the path is retried later at
            # step completion / final summary (see _sync_run_artifacts).
            logger.warning(
                "Agent %s could not sync %s yet (%s) — will retry at the "
                "next sync point",
                self._agent_id, file_path, type(e).__name__,
            )

    # ── User-home artifact scan ────────────────────────────────────────────────
    # Shell-created files (`cat > index.html <<EOF`, scripts, exports…) are
    # invisible to the file_write tracking above, and models sometimes CLAIM
    # an output file before actually creating it. Scanning the user's home
    # directory and diffing against a baseline taken at task start makes
    # delivery deterministic: whatever actually exists at the end gets
    # delivered with the summary — no matter how it was created.
    _SCAN_MAX_DEPTH = 3
    _SCAN_MAX_ENTRIES = 400
    # Dependency / runtime caches that must NEVER be treated as user
    # artifacts. A single `npm install` creates hundreds of node_modules
    # files; syncing them one-by-one froze a live task for 2m46s (every
    # step/plan event was held hostage behind the uploads) and burned ~400
    # GridFS uploads on the 512MB Atlas tier. They are restorable with a
    # package manager — never deliverables. (Dot-directories like .git are
    # already skipped by the dotfile rule below.)
    _SCAN_JUNK_DIRS = frozenset({
        "node_modules", "bower_components", "__pycache__", "venv",
        "target", "coverage",
    })

    async def _scan_user_home_files(self) -> dict:
        """Recursively map {absolute_path: size} for files under the user home.

        Skips the upload/ landing zone (files the user sent — already in
        storage) and dotfiles. Returns {} when the sandbox has no user_home
        concept or the directory is not listable — never raises.
        """
        home = getattr(self._sandbox, "user_home", None)
        if not home:
            return {}
        found: dict = {}

        async def _walk(path: str, depth: int) -> None:
            if depth > self._SCAN_MAX_DEPTH or len(found) >= self._SCAN_MAX_ENTRIES:
                return
            try:
                result = await self._sandbox.file_list(path)
            except Exception:
                return
            if not (result and result.success and result.data):
                return
            # result.data arrives as a DICT from the sandbox HTTP API
            # (ToolResult.data) — getattr() would look for an *attribute*
            # named "entries" and always miss the dict key, silently
            # disabling the whole artifact scan (shell-created files never
            # reached the user). Access both shapes defensively.
            data = result.data
            raw_entries = (
                data.get("entries")
                if isinstance(data, dict)
                else getattr(data, "entries", None)
            ) or []
            # The workspace operating manual (scaffolded at
            # {home}/project/ — its exact root file set + skills/) is
            # platform scaffolding, not a deliverable: never scan those,
            # never sync them, never deliver them. Builds intentionally
            # live in project/<app-name>/ subfolders — those ARE scanned,
            # as are task-produced documents at project/ root that are not
            # part of the manual. Marker-based (contents of THIS directory)
            # so a genuine build folder named "project" (without the
            # manual files) is still scanned normally.
            manual_root_set: frozenset = frozenset()
            if path == f"{home}/project":
                entry_names = {
                    (e.get("name") if isinstance(e, dict)
                     else getattr(e, "name", "") or "")
                    for e in raw_entries
                }
                if "AGENTS.md" in entry_names and "skills" in entry_names:
                    manual_root_set = self._manual_root_files()
            for entry in raw_entries:
                if isinstance(entry, dict):
                    name = entry.get("name") or ""
                    is_dir = entry.get("type") == "dir"
                    size = entry.get("size") or 0
                else:
                    name = getattr(entry, "name", "")
                    is_dir = getattr(entry, "type", "") == "dir"
                    size = getattr(entry, "size", 0) or 0
                if not name or name.startswith("."):
                    continue
                # Manual root: skip the manual's own files and the skills/
                # playbooks; scan build subfolders and task documents.
                if name in manual_root_set or (
                    manual_root_set and name == "skills"
                ):
                    continue
                child = f"{path.rstrip('/')}/{name}"
                if is_dir:
                    if name == "upload" or name in self._SCAN_JUNK_DIRS:
                        continue
                    await _walk(child, depth + 1)
                else:
                    found[child] = size or 0

        await _walk(home, 0)
        return found

    async def _sync_run_artifacts(
        self,
        baseline: dict,
        files_written: List[FileInfo],
        pending: set,
    ) -> None:
        """Sync every new/changed file in the user home + retry pending paths.

        Called at each step completion and right before the final summary is
        assembled — the moments when the shell has usually finished writing.
        Files already tracked in files_written keep their latest synced
        version only when the on-disk size changed.
        """
        candidates: List[str] = []

        current = await self._scan_user_home_files()
        if current:
            tracked_sizes = {
                fw.file_path: None for fw in files_written
            }  # presence only; size of the synced copy is unknown
            for path, size in current.items():
                base_size = baseline.get(path)
                if base_size is None or base_size != size:
                    if path not in tracked_sizes or base_size is not None:
                        candidates.append(path)
        # Retry paths that failed earlier (claimed before they existed).
        candidates.extend(p for p in pending if p not in candidates)

        # Cross-session guard: a candidate whose exact (path, size) was
        # already delivered to this user by ANOTHER session's final summary
        # is contamination, not a new artifact — the shared home lets
        # concurrent tasks "discover" each other's outputs after their own
        # baseline was taken (live incident: hello.txt re-delivered by two
        # later sessions). Explicit model attachments are NOT filtered —
        # only this automatic sweep is.
        from app.domain.services.agents import delivery_ledger
        candidates = [
            p for p in candidates
            if not delivery_ledger.seen(
                self._user_id, p, current.get(p)
            )
        ]

        for path in candidates:
            try:
                # Candidate upload only — never enters the session file list
                # here; the final-summary merge makes that decision.
                file_info = await self._sync_file_to_storage(
                    path, add_to_session=False
                )
            except Exception as e:
                logger.warning("Artifact sync failed for %s: %s", path, e)
                continue
            if file_info:
                pending.discard(path)
                baseline[path] = current.get(path, file_info.size or 0)
                files_written[:] = [
                    f for f in files_written if f.file_path != file_info.file_path
                ]
                files_written.append(file_info)
                logger.info(
                    "Agent %s artifact candidate synced: %s", self._agent_id, path
                )
            else:
                pending.add(path)
    
    async def _sync_file_to_sandbox(self, file_id: str) -> Optional[FileInfo]:
        """Download file from storage to sandbox.

        Always returns FileInfo when the GridFS download succeeds, even if the
        sandbox upload fails.  Vision images and text-extractable files only
        need the file_id (they pull bytes from GridFS directly), so dropping
        the attachment when the sandbox path fails would silently block vision
        processing.  file_path is set only when the sandbox upload succeeds;
        the downstream code already filters sandbox_attachments by file_path.
        """
        # Step 1: Download from GridFS — if this fails there is nothing to do.
        try:
            file_data, file_info = await self._file_storage.download_file(file_id, self._user_id)
        except Exception as e:
            logger.exception(f"Agent {self._agent_id} failed to download file {file_id} from storage: {e}")
            return None

        # Step 2: Upload to sandbox filesystem — non-fatal; vision/extractable
        # files don't need the sandbox path so we proceed regardless.
        safe_name = f"{file_id[:8]}_{file_info.filename}" if file_info.filename else file_id
        upload_dir = getattr(self._sandbox, 'upload_dir', '/home/runner/upload')
        file_path = f"{upload_dir}/{safe_name}"
        try:
            result = await self._sandbox.file_upload(file_data, file_path)
            if result.success:
                file_info.file_path = file_path
                logger.debug(f"Agent {self._agent_id}: file {file_info.filename!r} uploaded to sandbox at {file_path}")
            else:
                logger.warning(
                    f"Agent {self._agent_id}: sandbox upload returned failure for {file_info.filename!r} "
                    f"(file_id={file_id}) — keeping file_id for vision/extraction fallback"
                )
        except Exception as e:
            logger.warning(
                f"Agent {self._agent_id}: sandbox upload raised exception for {file_info.filename!r} "
                f"(file_id={file_id}): {e} — keeping file_id for vision/extraction fallback"
            )

        return file_info

    async def _sync_message_attachments_to_storage(self, event: MessageEvent) -> None:
        """Sync FINAL message attachments into storage + the session file list.

        This is the single point where a file becomes user-visible: mid-task
        uploads are candidates (``add_to_session=False``), and only the
        final summary's merge result lands here. For attachments already
        uploaded during the run (they carry a file_id), we link them into
        the session — replacing a stale same-path entry so the list shows
        the newest delivered version exactly once.
        """
        attachments: List[FileInfo] = []
        try:
            if event.attachments:
                for attachment in event.attachments:
                    if attachment.file_id:
                        try:
                            existing = await self._session_repository.get_file_by_path(
                                self._session_id, attachment.file_path
                            )
                            if existing and existing.file_id != attachment.file_id:
                                await self._session_repository.remove_file(
                                    self._session_id, existing.file_id
                                )
                            if not existing or existing.file_id != attachment.file_id:
                                await self._session_repository.add_file(
                                    self._session_id, attachment
                                )
                        except Exception as link_exc:
                            # Linking is idempotent-ish and best-effort: a
                            # duplicate entry is cosmetic, a broken message
                            # is not.
                            logger.warning(
                                "Agent %s could not link delivered file %s "
                                "to the session list: %s",
                                self._agent_id, attachment.file_path, link_exc,
                            )
                        attachments.append(attachment)
                        continue
                    file_info = await self._sync_file_to_storage(attachment.file_path)
                    if file_info:
                        attachments.append(file_info)
            event.attachments = attachments
        except Exception as e:
            logger.exception(f"Agent {self._agent_id} failed to sync attachments to storage: {e}")
    
    async def _sync_message_attachments_to_sandbox(self, event: MessageEvent) -> None:
        """Sync message attachments and update event attachments"""
        attachments: List[FileInfo] = []
        try:
            if event.attachments:
                for attachment in event.attachments:
                    file_info = await self._sync_file_to_sandbox(attachment.file_id)
                    if file_info:
                        attachments.append(file_info)
                        await self._session_repository.add_file(self._session_id, file_info)
            event.attachments = attachments
        except Exception as e:
            logger.exception(f"Agent {self._agent_id} failed to sync attachments to event: {e}")
    

    # File-writing function names — these produce output files we should deliver to the user
    _FILE_WRITE_FUNCTIONS = {"file_write", "file_str_replace", "image_download"}

    # TODO: refactor this function
    async def _handle_tool_event(self, event: ToolEvent) -> Optional[FileInfo]:
        """Generate tool content. Returns FileInfo when a file is written to storage."""
        synced_file: Optional[FileInfo] = None
        try:
            # Capture pre-write file content so the UI can show Diff / Original.
            if (
                event.status == ToolStatus.CALLING
                and event.tool_name == "file"
                and event.function_name in ("file_write", "file_str_replace")
                and "file" in event.function_args
            ):
                try:
                    file_path = event.function_args["file"]
                    prior = await self._sandbox.file_read(file_path)
                    if prior and prior.success and isinstance(prior.data, dict):
                        self._file_old_by_call[event.tool_call_id] = prior.data.get("content", "") or ""
                except Exception:
                    # New file / missing file — no original content.
                    logger.debug(
                        f"Agent {self._agent_id} no prior content for {event.function_args.get('file')}"
                    )
            if event.status == ToolStatus.CALLED:
                if event.tool_name == "browser":
                    screenshot = await self._get_browser_screenshot()
                    if event.function_name == "browser_console_exec":
                        js_code = event.function_args.get("javascript", "")
                        js_result = None
                        if event.function_result and hasattr(event.function_result, "data"):
                            js_result = (event.function_result.data or {}).get("result")
                        event.tool_content = BrowserToolContent(screenshot=screenshot, js_code=js_code, js_result=js_result)
                    elif event.function_name == "browser_console_view":
                        js_result = None
                        if event.function_result and hasattr(event.function_result, "data"):
                            js_result = (event.function_result.data or {}).get("logs")
                        event.tool_content = BrowserToolContent(screenshot=screenshot, js_result=js_result)
                    else:
                        event.tool_content = BrowserToolContent(screenshot=screenshot)
                elif event.tool_name == "search":
                    search_results: ToolResult[SearchResults] = event.function_result
                    logger.debug(f"Search tool results: {search_results}")
                    # Guard: a FAILED search (engine error, WAF block, invalid
                    # args) has data=None — .data.results would raise and the
                    # except below would leave tool_content EMPTY (blank UI).
                    search_items: list = []
                    if (
                        search_results is not None
                        and search_results.success
                        and search_results.data is not None
                        and hasattr(search_results.data, "results")
                    ):
                        search_items = search_results.data.results or []
                    event.tool_content = SearchToolContent(results=search_items)
                elif event.tool_name == "shell":
                    # Resolve the actual shell session id. Prefer the explicit
                    # `id` argument; when the agent omitted it (recommended for
                    # shell_exec — the toolkit auto-creates a fresh session),
                    # recover the id from the tool result data. Without this
                    # fallback every id-less shell_exec landed in the else
                    # branch and stored the literal string "(No Console)",
                    # which the frontend then rendered as "undefined undefined"
                    # garbage (it iterates console entries as records).
                    shell_session_id = event.function_args.get("id")
                    if not shell_session_id:
                        fr_data = getattr(event.function_result, "data", None)
                        if isinstance(fr_data, dict):
                            shell_session_id = fr_data.get("session_id")
                    if shell_session_id:
                        try:
                            shell_result = await self._sandbox.view_shell(shell_session_id, console=True)
                        except Exception as exc:
                            logger.debug(
                                f"Agent {self._agent_id} view_shell({shell_session_id}) failed: {exc}"
                            )
                            shell_result = None
                        console_data = (
                            (shell_result.data or {}).get("console", [])
                            if (shell_result and shell_result.success)
                            else []
                        )
                        event.tool_content = ShellToolContent(
                            console=console_data, session_id=shell_session_id
                        )
                    else:
                        # No shell id anywhere — usually a FAILED invocation
                        # (e.g. invalid args). Surface the actual error message
                        # instead of the misleading "(No Console)".
                        fr = event.function_result
                        err_msg = ""
                        if fr is not None and getattr(fr, "success", True) is False and getattr(fr, "message", None):
                            err_msg = fr.message
                        event.tool_content = ShellToolContent(console=err_msg or "(No Console)")
                elif event.tool_name == "file":
                    fn = event.function_name
                    result = event.function_result
                    if fn in ("file_list_dir", "file_find_by_name"):
                        # Directory listing / file search: show the real
                        # listing text instead of a misleading "(No Content)".
                        # file_list_dir data = {"listing": str, "entries": [...]};
                        # file_find_by_name data = {"path": str, "files": [...]}.
                        listing = ""
                        if result and result.success and isinstance(result.data, dict):
                            listing = result.data.get("listing", "") or ""
                            if not listing and fn == "file_find_by_name":
                                listing = "\n".join(result.data.get("files") or [])
                        if not listing:
                            listing = (result.message if result else "") or "(No Content)"
                        event.tool_content = FileToolContent(content=listing)
                    elif fn in ("file_delete", "file_move", "file_copy"):
                        # Status operations: show the actual result message
                        # (e.g. "Deleted: /path", "Moved: a → b") — the file no
                        # longer exists at the source so there is no content to
                        # display, but the viewer must not look empty/blank.
                        msg = (result.message if result else "") or "(No Content)"
                        event.tool_content = FileToolContent(content=msg)
                    elif "file" in event.function_args:
                        file_path = event.function_args["file"]
                        file_read_result = await self._sandbox.file_read(file_path)
                        file_content: str = (file_read_result.data or {}).get("content", "") if (file_read_result and file_read_result.success) else ""
                        old_content = self._file_old_by_call.pop(event.tool_call_id, None)
                        # When the operation FAILED the read-back is empty or
                        # stale — surface the error message so the file viewer
                        # shows what went wrong instead of a blank pane. The
                        # error text is DISPLAY-ONLY: it must never be treated
                        # as real file content for artifact syncing below.
                        display_content = file_content
                        if (
                            not file_content
                            and result is not None
                            and getattr(result, "success", True) is False
                            and getattr(result, "message", None)
                        ):
                            display_content = result.message
                        # Only expose old_content when there was a prior snapshot
                        # (enables the Diff / Original / Modified tabs).
                        event.tool_content = FileToolContent(
                            content=display_content,
                            old_content=old_content,
                        )
                        if file_content and event.function_name in self._FILE_WRITE_FUNCTIONS:
                            # Upload as a delivery CANDIDATE only — the file
                            # becomes user-visible when the final summary's
                            # merge decides it is a deliverable. Reads
                            # (file_read) never sync at all: reading a file
                            # (e.g. the workspace manual AGENTS.md) must
                            # never deliver it (live incident: the manual
                            # leaked into a user's chat file list).
                            file_info = await self._sync_file_to_storage(
                                file_path, add_to_session=False
                            )
                            # Track written files so they can be auto-attached to the response
                            if file_info:
                                synced_file = file_info
                    else:
                        # No `file` argument in the call — usually a failed
                        # invocation (e.g. file_write without the required
                        # `file` path). Show the actual outcome/error text
                        # instead of a misleading "(No Content)".
                        msg = (result.message if result is not None else "") or "(No Content)"
                        event.tool_content = FileToolContent(content=msg)
                elif event.tool_name == "image":
                    image_result = event.function_result
                    if event.function_name == "image_search_web":
                        results = []
                        if image_result and image_result.success and image_result.data:
                            results = image_result.data.results if hasattr(image_result.data, "results") else []
                        event.tool_content = ImageToolContent(results=results)
                    elif event.function_name == "image_generate":
                        gen_url = None
                        gen_prompt = event.function_args.get("prompt", "")
                        gen_model = event.function_args.get("model", "flux-schnell")
                        if image_result and image_result.success and image_result.data:
                            gen_url = getattr(image_result.data, "url", None)
                            gen_prompt = getattr(image_result.data, "revised_prompt", None) or gen_prompt
                            gen_model = getattr(image_result.data, "model", gen_model)
                        event.tool_content = ImageToolContent(
                            generated_url=gen_url,
                            generated_prompt=gen_prompt,
                            generated_model=gen_model,
                        )
                    elif event.function_name == "image_download":
                        file_path = event.function_args.get("file_path") or event.function_args.get("url", "")
                        downloaded = None
                        if image_result and image_result.success and image_result.data:
                            downloaded = image_result.data.get("file_path") if isinstance(image_result.data, dict) else None
                        downloaded_file_id = None
                        if downloaded:
                            synced_file = await self._sync_file_to_storage(
                                downloaded, add_to_session=False
                            )
                            if synced_file and synced_file.file_id:
                                downloaded_file_id = synced_file.file_id
                        event.tool_content = ImageToolContent(
                            downloaded_file=downloaded or file_path,
                            downloaded_file_id=downloaded_file_id,
                        )
                elif event.tool_name == "message":
                    # message_notify_user / message_ask_user — no special content needed,
                    # the text is streamed directly by the execution agent.
                    logger.debug(f"Agent {self._agent_id} received message tool event: {event.function_name}")
                elif event.tool_name == "mcp":
                    logger.debug(f"Processing MCP tool event: function_result={event.function_result}")
                    if event.function_result:
                        if hasattr(event.function_result, 'data') and event.function_result.data:
                            logger.debug(f"MCP tool result data: {event.function_result.data}")
                            event.tool_content = McpToolContent(result=event.function_result.data)
                        elif hasattr(event.function_result, 'success') and event.function_result.success:
                            logger.debug(f"MCP tool result (success, no data): {event.function_result}")
                            result_data = event.function_result.model_dump() if hasattr(event.function_result, 'model_dump') else str(event.function_result)
                            event.tool_content = McpToolContent(result=result_data)
                        else:
                            logger.debug(f"MCP tool result (fallback): {event.function_result}")
                            event.tool_content = McpToolContent(result=str(event.function_result))
                    else:
                        logger.warning("MCP tool: No function_result found")
                        event.tool_content = McpToolContent(result="No result available")
                    
                    logger.debug(f"MCP tool_content set to: {event.tool_content}")
                    if event.tool_content:
                        logger.debug(f"MCP tool_content.result: {event.tool_content.result}")
                        logger.debug(f"MCP tool_content dict: {event.tool_content.model_dump()}")
                else:
                    logger.warning(f"Agent {self._agent_id} received unknown tool event: {event.tool_name}")
        except Exception as e:
            logger.exception(f"Agent {self._agent_id} failed to generate tool content: {e}")
        return synced_file

    async def run(self, task: Task) -> None:
        """Process the agent's message queue with a wall-clock WATCHDOG.

        The impl (_run_impl) checks the runtime wall clock only BETWEEN
        events — a tool call that never returns (wedged browser init, dead
        MCP server) blocks the pump and no checkpoint ever fires, so the
        user stares at "thinking" forever (the Persib-session incident:
        ~12 silent minutes). This wrapper runs the impl as a supervised
        task: a watchdog loop cancels it the moment the budget is exceeded,
        the impl finalizes the session as an auto-stop (resumable, like the
        STOP button) with an explicit overtime message.
        """
        import time as _time_mod

        timeout_ms = int(
            getattr(get_settings(), "manus_task_timeout_ms", 0) or 0
        )
        if timeout_ms <= 0:
            await self._run_impl(task)
            return

        self._timed_out = False
        impl = asyncio.ensure_future(self._run_impl(task))
        started = _time_mod.monotonic()

        async def _watchdog() -> None:
            while not impl.done():
                await asyncio.sleep(5.0)
                if impl.done():
                    return
                elapsed_ms = (_time_mod.monotonic() - started) * 1000.0
                if elapsed_ms >= timeout_ms:
                    self._timed_out = True
                    logger.warning(
                        "Agent %s wall-clock watchdog fired after %.0fs — "
                        "cancelling stuck run (session %s)",
                        self._agent_id, elapsed_ms / 1000.0, self._session_id,
                    )
                    impl.cancel()
                    return

        watchdog = asyncio.ensure_future(_watchdog())
        try:
            # shield: run()'s own cancellation (user STOP) must not kill the
            # impl before it can finalize the session — we forward it below.
            await asyncio.shield(impl)
        except asyncio.CancelledError:
            # Either the watchdog fired (impl already cancelling) or the user
            # pressed STOP (forward the cancel so the impl's handler emits
            # the notice and flips the status).
            impl.cancel()
            try:
                await impl
            except asyncio.CancelledError:
                # impl died before its handler could finalize (e.g. cancelled
                # during teardown); finalize here so the session never stays
                # RUNNING forever.
                if self._timed_out:
                    await self._finalize_timed_out(task)
                else:
                    raise
        finally:
            watchdog.cancel()

    async def _finalize_timed_out(self, task: Task) -> None:
        """Close a wall-clock-breached run as an explicit auto-stop.

        Resumable (CANCELLED) like the user STOP path — the next user
        message continues the plan from the last stopping point — but with
        its own honest message saying the time limit ended this run.
        """
        minutes = int(
            int(getattr(get_settings(), "manus_task_timeout_ms", 0) or 0) // 60000
        )
        await self._put_and_add_event(
            task,
            MessageEvent(
                role="assistant",
                message=(
                    f"⏱️ Dzeck menghentikan tugas ini otomatis karena melewati "
                    f"batas waktu {minutes} menit. Progres sejauh ini "
                    f"tersimpan — kirim pesan kalau mau disambung."
                ),
                is_final=True,
            ),
        )
        await self._put_and_add_event(task, DoneEvent())
        await self._session_repository.update_status(
            self._session_id, SessionStatus.CANCELLED
        )
        try:
            from app.domain.services.manus_registry.notify import run_registry
            run_registry.finish_run(self._run_task_id, "cancelled")
        except Exception:
            logger.debug("registry finish for timed-out run failed", exc_info=True)

    async def _run_impl(self, task: Task) -> None:
        """Process agent's message queue and run the agent's flow"""
        self._active_task = task
        # True when the run ended with a WaitEvent (agent asked the user a
        # question) — in that case the sandbox must stay warm for the answer,
        # so the post-run quota-saving pause is skipped.
        waited_for_user = False
        self._run_failed = False
        # ── Runtime contract: agent.task_timeout_ms wall clock ──────────
        # A runaway run (infinite tool loops the identical-call guard cannot
        # see, hung browsers) must terminate honestly as FAILED instead of
        # burning provider tokens forever. Checked between flow events —
        # 0 disables the guard (operator choice).
        import time as _time_mod
        _run_started = _time_mod.monotonic()
        _timeout_ms = int(
            getattr(get_settings(), "manus_task_timeout_ms", 0) or 0
        )

        def _check_task_timeout() -> None:
            if _timeout_ms <= 0:
                return
            elapsed_ms = (_time_mod.monotonic() - _run_started) * 1000
            if elapsed_ms >= _timeout_ms:
                raise _TaskTimeoutError(
                    f"Task exceeded the wall-clock limit of "
                    f"{_timeout_ms // 1000}s and was stopped "
                    f"(runtime.config.json agent.task_timeout_ms). "
                    f"/ Tugas melebihi batas waktu {_timeout_ms // 1000} detik "
                    f"dan dihentikan — coba pecah menjadi beberapa task lebih kecil."
                )

        try:
            logger.info(f"Agent {self._agent_id} message processing task started")
            # Stop-by-text interception activates from the SECOND message of
            # this run onward (the first one starts the work).
            _intercept_stop_requests = False

            # Kick off sandbox + MCP init concurrently in the background.
            # The planner only needs the LLM, so we can stream the initial
            # acknowledgment response to the user in < 1 s while the sandbox
            # warms up, exactly like Dzeck does.
            # MCP bootstrap (best-effort): materialise a per-environment
            # mcp.json (instabox / E2B runtime / z.ai) when the configured file
            # is missing so the MCP toolkit is genuinely ACTIVE. An existing
            # user config is always respected; failures never break the run.
            from app.domain.services.mcp.environment import ensure_mcp_config

            ensure_mcp_config()
            mcp_config = await self._mcp_repository.get_mcp_config()
            sandbox_task = asyncio.create_task(self._sandbox.ensure_sandbox())
            mcp_task = asyncio.create_task(self._mcp_tool.initialized(mcp_config))

            # Grace drain: an interjection can land between the last
            # is_empty() check and the task teardown — queueing it into a
            # dead task orphaned it forever (message sent right as the
            # previous turn finished never ran). Wait a short grace window
            # and re-check before declaring the task finished.
            _drained = False
            while not _drained:
                if await task.input_stream.is_empty():
                    await asyncio.sleep(1.0)
                    if await task.input_stream.is_empty():
                        _drained = True
                        continue
                _check_task_timeout()
                event = await self._pop_event(task)
                message = ""
                if isinstance(event, MessageEvent):
                    message = event.message or ""

                    # ── Stop-by-text (mid-run interjection) ───────────────
                    # The agent is working and the user sends a short,
                    # explicit stop command ("stop", "berhenti", "jangan
                    # dilanjutkan"). End the run gracefully: acknowledge,
                    # mark every plan step completed, close the plan — and
                    # NEVER feed the stop text to the executor as work.
                    # Only applies AFTER the first message of this run (a
                    # bare "stop" as a session's first message has nothing
                    # to stop and is answered conversationally).
                    if _intercept_stop_requests and looks_like_stop_request(message):
                        logger.info(
                            "Agent %s stop-by-text request — finalizing task "
                            "without executing it",
                            self._agent_id,
                        )
                        await self._put_and_add_event(
                            task,
                            MessageEvent(
                                role="assistant",
                                message=stop_acknowledgement(message),
                                is_final=True,
                            ),
                        )
                        try:
                            _session = await self._session_repository.find_by_id(
                                self._session_id
                            )
                            _plan = _session.get_last_plan() if _session else None
                            if _plan is not None and _plan.steps:
                                for _s in _plan.steps:
                                    if not _s.is_done():
                                        _s.status = ExecutionStatus.COMPLETED
                                        _s.success = True
                                        if not (_s.result or "").strip():
                                            _s.result = (
                                                "Closed when the user stopped the "
                                                "task — progress up to this point "
                                                "was kept."
                                            )
                                _plan.status = ExecutionStatus.COMPLETED
                                await self._put_and_add_event(
                                    task,
                                    PlanEvent(
                                        status=PlanStatus.COMPLETED, plan=_plan
                                    ),
                                )
                        except Exception:
                            logger.warning(
                                "Agent %s plan finalization on stop failed",
                                self._agent_id,
                                exc_info=True,
                            )
                        await self._put_and_add_event(task, DoneEvent())
                        await self._session_repository.update_status(
                            self._session_id, SessionStatus.COMPLETED
                        )
                        break

                    _intercept_stop_requests = True

                    # File attachments require an active sandbox; wait only when needed
                    if event.attachments:
                        await sandbox_task
                        await self._sync_message_attachments_to_sandbox(event)

                logger.info(f"Agent {self._agent_id} received new message: {message[:50]}...")

                attachments_list = event.attachments if isinstance(event, MessageEvent) and event.attachments else []

                vision_images = []
                extracted_file_blocks: list[str] = []
                # All file_ids that have been fully handled server-side
                # (vision-encoded OR text-extracted) — these must NOT appear as
                # sandbox attachment paths so the AI never sees a file twice.
                handled_file_ids: set[str] = set()

                for attachment in attachments_list:
                    if not attachment.file_id:
                        continue
                    ct = attachment.content_type or ""
                    fname = attachment.filename or ""

                    if is_vision_capable(ct):
                        # Image → encode as vision data for the multimodal model
                        try:
                            file_data, _ = await self._file_storage.download_file(attachment.file_id, self._user_id)
                            raw = file_data.read()
                            b64 = base64.b64encode(raw).decode()
                            vision_images.append(VisionImage(
                                content_type=ct,
                                data=b64,
                            ))
                            # Mark handled — exclude sandbox path so the AI
                            # doesn't see the prefixed file name as a separate file
                            handled_file_ids.add(attachment.file_id)
                            logger.debug(f"Collected vision image for {fname} ({len(raw)} bytes)")
                        except Exception as ve:
                            logger.warning(f"Could not collect vision data for {fname}: {ve}")

                    elif file_extractor.is_extractable(fname, ct):
                        # Document / spreadsheet / text → extract server-side and inject as text
                        try:
                            file_data, _ = await self._file_storage.download_file(attachment.file_id, self._user_id)
                            raw = file_data.read()
                            extracted = file_extractor.extract_text(raw, fname, ct)
                            if extracted.strip():
                                extracted_file_blocks.append(
                                    f"<file name=\"{fname}\">\n{extracted}\n</file>"
                                )
                                # Mark handled — exclude sandbox path
                                handled_file_ids.add(attachment.file_id)
                                logger.info(
                                    f"Server-extracted {fname} ({len(raw)} bytes → {len(extracted)} chars)"
                                )
                        except Exception as fe:
                            # Extraction failed — keep it in attachments as fallback
                            logger.warning(f"Server extraction failed for {fname}, keeping as attachment: {fe}")

                # Prepend extracted file content to the message so the AI sees it immediately.
                # Format: user request first, then the file blocks as supporting context —
                # this prevents the AI from treating the file as "the request" and getting confused.
                if extracted_file_blocks:
                    files_block = "\n\n".join(extracted_file_blocks)
                    message = (
                        f"{message}\n\n"
                        f"[The following file(s) have been pre-extracted and are ready to analyze. "
                        f"Use this content directly — do NOT run any extraction commands.]\n\n"
                        f"{files_block}"
                    )
                    logger.info(
                        f"Injected {len(extracted_file_blocks)} extracted file(s) into message"
                    )

                # Only pass sandbox paths for files that were NOT handled server-side.
                # Handled files (vision-encoded or text-extracted) must be excluded so the
                # AI never sees a prefixed sandbox name alongside the original filename.
                sandbox_attachments = [
                    a.file_path
                    for a in attachments_list
                    if a.file_path and a.file_id not in handled_file_ids
                ]

                message_obj = Message(
                    message=message,
                    attachments=sandbox_attachments,
                    vision_images=vision_images,
                )
                
                async for event in self._run_flow(message_obj, sandbox_task, mcp_task):
                    await self._put_and_add_event(task, event)
                    # Wall-clock guard also fires MID-FLOW: long tool loops
                    # pump events continuously, so this is the natural
                    # checkpoint between every agent step.
                    _check_task_timeout()
                    if isinstance(event, TitleEvent):
                        await self._session_repository.update_title(self._session_id, event.title)
                    elif isinstance(event, MessageEvent):
                        await self._session_repository.update_latest_message(self._session_id, event.message, event.timestamp)
                        await self._session_repository.increment_unread_message_count(self._session_id)
                    elif isinstance(event, WaitEvent):
                        await self._session_repository.update_status(self._session_id, SessionStatus.WAITING)
                        waited_for_user = True
                        return
                    if not await task.input_stream.is_empty():
                        break

                # ── Post-task learning distillation (Manus knowledge loop) ─
                # After a real run, distil durable learnings and auto-accept
                # them into the user's knowledge store — silently, nothing in
                # the chat. Best-effort: never blocks, never raises (see
                # _propose_learnings).
                await self._propose_learnings(task, message)

            await self._session_repository.update_status(self._session_id, SessionStatus.COMPLETED)
        except asyncio.CancelledError:
            if self._timed_out:
                # The run-level watchdog cancelled us (wall clock breached):
                # auto-stop with the overtime notice, resumable like a user
                # stop — NOT the "stopped by button" text.
                logger.info(f"Agent {self._agent_id} task timed out (watchdog)")
                await self._finalize_timed_out(task)
                return
            logger.info(f"Agent {self._agent_id} task cancelled")
            # User pressed STOP: say it plainly, keep the plan untouched so
            # the next user message resumes from the stopping point, and
            # mark the session CANCELLED (resumable) — not COMPLETED, which
            # lied about the run's real end.
            await self._put_and_add_event(
                task,
                MessageEvent(
                    role="assistant",
                    message=stopped_by_button_notice(),
                    is_final=True,
                ),
            )
            await self._put_and_add_event(task, DoneEvent())
            await self._session_repository.update_status(
                self._session_id, SessionStatus.CANCELLED
            )
            # Contract: agent_finished event + registry status (cancelled).
            try:
                from app.domain.services.manus_registry.notify import run_registry
                run_registry.finish_run(self._run_task_id, "cancelled")
            except Exception:
                pass
        except _TaskTimeoutError:
            # In-band wall-clock checkpoint fired between events (the pump
            # was alive enough to reach one). Same graceful auto-stop as the
            # watchdog path — never the generic FAILED crash treatment.
            logger.info(f"Agent {self._agent_id} task timed out (in-band guard)")
            await self._finalize_timed_out(task)
        except Exception as e:
            logger.exception(f"Agent {self._agent_id} task encountered exception: {str(e)}")
            
            # If debugger is attached, trigger breakpoint for debugging
            # You can also manually set ENABLE_DEBUG_BREAK=1 environment variable
            if debugpy and (debugpy.is_client_connected() or os.getenv('ENABLE_DEBUG_BREAK')):
                logger.debug("Debugger detected, triggering breakpoint")
                import traceback
                traceback.print_exc()
                debugpy.breakpoint()
            
            await self._put_and_add_event(task, ErrorEvent(error=_friendly_task_error(e)))
            # Honest terminal state: this run DIED on an unrecoverable error —
            # it did not complete. The user sees a clear failed status instead
            # of a "completed" that quietly hides the crash.
            await self._session_repository.update_status(self._session_id, SessionStatus.FAILED)
            # Contract: agent_error event + registry status (failed).
            try:
                from app.domain.services.manus_registry.notify import (
                    AGENT_ERROR,
                    make_event,
                    run_registry,
                )
                self._run_failed = True
                run_registry.finish_run(self._run_task_id, "failed")
                run_registry.emit(
                    make_event(
                        AGENT_ERROR,
                        self._run_task_id,
                        message=_friendly_task_error(e),
                        session_id=self._session_id,
                        data={"retryable": False, "code": "RUN_ERROR"},
                    )
                )
            except Exception:
                logger.debug("agent_error event failed", exc_info=True)
        finally:
            # ── Agent orchestrator contract v1.0: agent_finished ──────────
            # Emitted exactly once per run, AFTER the terminal state is
            # known (completed / waiting_confirmation / failed / cancelled
            # — the latter two already finish the registry above).
            try:
                from app.domain.services.manus_registry.notify import (
                    AGENT_FINISHED,
                    make_event,
                    run_registry,
                )
                if not self._run_failed:
                    _final_status = (
                        "waiting_confirmation" if waited_for_user else "completed"
                    )
                    run_registry.finish_run(self._run_task_id, _final_status)
                    run_registry.emit(
                        make_event(
                            AGENT_FINISHED,
                            self._run_task_id,
                            message=(
                                "Run berhenti menunggu jawaban user"
                                if waited_for_user
                                else "Run selesai"
                            ),
                            session_id=self._session_id,
                            data={"success": True, "status": _final_status},
                        )
                    )
            except Exception:
                logger.debug("agent_finished event failed", exc_info=True)
            # ── E2B quota saver ────────────────────────────────────────────
            # The run has fully finished: the final summary was delivered and
            # there are no more queued user messages. Pause the E2B microVM so
            # it stops burning compute quota while idle — files and processes
            # survive (freeze/thaw) and the next message auto-resumes it in
            # seconds. Skipped while the agent waits for a user answer, and
            # silently skipped for sandboxes without pause() (shared instabox).
            if not waited_for_user:
                await self._pause_sandbox_after_run()
            # Never leave a stale Task reference behind — a notice fired after
            # run() finished must not write into a dead output stream.
            self._active_task = None

    async def _pause_sandbox_after_run(self) -> None:
        """Pause the session sandbox after a finished run to save E2B quota.

        Duck-typed: only sandboxes exposing an async ``pause()`` (E2B) are
        paused. The shared instabox sandbox has no pause() and keeps running —
        pausing it would break every other user on the same container.
        Failures are logged, never raised: a quota-saving optimisation must
        not be able to fail a task that already succeeded.

        Skipped while a live-view (takeover) viewer is connected: pausing
        freezes every process in the VM, which would kill the user's screen
        mid-view. The viewer-disconnect hook re-pauses a few minutes after
        the last viewer leaves (E2BSandbox._repause_when_idle).
        """
        pause = getattr(self._sandbox, "pause", None)
        if not callable(pause):
            return
        has_viewers = getattr(self._sandbox, "has_vnc_viewers", None)
        if callable(has_viewers) and has_viewers():
            logger.info(
                f"Agent {self._agent_id} run finished — sandbox pause deferred: "
                "live-view viewer still connected (re-pauses after they leave)"
            )
            return
        try:
            paused = await pause()
            if paused:
                logger.info(
                    f"Agent {self._agent_id} run finished — sandbox paused to "
                    "save E2B quota (auto-resumes on the next message)"
                )
        except Exception as exc:
            logger.warning(
                f"Agent {self._agent_id} post-run sandbox pause failed: {exc}"
            )

    async def _run_flow(self, message: Message, sandbox_task=None, mcp_task=None) -> AsyncGenerator[BaseEvent, None]:
        """Process a single message through the agent's flow and yield events.

        sandbox_task / mcp_task are asyncio.Task objects that were started in
        the background so the planner can stream its acknowledgment immediately.
        We await them right after the plan is yielded — before the executor
        ever touches the sandbox — guaranteeing the sandbox is ready for tools.
        """
        if not message.message:
            logger.warning(f"Agent {self._agent_id} received empty message")
            yield ErrorEvent(error="No message")
            return

        sandbox_ready = False
        # Collect files written during this run so we can auto-attach them to
        # the FINAL summary MessageEvent when the agent forgets to include them.
        # Files are NEVER attached to mid-task messages anymore — the user
        # wants every deliverable to arrive ONCE, at the end, with the summary
        # (Manus-style).
        files_written: List[FileInfo] = []
        # File paths already attached to ANY message in this run. Guarantees
        # each file is delivered to the user EXACTLY ONCE.
        delivered_paths: set = set()
        # Baseline snapshot of the user's sandbox home at task start. Diffing
        # against it at sync points reveals files created by ANY means —
        # shell heredocs (`cat > file <<EOF`), scripts the agent ran, or tools
        # — so every real artifact reaches the summary without depending on
        # the model remembering to claim it.
        home_baseline: dict = await self._scan_user_home_files()
        # Paths that were claimed but did not exist yet — retried at every
        # sync point until they appear (or the task ends).
        pending_sync: set = set()
        # ── Background artifact sync ──────────────────────────────────────
        # Step-completion artifact syncing must NEVER block the event pump.
        # Live incident (session 5a60e5b5): after a step whose shell ran
        # `npm install`, the runner uploaded ~400 node_modules files one-by-one
        # (2m46s) BEFORE yielding StepEvent(completed) — the plan panel froze
        # at 0/5 while the agent was already browser-testing, and every later
        # event (plan updates, next step) piled up behind the uploads.
        # Syncs now run as a chained background task (at most one at a time);
        # the final summary awaits it before its own sweep so no deliverable
        # is lost. Mutations of files_written/pending_sync/home_baseline are
        # in-place only (never rebind) so this task's references stay valid.
        artifact_sync_task: Optional[asyncio.Task] = None

        def _is_generator_script(fi: FileInfo) -> bool:
            name = fi.filename or fi.file_path or ""
            return name.endswith(".py")

        async for event in self._flow.run(message):
            if isinstance(event, ToolEvent):
                # TODO: move to tool function
                file_info = await self._handle_tool_event(event)
                if file_info:
                    # Deduplicate by file_path — keep the latest version.
                    # In-place mutation (never rebind): the background
                    # artifact-sync task holds a reference to this exact list.
                    files_written[:] = [f for f in files_written if f.file_path != file_info.file_path]
                    files_written.append(file_info)
            elif isinstance(event, StepEvent) and event.status == StepStatus.COMPLETED:
                # ── NON-BLOCKING step artifact sync ──────────────────────
                # Schedule the sync in the background and yield this event
                # (and everything the flow emits next) immediately — see
                # artifact_sync_task above for the incident this fixes.
                _prev_sync = artifact_sync_task
                _step = event.step

                async def _bg_step_sync(
                    prev: Optional[asyncio.Task] = _prev_sync,
                    step=_step,
                ) -> None:
                    try:
                        if prev is not None and not prev.done():
                            # Serialize syncs: a slower earlier step's sync
                            # must finish first so home scans never overlap
                            # on the same paths.
                            try:
                                await prev
                            except Exception:
                                pass
                        if step and step.attachments:
                            # Sync files explicitly listed in step.attachments
                            # (e.g. .pptx created by shell_exec). These are the
                            # agent's intended output files but are never
                            # tracked by file_write.
                            for attachment_path in step.attachments:
                                if not attachment_path:
                                    continue
                                try:
                                    # Candidate upload only — the final
                                    # summary decides user visibility.
                                    file_info = await self._sync_file_to_storage(
                                        attachment_path, add_to_session=False
                                    )
                                    if file_info:
                                        files_written[:] = [f for f in files_written if f.file_path != file_info.file_path]
                                        files_written.append(file_info)
                                        logger.info(
                                            f"Agent {self._agent_id} synced step attachment: {attachment_path}"
                                        )
                                    else:
                                        pending_sync.add(attachment_path)
                                except Exception as e:
                                    logger.warning(
                                        f"Agent {self._agent_id} failed to sync step attachment {attachment_path}: {e}"
                                    )
                        # Artifact scan: catch everything the shell actually
                        # created in this step (heredocs, generated scripts,
                        # exports) — the deterministic path to "hasil selalu
                        # sampai ke user". Junk dirs (node_modules, …) are
                        # filtered inside the scan itself.
                        await self._sync_run_artifacts(home_baseline, files_written, pending_sync)
                    except Exception as e:
                        logger.warning(
                            f"Agent {self._agent_id} background artifact sync failed: {e}"
                        )

                artifact_sync_task = asyncio.create_task(_bg_step_sync())
            elif isinstance(event, MessageEvent):
                if event.is_final:
                    # ── Final summary message — THE single delivery point ─────
                    # A background step sync may still be uploading — wait for
                    # it here (NOT earlier) so its files land in files_written
                    # before the merge below, while step events themselves
                    # were never delayed.
                    if artifact_sync_task is not None:
                        try:
                            await artifact_sync_task
                        except Exception:
                            pass
                        artifact_sync_task = None
                    # Last artifact sweep before assembling the summary: the
                    # shell may still have been writing a moment ago (files
                    # claimed early, created late) — retry everything now.
                    await self._sync_run_artifacts(home_baseline, files_written, pending_sync)
                    # Attach everything the task produced that has not been
                    # delivered yet: the model's own attachments + every file
                    # written by tools during the run (minus generator scripts
                    # when real outputs exist) + files deferred from mid-task
                    # messages. Deduplicated by path, never re-sent.
                    merged: List[FileInfo] = list(event.attachments or [])
                    known_paths = {f.file_path for f in merged if f.file_path}
                    non_scripts = [f for f in files_written if not _is_generator_script(f)]
                    files_to_merge = non_scripts if non_scripts else files_written
                    for f in files_to_merge:
                        if (
                            f.file_path
                            and f.file_path not in known_paths
                            and f.file_path not in delivered_paths
                        ):
                            known_paths.add(f.file_path)
                            merged.append(f)
                    # ── Hard-junk net ─────────────────────────────────────
                    # pid/log/lockfiles/.env/caches are NEVER deliverables —
                    # no matter whether the model listed them or the sweep
                    # found them (live incident: server.pid, server.log and
                    # a 200KB package-lock.json shipped as cards next to
                    # the archive).
                    merged = drop_junk_attachments(merged)
                    # ── Archive sanitize ─────────────────────────────────────
                    # A model-made zip can bloat with node_modules (the
                    # 426MB-zip incident that blew the Atlas quota): rebuild
                    # oversize archives without junk BEFORE anything syncs.
                    try:
                        if self._sandbox and any(
                            (f.file_path or "").lower().endswith(".zip")
                            for f in merged
                        ):
                            from app.domain.services.agents.auto_bundle import (
                                sanitize_oversized_archives,
                            )

                            merged = await sanitize_oversized_archives(
                                self._sandbox, merged
                            )
                    except Exception as exc:
                        logger.warning(
                            "Archive sanitize failed (delivering as-is): %s",
                            exc,
                        )
                    # ── ZIP-only delivery ─────────────────────────────────────
                    # The artifact sweep above re-adds every file the tools
                    # wrote — including the individual html/css/js sources
                    # that are already bundled inside a delivered .zip. Drop
                    # them: when an archive is delivered, the user receives
                    # ONLY the archive.
                    try:
                        if self._sandbox and any(
                            (f.file_path or "").lower().endswith(".zip")
                            for f in merged
                        ):
                            merged = await drop_zip_member_attachments(
                                self._sandbox, merged
                            )
                    except Exception as exc:
                        logger.warning(
                            "ZIP-only delivery filter failed (delivering "
                            "unfiltered list): %s",
                            exc,
                        )
                    # ── Flat/junky archive restructure ─────────────────
                    # A model-made zip can be FLAT (bare basenames —
                    # extracting scatters every file, no folders; user:
                    # "saat saya extract ... tidak ada folder sesuai
                    # masing-masing") and can carry junk/secret members
                    # (.env, lockfiles). Rebuild it so members mirror the
                    # REAL project tree BEFORE folding loose files in.
                    try:
                        if self._sandbox and any(
                            (f.file_path or "").lower().endswith(".zip")
                            for f in merged
                        ):
                            from app.domain.services.agents.auto_bundle import (
                                restructure_flat_archives,
                            )

                            merged = await restructure_flat_archives(
                                self._sandbox, merged
                            )
                    except Exception as exc:
                        logger.warning(
                            "Zip restructure failed (delivering as-is): %s",
                            exc,
                        )
                    # ── ZIP-only delivery (fold) ─────────────────────────
                    # The member filter above only drops files that are
                    # INSIDE the archive. The sweep re-adds everything the
                    # tools wrote (template scrap, dist/ build outputs)
                    # which no archive contains — those shipped as cards
                    # NEXT TO the zip (user: "kalo sudah dibungkus jadi
                    # zip, ngapain semuanya dikirim juga"). Fold them INTO
                    # the archive: the user gets the zip + standalone
                    # documents, nothing is lost. Fail-open.
                    try:
                        if self._sandbox and any(
                            (f.file_path or "").lower().endswith(".zip")
                            for f in merged
                        ):
                            merged = await fold_loose_files_into_archive(
                                self._sandbox, merged
                            )
                    except Exception as exc:
                        logger.warning(
                            "ZIP-only fold failed (delivering unfiltered "
                            "list): %s",
                            exc,
                        )
                    # ── Auto-bundle safety net ─────────────────────────────
                    # Models drift: a multi-file build sometimes arrives as
                    # loose members (build artifacts, lockfiles, sources)
                    # with NO archive at all. Collapse it into ONE .zip
                    # server-side; standalone documents (.md/.txt/...) stay
                    # as files. Fail-open — never blocks delivery.
                    if self._sandbox and not any(
                        (f.file_path or "").lower().endswith(".zip")
                        for f in merged
                    ):
                        from app.domain.services.agents.auto_bundle import (
                            auto_bundle_deliverables,
                        )

                        merged = await auto_bundle_deliverables(
                            self._sandbox, merged
                        )
                    event.attachments = merged or None
                    if len(merged) != len(files_written) or files_written:
                        logger.info(
                            f"Agent {self._agent_id} final summary delivers "
                            f"{len(merged)} file(s): "
                            f"{[f.filename or f.file_path for f in merged]}"
                        )
                elif event.attachments:
                    # ── Mid-task message — strip attachments entirely. ───────
                    # Progress notifications must stay pure text; the files
                    # ride along with the final summary instead. Park them in
                    # files_written (if not already tracked) so nothing is lost.
                    dropped = [f.filename or f.file_path for f in event.attachments]
                    logger.info(
                        f"Agent {self._agent_id} deferred mid-task attachment(s) "
                        f"to the final summary: {dropped}"
                    )
                    for f in event.attachments:
                        if f.file_path and all(
                            fw.file_path != f.file_path for fw in files_written
                        ):
                            files_written.append(f)
                    event.attachments = None
                # Record everything this message carries so no later message
                # (e.g. the final summary) sends the same file again.
                for f in (event.attachments or []):
                    if f.file_path:
                        delivered_paths.add(f.file_path)
                await self._sync_message_attachments_to_storage(event)
                # Cross-session ledger: remember exactly what THIS final
                # summary delivered, so a concurrent/later session's home
                # sweep does not re-deliver the same file to the user.
                if event.is_final:
                    from app.domain.services.agents import delivery_ledger
                    for f in (event.attachments or []):
                        if f.file_path:
                            delivery_ledger.mark(
                                self._user_id, f.file_path, f.size
                            )

            yield event

            # After the plan has been streamed to the client, ensure the
            # sandbox and MCP tools are fully ready before the executor starts.
            # This is the exact point Dzeck uses: plan is visible, execution
            # hasn't started yet.
            if not sandbox_ready and isinstance(event, PlanEvent) and event.status == PlanStatus.CREATED:
                sandbox_ready = True
                tasks_to_await = [t for t in (sandbox_task, mcp_task) if t and not t.done()]
                if tasks_to_await:
                    logger.info(f"Agent {self._agent_id} awaiting background sandbox/MCP init before execution")
                    await asyncio.gather(*tasks_to_await, return_exceptions=True)
                    logger.info(f"Agent {self._agent_id} sandbox/MCP ready — starting execution")

        # A step sync can still be in flight when the flow ends (e.g. the
        # last step completed right before the summary message). Never orphan
        # it: finish the uploads before this generator reports completion.
        if artifact_sync_task is not None:
            try:
                await artifact_sync_task
            except Exception:
                pass
        logger.info(f"Agent {self._agent_id} completed processing one message")

    
    async def on_done(self, task: Task) -> None:
        """Called when the task is done"""
        logger.info(f"Agent {self._agent_id} task done")


    async def destroy(self) -> None:
        """Destroy the task and release resources"""
        logger.info("Starting to destroy agent task")
        
        # Destroy sandbox environment
        if self._sandbox:
            logger.debug(f"Destroying Agent {self._agent_id}'s sandbox environment")
            await self._sandbox.destroy()
        
        if self._mcp_tool:
            logger.debug(f"Destroying Agent {self._agent_id}'s MCP tool")
            await self._mcp_tool.cleanup()
        
        logger.debug(f"Agent {self._agent_id} has been fully closed and resources cleared")
