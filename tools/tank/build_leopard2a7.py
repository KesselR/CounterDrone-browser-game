"""Erzeugt den Kampfpanzer Leopard 2A7 als GLB für das Spiel (SPEC 14.4).

Aufruf aus dem Repo-Stamm (Blender 5.x):
    blender -b -P tools/tank/build_leopard2a7.py -- build/tank.glb [Texturgröße]

Ablauf:
1. Geometrie aus Profilkörpern, Konvexkörpern und Zylindern, harte Kanten mit
   gehärteten Fasen (Bevel mit Harden Normals).
2. Teile je Knoten zusammenführen: Hull, Turret, Gun, Track_L, Track_R.
3. Gemeinsamen Texturatlas für Wanne, Turm und Rohr mit Cycles backen:
   NATO-Dreifarbtarnung, Kantenabrieb, Staub und Umgebungsverdeckung (AO).
4. Export als GLB mit Draco-komprimierter Geometrie und eingebetteter JPEG-Textur.
   Das Spiel lädt es als Base64 aus assets/tank-glb.js, build/tank.glb dient nur den
   Vorschaubildern und wird nicht eingecheckt.

Koordinaten: Blender Z-up, vorne = -Y, Boden bei z = 0, rechte Fahrzeugseite = -X.
Beim glTF-Export wird vorne zu +Z, wie es die Spielmodelle erwarten. Einheiten: Meter.
Knotennamen ohne Punkt: three.js entfernt Punkte aus Knotennamen.

Maße nach Herstellerangaben (KNDS) und Fachpresse (Army Recognition):
Länge mit Rohr 10,97 m, Wanne 7,72 m, Wanne mit Schürzen 3,70 m breit, Turmdach 2,44 m.
Die 120-mm-Glattrohrkanone L/55 hat keine Mündungsbremse.
"""

import base64
import math
import os
import sys
import tempfile
import time

import bmesh
import bpy
import numpy as np
from mathutils import Matrix, Vector

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cycles_setup import setup_cycles  # noqa: E402 – Blender nimmt den Skriptordner nicht in den Suchpfad auf

ARGS = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
OUT = os.path.abspath(ARGS[0] if ARGS else "build/tank.glb")
JS_OUT = os.path.abspath("assets/tank-glb.js")
TEX = int(ARGS[1]) if len(ARGS) > 1 else 2048
T0 = time.time()

bpy.ops.wm.read_factory_settings(use_empty=True)
SCENE = bpy.context.scene
COLL = SCENE.collection


def log(msg):
    print(f"[{time.time() - T0:6.1f} s] {msg}", flush=True)


def srgb(r, g, b):
    """sRGB-Farbwert (0–255) in lineare Farbe umrechnen."""
    def f(c):
        c /= 255.0
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
    return (f(r), f(g), f(b))


# --- Maße --------------------------------------------------------------------
FRONT, REAR = -3.86, 3.86       # Wanne vorn und hinten
DECK = 1.50                     # Oberkante Wanne
SPONSON = 1.08                  # Unterkante Oberwanne über den Ketten
BELLY = 0.56                    # Bodenfreiheit
HW = 1.70                       # halbe Breite Oberwanne
LW = 1.10                       # halbe Breite Unterwanne zwischen den Ketten
TX = 1.40                       # Kettenmitte
TW = 0.635                      # Kettenbreite
TRACK_HALF = 0.04               # halbe Kettendicke
WHEEL_R, WHEEL_Z = 0.35, 0.43
WHEEL_YS = [-2.42 + i * 0.80 for i in range(7)]
IDLER_Y, IDLER_Z, IDLER_R = -3.30, 0.60, 0.33          # Leitrad vorn
SPROCKET_Y, SPROCKET_Z, SPROCKET_R = 3.36, 0.62, 0.36  # Antriebsrad hinten

GLACIS_Y0, GLACIS_Y1, GLACIS_Z1 = -1.65, FRONT + 0.12, 1.14
GLACIS_SLOPE = (DECK - GLACIS_Z1) / (GLACIS_Y0 - GLACIS_Y1)
GLACIS_ANGLE = math.atan(GLACIS_SLOPE)

TURRET_POS = (0.0, 0.10, 1.52)  # Drehpunkt Turm (Welt)
ROOF = 0.92                     # Turmdach, lokal
GUN_POS = (0.0, -1.05, 0.50)    # Schildzapfen, lokal zum Turm
MUZZLE_Y = -6.16                # Mündung, lokal zur Rohrwiege

CAMO_GREEN = srgb(58, 70, 46)   # Bronzegrün
CAMO_BROWN = srgb(88, 66, 46)   # Lederbraun
CAMO_BLACK = srgb(34, 34, 32)   # Teerschwarz
WEAR = srgb(122, 112, 94)
DUST = srgb(118, 100, 78)


def glacis_z(y):
    return DECK - (GLACIS_Y0 - y) * GLACIS_SLOPE


# --- Materialien ---------------------------------------------------------------
def sock(sockets, name, typ=None):
    for s in sockets:
        if s.name == name and (typ is None or s.type == typ):
            return s
    raise KeyError(name)


def feed(nt, target, value):
    if isinstance(value, bpy.types.NodeSocket):
        nt.links.new(value, target)
    elif isinstance(value, (tuple, list)):
        target.default_value = (*value, 1.0) if len(value) == 3 else value
    else:
        target.default_value = value


def mix(nt, blend, fac, a, b):
    n = nt.nodes.new("ShaderNodeMix")
    n.data_type = "RGBA"
    n.blend_type = blend
    feed(nt, sock(n.inputs, "Factor", "VALUE"), fac)
    feed(nt, sock(n.inputs, "A", "RGBA"), a)
    feed(nt, sock(n.inputs, "B", "RGBA"), b)
    return sock(n.outputs, "Result", "RGBA")


def map_range(nt, value, fmin, fmax, tmin, tmax):
    n = nt.nodes.new("ShaderNodeMapRange")
    feed(nt, sock(n.inputs, "Value", "VALUE"), value)
    for name, v in (("From Min", fmin), ("From Max", fmax), ("To Min", tmin), ("To Max", tmax)):
        sock(n.inputs, name, "VALUE").default_value = v
    return sock(n.outputs, "Result", "VALUE")


def math_op(nt, op, a, b, clamp=False):
    n = nt.nodes.new("ShaderNodeMath")
    n.operation = op
    n.use_clamp = clamp
    feed(nt, n.inputs[0], a)
    feed(nt, n.inputs[1], b)
    return n.outputs[0]


def noise(nt, vector, scale, detail, rough=0.5, distortion=0.0):
    n = nt.nodes.new("ShaderNodeTexNoise")
    n.inputs["Scale"].default_value = scale
    n.inputs["Detail"].default_value = detail
    n.inputs["Roughness"].default_value = rough
    n.inputs["Distortion"].default_value = distortion
    nt.links.new(vector, n.inputs["Vector"])
    return n.outputs["Fac"]


