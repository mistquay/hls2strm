import type { CleanupConfig } from "@/lib/maintenance";
import { resourceNames } from "@/lib/maintenance";
import { useId } from "react";
import { Button } from "./ui/button";
import { Check, Field, Input, Select } from "./ui/form";
import { Panel } from "./ui/data";
type Options = Omit<CleanupConfig, "query">;
export function MaintenanceOptions({
  cleanup,
  setCleanup,
  busy,
  selectedCount,
  blocked,
  reconcileOnly = false,
  preview,
}: {
  cleanup: Options;
  setCleanup: (value: Options) => void;
  busy: boolean;
  selectedCount: number;
  blocked?: string;
  reconcileOnly?: boolean;
  preview: () => void;
}) {
  const previewHintId = useId();
  return (
    <Panel title={reconcileOnly ? "3. 预览并同步记录" : cleanup.action === "reconcile" ? "同步失效记录（不再次删除磁盘文件）" : "选择清理动作与文件处置"}>
      <p role="status" className={`py-3 text-sm ${cleanup.action !== "reconcile" && (cleanup.disposition === "permanent" || cleanup.retention_days === 0) ? "text-err" : "text-warn"}`}>
        {cleanup.action === "reconcile" ? "预览只核对范围。确认执行后才移除失效输出记录，不删除残留 NFO 或图片。" :
          cleanup.disposition === "permanent" || cleanup.retention_days === 0 ? "当前处置是永久删除（包括回收 0 天），执行后无法通过回收恢复。先查看完整文件预览。" :
            `当前处置是移入回收区，保留 ${cleanup.retention_days} 天；到期可能永久清理。同盘回收不立即释放磁盘空间。`}
      </p>
      <div className="grid gap-3 py-3 sm:grid-cols-2 lg:grid-cols-4">
        {!reconcileOnly && <Field label="动作">
          <Select
            value={cleanup.action}
            onChange={(e) =>
              setCleanup({
                ...cleanup,
                action: e.target.value as CleanupConfig["action"],
                allow_empty: false,
                scope:
                  e.target.value === "resources" ? "library" : cleanup.scope,
                disposition:
                  e.target.value === "remove" ? "trash" : cleanup.disposition,
              })
            }
          >
            <option value="resources">只清理资源文件</option>
            <option value="remove">删除影片副本</option>
            <option value="reconcile">磁盘已删，同步记录</option>
          </Select>
        </Field>}
        <Field label="作用范围">
          <Select
            value={cleanup.scope}
            onChange={(e) =>
              setCleanup({
                ...cleanup,
                scope: e.target.value as "library" | "global",
                allow_empty: false,
              })
            }
          >
            <option value="library">仅处理所选记录所在的库</option>
            {cleanup.action !== "resources" && (
              <option value="global">所有库中的该版本影片</option>
            )}
          </Select>
        </Field>
        {cleanup.action !== "reconcile" && (
          <Field label="文件处置">
            <Select
              value={cleanup.disposition}
              onChange={(e) =>
                setCleanup({
                  ...cleanup,
                  disposition: e.target.value as "trash" | "permanent",
                })
              }
            >
              <option value="trash">移入回收区</option>
              <option value="permanent">永久删除</option>
            </Select>
          </Field>
        )}
        {cleanup.action !== "reconcile" && cleanup.disposition === "trash" && (
          <Field label="回收保留天数（0 为永久删除）">
            <Input
              type="number"
              min={0}
              max={365}
              value={cleanup.retention_days}
              onChange={(e) =>
                setCleanup({
                  ...cleanup,
                  retention_days: Number(e.target.value),
                })
              }
            />
          </Field>
        )}
        {cleanup.action === "resources" && (
          <Field label="每个 extrafanart 保留前 N 张">
            <Input
              type="number"
              min={0}
              max={10000}
              value={cleanup.keep_extra}
              onChange={(e) =>
                setCleanup({
                  ...cleanup,
                  keep_extra: Number(e.target.value),
                })
              }
            />
          </Field>
        )}
      </div>
      {cleanup.action === "resources" ? (
        <div className="flex flex-wrap gap-4 pb-3">
          {Object.entries(resourceNames).map(([k, label]) => (
            <Check
              key={k}
              checked={cleanup.resource_types.includes(k)}
              onChange={(checked) =>
                setCleanup({
                  ...cleanup,
                  resource_types: checked
                    ? [...cleanup.resource_types, k]
                    : cleanup.resource_types.filter((t) => t !== k),
                })
              }
            >
              {label}
            </Check>
          ))}
        </div>
      ) : (
        <Check
          checked={cleanup.stop_collection}
          onChange={(v) => setCleanup({ ...cleanup, stop_collection: v })}
        >
          完成后停止收录，避免订阅、补源或归库重新添加
        </Check>
      )}
      <div className="space-y-2 py-3">
        {cleanup.action !== "resources" && <details className="text-sm">
          <summary className="w-fit cursor-pointer text-muted">仅在主动清空整个目录时设置</summary>
          <div className="space-y-1 pt-2">
            <Check checked={cleanup.allow_empty} onChange={(v) => setCleanup({ ...cleanup, allow_empty: v })}>
              确认是主动清空整个目录
            </Check>
            <p className="text-xs text-muted">只删除部分影片不用勾选。此项仍需已有成功扫描基线、根目录身份不变，也不能代替选择缺失记录。</p>
          </div>
        </details>}
        {!reconcileOnly && <p className="text-xs text-muted">
          只清资源保留影片。整片删除只处理维护目录中的副本；收件区仍有额外副本时阻止退库。全局操作会展开所有配置库。检查完整文件清单后才执行。
        </p>}
        <div className="flex flex-wrap items-center gap-x-3 gap-y-2 border-t border-line pt-3">
          <Button variant="primary" disabled={Boolean(blocked)} aria-describedby={previewHintId} onClick={preview}>
            {busy ? "提交中…" : cleanup.action === "reconcile" ? "生成同步预览" : "生成文件清理预览"}
          </Button>
          <p id={previewHintId} role="status" className="min-w-0 text-sm text-muted">{blocked || `已选 ${selectedCount.toLocaleString()} 条记录，下一步检查预览。`}</p>
        </div>
      </div>
    </Panel>
  );
}
