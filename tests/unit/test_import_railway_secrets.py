"""No variable value and no token reaches the file, the output or an error."""

from __future__ import annotations

import json
import secrets
import urllib.error
from pathlib import Path
from typing import Any

import pytest
from typer.testing import Result

from ownyard.importers import railway
from ownyard.importers.railway_api import Poster, make_poster
from ownyard.importers.railway_map import MapOptions, map_project
from ownyard.output import CommandError
from railway_fakes import FakeRailway, Opener, invoke, load_fixture, svc, tree, variables


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RAILWAY_TOKEN", raising=False)
    monkeypatch.setenv("RAILWAY_API_TOKEN", "unused")


def use(monkeypatch: pytest.MonkeyPatch, poster: Poster) -> None:
    monkeypatch.setattr(railway, "make_poster", lambda token, kind, **kw: poster)


def everything(result: Result, out: Path) -> str:
    """All text a run produced: both streams and the file, if it was written."""
    file_text = out.read_text(encoding="utf-8") if out.exists() else ""
    return result.stdout + "\n" + result.stderr + "\n" + file_text


def run_import(out: Path, *extra: str, json_mode: bool) -> Result:
    args = ["import", "railway", "--out", str(out), "--project", "proj-1", *extra]
    return invoke(*(["--json", *args] if json_mode else args))


PLAIN = ["LOG_LEVEL", "FEATURE_X"]


@pytest.mark.parametrize("json_mode", [True, False])
def test_only_plain_values_reach_the_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, json_mode: bool
) -> None:
    data, markers = load_fixture("project_full.json")
    assert len(set(markers.values())) == len(markers)
    use(monkeypatch, FakeRailway(data))
    out = tmp_path / "ownyard.toml"
    result = run_import(
        out, "--service", "api", "--plain", "LOG_LEVEL", "--plain", "FEATURE_X", json_mode=json_mode
    )
    assert result.exit_code == 0, result.output
    file_text = out.read_text(encoding="utf-8")
    shown = result.stdout + result.stderr
    for name, marker in markers.items():
        assert marker not in shown, f"{name} was printed"
        if name in PLAIN:
            assert marker in file_text
        else:
            assert marker not in file_text, f"{name} was written"


@pytest.mark.parametrize("json_mode", [True, False])
def test_no_value_in_any_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, json_mode: bool
) -> None:
    data, markers = load_fixture("project_full.json")
    out = tmp_path / "ownyard.toml"
    scenarios = [
        [],  # two web services: the error comes after both services' variables were read
        ["--service", "nope"],
        ["--service", "Postgres"],
        ["--service", "queue-worker"],
        ["--service", "api", "--name", "Bad Name"],
        ["--environment", "qa"],
    ]
    for extra in scenarios:
        use(monkeypatch, FakeRailway(data))
        result = run_import(out, *extra, json_mode=json_mode)
        assert result.exit_code != 0, extra
        text = everything(result, out)
        assert not out.exists()
        for name, marker in markers.items():
            assert marker not in text, f"{name} leaked with {extra}"


def test_no_value_in_an_api_error_that_echoes_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data, markers = load_fixture("project_full.json")
    fake = FakeRailway(data)
    inner = fake.__call__

    def poster(query: str, variables_: Any) -> dict[str, Any]:
        answer = inner(query, variables_)
        if fake.kinds().count("variables") == 2:  # the second service's variables
            echoed = f"bad value {markers['ALPHA_VAR']} here"
            return {"errors": [{"message": echoed}], "data": None}
        return answer

    use(monkeypatch, poster)
    out = tmp_path / "ownyard.toml"
    result = run_import(out, json_mode=True)
    error = json.loads(result.stdout)["error"]
    assert error["code"] == "railway_api_error"
    text = everything(result, out)
    assert "[hidden]" in text
    # Only values already read can be known; the admin service's own were never sent.
    assert markers["ALPHA_VAR"] not in text


def test_markers_are_not_in_the_tree_repr() -> None:
    marker = f"mk{secrets.token_hex(8)}"
    rp = tree(svc("api", variables=variables(KEY=marker)))
    assert marker not in repr(rp)


def test_a_value_only_reaches_the_project_through_plain() -> None:
    values = {name: f"mk{secrets.token_hex(8)}" for name in ("A_KEY", "B_KEY", "C_KEY", "D_KEY")}
    api = svc("api", variables=variables(**values))
    project, report = map_project(tree(api), MapOptions(plain=frozenset({"B_KEY"})))
    blob = json.dumps([project.model_dump(), report.to_dict()], default=str, sort_keys=True)
    assert values["B_KEY"] in blob
    for name in ("A_KEY", "C_KEY", "D_KEY"):
        assert values[name] not in blob
    assert blob.count(values["B_KEY"]) == 1  # once, in env, not repeated in the report


