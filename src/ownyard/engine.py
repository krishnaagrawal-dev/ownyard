"""The Engine implementation: AWS for state, logs and status, Pulumi for the infrastructure."""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    CredentialRetrievalError,
    NoCredentialsError,
    PartialCredentialsError,
    ProfileNotFound,
    SSOTokenLoadError,
    TokenRetrievalError,
    UnauthorizedSSOTokenError,
)

from ownyard import bootstrap
from ownyard.bootstrap import AwsClients, ClientFactory, StateInfo
from ownyard.build import BuildFn, build_and_push
from ownyard.engine_api import (
    CostEstimate,
    DownResult,
    EngineError,
    LogLine,
    PlanResult,
    StatusResult,
    UpResult,
    account_line,
)
from ownyard.project import Project
from ownyard.runner import RunnerFactory, default_runner
from ownyard.stack import (
    OUT_CLUSTER,
    OUT_DATABASE_ENDPOINT,
    OUT_DATABASE_IDENTIFIER,
    OUT_ECR_REPOSITORY_URL,
    OUT_LOG_GROUP,
    OUT_SERVICE_ARN,
    OUT_URL,
    StackInputs,
)

PLACEHOLDER_IMAGE = "(built during up)"
LOG_POLL_SECONDS = 2
LOG_OVERLAP_MS = 5000

CREDENTIAL_FIX = (
    "AWS credentials were not found or have expired. Set them up with `aws configure`, "
    "`aws sso login` or the AWS_PROFILE environment variable, then retry."
)
_CREDENTIAL_ERROR_CODES = {
    "ExpiredToken",
    "ExpiredTokenException",
    "InvalidClientTokenId",
    "InvalidAccessKeyId",
    "UnrecognizedClientException",
    "SignatureDoesNotMatch",
    "AuthFailure",
}
_CREDENTIAL_EXCEPTIONS = (
    NoCredentialsError,
    PartialCredentialsError,
    CredentialRetrievalError,
    TokenRetrievalError,
    ProfileNotFound,
    SSOTokenLoadError,
    UnauthorizedSSOTokenError,
)

REDACTED = "[REDACTED]"
_KEY_ID_RE = re.compile(r"\b(?:AKIA|ASIA|AIDA|AROA|AGPA|ANPA|ANVA|APKA|ABIA|ACCA)[A-Z0-9]{16}\b")
_ASSIGNED_RE = re.compile(
    r"""(?ix)
    \b(?P<key>(?:aws[_-]?)?(?:secret[_-]?access[_-]?key|session[_-]?token|security[_-]?token
        |access[_-]?token|authorization|password|passwd|token))
    (?P<sep>["']?\s*[:=]\s*["']?)
    (?P<value>(?:(?:bearer|basic)\s+)?[^\s"',;]+)
    """
)
_LONG_RE = re.compile(
    r"(?<![A-Za-z0-9+/=_-])(?:[A-Za-z0-9+/]{40}|[A-Za-z0-9+/=_-]{100,})(?![A-Za-z0-9+/=_-])"
)


def _looks_secret(token: str) -> bool:
    return (
        any(c.islower() for c in token)
        and any(c.isupper() for c in token)
        and any(c.isdigit() for c in token)
    )


def redact(text: str) -> str:
    """Mask anything shaped like an AWS key, a session token or an assigned password."""
    text = _KEY_ID_RE.sub(REDACTED, text)
    text = _ASSIGNED_RE.sub(lambda m: f"{m['key']}{m['sep']}{REDACTED}", text)
    return _LONG_RE.sub(lambda m: REDACTED if _looks_secret(m.group(0)) else m.group(0), text)


