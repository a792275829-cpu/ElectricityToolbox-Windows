"""Batch orchestration shared by independent GUI, toolbox, service and CLI."""
from pathlib import Path
import unicodedata

from shared.common.cancellation import TaskCancelled, checkpoint
from shared.native.excel import excel_session
from shared.common.errors import user_error_text
from shared.common.task_output import TaskOutput


def plan_batch_outputs(xlsx_paths, output_dir, *, suffix="_分析报告.html"):
    """Validate the complete batch before creating any output."""
    output_dir = Path(output_dir)
    targets, planned = {}, []
    for source in xlsx_paths:
        source = Path(source)
        output = output_dir / f"{source.stem}{suffix}"
        key = unicodedata.normalize("NFC", output.name).casefold()
        previous = targets.get(key)
        if previous is not None and previous.resolve() != source.resolve():
            raise ValueError(f"分析报告输出文件名冲突：{previous} 与 {source} 都将写入 {output.name}。请更改输入文件名或分批选择不同输出目录。")
        targets[key] = source
        planned.append((source, output))
    return planned


def iter_batch_reports(xlsx_paths, output_dir, render, *, continue_on_error=False):
    """Yield (source, output, result, error); callers only handle presentation.

    Fail-fast is the CLI/service contract. The independent GUI explicitly opts
    into partial completion. GeneratorExit/cancellation is never swallowed.
    """
    planned = plan_batch_outputs(xlsx_paths, output_dir)
    Path(output_dir).mkdir(parents=True, exist_ok=True)
    repeated = len({source.resolve() for source, _ in planned}) < len(planned)
    with excel_session(cache=repeated, enabled=repeated):
        for source, output in planned:
            checkpoint()
            try:
                result = render(source, out_path=output)
            except TaskCancelled:
                raise
            except Exception as exc:
                if not continue_on_error:
                    raise
                yield source, output, None, exc
            else:
                yield source, output, result, None


def run_toolbox_batch(xlsx_paths, output_dir, render, log):
    outputs, failures = [], []
    for source, output, _, error in iter_batch_reports(xlsx_paths, output_dir, render, continue_on_error=True):
        if error is None:
            outputs.append(output)
            log(f"完成：{source.name} → {output.name}")
        else:
            message = f"{source.name}：{user_error_text(error, fallback='无法生成分析报告')}"
            failures.append(message)
            log(message)
    if failures and not outputs:
        raise RuntimeError("所有输入文件均分析失败。\n" + "\n".join(failures))
    return TaskOutput(tuple(outputs), tuple(failures))
