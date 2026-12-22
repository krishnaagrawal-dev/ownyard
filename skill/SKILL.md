---
name: ownyard
description: Use when the user wants to deploy a containerised web app (one service built from a Dockerfile, plus at most one Postgres database) to their own AWS account with ownyard, import a Railway project or railway.json into an ownyard.toml, redeploy it, or tear it down. Not for workers, cron, Redis, builds without a Dockerfile, custom domains, CI deploys, other clouds, or any AWS work outside ownyard.
---

# ownyard

ownyard deploys one web service from a Dockerfile, and optionally one Postgres database, to the user's own AWS account (ECS Express Mode and RDS), driven by `ownyard.toml`. Nothing is hosted by the project. It is new and has not yet been run against a real AWS account, so expect surprises and report failures faithfully.

## When to use it

Use it for: first deploy, redeploy, status or logs, teardown, importing from Railway, ejecting to plain Pulumi.

Do not use it for anything outside v0.1: more than one service, workers, cron, Redis, builds without a Dockerfile, custom domains, CI deploys, preview environments, several environments, clouds other than AWS, importing from AWS Copilot CLI or App Runner (no importer exists). Tell the user it is out of scope; do not work around it.

## Before any command

1. `ownyard --help` works. If not, tell the user it must be installed from source (`uv sync` in the ownyard checkout; the command is then `.venv/bin/ownyard`); do not install it unasked.
2. For a deploy: Docker is running (`docker info`) and the Pulumi CLI is on PATH (`pulumi version`). Do not run `pulumi login` or change Pulumi config; ownyard sets its own backend.
3. Ask the user which AWS account, profile and region to use. Never guess and never pick a profile yourself. Run every AWS-touching command (`plan`, `up`, `down`, `status`, `logs`) with that profile set explicitly, for example `AWS_PROFILE=<profile> ownyard plan --json`. Check that the account id the command reports (`account_id` and `identity` in `data`, or the line `AWS account <id> as <arn>, region <region>` that `up` and `down` print on stderr) is the one the user named; if it differs, stop and tell them. The identity can contain a session name such as a username.
4. Never put a Railway token or any secret on a command line, in a file or in your output. For an API-mode import the user must already have `RAILWAY_TOKEN` (project token) or `RAILWAY_API_TOKEN` (account token, which also needs `--project ID`) set in the environment of the shell ownyard runs in. If it is not, ask them to set it or to run the import themselves.

## Always use `--json`

Every command is run with `--json`. It prints one JSON object on stdout; progress goes to stderr.

- Success: `{"ok": true, "command": "...", "data": {...}}`
- Failure: `{"ok": false, "command": "...", "error": {"code": "...", "message": "...", "details": [{"message": "...", "path": "service.web.port"}]}}` (`path` only when the problem is tied to a place in the project file).

Read `error.code`, not the message text. Exit codes: 0 success; 1 unexpected error; 2 usage or validation error (including a missing project file); 3 AWS, deploy or Railway API error; 4 a confirmation was needed and not given.

Without `--yes`, a command that needs confirmation never prompts: it fails with `confirmation_required` and exit 4, and `details` holds the summary. A mistyped option is rejected as plain text on stderr with exit 2, with nothing on stdout. `logs --follow` cannot be combined with `--json`. Use `ownyard logs --since 10m --json` instead.

Useful `data` fields: `plan` has `creates`, `updates`, `deletes`, `resources`, `monthly_cost` (`items`, `total_usd`); `up` has `url`, `service_arn`, `image`, `database_endpoint`, `duration_seconds`, `plan`; `down` has `removed`, `snapshot_id`, `kept`; `status` has `deployed`, `url`, `running`, `desired`, `database_status`. All four (`plan`, `up`, `down`, `status`) also carry `account_id` and `identity`, including `status` when nothing is deployed; `import railway` has `path`, `source`, `imported`, `not_imported`, `needs_action`, `secret_commands`, `notes`.

## First deploy

1. Settle account, profile and region with the user (see above).
2. Get a project file.
   - New: `ownyard init --name <name> --json`, then edit `ownyard.toml`: `port`, `health_check_path`, `secrets` (names only), and remove the `[database.main]` table if the app has no database. A Dockerfile must exist at the path in `dockerfile`.
   - From Railway: `ownyard import railway --json` (add `--project`, `--service`, `--environment`, `--region`, `--name` as needed; with no token it reads `railway.json` or `railway.toml`). Show the user `not_imported`, `needs_action` and `secret_commands`. `--plain NAME` copies that variable's value into the file: use it only for names the user says are not secret.
3. `ownyard validate --json`. Fix every entry in `details` (each has a `path`) and repeat until `ok` is true.
4. Secrets: for each name in `secrets`, the user must create the Secrets Manager secret `ownyard/<project>/<NAME>`. Show the user the commands (from `secret_commands`, or the shape below). They run them with the real value. Do not invent a value and do not read one back.
5. `ownyard plan --json`. Show the user the AWS account and identity, the resources (`creates`, `updates`, `deletes`), the itemised `monthly_cost` and total, and say it is an estimate that leaves out traffic and data transfer charges. If `deletes` is above 0, say which resources. Get an explicit go-ahead.
6. `ownyard up --yes --json`. It builds and pushes the image and deploys; it can take several minutes, so allow a long timeout. Report `url`. Optionally confirm with `ownyard status --json`.

