# SPDX-License-Identifier: MIT
"""
Roblox Material Flattener -- SCENE REPAIR SCRIPT
================================================

Standalone repair pass for a scene whose textures were already baked but whose
node trees were not correctly rewired.

It does NOT bake anything.  It only rebuilds each material so that the already
baked PNG on disk becomes the single source of Base Color:

    Image Texture (baked PNG) ---> Principled BSDF (Base Color)

Everything else (Metallic, Roughness, Normal, Alpha, Emission, ...) is left
exactly as it is.

HOW TO USE
----------
1.  SAVE A COPY OF YOUR .BLEND FIRST.  This edits materials in place.
2.  In Blender: Scripting workspace -> New -> paste this file.
3.  Set BAKED_FOLDER below if your path differs.
4.  Press "Run Script".
5.  Read the report in the System Console (Window -> Toggle System Console).

Set DRY_RUN = True to only report what WOULD change, without touching anything.
"""

import os
import re

import bpy

# --------------------------------------------------------------------------- #
#  CONFIGURATION
# --------------------------------------------------------------------------- #

BAKED_FOLDER = r"C:\Users\faisal\Desktop\EDT\mansion\baked_textures"

# When True nothing is modified -- you only get the report.
DRY_RUN = False

# Delete the now-unused nodes that used to drive Base Color.  Nodes that are
# still needed by any other socket are always preserved automatically.
DELETE_OLD_BASECOLOR_NODES = True

# Name given to the rebuilt Base Color texture node.
FINAL_NODE_TAG = "ROBLOX_FLATTEN_BASECOLOR"

_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


# --------------------------------------------------------------------------- #
#  Helpers
# --------------------------------------------------------------------------- #


def log(msg):
    print("[Repair] {}".format(msg))


