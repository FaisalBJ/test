# SPDX-License-Identifier: MIT
"""
Roblox Material Flattener -- SCENE REPAIR + DIAGNOSTIC SCRIPT (v2)
==================================================================

Repairs a scene whose textures were already baked but whose node trees were not
rewired, turning every material into:

    Image Texture (baked PNG) ---> Principled BSDF (Base Color)

It does NOT bake anything -- it only relinks using the PNGs already on disk.

WHY v2
------
v1 could appear to "do nothing" for two reasons:
  * its report only went to the System Console, which is hidden by default
    on Windows, so you never saw it; and
  * it matched PNGs by exact filename, so any naming drift produced a silent
    "no PNG found".

This version:
  * writes the report into a Blender TEXT BLOCK you can read in the Text Editor
    (named ROBLOX_REPAIR_REPORT) and to a .txt file on disk;
  * pops up a summary dialog in the UI;
  * matches filenames loosely (case / punctuation / spaces insensitive), and
    tells you exactly what it saw when a match fails.

HOW TO USE
----------
1.  SAVE A COPY OF YOUR .BLEND FIRST -- this edits materials in place.
2.  Scripting workspace -> New -> paste this file -> Run Script.
3.  Read ROBLOX_REPAIR_REPORT in the Text Editor's datablock dropdown.

Set DRY_RUN = True to report without changing anything.
"""

import os
import re

import bpy

# --------------------------------------------------------------------------- #
#  CONFIGURATION
# --------------------------------------------------------------------------- #

BAKED_FOLDER = r"C:\Users\faisal\Desktop\EDT\mansion\baked_textures"

# True  = report only, change nothing.
# False = actually repair the materials.
DRY_RUN = False

# Remove the old nodes that used to drive Base Color.  Nodes still needed by any
# other socket are detected and preserved automatically.
DELETE_OLD_BASECOLOR_NODES = True

# Name of the text datablock the report is written into.
REPORT_BLOCK = "ROBLOX_REPAIR_REPORT"

FINAL_NODE_TAG = "ROBLOX_FLATTEN_BASECOLOR"

_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

# Collects every report line so we can show it in several places.
_REPORT = []


def log(msg):
    """Record a line and echo it to the console."""
    _REPORT.append(str(msg))
    print("[Repair] {}".format(msg))


# --------------------------------------------------------------------------- #
#  Name handling
# --------------------------------------------------------------------------- #


def sanitize_filename(name):
    """Matches the addon's sanitizer (used to build the expected PNG name)."""
    cleaned = _ILLEGAL.sub("_", name)
    cleaned = re.sub(r"\s+", "_", cleaned).strip(" ._")
    return cleaned or "material"


def loose_key(text):
    """
    Reduce a name to letters+digits only, lowercased.

    'D2M O Bark White.001' and 'D2M_O_BarkWhite_001' both collapse to the same
    key, so trivial naming drift stops causing false 'no PNG found' results.
    """
    return re.sub(r"[^a-z0-9]", "", text.lower())


# --------------------------------------------------------------------------- #
#  Node helpers
# --------------------------------------------------------------------------- #


def find_principled(material):
    """Return the Principled BSDF that actually drives the material output."""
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


def collect_upstream(socket):
    """Every node reachable upstream from *socket*."""
    found = set()
    stack = [link.from_node for link in socket.links]
    while stack:
        node = stack.pop()
        if node in found:
            continue
        found.add(node)
        for inp in node.inputs:
            for link in inp.links:
                stack.append(link.from_node)
    return found


def nodes_safe_to_delete(tree, base_input):
    """
    Nodes that fed *base_input* EXCLUSIVELY, and are therefore safe to remove.
    Anything reachable from another socket (Normal, Roughness, Alpha, ...) is
    preserved.
    """
    base_branch = collect_upstream(base_input)
    if not base_branch:
        return set()

    keep = set()
    for node in tree.nodes:
        if node in base_branch:
            continue
        for socket in node.inputs:
            if socket == base_input:
                continue
            keep |= collect_upstream(socket)

    doomed = base_branch - keep
    return {
        n for n in doomed
        if n.type not in {"BSDF_PRINCIPLED", "OUTPUT_MATERIAL"}
    }


