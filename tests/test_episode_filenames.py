"""An episode's .nfo and video file names are built from the same title, so a title that
comes back from the provider with a 'Show - S02E06 - ' prefix must not change either name."""
import asyncio
import os

from test_enrichment import fresh_db  # noqa: F401  (puts app/ on sys.path)
import series_generator as sg  # noqa: E402

SERIES = {"name": "Maigret", "year": 2025}


def _ep(name, ext="mp4"):
    return {"id": 708525, "name": name, "season_number": 2, "episode_number": 6,
            "container_extension": ext, "air_date": "2026-11-22", "rating": 0, "description": ""}


def test_prefixed_and_clean_titles_give_the_same_file_name():
    clean = sg.build_synthetic_episode_filename(_ep('"The Yellow Dog" (2)'), SERIES)
    raw = sg.build_synthetic_episode_filename(_ep('Maigret - S02E06 - "The Yellow Dog" (2)'), SERIES)
    assert clean == raw == "Maigret - S02E06 - The Yellow Dog (2) [708525].mp4"


def test_only_a_leading_show_season_prefix_is_removed():
    assert sg.clean_episode_title("Maigret - S02E06 - The Yellow Dog", "Maigret") == "The Yellow Dog"
    assert sg.clean_episode_title("maigret S02E06: The Yellow Dog", "Maigret") == "The Yellow Dog"
    assert sg.clean_episode_title("S02E06 - The Yellow Dog", "Maigret") == "The Yellow Dog"
    assert sg.clean_episode_title("Pilot", "Maigret") == "Pilot"
    assert sg.clean_episode_title("The S02E06 Mystery", "Maigret") == "The S02E06 Mystery"
    assert sg.clean_episode_title("Maigret - S02E06 - ", "Maigret") == "Maigret - S02E06 -"  # nothing left: keep


def test_rewriting_an_episode_replaces_its_old_misnamed_nfo(tmp_path, monkeypatch):
    monkeypatch.setattr(sg, "STRM_SERIES_OUTPUT_DIR", str(tmp_path))
    series = {"id": 1, "name": "Maigret", "year": 2025, "poster_url": None, "strm_folder": "Maigret (2025)"}
    season_dir = tmp_path / "mystery" / "Maigret (2025)" / "Season 02"
    season_dir.mkdir(parents=True)
    old = season_dir / "Maigret - S02E06 - Maigret - S02E06 - The Yellow Dog (2) [708525].nfo"
    old.write_text("old")
    other = season_dir / "Maigret - S02E05 - The Yellow Dog (1) [708519].nfo"
    other.write_text("keep")

    asyncio.run(sg.write_episode_nfo_batch(series, {"strm_folder": "mystery"},
                                           [_ep('"The Yellow Dog" (2)')], overwrite=True))
    names = sorted(os.listdir(season_dir))
    assert names == ["Maigret - S02E05 - The Yellow Dog (1) [708519].nfo",
                     "Maigret - S02E06 - The Yellow Dog (2) [708525].nfo"]
