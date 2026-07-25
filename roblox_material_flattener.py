# SPDX-License-Identifier: MIT
"""
Roblox Material Flattener
=========================

A Blender 4.5 add-on that "flattens" every material in the current .blend file
into a single Roblox-compatible PNG texture.

Complex node graphs (Image Texture, Mix Color, ColorRamp, RGB Curves,
Hue/Saturation, Brightness/Contrast, Math, Mapping, Vector nodes, ...) cannot be
read by Roblox.  This add-on bakes the *final* result that reaches the
``Base Color`` input of the Principled BSDF into a flat PNG image and rebuilds
the material so that it becomes simply:

    Image Texture ---> Principled BSDF (Base Color)

Every other socket (Metallic, Roughness, Normal, Alpha, Emission, ...) is left
completely untouched.

The add-on is engineered for very large scenes (~1500 objects / ~1500 unique
materials).  It is careful about memory: only a single temporary bake image
exists at any moment, orphan data is purged after every material, and a single
reusable temporary bake object is used for all bakes.

Author : Roblox Tools
Blender: 4.5
"""

import os
import re
import time

import bpy
from bpy.props import (
    BoolProperty,
    EnumProperty,
    FloatProperty,
    IntProperty,
    PointerProperty,
    StringProperty,
)
from bpy.types import Operator, Panel, PropertyGroup

# ----------------------------------------------------------------------------- #
#  Add-on metadata
# ----------------------------------------------------------------------------- #

bl_info = {
    "name": "Roblox Material Flattener",
    "author": "Roblox Tools",
    "version": (1, 0, 0),
    "blender": (4, 5, 0),
    "location": "View3D > Sidebar (N) > Roblox Tools > Material Flattener",
    "description": "Bake every material's Base Color into a flat Roblox-compatible PNG.",
    "category": "Material",
}


# ============================================================================= #
#  Utility functions
# ============================================================================= #


class Utils:
    """Small stateless helpers shared across the add-on."""

    # Characters that are illegal (or troublesome) in file names on the common
    # desktop platforms.  Everything else is preserved.
    _ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

    @staticmethod
    def sanitize_filename(name):
        """Return *name* stripped of characters that are illegal in filenames."""
        cleaned = Utils._ILLEGAL.sub("_", name)
        # Collapse whitespace runs and trailing dots/spaces (Windows dislikes them).
        cleaned = re.sub(r"\s+", "_", cleaned).strip(" ._")
        return cleaned or "material"

    @staticmethod
    def format_time(seconds):
        """Return a human readable ``H:MM:SS`` / ``M:SS`` representation."""
        if seconds is None or seconds < 0:
            return "--:--"
        seconds = int(round(seconds))
        hours, rem = divmod(seconds, 3600)
        minutes, secs = divmod(rem, 60)
        if hours:
            return "{:d}:{:02d}:{:02d}".format(hours, minutes, secs)
        return "{:d}:{:02d}".format(minutes, secs)

    @staticmethod
    def log(message):
        """Print a timestamped line to the system console."""
        print("[Roblox Material Flattener] {}".format(message))


# ============================================================================= #
#  Node manager  -- everything that inspects / rewires material node trees
# ============================================================================= #


