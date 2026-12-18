"""Cluster Layout: lays a node tree out in framed functional clusters.

Each geometry (or shader) step sits with the field nodes that feed it in a compact block; blocks follow the flow
left to right with wider gaps, each in a labelled frame. A big block made of several steps (typically a kept
frame) is laid out the same way inside, its steps in nested sub-frames; other big blocks are split into the parts
that each feed one node. Every link goes left to right; nodes (and whole clusters, the main chain first) move up or
down so their links run straight where they can, and links that skip two or more columns get reroutes so they never run behind nodes. Existing frames are kept as clusters (Keep Frames), existing reroutes are replaced, so running
it again gives the same result. Each cluster gets its own Group Input showing only the sockets it uses.
Works on geometry, shader and other node trees.
"""
import bisect
import itertools
import sys
import time

import bpy
from bpy.props import BoolProperty, EnumProperty
from bpy.types import Operator

from .module_helper import ModuleManager

# Module state variables
module_enabled = True
_is_registered = False

GAP_X, GAP_Y = 40, 24            # inside a cluster
CL_GAP_X, CL_GAP_Y = 180, 120    # between clusters
MIN_CLUSTER = 4
FRAME_TOP, SUB_FRAME_TOP = 30.0, 38.0   # frame top above its top nodes; extra when the top row is a sub-frame (5.2)
LANE_GAP = 26.0                        # lane above the frame / lane under it
MAX_MERGED = 14
STEP_GAP_X, STEP_GAP_Y = 400, 240   # between steps (layout_steps): clusters inside a step keep SUB_GAP
MIN_STEP, MAX_STEP = 8, 30          # auto_steps: smaller steps join a neighbor, up to this size
FLOW_TYPES = {'GEOMETRY', 'SHADER'}
# reroutes of these types can break the tree (an Image reroute in a 5.2 shader group drops every socket of its group
# nodes); such links are routed directly
NO_REROUTE = {'NodeSocketImage', 'NodeSocketMenu', 'NodeSocketShader', 'NodeSocketBundle', 'NodeSocketClosure'}
SOCK_Y0, SOCK_DY = 33.5, 20.6    # first output socket below the node top, spacing (view units, measured in 5.2)
SOCK_BOT = 16.0                  # last input socket above the node bottom (measured in 5.2)
GRID = 20.0                      # node snapping grid (absolute locations, measured in 5.2)
MIN_CLEAR = 8.0                  # smallest gap left between two nodes after snapping
ALIGN_TOL = 4 * SOCK_DY          # a field link may bend this much so its nodes share a top (no staircase)
# a flow link between clusters may bend this much so the clusters share a top: a cluster takes the main line in low
# (inputs sit under the buttons) and gives it out high (outputs sit under the header), so straight links between
# clusters would lift every cluster ~100 units, a staircase over the whole tree
CL_ALIGN_TOL = 8 * SOCK_DY
COST_V = 2.0                     # layout cost: a vertical run of a link counts this much more than a horizontal one
COST_H = 15.0                    # layout cost of one unit of height: 15 keeps trees as compact as before (measured)
IMPROVE_PASSES = 4               # rounds of cluster moves tried by _improve
LANE_SKIP = 2                    # a link between clusters runs on a lane (reroutes) only past this many columns:
                                 # one skipped column is drawn directly, reroutes there make it dip and hard to follow
BEND_STEP = 40.0                 # how far a blocked bend moves left before trying again
TRUNK_GAP = 40.0                 # trunks of different lanes in one gap keep this far apart
DIRECT_BEND = 1200.0             # a direct link this long that changes height runs level and bends late
BEND_DX = 160.0                  # a lane bends into its target this far before it, where nothing is in the way
_SCALE = [1.0]                   # node.dimensions / view units (the UI scale), set per tree by _measure_scale
_V2 = [False]                    # layout_clusters(steps=True): boxes placed by their real neighbors
_SPLIT = [True]                  # split Group Inputs (layout_clusters' split_inputs), read by _layout_block


def _measure_scale(tree):
    r = sorted(n.dimensions[0] / n.width for n in tree.nodes
               if n.bl_idname not in ('NodeReroute', 'NodeFrame') and not n.hide and n.width > 1 and n.dimensions[0] > 1)
    _SCALE[0] = r[len(r) // 2] if r else 1.0


def _inline_in(n, o):
    """The input drawn on the same row as output `o`: in 5.x built-in nodes draw a Geometry input and output of the
    same name on one row, under the node's buttons (group nodes don't)."""
    if bpy.app.version < (5, 0, 0) or o.type != 'GEOMETRY' or n.bl_idname.endswith('Group') \
            or n.bl_idname in ('NodeGroupInput', 'NodeGroupOutput'):
        return None
    return next((i for i in n.inputs if i.enabled and not i.hide and i.type == 'GEOMETRY' and i.name == o.name), None)


def _rows(s):
    """Rows an input takes: an unlinked vector shows its three fields under its label."""
    return 4 if s.type == 'VECTOR' and not s.is_linked and not s.hide_value else 1


def _in_y(n, ident):
    """Distance from the node top to the input socket `ident`. Inputs are drawn last, so they are counted up from
    the node bottom (the buttons above them have no known height)."""
    if n.bl_idname == 'NodeReroute':
        return 0.0
    if n.hide:
        return 12.0
    vis = [i for i in n.inputs if i.enabled and not i.hide]
    k = next((j for j, i in enumerate(vis) if i.identifier == ident), len(vis) - 1)
    if k < 0:
        return SOCK_Y0
    below = sum(_rows(i) for i in vis[k + 1:])
    return _h(n) - SOCK_BOT - SOCK_DY * (below + _rows(vis[k]) - 1)


def _out_y(n, ident):
    """Distance from the node top to the output socket `ident` (outputs are drawn first, under the header, except
    the ones on the row of an input)."""
    if n.bl_idname == 'NodeReroute':
        return 0.0
    if n.hide:
        return 12.0
    vis = [o for o in n.outputs if o.enabled and not o.hide]
    o = next((o for o in vis if o.identifier == ident), None)
    if o is None:
        return SOCK_Y0
    inl = _inline_in(n, o)
    if inl is not None:
        return _in_y(n, inl.identifier)
    above = [p for p in vis[:vis.index(o)] if _inline_in(n, p) is None]
    return SOCK_Y0 + SOCK_DY * len(above)


_BASE_PROPS = []                 # RNA properties every node has (filled on first use)
_SHOWN_POINTERS = {'node_tree', 'image', 'object', 'collection', 'material', 'font'}


def _buttons(n):
    """The node's own settings, each drawn as a button row (dropdown, checkbox, data-block selector). An upper bound:
    some only show for some modes."""
    if not _BASE_PROPS:
        for cls in (bpy.types.Node, bpy.types.NodeInternal, bpy.types.ShaderNode, bpy.types.GeometryNode,
                    bpy.types.FunctionNode, bpy.types.CompositorNode):
            _BASE_PROPS.extend(cls.bl_rna.properties.keys())
    return sum(1 for p in n.bl_rna.properties if p.identifier not in _BASE_PROPS and (
        (p.type in ('ENUM', 'BOOLEAN', 'INT', 'FLOAT', 'STRING') and not p.is_readonly)
        or (p.type == 'POINTER' and p.identifier in _SHOWN_POINTERS)))


# Extra height of the widgets some node types draw (curve editors, color ramp, color picker...), measured in 5.2
_WIDGET = {'ShaderNodeFloatCurve': 184, 'ShaderNodeRGBCurve': 184, 'ShaderNodeVectorCurve': 184,
           'CompositorNodeCurveRGB': 184, 'CompositorNodeCurveVec': 184, 'ShaderNodeValToRGB': 106,
           'CompositorNodeValToRGB': 106, 'ShaderNodeRGB': 120, 'CompositorNodeRGB': 120, 'ShaderNodeNormal': 40,
           'CompositorNodeNormal': 40, 'ShaderNodeTexImage': 48, 'ShaderNodeTexEnvironment': 48,
           'ShaderNodeVolumeCoefficients': 64}
_DRAWN = {}                      # node signature -> height of a drawn node with it, filled once per layout run


def _sig(n):
    return (n.bl_idname, getattr(getattr(n, 'node_tree', None), 'name', None), getattr(n, 'image', None) is not None,
            tuple(_rows(s) for s in n.inputs if s.enabled and not s.hide),
            sum(1 for s in n.outputs if s.enabled and not s.hide))


def _collect_drawn():
    """Heights of the nodes Blender has drawn, anywhere in the file, by signature: an undrawn node with the same
    type and sockets (a nested group laid out unseen) takes its real height instead of an estimate."""
    _DRAWN.clear()
    trees = list(bpy.data.node_groups) + [m.node_tree for m in bpy.data.materials if m.node_tree]
    for t in trees:
        for n in t.nodes:
            if n.hide or n.bl_idname in ('NodeReroute', 'NodeFrame') or n.dimensions[1] <= 1 or n.width <= 1:
                continue
            k = _sig(n)
            h = n.dimensions[1] / (n.dimensions[0] / n.width)
            _DRAWN[k] = max(h, _DRAWN.get(k, 0.0))


def _h(n):
    """Node height in view units: the drawn size; for a node Blender hasn't drawn yet (a nested group laid out
    unseen) the height of a drawn node with the same type and sockets, else an estimate fitted on drawn 5.2 nodes
    (within a few units, or too tall rather than too short)."""
    if getattr(n, "dimensions", None) and n.dimensions[1] > 1:
        return n.dimensions[1] / _SCALE[0]
    if n.bl_idname == 'NodeReroute':
        return 20
    if n.hide:                   # collapsed nodes grow with their socket count
        vis = max(sum(1 for s in n.inputs if s.enabled and not s.hide),
                  sum(1 for s in n.outputs if s.enabled and not s.hide))
        return max(32.0, 10.0 * vis + 6)
    if _sig(n) in _DRAWN:
        return _DRAWN[_sig(n)]
    rows = sum(1 for s in n.outputs if s.enabled and not s.hide)
    rows += sum(_rows(s) for s in n.inputs if s.enabled and not s.hide)
    return 32 + SOCK_DY * rows + 24 * _buttons(n) + _WIDGET.get(n.bl_idname, 0)


def _w(n):
    if n.bl_idname == 'NodeReroute':
        return 20
    if getattr(n, "dimensions", None) and n.dimensions[0] > 1:
        return n.dimensions[0] / _SCALE[0]
    return n.width


def _graph(tree, only=None):
    nodes = [n for n in tree.nodes if n.bl_idname != 'NodeFrame' and (only is None or n.name in only)]
    names = {n.name for n in nodes}
    preds = {k: set() for k in names}
    succs = {k: set() for k in names}
    for l in tree.links:
        a, b = l.from_node.name, l.to_node.name
        if a in names and b in names and a != b and not l.is_muted:
            preds[b].add(a)
            succs[a].add(b)
    order, seen = [], set()

    def visit(k):
        if k in seen:
            return
        seen.add(k)
        for p in sorted(preds[k]):
            visit(p)
        order.append(k)
    for n in nodes:
        visit(n.name)
    return nodes, preds, succs, order


def _is_flow(n):
    if n.bl_idname == 'NodeGroupInput':                # flow only when it feeds a flow (split ones often don't)
        return any(o.type in FLOW_TYPES and o.is_linked for o in n.outputs)
    if n.bl_idname == 'NodeGroupOutput':
        return True
    return any(s.type in FLOW_TYPES for s in list(n.inputs) + list(n.outputs) if s.enabled)


def _size(tree, names):
    """Node count without the Group Inputs: the layout makes one per cluster, so counting them would make the
    second run cluster differently from the first."""
    return sum(1 for k in names if tree.nodes[k].bl_idname != 'NodeGroupInput')


def _set_loc(n, x, y):
    if hasattr(n, "location_absolute"):
        n.location_absolute = (x, y)
    else:
        n.location = (x, y)


def _abs_loc(n):
    loc = n.location_absolute if hasattr(n, "location_absolute") else n.location
    return loc[0], loc[1]


def _corner(tree, names):
    """Top-left corner (min x, max y) of the named nodes."""
    pts = [_abs_loc(tree.nodes[k]) for k in names if tree.nodes[k].bl_idname != 'NodeFrame']
    return min(p[0] for p in pts), max(p[1] for p in pts)


def _type_label(n):
    if n.bl_idname == 'GeometryNodeStoreNamedAttribute' and not n.inputs["Name"].is_linked             and n.inputs["Name"].default_value:
        return f"Store {n.inputs['Name'].default_value}"
    if getattr(n, "node_tree", None):
        return n.node_tree.name.lstrip(".")
    return n.bl_label


def _relink(tree, link, new_from):
    """Move `link` to start at `new_from`. Removes the old link first: on a multi-input socket (Join Geometry...)
    links.new() ADDS a link instead of replacing it, which would duplicate the connection."""
    dst = link.to_socket
    tree.links.remove(link)
    return tree.links.new(new_from, dst)


def _label(tree, members, key=None):
    """Frame name: the main node's own label, else the most downstream labelled node, else the main node's type."""
    io = ('NodeGroupInput', 'NodeGroupOutput')
    flow = [k for k in members if _is_flow(tree.nodes[k]) and tree.nodes[k].bl_idname not in io]
    main = key if key in members and tree.nodes[key].bl_idname not in io else (flow[-1] if flow else members[-1])
    if tree.nodes[main].label:
        return tree.nodes[main].label
    labelled = [k for k in members if tree.nodes[k].label and tree.nodes[k].bl_idname not in io]
    if labelled:
        return tree.nodes[labelled[-1]].label
    return _type_label(tree.nodes[main])


def _merge_cycles(cl, succs):
    """Clusters that feed each other (only possible with hand-made frames) can't be laid out left to right: each
    such cycle (strongly connected component of the cluster graph) becomes one cluster, named after its biggest
    member. The sub-cluster split then rebuilds the parts inside it."""
    g = {c: set() for c in set(cl.values())}
    for k, ss in succs.items():
        for s_ in ss:
            if k in cl and s_ in cl and cl[s_] != cl[k]:
                g[cl[k]].add(cl[s_])
    index, low, on, st, comp, i = {}, {}, set(), [], {}, 0
    for root in sorted(g):                            # iterative Tarjan
        if root in index:
            continue
        index[root] = low[root] = i
        i += 1
        st.append(root)
        on.add(root)
        work = [(root, iter(sorted(g[root])))]
        while work:
            v, it = work[-1]
            w = next(it, None)
            if w is not None:
                if w not in index:
                    index[w] = low[w] = i
                    i += 1
                    st.append(w)
                    on.add(w)
                    work.append((w, iter(sorted(g[w]))))
                elif w in on:
                    low[v] = min(low[v], index[w])
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[v])
            if low[v] == index[v]:
                scc = []
                while True:
                    x = st.pop()
                    on.discard(x)
                    scc.append(x)
                    if x == v:
                        break
                if len(scc) > 1:
                    for x in scc:
                        comp[x] = scc
    if comp:
        size = {}
        for c in cl.values():
            size[c] = size.get(c, 0) + 1
        best = {c: max(comp[c], key=lambda c_: (size[c_], c_)) for c in comp}
        for k in cl:
            if cl[k] in best:
                cl[k] = best[cl[k]]


