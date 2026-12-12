"""图片工作流画布尺寸：分镜图/场景跟随项目画幅，角色/道具固定画幅。"""

from app.worker.executor import _image_canvas_size, _resolve_image_canvas


def test_keyframe_and_scene_follow_project_aspect_ratio():
    assert _image_canvas_size("9:16") == (1024, 1792)
    assert _image_canvas_size("16:9") == (1792, 1024)
    assert _image_canvas_size("1:1") == (1344, 1344)
    assert _image_canvas_size("16:9", "scene") == (1792, 1024)


def test_character_and_prop_keep_fixed_canvas():
    assert _image_canvas_size("16:9", "character") == (1024, 1792)
    assert _image_canvas_size("16:9", "asset") == (1024, 1792)
    assert _image_canvas_size("9:16", "prop") == (1344, 1344)


def test_unknown_aspect_ratio_falls_back_to_portrait():
    assert _image_canvas_size(None) == (1024, 1792)
    assert _image_canvas_size("4:3") == (1024, 1792)


def test_inherited_small_canvas_is_upgraded_to_hd():
    """历史任务快照里的 768×1344 / 1024×1024 必须被覆盖成高清标准画布。"""
    assert _resolve_image_canvas((768, 1344), "9:16", None) == (1024, 1792)
    assert _resolve_image_canvas((768, 1344), "16:9", None) == (1792, 1024)
    assert _resolve_image_canvas((1024, 1024), "16:9", "prop") == (1344, 1344)
    assert _resolve_image_canvas((1280, 720), "16:9", "scene") == (1792, 1024)
    # 缺省（None / 非整数）同样回落标准画布
    assert _resolve_image_canvas(None, "9:16", "character") == (1024, 1792)


def test_explicit_larger_canvas_is_respected():
    """调用方显式要求更大画布时保留，不强行降级。"""
    assert _resolve_image_canvas((2048, 3584), "9:16", None) == (2048, 3584)
    assert _resolve_image_canvas((1792, 1024), "16:9", None) == (1792, 1024)
