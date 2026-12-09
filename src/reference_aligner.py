import difflib
import gzip
import json
import os
import re
from collections import Counter, defaultdict
from typing import Dict, List, Optional, Set, Tuple

from .header_parser import PropertyInfo, StructInfo

TSL_MODULE_GROUP = {
    "TslGame",
    "TslGameMode",
    "TslGameUI",
    "TslGDL",
    "TslCommon",
    "TslGameCore",
    "TslGameReplay",
    "TslLobby",
}

COMMON_PRIMITIVE_TYPES = {
    "float",
    "double",
    "bool",
    "int32_t",
    "uint32_t",
    "int64_t",
    "uint64_t",
    "int16_t",
    "uint16_t",
    "int8_t",
    "uint8_t",
    "FName",
    "FString",
    "FText",
    "FVector",
    "FVector2D",
    "FVector4",
    "FRotator",
    "FQuat",
    "FTransform",
    "FLinearColor",
    "FColor",
    "FGuid",
    "FBox",
    "FBox2D",
    "UClass*",
    "UObject*",
    "AActor*",
}


def _mod_group(module: str) -> str:
    if module in TSL_MODULE_GROUP or module.startswith("Tsl"):
        return "TSL"
    return module


def _canonicalize_type(t: str) -> str:
    t = t.replace("FMulticastScriptDelegate", "FMulticastDelegate")
    if t == "FScriptDelegate":
        t = "DelegateProperty"
    t = re.sub(r"\bTEnumAsByte<([^<>]+)>", r"\1", t)
    t = re.sub(r"\b(?:TSubclassOf|TSoftClassPtr|TAssetSubclassOf)<[^>]+>", "UClass*", t)
    t = re.sub(
        r"\b(?:TSoftObjectPtr|TWeakObjectPtr|TEncryptedObjectPtr|TLazyObjectPtr|TAssetPtr)<([^<>]+)>",
        r"\1*",
        t,
    )
    if t.startswith("TSet<") and t.endswith(">"):
        t = "SetProperty"
    return t.strip()


def load_clean_sdk_reference(ref_path: str) -> Tuple[Dict[str, StructInfo], Dict[str, List[str]]]:
    """Load compact pre-obfuscation clean SDK structs and enums from .json or .json.gz."""
    if ref_path.endswith(".gz"):
        with gzip.open(ref_path, "rt", encoding="utf-8") as f:
            payload = json.load(f)
    else:
        with open(ref_path, "r", encoding="utf-8") as f:
            payload = json.load(f)

    structs: Dict[str, StructInfo] = {}
    for clean_name, entry in payload.get("structs", {}).items():
        raw_name, raw_super, module, raw_props = entry
        props = [
            PropertyInfo(
                name=p[0],
                prop_type=p[1],
                offset=p[2],
                size=p[3],
                mask=p[4],
                dim=p[5],
                is_bitfield=bool(p[6]),
            )
            for p in raw_props
        ]
        s = StructInfo(raw_name=raw_name, raw_super=raw_super, module=module, props=props)
        structs[clean_name] = s

    enums: Dict[str, List[str]] = payload.get("enums", {})
    return structs, enums


