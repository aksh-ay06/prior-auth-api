from dataclasses import dataclass


@dataclass(frozen=True)
class Page:
    limit: int = 50
    offset: int = 0
