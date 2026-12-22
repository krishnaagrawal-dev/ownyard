"""`ownyard eject`: the generated tree, the vendored copy, the program it runs and the command."""

from __future__ import annotations

import ast
import importlib.metadata
import json
import os
import re
import runpy
import socket
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pulumi
import pytest
import tomli_w
from typer.testing import CliRunner, Result

from ownyard import bootstrap, cli, eject, runner
from ownyard.project import Project, dump_project
from ownyard.stack.naming import Names
from stack_mocks import Deployed, deploy, inputs, make_project, run

cli_runner = CliRunner()

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "fastapi-postgres" / "ownyard.toml"
EXPECTED_FILES = [
    ".gitignore",
    "Pulumi.yaml",
    "README.md",
    "__main__.py",
    "ownyard.toml",
    "ownyard_stack/__init__.py",
    "ownyard_stack/budget.py",
    "ownyard_stack/iam.py",
    "ownyard_stack/naming.py",
    "ownyard_stack/network.py",
    "ownyard_stack/postgres.py",
    "ownyard_stack/program.py",
    "ownyard_stack/project.py",
    "ownyard_stack/web.py",
    "requirements.txt",
]
EXPECTED_PACKAGES = {
    "pulumi",
    "pulumi-aws",
    "pulumi-random",
    "pydantic",
    "pydantic-core",
    "tomli-w",
}


def write_project(directory: Path, project: Project) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "ownyard.toml"
    path.write_text(dump_project(project), encoding="utf-8")
    return path


def eject_to(tmp_path: Path, project: Project | None = None, name: str = "infra") -> Path:
    path = write_project(tmp_path / "proj", project or make_project())
    out = tmp_path / name
    eject.eject_project(path, out)
    return out


@pytest.fixture
def full_project() -> Project:
    return make_project(budget=True)


@pytest.fixture
def bare_project() -> Project:
    return make_project(secrets=[], database=False)


@pytest.fixture
def ejected(tmp_path: Path, full_project: Project) -> Path:
    return eject_to(tmp_path, full_project)