def parse_sdk_enums(sdk_dump_path: str) -> Dict[str, Tuple[str, List[str]]]:
    """Parse enum definitions from an SDK dump directory.

    Returns {enum_name_or_hash: (module, [value_names_excluding_MAX])}.
    """
    if not sdk_dump_path or not os.path.exists(sdk_dump_path):
        return {}

    target_dir = sdk_dump_path
    for candidate in ("DUMP", "Files", "SDK", "Headers", "dump", "files", "sdk", "headers"):
        candidate_dir = os.path.join(sdk_dump_path, candidate)
        if os.path.isdir(candidate_dir):
            target_dir = candidate_dir
            break

    enums: Dict[str, Tuple[str, List[str]]] = {}
    enum_re = re.compile(
        r"^enum\s+(?:class\s+)?([A-Za-z0-9_*\-]+)\s*(?::\s*[\w\s]+)?\{([^}]*)\}",
        re.MULTILINE,
    )
    for root, _, files in os.walk(target_dir):
        for fn in files:
            if not fn.endswith(".h") and not fn.endswith(".hpp"):
                continue
            mod = fn.split("_")[0] if "_" in fn else os.path.splitext(fn)[0]
            try:
                with open(os.path.join(root, fn), "r", encoding="utf-8", errors="ignore") as f:
                    content = f.read()
            except OSError:
                continue
            for m in enum_re.finditer(content):
                en = m.group(1).strip()
                if en.startswith("E_") and len(en) == 12 and all(c in "0123456789abcdefABCDEF" for c in en[2:]):
                    en = f"*{en[2:]}"
                elif en.startswith("_") and len(en) == 11 and all(c in "0123456789abcdefABCDEF" for c in en[1:]):
                    en = f"*{en[1:]}"
                vals: List[str] = []
                for line in m.group(2).splitlines():
                    line = line.strip().rstrip(",").strip()
                    if not line or line.startswith("//"):
                        continue
                    vname = line.split("=")[0].strip()
                    if not vname or vname.endswith("_MAX"):
                        continue
                    # Strip enum prefix if dumper emits EnumName__ValName
                    if "__" in vname:
                        vname = vname.split("__", 1)[1]
                    if vname.startswith("_") and len(vname) == 11 and all(c in "0123456789abcdefABCDEF" for c in vname[1:]):
                        vname = f"*{vname[1:]}"
                    vals.append(vname)
                enums[en] = (mod, vals)
    return enums


