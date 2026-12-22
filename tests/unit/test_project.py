import copy
import tomllib
from pathlib import Path
from typing import Any

import pytest
import tomli_w
from pydantic import ValidationError

from ownyard.project import (
    Project,
    ProjectError,
    default_name,
    dump_project,
    load_project,
    starter_toml,
    validate_file,
)

BASE: dict[str, Any] = {
    "name": "myapp",
    "region": "us-east-1",
    "service": {"web": {"port": 8000}},
}


KILL = object()


def build(**changes: Any) -> dict[str, Any]:
    """BASE with dotted-path overrides; a value of KILL removes the key."""
    data = copy.deepcopy(BASE)
    for dotted, value in changes.items():
        keys = dotted.split("__")
        node = data
        for key in keys[:-1]:
            node = node.setdefault(key, {})
        if value is KILL:
            node.pop(keys[-1], None)
        else:
            node[keys[-1]] = value
    return data


def problems(tmp_path: Path, data: dict[str, Any]) -> dict[str, str]:
    path = tmp_path / "ownyard.toml"
    path.write_text(tomli_w.dumps(data), encoding="utf-8")
    return {p.path: p.message for p in validate_file(path)}


def test_minimal_file_is_valid_and_gets_defaults(tmp_path: Path) -> None:
    path = tmp_path / "ownyard.toml"
    path.write_text(tomli_w.dumps(BASE), encoding="utf-8")
    project = load_project(path)
    web = project.service["web"]
    assert (web.cpu, web.memory, web.min_instances, web.max_instances) == (256, 512, 1, 2)
    assert web.health_check_path == "/health"
    assert project.database == {}
    assert project.budget is None


def test_starter_toml_passes_validation(tmp_path: Path) -> None:
    path = tmp_path / "ownyard.toml"
    path.write_text(starter_toml("demo-app"), encoding="utf-8")
    assert validate_file(path) == []
    project = load_project(path)
    assert project.name == "demo-app"
    assert "main" in project.database


def test_starter_toml_rejects_a_bad_name() -> None:
    with pytest.raises(ProjectError) as info:
        starter_toml("Bad Name")
    assert info.value.problems[0].path == "name"


@pytest.mark.parametrize("name", ["abc", "my-app", "a1b", "a" * 24, "a-b-c"])
def test_name_accepts(tmp_path: Path, name: str) -> None:
    assert problems(tmp_path, build(name=name)) == {}


@pytest.mark.parametrize(
    "name", ["ab", "a" * 25, "Abc", "1abc", "abc-", "ab_c", "ab c", "", "-abc"]
)
def test_name_rejects(tmp_path: Path, name: str) -> None:
    assert list(problems(tmp_path, build(name=name))) == ["name"]


def test_name_and_region_are_required(tmp_path: Path) -> None:
    result = problems(tmp_path, build(name=KILL, region=KILL))
    assert result == {"name": "is required", "region": "is required"}


@pytest.mark.parametrize("region", ["us-east-1", "eu-central-2", "ap-southeast-2", "us-gov-west-1"])
def test_region_accepts(tmp_path: Path, region: str) -> None:
    assert problems(tmp_path, build(region=region)) == {}


@pytest.mark.parametrize("region", ["nowhere", "US-EAST-1", "us-east", "us_east_1", ""])
def test_region_rejects(tmp_path: Path, region: str) -> None:
    assert list(problems(tmp_path, build(region=region))) == ["region"]


@pytest.mark.parametrize(
    ("changes", "path"),
    [
        ({"extra": 1}, "extra"),
        ({"service__web__nope": 1}, "service.web.nope"),
        ({"budget": {"monthly_usd": 5, "alert_email": "a@b.co", "cap": 1}}, "budget.cap"),
        ({"database": {"main": {"colour": "red"}}}, "database.main.colour"),
    ],
)
def test_unknown_keys_are_rejected_with_their_path(
    tmp_path: Path, changes: dict[str, Any], path: str
) -> None:
    assert problems(tmp_path, build(**changes)) == {path: "unknown key"}


@pytest.mark.parametrize("port", [1, 80, 65535])
def test_port_accepts(tmp_path: Path, port: int) -> None:
    assert problems(tmp_path, build(service__web__port=port)) == {}


@pytest.mark.parametrize("port", [0, -1, 65536])
def test_port_rejects(tmp_path: Path, port: int) -> None:
    assert list(problems(tmp_path, build(service__web__port=port))) == ["service.web.port"]


