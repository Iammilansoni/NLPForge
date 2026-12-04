/**
 * API Types for NLPForge Backend Integration
 * Aligned with backend endpoints and response formats
 */

// ============================================================================
// Search API Types
// ============================================================================

export interface SearchRequest {
  query: string;
  top_k?: number;
  intent?: string[];
  min_similarity?: number;
  from_date?: string;
  to_date?: string;
  template_version?: string;
  embedding_model?: string; // Add embedding model selection
}

export interface SearchResultItem {
  query: string;
  api: string;
  endpoint: string;
  request: Record<string, any>;
  response: Record<string, any>;
  cosine_distance: number;
  cosine_similarity: number;
  intent?: string;
  confidence?: number;
  template_name?: string;
  template_version?: string;
  created_at?: string;
  hash_id?: string;
}

export interface SearchResponse {
  input_query: string;
  top_k: number;
  results: SearchResultItem[];
}

// ============================================================================
// Template API Types
// ============================================================================

export interface ParameterModel {
  name: string;
  type: string;
  value?: string;
  example?: string;
  required: boolean;
  description?: string;
}

export interface TemplateModel {
  template_id?: string;
  api_name: string;
  description: string;
  endpoint: string;
  base_url?: string;
  method: string;
  intent_keywords: string[];
  parameters: ParameterModel[];
  example_queries: string[];
  response_format?: Record<string, any>;
  status?: 'active' | 'draft' | 'deprecated' | 'review' | 'approved' | 'rejected';
  confidence?: number;
  version?: string;
  created_at?: string;
  updated_at?: string;
  created_by?: string;
}

export interface TemplateCreateRequest {
  api_name: string;
  description: string;
  endpoint: string;
  method: string;
  intent_keywords: string[];
  parameters: ParameterModel[];
  example_queries?: string[];
  response_format?: Record<string, any>;
}

export interface TemplateUpdateRequest {
  description?: string;
  endpoint?: string;
  method?: string;
  intent_keywords?: string[];
  parameters?: ParameterModel[];
  example_queries?: string[];
  response_format?: Record<string, any>;
  status?: 'active' | 'draft' | 'deprecated';
}

export interface TemplateSyncResponse {
  success: boolean;
  message: string;
  added: number;
  updated: number;
  total: number;
}

export interface TemplateReloadResponse {
  success: boolean;
  message: string;
  services_reloaded: string[];
  templates_count: number;
}

export interface TemplateStatsResponse {
  total_templates: number;
  by_status: {
    draft: number;
    review: number;
    approved: number;
    rejected: number;
  };
}

// ============================================================================
// Dataset API Types
// ============================================================================

export interface DatasetRow {
  id?: string;
  case_name?: string;
  intent: string;
  query: string;
  slots?: Record<string, any>;
  request_json?: Record<string, any>;
  expected_json?: Record<string, any>;
  template_version?: string;
  similarity?: number;
  hash_id?: string;
  created_at?: string;
  updated_at?: string;
  tags?: string[];
}

export interface DatasetListResponse {
  datasets: string[];
}

export interface DatasetUploadResponse {
  message: string;
  file?: string;
  result?: {
    inserted: number;
    total: number;
  };
}

export interface DatasetGenerateRequest {
  template_id: string;
  num_examples?: number;
  custom_prompt?: string;
  focus_areas?: string[];
  scenario_distribution?: Record<string, number>;
  // Legacy fields (deprecated)
  seed_prompt?: string;
  examples?: number;
  api_name?: string;
  endpoint?: string;
  intent?: string;
  include_negatives?: boolean;
  include_boundaries?: boolean;
  include_security?: boolean;
  model?: string;
}

export interface DatasetGenerateResponse {
  message: string;
  csv_path: string;
  ingestion?: {
    inserted: number;
    total: number;
  };
  dataset_info?: {
    intent: string;
    total_examples: number;
    base_examples: number;
    generated_examples: number;
  };
}

