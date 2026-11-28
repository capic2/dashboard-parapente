import gzip
import json
import logging
import os
import re
import shutil
import subprocess
from datetime import date, datetime, timedelta
from io import BytesIO, StringIO
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import Headers
from starlette.datastructures import UploadFile

import config
import gopro_overlay_export
import gopro_overlay_worker
import gopro_preview_proxy
from auth import create_job_token
import routes
from gopro_overlay_export import _prepare_layout_file
from gopro_overlay_export import _progress_from_output_chunk
from gopro_overlay_export import _read_process_updates
from gopro_overlay_export import _read_process_updates_from_process
from gopro_overlay_export import cancel_gopro_overlay_job
from gopro_overlay_export import create_gopro_overlay_job
from gopro_overlay_export import create_gopro_overlay_job_from_paths
from gopro_overlay_export import delete_gopro_overlay_job
from models import BackgroundOperation, Flight, GoproOverlayJob
from models import VideoExportJob

API_PREFIX = "/api"


def _write_enriched_gpx_metadata(enriched_path: Path, source_path: Path) -> None:
    stat = source_path.stat()
    enriched_path.with_suffix(".json").write_text(
        json.dumps(
            {
                "sources": [
                    {
                        "path": str(source_path.resolve()),
                        "size": stat.st_size,
                        "mtime_ns": stat.st_mtime_ns,
                        "sha256": gopro_overlay_export._file_sha256(source_path),
                    }
                ]
            }
        ),
        encoding="utf-8",
    )


def _successful_osv_merge_process(command, *, output: str = ""):
    Path(command[-1]).write_text("<gpx>merged</gpx>")
    process = Mock()
    process.stdout = StringIO(output)
    process.poll.return_value = 0
    process.wait.return_value = 0
    return process


def _write_usable_gpx(path: Path) -> Path:
    path.write_text(
        '<gpx><trk><trkseg><trkpt lat="45" lon="5">'
        "<time>2026-08-08T09:30:43Z</time></trkpt>"
        '<trkpt lat="45.1" lon="5.1"><time>2026-08-08T09:31:43Z</time>'
        "</trkpt></trkseg></trk></gpx>"
    )
    return path


@pytest.fixture
def ready_gopro_overlay_layer(db_session, sample_flight):
    """Seed the completed calibration layer required by media composition."""
    sample_flight.gopro_overlay_gpx_offset = 0.0
    db_session.add(
        GoproOverlayJob(
            id="completed-overlay-layer",
            flight_id=sample_flight.id,
            status="completed",
            progress=100,
            message="Overlay layer ready",
            video_path="/data/camera.mp4",
            gpx_path="/data/track.gpx",
            layout_id="parapente-1080",
            layout_label="Parapente 1920x1080",
            layout_path="/data/layout.xml",
            output_path="/data/telemetry-overlay.webm",
            temp_output_path="/data/telemetry-overlay.part.webm",
            output_filename="telemetry-overlay.webm",
            command_json=json.dumps({"overlay_only": True}),
        )
    )
    db_session.commit()


def test_probe_video_start_time_reads_quicktime_creation_date(tmp_path, monkeypatch) -> None:
    video_path = tmp_path / "camera.mp4"

    class Result:
        stdout = json.dumps(
            {
                "format": {"tags": {"com.apple.quicktime.creationdate": "2026-08-26T17:49:58Z"}},
                "streams": [],
            }
        )

    monkeypatch.setattr(
        gopro_overlay_export.subprocess,
        "run",
        lambda *_args, **_kwargs: Result(),
    )

    assert gopro_overlay_export.probe_video_start_time(video_path) == datetime.fromisoformat(
        "2026-08-26T17:49:58+00:00"
    )


# REGRESSION CONTRACT — manual overlay calibration must produce the same
# camera-to-GPX timeline in the preview and in the generated video. Do not
# weaken, remove, or change these cases without explicit user authorization.
@pytest.mark.parametrize(
    ("automatic_offset", "manual_offset", "expected_first_gpx_at"),
    [
        (10.0, 20.0, 30.0),
        (10.0, 0.0, 10.0),
        (10.0, -5.0, 5.0),
        (10.0, -15.0, None),
    ],
)
def test_manual_overlay_offset_keeps_the_camera_timeline(
    automatic_offset: float,
    manual_offset: float,
    expected_first_gpx_at: float | None,
) -> None:
    video_start = datetime.fromisoformat("2026-08-08T09:30:00+00:00")
    gpx_start = video_start + timedelta(seconds=automatic_offset)

    assert (
        gopro_overlay_export._first_gpx_at_for_camera_timeline(
            gpx_start,
            video_start,
            manual_offset,
        )
        == expected_first_gpx_at
    )


@pytest.mark.parametrize(
    ("manual_offset", "effective_offset"),
    [(1.5, 11.5), (-2.5, 7.5)],
)
def test_gopro_overlay_preview_returns_shared_timeline(
    client: TestClient,
    db_session,
    sample_flight,
    tmp_path,
    monkeypatch,
    manual_offset,
    effective_offset,
) -> None:
    input_dir = tmp_path / sample_flight.flight_date.strftime("%Y%m%d") / "01"
    input_dir.mkdir(parents=True)
    (input_dir / "camera.mp4").write_bytes(b"video")
    gpx_path = input_dir / "Zepp-track.gpx"
    gpx_path.write_text(
        "<gpx><trk><trkseg>"
        '<trkpt lat="45" lon="5"><time>2026-03-15T10:00:10Z</time><extensions><hr>120</hr></extensions></trkpt>'
        '<trkpt lat="45.1" lon="5.1"><time>2026-03-15T10:01:10Z</time><extensions><hr>126</hr></extensions></trkpt>'
        "</trkseg></trk></gpx>"
    )
    sample_flight.gopro_overlay_gpx_offset = manual_offset
    db_session.commit()
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(tmp_path))

    with (
        patch("routes.probe_video_duration", return_value=1200.0),
        patch(
            "gopro_overlay_export.probe_video_start_time",
            return_value=datetime.fromisoformat("2026-03-15T10:00:00+00:00"),
        ),
    ):
        response = client.get(f"{API_PREFIX}/flights/{sample_flight.id}/gopro-overlay/preview")

    assert response.status_code == 200
    assert response.json()["video"]["duration_seconds"] == 1200.0
    assert response.json()["video"]["preview_target_end_seconds"] == 1200.0
    assert response.json()["video"]["preview_segments"] == [
        {
            "preview_start_seconds": 0.0,
            "source_start_seconds": 0.0,
            "duration_seconds": 180.0,
        },
        {
            "preview_start_seconds": 180.0,
            "source_start_seconds": 1020.0,
            "duration_seconds": 180.0,
        },
    ]
    assert response.json()["gpx"]["duration_seconds"] == 60.0
    assert len(response.json()["gpx"]["coordinates"]) == 2
    assert response.json()["gpx"]["coordinates"][0]["heart_rate"] == 120
    assert response.json()["alignment"] == {
        "automatic_offset_seconds": 10.0,
        "manual_offset_seconds": manual_offset,
        "effective_offset_seconds": effective_offset,
    }


def test_enriched_preview_restores_heart_rate_from_source_gpx() -> None:
    source_coordinates = [
        {"timestamp": 1_000, "heart_rate": 120},
        {"timestamp": 2_000, "heart_rate": 126},
    ]
    enriched_coordinates = [
        {"timestamp": 1_000},
        {"timestamp": 2_000, "heart_rate": 128},
    ]

    routes._restore_missing_heart_rates(enriched_coordinates, source_coordinates)

    assert enriched_coordinates == [
        {"timestamp": 1_000, "heart_rate": 120},
        {"timestamp": 2_000, "heart_rate": 128},
    ]


def test_gopro_overlay_preview_falls_back_to_camera_mtime_when_creation_time_is_missing(
    client: TestClient, db_session, sample_flight, tmp_path, monkeypatch
) -> None:
    input_dir = tmp_path / sample_flight.flight_date.strftime("%Y%m%d") / "01"
    input_dir.mkdir(parents=True)
    camera_path = input_dir / "camera.mp4"
    camera_path.write_bytes(b"video")
    gpx_path = input_dir / "Zepp-track.gpx"
    gpx_path.write_text(
        "<gpx><trk><trkseg>"
        '<trkpt lat="45" lon="5"><time>2026-03-15T10:00:10Z</time></trkpt>'
        '<trkpt lat="45.1" lon="5.1"><time>2026-03-15T10:01:10Z</time></trkpt>'
        "</trkseg></trk></gpx>"
    )
    sample_flight.gopro_overlay_gpx_offset = 0.0
    db_session.commit()
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(tmp_path))
    camera_mtime = datetime.fromisoformat("2026-03-15T10:00:00+00:00").timestamp()
    camera_path.write_bytes(b"video")
    os.utime(camera_path, (camera_mtime, camera_mtime))

    with (
        patch("routes.probe_video_duration", return_value=120.0),
        patch("gopro_overlay_export.probe_video_start_time", return_value=None),
    ):
        response = client.get(f"{API_PREFIX}/flights/{sample_flight.id}/gopro-overlay/preview")

    assert response.status_code == 200
    assert response.json()["alignment"]["automatic_offset_seconds"] == 10.0


def test_gopro_overlay_preview_ignores_camera_mtime_from_a_later_file_copy(
    client: TestClient, db_session, sample_flight, tmp_path, monkeypatch
) -> None:
    input_dir = tmp_path / sample_flight.flight_date.strftime("%Y%m%d") / "01"
    input_dir.mkdir(parents=True)
    camera_path = input_dir / "camera.mp4"
    camera_path.write_bytes(b"video")
    gpx_path = input_dir / "Zepp-track.gpx"
    gpx_path.write_text(
        "<gpx><trk><trkseg>"
        '<trkpt lat="45" lon="5"><time>2026-03-15T10:00:10Z</time></trkpt>'
        '<trkpt lat="45.1" lon="5.1"><time>2026-03-15T10:01:10Z</time></trkpt>'
        "</trkseg></trk></gpx>"
    )
    sample_flight.gopro_overlay_gpx_offset = 20.0
    db_session.commit()
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(tmp_path))
    copied_later = datetime.fromisoformat("2026-03-15T13:00:00+00:00").timestamp()
    os.utime(camera_path, (copied_later, copied_later))

    with (
        patch("routes.probe_video_duration", return_value=120.0),
        patch("gopro_overlay_export.probe_video_start_time", return_value=None),
    ):
        response = client.get(f"{API_PREFIX}/flights/{sample_flight.id}/gopro-overlay/preview")

    assert response.status_code == 200
    assert response.json()["alignment"] == {
        "automatic_offset_seconds": 0.0,
        "manual_offset_seconds": 20.0,
        "effective_offset_seconds": 20.0,
    }
    assert response.json()["video"]["preview_target_end_seconds"] == 120.0


def test_gopro_overlay_preview_prefers_osv_timestamp_over_late_camera_mtime(
    client: TestClient, db_session, sample_flight, tmp_path, monkeypatch
) -> None:
    input_dir = tmp_path / sample_flight.flight_date.strftime("%Y%m%d") / "01"
    input_dir.mkdir(parents=True)
    camera_path = input_dir / "camera.mp4"
    camera_path.write_bytes(b"video")
    osv_path = input_dir / "CAM_20260903195259_0001_D.OSV"
    osv_path.write_bytes(b"osv")
    gpx_path = input_dir / "Zepp-track.gpx"
    gpx_path.write_text(
        "<gpx><trk><trkseg>"
        '<trkpt lat="45" lon="5"><time>2026-03-15T10:00:10Z</time></trkpt>'
        '<trkpt lat="45.1" lon="5.1"><time>2026-03-15T10:01:10Z</time></trkpt>'
        "</trkseg></trk></gpx>"
    )
    sample_flight.gopro_overlay_gpx_offset = 0.0
    db_session.commit()
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(tmp_path))
    copied_later = datetime.fromisoformat("2026-03-15T13:00:00+00:00").timestamp()
    os.utime(camera_path, (copied_later, copied_later))

    with (
        patch(
            "gopro_overlay_export.probe_video_start_time",
            side_effect=[
                None,
                datetime.fromisoformat("2026-03-15T11:03:00+00:00"),
            ],
        ),
        patch("routes.probe_video_duration", return_value=120.0),
    ):
        response = client.get(f"{API_PREFIX}/flights/{sample_flight.id}/gopro-overlay/preview")

    assert response.status_code == 200
    assert response.json()["alignment"]["automatic_offset_seconds"] == -170.0


def test_overlay_render_alignment_uses_the_same_osv_timestamp_as_preview(
    tmp_path, monkeypatch
) -> None:
    camera_path = tmp_path / "camera.mp4"
    camera_path.write_bytes(b"video")
    osv_path = tmp_path / "camera.osv"
    osv_path.write_bytes(b"osv")
    gpx_start = datetime.fromisoformat("2026-03-15T10:00:10+00:00")
    osv_start = datetime.fromisoformat("2026-03-15T11:03:00+00:00")
    copied_later = datetime.fromisoformat("2026-03-15T13:00:00+00:00").timestamp()
    os.utime(camera_path, (copied_later, copied_later))

    with patch(
        "gopro_overlay_export.probe_video_start_time",
        side_effect=[None, osv_start],
    ):
        resolved = gopro_overlay_export.resolve_gopro_video_start_time(camera_path, gpx_start)

    assert resolved == osv_start


def test_gopro_overlay_preview_prefers_flight_gpx_over_zepp_folder_file(
    client: TestClient, db_session, sample_flight, tmp_path, monkeypatch
) -> None:
    input_dir = tmp_path / sample_flight.flight_date.strftime("%Y%m%d") / "01"
    input_dir.mkdir(parents=True)
    camera_path = input_dir / "camera.mp4"
    camera_path.write_bytes(b"video")
    (input_dir / "Zepp-track.gpx").write_text(
        "<gpx><trk><trkseg>"
        '<trkpt lat="45" lon="5"><time>2026-03-15T10:10:10Z</time></trkpt>'
        '<trkpt lat="45.1" lon="5.1"><time>2026-03-15T10:11:10Z</time></trkpt>'
        "</trkseg></trk></gpx>"
    )
    flight_gpx_path = tmp_path / "flight.gpx"
    flight_gpx_path.write_text(
        "<gpx><trk><trkseg>"
        '<trkpt lat="45" lon="5"><time>2026-03-15T10:00:10Z</time></trkpt>'
        '<trkpt lat="45.1" lon="5.1"><time>2026-03-15T10:01:10Z</time></trkpt>'
        "</trkseg></trk></gpx>"
    )
    sample_flight.gpx_file_path = str(flight_gpx_path)
    sample_flight.gopro_overlay_gpx_offset = 0.0
    db_session.commit()
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(tmp_path))

    with (
        patch("routes.probe_video_duration", return_value=120.0),
        patch(
            "gopro_overlay_export.probe_video_start_time",
            return_value=datetime.fromisoformat("2026-03-15T10:00:00+00:00"),
        ),
    ):
        response = client.get(f"{API_PREFIX}/flights/{sample_flight.id}/gopro-overlay/preview")

    assert response.status_code == 200
    assert response.json()["gpx"]["start_time"] == "2026-03-15T10:00:10Z"


def test_gopro_overlay_preview_keeps_source_gpx_timeline_after_enrichment(
    client: TestClient, db_session, sample_flight, tmp_path, monkeypatch
) -> None:
    input_dir = tmp_path / sample_flight.flight_date.strftime("%Y%m%d") / "01"
    input_dir.mkdir(parents=True)
    (input_dir / "camera.mp4").write_bytes(b"video")
    (input_dir / "camera.osv").write_bytes(b"osv")
    source_gpx_path = tmp_path / "flight-source.gpx"
    source_gpx_path.write_text(
        "<gpx><trk><trkseg>"
        '<trkpt lat="45" lon="5"><time>2026-03-15T10:00:10Z</time></trkpt>'
        '<trkpt lat="45.1" lon="5.1"><time>2026-03-15T10:01:10Z</time></trkpt>'
        "</trkseg></trk></gpx>"
    )
    enriched_path = input_dir / "merged-gopro-overlay.gpx"
    enriched_path.write_text(
        "<gpx><trk><trkseg>"
        '<trkpt lat="44.9" lon="4.9"><time>2026-03-15T10:00:00Z</time></trkpt>'
        '<trkpt lat="45" lon="5"><time>2026-03-15T10:00:10Z</time></trkpt>'
        '<trkpt lat="45.1" lon="5.1"><time>2026-03-15T10:01:10Z</time></trkpt>'
        "</trkseg></trk></gpx>"
    )
    _write_enriched_gpx_metadata(enriched_path, source_gpx_path)
    sample_flight.gpx_source_file_path = str(source_gpx_path)
    sample_flight.gpx_file_path = str(enriched_path)
    sample_flight.gopro_overlay_gpx_offset = 5.0
    db_session.commit()
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(tmp_path))

    with (
        patch("routes.probe_video_duration", return_value=120.0),
        patch(
            "gopro_overlay_export.probe_video_start_time",
            return_value=datetime.fromisoformat("2026-03-15T10:00:00+00:00"),
        ),
    ):
        response = client.get(f"{API_PREFIX}/flights/{sample_flight.id}/gopro-overlay/preview")

    assert response.status_code == 200
    assert response.json()["alignment"] == {
        "automatic_offset_seconds": 10.0,
        "manual_offset_seconds": 5.0,
        "effective_offset_seconds": 15.0,
    }
    assert response.json()["gpx"]["start_time"] == "2026-03-15T10:00:10Z"
    db_session.refresh(sample_flight)
    assert sample_flight.gpx_file_path == str(enriched_path)


def test_enrichment_persists_canonical_gpx_without_changing_source_or_offset(
    db_session, sample_flight, test_db, tmp_path, monkeypatch
) -> None:
    source_gpx_path = tmp_path / "flight-source.gpx"
    source_gpx_path.write_text("<gpx />")
    enriched_path = tmp_path / "merged-gopro-overlay.gpx"
    enriched_path.write_text("<gpx />")
    osv_path = tmp_path / "camera.osv"
    osv_path.write_bytes(b"osv")
    sample_flight.gpx_file_path = str(source_gpx_path)
    sample_flight.gpx_source_file_path = str(source_gpx_path)
    sample_flight.gopro_overlay_gpx_offset = -7.25
    db_session.commit()
    monkeypatch.setattr(routes, "SessionLocal", test_db)

    def create_enriched_cache(*_args, **_kwargs):
        _write_enriched_gpx_metadata(enriched_path, source_gpx_path)
        return enriched_path

    monkeypatch.setattr(routes, "ensure_enriched_gpx", create_enriched_cache)

    routes._prepare_enriched_gpx_in_background(
        [osv_path],
        source_gpx_path,
        tmp_path,
        video_duration=120.0,
        first_gpx_at=10.0,
        flight_id=sample_flight.id,
    )

    db_session.refresh(sample_flight)
    assert sample_flight.gpx_file_path == str(enriched_path)
    assert sample_flight.gpx_source_file_path == str(source_gpx_path)
    assert sample_flight.gopro_overlay_gpx_offset == -7.25
    persisted_updated_at = sample_flight.updated_at
    routes._persist_enriched_gpx_for_flight(sample_flight.id, source_gpx_path, enriched_path)
    db_session.refresh(sample_flight)
    assert sample_flight.updated_at == persisted_updated_at

    replacement_gpx_path = tmp_path / "replacement.gpx"
    replacement_gpx_path.write_text("<gpx />")
    sample_flight.gpx_file_path = str(replacement_gpx_path)
    sample_flight.gpx_source_file_path = str(replacement_gpx_path)
    db_session.commit()
    routes._prepare_enriched_gpx_in_background(
        [osv_path],
        source_gpx_path,
        tmp_path,
        video_duration=120.0,
        first_gpx_at=10.0,
        flight_id=sample_flight.id,
    )

    db_session.refresh(sample_flight)
    assert sample_flight.gpx_file_path == str(replacement_gpx_path)
    assert sample_flight.gpx_source_file_path == str(replacement_gpx_path)


def test_enriched_gpx_progress_reports_pending_ready_and_invalid_markers(tmp_path) -> None:
    routes._write_enriched_gpx_progress(tmp_path, 37)

    assert routes._read_enriched_gpx_progress(tmp_path, "pending") == 37
    assert routes._read_enriched_gpx_progress(tmp_path, "ready") == 100
    assert routes._read_enriched_gpx_progress(tmp_path, "failed") is None

    progress_path = routes._enriched_gpx_progress_path(tmp_path)
    progress_path.write_text("not json", encoding="utf-8")
    assert routes._read_enriched_gpx_progress(tmp_path, "pending") is None

    progress_path.unlink()
    assert routes._read_enriched_gpx_progress(tmp_path, "pending") is None


@pytest.mark.parametrize("should_fail", [False, True])
def test_enrichment_progress_marker_is_removed_after_background_completion(
    db_session,
    test_db,
    tmp_path,
    monkeypatch,
    should_fail,
) -> None:
    monkeypatch.setattr(routes, "SessionLocal", test_db)
    operation_id = routes._create_gpx_enrichment_operation(
        db_session, user_id=1, flight_id="flight-test"
    )

    def prepare_enriched_gpx(*_args, progress_callback, **_kwargs):
        progress_callback(64)
        if should_fail:
            raise RuntimeError("merge failed")
        return tmp_path / "merged-gopro-overlay.gpx"

    monkeypatch.setattr(routes, "ensure_enriched_gpx", prepare_enriched_gpx)

    routes._prepare_enriched_gpx_in_background(
        [tmp_path / "camera.osv"],
        tmp_path / "source.gpx",
        tmp_path,
        operation_id=operation_id,
    )

    assert not routes._enriched_gpx_progress_path(tmp_path).exists()
    assert routes._enriched_gpx_error_path(tmp_path).exists() is should_fail
    operation = db_session.query(BackgroundOperation).filter_by(id=operation_id).one()
    assert operation.status == ("failed" if should_fail else "completed")
    if should_fail:
        assert operation.current_step_progress == 64
    else:
        assert operation.progress == 100
    assert operation.error_detail == ("merge failed" if should_fail else None)


def test_enrichment_does_not_persist_result_if_cancelled_after_merge(
    db_session,
    test_db,
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(routes, "SessionLocal", test_db)
    operation_id = routes._create_gpx_enrichment_operation(
        db_session, user_id=1, flight_id="flight-test"
    )

    def cancel_after_merge(*_args, **_kwargs):
        with test_db() as db:
            operation = db.query(BackgroundOperation).filter_by(id=operation_id).one()
            operation.status = "cancelled"
            db.commit()
        return tmp_path / "merged-gopro-overlay.gpx"

    persist = Mock()
    monkeypatch.setattr(routes, "ensure_enriched_gpx", cancel_after_merge)
    monkeypatch.setattr(routes, "_persist_enriched_gpx_for_flight", persist)

    routes._prepare_enriched_gpx_in_background(
        [tmp_path / "camera.osv"],
        tmp_path / "source.gpx",
        tmp_path,
        flight_id="flight-test",
        operation_id=operation_id,
    )

    db_session.expire_all()
    operation = db_session.query(BackgroundOperation).filter_by(id=operation_id).one()
    assert operation.status == "cancelled"
    assert not routes._enriched_gpx_progress_path(tmp_path).exists()
    assert not routes._enriched_gpx_error_path(tmp_path).exists()
    persist.assert_not_called()


def test_enrichment_persist_resolves_relative_source_paths(
    db_session, sample_flight, test_db, tmp_path, monkeypatch
) -> None:
    source_path = tmp_path / "legacy-source.gpx"
    source_path.write_text("<gpx />")
    enriched_path = tmp_path / "merged-gopro-overlay.gpx"
    enriched_path.write_text("<gpx />")
    _write_enriched_gpx_metadata(enriched_path, source_path)
    relative_source_path = "legacy/flight.gpx"
    sample_flight.gpx_file_path = relative_source_path
    sample_flight.gpx_source_file_path = relative_source_path
    db_session.commit()

    def resolve_path(path: str | None) -> Path | None:
        if path == relative_source_path:
            return source_path
        return Path(path) if path else None

    monkeypatch.setattr(routes, "_resolve_flight_file_path", resolve_path)
    monkeypatch.setattr(routes, "SessionLocal", test_db)

    routes._persist_enriched_gpx_for_flight(
        sample_flight.id,
        source_path,
        enriched_path,
    )

    db_session.refresh(sample_flight)
    assert sample_flight.gpx_file_path == str(enriched_path)
    assert sample_flight.gpx_source_file_path == relative_source_path


def test_in_place_source_replacement_invalidates_enriched_cache_and_persistence(
    db_session, sample_flight, test_db, tmp_path, monkeypatch
) -> None:
    source_path = tmp_path / "flight-source.gpx"
    source_path.write_text("<gpx />")
    enriched_path = tmp_path / "merged-gopro-overlay.gpx"
    enriched_path.write_text("<gpx />")
    _write_enriched_gpx_metadata(enriched_path, source_path)
    original_stat = source_path.stat()
    sample_flight.gpx_file_path = str(source_path)
    sample_flight.gpx_source_file_path = str(source_path)
    db_session.commit()
    monkeypatch.setattr(routes, "SessionLocal", test_db)

    source_path.write_text("<gpx/> ")
    os.utime(source_path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))

    assert source_path.stat().st_size == original_stat.st_size
    assert source_path.stat().st_mtime_ns == original_stat.st_mtime_ns
    assert routes._enriched_gpx_status(tmp_path, source_path) == "missing"
    routes._persist_enriched_gpx_for_flight(sample_flight.id, source_path, enriched_path)

    db_session.refresh(sample_flight)
    assert sample_flight.gpx_file_path == str(source_path)


