import base64
import sys
from pathlib import Path

import pytest

from engine_fakes import REGION, REPO_URL, FakeCommands, StubbedAws, make_phrase, make_project
from ownyard import build
from ownyard.build import CommandResult
from ownyard.engine_api import EngineError

IMAGE_ID = "sha256:" + "ab12cd34ef56" + "0" * 52
PHRASE = make_phrase()
REGISTRY = REPO_URL.split("/")[0]


@pytest.fixture(autouse=True)
def no_docker_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DOCKER_HOST", raising=False)


def token_response(password: str = PHRASE) -> dict[str, object]:
    token = base64.b64encode(f"AWS:{password}".encode()).decode()
    return {
        "authorizationData": [{"authorizationToken": token, "proxyEndpoint": f"https://{REGISTRY}"}]
    }


def ecr_stub(password: str = PHRASE) -> StubbedAws:
    aws = StubbedAws()
    aws.stub("ecr").add_response("get_authorization_token", token_response(password))
    return aws


def run_build(
    commands: FakeCommands, aws: StubbedAws, tmp_path: Path, events: list[str] | None = None
) -> str:
    lines: list[str] = [] if events is None else events
    (tmp_path / "Dockerfile").write_text("FROM scratch\n")
    return build.build_and_push(
        project=make_project(),
        project_dir=tmp_path,
        repository_url=REPO_URL,
        ecr=aws.clients.ecr,
        on_event=lines.append,
        run=commands,
    )


def inspect_ok() -> dict[str, CommandResult]:
    return {"docker image inspect": CommandResult(0, IMAGE_ID + "\n", "")}


def test_image_tag_is_the_first_12_hex_characters() -> None:
    assert build.image_tag(IMAGE_ID) == "ab12cd34ef56"
    assert build.image_tag("sha256:ABCDEF0123456789") == "abcdef012345"
    assert build.image_tag("abcdef0123456789\n") == "abcdef012345"


@pytest.mark.parametrize("bad", ["", "sha256:", "sha256:xyz", "sha256:abc123", "latest"])
def test_image_tag_rejects_anything_that_is_not_a_digest(bad: str) -> None:
    with pytest.raises(EngineError) as raised:
        build.image_tag(bad)
    assert raised.value.code == "build_failed"


def test_exact_docker_commands_in_order(tmp_path: Path) -> None:
    commands = FakeCommands(inspect_ok())
    aws = ecr_stub()
    image = run_build(commands, aws, tmp_path)
    local = "ownyard-myapp:build"
    target = f"{REPO_URL}:ab12cd34ef56"
    assert image == target
    assert [args for args, _ in commands.calls] == [
        [
            "docker",
            "build",
            "--progress=plain",
            "--platform",
            "linux/amd64",
            "-f",
            str(tmp_path / "Dockerfile"),
            "-t",
            local,
            str(tmp_path / "."),
        ],
        ["docker", "image", "inspect", "--format", "{{.Id}}", local],
        ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
        ["docker", "login", "--username", "AWS", "--password-stdin", REGISTRY],
        ["docker", "tag", local, target],
        ["docker", "push", target],
    ]
    aws.assert_all_used()


def test_dockerfile_and_context_come_from_the_service(tmp_path: Path) -> None:
    from ownyard.project import Project

    project = Project.model_validate(
        {
            "name": "myapp",
            "region": REGION,
            "service": {
                "web": {"port": 80, "dockerfile": "docker/App.Dockerfile", "context": "src"}
            },
        }
    )
    commands = FakeCommands(inspect_ok())
    (tmp_path / "docker").mkdir()
    (tmp_path / "docker/App.Dockerfile").write_text("FROM scratch\n")
    (tmp_path / "src").mkdir()
    build.build_and_push(
        project=project,
        project_dir=tmp_path,
        repository_url=REPO_URL,
        ecr=ecr_stub().clients.ecr,
        on_event=lambda _: None,
        run=commands,
    )
    args = commands.calls[0][0]
    assert args[args.index("-f") + 1] == str(tmp_path / "docker/App.Dockerfile")
    assert args[-1] == str(tmp_path / "src")


def test_the_ecr_password_goes_through_stdin_only(tmp_path: Path) -> None:
    commands = FakeCommands(inspect_ok())
    events: list[str] = []
    run_build(commands, ecr_stub(), tmp_path, events)
    login_args, login_stdin = commands.calls[3]
    assert "--password-stdin" in login_args
    assert login_stdin == PHRASE.encode()
    for args, stdin in commands.calls:
        assert not any(PHRASE in arg for arg in args)
        if args is not login_args:
            assert stdin is None
    assert not any(PHRASE in line for line in events)
    assert "-p" not in login_args
    assert "--password" not in login_args


def test_progress_lines(tmp_path: Path) -> None:
    events: list[str] = []
    run_build(FakeCommands(inspect_ok()), ecr_stub(), tmp_path, events)
    assert events == ["Building the image", "Pushing the image to ECR"]


