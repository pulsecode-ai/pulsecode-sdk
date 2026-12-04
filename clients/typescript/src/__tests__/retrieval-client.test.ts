import { HttpClient, HttpError, isHttpError } from '../client/http-client';
import { AgentServerClient } from '../client/openhands-client';
import {
  RetrievalClient,
  isRetrievalEnsureAccepted,
} from '../client/retrieval-client';
import type {
  RetrievalIndexStatus,
  RetrievalResolveResponse,
  RetrievalSearchResponse,
} from '../client/retrieval-client';
import { ConversationManager } from '../conversation/conversation-manager';

const originalFetch = global.fetch;

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

const INDEX_STATUS: RetrievalIndexStatus = {
  workspace: '/workspace/project',
  project_root: '/workspace/project',
  mode: 'hybrid',
  state: 'ready',
  files_total: 120,
  files_indexed: 120,
  files_pending: 0,
  files_skipped: 3,
  size_bytes: 4096,
  schema_version: 1,
  algo_version: 2,
  embedding_model: null,
  channels: { lexical: 'ready', vector: 'disabled', graph: 'ready' },
  gitignore: 'honored',
  updated_at: '2026-12-01T10:00:00Z',
  last_error: null,
  head_changed: false,
  first_build: false,
  building_since: null,
};

const SEARCH_RESPONSE: RetrievalSearchResponse = {
  query: 'retrieval',
  mode: 'hybrid',
  took_ms: 12,
  results: [
    {
      chunk_id: 'chunk-1',
      path: 'src/retrieval/manager.py',
      start_line: 10,
      end_line: 24,
      snippet: 'class IndexManager',
      truncated: false,
      sources: ['lexical'],
      ranks: { lexical: 1 },
      score: 0.87,
      symbol: 'IndexManager',
      language: 'python',
    },
  ],
  degraded: null,
};

