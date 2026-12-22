"""Write a standalone Pulumi project that deploys the same resources without ownyard installed.

The project holds a copy of `ownyard.stack` and `ownyard/project.py` as `ownyard_stack/`, read from
the installed package, with only the `ownyard` imports rewritten. Eject makes no AWS call and
writes no account id, no ARN and no secret value.
"""

from __future__ import annotations

import ast
import importlib.metadata
import io
import re
import shlex
import sys
import tokenize
from collections.abc import Callable
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

from ownyard import __version__
from ownyard.bootstrap import KMS_ALIAS, StateInfo, bucket_name
from ownyard.output import EXIT_USAGE, CommandError
from ownyard.project import Project, load_project
from ownyard.runner import PROJECT_NAME
from ownyard.stack.naming import Names

VENDORED_PACKAGE = "ownyard_stack"
_SOURCE_ROOT = "ownyard"
# Names in the README for values eject must not look up.
ACCOUNT_PLACEHOLDER = "<account-id>"
_GITIGNORE = "venv/\n__pycache__/\n"

_MAIN_PY = '''\
"""The Pulumi program for this project, written by `ownyard eject`.

Pulumi config, set with `pulumi config set <key> <value>` (see README.md):
  project_file                  path of ownyard.toml, relative to this directory
  image_uri                     the container image to run
  secret_arns                   JSON object: secret name -> Secrets Manager ARN
  database_deletion_protection  optional, default true
  database_final_snapshot       optional, default true
"""

import json
from pathlib import Path
from typing import NoReturn

import pulumi

from ownyard_stack.naming import Names
from ownyard_stack.program import StackInputs, program
from ownyard_stack.project import ProjectError, load_project

HERE = Path(__file__).resolve().parent


def fail(message: str) -> NoReturn:
    raise pulumi.RunError(message)


def required(config: pulumi.Config, key: str, hint: str) -> str:
    value = config.get(key)
    if value is None or not value.strip():
        fail(f"Pulumi config '{key}' is not set. Run: pulumi config set {key} {hint}")
    return str(value).strip()


def flag(config: pulumi.Config, key: str) -> bool:
    try:
        value = config.get_bool(key)
    except pulumi.ConfigTypeError:
        fail(f"Pulumi config '{key}' must be 'true' or 'false'.")
    return True if value is None else value


def secret_arns(config: pulumi.Config, wanted: list[str]) -> dict[str, str]:
    raw = required(config, "secret_arns", "'{}'  (a JSON object; '{}' when there are no secrets)")
    try:
        arns = json.loads(raw)
    except json.JSONDecodeError as exc:
        fail(f"Pulumi config 'secret_arns' is not valid JSON: {exc}")
    if not isinstance(arns, dict):
        fail("Pulumi config 'secret_arns' must be a JSON object of secret name to ARN.")
    for name, arn in arns.items():
        if not isinstance(arn, str) or not arn.startswith("arn:"):
            fail(f"Pulumi config 'secret_arns': the value for '{name}' must be an ARN string.")
    missing = [name for name in wanted if name not in arns]
    extra = sorted(set(arns) - set(wanted))
    if missing:
        fail(f"Pulumi config 'secret_arns' has no ARN for: {', '.join(missing)}")
    if extra:
        fail(f"Pulumi config 'secret_arns' has names the project does not use: {', '.join(extra)}")
    return dict(arns)


def main() -> None:
    config = pulumi.Config()
    key = "project_file"
    file_name = required(config, key, "ownyard.toml")
    path = HERE / file_name
    if not path.is_file():
        fail(f"Pulumi config '{key}' points to {path}, which is not a file.")
    try:
        project = load_project(path)
    except ProjectError as exc:
        lines = [f"{p.path}: {p.message}" if p.path else p.message for p in exc.problems]
        fail(f"{path} is not a valid project file:\\n  - " + "\\n  - ".join(lines))
    image_uri = required(config, "image_uri", "<image-uri>")
    service = next(iter(project.service.values()))
    arns = secret_arns(config, list(service.secrets))
    protection = flag(config, "database_deletion_protection")
    snapshot = flag(config, "database_final_snapshot")
    snapshot_id = None
    if snapshot and project.database:
        snapshot_id = f"{Names.of(project).database_identifier}-final"
    inputs = StackInputs(
        project=project,
        mode="full",
        image_uri=image_uri,
        secret_arns=arns,
        database_deletion_protection=protection,
        database_final_snapshot_id=snapshot_id,
    )
    try:
        run = program(inputs)
    except ValueError as exc:
        fail(str(exc))
    run()


main()
'''


