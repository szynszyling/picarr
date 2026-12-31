# SPDX-License-Identifier: GPL-2.0-or-later
import contextlib
import ctypes
import errno
import hashlib
import os
import shutil
import stat
from pathlib import Path

from mutagen.flac import FLAC
from mutagen.id3 import ID3
from picard.cli.headless import HeadlessTagger
from picard.coverart.image import TagCoverArtImage
from picard.formats.vorbis import VCommentFile
from picard.metadata import Metadata
from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, QSize, Qt
from PyQt6.QtGui import QImageReader

from picard import config

from .store import dump

DIR = os.O_DIRECTORY | os.O_NOFOLLOW


def image_identity(metadata, images=None):
    return sorted(
        dump(
            [
                hashlib.sha256(image.data or b"").hexdigest(),
                sorted(image.types),
                image.comment,
            ]
        )
        for image in (metadata.images if images is None else images)
    )


def preserved(handler, expected, found):
    """Whether the saved tags are the reviewed ones, as this format stores them.

    ID3v2.3, for one, keeps only the year of an original date and joins several
    values into one. Picard describes those conversions itself.
    """
    if expected.keys() != found.keys():
        return False
    wanted = Metadata(expected)
    return all(
        found[key] == values
        or found[key] == list(handler.format_specific_metadata(wanted, key))
        for key, values in expected.items()
    )


def keep_vorbis_fields(handler, working, metadata, patch):
    """Handle comments that Picard cannot write back the way it read them."""
    if not isinstance(handler, VCommentFile):
        return
    try:
        for value in metadata.getall("~rating"):
            float(value)
    except ValueError:
        # Text such as RATING=Clean. Unset, it stays untouched in the file.
        metadata.unset("~rating")
    # Picard reads UNSYNCEDLYRICS as LYRICS but writes only LYRICS, so writing
    # both back would duplicate the text.
    if any(name.partition(":")[0] == "lyrics" for name in patch):
        audio = handler._File(working)
        stale = [
            name
            # Iterating the comments themselves yields pairs, not names.
            for name in (audio.tags or {}).keys()  # noqa: SIM118
            if name.partition(":")[0] == "unsyncedlyrics"
        ]
        if stale:
            for name in stale:
                del audio.tags[name]
            audio.save()
    else:
        for name, _ in list(metadata.rawitems()):
            if name.partition(":")[0] == "lyrics":
                metadata.unset(name)


def rename_exclusive(source_dir, source, target_dir, target):
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    rename.restype = ctypes.c_int
    if rename(source_dir, os.fsencode(source), target_dir, os.fsencode(target), 1):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def safe_relative(value):
    parts = value.split("/")
    if any(
        not part
        or part in {".", ".."}
        or len(os.fsencode(part)) > 255
        or any(
            ord(char) < 32 or ord(char) == 127 or char in '\\:*?"<>|' for char in part
        )
        or part.endswith((".", " "))
        for part in parts
    ):
        raise ValueError("Script produced an invalid or unsafe relative filename.")
    return Path(*parts)


