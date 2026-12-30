"""Support the same installer from the unified CLI and the standalone wheel."""

from .cli import main

raise SystemExit(main())