def test_enrichment_persist_does_not_overwrite_source_replaced_after_read(
    db_session, sample_flight, test_db, tmp_path, monkeypatch
) -> None:
    source_gpx_path = tmp_path / "flight-source.gpx"
    source_gpx_path.write_text("<gpx />")
    replacement_gpx_path = tmp_path / "replacement.gpx"
    replacement_gpx_path.write_text("<gpx />")
    enriched_path = tmp_path / "merged-gopro-overlay.gpx"
    enriched_path.write_text("<gpx />")
    _write_enriched_gpx_metadata(enriched_path, source_gpx_path)
    sample_flight.gpx_file_path = str(source_gpx_path)
    sample_flight.gpx_source_file_path = str(source_gpx_path)
    db_session.commit()

    class RacingSession:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def query(self, *args, **kwargs):
            return db_session.query(*args, **kwargs)

        def execute(self, statement):
            sample_flight.gpx_file_path = str(replacement_gpx_path)
            sample_flight.gpx_source_file_path = str(replacement_gpx_path)
            db_session.commit()
            return db_session.execute(statement)

        def commit(self):
            return db_session.commit()

    monkeypatch.setattr(routes, "SessionLocal", lambda: RacingSession())

    routes._persist_enriched_gpx_for_flight(
        sample_flight.id,
        source_gpx_path,
        enriched_path,
    )

    db_session.refresh(sample_flight)
    assert sample_flight.gpx_file_path == str(replacement_gpx_path)
    assert sample_flight.gpx_source_file_path == str(replacement_gpx_path)


def test_enrichment_persist_handles_database_error_without_raising(
    db_session, sample_flight, tmp_path, monkeypatch
) -> None:
    source_gpx_path = tmp_path / "flight-source.gpx"
    source_gpx_path.write_text("<gpx />")
    enriched_path = tmp_path / "merged-gopro-overlay.gpx"
    enriched_path.write_text("<gpx />")
    _write_enriched_gpx_metadata(enriched_path, source_gpx_path)
    sample_flight.gpx_file_path = str(source_gpx_path)
    sample_flight.gpx_source_file_path = str(source_gpx_path)
    db_session.commit()
    commit_calls = []

    class FailingSession:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def query(self, *args, **kwargs):
            return db_session.query(*args, **kwargs)

        def execute(self, statement):
            return db_session.execute(statement)

        def commit(self):
            commit_calls.append(1)
            raise RuntimeError("database unavailable")

    monkeypatch.setattr(routes, "SessionLocal", lambda: FailingSession())

    routes._persist_enriched_gpx_for_flight(
        sample_flight.id,
        source_gpx_path,
        enriched_path,
    )

    assert commit_calls == [1]
    db_session.rollback()
    db_session.refresh(sample_flight)
    assert sample_flight.gpx_file_path == str(source_gpx_path)


def test_gopro_camera_endpoint_serves_the_flight_camera(
    client: TestClient, sample_flight, tmp_path, monkeypatch
) -> None:
    input_dir = tmp_path / sample_flight.flight_date.strftime("%Y%m%d") / "01"
    input_dir.mkdir(parents=True)
    (input_dir / "camera.mp4").write_bytes(b"camera-video")
    (input_dir / "Zepp-track.gpx").write_text("<gpx />")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(tmp_path))

    response = client.get(f"{API_PREFIX}/flights/{sample_flight.id}/gopro-camera")

    assert response.status_code == 200
    assert response.headers["content-type"] == "video/mp4"
    assert response.content == b"camera-video"


def test_gopro_camera_endpoint_does_not_require_a_gpx_file(
    client: TestClient, sample_flight, tmp_path, monkeypatch
) -> None:
    input_dir = tmp_path / sample_flight.flight_date.strftime("%Y%m%d") / "01"
    input_dir.mkdir(parents=True)
    (input_dir / "camera.mp4").write_bytes(b"camera-video")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(tmp_path))

    response = client.get(f"{API_PREFIX}/flights/{sample_flight.id}/gopro-camera")

    assert response.status_code == 200


def test_gopro_camera_preview_endpoint_falls_back_to_original(
    client: TestClient, sample_flight, tmp_path, monkeypatch
) -> None:
    input_dir = tmp_path / sample_flight.flight_date.strftime("%Y%m%d") / "01"
    input_dir.mkdir(parents=True)
    (input_dir / "camera.mp4").write_bytes(b"camera-video")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(tmp_path))

    response = client.get(f"{API_PREFIX}/flights/{sample_flight.id}/gopro-camera/preview")

    assert response.status_code == 200
    assert response.content == b"camera-video"


def test_gopro_camera_preview_endpoint_serves_current_proxy(
    client: TestClient, sample_flight, tmp_path, monkeypatch
) -> None:
    input_dir = tmp_path / sample_flight.flight_date.strftime("%Y%m%d") / "01"
    input_dir.mkdir(parents=True)
    camera_path = input_dir / "camera.mp4"
    camera_path.write_bytes(b"camera-video")
    (input_dir / "camera.preview.mp4").write_bytes(b"proxy-video")
    fingerprint = camera_path.stat()
    (input_dir / ".camera.preview.json").write_text(
        json.dumps(
            {
                "profile_version": gopro_preview_proxy.PROFILE_VERSION,
                "source": {
                    "size": fingerprint.st_size,
                    "mtime_ns": fingerprint.st_mtime_ns,
                },
                "status": "ready",
                "available_duration_seconds": 180,
                "requested_duration_seconds": 180,
                "target_end_seconds": 900.0,
            }
        )
    )
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(tmp_path))

    response = client.get(
        f"{API_PREFIX}/flights/{sample_flight.id}/gopro-camera/preview",
        params={"target_end_seconds": 900.0},
    )

    assert response.status_code == 200
    assert response.content == b"proxy-video"


def test_gopro_camera_preview_endpoint_falls_back_for_a_different_target(
    client: TestClient, sample_flight, tmp_path, monkeypatch
) -> None:
    input_dir = tmp_path / sample_flight.flight_date.strftime("%Y%m%d") / "01"
    input_dir.mkdir(parents=True)
    camera_path = input_dir / "camera.mp4"
    camera_path.write_bytes(b"camera-video")
    (input_dir / "camera.preview.mp4").write_bytes(b"proxy-video")
    fingerprint = camera_path.stat()
    (input_dir / ".camera.preview.json").write_text(
        json.dumps(
            {
                "profile_version": gopro_preview_proxy.PROFILE_VERSION,
                "source": {
                    "size": fingerprint.st_size,
                    "mtime_ns": fingerprint.st_mtime_ns,
                },
                "status": "ready",
                "available_duration_seconds": 180,
                "requested_duration_seconds": 180,
                "target_end_seconds": 900.0,
            }
        )
    )
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(tmp_path))

    response = client.get(
        f"{API_PREFIX}/flights/{sample_flight.id}/gopro-camera/preview",
        params={"target_end_seconds": 800.0},
    )

    assert response.status_code == 200
    assert response.content == b"camera-video"


def test_gopro_camera_preview_endpoint_falls_back_when_proxy_file_is_missing(
    client: TestClient, sample_flight, tmp_path, monkeypatch
) -> None:
    input_dir = tmp_path / sample_flight.flight_date.strftime("%Y%m%d") / "01"
    input_dir.mkdir(parents=True)
    camera_path = input_dir / "camera.mp4"
    camera_path.write_bytes(b"camera-video")
    fingerprint = camera_path.stat()
    (input_dir / ".camera.preview.json").write_text(
        json.dumps(
            {
                "profile_version": gopro_preview_proxy.PROFILE_VERSION,
                "source": {
                    "size": fingerprint.st_size,
                    "mtime_ns": fingerprint.st_mtime_ns,
                },
                "status": "ready",
                "available_duration_seconds": 180,
                "requested_duration_seconds": 180,
            }
        )
    )
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(tmp_path))

    response = client.get(f"{API_PREFIX}/flights/{sample_flight.id}/gopro-camera/preview")

    assert response.status_code == 200
    assert response.content == b"camera-video"


def test_request_gopro_camera_preview_extension(
    client: TestClient, sample_flight, tmp_path, monkeypatch
) -> None:
    input_dir = tmp_path / sample_flight.flight_date.strftime("%Y%m%d") / "01"
    input_dir.mkdir(parents=True)
    (input_dir / "camera.mp4").write_bytes(b"camera-video")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(tmp_path))

    with patch("gopro_preview_proxy._enqueue_preview") as enqueue:
        response = client.post(
            f"{API_PREFIX}/flights/{sample_flight.id}/gopro-camera/preview",
            json={"duration_seconds": 600, "target_end_seconds": 900.0},
        )

    assert response.status_code == 200
    assert response.json()["status"] == "generating"
    assert response.json()["requested_duration_seconds"] == 600
    enqueue.assert_called_once()


def test_request_gopro_camera_preview_rejects_configured_maximum(
    client: TestClient, sample_flight, tmp_path, monkeypatch
) -> None:
    input_dir = tmp_path / sample_flight.flight_date.strftime("%Y%m%d") / "01"
    input_dir.mkdir(parents=True)
    (input_dir / "camera.mp4").write_bytes(b"camera-video")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(tmp_path))
    monkeypatch.setattr(config, "GOPRO_PREVIEW_MAX_SECONDS", 600)

    response = client.post(
        f"{API_PREFIX}/flights/{sample_flight.id}/gopro-camera/preview",
        json={"duration_seconds": 601, "target_end_seconds": 900.0},
    )

    assert response.status_code == 422


def test_gopro_overlay_layouts_returns_recommended_layout(client: TestClient):
    response = client.get(f"{API_PREFIX}/gopro-overlays/layouts?width=1920&height=1080")

    assert response.status_code == 200
    layouts = response.json()["layouts"]
    assert any(layout["id"] == "parapente-1080" for layout in layouts)
    assert next(layout for layout in layouts if layout["id"] == "parapente-1080")["recommended"]


def test_create_gopro_overlay_job_requires_dependencies(client: TestClient):
    with patch(
        "routes.check_gopro_overlay_dependencies",
        return_value={
            "gopro_dashboard": False,
            "ffmpeg": True,
            "ffprobe": True,
            "ffmpeg_vaapi": True,
        },
    ):
        response = client.post(
            f"{API_PREFIX}/gopro-overlays/jobs",
            files={
                "video_file": ("flight.mp4", b"video", "video/mp4"),
                "gpx_file": ("flight.gpx", b"<gpx />", "application/gpx+xml"),
            },
            data={"layout_id": "parapente-1080"},
        )

    assert response.status_code == 503
    assert "gopro_dashboard" in response.json()["detail"]


def test_create_gopro_overlay_job_allows_cpu_fallback_when_vaapi_missing(
    client: TestClient,
) -> None:
    expected = {
        "job_id": "job-gopro-cpu",
        "status": "queued",
        "progress": 0,
        "message": "queued",
        "layout_id": "parapente-1080",
        "layout_label": "Parapente 1920x1080",
        "output_filename": "flight-overlay.mp4",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }
    create_job = AsyncMock(return_value=expected)

    with (
        patch(
            "routes.check_gopro_overlay_dependencies",
            return_value={
                "gopro_dashboard": True,
                "ffmpeg": True,
                "ffprobe": True,
                "ffmpeg_vaapi": False,
            },
        ),
        patch("routes.create_gopro_overlay_job", create_job),
    ):
        response = client.post(
            f"{API_PREFIX}/gopro-overlays/jobs",
            files={
                "video_file": ("flight.mp4", b"video", "video/mp4"),
                "gpx_file": ("flight.gpx", b"<gpx />", "application/gpx+xml"),
            },
            data={"layout_id": "parapente-1080"},
        )

    assert response.status_code == 200
    assert response.json()["job_id"] == "job-gopro-cpu"
    assert create_job.call_count == 1


def test_create_gopro_overlay_job_passes_uploaded_files(client: TestClient):
    expected = {
        "job_id": "job-gopro",
        "status": "queued",
        "progress": 0,
        "message": "queued",
        "layout_id": "parapente-1080",
        "layout_label": "Parapente 1920x1080",
        "output_filename": "flight-overlay.mp4",
        "log_tail": ["Starting overlay", "Rendering overlay: 50%"],
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }
    create_job = AsyncMock(return_value=expected)

    with (
        patch(
            "routes.check_gopro_overlay_dependencies",
            return_value={
                "gopro_dashboard": True,
                "ffmpeg": True,
                "ffprobe": True,
                "ffmpeg_vaapi": True,
            },
        ),
        patch("routes.create_gopro_overlay_job", create_job),
    ):
        response = client.post(
            f"{API_PREFIX}/gopro-overlays/jobs",
            files={
                "video_file": ("flight.mp4", b"video", "video/mp4"),
                "gpx_file": ("flight.gpx", b"<gpx />", "application/gpx+xml"),
                "pip_file": ("pip.mp4", b"pip", "video/mp4"),
            },
            data={
                "layout_id": "parapente-1080",
                "output_filename": "flight-overlay.mp4",
                "output_resolution": "4k",
                "gpx_offset": "2.5",
            },
        )

    assert response.status_code == 200
    assert response.json()["job_id"] == "job-gopro"
    assert response.json()["log_tail"] == ["Starting overlay", "Rendering overlay: 50%"]
    assert response.json()["job_token"]
    assert create_job.call_args.kwargs["layout_id"] == "parapente-1080"
    assert create_job.call_args.kwargs["output_filename"] == "flight-overlay.mp4"
    assert create_job.call_args.kwargs["output_resolution"] == "4k"
    assert create_job.call_args.kwargs["gpx_offset"] == 2.5
    assert create_job.call_args.kwargs["pip_file"] is not None


@pytest.mark.parametrize("gpx_offset", ["nan", "inf", "-inf"])
def test_create_gopro_overlay_job_rejects_non_finite_gpx_offset(
    client: TestClient, gpx_offset: str
):
    response = client.post(
        f"{API_PREFIX}/gopro-overlays/jobs",
        files={
            "video_file": ("flight.mp4", b"video", "video/mp4"),
            "gpx_file": ("flight.gpx", b"<gpx />", "application/gpx+xml"),
        },
        data={"gpx_offset": gpx_offset},
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "gpx_offset must be a finite number"


@pytest.mark.parametrize("output_resolution", ["auto", "source", "720p"])
def test_create_gopro_overlay_job_rejects_unsupported_output_resolution(
    client: TestClient, output_resolution: str
):
    response = client.post(
        f"{API_PREFIX}/gopro-overlays/jobs",
        files={
            "video_file": ("flight.mp4", b"video", "video/mp4"),
            "gpx_file": ("flight.gpx", b"<gpx />", "application/gpx+xml"),
        },
        data={"output_resolution": output_resolution},
    )

    assert response.status_code == 422


def test_gpx_offset_from_command_metadata_defaults_malformed_values():
    assert gopro_overlay_export._gpx_offset_from_command_metadata({"gpx_offset": "bad"}) == 0.0
    assert gopro_overlay_export._gpx_offset_from_command_metadata({"gpx_offset": None}) == 0.0


def test_first_gpx_timestamp_ignores_metadata_time(tmp_path) -> None:
    gpx_path = tmp_path / "track.gpx"
    gpx_path.write_text(
        "<gpx><metadata><time>2026-03-15T11:00:00Z</time></metadata>"
        '<trk><trkseg><trkpt lat="45" lon="5">'
        "<time>2026-03-15T10:00:00Z</time></trkpt></trkseg></trk></gpx>"
    )

    assert gopro_overlay_export.first_gpx_timestamp(gpx_path) == datetime.fromisoformat(
        "2026-03-15T10:00:00+00:00"
    )


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        (
            "<metadata><time>2026-03-15T11:00:00Z</time></metadata>",
            datetime.fromisoformat("2026-03-15T11:00:00+00:00"),
        ),
        (
            "<time>2026-03-15T11:00:00Z</time>",
            datetime.fromisoformat("2026-03-15T11:00:00+00:00"),
        ),
        ("", None),
        ("<metadata><time> </time></metadata>", None),
        ("<metadata><time>not-a-date</time></metadata>", None),
    ],
)
def test_gpx_metadata_timestamp_reads_only_metadata_time(
    tmp_path: Path, metadata: str, expected: datetime | None
) -> None:
    gpx_path = tmp_path / "track.gpx"
    gpx_path.write_text(
        '<gpx xmlns="http://www.topografix.com/GPX/1/1">'
        f'{metadata}<trk><trkseg><trkpt lat="45" lon="5">'
        "<time>2026-03-15T10:00:00Z</time></trkpt></trkseg></trk></gpx>"
    )

    assert gopro_overlay_export.gpx_metadata_timestamp(gpx_path) == expected


def test_gpx_metadata_timestamp_reads_compressed_gpx(tmp_path: Path) -> None:
    gpx_path = tmp_path / "track.gpx.gz"
    gpx_path.write_bytes(
        gzip.compress(b"<gpx><metadata><time>2026-03-15T11:00:00Z</time></metadata></gpx>")
    )

    assert gopro_overlay_export.gpx_metadata_timestamp(gpx_path) == datetime.fromisoformat(
        "2026-03-15T11:00:00+00:00"
    )


def test_flight_telemetry_detects_osv_without_camera_video(
    client: TestClient, db_session, sample_flight, tmp_path: Path, monkeypatch
) -> None:
    gpx_path = tmp_path / "track.gpx"
    gpx_path.write_text(
        "<gpx><metadata><time>2026-03-15T11:00:00Z</time></metadata>"
        '<trk><trkseg><trkpt lat="45" lon="5">'
        "<ele>1200</ele><time>2026-03-15T10:00:00Z</time></trkpt>"
        '<trkpt lat="45.1" lon="5.1"><ele>1210</ele>'
        "<time>2026-03-15T10:01:00Z</time></trkpt></trkseg></trk></gpx>"
    )
    sample_flight.gpx_file_path = str(gpx_path)
    db_session.commit()
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(tmp_path))
    input_dir = routes._gopro_overlay_flight_directory(db_session, sample_flight, create=True)
    (input_dir / "camera.osv").write_bytes(b"osv")

    response = client.get(f"{API_PREFIX}/flights/{sample_flight.id}/telemetry")

    assert response.status_code == 200
    assert response.json()["metadata_time"] == "2026-03-15T11:00:00Z"
    assert response.json()["points"] == []
    assert response.json()["has_osv"] is True
    assert response.json()["enrichment_status"] == "missing"


def test_flight_telemetry_uses_zepp_gpx_when_registered_source_is_missing(
    client: TestClient, db_session, sample_flight, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(tmp_path))
    input_dir = routes._gopro_overlay_flight_directory(db_session, sample_flight, create=True)
    _write_usable_gpx(input_dir / "Zepp-flight.gpx")
    (input_dir / "flight.osv").write_bytes(b"osv")
    sample_flight.gpx_file_path = str(tmp_path / "missing-original.gpx")
    db_session.commit()

    response = client.get(f"{API_PREFIX}/flights/{sample_flight.id}/telemetry")

    assert response.status_code == 200
    assert response.json()["has_osv"] is True
    assert response.json()["enrichment_status"] == "missing"
    assert response.json()["points"] == []


def test_flight_details_reports_osv_sources_without_camera_video(
    client: TestClient, db_session, sample_flight, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(tmp_path))
    input_dir = routes._gopro_overlay_flight_directory(db_session, sample_flight, create=True)
    (input_dir / "flight.osv").write_bytes(b"osv")

    response = client.get(f"{API_PREFIX}/flights/{sample_flight.id}")

    assert response.status_code == 200
    assert response.json()["has_osv"] is True
    assert response.json()["gopro_camera_file_exists"] is False


def test_flight_details_ignores_osv_discovery_filesystem_errors(
    client: TestClient, sample_flight, monkeypatch
) -> None:
    def fail_osv_discovery(*_args, **_kwargs):
        raise PermissionError("OSV directory is not readable")

    monkeypatch.setattr(routes, "_matching_files_by_mtime", fail_osv_discovery)

    response = client.get(f"{API_PREFIX}/flights/{sample_flight.id}")

    assert response.status_code == 200
    assert response.json()["has_osv"] is False


def test_gpx_enrichment_merge_does_not_require_camera_video(
    client: TestClient, db_session, sample_flight, tmp_path: Path, monkeypatch
) -> None:
    source_gpx_path = tmp_path / "flight-source.gpx"
    source_gpx_path.write_text(
        "<gpx><trk><trkseg>"
        '<trkpt lat="45" lon="5"><time>2026-03-15T10:00:00Z</time></trkpt>'
        "</trkseg></trk></gpx>"
    )
    sample_flight.gpx_file_path = str(source_gpx_path)
    db_session.commit()
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(tmp_path))
    input_dir = routes._gopro_overlay_flight_directory(db_session, sample_flight, create=True)
    osv_path = input_dir / "camera.osv"
    osv_path.write_bytes(b"osv")
    scheduled: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(routes, "_create_gpx_enrichment_operation", lambda *_args: "operation-1")
    monkeypatch.setattr(
        routes,
        "_prepare_enriched_gpx_in_background",
        lambda *args, **kwargs: scheduled.append((args, kwargs)),
    )

    response = client.post(f"{API_PREFIX}/flights/{sample_flight.id}/gopro-overlay/merge")

    assert response.status_code == 200
    assert response.json()["status"] == "pending"
    assert scheduled[0][0] == ([osv_path], source_gpx_path, input_dir)
    assert scheduled[0][1]["video_duration"] is None
    assert scheduled[0][1]["first_gpx_at"] is None


def test_gpx_enrichment_persists_zepp_fallback_for_telemetry(
    client: TestClient,
    db_session,
    test_db,
    sample_flight,
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(tmp_path))
    input_dir = routes._gopro_overlay_flight_directory(db_session, sample_flight, create=True)
    source_gpx_path = _write_usable_gpx(input_dir / "Zepp-flight.gpx")
    (input_dir / "camera.osv").write_bytes(b"osv")
    missing_source_path = tmp_path / "missing-original.gpx"
    sample_flight.gpx_file_path = str(missing_source_path)
    sample_flight.gpx_source_file_path = None
    db_session.commit()
    monkeypatch.setattr(routes, "SessionLocal", test_db)

    def create_enriched_cache(*_args, **_kwargs):
        enriched_path = input_dir / "merged-gopro-overlay.gpx"
        _write_usable_gpx(enriched_path)
        _write_enriched_gpx_metadata(enriched_path, source_gpx_path)
        return enriched_path

    monkeypatch.setattr(routes, "ensure_enriched_gpx", create_enriched_cache)

    merge_response = client.post(f"{API_PREFIX}/flights/{sample_flight.id}/gopro-overlay/merge")

    assert merge_response.status_code == 200
    assert merge_response.json()["status"] == "pending"
    db_session.refresh(sample_flight)
    assert sample_flight.gpx_source_file_path == str(source_gpx_path)
    assert sample_flight.gpx_file_path == str(input_dir / "merged-gopro-overlay.gpx")

    telemetry_response = client.get(f"{API_PREFIX}/flights/{sample_flight.id}/telemetry")

    assert telemetry_response.status_code == 200
    assert telemetry_response.json()["enrichment_status"] == "ready"
    assert telemetry_response.json()["points"]


def test_gopro_overlay_job_access_status_accepts_job_token(client: TestClient):
    token = create_job_token(purpose="gopro_overlay", job_id="job-gopro")
    expected = {
        "job_id": "job-gopro",
        "status": "completed",
        "progress": 100,
        "message": "ready",
        "layout_id": "parapente-1080",
        "layout_label": "Parapente 1920x1080",
        "output_filename": "flight-overlay.mp4",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }

    with patch("routes.get_gopro_overlay_job", return_value=expected):
        response = client.get(
            f"{API_PREFIX}/job-access/gopro-overlays/jobs/job-gopro/status",
            params={"access_token": token},
        )

    assert response.status_code == 200
    assert response.json()["job_id"] == "job-gopro"


