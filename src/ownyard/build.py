"""Build the service image with docker and push it to the project's ECR repository."""

from __future__ import annotations

import base64
import binascii
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from ownyard.engine_api import EngineError
from ownyard.project import Project

if TYPE_CHECKING:
    from mypy_boto3_ecr import ECRClient

TAG_LENGTH = 12
_HEX_RE = re.compile(r"^[0-9a-f]+$")
_DAEMON_DOWN = ("cannot connect to the docker daemon", "is the docker daemon running")
_TAIL_LINES = 15


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


class CommandRunner(Protocol):
    def __call__(
        self,
        args: Sequence[str],
        stdin: bytes | None = None,
        env: Mapping[str, str] | None = None,
        on_line: Callable[[str], None] | None = None,
    ) -> CommandResult:
        """Run a command. `env` is added to the process environment.

        With `on_line`, stdout and stderr are merged and each line is passed on as it arrives.
        """
        ...


def run_command(
    args: Sequence[str],
    stdin: bytes | None = None,
    env: Mapping[str, str] | None = None,
    on_line: Callable[[str], None] | None = None,
) -> CommandResult:
    """Run a command with captured output. A missing executable raises FileNotFoundError."""
    full_env = {**os.environ, **env} if env else None
    if on_line is None:
        done = subprocess.run(
            list(args), input=stdin, capture_output=True, check=False, env=full_env
        )
        return CommandResult(
            done.returncode,
            done.stdout.decode("utf-8", errors="replace"),
            done.stderr.decode("utf-8", errors="replace"),
        )
    proc = subprocess.Popen(
        list(args),
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=full_env,
    )
    assert proc.stdout is not None
    if stdin is not None:
        assert proc.stdin is not None
        proc.stdin.write(stdin)
        proc.stdin.close()
    lines: list[str] = []
    for raw in proc.stdout:
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        lines.append(line)
        if line.strip():
            on_line(line)
    return CommandResult(proc.wait(), "\n".join(lines), "")


class BuildFn(Protocol):
    def __call__(
        self,
        *,
        project: Project,
        project_dir: Path,
        repository_url: str,
        ecr: ECRClient,
        on_event: Callable[[str], None],
    ) -> str: ...


def image_tag(image_id: str) -> str:
    """First 12 hex characters of an image digest such as `sha256:ab12...`."""
    digest = image_id.strip().removeprefix("sha256:").lower()
    if len(digest) < TAG_LENGTH or not _HEX_RE.match(digest):
        raise EngineError(
            "build_failed", "docker returned an image ID that is not a sha256 digest."
        )
    return digest[:TAG_LENGTH]


def _tail(text: str, secret: str = "") -> str:
    if secret:
        text = text.replace(secret, "[REDACTED]")
    return "\n".join(text.strip().splitlines()[-_TAIL_LINES:])


def _fail(code: str, message: str, result: CommandResult, secret: str = "") -> EngineError:
    output = _tail(result.stderr or result.stdout, secret)
    if any(s in output.lower() for s in _DAEMON_DOWN):
        return EngineError(
            "docker_unavailable",
            "Docker is installed but its daemon is not running. Start Docker and retry.",
            [output],
        )
    return EngineError(code, message, [output] if output else [])


def _run(
    run: CommandRunner,
    args: Sequence[str],
    code: str,
    message: str,
    *,
    stdin: bytes | None = None,
    env: Mapping[str, str] | None = None,
    on_line: Callable[[str], None] | None = None,
    secret: str = "",
) -> CommandResult:
    try:
        result = run(args, stdin, env, on_line)
    except FileNotFoundError as exc:
        raise EngineError(
            "docker_unavailable",
            "docker was not found on PATH. Install Docker and retry.",
            ["https://docs.docker.com/get-docker/"],
        ) from exc
    if result.returncode != 0:
        raise _fail(code, message, result, secret)
    return result


def _docker_host(run: CommandRunner) -> dict[str, str]:
    """The daemon address of the current docker context.

    The temporary docker config has no contexts, so without this a push would go to the default
    socket instead of the daemon the user's context points at (Docker Desktop, Colima, ...).
    """
    if "DOCKER_HOST" in os.environ:
        return {}
    try:
        found = run(["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"])
    except FileNotFoundError:
        return {}
    host = found.stdout.strip()
    return {"DOCKER_HOST": host} if found.returncode == 0 and host else {}


def _check_inputs(dockerfile: Path, context: Path, project_dir: Path) -> None:
    if not dockerfile.is_file():
        raise EngineError(
            "build_failed", f"The Dockerfile does not exist: {_relative(dockerfile, project_dir)}"
        )
    if not context.is_dir():
        raise EngineError(
            "build_failed",
            f"The build context directory does not exist: {_relative(context, project_dir)}",
        )


def _relative(path: Path, base: Path) -> str:
    try:
        return str(path.relative_to(base))
    except ValueError:
        return str(path)


def _registry_password(ecr: ECRClient) -> str:
    data = ecr.get_authorization_token()["authorizationData"]
    try:
        token = base64.b64decode(data[0]["authorizationToken"]).decode("utf-8")
        user, _, password = token.partition(":")
    except (IndexError, KeyError, binascii.Error, UnicodeDecodeError) as exc:
        raise EngineError("push_failed", "ECR returned an unusable login token.") from exc
    if user != "AWS" or not password:
        raise EngineError("push_failed", "ECR returned an unusable login token.")
    return password


def build_and_push(
    *,
    project: Project,
    project_dir: Path,
    repository_url: str,
    ecr: ECRClient,
    on_event: Callable[[str], None],
    run: CommandRunner = run_command,
) -> str:
    """Build for linux/amd64, push, and return `<repository_url>:<first 12 hex of the digest>`."""
    service = next(iter(project.service.values()))
    local = f"ownyard-{project.name}:build"
    dockerfile = project_dir / service.dockerfile
    context = project_dir / service.context
    registry = repository_url.split("/", 1)[0]
    _check_inputs(dockerfile, context, project_dir)

    on_event("Building the image")
    _run(
        run,
        [
            "docker",
            "build",
            "--progress=plain",
            "--platform",
            "linux/amd64",
            "-f",
            str(dockerfile),
            "-t",
            local,
            str(context),
        ],
        "build_failed",
        "docker build failed.",
        on_line=on_event,
    )
    inspected = _run(
        run,
        ["docker", "image", "inspect", "--format", "{{.Id}}", local],
        "build_failed",
        "docker could not inspect the built image.",
    )
    tag = image_tag(inspected.stdout)
    image = f"{repository_url}:{tag}"

    on_event("Pushing the image to ECR")
    password = _registry_password(ecr)
    host = _docker_host(run)
    # The login token goes into a throwaway docker config, never the user's own.
    with tempfile.TemporaryDirectory(prefix="ownyard-docker-") as config_dir:
        env = {**host, "DOCKER_CONFIG": config_dir}
        _run(
            run,
            ["docker", "login", "--username", "AWS", "--password-stdin", registry],
            "push_failed",
            "docker could not log in to ECR.",
            stdin=password.encode("utf-8"),
            env=env,
            secret=password,
        )
        _run(run, ["docker", "tag", local, image], "push_failed", "docker tag failed.")
        _run(
            run,
            ["docker", "push", image],
            "push_failed",
            "docker push failed.",
            env=env,
            on_line=on_event,
        )
    return image
