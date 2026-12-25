"""Factory dispatch creating Delivery or WorkspaceDelivery instances."""

import json

from sd_engine import single as _m_single
from sd_engine import workspace as _m_workspace



def make_delivery(contract_path, state_dir, confirmed_sha256=None):
    with open(contract_path, "rb") as stream:
        source = json.loads(stream.read().decode("utf-8"))
    if isinstance(source, dict) and source.get("workspace_root"):
        return _m_workspace.WorkspaceDelivery(contract_path, state_dir, confirmed_sha256)
    return _m_single.Delivery(contract_path, state_dir, confirmed_sha256)