# the token


def token_value() -> str:
    return f"tk{secrets.token_hex(12)}"


@pytest.mark.parametrize("var", ["RAILWAY_TOKEN", "RAILWAY_API_TOKEN"])
@pytest.mark.parametrize("json_mode", [True, False])
def test_the_token_is_never_written_or_printed_on_success(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, var: str, json_mode: bool
) -> None:
    token = token_value()
    monkeypatch.delenv("RAILWAY_API_TOKEN")
    monkeypatch.setenv(var, token)
    data, _ = load_fixture("project_minimal.json")
    use(monkeypatch, FakeRailway(data))
    out = tmp_path / "ownyard.toml"
    result = run_import(out, json_mode=json_mode)
    assert result.exit_code == 0, result.output
    assert token not in everything(result, out)


@pytest.mark.parametrize("json_mode", [True, False])
@pytest.mark.parametrize(
    "failure",
    [
        urllib.error.URLError("proxy answered for {token}"),
        ConnectionResetError("reset while sending {token}"),
        OSError("{token}"),
    ],
)
def test_the_token_is_never_in_a_network_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: OSError, json_mode: bool
) -> None:
    token = token_value()
    monkeypatch.setenv("RAILWAY_API_TOKEN", token)
    reason = str(failure.reason if isinstance(failure, urllib.error.URLError) else failure)
    raised = type(failure)(reason.format(token=token))
    monkeypatch.setattr(
        railway,
        "make_poster",
        lambda tok, kind, **kw: make_poster(tok, kind, opener=Opener(raised), **kw),
    )
    out = tmp_path / "ownyard.toml"
    result = run_import(out, json_mode=json_mode)
    assert result.exit_code == 3
    assert token not in everything(result, out)


@pytest.mark.parametrize("code", [401, 403])
def test_the_token_is_never_in_an_auth_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, code: int
) -> None:
    token = token_value()
    monkeypatch.setenv("RAILWAY_API_TOKEN", token)
    err = urllib.error.HTTPError("https://x.test", code, token, {}, None)  # type: ignore[arg-type]
    monkeypatch.setattr(
        railway, "make_poster", lambda tok, kind, **kw: make_poster(tok, kind, opener=Opener(err))
    )
    out = tmp_path / "ownyard.toml"
    result = run_import(out, json_mode=True)
    assert json.loads(result.stdout)["error"]["code"] == "railway_auth_failed"
    assert token not in everything(result, out)


@pytest.mark.parametrize("json_mode", [True, False])
def test_a_token_echoed_by_the_api_is_redacted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, json_mode: bool
) -> None:
    token = token_value()
    monkeypatch.setenv("RAILWAY_API_TOKEN", token)

    def poster(query: str, variables_: Any) -> dict[str, Any]:
        return {"errors": [{"message": f"failed for {token}"}], "data": None}

    use(monkeypatch, poster)
    out = tmp_path / "ownyard.toml"
    result = run_import(out, json_mode=json_mode)
    assert result.exit_code == 3
    text = everything(result, out)
    assert token not in text
    assert "[redacted]" in text


def test_the_token_is_redacted_in_a_raised_command_error() -> None:
    token = token_value()

    def poster(query: str, variables_: Any) -> dict[str, Any]:
        raise CommandError("railway_api_error", f"x {token}", [f"y {token}"], exit_code=3)

    opts = railway.ImportOptions(out=Path("ownyard.toml"), project="p")
    with pytest.raises(CommandError) as exc:
        railway.run_import(opts, {"RAILWAY_API_TOKEN": token}, poster)
    text = json.dumps([exc.value.message, exc.value.details, str(exc.value)])
    assert token not in text


def test_the_token_is_not_a_command_line_option(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    token = token_value()
    use(monkeypatch, lambda q, v: {})
    help_text = invoke("import", "railway", "--help").stdout
    assert "--token" not in help_text.lower()
    result = invoke("import", "railway", "--token", token, "--out", str(tmp_path / "o.toml"))
    assert result.exit_code == 2
    assert token not in result.stdout + result.stderr
    assert not (tmp_path / "o.toml").exists()


def test_the_token_header_is_the_only_place_it_is_used() -> None:
    token = token_value()
    opener = Opener(b'{"data": {}}')
    post = make_poster(token, "account", opener=opener)
    post("query { x }", {"a": "b"})
    request = opener.requests[0]
    assert token not in request.full_url
    assert token.encode() not in request.data