def tree(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


@pytest.fixture
def vendored_import() -> Iterator[None]:
    """Run the generated project's Python in this process, and forget it afterwards."""
    before = dict(sys.modules)
    yield
    for name in list(sys.modules):
        if name not in before and name.split(".")[0] == eject.VENDORED_PACKAGE:
            del sys.modules[name]
    pulumi.runtime.set_all_config({})


# the generated tree


@pytest.mark.parametrize("which", ["full_project", "bare_project"])
def test_the_tree_is_exactly_the_expected_files(
    tmp_path: Path, request: pytest.FixtureRequest, which: str
) -> None:
    out = eject_to(tmp_path, request.getfixturevalue(which))
    assert tree(out) == sorted(EXPECTED_FILES)


def test_every_generated_python_file_compiles(ejected: Path) -> None:
    files = sorted(ejected.rglob("*.py"))
    assert len(files) == 10
    for file in files:
        compile(file.read_text(encoding="utf-8"), str(file), "exec")


def test_the_project_file_is_copied_verbatim(tmp_path: Path) -> None:
    source = tmp_path / "ownyard.toml"
    source.write_text(EXAMPLE.read_text(encoding="utf-8") + "\n# kept as written\n", "utf-8")
    eject.eject_project(source, tmp_path / "infra")
    assert (tmp_path / "infra" / "ownyard.toml").read_bytes() == source.read_bytes()


def test_pulumi_yaml_uses_the_engines_project_name(ejected: Path) -> None:
    text = (ejected / "Pulumi.yaml").read_text(encoding="utf-8")
    assert text.splitlines()[0] == f"name: {runner.PROJECT_NAME}"
    assert "name: python" in text


def test_requirements_pin_the_installed_versions_of_exactly_the_imported_packages(
    ejected: Path,
) -> None:
    lines = (ejected / "requirements.txt").read_text(encoding="utf-8").splitlines()
    pins = dict(line.split("==") for line in lines)
    assert set(pins) == EXPECTED_PACKAGES
    assert list(pins) == sorted(pins)
    for package, version in pins.items():
        assert importlib.metadata.version(package) == version


def test_requirements_follow_the_imports_not_a_fixed_list(ejected: Path) -> None:
    imported: set[str] = set()
    for file in ejected.rglob("*.py"):
        for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                imported.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported.add(node.module.split(".")[0])
    third_party = imported - set(sys.stdlib_module_names) - {eject.VENDORED_PACKAGE}
    assert {m.replace("_", "-") for m in third_party} == EXPECTED_PACKAGES


def test_requirements_fail_loudly_for_an_import_no_package_provides() -> None:
    with pytest.raises(eject.EjectError, match="no_such_module_here"):
        eject.requirements({"x.py": "import no_such_module_here\n"})


# the vendored copy


def source_files() -> dict[str, str]:
    root = Path(eject.__file__).parent
    files = {f"ownyard_stack/{p.name}": p.read_text("utf-8") for p in (root / "stack").glob("*.py")}
    files["ownyard_stack/project.py"] = (root / "project.py").read_text("utf-8")
    return files


def test_the_vendored_copy_differs_from_the_source_only_in_import_lines(ejected: Path) -> None:
    sources = source_files()
    assert sorted(sources) == [f for f in EXPECTED_FILES if f.startswith("ownyard_stack/")]
    changed = 0
    for name, original in sources.items():
        copy = (ejected / name).read_text(encoding="utf-8")
        old_lines, new_lines = original.splitlines(), copy.splitlines()
        assert len(old_lines) == len(new_lines), name
        for old, new in zip(old_lines, new_lines, strict=True):
            if old != new:
                changed += 1
                assert re.match(r"^\s*from ownyard(\.\w+)* import\b", old), (name, old)
                assert re.match(r"^\s*from ownyard_stack(\.\w+)* import\b", new), (name, new)
    assert changed > 10


def test_the_vendored_copy_has_the_same_syntax_tree_as_the_source(ejected: Path) -> None:
    def normal(source: str) -> str:
        tree_ = ast.parse(source)
        for node in ast.walk(tree_):
            if isinstance(node, ast.ImportFrom) and node.module:
                node.module = node.module.replace("ownyard_stack", "ownyard.stack", 1)
                node.module = node.module.replace("ownyard.stack.project", "ownyard.project")
        return ast.dump(tree_)

    for name, original in source_files().items():
        copy = (ejected / name).read_text(encoding="utf-8")
        assert normal(copy) == normal(original), name


def test_no_generated_file_imports_ownyard(ejected: Path) -> None:
    for file in ejected.rglob("*.py"):
        for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                assert not [a for a in node.names if a.name.split(".")[0] == "ownyard"], file
            elif isinstance(node, ast.ImportFrom):
                assert (node.module or "").split(".")[0] != "ownyard", file


ISOLATED = """
import importlib, pkgutil, sys
from pathlib import Path
sys.modules["ownyard"] = None  # any `import ownyard` or `import ownyard.x` now fails
sys.path.insert(0, sys.argv[1])
try:
    import ownyard
except ImportError:
    pass
else:
    raise SystemExit("ownyard is importable, the check proves nothing")
import ownyard_stack
for info in pkgutil.iter_modules(ownyard_stack.__path__):
    importlib.import_module("ownyard_stack." + info.name)
from ownyard_stack import StackInputs, program
from ownyard_stack.project import load_project
program(StackInputs(project=load_project(Path(sys.argv[2])), mode="base"))
leaked = [m for m, v in sys.modules.items() if v is not None and m.split(".")[0] == "ownyard"]
if leaked:
    raise SystemExit(f"ownyard modules were loaded: {leaked}")
print("imported")
"""


def test_the_vendored_package_imports_with_ownyard_unimportable(
    tmp_path: Path, ejected: Path
) -> None:
    work = tmp_path / "elsewhere"
    work.mkdir()
    done = subprocess.run(
        [sys.executable, "-c", ISOLATED, str(ejected), str(ejected / "ownyard.toml")],
        cwd=work,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "imported"


# rewriting imports


def test_rewrite_maps_the_three_import_shapes() -> None:
    source = (
        "from ownyard.stack import budget, iam\n"
        "from ownyard.stack.naming import Names\n"
        "from ownyard.project import Project\n"
    )
    assert rewrite(source) == (
        "from ownyard_stack import budget, iam\n"
        "from ownyard_stack.naming import Names\n"
        "from ownyard_stack.project import Project\n"
    )


def rewrite(source: str) -> str:
    return eject.rewrite_imports(source)


def test_rewrite_leaves_strings_comments_and_docstrings_alone() -> None:
    source = (
        '"""Mentions `from ownyard.stack import web` and ownyard.project."""\n'
        "# from ownyard.project import Project\n"
        'TEXT = "from ownyard.stack.naming import Names"\n'
        "from ownyard.project import Project  # from ownyard.project import Project\n"
    )
    assert rewrite(source) == source.replace(
        "\nfrom ownyard.project import Project  #", "\nfrom ownyard_stack.project import Project  #"
    )
    assert rewrite(source).count("ownyard_stack") == 1


def test_rewrite_handles_indented_multiline_and_parenthesised_imports() -> None:
    source = (
        "def f():\n"
        "    from ownyard.stack.naming import (\n"
        "        Names,\n"
        "        tags,\n"
        "    )\n"
        "    return Names, tags\n"
    )
    assert rewrite(source) == source.replace("ownyard.stack.naming", "ownyard_stack.naming")


def test_rewrite_touches_only_ownyard_modules() -> None:
    source = (
        "from ownyardx.stack import a\n"
        "from other.ownyard.stack import b\n"
        "from . import c\n"
        "from .project import d\n"
        "import ownyard_stack\n"
    )
    assert rewrite(source) == source


@pytest.mark.parametrize(
    "source",
    [
        "import ownyard\n",
        "import ownyard.stack.web\n",
        "from ownyard import project\n",
        "from ownyard.engine import AwsEngine\n",
        "from ownyard.runner import PROJECT_NAME\n",
    ],
)
def test_rewrite_refuses_an_import_it_cannot_vendor(source: str) -> None:
    with pytest.raises(eject.EjectError, match="cannot vendor"):
        rewrite(source)


# the program, run under Pulumi mocks


def declared(deployed: Deployed) -> dict[tuple[str, str], dict[str, Any]]:
    found = {(r.typ, r.name): dict(r.inputs) for r in deployed.resources}
    assert len(found) == len(deployed.resources), "a logical name was declared twice"
    return found


def run_ejected(out: Path, config: dict[str, str]) -> Deployed:
    def build() -> None:
        pulumi.runtime.set_all_config({f"ownyard:{k}": v for k, v in config.items()})
        runpy.run_path(str(out / "__main__.py"), run_name="__main__")

    deployed = run(build)[0]
    # The program under test is the generated copy, not ownyard.stack.
    assert Path(str(sys.modules["ownyard_stack.program"].__file__)).parent == out / "ownyard_stack"
    return deployed


def ejected_config(project: Project, **extra: str) -> dict[str, str]:
    stack_inputs = inputs("full", project)
    return {
        "project_file": "ownyard.toml",
        "image_uri": str(stack_inputs.image_uri),
        "secret_arns": json.dumps(dict(stack_inputs.secret_arns)),
        **extra,
    }


def snapshot_id(project: Project) -> str:
    return f"{Names.of(project).database_identifier}-final"


EQUIVALENT = [
    # (project, ejected config, StackInputs kwargs that the same run needs on ownyard's side)
    pytest.param(
        make_project(budget=True),
        {"database_final_snapshot": "false"},
        {},
        id="database-secrets-budget-as-ownyard-up-deploys-it",
    ),
    pytest.param(
        make_project(secrets=[], database=False),
        {},
        {},
        id="no-database-no-secrets",
    ),
    pytest.param(
        make_project(),
        {"database_final_snapshot": "false", "database_deletion_protection": "false"},
        {"database_deletion_protection": False},
        id="protection-off",
    ),
    pytest.param(
        make_project(),
        {},
        {"database_final_snapshot_id": snapshot_id(make_project())},
        id="defaults-take-a-final-snapshot",
    ),
]


@pytest.mark.usefixtures("vendored_import")
@pytest.mark.parametrize(("project", "config", "kwargs"), EQUIVALENT)
def test_the_vendored_program_declares_what_ownyard_stack_declares(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    project: Project,
    config: dict[str, str],
    kwargs: dict[str, Any],
) -> None:
    out = eject_to(tmp_path, project)
    original = deploy(inputs("full", project, **kwargs))
    monkeypatch.syspath_prepend(str(out))
    vendored = run_ejected(out, ejected_config(project, **config))
    assert declared(vendored) == declared(original)
    assert len(vendored.resources) > 8


@pytest.mark.usefixtures("vendored_import")
def test_the_defaults_protect_the_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, full_project: Project
) -> None:
    out = eject_to(tmp_path, full_project)
    monkeypatch.syspath_prepend(str(out))
    rds = run_ejected(out, ejected_config(full_project)).one("aws:rds/instance:Instance")
    assert rds.inputs["deletionProtection"] is True
    assert rds.inputs["skipFinalSnapshot"] is False
    assert rds.inputs["finalSnapshotIdentifier"] == snapshot_id(full_project)


@pytest.mark.usefixtures("vendored_import")
def test_the_flags_can_be_turned_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, full_project: Project
) -> None:
    out = eject_to(tmp_path, full_project)
    monkeypatch.syspath_prepend(str(out))
    config = ejected_config(
        full_project, database_deletion_protection="false", database_final_snapshot="false"
    )
    rds = run_ejected(out, config).one("aws:rds/instance:Instance")
    assert rds.inputs["deletionProtection"] is False
    assert rds.inputs["skipFinalSnapshot"] is True


