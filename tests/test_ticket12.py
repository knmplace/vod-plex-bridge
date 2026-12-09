"""VPB-12: provider-prefixed episode names must not repeat the show name, and the bridge must not
add a Plex library folder that a folder already in the library covers."""
import asyncio

from test_enrichment import fresh_db  # noqa: F401  (puts app/ on sys.path)
import series_generator as sg  # noqa: E402
import plex_libraries  # noqa: E402


def test_provider_prefix_before_the_show_name_is_removed():
    cases = [
        ("EN - NCIS (2003) (US) - S24E05 - Speechless", "NCIS", "Speechless"),
        ("EN - NCIS: Origins (2024) - S03E01 - Don’t You Forget About Me", "NCIS: Origins",
         "Don’t You Forget About Me"),
        ("EN| NCIS (US) - S01E01 - Pilot", "NCIS", "Pilot"),
    ]
    for raw, show, wanted in cases:
        assert sg.clean_episode_title(raw, show) == wanted


def test_other_words_before_the_marker_are_kept():
    title = "Behind NCIS - S01E01 - Pilot"
    assert sg.clean_episode_title(title, "NCIS") == title


def test_prefixed_episode_gets_a_single_name_on_disk():
    series = {"name": "EN - NCIS (2003) (US)", "year": 2003}
    episode = {"id": 7, "name": "EN - NCIS (2003) (US) - S01E01 - Pilot", "season_number": 1,
               "episode_number": 1, "container_extension": "mkv"}
    assert sg.build_synthetic_episode_filename(episode, series) == "NCIS - S01E01 - Pilot [7].mkv"


def _add(monkeypatch, locations, path):
    sent = []

    async def get_section(section_id):
        return {"id": 7, "title": "TV", "locations": locations}

    async def set_locations(section, new):
        sent.append(new)

    monkeypatch.setattr(plex_libraries, "_get_section", get_section)
    monkeypatch.setattr(plex_libraries, "_set_locations", set_locations)
    return asyncio.run(plex_libraries.add_location(7, path)), sent


def test_folder_inside_an_existing_location_is_not_added(monkeypatch):
    assert _add(monkeypatch, ["/share/VOD/series"], "/share/VOD/series/NCIS") == (False, [])
    assert _add(monkeypatch, ["V:\\"], "V:\\NCIS") == (False, [])


def test_sibling_folder_with_a_shared_prefix_is_added(monkeypatch):
    added, sent = _add(monkeypatch, ["/share/VOD/series"], "/share/VOD/series-extra")
    assert added and sent == [["/share/VOD/series", "/share/VOD/series-extra"]]


def test_startup_renames_old_nfos_in_a_show_folder_that_exists(fresh_db, tmp_path, monkeypatch):
    import config
    import database
    import fastapi.staticfiles
    monkeypatch.setattr(fastapi.staticfiles, "StaticFiles", lambda **kw: object())  # main mounts /app/static
    import main

    monkeypatch.setattr(config, "STRM_SERIES_OUTPUT_DIR", str(tmp_path / "out"))
    monkeypatch.setattr(sg, "STRM_SERIES_OUTPUT_DIR", str(tmp_path / "out"))
    season = tmp_path / "out" / "ncis" / "NCIS (2003)" / "Season 01"
    season.mkdir(parents=True)
    (season / "NCIS - S01E01 - EN - NCIS (2003) (US) - S01E01 - Pilot [7].nfo").write_text("old")

    async def run():
        await database.init_db()
        db = await database.get_db()
        await db.execute("INSERT INTO series_categories (id, name, strm_folder) VALUES (1, 'NCIS', 'ncis')")
        await db.execute("INSERT INTO series (id, uuid, name, year, category_id, strm_folder) "
                         "VALUES (1, 's', 'EN - NCIS (2003) (US)', 2003, 1, 'NCIS (2003)')")
        await db.execute("INSERT INTO episodes (id, uuid, series_id, name, season_number, episode_number, "
                         "container_extension, activated) VALUES "
                         "(7, 'e', 1, 'EN - NCIS (2003) (US) - S01E01 - Pilot', 1, 1, 'mkv', 1)")
        await db.commit()
        await main._restore_series_files()

    asyncio.run(run())
    assert [p.name for p in season.iterdir()] == ["NCIS - S01E01 - Pilot [7].nfo"]


ROOT = "/mnt/series"


def _link(monkeypatch, libraries, others, section=7, path=ROOT + "/NCIS"):
    """link_category against a fake Plex holding {section id: [folders]}."""
    sent = []

    async def sections(kind):
        return [{"id": i, "title": "TV", "locations": list(locs)} for i, locs in libraries.items()]

    async def set_locations(sec, new):
        sent.append(new)

    monkeypatch.setattr(plex_libraries, "PLEX_SERIES_MOUNT_ROOT", ROOT)
    monkeypatch.setattr(plex_libraries, "list_sections", sections)
    monkeypatch.setattr(plex_libraries, "_set_locations", set_locations)
    added, note = asyncio.run(plex_libraries.link_category(section, path, "show", others))
    return added, note, sent


def test_plain_series_folder_is_swapped_for_the_category_folders(monkeypatch):
    mine = "/media/TV"
    others = [("Chicagos", ROOT + "/Chicagos", 7), ("Drama", ROOT + "/Drama", 8)]
    added, note, sent = _link(monkeypatch, {7: [mine, ROOT + "/"], 8: [ROOT + "/Drama"]}, others)
    assert sent == [[mine, ROOT + "/NCIS", ROOT + "/Chicagos"]]  # one edit; the user's own folder stays
    assert added == [ROOT + "/NCIS", ROOT + "/Chicagos"]
    assert "removed" in note and ROOT in note


def test_plain_folder_stays_while_a_category_depends_on_it(monkeypatch):
    others = [("Comedy", ROOT + "/Comedy", 999)]
    added, note, sent = _link(monkeypatch, {7: [ROOT, ROOT + "/NCIS"]}, others)
    assert (added, sent) == ([], [])
    assert "Comedy" in note


def test_already_doubled_library_is_repaired(monkeypatch):
    added, note, sent = _link(monkeypatch, {7: [ROOT + "/NCIS", ROOT]}, [])
    assert sent == [[ROOT + "/NCIS"]]
    assert added == [] and "removed" in note


def test_library_without_the_plain_folder_just_gets_the_category(monkeypatch):
    added, note, sent = _link(monkeypatch, {7: ["/media/TV"]}, [])
    assert sent == [["/media/TV", ROOT + "/NCIS"]]
    assert added == [ROOT + "/NCIS"] and note == ""


def test_category_inside_another_of_the_users_folders_is_skipped_with_a_note(monkeypatch):
    added, note, sent = _link(monkeypatch, {7: ["/mnt"]}, [])
    assert (added, sent) == ([], []) and "/mnt" in note