def auto_clusters(tree, only=None):
    """[(label, [node names])] in flow order."""
    nodes, preds, succs, order = _graph(tree, only)
    pos = {k: i for i, k in enumerate(order)}
    framed = {}
    for n in nodes:                                   # nested frames count as their outermost frame (the layout
        f = n.parent                                  # makes its own sub-frames again; as clusters of their own
        while f is not None and f.parent is not None:  # they would cycle with the rest of their parent)
            f = f.parent
        if f is not None:
            framed.setdefault(f.name, []).append(n.name)
    cl = {}                                           # node -> cluster key
    if framed:
        for f, ms in framed.items():
            for k in ms:
                cl[k] = "F:" + f
    seeds = [k for k in order if k not in cl and _is_flow(tree.nodes[k]) and tree.nodes[k].bl_idname != 'NodeGroupInput']
    for k in seeds:
        cl[k] = k
    cpos = {k: pos[k] for k in seeds}
    for f, ms in framed.items():
        cpos["F:" + f] = min(pos[k] for k in ms)
    # field nodes (and Group Input nodes) join the first flow consumer they feed
    for k in reversed(order):
        if k in cl:
            continue
        tgt = [cl[s] for s in succs[k] if s in cl]
        if tgt:
            cl[k] = min(tgt, key=lambda c: cpos.get(c, 0))
        else:
            cl[k] = k
            cpos[k] = pos[k]
    # Group Input links never tie clusters together (the layout gives each cluster its own Group Input)
    gin = {k for k in cl if tree.nodes[k].bl_idname == 'NodeGroupInput'}
    succs = {k: (set() if k in gin else v) for k, v in succs.items()}
    preds = {k: v - gin for k, v in preds.items()}
    _merge_cycles(cl, succs)
    # merge tiny clusters along straight geometry chains (in the order of their first node that is not a Group Input:
    # the layout splits those, so they would change the merge order on the next run)
    members = {}
    for gi in (False, True):
        for k in order:
            if (tree.nodes[k].bl_idname == 'NodeGroupInput') == gi:
                members.setdefault(cl[k], []).append(k)
    changed = True
    while changed:
        changed = False
        for c in list(members):
            if c.startswith("F:") or c not in members or _size(tree, members[c]) >= MIN_CLUSTER:
                continue
            nxt = {cl[s] for k in members[c] for s in succs[k]} - {c}
            prv = {cl[p] for k in members[c] for p in preds[k]} - {c}
            if len(nxt) == 1:
                t = next(iter(nxt))
                if not t.startswith("F:") and _size(tree, members[t]) + _size(tree, members[c]) <= MAX_MERGED:
                    for k in members[c]:
                        cl[k] = t
                    members[t] = members[c] + members[t]
                    del members[c]
                    changed = True
                    continue
            if len(prv) == 1:
                t = next(iter(prv))
                if not t.startswith("F:") and _size(tree, members[t]) + _size(tree, members[c]) <= MAX_MERGED:
                    for k in members[c]:
                        cl[k] = t
                    members[t] += members[c]
                    del members[c]
                    changed = True
    out = []
    for c, ms in sorted(members.items(), key=lambda kv: min(pos[k] for k in kv[1] if k not in gin or
                                                             all(j in gin for j in kv[1]))):
        lab = tree.nodes[c[2:]].label if c.startswith("F:") and tree.nodes[c[2:]].label else _label(tree, ms, c)
        out.append((lab, ms))
    return out


SUB_MIN = 14          # clusters bigger than this are split into sub-clusters (nested frames)
SUB_GAP_X, SUB_GAP_Y = 90, 60


def _postdom_groups(tree, ms, preds, succs):
    """Split a cluster into the parts that each feed ONE node (post-dominator subtrees), e.g. the per-slot chains
    of a repeated computation. Returns [[names]] in dependency order, or [] when nothing is worth splitting."""
    S = set(ms)
    order = list(ms)
    VS = "__sink__"
    succ_in = {k: [s for s in succs[k] if s in S] or [VS] for k in order}
    ipdom = {VS: VS}
    rpo = list(reversed(order))                       # consumers first
    idx = {VS: -1}
    for i, k in enumerate(rpo):
        idx[k] = i

    def inter(x, y):
        while x != y:
            while idx[x] > idx[y]:
                x = ipdom[x]
            while idx[y] > idx[x]:
                y = ipdom[y]
        return x
    changed = True
    while changed:
        changed = False
        for k in rpo:
            ss = [s for s in succ_in[k] if s in ipdom]
            if not ss:
                continue
            new = ss[0]
            for s in ss[1:]:
                new = inter(new, s)
            if ipdom.get(k) != new:
                ipdom[k] = new
                changed = True
    kids = {}
    for k in order:
        kids.setdefault(ipdom.get(k, VS), []).append(k)

    def subtree(k):
        out, st = [], [k]
        while st:
            x = st.pop()
            out.append(x)
            st += kids.get(x, [])
        return out
    groups, taken = [], set()

    def pick(root):
        for c in kids.get(root, []):
            t = subtree(c)
            if 3 <= _size(tree, t) <= SUB_MIN:
                groups.append(t)
                taken.update(t)
            elif _size(tree, t) > SUB_MIN:
                pick(c)
    pick(VS)
    if len(groups) < 2:
        return []
    pos = {k: i for i, k in enumerate(order)}
    out = [sorted(g, key=lambda k: pos[k]) for g in groups]
    # the remaining nodes are NOT returned as a group: they stay individual nodes between the sub-clusters
    # (as one block they would both feed and consume sub-clusters -> backward links)
    return sorted(out, key=lambda g: max(pos[k] for k in g))


def _add_reroutes(tree, ms, col, preds, succs):
    """Links that skip two or more columns inside a block get a reroute per crossed column, so they never pass behind
    nodes (a link skipping one column stays direct: its nodes are close, a reroute would only add clutter).
    Returns [(source node, source socket identifier, [(column, reroute name)])] and rebuilds preds / succs for
    the block."""
    S = set(ms)
    chains = {}
    for l in list(tree.links):
        a, b_ = l.from_node.name, l.to_node.name
        if a not in S or b_ not in S or col[b_] - col[a] <= 2 or l.from_socket.bl_idname in NO_REROUTE:
            continue
        chain = chains.setdefault((a, l.from_socket.identifier), {})
        prev = l.from_socket
        for c in range(col[a] + 1, col[b_]):
            if c not in chain:
                r = tree.nodes.new("NodeReroute")
                tree.links.new(prev, r.inputs[0])
                chain[c] = r
            prev = chain[c].outputs[0]
        _relink(tree, l, prev)
    out = [(a, sid, sorted((c, r.name) for c, r in chain.items())) for (a, sid), chain in chains.items()]
    names = S | {r for _, _, rs in out for _, r in rs}
    for k in names:                                    # keep links to nodes outside the block
        preds[k] = {q for q in preds.get(k, ()) if q not in names}
        succs[k] = {q for q in succs.get(k, ()) if q not in names}
    for l in tree.links:
        a, b_ = l.from_node.name, l.to_node.name
        if a in names and b_ in names:
            preds[b_].add(a)
            succs[a].add(b_)
    return out


def _entry_chain(tree, order, S, preds):
    """Flow nodes fed from outside S, or from such a node: the chain that enters the block. They keep the leftmost
    column they can take; everything else (fields, Group Inputs, Object Info, chains that start inside the
    block) can move right to sit next to its consumer."""
    fixed = set()
    for k in order:
        if _is_flow(tree.nodes[k]) and any(p not in S or p in fixed for p in preds[k]):
            fixed.add(k)
    return fixed


def _stack(want, wt, hs, gap=GAP_Y):
    """Tops closest to `want` (weighted least squares) that keep the column order with GAP_Y between nodes. With
    z = top + (heights and gaps above), the order constraint is just z non-increasing: pool adjacent violators."""
    off, s = [], 0.0
    for h in hs:
        off.append(s)
        s += h + gap
    pools = []                                         # [total weight, weighted mean, count]
    for t, w in zip((v + o for v, o in zip(want, off)), wt):
        pools.append([w, t, 1])
        while len(pools) > 1 and pools[-1][1] > pools[-2][1]:
            w2, t2, n2 = pools.pop()
            p = pools[-1]
            p[1] = (p[0] * p[1] + w2 * t2) / (p[0] + w2)
            p[0] += w2
            p[2] += n2
    z = [p[1] for p in pools for _ in range(p[2])]
    return [zi - o for zi, o in zip(z, off)]