@pytest.mark.usefixtures("ready_gopro_overlay_layer")
def test_create_flight_gopro_overlay_job_uses_flight_files(
    client: TestClient,
    db_session,
    sample_flight,
    tmp_path,
    monkeypatch,
):
    video_path = tmp_path / "flight.mp4"
    gpx_path = tmp_path / "flight.gpx"
    video_path.write_bytes(b"video")
    gpx_path.write_text("<gpx />")
    sample_flight.video_file_path = str(video_path)
    sample_flight.gpx_file_path = str(gpx_path)
    sample_flight.title = "Arguel test"
    db_session.commit()
    paragliding_root = tmp_path / "parapente"
    output_dir = paragliding_root / "exports"
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(paragliding_root))

    expected = {
        "job_id": "job-flight-gopro",
        "status": "queued",
        "progress": 0,
        "message": "queued",
        "layout_id": "parapente-1080",
        "layout_label": "Parapente 1920x1080",
        "output_filename": "Arguel_test-overlay.mp4",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }

    with (
        patch(
            "routes.check_gopro_overlay_dependencies",
            return_value={"gopro_dashboard": True, "ffmpeg": True, "ffprobe": True},
        ),
        patch("routes.create_gopro_overlay_job", AsyncMock(return_value=expected)) as create_job,
    ):
        response = client.post(
            f"{API_PREFIX}/flights/{sample_flight.id}/gopro-overlay",
            files={
                "video_file": ("camera.mp4", b"camera", "video/mp4"),
                "osv_video_file": ("osv.mp4", b"osv", "video/mp4"),
            },
            data={
                "output_filename": "Arguel test-overlay.mp4",
                "output_dir": str(output_dir),
                "gpx_offset": "2.5",
            },
        )

    assert response.status_code == 200
    assert response.json()["job_id"] == "job-flight-gopro"
    db_session.refresh(sample_flight)
    assert sample_flight.gopro_overlay_job_id == "job-flight-gopro"
    assert sample_flight.gopro_overlay_status == "queued"
    assert sample_flight.gopro_overlay_gpx_offset == 2.5
    assert create_job.call_args.kwargs["video_file"] is not None
    assert create_job.call_args.kwargs["gpx_file"] is None
    assert create_job.call_args.kwargs["fallback_gpx_path"] == gpx_path
    assert create_job.call_args.kwargs["fallback_pip_path"] == video_path
    assert create_job.call_args.kwargs["pip_file"] is not None
    assert create_job.call_args.kwargs["output_filename"] == "Arguel test-overlay.mp4"
    assert create_job.call_args.kwargs["output_dir"] == str(output_dir)
    assert create_job.call_args.kwargs["flight_id"] == sample_flight.id


@pytest.mark.parametrize("gpx_offset", ["nan", "inf", "-inf"])
def test_create_flight_gopro_overlay_job_rejects_non_finite_gpx_offset(
    client: TestClient,
    sample_flight,
    gpx_offset: str,
):
    response = client.post(
        f"{API_PREFIX}/flights/{sample_flight.id}/gopro-overlay",
        data={"gpx_offset": gpx_offset},
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "gpx_offset must be a finite number"


@pytest.mark.parametrize("output_resolution", ["auto", "source", "720p"])
def test_create_flight_gopro_overlay_job_rejects_unsupported_output_resolution(
    client: TestClient,
    sample_flight,
    output_resolution: str,
):
    response = client.post(
        f"{API_PREFIX}/flights/{sample_flight.id}/gopro-overlay",
        data={"output_resolution": output_resolution},
    )

    assert response.status_code == 422


@pytest.mark.usefixtures("ready_gopro_overlay_layer")
def test_create_flight_gopro_overlay_job_resolves_paragliding_root_paths(
    client: TestClient,
    db_session,
    sample_flight,
    tmp_path,
    monkeypatch,
):
    paragliding_root = tmp_path / "paragliding"
    video_path = paragliding_root / "camera" / "flight.mp4"
    gpx_path = paragliding_root / "tracks" / "flight.gpx"
    pip_path = paragliding_root / "pip" / "flight-pip.mp4"
    output_dir = paragliding_root / "exports"
    video_path.parent.mkdir(parents=True)
    gpx_path.parent.mkdir(parents=True)
    pip_path.parent.mkdir(parents=True)
    video_path.write_bytes(b"camera")
    gpx_path.write_text("<gpx />")
    pip_path.write_bytes(b"pip")
    sample_flight.video_file_path = str(pip_path)
    sample_flight.title = "Arguel test"
    db_session.commit()
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(paragliding_root))

    expected = {
        "job_id": "job-flight-gopro-paths",
        "status": "queued",
        "progress": 0,
        "message": "queued",
        "layout_id": "parapente-1080",
        "layout_label": "Parapente 1920x1080",
        "output_filename": "Arguel_test-overlay.mp4",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }

    with (
        patch(
            "routes.check_gopro_overlay_dependencies",
            return_value={"gopro_dashboard": True, "ffmpeg": True, "ffprobe": True},
        ),
        patch(
            "routes.asyncio.to_thread",
            AsyncMock(side_effect=lambda func, *args, **kwargs: func(*args, **kwargs)),
        ) as to_thread,
        patch("routes.create_gopro_overlay_job_from_paths", return_value=expected) as create_job,
    ):
        response = client.post(
            f"{API_PREFIX}/flights/{sample_flight.id}/gopro-overlay",
            data={
                "video_path": "camera/flight.mp4",
                "gpx_path": "tracks/flight.gpx",
                "pip_path": "pip/flight-pip.mp4",
                "output_filename": "Arguel test-overlay.mp4",
                "output_dir": str(output_dir),
            },
        )

    assert response.status_code == 200
    db_session.refresh(sample_flight)
    assert sample_flight.gopro_overlay_job_id == "job-flight-gopro-paths"
    assert sample_flight.gopro_overlay_status == "queued"
    assert to_thread.call_args.args[0] is create_job
    assert create_job.call_args.kwargs["video_path"] == video_path
    assert create_job.call_args.kwargs["gpx_path"] == gpx_path
    assert create_job.call_args.kwargs["pip_path"] == pip_path
    assert create_job.call_args.kwargs["output_filename"] == "Arguel test-overlay.mp4"
    assert create_job.call_args.kwargs["output_dir"] == str(output_dir)
    assert create_job.call_args.kwargs["flight_id"] == sample_flight.id


@pytest.mark.usefixtures("ready_gopro_overlay_layer")
def test_create_flight_gopro_overlay_job_uses_auto_flight_directory_files(
    client: TestClient,
    db_session,
    sample_flight,
    tmp_path,
    monkeypatch,
):
    paragliding_root = tmp_path / "gopro-root"
    input_dir = paragliding_root / "20260315" / "01"
    input_dir.mkdir(parents=True)
    camera_path = input_dir / "camera.mp4"
    first_gpx_path = input_dir / "Zepp-a.GPX"
    second_gpx_path = input_dir / "Zepp-b.gpx"
    old_pip_path = input_dir / "flight-old.mp4"
    new_pip_path = input_dir / "flight-new.MP4"
    previous_overlay_path = input_dir / "flight-overlay.mp4"
    camera_path.write_bytes(b"camera")
    first_gpx_path.write_text("<gpx>first</gpx>")
    second_gpx_path.write_text("<gpx>second</gpx>")
    old_pip_path.write_bytes(b"old")
    new_pip_path.write_bytes(b"new")
    previous_overlay_path.write_bytes(b"already-overlayed")
    sample_flight.video_file_path = str(new_pip_path)
    sample_flight.gopro_overlay_file_path = str(previous_overlay_path)
    db_session.commit()
    os.utime(first_gpx_path, (2, 2))
    os.utime(second_gpx_path, (1, 1))
    os.utime(old_pip_path, (1, 1))
    os.utime(new_pip_path, (2, 2))
    os.utime(previous_overlay_path, (3, 3))
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(paragliding_root))

    expected = {
        "job_id": "job-flight-gopro-auto",
        "status": "queued",
        "progress": 0,
        "message": "queued",
        "layout_id": "parapente-1080",
        "layout_label": "Parapente 1920x1080",
        "output_filename": "final.mp4",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }

    with (
        patch(
            "routes.check_gopro_overlay_dependencies",
            return_value={"gopro_dashboard": True, "ffmpeg": True, "ffprobe": True},
        ),
        patch("routes.create_gopro_overlay_job_from_paths", return_value=expected) as create_job,
    ):
        response = client.post(
            f"{API_PREFIX}/flights/{sample_flight.id}/gopro-overlay",
            data={"output_resolution": "4k"},
        )

    assert response.status_code == 200
    assert create_job.call_args.kwargs["video_path"] == camera_path
    assert create_job.call_args.kwargs["gpx_path"] == first_gpx_path
    assert create_job.call_args.kwargs["pip_path"] == new_pip_path
    assert create_job.call_args.kwargs["output_dir"] == str(input_dir)
    assert create_job.call_args.kwargs["output_filename"] == "Arguel 15-03 14h00-4k.mp4"
    assert create_job.call_args.kwargs["output_resolution"] == "4k"


@pytest.mark.usefixtures("ready_gopro_overlay_layer")
def test_create_flight_gopro_overlay_job_requires_auto_zepp_gpx(
    client: TestClient,
    db_session,
    sample_flight,
    tmp_path,
    monkeypatch,
):
    paragliding_root = tmp_path / "gopro-root"
    input_dir = paragliding_root / "20260315" / "01"
    input_dir.mkdir(parents=True)
    (input_dir / "camera.mp4").write_bytes(b"camera")
    generated_video_path = input_dir / "flight-pip.mp4"
    generated_video_path.write_bytes(b"pip")
    sample_flight.gpx_file_path = None
    sample_flight.video_file_path = str(generated_video_path)
    db_session.commit()
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(paragliding_root))

    with patch(
        "routes.check_gopro_overlay_dependencies",
        return_value={"gopro_dashboard": True, "ffmpeg": True, "ffprobe": True},
    ):
        response = client.post(f"{API_PREFIX}/flights/{sample_flight.id}/gopro-overlay")

    assert response.status_code == 400
    assert response.json()["detail"] == "Flight has no GPX file"


@pytest.mark.usefixtures("ready_gopro_overlay_layer")
def test_create_flight_gopro_overlay_job_uses_daily_departure_index(
    client: TestClient,
    db_session,
    sample_flight,
    tmp_path,
    monkeypatch,
):
    earlier = Flight(
        id="flight-earlier",
        flight_date=date(2026, 3, 15),
        departure_time=datetime(2026, 3, 15, 8, 0),
    )
    db_session.add(earlier)
    db_session.commit()
    paragliding_root = tmp_path / "gopro-root"
    input_dir = paragliding_root / "20260315" / "02"
    input_dir.mkdir(parents=True)
    camera_path = input_dir / "camera.mp4"
    gpx_path = input_dir / "Zepp-track.gpx"
    pip_path = input_dir / "flight-pip.mp4"
    camera_path.write_bytes(b"camera")
    gpx_path.write_text("<gpx />")
    pip_path.write_bytes(b"pip")
    sample_flight.video_file_path = str(pip_path)
    db_session.commit()
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(paragliding_root))

    expected = {
        "job_id": "job-flight-gopro-second",
        "status": "queued",
        "progress": 0,
        "message": "queued",
        "layout_id": "parapente-1080",
        "layout_label": "Parapente 1920x1080",
        "output_filename": "final.mp4",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }

    with (
        patch(
            "routes.check_gopro_overlay_dependencies",
            return_value={"gopro_dashboard": True, "ffmpeg": True, "ffprobe": True},
        ),
        patch("routes.probe_video_resolution", return_value=(1920, 1080)),
        patch("routes.create_gopro_overlay_job_from_paths", return_value=expected) as create_job,
    ):
        response = client.post(f"{API_PREFIX}/flights/{sample_flight.id}/gopro-overlay")

    assert response.status_code == 200
    assert create_job.call_args.kwargs["video_path"] == camera_path
    assert create_job.call_args.kwargs["gpx_path"] == gpx_path
    assert create_job.call_args.kwargs["pip_path"] == pip_path
    assert create_job.call_args.kwargs["output_filename"] == "Arguel 15-03 14h00-4k.mp4"
    assert create_job.call_args.kwargs["output_resolution"] == "4k"


@pytest.mark.usefixtures("ready_gopro_overlay_layer")
def test_create_flight_gopro_overlay_job_uses_explicit_4k_output_resolution(
    client: TestClient,
    db_session,
    sample_flight,
    tmp_path,
    monkeypatch,
):
    paragliding_root = tmp_path / "gopro-root"
    input_dir = paragliding_root / "20260315" / "01"
    input_dir.mkdir(parents=True)
    camera_path = input_dir / "camera.mp4"
    gpx_path = input_dir / "Zepp-track.gpx"
    pip_path = input_dir / "flight-pip.mp4"
    camera_path.write_bytes(b"camera")
    gpx_path.write_text("<gpx />")
    pip_path.write_bytes(b"pip")
    sample_flight.video_file_path = str(pip_path)
    db_session.add(
        VideoExportJob(
            id="export-4k",
            flight_id=sample_flight.id,
            status="completed",
            mode="manual",
            quality="4K",
            fps=15,
            speed=1,
        )
    )
    db_session.commit()
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(paragliding_root))

    expected = {
        "job_id": "job-flight-gopro-auto-4k",
        "status": "queued",
        "progress": 0,
        "message": "queued",
        "layout_id": "parapente-3840",
        "layout_label": "Parapente 3840x2160",
        "output_filename": "Arguel 15-03 14h00-4k.mp4",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }

    with (
        patch(
            "routes.check_gopro_overlay_dependencies",
            return_value={"gopro_dashboard": True, "ffmpeg": True, "ffprobe": True},
        ),
        patch("routes.probe_video_resolution", return_value=(3840, 2160)),
        patch("routes.create_gopro_overlay_job_from_paths", return_value=expected) as create_job,
    ):
        response = client.post(
            f"{API_PREFIX}/flights/{sample_flight.id}/gopro-overlay",
            data={"output_resolution": "4k"},
        )

    assert response.status_code == 200
    assert create_job.call_args.kwargs["video_path"] == camera_path
    assert create_job.call_args.kwargs["gpx_path"] == gpx_path
    assert create_job.call_args.kwargs["pip_path"] == pip_path
    assert create_job.call_args.kwargs["output_dir"] == str(input_dir)
    assert create_job.call_args.kwargs["output_filename"] == "Arguel 15-03 14h00-4k.mp4"
    assert create_job.call_args.kwargs["output_resolution"] == "4k"


@pytest.mark.usefixtures("ready_gopro_overlay_layer")
def test_create_flight_gopro_overlay_job_merges_all_auto_osv_files(
    client: TestClient,
    db_session,
    sample_flight,
    tmp_path,
    monkeypatch,
):
    paragliding_root = tmp_path / "gopro-root"
    input_dir = paragliding_root / "20260315" / "01"
    input_dir.mkdir(parents=True)
    camera_path = input_dir / "camera.mp4"
    gpx_path = input_dir / "Zepp-track.gpx"
    pip_path = input_dir / "flight-pip.mp4"
    first_osv = input_dir / "first.OSV"
    second_osv = input_dir / "second.osv"
    camera_path.write_bytes(b"camera")
    gpx_path.write_text("<gpx />")
    pip_path.write_bytes(b"pip")
    first_osv.write_bytes(b"first")
    second_osv.write_bytes(b"second")
    sample_flight.video_file_path = str(pip_path)
    db_session.commit()
    os.utime(first_osv, (1, 1))
    os.utime(second_osv, (2, 2))
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(paragliding_root))

    expected = {
        "job_id": "job-flight-gopro-osv",
        "status": "queued",
        "progress": 0,
        "message": "queued",
        "layout_id": "parapente-1080",
        "layout_label": "Parapente 1920x1080",
        "output_filename": "final.mp4",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }

    with (
        patch(
            "routes.check_gopro_overlay_dependencies",
            return_value={"gopro_dashboard": True, "ffmpeg": True, "ffprobe": True},
        ),
        patch("routes.probe_video_resolution", return_value=(1920, 1080)),
        patch("routes.create_gopro_overlay_job_from_paths", return_value=expected) as create_job,
    ):
        response = client.post(f"{API_PREFIX}/flights/{sample_flight.id}/gopro-overlay")

    assert response.status_code == 200
    assert create_job.call_args.kwargs["gpx_path"] == gpx_path


@pytest.mark.usefixtures("ready_gopro_overlay_layer")
def test_create_flight_gopro_overlay_job_uses_merged_uploaded_gpx_when_osv_exists(
    client: TestClient,
    db_session,
    sample_flight,
    tmp_path,
    monkeypatch,
):
    paragliding_root = tmp_path / "gopro-root"
    input_dir = paragliding_root / "20260315" / "01"
    input_dir.mkdir(parents=True)
    pip_path = input_dir / "flight-pip.mp4"
    osv_path = input_dir / "flight.osv"
    pip_path.write_bytes(b"pip")
    osv_path.write_bytes(b"osv")
    sample_flight.gpx_file_path = None
    sample_flight.video_file_path = str(pip_path)
    db_session.commit()
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(paragliding_root))

    expected = {
        "job_id": "job-flight-gopro-uploaded-osv",
        "status": "queued",
        "progress": 0,
        "message": "queued",
        "layout_id": "parapente-1080",
        "layout_label": "Parapente 1920x1080",
        "output_filename": "final.mp4",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }

    with (
        patch(
            "routes.check_gopro_overlay_dependencies",
            return_value={"gopro_dashboard": True, "ffmpeg": True, "ffprobe": True},
        ),
        patch("routes.create_gopro_overlay_job", AsyncMock(return_value=expected)) as create_job,
    ):
        response = client.post(
            f"{API_PREFIX}/flights/{sample_flight.id}/gopro-overlay",
            files={
                "video_file": ("camera.mp4", b"camera", "video/mp4"),
                "gpx_file": ("uploaded.gpx", b"<gpx>uploaded</gpx>", "application/gpx+xml"),
            },
        )

    assert response.status_code == 200
    assert create_job.call_args.kwargs["gpx_file"] is not None
    assert create_job.call_args.kwargs["fallback_gpx_path"] is None


def test_merge_osv_files_with_gpx_writes_stable_file_in_flight_directory(
    tmp_path,
    monkeypatch,
) -> None:
    gopro_root = tmp_path / "gopro-overlay"
    gopro_root.mkdir()
    (gopro_root / "osv_merge.py").write_text("# merge")
    input_dir = tmp_path / "20260315" / "01"
    input_dir.mkdir(parents=True)
    first_osv = input_dir / "first.osv"
    second_osv = input_dir / "second.osv"
    source_gpx = input_dir / "Zepp-track.gpx"
    merged_gpx_path = input_dir / "merged-gopro-overlay.gpx"
    first_osv.write_bytes(b"first")
    second_osv.write_bytes(b"second")
    source_gpx.write_text("<gpx>source</gpx>")
    merged_gpx_path.write_text("stale")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_ROOT", str(gopro_root))
    monkeypatch.setattr(config, "GOPRO_OVERLAY_OSV_MERGE_TIMEOUT_SECONDS", 123)

    class Result:
        returncode = 0
        stderr = ""
        stdout = ""

    def fake_run(command, **kwargs):
        Path(command[-1]).write_text("<gpx>merged</gpx>")
        return Result()

    with patch("routes.subprocess.run", side_effect=fake_run) as run:
        result = routes._merge_osv_files_with_gpx([first_osv, second_osv], source_gpx, input_dir)

    assert result == merged_gpx_path
    assert merged_gpx_path.read_text() == "<gpx>merged</gpx>"
    command = run.call_args.args[0]
    assert command[-2:] == [str(source_gpx), str(merged_gpx_path)]
    assert str(input_dir / ".gopro-overlay-work") not in command[-1]
    assert run.call_args.kwargs["timeout"] == 123


def test_worker_merge_osv_files_with_gpx_uses_configured_timeout(
    tmp_path,
    monkeypatch,
) -> None:
    gopro_root = tmp_path / "gopro-overlay"
    gopro_root.mkdir()
    (gopro_root / "osv_merge.py").write_text("# merge")
    input_dir = tmp_path / "20260315" / "01"
    input_dir.mkdir(parents=True)
    source_gpx = input_dir / "Zepp-track.gpx"
    osv_path = input_dir / "flight.osv"
    merged_gpx_path = input_dir / "merged-gopro-overlay.gpx"
    source_gpx.write_text("<gpx>source</gpx>")
    osv_path.write_bytes(b"osv")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_ROOT", str(gopro_root))
    monkeypatch.setattr(config, "GOPRO_OVERLAY_OSV_MERGE_TIMEOUT_SECONDS", 456)

    with (
        patch(
            "gopro_overlay_export.subprocess.Popen",
            side_effect=lambda command, **_: _successful_osv_merge_process(command),
        ) as popen,
        patch("gopro_overlay_export.select.select", return_value=([], [], [])),
        patch("gopro_overlay_export.time.monotonic", side_effect=[0, 0, 455]),
    ):
        result = gopro_overlay_export._merge_osv_files_with_gpx(
            [osv_path],
            source_gpx,
            input_dir,
        )

    assert result == merged_gpx_path
    assert merged_gpx_path.read_text() == "<gpx>merged</gpx>"
    command = popen.call_args.args[0]
    assert command[command.index("--exiftool-timeout") + 1] == str(
        config.GOPRO_OVERLAY_OSV_EXIFTOOL_TIMEOUT_SECONDS
    )


def test_worker_merge_osv_files_with_gpx_streams_progress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gopro_root = tmp_path / "gopro-overlay"
    gopro_root.mkdir()
    (gopro_root / "osv_merge.py").write_text("# merge")
    input_dir = tmp_path / "20260315" / "01"
    input_dir.mkdir(parents=True)
    source_gpx = input_dir / "Zepp-track.gpx"
    osv_path = input_dir / "flight.osv"
    merged_gpx_path = input_dir / "merged-gopro-overlay.gpx"
    source_gpx.write_text("<gpx>source</gpx>")
    osv_path.write_bytes(b"osv")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_ROOT", str(gopro_root))

    class FakeProcess:
        returncode = 0

        def __init__(self, command, **kwargs):
            self.stdout = StringIO("OSV_PROGRESS 20\nOSV_PROGRESS 80\n")
            Path(command[-1]).write_text("<gpx>merged</gpx>")

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return self.returncode

        def terminate(self):
            self.returncode = -15

        def kill(self):
            self.returncode = -9

    updates = []
    merge_progress = []
    with (
        patch("gopro_overlay_export.subprocess.Popen", side_effect=FakeProcess) as popen,
        patch("gopro_overlay_export.select.select", return_value=([True], [], [])),
        patch("gopro_overlay_export._is_job_cancelled", return_value=False),
        patch(
            "gopro_overlay_export._update_job",
            side_effect=lambda job_id, **changes: updates.append(changes),
        ),
    ):
        result = gopro_overlay_export._merge_osv_files_with_gpx(
            [osv_path],
            source_gpx,
            input_dir,
            job_id="job-progress",
            progress_callback=merge_progress.append,
        )

    assert result == merged_gpx_path
    assert popen.call_args.args[0][2] == "--progress"
    assert merge_progress == [20, 80]
    assert [update["progress"] for update in updates] == [11, 14, 15]
    assert updates[-1]["message"] == "OSV telemetry merged"


# REGRESSION CONTRACT — `absolute` is the only merger mode that preserves
# manual GPX calibration. Do not weaken, remove, or change these cases without
# explicit user authorization.
@pytest.mark.parametrize(
    ("gpx_offset", "first_gpx_at", "expected_first_gpx_at"),
    [(295.9, 5.0, "5.000"), (-15.0, -20.0, "0.000")],
)
def test_worker_merge_osv_files_with_gpx_uses_effective_start_offset(
    tmp_path,
    monkeypatch,
    gpx_offset,
    first_gpx_at,
    expected_first_gpx_at,
) -> None:
    gopro_root = tmp_path / "gopro-overlay"
    gopro_root.mkdir()
    (gopro_root / "osv_merge.py").write_text("# merge")
    input_dir = tmp_path / "20260315" / "01"
    input_dir.mkdir(parents=True)
    source_gpx = input_dir / "Zepp-track.gpx"
    osv_path = input_dir / "flight.osv"
    merged_gpx_path = input_dir / "merged-gopro-overlay.gpx"
    source_gpx.write_text(
        "<gpx><metadata><time>2020-01-01T00:00:00Z</time></metadata><trk><trkseg>"
        "<trkpt><time>2026-08-08T09:30:43Z</time></trkpt>"
        "<trkpt><time>2026-08-08T09:37:30Z</time></trkpt>"
        "</trkseg></trk></gpx>"
    )
    osv_path.write_bytes(b"osv")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_ROOT", str(gopro_root))

    class FakeProcess:
        returncode = 0

        def __init__(self, command, **kwargs):
            self.stdout = StringIO("")
            Path(command[-1]).write_text("<gpx>merged</gpx>")

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return self.returncode

        def terminate(self):
            self.returncode = -15

        def kill(self):
            self.returncode = -9

    with (
        patch("gopro_overlay_export.subprocess.Popen", side_effect=FakeProcess) as popen,
        patch("gopro_overlay_export.select.select", return_value=([True], [], [])),
    ):
        result = gopro_overlay_export._merge_osv_files_with_gpx(
            [osv_path],
            source_gpx,
            input_dir,
            gpx_offset=gpx_offset,
            video_duration=421.483,
            first_gpx_at=first_gpx_at,
        )

    assert result == merged_gpx_path
    command = popen.call_args.args[0]
    assert command[command.index("--sync") + 1] == "absolute"
    assert command[command.index("--gpx-offset") + 1] == str(gpx_offset)
    assert command[command.index("--first-gpx-at") + 1] == expected_first_gpx_at
    assert command[-3:] == [str(osv_path), str(source_gpx), str(merged_gpx_path)]


