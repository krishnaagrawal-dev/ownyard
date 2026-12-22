# ownyard design (v0.1 probe)

One sentence: Railway's workflow on your own AWS account, with no platform, no account and no markup.

This document is the contract between the chunks of work. If something here is wrong or cannot be built, stop and say so; do not work around it silently.

## Design rules

1. **Nothing hosted, ever.** No backend, no telemetry, no GitHub App. Everything runs on the user's machine or in the user's AWS account.
2. **AWS only.**
3. **Railway-shaped, not Compose-shaped.** Input is `ownyard.toml`, produced by hand, by `ownyard init`, or by `ownyard import railway`.
4. **Nothing paywalled.** Postgres is in the first release.
5. **Safe teardown.** `down` deletes a database only when told to with an explicit flag, and takes a final snapshot unless told not to with a second one.
6. **Honest costs.** A cost estimate is shown before every deploy.
7. **Every command has `--json`.** A coding agent must be able to drive the tool without parsing prose.

## Scope of v0.1

In: one web service built from a Dockerfile, at most one Postgres database, `init`, `validate`, `plan`, `up`, `down`, `status`, `logs`, `import railway`, `eject`.

Out: workers, cron, Redis, builds without a Dockerfile, custom domains, CI deploys, preview environments, more than one environment.

## Toolchain

- Python 3.11 or newer. `src/` layout, package `ownyard`. Build backend: hatchling. Dependency and venv management: `uv`.
- CLI: `typer`. Config model: `pydantic` v2. TOML: `tomllib` to read, `tomli-w` to write.
- Infrastructure: `pulumi` (Automation API) and `pulumi-aws` 7.x. AWS calls outside Pulumi: `boto3`.
- Tests: `pytest`. Lint and format: `ruff`. Types: `mypy --strict` on `src/`.
- This machine has a package firewall that hides very new package versions. If an install fails with a 403 or "no versions available", stop and report it. Do not switch registries, disable TLS checks or fetch tarballs by hand.

## Layout

```
src/ownyard/
  __init__.py        version
  cli.py             typer app; one function per command; no business logic
  output.py          human and JSON rendering, error type, exit codes
  project.py         ownyard.toml model, load, validate, write
  engine_api.py      Engine protocol and result dataclasses (the seam between CLI and infrastructure)
  engine.py          Pulumi Automation API implementation of Engine
  bootstrap.py       state bucket and KMS key, created on first run with boto3
  build.py           docker build and push to ECR
  stack/             Pulumi program: network.py, iam.py, web.py, postgres.py, budget.py, program.py
  cost.py            monthly cost estimate from a Project
  importers/railway.py
  eject.py
skill/SKILL.md
examples/fastapi-postgres/
tests/unit/  tests/e2e/
```

## `ownyard.toml`

```toml
name = "myapp"            # required; ^[a-z][a-z0-9-]{1,22}[a-z0-9]$
region = "us-east-1"      # required; an AWS region name

[budget]                  # optional
monthly_usd = 60          # > 0
alert_email = "me@example.com"

[service.web]             # exactly one service in v0.1; the key is its name
type = "web"              # only "web" in v0.1
dockerfile = "Dockerfile" # relative to the directory holding ownyard.toml
context = "."
port = 8000               # 1..65535
health_check_path = "/health"   # must start with "/"
cpu = 256                 # one of 256, 512, 1024, 2048, 4096
memory = 512              # MiB; must be a valid Fargate pairing for the cpu value
min_instances = 1         # >= 1
max_instances = 2         # >= min_instances, <= 20
env = { LOG_LEVEL = "info" }    # plain values; keys ^[A-Z_][A-Z0-9_]*$
secrets = ["STRIPE_KEY"]        # names only; values live in AWS Secrets Manager

[database.main]           # optional; at most one in v0.1
engine = "postgres"       # only "postgres" in v0.1
version = "16"
instance = "db.t4g.micro"
storage_gb = 20           # 20..1000
env_var = "DATABASE_URL"  # injected into every service as a secret
```

