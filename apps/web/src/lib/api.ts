import axios, { AxiosInstance, AxiosError } from "axios";
import { useAuthStore, type AuthUser } from "@/store/auth-store";

const API_URL = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000/api/v1";

class ApiClient {
  private client: AxiosInstance;

  constructor() {
    this.client = axios.create({
      baseURL: API_URL,
      headers: {
        "Content-Type": "application/json",
      },
      timeout: 30000,
      // Access/refresh tokens live in httpOnly cookies the backend sets --
      // this is what actually attaches them to every request; there's no
      // Authorization-header injection here anymore because there's no
      // token in JS-reachable state to inject (see store/auth-store.ts).
      withCredentials: true,
    });

    this.client.interceptors.response.use(
      (response) => response,
      async (error: AxiosError) => {
        const originalRequest = error.config as any;
        const isAuthEndpoint =
          originalRequest?.url?.includes("/auth/login") ||
          originalRequest?.url?.includes("/auth/refresh");

        if (error.response?.status === 401 && !originalRequest?._retry && !isAuthEndpoint) {
          originalRequest._retry = true;
          try {
            await axios.post(`${API_URL}/auth/refresh`, {}, { withCredentials: true });
            return this.client(originalRequest);
          } catch {
            void useAuthStore.getState().logout();
            if (typeof window !== "undefined" && window.location.pathname !== "/login") {
              window.location.href = "/login";
            }
          }
        } else if (error.response?.status === 401 && isAuthEndpoint) {
          void useAuthStore.getState().logout();
          if (typeof window !== "undefined" && window.location.pathname !== "/login") {
            window.location.href = "/login";
          }
        }
        return Promise.reject(error);
      }
    );
  }

  async get<T>(url: string, params?: Record<string, unknown>) {
    const response = await this.client.get<T>(url, { params });
    return response.data;
  }

  async post<T>(url: string, data?: unknown, params?: Record<string, unknown>) {
    const response = await this.client.post<T>(url, data, { params });
    return response.data;
  }

  async patch<T>(url: string, data?: unknown) {
    const response = await this.client.patch<T>(url, data);
    return response.data;
  }

  async delete<T>(url: string) {
    const response = await this.client.delete<T>(url);
    return response.data;
  }
}

export const api = new ApiClient();

export interface PaginatedResponse<T> {
  items: T[];
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
}

export interface Case {
  id: string;
  case_number: string;
  title: string;
  crime_type: string;
  description: string;
  status: string;
  assigned_to?: string;
  metadata?: Record<string, unknown>;
  created_at: string;
  updated_at: string;
}

export interface Wallet {
  id: string;
  case_id: string;
  address: string;
  chain: string;
  label?: string;
  attribution_status: string;
  risk_score: number;
  entity_name?: string;
  entity_confidence?: string;
  first_seen_tx_hash?: string;
  metadata?: Record<string, unknown>;
  created_at: string;
  updated_at: string;
}

export interface InvestigationRun {
  id: string;
  case_id: string;
  wallet_id: string;
  status: string;
  started_at: string;
  completed_at?: string;
  error_message?: string;
  config?: Record<string, unknown>;
  result_summary?: Record<string, unknown>;
  created_at: string;
  updated_at: string;
}

export interface Report {
  id: string;
  case_id: string;
  investigation_run_id?: string;
  title: string;
  summary: string;
  findings: Record<string, unknown>;
  risk_assessment: Record<string, unknown>;
  graph_snapshot?: Record<string, unknown>;
  generated_by: string;
  format: string;
  file_path?: string;
  created_at: string;
  updated_at: string;
}

export interface DraftStatutoryNoticeRequest {
  wallet_address: string;
  entity_name?: string;
  case_id?: string;
  notice_type?:
    | "auto"
    | "section_106_bnss_seizure"
    | "section_106_bnss_debit_lien"
    | "section_94_bnss_targeted_lien"
    | "section_91_crpc";
  format?: "pdf" | "html" | "json";
}

export interface HealthResponse {
  status: string;
  version: string;
  timestamp: string;
  services: Record<string, string>;
}

export interface ChainInfo {
  chain_id: number;
  name: string;
  symbol: string;
  explorer: string;
  rpc_env: string;
}

