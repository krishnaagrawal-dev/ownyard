"""The seam between the engine and Pulumi: a protocol and its Automation API implementation."""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

# Python's gRPC logs an INFO line on every subprocess fork, and Pulumi forks constantly. It reads
# this variable when it first loads, so it must be set before pulumi is imported below.
os.environ.setdefault("GRPC_VERBOSITY", "ERROR")

from ownyard.bootstrap import StateInfo  # noqa: E402
from ownyard.engine_api import EngineError  # noqa: E402
from ownyard.project import Project  # noqa: E402
from ownyard.stack import StackInputs  # noqa: E402

if TYPE_CHECKING:
    from pulumi.automation import EngineEvent, Stack

PROJECT_NAME = "ownyard"
INSTALL_HINT = (
    "Install the Pulumi CLI (https://www.pulumi.com/docs/install/); `pulumi` must be on PATH."
)

# Local-only backend used by `plan` before any state exists; it never holds a real secret.
_PREVIEW_PASSPHRASE = "ownyard-preview"
_HIDDEN_TYPES = ("pulumi:pulumi:Stack", "pulumi:providers:")
_ERROR_LINE_LIMIT = 10
_LINE_WIDTH = 400
_VERBS = {
    "create": "creating",
    "update": "updating",
    "replace": "replacing",
    "delete": "deleting",
}
_CREDENTIAL_HINTS = (
    "no valid credential sources",
    "failed to refresh cached credentials",
    "expiredtoken",
    "the security token included in the request is expired",
    "invalidclienttokenid",
    "unable to locate credentials",
    "unrecognizedclientexception",
)


@dataclass(frozen=True)
class ChangeSummary:
    creates: int = 0
    updates: int = 0
    deletes: int = 0


@dataclass(frozen=True)
class PreviewSummary:
    creates: int
    updates: int
    deletes: int
    resources: list[str]


class StackRunner(Protocol):
    def preview(self, inputs: StackInputs) -> PreviewSummary: ...

    def up(self, inputs: StackInputs, on_event: Callable[[str], None]) -> ChangeSummary: ...

    def destroy(self, on_event: Callable[[str], None]) -> ChangeSummary: ...

    def outputs(self) -> dict[str, Any] | None:
        """The stack outputs, or None when the stack does not exist."""
        ...

    def resources(self) -> list[str]:
        """A `<type> <name>` line for each resource in the stack, without plumbing entries."""
        ...

    def remove(self) -> None: ...


RunnerFactory = Callable[[Project, StateInfo | None], StackRunner]


@dataclass
class _Changes:
    """Folds Pulumi engine events into counts and readable lines, ignoring plumbing resources."""

    on_line: Callable[[str], None] | None = None
    creates: int = 0
    updates: int = 0
    deletes: int = 0
    resources: list[str] = field(default_factory=list)

    def on_event(self, event: EngineEvent) -> None:
        pre = event.resource_pre_event
        if pre is None:
            return
        meta = pre.metadata
        op = str(getattr(meta.op, "value", meta.op))
        if op not in _VERBS or meta.type.startswith(_HIDDEN_TYPES):
            return
        if op == "create":
            self.creates += 1
        elif op == "delete":
            self.deletes += 1
        else:
            self.updates += 1
        name = meta.urn.rsplit("::", 1)[-1]
        self.resources.append(f"{op} {meta.type} {name}")
        if self.on_line is not None:
            self.on_line(f"{_VERBS[op]} {meta.type} {name}")

    def summary(self) -> ChangeSummary:
        return ChangeSummary(self.creates, self.updates, self.deletes)

    def preview(self) -> PreviewSummary:
        return PreviewSummary(self.creates, self.updates, self.deletes, list(self.resources))


def resource_lines(resources: list[dict[str, Any]]) -> list[str]:
    """Readable lines for an exported deployment, skipping the stack and providers."""
    lines = []
    for res in resources:
        kind = str(res.get("type", ""))
        if not kind or kind.startswith(_HIDDEN_TYPES):
            continue
        lines.append(f"{kind} {str(res.get('urn', '')).rsplit('::', 1)[-1]}")
    return lines


def _clip(line: str) -> str:
    line = line.strip()
    return line if len(line) <= _LINE_WIDTH else line[: _LINE_WIDTH - 3] + "..."


def failure_from_pulumi(exc: Exception) -> EngineError:
    """Turn any exception from the Automation API into an EngineError with a stable code."""
    if isinstance(exc, EngineError):
        return exc
    text = str(exc)
    marker = "no_default_vpc:"
    if marker in text:
        message = text.split(marker, 1)[1].splitlines()[0].strip()
        return EngineError("no_default_vpc", message or "The region has no default VPC.")
    lowered = text.lower()
    if any(hint in lowered for hint in _CREDENTIAL_HINTS):
        return EngineError(
            "no_credentials",
            "AWS credentials were not found or have expired. Refresh them (for example "
            "`aws sso login` or `aws configure`) and retry.",
        )
    if type(exc).__name__ == "ConcurrentUpdateError":
        return EngineError(
            "deploy_failed",
            "Another update holds the lock on this stack.",
            [
                "Wait for it to finish. If an earlier run was killed, remove the stale lock "
                "objects under .pulumi/locks/ in the state bucket and retry."
            ],
        )
    if type(exc).__name__ == "InvalidVersionError":
        return EngineError("deploy_failed", f"The Pulumi CLI is not usable: {exc}", [INSTALL_HINT])
    lines = [ln for ln in text.splitlines() if ln.strip()]
    errors = [_clip(ln) for ln in lines if "error:" in ln.lower()][:_ERROR_LINE_LIMIT]
    details = errors or [_clip(ln) for ln in lines[-5:]]
    return EngineError("deploy_failed", "The infrastructure update failed.", details)