@pytest.mark.usefixtures("vendored_import")
def test_the_program_runs_from_another_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, full_project: Project
) -> None:
    out = eject_to(tmp_path, full_project)
    monkeypatch.syspath_prepend(str(out))
    monkeypatch.chdir(tmp_path / "proj")
    config = ejected_config(full_project, database_final_snapshot="false")
    assert declared(run_ejected(out, config))


BAD_CONFIG = [
    pytest.param({"project_file": None}, "'project_file' is not set", id="no-project-file"),
    pytest.param({"project_file": "missing.toml"}, "not a file", id="project-file-missing"),
    pytest.param({"image_uri": None}, "'image_uri' is not set", id="no-image"),
    pytest.param({"image_uri": "  "}, "'image_uri' is not set", id="blank-image"),
    pytest.param({"secret_arns": None}, "'secret_arns' is not set", id="no-secret-arns"),
    pytest.param({"secret_arns": "{oops"}, "not valid JSON", id="secret-arns-not-json"),
    pytest.param({"secret_arns": '["a"]'}, "must be a JSON object", id="secret-arns-list"),
    pytest.param({"secret_arns": '{"STRIPE_KEY": 5}'}, "must be an ARN", id="secret-arn-not-str"),
    pytest.param({"secret_arns": '{"STRIPE_KEY": "x"}'}, "must be an ARN", id="secret-arn-bad"),
    pytest.param({"secret_arns": "{}"}, "no ARN for: STRIPE_KEY", id="secret-missing"),
    pytest.param(
        {"secret_arns": '{"STRIPE_KEY": "arn:a", "OTHER": "arn:b"}'},
        "names the project does not use: OTHER",
        id="secret-extra",
    ),
    pytest.param(
        {"database_deletion_protection": "maybe"},
        "'database_deletion_protection' must be 'true' or 'false'",
        id="bad-protection-flag",
    ),
    pytest.param(
        {"database_final_snapshot": "1x"},
        "'database_final_snapshot' must be 'true' or 'false'",
        id="bad-snapshot-flag",
    ),
]


