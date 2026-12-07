#!/usr/bin/env python3
"""PyYAML wrapper with a zero-dependency pure-Python YAML subset fallback.

Uses `yaml.safe_load` / `yaml.safe_dump` when PyYAML is installed, and falls back
to a lightweight indentation-aware YAML loader/dumper covering all constructs used
in `module1/` and `module2/` configuration and Skill Bank YAML files.
"""
from __future__ import annotations

import json
import re
from typing import Any, List, Tuple

try:
    import yaml as _pyyaml  # type: ignore[import-untyped]
except ImportError:
    _pyyaml = None


def _parse_scalar(raw: str) -> Any:
    s = raw.strip()
    if s == "" or s in ("null", "~", "Null", "NULL"):
        return None
    if s in ("true", "True", "TRUE"):
        return True
    if s in ("false", "False", "FALSE"):
        return False
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        if s.startswith('"'):
            try:
                return json.loads(s)
            except json.JSONDecodeError:
                return s[1:-1]
        return s[1:-1]
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        items: List[Any] = []
        cur: List[str] = []
        in_q: str = ""
        depth = 0
        for ch in inner:
            if in_q:
                cur.append(ch)
                if ch == in_q and (len(cur) < 2 or cur[-2] != "\\"):
                    in_q = ""
            elif ch in ('"', "'"):
                in_q = ch
                cur.append(ch)
            elif ch in ("[", "{"):
                depth += 1
                cur.append(ch)
            elif ch in ("]", "}"):
                depth -= 1
                cur.append(ch)
            elif ch == "," and depth == 0:
                items.append(_parse_scalar("".join(cur)))
                cur = []
            else:
                cur.append(ch)
        if cur:
            items.append(_parse_scalar("".join(cur)))
        return items
    if s.startswith("{") and s.endswith("}"):
        inner = s[1:-1].strip()
        if not inner:
            return {}
        out = {}
        for part in inner.split(","):
            if ":" in part:
                k, _, v = part.partition(":")
                out[str(_parse_scalar(k))] = _parse_scalar(v)
        return out
    if re.fullmatch(r"-?[0-9]+", s):
        return int(s)
    if re.fullmatch(r"-?[0-9]+\.[0-9]+", s):
        return float(s)
    return s


def _strip_comment(line: str) -> str:
    in_q = ""
    for i, ch in enumerate(line):
        if in_q:
            if ch == in_q and (i == 0 or line[i - 1] != "\\"):
                in_q = ""
        elif ch in ('"', "'"):
            in_q = ch
        elif ch == "#" and (i == 0 or line[i - 1].isspace()):
            return line[:i].rstrip()
    return line.rstrip()


def _split_kv(text: str) -> Tuple[str, str, bool]:
    """Split `key: val` respecting quotes. Returns `(key, val, has_colon)`."""
    in_q = ""
    for i, ch in enumerate(text):
        if in_q:
            if ch == in_q and (i == 0 or text[i - 1] != "\\"):
                in_q = ""
        elif ch in ('"', "'"):
            in_q = ch
        elif ch == ":" and (i + 1 == len(text) or text[i + 1].isspace()):
            return text[:i].strip(), text[i + 1 :].strip(), True
    return text.strip(), "", False


