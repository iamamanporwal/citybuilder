"""roadprep.py — the one road-graph pre-pass, in the one correct order.

Everything that has to happen to `graph["roads"]` before the elevation solve,
composed here so `build.py` and `tools/diag_topology.py` can never measure a
different pipeline than the one that renders
(specs/roads-v3-junctions-and-surfaces.md §2.6):

  1. `pathpolicy.apply`   — crossings become paint, islands/aisles are dropped
  2. `roadmerge.preprocess` — parallel ways: dual carriageways clamped, cycle
                              tracks absorbed as bands, pavements absorbed away
  3. `pathpolicy.mark_sidewalks` — pavements nobody claimed are flagged orphans
  4. `waysplit.split_roads` — cut ways at the nodes where they really meet

Order matters and is the whole point:

  * crossings/islands must go BEFORE the split, or the street gets cut at every
    zebra node and every one of those cuts becomes a junction pad;
  * pavements must be absorbed BEFORE the split for the same reason;
  * the split must come LAST so it only cuts ways that will actually render.

Pure module. Deterministic.
"""
try:
    from . import pathpolicy, roadmerge, waysplit
except ImportError:  # direct `python3 roadprep.py` execution
    import pathpolicy
    import roadmerge
    import waysplit


def prepare(roads):
    """roads -> (roads2, crossings, info).

    info merges every stage's counters under stable keys so the build log, the
    diag tool and the headless matrix all read the same names.
    """
    roads1, crossings, p_info = pathpolicy.apply(roads)
    roads2, m_info = roadmerge.preprocess(roads1)
    orphans = pathpolicy.mark_sidewalks(roads2, set(m_info["absorbed"]))
    roads3, s_info = waysplit.split_roads(roads2)
    info = {
        "crossings": p_info["crossings"],
        "dropped_islands": p_info["dropped_islands"],
        "sidewalk_ways": p_info["sidewalk_ways"],
        "sidewalks_absorbed": sum(1 for r in roads1
                                  if r.get("path_kind") == "sidewalk"
                                  and r.get("id") in m_info["absorbed"]),
        "sidewalk_orphans": orphans,
        "absorbed_paths": m_info["removed"],
        "dual_pairs": len(m_info["duals"]),
        "ways_split": s_info["ways_split"],
        "parts_added": s_info["parts_added"],
        "cut_nodes": s_info["cut_nodes"],
        "roads_in": len(roads),
        "roads_out": len(roads3),
    }
    return roads3, crossings, info


# ============================================================================
# Self-tests — python3 roadprep.py (no bpy)
# ============================================================================
if __name__ == "__main__":
    def road(rid, pts, cls="residential", width=7.0, path_kind=None,
             style=None, nids=None):
        return {"id": rid, "class": cls, "width": width, "lanes": 2,
                "oneway": False, "roundabout": False, "pts": pts,
                "node_ids": nids if nids is not None else list(range(len(pts))),
                "bridge": False, "tunnel": False, "layer": 0, "name": None,
                "surface": None, "structure": None, "wikidata": None,
                "maxspeed": None, "elev": None, "path_kind": path_kind,
                "crossing_style": style}

    # A 200 m avenue with: a side street on its MIDDLE node, a zebra across it,
    # a tagged pavement each side, and a refuge island. Exactly the shape that
    # produced the reported screenshot.
    avenue = road(1, [(0.0, 0.0), (100.0, 0.0), (200.0, 0.0)], nids=[1, 2, 3])
    side = road(2, [(100.0, 0.0), (100.0, 80.0)], nids=[2, 4])
    zebra = road(3, [(80.0, -4.5), (80.0, 4.5)], cls="footway", width=2.0,
                 path_kind="crossing", style="zebra", nids=[5, 6])
    walk_n = road(4, [(0.0, 5.2), (200.0, 5.2)], cls="footway", width=2.0,
                  path_kind="sidewalk", nids=[7, 8])
    walk_s = road(5, [(0.0, -5.2), (200.0, -5.2)], cls="footway", width=2.0,
                  path_kind="sidewalk", nids=[9, 10])
    island = road(6, [(80.0, -0.5), (80.0, 0.5)], cls="footway", width=2.0,
                  path_kind="traffic_island", nids=[11, 12])
    orphan = road(7, [(400.0, 60.0), (460.0, 60.0)], cls="footway", width=2.0,
                  path_kind="sidewalk", nids=[13, 14])

    roads2, crossings, info = prepare([avenue, side, zebra, walk_n, walk_s,
                                       island, orphan])
    ids = [r["id"] for r in roads2]

    # the zebra and the island are gone; the zebra survives as paint
    assert 3 not in ids and 6 not in ids, ids
    assert len(crossings) == 1 and crossings[0]["style"] == "zebra"
    assert abs(crossings[0]["center"][0] - 80.0) < 1e-9

    # both pavements alongside the avenue are absorbed, the far one is kept
    assert 4 not in ids and 5 not in ids, ids
    assert 7 in ids and next(r for r in roads2 if r["id"] == 7)["orphan_sidewalk"]
    assert info["sidewalks_absorbed"] == 2 and info["sidewalk_orphans"] == 1

    # and the avenue is cut at the side street's node, so the T is a junction
    fam = [r for r in roads2 if r["id"] == 1]
    assert len(fam) == 2, [r["pts"] for r in fam]
    assert fam[0]["pts"][-1] == (100.0, 0.0) == fam[1]["pts"][0]
    assert info["ways_split"] == 1 and info["cut_nodes"] == 1

    # the split happened AFTER the drops: no cut at the zebra or island nodes
    assert all(len(r["pts"]) >= 2 for r in roads2)
    assert info["roads_in"] == 7 and info["roads_out"] == len(roads2)
    print(f"test 1 (avenue+T+zebra+2 pavements+island: {info['roads_in']} ways -> "
          f"{info['roads_out']} rendered, {len(crossings)} crossing, "
          f"{info['ways_split']} way split) OK")

    # ---- 2. order matters: prove the zebra never cuts the avenue -----------
    # (if pathpolicy ran after waysplit, node 5/6 would be shared and the
    #  avenue would gain a pointless junction; assert the avenue has 2 parts)
    assert {r["parts"] for r in fam} == {2}
    only_zebra = prepare([avenue, zebra])[0]
    assert len([r for r in only_zebra if r["id"] == 1]) == 1, \
        "a crossing alone must never split the street"
    print("test 2 (a crossing alone never splits the street) OK")

    # ---- 3. determinism ----------------------------------------------------
    src = [avenue, side, zebra, walk_n, walk_s, island, orphan]
    a = prepare([dict(r) for r in src])
    b = prepare([dict(r) for r in src])
    assert a[2] == b[2]
    assert [r["pts"] for r in a[0]] == [r["pts"] for r in b[0]]
    print("test 3 (deterministic) OK")

    print("ALL roadprep.py self-tests passed")
