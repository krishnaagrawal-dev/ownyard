from __future__ import annotations

import json
import secrets
import ssl
import urllib.error
from typing import Any

import pytest

from ownyard.importers import railway_api as api
from ownyard.importers.model import RailwayProject
from ownyard.importers.railway_api import load_api, make_poster
from ownyard.importers.railway_map import MapOptions, map_project
from ownyard.output import CommandError
from railway_fakes import FakeRailway, Opener, http_error, load_fixture


def load(fake: FakeRailway, **kw: Any) -> RailwayProject:
    args: dict[str, Any] = {
        "kind": "account",
        "project_id": "proj-1",
        "environment": "production",
        "service": None,
    }
    args.update(kw)
    return load_api(fake, **args)


def by_name(rp: RailwayProject) -> dict[str, Any]:
    return {s.name: s for s in rp.services}


# loading a project


def test_loads_the_full_project() -> None:
    data, markers = load_fixture("project_full.json")
    fake = FakeRailway(data)
    rp = load(fake)
    assert (rp.source, rp.name, rp.environment, rp.domains_known) == (
        "api",
        "Shop App",
        "production",
        True,
    )
    services = by_name(rp)
    assert set(services) == {"api", "Postgres", "Redis", "queue-worker", "nightly", "admin"}
    a = services["api"]
    assert (a.builder, a.dockerfile_path, a.root_directory) == (
        "RAILPACK",
        "docker/Dockerfile.prod",
        "/services/api",
    )
    assert (a.healthcheck_path, a.region, a.repo, a.image) == (
        "/healthz",
        "us-west2",
        "acme/shop",
        None,
    )
    assert a.has_start_command is True
    assert [(d.domain, d.custom) for d in a.domains] == [
        ("api-production.up.railway.app", False),
        ("shop.example.test", True),
    ]
    assert services["Postgres"].image == "ghcr.io/railwayapp-templates/postgres-ssl:17"
    assert services["nightly"].cron_schedule == "0 3 * * *"
    assert [(v.name, v.mount_path, v.service_id) for v in rp.volumes] == [
        ("postgres-volume", "/var/lib/postgresql/data", "svc-pg"),
        ("uploads", "/uploads", "svc-api"),
    ]
    assert markers["ALPHA_VAR"] in {v.value for v in a.variables}


def test_domain_target_ports_are_loaded() -> None:
    data, _ = load_fixture("project_full.json")
    services = by_name(load(FakeRailway(data)))
    assert [(d.custom, d.target_port) for d in services["api"].domains] == [
        (False, 8081),
        (True, None),
    ]
    assert services["admin"].domains[0].target_port is None
    minimal, _ = load_fixture("project_minimal.json")
    web = load(FakeRailway(minimal), project_id="proj-2").services[0]
    assert web.domains[0].target_port == 5000
    project, report = map_project(load(FakeRailway(minimal), project_id="proj-2"), MapOptions())
    assert project.service["web"].port == 5000
    assert any("target port of the Railway domain" in n for n in report.notes)


def test_replicas_come_from_the_environment_config() -> None:
    data, _ = load_fixture("project_full.json")
    services = by_name(load(FakeRailway(data)))
    assert services["api"].replicas == 3
    assert services["admin"].replicas == 3  # 1 + 2 over two regions
    assert services["Postgres"].replicas is None


def test_unreadable_config_gives_unknown_replicas_not_an_error() -> None:
    data, _ = load_fixture("project_full.json")
    for answer in (
        {"errors": [{"message": "Not Authorized"}], "data": None},
        {"data": {"environment": {"config": "not an object"}}},
        {"data": {"environment": {"config": {"services": {"svc-api": {"deploy": "x"}}}}}},
    ):
        fake = FakeRailway(data)
        fake.answers["config"] = answer
        assert by_name(load(fake))["api"].replicas is None


def test_the_config_is_asked_without_decrypting_variables() -> None:
    assert "decryptVariables: false" in api.Q_CONFIG


def test_variables_are_read_only_for_web_candidates() -> None:
    data, _ = load_fixture("project_full.json")
    fake = FakeRailway(data)
    load(fake)
    asked = sorted(v["s"] for kind, v in fake.calls if kind == "variables")
    assert asked == ["svc-admin", "svc-api"]  # not the database, Redis, worker or cron job