def bake_material(name, base=None, camo=False, var=0.12, wear=0.0, dust=0.8, rough=0.8):
    """Quellmaterial für den Atlas: Farbe, Abrieb und Staub werden gebacken."""
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    nt = m.node_tree
    bsdf = nt.nodes["Principled BSDF"]
    bsdf.inputs["Roughness"].default_value = rough
    geo = nt.nodes.new("ShaderNodeNewGeometry")
    pos = geo.outputs["Position"]
    if camo:
        ramp = nt.nodes.new("ShaderNodeValToRGB")
        cr = ramp.color_ramp
        cr.interpolation = "CONSTANT"
        cr.elements[0].position = 0.0
        cr.elements[0].color = (*CAMO_GREEN, 1.0)
        cr.elements[1].position = 0.468
        cr.elements[1].color = (*CAMO_BLACK, 1.0)
        cr.elements.new(0.505).color = (*CAMO_BROWN, 1.0)
        nt.links.new(noise(nt, pos, 0.42, 2.0, 0.55, 0.45), ramp.inputs["Fac"])
        color = ramp.outputs["Color"]
    else:
        color = base
    if var:
        v = map_range(nt, noise(nt, pos, 5.0, 8.0), 0.3, 0.7, 1.0 - var, 1.0 + var)
        color = mix(nt, "MULTIPLY", 1.0, color, v)
    if wear:
        bev = nt.nodes.new("ShaderNodeBevel")
        bev.samples = 8
        bev.inputs["Radius"].default_value = 0.015
        dot = nt.nodes.new("ShaderNodeVectorMath")
        dot.operation = "DOT_PRODUCT"
        nt.links.new(bev.outputs["Normal"], dot.inputs[0])
        nt.links.new(geo.outputs["Normal"], dot.inputs[1])
        edge = map_range(nt, sock(dot.outputs, "Value"), 0.995, 0.93, 0.0, 1.0)
        chips = map_range(nt, noise(nt, pos, 14.0, 10.0), 0.42, 0.62, 0.0, 1.0)
        fac = math_op(nt, "MULTIPLY", math_op(nt, "MULTIPLY", edge, chips), wear)
        color = mix(nt, "MIX", fac, color, WEAR)
    if dust:
        sep = nt.nodes.new("ShaderNodeSeparateXYZ")
        nt.links.new(pos, sep.inputs[0])
        sepn = nt.nodes.new("ShaderNodeSeparateXYZ")
        nt.links.new(geo.outputs["Normal"], sepn.inputs[0])
        low = map_range(nt, sep.outputs["Z"], 0.25, 1.40, 1.0, 0.0)
        top = map_range(nt, sepn.outputs["Z"], 0.75, 1.0, 0.0, 0.35)
        patchy = map_range(nt, noise(nt, pos, 2.2, 6.0), 0.35, 0.65, 0.45, 1.0)
        amount = math_op(nt, "MULTIPLY", math_op(nt, "ADD", low, top, clamp=True), patchy)
        color = mix(nt, "MIX", math_op(nt, "MULTIPLY", amount, dust), color, DUST)
    feed(nt, bsdf.inputs["Base Color"], color)
    return m


def plain_material(name, rgb, rough=0.8, metal=0.0):
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    bsdf = m.node_tree.nodes["Principled BSDF"]
    bsdf.inputs["Base Color"].default_value = (*rgb, 1.0)
    bsdf.inputs["Roughness"].default_value = rough
    bsdf.inputs["Metallic"].default_value = metal
    return m


MAT = {
    "paint": bake_material("Paint", camo=True, wear=0.8, dust=0.85),
    "rubber": bake_material("Rubber", base=srgb(30, 30, 30), var=0.15, dust=0.7),
    "steel": bake_material("Steel", base=srgb(70, 70, 68), wear=0.5, dust=0.6),
    "grille": bake_material("Grille", base=srgb(22, 22, 20), var=0.1, dust=0.4),
    "fabric": bake_material("Fabric", base=srgb(72, 74, 50), var=0.25, dust=0.5),
    "lamp": bake_material("Lamp", base=srgb(196, 192, 172), var=0.04, dust=0.0),
    "tail": bake_material("TailLight", base=srgb(150, 22, 16), var=0.04, dust=0.0),
    "bore": bake_material("Bore", base=srgb(6, 6, 6), var=0.0, dust=0.0),
    "glass": plain_material("Glass", srgb(16, 22, 27), rough=0.06),
}
TRACK_STEEL = plain_material("TrackSteel", srgb(64, 61, 56), rough=0.55, metal=0.6)
TRACK_RUBBER = plain_material("TrackRubber", srgb(28, 28, 28), rough=0.92)


# --- Geometrie-Helfer --------------------------------------------------------------
def place(axis, center):
    """Matrix: legt die Z-Achse eines Grundkörpers auf axis und verschiebt ihn."""
    rot = {
        "x": Matrix.Rotation(math.pi / 2, 4, "Y"),
        "y": Matrix.Rotation(math.pi / 2, 4, "X"),
        "z": Matrix.Identity(4),
    }[axis]
    return Matrix.Translation(center) @ rot


def toward(direction, center):
    """Matrix: legt die Z-Achse auf eine beliebige Richtung."""
    rot = Vector((0, 0, 1)).rotation_difference(Vector(direction).normalized())
    return Matrix.Translation(center) @ rot.to_matrix().to_4x4()


def axis_center(axis, a0, a1, c1, c2):
    mid = (a0 + a1) / 2
    return {"x": (mid, c1, c2), "y": (c1, mid, c2), "z": (c1, c2, mid)}[axis]


def bm_hull(points):
    bm = bmesh.new()
    for p in points:
        bm.verts.new(p)
    res = bmesh.ops.convex_hull(bm, input=bm.verts[:])
    drop = {g for g in res["geom_interior"] + res["geom_unused"] if isinstance(g, bmesh.types.BMVert)}
    if drop:
        bmesh.ops.delete(bm, geom=list(drop), context="VERTS")
    bmesh.ops.dissolve_limit(bm, angle_limit=math.radians(1.0), verts=bm.verts[:], edges=bm.edges[:])
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces[:])
    return bm


def bm_prism(profile, axis, a0, a1, bm=None):
    """Profil (2D, ohne die Achse) entlang axis von a0 bis a1 extrudieren."""
    bm = bm or bmesh.new()

    def p(u, v, w):
        return {"x": (w, u, v), "y": (u, w, v), "z": (u, v, w)}[axis]

    r0 = [bm.verts.new(p(u, v, a0)) for u, v in profile]
    r1 = [bm.verts.new(p(u, v, a1)) for u, v in profile]
    bm.faces.new(r0[::-1])
    bm.faces.new(r1)
    n = len(profile)
    for i in range(n):
        j = (i + 1) % n
        bm.faces.new((r0[i], r0[j], r1[j], r1[i]))
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces[:])
    return bm


def bm_cyl(r, depth, matrix, segs=24, r2=None, bm=None):
    bm = bm or bmesh.new()
    bmesh.ops.create_cone(
        bm, cap_ends=True, cap_tris=False, segments=segs,
        radius1=r, radius2=r if r2 is None else r2, depth=depth, matrix=matrix,
    )
    return bm


def bm_tube(r_out, r_in, depth, matrix, segs=24, bm=None):
    bm = bm or bmesh.new()
    h = depth / 2
    rings = []
    for r, z in ((r_out, -h), (r_out, h), (r_in, h), (r_in, -h)):
        ring = []
        for k in range(segs):
            a = 2 * math.pi * k / segs
            ring.append(bm.verts.new(matrix @ Vector((r * math.cos(a), r * math.sin(a), z))))
        rings.append(ring)
    for a in range(4):
        b = (a + 1) % 4
        for k in range(segs):
            k2 = (k + 1) % segs
            bm.faces.new((rings[a][k], rings[a][k2], rings[b][k2], rings[b][k]))
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces[:])
    return bm


def bm_box(size, center, rot=None, bm=None):
    bm = bm or bmesh.new()
    m = Matrix.Translation(center)
    if rot is not None:
        m = m @ rot
    bmesh.ops.create_cube(bm, size=1.0, matrix=m @ Matrix.Diagonal((*size, 1.0)))
    return bm


