import asyncio
import fcntl
import fnmatch
import hashlib
import hmac
import json
import logging
import math
import os
import subprocess
import time
import uuid
import xml.etree.ElementTree as ET
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from intervals_icu import IntervalsClient

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    Path as FastAPIPath,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import func, or_, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, joinedload
from pydantic import BaseModel, Field

import config
from datetime_utils import to_api_utc
from auth import (
    authenticate_user,
    create_access_token,
    create_job_token,
    decode_job_token,
    get_current_user,
)
from azba_airspace import evaluate_site_azba_constraints, parse_optional_window
from database import SessionLocal, get_db
from deployment_drain import (
    DeploymentDrainActive,
    DeploymentDrainConflict,
    DeploymentDrainNotFound,
    deployment_drain,
    job_admission,
)
from emagram_freshness import get_emagram_cutoff_utc
from flight_file_paths import resolve_flight_file_path as _resolve_flight_file_path
from flight_decision import build_flight_decision, normalize_objective
from flight_duration import (
    calculate_real_flight_duration_minutes,
    effective_flight_duration_minutes,
)
from flight_naming import format_automatic_flight_name
from flight_summaries import (
    FlightGpxStatus,
    FlightSortBy,
    InvalidFlightSummaryCursor,
    SortOrder,
    list_flight_summaries,
)
from flight_storage import (
    ensure_flight_directory,
    flight_sequence_number,
    flight_storage_root,
    pano_video_path,
    pano_video_paths,
    temporary_video_path,
    youtube_telemetry_video_path,
    write_flight_text_file,
)
from flight_tracks import (
    calculate_track_stats,
    enrich_telemetry_points,
    normalize_track,
)
from gopro_overlay_export import (
    EnrichedGpxCancelled,
    align_video_start_time_to_gpx,
    cancel_gopro_overlay_job,
    check_gopro_overlay_dependencies,
    create_gopro_overlay_job,
    create_gopro_overlay_job_from_paths,
    delete_gopro_overlay_job,
    delete_gopro_overlay_output,
    enriched_gpx_matches_source,
    enriched_gpx_path,
    ensure_enriched_gpx,
    first_gpx_timestamp,
    gpx_metadata_timestamp,
    _first_gpx_at_for_camera_timeline,
    get_gopro_overlay_job,
    gpx_duration_seconds,
    gopro_overlay_output_path,
    gopro_overlay_browser_preview_path,
    gopro_overlay_job_to_payload,
    list_gopro_overlay_jobs,
    list_gopro_overlay_layouts,
    probe_video_duration,
    probe_video_resolution,
    resolve_gopro_video_start_time,
    save_uploaded_file,
    stream_gopro_overlay_job,
)
import gopro_preview_proxy
from video_acceleration import get_gpu_runtime_status
from models import (
    BackgroundOperation as BackgroundOperationModel,
    EmagramAnalysis,
    Flight,
    GoproOverlayJob as GoproOverlayJobModel,
    HighlightVideoJob,
    Site,
    SiteLandingAssociation,
    User,
    VideoExportJob,
    WeatherForecast,
    WeatherSourceConfig,
    YoutubeUploadJob,
    TelemetryLayout,
)
from telemetry_layouts import DEFAULT_TELEMETRY_LAYOUT_XML, validate_telemetry_layout_xml
from sportstracklive import (
    connection_settings as sportstracklive_connection_settings,
    launch_automatic_upload_worker as launch_sportstracklive_upload_worker,
    mark_automatic_upload_queued as mark_sportstracklive_upload_queued,
    queue_automatic_upload as queue_sportstracklive_upload,
    remove_connection_settings as remove_sportstracklive_connection_settings,
    save_connection_settings as save_sportstracklive_connection_settings,
    upload_flight as send_flight_to_sportstracklive,
)
from para_index import analyze_hourly_slots, calculate_para_index, format_slots_summary
from schemas import (
    AzbaAirspaceResponse,
)
from schemas import EmagramAnalysis as EmagramAnalysisSchema
from schemas import (
    EmagramAnalysisListItem,
    EmagramTriggerRequest,
    DeploymentDrainAdmission,
    DeploymentDrainRequest,
    DeploymentDrainJob,
    DeploymentDrainStatus,
    BackgroundOperation,
    BackgroundOperationStart,
    ExternalImportResult,
    FlightCreate,
    FlightDecisionResponse,
    FlightRecordsResponse,
    FlightSummariesResponse,
    Flight as FlightSchema,
    FlightUpdate,
    GoproOverlayCancelResponse,
    GoproOverlayDependencies,
    GoproOverlayJob,
    GoproOverlayPreview,
    FlightTelemetryResponse,
    TelemetryLayoutResponse,
    TelemetryLayoutUpdate,
    FlightOverlayLayer,
    GoproOverlayEnrichmentResponse,
    GoproPreviewRequest,
    GoproPreviewState,
    GoproOverlayLayoutsResponse,
    GoproOverlayProbeResponse,
    FlightTemporaryMediaDeleteWarnings,
    HighlightVideoClipResponse,
    HighlightVideoDeleteResponse,
    HighlightVideoJobResponse,
    IntervalsPreviewResponse,
    IntervalsStatus,
    IntervalsSyncRequest,
    YoutubeAuthUrlRequest,
    YoutubePlaylistPreparationResponse,
    YoutubeVideoAssociation,
    YoutubeVideoRemoveRequest,
    YoutubeUploadCreate,
    YoutubeUploadJobResponse,
    YoutubeOverlayExportCreate,
    YoutubeTelemetryLayoutExportCreate,
)
from schemas import LandingAssociation as LandingAssociationSchema
from schemas import (
    LandingAssociationCreate,
    LandingAssociationUpdate,
    LocationSearchResponse,
    NearbyFlightOptionsResponse,
)
from schemas import Site as SiteSchema
from schemas import (
    SiteCreate,
    SitePracticalInfoSuggestionRequest,
    SitePracticalInfoSuggestionResponse,
    SiteUpdate,
    SpotsResponse,
    VideoExportTempCleanupResponse,
)
from schemas import WeatherSourceConfig as WeatherSourceConfigSchema
from schemas import (
    WeatherSourceConfigCreate,
    WeatherSourceConfigUpdate,
    WeatherSourceStats,
    WeatherSourceTestResult,
)
from versioning import get_version_payload
from video_thumbnail import VideoThumbnailError, get_video_thumbnail
from gopro_overlay_inputs import first_matching_file, latest_matching_file
from highlight_video_worker import (
    STATUS_QUEUED as HIGHLIGHT_STATUS_QUEUED,
    cleanup_highlight_job_files,
    create_highlight_job_id,
    enqueue_highlight_video_job,
    process_highlight_video_job,
)
from video_export import cancel_video_export as cancel_video_export_stream
from video_export import delete_export_job as delete_video_export_stream_job
from video_export import get_export_status as get_export_status_stream
from video_export import list_exports as list_exports_stream
from video_export import start_video_export_background
from video_export_manual import cancel_video_export as cancel_video_export_manual
from video_export_manual import cleanup_video_export_temp_files
from video_export_manual import delete_video_export_job as delete_video_export_manual_job
from video_export_manual import get_export_status as get_export_status_manual
from video_export_manual import get_video_export_job_token
from video_export_manual import has_video_export_temp_files
from video_export_manual import list_exports as list_exports_manual
from video_export_manual import (
    resolve_frontend_url,
    resume_video_export,
    start_video_export_manual,
    start_video_export_manual_fast,
    start_youtube_overlay_export,
    start_youtube_telemetry_layout_export,
)
from weather_pipeline import filter_remaining_hours, get_daily_aggregate, get_normalized_forecast
from weather_sources import ensure_weather_source_configs
from youtube_upload import (
    YoutubeUploadAlreadyActiveError,
    YoutubeConfigurationError,
    YoutubeOAuthError,
    YoutubeRemoteDeletionError,
    YoutubeVideoDeletionForbiddenError,
    YoutubeVideoNotAssociatedError,
    active_job as active_youtube_upload_job,
    cancel_upload as cancel_youtube_upload,
    create_authorization_url,
    decode_oauth_state,
    disconnect as disconnect_youtube,
    enqueue_youtube_upload,
    exchange_authorization_code,
    is_configured as is_youtube_configured,
    is_connected as is_youtube_connected,
    job_payload as youtube_upload_job_payload,
    latest_job as latest_youtube_upload_job,
    remove_youtube_video,
    store_download_cookies as store_youtube_download_cookies,
    migrate_flight_playlists,
    prepare_flight_playlist,
    upload_source_key as youtube_upload_source_key,
    youtube_video_availability,
    youtube_video_associations,
)
from operations import (
    ACTIVE_STATUSES as OPERATION_ACTIVE_STATUSES,
    OperationReporter,
    get_user_operation,
    operation_can_cancel,
    operation_payload,
    purge_expired_operations,
    sync_operation_from_snapshot,
)

logger = logging.getLogger(__name__)


_VIDEO_EXPORT_IN_PROGRESS_STATUSES = {
    "started",
    "processing",
    "queued",
    "running",
    "initializing",
    "capturing",
    "encoding",
    "preparing",
    "uploading",
}

_VIDEO_EXPORT_CANCELLABLE_STATUSES = {
    "queued",
    "running",
    "initializing",
    "capturing",
    "encoding",
}

_VIDEO_EXPORT_TERMINAL_STATUSES = {"completed", "failed", "cancelled"}


def _start_video_export_stream(
    flight_id: str, quality: str, fps: int, speed: int, frontend_url: str
) -> str:
    """Start stream export mode and keep API response compatible."""
    return start_video_export_background(
        flight_id=flight_id, quality=quality, fps=fps, speed=speed, frontend_url=frontend_url
    )


def _video_export_mode_label(mode: str) -> str:
    if mode == "stream":
        return "media stream"
    if mode == "manual_fast":
        return "manual fast render"
    return "manual render"


def _ensure_no_active_export(flight: Flight) -> None:
    if flight.video_export_status not in _VIDEO_EXPORT_IN_PROGRESS_STATUSES:
        return

    if not flight.video_export_job_id:
        logger.warning(
            "Flight %s has orphan video export status %s without job id; allowing restart",
            flight.id,
            flight.video_export_status,
        )
        return

    if not _resolve_export_status(flight.video_export_job_id):
        logger.warning(
            "Flight %s references missing video export job %s; allowing restart",
            flight.id,
            flight.video_export_job_id,
        )
        return

    raise HTTPException(
        status_code=400,
        detail="Video conversion already in progress",
    )


def _mark_flight_export_processing(db: Session, flight: Flight, job_id: str):
    """Mark flight as having a processing export when not updated via DB job hooks."""
    flight.video_export_job_id = job_id
    flight.video_export_status = "processing"
    flight.video_file_path = None
    db.commit()
    db.refresh(flight)


def _flight_video_file_exists(flight: Flight) -> bool:
    video_path = _resolve_flight_file_path(flight.video_file_path)
    return bool(video_path and video_path.exists())


def _flight_youtube_telemetry_video_file_exists(flight: Flight) -> bool:
    video_path = _resolve_flight_file_path(flight.youtube_telemetry_video_file_path)
    return bool(video_path and video_path.is_file())


def _resolve_gopro_paragliding_path(file_path: str | None) -> Path | None:
    if not file_path or not file_path.strip():
        return None

    path = Path(file_path.strip()).expanduser()
    root = config.GOPRO_OVERLAY_PARAGLIDING_ROOT.strip()
    if not root:
        raise HTTPException(
            status_code=400,
            detail="GoPro overlay paragliding root is not configured",
        )
    root_path = Path(root).expanduser().resolve()
    resolved = path.resolve() if path.is_absolute() else (root_path / path).resolve()
    if resolved != root_path and root_path not in resolved.parents:
        raise ValueError("GoPro overlay path must be inside the paragliding root")
    return resolved


def _matching_files_by_mtime(directory: Path, pattern: str) -> list[Path]:
    if not directory.is_dir():
        return []
    pattern_lower = pattern.lower()
    matches = [
        path
        for path in directory.iterdir()
        if path.is_file() and fnmatch.fnmatchcase(path.name.lower(), pattern_lower)
    ]
    return sorted(matches, key=lambda path: (path.stat().st_mtime, path.name))


def _gopro_overlay_flight_directory(db: Session, flight: Flight, *, create: bool = True) -> Path:
    root = config.GOPRO_OVERLAY_PARAGLIDING_ROOT.strip()
    if not root:
        raise HTTPException(
            status_code=400,
            detail="GoPro overlay paragliding root is not configured",
        )
    date_dir = flight.flight_date.strftime("%Y%m%d")
    sequence = flight_sequence_number(db, flight)
    directory = Path(root).expanduser().resolve() / date_dir / f"{sequence:02d}"
    if create:
        directory.mkdir(parents=True, exist_ok=True)
    return directory


def _flight_gopro_overlay_path(
    db: Session, flight: Flight, *, suppress_config_error: bool = False
) -> Path | None:
    try:
        output_path = _gopro_overlay_flight_directory(db, flight, create=False) / "final.mp4"
    except HTTPException:
        if not suppress_config_error:
            raise
        return None
    return output_path if output_path.exists() else None


def _directory_file_exists(path: Path) -> bool:
    """Check a media file via its parent directory to avoid stale NFS dentries."""
    try:
        return any(
            entry.name == path.name and not entry.is_symlink() and entry.is_file()
            for entry in path.parent.iterdir()
        )
    except OSError:
        return False


def _flight_gopro_camera_file_exists(db: Session, flight: Flight) -> bool:
    try:
        camera_path = _gopro_overlay_flight_directory(db, flight, create=False) / "camera.mp4"
    except HTTPException:
        return False
    return _directory_file_exists(camera_path)


def _flight_has_osv_files(db: Session, flight: Flight) -> bool:
    try:
        input_dir = _gopro_overlay_flight_directory(db, flight, create=False)
        return bool(_matching_files_by_mtime(input_dir, "*.osv"))
    except (HTTPException, OSError):
        return False


def _flight_gopro_camera_path(db: Session, flight: Flight) -> Path:
    input_dir = _gopro_overlay_flight_directory(db, flight, create=False)
    camera_path = input_dir / "camera.mp4"
    if not _directory_file_exists(camera_path):
        raise HTTPException(status_code=404, detail="GoPro camera video not found")
    return camera_path


def _flight_gopro_preview_inputs(db: Session, flight: Flight) -> tuple[Path, Path]:
    camera_path = _flight_gopro_camera_path(db, flight)
    input_dir = camera_path.parent
    gpx_path = _flight_source_gpx_path(flight)
    if not gpx_path or not gpx_path.is_file():
        gpx_path = first_matching_file(input_dir, "Zepp*.gpx")
    if not gpx_path or not gpx_path.is_file():
        raise HTTPException(status_code=404, detail="Flight GPX file not found")
    return camera_path, gpx_path


def _flight_source_gpx_path(flight: Flight) -> Path | None:
    """Resolve the original recorded track after gpx_file_path is enriched."""
    source_file_path = getattr(flight, "gpx_source_file_path", None) or flight.gpx_file_path
    return _resolve_flight_file_path(source_file_path)


_GOPRO_OVERLAY_IN_PROGRESS_STATUSES = {"queued", "preparing", "running"}
_GOPRO_OVERLAY_MERGED_GPX_FILENAME = "merged-gopro-overlay.gpx"


def _flight_gopro_overlay_file_path(
    db: Session, flight: Flight, job: dict[str, Any] | None = None
) -> str | None:
    layer_job = _flight_overlay_layer_job(flight)
    if layer_job and layer_job.status == "completed":
        layer_path = _resolve_flight_file_path(layer_job.output_path)
        if layer_path and layer_path.is_file():
            return str(layer_path)

    stored_path = _resolve_flight_file_path(flight.gopro_overlay_file_path)
    if stored_path and stored_path.exists():
        return str(stored_path)

    if job:
        job_output_path = _resolve_flight_file_path(job.get("output_path"))
        if job_output_path and job_output_path.exists():
            return str(job_output_path)

    output_path = _flight_gopro_overlay_path(db, flight, suppress_config_error=True)
    return str(output_path) if output_path else None


def _flight_gopro_overlay_status(flight: Flight, job: dict[str, Any] | None = None) -> str | None:
    if not flight.gopro_overlay_job_id:
        return flight.gopro_overlay_status
    return str(job["status"]) if job else flight.gopro_overlay_status


def _job_progress(job: dict[str, Any] | None) -> int | None:
    if not job:
        return None

    progress = job.get("progress")
    if not isinstance(progress, int | float) or not math.isfinite(progress):
        return None
    return max(0, min(100, round(progress)))


def _validate_gpx_offset(gpx_offset: float) -> None:
    if not math.isfinite(gpx_offset):
        raise HTTPException(status_code=422, detail="gpx_offset must be a finite number")


def _flight_video_export_progress(flight: Flight) -> int | None:
    return _flight_video_export_state(None, flight)["progress"]


def _flight_video_export_state(db: Session | None, flight: Flight) -> dict[str, Any]:
    status = flight.video_export_status
    if status not in _VIDEO_EXPORT_IN_PROGRESS_STATUSES:
        return {"status": status, "progress": None}

    if not flight.video_export_job_id:
        if db is not None:
            flight.video_export_status = None
        return {"status": None, "progress": None}

    job = _resolve_export_status(flight.video_export_job_id)
    if not job:
        if db is not None:
            flight.video_export_job_id = None
            flight.video_export_status = None
        return {"status": None, "progress": None}

    resolved_status = _video_export_public_status(job)
    if db is not None and resolved_status != flight.video_export_status:
        flight.video_export_status = resolved_status
    if db is not None and resolved_status in _VIDEO_EXPORT_TERMINAL_STATUSES:
        flight.video_export_job_id = None
        if resolved_status == "completed":
            video_path = job.get("video_path")
            if isinstance(video_path, str):
                flight.video_file_path = video_path

    return {
        "status": resolved_status,
        "progress": (
            _job_progress(job) if resolved_status in _VIDEO_EXPORT_IN_PROGRESS_STATUSES else None
        ),
    }


def _flight_gopro_overlay_progress(flight: Flight, job: dict[str, Any] | None = None) -> int | None:
    status = _flight_gopro_overlay_status(flight, job)
    if not flight.gopro_overlay_job_id or status not in _GOPRO_OVERLAY_IN_PROGRESS_STATUSES:
        return None
    if job is None:
        job = get_gopro_overlay_job(flight.gopro_overlay_job_id)
    return _job_progress(job)


def _flight_gopro_overlay_file_exists(db: Session, flight: Flight) -> bool:
    overlay_path = ensure_flight_directory(db, flight) / "overlays" / "pano-telemetry-overlay.mov"
    return overlay_path.is_file()


def _flight_gopro_overlay_state(db: Session, flight: Flight) -> dict[str, Any]:
    job = (
        get_gopro_overlay_job(flight.gopro_overlay_job_id) if flight.gopro_overlay_job_id else None
    )
    if flight.gopro_overlay_status in _GOPRO_OVERLAY_IN_PROGRESS_STATUSES and (
        not flight.gopro_overlay_job_id or not job
    ):
        flight.gopro_overlay_job_id = None
        flight.gopro_overlay_status = None
        return {
            "status": None,
            "progress": None,
            "file_path": _flight_gopro_overlay_file_path(db, flight),
            "file_exists": _flight_gopro_overlay_file_exists(db, flight),
        }

    overlay_path = _flight_gopro_overlay_file_path(db, flight, job)
    return {
        "status": _flight_gopro_overlay_status(flight, job),
        "progress": _flight_gopro_overlay_progress(flight, job),
        "file_path": overlay_path,
        "file_exists": bool(overlay_path),
    }


def _is_overlay_layer_job(job: GoproOverlayJobModel) -> bool:
    try:
        metadata = json.loads(job.command_json or "{}")
    except json.JSONDecodeError:
        return False
    return isinstance(metadata, dict) and metadata.get("overlay_only") is True


def _flight_gopro_overlay_jobs(flight: Flight) -> list[dict[str, Any]]:
    return [
        GoproOverlayJob.model_validate(gopro_overlay_job_to_payload(job)).model_dump(mode="json")
        for job in reversed(flight.gopro_overlay_jobs)
        if not _is_overlay_layer_job(job)
    ]


def _mark_flight_gopro_overlay_job(
    db: Session, flight: Flight, job: dict[str, Any], *, gpx_offset: float
) -> None:
    db_job = next((item for item in flight.gopro_overlay_jobs if item.id == job["job_id"]), None)
    if db_job is not None:
        db_job.flight_id = flight.id
    flight.gopro_overlay_job_id = job["job_id"]
    flight.gopro_overlay_status = job["status"]
    flight.gopro_overlay_file_path = job.get("output_path")
    flight.gopro_overlay_gpx_offset = gpx_offset
    db.commit()
    db.refresh(flight)


def _merge_osv_files_with_gpx(osv_paths: list[Path], gpx_path: Path, input_dir: Path) -> Path:
    if not osv_paths:
        return gpx_path

    merge_script = Path(config.GOPRO_OVERLAY_ROOT) / "osv_merge.py"
    if not merge_script.exists():
        raise ValueError(f"OSV merge script not found: {merge_script}")

    input_dir.mkdir(parents=True, exist_ok=True)
    merged_gpx_path = input_dir / _GOPRO_OVERLAY_MERGED_GPX_FILENAME
    if merged_gpx_path.exists():
        merged_gpx_path.unlink()
    logger.info(
        "Merging %s OSV file(s) with GPX %s into %s",
        len(osv_paths),
        gpx_path,
        merged_gpx_path,
    )
    command = [
        "python3",
        str(merge_script),
        *(str(path) for path in osv_paths),
        str(gpx_path),
        str(merged_gpx_path),
    ]

    try:
        result = subprocess.run(
            command,
            cwd=config.GOPRO_OVERLAY_ROOT or None,
            capture_output=True,
            check=False,
            text=True,
            timeout=config.GOPRO_OVERLAY_OSV_MERGE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        detail = exc.stderr or exc.stdout or "OSV merge timed out"
        raise ValueError(detail) from exc
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "OSV merge failed"
        raise ValueError(detail)
    if not merged_gpx_path.exists():
        raise ValueError("OSV merge did not create a GPX file")
    logger.info("Created merged GoPro overlay GPX: %s", merged_gpx_path)
    return merged_gpx_path


def _resolve_export_status(job_id: str) -> dict[str, Any] | None:
    """Get export status from manual backend first, then stream fallback."""
    status = get_export_status_manual(job_id)
    if status:
        return status
    return get_export_status_stream(job_id)


def _video_export_sort_value(export: dict[str, Any]) -> str:
    return str(
        export.get("updated_at")
        or export.get("started_at")
        or export.get("completed_at")
        or export.get("created_at")
        or ""
    )


def _video_export_public_status(export: dict[str, Any]) -> str:
    internal_status = export.get("internal_status")
    if internal_status in _VIDEO_EXPORT_TERMINAL_STATUSES:
        return str(internal_status)

    status = export.get("status")
    if status == "started":
        return "processing"
    if isinstance(status, str):
        return status
    return "unknown"


def _video_export_can_cancel(export: dict[str, Any]) -> bool:
    if export.get("mode") == "youtube_upload":
        return (
            export.get("status") in {"preparing", "queued", "uploading"}
            and bool(export.get("job_id"))
            and bool(export.get("flight_id"))
        )
    if export.get("mode") == "highlight":
        return (
            export.get("status") in {"queued", "running"}
            and bool(export.get("job_id"))
            and bool(export.get("flight_id"))
        )
    if export.get("mode") == "gopro_overlay":
        return export.get("status") in {"queued", "running"} and bool(export.get("job_id"))

    internal_status = export.get("internal_status")
    if isinstance(internal_status, str):
        return internal_status in _VIDEO_EXPORT_CANCELLABLE_STATUSES

    return export.get("status") in {
        "started",
        "processing",
        *_VIDEO_EXPORT_CANCELLABLE_STATUSES,
    } and bool(export.get("job_id"))


def _video_export_can_delete(export: dict[str, Any]) -> bool:
    if export.get("mode") == "youtube_upload":
        return False
    if not export.get("job_id"):
        return False

    if export.get("mode") == "highlight":
        return export.get("status") in _VIDEO_EXPORT_TERMINAL_STATUSES and bool(
            export.get("flight_id")
        )

    if export.get("mode") in {"manual", "manual_fast"}:
        return True

    return export.get("status") in _VIDEO_EXPORT_TERMINAL_STATUSES


def _gopro_overlay_export_job_payload(job: dict[str, Any]) -> dict[str, Any]:
    output_path = job.get("output_path")
    return {
        "job_id": job.get("job_id"),
        "status": job.get("status"),
        "internal_status": job.get("status"),
        "progress": job.get("progress"),
        "message": job.get("message"),
        "error": job.get("error"),
        "render_method": job.get("render_method"),
        "gpx_path": job.get("gpx_path"),
        "mode": "gopro_overlay",
        "flight_title": job.get("output_filename") or job.get("layout_label"),
        "flight_name": job.get("layout_label"),
        "created_at": job.get("created_at"),
        "updated_at": job.get("updated_at"),
        "completed_at": job.get("completed_at"),
        "output_filename": job.get("output_filename"),
        "layout_label": job.get("layout_label"),
        "log_tail": job.get("log_tail") or [],
        "has_output_file": bool(output_path and Path(str(output_path)).exists()),
    }


def _highlight_export_job_payload(job: HighlightVideoJob) -> dict[str, Any]:
    output_path = job.output_path
    return {
        "job_id": job.id,
        "flight_id": job.flight_id,
        "status": job.status,
        "internal_status": job.status,
        "progress": job.progress,
        "message": job.message,
        "error": job.error,
        "mode": "highlight",
        "flight_title": "Meilleurs moments",
        "output_filename": Path(output_path).name if output_path else None,
        "created_at": to_api_utc(job.created_at),
        "updated_at": to_api_utc(job.updated_at),
        "started_at": to_api_utc(job.started_at),
        "completed_at": to_api_utc(job.completed_at),
        "cancelled_at": to_api_utc(job.cancelled_at),
        "has_output_file": bool(output_path and Path(output_path).is_file()),
    }


def _youtube_upload_export_job_payload(job: YoutubeUploadJob) -> dict[str, Any]:
    log_tail = (
        youtube_upload_job_payload(job).get("log_tail") or []
        if job.status in {"preparing", "queued", "uploading"}
        else []
    )
    return {
        "job_id": job.id,
        "flight_id": job.flight_id,
        "status": job.status,
        "internal_status": job.status,
        "progress": job.progress,
        "message": job.title,
        "error": job.error,
        "mode": "youtube_upload",
        "source_type": job.source_type,
        "youtube_url": job.youtube_url,
        "created_at": to_api_utc(job.created_at),
        "updated_at": to_api_utc(job.updated_at),
        "started_at": to_api_utc(job.started_at),
        "completed_at": to_api_utc(job.completed_at),
        "log_tail": log_tail,
        "has_output_file": False,
    }


def _build_video_export_jobs_payload(
    exports: list[dict[str, Any]], db: Session
) -> list[dict[str, Any]]:
    flight_ids = {export.get("flight_id") for export in exports if export.get("flight_id")}
    overlay_job_ids = {
        export.get("job_id")
        for export in exports
        if export.get("mode") == "gopro_overlay" and export.get("job_id")
    }
    flights_by_id = {}
    if flight_ids:
        flights_by_id = {
            flight.id: flight for flight in db.query(Flight).filter(Flight.id.in_(flight_ids)).all()
        }
    overlay_flights_by_job_id = {}
    if overlay_job_ids:
        overlay_flights_by_job_id = {
            flight.gopro_overlay_job_id: flight
            for flight in db.query(Flight)
            .filter(Flight.gopro_overlay_job_id.in_(overlay_job_ids))
            .all()
        }

    jobs: list[dict[str, Any]] = []
    seen_job_ids: set[str] = set()
    for export in exports:
        job_id = export.get("job_id")
        if job_id and job_id in seen_job_ids:
            continue
        if job_id:
            seen_job_ids.add(job_id)

        flight = flights_by_id.get(export.get("flight_id")) or overlay_flights_by_job_id.get(job_id)
        job = dict(export)
        job["status"] = _video_export_public_status(job)
        job["can_cancel"] = _video_export_can_cancel(job)
        job["can_delete"] = _video_export_can_delete(job)
        if "has_output_file" not in job:
            video_path = job.get("video_path")
            job["has_output_file"] = bool(video_path and Path(str(video_path)).exists())
        if flight:
            job["flight_id"] = flight.id
            job["flight_name"] = flight.name or flight.title
            job["flight_title"] = flight.name or flight.title
        jobs.append(job)

    return sorted(jobs, key=_video_export_sort_value, reverse=True)


class VideoExportJobPayload(BaseModel):
    job_id: str
    flight_id: str | None = None
    flight_name: str | None = None
    flight_title: str | None = None
    status: str
    internal_status: str | None = None
    progress: int | float | None = None
    total_frames: int | None = None
    fps: int | float | None = None
    fps_actual: int | float | None = None
    eta_seconds: int | float | None = None
    message: str | None = None
    error: str | None = None
    render_method: str | None = None
    gpx_path: str | None = None
    mode: str | None = None
    source_type: str | None = None
    youtube_url: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    cancelled_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    can_resume: bool = False
    frames_captured: int | None = None
    resume_from_frame: int | None = None
    output_filename: str | None = None
    layout_label: str | None = None
    log_tail: list[str] = Field(default_factory=list)
    has_output_file: bool = False
    can_cancel: bool = False
    can_delete: bool = False


class VideoExportJobsResponse(BaseModel):
    jobs: list[VideoExportJobPayload]
    page: int
    page_size: int
    total: int
    total_pages: int
    status_counts: dict[str, int] = Field(default_factory=dict)
    type_counts: dict[str, int] = Field(default_factory=dict)
    temp_files_available: bool = False


class SportstrackLiveSettingsUpdate(BaseModel):
    upload_key: str | None = None
    auto_upload: bool = False


def _get_video_export_jobs_payload(
    db: Session,
    active_only: bool = False,
    status_filter: str | None = None,
    type_filter: str | None = None,
    page: int | None = None,
    page_size: int | None = None,
) -> dict[str, Any]:
    video_exports = list_exports_manual() + list_exports_stream()
    jobs = _build_video_export_jobs_payload(
        video_exports
        + [_gopro_overlay_export_job_payload(job) for job in list_gopro_overlay_jobs()]
        + [_highlight_export_job_payload(job) for job in db.query(HighlightVideoJob).all()]
        + [_youtube_upload_export_job_payload(job) for job in db.query(YoutubeUploadJob).all()],
        db,
    )
    if active_only:
        jobs = [
            job
            for job in jobs
            if job.get("can_cancel")
            or job.get("status") in (_VIDEO_EXPORT_IN_PROGRESS_STATUSES | {"uploading"})
        ]
        jobs.sort(
            key=lambda job: (
                _video_export_sort_value(job),
                str(job.get("job_id") or ""),
            ),
            reverse=True,
        )
    type_counts = {
        "all": len(jobs),
        "video": sum(job.get("mode") in {"manual", "manual_fast", "stream"} for job in jobs),
        "gopro": sum(job.get("mode") == "gopro_overlay" for job in jobs),
        "highlight": sum(job.get("mode") == "highlight" for job in jobs),
        "youtube": sum(
            job.get("mode") in {"youtube", "youtube_upload", "youtube_telemetry_layout"}
            for job in jobs
        ),
    }
    if type_filter == "video":
        jobs = [job for job in jobs if job.get("mode") in {"manual", "manual_fast", "stream"}]
    elif type_filter == "gopro":
        jobs = [job for job in jobs if job.get("mode") == "gopro_overlay"]
    elif type_filter == "highlight":
        jobs = [job for job in jobs if job.get("mode") == "highlight"]
    elif type_filter == "youtube":
        jobs = [
            job
            for job in jobs
            if job.get("mode") in {"youtube", "youtube_upload", "youtube_telemetry_layout"}
        ]
    status_counts = {
        "all": len(jobs),
        "active": sum(
            job.get("can_cancel")
            or job.get("status") in _VIDEO_EXPORT_IN_PROGRESS_STATUSES
            or job.get("status") == "uploading"
            for job in jobs
        ),
        "completed": sum(job.get("status") == "completed" for job in jobs),
        "failed": sum(job.get("status") == "failed" for job in jobs),
        "cancelled": sum(job.get("status") == "cancelled" for job in jobs),
    }
    if status_filter == "active":
        jobs = [
            job
            for job in jobs
            if job.get("can_cancel")
            or job.get("status") in _VIDEO_EXPORT_IN_PROGRESS_STATUSES
            or job.get("status") == "uploading"
        ]
    elif status_filter and status_filter != "all":
        jobs = [job for job in jobs if job.get("status") == status_filter]
    payload: dict[str, Any] = {
        "jobs": jobs,
        "status_counts": status_counts,
        "type_counts": type_counts,
        "temp_files_available": has_video_export_temp_files(video_exports),
    }
    if page is not None and page_size is not None:
        total = len(jobs)
        total_pages = max(1, math.ceil(total / page_size))
        start = (page - 1) * page_size
        payload.update(
            {
                "jobs": jobs[start : start + page_size],
                "page": page,
                "page_size": page_size,
                "total": total,
                "total_pages": total_pages,
            }
        )
    return payload


def _active_deployment_jobs(db: Session) -> list[dict[str, Any]]:
    jobs = _get_video_export_jobs_payload(db)["jobs"]
    return [
        job
        for job in jobs
        if job.get("status") in _VIDEO_EXPORT_IN_PROGRESS_STATUSES
        or job.get("internal_status") in _VIDEO_EXPORT_IN_PROGRESS_STATUSES
    ]


def _deployment_drain_status(db: Session) -> DeploymentDrainStatus:
    state = deployment_drain.get_state()
    # Admissions are registered before jobs become visible in storage. Reading
    # this counter first prevents a handoff from looking idle between the two.
    admission_details = [
        DeploymentDrainAdmission.model_validate(details)
        for details in deployment_drain.admissions_details()
    ]
    admissions = len(admission_details)
    blocking_jobs = [
        DeploymentDrainJob.model_validate(
            {
                key: job.get(key)
                for key in (
                    "job_id",
                    "mode",
                    "status",
                    "internal_status",
                    "flight_name",
                    "progress",
                    "message",
                    "created_at",
                    "started_at",
                )
            }
        )
        for job in _active_deployment_jobs(db)
    ]
    active_jobs = len(blocking_jobs)
    if state is None:
        return DeploymentDrainStatus(
            phase="idle",
            accepting_jobs=True,
            ready_for_deployment=False,
            active_jobs=active_jobs,
            admissions_in_progress=admissions,
            blocking_jobs=blocking_jobs,
            active_admissions=admission_details,
        )
    return DeploymentDrainStatus(
        **state,
        accepting_jobs=False,
        ready_for_deployment=active_jobs == 0 and admissions == 0,
        active_jobs=active_jobs,
        admissions_in_progress=admissions,
        blocking_jobs=blocking_jobs,
        active_admissions=admission_details,
    )


def _require_deployment_drain_token(request: Request) -> None:
    expected_token = config.DEPLOY_DRAIN_TOKEN
    if not expected_token:
        raise HTTPException(
            status_code=503,
            detail="Deployment drain machine endpoints are not configured",
        )
    authorization = request.headers.get("authorization", "")
    scheme, _, supplied_token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(supplied_token, expected_token):
        raise HTTPException(
            status_code=401,
            detail="Invalid deployment drain bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _map_deployment_drain_rejection(function: Any) -> Any:
    @wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        try:
            return function(*args, **kwargs)
        except DeploymentDrainActive as exc:
            raise HTTPException(
                status_code=503,
                detail=str(exc),
                headers={"Retry-After": "300"},
            ) from exc

    return wrapped


def _map_async_deployment_drain_rejection(function: Any) -> Any:
    @wraps(function)
    async def wrapped(*args: Any, **kwargs: Any) -> Any:
        try:
            return await function(*args, **kwargs)
        except DeploymentDrainActive as exc:
            raise HTTPException(
                status_code=503,
                detail=str(exc),
                headers={"Retry-After": "300"},
            ) from exc

    return wrapped


# Public routes: no authentication required (weather, spots read, auth)
public_router = APIRouter(prefix="/api", tags=["api"])

# Protected routes: require valid JWT token
router = APIRouter(prefix="/api", tags=["api"], dependencies=[Depends(get_current_user)])


def _operation_start_payload(operation: BackgroundOperationModel) -> BackgroundOperationStart:
    return BackgroundOperationStart(
        operation_id=operation.id,
        status="queued",
        detail_url=f"/api/operations/{operation.id}",
    )


def _ensure_job_operation(
    db: Session,
    *,
    user_id: int,
    source_kind: str,
    source_id: str,
    operation_type: str,
    title_key: str,
    steps: list[str],
    can_cancel: bool = False,
    can_retry: bool = False,
) -> BackgroundOperationModel:
    existing = (
        db.query(BackgroundOperationModel)
        .filter(
            BackgroundOperationModel.user_id == user_id,
            BackgroundOperationModel.source_kind == source_kind,
            BackgroundOperationModel.source_id == source_id,
        )
        .first()
    )
    if existing is not None:
        return existing
    return OperationReporter.create(
        db,
        user_id=user_id,
        operation_type=operation_type,
        title_key=title_key,
        steps=steps,
        source_kind=source_kind,
        source_id=source_id,
        can_cancel=can_cancel,
        can_retry=can_retry,
    ).operation


def _refresh_operation_from_source(db: Session, operation: BackgroundOperationModel) -> str | None:
    if not operation.source_kind or not operation.source_id:
        return None
    if operation.source_kind == "gpx_enrichment":
        return operation.source_id.split(":", 1)[0] or None

    status: str | None = None
    phase: str | None = None
    progress: int | float | None = None
    detail: str | None = None
    error: str | None = None
    flight_id: str | None = None
    if operation.source_kind == "video_export":
        snapshot = _resolve_export_status(operation.source_id)
        if snapshot:
            flight_id = snapshot.get("flight_id")
            status = snapshot.get("internal_status") or snapshot.get("status")
            phase = snapshot.get("phase")
            progress = snapshot.get("progress")
            detail = snapshot.get("message")
            error = snapshot.get("error")
    elif operation.source_kind == "gopro_overlay":
        snapshot = get_gopro_overlay_job(operation.source_id)
        if snapshot:
            flight_id = snapshot.get("flight_id")
            status = snapshot.get("status")
            progress = snapshot.get("progress")
            detail = snapshot.get("message")
            error = snapshot.get("error")
    elif operation.source_kind == "highlight_video":
        job = (
            db.query(HighlightVideoJob).filter(HighlightVideoJob.id == operation.source_id).first()
        )
        if job:
            flight_id = job.flight_id
            status = job.status
            progress = job.progress
            detail = job.message
            error = job.error
    elif operation.source_kind == "youtube_upload":
        job = db.query(YoutubeUploadJob).filter(YoutubeUploadJob.id == operation.source_id).first()
        if job:
            flight_id = job.flight_id
            status = job.status
            progress = job.progress
            detail = job.title
            error = job.error
    if status is not None:
        sync_operation_from_snapshot(
            db,
            operation,
            status=status,
            phase=phase,
            progress=progress,
            detail=detail,
            error=error,
        )
    return str(flight_id) if flight_id else None


def _refresh_operations(db: Session, operations: list[BackgroundOperationModel]) -> dict[str, str]:
    flight_ids: dict[str, str] = {}
    for operation in operations:
        flight_id = _refresh_operation_from_source(db, operation)
        if flight_id:
            flight_ids[operation.id] = flight_id
    return flight_ids


def _background_operation_payload(
    operation: BackgroundOperationModel,
    flight_id: str | None,
    flight_name: str | None,
) -> dict[str, Any]:
    return {
        **operation_payload(operation),
        "flight_id": flight_id,
        "flight_name": flight_name,
    }


def _flight_names(db: Session, flight_ids: dict[str, str]) -> dict[str, str]:
    ids = set(flight_ids.values())
    if not ids:
        return {}
    flights = db.query(Flight).filter(Flight.id.in_(ids)).all()
    return {flight.id: name for flight in flights if (name := (flight.name or flight.title))}


def _spots_data_is_recent(last_sync_value: Any, *, now: datetime | None = None) -> bool:
    if not last_sync_value:
        return False
    try:
        last_sync = datetime.fromisoformat(str(last_sync_value))
    except (TypeError, ValueError):
        return False
    reference = now or datetime.now(UTC).replace(tzinfo=None)
    if last_sync.tzinfo and reference.tzinfo is None:
        reference = reference.replace(tzinfo=last_sync.tzinfo)
    elif last_sync.tzinfo is None and reference.tzinfo is not None:
        reference = reference.replace(tzinfo=None)
    return reference - last_sync < timedelta(days=7)


def _cancel_operation_source(db: Session, operation: BackgroundOperationModel) -> None:
    source_id = operation.source_id
    if not operation.source_kind or not source_id:
        return
    if operation.source_kind == "video_export":
        if not cancel_video_export_manual(source_id):
            cancel_video_export_stream(source_id)
    elif operation.source_kind == "gopro_overlay":
        cancel_gopro_overlay_job(source_id)
    elif operation.source_kind == "highlight_video":
        job = db.query(HighlightVideoJob).filter(HighlightVideoJob.id == source_id).first()
        if job is not None and job.status in {HIGHLIGHT_STATUS_QUEUED, "running"}:
            job.status = "cancelled"
            job.message = "Rendu des meilleurs moments annulé"
            job.completed_at = datetime.now(UTC).replace(tzinfo=None)
            job.cancelled_at = datetime.now(UTC).replace(tzinfo=None)
            db.commit()
    elif operation.source_kind == "youtube_upload":
        cancel_youtube_upload(db, job_id=source_id, user_id=operation.user_id)


def _read_operations_payload(user_id: int) -> list[dict[str, Any]]:
    with SessionLocal() as db:
        purge_expired_operations(db)
        operations = (
            db.query(BackgroundOperationModel)
            .filter(BackgroundOperationModel.user_id == user_id)
            .order_by(BackgroundOperationModel.updated_at.desc())
            .limit(100)
            .all()
        )
        flight_ids = _refresh_operations(db, operations)
        flight_names = _flight_names(db, flight_ids)
        return [
            BackgroundOperation.model_validate(
                _background_operation_payload(
                    item,
                    flight_ids.get(item.id),
                    flight_names.get(flight_ids.get(item.id, "")),
                )
            ).model_dump(mode="json")
            for item in operations
        ]


@router.get("/operations", response_model=list[BackgroundOperation])
def list_background_operations(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    include_completed: bool = Query(default=True),
    limit: int = Query(default=100, ge=1, le=200),
) -> list[BackgroundOperation]:
    purge_expired_operations(db)
    query = db.query(BackgroundOperationModel).filter(BackgroundOperationModel.user_id == user.id)
    if not include_completed:
        query = query.filter(BackgroundOperationModel.status.in_(OPERATION_ACTIVE_STATUSES))
    operations = query.order_by(BackgroundOperationModel.updated_at.desc()).limit(limit).all()
    flight_ids = _refresh_operations(db, operations)
    flight_names = _flight_names(db, flight_ids)
    return [
        BackgroundOperation.model_validate(
            _background_operation_payload(
                item,
                flight_ids.get(item.id),
                flight_names.get(flight_ids.get(item.id, "")),
            )
        )
        for item in operations
    ]


@router.get("/operations/stream")
async def stream_background_operations(
    request: Request,
    user: User = Depends(get_current_user),
) -> StreamingResponse:
    async def event_stream():
        last_payload = ""
        while not await request.is_disconnected():
            operations = await asyncio.to_thread(_read_operations_payload, user.id)
            payload = json.dumps(
                operations,
                ensure_ascii=False,
                default=str,
                separators=(",", ":"),
            )
            if payload != last_payload:
                last_payload = payload
                yield f"event: operations\ndata: {payload}\n\n"
            await asyncio.sleep(2)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/operations/{operation_id}", response_model=BackgroundOperation)
def get_background_operation(
    operation_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> BackgroundOperation:
    operation = get_user_operation(db, operation_id, user.id)
    if operation is None:
        raise HTTPException(status_code=404, detail="Operation not found")
    _refresh_operation_from_source(db, operation)
    return BackgroundOperation.model_validate(operation_payload(operation))


@router.patch("/operations/{operation_id}/read", response_model=BackgroundOperation)
def mark_background_operation_read(
    operation_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> BackgroundOperation:
    operation = get_user_operation(db, operation_id, user.id)
    if operation is None:
        raise HTTPException(status_code=404, detail="Operation not found")
    operation.read_at = datetime.now(UTC).replace(tzinfo=None)
    db.commit()
    db.refresh(operation)
    return BackgroundOperation.model_validate(operation_payload(operation))


@router.delete("/operations/{operation_id}", status_code=204, response_class=Response)
def delete_background_operation(
    operation_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    operation = get_user_operation(db, operation_id, user.id)
    if operation is None:
        raise HTTPException(status_code=404, detail="Operation not found")
    if operation.status in OPERATION_ACTIVE_STATUSES:
        raise HTTPException(status_code=409, detail="Active operation cannot be deleted")
    db.delete(operation)
    db.commit()
    return Response(status_code=204)


@router.post("/operations/{operation_id}/cancel", response_model=BackgroundOperation)
def cancel_background_operation(
    operation_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> BackgroundOperation:
    operation = get_user_operation(db, operation_id, user.id)
    if operation is None:
        raise HTTPException(status_code=404, detail="Operation not found")
    if operation.status not in OPERATION_ACTIVE_STATUSES or not operation_can_cancel(operation):
        raise HTTPException(status_code=409, detail="Operation cannot be cancelled")
    _cancel_operation_source(db, operation)
    reporter = OperationReporter(db, operation)
    reporter.cancel()
    return BackgroundOperation.model_validate(operation_payload(operation))


@router.post("/operations/{operation_id}/retry", response_model=BackgroundOperation)
def retry_background_operation(
    operation_id: str,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> BackgroundOperation:
    operation = get_user_operation(db, operation_id, user.id)
    if operation is None:
        raise HTTPException(status_code=404, detail="Operation not found")
    if operation.status not in {"failed", "cancelled"} or not operation.can_retry:
        raise HTTPException(status_code=409, detail="Operation cannot be retried")
    if not operation.source_id:
        raise HTTPException(status_code=409, detail="Operation has no retryable source")

    if operation.source_kind == "video_export":
        from video_export_manual import resume_video_export

        if not resume_video_export(operation.source_id):
            raise HTTPException(status_code=409, detail="Video export cannot be resumed")
    elif operation.source_kind == "gopro_overlay":
        from gopro_overlay_export import resume_failed_gopro_overlay_job

        if get_gopro_overlay_job(operation.source_id) is None:
            raise HTTPException(status_code=404, detail="GoPro overlay job not found")
        if not resume_failed_gopro_overlay_job(operation.source_id):
            raise HTTPException(status_code=409, detail="GoPro overlay job cannot be resumed")
    elif operation.source_kind == "highlight_video":
        job = (
            db.query(HighlightVideoJob).filter(HighlightVideoJob.id == operation.source_id).first()
        )
        if job is None:
            raise HTTPException(status_code=404, detail="Highlight job not found")
        job.status = HIGHLIGHT_STATUS_QUEUED
        job.progress = 0
        job.error = None
        job.message = "En attente du rendu"
        job.completed_at = None
        job.cancelled_at = None
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(
                status_code=409, detail="A highlight render is already in progress"
            ) from exc
        from job_queue import is_rq_enabled

        if is_rq_enabled():
            enqueue_highlight_video_job(job.id)
        else:
            background_tasks.add_task(process_highlight_video_job, job.id)
    elif operation.source_kind == "youtube_upload":
        job = db.query(YoutubeUploadJob).filter(YoutubeUploadJob.id == operation.source_id).first()
        if job is None or job.user_id != user.id:
            raise HTTPException(status_code=404, detail="YouTube upload not found")
        job.status = "queued"
        job.progress = 0
        job.error = None
        job.completed_at = None
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(
                status_code=409, detail="A YouTube upload is already in progress"
            ) from exc
        enqueue_youtube_upload(job.id)
    else:
        raise HTTPException(status_code=409, detail="Operation has no retry handler")

    OperationReporter(db, operation).reopen()
    return BackgroundOperation.model_validate(operation_payload(operation))


@router.get("/youtube/status")
def get_youtube_status(
    user: User = Depends(get_current_user), db: Session = Depends(get_db)
) -> dict[str, bool]:
    """Return whether OAuth is configured and connected for the current user."""
    return {
        "configured": is_youtube_configured(),
        "connected": is_youtube_connected(db, user.id),
    }


_MAX_YOUTUBE_COOKIE_FILE_BYTES = 5 * 1024 * 1024


def _validate_youtube_cookie_file(content: bytes) -> str:
    if not content:
        raise HTTPException(status_code=422, detail="The cookie file is empty")
    if len(content) > _MAX_YOUTUBE_COOKIE_FILE_BYTES:
        raise HTTPException(status_code=413, detail="The cookie file exceeds 5 MiB")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=422, detail="The cookie file must be UTF-8 text") from exc

    first_line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    if first_line not in {"# Netscape HTTP Cookie File", "# HTTP Cookie File"}:
        raise HTTPException(
            status_code=422,
            detail="Choose a cookies.txt file in Netscape format",
        )

    retained_lines = [first_line]
    has_youtube_cookie = False
    for line in text.splitlines():
        if not line or line.startswith("#") and not line.startswith("#HttpOnly_"):
            continue
        columns = line.split("\t")
        if len(columns) < 7:
            continue
        domain = columns[0].removeprefix("#HttpOnly_").lstrip(".").lower()
        is_youtube_domain = domain == "youtube.com" or domain.endswith(".youtube.com")
        is_google_domain = domain == "google.com" or domain.endswith(".google.com")
        if is_youtube_domain or is_google_domain:
            retained_lines.append(line)
        if is_youtube_domain and columns[5] and columns[6]:
            has_youtube_cookie = True
    if not has_youtube_cookie:
        raise HTTPException(
            status_code=422,
            detail="The cookie file contains no YouTube cookies",
        )
    return "\n".join(retained_lines) + "\n"


@router.put("/youtube/download-cookies")
async def upload_youtube_download_cookies(
    file: UploadFile = File(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, bool]:
    if not is_youtube_connected(db, user.id):
        raise HTTPException(status_code=409, detail="Connect YouTube before uploading cookies")
    cookies = _validate_youtube_cookie_file(await file.read(_MAX_YOUTUBE_COOKIE_FILE_BYTES + 1))
    store_youtube_download_cookies(db, user_id=user.id, cookies=cookies)
    return {"configured": True}


@router.post("/youtube/auth-url")
def get_youtube_auth_url(
    payload: YoutubeAuthUrlRequest,
    user: User = Depends(get_current_user),
) -> dict[str, str]:
    try:
        return {
            "authorization_url": create_authorization_url(
                user_id=user.id, return_to=payload.return_to
            )
        }
    except YoutubeConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@public_router.get("/youtube/oauth/callback")
def youtube_oauth_callback(
    state: str,
    code: str | None = None,
    error: str | None = None,
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Finish Google's OAuth redirect without requiring the app JWT in the browser URL."""
    try:
        user_id, return_to = decode_oauth_state(state)
    except YoutubeOAuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    separator = "&" if "?" in return_to else "?"
    if error or not code:
        return RedirectResponse(f"{return_to}{separator}youtube=denied", status_code=303)
    try:
        exchange_authorization_code(db, user_id=user_id, code=code)
    except (YoutubeConfigurationError, YoutubeOAuthError) as exc:
        logger.warning("YouTube OAuth callback failed: %s", exc)
        return RedirectResponse(f"{return_to}{separator}youtube=error", status_code=303)
    return RedirectResponse(f"{return_to}{separator}youtube=connected", status_code=303)


@router.delete("/youtube/connection", status_code=204)
def delete_youtube_connection(
    user: User = Depends(get_current_user), db: Session = Depends(get_db)
) -> Response:
    disconnect_youtube(db, user.id)
    return Response(status_code=204)


@router.post("/youtube/playlists/migrate")
def migrate_youtube_playlists(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, int]:
    """Organize existing locally linked YouTube videos by flight."""
    if not is_youtube_connected(db, user.id):
        raise HTTPException(status_code=409, detail="Connect YouTube before migrating playlists")
    return migrate_flight_playlists(user_id=user.id)


@router.post(
    "/flights/{flight_id}/youtube-playlist/prepare",
    response_model=YoutubePlaylistPreparationResponse,
)
def prepare_flight_youtube_playlist(
    flight_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Prepare the flight playlist for a video uploaded manually on YouTube."""
    if not is_youtube_connected(db, user.id):
        raise HTTPException(status_code=409, detail="Connect YouTube before preparing a playlist")
    flight = db.get(Flight, flight_id)
    if flight is None:
        raise HTTPException(status_code=404, detail="Flight not found")
    try:
        return prepare_flight_playlist(db, flight=flight, user_id=user.id)
    except YoutubeOAuthError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get(
    "/flights/{flight_id}/youtube-videos",
    response_model=list[YoutubeVideoAssociation],
)
def get_flight_youtube_videos(
    flight_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    flight = db.get(Flight, flight_id)
    if flight is None:
        raise HTTPException(status_code=404, detail="Flight not found")
    return youtube_video_associations(db, flight=flight, user_id=user.id)


@router.post(
    "/flights/{flight_id}/youtube-videos/{video_id}/remove",
    status_code=204,
)
def remove_flight_youtube_video(
    flight_id: str,
    payload: YoutubeVideoRemoveRequest,
    video_id: str = FastAPIPath(pattern=r"^[A-Za-z0-9_-]{11}$"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    flight = db.get(Flight, flight_id)
    if flight is None:
        raise HTTPException(status_code=404, detail="Flight not found")
    try:
        remove_youtube_video(
            db,
            flight=flight,
            video_id=video_id,
            user_id=user.id,
            delete_from_youtube=payload.delete_from_youtube,
        )
    except YoutubeVideoNotAssociatedError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except YoutubeVideoDeletionForbiddenError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except YoutubeOAuthError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except YoutubeRemoteDeletionError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return Response(status_code=204)


def _temporary_media_delete_warnings(
    db: Session,
    flight: Flight,
    *,
    user_id: int,
) -> dict[str, bool]:
    source_types = ("video", "camera", "pano", "face", "pilote", "youtube_telemetry")
    completed_uploads = (
        db.query(YoutubeUploadJob)
        .filter(
            YoutubeUploadJob.flight_id == flight.id,
            YoutubeUploadJob.user_id == user_id,
            YoutubeUploadJob.source_type.in_(source_types),
            YoutubeUploadJob.status == "completed",
        )
        .all()
    )
    telemetry_path = youtube_telemetry_video_path(db, flight)
    telemetry_paths = {str(telemetry_path), str(telemetry_path.resolve())}
    uploads_by_source = {
        source_type: [
            job
            for job in completed_uploads
            if job.source_type == source_type
            and (source_type != "youtube_telemetry" or job.source_path in telemetry_paths)
        ]
        for source_type in source_types
    }
    video_ids = {
        job.youtube_video_id
        for jobs in uploads_by_source.values()
        for job in jobs
        if job.youtube_video_id
    }
    availability = youtube_video_availability({user_id: video_ids}) if video_ids else {}
    return {
        source_type: any(
            job.youtube_video_id is None or availability.get(job.youtube_video_id) is not True
            for job in jobs
        )
        for source_type, jobs in uploads_by_source.items()
    }


@router.get(
    "/flights/{flight_id}/temporary-media-delete-warnings",
    response_model=FlightTemporaryMediaDeleteWarnings,
)
def get_flight_temporary_media_delete_warnings(
    flight_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, dict[str, bool]]:
    flight = db.get(Flight, flight_id)
    if flight is None:
        raise HTTPException(status_code=404, detail="Flight not found")
    return {"warnings": _temporary_media_delete_warnings(db, flight, user_id=user.id)}


@router.get(
    "/flights/{flight_id}/youtube-upload",
    response_model=YoutubeUploadJobResponse | None,
)
def get_flight_youtube_upload(
    flight_id: str,
    source_type: (
        Literal[
            "gopro_overlay",
            "camera",
            "video",
            "pano",
            "face",
            "pilote",
            "highlight",
            "youtube_overlay",
            "youtube_telemetry",
        ]
        | None
    ) = None,
    gopro_overlay_job_id: str | None = None,
    highlight_video_job_id: str | None = None,
    db: Session = Depends(get_db),
) -> dict[str, Any] | None:
    if db.get(Flight, flight_id) is None:
        raise HTTPException(status_code=404, detail="Flight not found")
    job = latest_youtube_upload_job(
        db,
        flight_id,
        source_type=source_type,
        gopro_overlay_job_id=gopro_overlay_job_id,
        highlight_video_job_id=highlight_video_job_id,
    )
    return youtube_upload_job_payload(job) if job else None


@router.post(
    "/flights/{flight_id}/youtube-upload",
    response_model=YoutubeUploadJobResponse,
    status_code=202,
)
def start_flight_youtube_upload(
    flight_id: str,
    payload: YoutubeUploadCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    if not is_youtube_configured():
        raise HTTPException(status_code=503, detail="YouTube upload is not configured")
    if not is_youtube_connected(db, user.id):
        raise HTTPException(status_code=409, detail="Connect YouTube before uploading")
    flight = db.get(Flight, flight_id)
    if flight is None:
        raise HTTPException(status_code=404, detail="Flight not found")
    overlay = None
    highlight = None
    if payload.source_type == "gopro_overlay":
        overlay = db.get(GoproOverlayJobModel, payload.gopro_overlay_job_id)
        if overlay is None or overlay.flight_id != flight.id:
            raise HTTPException(status_code=404, detail="GoPro overlay not found for this flight")
        video_path = _resolve_flight_file_path(overlay.output_path)
        if overlay.status != "completed" or video_path is None or not video_path.is_file():
            raise HTTPException(
                status_code=409, detail="Generate the GoPro overlay before uploading"
            )
    elif payload.source_type == "highlight":
        highlight = db.get(HighlightVideoJob, payload.highlight_video_job_id)
        if (
            highlight is None
            or highlight.flight_id != flight.id
            or highlight.status != "completed"
            or not highlight.output_path
        ):
            raise HTTPException(
                status_code=409, detail="Generate the best-moments video before uploading"
            )
        video_path = Path(highlight.output_path)
        if not video_path.is_file():
            raise HTTPException(status_code=409, detail="Best-moments video is not available")
    elif payload.source_type == "youtube_telemetry":
        source_path = youtube_telemetry_video_path(db, flight)
        if source_path.is_symlink():
            raise HTTPException(status_code=409, detail="Telemetry video is not available")
        video_path = source_path.resolve()
        storage_root = flight_storage_root().resolve()
        if storage_root not in video_path.parents:
            raise HTTPException(status_code=409, detail="Telemetry video is outside flight storage")
        if not video_path.is_file():
            raise HTTPException(status_code=409, detail="Telemetry video is not available")
    elif payload.source_type in {"pano", "face", "pilote"}:
        video_path = temporary_video_path(db, flight, payload.source_type)
        if not _directory_file_exists(video_path):
            source_label = {"pano": "Panorama", "face": "Face", "pilote": "Pilote"}[
                payload.source_type
            ]
            raise HTTPException(status_code=409, detail=f"{source_label} video is not available")
    elif payload.source_type == "camera":
        video_path = _flight_gopro_camera_path(db, flight)
    else:
        video_path = _resolve_flight_file_path(flight.video_file_path)
        if video_path is None or not video_path.is_file():
            raise HTTPException(status_code=409, detail="Flat flight video is not available")

    completed_source_query = db.query(YoutubeUploadJob).filter(
        YoutubeUploadJob.flight_id == flight.id,
        YoutubeUploadJob.source_type == payload.source_type,
        YoutubeUploadJob.status == "completed",
        YoutubeUploadJob.youtube_url.in_(flight.youtube_urls),
    )
    if payload.source_type == "youtube_telemetry":
        completed_source_query = completed_source_query.filter(
            YoutubeUploadJob.source_path == str(video_path)
        )
    if overlay is not None:
        completed_source_query = completed_source_query.filter(
            YoutubeUploadJob.gopro_overlay_job_id == overlay.id
        )
    if highlight is not None:
        completed_source_query = completed_source_query.filter(
            YoutubeUploadJob.highlight_video_job_id == highlight.id
        )
    completed_source_jobs = completed_source_query.all()
    if completed_source_jobs:
        video_ids_by_user: dict[int, set[str]] = {}
        for completed_job in completed_source_jobs:
            if completed_job.youtube_video_id is not None:
                video_ids_by_user.setdefault(completed_job.user_id, set()).add(
                    completed_job.youtube_video_id
                )
        availability = youtube_video_availability(video_ids_by_user)
        if any(
            completed_job.youtube_video_id is None
            or availability.get(completed_job.youtube_video_id) is not False
            for completed_job in completed_source_jobs
        ):
            raise HTTPException(
                status_code=409, detail="This video is already published on YouTube"
            )
        deleted_urls = {
            completed_job.youtube_url
            for completed_job in completed_source_jobs
            if completed_job.youtube_url is not None
        }
        flight.youtube_urls = [url for url in flight.youtube_urls if url not in deleted_urls]
    source_key = youtube_upload_source_key(
        payload.source_type,
        gopro_overlay_job_id=overlay.id if overlay is not None else None,
        highlight_video_job_id=highlight.id if highlight is not None else None,
    )
    existing_job = active_youtube_upload_job(
        db,
        flight_id,
        source_type=payload.source_type,
        gopro_overlay_job_id=overlay.id if overlay is not None else None,
        highlight_video_job_id=highlight.id if highlight is not None else None,
    )
    if existing_job is not None:
        raise HTTPException(
            status_code=409,
            detail="A YouTube upload for this source is already in progress",
        )

    job = YoutubeUploadJob(
        id=str(uuid.uuid4()),
        flight_id=flight.id,
        user_id=user.id,
        source_type=payload.source_type,
        active_source_key=source_key,
        gopro_overlay_job_id=overlay.id if overlay is not None else None,
        highlight_video_job_id=highlight.id if highlight is not None else None,
        source_path=str(video_path) if payload.source_type == "youtube_telemetry" else None,
        status="queued",
        progress=0,
        title=payload.title,
        description=payload.description,
        privacy_status=payload.privacy_status,
    )
    db.add(job)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="A YouTube upload for this source is already in progress",
        ) from exc
    db.refresh(job)
    response_payload = youtube_upload_job_payload(job)
    operation = _ensure_job_operation(
        db,
        user_id=user.id,
        source_kind="youtube_upload",
        source_id=job.id,
        operation_type="youtube_upload",
        title_key="operations.youtubeUpload",
        steps=["prepare", "upload", "finalize"],
        can_cancel=True,
        can_retry=True,
    )
    response_payload["operation_id"] = operation.id
    enqueue_youtube_upload(job.id)
    return response_payload


@router.delete(
    "/flights/{flight_id}/youtube-upload",
    response_model=YoutubeUploadJobResponse,
)
def cancel_flight_youtube_upload(
    flight_id: str,
    job_id: str | None = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    if db.get(Flight, flight_id) is None:
        raise HTTPException(status_code=404, detail="Flight not found")
    job = (
        db.query(YoutubeUploadJob)
        .filter(
            YoutubeUploadJob.id == job_id,
            YoutubeUploadJob.flight_id == flight_id,
            YoutubeUploadJob.status.in_({"preparing", "queued", "uploading"}),
        )
        .first()
        if job_id
        else active_youtube_upload_job(db, flight_id)
    )
    if job is None or job.user_id != user.id:
        raise HTTPException(status_code=409, detail="No YouTube upload is in progress")
    cancelled_job = cancel_youtube_upload(db, job_id=job.id, user_id=user.id)
    if cancelled_job is None:
        raise HTTPException(status_code=409, detail="YouTube upload is no longer active")
    return youtube_upload_job_payload(cancelled_job)


@public_router.get(
    "/deployment-drain/status",
    response_model=DeploymentDrainStatus,
    dependencies=[Depends(get_current_user)],
)
def get_deployment_drain_status(db: Session = Depends(get_db)) -> DeploymentDrainStatus:
    return _deployment_drain_status(db)


@public_router.put(
    "/deployment-drain",
    response_model=DeploymentDrainStatus,
    dependencies=[Depends(_require_deployment_drain_token)],
)
def begin_deployment_drain(
    payload: DeploymentDrainRequest,
    db: Session = Depends(get_db),
) -> DeploymentDrainStatus:
    try:
        deployment_drain.begin(payload.deployment_id, payload.target_version, payload.run_url)
    except DeploymentDrainConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _deployment_drain_status(db)


@public_router.get(
    "/deployment-drain/{deployment_id}",
    response_model=DeploymentDrainStatus,
    dependencies=[Depends(_require_deployment_drain_token)],
)
def get_owned_deployment_drain(
    deployment_id: str,
    db: Session = Depends(get_db),
) -> DeploymentDrainStatus:
    try:
        deployment_drain.get_owned(deployment_id)
    except DeploymentDrainNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DeploymentDrainConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _deployment_drain_status(db)


@public_router.post(
    "/deployment-drain/{deployment_id}/deploying",
    response_model=DeploymentDrainStatus,
    dependencies=[Depends(_require_deployment_drain_token)],
)
def mark_deployment_drain_deploying(
    deployment_id: str,
    db: Session = Depends(get_db),
) -> DeploymentDrainStatus:
    try:
        deployment_drain.mark_deploying(deployment_id)
    except DeploymentDrainNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DeploymentDrainConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _deployment_drain_status(db)


@public_router.delete(
    "/deployment-drain/{deployment_id}",
    status_code=204,
    dependencies=[Depends(_require_deployment_drain_token)],
)
def release_deployment_drain(deployment_id: str) -> Response:
    try:
        deployment_drain.release(deployment_id)
    except DeploymentDrainNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DeploymentDrainConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return Response(status_code=204)


def _require_force_refresh_auth(force_refresh: bool, request: Request, db: Session) -> None:
    """Keep weather endpoints public, but require auth for expensive forced refreshes."""
    if force_refresh:
        get_current_user(request, db)


# ============================================================================
# AUTHENTICATION ENDPOINTS (public)
# ============================================================================


@public_router.post("/auth/login")
def login(
    response: Response,
    form_data: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    """Authenticate with email + password, returns JWT access token."""
    user = authenticate_user(db, form_data.username, form_data.password)
    if not user:
        raise HTTPException(
            status_code=401,
            detail="Invalid email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token = create_access_token(user.email)
    response.set_cookie(
        key="access_token",
        value=token,
        max_age=config.JWT_EXPIRE_HOURS * 60 * 60,
        httponly=True,
        samesite="lax",
        secure=config.ENVIRONMENT == "production",
    )
    return {"access_token": token, "token_type": "bearer"}


@public_router.post("/auth/internal-staging-login")
def internal_staging_login(request: Request, response: Response, db: Session = Depends(get_db)):
    """Bootstrap the frontend token on the private staging HTTP origin only."""
    if request.headers.get("host") != config.INTERNAL_STAGING_AUTO_LOGIN_HOST:
        raise HTTPException(status_code=404, detail="Not found")

    user = db.query(User).filter(User.email == config.ADMIN_EMAIL).first()
    if user is None or not user.is_active:
        raise HTTPException(status_code=401, detail="Internal staging user unavailable")

    token = create_access_token(user.email)
    response.set_cookie(
        key="access_token",
        value=token,
        max_age=config.JWT_EXPIRE_HOURS * 60 * 60,
        httponly=True,
        samesite="lax",
        secure=False,
    )
    return {"access_token": token, "token_type": "bearer"}


@public_router.get("/auth/me")
def get_me(user: User = Depends(get_current_user)):
    """Get current authenticated user info."""
    return {"id": user.id, "email": user.email}


# ============================================================================
# PARAGLIDING SPOTS SEARCH ENDPOINTS (External database)
# ============================================================================


def _run_spots_sync_operation(operation_id: str, force: bool) -> None:
    from spots import get_sync_status, sync_to_database

    db = SessionLocal()
    operation = (
        db.query(BackgroundOperationModel)
        .filter(BackgroundOperationModel.id == operation_id)
        .first()
    )
    if operation is None:
        db.close()
        return
    reporter = OperationReporter(db, operation)
    try:
        reporter.start()
        reporter.start_step("check_freshness")
        status = get_sync_status(db)
        reporter.complete_step("check_freshness")
        if not force and _spots_data_is_recent(status.get("last_sync")):
            reporter.start_step("finalize", "Les données sont déjà récentes")
            reporter.complete_step("finalize")
            reporter.complete({"synced": False, "stats": status})
            return
        reporter.start_step("sync_sources")
        stats = sync_to_database(db)
        if "error" in stats:
            raise RuntimeError(str(stats["error"]))
        reporter.complete_step("sync_sources", f"{stats.get('total', 0)} site(s)")
        reporter.start_step("finalize")
        reporter.complete_step("finalize")
        reporter.complete({"synced": True, "stats": stats})
    except Exception as exc:
        db.rollback()
        logger.exception("Spots sync operation %s failed", operation_id)
        reporter.fail(str(exc))
    finally:
        db.close()


@router.post("/spots/sync", response_model=BackgroundOperationStart, status_code=202)
async def sync_paragliding_spots(
    background_tasks: BackgroundTasks,
    force: bool = False,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> BackgroundOperationStart:
    """
    Sync paragliding spots from OpenAIP and ParaglidingSpots.com

    Args:
        force: If true, sync even if data is recent (default: false)

    Returns:
        Sync statistics and status

    Example:
        POST /api/spots/sync
        POST /api/spots/sync?force=true
    """
    operation = OperationReporter.create(
        db,
        user_id=user.id,
        operation_type="spots_sync",
        title_key="operations.spotsSync",
        steps=["check_freshness", "sync_sources", "finalize"],
        can_retry=False,
    ).operation
    background_tasks.add_task(_run_spots_sync_operation, operation.id, force)
    return _operation_start_payload(operation)


@public_router.get("/spots/geocode")
async def geocode_location(query: str, country: str = "FR"):
    """
    Geocode a location name to coordinates

    Uses Nominatim (OpenStreetMap) API with rate limiting and caching

    Args:
        query: Location name (city, village, address)
        country: ISO country code (default: FR)

    Returns:
        {
            "name": str,
            "latitude": float,
            "longitude": float,
            "display_name": str  # Full address from Nominatim
        }

    Raises:
        404: Location not found
        500: Geocoding API error
    """
    import requests

    from spots.geocoding import geocode_city

    # Use existing geocode_city function
    result = geocode_city(query, country)

    if not result:
        raise HTTPException(status_code=404, detail=f"Location '{query}' not found")

    lat, lon = result

    # Get full address details from Nominatim for display
    try:
        url = "https://nominatim.openstreetmap.org/reverse"
        params = {"lat": lat, "lon": lon, "format": "json"}
        headers = {"User-Agent": "DashboardParapente/0.2.0"}
        response = requests.get(url, params=params, headers=headers, timeout=5)
        data = response.json()
        display_name = data.get("display_name", query)
    except Exception:
        display_name = query

    return {"name": query, "latitude": lat, "longitude": lon, "display_name": display_name}


@public_router.get("/locations/search", response_model=LocationSearchResponse)
async def search_location_suggestions(
    query: str = Query(..., min_length=3),
    country: str = Query(default="FR", min_length=2, max_length=2),
    limit: int = Query(default=5, ge=1, le=10),
):
    """Search city/location suggestions for autocomplete."""
    from spots import search_locations

    try:
        locations = await asyncio.to_thread(search_locations, query, country, limit)
    except Exception as exc:
        logger.exception("Location search failed for query %s", query)
        raise HTTPException(
            status_code=502,
            detail="Location search service is currently unavailable. Please retry later.",
        ) from exc

    return {"query": query, "locations": locations}


@public_router.get("/locations/nearby-flight-options", response_model=NearbyFlightOptionsResponse)
async def get_nearby_flight_options(
    lat: float = Query(..., ge=-90, le=90),
    lon: float = Query(..., ge=-180, le=180),
    name: str = Query(default="Ville"),
    display_name: str | None = None,
    country: str = Query(default="FR", min_length=2, max_length=2),
    radius_km: int = Query(default=30, ge=1, le=150),
    limit: int = Query(default=5, ge=1, le=10),
    db: Session = Depends(get_db),
):
    """Return the selected city plus nearby takeoff and landing options."""
    from spots import search_by_coordinates, search_remote_by_coordinates

    takeoff_result = search_by_coordinates(db, lat, lon, radius_km, "takeoff")
    if "error" in takeoff_result:
        raise HTTPException(status_code=404, detail=takeoff_result["error"])

    landing_result = search_by_coordinates(db, lat, lon, radius_km, "landing")
    if "error" in landing_result:
        raise HTTPException(status_code=404, detail=landing_result["error"])

    if not takeoff_result["spots"] or not landing_result["spots"]:
        try:
            remote_result = await asyncio.to_thread(
                search_remote_by_coordinates, lat, lon, radius_km, None
            )
            remote_spots = remote_result.get("spots", [])

            if not takeoff_result["spots"]:
                takeoff_spots = [
                    spot for spot in remote_spots if spot.get("type") in {"takeoff", "both"}
                ]
                takeoff_result = {
                    **remote_result,
                    "total": len(takeoff_spots),
                    "spots": takeoff_spots,
                }

            if not landing_result["spots"]:
                landing_spots = [
                    spot for spot in remote_spots if spot.get("type") in {"landing", "both"}
                ]
                landing_result = {
                    **remote_result,
                    "total": len(landing_spots),
                    "spots": landing_spots,
                }
        except Exception:
            logger.exception("Remote nearby search failed for %s,%s", lat, lon)

    takeoffs = takeoff_result["spots"][:limit]
    landings = landing_result["spots"][:limit]

    return {
        "city_option": {
            "id": f"city-{lat:.6f}-{lon:.6f}",
            "name": name,
            "display_name": display_name or name,
            "latitude": lat,
            "longitude": lon,
            "country": country.upper(),
        },
        "radius_km": radius_km,
        "limit": limit,
        "takeoffs": takeoffs,
        "landings": landings,
    }


@public_router.get("/spots/search")
async def search_paragliding_spots(
    city: str | None = None,
    lat: float | None = None,
    lon: float | None = None,
    radius_km: int = 50,
    type: str | None = None,
    db: Session = Depends(get_db),
):
    """
    Search for paragliding spots by city or coordinates.

    Must provide either 'city' OR both 'lat' and 'lon'.

    Args:
        city: City name (e.g., "Besançon")
        lat: Latitude (decimal degrees)
        lon: Longitude (decimal degrees)
        radius_km: Search radius in kilometers (default: 50)
        type: Filter by spot type: "takeoff", "landing", or omit for both

    Returns:
        List of spots with distances, sorted by proximity

    Examples:
        GET /api/spots/search?city=Besançon&radius_km=50
        GET /api/spots/search?lat=47.24&lon=6.02&radius_km=30&type=takeoff
    """
    from spots import search_by_city, search_by_coordinates

    # Validate parameters
    if city and (lat is not None or lon is not None):
        raise HTTPException(
            status_code=400, detail="Provide either 'city' OR ('lat' AND 'lon'), not both"
        )

    if not city and (lat is None or lon is None):
        raise HTTPException(
            status_code=400, detail="Must provide either 'city' OR both 'lat' and 'lon'"
        )

    # Validate type if provided
    if type and type not in ["takeoff", "landing"]:
        raise HTTPException(status_code=400, detail="Type must be 'takeoff' or 'landing'")

    # Perform search
    if city:
        result = search_by_city(db, city, radius_km, type)
    else:
        result = search_by_coordinates(db, lat, lon, radius_km, type)

    # Check for geocoding error
    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])

    return result


@public_router.get("/spots/status")
async def get_spots_sync_status(db: Session = Depends(get_db)):
    """
    Get paragliding spots database status and statistics.

    Returns:
        Statistics about synced spots and last sync time

    Example:
        GET /api/spots/status
    """
    from spots import get_sync_status

    return get_sync_status(db)


@public_router.get("/spots/search-with-weather")
async def search_spots_with_weather(
    city: str | None = None,
    lat: float | None = None,
    lon: float | None = None,
    radius_km: int = 50,
    type: str | None = None,
    limit: int = 5,
    db: Session = Depends(get_db),
):
    """
    Search for paragliding spots AND get weather for each result.

    This is the ULTIMATE endpoint: find spots near you and immediately see
    which ones have good conditions!

    Args:
        city: City name (e.g., "Besançon")
        lat: Latitude (decimal degrees)
        lon: Longitude (decimal degrees)
        radius_km: Search radius in kilometers (default: 50)
        type: Filter by spot type: "takeoff", "landing", or omit for both
        limit: Max number of spots to return with weather (default: 5, max: 10)

    Returns:
        List of spots with their weather forecasts and para-index

    Example:
        GET /api/spots/search-with-weather?city=Besançon&limit=3
        GET /api/spots/search-with-weather?lat=47.24&lon=6.02&radius_km=30&type=takeoff
    """
    from spots import search_by_city, search_by_coordinates

    # Validate limit
    if limit > 10:
        limit = 10
    elif limit < 1:
        limit = 1

    # Validate parameters (same as regular search)
    if city and (lat is not None or lon is not None):
        raise HTTPException(
            status_code=400, detail="Provide either 'city' OR ('lat' AND 'lon'), not both"
        )

    if not city and (lat is None or lon is None):
        raise HTTPException(
            status_code=400, detail="Must provide either 'city' OR both 'lat' and 'lon'"
        )

    if type and type not in ["takeoff", "landing"]:
        raise HTTPException(status_code=400, detail="Type must be 'takeoff' or 'landing'")

    # Perform search
    if city:
        search_result = search_by_city(db, city, radius_km, type)
    else:
        search_result = search_by_coordinates(db, lat, lon, radius_km, type)

    # Check for geocoding error
    if "error" in search_result:
        raise HTTPException(status_code=404, detail=search_result["error"])

    # Get top N spots
    spots = search_result["spots"][:limit]

    # Fetch weather for each spot in parallel
    weather_tasks = []
    for spot in spots:
        weather_tasks.append(
            get_normalized_forecast(
                spot["latitude"],
                spot["longitude"],
                0,  # Today
                site_name=spot["name"],
                elevation_m=spot.get("elevation_m"),
            )
        )

    weather_results = await asyncio.gather(*weather_tasks)

    # Combine spots with weather
    spots_with_weather = []
    for i, spot in enumerate(spots):
        weather_data = weather_results[i]

        if weather_data.get("success"):
            consensus = weather_data.get("consensus", [])
            para_result = calculate_para_index(consensus)
            slots = analyze_hourly_slots(consensus)

            spot_with_weather = {
                **spot,  # All spot data (name, type, coords, etc.)
                "weather": {
                    "para_index": para_result.get("para_index"),
                    "verdict": para_result.get("verdict"),
                    "reasons": para_result.get("reasons"),
                    "flyable_slots": slots,
                    "sunrise": weather_data.get("sunrise"),
                    "sunset": weather_data.get("sunset"),
                    "total_sources": weather_data.get("total_sources", 0),
                },
            }
        else:
            # Weather fetch failed, include spot without weather
            spot_with_weather = {
                **spot,
                "weather": {"error": weather_data.get("error", "Failed to fetch weather")},
            }

        spots_with_weather.append(spot_with_weather)

    return {
        "query": search_result["query"],
        "total_spots_found": search_result["total"],
        "spots_with_weather": spots_with_weather,
        "showing": len(spots_with_weather),
    }


@public_router.get("/spots/detail/{spot_id}")
async def get_paragliding_spot_detail(spot_id: str, db: Session = Depends(get_db)):
    """
    Get full details for a specific paragliding spot.

    Args:
        spot_id: Spot ID (e.g., "openaip_...", "pgs_...", "merged_...")

    Returns:
        Full spot details including metadata

    Example:
        GET /api/spots/detail/openaip_6293a4af1234567
    """
    from spots import get_spot_by_id

    spot = get_spot_by_id(db, spot_id)

    if not spot:
        raise HTTPException(status_code=404, detail=f"Spot not found: {spot_id}")

    return spot


@public_router.get("/spots/weather/{spot_id}")
async def get_spot_weather(
    spot_id: str, day_index: int = 0, days: int = 1, db: Session = Depends(get_db)
):
    """
    Get weather forecast for ANY paragliding spot (from spots database).

    This endpoint allows you to get weather for any spot found via search,
    not just your saved sites.

    Args:
        spot_id: Paragliding spot ID (e.g., "merged_884e0213d9116315")
        day_index: 0=today, 1=tomorrow (default: 0)
        days: Number of days to return (default: 1)

    Returns:
        Full weather forecast with para-index, consensus data, etc.

    Example:
        GET /api/spots/weather/merged_884e0213d9116315?days=3
    """
    day_index = max(0, min(6, day_index))
    days = max(1, min(7, days))

    from spots import get_spot_by_id

    # Get spot from paragliding_spots table
    spot = get_spot_by_id(db, spot_id)

    if not spot:
        raise HTTPException(status_code=404, detail=f"Spot not found: {spot_id}")

    # Check if we have coordinates
    if not spot.get("latitude") or not spot.get("longitude"):
        raise HTTPException(status_code=400, detail="Spot has no coordinates")

    # Fetch weather data (same as regular weather endpoint)
    tasks = []
    for d in range(days):
        tasks.append(
            get_normalized_forecast(
                spot["latitude"],
                spot["longitude"],
                day_index + d,
                site_name=spot["name"],
                elevation_m=spot.get("elevation_m"),
            )
        )

    results = await asyncio.gather(*tasks)

    # Combine all days into single response
    all_consensus = []
    total_sources = 0
    sunrise_time = None
    sunset_time = None

    for day_result in results:
        if day_result.get("success"):
            all_consensus.extend(day_result.get("consensus", []))
            total_sources = max(total_sources, day_result.get("total_sources", 0))

            if not sunrise_time and day_result.get("sunrise"):
                sunrise_time = day_result.get("sunrise")
                sunset_time = day_result.get("sunset")
        else:
            return {
                "spot_id": spot_id,
                "spot_name": spot["name"],
                "error": day_result.get("error", "Failed to fetch weather data"),
                "day_index": day_index,
                "days": days,
            }

    # Calculate para_index
    para_result = calculate_para_index(all_consensus)

    # Analyze hourly slots
    slots = analyze_hourly_slots(all_consensus)
    slots_summary = format_slots_summary(slots)

    # Build sources metadata
    from scrapers.config import get_source_config

    sources_metadata = {}
    for source_name in ["open-meteo", "weatherapi", "meteo-parapente", "meteociel", "meteoblue"]:
        config = get_source_config(source_name)
        sources_metadata[source_name] = {
            "name": config.get("name", source_name),
            "temporal_resolution": config.get("temporal_resolution", "unknown"),
            "coverage": config.get("coverage", "unknown"),
            "forecast_range": config.get("forecast_range", "unknown"),
            "model": config.get("model", "unknown"),
        }

    # Extract cached_at from the first day result
    cached_at = None
    for day_result in results:
        if day_result.get("cached_at"):
            cached_at = day_result["cached_at"]
            break

    return {
        "spot_id": spot_id,
        "spot_name": spot["name"],
        "spot_type": spot["type"],
        "spot_orientation": spot.get("orientation"),
        "spot_elevation_m": spot.get("elevation_m"),
        "spot_rating": spot.get("rating"),
        "coordinates": {"latitude": spot["latitude"], "longitude": spot["longitude"]},
        "day_index": day_index,
        "days": days,
        "cached_at": cached_at,
        "consensus": all_consensus,
        "para_index": para_result.get("para_index"),
        "verdict": para_result.get("verdict"),
        "reasons": para_result.get("reasons"),
        "flyable_slots": slots,
        "slots_summary": slots_summary,
        "total_sources": total_sources,
        "sunrise": sunrise_time,
        "sunset": sunset_time,
        "sources_metadata": sources_metadata,
    }


# ============================================================================
# USER SITES ENDPOINTS (Original - for user-managed custom spots)
# ============================================================================


@router.post(
    "/sites/practical-info/suggestions",
    response_model=SitePracticalInfoSuggestionResponse,
)
async def suggest_site_practical_info_endpoint(
    request: SitePracticalInfoSuggestionRequest,
) -> SitePracticalInfoSuggestionResponse:
    """Return web-grounded suggestions for private practical site notes."""
    from site_practical_info import suggest_site_practical_info

    try:
        response = await suggest_site_practical_info(request.model_dump())
        return SitePracticalInfoSuggestionResponse.model_validate(response)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@public_router.get("/spots", response_model=SpotsResponse)
def get_spots(db: Session = Depends(get_db)):
    """Get all user-managed paragliding spots with flight counts"""
    sites = db.query(Site).all()
    flight_counts = {site.id: 0 for site in sites}
    landing_sites_by_takeoff: dict[str, list[Site]] = {}
    associations = (
        db.query(SiteLandingAssociation, Site)
        .join(Site, Site.id == SiteLandingAssociation.landing_site_id)
        .all()
    )
    for association, landing_site in associations:
        landing_sites_by_takeoff.setdefault(association.takeoff_site_id, []).append(landing_site)

    # Flights count toward their takeoff site and exactly one landing. A manually
    # selected landing takes precedence; otherwise infer it from the final GPX point.
    from spots.distance import haversine_distance

    for flight in db.query(Flight).all():
        if flight.site_id and flight.site_id in flight_counts:
            flight_counts[flight.site_id] += 1

        if flight.landing_site_id:
            if flight.landing_site_id != flight.site_id and flight.landing_site_id in flight_counts:
                flight_counts[flight.landing_site_id] += 1
            continue

        if flight.landing_site_source == "cleared" or not flight.site_id:
            continue
        landing_sites = landing_sites_by_takeoff.get(flight.site_id, [])
        gpx_path = _flight_source_gpx_path(flight)
        if not landing_sites or not gpx_path or not gpx_path.is_file():
            continue
        try:
            coordinates = parse_gpx_file(gpx_path)
        except (OSError, ET.ParseError, ValueError) as exc:
            logger.warning("Could not read GPX for landing count on flight %s: %s", flight.id, exc)
            continue
        if not coordinates:
            continue

        final_point = coordinates[-1]
        try:
            latitude = float(final_point["lat"])
            longitude = float(final_point["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        nearest_landing = min(
            (
                landing_site
                for landing_site in landing_sites
                if landing_site.latitude is not None and landing_site.longitude is not None
            ),
            key=lambda landing_site: haversine_distance(
                latitude, longitude, landing_site.latitude, landing_site.longitude
            ),
            default=None,
        )
        if nearest_landing is not None and nearest_landing.id in flight_counts:
            flight_counts[nearest_landing.id] += 1

    for site in sites:
        site.flight_count = flight_counts[site.id]

    return SpotsResponse(sites=sites)


@router.post("/spots")
async def create_site(site_data: SiteCreate, db: Session = Depends(get_db)):
    """
    Create a new custom site

    Args:
        site_data: Site information (name, latitude, longitude required)

    Returns:
        Created site object

    Raises:
        409: Site with same name already exists (returns existing site)
        422: Validation error (missing required fields)
    """
    # Check if site with same name already exists
    existing_site = db.query(Site).filter(func.lower(Site.name) == site_data.name.lower()).first()

    if existing_site:
        logger.info(f"Site '{site_data.name}' already exists, returning existing site")
        # Return existing site instead of creating duplicate
        return existing_site

    # Generate unique code from name
    code_base = (
        site_data.name.lower()
        .replace(" ", "-")
        .replace("'", "")
        .replace("è", "e")
        .replace("é", "e")
        .replace("à", "a")
    )
    code = code_base[:20]  # Limit to 20 chars

    # Ensure code is unique
    counter = 1
    original_code = code
    while db.query(Site).filter(Site.code == code).first():
        code = f"{original_code}-{counter}"
        counter += 1

    # Create new site
    new_site = Site(
        id=str(uuid.uuid4()),
        code=code,
        name=site_data.name,
        latitude=site_data.latitude,
        longitude=site_data.longitude,
        elevation_m=site_data.elevation_m,
        description=site_data.description,
        region=site_data.region,
        country=site_data.country or "FR",
        usage_type=site_data.usage_type or "both",
        orientation=site_data.orientation,
        practical_info=site_data.practical_info,
        site_type="user_spot",  # Mark as user-created
    )

    try:
        db.add(new_site)
        db.commit()
        db.refresh(new_site)
        logger.info(f" Created new site: {new_site.name} (ID: {new_site.id})")
        return new_site
    except Exception as e:
        db.rollback()
        logger.error(f"Failed to create site: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Site creation failed: {str(e)}") from e


@router.patch("/sites/{site_id}/orientation")
def update_site_orientation(site_id: str, orientation: str, db: Session = Depends(get_db)):
    """
    Update site orientation (direction the pilot faces at takeoff)

    Args:
        site_id: Site ID
        orientation: Compass direction (N, NE, E, SE, S, SW, W, NW, or intermediate)

    Returns:
        Updated site information

    Valid orientations:
        N, NNE, NE, ENE, E, ESE, SE, SSE, S, SSW, SW, WSW, W, WNW, NW, NNW
    """
    VALID_ORIENTATIONS = [
        "N",
        "NNE",
        "NE",
        "ENE",
        "E",
        "ESE",
        "SE",
        "SSE",
        "S",
        "SSW",
        "SW",
        "WSW",
        "W",
        "WNW",
        "NW",
        "NNW",
    ]

    orientation_upper = orientation.upper().strip()

    if orientation_upper not in VALID_ORIENTATIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid orientation '{orientation}'. Must be one of: {', '.join(VALID_ORIENTATIONS)}",
        )

    site = db.query(Site).filter(Site.id == site_id).first()
    if not site:
        raise HTTPException(status_code=404, detail="Site not found")

    old_orientation = site.orientation
    site.orientation = orientation_upper
    site.updated_at = datetime.now(UTC).replace(tzinfo=None)

    try:
        db.commit()
        db.refresh(site)
        logger.info(
            f" Updated orientation for site '{site.name}': {old_orientation} → {orientation_upper}"
        )

        return {
            "success": True,
            "site_id": site.id,
            "name": site.name,
            "orientation": site.orientation,
            "message": f"Orientation updated to {orientation_upper}",
        }
    except Exception as e:
        db.rollback()
        logger.error(f"Failed to update site orientation: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Update failed: {str(e)}") from e


@router.patch("/sites/{site_id}/camera")
def update_site_camera(
    site_id: str,
    angle: int | None = None,
    distance: int | None = None,
    close_zoom_percent: int | None = None,
    transition_percent: int | None = None,
    db: Session = Depends(get_db),
):
    """
    Update site camera position settings for 3D visualization

    Args:
        site_id: Site ID
        angle: Camera angle in degrees (0-360) - where to position camera relative to takeoff
        distance: Camera distance from takeoff in meters (default: 500)
        close_zoom_percent: Percentage of distance used near takeoff and landing (30-100)
        transition_percent: Percentage of flight used to transition camera distance (1-40)

    Returns:
        Updated site camera settings

    Examples:
        - angle=0: Camera at North, looking South
        - angle=90: Camera at East, looking West
        - angle=180: Camera at South, looking North
    """
    site = db.query(Site).filter(Site.id == site_id).first()
    if not site:
        raise HTTPException(status_code=404, detail="Site not found")

    # Validate and update angle if provided
    if angle is not None:
        if angle < 0 or angle > 360:
            raise HTTPException(status_code=400, detail="Angle must be between 0 and 360 degrees")
        site.camera_angle = angle

    # Validate and update distance if provided
    if distance is not None:
        if distance < 50 or distance > 5000:
            raise HTTPException(
                status_code=400, detail="Distance must be between 50 and 5000 meters"
            )
        site.camera_distance = distance

    if close_zoom_percent is not None:
        if close_zoom_percent < 30 or close_zoom_percent > 100:
            raise HTTPException(
                status_code=400, detail="Close zoom percent must be between 30 and 100"
            )
        site.camera_close_zoom_percent = close_zoom_percent

    if transition_percent is not None:
        if transition_percent < 1 or transition_percent > 40:
            raise HTTPException(
                status_code=400, detail="Transition percent must be between 1 and 40"
            )
        site.camera_transition_percent = transition_percent

    site.updated_at = datetime.now(UTC).replace(tzinfo=None)

    try:
        db.commit()
        db.refresh(site)
        logger.info(
            f" Updated camera settings for site '{site.name}': angle={site.camera_angle}°, distance={site.camera_distance}m"
        )

        return {
            "success": True,
            "site_id": site.id,
            "name": site.name,
            "camera_angle": site.camera_angle,
            "camera_distance": site.camera_distance,
            "camera_close_zoom_percent": site.camera_close_zoom_percent,
            "camera_transition_percent": site.camera_transition_percent,
            "message": "Camera settings updated successfully",
        }
    except Exception as e:
        db.rollback()
        logger.error(f"Failed to update site camera settings: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Update failed: {str(e)}") from e


@router.patch("/sites/{site_id}")
def update_site(site_id: str, site_data: SiteUpdate, db: Session = Depends(get_db)):
    """
    Update site details

    Args:
        site_id: Site ID to update
        site_data: Site fields to update (all optional)

    Returns:
        Updated site object

    Raises:
        404: Site not found
        400: Validation error (e.g., duplicate code)
    """
    site = db.query(Site).filter(Site.id == site_id).first()
    if not site:
        raise HTTPException(status_code=404, detail="Site not found")

    update_data = site_data.model_dump(exclude_unset=True)

    # If code is being changed, check uniqueness
    if "code" in update_data and update_data["code"] != site.code:
        existing = db.query(Site).filter(Site.code == update_data["code"]).first()
        if existing:
            raise HTTPException(
                status_code=400, detail=f"Site with code '{update_data['code']}' already exists"
            )

    # Apply updates
    for field, value in update_data.items():
        setattr(site, field, value)

    site.updated_at = datetime.now(UTC).replace(tzinfo=None)

    try:
        db.commit()
        db.refresh(site)
        logger.info(f"Updated site '{site.name}' (ID: {site_id}): {list(update_data.keys())}")
        return site
    except Exception as e:
        db.rollback()
        logger.error(f"Failed to update site {site_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Update failed: {str(e)}") from e


@router.delete("/sites/{site_id}")
def delete_site(site_id: str, db: Session = Depends(get_db)):
    """
    Delete a site

    Args:
        site_id: Site ID to delete

    Returns:
        Success message

    Raises:
        404: Site not found
        400: Site has associated flights (cannot delete)
    """
    site = db.query(Site).filter(Site.id == site_id).first()
    if not site:
        raise HTTPException(status_code=404, detail="Site not found")

    # Check for associated flights
    flight_count = db.query(Flight).filter(Flight.site_id == site_id).count()
    landing_flight_count = db.query(Flight).filter(Flight.landing_site_id == site_id).count()

    if flight_count > 0:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot delete site '{site.name}': {flight_count} flight(s) are linked to this site. "
            f"Please reassign or unlink these flights before deleting the site.",
        )

    if landing_flight_count > 0:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot delete site '{site.name}': {landing_flight_count} flight(s) use this site as a landing. "
            f"Please reassign or unlink these flights before deleting the site.",
        )

    try:
        site_name = site.name
        db.delete(site)
        db.commit()
        logger.info(f"Deleted site '{site_name}' (ID: {site_id})")

        return {
            "success": True,
            "message": f"Site '{site_name}' deleted successfully",
            "site_id": site_id,
        }
    except Exception as e:
        db.rollback()
        logger.error(f"Failed to delete site {site_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Deletion failed: {str(e)}") from e


# ============================================================================
# LANDING ASSOCIATIONS ENDPOINTS
# ============================================================================


@router.get("/sites/{site_id}/landings")
def get_landing_associations(site_id: str, db: Session = Depends(get_db)):
    """List all landing sites associated with a takeoff site"""
    site = db.query(Site).filter(Site.id == site_id).first()
    if not site:
        raise HTTPException(status_code=404, detail="Site not found")

    associations = (
        db.query(SiteLandingAssociation)
        .filter(SiteLandingAssociation.takeoff_site_id == site_id)
        .all()
    )

    result = []
    for assoc in associations:
        landing_site = db.query(Site).filter(Site.id == assoc.landing_site_id).first()
        assoc_data = LandingAssociationSchema.model_validate(assoc)
        if landing_site:
            assoc_data.landing_site = SiteSchema.model_validate(landing_site)
        result.append(assoc_data)

    return result


@router.post("/sites/{site_id}/landings", status_code=201)
def create_landing_association(
    site_id: str, data: LandingAssociationCreate, db: Session = Depends(get_db)
):
    """Associate a landing site with a takeoff site"""
    from sqlalchemy.exc import IntegrityError

    from spots.distance import haversine_distance

    takeoff = db.query(Site).filter(Site.id == site_id).first()
    if not takeoff:
        raise HTTPException(status_code=404, detail="Takeoff site not found")

    if data.landing_site_id == site_id:
        raise HTTPException(status_code=400, detail="A site cannot be its own landing")

    landing = db.query(Site).filter(Site.id == data.landing_site_id).first()
    if not landing:
        raise HTTPException(status_code=404, detail="Landing site not found")

    if None in (takeoff.latitude, takeoff.longitude, landing.latitude, landing.longitude):
        raise HTTPException(
            status_code=400,
            detail="Both takeoff and landing sites must have coordinates",
        )

    existing = (
        db.query(SiteLandingAssociation)
        .filter(
            SiteLandingAssociation.takeoff_site_id == site_id,
            SiteLandingAssociation.landing_site_id == data.landing_site_id,
        )
        .first()
    )
    if existing:
        raise HTTPException(status_code=409, detail="This landing association already exists")

    distance = haversine_distance(
        takeoff.latitude, takeoff.longitude, landing.latitude, landing.longitude
    )

    if data.is_primary:
        db.query(SiteLandingAssociation).filter(
            SiteLandingAssociation.takeoff_site_id == site_id,
            SiteLandingAssociation.is_primary.is_(True),
        ).update({"is_primary": False})

    assoc = SiteLandingAssociation(
        id=str(uuid.uuid4()),
        takeoff_site_id=site_id,
        landing_site_id=data.landing_site_id,
        is_primary=data.is_primary,
        distance_km=distance,
        notes=data.notes,
    )
    db.add(assoc)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=409, detail="This landing association already exists"
        ) from None
    db.refresh(assoc)

    logger.info(f"Created landing association: {takeoff.name} -> {landing.name} ({distance} km)")

    result = LandingAssociationSchema.model_validate(assoc)
    result.landing_site = SiteSchema.model_validate(landing)
    return result


@router.patch("/sites/{site_id}/landings/{assoc_id}")
def update_landing_association(
    site_id: str,
    assoc_id: str,
    data: LandingAssociationUpdate,
    db: Session = Depends(get_db),
):
    """Update a landing association (is_primary, notes)"""
    assoc = (
        db.query(SiteLandingAssociation)
        .filter(
            SiteLandingAssociation.id == assoc_id,
            SiteLandingAssociation.takeoff_site_id == site_id,
        )
        .first()
    )
    if not assoc:
        raise HTTPException(status_code=404, detail="Landing association not found")

    if data.is_primary is True:
        db.query(SiteLandingAssociation).filter(
            SiteLandingAssociation.takeoff_site_id == site_id,
            SiteLandingAssociation.is_primary.is_(True),
            SiteLandingAssociation.id != assoc_id,
        ).update({"is_primary": False})
        assoc.is_primary = True
    elif data.is_primary is False:
        assoc.is_primary = False

    if data.notes is not None:
        assoc.notes = data.notes

    db.commit()
    db.refresh(assoc)

    landing = db.query(Site).filter(Site.id == assoc.landing_site_id).first()
    result = LandingAssociationSchema.model_validate(assoc)
    if landing:
        result.landing_site = SiteSchema.model_validate(landing)
    return result


@router.delete("/sites/{site_id}/landings/{assoc_id}")
def delete_landing_association(site_id: str, assoc_id: str, db: Session = Depends(get_db)):
    """Remove a landing association"""
    assoc = (
        db.query(SiteLandingAssociation)
        .filter(
            SiteLandingAssociation.id == assoc_id,
            SiteLandingAssociation.takeoff_site_id == site_id,
        )
        .first()
    )
    if not assoc:
        raise HTTPException(status_code=404, detail="Landing association not found")

    db.delete(assoc)
    db.commit()
    logger.info(f"Deleted landing association {assoc_id}")
    return {"success": True, "message": "Landing association deleted"}


@router.get("/sites/{site_id}/landings/weather")
async def get_landing_associations_weather(
    site_id: str, day_index: int = 0, db: Session = Depends(get_db)
):
    """Get weather for all landing sites associated with a takeoff"""
    from para_index import calculate_hourly_para_index, get_hourly_verdict, get_thermal_strength

    site = db.query(Site).filter(Site.id == site_id).first()
    if not site:
        raise HTTPException(status_code=404, detail="Site not found")

    associations = (
        db.query(SiteLandingAssociation)
        .filter(SiteLandingAssociation.takeoff_site_id == site_id)
        .order_by(
            SiteLandingAssociation.is_primary.desc(),
            SiteLandingAssociation.distance_km.asc(),
            SiteLandingAssociation.id.asc(),
        )
        .limit(10)
        .all()
    )

    if not associations:
        return []

    landing_sites = {}
    for assoc in associations:
        landing = db.query(Site).filter(Site.id == assoc.landing_site_id).first()
        if landing:
            landing_sites[assoc.id] = (assoc, landing)

    tasks = []
    assoc_ids = []
    for assoc_id, (_assoc, landing) in landing_sites.items():
        tasks.append(
            get_normalized_forecast(
                landing.latitude,
                landing.longitude,
                day_index,
                site_name=landing.name,
                elevation_m=landing.elevation_m,
            )
        )
        assoc_ids.append(assoc_id)

    results = await asyncio.gather(*tasks)

    weather_data = []
    for assoc_id, day_result in zip(assoc_ids, results, strict=True):
        assoc, landing = landing_sites[assoc_id]
        entry = {
            "landing_site_id": landing.id,
            "landing_site_name": landing.name,
            "distance_km": assoc.distance_km,
            "is_primary": assoc.is_primary,
        }

        if day_result.get("success"):
            consensus = day_result.get("consensus", [])
            sunrise_time = day_result.get("sunrise")
            sunset_time = day_result.get("sunset")

            for hour in consensus:
                hour["para_index"] = calculate_hourly_para_index(hour)
                hour["verdict"] = get_hourly_verdict(hour["para_index"])
                cape = hour.get("cape")
                li = hour.get("lifted_index")
                hour["thermal_strength"] = get_thermal_strength(cape, li)

            # Filter to flyable hours (sunrise to sunset) like the main weather endpoint
            flyable_consensus = consensus
            if sunrise_time and sunset_time:
                try:
                    sunrise_hour = int(sunrise_time.split(":")[0])
                    sunset_hour = int(sunset_time.split(":")[0])
                    flyable_consensus = [
                        h for h in consensus if sunrise_hour <= h.get("hour", 0) <= sunset_hour
                    ]
                except (ValueError, IndexError):
                    pass

            para_result = calculate_para_index(flyable_consensus)
            entry["weather"] = {
                "consensus": consensus,
                "para_index": para_result["para_index"],
                "verdict": para_result["verdict"],
                "emoji": para_result["emoji"],
                "sunrise": sunrise_time,
                "sunset": sunset_time,
            }
        else:
            entry["weather"] = {"error": day_result.get("error", "Failed to fetch weather")}

        weather_data.append(entry)

    return weather_data


# ============================================================================
# BEST SPOT RECOMMENDATION ENDPOINT
# ============================================================================
# IMPORTANT: This must be BEFORE /spots/{spot_id} to avoid route collision


def _validate_optional_coordinates(latitude: float | None, longitude: float | None) -> None:
    if (latitude is None) != (longitude is None):
        raise HTTPException(
            status_code=422,
            detail="latitude and longitude must be provided together",
        )


@public_router.get("/spots/best")
async def get_best_spot(
    day_index: int = Query(
        default=0, ge=0, le=6, description="Day index (0=today, 1=tomorrow, ..., 6=in 6 days)"
    ),
    latitude: float | None = Query(default=None, ge=-90, le=90),
    longitude: float | None = Query(default=None, ge=-180, le=180),
    radius_km: float = Query(default=50, gt=0, le=500),
    db: Session = Depends(get_db),
):
    """
    Get the best flying spot for a specific day based on Para-Index and wind conditions

    This endpoint:
    1. Returns cached result if available (fast response)
    2. Calculates from database if cache miss
    3. Cache for day 0 (today) is automatically refreshed every hour by scheduler
    4. Other days (1-6) are calculated on-demand and cached for 60 minutes

    Args:
        day_index: Day index (0-6) where 0 is today, 1 is tomorrow, etc.

    Returns:
        Best spot with score, Para-Index, wind conditions, and reasoning

    Example response:
        {
            "site": {
                "id": "site-arguel",
                "code": "arguel",
                "name": "Arguel",
                "latitude": 47.2369,
                "longitude": 6.0636,
                "orientation": "W",
                "rating": 4
            },
            "paraIndex": 75,
            "windDirection": "W",
            "windSpeed": 15.0,
            "windFavorability": "good",
            "score": 75.0,
            "reason": "Excellentes conditions (Para-Index 75), vent favorable W 15km/h",
            "verdict": "BON"
        }
    """
    from best_spot import get_best_spot_cached

    try:
        _validate_optional_coordinates(latitude, longitude)
        best_spot = await get_best_spot_cached(db, day_index, latitude, longitude, radius_km)

        if not best_spot:
            raise HTTPException(
                status_code=404,
                detail=f"No forecast data available for day {day_index}. The scheduler may not have run yet or weather data is unavailable.",
            )

        return best_spot

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting best spot: {e}", exc_info=True)
        raise HTTPException(
            status_code=500, detail=f"Failed to calculate best spot: {str(e)}"
        ) from e


@public_router.get("/spots/best/hourly")
async def get_hourly_best_spots(
    day_index: int = Query(
        default=0,
        ge=0,
        le=6,
        description="Day index (0=today, 1=tomorrow, ..., 6=in 6 days)",
    ),
    hours: int = Query(default=24, ge=1, le=24, description="Maximum number of hourly winners"),
    latitude: float | None = Query(default=None, ge=-90, le=90),
    longitude: float | None = Query(default=None, ge=-180, le=180),
    radius_km: float = Query(default=50, gt=0, le=500),
    db: Session = Depends(get_db),
):
    """Get the best flying spot for each upcoming flyable hour."""
    from best_spot import get_hourly_best_spots_cached

    try:
        _validate_optional_coordinates(latitude, longitude)
        hourly_best_spots = await get_hourly_best_spots_cached(
            db, day_index, hours, latitude, longitude, radius_km
        )

        if not hourly_best_spots:
            raise HTTPException(
                status_code=404,
                detail=f"No hourly forecast data available for day {day_index}.",
            )

        return hourly_best_spots

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting hourly best spots: {e}", exc_info=True)
        raise HTTPException(
            status_code=500, detail=f"Failed to calculate hourly best spots: {str(e)}"
        ) from e


@public_router.get("/spots/{spot_id}", response_model=SiteSchema)
def get_spot(spot_id: str, db: Session = Depends(get_db)):
    """Get a specific user-managed spot"""
    site = db.query(Site).filter(Site.id == spot_id).first()
    if not site:
        raise HTTPException(status_code=404, detail="Spot not found")
    return site


# ============================================================================
# ADMIN ENDPOINTS
# ============================================================================


@router.post("/admin/seed-sites")
async def seed_sites_endpoint(db: Session = Depends(get_db)):
    """
    Admin endpoint: Seed database with default sites

    Creates or updates the 6 default flying sites:
    - Arguel
    - Mont Poupet Nord, Nord-Ouest, Ouest, Sud
    - La Côte

    Returns:
        Success status and list of created sites
    """
    from datetime import datetime

    try:
        # Define the 6 sites with precise coordinates
        sites_data = [
            {
                "id": "site-arguel",
                "code": "arguel",
                "name": "Arguel",
                "latitude": 47.1944,
                "longitude": 5.9896,
                "elevation_m": 462,
                "region": "Besançon",
                "country": "FR",
                "rating": 3,
                "orientation": "NNW",
                "linked_spot_id": "merged_884e0213d9116315",
            },
            {
                "id": "site-mont-poupet-nord",
                "code": "mont-poupet-nord",
                "name": "Mont Poupet Nord",
                "latitude": 46.9716,
                "longitude": 5.8776,
                "elevation_m": 795,
                "region": "Besançon",
                "country": "FR",
                "rating": 4,
                "orientation": "N",
                "linked_spot_id": "merged_d370be468747c90a",
            },
            {
                "id": "site-mont-poupet-nw",
                "code": "mont-poupet-nw",
                "name": "Mont Poupet Nord-Ouest",
                "latitude": 46.9701,
                "longitude": 5.8742,
                "elevation_m": 795,
                "region": "Besançon",
                "country": "FR",
                "rating": 3,
                "orientation": "NW",
                "linked_spot_id": "merged_c30c861b49a65324",
            },
            {
                "id": "site-mont-poupet-ouest",
                "code": "mont-poupet-ouest",
                "name": "Mont Poupet Ouest",
                "latitude": 46.9693,
                "longitude": 5.8747,
                "elevation_m": 795,
                "region": "Besançon",
                "country": "FR",
                "rating": 4,
                "orientation": "W",
                "linked_spot_id": "merged_359e1153c44c269e",
            },
            {
                "id": "site-mont-poupet-sud",
                "code": "mont-poupet-sud",
                "name": "Mont Poupet Sud",
                "latitude": 46.9691,
                "longitude": 5.8762,
                "elevation_m": 795,
                "region": "Besançon",
                "country": "FR",
                "rating": 1,
                "orientation": "S",
                "linked_spot_id": "merged_60fbcc6724417e87",
            },
            {
                "id": "site-la-cote",
                "code": "la-cote",
                "name": "La Côte",
                "latitude": 46.9424,
                "longitude": 5.8438,
                "elevation_m": 800,
                "region": "Besançon",
                "country": "FR",
                "rating": 2,
                "orientation": "N",
                "linked_spot_id": "merged_d3836f8db6c839fa",
            },
        ]

        created_sites = []
        now = datetime.now(UTC).replace(tzinfo=None)

        for site_data in sites_data:
            # Check if site exists
            existing = db.query(Site).filter(Site.id == site_data["id"]).first()

            if existing:
                # Update existing site
                for key, value in site_data.items():
                    if key != "id":
                        setattr(existing, key, value)
                existing.updated_at = now
                logger.info(f"Updated site: {site_data['name']}")
            else:
                # Create new site
                site = Site(**site_data, created_at=now, updated_at=now)
                db.add(site)
                logger.info(f"Created site: {site_data['name']}")

            created_sites.append(site_data["name"])

        db.commit()

        # Return count
        total_sites = db.query(Site).count()

        return {
            "success": True,
            "message": f"Successfully seeded {len(created_sites)} sites",
            "sites": created_sites,
            "total_sites_in_db": total_sites,
        }

    except Exception as e:
        db.rollback()
        logger.error(f"Error seeding sites: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to seed sites: {str(e)}") from e


@router.post("/admin/refresh-weather")
async def refresh_weather_cache():
    """
    Admin endpoint: Manually trigger weather data fetch for all sites

    This is useful when:
    - Application just started and cache is empty
    - Scheduler failed due to connection issues
    - Need immediate fresh data

    Returns:
        Status of the weather fetch operation

    Example:
        POST /api/admin/refresh-weather
    """
    from scheduler import scheduled_weather_fetch

    try:
        logger.info("🔄 Manual weather refresh triggered...")
        await scheduled_weather_fetch()

        return {
            "success": True,
            "message": "Weather data refresh completed successfully",
            "timestamp": datetime.now().isoformat(),
        }

    except Exception as e:
        logger.error(f"Error during manual weather refresh: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Weather refresh failed: {str(e)}") from e


@router.post("/admin/clear-cache")
async def clear_redis_cache():
    """
    Admin endpoint: Clear all Redis cache

    Useful when:
    - Cache contains invalid/stale data
    - Need to force fresh fetch from all sources
    - Debugging cache issues

    Returns:
        Number of keys cleared
    """
    from cache import get_redis

    try:
        redis_client = await get_redis()

        # Get all weather-related keys
        weather_keys = await redis_client.keys("weather:*")
        best_spot_keys = await redis_client.keys("best_spot:*")
        all_keys = weather_keys + best_spot_keys

        if all_keys:
            deleted = await redis_client.delete(*all_keys)
            logger.info(f"🗑️ Cleared {deleted} cache keys")

            return {
                "success": True,
                "keys_deleted": deleted,
                "message": f"Successfully cleared {deleted} cache entries",
            }
        else:
            return {"success": True, "keys_deleted": 0, "message": "No cache entries to clear"}

    except Exception as e:
        logger.error(f"Error clearing cache: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to clear cache: {str(e)}") from e


@router.get("/admin/debug-cache/{site_id}")
async def debug_cache_data(site_id: str, day_index: int = 0, db: Session = Depends(get_db)):
    """
    Admin endpoint: Show RAW cache data for debugging
    """
    from cache import generate_cache_key, get_cached

    try:
        site = db.query(Site).filter(Site.id == site_id).first()
        if not site:
            raise HTTPException(status_code=404, detail=f"Site not found: {site_id}")

        # Calculate cache key the same way weather_pipeline does
        cache_key = generate_cache_key(
            "forecast",
            lat=round(site.latitude, 4),
            lon=round(site.longitude, 4),
            day_index=day_index,
        )

        cached_data = await get_cached(cache_key)

        if cached_data is not None:
            return {
                "cache_key": cache_key,
                "found": True,
                "success": cached_data.get("success"),
                "error": cached_data.get("error"),
                "consensus_count": len(cached_data.get("consensus", [])),
                "sources_count": len(cached_data.get("sources", {})),
                "sample_hour": (
                    cached_data.get("consensus", [{}])[0] if cached_data.get("consensus") else None
                ),
                "raw_keys": list(cached_data.keys()),
            }
        else:
            return {"cache_key": cache_key, "found": False}
    except Exception as e:
        logger.error(f"Error debugging cache: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e)) from e


MAX_CACHE_KEYS = 500
APP_CACHE_PREFIXES = ["weather:", "best_spot:", "emagram:"]


def _build_forecast_cache_signature_map(db: Session) -> dict[str, dict[str, Any]]:
    """Build a reverse index from forecast hash key suffix to site metadata."""
    from cache import generate_cache_key

    signature_to_site: dict[str, dict[str, Any]] = {}

    try:
        sites = db.query(Site).all()
    except Exception as error:
        logger.warning("Skipping forecast cache resolution: unable to query sites (%s)", error)
        return signature_to_site

    for site in sites:
        if site.latitude is None or site.longitude is None:
            continue

        for day_index in range(7):
            try:
                forecast_key = generate_cache_key(
                    "forecast",
                    lat=round(site.latitude, 4),
                    lon=round(site.longitude, 4),
                    day_index=day_index,
                )
                parts = forecast_key.split(":")
                if len(parts) < 3:
                    continue

                signature_to_site[parts[2]] = {
                    "type": "weather_forecast",
                    "day_index": day_index,
                    "site_id": site.id,
                    "site_code": site.code,
                    "site_name": site.name,
                    "latitude": site.latitude,
                    "longitude": site.longitude,
                }
            except Exception as error:
                logger.warning(
                    "Skipping forecast resolution for site %s (%s)",
                    getattr(site, "id", "<unknown>"),
                    error,
                )

    return signature_to_site


def _resolve_cache_key(
    key: str, forecast_signature_map: dict[str, dict[str, Any]]
) -> dict[str, Any] | None:
    """Return a human readable resolution for a cache key when possible."""
    parts = key.split(":")

    # best_spot:day_n
    if key.startswith("best_spot:") and len(parts) == 2 and parts[1].startswith("day_"):
        try:
            day_index = int(parts[1].replace("day_", ""))
            return {
                "type": "best_spot",
                "label": "best_spot_for_day",
                "confidence": "high",
                "details": {
                    "day_index": day_index,
                },
            }
        except ValueError:
            pass

    # emagram:sounding:<station>:<hour>:<date>
    if key.startswith("emagram:sounding:") and len(parts) == 5:
        return {
            "type": "emagram_sounding",
            "label": "emagram_sounding",
            "confidence": "high",
            "details": {
                "station": parts[2],
                "sounding_hour": parts[3],
                "date": parts[4],
            },
        }

    # emagram:analysis:<site_id>:<date>:<hour_or_latest>
    if key.startswith("emagram:analysis:") and len(parts) == 5:
        return {
            "type": "emagram_analysis",
            "label": "emagram_analysis",
            "confidence": "high",
            "details": {
                "site_id": parts[2],
                "date": parts[3],
                "hour": parts[4],
            },
        }

    # weather:forecast:<hash>
    if key.startswith("weather:forecast:") and len(parts) == 3:
        hash_part = parts[2]
        forecast_meta = forecast_signature_map.get(hash_part)
        if forecast_meta is None:
            return None

        return {
            "type": "weather_forecast",
            "label": "weather_forecast",
            "confidence": "high",
            "details": {
                "day_index": forecast_meta["day_index"],
                "site_id": forecast_meta["site_id"],
                "site_code": forecast_meta["site_code"],
                "site_name": forecast_meta["site_name"],
                "latitude": forecast_meta["latitude"],
                "longitude": forecast_meta["longitude"],
            },
        }

    return None


def _normalize_redis_text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


async def _cache_emagram_analysis_marker(
    site: Site,
    analysis: EmagramAnalysis,
    forecast_date: date,
    hour: int | None,
    db: Session | None = None,
) -> None:
    """Store a lightweight Redis marker for Infrastructure cache visibility."""
    try:
        from app_settings import get_setting_int
        from cache import get_redis

        cache_ttl = get_setting_int("cache_ttl_default", db=db, default=3600)
        cache_hour = str(hour) if hour is not None else "latest"
        cache_key = f"emagram:analysis:{site.id}:{forecast_date.isoformat()}:{cache_hour}"
        cache_value = {
            "analysis_id": analysis.id,
            "site_id": site.id,
            "site_name": site.name,
            "forecast_date": forecast_date.isoformat(),
            "hour": cache_hour,
            "status": analysis.analysis_status,
            "analysis_datetime": (
                analysis.analysis_datetime.isoformat() if analysis.analysis_datetime else None
            ),
        }

        redis_client = await get_redis()
        await redis_client.set(cache_key, json.dumps(cache_value), ex=cache_ttl)
    except Exception as cache_error:
        logger.warning("Failed to write emagram analysis cache marker: %s", cache_error)


@router.get("/admin/cache")
async def get_cache_overview(db: Session = Depends(get_db)):
    """
    Admin endpoint: List all Redis cache keys with metadata, grouped by prefix.
    """
    from cache import get_redis

    try:
        redis_client = await get_redis()

        # Collect keys via scan with hard cap to avoid O(N) on large databases
        try:
            forecast_signature_map = _build_forecast_cache_signature_map(db)
        except Exception as error:
            logger.warning(
                "Skipping forecast cache resolution due to map build error (%s)",
                error,
            )
            forecast_signature_map = {}

        keys: list[str] = []
        seen_keys: set[str] = set()

        # Prefer app cache prefixes first so important groups (incl. emagram)
        # remain visible even when Redis also contains many unrelated keys.
        prefix_budget = max(1, MAX_CACHE_KEYS // max(len(APP_CACHE_PREFIXES), 1))

        for prefix in APP_CACHE_PREFIXES:
            if len(keys) >= MAX_CACHE_KEYS:
                break

            added_for_prefix = 0
            async for key in redis_client.scan_iter(match=f"{prefix}*"):
                if key in seen_keys:
                    continue

                keys.append(key)
                seen_keys.add(key)
                added_for_prefix += 1

                if added_for_prefix >= prefix_budget or len(keys) >= MAX_CACHE_KEYS:
                    break

        # Fill remaining slots with any key to preserve previous behavior for
        # non-app prefixes that may still be useful to inspect.
        if len(keys) < MAX_CACHE_KEYS:
            async for key in redis_client.scan_iter(match="*"):
                if key in seen_keys:
                    continue

                keys.append(key)
                seen_keys.add(key)

                if len(keys) >= MAX_CACHE_KEYS:
                    break

        # Batch TTL + type via pipeline. strlen only works on string values;
        # Redis may also contain lists, hashes, or sets from unrelated features.
        if keys:
            pipe = redis_client.pipeline()
            for key in keys:
                pipe.ttl(key)
                pipe.type(key)
            results = await pipe.execute()

            string_size_indexes: list[int] = []
            size_pipe = redis_client.pipeline()
            for i, key in enumerate(keys):
                redis_type = _normalize_redis_text(results[i * 2 + 1])
                if redis_type == "string":
                    string_size_indexes.append(i)
                    size_pipe.strlen(key)
            size_results = await size_pipe.execute() if string_size_indexes else []
            sizes = [0] * len(keys)
            for result_index, key_index in enumerate(string_size_indexes):
                sizes[key_index] = size_results[result_index]
        else:
            results = []
            sizes = []

        # Group by prefix (part before 2nd colon, or full key)
        groups: dict = {}
        for i, key in enumerate(keys):
            ttl = results[i * 2]
            redis_type = _normalize_redis_text(results[i * 2 + 1])
            size = sizes[i]

            parts = key.split(":")
            prefix = ":".join(parts[:2]) if len(parts) >= 3 else parts[0]

            if prefix not in groups:
                groups[prefix] = {"count": 0, "keys": []}
            groups[prefix]["count"] += 1
            groups[prefix]["keys"].append(
                {
                    "key": key,
                    "ttl": ttl,
                    "size": size,
                    "redis_type": redis_type,
                    "resolved": _resolve_cache_key(key, forecast_signature_map),
                }
            )

        # Total + memory info
        total_keys = await redis_client.dbsize()
        truncated = total_keys > len(keys)
        memory_usage = None
        try:
            info = await redis_client.info("memory")
            memory_usage = info.get("used_memory_human")
        except Exception:
            pass

        return {
            "total_keys": total_keys,
            "memory_usage": memory_usage,
            "groups": groups,
            "truncated": truncated,
        }

    except Exception as e:
        logger.error(f"Error getting cache overview: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.get("/admin/cache/{key:path}")
async def get_cache_key_detail(key: str, db: Session = Depends(get_db)):
    """
    Admin endpoint: Get full cached value for a specific key.
    """
    from cache import get_redis

    try:
        redis_client = await get_redis()
        redis_type = _normalize_redis_text(await redis_client.type(key))

        if redis_type == "none":
            raise HTTPException(status_code=404, detail=f"Key not found: {key}")

        ttl = await redis_client.ttl(key)
        if redis_type == "string":
            raw = await redis_client.get(key)
            size = await redis_client.strlen(key)

            # Try to parse as JSON
            try:
                value = json.loads(raw)
                value_type = "json"
            except (json.JSONDecodeError, TypeError):
                value = raw
                value_type = "string"
        else:
            size = 0
            value = None
            value_type = "string"

        try:
            forecast_signature_map = _build_forecast_cache_signature_map(db)
        except Exception as error:
            logger.warning(
                "Skipping forecast cache resolution due to map build error (%s)",
                error,
            )
            forecast_signature_map = {}

        resolved = _resolve_cache_key(key, forecast_signature_map)

        return {
            "key": key,
            "ttl": ttl,
            "size": size,
            "value": value,
            "type": value_type,
            "redis_type": redis_type,
            "resolved": resolved,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting cache key detail: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.delete("/admin/cache/{key:path}")
async def delete_cache_key(key: str):
    """
    Admin endpoint: Delete a single cache key or keys matching a glob pattern.
    """
    from cache import get_redis

    try:
        redis_client = await get_redis()

        if "*" in key:
            # Pattern delete — restrict to app prefixes to avoid wiping unrelated keys
            if key == "*":
                keys_to_delete = []
                for prefix in APP_CACHE_PREFIXES:
                    async for k in redis_client.scan_iter(match=f"{prefix}*"):
                        keys_to_delete.append(k)
            else:
                keys_to_delete = []
                async for k in redis_client.scan_iter(match=key):
                    keys_to_delete.append(k)
            if keys_to_delete:
                deleted = await redis_client.delete(*keys_to_delete)
            else:
                deleted = 0
        else:
            deleted = await redis_client.delete(key)

        return {"success": True, "keys_deleted": deleted}

    except Exception as e:
        logger.error(f"Error deleting cache key: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.get("/admin/test-weather/{site_id}")
async def test_weather_fetch(site_id: str, db: Session = Depends(get_db)):
    """
    Admin endpoint: Test weather fetching for a specific site with detailed diagnostics

    Returns detailed information about what's working and what's failing
    """
    from weather_pipeline import get_normalized_forecast

    try:
        # Get site info
        site = db.query(Site).filter(Site.id == site_id).first()
        if not site:
            raise HTTPException(status_code=404, detail=f"Site not found: {site_id}")

        logger.info(f"🧪 Testing weather fetch for {site.name} ({site.latitude}, {site.longitude})")

        # Try fetching day 0
        result = await get_normalized_forecast(
            lat=site.latitude,
            lon=site.longitude,
            day_index=0,
            site_name=site.name,
            elevation_m=site.elevation_m,
        )

        # Analyze the result
        diagnostics = {
            "site": {
                "id": site_id,
                "name": site.name,
                "lat": site.latitude,
                "lon": site.longitude,
                "elevation": site.elevation_m,
            },
            "fetch_result": {
                "success": result.get("success", False),
                "error": result.get("error"),
                "sources": result.get("sources", {}),
                "consensus_hours": len(result.get("consensus", [])),
                "timestamp": result.get("timestamp"),
            },
            "sources_status": {},
        }

        # Check each source
        sources = result.get("sources", {})
        for source_name, source_data in sources.items():
            if isinstance(source_data, dict):
                diagnostics["sources_status"][source_name] = {
                    "success": source_data.get("success", False),
                    "error": source_data.get("error"),
                    "hourly_count": (
                        len(source_data.get("hourly", [])) if "hourly" in source_data else 0
                    ),
                }

        return diagnostics

    except Exception as e:
        logger.error(f"Error in test-weather: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.post("/admin/sites/link-to-spots")
async def link_user_sites_to_spots(db: Session = Depends(get_db)):
    """
    Admin endpoint: Link existing user sites to external paragliding spots.

    This will:
    - Find matching paragliding spots within 500m of each user site
    - Link the site to the external spot for enhanced data
    - Update site coordinates to precise GPS coordinates
    - Update elevation from external data

    Returns:
        Statistics about linked sites

    Example:
        POST /api/admin/sites/link-to-spots
    """
    from spots.site_updater import link_sites_to_spots

    logger.info("Admin: Linking user sites to paragliding spots...")
    stats = link_sites_to_spots(db)

    if "error" in stats:
        raise HTTPException(status_code=500, detail=f"Linking failed: {stats['error']}")

    return {
        "success": True,
        "message": f"Linked {stats['linked']} of {stats['total_sites']} sites",
        "stats": stats,
    }


# ============================================================================
# Weather endpoints (UPDATED with pipeline + para_index)
# ============================================================================
async def _build_coordinate_weather_payload(
    latitude: float,
    longitude: float,
    name: str,
    day_index: int,
    days: int = 1,
    elevation_m: int | None = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Build the standard weather payload for free coordinates."""
    day_index = max(0, min(6, day_index))
    days = max(1, min(7, days))

    tasks = [
        get_normalized_forecast(
            latitude,
            longitude,
            day_index + d,
            site_name=name,
            elevation_m=elevation_m,
            force_refresh=force_refresh,
        )
        for d in range(days)
    ]
    results = await asyncio.gather(*tasks)

    all_consensus = []
    total_sources = 0
    sunrise_time = None
    sunset_time = None
    cached_at = None

    for day_result in results:
        if not day_result.get("success"):
            return {
                "site_id": "coordinates",
                "site_name": name,
                "error": day_result.get("error", "Failed to fetch weather data"),
                "day_index": day_index,
                "days": days,
            }

        all_consensus.extend(day_result.get("consensus", []))
        total_sources = max(total_sources, day_result.get("total_sources", 0))
        if not sunrise_time and day_result.get("sunrise"):
            sunrise_time = day_result.get("sunrise")
            sunset_time = day_result.get("sunset")
        if not cached_at and day_result.get("cached_at"):
            cached_at = day_result["cached_at"]

    from para_index import calculate_hourly_para_index, get_hourly_verdict, get_thermal_strength

    for hour in all_consensus:
        hour["para_index"] = calculate_hourly_para_index(hour)
        hour["verdict"] = get_hourly_verdict(hour["para_index"])
        hour["thermal_strength"] = get_thermal_strength(hour.get("cape"), hour.get("lifted_index"))

    flyable_consensus = all_consensus
    if sunrise_time and sunset_time:
        try:
            sunrise_hour = int(sunrise_time.split(":")[0])
            sunset_hour = int(sunset_time.split(":")[0])
            flyable_consensus = [
                h for h in all_consensus if sunrise_hour <= h.get("hour", 0) <= sunset_hour
            ]
        except (ValueError, IndexError):
            pass

    if days == 1:
        flyable_consensus = filter_remaining_hours(flyable_consensus, day_index)
    para_result = calculate_para_index(flyable_consensus)
    slots = analyze_hourly_slots(flyable_consensus)

    return {
        "site_id": "coordinates",
        "site_name": name,
        "day_index": day_index,
        "days": days,
        "sunrise": sunrise_time,
        "sunset": sunset_time,
        "cached_at": cached_at,
        "consensus": all_consensus,
        "para_index": para_result["para_index"],
        "score": para_result["para_index"],
        "verdict": para_result["verdict"],
        "emoji": para_result["emoji"],
        "explanation": para_result["explanation"],
        # Keep the endpoint total even when today's remaining flyable hours
        # are empty (for example, after sunset).
        "metrics": para_result.get("metrics", {}),
        "slots": slots,
        "slots_summary": format_slots_summary(slots),
        "total_sources": total_sources,
        "coordinates": {"latitude": latitude, "longitude": longitude},
    }


@public_router.get("/weather/coordinates")
async def get_weather_by_coordinates(
    request: Request,
    lat: float = Query(..., ge=-90, le=90),
    lon: float = Query(..., ge=-180, le=180),
    name: str = Query(default="Ville"),
    day_index: int = Query(default=0, ge=0, le=6),
    days: int = Query(default=1, ge=1, le=7),
    force_refresh: bool = Query(default=False),
    db: Session = Depends(get_db),
):
    """Get weather forecast for arbitrary coordinates such as a selected city."""
    _require_force_refresh_auth(force_refresh, request, db)
    return await _build_coordinate_weather_payload(
        lat, lon, name, day_index, days, force_refresh=force_refresh
    )


@public_router.get("/weather/{spot_id}")
async def get_weather(
    spot_id: str,
    request: Request,
    day_index: int = 0,
    days: int = 1,
    force_refresh: bool = Query(default=False),
    db: Session = Depends(get_db),
):
    """
    Get weather forecast for a spot (LIVE from all sources)
    Now returns normalized data + para_index + sunrise/sunset

    Args:
        spot_id: Site ID (e.g., 'site-arguel')
        day_index: 0=today, 1=tomorrow (default: 0)
        days: Number of days to return (default: 1, backward compatible)
    """
    day_index = max(0, min(6, day_index))
    days = max(1, min(7, days))
    _require_force_refresh_auth(force_refresh, request, db)

    site = db.query(Site).filter(Site.id == spot_id).first()
    if not site:
        raise HTTPException(status_code=404, detail="Spot not found")

    # Fetch N days of data in parallel
    tasks = []
    for d in range(days):
        tasks.append(
            get_normalized_forecast(
                site.latitude,
                site.longitude,
                day_index + d,
                site_name=site.name,
                elevation_m=site.elevation_m,
                db=db,
                force_refresh=force_refresh,
            )
        )

    results = await asyncio.gather(*tasks)

    # Combine all days into single response
    all_consensus = []
    total_sources = 0
    sunrise_time = None
    sunset_time = None

    for day_result in results:
        if day_result.get("success"):
            all_consensus.extend(day_result.get("consensus", []))
            total_sources = max(total_sources, day_result.get("total_sources", 0))

            # Extract sunrise/sunset from first day only
            if not sunrise_time and day_result.get("sunrise"):
                sunrise_time = day_result.get("sunrise")
                sunset_time = day_result.get("sunset")
        else:
            # If any day fails, return error
            return {
                "site_id": spot_id,
                "site_name": site.name,
                "error": day_result.get("error", "Failed to fetch weather data"),
                "day_index": day_index,
                "days": days,
            }

    # Enrich each hour with para_index and thermal_strength
    from para_index import calculate_hourly_para_index, get_hourly_verdict, get_thermal_strength

    for hour in all_consensus:
        # Calculate individual para-index for this hour
        hour["para_index"] = calculate_hourly_para_index(hour)
        hour["verdict"] = get_hourly_verdict(hour["para_index"])

        # Calculate thermal strength based on CAPE and Lifted Index
        cape = hour.get("cape")
        li = hour.get("lifted_index")
        hour["thermal_strength"] = get_thermal_strength(cape, li)

    # Filter to flyable hours (sunrise to sunset) before calculating para_index
    flyable_consensus = all_consensus
    if sunrise_time and sunset_time:
        try:
            sunrise_hour = int(sunrise_time.split(":")[0])
            sunset_hour = int(sunset_time.split(":")[0])
            flyable_consensus = [
                h for h in all_consensus if sunrise_hour <= h.get("hour", 0) <= sunset_hour
            ]
        except (ValueError, IndexError):
            pass  # Keep all hours if parsing fails

    # Calculate para_index (using only flyable hours)
    if days == 1:
        flyable_consensus = filter_remaining_hours(flyable_consensus, day_index)
    para_result = calculate_para_index(flyable_consensus)

    # Calculate wind-adjusted score (same logic as best_spot)
    from best_spot import calculate_wind_adjusted_score, degrees_to_cardinal, get_wind_favorability

    midday_hours = [h for h in flyable_consensus if 10 <= h.get("hour", 0) <= 14]
    if midday_hours:
        wind_dirs = [h.get("wind_direction") for h in midday_hours if h.get("wind_direction")]
        mid_wind_dir = wind_dirs[0] if wind_dirs else None
        mid_wind_speed = sum(h.get("wind_speed", 0) for h in midday_hours) / len(midday_hours)
    else:
        mid_wind_dir = None
        mid_wind_speed = None

    wind_dir_str = degrees_to_cardinal(mid_wind_dir) if mid_wind_dir is not None else None
    wind_favorability = get_wind_favorability(wind_dir_str, site.orientation, mid_wind_speed)
    # Analyze hourly slots (also only flyable hours)
    slots = analyze_hourly_slots(flyable_consensus)
    score = calculate_wind_adjusted_score(para_result["para_index"], wind_favorability, slots=slots)
    slots_summary = format_slots_summary(slots)

    # Build sources metadata
    from scrapers.config import get_source_config

    sources_metadata = {}
    for source_name in ["open-meteo", "weatherapi", "meteo-parapente", "meteociel", "meteoblue"]:
        config = get_source_config(source_name)
        if config and config.get("status").value == "active":
            sources_metadata[source_name] = {
                "temporal_resolution": config.get("temporal_resolution", "unknown"),
                "coverage": config.get("coverage", "unknown"),
                "forecast_range": config.get("forecast_range", "unknown"),
                "model": config.get("model", "unknown"),
                "available_fields": config.get("provides", []),
            }

    # Extract cached_at from the first day result
    cached_at = None
    for day_result in results:
        if day_result.get("cached_at"):
            cached_at = day_result["cached_at"]
            break

    return {
        "site_id": spot_id,
        "site_name": site.name,
        "day_index": day_index,
        "days": days,
        "sunrise": sunrise_time,
        "sunset": sunset_time,
        "cached_at": cached_at,
        "sources_metadata": sources_metadata,  # ← New field with source metadata
        "consensus": all_consensus,
        "para_index": para_result["para_index"],
        "score": score,
        "verdict": para_result["verdict"],
        "emoji": para_result["emoji"],
        "explanation": para_result["explanation"],
        # Keep the endpoint total even when today's remaining flyable hours
        # are empty (for example, after sunset).
        "metrics": para_result.get("metrics", {}),
        "slots": slots,
        "slots_summary": slots_summary,
        "total_sources": total_sources,
    }


@public_router.get("/weather/{spot_id}/today")
async def get_weather_today(
    spot_id: str,
    request: Request,
    force_refresh: bool = Query(default=False),
    db: Session = Depends(get_db),
):
    """Get today's weather forecast (day_index=0)"""
    return await get_weather(spot_id, request, day_index=0, force_refresh=force_refresh, db=db)


@public_router.get("/sites/{site_id}/live-wind")
async def get_site_live_wind(site_id: str, db: Session = Depends(get_db)):
    """Get live wind stations from SpotAiR around a site."""
    site = db.query(Site).filter(Site.id == site_id).first()
    if not site:
        raise HTTPException(status_code=404, detail="Site not found")
    if site.latitude is None or site.longitude is None:
        raise HTTPException(status_code=400, detail="Site has no coordinates")

    from app_settings import get_setting_float, get_setting_int
    from cache import generate_cache_key, get_cached, set_cached

    radius_km = get_setting_float("spotair_live_wind_radius_km", db=db, default=10.0)
    cache_ttl = get_setting_int("spotair_live_wind_cache_ttl_seconds", db=db, default=300)

    cache_key = generate_cache_key(
        "spotair_live_wind",
        site_id=site_id,
        radius_km=f"{radius_km:.2f}",
    )
    cached = await get_cached(cache_key)
    if cached is not None:
        return cached

    from spotair_live_wind import fetch_live_wind_stations

    try:
        stations = await fetch_live_wind_stations(
            site_lat=float(site.latitude),
            site_lon=float(site.longitude),
            radius_km=radius_km,
        )
    except Exception as e:
        logger.error(f"Failed to fetch SpotAiR live wind for site {site_id}: {e}", exc_info=True)
        raise HTTPException(status_code=502, detail="Failed to fetch SpotAiR live wind") from e

    result = {
        "site_id": site.id,
        "site_name": site.name,
        "source": "spotair",
        "radius_km": radius_km,
        "stations": stations,
    }
    await set_cached(cache_key, result, cache_ttl)
    return result


@public_router.get("/flight-decision/{site_id}", response_model=FlightDecisionResponse)
async def get_flight_decision(
    site_id: str,
    day_index: int = Query(default=0, ge=0, le=6),
    objective: str | None = Query(default=None),
    db: Session = Depends(get_db),
) -> FlightDecisionResponse:
    """Get the backend-owned flight decision for a selected site."""
    from app_settings import get_setting

    site = db.query(Site).filter(Site.id == site_id).first()
    if not site:
        raise HTTPException(status_code=404, detail="Site not found")
    if site.latitude is None or site.longitude is None:
        raise HTTPException(status_code=400, detail="Site has no coordinates")

    selected_objective = normalize_objective(
        objective
        if objective in {"tranquille", "progression", "thermique"}
        else get_setting("default_flight_objective", db=db, default="tranquille")
    )
    day_result = await get_normalized_forecast(
        site.latitude,
        site.longitude,
        day_index,
        site_name=site.name,
        elevation_m=site.elevation_m,
        db=db,
    )
    if not day_result.get("success"):
        raise HTTPException(
            status_code=502,
            detail=day_result.get("error", f"No forecast data available for {site.name}"),
        )

    associations = (
        db.query(SiteLandingAssociation)
        .filter(SiteLandingAssociation.takeoff_site_id == site_id)
        .order_by(
            SiteLandingAssociation.is_primary.desc(),
            SiteLandingAssociation.distance_km.asc(),
            SiteLandingAssociation.id.asc(),
        )
        .limit(10)
        .all()
    )
    return build_flight_decision(
        site=site,
        weather_payload={
            **day_result,
            "site_id": site.id,
            "site_name": site.name,
            "day_index": day_index,
        },
        objective=selected_objective,
        landing_associations=associations,
    )


@public_router.get("/sites/{site_id}/airspace/azba", response_model=AzbaAirspaceResponse)
async def get_site_azba_airspace(
    site_id: str,
    day_index: int = Query(default=0, ge=0, le=6),
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
    radius_km: float | None = Query(default=None, gt=0, le=100),
    db: Session = Depends(get_db),
) -> AzbaAirspaceResponse:
    """Get official SIA AZBA/RTBA constraints around a selected site."""
    site = db.query(Site).filter(Site.id == site_id).first()
    if not site:
        raise HTTPException(status_code=404, detail="Site not found")
    if site.latitude is None or site.longitude is None:
        raise HTTPException(status_code=400, detail="Site has no coordinates")

    try:
        window_start, window_end = parse_optional_window(start, end, day_index)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return AzbaAirspaceResponse.model_validate(
        await evaluate_site_azba_constraints(
            site_id=site.id,
            site_name=site.name,
            site_lat=float(site.latitude),
            site_lon=float(site.longitude),
            start=window_start,
            end=window_end,
            radius_km=radius_km,
        )
    )


@public_router.get("/weather/{spot_id}/summary")
async def get_weather_summary(
    spot_id: str,
    request: Request,
    day_index: int = 0,
    force_refresh: bool = Query(default=False),
    db: Session = Depends(get_db),
):
    """
    Get lightweight weather summary for a site (optimized for site selector).
    Returns only essential data: para_index, verdict, wind_avg.

    This endpoint is much faster than the full forecast endpoint as it:
    - Returns minimal data (no hourly details, no consensus breakdown)
    - Useful for site selector buttons to show quick status
    """
    _require_force_refresh_auth(force_refresh, request, db)

    # Get the site
    site = db.query(Site).filter(Site.id == spot_id).first()
    if not site:
        raise HTTPException(status_code=404, detail=f"Site not found: {spot_id}")

    # Get forecast data using same pipeline as full endpoint
    day_result = await get_normalized_forecast(
        site.latitude,
        site.longitude,
        day_index,
        site_name=site.name,
        elevation_m=site.elevation_m,
        db=db,
        force_refresh=force_refresh,
    )

    if not day_result.get("success"):
        raise HTTPException(
            status_code=500,
            detail=day_result.get("error", f"No forecast data available for {site.name}"),
        )

    # Get consensus data
    consensus_data = day_result.get("consensus", [])

    # Filter to flyable hours if sunrise/sunset available
    flyable_consensus = consensus_data
    sunrise_time = day_result.get("sunrise")
    sunset_time = day_result.get("sunset")

    if sunrise_time and sunset_time:
        try:
            sunrise_hour = int(sunrise_time.split(":")[0])
            sunset_hour = int(sunset_time.split(":")[0])
            flyable_consensus = [
                h for h in consensus_data if sunrise_hour <= h.get("hour", 0) <= sunset_hour
            ]
        except (ValueError, IndexError):
            pass  # Keep all hours if parsing fails

    # Calculate para_index (using only flyable hours)
    flyable_consensus = filter_remaining_hours(flyable_consensus, day_index)
    para_result = calculate_para_index(flyable_consensus)

    # Calculate average wind speed for the day (simplified metric)
    wind_speeds = [h.get("wind_speed") for h in consensus_data if h.get("wind_speed") is not None]
    wind_avg = round(sum(wind_speeds) / len(wind_speeds), 1) if wind_speeds else 0

    # Return lightweight summary
    return {
        "site_id": spot_id,
        "site_name": site.name,
        "day_index": day_index,
        "para_index": para_result["para_index"],
        "verdict": para_result["verdict"],
        "emoji": para_result["emoji"],
        "wind_avg": wind_avg,
        "cached_at": day_result.get("cached_at"),
    }


@public_router.get("/weather/{spot_id}/daily-summary")
async def get_daily_summary(
    spot_id: str,
    request: Request,
    days: int = 7,
    force_refresh: bool = Query(default=False),
    db: Session = Depends(get_db),
):
    """
    Get multi-day summary WITHOUT hourly details (MUCH FASTER).

    This endpoint is optimized for displaying 7-day forecast cards:
    - Fetches all sources in parallel
    - Returns ONLY daily aggregates (para_index, verdict, temps, wind_avg)
    - Skips hourly consensus calculation → 2-3x faster than full forecast
    - Used by Forecast7Day component for quick card display

    Args:
        spot_id: Site ID (e.g., 'site-arguel')
        days: Number of days to return (default: 7)

    Returns:
        {
            "site_id": "site-arguel",
            "site_name": "Arguel",
            "days": [
                {
                    "day_index": 0,
                    "date": "2026-03-02",
                    "para_index": 75,
                    "verdict": "BON",
                    "emoji": "🟢",
                    "temp_min": 8,
                    "temp_max": 15,
                    "wind_avg": 18.5
                },
                ...
            ]
        }
    """
    try:
        days = max(1, min(7, days))
        _require_force_refresh_auth(force_refresh, request, db)

        # Get the site
        site = db.query(Site).filter(Site.id == spot_id).first()
        if not site:
            raise HTTPException(status_code=404, detail=f"Site not found: {spot_id}")

        # Default wind limits for paragliding (if not set on site)
        # Standard values: 10-30 km/h (2.8-8.3 m/s)
        min_wind_ms = getattr(site, "min_wind_ms", 2.8)  # 10 km/h
        max_wind_ms = getattr(site, "max_wind_ms", 8.3)  # 30 km/h
        optimal_dirs = getattr(site, "optimal_directions", "N,NE,E,SE,S,SW,W,NW")  # All directions

        # Fetch all days in parallel
        # Use ALL 5 sources (including Meteoblue) for full consistency with /weather endpoint
        # This ensures para_index on 7-day cards EXACTLY matches the hourly view
        # Note: Meteoblue adds 5-10s per day, but consistency is worth it

        tasks = []
        for day_idx in range(days):
            tasks.append(
                get_daily_aggregate(
                    site.latitude,
                    site.longitude,
                    day_idx,
                    min_wind_ms,
                    max_wind_ms,
                    optimal_dirs,
                    sources=None,  # Use all 5 sources (default: open-meteo, weatherapi, meteo-parapente, meteociel, meteoblue)
                    site_name=site.name,
                    elevation_m=site.elevation_m,
                    site_orientation=site.orientation,
                    force_refresh=force_refresh,
                )
            )

        results = await asyncio.gather(*tasks, return_exceptions=True)

        # Format response
        summary_days = []
        for idx, day_result in enumerate(results):
            # Skip failed days
            if isinstance(day_result, Exception):
                logger.error(f"Day {idx} failed for {spot_id}: {day_result}", exc_info=day_result)
                continue

            if day_result is None:
                logger.warning(f"Day {idx} returned None for {spot_id} (no data available)")
                continue

            if day_result:
                # Calculate wind-adjusted score
                from best_spot import (
                    calculate_wind_adjusted_score,
                    degrees_to_cardinal,
                    get_wind_favorability,
                )

                wind_dir_str = (
                    degrees_to_cardinal(day_result["wind_direction_avg"])
                    if day_result.get("wind_direction_avg") is not None
                    else None
                )
                wind_fav = get_wind_favorability(
                    wind_dir_str, site.orientation, day_result["wind_avg"]
                )
                day_score = day_result.get("score")
                if day_score is None:
                    day_score = calculate_wind_adjusted_score(
                        day_result["para_index"], wind_fav, slots=day_result.get("slots")
                    )

                summary_days.append(
                    {
                        "day_index": idx,
                        "date": day_result["date"],
                        "para_index": day_result["para_index"],
                        "score": day_score,
                        "verdict": day_result["verdict"],
                        "emoji": day_result["emoji"],
                        "temp_min": day_result["temp_min"],
                        "temp_max": day_result["temp_max"],
                        "wind_avg": day_result["wind_avg"],
                        "precipitation_mm": day_result.get("precip_total"),
                        "cloud_cover_avg": day_result.get("cloud_cover_avg"),
                    }
                )

        if not summary_days:
            raise HTTPException(
                status_code=500, detail=f"Failed to fetch daily summary for {site.name}"
            )

        # Extract cached_at from the first successful day
        cached_at = None
        for day_result in results:
            if not isinstance(day_result, Exception) and day_result and day_result.get("cached_at"):
                cached_at = day_result["cached_at"]
                break

        return {
            "site_id": spot_id,
            "site_name": site.name,
            "cached_at": cached_at,
            "days": summary_days,
        }

    except HTTPException:
        raise  # Re-raise HTTP exceptions as-is
    except Exception as e:
        logger.error(f"Unexpected error in daily_summary for {spot_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}") from e


# Flights endpoints
@router.get("/flights/summaries", response_model=FlightSummariesResponse)
def get_flight_summaries(
    page_size: int = Query(default=25, ge=1, le=100),
    cursor: str | None = Query(default=None, max_length=4096),
    q: str | None = Query(default=None, max_length=200),
    site_id: str | None = None,
    gpx_status: FlightGpxStatus = "all",
    sort_by: FlightSortBy = "flight_date",
    sort_order: SortOrder = "desc",
    db: Session = Depends(get_db),
) -> FlightSummariesResponse:
    try:
        return list_flight_summaries(
            db,
            page_size=page_size,
            cursor=cursor,
            q=q,
            site_id=site_id,
            gpx_status=gpx_status,
            sort_by=sort_by,
            sort_order=sort_order,
        )
    except InvalidFlightSummaryCursor as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/flights")
def get_flights(
    limit: int = 10,
    site_id: str | None = None,
    date_from: str | None = None,  # YYYY-MM-DD
    date_to: str | None = None,
    db: Session = Depends(get_db),
):
    """
    Get flights with optional filters

    Args:
        limit: Maximum number of flights to return
        site_id: Filter by site ID
        date_from: Filter flights from this date (inclusive, format: YYYY-MM-DD)
        date_to: Filter flights until this date (inclusive, format: YYYY-MM-DD)
    """
    query = db.query(Flight).options(joinedload(Flight.site))

    # Apply filters
    if site_id:
        query = query.filter(or_(Flight.site_id == site_id, Flight.landing_site_id == site_id))
    if date_from:
        try:
            from_date = datetime.strptime(date_from, "%Y-%m-%d").date()
            query = query.filter(Flight.flight_date >= from_date)
        except ValueError as e:
            raise HTTPException(
                status_code=400, detail=f"Invalid date_from format: {date_from}. Use YYYY-MM-DD"
            ) from e
    if date_to:
        try:
            to_date = datetime.strptime(date_to, "%Y-%m-%d").date()
            query = query.filter(Flight.flight_date <= to_date)
        except ValueError as e:
            raise HTTPException(
                status_code=400, detail=f"Invalid date_to format: {date_to}. Use YYYY-MM-DD"
            ) from e

    flights = query.order_by(Flight.flight_date.desc()).limit(limit).all()
    previous_pano_paths = {flight.id: flight.pano_video_file_path for flight in flights}
    pano_video_paths(db, flights)

    # Convert to dict (user_id removed - not needed for single-user app)
    flights_data = []
    export_state_changed = any(
        previous_pano_paths[flight.id] != flight.pano_video_file_path for flight in flights
    )
    for flight in flights:
        previous_video_job_id = flight.video_export_job_id
        previous_video_status = flight.video_export_status
        previous_overlay_job_id = flight.gopro_overlay_job_id
        previous_overlay_status = flight.gopro_overlay_status
        video_export = _flight_video_export_state(db, flight)
        gopro_overlay = _flight_gopro_overlay_state(db, flight)
        export_state_changed = export_state_changed or (
            previous_video_job_id != flight.video_export_job_id
            or previous_video_status != flight.video_export_status
            or previous_overlay_job_id != flight.gopro_overlay_job_id
            or previous_overlay_status != flight.gopro_overlay_status
        )
        pano_video = temporary_video_path(db, flight, "pano")
        face_video = temporary_video_path(db, flight, "face")
        pilote_video = temporary_video_path(db, flight, "pilote")
        pano_video_exists = _directory_file_exists(pano_video)
        face_video_exists = _directory_file_exists(face_video)
        pilote_video_exists = _directory_file_exists(pilote_video)
        flight_dict = {
            "id": flight.id,
            "external_provider": flight.external_provider,
            "external_activity_id": flight.external_activity_id,
            "gpx_provider": flight.gpx_provider,
            "site_id": flight.site_id,
            "landing_site_id": flight.landing_site_id,
            "site_name": flight.site.name if flight.site else None,
            "name": flight.name,
            "title": flight.title,
            "description": flight.description,
            "flight_date": flight.flight_date.isoformat() if flight.flight_date else None,
            "departure_time": flight.departure_time.isoformat() if flight.departure_time else None,
            "duration_minutes": effective_flight_duration_minutes(
                flight.video_markers,
                flight.real_duration_minutes,
                flight.duration_minutes,
            ),
            "max_altitude_m": flight.max_altitude_m,
            "max_speed_kmh": flight.max_speed_kmh,
            "distance_km": flight.distance_km,
            "elevation_gain_m": flight.elevation_gain_m,
            "notes": flight.notes,
            "gpx_file_path": flight.gpx_file_path,
            "gpx_metrics_excluded": flight.gpx_metrics_excluded,
            "video_export_job_id": flight.video_export_job_id,
            "video_export_status": video_export["status"],
            "video_export_progress": video_export["progress"],
            "video_file_path": flight.video_file_path,
            "video_file_exists": _flight_video_file_exists(flight),
            "youtube_telemetry_video_file_path": flight.youtube_telemetry_video_file_path,
            "youtube_telemetry_video_file_exists": _flight_youtube_telemetry_video_file_exists(
                flight
            ),
            "pano_video_file_exists": pano_video_exists,
            "pano_video_filename": pano_video.name if pano_video_exists else None,
            "face_video_file_exists": face_video_exists,
            "face_video_filename": face_video.name if face_video_exists else None,
            "pilote_video_file_exists": pilote_video_exists,
            "pilote_video_filename": pilote_video.name if pilote_video_exists else None,
            "gopro_camera_file_exists": _flight_gopro_camera_file_exists(db, flight),
            "gopro_overlay_job_id": flight.gopro_overlay_job_id,
            "gopro_overlay_status": gopro_overlay["status"],
            "gopro_overlay_progress": gopro_overlay["progress"],
            "gopro_overlay_file_path": gopro_overlay["file_path"],
            "gopro_overlay_file_exists": gopro_overlay["file_exists"],
            "gopro_overlay_gpx_offset": flight.gopro_overlay_gpx_offset,
            "gopro_overlays": _flight_gopro_overlay_jobs(flight),
            "external_url": flight.external_url,
            "created_at": to_api_utc(flight.created_at),
            "updated_at": to_api_utc(flight.updated_at),
        }
        flights_data.append(flight_dict)

    if export_state_changed:
        try:
            db.commit()
        except Exception as exc:
            db.rollback()
            logger.warning("Failed to persist reconciled export state in /flights: %s", exc)

    return {"flights": flights_data}


def _apply_flight_analytics_filters(
    query: Any,
    site_id: str | None,
    date_from: str | None,
    date_to: str | None,
) -> Any:
    """Apply the optional Analytics page filters to a flight query."""
    if site_id:
        query = query.filter(Flight.site_id == site_id)
    for value, operator, field_name in (
        (date_from, Flight.flight_date.__ge__, "date_from"),
        (date_to, Flight.flight_date.__le__, "date_to"),
    ):
        if not value:
            continue
        try:
            query = query.filter(operator(datetime.strptime(value, "%Y-%m-%d").date()))
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid {field_name} format. Use YYYY-MM-DD",
            ) from exc
    return query


@router.get("/flights/stats")
def get_flight_stats(
    site_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    db: Session = Depends(get_db),
):
    """Get aggregate flight statistics"""
    query = _apply_flight_analytics_filters(
        db.query(Flight).options(joinedload(Flight.site)), site_id, date_from, date_to
    )

    flights = query.all()

    if not flights:
        return {
            "total_flights": 0,
            "total_hours": 0,
            "total_duration_minutes": 0,
            "total_distance": 0,
            "total_distance_km": 0,
            "total_elevation_gain_m": 0,
            "avg_duration": 0,
            "avg_duration_minutes": 0,
            "avg_distance_km": 0,
            "max_altitude_m": 0,
            "favorite_spot": None,
            "favorite_site": None,
            "last_flight_date": None,
        }

    # Calculate totals
    total_flights = len(flights)
    total_minutes = sum(
        effective_flight_duration_minutes(
            flight.video_markers,
            flight.real_duration_minutes,
            flight.duration_minutes,
        )
        or 0
        for flight in flights
    )
    total_hours = round(total_minutes / 60, 1)
    total_distance = sum(f.distance_km or 0 for f in flights)
    total_elevation_gain = sum(f.elevation_gain_m or 0 for f in flights)

    # Calculate averages
    avg_duration = round(total_minutes / total_flights, 1) if total_flights > 0 else 0
    avg_distance = round(total_distance / total_flights, 1) if total_flights > 0 else 0

    # Find max altitude across all flights
    max_altitude = max((f.max_altitude_m or 0 for f in flights), default=0)

    # Find most common spot
    site_counts: dict[str, int] = {}
    for flight in flights:
        if flight.site and flight.site.name:
            site_counts[flight.site.name] = site_counts.get(flight.site.name, 0) + 1
    favorite_spot = max(site_counts, key=site_counts.get) if site_counts else None

    # Get last flight date
    last_flight = max(flights, key=lambda flight: flight.flight_date)
    last_flight_date = last_flight.flight_date.isoformat() if last_flight else None

    return {
        "total_flights": total_flights,
        "total_hours": total_hours,
        "total_duration_minutes": total_minutes,
        "total_distance": round(total_distance, 1),
        "total_distance_km": round(total_distance, 1),  # Same as total_distance
        "total_elevation_gain_m": total_elevation_gain,
        "avg_duration": avg_duration,
        "avg_duration_minutes": avg_duration,  # Same as avg_duration
        "avg_distance_km": avg_distance,
        "max_altitude_m": max_altitude,
        "favorite_spot": favorite_spot,
        "favorite_site": None,  # TODO: Return full Site object if needed
        "last_flight_date": last_flight_date,
    }


@router.get("/flights/records", response_model=FlightRecordsResponse)
def get_flight_records(
    site_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    db: Session = Depends(get_db),
) -> FlightRecordsResponse:
    """
    Get personal flight records, including maximum horizontal and vertical speeds.

    Returns:
        {
            "longest_duration": { "value": 120, "flight_id": "...", "date": "2025-11-15", "site_name": "Annecy" },
            "highest_altitude": { ... },
            "longest_distance": { ... },
            "max_speed": { ... },
            "max_climb_rate": { ... },
            "max_sink_rate": { ... }
        }
    """
    query = _apply_flight_analytics_filters(
        db.query(Flight).options(joinedload(Flight.site)), site_id, date_from, date_to
    )

    flights = query.all()

    empty_records = {
        "longest_duration": None,
        "highest_altitude": None,
        "longest_distance": None,
        "max_speed": None,
        "max_climb_rate": None,
        "max_sink_rate": None,
        "takeoff_elevation_gain": None,
        "earliest_takeoff": None,
        "latest_takeoff": None,
        "most_used_takeoff": None,
        "most_active_month": None,
    }

    if not flights:
        return FlightRecordsResponse(**empty_records)

    # Filter out None values and find records
    def effective_duration(flight: Flight) -> int | None:
        return effective_flight_duration_minutes(
            flight.video_markers,
            flight.real_duration_minutes,
            flight.duration_minutes,
        )

    flights_with_duration = [f for f in flights if effective_duration(f) is not None]
    flights_with_altitude = [f for f in flights if f.max_altitude_m is not None]
    flights_with_distance = [f for f in flights if f.distance_km is not None]
    flights_with_speed = [
        f
        for f in flights
        if not f.gpx_metrics_excluded and f.max_speed_kmh is not None and f.max_speed_kmh > 0
    ]
    flights_with_climb_rate = [
        flight
        for flight in flights
        if not flight.gpx_metrics_excluded
        and flight.max_climb_rate_ms is not None
        and flight.max_climb_rate_ms > 0
    ]
    flights_with_sink_rate = [
        flight
        for flight in flights
        if not flight.gpx_metrics_excluded
        and flight.max_sink_rate_ms is not None
        and flight.max_sink_rate_ms > 0
    ]
    flights_with_climb_data = [
        flight
        for flight in flights
        if not flight.gpx_metrics_excluded and flight.max_climb_rate_ms is not None
    ]
    flights_with_sink_data = [
        flight
        for flight in flights
        if not flight.gpx_metrics_excluded and flight.max_sink_rate_ms is not None
    ]
    flights_with_takeoff_elevation_gain = [
        f
        for f in flights
        if f.max_altitude_m is not None and f.site is not None and f.site.elevation_m is not None
    ]
    flights_with_departure_time = [f for f in flights if f.departure_time is not None]
    flights_with_site = [f for f in flights if f.site_id is not None and f.site is not None]

    # Find records
    longest = (
        max(flights_with_duration, key=lambda f: effective_duration(f) or 0)
        if flights_with_duration
        else None
    )
    highest = (
        max(flights_with_altitude, key=lambda f: f.max_altitude_m)
        if flights_with_altitude
        else None
    )
    farthest = (
        max(flights_with_distance, key=lambda f: f.distance_km) if flights_with_distance else None
    )
    fastest = max(flights_with_speed, key=lambda f: f.max_speed_kmh) if flights_with_speed else None
    fastest_climb = (
        max(flights_with_climb_rate, key=lambda flight: flight.max_climb_rate_ms)
        if flights_with_climb_rate
        else None
    )
    fastest_sink = (
        max(flights_with_sink_rate, key=lambda flight: flight.max_sink_rate_ms)
        if flights_with_sink_rate
        else None
    )
    greatest_takeoff_gain = (
        max(
            flights_with_takeoff_elevation_gain,
            key=lambda f: f.max_altitude_m - f.site.elevation_m,
        )
        if flights_with_takeoff_elevation_gain
        else None
    )
    earliest_takeoff = (
        min(
            flights_with_departure_time,
            key=lambda f: (
                f.departure_time.hour,
                f.departure_time.minute,
                f.departure_time.second,
                -(f.flight_date.toordinal() if f.flight_date else date.min.toordinal()),
                f.id,
            ),
        )
        if flights_with_departure_time
        else None
    )
    latest_takeoff = (
        max(
            flights_with_departure_time,
            key=lambda f: (
                f.departure_time.hour,
                f.departure_time.minute,
                f.departure_time.second,
                f.flight_date.toordinal() if f.flight_date else date.min.toordinal(),
                f.id,
            ),
        )
        if flights_with_departure_time
        else None
    )

    def format_record(
        flight: Flight | None, value_key: str, valid_flights: list[Flight]
    ) -> dict[str, Any] | None:
        """Helper to format a record entry"""
        if not flight:
            return None
        return {
            "value": getattr(flight, value_key),
            "flight_id": flight.id,
            "flight_name": flight.name or flight.title or "Vol sans titre",
            "flight_date": flight.flight_date.isoformat() if flight.flight_date else None,
            "site_name": flight.site.name if flight.site else None,
            "site_id": flight.site_id,
            "departure_time": flight.departure_time.isoformat() if flight.departure_time else None,
            "partial": len(valid_flights) < len(flights),
        }

    def format_computed_flight_record(
        flight: Flight | None, value: int | float | None, valid_flights: list[Flight]
    ) -> dict[str, Any] | None:
        if not flight:
            return None
        return {
            "value": value,
            "flight_id": flight.id,
            "flight_name": flight.name or flight.title or "Vol sans titre",
            "flight_date": flight.flight_date.isoformat() if flight.flight_date else None,
            "site_name": flight.site.name if flight.site else None,
            "site_id": flight.site_id,
            "departure_time": flight.departure_time.isoformat() if flight.departure_time else None,
            "partial": len(valid_flights) < len(flights),
        }

    def format_time_record(
        flight: Flight | None, valid_flights: list[Flight]
    ) -> dict[str, Any] | None:
        if not flight:
            return None
        minutes_since_midnight = flight.departure_time.hour * 60 + flight.departure_time.minute
        return format_computed_flight_record(flight, minutes_since_midnight, valid_flights)

    def site_recency_key(flight: Flight) -> tuple[int, int, int, int, str]:
        return (
            (flight.flight_date or date.min).toordinal(),
            flight.departure_time.hour if flight.departure_time else -1,
            flight.departure_time.minute if flight.departure_time else -1,
            flight.departure_time.second if flight.departure_time else -1,
            flight.id,
        )

    site_records = []
    for site_id in {f.site_id for f in flights_with_site}:
        site_flights = [f for f in flights_with_site if f.site_id == site_id]
        latest_site_flight = max(site_flights, key=site_recency_key)
        site_records.append(
            (site_flights[0].site, len(site_flights), site_recency_key(latest_site_flight))
        )

    most_used_takeoff = (
        max(site_records, key=lambda item: (item[1], item[2], item[0].id)) if site_records else None
    )

    month_records = []
    for month in {f.flight_date.strftime("%Y-%m") for f in flights if f.flight_date is not None}:
        month_flights = [
            f for f in flights if f.flight_date and f.flight_date.strftime("%Y-%m") == month
        ]
        month_records.append((month, len(month_flights)))

    most_active_month = (
        max(month_records, key=lambda item: (item[1], item[0])) if month_records else None
    )

    return FlightRecordsResponse(
        longest_duration=format_computed_flight_record(
            longest, effective_duration(longest) if longest else None, flights_with_duration
        ),
        highest_altitude=format_record(highest, "max_altitude_m", flights_with_altitude),
        longest_distance=format_record(farthest, "distance_km", flights_with_distance),
        max_speed=format_record(fastest, "max_speed_kmh", flights_with_speed),
        max_climb_rate=format_record(fastest_climb, "max_climb_rate_ms", flights_with_climb_data),
        max_sink_rate=format_record(fastest_sink, "max_sink_rate_ms", flights_with_sink_data),
        takeoff_elevation_gain=format_computed_flight_record(
            greatest_takeoff_gain,
            (
                greatest_takeoff_gain.max_altitude_m - greatest_takeoff_gain.site.elevation_m
                if greatest_takeoff_gain
                else None
            ),
            flights_with_takeoff_elevation_gain,
        ),
        earliest_takeoff=format_time_record(earliest_takeoff, flights_with_departure_time),
        latest_takeoff=format_time_record(latest_takeoff, flights_with_departure_time),
        most_used_takeoff=(
            {
                "value": most_used_takeoff[1],
                "site_id": most_used_takeoff[0].id,
                "site_name": most_used_takeoff[0].name,
                "partial": len(flights_with_site) < len(flights),
            }
            if most_used_takeoff
            else None
        ),
        most_active_month=(
            {
                "value": most_active_month[1],
                "month": most_active_month[0],
                "partial": any(f.flight_date is None for f in flights),
            }
            if most_active_month
            else None
        ),
    )


def _intervals_client() -> "IntervalsClient":
    from intervals_icu import IntervalsClient

    return IntervalsClient(config.INTERVALS_ICU_API_KEY, config.INTERVALS_ICU_BASE_URL)


def _raise_intervals_http_error(exc: Exception) -> None:
    from intervals_icu import (
        IntervalsAuthenticationError,
        IntervalsConfigurationError,
        IntervalsError,
        IntervalsRateLimitError,
    )

    if isinstance(exc, IntervalsConfigurationError):
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if isinstance(exc, IntervalsRateLimitError):
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    if isinstance(exc, IntervalsAuthenticationError):
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if isinstance(exc, IntervalsError):
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    logger.exception("Unexpected Intervals.icu synchronization failure")
    raise HTTPException(status_code=500, detail="Intervals.icu synchronization failed.") from exc


@router.get("/flights/sync-intervals/preview", response_model=IntervalsPreviewResponse)
async def preview_intervals_activities(
    date_from: date = Query(...), date_to: date = Query(...)
) -> IntervalsPreviewResponse:
    if date_from > date_to:
        raise HTTPException(status_code=422, detail="date_from must be on or before date_to")
    request = IntervalsSyncRequest(date_from=date_from, date_to=date_to)
    client = _intervals_client()
    try:
        activities = await client.list_activities(
            request.date_from,
            request.date_to,
            config.INTERVALS_ICU_ACTIVITY_TYPES,
        )
    except Exception as exc:
        _raise_intervals_http_error(exc)
    return IntervalsPreviewResponse(
        activities=[
            {
                "id": activity.id,
                "name": activity.name,
                "start_date_local": activity.start_date,
                "type": activity.activity_type,
                "source": activity.source,
                "file_type": activity.file_type,
            }
            for activity in activities
        ],
        activity_types=sorted({activity.activity_type for activity in activities}),
    )


async def _run_intervals_sync_operation(
    operation_id: str, payload: dict[str, Any], user_id: int
) -> None:
    from external_flight_import import import_external_activities
    from intervals_sync import _acquire_shared_lock, _release_shared_lock, _renew_shared_lock

    db = SessionLocal()
    operation = (
        db.query(BackgroundOperationModel)
        .filter(BackgroundOperationModel.id == operation_id)
        .first()
    )
    if operation is None:
        db.close()
        return
    reporter = OperationReporter(db, operation)
    redis = None
    token = ""
    stop_renewal = asyncio.Event()
    renewal_task = None
    queued_sportstracklive_flight_ids: list[str] = []
    try:
        request = IntervalsSyncRequest.model_validate(payload)
        reporter.start()
        reporter.start_step("fetch_activities")
        redis, token = await _acquire_shared_lock()
        if token == "":
            raise RuntimeError("Another Intervals.icu synchronization is already running")
        lock_lost = asyncio.Event()
        renewal_task = (
            asyncio.create_task(_renew_shared_lock(redis, token, stop_renewal, lock_lost))
            if redis is not None and token
            else None
        )
        client = _intervals_client()
        activities = await client.list_activities(
            request.date_from, request.date_to, config.INTERVALS_ICU_ACTIVITY_TYPES
        )
        if request.activity_ids is not None:
            selected_activity_ids = set(request.activity_ids)
            activities = [
                activity for activity in activities if activity.id in selected_activity_ids
            ]
        existing_activity_ids = {
            row[0]
            for row in db.query(Flight.external_activity_id)
            .filter(
                Flight.external_provider == "intervals_icu",
                Flight.external_activity_id.in_([activity.id for activity in activities]),
            )
            .all()
        }
        reporter.complete_step("fetch_activities", f"{len(activities)} activité(s) trouvée(s)")
        reporter.start_step("import_flights")
        result = await import_external_activities(
            db,
            "intervals_icu",
            client,
            activities,
            should_stop=lock_lost.is_set,
        )
        for activity in activities:
            if activity.id in existing_activity_ids:
                continue
            flight = (
                db.query(Flight)
                .filter(
                    Flight.external_provider == "intervals_icu",
                    Flight.external_activity_id == activity.id,
                )
                .first()
            )
            if flight is not None and flight.gpx_file_path:
                if mark_sportstracklive_upload_queued(db, flight, user_id):
                    queued_sportstracklive_flight_ids.append(flight.id)
        reporter.complete_step("import_flights")
        reporter.start_step("finalize")
        reporter.complete_step("finalize")
        reporter.complete(
            result=ExternalImportResult.model_validate(result).model_dump(mode="json")
        )
    except Exception as exc:
        db.rollback()
        logger.exception("Intervals operation %s failed", operation_id)
        reporter.fail(str(exc))
    finally:
        stop_renewal.set()
        if renewal_task is not None:
            await renewal_task
        await _release_shared_lock(redis, token)
        db.close()
        for flight_id in queued_sportstracklive_flight_ids:
            launch_sportstracklive_upload_worker(flight_id, user_id)


@router.post("/flights/sync-intervals", response_model=BackgroundOperationStart, status_code=202)
async def sync_intervals_activities(
    request: IntervalsSyncRequest,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> BackgroundOperationStart:

    if not config.INTERVALS_ICU_ACTIVITY_TYPES:
        raise HTTPException(
            status_code=409,
            detail=(
                "Configure BACKEND_INTERVALS_ICU_ACTIVITY_TYPES after previewing a Zepp flight "
                "before importing activities."
            ),
        )

    operation = OperationReporter.create(
        db,
        user_id=user.id,
        operation_type="intervals_sync",
        title_key="operations.intervalsSync",
        steps=["fetch_activities", "import_flights", "finalize"],
        can_retry=False,
    ).operation
    background_tasks.add_task(
        _run_intervals_sync_operation,
        operation.id,
        request.model_dump(mode="json"),
        user.id,
    )
    return _operation_start_payload(operation)


@router.get("/flights/{flight_id}")
def get_flight(flight_id: str, db: Session = Depends(get_db)):
    """Get a specific flight with site details including orientation"""
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")

    previous_video_job_id = flight.video_export_job_id
    previous_video_status = flight.video_export_status
    previous_overlay_job_id = flight.gopro_overlay_job_id
    previous_overlay_status = flight.gopro_overlay_status
    previous_pano_path = flight.pano_video_file_path
    pano_video_path(db, flight)
    video_export = _flight_video_export_state(db, flight)
    gopro_overlay = _flight_gopro_overlay_state(db, flight)
    pano_video = temporary_video_path(db, flight, "pano")
    face_video = temporary_video_path(db, flight, "face")
    pilote_video = temporary_video_path(db, flight, "pilote")
    pano_video_exists = _directory_file_exists(pano_video)
    face_video_exists = _directory_file_exists(face_video)
    pilote_video_exists = _directory_file_exists(pilote_video)
    export_state_changed = (
        previous_video_job_id != flight.video_export_job_id
        or previous_video_status != flight.video_export_status
        or previous_overlay_job_id != flight.gopro_overlay_job_id
        or previous_overlay_status != flight.gopro_overlay_status
        or previous_pano_path != flight.pano_video_file_path
    )
    duration_minutes = effective_flight_duration_minutes(
        flight.video_markers,
        flight.real_duration_minutes,
        flight.duration_minutes,
    )

    # Build response with flight data
    flight_dict = {
        "id": flight.id,
        "name": flight.name,
        "title": flight.title,
        "site_id": flight.site_id,
        "landing_site_id": flight.landing_site_id,
        "external_provider": flight.external_provider,
        "external_activity_id": flight.external_activity_id,
        "gpx_provider": flight.gpx_provider,
        "description": flight.description,
        "flight_date": flight.flight_date.isoformat() if flight.flight_date else None,
        "departure_time": flight.departure_time.isoformat() if flight.departure_time else None,
        "duration_minutes": duration_minutes,
        "max_altitude_m": flight.max_altitude_m,
        "max_speed_kmh": flight.max_speed_kmh,
        "distance_km": flight.distance_km,
        "elevation_gain_m": flight.elevation_gain_m,
        "notes": flight.notes,
        "tags": flight.tags,
        "conditions_feedback": flight.conditions_feedback,
        "decision_snapshot": flight.decision_snapshot,
        "gpx_file_path": flight.gpx_file_path,
        "gpx_metrics_excluded": flight.gpx_metrics_excluded,
        "gpx_max_altitude_m": flight.gpx_max_altitude_m,
        "gpx_elevation_gain_m": flight.gpx_elevation_gain_m,
        "external_url": flight.external_url,
        "youtube_urls": flight.youtube_urls,
        "video_markers": flight.video_markers,
        "video_export_job_id": flight.video_export_job_id,
        "video_export_status": video_export["status"],
        "video_export_progress": video_export["progress"],
        "video_file_path": flight.video_file_path,
        "video_file_exists": _flight_video_file_exists(flight),
        "youtube_telemetry_video_file_path": flight.youtube_telemetry_video_file_path,
        "youtube_telemetry_video_file_exists": _flight_youtube_telemetry_video_file_exists(flight),
        "pano_video_file_exists": pano_video_exists,
        "pano_video_filename": pano_video.name if pano_video_exists else None,
        "face_video_file_exists": face_video_exists,
        "face_video_filename": face_video.name if face_video_exists else None,
        "pilote_video_file_exists": pilote_video_exists,
        "pilote_video_filename": pilote_video.name if pilote_video_exists else None,
        "gopro_camera_file_exists": _flight_gopro_camera_file_exists(db, flight),
        "has_osv": _flight_has_osv_files(db, flight),
        "gopro_overlay_job_id": flight.gopro_overlay_job_id,
        "gopro_overlay_status": gopro_overlay["status"],
        "gopro_overlay_progress": gopro_overlay["progress"],
        "gopro_overlay_file_path": gopro_overlay["file_path"],
        "gopro_overlay_file_exists": gopro_overlay["file_exists"],
        "gopro_overlay_gpx_offset": flight.gopro_overlay_gpx_offset,
        "sportstracklive_status": flight.sportstracklive_status,
        "sportstracklive_track_id": flight.sportstracklive_track_id,
        "sportstracklive_error": flight.sportstracklive_error,
        "sportstracklive_uploaded_at": to_api_utc(flight.sportstracklive_uploaded_at),
        "gopro_overlays": _flight_gopro_overlay_jobs(flight),
        "created_at": to_api_utc(flight.created_at),
        "updated_at": to_api_utc(flight.updated_at),
    }

    # Include site details with orientation
    if flight.site_id:
        site = db.query(Site).filter(Site.id == flight.site_id).first()
        if site:
            flight_dict["site"] = {
                "id": site.id,
                "name": site.name,
                "code": site.code,
                "orientation": site.orientation,
                "camera_angle": site.camera_angle,
                "camera_distance": site.camera_distance,
                "camera_close_zoom_percent": site.camera_close_zoom_percent,
                "camera_transition_percent": site.camera_transition_percent,
                "latitude": site.latitude,
                "longitude": site.longitude,
                "elevation_m": site.elevation_m,
                "region": site.region,
                "country": site.country,
            }

    if export_state_changed:
        try:
            db.commit()
        except Exception as exc:
            db.rollback()
            logger.warning(
                "Failed to persist reconciled export state for flight %s: %s",
                flight_id,
                exc,
            )

    return flight_dict


@router.patch("/flights/{flight_id}")
async def update_flight(
    flight_id: str,
    flight_data: FlightUpdate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """
    Update flight details

    Args:
        flight_id: ID of the flight to update
        flight_data: Flight fields to update (all optional)

    Returns:
        Updated flight object

    Raises:
        404: Flight not found
        404: Site not found (if site_id provided and doesn't exist)
        422: Validation error
    """
    # 1. Verify flight exists
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")

    # 2. If site_id is being updated, verify it exists
    if flight_data.site_id is not None:
        site = db.query(Site).filter(Site.id == flight_data.site_id).first()
        if not site:
            raise HTTPException(
                status_code=404, detail=f"Site with ID '{flight_data.site_id}' not found"
            )

    if flight_data.landing_site_id is not None:
        landing_site = db.query(Site).filter(Site.id == flight_data.landing_site_id).first()
        if not landing_site:
            raise HTTPException(
                status_code=404,
                detail=f"Site with ID '{flight_data.landing_site_id}' not found",
            )

    # 3. Update only provided fields (exclude_unset skips None values)
    update_data = flight_data.model_dump(exclude_unset=True)

    gpx_metrics_excluded = update_data.get("gpx_metrics_excluded")
    if (
        gpx_metrics_excluded is not None
        and gpx_metrics_excluded != flight.gpx_metrics_excluded
        and _flight_source_gpx_path(flight)
    ):
        try:
            coordinates = parse_gpx_file(_flight_source_gpx_path(flight))
            stats = calculate_track_stats(coordinates)
            flight.max_climb_rate_ms = stats["max_climb_rate_ms"]
            flight.max_sink_rate_ms = stats["max_sink_rate_ms"]
        except Exception as exc:
            logger.warning(
                "Could not recalculate vertical rates after changing GPX exclusion for %s: %s",
                flight_id,
                exc,
            )

    for field, value in update_data.items():
        setattr(flight, field, value)

    if "landing_site_id" in update_data:
        flight.landing_site_source = "manual" if update_data["landing_site_id"] else "cleared"

    if "video_markers" in update_data:
        flight.real_duration_minutes = calculate_real_flight_duration_minutes(flight.video_markers)

    # 4. updated_at is handled automatically by SQLAlchemy

    try:
        db.commit()
        db.refresh(flight)
        logger.info(f" Updated flight {flight_id}: {list(update_data.keys())}")

        if (
            "gopro_overlay_gpx_offset" in update_data
            and flight.gopro_overlay_gpx_offset is not None
        ):
            try:
                _schedule_enriched_gpx_for_saved_offset(db, flight, background_tasks, user.id)
            except Exception:
                logger.warning(
                    "Unable to schedule enriched GPX for flight %s",
                    flight_id,
                    exc_info=True,
                )

        # Return in the format expected by frontend (ApiResponseSchema)
        response_flight = FlightSchema.model_validate(flight).model_dump(mode="json")
        response_flight["duration_minutes"] = (
            flight.real_duration_minutes
            if flight.real_duration_minutes is not None
            else flight.duration_minutes
        )
        response_flight["has_osv"] = _flight_has_osv_files(db, flight)
        return {
            "data": response_flight,
            "status": "success",
            "message": "Flight updated successfully",
        }
    except Exception as e:
        db.rollback()
        logger.error(f"Failed to update flight {flight_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Update failed: {str(e)}") from e


@router.get("/flights/{flight_id}/gpx-data")
def get_flight_gpx_data(flight_id: str, db: Session = Depends(get_db)):
    """
    Get parsed GPX data for a flight (coordinates + elevation profile)
    Returns JSON with coordinates array for Cesium rendering
    """
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")

    gpx_path = _flight_source_gpx_path(flight)
    if gpx_path is None:
        raise HTTPException(status_code=404, detail="No GPX file available for this flight")

    if not gpx_path.exists():
        raise HTTPException(status_code=404, detail="GPX file not found on disk")

    # Parse GPX file
    try:
        coordinates = parse_gpx_file(gpx_path)
        stats = calculate_track_stats(coordinates)

        return {
            "data": {
                "coordinates": coordinates,
                "max_altitude_m": stats["max_altitude_m"],
                "min_altitude_m": stats["min_altitude_m"],
                "altitude_range_m": stats["altitude_range_m"],
                "takeoff_altitude_m": stats["takeoff_altitude_m"],
                "landing_altitude_m": stats["landing_altitude_m"],
                "elevation_gain_m": stats["elevation_gain_m"],
                "elevation_loss_m": stats["elevation_loss_m"],
                "total_distance_km": stats["distance_km"],
                "max_distance_from_takeoff_km": stats["max_distance_from_takeoff_km"],
                "flight_duration_seconds": stats["flight_duration_seconds"],
                "average_speed_kmh": stats["average_speed_kmh"],
                "max_speed_kmh": stats["max_speed_kmh"],
                "max_climb_rate_ms": (
                    None if flight.gpx_metrics_excluded else stats["max_climb_rate_ms"]
                ),
                "max_sink_rate_ms": (
                    None if flight.gpx_metrics_excluded else stats["max_sink_rate_ms"]
                ),
            }
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to parse GPX file: {str(e)}") from e


@router.get(
    "/flights/{flight_id}/telemetry",
    response_model=FlightTelemetryResponse,
)
def get_flight_telemetry(flight_id: str, db: Session = Depends(get_db)) -> FlightTelemetryResponse:
    """Return normalized GPX/OSV telemetry for the interactive video overlay."""
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")
    source_path = _flight_source_gpx_path(flight)
    input_dir: Path | None = None
    if source_path is None or not source_path.is_file():
        try:
            input_dir = _gopro_overlay_flight_directory(db, flight, create=False)
        except HTTPException as exc:
            detail = (
                "No GPX file available for this flight"
                if not flight.gpx_file_path
                else "GPX file not found on disk"
            )
            raise HTTPException(status_code=404, detail=detail) from exc
        source_path = first_matching_file(input_dir, "Zepp*.gpx")
        if source_path is None:
            detail = (
                "No GPX file available for this flight"
                if not flight.gpx_file_path
                else "GPX file not found on disk"
            )
            raise HTTPException(status_code=404, detail=detail)

    telemetry_path = source_path
    osv_paths: list[Path] = []
    enrichment_status = "ready"
    try:
        if input_dir is None:
            input_dir = _gopro_overlay_flight_directory(db, flight, create=False)
        osv_paths = _matching_files_by_mtime(input_dir, "*.osv")
        if osv_paths:
            # OSV merging can take several minutes for a long source recording.
            # The overlay preview endpoint prepares this cache asynchronously;
            # telemetry must remain responsive while that work is in progress.
            cached_path = enriched_gpx_path(input_dir)
            enrichment_status = _enriched_gpx_status(input_dir, source_path)
            if enrichment_status == "ready":
                telemetry_path = cached_path
            else:
                telemetry_path = source_path
    except HTTPException:
        # OSV discovery uses the flight directory and does not require camera.mp4.
        pass
    except (OSError, ValueError) as exc:
        logger.warning("Unable to enrich telemetry for %s: %s", flight_id, exc)

    enrichment_progress = (
        _read_enriched_gpx_progress(input_dir, enrichment_status)
        if osv_paths and input_dir is not None
        else None
    )

    # The remaining work is file parsing only. Do not keep the request's DB
    # connection checked out while reading the GPX/OSV cache.
    db.close()
    metadata_time = gpx_metadata_timestamp(source_path)

    try:
        file_type = telemetry_path.name.rsplit(".", 1)[-1]
        if telemetry_path.suffix.lower() == ".gz":
            file_type = telemetry_path.name.rsplit(".", 2)[-2] + ".gz"
        normalized, points = normalize_track(telemetry_path.read_bytes(), file_type)
        del normalized
        if osv_paths and enrichment_status == "ready":
            source_start = first_gpx_timestamp(source_path)
            if source_start is not None:
                source_start_ms = int(source_start.timestamp() * 1000)
                points = [point for point in points if point.get("timestamp", 0) >= source_start_ms]
        enriched_points = (
            [] if enrichment_status != "ready" and osv_paths else enrich_telemetry_points(points)
        )
    except (OSError, ValueError) as exc:
        raise HTTPException(
            status_code=500, detail=f"Failed to parse flight telemetry: {exc}"
        ) from exc

    timestamps = [point["timestamp"] for point in enriched_points if point.get("timestamp", 0) > 0]
    payload_points = [dict(point) for point in enriched_points]
    start_timestamp = min(timestamps) if timestamps else None
    end_timestamp = max(timestamps) if timestamps else None
    start_time = (
        datetime.fromtimestamp(start_timestamp / 1000, tz=timezone.utc)
        if start_timestamp is not None
        else None
    )
    end_time = (
        datetime.fromtimestamp(end_timestamp / 1000, tz=timezone.utc)
        if end_timestamp is not None
        else None
    )
    duration_seconds = (
        (end_timestamp - start_timestamp) / 1000
        if start_timestamp is not None and end_timestamp is not None
        else 0.0
    )

    return FlightTelemetryResponse(
        points=payload_points,
        source="gpx+osv" if osv_paths else "gpx",
        has_osv=bool(osv_paths),
        enrichment_status=enrichment_status,
        enrichment_progress=enrichment_progress,
        enrichment_error=(
            "Unable to generate enriched GPX" if enrichment_status == "failed" else None
        ),
        metadata_time=metadata_time,
        start_time=start_time,
        end_time=end_time,
        duration_seconds=duration_seconds,
    )


def _telemetry_layout_response(
    layout: TelemetryLayout | None,
    *,
    flight_id: str | None,
    default_xml: str,
    is_override: bool = False,
) -> dict[str, Any]:
    return {
        "id": layout.id if layout else None,
        "scope": "flight" if flight_id else "default",
        "flight_id": flight_id,
        "xml_content": layout.xml_content if layout else default_xml,
        "format_version": layout.format_version if layout else 1,
        "is_override": is_override,
    }


@router.get("/telemetry-layouts/default", response_model=TelemetryLayoutResponse)
def get_default_telemetry_layout(
    user: User = Depends(get_current_user), db: Session = Depends(get_db)
) -> dict[str, Any]:
    layout = (
        db.query(TelemetryLayout)
        .filter(TelemetryLayout.user_id == user.id, TelemetryLayout.flight_id.is_(None))
        .first()
    )
    return _telemetry_layout_response(
        layout, flight_id=None, default_xml=DEFAULT_TELEMETRY_LAYOUT_XML
    )


@router.put("/telemetry-layouts/default", response_model=TelemetryLayoutResponse)
def update_default_telemetry_layout(
    payload: TelemetryLayoutUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        xml_content = validate_telemetry_layout_xml(payload.xml_content)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    layout = (
        db.query(TelemetryLayout)
        .filter(TelemetryLayout.user_id == user.id, TelemetryLayout.flight_id.is_(None))
        .first()
    )
    if layout is None:
        layout = TelemetryLayout(id=str(uuid.uuid4()), user_id=user.id, xml_content=xml_content)
        db.add(layout)
    else:
        layout.xml_content = xml_content
    db.commit()
    db.refresh(layout)
    return _telemetry_layout_response(
        layout, flight_id=None, default_xml=DEFAULT_TELEMETRY_LAYOUT_XML
    )


@router.get("/flights/{flight_id}/telemetry-layout", response_model=TelemetryLayoutResponse)
def get_flight_telemetry_layout(
    flight_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    if db.get(Flight, flight_id) is None:
        raise HTTPException(status_code=404, detail="Flight not found")
    layout = (
        db.query(TelemetryLayout)
        .filter(TelemetryLayout.user_id == user.id, TelemetryLayout.flight_id == flight_id)
        .first()
    )
    is_override = layout is not None
    if layout is None:
        layout = (
            db.query(TelemetryLayout)
            .filter(TelemetryLayout.user_id == user.id, TelemetryLayout.flight_id.is_(None))
            .first()
        )
    return _telemetry_layout_response(
        layout,
        flight_id=flight_id,
        default_xml=DEFAULT_TELEMETRY_LAYOUT_XML,
        is_override=is_override,
    )


@public_router.get("/export-viewer/jobs/{job_id}/youtube-pip")
def get_export_viewer_youtube_pip(job_id: str, request: Request, db: Session = Depends(get_db)):
    """Serve the downloaded PiP video to its scoped headless export page."""
    payload = _require_job_token(request, purpose="video_export", job_id=job_id)
    flight_id = payload.get("flight_id")
    if not isinstance(flight_id, str):
        raise HTTPException(status_code=401, detail="Invalid job token")
    export_job = db.get(VideoExportJob, job_id)
    if export_job is None or export_job.flight_id != flight_id or not export_job.pip_exports:
        raise HTTPException(status_code=404, detail="PiP video not found")
    from youtube_overlay_export import YoutubeExportError, new_work_dir

    try:
        pip_exports = json.loads(export_job.pip_exports)
    except (TypeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=404, detail="PiP video not found") from exc
    slot_id = request.query_params.get("slot_id")
    slot_index = next(
        (
            index
            for index, pip_export in enumerate(pip_exports)
            if isinstance(pip_export, dict) and pip_export.get("slot_id") == slot_id
        ),
        None,
    )
    if slot_index is None:
        raise HTTPException(status_code=404, detail="PiP video not found")
    try:
        work_dir = new_work_dir(job_id, flight_id)
    except YoutubeExportError as exc:
        raise HTTPException(status_code=404, detail="PiP video not found") from exc
    pip_directory = work_dir / "youtube-pip" / f"pip-{slot_index}"
    candidates = [path for path in pip_directory.glob("source.*") if path.is_file()]
    if not candidates:
        raise HTTPException(status_code=404, detail="PiP video is not ready")
    return FileResponse(path=candidates[0])


@router.put("/flights/{flight_id}/telemetry-layout", response_model=TelemetryLayoutResponse)
def update_flight_telemetry_layout(
    flight_id: str,
    payload: TelemetryLayoutUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    if db.get(Flight, flight_id) is None:
        raise HTTPException(status_code=404, detail="Flight not found")
    try:
        xml_content = validate_telemetry_layout_xml(payload.xml_content)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    layout = (
        db.query(TelemetryLayout)
        .filter(TelemetryLayout.user_id == user.id, TelemetryLayout.flight_id == flight_id)
        .first()
    )
    if layout is None:
        layout = TelemetryLayout(
            id=str(uuid.uuid4()), user_id=user.id, flight_id=flight_id, xml_content=xml_content
        )
        db.add(layout)
    else:
        layout.xml_content = xml_content
    db.commit()
    db.refresh(layout)
    return _telemetry_layout_response(
        layout, flight_id=flight_id, default_xml=DEFAULT_TELEMETRY_LAYOUT_XML
    )


@router.delete("/flights/{flight_id}/telemetry-layout", status_code=204)
def delete_flight_telemetry_layout(
    flight_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    layout = (
        db.query(TelemetryLayout)
        .filter(TelemetryLayout.user_id == user.id, TelemetryLayout.flight_id == flight_id)
        .first()
    )
    if layout is not None:
        db.delete(layout)
        db.commit()
    return Response(status_code=204)


@router.get("/flights/{flight_id}/gpx-data/debug")
def get_flight_gpx_data_debug(flight_id: str, db: Session = Depends(get_db)):
    """
    DEBUG endpoint to verify GPX parsing is working correctly
    Returns first 5 coordinates with full details
    """
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")

    gpx_path = _flight_source_gpx_path(flight)
    if gpx_path is None:
        raise HTTPException(status_code=404, detail="No GPX file available for this flight")

    if not gpx_path.exists():
        raise HTTPException(status_code=404, detail="GPX file not found on disk")

    try:
        coordinates = parse_gpx_file(gpx_path)

        return {
            "total_coordinates": len(coordinates),
            "first_5": coordinates[:5] if len(coordinates) >= 5 else coordinates,
            "all_timestamps_zero": all(c["timestamp"] == 0 for c in coordinates),
            "file_path": str(gpx_path),
            "file_exists": gpx_path.exists(),
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to parse GPX file: {str(e)}") from e


@router.get("/flights/{flight_id}/gpx")
def download_flight_gpx(flight_id: str, db: Session = Depends(get_db)):
    """Download GPX file for a flight"""
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")

    gpx_path = _flight_source_gpx_path(flight)
    if gpx_path is None:
        raise HTTPException(status_code=404, detail="No GPX file available for this flight")

    if not gpx_path.exists():
        raise HTTPException(status_code=404, detail="GPX file not found on disk")

    filename = (
        f"{flight.title.replace(' ', '_') if flight.title else 'flight'}_{flight.flight_date}.gpx"
    )
    return FileResponse(path=gpx_path, media_type="application/gpx+xml", filename=filename)


@router.post("/flights/{flight_id}/sportstracklive-upload")
def upload_flight_to_sportstracklive(
    flight_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if flight is None:
        raise HTTPException(status_code=404, detail="Flight not found")
    if flight.sportstracklive_status == "uploaded":
        raise HTTPException(status_code=409, detail="Ce vol est déjà envoyé à SportsTrackLive.")
    return send_flight_to_sportstracklive(db, flight, user.id)


@router.get("/flights/{flight_id}/video")
def download_flight_video(flight_id: str, db: Session = Depends(get_db)) -> FileResponse:
    """Download generated video for a flight."""
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")

    video_path = _resolve_flight_file_path(flight.video_file_path)
    if not video_path:
        raise HTTPException(status_code=404, detail="No video file available for this flight")
    if not video_path.exists():
        raise HTTPException(status_code=404, detail="Video file not found on disk")

    return FileResponse(path=video_path, media_type="video/mp4", filename=video_path.name)


def _video_thumbnail_response(video_path: Path) -> FileResponse:
    try:
        thumbnail_path = get_video_thumbnail(video_path)
    except VideoThumbnailError as exc:
        logger.warning("Unable to generate thumbnail for %s: %s", video_path, exc)
        raise HTTPException(status_code=422, detail="Unable to generate video thumbnail") from exc
    return FileResponse(
        path=thumbnail_path,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-cache"},
    )


@router.get("/flights/{flight_id}/video/thumbnail")
def get_flight_video_thumbnail(flight_id: str, db: Session = Depends(get_db)) -> FileResponse:
    """Return a thumbnail for the generated flight video."""
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")

    video_path = _resolve_flight_file_path(flight.video_file_path)
    if not video_path or not video_path.is_file():
        raise HTTPException(status_code=404, detail="No video file available for this flight")
    return _video_thumbnail_response(video_path)


@router.get("/flights/{flight_id}/pano/thumbnail")
def get_flight_pano_thumbnail(flight_id: str, db: Session = Depends(get_db)) -> FileResponse:
    """Return a thumbnail for the flight Pano video."""
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")

    pano_path = temporary_video_path(db, flight, "pano")
    if not pano_path.is_file():
        raise HTTPException(status_code=404, detail="No Pano video available for this flight")
    return _video_thumbnail_response(pano_path)


@router.get("/flights/{flight_id}/pano")
def stream_flight_pano(flight_id: str, db: Session = Depends(get_db)) -> FileResponse:
    """Stream the flight Pano video in the browser."""
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")
    pano_path = temporary_video_path(db, flight, "pano")
    if not pano_path.is_file():
        raise HTTPException(status_code=404, detail="No Pano video available for this flight")
    return FileResponse(
        path=pano_path,
        media_type="video/mp4",
        filename=pano_path.name,
        content_disposition_type="inline",
    )


@router.delete(
    "/flights/{flight_id}/temporary-media/{source_type}",
    status_code=204,
)
def delete_flight_temporary_media(
    flight_id: str,
    source_type: Literal["video", "camera", "pano", "face", "pilote", "youtube_telemetry"],
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    flight = db.get(Flight, flight_id)
    if flight is None:
        raise HTTPException(status_code=404, detail="Flight not found")

    active_upload_query = db.query(YoutubeUploadJob).filter(
        YoutubeUploadJob.flight_id == flight.id,
        YoutubeUploadJob.source_type == source_type,
        YoutubeUploadJob.status.in_(("preparing", "queued", "uploading")),
    )
    telemetry_path = None
    if source_type == "youtube_telemetry":
        telemetry_path = youtube_telemetry_video_path(db, flight)
        active_upload_query = active_upload_query.filter(
            YoutubeUploadJob.source_path.in_({str(telemetry_path), str(telemetry_path.resolve())})
        )
    if active_upload_query.first() is not None:
        raise HTTPException(status_code=409, detail="A YouTube upload is in progress")

    if source_type == "camera":
        media_path = _flight_gopro_camera_path(db, flight)
    elif source_type == "video":
        source_path = _resolve_flight_file_path(flight.video_file_path)
        if source_path is None or source_path.is_symlink() or not source_path.is_file():
            raise HTTPException(status_code=404, detail="Video not found")
        resolved_source_path = source_path.resolve()
        storage_root = flight_storage_root().resolve()
        if storage_root not in resolved_source_path.parents:
            raise HTTPException(
                status_code=409,
                detail="Video is outside flight storage",
            )
        media_path = resolved_source_path
    elif source_type == "youtube_telemetry":
        source_path = _resolve_flight_file_path(str(youtube_telemetry_video_path(db, flight)))
        if source_path is None or source_path.is_symlink() or not source_path.is_file():
            raise HTTPException(status_code=404, detail="Telemetry video not found")
        resolved_source_path = source_path.resolve()
        storage_root = flight_storage_root().resolve()
        if storage_root not in resolved_source_path.parents:
            raise HTTPException(status_code=409, detail="Video is outside flight storage")
        media_path = resolved_source_path
    else:
        source_path = _resolve_flight_file_path(str(temporary_video_path(db, flight, source_type)))
        if source_path is None or source_path.is_symlink() or not source_path.is_file():
            raise HTTPException(status_code=404, detail=f"{source_type.title()} video not found")
        resolved_source_path = source_path.resolve()
        storage_root = flight_storage_root().resolve()
        if storage_root not in resolved_source_path.parents:
            raise HTTPException(
                status_code=409,
                detail=f"{source_type.title()} video is outside flight storage",
            )
        media_path = resolved_source_path

    try:
        media_path.unlink()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Temporary video not found") from exc
    except OSError as exc:
        logger.exception(
            "Unable to delete temporary %s video for flight %s", source_type, flight.id
        )
        raise HTTPException(status_code=500, detail="Unable to delete temporary video") from exc

    if source_type == "video":
        flight.video_file_path = None
        db.commit()
    elif source_type == "pano":
        flight.pano_video_file_path = None
        db.commit()
    elif source_type == "youtube_telemetry":
        flight.youtube_telemetry_video_file_path = None
        db.commit()
    return Response(status_code=204)


@router.get("/flights/{flight_id}/temporary-media/{source_type}/thumbnail")
def get_flight_temporary_media_thumbnail(
    flight_id: str,
    source_type: Literal["face", "pilote", "youtube_telemetry"],
    db: Session = Depends(get_db),
) -> FileResponse:
    flight = db.get(Flight, flight_id)
    if flight is None:
        raise HTTPException(status_code=404, detail="Flight not found")
    media_path = (
        youtube_telemetry_video_path(db, flight)
        if source_type == "youtube_telemetry"
        else temporary_video_path(db, flight, source_type)
    )
    if not _directory_file_exists(media_path):
        raise HTTPException(status_code=404, detail=f"{source_type.title()} video not found")
    return _video_thumbnail_response(media_path)


@router.get("/flights/{flight_id}/temporary-media/{source_type}")
def stream_flight_temporary_media(
    flight_id: str,
    source_type: Literal["face", "pilote", "youtube_telemetry"],
    db: Session = Depends(get_db),
) -> FileResponse:
    flight = db.get(Flight, flight_id)
    if flight is None:
        raise HTTPException(status_code=404, detail="Flight not found")
    media_path = (
        youtube_telemetry_video_path(db, flight)
        if source_type == "youtube_telemetry"
        else temporary_video_path(db, flight, source_type)
    )
    if not _directory_file_exists(media_path):
        raise HTTPException(status_code=404, detail=f"{source_type.title()} video not found")
    return FileResponse(
        path=media_path,
        media_type="video/mp4",
        filename=media_path.name,
        content_disposition_type="inline",
    )


def _highlight_job_payload(job: HighlightVideoJob) -> HighlightVideoJobResponse:
    try:
        raw_selection = json.loads(job.selection_json) if job.selection_json else []
        if not isinstance(raw_selection, list):
            raise ValueError("selection must be a list")
        selection = [HighlightVideoClipResponse.model_validate(item) for item in raw_selection]
    except (json.JSONDecodeError, TypeError, ValueError):
        selection = []
    return HighlightVideoJobResponse(
        job_id=job.id,
        flight_id=job.flight_id,
        status=job.status,
        progress=job.progress,
        message=job.message,
        log_tail=[job.message] if job.message else [],
        error=job.error,
        render_method=job.render_method,
        output_format=job.output_format,
        overlay_offset_seconds=float(job.overlay_offset_seconds or 0.0),
        selection=selection,
        created_at=job.created_at,
        updated_at=job.updated_at,
        completed_at=job.completed_at,
    )


@router.get(
    "/flights/{flight_id}/highlight-videos",
    response_model=list[HighlightVideoJobResponse],
)
def list_flight_highlight_videos(
    flight_id: str, db: Session = Depends(get_db)
) -> list[HighlightVideoJobResponse]:
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")
    return [
        _highlight_job_payload(job)
        for job in reversed(
            db.query(HighlightVideoJob)
            .filter(HighlightVideoJob.flight_id == flight_id)
            .order_by(HighlightVideoJob.created_at)
            .all()
        )
    ]


@router.get("/flights/{flight_id}/highlight-videos/{job_id}/download")
def download_flight_highlight_video(
    flight_id: str, job_id: str, db: Session = Depends(get_db)
) -> FileResponse:
    job = (
        db.query(HighlightVideoJob)
        .filter(HighlightVideoJob.id == job_id, HighlightVideoJob.flight_id == flight_id)
        .first()
    )
    if not job:
        raise HTTPException(status_code=404, detail="Highlight video job not found")
    if job.status != "completed" or not job.output_path:
        raise HTTPException(status_code=409, detail="Highlight video is not ready")
    output_path = Path(job.output_path)
    if not output_path.is_file():
        raise HTTPException(status_code=404, detail="Highlight video file not found")
    return FileResponse(
        path=output_path,
        media_type="video/mp4",
        filename=output_path.name,
        content_disposition_type="inline",
    )


@router.delete(
    "/flights/{flight_id}/highlight-videos/{job_id}/cancel",
    response_model=HighlightVideoJobResponse,
)
def cancel_flight_highlight_video(
    flight_id: str, job_id: str, db: Session = Depends(get_db)
) -> HighlightVideoJobResponse:
    job = (
        db.query(HighlightVideoJob)
        .filter(HighlightVideoJob.id == job_id, HighlightVideoJob.flight_id == flight_id)
        .first()
    )
    if not job:
        raise HTTPException(status_code=404, detail="Highlight video job not found")
    if job.status not in {HIGHLIGHT_STATUS_QUEUED, "running"}:
        raise HTTPException(status_code=409, detail="Highlight video cannot be cancelled")
    job.status = "cancelled"
    job.message = "Rendu des meilleurs moments annulé"
    job.completed_at = datetime.now(UTC).replace(tzinfo=None)
    db.commit()
    db.refresh(job)
    return _highlight_job_payload(job)


@router.delete(
    "/flights/{flight_id}/highlight-videos/{job_id}",
    response_model=HighlightVideoDeleteResponse,
)
def delete_flight_highlight_video(
    flight_id: str, job_id: str, db: Session = Depends(get_db)
) -> HighlightVideoDeleteResponse:
    """Delete a terminal best-moments job and its generated files."""
    job = (
        db.query(HighlightVideoJob)
        .filter(HighlightVideoJob.id == job_id, HighlightVideoJob.flight_id == flight_id)
        .first()
    )
    if not job:
        raise HTTPException(status_code=404, detail="Highlight video job not found")
    if job.status in {HIGHLIGHT_STATUS_QUEUED, "running"}:
        raise HTTPException(
            status_code=409, detail="Highlight video cannot be deleted while active"
        )

    output_dir = (
        Path(job.output_path).parent
        if job.output_path
        else Path(job.source_video_path).parent / "highlights" / job.id
    )
    deleted_files = cleanup_highlight_job_files(output_dir, job_id=job.id)
    # Preserve deletion of legacy rows whose final video predates the
    # per-job highlights directory layout.
    if deleted_files == 0 and job.output_path:
        legacy_output_path = Path(job.output_path)
        if legacy_output_path.is_file():
            legacy_output_path.unlink()
            deleted_files = 1
            try:
                legacy_output_path.parent.rmdir()
            except OSError:
                pass

    db.delete(job)
    db.commit()
    return HighlightVideoDeleteResponse(job_id=job_id, deleted=True, files_deleted=deleted_files)


@router.get("/flights/{flight_id}/highlight-videos/{job_id}/thumbnail")
def get_flight_highlight_video_thumbnail(
    flight_id: str, job_id: str, db: Session = Depends(get_db)
) -> FileResponse:
    """Return a thumbnail for a completed best-moments video."""
    job = (
        db.query(HighlightVideoJob)
        .filter(HighlightVideoJob.id == job_id, HighlightVideoJob.flight_id == flight_id)
        .first()
    )
    if not job:
        raise HTTPException(status_code=404, detail="Highlight video job not found")
    if job.status != "completed" or not job.output_path:
        raise HTTPException(status_code=404, detail="Highlight video is not ready")
    output_path = Path(job.output_path)
    if not output_path.is_file():
        raise HTTPException(status_code=404, detail="Highlight video file not found")
    return _video_thumbnail_response(output_path)


@router.post(
    "/flights/{flight_id}/highlight-videos",
    response_model=HighlightVideoJobResponse,
    status_code=202,
)
def create_flight_highlight_video(
    flight_id: str,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HighlightVideoJobResponse:
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")
    overlay_offset = _require_gopro_overlay_offset(flight)

    pano_path = pano_video_path(db, flight)
    if not pano_path.is_file():
        raise HTTPException(status_code=409, detail="Panorama video is not available")

    active = (
        db.query(HighlightVideoJob)
        .filter(
            HighlightVideoJob.flight_id == flight_id,
            HighlightVideoJob.status.in_([HIGHLIGHT_STATUS_QUEUED, "running"]),
        )
        .order_by(HighlightVideoJob.created_at.desc())
        .first()
    )
    if active:
        return _highlight_job_payload(active)

    overlay_layer = _require_ready_gopro_overlay_layer(flight)
    # Highlights must consume the reusable transparent layer generated by the
    # dedicated overlay-layer endpoint.  The legacy flight overlay path may
    # point to a composited GoPro video and is not suitable for this step.
    overlay_path = _resolve_flight_file_path(overlay_layer.output_path)
    if overlay_path is None or not overlay_path.is_file():
        raise HTTPException(
            status_code=409,
            detail="The synchronized overlay layer output is not available",
        )
    job = HighlightVideoJob(
        id=create_highlight_job_id(),
        flight_id=flight_id,
        status=HIGHLIGHT_STATUS_QUEUED,
        progress=0,
        message="En attente du rendu",
        source_video_path=str(pano_path),
        overlay_video_path=str(overlay_path),
        output_format="original",
        overlay_offset_seconds=overlay_offset,
    )
    db.add(job)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        active = (
            db.query(HighlightVideoJob)
            .filter(
                HighlightVideoJob.flight_id == flight_id,
                HighlightVideoJob.status.in_([HIGHLIGHT_STATUS_QUEUED, "running"]),
            )
            .order_by(HighlightVideoJob.created_at.desc())
            .first()
        )
        if active:
            return _highlight_job_payload(active)
        raise
    db.refresh(job)

    from job_queue import is_rq_enabled

    if is_rq_enabled():
        enqueue_highlight_video_job(job.id)
    else:
        background_tasks.add_task(process_highlight_video_job, job.id)
    operation = _ensure_job_operation(
        db,
        user_id=user.id,
        source_kind="highlight_video",
        source_id=job.id,
        operation_type="highlight_video",
        title_key="operations.highlightVideo",
        steps=["prepare", "select", "render", "finalize"],
        can_cancel=True,
        can_retry=True,
    )
    return _highlight_job_payload(job).model_copy(update={"operation_id": operation.id})


@router.get("/flights/{flight_id}/gopro-overlay")
def download_flight_gopro_overlay(flight_id: str, db: Session = Depends(get_db)) -> FileResponse:
    """Download generated GoPro overlay video for a flight."""
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")

    overlay_path = _flight_gopro_overlay_path(db, flight)
    if not overlay_path:
        raise HTTPException(status_code=404, detail="No GoPro overlay available for this flight")

    return FileResponse(
        path=overlay_path,
        media_type="video/mp4",
        filename=overlay_path.name,
        content_disposition_type="inline",
    )


@router.get("/flights/{flight_id}/gopro-overlay/thumbnail")
def get_flight_gopro_overlay_thumbnail(
    flight_id: str, db: Session = Depends(get_db)
) -> FileResponse:
    """Return a thumbnail for the current GoPro overlay video."""
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")

    overlay_path_value = _flight_gopro_overlay_file_path(db, flight)
    overlay_path = Path(overlay_path_value) if overlay_path_value else None
    if not overlay_path or not overlay_path.is_file():
        raise HTTPException(status_code=404, detail="No GoPro overlay available for this flight")
    return _video_thumbnail_response(overlay_path)


@router.post("/flights")
def create_flight(flight_data: FlightCreate, db: Session = Depends(get_db)):
    """Create a flight from manually entered information."""
    site = None
    if flight_data.site_id:
        site = db.query(Site).filter(Site.id == flight_data.site_id).first()
        if not site:
            raise HTTPException(status_code=404, detail="Site not found")

    entered_name = (flight_data.name or flight_data.title or "").strip()
    if entered_name:
        flight_name = entered_name
    elif site:
        flight_name = f"{site.name} {flight_data.flight_date.strftime('%d-%m')}"
    else:
        flight_name = f"Vol du {flight_data.flight_date.strftime('%d/%m/%Y')}"

    if flight_data.departure_time:
        flight_name = (
            entered_name
            or f"{site.name if site else 'Vol'} "
            f"{flight_data.flight_date.strftime('%d-%m')} "
            f"{flight_data.departure_time.strftime('%Hh%M')}"
        )

    flight = Flight(
        id=str(uuid.uuid4()),
        site_id=flight_data.site_id,
        name=flight_name,
        title=(flight_data.title or "").strip() or flight_name,
        description=flight_data.description,
        flight_date=flight_data.flight_date,
        departure_time=flight_data.departure_time,
        duration_minutes=flight_data.duration_minutes,
        max_altitude_m=flight_data.max_altitude_m,
        max_speed_kmh=flight_data.max_speed_kmh,
        distance_km=flight_data.distance_km,
        elevation_gain_m=flight_data.elevation_gain_m,
        notes=flight_data.notes,
        tags=flight_data.tags,
        conditions_feedback=flight_data.conditions_feedback,
        decision_snapshot=flight_data.decision_snapshot,
    )
    try:
        db.add(flight)
        db.commit()
        db.refresh(flight)
    except Exception as exc:
        db.rollback()
        logger.error("Failed to create manual flight: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to create flight") from exc

    return {
        "id": flight.id,
        "external_provider": flight.external_provider,
        "external_activity_id": flight.external_activity_id,
        "gpx_provider": flight.gpx_provider,
        "site_id": flight.site_id,
        "site_name": site.name if site else None,
        "name": flight.name,
        "title": flight.title,
        "description": flight.description,
        "flight_date": flight.flight_date.isoformat(),
        "departure_time": flight.departure_time.isoformat() if flight.departure_time else None,
        "duration_minutes": flight.duration_minutes,
        "max_altitude_m": flight.max_altitude_m,
        "max_speed_kmh": flight.max_speed_kmh,
        "distance_km": flight.distance_km,
        "elevation_gain_m": flight.elevation_gain_m,
        "notes": flight.notes,
        "tags": flight.tags,
        "conditions_feedback": flight.conditions_feedback,
        "decision_snapshot": flight.decision_snapshot,
        "gpx_file_path": None,
        "external_url": None,
        "video_export_job_id": None,
        "video_export_status": None,
        "video_export_progress": None,
        "video_file_path": None,
        "video_file_exists": False,
        "youtube_telemetry_video_file_path": None,
        "youtube_telemetry_video_file_exists": False,
        "pano_video_file_exists": False,
        "face_video_file_exists": False,
        "pilote_video_file_exists": False,
        "gopro_camera_file_exists": False,
        "gopro_overlay_job_id": None,
        "gopro_overlay_status": None,
        "gopro_overlay_progress": None,
        "gopro_overlay_file_path": None,
        "gopro_overlay_file_exists": False,
        "created_at": to_api_utc(flight.created_at),
        "updated_at": to_api_utc(flight.updated_at),
    }


@router.post("/flights/{flight_id}/upload-gpx")
async def upload_gpx_to_flight(
    background_tasks: BackgroundTasks,
    flight_id: str,
    gpx_file: UploadFile = File(...),
    gpx_provider: str | None = Form(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Upload un fichier GPX pour un vol existant
    Sauvegarde le fichier pour visualisation Cesium (ne modifie PAS les stats)
    """
    # 1. Vérifier que le vol existe
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")

    if gpx_provider is not None:
        gpx_provider = gpx_provider.strip().lower()
        if gpx_provider != "zepp":
            raise HTTPException(status_code=422, detail="Unsupported GPX provider")

    try:
        # 2. Lire contenu GPX
        gpx_content = await gpx_file.read()
        gpx_str = gpx_content.decode("utf-8")

        file_name = "external.gpx" if flight.external_provider else "watch.gpx"
        file_path = write_flight_text_file(db, flight, file_name, gpx_str)

        # Keep the upload successful even if historical/statistical data is malformed.
        flight.gpx_file_path = str(file_path)
        flight.gpx_source_file_path = str(file_path)
        if gpx_provider is not None:
            flight.gpx_provider = gpx_provider
        # A replacement GPX is a new track; allow it to be sent again.
        flight.sportstracklive_status = None
        flight.sportstracklive_track_id = None
        flight.sportstracklive_error = None
        flight.sportstracklive_upload_started_at = None
        flight.sportstracklive_uploaded_at = None
        flight.max_climb_rate_ms = None
        flight.max_sink_rate_ms = None
        flight.updated_at = datetime.now(UTC).replace(tzinfo=None)
        try:
            _, points = normalize_track(gpx_content, "gpx")
            stats = calculate_track_stats(points)
            if points:
                from external_flight_import import update_inferred_landing_site

                update_inferred_landing_site(db, flight, points[-1])
            flight.duration_minutes = stats["duration_minutes"]
            flight.max_altitude_m = stats["max_altitude_m"]
            flight.max_speed_kmh = stats["max_speed_kmh"]
            flight.distance_km = stats["distance_km"]
            flight.elevation_gain_m = stats["elevation_gain_m"]
            flight.gpx_max_altitude_m = stats["max_altitude_m"]
            flight.gpx_elevation_gain_m = stats["elevation_gain_m"]
            flight.max_climb_rate_ms = stats["max_climb_rate_ms"]
            flight.max_sink_rate_ms = stats["max_sink_rate_ms"]
            departure_time = stats["departure_time"]
            if departure_time is not None:
                if departure_time.tzinfo is None:
                    departure_time = departure_time.replace(tzinfo=UTC)
                flight.departure_time = departure_time.astimezone(ZoneInfo("Europe/Paris")).replace(
                    tzinfo=None
                )
            else:
                flight.departure_time = None
        except Exception as exc:
            logger.warning(
                "Could not calculate GPX stats for uploaded track on %s: %s", flight_id, exc
            )

        db.commit()
        db.refresh(flight)

        try:
            camera_path = _flight_gopro_camera_path(db, flight)
            enriched_gpx_path(camera_path.parent).unlink(missing_ok=True)
            enriched_gpx_path(camera_path.parent).with_suffix(".json").unlink(missing_ok=True)
            _enriched_gpx_error_path(camera_path.parent).unlink(missing_ok=True)
        except (HTTPException, OSError):
            # A GPX replacement remains valid even when no camera cache exists.
            pass

        queue_sportstracklive_upload(db, flight, user.id, background_tasks)

        logger.info("Added GPX file to flight %s", flight_id)

        # 5. Trigger automatic video export
        try:
            from video_export_manual import trigger_auto_export

            frontend_url = resolve_frontend_url()
            with job_admission("auto_video_export"):
                trigger_auto_export(flight_id, db, frontend_url)
        except Exception as e:
            logger.warning(f"Failed to trigger auto video export: {e}")

        return {
            "success": True,
            "flight_id": flight.id,
            "gpx_file_path": flight.gpx_file_path,
            "message": "GPX file added successfully.",
        }

    except Exception as e:
        logger.error(f"Failed to upload GPX to flight {flight_id}: {e}", exc_info=True)
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Upload failed: {str(e)}") from e


@router.post("/flights/create-from-gpx")
async def create_flight_from_gpx(
    background_tasks: BackgroundTasks,
    gpx_file: UploadFile = File(...),
    site_id: str | None = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Créer un nouveau vol depuis un fichier GPX ou IGC

    Args:
        gpx_file: Fichier GPX ou IGC à uploader
        site_id: ID du site (optionnel, peut être détecté automatiquement)

    Returns:
        {
            "success": true,
            "flight_id": "...",
            "flight": {...}
        }
    """
    try:
        # 1. Lire le fichier
        file_content = await gpx_file.read()
        file_str = file_content.decode("utf-8")

        # 2. Détecter le type de fichier et parser
        filename = gpx_file.filename or ""
        file_extension = filename.lower().split(".")[-1] if "." in filename else ""

        # Détection automatique du format
        is_igc = file_extension == "igc" or file_str.strip().startswith(("A", "H"))

        if is_igc:
            print(f"🔍 DEBUG Detected IGC file: {filename}")
            coordinates = parse_igc_file_from_string(file_str)
            file_type = "igc"
        else:
            print(f"🔍 DEBUG Detected GPX file: {filename}")
            coordinates = parse_gpx_file_from_string(file_str)
            file_type = "gpx"

        if not coordinates:
            raise HTTPException(
                status_code=400, detail=f"Invalid {file_type.upper()} file: no trackpoints found"
            )

        # 3. Calculer les statistiques
        stats = calculate_gpx_stats(coordinates)
        vertical_stats = calculate_track_stats(coordinates)

        # 4. Déterminer le site si pas fourni
        if not site_id and coordinates:
            # Essayer de matcher le site par coordonnées GPS du premier point
            first_coord = coordinates[0]
            from external_flight_import import match_site

            site_id = match_site(db, first_coord)

        from external_flight_import import match_landing_site, update_inferred_landing_site

        landing_site_id = match_landing_site(db, coordinates[-1])

        # 5. Créer le vol
        flight_id = str(uuid.uuid4())

        # Extraire la date et heure depuis le GPX (premier trackpoint)
        flight_date = date.today()  # Default
        departure_time = None
        flight_name = format_automatic_flight_name(flight_date)

        if stats.get("first_trackpoint") and stats["first_trackpoint"].get("time"):
            # Le timestamp du GPX est en UTC, on le convertit en heure locale française
            departure_datetime_utc = stats["first_trackpoint"]["time"]
            if isinstance(departure_datetime_utc, datetime):
                # Convertir UTC -> Europe/Paris (UTC+1 ou UTC+2 selon DST)
                paris_tz = ZoneInfo("Europe/Paris")
                if departure_datetime_utc.tzinfo is None:
                    # Si le datetime est naive (sans timezone), on suppose UTC
                    departure_datetime_utc = departure_datetime_utc.replace(tzinfo=ZoneInfo("UTC"))

                departure_time = departure_datetime_utc.astimezone(paris_tz)
                flight_date = departure_time.date()

                flight_name = format_automatic_flight_name(flight_date, departure_time)

                print(
                    f"🔍 DEBUG Date/Time - UTC: {departure_datetime_utc}, Local: {departure_time}, Name: {flight_name}"
                )

        # Include the track content in the generated name so that repeat
        # uploads reuse the flight without merging distinct tracks at the
        # same date and time.
        track_identity = hashlib.sha256(file_content).hexdigest()[:16]
        flight_name = f"{flight_name} [{track_identity}]"
        existing_flight = (
            db.query(Flight)
            .filter(
                Flight.site_id == site_id,
                Flight.name.endswith(f"[{track_identity}]"),
            )
            .first()
        )
        if existing_flight:
            if update_inferred_landing_site(db, existing_flight, coordinates[-1]):
                db.commit()
            return {
                "success": True,
                "flight_id": existing_flight.id,
                "flight": {
                    "id": existing_flight.id,
                    "name": existing_flight.name,
                    "title": existing_flight.title,
                    "flight_date": existing_flight.flight_date.isoformat(),
                    "departure_time": (
                        existing_flight.departure_time.isoformat()
                        if existing_flight.departure_time
                        else None
                    ),
                    "duration_minutes": existing_flight.duration_minutes,
                    "max_altitude_m": existing_flight.max_altitude_m,
                    "distance_km": existing_flight.distance_km,
                    "elevation_gain_m": existing_flight.elevation_gain_m,
                    "max_speed_kmh": existing_flight.max_speed_kmh,
                    "site_id": existing_flight.site_id,
                    "landing_site_id": existing_flight.landing_site_id,
                    "gpx_file_path": existing_flight.gpx_file_path,
                },
            }

        flight = Flight(
            id=flight_id,
            site_id=site_id,
            landing_site_id=landing_site_id,
            landing_site_source="auto",
            name=flight_name,
            title=flight_name,
            flight_date=flight_date,
            departure_time=departure_time,
            duration_minutes=(
                int(stats.get("flight_duration_seconds", 0) / 60)
                if stats.get("flight_duration_seconds")
                else None
            ),
            max_altitude_m=stats.get("max_altitude_m"),
            distance_km=stats.get("total_distance_km"),
            elevation_gain_m=stats.get("elevation_gain_m"),
            max_speed_kmh=stats.get("max_speed_kmh", 0),
            max_climb_rate_ms=vertical_stats["max_climb_rate_ms"],
            max_sink_rate_ms=vertical_stats["max_sink_rate_ms"],
            created_at=datetime.now(UTC).replace(tzinfo=None),
            updated_at=datetime.now(UTC).replace(tzinfo=None),
        )

        db.add(flight)
        db.flush()

        # 6. Sauvegarder le fichier dans le dossier du vol.
        file_name = f"watch.{file_type}"
        file_path = write_flight_text_file(db, flight, file_name, file_str)
        flight.gpx_file_path = str(file_path)
        flight.gpx_source_file_path = str(file_path)

        # 7. Enregistrer en base
        db.commit()
        db.refresh(flight)

        queue_sportstracklive_upload(db, flight, user.id, background_tasks)

        logger.info(
            f" Created new flight from {file_type.upper()}: {flight.name} (ID: {flight_id})"
        )

        # 8. Trigger automatic video export
        try:
            from video_export_manual import trigger_auto_export

            frontend_url = resolve_frontend_url()
            with job_admission("auto_video_export"):
                trigger_auto_export(flight_id, db, frontend_url)
        except Exception as e:
            logger.warning(f"Failed to trigger auto video export: {e}")

        # 9. Retourner le vol créé
        return {
            "success": True,
            "flight_id": flight.id,
            "flight": {
                "id": flight.id,
                "name": flight.name,
                "title": flight.title,
                "flight_date": flight.flight_date.isoformat(),
                "departure_time": (
                    flight.departure_time.isoformat() if flight.departure_time else None
                ),
                "duration_minutes": flight.duration_minutes,
                "max_altitude_m": flight.max_altitude_m,
                "distance_km": flight.distance_km,
                "elevation_gain_m": flight.elevation_gain_m,
                "max_speed_kmh": flight.max_speed_kmh,
                "site_id": flight.site_id,
                "landing_site_id": flight.landing_site_id,
                "gpx_file_path": flight.gpx_file_path,
            },
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to create flight from GPX: {e}", exc_info=True)
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to create flight: {str(e)}") from e


@router.delete("/flights/{flight_id}")
async def delete_flight(flight_id: str, db: Session = Depends(get_db)):
    """
    Supprimer un vol

    Args:
        flight_id: ID du vol à supprimer

    Returns:
        {"success": true, "message": "Flight deleted"}
    """
    # 1. Vérifier que le vol existe
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")

    try:
        # 2. Supprimer le fichier GPX si présent
        for gpx_file_path in {flight.gpx_file_path, flight.gpx_source_file_path} - {None, ""}:
            gpx_path = _resolve_flight_file_path(gpx_file_path)
            if gpx_path is None:
                continue
            if gpx_path.exists():
                gpx_path.unlink()
                logger.info("Deleted GPX file: %s", gpx_file_path)

        # 3. Supprimer le vol de la base
        flight_title = flight.title
        db.delete(flight)
        db.commit()

        logger.info(f" Deleted flight: {flight_title} (ID: {flight_id})")

        return {"success": True, "message": f"Flight '{flight_title}' deleted successfully"}

    except Exception as e:
        logger.error(f"Failed to delete flight {flight_id}: {e}", exc_info=True)
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Delete failed: {str(e)}") from e


# Alerts endpoints
@router.get("/alerts")
def get_alerts(spot_id: str | None = None, active: bool = False, db: Session = Depends(get_db)):
    """
    Get alerts (weather warnings, wind alerts, etc.)
    For now, returns calculated alerts based on current weather conditions
    """
    alerts = []

    # If spot_id specified, check that spot's conditions
    if spot_id:
        site = db.query(Site).filter(Site.id == spot_id).first()
        if site:
            # Check recent forecasts for this site
            recent_forecast = (
                db.query(WeatherForecast)
                .filter(
                    WeatherForecast.site_id == spot_id,
                    WeatherForecast.forecast_date >= date.today(),
                )
                .first()
            )

            if recent_forecast:
                # Generate alert based on conditions
                if recent_forecast.para_index and recent_forecast.para_index < 30:
                    alerts.append(
                        {
                            "id": str(uuid.uuid4()),
                            "type": "weather",
                            "severity": "warning",
                            "title": "Poor Flying Conditions",
                            "message": f"{site.name}: Para-Index {recent_forecast.para_index}/100 - {recent_forecast.verdict}",
                            "spot_id": spot_id,
                            "created_at": datetime.now(UTC).replace(tzinfo=None).isoformat(),
                            "expires_at": (
                                datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=6)
                            ).isoformat(),
                        }
                    )

                if recent_forecast.wind_max_kmh and recent_forecast.wind_max_kmh > 30:
                    alerts.append(
                        {
                            "id": str(uuid.uuid4()),
                            "type": "wind",
                            "severity": "danger",
                            "title": "Strong Wind Warning",
                            "message": f"{site.name}: Wind gusts up to {recent_forecast.wind_max_kmh} km/h expected",
                            "spot_id": spot_id,
                            "created_at": datetime.now(UTC).replace(tzinfo=None).isoformat(),
                            "expires_at": (
                                datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=6)
                            ).isoformat(),
                        }
                    )

    return alerts


@router.post("/alerts")
def create_alert(alert_data: dict, db: Session = Depends(get_db)):
    """Create a custom alert (future: user-defined alerts)"""
    # For now, just return acknowledgment
    # In production, would store in Alert model
    return {"id": str(uuid.uuid4()), "status": "created", "message": "Alert created successfully"}


# Health check
@public_router.get("/health")
def health_check():
    return {"status": "ok", "message": "Dashboard API healthy"}


@public_router.get("/version")
def version_info():
    return get_version_payload()


def serialize_sse_event(event_name: str, payload: dict[str, Any]) -> str:
    return f"event: {event_name}\ndata: {json.dumps(payload)}\n\n"


@public_router.get("/version/stream")
async def version_stream(request: Request) -> StreamingResponse:
    async def event_stream():
        yield "retry: 5000\n\n"
        yield serialize_sse_event("version", get_version_payload())

        while True:
            try:
                await asyncio.wait_for(request.is_disconnected(), timeout=25)
                break
            except TimeoutError:
                heartbeat = {"timestamp": datetime.now(timezone.utc).isoformat()}
                yield serialize_sse_event("ping", heartbeat)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ============================================================================
# HELPER FUNCTIONS
# ============================================================================


def parse_igc_file_from_string(igc_content: str) -> list[dict]:
    """
    Parse IGC content from string and extract coordinates with timestamps
    Returns list of {lat, lon, elevation, timestamp}

    IGC Format (B-records):
    B1708554657050N00551183EA000000035044
    B = record type
    170855 = time (HHMMSS UTC)
    4657050N = latitude (DDMMmmmN/S)
    00551183E = longitude (DDDMMmmmE/W)
    A = validity (A=3D fix, V=2D fix)
    00000 = pressure altitude (meters)
    00035 = GPS altitude (meters)
    044 = optional extensions

    HFDTE = Date header: HFDTEDATE:DDMMYY,FF
    """
    coordinates = []
    flight_date = None

    # Parse header to get date
    for line in igc_content.split("\n"):
        line = line.strip()

        # Parse date from HFDTE record
        if line.startswith("HFDTE") or line.startswith("HFDTEDATE"):
            # Format: HFDTEDATE:140825,03 or HFDTE140825
            date_part = line.split(":")[-1] if ":" in line else line[5:]
            date_str = date_part.split(",")[0]  # Remove flight number if present

            if len(date_str) >= 6:
                day = int(date_str[0:2])
                month = int(date_str[2:4])
                year = int(date_str[4:6])
                # IGC uses 2-digit year, assume 20XX for years < 50, else 19XX
                year = 2000 + year if year < 50 else 1900 + year
                flight_date = date(year, month, day)
                print(f"🔍 DEBUG IGC - Found date: {flight_date}")

        # Parse B-records (GPS fixes)
        elif line.startswith("B") and len(line) >= 35:
            try:
                # Time: HHMMSS
                time_str = line[1:7]
                hours = int(time_str[0:2])
                minutes = int(time_str[2:4])
                seconds = int(time_str[4:6])

                # Latitude: DDMMmmmN/S
                lat_deg = int(line[7:9])
                lat_min = int(line[9:11])
                lat_min_dec = int(line[11:14])
                lat_hem = line[14]
                latitude = lat_deg + (lat_min + lat_min_dec / 1000.0) / 60.0
                if lat_hem == "S":
                    latitude = -latitude

                # Longitude: DDDMMmmmE/W
                lon_deg = int(line[15:18])
                lon_min = int(line[18:20])
                lon_min_dec = int(line[20:23])
                lon_hem = line[23]
                longitude = lon_deg + (lon_min + lon_min_dec / 1000.0) / 60.0
                if lon_hem == "W":
                    longitude = -longitude

                # Validity (A=3D, V=2D) - position 24
                # validity = line[24]

                # Altitude: pressure altitude (25-29) and GPS altitude (30-34)
                # Use GPS altitude as primary
                gps_alt = int(line[30:35])

                # Create timestamp from date + time
                if flight_date:
                    flight_datetime = datetime(
                        flight_date.year,
                        flight_date.month,
                        flight_date.day,
                        hours,
                        minutes,
                        seconds,
                        tzinfo=ZoneInfo("UTC"),
                    )
                    timestamp = int(flight_datetime.timestamp() * 1000)
                else:
                    timestamp = 0

                coordinates.append(
                    {
                        "lat": latitude,
                        "lon": longitude,
                        "elevation": gps_alt,
                        "timestamp": timestamp,
                    }
                )

            except (ValueError, IndexError) as e:
                # Skip malformed B-records
                print(f"⚠️ DEBUG IGC - Skipping malformed B-record: {e}")
                continue

    print(f"🔍 DEBUG Parse IGC - Found {len(coordinates)} trackpoints")
    if coordinates:
        print(
            f"🔍 DEBUG First coord - lat:{coordinates[0]['lat']:.6f}, lon:{coordinates[0]['lon']:.6f}, ele:{coordinates[0]['elevation']}m"
        )

    return coordinates


def parse_gpx_file_from_string(gpx_content: str) -> list[dict]:
    """
    Parse GPX content from string and extract coordinates with timestamps
    Returns list of {lat, lon, elevation, timestamp}
    """
    root = ET.fromstring(gpx_content)

    # Handle GPX namespace
    ns = {"gpx": "http://www.topografix.com/GPX/1/1"}

    coordinates = []

    # Find all track points - try with namespace first, then without
    trkpts = root.findall(".//gpx:trkpt", ns)
    if not trkpts:
        trkpts = root.findall(".//trkpt")
        ns = {}  # No namespace

    print(f"🔍 DEBUG Parse GPX - Found {len(trkpts)} trackpoints")

    for trkpt in trkpts:
        lat = float(trkpt.get("lat", 0))
        lon = float(trkpt.get("lon", 0))

        # Get elevation - try with namespace first, then without
        ele_elem = trkpt.find("gpx:ele", ns) if ns else None
        if ele_elem is None:
            ele_elem = trkpt.find("ele")
        elevation = float(ele_elem.text) if ele_elem is not None and ele_elem.text else 0

        # Get timestamp - try with namespace first, then without
        time_elem = trkpt.find("gpx:time", ns) if ns else None
        if time_elem is None:
            time_elem = trkpt.find("time")

        if time_elem is not None and time_elem.text:
            try:
                dt = datetime.fromisoformat(time_elem.text.replace("Z", "+00:00"))
                timestamp = int(dt.timestamp() * 1000)  # milliseconds
            except Exception as e:
                print(f"⚠️ DEBUG Parse time failed: {e}")
                timestamp = 0
        else:
            timestamp = 0

        heart_rate_elem = next(
            (
                element
                for element in trkpt.iter()
                if element is not trkpt and element.tag.rsplit("}", 1)[-1] == "hr" and element.text
            ),
            None,
        )
        heart_rate = None
        if heart_rate_elem is not None and heart_rate_elem.text:
            try:
                heart_rate = int(float(heart_rate_elem.text))
            except Exception as e:
                print(f"⚠️ DEBUG Parse heart rate failed: {e}")

        coordinate = {"lat": lat, "lon": lon, "elevation": elevation, "timestamp": timestamp}
        if heart_rate is not None:
            coordinate["heart_rate"] = heart_rate
        for speed_name in ("speed", "enhancedSpeed"):
            for speed_elem in trkpt.iter():
                if speed_elem is trkpt or speed_elem.tag.rsplit("}", 1)[-1] != speed_name:
                    continue
                try:
                    speed_mps = float(speed_elem.text or "")
                except ValueError:
                    continue
                speed_kmh = speed_mps * 3.6
                if math.isfinite(speed_kmh) and 0 <= speed_kmh < 150:
                    coordinate["speed_kmh"] = speed_kmh
                    break
            if "speed_kmh" in coordinate:
                break
        coordinates.append(coordinate)

    if coordinates:
        print(
            f"🔍 DEBUG GPX Parse - ele:{coordinates[0]['elevation']}m, ts:{coordinates[0]['timestamp']}"
        )
        all_zero = all(c["timestamp"] == 0 for c in coordinates)
        print(f"🔍 DEBUG GPX Parse - All timestamps zero: {all_zero}")

    return coordinates


def parse_gpx_file(gpx_path: Path) -> list[dict]:
    """
    Parse GPX or IGC file and extract coordinates with timestamps
    Returns list of {lat, lon, elevation, timestamp}

    Automatically detects file format based on extension and content
    """
    # Read file content
    with open(gpx_path, encoding="utf-8", errors="ignore") as f:
        content = f.read()

    # Detect IGC format by extension or content
    is_igc = gpx_path.suffix.lower() == ".igc" or content.strip().startswith(
        ("A", "H")
    )  # IGC files start with A or H records

    if is_igc:
        # Parse as IGC file
        print(f"🔍 DEBUG - Detected IGC file: {gpx_path.name}")
        return parse_igc_file_from_string(content)
    else:
        # Parse as GPX file (XML)
        print(f"🔍 DEBUG - Detected GPX file: {gpx_path.name}")
        return parse_gpx_file_from_string(content)


def _restore_missing_heart_rates(coordinates: list[dict], source_coordinates: list[dict]) -> None:
    """Keep source GPX heart rates when OSV enrichment omits them."""
    heart_rates_by_timestamp = {
        point["timestamp"]: point["heart_rate"]
        for point in source_coordinates
        if point.get("timestamp") and point.get("heart_rate") is not None
    }
    for point in coordinates:
        if point.get("heart_rate") is None:
            heart_rate = heart_rates_by_timestamp.get(point.get("timestamp"))
            if heart_rate is not None:
                point["heart_rate"] = heart_rate


def calculate_max_speed(coordinates: list[dict]) -> float:
    """
    Calculate maximum speed in km/h from GPX coordinates

    Args:
        coordinates: List of dicts with keys: lat, lon, timestamp

    Returns:
        Maximum speed in km/h
    """
    explicit_speeds = [
        point["speed_kmh"]
        for point in coordinates
        if isinstance(point.get("speed_kmh"), (int, float))
        and math.isfinite(point["speed_kmh"])
        and 0 <= point["speed_kmh"] < 150
    ]
    max_speed = max(explicit_speeds, default=0.0)

    for i in range(1, len(coordinates)):
        previous = coordinates[i - 1]
        current = coordinates[i]
        if any(
            isinstance(point.get("speed_kmh"), (int, float))
            and math.isfinite(point["speed_kmh"])
            and 0 <= point["speed_kmh"] < 150
            for point in (previous, current)
        ):
            continue
        # Skip if no valid timestamps
        if current["timestamp"] == 0 or previous["timestamp"] == 0:
            continue

        # Calculate distance in km
        distance_km = haversine_distance(
            previous["lat"],
            previous["lon"],
            current["lat"],
            current["lon"],
        )

        # Calculate time in hours
        time_ms = current["timestamp"] - previous["timestamp"]
        time_hours = time_ms / (1000 * 3600)

        # Calculate speed (avoid division by zero)
        if time_hours > 0:
            speed_kmh = distance_km / time_hours
            # Filter out unrealistic speeds (>150 km/h for paragliding)
            if speed_kmh < 150:
                max_speed = max(max_speed, speed_kmh)

    return round(max_speed, 2)


def calculate_gpx_stats(coordinates: list[dict]) -> dict:
    """
    Calculate statistics from GPX coordinates
    """
    if not coordinates:
        return {
            "max_altitude_m": 0,
            "min_altitude_m": 0,
            "elevation_gain_m": 0,
            "elevation_loss_m": 0,
            "total_distance_km": 0,
            "flight_duration_seconds": 0,
            "max_speed_kmh": 0,
            "first_trackpoint": None,
            "last_trackpoint": None,
        }

    elevations = [c["elevation"] for c in coordinates]
    max_alt = max(elevations)
    min_alt = min(elevations)

    # Debug logging for altitude
    print(f"🔍 DEBUG Altitude - Points: {len(coordinates)}, Min: {min_alt}m, Max: {max_alt}m")
    print(f"🔍 DEBUG First point elevation: {coordinates[0]['elevation']}m")
    print(f"🔍 DEBUG Last point elevation: {coordinates[-1]['elevation']}m")

    # Calculate elevation gain/loss
    elevation_gain = 0
    elevation_loss = 0
    for i in range(1, len(coordinates)):
        diff = coordinates[i]["elevation"] - coordinates[i - 1]["elevation"]
        if diff > 0:
            elevation_gain += diff
        else:
            elevation_loss += abs(diff)

    # Calculate total distance using Haversine formula
    total_distance = 0
    for i in range(1, len(coordinates)):
        dist = haversine_distance(
            coordinates[i - 1]["lat"],
            coordinates[i - 1]["lon"],
            coordinates[i]["lat"],
            coordinates[i]["lon"],
        )
        total_distance += dist

    # Calculate duration
    if coordinates[0]["timestamp"] > 0 and coordinates[-1]["timestamp"] > 0:
        duration_ms = coordinates[-1]["timestamp"] - coordinates[0]["timestamp"]
        duration_seconds = duration_ms / 1000
    else:
        # Estimate: assume 30 km/h average speed
        duration_seconds = (total_distance / 30) * 3600 if total_distance > 0 else 0

    # Calculate max speed
    max_speed = calculate_max_speed(coordinates)

    # Extract first and last trackpoints with datetime objects
    first_trackpoint = None
    last_trackpoint = None

    if coordinates[0]["timestamp"] > 0:
        first_trackpoint = {
            "time": datetime.fromtimestamp(coordinates[0]["timestamp"] / 1000),
            "lat": coordinates[0]["lat"],
            "lon": coordinates[0]["lon"],
            "elevation": coordinates[0]["elevation"],
        }

    if coordinates[-1]["timestamp"] > 0:
        last_trackpoint = {
            "time": datetime.fromtimestamp(coordinates[-1]["timestamp"] / 1000),
            "lat": coordinates[-1]["lat"],
            "lon": coordinates[-1]["lon"],
            "elevation": coordinates[-1]["elevation"],
        }

    print(
        f"🔍 DEBUG First trackpoint time: {first_trackpoint['time'] if first_trackpoint else 'None'}"
    )
    print(
        f"🔍 DEBUG Last trackpoint time: {last_trackpoint['time'] if last_trackpoint else 'None'}"
    )

    return {
        "max_altitude_m": round(max_alt),
        "min_altitude_m": round(min_alt),
        "elevation_gain_m": round(elevation_gain),
        "elevation_loss_m": round(elevation_loss),
        "total_distance_km": round(total_distance, 2),
        "flight_duration_seconds": round(duration_seconds),
        "max_speed_kmh": max_speed,
        "first_trackpoint": first_trackpoint,
        "last_trackpoint": last_trackpoint,
    }


def haversine_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """
    Calculate distance between two coordinates in kilometers
    Using Haversine formula
    """
    R = 6371  # Earth radius in kilometers

    lat1_rad = math.radians(lat1)
    lat2_rad = math.radians(lat2)
    delta_lat = math.radians(lat2 - lat1)
    delta_lon = math.radians(lon2 - lon1)

    a = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat1_rad) * math.cos(lat2_rad) * math.sin(delta_lon / 2) ** 2
    )
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))

    return R * c


# ========================================
# VIDEO EXPORT ENDPOINTS
# ========================================


def _extract_bearer_token(request: Request) -> str | None:
    auth_header = request.headers.get("authorization")
    if not auth_header:
        return None

    scheme, _, value = auth_header.partition(" ")
    if scheme.lower() != "bearer":
        return None

    token = value.strip()
    return token or None


def _extract_job_access_token(request: Request) -> str | None:
    query_token = request.query_params.get("access_token")
    if query_token:
        return query_token.strip() or None
    token = _extract_bearer_token(request)
    if token:
        return token
    return None


def _require_job_token(request: Request, *, purpose: str, job_id: str) -> dict[str, Any]:
    token = _extract_job_access_token(request)
    if not token:
        raise HTTPException(status_code=401, detail="Missing job token")
    return decode_job_token(token, purpose=purpose, job_id=job_id)


def _with_video_export_job_token(payload: dict[str, Any], job_id: str) -> dict[str, Any]:
    try:
        token = get_video_export_job_token(job_id)
    except Exception:
        logger.debug("Unable to attach video export job token for %s", job_id, exc_info=True)
        token = None
    return {**payload, "job_token": token} if token else payload


def _with_gopro_overlay_job_token(payload: dict[str, Any]) -> dict[str, Any]:
    job_id = payload["job_id"]
    return {
        **payload,
        "job_token": create_job_token(purpose="gopro_overlay", job_id=job_id),
    }


@router.post("/flights/{flight_id}/export-video")
@_map_deployment_drain_rejection
def start_flight_video_export(
    request: Request,
    flight_id: str,
    quality: str = "1080p",
    fps: int = 15,
    speed: int = 1,
    mode: str = "manual",  # "manual", "manual_fast", or "stream"
    director_style: str = "natural",
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Start video export in background

    Modes:
    - manual: Cesium manual render (frame-by-frame, perfect quality, slow ~90min)
    - manual_fast: deterministic frame screenshots without realtime playback waits
    - stream: MediaRecorder (realtime capture, fast ~8min, may stutter)

    Returns job_id to track progress
    """
    logger.info(f"🎥 Video export requested: flight_id={flight_id}, mode={mode}")

    selected_mode = mode.lower().strip()
    if selected_mode not in ["manual", "manual_fast", "stream"]:
        raise HTTPException(
            status_code=400,
            detail="mode must be 'manual', 'manual_fast' or 'stream'",
        )

    # Verify flight exists
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        logger.error(f"❌ Flight not found in DB: {flight_id}")
        raise HTTPException(status_code=404, detail="Flight not found")

    _ensure_no_active_export(flight)

    logger.info(f" Flight found: {flight.title} (date: {flight.flight_date})")

    if director_style not in {"natural", "cinematic", "dynamic"}:
        raise HTTPException(status_code=400, detail="Invalid director_style")

    frontend_url = resolve_frontend_url(config.FRONTEND_URL)
    manual_frontend_url = f"{frontend_url}#director={director_style}"

    # Start export with selected mode
    job_id: str
    effective_mode = selected_mode

    if selected_mode in {"manual", "manual_fast"}:
        logger.info(
            "Using Cesium %s",
            "Manual Fast Render" if selected_mode == "manual_fast" else "Manual Render",
        )
        try:
            start_manual_export = (
                start_video_export_manual_fast
                if selected_mode == "manual_fast"
                else start_video_export_manual
            )
            job_id = start_manual_export(
                flight_id=flight_id,
                quality=quality,
                fps=fps,
                speed=speed,
                frontend_url=manual_frontend_url,
            )
        except DeploymentDrainActive:
            raise
        except Exception as e:
            fallback_mode = "manual" if selected_mode == "manual_fast" else "stream"
            logger.warning(
                "⚠️ %s export failed, falling back to %s for flight %s: %s",
                selected_mode,
                fallback_mode,
                flight_id,
                e,
            )
            try:
                if selected_mode == "manual_fast":
                    job_id = start_video_export_manual(
                        flight_id=flight_id,
                        quality=quality,
                        fps=fps,
                        speed=speed,
                        frontend_url=manual_frontend_url,
                    )
                    effective_mode = "manual"
                else:
                    job_id = _start_video_export_stream(
                        flight_id=flight_id,
                        quality=quality,
                        fps=fps,
                        speed=speed,
                        frontend_url=frontend_url,
                    )
                    effective_mode = "stream"
                    _mark_flight_export_processing(db=db, flight=flight, job_id=job_id)
            except DeploymentDrainActive:
                raise
            except Exception as fallback_error:
                logger.error(
                    "Failed to start export for flight %s using %s and fallback %s: %s",
                    flight_id,
                    selected_mode,
                    fallback_mode,
                    fallback_error,
                    exc_info=True,
                )
                raise HTTPException(
                    status_code=500,
                    detail=(
                        f"Unable to start video export: {selected_mode} failed and "
                        f"fallback {fallback_mode} also failed"
                    ),
                ) from fallback_error

    else:  # stream mode
        logger.info("Using MediaRecorder stream (fast but may stutter)")
        job_id = _start_video_export_stream(
            flight_id=flight_id,
            quality=quality,
            fps=fps,
            speed=speed,
            frontend_url=frontend_url,
        )
        effective_mode = "stream"
        _mark_flight_export_processing(db=db, flight=flight, job_id=job_id)

    operation = _ensure_job_operation(
        db,
        user_id=user.id,
        source_kind="video_export",
        source_id=job_id,
        operation_type="video_export",
        title_key="operations.videoExport",
        steps=["prepare", "render", "finalize"],
        can_cancel=True,
        can_retry=True,
    )
    return _with_video_export_job_token(
        {
            "job_id": job_id,
            "operation_id": operation.id,
            "message": f"Video export started ({_video_export_mode_label(effective_mode)})",
            "mode": effective_mode,
            "status_url": f"/api/exports/{job_id}/status",
        },
        job_id,
    )


@router.post("/flights/{flight_id}/generate-video")
@_map_deployment_drain_rejection
def generate_flight_video(
    request: Request,
    flight_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Generate video for a flight (simple endpoint with optimal defaults)
    Used for flights that don't have a video yet.

    Uses optimal settings: 1080p, 15 FPS, Manual Fast Render
    """
    logger.info(f"🎥 Manual video generation requested: flight_id={flight_id}")

    # Verify flight exists and has GPX
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")

    _ensure_no_active_export(flight)

    if not flight.gpx_file_path:
        raise HTTPException(status_code=400, detail="Flight has no GPX file")

    # Check if video already exists on disk.
    if flight.video_export_status == "completed" and _flight_video_file_exists(flight):
        raise HTTPException(status_code=400, detail="Video already exists")

    # Determine frontend URL
    frontend_url = resolve_frontend_url(config.FRONTEND_URL)

    # Prefer deterministic manual-fast render, fallback to stream if needed
    try:
        job_id = start_video_export_manual_fast(
            flight_id=flight_id,
            quality="1080p",
            fps=15,
            speed=1,
            frontend_url=frontend_url,
            update_db=True,
        )
        started_message = "Video generation started (Manual Fast Render)"
    except DeploymentDrainActive:
        raise
    except Exception as e:
        logger.warning(
            "⚠️ Manual fast generation failed, falling back to stream for flight %s: %s",
            flight_id,
            e,
        )
        job_id = _start_video_export_stream(
            flight_id=flight_id,
            quality="1080p",
            fps=15,
            speed=1,
            frontend_url=frontend_url,
        )
        started_message = "Video generation started (MediaRecorder stream fallback)"
        _mark_flight_export_processing(db=db, flight=flight, job_id=job_id)

    logger.info(f" Video generation started: job_id={job_id}")

    operation = _ensure_job_operation(
        db,
        user_id=user.id,
        source_kind="video_export",
        source_id=job_id,
        operation_type="video_export",
        title_key="operations.videoExport",
        steps=["prepare", "render", "finalize"],
        can_cancel=True,
        can_retry=True,
    )
    return _with_video_export_job_token(
        {
            "job_id": job_id,
            "operation_id": operation.id,
            "message": started_message,
            "status_url": f"/api/exports/{job_id}/status",
        },
        job_id,
    )


@router.get("/exports/{job_id}/status")
def get_video_export_status(job_id: str):
    """
    Get status of video export job (works for both manual and stream modes)
    """
    status = _resolve_export_status(job_id)

    if not status:
        raise HTTPException(status_code=404, detail="Export job not found")

    return status


@router.get("/video-export-jobs")
def list_video_export_jobs(
    active_only: bool = False,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    status_filter: Literal["all", "active", "completed", "failed", "cancelled"] = Query(
        default="all"
    ),
    type_filter: Literal["all", "video", "gopro", "highlight", "youtube"] = Query(default="all"),
    db: Session = Depends(get_db),
) -> VideoExportJobsResponse:
    """List video export jobs across all flights."""
    payload = _get_video_export_jobs_payload(
        db,
        active_only=active_only,
        status_filter=status_filter,
        type_filter=type_filter,
        page=page,
        page_size=page_size,
    )
    return VideoExportJobsResponse(**payload)


@router.get("/video-export-gpu-status")
def video_export_gpu_status(response: Response) -> dict[str, object]:
    """Return live GPU telemetry for the infrastructure dashboard."""

    response.headers["Cache-Control"] = "no-store"
    return get_gpu_runtime_status()


@router.get("/video-export-jobs/stream")
async def stream_video_export_jobs(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    status_filter: Literal["all", "active", "completed", "failed", "cancelled"] = Query(
        default="all"
    ),
    type_filter: Literal["all", "video", "gopro", "highlight", "youtube"] = Query(default="all"),
) -> StreamingResponse:
    """Stream video export job list updates without frontend polling."""

    def read_payload() -> dict[str, Any]:
        with SessionLocal() as db:
            return _get_video_export_jobs_payload(
                db,
                status_filter=status_filter,
                type_filter=type_filter,
                page=page,
                page_size=page_size,
            )

    async def event_stream():
        yield "retry: 5000\n\n"

        heartbeat_tick = 0
        last_serialized = ""

        while True:
            if await request.is_disconnected():
                break

            payload = await asyncio.to_thread(read_payload)
            serialized = json.dumps(payload, sort_keys=True)
            if serialized != last_serialized:
                yield serialize_sse_event("jobs", payload)
                last_serialized = serialized

            heartbeat_tick += 1
            if heartbeat_tick >= 10:
                yield serialize_sse_event(
                    "ping",
                    {"timestamp": datetime.now(timezone.utc).isoformat()},
                )
                heartbeat_tick = 0

            await asyncio.sleep(2)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.delete(
    "/video-export-jobs/temp-files",
    response_model=VideoExportTempCleanupResponse,
)
def delete_video_export_temp_files() -> VideoExportTempCleanupResponse:
    """Delete temporary files left by completed, failed, or cancelled video exports."""
    return VideoExportTempCleanupResponse.model_validate(
        cleanup_video_export_temp_files(
            list_exports_manual() + list_exports_stream(), include_retry_cache=True
        )
    )


@router.delete("/video-export-jobs/{job_id}")
def delete_video_export_job_row(job_id: str):
    """Remove an inactive job from the infrastructure list and clean its temp files."""
    overlay_result = delete_gopro_overlay_job(job_id)
    if overlay_result is not None:
        if overlay_result.get("error") == "active":
            raise HTTPException(status_code=400, detail="Cannot delete an active job")
        if overlay_result.get("errors"):
            raise HTTPException(status_code=500, detail=overlay_result["errors"])
        return overlay_result

    manual_result = delete_video_export_manual_job(job_id)
    if manual_result is not None:
        if manual_result.get("error") == "active":
            raise HTTPException(status_code=400, detail="Cannot delete an active job")
        if manual_result.get("errors"):
            raise HTTPException(status_code=500, detail=manual_result["errors"])
        return manual_result

    stream_status = get_export_status_stream(job_id)
    if stream_status:
        if _video_export_can_cancel(stream_status):
            raise HTTPException(status_code=400, detail="Cannot delete an active job")
        stream_deleted = delete_video_export_stream_job(job_id)
        if stream_deleted:
            return {
                "job_id": job_id,
                "deleted": True,
                "files_deleted": 0,
                "dirs_deleted": 0,
                "bytes_deleted": 0,
                "paths_deleted": [],
                "errors": [],
            }

    raise HTTPException(status_code=404, detail="Export job not found")


@router.delete("/exports/{job_id}/video")
def delete_exported_video_file(job_id: str, db: Session = Depends(get_db)):
    """Delete the final video file for a completed, failed, or cancelled export."""
    status = _resolve_export_status(job_id)
    if not status:
        raise HTTPException(status_code=404, detail="Export job not found")

    if _video_export_can_cancel(status):
        raise HTTPException(status_code=400, detail="Cannot delete video for an active export")

    video_path = status.get("video_path")
    if not video_path:
        raise HTTPException(status_code=400, detail="Export has no generated video file")

    path = Path(str(video_path))
    if not path.exists():
        raise HTTPException(status_code=404, detail="Video file not found")
    if path.is_dir():
        raise HTTPException(status_code=400, detail="Video path is not a file")

    path.unlink()

    export_job = db.query(VideoExportJob).filter(VideoExportJob.id == job_id).first()
    if export_job:
        export_job.video_path = None
    flight_id = status.get("flight_id")
    if flight_id:
        flight = db.query(Flight).filter(Flight.id == flight_id).first()
        if flight and flight.video_file_path == str(video_path):
            flight.video_file_path = None
    db.commit()

    return {
        "job_id": job_id,
        "deleted": True,
        "path": str(path),
        "message": "Video file deleted",
    }


@router.get("/exports/{job_id}/stream")
async def stream_video_export_status(job_id: str, request: Request) -> StreamingResponse:
    """Stream export status updates through Server-Sent Events."""

    initial_status = await asyncio.to_thread(_resolve_export_status, job_id)
    if not initial_status:
        raise HTTPException(status_code=404, detail="Export job not found")

    async def event_stream():
        yield "retry: 3000\n\n"

        heartbeat_tick = 0
        last_serialized = ""
        status = initial_status

        while True:
            serialized = json.dumps(status, sort_keys=True)
            if serialized != last_serialized:
                yield serialize_sse_event("status", status)
                last_serialized = serialized

            if status.get("internal_status") in _VIDEO_EXPORT_TERMINAL_STATUSES:
                break

            try:
                await asyncio.wait_for(request.is_disconnected(), timeout=2)
                break
            except TimeoutError:
                heartbeat_tick += 1
                if heartbeat_tick >= 10:
                    yield serialize_sse_event(
                        "ping",
                        {"timestamp": datetime.now(timezone.utc).isoformat()},
                    )
                    heartbeat_tick = 0

            status = await asyncio.to_thread(_resolve_export_status, job_id)
            if not status:
                yield serialize_sse_event(
                    "error",
                    {
                        "job_id": job_id,
                        "detail": "Export job no longer available",
                    },
                )
                break

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.delete("/exports/{job_id}/cancel")
def cancel_video_export(job_id: str):
    """
    Cancel an ongoing video export job
    """
    success = cancel_video_export_manual(job_id)
    if not success:
        success = cancel_video_export_stream(job_id)
    if not success:
        success = cancel_gopro_overlay_job(job_id)

    if not success:
        raise HTTPException(
            status_code=400,
            detail="Export job not found or cannot be cancelled (may already be completed)",
        )

    return {"message": "Export cancelled successfully", "job_id": job_id}


@router.post("/exports/{job_id}/resume")
@_map_deployment_drain_rejection
def resume_cancelled_video_export(request: Request, job_id: str):
    """Resume a cancelled or failed manual video export from preserved frames."""
    success = resume_video_export(job_id)
    if not success:
        raise HTTPException(
            status_code=400,
            detail="Export job not found or cannot be resumed",
        )

    return _with_video_export_job_token(
        {"message": "Export resume enqueued", "job_id": job_id},
        job_id,
    )


@router.get("/exports/{job_id}/download")
def download_exported_video(job_id: str):
    """
    Download exported video
    """
    # Try manual render first, then stream
    status = get_export_status_manual(job_id)
    if not status:
        status = get_export_status_stream(job_id)

    if not status:
        raise HTTPException(status_code=404, detail="Export job not found")

    if status["status"] != "completed":
        raise HTTPException(status_code=400, detail="Video not ready yet")

    video_path = status.get("video_path")
    if not video_path or not os.path.exists(video_path):
        raise HTTPException(status_code=404, detail="Video file not found")

    filename = os.path.basename(video_path)
    return FileResponse(path=video_path, media_type="video/mp4", filename=filename)


@public_router.get("/job-access/exports/{job_id}/stream")
async def stream_video_export_status_with_job_token(
    job_id: str,
    request: Request,
) -> StreamingResponse:
    """Stream video export status with a scoped job token."""
    _require_job_token(request, purpose="video_export", job_id=job_id)
    return await stream_video_export_status(job_id, request)


@public_router.get("/job-access/exports/{job_id}/status")
def get_video_export_status_with_job_token(job_id: str, request: Request):
    """Get video export status with a scoped job token."""
    _require_job_token(request, purpose="video_export", job_id=job_id)
    return get_video_export_status(job_id)


@public_router.get("/export-viewer/jobs/{job_id}/flight")
def get_export_viewer_flight(job_id: str, request: Request, db: Session = Depends(get_db)):
    """Return flight data for the headless export viewer using a scoped job token."""
    payload = _require_job_token(request, purpose="video_export", job_id=job_id)
    flight_id = payload.get("flight_id")
    if not isinstance(flight_id, str):
        raise HTTPException(status_code=401, detail="Invalid job token")
    return get_flight(flight_id, db)


@public_router.get("/export-viewer/jobs/{job_id}/gpx-data")
def get_export_viewer_gpx_data(job_id: str, request: Request, db: Session = Depends(get_db)):
    """Return GPX data for the headless export viewer using a scoped job token."""
    payload = _require_job_token(request, purpose="video_export", job_id=job_id)
    flight_id = payload.get("flight_id")
    if not isinstance(flight_id, str):
        raise HTTPException(status_code=401, detail="Invalid job token")
    return get_flight_gpx_data(flight_id, db)


@public_router.get("/export-viewer/jobs/{job_id}/telemetry")
def get_export_viewer_telemetry(job_id: str, request: Request, db: Session = Depends(get_db)):
    """Return normalized telemetry to a scoped headless video export page."""
    payload = _require_job_token(request, purpose="video_export", job_id=job_id)
    flight_id = payload.get("flight_id")
    if not isinstance(flight_id, str):
        raise HTTPException(status_code=401, detail="Invalid job token")
    return get_flight_telemetry(flight_id, db).model_dump(mode="json")


@public_router.get("/export-viewer/jobs/{job_id}/telemetry-layout")
def get_export_viewer_telemetry_layout(
    job_id: str, request: Request, db: Session = Depends(get_db)
):
    """Return the saved layout for a scoped headless video export page."""
    payload = _require_job_token(request, purpose="video_export", job_id=job_id)
    flight_id = payload.get("flight_id")
    if not isinstance(flight_id, str):
        raise HTTPException(status_code=401, detail="Invalid job token")
    export_job = db.get(VideoExportJob, job_id)
    if (
        export_job is None
        or export_job.flight_id != flight_id
        or not export_job.youtube_upload_job_id
    ):
        raise HTTPException(status_code=404, detail="Export job not found")
    upload_job = db.get(YoutubeUploadJob, export_job.youtube_upload_job_id)
    if upload_job is None or upload_job.flight_id != flight_id:
        raise HTTPException(status_code=404, detail="Export job not found")
    user_id = upload_job.user_id
    layout = (
        db.query(TelemetryLayout)
        .filter(TelemetryLayout.user_id == user_id, TelemetryLayout.flight_id == flight_id)
        .first()
    )
    is_override = layout is not None
    if layout is None:
        layout = (
            db.query(TelemetryLayout)
            .filter(TelemetryLayout.user_id == user_id, TelemetryLayout.flight_id.is_(None))
            .first()
        )
    return _telemetry_layout_response(
        layout,
        flight_id=flight_id,
        default_xml=DEFAULT_TELEMETRY_LAYOUT_XML,
        is_override=is_override,
    )


@router.get("/flights/{flight_id}/exports")
def list_flight_exports(flight_id: str, db: Session = Depends(get_db)):
    """
    List all exports for a flight
    """
    # Verify flight exists
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")

    # Combine exports from both manual and stream modes
    manual_exports = list_exports_manual(flight_id=flight_id)
    stream_exports = list_exports_stream(flight_id=flight_id)
    exports = manual_exports + stream_exports
    return {"exports": exports}


@router.get(
    "/gopro-overlays/dependencies",
    response_model=GoproOverlayDependencies,
)
def get_gopro_overlay_dependencies() -> GoproOverlayDependencies:
    """Return availability of the external GoPro overlay toolchain."""
    return check_gopro_overlay_dependencies()


def _prepare_enriched_gpx_in_background(
    osv_paths: list[Path],
    gpx_path: Path,
    input_dir: Path,
    *,
    video_duration: float | None = None,
    first_gpx_at: float | None = None,
    force: bool = False,
    flight_id: str | None = None,
    operation_id: str | None = None,
) -> None:
    last_cancellation_check_error = 0.0

    def cancellation_requested() -> bool:
        nonlocal last_cancellation_check_error
        if operation_id is None:
            return False
        try:
            with SessionLocal() as db:
                operation = (
                    db.query(BackgroundOperationModel)
                    .filter(BackgroundOperationModel.id == operation_id)
                    .first()
                )
                return operation is None or operation.status == "cancelled"
        except SQLAlchemyError:
            now = time.monotonic()
            if now - last_cancellation_check_error >= 30:
                logger.warning(
                    "Unable to check cancellation for GPX enrichment %s",
                    operation_id,
                    exc_info=True,
                )
                last_cancellation_check_error = now
            return False

    def report_progress(progress: int) -> None:
        _write_enriched_gpx_progress(input_dir, progress)
        _update_gpx_enrichment_operation(
            operation_id,
            status="running",
            progress=progress,
        )

    _write_enriched_gpx_progress(input_dir, None)
    _update_gpx_enrichment_operation(operation_id, status="running", progress=0)
    try:
        enriched_path = ensure_enriched_gpx(
            osv_paths,
            gpx_path,
            input_dir,
            video_duration=video_duration,
            first_gpx_at=first_gpx_at,
            force=force,
            progress_callback=report_progress,
            cancellation_check=cancellation_requested,
        )
        if cancellation_requested():
            raise EnrichedGpxCancelled
        if flight_id is not None:
            _persist_enriched_gpx_for_flight(flight_id, gpx_path, enriched_path)
        try:
            _enriched_gpx_error_path(input_dir).unlink(missing_ok=True)
        except OSError:
            logger.warning("Unable to clear enriched GPX error marker in %s", input_dir)
        _remove_enriched_gpx_progress(input_dir)
        _update_gpx_enrichment_operation(operation_id, status="completed", progress=100)
    except EnrichedGpxCancelled:
        _remove_enriched_gpx_progress(input_dir)
    except Exception as exc:
        try:
            _enriched_gpx_error_path(input_dir).touch()
        except OSError:
            logger.warning("Unable to persist enriched GPX error marker in %s", input_dir)
        _remove_enriched_gpx_progress(input_dir)
        _update_gpx_enrichment_operation(operation_id, status="failed", error=str(exc))
        logger.warning("Unable to prepare enriched GPX in background: %s", exc)


def _create_gpx_enrichment_operation(db: Session, user_id: int, flight_id: str) -> str:
    operation = OperationReporter.create(
        db,
        user_id=user_id,
        operation_type="gpx_enrichment",
        title_key="operations.gpxEnrichment",
        steps=["enrich_gpx"],
        source_kind="gpx_enrichment",
        source_id=f"{flight_id}:{uuid.uuid4().hex}",
        can_cancel=True,
    ).operation
    return operation.id


def _update_gpx_enrichment_operation(
    operation_id: str | None,
    *,
    status: Literal["running", "completed", "failed"],
    progress: int | None = None,
    error: str | None = None,
) -> None:
    if operation_id is None:
        return
    try:
        with SessionLocal() as db:
            operation = (
                db.query(BackgroundOperationModel)
                .filter(BackgroundOperationModel.id == operation_id)
                .first()
            )
            if operation is None or operation.status in {"cancelled", "failed", "completed"}:
                return
            reporter = OperationReporter(db, operation)
            if status == "running":
                if operation.status == "queued":
                    reporter.start_step("enrich_gpx")
                reporter.update_step("enrich_gpx", progress)
            elif status == "completed":
                reporter.complete_step("enrich_gpx")
                reporter.complete()
            else:
                reporter.fail(error or "Échec de la fusion GPX/OSV")
    except Exception:
        logger.exception("Unable to update GPX enrichment operation %s", operation_id)


def _enriched_gpx_progress_path(input_dir: Path) -> Path:
    return input_dir / "temp" / "gpx-enrichment" / "progress.json"


def _write_enriched_gpx_progress(input_dir: Path, progress: int | None) -> None:
    path = _enriched_gpx_progress_path(input_dir)
    temporary_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path.write_text(json.dumps({"progress": progress}), encoding="utf-8")
        temporary_path.replace(path)
    except OSError:
        logger.warning("Unable to persist enriched GPX progress in %s", input_dir)
        temporary_path.unlink(missing_ok=True)


def _remove_enriched_gpx_progress(input_dir: Path) -> None:
    try:
        _enriched_gpx_progress_path(input_dir).unlink(missing_ok=True)
    except OSError:
        logger.warning("Unable to clear enriched GPX progress in %s", input_dir)


def _read_enriched_gpx_progress(input_dir: Path, status: str) -> int | None:
    if status == "ready":
        return 100
    if status != "pending":
        return None
    try:
        payload = json.loads(_enriched_gpx_progress_path(input_dir).read_text(encoding="utf-8"))
        progress = payload.get("progress")
    except (OSError, json.JSONDecodeError, AttributeError):
        return None
    if not isinstance(progress, int) or isinstance(progress, bool):
        return None
    return max(0, min(100, progress))


def _persist_enriched_gpx_for_flight(
    flight_id: str,
    source_path: Path,
    enriched_path: Path,
) -> None:
    try:
        with SessionLocal() as db:
            flight = db.query(Flight).filter(Flight.id == flight_id).first()
            if flight is None:
                return
            current_source_path = flight.gpx_source_file_path or flight.gpx_file_path
            resolved_source_path = _resolve_flight_file_path(current_source_path)
            if (
                resolved_source_path is None
                or resolved_source_path.resolve() != source_path.resolve()
            ):
                return
            if not enriched_gpx_matches_source(enriched_path, source_path):
                logger.info(
                    "Skipping stale enriched GPX for flight %s; source GPX changed",
                    flight_id,
                )
                return
            current_gpx_path = _resolve_flight_file_path(flight.gpx_file_path)
            if (
                current_gpx_path is not None
                and current_gpx_path.resolve() == enriched_path.resolve()
            ):
                return

            # Guard the write with the same source value read above. An upload
            # can replace the source between the SELECT and UPDATE. Checking
            # the canonical path also avoids changing updated_at on repeated
            # ready previews.
            db.execute(
                update(Flight)
                .where(
                    Flight.id == flight_id,
                    func.coalesce(Flight.gpx_source_file_path, Flight.gpx_file_path)
                    == current_source_path,
                    Flight.gpx_file_path == flight.gpx_file_path,
                )
                .values(
                    gpx_source_file_path=current_source_path,
                    gpx_file_path=str(enriched_path),
                    updated_at=datetime.now(UTC).replace(tzinfo=None),
                )
            )
            db.commit()
    except Exception:
        logger.exception("Unable to persist enriched GPX path for flight %s", flight_id)


def _schedule_enriched_gpx_for_saved_offset(
    db: Session,
    flight: Flight,
    background_tasks: BackgroundTasks,
    user_id: int,
) -> None:
    """Prepare the durable GPX/OSV merge after a user saves a sync offset.

    YouTube calibration can save an offset without a local GoPro camera file.
    The merge uses absolute GPX/OSV timestamps, so the camera is not required.
    """
    source_file_path = flight.gpx_source_file_path or flight.gpx_file_path
    if flight.gopro_overlay_gpx_offset is None or not source_file_path:
        return

    try:
        input_dir = _gopro_overlay_flight_directory(db, flight, create=False)
        gpx_path = _resolve_flight_file_path(source_file_path)
        if gpx_path is None or not gpx_path.is_file():
            return

        osv_paths = _matching_files_by_mtime(input_dir, "*.osv")
        if not osv_paths:
            return

        if _enriched_gpx_status(input_dir, gpx_path) in {"ready", "pending"}:
            return

        _clear_enriched_gpx_error(input_dir)
        operation_id = _create_gpx_enrichment_operation(db, user_id, flight.id)
        background_tasks.add_task(
            _prepare_enriched_gpx_in_background,
            osv_paths,
            gpx_path,
            input_dir,
            video_duration=None,
            first_gpx_at=None,
            flight_id=flight.id,
            operation_id=operation_id,
        )
    except (HTTPException, OSError, ValueError) as exc:
        logger.warning(
            "Unable to schedule enriched GPX for flight %s after offset update: %s",
            flight.id,
            exc,
        )


def _enriched_gpx_error_path(input_dir: Path) -> Path:
    return input_dir / "merged-gopro-overlay.error"


def _enriched_gpx_status(input_dir: Path, source_path: Path | None = None) -> str:
    lock_path = input_dir / "merged-gopro-overlay.lock"
    try:
        with lock_path.open("a+") as lock_file:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return "pending"
            finally:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
    except OSError:
        return "missing"
    if _enriched_gpx_error_path(input_dir).is_file():
        return "failed"
    cached_path = enriched_gpx_path(input_dir)
    if cached_path.is_file() and (
        source_path is None or enriched_gpx_matches_source(cached_path, source_path)
    ):
        return "ready"
    return "missing"


def _clear_enriched_gpx_error(input_dir: Path) -> None:
    try:
        _enriched_gpx_error_path(input_dir).unlink(missing_ok=True)
    except OSError:
        logger.warning("Unable to clear enriched GPX error marker in %s", input_dir)


_INTERACTIVE_OVERLAY_FILENAME = "interactive-gopro-overlay.webm"
_INTERACTIVE_OVERLAY_JOB_FILENAME = "interactive-gopro-overlay.json"


def _interactive_overlay_job_path(camera_path: Path) -> Path:
    return camera_path.parent / _INTERACTIVE_OVERLAY_JOB_FILENAME


def _interactive_overlay_state(camera_path: Path) -> dict[str, Any]:
    job_path = _interactive_overlay_job_path(camera_path)
    if not job_path.is_file():
        return {"status": "missing", "job_id": None, "error": None}
    try:
        job_id = json.loads(job_path.read_text()).get("job_id")
    except (OSError, ValueError, AttributeError):
        return {"status": "missing", "job_id": None, "error": None}
    job = get_gopro_overlay_job(str(job_id)) if job_id else None
    if not job or job.get("output_filename") != _INTERACTIVE_OVERLAY_FILENAME:
        return {"status": "missing", "job_id": None, "error": None}
    status = str(job.get("status") or "missing")
    if status == "completed":
        status = "ready" if gopro_overlay_output_path(str(job_id)) else "generating"
    return {
        "status": status if status in {"generating", "ready", "failed"} else "generating",
        "job_id": str(job_id),
        "error": job.get("error"),
    }


def _generate_interactive_overlay_in_background(
    camera_path: Path,
    gpx_path: Path,
    osv_paths: list[Path],
    video_duration: float,
    first_gpx_at: float | None,
    gpx_offset: float,
) -> None:
    job_path = _interactive_overlay_job_path(camera_path)
    if job_path.is_file() and _interactive_overlay_state(camera_path)["status"] in {
        "generating",
        "ready",
    }:
        return
    try:
        render_gpx_path = gpx_path
        if osv_paths:
            render_gpx_path = ensure_enriched_gpx(
                osv_paths,
                gpx_path,
                camera_path.parent,
                video_duration=video_duration,
                first_gpx_at=first_gpx_at,
            )
        job = create_gopro_overlay_job_from_paths(
            video_path=camera_path,
            gpx_path=render_gpx_path,
            pip_path=None,
            layout_id=None,
            output_filename=_INTERACTIVE_OVERLAY_FILENAME,
            output_resolution="source",
            output_dir=str(camera_path.parent),
            flight_id=None,
            overlay_only=True,
            gpx_offset=gpx_offset,
        )
        temp_path = job_path.with_suffix(".tmp")
        temp_path.write_text(json.dumps({"job_id": job["job_id"]}))
        temp_path.replace(job_path)
    except (OSError, ValueError) as exc:
        logger.warning("Unable to generate interactive GoPro overlay: %s", exc)


def _flight_overlay_layer_job(flight: Flight) -> GoproOverlayJobModel | None:
    """Return the newest job that rendered the reusable transparent layer."""
    for job in reversed(flight.gopro_overlay_jobs):
        if _is_overlay_layer_job(job):
            return job
    return None


def _flight_saved_overlay_job(flight: Flight) -> GoproOverlayJobModel | None:
    """Return the newest completed overlay configuration saved for the flight."""
    for job in reversed(flight.gopro_overlay_jobs):
        if job.status == "completed":
            return job
    return None


def _require_gopro_overlay_offset(flight: Flight) -> float:
    """Require an explicit persisted synchronization offset before rendering."""
    if flight.gopro_overlay_gpx_offset is None:
        raise HTTPException(
            status_code=409,
            detail="Set the GoPro overlay synchronization offset before generating media",
        )
    return float(flight.gopro_overlay_gpx_offset)


def _require_ready_gopro_overlay_layer(flight: Flight) -> GoproOverlayJobModel:
    """Require a completed reusable transparent layer before composing media."""
    job = _flight_overlay_layer_job(flight)
    if job is None or job.status != "completed":
        raise HTTPException(
            status_code=409,
            detail="Generate the synchronized overlay layer before generating media",
        )
    return job


def _require_saved_gopro_overlay(flight: Flight) -> GoproOverlayJobModel:
    """Require a completed saved overlay; its transparent layer is rendered on demand."""
    job = _flight_saved_overlay_job(flight)
    if job is None:
        raise HTTPException(
            status_code=409,
            detail="Enregistrez un overlay avant de générer la vidéo YouTube",
        )
    return job


@router.get(
    "/flights/{flight_id}/overlay-layer",
    response_model=FlightOverlayLayer,
)
def get_flight_overlay_layer(flight_id: str, db: Session = Depends(get_db)) -> FlightOverlayLayer:
    """Expose the durable transparent telemetry layer independently of video exports."""
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")
    job = _flight_overlay_layer_job(flight)
    if job is None:
        return FlightOverlayLayer(status="missing")
    return FlightOverlayLayer(
        status=job.status,
        job=GoproOverlayJob.model_validate(gopro_overlay_job_to_payload(job)),
    )


@router.post("/flights/{flight_id}/youtube-overlay-export", status_code=202)
@_map_deployment_drain_rejection
def create_youtube_overlay_export(
    flight_id: str,
    payload: YoutubeOverlayExportCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    """Queue a downloadable MP4 composed from an associated YouTube video."""
    flight = db.get(Flight, flight_id)
    if flight is None:
        raise HTTPException(status_code=404, detail="Flight not found")
    if payload.youtube_url not in (flight.youtube_urls or []):
        raise HTTPException(
            status_code=400, detail="YouTube video is not associated with this flight"
        )
    if payload.pip_youtube_url is not None:
        if payload.pip_youtube_url not in (flight.youtube_urls or []):
            raise HTTPException(
                status_code=400,
                detail="PiP YouTube video is not associated with this flight",
            )
        if payload.pip_youtube_url == payload.youtube_url:
            raise HTTPException(
                status_code=400,
                detail="PiP YouTube video must differ from the main video",
            )
    if not is_youtube_configured():
        raise HTTPException(status_code=503, detail="YouTube upload is not configured")
    if not is_youtube_connected(db, user.id):
        raise HTTPException(status_code=409, detail="Connect YouTube before exporting")
    overlay_job = _require_saved_gopro_overlay(flight)
    if (
        active_youtube_upload_job(
            db,
            flight.id,
            source_type="youtube_overlay",
            gopro_overlay_job_id=overlay_job.id,
        )
        is not None
    ):
        raise HTTPException(status_code=409, detail="A YouTube upload is already in progress")
    offset = _require_gopro_overlay_offset(flight)
    try:
        job_id = start_youtube_overlay_export(
            flight_id=flight_id,
            youtube_url=payload.youtube_url,
            pip_youtube_url=payload.pip_youtube_url,
            pip_apply_offset=payload.pip_apply_offset,
            overlay_job_id=overlay_job.id,
            overlay_offset_seconds=offset,
            youtube_user_id=user.id,
        )
    except DeploymentDrainActive:
        raise
    except Exception as exc:
        logger.exception("Unable to queue YouTube overlay export for flight %s", flight_id)
        raise HTTPException(
            status_code=503,
            detail="The video export queue is unavailable. Try again later.",
        ) from exc
    operation = _ensure_job_operation(
        db,
        user_id=user.id,
        source_kind="video_export",
        source_id=job_id,
        operation_type="youtube_overlay_export",
        title_key="operations.youtubeOverlayExport",
        steps=["prepare", "render", "finalize"],
        can_cancel=True,
        can_retry=True,
    )
    return {"job_id": job_id, "operation_id": operation.id, "status": "queued"}


@router.post("/flights/{flight_id}/youtube-telemetry-layout-export", status_code=202)
@_map_deployment_drain_rejection
def create_youtube_telemetry_layout_export(
    flight_id: str,
    payload: YoutubeTelemetryLayoutExportCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    """Render the saved interactive telemetry layout over an associated YouTube video."""
    flight = db.get(Flight, flight_id)
    if flight is None:
        raise HTTPException(status_code=404, detail="Flight not found")
    if payload.youtube_url not in (flight.youtube_urls or []):
        raise HTTPException(
            status_code=400, detail="YouTube video is not associated with this flight"
        )
    if any(
        pip_export.youtube_url not in (flight.youtube_urls or [])
        for pip_export in payload.pip_exports
    ):
        raise HTTPException(
            status_code=400,
            detail="PiP YouTube video is not associated with this flight",
        )
    if any(pip_export.youtube_url == payload.youtube_url for pip_export in payload.pip_exports):
        raise HTTPException(
            status_code=400, detail="PiP YouTube videos must differ from the main video"
        )
    pip_slot_ids = [pip_export.slot_id for pip_export in payload.pip_exports]
    if len(pip_slot_ids) != len(set(pip_slot_ids)):
        raise HTTPException(status_code=400, detail="PiP slot IDs must be unique")
    if not is_youtube_configured():
        raise HTTPException(status_code=503, detail="YouTube upload is not configured")
    if not is_youtube_connected(db, user.id):
        raise HTTPException(status_code=409, detail="Connect YouTube before exporting")
    if active_youtube_upload_job(db, flight.id, source_type="youtube_overlay") is not None:
        raise HTTPException(status_code=409, detail="A YouTube upload is already in progress")

    try:
        job_id = start_youtube_telemetry_layout_export(
            flight_id=flight_id,
            youtube_url=payload.youtube_url,
            offset_seconds=payload.offset_seconds,
            pip_exports=[pip_export.model_dump() for pip_export in payload.pip_exports],
            youtube_user_id=user.id,
            frontend_url=resolve_frontend_url(config.FRONTEND_URL),
        )
    except YoutubeUploadAlreadyActiveError as exc:
        raise HTTPException(
            status_code=409, detail="A YouTube upload is already in progress"
        ) from exc
    except DeploymentDrainActive:
        raise
    except Exception as exc:
        logger.exception("Unable to queue telemetry-layout export for flight %s", flight_id)
        raise HTTPException(
            status_code=503,
            detail="The video export queue is unavailable. Try again later.",
        ) from exc

    operation = _ensure_job_operation(
        db,
        user_id=user.id,
        source_kind="video_export",
        source_id=job_id,
        operation_type="youtube_overlay_export",
        title_key="operations.youtubeOverlayExport",
        steps=["prepare", "render", "finalize"],
        can_cancel=True,
        can_retry=True,
    )
    return {"job_id": job_id, "operation_id": operation.id, "status": "queued"}


@router.post(
    "/flights/{flight_id}/overlay-layer",
    response_model=GoproOverlayJob,
)
@_map_async_deployment_drain_rejection
async def create_flight_overlay_layer(
    flight_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> GoproOverlayJob:
    """Queue one alpha overlay timeline that exports and highlights can reuse."""
    dependencies = check_gopro_overlay_dependencies()
    missing = [
        name for name, available in dependencies.items() if not available and name != "ffmpeg_vaapi"
    ]
    if missing:
        raise HTTPException(
            status_code=503,
            detail=f"Missing GoPro overlay dependencies: {', '.join(missing)}",
        )
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")
    current_layer_job = _flight_overlay_layer_job(flight)
    if current_layer_job and current_layer_job.status in _GOPRO_OVERLAY_IN_PROGRESS_STATUSES:
        raise HTTPException(
            status_code=409,
            detail="An overlay layer is already being generated for this flight",
        )
    video_path, gpx_path = _flight_gopro_preview_inputs(db, flight)
    output_size = probe_video_resolution(video_path)
    if output_size[0] is None or output_size[1] is None:
        raise HTTPException(status_code=422, detail="Camera video has no usable dimensions")
    output_dir = ensure_flight_directory(db, flight) / "overlays"
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        job = await asyncio.to_thread(
            create_gopro_overlay_job_from_paths,
            video_path=video_path,
            gpx_path=gpx_path,
            pip_path=None,
            layout_id=None,
            output_filename="telemetry-overlay.webm",
            output_resolution="source",
            output_dir=str(output_dir),
            gpx_offset=float(flight.gopro_overlay_gpx_offset or 0.0),
            flight_id=flight.id,
            overlay_only=True,
            overlay_size=(output_size[0], output_size[1]),
        )
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    operation = _ensure_job_operation(
        db,
        user_id=user.id,
        source_kind="gopro_overlay",
        source_id=str(job["job_id"]),
        operation_type="gopro_overlay",
        title_key="operations.goproOverlay",
        steps=["prepare", "render", "finalize"],
        can_cancel=True,
        can_retry=True,
    )
    return GoproOverlayJob.model_validate({**job, "operation_id": operation.id})


@router.post(
    "/flights/{flight_id}/gopro-overlay/merge",
    response_model=GoproOverlayEnrichmentResponse,
)
def start_flight_gopro_overlay_merge(
    flight_id: str,
    background_tasks: BackgroundTasks,
    force: bool = Query(False),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> GoproOverlayEnrichmentResponse:
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")

    input_dir = _gopro_overlay_flight_directory(db, flight, create=False)
    source_gpx_path = _flight_source_gpx_path(flight)
    used_fallback_gpx = source_gpx_path is None or not source_gpx_path.is_file()
    if used_fallback_gpx:
        source_gpx_path = first_matching_file(input_dir, "Zepp*.gpx")
    if source_gpx_path is None or not source_gpx_path.is_file():
        raise HTTPException(status_code=404, detail="Flight GPX file not found")

    osv_paths = _matching_files_by_mtime(input_dir, "*.osv")
    if not osv_paths:
        return GoproOverlayEnrichmentResponse(status="ready")

    if used_fallback_gpx:
        source_filter = (
            Flight.gpx_source_file_path.is_(None)
            if flight.gpx_source_file_path is None
            else Flight.gpx_source_file_path == flight.gpx_source_file_path
        )
        result = db.execute(
            update(Flight)
            .where(
                Flight.id == flight.id,
                Flight.gpx_file_path == flight.gpx_file_path,
                source_filter,
            )
            .values(gpx_source_file_path=str(source_gpx_path))
        )
        if result.rowcount != 1:
            db.rollback()
            raise HTTPException(
                status_code=409,
                detail="Flight GPX changed while enrichment was being prepared",
            )
        db.commit()

    status = _enriched_gpx_status(input_dir, source_gpx_path)
    if status == "failed":
        # A failed forced regeneration can leave the previous valid cache in
        # place. The retry action must bypass that cache as well.
        force = True
        _clear_enriched_gpx_error(input_dir)
        status = "missing"
    if status == "ready" and not force:
        _persist_enriched_gpx_for_flight(
            flight_id,
            source_gpx_path,
            enriched_gpx_path(input_dir),
        )
        return GoproOverlayEnrichmentResponse(status="ready")
    if status == "pending":
        return GoproOverlayEnrichmentResponse(status="pending")

    camera_path = input_dir / "camera.mp4"
    video_duration = None
    first_gpx_at = None
    if _directory_file_exists(camera_path):
        video_duration = probe_video_duration(camera_path)
        gpx_start = first_gpx_timestamp(source_gpx_path)
        video_start = resolve_gopro_video_start_time(camera_path, gpx_start)
        if video_duration is None or gpx_start is None or video_start is None:
            raise HTTPException(status_code=422, detail="Unable to prepare GPX/GoPro merge")
        aligned_video_start = align_video_start_time_to_gpx(video_start, gpx_start)
        if aligned_video_start is None:
            raise HTTPException(status_code=422, detail="Unable to align camera video and GPX")
        first_gpx_at = _first_gpx_at_for_camera_timeline(gpx_start, aligned_video_start, 0.0)

    operation_id = _create_gpx_enrichment_operation(db, user.id, flight.id)
    background_tasks.add_task(
        _prepare_enriched_gpx_in_background,
        osv_paths,
        source_gpx_path,
        input_dir,
        video_duration=video_duration,
        first_gpx_at=first_gpx_at,
        force=force,
        flight_id=flight_id,
        operation_id=operation_id,
    )
    return GoproOverlayEnrichmentResponse(status="pending")


@router.get(
    "/flights/{flight_id}/gopro-overlay/preview",
    response_model=GoproOverlayPreview,
)
def get_flight_gopro_overlay_preview(
    flight_id: str,
    response: Response,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> GoproOverlayPreview:
    response.headers["Cache-Control"] = "no-store"

    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")

    camera_path, gpx_path = _flight_gopro_preview_inputs(db, flight)
    source_gpx_path = gpx_path
    # Everything below probes/parses files and schedules background work. The
    # database connection is no longer needed for this request.
    db.close()
    osv_paths = _matching_files_by_mtime(camera_path.parent, "*.osv")
    video_duration = probe_video_duration(camera_path)
    gpx_start = first_gpx_timestamp(gpx_path)
    gpx_metadata_time = gpx_metadata_timestamp(source_gpx_path)
    gpx_duration = gpx_duration_seconds(gpx_path)
    video_start = resolve_gopro_video_start_time(camera_path, gpx_start)
    if video_duration is None or video_start is None:
        raise HTTPException(status_code=422, detail="Camera video has no usable time metadata")
    if gpx_start is None or gpx_duration is None:
        raise HTTPException(status_code=422, detail="GPX track has no usable timestamps")

    aligned_video_start = align_video_start_time_to_gpx(video_start, gpx_start)
    if aligned_video_start is None:
        raise HTTPException(status_code=422, detail="Unable to align camera video and GPX track")
    automatic_offset = (gpx_start - aligned_video_start).total_seconds()
    # The enriched GPX is the only source exposed to the preview once OSV
    # enrichment is complete. While the merge is running, expose no
    # coordinates at all.
    enrichment_status = (
        _enriched_gpx_status(camera_path.parent, source_gpx_path) if osv_paths else "ready"
    )
    if enrichment_status == "missing" and osv_paths:
        # A preview request is also the entry point used by the YouTube
        # calibration UI. That UI does not have a rendered GoPro overlay to
        # trigger the old manual merge action, so make the durable enriched
        # GPX generation self-starting when the cache is absent.
        _clear_enriched_gpx_error(camera_path.parent)
        operation_id = _create_gpx_enrichment_operation(db, user.id, flight.id)
        background_tasks.add_task(
            _prepare_enriched_gpx_in_background,
            osv_paths,
            gpx_path,
            camera_path.parent,
            video_duration=video_duration,
            first_gpx_at=_first_gpx_at_for_camera_timeline(gpx_start, aligned_video_start, 0.0),
            flight_id=flight_id,
            operation_id=operation_id,
        )
        enrichment_status = "pending"
    if enrichment_status == "ready" and osv_paths:
        gpx_path = enriched_gpx_path(camera_path.parent)
        _persist_enriched_gpx_for_flight(
            flight_id,
            source_gpx_path,
            gpx_path,
        )
    if enrichment_status != "ready" and osv_paths:
        coordinates = []
    else:
        coordinates = parse_gpx_file(gpx_path)
        if osv_paths:
            source_start_ms = int(gpx_start.timestamp() * 1000)
            coordinates = [
                coordinate
                for coordinate in coordinates
                if coordinate.get("timestamp", 0) >= source_start_ms
            ]
    manual_offset = float(flight.gopro_overlay_gpx_offset or 0.0)
    effective_offset = automatic_offset + manual_offset
    overlay_state = _interactive_overlay_state(camera_path)
    if overlay_state["status"] in {"missing", "failed"} and enrichment_status == "ready":
        background_tasks.add_task(
            _generate_interactive_overlay_in_background,
            camera_path,
            gpx_path,
            osv_paths,
            video_duration,
            _first_gpx_at_for_camera_timeline(gpx_start, aligned_video_start, 0.0),
            manual_offset,
        )
    # The calibration preview must cover the complete camera timeline.  The
    # preview proxy keeps only the beginning and the end of this range, so the
    # end button lands on the end of the video rather than on the end of the
    # currently recorded GPX sequence.
    preview_target_end = video_duration
    preview_state = gopro_preview_proxy.get_preview_state(camera_path, preview_target_end)
    preview_segments = list(preview_state.segments)
    if preview_state.available_duration_seconds <= 0 or not preview_segments:
        preview_segments = gopro_preview_proxy.preview_segments(
            preview_target_end,
            config.GOPRO_PREVIEW_DEFAULT_SECONDS,
        )
    return GoproOverlayPreview(
        video={
            "duration_seconds": video_duration,
            "start_time": aligned_video_start,
            "preview_target_end_seconds": preview_target_end,
            "preview_segments": [asdict(segment) for segment in preview_segments],
            "preview_status": preview_state.status,
            "preview_available_duration_seconds": preview_state.available_duration_seconds,
            "preview_requested_duration_seconds": preview_state.requested_duration_seconds,
            "preview_max_duration_seconds": min(
                config.GOPRO_PREVIEW_MAX_SECONDS,
                max(config.GOPRO_PREVIEW_DEFAULT_SECONDS, math.ceil(video_duration)),
            ),
            "preview_error": preview_state.error,
        },
        gpx={
            "start_time": gpx_start,
            "metadata_time": gpx_metadata_time,
            "end_time": gpx_start + timedelta(seconds=gpx_duration),
            "duration_seconds": gpx_duration,
            "coordinates": coordinates,
            "enrichment_status": enrichment_status,
            "enrichment_progress": (
                _read_enriched_gpx_progress(camera_path.parent, enrichment_status)
                if osv_paths
                else None
            ),
            "enrichment_error": (
                "Unable to generate enriched GPX" if enrichment_status == "failed" else None
            ),
            "has_osv": bool(osv_paths),
        },
        alignment={
            "automatic_offset_seconds": automatic_offset,
            "manual_offset_seconds": manual_offset,
            "effective_offset_seconds": effective_offset,
        },
        overlay=overlay_state,
    )


@router.get("/flights/{flight_id}/gopro-camera")
def stream_flight_gopro_camera(flight_id: str, db: Session = Depends(get_db)) -> FileResponse:
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")
    camera_path = _flight_gopro_camera_path(db, flight)
    return FileResponse(path=camera_path, media_type="video/mp4", content_disposition_type="inline")


@router.get("/flights/{flight_id}/gopro-camera/thumbnail")
def get_flight_gopro_camera_thumbnail(
    flight_id: str, db: Session = Depends(get_db)
) -> FileResponse:
    """Return a thumbnail for the flight GoPro camera video."""
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")
    camera_path = _flight_gopro_camera_path(db, flight)
    return _video_thumbnail_response(camera_path)


@router.get("/flights/{flight_id}/gopro-camera/preview")
def stream_flight_gopro_camera_preview(
    flight_id: str,
    target_end_seconds: float | None = Query(None, ge=0),
    db: Session = Depends(get_db),
) -> FileResponse:
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")
    camera_path = _flight_gopro_camera_path(db, flight)
    db.close()
    preview_state = gopro_preview_proxy.get_preview_state(camera_path, target_end_seconds)
    preview_path = gopro_preview_proxy.preview_path(camera_path)
    video_path = (
        preview_path
        if (
            target_end_seconds is not None
            and preview_state.available_duration_seconds > 0
            and preview_path.is_file()
        )
        else camera_path
    )
    return FileResponse(
        path=video_path,
        media_type="video/mp4",
        content_disposition_type="inline",
        headers={"Cache-Control": "no-store"},
    )


@router.post(
    "/flights/{flight_id}/gopro-camera/preview",
    response_model=GoproPreviewState,
)
def generate_flight_gopro_camera_preview(
    flight_id: str,
    request: GoproPreviewRequest,
    db: Session = Depends(get_db),
) -> GoproPreviewState:
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")
    if request.duration_seconds > config.GOPRO_PREVIEW_MAX_SECONDS:
        raise HTTPException(
            status_code=422,
            detail=f"Preview duration must not exceed {config.GOPRO_PREVIEW_MAX_SECONDS} seconds",
        )
    camera_path = _flight_gopro_camera_path(db, flight)
    return GoproPreviewState.model_validate(
        asdict(
            gopro_preview_proxy.request_preview(
                camera_path, request.duration_seconds, request.target_end_seconds
            )
        )
    )


@router.post(
    "/flights/{flight_id}/gopro-camera",
)
async def upload_flight_gopro_camera(
    flight_id: str,
    video_file: UploadFile = File(...),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    """Store the onboard camera video for a flight before overlay setup."""
    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")
    input_dir = _gopro_overlay_flight_directory(db, flight)
    await save_uploaded_file(video_file, input_dir / "camera.mp4", {".mp4", ".mov", ".m4v"})
    return {"filename": "camera.mp4"}


@router.post(
    "/flights/{flight_id}/gopro-overlay",
    response_model=GoproOverlayJob,
)
@_map_async_deployment_drain_rejection
async def create_flight_gopro_overlay_job(
    flight_id: str,
    video_file: UploadFile | None = File(None),
    gpx_file: UploadFile | None = File(None),
    osv_video_file: UploadFile | None = File(None),
    video_path: str | None = Form(None),
    gpx_path: str | None = Form(None),
    pip_path: str | None = Form(None),
    output_dir: str | None = Form(None),
    layout_id: str | None = Form(None),
    output_filename: str | None = Form(None),
    output_resolution: Literal["1080p", "4k"] = Form("4k"),
    gpx_offset: float = Form(0.0),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> GoproOverlayJob:
    """Create a GoPro overlay render job from provided media and the flight GPX fallback."""
    _validate_gpx_offset(gpx_offset)
    dependencies = check_gopro_overlay_dependencies()
    missing = [
        name for name, available in dependencies.items() if not available and name != "ffmpeg_vaapi"
    ]
    if missing:
        raise HTTPException(
            status_code=503,
            detail=f"Missing GoPro overlay dependencies: {', '.join(missing)}",
        )

    flight = db.query(Flight).filter(Flight.id == flight_id).first()
    if not flight:
        raise HTTPException(status_code=404, detail="Flight not found")
    _require_gopro_overlay_offset(flight)
    _require_ready_gopro_overlay_layer(flight)

    title = flight.title or flight.name or flight.id
    input_dir = _gopro_overlay_flight_directory(db, flight)
    use_input_output_dir = not output_dir or not output_dir.strip()

    try:
        resolved_output_dir = (
            str(input_dir)
            if use_input_output_dir
            else str(_resolve_gopro_paragliding_path(output_dir))
        )
        generated_video_path = _resolve_flight_file_path(flight.video_file_path)
        if generated_video_path and not generated_video_path.exists():
            generated_video_path = None
        resolved_video_path = _resolve_gopro_paragliding_path(video_path)
        resolved_gpx_path = _resolve_gopro_paragliding_path(gpx_path)
        resolved_pip_path = _resolve_gopro_paragliding_path(pip_path)
        auto_video_path = input_dir / "camera.mp4"
        auto_gpx_path = first_matching_file(input_dir, "Zepp*.gpx")
        previous_overlay_path = _resolve_flight_file_path(flight.gopro_overlay_file_path)
        auto_pip_path = latest_matching_file(
            input_dir,
            "flight*.mp4",
            (previous_overlay_path,) if previous_overlay_path else (),
        )
        auto_osv_paths = _matching_files_by_mtime(input_dir, "*.osv")
        logger.info(
            "GoPro overlay auto inputs for flight %s in %s: camera=%s, gpx=%s, pip=%s, osv=%s",
            flight_id,
            input_dir,
            auto_video_path if auto_video_path.exists() else None,
            auto_gpx_path,
            auto_pip_path,
            [str(path) for path in auto_osv_paths],
        )
        if not resolved_video_path and auto_video_path.exists():
            resolved_video_path = auto_video_path
        fallback_gpx_path = resolved_gpx_path or auto_gpx_path or _flight_source_gpx_path(flight)
        fallback_pip_path = resolved_pip_path or auto_pip_path or generated_video_path
        gpx_file_for_job = gpx_file
        pin_overlay_inputs = bool(auto_osv_paths)

        if resolved_video_path:
            if not resolved_video_path.exists():
                raise HTTPException(status_code=400, detail="GoPro camera video file not found")
            if not fallback_gpx_path or not fallback_gpx_path.exists():
                raise HTTPException(status_code=400, detail="Flight has no GPX file")
            if not fallback_pip_path or not fallback_pip_path.exists():
                raise HTTPException(
                    status_code=400,
                    detail="Generate the flight video before creating the GoPro overlay",
                )
            resolved_output_filename = output_filename or f"{title}-{output_resolution}.mp4"
            job = await asyncio.to_thread(
                create_gopro_overlay_job_from_paths,
                video_path=resolved_video_path,
                gpx_path=fallback_gpx_path,
                pip_path=fallback_pip_path,
                layout_id=layout_id,
                output_filename=resolved_output_filename,
                output_resolution=output_resolution,
                output_dir=resolved_output_dir,
                gpx_offset=gpx_offset,
                flight_id=flight.id,
            )
            _mark_flight_gopro_overlay_job(db, flight, job, gpx_offset=gpx_offset)
            operation = _ensure_job_operation(
                db,
                user_id=user.id,
                source_kind="gopro_overlay",
                source_id=str(job["job_id"]),
                operation_type="gopro_overlay",
                title_key="operations.goproOverlay",
                steps=["prepare", "render", "finalize"],
                can_cancel=True,
                can_retry=True,
            )
            return _with_gopro_overlay_job_token({**job, "operation_id": operation.id})

        if not video_file or not video_file.filename:
            raise HTTPException(status_code=400, detail="GoPro camera video is required")
        if (not gpx_file or not gpx_file.filename) and (
            not fallback_gpx_path or not fallback_gpx_path.exists()
        ):
            raise HTTPException(status_code=400, detail="Flight has no GPX file")
        if (not osv_video_file or not osv_video_file.filename) and (
            not fallback_pip_path or not fallback_pip_path.exists()
        ):
            raise HTTPException(
                status_code=400,
                detail="Generate the flight video before creating the GoPro overlay",
            )

        resolved_output_filename = output_filename or f"{title}-{output_resolution}.mp4"
        job = await create_gopro_overlay_job(
            video_file=video_file,
            gpx_file=gpx_file_for_job,
            fallback_gpx_path=fallback_gpx_path,
            fallback_pip_path=fallback_pip_path,
            pip_file=osv_video_file,
            layout_id=layout_id,
            output_filename=resolved_output_filename,
            output_resolution=output_resolution,
            output_dir=resolved_output_dir,
            pin_inputs=pin_overlay_inputs,
            gpx_offset=gpx_offset,
            flight_id=flight.id,
        )
        _mark_flight_gopro_overlay_job(db, flight, job, gpx_offset=gpx_offset)
        operation = _ensure_job_operation(
            db,
            user_id=user.id,
            source_kind="gopro_overlay",
            source_id=str(job["job_id"]),
            operation_type="gopro_overlay",
            title_key="operations.goproOverlay",
            steps=["prepare", "render", "finalize"],
            can_cancel=True,
            can_retry=True,
        )
        return _with_gopro_overlay_job_token({**job, "operation_id": operation.id})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get(
    "/gopro-overlays/layouts",
    response_model=GoproOverlayLayoutsResponse,
)
def get_gopro_overlay_layouts(
    width: int | None = None,
    height: int | None = None,
) -> GoproOverlayLayoutsResponse:
    """List parapente layouts and mark the best match for an optional resolution."""
    return {"layouts": list_gopro_overlay_layouts(video_width=width, video_height=height)}


@router.post(
    "/gopro-overlays/probe",
    response_model=GoproOverlayProbeResponse,
)
async def probe_gopro_overlay_video(
    video_file: UploadFile = File(...),
) -> GoproOverlayProbeResponse:
    """Probe an uploaded video resolution without starting a render job."""
    temp_path = Path("/tmp/dashboard-parapente/gopro-overlays/probe") / f"{uuid.uuid4()}.mp4"
    try:
        saved_path = await save_uploaded_file(video_file, temp_path, {".mp4", ".mov", ".m4v"})
        width, height = await asyncio.to_thread(probe_video_resolution, saved_path)
        layouts = list_gopro_overlay_layouts(video_width=width, video_height=height)
        return {"width": width, "height": height, "layouts": layouts}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        if temp_path.exists():
            temp_path.unlink()


@router.post(
    "/gopro-overlays/jobs",
    response_model=GoproOverlayJob,
)
@_map_async_deployment_drain_rejection
async def create_gopro_overlay_render_job(
    video_file: UploadFile = File(...),
    gpx_file: UploadFile = File(...),
    pip_file: UploadFile | None = File(None),
    layout_id: str | None = Form(None),
    output_filename: str | None = Form(None),
    output_resolution: Literal["1080p", "4k"] = Form("4k"),
    gpx_offset: float = Form(0.0),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> GoproOverlayJob:
    """Create a GoPro overlay render job from uploaded video, GPX, and optional PIP video."""
    _validate_gpx_offset(gpx_offset)
    dependencies = check_gopro_overlay_dependencies()
    missing = [
        name for name, available in dependencies.items() if not available and name != "ffmpeg_vaapi"
    ]
    if missing:
        raise HTTPException(
            status_code=503,
            detail=f"Missing GoPro overlay dependencies: {', '.join(missing)}",
        )

    try:
        job = await create_gopro_overlay_job(
            video_file=video_file,
            gpx_file=gpx_file,
            pip_file=pip_file,
            layout_id=layout_id,
            output_filename=output_filename,
            output_resolution=output_resolution,
            gpx_offset=gpx_offset,
        )
        operation = _ensure_job_operation(
            db,
            user_id=user.id,
            source_kind="gopro_overlay",
            source_id=str(job["job_id"]),
            operation_type="gopro_overlay",
            title_key="operations.goproOverlay",
            steps=["prepare", "render", "finalize"],
            can_cancel=True,
            can_retry=True,
        )
        return _with_gopro_overlay_job_token({**job, "operation_id": operation.id})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get(
    "/gopro-overlays/jobs/{job_id}/status",
    response_model=GoproOverlayJob,
)
def get_gopro_overlay_render_job_status(job_id: str) -> GoproOverlayJob:
    """Get current GoPro overlay render status."""
    job = get_gopro_overlay_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="GoPro overlay job not found")
    return job


@router.get("/gopro-overlays/jobs/{job_id}/stream")
async def stream_gopro_overlay_render_job_status(
    job_id: str,
    request: Request,
) -> StreamingResponse:
    """Stream GoPro overlay render status as Server-Sent Events."""
    if not get_gopro_overlay_job(job_id):
        raise HTTPException(status_code=404, detail="GoPro overlay job not found")
    return StreamingResponse(
        stream_gopro_overlay_job(job_id, request.is_disconnected),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.delete(
    "/gopro-overlays/jobs/{job_id}/cancel",
    response_model=GoproOverlayCancelResponse,
)
def cancel_gopro_overlay_render_job(job_id: str) -> GoproOverlayCancelResponse:
    """Cancel a running GoPro overlay render job."""
    if not cancel_gopro_overlay_job(job_id):
        raise HTTPException(status_code=404, detail="GoPro overlay job not found")
    return {"job_id": job_id, "message": "GoPro overlay job cancelled"}


@router.get("/gopro-overlays/jobs/{job_id}/download")
def download_gopro_overlay_render_job(
    job_id: str,
    browser_preview: bool = Query(False),
) -> FileResponse:
    """Download the completed GoPro overlay video."""
    job = get_gopro_overlay_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="GoPro overlay job not found")

    output_path = gopro_overlay_output_path(job_id)
    if not output_path:
        raise HTTPException(status_code=400, detail="GoPro overlay video is not ready")

    preview_path = (
        gopro_overlay_browser_preview_path(output_path) if browser_preview else output_path
    )
    media_type = {
        ".mov": "video/quicktime",
        ".webm": "video/webm",
        ".mp4": "video/mp4",
    }.get(preview_path.suffix.lower(), "application/octet-stream")
    return FileResponse(
        path=preview_path,
        media_type=media_type,
        filename=preview_path.name,
        content_disposition_type="inline",
        headers={"Cache-Control": "no-store"} if browser_preview else None,
    )


@router.get("/gopro-overlays/jobs/{job_id}/thumbnail")
def get_gopro_overlay_render_job_thumbnail(job_id: str) -> FileResponse:
    """Return a thumbnail for a completed GoPro overlay job."""
    job = get_gopro_overlay_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="GoPro overlay job not found")

    output_path = gopro_overlay_output_path(job_id)
    if not output_path:
        raise HTTPException(status_code=400, detail="GoPro overlay video is not ready")
    return _video_thumbnail_response(output_path)


@router.delete("/gopro-overlays/jobs/{job_id}")
def delete_gopro_overlay_render_job(job_id: str):
    """Delete a terminal GoPro overlay job and every file owned by that job."""
    result = delete_gopro_overlay_job(job_id)
    if result is None:
        raise HTTPException(status_code=404, detail="GoPro overlay job not found")
    if result.get("error") == "active":
        raise HTTPException(status_code=400, detail="Cannot delete an active overlay")
    if result.get("errors"):
        logger.error("Failed to delete GoPro overlay job %s: %s", job_id, result["errors"])
        raise HTTPException(status_code=500, detail="Unable to delete overlay files")
    return {
        "job_id": result["job_id"],
        "deleted": result["deleted"],
        "files_deleted": result["files_deleted"],
        "dirs_deleted": result["dirs_deleted"],
        "bytes_deleted": result["bytes_deleted"],
    }


@router.delete("/gopro-overlays/jobs/{job_id}/video")
def delete_gopro_overlay_render_output(job_id: str):
    """Delete the final GoPro overlay video for a terminal job."""
    result = delete_gopro_overlay_output(job_id)
    if result is None:
        raise HTTPException(status_code=404, detail="GoPro overlay job not found")
    if result.get("error") == "active":
        raise HTTPException(status_code=400, detail="Cannot delete video for an active overlay")
    if result.get("error") == "dir":
        raise HTTPException(status_code=400, detail="Overlay output path is not a file")
    if not result.get("deleted"):
        raise HTTPException(status_code=404, detail="GoPro overlay video file not found")

    return {
        "job_id": job_id,
        "deleted": True,
        "path": result.get("path"),
        "message": "GoPro overlay video file deleted",
    }


@public_router.get(
    "/job-access/gopro-overlays/jobs/{job_id}/status",
    response_model=GoproOverlayJob,
)
def get_gopro_overlay_status_with_job_token(job_id: str, request: Request) -> GoproOverlayJob:
    """Get GoPro overlay status with a scoped job token."""
    _require_job_token(request, purpose="gopro_overlay", job_id=job_id)
    return get_gopro_overlay_render_job_status(job_id)


@public_router.get("/job-access/gopro-overlays/jobs/{job_id}/stream")
async def stream_gopro_overlay_status_with_job_token(
    job_id: str,
    request: Request,
) -> StreamingResponse:
    """Stream GoPro overlay status with a scoped job token."""
    _require_job_token(request, purpose="gopro_overlay", job_id=job_id)
    return await stream_gopro_overlay_render_job_status(job_id, request)


@public_router.get("/job-access/gopro-overlays/jobs/{job_id}/download")
def download_gopro_overlay_with_job_token(
    job_id: str,
    request: Request,
    browser_preview: bool = Query(False),
) -> FileResponse:
    """Download a completed GoPro overlay with a scoped job token."""
    _require_job_token(request, purpose="gopro_overlay", job_id=job_id)
    return download_gopro_overlay_render_job(job_id, browser_preview=browser_preview)


@public_router.delete(
    "/job-access/gopro-overlays/jobs/{job_id}/cancel",
    response_model=GoproOverlayCancelResponse,
)
def cancel_gopro_overlay_with_job_token(
    job_id: str,
    request: Request,
) -> GoproOverlayCancelResponse:
    """Cancel a GoPro overlay with a scoped job token."""
    _require_job_token(request, purpose="gopro_overlay", job_id=job_id)
    return cancel_gopro_overlay_render_job(job_id)


# ============================================================================
# WEATHER SOURCE CONFIGURATION ENDPOINTS
# ============================================================================


@router.get("/weather-sources", response_model=list[WeatherSourceConfigSchema])
def get_weather_sources(enabled_only: bool = False, db: Session = Depends(get_db)):
    """
    Get all configured weather sources

    Args:
        enabled_only: If True, return only enabled sources

    Returns:
        List of WeatherSourceConfig with stats
    """
    ensure_weather_source_configs(db)

    query = db.query(WeatherSourceConfig)

    if enabled_only:
        query = query.filter(WeatherSourceConfig.is_enabled)

    sources = query.order_by(WeatherSourceConfig.priority.desc()).all()

    logger.info(f"Retrieved {len(sources)} weather sources (enabled_only={enabled_only})")
    return sources


@router.get("/weather-sources/stats", response_model=WeatherSourceStats)
def get_weather_sources_stats(db: Session = Depends(get_db)):
    """
    Get global statistics for all weather sources

    Returns:
        WeatherSourceStats with aggregations
    """
    ensure_weather_source_configs(db)
    sources = db.query(WeatherSourceConfig).all()

    total = len(sources)
    active = sum(1 for s in sources if s.is_enabled)
    disabled = total - active
    with_errors = sum(1 for s in sources if s.status == "error")

    # Calculate global success rate
    total_success = sum(s.success_count for s in sources)
    total_errors = sum(s.error_count for s in sources)
    total_requests = total_success + total_errors
    global_success_rate = (total_success / total_requests * 100) if total_requests > 0 else 0.0

    # Calculate global average response time (only sources with data)
    response_times = [s.avg_response_time_ms for s in sources if s.avg_response_time_ms is not None]
    global_avg_time = int(sum(response_times) / len(response_times)) if response_times else None

    return WeatherSourceStats(
        total_sources=total,
        active_sources=active,
        disabled_sources=disabled,
        sources_with_errors=with_errors,
        global_success_rate=round(global_success_rate, 2),
        global_avg_response_time_ms=global_avg_time,
    )


@router.get("/weather-sources/{source_name}", response_model=WeatherSourceConfigSchema)
def get_weather_source(source_name: str, db: Session = Depends(get_db)):
    """
    Get a specific weather source by name

    Args:
        source_name: Source name (e.g., "open-meteo")

    Returns:
        WeatherSourceConfig

    Raises:
        404: Source not found
    """
    source = (
        db.query(WeatherSourceConfig).filter(WeatherSourceConfig.source_name == source_name).first()
    )

    if not source:
        raise HTTPException(status_code=404, detail=f"Weather source '{source_name}' not found")

    return source


@router.post("/weather-sources", response_model=WeatherSourceConfigSchema, status_code=201)
def create_weather_source(source_data: WeatherSourceConfigCreate, db: Session = Depends(get_db)):
    """
    Create a new weather source

    Args:
        source_data: Source configuration

    Returns:
        Created WeatherSourceConfig

    Raises:
        400: Source with this name already exists
        422: Validation error (missing API key if required, etc.)
    """
    # Check source_name uniqueness
    existing = (
        db.query(WeatherSourceConfig)
        .filter(WeatherSourceConfig.source_name == source_data.source_name)
        .first()
    )

    if existing:
        raise HTTPException(
            status_code=400, detail=f"Weather source '{source_data.source_name}' already exists"
        )

    # Create source
    new_source = WeatherSourceConfig(id=str(uuid.uuid4()), **source_data.model_dump())

    db.add(new_source)
    db.commit()
    db.refresh(new_source)

    logger.info(f"Created new weather source: {new_source.display_name} ({new_source.source_name})")
    return new_source


@router.patch("/weather-sources/{source_name}", response_model=WeatherSourceConfigSchema)
def update_weather_source(
    source_name: str, source_data: WeatherSourceConfigUpdate, db: Session = Depends(get_db)
):
    """
    Update weather source configuration

    Args:
        source_name: Source name
        source_data: Fields to update

    Returns:
        Updated WeatherSourceConfig

    Raises:
        404: Source not found
        400: Validation error (e.g., trying to disable last active source)
    """
    source = (
        db.query(WeatherSourceConfig).filter(WeatherSourceConfig.source_name == source_name).first()
    )

    if not source:
        raise HTTPException(status_code=404, detail=f"Weather source '{source_name}' not found")

    # Validation: At least 1 source must remain active
    if source_data.is_enabled is False:
        active_count = db.query(WeatherSourceConfig).filter(WeatherSourceConfig.is_enabled).count()

        if active_count <= 1:
            raise HTTPException(
                status_code=400,
                detail="Cannot disable the last active weather source. At least one source must remain enabled.",
            )

    # Apply updates
    update_data = source_data.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(source, field, value)

    source.updated_at = datetime.now(UTC).replace(tzinfo=None)

    db.commit()
    db.refresh(source)

    logger.info(f"Updated weather source '{source_name}': {list(update_data.keys())}")
    return source


@router.delete("/weather-sources/{source_name}", status_code=200)
def delete_weather_source(source_name: str, db: Session = Depends(get_db)):
    """
    Delete a weather source

    Args:
        source_name: Source name to delete

    Returns:
        { "success": true, "message": "..." }

    Raises:
        404: Source not found
        400: Cannot delete system source (default 5 sources)
        400: Cannot delete last source
    """
    source = (
        db.query(WeatherSourceConfig).filter(WeatherSourceConfig.source_name == source_name).first()
    )

    if not source:
        raise HTTPException(status_code=404, detail=f"Weather source '{source_name}' not found")

    # Protection: Cannot delete system sources
    from weather_sources import SYSTEM_WEATHER_SOURCE_NAMES

    if source_name in SYSTEM_WEATHER_SOURCE_NAMES:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot delete system weather source '{source_name}'. You can disable it instead.",
        )

    # Validation: At least 1 source must remain
    total_count = db.query(WeatherSourceConfig).count()
    if total_count <= 1:
        raise HTTPException(status_code=400, detail="Cannot delete the last weather source.")

    db.delete(source)
    db.commit()

    logger.info(f"Deleted weather source: {source_name}")
    return {"success": True, "message": f"Weather source '{source_name}' deleted successfully"}


@router.post("/weather-sources/{source_name}/test", response_model=WeatherSourceTestResult)
async def test_weather_source(
    source_name: str,
    lat: float = Query(..., ge=-90, le=90, description="Test latitude"),
    lon: float = Query(..., ge=-180, le=180, description="Test longitude"),
    db: Session = Depends(get_db),
):
    """
    Test a weather source in real-time

    Args:
        source_name: Source name to test
        lat: Test latitude (default: known site coordinates)
        lon: Test longitude

    Returns:
        WeatherSourceTestResult with success/failure, response time, sample data

    Raises:
        404: Source not found
        400: No fetch function available for this source
    """
    source = (
        db.query(WeatherSourceConfig).filter(WeatherSourceConfig.source_name == source_name).first()
    )

    if not source:
        raise HTTPException(status_code=404, detail=f"Weather source '{source_name}' not found")

    from weather_sources import get_weather_source_definition

    source_definition = get_weather_source_definition(source_name)
    if not source_definition:
        raise HTTPException(
            status_code=400, detail=f"No fetch function available for source '{source_name}'"
        )

    # Execute test
    import time

    start_time = time.time()

    try:
        result = await source_definition.fetch(
            lat,
            lon,
            site_name="Test Site",
            elevation_m=1000,
            api_key=source.api_key,
        )

        response_time_ms = int((time.time() - start_time) * 1000)

        if result["success"]:
            # Extract sample data (first hourly point)
            sample_data = None
            if result.get("data"):
                data = result["data"]
                if isinstance(data, dict):
                    # For structured APIs (open-meteo, weatherapi)
                    if "hourly" in data:
                        hourly = data["hourly"]
                        if isinstance(hourly, dict):
                            # Take first element of each array
                            sample_data = {
                                key: (val[0] if isinstance(val, list) and len(val) > 0 else val)
                                for key, val in list(hourly.items())[:5]  # First 5 fields
                            }
                    elif "forecast" in data:
                        # WeatherAPI structure
                        sample_data = {"preview": "Forecast data available"}

                elif isinstance(data, list) and len(data) > 0:
                    # For scrapers returning list (meteo-parapente, etc.)
                    sample_data = data[0] if data else None

            return WeatherSourceTestResult(
                success=True,
                response_time_ms=response_time_ms,
                error=None,
                sample_data=sample_data,
                tested_at=datetime.now(UTC).replace(tzinfo=None),
            )
        else:
            return WeatherSourceTestResult(
                success=False,
                response_time_ms=response_time_ms,
                error=result.get("error", "Unknown error"),
                sample_data=None,
                tested_at=datetime.now(UTC).replace(tzinfo=None),
            )

    except Exception as e:
        response_time_ms = int((time.time() - start_time) * 1000)
        logger.error(f"Test failed for source '{source_name}': {e}")

        return WeatherSourceTestResult(
            success=False,
            response_time_ms=response_time_ms,
            error=str(e),
            sample_data=None,
            tested_at=datetime.now(UTC).replace(tzinfo=None),
        )


# ============================================================================
# EMAGRAM (SOUNDING) ANALYSIS ENDPOINTS
# ============================================================================


_pending_emagram_analyses: set[str] = set()


async def _run_emagram_analysis_with_admission(**kwargs: Any) -> dict[str, Any]:
    from emagram_multi_source import generate_multi_source_emagram_for_spot

    with job_admission("emagram_analysis"):
        return await generate_multi_source_emagram_for_spot(**kwargs)


def _redact_emagram_failure_text(value: Any) -> str:
    text = str(value)
    for secret in [
        config.GROQ_API_KEY,
        config.OPENROUTER_API_KEY,
        config.GOOGLE_API_KEY,
        config.GITHUB_MODELS_API_KEY,
        config.HUGGINGFACE_API_KEY,
        config.CUSTOM_OPENAI_API_KEY,
    ]:
        if secret and len(secret) >= 6:
            text = text.replace(secret, "[redacted]")
    if len(text) > 1000:
        return f"{text[:1000]}..."
    return text


def _emagram_generation_failure_detail(result: dict[str, Any]) -> dict[str, Any]:
    error = _redact_emagram_failure_text(result.get("error", "Unknown error"))
    details = result.get("details")
    cause = None
    provider_errors = []
    if isinstance(details, dict):
        if details.get("error"):
            cause = _redact_emagram_failure_text(details["error"])
        if isinstance(details.get("provider_errors"), list):
            provider_errors = [
                _redact_emagram_failure_text(provider_error)
                for provider_error in details["provider_errors"]
            ]

    return {
        "message": f"Failed to generate emagram: {error}",
        "error": error,
        "cause": cause,
        "provider_errors": provider_errors,
        "analysis_id": result.get("analysis_id"),
    }


def _auto_emagram_analysis(
    site_id: str, day_index: int = 0, hour: int | None = None, locale: str | None = None
):
    """Background task: auto-trigger emagram analysis for a site."""
    import asyncio

    from database import get_db_context

    key = f"{site_id}:{day_index}:{hour}"
    if key in _pending_emagram_analyses:
        return
    _pending_emagram_analyses.add(key)
    try:
        with get_db_context() as db:
            result = asyncio.run(
                _run_emagram_analysis_with_admission(
                    site_id=site_id,
                    db=db,
                    day_index=day_index,
                    hour=hour,
                    locale=locale,
                )
            )
            if not result.get("success"):
                logger.warning(
                    "Auto emagram analysis ended in failure for %s day_index=%s hour=%s: %s",
                    site_id,
                    day_index,
                    hour,
                    result.get("error", "unknown error"),
                )
    except DeploymentDrainActive:
        logger.info("Skipped automatic emagram analysis while deployment is draining")
    except Exception as e:
        logger.error(
            f"Auto emagram analysis failed for {site_id} day_index={day_index} hour={hour}: {e}"
        )
    finally:
        _pending_emagram_analyses.discard(key)


@router.get("/emagram/latest", response_model=EmagramAnalysisSchema | None, tags=["Emagram"])
async def get_latest_emagram(
    site_id: str | None = Query(None, description="Site ID (preferred over lat/lon)"),
    user_lat: float | None = Query(None, description="User latitude"),
    user_lon: float | None = Query(None, description="User longitude"),
    day_index: int = Query(0, description="Day index (0=today, 1=tomorrow, ...)"),
    hour: int | None = Query(None, description="Specific hour (0-23) for hourly analysis"),
    locale: str | None = Query(None, description="Analysis language: fr or en"),
    max_distance_km: float = Query(200, description="Maximum station distance in km"),
    auto_analyze: bool = Query(False, description="Auto-trigger analysis if none found"),
    background_tasks: BackgroundTasks = BackgroundTasks(),
    db: Session = Depends(get_db),
):
    """
    Get most recent emagram analysis for a site or location.

    Supports two modes:
    - By site_id: looks up analyses for that specific site
    - By lat/lon: finds closest analysis within max_distance_km

    Args:
        site_id: Site ID to get emagram for (preferred)
        user_lat: User latitude (fallback if no site_id)
        user_lon: User longitude (fallback if no site_id)
        day_index: Day offset (0=today, 1=tomorrow, etc.)
        max_distance_km: Maximum acceptable station distance (default: 200km)
    """
    try:
        # Determine target coordinates
        if site_id:
            site = db.query(Site).filter(Site.id == site_id).first()
            if not site:
                raise HTTPException(status_code=404, detail="Site not found")
            if site.latitude is None or site.longitude is None:
                raise HTTPException(status_code=400, detail="Site has no coordinates configured")
            target_lat, target_lon = site.latitude, site.longitude
        elif user_lat is not None and user_lon is not None:
            target_lat, target_lon = user_lat, user_lon
        else:
            raise HTTPException(
                status_code=400, detail="Either site_id or user_lat/user_lon required"
            )

        # Filter by forecast target date
        target_date = (datetime.now(UTC).replace(tzinfo=None) + timedelta(days=day_index)).date()
        cutoff_time = get_emagram_cutoff_utc(db=db)

        analysis_filters = [
            EmagramAnalysis.forecast_date == target_date,
            EmagramAnalysis.analysis_status.in_(["completed", "partial"]),
            EmagramAnalysis.analysis_datetime >= cutoff_time,
        ]
        if hour is not None:
            analysis_filters.append(EmagramAnalysis.forecast_hour == hour)

        recent_analyses = (
            db.query(EmagramAnalysis)
            .filter(*analysis_filters)
            .order_by(EmagramAnalysis.analysis_datetime.desc())
            .all()
        )

        result = None

        if not recent_analyses:
            pass
        elif site_id:
            # If site_id provided, prefer multi-source analyses for that exact site.
            # Note: station_code stores site.id for multi-source (llm_vision) analyses,
            # but WMO codes for Wyoming analyses — only match multi-source here.
            for analysis in recent_analyses:
                if analysis.station_code == site_id and analysis.analysis_method == "llm_vision":
                    result = analysis
                    break

        else:
            # No site_id: filter by distance and find closest
            from scrapers.wyoming import haversine_distance

            min_distance = float("inf")
            for analysis in recent_analyses:
                if analysis.station_latitude is None or analysis.station_longitude is None:
                    continue
                dist = haversine_distance(
                    target_lat, target_lon, analysis.station_latitude, analysis.station_longitude
                )
                if dist <= max_distance_km and dist < min_distance:
                    min_distance = dist
                    result = analysis

        # If no usable analysis, check for recent failed ones to show the error
        if result is None and site_id:
            failed_filters = [
                EmagramAnalysis.forecast_date == target_date,
                EmagramAnalysis.station_code == site_id,
                EmagramAnalysis.analysis_method == "llm_vision",
                EmagramAnalysis.analysis_status == "failed",
                EmagramAnalysis.analysis_datetime >= cutoff_time,
            ]
            if hour is not None:
                failed_filters.append(EmagramAnalysis.forecast_hour == hour)

            failed_analysis = (
                db.query(EmagramAnalysis)
                .filter(*failed_filters)
                .order_by(EmagramAnalysis.analysis_datetime.desc())
                .first()
            )
            if failed_analysis:
                return failed_analysis

        # Auto-trigger analysis in background if no data found
        if result is None and auto_analyze and site_id:
            background_tasks.add_task(_auto_emagram_analysis, site_id, day_index, hour, locale)

        return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get latest emagram: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.get("/emagram/hours", tags=["Emagram"])
async def get_emagram_hours(
    site_id: str = Query(..., description="Site ID"),
    day_index: int = Query(0, description="Day index (0=today, 1=tomorrow, ...)"),
    db: Session = Depends(get_db),
):
    """
    Get available hourly emagram analyses for a site and day.
    Returns a list of hours with their scores, used to populate the hour slider.
    """
    try:
        target_date = (datetime.now(UTC).replace(tzinfo=None) + timedelta(days=day_index)).date()
        cutoff_time = get_emagram_cutoff_utc(db=db)

        analyses = (
            db.query(
                EmagramAnalysis.forecast_hour,
                EmagramAnalysis.score_volabilite,
                EmagramAnalysis.analysis_status,
                EmagramAnalysis.error_message,
                EmagramAnalysis.id,
                EmagramAnalysis.plafond_thermique_m,
                EmagramAnalysis.analysis_datetime,
            )
            .filter(
                EmagramAnalysis.station_code == site_id,
                EmagramAnalysis.forecast_date == target_date,
                EmagramAnalysis.forecast_hour.isnot(None),
                EmagramAnalysis.analysis_method == "llm_vision",
                EmagramAnalysis.analysis_datetime >= cutoff_time,
            )
            .order_by(EmagramAnalysis.forecast_hour, EmagramAnalysis.analysis_datetime.desc())
            .all()
        )

        # Deduplicate: keep only the most recent analysis per hour
        latest_by_hour: dict[int, Any] = {}
        for analysis in analyses:
            if analysis.forecast_hour not in latest_by_hour:
                latest_by_hour[analysis.forecast_hour] = analysis

        site = db.query(Site).filter(Site.id == site_id).first()
        if not site:
            raise HTTPException(status_code=404, detail="Site not found")
        if site.latitude is None or site.longitude is None:
            raise HTTPException(
                status_code=400,
                detail="Site has no coordinates configured",
            )

        # Build expected hour range (sunrise -> sunset), fallback to 07h-20h
        start_hour = 7
        end_hour = 20
        try:
            import weather_pipeline

            forecast = await asyncio.wait_for(
                weather_pipeline.get_normalized_forecast(
                    lat=site.latitude,
                    lon=site.longitude,
                    day_index=day_index,
                    db=db,
                ),
                timeout=8,
            )

            sunrise = forecast.get("sunrise")
            sunset = forecast.get("sunset")

            if sunrise:
                start_hour = int(str(sunrise).split(":", maxsplit=1)[0])
            if sunset:
                end_hour = int(str(sunset).split(":", maxsplit=1)[0])
        except Exception as e:
            logger.warning(
                "Failed to compute emagram hour range from sunrise/sunset for site %s day_index=%s: %s",
                site_id,
                day_index,
                e,
            )

        if end_hour < start_hour:
            start_hour, end_hour = 7, 20

        all_hours = sorted(set(range(start_hour, end_hour + 1)) | set(latest_by_hour.keys()))

        return {
            "site_id": site_id,
            "forecast_date": target_date.isoformat(),
            "hours": [
                {
                    "hour": hour,
                    "score": (
                        latest_by_hour[hour].score_volabilite if hour in latest_by_hour else None
                    ),
                    "ceiling_m": (
                        latest_by_hour[hour].plafond_thermique_m if hour in latest_by_hour else None
                    ),
                    "status": (
                        latest_by_hour[hour].analysis_status
                        if hour in latest_by_hour
                        else "pending"
                    ),
                    "error_message": (
                        latest_by_hour[hour].error_message if hour in latest_by_hour else None
                    ),
                    "id": (
                        latest_by_hour[hour].id
                        if hour in latest_by_hour
                        else f"pending:{site_id}:{target_date.isoformat()}:{hour}"
                    ),
                }
                for hour in all_hours
            ],
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get emagram hours: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.get("/emagram/history", response_model=list[EmagramAnalysisListItem], tags=["Emagram"])
async def get_emagram_history(
    user_lat: float = Query(..., description="User latitude"),
    user_lon: float = Query(..., description="User longitude"),
    days: int = Query(7, ge=1, le=30, description="Number of days of history"),
    max_distance_km: float = Query(200, description="Maximum station distance in km"),
    db: Session = Depends(get_db),
):
    """
    Get historical emagram analyses for user location

    Args:
        user_lat: User latitude
        user_lon: User longitude
        days: Number of days to look back (1-30, default: 7)
        max_distance_km: Maximum acceptable station distance

    Returns:
        List of emagram analyses, sorted by date descending

    Example:
        GET /api/emagram/history?user_lat=45.76&user_lon=4.84&days=7
    """
    try:
        cutoff_date = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=days)

        analyses = (
            db.query(EmagramAnalysis)
            .filter(
                EmagramAnalysis.analysis_datetime >= cutoff_date,
                EmagramAnalysis.analysis_status == "completed",
            )
            .order_by(EmagramAnalysis.analysis_datetime.desc())
            .all()
        )

        # Filter by distance
        from scrapers.wyoming import haversine_distance

        filtered_analyses = []
        for analysis in analyses:
            dist = haversine_distance(
                user_lat, user_lon, analysis.station_latitude, analysis.station_longitude
            )
            if dist <= max_distance_km:
                filtered_analyses.append(analysis)

        return filtered_analyses

    except Exception as e:
        logger.error(f"Failed to get emagram history: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.get("/emagram/export/csv")
async def export_emagram_csv(
    user_lat: float = Query(..., description="User latitude"),
    user_lon: float = Query(..., description="User longitude"),
    days: int = Query(30, ge=1, le=90, description="Number of days"),
    db: Session = Depends(get_db),
):
    """
    Export emagram analyses to CSV

    Args:
        user_lat: User latitude
        user_lon: User longitude
        days: Number of days to export (1-90, default: 30)

    Returns:
        CSV file download
    """
    try:
        import csv
        from io import StringIO

        from fastapi.responses import StreamingResponse

        cutoff_date = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=days)

        analyses = (
            db.query(EmagramAnalysis)
            .filter(
                EmagramAnalysis.analysis_datetime >= cutoff_date,
                EmagramAnalysis.analysis_status == "completed",
            )
            .order_by(EmagramAnalysis.analysis_datetime.desc())
            .all()
        )

        # Filter by distance
        from scrapers.wyoming import haversine_distance

        output = StringIO()
        writer = csv.writer(output)

        # Header
        writer.writerow(
            [
                "Date",
                "Heure",
                "Station",
                "Distance (km)",
                "Score",
                "Plafond (m)",
                "Force (m/s)",
                "CAPE (J/kg)",
                "Stabilité",
                "Cisaillement",
                "Risque Orage",
                "Heures Début",
                "Heures Fin",
                "Total Heures",
                "LCL (m)",
                "LFC (m)",
                "Lifted Index",
                "Méthode",
                "LLM Provider",
            ]
        )

        # Data
        for analysis in analyses:
            dist = haversine_distance(
                user_lat, user_lon, analysis.station_latitude, analysis.station_longitude
            )

            if dist > 200:  # Skip distant stations
                continue

            writer.writerow(
                [
                    analysis.analysis_date.strftime("%Y-%m-%d"),
                    analysis.analysis_time.strftime("%H:%M"),
                    analysis.station_name,
                    round(dist, 1),
                    analysis.score_volabilite or "",
                    analysis.plafond_thermique_m or "",
                    round(analysis.force_thermique_ms, 1) if analysis.force_thermique_ms else "",
                    round(analysis.cape_jkg, 0) if analysis.cape_jkg else "",
                    analysis.stabilite_atmospherique or "",
                    analysis.cisaillement_vent or "",
                    analysis.risque_orage or "",
                    (
                        analysis.heure_debut_thermiques.strftime("%H:%M")
                        if analysis.heure_debut_thermiques
                        else ""
                    ),
                    (
                        analysis.heure_fin_thermiques.strftime("%H:%M")
                        if analysis.heure_fin_thermiques
                        else ""
                    ),
                    analysis.heures_volables_total or "",
                    analysis.lcl_m or "",
                    analysis.lfc_m or "",
                    round(analysis.lifted_index, 1) if analysis.lifted_index else "",
                    analysis.analysis_method,
                    analysis.llm_provider or "",
                ]
            )

        output.seek(0)

        return StreamingResponse(
            iter([output.getvalue()]),
            media_type="text/csv",
            headers={
                "Content-Disposition": f"attachment; filename=emagram_export_{datetime.now().strftime('%Y%m%d')}.csv"
            },
        )

    except Exception as e:
        logger.error(f"Failed to export CSV: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.post("/emagram/analyze", response_model=EmagramAnalysisSchema, tags=["Emagram"])
@_map_async_deployment_drain_rejection
async def trigger_emagram_analysis(
    request: EmagramTriggerRequest,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Trigger multi-source emagram analysis for closest spot

    This endpoint finds the closest paragliding spot to the given coordinates
    and generates a complete multi-source emagram analysis using:
    - Screenshots from Meteo-Parapente, TopMeteo, and Windy
    - AI analysis with Google Gemini Vision

    Args:
        request: EmagramTriggerRequest with user coordinates

    Returns:
        Complete emagram analysis with multi-source data

    Example:
        POST /api/emagram/analyze
        {
          "user_latitude": 47.1944,
          "user_longitude": 5.9896,
          "force_refresh": false
        }
    """
    operation = OperationReporter.create(
        db,
        user_id=user.id,
        operation_type="emagram_analysis",
        title_key="operations.emagramAnalysis",
        steps=["find_site", "check_cache", "generate", "finalize"],
        can_retry=False,
    )
    operation.start()
    operation.start_step("find_site")
    try:
        # Step 1: Find target site
        if request.site_id:
            closest_site = db.query(Site).filter(Site.id == request.site_id).first()
            if not closest_site:
                raise HTTPException(status_code=404, detail="Site not found")
            logger.info(f"Using site directly: {closest_site.name} ({closest_site.id})")
        elif request.user_latitude is not None and request.user_longitude is not None:
            logger.info(
                f"Finding closest site to ({request.user_latitude}, {request.user_longitude})"
            )
            from spots.distance import haversine_distance as hav_dist

            sites = (
                db.query(Site).filter(Site.latitude.isnot(None), Site.longitude.isnot(None)).all()
            )
            if not sites:
                raise HTTPException(
                    status_code=404,
                    detail="No paragliding sites found in database.",
                )

            closest_site = None
            min_distance = float("inf")
            for site in sites:
                distance = hav_dist(
                    request.user_latitude, request.user_longitude, site.latitude, site.longitude
                )
                if distance < min_distance:
                    min_distance = distance
                    closest_site = site

            logger.info(
                f"Closest site: {closest_site.name} ({closest_site.id}) at {min_distance:.1f}km"
            )
        else:
            raise HTTPException(
                status_code=400,
                detail="Either site_id or user_latitude/user_longitude required",
            )

        operation.complete_step("find_site", closest_site.name)
        operation.start_step("check_cache")

        # Step 2: Check for recent analysis (unless force_refresh)
        forecast_date = (
            datetime.now(UTC).replace(tzinfo=None) + timedelta(days=request.day_index)
        ).date()
        cutoff_time = None if request.force_refresh else get_emagram_cutoff_utc(db=db)

        # Step 2a: If no specific hour, trigger hourly batch in background
        if request.hour is None and not request.force_refresh:
            # Check if any hourly analyses exist already
            existing_count = (
                db.query(EmagramAnalysis)
                .filter(
                    EmagramAnalysis.station_code == closest_site.id,
                    EmagramAnalysis.analysis_method == "llm_vision",
                    EmagramAnalysis.analysis_datetime >= cutoff_time,
                    EmagramAnalysis.analysis_status.in_(["completed", "partial"]),
                    EmagramAnalysis.forecast_date == forecast_date,
                )
                .count()
            )
            if existing_count > 0:
                # Return the most recent one
                existing = (
                    db.query(EmagramAnalysis)
                    .filter(
                        EmagramAnalysis.station_code == closest_site.id,
                        EmagramAnalysis.analysis_method == "llm_vision",
                        EmagramAnalysis.analysis_datetime >= cutoff_time,
                        EmagramAnalysis.analysis_status.in_(["completed", "partial"]),
                        EmagramAnalysis.forecast_date == forecast_date,
                    )
                    .order_by(EmagramAnalysis.analysis_datetime.desc())
                    .first()
                )
                if existing:
                    await _cache_emagram_analysis_marker(
                        closest_site, existing, forecast_date, request.hour, db=db
                    )
                    operation.complete_step("check_cache", "Résultat en cache")
                    operation.complete({"analysis_id": existing.id})
                return existing

        # Step 2b: Check cache for specific hour
        if request.hour is not None and not request.force_refresh:
            cache_filters = [
                EmagramAnalysis.station_code == closest_site.id,
                EmagramAnalysis.analysis_method == "llm_vision",
                EmagramAnalysis.analysis_datetime >= cutoff_time,
                EmagramAnalysis.analysis_status.in_(["completed", "partial"]),
                EmagramAnalysis.forecast_date == forecast_date,
                EmagramAnalysis.forecast_hour == request.hour,
            ]
            existing = (
                db.query(EmagramAnalysis)
                .filter(*cache_filters)
                .order_by(EmagramAnalysis.analysis_datetime.desc())
                .first()
            )
            if existing:
                logger.info(
                    f"Returning cached emagram for hour {request.hour} from {existing.analysis_datetime}"
                )
                await _cache_emagram_analysis_marker(
                    closest_site, existing, forecast_date, request.hour, db=db
                )
                operation.complete_step("check_cache", "Résultat en cache")
                operation.complete({"analysis_id": existing.id})
                return existing

        # Step 3: Generate new analysis
        logger.info(f"Generating emagram for {closest_site.name} (hour={request.hour})...")
        operation.complete_step("check_cache")
        operation.start_step("generate")

        result = await _run_emagram_analysis_with_admission(
            site_id=closest_site.id,
            db=db,
            force_refresh=request.force_refresh,
            day_index=request.day_index,
            hour=request.hour,
            locale=request.locale,
        )

        if not result.get("success"):
            raise HTTPException(
                status_code=503,
                detail=_emagram_generation_failure_detail(result),
            )

        # Fetch the saved analysis from database
        analysis = (
            db.query(EmagramAnalysis).filter(EmagramAnalysis.id == result["analysis_id"]).first()
        )

        if not analysis:
            raise HTTPException(
                status_code=500, detail="Analysis completed but not found in database"
            )

        logger.info(f"Multi-source emagram complete: {analysis.id}")
        await _cache_emagram_analysis_marker(
            closest_site, analysis, forecast_date, request.hour, db=db
        )
        operation.complete_step("generate")
        operation.start_step("finalize")
        operation.complete_step("finalize")
        operation.complete({"analysis_id": analysis.id})

        return analysis

    except DeploymentDrainActive:
        operation.fail("Le déploiement est en cours")
        raise
    except HTTPException:
        operation.fail("La demande d’analyse n’a pas pu aboutir")
        raise
    except Exception as e:
        db.rollback()
        operation.fail(str(e))
        logger.error(f"Failed to trigger emagram analysis: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e)) from e


# ============================================================================
# MULTI-SOURCE EMAGRAM ENDPOINTS
# ============================================================================


@router.get("/emagram/spot/{site_id}/latest", tags=["Emagram"])
async def get_latest_emagram_for_spot(site_id: str, db: Session = Depends(get_db)):
    """
    Get latest multi-source emagram analysis for a specific spot

    Returns analysis from configured freshness window if available

    Example:
        GET /api/emagram/spot/arguel/latest

    Returns:
        {
            "success": True,
            "analysis_id": "uuid",
            "spot_name": "Arguel",
            "last_update": "2024-03-07T20:15:00",
            "external_links": [
                {"source": "meteo-parapente", "url": "https://..."},
                {"source": "topmeteo", "url": "https://..."},
                {"source": "windy", "url": "https://..."}
            ],
            "analysis": {
                "plafond_thermique_m": 2800,
                "force_thermique_ms": 2.5,
                "score_volabilite": 75,
                ...
            },
            "sources_count": 3,
            "sources_agreement": "high",
            "next_update": "2024-03-07T23:15:00"
        }
    """
    from emagram_multi_source import emagram_analysis_to_dict

    # Find most recent analysis for this site within freshness window
    cutoff_time = get_emagram_cutoff_utc(db=db)

    emagram = (
        db.query(EmagramAnalysis)
        .filter(
            EmagramAnalysis.station_code == site_id,
            EmagramAnalysis.analysis_method == "llm_vision",
            EmagramAnalysis.analysis_datetime >= cutoff_time,
            EmagramAnalysis.analysis_status == "completed",
        )
        .order_by(EmagramAnalysis.analysis_datetime.desc())
        .first()
    )

    if not emagram:
        raise HTTPException(
            status_code=404,
            detail=f"No recent emagram analysis found for spot {site_id}. Try refreshing.",
        )

    return emagram_analysis_to_dict(emagram, db=db)


@router.post("/emagram/spot/{site_id}/refresh", tags=["Emagram"])
@_map_async_deployment_drain_rejection
async def refresh_emagram_for_spot(
    site_id: str, background_tasks: BackgroundTasks, db: Session = Depends(get_db)
):
    """
    Trigger immediate refresh of multi-source emagram for a spot

    Runs in background to avoid timeout

    Example:
        POST /api/emagram/spot/arguel/refresh

    Returns:
        {
            "status": "refreshing",
            "message": "Emagram refresh started for Arguel",
            "estimated_time_seconds": 30
        }
    """
    # Verify site exists
    site = db.query(Site).filter(Site.id == site_id).first()
    if not site:
        raise HTTPException(status_code=404, detail=f"Site {site_id} not found")

    # Add background task
    with job_admission("emagram_refresh_enqueue"):
        background_tasks.add_task(
            _run_emagram_analysis_with_admission,
            site_id=site_id,
            db=db,
            force_refresh=True,
        )

    logger.info(f"🔄 Emagram refresh triggered for {site.name}")

    return {
        "status": "refreshing",
        "message": f"Emagram refresh started for {site.name}",
        "spot_id": site_id,
        "estimated_time_seconds": 30,
    }


@router.get("/emagram/spots/all", tags=["Emagram"])
async def get_all_spots_latest_emagrammes(db: Session = Depends(get_db)):
    """
    Get latest emagram analysis for all spots

    Useful for overview/dashboard

    Returns:
        {
            "spots": [
                {
                    "spot_id": "arguel",
                    "spot_name": "Arguel",
                    "last_update": "2024-03-07T20:15:00",
                    "score_volabilite": 75,
                    "sources_agreement": "high"
                },
                ...
            ],
            "total_spots": 6,
            "updated_count": 5
        }
    """
    cutoff_time = get_emagram_cutoff_utc(db=db)

    # Get all sites with recent emagram
    sites = db.query(Site).all()

    spots_data = []
    for site in sites:
        emagram = (
            db.query(EmagramAnalysis)
            .filter(
                EmagramAnalysis.station_code == site.id,
                EmagramAnalysis.analysis_method == "llm_vision",
                EmagramAnalysis.analysis_datetime >= cutoff_time,
                EmagramAnalysis.analysis_status == "completed",
            )
            .order_by(EmagramAnalysis.analysis_datetime.desc())
            .first()
        )

        if emagram:
            spots_data.append(
                {
                    "spot_id": site.id,
                    "spot_name": site.name,
                    "last_update": emagram.analysis_datetime.isoformat(),
                    "score_volabilite": emagram.score_volabilite,
                    "plafond_thermique_m": emagram.plafond_thermique_m,
                    "force_thermique_ms": emagram.force_thermique_ms,
                    "sources_agreement": emagram.sources_agreement,
                    "sources_count": emagram.sources_count,
                }
            )

    return {"spots": spots_data, "total_spots": len(sites), "updated_count": len(spots_data)}


@router.get("/emagram/screenshot/{analysis_id}/{source}", tags=["Emagram"])
async def get_emagram_screenshot(analysis_id: str, source: str, db: Session = Depends(get_db)):
    """
    Serve emagram screenshot image file

    Args:
        analysis_id: EmagramAnalysis ID
        source: Screenshot source name (meteo-parapente, topmeteo, windy)

    Returns:
        PNG image file

    Example:
        GET /api/emagram/screenshot/abc123.../meteo-parapente
    """
    import json
    from pathlib import Path

    # Find the analysis record
    emagram = db.query(EmagramAnalysis).filter(EmagramAnalysis.id == analysis_id).first()

    if not emagram:
        raise HTTPException(status_code=404, detail=f"Emagram analysis {analysis_id} not found")

    if not emagram.screenshot_paths:
        raise HTTPException(status_code=404, detail="No screenshots available for this analysis")

    # Parse screenshot paths JSON
    try:
        screenshot_paths = json.loads(emagram.screenshot_paths)
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=500, detail="Invalid screenshot paths data") from e

    # Get the requested screenshot path
    image_path = screenshot_paths.get(source)

    if not image_path:
        available_sources = list(screenshot_paths.keys())
        raise HTTPException(
            status_code=404,
            detail=f"Screenshot source '{source}' not found. Available: {available_sources}",
        )

    # Check if file exists
    image_file = Path(image_path)
    if not image_file.exists():
        regenerated_path = await _regenerate_emagram_screenshot(
            db=db,
            emagram=emagram,
            source=source,
        )
        if regenerated_path is None or not regenerated_path.exists():
            raise HTTPException(status_code=404, detail=f"Screenshot file not found: {image_path}")
        image_file = regenerated_path

    # Serve the image
    return FileResponse(
        path=str(image_file),
        media_type="image/png",
        filename=f"emagram_{source}_{analysis_id[:8]}.png",
    )


async def _regenerate_emagram_screenshot(
    db: Session,
    emagram: EmagramAnalysis,
    source: str,
) -> Path | None:
    """Regenerate a missing emagram screenshot on demand."""

    if emagram.station_latitude is None or emagram.station_longitude is None:
        return None
    if emagram.forecast_date is None:
        return None

    from scrapers.emagram_screenshots import (
        screenshot_meteo_parapente,
        screenshot_meteociel_emagram,
        screenshot_topmeteo,
    )

    day_index = (emagram.forecast_date - datetime.now(UTC).replace(tzinfo=None).date()).days
    hour = emagram.forecast_hour
    if day_index < 0:
        return None

    if source == "meteo-parapente":
        screenshot_result = await screenshot_meteo_parapente(
            emagram.station_latitude,
            emagram.station_longitude,
            emagram.station_name,
            day_index=day_index,
            hour=hour,
        )
    elif source == "meteociel":
        screenshot_result = await screenshot_meteociel_emagram(
            emagram.station_latitude,
            emagram.station_longitude,
            emagram.station_name,
            day_index=day_index,
            hour=hour,
        )
    elif source == "topmeteo":
        screenshot_result = await screenshot_topmeteo(
            emagram.station_latitude,
            emagram.station_longitude,
            emagram.station_name,
        )
    else:
        return None

    if not screenshot_result.get("success"):
        return None

    image_path = screenshot_result.get("image_path")
    if not image_path:
        return None
    regenerated_path = Path(image_path)
    if not regenerated_path.exists():
        logger.warning(
            "Regenerated emagram screenshot missing on disk (analysis=%s, source=%s, path=%s)",
            emagram.id,
            source,
            image_path,
        )
        return None

    try:
        screenshot_paths = json.loads(emagram.screenshot_paths or "{}")
    except json.JSONDecodeError:
        screenshot_paths = {}
    screenshot_paths[source] = str(regenerated_path)
    emagram.screenshot_paths = json.dumps(screenshot_paths, ensure_ascii=False)
    db.commit()
    db.refresh(emagram)

    return regenerated_path


# ============================================================================
# ADMIN ENDPOINTS
# ============================================================================


@router.post("/admin/clear-emagram-cache")
async def clear_emagram_cache(db: Session = Depends(get_db)):
    """
    Clear all emagram cache (database + Redis)
    Use this to fix stuck/old analyses

    Note: This is different from /admin/clear-cache which only clears Redis.
    This endpoint also deletes emagram analyses from the database.
    """
    try:
        # 1. Delete all emagram analyses from database
        deleted_count = db.query(EmagramAnalysis).delete()
        db.commit()

        # 2. Clear only emagram cache keys
        try:
            from cache import get_redis

            redis_client = await get_redis()

            keys_to_clear: list[str] = []
            async for key in redis_client.scan_iter(match="emagram:*"):
                keys_to_clear.append(key)

            if keys_to_clear:
                deleted = await redis_client.delete(*keys_to_clear)
            else:
                deleted = 0

            redis_cleared = True
            logger.info("Cleared %s emagram cache keys via Redis", deleted)
        except Exception as redis_error:
            logger.warning("Redis clear failed (non-critical): %s", redis_error)
            redis_cleared = False
            deleted = 0

        return {
            "success": True,
            "database_deleted": deleted_count,
            "redis_cleared": redis_cleared,
            "redis_keys_deleted": deleted,
            "message": f"Cleared {deleted_count} emagram analyses and {deleted} emagram cache keys",
        }
    except Exception as e:
        logger.error(f"Clear cache failed: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.get("/admin/debug/gemini")
async def debug_gemini_api():
    """
    Test Gemini API configuration and connectivity
    """
    try:
        from google import genai
    except ImportError:
        return {
            "success": False,
            "error": "google-genai package not installed (optional dependency)",
            "error_type": "ImportError",
            "message": "Install with: pip install google-genai",
        }

    try:
        from config import GEMINI_MODEL, GOOGLE_API_KEY

        # Create local aliases for the success response
        api_key = GOOGLE_API_KEY
        model_name = GEMINI_MODEL

        if not api_key:
            return {"success": False, "error": "BACKEND_GOOGLE_API_KEY not set in environment"}

        # Configure and test
        client = genai.Client(api_key=api_key)

        # Simple test prompt
        response = client.models.generate_content(
            model=model_name,
            contents='Say hello in JSON format: {"message": "..."}',
        )

        return {
            "success": True,
            "api_key_set": True,
            "api_key_preview": f"{api_key[:10]}...{api_key[-4:]}",
            "model_name": model_name,
            "test_response": response.text,
            "message": "Gemini API is working!",
        }

    except Exception as e:
        logger.error(f"Gemini debug test failed: {e}", exc_info=True)
        return {"success": False, "error": str(e), "error_type": type(e).__name__}


@router.get("/admin/intervals/status", response_model=IntervalsStatus)
def get_intervals_status() -> IntervalsStatus:
    from intervals_sync import intervals_status

    return IntervalsStatus.model_validate(intervals_status())


# ============================================================================
# APP SETTINGS
# ============================================================================


@router.get("/settings")
def get_app_settings(db: Session = Depends(get_db)):
    """Get all application settings"""
    from app_settings import get_all_settings

    return get_all_settings(db)


@router.get("/settings/sportstracklive")
def get_sportstracklive_settings(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return sportstracklive_connection_settings(db, user.id)


@router.put("/settings/sportstracklive")
def update_sportstracklive_settings(
    settings: SportstrackLiveSettingsUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    upload_key = (settings.upload_key or "").strip() or None
    if settings.upload_key is not None and upload_key is None:
        raise HTTPException(status_code=400, detail="La clé d'envoi ne peut pas être vide.")
    if len(upload_key or "") > 512:
        raise HTTPException(status_code=400, detail="La clé d'envoi est trop longue.")
    if settings.auto_upload and not config.SPORTSTRACKLIVE_SECRET_KEY:
        raise HTTPException(
            status_code=400,
            detail="Configurez d'abord BACKEND_SPORTSTRACKLIVE_SECRET_KEY côté serveur.",
        )
    return save_sportstracklive_connection_settings(
        db,
        user.id,
        upload_key=upload_key,
        auto_upload=settings.auto_upload,
    )


@router.delete("/settings/sportstracklive", status_code=204, response_class=Response)
def delete_sportstracklive_settings(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    remove_sportstracklive_connection_settings(db, user.id)
    return Response(status_code=204)


@router.put("/settings")
def update_app_settings(
    settings: dict[str, str],
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """
    Update application settings.
    Body: {"key": "value", ...}
    Only known keys are accepted.
    """
    from app_settings import DEFAULTS, get_all_settings, set_setting

    allowed_keys = set(DEFAULTS.keys())
    updated = {}
    rejected = []
    positive_int_keys = {
        "scheduler_interval_minutes",
        "emagram_max_age_minutes",
        "spotair_live_wind_cache_ttl_seconds",
    }
    float_range_keys: dict[str, tuple[float, float]] = {
        "spotair_live_wind_radius_km": (1, 50),
        "para_wind_very_low_max": (0, 120),
        "para_wind_low_max": (0, 120),
        "para_wind_weak_max": (0, 120),
        "para_wind_optimal_max": (0, 120),
        "para_wind_high_max": (0, 120),
        "para_gust_low_max": (0, 150),
        "para_gust_moderate_max": (0, 150),
        "para_gust_high_max": (0, 150),
        "para_precip_none_max": (0, 100),
        "para_precip_light_max": (0, 100),
        "para_precip_heavy_min": (0, 100),
        "para_slot_precipitation_max": (0, 100),
        "para_li_stable_min": (-20, 20),
        "para_li_slightly_unstable_min": (-20, 20),
        "para_li_very_unstable_max": (-20, 20),
        "para_temp_cool_min": (-50, 60),
        "para_temp_warm_min": (-50, 60),
        "para_verdict_good_min": (0, 100),
        "para_verdict_medium_min": (0, 100),
        "para_verdict_limit_min": (0, 100),
        "ui_reason_wind_very_strong_min": (0, 150),
        "ui_reason_gust_high_min": (0, 150),
        "ui_reason_cloud_very_cloudy_min": (0, 100),
        "ui_reason_wind_moderate_min": (0, 150),
    }
    enum_keys: dict[str, set[str]] = {
        "default_flight_objective": {"tranquille", "progression", "thermique"},
    }
    validated_updates: dict[str, str] = {}

    for key, value in settings.items():
        if key not in allowed_keys:
            rejected.append(key)
            continue
        normalized_value = str(value)
        if key in positive_int_keys:
            try:
                parsed_value = int(normalized_value)
            except (TypeError, ValueError) as e:
                raise HTTPException(
                    status_code=400,
                    detail=f"{key} must be a positive integer",
                ) from e
            if parsed_value <= 0:
                raise HTTPException(
                    status_code=400,
                    detail=f"{key} must be > 0",
                )
            normalized_value = str(parsed_value)
        elif key in float_range_keys:
            min_value, max_value = float_range_keys[key]
            try:
                parsed_value = float(normalized_value)
            except (TypeError, ValueError) as e:
                raise HTTPException(
                    status_code=400,
                    detail=f"{key} must be a number",
                ) from e
            if not math.isfinite(parsed_value):
                raise HTTPException(
                    status_code=400,
                    detail=f"{key} must be a finite number",
                )
            if parsed_value < min_value or parsed_value > max_value:
                raise HTTPException(
                    status_code=400,
                    detail=f"{key} must be between {min_value:g} and {max_value:g}",
                )
            normalized_value = f"{parsed_value:g}"
        elif key in enum_keys:
            if normalized_value not in enum_keys[key]:
                allowed_values = ", ".join(sorted(enum_keys[key]))
                raise HTTPException(
                    status_code=400,
                    detail=f"{key} must be one of: {allowed_values}",
                )
        validated_updates[key] = normalized_value

    effective_settings = {**DEFAULTS, **get_all_settings(db), **validated_updates}
    ordered_groups: list[tuple[str, tuple[str, ...], bool]] = [
        (
            "para_wind",
            (
                "para_wind_very_low_max",
                "para_wind_low_max",
                "para_wind_weak_max",
                "para_wind_optimal_max",
                "para_wind_high_max",
            ),
            True,
        ),
        (
            "para_precipitation",
            (
                "para_precip_none_max",
                "para_precip_light_max",
                "para_precip_heavy_min",
            ),
            True,
        ),
        (
            "para_li",
            (
                "para_li_stable_min",
                "para_li_slightly_unstable_min",
                "para_li_very_unstable_max",
            ),
            False,
        ),
        (
            "para_verdict",
            (
                "para_verdict_good_min",
                "para_verdict_medium_min",
                "para_verdict_limit_min",
            ),
            False,
        ),
    ]

    for group_name, keys, ascending in ordered_groups:
        values = [float(effective_settings[key]) for key in keys]
        is_invalid = any(
            left >= right if ascending else left <= right
            for left, right in zip(values, values[1:], strict=False)
        )
        if is_invalid:
            direction = "increasing" if ascending else "decreasing"
            raise HTTPException(
                status_code=400,
                detail=f"{group_name} thresholds must be strictly {direction}",
            )

    for key, normalized_value in validated_updates.items():
        set_setting(db, key, normalized_value)
        updated[key] = normalized_value

    cache_sensitive_prefixes = (
        "cache_ttl_",
        "spotair_live_wind_",
        "para_",
        "ui_reason_",
    )
    if any(key.startswith(cache_sensitive_prefixes) for key in updated):
        from cache import delete_cached

        background_tasks.add_task(delete_cached, "weather:*")
        background_tasks.add_task(delete_cached, "best_spot:*")

    # If scheduler interval changed, reschedule dynamically
    scheduler_error = None
    if "scheduler_interval_minutes" in updated:
        try:
            new_interval = int(updated["scheduler_interval_minutes"])
        except (TypeError, ValueError) as e:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid scheduler_interval_minutes: {updated['scheduler_interval_minutes']}",
            ) from e
        if new_interval <= 0:
            raise HTTPException(
                status_code=400,
                detail="scheduler_interval_minutes must be > 0",
            )
        # Reschedule weather scheduler
        try:
            from scheduler import reschedule

            reschedule(new_interval)
            logger.info(f"Weather scheduler rescheduled to {new_interval} minutes")
        except Exception as e:
            logger.error(f"Failed to reschedule weather scheduler: {e}")
            scheduler_error = str(e)
        # Reschedule emagram scheduler
        try:
            from emagram_scheduler.emagram_scheduler import reschedule as reschedule_emagram

            reschedule_emagram(new_interval)
            logger.info(f"Emagram scheduler rescheduled to {new_interval} minutes")
        except Exception as e:
            logger.error(f"Failed to reschedule emagram scheduler: {e}")
            if scheduler_error:
                scheduler_error += f"; emagram: {e}"
            else:
                scheduler_error = str(e)

    result = {"success": True, "updated": updated}
    if rejected:
        result["rejected_keys"] = rejected
    if scheduler_error:
        result["scheduler_warning"] = f"Setting saved but reschedule failed: {scheduler_error}"
    return result
