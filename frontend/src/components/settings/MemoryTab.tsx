import {
  useCallback,
  useEffect,
  useMemo,
  useState,
} from "react";
import {
  AlertTriangle,
  Database,
  Loader2,
  Pencil,
  Plus,
  RefreshCw,
  Save,
  Search,
  Trash2,
  X,
} from "lucide-react";

import { apiClient, getErrorMessage } from "../../services/apiClient";
import { useAppStore } from "../../store/useAppStore";
import type {
  MemoryItem,
  MemoryUpdateRequest,
} from "../../types/protocol";

type MemoryCategory =
  | "preference"
  | "habit"
  | "fact"
  | "schedule_note";

interface EditingMemory {
  id: string;
  category: MemoryCategory;
  content: string;
  importance: number;
}

const MEMORY_CATEGORIES: ReadonlyArray<{
  value: MemoryCategory;
  label: string;
}> = [
  { value: "preference", label: "偏好" },
  { value: "habit", label: "习惯" },
  { value: "fact", label: "事实" },
  { value: "schedule_note", label: "日程备注" },
];

function isMemoryCategory(
  value: string,
): value is MemoryCategory {
  return MEMORY_CATEGORIES.some(
    (category) => category.value === value,
  );
}

function categoryLabel(value: string): string {
  return (
    MEMORY_CATEGORIES.find(
      (category) => category.value === value,
    )?.label ?? value
  );
}

function categoryClass(value: string): string {
  if (isMemoryCategory(value)) {
    return `memory-category memory-category-${value}`;
  }
  return "memory-category";
}

function sortMemories(items: MemoryItem[]): MemoryItem[] {
  return [...items].sort((left, right) => {
    if (left.importance !== right.importance) {
      return right.importance - left.importance;
    }
    return (
      Date.parse(right.updated_at) - Date.parse(left.updated_at)
    );
  });
}

