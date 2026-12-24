"""唱歌音频纯 DSP 自适应切点（P2）回归。

锁定：
- 仅在固定切点附近有限窗口内寻找停顿 / 能量谷 / 节拍候选；
- 无可靠候选或超出 H3 合法段长时回退固定切点；
- 切点连续覆盖原始音频（无丢失、无重叠），并记录来源、置信度与原始切点；
- adaptive=False 与固定切片完全一致。
"""
import itertools
import subprocess
from pathlib import Path

from app.mv import media as mv_media
from app.mv import singing

FPS = 10


def _flat_plan(total_ms: int = 20000, seconds: int = 10) -> list[dict]:
    plan = []
    step = seconds * 1000
    for index, start in enumerate(range(0, total_ms, step), start=1):
        end = min(start + step, total_ms)
        frames = mv_media.legal_frames(end - start)
        plan.append(
            {
                "seq": index,
                "start_ms": start,
                "end_ms": end,
                "target_frames": frames,
                "pad_ms": max(end - start, min(round(frames * 1000 / mv_media.FPS), step)),
                "description": f"seg-{index}",
            }
        )
    return plan


def _envelope(total_ms: int, level: float = 0.5, dips: dict[int, float] | None = None):
    energy = [level] * int(total_ms / 1000 * FPS)
    for ms, value in (dips or {}).items():
        energy[int(ms * FPS / 1000)] = value
    return energy, FPS


def _assert_continuous(plan: list[dict], total_ms: int) -> None:
    min_ms, max_ms = singing._legal_bounds_ms()
    assert plan[0]["start_ms"] == 0
    assert plan[-1]["end_ms"] == total_ms
    for prev, item in itertools.pairwise(plan):
        assert prev["end_ms"] == item["start_ms"], "切点重叠或丢失样本"
    for item in plan:
        duration = item["end_ms"] - item["start_ms"]
        assert min_ms <= duration <= max_ms, duration
        frames = item["target_frames"]
        assert mv_media.MIN_SEGMENT_FRAMES <= frames <= mv_media.MAX_SEGMENT_FRAMES
        assert (frames - mv_media.MIN_SEGMENT_FRAMES) % 17 == 0
        assert item["pad_ms"] >= duration
        assert item["boundary_source"] in singing.BOUNDARY_SOURCES


def test_constant_envelope_falls_back_to_fixed_plan():
    plan = _flat_plan()
    refined = singing.refine_segment_plan(plan, envelope=_envelope(20000))
    assert [item["start_ms"] for item in refined] == [0, 10000]
    assert [item["end_ms"] for item in refined] == [10000, 20000]
    assert all(item["boundary_source"] == singing.BOUNDARY_FIXED for item in refined)
    assert all(item["boundary_confidence"] == 0.0 for item in refined)
    assert [item["target_frames"] for item in refined] == [item["target_frames"] for item in plan]
    # 原始切点信息保留，且不修改入参
    assert refined[0]["original_start_ms"] == 0 and refined[1]["original_start_ms"] == 10000
    assert plan[1]["start_ms"] == 10000


def test_pause_becomes_silence_valley_boundary():
    plan = _flat_plan()
    energy, fps = _envelope(20000, dips={10300: 0.001, 10400: 0.001, 10500: 0.001})
    refined = singing.refine_segment_plan(
        plan,
        envelope=(energy, fps),
        pauses=[{"start_ms": 10300, "end_ms": 10600}],
        bpm=0,
    )
    boundary = refined[1]["start_ms"]
    assert refined[0]["end_ms"] == boundary
    assert 10000 <= boundary <= 10700
    assert refined[1]["boundary_source"] == singing.BOUNDARY_SILENCE
    assert refined[1]["boundary_shift_ms"] == boundary - 10000
    assert refined[1]["boundary_confidence"] >= 0.85
    _assert_continuous(refined, 20000)


def test_energy_valley_becomes_boundary_without_pause():
    plan = _flat_plan()
    energy, fps = _envelope(20000, dips={9400: 0.2})
    refined = singing.refine_segment_plan(plan, envelope=(energy, fps))
    assert refined[1]["start_ms"] == 9400
    assert refined[1]["boundary_source"] == singing.BOUNDARY_ENERGY
    assert 0.4 < refined[1]["boundary_confidence"] <= 0.85
    _assert_continuous(refined, 20000)


def test_beat_candidate_selected_when_dip_sits_on_beat():
    plan = _flat_plan()
    total_ms = 20000
    energy = [0.6 if index % 5 == 0 else 0.3 for index in range(int(total_ms / 1000 * FPS))]
    energy[95] = 0.05  # 9500ms，落在 120 BPM（500ms 一拍）的节拍上
    refined = singing.refine_segment_plan(
        plan, envelope=(energy, FPS), bpm=120, pauses=[]
    )
    assert refined[1]["start_ms"] == 9500
    assert refined[1]["boundary_source"] == singing.BOUNDARY_BEAT
    assert refined[1]["boundary_confidence"] >= 0.5
    _assert_continuous(refined, total_ms)


