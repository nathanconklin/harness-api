"""Strategies are installed by the server. Only test registries accept fixtures."""

from ..common import require
from .native import NativeSearch


class SearchRegistry:
    def __init__(self, registry):
        self.simulation = registry.simulation
        self.backends = {"native": NativeSearch(registry)}

    def register_fixture(self, strategy):
        require(self.simulation and strategy.name in ("native", "managed"), 403, "fixture_only")
        self.backends[strategy.name] = strategy

    def get(self, name):
        return self.backends.get(name)
