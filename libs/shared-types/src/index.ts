/**
 * Zod schemas for API response validation
 * Validates ALL API responses before use in React components
 */

import { z } from 'zod';

const VIDEO_EXPORT_IN_PROGRESS_STATUS_VALUES = [
  'processing',
  'queued',
  'running',
  'initializing',
  'capturing',
  'encoding',
] as const;

export const VIDEO_EXPORT_IN_PROGRESS_STATUSES = new Set<string>(
  VIDEO_EXPORT_IN_PROGRESS_STATUS_VALUES
);

// ============================================================================
// CORE DOMAIN SCHEMAS
// ============================================================================

export const SiteSchema = z.object({
  id: z.string(),
  code: z.string().nullish(),
  name: z.string(),
  latitude: z.number(),
  longitude: z.number(),
  elevation_m: z.number().nullish(),
  region: z.string().nullish(),
  country: z.string().nullish().default('FR'),
  rating: z.number().nullish(),
  orientation: z.string().nullish(),
  camera_angle: z.number().nullish(),
  camera_distance: z.number().nullish().default(500),
  camera_close_zoom_percent: z.number().nullish().optional(),
  camera_transition_percent: z.number().nullish().optional(),
  linked_spot_id: z.string().nullish(),
  flight_count: z.number().optional().default(0),
  created_at: z.string().nullish(),
  updated_at: z.string().nullish(),
  usage_type: z.enum(['takeoff', 'landing', 'both']).optional(),
  // Legacy fields kept for backward compatibility
  description: z.string().optional().catch(''),
  practical_info: z.record(z.string(), z.string()).optional().default({}),
  difficulty_level: z.string().optional().catch(''),
  is_active: z.boolean().optional().default(true),
});

export const LandingAssociationSchema = z.object({
  id: z.string(),
  takeoff_site_id: z.string(),
  landing_site_id: z.string(),
  is_primary: z.boolean().default(false),
  distance_km: z.number().nullish(),
  notes: z.string().nullish(),
  landing_site: SiteSchema.optional(),
  created_at: z.string().nullish(),
});

export type LandingAssociation = z.infer<typeof LandingAssociationSchema>;

export const GoproOverlayJobSchema = z.object({
  job_id: z.string(),
  operation_id: z.string().nullable().optional(),
  flight_id: z.string().nullish(),
  status: z.enum([
    'queued',
    'preparing',
    'running',
    'completed',
    'failed',
    'cancelled',
  ]),
  progress: z.number(),
  message: z.string(),
  error: z.string().nullish(),
  render_method: z.enum(['cpu', 'gpu']).nullish(),
  gpx_path: z.string().nullish(),
  layout_id: z.string(),
  layout_label: z.string(),
  output_filename: z.string(),
  video_width: z.number().nullish(),
  video_height: z.number().nullish(),
  output_resolution: z.enum(['1080p', '4k', 'source']).nullish(),
  gpx_offset: z.number().optional().default(0),
  created_at: z.string(),
  updated_at: z.string(),
  completed_at: z.string().nullish(),
  log_tail: z.array(z.string()).optional().default([]),
  job_token: z.string().nullish(),
});

export const HighlightVideoClipSchema = z.object({
  start_seconds: z.number(),
  duration_seconds: z.number(),
  yaw_degrees: z.number(),
  overlay_start_seconds: z.number(),
  category: z.string(),
});

export const HighlightVideoJobSchema = z.object({
  job_id: z.string(),
  flight_id: z.string(),
  status: z.enum(['queued', 'running', 'completed', 'failed', 'cancelled']),
  progress: z.number(),
  message: z.string().nullish(),
  log_tail: z.array(z.string()).default([]),
  error: z.string().nullish(),
  render_method: z.enum(['cpu', 'gpu']).nullish(),
  output_format: z.string(),
  overlay_offset_seconds: z.number(),
  selection: z.array(HighlightVideoClipSchema).default([]),
  created_at: z.string(),
  updated_at: z.string().nullish(),
  completed_at: z.string().nullish(),
});

export const YoutubeVideoAssociationSchema = z.object({
  url: z.string().url(),
  video_id: z.string().min(1),
  can_delete_from_youtube: z.boolean(),
  exists_on_youtube: z.boolean().nullish(),
  title: z.string().nullish(),
});