def to_engine_error(exc: BaseException, default_code: str) -> EngineError:
    """Map any exception to an EngineError whose text is free of credentials."""
    if isinstance(exc, EngineError):
        return _clean(exc)
    if isinstance(exc, _CREDENTIAL_EXCEPTIONS):
        return EngineError("no_credentials", CREDENTIAL_FIX)
    if isinstance(exc, ClientError):
        error = exc.response.get("Error", {})
        code = str(error.get("Code", ""))
        if code in _CREDENTIAL_ERROR_CODES:
            return EngineError("no_credentials", CREDENTIAL_FIX)
        operation = exc.operation_name
        message = redact(f"AWS {operation} failed: {code}: {error.get('Message', '')}".strip())
        details = []
        if code in {"AccessDenied", "AccessDeniedException", "UnauthorizedOperation", "403"}:
            details.append(
                "This AWS identity is not allowed to make that call. Check its IAM permissions."
            )
        return EngineError("aws_error", message, details)
    if isinstance(exc, BotoCoreError):
        return EngineError(
            "aws_error",
            redact(f"AWS request failed: {exc}"),
            ["Check your network connection and the AWS region, then retry."],
        )
    return EngineError(default_code, redact(f"Unexpected {type(exc).__name__}: {exc}"))


def _clean(err: EngineError) -> EngineError:
    clean = EngineError(err.code, redact(err.message), [redact(d) for d in err.details])
    clean.__cause__ = err.__cause__
    return clean


def _emitter(on_event: Callable[[str], None]) -> Callable[[str], None]:
    return lambda message: on_event(redact(message))


class _Steps:
    """Numbers the steps of a command and says, on failure, what exists and what is left."""

    def __init__(
        self, emit: Callable[[str], None], labels: list[str], states: list[str], retry: str
    ) -> None:
        self._emit = emit
        self._labels = labels
        self._states = states  # states[k]: what is true once k steps have finished
        self._retry = retry
        self.current = 0

    def begin(self, label: str | None = None) -> None:
        self.current += 1
        text = label or self._labels[self.current - 1]
        self._emit(f"[{self.current}/{len(self._labels)}] {text}")

    def notes(self) -> list[str]:
        if self.current == 0:
            return []
        notes = [
            f"Failed at step {self.current} of {len(self._labels)}: "
            f"{self._labels[self.current - 1]}.",
            self._states[self.current - 1],
            "If that step changed anything before it failed, `ownyard status` shows what exists.",
        ]
        rest = self._labels[self.current :]
        if rest:
            notes.append("Not done: " + "; ".join(rest) + ".")
        notes.append(self._retry)
        return notes


def _down_steps(emit: Callable[[str], None], *, keeping: bool, deleting: bool) -> _Steps:
    nothing = "Nothing was removed yet."
    lookup = "Looking for the stack"
    if keeping:
        labels = [lookup, "Removing the service and keeping the database"]
        return _Steps(emit, labels, [nothing, nothing], "Running `ownyard down` again is safe.")
    if deleting:
        labels = [
            lookup,
            "Removing the service and switching off database deletion protection",
            "Destroying the remaining resources",
            "Removing the stack record",
        ]
        states = [
            nothing,
            nothing,
            "The service is removed and deletion protection is off, but the database still exists.",
            "Every resource is destroyed; only the stack record is left.",
        ]
        retry = "Run `ownyard down --delete-database` again to finish; it is safe to repeat."
        return _Steps(emit, labels, states, retry)
    labels = [lookup, "Destroying the resources", "Removing the stack record"]
    states = [nothing, nothing, "Every resource is destroyed; only the stack record is left."]
    return _Steps(emit, labels, states, "Running `ownyard down` again is safe.")


def _with_notes(err: EngineError, notes: list[str]) -> EngineError:
    if not notes:
        return err
    out = EngineError(err.code, err.message, [*err.details, *notes])
    out.__cause__ = err.__cause__
    return out


