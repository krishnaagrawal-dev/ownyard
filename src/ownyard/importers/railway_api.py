"""Loader for the Railway GraphQL API. One injectable function does the network call."""

from __future__ import annotations

import dataclasses
import http.client
import json
import ssl
import urllib.error
import urllib.request
from collections.abc import Callable, Collection, Mapping
from typing import Any, Literal

from ownyard.importers.model import (
    RailwayDomain,
    RailwayProject,
    RailwayService,
    RailwayVariable,
    RailwayVolume,
)
from ownyard.importers.railway_file import deploy_replicas
from ownyard.importers.railway_map import classify
from ownyard.output import EXIT_AWS, EXIT_USAGE, CommandError

API_URL = "https://backboard.railway.com/graphql/v2"
TIMEOUT_SECONDS = 30.0
PAGE_SIZE = 100
MAX_PAGES = 50
MAX_BODY_BYTES = 16 * 1024 * 1024
MIN_HIDDEN_LENGTH = 3

# Posts one GraphQL query and returns the parsed JSON answer ({"data": ..., "errors": ...}).
Poster = Callable[[str, Mapping[str, Any]], dict[str, Any]]
TokenKind = Literal["project", "account"]

_PAGE_INFO = "pageInfo { hasNextPage endCursor }"

Q_PROJECT_TOKEN = "query { projectToken { projectId environmentId } }"
Q_PROJECT = (
    "query($id: String!, $after: String) { project(id: $id) { id name "
    f"environments(first: {PAGE_SIZE}, after: $after) {{ edges {{ node {{ id name }} }} "
    f"{_PAGE_INFO} }} }} }}"
)
Q_INSTANCES = (
    "query($id: String!, $after: String) { environment(id: $id) { "
    f"serviceInstances(first: {PAGE_SIZE}, after: $after) {{ edges {{ node {{ "
    "serviceId serviceName builder dockerfilePath rootDirectory startCommand healthcheckPath "
    "cronSchedule region source { image repo } "
    "domains { serviceDomains { domain targetPort } customDomains { domain } } "
    f"}} }} {_PAGE_INFO} }} }} }}"
)
Q_VOLUMES = (
    "query($id: String!, $after: String) { environment(id: $id) { "
    f"volumeInstances(first: {PAGE_SIZE}, after: $after) {{ edges {{ node {{ "
    f"serviceId mountPath volume {{ name }} }} }} {_PAGE_INFO} }} }} }}"
)
Q_CONFIG = "query($id: String!) { environment(id: $id) { config(decryptVariables: false) } }"
Q_VARIABLES = (
    "query($p: String!, $e: String!, $s: String!) { "
    "variables(projectId: $p, environmentId: $e, serviceId: $s, unrendered: true) }"
)

_AUTH_WORDS = ("not authorized", "unauthorized", "unauthenticated", "forbidden", "invalid token")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the token to wherever it points, so none is followed."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def make_poster(
    token: str,
    kind: TokenKind,
    *,
    token_var: str = "the Railway token",
    opener: Callable[..., Any] | None = None,
    timeout: float = TIMEOUT_SECONDS,
    url: str = API_URL,
) -> Poster:
    """The real network call. A project token and an account token use different headers."""
    open_url = opener or urllib.request.build_opener(_NoRedirect).open
    auth = (
        {"Project-Access-Token": token}
        if kind == "project"
        else {"Authorization": f"Bearer {token}"}
    )
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        # The default Python user agent is refused by Railway's CDN.
        "User-Agent": "ownyard",
        **auth,
    }

    def scrub(text: str) -> str:
        return text.replace(token, "[redacted]")

    def post(query: str, variables: Mapping[str, Any]) -> dict[str, Any]:
        body = json.dumps({"query": query, "variables": dict(variables)}).encode()
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with open_url(request, timeout=timeout) as resp:
                raw = resp.read(MAX_BODY_BYTES + 1)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise _auth_failed(token_var) from None
            try:
                raw = e.read(MAX_BODY_BYTES + 1)
            except (OSError, http.client.HTTPException):
                raw = b""
            parsed = _json_object(raw)
            if parsed is not None and parsed.get("errors"):
                return parsed  # a rejected query still carries its GraphQL errors
            raise _api_error(f"Railway answered HTTP {e.code}") from None
        except TimeoutError:
            raise _api_error(f"Railway did not answer within {timeout:g} seconds") from None
        except (OSError, http.client.HTTPException) as e:
            reason = getattr(e, "reason", None) or e
            hint = []
            if isinstance(reason, ssl.SSLCertVerificationError):
                hint = ["If a proxy inspects TLS, point SSL_CERT_FILE at its CA bundle."]
            raise CommandError(
                "railway_api_error",
                f"could not reach Railway: {scrub(str(reason))}",
                hint,
                exit_code=EXIT_AWS,
            ) from None
        if len(raw) > MAX_BODY_BYTES:
            raise _api_error("Railway's answer is too large")
        parsed = _json_object(raw)
        if parsed is None:
            raise _api_error("Railway's answer is not a JSON object")
        return parsed

    return post


