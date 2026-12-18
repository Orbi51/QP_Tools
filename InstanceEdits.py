# InstanceEdits.py
"""Instance Edits: hand-tweak instances of any geometry-nodes scatter without losing the scatter.

Edits live in a companion mesh ("<target> Edits"): one box per edited instance, the size of the asset's bounding
box, edited in Edit Mode. A geometry-nodes modifier placed last in the target's stack hides each edited instance's
procedural twin (matched by the instance `id`) and rebuilds it from an asset palette at the box's transform.
Plan: tasks/instance_edits_plan.md (local).
"""
import bpy
from mathutils import Matrix, Vector

GROUP_NAME = ".QP_Instance Edits V01"
GROUP_VERSION = 1
MOD_NAME = "QP Instance Edits"
ID_SPLIT = 65536          # id -> (floor(id / 65536), id mod 65536): both exact in a float, a 32-bit id is not
KEY_Z = 1.0               # keys sit at z = 1 so an empty lookup (0, 0, 0) never matches
MATCH_DIST = 0.25
MIN_THICKNESS = 0.05      # thin box axes are padded to this fraction of the largest axis

# box corner k sits at bmin + size * (k & 1, k >> 1 & 1, k >> 2 & 1)
BOX_FACES = ((0, 2, 3, 1), (4, 5, 7, 6), (0, 1, 5, 4), (2, 6, 7, 3), (0, 4, 6, 2), (1, 3, 7, 5))

module_enabled = True
_is_registered = False


def split_id(i):
    return divmod(i, ID_SPLIT)  # floored, like Integer Math DIVIDE_FLOOR / FLOORED_MODULO


# ---------------------------------------------------------------- node group

class _Builder:
    def __init__(self, ng):
        self.ng, self.N, self.L = ng, ng.nodes, ng.links

    def node(self, idname, x, y, **props):
        n = self.N.new(idname)
        n.location = (x, y)
        for k, v in props.items():
            setattr(n, k, v)
        return n

    @staticmethod
    def sock(n, name, out=False):
        for s in (n.outputs if out else n.inputs):
            if s.name == name and s.enabled:
                return s
        raise KeyError(f"{n.bl_idname}: no {'output' if out else 'input'} '{name}'")

    def feed(self, socket, value):
        if isinstance(value, bpy.types.NodeSocket):
            self.L.new(value, socket)
        else:
            socket.default_value = value

    def named(self, name, data_type, x, y):
        n = self.node("GeometryNodeInputNamedAttribute", x, y, data_type=data_type)
        n.inputs["Name"].default_value = name
        return self.sock(n, "Attribute", True)

    def imath(self, op, a, b, x, y):
        n = self.node("FunctionNodeIntegerMath", x, y, operation=op)
        self.feed(n.inputs[0], a)
        self.feed(n.inputs[1], b)
        return n.outputs[0]

    def math(self, op, a, b, x, y):
        n = self.node("ShaderNodeMath", x, y, operation=op)
        self.feed(n.inputs[0], a)
        self.feed(n.inputs[1], b)
        return n.outputs[0]

    def vmath(self, op, a, b, x, y):
        n = self.node("ShaderNodeVectorMath", x, y, operation=op)
        self.feed(n.inputs[0], a)
        if op == "SCALE":
            self.feed(self.sock(n, "Scale"), b)
        else:
            self.feed(n.inputs[1], b)
        return self.sock(n, "Value" if op == "DISTANCE" else "Vector", True)

    def compare(self, data_type, op, a, b, x, y):
        n = self.node("FunctionNodeCompare", x, y, data_type=data_type, operation=op)
        ins = [s for s in n.inputs if s.enabled]
        self.feed(ins[0], a)
        self.feed(ins[1], b)
        return n.outputs[0]

    def band(self, a, b, x, y, op="AND"):
        n = self.node("FunctionNodeBooleanMath", x, y, operation=op)
        self.feed(n.inputs[0], a)
        if b is not None:
            self.feed(n.inputs[1], b)
        return n.outputs[0]

    def sample_index(self, geo, value, index, data_type, x, y):
        n = self.node("GeometryNodeSampleIndex", x, y, data_type=data_type, domain="POINT")
        self.feed(n.inputs["Geometry"], geo)
        self.feed(self.sock(n, "Value"), value)
        self.feed(n.inputs["Index"], index)
        return self.sock(n, "Value", True)

    def separate(self, v, x, y):
        n = self.node("ShaderNodeSeparateXYZ", x, y)
        self.feed(n.inputs[0], v)
        return n.outputs

    def combine(self, a, b, c, x, y):
        n = self.node("ShaderNodeCombineXYZ", x, y)
        for s, v in zip(n.inputs, (a, b, c)):
            self.feed(s, v)
        return n.outputs[0]