def bm_gear_x(cy, cz, r_root, r_tip, teeth, x0, x1):
    prof = []
    pitch = 2 * math.pi / teeth
    for k in range(teeth):
        a = k * pitch
        for da, r in ((-0.30, r_root), (-0.13, r_tip), (0.13, r_tip), (0.30, r_root)):
            prof.append((cy + r * math.cos(a + da * pitch), cz + r * math.sin(a + da * pitch)))
    return bm_prism(prof, "x", x0, x1)


PARTS = {"hull": [], "turret": [], "gun": []}
PARENT = {}


def anchor(name, loc=(0, 0, 0), parent=None):
    obj = bpy.data.objects.new(name, bpy.data.meshes.new(name))
    COLL.objects.link(obj)
    obj.location = loc
    obj.parent = parent
    return obj


def empty(name, loc, parent):
    obj = bpy.data.objects.new(name, None)
    COLL.objects.link(obj)
    obj.empty_display_type = "PLAIN_AXES"
    obj.empty_display_size = 0.3
    obj.location = loc
    obj.parent = parent
    return obj


def part(name, bm, mat="paint", group="hull", bevel=None, angle=8.0, segs=2, sharp=30.0):
    me = bpy.data.meshes.new(name)
    bm.to_mesh(me)
    bm.free()
    me.materials.append(MAT[mat])
    me.shade_smooth()
    obj = bpy.data.objects.new(name, me)
    COLL.objects.link(obj)
    obj.parent = PARENT[group]
    if bevel:
        mod = obj.modifiers.new("Fase", "BEVEL")
        mod.width = bevel
        mod.segments = segs
        mod.limit_method = "ANGLE"
        mod.angle_limit = math.radians(angle)
        mod.harden_normals = True
    else:
        me.set_sharp_from_angle(angle=math.radians(sharp))
    PARTS[group].append(obj)
    return obj


def box(name, size, center, mat="paint", group="hull", rot=None, bevel=0.01):
    return part(name, bm_box(size, center, rot), mat, group, bevel=bevel)


def cyl(name, r, axis, a0, a1, c1, c2, mat="paint", group="hull", segs=24, bevel=None):
    m = place(axis, axis_center(axis, a0, a1, c1, c2))
    return part(name, bm_cyl(r, abs(a1 - a0), m, segs), mat, group, bevel=bevel, angle=30.0)


def tube(name, r_out, r_in, axis, a0, a1, c1, c2, mat="paint", group="hull", segs=24, bevel=None):
    m = place(axis, axis_center(axis, a0, a1, c1, c2))
    return part(name, bm_tube(r_out, r_in, abs(a1 - a0), m, segs), mat, group, bevel=bevel, angle=30.0)


def cone_y(name, ya, ra, yb, rb, mat="paint", group="gun", segs=28, x=0.0, z=0.0):
    # create_cone: radius1 liegt nach der Drehung auf der +Y-Seite.
    r1, r2 = (ra, rb) if ya > yb else (rb, ra)
    m = place("y", (x, (ya + yb) / 2, z))
    return part(name, bm_cyl(r1, abs(ya - yb), m, segs, r2=r2), mat, group, angle=30.0)


def bar(name, p0, p1, r, mat="paint", group="hull", segs=8):
    p0, p1 = Vector(p0), Vector(p1)
    m = toward(p1 - p0, (p0 + p1) / 2)
    return part(name, bm_cyl(r, (p1 - p0).length, m, segs), mat, group)


def bolts(name, axis, face, sign, centers, r=0.02, h=0.016, group="hull", mat="paint"):
    """Schraubenköpfe auf einer Fläche senkrecht zu axis (x oder y)."""
    bm = bmesh.new()
    for c1, c2 in centers:
        a = face + sign * h / 2
        bm_cyl(r, h, place(axis, axis_center(axis, a, a, c1, c2)), segs=6, bm=bm)
    return part(name, bm, mat, group)


# --- Knoten ------------------------------------------------------------------
HULL = anchor("Hull")
TURRET = anchor("Turret", TURRET_POS)
GUN = anchor("Gun", GUN_POS, parent=TURRET)
PARENT.update(hull=HULL, turret=TURRET, gun=GUN)
empty("Muzzle", (0.0, MUZZLE_Y - 0.02, 0.0), GUN)
empty("Coax", (0.30, -0.99, -0.10), GUN)
empty("Exhaust", (0.85, REAR + 0.08, 1.22), HULL)

# --- Wanne -------------------------------------------------------------------
log("Wanne")
upper = [(REAR, SPONSON), (REAR, 1.43), (REAR - 0.07, DECK), (GLACIS_Y0, DECK),
         (GLACIS_Y1, GLACIS_Z1), (FRONT, 1.10), (FRONT, SPONSON)]
part("Hull.Upper", bm_prism(upper, "x", -HW, HW), bevel=0.03)
lower = [(FRONT + 0.02, SPONSON), (FRONT + 0.60, BELLY), (REAR - 0.40, BELLY),
         (REAR - 0.03, 0.84), (REAR - 0.03, SPONSON)]
part("Hull.Lower", bm_prism(lower, "x", -LW, LW), bevel=0.03)
cyl("Hull.Ring", 1.16, "z", DECK - 0.01, DECK + 0.02, 0.0, TURRET_POS[1], mat="grille", segs=48)

GLACIS_ROT = Matrix.Rotation(GLACIS_ANGLE, 4, "X")

# Fahrerluke rechts vorn mit drei Winkelspiegeln
box("Hull.DriverHatch", (0.66, 0.74, 0.04), (-0.70, -2.35, glacis_z(-2.35) + 0.02), rot=GLACIS_ROT)
cyl("Hull.DriverHinge", 0.035, "x", -1.0, -0.4, -1.98, glacis_z(-1.98) + 0.04, segs=10)
bm_p = bmesh.new()
bm_g = bmesh.new()
for dx in (-0.22, 0.0, 0.22):
    c = Vector((-0.70 + dx, -2.85, glacis_z(-2.85) + 0.05))
    m = Matrix.Translation(c) @ GLACIS_ROT
    bm_box((0.17, 0.11, 0.10), c, GLACIS_ROT, bm=bm_p)
    bm_box((0.13, 0.012, 0.05), m @ Vector((0, -0.058, 0.01)), GLACIS_ROT, bm=bm_g)
part("Hull.Periscopes", bm_p, bevel=0.008)
part("Hull.PeriscopeGlass", bm_g, "glass")