export interface DatasetExportRequest {
  format: 'csv';
  intent?: string;
  from_date?: string;
  to_date?: string;
  ids?: string[];
}

// ============================================================================
// Query API Types (Main endpoint)
// ============================================================================

export interface QueryRequest {
  query: string;
  generate_dataset?: boolean;
  num_examples?: number;
  top_k?: number;
}

export interface QueryResponse {
  query: string;
  intent: string;
  slots: Record<string, any>;
  confidence: number;
  best_matches: Array<{
    api: string;
    score: number;
    confidence: number;
  }>;
  dataset_generated?: boolean;
  dataset_info?: {
    intent: string;
    total_examples: number;
    base_examples: number;
    generated_examples: number;
    paths: {
      csv: string;
      json: string;
    };
    redis_keys: number;
  };
  search_results?: SearchResultItem[];
}

// ============================================================================
// Common Types
// ============================================================================

export interface ApiErrorResponse {
  error: string;
  detail?: string;
  timestamp?: string;
  request_id?: string;
}

export interface PaginationParams {
  page?: number;
  page_size?: number;
}

export interface PaginatedResponse<T> {
  items: T[];
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
}

export type SortDirection = 'asc' | 'desc';

export interface SortParams {
  sort_by?: string;
  sort_direction?: SortDirection;
}

// ============================================================================
// Filter Types
// ============================================================================

export interface SearchFilters {
  intent?: string[];
  min_similarity?: number;
  max_similarity?: number;
  from_date?: string;
  to_date?: string;
  template_version?: string;
}

export interface TemplateFilters {
  status?: ('active' | 'draft' | 'deprecated' | 'review' | 'approved' | 'rejected')[];
  intent?: string[];
  min_confidence?: number;
  max_confidence?: number;
}

export interface DatasetFilters {
  intent?: string[];
  template_version?: string[];
  from_date?: string;
  to_date?: string;
  has_similarity?: boolean;
}

// ============================================================================
// Run API Types (Query Execution & Results)
// ============================================================================

export type RunStep =
  | 'queued'
  | 'parse_intent'
  | 'dataset_generated'
  | 'embeddings_done'
  | 'vector_search_done'
  | 'ready'
  | 'selenium_running'
  | 'selenium_done'
  | 'complete'
  | 'error'
  | 'failed';

export interface RunStatus {
  run_id: string;
  step: RunStep;
  progress: number; // 0.0 - 1.0
  logs?: string[];
  error?: string;
  started_at: string;
  updated_at: string;
  completed_at?: string;
}

export interface MeaningJSON {
  intent: string;
  template: string;
  slots: Record<string, any>;
  confidence: number;
  evidence: {
    similar_cases: Array<{
      id: string;
      similarity: number;
      text?: string;
    }>;
  };
}

export interface SeleniumResults {
  pass_rate: number;
  total_tests: number;
  passed: number;
  failed: number;
  skipped?: number;
  duration_ms: number;
  started_at: string;
  completed_at: string;
  artifacts: Array<{
    type: 'screenshot' | 'video' | 'log' | 'report';
    url: string;
    name: string;
    size_bytes?: number;
  }>;
  test_cases: Array<{
    id: string;
    name: string;
    status: 'passed' | 'failed' | 'skipped';
    duration_ms: number;
    error?: string;
    screenshot_url?: string;
  }>;
}

export interface RunResults {
  run_id: string;
  meaning_json: MeaningJSON;
  template: TemplateModel;
  dataset_stats: {
    total_cases: number;
    generated_at: string;
    size_bytes?: number;
  };
  selenium_results?: SeleniumResults;
  created_at: string;
  completed_at?: string;
}

export interface CreateRunRequest {
  text: string;
  options?: {
    generate_dataset?: boolean;
    compute_embeddings?: boolean;
    run_selenium?: boolean;
    dataset_size?: number;
  };
}