export interface ValidateAddressResponse {
  valid: boolean;
  address?: string;
  original_address?: string;
  chain_id?: number;
  chain_name?: string;
  chain_symbol?: string;
  explorer_url?: string;
  detected_chain?: number;
  error?: string;
}

export interface WalletAnalyzeRequest {
  address: string;
  chain_id?: number;
  label?: string;
  trace_depth?: number;
  max_transactions?: number;
}

export interface WalletAnalyzeResponse {
  wallet: Wallet;
  investigation: InvestigationRun;
}

export interface TraceRequest {
  max_hops?: number;
  min_value_eth?: number;
}

export interface TraceResponse {
  root_address: string;
  wallets_traced: number;
  edges: Array<{
    from: string;
    to: string;
    value: string;
    /** Whole units of the transferred asset. */
    amount: number;
    asset?: string | null;
    /** Null for token transfers. */
    value_eth: number | null;
    tx_hash: string;
    block: number;
    timestamp: string;
    hop: number;
  }>;
  paths: Array<{
    path: string[];
    length: number;
    total_value_eth: number;
  }>;
  max_hops_reached: number;
}

export interface WalletTransactionsResponse {
  items: Array<{
    tx_hash: string;
    block_number: number;
    timestamp: string;
    from_address: string;
    to_address: string;
    value: string;
    value_usd?: number;
    token_address?: string;
    token_symbol?: string;
    method?: string;
    is_suspicious: boolean;
  }>;
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
}

export interface GraphNode {
  id: string;
  type: "wallet" | "entity" | "transaction";
  address?: string;
  chain?: string;
  label?: string;
  name?: string;
  entity_type?: string;
  confidence?: string;
  risk_score?: number;
  entity_name?: string;
  entity_confidence?: string;
  tx_hash?: string;
  /** As reported by the data source; the unit depends on the asset. */
  value?: string;
  /** Whole units of the asset, converted by the API. Absent when unknown. */
  amount?: number | null;
  value_usd?: number;
  token_symbol?: string;
}

// Raw shape of an edge as returned by GET/POST /graph/subgraph (see
// apps/api/src/graph/repository.py::get_subgraph). Relationship-specific
// fields (value, tx_hash, ...) are nested under `properties` rather than
// flattened, and there is no `path`/`dashed` field — those are UI-only
// concerns computed client-side (see CustomEdge in graph/page.tsx).
interface RawGraphEdge {
  from: string;
  to: string;
  type?: string;
  value?: string;
  tx_hash?: string;
  properties?: Record<string, unknown>;
}

export interface GraphEdge {
  from: string;
  to: string;
  type?: string;
  value?: string;
  tx_hash?: string;
  /** Copied from the transaction node at either end of the edge. */
  amount?: number | null;
  value_usd?: number;
  token_symbol?: string;
  /**
   * Not sent by the backend. Synthesized here from the relationship `type`
   * so CustomEdge can render inferred/attribution links (e.g. BELONGS_TO)
   * as dashed and actual fund-flow relationships (SENT/RECEIVED) as solid.
   */
  dashed?: boolean;
}

export interface SubgraphRequest {
  addresses: string[];
  chain: string;
  depth?: number;
}

export interface SubgraphResponse {
  nodes: GraphNode[];
  edges: GraphEdge[];
}

interface RawSubgraphResponse {
  nodes: GraphNode[];
  edges: RawGraphEdge[];
}

export interface PathToVASPRequest {
  wallet_id: string;
  max_hops?: number;
  min_confidence?: string;
}

export interface ClusterDetectionRequest {
  chain: string;
  min_cluster_size?: number;
}

export interface PatternDetectionRequest {
  chain: string;
  pattern_type: string;
  time_window_hours?: number;
}

export interface EntityLookupRequest {
  address: string;
  chain: string;
}

export const authApi = {
  listUsers: (params?: { page?: number; page_size?: number }) =>
    api.get<PaginatedResponse<AuthUser>>("/auth/users", params),
  createUser: (data: { email: string; password: string; full_name: string; role: string }) =>
    api.post<AuthUser>("/auth/users", data),
  updateUser: (userId: string, data: { is_active?: boolean; role?: string }) =>
    api.patch<AuthUser>(`/auth/users/${userId}`, data),
};

