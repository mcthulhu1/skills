"""Delivery single-repository class assembled from phase mixins."""

from sd_engine.single import init as _m_single_init
from sd_engine.single import budgets as _m_single_budgets
from sd_engine.single import apply as _m_single_apply
from sd_engine.single import controller as _m_single_controller
from sd_engine.single import executor as _m_single_executor
from sd_engine.single import checks as _m_single_checks
from sd_engine.single import evidence as _m_single_evidence
from sd_engine.single import review as _m_single_review
from sd_engine.single import correction as _m_single_correction
from sd_engine.single import run as _m_single_run


class Delivery(_m_single_init.SingleInitMixin, _m_single_budgets.SingleBudgetsMixin, _m_single_apply.SingleApplyMixin, _m_single_controller.SingleControllerMixin, _m_single_executor.SingleExecutorMixin, _m_single_checks.SingleChecksMixin, _m_single_evidence.SingleEvidenceMixin, _m_single_review.SingleReviewMixin, _m_single_correction.SingleCorrectionMixin, _m_single_run.SingleRunMixin):
    pass
