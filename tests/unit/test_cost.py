from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from ownyard import cost
from ownyard.project import Project

HOURS = Decimal(730)


def project(**service: Any) -> dict[str, Any]:
    return {
        "name": "myapp",
        "region": "us-east-1",
        "service": {"web": {"port": 8000, **service}},
        "database": {"main": {}},
    }


def make(data: dict[str, Any]) -> Project:
    return Project.model_validate(data)


def cents(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def by_name(items: list[Any]) -> dict[str, Any]:
    return {i.name: i for i in items}


def test_starter_project_with_database() -> None:
    est = cost.estimate(make(project()))
    items = by_name(est.items)
    # Hand-computed from the table: hours x hourly price, rounded to cents.
    assert {n: i.monthly_usd for n, i in items.items()} == {
        "Load balancer": 16.43,  # 0.0225 x 730 = 16.425
        "Fargate (web)": 9.01,  # (0.25 x 0.04048 + 0.5 x 0.004445) x 730 = 9.010025
        "Public IPv4 addresses": 10.95,  # 3 x 0.005 x 730
        "Database instance (main)": 11.68,  # 0.016 x 730
        "Database storage (main)": 2.30,  # 20 x 0.115
        "Secrets Manager": 0.40,  # connection secret only
        "State encryption key (KMS)": 1.00,
        "CloudWatch logs": 0.53,  # 1 GB x (0.50 + 0.03)
        "Estimate basis": 0.0,
    }
    assert est.total_usd == 52.30
    assert est.total_usd == round(sum(i.monthly_usd for i in est.items), 2)


def test_items_carry_the_notes_the_design_asks_for() -> None:
    items = by_name(cost.estimate(make(project())).items)
    assert "25" in items["Load balancer"].note
    assert "LCU" in items["Load balancer"].note
    assert "max_instances (2)" in items["Fargate (web)"].note
    assert "$18.02" in items["Fargate (web)"].note  # 2 x 9.010025 = 18.02005
    assert "3 addresses" in items["Public IPv4 addresses"].note
    assert "grows" in items["CloudWatch logs"].note
    basis = items["Estimate basis"].note
    for text in (
        "us-east-1",
        cost.PRICES_AS_OF,
        "(LCU)",
        "data transfer",
        "ECR image storage",
        "RDS backup storage",
        "API request",
        "taxes",
        "estimate",
    ):
        assert text in basis
    assert "differ" not in basis


def test_no_database() -> None:
    data = project()
    del data["database"]
    est = cost.estimate(make(data))
    names = [i.name for i in est.items]
    assert not any(n.startswith("Database") for n in names)
    assert by_name(est.items)["Secrets Manager"].monthly_usd == 0.0
    assert est.total_usd == 37.92  # 16.43 + 9.01 + 10.95 + 0 + 1.00 + 0.53


def test_larger_service_more_instances_and_secrets() -> None:
    data = project(cpu=1024, memory=4096, min_instances=2, max_instances=4, secrets=["A", "B"])
    data["database"] = {"main": {"instance": "db.t3.small", "storage_gb": 100}}
    est = cost.estimate(make(data))
    items = by_name(est.items)

    per_task = (
        Decimal(1) * cost.FARGATE_VCPU_HOURLY + Decimal(4) * cost.FARGATE_GB_HOURLY
    ) * HOURS  # 1 vCPU, 4 GB
    expected = {
        "Load balancer": cents(cost.ALB_HOURLY * HOURS),
        "Fargate (web)": cents(per_task * 2),
        "Public IPv4 addresses": cents(cost.IPV4_HOURLY * HOURS * 4),  # 2 LB nodes + 2 tasks
        "Database instance (main)": cents(cost.DB_INSTANCE_HOURLY["db.t3.small"] * HOURS),
        "Database storage (main)": cents(cost.DB_STORAGE_GB_MONTH * 100),
        "Secrets Manager": cents(cost.SECRET_MONTHLY * 3),  # 2 user secrets + 1 connection
        "State encryption key (KMS)": cents(cost.KMS_KEY_MONTHLY),
        "CloudWatch logs": cents(cost.LOGS_INGEST_PER_GB + cost.LOGS_STORAGE_GB_MONTH),
        "Estimate basis": Decimal(0),
    }
    assert {n: i.monthly_usd for n, i in items.items()} == {
        n: float(v) for n, v in expected.items()
    }
    assert est.total_usd == float(sum(expected.values(), Decimal(0)))
    assert est.total_usd == 156.60
    assert items["Fargate (web)"].monthly_usd == 85.06
    assert f"${cents(per_task * 4)}" in items["Fargate (web)"].note  # $170.12
    assert "4 addresses" in items["Public IPv4 addresses"].note
    assert "3 secrets" in items["Secrets Manager"].note


def secrets_note(secrets: list[str], *, database: bool) -> str:
    data = project(secrets=secrets)
    if not database:
        del data["database"]
    return by_name(cost.estimate(make(data)).items)["Secrets Manager"].note


def test_secrets_note_counts_agree_with_the_numbers() -> None:
    tail = " API calls are not included."
    assert secrets_note([], database=False) == (
        "0 secrets: 0 user secrets and 0 database connection secrets." + tail
    )
    assert secrets_note([], database=True) == (
        "1 secret: 0 user secrets and 1 database connection secret." + tail
    )
    assert secrets_note(["A"], database=False) == (
        "1 secret: 1 user secret and 0 database connection secrets." + tail
    )
    assert secrets_note(["A"], database=True) == (
        "2 secrets: 1 user secret and 1 database connection secret." + tail
    )
    assert secrets_note(["A", "B"], database=True) == (
        "3 secrets: 2 user secrets and 1 database connection secret." + tail
    )


def test_unknown_instance_class_costs_zero_with_a_note() -> None:
    data = project()
    data["database"] = {"main": {"instance": "db.r6g.large"}}
    est = cost.estimate(make(data))
    items = by_name(est.items)
    assert items["Database instance (main)"].monthly_usd == 0.0
    assert "not known" in items["Database instance (main)"].note
    assert "db.r6g.large" in items["Database instance (main)"].note
    assert items["Database storage (main)"].monthly_usd == 2.30  # storage is still priced
    assert est.total_usd == 40.62  # starter total less the 11.68 instance


def test_every_supported_instance_class_is_priced() -> None:
    expected = {
        "db.t4g.micro": 11.68,
        "db.t4g.small": 23.36,
        "db.t4g.medium": 47.45,
        "db.t3.micro": 13.14,
        "db.t3.small": 26.28,
        "db.m6g.large": 116.07,
    }
    for instance, monthly in expected.items():
        data = project()
        data["database"] = {"main": {"instance": instance}}
        items = by_name(cost.estimate(make(data)).items)
        assert items["Database instance (main)"].monthly_usd == monthly, instance


def test_other_region_keeps_us_east_1_prices_and_says_they_differ() -> None:
    data = project()
    data["region"] = "eu-west-1"
    est = cost.estimate(make(data))
    note = by_name(est.items)["Estimate basis"].note
    assert "Prices in eu-west-1 differ" in note
    assert "us-east-1" in note
    assert est.total_usd == 52.30