export const casesApi = {
  list: (params?: { page?: number; page_size?: number; status?: string; crime_type?: string; search?: string }) =>
    api.get<PaginatedResponse<Case>>("/cases", params),
  get: (id: string) => api.get<Case>(`/cases/${id}`),
  create: (data: Partial<Case>) => api.post<Case>("/cases", data),
  update: (id: string, data: Partial<Case>) => api.patch<Case>(`/cases/${id}`, data),
  delete: (id: string) => api.delete<void>(`/cases/${id}`),
};

export const walletsApi = {
  list: (params?: { case_id?: string; chain?: string; attribution_status?: string; page?: number; page_size?: number }) =>
    api.get<PaginatedResponse<Wallet>>("/wallets", params),
  get: (id: string) => api.get<Wallet>(`/wallets/${id}`),
  create: (data: Partial<Wallet> & { case_id: string }) => api.post<Wallet>("/wallets", data),
  update: (id: string, data: Partial<Wallet>) => api.patch<Wallet>(`/wallets/${id}`, data),
  delete: (id: string) => api.delete<void>(`/wallets/${id}`),
};

export const investigationsApi = {
  list: (params?: { case_id?: string; wallet_id?: string; status?: string; page?: number; page_size?: number }) =>
    api.get<PaginatedResponse<InvestigationRun>>("/investigations", params),
  get: (id: string) => api.get<InvestigationRun>(`/investigations/${id}`),
  create: (data: { case_id: string; wallet_id: string; config?: Record<string, unknown> }) =>
    api.post<InvestigationRun>("/investigations", data),
  update: (id: string, data: Partial<InvestigationRun>) => api.patch<InvestigationRun>(`/investigations/${id}`, data),
};

export const reportsApi = {
  list: (params?: { case_id?: string; page?: number; page_size?: number }) =>
    api.get<PaginatedResponse<Report>>("/reports", params),
  get: (id: string) => api.get<Report>(`/reports/${id}`),
  create: (data: Partial<Report> & { case_id: string }) =>
    api.post<Report>("/reports", data),
  draftStatutoryNotice: (data: DraftStatutoryNoticeRequest) =>
    api.post<Report>("/reports/draft-statutory-notice", data),
  getDownloadUrl: (reportId: string) =>
    `${process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000/api/v1"}/reports/${reportId}/download`,
};

export const healthApi = {
  check: () => api.get<HealthResponse>("/health"),
  ready: () => api.get<{ status: string }>("/health/ready"),
  live: () => api.get<{ status: string }>("/health/live"),
};

export const analysisApi = {
  validateAddress: (address: string, chain_id?: number) =>
    api.get<ValidateAddressResponse>("/analysis/wallets/validate", { address, chain_id }),
  listChains: () => api.get<{ chains: ChainInfo[] }>("/analysis/chains"),
  analyzeWallet: (caseId: string, data: WalletAnalyzeRequest) =>
    api.post<WalletAnalyzeResponse>(`/analysis/cases/${caseId}/wallets/analyze`, data),
  traceFundFlow: (walletId: string, data: TraceRequest) =>
    api.post<TraceResponse>(`/analysis/wallets/${walletId}/trace`, data),
  getWalletTransactions: (walletId: string, params?: { page?: number; page_size?: number }) =>
    api.get<WalletTransactionsResponse>(`/analysis/wallets/${walletId}/transactions`, params),
};

