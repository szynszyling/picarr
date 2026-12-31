# SPDX-License-Identifier: GPL-2.0-or-later
"""Picard's "Tags From File Names".

The matching follows ``TagMatchExpression`` from
``picard/ui/tagsfromfilenames.py`` (© the MusicBrainz Picard authors,
GPL-2.0-or-later), which lives beside Picard's desktop dialog.
"""

import re

from picard.script.parser import normalize_tagname

NUMERIC = {"tracknumber", "totaltracks", "discnumber", "totaldiscs"}
PLACEHOLDER = re.compile(r"(%\w+%)")
MAX_PLACEHOLDERS = 6


def compile_format(expression):
    """Return ``(pattern, {group: tag})``; raise ``ValueError`` if unusable."""
    parts = PLACEHOLDER.split(expression)
    names = parts[1::2]
    if not names:
        raise ValueError("Use at least one placeholder such as %title%.")
    # Each placeholder needs text between it and the next, or matching has no
    # single answer (and can take practically forever).
    if len(names) > MAX_PLACEHOLDERS or "" in parts[2:-2:2]:
        raise ValueError(
            f"Use up to {MAX_PLACEHOLDERS} placeholders with text between them."
        )
    groups, pattern = {}, ["(?:^|/)"]
    for index, part in enumerate(parts):
        if index % 2 == 0:
            pattern.append(re.escape(part))
            continue
        tag = normalize_tagname(part[1:-1])
        if tag.startswith("~"):
            raise ValueError("Hidden variables cannot be read from file names.")
        group = f"g{index}"
        groups[group] = tag
        if tag in NUMERIC:
            value = r"\d+"
        elif tag == "date":
            value = r"\d+(?:-\d+(?:-\d+)?)?"
        else:
            value = r"[^/]*?"
        pattern.append(f"(?P<{group}>{value})")
    pattern.append(r"(?:\.\w+)?$")
    return re.compile("".join(pattern)), groups


def match(compiled, path, *, replace_underscores=False):
    pattern, groups = compiled
    found = pattern.search(path)
    if not found:
        return {}
    result = {}
    for group, tag in groups.items():
        value = found[group].strip()
        if tag in NUMERIC:
            value = value.lstrip("0")
        if replace_underscores:
            value = value.replace("_", " ")
        if value:
            result.setdefault(tag, []).append(value)
    return result