class PulumiStackRunner:
    """Runs the stack program through the Pulumi Automation API.

    With a state location the stack lives in its S3 bucket and secrets use its KMS key.
    Without one (`plan` before the first deploy) it previews on a throwaway local backend.
    """

    def __init__(
        self,
        project: Project,
        state: StateInfo | None,
        *,
        which: Callable[[str], str | None] = shutil.which,
    ) -> None:
        self._project = project
        self._state = state
        self._which = which

    def _require_cli(self) -> None:
        if self._which("pulumi") is None:
            raise EngineError("deploy_failed", "The Pulumi CLI was not found.", [INSTALL_HINT])

    def _require_state(self) -> StateInfo:
        if self._state is None:
            raise EngineError("deploy_failed", "The ownyard state bucket does not exist yet.")
        return self._state

    @contextmanager
    def _open(
        self, *, program: Callable[[], None] | None, create: bool, local_state: Path | None = None
    ) -> Iterator[Stack]:
        from pulumi.automation import (
            LocalWorkspace,
            ProjectBackend,
            ProjectSettings,
            Stack,
        )

        if local_state is not None:
            url = f"file://{local_state}"
            env = {"PULUMI_CONFIG_PASSPHRASE": _PREVIEW_PASSPHRASE}
            secrets_provider = None
        else:
            state = self._require_state()
            url = state.backend_url
            env = {}
            secrets_provider = state.secrets_provider
        env |= {
            "PULUMI_BACKEND_URL": url,
            "PULUMI_SKIP_UPDATE_CHECK": "true",
            "AWS_REGION": self._project.region,
        }
        with tempfile.TemporaryDirectory(prefix="ownyard-") as work_dir:
            settings = ProjectSettings(
                name=PROJECT_NAME, runtime="python", main=work_dir, backend=ProjectBackend(url=url)
            )
            workspace = LocalWorkspace(
                work_dir=work_dir,
                program=program or (lambda: None),
                env_vars=env,
                secrets_provider=secrets_provider,
                project_settings=settings,
            )
            name = self._project.name
            yield (
                Stack.create_or_select(name, workspace) if create else Stack.select(name, workspace)
            )

    def preview(self, inputs: StackInputs) -> PreviewSummary:
        from pulumi.automation import StackNotFoundError

        from ownyard.stack import program

        self._require_cli()
        try:
            if self._state is not None:
                try:
                    changes = _Changes()
                    with self._open(program=program(inputs), create=False) as stack:
                        stack.preview(on_event=changes.on_event, color="never")
                    return changes.preview()
                except StackNotFoundError:
                    pass  # no stack in the bucket yet: preview it locally so nothing is created
            changes = _Changes()
            with (
                tempfile.TemporaryDirectory(prefix="ownyard-plan-") as state_dir,
                self._open(
                    program=program(inputs), create=True, local_state=Path(state_dir)
                ) as stack,
            ):
                stack.preview(on_event=changes.on_event, color="never")
            return changes.preview()
        except Exception as exc:
            raise failure_from_pulumi(exc) from exc

    def up(self, inputs: StackInputs, on_event: Callable[[str], None]) -> ChangeSummary:
        from ownyard.stack import program

        self._require_cli()
        changes = _Changes(on_line=on_event)
        try:
            with self._open(program=program(inputs), create=True) as stack:
                stack.up(on_event=changes.on_event, color="never")
        except Exception as exc:
            raise failure_from_pulumi(exc) from exc
        return changes.summary()

    def destroy(self, on_event: Callable[[str], None]) -> ChangeSummary:
        self._require_cli()
        changes = _Changes(on_line=on_event)
        try:
            with self._open(program=None, create=False) as stack:
                stack.destroy(on_event=changes.on_event, color="never")
        except Exception as exc:
            raise failure_from_pulumi(exc) from exc
        return changes.summary()

    def outputs(self) -> dict[str, Any] | None:
        from pulumi.automation import StackNotFoundError

        if self._state is None:
            return None
        self._require_cli()
        try:
            with self._open(program=None, create=False) as stack:
                return {key: out.value for key, out in stack.outputs().items()}
        except StackNotFoundError:
            return None
        except Exception as exc:
            raise failure_from_pulumi(exc) from exc

    def resources(self) -> list[str]:
        from pulumi.automation import StackNotFoundError

        if self._state is None:
            return []
        self._require_cli()
        try:
            with self._open(program=None, create=False) as stack:
                deployment = stack.export_stack().deployment or {}
        except StackNotFoundError:
            return []
        except Exception as exc:
            raise failure_from_pulumi(exc) from exc
        return resource_lines(list(deployment.get("resources", [])))

    def remove(self) -> None:
        self._require_cli()
        try:
            with self._open(program=None, create=False) as stack:
                stack.workspace.remove_stack(self._project.name)
        except Exception as exc:
            raise failure_from_pulumi(exc) from exc


def default_runner(project: Project, state: StateInfo | None) -> StackRunner:
    return PulumiStackRunner(project, state)
