"""Crash-safe snapshot and incremental journal storage for resumable scans."""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from pathlib import Path

from pingpanda.models import UrlResult

CHECKPOINT_VERSION = 1
JOURNAL_VERSION = 1
DEFAULT_COMPACT_AFTER = 128


class CheckpointError(Exception):
    """Raised when a checkpoint cannot safely be read or written."""


def _normalized_url(url: str) -> str:
    url = url.strip()
    return url if "://" in url else "https://" + url


def _input_hash(urls: list[str]) -> str:
    serialized = json.dumps(urls, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def checkpoint_journal_path(path: str | Path) -> Path:
    """Return the sidecar journal path used by a checkpoint snapshot."""
    path = Path(path)
    return path.with_name(path.name + ".journal")


def _serialize_result(
    url_id: int,
    result: UrlResult,
    urls: list[str],
) -> dict:
    if isinstance(url_id, bool) or not isinstance(url_id, int):
        raise CheckpointError("A completed result has an invalid URL ID.")
    if not 0 <= url_id < len(urls):
        raise CheckpointError(f"URL ID {url_id} is outside the input list.")
    if not isinstance(result, UrlResult):
        raise CheckpointError(f"Result {url_id} is not a UrlResult.")
    if result.url_id != url_id or result.url != _normalized_url(urls[url_id]):
        raise CheckpointError(f"Result {url_id} does not match its input URL.")

    return {
        "url_id": result.url_id,
        "url": result.url,
        "status": result.status,
        "elapsed": result.elapsed,
        "redirect_to": result.redirect_to,
        "ip_port": result.ip_port,
        "redirect_ip_port": result.redirect_ip_port,
        "attempts": result.attempts,
        "error_category": getattr(result, "error_category", None),
        "assertions_passed": getattr(result, "assertions_passed", None),
        "assertion_failures": list(getattr(result, "assertion_failures", [])),
        "sla_breached": getattr(result, "sla_breached", False),
        "ssl_info": (
            result.ssl_info.to_dict()
            if getattr(result, "ssl_info", None) is not None
            else None
        ),
    }


def _deserialize_result(
    url_id: int,
    item: dict,
    urls: list[str],
) -> UrlResult:
    try:
        if isinstance(url_id, bool) or not isinstance(url_id, int):
            raise ValueError("Invalid URL ID.")
        if not 0 <= url_id < len(urls) or not isinstance(item, dict):
            raise ValueError("Invalid URL ID or result object.")

        status = item["status"]
        elapsed = item["elapsed"]
        redirect_to = item["redirect_to"]
        redirect_ip_port = item["redirect_ip_port"]
        result_url = item["url"]
        result_id = item["url_id"]
        ip_port = item["ip_port"]
        attempts = item.get("attempts", 1)

        error_category = item.get("error_category")
        assertions_passed = item.get("assertions_passed")
        assertion_failures = item.get("assertion_failures", [])
        sla_breached = bool(item.get("sla_breached", False))
        ssl_info_dict = item.get("ssl_info")
        ssl_info = None
        if ssl_info_dict is not None:
            if not isinstance(ssl_info_dict, dict):
                raise ValueError("Invalid SSL information.")
            from pingpanda.ssl_check import SslCertificateInfo

            ssl_info = SslCertificateInfo.from_dict(ssl_info_dict)

        if (
            isinstance(result_id, bool)
            or not isinstance(result_id, int)
            or result_id != url_id
            or result_url != _normalized_url(urls[url_id])
            or (
                status is not None
                and (isinstance(status, bool) or not isinstance(status, int))
            )
            or isinstance(elapsed, bool)
            or not isinstance(elapsed, (int, float))
            or not math.isfinite(elapsed)
            or elapsed < 0
            or (redirect_to is not None and not isinstance(redirect_to, str))
            or not isinstance(ip_port, str)
            or isinstance(attempts, bool)
            or not isinstance(attempts, int)
            or attempts < 1
            or (
                redirect_ip_port is not None
                and not isinstance(redirect_ip_port, str)
            )
            or (
                error_category is not None
                and not isinstance(error_category, str)
            )
            or (
                assertions_passed is not None
                and not isinstance(assertions_passed, bool)
            )
            or not isinstance(assertion_failures, list)
        ):
            raise ValueError("Invalid result fields.")

        return UrlResult(
            url_id=url_id,
            url=result_url,
            status=status,
            elapsed=float(elapsed),
            redirect_to=redirect_to,
            ip_port=ip_port,
            redirect_ip_port=redirect_ip_port,
            attempts=attempts,
            error_category=error_category,
            assertions_passed=assertions_passed,
            assertion_failures=[str(f) for f in assertion_failures],
            sla_breached=sla_breached,
            ssl_info=ssl_info,
        )
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise CheckpointError(
            f"Invalid checkpoint result for URL ID {url_id}: {exc}"
        ) from exc


def _build_payload(
    urls: list[str],
    results: dict[int, UrlResult],
) -> dict:
    completed = {
        str(url_id): _serialize_result(url_id, result, urls)
        for url_id, result in sorted(results.items())
    }
    return {
        "version": CHECKPOINT_VERSION,
        "input_hash": _input_hash(urls),
        "urls": urls,
        "completed": completed,
    }


def _write_snapshot(
    path: str | Path,
    urls: list[str],
    results: dict[int, UrlResult],
) -> None:
    """Atomically replace the snapshot without touching its journal."""
    path = Path(path)
    payload = _build_payload(urls, results)

    temporary_path = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            json.dump(payload, temporary_file, ensure_ascii=False, indent=2)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())

        os.replace(temporary_path, path)
    except (OSError, TypeError, ValueError) as exc:
        raise CheckpointError(f"Could not save checkpoint: {exc}") from exc
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def save_checkpoint(
    path: str | Path,
    urls: list[str],
    results: dict[int, UrlResult],
) -> None:
    """Atomically persist a complete snapshot and clear any old journal."""
    _write_snapshot(path, urls, results)
    journal = checkpoint_journal_path(path)
    try:
        journal.unlink(missing_ok=True)
    except OSError as exc:
        raise CheckpointError(f"Could not clear checkpoint journal: {exc}") from exc


