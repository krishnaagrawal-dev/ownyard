from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

from ownyard.engine_api import CostEstimate, CostItem
from ownyard.project import Project

# ---------------------------------------------------------------------------------------------
# Price table: US East (N. Virginia), on-demand, USD. Applied to every region.
# Each price was read from the public AWS Price List bulk files for us-east-1, under
# https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/<offer>/current/us-east-1/index.json
# The marker "verified" means the figure was read from that file on PRICES_AS_OF.
# ---------------------------------------------------------------------------------------------
PRICES_AS_OF = "2026-12-22"
PRICE_REGION = "us-east-1"
HOURS_PER_MONTH = 730

_D = Decimal

# Application Load Balancer, per load balancer hour. LCU (traffic) charges are not included.
# verified: https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AWSELB/current/us-east-1/index.json
ALB_HOURLY = _D("0.0225")

# Fargate, Linux/x86, per hour.
# verified: https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonECS/current/us-east-1/index.json
FARGATE_VCPU_HOURLY = _D("0.04048")
FARGATE_GB_HOURLY = _D("0.004445")

# Public IPv4 address, per in-use address hour.
# verified: https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonVPC/current/us-east-1/index.json
IPV4_HOURLY = _D("0.005")

# RDS for PostgreSQL, single-AZ, on-demand, per instance hour.
# verified: https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonRDS/current/us-east-1/index.json
DB_INSTANCE_HOURLY: dict[str, Decimal] = {
    "db.t4g.micro": _D("0.016"),
    "db.t4g.small": _D("0.032"),
    "db.t4g.medium": _D("0.065"),
    "db.t3.micro": _D("0.018"),
    "db.t3.small": _D("0.036"),
    "db.m6g.large": _D("0.159"),
}
# RDS gp3 storage, single-AZ PostgreSQL, per GB-month (baseline IOPS and throughput are free).
# verified: same RDS file as above
DB_STORAGE_GB_MONTH = _D("0.115")

# Secrets Manager, per secret per month.
# verified: https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AWSSecretsManager/current/us-east-1/index.json
SECRET_MONTHLY = _D("0.40")

# KMS customer managed key, per key per month.
# verified: https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/awskms/current/us-east-1/index.json
KMS_KEY_MONTHLY = _D("1.00")

# CloudWatch Logs, standard class: ingestion per GB and storage per GB-month.
# verified: https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonCloudWatch/current/us-east-1/index.json
LOGS_INGEST_PER_GB = _D("0.50")
LOGS_STORAGE_GB_MONTH = _D("0.03")

# ---------------------------------------------------------------------------------------------
# Assumptions, not prices.
# ---------------------------------------------------------------------------------------------
LB_PUBLIC_IPS = 2  # one per load balancer node; assumes two subnets in different zones
LOG_ALLOWANCE_GB = _D("1")  # ingested and stored per month
SERVICES_PER_LOAD_BALANCER = 25

_CENT = _D("0.01")


def _cents(value: Decimal) -> Decimal:
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def _usd(value: Decimal) -> str:
    return f"${_cents(value)}"


def _item(name: str, amount: Decimal, note: str) -> CostItem:
    return CostItem(name=name, monthly_usd=float(_cents(amount)), note=note)


def _plural(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def estimate(project: Project) -> CostEstimate:
    services = list(project.service.items())
    databases = list(project.database.items())
    items: list[CostItem] = []

    items.append(
        _item(
            "Load balancer",
            ALB_HOURLY * HOURS_PER_MONTH,
            f"Application Load Balancer, fixed hourly charge only. Up to "
            f"{SERVICES_PER_LOAD_BALANCER} services share one. Traffic (LCU) charges are "
            "not included.",
        )
    )

    for key, svc in services:
        per_task = (
            _D(svc.cpu) / 1024 * FARGATE_VCPU_HOURLY + _D(svc.memory) / 1024 * FARGATE_GB_HOURLY
        ) * HOURS_PER_MONTH
        at_max = per_task * svc.max_instances
        items.append(
            _item(
                f"Fargate ({key})",
                per_task * svc.min_instances,
                f"{svc.min_instances} x {svc.cpu} cpu units, {svc.memory} MiB, Linux/x86, "
                f"running all month. At max_instances ({svc.max_instances}) it is "
                f"{_usd(at_max)}.",
            )
        )

    tasks = sum(svc.min_instances for _, svc in services)
    ip_count = LB_PUBLIC_IPS + tasks
    items.append(
        _item(
            "Public IPv4 addresses",
            IPV4_HOURLY * HOURS_PER_MONTH * ip_count,
            f"{ip_count} addresses: {LB_PUBLIC_IPS} for the load balancer nodes (assumes two "
            f"zones) and {tasks} for tasks at min_instances. The exact count depends on the "
            "subnets the service uses.",
        )
    )

    for key, db in databases:
        hourly = DB_INSTANCE_HOURLY.get(db.instance)
        if hourly is None:
            items.append(
                _item(
                    f"Database instance ({key})",
                    _D(0),
                    f"The price of {db.instance} is not known, so it is not included.",
                )
            )
        else:
            items.append(
                _item(
                    f"Database instance ({key})",
                    hourly * HOURS_PER_MONTH,
                    f"{db.instance}, PostgreSQL, single-AZ, on-demand.",
                )
            )
        items.append(
            _item(
                f"Database storage ({key})",
                DB_STORAGE_GB_MONTH * db.storage_gb,
                f"{db.storage_gb} GB gp3. Backups beyond the storage size are billed extra.",
            )
        )

    user_secrets = sum(len(svc.secrets) for _, svc in services)
    secret_count = user_secrets + len(databases)
    items.append(
        _item(
            "Secrets Manager",
            SECRET_MONTHLY * secret_count,
            f"{_plural(secret_count, 'secret')}: {_plural(user_secrets, 'user secret')} and "
            f"{_plural(len(databases), 'database connection secret')}. API calls are not included.",
        )
    )

    items.append(
        _item(
            "State encryption key (KMS)",
            KMS_KEY_MONTHLY,
            "One customer managed key for Pulumi state secrets. It stays after `down`.",
        )
    )

    items.append(
        _item(
            "CloudWatch logs",
            (LOGS_INGEST_PER_GB + LOGS_STORAGE_GB_MONTH) * LOG_ALLOWANCE_GB,
            f"Allowance for {LOG_ALLOWANCE_GB} GB ingested and stored per month. It grows with "
            "log volume.",
        )
    )

    basis = (
        f"Prices are for {PRICE_REGION}, taken on {PRICES_AS_OF}, for {HOURS_PER_MONTH} hours "
        "a month. Not included: load balancer traffic (LCU) charges, data transfer, ECR image "
        "storage, RDS backup storage beyond the allocated size, API request charges and taxes. "
        "This is an estimate, not a quote."
    )
    if project.region != PRICE_REGION:
        basis += f" Prices in {project.region} differ from {PRICE_REGION}."
    items.append(_item("Estimate basis", _D(0), basis))

    total = _cents(sum((_D(str(i.monthly_usd)) for i in items), _D(0)))
    return CostEstimate(items=items, total_usd=float(total))