export const YoutubeVideoAssociationsSchema = z.array(
  YoutubeVideoAssociationSchema
);

export const FlightVideoMarkerSchema = z
  .object({
    id: z.string().min(1).max(100),
    kind: z.enum(['takeoff', 'landing', 'interest']),
    timestamp_seconds: z.number().int().nonnegative().max(86400),
    title: z.string().max(100).default(''),
  })
  .superRefine((marker, context) => {
    if (marker.kind === 'interest' && !marker.title.trim()) {
      context.addIssue({
        code: z.ZodIssueCode.custom,
        message: 'Interest markers must have a title',
        path: ['title'],
      });
    }
  });

export const FlightSchema = z
  .object({
    id: z.string(),
    external_provider: z.string().trim().min(1).nullish(),
    external_activity_id: z.string().trim().min(1).nullish(),
    gpx_provider: z.string().trim().min(1).nullish(),
    site_id: z.string().nullish(),
    landing_site_id: z.string().nullish(),
    site_name: z.string().nullish(),
    name: z.string().nullish(),
    title: z.string().nullish(),
    description: z.string().nullish(),
    flight_date: z.string(),
    departure_time: z.string().nullish(),
    duration_minutes: z.number().nullish(),
    max_altitude_m: z.number().nullish(),
    max_speed_kmh: z.number().nullish(),
    distance_km: z.number().nullish(),
    elevation_gain_m: z.number().nullish(),
    notes: z.string().nullish(),
    tags: z.array(z.string()).optional().default([]),
    conditions_feedback: z.string().nullish(),
    decision_snapshot: z.string().nullish(),
    gpx_file_path: z.string().nullish(),
    sportstracklive_status: z
      .enum(['queued', 'uploading', 'uploaded', 'failed'])
      .nullish(),
    sportstracklive_track_id: z.number().nullish(),
    sportstracklive_error: z.string().nullish(),
    sportstracklive_uploaded_at: z.string().nullish(),
    gpx_metrics_excluded: z.boolean().optional(),
    gpx_max_altitude_m: z.number().nullish(),
    gpx_elevation_gain_m: z.number().nullish(),
    external_url: z.string().nullish(),
    youtube_urls: z.array(z.string()).optional(),
    video_markers: z.array(FlightVideoMarkerSchema).optional(),
    video_export_job_id: z.string().nullish(),
    video_export_status: z
      .enum([
        'processing',
        'completed',
        'failed',
        'queued',
        'running',
        'initializing',
        'capturing',
        'encoding',
        'cancelled',
      ])
      .nullish(),
    video_export_progress: z.number().nullish(),
    video_file_path: z.string().nullish(),
    video_file_exists: z.boolean().nullish(),
    youtube_telemetry_video_file_path: z.string().nullish(),
    youtube_telemetry_video_file_exists: z.boolean().nullish(),
    pano_video_file_exists: z.boolean().nullish(),
    pano_video_filename: z.string().nullish(),
    face_video_file_exists: z.boolean().nullish(),
    face_video_filename: z.string().nullish(),
    pilote_video_file_exists: z.boolean().nullish(),
    pilote_video_filename: z.string().nullish(),
    gopro_camera_file_exists: z.boolean().nullish(),
    has_osv: z.boolean().optional(),
    gopro_overlay_job_id: z.string().nullish(),
    gopro_overlay_status: z
      .enum([
        'queued',
        'preparing',
        'running',
        'completed',
        'failed',
        'cancelled',
      ])
      .nullish(),
    gopro_overlay_progress: z.number().nullish(),
    gopro_overlay_file_path: z.string().nullish(),
    gopro_overlay_file_exists: z.boolean().nullish(),
    gopro_overlay_gpx_offset: z.number().nullish(),
    gopro_overlays: z.array(GoproOverlayJobSchema).optional(),
    site: SiteSchema.optional(),
    created_at: z.string().optional(),
    updated_at: z.string().optional(),
  })
  .refine(
    (flight) =>
      Boolean(flight.external_provider) ===
      Boolean(flight.external_activity_id),
    {
      message:
        'external_provider and external_activity_id must both be provided or omitted',
      path: ['external_activity_id'],
    }
  );

