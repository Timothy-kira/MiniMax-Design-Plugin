"""Tool groups shared by protocol routing and the registry."""
LOCAL_READS = frozenset({"video_status", "list_cards", "list_loras", "list_components", "list_task_handoffs", "audit_video_claims",
                         "relax_dependency_status", "colab_overview", "job_report", "split_storyboard", "verify_split",
                         "sync_storyboard_splits", "review_dialogue_draft", "series_index", "find_audio_assets",
                         "probe_edit_media", "probe_edit_color", "scan_device_media", "device_import_status",
                         "audio_separation_status"})
DESIGN_READS = frozenset({"design_projects", "design_asset_search", "design_asset_members", "find_design_tasks",
                         "read_design_workflow"})
# A local inventory lookup can rebuild the derived index and has a separate admission lane.
BATCHABLE = LOCAL_READS | DESIGN_READS | {"find_local_assets"}
