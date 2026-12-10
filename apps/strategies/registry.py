import importlib
import inspect
import pkgutil

from .exceptions import StrategyRegistryError


REQUIRED_METHODS = [
    "initialize",
    "validate",
    "analyze_market",
    "generate_signal",
    "calculate_confidence",
    "calculate_stop_loss",
    "calculate_take_profit",
    "calculate_position_size",
    "execute",
    "shutdown",
]


class StrategyRegistry:
    def __init__(self):
        self._strategies = {}

    def register(self, strategy_cls):
        missing = [
            method
            for method in REQUIRED_METHODS
            if not callable(getattr(strategy_cls, method, None))
        ]
        if missing:
            raise StrategyRegistryError(
                f"{strategy_cls.__name__} missing {missing}"
            )
        self._strategies[
            getattr(strategy_cls, "slug", strategy_cls.__name__)
        ] = strategy_cls
        return strategy_cls

    def get(self, slug):
        return self._strategies.get(slug)

    def all(self):
        return dict(self._strategies)

    def discover(self):
        from .built_in import BUILT_IN_STRATEGIES

        for strategy_cls in BUILT_IN_STRATEGIES:
            self.register(strategy_cls)

        self.discover_plugins()
        return self

    def discover_plugins(self, package="apps.strategies.plugins"):
        # Third-party strategy plugins are optional. Built-in strategies remain
        # the canonical catalog when the optional plugin package is not shipped.
        # Only suppress absence of the requested package itself; import errors
        # inside an installed plugin must still fail loudly.
        try:
            module = importlib.import_module(package)
        except ModuleNotFoundError as exc:
            if exc.name == package:
                return self
            raise

        for info in pkgutil.iter_modules(module.__path__, package + "."):
            plugin_module = importlib.import_module(info.name)
            for _, strategy_cls in inspect.getmembers(
                plugin_module, inspect.isclass
            ):
                if all(
                    callable(getattr(strategy_cls, method, None))
                    for method in REQUIRED_METHODS
                ):
                    self.register(strategy_cls)

        return self


registry = StrategyRegistry().discover()
