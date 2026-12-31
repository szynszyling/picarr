# SPDX-License-Identifier: GPL-2.0-or-later
"""The files Picard manages beside the audio: covers, extras and empty folders.

Which files and what they are called follows Picard's options. All access goes
through directory descriptors below the music root and never follows symlinks.
"""

import contextlib
import os
import stat
from collections import Counter
from pathlib import Path

from picard.config import get_config
from picard.file import File
from picard.metadata import Metadata
from picard.util import sanitize_filename

from .media import directory, rename_exclusive
from .store import uid


def cover_files(images, tags):
    """Yield ``(stem, extension, data)`` for the images Picard would save to disk."""
    metadata = Metadata(tags)
    setting = get_config().setting
    if not setting["save_images_to_files"]:
        return
    compatible = setting["windows_compatibility"]
    for image in images.to_be_saved_to_files():
        if setting["image_type_as_filename"] and not image.is_front_image():
            pattern = sanitize_filename(image.maintype, win_compat=compatible)
        else:
            pattern = setting["cover_image_filename"]
        # The pattern is a plain name with %variables%, so it names one file
        # in the audio folder. The placeholder folder is only used to check that.
        path = Path(
            image._make_image_filename(pattern, "/cover", metadata, compatible, False)
        )
        data = image.data
        if path.parent == Path("/cover") and data:
            yield path.name, image.extension, data


def _existing(parent, name):
    """``None`` if the name is free, else its content (``b""`` if not a file)."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    except FileNotFoundError:
        return None
    except OSError:
        return b""
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return b""
        return stream.read(32_000_000)


def write_covers(parent, images, tags, mode):
    """Write the cover files into an open folder and return the names written."""
    overwrite = get_config().setting["save_images_overwrite"]
    written, used = [], Counter()
    for stem, extension, data in cover_files(images, tags):
        while True:
            number = used[stem]
            used[stem] += 1
            name = f"{stem} ({number}){extension}" if number else stem + extension
            current = _existing(parent, name)
            if current is None or current == data or overwrite:
                break
        if current == data:
            continue
        temporary = ".picarr-" + uid()
        fd = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent
        )
        try:
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(fd, mode & 0o666)
                stream.write(data)
                stream.flush()
                os.fsync(fd)
            os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
            written.append(name)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=parent)
    return written


def move_additional(source, target, audio_extensions):
    """Move matching extra files once no audio is left in the source folder."""
    patterns = File._compile_move_additional_files_pattern(
        get_config().setting["move_additional_files_pattern"]
    )
    with os.scandir(source) as entries:
        files = [
            entry.name for entry in entries if entry.is_file(follow_symlinks=False)
        ]
    if any(Path(name).suffix.lower() in audio_extensions for name in files):
        return []
    moved = []
    for name in files:
        hidden = name.startswith(".")
        if not any(
            pattern.match(name) and (match_hidden or not hidden)
            for pattern, match_hidden in patterns
        ):
            continue
        # An existing file at the destination is left alone, and so is this one.
        with contextlib.suppress(FileExistsError):
            rename_exclusive(source, name, target, name)
            moved.append(name)
    return moved


def remove_empty_folders(root, parts, expected_root):
    """Remove the folder at ``parts`` and its parents while they are empty."""
    for depth in range(len(parts), 0, -1):
        try:
            with directory(root, parts[: depth - 1], expected_root) as parent:
                os.rmdir(parts[depth - 1], dir_fd=parent)
        except OSError:
            return


def after_move(root, expected_root, source, destination, audio_extensions):
    """Apply Picard's "move additional files" and "delete empty folders"."""
    setting = get_config().setting
    if source.parent == destination.parent:
        return
    if setting["move_additional_files"]:
        with (
            directory(root, source.parts[:-1], expected_root) as old,
            directory(root, destination.parts[:-1], expected_root) as new,
        ):
            move_additional(old, new, audio_extensions)
    if setting["delete_empty_dirs"]:
        remove_empty_folders(root, source.parts[:-1], expected_root)