class NodeManager:
    """
    Encapsulates all node-tree logic.

    Responsibilities:
        * locate the Principled BSDF of a material
        * insert / remove a temporary bake target Image Texture node
        * rebuild the material after the bake (replace the Base Color graph)
    """

    BAKE_NODE_TAG = "ROBLOX_FLATTEN_BAKE_TARGET"
    FINAL_NODE_TAG = "ROBLOX_FLATTEN_BASECOLOR"

    # ------------------------------------------------------------------ #
    @staticmethod
    def find_principled(material):
        """
        Return the Principled BSDF node that actually drives the material output,
        or ``None`` when the material cannot be flattened.
        """
        if not material or not material.use_nodes or material.node_tree is None:
            return None

        node_tree = material.node_tree

        # Prefer the Principled BSDF connected to the active Material Output so we
        # follow the socket that is really rendered.
        output = None
        for node in node_tree.nodes:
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

        # Fall back to the first Principled BSDF in the tree.
        for node in node_tree.nodes:
            if node.type == "BSDF_PRINCIPLED":
                return node
        return None

    # ------------------------------------------------------------------ #
    @staticmethod
    def create_bake_target(material, image):
        """
        Create a temporary Image Texture node holding *image* and make it the
        active + selected node so Cycles bakes into it.

        Returns the created node.
        """
        node_tree = material.node_tree
        nodes = node_tree.nodes

        # De-select everything first so only the bake target is active.
        for node in nodes:
            node.select = False

        tex_node = nodes.new("ShaderNodeTexImage")
        tex_node.name = NodeManager.BAKE_NODE_TAG
        tex_node.label = NodeManager.BAKE_NODE_TAG
        tex_node.image = image
        tex_node.select = True
        node_tree.nodes.active = tex_node
        # Keep it out of the way visually.
        tex_node.location = (0.0, 600.0)
        return tex_node

    # ------------------------------------------------------------------ #
    @staticmethod
    def remove_node(material, node):
        """Safely remove *node* from *material*'s node tree."""
        if node is None or material is None or material.node_tree is None:
            return
        try:
            material.node_tree.nodes.remove(node)
        except (RuntimeError, ReferenceError):
            pass

    # ------------------------------------------------------------------ #
    @staticmethod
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

    # ------------------------------------------------------------------ #
    @staticmethod
    def nodes_safe_to_delete(node_tree, base_input):
        """
        Return the nodes that fed *base_input* EXCLUSIVELY and are therefore safe
        to remove.  Anything still reachable from any other socket (Normal,
        Roughness, Alpha, ...) is preserved.
        """
        base_branch = NodeManager.collect_upstream(base_input)
        if not base_branch:
            return set()

        keep = set()
        for node in node_tree.nodes:
            # Nodes inside the branch only survive if something OUTSIDE the
            # branch reaches them -- the walk below discovers exactly that.
            if node in base_branch:
                continue
            for socket in node.inputs:
                if socket == base_input:
                    continue
                keep |= NodeManager.collect_upstream(socket)

        doomed = base_branch - keep
        return {
            n for n in doomed
            if n.type not in {"BSDF_PRINCIPLED", "OUTPUT_MATERIAL"}
        }

    # ------------------------------------------------------------------ #
    @staticmethod
    def replace_base_color(material, principled, image):
        """
        Rebuild the material so that ONLY *image* feeds the Base Color input.

        The old Base Color chain is disconnected and then deleted -- but only the
        nodes that fed Base Color and nothing else.  Any node still needed by
        another socket is left untouched, so Normal / Metallic / Roughness /
        Alpha / Emission keep working exactly as before.
        """
        node_tree = material.node_tree
        nodes = node_tree.nodes
        links = node_tree.links

        base_input = principled.inputs.get("Base Color")
        if base_input is None:
            Utils.log("  '{}' has no Base Color socket.".format(material.name))
            return None

        # Work out what can be removed BEFORE cutting the links (afterwards the
        # branch would look unreferenced and we could not tell them apart).
        doomed = NodeManager.nodes_safe_to_delete(node_tree, base_input)

        # Disconnect whatever currently drives Base Color.
        for link in list(base_input.links):
            links.remove(link)

        # Remove the now-dead chain so the graph really is flat.
        for node in doomed:
            try:
                nodes.remove(node)
            except (RuntimeError, ReferenceError):
                pass

        # Create the permanent, flattened Base Color texture node.
        tex_node = nodes.new("ShaderNodeTexImage")
        tex_node.name = NodeManager.FINAL_NODE_TAG
        tex_node.label = "Roblox Flattened Base Color"
        tex_node.image = image
        # Offset far enough that the new node can never land exactly on top of
        # an existing one (which looks like "nothing happened").
        tex_node.location = (
            principled.location.x - 700.0,
            principled.location.y + 300.0,
        )
        tex_node.width = 240.0

        # Non colour-data would wash the texture out; Base Color is colour data.
        try:
            tex_node.image.colorspace_settings.name = "sRGB"
        except (TypeError, RuntimeError):
            pass

        links.new(tex_node.outputs["Color"], base_input)

        # Verify the rewire actually took effect rather than assuming it did.
        if not base_input.is_linked:
            Utils.log("  WARNING: relink failed for '{}'.".format(material.name))
            return None
        return tex_node