def test_build_failure_keeps_the_tail_of_the_output(tmp_path: Path) -> None:
    stderr = "\n".join(f"step {i}" for i in range(40)) + "\nERROR: failed to solve"
    commands = FakeCommands({"docker build": CommandResult(1, "", stderr)})
    with pytest.raises(EngineError) as raised:
        run_build(commands, ecr_stub(), tmp_path)
    assert raised.value.code == "build_failed"
    (detail,) = raised.value.details
    assert detail.endswith("ERROR: failed to solve")
    assert "step 0" not in detail
    assert len(commands.calls) == 1  # nothing was pushed


def test_a_stopped_daemon_is_docker_unavailable(tmp_path: Path) -> None:
    err = (
        "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
        "Is the docker daemon running?"
    )
    commands = FakeCommands({"docker build": CommandResult(1, "", err)})
    with pytest.raises(EngineError) as raised:
        run_build(commands, ecr_stub(), tmp_path)
    assert raised.value.code == "docker_unavailable"


def test_missing_docker_is_docker_unavailable(tmp_path: Path) -> None:
    def no_docker(
        args: object, stdin: object = None, env: object = None, on_line: object = None
    ) -> CommandResult:
        raise FileNotFoundError("docker")

    (tmp_path / "Dockerfile").write_text("FROM scratch\n")

    with pytest.raises(EngineError) as raised:
        build.build_and_push(
            project=make_project(),
            project_dir=tmp_path,
            repository_url=REPO_URL,
            ecr=ecr_stub().clients.ecr,
            on_event=lambda _: None,
            run=no_docker,
        )
    assert raised.value.code == "docker_unavailable"


def test_login_failure_is_push_failed_and_does_not_echo_the_password(tmp_path: Path) -> None:
    echoed = CommandResult(1, "", f"Error: bad credentials for {PHRASE}")
    commands = FakeCommands({**inspect_ok(), "docker login --username": echoed})
    with pytest.raises(EngineError) as raised:
        run_build(commands, ecr_stub(), tmp_path)
    assert raised.value.code == "push_failed"
    assert PHRASE not in raised.value.message
    assert all(PHRASE not in d for d in raised.value.details)
    assert [a[1] for a, _ in commands.calls] == ["build", "image", "context", "login"]


def test_push_failure_is_push_failed(tmp_path: Path) -> None:
    commands = FakeCommands({**inspect_ok(), "docker push ": CommandResult(1, "", "denied")})
    with pytest.raises(EngineError) as raised:
        run_build(commands, ecr_stub(), tmp_path)
    assert raised.value.code == "push_failed"
    assert raised.value.details == ["denied"]


def test_an_unusable_ecr_token_is_push_failed(tmp_path: Path) -> None:
    aws = StubbedAws()
    aws.stub("ecr").add_response(
        "get_authorization_token",
        {"authorizationData": [{"authorizationToken": base64.b64encode(b"nocolon").decode()}]},
    )
    with pytest.raises(EngineError) as raised:
        run_build(FakeCommands(inspect_ok()), aws, tmp_path)
    assert raised.value.code == "push_failed"


# temporary docker config for the registry login


def config_dirs(commands: FakeCommands) -> list[str | None]:
    return [(env or {}).get("DOCKER_CONFIG") for env in commands.envs]


def test_login_and_push_use_a_temporary_docker_config_that_is_removed(tmp_path: Path) -> None:
    commands = FakeCommands(inspect_ok())
    run_build(commands, ecr_stub(), tmp_path)
    names = [args[1] for args, _ in commands.calls]
    dirs = dict(zip(names, config_dirs(commands), strict=True))
    # build, inspect, context and tag keep the user's normal docker config
    assert dirs["build"] is None and dirs["image"] is None and dirs["tag"] is None
    assert dirs["login"] is not None
    assert dirs["login"] == dirs["push"]
    assert not Path(dirs["login"]).exists()


def test_the_temporary_docker_config_is_removed_when_push_fails(tmp_path: Path) -> None:
    commands = FakeCommands({**inspect_ok(), "docker push ": CommandResult(1, "", "denied")})
    with pytest.raises(EngineError):
        run_build(commands, ecr_stub(), tmp_path)
    (used,) = {d for d in config_dirs(commands) if d}
    assert not Path(used).exists()


def test_the_temporary_docker_config_is_removed_when_login_fails(tmp_path: Path) -> None:
    commands = FakeCommands({**inspect_ok(), "docker login --username": CommandResult(1, "", "no")})
    with pytest.raises(EngineError):
        run_build(commands, ecr_stub(), tmp_path)
    (used,) = {d for d in config_dirs(commands) if d}
    assert not Path(used).exists()