def _align_rows(tree, cols, S):
    """Node tops in each column: every node moves to where its main link runs straight (the link from the node
    feeding it, a flow link if it has one, else the median of its links; a node fed by nothing in the block lines
    up with what it feeds), as close to that as the column order and gaps allow. A flow link that crosses columns
    keeps its row clear in them, so it runs straight instead of dipping under the nodes in its way. The main line
    entering or leaving the block runs along its top: a node fed a flow from outside goes to the top row, and every
    node in the columns that line crosses goes under it.
    Returns {name: top}, top row at 0."""
    ci = {k: i for i, c in enumerate(cols) for k in c}
    ins, outs, through, edge, pin = {k: [] for k in S}, {k: [] for k in S}, {}, {}, {}
    for l in tree.links:
        a, b_ = l.from_node.name, l.to_node.name
        if a == b_ or l.is_muted:
            continue
        if (a in S) != (b_ in S) and l.from_socket.type in FLOW_TYPES:
            if b_ in S:                                # (node, socket offset, columns crossed: lo < i < hi)
                edge[(b_, 'in', l.to_socket.identifier)] = (b_, _in_y(tree.nodes[b_], l.to_socket.identifier), -1,
                                                           ci[b_])
                pin[b_] = 0.0
            else:
                edge[(a, 'out', l.from_socket.identifier)] = (a, _out_y(tree.nodes[a], l.from_socket.identifier),
                                                              ci[a], len(cols))
        if a in S and b_ in S:
            na, nb = tree.nodes[a], tree.nodes[b_]
            d = _out_y(na, l.from_socket.identifier) - _in_y(nb, l.to_socket.identifier)
            flow = l.from_socket.type in FLOW_TYPES
            ins[b_].append((a, d, flow))               # straight when top[b] = top[a] - d
            outs[a].append((b_, d, flow))
            if flow and ci[b_] - ci[a] > 1:            # one row per source socket, up to its farthest target
                key = (a, l.from_socket.identifier)
                off = _out_y(na, l.from_socket.identifier)
                through[key] = (a, off, ci[a], max(ci[b_], through.get(key, (0, 0, 0, 0))[3]))
    hs = {k: _h(tree.nodes[k]) for c in cols for k in c}
    def rows(i, top):                  # only a line at the top row is the main line; lower ones just stay clear
        return ({(top[k] - off, False) for k, off, lo, hi in through.values() if lo < i < hi}
                | {(top[k] - off, top[k] > -1.0) for k, off, lo, hi in edge.values() if lo < i < hi})
    # the flow nodes are the main line, placed first; field nodes then hang from what uses them
    return _place(cols, ins, outs, hs, GAP_Y, rows, first={k for k in S if _is_flow(tree.nodes[k])}, pin=pin)


def _stack_column(c, want, wt, hs, gap, rs):
    """Tops for column c (top-down order kept) closest to `want`, around the clear rows rs: [(height, ceiling)].
    The rows are zero-height items that hold their place: every item goes in a slot between two rows, under all the
    ceilings, above the rows below its wanted middle; an item that doesn't fit in its slot moves down to the next
    one (else the stacking would move the rows instead and put it on a line)."""
    rs = sorted(rs, key=lambda r: -r[0])
    lowest = min((y for y, ceil in rs if ceil), default=None)
    first = sum(1 for y, _ in rs if lowest is not None and y >= lowest)
    slot, prev = [], first
    for k, w in zip(c, want):
        prev = max(prev, sum(1 for y, _ in rs if y > w - hs[k] * 0.5))
        slot.append(prev)
    for j in range(len(rs)):
        room = (rs[j - 1][0] if j else float('inf')) - rs[j][0]
        while True:
            inside = [n for n, s in enumerate(slot) if s == j]
            if not inside or sum(hs[c[n]] + gap for n in inside) + gap <= room:
                break
            for n in range(inside[-1], len(slot)):
                slot[n] = max(slot[n], j + 1)
    items = []
    for j in range(len(rs) + 1):
        items += [(k, w, t, hs[k]) for k, w, t, s in zip(c, want, wt, slot) if s == j]
        if j < len(rs):
            items.append((None, rs[j][0], 1e6, 0.0))
    ys = _stack([it[1] for it in items], [it[2] for it in items], [it[3] for it in items], gap)
    return {it[0]: y for it, y in zip(items, ys) if it[0] is not None}