def _load_snapshot(
    path: str | Path,
    urls: list[str],
) -> dict[int, UrlResult]:
    path = Path(path)
    try:
        with path.open("r", encoding="utf-8") as checkpoint_file:
            payload = json.load(checkpoint_file)
    except (OSError, json.JSONDecodeError) as exc:
        raise CheckpointError(f"Could not read checkpoint: {exc}") from exc

    if not isinstance(payload, dict):
        raise CheckpointError("Invalid checkpoint structure.")

    version = payload.get("version")
    if isinstance(version, bool) or version != CHECKPOINT_VERSION:
        raise CheckpointError("Unsupported checkpoint version.")

    if payload.get("input_hash") != _input_hash(urls) or payload.get("urls") != urls:
        raise CheckpointError("Checkpoint belongs to a different ordered URL list.")

    completed = payload.get("completed")
    if not isinstance(completed, dict):
        raise CheckpointError("Invalid completed-results section.")

    results: dict[int, UrlResult] = {}
    for key, item in completed.items():
        try:
            url_id = int(key)
        except (TypeError, ValueError) as exc:
            raise CheckpointError(
                f"Invalid checkpoint result for URL ID {key}: Invalid URL ID."
            ) from exc

        if str(url_id) != key or url_id in results:
            raise CheckpointError(
                f"Invalid checkpoint result for URL ID {key}: "
                "Duplicate or invalid URL ID."
            )

        results[url_id] = _deserialize_result(url_id, item, urls)

    return results