def build_node_group():
    """Return the Instance Edits node group, building it when missing or outdated."""
    ng = bpy.data.node_groups.get(GROUP_NAME)
    if ng and ng.get("qp_version") == GROUP_VERSION:
        return ng
    if ng:
        ng.name = GROUP_NAME + " (old)"
    ng = bpy.data.node_groups.new(GROUP_NAME, "GeometryNodeTree")
    ng["qp_version"] = GROUP_VERSION
    ng.is_modifier = True
    it = ng.interface
    it.new_socket("Instances", in_out="INPUT", socket_type="NodeSocketGeometry")
    it.new_socket("Edits Object", in_out="INPUT", socket_type="NodeSocketObject")
    it.new_socket("Palette", in_out="INPUT", socket_type="NodeSocketCollection")
    use = it.new_socket("Use Edits", in_out="INPUT", socket_type="NodeSocketBool")
    use.default_value = True
    it.new_socket("Instances", in_out="OUTPUT", socket_type="NodeSocketGeometry")

    g = _Builder(ng)
    gi = g.node("NodeGroupInput", -2400, 0)
    go = g.node("NodeGroupOutput", 1800, 0)
    inst_in = gi.outputs[0]

    # ---- boxes: one point per valid box, carrying its decoded transform and its id key
    eo = g.node("GeometryNodeObjectInfo", -2200, 600, transform_space="RELATIVE")
    g.feed(eo.inputs["Object"], g.sock(gi, "Edits Object", True))
    mesh = g.sock(eo, "Geometry", True)
    idx = g.node("GeometryNodeInputIndex", -2200, 300).outputs[0]
    pos = g.node("GeometryNodeInputPosition", -2200, 250).outputs[0]
    corner = g.named("qp_corner", "INT", -2200, 200)
    hi = g.named("qp_id_hi", "INT", -2200, 150)
    lo = g.named("qp_id_lo", "INT", -2200, 100)
    bmin = g.named("qp_bmin", "FLOAT_VECTOR", -2200, 50)
    bsize = g.named("qp_bsize", "FLOAT_VECTOR", -2200, 0)
    slot = g.named("qp_slot", "INT", -2200, -50)

    def at(k, field, dt, y):
        return g.sample_index(mesh, field, g.imath("ADD", idx, k, -1900, y), dt, -1700, y)

    p1, p2, p4 = (at(k, pos, "FLOAT_VECTOR", 700 - 120 * n) for n, k in enumerate((1, 2, 4)))
    c1, c2, c4 = (at(k, corner, "INT", 300 - 120 * n) for n, k in enumerate((1, 2, 4)))
    hi7, lo7 = at(7, hi, "INT", -100), at(7, lo, "INT", -220)
    ok = g.compare("INT", "EQUAL", corner, 0, -1500, 400)
    for n, (a, b) in enumerate(((c1, 1), (c2, 2), (c4, 4), (hi7, hi), (lo7, lo))):
        ok = g.band(ok, g.compare("INT", "EQUAL", a, b, -1500, 300 - 100 * n), -1300, 300 - 100 * n)

    sx, sy, sz = g.separate(bsize, -1500, -400)
    mx, my, mz = g.separate(bmin, -1500, -550)
    ax = [g.vmath("SCALE", g.vmath("SUBTRACT", p, pos, -1300, 700 - 120 * n),
                  g.math("DIVIDE", 1.0, s, -1300, -400 - 60 * n), -1100, 700 - 120 * n)
          for n, (p, s) in enumerate(((p1, sx), (p2, sy), (p4, sz)))]
    off = g.vmath("ADD", g.vmath("SCALE", ax[0], mx, -900, 700), g.vmath("SCALE", ax[1], my, -900, 580), -700, 650)
    off = g.vmath("ADD", off, g.vmath("SCALE", ax[2], mz, -900, 460), -500, 600)
    origin = g.vmath("SUBTRACT", pos, off, -300, 600)
    cm = g.node("FunctionNodeCombineMatrix", -100, 700)
    for col, v in enumerate(ax + [origin]):
        comps = g.separate(v, -300, 450 - 120 * col)
        for row in range(3):
            g.feed(cm.inputs[f"Column {col + 1} Row {row + 1}"], comps[row])
    key_box = g.combine(hi, lo, KEY_Z, -300, -100)

    cap = g.node("GeometryNodeCaptureAttribute", 100, 400, domain="POINT")
    cap.capture_items.new("MATRIX", "Matrix")
    cap.capture_items.new("VECTOR", "Key")
    g.feed(cap.inputs["Geometry"], mesh)
    g.feed(g.sock(cap, "Matrix"), g.sock(cm, "Matrix", True))
    g.feed(g.sock(cap, "Key"), key_box)
    cap_m, cap_k = g.sock(cap, "Matrix", True), g.sock(cap, "Key", True)
    m2p = g.node("GeometryNodeMeshToPoints", 300, 400)
    g.feed(m2p.inputs["Mesh"], g.sock(cap, "Geometry", True))
    g.feed(m2p.inputs["Selection"], ok)
    boxes = m2p.outputs[0]
    keys_n = g.node("GeometryNodeSetPosition", 500, 300)
    g.feed(keys_n.inputs["Geometry"], boxes)
    g.feed(keys_n.inputs["Position"], cap_k)
    keys = keys_n.outputs[0]

    # ---- incoming instances: find the edit with the same id
    iid = g.node("GeometryNodeInputID", 300, -300).outputs[0]
    ikey = g.combine(g.imath("DIVIDE_FLOOR", iid, ID_SPLIT, 500, -250),
                     g.imath("FLOORED_MODULO", iid, ID_SPLIT, 500, -350), KEY_Z, 700, -300)
    sn = g.node("GeometryNodeSampleNearest", 900, -200, domain="POINT")
    g.feed(sn.inputs["Geometry"], keys)
    g.feed(sn.inputs["Sample Position"], ikey)
    near = sn.outputs[0]
    kpos = g.node("GeometryNodeInputPosition", 900, -350).outputs[0]
    found = g.sample_index(keys, kpos, near, "FLOAT_VECTOR", 1100, -200)
    matched = g.compare("FLOAT", "LESS_THAN", g.vmath("DISTANCE", found, ikey, 1300, -200), MATCH_DIST, 1450, -200)
    nslot = g.sample_index(keys, slot, near, "INT", 1100, -350)
    nmat = g.sample_index(keys, cap_m, near, "FLOAT4X4", 1100, -500)
    pal_twin = g.band(matched, g.compare("INT", "GREATER_EQUAL", nslot, 0, 1300, -350), 1450, -350)
    twin_mode = g.band(matched, g.compare("INT", "LESS_THAN", nslot, 0, 1300, -450), 1450, -450)

    dl = g.node("GeometryNodeDeleteGeometry", 1600, -100, domain="INSTANCE")
    g.feed(dl.inputs["Geometry"], inst_in)
    g.feed(dl.inputs["Selection"], pal_twin)
    tw = g.node("GeometryNodeSetInstanceTransform", 1750, -100)
    g.feed(tw.inputs["Instances"], dl.outputs[0])
    g.feed(tw.inputs["Selection"], twin_mode)
    g.feed(tw.inputs["Transform"], nmat)
    twm = g.node("GeometryNodeStoreNamedAttribute", 1900, -100, data_type="BOOLEAN", domain="INSTANCE")
    twm.inputs["Name"].default_value = "qp_edited"
    g.feed(twm.inputs["Geometry"], tw.outputs[0])
    g.feed(twm.inputs["Selection"], twin_mode)
    g.feed(g.sock(twm, "Value"), True)

    # ---- palette rebuild for edits whose asset is an object in the palette
    ci = g.node("GeometryNodeCollectionInfo", 700, 700)
    g.feed(ci.inputs["Collection"], g.sock(gi, "Palette", True))
    ci.inputs["Separate Children"].default_value = True
    ci.inputs["Reset Children"].default_value = True
    iop = g.node("GeometryNodeInstanceOnPoints", 900, 500)
    g.feed(iop.inputs["Points"], boxes)
    g.feed(iop.inputs["Selection"], g.compare("INT", "GREATER_EQUAL", slot, 0, 700, 450))
    g.feed(iop.inputs["Instance"], ci.outputs[0])
    iop.inputs["Pick Instance"].default_value = True
    g.feed(iop.inputs["Instance Index"], slot)
    pt = g.node("GeometryNodeSetInstanceTransform", 1100, 500)
    g.feed(pt.inputs["Instances"], iop.outputs[0])
    g.feed(pt.inputs["Transform"], cap_m)
    ptm = g.node("GeometryNodeStoreNamedAttribute", 1300, 500, data_type="BOOLEAN", domain="INSTANCE")
    ptm.inputs["Name"].default_value = "qp_edited"
    g.feed(ptm.inputs["Geometry"], pt.outputs[0])
    g.feed(g.sock(ptm, "Value"), True)

    join = g.node("GeometryNodeJoinGeometry", 2050, 200)
    g.feed(join.inputs[0], ptm.outputs[0])
    g.feed(join.inputs[0], twm.outputs[0])
    sw = g.node("GeometryNodeSwitch", 2200, 0, input_type="GEOMETRY")
    g.feed(sw.inputs["Switch"], g.sock(gi, "Use Edits", True))
    g.feed(sw.inputs["False"], inst_in)
    g.feed(sw.inputs["True"], join.outputs[0])
    go.location = (2400, 0)
    g.feed(go.inputs[0], sw.outputs[0])
    return ng


