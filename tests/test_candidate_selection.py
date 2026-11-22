import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from benchmark_candidates import build_benchmark
import clipper
from clipper import (
    VideoInfo, Word, _read_analysis_cache, _robust_normalize, deduplicate_candidates, detect_activity_regions, extract_speech_regions,
    generate_candidates, process_video, rank_candidates, refine_clip_boundaries,
    select_clips, select_diverse_candidates, parse_time_ranges,
)


def test_question_explanation_requires_a_timely_extended_response():
    script = "Why use dry sand? Because water makes hot oil splatter. When flames spread, leave the kitchen immediately."
    words = [Word(i, i + .8, token) for i, token in enumerate(script.split())]
    assert clipper._question_explanation(words, 0, len(words))
    assert not clipper._question_explanation(words, 4, len(words))
    assert not clipper._question_explanation(words, 0, len(words) + 8)
    delayed = words[:4] + [Word(w.start + 8, w.end + 8, w.text) for w in words[4:]]
    assert not clipper._question_explanation(delayed, 0, len(words) + 8)


class CandidateSelectionTests(unittest.TestCase):
    def test_sustained_background_audio_does_not_hide_visually_distinct_events(self):
        duration = 1200
        audio = [0.] * duration
        audio[100:1100] = [.25] * 1000
        motion = [0.] * duration
        for start in (200, 810):
            motion[start:start + 26] = [9.] * 26
        report = select_clips(duration, motion, audio, [], [], None)
        self.assertEqual(1, len(report["activity_regions"]))
        self.assertEqual(2, len(report["selected"]))
        for clip, center in zip(report["selected"], (213, 823)):
            self.assertLessEqual(clip["start"], center)
            self.assertGreaterEqual(clip["end"], center)

    def test_question_followup_requires_a_subsequent_complete_nonquestion(self):
        words = [Word(i, i + .4, "why?" if i == 11 else "answer." if i == 23 else "word") for i in range(24)]
        data = generate_candidates(30, [], [], [], words, 20, 30)
        self.assertTrue(any("question_followup" in c["sources"] for c in data["candidates"]))
        data = generate_candidates(30, [], [], [], words[:-1], 20, 30)
        self.assertFalse(any("question_followup" in c["sources"] for c in data["candidates"]))

    def test_automatic_long_recordings_keep_separated_silent_events_across_source(self):
        for hours in (3, 5):
            duration = hours * 3600
            motion = [0.] * duration
            events = list(range(120, duration, 600))
            for start in events:
                motion[start:start + 25] = [9.] * 25
            selection = select_clips(duration, motion, [], [], [], None)
            self.assertEqual(hours * 12, clipper.automatic_clip_limit(duration))
            self.assertEqual(len(events), len(selection["selected"]))
            for start, clip in zip(events, selection["selected"]):
                self.assertLessEqual(clip["start"], start + 10)
                self.assertGreaterEqual(clip["end"], start + 15)
            self.assertEqual(3, len(select_clips(duration, motion, [], [], [], 3)["selected"]))
        self.assertEqual([], select_clips(duration, [], [], [], [], None)["selected"])

    def test_scene_proposals_produce_variable_durations(self):
        result = generate_candidates(100, [0.0] * 100, [0.0] * 100, [25, 51, 78], [], 20, 55)
        durations = {round(c["end"] - c["start"]) for c in result["candidates"] if "scene" in c["sources"]}
        self.assertTrue({25, 26, 27, 49, 51, 53}.intersection(durations))
        self.assertGreater(len(durations), 1)

    def test_activity_windows_offer_multiple_proposal_lengths(self):
        motion = [0.0] * 120
        motion[43:48] = [8.0] * 5
        result = generate_candidates(120, motion, [0.0] * 120, [], [], 20, 55)
        durations = {round(c["end"] - c["start"]) for c in result["candidates"] if "activity" in c["sources"]}
        self.assertTrue({20, 25, 30, 40, 45, 55}.issubset(durations))

    def test_minimum_and_maximum_duration_limits(self):
        motion = [0.0] * 120
        motion[42:50] = [5.0] * 8
        selected = select_clips(120, motion, [0.0] * 120, [42, 50], [], 5, 20, 55)["selected"]
        self.assertTrue(selected)
        self.assertTrue(all(20 <= c["duration"] <= 55 for c in selected))

    def test_short_source_is_skipped_with_explicit_policy(self):
        result = generate_candidates(19, [1.0] * 19, [1.0] * 19, [], [], 20, 55)
        self.assertEqual("skip_below_minimum", result["short_source_policy"])
        self.assertEqual([], result["candidates"])

    def test_candidate_generation_honors_cancellation(self):
        cancelled = threading.Event()
        cancelled.set()
        with self.assertRaises(InterruptedError):
            generate_candidates(120, [0.0] * 120, [0.0] * 120, [20, 40], [], 20, 55, cancelled)

    def test_scene_candidates_retain_boundary_provenance(self):
        result = generate_candidates(90, [0.0] * 90, [0.0] * 90, [22, 48, 72], [], 20, 55)
        scene = next(c for c in result["candidates"] if c["start"] == 0 and c["end"] == 22)
        self.assertEqual("scene", scene["sources"][0])
        self.assertEqual([False, True], scene["scene_edges"])

    def test_audio_only_event_generates_activity_candidate(self):
        audio = [0.0] * 100
        audio[41:52] = [4.0] * 11
        result = generate_candidates(100, [0.0] * 100, audio, [], [], 20, 55)
        self.assertTrue(result["activity_regions"])
        self.assertTrue(any("activity" in c["sources"] for c in result["candidates"]))

    def test_single_audio_peak_is_recorded_as_a_proposal_but_not_selected_by_itself(self):
        audio = [0.0] * 100
        audio[44] = 100.0
        result = select_clips(100, [0.0] * 100, audio, [], [], 5, 20, 55)
        self.assertTrue(any(region["start"] <= 44 < region["end"] for region in result["activity_regions"]))
        self.assertEqual([], result["selected"])

    def test_speech_units_use_pause_and_sentence_boundaries(self):
        words = [Word(1, 1.2, "hello"), Word(1.3, 1.5, "there."),
                 Word(3, 3.2, "second"), Word(3.3, 3.6, "thought?")]
        regions = extract_speech_regions(words)
        self.assertEqual(2, len(regions))
        self.assertTrue(all(region["complete_sentence"] for region in regions))

    def test_long_dialogue_generates_speech_candidate(self):
        words = [Word(float(t), float(t) + 0.2, "spoken") for t in range(10, 40)]
        result = generate_candidates(80, [0.0] * 80, [0.0] * 80, [], words, 20, 55)
        self.assertTrue(any("speech" in c["sources"] for c in result["candidates"]))

    def test_no_audio_and_no_speech_visual_action_remains_eligible(self):
        motion = [0.0] * 100
        motion[40:60] = [8.0] * 20
        selected = select_clips(100, motion, [0.0] * 100, [], [], 3, 20, 55)["selected"]
        self.assertTrue(selected)
        self.assertGreater(max(c["feature_scores"]["average_motion"] for c in selected), 0)

    def test_quiet_static_source_returns_fewer_than_requested(self):
        self.assertEqual([], select_clips(120, [0.0] * 120, [0.0] * 120, [], [], 5, 20, 55)["selected"])

    def test_quiet_static_opening_and_ending_candidates_are_rejected(self):
        cuts = [20, 40, 60, 80, 100]
        report = select_clips(120, [0.0] * 120, [0.0] * 120, cuts, [], 5, 20, 60)
        reasons = [item["reason"] for item in report["rejections"]]
        self.assertTrue(any("intro/title/credit" in reason for reason in reasons))
        self.assertEqual([], report["selected"])

    def test_word_boundaries_are_not_cut_mid_word(self):
        words = [Word(9.5, 10.2, "word"), Word(29.5, 30.3, "ending.")]
        candidate = {"start": 9.8, "end": 29.8, "sources": ["activity"]}
        refined = refine_clip_boundaries(candidate, 60, words, [], 20, 55)
        self.assertEqual((9.5, 30.3), (refined["start"], refined["end"]))

    def test_sentence_boundaries_refine_inside_phrase(self):
        words = [Word(10, 10.3, "A"), Word(10.3, 11, "sentence."),
                 Word(30, 30.3, "Next"), Word(30.3, 31, "one.")]
        refined = refine_clip_boundaries({"start": 10.5, "end": 30.5, "sources": ["speech"]},
                                         60, words, [], 20, 55)
        self.assertEqual((10.0, 31.0), (refined["start"], refined["end"]))
        self.assertTrue(refined["boundary_refinement"]["start_changed"])

    def test_boundary_context_margin_is_configurable(self):
        words = [Word(10, 10.3, "A"), Word(10.3, 11, "sentence.")]
        candidate = {"start": 12.0, "end": 35.0, "sources": ["speech"]}
        included = refine_clip_boundaries(candidate, 60, words, [], 20, 55, context_margin=3)
        refined = refine_clip_boundaries(candidate, 60, words, [], 20, 55, context_margin=0.1)
        self.assertEqual(10, included["start"])
        self.assertEqual(12, refined["start"])

    def test_mid_sentence_opening_is_extended_to_complete_speech_unit(self):
        words = [Word(10, 10.2, "I"), Word(10.2, 10.5, "think"), Word(10.5, 11, "so."),
                 Word(30, 30.2, "That"), Word(30.2, 31, "works.")]
        refined = refine_clip_boundaries({"start": 10.7, "end": 31, "sources": ["speech"]},
                                         60, words, [], 20, 55, context_margin=4)
        self.assertEqual(10, refined["start"])
        self.assertTrue(refined["boundary_valid"])

    def test_sentence_extension_that_exceeds_maximum_is_rejected(self):
        words = [Word(54, 56, "continuation.")]
        refined = refine_clip_boundaries({"start": 20, "end": 55, "sources": ["activity"]},
                                         70, words, [], 20, 35)
        self.assertFalse(refined["boundary_valid"])

    def test_action_only_candidate_has_neutral_hook_score(self):
        candidate = {"start": 20, "end": 50, "sources": ["activity"]}
        ranked = rank_candidates([candidate], 80, [0.0] * 80, [0.0] * 80, [], [], 20, 55)
        self.assertEqual(0.5, ranked[0]["feature_scores"]["opening_hook_quality"])

    def test_time_ranges_accept_seconds_and_timecodes(self):
        self.assertEqual([(10.5, 30.0), (120.0, 180.25)],
                         parse_time_ranges("10.5-30; 00:02:00-00:03:00.25"))
        for invalid in ("4-4", "5-2", "00:99:00-00:99:30", "x-y"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                parse_time_ranges(invalid)

    def test_scoring_weights_can_be_overridden(self):
        candidate = {"start": 20.0, "end": 40.0, "sources": ["activity"], "scene_edges": [False, False]}
        motion = [0.0] * 100
        motion[20:40] = [5.0] * 20
        weighted = rank_candidates([candidate], 100, motion, [0.0] * 100, [], [], 20, 55,
                                   weights={"average_motion": 1.0})
        self.assertEqual(1.0, weighted[0]["score"])

    def test_candidate_overlap_deduplication_uses_iou(self):
        candidates = [{"start": 0, "end": 25, "score": 0.8}, {"start": 2, "end": 27, "score": 0.6},
                      {"start": 40, "end": 65, "score": 0.5}]
        kept, rejected = deduplicate_candidates(candidates, 0.35)
        self.assertEqual(2, len(kept))
        self.assertEqual("overlap duplicate", rejected[0]["reason"])
        self.assertGreater(rejected[0]["iou"], 0.35)

    def test_diversity_applies_configured_minimum_distance(self):
        def item(start, end, score):
            return {"start": start, "end": end, "score": score,
                    "feature_scores": {"average_motion": 0.5, "average_audio_energy": 0.2,
                                       "speech_density": 0.0, "dialogue_completeness": 0.0,
                                       "scene_transition_quality": 0.0}}
        selected, rejected = select_diverse_candidates([item(0, 20, .9), item(24, 44, .8)], 2, 100, 5)
        self.assertEqual(1, len(selected))
        self.assertEqual("duplicate or too close", rejected[0]["reason"])

    def test_category_diversity_is_configurable_and_recorded(self):
        def candidate(start, end, score, category):
            return {"start": start, "end": end, "score": score, "semantic_category": category,
                    "feature_scores": {"average_motion": .4, "average_audio_energy": .4,
                                       "speech_density": .2, "dialogue_completeness": .2}}
        values = [candidate(0, 20, .9, "ACTION_COMBAT"),
                  candidate(60, 80, .81, "ACTION_COMBAT"),
                  candidate(30, 50, .78, "COMEDY_REACTION")]
        selected, _ = select_diverse_candidates(values, 2, 100, category_weight=.15)
        self.assertEqual(["ACTION_COMBAT", "COMEDY_REACTION"], [c["semantic_category"] for c in selected])
        self.assertEqual(.15, selected[1]["selection_diversity"]["category_bonus"])

    def test_coverage_bonus_spreads_quality_comparable_candidates(self):
        features = {"average_motion": .5, "average_audio_energy": .3, "speech_density": .2,
                    "dialogue_completeness": .8, "scene_transition_quality": .2}
        values = [{"start": 2, "end": 22, "score": .90, "feature_scores": features.copy()},
                  {"start": 26, "end": 46, "score": .87, "feature_scores": features.copy()},
                  {"start": 62, "end": 82, "score": .82, "feature_scores": features.copy()}]
        selected, _ = select_diverse_candidates(values, 2, 100)
        self.assertEqual([0, 1], [item["selection_diversity"]["temporal_region"] for item in selected])
        self.assertEqual(.08, selected[1]["selection_diversity"]["coverage_bonus"])

    def test_manual_include_and_exclude_ranges_filter_candidates(self):
        motion = [0.0] * 120
        motion[50:70] = [8.0] * 20
        report = select_clips(120, motion, [0.0] * 120, [30, 50, 70, 90], [], 5, 20, 55,
                              include_ranges=[(40, 100)], exclude_ranges=[(60, 65)])
        self.assertTrue(all(40 <= clip["start"] and clip["end"] <= 100 for clip in report["selected"]))
        self.assertTrue(any(item["reason"] == "outside manual include ranges" for item in report["rejections"]))
        self.assertTrue(any(item["reason"] == "overlaps manual exclude range" for item in report["rejections"]))

    def test_single_category_and_heuristic_fallback_add_no_category_bonus(self):
        candidates = []
        for start in (0, 30):
            candidates.append({"start": start, "end": start + 20, "score": .8,
                               "semantic_category": "ACTION_COMBAT",
                               "feature_scores": {"average_motion": .4, "average_audio_energy": .4,
                                                  "speech_density": .2, "dialogue_completeness": .2}})
        selected, _ = select_diverse_candidates(candidates, 2, 100)
        self.assertTrue(all(item["selection_diversity"]["category_bonus"] == 0 for item in selected))
        for candidate in candidates:
            candidate.pop("semantic_category")
        selected, _ = select_diverse_candidates(candidates, 2, 100)
        self.assertEqual(2, len(selected))
        self.assertTrue(all(item["selection_diversity"]["category_weight"] == 0 for item in selected))

    def test_insufficient_candidate_count_does_not_fill_with_weak_clips(self):
        motion = [0.0] * 100
        motion[20:40] = [9.0] * 20
        result = select_clips(100, motion, [0.0] * 100, [], [], 5, 20, 55)
        self.assertLess(len(result["selected"]), 5)

    def test_robust_candidate_features_are_bounded_with_extreme_outlier(self):
        motion = [0.1] * 100
        motion[50] = 1e9
        candidates = generate_candidates(100, motion, [0.0] * 100, [25, 50, 75], [], 20, 55)["candidates"]
        ranked = rank_candidates(candidates, 100, motion, [0.0] * 100, [25, 50, 75], [], 20, 55)
        self.assertTrue(all(0 <= c["score"] <= 1 for c in ranked))
        self.assertTrue(all(0 <= value <= 1 for c in ranked for value in c["feature_scores"].values() if isinstance(value, float)))

    def test_invalid_signal_values_are_sanitized(self):
        self.assertEqual([0.0, 0.0, 1.0], _robust_normalize([float("nan"), None, 5.0]))

    def test_corrupt_analysis_cache_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "analysis_cache.json"
            cache.write_text(json.dumps({"schema": 1, "fingerprint": "same", "motion": ["bad"],
                                         "audio_energy": [0.0], "scene_cuts": []}), encoding="utf-8")
            self.assertIsNone(_read_analysis_cache(cache, "same"))

    def test_unresolvable_word_safe_boundary_is_marked_invalid(self):
        candidate = {"start": 0.0, "end": 55.0, "sources": ["activity"]}
        words = [Word(0.0, 60.0, "long")]
        refined = refine_clip_boundaries(candidate, 80, words, [], 20, 55)
        self.assertFalse(refined["boundary_valid"])

    def test_candidate_report_is_json_serializable(self):
        motion = [0.0] * 80
        motion[30:50] = [4.0] * 20
        report = select_clips(80, motion, [0.0] * 80, [30, 50], [], 3, 20, 55)
        payload = json.loads(json.dumps(report))
        self.assertIn("candidate_count", payload)
        self.assertIn("rejected_count", payload)
        self.assertTrue(all("feature_scores" in candidate for candidate in payload["candidates"]))

    def test_synthetic_benchmark_detects_known_events_without_invalid_boundaries(self):
        result = build_benchmark()
        self.assertEqual(1.0, result["metrics"]["candidate_recall"])
        self.assertEqual(1.0, result["metrics"]["selected_interval_precision"])
        self.assertEqual(0, result["metrics"]["invalid_boundary_count"])
        self.assertEqual(0.0, result["metrics"]["selected_duplicate_rate"])

    def test_short_source_manifest_records_skip_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "short.mp4"
            source.write_bytes(b"source")
            with patch("clipper.probe", return_value=VideoInfo(12, 1920, 1080, 30, False, 0)):
                progress = []
                count = process_video(source, root / "out", "tiny", 1, 20, 55, __import__("threading").Event(), progress.append)
            manifest = next((root / "out").rglob("analysis.json"))
            data = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertEqual(0, count)
            self.assertEqual("skip_below_minimum", data["candidate_selection"]["short_source_policy"])
            self.assertIn("shorter than", "\n".join(progress))

    def test_legacy_manifest_is_read_and_reprocessed_with_new_engine(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "episode.mp4"
            source.write_bytes(b"source")
            source_stat = source.stat()
            out = root / "out"
            suffix = __import__("hashlib").sha1(str(source.resolve()).casefold().encode()).hexdigest()[:8]
            folder = out / f"episode_{suffix}"
            folder.mkdir(parents=True)
            (folder / "clip_001.mp4").write_bytes(b"old clip")
            (folder / "analysis.json").write_text(json.dumps({
                "source_size": source_stat.st_size, "source_mtime_ns": source_stat.st_mtime_ns,
                "settings": {"model": "tiny", "clip_count": 1, "min_length": 20, "max_length": 55, "encoder": "auto"},
                "clips": [{"filename": "clip_001.mp4"}],
            }), encoding="utf-8")
            selection = {"candidate_count": 0, "rejected_count": 0, "selected_count": 0,
                         "short_source_policy": "none", "activity_regions": [], "speech_regions": [],
                         "candidates": [], "selected": [], "rejections": []}
            with patch("clipper.probe", return_value=VideoInfo(120, 1920, 1080, 30, False, 0)), \
                 patch("clipper._motion", return_value=[0.0] * 120), \
                 patch("clipper._scene_cuts", return_value=([], "none")), \
                 patch("clipper.select_clips", return_value=selection) as select:
                process_video(source, out, "tiny", 1, 20, 55, __import__("threading").Event(), lambda _message: None)
            select.assert_called_once()
            updated = json.loads((folder / "analysis.json").read_text(encoding="utf-8"))
            self.assertEqual(0, updated["candidate_selection"]["selected_count"])
            self.assertEqual("scene-aware-variable-v4", updated["settings"]["candidate_engine"])

    def test_analysis_arrays_are_reused_when_clip_settings_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "episode.mp4"
            source.write_bytes(b"source")
            selection = {"candidate_count": 0, "rejected_count": 0, "selected_count": 0,
                         "short_source_policy": "none", "activity_regions": [], "speech_regions": [],
                         "candidates": [], "selected": [], "rejections": []}
            with patch("clipper.probe", return_value=VideoInfo(120, 1920, 1080, 30, False, 0)), \
                 patch("clipper._motion", return_value=[1.0] * 120) as motion, \
                 patch("clipper._scene_cuts", return_value=([30.0, 75.0], "2 cuts")) as scenes, \
                 patch("clipper.select_clips", return_value=selection):
                process_video(source, root / "out", "tiny", 1, 20, 55, __import__("threading").Event(), lambda _message: None)
                process_video(source, root / "out", "tiny", 2, 20, 55, __import__("threading").Event(), lambda _message: None)
            motion.assert_called_once()
            scenes.assert_called_once()
            cache = next((root / "out").rglob("analysis_cache.json"))
            cached = json.loads(cache.read_text(encoding="utf-8"))
            self.assertEqual(2, cached["schema"])
            self.assertTrue(cached["motion"])

    def test_personal_preview_reuses_validated_cache_across_isolated_job_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "episode.mp4"
            source.write_bytes(b"source")
            cache_root = root / "persistent-cache"
            selection = {"candidate_count": 0, "rejected_count": 0, "selected_count": 0,
                         "short_source_policy": "none", "activity_regions": [], "speech_regions": [],
                         "candidates": [], "selected": [], "rejections": []}
            with patch("clipper.probe", return_value=VideoInfo(120, 1920, 1080, 30, False, 0)), \
                 patch("clipper._motion", return_value=[1.0] * 120) as motion, \
                 patch("clipper._scene_cuts", return_value=([30.0], "1 cut")), \
                 patch("clipper.select_clips", return_value=selection), \
                 patch("clipper.transcribe", return_value=clipper.TranscriptionResult(
                     None, [], "no_audio_track", "none", "none", outcome="NO_AUDIO")) as transcription:
                job_a, job_b = root / "jobs" / "job-a", root / "jobs" / "job-b"
                process_video(source, job_a, "tiny", 2, 20, 55, __import__("threading").Event(), lambda _message: None,
                              cache_root=cache_root, job_output_folder=job_a)
                process_video(source, job_b, "tiny", 2, 20, 55, __import__("threading").Event(), lambda _message: None,
                              cache_root=cache_root, job_output_folder=job_b)
            motion.assert_called_once()
            self.assertTrue((job_a / "analysis.json").is_file())
            self.assertTrue((job_b / "analysis.json").is_file())
            self.assertFalse((job_a / "analysis_cache.json").exists())
            self.assertEqual("created", json.loads((job_a / "analysis.json").read_text())["analysis_cache_status"])
            self.assertEqual("reused", json.loads((job_b / "analysis.json").read_text())["analysis_cache_status"])
            self.assertTrue((cache_root / "analysis_cache.json").is_file())
            self.assertEqual([cache_root / "transcription.json"] * 2,
                             [call.args[3] for call in transcription.call_args_list])


if __name__ == "__main__":
    unittest.main()