def test_variables_are_read_only_for_the_wanted_service() -> None:
    data, _ = load_fixture("project_full.json")
    fake = FakeRailway(data)
    rp = load(fake, service="API")
    assert [v["s"] for kind, v in fake.calls if kind == "variables"] == ["svc-api"]
    assert by_name(rp)["admin"].variables == ()


def test_variables_are_asked_unrendered() -> None:
    assert "unrendered: true" in api.Q_VARIABLES


def test_pagination_follows_every_page() -> None:
    data, _ = load_fixture("project_full.json")
    fake = FakeRailway(data, page_size=1)
    rp = load(fake)
    assert len(rp.services) == 6
    assert len(rp.volumes) == 2
    assert fake.kinds().count("instances") == 6
    assert fake.kinds().count("volumes") == 2


def test_environment_is_matched_ignoring_case() -> None:
    data, _ = load_fixture("project_full.json")
    rp = load(FakeRailway(data), environment="Staging")
    assert rp.environment == "staging"


def test_unknown_environment_lists_the_ones_that_exist() -> None:
    data, _ = load_fixture("project_full.json")
    with pytest.raises(CommandError) as exc:
        load(FakeRailway(data), environment="qa")
    assert exc.value.code == "railway_not_found"
    assert exc.value.exit_code == 3
    assert [d["message"] for d in exc.value.details] == [
        "environment: production",
        "environment: staging",
    ]


def test_a_project_token_finds_the_project_itself() -> None:
    data, _ = load_fixture("project_full.json")
    fake = FakeRailway(data)
    load(fake, kind="project", project_id=None)
    assert fake.kinds()[0] == "token"
    assert fake.calls[1][1]["id"] == "proj-1"


def test_an_account_token_needs_a_project() -> None:
    data, _ = load_fixture("project_full.json")
    fake = FakeRailway(data)
    with pytest.raises(CommandError) as exc:
        load(fake, kind="account", project_id=None)
    assert (exc.value.code, exc.value.exit_code) == ("invalid_usage", 2)
    assert fake.calls == []


def test_a_service_with_no_source_and_no_domains_loads() -> None:
    data, _ = load_fixture("project_minimal.json")
    rp = load(FakeRailway(data), project_id="proj-2")
    web = rp.services[0]
    assert (web.image, web.repo, web.replicas) == (None, None, None)
    assert len(web.domains) == 1


def test_loaded_fixture_maps_end_to_end() -> None:
    data, markers = load_fixture("project_full.json")
    rp = load(FakeRailway(data), service="api")
    project, report = map_project(rp, MapOptions(plain=frozenset({"LOG_LEVEL"}), service="api"))
    web = project.service["web"]
    assert web.port == 8080
    assert web.dockerfile == "services/api/docker/Dockerfile.prod"
    assert web.context == "services/api"
    assert (web.min_instances, web.max_instances) == (3, 3)
    assert web.env == {"LOG_LEVEL": markers["LOG_LEVEL"]}
    assert web.secrets == ["ALPHA_VAR", "BETA_VAR", "FEATURE_X"]
    assert project.database["main"].version == "17"
    assert project.database["main"].env_var == "DATABASE_URL"
    assert project.name == "shop-app"
    why = {n.what: n.why for n in report.not_imported}
    for what in (
        "service Redis",
        "service queue-worker",
        "service nightly",
        "service admin",
        "volume uploads",
        "custom domain shop.example.test",
        "variable REDIS_URL",
        "variable PGHOST",
        "variable my.odd-name",
        "region",
    ):
        assert what in why, what
    assert "volume postgres-volume" not in why


# errors from the API


def failing(kind: str, message: str) -> FakeRailway:
    data, _ = load_fixture("project_full.json")
    fake = FakeRailway(data)
    fake.answers[kind] = {"errors": [{"message": message}], "data": None}
    return fake