def test_worker_merge_osv_files_with_gpx_writes_log_steps(
    tmp_path,
    monkeypatch,
) -> None:
    gopro_root = tmp_path / "gopro-overlay"
    gopro_root.mkdir()
    (gopro_root / "osv_merge.py").write_text("# merge")
    input_dir = tmp_path / "20260315" / "01"
    input_dir.mkdir(parents=True)
    source_gpx = input_dir / "Zepp-track.gpx"
    osv_path = input_dir / "flight.osv"
    merged_gpx_path = input_dir / "merged-gopro-overlay.gpx"
    log_path = input_dir / "overlay.log"
    source_gpx.write_text("<gpx>source</gpx>")
    osv_path.write_bytes(b"osv")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_ROOT", str(gopro_root))

    with (
        patch(
            "gopro_overlay_export.subprocess.Popen",
            side_effect=lambda command, **_: _successful_osv_merge_process(
                command,
                output="GPX points total: 408\nPoints GPX filtered: 408\n",
            ),
        ),
        patch("gopro_overlay_export.select.select", return_value=([True], [], [])),
    ):
        result = gopro_overlay_export._merge_osv_files_with_gpx(
            [osv_path],
            source_gpx,
            input_dir,
            log_path=log_path,
        )

    assert result == merged_gpx_path
    log_lines = log_path.read_text().splitlines()
    assert any("Merging 1 OSV file(s)" in line for line in log_lines)
    assert any("GPX points total: 408" in line for line in log_lines)
    assert any("Points GPX filtered: 408" in line for line in log_lines)
    assert any("Created merged GPX" in line for line in log_lines)


def test_worker_merge_osv_files_with_gpx_uses_relative_sync_and_camera_duration(
    tmp_path,
    monkeypatch,
) -> None:
    gopro_root = tmp_path / "gopro-overlay"
    gopro_root.mkdir()
    (gopro_root / "osv_merge.py").write_text("# merge")
    input_dir = tmp_path / "20260315" / "01"
    input_dir.mkdir(parents=True)
    source_gpx = input_dir / "Zepp-track.gpx"
    osv_path = input_dir / "flight.osv"
    merged_gpx_path = input_dir / "merged-gopro-overlay.gpx"
    source_gpx.write_text(
        "<gpx><trk><trkseg>"
        "<trkpt><time>2026-03-15T10:00:10Z</time></trkpt>"
        "<trkpt><time>2026-03-15T10:00:40Z</time></trkpt>"
        "</trkseg></trk></gpx>"
    )
    osv_path.write_bytes(b"osv")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_ROOT", str(gopro_root))
    monkeypatch.setattr(gopro_overlay_export, "probe_video_duration", lambda _: 30.0)
    monkeypatch.setattr(
        gopro_overlay_export,
        "probe_video_start_time",
        lambda _: gopro_overlay_export._parse_utc_datetime("2026-03-15T10:00:00Z"),
    )

    with (
        patch(
            "gopro_overlay_export.subprocess.Popen",
            side_effect=lambda command, **_: _successful_osv_merge_process(command),
        ) as popen,
        patch("gopro_overlay_export.select.select", return_value=([], [], [])),
    ):
        result = gopro_overlay_export._merge_osv_files_with_gpx(
            [osv_path],
            source_gpx,
            input_dir,
            video_duration=421.483,
        )

    assert result == merged_gpx_path
    assert merged_gpx_path.read_text() == "<gpx>merged</gpx>"
    command = popen.call_args.args[0]
    assert command[command.index("--sync") + 1] == "absolute"
    assert command[command.index("--video-duration") + 1] == "421.483"
    assert "--first-gpx-at" not in command


def test_worker_merge_osv_files_with_gpx_uses_absolute_osv_timestamps_without_camera(
    tmp_path,
    monkeypatch,
) -> None:
    gopro_root = tmp_path / "gopro-overlay"
    gopro_root.mkdir()
    (gopro_root / "osv_merge.py").write_text("# merge")
    input_dir = tmp_path / "20260315" / "01"
    input_dir.mkdir(parents=True)
    source_gpx = input_dir / "Zepp-track.gpx"
    osv_path = input_dir / "flight.osv"
    merged_gpx_path = input_dir / "merged-gopro-overlay.gpx"
    source_gpx.write_text(
        "<gpx><trk><trkseg>"
        '<trkpt lat="45" lon="5"><time>2026-03-15T10:00:00Z</time></trkpt>'
        "</trkseg></trk></gpx>"
    )
    osv_path.write_bytes(b"osv")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_ROOT", str(gopro_root))

    with (
        patch(
            "gopro_overlay_export.subprocess.Popen",
            side_effect=lambda command, **_: _successful_osv_merge_process(command),
        ) as popen,
        patch("gopro_overlay_export.select.select", return_value=([], [], [])),
    ):
        result = gopro_overlay_export._merge_osv_files_with_gpx(
            [osv_path],
            source_gpx,
            input_dir,
            video_duration=None,
            first_gpx_at=None,
        )

    assert result == merged_gpx_path
    command = popen.call_args.args[0]
    assert command[command.index("--sync") + 1] == "absolute"
    assert "--video-duration" not in command
    assert "--first-gpx-at" not in command
    assert command[-2:] == [str(source_gpx), str(merged_gpx_path)]


def test_worker_merge_osv_files_with_gpx_keeps_source_gpx_when_video_starts_after_gpx(
    tmp_path,
    monkeypatch,
) -> None:
    gopro_root = tmp_path / "gopro-overlay"
    gopro_root.mkdir()
    (gopro_root / "osv_merge.py").write_text("# merge")
    input_dir = tmp_path / "work"
    input_dir.mkdir()
    source_gpx = input_dir / "Zepp-track.gpx"
    osv_path = input_dir / "flight.osv"
    merged_gpx_path = input_dir / "merged-gopro-overlay.gpx"
    source_gpx.write_text(
        "<gpx><trk><trkseg>"
        "<trkpt><time>2026-06-13T08:20:26Z</time></trkpt>"
        "<trkpt><time>2026-06-13T08:20:33Z</time></trkpt>"
        "<trkpt><time>2026-06-13T08:20:34Z</time></trkpt>"
        "<trkpt><time>2026-06-13T08:20:35Z</time></trkpt>"
        "</trkseg></trk></gpx>"
    )
    osv_path.write_bytes(b"osv")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_ROOT", str(gopro_root))
    monkeypatch.setattr(gopro_overlay_export, "probe_video_duration", lambda _: 548.8)
    monkeypatch.setattr(
        gopro_overlay_export,
        "probe_video_start_time",
        lambda _: gopro_overlay_export._parse_utc_datetime("2026-06-13T09:20:34Z"),
    )

    with (
        patch(
            "gopro_overlay_export.subprocess.Popen",
            side_effect=lambda command, **_: _successful_osv_merge_process(command),
        ) as popen,
        patch("gopro_overlay_export.select.select", return_value=([], [], [])),
    ):
        result = gopro_overlay_export._merge_osv_files_with_gpx(
            [osv_path],
            source_gpx,
            input_dir,
        )

    assert result == merged_gpx_path
    command = popen.call_args.args[0]
    assert command[command.index("--sync") + 1] == "absolute"
    assert "--first-gpx-at" not in command
    assert Path(command[-2]) == source_gpx


def test_gopro_overlay_output_resolution_is_rescaled_when_needed(tmp_path, monkeypatch) -> None:
    output_path = tmp_path / "overlay.mp4"
    output_path.write_bytes(b"small")
    scaled_path = gopro_overlay_export._scaled_video_path(output_path)

    def fake_probe(path: Path):
        if path == output_path:
            return (1280, 720)
        if path == scaled_path:
            return (1920, 1080)
        return (None, None)

    class Result:
        returncode = 0
        stderr = ""
        stdout = ""

    def fake_run(command, **kwargs):
        Path(command[-1]).write_bytes(b"scaled")
        return Result()

    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", fake_probe)
    monkeypatch.setattr(gopro_overlay_export, "probe_video_duration", lambda _: 30.0)
    with patch("gopro_overlay_export.subprocess.run", side_effect=fake_run) as run:
        ok, error = gopro_overlay_export._ensure_video_output_resolution(
            output_path,
            1920,
            1080,
        )

    assert ok is True
    assert error is None
    assert output_path.read_bytes() == b"scaled"
    command = run.call_args.args[0]
    assert command[command.index("-vf") + 1] == "scale=w=1920:h=1080:flags=lanczos"
    assert command[command.index("-c:v") + 1] == "libx264"
    assert run.call_args.kwargs["timeout"] == 600


@pytest.mark.parametrize("nvenc_failure", ["nonzero", "timeout"])
def test_gopro_overlay_output_resolution_retries_cuda_failure_on_cpu(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    nvenc_failure: str,
) -> None:
    output_path = tmp_path / "overlay.mp4"
    output_path.write_bytes(b"small")
    scaled_path = gopro_overlay_export._scaled_video_path(output_path)
    log_path = tmp_path / "overlay.log"
    commands: list[list[str]] = []
    timeouts: list[int] = []

    def fake_probe(path: Path) -> tuple[int | None, int | None]:
        if path == output_path:
            return (3840, 2176)
        if path == scaled_path:
            return (3840, 2160)
        return (None, None)

    class Result:
        def __init__(self, returncode: int, stderr: str = "") -> None:
            self.returncode = returncode
            self.stderr = stderr
            self.stdout = ""

    def fake_run(command: list[str], **kwargs: Any) -> Result:
        commands.append(command)
        timeouts.append(kwargs["timeout"])
        if len(commands) == 1:
            if nvenc_failure == "timeout":
                raise gopro_overlay_export.subprocess.TimeoutExpired(command, kwargs["timeout"])
            return Result(1, "NVENC initialization failed")
        scaled_path.write_bytes(b"scaled")
        return Result(0)

    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", fake_probe)
    monkeypatch.setattr(gopro_overlay_export, "probe_video_duration", lambda _: 421.482)
    monkeypatch.setattr(gopro_overlay_export, "select_video_accelerator", lambda _: "nvidia")
    monkeypatch.setattr(gopro_overlay_export, "ffmpeg_supports_cuda_overlay", lambda: True)
    monkeypatch.setattr(gopro_overlay_export.subprocess, "run", fake_run)

    ok, error = gopro_overlay_export._ensure_video_output_resolution(
        output_path,
        3840,
        2160,
        log_path=log_path,
    )

    assert ok is True
    assert error is None
    assert len(commands) == 2
    assert commands[0][commands[0].index("-hwaccel") + 1] == "cuda"
    assert commands[0][commands[0].index("-vf") + 1] == ("scale_cuda=w=3840:h=2160:format=yuv420p")
    assert commands[0][commands[0].index("-c:v") + 1] == "h264_nvenc"
    assert commands[0][commands[0].index("-pix_fmt") + 1] == "cuda"
    assert commands[1][commands[1].index("-vf") + 1] == ("scale=w=3840:h=2160:flags=lanczos")
    assert commands[1][commands[1].index("-c:v") + 1] == "libx264"
    assert commands[1][commands[1].index("-pix_fmt") + 1] == "yuv420p"
    assert timeouts == [8429, 8429]
    log = log_path.read_text()
    expected_detail = (
        "NVENC initialization failed"
        if nvenc_failure == "nonzero"
        else "timed out after 8429 seconds"
    )
    assert "NVENC output scaling failed:" in log
    assert expected_detail in log
    assert "Retrying output scaling with CPU encoding" in log


def test_gopro_overlay_output_resolution_reports_cpu_fallback_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_path = tmp_path / "overlay.mp4"
    output_path.write_bytes(b"small")
    scaled_path = gopro_overlay_export._scaled_video_path(output_path)
    log_path = tmp_path / "overlay.log"
    calls = 0

    class Result:
        returncode = 1
        stderr = "NVENC initialization failed"
        stdout = ""

    def fake_run(command: list[str], **kwargs: Any) -> Result:
        nonlocal calls
        calls += 1
        if calls == 1:
            return Result()
        scaled_path.write_bytes(b"partial")
        raise gopro_overlay_export.subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", lambda _: (3840, 2176))
    monkeypatch.setattr(gopro_overlay_export, "probe_video_duration", lambda _: 421.482)
    monkeypatch.setattr(gopro_overlay_export, "select_video_accelerator", lambda _: "nvidia")
    monkeypatch.setattr(gopro_overlay_export, "ffmpeg_supports_cuda_overlay", lambda: True)
    monkeypatch.setattr(gopro_overlay_export.subprocess, "run", fake_run)

    ok, error = gopro_overlay_export._ensure_video_output_resolution(
        output_path,
        3840,
        2160,
        log_path=log_path,
    )

    assert ok is False
    assert error is not None
    assert "timed out after 8429 seconds" in error
    assert "CPU output scaling failed" in log_path.read_text()
    assert not scaled_path.exists()


@pytest.mark.parametrize("failure", ["missing", "timeout"])
def test_gopro_overlay_output_resolution_logs_direct_scaling_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    output_path = tmp_path / "overlay.mp4"
    output_path.write_bytes(b"small")
    log_path = tmp_path / "overlay.log"

    def fake_run(command: list[str], **kwargs: Any) -> None:
        if failure == "missing":
            raise FileNotFoundError("ffmpeg not found")
        raise gopro_overlay_export.subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", lambda _: (1280, 720))
    monkeypatch.setattr(gopro_overlay_export, "probe_video_duration", lambda _: 30.0)
    monkeypatch.setattr(gopro_overlay_export, "select_video_accelerator", lambda _: "cpu")
    monkeypatch.setattr(gopro_overlay_export.subprocess, "run", fake_run)

    ok, error = gopro_overlay_export._ensure_video_output_resolution(
        output_path,
        1920,
        1080,
        log_path=log_path,
    )

    assert ok is False
    assert error is not None
    expected_detail = "ffmpeg not found" if failure == "missing" else "timed out after 600 seconds"
    assert expected_detail in error
    log = log_path.read_text()
    assert "Output scaling failed:" in log
    assert expected_detail in log


def test_gopro_overlay_output_resolution_noops_when_size_matches(tmp_path, monkeypatch) -> None:
    output_path = tmp_path / "overlay.mp4"
    output_path.write_bytes(b"video")
    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", lambda _: (1920, 1080))

    with patch("gopro_overlay_export.subprocess.run") as run:
        ok, error = gopro_overlay_export._ensure_video_output_resolution(
            output_path,
            1920,
            1080,
        )

    assert ok is True
    assert error is None
    assert not run.called
    assert output_path.read_bytes() == b"video"


def test_gopro_overlay_output_resolution_rejects_invalid_expected_dimensions(tmp_path) -> None:
    output_path = tmp_path / "overlay.mp4"
    output_path.write_bytes(b"video")

    ok, error = gopro_overlay_export._ensure_video_output_resolution(output_path, -1, 1080)

    assert ok is False
    assert error == "Invalid expected dimensions: -1x1080"


def test_gopro_overlay_output_resolution_cleans_scaled_file_on_ffmpeg_error(
    tmp_path,
    monkeypatch,
) -> None:
    output_path = tmp_path / "overlay.mp4"
    output_path.write_bytes(b"small")
    scaled_path = gopro_overlay_export._scaled_video_path(output_path)

    class Result:
        returncode = 1
        stderr = "scale failed"
        stdout = ""

    def fake_run(command, **kwargs):
        Path(command[-1]).write_bytes(b"partial")
        return Result()

    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", lambda _: (1280, 720))
    monkeypatch.setattr(gopro_overlay_export, "probe_video_duration", lambda _: 30.0)
    with patch("gopro_overlay_export.subprocess.run", side_effect=fake_run):
        ok, error = gopro_overlay_export._ensure_video_output_resolution(
            output_path,
            1920,
            1080,
        )

    assert ok is False
    assert error == "scale failed"
    assert not scaled_path.exists()
    assert output_path.read_bytes() == b"small"


def test_gopro_overlay_output_resolution_cleans_scaled_file_on_wrong_scaled_size(
    tmp_path,
    monkeypatch,
) -> None:
    output_path = tmp_path / "overlay.mp4"
    output_path.write_bytes(b"small")
    scaled_path = gopro_overlay_export._scaled_video_path(output_path)

    def fake_probe(path: Path):
        if path == output_path:
            return (1280, 720)
        if path == scaled_path:
            return (1600, 900)
        return (None, None)

    class Result:
        returncode = 0
        stderr = ""
        stdout = ""

    def fake_run(command, **kwargs):
        Path(command[-1]).write_bytes(b"wrong-size")
        return Result()

    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", fake_probe)
    monkeypatch.setattr(gopro_overlay_export, "probe_video_duration", lambda _: 30.0)
    with patch("gopro_overlay_export.subprocess.run", side_effect=fake_run):
        ok, error = gopro_overlay_export._ensure_video_output_resolution(
            output_path,
            1920,
            1080,
        )

    assert ok is False
    assert error == "scaled output resolution is 1600x900, expected 1920x1080"
    assert not scaled_path.exists()
    assert output_path.read_bytes() == b"small"


@pytest.mark.usefixtures("ready_gopro_overlay_layer")
def test_create_flight_gopro_overlay_job_rejects_paths_outside_paragliding_root(
    client: TestClient,
    db_session,
    sample_flight,
    tmp_path,
    monkeypatch,
):
    paragliding_root = tmp_path / "paragliding"
    outside_video = tmp_path / "outside" / "flight.mp4"
    generated_video = paragliding_root / "generated.mp4"
    outside_video.parent.mkdir(parents=True)
    generated_video.parent.mkdir(parents=True)
    outside_video.write_bytes(b"camera")
    generated_video.write_bytes(b"video")
    sample_flight.video_file_path = str(generated_video)
    db_session.commit()
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(paragliding_root))

    with patch(
        "routes.check_gopro_overlay_dependencies",
        return_value={"gopro_dashboard": True, "ffmpeg": True, "ffprobe": True},
    ):
        response = client.post(
            f"{API_PREFIX}/flights/{sample_flight.id}/gopro-overlay",
            data={"video_path": str(outside_video)},
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "GoPro overlay path must be inside the paragliding root"


@pytest.mark.usefixtures("ready_gopro_overlay_layer")
def test_create_flight_gopro_overlay_job_rejects_output_dir_outside_paragliding_root(
    client: TestClient,
    db_session,
    sample_flight,
    tmp_path,
    monkeypatch,
):
    paragliding_root = tmp_path / "paragliding"
    outside_output_dir = tmp_path / "outside"
    db_session.commit()
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(paragliding_root))

    with patch(
        "routes.check_gopro_overlay_dependencies",
        return_value={"gopro_dashboard": True, "ffmpeg": True, "ffprobe": True},
    ):
        response = client.post(
            f"{API_PREFIX}/flights/{sample_flight.id}/gopro-overlay",
            data={"output_dir": str(outside_output_dir)},
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "GoPro overlay path must be inside the paragliding root"


@pytest.mark.usefixtures("ready_gopro_overlay_layer")
def test_create_flight_gopro_overlay_job_requires_gpx_when_no_upload(
    client: TestClient,
    db_session,
    sample_flight,
    tmp_path,
):
    video_path = tmp_path / "flight.mp4"
    video_path.write_bytes(b"video")
    sample_flight.gpx_file_path = None
    sample_flight.video_file_path = str(video_path)
    db_session.commit()

    with patch(
        "routes.check_gopro_overlay_dependencies",
        return_value={"gopro_dashboard": True, "ffmpeg": True, "ffprobe": True},
    ):
        response = client.post(
            f"{API_PREFIX}/flights/{sample_flight.id}/gopro-overlay",
            files={"video_file": ("camera.mp4", b"camera", "video/mp4")},
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "Flight has no GPX file"


@pytest.mark.usefixtures("ready_gopro_overlay_layer")
def test_create_flight_gopro_overlay_job_uses_uploaded_gpx_over_fallback(
    client: TestClient,
    db_session,
    sample_flight,
    tmp_path,
):
    gpx_path = tmp_path / "flight.gpx"
    video_path = tmp_path / "flight.mp4"
    gpx_path.write_text("<gpx />")
    video_path.write_bytes(b"video")
    sample_flight.gpx_file_path = str(gpx_path)
    sample_flight.video_file_path = str(video_path)
    db_session.commit()

    expected = {
        "job_id": "job-flight-gopro-uploaded-gpx",
        "status": "queued",
        "progress": 0,
        "message": "queued",
        "layout_id": "parapente-1080",
        "layout_label": "Parapente 1920x1080",
        "output_filename": "flight-overlay.mp4",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }

    with (
        patch(
            "routes.check_gopro_overlay_dependencies",
            return_value={"gopro_dashboard": True, "ffmpeg": True, "ffprobe": True},
        ),
        patch("routes.create_gopro_overlay_job", AsyncMock(return_value=expected)) as create_job,
    ):
        response = client.post(
            f"{API_PREFIX}/flights/{sample_flight.id}/gopro-overlay",
            files={
                "video_file": ("camera.mp4", b"camera", "video/mp4"),
                "gpx_file": ("uploaded.gpx", b"<gpx />", "application/gpx+xml"),
            },
        )

    assert response.status_code == 200
    assert create_job.call_args.kwargs["gpx_file"] is not None
    assert create_job.call_args.kwargs["fallback_gpx_path"] == gpx_path


@pytest.mark.usefixtures("ready_gopro_overlay_layer")
def test_create_flight_gopro_overlay_job_resolves_relative_paths(
    client: TestClient,
    db_session,
    sample_flight,
    tmp_path,
    monkeypatch,
):
    backend_root = tmp_path / "backend"
    gpx_path = backend_root / "db" / "gpx" / "flight.gpx"
    video_path = tmp_path / "flight.mp4"
    gpx_path.parent.mkdir(parents=True)
    gpx_path.write_text("<gpx />")
    video_path.write_bytes(b"video")
    sample_flight.gpx_file_path = "db/gpx/flight.gpx"
    sample_flight.video_file_path = str(video_path)
    db_session.commit()

    expected = {
        "job_id": "job-flight-gopro-relative",
        "status": "queued",
        "progress": 0,
        "message": "queued",
        "layout_id": "parapente-1080",
        "layout_label": "Parapente 1920x1080",
        "output_filename": "flight-overlay.mp4",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }
    monkeypatch.setattr("flight_file_paths.__file__", str(backend_root / "flight_file_paths.py"))

    with (
        patch(
            "routes.check_gopro_overlay_dependencies",
            return_value={"gopro_dashboard": True, "ffmpeg": True, "ffprobe": True},
        ),
        patch("routes.create_gopro_overlay_job", AsyncMock(return_value=expected)) as create_job,
    ):
        response = client.post(
            f"{API_PREFIX}/flights/{sample_flight.id}/gopro-overlay",
            files={"video_file": ("camera.mp4", b"camera", "video/mp4")},
        )

    assert response.status_code == 200
    assert create_job.call_args.kwargs["fallback_gpx_path"] == gpx_path


@pytest.mark.usefixtures("ready_gopro_overlay_layer")
def test_create_flight_gopro_overlay_job_accepts_provided_pip_without_generated_video(
    client: TestClient,
    db_session,
    sample_flight,
    tmp_path,
    monkeypatch,
):
    paragliding_root = tmp_path / "paragliding"
    gpx_path = tmp_path / "flight.gpx"
    pip_path = paragliding_root / "flight-pip.mp4"
    gpx_path.write_text("<gpx />")
    pip_path.parent.mkdir(parents=True)
    pip_path.write_bytes(b"pip")
    sample_flight.gpx_file_path = str(gpx_path)
    sample_flight.video_file_path = None
    db_session.commit()
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(paragliding_root))
    expected = {
        "job_id": "job-flight-gopro-pip-path",
        "status": "queued",
        "progress": 0,
        "message": "queued",
        "layout_id": "parapente-1080",
        "layout_label": "Parapente 1920x1080",
        "output_filename": "flight-overlay.mp4",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }

    with (
        patch(
            "routes.check_gopro_overlay_dependencies",
            return_value={"gopro_dashboard": True, "ffmpeg": True, "ffprobe": True},
        ),
        patch("routes.create_gopro_overlay_job", AsyncMock(return_value=expected)) as create_job,
    ):
        response = client.post(
            f"{API_PREFIX}/flights/{sample_flight.id}/gopro-overlay",
            files={"video_file": ("camera.mp4", b"camera", "video/mp4")},
            data={"pip_path": str(pip_path)},
        )

    assert response.status_code == 200
    assert response.json()["job_id"] == "job-flight-gopro-pip-path"
    assert create_job.call_args.kwargs["fallback_pip_path"] == pip_path


def test_download_gopro_overlay_rejects_unfinished_job(client: TestClient):
    with patch(
        "routes.get_gopro_overlay_job",
        return_value={"job_id": "job-gopro", "status": "running"},
    ):
        response = client.get(f"{API_PREFIX}/gopro-overlays/jobs/job-gopro/download")

    assert response.status_code == 400
    assert response.json()["detail"] == "GoPro overlay video is not ready"


def test_get_gopro_overlay_job_thumbnail(client: TestClient, tmp_path: Path) -> None:
    output_path = tmp_path / "overlay.mp4"
    output_path.write_bytes(b"overlay")
    thumbnail_path = tmp_path / "overlay-thumbnail.jpg"
    thumbnail_path.write_bytes(b"jpeg")

    with (
        patch(
            "routes.get_gopro_overlay_job",
            return_value={"job_id": "job-gopro", "status": "completed"},
        ),
        patch("routes.gopro_overlay_output_path", return_value=output_path),
        patch("routes.get_video_thumbnail", return_value=thumbnail_path),
    ):
        response = client.get(f"{API_PREFIX}/gopro-overlays/jobs/job-gopro/thumbnail")

    assert response.status_code == 200
    assert response.content == b"jpeg"
    assert response.headers["content-type"] == "image/jpeg"


def test_delete_gopro_overlay_video_removes_completed_output(client: TestClient):
    with patch(
        "routes.delete_gopro_overlay_output",
        return_value={"job_id": "job-gopro", "deleted": True, "path": "/tmp/final.mp4"},
    ):
        response = client.delete(f"{API_PREFIX}/gopro-overlays/jobs/job-gopro/video")

    assert response.status_code == 200
    assert response.json() == {
        "job_id": "job-gopro",
        "deleted": True,
        "path": "/tmp/final.mp4",
        "message": "GoPro overlay video file deleted",
    }


def test_delete_gopro_overlay_video_rejects_running_job(client: TestClient):
    with patch(
        "routes.delete_gopro_overlay_output",
        return_value={"job_id": "job-gopro", "deleted": False, "error": "active"},
    ):
        response = client.delete(f"{API_PREFIX}/gopro-overlays/jobs/job-gopro/video")

    assert response.status_code == 400
    assert response.json()["detail"] == "Cannot delete video for an active overlay"


def test_delete_gopro_overlay_job_endpoint_deletes_job_and_owned_files(client: TestClient):
    deletion_result = {
        "job_id": "job-gopro",
        "deleted": True,
        "files_deleted": 3,
        "dirs_deleted": 1,
        "bytes_deleted": 42,
        "paths_deleted": ["/tmp/final.mp4"],
        "errors": [],
    }
    with patch("routes.delete_gopro_overlay_job", return_value=deletion_result):
        response = client.delete(f"{API_PREFIX}/gopro-overlays/jobs/job-gopro")

    assert response.status_code == 200
    assert response.json() == {
        "job_id": "job-gopro",
        "deleted": True,
        "files_deleted": 3,
        "dirs_deleted": 1,
        "bytes_deleted": 42,
    }


def test_delete_gopro_overlay_job_endpoint_hides_failed_file_path(client: TestClient):
    with patch(
        "routes.delete_gopro_overlay_job",
        return_value={
            "job_id": "job-gopro",
            "deleted": False,
            "files_deleted": 0,
            "dirs_deleted": 0,
            "bytes_deleted": 0,
            "paths_deleted": [],
            "errors": [{"path": "/private/overlay.mp4", "error": "permission denied"}],
        },
    ):
        response = client.delete(f"{API_PREFIX}/gopro-overlays/jobs/job-gopro")

    assert response.status_code == 500
    assert response.json() == {"detail": "Unable to delete overlay files"}


def test_delete_gopro_overlay_job_endpoint_rejects_running_job(client: TestClient):
    with patch(
        "routes.delete_gopro_overlay_job",
        return_value={"job_id": "job-gopro", "deleted": False, "error": "active"},
    ):
        response = client.delete(f"{API_PREFIX}/gopro-overlays/jobs/job-gopro")

    assert response.status_code == 400
    assert response.json()["detail"] == "Cannot delete an active overlay"


def test_delete_gopro_overlay_job_removes_terminal_row_and_work_dir(
    tmp_path,
    test_db,
    monkeypatch,
):
    job_id = "job-gopro-delete"
    work_dir = tmp_path / ".gopro-overlay-work" / job_id
    work_dir.mkdir(parents=True)
    layout_path = work_dir / "layout.xml"
    layout_path.write_text("<layout />")
    output_path = tmp_path / "final.mp4"
    output_path.write_bytes(b"final overlay")
    temp_output_path = tmp_path / "final.part.mp4"
    temp_output_path.write_bytes(b"temporary overlay")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(tmp_path))
    log_path = gopro_overlay_export._gopro_overlay_log_path(job_id)
    log_path.parent.mkdir(parents=True)
    log_path.write_text("Overlay rendering failed\n")

    monkeypatch.setattr(gopro_overlay_export, "SessionLocal", test_db)
    session = test_db()
    try:
        from models import GoproOverlayJob

        session.add(
            GoproOverlayJob(
                id=job_id,
                status="failed",
                progress=100,
                message="Overlay rendering failed",
                error="boom",
                video_path=str(tmp_path / "flight.mp4"),
                gpx_path=str(tmp_path / "track.gpx"),
                layout_id="parapente-1080",
                layout_label="Parapente 1920x1080",
                layout_path=str(layout_path),
                output_path=str(output_path),
                temp_output_path=str(temp_output_path),
                output_filename="final.mp4",
                log_path=str(log_path),
            )
        )
        session.add(
            Flight(
                id="flight-gopro-delete",
                name="Flight GoPro delete",
                flight_date=date(2026, 3, 15),
                gopro_overlay_job_id=job_id,
                gopro_overlay_status="failed",
            )
        )
        session.commit()

        result = delete_gopro_overlay_job(job_id)
    finally:
        session.close()

    assert result is not None
    assert result["deleted"] is True
    assert result["files_deleted"] == 4
    assert not work_dir.exists()
    assert not log_path.exists()
    assert not output_path.exists()
    assert not temp_output_path.exists()
    assert gopro_overlay_export.get_gopro_overlay_job(job_id) is None
    session = test_db()
    try:
        flight = session.get(Flight, "flight-gopro-delete")
        assert flight is not None
        assert flight.gopro_overlay_job_id is None
        assert flight.gopro_overlay_status is None
    finally:
        session.close()