# ---------------------------------------------------------------- modifier / companion objects

def set_modifier_input(mod, name, value):
    for item in mod.node_group.interface.items_tree:
        if getattr(item, "in_out", None) == "INPUT" and item.name == name:
            props = getattr(mod, "properties", None)   # 5.2+: modifier inputs live in mod.properties.inputs
            if props is not None and hasattr(props, "inputs"):
                getattr(props.inputs, item.identifier).value = value
            else:
                mod[item.identifier] = value
            mod.id_data.update_tag()   # writing an input from Python does not re-evaluate the object by itself
            return
    raise KeyError(name)


def get_modifier_input(mod, name):
    for item in mod.node_group.interface.items_tree:
        if getattr(item, "in_out", None) == "INPUT" and item.name == name:
            props = getattr(mod, "properties", None)
            if props is not None and hasattr(props, "inputs"):
                return getattr(props.inputs, item.identifier).value
            return mod[item.identifier]
    raise KeyError(name)


def find_modifier(target):
    for m in target.modifiers:
        if m.type == "NODES" and m.node_group and m.node_group.name.startswith(".QP_Instance Edits"):
            return m
    return None


def setup(target):
    """Add (or find) the modifier, the Edits object and the palette for a scatter object. Returns the modifier."""
    mod = find_modifier(target)
    if mod is None:
        mod = target.modifiers.new(MOD_NAME, "NODES")
        mod.node_group = build_node_group()
    idx = list(target.modifiers).index(mod)
    if idx != len(target.modifiers) - 1:   # edits must be last
        target.modifiers.move(idx, len(target.modifiers) - 1)

    edits = get_modifier_input(mod, "Edits Object")
    if edits is None:
        me = bpy.data.meshes.new(f"{target.name} Edits")
        edits = bpy.data.objects.new(f"{target.name} Edits", me)
        for col in target.users_collection:
            col.objects.link(edits)
        # follow the target with a constraint, not a parent: a child of a curve with Path on is moved along the
        # path, and depends on the curve's evaluation -> cycle with the modifier that reads this object
        con = edits.constraints.new("COPY_TRANSFORMS")
        con.target = target
        edits.display_type = "WIRE"
        edits.show_in_front = True
        edits.hide_render = True
        edits["qp_edits_version"] = 1
        set_modifier_input(mod, "Edits Object", edits)

    palette = get_modifier_input(mod, "Palette")
    if palette is None:
        palette = bpy.data.collections.new(f"{target.name} Edits Assets")   # not linked to the scene: hidden
        set_modifier_input(mod, "Palette", palette)
    edits["qp_palette"] = palette
    return mod


