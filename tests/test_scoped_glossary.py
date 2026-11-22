import json,re
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import clipper
from glossary import load_glossary,source_fingerprint


def test_source_name_correction_stays_with_recording_and_escapes_ass():
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        source, other = root / "first.mkv", root / "second.mkv"
        source.write_bytes(b"source")
        other.write_bytes(b"other")
        rule = {"from": "Akihiko Kaya", "to": "Akihiko Kayaba", "source_fingerprint": source_fingerprint(source)}
        path = root / "glossary.json"
        path.write_text(json.dumps({"replacements": [rule]}))
        assert load_glossary(path) == load_glossary(path, source=other) == []
        assert load_glossary(path, include_scoped=True)[0]["source_fingerprint"] == rule["source_fingerprint"]
        words = [clipper.Word(i * .2, i * .2 + .18, " " + token)
                 for i, token in enumerate("It was Akihiko Kaya here".split())]
        # Force the original line break through the name to exercise both subtitle writers.
        with patch("captions.caption_line_break", return_value=3), patch("clipper.caption_line_break", return_value=3), patch("clipper.group_words", return_value=[words]):
            kwargs = {"glossary": load_glossary(path, source=source)}
            srt = clipper._srt(words, 0, 1, **kwargs)
            ass = clipper._ass_text(words, 0, 1, **kwargs)
            assert "Akihiko Kayaba" in srt
            assert "Akihiko Kayaba" in re.sub(r"\{\\kf\d+\}", "", ass)
            assert ass.count(r"{\kf") == 5
            kwargs["glossary"][0]["to"] = r"Akihiko {\b1}Kayaba"
            assert r"\{\\b1\}Kayaba" in clipper._ass_text(words, 0, 1, **kwargs)
        source.write_bytes(b"new source at same path")
        assert not load_glossary(path, source=source)
