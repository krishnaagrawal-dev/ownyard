from __future__ import annotations

from pathlib import Path

import pytest

from ownyard.importers.model import (
    ImportReport,
    RailwayDomain,
    RailwayProject,
    RailwayService,
)
from ownyard.importers.railway_map import MapOptions, classify, map_project
from ownyard.output import CommandError
from ownyard.project import Project, dump_project, load_project, validate_file
from railway_fakes import postgres, svc, tree, variables, volume


def run(rp: RailwayProject, **opts: object) -> tuple[Project, ImportReport]:
    return map_project(rp, MapOptions(**opts))  # type: ignore[arg-type]


def not_imported(report: ImportReport) -> dict[str, str]:
    return {n.what: n.why for n in report.not_imported}


def written_ok(project: Project, tmp_path: Path) -> None:
    """The file ownyard would write loads back to the same project."""
    path = tmp_path / "ownyard.toml"
    path.write_text(dump_project(project), encoding="utf-8")
    assert validate_file(path) == []
    assert load_project(path) == project


# the basic mapping


def test_web_service_and_postgres(tmp_path: Path) -> None:
    api = svc(
        "api",
        dockerfile_path="Dockerfile",
        healthcheck_path="/healthz",
        replicas=3,
        variables=variables(
            PORT="8080", DATABASE_URL="${{Postgres.DATABASE_URL}}", ALPHA_VAR="x", LOG_LEVEL="y"
        ),
    )
    project, report = run(tree(api, postgres()), plain=frozenset({"LOG_LEVEL"}))
    web = project.service["web"]
    assert (project.name, project.region) == ("shop", "us-east-1")
    assert web.port == 8080
    assert web.dockerfile == "Dockerfile" and web.context == "."
    assert web.health_check_path == "/healthz"
    assert (web.cpu, web.memory) == (256, 512)
    assert (web.min_instances, web.max_instances) == (3, 3)
    assert web.env == {"LOG_LEVEL": "y"}
    assert web.secrets == ["ALPHA_VAR"]
    db = project.database["main"]
    assert (db.version, db.env_var) == ("16", "DATABASE_URL")
    assert report.imported[0] == "service web (from Railway service api)"
    assert any(
        i.startswith("database main (Postgres 16, from Railway service Postgres")
        for i in report.imported
    )
    assert any("pg_dump" in a and "pg_restore" in a for a in report.needs_action)
    written_ok(project, tmp_path)


def test_secret_commands_one_per_secret() -> None:
    api = svc("api", variables=variables(B_KEY="1", A_KEY="2"))
    project, report = run(tree(api), region="eu-west-1")
    assert project.service["web"].secrets == ["A_KEY", "B_KEY"]
    assert report.secret_commands == [
        "aws secretsmanager create-secret --name ownyard/shop/A_KEY "
        "--secret-string 'REPLACE_WITH_VALUE' --region eu-west-1",
        "aws secretsmanager create-secret --name ownyard/shop/B_KEY "
        "--secret-string 'REPLACE_WITH_VALUE' --region eu-west-1",
    ]


def test_secret_names_are_described_without_claiming_values_were_unread() -> None:
    _, report = run(tree(svc("api", variables=variables(K_ONE="1"))))
    line = next(i for i in report.imported if i.startswith("secrets "))
    assert line == "secrets K_ONE (names only; the values are never written to the file or shown)"
    assert "not read" not in line


def test_no_variables_means_no_secret_commands() -> None:
    _, report = run(tree(svc("api")))
    assert report.secret_commands == []


# Dockerfile


@pytest.mark.parametrize(
    ("fields", "dockerfile", "context"),
    [
        ({"dockerfile_path": "docker/Dockerfile.prod"}, "docker/Dockerfile.prod", "."),
        ({"dockerfile_path": "/docker/Dockerfile"}, "docker/Dockerfile", "."),
        (
            {"dockerfile_path": "Dockerfile", "root_directory": "/services/api"},
            "services/api/Dockerfile",
            "services/api",
        ),
        ({"root_directory": "apps/web"}, "apps/web/Dockerfile", "apps/web"),
        ({"builder": "DOCKERFILE"}, "Dockerfile", "."),
    ],
)
def test_dockerfile_builds(fields: dict[str, str], dockerfile: str, context: str) -> None:
    project, report = run(tree(svc("api", **fields)))
    web = project.service["web"]
    assert (web.dockerfile, web.context) == (dockerfile, context)
    assert report.needs_action == [a for a in report.needs_action if "port" in a]


