# SPDX-License-Identifier: GPL-2.0-or-later
"""The Picard options Picarr honours, and how they reach Picard's configuration.

Only options that change what Picarr does belong here. Names, defaults and
behaviour are Picard's; overrides are stored next to Picarr's own preferences
and applied to the in-process Picard configuration before every job.
"""

import json
import re

from picard.config import Option, get_config
from picard.const.scripts import SCRIPTS

from .settings import preferences as configured_preferences
from .store import Problem, dump

PREFIX = "picard:"


def toggle(name, label, help=None):
    return {"name": name, "type": "bool", "label": label, "help": help}


def number(name, label, low, high, help=None):
    return {
        "name": name,
        "type": "int",
        "label": label,
        "min": low,
        "max": high,
        "help": help,
    }


def text(name, label, help=None, *, multiline=False, maximum=200):
    return {
        "name": name,
        "type": "longtext" if multiline else "text",
        "label": label,
        "help": help,
        "max": maximum,
    }


def words(name, label, help=None):
    return {"name": name, "type": "list", "label": label, "help": help}


def several(name, label, choices, help=None):
    """Any number of ``choices``."""
    return {
        "name": name,
        "type": "multi",
        "label": label,
        "choices": choices,
        "help": help,
    }


def characters(name, label, help=None):
    """A replacement for each character of Picard's default table."""
    return {"name": name, "type": "map", "label": label, "help": help}


def choice(name, label, choices, help=None):
    return {
        "name": name,
        "type": "choice",
        "label": label,
        "choices": choices,
        "help": help,
    }