Rules:
- Unknown keys are an error that names the key and its location.
- Service and database keys (the `web` in `[service.web]`) match `^[a-z]([a-z0-9-]{0,14}[a-z0-9])?$`. They end up in AWS resource names.
- `dockerfile` and `context` are relative paths that stay inside the project directory: not absolute, and no `..` segment.
- A secret name must not also appear in `env`, and must not equal the database `env_var`. Secret names are unique.
- The database `env_var` must not be a key in any service's `env`.
- Database `version` matches `^[0-9]+(\.[0-9]+)?$`. Database `instance` starts with `db.`.
- Valid cpu and memory pairings: 256 → 512, 1024, 2048; 512 → 1024..4096; 1024 → 2048..8192; 2048 → 4096..8192; 4096 → 8192. All in 1024 steps except the 256 row. Memory stops at 8192 because the AWS provider documents 512 to 8192 for Express Mode; larger Fargate sizes are not offered until that is checked on a real account.
- Validation collects every problem and reports them all at once, each with a TOML path such as `service.web.port`.

## CLI

| Command | What it does |
|---|---|
| `ownyard init` | Write a starter `ownyard.toml`. Refuses to overwrite unless `--force`. |
| `ownyard validate` | Load and validate the file. |
| `ownyard plan` | Show what `up` would change and the cost estimate. Changes nothing and never asks. |
| `ownyard up [--yes]` | Show the plan and cost estimate, ask to confirm (skipped with `--yes`), build, deploy, print the URL. |
| `ownyard down [--yes] [--delete-database] [--no-final-snapshot]` | Remove the service and everything around it. Without `--delete-database` the database keeps running, keeps costing money, and is listed under "kept" with that warning. With it, the database is deleted after a final snapshot, unless `--no-final-snapshot` is also given. `--no-final-snapshot` without `--delete-database` is a usage error. |
| `ownyard status` | Service URL, running and desired task counts, database status. |
| `ownyard logs [--follow] [--since 10m]` | Service logs. `--follow` with `--json` is a usage error, because a stream is not one object. |
| `ownyard import railway` | Build an `ownyard.toml` from a Railway project. See "Import from Railway". |
| `ownyard eject [--out infra/]` | Write a standalone Pulumi project. See "Eject". |

Global options: `--file PATH` (default `./ownyard.toml`), `--json`.

### Output contract

- Human mode: plain text on stdout, errors on stderr.
- JSON mode: exactly one JSON object on stdout and nothing else on stdout. Progress goes to stderr.
  - Success: `{"ok": true, "command": "<name>", "data": {...}}`
  - Failure: `{"ok": false, "command": "<name>", "error": {"code": "<snake_case>", "message": "...", "details": [...]}}`
- `details` is always a list of objects: `{"message": "..."}`, plus `"path": "service.web.port"` when the problem is tied to a place in the project file. Never bare strings.
- Exit codes: 0 success; 1 unexpected error; 2 usage or validation error; 3 AWS or deploy error; 4 the user declined a confirmation.
- In JSON mode a command that needs confirmation and was not given `--yes` fails with code `confirmation_required` and exit 4. It never prompts. Its `details` carry the plan summary; an agent that wants the full plan runs `ownyard plan --json` first.
- Error codes raised by the CLI itself: `invalid_project`, `file_not_found`, `file_unreadable`, `file_exists`, `invalid_usage`, `confirmation_required`, `declined`, `not_implemented`, `unexpected_error`. Engine codes pass through unchanged.
- `--file` and `--json` are accepted before or after the command name.
- Known limit: an unknown option or a missing option value is rejected by the argument parser before any command runs. That error is plain text on stderr with exit 2, even with `--json`.
- With `OWNYARD_DEBUG=1` an unexpected error also prints its traceback to stderr.

