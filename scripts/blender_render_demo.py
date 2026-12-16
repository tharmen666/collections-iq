"""Blender (bpy) scene for the CollectIQ 2:30 demo: 3D studio, product screen, presenter with
viseme lip-sync, and multi-angle camera choreography.

Run by scripts/generate_demo_video.py, or directly:
    blender -b --factory-startup -P scripts/blender_render_demo.py -- docs/build/blender_scene.json [1-30]

The JSON (written by the orchestrator) gives:
    fps, frames, width, height
    screens  [{start, end, image}]        product screens shown on the studio display, per frame range
    shots    [{start, kind, focus}]       kind: presenter | wide | angled | close  (focus: box in 1920x1080 screen px)
    visemes  path to {"fps", "frames": [{"v": viseme, "o": openness}]}
    output   frame path pattern, e.g. .../frame_####
"""
import json
import math
import sys

import bpy
from mathutils import Vector

argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
if not argv:
    raise SystemExit("usage: blender -b -P blender_render_demo.py -- scene.json [start-end]")
cfg = json.load(open(argv[0], encoding="utf-8"))
frame_range = [int(x) for x in argv[1].split("-")] if len(argv) > 1 else [1, cfg["frames"]]
vis = json.load(open(cfg["visemes"], encoding="utf-8"))["frames"]

# ------------------------------------------------------------------ scene & render settings
bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
scene.render.resolution_x, scene.render.resolution_y = cfg["width"], cfg["height"]
scene.render.resolution_percentage = 100
scene.render.fps = cfg["fps"]
scene.frame_start, scene.frame_end = frame_range
engines = [e.identifier for e in bpy.types.RenderSettings.bl_rna.properties["engine"].enum_items]
for eng in ("BLENDER_EEVEE_NEXT", "BLENDER_EEVEE", "BLENDER_WORKBENCH"):
    if eng in engines:
        scene.render.engine = eng
        break
if "EEVEE" in scene.render.engine:
    for attr, val in (("taa_render_samples", int(cfg.get("samples", 4))), ("use_gtao", False)):
        if hasattr(scene.eevee, attr):
            setattr(scene.eevee, attr, val)
scene.render.image_settings.file_format = "PNG"
scene.render.filepath = cfg["output"]
try:
    scene.view_settings.view_transform = "Standard"
except TypeError:
    pass

world = bpy.data.worlds.new("Studio")
scene.world = world
world.use_nodes = True
bg = world.node_tree.nodes.get("Background")
bg.inputs[0].default_value = (0.010, 0.030, 0.024, 1)
bg.inputs[1].default_value = 0.6


def material(name, color, rough=0.5, emission=None, image=None, strength=1.0):
    m = bpy.data.materials.new(name)
    try:
        m.use_nodes = True  # deprecated (always on) in newer Blender versions
    except AttributeError:
        pass
    nt = m.node_tree
    for n in list(nt.nodes):
        nt.nodes.remove(n)
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    if image:
        tex = nt.nodes.new("ShaderNodeTexImage")
        tex.image = bpy.data.images.load(image)
        em = nt.nodes.new("ShaderNodeEmission")
        em.inputs["Strength"].default_value = strength
        nt.links.new(tex.outputs["Color"], em.inputs["Color"])
        nt.links.new(em.outputs[0], out.inputs[0])
        return m
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    nt.links.new(bsdf.outputs[0], out.inputs[0])
    bsdf.inputs["Base Color"].default_value = (*color, 1)
    bsdf.inputs["Roughness"].default_value = rough
    if emission:
        key = "Emission Color" if "Emission Color" in bsdf.inputs else "Emission"
        bsdf.inputs[key].default_value = (*emission, 1)
        bsdf.inputs["Emission Strength"].default_value = strength
    return m


def srgb(c):
    return tuple(((v / 255) ** 2.2) for v in c)


def add(obj_op, name, mat=None, **kw):
    obj_op(**kw)
    o = bpy.context.active_object
    o.name = name
    if mat:
        o.data.materials.append(mat)
    return o


# ------------------------------------------------------------------ studio
add(bpy.ops.mesh.primitive_plane_add, "Floor", material("Floor", srgb((20, 40, 34)), 0.35), size=40)
wall = add(bpy.ops.mesh.primitive_plane_add, "Wall", material("Wall", srgb((16, 35, 29)), 0.8), size=40,
           location=(0, 0.35, 10), rotation=(math.pi / 2, 0, 0))
