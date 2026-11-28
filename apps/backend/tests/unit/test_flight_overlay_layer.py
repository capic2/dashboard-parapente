import fcntl
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from fastapi import HTTPException, Response
import pytest

import gopro_overlay_export
import routes
from routes import (
    _flight_overlay_layer_job,
    _flight_saved_overlay_job,
    _require_gopro_overlay_offset,
)


class _FakeQuery:
    def __init__(self, value: object) -> None:
        self.value = value

    def filter(self, *_args: object) -> "_FakeQuery":
        return self

    def first(self) -> object:
        return self.value


class _FakeDb:
    def __init__(self, flight: object) -> None:
        self.flight = flight

    def query(self, *_args: object) -> _FakeQuery:
        return _FakeQuery(self.flight)

    def close(self) -> None:
        pass


def test_flight_overlay_layer_job_returns_newest_transparent_overlay() -> None:
    regular_export = SimpleNamespace(command_json=json.dumps({"overlay_only": False}))
    first_layer = SimpleNamespace(command_json=json.dumps({"overlay_only": True}))
    newest_layer = SimpleNamespace(command_json=json.dumps({"overlay_only": True}))
    flight = SimpleNamespace(gopro_overlay_jobs=[regular_export, first_layer, newest_layer])

    assert _flight_overlay_layer_job(flight) is newest_layer


def test_flight_overlay_layer_job_ignores_invalid_or_regular_jobs() -> None:
    invalid = SimpleNamespace(command_json="not-json")
    regular_export = SimpleNamespace(command_json=json.dumps({"overlay_only": False}))
    flight = SimpleNamespace(gopro_overlay_jobs=[invalid, regular_export])

    assert _flight_overlay_layer_job(flight) is None


def test_flight_saved_overlay_job_accepts_completed_legacy_render() -> None:
    legacy_render = SimpleNamespace(
        status="completed",
        command_json=json.dumps({"overlay_only": False}),
    )
    flight = SimpleNamespace(gopro_overlay_jobs=[legacy_render])

    assert _flight_saved_overlay_job(flight) is legacy_render


def test_flight_saved_overlay_job_ignores_incomplete_jobs() -> None:
    queued = SimpleNamespace(status="queued", command_json="{}")
    flight = SimpleNamespace(gopro_overlay_jobs=[queued])

    assert _flight_saved_overlay_job(flight) is None


def test_gopro_overlay_offset_requires_explicit_persistence() -> None:
    with pytest.raises(HTTPException) as error:
        _require_gopro_overlay_offset(SimpleNamespace(gopro_overlay_gpx_offset=None))

    assert error.value.status_code == 409


def test_gopro_overlay_offset_accepts_zero_as_a_valid_offset() -> None:
    assert _require_gopro_overlay_offset(SimpleNamespace(gopro_overlay_gpx_offset=0.0)) == 0.0


def test_flight_telemetry_returns_gpx_fallback_and_normalizes_missing_elevation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gpx_path = tmp_path / "flight.gpx"
    gpx_path.write_text(
        '<gpx><trk><trkseg><trkpt lat="47.2" lon="6.0">'
        "<time>2026-07-01T10:00:00Z</time></trkpt></trkseg></trk></gpx>",
        encoding="utf-8",
    )
    flight = SimpleNamespace(id="flight-1", gpx_file_path=str(gpx_path))
    monkeypatch.setattr(
        routes, "_gopro_overlay_flight_directory", lambda *_args, **_kwargs: tmp_path
    )
    monkeypatch.setattr(
        routes,
        "_flight_gopro_camera_path",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            HTTPException(status_code=404, detail="camera missing")
        ),
    )

    response = routes.get_flight_telemetry("flight-1", _FakeDb(flight))

    assert response.source == "gpx"
    assert response.has_osv is False
    assert response.enrichment_status == "ready"
    assert response.points[0].elevation == 0
    assert response.duration_seconds == 0


def test_flight_telemetry_does_not_wait_for_osv_merge_when_cache_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gpx_path = tmp_path / "flight.gpx"
    gpx_path.write_text(
        '<gpx><trk><trkseg><trkpt lat="47.2" lon="6.0">'
        "<time>2026-07-01T10:00:00Z</time></trkpt></trkseg></trk></gpx>",
        encoding="utf-8",
    )
    camera_path = tmp_path / "camera.mp4"
    camera_path.touch()
    (tmp_path / "telemetry.OSV").touch()
    flight = SimpleNamespace(id="flight-1", gpx_file_path=str(gpx_path))
    monkeypatch.setattr(
        routes, "_gopro_overlay_flight_directory", lambda *_args, **_kwargs: tmp_path
    )
    monkeypatch.setattr(routes, "_flight_gopro_camera_path", lambda *_args: camera_path)
    monkeypatch.setattr(routes, "enriched_gpx_path", lambda *_args: tmp_path / "missing.gpx")
    monkeypatch.setattr(
        routes,
        "ensure_enriched_gpx",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("merge waited")),
    )

    response = routes.get_flight_telemetry("flight-1", _FakeDb(flight))

    assert response.source == "gpx+osv"
    assert response.has_osv is True
    assert response.enrichment_status == "missing"
    assert response.points == []


