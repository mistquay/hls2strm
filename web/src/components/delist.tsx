import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { api } from "@/lib/api";
import { fmtTime } from "@/lib/format";
import { useRun } from "@/lib/queries";
import { navigate } from "@/lib/route";
import { ask } from "./confirm";
import { Button } from "./ui/button";
import { Chip, EmptyRow, Help, Notice, Panel, Table, Td, Th } from "./ui/data";
import { Select } from "./ui/form";

interface DelistSettings { auto: boolean; min_failures: number; min_hours: number; trash_days: number; edition_fallback: string }
interface Evidence { id: number; site: string; key: string; status: string; fail_streak: number; last_fail_at: number | null; error: string }
interface Entry { action: "trash_dir" | "trash_files" | "delete"; path: string; files: string[] }
interface CandidateLibrary { library_id: number; name: string; strm: string; entries?: Entry[]; kept?: string[]; missing?: boolean }
interface Candidate { video_id: number; slug: string; code: string; title: string; edition: string; sources: Evidence[]; libraries: CandidateLibrary[] }
interface Removed { library: string; action: string; path: string; to: string }
interface Record {
  video_id: number; slug: string; code: string; title: string; edition: string; state: string; reason: string; job_id: number | null;
  checks: number; first_failed_at: number | null; checked_at: number | null; created_at: number; delisted_at: number | null; restored_at: number | null;
  evidence: { dead?: string[]; unsure?: string[]; lookup?: string[]; leftovers?: string[] }; removed: Removed[];
}

const STATES: [string, string][] = [["", "全部"], ["checking", "复核中"], ["delisted", "已下架（黑名单）"], ["kept", "复核后保留"], ["restored", "已移出黑名单"]];
const STATE_NAMES = Object.fromEntries(STATES);
const ACTIONS: { [k: string]: string } = { trash_dir: "整个目录进回收区", trash_files: "这些文件进回收区", trash_file: "进回收区", delete: "删除", kept: "认不出归属，未动" };
const INVALIDATE = [["delist"], ["delist-candidates"], ["maintenance-exclusions"], ["jobs"]];