## Engine seam (`engine_api.py`)

`cli.py` depends only on this protocol. Unit tests use a fake.

```python
class Engine(Protocol):
    def plan(self, project: Project, project_dir: Path) -> PlanResult: ...
    def up(
        self, project: Project, project_dir: Path, on_event: Callable[[str], None]
    ) -> UpResult: ...
    def down(
        self,
        project: Project,
        *,
        delete_database: bool,
        final_snapshot: bool,
        on_event: Callable[[str], None],
    ) -> DownResult: ...
    def status(self, project: Project) -> StatusResult: ...
    def logs(self, project: Project, *, follow: bool, since: timedelta) -> Iterator[LogLine]: ...
```

Result dataclasses are frozen and JSON-serialisable:
- `PlanResult(creates: int, updates: int, deletes: int, resources: list[str], monthly_cost: CostEstimate)`
- `PlanResult`, `UpResult`, `DownResult` and `StatusResult` also carry `account_id: str` and `identity: str`; see "Account visibility".
- `UpResult(url: str, service_arn: str, image: str, database_endpoint: str | None, duration_seconds: float)`
- `DownResult(removed: int, snapshot_id: str | None, kept: list[str])`
- `StatusResult(deployed: bool, url: str | None, running: int, desired: int, database_status: str | None)`
- `LogLine(timestamp: datetime, stream: str, message: str)`
- `CostEstimate(items: list[CostItem], total_usd: float)`, `CostItem(name: str, monthly_usd: float, note: str)`

`EngineError(code: str, message: str, details: list[str])` is the only exception an Engine may raise.

## Infrastructure

Facts verified on 2026-12-22:
- `pulumi_aws.ecs.ExpressGatewayService` exists in pulumi-aws 7.58.0. Inputs include `primary_container` (`image`, `container_port`, `environments` as `[{name, value}]`, `secrets` as `[{name, value_from}]`, `aws_logs_configurations` as `[{log_group, ...}]`), `execution_role_arn`, `infrastructure_role_arn`, `health_check_path`, `cluster`, `cpu`, `memory` (strings), `network_configurations` (`security_groups`, `subnets`), `scaling_targets` (`min_task_count`, `max_task_count`, `auto_scaling_metric`, `auto_scaling_target_value`), `service_name`.
- AWS managed policies: `AmazonECSTaskExecutionRolePolicy` for the execution role and `AmazonECSInfrastructureRoleforExpressGatewayServices` for the infrastructure role.
- With no subnets given, Express Mode uses the default public subnets of the default VPC. Up to 25 Express services in one VPC share a load balancer.

Still to verify against the provider schema while building: exact field names and types of the nested inputs, the output that holds the public URL, and the trust policy principals for both roles.