def test_delete_latest_overlay_restores_previous_flight_overlay(
    tmp_path,
    test_db,
    monkeypatch,
):
    from models import GoproOverlayJob

    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(tmp_path))
    monkeypatch.setattr(gopro_overlay_export, "SessionLocal", test_db)
    flight_id = "flight-multiple-overlays"
    previous_output = tmp_path / "flight-1080p.mp4"
    latest_output = tmp_path / "flight-4k.mp4"
    previous_output.write_bytes(b"1080p")
    latest_output.write_bytes(b"4k")

    def overlay_job(
        job_id: str,
        output_path: Path,
        created_at: datetime,
    ) -> GoproOverlayJob:
        work_dir = tmp_path / ".gopro-overlay-work" / job_id
        work_dir.mkdir(parents=True)
        layout_path = work_dir / "layout.xml"
        layout_path.write_text("<layout />")
        return GoproOverlayJob(
            id=job_id,
            flight_id=flight_id,
            status="completed",
            progress=100,
            message="Overlay ready",
            video_path=str(tmp_path / "camera.mp4"),
            gpx_path=str(tmp_path / "track.gpx"),
            layout_id="parapente",
            layout_label="Parapente",
            layout_path=str(layout_path),
            output_path=str(output_path),
            temp_output_path=str(output_path.with_suffix(".part.mp4")),
            output_filename=output_path.name,
            command_json=json.dumps({"gpx_offset": 1.5}),
            created_at=created_at,
            updated_at=created_at,
            completed_at=created_at,
        )

    session = test_db()
    try:
        flight = Flight(
            id=flight_id,
            name="Flight with overlays",
            flight_date=date(2026, 3, 15),
            gopro_overlay_job_id="overlay-4k",
            gopro_overlay_status="completed",
            gopro_overlay_file_path=str(latest_output),
        )
        session.add(flight)
        session.add_all(
            [
                overlay_job("overlay-1080p", previous_output, datetime(2026, 3, 15, 12)),
                overlay_job("overlay-4k", latest_output, datetime(2026, 3, 15, 13)),
            ]
        )
        session.commit()
    finally:
        session.close()

    result = delete_gopro_overlay_job("overlay-4k")

    assert result is not None
    assert result["deleted"] is True
    assert not latest_output.exists()
    assert previous_output.exists()
    session = test_db()
    try:
        flight = session.get(Flight, flight_id)
        assert flight is not None
        assert flight.gopro_overlay_job_id == "overlay-1080p"
        assert flight.gopro_overlay_status == "completed"
        assert flight.gopro_overlay_file_path == str(previous_output)
        assert flight.gopro_overlay_gpx_offset == 1.5
        assert session.get(GoproOverlayJob, "overlay-4k") is None
        assert session.get(GoproOverlayJob, "overlay-1080p") is not None
    finally:
        session.close()


def test_delete_last_overlay_preserves_flight_gpx_offset(
    tmp_path: Path,
    test_db: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from models import GoproOverlayJob

    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(tmp_path))
    monkeypatch.setattr(gopro_overlay_export, "SessionLocal", test_db)
    flight_id = "flight-last-overlay-offset"
    output_path = tmp_path / "flight-overlay.mp4"
    layout_path = tmp_path / "temp" / "gopro-overlay" / "overlay-only" / "layout.xml"
    layout_path.parent.mkdir(parents=True)
    output_path.write_bytes(b"overlay")

    session = test_db()
    try:
        flight = Flight(
            id=flight_id,
            name="Flight with saved offset",
            flight_date=date(2026, 3, 15),
            gopro_overlay_job_id="overlay-only",
            gopro_overlay_status="completed",
            gopro_overlay_file_path=str(output_path),
            gopro_overlay_gpx_offset=2.5,
        )
        session.add(flight)
        session.add(
            GoproOverlayJob(
                id="overlay-only",
                flight_id=flight_id,
                status="completed",
                progress=100,
                message="Overlay ready",
                video_path=str(tmp_path / "camera.mp4"),
                gpx_path=str(tmp_path / "track.gpx"),
                layout_id="parapente",
                layout_label="Parapente",
                layout_path=str(layout_path),
                output_path=str(output_path),
                temp_output_path=str(output_path.with_suffix(".part.mp4")),
                output_filename=output_path.name,
                command_json=json.dumps({"gpx_offset": 2.5}),
                created_at=datetime(2026, 3, 15, 12),
                updated_at=datetime(2026, 3, 15, 12),
                completed_at=datetime(2026, 3, 15, 12),
            )
        )
        session.commit()
    finally:
        session.close()

    result = delete_gopro_overlay_job("overlay-only")

    assert result is not None
    assert result["deleted"] is True
    assert not output_path.exists()
    session = test_db()
    try:
        flight = session.get(Flight, flight_id)
        assert flight is not None
        assert flight.gopro_overlay_job_id is None
        assert flight.gopro_overlay_status is None
        assert flight.gopro_overlay_file_path is None
        assert flight.gopro_overlay_gpx_offset == 2.5
        assert session.get(GoproOverlayJob, "overlay-only") is None
    finally:
        session.close()


def test_overlay_log_survives_work_directory_cleanup(tmp_path, monkeypatch):
    job_id = "job-overlay-persistent-log"
    work_dir = tmp_path / ".gopro-overlay-work" / job_id
    work_dir.mkdir(parents=True)
    layout_path = work_dir / "layout.xml"
    layout_path.write_text("<layout />")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PARAGLIDING_ROOT", str(tmp_path))
    log_path = gopro_overlay_export._gopro_overlay_log_path(job_id)
    gopro_overlay_export._append_job_log(log_path, "Overlay ready")

    gopro_overlay_export._cleanup_gopro_overlay_temp_files(
        {
            "layout_path": str(layout_path),
            "log_path": str(log_path),
            "temp_output_path": str(work_dir / "final.part.mp4"),
        }
    )

    assert not work_dir.exists()
    assert re.fullmatch(
        r"\[\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00\] Overlay ready\n",
        log_path.read_text(),
    )


def test_reconcile_gopro_overlay_flight_refs_clears_missing_active_job(test_db, monkeypatch):
    monkeypatch.setattr(gopro_overlay_export, "SessionLocal", test_db)
    session = test_db()
    try:
        session.add(
            Flight(
                id="flight-orphan-gopro",
                name="Flight orphan GoPro",
                flight_date=date(2026, 3, 15),
                gopro_overlay_job_id="missing-gopro-job",
                gopro_overlay_status="queued",
            )
        )
        session.commit()

        assert gopro_overlay_export.reconcile_gopro_overlay_flight_refs() == 1

        session.expire_all()
        refreshed = session.get(Flight, "flight-orphan-gopro")
        assert refreshed is not None
        assert refreshed.gopro_overlay_job_id is None
        assert refreshed.gopro_overlay_status is None
    finally:
        session.close()


def test_mark_interrupted_jobs_requeues_active_rows_and_preserves_partial_outputs(
    test_db: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(gopro_overlay_export, "SessionLocal", test_db)
    final_output = tmp_path / "final.mp4"
    final_output.write_bytes(b"completed")
    session = test_db()
    try:
        from models import GoproOverlayJob

        jobs = (
            ("job-preparing", "preparing", ".final.job-preparing.part.mp4"),
            ("job-running", "running", ".Vol_test.job-running.part.mp4"),
            ("job-already-failed", "failed", ".final.job-already-failed.part.mp4"),
        )
        temporary_paths = []
        for job_id, status, temporary_name in jobs:
            temporary_path = tmp_path / temporary_name
            temporary_path.write_bytes(b"partial")
            temporary_paths.append(temporary_path)
            session.add(
                GoproOverlayJob(
                    id=job_id,
                    status=status,
                    progress=55,
                    message="Rendering overlay",
                    video_path="video.mp4",
                    gpx_path="track.gpx",
                    layout_id="parapente-1080",
                    layout_label="Parapente 1920x1080",
                    layout_path="layout.xml",
                    output_path=str(final_output),
                    temp_output_path=str(temporary_path),
                    output_filename="final.mp4",
                )
            )
            session.add(
                Flight(
                    id=f"flight-{job_id}",
                    name=f"Flight {job_id}",
                    flight_date=date(2026, 3, 15),
                    gopro_overlay_job_id=job_id,
                    gopro_overlay_status=status,
                )
            )
        session.commit()

        gopro_overlay_export._mark_interrupted_jobs_failed()

        for job_id in ("job-preparing", "job-running"):
            refreshed = gopro_overlay_export.get_gopro_overlay_job(job_id)
            assert refreshed is not None
            assert refreshed["status"] == "queued"
            assert refreshed["message"] == (
                "Overlay interrupted; resuming from the last completed segment"
            )
            refreshed_flight = session.get(Flight, f"flight-{job_id}")
            assert refreshed_flight is not None
            assert refreshed_flight.gopro_overlay_status == "queued"
        already_failed = gopro_overlay_export.get_gopro_overlay_job("job-already-failed")
        assert already_failed is not None
        assert already_failed["message"] == "Rendering overlay"
        assert all(temporary_path.exists() for temporary_path in temporary_paths[:2])
        assert not temporary_paths[2].exists()
        assert final_output.read_bytes() == b"completed"
    finally:
        session.close()


def test_prepare_layout_file_injects_pip_id(tmp_path):
    source = tmp_path / "layout.xml"
    destination = tmp_path / "prepared.xml"
    source.write_text('<layout><component type="video" size="220" /></layout>')

    _prepare_layout_file(source, destination, has_pip=True)

    assert 'id="pip"' in destination.read_text()


def test_prepare_layout_file_removes_pip_without_video(tmp_path):
    source = tmp_path / "layout.xml"
    destination = tmp_path / "prepared.xml"
    source.write_text('<layout><component type="video" size="220" /></layout>')

    _prepare_layout_file(source, destination, has_pip=False)

    assert 'type="video"' not in destination.read_text()


def test_prepare_layout_file_removes_explicit_pip_without_video(tmp_path):
    source = tmp_path / "layout.xml"
    destination = tmp_path / "prepared.xml"
    source.write_text('<layout><component type="video" id="pip" size="220" /></layout>')

    _prepare_layout_file(source, destination, has_pip=False)

    assert 'id="pip"' not in destination.read_text()


def test_prepare_layout_file_removes_video_component_with_default_file_without_video(
    tmp_path: Path,
) -> None:
    source = tmp_path / "layout.xml"
    destination = tmp_path / "prepared.xml"
    source.write_text(
        '<layout><component type="video" file="default-pip.mp4" id="camera" /></layout>'
    )

    _prepare_layout_file(source, destination, has_pip=False)

    assert 'type="video"' not in destination.read_text()


def test_prepare_layout_file_removes_empty_pip_frame_without_video(tmp_path: Path) -> None:
    source = tmp_path / "layout.xml"
    destination = tmp_path / "prepared.xml"
    source.write_text(
        '<layout><translate x="20" y="1540"><frame width="600" height="600">'
        '<component type="video" id="pip" size="600" />'
        "</frame></translate></layout>"
    )

    _prepare_layout_file(source, destination, has_pip=False)

    prepared = destination.read_text()
    assert "translate" not in prepared
    assert "frame" not in prepared
    assert 'type="video"' not in prepared


def test_read_process_updates_drains_output_after_process_exit():
    class ExitedProcess:
        stdout = StringIO("last status line\nTraceback details\n")

        @staticmethod
        def poll() -> int:
            return 1

    process = ExitedProcess()

    assert list(_read_process_updates_from_process(process, "job-id")) == [
        "last status line",
        "Traceback details",
    ]


def test_prepare_layout_file_sets_video_dimensions(tmp_path):
    source = tmp_path / "layout.xml"
    destination = tmp_path / "prepared.xml"
    source.write_text(
        '<layout width="1920" height="1080">'
        '<component type="video" size="220" x="100" y="50" width="300" height="100" />'
        "</layout>"
    )

    _prepare_layout_file(source, destination, has_pip=True, target_width=3840, target_height=2160)

    prepared = destination.read_text()
    assert 'width="3840"' in prepared
    assert 'height="2160"' in prepared
    assert 'id="pip"' in prepared
    assert 'size="440"' in prepared
    assert 'x="200"' in prepared
    assert 'y="100"' in prepared
    assert 'width="600"' in prepared
    assert 'height="200"' in prepared


def test_prepare_layout_file_scales_layout_without_root_dimensions(tmp_path: Path) -> None:
    source = tmp_path / "layout.xml"
    destination = tmp_path / "prepared.xml"
    source.write_text(
        '<layout><composite x="3800" y="1780">'
        '<component type="text" size="64" />'
        "</composite></layout>"
    )

    _prepare_layout_file(
        source,
        destination,
        has_pip=False,
        target_width=1920,
        target_height=960,
        layout_width=3840,
        layout_height=2160,
    )

    prepared = destination.read_text()
    assert 'width="1920"' in prepared
    assert 'height="960"' in prepared
    assert 'x="1900"' in prepared
    assert 'y="791"' in prepared
    assert 'size="30"' in prepared


def test_prepare_layout_file_uses_layout_coordinate_canvas_when_declared(tmp_path: Path) -> None:
    source = tmp_path / "layout.xml"
    destination = tmp_path / "prepared.xml"
    source.write_text(
        '<layout><composite x="3800" y="1780">'
        '<component type="text" size="64" />'
        "</composite></layout>"
    )

    _prepare_layout_file(
        source,
        destination,
        has_pip=False,
        target_width=1920,
        target_height=1080,
        layout_width=1920,
        layout_height=1080,
        layout_coordinate_width=3840,
        layout_coordinate_height=2160,
    )

    prepared = destination.read_text()
    assert 'x="1900"' in prepared
    assert 'y="890"' in prepared
    assert 'size="32"' in prepared


@pytest.mark.parametrize("invalid_dimension", ["0", "-1", "nan", "inf"])
def test_prepare_layout_file_rejects_invalid_root_dimensions(
    tmp_path: Path, invalid_dimension: str
) -> None:
    source = tmp_path / "layout.xml"
    destination = tmp_path / "prepared.xml"
    source.write_text(
        f'<layout width="{invalid_dimension}" height="{invalid_dimension}">'
        '<composite x="3800" y="1780" /></layout>'
    )

    _prepare_layout_file(
        source,
        destination,
        has_pip=False,
        target_width=1920,
        target_height=960,
        layout_width=3840,
        layout_height=2160,
    )

    prepared = destination.read_text()
    assert 'x="1900"' in prepared
    assert 'y="791"' in prepared


def test_gopro_overlay_progress_is_parsed_from_render_output():
    assert _progress_from_output_chunk("Render: 42 [42%] [1.2/s] ETA: 00:10") == 42


def test_gopro_overlay_progress_is_clamped_until_output_is_ready():
    assert _progress_from_output_chunk("Render: 100 [100%]") == 99


def test_gopro_overlay_process_updates_split_carriage_returns():
    class Stream:
        def __init__(self, value: str):
            self.value = value
            self.index = 0

        def read(self, size: int) -> str:
            if self.index >= len(self.value):
                return ""
            chunk = self.value[self.index : self.index + size]
            self.index += size
            return chunk

    assert list(_read_process_updates(Stream("Render: 1%\rRender: 2%\nDone"))) == [
        "Render: 1%",
        "Render: 2%",
        "Done",
    ]


def test_prepare_pip_video_delays_pip_until_gpx_start(tmp_path, monkeypatch):
    video_path = tmp_path / "camera.mp4"
    gpx_path = tmp_path / "track.gpx"
    pip_path = tmp_path / "pip.mp4"
    work_dir = tmp_path / "work"
    video_path.write_bytes(b"video")
    pip_path.write_bytes(b"pip")
    gpx_path.write_text(
        "<gpx><trk><trkseg><trkpt><time>2026-03-15T10:00:05Z</time></trkpt></trkseg></trk></gpx>"
    )
    work_dir.mkdir()
    commands: list[list[str]] = []

    monkeypatch.setattr(
        gopro_overlay_export,
        "probe_video_duration",
        lambda path: 30.0 if path == video_path else 10.0,
    )
    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", lambda _: (640, 480))
    monkeypatch.setattr(
        gopro_overlay_export,
        "probe_video_start_time",
        lambda _: gopro_overlay_export._parse_utc_datetime("2026-03-15T10:00:00Z"),
    )

    class Result:
        returncode = 0
        stderr = ""
        stdout = ""

    def run(command, **_kwargs):
        commands.append(command)
        Path(command[-1]).write_bytes(b"prepared")
        return Result()

    monkeypatch.setattr(gopro_overlay_export.subprocess, "run", run)

    prepared = gopro_overlay_export._prepare_pip_video_for_overlay(
        "job-pip", video_path, gpx_path, pip_path, work_dir
    )

    assert prepared == work_dir / "pip-prepared-job-pip.mp4"
    assert prepared.read_bytes() == b"prepared"
    command = commands[0]
    assert "-ss" not in command
    video_filter = command[command.index("-vf") + 1]
    assert "fps=10" in video_filter
    assert "setpts=PTS-STARTPTS" in video_filter
    assert "tpad=start_mode=add:start=50" in video_filter
    assert "tpad=stop_mode=clone:stop=150" in video_filter
    assert "setpts=N/(10*TB)" in video_filter
    assert command[command.index("-c:v") + 1] == "libx264"


def test_claim_job_for_preparation_allows_only_one_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    class MissingOverlayJobsTableSession:
        def __enter__(self) -> None:
            raise gopro_overlay_export.OperationalError(
                "select", {}, Exception("no such table: gopro_overlay_jobs")
            )

        def __exit__(self, *_args: object) -> bool:
            return False

    job_id = "job-preparation-claim"
    monkeypatch.setattr(gopro_overlay_export, "SessionLocal", MissingOverlayJobsTableSession)
    gopro_overlay_export._JOBS[job_id] = {
        "job_id": job_id,
        "status": gopro_overlay_export._STATUS_QUEUED,
    }

    try:
        claimed = gopro_overlay_export._claim_job_for_preparation(job_id)
        assert claimed is not None
        assert claimed["status"] == gopro_overlay_export._STATUS_PREPARING
        assert gopro_overlay_export._claim_job_for_preparation(job_id) is None
    finally:
        gopro_overlay_export._JOBS.pop(job_id, None)


def test_claim_job_for_preparation_syncs_linked_flight(
    tmp_path: Path, test_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = "job-preparation-flight-sync"
    flight_id = "flight-preparation-flight-sync"
    monkeypatch.setattr(gopro_overlay_export, "SessionLocal", test_db)
    session = test_db()
    try:
        session.add(
            Flight(
                id=flight_id,
                name="Flight preparation sync",
                flight_date=date(2026, 3, 15),
                gopro_overlay_job_id=job_id,
                gopro_overlay_status="queued",
            )
        )
        session.add(
            GoproOverlayJob(
                id=job_id,
                flight_id=flight_id,
                status="queued",
                progress=0,
                message="Overlay queued",
                video_path=str(tmp_path / "camera.mp4"),
                gpx_path=str(tmp_path / "track.gpx"),
                layout_id="parapente-1080",
                layout_label="Parapente 1920x1080",
                layout_path=str(tmp_path / "layout.xml"),
                output_path=str(tmp_path / "overlay.mp4"),
                temp_output_path=str(tmp_path / "overlay.part.mp4"),
                output_filename="overlay.mp4",
            )
        )
        session.commit()
    finally:
        session.close()

    claimed = gopro_overlay_export._claim_job_for_preparation(job_id)

    assert claimed is not None
    assert claimed["status"] == gopro_overlay_export._STATUS_PREPARING
    session = test_db()
    try:
        flight = session.get(Flight, flight_id)
        assert flight is not None
        assert flight.gopro_overlay_status == gopro_overlay_export._STATUS_PREPARING
    finally:
        session.close()


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is required")
def test_prepare_pip_video_keeps_a_decodable_frame_through_camera_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    video_path = tmp_path / "camera.mp4"
    gpx_path = tmp_path / "track.gpx"
    pip_path = tmp_path / "pip.mp4"
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    gpx_path.write_text("<gpx />")

    for path, color, duration in (
        (video_path, "blue", 3),
        (pip_path, "red", 1),
    ):
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"color=c={color}:s=32x32:r=10:d={duration}",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(path),
            ],
            check=True,
        )

    monkeypatch.setattr(gopro_overlay_export, "select_video_accelerator", lambda _: "cpu")

    prepared = gopro_overlay_export._prepare_pip_video_for_overlay(
        "job-pip", video_path, gpx_path, pip_path, work_dir
    )

    assert (gopro_overlay_export.probe_video_duration(prepared) or 0) >= 2.8
    decoded_frame = tmp_path / "prepared-last-frame.raw"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            "2.5",
            "-i",
            str(prepared),
            "-frames:v",
            "1",
            "-f",
            "rawvideo",
            str(decoded_frame),
        ],
        check=True,
    )
    assert decoded_frame.stat().st_size > 0


