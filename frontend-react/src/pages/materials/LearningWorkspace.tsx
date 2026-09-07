import {
  ArrowLeft,
  ArrowUpRight,
  BookMarked,
  Check,
  FileText,
  Filter,
  Loader2,
  MessageSquareText,
  Pencil,
  Save,
  Search,
  Star,
  X
} from 'lucide-react';
import { useEffect, useMemo, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import {
  confirmLearningReview,
  fetchLearningWorkspace,
  previewLearningReview,
  updateLearningPoint,
  type LearningKnowledgePoint,
  type LearningPointUpdate,
  type LearningReviewDraft,
  type LearningReviewPreview,
  type LearningWorkspace as LearningWorkspaceData
} from '../../api/learning';
import { REVIEW_CONTENT_UPDATED_EVENT, REVIEW_OVERVIEW_UPDATED_EVENT } from '../../api/reviews';
import { buildEvidenceOpenHref } from '../../utils/evidenceLinks';

type PointFilter = 'ALL' | 'IMPORTANT' | 'ACTIVE' | 'IGNORED' | 'NOT_SELECTED' | 'ADDED';

export function LearningWorkspace() {
  const materialId = Number(useParams().id);
  const [workspace, setWorkspace] = useState<LearningWorkspaceData | null>(null);
  const [selected, setSelected] = useState<number[]>([]);
  const [query, setQuery] = useState('');
  const [filter, setFilter] = useState<PointFilter>('ACTIVE');
  const [loading, setLoading] = useState(true);
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const [preview, setPreview] = useState<LearningReviewPreview | null>(null);
  const [previewCards, setPreviewCards] = useState<LearningReviewDraft[]>([]);
  const [confirming, setConfirming] = useState(false);

  async function load() {
    if (!Number.isFinite(materialId) || materialId <= 0) {
      setError('资料地址无效');
      setLoading(false);
      return;
    }
    setLoading(true);
    setError('');
    try {
      setWorkspace(await fetchLearningWorkspace(materialId));
    } catch (loadError) {
      setError(loadError instanceof Error ? loadError.message : '学习资料加载失败');
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    void load();
  }, [materialId]);

  const visiblePoints = useMemo(() => {
    const normalized = query.trim().toLowerCase();
    return (workspace?.points || []).filter((point) => {
      if (filter === 'IMPORTANT' && point.importance !== 'IMPORTANT') return false;
      if (filter === 'ACTIVE' && point.organizationStatus !== 'ACTIVE') return false;
      if (filter === 'IGNORED' && point.organizationStatus !== 'IGNORED') return false;
      if (filter === 'NOT_SELECTED' && point.reviewStatus !== 'NOT_SELECTED') return false;
      if (filter === 'ADDED' && point.reviewStatus !== 'ADDED') return false;
      if (!normalized) return true;
      return [point.title, point.summaryText, point.rawText, point.correctedText, point.userNote]
        .some((value) => String(value || '').toLowerCase().includes(normalized));
    });
  }, [workspace, query, filter]);

  function replacePoint(updated: LearningKnowledgePoint) {
    setWorkspace((current) => current ? {
      ...current,
      points: current.points.map((point) => point.id === updated.id ? updated : point)
    } : current);
  }

  async function patchPoint(point: LearningKnowledgePoint, patch: LearningPointUpdate, success: string) {
    setError('');
    try {
      replacePoint(await updateLearningPoint(point.id, patch));
      setMessage(success);
      if (patch.organizationStatus === 'IGNORED') {
        setSelected((current) => current.filter((id) => id !== point.id));
      }
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : '保存失败');
    }
  }

  function toggleSelection(point: LearningKnowledgePoint) {
    if (point.organizationStatus === 'IGNORED') return;
    setSelected((current) => current.includes(point.id)
      ? current.filter((id) => id !== point.id)
      : [...current, point.id]);
  }

  function toggleVisible() {
    const selectable = visiblePoints.filter((point) => point.organizationStatus === 'ACTIVE').map((point) => point.id);
    const allSelected = selectable.length > 0 && selectable.every((id) => selected.includes(id));
    setSelected((current) => allSelected
      ? current.filter((id) => !selectable.includes(id))
      : Array.from(new Set([...current, ...selectable])));
  }

  async function openPreview() {
    if (!selected.length) return;
    setConfirming(true);
    setError('');
    try {
      const value = await previewLearningReview(materialId, selected);
      setPreview(value);
      setPreviewCards(value.cards);
    } catch (previewError) {
      setError(previewError instanceof Error ? previewError.message : '复习预览生成失败');
    } finally {
      setConfirming(false);
    }
  }

  async function confirmReview() {
    if (!preview) return;
    setConfirming(true);
    setError('');
    try {
      const result = await confirmLearningReview({
        materialId: preview.materialId,
        sourceVersion: preview.sourceVersion,
        cards: previewCards
      });
      const details = [
        result.addedCount ? `新增 ${result.addedCount} 张` : '',
        result.existingCount ? `已有 ${result.existingCount} 张` : '',
        result.skippedCount ? `未加入 ${result.skippedCount} 张，请修改重复问题后重试` : ''
      ].filter(Boolean);
      setMessage(details.length ? details.join('，') : '本次没有可加入的复习卡片');
      setPreview(null);
      setSelected([]);
      await load();
      window.dispatchEvent(new Event(REVIEW_CONTENT_UPDATED_EVENT));
      window.dispatchEvent(new Event(REVIEW_OVERVIEW_UPDATED_EVENT));
    } catch (confirmError) {
      setError(confirmError instanceof Error ? confirmError.message : '加入复习失败');
    } finally {
      setConfirming(false);
    }
  }

  return (
    <div className="page-stack learning-workspace-page">
      <section className="page-heading learning-workspace-heading">
        <div>
          <Link className="learning-back-link" to="/materials"><ArrowLeft size={16} />学习资料</Link>
          <h2>{workspace?.title || '知识整理'}</h2>
          <p>{workspace ? `${formatDocumentType(workspace.documentType)} · 内容版本 ${workspace.indexRequestVersion} · ${workspace.points.length} 个知识点` : '正在读取知识点'}</p>
        </div>
        <button className="primary-action" type="button" disabled={!selected.length || confirming} onClick={() => void openPreview()}>
          {confirming ? <Loader2 className="spin" size={17} /> : <BookMarked size={17} />}
          加入复习（{selected.length}）
        </button>
      </section>

      {message ? <div className="learning-alert success"><Check size={16} />{message}</div> : null}
      {error ? <div className="learning-alert danger"><X size={16} />{error}</div> : null}

      {workspace ? (
        <section className="learning-document-summary">
          <span>资料摘要</span>
          <p>{workspace.documentSummary || '当前资料未提供整体摘要，可从下方知识点开始整理。'}</p>
        </section>
      ) : null}
      {workspace && !workspace.evidenceComplete ? <div className="learning-alert danger"><X size={16} />{workspace.completenessMessage}</div> : null}

      <section className="learning-toolbar" aria-label="知识点筛选">
        <label className="learning-search"><Search size={16} /><input value={query} onChange={(event) => setQuery(event.target.value)} placeholder="搜索摘要、原文或笔记" /></label>
        <label className="learning-filter"><Filter size={16} /><select value={filter} onChange={(event) => setFilter(event.target.value as PointFilter)}>
          <option value="ACTIVE">有效知识点</option>
          <option value="ALL">全部知识点</option>
          <option value="IMPORTANT">仅重点</option>
          <option value="NOT_SELECTED">未加入复习</option>
          <option value="ADDED">已加入复习</option>
          <option value="IGNORED">已忽略</option>
        </select></label>
        <button className="outline-action" type="button" onClick={toggleVisible} disabled={!visiblePoints.length}><Check size={16} />全选当前结果</button>
      </section>

      {loading ? <div className="empty-state"><Loader2 className="spin" size={20} />正在整理知识点</div> : null}
      {!loading && workspace && !workspace.points.length ? <div className="empty-state">资料解析完成后，这里会按原文片段生成可追溯知识点。</div> : null}

      <div className="learning-point-list">
        {visiblePoints.map((point, index) => (
          <KnowledgePointRow
            key={point.id}
            point={point}
            index={index + 1}
            materialTitle={workspace?.title || ''}
            materialPlaybackUrl={workspace?.playbackUrl}
            selected={selected.includes(point.id)}
            onToggle={() => toggleSelection(point)}
            onPatch={(patch, success) => patchPoint(point, patch, success)}
          />
        ))}
      </div>

      {preview ? (
        <ReviewPreviewDialog
          cards={previewCards}
          confirming={confirming}
          onChange={setPreviewCards}
          onClose={() => setPreview(null)}
          onConfirm={() => void confirmReview()}
        />
      ) : null}
    </div>
  );
}

