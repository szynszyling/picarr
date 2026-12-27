# SPDX-License-Identifier: GPL-2.0-or-later
"""Evaluate Picard scripts in a disposable process using cached metadata only."""

import json
import resource
import sys
import tempfile
from pathlib import Path

from picard.cli.headless import HeadlessTagger
from picard.metadata import Metadata
from picard.script.parser import ScriptParser
from picard.util.scripttofilename import script_to_filename

from .store import dump

OUTPUT_LIMIT = 4 * 1024 * 1024


def evaluate(request):
    script = request["script"]
    if not request["naming"]:
        expression = ScriptParser().parse(script)
    results = []
    for item in request["items"]:
        metadata = Metadata(item["tags"], length=item["duration"])
        if request["naming"]:
            try:
                output = script_to_filename(
                    script, metadata, settings=request["settings"]
                )
                if len(output) > 4096:
                    raise ValueError(
                        "Filename script produced a path longer than 4096 characters."
                    )
                results.append({"output": output})
            except Exception as exc:  # noqa: BLE001
                results.append({"error": str(exc)[:1024]})
            continue
        before = dict(metadata.rawitems())
        parser = ScriptParser()
        parser.context = metadata
        parser.file = None
        parser.load_functions()
        output = expression.eval(parser)
        after = dict(metadata.rawitems())
        patch = {
            key: after.get(key)
            for key in before.keys() | after.keys()
            if not key.startswith("~") and before.get(key) != after.get(key)
        }
        results.append({"patch": patch, "output": str(output)[:1024]})
    return {"results": results}


def main():
    resource.setrlimit(resource.RLIMIT_AS, (768 * 1024 * 1024,) * 2)
    resource.setrlimit(resource.RLIMIT_CPU, (12, 12))
    resource.setrlimit(resource.RLIMIT_FSIZE, (OUTPUT_LIMIT,) * 2)
    with tempfile.TemporaryDirectory() as temporary:
        tagger = HeadlessTagger([], config_file=str(Path(temporary) / "picard.ini"))
        try:
            print(dump(evaluate(json.load(sys.stdin))))
        except Exception as exc:  # noqa: BLE001
            print(dump({"error": str(exc)[:1024]}))
        finally:
            tagger.run_cleanup()


if __name__ == "__main__":
    main()