UP_LABELS = [
    "Preparing state storage (S3 bucket and KMS key)",
    "Checking that every secret exists and has a value",
    "Creating the image repository and log group",
    "Building and pushing the image",
    "Deploying the service",
    "Reading the result",
]
UP_KEPT_BASE = "The stack already has an image repository; leaving it as it is"
UP_STATES = [
    "Nothing was created by this run yet.",
    "The state bucket and KMS key exist (`down` keeps them).",
    "The state bucket and KMS key exist; the secrets check only reads.",
    "The state bucket, KMS key, image repository and log group exist.",
    "The state bucket, KMS key, image repository and log group exist, and there may be a new "
    "image in the repository.",
    "The deploy finished; only reading its outputs was left.",
]
UP_RETRY = "Running `ownyard up` again is safe; it continues from here."

SECRET_VALUE_PLACEHOLDER = "REPLACE_WITH_VALUE"
_PLACEHOLDER_ACCOUNT = "000000000000"

SecretStatus = Literal["ready", "missing", "no_value", "deleted"]
_SECRET_REASON = {
    "missing": "does not exist",
    "no_value": "has no value",
    "deleted": "is scheduled for deletion",
}


@dataclass(frozen=True)
class _Secret:
    name: str
    secret_id: str
    status: SecretStatus
    arn: str | None

    def command(self, region: str) -> str:
        value = f"--secret-string '{SECRET_VALUE_PLACEHOLDER}'"
        if self.status == "missing":
            return (
                f"aws secretsmanager create-secret --name {self.secret_id} {value} "
                f"--region {region}"
            )
        if self.status == "no_value":
            return (
                f"aws secretsmanager put-secret-value --secret-id {self.secret_id} {value} "
                f"--region {region}"
            )
        return f"aws secretsmanager restore-secret --secret-id {self.secret_id} --region {region}"


def _secret_id(project: Project, name: str) -> str:
    return f"ownyard/{project.name}/{name}"


def _lookup_secrets(clients: AwsClients, project: Project) -> list[_Secret]:
    """Classify each user secret with DescribeSecret. No secret value is ever read."""
    found = []
    for name in next(iter(project.service.values())).secrets:
        secret_id = _secret_id(project, name)
        try:
            info = clients.secretsmanager.describe_secret(SecretId=secret_id)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ResourceNotFoundException":
                raise
            found.append(_Secret(name, secret_id, "missing", None))
            continue
        versions = info.get("VersionIdsToStages", {})
        status: SecretStatus = "ready"
        if info.get("DeletedDate") is not None:
            status = "deleted"
        elif not any("AWSCURRENT" in stages for stages in versions.values()):
            status = "no_value"
        found.append(_Secret(name, secret_id, status, info.get("ARN")))
    return found


def _require_ready(secrets: list[_Secret], region: str) -> dict[str, str]:
    """The ARN of every secret, or `missing_secret_values` with a command per problem."""
    bad = [s for s in secrets if s.status != "ready" or not s.arn]
    if bad:
        reasons = ", ".join(f"{s.name} {_SECRET_REASON.get(s.status, 'has no ARN')}" for s in bad)
        raise EngineError(
            "missing_secret_values",
            f"{len(bad)} secret{'s are' if len(bad) != 1 else ' is'} not ready: {reasons}. "
            "Run each command below with the real value, then run `ownyard up` again.",
            [s.command(region) for s in bad],
        )
    return {s.name: s.arn for s in secrets if s.arn}


def _plan_arns(secrets: list[_Secret], project: Project) -> dict[str, str]:
    """Real ARNs where the secret is ready, a clearly fake one otherwise. Never fails."""
    prefix = f"arn:aws:secretsmanager:{project.region}:{_PLACEHOLDER_ACCOUNT}:secret:"
    return {
        s.name: s.arn if s.status == "ready" and s.arn else f"{prefix}{s.secret_id}-PLACEHOLDER"
        for s in secrets
    }


def _has_repository(outputs: dict[str, Any] | None) -> bool:
    """True when the stack already has an image repository.

    Running the base mode over such a stack would delete the service and database, so `up`
    runs it only on a stack without one.
    """
    return bool(outputs and outputs.get(OUT_ECR_REPOSITORY_URL))


