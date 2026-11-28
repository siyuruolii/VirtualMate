import { useEffect, useRef, useState, type FormEvent } from "react";
import type {
  MemoryAddInput,
  MemoryCategory,
  MemoryConsolidationOutcome,
  MemoryMaintenanceState,
  MemoryStatus,
  MemoryUpdateInput,
  Role,
  RoleMemory,
} from "../api";
import "./memory.css";
import {
  MEMORY_CATEGORY_LABELS,
  MEMORY_CATEGORY_ORDER,
  MemoryItem,
  parseKeywordsInput,
} from "./MemoryItem";

export interface MemoryFilters {
  status: MemoryStatus;
  category: MemoryCategory | "all";
  query: string;
}

type AddExpiryMode = "none" | "date" | "ttl";

export function MemoryPanel({
  role,
  memories,
  maintenance,
  filters,
  busy,
  running,
  consolidatingRunId,
  consolidationOutcome,
  onFiltersChange,
  onAdd,
  onUpdate,
  onTogglePinned,
  onArchive,
  onRestore,
  onDelete,
  onStartConsolidation,
  onCancelConsolidation,
  onDismissConsolidationOutcome,
}: {
  role: Role;
  memories: RoleMemory[];
  maintenance: MemoryMaintenanceState | null;
  filters: MemoryFilters;
  busy: boolean;
  running: boolean;
  consolidatingRunId: string | null;
  consolidationOutcome: MemoryConsolidationOutcome | null;
  onFiltersChange: (next: MemoryFilters) => void;
  onAdd: (input: MemoryAddInput) => Promise<boolean>;
  onUpdate: (id: string, input: MemoryUpdateInput) => Promise<boolean>;
  onTogglePinned: (id: string, pinned: boolean) => Promise<boolean>;
  onArchive: (id: string) => Promise<boolean>;
  onRestore: (id: string) => Promise<boolean>;
  onDelete: (id: string) => Promise<boolean>;
  onStartConsolidation: () => Promise<void>;
  onCancelConsolidation: (runId: string) => Promise<void>;
  onDismissConsolidationOutcome: () => void;
}) {
  const [draft, setDraft] = useState("");
  const [category, setCategory] = useState<MemoryCategory>("preference");
  const [keywordsInput, setKeywordsInput] = useState("");
  const [pinned, setPinned] = useState(false);
  const [addExpiryMode, setAddExpiryMode] = useState<AddExpiryMode>("none");
  const [expiresAt, setExpiresAt] = useState("");
  const [ttlDays, setTtlDays] = useState("7");
  const [searchInput, setSearchInput] = useState(filters.query);
  const searchTimerRef = useRef<number | undefined>(undefined);

  useEffect(() => {
    setSearchInput(filters.query);
  }, [filters.query]);

  useEffect(() => {
    return () => {
      if (searchTimerRef.current !== undefined) {
        window.clearTimeout(searchTimerRef.current);
      }
    };
  }, []);

  const consolidating = Boolean(consolidatingRunId);
  const writeLocked = busy || running || consolidating;
  const invalidAddTtl =
    category === "note" &&
    addExpiryMode === "ttl" &&
    (!/^\d+$/.test(ttlDays.trim()) ||
      Number(ttlDays) < 1 ||
      Number(ttlDays) > 365);

  function updateSearch(nextQuery: string) {
    setSearchInput(nextQuery);
    if (searchTimerRef.current !== undefined) {
      window.clearTimeout(searchTimerRef.current);
    }
    searchTimerRef.current = window.setTimeout(() => {
      onFiltersChange({ ...filters, query: nextQuery });
    }, 150);
  }

  function submitSearch(event: FormEvent) {
    event.preventDefault();
    if (searchTimerRef.current !== undefined) {
      window.clearTimeout(searchTimerRef.current);
    }
    onFiltersChange({ ...filters, query: searchInput });
  }

  async function add(event: FormEvent) {
    event.preventDefault();
    if (!draft.trim() || writeLocked || invalidAddTtl) return;
    const input: MemoryAddInput = {
      text: draft,
      category,
      keywords: parseKeywordsInput(keywordsInput),
      pinned,
    };
    if (category === "note") {
      if (addExpiryMode === "date" && expiresAt.trim()) {
        input.expires_at = expiresAt.trim();
      } else if (addExpiryMode === "ttl") {
        input.ttl_days = Number.parseInt(ttlDays, 10);
      }
    }
    if (await onAdd(input)) {
      setDraft("");
      setKeywordsInput("");
      setPinned(false);
      setAddExpiryMode("none");
      setExpiresAt("");
      setTtlDays("7");
    }
  }

  const emptyMessage =
    filters.status === "archived"
      ? "还没有已归档的记忆。"
      : filters.query.trim() || filters.category !== "all"
        ? "没有匹配的记忆。"
        : "还没有保存记忆。";

  return (
    <section
      className="memory-panel"
      aria-label="角色记忆管理"
      aria-busy={busy}
    >
      <div className="memory-header">
        <div>
          <h1>{role.name}的记忆</h1>
          <p className="memory-intro">
            管理这位伙伴记住的长期认知与近期便签。支持分类筛选、关键词检索、置顶优先、归档恢复与一键整理。
          </p>
        </div>
        <div className="memory-header-actions">
          {consolidatingRunId ? (
            <button
              type="button"
              className="quiet"
              disabled={busy}
              onClick={() => void onCancelConsolidation(consolidatingRunId)}
            >
              取消整理
            </button>
          ) : (
            <button
              type="button"
              disabled={
                writeLocked ||
                (maintenance !== null && maintenance.active_count < 2)
              }
              onClick={() => void onStartConsolidation()}
            >
              整理记忆
            </button>
          )}
        </div>
      </div>

      {maintenance?.should_recommend_consolidation && !consolidating && (
        <div className="memory-banner memory-recommend" role="status">
          <span>
            当前已有 {maintenance.active_count} 条活跃记忆，建议整理合并。
          </span>
        </div>
      )}

      {(running || consolidating) && (
        <div className="memory-banner memory-guard-notice" role="status">
          {consolidating
            ? "正在整理记忆，整理期间暂不可修改记忆，可随时取消。"
            : "当前角色正在回复，暂不可修改记忆。"}
        </div>
      )}

      {consolidationOutcome && (
        <div
          className={`memory-banner memory-outcome memory-outcome-${consolidationOutcome.status}`}
          role="status"
        >
          <span>{consolidationOutcome.message || "记忆整理已结束。"}</span>
          <button
            type="button"
            className="quiet memory-dismiss"
            onClick={onDismissConsolidationOutcome}
          >
            关闭提示
          </button>
        </div>
      )}

      <div className="memory-toolbar" aria-label="筛选与检索记忆">
        <div className="memory-status-tabs" role="group" aria-label="记忆状态">
          <button
            type="button"
            className={`filter-chip ${filters.status === "active" ? "active" : ""}`}
            aria-pressed={filters.status === "active"}
            onClick={() => onFiltersChange({ ...filters, status: "active" })}
          >
            生效中
            {maintenance ? ` (${maintenance.active_count})` : ""}
          </button>
          <button
            type="button"
            className={`filter-chip ${filters.status === "archived" ? "active" : ""}`}
            aria-pressed={filters.status === "archived"}
            onClick={() => onFiltersChange({ ...filters, status: "archived" })}
          >
            已归档
          </button>
        </div>

        <div
          className="memory-category-tabs"
          role="group"
          aria-label="记忆分类筛选"
        >
          <button
            type="button"
            className={`filter-chip ${filters.category === "all" ? "active" : ""}`}
            aria-pressed={filters.category === "all"}
            onClick={() => onFiltersChange({ ...filters, category: "all" })}
          >
            全部分类
          </button>
          {MEMORY_CATEGORY_ORDER.map((cat) => (
            <button
              key={cat}
              type="button"
              className={`filter-chip ${filters.category === cat ? "active" : ""}`}
              aria-pressed={filters.category === cat}
              onClick={() => onFiltersChange({ ...filters, category: cat })}
            >
              {MEMORY_CATEGORY_LABELS[cat]}
            </button>
          ))}
        </div>

        <form className="memory-search" onSubmit={submitSearch}>
          <label className="sr-only" htmlFor="memory-search-input">
            搜索记忆
          </label>
          <input
            id="memory-search-input"
            type="search"
            placeholder="按正文或关键词搜索…"
            value={searchInput}
            onChange={(event) => updateSearch(event.target.value)}
          />
          <button type="submit" className="quiet">
            搜索
          </button>
          {searchInput && (
            <button
              type="button"
              className="quiet"
              onClick={() => {
                if (searchTimerRef.current !== undefined) {
                  window.clearTimeout(searchTimerRef.current);
                }
                setSearchInput("");
                onFiltersChange({ ...filters, query: "" });
              }}
            >
              清除
            </button>
          )}
        </form>
      </div>

      {memories.length ? (
        <ul className="memory-list" aria-label="已保存的记忆">
          {memories.map((memory) => (
            <MemoryItem
              key={memory.id}
              memory={memory}
              busy={busy}
              writeLocked={writeLocked}
              onUpdate={onUpdate}
              onTogglePinned={onTogglePinned}
              onArchive={onArchive}
              onRestore={onRestore}
              onDelete={onDelete}
            />
          ))}
        </ul>
      ) : (
        <p className="memory-empty">{emptyMessage}</p>
      )}

      {filters.status === "active" && (
        <form onSubmit={add} className="memory-add-form">
          <div className="memory-form-row">
            <div className="memory-field">
              <label htmlFor="memory-category">记忆分类</label>
              <select
                id="memory-category"
                value={category}
                disabled={writeLocked}
                onChange={(event) => {
                  const next = event.target.value as MemoryCategory;
                  setCategory(next);
                  if (next !== "note") setAddExpiryMode("none");
                }}
              >
                {MEMORY_CATEGORY_ORDER.map((cat) => (
                  <option key={cat} value={cat}>
                    {MEMORY_CATEGORY_LABELS[cat]}
                  </option>
                ))}
              </select>
            </div>
            <label className="memory-checkbox">
              <input
                type="checkbox"
                checked={pinned}
                disabled={writeLocked}
                onChange={(event) => setPinned(event.target.checked)}
              />
              <span>置顶此记忆</span>
            </label>
          </div>
          <label htmlFor="memory-text">记忆内容</label>
          <textarea
            id="memory-text"
            rows={3}
            placeholder="例如：我喜欢无糖咖啡"
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
            disabled={writeLocked}
          />
          <div className="memory-field">
            <label htmlFor="memory-keywords">检索关键词</label>
            <input
              id="memory-keywords"
              type="text"
              placeholder="可选，逗号分隔，最多 8 个上位或场景词（如：喝, 饮品）"
              value={keywordsInput}
              disabled={writeLocked}
              onChange={(event) => setKeywordsInput(event.target.value)}
            />
          </div>
          {category === "note" && (
            <div className="memory-expiry-row">
              <div className="memory-field">
                <label htmlFor="memory-expiry-mode">便签时效</label>
                <select
                  id="memory-expiry-mode"
                  value={addExpiryMode}
                  disabled={writeLocked}
                  onChange={(event) =>
                    setAddExpiryMode(event.target.value as AddExpiryMode)
                  }
                >
                  <option value="none">无固定截止（默认 14 天）</option>
                  <option value="date">指定截止日期</option>
                  <option value="ttl">指定有效天数</option>
                </select>
              </div>
              {addExpiryMode === "date" && (
                <div className="memory-field">
                  <label htmlFor="memory-expires-at">截止日期</label>
                  <input
                    id="memory-expires-at"
                    type="date"
                    value={expiresAt}
                    disabled={writeLocked}
                    onChange={(event) => setExpiresAt(event.target.value)}
                  />
                </div>
              )}
              {addExpiryMode === "ttl" && (
                <div className="memory-field">
                  <label htmlFor="memory-ttl-days">有效天数（1-365）</label>
                  <input
                    id="memory-ttl-days"
                    type="number"
                    min={1}
                    max={365}
                    value={ttlDays}
                    disabled={writeLocked}
                    onChange={(event) => setTtlDays(event.target.value)}
                  />
                </div>
              )}
            </div>
          )}
          <div className="form-actions">
            <button
              type="submit"
              disabled={writeLocked || !draft.trim() || invalidAddTtl}
            >
              添加记忆
            </button>
          </div>
        </form>
      )}
    </section>
  );
}