describe('RetrievalClient', () => {
  afterEach(() => {
    global.fetch = originalFetch;
    vi.restoreAllMocks();
  });

  it('status sends a workspace query to GET /api/retrieval/index/status', async () => {
    global.fetch = vi.fn().mockResolvedValue(jsonResponse(INDEX_STATUS)) as unknown as typeof fetch;

    const client = new RetrievalClient({ host: 'http://example.com', apiKey: 'secret' });
    const status = await client.status('/workspace/project');

    expect(status).toEqual(INDEX_STATUS);
    expect(status.state).toBe('ready');
    expect(global.fetch).toHaveBeenCalledWith(
      'http://example.com/api/retrieval/index/status?workspace=%2Fworkspace%2Fproject',
      expect.objectContaining({
        method: 'GET',
        headers: expect.objectContaining({ 'X-Session-API-Key': 'secret' }),
      })
    );
  });

  it('ensure posts workspace and the optional force flag', async () => {
    global.fetch = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse(INDEX_STATUS))
      .mockResolvedValueOnce(jsonResponse(INDEX_STATUS)) as unknown as typeof fetch;

    const client = new RetrievalClient({ host: 'http://example.com' });
    await client.ensure({ workspace: 'ws-1' });
    await client.ensure({ workspace: 'ws-1', force: true });

    const first = (global.fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    const second = (global.fetch as ReturnType<typeof vi.fn>).mock.calls[1];
    expect(first[0]).toBe('http://example.com/api/retrieval/index/ensure');
    expect(first[1]).toMatchObject({ method: 'POST' });
    expect(JSON.parse(first[1].body)).toEqual({ workspace: 'ws-1' });
    expect(JSON.parse(second[1].body)).toEqual({ workspace: 'ws-1', force: true });
  });

  it('ensure forwards background and returns the accepted branch', async () => {
    const accepted = { accepted: true, state: 'building' };
    global.fetch = vi.fn().mockResolvedValue(jsonResponse(accepted)) as unknown as typeof fetch;

    const client = new RetrievalClient({ host: 'http://example.com' });
    const result = await client.ensure({ workspace: 'ws-1', background: true });

    expect(isRetrievalEnsureAccepted(result)).toBe(true);
    expect(result).toEqual(accepted);
    const call = (global.fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(JSON.parse(call[1].body)).toEqual({ workspace: 'ws-1', background: true });
  });

  it('resolve queries the read-only resolve endpoint', async () => {
    const resolved: RetrievalResolveResponse = {
      project_root: '/workspace/project',
      mode: 'git',
      registered: ['/workspace/project'],
      exists: true,
      is_git: true,
    };
    global.fetch = vi.fn().mockResolvedValue(jsonResponse(resolved)) as unknown as typeof fetch;

    const client = new RetrievalClient({ host: 'http://example.com' });
    const result = await client.resolve('/workspace/project');

    expect(result).toEqual(resolved);
    expect(global.fetch).toHaveBeenCalledWith(
      'http://example.com/api/retrieval/index/resolve?workspace=%2Fworkspace%2Fproject',
      expect.objectContaining({ method: 'GET' })
    );
  });

  it('rebuild posts cancel_if_running to the rebuild endpoint', async () => {
    global.fetch = vi
      .fn()
      .mockResolvedValue(
        jsonResponse({ accepted: true, state: 'building' })
      ) as unknown as typeof fetch;

    const client = new RetrievalClient({ host: 'http://example.com' });
    const result = await client.rebuild({ workspace: 'ws-1', cancel_if_running: true });

    expect(result).toEqual({ accepted: true, state: 'building' });
    expect(global.fetch).toHaveBeenCalledWith(
      'http://example.com/api/retrieval/index/rebuild',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({ workspace: 'ws-1', cancel_if_running: true }),
      })
    );
  });

  it('cancel posts only the workspace', async () => {
    global.fetch = vi
      .fn()
      .mockResolvedValue(jsonResponse({ cancelled: false })) as unknown as typeof fetch;

    const client = new RetrievalClient({ host: 'http://example.com' });
    const result = await client.cancel('ws-1');

    expect(result.cancelled).toBe(false);
    expect(JSON.parse((global.fetch as ReturnType<typeof vi.fn>).mock.calls[0][1].body)).toEqual({
      workspace: 'ws-1',
    });
  });

  it('search forwards the query options to POST /api/retrieval/search', async () => {
    global.fetch = vi
      .fn()
      .mockResolvedValue(jsonResponse(SEARCH_RESPONSE)) as unknown as typeof fetch;

    const client = new RetrievalClient({ host: 'http://example.com' });
    const result = await client.search({
      workspace: 'ws-1',
      query: 'retrieval',
      mode: 'lexical',
      top_k: 5,
      path_filter: 'src/',
    });

    expect(result.results[0].path).toBe('src/retrieval/manager.py');
    expect(result.degraded).toBeNull();
    expect(JSON.parse((global.fetch as ReturnType<typeof vi.fn>).mock.calls[0][1].body)).toEqual({
      workspace: 'ws-1',
      query: 'retrieval',
      mode: 'lexical',
      top_k: 5,
      path_filter: 'src/',
    });
  });

  it('searchInConversation resolves the workspace server-side and encodes the id', async () => {
    global.fetch = vi
      .fn()
      .mockResolvedValue(jsonResponse(SEARCH_RESPONSE)) as unknown as typeof fetch;

    const client = new RetrievalClient({ host: 'http://example.com' });
    await client.searchInConversation('conv/with slash', { query: 'retrieval', top_k: 3 });

    expect(global.fetch).toHaveBeenCalledWith(
      'http://example.com/api/conversations/conv%2Fwith%20slash/retrieval/search',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({ query: 'retrieval', top_k: 3 }),
      })
    );
  });

  it('impact queries the graph endpoint with workspace and path', async () => {
    global.fetch = vi.fn().mockResolvedValue(
      jsonResponse({
        path: 'src/a.ts',
        upstream: [{ relpath: 'src/b.ts', edge_type: 'import', hops: 1, needs_check: false }],
        downstream: [],
      })
    ) as unknown as typeof fetch;

    const client = new RetrievalClient({ host: 'http://example.com' });
    const result = await client.impact({ workspace: 'ws-1', path: 'src/a.ts' });

    expect(result.upstream[0].relpath).toBe('src/b.ts');
    expect(global.fetch).toHaveBeenCalledWith(
      'http://example.com/api/retrieval/graph/impact?workspace=ws-1&path=src%2Fa.ts',
      expect.objectContaining({ method: 'GET' })
    );
  });

  it('surfaces the contract error code when the index is not ready', async () => {
    global.fetch = vi
      .fn()
      .mockResolvedValue(
        jsonResponse(
          { detail: { code: 'INDEX_NOT_READY', message: '索引尚未建立，请先调用 ensure' } },
          409
        )
      ) as unknown as typeof fetch;

    const client = new RetrievalClient({ host: 'http://example.com' });

    try {
      await client.search({ workspace: 'ws-1', query: 'retrieval' });
      throw new Error('expected the search to fail');
    } catch (error) {
      expect(isHttpError(error)).toBe(true);
      const httpError = error as HttpError;
      expect(httpError.status).toBe(409);
      expect(httpError.detail).toBe('索引尚未建立，请先调用 ensure');
      expect(httpError.response).toEqual({
        detail: { code: 'INDEX_NOT_READY', message: '索引尚未建立，请先调用 ensure' },
      });
    }
  });

  it('close releases the underlying transport', () => {
    const client = new RetrievalClient({ host: 'http://example.com' });
    const close = vi.spyOn(HttpClient.prototype, 'close');

    client.close();

    expect(close).toHaveBeenCalledTimes(1);
  });

  it('is exposed through the aggregate clients', () => {
    const agentServer = new AgentServerClient({ host: 'http://example.com/', apiKey: 'secret' });
    expect(agentServer.retrieval).toBeInstanceOf(RetrievalClient);
    expect(agentServer.retrieval.host).toBe('http://example.com');
    expect(agentServer.retrieval.apiKey).toBe('secret');

    const manager = new ConversationManager({ host: 'http://example.com', apiKey: 'secret' });
    expect(manager.retrieval).toBeInstanceOf(RetrievalClient);
    expect(manager.retrieval.host).toBe('http://example.com');
    manager.close();
  });
});