@pytest.mark.parametrize("nvenc_failure", ["nonzero", "timeout"])
def test_prepare_pip_video_retries_on_cpu_when_nvenc_fails(tmp_path, monkeypatch, nvenc_failure):
    video_path = tmp_path / "camera.mp4"
    gpx_path = tmp_path / "track.gpx"
    pip_path = tmp_path / "pip.mp4"
    work_dir = tmp_path / "work"
    log_path = tmp_path / "job.log"
    video_path.write_bytes(b"video")
    pip_path.write_bytes(b"pip")
    gpx_path.write_text("<gpx><time>2026-03-15T10:00:00Z</time></gpx>")
    work_dir.mkdir()
    commands: list[list[str]] = []

    monkeypatch.setattr(
        gopro_overlay_export,
        "probe_video_duration",
        lambda path: 30.0 if path == video_path else 10.0,
    )
    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", lambda _: (640, 480))
    monkeypatch.setattr(gopro_overlay_export, "select_video_accelerator", lambda _: "nvidia")
    monkeypatch.setattr(
        gopro_overlay_export,
        "probe_video_start_time",
        lambda _: gopro_overlay_export._parse_utc_datetime("2026-03-15T10:00:00Z"),
    )

    class Result:
        def __init__(self, returncode: int, stderr: str = "") -> None:
            self.returncode = returncode
            self.stderr = stderr
            self.stdout = ""

    def run(command, **_kwargs):
        commands.append(command)
        if len(commands) == 1:
            if nvenc_failure == "timeout":
                raise gopro_overlay_export.subprocess.TimeoutExpired(command, 600)
            return Result(1, "Cannot load libcuda.so.1")
        Path(command[-1]).write_bytes(b"prepared")
        return Result(0)

    monkeypatch.setattr(gopro_overlay_export.subprocess, "run", run)

    prepared = gopro_overlay_export._prepare_pip_video_for_overlay(
        "job-pip", video_path, gpx_path, pip_path, work_dir, log_path=log_path
    )

    assert prepared.read_bytes() == b"prepared"
    assert len(commands) == 2
    assert commands[0][commands[0].index("-c:v") + 1] == "h264_nvenc"
    assert commands[1][commands[1].index("-c:v") + 1] == "libx264"
    assert "setpts=PTS-STARTPTS" in commands[1][commands[1].index("-vf") + 1]
    log = log_path.read_text()
    assert "NVENC PIP preparation failed:" in log
    expected_detail = (
        "Cannot load libcuda.so.1" if nvenc_failure == "nonzero" else "timed out after 600 seconds"
    )
    assert expected_detail in log
    assert "Retrying PIP preparation with CPU encoding" in log


def test_prepare_pip_video_trims_pip_when_camera_starts_after_gpx(tmp_path, monkeypatch):
    video_path = tmp_path / "camera.mp4"
    gpx_path = tmp_path / "track.gpx"
    pip_path = tmp_path / "pip.mp4"
    work_dir = tmp_path / "work"
    video_path.write_bytes(b"video")
    pip_path.write_bytes(b"pip")
    gpx_path.write_text("<gpx><time>2026-03-15T10:00:00Z</time></gpx>")
    work_dir.mkdir()
    commands: list[list[str]] = []

    monkeypatch.setattr(
        gopro_overlay_export,
        "probe_video_duration",
        lambda path: 30.0 if path == video_path else 20.0,
    )
    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", lambda _: (640, 480))
    monkeypatch.setattr(
        gopro_overlay_export,
        "probe_video_start_time",
        lambda _: gopro_overlay_export._parse_utc_datetime("2026-03-15T10:00:05Z"),
    )

    class Result:
        returncode = 0
        stderr = ""
        stdout = ""

    def run(command, **_kwargs):
        commands.append(command)
        Path(command[-1]).write_bytes(b"prepared")
        return Result()

    monkeypatch.setattr(gopro_overlay_export.subprocess, "run", run)

    prepared = gopro_overlay_export._prepare_pip_video_for_overlay(
        "job-pip", video_path, gpx_path, pip_path, work_dir
    )

    assert prepared.exists()
    command = commands[0]
    assert command[command.index("-ss") + 1] == "5.000"
    assert "tpad=stop_mode=clone:stop=150" in command[command.index("-vf") + 1]
    assert command[command.index("-c:v") + 1] == "libx264"


def test_prepare_pip_video_auto_aligns_start_time_by_timezone_offset(tmp_path, monkeypatch):
    video_path = tmp_path / "camera.mp4"
    gpx_path = tmp_path / "track.gpx"
    pip_path = tmp_path / "pip.mp4"
    work_dir = tmp_path / "work"
    video_path.write_bytes(b"video")
    pip_path.write_bytes(b"pip")
    gpx_path.write_text(
        "<gpx><trk><trkseg><trkpt><time>2026-03-15T10:00:00Z</time></trkpt></trkseg></trk></gpx>"
    )
    work_dir.mkdir()
    commands: list[list[str]] = []

    monkeypatch.setattr(
        gopro_overlay_export,
        "probe_video_duration",
        lambda path: 30.0 if path == video_path else 10.0,
    )
    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", lambda _: (640, 480))
    monkeypatch.setattr(
        gopro_overlay_export,
        "probe_video_start_time",
        lambda _: gopro_overlay_export._parse_utc_datetime("2026-03-15T11:00:00Z"),
    )

    class Result:
        returncode = 0
        stderr = ""
        stdout = ""

    def run(command, **_kwargs):
        commands.append(command)
        Path(command[-1]).write_bytes(b"prepared")
        return Result()

    monkeypatch.setattr(gopro_overlay_export.subprocess, "run", run)

    prepared = gopro_overlay_export._prepare_pip_video_for_overlay(
        "job-pip", video_path, gpx_path, pip_path, work_dir
    )

    assert prepared == work_dir / "pip-prepared-job-pip.mp4"
    assert prepared.read_bytes() == b"prepared"
    command = commands[0]
    assert "tpad=stop_mode=clone:stop=200" in command[command.index("-vf") + 1]
    assert command[command.index("-c:v") + 1] == "libx264"


def test_prepare_pip_video_uses_merged_gpx_timeline_without_creation_time(tmp_path, monkeypatch):
    video_path = tmp_path / "camera.mp4"
    gpx_path = tmp_path / "track.gpx"
    pip_path = tmp_path / "pip.mp4"
    work_dir = tmp_path / "work"
    video_path.write_bytes(b"video")
    pip_path.write_bytes(b"pip")
    gpx_path.write_text("<gpx><time>2026-08-08T09:30:43Z</time></gpx>")
    work_dir.mkdir()
    commands: list[list[str]] = []

    monkeypatch.setattr(
        gopro_overlay_export,
        "probe_video_duration",
        lambda path: 421.483 if path == video_path else 407.0,
    )
    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", lambda _: (640, 480))
    monkeypatch.setattr(gopro_overlay_export, "probe_video_start_time", lambda _: None)

    class Result:
        returncode = 0
        stderr = ""
        stdout = ""

    def run(command, **_kwargs):
        commands.append(command)
        Path(command[-1]).write_bytes(b"prepared")
        return Result()

    monkeypatch.setattr(gopro_overlay_export.subprocess, "run", run)

    prepared = gopro_overlay_export._prepare_pip_video_for_overlay(
        "job-pip",
        video_path,
        gpx_path,
        pip_path,
        work_dir,
        timeline_start=gopro_overlay_export._parse_utc_datetime("2026-08-08T09:30:28.517Z"),
    )

    assert prepared.exists()
    command = commands[0]
    assert "-ss" not in command
    video_filter = command[command.index("-vf") + 1]
    assert "tpad=start_mode=add:start=145" in video_filter
    assert "stop_mode" not in video_filter


def test_prepare_pip_video_applies_manual_gpx_offset_to_shared_timeline(tmp_path, monkeypatch):
    video_path = tmp_path / "camera.mp4"
    gpx_path = tmp_path / "track.gpx"
    pip_path = tmp_path / "pip.mp4"
    work_dir = tmp_path / "work"
    video_path.write_bytes(b"video")
    pip_path.write_bytes(b"pip")
    gpx_path.write_text("<gpx><time>2026-08-08T09:30:43Z</time></gpx>")
    work_dir.mkdir()
    commands: list[list[str]] = []

    monkeypatch.setattr(
        gopro_overlay_export,
        "probe_video_duration",
        lambda path: 421.483 if path == video_path else 407.0,
    )
    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", lambda _: (640, 480))

    class Result:
        returncode = 0
        stderr = ""
        stdout = ""

    def run(command, **_kwargs):
        commands.append(command)
        Path(command[-1]).write_bytes(b"prepared")
        return Result()

    monkeypatch.setattr(gopro_overlay_export.subprocess, "run", run)

    gopro_overlay_export._prepare_pip_video_for_overlay(
        "job-pip",
        video_path,
        gpx_path,
        pip_path,
        work_dir,
        timeline_start=gopro_overlay_export._parse_utc_datetime("2026-08-08T09:30:28.517Z"),
        gpx_offset=2.5,
    )

    video_filter = commands[0][commands[0].index("-vf") + 1]
    assert "tpad=start_mode=add:start=170" in video_filter


def test_prepare_queued_job_uses_prepared_pip_path_with_matching_gpx_offset(
    tmp_path, monkeypatch, test_db
):
    layout_dir = tmp_path / "layouts"
    layout_dir.mkdir()
    (layout_dir / "layout_parapente_1080.xml").write_text("<layout />")
    video_path = tmp_path / "source.mp4"
    gpx_path = tmp_path / "source.gpx"
    pip_path = tmp_path / "pip.mp4"
    prepared_pip_path = tmp_path / "prepared-pip.mp4"
    video_path.write_bytes(b"video")
    gpx_path.write_text(
        '<gpx xmlns="http://www.topografix.com/GPX/1/1"><trk><trkseg>'
        '<trkpt lat="45" lon="5"><time>2026-08-08T09:30:43Z</time></trkpt>'
        "</trkseg></trk></gpx>"
    )
    pip_path.write_bytes(b"pip")
    prepared_pip_path.write_bytes(b"prepared")
    pip_calls: list[dict] = []
    monkeypatch.setattr(config, "GOPRO_OVERLAY_LAYOUT_DIR", str(layout_dir))
    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", lambda _: (1920, 1080))
    monkeypatch.setattr(
        gopro_overlay_export,
        "probe_video_start_time",
        lambda _: gopro_overlay_export._parse_utc_datetime("2026-08-08T09:30:28.517Z"),
    )
    monkeypatch.setattr(gopro_overlay_export, "SessionLocal", test_db)

    def fake_prepare_pip(*_args, **kwargs):
        pip_calls.append(kwargs)
        return prepared_pip_path

    monkeypatch.setattr(gopro_overlay_export, "_prepare_pip_video_for_overlay", fake_prepare_pip)

    job = create_gopro_overlay_job_from_paths(
        video_path=video_path,
        gpx_path=gpx_path,
        pip_path=pip_path,
        layout_id="parapente-1080",
        output_filename="overlay.mp4",
        gpx_offset=2.5,
    )
    queued_job = gopro_overlay_export.get_gopro_overlay_job(job["job_id"], include_command=True)
    assert queued_job is not None
    assert queued_job["render_method"] is None
    assert "render_method" not in queued_job["command"]

    prepared = gopro_overlay_export._prepare_queued_job(job["job_id"], queued_job)

    assert prepared is not None
    assert Path(prepared["pip_path"]) == prepared_pip_path
    assert pip_calls[0]["gpx_offset"] == 2.5
    render_gpx_path = Path(prepared["command"]["render_gpx_path"])
    assert render_gpx_path.name.startswith("gpx-offset-")
    assert "2026-08-08T09:30:45.500000Z" in render_gpx_path.read_text()
    assert prepared["command"]["video_time_start"] == "video-created"


@pytest.mark.parametrize("with_osv", [False, True])
def test_prepare_overlay_only_job_applies_gpx_offset(
    tmp_path: Path,
    monkeypatch,
    test_db,
    with_osv: bool,
) -> None:
    layout_dir = tmp_path / "layouts"
    layout_dir.mkdir()
    (layout_dir / "layout_parapente_1080.xml").write_text("<layout />")
    video_path = tmp_path / "source.mp4"
    gpx_path = tmp_path / "source.gpx"
    video_path.write_bytes(b"video")
    gpx_contents = (
        '<gpx xmlns="http://www.topografix.com/GPX/1/1"><trk><trkseg>'
        '<trkpt lat="45" lon="5"><time>2026-08-08T09:30:43Z</time></trkpt>'
        "</trkseg></trk></gpx>"
    )
    gpx_path.write_text(gpx_contents)
    if with_osv:
        (tmp_path / "source.osv").write_bytes(b"osv")

    monkeypatch.setattr(config, "GOPRO_OVERLAY_LAYOUT_DIR", str(layout_dir))
    monkeypatch.setattr(gopro_overlay_export, "SessionLocal", test_db)
    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", lambda _: (1920, 1080))
    monkeypatch.setattr(gopro_overlay_export, "probe_video_start_time", lambda _: None)
    monkeypatch.setattr(gopro_overlay_export, "probe_video_duration", lambda _: 120.0)
    if with_osv:
        enriched_path = tmp_path / "enriched.gpx"
        enriched_path.write_text(gpx_contents)
        monkeypatch.setattr(
            gopro_overlay_export,
            "ensure_enriched_gpx",
            lambda *_args, **_kwargs: enriched_path,
        )

    job = create_gopro_overlay_job_from_paths(
        video_path=video_path,
        gpx_path=gpx_path,
        pip_path=None,
        layout_id="parapente-1080",
        output_filename="overlay.webm",
        gpx_offset=2.5,
        overlay_only=True,
    )
    queued_job = gopro_overlay_export.get_gopro_overlay_job(job["job_id"], include_command=True)
    assert queued_job is not None

    prepared = gopro_overlay_export._prepare_queued_job(job["job_id"], queued_job)

    assert prepared is not None
    render_gpx_path = Path(prepared["command"]["render_gpx_path"])
    assert render_gpx_path.name.startswith("gpx-offset-")
    render_gpx = render_gpx_path.read_text()
    assert '<gpx xmlns="http://www.topografix.com/GPX/1/1"' in render_gpx
    assert "<ns0:" not in render_gpx
    assert "2026-08-08T09:30:45.500000Z" in render_gpx


def test_prepare_queued_job_omits_unreliable_file_time_for_render_timeline(
    tmp_path, monkeypatch, test_db
):
    layout_dir = tmp_path / "layouts"
    layout_dir.mkdir()
    (layout_dir / "layout_parapente_1080.xml").write_text("<layout />")
    video_path = tmp_path / "source.mp4"
    gpx_path = tmp_path / "source.gpx"
    video_path.write_bytes(b"video")
    gpx_path.write_text("<gpx />")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_LAYOUT_DIR", str(layout_dir))
    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", lambda _: (1920, 1080))
    monkeypatch.setattr(gopro_overlay_export, "probe_video_start_time", lambda _: None)
    monkeypatch.setattr(gopro_overlay_export, "SessionLocal", test_db)

    job = create_gopro_overlay_job_from_paths(
        video_path=video_path,
        gpx_path=gpx_path,
        pip_path=None,
        layout_id="parapente-1080",
        output_filename="overlay.mp4",
    )
    queued_job = gopro_overlay_export.get_gopro_overlay_job(job["job_id"], include_command=True)
    assert queued_job is not None

    prepared = gopro_overlay_export._prepare_queued_job(job["job_id"], queued_job)

    assert prepared is not None
    assert "video_time_start" not in prepared["command"]


@pytest.mark.asyncio
async def test_create_gopro_overlay_job_cleans_uploads_after_validation_failure(
    tmp_path,
    monkeypatch,
):
    upload_dir = tmp_path / "uploads"
    monkeypatch.setattr(gopro_overlay_export, "_UPLOAD_WORK_ROOT", upload_dir)
    monkeypatch.setattr(config, "GOPRO_OVERLAY_LAYOUT_DIR", str(tmp_path / "layouts"))
    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", lambda _: (1920, 1080))

    with pytest.raises(ValueError, match="Unknown layout"):
        await create_gopro_overlay_job(
            video_file=_upload("flight.mp4", b"video"),
            gpx_file=_upload("flight.gpx", b"<gpx />"),
            pip_file=None,
            layout_id="missing-layout",
            output_filename="flight-overlay.mp4",
        )

    assert not upload_dir.exists() or not any(upload_dir.iterdir())


@pytest.mark.asyncio
async def test_create_gopro_overlay_job_uses_job_unique_output_paths(
    tmp_path,
    monkeypatch,
    test_db,
):
    upload_dir = tmp_path / "uploads"
    layout_dir = tmp_path / "layouts"
    layout_dir.mkdir()
    (layout_dir / "layout_parapente_1080.xml").write_text("<layout />")
    monkeypatch.setattr(gopro_overlay_export, "_UPLOAD_WORK_ROOT", upload_dir)
    monkeypatch.setattr(config, "GOPRO_OVERLAY_LAYOUT_DIR", str(layout_dir))
    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", lambda _: (1920, 1080))
    monkeypatch.setattr(gopro_overlay_export, "SessionLocal", test_db)

    with (
        patch(
            "gopro_overlay_export.asyncio.to_thread",
            AsyncMock(side_effect=lambda func, *args, **kwargs: func(*args, **kwargs)),
        ) as to_thread,
    ):
        first = await create_gopro_overlay_job(
            video_file=_upload("flight.mp4", b"video"),
            gpx_file=_upload("flight.gpx", b"<gpx />"),
            pip_file=None,
            layout_id="parapente-1080",
            output_filename="overlay.mp4",
        )
        second = await create_gopro_overlay_job(
            video_file=_upload("flight.mp4", b"video"),
            gpx_file=_upload("flight.gpx", b"<gpx />"),
            pip_file=None,
            layout_id="parapente-1080",
            output_filename="overlay.mp4",
        )

    assert first["output_filename"] == "overlay.mp4"
    assert second["output_filename"] == "overlay.mp4"
    assert first["output_path"] != second["output_path"]
    assert Path(first["output_path"]).parent.name == first["job_id"]
    assert Path(second["output_path"]).parent.name == second["job_id"]
    assert first["temp_output_path"].endswith(".part.mp4")
    assert gopro_overlay_export.get_gopro_overlay_job(first["job_id"])["status"] == "queued"
    assert to_thread.call_count == 2
    assert to_thread.call_args.args[0] is gopro_overlay_export._create_gopro_overlay_job_from_paths


def test_create_gopro_overlay_job_from_paths_rejects_unsupported_input_before_workdir(
    tmp_path,
):
    work_root = tmp_path / ".gopro-overlay-work"

    with pytest.raises(ValueError, match="Unsupported file extension '.avi'"):
        create_gopro_overlay_job_from_paths(
            video_path=tmp_path / "flight.avi",
            gpx_path=tmp_path / "flight.gpx",
            pip_path=None,
            layout_id="parapente-1080",
            output_filename="overlay.mp4",
        )

    assert not work_root.exists()


def test_create_gopro_overlay_job_from_paths_defers_input_copy_to_worker_preparation(
    tmp_path,
    monkeypatch,
    test_db,
):
    layout_dir = tmp_path / "layouts"
    layout_dir.mkdir()
    (layout_dir / "layout_parapente_1080.xml").write_text("<layout />")
    video_path = tmp_path / "source.mp4"
    gpx_path = tmp_path / "source.gpx"
    video_path.write_bytes(b"video")
    gpx_path.write_text("<gpx />")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_LAYOUT_DIR", str(layout_dir))
    monkeypatch.setattr(
        gopro_overlay_export,
        "probe_video_resolution",
        lambda _: pytest.fail("video probing should be deferred to worker preparation"),
    )
    monkeypatch.setattr(gopro_overlay_export, "SessionLocal", test_db)

    job = create_gopro_overlay_job_from_paths(
        video_path=video_path,
        gpx_path=gpx_path,
        pip_path=None,
        layout_id="parapente-1080",
        output_filename="overlay.mp4",
    )

    work_dir = gopro_overlay_export._path_job_work_dir(video_path, job["job_id"])
    assert Path(job["video_path"]) == video_path
    assert Path(job["gpx_path"]) == gpx_path
    assert Path(job["output_path"]) == tmp_path / "overlay.mp4"

    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", lambda _: (1920, 1080))
    queued_job = gopro_overlay_export.get_gopro_overlay_job(job["job_id"], include_command=True)
    assert queued_job is not None

    prepared = gopro_overlay_export._prepare_queued_job(job["job_id"], queued_job)

    assert prepared is not None
    assert prepared["status"] == "queued"
    assert Path(prepared["video_path"]) == video_path
    assert Path(prepared["gpx_path"]) == gpx_path
    assert Path(prepared["command"]["render_gpx_path"]).parent == work_dir
    assert Path(prepared["command"]["render_gpx_path"]).read_text() == "<gpx />"
    assert prepared["video_width"] == 1920
    assert prepared["video_height"] == 1080


def test_create_gopro_overlay_job_without_database_keeps_render_method_shape(tmp_path, monkeypatch):
    layout_dir = tmp_path / "layouts"
    layout_dir.mkdir()
    (layout_dir / "layout_parapente_1080.xml").write_text("<layout />")
    video_path = tmp_path / "source.mp4"
    gpx_path = tmp_path / "source.gpx"
    video_path.write_bytes(b"video")
    gpx_path.write_text("<gpx />")

    class MissingOverlayJobsTableSession:
        def __enter__(self) -> None:
            raise gopro_overlay_export.OperationalError(
                "select", {}, Exception("no such table: gopro_overlay_jobs")
            )

        def __exit__(self, *_args: object) -> bool:
            return False

    monkeypatch.setattr(config, "GOPRO_OVERLAY_LAYOUT_DIR", str(layout_dir))
    monkeypatch.setattr(gopro_overlay_export, "SessionLocal", MissingOverlayJobsTableSession)
    monkeypatch.setattr(gopro_overlay_export, "_enqueue_existing_gopro_overlay_job", lambda _: None)

    job = create_gopro_overlay_job_from_paths(
        video_path=video_path,
        gpx_path=gpx_path,
        pip_path=None,
        layout_id="parapente-1080",
        output_filename="overlay.mp4",
    )

    try:
        assert job["render_method"] is None
        assert gopro_overlay_export.get_gopro_overlay_job(job["job_id"])["render_method"] is None
    finally:
        gopro_overlay_export._JOBS.pop(job["job_id"], None)


def test_auto_layout_selection_uses_4k_layout_for_4k_source():
    selected = gopro_overlay_export._nearest_layout(3840, 2160)

    assert selected.id == "parapente-3840"