class CleanSDKReferenceAligner:
    """High-precision structural aligner mapping a clean pre-obfuscation SDK
    schema onto an obfuscated PUBG SDK dump with global hash-consistency voting."""

    def __init__(
        self,
        clean_structs: Dict[str, StructInfo],
        target_structs: Dict[str, StructInfo],
        clean_enums: Optional[Dict[str, List[str]]] = None,
        target_enums: Optional[Dict[str, Tuple[str, List[str]]]] = None,
    ):
        self.clean = clean_structs
        self.target = target_structs
        self.clean_enums = clean_enums or {}
        self.target_enums = target_enums or {}
        self.common_names: Set[str] = set(clean_structs.keys()) & set(target_structs.keys())
        self.clean_keys: Set[str] = set(clean_structs.keys())
        self.target_keys: Set[str] = set(target_structs.keys())
        self.struct_pairing: Dict[str, str] = {}
        self.paired_targets: Set[str] = set()
        self.known_hashes: Dict[str, str] = {}
        self.enum_votes: Dict[str, Counter] = defaultdict(Counter)
        self.resolved_mappings: Dict[str, str] = {}
        self.enum_resolved: Dict[str, str] = {}
        self.enum_val_resolved: Dict[str, str] = {}
        self.dropped_conflicts: int = 0

    def _norm_type(self, t: str, is_target: bool) -> str:
        t = _canonicalize_type(t)
        if not is_target:
            for m_c in re.finditer(r"\b([FUA])([A-Z]\w+)\b", t):
                cand = m_c.group(2)
                if cand in self.struct_pairing:
                    t = re.sub(
                        rf"\b{m_c.group(1)}{cand}\b",
                        f"{m_c.group(1)}{self.struct_pairing[cand]}",
                        t,
                    )
        return t

    def _generic_obf_type(self, t: str, is_target: bool) -> str:
        t = _canonicalize_type(t)
        t = re.sub(r"([EFUA]?)_[0-9a-fA-F]{10}", r"\1_OBF", t)
        if not is_target:
            for m_c in re.finditer(r"\b([FUA])([A-Z]\w+)\b", t):
                cand = m_c.group(2)
                if cand in self.clean_keys and cand not in self.common_names:
                    t = re.sub(rf"\b{m_c.group(1)}{cand}\b", f"{m_c.group(1)}_OBF", t)
        return t

    def _is_compatible(self, p: PropertyInfo, l: PropertyInfo) -> bool:
        if p.is_bitfield or l.is_bitfield:
            return p.is_bitfield and l.is_bitfield
        pt = self._norm_type(p.type, False)
        lt = self._norm_type(l.type, True)
        if pt == lt:
            return True
        if (pt == f"E{lt}" and lt and lt[0].isupper()) or (lt == f"E{pt}" and pt and pt[0].isupper()):
            return True
        if pt in ("float", "double") and lt in ("float", "double"):
            return True
        if pt in ("uint8_t", "bool") and lt in ("uint8_t", "bool") and p.size == 1 and l.size == 1:
            return True
        if "int" in pt and "int" in lt and p.size == l.size and "<" not in pt and "<" not in lt:
            return True
        if re.fullmatch(r"E[A-Z]\w+", pt) and re.fullmatch(r"E_[0-9a-fA-F]{10}", lt):
            return True
        pg = self._generic_obf_type(p.type, False)
        lg = self._generic_obf_type(l.type, True)
        if "E_OBF" in lg:
            pg = re.sub(r"\bE[A-Z]\w+\b", "E_OBF", pg)
        if pg == lg:
            return True
        return False

    def _add_pair(self, c_name: str, t_name: str) -> bool:
        if c_name in self.common_names or t_name in self.common_names:
            return False
        if not t_name.startswith("_") or c_name.startswith("_"):
            return False
        if c_name.endswith("_C") or t_name.endswith("_C"):
            return False
        if c_name in self.struct_pairing or t_name in self.paired_targets:
            return False
        cs = self.clean.get(c_name)
        ts = self.target.get(t_name)
        if not cs or not ts:
            return False
        if cs.raw_name[0] != ts.raw_name[0]:
            return False
        if _mod_group(cs.module) != _mod_group(ts.module):
            return False
        c_clean = {p.name for p in cs.props}
        t_clean = {p.name for p in ts.props if not p.is_obfuscated}
        if c_clean and t_clean and not (c_clean & t_clean):
            return False
        self.struct_pairing[c_name] = t_name
        self.paired_targets.add(t_name)
        return True

    def _extract_struct_token_pairs(self, c_type: str, t_type: str) -> List[Tuple[str, str]]:
        ct = _canonicalize_type(c_type)
        tt = _canonicalize_type(t_type)
        c_toks = [
            (m.group(1), m.group(2))
            for m in re.finditer(r"\b([FUA])([A-Z]\w+)\b", ct)
            if m.group(2) in self.clean_keys and m.group(2) not in self.common_names and not m.group(2).endswith("_C")
        ]
        t_toks = [
            (m.group(1), m.group(2))
            for m in re.finditer(r"\b([FUA])(_[0-9a-fA-F]{10})\b", tt)
            if m.group(2) in self.target_keys and not m.group(2).endswith("_C")
        ]
        if len(c_toks) == len(t_toks) and len(c_toks) > 0:
            return [(cn, tn) for (cp, cn), (tp, tn) in zip(c_toks, t_toks) if cp == tp]
        return []

    def _pair_structs(self):
        # Stage 1: Multi-property clean overlap (>= 2 clean props in target)
        t_clean_sets: Dict[str, Set[str]] = {}
        for t_n, ts in self.target.items():
            if t_n.startswith("_") and not t_n.endswith("_C") and t_n not in self.paired_targets:
                cset = {p.name for p in ts.props if not p.is_obfuscated}
                if len(cset) >= 2:
                    t_clean_sets[t_n] = cset

        cands = []
        for c_n, cs in self.clean.items():
            if c_n in self.common_names or c_n in self.struct_pairing or c_n.endswith("_C"):
                continue
            cset = {p.name for p in cs.props}
            if len(cset) < 2:
                continue
            cmg = _mod_group(cs.module)
            for t_n, tset in t_clean_sets.items():
                ts = self.target[t_n]
                if cmg != _mod_group(ts.module) or cs.raw_name[0] != ts.raw_name[0]:
                    continue
                inter = len(cset & tset)
                if inter < 2:
                    continue
                cov = inter / len(tset)
                if (inter >= 2 and cov == 1.0) or (inter >= 3 and cov >= 0.75):
                    same_mod = 1 if cs.module == ts.module else 0
                    sup_bonus = 1 if (cs.clean_super == ts.clean_super and cs.clean_super) else 0
                    cands.append((same_mod, sup_bonus, inter, cov, -abs(len(cs.props) - len(ts.props)), c_n, t_n))
        cands.sort(reverse=True)
        for _, _, _, _, _, c_n, t_n in cands:
            self._add_pair(c_n, t_n)

        # Stage 1b: Globally unique clean property name within module group + struct kind
        c_prop_idx: Dict[Tuple[str, str, str], List[Tuple[str, PropertyInfo]]] = defaultdict(list)
        for c_n, cs in self.clean.items():
            if c_n in self.common_names or c_n in self.struct_pairing or c_n.endswith("_C"):
                continue
            for p in cs.props:
                if len(p.name) >= 6:
                    c_prop_idx[(_mod_group(cs.module), cs.raw_name[0], p.name)].append((c_n, p))

        t_prop_idx: Dict[Tuple[str, str, str], List[Tuple[str, PropertyInfo]]] = defaultdict(list)
        for t_n, ts in self.target.items():
            if not t_n.startswith("_") or t_n in self.paired_targets or t_n.endswith("_C"):
                continue
            for p in ts.props:
                if not p.is_obfuscated and len(p.name) >= 6:
                    t_prop_idx[(_mod_group(ts.module), ts.raw_name[0], p.name)].append((t_n, p))

        for key, tlist in t_prop_idx.items():
            clist = c_prop_idx.get(key, [])
            if len(clist) == 1 and len(tlist) == 1:
                c_n, cp = clist[0]
                t_n, tp = tlist[0]
                cs, ts = self.clean[c_n], self.target[t_n]
                if not self._is_compatible(cp, tp):
                    continue
                if cs.clean_super and ts.clean_super and not ts.clean_super.startswith("_") and cs.clean_super != ts.clean_super:
                    continue
                if max(len(cs.props), len(ts.props)) <= 3 and len(cs.props) != len(ts.props):
                    continue
                self._add_pair(c_n, t_n)

        # Stage 2 & 3: Iterative transitive propagation + strict unique layout signature
        changed = True
        while changed:
            changed = False
            pairs = [(n, n) for n in sorted(self.common_names)] + list(self.struct_pairing.items())
            for c_n, t_n in pairs:
                cs = self.clean[c_n]
                ts = self.target[t_n]
                if cs.clean_super and ts.clean_super:
                    if self._add_pair(cs.clean_super, ts.clean_super):
                        changed = True

                c_by_name: Dict[str, List[PropertyInfo]] = defaultdict(list)
                for p in cs.props:
                    c_by_name[p.name].append(p)
                t_by_name: Dict[str, List[PropertyInfo]] = defaultdict(list)
                for p in ts.props:
                    rn = self.known_hashes.get(p.hash_key, p.name) if p.is_obfuscated else p.name
                    if not rn.startswith("_") and not rn.startswith("*"):
                        t_by_name[rn].append(p)
                for rn, clist in c_by_name.items():
                    tlist = t_by_name.get(rn, [])
                    if len(clist) == 1 and len(tlist) == 1:
                        for ctok, ttok in self._extract_struct_token_pairs(clist[0].type, tlist[0].type):
                            if self._add_pair(ctok, ttok):
                                changed = True

                # Exact-count packed-adjacent struct match propagation
                if len(cs.props) == len(ts.props) and len(cs.props) >= 1:
                    if all(
                        cp.mask == tp.mask and self._is_compatible(cp, tp) and (tp.is_obfuscated or cp.name == tp.name)
                        for cp, tp in zip(cs.props, ts.props)
                    ):
                        ok_adj = True
                        for k in range(1, len(cs.props)):
                            c_prev, c_cur = cs.props[k - 1], cs.props[k]
                            t_prev, t_cur = ts.props[k - 1], ts.props[k]
                            same_delta = (c_cur.offset - c_prev.offset) == (t_cur.offset - t_prev.offset)
                            c_gap = c_cur.offset - (c_prev.offset + c_prev.size) if c_prev.size > 0 else 99
                            t_gap = t_cur.offset - (t_prev.offset + t_prev.size) if t_prev.size > 0 else 99
                            if not (same_delta or (0 <= c_gap < 8 and 0 <= t_gap < 8)):
                                ok_adj = False
                                break
                        if ok_adj:
                            for cp, tp in zip(cs.props, ts.props):
                                for ctok, ttok in self._extract_struct_token_pairs(cp.type, tp.type):
                                    if self._add_pair(ctok, ttok):
                                        changed = True

            # Stage 3: Strict unique layout signature
            def layout_sig(s: StructInfo, is_target: bool):
                if len(s.props) < 3:
                    return None
                base = s.props[0].offset
                sup = s.clean_super or ""
                if not is_target and sup in self.struct_pairing:
                    sup = self.struct_pairing[sup]
                elif sup.startswith("_") and (sup not in self.paired_targets if is_target else True):
                    sup = "_OBF"
                ptypes = [self._norm_type(p.type, is_target) for p in s.props]
                has_non_prim = any(t not in COMMON_PRIMITIVE_TYPES and "_OBF" not in t for t in ptypes)
                if len(s.props) == 3 and not has_non_prim:
                    return None
                if len(set(ptypes)) < 2 and not has_non_prim:
                    return None
                ptup = tuple((p.offset - base, t, p.mask) for p, t in zip(s.props, ptypes))
                return (_mod_group(s.module), s.raw_name[0], sup, ptup)

            c_by_sig: Dict[tuple, List[str]] = defaultdict(list)
            for c_n, cs in self.clean.items():
                if c_n not in self.common_names and c_n not in self.struct_pairing and not c_n.endswith("_C"):
                    sig = layout_sig(cs, False)
                    if sig:
                        c_by_sig[sig].append(c_n)
            t_by_sig: Dict[tuple, List[str]] = defaultdict(list)
            for t_n, ts in self.target.items():
                if t_n.startswith("_") and t_n not in self.paired_targets and not t_n.endswith("_C"):
                    sig = layout_sig(ts, True)
                    if sig:
                        t_by_sig[sig].append(t_n)
            for sig, clist in c_by_sig.items():
                tlist = t_by_sig.get(sig, [])
                if len(clist) == 1 and len(tlist) == 1:
                    if self._add_pair(clist[0], tlist[0]):
                        changed = True

    def _align_one_struct(self, cs: StructInfo, ts: StructInfo) -> List[Tuple[str, str, int]]:
        c_props = cs.props
        t_props = ts.props
        if not c_props or not t_props or ts.clean_name.endswith("_C"):
            return []

        existing_clean_t = {p.name for p in t_props if not p.is_obfuscated}
        used_c: Set[int] = set()
        used_t: Set[int] = set()
        matched: List[Tuple[int, int, int]] = []

        def rec(ci: int, ti: int, tier: int):
            used_c.add(ci)
            used_t.add(ti)
            matched.append((ci, ti, tier))

        # Exact full-struct match (identical spacing OR packed-adjacent after nested struct size change)
        if len(c_props) == len(t_props):
            if all(
                cp.mask == tp.mask and self._is_compatible(cp, tp) and (tp.is_obfuscated or cp.name == tp.name)
                for cp, tp in zip(c_props, t_props)
            ):
                ok_adj = True
                for k in range(1, len(c_props)):
                    c_prev, c_cur = c_props[k - 1], c_props[k]
                    t_prev, t_cur = t_props[k - 1], t_props[k]
                    same_delta = (c_cur.offset - c_prev.offset) == (t_cur.offset - t_prev.offset)
                    c_gap = c_cur.offset - (c_prev.offset + c_prev.size) if c_prev.size > 0 else 99
                    t_gap = t_cur.offset - (t_prev.offset + t_prev.size) if t_prev.size > 0 else 99
                    if not (same_delta or (0 <= c_gap < 8 and 0 <= t_gap < 8)):
                        ok_adj = False
                        break
                if ok_adj:
                    for i in range(len(c_props)):
                        rec(i, i, 1)
                    return self._collect_matches(cs, ts, matched, existing_clean_t)

        # Pass 0: Clean property name or already-verified known_hashes
        c_by_name: Dict[str, int] = {}
        for ci, cp in enumerate(c_props):
            if cp.name not in c_by_name:
                c_by_name[cp.name] = ci
        for ti, tp in enumerate(t_props):
            rn = self.known_hashes.get(tp.hash_key) if tp.is_obfuscated else tp.name
            if rn and rn in c_by_name:
                ci = c_by_name[rn]
                if ci not in used_c and self._is_compatible(c_props[ci], tp):
                    rec(ci, ti, 1)

        sorted_m = sorted(matched, key=lambda x: x[0])
        is_shuffled = any(sorted_m[k][1] > sorted_m[k + 1][1] for k in range(len(sorted_m) - 1))

        def get_anchors() -> List[Tuple[int, int]]:
            sm = sorted([(ci, ti) for ci, ti, _ in matched], key=lambda x: x[0])
            if not sm:
                return []
            if not any(sm[k][1] > sm[k + 1][1] for k in range(len(sm) - 1)):
                return sm
            n = len(sm)
            dp = [1] * n
            par = [-1] * n
            for i in range(n):
                for j in range(i):
                    if sm[j][1] < sm[i][1] and dp[j] + 1 > dp[i]:
                        dp[i] = dp[j] + 1
                        par[i] = j
            end = max(range(n), key=lambda i: dp[i])
            chain = []
            while end != -1:
                chain.append(sm[end])
                end = par[end]
            chain.reverse()
            return chain

        # Pass 0.5: Unique rare-type anchors before offset propagation
        c_norm = [self._norm_type(p.type, False) for p in c_props]
        t_norm = [self._norm_type(p.type, True) for p in t_props]
        c_tcount = Counter(c_norm)
        t_tcount = Counter(t_norm)
        rare_cands = []
        for ci, ct in enumerate(c_norm):
            if ci in used_c or ct in COMMON_PRIMITIVE_TYPES or "_OBF" in ct or c_tcount[ct] != 1:
                continue
            if t_tcount.get(ct) == 1:
                ti = t_norm.index(ct)
                if ti not in used_t and self._is_compatible(c_props[ci], t_props[ti]):
                    rare_cands.append((ci, ti))
        if rare_cands:
            anchors0 = get_anchors()
            for ci, ti in rare_cands:
                ok = True
                if not is_shuffled:
                    for ac, at in anchors0:
                        if (ci < ac and ti > at) or (ci > ac and ti < at):
                            ok = False
                            break
                if ok:
                    rec(ci, ti, 2)

        def get_intervals():
            anc = get_anchors()
            if not anc:
                if is_shuffled:
                    return []
                base_d = t_props[0].offset - c_props[0].offset
                return [(-1, -1, base_d, len(c_props), len(t_props), None)]
            ivs = []
            fc, ft = anc[0]
            fd = t_props[ft].offset - c_props[fc].offset
            if fc > 0 and ft > 0 and not is_shuffled:
                base_d = t_props[0].offset - c_props[0].offset
                ivs.append((-1, -1, base_d if c_props[0].offset == t_props[0].offset else None, fc, ft, fd))
            for k in range(len(anc) - 1):
                ca, ta = anc[k]
                cb, tb = anc[k + 1]
                if cb - ca <= 1 or tb - ta <= 1:
                    continue
                da = t_props[ta].offset - c_props[ca].offset
                db = t_props[tb].offset - c_props[cb].offset
                ivs.append((ca, ta, da, cb, tb, db))
            lc, lt = anc[-1]
            ld = t_props[lt].offset - c_props[lc].offset
            if lc < len(c_props) - 1 and lt < len(t_props) - 1 and not is_shuffled:
                ivs.append((lc, lt, ld, len(c_props), len(t_props), None))
            return ivs

        # Pass 1: Bounded uniform-delta & sequential forward/backward offset-delta propagation
        for ca, ta, da, cb, tb, db in get_intervals():
            is_bounded = ca >= 0 and cb < len(c_props)
            if is_bounded and da is not None and da == db:
                c_map = {
                    (c_props[ci].offset + da, c_props[ci].mask): ci
                    for ci in range(ca + 1, cb)
                    if ci not in used_c
                }
                for ti in range(ta + 1, tb):
                    if ti in used_t:
                        continue
                    tp = t_props[ti]
                    ci = c_map.get((tp.offset, tp.mask))
                    if ci is not None and ci not in used_c and self._is_compatible(c_props[ci], tp):
                        rec(ci, ti, 1)
            else:
                if da is not None:
                    c_map = {
                        (c_props[ci].offset + da, c_props[ci].mask): ci
                        for ci in range(ca + 1, cb)
                        if ci not in used_c
                    }
                    for ti in range(ta + 1, tb):
                        if ti in used_t:
                            continue
                        tp = t_props[ti]
                        ci = c_map.get((tp.offset, tp.mask))
                        if ci is not None and ci not in used_c and self._is_compatible(c_props[ci], tp):
                            rec(ci, ti, 2)
                        else:
                            break
                if db is not None:
                    c_map = {
                        (c_props[ci].offset + db, c_props[ci].mask): ci
                        for ci in range(ca + 1, cb)
                        if ci not in used_c
                    }
                    for ti in range(tb - 1, ta, -1):
                        if ti in used_t:
                            continue
                        tp = t_props[ti]
                        ci = c_map.get((tp.offset, tp.mask))
                        if ci is not None and ci not in used_c and self._is_compatible(c_props[ci], tp):
                            rec(ci, ti, 2)
                        else:
                            break

        # Pass 2: Equal-count bounded interval with exact spacing or packed-adjacency
        for ca, ta, da, cb, tb, db in get_intervals():
            if ca >= 0 and cb < len(c_props) and (cb - ca) == (tb - ta):
                sub_c = list(range(ca + 1, cb))
                sub_t = list(range(ta + 1, tb))
                if all(
                    ci not in used_c
                    and ti not in used_t
                    and c_props[ci].mask == t_props[ti].mask
                    and self._is_compatible(c_props[ci], t_props[ti])
                    for ci, ti in zip(sub_c, sub_t)
                ):
                    ok_space = True
                    for k in range(1, len(sub_c)):
                        cp0, cp1 = c_props[sub_c[k - 1]], c_props[sub_c[k]]
                        tp0, tp1 = t_props[sub_t[k - 1]], t_props[sub_t[k]]
                        same_d = (cp1.offset - cp0.offset) == (tp1.offset - tp0.offset)
                        cg = cp1.offset - (cp0.offset + cp0.size) if cp0.size > 0 else 99
                        tg = tp1.offset - (tp0.offset + tp0.size) if tp0.size > 0 else 99
                        if not (same_d or (0 <= cg < 8 and 0 <= tg < 8)):
                            ok_space = False
                            break
                    if ok_space:
                        for ci, ti in zip(sub_c, sub_t):
                            rec(ci, ti, 2)

        # Pass 3: High-specificity contiguous constant-delta type runs
        if not is_shuffled:
            for ca, ta, da, cb, tb, db in get_intervals():
                sub_c = [ci for ci in range(ca + 1, cb) if ci not in used_c]
                sub_t = [ti for ti in range(ta + 1, tb) if ti not in used_t]
                if len(sub_c) < 3 or len(sub_t) < 3:
                    continue
                c_seq = [self._norm_type(c_props[ci].type, False) for ci in sub_c]
                t_seq = [self._norm_type(t_props[ti].type, True) for ti in sub_t]
                sm = difflib.SequenceMatcher(None, c_seq, t_seq, autojunk=False)
                for tag, i1, i2, j1, j2 in sm.get_opcodes():
                    if tag != "equal":
                        continue
                    pairs_block = [(sub_c[i], sub_t[j]) for i, j in zip(range(i1, i2), range(j1, j2))]
                    run: List[Tuple[int, int]] = []
                    run_delta: Optional[int] = None
                    runs = []
                    for ci, ti in pairs_block:
                        d = t_props[ti].offset - c_props[ci].offset
                        if run and d == run_delta and c_props[ci].mask == t_props[ti].mask:
                            run.append((ci, ti))
                        else:
                            if run:
                                runs.append((run_delta, run))
                            run = [(ci, ti)]
                            run_delta = d
                    if run:
                        runs.append((run_delta, run))
                    for _, r in runs:
                        r_types = [t_norm[ti] for _, ti in r]
                        distinct_types = set(r_types)
                        has_non_prim = any(rt not in COMMON_PRIMITIVE_TYPES and "_OBF" not in rt for rt in r_types)
                        if (len(r) >= 4 and len(distinct_types) >= 2) or (
                            len(r) >= 3 and has_non_prim and len(distinct_types) >= 2
                        ):
                            for ci, ti in r:
                                if ci not in used_c and ti not in used_t and self._is_compatible(c_props[ci], t_props[ti]):
                                    rec(ci, ti, 3)

        # Pass 4: Exact-delta adjacent neighbor propagation for shuffled structs
        if is_shuffled and matched:
            changed = True
            while changed:
                changed = False
                for ci_a, ti_a, _ in list(matched):
                    ca_p = c_props[ci_a]
                    ta_p = t_props[ti_a]
                    for step in (-1, 1):
                        ci_n = ci_a + step
                        ti_n = ti_a + step
                        if 0 <= ci_n < len(c_props) and 0 <= ti_n < len(t_props):
                            if ci_n not in used_c and ti_n not in used_t:
                                cp = c_props[ci_n]
                                tp = t_props[ti_n]
                                if (
                                    (cp.offset - ca_p.offset) == (tp.offset - ta_p.offset)
                                    and cp.mask == tp.mask
                                    and self._is_compatible(cp, tp)
                                ):
                                    rec(ci_n, ti_n, 2)
                                    changed = True

        return self._collect_matches(cs, ts, matched, existing_clean_t)

    def _collect_matches(
        self,
        cs: StructInfo,
        ts: StructInfo,
        matched: List[Tuple[int, int, int]],
        existing_clean_t: Set[str],
    ) -> List[Tuple[str, str, int]]:
        results: List[Tuple[str, str, int]] = []
        for ci, ti, tier in matched:
            cp = cs.props[ci]
            tp = ts.props[ti]
            ct = _canonicalize_type(cp.type)
            tt = _canonicalize_type(tp.type)
            c_enums = re.findall(r"\b(E[A-Z]\w+)\b", ct)
            t_enums = re.findall(r"\bE_([0-9a-fA-F]{10})\b", tt)
            if len(c_enums) == len(t_enums) and len(c_enums) > 0:
                for ce, te in zip(c_enums, t_enums):
                    self.enum_votes[f"*{te}"][ce] += 4 - tier
            elif len(t_enums) == 1 and len(c_enums) > 1:
                t_clean_enums = set(re.findall(r"\b(E[A-Z]\w+)\b", tt))
                rem_c = [ce for ce in c_enums if ce not in t_clean_enums]
                if len(rem_c) == 1:
                    self.enum_votes[f"*{t_enums[0]}"][rem_c[0]] += 4 - tier

            if tp.is_obfuscated and tp.hash_key:
                name = cp.name
                if name and not name.startswith("_") and not name.startswith("*") and name not in existing_clean_t:
                    results.append((tp.hash_key, name, tier))
        return results

    def _resolve_enums(self):
        self.enum_resolved = {}
        self.enum_val_resolved = {}
        for eh, ctr in self.enum_votes.items():
            top = ctr.most_common()
            if not top:
                continue
            if len(top) == 1 or top[0][1] >= 3 * top[1][1]:
                ename = top[0][0]
                if eh in self.target_enums and ename in self.clean_enums:
                    _, vals_t = self.target_enums[eh]
                    vals_c = self.clean_enums[ename]
                    if len(vals_t) == len(vals_c) or top[0][1] >= 4:
                        self.enum_resolved[eh] = ename
                        if len(vals_t) == len(vals_c):
                            for vt, vc in zip(vals_t, vals_c):
                                if vt.startswith("*") and len(vt) == 11 and vc and not vc.startswith(("*", "_")):
                                    self.enum_val_resolved[vt] = vc
                elif top[0][1] >= 4:
                    self.enum_resolved[eh] = ename

    def run(self, rounds: int = 5) -> Dict[str, str]:
        for _ in range(rounds):
            self._pair_structs()
            self.enum_votes.clear()
            votes: Dict[str, List[Tuple[str, int]]] = defaultdict(list)

            for c_n, t_n in self.struct_pairing.items():
                ts = self.target[t_n]
                if ts.is_obfuscated and ts.hash_key:
                    votes[ts.hash_key].append((c_n, 1))

            pairs = [(n, n) for n in sorted(self.common_names)] + list(self.struct_pairing.items())
            for c_n, t_n in pairs:
                for h, name, tier in self._align_one_struct(self.clean[c_n], self.target[t_n]):
                    votes[h].append((name, tier))

            new_known: Dict[str, str] = {}
            dropped = 0
            for h, vlist in votes.items():
                by_name: Dict[str, List[int]] = defaultdict(list)
                for name, tier in vlist:
                    by_name[name].append(tier)
                if len(by_name) == 1:
                    new_known[h] = next(iter(by_name))
                else:
                    scores = {n: sum({1: 10, 2: 4, 3: 1}[t] for t in tiers) for n, tiers in by_name.items()}
                    ranked = sorted(scores.items(), key=lambda x: x[1], reverse=True)
                    best_n, best_s = ranked[0]
                    _, sec_s = ranked[1]
                    if best_s >= 10 and best_s >= 3 * sec_s:
                        new_known[h] = best_n
                    else:
                        dropped += 1

            self.dropped_conflicts = dropped
            if new_known == self.known_hashes:
                break
            self.known_hashes = new_known

        self._resolve_enums()
        self.resolved_mappings = dict(self.known_hashes)
        # Only add enum / enum-value mappings that don't conflict with struct/prop mappings
        for k, v in self.enum_resolved.items():
            if k not in self.resolved_mappings:
                self.resolved_mappings[k] = v
        for k, v in self.enum_val_resolved.items():
            if k not in self.resolved_mappings:
                self.resolved_mappings[k] = v
        return self.resolved_mappings