function KnowledgePointRow({
  point,
  index,
  materialTitle,
  materialPlaybackUrl,
  selected,
  onToggle,
  onPatch
}: {
  point: LearningKnowledgePoint;
  index: number;
  materialTitle: string;
  materialPlaybackUrl?: string | null;
  selected: boolean;
  onToggle: () => void;
  onPatch: (patch: LearningPointUpdate, message: string) => Promise<void>;
}) {
  const [editing, setEditing] = useState(false);
  const [saving, setSaving] = useState(false);
  const [draft, setDraft] = useState({
    summaryText: point.summaryText,
    correctedText: point.correctedText || '',
    userNote: point.userNote || ''
  });
  const sourceHref = materialPlaybackUrl
    ? buildUploadedVideoHref(point, materialTitle, materialPlaybackUrl)
    : point.evidenceRefs.map(buildEvidenceOpenHref).find(Boolean) || '';

  useEffect(() => {
    setDraft({ summaryText: point.summaryText, correctedText: point.correctedText || '', userNote: point.userNote || '' });
  }, [point]);

  async function saveEdits() {
    setSaving(true);
    try {
      await onPatch(draft, '知识点修改已保存');
      setEditing(false);
    } finally {
      setSaving(false);
    }
  }

  return (
    <article className={`learning-point ${point.organizationStatus === 'IGNORED' ? 'ignored' : ''}`}>
      <div className="learning-point-select">
        <input type="checkbox" aria-label={`选择知识点 ${index}`} checked={selected} disabled={point.organizationStatus === 'IGNORED'} onChange={onToggle} />
        <span>{String(index).padStart(2, '0')}</span>
      </div>
      <div className="learning-point-body">
        <div className="learning-point-head">
          <div>
            <h3>{point.title}</h3>
            <div className="learning-point-meta">
              <span>{channelLabel(point.sourceChannel)}</span>
              <span>{formatTimeRange(point.startTime, point.endTime) || '无时间标记'}</span>
              {point.reviewStatus === 'ADDED' ? <span className="added">已加入复习</span> : null}
            </div>
          </div>
          <div className="learning-point-actions">
            {sourceHref ? <a className="icon-button tiny" href={sourceHref} target="_blank" rel="noreferrer" title="打开原视频对应时间" aria-label="打开原视频对应时间"><ArrowUpRight size={15} /></a> : null}
            <button className={`icon-button tiny ${point.importance === 'IMPORTANT' ? 'active' : ''}`} type="button" title="标记重点" aria-label="标记重点" onClick={() => void onPatch({ importance: point.importance === 'IMPORTANT' ? 'NORMAL' : 'IMPORTANT' }, point.importance === 'IMPORTANT' ? '已取消重点' : '已标记重点')}><Star size={15} /></button>
            <button className="icon-button tiny" type="button" title="编辑整理内容" aria-label="编辑整理内容" onClick={() => setEditing((value) => !value)}><Pencil size={15} /></button>
            <button className="icon-button tiny" type="button" title={point.organizationStatus === 'IGNORED' ? '恢复知识点' : '忽略知识点'} aria-label={point.organizationStatus === 'IGNORED' ? '恢复知识点' : '忽略知识点'} onClick={() => void onPatch({ organizationStatus: point.organizationStatus === 'IGNORED' ? 'ACTIVE' : 'IGNORED' }, point.organizationStatus === 'IGNORED' ? '知识点已恢复' : '知识点已忽略')}><X size={15} /></button>
          </div>
        </div>

        <div className="learning-content-layer summary-layer"><strong>知识摘要</strong><p>{point.summaryText}</p></div>
        {point.correctedText ? <div className="learning-content-layer corrected-layer"><strong>纠正文字</strong><p>{point.correctedText}</p></div> : null}
        <details className="learning-raw-layer"><summary><FileText size={15} />原始文字（只读）</summary><p>{point.rawText}</p></details>
        {point.userNote ? <div className="learning-note"><MessageSquareText size={15} /><p>{point.userNote}</p></div> : null}

        {editing ? (
          <div className="learning-point-editor">
            <label>摘要文字<textarea value={draft.summaryText} onChange={(event) => setDraft((value) => ({ ...value, summaryText: event.target.value }))} /></label>
            <label>纠正文字<textarea value={draft.correctedText} onChange={(event) => setDraft((value) => ({ ...value, correctedText: event.target.value }))} placeholder="原文有误时在这里保留纠正版本" /></label>
            <label>个人笔记<textarea value={draft.userNote} onChange={(event) => setDraft((value) => ({ ...value, userNote: event.target.value }))} /></label>
            <div><button className="primary-action" type="button" disabled={saving || !draft.summaryText.trim()} onClick={() => void saveEdits()}>{saving ? <Loader2 className="spin" size={15} /> : <Save size={15} />}保存</button></div>
          </div>
        ) : null}
      </div>
    </article>
  );
}