@pytest.mark.parametrize(
    "message", ["Not Authorized", "Unauthorized", "invalid token", "Forbidden"]
)
def test_authorization_answers_are_auth_failed(message: str) -> None:
    with pytest.raises(CommandError) as exc:
        load(failing("project", message), token_var="RAILWAY_API_TOKEN")
    assert exc.value.code == "railway_auth_failed"
    assert exc.value.exit_code == 3
    assert "RAILWAY_API_TOKEN" in exc.value.message


def test_project_not_found() -> None:
    with pytest.raises(CommandError) as exc:
        load(failing("project", "Project not found"))
    assert (exc.value.code, exc.value.exit_code) == ("railway_not_found", 3)
    assert "project" in exc.value.message


def test_project_token_not_found_means_the_token_is_not_a_project_token() -> None:
    with pytest.raises(CommandError) as exc:
        load(failing("token", "Project Token not found"), kind="project", project_id=None)
    assert exc.value.code == "railway_auth_failed"


@pytest.mark.parametrize("kind", ["instances", "volumes", "variables"])
def test_not_authorized_on_later_queries_is_auth_failed(kind: str) -> None:
    with pytest.raises(CommandError) as exc:
        load(failing(kind, "Not Authorized"))
    assert exc.value.code == "railway_auth_failed"


def test_other_graphql_errors_are_api_errors() -> None:
    fake = failing("instances", "Problem processing request")
    with pytest.raises(CommandError) as exc:
        load(fake)
    assert (exc.value.code, exc.value.exit_code) == ("railway_api_error", 3)
    assert exc.value.details == [{"message": "Problem processing request"}]


def test_a_long_error_message_is_cut() -> None:
    with pytest.raises(CommandError) as exc:
        load(failing("instances", "x" * 1000))
    assert len(exc.value.details[0]["message"]) == 200


@pytest.mark.parametrize(
    ("kind", "answer"),
    [
        ("project", {"data": None}),
        ("project", {"data": {"project": {"id": "p"}}}),
        ("project", {"data": {"project": {"id": "p", "name": "n", "environments": {}}}}),
        ("instances", {"data": {"environment": {"serviceInstances": {"edges": [{}]}}}}),
        (
            "instances",
            {
                "data": {
                    "environment": {
                        "serviceInstances": {
                            "edges": [{"node": "oops"}],
                            "pageInfo": {"hasNextPage": False},
                        }
                    }
                }
            },
        ),
        ("variables", {"data": {"variables": ["not", "a", "map"]}}),
    ],
)
def test_unexpected_shapes_are_api_errors(kind: str, answer: dict[str, Any]) -> None:
    data, _ = load_fixture("project_full.json")
    fake = FakeRailway(data)
    fake.answers[kind] = answer
    with pytest.raises(CommandError) as exc:
        load(fake)
    assert (exc.value.code, exc.value.exit_code) == ("railway_api_error", 3)


def test_endless_pages_stop() -> None:
    data, _ = load_fixture("project_full.json")
    fake = FakeRailway(data)
    fake.answers["instances"] = {
        "data": {
            "environment": {
                "serviceInstances": {
                    "edges": [],
                    "pageInfo": {"hasNextPage": True, "endCursor": "again"},
                }
            }
        }
    }
    with pytest.raises(CommandError) as exc:
        load(fake)
    assert exc.value.code == "railway_api_error"
    assert fake.kinds().count("instances") == api.MAX_PAGES


# the real network function, with an injected opener


def test_project_token_header() -> None:
    token = f"t{secrets.token_hex(8)}"
    opener = Opener(b'{"data": {}}')
    make_poster(token, "project", opener=opener)("query { x }", {"a": 1})
    request = opener.requests[0]
    assert request.get_header("Project-access-token") == token
    assert request.get_header("Authorization") is None
    assert request.full_url == api.API_URL
    assert request.get_method() == "POST"
    assert json.loads(request.data) == {"query": "query { x }", "variables": {"a": 1}}
    assert request.get_header("User-agent") == "ownyard"


def test_account_token_header() -> None:
    token = f"t{secrets.token_hex(8)}"
    opener = Opener(b'{"data": {}}')
    make_poster(token, "account", opener=opener)("query { x }", {})
    request = opener.requests[0]
    assert request.get_header("Authorization") == f"Bearer {token}"
    assert request.get_header("Project-access-token") is None


