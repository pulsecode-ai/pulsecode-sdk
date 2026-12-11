import { HttpClient } from './http-client';

export interface RetrievalClientOptions {
  host: string;
  apiKey?: string;
  timeout?: number;
}

/** Fusion channel used by a retrieval query. Mirrors the server's `SearchMode`. */
export type RetrievalSearchMode = 'hybrid' | 'lexical' | 'vector' | 'graph';

/** Index lifecycle state. Mirrors the server's `IndexState`. */
export type RetrievalIndexState = 'ready' | 'building' | 'stale' | 'error' | 'absent';

/** Per-channel availability reported by the index, keyed by channel name. */
export type RetrievalChannelStates = Record<string, string>;

export interface RetrievalIndexStatus {
  workspace: string;
  project_root: string;
  mode: string;
  state: RetrievalIndexState;
  files_total: number;
  files_indexed: number;
  files_pending: number;
  files_skipped: number;
  size_bytes: number;
  schema_version: number;
  algo_version: number;
  embedding_model: string | null;
  channels: RetrievalChannelStates;
  gitignore: string;
  updated_at: string;
  last_error: string | null;
  head_changed: boolean;
  /** `true` while the very first index build has not completed yet. */
  first_build?: boolean;
  /** ISO timestamp of the in-flight build start; `null` when idle. */
  building_since?: string | null;
  /** Build phase while `state === 'building'`; `null` when idle. */
  phase?: string | null;
}

/** Accepted response for `ensure({ background: true })`. */
export interface RetrievalEnsureAcceptedResponse {
  accepted: boolean;
  state: string;
}

/**
 * Type guard for the background `ensure` branch. A synchronous `ensure`
 * returns {@link RetrievalIndexStatus}, while a background request returns
 * {@link RetrievalEnsureAcceptedResponse}.
 */
export function isRetrievalEnsureAccepted(
  value: RetrievalIndexStatus | RetrievalEnsureAcceptedResponse
): value is RetrievalEnsureAcceptedResponse {
  return 'accepted' in value;
}

/** Read-only project-root resolution; never opens or creates the index. */
export interface RetrievalResolveResponse {
  project_root: string;
  mode: string;
  registered: string[];
  exists: boolean;
  is_git: boolean;
}

export interface RetrievalSearchHit {
  chunk_id: string;
  path: string;
  start_line: number;
  end_line: number;
  snippet: string;
  truncated: boolean;
  sources: string[];
  ranks: Record<string, number>;
  score: number;
  symbol: string | null;
  language: string | null;
}

export interface RetrievalSearchResponse {
  query: string;
  mode: string;
  took_ms: number;
  results: RetrievalSearchHit[];
  /** Set when a channel was unavailable, e.g. `lexical` when the index degraded. */
  degraded: string | null;
}

export interface RetrievalRebuildResponse {
  accepted: boolean;
  state: string;
}

export interface RetrievalCancelResponse {
  cancelled: boolean;
}

export interface RetrievalImpactEntry {
  relpath: string;
  edge_type: string;
  hops: number;
  /** `true` when the referenced node no longer exists and needs review. */
  needs_check: boolean;
}

export interface RetrievalImpactResponse {
  path: string;
  upstream: RetrievalImpactEntry[];
  downstream: RetrievalImpactEntry[];
}

export interface RetrievalEnsureRequest {
  /**
   * Registered workspace id or an existing absolute directory path. The server
   * resolves it to the project root before opening the index.
   */
  workspace: string;
  /** Rebuild from scratch instead of using the incremental check. */
  force?: boolean;
  /**
   * Trigger the build in the background and return immediately with an
   * accepted response. Defaults to the synchronous behaviour.
   */
  background?: boolean;
}

export interface RetrievalRebuildRequest {
  workspace: string;
  /** Cancel an in-flight rebuild first instead of returning 409. */
  cancel_if_running?: boolean;
}

export interface RetrievalSearchOptions {
  query: string;
  mode?: RetrievalSearchMode;
  /** Maximum number of hits; the server accepts 1-50 (default 10). */
  top_k?: number;
  /** Context expansion hops; currently the server only accepts 0. */
  expand?: number;
  /** Substring filter applied to workspace-relative paths. */
  path_filter?: string | null;
}

export interface RetrievalSearchRequest extends RetrievalSearchOptions {
  workspace: string;
}

export interface RetrievalImpactQuery {
  workspace: string;
  /** Workspace-relative path of the changed file. */
  path: string;
}

/**
 * Client for the Agent Server retrieval index endpoints under `/api/retrieval`.
 *
 * Server-level operations take a `workspace` id or absolute path;
 * {@link RetrievalClient.searchInConversation} resolves the workspace from the
 * conversation instead, so callers that only hold a conversation id can search
 * without an extra lookup.
 *
 * Errors surface as {@link HttpError}; the server's contract codes
 * (`INVALID_WORKSPACE`, `EMPTY_QUERY`, `INDEX_NOT_READY`, `REBUILD_IN_PROGRESS`,
 * `INDEX_IO_ERROR`, `IMPACT_UNSUPPORTED`) are in `error.response.detail.code`
 * with the readable message in `error.detail`.
 */