def test_multiple_boundaries_stay_ordered_and_continuous():
    plan = _flat_plan(total_ms=30000, seconds=10)
    energy, fps = _envelope(30000, dips={10400: 0.25, 19700: 0.3, 20300: 0.05})
    refined = singing.refine_segment_plan(
        plan, envelope=(energy, fps), pauses=[{"start_ms": 20300, "end_ms": 20600}]
    )
    assert len(refined) == 3
    assert refined[1]["boundary_source"] in {
        singing.BOUNDARY_ENERGY, singing.BOUNDARY_SILENCE, singing.BOUNDARY_BEAT, singing.BOUNDARY_FIXED
    }
    assert refined[2]["boundary_source"] in {
        singing.BOUNDARY_ENERGY, singing.BOUNDARY_SILENCE, singing.BOUNDARY_BEAT, singing.BOUNDARY_FIXED
    }
    _assert_continuous(refined, 30000)
    assert [item["description"] for item in refined] == ["seg-1", "seg-2", "seg-3"]
    assert [item["seq"] for item in refined] == [1, 2, 3]


def test_boundary_move_respects_search_window():
    plan = _flat_plan()
    energy, fps = _envelope(20000, dips={8400: 0.2})
    refined = singing.refine_segment_plan(
        plan, envelope=(energy, fps), search_ms=600
    )
    # 8400 在 10000±600 窗口之外 → 不得移动到窗口外
    assert 9400 <= refined[1]["start_ms"] <= 10600


def test_illegal_durations_fall_back_to_fixed_plan():
    plan = _flat_plan(total_ms=9000, seconds=3)  # 每段 3 秒 < H3 最短 124 帧
    energy, fps = _envelope(9000, dips={2800: 0.05})
    refined = singing.refine_segment_plan(
        plan, envelope=(energy, fps), pauses=[{"start_ms": 2800, "end_ms": 3200}]
    )
    assert [item["start_ms"] for item in refined] == [0, 3000, 6000]
    assert [item["end_ms"] for item in refined] == [3000, 6000, 9000]
    assert all(item["boundary_source"] == singing.BOUNDARY_FIXED for item in refined)
    assert all(item["boundary_shift_ms"] == 0 for item in refined)


def test_single_segment_plan_is_fixed():
    plan = _flat_plan(total_ms=8000, seconds=10)
    refined = singing.refine_segment_plan(plan, envelope=_envelope(8000, dips={4000: 0.01}))
    assert len(refined) == 1
    assert refined[0]["start_ms"] == 0 and refined[0]["end_ms"] == 8000
    assert refined[0]["boundary_source"] == singing.BOUNDARY_FIXED


def _write_song_with_pause(path: Path, *, first: float, pause: float, second: float) -> None:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error", "-nostdin",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={first}",
            "-f", "lavfi", "-i", f"anullsrc=r=44100:cl=mono:d={pause}",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={second}",
            "-filter_complex", "[0:a][1:a][2:a]concat=n=3:v=0:a=1[a]",
            "-map", "[a]", "-c:a", "pcm_s16le", str(path),
        ],
        check=True, capture_output=True, timeout=120,
    )


def test_build_singing_plan_adaptive_uses_real_silence(tmp_path):
    wav = tmp_path / "song.wav"
    _write_song_with_pause(wav, first=10.3, pause=0.4, second=9.3)  # 总长 20s，停顿 10.3–10.7s
    fixed = _flat_plan(total_ms=20000)

    refined, analysis = singing.build_singing_plan(
        wav, fixed, "第一句歌词\n第二句歌词", adaptive=True
    )
    assert analysis["adaptive"] is True
    assert analysis["lyric_alignment"] == "estimated"
    assert refined[1]["boundary_source"] == singing.BOUNDARY_SILENCE
    assert 10000 <= refined[1]["start_ms"] <= 10800
    assert refined[1]["boundary_shift_ms"] != 0
    _assert_continuous(refined, 20000)
    assert all(item["section"] in {"主歌", "副歌", "高潮", "停顿"} for item in refined)
    assert all(item["lyric_text"] for item in refined)
    # 输入固定计划未被自适应过程改写
    assert fixed[1]["start_ms"] == 10000 and "section" not in fixed[0]


def test_build_singing_plan_non_adaptive_matches_fixed_plan(tmp_path):
    wav = tmp_path / "song.wav"
    _write_song_with_pause(wav, first=10.3, pause=0.4, second=9.3)
    fixed = _flat_plan(total_ms=20000)
    plan, analysis = singing.build_singing_plan(wav, fixed, "一句歌词", adaptive=False)
    assert analysis["adaptive"] is False
    assert [item["start_ms"] for item in plan] == [0, 10000]
    assert [item["end_ms"] for item in plan] == [10000, 20000]
    assert all(item["boundary_source"] == singing.BOUNDARY_FIXED for item in plan)


def test_analyze_song_accepts_precomputed_envelope(tmp_path):
    wav = tmp_path / "song.wav"
    _write_song_with_pause(wav, first=5.0, pause=0.5, second=4.5)
    envelope = singing._envelope(wav)
    plan_a = _flat_plan(total_ms=10000, seconds=10)
    plan_b = _flat_plan(total_ms=10000, seconds=10)
    a = singing.analyze_song(wav, plan_a, "歌词")
    b = singing.analyze_song(wav, plan_b, "歌词", envelope=envelope)
    assert a == b
    assert plan_a[0]["section"] == plan_b[0]["section"]