# ============================================================================= #
#  Memory manager  -- keeps a lid on RAM / GPU usage during a big run
# ============================================================================= #


class MemoryManager:
    """Handles temporary image lifecycle and orphan data purging."""

    # ------------------------------------------------------------------ #
    @staticmethod
    def new_temp_image(name, resolution):
        """
        Create a brand new, non-persistent temporary image used as a bake
        target.  The image is float=False (8-bit) to keep memory low; that is
        plenty for a flat Roblox albedo texture.
        """
        image = bpy.data.images.new(
            name=name,
            width=resolution,
            height=resolution,
            alpha=False,
            float_buffer=False,
        )
        # Fake user off -> purged the moment we are done with it.
        image.use_fake_user = False
        return image

    # ------------------------------------------------------------------ #
    @staticmethod
    def free_image(image):
        """Remove *image* from ``bpy.data`` immediately."""
        if image is None:
            return
        try:
            # do_unlink also drops it from any node still referencing it.
            bpy.data.images.remove(image, do_unlink=True)
        except (ReferenceError, RuntimeError):
            pass

    # ------------------------------------------------------------------ #
    @staticmethod
    def purge_orphans():
        """
        Purge orphaned data-blocks (images, meshes, node groups, ...) that no
        longer have any user.  This is the key to running 1500 bakes without
        the .blend ballooning in memory.
        """
        try:
            bpy.data.orphans_purge(do_local_ids=True, do_linked_ids=True,
                                   do_recursive=True)
        except TypeError:
            # Older signature fallback.
            bpy.data.orphans_purge()
        except RuntimeError:
            pass

    # ------------------------------------------------------------------ #
    @staticmethod
    def free_gpu():
        """
        Placeholder kept for API symmetry.  We intentionally do NOT call render
        operators here -- invoking ops mid-bake is a crash risk.  Blender frees
        Cycles render buffers itself between bake operator calls.
        """
        return


# ============================================================================= #
#  Material manager  -- builds the unique material queue
# ============================================================================= #


class MaterialManager:
    """Collects the set of unique, bakeable materials and their representatives."""

    # ------------------------------------------------------------------ #
    @staticmethod
    def collect_unique_materials():
        """
        Return a list of ``(material, object)`` tuples -- one entry per UNIQUE
        material, paired with a mesh object that uses it (needed as the bake
        geometry).  Shared materials appear only once.
        """
        seen = set()
        queue = []

        for obj in bpy.data.objects:
            if obj.type != "MESH":
                continue
            if obj.data is None or not obj.data.materials:
                continue
            # A representative object must have UVs to bake against.
            if not obj.data.uv_layers:
                continue

            for slot in obj.material_slots:
                mat = slot.material
                if mat is None:
                    continue
                key = mat.as_pointer()
                if key in seen:
                    continue
                # Only Principled-BSDF materials can be flattened.
                if NodeManager.find_principled(mat) is None:
                    continue
                seen.add(key)
                queue.append((mat, obj))

        return queue

    # ------------------------------------------------------------------ #
    @staticmethod
    def already_flattened(material):
        """
        Heuristic: skip materials whose Base Color is already fed by a single
        flattened Image Texture node produced by a previous run.
        """
        principled = NodeManager.find_principled(material)
        if principled is None:
            return False
        base = principled.inputs.get("Base Color")
        if base is None or not base.is_linked:
            return False
        from_node = base.links[0].from_node
        # Blender may append ".001" to a node name, so match by prefix.  Also
        # require nothing feeding the Vector input -- a flattened node is fed by
        # nothing at all.
        return (
            from_node.type == "TEX_IMAGE"
            and from_node.name.startswith(NodeManager.FINAL_NODE_TAG)
            and not from_node.inputs["Vector"].is_linked
        )