PAGES = [
    {
        "id": "metadata",
        "title": "Metadata",
        "summary": "Translation, artist names, relationships",
        "groups": [
            {
                "title": "Translation",
                "items": [
                    toggle("translate_artist_names", "Translate artist names"),
                    toggle("translate_album_titles", "Translate album titles"),
                    toggle("translate_track_titles", "Translate track titles"),
                    words(
                        "translation_locales",
                        "Preferred languages",
                        "Language codes, best first, such as en, ja.",
                    ),
                    toggle(
                        "translate_from_sortname",
                        "Fall back to the romanised sort name",
                    ),
                    toggle(
                        "translate_artist_names_script_exception",
                        "Leave names in some alphabets untranslated",
                    ),
                    several(
                        "script_exceptions",
                        "Alphabets to leave alone",
                        [[code, label] for code, label in SCRIPTS.items()],
                    ),
                ],
            },
            {
                "title": "Artist names",
                "items": [
                    choice(
                        "standardize_artist_names",
                        "Standardise artist names",
                        [
                            ["none", "As credited on the release"],
                            ["variations", "Standardise spelling variations"],
                            ["all", "Always the artist's current name"],
                        ],
                    ),
                    toggle(
                        "always_standardize_multivalue_artist",
                        "Always standardise the multi-value artist tags",
                    ),
                    toggle("standardize_instruments", "Standardise instrument names"),
                    toggle("standardize_vocals", "Standardise vocal credits"),
                    toggle("prefer_latin_sortnames", "Prefer Latin sort names"),
                    toggle("convert_punctuation", "Use plain ASCII punctuation"),
                    text("va_name", "Various Artists name"),
                ],
            },
            {
                "title": "Relationships",
                "items": [
                    toggle(
                        "release_ars",
                        "Add release relationships",
                        "Producers, engineers, performers and other credits.",
                    ),
                    toggle(
                        "track_ars",
                        "Add track and work relationships",
                        "Composers, lyricists and performers per track. Slower lookups.",
                    ),
                ],
            },
        ],
    },
    {
        "id": "genres",
        "title": "Genres",
        "summary": "Genres from MusicBrainz",
        "groups": [
            {
                "title": "Genres",
                "items": [
                    toggle("use_genres", "Add genres from MusicBrainz"),
                    toggle("artists_genres", "Fall back to the artist's genres"),
                    toggle("folksonomy_tags", "Use all user tags, not only genres"),
                    number(
                        "min_genre_usage",
                        "Minimum usage (%)",
                        0,
                        100,
                        "Keep genres at least this popular compared with the top one.",
                    ),
                    number("max_genres", "Maximum number of genres", 1, 100),
                    choice(
                        "join_genres",
                        "Store several genres as",
                        [
                            ["", "Separate values"],
                            ["; ", "One value, separated by ;"],
                            [" / ", "One value, separated by /"],
                            [", ", "One value, separated by ,"],
                        ],
                    ),
                    text(
                        "genres_filter",
                        "Genres to include or exclude",
                        "One per line: -name excludes, +name includes, * matches any text.",
                        multiline=True,
                        maximum=4000,
                    ),
                ],
            }
        ],
    },
    {
        "id": "tags",
        "title": "Tag writing",
        "summary": "What happens to the file on save",
        "groups": [
            {
                "title": "Saving",
                "items": [
                    toggle(
                        "enable_tag_saving",
                        "Write tags to files",
                        "When off, saving reports an error and changes nothing.",
                    ),
                    toggle("preserve_timestamps", "Keep the file's modified time"),
                    toggle(
                        "clear_existing_tags",
                        "Rewrite tags from scratch",
                        "Drops data Picard cannot read.",
                    ),
                    toggle(
                        "preserve_images", "Keep embedded images when rewriting tags"
                    ),
                    several(
                        "disable_date_sanitization_formats",
                        "Do not tidy dates in",
                        [["vorbis", "FLAC and Ogg"], ["apev2", "APEv2"]],
                        "Otherwise empty months and days are dropped from dates.",
                    ),
                ],
            },
            {
                "title": "FLAC and MP3",
                "items": [
                    toggle("remove_id3_from_flac", "Remove ID3 tags from FLAC"),
                    toggle("remove_ape_from_mp3", "Remove APEv2 tags from MP3"),
                    toggle(
                        "fix_missing_seekpoints_flac", "Repair missing FLAC seek points"
                    ),
                ],
            },
            {
                "title": "ID3 (MP3, AIFF, DSF)",
                "items": [
                    choice(
                        "id3v2_encoding",
                        "Text encoding",
                        [
                            ["utf-8", "UTF-8 (ID3v2.4 only)"],
                            ["utf-16", "UTF-16"],
                            ["iso-8859-1", "ISO-8859-1"],
                        ],
                    ),
                    choice(
                        "id3v23_join_with",
                        "ID3v2.3 multiple-value separator",
                        [["/", "/"], ["; ", ";"], [" / ", "spaced /"]],
                    ),
                    toggle("itunes_compatible_grouping", "iTunes compatible grouping"),
                    toggle("write_id3v1", "Also write ID3v1 tags"),
                ],
            },
            {
                "title": "AAC, AC3 and WAV",
                "items": [
                    toggle("aac_save_ape", "Save APEv2 tags in AAC"),
                    toggle("remove_ape_from_aac", "Remove APEv2 tags from AAC"),
                    toggle("ac3_save_ape", "Save APEv2 tags in AC3"),
                    toggle("remove_ape_from_ac3", "Remove APEv2 tags from AC3"),
                    toggle("write_wave_riff_info", "Write RIFF INFO tags to WAV"),
                    toggle("remove_wave_riff_info", "Remove RIFF INFO tags from WAV"),
                    choice(
                        "wave_riff_info_encoding",
                        "RIFF INFO text encoding",
                        [["windows-1252", "Windows-1252"], ["utf-8", "UTF-8"]],
                    ),
                ],
            },
        ],
    },
    {
        "id": "cover",
        "title": "Cover art",
        "summary": "Embedded pictures and cover files",
        "groups": [
            {
                "title": "Embedded in tags",
                "items": [
                    toggle("save_images_to_tags", "Embed cover art in tags"),
                    toggle(
                        "embed_only_one_front_image",
                        "Embed only one front image",
                        "Other embedded pictures are removed on save.",
                    ),
                ],
            },
            {
                "title": "Cover files",
                "items": [
                    toggle(
                        "save_images_to_files",
                        "Save cover art as files",
                        "Written beside the audio whenever a file is saved.",
                    ),
                    text(
                        "cover_image_filename",
                        "File name",
                        "Without extension. %album% and other variables work.",
                        maximum=100,
                    ),
                    toggle("save_images_overwrite", "Overwrite existing cover files"),
                    toggle("save_only_one_front_image", "Save only one front image"),
                    toggle(
                        "image_type_as_filename",
                        "Name other images after their type",
                    ),
                ],
            },
        ],
    },
    {
        "id": "naming",
        "title": "Moving and file names",
        "summary": "What happens around a move",
        "groups": [
            {
                "title": "When files move",
                "items": [
                    toggle(
                        "move_additional_files",
                        "Move other files along",
                        "Once the last audio file leaves a folder.",
                    ),
                    text("move_additional_files_pattern", "Files to move"),
                    toggle("delete_empty_dirs", "Delete folders left empty"),
                ],
            },
            {
                "title": "Replacements",
                "items": [
                    text("replace_dir_separator", "Replace / in names with", maximum=5),
                    toggle(
                        "replace_spaces_with_underscores",
                        "Replace spaces with underscores",
                    ),
                    characters(
                        "win_compat_replacements",
                        "Windows replacement characters",
                        "Used when Windows-safe names are on.",
                    ),
                ],
            },
        ],
    },
    {
        "id": "lookup",
        "title": "Lookup",
        "summary": "How releases are searched",
        "groups": [
            {
                "title": "Search",
                "items": [
                    toggle(
                        "ignore_file_mbids",
                        "Ignore MusicBrainz IDs already in files",
                    ),
                    number("query_limit", "Results per search", 1, 100),
                    toggle(
                        "use_adv_search_syntax",
                        "Advanced search syntax",
                        "Search text is sent as a Lucene query.",
                    ),
                ],
            },
            {
                "title": "MusicBrainz server",
                "items": [
                    text("server_host", "Server address"),
                    number("server_port", "Port", 1, 65535),
                ],
            },
        ],
    },
    {
        "id": "scanning",
        "title": "Scanning",
        "summary": "Files the library skips",
        "groups": [
            {
                "title": "Ignored files",
                "items": [
                    toggle("ignore_hidden_files", "Ignore hidden files and folders"),
                    text(
                        "ignore_regex",
                        "Ignore paths matching",
                        "A regular expression tested against the path in the library.",
                    ),
                ],
            }
        ],
    },
]

