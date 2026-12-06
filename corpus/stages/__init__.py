"""The refresh stages. Importing this package registers each stage with ``corpus.refresh``."""

from corpus.stages import (
    check_changes,  # noqa: F401  (imported to register the stage)
    fetch,  # noqa: F401  (imported to register the stage)
    validate,  # noqa: F401
)
