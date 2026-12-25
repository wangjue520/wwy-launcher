# -*- coding: utf-8 -*-
"""
工作流预览：把 ComfyUI 工作流整理成前端直接能画的节点图（web/js/workflow.js）。只看，不改。

两种来源：
  workflow  网页保存的格式（nodes + links），位置、大小、颜色、分组、子图都在里面，照原样摆
  prompt    只有执行用的节点图（API 格式，没有位置）：按连线从左到右自动排

参数名：workflow 里的 widgets_values 只有值。依次用 widgets_values_named（新版前端自带）→ 输入槽上的
widget 名 → 同一张图里 prompt 记的参数名 → 几个常用节点的固定表，都对不上就只列值，不乱安名字。
"""
import json
import math

MAX_NODES = 6000
MAX_TEXT = 20000
_CONTROL = {"fixed", "increment", "decrement", "randomize"}
_NOTE = {"Note", "MarkdownNote"}

# 老工作流没记参数名时的兜底，只收自带节点里最常见、参数顺序多年没变过的
_NAMES = {
    "KSampler": ("seed", "steps", "cfg", "sampler_name", "scheduler", "denoise"),
    "KSamplerAdvanced": ("add_noise", "noise_seed", "steps", "cfg", "sampler_name", "scheduler",
                         "start_at_step", "end_at_step", "return_with_leftover_noise"),
    "CheckpointLoaderSimple": ("ckpt_name",), "VAELoader": ("vae_name",), "UNETLoader": ("unet_name", "weight_dtype"),
    "CLIPLoader": ("clip_name", "type", "device"), "DualCLIPLoader": ("clip_name1", "clip_name2", "type", "device"),
    "LoraLoader": ("lora_name", "strength_model", "strength_clip"), "LoraLoaderModelOnly": ("lora_name", "strength_model"),
    "CLIPTextEncode": ("text",), "EmptyLatentImage": ("width", "height", "batch_size"),
    "EmptySD3LatentImage": ("width", "height", "batch_size"), "CLIPSetLastLayer": ("stop_at_clip_layer",),
    "ControlNetLoader": ("control_net_name",), "UpscaleModelLoader": ("model_name",),
    "LoadImage": ("image", "upload"), "SaveImage": ("filename_prefix",),
    "LatentUpscaleBy": ("upscale_method", "scale_by"), "ImageScaleBy": ("upscale_method", "scale_by"),
}

# API 格式的图没写端口类型：按输入名猜一个，只影响连线颜色
_TYPE_OF_INPUT = {
    "model": "MODEL", "clip": "CLIP", "vae": "VAE", "positive": "CONDITIONING", "negative": "CONDITIONING",
    "conditioning": "CONDITIONING", "samples": "LATENT", "latent_image": "LATENT", "latent": "LATENT",
    "image": "IMAGE", "images": "IMAGE", "pixels": "IMAGE", "mask": "MASK", "control_net": "CONTROL_NET",
    "upscale_model": "UPSCALE_MODEL", "sigmas": "SIGMAS", "guider": "GUIDER", "noise": "NOISE", "sampler": "SAMPLER",
}


def _num(v, default=0.0):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) and abs(f) < 1e7 else default


def _pair(v, default):
    """位置 / 大小：[x, y] 或 {"0": x, "1": y}"""
    if isinstance(v, dict):
        v = [v.get("0", v.get(0)), v.get("1", v.get(1))]
    if isinstance(v, (list, tuple)) and len(v) >= 2:
        return [_num(v[0], default[0]), _num(v[1], default[1])]
    return list(default)


def _list(v):
    return v if isinstance(v, list) else []


def _dict(v):
    return v if isinstance(v, dict) else {}


