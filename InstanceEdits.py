# InstanceEdits.py
"""Instance Edits: hand-tweak instances of any geometry-nodes scatter without losing the scatter.

Edits live in a companion mesh ("<target> Edits"): one box per edited instance, the size of the asset's bounding
box, edited in Edit Mode. A geometry-nodes modifier placed last in the target's stack hides each edited instance's
procedural twin (matched by the instance `id`) and rebuilds it from an asset palette at the box's transform.
Plan: tasks/instance_edits_plan.md (local).
"""
import sys

import bpy
from mathutils import Matrix, Vector

GROUP_NAME = ".QP_Instance Edits V01"
GROUP_VERSION = 4   # 2: Follow Surface; 3: follow the procedural instance the scatter makes now; 4: rebuilt edits keep their id
RAY_LENGTH = 1000.0
MOD_NAME = "QP Instance Edits"
ID_SPLIT = 65536          # id -> (floor(id / 65536), id mod 65536): both exact in a float, a 32-bit id is not
KEY_Z = 1.0               # keys sit at z = 1 so an empty lookup (0, 0, 0) never matches
MATCH_DIST = 0.25
MIN_THICKNESS = 0.05      # thin box axes are padded to this fraction of the largest axis

# box corner k sits at bmin + size * (k & 1, k >> 1 & 1, k >> 2 & 1)
# boxes are EDGES only: a mesh without faces never renders (Cycles' Rendered viewport ignores hide_render)
BOX_EDGES = ((0, 1), (2, 3), (4, 5), (6, 7), (0, 2), (1, 3), (4, 6), (5, 7), (0, 4), (1, 5), (2, 6), (3, 7))

module_enabled = True
_is_registered = False
_keymaps = []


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
        elif b is not None:
            self.feed(n.inputs[1], b)
        return self.sock(n, "Value" if op in {"DISTANCE", "DOT_PRODUCT"} else "Vector", True)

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


def _follow_surface(g, gi, inst_in, boxes, edit_m, box_key):
    """Snap each edit onto the surface: cast along the surface normal at its procedural instance's place, from the
    edited position, both ways, nearest hit wins. The procedural instance is the one the scatter makes NOW with the
    same id (the recorded original only when the id is gone), so the edit keeps the offset from the surface the
    scatter gives today. Align to Surface turns the edit by what turned its procedural instance since the edit was
    made (e.g. the scatter now aligns to the terrain), then by the change of surface normal between the procedural
    place and the new one. The user's own rotation and the scatter's jitter are kept."""
    X, Y = -1000, 1400
    so = g.node("GeometryNodeObjectInfo", X, Y, transform_space="RELATIVE")
    g.feed(so.inputs["Object"], g.sock(gi, "Surface Object", True))
    sc = g.node("GeometryNodeCollectionInfo", X, Y - 200, transform_space="RELATIVE")
    g.feed(sc.inputs["Collection"], g.sock(gi, "Surface Collection", True))
    own = g.node("GeometryNodeSeparateComponents", X, Y - 400)
    g.feed(own.inputs[0], inst_in)
    ownsw = g.node("GeometryNodeSwitch", X + 200, Y - 400, input_type="GEOMETRY")
    g.feed(ownsw.inputs["Switch"], g.sock(gi, "Surface Input Mesh", True))
    g.feed(ownsw.inputs["True"], g.sock(own, "Mesh", True))
    sj = g.node("GeometryNodeJoinGeometry", X + 400, Y - 100)
    for s in (g.sock(so, "Geometry", True), sc.outputs[0], ownsw.outputs[0]):
        g.feed(sj.inputs[0], s)
    rz = g.node("GeometryNodeRealizeInstances", X + 600, Y - 100)
    g.feed(rz.inputs[0], sj.outputs[0])
    surf = rz.outputs[0]
    nrm = g.node("GeometryNodeInputNormal", X + 600, Y - 300).outputs[0]

    orig = g.named("qp_orig", "FLOAT4X4", X, Y - 600)
    # the procedural instance with the same id, as the scatter makes it now
    ci = g.node("GeometryNodeCaptureAttribute", X - 800, Y - 1200, domain="INSTANCE")
    ci.capture_items.new("MATRIX", "Current")
    g.feed(ci.inputs["Geometry"], inst_in)
    g.feed(g.sock(ci, "Current"), g.node("GeometryNodeInstanceTransform", X - 1000, Y - 1300).outputs[0])
    iid = g.node("GeometryNodeInputID", X - 1000, Y - 1400).outputs[0]
    ikey = g.combine(g.imath("DIVIDE_FLOOR", iid, ID_SPLIT, X - 900, Y - 1400),
                     g.imath("FLOORED_MODULO", iid, ID_SPLIT, X - 900, Y - 1500), KEY_Z, X - 700, Y - 1450)
    i2p = g.node("GeometryNodeInstancesToPoints", X - 600, Y - 1200)
    g.feed(i2p.inputs["Instances"], ci.outputs[0])
    g.feed(i2p.inputs["Position"], ikey)
    ipts = i2p.outputs[0]
    sn = g.node("GeometryNodeSampleNearest", X - 400, Y - 1200, domain="POINT")
    g.feed(sn.inputs["Geometry"], ipts)
    g.feed(sn.inputs["Sample Position"], box_key)
    kp = g.sample_index(ipts, g.node("GeometryNodeInputPosition", X - 400, Y - 1350).outputs[0], sn.outputs[0],
                        "FLOAT_VECTOR", X - 200, Y - 1250)
    alive = g.compare("FLOAT", "LESS_THAN", g.vmath("DISTANCE", kp, box_key, X, Y - 1250), MATCH_DIST, X + 100, Y - 1250)
    cur = g.sample_index(ipts, g.sock(ci, "Current", True), sn.outputs[0], "FLOAT4X4", X - 200, Y - 1400)
    bsw = g.node("GeometryNodeSwitch", X + 100, Y - 1100, input_type="MATRIX")
    g.feed(bsw.inputs["Switch"], alive)
    g.feed(bsw.inputs["False"], orig)
    g.feed(bsw.inputs["True"], cur)
    st0 = g.node("FunctionNodeSeparateTransform", X + 200, Y - 600)
    g.feed(st0.inputs[0], bsw.outputs[0])
    o_t = g.sock(st0, "Translation", True)
    sto = g.node("FunctionNodeSeparateTransform", X + 200, Y - 1000)
    g.feed(sto.inputs[0], orig)
    inv = g.node("FunctionNodeInvertRotation", X + 400, Y - 1000)
    g.feed(inv.inputs[0], g.sock(sto, "Rotation", True))
    since = g.node("FunctionNodeRotateRotation", X + 600, Y - 1000, rotation_space="GLOBAL")   # current * orig^-1
    g.feed(since.inputs["Rotation"], inv.outputs[0])
    g.feed(since.inputs["Rotate By"], g.sock(st0, "Rotation", True))
    ste = g.node("FunctionNodeSeparateTransform", X + 200, Y - 800)
    g.feed(ste.inputs[0], edit_m)
    e_t = g.sock(ste, "Translation", True)

    gp = g.node("GeometryNodeProximity", X + 800, Y - 500, target_element="FACES")
    g.feed(gp.inputs[0], surf)
    g.feed(g.sock(gp, "Sample Position"), o_t)
    p0 = g.sock(gp, "Position", True)
    sns = g.node("GeometryNodeSampleNearestSurface", X + 800, Y - 700, data_type="FLOAT_VECTOR")
    g.feed(sns.inputs[0], surf)
    g.feed(g.sock(sns, "Value"), nrm)
    g.feed(g.sock(sns, "Sample Position"), o_t)
    n0 = g.vmath("NORMALIZE", g.sock(sns, "Value", True), None, X + 1000, Y - 700)

    def cast(direction, y):
        rc = g.node("GeometryNodeRaycast", X + 1200, y, data_type="FLOAT_VECTOR")
        if hasattr(rc, "mapping"):   # 4.5; 5.2 has an Interpolation menu socket, already "Interpolated"
            rc.mapping = "INTERPOLATED"
        g.feed(rc.inputs["Target Geometry"], surf)
        g.feed(g.sock(rc, "Attribute"), nrm)
        g.feed(rc.inputs["Source Position"], e_t)
        g.feed(rc.inputs["Ray Direction"], direction)
        g.feed(rc.inputs["Ray Length"], RAY_LENGTH)
        return (g.sock(rc, "Is Hit", True), g.sock(rc, "Hit Position", True),
                g.sock(rc, "Hit Distance", True), g.sock(rc, "Attribute", True))
    dh, dp, dd, dn = cast(g.vmath("SCALE", n0, -1.0, X + 1000, Y - 900), Y - 500)
    uh, up, ud, un = cast(n0, Y - 800)
    use_up = g.band(uh, g.band(g.band(dh, None, X + 1400, Y - 1000, "NOT"),
                               g.compare("FLOAT", "LESS_THAN", ud, dd, X + 1400, Y - 1100), X + 1500, Y - 1000, "OR"),
                    X + 1600, Y - 1000)
    hit = g.band(dh, uh, X + 1600, Y - 1100, "OR")

    def pick(a, b, y):
        s = g.node("GeometryNodeSwitch", X + 1800, y, input_type="VECTOR")
        g.feed(s.inputs["Switch"], use_up)
        g.feed(s.inputs["False"], a)
        g.feed(s.inputs["True"], b)
        return s.outputs[0]
    h_p = pick(dp, up, Y - 500)
    n1 = g.vmath("NORMALIZE", pick(dn, un, Y - 700), None, X + 2000, Y - 700)

    # rotation taking n0 to n1 (axis-angle; identity when the normals agree), after the procedural instance's own turn
    dot = g.vmath("DOT_PRODUCT", n0, n1, X + 2200, Y - 600)
    ang = g.math("ARCCOSINE", g.math("MINIMUM", g.math("MAXIMUM", dot, -1.0, X + 2300, Y - 600), 1.0, X + 2400, Y - 600),
                 0.0, X + 2500, Y - 600)
    aa = g.node("FunctionNodeAxisAngleToRotation", X + 2800, Y - 700)
    g.feed(aa.inputs["Axis"], g.vmath("NORMALIZE", g.vmath("CROSS_PRODUCT", n0, n1, X + 2200, Y - 800), None,
                                      X + 2400, Y - 800))
    g.feed(aa.inputs["Angle"], ang)
    both = g.node("FunctionNodeRotateRotation", X + 3000, Y - 800, rotation_space="GLOBAL")
    g.feed(both.inputs["Rotation"], since.outputs[0])
    g.feed(both.inputs["Rotate By"], aa.outputs[0])
    asw = g.node("GeometryNodeSwitch", X + 3100, Y - 800, input_type="ROTATION")   # Align off: no turn at all
    g.feed(asw.inputs["Switch"], g.sock(gi, "Align to Surface", True))
    g.feed(asw.inputs["True"], both.outputs[0])
    R = asw.outputs[0]

    def rot(v, y):
        n = g.node("FunctionNodeRotateVector", X + 3000, y)
        g.feed(n.inputs["Vector"], v)
        g.feed(n.inputs["Rotation"], R)
        return n.outputs[0]
    # new = Translate(target - R e_t) @ R @ edit: the edit turns by R about its own origin, which lands on target
    target = g.vmath("ADD", h_p, rot(g.vmath("SUBTRACT", o_t, p0, X + 2800, Y - 400), Y - 400), X + 3200, Y - 400)
    ct = g.node("FunctionNodeCombineTransform", X + 3400, Y - 500)
    g.feed(ct.inputs["Translation"], g.vmath("SUBTRACT", target, rot(e_t, Y - 600), X + 3300, Y - 500))
    g.feed(ct.inputs["Rotation"], R)
    mm = g.node("FunctionNodeMatrixMultiply", X + 3600, Y - 500)
    g.feed(mm.inputs[0], ct.outputs[0])
    g.feed(mm.inputs[1], edit_m)
    on = g.band(g.sock(gi, "Follow Surface", True), hit, X + 3600, Y - 300)
    ms = g.node("GeometryNodeSwitch", X + 3800, Y - 400, input_type="MATRIX")
    g.feed(ms.inputs["Switch"], on)
    g.feed(ms.inputs["False"], edit_m)
    g.feed(ms.inputs["True"], mm.outputs[0])
    cap = g.node("GeometryNodeCaptureAttribute", X + 4000, Y - 400, domain="POINT")
    cap.capture_items.new("MATRIX", "Snapped")
    g.feed(cap.inputs["Geometry"], boxes)
    g.feed(g.sock(cap, "Snapped"), ms.outputs[0])
    return cap.outputs[0], g.sock(cap, "Snapped", True)


