"""CLI shim — the implementation lives in citybuilder_osm/glbaudit.py so the
export operator can gate on the same audit the command line reports.

    python3 tools/inspect_glb.py city_scene.glb            # human report
    python3 tools/inspect_glb.py city_scene.glb --json     # machine report
    python3 tools/inspect_glb.py city_scene.glb --strict   # exit 1 on any FAIL
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                os.pardir, "citybuilder_osm"))

import glbaudit  # noqa: E402

if __name__ == "__main__":
    sys.exit(glbaudit.main(sys.argv[1:]))
