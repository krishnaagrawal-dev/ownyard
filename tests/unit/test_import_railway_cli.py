from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest

from ownyard.importers import railway
from ownyard.importers.railway_api import Poster
from ownyard.output import CommandError
from ownyard.project import Problem, load_project
from railway_fakes import FIXTURES, FakeRailway, failure, invoke, load_fixture, success

DATA_KEYS = {
    "path",
    "source",
    "imported",
    "not_imported",
    "needs_action",
    "secret_commands",
    "notes",
}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RAILWAY_TOKEN", raising=False)
    monkeypatch.delenv("RAILWAY_API_TOKEN", raising=False)


class Posters:
    """Replaces make_poster; records how it was asked and hands out the fake."""

    def __init__(self, poster: Poster) -> None:
        self.poster = poster
        self.made: list[tuple[str, str]] = []

    def __call__(self, token: str, kind: str, **kw: Any) -> Poster:
        self.made.append((kind, kw.get("token_var", "")))
        return self.poster


def install(monkeypatch: pytest.MonkeyPatch, poster: Poster) -> Posters:
    posters = Posters(poster)
    monkeypatch.setattr(railway, "make_poster", posters)
    return posters


def never_called(*_: object, **__: object) -> Any:
    raise AssertionError("the network was used")


@pytest.fixture
def out(tmp_path: Path) -> Path:
    return tmp_path / "ownyard.toml"


def api_args(out: Path, *extra: str) -> list[str]:
    return ["--json", "import", "railway", "--out", str(out), "--project", "proj-1", *extra]


# API mode


def test_api_import_in_json_mode(monkeypatch: pytest.MonkeyPatch, out: Path) -> None:
    data, _ = load_fixture("project_full.json")
    posters = install(monkeypatch, FakeRailway(data))
    monkeypatch.setenv("RAILWAY_API_TOKEN", "tok")
    result = invoke(*api_args(out, "--service", "api", "--plain", "LOG_LEVEL"))
    body = success(result)
    assert set(body) == DATA_KEYS
    assert body["path"] == str(out)
    assert body["source"] == "api"
    assert body["imported"][0] == "service web (from Railway service api)"
    assert all(set(n) == {"what", "why"} for n in body["not_imported"])
    assert len(body["secret_commands"]) == 3
    assert result.stderr == ""
    assert posters.made == [("account", "RAILWAY_API_TOKEN")]
    project = load_project(out)
    assert project.name == "shop-app"
    assert project.service["web"].port == 8080


def test_api_import_in_human_mode(monkeypatch: pytest.MonkeyPatch, out: Path) -> None:
    data, _ = load_fixture("project_full.json")
    install(monkeypatch, FakeRailway(data))
    monkeypatch.setenv("RAILWAY_API_TOKEN", "tok")
    result = invoke(
        "import", "railway", "--out", str(out), "--project", "proj-1", "--service", "api"
    )
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[0] == f"Wrote {out} (read from api)"
    for heading in ("Imported:", "Not imported:", "To do:", "Create the secrets", "Notes:"):
        assert any(line.startswith(heading) for line in lines), heading
    assert "  - service web (from Railway service api)" in lines
    assert any(line.startswith("  - service Redis: Redis is not supported") for line in lines)
    assert result.stderr == ""


def test_the_written_file_passes_validate(monkeypatch: pytest.MonkeyPatch, out: Path) -> None:
    data, _ = load_fixture("project_full.json")
    install(monkeypatch, FakeRailway(data))
    monkeypatch.setenv("RAILWAY_API_TOKEN", "tok")
    assert (
        invoke(
            "import", "railway", "--out", str(out), "--project", "p", "--service", "api"
        ).exit_code
        == 0
    )
    assert invoke("--file", str(out), "validate").exit_code == 0


def test_a_project_token_needs_no_project_option(
    monkeypatch: pytest.MonkeyPatch, out: Path
) -> None:
    data, _ = load_fixture("project_minimal.json")
    fake = FakeRailway(data)
    posters = install(monkeypatch, fake)
    monkeypatch.setenv("RAILWAY_TOKEN", "tok")
    success(invoke("--json", "import", "railway", "--out", str(out)))
    assert fake.kinds()[0] == "token"
    assert posters.made == [("project", "RAILWAY_TOKEN")]


def test_railway_token_wins_over_the_api_token(monkeypatch: pytest.MonkeyPatch, out: Path) -> None:
    data, _ = load_fixture("project_minimal.json")
    posters = install(monkeypatch, FakeRailway(data))
    monkeypatch.setenv("RAILWAY_TOKEN", "a")
    monkeypatch.setenv("RAILWAY_API_TOKEN", "b")
    success(invoke(*api_args(out)))
    assert posters.made == [("project", "RAILWAY_TOKEN")]