def upgrade_node_group():
    """Swap an outdated Instance Edits group for the current one. Sockets are only ever appended, so the
    modifiers keep their values. Returns True if something was upgraded."""
    old = [ng for ng in bpy.data.node_groups if ng.name.startswith(GROUP_NAME) and ng.library is None
           and ng.get("qp_version", 0) < GROUP_VERSION]
    if not old:
        return False
    new = build_node_group()
    for ng in old:
        if ng != new:
            ng.user_remap(new)
            bpy.data.node_groups.remove(ng)
    for ob in bpy.data.objects:
        mod = find_modifier(ob) if ob.type in {"MESH", "CURVE", "POINTCLOUD", "CURVES"} else None
        if mod is not None:
            ob.update_tag()
    return True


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
    it.new_socket("Follow Surface", in_out="INPUT", socket_type="NodeSocketBool")
    it.new_socket("Surface Object", in_out="INPUT", socket_type="NodeSocketObject")
    it.new_socket("Surface Collection", in_out="INPUT", socket_type="NodeSocketCollection")
    it.new_socket("Surface Input Mesh", in_out="INPUT", socket_type="NodeSocketBool")
    al = it.new_socket("Align to Surface", in_out="INPUT", socket_type="NodeSocketBool")
    al.default_value = True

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
    boxes, cap_m = _follow_surface(g, gi, inst_in, boxes, cap_m, cap_k)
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
    pid = g.node("GeometryNodeStoreNamedAttribute", 1450, 500, data_type="INT", domain="INSTANCE")
    pid.inputs["Name"].default_value = "id"   # rebuilt edits keep their instance's id (overlay, picking, later nodes)
    g.feed(pid.inputs["Geometry"], ptm.outputs[0])
    g.feed(g.sock(pid, "Value"), g.imath("ADD", g.imath("MULTIPLY", hi, ID_SPLIT, 1300, 350), lo, 1450, 350))

    join = g.node("GeometryNodeJoinGeometry", 2050, 200)
    g.feed(join.inputs[0], pid.outputs[0])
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


def _in_scene(collection, scene):
    return collection == scene.collection or collection in scene.collection.children_recursive


def ensure_linked(edits, target, context):
    """Put the Edits object back in the scene when it was deleted (the modifier keeps it alive in no collection,
    where nothing can select it). Linked next to the target, or in the scene collection. Returns True if re-linked."""
    view_layer, scene = context.view_layer, context.scene
    if edits.name in view_layer.objects:
        return False
    for col in target.users_collection:
        if _in_scene(col, scene) and col not in edits.users_collection:
            col.objects.link(edits)
            if edits.name in view_layer.objects:
                return True
    if scene.collection not in edits.users_collection:
        scene.collection.objects.link(edits)
    return True


def detect_surface(target, mod):
    """Fill the surface inputs from what the scatter snaps to: DrawScatter / DrawArray 'Snap on Surfaces' (its
    Surfaces collection and object), or a mesh target whose scatter output keeps its own mesh (Scatter on Surface).
    Turns Follow Surface on when a surface was found. Returns True if found."""
    found = False
    for m in target.modifiers:
        if m == mod or m.type != "NODES" or m.node_group is None:
            continue
        # names differ and carry stray spaces / casing: DrawScatter "Snap on Surfaces " / "Surfaces" / "Surfaces object",
        # DrawArray "Snap to Surface" / "Surfaces Collection" / "Surface Object": match loosely
        names = {it.name.strip().lower(): it.name for it in m.node_group.interface.items_tree
                 if getattr(it, "in_out", None) == "INPUT"}
        first = lambda *keys: next((names[k] for k in keys if k in names), None)
        snap = first("snap on surfaces", "snap to surface")
        coll_name = first("surfaces", "surfaces collection")
        if snap and coll_name and get_modifier_input(m, snap):
            coll = get_modifier_input(m, coll_name)
            obj_name = first("surfaces object", "surface object")
            obj = get_modifier_input(m, obj_name) if obj_name else None
            if coll is not None:
                set_modifier_input(mod, "Surface Collection", coll)
            if isinstance(obj, bpy.types.Object):
                set_modifier_input(mod, "Surface Object", obj)
            found = found or coll is not None or obj is not None
    if not found and target.type == "MESH":
        dg = bpy.context.evaluated_depsgraph_get()
        gs = bpy.types.GeometrySet.from_evaluated_object(target.evaluated_get(dg))
        if gs.mesh is not None and len(gs.mesh.polygons):
            set_modifier_input(mod, "Surface Input Mesh", True)
            found = True
    if found:
        set_modifier_input(mod, "Follow Surface", True)
    return found


def setup(target):
    """Add (or find) the modifier, the Edits object and the palette for a scatter object. Returns the modifier."""
    upgrade_node_group()
    mod = find_modifier(target)
    if mod is None:
        mod = target.modifiers.new(MOD_NAME, "NODES")
        mod.node_group = build_node_group()
        detect_surface(target, mod)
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
    if target.name in bpy.context.view_layer.objects:
        ensure_linked(edits, target, bpy.context)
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


def slot_signature(edits):
    """Changes whenever a palette or asset name changes (then qp_slot must be recomputed)."""
    palette = palette_of(edits)
    names = sorted(o.name for o in palette.objects) if palette else []
    assets = [getattr(e.get("ob"), "name", "") for e in edits.get("qp_assets", [])]
    return "|".join(names) + "#" + "|".join(assets)


def refresh_slots(edits):
    """Recompute qp_slot from qp_asset with the palette's current alphabetical order. Returns the boxes changed."""
    mesh, palette = edits.data, palette_of(edits)
    edits["qp_slot_sig"] = slot_signature(edits)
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
    verts, edges = [], []
    for b in boxes:
        base = len(verts)
        verts += [tuple(c) for c in b["corners"]]
        edges += [(base + i, base + j) for i, j in BOX_EDGES]
    mesh.clear_geometry()
    mesh.from_pydata(verts, edges, [])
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




# ---------------------------------------------------------------- edit session logic (no UI: testable headless)

UNTOUCHED_REL = 2e-6   # corners within float32 rounding of their creation place = untouched


