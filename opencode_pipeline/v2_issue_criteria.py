"""V2-only reading of acceptance headings; never mutate the bound issue."""
from __future__ import annotations

import re

from .gitlab_client import ACCEPTANCE_SECTION, extract_acceptance_criteria

# Accept the exact Markdown bold heading used by the operator's issue template.
# Only the parsing view changes; the original description remains authenticated.
_BOLD = re.compile(
    rf"^(##[ \t]+)\*\*({ACCEPTANCE_SECTION})\*\*([ \t]*\r?)$",
    re.MULTILINE | re.IGNORECASE,
)


def criteria(body: str) -> list[str]:
    return extract_acceptance_criteria(_BOLD.sub(r"\1\2\3", body))