def stamp(info):
    return dump(
        [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
    )


@contextlib.contextmanager
def directory(root, parts=(), expected_root=None, create=()):
    fd = os.open("/", DIR)
    root_parts = Path(root).parts[1:]
    try:
        for depth, component in enumerate((*root_parts, *parts), start=1):
            if component in {"", ".", ".."}:
                raise ValueError("Invalid directory component")
            try:
                child = os.open(component, DIR, dir_fd=fd)
            except FileNotFoundError:
                relative = Path(*parts[: depth - len(root_parts)]).as_posix()
                if depth <= len(root_parts) or relative not in create:
                    raise
                try:
                    os.mkdir(component, 0o755, dir_fd=fd)
                except FileExistsError:
                    pass
                os.fsync(fd)
                child = os.open(component, DIR, dir_fd=fd)
            os.close(fd)
            fd = child
            if expected_root is not None and depth == len(root_parts):
                info = os.fstat(fd)
                if dump([info.st_dev, info.st_ino]) != expected_root:
                    raise ValueError(
                        "The music root points to a different directory or mount."
                    )
        yield fd
    finally:
        os.close(fd)


@contextlib.contextmanager
def opened(parent, name):
    if not name or name in {".", ".."} or "/" in name:
        raise ValueError("Invalid filename")
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Only regular files are supported")
        yield fd, info
    finally:
        os.close(fd)


class Media:
    def __init__(self, settings, artwork):
        self.tagger = HeadlessTagger([], config_file=str(settings))
        config.get_config().setting["clear_existing_tags"] = False
        config.get_config().setting["preserve_images"] = True
        config.get_config().setting["write_id3v23"] = False
        self.registry = self.tagger.format_registry
        self.extensions = set(self.registry.supported_extensions())
        self.artwork = artwork
        self.uploads = artwork / "uploads"
        self.uploads.mkdir(exist_ok=True)
        config.get_config().setting["save_images_to_tags"] = True
        config.get_config().setting["embed_only_one_front_image"] = False

    def load(self, fd, name):
        path = f"/proc/self/fd/{fd}"
        formats = self.registry.extension_to_formats(Path(name).suffix)
        if len(formats) == 1:
            handler = formats[0](path)
        else:
            handler = self.registry.guess_format(path, options=formats)
        if handler is None:
            raise ValueError("Unsupported audio format")
        try:
            metadata = handler._load(path)
            handler.orig_metadata.copy(metadata)
            return handler, metadata
        finally:
            handler.state = handler.State.NORMAL

    def thumbnail(self, metadata):
        for image in sorted(
            metadata.images, key=lambda image: not image.is_front_image()
        ):
            data = image.data
            if data is None or len(data) > 8_000_000:
                continue
            source = QBuffer()
            source.setData(QByteArray(data))
            source.open(QIODevice.OpenModeFlag.ReadOnly)
            reader = QImageReader(source)
            size = reader.size()
            if not size.isValid() or size.width() * size.height() > 16_000_000:
                continue
            reader.setScaledSize(
                size.scaled(QSize(160, 160), Qt.AspectRatioMode.KeepAspectRatio)
            )
            decoded = reader.read()
            output = QBuffer()
            output.open(QIODevice.OpenModeFlag.WriteOnly)
            if decoded.isNull() or not decoded.save(output, "JPEG", 82):
                continue
            content = bytes(output.data())
            digest = hashlib.sha256(content).hexdigest()
            target = self.artwork / f"{digest}.jpg"
            if not target.exists():
                temporary = target.with_suffix(".tmp")
                temporary.write_bytes(content)
                temporary.replace(target)
            return digest
        return None

    def snapshot(self, metadata):
        return {
            key: values
            for key, values in metadata.rawitems()
            if not key.startswith("~")
        }, self.thumbnail(metadata)

    def save_upload(self, data, *, maximum=1200):
        source = QBuffer()
        source.setData(QByteArray(data))
        source.open(QIODevice.OpenModeFlag.ReadOnly)
        reader = QImageReader(source)
        size = reader.size()
        if (
            reader.format().data() not in {b"jpeg", b"png"}
            or not size.isValid()
            or size.width() * size.height() > 8_000_000
        ):
            raise ValueError("Choose a JPEG or PNG with at most eight megapixels.")
        if maximum and max(size.width(), size.height()) > maximum:
            reader.setScaledSize(
                size.scaled(QSize(maximum, maximum), Qt.AspectRatioMode.KeepAspectRatio)
            )
        image = reader.read()
        output = QBuffer()
        output.open(QIODevice.OpenModeFlag.WriteOnly)
        if image.isNull() or not image.save(output, "JPEG", 90):
            raise ValueError("Artwork could not be decoded.")
        content = bytes(output.data())
        digest = hashlib.sha256(content).hexdigest()
        target = self.uploads / f"{digest}.jpg"
        temporary = target.with_suffix(".tmp")
        temporary.write_bytes(content)
        temporary.replace(target)
        thumbnail = QBuffer()
        thumbnail.open(QIODevice.OpenModeFlag.WriteOnly)
        image.scaled(QSize(160, 160), Qt.AspectRatioMode.KeepAspectRatio).save(
            thumbnail, "JPEG", 82
        )
        target = self.artwork / f"{digest}.jpg"
        temporary = target.with_suffix(".tmp")
        temporary.write_bytes(bytes(thumbnail.data()))
        temporary.replace(target)
        return digest

    def prepare(self, source, parent, temporary, name, patch, artwork=None):
        info = os.fstat(source)
        if (
            info.st_nlink != 1
            or info.st_uid != os.geteuid()
            or not info.st_mode & stat.S_IWUSR
        ):
            raise PermissionError(
                "Writes require a writable file owned by the service with one hardlink"
            )
        # The replacement lives beside the original until verification completes.
        # Reserve room for tag growth and format padding as well as the copy.
        art_size = (
            (self.uploads / f"{artwork}.jpg").stat().st_size
            if artwork and artwork != "remove"
            else 0
        )
        required = info.st_size + art_size + len(dump(patch).encode("utf-8")) + 65536
        space = os.fstatvfs(parent)
        if space.f_bavail * space.f_frsize < required:
            raise OSError(errno.ENOSPC, "Not enough space for a verified replacement")
        target = os.open(
            temporary,
            os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=parent,
        )
        try:
            with (
                os.fdopen(os.dup(source), "rb") as src,
                os.fdopen(os.dup(target), "wb") as dst,
            ):
                shutil.copyfileobj(src, dst, length=1024 * 1024)
            os.fchmod(target, stat.S_IMODE(info.st_mode) & 0o777)
            for key in os.listxattr(source):
                os.setxattr(target, key, os.getxattr(source, key))
            if info.st_gid != os.fstat(target).st_gid:
                os.fchown(target, -1, info.st_gid)
            handler, metadata = self.load(target, name)
            before, _ = self.snapshot(metadata)
            original_images = list(metadata.images)
            for key, value in patch.items():
                if value is None:
                    metadata.delete(key)
                else:
                    metadata[key] = value
            if artwork:
                metadata.images.strip_front_images()
            if artwork and artwork != "remove":
                content = (self.uploads / f"{artwork}.jpg").read_bytes()
                if hashlib.sha256(content).hexdigest() != artwork:
                    raise ValueError("The reviewed artwork is unavailable.")
                metadata.images.insert(
                    0,
                    TagCoverArtImage(
                        name,
                        types=["front"],
                        support_types=True,
                        is_front=True,
                        data=content,
                    ),
                )
            intended = metadata.images.copy()
            setting = config.get_config().setting
            expected_images = image_identity(metadata)
            if not setting["save_images_to_tags"]:
                # Embedded pictures stay as they were, apart from an explicit removal.
                expected_images = image_identity(
                    metadata,
                    [
                        image
                        for image in original_images
                        if artwork != "remove" or not image.is_front_image()
                    ],
                )
            elif (
                setting["embed_only_one_front_image"]
                and artwork != "remove"
                and (chosen := list(metadata.images.to_be_saved_to_tags()))
            ):
                expected_images = image_identity(metadata, chosen)
            working = f"/proc/self/fd/{target}"
            keep_vorbis_fields(handler, working, metadata, patch)
            handler._save(working, metadata)
            if artwork == "remove":
                suffix = Path(name).suffix.lower()
                if suffix == ".flac":
                    audio = FLAC(working)
                    pictures = [image for image in audio.pictures if image.type != 3]
                    audio.clear_pictures()
                    for image in pictures:
                        audio.add_picture(image)
                    audio.save()
                elif suffix == ".mp3":
                    audio = ID3(working)
                    for key, frame in list(audio.items()):
                        if frame.FrameID == "APIC" and frame.type == 3:
                            del audio[key]
                    audio.save()
                else:
                    raise ValueError(
                        "Explicit front-cover removal is supported for MP3 and FLAC."
                    )
            if config.get_config().setting["preserve_timestamps"]:
                os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))
            _, verified = self.load(target, name)
            tags, _ = self.snapshot(verified)
            expected = {
                key: value
                for key, value in (before | patch).items()
                if value is not None
            }
            if not preserved(handler, expected, tags):
                raise ValueError("Format did not preserve the reviewed tag values")
            if image_identity(verified) != expected_images:
                raise ValueError("Format did not preserve the reviewed artwork.")
            os.fsync(target)
            return stamp(os.fstat(target)), verified, intended
        finally:
            os.close(target)