@pytest.mark.usefixtures("vendored_import")
@pytest.mark.parametrize(("change", "message"), BAD_CONFIG)
def test_bad_config_stops_with_a_clear_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, str | None],
    message: str,
) -> None:
    project = make_project(secrets=["STRIPE_KEY"])
    out = eject_to(tmp_path, project)
    monkeypatch.syspath_prepend(str(out))
    config: dict[str, str | None] = {
        **ejected_config(project),
        "secret_arns": '{"STRIPE_KEY": "arn:aws:secretsmanager:x"}',
        **change,
    }
    with pytest.raises(pulumi.RunError, match=re.escape(message)):
        run_ejected(out, {k: v for k, v in config.items() if v is not None})


@pytest.mark.usefixtures("vendored_import")
def test_an_invalid_project_file_lists_each_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, full_project: Project
) -> None:
    out = eject_to(tmp_path, full_project)
    (out / "ownyard.toml").write_text(
        tomli_w.dumps({"name": "Bad_Name", "region": "us-east-1", "service": {"web": {"port": 0}}}),
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(out))
    with pytest.raises(pulumi.RunError) as caught:
        run_ejected(out, ejected_config(full_project))
    text = str(caught.value)
    assert "not a valid project file" in text
    assert "name:" in text
    assert "service.web.port:" in text