export const FlightSummarySchema = z.object({
  id: z.string(),
  site_id: z.string().nullable(),
  site_name: z.string().nullable(),
  site_region: z.string().nullable(),
  landing_site_id: z.string().nullable().optional(),
  landing_site_name: z.string().nullable().optional(),
  name: z.string().nullable(),
  title: z.string().nullable(),
  tags: z.array(z.string()).default([]),
  flight_date: z.string(),
  departure_time: z.string().nullable(),
  duration_minutes: z.number().nullable(),
  max_altitude_m: z.number().nullable(),
  distance_km: z.number().nullable(),
  elevation_gain_m: z.number().nullable(),
  external_provider: z.string().nullable().optional(),
  gpx_provider: z.string().nullable().optional(),
  gopro_overlay_gpx_offset: z.number().nullable().optional(),
  has_gpx: z.boolean(),
  sportstracklive_status: z
    .enum(['queued', 'uploading', 'uploaded', 'failed'])
    .nullable()
    .optional(),
  sportstracklive_track_id: z.number().nullable().optional(),
  has_video: z.boolean(),
  has_camera: z.boolean(),
  youtube_telemetry_video_file_exists: z.boolean().default(false),
  has_youtube_video: z.boolean(),
  youtube_video_count: z.number().int().nonnegative(),
  youtube_video_types: z
    .array(
      z.enum([
        'gopro_overlay',
        'camera',
        'video',
        'pano',
        'face',
        'pilote',
        'highlight',
        'youtube_overlay',
        'youtube_telemetry',
      ])
    )
    .optional(),
  youtube_upload_status: z.string().nullable(),
  youtube_upload_progress: z.number().nullable(),
  youtube_overlay_export_status: z.string().nullable().optional(),
  youtube_overlay_export_progress: z.number().nullable().optional(),
  has_gopro_overlay: z.boolean(),
  has_pano_video: z.boolean(),
  has_osv: z.boolean().default(false),
  has_gpx_enrichment: z.boolean().optional(),
  has_gpx_enrichment_mismatch: z.boolean().optional(),
  has_face_video: z.boolean().optional(),
  has_pilote_video: z.boolean().optional(),
  has_highlight_video: z.boolean(),
  highlight_video_job_id: z.string().nullable().optional(),
  highlight_video_status: z.string().nullable().optional(),
  highlight_video_progress: z.number().nullable().optional(),
  video_export_job_id: z.string().nullable(),
  video_export_status: z.string().nullable(),
  video_export_progress: z.number().nullable(),
  gopro_overlay_job_id: z.string().nullable(),
  gopro_overlay_status: z.string().nullable(),
  gopro_overlay_progress: z.number().nullable(),
});

export const FlightSummariesResponseSchema = z.object({
  flights: z.array(FlightSummarySchema),
  total: z.number().int().nonnegative(),
  next_cursor: z.string().nullable(),
});

export const ActiveFlightMediaJobSchema = z.object({
  job_id: z.string(),
  flight_id: z.string().nullish(),
  status: z.string(),
  progress: z.number().nullish(),
  mode: z.string().nullish(),
});

export const ActiveFlightMediaJobsResponseSchema = z.object({
  jobs: z.array(ActiveFlightMediaJobSchema),
});

export const BackgroundOperationStepSchema = z.object({
  key: z.string(),
  status: z.enum([
    'pending',
    'running',
    'completed',
    'failed',
    'cancelled',
    'skipped',
  ]),
  progress: z.number().nullable().optional(),
  detail: z.string().nullable().optional(),
  started_at: z.string().nullable().optional(),
  completed_at: z.string().nullable().optional(),
});

export const BackgroundOperationSchema = z.object({
  operation_id: z.string(),
  operation_type: z.string(),
  title_key: z.string(),
  status: z.enum(['queued', 'running', 'completed', 'failed', 'cancelled']),
  progress: z.number().nullable().optional(),
  current_step_key: z.string().nullable().optional(),
  current_step_progress: z.number().nullable().optional(),
  current_step_detail: z.string().nullable().optional(),
  steps: z.array(BackgroundOperationStepSchema),
  result: z.record(z.string(), z.unknown()).nullable().optional(),
  error_key: z.string().nullable().optional(),
  error_detail: z.string().nullable().optional(),
  source_kind: z.string().nullable().optional(),
  source_id: z.string().nullable().optional(),
  flight_id: z.string().nullable().optional(),
  flight_name: z.string().nullable().optional(),
  can_cancel: z.boolean(),
  can_retry: z.boolean(),
  unread: z.boolean(),
  created_at: z.string(),
  started_at: z.string().nullable().optional(),
  completed_at: z.string().nullable().optional(),
  updated_at: z.string(),
});