for sx in (1, -1):
    s = "L" if sx > 0 else "R"
    # Scheinwerfer mit Schutzbügel
    x, y = sx * 1.25, -3.50
    base = glacis_z(y)
    box(f"Hull.Light.{s}", (0.40, 0.20, 0.17), (x, y, base + 0.07), bevel=0.012)
    bm_l = bmesh.new()
    for dxl in (-0.10, 0.10):
        bm_cyl(0.055, 0.016, place("y", (x + dxl, y - 0.106, base + 0.09)), segs=16, bm=bm_l)
    part(f"Hull.Lens.{s}", bm_l, "lamp")
    for dxl in (-0.10, 0.10):
        tube(f"Hull.Bezel.{s}{dxl}", 0.068, 0.054, "y", y - 0.10, y - 0.125, x + dxl, base + 0.09, segs=16)
    for gx in (-0.24, 0.24):
        bar(f"Hull.GuardPost.{s}{gx}", (x + gx, y - 0.16, base), (x + gx, y - 0.16, base + 0.27), 0.016)
        bar(f"Hull.GuardSide.{s}{gx}", (x + gx, y - 0.16, base + 0.27), (x + gx, y + 0.10, base + 0.25), 0.016)
    bar(f"Hull.GuardTop.{s}", (x - 0.24, y - 0.16, base + 0.27), (x + 0.24, y - 0.16, base + 0.27), 0.016)
    # Abschleppösen
    box(f"Hull.TowFront.{s}", (0.10, 0.10, 0.18), (sx * 0.95, FRONT - 0.03, 0.92), bevel=0.01)
    tube(f"Hull.TowRingFront.{s}", 0.075, 0.045, "x", sx * 0.93, sx * 0.97, FRONT - 0.10, 0.84, mat="steel", segs=16)
    box(f"Hull.TowRear.{s}", (0.10, 0.10, 0.18), (sx * 0.95, REAR + 0.03, 0.92), bevel=0.01)
    tube(f"Hull.TowRingRear.{s}", 0.075, 0.045, "x", sx * 0.93, sx * 0.97, REAR + 0.10, 0.84, mat="steel", segs=16)
    # Schmutzfänger über den Ketten
    box(f"Hull.FlapFront.{s}", (HW - LW - 0.04, 0.02, 0.24), (sx * (LW + HW) / 2, FRONT + 0.03, SPONSON - 0.12),
        mat="rubber", bevel=None)
    box(f"Hull.FlapRear.{s}", (HW - LW - 0.04, 0.02, 0.24), (sx * (LW + HW) / 2, REAR - 0.03, SPONSON - 0.12),
        mat="rubber", bevel=None)
    # Motordeck: Lufteinlass mit Lamellen
    gx = sx * 0.85
    box(f"Hull.GrilleFrame.{s}", (1.20, 2.00, 0.03), (gx, 2.55, DECK + 0.015), bevel=0.008)
    box(f"Hull.GrilleBase.{s}", (1.10, 1.90, 0.006), (gx, 2.55, DECK + 0.033), mat="grille", bevel=None)
    bm_s = bmesh.new()
    for i in range(12):
        bm_box((1.10, 0.05, 0.035), (gx, 1.66 + i * 0.162, DECK + 0.05), bm=bm_s)
    part(f"Hull.GrilleSlats.{s}", bm_s, bevel=0.006)
    # Heck: Auspuffgitter und Rückleuchten
    box(f"Hull.ExhaustFrame.{s}", (1.00, 0.05, 0.36), (gx, REAR + 0.02, 1.22), bevel=0.008)
    box(f"Hull.ExhaustBase.{s}", (0.92, 0.01, 0.28), (gx, REAR + 0.047, 1.22), mat="grille", bevel=None)
    bm_s = bmesh.new()
    for i in range(5):
        bm_box((0.92, 0.035, 0.03), (gx, REAR + 0.065, 1.11 + i * 0.055),
               Matrix.Rotation(math.radians(-35), 4, "X"), bm=bm_s)
    part(f"Hull.ExhaustSlats.{s}", bm_s)
    box(f"Hull.TailBox.{s}", (0.18, 0.06, 0.11), (sx * 1.45, REAR + 0.03, 1.36), bevel=0.008)
    box(f"Hull.TailLens.{s}", (0.14, 0.01, 0.07), (sx * 1.45, REAR + 0.065, 1.36), mat="tail", bevel=None)

box("Hull.DeckPanel", (0.42, 2.00, 0.035), (0.0, 2.55, DECK + 0.017), bevel=0.008)
for hy in (1.85, 3.25):
    bar(f"Hull.DeckHandle.{hy}", (-0.12, hy, DECK + 0.05), (0.12, hy, DECK + 0.05), 0.014, mat="steel")

# Seitenschürzen: drei schwere Panzerplatten vorn, vier leichte dahinter
SKIRTS = [(-3.62, -2.80, 0.13), (-2.78, -1.95, 0.13), (-1.93, -1.08, 0.13), (-1.06, 0.03, 0.05),
          (0.05, 1.14, 0.05), (1.16, 2.24, 0.05), (2.26, 3.32, 0.05)]
for sx in (1, -1):
    s = "L" if sx > 0 else "R"
    zb, zt = 0.64, DECK - 0.005
    for i, (y0, y1, t) in enumerate(SKIRTS):
        xi, xo = HW + 0.005, HW + 0.005 + t
        ins = 0.035 if t > 0.1 else 0.012
        pts = []
        for y in (y0, y1):
            # Oberkante folgt vorn der geneigten Bugplatte
            top = min(zt, glacis_z(y) - 0.005) if y < GLACIS_Y0 else zt
            for z in (zb, top):
                pts.append((xi, y, z))
                pts.append((xo, y + (ins if y == y0 else -ins), z + (ins if z == zb else -ins)))
        if i == 0:
            pts = [p for p in pts if not (p[1] <= y0 + ins + 1e-6 and p[2] <= zb + ins + 1e-6)]
            pts += [(xi, y0 + 0.40, zb), (xo, y0 + 0.40, zb + ins), (xi, y0, zb + 0.32), (xo, y0 + ins, zb + 0.32)]
        part(f"Skirt.{s}.{i}", bm_hull([(sx * x, y, z) for x, y, z in pts]), bevel=0.018 if t > 0.1 else 0.01)
        if t > 0.1:
            ys = [y0 + (j + 0.5) * (y1 - y0) / 4 for j in range(4)]
            bolts(f"Skirt.Bolts.{s}.{i}", "x", sx * xo, sx,
                  [(y, (min(zt, glacis_z(y)) if y < GLACIS_Y0 else zt) - 0.08) for y in ys]
                  + [(y, zb + 0.10) for y in ys if not (i == 0 and y < y0 + 0.45)])
        else:
            box(f"Skirt.Rib.{s}.{i}", (0.016, y1 - y0 - 0.06, 0.05), (sx * (xo + 0.008), (y0 + y1) / 2, 1.05),
                bevel=0.005)

