# Handoff: Roblox Material Flattener addon — finish via Blender MCP

## Copy-paste prompt for your LOCAL Claude Code session

> You are running locally with the **Blender MCP** server connected (the `blender-mcp`
> addon is installed and "Connect to Claude" is running inside Blender). Your job is to
> finish and **live-test** a Blender 4.5 addon called **Roblox Material Flattener**.
>
> There is an existing implementation at `roblox_material_flattener.py` (I'll paste it
> below / it's in this folder). It bakes every unique material's Principled BSDF **Base
> Color** into a flat Roblox-compatible PNG and rewires the material to
> `Image Texture -> Base Color`, leaving all other sockets untouched. It has already been
> through two rounds of fixes but has **never actually been verified running inside
> Blender** — the previous session had no Blender connection.
>
> Do this:
> 1. Use the Blender MCP `get_scene_info` / `get_object_info` tools to inspect the real
>    scene (the file is `RE9_FBI_Office.blend` on the user's Desktop, ~1500 meshes /
>    ~1500 materials, all Principled BSDF, all with valid UVs).
> 2. Load the addon into Blender via the MCP `execute_blender_code` tool (exec the file,
>    call `register()`), or install it as an addon. Confirm the **Roblox Tools > Material
>    Flattener** panel appears.
> 3. **Actually run a bake on a tiny subset first** (set Batch Size = 2–3, resolution
>    512) by driving the operator through `execute_blender_code`
>    (`bpy.ops.roblox_flatten.bake()`), NOT by asking the user to click. Watch for:
>    - PNGs written to the chosen output folder as `MaterialName_BaseColor.png`
>    - the material's Base Color now fed by a single Image Texture node
>    - no crash, no stuck state
> 4. Fix whatever breaks. Known risk areas to verify empirically:
>    - `bpy.ops.object.bake` context/poll errors when called headless vs. from the panel
>    - the temp bake plane + reusable material slot approach actually receiving the bake
>    - color space of the saved PNG (Base Color should be sRGB, not washed out)
>    - orphan purge not deleting data still in use
>    - memory staying flat across many bakes (only ONE temp image at a time)
>    - the DIFFUSE + COLOR-only pass genuinely excluding lighting
> 5. Once 2–3 bake correctly, scale the batch up and confirm it holds. Report actual
>    results (files created, before/after node graph, timings), not assumptions.
>
> Constraints from the original spec (must still hold): single Python file; classes for
> UI / Bake / Material / Node / Memory managers; unique materials only (shared baked
> once, all users reconnected); only Base Color changes; sanitized filenames; overwrite
> + replace-node-trees checkboxes; folder picker; resolution 512/1024/2048/4096;
> progress + ETA + console logging; per-material error handling that never aborts the
> queue; memory-efficient for 1500+ materials.
>
> Deliverable: the corrected `roblox_material_flattener.py`, verified working against the
> real scene, plus a short note of what you changed and what you observed.

## Context / history (what already happened)

- Built a single-file Blender 4.5 addon: `roblox_material_flattener.py`.
- **Round 1:** UI + modal operator. User: "did nothing, nothing baked." Console showed
  the addon registered but the bake never ran.
- **Round 2 fix:** `poll()` was disabling the Start button when a prior run left
  `is_running=True` stuck. Made Start always clickable, added `invoke()`, immediate
  logging, self-reset of stuck state.
- **Round 3 fix (current state):** User reported **Blender crashed**. Root cause was
  almost certainly running `bpy.ops.object.bake` from inside a **modal timer** plus GPU
  forcing plus per-bake recursive orphan purge — a known crash pattern. Reworked to a
  **blocking single-pass** `execute()`, removed GPU forcing (uses user's device,
  single-sample CPU bake), added a **Batch Size** field so huge scenes run in resumable
  chunks (already-flattened materials are skipped), and removed mid-bake render-op calls.
- **Still unverified in Blender.** No Blender MCP was available in the cloud session, so
  nothing was ever executed against a real scene. That is the whole point of the local
  handoff.

## Current design summary

- `Utils` — filename sanitize, time format, logging.
- `NodeManager` — find Principled (follows active Material Output), insert/remove bake
  target node, `replace_base_color` (disconnects old Base Color graph, connects baked
  Image Texture, sRGB).
- `MemoryManager` — one 8-bit temp image at a time, `free_image(do_unlink)`,
  `orphans_purge`.
- `MaterialManager` — `collect_unique_materials` (dedup by `as_pointer()`, needs UVs +
  Principled), `already_flattened` skip check.
- `BakeManager` — Cycles DIFFUSE, `use_pass_direct/indirect=False`, `use_pass_color=True`,
  samples=1; single reusable temp plane (full 0..1 UV quad) re-pointed per material;
  saves PNG, reloads from disk, rewires; full setup/teardown restore.
- `ROBLOX_FLATTEN_OT_bake` — blocking loop, `batch_size` cap, per-material try/except,
  wm progress, summary report.
- `ROBLOX_FLATTEN_OT_cancel`, `ROBLOX_FLATTEN_PT_panel` (category "Roblox Tools").

## Things to specifically double-check while testing

1. **Headless operator context.** `bpy.ops.object.bake()` may need a proper context
   override when driven from `execute_blender_code` rather than a panel button. If it
   throws a poll/context error, wrap with `bpy.context.temp_override(...)` using a
   VIEW_3D area/region, or run the bake logic against the object directly.
2. **Bake target must be the active image node** in the material actually on the active
   object — verify the reusable-plane-shares-user-material trick works; if not, bake on a
   per-material temp material instead.
3. **PNG not washed out** — confirm sRGB on save and on the reloaded image.
4. **Shared materials** — pick a material used by multiple objects and confirm all users
   show the baked texture after one bake.
5. **Memory** — log image count before/after; it must not grow by ~1500.

## Repo / branch

- Work branch: `claude/blender-roblox-material-flatten-3acrjc`
- File: `roblox_material_flattener.py` (latest blocking version is committed on that branch)
- Commit any verified fixes to the same branch.
