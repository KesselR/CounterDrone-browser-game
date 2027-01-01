"""Rendert Vorschaubilder des exportierten Panzer-GLB mit Cycles.

Aufruf aus dem Repo-Stamm:
    blender -b -P tools/tank/render_preview.py -- build/tank.glb <out_dir> <hdri> [views] [samples] [sun_rot_deg]

views: Kommaliste aus front, side, rear, top, bow, turret (Standard: front,side,rear,turret).
front zeigt den Panzer schräg von vorn, bow genau von vorn.
Die Bilder in docs/images/leopard2a7/ entstanden mit den Standardansichten, 96 Samples und sun_rot_deg 180.
HDRI: „Kloofendal 48d Partly Cloudy (Pure Sky)“ von Poly Haven (CC0), 2K,
https://polyhaven.com/a/kloofendal_48d_partly_cloudy_puresky; ohne HDRI rendert das Skript vor einfarbigem Himmel.
"""
import math
import os
import sys

import bmesh
import bpy
from bpy_extras.object_utils import world_to_camera_view
from mathutils import Matrix, Vector

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cycles_setup import setup_cycles  # noqa: E402 – Blender nimmt den Skriptordner nicht in den Suchpfad auf

args = sys.argv[sys.argv.index("--") + 1:]
GLB, OUT_DIR = args[0], args[1]
HDRI = args[2] if len(args) > 2 else ""
VIEWS = args[3].split(",") if len(args) > 3 else ["front", "side", "rear", "turret"]
SAMPLES = int(args[4]) if len(args) > 4 else 128
SUN_ROT = float(args[5]) if len(args) > 5 else 0.0

bpy.ops.wm.read_factory_settings(use_empty=True)
sc = bpy.context.scene
bpy.ops.import_scene.gltf(filepath=GLB)
# Das GLB enthält je Kette nur ein Glied; wie im Spiel entlang des Kettenpfads aufreihen
for link in [o for o in sc.objects if "track_path_yz" in o]:
    yz = list(link["track_path_yz"])
    path = [Vector((link["track_x"], yz[i], yz[i + 1])) for i in range(0, len(yz), 2)]
    for k, c in enumerate(path):
        t = (path[(k + 1) % len(path)] - path[k - 1]).normalized()
        out = Vector((0, t.z, -t.y))
        copy = bpy.data.objects.new(f"{link.name}_{k}", link.data)
        copy.matrix_world = Matrix.Translation(c) @ Matrix((Vector((1, 0, 0)), -t, out)).transposed().to_4x4()
        sc.collection.objects.link(copy)
    bpy.data.objects.remove(link)
bpy.context.view_layer.update()
tank = [o for o in sc.objects if o.type == "MESH"]

setup_cycles(sc)
sc.cycles.samples = SAMPLES
sc.cycles.use_denoising = True
sc.render.resolution_x, sc.render.resolution_y = 1600, 1000
sc.render.image_settings.file_format = "JPEG"
sc.render.image_settings.quality = 90
sc.view_settings.view_transform = "AgX"
try:
    sc.view_settings.look = "AgX - Medium High Contrast"
except TypeError:
    pass

world = bpy.data.worlds.new("Sky")
sc.world = world
world.use_nodes = True
nt = world.node_tree
bg = nt.nodes["Background"]
if HDRI and os.path.exists(HDRI):
    env = nt.nodes.new("ShaderNodeTexEnvironment")
    env.image = bpy.data.images.load(HDRI)
    tc = nt.nodes.new("ShaderNodeTexCoord")
    mp = nt.nodes.new("ShaderNodeMapping")
    mp.inputs["Rotation"].default_value = (0, 0, math.radians(SUN_ROT))
    nt.links.new(tc.outputs["Generated"], mp.inputs["Vector"])
    nt.links.new(mp.outputs["Vector"], env.inputs["Vector"])
    nt.links.new(env.outputs["Color"], bg.inputs["Color"])
else:
    bg.inputs["Color"].default_value = (0.5, 0.6, 0.75, 1)