# --- Laufwerk ------------------------------------------------------------------
log("Laufwerk")
for sx in (1, -1):
    s = "L" if sx > 0 else "R"
    for i, y in enumerate(WHEEL_YS):
        # Außenrad mit Gummibandage, vertiefter Scheibe, Nabe und Radmuttern
        xa, xb = TX + 0.06, TX + 0.26
        tube(f"Wheel.{s}{i}.Tire", WHEEL_R, 0.283, "x", sx * xa, sx * xb, y, WHEEL_Z,
             mat="rubber", segs=24, bevel=0.012)
        cyl(f"Wheel.{s}{i}.Disc", 0.285, "x", sx * (xa + 0.01), sx * (xb - 0.03), y, WHEEL_Z, segs=24)
        cyl(f"Wheel.{s}{i}.Hub", 0.13, "x", sx * (xb - 0.03), sx * (xb + 0.03), y, WHEEL_Z, segs=16, bevel=0.01)
        cyl(f"Wheel.{s}{i}.Cap", 0.075, "x", sx * (xb + 0.03), sx * (xb + 0.055), y, WHEEL_Z, mat="steel", segs=12)
        bolts(f"Wheel.{s}{i}.Bolts", "x", sx * (xb + 0.03), sx,
              [(y + 0.10 * math.cos(a), WHEEL_Z + 0.10 * math.sin(a)) for a in np.linspace(0, 2 * math.pi, 6, endpoint=False)],
              r=0.016, h=0.014, mat="steel")
        # Innenrad, weitgehend verdeckt: nur Bandage und Scheibe
        xa, xb = TX - 0.26, TX - 0.06
        cyl(f"Wheel.{s}{i}.Inner", WHEEL_R, "x", sx * xa, sx * xb, y, WHEEL_Z, mat="rubber", segs=16)
    # Leitrad vorn
    for k, (xa, xb) in enumerate(((TX + 0.07, TX + 0.25), (TX - 0.25, TX - 0.07))):
        cyl(f"Idler.{s}.{k}", IDLER_R, "x", sx * xa, sx * xb, IDLER_Y, IDLER_Z, segs=24, bevel=0.012)
        tube(f"Idler.{s}.{k}.Rim", IDLER_R - 0.005, IDLER_R - 0.07, "x", sx * xb, sx * (xb + 0.02 * (1 if k == 0 else -1)),
             IDLER_Y, IDLER_Z, segs=24)
    cyl(f"Idler.{s}.Hub", 0.12, "x", sx * (TX - 0.25), sx * (TX + 0.31), IDLER_Y, IDLER_Z, segs=20, bevel=0.01)
    cyl(f"Idler.{s}.Cap", 0.08, "x", sx * (TX + 0.31), sx * (TX + 0.34), IDLER_Y, IDLER_Z, mat="steel", segs=16)
    cyl(f"Idler.{s}.Arm", 0.09, "x", sx * LW, sx * (TX - 0.25), IDLER_Y, IDLER_Z, mat="grille", segs=12)
    # Antriebsrad hinten mit zwei Zahnkränzen
    for k, (xa, xb) in enumerate(((TX - 0.30, TX - 0.20), (TX + 0.20, TX + 0.30))):
        part(f"Sprocket.{s}.{k}", bm_gear_x(SPROCKET_Y, SPROCKET_Z, 0.335, 0.39, 11, sx * xa, sx * xb))
    cyl(f"Sprocket.{s}.Drum", 0.27, "x", sx * (TX - 0.20), sx * (TX + 0.20), SPROCKET_Y, SPROCKET_Z, segs=20)
    cyl(f"Sprocket.{s}.Hub", 0.17, "x", sx * (TX + 0.30), sx * (TX + 0.36), SPROCKET_Y, SPROCKET_Z, segs=24, bevel=0.01)
    cyl(f"Sprocket.{s}.Cap", 0.10, "x", sx * (TX + 0.36), sx * (TX + 0.39), SPROCKET_Y, SPROCKET_Z, mat="steel", segs=16)
    bolts(f"Sprocket.{s}.Bolts", "x", sx * (TX + 0.36), sx,
          [(SPROCKET_Y + 0.135 * math.cos(a), SPROCKET_Z + 0.135 * math.sin(a))
           for a in np.linspace(0, 2 * math.pi, 10, endpoint=False)], r=0.016, h=0.014, mat="steel")
    cyl(f"Sprocket.{s}.Drive", 0.25, "x", sx * LW, sx * (TX - 0.30), SPROCKET_Y, SPROCKET_Z, mat="grille", segs=24)


# --- Ketten -------------------------------------------------------------------
def convex_loop(circles, samples=144):
    pts = []
    for cy, cz, r in circles:
        for k in range(samples):
            a = 2 * math.pi * k / samples
            pts.append((cy + r * math.cos(a), cz + r * math.sin(a)))
    pts = sorted(set(pts))

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower, upper = [], []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]  # gegen den Uhrzeigersinn in (y, z)


def resample(poly, target_pitch):
    segs, total = [], 0.0
    for i, a in enumerate(poly):
        b = poly[(i + 1) % len(poly)]
        length = math.dist(a, b)
        segs.append((a, b, length))
        total += length
    n = round(total / target_pitch)
    pitch = total / n
    out, i, acc = [], 0, 0.0
    for k in range(n):
        d = k * pitch
        while acc + segs[i][2] < d:
            acc += segs[i][2]
            i += 1
        a, b, length = segs[i]
        t = (d - acc) / length
        out.append((a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t))
    return out, pitch


def add_box(bm, center, axes, half, mat_index):
    ax, ay, az = axes
    vs = []
    for ix in (-1, 1):
        for iy in (-1, 1):
            for iz in (-1, 1):
                vs.append(bm.verts.new(center + ax * (ix * half[0]) + ay * (iy * half[1]) + az * (iz * half[2])))
    for q in ((0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)):
        f = bm.faces.new([vs[i] for i in q])
        f.material_index = mat_index


log("Ketten")
LOOP = convex_loop([(IDLER_Y, IDLER_Z, IDLER_R + TRACK_HALF)]
                   + [(y, WHEEL_Z, WHEEL_R + TRACK_HALF) for y in WHEEL_YS]
                   + [(SPROCKET_Y, SPROCKET_Z, SPROCKET_R + TRACK_HALF)])
LINKS, PITCH = resample(LOOP, 0.184)
TRACKS = []


def add_link(bm, c, t, sx):
    """Ein Kettenglied um den Punkt c anfügen, t zeigt in Laufrichtung."""
    X = Vector((1, 0, 0))
    out = Vector((0, t.z, -t.y))
    frame = (X, t, out)
    add_box(bm, c, frame, (TW / 2, 0.44 * PITCH, 0.032), 0)
    for off in (-0.165, 0.165):
        add_box(bm, c + X * off + out * 0.048, frame, (0.135, 0.36 * PITCH, 0.018), 1)
    add_box(bm, c - out * 0.077, frame, (0.035, 0.05, 0.045), 0)
    add_box(bm, c + X * (sx * (TW / 2 + 0.02)) + t * (0.5 * PITCH), frame, (0.025, 0.16 * PITCH, 0.034), 0)


def track_mesh(name, bm):
    """Kettengeometrie mit Stahl- und Gummimaterial in ein Mesh schreiben."""
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces[:])
    me = bpy.data.meshes.new(name)
    bm.to_mesh(me)
    bm.free()
    me.materials.append(TRACK_STEEL)
    me.materials.append(TRACK_RUBBER)
    me.shade_smooth()
    me.set_sharp_from_angle(angle=math.radians(30))
    return me


for sx in (1, -1):
    s = "L" if sx > 0 else "R"
    bm = bmesh.new()
    n = len(LINKS)
    for k, (py, pz) in enumerate(LINKS):
        ny, nz = LINKS[(k + 1) % n]
        qy, qz = LINKS[k - 1]
        t = Vector((0, ny - qy, nz - qz)).normalized()
        add_link(bm, Vector((sx * TX, py, pz)), t, sx)
    obj = bpy.data.objects.new(f"Track_{s}", track_mesh(f"Track_{s}", bm))
    COLL.objects.link(obj)
    # Für die Kettenanimation im Spiel: Gliedmitten (y, z) und Teilung
    obj["track_pitch"] = PITCH
    obj["track_x"] = sx * TX
    obj["track_path_yz"] = [v for p in LINKS for v in p]
    TRACKS.append(obj)
log(f"Kette: {len(LINKS)} Glieder je Seite, Teilung {PITCH:.3f} m")

# --- Turm ------------------------------------------------------------------------
log("Turm")
G = "turret"
body = []
for sx in (-1, 1):
    body += [(sx * 1.42, -1.30, 0.02), (sx * 1.42, 1.98, 0.02),
             (sx * 1.62, -1.30, 0.22), (sx * 1.62, 2.20, 0.24),
             (sx * 1.62, -1.30, 0.84), (sx * 1.62, 2.20, 0.84),
             (sx * 1.53, -1.23, ROOF), (sx * 1.53, 2.13, ROOF)]
part("Turret.Body", bm_hull(body), group=G, bevel=0.03)
# Keilförmige Zusatzpanzerung vorn (Pfeilform in der Draufsicht)
for sx in (-1, 1):
    wedge = [(sx * 0.52, -1.29, 0.06), (sx * 1.62, -1.29, 0.06), (sx * 0.52, -1.29, 0.90), (sx * 1.62, -1.29, 0.84),
             (sx * 0.52, -2.30, 0.06), (sx * 0.52, -2.30, 0.30), (sx * 1.62, -1.74, 0.06), (sx * 1.62, -1.74, 0.46)]
    part(f"Turret.Wedge.{sx}", bm_hull(wedge), group=G, bevel=0.02)