# ---------------------------------------------------------------- reading the scatter

def read_instances(obj, depsgraph):
    """Top-level instances of an evaluated object: ids (None if missing), transforms, reference index, references."""
    gs = bpy.types.GeometrySet.from_evaluated_object(obj.evaluated_get(depsgraph))
    pc = gs.instances_pointcloud()
    if pc is None:
        return None
    a = pc.attributes
    return {
        "ids": [d.value for d in a["id"].data] if "id" in a else None,
        "mats": [Matrix(d.value) for d in a["instance_transform"].data],
        "ref_index": [d.value for d in a[".reference_index"].data],
        # references come back as evaluated copies: keep the originals (they can be linked into the palette)
        "refs": [r.original if isinstance(r, bpy.types.ID) else r for r in gs.instance_references()],
    }


def reference_bounds(ref, depsgraph):
    """(bmin, size) of an instance reference in its own space; a 1 m cube when unknown."""
    pts = []
    if isinstance(ref, bpy.types.Object):
        ev = ref.evaluated_get(depsgraph)
        pts = [Vector(c) for c in ev.bound_box] if ev.type in {"MESH", "CURVE", "SURFACE", "FONT", "META", "CURVES", "POINTCLOUD", "VOLUME", "GREASEPENCIL"} else []
    elif isinstance(ref, bpy.types.Collection):
        off = Matrix.Translation(-Vector(ref.instance_offset))
        for ob in ref.all_objects:
            ev = ob.evaluated_get(depsgraph)
            pts += [off @ ev.matrix_world @ Vector(c) for c in ev.bound_box]
    else:
        mesh = getattr(ref, "mesh", None)
        if mesh is not None and len(mesh.vertices):
            pts = [v.co.copy() for v in mesh.vertices]
    if not pts:
        return Vector((-0.5, -0.5, -0.5)), Vector((1.0, 1.0, 1.0))
    lo = Vector(tuple(min(p[i] for p in pts) for i in range(3)))
    hi = Vector(tuple(max(p[i] for p in pts) for i in range(3)))
    size = hi - lo
    big = max(max(size), 1e-3)
    for i in range(3):
        if size[i] < MIN_THICKNESS * big:
            lo[i] -= (MIN_THICKNESS * big - size[i]) / 2
            size[i] = MIN_THICKNESS * big
    return lo, size