class EjectError(RuntimeError):
    """The installed ownyard package cannot be vendored as it is."""


@dataclass(frozen=True)
class EjectResult:
    path: str
    files: list[str]

    def to_dict(self) -> dict[str, object]:
        return {"path": self.path, "files": self.files}


def _vendored_module(module: str) -> str | None:
    """The module an `ownyard` import becomes in the standalone project, or None to leave it."""
    if module == "ownyard.project":
        return f"{VENDORED_PACKAGE}.project"
    if module == "ownyard.stack" or module.startswith("ownyard.stack."):
        return VENDORED_PACKAGE + module.removeprefix("ownyard.stack")
    return None


def _is_ownyard(module: str) -> bool:
    return module == _SOURCE_ROOT or module.startswith(f"{_SOURCE_ROOT}.")


def rewrite_imports(source: str, filename: str = "<source>") -> str:
    """Point `from ownyard.stack...` and `from ownyard.project` at the vendored package.

    Imports are found in the syntax tree and replaced by position, so strings, comments and
    docstrings that mention the same text are left alone. Any other import of `ownyard` raises.
    """
    tree = ast.parse(source, filename=filename)
    tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    starts = [0]
    for line in source.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))

    def offset(pos: tuple[int, int]) -> int:
        return starts[pos[0] - 1] + pos[1]

    edits: list[tuple[int, int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_ownyard(alias.name):
                    raise EjectError(
                        f"{filename}:{node.lineno}: cannot vendor 'import {alias.name}'"
                    )
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if not _is_ownyard(node.module):
                continue
            new = _vendored_module(node.module)
            if new is None:
                raise EjectError(f"{filename}:{node.lineno}: cannot vendor 'from {node.module}'")
            edits.append((*_module_span(tokens, node, filename, offset), new))
    for start, end, new in sorted(edits, reverse=True):
        source = source[:start] + new + source[end:]
    return source


def _module_span(
    tokens: list[tokenize.TokenInfo],
    node: ast.ImportFrom,
    filename: str,
    offset: Callable[[tuple[int, int]], int],
) -> tuple[int, int]:
    """Start and end offsets of the module name in a `from <module> import ...` statement."""
    where = (node.lineno, node.col_offset)
    at = next((i for i, t in enumerate(tokens) if t.start == where and t.string == "from"), None)
    if at is None:
        raise EjectError(f"{filename}:{node.lineno}: cannot locate the import statement")
    module: list[tokenize.TokenInfo] = []
    for tok in tokens[at + 1 :]:
        if tok.type in (tokenize.NL, tokenize.COMMENT):
            continue
        if tok.type == tokenize.NAME and tok.string == "import":
            break
        module.append(tok)
    if not module or "".join(t.string for t in module) != node.module:
        raise EjectError(f"{filename}:{node.lineno}: cannot locate the module name")
    return offset(module[0].start), offset(module[-1].end)


def vendored_sources() -> dict[str, str]:
    """Every file of `ownyard_stack/`, keyed by its path inside it, imports rewritten."""
    stack_dir = resources.files("ownyard.stack")
    found = {
        entry.name: entry.read_text(encoding="utf-8")
        for entry in stack_dir.iterdir()
        if entry.is_file() and entry.name.endswith(".py")
    }
    if "__init__.py" not in found:
        raise EjectError("the installed ownyard.stack package has no __init__.py")
    found["project.py"] = resources.files("ownyard").joinpath("project.py").read_text("utf-8")
    vendored = {
        f"{VENDORED_PACKAGE}/{name}": rewrite_imports(text, f"{VENDORED_PACKAGE}/{name}")
        for name, text in sorted(found.items())
    }
    for path, text in vendored.items():
        if _SOURCE_ROOT in _imported_roots(text):
            raise EjectError(f"{path} still imports {_SOURCE_ROOT} after rewriting")
    return vendored


def _imported_roots(source: str) -> set[str]:
    roots: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
    return roots


def requirements(python_sources: dict[str, str]) -> str:
    """`name==version` for each third-party package the generated Python files import."""
    roots: set[str] = set()
    for source in python_sources.values():
        roots |= _imported_roots(source)
    roots -= set(sys.stdlib_module_names) | {VENDORED_PACKAGE}
    owners = importlib.metadata.packages_distributions()
    pins: dict[str, str] = {}
    for root in sorted(roots):
        dists = owners.get(root, [])
        if len(dists) != 1:
            raise EjectError(f"cannot tell which installed package provides '{root}': {dists}")
        pins[re.sub(r"[-_.]+", "-", dists[0]).lower()] = importlib.metadata.version(dists[0])
    return "".join(f"{name}=={pins[name]}\n" for name in sorted(pins))


def _backend_url_and_provider(project: Project) -> tuple[str, str]:
    # The engine's own formatting, with the account id left as a placeholder.
    state = StateInfo(
        account_id=ACCOUNT_PLACEHOLDER,
        region=project.region,
        bucket=bucket_name(ACCOUNT_PLACEHOLDER, project.region),
        key_arn="",
    )
    return state.backend_url, state.secrets_provider


def pulumi_yaml(project: Project) -> str:
    return (
        f"name: {PROJECT_NAME}\n"
        f"description: {project.name}, ejected from ownyard\n"
        "runtime:\n"
        "  name: python\n"
        "  options:\n"
        "    virtualenv: venv\n"
    )


def readme(project: Project) -> str:
    service_key, service = next(iter(project.service.items()))
    names = Names.of(project)
    backend, provider = _backend_url_and_provider(project)
    name, region = project.name, project.region
    tag_local = f"ownyard-{name}:build"
    has_database = bool(project.database)
    dockerfile = shlex.quote(service.dockerfile)
    context = shlex.quote(service.context)

    if service.secrets:
        pairs = ", ".join(f'"{n}": "<arn-of-ownyard/{name}/{n}>"' for n in service.secrets)
        arns_value = f"'{{{pairs}}}'"
        secrets_section = [
            "## 5. Secrets",
            "",
            f"Your secrets live in AWS Secrets Manager as `ownyard/{name}/<NAME>`. "
            "They belong to you, not to the stack: Pulumi only reads their ARNs.",
            "If one does not exist yet, create it (the value is a placeholder here):",
            "",
            "```",
        ]
        for secret in service.secrets:
            secrets_section.append(
                f"aws secretsmanager create-secret --name ownyard/{name}/{secret} "
                f"--secret-string '<secret-value>' --region {region}"
            )
        secrets_section += [
            "```",
            "",
            "Then look up each ARN and put them in `secret_arns` (step 3):",
            "",
            "```",
        ]
        for secret in service.secrets:
            secrets_section.append(
                f"aws secretsmanager describe-secret --secret-id ownyard/{name}/{secret} "
                f"--region {region} --query ARN --output text"
            )
        secrets_section += ["```", ""]
    else:
        arns_value = "'{}'"
        secrets_section = [
            "## 5. Secrets",
            "",
            "This project lists no secrets, so `secret_arns` is `{}`. To add one later, add its "
            f"name to `secrets` in `ownyard.toml`, create `ownyard/{name}/<NAME>` in Secrets "
            "Manager with `aws secretsmanager create-secret`, and add its ARN to `secret_arns`.",
            "",
        ]

    lines = [
        f"# {name}: standalone Pulumi project",
        "",
        f"Written by `ownyard eject` (ownyard {__version__}). It deploys what `ownyard up` "
        "deployed, with plain Pulumi, and needs no ownyard installation. "
        "`ownyard_stack/` is a copy of ownyard's Pulumi program with only its imports changed. "
        "It is yours to read and edit.",
        "",
        "## Read this first",
        "",
        "**Do not run `ownyard up` or `ownyard down` for this project after you start using this "
        "directory.** They would keep applying ownyard's own copy of the program to the same "
        "stack, and `ownyard down` would destroy what your program manages. From here on use "
        "`pulumi up` and `pulumi destroy` in this directory only.",
        "",
        "You need: the Pulumi CLI, Python 3.11 or newer, Docker, the AWS CLI, and AWS credentials "
        "for the account that holds the state.",
        "",
        "## 1. Use the existing state",
        "",
        "ownyard keeps its state in an S3 bucket in your account and encrypts Pulumi secrets "
        f"with a KMS key. The Pulumi project name is `{PROJECT_NAME}` (see `Pulumi.yaml`) and the "
        f"stack name is `{name}`, the same as the project name in `ownyard.toml`. "
        "Together they select the stack ownyard created, so every resource is adopted and "
        "nothing is recreated.",
        "",
        f"Replace `{ACCOUNT_PLACEHOLDER}` with your AWS account id "
        "(`aws sts get-caller-identity --query Account --output text`).",
        "",
        "```",
        f"export AWS_REGION={region}",
        f"pulumi login {backend}",
        f"pulumi stack select {name}",
        "```",
        "",
        f"Do not run `pulumi stack init {name}`: a new stack of that name starts empty and would "
        "try to create everything again.",
        "",
        f"The stack's secrets provider is `{provider}`. The stack records it in its state, so "
        "Pulumi uses it without being told. Your AWS identity needs `kms:Decrypt` and "
        f"`kms:GenerateDataKey` on the key behind `{KMS_ALIAS}`. If Pulumi asks for a passphrase, "
        "stop: it is not using that key.",
        "",
        "## 2. Python environment",
        "",
        "`Pulumi.yaml` asks Pulumi to create `venv/` here and install `requirements.txt` (the "
        "exact versions ownyard ran with) on the first `pulumi` command that runs the program.",
        "",
        "## 3. Config",
        "",
        "Set the three values the program reads. Replace `<image-uri>` after step 4"
        + (" and each `<arn-of-...>` after step 5." if service.secrets else "."),
        "",
        "```",
        "pulumi config set project_file ownyard.toml",
        "pulumi config set image_uri <image-uri>",
        f"pulumi config set secret_arns {arns_value}",
        "```",
        "",
        "`project_file` is relative to this directory. `image_uri` is the full image reference "
        "including its tag. `secret_arns` is a JSON object of secret name to ARN.",
        "",
    ]
    if has_database:
        lines += [
            "Two optional switches protect the database. Both default to `true`:",
            "",
            "```",
            "pulumi config set database_deletion_protection true",
            "pulumi config set database_final_snapshot true",
            "```",
            "",
            f"With `database_final_snapshot` on, deleting the database takes a snapshot named "
            f"`{names.database_identifier}-final`. RDS refuses to reuse a snapshot name, so "
            "delete the old snapshot before a second delete, or set the switch to `false`.",
            "",
            "`pulumi destroy` cannot delete the database while deletion protection is on. To "
            "delete it, set `database_deletion_protection` to `false` and run `pulumi up` first.",
            "",
        ]
    lines += [
        "## 4. Build and push the image",
        "",
        "First, in this directory, read the repository URL ownyard created:",
        "",
        "```",
        "REPO=$(pulumi stack output ecr_repository_url)",
        "```",
        "",
        "Then, in the directory that holds `ownyard.toml` and "
        f"`{service.dockerfile}`, run the commands ownyard runs to build the image:",
        "",
        "```",
        f"docker build --progress=plain --platform linux/amd64 -f {dockerfile} -t {tag_local} "
        f"{context}",
        f"IMAGE_ID=$(docker image inspect --format '{{{{.Id}}}}' {tag_local})",
        'TAG=$(printf "%s" "${IMAGE_ID#sha256:}" | cut -c1-12)',
        'IMAGE="$REPO:$TAG"',
        "```",
        "",
        "Log in to ECR with a temporary Docker config, so the registry token stays out of your "
        "own `~/.docker`:",
        "",
        "```",
        'export DOCKER_HOST="${DOCKER_HOST:-$(docker context inspect --format '
        "'{{.Endpoints.docker.Host}}')}\"",
        'export DOCKER_CONFIG="$(mktemp -d)"',
        f"aws ecr get-login-password --region {region} | "
        'docker login --username AWS --password-stdin "${REPO%%/*}"',
        f'docker tag {tag_local} "$IMAGE"',
        'docker push "$IMAGE"',
        'echo "$IMAGE"',
        "```",
        "",
        "Use the printed image as `image_uri` in step 3. A different image from the one running "
        "now is deployed by the next `pulumi up`. To keep the running image, set `image_uri` to "
        "its tag; list the tags with "
        f"`aws ecr describe-images --repository-name {names.ecr_repository} "
        f"--region {region}`.",
        "",
        *secrets_section,
        "## 6. Preview, then deploy",
        "",
        "```",
        "pulumi preview",
        "pulumi up",
        "```",
        "",
        "Read the preview before you run `pulumi up`. For a stack ownyard deployed, it should "
        "show no creates, deletes or replacements"
        + (
            ", except one in-place update of the database (`aws:rds/instance:Instance`, "
            "`database`) that sets `skipFinalSnapshot` and `finalSnapshotIdentifier`; "
            "it changes only what Pulumi records for a later delete. To avoid even that, set "
            "`database_final_snapshot` to `false`."
            if has_database
            else "."
        ),
        "",
        "If it shows a replacement or a create for a resource that already exists, stop: "
        "the stack or a config value is not the one ownyard used.",
        "",
        "## Files",
        "",
        "- `Pulumi.yaml`: the Pulumi project.",
        "- `__main__.py`: reads the config and calls the program in `full` mode.",
        "- `ownyard_stack/`: the program (`project.py` is the project file model).",
        "- `ownyard.toml`: a copy of your project file.",
        "- `requirements.txt`: the package versions ownyard was installed with.",
        "",
        "`pulumi destroy` removes what this stack manages. It never removes the state bucket, "
        "the KMS key or your Secrets Manager secrets.",
        "",
    ]
    return "\n".join(lines)


def build_files(project: Project, project_file_text: str) -> dict[str, str]:
    """Every file of the standalone project, keyed by path relative to the output directory."""
    python = {"__main__.py": _MAIN_PY, **vendored_sources()}
    files = {
        ".gitignore": _GITIGNORE,
        "Pulumi.yaml": pulumi_yaml(project),
        "README.md": readme(project),
        "ownyard.toml": project_file_text,
        "requirements.txt": requirements(python),
        **python,
    }
    return dict(sorted(files.items()))


def _refuse(message: str) -> CommandError:
    return CommandError("file_exists", message, exit_code=EXIT_USAGE)


def eject_project(project_file: Path, out_dir: Path, *, force: bool = False) -> EjectResult:
    project = load_project(project_file)
    text = project_file.read_text(encoding="utf-8")
    if out_dir.exists() and not out_dir.is_dir():
        raise _refuse(f"{out_dir} exists and is not a directory")
    if out_dir.is_dir() and any(out_dir.iterdir()) and not force:
        raise _refuse(f"{out_dir} is not empty; use --force to overwrite the files eject writes")
    files = build_files(project, text)
    for rel in files:
        target = out_dir / rel
        if target.exists() and not target.is_file():
            raise _refuse(f"cannot write {target}: it is not a file")
        for parent in target.parents:
            if parent.exists() and not parent.is_dir():
                raise _refuse(f"cannot write {target}: {parent} is not a directory")
    for rel, content in files.items():
        target = out_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return EjectResult(path=str(out_dir), files=sorted(files))