export class RetrievalClient {
  public readonly host: string;
  public readonly apiKey?: string;
  private readonly client: HttpClient;

  constructor(options: RetrievalClientOptions) {
    this.host = options.host.replace(/\/$/, '');
    this.apiKey = options.apiKey;
    this.client = new HttpClient({
      baseUrl: this.host,
      apiKey: this.apiKey,
      timeout: options.timeout || 60000,
    });
  }

  /**
   * Snapshot the index state for a workspace.
   *
   * `GET /api/retrieval/index/status?workspace=...`
   */
  async status(workspace: string): Promise<RetrievalIndexStatus> {
    const response = await this.client.get<RetrievalIndexStatus>('/api/retrieval/index/status', {
      params: { workspace },
    });
    return response.data;
  }

  /**
   * Make sure the index is usable, building it when needed.
   *
   * With `background: true` the server submits the build and returns
   * {@link RetrievalEnsureAcceptedResponse} immediately; otherwise it waits and
   * returns the full {@link RetrievalIndexStatus}. Use
   * {@link isRetrievalEnsureAccepted} to discriminate the result.
   *
   * `POST /api/retrieval/index/ensure`
   */
  async ensure(
    request: RetrievalEnsureRequest
  ): Promise<RetrievalIndexStatus | RetrievalEnsureAcceptedResponse> {
    const body: RetrievalEnsureRequest = { workspace: request.workspace };
    if (request.force !== undefined) body.force = request.force;
    if (request.background !== undefined) body.background = request.background;
    const response = await this.client.post<RetrievalIndexStatus | RetrievalEnsureAcceptedResponse>(
      '/api/retrieval/index/ensure',
      body
    );
    return response.data;
  }

  /**
   * Resolve a workspace id or absolute path to its project root without
   * opening the index, creating `.pulsecode`, or writing `.gitignore`.
   *
   * `GET /api/retrieval/index/resolve?workspace=...`
   */
  async resolve(workspace: string): Promise<RetrievalResolveResponse> {
    const response = await this.client.get<RetrievalResolveResponse>(
      '/api/retrieval/index/resolve',
      { params: { workspace } }
    );
    return response.data;
  }

  /**
   * Start a full rebuild in the background. An in-flight rebuild answers 409
   * unless `cancel_if_running` is set.
   *
   * `POST /api/retrieval/index/rebuild`
   */
  async rebuild(request: RetrievalRebuildRequest): Promise<RetrievalRebuildResponse> {
    const body: RetrievalRebuildRequest = { workspace: request.workspace };
    if (request.cancel_if_running !== undefined) body.cancel_if_running = request.cancel_if_running;
    const response = await this.client.post<RetrievalRebuildResponse>(
      '/api/retrieval/index/rebuild',
      body
    );
    return response.data;
  }

  /**
   * Request cancellation of an in-flight rebuild. `cancelled` is `false` when
   * nothing was running.
   *
   * `POST /api/retrieval/index/rebuild/cancel`
   */
  async cancel(workspace: string): Promise<RetrievalCancelResponse> {
    const response = await this.client.post<RetrievalCancelResponse>(
      '/api/retrieval/index/rebuild/cancel',
      { workspace }
    );
    return response.data;
  }

  /**
   * Run a fused query against a workspace index.
   *
   * `POST /api/retrieval/search`
   */
  async search(request: RetrievalSearchRequest): Promise<RetrievalSearchResponse> {
    const response = await this.client.post<RetrievalSearchResponse>('/api/retrieval/search', {
      ...request,
    });
    return response.data;
  }

  /**
   * Run the same fused query using the conversation's own working directory.
   *
   * `POST /api/conversations/{conversation_id}/retrieval/search`
   */
  async searchInConversation(
    conversationId: string,
    options: RetrievalSearchOptions
  ): Promise<RetrievalSearchResponse> {
    const response = await this.client.post<RetrievalSearchResponse>(
      `/api/conversations/${encodeURIComponent(conversationId)}/retrieval/search`,
      { ...options }
    );
    return response.data;
  }

  /**
   * Look up the upstream (referencing) and downstream (referenced) impact of a
   * changed file. Answers 501 when the index implementation has no graph.
   *
   * `GET /api/retrieval/graph/impact?workspace=...&path=...`
   */
  async impact(query: RetrievalImpactQuery): Promise<RetrievalImpactResponse> {
    const response = await this.client.get<RetrievalImpactResponse>('/api/retrieval/graph/impact', {
      params: { workspace: query.workspace, path: query.path },
    });
    return response.data;
  }

  close(): void {
    this.client.close();
  }
}