# ---------------------------------------------------------------- palette
# A box stores `qp_asset`, a STABLE index into edits["qp_assets"] (a list of {"ob": Object} - ID pointers survive
# renames), and `qp_slot`, the index Pick Instance needs: the asset's place in the palette in ALPHABETICAL name order.
# qp_slot is derived: refresh_slots() recomputes it whenever the boxes are written (renames, new assets).

def palette_of(edits):
    return edits.get("qp_palette")


def asset_index(edits, ref):
    """Stable asset index of an instance reference (linked into the palette); -1 when it is not an object."""
    if not isinstance(ref, bpy.types.Object):
        return -1
    assets = list(edits.get("qp_assets", []))
    for i, entry in enumerate(assets):
        if entry.get("ob") == ref:
            return i
    palette = palette_of(edits)
    if ref.name not in palette.objects:
        palette.objects.link(ref)
    assets.append({"ob": ref})
    edits["qp_assets"] = assets
    return len(assets) - 1


def refresh_slots(edits):
    """Recompute qp_slot from qp_asset with the palette's current alphabetical order. Returns the boxes changed."""
    mesh, palette = edits.data, palette_of(edits)
    if "qp_asset" not in mesh.attributes or palette is None:
        return 0
    order = sorted(o.name for o in palette.objects)
    slots = []
    for entry in edits.get("qp_assets", []):
        ob = entry.get("ob")
        slots.append(order.index(ob.name) if ob is not None and ob.name in order else -1)
    a_asset, a_slot = mesh.attributes["qp_asset"].data, mesh.attributes["qp_slot"].data
    changed = 0
    for d_asset, d_slot in zip(a_asset, a_slot):
        s = slots[d_asset.value] if 0 <= d_asset.value < len(slots) else -1
        if d_slot.value != s:
            d_slot.value = s
            changed += 1
    if changed:
        mesh.update()
    return changed


