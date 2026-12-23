from app.mv.workflow import build_segment_workflow


def _find(wf, class_type):
    return next(node for node in wf.values() if node["class_type"] == class_type)


def test_h3_audio_reference_is_injected_and_unused_slots_removed():
    wf, output_node, prompt = build_segment_workflow(
        prompt="人物 <Picture 2> 跟随 <Audio 1> 演唱。",
        seed=7,
        target_frames=124,
        keyframe_name="portrait.png",
        reference_names=[],
        audio_name="song-clip.wav",
        width=1024,
        height=576,
    )
    h3 = _find(wf, "MiniMaxH3ReferenceToVideo")
    assert h3["inputs"]["ref_audios.ref_audio_0"] == ["40", 0]
    assert not any(key.startswith("ref_audios.") and key != "ref_audios.ref_audio_0" for key in h3["inputs"])
    assert h3["inputs"]["audio_vae"] == ["4", 0]
    assert wf["40"]["inputs"]["audio"] == "song-clip.wav"
    assert "41" not in wf and "42" not in wf
    assert h3["inputs"]["width"] == 1024 and h3["inputs"]["height"] == 576
    assert output_node and "<Audio 1>" in prompt


def test_music_video_workflow_still_prunes_audio_by_default():
    wf, _, _ = build_segment_workflow(
        prompt="普通 MV 人物 <Picture 1>。",
        seed=7,
        target_frames=124,
        keyframe_name="keyframe.png",
        reference_names=[],
    )
    h3 = _find(wf, "MiniMaxH3ReferenceToVideo")
    assert not any(key.startswith("ref_audios.") for key in h3["inputs"])
    assert all(node["class_type"] != "LoadAudio" for node in wf.values())
    assert h3["inputs"]["width"] == 1920 and h3["inputs"]["height"] == 1088