box("Turret.MantletFrame", (1.00, 0.10, 0.74), (0.0, -1.34, 0.48), group=G, bevel=0.015)

for sx in (-1, 1):
    s = "L" if sx > 0 else "R"
    # Seitliche Zusatzpanzerung
    plate = []
    for x, ins in ((1.62, 0.0), (1.68, 0.02)):
        for y in (-1.22 + ins, 1.30 - ins):
            for z in (0.16 + ins, 0.86 - ins):
                plate.append((sx * x, y, z))
    part(f"Turret.SidePlate.{s}", bm_hull(plate), group=G, bevel=0.01)
    ys = [-1.05 + j * 0.45 for j in range(6)]
    bolts(f"Turret.SideBolts.{s}", "x", sx * 1.68, sx, [(y, 0.79) for y in ys] + [(y, 0.23) for y in ys], group=G)
    # Staukästen hinten an den Turmseiten
    bin_pts = []
    for x, ins in ((1.62, 0.0), (1.84, 0.03)):
        for y in (1.36 + ins, 2.16 - ins):
            for z in (0.22 + ins, 0.80 - ins):
                bin_pts.append((sx * x, y, z))
    part(f"Turret.Bin.{s}", bm_hull(bin_pts), group=G, bevel=0.015)
    box(f"Turret.BinLid.{s}", (0.012, 0.74, 0.02), (sx * 1.846, 1.76, 0.70), group=G, bevel=None)
    for ly in (1.55, 1.97):
        box(f"Turret.BinLatch.{s}{ly}", (0.03, 0.06, 0.08), (sx * 1.85, ly, 0.66), mat="steel", group=G, bevel=0.005)
    # Nebelmittelwurfanlage: zwei Reihen mit je vier Bechern
    box(f"Turret.SmokeBracket.{s}", (0.10, 0.62, 0.12), (sx * 1.73, 0.80, 0.70), group=G, bevel=0.01)
    d = Vector((sx * 0.30, -0.45, 0.84)).normalized()
    bm_t = bmesh.new()
    for row, (dx, z) in enumerate(((0.0, 0.76), (0.07, 0.86))):
        for i in range(4):
            c = Vector((sx * (1.72 + dx), 0.58 + i * 0.15, z)) + d * 0.10
            bm_tube(0.041, 0.032, 0.26, toward(d, c), segs=12, bm=bm_t)
    part(f"Turret.Smoke.{s}", bm_t, group=G)

# Staukorb am Turmheck mit Ladung
bx0, bx1, by0, by1, bz0, bz1 = -1.40, 1.40, 2.20, 2.74, 0.16, 0.78
rails = [((bx0, by0, bz0), (bx0, by1, bz0)), ((bx1, by0, bz0), (bx1, by1, bz0)), ((bx0, by1, bz0), (bx1, by1, bz0)),
         ((bx0, by0, bz1), (bx0, by1, bz1)), ((bx1, by0, bz1), (bx1, by1, bz1)), ((bx0, by1, bz1), (bx1, by1, bz1))]
for x in (bx0, -0.93, -0.47, 0.0, 0.47, 0.93, bx1):
    rails.append(((x, by1, bz0), (x, by1, bz1)))
for x in (bx0, bx1):
    rails.append(((x, (by0 + by1) / 2, bz0), (x, (by0 + by1) / 2, bz1)))
bm_r = bmesh.new()
for p0, p1 in rails:
    p0, p1 = Vector(p0), Vector(p1)
    bm_cyl(0.016, (p1 - p0).length + 0.02, toward(p1 - p0, (p0 + p1) / 2), segs=8, bm=bm_r)
part("Turret.Basket", bm_r, group=G)
box("Turret.BasketFloor", (2.80, 0.54, 0.02), (0.0, (by0 + by1) / 2, bz0), mat="grille", group=G, bevel=None)
cyl("Turret.Tarp", 0.17, "x", -0.75, 0.75, 2.47, 0.35, mat="fabric", group=G, segs=24, bevel=0.02)
cyl("Turret.TarpSmall", 0.11, "x", -0.60, 0.60, 2.45, 0.62, mat="fabric", group=G, segs=20, bevel=0.015)
for sx2 in (-0.45, 0.45):
    tube(f"Turret.Strap{sx2}", 0.176, 0.15, "x", sx2 - 0.025, sx2 + 0.025, 2.47, 0.35, mat="rubber", group=G, segs=24)
for bxp in (-1.05, 1.05):
    box(f"Turret.AmmoBox{bxp}", (0.36, 0.42, 0.30), (bxp, 2.47, 0.33), mat="steel", group=G, bevel=0.012)

# Dachaufbauten
# Richtschützenoptik (Hundehütte) rechts vorn
dog = []
for x in (-1.25, -0.62):
    dog += [(x, -0.50, ROOF - 0.02), (x, -0.50, ROOF + 0.42), (x, -1.20, ROOF - 0.02), (x, -1.00, ROOF + 0.42)]
part("Turret.GunnerSight", bm_hull(dog), group=G, bevel=0.02)
n = Vector((0, -0.44, 0.20)).normalized()
c = Vector((-0.935, -1.10, ROOF + 0.20)) + n * 0.008
box("Turret.GunnerWindow", (0.44, 0.015, 0.26), c, mat="glass", group=G,
    rot=Matrix.Rotation(-math.atan2(0.20, 0.44), 4, "X"), bevel=None)
box("Turret.GunnerVisor", (0.52, 0.14, 0.03), (-0.935, -1.04, ROOF + 0.44), group=G, bevel=0.006)
# Rundblickperiskop des Kommandanten
cyl("Turret.PeriPost", 0.14, "z", ROOF, ROOF + 0.40, -0.52, -0.05, group=G, segs=20, bevel=0.01)
peri = [(x, y, z) for x in (-0.70, -0.34) for y in (-0.25, 0.15) for z in (ROOF + 0.40, ROOF + 0.68)]
part("Turret.PeriHead", bm_hull(peri), group=G, bevel=0.025)
box("Turret.PeriWindow", (0.24, 0.015, 0.13), (-0.52, -0.258, ROOF + 0.55), mat="glass", group=G, bevel=None)
# Kommandantenluke mit acht Winkelspiegeln
hx, hy = -0.88, 0.62
tube("Turret.CmdRing", 0.47, 0.37, "z", ROOF - 0.01, ROOF + 0.10, hx, hy, group=G, segs=32, bevel=0.01)
cyl("Turret.CmdHatch", 0.39, "z", ROOF + 0.06, ROOF + 0.12, hx, hy, group=G, segs=32, bevel=0.012)
bm_p, bm_g = bmesh.new(), bmesh.new()
for k in range(8):
    a = math.radians(22.5 + 45 * k)
    rot = Matrix.Rotation(a + math.pi / 2, 4, "Z")
    c = Vector((hx + 0.53 * math.cos(a), hy + 0.53 * math.sin(a), ROOF + 0.10))
    bm_box((0.15, 0.10, 0.12), c, rot, bm=bm_p)
    bm_box((0.11, 0.012, 0.05), c + Vector((math.cos(a), math.sin(a), 0)) * 0.052 + Vector((0, 0, 0.015)), rot, bm=bm_g)