def _place(cols, ins, outs, hs, gap, rows=None, first=(), pin=None, tol=0.0, level=False):
    """Tops for the items of `cols` (lists, left to right, each in its top-down order). ins[k] / outs[k]:
    [(other item, d, flow)], the link straight when top[target] = top[source] - d.
    Two passes, one rule each:
    1. left to right, the items of `first` (the main line) fed by a placed one, or pinned, go where the link from
       what feeds them runs straight (a flow link first; within `tol` they share its top). A `level` line with no
       pins starts at its first items, on the top row; an unpinned line otherwise hangs from its use (pass 2);
    2. right to left, every other item hangs from what it feeds (else from what feeds it): it goes where that link
       runs straight (a field link bending less than ALIGN_TOL shares the other item's top), and each column is
       stacked around the main line, which holds its place.
    A link counts by the median when there are several. rows(column index, top): [(height, ceiling)] that must stay
    clear in that column; every item goes under a ceiling. pin: {item: wanted top}. level: the `first` items run on
    one row (consecutive ones are joined even when no link joins them).
    Returns {item: top}, the highest at 0."""
    pin = pin or {}
    top = {}
    for c in cols:
        y = 0.0
        for k in c:
            top[k] = y
            y -= hs[k] + gap
    if level:
        ms = [k for c in cols for k in c if k in first]
        ins = {k: list(v) for k, v in ins.items()}
        for a, b_ in zip(ms, ms[1:]):
            if not any(x[0] == a for x in ins[b_]):
                ins[b_].append((a, 0.0, True))

    def straight(cand):
        vs = sorted(r if abs(v - r) <= tol else v for f, v, r in cand if f)
        if not vs:
            vs = sorted(r if abs(v - r) <= ALIGN_TOL else v for _, v, r in cand)
        return vs[(len(vs) - 1) // 2] if vs else None
    placed = set()
    for i, c in enumerate(cols):
        sel, want = [], []
        for k in c:
            w = pin.get(k)
            if w is None and k in first:
                w = straight([(f, top[a] - d, top[a]) for a, d, f in ins[k] if a in placed])
                if w is None and level and not pin and not any(a in first for a, _, _ in ins[k]):
                    w = top[k]                 # a level line starts at its first items, on the top row
            if w is not None:
                sel.append(k)
                want.append(w)
        if sel:
            top.update(_stack_column(sel, want, [1.0] * len(sel), hs, gap, rows(i, top) if rows else ()))
            placed.update(sel)
    done = set(placed)
    for i, c in reversed(list(enumerate(cols))):
        want, wt = [], []
        for k in c:
            if k in placed:
                want.append(top[k])
                wt.append(1e6)
                continue
            up = [(f, top[a] - d, top[a]) for a, d, f in ins[k] if a in done]
            down = [(f, top[b_] + d, top[b_]) for b_, d, f in outs[k] if b_ in done]
            # a flow branch (it passes a flow on) follows the flow that feeds it; the rest hang from their use
            branch = any(f for _, _, f in outs[k]) and any(f for f, _, _ in up)
            w = straight(up if branch or not down else down)
            want.append(top[k] if w is None else w)
            wt.append(1e-3 if w is None else 1.0)
        top.update(_stack_column(c, want, wt, hs, gap, rows(i, top) if rows else ()))
        done.update(c)
    y0 = max(top.values(), default=0.0)
    return {k: y - y0 for k, y in top.items()}


def _cluster_links(tree, blocks, cid):
    """The links between clusters, measured once: [(cluster a, cluster b, socket a below a's block top, socket b
    below b's block top, flow, drawn directly (can't take a lane), socket a's x in its block, socket b's x)]."""
    out = []
    for l in tree.links:
        a, b_ = l.from_node.name, l.to_node.name
        if a not in cid or b_ not in cid or l.is_muted or cid[a] == cid[b_]:
            continue
        i, j = cid[a], cid[b_]
        if a not in blocks[i][0] or b_ not in blocks[j][0]:
            continue
        na = tree.nodes[a]
        (ax, ay), (bx, by) = blocks[i][0][a], blocks[j][0][b_]
        out.append((i, j, ay - _out_y(na, l.from_socket.identifier), by - _in_y(tree.nodes[b_], l.to_socket.identifier),
                    l.from_socket.type in FLOW_TYPES,
                    na.bl_idname == 'NodeGroupInput' or l.from_socket.bl_idname in NO_REROUTE,
                    ax + (0.0 if na.bl_idname == 'NodeReroute' else _w(na)), bx))
    return out


def _align_blocks(xl, blocks, ccol, by_col, gap, main):
    """Tops of the cluster blocks: like _align_rows one level up, over the links between neighbouring cluster
    columns and the other links drawn directly (links that skip columns run on lanes, at no fixed height, except the
    ones _arrange can't reroute). The main chain is placed first, on one row; side clusters then hang from it.
    by_col: {column: [clusters, top to bottom]}."""
    ins, outs = {i: [] for i in ccol}, {i: [] for i in ccol}
    for i, j, sa, sb, flow, direct, _, _ in xl:
        if ccol[j] <= ccol[i] or (ccol[j] - ccol[i] > LANE_SKIP and not direct):
            continue
        ins[j].append((i, sb - sa, flow))
        outs[i].append((j, sb - sa, flow))
    return _place([list(by_col[c]) for c in sorted(by_col)], ins, outs, {i: blocks[i][2] for i in ccol}, gap,
                  first=main, tol=CL_ALIGN_TOL, level=True)


def _lane_y(ys, yts, spans, used=()):
    """Height of a lane from a socket at ys to sockets at yts: of the heights clear of the clusters it crosses
    (spans: [(bottom, top)], margins included) and LANE_GAP from the lanes already there (used), the one with the
    least vertical travel; on a tie, the one nearest the source. Straight when ys is free; in a gap between
    clusters, under them or over them otherwise (over everything is always free)."""
    blocked = [(lo, hi) for lo, hi in spans] + [(u - LANE_GAP + 0.1, u + LANE_GAP - 0.1) for u in used]
    blocked.sort()
    merged = []                                        # disjoint open intervals, bottom to top
    for lo, hi in blocked:
        if merged and lo < merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    los = [m[0] for m in merged]

    def free(y):
        n = bisect.bisect_left(los, y) - 1
        return n < 0 or not merged[n][0] < y < merged[n][1]
    cand = {ys, *yts, *(e for m in merged for e in m)}
    return min((y for y in cand if free(y)), key=lambda y: (abs(y - ys) + sum(abs(y - t) for t in yts), abs(y - ys)))


def _bend(tree, tn, ty, ly, gx, src, boxes, loc, only, trunks=None, lane=None, level=True):
    """Where a wire running level at height ly from x = gx (a lane arriving at a gap, or a direct link leaving its
    socket) turns into its target node tn (socket height ty): at the rightmost x before tn from which the drawn
    curve to the socket, and the level run up to it, pass clear of every node (boxes: (x0, x1, top, bottom)), so
    the wire stays level as long as it can and climbs only at the end.
    trunks ({gap x: [(x, low, high, lane)]}): when no bend is clear, a lane turns down or up a vertical trunk in the
    gap to the socket's height (its targets in that column share it; other lanes' trunks keep TRUNK_GAP away) if
    that row is clear to the socket. Otherwise nothing is added.
    level=False: only the bend has to be clear (a direct link: its level run crosses what the plain link crossed).
    Adds the reroutes; returns the output the target links from."""
    tx = loc[tn.name][0]
    if abs(ty - ly) < 1.0:
        return src
    near = [b for b in boxes if b[0] < tx - 1 and b[1] > gx and b[3] - 10 < max(ly, ty) and min(ly, ty) < b[2] + 10]

    def level_hit(x0, x1, y):
        return any(b[0] < x1 and x0 < b[1] and b[3] - 10 < y < b[2] + 10 for b in near)

    def curve_hit(x0, y0, x1, y1):                     # Blender's noodle: handles half the run, level
        h = (x1 - x0) * 0.5
        for k in range(1, 12):
            t = k / 12.0
            u = 1.0 - t
            x = u ** 3 * x0 + 3 * u * u * t * (x0 + h) + 3 * u * t * t * (x1 - h) + t ** 3 * x1
            y = (u ** 3 + 3 * u * u * t) * y0 + (3 * u * t * t + t ** 3) * y1
            if any(b[0] - 10 < x < b[1] + 10 and b[3] - 10 < y < b[2] + 10 for b in near):
                return True
        return False
    pts = []
    bx = tx - BEND_DX
    while bx > gx + 1 and ((level and level_hit(gx, bx, ly)) or curve_hit(bx, ly, tx, ty)):
        bx -= BEND_STEP
    if bx > gx + 1:
        pts = [(bx, ly)]
    elif trunks is not None and abs(ty - ly) > LANE_GAP and not level_hit(gx, tx - 1, ty):
        lo_y, hi_y = min(ly, ty), max(ly, ty)
        here = trunks.setdefault(gx, [])
        x = next((t[0] for t in here if t[3] == lane), None)
        for n in range(9):
            if x is not None:
                break
            c = gx + TRUNK_GAP * ((n + 1) // 2) * (1 if n % 2 else -1)
            if all(abs(c - t[0]) >= TRUNK_GAP or t[2] < lo_y or hi_y < t[1] for t in here):
                x = c
        if x is not None:
            pts = [(x, ly), (x, ty)]
    made = []
    for p in pts:
        r = tree.nodes.new("NodeReroute")
        if only is not None:
            only.add(r.name)
        loc[r.name] = p
        tree.links.new(src, r.inputs[0])
        src = r.outputs[0]
        made.append(r.name)
    if trunks is not None and len(pts) == 2 and pts[0][0] == pts[1][0] and pts[0][1] == ly:
        trunks[gx].append((pts[0][0], min(ly, ty), max(ly, ty), lane, ly, ty, made))
    return src


def _spans(by_col, top, blocks, ftop):
    """{column: [(bottom, top)]} of the clusters a lane must keep clear of, LANE_GAP around their frames.
    ftop(i): frame top above cluster i's top."""
    return {c: [(top[i] - blocks[i][2] - LANE_GAP, top[i] + ftop(i) + LANE_GAP) for i in ids]
            for c, ids in by_col.items()}


def _columns(by_col, blocks, gap_x):
    """Compact column per cluster (empty columns dropped), column x and width, for {column: [clusters]}."""
    cc, colx, colw, x = {}, [], [], 0.0
    for n, c in enumerate(c for c in sorted(by_col) if by_col[c]):
        w = max(blocks[i][1] for i in by_col[c])
        for i in by_col[c]:
            cc[i] = n
        colx.append(x)
        colw.append(w)
        x += w + gap_x
    return cc, colx, colw


def _layout_cost(xl, blocks, cc, colx, colw, top, main, ftop):
    """What a cluster arrangement costs: the length of every link between clusters, socket to socket, a link that
    skips columns running on its lane (_lane_y), vertical runs counted COST_V times (bends are harder to follow
    than straight runs), plus COST_H per unit of height. ftop: frame top above a block's top."""
    by_c = {}
    for i, c in cc.items():
        by_c.setdefault(c, []).append(i)
    sp = _spans(by_c, top, blocks, lambda i: ftop)
    total = 0.0
    for i, j, sa, sb, _, direct, axl, bxl in xl:
        ci, cj = cc[i], cc[j]
        ax = colx[ci] + (colw[ci] - blocks[i][1]) * 0.5 * (i not in main) + axl
        bx = colx[cj] + (colw[cj] - blocks[j][1]) * 0.5 * (j not in main) + bxl
        ay, by = top[i] + sa, top[j] + sb
        if cj - ci > LANE_SKIP and not direct:
            ly = _lane_y(ay, (by,), [s for c in range(ci + 1, cj) for s in sp[c]])
            total += abs(bx - ax) + COST_V * (abs(ly - ay) + abs(ly - by))
        else:
            total += abs(bx - ax) + COST_V * abs(by - ay)
    return total + COST_H * max(blocks[i][2] - top[i] for i in top)


def _improve(xl, blocks, ccol, by_col, cp, cs, main, gap_x, gap_y, ftop):
    """Move side clusters while that lowers _layout_cost: to any column between their last feeder and first
    consumer, at the top or the bottom of it (above or under the main cluster there). Every
    move is tried, the best one kept, until no move helps. Changes ccol and by_col in place."""
    def cost(bc):
        cc, colx, colw = _columns(bc, blocks, gap_x)
        top = _align_blocks(xl, blocks, cc, {cc[ids[0]]: ids for ids in bc.values() if ids}, gap_y, main)
        return _layout_cost(xl, blocks, cc, colx, colw, top, main, ftop)

    def moved(i, c2, at_top):
        bc = {c: [k for k in ids if k != i] for c, ids in by_col.items()}
        bc.setdefault(c2, [])
        bc[c2] = [i] + bc[c2] if at_top else bc[c2] + [i]
        return bc
    best = cost(by_col)
    last = max(ccol.values(), default=0)
    for _ in range(IMPROVE_PASSES):
        improved = False
        for i in sorted(ccol, key=lambda i: (ccol[i], i)):
            if i in main:
                continue
            lo = 1 + max((ccol[p] for p in cp[i]), default=-1)
            hi = min((ccol[s] for s in cs[i]), default=last + 1) - 1
            tries = []
            for c2 in range(lo, hi + 1):
                tries += [(c2, True), (c2, False)]
            pick = None
            for c2, at_top in tries:
                bc = moved(i, c2, at_top)
                if bc == by_col:
                    continue
                v = cost(bc)
                if v < best - 1.0:
                    best, pick = v, (c2, bc)
            if pick:
                ccol[i] = pick[0]
                by_col.clear()
                by_col.update(pick[1])
                improved = True
        if not improved:
            break


def _layout_block(tree, ms, preds, succs, reroutes=True):
    """Lay out one cluster at the origin; returns (locations, width, height)."""
    S = set(ms)
    col = {}
    order = [k for k in ms]                                   # ms is already topological
    for k in order:
        col[k] = 1 + max((col[p] for p in preds[k] if p in S), default=-1)
    last = max(col.values(), default=0)
    fixed = _entry_chain(tree, order, S, preds)
    for k in reversed(order):                                  # pull the rest right, toward their consumer
        if k in fixed:
            continue
        inside = [col[s] for s in succs[k] if s in S]
        if inside:
            col[k] = max(col[k], min(inside) - 1)
    # a Group Input feeding several columns: one per column, next to its consumers, showing only what they use
    for gi in [k for k in ms if _SPLIT[0] and tree.nodes[k].bl_idname == 'NodeGroupInput']:
        by_c = {}
        for l in list(tree.links):
            if l.from_node.name == gi and l.to_node.name in S and not l.is_muted:
                by_c.setdefault(col[l.to_node.name], []).append(l)
        if len(by_c) <= 1:
            continue
        for c_, ls in sorted(by_c.items())[1:]:
            ng = tree.nodes.new("NodeGroupInput")
            used = set()
            for l in ls:
                fid = l.from_socket.identifier
                b_ = l.to_node.name
                _relink(tree, l, next(o for o in ng.outputs if o.identifier == fid))
                used.add(fid)
                preds[b_].discard(gi)
                preds[b_].add(ng.name)
                succs[gi].discard(b_)
            for o in ng.outputs:
                o.hide = bool(o.identifier) and o.identifier not in used
            preds[ng.name] = set()
            succs[ng.name] = {l.to_node.name for l in tree.links if l.from_node == ng}
            S.add(ng.name)
            order.insert(0, ng.name)
            col[ng.name] = c_ - 1
        for o in tree.nodes[gi].outputs:
            o.hide = bool(o.identifier) and not o.is_linked
        col[gi] = min(by_c) - 1
    cols = [[] for _ in range(last + 1)]
    for k in order:
        cols[col[k]].append(k)
    rank = {k: (0 if _is_flow(tree.nodes[k]) else 1, i) for c in cols for i, k in enumerate(c)}
    for _ in range(4):
        for c in cols:
            for k in c:
                nb = [rank[o][1] for o in list(preds[k]) + list(succs[k]) if o in S]
                if nb:
                    rank[k] = (rank[k][0], sum(nb) / len(nb))
            c.sort(key=lambda k: rank[k])
            for i, k in enumerate(c):
                rank[k] = (rank[k][0], float(i))
    top = _align_rows(tree, cols, S)
    chains = _add_reroutes(tree, order, col, preds, succs) if reroutes else []
    rcols = {c for _, _, rs in chains for c, _ in rs}
    x, H = 0.0, 0.0
    loc, colx, colw, occ = {}, [], [], []
    for ci, c in enumerate(cols):
        w = max((_w(tree.nodes[k]) for k in c), default=20.0 if ci in rcols else 0.0)
        colx.append(x)
        colw.append(w)
        occ.append([])
        if not w:
            continue
        for k in c:
            y, h = top[k], _h(tree.nodes[k])
            loc[k] = (x, y)
            occ[ci].append((y - h, y))
            H = max(H, h - y + GAP_Y)
        x += w + GAP_X

    # a chain runs straight at the height of its source socket, or at the nearest height that is free in every
    # column it crosses (one bend down at the start instead of a zigzag)
    def free(y, cs):
        return all(not (lo - 14 < y < hi + 14) for c in cs for lo, hi in occ[c])

    def src_y(ch):
        return min(loc[ch[0]][1] - _out_y(tree.nodes[ch[0]], ch[1]), -10.0)

    def tgt_key(ch):                         # chains that must bend take rows in the order of their targets
        ls = tree.nodes[ch[2][-1][1]].outputs[0].links
        if not ls or ls[0].to_node.name not in loc:
            return (0.0, 0)
        t = ls[0].to_socket
        vis = [i for i in t.node.inputs if i.enabled and not i.hide]
        return (-loc[t.node.name][1], vis.index(t) if t in vis else 0)

    def place(ch, y):
        for c, r in ch[2]:
            loc[r] = (colx[c] + colw[c] * 0.5, y)
            occ[c].append((y - 4, y + 4))
    bent = []
    for ch in sorted(chains, key=lambda ch: -src_y(ch)):
        if free(src_y(ch), [c for c, _ in ch[2]]):
            place(ch, src_y(ch))
        else:
            bent.append(ch)
    for ch in sorted(bent, key=tgt_key):
        cs = [c for c, _ in ch[2]]
        y0 = y = src_y(ch)
        for i in range(1, 400):
            if free(y, cs):
                break
            d = 11.0 * ((i + 1) // 2) * (1 if i % 2 else -1)
            y = min(y0 - d, -10.0)
        place(ch, y)
    for ch in chains:
        H = max(H, -loc[ch[2][0][1]][1] + 20)
    return loc, max(x - GAP_X, 0.0), H


def _split_group_inputs(tree, groups):
    """One Group Input per group (list of node names), showing only the sockets that group uses.
    Returns the groups with the new Group Input nodes added."""
    gid = {k: i for i, g in enumerate(groups) for k in g}
    for gi in [tree.nodes[k] for g in groups for k in g if tree.nodes[k].bl_idname == 'NodeGroupInput']:
        by_g = {}
        for l in list(tree.links):
            if l.from_node == gi and l.to_node.name in gid:
                by_g.setdefault(gid[l.to_node.name], []).append(l)
        if len(by_g) <= 1:
            continue
        home = gid.get(gi.name)
        for g_i, ls in by_g.items():
            if g_i == home:
                continue
            ng = tree.nodes.new("NodeGroupInput")
            used = set()
            for l in ls:
                fid = l.from_socket.identifier
                _relink(tree, l, next(o for o in ng.outputs if o.identifier == fid))
                used.add(fid)
            for o in ng.outputs:
                o.hide = bool(o.identifier) and o.identifier not in used
            groups[g_i].insert(0, ng.name)
            gid[ng.name] = g_i
        for o in gi.outputs:
            o.hide = bool(o.identifier) and not o.is_linked
    return groups


def _refresh_graph(tree, ms, preds, succs, only):
    """Rebuild preds / succs in place after Group Inputs were split; returns the new topological positions."""
    if only is not None:
        only.update(ms)                                # the new Group Inputs belong to the laid-out nodes
    nodes_, preds2, succs2, order_ = _graph(tree, only)
    for k in nodes_:
        preds.setdefault(k.name, set())
        succs.setdefault(k.name, set())
    for k, v in preds2.items():
        preds[k] = v
    for k, v in succs2.items():
        succs[k] = v
    return {k: i for i, k in enumerate(order_)}


def _layout_steps(tree, steps, preds, succs, only, frames):
    """A big cluster laid out like a tree of its own: each step [(label, names)] in its own sub-frame, the steps in
    columns along the cluster's main chain, with lanes for the links that skip steps."""
    groups = _split_group_inputs(tree, [list(g) for _, g in steps])
    po = _refresh_graph(tree, [k for g in groups for k in g], preds, succs, only)
    steps = [(lab, sorted(g, key=lambda k: po[k])) for (lab, _), g in zip(steps, groups)]
    flow = [k for g in groups for k in g if _is_flow(tree.nodes[k]) and tree.nodes[k].bl_idname != 'NodeGroupInput']
    sink = max(flow, key=lambda k: po[k]) if flow else None
    loc, w, h, specs, _, _ = _arrange(tree, steps, preds, succs, po, only, frames, SUB_GAP_X, SUB_GAP_Y + 30, sink)
    top = max((y for _, y in loc.values()), default=0.0)
    if top > 0:                                        # lanes run above the steps: the cluster starts at the top lane
        loc = {k: (x, y - top) for k, (x, y) in loc.items()}
        h += top
    return loc, w, h, specs


def _layout_region(tree, ms, preds, succs, only=None, frames=True):
    """A cluster: one block, or (when big) a nested layout. A big cluster made of several steps (typically a kept
    frame) is laid out like a tree of its own (_layout_steps); otherwise each sub-cluster (post-dominator subtree)
    is one big item among the remaining nodes, in its own nested frame. Every link still goes left to right.
    Returns (locations, width, height, [(sub-frame label, member names, nested sub-frames)])."""
    if _size(tree, ms) > SUB_MIN:
        steps = auto_clusters(tree, set(ms))
        if sum(1 for _, g in steps if _size(tree, g) >= 3) >= 2:
            return _layout_steps(tree, steps, preds, succs, only, frames)
    subs = _postdom_groups(tree, ms, preds, succs) if _size(tree, ms) > SUB_MIN else []
    subs = [g for g in subs if _size(tree, g) >= 3 and len(g) < len(ms)]
    if len(subs) < 2:
        loc, w, h = _layout_block(tree, ms, preds, succs)
        return loc, w, h, []
    rest_ = [k for k in ms if not any(k in g for g in subs)]
    groups_ = _split_group_inputs(tree, [list(g) for g in subs] + [rest_])
    subs, rest_ = groups_[:-1], groups_[-1]
    ms = [k for g in groups_ for k in g]
    po = _refresh_graph(tree, ms, preds, succs, only)
    subs = [sorted(g, key=lambda k: po[k]) for g in subs]
    ms = sorted(ms, key=lambda k: po[k])
    S = set(ms)
    item_of = {}
    for i, g in enumerate(subs):
        for k in g:
            item_of[k] = ("g", i)
    for k in ms:
        item_of.setdefault(k, ("n", k))
    blocks = {("g", i): _layout_block(tree, g, preds, succs) for i, g in enumerate(subs)}
    for it, (bl, _, _) in blocks.items():             # reroutes made inside a sub-cluster belong to it
        for k in bl:
            item_of.setdefault(k, it)
    items = list(dict.fromkeys(item_of[k] for k in ms))
    ip = {it: set() for it in items}
    for k in list(item_of):
        for pk in preds.get(k, ()):
            if pk in item_of and item_of[pk] != item_of[k]:
                ip[item_of[k]].add(item_of[pk])
    # longest-path columns over the contracted graph (Kahn; ms is topological so cycles cannot occur)
    col, done, topo = {}, set(), []
    while len(done) < len(items):
        ready = [it for it in items if it not in done and not (ip[it] - done)]
        if not ready:
            ready = [next(it for it in items if it not in done)]
        for it in ready:
            col[it] = 1 + max((col[q] for q in ip[it] if q in col), default=-1)
            done.add(it)
            topo.append(it)
    # pull the items off the entry chain right, toward their consumer (as in _layout_block)
    fixed = _entry_chain(tree, ms, S, preds)
    isucc = {it: set() for it in items}
    for it, ps in ip.items():
        for q in ps:
            isucc[q].add(it)
    for it in reversed(topo):
        if any(k in fixed for k in ([it[1]] if it[0] == "n" else subs[it[1]])):
            continue
        if isucc[it]:
            col[it] = max(col[it], min(col[s] for s in isucc[it]) - 1)

    def size(it):
        if it[0] == "g":
            return blocks[it][1], blocks[it][2]
        n = tree.nodes[it[1]]
        return _w(n), _h(n)
    ncol = max(col.values()) + 1
    colw = [0.0] * ncol
    for it in items:
        colw[col[it]] = max(colw[col[it]], size(it)[0])
    xs, x = [], 0.0
    for c in range(ncol):
        xs.append(x)
        x += colw[c] + SUB_GAP_X
    loc, ys, nested, H = {}, {}, [], 0.0
    for it in items:
        c = col[it]
        y = ys.get(c, 0.0)
        w_, h_ = size(it)
        if it[0] == "g":
            for k, (lx, ly) in blocks[it][0].items():
                loc[k] = (xs[c] + lx, y + ly)
            nested.append((_label(tree, subs[it[1]], subs[it[1]][-1]), list(blocks[it][0]), []))
            ys[c] = y - h_ - SUB_GAP_Y - 30
        else:
            loc[it[1]] = (xs[c], y)
            ys[c] = y - h_ - GAP_Y
        H = max(H, -ys[c])
    return loc, max(x - SUB_GAP_X, 0.0), H, nested


def _dissolve_reroutes(tree, only=None):
    """Replace every reroute chain by direct links (planned first by names / identifiers, then applied)."""
    rr = {n.name for n in tree.nodes if n.bl_idname == 'NodeReroute' and (only is None or n.name in only)}
    if not rr:
        return

    def source(sock):                        # real output socket feeding `sock` through reroutes
        while sock.links:
            fs = sock.links[0].from_socket
            if fs.node.name in rr:
                sock = fs.node.inputs[0]
                continue
            return fs
        return None
    plan = set()
    for n in tree.nodes:
        if n.name in rr:
            continue
        for s_ in n.inputs:
            for l in s_.links:
                if l.from_node.name in rr:
                    src = source(l.from_node.inputs[0])
                    if src is not None:
                        plan.add((src.node.name, src.identifier, n.name, s_.identifier))
    for nm_ in rr:
        tree.nodes.remove(tree.nodes[nm_])
    for fn, fi, tn, ti in plan:
        fs = next(o for o in tree.nodes[fn].outputs if o.identifier == fi)
        ts = next(i for i in tree.nodes[tn].inputs if i.identifier == ti)
        tree.links.new(fs, ts)


def _thin_reroutes(tree, only=None):
    """Remove the reroutes in the middle of a straight row: a reroute at the height of what feeds it, feeding only
    reroutes on the same row, adds nothing (only the ones where the line bends are kept)."""
    def y_of(n):
        return n.location_absolute.y if hasattr(n, "location_absolute") else n.location.y
    changed = True
    while changed:
        changed = False
        for nm in [n.name for n in tree.nodes if n.bl_idname == 'NodeReroute' and (only is None or n.name in only)]:
            r = tree.nodes.get(nm)
            if r is None or len(r.inputs[0].links) != 1 or not r.outputs[0].links:
                continue
            src = r.inputs[0].links[0].from_socket
            y = y_of(r)
            sy = y_of(src.node) - _out_y(src.node, src.identifier)
            outs = r.outputs[0].links
            if abs(sy - y) > 1 or any(l.to_node.bl_idname != 'NodeReroute' or abs(y_of(l.to_node) - y) > 1 for l in outs):
                continue
            fn, fi = src.node.name, src.identifier          # by name: socket references go stale on removal
            dsts = [l.to_node.name for l in outs]
            tree.nodes.remove(r)
            fs = next(o for o in tree.nodes[fn].outputs if o.identifier == fi)
            for d in dsts:
                tree.links.new(fs, tree.nodes[d].inputs[0])
            changed = True


def _snap_to_grid(tree, only=None):
    """Put the nodes on the editor's snapping grid, so moving one with snapping on doesn't jump it. Socket rows aren't
    on the grid, so a straight link can't stay exactly straight: a node takes the grid line next to it (above or below)
    that best follows the shift of the node feeding it on a straight link, so links stay close to straight and
    shifts don't add up along a chain. Nodes that end up too close to the node above them move down by whole steps.
    Reroutes move with what feeds them."""
    order = _graph(tree, only)[3]
    dy, real = {}, []
    for k in order:
        n = tree.nodes[k]
        if n.bl_idname == 'NodeReroute':
            continue
        x, y = _abs_loc(n)
        lead = None
        for s_ in n.inputs:
            for l in s_.links:
                p = l.from_node
                if p.name not in dy:
                    continue
                py = _abs_loc(p)[1] - dy[p.name]               # where p was before it was snapped
                gap = abs(py - _out_y(p, l.from_socket.identifier) - (y - _in_y(n, s_.identifier)))
                if gap < 1 and (lead is None or l.from_socket.type in FLOW_TYPES):
                    lead = p.name
        lo = (y // GRID) * GRID
        want = y + (dy[lead] if lead else 0.0)
        ny = min((lo, lo + GRID), key=lambda g: (abs(g - want), -g))
        dy[k] = ny - y
        _set_loc(n, round(x / GRID) * GRID, ny)
        real.append(n)
    placed = []                                        # top to bottom: push each node under the ones it would touch
    for n in sorted(real, key=lambda n: -_abs_loc(n)[1]):
        x, y = _abs_loc(n)
        w = _w(n)
        moved = True
        while moved:
            moved = False
            for px, py, pw, ph in placed:
                if px < x + w and x < px + pw and py - ph - MIN_CLEAR < y <= py + 1e-3:
                    ny = ((py - ph - MIN_CLEAR) // GRID) * GRID
                    dy[n.name] += ny - y
                    y, moved = ny, True
        _set_loc(n, x, y)
        placed.append((x, y, w, _h(n)))
    for k in order:
        n = tree.nodes[k]
        if n.bl_idname == 'NodeReroute':
            src = n.inputs[0].links[0].from_node.name if n.inputs[0].links else None
            dy[k] = dy.get(src, 0.0)
            x, y = _abs_loc(n)
            _set_loc(n, x, y + dy[k])


def _drop_frames(tree, only=None):
    """Remove the frames (only=None), or take the `only` nodes out of their frames and remove the frames left empty."""
    touched = set()
    if only is not None:
        for n in tree.nodes:
            if n.name in only and n.bl_idname != 'NodeFrame':
                f = n.parent
                while f is not None:
                    touched.add(f.name)
                    f = f.parent
                n.parent = None
    while True:
        empty = [f for f in tree.nodes if f.bl_idname == 'NodeFrame'
                 and (only is None or (f.name in touched and not any(n.parent == f for n in tree.nodes)))]
        if not empty:
            return
        for f in empty:
            for n in tree.nodes:
                if n.parent == f:
                    n.parent = None
            tree.nodes.remove(f)


def _hide_unused_inputs(tree, only=None):
    """Group Input nodes show only their linked sockets (the empty extension socket stays)."""
    for n in tree.nodes:
        if n.bl_idname == 'NodeGroupInput' and (only is None or n.name in only):
            for o in n.outputs:
                o.hide = bool(o.identifier) and not o.is_linked


def _join_group_inputs(tree, only=None):
    """Merge the Group Inputs into one (the one with the most links), so the layout splits them again the same way
    on every run: a split left by an earlier run would change the clusters the next run finds."""
    gis = sorted((n for n in tree.nodes if n.bl_idname == 'NodeGroupInput' and (only is None or n.name in only)),
                 key=lambda n: (-sum(len(o.links) for o in n.outputs), n.name))
    for n in gis[1:]:
        for o in n.outputs:
            for l in list(o.links):
                muted = l.is_muted
                _relink(tree, l, next(x for x in gis[0].outputs if x.identifier == o.identifier)).is_muted = muted
        tree.nodes.remove(n)
    if len(gis) > 1:                   # out of its frame: it joins the cluster of what it feeds, whichever one was kept
        gis[0].parent = None


def _drop_unlinked_inputs(tree, only=None):
    """Group Input nodes with no links do nothing: remove them, keeping one if the tree would have none."""
    gis = [n for n in tree.nodes if n.bl_idname == 'NodeGroupInput']
    dead = [n for n in gis if (only is None or n.name in only) and not any(o.is_linked for o in n.outputs)]
    if len(dead) == len(gis):
        dead = dead[1:]
    for n in dead:
        tree.nodes.remove(n)


def _depth(specs):
    """Nesting depth of frame specs [(label, names, nested specs)]."""
    return 1 + max(_depth(kids) for _, _, kids in specs) if specs else 0


def _make_frames(tree, specs, parent, size, parent_of):
    """Create the frames of `specs` inside `parent`; parent_of[name] = the innermost frame of each node."""
    for lab, names, kids in specs:
        f = tree.nodes.new("NodeFrame")
        f.label = lab
        f.label_size = size
        f.parent = parent
        for k in names:
            parent_of[k] = f
        _make_frames(tree, kids, f, 12, parent_of)


def _arrange(tree, clusters, preds, succs, pos, only, frames, gap_x, gap_y, sink):
    """Lay clusters [(label, [names in topological order])] out at the origin: each cluster a block (_layout_region),
    blocks in dependency columns, the main chain (ending at the cluster of `sink`) on the top row, links that skip
    columns on lanes above. Returns (locations, width, height, frame specs [(label, names, nested specs)],
    main chain length, lane count). Frames are not created here, so a cluster can arrange its own steps."""
    cid = {k: i for i, (_, ms) in enumerate(clusters) for k in ms}
    blocks = [_layout_region(tree, ms, preds, succs, only, frames) for _, ms in clusters]
    for i, bl in enumerate(blocks):                         # reroutes created inside a cluster belong to it
        for k in bl[0]:
            cid.setdefault(k, i)
    # cluster graph
    cp = {i: set() for i in range(len(clusters))}
    for k in cid:
        for p in preds.get(k, ()):
            if p in cid and cid[p] != cid[k]:
                cp[cid[k]].add(cid[p])
    # cluster columns in dependency order (Kahn), so every link goes left -> right; a cycle (possible only with
    # hand-made frames) is broken at the cluster whose first node comes earliest
    first = {}                                      # first node that is not a Group Input (those are split per cluster)
    for i, (_, ms) in enumerate(clusters):
        first[i] = min((pos[k] for k in ms if tree.nodes[k].bl_idname != 'NodeGroupInput'),
                       default=min(pos[k] for k in ms))
    left = {i: set(cp[i]) for i in range(len(clusters))}
    ccol, done = {}, set()
    while len(done) < len(clusters):
        ready = [i for i in left if i not in done and not (left[i] - done)]
        if not ready:
            ready = [min((i for i in left if i not in done), key=lambda i: first[i])]
        for i in sorted(ready, key=lambda i: first[i]):
            ccol[i] = 1 + max((ccol[p] for p in cp[i] if p in ccol), default=-1)
            done.add(i)
    # pull each cluster right, to the column before its first consumer: clusters with no inputs of their own
    # (Collection Info, Object Info...) would otherwise sit in column 0 and send links across the whole tree.
    # Inside a cluster, the steps on the chain that enters it stay at the entry.
    fixed = _entry_chain(tree, sorted((k for _, ms in clusters for k in ms), key=lambda k: pos[k]), set(cid), preds)
    cs = {i: set() for i in range(len(clusters))}
    for i, ps in cp.items():
        for p in ps:
            cs[p].add(i)
    for i in sorted(ccol, key=lambda i: -ccol[i]):
        if any(k in fixed for k in clusters[i][1]):
            continue
        nxt = [ccol[s] for s in cs[i] if ccol[s] > ccol[i]]
        if nxt:
            ccol[i] = min(nxt) - 1
    # main chain: the longest chain of clusters linked by flow (Geometry / Shader) links ending at the sink. Over
    # field links it would follow a cluster that only feeds a value while the geometry comes from another one.
    fp = {i: set() for i in range(len(clusters))}
    for l in tree.links:
        a, b_ = l.from_node.name, l.to_node.name
        if a in cid and b_ in cid and cid[a] != cid[b_] and not l.is_muted and l.from_socket.type in FLOW_TYPES:
            fp[cid[b_]].add(cid[a])
    depth = {}
    for i in sorted(ccol, key=lambda i: (ccol[i], first[i])):
        depth[i] = 1 + max((depth[p] for p in fp[i] if p in depth and ccol[p] < ccol[i]), default=0)
    main = set()
    if sink in cid:
        cur = cid[sink]
        while cur not in main:                      # clusters need not be convex: guard against cycles
            main.add(cur)
            flow_p = [p for p in fp[cur] if p not in main]
            if not flow_p:
                break
            cur = max(flow_p, key=lambda p: (depth.get(p, 0), ccol[p]))
    by_col = {}
    for i in range(len(clusters)):
        by_col.setdefault(ccol[i], []).append(i)
    for ids in by_col.values():
        ids.sort(key=lambda i: (i not in main, first[i]))
    xl = _cluster_links(tree, blocks, cid)
    _improve(xl, blocks, ccol, by_col, cp, cs, main, gap_x, gap_y, FRAME_TOP if frames else 0.0)
    ccol, colx, colw = _columns(by_col, blocks, gap_x)
    by_col = {ccol[ids[0]]: ids for ids in by_col.values() if ids}
    ncol, x = len(colx), (colx[-1] + colw[-1] + gap_x if colx else 0.0)
    top = _align_blocks(xl, blocks, ccol, by_col, gap_y, main)
    def ftop(i):
        return FRAME_TOP + SUB_FRAME_TOP * _depth(blocks[i][3]) if frames and len(clusters[i][1]) > 1 else 0.0
    ox = {i: colx[c] + (colw[c] - blocks[i][1]) * 0.5 * (i not in main) for c, ids in by_col.items() for i in ids}
    if _V2[0]:                                          # no shared column width: a box starts right after its
        done_ = []                                      # feeders and after the boxes beside it (same height)
        for i in sorted(ox, key=lambda i: (ccol[i], i)):
            yb, yt = top[i] - blocks[i][2] - gap_y, top[i] + ftop(i) + gap_y
            ox[i] = max((ox[j] + blocks[j][1] + gap_x for j in done_ if ccol[j] < ccol[i]
                         and (j in cp[i] or (top[j] - blocks[j][2] < yt and yb < top[j] + ftop(j)))), default=0.0)
            done_.append(i)
    # a side cluster sits against what uses it: it slides right, up to a cluster gap before its nearest
    # consumer, as far as it fits clear of the other clusters, so the eye travels less between them. It keeps
    # its column for the lanes (which also keep clear of it in the columns it now reaches into).
    def blockers(i, x, y):
        x1, yb, yt = x + blocks[i][1], y - blocks[i][2], y + ftop(i)
        return [j for j in ox if j != i and x < ox[j] + blocks[j][1] + gap_x and ox[j] - gap_x < x1
                and yb < top[j] + ftop(j) + gap_y and top[j] - blocks[j][2] - gap_y < yt]
    floor = min((top[i] - blocks[i][2] for i in ox), default=0.0) - gap_y      # the band the lanes under it use
    low = floor + gap_y

    def cost_at(i, x, y):                               # _layout_cost of the links of cluster i, placed at x, y
        c = COST_H * max(0.0, low - (y - blocks[i][2]))
        for a_, b2, sa, sb, _, _, axl, bxl in xl:
            if i in (a_, b2):
                ax, ay = (x, y) if a_ == i else (ox[a_], top[a_])
                bx, by = (x, y) if b2 == i else (ox[b2], top[b2])
                c += abs(bx + bxl - ax - axl) + COST_V * abs(by + sb - ay - sa)
        return c
    slid = []
    for i in sorted(ox, key=lambda i: (-ccol[i], i)):
        if i in main or not cs[i]:
            continue
        sx = min(ox[s] for s in cs[i]) - gap_x - blocks[i][1]
        sy = top[i]
        while sx > ox[i] + 1:
            sy = top[i]                                 # drop under what is in the way, within the floor
            for _ in range(len(ox)):
                b = blockers(i, sx, sy)
                if not b:
                    break
                sy = min(top[j] - blocks[j][2] - gap_y - ftop(i) for j in b)
            if not blockers(i, sx, sy) and sy - blocks[i][2] >= floor:
                break
            sx -= BEND_STEP
        if sx > ox[i] + 1 and cost_at(i, sx, sy) < cost_at(i, ox[i], top[i]):
            ox[i], top[i] = sx, sy
            slid.append(i)
    loc, specs, H = {}, [], 0.0
    for c, ids in by_col.items():
        for i in ids:
            bl, w, h, nested = blocks[i]
            oy = top[i]
            for k, (lx, ly) in bl.items():
                loc[k] = (ox[i] + lx, oy + ly)
            if len(clusters[i][1]) > 1:
                specs.append((clusters[i][0], list(bl), nested))
            H = max(H, h - oy)
    # links that skip cluster columns run on lanes, through reroutes in the gaps. One lane per source socket (its
    # far targets branch off it). Shortest jumps first, each lane runs straight at its source's height when that is
    # clear of the clusters it crosses and of the lanes already there, else at the clear height nearest its ends
    # (_lane_y): in a gap between clusters, under them, or over them.
    if _V2[0]:                                          # steps mode: wires are routed once, on the finished
        width = max(ox[i] + blocks[i][1] for i in ox)   # layout (_route)
        return loc, width, H, specs, len(main), 0
    else:
        gapx = [colx[c] - gap_x * 0.5 for c in range(ncol)]
    by_src = {}
    for l in list(tree.links):
        a, b_ = l.from_node.name, l.to_node.name
        if (a not in cid or b_ not in cid or tree.nodes[a].bl_idname == 'NodeGroupInput'
                or l.from_socket.bl_idname in NO_REROUTE):
            continue
        if ccol[cid[b_]] - ccol[cid[a]] > LANE_SKIP:
            by_src.setdefault((a, l.from_socket.identifier), []).append(l)
    jobs = []
    for (a, sid), ls in by_src.items():
        lo, hi = ccol[cid[a]] + 1, max(ccol[cid[l.to_node.name]] for l in ls)
        jobs.append((hi - lo, lo, a, sid, ls))
    sp = _spans(by_col, top, blocks, ftop)
    if _V2[0]:                                          # a lane through column c keeps clear of every box there
        for i in ox:
            for c in range(ncol):
                hi_x = gapx[c + 1] if c + 1 < ncol else float('inf')
                if c != ccol[i] and ox[i] < hi_x and gapx[c] < ox[i] + blocks[i][1]:
                    sp.setdefault(c, []).append((top[i] - blocks[i][2] - LANE_GAP, top[i] + ftop(i) + LANE_GAP))
    for i in (() if _V2[0] else slid):
        for c in range(ncol):
            if c != ccol[i] and ox[i] < colx[c] + colw[c] and colx[c] - gap_x < ox[i] + blocks[i][1]:
                sp.setdefault(c, []).append((top[i] - blocks[i][2] - LANE_GAP, top[i] + ftop(i) + LANE_GAP))

    def sock_y(n, ident, out):
        if n.bl_idname == 'NodeReroute':
            return loc[n.name][1]
        return loc[n.name][1] - (_out_y(n, ident) if out else _in_y(n, ident))
    boxes = [(lx, lx + _w(tree.nodes[k]), ly_, ly_ - _h(tree.nodes[k]))      # every node, for the bends
             for k, (lx, ly_) in loc.items() if tree.nodes[k].bl_idname != 'NodeReroute']
    trunks = {}
    used = {}                                              # gap -> heights of the lanes through it
    ys = set()
    for _, lo, a, sid, ls in sorted(jobs, key=lambda j: (j[0], j[1], j[2], j[3])):
        hi = max(ccol[cid[l.to_node.name]] for l in ls)
        ly = _lane_y(sock_y(tree.nodes[a], sid, True),
                     [sock_y(l.to_node, l.to_socket.identifier, False) for l in ls],
                     [s_ for c in range(lo, hi) for s_ in sp.get(c, ())],
                     [y_ for g in range(lo, hi + 1) for y_ in used.get(g, ())])
        for g in range(lo, hi + 1):
            used.setdefault(g, []).append(ly)
        ys.add(round(ly))
        prev = next(o for o in tree.nodes[a].outputs if o.identifier == sid)
        chain = {}
        for c in range(lo, hi + 1):
            r = tree.nodes.new("NodeReroute")
            if only is not None:
                only.add(r.name)
            loc[r.name] = (gapx[c], ly)
            tree.links.new(prev, r.inputs[0])
            prev = chain[c] = r.outputs[0]
        ncb = {}
        for l in ls:
            ncb[ccol[cid[l.to_node.name]]] = ncb.get(ccol[cid[l.to_node.name]], 0) + 1
        for l in ls:
            cb = ccol[cid[l.to_node.name]]
            _relink(tree, l, _bend(tree, l.to_node, sock_y(l.to_node, l.to_socket.identifier, False), ly, gapx[cb],
                                   chain[cb], boxes, loc, only, trunks if ncb[cb] > 1 else None, (a, sid)))
    # trunks that share a gap, left to right in the order with the fewest crossings: a trunk's branches run right,
    # across the trunks right of it, and a lane runs to its trunk across the trunks left of it
    for here in trunks.values():
        tl = {}
        for tx_, lo_y, hi_y, lane, ly, ty, made in here:
            e = tl.setdefault(lane, [tx_, lo_y, hi_y, ly, [], []])
            e[1], e[2] = min(e[1], lo_y), max(e[2], hi_y)
            e[4].append(ty)
            e[5] += made
        slots = sorted({e[0] for e in tl.values()})
        if len(tl) < 2 or len(tl) > 5 or len(slots) < len(tl):
            continue

        def crossings(order):
            n = 0
            for p_, a_ in enumerate(order):
                for b2 in order[p_ + 1:]:
                    A, B = tl[a_], tl[b2]
                    n += sum(1 for y in A[4] if B[1] < y < B[2]) + (A[1] < B[3] < A[2])
            return n
        now = sorted(tl, key=lambda k: tl[k][0])
        best = min(itertools.permutations(now), key=lambda o: (crossings(o), o != tuple(now)))
        for k, sx in zip(best, slots):
            for r in tl[k][5]:
                loc[r] = (sx, loc[r][1])
    # a long direct link between clusters that climbs or drops a lot runs level from its socket and bends late too
    for l in list(tree.links):
        na, nb = l.from_node, l.to_node
        if (na.name not in cid or nb.name not in cid or cid[na.name] == cid[nb.name] or l.is_muted
                or na.bl_idname in ('NodeReroute', 'NodeGroupInput') or nb.bl_idname == 'NodeReroute'
                or l.from_socket.bl_idname in NO_REROUTE):
            continue
        sx, sy = loc[na.name][0] + _w(na), sock_y(na, l.from_socket.identifier, True)
        ty = sock_y(nb, l.to_socket.identifier, False)
        if loc[nb.name][0] - sx < DIRECT_BEND or abs(ty - sy) < 2 * LANE_GAP:
            continue
        out = _bend(tree, nb, ty, sy, sx, l.from_socket, boxes, loc, only, level=False)
        if out is not l.from_socket:
            _relink(tree, l, out)
    return loc, max(x - gap_x, 0.0), H, specs, len(main), len(ys)


def _route(tree, only=None):
    """Wires on the finished layout (steps mode). A link whose drawn curve passes behind other nodes runs level from
    its socket and turns into its target as late as the turn is clear (BEND_DX before it, or left of what is in the
    way). The links of one output share that level run, each branching off where it turns. When the socket's height
    is blocked, the run takes the clear height nearest its ends (_lane_y), turning off the socket as early as that
    is clear, but only for links of DIRECT_BEND or more: a short link stays direct rather than dip. A reroute is
    kept only if the routed path passes behind fewer nodes than the plain link. Returns the number of runs."""
    rects = []
    for n in tree.nodes:
        if n.bl_idname in ('NodeFrame', 'NodeReroute'):
            continue
        x, y = _abs_loc(n)
        rects.append((x, x + _w(n), y, y - _h(n), n.name))
    m = 10.0

    def behind(pts, skip):                              # nodes behind the curves through pts (Blender's noodle:
        hit = set()                                     # level handles, half the run long)
        for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
            near = [r for r in rects if r[4] not in skip and r[0] - m < max(x0, x1) and min(x0, x1) < r[1] + m
                    and r[3] - m < max(y0, y1) and min(y0, y1) < r[2] + m]
            if not near:
                continue
            h = (x1 - x0) * 0.5
            for k in range(1, 16):
                t = k / 16.0
                u = 1.0 - t
                x = u ** 3 * x0 + 3 * u * u * t * (x0 + h) + 3 * u * t * t * (x1 - h) + t ** 3 * x1
                y = (u ** 3 + 3 * u * u * t) * y0 + (3 * u * t * t + t ** 3) * y1
                hit.update(r[4] for r in near if r[0] - m < x < r[1] + m and r[3] - m < y < r[2] + m)
        return hit

    def out_pt(n, ident):
        x, y = _abs_loc(n)
        return x + _w(n), y - _out_y(n, ident)

    def in_pt(n, ident):
        x, y = _abs_loc(n)
        return x, y - _in_y(n, ident)
    by_src = {}
    for l in tree.links:
        a, b_ = l.from_node, l.to_node
        if (l.is_muted or a.bl_idname in ('NodeReroute', 'NodeGroupInput') or b_.bl_idname == 'NodeReroute'
                or l.from_socket.bl_idname in NO_REROUTE
                or (only is not None and (a.name not in only or b_.name not in only))):
            continue
        by_src.setdefault((a.name, l.from_socket.identifier), []).append(l)
    jobs = []
    for (a, sid), ls in by_src.items():
        sx, sy = out_pt(tree.nodes[a], sid)
        ts = []
        for l in ls:
            tx, ty = in_pt(l.to_node, l.to_socket.identifier)
            if tx - sx < 2 * BEND_DX:
                continue
            d = behind([(sx, sy), (tx, ty)], {a, l.to_node.name})
            if d:
                ts.append((tx, ty, l, d))
        if ts:
            jobs.append((max(t[0] for t in ts) - sx, a, sx, sy, ts))
    segs, runs = [], 0
    for _, a, sx, sy, ts in sorted(jobs, key=lambda j: (j[0], j[1])):
        x_end = max(t[0] for t in ts)
        skip = {a} | {t[2].to_node.name for t in ts}
        spans = [(r[3] - m, r[2] + m) for r in rects if r[4] not in skip and r[0] < x_end - BEND_DX and sx < r[1]]
        used = [y for x0, x1, y in segs if x0 < x_end and sx < x1]
        ly = _lane_y(sy, [t[1] for t in ts], spans, used)
        x1 = sx
        if abs(ly - sy) > 1.0:
            if x_end - sx < DIRECT_BEND:
                continue
            x1 = sx + BEND_DX                           # off the socket as early as the turn is clear
            while x1 < x_end - BEND_DX and behind([(sx, sy), (x1, ly)], {a}):
                x1 += BEND_STEP
        plan = []
        for tx, ty, l, d in sorted(ts, key=lambda t: t[0]):
            bx = tx - BEND_DX
            while bx > x1 + 1 and behind([(bx, ly), (tx, ty)], {l.to_node.name}):
                bx -= BEND_STEP
            bx = max(bx, x1)
            path = ([(sx, sy)] + ([(x1, ly)] if x1 > sx else []) + [(bx, ly), (tx, ty)])
            if len(behind(path, {a, l.to_node.name})) < len(d):
                plan.append((bx, ty, l))
        if not plan:
            continue
        src = next(o for o in tree.nodes[a].outputs if o.identifier == plan[0][2].from_socket.identifier)

        def reroute(x, y, frm):
            r = tree.nodes.new("NodeReroute")
            _set_loc(r, x, y)
            tree.links.new(frm, r.inputs[0])
            if only is not None:
                only.add(r.name)
            return r.outputs[0]
        prev = reroute(x1, ly, src) if x1 > sx else src
        at = {}
        for bx, ty, l in sorted(plan, key=lambda p: p[0]):
            if round(bx) not in at:
                at[round(bx)] = prev = reroute(bx, ly, prev)
            _relink(tree, l, at[round(bx)])
        segs.append((sx, max(p[0] for p in plan), ly))
        runs += 1
    return runs


def layout_clusters(tree, clusters=None, frames=True, split_inputs=True, keep_frames=True, only=None, steps=False):
    """Lay out `tree` in labelled clusters. clusters: [(label, [node names])] or None for auto_clusters().
    Existing reroutes are dissolved first (the layout adds its own), so running it again gives the same result
    instead of turning old reroutes into clusters of their own. keep_frames=False ignores the existing frames
    (they are removed and the clusters are found from the graph).
    only: node names to lay out (the rest of the tree is left alone); the result keeps their top-left corner."""
    _measure_scale(tree)
    _collect_drawn()
    anchor = None
    if only is not None:
        only = {k for k in only if k in tree.nodes and tree.nodes[k].bl_idname != 'NodeFrame'}
        if not only:
            return {"clusters": 0, "main": 0, "lanes": 0}
        anchor = _corner(tree, only)
    _dissolve_reroutes(tree, only)
    _SPLIT[0] = split_inputs
    _V2[0] = steps
    if split_inputs:
        _join_group_inputs(tree, only)
    _drop_unlinked_inputs(tree, only)
    if only is not None:
        only = {k for k in only if k in tree.nodes}
    if not keep_frames:
        _drop_frames(tree, only)
    nodes, preds, succs, order = _graph(tree, only)
    if clusters is None:
        clusters = auto_steps(tree, only) if steps else auto_clusters(tree, only)
    pos = {k: i for i, k in enumerate(order)}
    clusters = [(lab, sorted(ms, key=lambda k: pos[k])) for lab, ms in clusters if ms]
    cid = {k: i for i, (_, ms) in enumerate(clusters) for k in ms}
    if split_inputs:
        # one Group Input per cluster, showing only the sockets that cluster uses (no long fan-out wires)
        for gi in [n for n in nodes if n.bl_idname == 'NodeGroupInput']:
            by_cl = {}
            for l in list(tree.links):
                if l.from_node == gi and l.to_node.name in cid:
                    by_cl.setdefault(cid[l.to_node.name], []).append(l)
            if len(by_cl) <= 1:
                continue
            home = cid.get(gi.name)
            for ci, ls in by_cl.items():
                if ci == home:
                    continue
                ng = tree.nodes.new("NodeGroupInput")
                used = set()
                for l in ls:
                    fid = l.from_socket.identifier
                    _relink(tree, l, next(o for o in ng.outputs if o.identifier == fid))
                    used.add(fid)
                for o in ng.outputs:
                    o.hide = bool(o.identifier) and o.identifier not in used
                clusters[ci][1].insert(0, ng.name)
                cid[ng.name] = ci
                if only is not None:
                    only.add(ng.name)
            for o in gi.outputs:
                o.hide = bool(o.identifier) and not o.is_linked
        nodes, preds, succs, order = _graph(tree, only)
        pos = {k: i for i, k in enumerate(order)}
        clusters = [(lab, sorted(ms, key=lambda k: pos[k])) for lab, ms in clusters]
    _hide_unused_inputs(tree, only)                            # before sizes are measured: smaller clusters
    for n in nodes:                                            # unassigned nodes get their own cluster
        if n.name not in cid:
            cid[n.name] = len(clusters)
            clusters.append((n.label or n.bl_label, [n.name]))
    if frames:                                                 # old frames are replaced
        _drop_frames(tree, only)
    outs = [n.name for n in nodes if n.bl_idname in ('NodeGroupOutput', 'ShaderNodeOutputMaterial')]
    gx, gy = (STEP_GAP_X, STEP_GAP_Y) if steps else (CL_GAP_X, CL_GAP_Y + 40)
    loc, _, _, specs, main, lane = _arrange(tree, clusters, preds, succs, pos, only, frames,
                                            gx, gy, outs[0] if outs else None)
    parent_of = {}
    if frames:
        _make_frames(tree, specs, None, 16, parent_of)
    for k, (x, y) in loc.items():
        n = tree.nodes[k]
        if k in parent_of:
            n.parent = parent_of[k]
        _set_loc(n, x, y)
    if only is not None:                                   # reroutes made inside clusters are laid-out nodes too
        only.update(loc)
    _thin_reroutes(tree, only)
    if anchor is not None:                                 # back where the selection was
        only = {k for k in only if k in tree.nodes}
        x0, y0 = _corner(tree, only)
        for k in only:
            n = tree.nodes[k]
            if n.bl_idname != 'NodeFrame':
                x, y = _abs_loc(n)
                _set_loc(n, x + anchor[0] - x0, y + anchor[1] - y0)
    _snap_to_grid(tree, only)
    if steps:
        lane = _route(tree, only)
    return {"clusters": len(clusters), "main": main, "lanes": lane}


def auto_steps(tree, only=None):
    """[(label, [node names])]: auto_clusters grouped into steps that read as functions, one geometry in, one out.
    A step is a run of clusters passing geometry on from one to the next with no branch or merge (a sampler's
    geometry input does not count: it makes a value), with the side clusters that only feed it. A step under
    MIN_STEP nodes joins its only neighbor along the flow, up to MAX_STEP nodes. Each step is laid out as a tree of
    its own clusters (_layout_region), so clusters sit close inside a step and steps apart."""
    clusters = auto_clusters(tree, only)
    nodes, preds, succs, order = _graph(tree, only)
    pos = {k: i for i, k in enumerate(order)}
    cid = {k: i for i, (_, ms) in enumerate(clusters) for k in ms}
    gp, gs = {}, {}                                     # geometry passed on between clusters
    for l in tree.links:
        a_, b_ = l.from_node.name, l.to_node.name
        if (l.is_muted or a_ not in cid or b_ not in cid or cid[a_] == cid[b_] or l.from_socket.type not in FLOW_TYPES
                or l.from_node.bl_idname == 'NodeGroupInput'
                or not (l.to_node.bl_idname in ('NodeGroupOutput', 'ShaderNodeOutputMaterial')
                        or any(o.type in FLOW_TYPES and o.enabled for o in l.to_node.outputs))):
            continue
        gs.setdefault(cid[a_], set()).add(cid[b_])
        gp.setdefault(cid[b_], set()).add(cid[a_])
    cs = {}                                             # any link between clusters
    for k, ss in succs.items():
        for s_ in ss:
            if k in cid and s_ in cid and cid[k] != cid[s_] and tree.nodes[k].bl_idname != 'NodeGroupInput':
                cs.setdefault(cid[k], set()).add(cid[s_])
    first = {i: min(pos[k] for k in ms) for i, (_, ms) in enumerate(clusters)}
    ids = sorted(range(len(clusters)), key=lambda i: first[i])
    cpre = {}
    for i_, ss_ in cs.items():
        for j_ in ss_:
            cpre.setdefault(j_, set()).add(i_)
    desc = {}                                           # clusters downstream of each cluster
    for i in reversed(ids):
        desc[i] = set()
        for j_ in cs.get(i, ()):
            desc[i] |= {j_} | desc.get(j_, set())
    step, run, head = {}, {}, {}
    for i in ids:                                       # runs along the geometry, no branch or merge, to MAX_STEP;
        ps = gp.get(i, set())                           # a run stops where an input comes back from downstream of it
        if len(ps) == 1:
            p = next(iter(ps))
            if (len(gs.get(p, ())) == 1 and p in step
                    and run[step[p]] + _size(tree, clusters[i][1]) <= MAX_STEP
                    and not any(q != p and step.get(q) != step[p] and q in desc[head[step[p]]]
                                for q in cpre.get(i, ()))):
                step[i] = step[p]
                run[step[i]] += _size(tree, clusters[i][1])
                continue
        if i in gp or i in gs:
            step[i] = i
            run[i] = _size(tree, clusters[i][1])
            head[i] = i
    def cyclic(st):                                     # would a step feed itself (through other steps)?
        adj = {}
        for i_, ss_ in cs.items():
            for j_ in ss_:
                if st.get(i_, i_) != st.get(j_, j_):
                    adj.setdefault(st.get(i_, i_), set()).add(st.get(j_, j_))
        state = {}

        def dfs(u):
            state[u] = 1
            for v in adj.get(u, ()):
                if state.get(v) == 1 or (v not in state and dfs(v)):
                    return True
            state[u] = 2
            return False
        return any(u not in state and dfs(u) for u in list(adj))
    for i in reversed(ids):                             # side clusters join the first step they feed, if that
        if i in step:                                   # makes no cycle between steps (else a step of their own)
            continue
        step[i] = i
        for c in sorted({step[s_] for s_ in cs.get(i, ()) if s_ in step}, key=lambda c: first[c]):
            step[i] = c
            if not cyclic(step):
                break
            step[i] = i
    members = {}
    for i in ids:
        members.setdefault(step[i], []).extend(clusters[i][1])
    sp, ss = {}, {}
    for a_, bs in gs.items():
        for b_ in bs:
            if step[a_] != step[b_]:
                ss.setdefault(step[a_], set()).add(step[b_])
                sp.setdefault(step[b_], set()).add(step[a_])
    changed = True
    while changed:
        changed = False
        for c in sorted(members, key=lambda c: first[c]):
            if c not in members or _size(tree, members[c]) >= MIN_STEP:
                continue
            for nb in (ss.get(c, set()), sp.get(c, set())):
                if len(nb) != 1:
                    continue
                t = next(iter(nb))
                if t not in members or _size(tree, members[t]) + _size(tree, members[c]) > MAX_STEP:
                    continue
                trial = {i_: (t if v == c else v) for i_, v in step.items()}
                if cyclic(trial):
                    continue
                step = trial
                members[t] = members[t] + members.pop(c)
                for d in (ss, sp):
                    for k in list(d):
                        d[k] = {t if x == c else x for x in d[k]} - {k}
                    d.setdefault(t, set()).update(x for x in d.pop(c, set()) if x != t)
                changed = True
                break
    out = []
    for c, ms in sorted(members.items(), key=lambda kv: first[kv[0]]):
        ms = sorted(ms, key=lambda k: pos[k])
        out.append((_label(tree, ms), ms))
    return out


def layout_steps(tree, only=None):
    """Prototype: layout_clusters on auto_steps, without frames (the steps read by spacing alone)."""
    return layout_clusters(tree, frames=False, keep_frames=False, only=only, steps=True)


def layout_detached(tree, **kw):
    """layout_clusters() on a group while nothing uses it. Editing a group that other trees use makes Blender
    update every user tree after each edit (minutes for big shared groups); so its users are pointed at a
    placeholder copy for the duration, then pointed back. Material / world trees are laid out directly."""
    if tree.is_embedded_data or tree.users - (1 if tree.use_fake_user else 0) <= 0:
        return layout_clusters(tree, **kw)
    ph = tree.copy()
    tree.user_remap(ph)
    try:
        return layout_clusters(tree, **kw)
    finally:
        ph.user_remap(tree)
        bpy.data.node_groups.remove(ph)


def nested_groups(tree):
    """Local node groups used inside `tree`, at any depth (linked ones can't be edited), innermost first."""
    out, seen = [], {tree.name}

    def visit(t):
        for n in t.nodes:
            ng = getattr(n, "node_tree", None)
            if ng is None or ng.name in seen or ng.library is not None or ng.bl_idname != tree.bl_idname:
                continue
            seen.add(ng.name)
            visit(ng)
            out.append(ng)
    visit(tree)
    return out


def _selected(tree):
    """Selected nodes, plus everything inside a selected frame."""
    sel = {n.name for n in tree.nodes if n.select and n.bl_idname != 'NodeFrame'}
    frames = {n for n in tree.nodes if n.select and n.bl_idname == 'NodeFrame'}
    for n in tree.nodes:
        f = n.parent
        while f is not None:
            if f in frames and n.bl_idname != 'NodeFrame':
                sel.add(n.name)
                break
            f = f.parent
    return sel


class NODE_OT_qp_cluster_layout(Operator):
    """Lay the node tree out in framed clusters, every link going left to right"""
    bl_idname = "node.qp_cluster_layout"
    bl_label = "Cluster Layout"
    bl_options = {'REGISTER', 'UNDO'}

    scope: EnumProperty(
        name="Scope",
        items=[
            ('SELECTED', "Selected Nodes", "Lay out the selected nodes (and the nodes in selected frames) where they "
                                           "are, leaving the rest of the tree alone"),
            ('ALL', "All Nodes", "Lay out every node of the current tree"),
            ('FULL', "Full Tree", "Lay out the current tree and every node group nested inside it"),
        ],
        default='ALL',
    )
    grouping: EnumProperty(
        name="Group By",
        items=[
            ('CLUSTERS', "Clusters", "One cluster per geometry operation and the values it uses"),
            ('STEPS', "Steps (Experimental)", "Clusters grouped into steps that read as functions: a run of "
                                              "geometry operations with the clusters feeding it, each step in its "
                                              "own frame with its clusters inside"),
        ],
        default='CLUSTERS',
    )
    keep_frames: BoolProperty(
        name="Keep Frames",
        description="Use the existing frames as clusters. Off: the frames are removed and the clusters are found "
                    "from the node graph (frames where links leave and come back can't be laid out left to right)",
        default=True,
    )
    frames: BoolProperty(
        name="Frames",
        description="Put each cluster in a labelled frame",
        default=True,
    )
    split_inputs: BoolProperty(
        name="Split Group Inputs",
        description="One Group Input per cluster, showing only the sockets it uses",
        default=True,
    )

    @classmethod
    def poll(cls, context):
        return (module_enabled and context.space_data is not None
                and context.space_data.type == 'NODE_EDITOR' and context.space_data.edit_tree is not None)

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=320)

    def draw(self, context):
        col = self.layout.column()
        col.prop(self, "scope", expand=True)
        col.separator()
        col.prop(self, "grouping", expand=True)
        col.separator()
        col.prop(self, "keep_frames")
        col.prop(self, "frames")
        col.prop(self, "split_inputs")

    def execute(self, context):
        tree = context.space_data.edit_tree
        kw = dict(frames=self.frames, split_inputs=self.split_inputs, keep_frames=self.keep_frames,
                  steps=self.grouping == 'STEPS')
        t0 = time.perf_counter()
        if self.scope == 'SELECTED':
            sel = _selected(tree)
            if not sel:
                self.report({'WARNING'}, "No nodes selected")
                return {'CANCELLED'}
            res = layout_detached(tree, only=sel, **kw)
            msg = f"{res['clusters']} clusters"
        elif self.scope == 'FULL':
            groups = nested_groups(tree)
            n = sum(layout_detached(ng, **kw)["clusters"] for ng in groups)
            res = layout_detached(tree, **kw)
            msg = f"{res['clusters'] + n} clusters in {len(groups) + 1} trees"
        else:
            res = layout_detached(tree, **kw)
            msg = f"{res['clusters']} clusters"
        self.report({'INFO'}, f"{msg} laid out in {time.perf_counter() - t0:.1f} s")
        return {'FINISHED'}


def register():
    if not ModuleManager.register_module(sys.modules[__name__]):
        return

    ModuleManager.safe_register_class(NODE_OT_qp_cluster_layout)


def unregister():
    if not ModuleManager.unregister_module(sys.modules[__name__]):
        return

    ModuleManager.safe_unregister_class(NODE_OT_qp_cluster_layout)
