"""The refresh stages. Importing this package registers each stage with ``corpus.refresh``."""

from corpus.stages import (
    build,  # noqa: F401  (imported to register the stage)
    check_changes,  # noqa: F401  (imported to register the stage)
    fetch,  # noqa: F401
    golden_health,  # noqa: F401
    index,  # noqa: F401
    validate,  # noqa: F401
)