# the README


def readme_of(tmp_path: Path, project: Project) -> str:
    return (eject_to(tmp_path, project) / "README.md").read_text(encoding="utf-8")


def test_the_readme_covers_state_stack_config_image_and_secrets(
    tmp_path: Path, full_project: Project
) -> None:
    text = readme_of(tmp_path, full_project)
    backend = bootstrap.StateInfo("<account-id>", "us-east-1", "b", "").backend_url
    assert backend == "s3://b"
    assert "pulumi login s3://ownyard-state-<account-id>-us-east-1" in text
    assert (
        bootstrap.bucket_name("<account-id>", "us-east-1") == "ownyard-state-<account-id>-us-east-1"
    )
    assert f"pulumi stack select {full_project.name}" in text
    assert f"The Pulumi project name is `{runner.PROJECT_NAME}`" in text
    assert f"the stack name is `{full_project.name}`" in text
    assert f"awskms://{bootstrap.KMS_ALIAS}?region=us-east-1" in text
    assert "export AWS_REGION=us-east-1" in text
    for key in ("project_file", "image_uri", "secret_arns"):
        assert f"pulumi config set {key} " in text
    assert "docker build --progress=plain --platform linux/amd64 -f Dockerfile" in text
    assert "docker push" in text and "docker tag" in text and "docker login" in text
    assert "aws ecr get-login-password --region us-east-1" in text
    assert "pulumi stack output ecr_repository_url" in text
    assert "--repository-name ownyard-myapp-web" in text
    for secret in ("STRIPE_KEY", "SENTRY_DSN"):
        assert f"aws secretsmanager create-secret --name ownyard/myapp/{secret} " in text
        assert f"describe-secret --secret-id ownyard/myapp/{secret} " in text
    assert "--secret-string '<secret-value>'" in text
    assert "database_deletion_protection" in text and "database_final_snapshot" in text
    assert f"`{Names.of(full_project).database_identifier}-final`" in text


def test_the_readme_warns_against_ownyard_up_and_down(ejected: Path) -> None:
    text = (ejected / "README.md").read_text(encoding="utf-8")
    warning = next(line for line in text.splitlines() if line.startswith("**Do not run"))
    assert "`ownyard up`" in warning and "`ownyard down`" in warning
    assert text.index(warning) < text.index("## 1.")


def test_the_readme_for_a_project_without_database_or_secrets(
    tmp_path: Path, bare_project: Project
) -> None:
    text = readme_of(tmp_path, bare_project)
    assert "pulumi config set secret_arns '{}'" in text
    assert "create-secret" in text  # only the sentence on adding one later
    assert "--secret-string" not in text
    assert "database_final_snapshot" not in text
    assert "deletion protection" not in text
    assert "skipFinalSnapshot" not in text


def test_the_readme_takes_the_dockerfile_and_context_from_the_project(tmp_path: Path) -> None:
    project = Project.model_validate(
        {
            "name": "myapp",
            "region": "eu-west-1",
            "service": {
                "web": {
                    "port": 8000,
                    "dockerfile": "docker/Dockerfile.prod",
                    "context": "services/web",
                }
            },
        }
    )
    text = readme_of(tmp_path, project)
    assert "-f docker/Dockerfile.prod -t ownyard-myapp:build services/web" in text
    assert "pulumi login s3://ownyard-state-<account-id>-eu-west-1" in text
    assert "export AWS_REGION=eu-west-1" in text


def test_the_readme_example_matches_the_engines_docker_flow(ejected: Path) -> None:
    text = (ejected / "README.md").read_text(encoding="utf-8")
    # The engine builds ownyard-<name>:build, tags the image with the first 12 hex characters of
    # its id and pushes <repository>:<tag>.
    assert "-t ownyard-myapp:build" in text
    assert "docker image inspect --format '{{.Id}}' ownyard-myapp:build" in text
    assert "cut -c1-12" in text
    assert 'docker tag ownyard-myapp:build "$IMAGE"' in text