Decisions:
- **State.** One S3 bucket per account and region, `ownyard-state-<account-id>-<region>`: versioned, encrypted, all public access blocked. Pulumi backend URL `s3://<bucket>`. Secrets provider `awskms://alias/ownyard-state?region=<region>`. Both are created by `bootstrap.py` on first use and are never deleted by `down`.
- **Stack naming.** Pulumi project `ownyard`, stack name = project `name`.
- **Tags.** Every resource carries `ownyard:project=<name>` and `ownyard:managed=true`, through provider default tags.
- **Network.** The default VPC and its default subnets, looked up, not created. The service uses exactly two of them (the first two by subnet id), because every load balancer zone costs a public IPv4 address and the cost estimate assumes two. If there is no default VPC, fail with `EngineError("no_default_vpc", ...)` and say how to create one.
- **Service.** One ECR repository (scan on push, immutable tags off, lifecycle rule keeping the last 10 images). One CloudWatch log group with 30-day retention. One security group for the service. One ECS cluster named `ownyard-<project>`, so nothing depends on a shared `default` cluster. One `ExpressGatewayService` in that cluster.
- **IAM.** Execution role with the managed policy plus read access to exactly the secrets this project uses. Infrastructure role with the managed policy. A task role with no permissions.
- **Database.** `aws.rds.Instance`: not publicly accessible, storage encrypted, its own security group allowing 5432 only from the service security group, `deletion_protection=True`, `skip_final_snapshot=False`, 7-day backups. The master password is generated with `pulumi_random` and stored only in Pulumi's encrypted state and in a Secrets Manager secret that holds the full connection URL; the service reads it through `secrets`.
- **User secrets.** They belong to the user, not to the stack. Each name in `secrets` refers to a Secrets Manager secret called `ownyard/<project>/<NAME>` that the user creates. The engine looks each one up with `DescribeSecret` (it never reads a value) and passes the ARNs to the stack. `up` fails with `missing_secret_values` before anything is built when a secret does not exist, has no current value, or is scheduled for deletion, and lists a ready-to-run command for each. Secrets can be added to a deployed project at any time. `down` never deletes them: they are listed in `kept` with the command to delete each one.
- **Budget.** If `[budget]` is present, an `aws.budgets.Budget` for the whole account, with email alerts at 80% and 100% of `monthly_usd`. It belongs to `base`, so it keeps alerting after a `down` that leaves the database running. It is not filtered on the project tag: a tag filter matches nothing until the tag is activated as a cost allocation tag in Billing, which would make the alert fail silently.
- **Build.** `docker build --platform linux/amd64` then push to the project's ECR repository, tagged with the first 12 hex characters of the local image id. The ECR login and the push use a temporary docker config directory, so the registry token never lands in the user's own docker config. Build and push output is streamed to the progress channel line by line.
- **`down`.** Turn off deletion protection only when `--delete-database` is given. Without it, the database and its security group stay and are listed in `DownResult.kept`.

## Stack seam (`stack/program.py`)

`engine.py` and `stack/` are built by different people. This is the contract between them.

```python
Mode = Literal["base", "database_only", "full"]

@dataclass(frozen=True)
class StackInputs:
    project: Project
    mode: Mode
    image_uri: str | None = None                  # required when mode == "full"
    secret_arns: Mapping[str, str] = field(default_factory=dict)  # user secret name -> ARN; every name in `secrets` is required in "full"
    database_deletion_protection: bool = True
    database_final_snapshot_id: str | None = None # None means skip the final snapshot

def program(inputs: StackInputs) -> Callable[[], None]: ...   # a Pulumi inline program
```

What each mode creates. A later mode always includes the earlier ones, so moving between modes with `up` adds or removes exactly the difference.

| Mode | Resources |
|---|---|
| `base` | ECR repository with its lifecycle policy, CloudWatch log group, and the budget when `[budget]` is set |
| `database_only` | `base`, plus (when the project has a database) the database security group, random master password, RDS instance, and the Secrets Manager secret holding the connection URL |
| `full` | `database_only`, plus the service security group, the three IAM roles, the ECS cluster and the Express service |

The database security group's ingress rule from the service security group belongs to `full`, as its own rule resource, so `database_only` does not depend on the service.

Stack outputs, always exported, `None` when the resource is not part of the mode:

| Output | Value |
|---|---|
| `ecr_repository_url` | Repository URL without a tag |
| `log_group` | Log group name |
| `url` | Public HTTPS URL of the service, from the Express service's `ingress_paths` |
| `service_arn`, `service_name`, `cluster` | From the Express service |
| `database_endpoint` | `host:port` |
| `database_identifier` | RDS instance identifier |

Verified in pulumi-aws 7.58.0: `ExpressGatewayService` has the outputs `ingress_paths`, `service_arn`, `service_name`, `cluster`, and the inputs `task_role_arn`, `tags`, `wait_for_steady_state`.

Naming: every physical name is `ownyard-<project>` or starts with `ownyard-<project>-`, except the database connection secret, which is `ownyard/<project>/database-<database key>`. Names with length limits are truncated deterministically.