# Erdboden: braunes Rauschen mit leichtem Relief
me = bpy.data.meshes.new("Ground")
bm = bmesh.new()
bmesh.ops.create_grid(bm, x_segments=1, y_segments=1, size=150.0)
bm.to_mesh(me)
bm.free()
ground = bpy.data.objects.new("Ground", me)
sc.collection.objects.link(ground)
gm = bpy.data.materials.new("Ground")
gm.use_nodes = True
gnt = gm.node_tree
gb = gnt.nodes["Principled BSDF"]
geo = gnt.nodes.new("ShaderNodeNewGeometry")


def nz(scale, detail):
    n = gnt.nodes.new("ShaderNodeTexNoise")
    n.inputs["Scale"].default_value = scale
    n.inputs["Detail"].default_value = detail
    gnt.links.new(geo.outputs["Position"], n.inputs["Vector"])
    return n


ramp = gnt.nodes.new("ShaderNodeValToRGB")
ramp.color_ramp.elements[0].position = 0.35
ramp.color_ramp.elements[0].color = (0.055, 0.047, 0.036, 1)
ramp.color_ramp.elements[1].position = 0.70
ramp.color_ramp.elements[1].color = (0.15, 0.125, 0.095, 1)
gnt.links.new(nz(0.35, 6).outputs["Fac"], ramp.inputs["Fac"])
gnt.links.new(ramp.outputs["Color"], gb.inputs["Base Color"])
gb.inputs["Roughness"].default_value = 0.95
bump = gnt.nodes.new("ShaderNodeBump")
bump.inputs["Strength"].default_value = 0.35
gnt.links.new(nz(18, 12).outputs["Fac"], bump.inputs["Height"])
gnt.links.new(bump.outputs["Normal"], gb.inputs["Normal"])
me.materials.append(gm)

cam_data = bpy.data.cameras.new("Cam")
cam = bpy.data.objects.new("Cam", cam_data)
sc.collection.objects.link(cam)
sc.camera = cam
cam_data.dof.use_dof = True
cam_data.dof.aperture_fstop = 11

pts = []
for o in tank:
    mw = o.matrix_world
    vs = o.data.vertices
    step = max(1, len(vs) // 600)
    for i in range(0, len(vs), step):
        p = mw @ vs[i].co
        if p.z < 3.1:
            pts.append(p)
lo = Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts)))
hi = Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts)))
center = (lo + hi) / 2
print("Ausdehnung:", tuple(round(v, 2) for v in (hi - lo)))


def set_cam(loc, target):
    cam.location = loc
    cam.rotation_euler = (target - loc).to_track_quat("-Z", "Y").to_euler()
    bpy.context.view_layer.update()


def inside(margin):
    for p in pts:
        v = world_to_camera_view(sc, cam, p)
        if v.z <= 0 or not (margin <= v.x <= 1 - margin and margin <= v.y <= 1 - margin):
            return False
    return True


def fit(direction, target, lens, margin):
    cam_data.lens = lens
    d = Vector(direction).normalized()
    a, b = 1.0, 150.0
    for _ in range(24):
        mid = (a + b) / 2
        set_cam(target + d * mid, target)
        if inside(margin):
            b = mid
        else:
            a = mid
    set_cam(target + d * b, target)
    return b


VIEW_DEF = {
    "front": ((-0.62, -0.76, 0.12), 45, 0.05),
    "side": ((-1.0, 0.0, 0.06), 60, 0.04),
    "rear": ((0.70, 0.62, 0.26), 45, 0.06),
    "top": ((-0.42, -0.50, 0.76), 40, 0.05),
    "bow": ((0.0, -1.0, 0.08), 50, 0.08),
}
for name in VIEWS:
    if name == "turret":
        target = Vector((-0.2, -0.6, 2.25))
        cam_data.lens = 50
        set_cam(target + Vector((-0.55, -0.70, 0.45)).normalized() * 6.0, target)
        dist = 6.0
    else:
        direction, lens, margin = VIEW_DEF[name]
        target = center.copy()
        dist = fit(direction, target, lens, margin)
    cam_data.dof.focus_distance = dist
    sc.render.filepath = os.path.join(OUT_DIR, f"{name}.jpg")
    bpy.ops.render.render(write_still=True)
    print("gerendert:", name, flush=True)
print("fertig")
