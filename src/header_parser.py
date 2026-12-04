import os
import re
from typing import Dict, List, Optional, Any


class PropertyInfo:
    def __init__(
        self,
        name: str,
        prop_type: str,
        offset: int,
        size: int = 0,
        mask: int = 0,
        dim: int = 1,
        is_bitfield: bool = False,
    ):
        self.name = name
        self.type = prop_type
        self.offset = offset
        self.size = size
        self.mask = mask
        self.dim = dim
        self.is_bitfield = is_bitfield
        self.is_obfuscated = self._check_obfuscated(name)
        self.hash_key = f"*{name[1:]}" if self.is_obfuscated else None

    @staticmethod
    def _check_obfuscated(name: str) -> bool:
        if (name.startswith("_") or name.startswith("*")) and len(name) == 11:
            return all(c in "0123456789abcdefABCDEF" for c in name[1:])
        return False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "type": self.type,
            "offset": self.offset,
            "size": self.size,
            "mask": self.mask,
            "dim": self.dim,
            "is_bitfield": self.is_bitfield,
            "is_obfuscated": self.is_obfuscated,
            "hash_key": self.hash_key,
        }


class StructInfo:
    def __init__(
        self,
        raw_name: str,
        raw_super: Optional[str] = None,
        module: str = "",
        props: Optional[List[PropertyInfo]] = None,
    ):
        self.raw_name = raw_name
        self.raw_super = raw_super
        self.clean_name = self._clean_prefix(raw_name)
        self.clean_super = self._clean_prefix(raw_super) if raw_super else None
        self.module = module
        self.props = props or []
        self.is_obfuscated = PropertyInfo._check_obfuscated(self.clean_name)
        self.hash_key = f"*{self.clean_name[1:]}" if self.is_obfuscated else None

    @staticmethod
    def _clean_prefix(name: str) -> str:
        if not name:
            return name
        if len(name) > 1 and name[0] in ("F", "U", "A") and (name[1].isupper() or name[1] == "_"):
            return name[1:]
        if len(name) == 12 and name.startswith("E_"):
            return name[1:]
        return name

    def to_dict(self) -> Dict[str, Any]:
        return {
            "raw_name": self.raw_name,
            "clean_name": self.clean_name,
            "raw_super": self.raw_super,
            "clean_super": self.clean_super,
            "module": self.module,
            "is_obfuscated": self.is_obfuscated,
            "hash_key": self.hash_key,
            "props": [p.to_dict() for p in self.props],
        }