@pytest.mark.parametrize(
    ("builder", "label"),
    [
        ("RAILPACK", "Railpack"),
        ("NIXPACKS", "Nixpacks"),
        ("HEROKU", "Heroku"),
        ("PAKETO", "Paketo"),
    ],
)
def test_buildpack_builders_need_a_dockerfile(builder: str, label: str) -> None:
    project, report = run(tree(svc("api", builder=builder)))
    assert project.service["web"].dockerfile == "Dockerfile"
    assert any("Write a Dockerfile" in a and label in a for a in report.needs_action)


def test_image_service_needs_a_dockerfile() -> None:
    _, report = run(tree(svc("api", builder="NIXPACKS", image="ghcr.io/acme/app:2")))
    assert any("ghcr.io/acme/app:2" in a and "Dockerfile" in a for a in report.needs_action)


def test_unknown_builder_asks_to_check() -> None:
    _, report = run(tree(svc("api", builder=None)))
    assert any(a.startswith("Check the Dockerfile") for a in report.needs_action)


@pytest.mark.parametrize("path", ["../Dockerfile", "a/../../b", "C:\\x\\Dockerfile"])
def test_unusable_dockerfile_path_falls_back_and_asks(path: str, tmp_path: Path) -> None:
    project, report = run(tree(svc("api", dockerfile_path=path)))
    assert project.service["web"].dockerfile == "Dockerfile"
    assert any("cannot be used as a relative path" in a for a in report.needs_action)
    written_ok(project, tmp_path)


def test_unusable_root_directory_is_dropped_and_reported(tmp_path: Path) -> None:
    project, report = run(tree(svc("api", root_directory="../outside", dockerfile_path="D")))
    assert (project.service["web"].dockerfile, project.service["web"].context) == ("D", ".")
    assert any("root directory" in a for a in report.needs_action)
    written_ok(project, tmp_path)


def test_start_command_is_flagged_without_its_text() -> None:
    _, report = run(tree(svc("api", has_start_command=True)))
    assert any("start command" in a for a in report.needs_action)


# port and health check


def test_port_from_variable_and_is_not_a_secret() -> None:
    project, report = run(tree(svc("api", variables=variables(PORT="3000"))))
    assert project.service["web"].port == 3000
    assert project.service["web"].secrets == []
    assert not any("port" in a for a in report.needs_action)


@pytest.mark.parametrize("value", ["", "abc", "0", "70000", "-1", "80.5", " "])
def test_port_falls_back_to_8000_with_an_action(value: str) -> None:
    project, report = run(tree(svc("api", variables=variables(PORT=value))))
    assert project.service["web"].port == 8000
    assert any("service.web.port" in a and "8000" in a for a in report.needs_action)


def railway_domain(port: int | None, *, custom: bool = False) -> RailwayDomain:
    return RailwayDomain("x.up.railway.app", custom=custom, target_port=port)


def test_port_variable_wins_over_the_domain_target_port() -> None:
    api = svc("api", variables=variables(PORT="3000"), domains=(railway_domain(9000),))
    project, report = run(tree(api))
    assert project.service["web"].port == 3000
    assert any("3000 comes from the PORT variable" in n for n in report.notes)
    assert not any("service.web.port" in a for a in report.needs_action)


@pytest.mark.parametrize("variable", [{}, {"PORT": "abc"}, {"PORT": ""}])
def test_domain_target_port_is_the_second_source(variable: dict[str, str]) -> None:
    api = svc("api", variables=variables(**variable), domains=(railway_domain(9000),))
    project, report = run(tree(api))
    assert project.service["web"].port == 9000
    assert any(
        "9000 comes from the target port of the Railway domain x.up.railway.app" in n
        for n in report.notes
    )
    assert not any("service.web.port" in a for a in report.needs_action)


def test_the_first_domain_with_a_target_port_is_used() -> None:
    domains = (railway_domain(None), railway_domain(7000), railway_domain(7001))
    project, _ = run(tree(svc("api", domains=domains)))
    assert project.service["web"].port == 7000


