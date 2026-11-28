"""v2.0 视觉采样、雪碧图、游戏双区 HUD 与证据拼板子系统。"""

from core.vision.cache import cleanup_old_frames, find_cached_frame
from core.vision.compositor import (
    compose_comment_image_board,
    compose_contact_sheet,
    compose_gameplay_dual_hud_sheet,
    compose_hud_sheet,
)
from core.vision.ffmpeg import (
    HUD_MAX_WIDTH,
    THUMB_HEIGHT,
    THUMB_MAX_FRAMES,
    MediaExtractor,
    build_filter_complex,
    plan_thumb_fps,
    sample_stream,
)
from core.vision.gameplay_hud import (
    HUD_BOTTOM_FRACTION,
    HUD_CROP_VERSION,
    HUD_FRACTION,
    HUD_PORTRAIT_FRACTION,
    HUD_PORTRAIT_TOP_FRACTION,
    HUD_TOP_FRACTION,
    HUD_WINDOW_CANDIDATES,
    choose_hud_window,
    choose_hud_window_for_images,
    crop_frame_region,
    crop_hud_frame,
    estimate_content_box,
    hud_crop_fraction,
    hud_top_fraction,
    select_gameplay_event_frames,
)
from core.vision.selector import (
    BASE_CURVE,
    GAMEPLAY_FLOOR,
    SceneSelection,
    analyze_changes,
    compute_dhash,
    filter_and_deduplicate_frames,
    hamming_distance,
    hud_interval,
    hud_sheet_count,
    is_blank_or_solid_frame,
    is_loading_or_uniform_frame,
    plan_frame_count,
    plan_sheet_grid,
    select_scene_times,
)
from core.vision.videoshot import parse_pvdata_timestamps, sample_videoshot

__all__ = [
    # selector
    "BASE_CURVE",
    "GAMEPLAY_FLOOR",
    "SceneSelection",
    "compute_dhash",
    "hamming_distance",
    "is_blank_or_solid_frame",
    "is_loading_or_uniform_frame",
    "filter_and_deduplicate_frames",
    "analyze_changes",
    "plan_frame_count",
    "select_scene_times",
    "plan_sheet_grid",
    "hud_interval",
    "hud_sheet_count",
    # gameplay_hud
    "HUD_BOTTOM_FRACTION",
    "HUD_TOP_FRACTION",
    "HUD_PORTRAIT_FRACTION",
    "HUD_PORTRAIT_TOP_FRACTION",
    "HUD_FRACTION",
    "HUD_CROP_VERSION",
    "HUD_WINDOW_CANDIDATES",
    "hud_crop_fraction",
    "hud_top_fraction",
    "estimate_content_box",
    "choose_hud_window",
    "choose_hud_window_for_images",
    "crop_frame_region",
    "crop_hud_frame",
    "select_gameplay_event_frames",
    # ffmpeg
    "THUMB_HEIGHT",
    "THUMB_MAX_FRAMES",
    "HUD_MAX_WIDTH",
    "MediaExtractor",
    "plan_thumb_fps",
    "build_filter_complex",
    "sample_stream",
    # videoshot
    "parse_pvdata_timestamps",
    "sample_videoshot",
    # compositor
    "compose_contact_sheet",
    "compose_hud_sheet",
    "compose_gameplay_dual_hud_sheet",
    "compose_comment_image_board",
    # cache
    "find_cached_frame",
    "cleanup_old_frames",
]
