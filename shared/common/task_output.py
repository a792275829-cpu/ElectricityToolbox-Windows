"""Structured results from CLI tools launched by the GUI or service."""
from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from shared.common.redaction import redact

STRUCTURED_TOOLS = frozenset({"online-energy", "report", "market-table", "market-report", "wind-forecast"})
RESULT_FILE_ENV = "TOOLBOX_TASK_RESULT_FILE"
RESULT_PREFIX = "TOOLBOX_RESULT="


@dataclass(frozen=True)
class TaskOutput:
    outputs: tuple[Path, ...] = ()
    warnings: tuple[str, ...] = ()
    artifacts: tuple[tuple[str, Path], ...] = ()

    @classmethod
    def combine(cls, steps):
        steps = list(steps)
        return cls(
            tuple(dict.fromkeys(path for step in steps for path in step.outputs)),
            tuple(dict.fromkeys(warning for step in steps for warning in step.warnings)),
            tuple(dict(pair for step in steps for pair in step.artifacts).items()),
        )

    @classmethod
    def from_result(cls, value):
        return cls(
            tuple(Path(path) for path in value.get("outputs", ())), tuple(value.get("warnings", ())),
            tuple((key, Path(path)) for key, path in value.get("artifacts", {}).items()),
        )

    def as_result(self):
        return dict(outputs=[str(path) for path in self.outputs], warnings=list(self.warnings),
                    artifacts={key: str(path) for key, path in self.artifacts})


def record_task_output(*, outputs=(), warnings=(), artifacts=None):
    result_file = os.environ.get(RESULT_FILE_ENV)
    if not result_file:
        return
    named = tuple((key, Path(path).resolve()) for key, path in (artifacts or {}).items())
    paths = tuple(Path(path).resolve() for path in outputs) + tuple(path for _, path in named)
    result = TaskOutput(paths, tuple(redact(str(warning)) for warning in warnings), named)
    with Path(result_file).open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(result.as_result(), ensure_ascii=False) + "\n")


@contextmanager
def capture_task_output(env):
    with TemporaryDirectory(prefix="toolbox-result-") as directory:
        result_file = Path(directory) / "result.jsonl"

        def read():
            if not result_file.exists():
                return TaskOutput()
            with result_file.open(encoding="utf-8") as stream:
                return TaskOutput.combine(TaskOutput.from_result(json.loads(line)) for line in stream)

        yield {**env, RESULT_FILE_ENV: str(result_file)}, read
