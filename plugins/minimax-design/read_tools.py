"""Tool groups shared by protocol routing and the registry."""
LOCAL_READS = frozenset({"video_status", "list_cards", "list_loras", "list_task_handoffs", "audit_video_claims",
                         "relax_dependency_status"})
DESIGN_READS = frozenset({"design_projects", "design_asset_search", "find_design_tasks", "read_design_workflow"})
# A local inventory lookup can rebuild the derived index and has a separate admission lane.
BATCHABLE = LOCAL_READS | DESIGN_READS | {"find_local_assets"}
