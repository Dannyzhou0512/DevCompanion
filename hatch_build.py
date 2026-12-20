"""Remove Hatchling's automatically force-included Git ignore file from the sdist."""
from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class CustomBuildHook(BuildHookInterface):
    def initialize(self, version, build_data):
        includes = build_data["force_include"]
        for source, destination in tuple(includes.items()):
            if destination == ".gitignore":
                del includes[source]
