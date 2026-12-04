/**
 * React Query hooks for dashboard telemetry stats.
 */

import { useQuery } from '@tanstack/react-query'
import apiClient from '@/lib/api-client'

export interface StatsResponse {
  total_embeddings: number
  intents: Record<string, number>
  total_intents: number
  unique_apis: number
  model: string
  embedding?: {
    provider_label: string
    model_id: string
    dimension: number
    is_default: boolean
    label: string
  }
  index_name: string
  total_runs: number
  success_rate: number
  avg_response_time: number
}

export const queryKeys = {
  stats: ['query', 'stats'] as const,
}

/** Fetch vector database and routing statistics for the dashboard. */
export function useQueryStats() {
  return useQuery({
    queryKey: queryKeys.stats,
    queryFn: async () => (await apiClient.get<StatsResponse>('/api/v1/stats')).data,
    staleTime: 5000,
    refetchInterval: 10000,
  })
}