export const graphApi = {
  syncWallet: (walletId: string) =>
    api.post<{ status: string; wallet_id: string; task_id: string }>("/graph/wallets/sync", { wallet_id: walletId }),
  getSubgraph: async (data: SubgraphRequest): Promise<SubgraphResponse> => {
    const raw = await api.post<RawSubgraphResponse>("/graph/subgraph", data);
    // The amount lives on the transaction node, not on the relationship.
    const transactions = new Map(
      raw.nodes.filter((n) => n.type === "transaction").map((n) => [n.id, n])
    );
    return {
      nodes: raw.nodes,
      edges: raw.edges.map((e) => {
        const props = e.properties ?? {};
        const tx = transactions.get(e.from) ?? transactions.get(e.to);
        return {
          from: e.from,
          to: e.to,
          type: e.type,
          value: e.value ?? (props.value as string | undefined),
          tx_hash: e.tx_hash ?? (props.tx_hash as string | undefined) ?? tx?.tx_hash,
          amount: tx?.amount,
          value_usd: tx?.value_usd,
          token_symbol: tx?.token_symbol,
          // SENT/RECEIVED are real on-chain fund movements; anything else
          // (e.g. BELONGS_TO, an entity attribution link) is inferred, so
          // render it dashed to visually distinguish it in the graph.
          dashed: !!e.type && e.type !== "SENT" && e.type !== "RECEIVED",
        };
      }),
    };
  },
  findPathsToVASP: (walletId: string, data: PathToVASPRequest) =>
    api.post(`/graph/wallets/${walletId}/paths-to-vasp`, data),
  checkMixer: (walletId: string, max_hops?: number) =>
    api.post(`/graph/wallets/${walletId}/mixer-check`, null, { max_hops }),
  detectPatterns: (data: PatternDetectionRequest) =>
    api.post("/graph/patterns/detect", data),
  detectClusters: (data: ClusterDetectionRequest) =>
    api.post("/graph/clusters/detect", data),
  getWalletStats: (walletId: string) =>
    api.get(`/graph/wallets/${walletId}/stats`),
  getWalletCentrality: (walletId: string, algorithm?: string) =>
    api.get(`/graph/wallets/${walletId}/centrality`, { algorithm }),
  getTemporalFlow: (walletId: string, start_date: string, end_date: string, bucket?: string) =>
    api.get(`/graph/wallets/${walletId}/temporal-flow`, { start_date, end_date, bucket }),
  lookupEntity: (data: EntityLookupRequest) =>
    api.post("/graph/entities/lookup", data),
  enrichWallet: (walletId: string) =>
    api.post(`/graph/entities/enrich`, { wallet_id: walletId }),
  syncEntities: () =>
    api.post("/graph/entities/sync"),
  health: () =>
    api.get("/graph/health"),
};

export interface RiskFactor {
  type: string;
  severity: string;
  score: number;
  weight: number;
  weighted_score: number;
  description: string;
  evidence: Record<string, any>;
  confidence: string;
}

export interface RiskAssessment {
  overall_score: number;
  risk_level: string;
  factors: RiskFactor[];
  summary: string;
  methodology: string;
  assessed_at: string;
}

export interface Attribution {
  entity_name: string;
  entity_type: string;
  address: string;
  chain: string;
  attribution_type: string;
  confidence: string;
  confidence_score: number;
  distance_hops: number;
  total_value_eth: number;
  evidence: Array<{
    source: string;
    evidence_type: string;
    description: string;
    confidence: string;
    data: Record<string, any>;
  }>;
  path: any;
}

export interface AttributionResponse {
  attributed: boolean;
  nearest_vasp: Attribution | null;
  all_attributions: Attribution[];
  summary: {
    exchanges_found: number;
    mixers_found: number;
    bridges_found: number;
    highest_confidence: number;
    average_hops: number;
  };
}

export interface CaseRiskSummary {
  case_id: string;
  case_number: string;
  total_wallets: number;
  chains: string[];
  risk_distribution: Record<string, number>;
  attribution: Record<string, number>;
  average_risk_score: number;
  top_risk_wallets: Array<{
    address: string;
    risk_score: number;
    label: string;
  }>;
}