export type BackgroundOperation = z.infer<typeof BackgroundOperationSchema>;
export type BackgroundOperationStep = z.infer<
  typeof BackgroundOperationStepSchema
>;

export const FlightStatsSchema = z.object({
  total_flights: z.number().catch(0),
  total_hours: z.number().catch(0),
  total_duration_minutes: z.number().catch(0),
  total_distance_km: z.number().catch(0),
  total_elevation_gain_m: z.number().catch(0),
  avg_duration_minutes: z.number().catch(0),
  avg_distance_km: z.number().catch(0),
  max_altitude_m: z.number().catch(0),
  favorite_spot: z.string().nullish(),
  favorite_site: SiteSchema.nullable(),
  last_flight_date: z.string().nullish(),
});

export const AlertSchema = z.object({
  id: z.string(),
  user_id: z.string(),
  name: z.string(),
  site_id: z.string(),
  condition_type: z.enum([
    'wind',
    'wind_direction',
    'rain',
    'cloud_base',
    'temperature',
  ]),
  operator: z.enum(['>', '<', '=', 'between']),
  threshold_min: z.number(),
  threshold_max: z.number(),
  is_active: z.boolean().catch(true),
  notify_via: z.enum(['telegram', 'email', 'both']),
  created_at: z.string().catch(''),
  updated_at: z.string().catch(''),
});

export const AlertHistorySchema = z.object({
  id: z.string(),
  alert_id: z.string(),
  triggered_at: z.string(),
  condition_value: z.number(),
  message: z.string(),
  alert: AlertSchema.optional(),
});

// ============================================================================
// WEATHER SCHEMAS
// ============================================================================
// Note: ForecastHourSchema, HourlyForecastItemSchema, DailyForecastItemSchema,
// and WeatherDataSchema have been removed as they are obsolete.
// The app now uses BackendWeatherResponseSchema directly and transforms
// data in useWeather hook.

// ============================================================================
// BACKEND API RESPONSE SCHEMAS (raw API format before transformation)
// ============================================================================

export const ConsensusHourSchema = z.object({
  hour: z.number(),
  num_sources: z.number().optional(),
  temperature: z.number().nullable(),
  temperature_confidence: z.number().optional(),
  wind_speed: z.number().nullable(),
  wind_confidence: z.number().optional(),
  wind_gust: z.number().nullable(),
  gust_confidence: z.number().optional(),
  wind_direction: z.number().nullable(),
  direction_confidence: z.number().optional(),
  precipitation: z.number().nullable(),
  precipitation_confidence: z.number().optional(),
  cloud_cover: z.number().nullable(),
  cloud_confidence: z.number().optional(),
  cape: z.number().nullish(),
  cape_confidence: z.number().optional(),
  lifted_index: z.number().nullish(),
  li_confidence: z.number().optional(),
  para_index: z.number().optional(), // Para-index score per hour
  verdict: z.string().optional(), // Verdict per hour
  thermal_strength: z.string().optional(), // Thermal strength
  sources: z.record(z.string(), z.any()).optional(), // Per-source data for tooltip
  source_freshness: z
    .record(
      z.string(),
      z.object({
        is_stale: z.boolean(),
        stale_reason: z.string().nullish(),
        cached_at: z.string().nullish(),
      })
    )
    .optional(),
});

export const SlotSchema = z.object({
  start_hour: z.number(),
  end_hour: z.number(),
  verdict: z.string(),
  reason: z.string().nullish().default(''),
});

export const MetricsSchema = z.object({
  avg_temp_c: z.number().nullable(),
  avg_wind_kmh: z.number().nullable(),
  max_gust_kmh: z.number().nullable(),
  total_rain_mm: z.number().nullable(),
});

