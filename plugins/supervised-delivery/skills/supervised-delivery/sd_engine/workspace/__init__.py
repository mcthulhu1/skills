"""WorkspaceDelivery class assembled from phase mixins and Delivery."""

from sd_engine import single as _m_single
from sd_engine import runtime as _m_runtime
from sd_engine.workspace import init as _m_workspace_init
from sd_engine.phase0 import ws_lanes as _m_phase0_ws_lanes
from sd_engine.phase0 import ws_chief as _m_phase0_ws_chief
from sd_engine.workspace import baseline as _m_workspace_baseline
from sd_engine.workspace import scope_guard as _m_workspace_scope_guard
from sd_engine.workspace import run as _m_workspace_run
from sd_engine.workspace import executor as _m_workspace_executor
from sd_engine.workspace import checks as _m_workspace_checks
from sd_engine.workspace import review as _m_workspace_review


class WorkspaceDelivery(_m_workspace_init.WorkspaceInitMixin, _m_phase0_ws_lanes.Phase0WsLanesMixin, _m_phase0_ws_chief.Phase0WsChiefMixin, _m_workspace_baseline.WorkspaceBaselineMixin, _m_workspace_scope_guard.WorkspaceScopeGuardMixin, _m_workspace_run.WorkspaceRunMixin, _m_workspace_executor.WorkspaceExecutorMixin, _m_workspace_checks.WorkspaceChecksMixin, _m_workspace_review.WorkspaceReviewMixin, _m_single.Delivery):
    pass


_m_runtime.late.WorkspaceDelivery = WorkspaceDelivery