export const riskApi = {
  assessWallet: (walletId: string) =>
    api.get<RiskAssessment>(`/risk/wallets/${walletId}/assess`),
  getAttribution: (walletId: string, max_hops?: number) =>
    api.get<AttributionResponse>(`/risk/wallets/${walletId}/attribution`, { max_hops }),
  attributeWallet: (walletId: string, max_hops?: number) =>
    api.post<Attribution[]>(`/risk/wallets/${walletId}/attribute`, null, { max_hops }),
  generateReport: (data: {
    case_id: string;
    investigation_run_id?: string;
    title?: string;
    template?: string;
    format?: string;
  }) =>
    api.post<{ report_id: string; title: string; format: string; file_size: number; generated_at: string }>("/risk/reports/generate", data),
  downloadReport: (reportId: string) =>
    api.get(`/risk/reports/${reportId}/download`, { responseType: "blob" }),
  getCaseRiskSummary: (caseId: string) =>
    api.get<CaseRiskSummary>(`/risk/cases/${caseId}/risk-summary`),
  syncCaseRisk: (caseId: string) =>
    api.post<{
      status: string;
      case_id: string;
      synced_count: number;
      wallets: Array<{ address: string; label: string; risk_score: number; risk_level: string }>;
      risk_summary: CaseRiskSummary;
    }>(`/risk/cases/${caseId}/sync-risk`, {}),
  syncAllRisk: () =>
    api.post<{
      status: string;
      distinct_wallets_synced: number;
      total_wallet_rows: number;
    }>("/risk/sync-all", {}),
};

export interface Capability {
  name: string;
  description: string;
  example_queries: string[];
}

export interface Evidence {
  source: string;
  evidence_type: string;
  description: string;
  confidence: string;
  data: Record<string, any>;
  timestamp: string;
}

export interface AIQueryResponse {
  answer: string;
  query_type: string;
  confidence: string;
  evidence: Evidence[];
  follow_up_questions: string[];
  metadata: Record<string, any>;
}

export interface ChatMessage {
  role: "user" | "assistant" | "system";
  content: string;
  timestamp: string;
  metadata?: Record<string, any>;
}

export interface ChatSession {
  session_id: string;
  case_id?: string;
  messages: ChatMessage[];
}

export interface ChatRequest {
  message: string;
  session_id?: string;
  case_id?: string;
  wallet_id?: string;
}

export interface ChatResponse {
  session_id: string;
  message: ChatMessage;
  suggested_actions: string[];
}

export interface CapabilitiesResponse {
  /** "live" | "demo" | "disabled" */
  mode: string;
  /** Provider actually in use, e.g. "openrouter" or "anthropic". */
  provider: string;
  /** Model the provider talks to; null outside live mode. */
  model: string | null;
  /**
   * True when the deployment is configured as live but its provider calls are
   * failing, so answers are coming from templates. Without this the UI cannot
   * tell a working assistant from one whose model id has been retired.
   */
  degraded: boolean;
  degraded_reason: string | null;
  description: string;
  capabilities: Capability[];
  confidence_levels: Array<{ level: string; description: string }>;
}

export const aiApi = {
  query: (data: { query: string; case_id?: string; wallet_id?: string }) =>
    api.post<AIQueryResponse>("/ai/query", data),
  chat: (data: ChatRequest) =>
    api.post<ChatResponse>("/ai/chat", data),
  getChatHistory: (sessionId: string) =>
    api.get<ChatSession>(`/ai/chat/history/${sessionId}`),
  deleteChatHistory: (sessionId: string) =>
    api.delete(`/ai/chat/history/${sessionId}`),
  getCapabilities: () =>
    api.get<CapabilitiesResponse>("/ai/capabilities"),
  generateNarrative: (caseId: string, walletIds?: string[]) =>
    api.post<{ case_id: string; narrative: string; generated_at: string }>(`/ai/generate-narrative`, { case_id: caseId, wallet_ids: walletIds }),
};
// ---------------------------------------------------------------------------
// Forensics workbench (/forensics/*)
//
// These drive the backend forensic engines: taint propagation, entity
// clustering, laundering-motif detection, flow/min-cut, cross-chain bridge
// matching, fiat<->crypto P2P correlation and the Section 63 BSA evidence
// certificate. Every route is scoped to a case id.
// ---------------------------------------------------------------------------

export type TaintModel = "haircut" | "fifo";

export type MotifKind = "fan_out_fan_in" | "peel_chain" | "cycle";

export interface TaintResult {
  address: string;
  taint_ratio: number;
  taint_percent: number;
  tainted_value_usd: number;
  received_value_usd: number;
  hops: number;
  model: string;
  unobserved_usd: number;
}

export interface ForensicMotifSummary {
  motif: string;
  value_usd: number;
  addresses: string[];
  confidence: number;
}