@pytest.mark.parametrize(
    (
        "source_resolution",
        "output_resolution",
        "requested_layout_id",
        "expected_layout_id",
        "expected_layout_filename",
        "expected_resolution",
        "expected_geometry",
    ),
    [
        (
            (3840, 2160),
            "1080p",
            None,
            "parapente-3840",
            "layout_parapente_3840.xml",
            (1920, 1080),
            ("220", "100", "50"),
        ),
        (
            (1920, 1080),
            "4k",
            None,
            "parapente-1080",
            "layout_parapente_1080.xml",
            (3840, 2160),
            ("440", "200", "100"),
        ),
        (
            (3840, 2160),
            "1080p",
            "parapente-1080",
            "parapente-1080",
            "layout_parapente_1080.xml",
            (1920, 1080),
            ("220", "100", "50"),
        ),
    ],
)
def test_worker_preparation_uses_source_layout_unless_explicitly_requested(
    tmp_path,
    monkeypatch,
    test_db,
    source_resolution,
    output_resolution,
    requested_layout_id,
    expected_layout_id,
    expected_layout_filename,
    expected_resolution,
    expected_geometry,
):
    layout_dir = tmp_path / "layouts"
    layout_dir.mkdir()
    (layout_dir / "layout_parapente_1080.xml").write_text(
        '<layout width="1920" height="1080">'
        '<component type="video" size="220" x="100" y="50" width="300" height="100" />'
        "</layout>"
    )
    (layout_dir / "layout_parapente_3840.xml").write_text(
        '<layout width="3840" height="2160">'
        '<component type="video" size="440" x="200" y="100" width="600" height="200" />'
        "</layout>"
    )
    video_path = tmp_path / "source.mp4"
    gpx_path = tmp_path / "source.gpx"
    pip_path = tmp_path / "pip.mp4"
    video_path.write_bytes(b"video")
    gpx_path.write_text("<gpx />")
    pip_path.write_bytes(b"pip")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_LAYOUT_DIR", str(layout_dir))
    monkeypatch.setattr(config, "GOPRO_OVERLAY_MAX_AUTO_LAYOUT_WIDTH", 1920)
    monkeypatch.setattr(config, "GOPRO_OVERLAY_MAX_AUTO_LAYOUT_HEIGHT", 1080)
    monkeypatch.setattr(
        gopro_overlay_export,
        "_layout_path",
        lambda layout: layout_dir / layout.path,
    )
    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", lambda _: source_resolution)
    monkeypatch.setattr(
        gopro_overlay_export,
        "_prepare_pip_video_for_overlay",
        lambda _job_id, _video, _gpx, pip, _work_dir, **_kwargs: pip,
    )
    monkeypatch.setattr(
        gopro_overlay_export,
        "_prepare_pip_video_for_overlay",
        lambda _job_id, _video, _gpx, pip, _work_dir, **_kwargs: pip,
    )
    monkeypatch.setattr(gopro_overlay_export, "SessionLocal", test_db)

    job = create_gopro_overlay_job_from_paths(
        video_path=video_path,
        gpx_path=gpx_path,
        pip_path=pip_path,
        layout_id=requested_layout_id,
        output_filename="overlay.mp4",
        output_resolution=output_resolution,
    )
    queued_job = gopro_overlay_export.get_gopro_overlay_job(job["job_id"], include_command=True)
    assert queued_job is not None

    prepared = gopro_overlay_export._prepare_queued_job(job["job_id"], queued_job)

    assert prepared is not None
    assert prepared["layout_id"] == expected_layout_id
    assert Path(prepared["layout_path"]).name == expected_layout_filename
    assert prepared["video_width"] == expected_resolution[0]
    assert prepared["video_height"] == expected_resolution[1]
    prepared_layout = Path(prepared["layout_path"]).read_text()
    assert f'width="{expected_resolution[0]}"' in prepared_layout
    assert f'height="{expected_resolution[1]}"' in prepared_layout
    assert 'id="pip"' in prepared_layout
    assert f'size="{expected_geometry[0]}"' in prepared_layout
    assert f'x="{expected_geometry[1]}"' in prepared_layout
    assert f'y="{expected_geometry[2]}"' in prepared_layout


def test_worker_preparation_merges_osv_files_before_rendering(
    tmp_path,
    monkeypatch,
    test_db,
):
    layout_dir = tmp_path / "layouts"
    layout_dir.mkdir()
    (layout_dir / "layout_parapente_1080.xml").write_text("<layout />")
    video_path = tmp_path / "source.mp4"
    gpx_path = tmp_path / "source.gpx"
    pip_path = tmp_path / "pip.mp4"
    first_osv = tmp_path / "first.OSV"
    second_osv = tmp_path / "second.osv"
    video_path.write_bytes(b"video")
    gpx_path.write_text("<gpx />")
    pip_path.write_bytes(b"pip")
    first_osv.write_bytes(b"first")
    second_osv.write_bytes(b"second")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_LAYOUT_DIR", str(layout_dir))
    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", lambda _: (1920, 1080))
    monkeypatch.setattr(gopro_overlay_export, "SessionLocal", test_db)

    job = create_gopro_overlay_job_from_paths(
        video_path=video_path,
        gpx_path=gpx_path,
        pip_path=pip_path,
        layout_id="parapente-1080",
        output_filename="overlay.mp4",
    )
    queued_job = gopro_overlay_export.get_gopro_overlay_job(job["job_id"], include_command=True)
    assert queued_job is not None

    def merge_osv_files(osv_paths, source_gpx, staging_dir, **kwargs):
        return _write_usable_gpx(staging_dir / "merged-gopro-overlay.gpx")

    with patch(
        "gopro_overlay_export._merge_osv_files_with_gpx",
        side_effect=merge_osv_files,
    ) as merge_osv:
        prepared = gopro_overlay_export._prepare_queued_job(job["job_id"], queued_job)

    assert prepared is not None
    assert merge_osv.call_args.args[0] == [first_osv, second_osv]
    assert merge_osv.call_args.args[1] == gpx_path
    assert merge_osv.call_args.args[2].parent == video_path.parent / "temp" / "gpx-enrichment"
    assert merge_osv.call_args.args[2].name.startswith(".merged-gopro-overlay-")
    assert prepared["command"]["render_gpx_path"] == str(
        gopro_overlay_export.enriched_gpx_path(video_path.parent)
    )


def test_worker_preparation_migrates_matching_legacy_enriched_gpx_metadata(tmp_path) -> None:
    input_dir = tmp_path / "flight"
    input_dir.mkdir()
    gpx_path = _write_usable_gpx(input_dir / "source.gpx")
    osv_path = input_dir / "camera.osv"
    osv_path.write_bytes(b"osv")
    enriched_path = _write_usable_gpx(input_dir / "merged-gopro-overlay.gpx")
    source_signatures = []
    for index, source_path in enumerate([gpx_path, osv_path]):
        stat = source_path.stat()
        source_signature = {
            "path": str(source_path.resolve()),
            "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
        }
        if index == 0:
            source_signature["sha256"] = gopro_overlay_export._file_sha256(source_path)
        source_signatures.append(source_signature)
    legacy_metadata_path = enriched_path.with_suffix(".json")
    legacy_metadata_path.write_text(
        json.dumps(
            {
                "sources": source_signatures,
                "video_duration": None,
                "first_gpx_at": None,
            }
        ),
        encoding="utf-8",
    )

    with patch("gopro_overlay_export._merge_osv_files_with_gpx") as merge_osv:
        result = gopro_overlay_export.ensure_enriched_gpx([osv_path], gpx_path, input_dir)

    assert result == enriched_path
    assert (input_dir / "temp" / "merged-gopro-overlay.json").is_file()
    assert not legacy_metadata_path.exists()
    merge_osv.assert_not_called()


def test_worker_preparation_uses_exact_video_size_for_non_standard_source(
    tmp_path,
    monkeypatch,
    test_db,
):
    layout_dir = tmp_path / "layouts"
    layout_dir.mkdir()
    (layout_dir / "layout_parapente_1080.xml").write_text(
        '<layout width="1920" height="1080">'
        '<component type="video" size="220" x="100" y="50" width="300" height="100" />'
        "</layout>"
    )
    video_path = tmp_path / "source.mp4"
    gpx_path = tmp_path / "source.gpx"
    video_path.write_bytes(b"video")
    gpx_path.write_text("<gpx />")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_LAYOUT_DIR", str(layout_dir))
    monkeypatch.setattr(config, "GOPRO_OVERLAY_MAX_AUTO_LAYOUT_WIDTH", 1920)
    monkeypatch.setattr(config, "GOPRO_OVERLAY_MAX_AUTO_LAYOUT_HEIGHT", 1080)
    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", lambda _: (2704, 1520))
    monkeypatch.setattr(gopro_overlay_export, "SessionLocal", test_db)

    job = create_gopro_overlay_job_from_paths(
        video_path=video_path,
        gpx_path=gpx_path,
        pip_path=None,
        layout_id=None,
        output_filename="overlay.mp4",
    )
    queued_job = gopro_overlay_export.get_gopro_overlay_job(job["job_id"], include_command=True)
    assert queued_job is not None

    prepared = gopro_overlay_export._prepare_queued_job(job["job_id"], queued_job)

    assert prepared is not None
    assert prepared["layout_id"] == "parapente-1080"
    assert prepared["video_width"] == 2704
    assert prepared["video_height"] == 1520
    prepared_layout = Path(prepared["layout_path"]).read_text()
    assert 'width="2704"' in prepared_layout
    assert 'height="1520"' in prepared_layout


def test_explicit_4k_layout_is_preserved_for_4k_source(
    tmp_path,
    monkeypatch,
    test_db,
):
    layout_dir = tmp_path / "layouts"
    layout_dir.mkdir()
    (layout_dir / "layout_parapente_1080.xml").write_text("<layout />")
    (layout_dir / "layout_parapente_3840.xml").write_text("<layout />")
    video_path = tmp_path / "source.mp4"
    gpx_path = tmp_path / "source.gpx"
    video_path.write_bytes(b"video")
    gpx_path.write_text("<gpx />")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_LAYOUT_DIR", str(layout_dir))
    monkeypatch.setattr(config, "GOPRO_OVERLAY_MAX_AUTO_LAYOUT_WIDTH", 1920)
    monkeypatch.setattr(config, "GOPRO_OVERLAY_MAX_AUTO_LAYOUT_HEIGHT", 1080)
    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", lambda _: (3840, 2160))
    monkeypatch.setattr(gopro_overlay_export, "SessionLocal", test_db)

    job = create_gopro_overlay_job_from_paths(
        video_path=video_path,
        gpx_path=gpx_path,
        pip_path=None,
        layout_id="parapente-3840",
        output_filename="overlay.mp4",
    )
    queued_job = gopro_overlay_export.get_gopro_overlay_job(job["job_id"], include_command=True)
    assert queued_job is not None

    prepared = gopro_overlay_export._prepare_queued_job(job["job_id"], queued_job)

    assert prepared is not None
    assert prepared["layout_id"] == "parapente-3840"
    assert prepared["video_width"] == 3840
    assert prepared["video_height"] == 2160


def test_create_gopro_overlay_job_from_paths_enqueues_rq_job(
    tmp_path,
    monkeypatch,
    test_db,
):
    layout_dir = tmp_path / "layouts"
    layout_dir.mkdir()
    (layout_dir / "layout_parapente_1080.xml").write_text("<layout />")
    video_path = tmp_path / "source.mp4"
    gpx_path = tmp_path / "source.gpx"
    video_path.write_bytes(b"video")
    gpx_path.write_text("<gpx />")
    enqueued_job_ids: list[str] = []
    monkeypatch.setattr(config, "GOPRO_OVERLAY_LAYOUT_DIR", str(layout_dir))
    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", lambda _: (1920, 1080))
    monkeypatch.setattr(gopro_overlay_export, "SessionLocal", test_db)
    monkeypatch.setattr(gopro_overlay_export.config, "JOB_QUEUE_BACKEND", "rq")
    monkeypatch.setattr(
        gopro_overlay_export,
        "_enqueue_gopro_overlay_job_in_rq",
        lambda job_id: enqueued_job_ids.append(job_id),
    )

    job = create_gopro_overlay_job_from_paths(
        video_path=video_path,
        gpx_path=gpx_path,
        pip_path=None,
        layout_id="parapente-1080",
        output_filename="overlay.mp4",
    )

    assert enqueued_job_ids == [job["job_id"]]


def test_enqueue_gopro_overlay_job_uses_dedicated_rq_queue(monkeypatch):
    enqueued: list[dict[str, object]] = []

    def enqueue_once(function_path: str, *args, **kwargs):
        enqueued.append({"function_path": function_path, "args": args, "kwargs": kwargs})

    monkeypatch.setattr(config, "GOPRO_OVERLAY_QUEUE_NAME", "overlay-test-queue")
    monkeypatch.setattr("job_queue.enqueue_once", enqueue_once)

    gopro_overlay_export._enqueue_gopro_overlay_job_in_rq("job-rq")

    assert enqueued == [
        {
            "function_path": "gopro_overlay_export.process_gopro_overlay_job",
            "args": ("job-rq",),
            "kwargs": {
                "job_id": "gopro-overlay-job-rq",
                "timeout": config.GOPRO_OVERLAY_JOB_TIMEOUT_SECONDS,
                "queue_name": "overlay-test-queue",
                "at_front": True,
            },
        }
    ]


def test_start_gopro_overlay_worker_with_rq_does_not_start_local_thread(monkeypatch):
    enqueued: list[bool] = []
    monkeypatch.setattr(gopro_overlay_export.config, "JOB_QUEUE_BACKEND", "rq")
    monkeypatch.setattr(gopro_overlay_export, "reconcile_gopro_overlay_flight_refs", lambda: 0)
    monkeypatch.setattr(
        gopro_overlay_export,
        "enqueue_pending_gopro_overlay_jobs",
        lambda: enqueued.append(True) or 0,
    )
    monkeypatch.setattr(
        gopro_overlay_export.threading,
        "Thread",
        lambda *_, **__: pytest.fail("RQ mode must not start a local overlay worker thread"),
    )

    gopro_overlay_export.start_gopro_overlay_worker()

    assert enqueued == [True]


def test_gopro_overlay_worker_reports_gpu_runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    render_device = tmp_path / "renderD128"
    render_device.write_bytes(b"")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_RENDER_DEVICE", str(render_device))
    monkeypatch.setattr(config, "VIDEO_ACCELERATOR", "nvidia")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PROFILE", "nnvgpu")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_CONFIG_DIR", "/config")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_EXTRA_ARGS", "--double-buffer")

    monkeypatch.setattr(gopro_overlay_worker, "select_video_accelerator", lambda _: "nvidia")
    summary = gopro_overlay_worker._gpu_runtime_summary()

    assert "requested_accelerator=nvidia" in summary
    assert "selected_accelerator=nvidia" in summary
    assert "profile=nnvgpu" in summary
    assert "config_dir=/config" in summary
    assert "extra_args=--double-buffer" in summary


def test_check_gopro_overlay_dependencies_reports_vaapi_support(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gopro_bin = tmp_path / "gopro-dashboard.py"
    gopro_bin.write_text("#!/bin/sh\n")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_BIN", str(gopro_bin))

    def fake_which(name: str) -> str | None:
        return f"/usr/bin/{name}" if name in {"ffmpeg", "ffprobe"} else None

    class Result:
        def __init__(self, stdout: str) -> None:
            self.stdout = stdout

    def fake_run(command, **_kwargs):
        if command[-1] == "-encoders":
            return Result(stdout=" V....D h264_vaapi\n")
        if command[-1] == "-hwaccels":
            return Result(stdout="Hardware acceleration methods:\n vaapi\n")
        raise AssertionError(command)

    monkeypatch.setattr(gopro_overlay_export.shutil, "which", fake_which)
    monkeypatch.setattr(gopro_overlay_export.subprocess, "run", fake_run)

    dependencies = gopro_overlay_export.check_gopro_overlay_dependencies()

    assert dependencies == {
        "gopro_dashboard": True,
        "ffmpeg": True,
        "ffprobe": True,
        "ffmpeg_vaapi": True,
    }


def test_gopro_overlay_worker_allows_cpu_fallback_when_render_device_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    render_device = tmp_path / "renderD128"
    monkeypatch.setattr(config, "GOPRO_OVERLAY_RENDER_DEVICE", str(render_device))
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PROFILE", "nnvgpu")
    monkeypatch.setattr(config, "JOB_QUEUE_BACKEND", "rq")
    monkeypatch.setattr(
        gopro_overlay_worker,
        "check_gopro_overlay_dependencies",
        lambda: {
            "gopro_dashboard": True,
            "ffmpeg": True,
            "ffprobe": True,
            "ffmpeg_vaapi": True,
        },
    )
    monkeypatch.setattr(
        gopro_overlay_worker,
        "enqueue_pending_gopro_overlay_jobs",
        lambda *_, **__: 0,
    )
    monkeypatch.setattr(gopro_overlay_worker, "get_queue", lambda *_: object())
    monkeypatch.setattr(gopro_overlay_worker, "get_redis_connection", lambda: object())

    class FakeWorker:
        def __init__(self, *_args, **_kwargs):
            pass

        def work(self, with_scheduler: bool = False):
            return None

    monkeypatch.setattr(gopro_overlay_worker, "Worker", FakeWorker)

    gopro_overlay_worker.main()


def test_gopro_overlay_worker_allows_cpu_fallback_when_vaapi_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    render_device = tmp_path / "renderD128"
    render_device.write_bytes(b"")
    gopro_bin = tmp_path / "gopro-dashboard.py"
    gopro_bin.write_text("#!/bin/sh\n")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_RENDER_DEVICE", str(render_device))
    monkeypatch.setattr(config, "GOPRO_OVERLAY_BIN", str(gopro_bin))
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PROFILE", "nnvgpu")
    monkeypatch.setattr(config, "JOB_QUEUE_BACKEND", "rq")
    monkeypatch.setattr(gopro_overlay_export.shutil, "which", lambda name: f"/usr/bin/{name}")

    class Result:
        def __init__(self, stdout: str) -> None:
            self.stdout = stdout

    def fake_run(command: list[str], **_kwargs: object) -> Result:
        if command[-1] == "-encoders":
            return Result(stdout=" V....D libx264\n")
        if command[-1] == "-hwaccels":
            return Result(stdout="Hardware acceleration methods:\n cuda\n")
        raise AssertionError(command)

    monkeypatch.setattr(gopro_overlay_export.subprocess, "run", fake_run)
    monkeypatch.setattr(
        gopro_overlay_worker,
        "check_gopro_overlay_dependencies",
        lambda: {
            "gopro_dashboard": True,
            "ffmpeg": True,
            "ffprobe": True,
            "ffmpeg_vaapi": False,
        },
    )
    monkeypatch.setattr(
        gopro_overlay_worker,
        "enqueue_pending_gopro_overlay_jobs",
        lambda *_, **__: 0,
    )
    monkeypatch.setattr(gopro_overlay_worker, "get_queue", lambda *_: object())
    monkeypatch.setattr(gopro_overlay_worker, "get_redis_connection", lambda: object())

    class FakeWorker:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        def work(self, with_scheduler: bool = False) -> None:
            return None

    monkeypatch.setattr(gopro_overlay_worker, "Worker", FakeWorker)

    gopro_overlay_worker.main()


def test_enqueue_pending_gopro_overlay_jobs_does_not_mark_running_failed_by_default(monkeypatch):
    monkeypatch.setattr(gopro_overlay_export.config, "JOB_QUEUE_BACKEND", "rq")
    monkeypatch.setattr(gopro_overlay_export, "_queued_job_ids", lambda: [])
    monkeypatch.setattr(
        gopro_overlay_export,
        "_mark_interrupted_jobs_failed",
        lambda: pytest.fail("API startup must not fail active worker jobs"),
    )

    assert gopro_overlay_export.enqueue_pending_gopro_overlay_jobs() == 0


def test_read_process_updates_from_process_terminates_cancelled_job(monkeypatch):
    terminated: list[bool] = []

    class FakeProcess:
        stdout = object()

        def poll(self):
            return None

        def terminate(self):
            terminated.append(True)

    monkeypatch.setattr(gopro_overlay_export, "_is_job_cancelled", lambda _job_id: True)

    assert list(gopro_overlay_export._read_process_updates_from_process(FakeProcess(), "job")) == []
    assert terminated == [True]


def test_cancel_queued_gopro_overlay_job_removes_rq_job(monkeypatch):
    job_id = "queued-rq-job"
    deleted_rq_jobs: list[tuple[str, str | None]] = []
    gopro_overlay_export._JOBS[job_id] = {
        "job_id": job_id,
        "status": "queued",
        "progress": 0,
        "message": "Overlay queued",
        "gpx_path": "track.gpx",
        "layout_path": "layout.xml",
        "video_path": "flight.mp4",
        "output_path": "overlay.mp4",
        "pip_path": None,
        "video_width": None,
        "video_height": None,
        "command": {"output_resolution": "4k"},
        "updated_at": "2026-01-01T00:00:00+00:00",
    }
    monkeypatch.setattr(gopro_overlay_export.config, "JOB_QUEUE_BACKEND", "rq")
    monkeypatch.setattr(
        gopro_overlay_export.config, "GOPRO_OVERLAY_QUEUE_NAME", "overlay-test-queue"
    )
    monkeypatch.setattr(
        "job_queue.delete_job",
        lambda rq_job_id, queue_name=None: deleted_rq_jobs.append((rq_job_id, queue_name)) or True,
    )
    try:
        assert cancel_gopro_overlay_job(job_id)
        assert deleted_rq_jobs == [("gopro-overlay-queued-rq-job", "overlay-test-queue")]
        assert gopro_overlay_export._JOBS[job_id]["status"] == "cancelled"
    finally:
        gopro_overlay_export._JOBS.pop(job_id, None)
        gopro_overlay_export._PROCESSES.pop(job_id, None)


# REGRESSION CONTRACT — every rendered segment must retain the original camera
# timeline. Do not weaken, remove, or change this test without explicit user
# authorization: it prevents telemetry disappearing after a segment boundary.
def test_segmented_overlay_keeps_the_calibrated_timeline_for_every_segment(
    tmp_path, monkeypatch
) -> None:
    video_path = tmp_path / "camera.mp4"
    gpx_path = tmp_path / "render.gpx"
    layout_path = tmp_path / "layout.xml"
    output_path = tmp_path / "overlay.mp4"
    temp_output_path = tmp_path / "overlay.part.mp4"
    video_path.write_bytes(b"video")
    gpx_path.write_text("<gpx />")
    layout_path.write_text("<layout />")
    timeline_start = datetime.fromisoformat("2026-08-08T09:30:00+00:00")
    job = {
        "video_path": str(video_path),
        "gpx_path": str(gpx_path),
        "layout_path": str(layout_path),
        "command": {
            "render_gpx_path": str(gpx_path),
            "segment_video_start": timeline_start.isoformat(),
        },
    }
    command = [
        "gopro-dashboard.py",
        "--use-gpx-only",
        "--gpx",
        str(gpx_path),
        "--layout",
        "xml",
        "--layout-xml",
        str(layout_path),
        str(video_path),
        str(temp_output_path),
    ]
    source_timestamps: list[tuple[Path, float]] = []
    segment_commands: list[list[str]] = []

    monkeypatch.setattr(config, "GOPRO_OVERLAY_SEGMENT_SECONDS", 100)
    monkeypatch.setattr(gopro_overlay_export, "probe_video_duration", lambda _: 250.0)
    monkeypatch.setattr(gopro_overlay_export, "_update_job", lambda *_args, **_kwargs: job)
    monkeypatch.setattr(
        gopro_overlay_export,
        "_transition_job_to_running",
        lambda *_args, **_kwargs: job,
    )
    monkeypatch.setattr(gopro_overlay_export, "_finish_job", lambda *_args, **_kwargs: job)
    monkeypatch.setattr(
        gopro_overlay_export,
        "_create_overlay_segment",
        lambda _source, destination, _start, _duration: destination.write_bytes(b"segment"),
    )
    monkeypatch.setattr(
        gopro_overlay_export.os,
        "utime",
        lambda path, times: source_timestamps.append((Path(path), times[0])),
    )
    monkeypatch.setattr(
        gopro_overlay_export,
        "_run_overlay_process",
        lambda _job_id, segment_command, *_args: segment_commands.append(segment_command) or 0,
    )
    monkeypatch.setattr(
        gopro_overlay_export,
        "_concat_overlay_segments",
        lambda _segments, destination: destination.write_bytes(b"overlay"),
    )
    monkeypatch.setattr(gopro_overlay_export, "_verify_video_output", lambda _: (True, None))

    gopro_overlay_export._run_segmented_overlay_job(
        "segmented-job",
        job,
        command,
        command.copy(),
        False,
        "cpu",
        tmp_path / "overlay.log",
        output_path,
        temp_output_path,
    )

    assert [timestamp for _path, timestamp in source_timestamps] == [
        timeline_start.timestamp(),
        (timeline_start + timedelta(seconds=100)).timestamp(),
        (timeline_start + timedelta(seconds=200)).timestamp(),
    ]
    assert len(segment_commands) == 3
    assert all(
        segment_command[segment_command.index("--video-time-start") + 1] == "file-modified"
        for segment_command in segment_commands
    )
    assert output_path.read_bytes() == b"overlay"


# REGRESSION CONTRACT — this is the worker-to-merger integration boundary. Do
# not weaken, remove, or change these cases without explicit user authorization.
@pytest.mark.parametrize(
    ("gpx_offset", "expected_first_gpx_at"),
    [(295.9, 305.9), (0.0, 10.0), (-15.0, None)],
)
def test_run_job_preserves_manual_offset_on_the_osv_timeline(
    tmp_path,
    monkeypatch,
    test_db,
    gpx_offset,
    expected_first_gpx_at,
):
    layout_dir = tmp_path / "layouts"
    layout_dir.mkdir()
    (layout_dir / "layout_parapente_1080.xml").write_text("<layout />")
    video_path = tmp_path / "source.mp4"
    gpx_path = tmp_path / "source.gpx"
    osv_path = tmp_path / "source.osv"
    video_path.write_bytes(b"video")
    gpx_path.write_text(
        '<gpx xmlns="http://www.topografix.com/GPX/1/1"><trk><trkseg>'
        '<trkpt lat="45" lon="5"><time>2026-08-08T09:30:43Z</time></trkpt>'
        "</trkseg></trk></gpx>"
    )
    osv_path.write_bytes(b"osv")
    video_mtime = datetime.fromisoformat("2026-08-08T09:30:33+00:00").timestamp()
    os.utime(video_path, (video_mtime, video_mtime))
    monkeypatch.setattr(config, "GOPRO_OVERLAY_LAYOUT_DIR", str(layout_dir))
    monkeypatch.setattr(config, "GOPRO_OVERLAY_BIN", "gopro-dashboard.py")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_ROOT", str(tmp_path / "runner-root"))
    render_device_path = tmp_path / "renderD128"
    render_device_path.write_bytes(b"")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_RENDER_DEVICE", str(render_device_path))
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PROFILE", "nvgpu")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_SEGMENT_SECONDS", 1000)
    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", lambda _: (1920, 1080))
    monkeypatch.setattr(gopro_overlay_export, "probe_video_duration", lambda _: 421.483)
    monkeypatch.setattr(
        gopro_overlay_export,
        "probe_video_start_time",
        lambda _: None,
    )
    monkeypatch.setattr(gopro_overlay_export, "SessionLocal", test_db)
    monkeypatch.setattr(gopro_overlay_export, "_verify_video_output", lambda _: (True, None))
    monkeypatch.setattr(
        gopro_overlay_export,
        "check_gopro_overlay_dependencies",
        lambda: {
            "gopro_dashboard": True,
            "ffmpeg": True,
            "ffprobe": True,
            "ffmpeg_vaapi": True,
        },
    )
    monkeypatch.setattr(gopro_overlay_export, "_ffmpeg_can_use_vaapi_device", lambda *_: True)
    merge_calls = []

    def fake_merge(osv_paths, gpx_path, input_dir, **kwargs):
        merge_calls.append((osv_paths, gpx_path, input_dir, kwargs))
        return _write_usable_gpx(input_dir / "merged-gopro-overlay.gpx")

    monkeypatch.setattr(gopro_overlay_export, "_merge_osv_files_with_gpx", fake_merge)
    rendered_gpx_starts = []

    job = create_gopro_overlay_job_from_paths(
        video_path=video_path,
        gpx_path=gpx_path,
        pip_path=None,
        layout_id="parapente-1080",
        output_filename="overlay.mp4",
        gpx_offset=gpx_offset,
    )
    work_dir = gopro_overlay_export._path_job_work_dir(video_path, job["job_id"])

    class FakeProcess:
        def __init__(self, command: list[str]):
            self.command = command
            self.stdout = None
            rendered_gpx_starts.append(
                gopro_overlay_export.first_gpx_timestamp(Path(command[command.index("--gpx") + 1]))
            )

        def wait(self) -> int:
            Path(self.command[-1]).write_bytes(b"video")
            return 0

    with patch(
        "gopro_overlay_export.subprocess.Popen",
        side_effect=lambda command, **kwargs: FakeProcess(command),
    ) as popen:
        gopro_overlay_export._run_job(job["job_id"])

    assert popen.called
    command = popen.call_args.args[0]
    assert popen.call_args.kwargs["cwd"] == str(tmp_path / "runner-root")
    assert Path(command[command.index("--layout-xml") + 1]).parent == work_dir
    assert command[command.index("--overlay-size") + 1] == "1920x1080"
    assert command[command.index("--statistics-gpx") + 1] == command[command.index("--gpx") + 1]
    assert "--video-time-start" not in command
    assert "--gpx-offset" not in command
    assert Path(command[-2]) == video_path
    assert Path(command[-1]) == Path(job["temp_output_path"])
    assert len(merge_calls) == 1
    assert merge_calls[0][0] == [osv_path]
    assert merge_calls[0][3]["gpx_offset"] == 0.0
    assert merge_calls[0][3]["first_gpx_at"] == 10.0
    assert merge_calls[0][3]["video_duration"] == 421.483
    rendered_gpx_start = rendered_gpx_starts[0]
    assert rendered_gpx_start is not None
    camera_start = gopro_overlay_export._parse_utc_datetime("2026-08-08T09:30:33Z")
    assert (
        gopro_overlay_export._first_gpx_at_for_camera_timeline(
            rendered_gpx_start,
            camera_start,
            0.0,
        )
        == expected_first_gpx_at
    )
    persisted_job = gopro_overlay_export.get_gopro_overlay_job(job["job_id"], include_command=True)
    assert persisted_job["status"] == "completed"
    assert persisted_job["gpx_offset"] == gpx_offset
    assert persisted_job["command"]["segment_video_start"] == "2026-08-08T09:30:33+00:00"
    assert Path(job["output_path"]).read_bytes() == b"video"
    assert not Path(job["temp_output_path"]).exists()
    assert not work_dir.exists()


