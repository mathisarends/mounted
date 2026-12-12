"""App-local, typed configuration. Import only at the composition boundary."""

from collections.abc import Callable
from pathlib import Path
from typing import Self

from pydantic import ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict, SettingsError

from .declarations import Plugin, Service
from .graph import BuildError


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MOUNTED_",
        env_nested_delimiter="__",
        frozen=True,
        hide_input_in_errors=True,
        extra="forbid",
        env_file_encoding="utf-8",
    )

    @classmethod
    def load(
        cls, *, prefix: str | None = None, env_file: str | Path | None = None, **values
    ) -> Self:
        """Explicit values override process variables, then an optional dotenv file."""
        prefix = cls.model_config["env_prefix"] if prefix is None else prefix
        try:
            return cls(_env_prefix=prefix, _env_file=env_file, **values)
        except (ValidationError, SettingsError, OSError) as exc:
            fields = []
            if isinstance(exc, ValidationError):
                for item in exc.errors(include_input=False, include_context=False):
                    # Only use known field names. Unknown keys and custom error messages
                    # can contain arbitrary input.
                    name = next(iter(item["loc"]), None)
                    if name in cls.model_fields:
                        fields.append(f"{prefix}{name.upper()} ({item['type']})")
            issue = ", ".join(sorted(set(fields))) or "Invalid settings source"
            raise BuildError(
                "settings",
                cls.__name__,
                cls,
                issue,
                "Check environment variables and typed configuration",
            ) from None

    def service(self) -> Service:
        def configured() -> Self:
            return self.model_copy(deep=True)

        return Service(type(self), configured)

    def plugin(self, factory: Callable[[Self], Plugin]) -> Plugin:
        """Bind this configuration and group the corresponding plugin under one owner."""
        return Configured(self, factory(self.model_copy(deep=True)))


class Configured(Plugin):
    def __init__(self, settings: Settings, plugin: Plugin):
        self.services = (settings.service(),)
        self.plugins = (plugin,)