export interface ForensicSummary {
  case_id: string;
  transfer_count: number;
  address_count: number;
  total_value_usd: number;
  chains: string[];
  cluster_count: number;
  largest_cluster: number;
  motif_counts: Record<string, number>;
  top_motifs: ForensicMotifSummary[];
  taint: {
    sources: Record<string, number>;
    tainted_address_count: number;
    total_tainted_usd: number;
    top_destinations: TaintResult[];
  };
}

export interface TaintRequest {
  model: TaintModel;
  max_hops: number;
  /** Omit (or null) to let the backend derive sources from the case's suspect wallets. */
  sources?: Record<string, number> | null;
  top_n: number;
  min_taint_usd: number;
  /** Theft transactions whose whole value is the victim's money. */
  source_transactions?: string[];
  /** ISO-8601 time each seeded wallet received the stolen funds. */
  source_times?: Record<string, string>;
  /** When funds the data cannot explain are assumed to have arrived. */
  unobserved?: "late" | "opening";
  opening_balances?: Record<string, number>;
  include_range?: boolean;
}

export interface TaintRange {
  address: string;
  low_usd: number;
  high_usd: number;
  unobserved_usd: number;
}

export interface TaintResponse {
  case_id: string;
  model: string;
  sources: Record<string, number>;
  transfer_count: number;
  tainted_address_count: number;
  total_tainted_usd: number;
  results: TaintResult[];
  source_transactions: string[];
  unobserved: "late" | "opening";
  ranges?: TaintRange[];
}

export interface ClusterRequest {
  cospend: boolean;
  gas_funding: boolean;
  window_seconds: number;
  min_cluster_size: number;
  require_corroboration?: boolean;
}

export interface EntityCluster {
  cluster_id: string;
  root: string;
  members: string[];
  member_count: number;
  heuristics: string[];
  total_value_usd: number;
}

export interface ClusterResponse {
  case_id: string;
  transfer_count: number;
  address_count: number;
  cluster_count: number;
  clustered_address_count: number;
  clusters: EntityCluster[];
}

export interface MotifRequest {
  window_seconds: number;
  min_mules: number;
  max_cycle_length: number;
  adaptive?: boolean;
  max_window_seconds?: number;
  peel_window_seconds?: number;
  cycle_window_seconds?: number;
}

export interface MotifMatch {
  motif: MotifKind;
  addresses: string[];
  tx_hashes: string[];
  value_usd: number;
  confidence: number;
  window_seconds: number;
  detail: Record<string, unknown>;
}

export interface MotifResponse {
  case_id: string;
  transfer_count: number;
  match_count: number;
  counts_by_motif: Record<string, number>;
  matches: MotifMatch[];
}

export interface FlowRequest {
  source: string;
  target: string;
  max_hops: number;
  /** Amount to follow, normally the sum reported stolen. */
  amount_usd?: number;
  max_hop_gap_seconds?: number;
}

export interface FlowPath {
  nodes: string[];
  total_value_usd: number;
  hops: number;
}

export interface WeightedFlowPath extends FlowPath {
  edges: Record<string, unknown>[];
  weight: number;
  traced_value_usd: number;
  anchor_value_usd: number;
}

export interface FlowResponse {
  case_id: string;
  source: string;
  target: string;
  transfer_count: number;
  path: WeightedFlowPath | null;
  max_flow_usd: number;
  bottleneck_usd: number;
  /** Each entry is a [from, to] pair — the edges to freeze. */
  min_cut_edges: string[][];
  flow_paths: FlowPath[];
}

export interface BridgeMatchRequest {
  window_seconds: number;
  value_tolerance_pct: number;
  bridge_addresses?: string[] | null;
  /** Bridge-issued identifiers keyed by transaction hash. */
  references?: Record<string, { protocol: string; reference: string }>;
  /** Defaults to true: an identified deposit is never paired by guesswork. */
  strict_identifiers?: boolean;
}

export interface BridgeMatch {
  source_chain: string;
  source_tx: string;
  source_address: string;
  destination_chain: string;
  destination_tx: string;
  destination_address: string;
  value_usd: number;
  value_delta_pct: number;
  elapsed_seconds: number;
  confidence: number;
  bridge_address: string | null;
  method: "identifier" | "same_address_time_value" | "time_value";
  bridge_protocol: string | null;
  bridge_reference: string | null;
}