def _decode_journal_record(
    raw_line: bytes,
    urls: list[str],
) -> tuple[int, UrlResult]:
    try:
        record = json.loads(raw_line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CheckpointError(f"Invalid checkpoint journal record: {exc}") from exc

    if not isinstance(record, dict):
        raise CheckpointError("Invalid checkpoint journal record.")

    version = record.get("version")
    if isinstance(version, bool) or version != JOURNAL_VERSION:
        raise CheckpointError("Unsupported checkpoint journal version.")

    if record.get("input_hash") != _input_hash(urls):
        raise CheckpointError(
            "Checkpoint journal belongs to a different ordered URL list."
        )

    url_id = record.get("url_id")
    if isinstance(url_id, bool) or not isinstance(url_id, int):
        raise CheckpointError("Invalid URL ID in checkpoint journal.")

    result = _deserialize_result(url_id, record.get("result"), urls)
    return url_id, result


def _same_result(
    left: UrlResult,
    right: UrlResult,
    urls: list[str],
) -> bool:
    return _serialize_result(left.url_id, left, urls) == _serialize_result(
        right.url_id, right, urls
    )


def _replay_journal(
    path: str | Path,
    urls: list[str],
    results: dict[int, UrlResult],
    *,
    repair_tail: bool = False,
) -> tuple[dict[int, UrlResult], int]:
    """Replay complete records, tolerating only a truncated final record."""
    journal = checkpoint_journal_path(path)
    if not journal.exists():
        return dict(results), 0

    merged = dict(results)
    records = 0
    truncate_at: int | None = None

    try:
        with journal.open("rb") as handle:
            while True:
                record_start = handle.tell()
                raw_line = handle.readline()
                if not raw_line:
                    break

                has_newline = raw_line.endswith(b"\n")
                payload = raw_line[:-1] if has_newline else raw_line

                if not payload.strip():
                    if has_newline:
                        continue
                    truncate_at = record_start
                    break

                try:
                    url_id, result = _decode_journal_record(payload, urls)
                except CheckpointError:
                    if not has_newline:
                        truncate_at = record_start
                        break
                    raise

                existing = merged.get(url_id)
                if existing is not None:
                    if not _same_result(existing, result, urls):
                        raise CheckpointError(
                            f"Conflicting duplicate journal entry for URL ID {url_id}."
                        )
                else:
                    merged[url_id] = result

                records += 1

                if not has_newline:
                    # A complete JSON record can survive a crash before its
                    # terminating newline. Preserve it and repair the delimiter.
                    truncate_at = handle.tell()
                    break
    except OSError as exc:
        raise CheckpointError(f"Could not read checkpoint journal: {exc}") from exc

    if repair_tail and truncate_at is not None:
        try:
            with journal.open("r+b") as handle:
                handle.truncate(truncate_at)
                handle.seek(0, os.SEEK_END)
                if truncate_at > 0:
                    handle.seek(-1, os.SEEK_END)
                    last_byte = handle.read(1)
                    if last_byte != b"\n":
                        handle.seek(0, os.SEEK_END)
                        handle.write(b"\n")
                        handle.flush()
                        os.fsync(handle.fileno())
        except OSError as exc:
            raise CheckpointError(
                f"Could not repair checkpoint journal: {exc}"
            ) from exc

    return dict(sorted(merged.items())), records


def load_checkpoint(
    path: str | Path,
    urls: list[str],
) -> dict[int, UrlResult]:
    """Load a validated snapshot and replay any incremental journal records."""
    snapshot = _load_snapshot(path, urls)
    results, _ = _replay_journal(path, urls, snapshot)
    return results


class CheckpointJournal:
    """Incrementally persist completed results and periodically compact them."""

    def __init__(
        self,
        path: str | Path,
        urls: list[str],
        initial_results: dict[int, UrlResult] | None = None,
        *,
        reset: bool = False,
        compact_after: int = DEFAULT_COMPACT_AFTER,
    ) -> None:
        if (
            isinstance(compact_after, bool)
            or not isinstance(compact_after, int)
            or compact_after <= 0
        ):
            raise ValueError("compact_after must be a positive integer")

        self.path = Path(path)
        self.urls = list(urls)
        self.compact_after = compact_after

        supplied = dict(initial_results or {})

        if reset:
            _write_snapshot(self.path, self.urls, supplied)
            try:
                checkpoint_journal_path(self.path).unlink(missing_ok=True)
            except OSError as exc:
                raise CheckpointError(
                    f"Could not reset checkpoint journal: {exc}"
                ) from exc
            self.results = dict(sorted(supplied.items()))
            self._journal_records = 0
            return

        snapshot = _load_snapshot(self.path, self.urls)
        loaded, record_count = _replay_journal(
            self.path,
            self.urls,
            snapshot,
            repair_tail=True,
        )

        if supplied:
            if set(supplied) != set(loaded):
                raise CheckpointError(
                    "Loaded checkpoint state does not match initial results."
                )
            for url_id, result in supplied.items():
                if not _same_result(result, loaded[url_id], self.urls):
                    raise CheckpointError(
                        "Loaded checkpoint state does not match initial results."
                    )

        self.results = loaded
        self._journal_records = record_count

    @property
    def journal_path(self) -> Path:
        return checkpoint_journal_path(self.path)

    def _append(self, url_id: int, result: UrlResult) -> None:
        item = _serialize_result(url_id, result, self.urls)
        record = {
            "version": JOURNAL_VERSION,
            "input_hash": _input_hash(self.urls),
            "url_id": url_id,
            "result": item,
        }
        encoded = (
            json.dumps(record, ensure_ascii=False, separators=(",", ":"))
            .encode("utf-8")
            + b"\n"
        )

        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.journal_path.open("ab") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
        except (OSError, TypeError, ValueError) as exc:
            raise CheckpointError(
                f"Could not append checkpoint journal: {exc}"
            ) from exc

    def record(self, completed_results: dict[int, UrlResult]) -> None:
        """Append only results that have not already been persisted."""
        for url_id, result in sorted(completed_results.items()):
            existing = self.results.get(url_id)
            if existing is not None:
                if not _same_result(existing, result, self.urls):
                    raise CheckpointError(
                        f"Completed result {url_id} changed after persistence."
                    )
                continue

            self._append(url_id, result)
            self.results[url_id] = result
            self._journal_records += 1

        if self._journal_records >= self.compact_after:
            self.compact()

    def compact(self) -> None:
        """Atomically fold journaled results into the snapshot."""
        _write_snapshot(self.path, self.urls, self.results)
        try:
            self.journal_path.unlink(missing_ok=True)
        except OSError as exc:
            raise CheckpointError(
                f"Could not remove compacted checkpoint journal: {exc}"
            ) from exc
        self._journal_records = 0

    def finalize(
        self,
        completed_results: dict[int, UrlResult] | None = None,
    ) -> None:
        """Persist any final results and leave one compact checkpoint file."""
        if completed_results is not None:
            self.record(completed_results)
        self.compact()