## How the engine uses the stack

- **Runner seam.** `engine.py` never calls the Pulumi Automation API directly. It goes through a small `StackRunner` protocol (`preview(inputs)`, `up(inputs, on_event)`, `destroy(on_event)`, `outputs()`, `resources()`, `remove()`), with `PulumiStackRunner` as the real implementation. Unit tests use a fake runner. In the same way `build.py` takes an injectable command runner, and every boto3 client is passed in or created by one factory.
- **`plan`.** Preview in `full` mode with the placeholder image `"(built during up)"`. If the state bucket does not exist yet, preview against an empty local file backend in a temporary directory, so `plan` creates nothing in AWS. Cost comes from `cost.estimate(project)`.
- **`up`.**
  1. Bootstrap state.
  2. Look up every user secret. If any is missing, has no value or is scheduled for deletion, raise `missing_secret_values` with one command per secret: `aws secretsmanager create-secret --name ...` when it does not exist, `put-secret-value` when it has no value, `restore-secret` when it is scheduled for deletion. Values are shown as a placeholder.
  3. If the stack has no image repository yet, `up` in `base` mode. Never run `base` over a stack that already has one: it would delete the service and the database.
  4. Build and push the image.
  5. `up` in `full` mode with the image URI and the secret ARNs.
  6. Read outputs and return `UpResult`.
- **`plan`** uses the real ARN of each user secret that exists and a placeholder for the others, and never fails because a secret is missing.
- **`down` without `--delete-database`.** If the project has a database: `up` in `database_only` mode. `kept` lists every resource still in the stack afterwards, read from the stack itself and not from a hard-coded list: the database, its security group and connection secret, and also the image repository and the log group, which belong to `base`. Otherwise destroy everything and remove the stack.
- **`down --delete-database`.** `up` in `database_only` mode with `database_deletion_protection=False` and the snapshot choice applied, then destroy and remove the stack. The final snapshot id is `ownyard-<project>-<database key>-final-<UTC yyyymmddhhmmss>` and is returned in `DownResult.snapshot_id`.
- **Always kept by `down`:** the state bucket, the KMS key and the user's secrets, listed in `kept`. Each user secret is listed with the `aws secretsmanager delete-secret` command that removes it.
- **`status`.** Stack outputs plus `ecs:DescribeServices` and `rds:DescribeDBInstances`. A missing stack is `deployed=False`, not an error.
- **`logs`.** `logs:FilterLogEvents` on the log group; `follow` polls every 2 seconds.
- **Errors.** Every failure leaves the engine as an `EngineError` with a stable code: `no_credentials`, `no_default_vpc`, `docker_unavailable`, `build_failed`, `push_failed`, `missing_secret_values`, `deploy_failed`, `not_deployed`, `aws_error`. Messages never contain credentials.
- **Credentials.** The default boto3 chain. The tool never reads, stores or prints keys.

## Account visibility

Deploying into the wrong AWS account is an expensive mistake, so every command says which account it is using before it changes anything.

- The engine makes one `sts:GetCallerIdentity` call per command and reports the account id and the caller ARN.
- `PlanResult`, `UpResult`, `DownResult` and `StatusResult` carry `account_id` and `identity` (the caller ARN) on every path, including "nothing deployed" and "no state". The JSON output includes both.
- `plan` and the `up` confirmation start with `AWS account <id> as <arn>, region <region>`.
- `up` and `down` emit that same line as their first progress event, before any step.
- `down` asks the engine `whoami(project)` before its confirmation, so the prompt names the account and its `confirmation_required` details start with the account line.
- The caller ARN is not a secret and is never redacted. It can contain a session name.

`runner.py` sets `GRPC_VERBOSITY=ERROR`, unless the user has set it, before Pulumi is imported. This silences an informational line the Python gRPC library prints on every fork during a Pulumi run.

## Cost seam (`cost.py`)