export const BackendWeatherResponseSchema = z.object({
  site_id: z.string().catch(''),
  site_name: z.string().catch(''),
  day_index: z.number().catch(0),
  days: z.number().catch(1),
  sunrise: z.string().nullish(),
  sunset: z.string().nullish(),
  sources_metadata: z.record(z.string(), z.any()).optional(),
  consensus: z.array(ConsensusHourSchema).nullish(),
  para_index: z.number().catch(0),
  score: z.number().optional(),
  verdict: z.string().catch(''),
  emoji: z.string().catch(''),
  explanation: z.string().catch(''),
  metrics: MetricsSchema.optional(),
  slots: z.array(SlotSchema).optional(),
  slots_summary: z.string().catch(''),
  total_sources: z.number().optional(),
  cached_at: z.string().nullish(),
});

export const FlightDecisionLevelSchema = z.enum([
  'favorable',
  'vigilance',
  'limite',
  'deconseille',
  'unavailable',
]);

export const FlightObjectiveSchema = z.enum([
  'tranquille',
  'progression',
  'thermique',
]);

export const FlightDecisionRiskSeveritySchema = z.enum([
  'info',
  'vigilance',
  'limiting',
  'blocking',
]);

export const FlightDecisionDiagnosticSchema = z.object({
  code: z.string(),
  severity: FlightDecisionRiskSeveritySchema,
  translation_key: z.string(),
  params: z.record(z.string(), z.any()).default({}),
});

export const FlightDecisionWindowSchema = z.object({
  start_hour: z.number(),
  end_hour: z.number(),
  level: FlightDecisionLevelSchema,
  translation_key: z.string(),
  score_objectif: z.number(),
  min_score_objectif: z.number(),
  hours: z.array(z.number()),
  main_risk_codes: z.array(z.string()),
  summary_key: z.string(),
  summary_params: z.record(z.string(), z.any()),
});

export const FlightDecisionResponseSchema = z.object({
  site: z.object({
    id: z.string(),
    name: z.string(),
    usage_type: z.string().nullish(),
    orientation: z.string().nullish(),
  }),
  objective: FlightObjectiveSchema,
  timezone: z.string(),
  day_index: z.number(),
  summary: z.object({
    level: FlightDecisionLevelSchema,
    translation_key: z.string(),
    score_objectif: z.number(),
    title_key: z.string(),
    message_key: z.string(),
    message_params: z.record(z.string(), z.any()),
    main_risk_code: z.string().nullish(),
    has_recommended_window: z.boolean(),
  }),
  best_window: FlightDecisionWindowSchema.nullish(),
  least_unfavorable_window: FlightDecisionWindowSchema.nullish(),
  hourly: z.array(
    z.object({
      hour: z.number(),
      is_past: z.boolean(),
      level: FlightDecisionLevelSchema,
      translation_key: z.string(),
      score_objectif: z.number(),
      para_index: z.number(),
      risks: z.array(FlightDecisionDiagnosticSchema),
      wind: z.object({
        speed_kmh: z.number().nullish(),
        gust_kmh: z.number().nullish(),
        direction_deg: z.number().nullish(),
        direction_label: z.string().nullish(),
      }),
      wind_decollage: z.object({
        status: z.string(),
        translation_key: z.string(),
        angle_deviation_deg: z.number().nullish(),
        selected_orientation: z.string().nullish(),
        severity: FlightDecisionRiskSeveritySchema,
      }),
      thermal: z.object({
        strength: z.string(),
        cape: z.number().nullish(),
        lifted_index: z.number().nullish(),
        objective_effect: z.string(),
        translation_key: z.string(),
      }),
      confidence: z.object({
        level: z.string(),
        score: z.number(),
        source_count: z.number(),
      }),
    })
  ),
  risks: z.array(FlightDecisionDiagnosticSchema),
  confidence: z.object({
    level: z.string(),
    score: z.number(),
    translation_key: z.string(),
    source_count: z.number(),
    expected_source_count: z.number(),
    freshness: z.object({
      cached_at: z.string().nullish(),
      age_minutes: z.number().nullish(),
      status: z.string(),
    }),
    diagnostics: z.array(FlightDecisionDiagnosticSchema),
  }),
  landing_safety: z.object({
    status: z.enum(['evaluated', 'not_configured', 'unavailable']),
    level: FlightDecisionLevelSchema,
    translation_key: z.string(),
    summary_key: z.string(),
    summary_params: z.record(z.string(), z.any()),
    landings: z.array(
      z.object({
        site_id: z.string(),
        name: z.string(),
        distance_km: z.number().nullish(),
        is_primary: z.boolean(),
        level: FlightDecisionLevelSchema,
        score_objectif: z.number().nullish(),
        risks: z.array(FlightDecisionDiagnosticSchema),
      })
    ),
  }),
  live_wind: z.object({
    status: z.enum(['not_evaluated', 'unavailable', 'evaluated', 'stale']),
    influences_confidence: z.boolean(),
    stations: z.array(z.record(z.string(), z.any())),
    diagnostics: z.array(FlightDecisionDiagnosticSchema),
  }),
  alternatives: z.array(z.record(z.string(), z.any())),
  cached_at: z.string().nullish(),
});