part("Turret.CmdPeriscopes", bm_p, group=G, bevel=0.008)
part("Turret.CmdGlass", bm_g, "glass", group=G)
# Ladeschützenluke
tube("Turret.LoaderRing", 0.40, 0.31, "z", ROOF - 0.01, ROOF + 0.07, 0.72, 0.80, group=G, segs=32, bevel=0.01)
cyl("Turret.LoaderHatch", 0.34, "z", ROOF + 0.04, ROOF + 0.09, 0.72, 0.80, group=G, segs=32, bevel=0.01)
box("Turret.LoaderHinge", (0.30, 0.08, 0.06), (0.72, 1.16, ROOF + 0.07), group=G, bevel=0.01)
# Fernbedienbare Waffenstation (FLW 200)
rx, ry = 0.80, -0.40
cyl("Turret.RwsBase", 0.27, "z", ROOF - 0.01, ROOF + 0.10, rx, ry, group=G, segs=32, bevel=0.012)
box("Turret.RwsPost", (0.26, 0.30, 0.30), (rx, ry + 0.05, ROOF + 0.25), group=G, bevel=0.015)
box("Turret.RwsCradle", (0.26, 0.62, 0.22), (rx, ry - 0.02, ROOF + 0.51), group=G, bevel=0.02)
cyl("Turret.RwsJacket", 0.035, "y", ry - 0.33, ry - 0.62, rx, ROOF + 0.52, group=G, segs=12)
cyl("Turret.RwsBarrel", 0.020, "y", ry - 0.62, ry - 1.12, rx, ROOF + 0.52, mat="steel", group=G, segs=10)
cyl("Turret.RwsMuzzle", 0.030, "y", ry - 1.12, ry - 1.19, rx, ROOF + 0.52, mat="steel", group=G, segs=10)
box("Turret.RwsSensor", (0.17, 0.26, 0.17), (rx - 0.24, ry - 0.08, ROOF + 0.50), group=G, bevel=0.012)
cyl("Turret.RwsLens", 0.05, "y", ry - 0.21, ry - 0.225, rx - 0.24, ROOF + 0.52, mat="glass", group=G, segs=16)
box("Turret.RwsAmmo", (0.12, 0.30, 0.22), (rx + 0.20, ry, ROOF + 0.47), mat="steel", group=G, bevel=0.01)
# Windsensor, Antennen, Lüfter, Hebeösen
bar("Turret.WindMast", (-0.30, 1.85, ROOF), (-0.30, 1.85, ROOF + 0.55), 0.014, mat="steel", group=G)
cyl("Turret.WindHead", 0.035, "z", ROOF + 0.55, ROOF + 0.62, -0.30, 1.85, group=G, segs=12)
for sx in (-1, 1):
    ax = sx * 1.25
    cyl(f"Turret.AntBase{sx}", 0.06, "z", ROOF - 0.01, ROOF + 0.12, ax, 1.85, group=G, segs=12, bevel=0.008)
    cyl(f"Turret.AntSpring{sx}", 0.03, "z", ROOF + 0.12, ROOF + 0.22, ax, 1.85, mat="rubber", group=G, segs=10)
    bar(f"Turret.AntWhip{sx}", (ax, 1.85, ROOF + 0.22), (ax, 2.15, ROOF + 2.30), 0.007, mat="rubber", group=G, segs=6)
cyl("Turret.Vent", 0.23, "z", ROOF - 0.01, ROOF + 0.11, 0.25, 1.35, group=G, segs=32, bevel=0.015)
tube("Turret.VentGrille", 0.20, 0.12, "z", ROOF + 0.11, ROOF + 0.125, 0.25, 1.35, mat="grille", group=G, segs=32)
for ex, ey in ((-1.35, -1.0), (1.35, -1.0), (-1.35, 1.95), (1.35, 1.95)):
    tube(f"Turret.Eye{ex}{ey}", 0.055, 0.03, "x", ex - 0.015, ex + 0.015, ey, ROOF + 0.045, group=G, segs=12)

# --- Rohr --------------------------------------------------------------------
log("Rohr")
G = "gun"
shield = []
for x, y, z0, z1 in ((0.46, -0.18, -0.34, 0.36), (0.40, -0.80, -0.28, 0.30), (0.32, -0.86, -0.20, 0.22)):
    for sx in (-1, 1):
        shield += [(sx * x, y, z0), (sx * x, y, z1)]
part("Gun.Shield", bm_hull(shield), group=G, bevel=0.02)
cyl("Gun.Collar", 0.20, "y", -0.86, -1.00, 0.0, 0.0, group=G, segs=32, bevel=0.01)
cyl("Gun.DustCover", 0.165, "y", -1.00, -1.10, 0.0, 0.0, mat="rubber", group=G, segs=28)
cone_y("Gun.Sleeve1", -1.10, 0.125, -2.15, 0.120)
cone_y("Gun.EvacIn", -2.15, 0.120, -2.26, 0.158)
cone_y("Gun.Evacuator", -2.26, 0.158, -2.94, 0.158)
cone_y("Gun.EvacOut", -2.94, 0.158, -3.05, 0.117)
cone_y("Gun.Sleeve2", -3.05, 0.117, -6.00, 0.098)


def sleeve_r(y):
    if y > -2.15:
        return 0.125 - (-1.10 - y) * (0.005 / 1.05)
    return 0.117 - (-3.05 - y) * (0.019 / 2.95)


for by in (-1.70, -3.60, -4.40, -5.20):
    r = sleeve_r(by)
    tube(f"Gun.Band{by}", r + 0.012, r - 0.01, "y", by + 0.025, by - 0.025, 0.0, 0.0, group=G, segs=28)
for cy in (-2.27, -2.93):
    tube(f"Gun.Clamp{cy}", 0.166, 0.14, "y", cy + 0.02, cy - 0.02, 0.0, 0.0, group=G, segs=28)
tube("Gun.Muzzle", 0.090, 0.060, "y", -6.00, MUZZLE_Y, 0.0, 0.0, group=G, segs=28)
cyl("Gun.Bore", 0.0605, "y", -6.02, -6.03, 0.0, 0.0, mat="bore", group=G, segs=20)
box("Gun.MRS", (0.08, 0.14, 0.06), (0.0, -5.93, 0.128), group=G, bevel=0.008)
box("Gun.MRSGlass", (0.05, 0.01, 0.03), (0.0, -5.857, 0.128), mat="glass", group=G, bevel=None)
cyl("Gun.CoaxPort", 0.04, "y", -0.84, -0.88, 0.30, -0.10, group=G, segs=12)
cyl("Gun.CoaxBarrel", 0.018, "y", -0.84, -0.99, 0.30, -0.10, mat="steel", group=G, segs=10)

# --- Modifikatoren anwenden und je Knoten zusammenführen -------------------------
log("Fasen anwenden")
VL = bpy.context.view_layer
VL.update()


def select(objs, active):
    for o in VL.objects:
        o.select_set(False)
    for o in objs:
        o.select_set(True)
    VL.objects.active = active


for group in PARTS.values():
    for obj in group:
        if obj.modifiers:
            VL.objects.active = obj
            bpy.ops.object.modifier_apply(modifier=obj.modifiers[0].name)

def compact_slots(obj):
    """Leere und doppelte Materialplätze entfernen, Flächen neu zuordnen."""
    me = obj.data
    mats = list(me.materials)
    idx = np.empty(len(me.polygons), dtype=np.int32)
    me.polygons.foreach_get("material_index", idx)
    uniq, remap = [], np.zeros(max(1, len(mats)), dtype=np.int32)
    for i, m in enumerate(mats):
        if m is None:
            continue
        if m not in uniq:
            uniq.append(m)
        remap[i] = uniq.index(m)
    me.materials.clear()
    for m in uniq:
        me.materials.append(m)
    me.polygons.foreach_set("material_index", remap[idx])
    me.update()


