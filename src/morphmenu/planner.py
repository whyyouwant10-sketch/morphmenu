"""Detection, route selection, capability evaluation, and safe naming."""

from __future__ import annotations

from pathlib import Path

from .capabilities import discover_capabilities
from .detect import detect_file
from .formats import CANONICAL_FORMATS, canonicalize
from .graph import find_route
from .model import Capability, ConversionPlan
from .naming import destination_path


class PlanningError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def plan_file(
    input_path: str | Path,
    target: str,
    *,
    from_format: str | None = None,
    out_dir: str | Path | None = None,
    metadata: str = "strip",
    capabilities: dict[str, Capability] | None = None,
    reserved_outputs: set[str] | None = None,
) -> ConversionPlan:
    source_path = Path(input_path).expanduser().absolute()
    try:
        source_stat = source_path.stat()
        source_lstat = source_path.lstat()
    except OSError:
        raise PlanningError("INPUT_NOT_REGULAR_FILE", f"input is not a regular file: {input_path}") from None
    if source_path.is_symlink() or not source_path.exists() or not source_path.is_file() or not __import__("stat").S_ISREG(source_lstat.st_mode):
        raise PlanningError("INPUT_NOT_REGULAR_FILE", f"input is not a regular file: {input_path}")
    if not source_stat.st_mode & 0o444:
        raise PlanningError("INPUT_NOT_READABLE", f"input is not readable: {input_path}")
    target_id = canonicalize(target)
    if target_id not in CANONICAL_FORMATS:
        raise PlanningError("UNKNOWN_TARGET_FORMAT", f"unknown target format: {target}")
    try:
        detection = detect_file(source_path)
    except OSError as exc:
        raise PlanningError("INPUT_READ_ERROR", f"could not read input: {exc}") from exc
    try:
        after_detection = source_path.stat()
    except OSError as exc:
        raise PlanningError("INPUT_NOT_REGULAR_FILE", f"input disappeared during detection: {exc}") from exc
    if (source_stat.st_size, source_stat.st_mtime_ns, source_stat.st_dev, source_stat.st_ino) != (
        after_detection.st_size,
        after_detection.st_mtime_ns,
        after_detection.st_dev,
        after_detection.st_ino,
    ):
        raise PlanningError("INPUT_CHANGED_DURING_PLAN", "input changed while it was being detected")
    explicit_source = canonicalize(from_format) if from_format else None
    if from_format and explicit_source is None:
        raise PlanningError("UNKNOWN_SOURCE_FORMAT", f"unknown source format: {from_format}")
    if detection.content_guess and explicit_source and detection.content_guess not in {"text", "markdown", "yaml", "csv"} and explicit_source != detection.content_guess:
        raise PlanningError(
            "FROM_MISMATCH",
            f"--from {explicit_source} conflicts with conclusive content format {detection.content_guess}",
        )
    if explicit_source:
        source_format = explicit_source
    elif detection.content_guess:
        source_format = detection.selected_format
    else:
        raise PlanningError("UNKNOWN_CONTENT", "content is not recognized; provide --from FORMAT")
    if source_format is None:
        raise PlanningError("UNKNOWN_CONTENT", "content is not recognized; provide --from FORMAT")
    if source_format == target_id:
        raise PlanningError("NO_OP_CONVERSION", "source and target formats are the same")
    route = find_route(source_format, target_id)
    if route is None:
        raise PlanningError("UNSUPPORTED_ROUTE", f"no v0.1 conversion route from {source_format} to {target_id}")
    output_directory = Path(out_dir).expanduser().absolute() if out_dir else Path.cwd().absolute() / "converted"
    if _contains_symlink_component(output_directory):
        raise PlanningError("OUTPUT_DIRECTORY_SYMLINK", "output directory contains a symlink or reparse point")
    if output_directory.exists() and not output_directory.is_dir():
        raise PlanningError("OUTPUT_DIRECTORY_NOT_DIRECTORY", f"output directory is not a directory: {output_directory}")
    try:
        output_path, naming_warnings = destination_path(source_path, output_directory, target_id, reserved=reserved_outputs)
    except ValueError as exc:
        raise PlanningError("OUTPUT_COLLISION", str(exc)) from exc
    if output_path.absolute() == source_path:
        raise PlanningError("INPUT_OUTPUT_COLLISION", "output path would replace the input")
    try:
        stat = source_path.stat()
    except OSError as exc:
        raise PlanningError("INPUT_NOT_REGULAR_FILE", f"input disappeared during planning: {exc}") from exc
    snapshot = discover_capabilities() if capabilities is None else capabilities
    diagnostics: list[dict[str, str]] = []
    status = "ready"
    for edge in route:
        if edge.required_capability:
            capability = snapshot.get(edge.required_capability)
            if capability is None:
                status = "unavailable_capability"
                diagnostics.append({"code": "UNAVAILABLE_CAPABILITY", "message": f"capability is not configured: {edge.required_capability}"})
                continue
            if not capability.available:
                status = "unavailable_capability"
                diagnostics.append({"code": "UNAVAILABLE_CAPABILITY", "message": capability.diagnostic})
    warnings = list(detection.warnings) + list(naming_warnings)
    if metadata not in {"strip", "preserve"}:
        raise PlanningError("INVALID_METADATA_POLICY", "metadata must be strip or preserve")
    return ConversionPlan(
        input_path=source_path,
        source_format=source_format,
        target_format=target_id,
        output_path=output_path,
        route=route,
        detection=detection,
        metadata_policy=metadata,
        input_size=stat.st_size,
        input_mtime_ns=stat.st_mtime_ns,
        input_device=getattr(stat, "st_dev", None),
        input_inode=getattr(stat, "st_ino", None),
        safety_checks=("create-only", "output-directory-not-created-during-plan", "input-identity-captured"),
        warnings=tuple(warnings),
        diagnostics=tuple(diagnostics),
        status=status,
    )


def plan_files(
    input_paths: list[str | Path] | tuple[str | Path, ...],
    target: str,
    *,
    from_format: str | None = None,
    out_dir: str | Path | None = None,
    metadata: str = "strip",
    capabilities: dict[str, Capability] | None = None,
) -> tuple[tuple[ConversionPlan, ...], tuple[tuple[str | Path, PlanningError], ...]]:
    """Plan a batch while reserving output names in deterministic input order."""
    reserved: set[str] = set()
    plans: list[ConversionPlan] = []
    errors: list[tuple[str | Path, PlanningError]] = []
    for path in input_paths:
        try:
            plan = plan_file(
                path,
                target,
                from_format=from_format,
                out_dir=out_dir,
                metadata=metadata,
                capabilities=capabilities,
                reserved_outputs=reserved,
            )
        except PlanningError as exc:
            errors.append((path, exc))
            continue
        plans.append(plan)
        reserved.add(os.path.normcase(os.path.abspath(os.fspath(plan.output_path))))
    return tuple(plans), tuple(errors)


def _contains_symlink_component(path: Path) -> bool:
    current = Path(path.anchor) if path.anchor else Path()
    for part in path.parts[1:] if path.anchor else path.parts:
        current = current / part
        try:
            if current.is_symlink():
                return True
        except OSError:
            return True
    return False