export const AzbaConstraintSchema = z.object({
  id: z.string(),
  name: z.string(),
  zone_type: z.string().nullish(),
  valid_from: z.string().nullish(),
  valid_to: z.string().nullish(),
  floor: z.string().nullish(),
  ceiling: z.string().nullish(),
  geometry: z.record(z.string(), z.any()).nullish(),
  distance_km: z.number().nullish(),
});

export const AzbaAirspaceResponseSchema = z.object({
  site_id: z.string(),
  site_name: z.string(),
  status: z.enum(['clear', 'blocking', 'unknown']),
  source: z.string(),
  source_url: z.string(),
  retrieved_at: z.string(),
  valid_from: z.string(),
  valid_to: z.string(),
  radius_km: z.number(),
  latest_azba_date: z.string().nullish(),
  constraints: z.array(AzbaConstraintSchema),
  message: z.string().nullish(),
});

// ============================================================================
// API WRAPPER SCHEMA
// ============================================================================

export const ApiResponseSchema = <T extends z.ZodTypeAny>(dataSchema: T) =>
  z.object({
    data: dataSchema,
    message: z.string().optional(),
    status: z.enum(['success', 'error']),
  });

// ============================================================================
// SPECIALIZED API RESPONSE SCHEMAS
// ============================================================================

export const SitesApiResponseSchema = z.object({
  sites: z.array(SiteSchema),
});

export const FlightsApiResponseSchema = z.object({
  flights: z.array(FlightSchema),
});

// ============================================================================
// DAILY SUMMARY SCHEMA
// ============================================================================

export const DailySummaryDaySchema = z.object({
  day_index: z.number(),
  date: z.string(),
  para_index: z.number(),
  score: z.number().optional(),
  verdict: z.string(),
  emoji: z.string(),
  temp_min: z.number(),
  temp_max: z.number(),
  wind_avg: z.number(),
  precipitation_mm: z.number().nullish(),
  cloud_cover_avg: z.number().nullish(),
});

export const DailySummarySchema = z.object({
  site_id: z.string(),
  site_name: z.string(),
  days: z.array(DailySummaryDaySchema),
  cached_at: z.string().nullish(),
});

// ============================================================================
// PARAGLIDING SPOT SEARCH SCHEMAS
// ============================================================================

export const ParaglidingSpotBaseSchema = z.object({
  id: z.string(),
  name: z.string(),
  type: z.enum(['takeoff', 'landing', 'both']),
  latitude: z.number(),
  longitude: z.number(),
  elevation_m: z.number().nullish(),
  orientation: z.string().nullish(),
  rating: z.number().nullish(),
  country: z.string().default('FR'),
  source: z.string(), // "openaip", "paraglidingspots", "merged"
});

export const ParaglidingSpotSearchResultSchema =
  ParaglidingSpotBaseSchema.extend({
    distance_km: z.number().nullish(),
  });

export const SpotSearchResponseSchema = z.object({
  query: z.record(z.string(), z.any()),
  total: z.number(),
  spots: z.array(ParaglidingSpotSearchResultSchema),
});

// ============================================================================
// GEOCODE RESPONSE SCHEMA
// ============================================================================

export const GeocodeResponseSchema = z.object({
  name: z.string(),
  latitude: z.number(),
  longitude: z.number(),
  display_name: z.string(),
});

export const LocationSuggestionSchema = z.object({
  id: z.string(),
  name: z.string(),
  display_name: z.string(),
  latitude: z.number(),
  longitude: z.number(),
  country: z.string().default('FR'),
});

export const LocationSearchResponseSchema = z.object({
  query: z.string(),
  locations: z.array(LocationSuggestionSchema),
});

