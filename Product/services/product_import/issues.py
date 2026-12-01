"""Errors (block the import) and warnings (shown, import may go on)."""
from dataclasses import asdict, dataclass
from typing import List, Optional

ERROR, WARNING = 'error', 'warning'


@dataclass
class Issue:
    level: str
    row: Optional[int]      # Excel row number, None for file-level issues
    column: Optional[str]
    value: Optional[str]
    message: str

    def as_dict(self):
        return asdict(self)


class Issues:
    def __init__(self):
        self.items: List[Issue] = []

    def add(self, level, row, column, value, message):
        if value is not None:
            value = str(value)
            if len(value) > 120:
                value = value[:117] + '...'
        self.items.append(Issue(level, row, column, value, message))

    def error(self, row, column, value, message):
        self.add(ERROR, row, column, value, message)

    def warning(self, row, column, value, message):
        self.add(WARNING, row, column, value, message)

    @property
    def errors(self):
        return [i for i in self.items if i.level == ERROR]

    @property
    def warnings(self):
        return [i for i in self.items if i.level == WARNING]