def is_edits_object(ob):
    return ob is not None and ob.type == "MESH" and "qp_edits_version" in ob.keys()


def target_of(edits):
    for con in edits.constraints:
        if con.type == "COPY_TRANSFORMS" and con.target is not None:
            return con.target
    return None


def resolve_target(ob):
    """The scatter object for ob: ob itself, or the target of an Edits object."""
    if is_edits_object(ob):
        return target_of(ob)
    return ob


def procedural_instances(target, context):
    """Instances as the scatter makes them (edits switched off while reading)."""
    mod = find_modifier(target)
    use = get_modifier_input(mod, "Use Edits") if mod else None
    if use:
        set_modifier_input(mod, "Use Edits", False)
    context.view_layer.update()
    data = read_instances(target, context.evaluated_depsgraph_get())
    if use:
        set_modifier_input(mod, "Use Edits", True)
        context.view_layer.update()
    return data


def add_edits(target, data, indices, depsgraph):
    """Add a box for each picked instance index not already edited. Returns (edits object, new box count)."""
    mod = setup(target)
    edits = get_modifier_input(mod, "Edits Object")
    boxes = read_boxes(edits.data)
    have = {b["id"] for b in boxes}
    bounds = {}
    new = []
    for i in indices:
        iid = data["ids"][i]
        if iid in have:
            continue
        have.add(iid)
        k = data["ref_index"][i]
        ref = data["refs"][k] if 0 <= k < len(data["refs"]) else None
        if k not in bounds:
            bounds[k] = reference_bounds(ref, depsgraph)
        new.append(make_box(iid, asset_index(edits, ref), data["mats"][i], *bounds[k]))
    if new:
        write_boxes(edits, boxes + new)
        mesh = edits.data   # select only the new boxes, ready for G / R / S
        first = len(boxes) * 8
        for v in mesh.vertices:
            v.select = v.index >= first
        for e in mesh.edges:
            e.select = all(mesh.vertices[i].select for i in e.vertices)
        for f in mesh.polygons:
            f.select = all(mesh.vertices[i].select for i in f.vertices)
    set_modifier_input(mod, "Use Edits", True)
    return edits, len(new)


def finish_edits(edits):
    """Keep only real edits: drop untouched boxes, duplicated ids (first kept) and broken boxes. Returns counts."""
    mesh = edits.data
    total_verts = len(mesh.vertices)
    boxes = read_boxes(mesh)
    kept, seen, untouched, dupes = [], set(), 0, 0
    for b in boxes:
        if b["id"] in seen:
            dupes += 1
            continue
        seen.add(b["id"])
        ref = box_corners(b["orig"], b["bmin"], b["bsize"])
        if all((c - r).length <= UNTOUCHED_REL * (1.0 + r.length) for c, r in zip(b["corners"], ref)):
            untouched += 1
            continue
        kept.append(b)
    broken = (total_verts - 8 * len(boxes)) // 8 if total_verts > 8 * len(boxes) else 0
    write_boxes(edits, kept)
    return {"kept": len(kept), "untouched": untouched, "duplicates": dupes, "broken": broken,
            "stray_vertices": total_verts - 8 * len(boxes)}


MOVED_FRACTION = 0.5   # a twin farther (sideways) than half its asset's diagonal from where the edit found it is another instance


def _asset_of(edits, box):
    assets = edits.get("qp_assets", [])
    return assets[box["asset"]].get("ob") if 0 <= box["asset"] < len(assets) else None


def _diagonal(box):
    return (box["orig"].to_3x3() @ box["bsize"]).length


def classify_edits(edits, data):
    """Per box: 'ok', 'orphan' (its id is no longer produced), 'moved' (the id now belongs to an instance elsewhere)
    or 'asset' (same place, but the scatter now puts another asset there, e.g. its collection was changed)."""
    by_id = {iid: k for k, iid in enumerate(data["ids"])}
    out = []
    for b in read_boxes(edits.data):
        k = by_id.get(b["id"])
        if k is None:
            out.append("orphan")
            continue
        ri = data["ref_index"][k]
        ref = data["refs"][ri] if 0 <= ri < len(data["refs"]) else None
        asset = _asset_of(edits, b)
        # sideways only (the scatter object's XY): an instance that only moved up / down (snapping to a terrain,
        # a surface offset) is still the same instance; a re-hashed id lands somewhere else
        moved = (data["mats"][k].translation - b["orig"].translation).xy.length
        if moved > MOVED_FRACTION * _diagonal(b):
            out.append("moved")
        elif asset is not None and ref != asset:
            out.append("asset")
        else:
            out.append("ok")
    return out


def edit_status(target, context, data=None):
    """Count orphans and moved twins; stored on the Edits object for the panel."""
    mod = find_modifier(target)
    edits = get_modifier_input(mod, "Edits Object") if mod else None
    if edits is None:
        return None
    data = data or procedural_instances(target, context)
    kinds = classify_edits(edits, data) if data and data["ids"] is not None else []
    status = {"edits": len(kinds), "orphans": kinds.count("orphan"), "moved": kinds.count("moved"),
              "assets": kinds.count("asset")}
    edits["qp_status"] = status
    return status


def resync_edits(target, context, reach=1.0):
    """Edits whose place now holds another asset take the scatter's new asset. Orphan / moved edits are re-attached to
    the nearest free procedural instance of the same asset, within reach x the asset's diagonal of where the edit's
    instance was. Edits keep their transform. Returns (re-attached or updated, left)."""
    import numpy as np
    mod = find_modifier(target)
    edits = get_modifier_input(mod, "Edits Object")
    data = procedural_instances(target, context)
    boxes = read_boxes(edits.data)
    kinds = classify_edits(edits, data)
    adopted = 0
    by_id = {iid: k for k, iid in enumerate(data["ids"])}
    dg = context.evaluated_depsgraph_get()
    origins = np.array([tuple(m.translation) for m in data["mats"]], dtype=np.float64).reshape(-1, 3)

    def same_instance(b):
        """The id's instance moved but is still the closest instance (sideways) to where the edit's instance was:
        the same instance. A re-hashed id (5.2 Scatter on Surface Seed) lands far."""
        k = by_id.get(b["id"])
        if k is None or not len(origins):
            return False
        d = ((origins[:, :2] - np.array(tuple(b["orig"].translation.xy))) ** 2).sum(1)
        return int(np.argmin(d)) == k or d[k] <= d.min() + 1e-12

    for n, kind in enumerate(kinds):   # same instance, new place and / or asset: adopt it, keep the edited transform
        if not (kind == "asset" or (kind == "moved" and same_instance(boxes[n]))):
            continue
        b, k = boxes[n], by_id[boxes[n]["id"]]
        ri = data["ref_index"][k]
        ref = data["refs"][ri] if 0 <= ri < len(data["refs"]) else None
        edited = decode_box(b["corners"], b["bmin"], b["bsize"])
        nb = make_box(b["id"], asset_index(edits, ref), edited, *reference_bounds(ref, dg))
        nb["orig"] = data["mats"][k].copy()
        boxes[n] = nb
        kinds[n] = "ok"
        adopted += 1
    todo = [n for n, kind in enumerate(kinds) if kind != "ok"]
    if not todo:
        if adopted:
            write_boxes(edits, boxes)
        edit_status(target, context, data)
        return adopted, 0
    claimed = {boxes[n]["id"] for n, kind in enumerate(kinds) if kind == "ok"}
    refs = [data["refs"][ri] if 0 <= ri < len(data["refs"]) else None for ri in data["ref_index"]]
    pairs = []   # (distance, box n, instance k) for every candidate within reach
    for n in todo:
        b = boxes[n]
        asset = _asset_of(edits, b)
        d = np.sqrt(((origins - np.array(tuple(b["orig"].translation))) ** 2).sum(1))
        limit = reach * _diagonal(b)
        for k in np.nonzero(d <= limit)[0]:
            if data["ids"][k] in claimed or (asset is not None and refs[k] != asset):
                continue
            pairs.append((float(d[k]), n, int(k)))
    pairs.sort()
    done_boxes = set()
    for _d, n, k in pairs:   # greedy: closest pairs first, one instance per edit
        iid = data["ids"][k]
        if n in done_boxes or iid in claimed:
            continue
        boxes[n]["id"] = iid
        boxes[n]["orig"] = data["mats"][k].copy()
        claimed.add(iid)
        done_boxes.add(n)
    if done_boxes or adopted:
        write_boxes(edits, boxes)
    edit_status(target, context, data)
    return len(done_boxes) + adopted, len(todo) - len(done_boxes)


def enter_box_edit(context, edits):
    """Make the Edits object active in Edit Mode (the user's pivot setting is left alone)."""
    if context.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
    target = target_of(edits)
    if target is not None:
        ensure_linked(edits, target, context)
    edits.hide_viewport = False
    edits.hide_set(False)
    for ob in context.selected_objects:
        ob.select_set(False)
    context.view_layer.objects.active = edits
    edits.select_set(True)
    bpy.ops.object.mode_set(mode="EDIT")
    sync_box_visibility(edits)


def leave_box_edit(context, edits):
    restore_orientation(context, edits)
    if context.mode == "EDIT_MESH" and context.active_object == edits:
        unhide_boxes(edits)
    if context.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")


# ---------------------------------------------------------------- picking (screen space)