export const NearbyFlightOptionsResponseSchema = z.object({
  city_option: LocationSuggestionSchema,
  radius_km: z.number(),
  limit: z.number(),
  takeoffs: z.array(ParaglidingSpotSearchResultSchema),
  landings: z.array(ParaglidingSpotSearchResultSchema),
});

export const SpotWeatherResponseSchema = BackendWeatherResponseSchema.extend({
  spot_id: z.string().optional(),
  spot_name: z.string().optional(),
  spot_type: z.string().optional(),
  spot_orientation: z.string().nullish(),
  spot_elevation_m: z.number().nullish(),
  spot_rating: z.number().nullish(),
  coordinates: z
    .object({ latitude: z.number(), longitude: z.number() })
    .optional(),
}).transform((data) => ({
  ...data,
  site_id: data.site_id || data.spot_id || '',
  site_name: data.site_name || data.spot_name || '',
}));

// ============================================================================
// BEST SPOT SCHEMAS
// ============================================================================

export const BestSpotSiteSchema = z.object({
  id: z.string(),
  name: z.string(),
  code: z.string().optional(),
  latitude: z.number().optional(),
  longitude: z.number().optional(),
  rating: z.number().nullish(),
  orientation: z.string().nullish(),
});

export const BestSpotResultSchema = z.object({
  site: BestSpotSiteSchema.nullable(),
  paraIndex: z.number(),
  windDirection: z.string().nullish(),
  windSpeed: z.number().nullish(),
  windFavorability: z.string().optional(),
  score: z.number().optional(),
  verdict: z.string().optional(),
  reason: z.string(),
  flyableSlot: z.string().nullish(),
  thermalCeiling: z.number().nullish(),
  cached_at: z.string().nullish(),
});

export const HourlyBestSpotsResultSchema = z.object({
  dayIndex: z.number(),
  startHour: z.number(),
  hours: z.array(BestSpotResultSchema.extend({ hour: z.number() })),
});

// ============================================================================
// FLIGHT RECORDS SCHEMAS
// ============================================================================

export const FlightRecordSchema = z.object({
  value: z.number(),
  flight_id: z.string(),
  flight_name: z.string(),
  flight_date: z.string().nullish(),
  site_name: z.string().nullish(),
  site_id: z.string().nullish(),
  departure_time: z.string().nullish(),
  partial: z.boolean().optional().default(false),
});

export const TakeoffUsageRecordSchema = z.object({
  value: z.number(),
  site_id: z.string(),
  site_name: z.string(),
  partial: z.boolean().optional().default(false),
});

export const MonthActivityRecordSchema = z.object({
  value: z.number(),
  month: z.string(),
  partial: z.boolean().optional().default(false),
});

export const FlightRecordsSchema = z.object({
  longest_duration: FlightRecordSchema.nullish(),
  highest_altitude: FlightRecordSchema.nullish(),
  longest_distance: FlightRecordSchema.nullish(),
  max_speed: FlightRecordSchema.nullish(),
  max_climb_rate: FlightRecordSchema.nullish(),
  max_sink_rate: FlightRecordSchema.nullish(),
  takeoff_elevation_gain: FlightRecordSchema.nullish(),
  earliest_takeoff: FlightRecordSchema.nullish(),
  latest_takeoff: FlightRecordSchema.nullish(),
  most_used_takeoff: TakeoffUsageRecordSchema.nullish(),
  most_active_month: MonthActivityRecordSchema.nullish(),
});

// ============================================================================
// GPX DATA SCHEMAS
// ============================================================================

export const GeoPointSchema = z.object({
  lat: z.number(),
  lon: z.number(),
  elevation: z.number(),
  timestamp: z.number(),
  speed_kmh: z.number().optional(),
});

export const GPXDataSchema = z.object({
  coordinates: z.array(GeoPointSchema),
  max_altitude_m: z.number(),
  min_altitude_m: z.number(),
  altitude_range_m: z.number().optional(),
  takeoff_altitude_m: z.number().optional(),
  landing_altitude_m: z.number().optional(),
  elevation_gain_m: z.number(),
  elevation_loss_m: z.number(),
  total_distance_km: z.number(),
  max_distance_from_takeoff_km: z.number().optional(),
  flight_duration_seconds: z.number(),
  average_speed_kmh: z.number().optional(),
  max_speed_kmh: z.number().optional(),
  max_climb_rate_ms: z.number().optional(),
  max_sink_rate_ms: z.number().optional(),
});