def _json_object(raw: bytes) -> dict[str, Any] | None:
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _auth_failed(token_var: str) -> CommandError:
    return CommandError(
        "railway_auth_failed",
        f"Railway did not accept the token from {token_var}",
        [
            "RAILWAY_TOKEN must be a project token; use RAILWAY_API_TOKEN for an account "
            "or workspace token, together with --project."
        ],
        exit_code=EXIT_AWS,
    )


def _api_error(message: str) -> CommandError:
    return CommandError("railway_api_error", message, exit_code=EXIT_AWS)


def _failure(errors: Any, what: str, token_var: str, hide: Collection[str]) -> CommandError:
    raw = [str(e.get("message", "")) for e in errors if isinstance(e, dict)]
    lowered = " ".join(raw if isinstance(errors, list) else []).lower()
    messages = [_mask(m, hide) for m in raw] if isinstance(errors, list) else []
    if any(w in lowered for w in _AUTH_WORDS) or (what == "token" and "not found" in lowered):
        return _auth_failed(token_var)
    if "not found" in lowered:
        hint = "Railway also answers 'not found' when the token cannot see it."
        return CommandError(
            "railway_not_found",
            f"Railway has no {what} with that id for this token",
            [hint],
            exit_code=EXIT_AWS,
        )
    shown = [m for m in messages if m] or ["no message"]
    return CommandError("railway_api_error", "Railway returned an error", shown, exit_code=EXIT_AWS)


def _mask(message: str, hide: Collection[str]) -> str:
    """An error message with every variable value read so far taken out, then shortened."""
    for value in sorted(hide, key=len, reverse=True):
        message = message.replace(value, "[hidden]")
    return " ".join(message.split())[:200]


def _shape(path: tuple[str, ...]) -> CommandError:
    return _api_error(f"unexpected answer from Railway (missing {'.'.join(path)})")


def _dig(data: Any, *path: str) -> Any:
    cur = data
    for key in path:
        if not isinstance(cur, dict) or key not in cur:
            raise _shape(path)
        cur = cur[key]
    return cur


class _Api:
    def __init__(self, post: Poster, token_var: str) -> None:
        self._post = post
        self._token_var = token_var
        self._values: set[str] = set()

    def remember(self, values: Collection[str]) -> None:
        """Variable values seen so far; they are kept out of any error text."""
        self._values.update(v for v in values if len(v) >= MIN_HIDDEN_LENGTH)

    def call(self, query: str, variables: Mapping[str, Any], what: str) -> dict[str, Any]:
        answer = self._post(query, variables)
        if answer.get("errors"):
            raise _failure(answer["errors"], what, self._token_var, self._values)
        data = answer.get("data")
        if not isinstance(data, dict):
            raise _api_error("Railway's answer has no data")
        return data

    def pages(
        self, query: str, variables: Mapping[str, Any], path: tuple[str, ...], what: str
    ) -> tuple[dict[str, Any], list[Any]]:
        """Every node of a connection, and the data of the first page."""
        nodes: list[Any] = []
        first: dict[str, Any] | None = None
        after: str | None = None
        for _ in range(MAX_PAGES):
            data = self.call(query, {**variables, "after": after}, what)
            first = first or data
            connection = _dig(data, *path)
            nodes.extend(_dig(edge, "node") for edge in _dig(connection, "edges"))
            info = _dig(connection, "pageInfo")
            after = info.get("endCursor") if isinstance(info, dict) else None
            if not (isinstance(info, dict) and info.get("hasNextPage") and after):
                return first, nodes
        raise _api_error("Railway returned too many pages")