export function Delist() {
  const run = useRun();
  const [state, setState] = useState("");
  const [page, setPage] = useState(0);
  const [preview, setPreview] = useState(false);
  const records = useQuery({
    queryKey: ["delist", state, page],
    queryFn: ({ signal }) => api.get<{ items: Record[]; total: number; counts: { [k: string]: number }; settings: DelistSettings }>(
      `/api/delist?state=${state}&offset=${page * 50}`, signal),
    refetchInterval: 15000,
  });
  const candidates = useQuery({
    queryKey: ["delist-candidates"],
    queryFn: ({ signal }) => api.get<{ items: Candidate[]; total: number }>("/api/delist/candidates?files=1", signal),
    enabled: preview,
  });
  const s = records.data?.settings;
  const counts = records.data?.counts ?? {};
  const checkAll = async () => {
    const ids = candidates.data?.items.map(c => c.video_id) ?? [];
    const n = ids.length;
    if (!await ask(`复核这 ${n} 部并下架确认失效的`, <>
      每部先联网复核一次：每个源的每条线路取地址、读 CDN，再到其他站找同版本。都不行的，隔 {s?.min_hours} 小时再复核一次，
      仍不行才下架：删掉 strm，刮削目录进回收区（{s?.trash_days} 天后自动清），并拉黑。复核时能播的保留。
    </>, { confirmText: "开始复核", danger: true })) return;
    const r = await run(() => api.post<{ job_id: number; count: number }>("/api/delist/check", { video_ids: ids }),
      { success: r => `已排 ${r.count} 部复核，任务 #${r.job_id}`, invalidate: INVALIDATE });
    if (r) navigate("jobs", { job: String(r.job_id) });
  };
  const restore = async (r: Record) => {
    if (!await ask(`把 ${r.slug} 移出黑名单`, "放回下架前所在的输出库：strm 写回收件目录，外部整理工具会重新刮削。回收区里的旧目录不会自动搬回。"
      + "它的源连续失败次数清零；如果源仍然不能播，以后可能再次被判定失效。")) return;
    await run(() => api.post<{ libraries: number }>(`/api/delist/${r.video_id}/restore`),
      { success: x => `已移出黑名单，放回 ${x.libraries} 个库`, invalidate: INVALIDATE });
  };

  return <div className="space-y-4">
    <Panel title="失效下架" actions={<Button size="sm" onClick={() => navigate("settings", { group: "delist" })}>调整设置</Button>}>
      <div className="space-y-2 text-sm">
        <p>
          某个版本（普通版或 -U 版）自己的源全部失效、其他站也找不到同版本时，删掉它的 strm 和刮削目录（nfo、图片，进回收区），并拉黑：
          订阅、补源、归并、重写都不会再加回来，播放直接失败。只看这个版本自己的源，借用另一版本的源不算有源。
        </p>
        {s && <div className="flex flex-wrap gap-2">
          <Chip tone={s.auto ? "ok" : "neutral"}>自动下架：{s.auto ? "开" : "关（只列候选）"}</Chip>
          <Chip>候选：每个源连续失败 ≥ {s.min_failures} 次</Chip>
          <Chip>两次复核间隔 ≥ {s.min_hours} 小时</Chip>
          <Chip>回收区保留 {s.trash_days} 天</Chip>
          {s.edition_fallback !== "off" && <Chip tone="warn">版本起播备用仍开着：-U 版会借普通版的源播</Chip>}
        </div>}
        <Help summary="判定规则">
          <ol className="list-decimal space-y-1 pl-5">
            <li>候选：本版本每个能用的源（站点启用、有启用线路）都已连续失败到阈值，或源站已下架。只有停用站点的源不算失效。</li>
            <li>复核：每个源（包括源站曾报下架的）的每条线路取地址、读 CDN 首包（每步最多 60 秒）；都不行再到每个启用的站按番号找同版本。</li>
            <li>站点被拦截、本服务排队超时、找源超时或报错、这个站最近能播的几部影片现在也播不了（阳性对照失败）：结果不确定，不算失败，一小时后再查。</li>
            <li>确定失败要两次，相隔不少于复核间隔，才下架。复核时能播就保留，连续失败清零。</li>
          </ol>
        </Help>
      </div>
    </Panel>

    <Panel title="存量预览：现在的候选" actions={<>
      <Button size="sm" onClick={() => { setPreview(true); candidates.refetch(); }}>{preview ? "重新计算" : "计算候选"}</Button>
      {!!candidates.data?.total && <Button size="sm" variant="primary" disabled={run.busy} onClick={checkAll}>复核并下架全部候选</Button>}
    </>}>
      {!preview ? <p className="text-sm text-muted">只读本地记录和磁盘，不改任何文件。列出每部会删的路径。</p>
        : candidates.isFetching ? <p className="text-sm text-muted">计算中…</p>
        : candidates.error ? <p className="text-err">{candidates.error.message}</p>
        : <>
          <p className="mb-2 text-sm">共 {candidates.data?.total ?? 0} 部候选。确认后只复核这张清单里、届时仍满足条件的影片，仍要经过两次复核才会真正下架。</p>
          <Table>
            <thead><tr><Th>影片</Th><Th>源</Th><Th>会删的路径</Th></tr></thead>
            <tbody>
              {!candidates.data?.items.length && <EmptyRow cols={3}>没有候选</EmptyRow>}
              {candidates.data?.items.map(c => <tr key={c.video_id}>
                <Td className="align-top"><div className="font-medium">{c.slug}</div><div className="text-xs text-muted">{c.edition} · {c.title.slice(0, 40)}</div></Td>
                <Td className="align-top text-xs">{c.sources.map(x => <div key={x.id}>{x.site} {x.key}：{x.status === "gone" ? "源站已下架" : `连续失败 ${x.fail_streak} 次`}{x.error ? `（${x.error.slice(0, 60)}）` : ""}</div>)}</Td>
                <Td className="align-top text-xs">{c.libraries.map(o => <div key={o.library_id} className="mb-1">
                  <div className="font-medium">「{o.name}」{o.missing ? "：记录的 strm 不在磁盘上，执行时按内容再找" : ""}</div>
                  {o.entries?.map(e => <details key={e.path}>
                    <summary className="cursor-pointer break-all">{ACTIONS[e.action]}：{e.path}（{e.files.length} 个文件）</summary>
                    <ul className="pl-4">{e.files.map(f => <li key={f} className="break-all">{f}</li>)}</ul>
                  </details>)}
                  {!!o.kept?.length && <div className="text-warn">认不出归属、不动：{o.kept.join("、")}</div>}
                </div>)}</Td>
              </tr>)}
            </tbody>
          </Table>
        </>}
    </Panel>

    <Panel title="复核与下架记录" actions={<Select value={state} onChange={e => { setState(e.target.value); setPage(0); }} aria-label="按状态筛选">
      {STATES.map(([k, name]) => <option key={k} value={k}>{name}{k && counts[k] ? `（${counts[k]}）` : ""}</option>)}
    </Select>}>
      {records.error && <Notice tone="err">{records.error.message}</Notice>}
      <Table>
        <thead><tr><Th>影片</Th><Th>状态</Th><Th>原因 / 证据</Th><Th>删了什么</Th><Th>操作</Th></tr></thead>
        <tbody>
          {!records.data?.items.length && <EmptyRow cols={5}>没有记录</EmptyRow>}
          {records.data?.items.map(r => <tr key={r.video_id}>
            <Td className="align-top"><div className="font-medium">{r.slug}</div><div className="text-xs text-muted">{r.edition}</div></Td>
            <Td className="align-top text-xs">
              <div>{STATE_NAMES[r.state] ?? r.state}</div>
              <div className="text-muted">{fmtTime(r.delisted_at ?? r.restored_at ?? r.checked_at ?? r.created_at)}</div>
              {r.state === "checking" && <div className="text-muted">已复核失败 {r.checks} 次</div>}
              {r.job_id ? <button className="text-accent underline" onClick={() => navigate("jobs", { job: String(r.job_id) })}>任务 #{r.job_id}</button> : null}
            </Td>
            <Td className="align-top text-xs">
              <div>{r.reason}</div>
              {[...(r.evidence.dead ?? []), ...(r.evidence.unsure ?? [])].slice(0, 6).map((x, i) => <div key={i} className="break-all text-muted">{x}</div>)}
              {!!r.evidence.lookup?.length && <div className="text-muted">找同版本：{r.evidence.lookup.join("、")}</div>}
              {!!r.evidence.leftovers?.length && <div className="text-warn">残留：{r.evidence.leftovers.join("、")}</div>}
            </Td>
            <Td className="align-top text-xs">{r.removed.length ? <details>
              <summary className="cursor-pointer">{r.removed.length} 项</summary>
              <ul>{r.removed.map((x, i) => <li key={i} className="break-all">「{x.library}」{ACTIONS[x.action] ?? x.action}：{x.path}{x.to ? ` → ${x.to}` : ""}</li>)}</ul>
            </details> : "—"}</Td>
            <Td className="align-top">{r.state === "delisted" && <Button size="sm" disabled={run.busy} onClick={() => restore(r)}>移出黑名单</Button>}</Td>
          </tr>)}
        </tbody>
      </Table>
      <div className="flex gap-2 py-3">
        <Button disabled={!page} onClick={() => setPage(page - 1)}>上一页</Button>
        <Button disabled={(page + 1) * 50 >= (records.data?.total || 0)} onClick={() => setPage(page + 1)}>下一页</Button>
      </div>
    </Panel>
  </div>;
}
