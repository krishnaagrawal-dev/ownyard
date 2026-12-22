"""The monthly budget for the whole account, with email alerts at 80% and 100%.

It has no tag filter: a TagKeyValue filter matches nothing until the tag is activated as a cost
allocation tag in Billing, so the alert would fail silently.
"""

from __future__ import annotations

import pulumi
import pulumi_aws as aws

from ownyard.project import Budget
from ownyard.stack.naming import Names

ALERT_THRESHOLDS = (80.0, 100.0)


def create_budget(names: Names, budget: Budget, opts: pulumi.ResourceOptions) -> aws.budgets.Budget:
    return aws.budgets.Budget(
        "budget",
        name=names.budget,
        budget_type="COST",
        limit_amount=f"{budget.monthly_usd:.2f}",
        limit_unit="USD",
        time_unit="MONTHLY",
        notifications=[
            aws.budgets.BudgetNotificationArgs(
                comparison_operator="GREATER_THAN",
                notification_type="ACTUAL",
                threshold=threshold,
                threshold_type="PERCENTAGE",
                subscriber_email_addresses=[budget.alert_email],
            )
            for threshold in ALERT_THRESHOLDS
        ],
        opts=opts,
    )