class AwsEngine:
    def __init__(
        self,
        *,
        runner_factory: RunnerFactory = default_runner,
        build: BuildFn = build_and_push,
        client_factory: ClientFactory = bootstrap.default_clients,
        estimate_cost: Callable[[Project], CostEstimate] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._runner_factory = runner_factory
        self._build = build
        self._client_factory = client_factory
        self._client_cache: dict[str, AwsClients] = {}
        self._estimate_cost = estimate_cost
        self._sleep = sleep
        self._now = now
        self._monotonic = monotonic

    def _clients(self, region: str) -> AwsClients:
        # One instance per region, so the caller identity is looked up once per CLI command.
        if region not in self._client_cache:
            self._client_cache[region] = self._client_factory(region)
        return self._client_cache[region]

    def whoami(self, project: Project) -> tuple[str, str]:
        try:
            who = self._clients(project.region).identity()
            return who.account_id, who.arn
        except Exception as exc:
            raise to_engine_error(exc, "aws_error") from exc

    def _estimate(self, project: Project) -> CostEstimate:
        if self._estimate_cost is not None:
            return self._estimate_cost(project)
        from ownyard.cost import estimate

        return estimate(project)

    def plan(self, project: Project, project_dir: Path) -> PlanResult:
        try:
            clients = self._clients(project.region)
            who = clients.identity()
            state = bootstrap.find_state(clients)
            runner = self._runner_factory(project, state)
            summary = runner.preview(
                StackInputs(
                    project,
                    "full",
                    image_uri=PLACEHOLDER_IMAGE,
                    secret_arns=self._plan_secret_arns(clients, project),
                )
            )
            return PlanResult(
                creates=summary.creates,
                updates=summary.updates,
                deletes=summary.deletes,
                resources=summary.resources,
                monthly_cost=self._estimate(project),
                account_id=who.account_id,
                identity=who.arn,
            )
        except Exception as exc:
            raise to_engine_error(exc, "deploy_failed") from exc

    @staticmethod
    def _plan_secret_arns(clients: AwsClients, project: Project) -> dict[str, str]:
        try:
            return _plan_arns(_lookup_secrets(clients, project), project)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in _CREDENTIAL_ERROR_CODES:
                raise
            # A secret the plan cannot read must not fail the plan: use fakes for all of them.
            names = next(iter(project.service.values())).secrets
            return _plan_arns(
                [_Secret(n, _secret_id(project, n), "missing", None) for n in names], project
            )

    def up(self, project: Project, project_dir: Path, on_event: Callable[[str], None]) -> UpResult:
        emit = _emitter(on_event)
        steps = _Steps(emit, UP_LABELS, UP_STATES, UP_RETRY)
        started = self._monotonic()
        try:
            clients = self._clients(project.region)
            who = clients.identity()
            emit(account_line(who.account_id, who.arn, project.region))
            steps.begin()
            state = bootstrap.ensure_state(clients)
            runner = self._runner_factory(project, state)

            steps.begin()
            secret_arns = _require_ready(_lookup_secrets(clients, project), project.region)

            outputs = runner.outputs()
            if _has_repository(outputs):
                steps.begin(UP_KEPT_BASE)
            else:
                steps.begin()
                runner.up(StackInputs(project, "base"), emit)
                outputs = runner.outputs()
            if not outputs or not outputs.get(OUT_ECR_REPOSITORY_URL):
                raise EngineError(
                    "deploy_failed", "The stack has no image repository after the update."
                )

            steps.begin()
            image = self._build(
                project=project,
                project_dir=project_dir,
                repository_url=outputs[OUT_ECR_REPOSITORY_URL],
                ecr=clients.ecr,
                on_event=emit,
            )

            steps.begin()
            runner.up(StackInputs(project, "full", image_uri=image, secret_arns=secret_arns), emit)

            steps.begin()
            outputs = runner.outputs() or {}
            if not outputs.get(OUT_URL) or not outputs.get(OUT_SERVICE_ARN):
                raise EngineError(
                    "deploy_failed",
                    "The update finished but the stack has no service URL.",
                    ["Run `ownyard status` to see what exists, then retry `ownyard up`."],
                )
            return UpResult(
                url=outputs[OUT_URL],
                service_arn=outputs[OUT_SERVICE_ARN],
                image=image,
                database_endpoint=outputs.get(OUT_DATABASE_ENDPOINT),
                duration_seconds=self._monotonic() - started,
                account_id=who.account_id,
                identity=who.arn,
            )
        except Exception as exc:
            err = to_engine_error(exc, "deploy_failed")
            raise _with_notes(err, steps.notes()) from exc

    def down(
        self,
        project: Project,
        *,
        delete_database: bool,
        final_snapshot: bool,
        on_event: Callable[[str], None],
    ) -> DownResult:
        emit = _emitter(on_event)
        database_key = next(iter(project.database), None)
        deleting = delete_database and database_key is not None
        keeping = database_key is not None and not delete_database
        steps = _down_steps(emit, keeping=keeping, deleting=deleting)
        try:
            clients = self._clients(project.region)
            who = clients.identity()
            emit(account_line(who.account_id, who.arn, project.region))

            def result(removed: int, snapshot: str | None, kept: list[str]) -> DownResult:
                return DownResult(removed, snapshot, kept, who.account_id, who.arn)

            state = bootstrap.find_state(clients)
            if state is None:
                return result(0, None, self._kept(clients, project, [], None))
            runner = self._runner_factory(project, state)

            steps.begin()
            outputs = runner.outputs()
            if outputs is None:
                return result(0, None, self._kept(clients, project, [], state))

            if keeping:
                steps.begin()
                change = runner.up(StackInputs(project, "database_only"), emit)
                left = runner.resources()
                return result(change.deletes, None, self._kept(clients, project, left, state))

            snapshot_id: str | None = None
            removed = 0
            if deleting:
                steps.begin()
                if final_snapshot:
                    stamp = self._now().astimezone(UTC).strftime("%Y%m%d%H%M%S")
                    snapshot_id = f"ownyard-{project.name}-{database_key}-final-{stamp}"
                first = runner.up(
                    StackInputs(
                        project,
                        "database_only",
                        database_deletion_protection=False,
                        database_final_snapshot_id=snapshot_id,
                    ),
                    emit,
                )
                removed += first.deletes
            steps.begin()
            removed += runner.destroy(emit).deletes
            steps.begin()
            runner.remove()
            return result(removed, snapshot_id, self._kept(clients, project, [], state))
        except Exception as exc:
            err = to_engine_error(exc, "deploy_failed")
            raise _with_notes(err, steps.notes()) from exc

    @staticmethod
    def _kept(
        clients: AwsClients, project: Project, stack_lines: list[str], state: StateInfo | None
    ) -> list[str]:
        """What `down` leaves behind: the stack's remaining resources, state and user secrets."""
        kept = list(stack_lines)
        if state is not None:
            kept += [f"state bucket {state.bucket}", f"KMS key {bootstrap.KMS_ALIAS}"]
        try:
            secrets = _lookup_secrets(clients, project)
        except ClientError as exc:
            # The teardown is already done by now; do not fail it over a listing.
            code = exc.response.get("Error", {}).get("Code", "error")
            return [
                *kept,
                f"your secrets under ownyard/{project.name}/ (could not list them: {code})",
            ]
        for secret in secrets:
            if secret.status not in ("missing", "deleted"):
                kept.append(
                    f"secret {secret.secret_id} (delete: aws secretsmanager delete-secret "
                    f"--secret-id {secret.secret_id} --region {project.region})"
                )
        return kept

    def status(self, project: Project) -> StatusResult:
        try:
            clients = self._clients(project.region)
            who = clients.identity()
            state = bootstrap.find_state(clients)
            absent = StatusResult(False, None, 0, 0, None, who.account_id, who.arn)
            if state is None:
                return absent
            outputs = self._runner_factory(project, state).outputs()
            if outputs is None:
                return absent
            running = desired = 0
            service_arn = outputs.get(OUT_SERVICE_ARN)
            if service_arn:
                described = clients.ecs.describe_services(
                    cluster=outputs[OUT_CLUSTER], services=[service_arn]
                )
                for svc in described.get("services", [])[:1]:
                    running = svc.get("runningCount", 0)
                    desired = svc.get("desiredCount", 0)
            database_status: str | None = None
            identifier = outputs.get(OUT_DATABASE_IDENTIFIER)
            if identifier:
                database_status = self._database_status(clients, identifier)
            return StatusResult(
                deployed=bool(service_arn),
                url=outputs.get(OUT_URL) if service_arn else None,
                running=running,
                desired=desired,
                database_status=database_status,
                account_id=who.account_id,
                identity=who.arn,
            )
        except Exception as exc:
            raise to_engine_error(exc, "aws_error") from exc

    @staticmethod
    def _database_status(clients: AwsClients, identifier: str) -> str:
        try:
            found = clients.rds.describe_db_instances(DBInstanceIdentifier=identifier)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "DBInstanceNotFound":
                return "not found"
            raise
        instances = found.get("DBInstances", [])
        return instances[0].get("DBInstanceStatus", "unknown") if instances else "not found"

    def logs(self, project: Project, *, follow: bool, since: timedelta) -> Iterator[LogLine]:
        try:
            clients = self._clients(project.region)
            state = bootstrap.find_state(clients)
            outputs = self._runner_factory(project, state).outputs() if state else None
            group = (outputs or {}).get(OUT_LOG_GROUP)
            if not outputs or not (group and outputs.get(OUT_SERVICE_ARN)):
                raise EngineError(
                    "not_deployed",
                    "The service is not deployed, so there are no logs to show.",
                    ["Run `ownyard up` first."],
                )
        except Exception as exc:
            raise to_engine_error(exc, "aws_error") from exc
        start_ms = int((self._now() - since).timestamp() * 1000)
        return self._guarded(self._stream(clients, group, start_ms, follow))

    @staticmethod
    def _guarded(lines: Iterator[LogLine]) -> Iterator[LogLine]:
        try:
            yield from lines
        except Exception as exc:
            raise to_engine_error(exc, "aws_error") from exc

    def _stream(
        self, clients: AwsClients, group: str, start_ms: int, follow: bool
    ) -> Iterator[LogLine]:
        seen: dict[str, int] = {}
        while True:
            newest = start_ms
            token: str | None = None
            while True:
                kwargs: dict[str, Any] = {"logGroupName": group, "startTime": start_ms}
                if token:
                    kwargs["nextToken"] = token
                page = clients.logs.filter_log_events(**kwargs)
                for event in page.get("events", []):
                    event_id = event.get("eventId", "")
                    stamp = event.get("timestamp", 0)
                    if event_id in seen:
                        continue
                    seen[event_id] = stamp
                    newest = max(newest, stamp)
                    # Left as the application wrote it: this is the user's own output, not ours.
                    yield LogLine(
                        timestamp=datetime.fromtimestamp(stamp / 1000, UTC),
                        stream=event.get("logStreamName", ""),
                        message=event.get("message", "").rstrip("\n"),
                    )
                token = page.get("nextToken")
                if not token:
                    break
            if not follow:
                return
            # Re-read a short overlap so lines that reach CloudWatch late are not lost.
            start_ms = max(start_ms, newest - LOG_OVERLAP_MS)
            seen = {i: t for i, t in seen.items() if t >= start_ms}
            self._sleep(LOG_POLL_SECONDS)