`estimate(project: Project) -> CostEstimate`. A static price table for us-east-1 with the date it was taken, applied to every region, and a note on the estimate saying so. Items: load balancer, Fargate (cpu and memory times `min_instances`, with a note giving the cost at `max_instances`), public IPv4 addresses, the database instance and its storage, Secrets Manager secrets, the state encryption key, CloudWatch logs (a small fixed allowance). Unknown database instance classes produce an item with `monthly_usd=0` and a note saying the price is not known.

## Import from Railway (`importers/railway.py`)

`ownyard import railway` writes an `ownyard.toml` that describes an existing Railway project as closely as v0.1 can, and says plainly what it left out.

Facts verified on 2026-12-22:
- Railway's GraphQL API is at `https://backboard.railway.com/graphql/v2` and answers schema introspection without a token. Reading a project needs a token.
- `Project` has `services`, `environments`, `volumes`. `Environment` has `serviceInstances`, `variables`, `volumeInstances`. `ServiceInstance` has `builder`, `dockerfilePath`, `startCommand` and other deploy settings, `healthcheckPath`, `cronSchedule`, `domains`, and more. Use introspection to get exact field names and types; do not guess them.
- Config as code is `railway.json` or `railway.toml` (schema at `https://railway.com/railway.schema.json`) and describes one service.

Two sources:
- **API mode**, when a token is present in the environment variable `RAILWAY_TOKEN` or `RAILWAY_API_TOKEN`. The token is never accepted as a command-line argument, never written to disk and never printed. Options: `--project ID` (required unless the token is scoped to one project), `--environment NAME` (default `production`), `--service NAME`.
- **File mode**, when there is no token: read `railway.json` or `railway.toml` from the project directory (or `--config PATH`). It knows one service and nothing about variables or databases, and the report says so.

Other options: `--out PATH` (default: the global `--file`, which itself defaults to `./ownyard.toml`), `--force` to overwrite, `--name NAME` for the ownyard project name, `--region REGION` (default `us-east-1`; Railway regions are not AWS regions and are not mapped), `--plain NAME` (repeatable).