Secret command shape: `aws secretsmanager create-secret --name ownyard/<project>/<NAME> --secret-string 'REPLACE_WITH_VALUE' --region <region>`.

## Redeploy

1. If `ownyard.toml` changed, `ownyard validate --json`.
2. `ownyard plan --json`; show the user the changes, the cost and any `deletes`; get a go-ahead.
3. `ownyard up --yes --json`. A second `up` redeploys the service and leaves the database in place.

## Teardown

Only when the user explicitly asks to remove the deployment.

1. Confirm account, profile and region. Run `ownyard status --json` and show the user what is deployed.
2. Explain the choice and get an explicit answer:
   - Default `ownyard down`: removes the service and what surrounds it. The database keeps running and keeps being billed, and so do its security group, connection secret, the image repository, the log group and the budget alert (if the project has one).
   - `--delete-database`: deletes the database after a final snapshot named `ownyard-<project>-<key>-final-<UTC timestamp>`.
   - `--delete-database --no-final-snapshot`: deletes it with no snapshot; the data cannot be recovered.
   Never pass `--delete-database` or `--no-final-snapshot` on your own initiative; use exactly the flags the user chose. If the project has no database, there is nothing to choose.
3. Optionally run `ownyard down <flags> --json` without `--yes`: it changes nothing and returns `confirmation_required` (exit 4). Its only AWS call is the identity lookup. `details` start with the account line (`AWS account <id> as <arn>, region <region>`) followed by the effect on the database. Show that to the user and check the account.
4. When the user says go: `ownyard down <flags> --yes --json`.
5. Report `removed`, `snapshot_id`, every entry of `kept` and the `account_id`. Always kept: the state bucket, the KMS key and the user's secrets (each with its delete command). Do not run those delete commands, and do not touch the state bucket or the key.

## Error codes

- `invalid_project` (2): a problem in `ownyard.toml`; `details` give each `path` and message. Fix the file, `validate` again.
- `file_not_found` (2): no project file at that path (or no `railway.json` and no token for import). Run `init` or `import railway`, or pass `--file`.
- `file_unreadable` (2): the file cannot be read or written. Tell the user.
- `file_exists` (2): refused to overwrite. Pass `--force` only if the user agrees to replace that file.
- `invalid_usage` (2): wrong flags or combination, or several web services in a Railway project (the details list them: ask the user which, then pass `--service`). Fix the command.
- `confirmation_required` (4): not a failure. Show `details` to the user, get a go-ahead, then re-run with `--yes`.
- `declined` (4): the user said no in a prompt. Stop; nothing changed.
- `no_credentials` (3): AWS credentials are missing or expired. Ask the user to refresh them (for example `aws sso login`) for the agreed profile. Never look for or handle keys yourself.
- `no_default_vpc` (3): the region has no usable default VPC. Show the message; creating one changes their account, so the user decides.
- `docker_unavailable` (3): Docker is missing or its daemon is down. Ask the user to start it, then retry.
- `build_failed` (3): `details` end with the docker output. Fix the Dockerfile, `context` or paths in `ownyard.toml`, then run `up` again.
- `push_failed` (3): the push to ECR failed. Retry once; if it repeats, show `details` to the user.
- `missing_secret_values` (3): `details` are ready-to-run `aws secretsmanager` commands, each with `REPLACE_WITH_VALUE`. Show them to the user to run with real values. Never invent a secret value, and never read one back. After they confirm, run `up` again.
- `deploy_failed` (3): the Pulumi or AWS update failed. `details` say which step failed and what exists. `ownyard status --json` shows the state. Running `up` or `down` again is described as safe, but retry once at most, then show the user. If `details` mention a stale lock under `.pulumi/locks/` in the state bucket, tell the user; do not edit the bucket.
- `not_deployed` (3): `logs` was asked for a service that is not deployed. Run `up` first, if the user wants.
- `aws_error` (3): an AWS call failed, often permissions (`AccessDenied`) or network. Show the message. Do not try to widen permissions.
- `railway_auth_failed`, `railway_not_found`, `railway_api_error` (3): the Railway token is the wrong kind or cannot see the project, or the API failed. Tell the user; never ask for the token in chat.
- `unexpected_error` (1): report the message. You may re-run once with `OWNYARD_DEBUG=1` to get a traceback on stderr.
- Any other code: stop and show the user the whole error object.

## Never

- Put a Railway token or any secret on a command line, in `ownyard.toml`, or in your output.
- Print, read back or invent secret values.
- Run `down` unless the user explicitly asked for it, or pass `--delete-database` or `--no-final-snapshot` unless the user chose it.
- Edit or delete the state bucket or the KMS key, or run the delete commands in `kept`.
- Add `--yes` before you have shown the user what will happen (the plan and cost for `up`, the database consequence for `down`) and they have agreed.
- Run `ownyard up` or `ownyard down` on a project after `ownyard eject` handed it to plain Pulumi.
- Run any AWS-touching command without having confirmed the account and profile with the user.
