# SPDX-License-Identifier: GPL-2.0-or-later
"""Bounded cover art requests to public HTTPS hosts."""

import http.client
import ipaddress
import json
import socket
import ssl
import time
from urllib.parse import urljoin, urlsplit

from picard.const import CAA_URL


def approved_host(host):
    return host in {"coverartarchive.org", "archive.org"} or host.endswith(
        ".archive.org"
    )


# The relationship types Picard's "allowed cover art URLs" source follows.
COVER_LINKS = {"cover art link", "has_cover_art_at"}


def linked_covers(release):
    """Cover images that editors linked from a MusicBrainz release."""
    covers = []
    for relation in release.get("relations") or []:
        if (
            relation.get("target-type") != "url"
            or relation.get("type") not in COVER_LINKS
        ):
            continue
        url = (relation.get("url") or {}).get("resource", "")
        parts = urlsplit(url)
        if parts.scheme in {"http", "https"} and parts.hostname:
            covers.append(
                {
                    "url": "https://" + url.partition("://")[2],
                    "label": "Front",
                    "front": True,
                    "linked": True,
                    "source": f"Linked from {parts.hostname}",
                }
            )
    return covers[:3]


def fetch_linked(url, limit, types, _contact):
    """Like ``fetch`` for any public host, without telling it who is asking."""
    return fetch(url, limit, types, None, allowed=bool)


def fetch(url, limit, types, contact, *, allowed=approved_host):
    deadline = time.monotonic() + 15
    for _ in range(5):
        if time.monotonic() >= deadline:
            raise TimeoutError("Artwork provider timed out.")
        endpoint = urlsplit(url)
        host = endpoint.hostname or ""
        if (
            endpoint.scheme != "https"
            or not allowed(host)
            or endpoint.port not in (None, 443)
            or endpoint.username is not None
            or endpoint.password is not None
        ):
            raise ValueError("Artwork provider returned an unsupported image location.")
        connection = http.client.HTTPSConnection(
            host, timeout=5, context=ssl.create_default_context()
        )
        addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        resolved = (ipaddress.ip_address(address[4][0]) for address in addresses)
        public = [
            str(address)
            for address in resolved
            if address.is_global
            and not address.is_multicast
            and not address.is_reserved
        ]
        if not public:
            raise ValueError("Artwork host has no public address.")
        # Connect to the checked address while retaining TLS verification for the provider hostname.
        connection._create_connection = (
            lambda _address, timeout, source_address, address=public[0]: (
                socket.create_connection((address, 443), timeout, source_address)
            )
        )
        try:
            path = endpoint.path or "/"
            if endpoint.query:
                path += "?" + endpoint.query
            connection.request(
                "GET",
                path,
                headers={
                    "User-Agent": f"Picarr/0.1 ({contact})"
                    if contact
                    else "Picarr/0.1",
                    "Accept-Encoding": "identity",
                },
            )
            with connection.getresponse() as response:
                if response.status in {301, 302, 303, 307, 308}:
                    location = response.getheader("Location")
                    if not location:
                        raise ValueError("Artwork provider returned an empty redirect.")
                    url = urljoin(url, location)
                    continue
                if response.status == 404:
                    return None
                if response.status != 200:
                    raise ValueError(
                        f"Artwork provider returned HTTP {response.status}. Try again later."
                    )
                mime = (
                    response.getheader("Content-Type", "")
                    .partition(";")[0]
                    .strip()
                    .lower()
                )
                if mime not in types:
                    raise ValueError(
                        "Artwork provider returned an unsupported content type."
                    )
                content = bytearray()
                while len(content) <= limit:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Artwork provider timed out.")
                    chunk = response.read1(min(65536, limit + 1 - len(content)))
                    if not chunk:
                        return bytes(content)
                    content.extend(chunk)
                raise ValueError(
                    "Artwork provider response exceeds the download limit."
                )
        finally:
            connection.close()
    raise ValueError("Artwork provider returned too many redirects.")


def manifest(release, contact, resolution="500", *, entity="release"):
    content = fetch(
        f"{CAA_URL}/{entity}/{release}", 600_000, {"application/json"}, contact
    )
    if content is None:
        return []
    value = json.loads(content)
    if not isinstance(value, dict) or not isinstance(value.get("images"), list):
        raise TypeError("Artwork provider returned an invalid release manifest.")
    candidates = []
    for image in value["images"][:30]:
        if not isinstance(image, dict) or image.get("approved") is not True:
            continue
        thumbnails = image.get("thumbnails") or {}
        if not isinstance(thumbnails, dict):
            continue
        available = {
            "250": thumbnails.get("250"),
            "500": thumbnails.get("500") or thumbnails.get("small"),
            "1200": thumbnails.get("1200") or thumbnails.get("large"),
            "original": image.get("image"),
        }
        order = {
            "250": ("250", "500", "1200", "original"),
            "500": ("500", "250", "1200", "original"),
            "1200": ("1200", "500", "250", "original"),
            "original": ("original", "1200", "500", "250"),
        }
        url = next(
            (available[key] for key in order[resolution] if available[key]), None
        )
        if not isinstance(url, str):
            continue
        # Older manifests sometimes use HTTP archive URLs for the same TLS endpoints.
        url = (
            url.removeprefix("http://")
            if url.startswith("http://")
            else url.removeprefix("https://")
        )
        image_types = image.get("types")
        label = (
            ", ".join(item[:40] for item in image_types[:6] if isinstance(item, str))
            if isinstance(image_types, list)
            else ""
        )
        candidates.append(
            {
                "url": "https://" + url,
                "label": label or ("Front" if image.get("front") else "Cover"),
                "front": image.get("front") is True,
            }
        )
    return candidates[:6]