@pytest.mark.parametrize("port", [None, 0, 65536, -5])
def test_no_usable_target_port_falls_back_with_an_action(port: int | None) -> None:
    project, report = run(tree(svc("api", domains=(railway_domain(port),))))
    assert project.service["web"].port == 8000
    assert any("service.web.port" in a and "8000" in a for a in report.needs_action)
    assert not any("comes from" in n for n in report.notes)


def test_a_custom_domain_target_port_is_not_used() -> None:
    api = svc("api", domains=(railway_domain(9000, custom=True),))
    project, _ = run(tree(api))
    assert project.service["web"].port == 8000


def test_missing_port_variable_asks() -> None:
    project, report = run(tree(svc("api")))
    assert project.service["web"].port == 8000
    assert any("service.web.port" in a for a in report.needs_action)


def test_health_check_default_has_a_note() -> None:
    project, report = run(tree(svc("api")))
    assert project.service["web"].health_check_path == "/"
    assert any("no health check path" in n for n in report.notes)


def test_health_check_without_leading_slash_is_replaced() -> None:
    project, report = run(tree(svc("api", healthcheck_path="health")))
    assert project.service["web"].health_check_path == "/"
    assert any("'health'" in n for n in report.notes)


# replicas


@pytest.mark.parametrize(
    ("replicas", "low", "high"),
    [(None, 1, 2), (0, 1, 2), (1, 1, 2), (2, 2, 2), (5, 5, 5), (20, 20, 20), (25, 20, 20)],
)
def test_replicas(replicas: int | None, low: int, high: int, tmp_path: Path) -> None:
    project, report = run(tree(svc("api", replicas=replicas)))
    web = project.service["web"]
    assert (web.min_instances, web.max_instances) == (low, high)
    assert any("Railway sizes do not map" in n for n in report.notes)
    written_ok(project, tmp_path)


def test_zero_replicas_is_noted() -> None:
    _, report = run(tree(svc("api", replicas=0)))
    assert any("0 replicas" in n for n in report.notes)


# variables


def test_variable_classes() -> None:
    api = svc(
        "api",
        variables=variables(
            RAILWAY_ENVIRONMENT="a",
            RAILWAY_PUBLIC_DOMAIN="b",
            PORT="80",
            SHARED_REF="${{shared.KEY}}",
            SELF_REF="${{OTHER}}",
            OTHER="c",
            lower_case="d",
            **{"has.dot": "e"},
        ),
    )
    project, report = run(tree(api))
    web = project.service["web"]
    assert web.secrets == ["OTHER", "SELF_REF", "SHARED_REF"]
    assert web.env == {}
    reasons = not_imported(report)
    assert "valid secret name" in reasons["variable lower_case"]
    assert "valid secret name" in reasons["variable has.dot"]
    assert any("Dropped 2 variable(s)" in n for n in report.notes)


def test_plain_variable_is_copied_with_its_value() -> None:
    api = svc("api", variables=variables(MODE="fast mode", KEY="x"))
    project, report = run(tree(api), plain=frozenset({"MODE"}))
    assert project.service["web"].env == {"MODE": "fast mode"}
    assert project.service["web"].secrets == ["KEY"]
    assert any(i.startswith("env MODE") for i in report.imported)


def test_plain_for_a_missing_variable_is_noted() -> None:
    _, report = run(tree(svc("api", variables=variables(A="1"))), plain=frozenset({"NOPE"}))
    assert any("--plain NOPE" in n for n in report.notes)


def test_plain_does_not_copy_port_or_railway_variables() -> None:
    api = svc("api", variables=variables(PORT="80", RAILWAY_X="1"))
    project, report = run(tree(api), plain=frozenset({"PORT", "RAILWAY_X"}))
    assert project.service["web"].env == {}
    assert any("--plain PORT" in n for n in report.notes)
    assert any("--plain RAILWAY_X" in n for n in report.notes)


def test_plain_with_an_invalid_name_is_not_imported() -> None:
    api = svc("api", variables=variables(bad_name="v"))
    project, report = run(tree(api), plain=frozenset({"bad_name"}))
    assert project.service["web"].env == {}
    assert "valid secret name" in not_imported(report)["variable bad_name"]


# the database reference


