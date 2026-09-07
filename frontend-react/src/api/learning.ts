import type { RagEvidence, Result } from './types';
import { getStoredAuthToken } from './auth';

export type LearningSourceChannel = 'SUBTITLE' | 'OCR' | 'SEGMENT_SUMMARY' | 'MIXED' | 'TEXT';
export type LearningImportance = 'NORMAL' | 'IMPORTANT';
export type LearningOrganizationStatus = 'ACTIVE' | 'IGNORED';
export type LearningReviewStatus = 'NOT_SELECTED' | 'ADDED';

export interface LearningKnowledgePoint {
  id: number;
  materialId: number;
  title: string;
  summaryText: string;
  rawText: string;
  correctedText?: string | null;
  startTime?: string | null;
  endTime?: string | null;
  evidenceIds: string[];
  evidenceRefs: RagEvidence[];
  sourceChannel: LearningSourceChannel;
  importance: LearningImportance;
  organizationStatus: LearningOrganizationStatus;
  reviewStatus: LearningReviewStatus;
  userNote?: string | null;
  indexRequestVersion: number;
  updatedAt?: string | null;
}

export interface LearningWorkspace {
  materialId: number;
  title: string;
  documentType: string;
  materialStatus: string;
  documentSummary?: string | null;
  indexRequestVersion: number;
  indexedChunkCount: number;
  sourceEvidenceCount: number;
  evidenceComplete: boolean;
  completenessMessage?: string | null;
  playbackUrl?: string | null;
  points: LearningKnowledgePoint[];
}

export interface LearningPointUpdate {
  summaryText?: string;
  correctedText?: string | null;
  importance?: LearningImportance;
  organizationStatus?: LearningOrganizationStatus;
  userNote?: string | null;
}

export interface LearningReviewDraft {
  pointId: number;
  question: string;
  answer: string;
  hint?: string | null;
  evidenceRefs: RagEvidence[];
}

export interface LearningReviewPreview {
  materialId: number;
  sourceVersion: number;
  cards: LearningReviewDraft[];
}

export interface LearningReviewConfirmResult {
  materialId: number;
  requestedCount: number;
  addedCount: number;
  existingCount: number;
  skippedCount: number;
  cardIds: number[];
  pointIds: number[];
}

const jsonHeaders = { 'Content-Type': 'application/json' };

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const token = getStoredAuthToken();
  const headers = new Headers(init?.headers);
  if (token) headers.set('Authorization', `Bearer ${token}`);
  const response = await fetch(url, { ...init, headers });
  if (!response.ok) throw new Error(`HTTP 请求失败：${response.status}`);
  const envelope = (await response.json()) as Result<T>;
  if (envelope.code !== 1) throw new Error(envelope.msg || '学习模块请求失败');
  return envelope.data;
}

export function fetchLearningWorkspace(materialId: number): Promise<LearningWorkspace> {
  return request<LearningWorkspace>(`/api/learning/materials/${materialId}`);
}

export function updateLearningPoint(pointId: number, payload: LearningPointUpdate): Promise<LearningKnowledgePoint> {
  return request<LearningKnowledgePoint>(`/api/learning/points/${pointId}`, {
    method: 'PATCH',
    headers: jsonHeaders,
    body: JSON.stringify(payload)
  });
}

export function previewLearningReview(materialId: number, pointIds: number[]): Promise<LearningReviewPreview> {
  return request<LearningReviewPreview>(`/api/learning/materials/${materialId}/review-preview`, {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify({ pointIds })
  });
}

export function confirmLearningReview(payload: {
  materialId: number;
  sourceVersion: number;
  cards: LearningReviewDraft[];
}): Promise<LearningReviewConfirmResult> {
  return request<LearningReviewConfirmResult>('/api/learning/review-confirm', {
    method: 'POST',
    headers: jsonHeaders,
    body: JSON.stringify(payload)
  });
}
