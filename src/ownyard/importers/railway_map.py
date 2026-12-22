"""Pure mapping from a Railway project tree to an ownyard Project and a report."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from pydantic import ValidationError

from ownyard.importers.model import ImportReport, NotImported, RailwayProject, RailwayService
from ownyard.output import EXIT_AWS, EXIT_USAGE, CommandError
from ownyard.project import (
    DEFAULT_DB_ENV_VAR,
    NAME_PATTERN,
    Database,
    Project,
    Service,
    default_name,
)

DEFAULT_REGION = "us-east-1"
SERVICE_KEY = "web"
DATABASE_KEY = "main"
DEFAULT_PORT = 8000
DEFAULT_DB_VERSION = "16"
MAX_INSTANCES_LIMIT = 20

_ENV_KEY_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_PORT_RE = re.compile(r"[0-9]{1,5}")
_REF_RE = re.compile(r"\$\{\{(.+?)\}\}")
_REF_FULL_RE = re.compile(r"\s*\$\{\{(.+?)\}\}\s*")
_TAG_VERSION_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")

_POSTGRES_IMAGES = {"postgres", "postgres-ssl", "postgresql", "postgresql-ssl"}
_REDIS_IMAGES = {"redis", "redis-stack", "redis-stack-server", "valkey", "keydb", "dragonfly"}
_OTHER_DB_IMAGES = {
    "mysql",
    "mariadb",
    "mongo",
    "mongodb",
    "clickhouse",
    "clickhouse-server",
    "cassandra",
    "couchdb",
    "influxdb",
    "neo4j",
    "timescaledb",
    "postgis",
    "pgvector",
    "cockroach",
    "memcached",
    "elasticsearch",
    "opensearch",
}
_BUILDERS = {
    "NIXPACKS": "Nixpacks",
    "RAILPACK": "Railpack",
    "HEROKU": "Heroku buildpacks",
    "PAKETO": "Paketo buildpacks",
}

Kind = Literal["postgres", "redis", "database", "cron", "worker", "web"]


@dataclass(frozen=True)
class MapOptions:
    name: str | None = None
    region: str = DEFAULT_REGION
    plain: frozenset[str] = frozenset()
    service: str | None = None


@dataclass(frozen=True)
class Detected:
    kind: Kind
    engine: str = ""  # display name of a database engine
    how: str = ""  # how a database was recognised


def classify(svc: RailwayService, domains_known: bool) -> Detected:
    """What a Railway service is, as far as v0.1 cares."""
    db = _detect_database(svc)
    if db is not None:
        return db
    if svc.cron_schedule:
        return Detected("cron")
    if domains_known and not svc.domains:
        return Detected("worker")
    return Detected("web")


def _detect_database(svc: RailwayService) -> Detected | None:
    if svc.image:
        base = _image_base(svc.image)
        how = f"its image {svc.image}"
    elif svc.repo is None:
        # No source at all: the only hint left is what the service is called.
        base = _name_hint(svc.name)
        how = "its name, because it has no source"
    else:
        return None
    if base in _POSTGRES_IMAGES:
        return Detected("postgres", "Postgres", how)
    if base in _REDIS_IMAGES:
        return Detected("redis", "Redis", how)
    if base in _OTHER_DB_IMAGES:
        return Detected("database", base, how)
    return None


def _image_base(image: str) -> str:
    last = image.split("@", 1)[0].rsplit("/", 1)[-1]
    return last.split(":", 1)[0].lower()


def _name_hint(name: str) -> str:
    lowered = name.lower()
    for word, base in (("postgres", "postgres"), ("redis", "redis"), ("mysql", "mysql")):
        if word in lowered:
            return base
    return ""


def _image_version(image: str) -> str | None:
    last = image.split("@", 1)[0].rsplit("/", 1)[-1]
    if ":" not in last:
        return None
    m = _TAG_VERSION_RE.match(last.split(":", 1)[1])
    return m.group(1) if m else None


def validate_options(name: str | None, region: str) -> None:
    """Reject a bad --name or --region before any network call."""
    try:
        Project(name=name or "myapp", region=region, service={SERVICE_KEY: Service(port=1)})
    except ValidationError as exc:
        details = []
        for err in exc.errors():
            option = "--name" if err["loc"] == ("name",) else "--region"
            cause = err.get("ctx", {}).get("error")
            details.append(f"{option}: {cause if cause is not None else err['msg']}")
        raise CommandError(
            "invalid_usage", "invalid option value", details, exit_code=EXIT_USAGE
        ) from None


def map_project(rp: RailwayProject, opts: MapOptions) -> tuple[Project, ImportReport]:
    validate_options(opts.name, opts.region)
    report = ImportReport(notes=list(rp.notes))
    kinds = {s.id: classify(s, rp.domains_known) for s in rp.services}
    web = _pick_web(rp, kinds, opts.service)
    others = {s.name for s in rp.services if s.id != web.id}

    pg = _pick_postgres(rp, kinds, web, others)
    db_var, env_var = _database_variable(web, pg, others)

    name = _project_name(rp, opts, report)
    port = _port(web, report)
    dockerfile, context = _build(web, report)
    size_note, min_i, max_i = _size(web, report)
    health = _health_path(web, report)
    database: dict[str, Database] = {}
    if pg is not None:
        database[DATABASE_KEY] = _map_database(pg, kinds[pg.id], env_var, report)
    env, secrets = _map_variables(rp, web, pg, db_var, env_var, others, opts, report)
    report.notes.append(size_note)

    service = Service(
        dockerfile=dockerfile,
        context=context,
        port=port,
        health_check_path=health,
        cpu=256,
        memory=512,
        min_instances=min_i,
        max_instances=max_i,
        env=env,
        secrets=secrets,
    )

    _report_service(web, rp, report, opts)
    _report_others(rp, kinds, web, pg, report)
    _report_volumes(rp, web, pg, report)
    for secret in secrets:
        report.secret_commands.append(
            f"aws secretsmanager create-secret --name ownyard/{name}/{secret} "
            f"--secret-string 'REPLACE_WITH_VALUE' --region {opts.region}"
        )
    if rp.source == "file":
        _report_file_gaps(report, opts)
    project = Project(
        name=name,
        region=opts.region,
        service={SERVICE_KEY: service},
        database=database,
    )
    return project, report


def _pick_web(rp: RailwayProject, kinds: dict[str, Detected], wanted: str | None) -> RailwayService:
    if wanted is not None:
        found = [s for s in rp.services if s.name == wanted] or [
            s for s in rp.services if s.name.lower() == wanted.lower()
        ]
        if not found:
            raise CommandError(
                "railway_not_found",
                f"no Railway service named {wanted!r}",
                [f"service: {s.name}" for s in rp.services],
                exit_code=EXIT_AWS,
            )
        chosen = found[0]
        kind = kinds[chosen.id].kind
        if kind != "web":
            raise CommandError(
                "invalid_usage",
                f"Railway service {chosen.name!r} cannot be imported: "
                f"{_not_web_reason(kinds[chosen.id])}",
                exit_code=EXIT_USAGE,
            )
        return chosen
    candidates = [s for s in rp.services if kinds[s.id].kind == "web"]
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise CommandError(
            "invalid_usage",
            "no web service to import: v0.1 imports one service with a public domain",
            [f"{s.name}: {_not_web_reason(kinds[s.id])}" for s in rp.services],
            exit_code=EXIT_USAGE,
        )
    raise CommandError(
        "invalid_usage",
        "more than one web service found; choose one with --service",
        [f"service: {s.name}" for s in candidates],
        exit_code=EXIT_USAGE,
    )


def _not_web_reason(found: Detected) -> str:
    return {
        "postgres": "it is a database",
        "redis": "it is a Redis database",
        "database": f"it is a {found.engine} database",
        "cron": "it is a cron job",
        "worker": "it has no public domain, so it is a worker",
        "web": "it is a web service",
    }[found.kind]


def _pick_postgres(
    rp: RailwayProject, kinds: dict[str, Detected], web: RailwayService, others: set[str]
) -> RailwayService | None:
    pgs = sorted((s for s in rp.services if kinds[s.id].kind == "postgres"), key=lambda s: s.name)
    referenced = {target for v in web.variables for target, _ in _refs(v.value, others)}
    for pg in pgs:
        if pg.name in referenced:
            return pg
    return pgs[0] if pgs else None


def _database_variable(
    web: RailwayService, pg: RailwayService | None, others: set[str]
) -> tuple[str | None, str]:
    """The variable that points at the database, and the name ownyard injects it under."""
    if pg is None:
        return None, DEFAULT_DB_ENV_VAR
    ranked: list[tuple[int, str]] = []
    for v in web.variables:
        ref = _single_ref(v.value, others)
        if ref is None or ref[0] != pg.name or not _ENV_KEY_RE.match(v.name):
            continue
        if ref[1] == "DATABASE_URL":
            rank = 0
        elif v.name == DEFAULT_DB_ENV_VAR:
            rank = 1
        elif ref[1].endswith("_URL"):
            rank = 2
        else:
            continue
        ranked.append((rank, v.name))
    if not ranked:
        return None, DEFAULT_DB_ENV_VAR
    chosen = min(ranked)[1]
    return chosen, chosen


def _map_variables(
    rp: RailwayProject,
    web: RailwayService,
    pg: RailwayService | None,
    db_var: str | None,
    env_var: str,
    others: set[str],
    opts: MapOptions,
    report: ImportReport,
) -> tuple[dict[str, str], list[str]]:
    env: dict[str, str] = {}
    secrets: list[str] = []
    dropped = 0
    names = {v.name for v in web.variables}
    for var in sorted(web.variables, key=lambda v: v.name):
        n = var.name
        if n.startswith("RAILWAY_"):
            dropped += 1
        elif n in ("PORT", db_var):
            continue
        elif refs := _refs(var.value, others):
            report.not_imported.append(NotImported(f"variable {n}", _ref_reason(refs, pg, env_var)))
        elif not _ENV_KEY_RE.match(n):
            report.not_imported.append(
                NotImported(
                    f"variable {n}", f"not a valid secret name (must match {_ENV_KEY_RE.pattern})"
                )
            )
        elif pg is not None and n == env_var:
            report.not_imported.append(
                NotImported(
                    f"variable {n}", f"ownyard injects the database connection string as {n}"
                )
            )
        elif n in opts.plain:
            env[n] = var.value
        else:
            secrets.append(n)
    if dropped:
        report.notes.append(f"Dropped {dropped} variable(s) that Railway injects (RAILWAY_*).")
    if rp.source == "api":
        for missing in sorted(opts.plain - names):
            report.notes.append(
                f"--plain {missing}: the Railway service has no variable with that name."
            )
        for ignored in sorted(opts.plain & {"PORT"}):
            report.notes.append(f"--plain {ignored}: not copied, it is used for service.web.port.")
        for ignored in sorted(n for n in opts.plain & names if n.startswith("RAILWAY_")):
            report.notes.append(f"--plain {ignored}: not copied, Railway injects it.")
    if env:
        report.imported.append(f"env {', '.join(env)} (plain values copied, as asked with --plain)")
    if secrets:
        report.imported.append(
            f"secrets {', '.join(secrets)} "
            "(names only; the values are never written to the file or shown)"
        )
    return env, secrets


def _ref_reason(refs: list[tuple[str, str]], pg: RailwayService | None, env_var: str) -> str:
    target = refs[0][0]
    if pg is not None and target == pg.name:
        return (
            f"refers to the database service {target}; ownyard injects one connection string, "
            f"as {env_var}"
        )
    return (
        f"refers to the Railway service {target}; references between services are not "
        "supported in v0.1"
    )


def _refs(value: str, known: set[str]) -> list[tuple[str, str]]:
    """Every ${{Service.VAR}} in the value that points at a known service."""
    found: list[tuple[str, str]] = []
    for m in _REF_RE.finditer(value):
        ref = _match_ref(m.group(1), known)
        if ref is not None:
            found.append(ref)
    return found


def _single_ref(value: str, known: set[str]) -> tuple[str, str] | None:
    m = _REF_FULL_RE.fullmatch(value)
    return _match_ref(m.group(1), known) if m else None


def _match_ref(inner: str, known: set[str]) -> tuple[str, str] | None:
    inner = inner.strip()
    # Longest name first, so that "api" does not swallow "api.v2".
    for name in sorted(known, key=len, reverse=True):
        if inner.startswith(f"{name}."):
            return name, inner[len(name) + 1 :].strip()
    return None


def _project_name(rp: RailwayProject, opts: MapOptions, report: ImportReport) -> str:
    if opts.name:
        return opts.name
    raw = rp.name or ""
    name = default_name(raw)
    if name != raw:
        report.notes.append(
            f"{raw!r} is not a valid ownyard name ({NAME_PATTERN}); using {name!r}. "
            "Change it with --name."
        )
    return name


def _port(web: RailwayService, report: ImportReport) -> int:
    value = next((v.value.strip() for v in web.variables if v.name == "PORT"), "")
    if _PORT_RE.fullmatch(value) and 1 <= int(value) <= 65535:
        report.notes.append(
            f"service.{SERVICE_KEY}.port {int(value)} comes from the PORT variable."
        )
        return int(value)
    for domain in web.domains:
        if not domain.custom and domain.target_port and 1 <= domain.target_port <= 65535:
            report.notes.append(
                f"service.{SERVICE_KEY}.port {domain.target_port} comes from the target port of "
                f"the Railway domain {domain.domain}, as there is no numeric PORT variable."
            )
            return domain.target_port
    report.needs_action.append(
        f"Check service.{SERVICE_KEY}.port: neither a numeric PORT variable nor a domain target "
        f"port was found on the Railway service, so {DEFAULT_PORT} was used."
    )
    return DEFAULT_PORT


def _health_path(web: RailwayService, report: ImportReport) -> str:
    path = web.healthcheck_path
    if path and path.startswith("/"):
        return path
    if path:
        report.notes.append(f"Railway health check path {path!r} does not start with /; using /.")
    else:
        report.notes.append("The Railway service has no health check path; using /.")
    return "/"


def _clean_rel(path: str) -> str | None:
    """A repo-relative path with no '..', or None when it cannot be used."""
    parts = [p for p in path.replace("\\", "/").split("/") if p not in ("", ".")]
    if ".." in parts or _DRIVE_RE.match(path):
        return None
    return "/".join(parts)


def _join(root: str, path: str) -> str:
    return f"{root}/{path}" if root else path


def _build(web: RailwayService, report: ImportReport) -> tuple[str, str]:
    root = ""
    if web.root_directory:
        cleaned = _clean_rel(web.root_directory)
        if cleaned is None:
            report.needs_action.append(
                f"Set service.{SERVICE_KEY}.context: the Railway root directory "
                f"{web.root_directory!r} cannot be used as a relative path."
            )
        else:
            root = cleaned
    context = root or "."
    if web.dockerfile_path:
        path = _clean_rel(web.dockerfile_path)
        if path:
            return _join(root, path), context
        report.needs_action.append(
            f"Set service.{SERVICE_KEY}.dockerfile: the Railway Dockerfile path "
            f"{web.dockerfile_path!r} cannot be used as a relative path."
        )
        return _join(root, "Dockerfile"), context
    if web.image:
        report.needs_action.append(
            f"Write a Dockerfile: the Railway service deploys the image {web.image} without "
            "a build (it can start with FROM that image)."
        )
    elif web.builder in _BUILDERS:
        report.needs_action.append(
            f"Write a Dockerfile unless the repository already has one: the Railway service "
            f"builds with {_BUILDERS[web.builder]}."
        )
    elif web.builder != "DOCKERFILE":
        report.needs_action.append(
            "Check the Dockerfile: the Railway configuration does not say how the service "
            f"builds, and ownyard builds {_join(root, 'Dockerfile')}."
        )
    return _join(root, "Dockerfile"), context


def _size(web: RailwayService, report: ImportReport) -> tuple[str, int, int]:
    n = web.replicas
    if n is None:
        report.notes.append("No replica count was available: min_instances is 1.")
        n = 1
    elif n < 1:
        report.notes.append(f"Railway reports {n} replicas; ownyard needs at least 1.")
    elif n > MAX_INSTANCES_LIMIT:
        report.notes.append(
            f"Railway runs {n} replicas; ownyard allows at most {MAX_INSTANCES_LIMIT}."
        )
    low = min(max(1, n), MAX_INSTANCES_LIMIT)
    high = min(max(2, low), MAX_INSTANCES_LIMIT)
    note = (
        "Railway sizes do not map to Fargate sizes: using cpu 256 and memory 512, "
        f"min_instances {low} (Railway replicas) and max_instances {high}. Set them to fit the app."
    )
    return note, low, high


def _map_database(
    pg: RailwayService, found: Detected, env_var: str, report: ImportReport
) -> Database:
    version = _image_version(pg.image) if pg.image else None
    if version is None:
        report.notes.append(
            f"The Postgres version of Railway service {pg.name} could not be read from its image "
            f"tag; using {DEFAULT_DB_VERSION}."
        )
        version = DEFAULT_DB_VERSION
    report.imported.append(
        f"database {DATABASE_KEY} (Postgres {version}, from Railway service {pg.name}, "
        f"detected from {found.how})"
    )
    report.notes.append(
        f"database {DATABASE_KEY} uses the defaults db.t4g.micro and 20 GB; size it before "
        f"restoring data. The connection string is injected as {env_var}."
    )
    report.needs_action.append(
        "Copy the database data (it is not copied for you): "
        'pg_dump --format=custom --no-owner --file main.dump "$RAILWAY_DATABASE_URL", then '
        'pg_restore --no-owner --dbname "$OWNYARD_DATABASE_URL" main.dump '
        "(point OWNYARD_DATABASE_URL at the new database after ownyard up)."
    )
    return Database(version=version, env_var=env_var)


def _report_service(
    web: RailwayService, rp: RailwayProject, report: ImportReport, opts: MapOptions
) -> None:
    origin = f"Railway service {web.name}" if rp.source == "api" else web.name
    report.imported.insert(0, f"service {SERVICE_KEY} (from {origin})")
    if rp.source == "api":
        report.notes.append(f"Read Railway project {rp.name!r}, environment {rp.environment!r}.")
    if web.has_start_command:
        report.needs_action.append(
            "Move the Railway start command into the Dockerfile CMD: ownyard runs the image "
            "as built."
        )
    for domain in web.domains:
        if domain.custom:
            report.not_imported.append(
                NotImported(
                    f"custom domain {domain.domain}",
                    "custom domains are not supported in v0.1; ownyard serves the generated URL",
                )
            )
    where = f" (the service runs in {web.region} on Railway)" if web.region else ""
    report.not_imported.append(
        NotImported(
            "region",
            f"Railway regions are not AWS regions and are not mapped{where}; "
            f"using {opts.region} (change it with --region)",
        )
    )


def _report_others(
    rp: RailwayProject,
    kinds: dict[str, Detected],
    web: RailwayService,
    pg: RailwayService | None,
    report: ImportReport,
) -> None:
    for s in rp.services:
        found = kinds[s.id]
        if s.id == web.id or (pg is not None and s.id == pg.id):
            continue
        why = {
            "postgres": "only one database is supported in v0.1",
            "redis": "Redis is not supported in v0.1",
            "database": f"{found.engine} is not supported in v0.1, only Postgres",
            "cron": f"cron jobs are not supported in v0.1 (schedule {s.cron_schedule})",
            "worker": "workers are not supported in v0.1 (the service has no public domain)",
            "web": "additional web services are not supported in v0.1, only one service",
        }[found.kind]
        report.not_imported.append(NotImported(f"service {s.name}", why))


def _report_volumes(
    rp: RailwayProject, web: RailwayService, pg: RailwayService | None, report: ImportReport
) -> None:
    names = {s.id: s.name for s in rp.services}
    for v in rp.volumes:
        if pg is not None and v.service_id == pg.id:
            continue
        owner = names.get(v.service_id or "", "no service")
        report.not_imported.append(
            NotImported(
                f"volume {v.name}",
                f"volumes are not supported in v0.1 (mounted at {v.mount_path} on {owner})",
            )
        )


def _report_file_gaps(report: ImportReport, opts: MapOptions) -> None:
    report.not_imported.append(
        NotImported(
            "variables", "a Railway config file holds no variables; add env and secrets by hand"
        )
    )
    report.not_imported.append(
        NotImported("databases", "a Railway config file does not describe databases")
    )
    report.needs_action.append(
        f"Add env and secrets to service.{SERVICE_KEY}, and a [database.{DATABASE_KEY}] table "
        "if the app needs Postgres. Set RAILWAY_TOKEN to import them from Railway instead."
    )
    if opts.plain:
        report.notes.append("--plain was ignored: a Railway config file holds no variables.")