def test_a_timeout_is_set() -> None:
    opener = Opener(b'{"data": {}}')
    make_poster("tok", "account", opener=opener, timeout=7)("q", {})
    assert opener.timeouts == [7]
    assert api.TIMEOUT_SECONDS > 0


def test_answer_is_returned_parsed() -> None:
    opener = Opener(b'{"data": {"a": 1}}')
    assert make_poster("tok", "account", opener=opener)("q", {}) == {"data": {"a": 1}}


@pytest.mark.parametrize("code", [401, 403])
def test_http_auth_statuses(code: int) -> None:
    poster = make_poster(
        "tok", "project", token_var="RAILWAY_TOKEN", opener=Opener(http_error(code))
    )
    with pytest.raises(CommandError) as exc:
        poster("q", {})
    assert (exc.value.code, exc.value.exit_code) == ("railway_auth_failed", 3)
    assert "RAILWAY_TOKEN" in exc.value.message


@pytest.mark.parametrize("code", [429, 500, 502, 301])
def test_other_http_statuses_are_api_errors(code: int) -> None:
    poster = make_poster("tok", "account", opener=Opener(http_error(code, b"<html>")))
    with pytest.raises(CommandError) as exc:
        poster("q", {})
    assert (exc.value.code, exc.value.exit_code) == ("railway_api_error", 3)
    assert str(code) in exc.value.message


def test_a_rejected_query_returns_its_graphql_errors() -> None:
    body = b'{"errors": [{"message": "Cannot query field"}]}'
    answer = make_poster("tok", "account", opener=Opener(http_error(400, body)))("q", {})
    assert answer["errors"][0]["message"] == "Cannot query field"


@pytest.mark.parametrize(
    "failure",
    [
        TimeoutError("timed out"),
        urllib.error.URLError("no route"),
        ConnectionResetError("reset"),
        OSError("boom"),
    ],
)
def test_network_failures_are_api_errors(failure: BaseException) -> None:
    poster = make_poster("tok", "account", opener=Opener(failure))
    with pytest.raises(CommandError) as exc:
        poster("q", {})
    assert (exc.value.code, exc.value.exit_code) == ("railway_api_error", 3)


def test_a_tls_verification_failure_points_at_ssl_cert_file() -> None:
    failure = urllib.error.URLError(ssl.SSLCertVerificationError("chain rejected"))
    poster = make_poster("tok", "account", opener=Opener(failure))
    with pytest.raises(CommandError) as exc:
        poster("q", {})
    assert exc.value.code == "railway_api_error"
    assert "chain rejected" in exc.value.message
    assert "SSL_CERT_FILE" in exc.value.details[0]["message"]


def test_timeout_message_names_the_limit() -> None:
    poster = make_poster("tok", "account", opener=Opener(TimeoutError()), timeout=12)
    with pytest.raises(CommandError) as exc:
        poster("q", {})
    assert "12 seconds" in exc.value.message


@pytest.mark.parametrize("body", [b"<html>", b"[1, 2]", b"", b'"text"'])
def test_answers_that_are_not_a_json_object(body: bytes) -> None:
    poster = make_poster("tok", "account", opener=Opener(body))
    with pytest.raises(CommandError) as exc:
        poster("q", {})
    assert exc.value.code == "railway_api_error"


def test_an_oversized_answer_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api, "MAX_BODY_BYTES", 10)
    poster = make_poster("tok", "account", opener=Opener(b'{"data": {"a": 12345}}'))
    with pytest.raises(CommandError) as exc:
        poster("q", {})
    assert "too large" in exc.value.message


def test_the_token_never_reaches_a_network_error() -> None:
    token = f"t{secrets.token_hex(8)}"
    failure = urllib.error.URLError(f"proxy said {token}")
    with pytest.raises(CommandError) as exc:
        make_poster(token, "account", opener=Opener(failure))("q", {})
    text = json.dumps([exc.value.message, exc.value.details])
    assert token not in text
    assert "[redacted]" in text


def test_redirects_are_not_followed() -> None:
    handler = api._NoRedirect()
    assert handler.redirect_request() is None