def test_run_job_passes_manual_gpx_offset_to_pip_preparation(
    tmp_path,
    monkeypatch,
    test_db,
):
    layout_dir = tmp_path / "layouts"
    layout_dir.mkdir()
    (layout_dir / "layout_parapente_1080.xml").write_text("<layout />")
    video_path = tmp_path / "source.mp4"
    gpx_path = tmp_path / "source.gpx"
    pip_path = tmp_path / "pip.mp4"
    video_path.write_bytes(b"video")
    gpx_path.write_text("<gpx><time>2026-08-08T09:30:43Z</time></gpx>")
    pip_path.write_bytes(b"pip")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_LAYOUT_DIR", str(layout_dir))
    monkeypatch.setattr(config, "GOPRO_OVERLAY_BIN", "gopro-dashboard.py")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_ROOT", str(tmp_path / "runner-root"))
    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", lambda _: (1920, 1080))
    monkeypatch.setattr(gopro_overlay_export, "probe_video_duration", lambda _: 421.483)
    monkeypatch.setattr(
        gopro_overlay_export,
        "probe_video_start_time",
        lambda _: gopro_overlay_export._parse_utc_datetime("2026-08-08T09:30:28.517Z"),
    )
    monkeypatch.setattr(gopro_overlay_export, "SessionLocal", test_db)
    monkeypatch.setattr(gopro_overlay_export, "_verify_video_output", lambda _: (True, None))
    monkeypatch.setattr(
        gopro_overlay_export,
        "check_gopro_overlay_dependencies",
        lambda: {
            "gopro_dashboard": True,
            "ffmpeg": True,
            "ffprobe": True,
            "ffmpeg_vaapi": True,
        },
    )
    monkeypatch.setattr(gopro_overlay_export, "_ffmpeg_can_use_vaapi_device", lambda *_: True)
    monkeypatch.setattr(gopro_overlay_export, "probe_video_duration", lambda _: None)
    pip_calls: list[dict] = []

    def fake_prepare_pip(*_args, **kwargs):
        pip_calls.append(kwargs)
        return tmp_path / "prepared-pip.mp4"

    monkeypatch.setattr(gopro_overlay_export, "_prepare_pip_video_for_overlay", fake_prepare_pip)

    job = create_gopro_overlay_job_from_paths(
        video_path=video_path,
        gpx_path=gpx_path,
        pip_path=pip_path,
        layout_id="parapente-1080",
        output_filename="overlay.mp4",
        gpx_offset=2.5,
    )

    class FakeProcess:
        def __init__(self, command: list[str]):
            self.command = command
            self.stdout = None

        def wait(self) -> int:
            Path(self.command[-1]).write_bytes(b"video")
            return 0

    with patch(
        "gopro_overlay_export.subprocess.Popen",
        side_effect=lambda command, **kwargs: FakeProcess(command),
    ):
        gopro_overlay_export._run_job(job["job_id"])

    assert pip_calls[0]["gpx_offset"] == 2.5


def test_run_job_cleans_temp_files_after_process_failure(
    tmp_path,
    monkeypatch,
    test_db,
):
    layout_dir = tmp_path / "layouts"
    layout_dir.mkdir()
    (layout_dir / "layout_parapente_1080.xml").write_text("<layout />")
    video_path = tmp_path / "source.mp4"
    gpx_path = tmp_path / "source.gpx"
    video_path.write_bytes(b"video")
    gpx_path.write_text("<gpx />")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_LAYOUT_DIR", str(layout_dir))
    monkeypatch.setattr(config, "GOPRO_OVERLAY_BIN", "gopro-dashboard.py")
    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", lambda _: (1920, 1080))
    monkeypatch.setattr(gopro_overlay_export, "SessionLocal", test_db)
    monkeypatch.setattr(
        gopro_overlay_export,
        "check_gopro_overlay_dependencies",
        lambda: {
            "gopro_dashboard": True,
            "ffmpeg": True,
            "ffprobe": True,
            "ffmpeg_vaapi": True,
        },
    )
    monkeypatch.setattr(gopro_overlay_export, "_ffmpeg_can_use_vaapi_device", lambda *_: True)

    job = create_gopro_overlay_job_from_paths(
        video_path=video_path,
        gpx_path=gpx_path,
        pip_path=None,
        layout_id="parapente-1080",
        output_filename="overlay.mp4",
    )
    work_dir = gopro_overlay_export._path_job_work_dir(video_path, job["job_id"])

    class FailedProcess:
        def __init__(self, command: list[str]):
            self.command = command
            self.stdout = None

        def wait(self) -> int:
            Path(self.command[-1]).write_bytes(b"partial")
            return 1

    with patch(
        "gopro_overlay_export.subprocess.Popen",
        side_effect=lambda command, **kwargs: FailedProcess(command),
    ):
        gopro_overlay_export._run_job(job["job_id"])

    failed_job = gopro_overlay_export.get_gopro_overlay_job(job["job_id"])
    assert failed_job is not None
    assert failed_job["status"] == "failed"
    assert not Path(job["temp_output_path"]).exists()
    assert not work_dir.exists()


def test_create_gopro_overlay_job_from_paths_sanitizes_output_filename_in_source_dir(
    tmp_path,
    monkeypatch,
    test_db,
):
    layout_dir = tmp_path / "layouts"
    layout_dir.mkdir()
    (layout_dir / "layout_parapente_1080.xml").write_text("<layout />")
    video_path = tmp_path / "source.mp4"
    gpx_path = tmp_path / "source.gpx"
    video_path.write_bytes(b"video")
    gpx_path.write_text("<gpx />")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_LAYOUT_DIR", str(layout_dir))
    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", lambda _: (1920, 1080))
    monkeypatch.setattr(gopro_overlay_export, "SessionLocal", test_db)

    job = create_gopro_overlay_job_from_paths(
        video_path=video_path,
        gpx_path=gpx_path,
        pip_path=None,
        layout_id="parapente-1080",
        output_filename="Arguel test-1080p.mov",
    )

    assert Path(job["output_path"]) == tmp_path / "Arguel_test-1080p.mp4"


def test_create_overlay_only_job_uses_webm_output_for_transparent_layer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    test_db: Any,
) -> None:
    layout_dir = tmp_path / "layouts"
    layout_dir.mkdir()
    (layout_dir / "layout_parapente_1080.xml").write_text("<layout />")
    video_path = tmp_path / "source.mp4"
    gpx_path = tmp_path / "source.gpx"
    video_path.write_bytes(b"video")
    gpx_path.write_text("<gpx />")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_LAYOUT_DIR", str(layout_dir))
    monkeypatch.setattr(gopro_overlay_export, "probe_video_resolution", lambda _: (1920, 1080))
    monkeypatch.setattr(gopro_overlay_export, "SessionLocal", test_db)

    job = create_gopro_overlay_job_from_paths(
        video_path=video_path,
        gpx_path=gpx_path,
        pip_path=None,
        layout_id="parapente-1080",
        output_filename="interactive-gopro-overlay.webm",
        overlay_only=True,
    )

    assert Path(job["output_path"]) == tmp_path / "interactive-gopro-overlay.webm"


def test_rq_overlay_job_raises_when_render_is_marked_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_id = "failed-rq-job"
    monkeypatch.setattr(gopro_overlay_export, "_run_job", lambda _job_id: None)
    gopro_overlay_export._JOBS[job_id] = {
        "job_id": job_id,
        "status": "failed",
        "error": "ffmpeg failed",
    }
    try:
        with pytest.raises(RuntimeError, match="ffmpeg failed"):
            gopro_overlay_export.process_gopro_overlay_job(job_id)
    finally:
        gopro_overlay_export._JOBS.pop(job_id, None)


def test_cancelled_queued_job_does_not_start_process():
    job_id = "queued-job"
    gopro_overlay_export._JOBS[job_id] = {
        "job_id": job_id,
        "status": "queued",
        "progress": 0,
        "message": "Overlay queued",
        "gpx_path": "track.gpx",
        "layout_path": "layout.xml",
        "video_path": "flight.mp4",
        "output_path": "overlay.mp4",
        "pip_path": None,
        "video_width": None,
        "video_height": None,
        "updated_at": "2026-01-01T00:00:00+00:00",
    }
    try:
        assert cancel_gopro_overlay_job(job_id)
        with patch("gopro_overlay_export.subprocess.Popen") as popen:
            gopro_overlay_export._run_job(job_id)
        assert not popen.called
        assert gopro_overlay_export._JOBS[job_id]["status"] == "cancelled"
    finally:
        gopro_overlay_export._JOBS.pop(job_id, None)
        gopro_overlay_export._PROCESSES.pop(job_id, None)


def test_run_job_passes_configured_font(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    job_id = "font-job"
    gopro_overlay_export._JOBS[job_id] = {
        "job_id": job_id,
        "status": "queued",
        "progress": 0,
        "message": "Overlay queued",
        "gpx_path": "track.gpx",
        "layout_path": "layout.xml",
        "video_path": "flight.mp4",
        "output_path": "overlay.mp4",
        "pip_path": None,
        "video_width": None,
        "video_height": None,
        "updated_at": "2026-01-01T00:00:00+00:00",
    }
    render_device_path = tmp_path / "renderD128"
    render_device_path.write_bytes(b"")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_RENDER_DEVICE", str(render_device_path))
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PROFILE", "nvgpu")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_FONT", "/fonts/LiberationSans-Regular.ttf")
    monkeypatch.setattr(gopro_overlay_export, "probe_video_duration", lambda _: None)
    monkeypatch.setattr(
        gopro_overlay_export,
        "check_gopro_overlay_dependencies",
        lambda: {
            "gopro_dashboard": True,
            "ffmpeg": True,
            "ffprobe": True,
            "ffmpeg_vaapi": True,
        },
    )
    monkeypatch.setattr(gopro_overlay_export, "_ffmpeg_can_use_vaapi_device", lambda *_: True)

    class FailedProcess:
        stdout: list[str] = []

        def wait(self) -> int:
            return 1

    try:
        with patch("gopro_overlay_export.subprocess.Popen", return_value=FailedProcess()) as popen:
            gopro_overlay_export._run_job(job_id)

        command = popen.call_args.args[0]
        assert "--font" in command
        assert command[command.index("--font") + 1] == "/fonts/LiberationSans-Regular.ttf"
    finally:
        gopro_overlay_export._JOBS.pop(job_id, None)
        gopro_overlay_export._PROCESSES.pop(job_id, None)
        render_device_path.unlink(missing_ok=True)


def test_run_job_generates_full_flight_overlay_from_gpx_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    job_id = "full-flight-overlay-job"
    timeline_path = tmp_path / "timeline.mp4"
    output_path = tmp_path / "full-flight-overlay.webm"
    gopro_overlay_export._JOBS[job_id] = {
        "job_id": job_id,
        "status": "queued",
        "progress": 0,
        "message": "Overlay queued",
        "gpx_path": str(tmp_path / "track.gpx"),
        "layout_path": str(tmp_path / "layout.xml"),
        "video_path": str(timeline_path),
        "output_path": str(output_path),
        "pip_path": None,
        "video_width": 1920,
        "video_height": 1080,
        "command": {"overlay_only": True},
        "updated_at": "2026-01-01T00:00:00+00:00",
    }
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PROFILE", "nnvgpu")
    monkeypatch.setattr(config, "VIDEO_ACCELERATOR", "cpu")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_EXTRA_ARGS", None)
    monkeypatch.setattr(
        gopro_overlay_export, "_gopro_overlay_double_buffer_supported", lambda: True
    )
    monkeypatch.setattr(
        gopro_overlay_export,
        "check_gopro_overlay_dependencies",
        lambda: {"gopro_dashboard": True, "ffmpeg": True, "ffprobe": True},
    )

    class FailedProcess:
        stdout: list[str] = []

        def wait(self) -> int:
            return 1

    try:
        with patch("gopro_overlay_export.subprocess.Popen", return_value=FailedProcess()) as popen:
            gopro_overlay_export._run_job(job_id)

        command = popen.call_args.args[0]
        assert "--use-gpx-only" in command
        assert "--generate" not in command
        assert command[command.index("--profile") + 1] == "vp9"
        assert "--double-buffer" in command
        assert str(timeline_path) not in command
        assert command[-1] == str(output_path.with_name(f"full-flight-overlay.{job_id}.part.webm"))
    finally:
        gopro_overlay_export._JOBS.pop(job_id, None)
        gopro_overlay_export._PROCESSES.pop(job_id, None)


def test_double_buffer_is_disabled_on_python_314(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gopro_overlay_export.sys, "version_info", (3, 14, 0))

    assert not gopro_overlay_export._gopro_overlay_double_buffer_supported()


def test_run_job_passes_configured_overlay_gpu_args(monkeypatch, tmp_path):
    job_id = "gpu-job"
    gopro_overlay_export._JOBS[job_id] = {
        "job_id": job_id,
        "status": "queued",
        "progress": 0,
        "message": "Overlay queued",
        "gpx_path": "track.gpx",
        "layout_path": "layout.xml",
        "video_path": "flight.mp4",
        "output_path": "overlay.mp4",
        "pip_path": None,
        "video_width": None,
        "video_height": None,
        "updated_at": "2026-01-01T00:00:00+00:00",
    }
    render_device_path = tmp_path / "renderD128"
    render_device_path.write_bytes(b"")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_RENDER_DEVICE", str(render_device_path))
    monkeypatch.setattr(config, "GOPRO_OVERLAY_CONFIG_DIR", "/config")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PROFILE", "nnvgpu")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_EXTRA_ARGS", "--double-buffer")
    monkeypatch.setattr(config, "VIDEO_ACCELERATOR", "nvidia")
    monkeypatch.setattr(gopro_overlay_export, "select_video_accelerator", lambda _: "nvidia")
    monkeypatch.setattr(gopro_overlay_export, "ffmpeg_supports_cuda_overlay", lambda: True)
    monkeypatch.setattr(gopro_overlay_export, "probe_video_duration", lambda _: None)
    monkeypatch.setattr(gopro_overlay_export, "probe_video_duration", lambda _: None)
    monkeypatch.setattr(gopro_overlay_export, "probe_video_duration", lambda _: None)
    monkeypatch.setattr(
        gopro_overlay_export,
        "check_gopro_overlay_dependencies",
        lambda: {
            "gopro_dashboard": True,
            "ffmpeg": True,
            "ffprobe": True,
            "ffmpeg_vaapi": True,
        },
    )
    monkeypatch.setattr(gopro_overlay_export, "_ffmpeg_can_use_vaapi_device", lambda *_: True)

    class FailedProcess:
        stdout: list[str] = []

        def wait(self) -> int:
            return 1

    try:
        with patch("gopro_overlay_export.subprocess.Popen", return_value=FailedProcess()) as popen:
            gopro_overlay_export._run_job(job_id)

        assert popen.call_count == 2
        command = popen.call_args_list[0].args[0]
        assert "--config-dir" in command
        assert command[command.index("--config-dir") + 1] == "/config"
        assert "--profile" in command
        assert command[command.index("--profile") + 1] == "nnvgpu"
        assert "--double-buffer" in command
        fallback_command = popen.call_args_list[1].args[0]
        assert fallback_command[fallback_command.index("--config-dir") + 1] == "/config"
        assert "--profile" not in fallback_command
        assert "--double-buffer" not in fallback_command
        fallback_job = gopro_overlay_export.get_gopro_overlay_job(job_id, include_command=True)
        assert fallback_job is not None
        assert fallback_job["render_method"] == "cpu"
    finally:
        gopro_overlay_export._JOBS.pop(job_id, None)
        gopro_overlay_export._PROCESSES.pop(job_id, None)
        render_device_path.unlink(missing_ok=True)


def test_run_job_falls_back_to_cpu_when_render_device_missing(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = "gpu-fallback-job"
    gopro_overlay_export._JOBS[job_id] = {
        "job_id": job_id,
        "status": "queued",
        "progress": 0,
        "message": "Overlay queued",
        "gpx_path": "track.gpx",
        "layout_path": "layout.xml",
        "video_path": "flight.mp4",
        "output_path": "overlay.mp4",
        "pip_path": None,
        "video_width": None,
        "video_height": None,
        "updated_at": "2026-01-01T00:00:00+00:00",
    }
    monkeypatch.setattr(config, "GOPRO_OVERLAY_RENDER_DEVICE", "/tmp/missing-render-device")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PROFILE", "nnvgpu")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_EXTRA_ARGS", "--double-buffer")
    monkeypatch.setattr(
        gopro_overlay_export,
        "check_gopro_overlay_dependencies",
        lambda: {
            "gopro_dashboard": True,
            "ffmpeg": True,
            "ffprobe": True,
            "ffmpeg_vaapi": False,
        },
    )
    monkeypatch.setattr(gopro_overlay_export, "_ffmpeg_can_use_vaapi_device", lambda *_: False)
    monkeypatch.setattr(gopro_overlay_export, "probe_video_duration", lambda _: None)

    class FailedProcess:
        stdout: list[str] = []

        def wait(self) -> int:
            return 1

    try:
        with (
            caplog.at_level(logging.INFO),
            patch("gopro_overlay_export.subprocess.Popen", return_value=FailedProcess()) as popen,
        ):
            gopro_overlay_export._run_job(job_id)

        assert popen.called
        job = gopro_overlay_export.get_gopro_overlay_job(job_id)
        assert job is not None
        assert job["status"] == "failed"
        assert job["render_method"] == "cpu"
        assert "falling back to CPU rendering" in caplog.text
    finally:
        gopro_overlay_export._JOBS.pop(job_id, None)
        gopro_overlay_export._PROCESSES.pop(job_id, None)


def test_run_job_marks_unexpected_start_error_failed(caplog, monkeypatch):
    job_id = "start-error-job"
    gopro_overlay_export._JOBS[job_id] = {
        "job_id": job_id,
        "status": "queued",
        "progress": 0,
        "message": "Overlay queued",
        "gpx_path": "track.gpx",
        "layout_path": "layout.xml",
        "video_path": "flight.mp4",
        "output_path": "overlay.mp4",
        "pip_path": None,
        "video_width": None,
        "video_height": None,
        "updated_at": "2026-01-01T00:00:00+00:00",
    }
    render_device_path = Path("/tmp/dashboard-parapente/renderD128")
    render_device_path.parent.mkdir(parents=True, exist_ok=True)
    render_device_path.write_bytes(b"")
    monkeypatch.setattr(config, "GOPRO_OVERLAY_RENDER_DEVICE", str(render_device_path))
    monkeypatch.setattr(config, "GOPRO_OVERLAY_PROFILE", "nvgpu")
    monkeypatch.setattr(
        gopro_overlay_export,
        "check_gopro_overlay_dependencies",
        lambda: {
            "gopro_dashboard": True,
            "ffmpeg": True,
            "ffprobe": True,
            "ffmpeg_vaapi": True,
        },
    )
    monkeypatch.setattr(gopro_overlay_export, "_ffmpeg_can_use_vaapi_device", lambda *_: True)
    monkeypatch.setattr(gopro_overlay_export, "probe_video_duration", lambda _: None)
    try:
        with (
            caplog.at_level(logging.ERROR),
            patch(
                "gopro_overlay_export.subprocess.Popen",
                side_effect=RuntimeError("boom"),
            ),
        ):
            gopro_overlay_export._run_job(job_id)

        job = gopro_overlay_export._JOBS[job_id]
        assert job["status"] == "failed"
        assert job["message"] == "Overlay rendering failed to start"
        assert job["error"] == "boom"
        assert "Failed to start GoPro overlay job start-error-job" in caplog.text
    finally:
        gopro_overlay_export._JOBS.pop(job_id, None)
        gopro_overlay_export._PROCESSES.pop(job_id, None)


def _upload(filename: str, content: bytes) -> UploadFile:
    return UploadFile(
        file=BytesIO(content),
        filename=filename,
        headers=Headers({"content-type": "application/octet-stream"}),
    )