@pytest.mark.parametrize(
    ("vars_", "env_var"),
    [
        ({"DATABASE_URL": "${{Postgres.DATABASE_URL}}"}, "DATABASE_URL"),
        ({"DB_URL": "${{Postgres.DATABASE_URL}}"}, "DB_URL"),
        ({"DATABASE_URL": "${{ Postgres.DATABASE_PUBLIC_URL }}"}, "DATABASE_URL"),
        (
            {"A_URL": "${{Postgres.DATABASE_PUBLIC_URL}}", "B_URL": "${{Postgres.DATABASE_URL}}"},
            "B_URL",
        ),
        ({"PGHOST": "${{Postgres.PGHOST}}"}, "DATABASE_URL"),
        ({}, "DATABASE_URL"),
    ],
)
def test_database_env_var(vars_: dict[str, str], env_var: str, tmp_path: Path) -> None:
    project, report = run(tree(svc("api", variables=variables(**vars_)), postgres()))
    assert project.database["main"].env_var == env_var
    assert env_var not in project.service["web"].secrets
    assert env_var not in project.service["web"].env
    written_ok(project, tmp_path)


def test_other_database_references_are_reported_not_secrets() -> None:
    api = svc(
        "api",
        variables=variables(
            DATABASE_URL="${{Postgres.DATABASE_URL}}",
            PGHOST="${{Postgres.PGHOST}}",
            DATABASE_PUBLIC_URL="${{Postgres.DATABASE_PUBLIC_URL}}",
        ),
    )
    project, report = run(tree(api, postgres()))
    assert project.service["web"].secrets == []
    reasons = not_imported(report)
    assert "one connection string, as DATABASE_URL" in reasons["variable PGHOST"]
    assert "variable DATABASE_PUBLIC_URL" in reasons


def test_literal_variable_with_the_database_name_is_not_a_secret(tmp_path: Path) -> None:
    api = svc("api", variables=variables(DATABASE_URL="postgres://elsewhere"))
    project, report = run(tree(api, postgres()))
    assert project.service["web"].secrets == []
    assert "injects the database connection string" in not_imported(report)["variable DATABASE_URL"]
    written_ok(project, tmp_path)


def test_database_url_variable_is_a_normal_secret_without_a_database() -> None:
    project, _ = run(tree(svc("api", variables=variables(DATABASE_URL="postgres://elsewhere"))))
    assert project.service["web"].secrets == ["DATABASE_URL"]
    assert project.database == {}


def test_reference_to_a_service_that_does_not_exist_stays_a_secret() -> None:
    api = svc("api", variables=variables(X="${{Ghost.URL}}"))
    project, _ = run(tree(api))
    assert project.service["web"].secrets == ["X"]


def test_postgres_referenced_by_the_service_wins_over_alphabetical() -> None:
    api = svc("api", variables=variables(DATABASE_URL="${{Zeta.DATABASE_URL}}"))
    project, report = run(tree(api, postgres("Alpha"), postgres("Zeta", "postgres:15.4-alpine")))
    assert project.database["main"].version == "15.4"
    assert "service Alpha" in not_imported(report)


# postgres detection and version


@pytest.mark.parametrize(
    ("image", "version"),
    [
        ("ghcr.io/railwayapp-templates/postgres-ssl:16", "16"),
        ("postgres:17.2-bookworm", "17.2"),
        ("postgres:16.4.1", "16.4"),
        ("postgres:15-alpine", "15"),
        ("registry.example.test:5000/postgres:14", "14"),
        ("postgres@sha256:" + "0" * 64, "16"),
        ("postgres:latest", "16"),
        ("postgres", "16"),
    ],
)
def test_postgres_version_from_the_image_tag(image: str, version: str) -> None:
    project, report = run(tree(svc("api"), postgres(image=image)))
    assert project.database["main"].version == version
    assert any("detected from its image" in i for i in report.imported)
    assert any("version" in n for n in report.notes) == (version == "16" and ":16" not in image)


def test_postgres_detected_by_name_when_it_has_no_source() -> None:
    bare = RailwayService(id="pg", name="my-postgres")
    project, report = run(tree(svc("api"), bare))
    assert "main" in project.database
    assert any("its name, because it has no source" in i for i in report.imported)


def test_a_service_from_a_repo_is_not_a_database_even_if_named_postgres() -> None:
    app = svc("postgres-admin", repo="acme/pgadmin")
    assert classify(app, True).kind == "web"


# classification