export interface CreateRunResponse {
  run_id: string;
  status: 'queued' | 'running';
  message?: string;
}

// ============================================================================
// Semantic Retrieve API Types
// ============================================================================

export interface SemanticRetrieveStage1Result {
  query: string;
  similarity_score: number;
  t_id: string;
  api_name?: string;
  row_id?: string;
}

/** Stage 2: one template candidate after max-pooling its utterance rows. */
export interface SemanticRetrieveStage2Result {
  t_id: string;
  rank: number;
  ce_score: number;
  vector_score: number;
  match_count: number;
  api_name: string;
  endpoint: string;
  method: string;
  best_utterance: string;
}

export interface SemanticRetrieveFinalOutput {
  t_id: string;
  api_name: string;
  endpoint: string;
  method: string;
  confidence_score: number;
  base_url?: string;
  extracted_base_url?: string | null;
  effective_base_url?: string;
  url_source?: 'query' | 'template';
  request_schema?: Record<string, unknown> | null;
  response_schema?: Record<string, unknown> | null;
  extracted_request_body?: Record<string, unknown> | null;
}

/** Stage 3 outcome. ok=false + degraded=false means validation failed. */
export interface ExtractedField {
  value: unknown;
  /** "rule": read straight off the request. "llm": the model found it, and it was checked against the request. */
  source: 'rule' | 'llm';
  confidence: number;
}

export interface SemanticRetrieveExtraction {
  ok: boolean;
  values: Record<string, unknown>;
  missing_required: string[];
  /** Where each value came from and how sure it is. */
  fields?: Record<string, ExtractedField>;
  /** Values the model suggested that the request does not support, with the reason. */
  unverified?: Record<string, { value: unknown; reason: string }>;
  /** The least certain field's confidence. */
  confidence?: number | null;
  strategy?: string;
  degraded: boolean;
  reason?: string | null;
  /** Model calls made; 0 when rules extracted everything. */
  attempts: number;
  latency_ms: number;
  model?: string | null;
}

export interface SemanticRetrieveRanking {
  strategy: 'vector_maxpool' | 'cross_encoder' | 'vector_maxpool_fallback' | string;
  degraded: boolean;
  degraded_reason?: string | null;
  reranker_model?: string;
  rows_cross_encoded: number;
}

export interface SemanticRetrieveMetadata {
  query: string;
  embedding_model?: string;
  embedding_dimension?: number;
  stage1_top_k?: number;
  stage2_top_k?: number;
  total_candidates?: number;
  processing_time_ms?: number;
  best_utterance?: string;
  vector_score?: number;
  reranker_enabled?: boolean;
  timings_ms?: { embed: number; vector_search: number; ranking: number; extraction: number };
  /** The embedding model this search used. */
  embedding?: EmbeddingSelection;
  /** Datasets left out because they were embedded with a different model. */
  excluded_datasets?: EmbeddingGroup[];
}

export interface SemanticRetrieveResponse {
  success: boolean;
  error?: string;
  message?: string;
  stage1_vector_search: SemanticRetrieveStage1Result[];
  stage2_reranking: SemanticRetrieveStage2Result[];
  final_output: SemanticRetrieveFinalOutput | null;
  metadata: SemanticRetrieveMetadata;
  extracted_request_body?: Record<string, unknown> | null;
  extraction?: SemanticRetrieveExtraction | null;
  ranking?: SemanticRetrieveRanking | null;
  degraded?: boolean;
  api_name?: string;
  endpoint?: string;
  method?: string;
  base_url?: string;
  confidence?: number;
  alternatives?: SemanticRetrieveStage2Result[];
  /** How to make datasets from other embedding models searchable. */
  options?: MismatchOption[] | null;
}

// ============================================================================
// Model catalogue
// ============================================================================

export type CatalogModelStatus = 'active' | 'deprecated' | 'retired';

