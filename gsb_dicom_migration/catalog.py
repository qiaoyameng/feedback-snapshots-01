"""Device sheet / terminal-profile persistence and VR hint assembly."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .model import ScenarioConfig
from .tags import TagPath, parse_tag, tag_hex


def dump_json(path: str | Path, payload: Any) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )
    return target


def load_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def path_leaf_tag(path: TagPath) -> int:
    last = path[-1]
    return last[0] if isinstance(last, tuple) else last


def path_sequence_tags(path: TagPath) -> list[int]:
    tags: list[int] = []
    for step in path[:-1]:
        if isinstance(step, tuple):
            tags.append(step[0])
        else:
            tags.append(step)
    return tags


@dataclass
class PrivateFieldDecl:
    tag: int
    vr: str
    name: str

    def to_dict(self) -> dict[str, Any]:
        return {"tag": tag_hex(self.tag), "vr": self.vr, "name": self.name}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "PrivateFieldDecl":
        return cls(tag=parse_tag(raw["tag"]), vr=raw["vr"], name=raw["name"])


@dataclass
class TerminalProfile:
    """A terminal generation's existing declarations for private sub-items."""

    profile_id: str
    generation: str
    description: str = ""
    # creator string -> tag -> declaration
    creators: dict[str, dict[int, PrivateFieldDecl]] = field(default_factory=dict)

    def vr_for(self, creator: str, tag_value: int) -> str | None:
        return self.creators.get(creator, {}).get(tag_value, PrivateFieldDecl(tag=0, vr="", name="")).vr or None

    def fields_for(self, creator: str) -> dict[int, PrivateFieldDecl]:
        return self.creators.get(creator, {})

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "generation": self.generation,
            "description": self.description,
            "creators": {
                creator: [decl.to_dict() for decl in fields.values()]
                for creator, fields in self.creators.items()
            },
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TerminalProfile":
        creators: dict[str, dict[int, PrivateFieldDecl]] = {}
        for creator, entries in raw.get("creators", {}).items():
            creators[creator] = {
                decl.tag: decl
                for decl in (PrivateFieldDecl.from_dict(e) for e in entries)
            }
        return cls(
            profile_id=raw["profile_id"],
            generation=raw["generation"],
            description=raw.get("description", ""),
            creators=creators,
        )


def save_config_bundle(
    config_dir: str | Path,
    config: ScenarioConfig,
    old_profile: TerminalProfile | None = None,
    new_profile: TerminalProfile | None = None,
) -> dict[str, Path]:
    config_dir = Path(config_dir)
    paths = {
        "device_sheet": dump_json(config_dir / "device_sheet.json", config.to_dict()),
    }
    if old_profile is not None:
        paths["old_station_profile"] = dump_json(
            config_dir / "old_station_profile.json", old_profile.to_dict()
        )
    if new_profile is not None:
        paths["new_terminal_profile"] = dump_json(
            config_dir / "new_terminal_profile.json", new_profile.to_dict()
        )
    return paths


def load_config(config_path: str | Path) -> ScenarioConfig:
    return ScenarioConfig.from_dict(load_json(config_path))


def load_old_profile(path: str | Path) -> TerminalProfile:
    return TerminalProfile.from_dict(load_json(path))


def build_vr_hints(
    config: ScenarioConfig,
    old_profile: TerminalProfile | None = None,
    extra_hints: dict[int, str] | None = None,
) -> dict[int, str]:
    """Assemble tag->VR hints for parsing incoming Implicit VR originals.

    Every known private leaf gets its declared VR; every path step that is a
    sequence gets ``SQ`` so the structural parser navigates nested items.
    """
    hints: dict[int, str] = {}

    def add_path(path: TagPath, leaf_vr: str | None) -> None:
        for seq_tag in path_sequence_tags(path):
            hints[seq_tag] = "SQ"
        if leaf_vr:
            hints[path_leaf_tag(path)] = leaf_vr

    for mapping in config.mappings:
        add_path(mapping.locator, mapping.vr)
    for segment in config.segments:
        add_path(segment.locator, segment.vr if hasattr(segment, "vr") else None)
        add_path(segment.control_locator, segment.control_vr)
    for auth in config.authorizations:
        add_path(auth.token_locator, "SH")
    if config.directive is not None:
        hints[config.directive.wiring_tag] = config.directive.wiring_vr
        for protected in config.directive.protected_tags:
            hints.setdefault(protected, "UN")
    if old_profile is not None:
        for fields in old_profile.creators.values():
            for decl in fields.values():
                hints[decl.tag] = decl.vr
    if extra_hints:
        hints.update(extra_hints)
    return hints