def test_a_blank_token_counts_as_no_token(monkeypatch: pytest.MonkeyPatch, out: Path) -> None:
    install(monkeypatch, never_called)
    monkeypatch.setenv("RAILWAY_TOKEN", "   ")
    failure(invoke("--json", "import", "railway", "--out", str(out)), "file_not_found", 2)


def test_an_account_token_needs_a_project(monkeypatch: pytest.MonkeyPatch, out: Path) -> None:
    posters = install(monkeypatch, never_called)
    monkeypatch.setenv("RAILWAY_API_TOKEN", "tok")
    error = failure(invoke("--json", "import", "railway", "--out", str(out)), "invalid_usage", 2)
    assert "--project" in error["message"]
    assert posters.made == []
    assert not out.exists()


def test_environment_option(monkeypatch: pytest.MonkeyPatch, out: Path) -> None:
    data, _ = load_fixture("project_full.json")
    install(monkeypatch, FakeRailway(data))
    monkeypatch.setenv("RAILWAY_API_TOKEN", "tok")
    result = invoke(*api_args(out, "--environment", "staging", "--service", "api"))
    assert any("environment 'staging'" in n for n in success(result)["notes"])


def test_api_errors_use_their_codes_and_exit_3(monkeypatch: pytest.MonkeyPatch, out: Path) -> None:
    data, _ = load_fixture("project_full.json")
    monkeypatch.setenv("RAILWAY_API_TOKEN", "tok")
    cases = [
        ("Not Authorized", "railway_auth_failed"),
        ("Project not found", "railway_not_found"),
        ("Internal error", "railway_api_error"),
    ]
    for message, code in cases:
        fake = FakeRailway(data)
        fake.answers["project"] = {"errors": [{"message": message}], "data": None}
        install(monkeypatch, fake)
        failure(invoke(*api_args(out)), code, 3)
        assert not out.exists()


def test_unknown_service_and_environment_list_names(
    monkeypatch: pytest.MonkeyPatch, out: Path
) -> None:
    data, _ = load_fixture("project_full.json")
    install(monkeypatch, FakeRailway(data))
    monkeypatch.setenv("RAILWAY_API_TOKEN", "tok")
    error = failure(invoke(*api_args(out, "--service", "nope")), "railway_not_found", 3)
    assert {"message": "service: api"} in error["details"]
    error = failure(invoke(*api_args(out, "--environment", "qa")), "railway_not_found", 3)
    assert {"message": "environment: staging"} in error["details"]
    assert not out.exists()


def test_two_web_services_without_the_option(monkeypatch: pytest.MonkeyPatch, out: Path) -> None:
    data, _ = load_fixture("project_full.json")
    install(monkeypatch, FakeRailway(data))
    monkeypatch.setenv("RAILWAY_API_TOKEN", "tok")
    error = failure(invoke(*api_args(out)), "invalid_usage", 2)
    assert error["details"] == [{"message": "service: api"}, {"message": "service: admin"}]
    assert not out.exists()


# overwrite


@pytest.mark.parametrize("token", [True, False])
def test_an_existing_file_is_refused_before_any_network_call(
    monkeypatch: pytest.MonkeyPatch, out: Path, token: bool
) -> None:
    posters = install(monkeypatch, never_called)
    if token:
        monkeypatch.setenv("RAILWAY_API_TOKEN", "tok")
    out.write_text("keep me", encoding="utf-8")
    error = failure(invoke(*api_args(out)), "file_exists", 2)
    assert "--force" in error["message"]
    assert out.read_text(encoding="utf-8") == "keep me"
    assert posters.made == []


def test_force_overwrites(monkeypatch: pytest.MonkeyPatch, out: Path) -> None:
    data, _ = load_fixture("project_minimal.json")
    install(monkeypatch, FakeRailway(data))
    monkeypatch.setenv("RAILWAY_API_TOKEN", "tok")
    out.write_text("old", encoding="utf-8")
    success(invoke(*api_args(out, "--force")))
    assert load_project(out).name == "tiny"


def test_a_file_that_appears_during_the_import_is_not_overwritten(
    monkeypatch: pytest.MonkeyPatch, out: Path
) -> None:
    data, _ = load_fixture("project_minimal.json")
    fake = FakeRailway(data)

    def poster(query: str, variables: Any) -> dict[str, Any]:
        out.write_text("written meanwhile", encoding="utf-8")
        return fake(query, variables)

    install(monkeypatch, poster)
    monkeypatch.setenv("RAILWAY_API_TOKEN", "tok")
    failure(invoke(*api_args(out)), "file_exists", 2)
    assert out.read_text(encoding="utf-8") == "written meanwhile"
    assert [p.name for p in out.parent.iterdir()] == ["ownyard.toml"]