function formatTime(iso: string): string {
  const timestamp = Date.parse(iso);
  if (!Number.isFinite(timestamp)) {
    return iso;
  }
  return new Date(timestamp).toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function ToggleSwitch({
  checked,
  label,
  disabled,
  onChange,
}: {
  checked: boolean;
  label: string;
  disabled?: boolean;
  onChange: (next: boolean) => void;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      disabled={disabled}
      className={`settings-switch ${
        checked ? "settings-switch-on" : ""
      }`}
      onClick={() => onChange(!checked)}
    >
      <span className="settings-switch-thumb" aria-hidden="true" />
    </button>
  );
}

function importanceStars(importance: number): string {
  const clamped = Math.max(1, Math.min(5, Math.round(importance)));
  return `${"★".repeat(clamped)}${"☆".repeat(5 - clamped)}`;
}

export function MemoryTab() {
  const showToast = useAppStore((state) => state.showToast);

  const [items, setItems] = useState<MemoryItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const [categoryFilter, setCategoryFilter] =
    useState<string>("all");
  const [busyId, setBusyId] = useState<string | null>(null);

  const [editing, setEditing] =
    useState<EditingMemory | null>(null);
  const [editError, setEditError] = useState<string | null>(
    null,
  );

  const [newCategory, setNewCategory] =
    useState<MemoryCategory>("fact");
  const [newContent, setNewContent] = useState("");
  const [newImportance, setNewImportance] = useState(3);
  const [creating, setCreating] = useState(false);
  const [createError, setCreateError] = useState<
    string | null
  >(null);

  const loadMemories = useCallback(async (): Promise<void> => {
    setLoading(true);
    setError(null);
    try {
      const response = await apiClient.getMemories();
      setItems(sortMemories(response.items));
    } catch (caught) {
      setError(getErrorMessage(caught));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadMemories();
  }, [loadMemories]);

  const filteredItems = useMemo(() => {
    const keyword = query.trim().toLowerCase();
    return items.filter((item) => {
      if (
        categoryFilter !== "all" &&
        item.category !== categoryFilter
      ) {
        return false;
      }
      if (keyword.length === 0) {
        return true;
      }
      return (
        item.content.toLowerCase().includes(keyword) ||
        item.category.toLowerCase().includes(keyword)
      );
    });
  }, [items, query, categoryFilter]);

  const handleCreate = async (): Promise<void> => {
    setCreateError(null);
    const content = newContent.trim();
    if (content.length === 0) {
      setCreateError("记忆内容不能为空。");
      return;
    }
    if (
      !Number.isInteger(newImportance) ||
      newImportance < 1 ||
      newImportance > 5
    ) {
      setCreateError("重要度必须是 1 ~ 5 的整数。");
      return;
    }
    setCreating(true);
    try {
      const created = await apiClient.createMemory({
        category: newCategory,
        content,
        importance: newImportance,
      });
      setItems((current) =>
        sortMemories([created, ...current]),
      );
      setNewContent("");
      setNewImportance(3);
      showToast("已新增一条长期记忆", "success");
    } catch (caught) {
      setCreateError(getErrorMessage(caught));
      showToast("新增记忆失败", "error");
    } finally {
      setCreating(false);
    }
  };

  const handleToggle = async (
    item: MemoryItem,
  ): Promise<void> => {
    if (busyId !== null) {
      return;
    }
    setBusyId(item.id);
    try {
      const updated = await apiClient.updateMemory(item.id, {
        enabled: !item.enabled,
      });
      setItems((current) =>
        sortMemories(
          current.map((entry) =>
            entry.id === item.id ? updated : entry,
          ),
        ),
      );
      showToast(
        updated.enabled ? "已启用该记忆" : "已禁用该记忆",
        "success",
      );
    } catch (caught) {
      showToast(getErrorMessage(caught), "error");
    } finally {
      setBusyId(null);
    }
  };

  const startEdit = (item: MemoryItem): void => {
    setEditing({
      id: item.id,
      category: isMemoryCategory(item.category)
        ? item.category
        : "fact",
      content: item.content,
      importance: item.importance,
    });
    setEditError(null);
  };

  const handleSaveEdit = async (): Promise<void> => {
    if (editing === null) {
      return;
    }
    const content = editing.content.trim();
    if (content.length === 0) {
      setEditError("记忆内容不能为空。");
      return;
    }
    if (
      !Number.isInteger(editing.importance) ||
      editing.importance < 1 ||
      editing.importance > 5
    ) {
      setEditError("重要度必须是 1 ~ 5 的整数。");
      return;
    }
    setBusyId(editing.id);
    setEditError(null);
    try {
      const payload: MemoryUpdateRequest = {
        category: editing.category,
        content,
        importance: editing.importance,
      };
      const updated = await apiClient.updateMemory(
        editing.id,
        payload,
      );
      setItems((current) =>
        sortMemories(
          current.map((entry) =>
            entry.id === updated.id ? updated : entry,
          ),
        ),
      );
      setEditing(null);
      showToast("记忆已更新", "success");
    } catch (caught) {
      setEditError(getErrorMessage(caught));
      showToast("更新记忆失败", "error");
    } finally {
      setBusyId(null);
    }
  };

  const handleDelete = async (
    item: MemoryItem,
  ): Promise<void> => {
    if (busyId !== null) {
      return;
    }
    const confirmed = window.confirm(
      `确定删除这条长期记忆吗？\n\n${item.content}`,
    );
    if (!confirmed) {
      return;
    }
    setBusyId(item.id);
    try {
      await apiClient.deleteMemory(item.id);
      setItems((current) =>
        current.filter((entry) => entry.id !== item.id),
      );
      if (editing?.id === item.id) {
        setEditing(null);
        setEditError(null);
      }
      showToast("记忆已删除", "success");
    } catch (caught) {
      showToast(getErrorMessage(caught), "error");
    } finally {
      setBusyId(null);
    }
  };

  return (
    <div className="settings-tab-panel">
      <section className="settings-section">
        <div className="settings-section-head">
          <Database className="h-4 w-4 text-gold" />
          <h3 className="settings-section-title">长期记忆库</h3>
        </div>
        <p className="settings-section-desc">
          通过 GET /api/memories 读取全部记忆条目。支持关键词搜索、分类
          筛选、新增、单条启用/禁用、行内编辑与删除。
        </p>
        <div className="settings-panel">
          <div className="memory-toolbar">
            <div className="settings-field memory-search-field">
              <label
                className="settings-label"
                htmlFor="memory-search"
              >
                关键词搜索
              </label>
              <div className="memory-search-wrap">
                <Search
                  className="memory-search-icon h-3.5 w-3.5"
                  aria-hidden="true"
                />
                <input
                  id="memory-search"
                  type="search"
                  className="settings-input memory-search-input"
                  value={query}
                  placeholder="搜索内容或分类…"
                  onChange={(event) =>
                    setQuery(event.target.value)
                  }
                />
              </div>
            </div>
            <div className="settings-field memory-filter-field">
              <label
                className="settings-label"
                htmlFor="memory-category-filter"
              >
                分类筛选
              </label>
              <select
                id="memory-category-filter"
                className="settings-select"
                value={categoryFilter}
                onChange={(event) =>
                  setCategoryFilter(event.target.value)
                }
              >
                <option value="all">全部</option>
                {MEMORY_CATEGORIES.map((category) => (
                  <option
                    key={category.value}
                    value={category.value}
                  >
                    {category.label}
                  </option>
                ))}
              </select>
            </div>
            <button
              type="button"
              className="settings-button"
              onClick={() => {
                void loadMemories();
              }}
              disabled={loading}
            >
              <RefreshCw
                className={`h-3.5 w-3.5 ${
                  loading ? "animate-spin" : ""
                }`}
              />
              刷新
            </button>
            <span className="settings-hint memory-count">
              共 {items.length} 条 · 当前显示{" "}
              {filteredItems.length} 条
            </span>
          </div>
        </div>
      </section>

      <section className="settings-section">
        <div className="settings-section-head">
          <Plus className="h-4 w-4 text-gold" />
          <h3 className="settings-section-title">新增记忆</h3>
        </div>
        <p className="settings-section-desc">
          调用 POST /api/memories 手动新增一条长期记忆，分类限定为
          preference / habit / fact / schedule_note。
        </p>
        <div className="settings-panel">
          <div className="settings-grid">
            <div className="settings-field">
              <label
                className="settings-label"
                htmlFor="memory-new-category"
              >
                分类
              </label>
              <select
                id="memory-new-category"
                className="settings-select"
                value={newCategory}
                onChange={(event) => {
                  if (isMemoryCategory(event.target.value)) {
                    setNewCategory(event.target.value);
                  }
                }}
              >
                {MEMORY_CATEGORIES.map((category) => (
                  <option
                    key={category.value}
                    value={category.value}
                  >
                    {category.label}（{category.value}）
                  </option>
                ))}
              </select>
            </div>
            <div className="settings-field">
              <label
                className="settings-label"
                htmlFor="memory-new-importance"
              >
                重要度（1 ~ 5）
              </label>
              <select
                id="memory-new-importance"
                className="settings-select"
                value={newImportance}
                onChange={(event) =>
                  setNewImportance(Number(event.target.value))
                }
              >
                {[1, 2, 3, 4, 5].map((value) => (
                  <option key={value} value={value}>
                    {importanceStars(value)}
                  </option>
                ))}
              </select>
            </div>
            <div className="settings-field settings-field-wide">
              <label
                className="settings-label"
                htmlFor="memory-new-content"
              >
                内容
              </label>
              <textarea
                id="memory-new-content"
                className="settings-textarea settings-textarea-sm"
                rows={3}
                value={newContent}
                placeholder="例如：主人偏好晚上 11 点前提醒休息"
                onChange={(event) =>
                  setNewContent(event.target.value)
                }
              />
            </div>
          </div>

          {createError !== null ? (
            <div
              className="settings-alert settings-alert-error mt-3"
              role="alert"
            >
              <AlertTriangle className="h-4 w-4 shrink-0" />
              <span className="min-w-0 break-words">
                {createError}
              </span>
            </div>
          ) : null}

          <div className="settings-actions settings-actions-tight">
            <button
              type="button"
              className="settings-button settings-button-gold"
              onClick={() => {
                void handleCreate();
              }}
              disabled={creating}
            >
              {creating ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Plus className="h-3.5 w-3.5" />
              )}
              新增记忆
            </button>
          </div>
        </div>
      </section>

      <section className="settings-section">
        <div className="settings-section-head">
          <Database className="h-4 w-4 text-gold" />
          <h3 className="settings-section-title">记忆条目</h3>
        </div>
        <div className="settings-panel">
          {loading && items.length === 0 ? (
            <p className="settings-hint">
              正在读取记忆库…
            </p>
          ) : null}
          {error !== null ? (
            <div
              className="settings-alert settings-alert-error"
              role="alert"
            >
              <AlertTriangle className="h-4 w-4 shrink-0" />
              <span className="min-w-0 break-words">
                记忆库读取失败：{error}
              </span>
            </div>
          ) : null}
          {!loading && error === null && items.length === 0 ? (
            <p className="settings-hint">
              还没有长期记忆。可以在上方新增第一条，或让管家在对话中
              自动记住偏好与约定。
            </p>
          ) : null}
          {items.length > 0 && filteredItems.length === 0 ? (
            <p className="settings-hint">
              没有符合当前搜索 / 分类筛选条件的记忆。
            </p>
          ) : null}

          {filteredItems.length > 0 ? (
            <div className="memory-table-wrap">
              <table className="memory-table">
                <thead>
                  <tr>
                    <th>启用</th>
                    <th>分类</th>
                    <th>内容</th>
                    <th>重要度</th>
                    <th>来源 / 更新</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {filteredItems.map((item) => {
                    const editingThis =
                      editing !== null &&
                      editing.id === item.id;
                    const isBusy = busyId === item.id;
                    return (
                      <tr
                        key={item.id}
                        className={
                          editingThis
                            ? "memory-row-editing"
                            : ""
                        }
                      >
                        <td>
                          <ToggleSwitch
                            checked={item.enabled}
                            label={`启用记忆 ${item.id}`}
                            disabled={busyId !== null}
                            onChange={() => {
                              void handleToggle(item);
                            }}
                          />
                        </td>
                        <td>
                          {editingThis && editing !== null ? (
                            <select
                              className="settings-select settings-select-compact"
                              value={editing.category}
                              disabled={isBusy}
                              aria-label="编辑记忆分类"
                              onChange={(event) => {
                                if (
                                  isMemoryCategory(
                                    event.target.value,
                                  )
                                ) {
                                  setEditing({
                                    ...editing,
                                    category:
                                      event.target.value,
                                  });
                                }
                              }}
                            >
                              {MEMORY_CATEGORIES.map(
                                (category) => (
                                  <option
                                    key={category.value}
                                    value={category.value}
                                  >
                                    {category.label}
                                  </option>
                                ),
                              )}
                            </select>
                          ) : (
                            <span
                              className={categoryClass(
                                item.category,
                              )}
                            >
                              {categoryLabel(item.category)}
                            </span>
                          )}
                        </td>
                        <td>
                          {editingThis && editing !== null ? (
                            <textarea
                              className="settings-textarea settings-textarea-sm memory-edit-content"
                              rows={3}
                              value={editing.content}
                              disabled={isBusy}
                              aria-label="编辑记忆内容"
                              onChange={(event) =>
                                setEditing({
                                  ...editing,
                                  content: event.target.value,
                                })
                              }
                            />
                          ) : (
                            <span className="memory-content">
                              {item.content}
                            </span>
                          )}
                        </td>
                        <td>
                          {editingThis && editing !== null ? (
                            <select
                              className="settings-select settings-select-compact"
                              value={editing.importance}
                              disabled={isBusy}
                              aria-label="编辑记忆重要度"
                              onChange={(event) =>
                                setEditing({
                                  ...editing,
                                  importance: Number(
                                    event.target.value,
                                  ),
                                })
                              }
                            >
                              {[1, 2, 3, 4, 5].map((value) => (
                                <option
                                  key={value}
                                  value={value}
                                >
                                  {value}
                                </option>
                              ))}
                            </select>
                          ) : (
                            <span
                              className="memory-importance"
                              title={`重要度 ${item.importance}/5`}
                            >
                              {importanceStars(item.importance)}
                            </span>
                          )}
                        </td>
                        <td>
                          <div className="memory-meta">
                            {item.source_channel}
                          </div>
                          <div className="memory-meta">
                            {formatTime(item.updated_at)}
                          </div>
                        </td>
                        <td>
                          {editingThis && editing !== null ? (
                            <div className="memory-actions">
                              <button
                                type="button"
                                className="memory-action-button"
                                onClick={() => {
                                  void handleSaveEdit();
                                }}
                                disabled={isBusy}
                              >
                                {isBusy ? (
                                  <Loader2 className="h-3 w-3 animate-spin" />
                                ) : (
                                  <Save className="h-3 w-3" />
                                )}
                                保存
                              </button>
                              <button
                                type="button"
                                className="memory-action-button"
                                onClick={() => {
                                  setEditing(null);
                                  setEditError(null);
                                }}
                                disabled={isBusy}
                              >
                                <X className="h-3 w-3" />
                                取消
                              </button>
                            </div>
                          ) : (
                            <div className="memory-actions">
                              <button
                                type="button"
                                className="memory-action-button"
                                onClick={() => startEdit(item)}
                                disabled={busyId !== null}
                              >
                                <Pencil className="h-3 w-3" />
                                编辑
                              </button>
                              <button
                                type="button"
                                className="memory-action-button memory-action-button-danger"
                                onClick={() => {
                                  void handleDelete(item);
                                }}
                                disabled={busyId !== null}
                              >
                                <Trash2 className="h-3 w-3" />
                                删除
                              </button>
                            </div>
                          )}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          ) : null}

          {editError !== null ? (
            <div
              className="settings-alert settings-alert-error mt-3"
              role="alert"
            >
              <AlertTriangle className="h-4 w-4 shrink-0" />
              <span className="min-w-0 break-words">
                {editError}
              </span>
            </div>
          ) : null}
        </div>
      </section>
    </div>
  );
}

export default MemoryTab;