def test_port_is_required_and_must_be_an_integer(tmp_path: Path) -> None:
    assert problems(tmp_path, build(service__web__port=KILL)) == {"service.web.port": "is required"}
    assert list(problems(tmp_path, build(service__web__port="8000"))) == ["service.web.port"]
    assert list(problems(tmp_path, build(service__web__port=True))) == ["service.web.port"]


def test_health_check_path_must_start_with_slash(tmp_path: Path) -> None:
    assert problems(tmp_path, build(service__web__health_check_path="/up")) == {}
    result = problems(tmp_path, build(service__web__health_check_path="up"))
    assert list(result) == ["service.web.health_check_path"]


@pytest.mark.parametrize(
    ("cpu", "memory"),
    [
        (256, 512),
        (256, 1024),
        (256, 2048),
        (512, 1024),
        (512, 4096),
        (1024, 2048),
        (1024, 8192),
        (2048, 4096),
        (2048, 8192),
        (4096, 8192),
    ],
)
def test_fargate_pairings_accept(tmp_path: Path, cpu: int, memory: int) -> None:
    assert problems(tmp_path, build(service__web__cpu=cpu, service__web__memory=memory)) == {}


@pytest.mark.parametrize(
    ("cpu", "memory"),
    [
        (256, 256),
        (256, 3072),
        (256, 4096),
        (512, 512),
        (512, 1536),
        (512, 5120),
        (1024, 1024),
        (1024, 9216),
        (2048, 2048),
        (2048, 12288),
        (2048, 16384),
        (2048, 17408),
        (4096, 4096),
        (4096, 9216),
        (4096, 16384),
        (4096, 30720),
        (4096, 31744),
    ],
)
def test_fargate_pairings_reject(tmp_path: Path, cpu: int, memory: int) -> None:
    result = problems(tmp_path, build(service__web__cpu=cpu, service__web__memory=memory))
    assert list(result) == ["service.web.memory"]
    assert f"cpu {cpu}" in result["service.web.memory"]


def test_pairing_error_lists_the_allowed_values(tmp_path: Path) -> None:
    result = problems(tmp_path, build(service__web__cpu=4096, service__web__memory=16384))
    assert result["service.web.memory"].endswith("use one of 8192")
    result = problems(tmp_path, build(service__web__cpu=2048, service__web__memory=16384))
    assert result["service.web.memory"].endswith("use one of 4096, 5120, 6144, 7168, 8192")


def test_default_memory_is_checked_against_a_larger_cpu(tmp_path: Path) -> None:
    result = problems(tmp_path, build(service__web__cpu=1024))
    assert list(result) == ["service.web.memory"]


def test_cpu_must_be_a_fargate_value(tmp_path: Path) -> None:
    assert list(problems(tmp_path, build(service__web__cpu=300))) == ["service.web.cpu"]


@pytest.mark.parametrize(("lo", "hi"), [(1, 1), (1, 20), (3, 3), (5, 20)])
def test_instance_bounds_accept(tmp_path: Path, lo: int, hi: int) -> None:
    changes = {"service__web__min_instances": lo, "service__web__max_instances": hi}
    assert problems(tmp_path, build(**changes)) == {}


@pytest.mark.parametrize(
    ("lo", "hi", "path"),
    [
        (0, 2, "service.web.min_instances"),
        (1, 21, "service.web.max_instances"),
        (3, 2, "service.web.max_instances"),
    ],
)
def test_instance_bounds_reject(tmp_path: Path, lo: int, hi: int, path: str) -> None:
    changes = {"service__web__min_instances": lo, "service__web__max_instances": hi}
    assert list(problems(tmp_path, build(**changes))) == [path]


def test_default_max_is_checked_against_min(tmp_path: Path) -> None:
    result = problems(tmp_path, build(service__web__min_instances=3))
    assert list(result) == ["service.web.max_instances"]


def test_env_keys(tmp_path: Path) -> None:
    ok = build(service__web__env={"LOG_LEVEL": "info", "_X1": "y"})
    assert problems(tmp_path, ok) == {}
    bad = build(service__web__env={"log": "x", "OK": "y", "1A": "z"})
    assert sorted(problems(tmp_path, bad)) == ["service.web.env.1A", "service.web.env.log"]


def test_env_values_must_be_strings(tmp_path: Path) -> None:
    result = problems(tmp_path, build(service__web__env={"PORT": 8000}))
    assert list(result) == ["service.web.env.PORT"]