@pytest.mark.parametrize(
    ("image", "kind"),
    [
        ("redis:7", "redis"),
        ("bitnami/redis:7.2", "redis"),
        ("valkey/valkey:8", "redis"),
        ("mysql:8", "database"),
        ("mongo:7", "database"),
        ("clickhouse/clickhouse-server:24", "database"),
        ("pgvector/pgvector:pg16", "database"),
        ("postgres:16", "postgres"),
        ("ghcr.io/acme/app:1", "web"),
    ],
)
def test_classify_by_image(image: str, kind: str) -> None:
    assert classify(svc("thing", image=image), True).kind == kind


def test_classify_worker_and_cron() -> None:
    assert classify(svc("w", domains=()), True).kind == "worker"
    assert classify(svc("w", domains=()), False).kind == "web"
    assert classify(svc("c", cron_schedule="* * * * *"), True).kind == "cron"
    assert classify(svc("c", cron_schedule="* * * * *", domains=()), True).kind == "cron"


# everything that is not imported is reported with a reason


def test_not_imported_cases_are_reported_with_reasons() -> None:
    api = svc(
        "api",
        region="us-west2",
        domains=(
            RailwayDomain("api.up.railway.app", custom=False),
            RailwayDomain("shop.example.test", custom=True),
        ),
        variables=variables(
            REDIS_URL="${{Redis.REDIS_URL}}",
            WORKER_URL="${{queue-worker.URL}}",
            DATABASE_URL="${{Postgres.DATABASE_URL}}",
        ),
    )
    rp = tree(
        api,
        postgres(),
        svc("Redis", image="redis:7", domains=()),
        svc("Mongo", image="mongo:7", domains=()),
        postgres("Postgres2"),
        svc("queue-worker", domains=()),
        svc("nightly", cron_schedule="0 3 * * *", domains=()),
        svc("admin"),
        volumes=(
            volume("uploads", api, "/uploads"),
            volume("pgdata", postgres(), "/var/lib/postgresql/data"),
            volume("cache", None),
        ),
    )
    _, report = run(rp, service="api")
    reasons = not_imported(report)
    assert "Redis is not supported" in reasons["service Redis"]
    assert "mongo is not supported" in reasons["service Mongo"]
    assert "only one database" in reasons["service Postgres2"]
    assert "workers are not supported" in reasons["service queue-worker"]
    assert "cron jobs are not supported" in reasons["service nightly"]
    assert "0 3 * * *" in reasons["service nightly"]
    assert "additional web services" in reasons["service admin"]
    assert "custom domains are not supported" in reasons["custom domain shop.example.test"]
    assert "references between services" in reasons["variable REDIS_URL"]
    assert "Redis" in reasons["variable REDIS_URL"]
    assert "queue-worker" in reasons["variable WORKER_URL"]
    assert "not AWS regions" in reasons["region"] and "us-west2" in reasons["region"]
    assert "volumes are not supported" in reasons["volume uploads"]
    assert "/uploads on api" in reasons["volume uploads"]
    assert "on no service" in reasons["volume cache"]
    assert "volume pgdata" not in reasons  # the database volume is part of the database


def test_region_is_always_reported() -> None:
    _, report = run(tree(svc("api")), region="eu-central-1")
    assert "using eu-central-1" in not_imported(report)["region"]


def test_imported_database_service_is_not_also_not_imported() -> None:
    _, report = run(tree(svc("api"), postgres()))
    assert "service Postgres" not in not_imported(report)


# choosing the service


def test_two_web_services_need_a_choice() -> None:
    with pytest.raises(CommandError) as exc:
        run(tree(svc("api"), svc("admin")))
    assert exc.value.code == "invalid_usage"
    assert exc.value.exit_code == 2
    assert [d["message"] for d in exc.value.details] == ["service: api", "service: admin"]


def test_service_option_picks_one_and_reports_the_other() -> None:
    project, report = run(
        tree(svc("api"), svc("admin", variables=variables(K="1"))), service="admin"
    )
    assert project.service["web"].secrets == ["K"]
    assert "additional web services" in not_imported(report)["service api"]


def test_service_option_is_case_insensitive() -> None:
    project, _ = run(tree(svc("api", variables=variables(K="1")), svc("admin")), service="API")
    assert project.service["web"].secrets == ["K"]