def test_gopro_preview_starts_missing_enriched_gpx_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    camera_path = tmp_path / "camera.mp4"
    camera_path.touch()
    gpx_path = tmp_path / "flight.gpx"
    gpx_path.write_text(
        '<gpx><trk><trkseg><trkpt lat="47.2" lon="6.0">'
        "<time>2026-07-01T10:00:00Z</time></trkpt></trkseg></trk></gpx>",
        encoding="utf-8",
    )
    osv_path = tmp_path / "camera.OSV"
    osv_path.touch()
    flight = SimpleNamespace(id="flight-1", gopro_overlay_gpx_offset=0.0)

    class _BackgroundTasks:
        def __init__(self) -> None:
            self.calls: list[tuple[object, tuple[object, ...], dict[str, object]]] = []

        def add_task(self, func: object, *args: object, **kwargs: object) -> None:
            self.calls.append((func, args, kwargs))

    background_tasks = _BackgroundTasks()
    video_start = datetime(2026, 7, 1, 10, tzinfo=timezone.utc)
    monkeypatch.setattr(
        routes, "_flight_gopro_preview_inputs", lambda *_args: (camera_path, gpx_path)
    )
    monkeypatch.setattr(routes, "_matching_files_by_mtime", lambda *_args: [osv_path])
    monkeypatch.setattr(routes, "_enriched_gpx_status", lambda *_args: "missing")
    monkeypatch.setattr(routes, "probe_video_duration", lambda *_args: 120.0)
    monkeypatch.setattr(routes, "first_gpx_timestamp", lambda *_args: video_start)
    monkeypatch.setattr(routes, "gpx_duration_seconds", lambda *_args: 1.0)
    monkeypatch.setattr(routes, "resolve_gopro_video_start_time", lambda *_args: video_start)
    monkeypatch.setattr(routes, "align_video_start_time_to_gpx", lambda *_args: video_start)
    monkeypatch.setattr(
        routes.gopro_preview_proxy,
        "get_preview_state",
        lambda *_args: SimpleNamespace(
            status="ready",
            segments=[routes.gopro_preview_proxy.PreviewSegment(0.0, 0.0, 120.0)],
            available_duration_seconds=120.0,
            requested_duration_seconds=120.0,
            error=None,
        ),
    )
    monkeypatch.setattr(routes, "_create_gpx_enrichment_operation", lambda *_args: "operation-1")

    response = routes.get_flight_gopro_overlay_preview(
        "flight-1",
        Response(),
        background_tasks,
        _FakeDb(flight),
        user=SimpleNamespace(id=1),
    )

    assert response.gpx.enrichment_status == "pending"
    assert response.gpx.coordinates == []
    assert len(background_tasks.calls) == 1
    assert background_tasks.calls[0][0] is routes._prepare_enriched_gpx_in_background
    assert background_tasks.calls[0][1] == ([osv_path], gpx_path, tmp_path)
    assert background_tasks.calls[0][2]["flight_id"] == "flight-1"
    assert background_tasks.calls[0][2]["operation_id"] == "operation-1"


def test_enriched_gpx_failure_marker_is_terminal_until_retry(tmp_path: Path) -> None:
    routes._enriched_gpx_error_path(tmp_path).touch()

    assert routes._enriched_gpx_status(tmp_path) == "failed"

    routes._clear_enriched_gpx_error(tmp_path)
    assert routes._enriched_gpx_status(tmp_path) == "missing"


def test_stale_enriched_gpx_cache_respects_lock_and_error_marker(tmp_path: Path) -> None:
    cached_path = routes.enriched_gpx_path(tmp_path)
    cached_path.write_text("<gpx />", encoding="utf-8")
    cached_path.with_suffix(".json").write_text(
        json.dumps({"sources": [{"path": str((tmp_path / "old-source.gpx").resolve())}]}),
        encoding="utf-8",
    )
    routes._enriched_gpx_error_path(tmp_path).touch()
    source_path = tmp_path / "new-source.gpx"
    lock_path = tmp_path / "merged-gopro-overlay.lock"

    with lock_path.open("a+") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert routes._enriched_gpx_status(tmp_path, source_path) == "pending"
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    assert routes._enriched_gpx_status(tmp_path, source_path) == "failed"