# nothing sensitive is written


@pytest.mark.parametrize("which", ["full_project", "bare_project"])
def test_the_tree_holds_no_account_id_arn_or_credential(
    tmp_path: Path, request: pytest.FixtureRequest, which: str
) -> None:
    out = eject_to(tmp_path, request.getfixturevalue(which))
    patterns = [
        r"\b\d{12}\b",
        r"arn:aws[a-z-]*:[a-z0-9-]+:[a-z0-9-]*:\d",
        r"\b(AKIA|ASIA)[0-9A-Z]{16}\b",
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
        r"\b(?=[A-Za-z0-9/+=]*\d)[A-Za-z0-9/+=]{40}\b",
    ]
    for file in out.rglob("*"):
        if not file.is_file():
            continue
        text = file.read_text(encoding="utf-8")
        for pattern in patterns:
            found = re.search(pattern, text)
            assert found is None, (file.name, pattern, found and found.group())


def test_eject_makes_no_aws_call_and_needs_no_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, full_project: Project
) -> None:
    for var in list(os.environ):
        if var.startswith(("AWS_", "BOTO")):
            monkeypatch.delenv(var)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))

    def no_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("eject must not open a network connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    import boto3

    monkeypatch.setattr(boto3, "client", no_network)
    monkeypatch.setattr(boto3, "resource", no_network)
    monkeypatch.setattr(boto3.session.Session, "client", no_network)
    assert eject_to(tmp_path, full_project).is_dir()


# the command


def invoke(*args: str) -> Result:
    result = cli_runner.invoke(cli.app, list(args))
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    return result


def test_json_output_lists_the_files_relative_to_the_output_directory(tmp_path: Path) -> None:
    path = write_project(tmp_path / "proj", make_project())
    out = tmp_path / "infra"
    result = invoke("--json", "--file", str(path), "eject", "--out", str(out))
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "ok": True,
        "command": "eject",
        "data": {"path": str(out), "files": sorted(EXPECTED_FILES)},
    }
    assert result.stderr == ""
    assert tree(out) == sorted(EXPECTED_FILES)