// ============================================================================
// TYPE EXPORTS
// ============================================================================

// Mutation schemas: use optional (not nullish) since we send values or omit fields
export const SiteUpdateSchema = z
  .object({
    name: z.string(),
    code: z.string(),
    latitude: z.number(),
    longitude: z.number(),
    elevation_m: z.number().nullable(),
    region: z.string(),
    country: z.string(),
    orientation: z.string(),
    camera_angle: z.number().nullable(),
    camera_distance: z.number().nullable(),
    camera_close_zoom_percent: z.number().nullable(),
    camera_transition_percent: z.number().nullable(),
    usage_type: z.enum(['takeoff', 'landing', 'both']),
    description: z.string(),
    practical_info: z.record(z.string(), z.string()),
  })
  .partial();

export const CreateSiteSchema = SiteUpdateSchema.omit({
  camera_angle: true,
  camera_distance: true,
  camera_close_zoom_percent: true,
  camera_transition_percent: true,
}).required({
  name: true,
  latitude: true,
  longitude: true,
});

export type Site = z.infer<typeof SiteSchema>;
export type SiteUpdate = z.infer<typeof SiteUpdateSchema>;
export type CreateSiteData = z.infer<typeof CreateSiteSchema>;
export type FlightVideoMarker = z.infer<typeof FlightVideoMarkerSchema>;
export type Flight = z.infer<typeof FlightSchema>;
export type HighlightVideoJob = z.infer<typeof HighlightVideoJobSchema>;
export type GoproOverlayJob = z.infer<typeof GoproOverlayJobSchema>;
export type YoutubeVideoAssociation = z.infer<
  typeof YoutubeVideoAssociationSchema
>;
export type FlightSummary = z.infer<typeof FlightSummarySchema>;
export type FlightSummariesResponse = z.infer<
  typeof FlightSummariesResponseSchema
>;
export type ActiveFlightMediaJob = z.infer<typeof ActiveFlightMediaJobSchema>;
export type FlightStats = z.infer<typeof FlightStatsSchema>;
export type Alert = z.infer<typeof AlertSchema>;
export type ConsensusHour = z.infer<typeof ConsensusHourSchema>;
export type BackendWeatherResponse = z.infer<
  typeof BackendWeatherResponseSchema
>;
export type FlightObjective = z.infer<typeof FlightObjectiveSchema>;
export type FlightDecisionResponse = z.infer<
  typeof FlightDecisionResponseSchema
>;
export type AzbaConstraint = z.infer<typeof AzbaConstraintSchema>;
export type AzbaAirspaceResponse = z.infer<typeof AzbaAirspaceResponseSchema>;
export type Slot = z.infer<typeof SlotSchema>;
export type Metrics = z.infer<typeof MetricsSchema>;
export type DailySummaryDay = z.infer<typeof DailySummaryDaySchema>;
export type DailySummary = z.infer<typeof DailySummarySchema>;
export type ParaglidingSpotBase = z.infer<typeof ParaglidingSpotBaseSchema>;
export type ParaglidingSpotSearchResult = z.infer<
  typeof ParaglidingSpotSearchResultSchema
>;
export type SpotSearchResponse = z.infer<typeof SpotSearchResponseSchema>;
export type GeocodeResponse = z.infer<typeof GeocodeResponseSchema>;
export type LocationSuggestion = z.infer<typeof LocationSuggestionSchema>;
export type LocationSearchResponse = z.infer<
  typeof LocationSearchResponseSchema
>;
export type NearbyFlightOptionsResponse = z.infer<
  typeof NearbyFlightOptionsResponseSchema
>;
export type SpotWeatherResponse = z.infer<typeof SpotWeatherResponseSchema>;
export type FlightRecord = z.infer<typeof FlightRecordSchema>;
export type FlightRecords = z.infer<typeof FlightRecordsSchema>;
export type GeoPoint = z.infer<typeof GeoPointSchema>;
export type GPXData = z.infer<typeof GPXDataSchema>;
export type BestSpotSite = z.infer<typeof BestSpotSiteSchema>;
export type BestSpotResult = z.infer<typeof BestSpotResultSchema>;
export type HourlyBestSpotsResult = z.infer<typeof HourlyBestSpotsResultSchema>;