def _project(context, points):
    """World points (N, 3) -> region pixels (N, 2) and a visible mask."""
    import numpy as np
    region, rv3d = context.region, context.region_data
    pm = np.array(rv3d.perspective_matrix, dtype=np.float64)
    hom = np.c_[points, np.ones(len(points))] @ pm.T
    w = hom[:, 3]
    vis = w > 1e-6
    w = np.where(vis, w, 1.0)
    xy = np.c_[(hom[:, 0] / w * 0.5 + 0.5) * region.width, (hom[:, 1] / w * 0.5 + 0.5) * region.height]
    vis &= (np.abs(hom[:, 2] / w) <= 1.0)
    return xy, vis


class _PickData:
    """Pickable instances of a target: world bbox centres and world bbox corners, edited ones excluded."""

    def __init__(self, context, target):
        import numpy as np
        self.target = target
        self.data = procedural_instances(target, context)
        self.ok = bool(self.data and self.data["ids"] is not None)
        if not self.ok:
            return
        dg = context.evaluated_depsgraph_get()
        mod = find_modifier(target)
        edits = get_modifier_input(mod, "Edits Object") if mod else None
        done = {b["id"] for b in read_boxes(edits.data)} if edits else set()
        bounds = {}
        W = target.matrix_world
        self.index, self.centres, self.boxes = [], [], []
        for i, (iid, m, k) in enumerate(zip(self.data["ids"], self.data["mats"], self.data["ref_index"])):
            if iid in done:
                continue
            if k not in bounds:
                refs = self.data["refs"]
                bounds[k] = reference_bounds(refs[k] if 0 <= k < len(refs) else None, dg)
            bmin, size = bounds[k]
            wm = W @ m
            self.index.append(i)
            self.centres.append(tuple(wm @ (bmin + size / 2)))
            self.boxes.append(box_corners(wm, bmin, size))
        self.centres = np.array(self.centres, dtype=np.float64).reshape(-1, 3)

    def in_rect(self, context, x0, y0, x1, y1):
        xy, vis = _project(context, self.centres)
        lo_x, hi_x, lo_y, hi_y = min(x0, x1), max(x0, x1), min(y0, y1), max(y0, y1)
        m = vis & (xy[:, 0] >= lo_x) & (xy[:, 0] <= hi_x) & (xy[:, 1] >= lo_y) & (xy[:, 1] <= hi_y)
        return {self.index[j] for j in m.nonzero()[0]}

    def at_mouse(self, context, x, y, radius=30.0):
        """Instance under the mouse: the ray's hit if it is one of ours, else the nearest centre within radius px."""
        import numpy as np
        from bpy_extras import view3d_utils
        region, rv3d = context.region, context.region_data
        o = view3d_utils.region_2d_to_origin_3d(region, rv3d, (x, y))
        d = view3d_utils.region_2d_to_vector_3d(region, rv3d, (x, y))
        hit, _loc, _n, _f, _ob, mat = context.scene.ray_cast(context.evaluated_depsgraph_get(), o, d)
        if hit and len(self.index):
            W = self.target.matrix_world
            t = np.array(mat.translation)
            origins = np.array([tuple((W @ self.data["mats"][i]).translation) for i in self.index])
            j = int(np.argmin(((origins - t) ** 2).sum(1)))
            if ((origins[j] - t) ** 2).sum() < 1e-6:
                return self.index[j]
        if not len(self.index):
            return None
        xy, vis = _project(context, self.centres)
        dist = ((xy - (x, y)) ** 2).sum(1)
        dist[~vis] = np.inf
        j = int(np.argmin(dist))
        return self.index[j] if dist[j] <= radius * radius else None


# ---------------------------------------------------------------- shape overlay
# Edited instances are drawn as a tinted copy of their real asset, where the scatter really puts them (Follow Surface
# included). Pure viewport drawing: nothing renders, nothing is added to the scene. Kept light by a TOTAL triangle
# budget shared by all drawn instances; assets above their share are simplified (vertex clustering).

OVERLAY_COLOR = (0.45, 0.75, 1.0)       # light blue
OVERLAY_SELECTED = (0.4, 1.0, 0.88)     # selected (Edit Mode): the same blue shifted to teal, a bit brighter
OVERLAY_LIGHT = (0.3, 0.4, 0.866)
OVERLAY_MIN_TRIS = 64   # a shape simplified below this no longer reads as itself: draw its bounds instead
_ov = {"handle": None, "targets": {}, "meshes": {}, "simple": {}}


def _mesh_arrays(me, mw):
    import numpy as np
    co = np.zeros(len(me.vertices) * 3, np.float32)
    me.vertices.foreach_get("co", co)
    co = co.reshape(-1, 3)
    if mw is not None:
        m = np.array(mw, np.float32)
        co = co @ m[:3, :3].T + m[:3, 3]
    lt = me.loop_triangles
    tris = np.zeros(len(lt) * 3, np.int32)
    lt.foreach_get("vertices", tris)
    return co, tris.reshape(-1, 3)


def _shape_key(target, k, ref, depsgraph):
    """Key of the overlay shape for an instance reference, extracting its triangles the first time."""
    import numpy as np
    meshes = _ov["meshes"]
    parts = []
    if isinstance(ref, bpy.types.Object):
        key = ("OB", ref.original.name_full)
        if key not in meshes:
            parts = [(ref.evaluated_get(depsgraph), None)]
    elif isinstance(ref, bpy.types.Collection):
        key = ("CO", ref.original.name_full)
        if key not in meshes:
            off = Matrix.Translation(-Vector(ref.instance_offset))
            for ob in ref.original.all_objects:
                ev = ob.evaluated_get(depsgraph)
                parts.append((ev, off @ ev.matrix_world))
    elif ref is not None and getattr(ref, "mesh", None) is not None:
        co, tris = _mesh_arrays(ref.mesh, None)   # a geometry (DrawArray): key on its content
        key = ("GS", hash(co.tobytes()), len(tris))
        if key not in meshes:
            meshes[key] = {"co": co, "tris": tris} if len(tris) else None
        return key
    else:
        return None
    if key in meshes:
        return key
    cos, triss, n = [], [], 0
    for ob, mw in parts:
        if ob.type not in {"MESH", "CURVE", "SURFACE", "FONT", "META"}:
            continue
        try:
            me = ob.to_mesh()
        except RuntimeError:
            continue
        if me is not None:
            co, tris = _mesh_arrays(me, mw)
            cos.append(co)
            triss.append(tris + n)
            n += len(co)
        ob.to_mesh_clear()
    meshes[key] = {"co": np.concatenate(cos), "tris": np.concatenate(triss)} if n and sum(map(len, triss)) else None
    return key


def _simplify(co, tris, max_tris):
    """Vertex clustering: merge vertices on a grid until at most max_tris triangles remain."""
    import numpy as np
    if len(tris) <= max_tris:
        return co, tris
    lo = co.min(0)
    ext = np.maximum(co.max(0) - lo, 1e-9)
    r = max(2, int((max_tris / 2) ** 0.5))
    while True:
        c = np.minimum(((co - lo) / ext * r).astype(np.int64), r - 1)
        _u, inv = np.unique((c[:, 0] * r + c[:, 1]) * r + c[:, 2], return_inverse=True)
        inv = inv.ravel()
        cnt = np.bincount(inv).astype(np.float64)
        nco = np.stack([np.bincount(inv, co[:, i]) for i in range(3)], 1) / cnt[:, None]
        t = inv[tris]
        t = t[(t[:, 0] != t[:, 1]) & (t[:, 1] != t[:, 2]) & (t[:, 0] != t[:, 2])]
        _s, first = np.unique(np.sort(t, 1), axis=0, return_index=True)
        t = t[np.sort(first)]
        if len(t) <= max_tris or r <= 2:
            return nco.astype(np.float32), t.astype(np.int32)
        r = max(2, int(r * 0.75))


def read_edited(target, depsgraph):
    """Edited instances in the target's output: ids, matrices (target space, (n, 4, 4)), reference index, shape keys."""
    import numpy as np
    out = {"ids": np.zeros(0, np.int64), "mats": np.zeros((0, 4, 4), np.float32), "ref": np.zeros(0, np.int32), "keys": {}}
    gs = bpy.types.GeometrySet.from_evaluated_object(target.evaluated_get(depsgraph))
    pc = gs.instances_pointcloud()
    if pc is None or "qp_edited" not in pc.attributes:
        return out
    a = pc.attributes
    n = len(pc.points)
    ed = np.zeros(n, bool)
    a["qp_edited"].data.foreach_get("value", ed)
    sel = ed.nonzero()[0]
    m = np.zeros(n * 16, np.float32)
    a["instance_transform"].data.foreach_get("value", m)   # column by column
    ids = np.zeros(n, np.int32)
    if "id" in a:
        a["id"].data.foreach_get("value", ids)
    ri = np.zeros(n, np.int32)
    a[".reference_index"].data.foreach_get("value", ri)
    refs = gs.instance_references()
    out.update(ids=ids[sel].astype(np.int64), mats=m.reshape(n, 4, 4).transpose(0, 2, 1)[sel], ref=ri[sel])
    for k in np.unique(out["ref"]).tolist():
        out["keys"][k] = _shape_key(target, k, refs[k] if 0 <= k < len(refs) else None, depsgraph)
    return out