# --------------------------------------------------------------------------- #
#  Disk index
# --------------------------------------------------------------------------- #


def build_disk_index(folder):
    """
    Map both exact and loose keys -> full path for every PNG in *folder*.

    Returns (exact_index, loose_index, count).
    """
    exact = {}
    loose = {}
    count = 0
    for entry in os.listdir(folder):
        if not entry.lower().endswith(".png"):
            continue
        full = os.path.join(folder, entry)
        exact[entry.lower()] = full

        stem = os.path.splitext(entry)[0]
        # Strip the trailing _BaseColor so material names match directly.
        if stem.lower().endswith("_basecolor"):
            stem = stem[: -len("_basecolor")]
        loose.setdefault(loose_key(stem), full)
        count += 1
    return exact, loose, count


def find_baked_png(material, exact_index, loose_index):
    """Locate the baked PNG for *material*, exact match first then loose."""
    expected = "{}_BaseColor.png".format(sanitize_filename(material.name))
    hit = exact_index.get(expected.lower())
    if hit:
        return hit
    return loose_index.get(loose_key(material.name))


def load_image_cached(path, cache):
    """Load each PNG once and reuse the datablock across all materials."""
    key = os.path.normcase(os.path.abspath(path))
    image = cache.get(key)
    if image is not None:
        return image
    image = bpy.data.images.load(path, check_existing=True)
    try:
        image.colorspace_settings.name = "sRGB"
    except (TypeError, RuntimeError):
        pass
    cache[key] = image
    return image


# --------------------------------------------------------------------------- #
#  Repair one material
# --------------------------------------------------------------------------- #


def repair_material(material, exact_index, loose_index, image_cache):
    """
    Rebuild *material* so the baked PNG alone drives Base Color.

    Returns: "fixed", "already", "no_png", "no_principled", "no_socket".
    """
    principled = find_principled(material)
    if principled is None:
        return "no_principled"

    base_input = principled.inputs.get("Base Color")
    if base_input is None:
        return "no_socket"

    png_path = find_baked_png(material, exact_index, loose_index)
    if png_path is None:
        return "no_png"

    tree = material.node_tree
    nodes = tree.nodes
    links = tree.links

    # ---- already correctly wired? ---------------------------------------
    if base_input.is_linked:
        src = base_input.links[0].from_node
        if src.type == "TEX_IMAGE" and src.image is not None:
            try:
                same_file = os.path.normcase(
                    os.path.abspath(bpy.path.abspath(src.image.filepath))
                ) == os.path.normcase(os.path.abspath(png_path))
            except Exception:
                same_file = False
            # A flattened node has nothing feeding its Vector input.
            if same_file and not src.inputs["Vector"].is_linked:
                return "already"

    if DRY_RUN:
        return "fixed"

    # ---- decide what to delete BEFORE cutting links ---------------------
    doomed = set()
    if DELETE_OLD_BASECOLOR_NODES:
        doomed = nodes_safe_to_delete(tree, base_input)

    for link in list(base_input.links):
        links.remove(link)

    for node in doomed:
        try:
            nodes.remove(node)
        except (RuntimeError, ReferenceError):
            pass

    # ---- build the flat replacement -------------------------------------
    image = load_image_cached(png_path, image_cache)

    tex = nodes.new("ShaderNodeTexImage")
    tex.name = FINAL_NODE_TAG
    tex.label = "Roblox Flattened Base Color"
    tex.image = image
    # Well clear of the Principled node so it can never stack invisibly on top
    # of an existing node.
    tex.location = (principled.location.x - 700.0, principled.location.y + 300.0)
    tex.width = 240.0

    links.new(tex.outputs["Color"], base_input)

    if not base_input.is_linked:
        return "no_socket"
    return "fixed"


# --------------------------------------------------------------------------- #
#  Report delivery
# --------------------------------------------------------------------------- #


