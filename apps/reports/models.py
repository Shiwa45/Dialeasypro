"""
TeleCRM Backend — apps/reports/models.py

AgentTarget: what an agent is expected to achieve — calls per day / week /
month and sales (₹, the deal value of leads they convert) per day / week /
month. A blank daily or weekly figure is worked out from the others (see
reports/targets.py), so most admins only fill in the monthly numbers.
"""
from django.db import models

from apps.core.models import TimeStampedModel


class AgentTarget(TimeStampedModel):
    agent = models.OneToOneField(
        "authentication.Agent", on_delete=models.CASCADE, related_name="target",
    )
    daily_calls = models.PositiveIntegerField(null=True, blank=True)
    weekly_calls = models.PositiveIntegerField(null=True, blank=True)
    monthly_calls = models.PositiveIntegerField(null=True, blank=True)
    daily_sales = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    weekly_sales = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    monthly_sales = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    updated_by = models.ForeignKey(
        "authentication.Agent", on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )

    class Meta:
        verbose_name = "Agent target"
        verbose_name_plural = "Agent targets"

    def __str__(self):
        return f"Target for {self.agent}"