def test_the_file_option_is_the_default_destination(
    monkeypatch: pytest.MonkeyPatch, out: Path
) -> None:
    data, _ = load_fixture("project_minimal.json")
    install(monkeypatch, FakeRailway(data))
    monkeypatch.setenv("RAILWAY_API_TOKEN", "tok")
    success(invoke("--json", "--file", str(out), "import", "railway", "--project", "p"))
    assert out.exists()


def test_out_beats_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    data, _ = load_fixture("project_minimal.json")
    install(monkeypatch, FakeRailway(data))
    monkeypatch.setenv("RAILWAY_API_TOKEN", "tok")
    other = tmp_path / "other.toml"
    cmd = ["--json", "--file", str(tmp_path / "a.toml"), "import", "railway", "--project", "p"]
    success(invoke(*cmd, "--out", str(other)))
    assert other.exists() and not (tmp_path / "a.toml").exists()


def test_a_missing_directory_is_a_clean_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data, _ = load_fixture("project_minimal.json")
    install(monkeypatch, FakeRailway(data))
    monkeypatch.setenv("RAILWAY_API_TOKEN", "tok")
    target = tmp_path / "missing" / "ownyard.toml"
    failure(invoke(*api_args(target)), "file_unreadable", 2)
    assert not (tmp_path / "missing").exists()


def test_a_file_that_fails_validation_is_never_left_behind(
    monkeypatch: pytest.MonkeyPatch, out: Path
) -> None:
    data, _ = load_fixture("project_minimal.json")
    install(monkeypatch, FakeRailway(data))
    monkeypatch.setenv("RAILWAY_API_TOKEN", "tok")
    monkeypatch.setattr(railway, "validate_file", lambda p: [Problem("service.web.port", "bad")])
    error = failure(invoke(*api_args(out)), "unexpected_error", 1)
    assert error["details"] == [{"path": "service.web.port", "message": "bad"}]
    assert list(out.parent.iterdir()) == []


# bad options are caught before the network


@pytest.mark.parametrize("extra", [["--name", "Bad Name"], ["--region", "mars"], ["--name", "x"]])
def test_bad_name_or_region_never_reaches_the_network(
    monkeypatch: pytest.MonkeyPatch, out: Path, extra: list[str]
) -> None:
    posters = install(monkeypatch, never_called)
    monkeypatch.setenv("RAILWAY_API_TOKEN", "tok")
    failure(invoke(*api_args(out, *extra)), "invalid_usage", 2)
    assert posters.made == []


# file mode


@pytest.fixture
def project_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "My Shop"
    directory.mkdir()
    return directory


def put(directory: Path, fixture: str, as_name: str) -> Path:
    target = directory / as_name
    shutil.copy(FIXTURES / fixture, target)
    return target


def test_railway_json(monkeypatch: pytest.MonkeyPatch, project_dir: Path) -> None:
    monkeypatch.setattr(railway, "make_poster", never_called)
    put(project_dir, "railway.json", "railway.json")
    out = project_dir / "ownyard.toml"
    body = success(invoke("--json", "import", "railway", "--out", str(out)))
    assert set(body) == DATA_KEYS
    assert body["source"] == "file"
    assert body["imported"] == ["service web (from railway.json)"]
    assert body["secret_commands"] == []
    why = {n["what"]: n["why"] for n in body["not_imported"]}
    assert "no variables" in why["variables"]
    assert "databases" in why
    assert "us-east4-eqdc4a" in why["region"]
    actions = " ".join(body["needs_action"])
    assert "start command" in actions and "service.web.port" in actions
    project = load_project(out)
    web = project.service["web"]
    assert project.name == "my-shop"
    assert web.dockerfile == "deploy/Dockerfile"
    assert (web.min_instances, web.max_instances) == (2, 2)
    assert web.health_check_path == "/ready"
    assert project.database == {}


def test_railway_toml(monkeypatch: pytest.MonkeyPatch, project_dir: Path) -> None:
    monkeypatch.setattr(railway, "make_poster", never_called)
    (project_dir / "railway.toml").write_text(
        '[build]\nbuilder = "RAILPACK"\n[deploy]\nhealthcheckPath = "/up"\n', encoding="utf-8"
    )
    out = project_dir / "ownyard.toml"
    body = success(invoke("--json", "import", "railway", "--out", str(out)))
    assert any("Railpack" in a for a in body["needs_action"])
    assert load_project(out).service["web"].health_check_path == "/up"


def test_a_cron_config_has_no_web_service(project_dir: Path) -> None:
    put(project_dir, "railway.toml", "railway.toml")
    out = project_dir / "ownyard.toml"
    error = failure(invoke("--json", "import", "railway", "--out", str(out)), "invalid_usage", 2)
    assert "cron job" in error["details"][0]["message"]
    assert not out.exists()