def load_api(
    post: Poster,
    *,
    kind: TokenKind,
    project_id: str | None,
    environment: str,
    service: str | None,
    token_var: str = "the Railway token",
) -> RailwayProject:
    api = _Api(post, token_var)
    if project_id is None:
        if kind != "project":
            raise CommandError(
                "invalid_usage",
                "--project is required with RAILWAY_API_TOKEN",
                exit_code=EXIT_USAGE,
            )
        project_id = str(_dig(api.call(Q_PROJECT_TOKEN, {}, "token"), "projectToken", "projectId"))

    first, env_nodes = api.pages(
        Q_PROJECT, {"id": project_id}, ("project", "environments"), "project"
    )
    project_name = str(_dig(first, "project", "name"))
    env = _find_environment(env_nodes, environment)

    env_id = str(env["id"])
    _, instance_nodes = api.pages(
        Q_INSTANCES, {"id": env_id}, ("environment", "serviceInstances"), "environment"
    )
    replicas = _replicas(api, env_id)
    services = tuple(
        dataclasses.replace(s, replicas=replicas.get(s.id))
        for s in (_service(n) for n in instance_nodes)
    )
    _, volume_nodes = api.pages(
        Q_VOLUMES, {"id": env_id}, ("environment", "volumeInstances"), "environment"
    )
    services = tuple(_with_variables(api, s, project_id, env_id, service) for s in services)
    return RailwayProject(
        source="api",
        name=project_name,
        environment=str(env["name"]),
        services=services,
        volumes=tuple(_volume(n) for n in volume_nodes),
    )


def _find_environment(nodes: list[Any], wanted: str) -> dict[str, Any]:
    envs = [n for n in nodes if isinstance(n, dict) and "id" in n and "name" in n]
    for match in (
        [e for e in envs if e["name"] == wanted],
        [e for e in envs if str(e["name"]).lower() == wanted.lower()],
    ):
        if match:
            return match[0]
    raise CommandError(
        "railway_not_found",
        f"the Railway project has no environment named {wanted!r}",
        [f"environment: {e['name']}" for e in envs],
        exit_code=EXIT_AWS,
    )


def _table(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(node: dict[str, Any], key: str) -> str | None:
    value = node.get(key)
    return value if isinstance(value, str) and value else None


def _service(node: Any) -> RailwayService:
    if not isinstance(node, dict):
        raise _shape(("serviceInstances",))
    source = _table(node.get("source"))
    domains = _table(node.get("domains"))
    found = [
        RailwayDomain(str(d["domain"]), custom=False, target_port=_port_number(d.get("targetPort")))
        for d in domains.get("serviceDomains") or []
        if isinstance(d, dict) and "domain" in d
    ] + [
        RailwayDomain(str(d["domain"]), custom=True)
        for d in domains.get("customDomains") or []
        if isinstance(d, dict) and "domain" in d
    ]
    return RailwayService(
        id=str(_dig(node, "serviceId")),
        name=str(_dig(node, "serviceName")),
        builder=_text(node, "builder"),
        dockerfile_path=_text(node, "dockerfilePath"),
        root_directory=_text(node, "rootDirectory"),
        image=_text(source, "image"),
        repo=_text(source, "repo"),
        has_start_command=bool(node.get("startCommand")),
        healthcheck_path=_text(node, "healthcheckPath"),
        cron_schedule=_text(node, "cronSchedule"),
        region=_text(node, "region"),
        domains=tuple(found),
    )


def _port_number(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _volume(node: Any) -> RailwayVolume:
    volume = node.get("volume") if isinstance(node, dict) else None
    service_id = node.get("serviceId") if isinstance(node, dict) else None
    return RailwayVolume(
        name=str(_dig(volume, "name")),
        mount_path=str(_dig(node, "mountPath")),
        service_id=str(service_id) if service_id else None,
    )


def _replicas(api: _Api, env_id: str) -> dict[str, int]:
    """Replica counts from the environment config, or nothing when it cannot be read.

    The config is a free-form JSON value; only the replica numbers are taken out of it.
    """
    try:
        config = _dig(api.call(Q_CONFIG, {"id": env_id}, "environment"), "environment", "config")
    except CommandError:
        return {}
    services = config.get("services") if isinstance(config, dict) else None
    counts: dict[str, int] = {}
    for sid, body in services.items() if isinstance(services, dict) else ():
        deploy = body.get("deploy") if isinstance(body, dict) else None
        n = deploy_replicas(deploy)
        if n is not None:
            counts[str(sid)] = n
    return counts


def _with_variables(
    api: _Api, svc: RailwayService, project_id: str, env_id: str, wanted: str | None
) -> RailwayService:
    """Read variables only for services that could be the one imported."""
    if classify(svc, domains_known=True).kind != "web":
        return svc
    if wanted is not None and wanted.lower() != svc.name.lower():
        return svc
    data = api.call(Q_VARIABLES, {"p": project_id, "e": env_id, "s": svc.id}, "variables")
    raw = _dig(data, "variables")
    if not isinstance(raw, dict):
        raise _shape(("variables",))
    variables = tuple(
        RailwayVariable(str(k), v if isinstance(v, str) else json.dumps(v)) for k, v in raw.items()
    )
    api.remember([v.value for v in variables])
    return dataclasses.replace(svc, variables=variables)