OPTIONS = {
    item["name"]: item
    for page in PAGES
    for group in page["groups"]
    for item in group["items"]
}

# Where Picarr starts out differently from Picard, to leave existing files alone.
DEFAULTS = {"embed_only_one_front_image": False}
HOST = re.compile(r"[A-Za-z0-9.-]{1,253}")


def default(name):
    value = DEFAULTS.get(name, Option.registry[("setting", name)].default)
    return getattr(value, "value", value)


def overrides(db):
    return {
        row["key"].removeprefix(PREFIX): json.loads(row["value"])
        for row in db.execute(
            "SELECT key,value FROM album_preferences WHERE key LIKE 'picard:%'"
        )
    }


def values(db):
    """The effective value of every option, saved here or in Picard's config file."""
    setting = get_config().setting
    saved = overrides(db)
    current = {
        name: saved[name]
        if name in saved
        else getattr(setting[name], "value", setting[name])
        for name in OPTIONS
    }
    if "script_exceptions" not in saved:
        current["script_exceptions"] = script_codes(current["script_exceptions"])
    return current


def script_codes(exceptions):
    """Picard stores ``(script, threshold)`` pairs; Picarr offers the scripts."""
    return [code for code, _ in exceptions]


def catalogue(db):
    current = values(db)
    return [
        page
        | {
            "groups": [
                group
                | {
                    "items": [
                        item
                        | {
                            "value": current[item["name"]],
                            "default": script_codes(default(item["name"]))
                            if item["name"] == "script_exceptions"
                            else default(item["name"]),
                        }
                        for item in group["items"]
                    ]
                }
                for group in page["groups"]
            ]
        }
        for page in PAGES
    ]