log("Zusammenführen")
for name, target in (("hull", HULL), ("turret", TURRET), ("gun", GUN)):
    select(PARTS[name] + [target], target)
    bpy.ops.object.join()
    compact_slots(target)
BAKED = [HULL, TURRET, GUN]

# --- UV-Atlas -----------------------------------------------------------------
log("UV-Abwicklung")
select(BAKED, HULL)
bpy.ops.object.mode_set(mode="EDIT")
bpy.ops.mesh.select_all(action="SELECT")
bpy.ops.uv.smart_project(angle_limit=math.radians(60), island_margin=0.002)
bpy.ops.uv.pack_islands(rotate=True, margin=0.003)
bpy.ops.object.mode_set(mode="OBJECT")

# --- Backen ----------------------------------------------------------------------
setup_cycles(SCENE)
log(f"Cycles-Gerät: {SCENE.cycles.device}")

SCENE.render.bake.margin = 8
world = bpy.data.worlds.new("BakeWorld")
SCENE.world = world
world.light_settings.distance = 1.2

ground_me = bpy.data.meshes.new("BakeGround")
gbm = bmesh.new()
bmesh.ops.create_grid(gbm, x_segments=1, y_segments=1, size=15.0)
gbm.to_mesh(ground_me)
gbm.free()
ground = bpy.data.objects.new("BakeGround", ground_me)
COLL.objects.link(ground)


def bake_into(img, bake_type, samples, **kw):
    for mat in {m for o in BAKED for m in o.data.materials if m is not None}:
        nt = mat.node_tree
        node = nt.nodes.get("BakeTarget") or nt.nodes.new("ShaderNodeTexImage")
        node.name = "BakeTarget"
        node.image = img
        for nd in nt.nodes:
            nd.select = False
        node.select = True
        nt.nodes.active = node
    SCENE.cycles.samples = samples
    select(BAKED, HULL)
    bpy.ops.object.bake(type=bake_type, margin=8, use_clear=True, **kw)


img_col = bpy.data.images.new("BakeColor", TEX, TEX, alpha=False, float_buffer=True)
img_ao = bpy.data.images.new("BakeAO", TEX, TEX, alpha=False, float_buffer=True)
log("Farbe backen")
bake_into(img_col, "DIFFUSE", 16, pass_filter={"COLOR"})
log("AO backen")
bake_into(img_ao, "AO", 96)

col = np.empty(TEX * TEX * 4, dtype=np.float32)
ao = np.empty(TEX * TEX * 4, dtype=np.float32)
img_col.pixels.foreach_get(col)
img_ao.pixels.foreach_get(ao)
col = col.reshape(-1, 4)[:, :3]
ao = np.clip(ao.reshape(-1, 4)[:, :1], 0.0, 1.0)
lin = np.clip(col * (0.22 + 0.78 * ao ** 1.1), 0.0, 1.0)
enc = np.where(lin <= 0.0031308, lin * 12.92, 1.055 * np.power(lin, 1 / 2.4) - 0.055)
rgba = np.concatenate([enc, np.ones((enc.shape[0], 1), dtype=np.float32)], axis=1).astype(np.float32)
atlas = bpy.data.images.new("Leopard2A7_Atlas", TEX, TEX, alpha=False)
atlas.pixels.foreach_set(rgba.ravel())
atlas_path = os.path.join(tempfile.mkdtemp(), "leopard2a7_atlas.jpg")
atlas.file_format = "JPEG"
atlas.filepath_raw = atlas_path
SCENE.render.image_settings.quality = 90
atlas.save()
atlas = bpy.data.images.load(atlas_path)
log(f"Atlas gespeichert: {os.path.getsize(atlas_path) // 1024} KB")

bpy.data.objects.remove(ground)

# --- Endmaterial: Atlas für alles außer Glas ----------------------------------------
final = bpy.data.materials.new("Leopard2A7")
final.use_nodes = True
fbsdf = final.node_tree.nodes["Principled BSDF"]
ftex = final.node_tree.nodes.new("ShaderNodeTexImage")
ftex.image = atlas
final.node_tree.links.new(ftex.outputs["Color"], fbsdf.inputs["Base Color"])
fbsdf.inputs["Roughness"].default_value = 0.78
fbsdf.inputs["Metallic"].default_value = 0.0
glass = MAT["glass"]

for obj in BAKED:
    me = obj.data
    idx = np.empty(len(me.polygons), dtype=np.int32)
    me.polygons.foreach_get("material_index", idx)
    is_glass = np.array([m == glass for m in me.materials], dtype=bool)
    new_idx = np.where(is_glass[idx], 1, 0).astype(np.int32)
    me.materials.clear()
    me.materials.append(final)
    if new_idx.any():
        me.materials.append(glass)
    me.polygons.foreach_set("material_index", new_idx)
    me.update()

# --- Export -------------------------------------------------------------------
# Die vollen Ketten braucht nur das Backen (AO). Exportiert wird je Seite ein Glied im Ursprung,
# Laufrichtung -Y und außen +Z. Spiel und Vorschau reihen es entlang track_path_yz auf.
for obj, sx in zip(TRACKS, (1, -1)):
    bm = bmesh.new()
    add_link(bm, Vector((0, 0, 0)), Vector((0, -1, 0)), sx)
    obj.data = track_mesh(f"{obj.name}_Link", bm)

tris = 0
for obj in BAKED + TRACKS:
    obj.data.calc_loop_triangles()
    tris += len(obj.data.loop_triangles)
    log(f"{obj.name}: {len(obj.data.loop_triangles)} Dreiecke, Materialien {[m.name for m in obj.data.materials]}")
log(f"Dreiecke gesamt: {tris}")

props = bpy.ops.export_scene.gltf.get_rna_type().properties.keys()
options = dict(filepath=OUT, export_format="GLB", export_yup=True, export_apply=False, export_extras=True,
               export_image_format="AUTO", export_cameras=False, export_lights=False, use_selection=False,
               # Draco, weil jede neue Fassung in voller Größe in der Git-Historie landet (SPEC 14.4).
               # 14 Bit Position: unter 1 mm Raster bei 11 m Länge.
               export_draco_mesh_compression_enable=True, export_draco_mesh_compression_level=10,
               export_draco_position_quantization=14, export_draco_normal_quantization=10,
               export_draco_texcoord_quantization=12)
missing = [k for k in options if k not in props]
if any(k.startswith("export_draco") for k in missing):
    raise SystemExit(f"glTF-Exporter ohne Draco-Optionen: {missing}")
os.makedirs(os.path.dirname(OUT), exist_ok=True)
bpy.ops.export_scene.gltf(**{k: v for k, v in options.items() if k in props})
log(f"Exportiert: {OUT} ({os.path.getsize(OUT) // 1024} KB)")

# Base64-Skript für das Spiel, weil der Browser über file:// keine .glb nachlädt (ADR 0001)
with open(OUT, "rb") as fh:
    data = base64.b64encode(fh.read()).decode("ascii")
with open(JS_OUT, "w", encoding="utf-8") as fh:
    fh.write("// Erzeugt von tools/tank/build_leopard2a7.py, nicht von Hand bearbeiten.\n")
    fh.write("// Leopard 2A7 als GLB in Base64; als klassisches Skript lädt es auch über file:// (ADR 0001).\n")
    fh.write(f"window.TANK_GLB = '{data}';\n")
log(f"Exportiert: {JS_OUT} ({os.path.getsize(JS_OUT) // 1024} KB)")