# ============================================================================= #
#  Bake manager  -- the heart: configures Cycles and bakes one material
# ============================================================================= #


class BakeManager:
    """
    Owns the render/bake configuration and performs a single material bake.

    A single reusable temporary plane object is created for the whole run and
    re-assigned each material's data, minimising object churn.
    """

    def __init__(self, resolution, output_folder, overwrite, replace_trees):
        self.resolution = int(resolution)
        self.output_folder = output_folder
        self.overwrite = overwrite
        self.replace_trees = replace_trees

        self.scene = bpy.context.scene
        self._saved_settings = {}
        self._bake_object = None
        self._bake_mesh = None
        self._original_active = None
        self._original_selected = []

    # ------------------------------------------------------------------ #
    #  Environment setup / teardown
    # ------------------------------------------------------------------ #
    def setup(self):
        """Switch the scene to a pure-colour Cycles bake configuration."""
        scene = self.scene
        render = scene.render

        # --- remember what we change so we can restore it exactly -----------
        self._saved_settings = {
            "engine": render.engine,
            "bake_type": scene.cycles.bake_type if hasattr(scene, "cycles") else None,
            "use_pass_direct": scene.render.bake.use_pass_direct,
            "use_pass_indirect": scene.render.bake.use_pass_indirect,
            "use_pass_color": scene.render.bake.use_pass_color,
            "use_selected_to_active": scene.render.bake.use_selected_to_active,
            "use_clear": scene.render.bake.use_clear,
            "margin": scene.render.bake.margin,
            "samples": scene.cycles.samples if hasattr(scene, "cycles") else None,
            "device": scene.cycles.device if hasattr(scene, "cycles") else None,
        }

        render.engine = "CYCLES"

        # NOTE: we deliberately do NOT force GPU here.  Repeatedly baking 1500
        # materials on the GPU (with the constant image create/destroy churn) is
        # a common source of driver crashes.  We leave the user's device as-is;
        # a flat single-sample colour bake is fast on CPU anyway.

        # DIFFUSE bake with ONLY the colour pass -> no direct / indirect light.
        scene.cycles.bake_type = "DIFFUSE"
        bake = render.bake
        bake.use_pass_direct = False
        bake.use_pass_indirect = False
        bake.use_pass_color = True
        bake.use_selected_to_active = False
        bake.use_clear = True
        bake.margin = max(2, self.resolution // 256)

        # A single sample is enough for a flat colour pass and is dramatically
        # faster across 1500 materials.
        scene.cycles.samples = 1

        # Remember selection state so the user's scene is untouched afterwards.
        self._original_active = bpy.context.view_layer.objects.active
        self._original_selected = [o for o in bpy.context.view_layer.objects
                                   if o.select_get()]

        self._create_bake_object()

    # ------------------------------------------------------------------ #
    def teardown(self):
        """Restore every setting and remove the temporary bake object."""
        self._destroy_bake_object()

        scene = self.scene
        s = self._saved_settings
        try:
            if s.get("engine") is not None:
                scene.render.engine = s["engine"]
            if s.get("bake_type") is not None:
                scene.cycles.bake_type = s["bake_type"]
            bake = scene.render.bake
            bake.use_pass_direct = s["use_pass_direct"]
            bake.use_pass_indirect = s["use_pass_indirect"]
            bake.use_pass_color = s["use_pass_color"]
            bake.use_selected_to_active = s["use_selected_to_active"]
            bake.use_clear = s["use_clear"]
            bake.margin = s["margin"]
            if s.get("samples") is not None:
                scene.cycles.samples = s["samples"]
            if s.get("device") is not None:
                scene.cycles.device = s["device"]
        except Exception as exc:
            Utils.log("Warning while restoring settings: {}".format(exc))

        # Restore the user's original selection / active object.
        try:
            for obj in bpy.context.view_layer.objects:
                obj.select_set(obj in self._original_selected)
            if self._original_active is not None:
                bpy.context.view_layer.objects.active = self._original_active
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    #  Reusable bake object
    # ------------------------------------------------------------------ #
    def _create_bake_object(self):
        """
        Create a single reusable plane with a UV map that fills 0..1.  Its
        material slot is re-pointed at each material we bake, so we never need to
        touch (or risk mutating) the user's real geometry.
        """
        mesh = bpy.data.meshes.new("ROBLOX_FLATTEN_TMP_MESH")

        # A simple quad covering the whole UV space.
        verts = [(-1, -1, 0), (1, -1, 0), (1, 1, 0), (-1, 1, 0)]
        faces = [(0, 1, 2, 3)]
        mesh.from_pydata(verts, [], faces)
        mesh.update()

        uv = mesh.uv_layers.new(name="UVMap")
        # Map the quad corners to the full 0..1 UV square.
        uv_coords = [(0, 0), (1, 0), (1, 1), (0, 1)]
        for loop_idx, loop in enumerate(mesh.loops):
            uv.data[loop_idx].uv = uv_coords[loop_idx % 4]

        obj = bpy.data.objects.new("ROBLOX_FLATTEN_TMP_OBJ", mesh)
        # Link into the active scene collection so it participates in baking.
        bpy.context.scene.collection.objects.link(obj)

        # Ensure exactly one material slot exists.
        obj.data.materials.append(None)

        self._bake_object = obj
        self._bake_mesh = mesh

    # ------------------------------------------------------------------ #
    def _destroy_bake_object(self):
        """Remove the reusable bake object + mesh from the file."""
        if self._bake_object is not None:
            try:
                bpy.context.scene.collection.objects.unlink(self._bake_object)
            except (RuntimeError, ReferenceError):
                pass
            try:
                bpy.data.objects.remove(self._bake_object, do_unlink=True)
            except (RuntimeError, ReferenceError):
                pass
            self._bake_object = None
        if self._bake_mesh is not None:
            try:
                bpy.data.meshes.remove(self._bake_mesh, do_unlink=True)
            except (RuntimeError, ReferenceError):
                pass
            self._bake_mesh = None

    # ------------------------------------------------------------------ #
    #  Bake a single material
    # ------------------------------------------------------------------ #
    def output_path(self, material):
        """Return the absolute PNG path for *material*."""
        filename = "{}_BaseColor.png".format(Utils.sanitize_filename(material.name))
        return os.path.join(bpy.path.abspath(self.output_folder), filename)

    # ------------------------------------------------------------------ #
    def bake_material(self, material, source_obj):
        """
        Bake *material*'s Base Color into a PNG.  Returns the resulting
        (possibly newly created) permanent Image data-block, or ``None`` on
        failure / skip.  Raises nothing -- caller decides how to handle.
        """
        path = self.output_path(material)

        # Respect the overwrite flag.  When not overwriting and the PNG already
        # exists we can still relink the tree from the existing file.
        if not self.overwrite and os.path.exists(path):
            Utils.log("Skipping bake (file exists): {}".format(path))
            return self._relink_existing(material, path)

        principled = NodeManager.find_principled(material)
        if principled is None:
            Utils.log("No Principled BSDF found for '{}', skipping.".format(material.name))
            return None

        temp_image = None
        bake_node = None
        try:
            temp_image = MemoryManager.new_temp_image(
                "ROBLOX_FLATTEN_TMP_IMG", self.resolution
            )

            # Point the reusable bake object at this material and select it.
            self._bake_object.data.materials[0] = material

            for obj in bpy.context.view_layer.objects:
                obj.select_set(False)
            self._bake_object.select_set(True)
            bpy.context.view_layer.objects.active = self._bake_object

            # Insert the bake target node (active + selected -> receives the bake).
            bake_node = NodeManager.create_bake_target(material, temp_image)

            # Perform the bake.  DIFFUSE + colour pass only == pure Base Color.
            bpy.ops.object.bake(
                type="DIFFUSE",
                pass_filter={"COLOR"},
                use_clear=True,
                margin=self.scene.render.bake.margin,
                use_selected_to_active=False,
            )

            # Save to disk as PNG.
            self._save_png(temp_image, path)

            # Load the freshly saved PNG as the permanent, on-disk backed image.
            final_image = self._load_saved_png(path, material)

            # Rewire the material to use the baked texture (if requested).
            if self.replace_trees:
                NodeManager.replace_base_color(material, principled, final_image)

            return final_image

        finally:
            # ---- cleanup, always -----------------------------------------
            NodeManager.remove_node(material, bake_node)
            MemoryManager.free_image(temp_image)
            # Detach material from the reusable object so purge can proceed and
            # the object never keeps a stale reference.
            try:
                self._bake_object.data.materials[0] = None
            except Exception:
                pass
            MemoryManager.purge_orphans()
            MemoryManager.free_gpu()

    # ------------------------------------------------------------------ #
    def _save_png(self, image, path):
        """Save *image* to *path* as an 8-bit sRGB PNG."""
        os.makedirs(os.path.dirname(path), exist_ok=True)

        image.filepath_raw = path
        image.file_format = "PNG"

        # Configure the image save settings via a scoped ImageFormat.
        scene = self.scene
        saved_format = scene.render.image_settings.file_format
        saved_mode = scene.render.image_settings.color_mode
        saved_depth = scene.render.image_settings.color_depth
        try:
            scene.render.image_settings.file_format = "PNG"
            scene.render.image_settings.color_mode = "RGB"
            scene.render.image_settings.color_depth = "8"
            image.save_render(path, scene=scene)
        except Exception:
            # Fallback to the simpler save API.
            image.save()
        finally:
            scene.render.image_settings.file_format = saved_format
            scene.render.image_settings.color_mode = saved_mode
            scene.render.image_settings.color_depth = saved_depth

    # ------------------------------------------------------------------ #
    def _load_saved_png(self, path, material):
        """Load the on-disk PNG into a fresh image data-block."""
        # check_existing=True so a PNG reused by several materials produces ONE
        # datablock instead of hundreds of duplicates.
        image = bpy.data.images.load(path, check_existing=True)
        try:
            image.colorspace_settings.name = "sRGB"
        except (TypeError, RuntimeError):
            pass
        return image

    # ------------------------------------------------------------------ #
    def _relink_existing(self, material, path):
        """
        When a PNG already exists and overwrite is off, reuse it: load and
        (optionally) rewire the material without baking.
        """
        principled = NodeManager.find_principled(material)
        if principled is None:
            return None
        image = self._load_saved_png(path, material)
        if self.replace_trees:
            NodeManager.replace_base_color(material, principled, image)
        MemoryManager.purge_orphans()
        return image


# ============================================================================= #
#  Property group  -- persistent UI state on the scene
# ============================================================================= #


class ROBLOX_FLATTEN_Properties(PropertyGroup):
    """All user-facing settings live here (stored on the Scene)."""

    output_folder: StringProperty(
        name="Output Folder",
        description="Folder where the baked PNG textures are written",
        subtype="DIR_PATH",
        default="//baked_textures/",
    )

    resolution: EnumProperty(
        name="Bake Resolution",
        description="Resolution of the baked Base Color textures",
        items=[
            ("512", "512", "512 x 512"),
            ("1024", "1024", "1024 x 1024"),
            ("2048", "2048", "2048 x 2048"),
            ("4096", "4096", "4096 x 4096"),
        ],
        default="1024",
    )

    overwrite: BoolProperty(
        name="Overwrite Existing Files",
        description="Re-bake and overwrite PNG files that already exist",
        default=False,
    )

    replace_trees: BoolProperty(
        name="Replace Node Trees After Bake",
        description="Replace each material's Base Color graph with the baked texture",
        default=True,
    )

    batch_size: IntProperty(
        name="Batch Size Per Run",
        description=(
            "Maximum number of materials to bake each time Start is pressed. "
            "Already-flattened materials are skipped, so pressing Start again "
            "resumes with the next chunk. Lower this if Blender struggles"
        ),
        default=200,
        min=1,
        max=100000,
    )

    # ---- runtime / read-only progress state -----------------------------
    is_running: BoolProperty(default=False)
    cancel_requested: BoolProperty(default=False)

    progress: FloatProperty(
        name="Progress", default=0.0, min=0.0, max=1.0, subtype="FACTOR"
    )
    current_index: IntProperty(default=0)
    total_count: IntProperty(default=0)
    current_material: StringProperty(default="")
    current_object: StringProperty(default="")
    elapsed_str: StringProperty(default="0:00")
    remaining_str: StringProperty(default="--:--")
    status_line: StringProperty(default="")


# ============================================================================= #
#  The bake operator  -- BLOCKING single pass (stable; no modal + ops.bake mix)
# ============================================================================= #
#
#  Why blocking instead of modal?
#  ------------------------------
#  Running ``bpy.ops.object.bake`` from inside a modal timer event, together
#  with the constant image/mesh create-and-purge churn, is a well known cause
#  of hard Blender crashes.  A plain blocking loop inside a single operator
#  ``execute`` is dramatically more stable.  The UI is frozen while it runs, but
#  progress is written to the console and the mouse cursor shows a progress bar.
#
#  ``batch_size`` lets very large scenes be processed in chunks: each Start
#  press bakes up to ``batch_size`` still-unflattened materials, so you can run
#  it repeatedly and it simply resumes where it left off (already-flattened
#  materials are skipped).


class ROBLOX_FLATTEN_OT_bake(Operator):
    """Bake every unique material's Base Color into flat PNG textures."""

    bl_idname = "roblox_flatten.bake"
    bl_label = "Flatten Materials"
    bl_options = {"REGISTER"}

    # ------------------------------------------------------------------ #
    @classmethod
    def poll(cls, context):
        # Always clickable; execute() self-resets any stuck state.
        return True

    # ------------------------------------------------------------------ #
    def execute(self, context):
        props = context.scene.roblox_flatten_props
        Utils.log("execute() entered.")

        props.cancel_requested = False

        # Validate output folder.
        folder = bpy.path.abspath(props.output_folder)
        if not folder:
            self.report({"ERROR"}, "Please choose an output folder.")
            return {"CANCELLED"}
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as exc:
            self.report({"ERROR"}, "Cannot create output folder: {}".format(exc))
            return {"CANCELLED"}

        # Collect the unique-material queue.
        Utils.log("Collecting unique materials...")
        queue = MaterialManager.collect_unique_materials()
        if not queue:
            self.report({"WARNING"}, "No bakeable Principled materials found.")
            return {"CANCELLED"}
        Utils.log("Found {} unique materials.".format(len(queue)))

        # Set up the bake environment.
        manager = BakeManager(
            resolution=props.resolution,
            output_folder=folder,
            overwrite=props.overwrite,
            replace_trees=props.replace_trees,
        )
        try:
            manager.setup()
        except Exception as exc:
            Utils.log("Bake setup failed: {}".format(exc))
            self.report({"ERROR"}, "Bake setup failed: {}".format(exc))
            return {"CANCELLED"}

        # Runtime counters.
        succeeded = skipped = failed = 0
        total = len(queue)
        batch_limit = max(1, int(props.batch_size))
        processed_this_run = 0
        start_time = time.time()

        wm = context.window_manager
        wm.progress_begin(0, total)
        props.is_running = True

        try:
            for index, (material, source_obj) in enumerate(queue):
                wm.progress_update(index)
                props.current_index = index
                props.current_material = material.name
                props.current_object = source_obj.name

                # Skip anything already flattened by a previous run.
                if MaterialManager.already_flattened(material):
                    skipped += 1
                    continue

                # Respect the per-run batch cap so huge scenes stay responsive
                # (run Start again to continue with the next chunk).
                if processed_this_run >= batch_limit:
                    Utils.log(
                        "Batch limit ({}) reached -- press Start again to "
                        "continue.".format(batch_limit)
                    )
                    break

                Utils.log(
                    "Baking [{}/{}] '{}' (object '{}')".format(
                        index + 1, total, material.name, source_obj.name
                    )
                )
                try:
                    result = manager.bake_material(material, source_obj)
                    if result is None:
                        skipped += 1
                    else:
                        succeeded += 1
                except Exception as exc:
                    # A single failure never aborts the queue.
                    failed += 1
                    Utils.log("ERROR baking '{}': {}".format(material.name, exc))
                    import traceback
                    traceback.print_exc()

                processed_this_run += 1
        finally:
            try:
                manager.teardown()
            except Exception as exc:
                Utils.log("Teardown warning: {}".format(exc))
            MemoryManager.purge_orphans()
            wm.progress_end()
            props.is_running = False

        elapsed = time.time() - start_time
        props.progress = 1.0
        props.elapsed_str = Utils.format_time(elapsed)
        props.remaining_str = "0:00"
        summary = "Flatten done -- ok:{} skip:{} fail:{} (elapsed {})".format(
            succeeded, skipped, failed, props.elapsed_str
        )
        props.status_line = summary
        Utils.log(summary)
        self.report({"INFO"}, summary)
        return {"FINISHED"}


# ============================================================================= #
#  Cancel operator
# ============================================================================= #


class ROBLOX_FLATTEN_OT_cancel(Operator):
    """Request cancellation of a running bake."""

    bl_idname = "roblox_flatten.cancel"
    bl_label = "Cancel"
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        return context.scene.roblox_flatten_props.is_running

    def execute(self, context):
        context.scene.roblox_flatten_props.cancel_requested = True
        self.report({"INFO"}, "Cancellation requested...")
        return {"FINISHED"}


# ============================================================================= #
#  UI panel
# ============================================================================= #


class ROBLOX_FLATTEN_PT_panel(Panel):
    """Sidebar panel: Roblox Tools > Material Flattener."""

    bl_label = "Material Flattener"
    bl_idname = "ROBLOX_FLATTEN_PT_panel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Roblox Tools"

    def draw(self, context):
        layout = self.layout
        props = context.scene.roblox_flatten_props

        # ---- settings ---------------------------------------------------
        col = layout.column(align=True)
        col.prop(props, "output_folder")
        col.prop(props, "resolution")

        col.prop(props, "batch_size")

        box = layout.box()
        box.prop(props, "overwrite")
        box.prop(props, "replace_trees")

        layout.separator()

        # ---- action buttons --------------------------------------------
        row = layout.row(align=True)
        start = row.row(align=True)
        start.enabled = True  # always clickable; execute() self-resets stuck state
        label = "Working..." if props.is_running else "Start"
        start.operator("roblox_flatten.bake", text=label, icon="RENDER_STILL")

        cancel = row.row(align=True)
        cancel.enabled = props.is_running
        cancel.operator("roblox_flatten.cancel", text="Cancel", icon="CANCEL")

        # ---- progress ---------------------------------------------------
        if props.is_running or props.progress > 0.0:
            layout.separator()
            pbox = layout.box()
            pbox.label(text="Progress", icon="TIME")

            # Progress bar (Blender 4.x supports slider factor as a read-out).
            pbox.prop(props, "progress", text="", slider=True)

            grid = pbox.column(align=True)
            grid.label(text="Material: {}".format(props.current_material or "-"))
            grid.label(text="Object: {}".format(props.current_object or "-"))
            grid.label(
                text="Material {} / {}".format(props.current_index, props.total_count)
            )
            grid.label(text="Elapsed: {}".format(props.elapsed_str))
            grid.label(text="Remaining: {}".format(props.remaining_str))
            if props.status_line:
                pbox.label(text=props.status_line)


# ============================================================================= #
#  Registration
# ============================================================================= #

_CLASSES = (
    ROBLOX_FLATTEN_Properties,
    ROBLOX_FLATTEN_OT_bake,
    ROBLOX_FLATTEN_OT_cancel,
    ROBLOX_FLATTEN_PT_panel,
)


def register():
    for cls in _CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Scene.roblox_flatten_props = PointerProperty(
        type=ROBLOX_FLATTEN_Properties
    )
    Utils.log("Registered.")


def unregister():
    del bpy.types.Scene.roblox_flatten_props
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)
    Utils.log("Unregistered.")


if __name__ == "__main__":
    register()