class HeaderParser:
    PROP_PATTERN = re.compile(
        r"^([A-Za-z0-9_<>:,\s\*\-]+?)\s+([A-Za-z0-9_*\-]+)(?:\[(0x[0-9A-Fa-f]+|\d+)\])?(?:\s*:\s*(\d+))?;\s*//\s*(0x[0-9A-Fa-f]+)(?:\((0x[0-9A-Fa-f]+)\))?(?:\s*mask\s*(0x[0-9A-Fa-f]+))?"
    )
    STRUCT_PATTERN = re.compile(
        r"^(?:struct|class)\s+(?:alignas\(\d+\)\s+)?([A-Za-z0-9_*\-]+)(?:\s*:\s*(?:public\s+)?([A-Za-z0-9_*\-]+))?[^{;]*\{([^}]*)\}",
        re.MULTILINE,
    )
    INT_TYPE_MAP = {
        "int8": "int8_t",
        "uint8": "uint8_t",
        "int16": "int16_t",
        "uint16": "uint16_t",
        "int32": "int32_t",
        "uint32": "uint32_t",
        "int64": "int64_t",
        "uint64": "uint64_t",
    }

    def __init__(self, sdk_dump_path: str):
        self.sdk_dump_path = sdk_dump_path
        self.structs: Dict[str, StructInfo] = {}
        self.raw_structs: Dict[str, StructInfo] = {}

    @staticmethod
    def _normalize_struct_name(name: Optional[str]) -> Optional[str]:
        if not name:
            return name
        return re.sub(r"^([EFUA])\*([0-9a-fA-F]{10})$", r"\1_\2", name)

    @staticmethod
    def _normalize_prop_name(name: str) -> str:
        if name.startswith("*") and len(name) == 11 and all(c in "0123456789abcdefABCDEF" for c in name[1:]):
            return f"_{name[1:]}"
        return name

    @classmethod
    def _normalize_prop_type(cls, prop_type: str, is_bitfield: bool) -> str:
        if is_bitfield and prop_type == "char":
            return "bool"
        t = re.sub(r"\benum\s+(?:class\s+)?\*([0-9a-fA-F]{10})\b", r"E_\1", prop_type)
        t = re.sub(r"\b(?:struct|class|enum\s+class|enum)\s+", "", t)
        t = re.sub(r"([EFUA])\*([0-9a-fA-F]{10})", r"\1_\2", t)
        t = re.sub(r"(?<![A-Za-z0-9_])\*([0-9a-fA-F]{10})", r"E_\1", t)
        t = re.sub(
            r"\b(u?int(?:8|16|32|64))\b",
            lambda m: cls.INT_TYPE_MAP[m.group(1)],
            t,
        )
        return t.strip()

    def parse(self) -> Dict[str, StructInfo]:
        if not os.path.exists(self.sdk_dump_path):
            raise FileNotFoundError(f"SDK dump directory not found: {self.sdk_dump_path}")

        target_dir = self.sdk_dump_path
        for candidate in ("DUMP", "Files", "SDK", "Headers", "dump", "files", "sdk", "headers"):
            candidate_dir = os.path.join(self.sdk_dump_path, candidate)
            if os.path.isdir(candidate_dir):
                target_dir = candidate_dir
                break

        for root, _, files in os.walk(target_dir):
            for file in files:
                if file.endswith(".h"):
                    file_path = os.path.join(root, file)
                    module_name = file.split("_")[0] if "_" in file else file.replace(".h", "")
                    self._parse_header_file(file_path, module_name)

        self._deduplicate_inherited_props()

        return self.structs

    def _deduplicate_inherited_props(self):
        ancestor_cache: Dict[str, set] = {}

        def get_ancestor_props(raw_name: str) -> set:
            if raw_name in ancestor_cache:
                return ancestor_cache[raw_name]
            res = set()
            seen = {raw_name}
            cur = self.raw_structs.get(raw_name)
            sup_name = cur.raw_super if cur else None
            while sup_name and sup_name in self.raw_structs and sup_name not in seen:
                seen.add(sup_name)
                sup_obj = self.raw_structs[sup_name]
                for p in sup_obj.props:
                    res.add((p.offset, p.name))
                sup_name = sup_obj.raw_super
            ancestor_cache[raw_name] = res
            return res

        for raw_name, struct_obj in self.raw_structs.items():
            if not struct_obj.props or not struct_obj.raw_super:
                continue
            anc_props = get_ancestor_props(raw_name)
            if anc_props and all((p.offset, p.name) in anc_props for p in struct_obj.props):
                struct_obj.props = []

    def _parse_header_file(self, file_path: str, module: str):
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            content = f.read()

        for match in self.STRUCT_PATTERN.finditer(content):
            raw_name = self._normalize_struct_name(match.group(1))
            raw_super = self._normalize_struct_name(match.group(2))
            body = match.group(3)

            props: List[PropertyInfo] = []
            bit_cursor: Dict[int, int] = {}
            for line in body.split("\n"):
                line = line.strip()
                if not line or "// 0x" not in line or line.startswith("//"):
                    continue
                if "UnknownData" in line or "BITFIELD" in line:
                    continue

                prop_match = self.PROP_PATTERN.match(line)
                if prop_match:
                    prop_type = prop_match.group(1).strip()
                    prop_name = prop_match.group(2).strip()
                    arr_dim = int(prop_match.group(3), 0) if prop_match.group(3) else 1
                    bit_width = int(prop_match.group(4)) if prop_match.group(4) else 0
                    offset = int(prop_match.group(5), 16)
                    size = int(prop_match.group(6), 16) if prop_match.group(6) else 0
                    explicit_mask = int(prop_match.group(7), 16) if prop_match.group(7) else 0

                    if bit_width > 0:
                        bit_pos = bit_cursor.get(offset, 0)
                        mask = explicit_mask if explicit_mask > 0 else (((1 << bit_width) - 1) << bit_pos)
                        bit_cursor[offset] = bit_pos + bit_width
                    else:
                        mask = explicit_mask

                    if prop_name.startswith("pad_") or " pad_" in line:
                        continue

                    is_bitfield = mask > 0 or bit_width > 0 or (" : " in line and "mask" in line)
                    norm_name = self._normalize_prop_name(prop_name)
                    norm_type = self._normalize_prop_type(prop_type, is_bitfield)

                    props.append(
                        PropertyInfo(
                            name=norm_name,
                            prop_type=norm_type,
                            offset=offset,
                            size=size,
                            mask=mask,
                            dim=arr_dim,
                            is_bitfield=is_bitfield,
                        )
                    )

            struct_obj = StructInfo(
                raw_name=raw_name,
                raw_super=raw_super,
                module=module,
                props=props,
            )

            self.raw_structs[raw_name] = struct_obj
            self.structs[struct_obj.clean_name] = struct_obj


def parse_sdk(sdk_path: str) -> Dict[str, StructInfo]:
    parser = HeaderParser(sdk_path)
    return parser.parse()
