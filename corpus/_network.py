"""Use the operating system's trust store for HTTPS (one shared copy for every corpus source)."""

from importlib import import_module
from typing import Protocol, cast


class _TruststoreModule(Protocol):
    def inject_into_ssl(self) -> None:
        ...


def configure_system_trust_store() -> None:
    """Use the OS trust store so HTTPS services work on managed machines."""
    try:
        truststore = cast(_TruststoreModule, import_module("truststore"))
        truststore.inject_into_ssl()
    except ModuleNotFoundError:
        print("[warn] truststore is not installed; HTTPS requests will use Python's default CA bundle")