logo_curve = bpy.data.curves.new("LogoText", "FONT")
logo_curve.body = "CollectIQ"
logo_curve.size = 0.55
logo_curve.extrude = 0.03
logo_curve.align_x = "CENTER"
logo = bpy.data.objects.new("Logo", logo_curve)
scene.collection.objects.link(logo)
logo.location = (0, 0.3, 4.15)
logo.rotation_euler = (math.pi / 2, 0, 0)
logo.data.materials.append(material("LogoMat", srgb((207, 224, 217)), emission=srgb((143, 211, 184)), strength=1.5))

# display frame + one emissive screen per segment (only one visible at a time)
SW, SH, SZ = 16 / 9 * 3.0, 3.0, 2.15  # screen width, height, centre height
add(bpy.ops.mesh.primitive_cube_add, "Bezel", material("Bezel", srgb((10, 20, 17)), 0.3), size=1,
    location=(0, 0.06, SZ), scale=(SW + 0.16, 0.06, SH + 0.16))
for i, s in enumerate(cfg["screens"]):
    if s["end"] < frame_range[0] or s["start"] > frame_range[1]:
        continue
    o = add(bpy.ops.mesh.primitive_plane_add, f"Screen{i:03d}",
            material(f"ScreenMat{i:03d}", (1, 1, 1), image=s["image"], strength=1.0),
            size=1, location=(0, 0.0, SZ), rotation=(math.pi / 2, 0, 0))
    o.scale = (SW, SH, 1)
    for f, hidden in ((frame_range[0], not (s["start"] <= frame_range[0] <= s["end"])), (s["start"], False), (s["end"] + 1, True)):
        o.hide_render = hidden
        o.keyframe_insert("hide_render", frame=f)

# lights
for name, loc, energy, size in (("Key", (3.5, -6, 6), 900, 4), ("Fill", (-5, -5, 3), 350, 6), ("Rim", (5, 2, 5), 400, 2)):
    ld = bpy.data.lights.new(name, "AREA")
    ld.energy, ld.size = energy, size
    lo = bpy.data.objects.new(name, ld)
    scene.collection.objects.link(lo)
    lo.location = loc
    lo.rotation_euler = (Vector((0, 0, 1.5)) - Vector(loc)).to_track_quat("-Z", "Y").to_euler()

# ------------------------------------------------------------------ presenter
PX, PY = 3.55, -1.4
skin = material("Skin", srgb((198, 140, 105)), 0.55)
blazer = material("Blazer", srgb((15, 92, 74)), 0.6)
dark = material("Dark", srgb((40, 30, 26)), 0.4)
add(bpy.ops.mesh.primitive_cylinder_add, "Torso", blazer, radius=0.42, depth=1.25, location=(PX, PY, 0.95))
add(bpy.ops.mesh.primitive_uv_sphere_add, "Shoulders", blazer, radius=0.44, location=(PX, PY, 1.55),
    scale=(1.15, 0.85, 0.45))
add(bpy.ops.mesh.primitive_cylinder_add, "Neck", skin, radius=0.1, depth=0.25, location=(PX, PY, 1.78))
head = add(bpy.ops.mesh.primitive_uv_sphere_add, "Head", skin, radius=0.3, location=(PX, PY, 2.1),
           scale=(0.9, 0.9, 1.1), segments=48, ring_count=24)
bpy.ops.object.shade_smooth()
hair = add(bpy.ops.mesh.primitive_uv_sphere_add, "Hair", dark, radius=0.31, location=(PX, PY + 0.03, 2.2),
           scale=(0.93, 0.93, 0.9))
eyes = []
for dx in (-0.1, 0.1):
    e = add(bpy.ops.mesh.primitive_uv_sphere_add, "Eye", material("EyeMat", srgb((30, 24, 20)), 0.2), radius=0.032,
            location=(PX + dx, PY - 0.26, 2.16))
    eyes.append(e)
mouth = add(bpy.ops.mesh.primitive_uv_sphere_add, "Mouth", material("Lips", srgb((120, 40, 44)), 0.4), radius=0.06,
            location=(PX, PY - 0.255, 1.98), scale=(1.0, 0.35, 0.22), segments=24, ring_count=12)
mouth.shape_key_add(name="Basis")
SHAPES = {"open": (0.85, 1, 3.2), "wide": (1.45, 1, 1.4), "round": (0.6, 1, 2.2), "closed": (1.05, 1, 0.35),
          "teeth": (1.0, 1, 1.25)}
for name, (sx, sy, sz) in SHAPES.items():
    k = mouth.shape_key_add(name=name)
    for v in k.data:
        v.co = Vector((v.co.x * sx, v.co.y * sy, v.co.z * sz))
