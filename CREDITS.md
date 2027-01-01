# Credits

## MusicBrainz Picard

Picarr is built on [MusicBrainz Picard](https://picard.musicbrainz.org/), created and maintained by the Picard developers and the [MetaBrainz Foundation](https://metabrainz.org/). Picard provides the audio format handlers, MusicBrainz client, scripting language, clustering and metadata comparison that Picarr runs on. Picarr is an independent project. It is not affiliated with or endorsed by MetaBrainz.

Picard's original authors include Lukáš Lalinský, Robert Kaye, Philipp Wolfer and Sambhav Kothari. The full list, including contributors and translators, is in [Picard's AUTHORS.txt](https://github.com/metabrainz/picard/blob/61277272438e28b230a73f899e6f3777503e9c81/AUTHORS.txt).

- Source: <https://github.com/metabrainz/picard>, included unmodified as a git submodule at commit `61277272438e28b230a73f899e6f3777503e9c81`
- Licence: GPL-2.0-or-later

## Picard icons

The icons in `picarr/static/picard-icons/` are copied from Picard's `resources/images`. Picard's attribution for them:

> Picard v2.0 interface icons made by Sambhav Kothari <sambhavs.email@gmail.com> and Madebyoliver, Pixel Buddha, Nikita Golubev, Maxim Basinski and Smashicons from www.flaticon.com

## Picarr's icon

`picarr/static/icon.svg` and `icon.png` are original to Picarr. Picarr does not use the Picard or MusicBrainz logos as its own.

## Other components

| Component | Use | Licence |
| --- | --- | --- |
| Noto Sans, Noto Sans JP, JetBrains Mono | Fonts in `picarr/static/fonts/` | See the licence files in that directory |
| [Tailwind CSS](https://tailwindcss.com/) 3.4.17 | Generated `picarr/static/style.css` | MIT |
| [pykakasi](https://codeberg.org/miurahr/pykakasi) | Japanese readings for search | GPL-3.0-or-later |
| [PyQt6](https://riverbankcomputing.com/software/pyqt/) | Required by Picard | GPL-3.0-only |
| [Mutagen](https://github.com/quodlibet/mutagen) | Audio tag access | GPL-2.0-or-later |

Picarr's own Python source is GPL-2.0-or-later; see [LICENSE](LICENSE). Because pykakasi and PyQt6 are GPL-3, a distributed build that includes them must be distributed under GPL-3.0 terms.
