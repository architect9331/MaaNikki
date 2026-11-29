import { invoke } from '@tauri-apps/api/core';
import { isTauri } from '@/utils/paths';
import { apiGet, apiPut } from '@/utils/backendApi';
import type { MaterialsState, ScoringPayload, ScoringSettings } from './types';
import { applyHotItemSources } from './wardrobeBrowserData';

export async function loadScoring(): Promise<ScoringPayload> {
  const payload = isTauri()
    ? await invoke<ScoringPayload>('get_wardrobe_scoring')
    : await apiGet<ScoringPayload>('/wardrobe-scoring');
  applyHotItemSources(payload.item_sources);
  return payload;
}
export async function saveScoring(accountKey: string, settings: ScoringSettings) {
  if (isTauri()) await invoke('save_wardrobe_scoring', { accountKey, settings });
  else await apiPut('/wardrobe-scoring', { account_key: accountKey, settings });
}
export async function saveMaterialPlan(accountKey: string, materials: MaterialsState) {
  if (isTauri()) await invoke('save_material_plan', { accountKey, materials });
}

export interface PendingRenewalCandidate {
  group: string;
  name: string;
  quality: number;
  major?: number | null;
  score?: number;
}

export interface PendingRenewalReviewItem {
  id: string;
  part: string;
  part_name: string;
  ocr_name: string;
  level: number;
  renewed: boolean;
  style?: number | null;
  image?: string | null;
  candidates: PendingRenewalCandidate[];
}

export interface PendingRenewalReviewsResponse {
  account_key: string;
  uid: string;
  pending_review: PendingRenewalReviewItem[];
}

export async function getPendingRenewalReviews(): Promise<PendingRenewalReviewsResponse> {
  if (!isTauri()) throw new Error('请在桌面客户端确认未匹配服装。');
  return invoke<PendingRenewalReviewsResponse>('get_pending_renewal_reviews');
}

export async function resolvePendingRenewalReview(params: {
  accountKey: string;
  reviewId: string;
  action: 'confirm' | 'dismiss';
  groupId?: string;
  saveAlias?: boolean;
}): Promise<{ pending_review: PendingRenewalReviewItem[]; confirmed_name?: string | null }> {
  if (!isTauri()) throw new Error('请在桌面客户端确认未匹配服装。');
  return invoke('resolve_pending_renewal_review', {
    accountKey: params.accountKey,
    reviewId: params.reviewId,
    action: params.action,
    groupId: params.groupId ?? null,
    saveAlias: params.saveAlias ?? true,
  });
}