def _text(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if v is None:
        return ""
    if isinstance(v, float):
        return f"{v:.10g}" if math.isfinite(v) else str(v)
    if isinstance(v, (dict, list)):
        try:
            v = json.dumps(v, ensure_ascii=False)
        except (TypeError, ValueError):
            v = str(v)
    v = str(v)
    return v if len(v) <= MAX_TEXT else v[:MAX_TEXT] + " …"


def _is_link(v):
    return isinstance(v, list) and len(v) == 2 and isinstance(v[0], (str, int)) and isinstance(v[1], int) \
        and not isinstance(v[0], bool) and not isinstance(v[1], bool)


def _name_values(values, names):
    """按顺序把名字配给值；种子后面那个「固定 / 随机」是网页自己加的，不占名字。配不齐返回 None。"""
    out, i = [], 0
    for k, v in enumerate(values):
        if k and isinstance(v, str) and v in _CONTROL and isinstance(values[k - 1], (int, float)) and (i >= len(names) or "control" not in names[i]):
            out.append(["control_after_generate", v])
            continue
        if i >= len(names):
            out.append(["", v])        # LoadImage 的 "image" 这类多出来的值：没有名字，照列
            continue
        out.append([names[i], v])
        i += 1
    return out if i == len(names) else None


def widgets_of(node, prompt_inputs=None):
    """节点上的参数 → [[名字, 文字], …]"""
    wv = node.get("widgets_values")
    slots = [s for s in _list(node.get("inputs")) if isinstance(s, dict)]
    shown = {_dict(s.get("widget")).get("name"): (s.get("label") or s.get("localized_name") or s.get("name"))
             for s in slots if isinstance(s.get("widget"), dict)}
    named = node.get("widgets_values_named")
    pairs = None
    if isinstance(named, dict) and named:
        pairs = list(named.items())
    elif isinstance(wv, dict):
        pairs = [(k, v) for k, v in wv.items() if k != "videopreview"]
    elif isinstance(wv, list) and wv:
        plain = [k for k, v in _dict(prompt_inputs).items() if not _is_link(v)]
        for names in (list(shown), plain, list(_NAMES.get(node.get("type"), ()))):
            if names and len(names) <= len(wv):
                pairs = _name_values(wv, names)
                if pairs is not None:
                    break
        if pairs is None:
            pairs = [("", v) for v in wv]
    return [[str(shown.get(k) or k or ""), _text(v)] for k, v in pairs or [] if v is not None and v != ""]


def _slot(s):
    s = _dict(s)
    label = s.get("label") or s.get("localized_name") or s.get("name") or ""
    return {"name": str(label), "type": str(s.get("type") if s.get("type") is not None else "*")}


def _links(raw):
    """外层是数组 [id, 起点, 起点槽, 终点, 终点槽, 类型]，子图里和新格式是对象"""
    for l in _list(raw):
        if isinstance(l, (list, tuple)) and len(l) >= 5:
            yield l[0], l[1], l[2], l[3], l[4], (l[5] if len(l) > 5 else "*"), None
        elif isinstance(l, dict):
            yield (l.get("id"), l.get("origin_id"), l.get("origin_slot", 0), l.get("target_id"),
                   l.get("target_slot", 0), l.get("type", "*"), l.get("parentId"))


def _scope(graph, defs, prompt, prefix):
    """一层画布（最外层或一个子图）→ 前端要的结构"""
    extra = _dict(graph.get("extra"))
    nodes, ids = [], set()
    for n in _list(graph.get("nodes"))[:MAX_NODES]:
        if not isinstance(n, dict) or n.get("id") is None:
            continue
        nid = str(n["id"])
        typ = str(n.get("type") or "")
        flags = _dict(n.get("flags"))
        inputs = []
        for s in _list(n.get("inputs")):
            slot = _slot(s)
            w = _dict(_dict(s).get("widget")).get("name")
            if w and typ != "Reroute":
                slot["widget"] = slot["name"]
            inputs.append(slot)
        sub = typ if typ in defs else None
        size = _pair(n.get("size"), (0, 0))
        node = {
            "id": nid, "type": _text(_dict(defs.get(typ)).get("name")) if sub else typ,
            "title": str(n.get("title") or ""), "x": _pair(n.get("pos"), (0, 0))[0], "y": _pair(n.get("pos"), (0, 0))[1],
            "w": max(size[0], 0), "h": max(size[1], 0), "mode": n.get("mode") if n.get("mode") in (2, 4) else 0,
            "inputs": inputs, "outputs": [_slot(s) for s in _list(n.get("outputs"))],
            "widgets": widgets_of(n, _dict(_dict(prompt).get(prefix + nid)).get("inputs")),
        }
        for key, val in (("sub", sub), ("collapsed", bool(flags.get("collapsed"))), ("bare", bool(flags.get("no_title"))),
                         ("note", typ in _NOTE), ("color", n.get("color")), ("bg", n.get("bgcolor"))):
            if val and (key not in ("color", "bg") or isinstance(val, str)):
                node[key] = val
        nodes.append(node)
        ids.add(nid)

    for key, gid, side in (("inputNode", "-10", "outputs"), ("outputNode", "-20", "inputs")):   # 子图的进口 / 出口
        b = _list(_dict(graph.get(key)).get("bounding"))
        ports = _list(graph.get("inputs" if side == "outputs" else "outputs"))
        if len(b) >= 4 and ports:
            node = {"id": gid, "type": "子图输入" if side == "outputs" else "子图输出", "title": "", "io": True,
                    "x": _num(b[0]), "y": _num(b[1]), "w": _num(b[2]), "h": _num(b[3]), "mode": 0,
                    "inputs": [], "outputs": [], "widgets": []}
            node[side] = [_slot(p) for p in ports]
            nodes.append(node)
            ids.add(gid)

    parents = {e.get("id"): e.get("parentId") for e in _list(extra.get("linkExtensions")) if isinstance(e, dict)}
    pins = {r.get("id"): r for r in _list(graph.get("reroutes")) + _list(extra.get("reroutes")) if isinstance(r, dict)}
    links = []
    for lid, a, aslot, b, bslot, typ, parent in _links(graph.get("links")):
        if str(a) not in ids or str(b) not in ids or not isinstance(aslot, int) or not isinstance(bslot, int):
            continue
        via, at = [], parent if parent is not None else parents.get(lid)
        while at in pins and len(via) < 64:       # 连线上的转折点：从终点往回串
            via.insert(0, _pair(pins[at].get("pos"), (0, 0)))
            at = pins[at].get("parentId")
        links.append([str(a), aslot, str(b), bslot, str(typ)] + ([via] if via else []))

    groups = []
    for g in _list(graph.get("groups")):
        b = _list(_dict(g).get("bounding"))
        if len(b) >= 4:
            groups.append({"title": str(g.get("title") or ""), "x": _num(b[0]), "y": _num(b[1]), "w": _num(b[2]),
                           "h": _num(b[3]), "color": g.get("color") if isinstance(g.get("color"), str) else "",
                           "font": _num(g.get("font_size"), 24) or 24})
    return {"title": str(graph.get("name") or ""), "nodes": nodes, "links": links, "groups": groups}


def _instances(nodes, defs, prefix="", depth=0):
    """每个子图第一次出现时的节点编号前缀（prompt 里的编号是「实例:内部」）"""
    out = {}
    for n in _list(nodes):
        if isinstance(n, dict) and n.get("type") in defs and depth < 8:
            p = f"{prefix}{n.get('id')}:"
            out.setdefault(n["type"], p)
            for k, v in _instances(defs[n["type"]].get("nodes"), defs, p, depth + 1).items():
                out.setdefault(k, v)
    return out


def from_workflow(workflow, prompt=None):
    defs = {d["id"]: d for d in _list(_dict(workflow.get("definitions")).get("subgraphs"))
            if isinstance(d, dict) and isinstance(d.get("id"), str)}
    where = _instances(workflow.get("nodes"), defs)
    scopes = {"": _scope(workflow, defs, prompt, "")}
    for uid, d in defs.items():
        if uid in where:
            scopes[uid] = _scope(d, defs, prompt, where[uid])
    return {"scopes": scopes, "auto": False}


def from_prompt(prompt):
    """API 格式：没有位置，按「离起点多远」分列，每列里尽量挨着自己的上游"""
    graph = {str(k): v for k, v in prompt.items() if isinstance(v, dict) and v.get("class_type")}
    ups = {k: [str(v[0]) for v in _dict(n.get("inputs")).values() if _is_link(v) and str(v[0]) in graph]
           for k, n in graph.items()}
    depth = {}
    for start in graph:                       # 不用递归：大工作流一条链上百个节点；有环时按已走过的算
        stack, busy = [start], set()
        while stack:
            k = stack[-1]
            if k in depth:
                stack.pop()
                continue
            busy.add(k)
            todo = [u for u in ups[k] if u not in depth and u not in busy]
            if todo:
                stack.append(todo[0])
                continue
            depth[k] = 1 + max((depth[u] for u in ups[k] if u in depth), default=-1)
            stack.pop()
    # 起点节点（加载器、空 Latent）往右靠到紧挨着用它的那一列，不然全堆在最左边
    users = {}
    for k, us in ups.items():
        for u in us:
            users.setdefault(u, []).append(k)
    for k in graph:
        if not ups[k] and users.get(k):
            depth[k] = max(0, min(depth[u] for u in users[k]) - 1)

    outs, nodes, links = {}, {}, []
    for k, n in graph.items():
        inputs, widgets = [], []
        for name, v in _dict(n.get("inputs")).items():
            if _is_link(v) and str(v[0]) in graph:
                typ = _TYPE_OF_INPUT.get(name, "*")
                links.append([str(v[0]), v[1], k, len(inputs), typ])
                outs.setdefault(str(v[0]), {})[v[1]] = typ
                inputs.append({"name": name, "type": typ})
            elif name != "_widgets_values":
                widgets.append([name, _text(v)])
        nodes[k] = {"id": k, "type": str(n["class_type"]), "title": str(_dict(n.get("_meta")).get("title") or ""),
                    "mode": 0, "inputs": inputs, "outputs": [], "widgets": widgets}
    for k, slots in outs.items():
        if k in nodes:
            nodes[k]["outputs"] = [{"name": slots.get(i, "*") if slots.get(i, "*") != "*" else str(i), "type": slots.get(i, "*")}
                                   for i in range(min(max(slots), 63) + 1)]
    columns, center, x = {}, {}, 0
    for k in graph:
        columns.setdefault(depth[k], []).append(k)
    for d in sorted(columns):
        col = columns[d]
        order = {k: i for i, k in enumerate(col)}
        col.sort(key=lambda k: (sum(center.get(u, 0) for u in ups[k]) / len(ups[k]) if ups[k] else 1e9, order[k]))
        y = 0
        for k in col:
            n = nodes[k]
            long = sum(1 for _n, v in n["widgets"] if len(v) > 60 or "\n" in v)
            n["w"] = 320 if long else 260
            n["h"] = 14 + 20 * max(len(n["inputs"]), len(n["outputs"])) + 24 * (len(n["widgets"]) - long) + 120 * long
            n["x"], n["y"] = x, y
            center[k] = y + n["h"] / 2
            y += n["h"] + 70
        shift = -(y - 70) / 2
        for k in col:
            nodes[k]["y"] += shift
            center[k] += shift
        x += max(nodes[k]["w"] for k in col) + 90
    return {"scopes": {"": {"title": "", "nodes": list(nodes.values()), "links": links, "groups": []}}, "auto": True}


def _real_prompt(prompt):
    """meta_engine 在图里没有 prompt 时会用 workflow 转一份，里面的名字是猜的，不当真"""
    return isinstance(prompt, dict) and any(isinstance(v, dict) and v.get("class_type") for v in prompt.values()) \
        and not any("_widgets_values" in _dict(_dict(v).get("inputs")) for v in prompt.values())


def build(m):
    """ImageMetadata（图片 / 视频 / 工作流 JSON 都是它）→ 画图用的结构；里面没有工作流返回 None"""
    wf, prompt = getattr(m, "raw_workflow_json", None), getattr(m, "raw_prompt_json", None)
    prompt = prompt if _real_prompt(prompt) else None
    view = None
    if isinstance(wf, dict) and _list(wf.get("nodes")):
        view = from_workflow(wf, prompt)
    elif prompt:
        view = from_prompt(prompt)
    if not view or not view["scopes"][""]["nodes"]:
        return None
    every = [n for s in view["scopes"].values() for n in s["nodes"] if not n.get("io")]
    view["stats"] = {"nodes": len(every), "off": sum(1 for n in every if n["mode"]),
                     "subgraphs": len(view["scopes"]) - 1, "links": sum(len(s["links"]) for s in view["scopes"].values())}
    return view


def has_workflow(path, source=""):
    """图片 / 视频里带没带工作流：只看文件头里的文字块，不做完整解析（输出管理点开详情时用）"""
    if source == "ComfyUI" or str(path).lower().endswith(".json"):
        return True
    try:
        from meta_engine.container_reader import read_container
        info = _dict(_dict(read_container(path)).get("info"))
    except Exception:
        return False
    return bool(info.get("workflow")) or "class_type" in str(info.get("prompt") or "")