# ---------------------------------------------------------------- boxes (the Edits mesh)

def box_corners(matrix, bmin, size):
    return [matrix @ (bmin + Vector((size.x * (k & 1), size.y * (k >> 1 & 1), size.z * (k >> 2 & 1)))) for k in range(8)]


def decode_box(corners, bmin, size):
    p0 = corners[0]
    ax = [(corners[k] - p0) / s for k, s in ((1, size.x), (2, size.y), (4, size.z))]
    origin = p0 - (ax[0] * bmin.x + ax[1] * bmin.y + ax[2] * bmin.z)
    m = Matrix.Identity(4)
    for c, v in enumerate(ax + [origin]):
        for r in range(3):
            m[r][c] = v[r]
    return m


def read_boxes(mesh):
    """Boxes stored in an Edits mesh, as dicts (invalid boxes are skipped)."""
    a = mesh.attributes
    if "qp_corner" not in a:
        return []
    get = lambda n: [d.value for d in a[n].data]
    corner, hi, lo, asset = get("qp_corner"), get("qp_id_hi"), get("qp_id_lo"), get("qp_asset")
    bmin = [Vector(d.vector) for d in a["qp_bmin"].data]
    bsize = [Vector(d.vector) for d in a["qp_bsize"].data]
    orig = [Matrix(d.value) for d in a["qp_orig"].data]
    co = [v.co.copy() for v in mesh.vertices]
    out = []
    for i in range(0, len(co) - 7):
        if corner[i] != 0 or [corner[i + k] for k in range(8)] != list(range(8)):
            continue
        if hi[i + 7] != hi[i] or lo[i + 7] != lo[i]:
            continue
        out.append({"id": hi[i] * ID_SPLIT + lo[i], "asset": asset[i], "bmin": bmin[i], "bsize": bsize[i],
                    "orig": orig[i], "corners": co[i:i + 8], "first_vertex": i})
    return out


def write_boxes(edits, boxes):
    """Rewrite the Edits mesh from box dicts (id, asset, bmin, bsize, orig, corners), then refresh the slots."""
    mesh = edits.data
    verts, faces = [], []
    for b in boxes:
        base = len(verts)
        verts += [tuple(c) for c in b["corners"]]
        faces += [tuple(base + k for k in f) for f in BOX_FACES]
    mesh.clear_geometry()
    mesh.from_pydata(verts, [], faces)
    for name, kind in (("qp_corner", "INT"), ("qp_id_hi", "INT"), ("qp_id_lo", "INT"), ("qp_asset", "INT"), ("qp_slot", "INT"),
                       ("qp_bmin", "FLOAT_VECTOR"), ("qp_bsize", "FLOAT_VECTOR"), ("qp_orig", "FLOAT4X4")):
        if name not in mesh.attributes:
            mesh.attributes.new(name, kind, "POINT")
    a = mesh.attributes
    for n, b in enumerate(boxes):
        h, l = split_id(b["id"])
        orig_cols = [list(r) for r in b["orig"].transposed()]   # matrix attributes are WRITTEN column by column
        for k in range(8):
            i = n * 8 + k
            a["qp_corner"].data[i].value = k
            a["qp_id_hi"].data[i].value = h
            a["qp_id_lo"].data[i].value = l
            a["qp_asset"].data[i].value = b["asset"]
            a["qp_bmin"].data[i].vector = b["bmin"]
            a["qp_bsize"].data[i].vector = b["bsize"]
            a["qp_orig"].data[i].value = orig_cols
    mesh.update()
    for d in a["qp_slot"].data:
        d.value = -2   # forces refresh_slots to write every box
    refresh_slots(edits)


def make_box(instance_id, asset, matrix, bmin, size):
    return {"id": instance_id, "asset": asset, "bmin": bmin.copy(), "bsize": size.copy(), "orig": matrix.copy(),
            "corners": box_corners(matrix, bmin, size)}


# Registration (operators and panel arrive in milestone 2)
classes = ()


def register():
    for c in classes:
        bpy.utils.register_class(c)


def unregister():
    for c in reversed(classes):
        bpy.utils.unregister_class(c)
