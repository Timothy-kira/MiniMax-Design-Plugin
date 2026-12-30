"""Tool groups shared by protocol routing and the registry."""
LOCAL_READS = frozenset({
    "video_status", "list_cards", "list_loras", "list_components", "list_task_handoffs", "audit_video_claims",
    "relax_dependency_status", "colab_overview", "job_report", "split_storyboard", "verify_split",
    "sync_storyboard_splits", "review_dialogue_draft", "series_index", "find_audio_assets",
    "probe_edit_media", "inspect_edit_media", "inspect_edit_audio", "audio_separation_status",
})
# A local inventory lookup can rebuild the derived index and has a separate admission lane.
BATCHABLE = LOCAL_READS | {"find_local_assets"}