def _overlay_refresh(scene, depsgraph, force=False):
    if getattr(scene, "qp_ie_overlay", "OFF") == "OFF" and not force:
        return
    changed = {u.id.original.name_full for u in depsgraph.updates
               if isinstance(u.id, bpy.types.Object) and u.is_updated_geometry}
    meshes = _ov["meshes"]
    for key in list(meshes):
        if key[0] == "OB" and key[1] in changed:
            del meshes[key]
        elif key[0] == "CO":
            coll = bpy.data.collections.get(key[1])
            if coll is None or any(o.name_full in changed for o in coll.all_objects):
                del meshes[key]
    _ov["simple"] = {k: v for k, v in _ov["simple"].items() if k[0] in meshes}
    if len(meshes) > 256:   # GS shapes of an edited DrawArray pile up: start over
        meshes.clear()
        _ov["simple"].clear()
        force = True
    targets = _ov["targets"]
    for ob in scene.objects:
        if ob.type not in {"MESH", "CURVE", "POINTCLOUD", "CURVES"} or find_modifier(ob) is None:
            continue
        if force or ob.name_full not in targets or ob.name_full in changed:
            try:
                targets[ob.name_full] = read_edited(ob, depsgraph)
            except Exception as e:   # never break the depsgraph handler
                print(f"Instance Edits overlay: {ob.name}: {e}")


@bpy.app.handlers.persistent
def _on_depsgraph(scene, depsgraph):
    _overlay_refresh(scene, depsgraph)


def _visible_targets(context):
    seen = []
    obs = list(context.selected_objects)
    if context.active_object is not None:
        obs.append(context.active_object)
    for ob in obs:
        t = resolve_target(ob)
        if t is not None and t not in seen:
            seen.append(t)
    return seen