def test_secret_names(tmp_path: Path) -> None:
    assert problems(tmp_path, build(service__web__secrets=["STRIPE_KEY", "B"])) == {}
    result = problems(tmp_path, build(service__web__secrets=["STRIPE_KEY", "stripe-key"]))
    assert list(result) == ["service.web.secrets.1"]


def test_secret_must_not_also_be_in_env(tmp_path: Path) -> None:
    changes = {"service__web__env": {"A": "1"}, "service__web__secrets": ["B", "A"]}
    result = problems(tmp_path, build(**changes))
    assert list(result) == ["service.web.secrets.1"]
    assert "env" in result["service.web.secrets.1"]
    assert (
        problems(tmp_path, build(service__web__env={"A": "1"}, service__web__secrets=["B"])) == {}
    )


def test_secret_must_not_equal_the_database_env_var(tmp_path: Path) -> None:
    data = build(database={"main": {}}, service__web__secrets=["DATABASE_URL"])
    assert list(problems(tmp_path, data)) == ["database.main.env_var"]
    custom = build(database={"main": {"env_var": "DB"}}, service__web__secrets=["DATABASE_URL"])
    assert problems(tmp_path, custom) == {}
    clash = build(database={"main": {"env_var": "DB"}}, service__web__secrets=["DB"])
    assert list(problems(tmp_path, clash)) == ["database.main.env_var"]


def test_database_env_var_must_be_a_variable_name(tmp_path: Path) -> None:
    result = problems(tmp_path, build(database={"main": {"env_var": "db-url"}}))
    assert list(result) == ["database.main.env_var"]


@pytest.mark.parametrize("gb", [20, 500, 1000])
def test_storage_accepts(tmp_path: Path, gb: int) -> None:
    assert problems(tmp_path, build(database={"main": {"storage_gb": gb}})) == {}


@pytest.mark.parametrize("gb", [0, 19, 1001])
def test_storage_rejects(tmp_path: Path, gb: int) -> None:
    result = problems(tmp_path, build(database={"main": {"storage_gb": gb}}))
    assert list(result) == ["database.main.storage_gb"]


def test_only_postgres_and_web_are_supported(tmp_path: Path) -> None:
    assert list(problems(tmp_path, build(database={"main": {"engine": "mysql"}}))) == [
        "database.main.engine"
    ]
    assert list(problems(tmp_path, build(service__web__type="worker"))) == ["service.web.type"]


def test_exactly_one_service(tmp_path: Path) -> None:
    assert list(problems(tmp_path, build(service__api={"port": 9000}))) == ["service"]
    assert problems(tmp_path, build(service=KILL)) == {"service": "is required"}
    assert list(problems(tmp_path, build(service={}))) == ["service"]


def test_at_most_one_database(tmp_path: Path) -> None:
    assert problems(tmp_path, build(database={"main": {}})) == {}
    assert list(problems(tmp_path, build(database={"a": {}, "b": {}}))) == ["database"]


def test_budget(tmp_path: Path) -> None:
    ok = {"monthly_usd": 60, "alert_email": "me@example.com"}
    assert problems(tmp_path, build(budget=ok)) == {}
    assert problems(tmp_path, build(budget={**ok, "monthly_usd": 0.5})) == {}
    assert list(problems(tmp_path, build(budget={**ok, "monthly_usd": 0}))) == [
        "budget.monthly_usd"
    ]
    assert list(problems(tmp_path, build(budget={**ok, "alert_email": "nope"}))) == [
        "budget.alert_email"
    ]
    assert sorted(problems(tmp_path, build(budget={}))) == [
        "budget.alert_email",
        "budget.monthly_usd",
    ]


def test_several_problems_are_reported_together(tmp_path: Path) -> None:
    data = build(
        name="Bad_Name",
        region="nowhere",
        bogus=1,
        service__web__port=70000,
        service__web__cpu=1024,
        service__web__health_check_path="health",
        service__web__min_instances=3,
        service__web__env={"lower": "x", "LOG": "1", "DATABASE_URL": "2"},
        service__web__secrets=["LOG", "STRIPE", "STRIPE"],
        service__web__dockerfile="../Dockerfile",
        database={"main": {"storage_gb": 5, "version": "latest"}},
    )
    assert sorted(problems(tmp_path, data)) == [
        "bogus",
        "database.main.env_var",
        "database.main.storage_gb",
        "database.main.version",
        "name",
        "region",
        "service.web.dockerfile",
        "service.web.env.lower",
        "service.web.health_check_path",
        "service.web.max_instances",
        "service.web.memory",
        "service.web.port",
        "service.web.secrets.0",
        "service.web.secrets.2",
    ]


