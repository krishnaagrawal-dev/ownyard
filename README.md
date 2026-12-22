# ownyard

Railway's workflow on your own AWS account, with no platform, no account and no markup.

> **Status: new, and not yet run against a real AWS account.**
> The project file, the CLI, the cost estimate, `import railway` and `eject` are tested and have been run for real on a laptop (`import railway` in API mode was not run against a real Railway project: its queries were checked against Railway's published schema, and its handling was tested with hand-built responses). The Docker build and push has been run for real against a local registry. The Pulumi plumbing has been run for real on a local state backend. The AWS deploy itself (`plan`, `up`, `down`, `status` and `logs` against AWS) is covered by unit tests with mocks only. Expect problems on a first real deploy, and try it in an account where that is acceptable.

<!-- TODO(real-deploy): once a real deploy has been run, replace the notice above, add the measured time from `ownyard up` to a live URL, and add a recording. Until then make no timing claims. -->

## What it does

- Deploys one web service, built from your Dockerfile, and an optional Postgres database to your own AWS account, on ECS Express Mode and RDS.
- Is driven by one project file, `ownyard.toml`: write it by hand, with `ownyard init`, or with `ownyard import railway`.
- Shows what would change and an itemised monthly cost estimate before every deploy.
- `ownyard import railway` builds the project file from a Railway project or a `railway.json` / `railway.toml`.
- `ownyard eject` writes a standalone Pulumi project, so you can leave.
- Every command takes `--json`, for coding agents and scripts.

## What it costs

ownyard itself is free. AWS bills you. This is `ownyard.cost.estimate` run on [`examples/fastapi-postgres/ownyard.toml`](examples/fastapi-postgres/ownyard.toml): one small task running all month plus a small database, us-east-1 prices taken on 2026-12-22.

| Item | USD per month |
|---|---:|
| Load balancer (fixed hourly charge) | 16.43 |
| Fargate, 1 task of 256 cpu and 512 MiB | 9.01 |
| Public IPv4 addresses (3) | 10.95 |
| Database instance, db.t4g.micro | 11.68 |
| Database storage, 20 GB | 2.30 |
| Secrets Manager (the database connection secret) | 0.40 |
| KMS key for state encryption | 1.00 |
| CloudWatch logs (1 GB allowance) | 0.53 |
| **Total** | **52.30** |

With `max_instances = 2` fully used, the Fargate line is 18.02 instead of 9.01.

This is more than Railway's entry plan (about $5 a month). ownyard is for people who have AWS credits, have real traffic, or have a reason to keep their data in their own account. If none of that applies, Railway is the better deal.

The estimate leaves out load balancer traffic charges, data transfer, ECR image storage, RDS backup storage beyond the allocated size, API request charges and taxes. It applies us-east-1 prices to every region, prices only a short list of database instance classes (others show as 0 with a note), and is an estimate, not a quote.

<!-- TODO(real-deploy): compare this estimate with the first real AWS invoice and say how far off it was. -->

## Quick start

Install from source (it is not on PyPI):

```
git clone <repository-url> ownyard
cd ownyard
uv sync                  # the command is then .venv/bin/ownyard
```

You need:

- Python 3.11 or newer.
- Docker, with the daemon running. Images are built for linux/amd64.
- The Pulumi CLI, with `pulumi` on your PATH. ownyard keeps Pulumi state in an S3 bucket in your account, so no Pulumi account is needed.
- AWS credentials for an account you own, found through the default AWS credential chain (set `AWS_PROFILE` to be explicit). The identity needs permission to create everything listed under [What it creates](#what-it-creates-in-your-account); no minimal policy is documented yet.
- A default VPC in the region, with at least two default subnets. Without one, `plan` and `up` stop with `no_default_vpc`.

Then, in your app's directory (the one with your Dockerfile):

```
ownyard init              # write a starter ownyard.toml (or: ownyard import railway)
ownyard validate          # check the file; every problem is reported at once
ownyard plan              # what would change, and the cost estimate; changes nothing
ownyard up                # show the plan, ask, then build, push, deploy and print the URL
ownyard status            # URL, running and desired tasks, database status
ownyard logs --since 10m  # service logs; --follow streams them
ownyard down              # remove the service; the database stays unless you say otherwise
```

`plan`, `up`, `down` and `status` report the AWS account id and the identity (the caller ARN) they are using, and the `--json` output carries both as `account_id` and `identity`. `plan` and the `up` confirmation start with a line `AWS account <id> as <arn>, region <region>`; `up` and `down` print that line, on stderr, before their first step; the `down` confirmation names the account; `up`, `down` and `status` end their normal output with it too. Check it is the account you mean before you confirm. The identity can contain a session name such as a username. `plan` makes read-only AWS calls and creates nothing. `up` asks before it deploys; `--yes` skips the question.

The project file is a few dozen lines; see the example above and the field reference in [`docs/DESIGN.md`](docs/DESIGN.md).

## Coming from Railway

```
ownyard import railway
```

There are two modes.

- **API mode**, when `RAILWAY_TOKEN` (a project token) or `RAILWAY_API_TOKEN` (an account or workspace token, which also needs `--project ID`) is set in your environment. The token is read only from the environment: never from a command-line argument, never written to disk, never printed. Options: `--project`, `--environment` (default `production`), `--service`.
- **File mode**, when there is no token or you pass `--config PATH`. It reads `railway.json` or `railway.toml` from the directory the output file goes in. It knows one service and nothing about variables or databases, and says so.

Other options: `--out PATH` (default is `--file`, so `./ownyard.toml`), `--force`, `--name`, `--region` (default `us-east-1`; Railway regions are not mapped to AWS regions) and `--plain NAME` (repeatable).

Imported: one web service (Dockerfile path, port, health check path, replica count as `min_instances`), a Railway Postgres service as the database (version read from the image tag when possible), and variable names as secrets.

Not imported, and always reported: Redis and other databases, volumes, workers, cron jobs, extra services, custom domains, references between services and regions. Database data is not copied; the report gives the `pg_dump` and `pg_restore` steps. If Railway builds without a Dockerfile (Nixpacks or Railpack), the file points at `Dockerfile` and the report tells you to write one. The service size is not mapped: it starts at 256 cpu and 512 MiB.

Variable values are never written to the file or printed. API mode reads them into memory, because it needs `PORT` and the database reference. The only exception is a name you pass with `--plain`, whose value is copied into `env`; use that only for values that are not secret. Every other variable becomes a name in `secrets`, and the report prints one command for each:

```
aws secretsmanager create-secret --name ownyard/<project>/<NAME> --secret-string 'REPLACE_WITH_VALUE' --region <region>
```

Run each one with the real value in place of the placeholder. See [Secrets](#secrets).

A real run in file mode, with a `railway.json` that says `{"build": {"builder": "RAILPACK"}, "deploy": {"healthcheckPath": "/health", "numReplicas": 1}}`:

```
$ ownyard import railway --name myapp
Wrote ownyard.toml (read from file)

Imported:
  - service web (from railway.json)

Not imported:
  - region: Railway regions are not AWS regions and are not mapped; using us-east-1 (change it with --region)
  - variables: a Railway config file holds no variables; add env and secrets by hand
  - databases: a Railway config file does not describe databases

To do:
  - Check service.web.port: neither a numeric PORT variable nor a domain target port was found on the Railway service, so 8000 was used.
  - Write a Dockerfile unless the repository already has one: the Railway service builds with Railpack.
  - Add env and secrets to service.web, and a [database.main] table if the app needs Postgres. Set RAILWAY_TOKEN to import them from Railway instead.

Notes:
  - Railway sizes do not map to Fargate sizes: using cpu 256 and memory 512, min_instances 1 (Railway replicas) and max_instances 2. Set them to fit the app.
```

The written file is checked with `validate` before it is saved.

## Coming from AWS Copilot CLI or App Runner

AWS Copilot CLI reached end of support on 2026-06-12, and AWS points its users to ECS Express Mode or CDK. App Runner is reported to be closed to new customers (third-party reports, not checked against AWS). ownyard has no importer for either, and none is promised. If your app is one web service with a Dockerfile and at most one Postgres database, write `ownyard.toml` by hand or with `ownyard init`; anything else is outside what v0.1 does.

## Secrets

Secrets are your own AWS Secrets Manager secrets, named `ownyard/<project>/<NAME>`, one for each name in `secrets = [...]` in the project file. They reach the container as environment variables of the same name.

- ownyard only looks each one up (`DescribeSecret`). It never reads a value.
- `up` checks them before it builds. If one does not exist, has no value, or is scheduled for deletion, it stops with `missing_secret_values` and prints a ready-to-run command for each (`create-secret`, `put-secret-value` or `restore-secret`), with `REPLACE_WITH_VALUE` standing for the value. Run them with the real value, then run `up` again.
- `plan` never fails over a missing secret.
- You can add a secret to a deployed project at any time: add the name, create the secret, run `up`.
- `down` never deletes them. It lists each one, with the `aws secretsmanager delete-secret` command that removes it.

The database connection URL is a separate secret that ownyard creates (`ownyard/<project>/database-<key>`) and injects as `DATABASE_URL` (or the `env_var` you set).

## Teardown

`down` asks for confirmation, and says first what happens to the database. This is where surprise bills come from, so read the table.

| Command | Removed | Left in your account |
|---|---|---|
| `down`, project has no database | The whole stack: service, cluster, IAM roles, security group, image repository and its images, log group and its logs, budget | Always-kept items below |
| `down`, project has a database (the default) | The service, cluster, IAM roles, service security group, the database's access rule | **The database, still running and billed, with deletion protection on**; its security group and connection secret; the image repository with its images; the log group; the budget alert, if you set one; always-kept items |
| `down --delete-database` | Everything, after a final snapshot named `ownyard-<project>-<key>-final-<UTC yyyymmddhhmmss>` | The snapshot; always-kept items |
| `down --delete-database --no-final-snapshot` | Everything, with no snapshot, so the data cannot be recovered | Always-kept items |

`--no-final-snapshot` without `--delete-database` is a usage error.

Always kept by every `down`: the state bucket `ownyard-state-<account-id>-<region>`, the KMS key `alias/ownyard-state` (about $1 a month in the estimate), and your Secrets Manager secrets. `down` prints these in its list of what was kept. The first `up` creates the bucket and the key, even if it later stops for a missing secret. ownyard never deletes them; remove them yourself when you are done with ownyard in that account and region.

Teardown on a real account has not been seen yet, including whether the load balancer that Express Mode provisions goes away with the service. After your first `down`, look through the account for leftovers, load balancers in particular.

## What it creates in your account

| Resource | Notes |
|---|---|
| S3 bucket for state, KMS key | One of each per account and region, created on first use. Bucket: versioned, encrypted, all public access blocked. Key: rotation on |
| ECR repository | Scan on push; keeps the last 10 images |
| CloudWatch log group | 30-day retention |
| ECS cluster and Express Mode service | Public HTTPS URL; Express Mode provisions the load balancer |
| Security groups | One for the service, one for the database |
| IAM roles | Execution (managed policy plus read access to exactly this project's secrets), infrastructure (managed policy), task (no permissions) |
| RDS Postgres instance, if you ask for one | Single-AZ, gp3 storage, 7-day backups |
| Secrets Manager secret | Holds the database connection URL |
| AWS Budget, if you set `[budget]` | See below. Stays when `down` keeps the database; removed only when the whole stack is removed |

It uses your default VPC and two of its default subnets; it does not create a network. Every taggable resource carries `ownyard:project=<name>` and `ownyard:managed=true`.

- **The database is private and encrypted.** It is not publicly accessible, its storage is encrypted, deletion protection is on, and its security group allows port 5432 only from the service's security group.
- **Nothing is hosted by the project, and there is no telemetry.** No backend, no account, no GitHub App. ownyard talks to AWS, runs your Docker and Pulumi CLIs, and, for `import railway`, talks to Railway.
- **The budget is an alert, not a limit.** With `[budget]` set, ownyard creates an AWS Budget on the whole account's monthly cost (not only this project) and emails you at 80% and 100% of `monthly_usd`. It stays in place when `down` keeps the database, so it keeps alerting, and is removed only when `down` removes the whole stack. It does not stop or delete anything, and AWS billing data lags by hours, so the email can arrive late. The example project has no budget. AWS has no general hard spending cap, so treat the alert as a warning and watch the account.

## How it compares

| | Where it runs | Better than ownyard at | ownyard is better at |
|---|---|---|---|
| **Railway** | Railway's platform | Price (about $5 a month entry plan), no AWS knowledge needed, workers, cron, Redis, volumes, custom domains, builds without a Dockerfile | Your data and bills stay in your AWS account, and AWS credits apply |
| **Defang's CLI** | Your AWS, GCP or Azure account | More clouds, Docker Compose input, a longer history. Its hosted services are due to shut down on 2027-01-01, and per its own notice the CLI continues without them | Starts from a Railway project instead of a Compose file; never needed an account or a hosted backend |
| **Dokploy or Coolify on one EC2 instance** | A server you run in your AWS account | Self-hosted deploy tools aimed at servers you rent; you can run one on a single EC2 instance, a machine you control | No server to run yourself: ECS and RDS do that |

## Eject

`ownyard eject` (default `--out infra/`) writes a standalone Pulumi project that deploys the same resources with plain `pulumi up`, without ownyard installed. It exists so you can leave without starting over. It writes:

- `Pulumi.yaml` and `__main__.py`, which reads the path of the project file, `image_uri` and `secret_arns` from Pulumi config;
- `ownyard_stack/`, a copy of ownyard's Pulumi program and project model with only its imports changed;
- `requirements.txt` with the package versions ownyard was installed with, a copy of `ownyard.toml`, and a `.gitignore`;
- `README.md`: how to point Pulumi at your existing state bucket and KMS key so nothing is recreated, how to set `image_uri` and `secret_arns`, and how to build and push the image by hand.

It makes no AWS calls and needs no credentials. It writes no secret value, no looked-up ARN and no account id (the README uses `<account-id>`). It refuses a non-empty directory unless you pass `--force`. After you start using the ejected project, do not run `ownyard up` or `ownyard down` on that stack. The ejected program has been run through Pulumi up to the AWS provider; it has not yet been used to take over a real stack.

## Using it from a coding agent

Every command takes `--json` (before or after the command name). It prints exactly one JSON object on stdout; progress goes to stderr.

```
{"ok": true, "command": "validate", "data": {"valid": true, "path": "ownyard.toml", "name": "myapp", "region": "us-east-1"}}
{"ok": false, "command": "validate", "error": {"code": "invalid_project", "message": "1 problem found in the project file", "details": [{"path": "service.web.port", "message": "..."}]}}
```

| Exit code | Meaning |
|---|---|
| 0 | Success |
| 1 | Unexpected error (`OWNYARD_DEBUG=1` adds a traceback on stderr) |
| 2 | Usage or validation error, including a missing project file |
| 3 | AWS, deploy or Railway API error |
| 4 | A confirmation was needed and not given |

In JSON mode a command that needs confirmation and has no `--yes` never prompts. It fails with `confirmation_required` and exit 4, with the plan summary in `details`. `logs --follow` cannot be combined with `--json`. A mistyped option is rejected by the argument parser as plain text on stderr with exit 2, even with `--json`.

[`skill/SKILL.md`](skill/SKILL.md) is a skill file for coding agents: preconditions, the deploy, redeploy and teardown workflows, how to handle each error code, and what an agent must never do. Load it the way your agent loads skills.

## Limits of v0.1

- One web service built from a Dockerfile, and at most one Postgres database. AWS only.
- Not supported: background workers, cron jobs, Redis, builds without a Dockerfile, custom domains, deploys from CI, preview environments, and more than one environment per project.
- A task is at most 4096 cpu units and 8192 MiB, until larger sizes are checked on a real account.
- The database is single-AZ.
- It needs a default VPC.
- No importer for AWS Copilot CLI or App Runner.
- No real AWS deploy has been done yet; see the status notice.

The full design is in [`docs/DESIGN.md`](docs/DESIGN.md).

## License

Apache-2.0. See [`LICENSE`](LICENSE).