export interface CatalogModel {
  provider: string;
  provider_label?: string;
  model_id: string;
  kind: 'llm' | 'embedding';
  display_name: string;
  description?: string | null;
  context_tokens?: number | null;
  /** Embedding width; null until measured. */
  dimension?: number | null;
  is_local: boolean;
  is_free?: boolean | null;
  is_new?: boolean;
  status: CatalogModelStatus;
  /** Plain-English explanation of a non-active status. */
  status_reason?: string | null;
  /** Shutdown date announced by the provider (ISO date). */
  shutdown_date?: string | null;
  first_seen_at?: string;
  last_seen_at?: string;
  /** Listed for everyone (deployment/public credentials) vs found with your own key. */
  shared?: boolean;
}

export interface CatalogSource {
  provider: string;
  provider_label: string;
  scope: 'shared' | 'yours';
  model_count: number;
  last_success_at: string | null;
  last_attempt_at: string | null;
  last_error: string | null;
  last_error_code: string | null;
}

export interface ModelCatalogResponse {
  models: CatalogModel[];
  sources: CatalogSource[];
  counts: { llm: number; embedding: number };
  policy: {
    sync_interval_minutes: number;
    retire_grace_hours: number;
    retired_retention_days: number;
    new_badge_days: number;
  };
}

export interface ModelCatalogSyncResult {
  provider: string;
  provider_label: string;
  scope: 'shared' | 'yours';
  ok: boolean;
  model_count: number;
  added: number;
  deprecated: number;
  retired: number;
  deleted: number;
  error: string | null;
}

export interface ModelDiscoveryResponse {
  ok: boolean;
  error?: string;
  error_code?: string;
  provider_label?: string;
  models: CatalogModel[];
}

// ============================================================================
// Providers and embedding models
// ============================================================================

/** One entry of the backend provider registry (GET /llm-config/providers). */
export interface ProviderInfo {
  id: string;
  label: string;
  description: string;
  api: string;
  base_url: string;
  key_url: string;
  requires_key: boolean;
  list_requires_key: boolean;
  chat: boolean;
  embeddings: boolean;
  local: boolean;
  free_tier: boolean;
  custom_base_url: boolean;
  embed_batch: number;
  /** How the current user can reach it: their own connection, a deployment key, no key needed, or not at all. */
  access: 'connection' | 'deployment' | 'none-needed' | null;
}

/** The (provider, model, dimension) that search and embedding use. */
export interface EmbeddingSelection {
  provider: string;
  provider_label: string;
  model_id: string;
  dimension: number;
  is_default: boolean;
  label: string;
}

/** Datasets whose vectors came from one embedding model. */
export interface EmbeddingGroup {
  provider: string;
  provider_label: string;
  model_id: string;
  dimension: number;
  label: string;
  matches_active?: boolean;
  datasets: Array<{ dataset_id: string; name: string; rows: number }>;
}

export interface EmbeddingSettingsResponse {
  active: EmbeddingSelection;
  deployment_default: { provider: string; provider_label: string; model_id: string; dimension: number };
  providers: Array<
    ProviderInfo & {
      connected: boolean;
      credential_source: string | null;
      last_error_code?: string | null;
      last_error?: string | null;
    }
  >;
  models: CatalogModel[];
  groups: EmbeddingGroup[];
  needs_reembed: Array<{ dataset_id: string; name: string; rows: number }>;
  message?: string;
}

/** A way out of a model mismatch, as offered by the backend. */
export interface MismatchOption {
  action: 'switch_model' | 'reembed' | 'reembed_all';
  label: string;
  description: string;
  provider?: string;
  model_id?: string;
  dimension?: number;
  dataset_id?: string;
  dataset_ids?: string[];
}

export interface EmbedQueuedResponse {
  success: boolean;
  queued?: boolean;
  dataset_id: string;
  status: string;
  provider?: string;
  model_id?: string;
  dimension?: number;
  message: string;
}