export interface BridgeMatchResponse {
  case_id: string;
  transfer_count: number;
  chains: string[];
  match_count: number;
  matches: BridgeMatch[];
}

export interface FiatPayment {
  reference_id: string;
  payer_account: string;
  payee_account: string;
  amount_inr: number;
  /** ISO-8601 timestamp. */
  timestamp: string;
  rail: string;
}

export interface P2PCorrelationRequest {
  payments: FiatPayment[];
  window_seconds: number;
  usd_inr_rate: number;
  amount_tolerance_pct: number;
}

export interface P2PMatch {
  payment_reference: string;
  payer_account: string;
  payee_account: string;
  chain_tx: string;
  crypto_address: string;
  amount_inr: number;
  value_usd: number;
  implied_rate: number;
  elapsed_seconds: number;
  confidence: number;
}

export interface P2PCorrelationResponse {
  case_id: string;
  payment_count: number;
  release_count: number;
  match_count: number;
  matches: P2PMatch[];
}

export interface WalletRoleResponse {
  case_id: string;
  address: string;
  role: string;
  confidence: number;
  signals: string[];
}

export interface EvidenceCertificateRequest {
  investigating_officer: string;
  designation?: string;
  place?: string;
}

export interface EvidenceCertificate {
  case_id: string;
  case_number: string;
  certificate_id: string;
  generated_at: string;
  record_count: number;
  merkle_root: string;
  chain_tip: string;
  record_hashes: string[];
  hash_chain: string[];
  system_metadata: Record<string, unknown>;
  declaration: string;
  self_verified: boolean;
  verification_errors: string[];
}

export const forensicsApi = {
  getSummary: (caseId: string) =>
    api.get<ForensicSummary>(`/forensics/cases/${caseId}/summary`),
  runTaint: (caseId: string, data: TaintRequest) =>
    api.post<TaintResponse>(`/forensics/cases/${caseId}/taint`, data),
  runClusters: (caseId: string, data: ClusterRequest) =>
    api.post<ClusterResponse>(`/forensics/cases/${caseId}/clusters`, data),
  runMotifs: (caseId: string, data: MotifRequest) =>
    api.post<MotifResponse>(`/forensics/cases/${caseId}/motifs`, data),
  runFlow: (caseId: string, data: FlowRequest) =>
    api.post<FlowResponse>(`/forensics/cases/${caseId}/flow`, data),
  matchBridges: (caseId: string, data: BridgeMatchRequest) =>
    api.post<BridgeMatchResponse>(`/forensics/cases/${caseId}/bridge-matches`, data),
  correlateP2P: (caseId: string, data: P2PCorrelationRequest) =>
    api.post<P2PCorrelationResponse>(`/forensics/cases/${caseId}/p2p-correlation`, data),
  getWalletRole: (caseId: string, address: string) =>
    api.get<WalletRoleResponse>(`/forensics/cases/${caseId}/wallet-role`, { address }),
  generateEvidenceCertificate: (caseId: string, data: EvidenceCertificateRequest) =>
    api.post<EvidenceCertificate>(`/forensics/cases/${caseId}/evidence-certificate`, data),
  /**
   * Mirrors reportsApi.getDownloadUrl, but the PDF route is a POST (it takes
   * the officer/designation/place body), so a bare href can't fetch it --
   * use downloadEvidenceCertificatePdf below for the actual download.
   */
  getEvidenceCertificatePdfUrl: (caseId: string) =>
    `${API_URL}/forensics/cases/${caseId}/evidence-certificate.pdf`,
  downloadEvidenceCertificatePdf: async (
    caseId: string,
    data: EvidenceCertificateRequest
  ): Promise<Blob> => {
    const response = await fetch(forensicsApi.getEvidenceCertificatePdfUrl(caseId), {
      method: "POST",
      // Same httpOnly-cookie auth the axios client uses.
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(data),
    });
    if (!response.ok) {
      throw new Error(`Certificate PDF download failed (HTTP ${response.status})`);
    }
    return response.blob();
  },
};