keys = mouth.data.shape_keys.key_blocks
VIS = {"REST": {"closed": 0.6}, "MBP": {"closed": 1.0}, "AI": {"open": 1.0}, "E": {"wide": 1.0, "open": 0.3},
       "O": {"round": 1.0}, "FV": {"teeth": 1.0, "closed": 0.4}, "ETC": {"open": 0.5, "wide": 0.3}}
for f in range(frame_range[0], frame_range[1] + 1):
    v = vis[min(f - 1, len(vis) - 1)]
    weights = VIS.get(v["v"], {})
    for name in SHAPES:
        w = weights.get(name, 0.0)
        if name in ("open", "round", "wide", "teeth"):
            w *= 0.35 + 0.65 * v["o"]
        keys[name].value = w
        keys[name].keyframe_insert("value", frame=f)
# blinks and a gentle head motion
for f in range(frame_range[0], frame_range[1] + 1, 3):
    t = (f - 1) / cfg["fps"]
    closed = (t % 3.7) < 0.12
    for e in eyes:
        e.scale = (1, 1, 0.15 if closed else 1)
        e.keyframe_insert("scale", frame=f)
    for o in (head, hair):
        o.rotation_euler = (0.03 * math.sin(t * 0.9), 0, 0.05 * math.sin(t * 0.6))
        o.keyframe_insert("rotation_euler", frame=f)

# ------------------------------------------------------------------ cameras (one per shot, bound by markers)
def screen_point(px, py):
    return Vector((-SW / 2 + px / 1920 * SW, 0, SZ + SH / 2 - py / 1080 * SH))


def add_camera(name, loc, target, lens=35, dolly=0.0, f0=1, f1=2):
    cd = bpy.data.cameras.new(name)
    cd.lens = lens
    cam = bpy.data.objects.new(name, cd)
    scene.collection.objects.link(cam)
    loc, target = Vector(loc), Vector(target)
    for f, k in ((f0, 0.0), (f1, dolly)):
        cam.location = loc + (target - loc) * k
        cam.rotation_euler = (target - cam.location).to_track_quat("-Z", "Y").to_euler()
        cam.keyframe_insert("location", frame=f)
        cam.keyframe_insert("rotation_euler", frame=f)
    return cam


shots = [s for s in cfg["shots"]]
for i, s in enumerate(shots):
    f0 = s["start"]
    f1 = shots[i + 1]["start"] - 1 if i + 1 < len(shots) else cfg["frames"]
    if f1 < frame_range[0] or f0 > frame_range[1]:
        continue
    head_pt = Vector((PX, PY, 2.05))
    if s["kind"] == "presenter":
        cam = add_camera(f"Cam{i:02d}_presenter", (PX - 0.9, PY - 3.4, 2.1), head_pt - Vector((0.25, 0, 0.15)), 50, 0.06, f0, f1)
    elif s["kind"] == "wide":
        cam = add_camera(f"Cam{i:02d}_wide", (0.9, -10.5, 2.4), (0.9, 0, SZ - 0.1), 35, 0.05, f0, f1)
    elif s["kind"] == "angled":
        cam = add_camera(f"Cam{i:02d}_angled", (PX + 2.6, PY - 4.2, 2.7), (-0.6, 0, SZ), 35, 0.05, f0, f1)
    else:  # close-up on a region of the screen
        x0, y0, x1, y1 = s["focus"]
        c = screen_point((x0 + x1) / 2, (y0 + y1) / 2)
        span = max((x1 - x0) / 1920 * SW / 1.6, (y1 - y0) / 1080 * SH / 0.9)
        cam = add_camera(f"Cam{i:02d}_close", (c.x + 0.2, -span * 1.35 - 0.4, c.z + 0.05), c, 35, 0.08, f0, f1)
    m = scene.timeline_markers.new(f"shot{i:02d}", frame=max(f0, frame_range[0]))
    m.camera = cam
    if scene.camera is None:
        scene.camera = cam

import time as _time
_t = {"start": _time.time(), "n": 0}


def _post(scn, *_):
    _t["n"] += 1
    if _t["n"] % 30 == 0:
        print(f"COLLECTIQ_PROGRESS {_t['n']} frames, {(_time.time() - _t['start']) / _t['n']:.2f}s/frame", flush=True)


bpy.app.handlers.render_post.append(_post)
bpy.ops.render.render(animation=True)
print(f"COLLECTIQ_BLENDER_DONE frames {frame_range[0]}-{frame_range[1]} engine {scene.render.engine}")
