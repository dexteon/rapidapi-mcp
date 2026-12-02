"""Response size control for rapidapi_call: field selection, array limits and a
structural character budget. Output stays valid JSON; nothing is cut mid-string
of the serialized form."""
import copy
import json
from typing import Any, Optional


def _dumps(x: Any) -> str:
    return json.dumps(x, ensure_ascii=False, separators=(",", ":"), default=str)


def select_fields(obj: Any, paths: list[str]) -> tuple[Any, list[str]]:
    """Keep only the dotted paths in obj. Lists are traversed transparently
    ('items.title' keeps title of every element of items). Returns
    (pruned, paths_that_matched_nothing)."""
    parsed = [[p for p in path.strip().split(".") if p] for path in paths if path.strip()]
    parsed = [p for p in parsed if p]
    missing = []

    def sel(node: Any, plist: list[list[str]]) -> Any:
        """Returns _NONE when nothing under node matched."""
        if isinstance(node, list):
            kept = [sel(x, plist) for x in node]
            kept = [k for k in kept if k is not _NONE]
            return kept if kept else _NONE
        if not isinstance(node, dict):
            return _NONE
        out = {}
        heads: dict[str, list[list[str]]] = {}
        for p in plist:
            heads.setdefault(p[0], []).append(p[1:])
        for head, tails in heads.items():
            if head not in node:
                continue
            if any(not t for t in tails):
                out[head] = node[head]
            else:
                sub = sel(node[head], tails)
                if sub is not _NONE:
                    out[head] = sub
        return out if out else _NONE

    result = sel(obj, parsed)
    for p in parsed:
        if sel(obj, [p]) is _NONE:
            missing.append(".".join(p))
    return ({} if result is _NONE else result), missing


class _Sentinel:
    pass


_NONE = _Sentinel()


def limit_items(obj: Any, max_items: int) -> tuple[Any, dict]:
    """Cut every array longer than max_items. Returns (obj, {path: dropped_count})."""
    dropped: dict[str, int] = {}

    def walk(node: Any, path: str) -> Any:
        if isinstance(node, list):
            if len(node) > max_items:
                dropped[path or "$"] = len(node) - max_items
                node = node[:max_items]
            return [walk(x, f"{path}[]") for x in node]
        if isinstance(node, dict):
            return {k: walk(v, f"{path}.{k}" if path else k) for k, v in node.items()}
        return node

    return walk(obj, ""), dropped


def _largest_child(node: Any):
    """(key_or_index, child) of the child with the biggest serialized size."""
    items = list(node.items()) if isinstance(node, dict) else list(enumerate(node))
    return max(items, key=lambda kv: len(_dumps(kv[1])))


def fit_chars(obj: Any, max_chars: int) -> tuple[Any, dict]:
    """Shrink obj structurally until its compact JSON is at most max_chars.
    Halves the biggest array, trims the biggest string, drops trailing keys of
    the biggest object. Returns (obj, {path: dropped_count_or_chars})."""
    obj = copy.deepcopy(obj)
    dropped: dict[str, int] = {}
    for _ in range(500):
        if len(_dumps(obj)) <= max_chars:
            return obj, dropped
        # walk down to the node to cut
        parent, key, node, path = None, None, obj, []
        while True:
            if isinstance(node, list) and len(node) > 1:
                break
            if isinstance(node, str):
                break
            if isinstance(node, (dict, list)) and len(node) > 0:
                k, child = _largest_child(node)
                if isinstance(child, (dict, list)) or isinstance(child, str):
                    parent, key, node = node, k, child
                    path.append(str(k))
                    continue
                if isinstance(node, dict):  # all scalars: drop the last key
                    break
                break
            break
        p = ".".join(path) or "$"
        if isinstance(node, list) and len(node) > 1:
            keep = len(node) // 2
            dropped[p] = dropped.get(p, 0) + (len(node) - keep)
            new = node[:keep]
        elif isinstance(node, str):
            if len(node) <= 16:
                new = ""
            else:
                keep = len(node) // 2
                dropped[p + "#chars"] = dropped.get(p + "#chars", 0) + (len(node) - keep)
                new = node[:keep]
        elif isinstance(node, dict) and node:
            last = list(node)[-1]
            dropped[f"{p}.{last}" if path else last] = 1
            new = {k: v for k, v in node.items() if k != last}
        elif isinstance(node, list) and len(node) == 1:
            dropped[p] = dropped.get(p, 0) + 1
            new = []
        else:
            break
        if parent is None:
            obj = new
        else:
            parent[key] = new
    # Could not shrink within the step budget: describe the shape instead of cutting text.
    summary: dict = {"note": "response too large to shrink structurally; use fields or max_items"}
    if isinstance(obj, dict):
        summary["keys"] = list(obj)[:40]
    elif isinstance(obj, list):
        summary["length"] = len(obj)
    dropped["$"] = dropped.get("$", 0) + 1
    return summary, dropped


def shape_body(body: Any, fields: Optional[list[str]] = None,
               max_items: Optional[int] = None, max_chars: int = 12000) -> tuple[Any, dict]:
    """Apply fields, max_items, then max_chars. Returns (body, info) where info
    has truncated (bool), dropped (counts) and, when relevant, fields_missing and
    original_chars."""
    info: dict = {"truncated": False}
    if isinstance(body, str):
        if len(body) > max_chars:
            info.update(truncated=True, original_chars=len(body),
                        dropped={"text#chars": len(body) - max_chars})
            return body[:max_chars], info
        return body, info
    original = len(_dumps(body))
    dropped: dict = {}
    if fields:
        body, missing = select_fields(body, fields)
        if missing:
            info["fields_missing"] = missing
    if max_items is not None and max_items >= 0:
        body, d = limit_items(body, max_items)
        dropped.update(d)
    if max_chars and len(_dumps(body)) > max_chars:
        body, d = fit_chars(body, max_chars)
        for k, v in d.items():
            dropped[k] = dropped.get(k, 0) + v
    if dropped:
        info["truncated"] = True
        info["dropped"] = dropped
        info["original_chars"] = original
    return body, info
