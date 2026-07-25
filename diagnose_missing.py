# SPDX-License-Identifier: MIT
"""
Roblox Material Flattener -- WHY IS THIS MATERIAL NOT BAKED?
===========================================================

Read-only diagnostic.  Changes nothing.

For every material that has no baked PNG on disk, this reports the reason the
flattener would have skipped it, so you know whether re-running the addon will
pick it up or whether something else needs fixing first.

Reasons reported
----------------
  NOT_ON_ANY_MESH   the material is not assigned to any mesh object
                    (the flattener only walks mesh objects)
  NO_UVS            every object using it has no UV map -- the flattener
                    requires UVs, so it never queued the material
  NO_PRINCIPLED     no Principled BSDF found in the node tree
  NOT_YET_BAKED     material is queueable and simply has not been baked yet
                    (almost always the Batch Size limit) -- re-run the addon

HOW TO USE
----------
Scripting workspace -> New -> paste -> Run Script.
Read ROBLOX_MISSING_REPORT in the Text Editor, or the .txt on disk.
"""

import os
import re

import bpy

# --------------------------------------------------------------------------- #
#  CONFIGURATION
# --------------------------------------------------------------------------- #

BAKED_FOLDER = r"C:\Users\faisal\Desktop\EDT\mansion\baked_textures"

REPORT_BLOCK = "ROBLOX_MISSING_REPORT"

# How many material names to list per reason.
EXAMPLES_PER_REASON = 25

_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_REPORT = []


def log(msg):
    _REPORT.append(str(msg))
    print("[Diagnose] {}".format(msg))


def sanitize_filename(name):
    cleaned = _ILLEGAL.sub("_", name)
    cleaned = re.sub(r"\s+", "_", cleaned).strip(" ._")
    return cleaned or "material"


def loose_key(text):
    return re.sub(r"[^a-z0-9]", "", text.lower())


def find_principled(material):
    if not material or not material.use_nodes or material.node_tree is None:
        return None
    tree = material.node_tree
    output = None
    for node in tree.nodes:
        if node.type == "OUTPUT_MATERIAL":
            if node.is_active_output:
                output = node
                break
            if output is None:
                output = node
    if output is not None:
        surface = output.inputs.get("Surface")
        if surface and surface.is_linked:
            linked = surface.links[0].from_node
            if linked.type == "BSDF_PRINCIPLED":
                return linked
    for node in tree.nodes:
        if node.type == "BSDF_PRINCIPLED":
            return node
    return None


def build_disk_index(folder):
    """Return (exact, loose, count) indexes of PNGs in *folder*."""
    exact = {}
    loose = {}
    count = 0
    for entry in os.listdir(folder):
        if not entry.lower().endswith(".png"):
            continue
        full = os.path.join(folder, entry)
        exact[entry.lower()] = full
        stem = os.path.splitext(entry)[0]
        if stem.lower().endswith("_basecolor"):
            stem = stem[: -len("_basecolor")]
        loose.setdefault(loose_key(stem), full)
        count += 1
    return exact, loose, count


def has_png(material, exact_index, loose_index):
    expected = "{}_BaseColor.png".format(sanitize_filename(material.name))
    if expected.lower() in exact_index:
        return True
    return loose_key(material.name) in loose_index


def build_material_usage():
    """
    Map material -> list of mesh objects using it, and note UV availability.

    Returns dict: material_name -> {"objects": [...], "with_uvs": [...]}.
    """
    usage = {}
    for obj in bpy.data.objects:
        if obj.type != "MESH" or obj.data is None:
            continue
        has_uv = bool(obj.data.uv_layers)
        for slot in obj.material_slots:
            mat = slot.material
            if mat is None:
                continue
            entry = usage.setdefault(
                mat.name, {"objects": [], "with_uvs": []}
            )
            entry["objects"].append(obj.name)
            if has_uv:
                entry["with_uvs"].append(obj.name)
    return usage


def classify(material, usage):
    """Return the reason this material was never baked."""
    if find_principled(material) is None:
        return "NO_PRINCIPLED"

    entry = usage.get(material.name)
    if not entry or not entry["objects"]:
        return "NOT_ON_ANY_MESH"
    if not entry["with_uvs"]:
        return "NO_UVS"
    return "NOT_YET_BAKED"


def publish(folder):
    body = "\n".join(_REPORT)
    try:
        block = bpy.data.texts.get(REPORT_BLOCK)
        if block is None:
            block = bpy.data.texts.new(REPORT_BLOCK)
        block.clear()
        block.write(body)
    except Exception as exc:
        print("[Diagnose] text block failed: {}".format(exc))

    try:
        out = os.path.join(folder, "_missing_report.txt")
        with open(out, "w", encoding="utf-8") as handle:
            handle.write(body)
        print("[Diagnose] written to {}".format(out))
    except Exception as exc:
        print("[Diagnose] file write failed: {}".format(exc))

    try:
        tail = _REPORT[-14:]

        def draw(self, _context):
            for line in tail:
                self.layout.label(text=line)

        bpy.context.window_manager.popup_menu(
            draw, title="Missing Bake Diagnosis", icon="INFO"
        )
    except Exception:
        pass


def main():
    del _REPORT[:]
    folder = bpy.path.abspath(BAKED_FOLDER)

    log("=" * 60)
    log("Why are these materials not baked?")
    log("Folder: {}".format(folder))
    log("=" * 60)

    if not os.path.isdir(folder):
        log("ERROR: folder does not exist.")
        publish(os.path.expanduser("~"))
        return

    exact_index, loose_index, png_count = build_disk_index(folder)
    usage = build_material_usage()

    materials = list(bpy.data.materials)
    log("PNGs on disk    : {}".format(png_count))
    log("Materials total : {}".format(len(materials)))

    reasons = {}
    have = 0
    for material in materials:
        if has_png(material, exact_index, loose_index):
            have += 1
            continue
        reason = classify(material, usage)
        reasons.setdefault(reason, []).append(material.name)

    missing_total = len(materials) - have
    log("With a baked PNG: {}".format(have))
    log("Missing a PNG   : {}".format(missing_total))
    log("-" * 60)

    if missing_total == 0:
        log("Every material has a baked texture. Nothing to do.")
        log("=" * 60)
        publish(folder)
        return

    order = ["NOT_YET_BAKED", "NO_UVS", "NOT_ON_ANY_MESH", "NO_PRINCIPLED"]
    for reason in order:
        names = reasons.get(reason)
        if not names:
            continue
        log("{}: {}".format(reason, len(names)))
        for name in names[:EXAMPLES_PER_REASON]:
            log("    {}".format(name))
        if len(names) > EXAMPLES_PER_REASON:
            log("    ... and {} more".format(len(names) - EXAMPLES_PER_REASON))
        log("")

    log("-" * 60)
    log("WHAT TO DO")
    if reasons.get("NOT_YET_BAKED"):
        log("NOT_YET_BAKED  -> re-run the addon (raise Batch Size).")
        log("                  It skips already-flattened materials and")
        log("                  continues with these.")
    if reasons.get("NO_UVS"):
        log("NO_UVS         -> those objects need a UV map before baking.")
        log("                  Select them, Edit Mode, U -> Smart UV Project.")
    if reasons.get("NOT_ON_ANY_MESH"):
        log("NOT_ON_ANY_MESH-> unused materials; safe to ignore.")
    if reasons.get("NO_PRINCIPLED"):
        log("NO_PRINCIPLED  -> not a Principled BSDF material; cannot flatten.")
    log("=" * 60)

    publish(folder)


main()