def test_flight_telemetry_keeps_enriched_gpx_on_absolute_timeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gpx_path = tmp_path / "flight.gpx"
    cached_path = tmp_path / "merged-gopro-overlay.gpx"
    gpx_path.write_text(
        '<gpx><trk><trkseg><trkpt lat="47.2" lon="6.0">'
        "<time>2026-07-01T10:00:25Z</time></trkpt></trkseg></trk></gpx>",
        encoding="utf-8",
    )
    cached_path.write_text(
        '<gpx xmlns:gpxtpx="http://www.garmin.com/xmlschemas/TrackPointExtension/v1">'
        "<trk><trkseg>"
        '<trkpt lat="47.2" lon="6.0"><time>2026-07-01T10:00:00Z</time></trkpt>'
        '<trkpt lat="47.2001" lon="6.0001"><time>2026-07-01T10:00:25Z</time>'
        "<extensions><gpxtpx:TrackPointExtension><gpxtpx:hr>140</gpxtpx:hr>"
        "</gpxtpx:TrackPointExtension></extensions></trkpt>"
        "</trkseg></trk></gpx>",
        encoding="utf-8",
    )
    stat = gpx_path.stat()
    cached_path.with_suffix(".json").write_text(
        json.dumps(
            {
                "sources": [
                    {
                        "path": str(gpx_path.resolve()),
                        "size": stat.st_size,
                        "mtime_ns": stat.st_mtime_ns,
                        "sha256": gopro_overlay_export._file_sha256(gpx_path),
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    camera_path = tmp_path / "camera.mp4"
    camera_path.touch()
    (tmp_path / "telemetry.OSV").touch()
    flight = SimpleNamespace(id="flight-1", gpx_file_path=str(gpx_path))
    monkeypatch.setattr(
        routes, "_gopro_overlay_flight_directory", lambda *_args, **_kwargs: tmp_path
    )
    monkeypatch.setattr(routes, "_flight_gopro_camera_path", lambda *_args: camera_path)
    monkeypatch.setattr(routes, "enriched_gpx_path", lambda *_args: cached_path)

    response = routes.get_flight_telemetry("flight-1", _FakeDb(flight))

    assert response.source == "gpx+osv"
    assert len(response.points) == 1
    assert response.points[0].heart_rate == 140
    assert response.points[0].timestamp == int(
        datetime(2026, 7, 1, 10, 0, 25, tzinfo=timezone.utc).timestamp() * 1000
    )


def test_flight_telemetry_uses_source_when_camera_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_path = tmp_path / "source.gpx"
    source_path.write_text(
        '<gpx><trk><trkseg><trkpt lat="47.2" lon="6.0">'
        "<time>2026-07-01T10:00:25Z</time></trkpt></trkseg></trk></gpx>",
        encoding="utf-8",
    )
    enriched_path = tmp_path / "merged-gopro-overlay.gpx"
    enriched_path.write_text(
        '<gpx><trk><trkseg><trkpt lat="47.1" lon="5.9">'
        "<time>2026-07-01T10:00:00Z</time></trkpt>"
        '<trkpt lat="47.2" lon="6.0"><time>2026-07-01T10:00:25Z</time>'
        "</trkpt></trkseg></trk></gpx>",
        encoding="utf-8",
    )
    flight = SimpleNamespace(
        id="flight-1",
        gpx_file_path=str(enriched_path),
        gpx_source_file_path=str(source_path),
    )
    monkeypatch.setattr(
        routes, "_gopro_overlay_flight_directory", lambda *_args, **_kwargs: tmp_path
    )

    def camera_missing(*_args: object) -> Path:
        raise HTTPException(status_code=404, detail="camera missing")

    monkeypatch.setattr(routes, "_flight_gopro_camera_path", camera_missing)

    response = routes.get_flight_telemetry("flight-1", _FakeDb(flight))

    assert len(response.points) == 1
    assert response.points[0].lat == 47.2
    assert response.points[0].timestamp == int(
        datetime(2026, 7, 1, 10, 0, 25, tzinfo=timezone.utc).timestamp() * 1000
    )


def test_flight_telemetry_returns_not_found_for_unknown_flight() -> None:
    with pytest.raises(HTTPException) as error:
        routes.get_flight_telemetry("missing", _FakeDb(None))

    assert error.value.status_code == 404