def test_the_default_output_directory_is_infra(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_project(tmp_path, make_project())
    monkeypatch.chdir(tmp_path)
    result = invoke("--file", str(path), "eject", "--json")
    assert json.loads(result.stdout)["data"]["path"] == "infra"
    assert (tmp_path / "infra" / "Pulumi.yaml").is_file()


def test_a_trailing_slash_on_out_is_not_part_of_the_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_project(tmp_path, make_project())
    monkeypatch.chdir(tmp_path)
    result = invoke("--file", str(path), "--json", "eject", "--out", "infra/")
    assert json.loads(result.stdout)["data"]["path"] == "infra"


def test_human_output_lists_the_files_and_the_next_step(tmp_path: Path) -> None:
    path = write_project(tmp_path / "proj", make_project())
    out = tmp_path / "infra"
    result = invoke("--file", str(path), "eject", "--out", str(out))
    assert result.exit_code == 0
    lines = result.stdout.splitlines()
    assert lines[0] == f"Wrote {len(EXPECTED_FILES)} files to {out}:"
    assert lines[1 : 1 + len(EXPECTED_FILES)] == [f"  {name}" for name in sorted(EXPECTED_FILES)]
    assert f"Next: follow {out / 'README.md'}" in result.stdout
    assert "do not run ownyard up or ownyard down" in result.stdout
    assert result.stderr == ""


def test_a_non_empty_directory_is_refused_and_left_alone(tmp_path: Path) -> None:
    path = write_project(tmp_path / "proj", make_project())
    out = tmp_path / "infra"
    out.mkdir()
    (out / "mine.txt").write_text("keep", encoding="utf-8")
    result = invoke("--json", "--file", str(path), "eject", "--out", str(out))
    assert result.exit_code == 2
    error = json.loads(result.stdout)["error"]
    assert error["code"] == "file_exists"
    assert "--force" in error["message"]
    assert tree(out) == ["mine.txt"]
    human = invoke("--file", str(path), "eject", "--out", str(out))
    assert human.exit_code == 2 and human.stdout == "" and "--force" in human.stderr


def test_an_empty_existing_directory_is_fine(tmp_path: Path) -> None:
    path = write_project(tmp_path / "proj", make_project())
    out = tmp_path / "infra"
    out.mkdir()
    assert invoke("--json", "--file", str(path), "eject", "--out", str(out)).exit_code == 0
    assert tree(out) == sorted(EXPECTED_FILES)


def test_force_overwrites_what_it_writes_and_deletes_nothing(tmp_path: Path) -> None:
    path = write_project(tmp_path / "proj", make_project())
    out = tmp_path / "infra"
    assert invoke("--file", str(path), "eject", "--out", str(out)).exit_code == 0
    (out / "README.md").write_text("old", encoding="utf-8")
    (out / "ownyard_stack" / "web.py").write_text("old", encoding="utf-8")
    (out / "mine.txt").write_text("keep", encoding="utf-8")
    (out / "ownyard_stack" / "extra.py").write_text("keep", encoding="utf-8")
    (out / "venv" / "bin").mkdir(parents=True)
    (out / "venv" / "bin" / "python").write_text("keep", encoding="utf-8")
    (out / "Pulumi.myapp.yaml").write_text("keep", encoding="utf-8")

    result = invoke("--json", "--file", str(path), "eject", "--out", str(out), "--force")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["data"]["files"] == sorted(EXPECTED_FILES)
    assert (out / "README.md").read_text(encoding="utf-8").startswith("# myapp")
    assert "old" not in (out / "ownyard_stack" / "web.py").read_text(encoding="utf-8")[:10]
    kept = ["mine.txt", "ownyard_stack/extra.py", "venv/bin/python", "Pulumi.myapp.yaml"]
    for name in kept:
        assert (out / name).read_text(encoding="utf-8") == "keep", name
    assert tree(out) == sorted([*EXPECTED_FILES, *kept])


def test_an_output_path_that_is_a_file_is_refused(tmp_path: Path) -> None:
    path = write_project(tmp_path / "proj", make_project())
    out = tmp_path / "infra"
    out.write_text("a file", encoding="utf-8")
    for extra in ([], ["--force"]):
        result = invoke("--json", "--file", str(path), "eject", "--out", str(out), *extra)
        assert result.exit_code == 2
        assert json.loads(result.stdout)["error"]["code"] == "file_exists"
    assert out.read_text(encoding="utf-8") == "a file"


def test_a_file_in_the_way_stops_everything_before_anything_is_written(tmp_path: Path) -> None:
    path = write_project(tmp_path / "proj", make_project())
    out = tmp_path / "infra"
    out.mkdir()
    (out / "ownyard_stack").write_text("a file", encoding="utf-8")
    result = invoke("--json", "--file", str(path), "eject", "--out", str(out), "--force")
    assert result.exit_code == 2
    assert json.loads(result.stdout)["error"]["code"] == "file_exists"
    assert tree(out) == ["ownyard_stack"]


def test_a_missing_project_file_fails_like_the_other_commands(tmp_path: Path) -> None:
    out = tmp_path / "infra"
    result = invoke("--json", "--file", str(tmp_path / "nope.toml"), "eject", "--out", str(out))
    assert result.exit_code == 2
    assert json.loads(result.stdout)["error"]["code"] == "file_not_found"
    assert not out.exists()


def test_an_invalid_project_file_fails_like_the_other_commands(tmp_path: Path) -> None:
    path = tmp_path / "ownyard.toml"
    path.write_text(
        tomli_w.dumps({"name": "x", "region": "us-east-1", "service": {"web": {"port": 0}}}),
        encoding="utf-8",
    )
    out = tmp_path / "infra"
    result = invoke("--json", "--file", str(path), "eject", "--out", str(out))
    assert result.exit_code == 2
    error = json.loads(result.stdout)["error"]
    assert error["code"] == "invalid_project"
    assert {d["path"] for d in error["details"]} >= {"name", "service.web.port"}
    assert not out.exists()


def test_the_example_project_ejects_with_its_own_name_and_region(tmp_path: Path) -> None:
    out = tmp_path / "infra"
    assert invoke("--file", str(EXAMPLE), "eject", "--out", str(out)).exit_code == 0
    text = (out / "README.md").read_text(encoding="utf-8")
    assert "pulumi stack select fastapi-postgres" in text
    assert "pulumi login s3://ownyard-state-<account-id>-us-east-1" in text
