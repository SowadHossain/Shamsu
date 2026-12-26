"""Disk-backed project category registry for SHAMSU v2.3."""
from shamsu.registry.blueprints import (
    BlueprintResolution,
    StackBlueprint,
    blueprint_by_id,
    resolve_blueprints,
)
from shamsu.registry.detector import CategoryDecision, detect_category
from shamsu.registry.loader import load_registry_entry
from shamsu.registry.scaffold import ScaffoldResult, scaffold_template
from shamsu.registry.schema import Category, DefinitionOfDone, DoDItem, Hole, Manifest, RegistryEntry

__all__ = [
    "Category",
    "CategoryDecision",
    "DefinitionOfDone",
    "DoDItem",
    "Hole",
    "Manifest",
    "RegistryEntry",
    "ScaffoldResult",
    "BlueprintResolution",
    "StackBlueprint",
    "blueprint_by_id",
    "detect_category",
    "load_registry_entry",
    "resolve_blueprints",
    "scaffold_template",
]