def test_unknown_service_lists_the_names_that_exist() -> None:
    with pytest.raises(CommandError) as exc:
        run(tree(svc("api"), postgres()), service="nope")
    assert exc.value.code == "railway_not_found"
    assert exc.value.exit_code == 3
    assert [d["message"] for d in exc.value.details] == ["service: api", "service: Postgres"]


@pytest.mark.parametrize(
    ("other", "word"),
    [
        (lambda: postgres(), "database"),
        (lambda: svc("w", domains=()), "worker"),
        (lambda: svc("c", cron_schedule="* * * * *"), "cron"),
    ],
)
def test_service_option_naming_something_that_is_not_web(other: object, word: str) -> None:
    bad = other()  # type: ignore[operator]
    with pytest.raises(CommandError) as exc:
        run(tree(svc("api"), bad), service=bad.name)
    assert exc.value.code == "invalid_usage"
    assert word in exc.value.message


def test_no_web_service_explains_each_service() -> None:
    with pytest.raises(CommandError) as exc:
        run(tree(postgres(), svc("w", domains=()), svc("c", cron_schedule="* * * * *")))
    assert exc.value.code == "invalid_usage"
    messages = [d["message"] for d in exc.value.details]
    assert messages == [
        "Postgres: it is a database",
        "w: it has no public domain, so it is a worker",
        "c: it is a cron job",
    ]


# names, region, awkward input


@pytest.mark.parametrize(
    ("raw", "derived"),
    [
        ("Shop App", "shop-app"),
        ("My_Cool.Project!", "my-cool-project"),
        ("a", "myapp"),
        ("", "myapp"),
    ],
)
def test_project_name_is_derived_and_noted(raw: str, derived: str, tmp_path: Path) -> None:
    project, report = run(tree(svc("api"), name=raw))
    assert project.name == derived
    assert any(f"using {derived!r}" in n for n in report.notes)
    written_ok(project, tmp_path)


def test_a_valid_project_name_is_kept_without_a_note() -> None:
    project, report = run(tree(svc("api"), name="good-name"))
    assert project.name == "good-name"
    assert not any("not a valid ownyard name" in n for n in report.notes)


def test_name_option_wins() -> None:
    project, report = run(tree(svc("api"), name="Shop App"), name="mine")
    assert project.name == "mine"
    assert report.secret_commands == []


@pytest.mark.parametrize(
    ("opts", "text"),
    [
        ({"name": "Bad Name"}, "--name"),
        ({"region": "mars"}, "--region"),
        ({"name": "ab"}, "--name"),
    ],
)
def test_bad_options_are_usage_errors(opts: dict[str, str], text: str) -> None:
    with pytest.raises(CommandError) as exc:
        run(tree(svc("api")), **opts)
    assert exc.value.code == "invalid_usage"
    assert exc.value.exit_code == 2
    assert any(text in d["message"] for d in exc.value.details)


def test_the_secret_command_uses_the_derived_name() -> None:
    api = svc("api", variables=variables(K="1"))
    _, report = run(tree(api, name="Shop App"))
    assert "--name ownyard/shop-app/K " in report.secret_commands[0]


def test_file_source_reports_what_a_config_file_cannot_say() -> None:
    rp = RailwayProject(
        source="file",
        name="proj-dir",
        environment=None,
        services=(svc("railway.json", domains=()),),
        domains_known=False,
        notes=("loader note",),
    )
    project, report = run(rp, plain=frozenset({"X"}))
    assert report.imported[0] == "service web (from railway.json)"
    reasons = not_imported(report)
    assert "no variables" in reasons["variables"]
    assert "databases" in reasons
    assert "loader note" in report.notes
    assert any("--plain was ignored" in n for n in report.notes)
    assert project.database == {}


@pytest.mark.parametrize(
    "rp",
    [
        tree(svc("api", variables=variables(**{"lower": "1", "OK": "2", "PORT": "x"}))),
        tree(svc("api", variables=variables(DATABASE_URL="postgres://x")), postgres()),
        tree(svc("api", replicas=0, healthcheck_path="no-slash", dockerfile_path="..")),
        tree(svc("api"), name="!!!"),
        tree(svc("api", root_directory="/", dockerfile_path="x/Dockerfile")),
    ],
)
def test_awkward_input_still_gives_a_valid_file(rp: RailwayProject, tmp_path: Path) -> None:
    project, _ = run(rp)
    written_ok(project, tmp_path)