Mapping rules:
- **Service.** v0.1 imports one web service. Database services (see below) are not candidates. If more than one candidate remains and `--service` was not given, fail with `invalid_usage` and list the candidates. A service with a `cronSchedule` or with no public domain is reported as a worker or cron job and not imported.
- **Dockerfile.** ownyard builds from a Dockerfile. If the Railway service builds with a Dockerfile, use its path. If it builds with Nixpacks or Railpack, write `dockerfile = "Dockerfile"` and add a `needs_action` item saying a Dockerfile must be written.
- **Port and health check.** `port` comes from the service's `PORT` variable when it is a number, otherwise from the target port of its public Railway domain when that is set, otherwise 8000 with a `needs_action` item. A note says which source was used. `health_check_path` comes from Railway's value, otherwise `/` with a note.
- **Size and replicas.** Railway sizes do not map to Fargate sizes. Use 256 cpu and 512 memory, `min_instances` = Railway's replica count (at least 1), `max_instances` = max(2, that), and add a note.
- **Variables.** Values are secrets until proven otherwise, so no value is ever written to the file or shown, with one exception: a variable named in `--plain` is copied into `env` with its value. Every other variable becomes a name in `secrets`. Variables that Railway injects (`RAILWAY_*`) are dropped. `PORT` is dropped once it has been used. A variable whose value is a reference to a Postgres service (for example `${{Postgres.DATABASE_URL}}`) is not a secret: it becomes the database `env_var`.
- **Postgres.** A Railway Postgres service (detect it from the service's image or template; say in the report how it was detected) becomes `[database.main]` with engine `postgres`. The version comes from the image tag when it can be read, otherwise `16` with a note. Data is not copied; the report includes the `pg_dump` and `pg_restore` outline as a next step.
- **Not imported, always reported:** Redis and other databases, volumes, workers, cron jobs, additional services, custom domains, private networking references between services, regions.

Output (`data` in JSON mode; the same content in human mode):

```
{
  "path": "ownyard.toml",
  "source": "api" | "file",
  "imported": ["service web (from Railway service api)", "database main (Postgres 16)", ...],
  "not_imported": [{"what": "service worker", "why": "workers are not supported in v0.1"}, ...],
  "needs_action": ["Write a Dockerfile: the Railway service builds with Railpack.", ...],
  "secret_commands": ["aws secretsmanager create-secret --name ownyard/<project>/STRIPE_KEY --secret-string 'REPLACE_WITH_VALUE' --region us-east-1", ...],
  "notes": ["Railway sizes do not map to Fargate sizes: ...", ...]
}
```

The written file must pass `validate_file`. If the mapping cannot produce a valid project (for example a variable name that is not a valid secret name), that variable goes to `not_imported` with the reason; the import does not fail.

Structure: a pure function turns a small `RailwayProject` dataclass tree into `(Project, ImportReport)`. Two loaders build that tree: one from the API (one injectable function that posts a GraphQL query and returns JSON), one from a config file. Unit tests cover the pure function with hand-built trees and the loaders with recorded-shape fixtures; nothing in `tests/unit/` touches the network.

Errors: `railway_auth_failed`, `railway_not_found`, `railway_api_error` (exit 3), `file_exists`, `invalid_usage` (exit 2). No error text contains the token or a variable value.

## Eject (`eject.py`)

`ownyard eject [--out infra/]` writes a standalone Pulumi project that deploys the same resources with plain `pulumi up`, without ownyard installed. It is the exit door: a user who outgrows ownyard keeps everything.

It writes:
- `Pulumi.yaml` (project name `ownyard`, runtime python, the same project name the engine uses so the existing state can be adopted).
- `__main__.py`, which loads `ownyard.toml` from the path in Pulumi config, reads `image_uri` and `secret_arns` (JSON) from Pulumi config, and calls the vendored program in `full` mode.
- `ownyard_stack/`: a copy of the `ownyard.stack` package and of `ownyard/project.py`, with imports rewritten so the copy has no dependency on the `ownyard` package.
- `requirements.txt` with the versions ownyard itself was installed with.
- `ownyard.toml` (a copy of the project file).
- `README.md`: how to point Pulumi at the existing state bucket and KMS key so nothing is recreated (`pulumi login s3://ownyard-state-<account>-<region>`, stack name = project name, secrets provider), how to set `image_uri` and `secret_arns`, how to build and push the image by hand, and that `ownyard up` must not be used on the same stack afterwards.

Rules: refuse to write into a non-empty directory unless `--force`; never write a secret value, an ARN looked up from AWS, or an account id (the README uses placeholders); eject makes no AWS calls and needs no credentials. JSON data: `{"path": "infra", "files": [...]}`.

Tests: the generated tree has exactly the expected files; every generated Python file compiles; the vendored package imports with `ownyard` made unimportable; the vendored program, run under Pulumi mocks, declares the same resource types and logical names as `ownyard.stack` does for the same project.

## Tests that must exist

- `project.py`: every rule above has a passing and a failing case; multiple errors are reported together.
- `cli.py`: each command in human and JSON mode against a fake Engine; the JSON contract and exit codes are asserted exactly.
- `stack/`: Pulumi mocks (`pulumi.runtime.set_mocks`) assert that the database is not public and is encrypted, that the database security group allows 5432 only from the service security group, that every taggable resource has both tags, and that the execution role can read only this project's secrets.
- Nothing in `tests/unit/` touches the network or AWS.

## Things that are not allowed

- No AWS credentials in tests, fixtures or examples.
- No `git commit`, `git push` or package publish by an implementing agent.
- No mention of AI tools or assistants in code, comments, docs or commit messages.
- No em dashes in docs or comments; use a plain hyphen.