def _overlay_batches(target, e, mode, budget, selected=frozenset()):
    import numpy as np
    import gpu
    from gpu_extras.batch import batch_for_shader
    W = np.array(target.matrix_world, np.float32)
    n = len(e["mats"])
    cap = max(12, min(20000, budget // max(n, 1)))
    cap = 1 << (cap.bit_length() - 1)   # few distinct simplifications per asset
    L = np.array(OVERLAY_LIGHT, np.float32)
    tri_pos, tri_col, lines = [], [], []
    stri_pos, stri_col = [], []
    is_sel = np.isin(e["ids"], np.array(sorted(selected), np.int64)) if selected else np.zeros(n, bool)
    sel_lines = []
    for k, key in e["keys"].items():
        mask = e["ref"] == k
        mats = W @ e["mats"][mask]
        sel = is_sel[mask]
        shape = _ov["meshes"].get(key) if key else None
        if mode == "SHAPES" and shape is not None and (len(shape["tris"]) <= cap or cap >= OVERLAY_MIN_TRIS):
            sk = (key, cap)
            if sk not in _ov["simple"]:
                _ov["simple"][sk] = _simplify(shape["co"], shape["tris"], cap)
            co, tris = _ov["simple"][sk]
            ctr = (co.min(0) + co.max(0)) / 2
            soup = (ctr + (co - ctr) * 1.02)[tris].reshape(-1, 3)   # a hair larger than the asset: no z-fighting
            w = np.einsum("nij,vj->nvi", mats[:, :3, :3], soup) + mats[:, None, :3, 3]
            t = w.reshape(len(mats), -1, 3, 3)
            nrm = np.cross(t[:, :, 1] - t[:, :, 0], t[:, :, 2] - t[:, :, 0])
            nrm /= np.maximum(np.linalg.norm(nrm, axis=-1, keepdims=True), 1e-12)
            shade = (0.45 + 0.55 * np.abs(nrm @ L)).repeat(3, axis=1)   # (instances, vertices)
            for keep, color, alpha, pos_l, col_l in ((~sel, OVERLAY_COLOR, 0.45, tri_pos, tri_col),
                                                     (sel, OVERLAY_SELECTED, 0.55, stri_pos, stri_col)):
                if keep.any():
                    s = shade[keep].reshape(-1)
                    pos_l.append(w[keep].reshape(-1, 3))
                    col_l.append(np.c_[np.outer(s, color), np.full(len(s), alpha)])
        else:
            if shape is not None:
                lo, hi = shape["co"].min(0), shape["co"].max(0)
            else:
                lo, hi = np.full(3, -0.5, np.float32), np.full(3, 0.5, np.float32)
            corners = np.array([[(lo, hi)[k_ >> b & 1][b] for b in range(3)] for k_ in range(8)], np.float32)
            w = np.einsum("nij,vj->nvi", mats[:, :3, :3], corners) + mats[:, None, :3, 3]
            ed = np.array(BOX_EDGES).reshape(-1)
            lines.append(w[~sel][:, ed].reshape(-1, 3))
            sel_lines.append(w[sel][:, ed].reshape(-1, 3))
    out = {}
    if stri_pos:   # selected, seen through what is in front of it: faint
        xcol = np.concatenate(stri_col).copy()
        xcol[:, 3] = 0.15
        sh = gpu.shader.from_builtin("SMOOTH_COLOR")
        out["sel_xray"] = (sh, batch_for_shader(sh, "TRIS", {"pos": np.concatenate(stri_pos).astype(np.float32),
                                                              "color": xcol.astype(np.float32)}))
    for name, pos_l, col_l in (("tris", tri_pos, tri_col), ("sel_tris", stri_pos, stri_col)):
        if pos_l:
            sh = gpu.shader.from_builtin("SMOOTH_COLOR")
            out[name] = (sh, batch_for_shader(sh, "TRIS", {"pos": np.concatenate(pos_l).astype(np.float32),
                                                            "color": np.concatenate(col_l).astype(np.float32)}))
    for name, ls in (("lines", lines), ("sel_lines", sel_lines)):
        pos = np.concatenate(ls).astype(np.float32) if ls else np.zeros((0, 3), np.float32)
        if len(pos):
            sh = gpu.shader.from_builtin("UNIFORM_COLOR")
            out[name] = (sh, batch_for_shader(sh, "LINES", {"pos": pos}))
    return out


def _draw_overlay():
    import gpu
    context = bpy.context
    scene = context.scene
    mode = getattr(scene, "qp_ie_overlay", "OFF")
    space = context.space_data
    if mode == "OFF" or not module_enabled or space is None or not space.overlay.show_overlays:
        return
    for target in _visible_targets(context):
        e = _ov["targets"].get(target.name_full)
        if not e or not len(e["mats"]):
            continue
        selected = _selected_ids(context, target)
        bkey = (id(e), mode, scene.qp_ie_overlay_budget, tuple(map(tuple, target.matrix_world)), selected)
        if e.get("bkey") != bkey:
            e["batches"] = _overlay_batches(target, e, mode, scene.qp_ie_overlay_budget, selected)
            e["bkey"] = bkey
        gpu.state.blend_set("ALPHA")
        gpu.state.depth_test_set("LESS_EQUAL")
        gpu.state.depth_mask_set(False)
        if "tris" in e["batches"]:
            sh, b = e["batches"]["tris"]
            b.draw(sh)
        if "sel_tris" in e["batches"]:   # selected: drawn normally, then faintly through everything in front
            sh, b = e["batches"]["sel_tris"]
            b.draw(sh)
            sh, b = e["batches"]["sel_xray"]
            gpu.state.depth_test_set("GREATER")
            b.draw(sh)
            gpu.state.depth_test_set("LESS_EQUAL")
        for name, color in (("lines", OVERLAY_COLOR), ("sel_lines", OVERLAY_SELECTED)):
            if name in e["batches"]:
                sh, b = e["batches"][name]
                gpu.state.line_width_set(2.0)
                sh.uniform_float("color", (*color, 0.9))
                b.draw(sh)
                gpu.state.line_width_set(1.0)
        gpu.state.depth_mask_set(True)
        gpu.state.depth_test_set("NONE")
        gpu.state.blend_set("NONE")


def _selected_ids(context, target):
    """Ids of the boxes selected in Edit Mode (empty outside box editing)."""
    ob = context.active_object
    if context.mode != "EDIT_MESH" or not is_edits_object(ob) or target_of(ob) != target:
        return frozenset()
    _bm, boxes = _edit_boxes(ob)
    return frozenset(i for i, vs in boxes.items() if any(v.select for v in vs))


def sync_box_visibility(edits, bm=None, boxes=None):
    """Edit Mode shows only the selected boxes (the overlay shows the rest), unless Show All Boxes is on."""
    import bmesh
    if bm is None:
        bm, boxes = _edit_boxes(edits)
    show_all = bpy.context.scene.qp_ie_show_all_boxes
    for vs in boxes.values():
        hide = not show_all and not any(v.select for v in vs)
        for v in vs:
            if v.hide != hide:
                v.hide_set(hide)
    bmesh.update_edit_mesh(edits.data, loop_triangles=False, destructive=False)


def unhide_boxes(edits):
    import bmesh
    bm = bmesh.from_edit_mesh(edits.data)
    for v in bm.verts:
        if v.hide:
            v.hide_set(False)
    bmesh.update_edit_mesh(edits.data, loop_triangles=False, destructive=False)


def _show_all_update(self, context):
    ob = context.active_object
    if context.mode == "EDIT_MESH" and is_edits_object(ob):
        sync_box_visibility(ob)


def _overlay_mode_update(self, context):
    _overlay_refresh(context.scene, context.evaluated_depsgraph_get(), force=True)
    for win in context.window_manager.windows:
        for area in win.screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()


# ---------------------------------------------------------------- whole-box selection in Edit Mode

ORIENT_NAME = "Instance"


def box_axes(verts, E, corner_layer):
    """World axes (orthonormal 3x3) of a box from its BMVerts: the instance's local axes. Z is kept exact."""
    by = {v[corner_layer]: v.co for v in verts}
    if not all(k in by for k in (0, 1, 2, 4)):
        return None
    x, _y, z = (E.to_3x3() @ (by[k] - by[0]) for k in (1, 2, 4))
    if x.length < 1e-9 or z.length < 1e-9 or x.cross(z).length < 1e-9 * x.length * z.length:
        return None
    z = z.normalized()
    x = (x - z * x.dot(z)).normalized()
    return Matrix((x, z.cross(x), z)).transposed()


def use_instance_orientation(context, rot, edits):
    """Point the scene's transform orientation at the box's axes (custom orientation "Instance")."""
    slot = context.scene.transform_orientation_slots[0]
    if slot.type != ORIENT_NAME:
        prev = slot.type
        try:
            slot.type = ORIENT_NAME
        except TypeError:   # not created yet
            bpy.ops.transform.create_orientation(name=ORIENT_NAME, use=True, overwrite=True)
        if slot.type != ORIENT_NAME:
            return False
        edits["qp_prev_orientation"] = prev
    slot.custom_orientation.matrix = rot
    return True


def restore_orientation(context, edits):
    prev = edits.pop("qp_prev_orientation", None) if edits is not None else None
    slot = context.scene.transform_orientation_slots[0]
    if prev and slot.type == ORIENT_NAME:
        try:
            slot.type = prev
        except TypeError:
            slot.type = "GLOBAL"


def _edit_boxes(edits):
    """Boxes of an Edits object in Edit Mode: {id: [BMVert x 8]}."""
    import bmesh
    bm = bmesh.from_edit_mesh(edits.data)
    lh, ll = bm.verts.layers.int.get("qp_id_hi"), bm.verts.layers.int.get("qp_id_lo")
    boxes = {}
    if lh is None or ll is None:
        return bm, boxes
    for v in bm.verts:
        boxes.setdefault(v[lh] * ID_SPLIT + v[ll], []).append(v)
    return bm, boxes


# ---------------------------------------------------------------- operators



class QP_OT_instance_edits_pick(bpy.types.Operator):
    """Pick instances of the active scatter to edit them (click, Shift-click, drag a box; Enter / Space to edit)"""
    bl_idname = "qp.instance_edits_pick"
    bl_label = "Edit Instances"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        if not module_enabled or context.mode != "OBJECT" or context.area is None or context.area.type != "VIEW_3D":
            return False
        return resolve_target(context.active_object) is not None

    def invoke(self, context, event):
        target = resolve_target(context.active_object)
        self.pick = _PickData(context, target)
        if not self.pick.data:
            self.report({"ERROR"}, f"'{target.name}' outputs no instances (are they realized?)")
            return {"CANCELLED"}
        if not self.pick.ok:
            self.report({"ERROR"}, f"'{target.name}': its instances have no 'id' attribute, edits could not follow them")
            return {"CANCELLED"}
        self.selected = set()
        self.press = None
        self.drag = None
        args = (self, context)
        self._h3d = bpy.types.SpaceView3D.draw_handler_add(_draw_pick_3d, args, "WINDOW", "POST_VIEW")
        self._h2d = bpy.types.SpaceView3D.draw_handler_add(_draw_pick_2d, args, "WINDOW", "POST_PIXEL")
        context.window_manager.modal_handler_add(self)
        self._header(context)
        return {"RUNNING_MODAL"}

    def _header(self, context):
        context.area.header_text_set(
            f"Edit Instances: {len(self.selected)} picked  |  Click / Shift-click / drag (Shift add, Ctrl remove)"
            "  |  Enter / Space: edit  |  Esc: cancel")

    def _cleanup(self, context):
        bpy.types.SpaceView3D.draw_handler_remove(self._h3d, "WINDOW")
        bpy.types.SpaceView3D.draw_handler_remove(self._h2d, "WINDOW")
        context.area.header_text_set(None)
        context.area.tag_redraw()

    def modal(self, context, event):
        context.area.tag_redraw()
        if event.type in {"MIDDLEMOUSE", "WHEELUPMOUSE", "WHEELDOWNMOUSE", "TRACKPADPAN", "TRACKPADZOOM",
                          "NDOF_MOTION"} or (event.type.startswith("NUMPAD") and event.type != "NUMPAD_ENTER"):
            return {"PASS_THROUGH"}
        if event.type == "ESC" and event.value == "PRESS":
            self._cleanup(context)
            return {"CANCELLED"}
        if event.type in {"RET", "NUMPAD_ENTER", "SPACE"} and event.value == "PRESS":
            self._cleanup(context)
            return self._apply(context)
        if event.type == "LEFTMOUSE":
            if event.value == "PRESS":
                self.press = (event.mouse_region_x, event.mouse_region_y)
                self.drag = None
            elif event.value == "RELEASE" and self.press:
                x, y = event.mouse_region_x, event.mouse_region_y
                if self.drag:
                    got = self.pick.in_rect(context, *self.press, x, y)
                    if event.ctrl:
                        self.selected -= got
                    elif event.shift:
                        self.selected |= got
                    else:
                        self.selected = got
                else:
                    i = self.pick.at_mouse(context, x, y)
                    if event.shift and i is not None:
                        self.selected ^= {i}
                    elif not event.shift:
                        self.selected = {i} if i is not None else set()
                self.press = self.drag = None
                self._header(context)
            return {"RUNNING_MODAL"}
        if event.type == "MOUSEMOVE" and self.press:
            x, y = event.mouse_region_x, event.mouse_region_y
            if self.drag or abs(x - self.press[0]) + abs(y - self.press[1]) > 4:
                self.drag = (x, y)
            return {"RUNNING_MODAL"}
        return {"RUNNING_MODAL"}

    def _apply(self, context):
        if not self.selected:
            return {"CANCELLED"}
        target = self.pick.target
        edits, n = add_edits(target, self.pick.data, sorted(self.selected), context.evaluated_depsgraph_get())
        enter_box_edit(context, edits)
        self.report({"INFO"}, f"{n} instance(s) ready to edit: G / R / S, then Finish")
        return {"FINISHED"}


def _draw_pick_3d(op, context):
    import gpu
    from gpu_extras.batch import batch_for_shader
    if not op.selected:
        return
    pos = []
    lookup = {i: j for j, i in enumerate(op.pick.index)}
    for i in op.selected:
        c = op.pick.boxes[lookup[i]]
        for a, b in BOX_EDGES:
            pos += [tuple(c[a]), tuple(c[b])]
    shader = gpu.shader.from_builtin("UNIFORM_COLOR")
    batch = batch_for_shader(shader, "LINES", {"pos": pos})
    gpu.state.line_width_set(2.0)
    gpu.state.depth_test_set("NONE")
    shader.uniform_float("color", (1.0, 0.55, 0.1, 1.0))
    batch.draw(shader)
    gpu.state.line_width_set(1.0)


def _draw_pick_2d(op, context):
    import gpu
    from gpu_extras.batch import batch_for_shader
    if not (op.press and op.drag):
        return
    (x0, y0), (x1, y1) = op.press, op.drag
    pos = [(x0, y0), (x1, y0), (x1, y0), (x1, y1), (x1, y1), (x0, y1), (x0, y1), (x0, y0)]
    shader = gpu.shader.from_builtin("UNIFORM_COLOR")
    batch = batch_for_shader(shader, "LINES", {"pos": pos})
    shader.uniform_float("color", (1.0, 1.0, 1.0, 0.8))
    batch.draw(shader)


class QP_OT_instance_edits_select(bpy.types.Operator):
    """Select whole edit boxes: click a box or its instance, drag a rectangle (Shift add, Ctrl remove)"""
    bl_idname = "qp.instance_edits_select"
    bl_label = "Select Edit Boxes"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return (module_enabled and context.mode == "EDIT_MESH" and is_edits_object(context.active_object)
                and context.area is not None and context.area.type == "VIEW_3D"
                and context.region is not None and context.region.type == "WINDOW")

    def invoke(self, context, event):
        self.button = event.type
        self.press = (event.mouse_region_x, event.mouse_region_y)
        self.drag = None
        self.selected = ()
        self._h2d = bpy.types.SpaceView3D.draw_handler_add(_draw_pick_2d, (self, context), "WINDOW", "POST_PIXEL")
        context.window_manager.modal_handler_add(self)
        return {"RUNNING_MODAL"}

    def modal(self, context, event):
        if event.type == "MOUSEMOVE":
            x, y = event.mouse_region_x, event.mouse_region_y
            if self.drag or abs(x - self.press[0]) + abs(y - self.press[1]) > 4:
                self.drag = (x, y)
                context.area.tag_redraw()
            return {"RUNNING_MODAL"}
        if event.type == "ESC":
            self._end(context)
            return {"CANCELLED"}
        if event.type == self.button and event.value == "RELEASE":
            self._end(context)
            self._apply(context, event)
            return {"FINISHED"}
        return {"RUNNING_MODAL"}

    def _end(self, context):
        bpy.types.SpaceView3D.draw_handler_remove(self._h2d, "WINDOW")
        context.area.tag_redraw()

    def _apply(self, context, event):
        import bmesh
        import numpy as np
        edits = context.active_object
        bm, boxes = _edit_boxes(edits)
        if not boxes:
            return
        ids = list(boxes)
        E = edits.matrix_world
        centres = np.array([tuple(E @ (sum((v.co for v in boxes[i]), Vector()) / len(boxes[i]))) for i in ids])
        target = target_of(edits)
        dg = context.evaluated_depsgraph_get()
        inst = read_edited(target, dg) if target is not None else None
        where = {}   # id -> instance world origin (the instance may sit away from its box: Follow Surface)
        if inst is not None and len(inst["ids"]):
            W = np.array(target.matrix_world)
            for iid, m in zip(inst["ids"].tolist(), inst["mats"]):
                where[iid] = (W @ m)[:3, 3]
        if self.drag:
            x0, y0 = self.press
            x1, y1 = self.drag
            pts = np.array([where.get(i, c) for i, c in zip(ids, centres)])
            hit = set()
            for p in (centres, pts):
                xy, vis = _project(context, p)
                m = vis & (xy[:, 0] >= min(x0, x1)) & (xy[:, 0] <= max(x0, x1)) & (xy[:, 1] >= min(y0, y1)) & (xy[:, 1] <= max(y0, y1))
                hit |= {ids[j] for j in m.nonzero()[0]}
        else:
            hit = set()
            j = self._at_mouse(context, ids, boxes, E, where, dg)
            if j is not None:
                hit = {j}
                self.clicked = j
        for v in bm.verts:   # a hidden vertex cannot be selected: show all, select, then hide the unselected again
            if v.hide:
                v.hide_set(False)
        if event.ctrl:
            for i in hit:
                for v in boxes[i]:
                    v.select = False
        elif event.shift and not self.drag and hit:
            i = next(iter(hit))
            on = not all(v.select for v in boxes[i])
            for v in boxes[i]:
                v.select = on
        else:
            if not event.shift:
                for v in bm.verts:
                    v.select = False
            for i in hit:
                for v in boxes[i]:
                    v.select = True
        bm.select_flush_mode()
        sync_box_visibility(edits, bm, boxes)
        j = getattr(self, "clicked", None)
        if j is not None and context.scene.qp_ie_instance_orientation and all(v.select for v in boxes[j]):
            rot = box_axes(boxes[j], E, bm.verts.layers.int.get("qp_corner"))
            if rot is not None:
                use_instance_orientation(context, rot, edits)

    def _at_mouse(self, context, ids, boxes, E, where, dg, radius=30.0):
        """The box under the mouse: the edited instance hit first, else the box or instance nearest the mouse."""
        import numpy as np
        from bpy_extras import view3d_utils
        region, rv3d = context.region, context.region_data
        x, y = self.press
        o = view3d_utils.region_2d_to_origin_3d(region, rv3d, (x, y))
        d = view3d_utils.region_2d_to_vector_3d(region, rv3d, (x, y))
        hit, _loc, _n, _f, _ob, mat = context.scene.ray_cast(dg, o, d)
        if hit and where:
            t = np.array(mat.translation)
            best = min(where, key=lambda i: ((where[i] - t) ** 2).sum())
            if ((where[best] - t) ** 2).sum() < 1e-6 and best in boxes:
                return best
        best, dist = None, None   # a box drawn under the mouse, or an instance near it: the instance nearest the mouse
        for i in ids:
            corners = np.array([tuple(E @ v.co) for v in boxes[i]])
            xy, vis = _project(context, corners)
            cxy, cvis = _project(context, np.array([where.get(i, corners.mean(0))]))
            dd = ((cxy[0] - (x, y)) ** 2).sum() if cvis[0] else np.inf
            under = False
            if vis.any():
                lo, hi = xy[vis].min(0), xy[vis].max(0)
                under = lo[0] - 4 <= x <= hi[0] + 4 and lo[1] - 4 <= y <= hi[1] + 4
            if (under or dd <= radius * radius) and (dist is None or dd < dist):
                best, dist = i, dd
        return best


class QP_OT_instance_edits_edit(bpy.types.Operator):
    """Edit the existing instance edits (their boxes) in Edit Mode"""
    bl_idname = "qp.instance_edits_edit"
    bl_label = "Edit Boxes"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        t = resolve_target(context.active_object) if module_enabled else None
        mod = find_modifier(t) if t else None
        return context.mode == "OBJECT" and mod is not None and get_modifier_input(mod, "Edits Object") is not None

    def execute(self, context):
        mod = find_modifier(resolve_target(context.active_object))
        set_modifier_input(mod, "Use Edits", True)
        enter_box_edit(context, get_modifier_input(mod, "Edits Object"))
        return {"FINISHED"}


class QP_OT_instance_edits_finish(bpy.types.Operator):
    """Leave box editing: keep only the instances you changed"""
    bl_idname = "qp.instance_edits_finish"
    bl_label = "Finish"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return module_enabled and is_edits_object(context.active_object)

    def execute(self, context):
        edits = context.active_object
        leave_box_edit(context, edits)
        r = finish_edits(edits)
        target = target_of(edits)
        edits.select_set(False)
        if context.scene.qp_ie_overlay != "OFF":
            edits.hide_set(True)   # the overlay shows the edits; Edit Boxes brings the boxes back
        if target is not None:
            target.select_set(True)
            context.view_layer.objects.active = target
        if target is not None:
            st = edit_status(target, context)
            if st and (st["orphans"] or st["moved"] or st.get("assets")):
                r["detached"] = st["orphans"] + st["moved"] + st.get("assets", 0)
        msg = f"{r['kept']} edit(s) kept"
        if r.get("detached"):
            msg += f"; {r['detached']} no longer attached to their instance (Re-sync)"
        if r["untouched"]:
            msg += f", {r['untouched']} untouched removed"
        if r["duplicates"]:
            msg += f", {r['duplicates']} duplicate(s) removed (one box per instance)"
        if r["stray_vertices"]:
            msg += f", {r['stray_vertices']} stray / broken vertices removed"
        self.report({"WARNING"} if r["duplicates"] or r["stray_vertices"] else {"INFO"}, msg)
        return {"FINISHED"}


class QP_OT_instance_edits_toggle(bpy.types.Operator):
    """Switch between the procedural scatter and the edited one"""
    bl_idname = "qp.instance_edits_toggle"
    bl_label = "Use Edits"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        t = resolve_target(context.active_object) if module_enabled else None
        return t is not None and find_modifier(t) is not None

    def execute(self, context):
        mod = find_modifier(resolve_target(context.active_object))
        set_modifier_input(mod, "Use Edits", not get_modifier_input(mod, "Use Edits"))
        for window in context.window_manager.windows:   # a Python input write sends no redraw notifier
            for area in window.screen.areas:
                if area.type in {"VIEW_3D", "PROPERTIES"}:
                    area.tag_redraw()
        return {"FINISHED"}


class QP_OT_instance_edits_check(bpy.types.Operator):
    """Count edits whose instance is gone (orphans), is now another instance (moved) or has a new asset"""
    bl_idname = "qp.instance_edits_check"
    bl_label = "Check"

    @classmethod
    def poll(cls, context):
        t = resolve_target(context.active_object) if module_enabled else None
        mod = find_modifier(t) if t else None
        return context.mode == "OBJECT" and mod is not None and get_modifier_input(mod, "Edits Object") is not None

    def execute(self, context):
        st = edit_status(resolve_target(context.active_object), context)
        self.report({"INFO"}, f"{st['edits']} edit(s): {st['orphans']} orphan(s), {st['moved']} moved, "
                              f"{st.get('assets', 0)} with a new asset")
        return {"FINISHED"}


class QP_OT_instance_edits_resync(bpy.types.Operator):
    """Take the scatter's new asset where it changed; re-attach orphan / moved edits to the nearest free instance of the same asset (the edits do not move)"""
    bl_idname = "qp.instance_edits_resync"
    bl_label = "Re-sync"
    bl_options = {"REGISTER", "UNDO"}

    reach: bpy.props.FloatProperty(
        name="Reach", default=1.0, min=0.0, soft_max=10.0,
        description="Search radius, in multiples of the asset's size, around where the edit's instance was")

    @classmethod
    def poll(cls, context):
        return QP_OT_instance_edits_check.poll(context)

    def execute(self, context):
        target = resolve_target(context.active_object)
        done, left = resync_edits(target, context, self.reach)
        if left:
            self.report({"WARNING"}, f"{done} edit(s) re-attached, {left} found no free instance within reach")
        else:
            self.report({"INFO"}, f"{done} edit(s) re-attached")
        return {"FINISHED"}


class QP_OT_instance_edits_clear(bpy.types.Operator):
    """Remove every edit of this scatter (back to fully procedural)"""
    bl_idname = "qp.instance_edits_clear"
    bl_label = "Clear All Edits"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        t = resolve_target(context.active_object) if module_enabled else None
        mod = find_modifier(t) if t else None
        return context.mode == "OBJECT" and mod is not None and get_modifier_input(mod, "Edits Object") is not None

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        mod = find_modifier(resolve_target(context.active_object))
        write_boxes(get_modifier_input(mod, "Edits Object"), [])
        return {"FINISHED"}


class QP_PT_instance_edits(bpy.types.Panel):
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "QPTools"
    bl_label = "Instance Edits"
    bl_idname = "QP_PT_instance_edits"
    bl_parent_id = "QP_PT_main_panel"

    @classmethod
    def poll(cls, context):
        return module_enabled

    def draw(self, context):
        layout = self.layout
        ob = context.active_object
        target = resolve_target(ob)
        if target is None:
            layout.label(text="Select a scatter object", icon="INFO")
            return
        mod = find_modifier(target)
        edits = get_modifier_input(mod, "Edits Object") if mod else None
        col = layout.column(align=True)
        col.label(text=target.name, icon="OBJECT_DATA")
        if is_edits_object(ob) and context.mode == "EDIT_MESH":
            col.label(text="Click a box or its instance")
            col.label(text="G Z Z / R X X: its local axes")
            col.label(text="G / R / S the boxes")
            col.label(text="X: back to procedural")
            col.operator(QP_OT_instance_edits_finish.bl_idname, icon="CHECKMARK")
            layout.prop(context.scene, "qp_ie_instance_orientation")
            layout.prop(context.scene, "qp_ie_show_all_boxes")
            self.draw_overlay(layout, context)
            if mod is not None:
                self.draw_surface(layout, mod)
            return
        col.operator(QP_OT_instance_edits_pick.bl_idname, icon="RESTRICT_SELECT_OFF")
        if mod is None:
            return
        n = len(edits.data.vertices) // 8 if edits else 0
        col.operator(QP_OT_instance_edits_edit.bl_idname, text=f"Edit Boxes ({n})", icon="EDITMODE_HLT")
        use = get_modifier_input(mod, "Use Edits")
        col.operator(QP_OT_instance_edits_toggle.bl_idname, text="Use Edits", depress=bool(use),
                     icon="HIDE_OFF" if use else "HIDE_ON")
        col.operator(QP_OT_instance_edits_clear.bl_idname, icon="TRASH")
        self.draw_overlay(layout, context)
        st = edits.get("qp_status") if edits else None
        box = layout.box()
        row = box.row(align=True)
        if st:
            bad = st["orphans"] + st["moved"] + st.get("assets", 0)
            row.label(text=f"{bad} detached" if bad else "All attached", icon="ERROR" if bad else "CHECKMARK")
        else:
            row.label(text="Not checked")
        row.operator(QP_OT_instance_edits_check.bl_idname, text="", icon="FILE_REFRESH")
        if st and (st["orphans"] or st["moved"] or st.get("assets")):
            box.label(text=f"{st['orphans']} orphan(s), {st['moved']} moved")
            if st.get("assets"):
                box.label(text=f"{st['assets']} with a new asset in the scatter")
            box.operator(QP_OT_instance_edits_resync.bl_idname, icon="LINKED")
        self.draw_surface(layout, mod)
        if edits and edits.name not in context.view_layer.objects:
            layout.label(text="Edits object not in the scene (deleted?)", icon="ERROR")
            layout.label(text="Edit Boxes puts it back")
        if target.modifiers[-1] != mod:
            layout.label(text="Instance Edits must be the last modifier", icon="ERROR")


    @staticmethod
    def draw_overlay(layout, context):
        row = layout.row(align=True)
        row.prop(context.scene, "qp_ie_overlay", expand=True)
        if context.scene.qp_ie_overlay == "SHAPES":
            layout.prop(context.scene, "qp_ie_overlay_budget")

    @staticmethod
    def draw_surface(layout, mod):
        items = {it.name: it for it in mod.node_group.interface.items_tree if getattr(it, "in_out", None) == "INPUT"}
        if "Follow Surface" not in items:
            return
        props = getattr(mod, "properties", None)
        new_api = props is not None and hasattr(props, "inputs")

        def draw(lay, name, text, search=None):
            ident = items[name].identifier
            if new_api:
                lay.prop(getattr(props.inputs, ident), "value", text=text)
            elif search:
                lay.prop_search(mod, f'["{ident}"]', bpy.data, search, text=text)
            else:
                lay.prop(mod, f'["{ident}"]', text=text)
        box = layout.box()
        draw(box, "Follow Surface", "Follow Surface")
        col = box.column()
        col.active = bool(get_modifier_input(mod, "Follow Surface"))
        draw(col, "Surface Object", "Object", "objects")
        draw(col, "Surface Collection", "Collection", "collections")
        draw(col, "Surface Input Mesh", "Scatter's Own Mesh")
        draw(col, "Align to Surface", "Align to Surface")


# ---------------------------------------------------------------- keep slots right after renames

def strip_faces(edits):
    """Boxes made before 2.6.1 had faces, which Cycles' Rendered viewport draws: keep only vertices and edges."""
    import bmesh
    bm = bmesh.new()
    bm.from_mesh(edits.data)
    bmesh.ops.delete(bm, geom=list(bm.faces), context="FACES_ONLY")
    bm.to_mesh(edits.data)
    bm.free()
    edits.data.update()


def _refresh_all_slots():
    for ob in bpy.data.objects:
        if is_edits_object(ob) and ob.mode != "EDIT" and ob.library is None and len(ob.data.polygons):
            strip_faces(ob)
    for ob in bpy.data.objects:
        if is_edits_object(ob) and ob.mode != "EDIT" and ob.library is None:
            if ob.get("qp_slot_sig") != slot_signature(ob):
                refresh_slots(ob)


def _slot_timer():
    try:
        upgrade_node_group()
        _refresh_all_slots()
    except Exception as e:   # never let the timer die
        print(f"Instance Edits: slot refresh failed: {e}")
    return 1.0


@bpy.app.handlers.persistent
def _on_load(_dummy):
    upgrade_node_group()
    _refresh_all_slots()
    _ov["targets"].clear()
    _ov["meshes"].clear()
    _ov["simple"].clear()
    if bpy.context.scene is not None:
        _overlay_refresh(bpy.context.scene, bpy.context.evaluated_depsgraph_get(), force=True)


classes = (
    QP_OT_instance_edits_pick,
    QP_OT_instance_edits_select,
    QP_OT_instance_edits_edit,
    QP_OT_instance_edits_finish,
    QP_OT_instance_edits_toggle,
    QP_OT_instance_edits_check,
    QP_OT_instance_edits_resync,
    QP_OT_instance_edits_clear,
    QP_PT_instance_edits,
)


def register():
    from .module_helper import ModuleManager
    if not ModuleManager.register_module(sys.modules[__name__]):
        return
    for c in classes:
        ModuleManager.safe_register_class(c)
    if _on_load not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_on_load)
    if not bpy.app.timers.is_registered(_slot_timer):
        bpy.app.timers.register(_slot_timer, first_interval=1.0, persistent=True)
    bpy.types.Scene.qp_ie_overlay = bpy.props.EnumProperty(
        name="Show Edits", default="SHAPES", update=_overlay_mode_update,
        items=(("SHAPES", "Shapes", "Draw edited instances as a tinted copy of their asset"),
               ("BOUNDS", "Bounds", "Draw edited instances as boxes (lightest)"),
               ("OFF", "Off", "No overlay")))
    bpy.types.Scene.qp_ie_overlay_budget = bpy.props.IntProperty(
        name="Max Triangles", default=200000, min=1000, max=10000000, update=_overlay_mode_update,
        description="Triangles the overlay may draw in all; heavy assets are simplified to fit")
    bpy.types.Scene.qp_ie_show_all_boxes = bpy.props.BoolProperty(
        name="Show All Boxes", default=False, update=_show_all_update,
        description="In Edit Mode, show every edit box, not only the selected ones")
    bpy.types.Scene.qp_ie_instance_orientation = bpy.props.BoolProperty(
        name="Instance Orientation", default=True,
        description="Clicking a box sets the transform orientation to that instance's local axes (gizmo, G Z Z, R X X)")
    if _on_depsgraph not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(_on_depsgraph)
    if _ov["handle"] is None:
        _ov["handle"] = bpy.types.SpaceView3D.draw_handler_add(_draw_overlay, (), "WINDOW", "POST_VIEW")
    kc = bpy.context.window_manager.keyconfigs.addon
    if kc is not None:
        prefs = getattr(bpy.context.window_manager.keyconfigs.active, "preferences", None)
        button = "RIGHTMOUSE" if getattr(prefs, "select_mouse", "LEFT") == "RIGHT" else "LEFTMOUSE"
        km = kc.keymaps.new(name="Mesh", space_type="EMPTY")
        for mods in ({}, {"shift": True}, {"ctrl": True}):
            _keymaps.append((km, km.keymap_items.new(QP_OT_instance_edits_select.bl_idname, button, "PRESS", **mods)))


def unregister():
    from .module_helper import ModuleManager
    if not ModuleManager.unregister_module(sys.modules[__name__]):
        return
    if bpy.app.timers.is_registered(_slot_timer):
        bpy.app.timers.unregister(_slot_timer)
    if _on_load in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_load)
    for km, kmi in _keymaps:
        try:
            km.keymap_items.remove(kmi)
        except (ReferenceError, RuntimeError):
            pass
    _keymaps.clear()
    if _on_depsgraph in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(_on_depsgraph)
    if _ov["handle"] is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_ov["handle"], "WINDOW")
        _ov["handle"] = None
    for k in ("targets", "meshes", "simple"):
        _ov[k].clear()
    for p in ("qp_ie_overlay", "qp_ie_overlay_budget", "qp_ie_instance_orientation", "qp_ie_show_all_boxes"):
        if hasattr(bpy.types.Scene, p):
            delattr(bpy.types.Scene, p)
    for c in reversed(classes):
        ModuleManager.safe_unregister_class(c)