def test_cross_checks_still_run_when_a_sibling_is_malformed(tmp_path: Path) -> None:
    # One bad env key must not hide the secret-vs-env and database-vs-env collisions.
    data = build(
        database={"main": {}},
        service__web__env={"lower": "x", "LOG": "1", "DATABASE_URL": "2"},
        service__web__secrets=["LOG"],
    )
    result = problems(tmp_path, data)
    assert sorted(result) == [
        "database.main.env_var",
        "service.web.env.lower",
        "service.web.secrets.0",
    ]
    assert "also set in service.web.env" in result["database.main.env_var"]


def test_cross_checks_still_run_when_the_database_itself_is_invalid(tmp_path: Path) -> None:
    data = build(database={"main": {"storage_gb": 1}}, service__web__secrets=["DATABASE_URL"])
    assert sorted(problems(tmp_path, data)) == ["database.main.env_var", "database.main.storage_gb"]


def test_counts_are_checked_even_when_a_service_is_invalid(tmp_path: Path) -> None:
    data = build(service__web__port=0, service__api={"port": 9000}, database={"a": {}, "b": {}})
    assert sorted(problems(tmp_path, data)) == ["database", "service", "service.web.port"]


def test_cross_checks_are_enforced_on_direct_construction() -> None:
    data = build(database={"main": {}}, service__web__secrets=["DATABASE_URL"])
    with pytest.raises(ValidationError):
        Project.model_validate(data)


@pytest.mark.parametrize("value", ["Dockerfile", "docker/Dockerfile", "./Dockerfile", "a/b.c"])
@pytest.mark.parametrize("field", ["dockerfile", "context"])
def test_paths_inside_the_project_accept(tmp_path: Path, field: str, value: str) -> None:
    assert problems(tmp_path, build(**{f"service__web__{field}": value})) == {}


@pytest.mark.parametrize(
    "value",
    ["/etc/passwd", "../x", "a/../b", "..", "a/..", "\\x", "C:\\x", "C:x", "a\\..\\b", ""],
)
@pytest.mark.parametrize("field", ["dockerfile", "context"])
def test_paths_outside_the_project_reject(tmp_path: Path, field: str, value: str) -> None:
    assert list(problems(tmp_path, build(**{f"service__web__{field}": value}))) == [
        f"service.web.{field}"
    ]


@pytest.mark.parametrize("key", ["web", "a", "my-app", "a" * 16, "a1", "a-1"])
def test_keys_accept(tmp_path: Path, key: str) -> None:
    assert problems(tmp_path, build(service={key: {"port": 80}}, database={key: {}})) == {}


@pytest.mark.parametrize("key", ["Web", "1a", "a_b", "my-app-", "-a", "a" * 17, "Main DB", "a.b"])
def test_keys_reject_for_services_and_databases(tmp_path: Path, key: str) -> None:
    svc = problems(tmp_path, build(service={key: {"port": 80}}))
    assert list(svc) == [f"service.{key}"]
    db = problems(tmp_path, build(database={key: {}}))
    assert list(db) == [f"database.{key}"]


def test_database_env_var_must_not_be_a_service_env_key(tmp_path: Path) -> None:
    clash = build(database={"main": {}}, service__web__env={"DATABASE_URL": "x"})
    assert list(problems(tmp_path, clash)) == ["database.main.env_var"]
    custom = build(database={"main": {"env_var": "DB"}}, service__web__env={"DATABASE_URL": "x"})
    assert problems(tmp_path, custom) == {}
    renamed = build(database={"main": {"env_var": "DB"}}, service__web__env={"DB": "x"})
    assert list(problems(tmp_path, renamed)) == ["database.main.env_var"]
    no_db = build(service__web__env={"DATABASE_URL": "x"})
    assert problems(tmp_path, no_db) == {}


def test_secret_names_are_unique(tmp_path: Path) -> None:
    assert problems(tmp_path, build(service__web__secrets=["A", "B"])) == {}
    second = problems(tmp_path, build(service__web__secrets=["A", "A"]))
    assert list(second) == ["service.web.secrets.1"]
    assert "duplicate" in second["service.web.secrets.1"]
    third = problems(tmp_path, build(service__web__secrets=["A", "B", "A"]))
    assert list(third) == ["service.web.secrets.2"]