def test_both_config_files_prefers_json_and_says_so(project_dir: Path) -> None:
    put(project_dir, "railway.json", "railway.json")
    put(project_dir, "railway.toml", "railway.toml")
    out = project_dir / "ownyard.toml"
    body = success(invoke("--json", "import", "railway", "--out", str(out)))
    assert any("Both railway.json and railway.toml exist" in n for n in body["notes"])


def test_config_option(project_dir: Path, tmp_path: Path) -> None:
    config = put(tmp_path, "railway_overrides.toml", "custom.toml")
    out = project_dir / "ownyard.toml"
    body = success(
        invoke("--json", "import", "railway", "--config", str(config), "--out", str(out))
    )
    web = load_project(out).service["web"]
    assert (web.min_instances, web.max_instances) == (1, 2)  # 0 replicas
    assert web.health_check_path == "/"
    assert any("Per-environment overrides" in n for n in body["notes"])
    assert any("0 replicas" in n for n in body["notes"])


def test_config_option_beats_a_token(monkeypatch: pytest.MonkeyPatch, project_dir: Path) -> None:
    monkeypatch.setattr(railway, "make_poster", never_called)
    monkeypatch.setenv("RAILWAY_TOKEN", "tok")
    config = put(project_dir, "railway.json", "railway.json")
    out = project_dir / "ownyard.toml"
    body = success(
        invoke("--json", "import", "railway", "--config", str(config), "--out", str(out))
    )
    assert body["source"] == "file"


def test_no_token_and_no_config_file(project_dir: Path) -> None:
    out = project_dir / "ownyard.toml"
    error = failure(invoke("--json", "import", "railway", "--out", str(out)), "file_not_found", 2)
    assert "RAILWAY_TOKEN" in error["message"]
    assert "railway.json" in error["message"]


def test_missing_config_option_path(project_dir: Path) -> None:
    out = project_dir / "ownyard.toml"
    cmd = [
        "--json",
        "import",
        "railway",
        "--config",
        str(project_dir / "x.json"),
        "--out",
        str(out),
    ]
    failure(invoke(*cmd), "file_not_found", 2)


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("railway.json", "{not json"),
        ("railway.json", "[1, 2]"),
        ("railway.toml", "= broken"),
        ("railway.json", "\xff"),
    ],
)
def test_invalid_config_files(project_dir: Path, name: str, text: str) -> None:
    (project_dir / name).write_bytes(text.encode("latin-1"))
    out = project_dir / "ownyard.toml"
    failure(invoke("--json", "import", "railway", "--out", str(out)), "invalid_usage", 2)
    assert not out.exists()


@pytest.mark.parametrize("flag", [["--project", "p"], ["--service", "s"], ["--environment", "e"]])
def test_api_options_without_a_token_are_a_usage_error(project_dir: Path, flag: list[str]) -> None:
    put(project_dir, "railway.json", "railway.json")
    out = project_dir / "ownyard.toml"
    error = failure(
        invoke("--json", "import", "railway", "--out", str(out), *flag), "invalid_usage", 2
    )
    assert flag[0] in error["message"]


@pytest.mark.parametrize(
    ("flags", "text"),
    [
        (["--project", "p"], "--project only applies when reading from Railway"),
        (["--project", "p", "--service", "s"], "--project and --service only apply when"),
        (
            ["--project", "p", "--service", "s", "--environment", "e"],
            "--project, --environment and --service only apply when",
        ),
    ],
)
def test_usage_message_agrees_with_the_number_of_options(
    project_dir: Path, flags: list[str], text: str
) -> None:
    put(project_dir, "railway.json", "railway.json")
    out = project_dir / "ownyard.toml"
    error = failure(
        invoke("--json", "import", "railway", "--out", str(out), *flags), "invalid_usage", 2
    )
    assert text in error["message"]


def test_plain_is_ignored_with_a_note_in_file_mode(project_dir: Path) -> None:
    put(project_dir, "railway.json", "railway.json")
    out = project_dir / "ownyard.toml"
    body = success(invoke("--json", "import", "railway", "--out", str(out), "--plain", "X"))
    assert any("--plain was ignored" in n for n in body["notes"])


# human-mode errors


def test_human_mode_error_goes_to_stderr(monkeypatch: pytest.MonkeyPatch, out: Path) -> None:
    install(monkeypatch, never_called)
    out.write_text("x", encoding="utf-8")
    result = invoke("import", "railway", "--out", str(out), "--project", "p")
    assert result.exit_code == 2
    assert result.stdout == ""
    assert "already exists" in result.stderr


def test_run_import_raises_the_command_error(out: Path, project_dir: Path) -> None:
    opts = railway.ImportOptions(out=project_dir / "ownyard.toml")
    with pytest.raises(CommandError) as exc:
        railway.run_import(opts, {})
    assert exc.value.code == "file_not_found"