def publish_report(folder):
    """Write the report to a text datablock, a .txt file, and a popup."""
    body = "\n".join(_REPORT)

    # 1. Blender text datablock (Text Editor -> ROBLOX_REPAIR_REPORT)
    try:
        block = bpy.data.texts.get(REPORT_BLOCK)
        if block is None:
            block = bpy.data.texts.new(REPORT_BLOCK)
        block.clear()
        block.write(body)
    except Exception as exc:
        print("[Repair] Could not write text block: {}".format(exc))

    # 2. Plain file on disk next to the textures
    try:
        out = os.path.join(folder, "_repair_report.txt")
        with open(out, "w", encoding="utf-8") as handle:
            handle.write(body)
        print("[Repair] Report written to {}".format(out))
    except Exception as exc:
        print("[Repair] Could not write report file: {}".format(exc))

    # 3. Popup so something is visible even with the console closed
    try:
        tail = _REPORT[-12:]

        def draw(self, _context):
            for line in tail:
                self.layout.label(text=line)

        bpy.context.window_manager.popup_menu(
            draw, title="Roblox Repair Report", icon="INFO"
        )
    except Exception:
        pass


# --------------------------------------------------------------------------- #
#  Main
# --------------------------------------------------------------------------- #


def main():
    del _REPORT[:]

    folder = bpy.path.abspath(BAKED_FOLDER)

    log("=" * 60)
    log("Roblox Material Flattener -- scene repair v2")
    log("Folder : {}".format(folder))
    log("Dry run: {}".format(DRY_RUN))
    log("=" * 60)

    if not os.path.isdir(folder):
        log("ERROR: folder does not exist.")
        log("Check BAKED_FOLDER at the top of the script.")
        publish_report(os.path.expanduser("~"))
        return

    exact_index, loose_index, png_count = build_disk_index(folder)
    log("PNG files on disk : {}".format(png_count))

    if png_count == 0:
        log("ERROR: no .png files in that folder -- nothing to relink.")
        publish_report(folder)
        return

    materials = list(bpy.data.materials)
    log("Materials in file : {}".format(len(materials)))
    log("-" * 60)

    image_cache = {}
    tally = {"fixed": 0, "already": 0, "no_png": 0,
             "no_principled": 0, "no_socket": 0}
    missing = []

    for material in materials:
        try:
            outcome = repair_material(
                material, exact_index, loose_index, image_cache
            )
        except Exception as exc:
            outcome = "no_socket"
            log("ERROR on '{}': {}".format(material.name, exc))
            import traceback
            traceback.print_exc()

        tally[outcome] = tally.get(outcome, 0) + 1
        if outcome == "no_png" and len(missing) < 20:
            missing.append(material.name)

    log("RESULTS")
    log("  Relinked           : {}".format(tally["fixed"]))
    log("  Already correct    : {}".format(tally["already"]))
    log("  No baked PNG found : {}".format(tally["no_png"]))
    log("  No Principled BSDF : {}".format(tally["no_principled"]))
    log("  Failed             : {}".format(tally["no_socket"]))
    log("  Unique images used : {}".format(len(image_cache)))
    log("-" * 60)

    # When nothing matched, show both sides so the mismatch is obvious.
    if tally["fixed"] == 0 and tally["already"] == 0:
        log("NOTHING MATCHED -- comparing names:")
        log("First materials in the file:")
        for material in materials[:10]:
            log("   material '{}'  -> looks for '{}_BaseColor.png'".format(
                material.name, sanitize_filename(material.name)))
        log("First PNG files in the folder:")
        for entry in sorted(exact_index.values())[:10]:
            log("   {}".format(os.path.basename(entry)))
        log("If these two lists are unrelated, the PNGs were baked from a")
        log("different .blend or the folder path is wrong.")
    elif missing:
        log("Examples with no matching PNG:")
        for name in missing:
            log("   '{}'".format(name))

    log("=" * 60)
    if DRY_RUN:
        log("DRY RUN -- nothing modified. Set DRY_RUN = False to apply.")
    else:
        log("Done. Save the .blend to keep these changes.")

    publish_report(folder)


main()