@pytest.mark.parametrize("version", ["16", "16.4", "9", "0.1"])
def test_database_version_accepts(tmp_path: Path, version: str) -> None:
    assert problems(tmp_path, build(database={"main": {"version": version}})) == {}


@pytest.mark.parametrize("version", ["latest", "16.4.1", "v16", "", "16.", ".4"])
def test_database_version_rejects(tmp_path: Path, version: str) -> None:
    result = problems(tmp_path, build(database={"main": {"version": version}}))
    assert list(result) == ["database.main.version"]


@pytest.mark.parametrize("instance", ["db.t4g.micro", "db.m6g.large", "db.r6g.xlarge"])
def test_database_instance_accepts(tmp_path: Path, instance: str) -> None:
    assert problems(tmp_path, build(database={"main": {"instance": instance}})) == {}


@pytest.mark.parametrize("instance", ["t3.micro", "t4g.micro", "", "DB.t4g.micro"])
def test_database_instance_rejects(tmp_path: Path, instance: str) -> None:
    result = problems(tmp_path, build(database={"main": {"instance": instance}}))
    assert list(result) == ["database.main.instance"]


def test_missing_file(tmp_path: Path) -> None:
    missing = tmp_path / "nope.toml"
    assert [p.path for p in validate_file(missing)] == [""]
    with pytest.raises(ProjectError) as info:
        load_project(missing)
    assert info.value.code == "file_not_found"


def test_invalid_toml(tmp_path: Path) -> None:
    path = tmp_path / "ownyard.toml"
    path.write_text("name = \n", encoding="utf-8")
    (problem,) = validate_file(path)
    assert problem.path == ""
    assert problem.message.startswith("invalid TOML")
    with pytest.raises(ProjectError) as info:
        load_project(path)
    assert info.value.code == "invalid_project"


def test_load_project_raises_with_every_problem(tmp_path: Path) -> None:
    path = tmp_path / "ownyard.toml"
    path.write_text(tomli_w.dumps(build(name="X", region="y")), encoding="utf-8")
    with pytest.raises(ProjectError) as info:
        load_project(path)
    assert [p.path for p in info.value.problems] == ["name", "region"]
    assert str(info.value) == "2 problems found in the project file"


def test_dump_project_round_trips(tmp_path: Path) -> None:
    data = build(
        budget={"monthly_usd": 60, "alert_email": "me@example.com"},
        database={"main": {"storage_gb": 50}},
        service__web__env={"LOG_LEVEL": "info"},
        service__web__secrets=["STRIPE_KEY"],
        service__web__cpu=512,
        service__web__memory=2048,
    )
    original = Project.model_validate(data)
    again = Project.model_validate(tomllib.loads(dump_project(original)))
    assert again == original


def test_dump_project_of_the_starter_round_trips() -> None:
    original = Project.model_validate(tomllib.loads(starter_toml("demo-app")))
    assert Project.model_validate(tomllib.loads(dump_project(original))) == original


def test_dump_project_leaves_out_empty_tables() -> None:
    original = Project.model_validate(build(database={}))
    assert original.database == {} and original.service["web"].env == {}
    text = dump_project(original)
    parsed = tomllib.loads(text)
    assert "database" not in parsed
    assert "env" not in parsed["service"]["web"]
    assert "[database" not in text and "env" not in text
    assert Project.model_validate(parsed) == original


def test_dump_project_keeps_filled_tables_and_empty_secrets() -> None:
    original = Project.model_validate(build(service__web__env={"A": "1"}, database={"main": {}}))
    parsed = tomllib.loads(dump_project(original))
    assert parsed["service"]["web"]["env"] == {"A": "1"}
    assert parsed["service"]["web"]["secrets"] == []
    assert parsed["database"]["main"]["engine"] == "postgres"
    assert Project.model_validate(parsed) == original


@pytest.mark.parametrize(
    ("dirname", "expected"),
    [
        ("My Cool_App", "my-cool-app"),
        ("api", "api"),
        ("2fast", "app-2fast"),
        ("x", "myapp"),
        ("___", "myapp"),
        ("a" * 40, "a" * 24),
        ("a" * 23 + "-b", "a" * 23),
    ],
)
def test_default_name(dirname: str, expected: str) -> None:
    assert default_name(dirname) == expected