function ReviewPreviewDialog({ cards, confirming, onChange, onClose, onConfirm }: {
  cards: LearningReviewDraft[];
  confirming: boolean;
  onChange: (cards: LearningReviewDraft[]) => void;
  onClose: () => void;
  onConfirm: () => void;
}) {
  function patchCard(index: number, patch: Partial<LearningReviewDraft>) {
    onChange(cards.map((card, cardIndex) => cardIndex === index ? { ...card, ...patch } : card));
  }
  const invalid = cards.some((card) => !card.question.trim() || !card.answer.trim());
  return (
    <div className="dialog-backdrop" role="presentation">
      <section className="learning-review-dialog" role="dialog" aria-modal="true" aria-labelledby="learning-review-title">
        <header><div><span>确认前预览</span><h3 id="learning-review-title">加入复习</h3><p>确认前不会创建卡片或改变到期数量。</p></div><button className="icon-button" type="button" onClick={onClose} aria-label="关闭"><X size={18} /></button></header>
        <div className="learning-review-drafts">
          {cards.map((card, index) => <div className="learning-review-draft" key={card.pointId}>
            <span>卡片 {index + 1}</span>
            <label>问题<input value={card.question} maxLength={500} onChange={(event) => patchCard(index, { question: event.target.value })} /></label>
            <label>答案<textarea value={card.answer} maxLength={5000} onChange={(event) => patchCard(index, { answer: event.target.value })} /></label>
            <label>提示<input value={card.hint || ''} maxLength={1000} onChange={(event) => patchCard(index, { hint: event.target.value })} /></label>
          </div>)}
        </div>
        <footer><button className="outline-action" type="button" onClick={onClose}>取消</button><button className="primary-action" type="button" disabled={confirming || invalid} onClick={onConfirm}>{confirming ? <Loader2 className="spin" size={16} /> : <BookMarked size={16} />}确认加入复习</button></footer>
      </section>
    </div>
  );
}

function formatTimeRange(start?: string | null, end?: string | null) {
  if (start && end) return `${start} - ${end}`;
  return start || end || '';
}

function buildUploadedVideoHref(
  point: LearningKnowledgePoint,
  materialTitle: string,
  playbackUrl: string
) {
  if (!point.startTime) return '';
  const params = new URLSearchParams({
    documentId: `material-${point.materialId}`,
    title: materialTitle,
    startTime: point.startTime,
    videoUrl: new URL(playbackUrl, window.location.origin).toString()
  });
  if (point.endTime) params.set('endTime', point.endTime);
  return `/videos?${params.toString()}`;
}

function channelLabel(channel: LearningKnowledgePoint['sourceChannel']) {
  if (channel === 'SUBTITLE') return '字幕';
  if (channel === 'OCR') return '画面文字';
  if (channel === 'SEGMENT_SUMMARY') return '片段摘要';
  if (channel === 'MIXED') return '字幕 + 画面文字';
  return '正文';
}

function formatDocumentType(value: string) {
  return value.toLowerCase() === 'mp4' ? '视频' : value.toUpperCase();
}