def _fallback_load(text: str) -> Any:
    tokens: List[Tuple[int, str]] = []
    for raw in text.splitlines():
        cleaned = _strip_comment(raw)
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        tokens.append((indent, cleaned.lstrip(" ")))
    if not tokens:
        return {}

    def _parse_block(idx: int, min_indent: int) -> Tuple[Any, int]:
        if idx >= len(tokens):
            return {}, idx
        first_indent, first_content = tokens[idx]
        if first_indent < min_indent:
            return {}, idx
        if first_content.startswith("- ") or first_content == "-":
            arr: List[Any] = []
            list_indent = first_indent
            while idx < len(tokens):
                ind, content = tokens[idx]
                if ind < list_indent or not (content.startswith("- ") or content == "-"):
                    break
                if ind > list_indent:
                    break
                rest = content[2:].strip() if content.startswith("- ") else ""
                idx += 1
                if not rest:
                    child, idx = _parse_block(idx, list_indent + 1)
                    arr.append(child)
                    continue
                k, v, has_colon = _split_kv(rest)
                if has_colon:
                    item_dict: dict = {}
                    if v:
                        item_dict[k] = _parse_scalar(v)
                    else:
                        child, idx = _parse_block(idx, list_indent + 2)
                        item_dict[k] = child
                    while idx < len(tokens) and tokens[idx][0] >= list_indent + 2:
                        sub_ind, sub_c = tokens[idx]
                        if sub_ind == list_indent and (sub_c.startswith("- ") or sub_c == "-"):
                            break
                        sk, sv, shas = _split_kv(sub_c)
                        if not shas:
                            break
                        idx += 1
                        if sv:
                            item_dict[sk] = _parse_scalar(sv)
                        else:
                            child, idx = _parse_block(idx, sub_ind + 1)
                            item_dict[sk] = child
                    arr.append(item_dict)
                else:
                    arr.append(_parse_scalar(rest))
            return arr, idx

        mapping: dict = {}
        map_indent = first_indent
        while idx < len(tokens):
            ind, content = tokens[idx]
            if ind < map_indent:
                break
            if ind > map_indent:
                break
            if content.startswith("- ") or content == "-":
                break
            k, v, has_colon = _split_kv(content)
            if not has_colon:
                idx += 1
                continue
            idx += 1
            if v:
                mapping[k] = _parse_scalar(v)
            else:
                if idx < len(tokens) and tokens[idx][0] >= map_indent:
                    if tokens[idx][0] == map_indent and not (tokens[idx][1].startswith("- ") or tokens[idx][1] == "-"):
                        mapping[k] = None
                    else:
                        child, idx = _parse_block(idx, map_indent)
                        mapping[k] = child
                else:
                    mapping[k] = None
        return mapping, idx

    result, _ = _parse_block(0, 0)
    return result


def _format_scalar(val: Any) -> str:
    if val is None:
        return "null"
    if val is True:
        return "true"
    if val is False:
        return "false"
    if isinstance(val, (int, float)):
        return str(val)
    s = str(val)
    if s == "" or any(c in s for c in (":", "#", "[", "]", "{", "}", '"', "\n")) or s != s.strip():
        return json.dumps(s, ensure_ascii=False)
    return s


def _fallback_dump(obj: Any, indent: int = 0) -> str:
    pad = " " * indent
    if isinstance(obj, dict):
        if not obj:
            return f"{pad}{{}}\n"
        lines: List[str] = []
        for k, v in obj.items():
            if isinstance(v, (dict, list)) and v:
                lines.append(f"{pad}{k}:")
                lines.append(_fallback_dump(v, indent + 2).rstrip("\n"))
            elif isinstance(v, list) and not v:
                lines.append(f"{pad}{k}: []")
            elif isinstance(v, dict) and not v:
                lines.append(f"{pad}{k}: {{}}")
            else:
                lines.append(f"{pad}{k}: {_format_scalar(v)}")
        return "\n".join(lines) + "\n"
    if isinstance(obj, list):
        if not obj:
            return f"{pad}[]\n"
        lines = []
        for item in obj:
            if isinstance(item, dict) and item:
                items = list(item.items())
                k0, v0 = items[0]
                if isinstance(v0, (dict, list)) and v0:
                    lines.append(f"{pad}- {k0}:")
                    lines.append(_fallback_dump(v0, indent + 4).rstrip("\n"))
                else:
                    lines.append(f"{pad}- {k0}: {_format_scalar(v0)}")
                for kn, vn in items[1:]:
                    if isinstance(vn, (dict, list)) and vn:
                        lines.append(f"{pad}  {kn}:")
                        lines.append(_fallback_dump(vn, indent + 4).rstrip("\n"))
                    else:
                        lines.append(f"{pad}  {kn}: {_format_scalar(vn)}")
            else:
                lines.append(f"{pad}- {_format_scalar(item)}")
        return "\n".join(lines) + "\n"
    return f"{pad}{_format_scalar(obj)}\n"


def safe_load(text: str) -> Any:
    if _pyyaml is not None:
        return _pyyaml.safe_load(text)
    return _fallback_load(text)


def safe_dump(data: Any) -> str:
    if _pyyaml is not None:
        return _pyyaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    return _fallback_dump(data)