def test_the_temporary_config_keeps_the_daemon_of_the_current_context(tmp_path: Path) -> None:
    sock = "unix:///Users/me/.colima/default/docker.sock"
    commands = FakeCommands({**inspect_ok(), "docker context inspect": CommandResult(0, sock, "")})
    run_build(commands, ecr_stub(), tmp_path)
    by_name = {args[1]: env for (args, _), env in zip(commands.calls, commands.envs, strict=True)}
    assert (by_name["login"] or {})["DOCKER_HOST"] == sock
    assert (by_name["push"] or {})["DOCKER_HOST"] == sock
    assert by_name["build"] is None


def test_an_existing_docker_host_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOCKER_HOST", "tcp://example:2375")
    commands = FakeCommands(inspect_ok())
    run_build(commands, ecr_stub(), tmp_path)
    assert "context" not in [args[1] for args, _ in commands.calls]
    assert all("DOCKER_HOST" not in (env or {}) for env in commands.envs)


# streaming


def test_build_and_push_output_is_streamed_line_by_line(tmp_path: Path) -> None:
    commands = FakeCommands(
        {
            **inspect_ok(),
            "docker build": CommandResult(0, "#1 [internal] load build definition", "#2 DONE 0.1s"),
            "docker push ": CommandResult(0, "The push refers to repository\nlatest: pushed", ""),
        }
    )
    events: list[str] = []
    run_build(commands, ecr_stub(), tmp_path, events)
    assert events == [
        "Building the image",
        "#1 [internal] load build definition",
        "#2 DONE 0.1s",
        "Pushing the image to ECR",
        "The push refers to repository",
        "latest: pushed",
    ]
    streamed = {
        args[1]: flag for (args, _), flag in zip(commands.calls, commands.streamed, strict=True)
    }
    assert streamed["build"] and streamed["push"]
    assert not streamed["login"]  # the login output is never forwarded


def test_a_failed_streamed_build_still_keeps_the_tail(tmp_path: Path) -> None:
    out = "\n".join(f"step {i}" for i in range(40))
    commands = FakeCommands({"docker build": CommandResult(1, out, "")})
    events: list[str] = []
    with pytest.raises(EngineError) as raised:
        run_build(commands, ecr_stub(), tmp_path, events)
    assert raised.value.details[0].endswith("step 39")
    assert "step 0" in events


def test_run_command_streams_and_merges_stderr(tmp_path: Path) -> None:
    lines: list[str] = []
    script = "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"
    result = build.run_command([sys.executable, "-c", script], None, None, lines.append)
    assert sorted(lines) == ["err", "out"]
    assert result.returncode == 3
    assert sorted(result.stdout.splitlines()) == ["err", "out"]


def test_run_command_adds_env_and_passes_stdin() -> None:
    script = "import os, sys; print(os.environ['OWNYARD_TEST_VAR'] + sys.stdin.read())"
    result = build.run_command(
        [sys.executable, "-c", script], b"-in", {"OWNYARD_TEST_VAR": "x"}, None
    )
    assert result.stdout.strip() == "x-in"


# inputs are checked before docker runs


def test_a_missing_dockerfile_is_reported_relative_to_the_project(tmp_path: Path) -> None:
    commands = FakeCommands()
    with pytest.raises(EngineError) as raised:
        build.build_and_push(
            project=make_project(),
            project_dir=tmp_path,
            repository_url=REPO_URL,
            ecr=ecr_stub().clients.ecr,
            on_event=lambda _: None,
            run=commands,
        )
    assert raised.value.code == "build_failed"
    assert raised.value.message == "The Dockerfile does not exist: Dockerfile"
    assert commands.calls == []


def test_a_missing_context_directory_is_reported_relative_to_the_project(tmp_path: Path) -> None:
    from ownyard.project import Project

    project = Project.model_validate(
        {"name": "myapp", "region": REGION, "service": {"web": {"port": 80, "context": "app/src"}}}
    )
    (tmp_path / "Dockerfile").write_text("FROM scratch\n")
    commands = FakeCommands()
    with pytest.raises(EngineError) as raised:
        build.build_and_push(
            project=project,
            project_dir=tmp_path,
            repository_url=REPO_URL,
            ecr=ecr_stub().clients.ecr,
            on_event=lambda _: None,
            run=commands,
        )
    assert raised.value.code == "build_failed"
    assert "app/src" in raised.value.message
    assert str(tmp_path) not in raised.value.message
    assert commands.calls == []


def test_a_directory_named_dockerfile_is_not_a_dockerfile(tmp_path: Path) -> None:
    (tmp_path / "Dockerfile").mkdir()
    with pytest.raises(EngineError) as raised:
        build.build_and_push(
            project=make_project(),
            project_dir=tmp_path,
            repository_url=REPO_URL,
            ecr=ecr_stub().clients.ecr,
            on_event=lambda _: None,
            run=FakeCommands(),
        )
    assert "Dockerfile" in raised.value.message
