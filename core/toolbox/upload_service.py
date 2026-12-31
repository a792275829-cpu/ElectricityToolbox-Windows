"""Windows upload staging and generated workbook copy-back, independent of Tk."""
from __future__ import annotations
import shutil
import tempfile
from pathlib import Path
from shared.common.storage import sync_file
from shared.excel.workbook_commit import workbook_fingerprint


def copy_upload_file(source: Path, destination_dir: Path) -> Path:
    source = Path(source)
    destination = Path(destination_dir) / source.name
    shutil.copy2(source, destination)
    return destination


def run_group_upload_with_staging(module, paths: list[Path], *, force: bool, on_log) -> None:
    target_date, original_uploads = module.prepare_upload_files(paths)
    original_province = next(item for item in original_uploads if item.kind == "省内")
    original_energy = next(item for item in original_uploads if item.kind == "能销")
    source = original_province.path
    try:
        target = module.province_output_path(
            source, target_date,
            output_dir=original_energy.path.parent if original_province.builtin_template else None,
        )
        source_stamp = workbook_fingerprint(source)
        target_stamp = (source_stamp if target.resolve() == source.resolve()
                        else workbook_fingerprint(target) if target.exists() else None)
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"省内工作簿检查失败，已停止上传：{exc}") from exc

    def save_output(staged_output):
        try:
            with tempfile.NamedTemporaryFile(prefix=".province-", suffix=".xlsx", dir=target.parent, delete=False) as stream:
                temporary = Path(stream.name)
            try:
                shutil.copyfile(staged_output, temporary)
                sync_file(temporary)
                if workbook_fingerprint(temporary)[-1] != workbook_fingerprint(staged_output)[-1]:
                    raise RuntimeError("省内数据复制后回读不一致。")
                module.commit_province_output(temporary, target, target_stamp,
                                              source_path=source, source_fingerprint=source_stamp)
            finally:
                temporary.unlink(missing_ok=True)
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"省内工作簿保存失败，已停止上传：{exc}") from exc
        on_log(f"已将更新后的省内数据保存到原目录：{target}")

    with tempfile.TemporaryDirectory(prefix="electricity-group-upload-") as directory:
        staging_dir = Path(directory)
        on_log("正在暂存所选 Excel 到临时目录...")
        staged_paths = [
            item.path if item.builtin_template else copy_upload_file(item.path, staging_dir)
            for item in original_uploads
        ]
        module.run_api_upload(staged_paths, force=force, before_upload=save_output)
