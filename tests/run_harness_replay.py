"""Compare the same offline incident across trusted local runtime checkouts."""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

from pytest import MonkeyPatch


def main():
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=root, help="root with collaboration_runtime/")
    parser.add_argument("--planned", action="store_true", help="use the optional plan_delivery protocol")
    parser.add_argument("--runs", type=int, default=3)
    options = parser.parse_args()
    source = options.source.resolve()
    if options.runs < 1 or not (source / "collaboration_runtime/runtime.py").is_file():
        parser.error("provide a local project checkout and a positive run count")

    # Change only the runtime. Keep the same fixture, model and counters on both sides.
    sys.path.insert(0, str(source))
    (root / ".tmp").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root / ".tmp", prefix="replay-") as temp, MonkeyPatch.context() as mp:
        for key in ("TEMP", "TMP", "TMPDIR", "COLLABORATION_STATE_DIR"):
            mp.setenv(key, temp)
        for key in tuple(os.environ):
            if key.startswith(("RUN_LIVE", "RUN_DOCKER")):
                mp.delenv(key)
        from collaboration_runtime import runtime
        from offline_runtime import isolate_configuration

        if not Path(runtime.__file__).resolve().is_relative_to(source / "collaboration_runtime"):
            raise RuntimeError("Loaded the wrong runtime")
        isolate_configuration(Path(temp), mp)
        from test_harness_replay import replay

        for i in range(options.runs):
            sample = replay(Path(temp) / f"run-{i}", planned=options.planned, real_waits=True)
            print(json.dumps({"run": i + 1, **sample}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