def sanitize_filename(name):
    """Must match the addon's sanitizer so we find the same PNG names."""
    cleaned = _ILLEGAL.sub("_", name)
    cleaned = re.sub(r"\s+", "_", cleaned).strip(" ._")
    return cleaned or "material"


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
    Return the nodes that exclusively fed *base_input* and are therefore safe to
    remove.  Anything still reachable from any other socket is preserved.
    """
    base_branch = collect_upstream(base_input)
    if not base_branch:
        return set()

    keep = set()
    for node in tree.nodes:
        # Nodes inside the base-colour branch only matter if something OUTSIDE
        # the branch references them -- that is handled by the walk below.
        if node in base_branch:
            continue
        for socket in node.inputs:
            if socket == base_input:
                continue
            keep |= collect_upstream(socket)

    return base_branch - keep


def find_baked_png(material, folder, disk_index):
    """
    Locate the baked PNG for *material*.

    Tries the exact sanitized name first, then a case-insensitive lookup so
    small naming differences still resolve.
    """
    expected = "{}_BaseColor.png".format(sanitize_filename(material.name))
    direct = os.path.join(folder, expected)
    if os.path.exists(direct):
        return direct

    hit = disk_index.get(expected.lower())
    if hit:
        return hit
    return None


def load_image_cached(path, cache):
    """Load a PNG once and reuse the datablock across every material."""
    key = os.path.normcase(os.path.abspath(path))
    image = cache.get(key)
    if image is not None:
        return image

    # check_existing avoids creating 1500 duplicate datablocks.
    image = bpy.data.images.load(path, check_existing=True)
    try:
        image.colorspace_settings.name = "sRGB"
    except (TypeError, RuntimeError):
        pass
    cache[key] = image
    return image


# --------------------------------------------------------------------------- #
#  Core repair for one material
# --------------------------------------------------------------------------- #


def repair_material(material, folder, disk_index, image_cache):
    """
    Rebuild *material* so the baked PNG alone drives Base Color.

    Returns one of: "fixed", "already", "no_png", "no_principled", "no_socket".
    """
    principled = find_principled(material)
    if principled is None:
        return "no_principled"

    base_input = principled.inputs.get("Base Color")
    if base_input is None:
        return "no_socket"

    png_path = find_baked_png(material, folder, disk_index)
    if png_path is None:
        return "no_png"

    tree = material.node_tree
    nodes = tree.nodes
    links = tree.links

    # ---- is it already correctly wired? ---------------------------------
    if base_input.is_linked:
        src = base_input.links[0].from_node
        if src.type == "TEX_IMAGE" and src.image is not None:
            same_file = os.path.normcase(
                os.path.abspath(bpy.path.abspath(src.image.filepath))
            ) == os.path.normcase(os.path.abspath(png_path))
            # Correct image AND nothing feeding its Vector input -> already flat.
            vector_clean = not src.inputs["Vector"].is_linked
            if same_file and vector_clean:
                return "already"

    if DRY_RUN:
        return "fixed"

    # ---- work out what can be removed BEFORE we cut the links -----------
    doomed = set()
    if DELETE_OLD_BASECOLOR_NODES:
        doomed = nodes_safe_to_delete(tree, base_input)
        # Never delete the shader or the output itself.
        doomed = {
            n for n in doomed
            if n.type not in {"BSDF_PRINCIPLED", "OUTPUT_MATERIAL"}
        }

    # ---- disconnect the old Base Color source ---------------------------
    for link in list(base_input.links):
        links.remove(link)

    # ---- delete the orphaned chain --------------------------------------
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
    # Offset well clear of the Principled node so it can never stack on top of
    # an existing node and look like "nothing happened".
    tex.location = (principled.location.x - 700.0, principled.location.y + 300.0)
    tex.width = 240.0

    links.new(tex.outputs["Color"], base_input)

    # ---- verify the link actually took ----------------------------------
    if not base_input.is_linked:
        return "no_socket"
    return "fixed"


# --------------------------------------------------------------------------- #
#  Main
# --------------------------------------------------------------------------- #


def main():
    folder = bpy.path.abspath(BAKED_FOLDER)

    log("=" * 66)
    log("Roblox Material Flattener -- scene repair")
    log("Folder : {}".format(folder))
    log("Dry run: {}".format(DRY_RUN))
    log("=" * 66)

    if not os.path.isdir(folder):
        log("ERROR: folder does not exist -- check BAKED_FOLDER.")
        return

    # Index the folder once, case-insensitively (Windows friendly).
    disk_index = {}
    png_count = 0
    for entry in os.listdir(folder):
        if entry.lower().endswith(".png"):
            disk_index[entry.lower()] = os.path.join(folder, entry)
            png_count += 1
    log("Found {} PNG files on disk.".format(png_count))

    image_cache = {}
    tally = {
        "fixed": 0,
        "already": 0,
        "no_png": 0,
        "no_principled": 0,
        "no_socket": 0,
    }
    missing_examples = []

    materials = list(bpy.data.materials)
    log("Scanning {} materials...".format(len(materials)))

    for material in materials:
        try:
            outcome = repair_material(material, folder, disk_index, image_cache)
        except Exception as exc:
            outcome = "no_socket"
            log("ERROR on '{}': {}".format(material.name, exc))
            import traceback
            traceback.print_exc()

        tally[outcome] = tally.get(outcome, 0) + 1
        if outcome == "no_png" and len(missing_examples) < 15:
            missing_examples.append(material.name)

    log("-" * 66)
    log("Relinked           : {}".format(tally["fixed"]))
    log("Already correct    : {}".format(tally["already"]))
    log("No baked PNG found : {}".format(tally["no_png"]))
    log("No Principled BSDF : {}".format(tally["no_principled"]))
    log("Failed             : {}".format(tally["no_socket"]))
    log("Unique images used : {}".format(len(image_cache)))

    if missing_examples:
        log("-" * 66)
        log("Examples with no matching PNG (expected <name>_BaseColor.png):")
        for name in missing_examples:
            log("   '{}'  ->  '{}_BaseColor.png'".format(
                name, sanitize_filename(name)))

    log("=" * 66)
    if DRY_RUN:
        log("DRY RUN -- nothing was modified. Set DRY_RUN = False to apply.")
    else:
        log("Done. Save the file to keep these changes.")


main()