def validate(item, value):
    kind, label = item["type"], item["label"]

    def check(condition, message):
        if not condition:
            raise Problem(400, "invalid_setting", f"{label}: {message}")

    if kind == "bool":
        check(type(value) is bool, "expected on or off.")
    elif kind == "int":
        check(
            type(value) is int and item["min"] <= value <= item["max"],
            f"use a number from {item['min']} to {item['max']}.",
        )
    elif kind == "choice":
        check(
            isinstance(value, str) and value in {key for key, _ in item["choices"]},
            "choose one of the listed values.",
        )
    elif kind == "multi":
        allowed = [key for key, _ in item["choices"]]
        check(
            isinstance(value, list) and all(v in allowed for v in value),
            "choose from the listed values.",
        )
    elif kind == "map":
        check(
            isinstance(value, dict)
            and set(value) == set(default(item["name"]))
            and all(
                isinstance(v, str)
                and len(v) <= 3
                and v.isprintable()
                and not set(v) & (set(value) | set("/\\"))
                for v in value.values()
            ),
            "use up to 3 characters that are safe in Windows file names.",
        )
    elif kind == "list":
        check(
            isinstance(value, list)
            and len(value) <= 20
            and all(
                isinstance(v, str) and re.fullmatch(r"[A-Za-z_-]{2,20}", v)
                for v in value
            ),
            "use language codes such as en or ja.",
        )
    else:
        check(
            isinstance(value, str)
            and len(value) <= item["max"]
            and "\x00" not in value,
            f"use up to {item['max']} characters.",
        )
        if item["name"] == "server_host":
            check(HOST.fullmatch(value), "enter a host name without http://.")
        if item["name"] == "cover_image_filename":
            check(
                value.strip(". ") and not set(value) & set("/\\$"),
                "enter a plain file name without folders or functions.",
            )
        if item["name"] == "va_name":
            check(value.strip(), "cannot be empty.")
        if item["name"] == "replace_dir_separator":
            check(not set(value) & set("/\\"), "cannot contain a slash.")
        if item["name"] == "ignore_regex" and value:
            try:
                re.compile(value)
            except re.error as exc:
                check(False, f"not a valid regular expression ({exc}).")
    return value


def save(db, data):
    """Store new values; ``None`` restores Picard's default."""
    if not data or not isinstance(data, dict) or set(data) - set(OPTIONS):
        raise Problem(400, "invalid_setting", "Unknown settings field.")
    for name, value in data.items():
        value = default(name) if value is None else validate(OPTIONS[name], value)
        db.execute(
            "INSERT OR REPLACE INTO album_preferences VALUES (?,?)",
            (PREFIX + name, dump(value)),
        )


def apply(db):
    """Bring Picard's configuration in line with the saved preferences.

    Options nobody has changed in Picarr are left to Picard's config file.
    """
    setting = get_config().setting
    prefs = configured_preferences(db)
    wanted = overrides(db) | {
        "write_id3v23": prefs["id3_tag_version"] == "2.3",
        "windows_compatibility": prefs["windows_names"],
        "ascii_filenames": prefs["ascii_names"],
        "preserved_tags": prefs["preserve_tags"],
        "preferred_release_countries": prefs.get("countries", []),
    }
    if "script_exceptions" in wanted:
        # Picard's own dialog adds a script with a threshold of zero.
        wanted["script_exceptions"] = [
            (code, 0) for code in wanted["script_exceptions"]
        ]
    for name, value in wanted.items():
        current = setting[name]
        if getattr(current, "value", current) != value:
            setting[name] = value
