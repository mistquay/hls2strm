import { useQuery } from "@tanstack/react-query";
import { Pause, Play, Plus, RotateCw, Trash2, X, XCircle } from "lucide-react";
import { type ReactNode, useEffect, useState } from "react";
import { ErrorText, Pager, QueryNotice } from "@/components/common";
import { ask } from "@/components/confirm";
import { CrawlResults, JobLogs } from "@/components/job-history";
import { PrefixProgress } from "@/components/prefix-crawl";
import { TaskFilePreview } from "@/components/task-file-preview";
import { RouteTabs } from "@/components/route-tabs";
import { routeHref } from "@/lib/console-navigation";
import { navigate } from "@/lib/route";
import { Button } from "@/components/ui/button";
import { Chip, EmptyRow, KV, Mono, Panel, Progress, Table, Td, Th } from "@/components/ui/data";
import { Check, Field, Input, Segmented, Select, Textarea } from "@/components/ui/form";
import { Sheet, SheetClose, SheetContent } from "@/components/ui/overlay";
import { api, type Job, type Page, type Task, type TaskStatus } from "@/lib/api";
import { fmtBytes, fmtDur, fmtNum, fmtTime } from "@/lib/format";
import { JOB_STATUS, KIND_NAMES, kindName, TASK_STATUS } from "@/lib/labels";
import { useJobs, useLibraries, useMeta, useRun, useStatus } from "@/lib/queries";
import { replaceParams, useRoute } from "@/lib/route";
import { cn } from "@/lib/utils";

type Kind = "list" | "videos" | "backfill" | "probe" | "quality";

const KINDS: { value: Kind; label: string }[] = [
  { value: "list", label: "列表地址" },
  { value: "videos", label: "指定影片" },
  { value: "probe", label: "补源" },
  { value: "quality", label: "画质探测" },
  { value: "backfill", label: "补全详情" },
];
const JOB_VIEWS = [["", "全部"], ["active", "进行中"], ["review", "待确认"], ["problem", "失败与取消"], ["done", "已完成"]] as const;

export const jobTotal = (j: Job) => Object.values(j.tasks).reduce((a, b) => a + (b ?? 0), 0);
export const jobFinished = (j: Job) => (j.tasks.done ?? 0) + (j.tasks.failed ?? 0) + (j.tasks.gone ?? 0) + (j.tasks.cancelled ?? 0);
const PHASES: Record<string,string> = {queued:"排队中",executing:"执行中",background_running:"列表完成 · 后续处理中",background_waiting:"列表完成 · 等待后续处理",following_up:"后续处理进行中",waiting_retry:"等待重试",scheduler_paused:"调度已暂停",pausing:"暂停调度，当前步骤收尾中",partial_failure:"完成 · 部分失败",partial_cancelled:"完成 · 部分取消"};
const jobLabel = (j:Job) => PHASES[j.phase ?? ""] || (j.status==="done" && j.state.partial_failure ? "完成 · 部分失败" : j.status==="done" && j.state.limited ? "完成 · 达到页数上限" : JOB_STATUS[j.status][0]);
// 同片整理执行时预览后有变化、没处理的组
const skippedGroups = (j:Job) => ((j.state as Record<string,unknown>).skipped_groups as {group_id:number;code_key?:string;reason:string}[] | undefined) ?? [];

function progressText(j: Job): string {
  let text = `${fmtNum(jobFinished(j))} / ${fmtNum(jobTotal(j))}`;
  const st = j.state;
  if (st.queued != null) text += `，已排队 ${fmtNum(Number(st.queued))} 项`;
  if (j.kind === "prefix_stats" && st.total != null) text += `，已统计 ${fmtNum(Number(st.processed ?? 0))} / ${fmtNum(Number(st.total))} 部影片`;
  const n = (k: string) => fmtNum(Number(st[k] ?? 0));
  if (st.last_page) text += `，共 ${st.last_page} 页`;
  if (j.crawl) text += `，已识别 ${fmtNum(j.crawl.seen)} 部，新增 ${fmtNum(j.crawl.new)}，重复 ${fmtNum(j.crawl.existing)}`;
  if (j.kind === "locate" && st.checked != null) text += `，更新 ${n("updated")}，找不到 ${n("missing")}`;
  if (j.kind === "tidy" && st.orphans != null) {
    text += `，只剩 nfo、图片的目录 ${n("orphans")} 个（${fmtBytes(Number(st.bytes ?? 0))}）`;
    if (j.params.apply) text += `，已处理 ${n("moved")}` + (st.skipped ? `，跳过 ${n("skipped")}` : "") + (st.failed ? `，失败 ${n("failed")}` : "");
  }
  if (j.kind === "verify" && st.checked != null) {
    text += `，检查 ${n("checked")}，正常 ${n("ok")}，strm 缺 ${n("strm")}，nfo 缺 ${n("nfo")}，封面缺 ${n("cover")}`;
    if (j.params.repair) text += `；补写 ${n("repaired")}，补封面 ${n("covers_queued")}`;
    if (st.details_queued != null) text += `，抓详情 ${n("details_queued")}`;
    if (st.external_relocated) text += `；外部整理库找回位置 ${n("external_relocated")}`;
    if (st.external_rewritten) text += `，写回收件目录 ${n("external_rewritten")}`;
    if (st.external_missing) text += `，找不到 ${n("external_missing")}`;
    if (st.external_absent) text += `，外部整理目录不存在没补 ${n("external_absent")}`;
    if (st.external_empty) text += `，外部整理目录是空的没补 ${n("external_empty")}`;
    if (st.external_unavailable) text += `，外部整理目录不在或是空的没补 ${n("external_unavailable")}`; // 旧任务
    if (st.external_absent || st.external_empty || st.external_unavailable) text += "（先检查挂载；确认要补，核对时勾「外部整理目录不在或是空的也写回」）";
  }
  return text;
}

export default function Jobs() {
  const { params } = useRoute();
  const openId = Number(params.get("job")) || null;
  const creating = params.get("view") === "new" && !openId;
  const setOpen = (id: number | null) => {
    const p = new URLSearchParams(params);
    if (id) p.set("job", String(id));
    else p.delete("job");
    replaceParams(p);
  };
  const page = Math.max(1,Number(params.get("page")) || 1);
  const state = JOB_VIEWS.find(([key]) => key === params.get("status"))?.[0] ?? "";
  const filter = { status: state, kind: params.get("kind") ?? "",q:params.get("q") ?? "",page };
  const setFilter = (k: "kind" | "q" | "page", v: string) => {
    const p = new URLSearchParams(params);
    if (v) p.set(k, v);
    else p.delete(k);
    if (k!=="page") p.delete("page");
    replaceParams(p);
  };
  const jobsQuery = useJobs(filter);
  const jobs = jobsQuery.data?.items ?? [];
  const { data: status } = useStatus();
  const now = status?.now ?? Date.now() / 1000;
  const detail = useQuery<Job>({queryKey:["jobs","detail",openId],queryFn:({signal})=>api.get<Job>(`/api/jobs/${openId}?summary=true`,signal),enabled:!!openId,placeholderData:()=>jobs.find(j=>j.id===openId),refetchInterval:q=>(q.state.data?.status==="done" || q.state.data?.status==="cancelled") && q.state.data?.phase!=="following_up" ? false : 3000});
  const open = detail.data;

  return (
    <>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <RouteTabs label="任务视图" items={JOB_VIEWS.map(([key, label]) => {
          const next = new URLSearchParams(params);
          for (const name of ["job", "page", "view", "status"]) next.delete(name);
          if (key) next.set("status", key);
          return { href: routeHref("jobs", next), label, active: !creating && state === key };
        })} />
        {!creating && <Button variant="primary" onClick={() => navigate("jobs", {view: "new"})}><Plus />新建任务</Button>}
      </div>
      {creating ? <NewJob /> : <>
      {status?.engine.paused && <p className="text-sm text-warn" role="status">全局调度已暂停：不会领取新的业务子任务，已经开始的步骤会先收尾。</p>}
      <Panel
        title={state === "review" ? "待确认的预览" : "任务列表"}
        bodyClassName="p-0"
        actions={
          <>
            <Input value={filter.q} onChange={e=>setFilter("q",e.target.value)} placeholder="搜任务名称或编号" aria-label="搜索任务" className="w-44" />
            <Select value={filter.kind} onChange={e => setFilter("kind", e.target.value)} aria-label="按类型筛选任务" className="w-36">
              <option value="">全部类型</option>
              {Object.entries(KIND_NAMES).map(([k, name]) => <option key={k} value={k}>{name}</option>)}
            </Select>
            <span className="text-[13px] text-muted">共 {jobsQuery.data?.total ?? "—"} 个</span>
          </>
        }
      >
        <QueryNotice query={jobsQuery} label="任务" />
        <Table>
          <thead>
            <tr>
              <Th className="pl-4">#</Th>
              <Th>名称</Th>
              <Th>状态</Th>
              <Th className="w-[260px]">进度</Th>
              <Th>子任务</Th>
              <Th>创建</Th>
              <Th className="pr-4">耗时</Th>
            </tr>
          </thead>
          <tbody>
            {jobs.map(j => {
              const [, stTone] = JOB_STATUS[j.status];
              const total = jobTotal(j);
              return (
                <tr
                  key={j.id}
                  onClick={() => setOpen(j.id)}
                  className={cn("cursor-pointer hover:bg-panel-2", openId === j.id && "bg-accent-soft/50")}
                >
                  <Td className="pl-4 text-muted">{j.id}</Td>
                  <Td>
                    <button type="button" onClick={event => {event.stopPropagation(); setOpen(j.id);}} className="text-left font-medium hover:text-accent hover:underline">{j.name}</button>
                    <div className="text-xs text-muted">{kindName(j.kind)}</div>
                  </Td>
                  <Td>
                    <Chip tone={state === "review" || j.status === "done" && j.state.partial_failure ? "warn" : stTone}>{state === "review" ? "待确认" : jobLabel(j)}</Chip>
                    {j.phase_detail && <p className="mt-1 max-w-80 text-xs text-muted">{j.phase_detail}</p>}
                  </Td>
                  <Td>
                    <Progress value={total ? (jobFinished(j) * 100) / total : 0} tone={j.tasks.failed ? "warn" : "accent"} />
                    <div className="mt-1 line-clamp-2 text-xs text-muted">{progressText(j)}</div>
                  </Td>
                  <Td>
                    <div className="flex flex-wrap gap-1">
                      {(Object.entries(j.tasks) as [TaskStatus, number][]).map(([st, n]) => (
                        <Chip key={st} tone={TASK_STATUS[st]?.[1]}>
                          {TASK_STATUS[st]?.[0] ?? st} {fmtNum(n)}
                        </Chip>
                      ))}
                    </div>
                  </Td>
                  <Td className="whitespace-nowrap text-[13px] text-muted">{fmtTime(j.created_at)}</Td>
                  <Td className="whitespace-nowrap pr-4 text-[13px] text-muted">{fmtDur((j.finished_at ?? now) - j.created_at)}</Td>
                </tr>
              );
            })}
            {jobs.length === 0 && !jobsQuery.error && !jobsQuery.isPending && <EmptyRow cols={7}>{state === "review" ? "当前没有需要确认的预览。" : filter.status || filter.kind || filter.q ? "没有符合筛选的任务" : "还没有任务，可新建一次性任务，或到「订阅」设置抓取来源。"}</EmptyRow>}
          </tbody>
        </Table>
      </Panel>
      <Pager page={page} size={50} total={jobsQuery.data?.total ?? 0} onPage={n=>setFilter("page",String(n))} />
      </>}
      <Sheet open={!!openId} onOpenChange={o => !o && setOpen(null)}>
        {!open && <SheetContent label={`任务 #${openId}`}><QueryNotice query={detail} label={`任务 #${openId}`} /><Button onClick={()=>setOpen(null)}>关闭</Button></SheetContent>}
        {open && (
          <SheetContent label={`任务 #${open.id}`} className="sm:max-w-3xl">
            <JobDetail key={open.id} job={open} now={now} onDeleted={() => setOpen(null)} />
          </SheetContent>
        )}
      </Sheet>
    </>
  );
}

function NewJob() {
  const meta = useMeta();
  const { data: libraries = [] } = useLibraries();
  const run = useRun();
  const [kind, setKind] = useState<Kind>("list");
  const [f, setF] = useState({ site: "jable", source: "", sort: "post_date", start_page: 1, end_page: 0, detail: true, urls: "", library_id: 1 });
  const set = (patch: Partial<typeof f>) => setF(prev => ({ ...prev, ...patch }));
  const site = meta.site(f.site);
  const allLibs = kind === "probe" || kind === "quality";

  const create = async () => {
    const body: Record<string, unknown> = { kind };
    if (kind === "list") Object.assign(body, { site: f.site, source: f.source, sort: f.sort, start_page: f.start_page || 1, end_page: f.end_page || 0, detail: f.detail });
    if (kind === "videos") Object.assign(body, { site: f.site, urls: f.urls });
    if (kind === "probe") body.site = f.site;
    if (kind !== "backfill" && f.library_id) body.library_id = f.library_id;
    const result = await run(() => api.post<{ id: number }>("/api/jobs", body), { success: r => `已创建任务 #${r.id}`, invalidate: [["jobs"], ["status"]] });
    if (result) navigate("jobs", {status: "active", job: String(result.id)});
  };

  const hint: Record<Kind, string> = {
    list: `一次性抓取某个列表并输出到所选的库。${site.hint ? site.hint + "。" : ""}同一番号已经在库里的只加一个源。要定时跟进更新，请新建订阅。`,
    videos: "抓取指定影片的详情并加入所选的库，比批量任务先执行。",
    backfill: "为所有还没有详情的影片排队抓详情，写入它们所在的各个库。",
    probe: "给库里的影片找备用源：按番号到所选站点逐部查找（每部一次请求），找到就挂成这部影片的另一个源，播放时原来的源不能用会自动换过去。某个站没有的影片，在「补源重查间隔」内不再重复查。",
    quality:
      "给还不知道画质的源认出分辨率：取播放地址、读一次播放列表（多码率的直接写着各档分辨率，Jable 这种单档的抽几个分片按码率估）。多线路的源每条线路各探一次，mp4 线路认不出、跳过。地址过期的要重新访问源站（详情页、播放页），按站点限速排队，影片多时要跑很久；平时抓详情、播放时已经会顺手探测（只请求 CDN），一般不用跑全库。",
  };

  return (
    <Panel title="新建一次性任务" actions={<Button size="sm" onClick={() => navigate("subscriptions")}>订阅来源</Button>}>
      <Segmented value={kind} onChange={setKind} options={KINDS} className="mb-4 flex-wrap" />
      <div className="flex flex-wrap items-end gap-3">
        {(kind === "list" || kind === "videos" || kind === "probe") && (
          <Field label={kind === "probe" ? "到哪个站点找" : "站点"} className="w-36">
            <Select value={f.site} onChange={e => set({ site: e.target.value, sort: meta.site(e.target.value).default_sort })}>
              {Object.entries(meta.sites).map(([k, m]) => (
                <option key={k} value={k}>
                  {m.label}
                </option>
              ))}
            </Select>
          </Field>
        )}
        {kind !== "backfill" && (
          <Field label={kind === "probe" ? "给哪个库的影片找" : kind === "quality" ? "探测哪个库的影片" : "输出库"} className="w-44">
            <Select value={f.library_id} onChange={e => set({ library_id: Number(e.target.value) })}>
              {allLibs && <option value={0}>{kind === "probe" || kind === "quality" ? "全部影片" : "全部库"}</option>}
              {libraries.map(l => (
                <option key={l.id} value={l.id}>
                  {l.name}
                </option>
              ))}
            </Select>
          </Field>
        )}
        {kind === "list" && (
          <>
            <Field label="列表地址（站点网址或路径）" className="min-w-[280px] flex-1">
              <Input value={f.source} onChange={e => set({ source: e.target.value })} list="job-presets" placeholder="站点上的列表路径，或直接粘贴列表页网址" />
              <datalist id="job-presets">
                {site.presets.map(p => (
                  <option key={p.source} value={p.source}>
                    {p.name}
                  </option>
                ))}
              </datalist>
            </Field>
            <Field label="排序" className="w-32">
              <Select value={f.sort} onChange={e => set({ sort: e.target.value })}>
                {Object.entries(site.sorts).map(([k, v]) => (
                  <option key={k} value={k}>
                    {v}
                  </option>
                ))}
              </Select>
            </Field>
            <Field label="起始页" className="w-20">
              <Input type="number" min={1} value={f.start_page} onChange={e => set({ start_page: Number(e.target.value) })} />
            </Field>
            <Field label="结束页（0 = 最后）" className="w-32">
              <Input type="number" min={0} value={f.end_page} onChange={e => set({ end_page: Number(e.target.value) })} />
            </Field>
            <Check checked={f.detail} onChange={v => set({ detail: v })} className="h-8">
              抓详情
            </Check>
          </>
        )}
        <Button variant="primary" onClick={create} disabled={run.busy}>
          {run.busy ? "正在提交…" : "创建任务"}
        </Button>
      </div>
      {kind === "videos" && (
        <Field label="影片网址或站内 key，每行一个（网址按域名认站点；只写 key 的用上面选的站点）" className="mt-3">
          <Textarea value={f.urls} onChange={e => set({ urls: e.target.value })} placeholder={"https://jable.tv/videos/ipzz-983/\nsone-001"} />
        </Field>
      )}
      <p className="mt-3 max-w-[90ch] text-[13px] leading-relaxed text-muted">{hint[kind]}</p>
    </Panel>
  );
}

const TASK_FILTERS: { value: "" | TaskStatus; label: string }[] = [
  { value: "", label: "全部" },
  { value: "failed", label: "失败" },
  { value: "pending", label: "待处理" },
  { value: "running", label: "运行中" },
  { value: "done", label: "完成" },
  { value: "gone", label: "下架" },
  { value: "cancelled", label: "已取消" },
];

function JobDetail({ job, now, onDeleted }: { job: Job; now: number; onDeleted: () => void }) {
  const run = useRun();
  const meta = useMeta();
  const [filter, setFilter] = useState<"" | TaskStatus>(job.tasks.failed ? "failed" : "");
  const [logTask, setLogTask] = useState<number | null>(null);
  const [section,setSection] = useState(job.kind==="prefix_crawl" ? "progress" : "tasks");
  const [page,setPage] = useState(1);
  const [target,setTarget] = useState("");
  const [targetSearch,setTargetSearch] = useState("");
  useEffect(()=>{const timer=setTimeout(()=>setTargetSearch(target),250);return ()=>clearTimeout(timer);},[target]);
  const [cancelSite, setCancelSite] = useState("*");
  const [cancelKind, setCancelKind] = useState("*");
  const taskQuery = useQuery({
    queryKey: ["tasks", job.id, filter, job.status,page,targetSearch],
    queryFn: ({ signal }) => api.get<Page<Task>>(`/api/jobs/${job.id}/tasks?status=${filter}&limit=100&paged=true&offset=${(page-1)*100}&q=${encodeURIComponent(targetSearch)}`, signal),
    enabled:section==="tasks",
    refetchInterval: job.status === "running" ? 3000 : false,
  });
  const tasks = taskQuery.data?.items ?? [];
  const [, stTone] = JOB_STATUS[job.status];
  const total = jobTotal(job);
  const act = (action: string, success: string) =>
    run(() => api.post(`/api/jobs/${job.id}/${action}`), { success, invalidate: [["jobs"], ["status"], ["tasks", job.id],["prefix-progress",job.id],["prefix-summary",job.id]] });
  const active = job.status === "running" || job.status === "paused";
  const pendingGroups = job.pending_groups ?? [];
  const cancelCount = pendingGroups.filter(g => (cancelSite === "*" || g.site === cancelSite) && (cancelKind === "*" || g.kind === cancelKind)).reduce((sum, g) => sum + g.count, 0);
  const cancelPending = async (body: {task_ids?: number[]; site?: string; kind?: string}, count: number, scope: string) => {
    if (!await ask(`取消${scope}？`, `预计取消 ${fmtNum(count)} 个当前待处理子任务。已完成结果和文件保留，正在执行的子任务继续完成。取消后仍可查看记录；以后新生成的任务不受影响。`, {confirmText: "确认取消", danger: true})) return;
    const result = await run(() => api.post<{cancelled: number}>(`/api/jobs/${job.id}/tasks/cancel-pending`, body), {
      success: r => r.cancelled ? `已取消 ${fmtNum(r.cancelled)} 个待处理子任务` : "没有可取消的待处理子任务，可能已开始执行或结束",
      invalidate: [["jobs"], ["status"], ["tasks", job.id],["prefix-progress",job.id],["prefix-summary",job.id]],
    });
    if (result) {
      setCancelSite("*");
      setCancelKind("*");
    }
  };

  return (
    <>
      <header className="flex flex-wrap items-center gap-2 border-b border-line px-5 py-3">
        <span className="text-muted">#{job.id}</span>
        <h3 className="min-w-0 flex-1 truncate font-semibold" title={job.name}>
          {job.name}
        </h3>
        <Chip tone={job.state.partial_failure ? "warn" : stTone}>{jobLabel(job)}</Chip>
        <SheetClose className="rounded p-1 text-muted hover:bg-panel-2 hover:text-ink" aria-label="关闭">
          <X className="size-4" />
        </SheetClose>
      </header>
      <div className="scroll-thin min-h-0 flex-1 space-y-5 overflow-y-auto px-5 py-4">
        <div className="flex flex-wrap gap-1.5">
          {job.kind.startsWith("metadata_") && <Button size="sm" variant="primary" onClick={() => navigate("maintenance", {
            tab: "metadata", job: String(job.id),
          })}>查看补全预览 / 结果</Button>}
          {job.kind.startsWith("maintenance_") && job.kind !== "maintenance_scan" && <Button size="sm" variant="primary" onClick={() => navigate("maintenance", {
            tab: "history", job: String(job.id),
          })}>
            {job.kind.includes("preview") ? "查看维护预览" : "查看维护结果"}
          </Button>}
          {job.status === "running" && (
            <Button size="sm" onClick={() => act("pause", "任务已暂停")}>
              <Pause />
              暂停此任务
            </Button>
          )}
          {job.status === "paused" && (
            <Button size="sm" variant="primary" onClick={() => act("resume", "任务已恢复")}>
              <Play />
              恢复此任务
            </Button>
          )}
          {(job.tasks.failed ?? 0) > 0 && (
            <Button size="sm" onClick={() => act("retry", "失败的子任务已重新排队")}>
              <RotateCw />
              重试失败的 {job.tasks.failed} 个
            </Button>
          )}
          {active ? (
            <Button
              size="sm"
              variant="danger"
              onClick={async () => {
                if (await ask(`取消任务 #${job.id}？`, "还没执行的子任务不再执行。", { confirmText: "取消任务", danger: true })) act("cancel", "任务已取消");
              }}
            >
              <XCircle />
              取消任务
            </Button>
          ) : (
            <Button
              size="sm"
              variant="danger"
              onClick={async () => {
                if (!(await ask(`删除任务 #${job.id}？`, "删掉任务和子任务的记录，已入库的影片和已生成的文件不受影响。", { confirmText: "删除", danger: true }))) return;
                const r = await run(() => api.del(`/api/jobs/${job.id}`), { success: "任务已删除", invalidate: [["jobs"]] });
                if (r) onDeleted();
              }}
            >
              <Trash2 />
              删除记录
            </Button>
          )}
        </div>
        {job.results && <p className="text-sm text-muted">{Object.entries(job.results).map(([k,n])=>`${({sources_added:"新增源",not_found:"未找到",added:"新加入",already_exists:"已存在",skipped:"跳过",removed:"移出",matched:"匹配影片",inapplicable:"不适用",processed:"已处理影片",queued:"已排队影片",merged_groups:"已整理组",skipped_groups:"跳过组"} as Record<string,string>)[k] ?? k} ${n}`).join(" · ")}</p>}
        {!!skippedGroups(job).length && (
          <div className="text-sm">
            <p className="text-warn">跳过 {skippedGroups(job).length} 组（预览后有变化），重新预览后再处理：</p>
            <ul className="mt-1 space-y-0.5 text-[13px] text-muted">
              {skippedGroups(job).map(g => <li key={g.group_id}>组 #{g.group_id}{g.code_key ? ` ${g.code_key}` : ""}：{g.reason}</li>)}
            </ul>
          </div>
        )}

        <div>
          <Progress value={total ? (jobFinished(job) * 100) / total : 0} />
          <p className="mt-1.5 text-[13px] text-muted">{progressText(job)}</p>
          {job.phase_detail && <p className="mt-2 text-sm text-muted">{job.phase_detail}</p>}
        </div>

        {job.state.child_job_id && <Button onClick={()=>navigate("jobs",{job:String(job.state.child_job_id)})}>查看后续处理任务 #{String(job.state.child_job_id)}</Button>}
        <TaskFilePreview job={job} />
        <KV
          items={[
            ["类型", kindName(job.kind)],
            ["创建", fmtTime(job.created_at)],
            ["开始执行", job.started_at ? fmtTime(job.started_at) : "-"],
            ["结束", job.finished_at ? fmtTime(job.finished_at) : "-"],
            ["耗时", fmtDur((job.finished_at ?? now) - (job.started_at ?? job.created_at))],
            ...(job.error ? ([["错误", <ErrorText key="e" msg={job.error} />]] as [string, ReactNode][]) : []),
          ]}
        />

        <Segmented value={section} onChange={setSection} options={[
          ...(job.kind==="prefix_crawl" ? [{value:"progress",label:"前缀进度"}] : []),
          {value:"tasks",label:"子任务"},
          ...(["crawl","incremental","prefix_crawl"].includes(job.kind) ? [{value:"results",label:"抓取结果"}] : []),
          {value:"logs",label:"执行日志"},
        ]} className="flex-wrap" />
        {section==="progress" && <PrefixProgress job={job} />}
        {section==="results" && <CrawlResults job={job} />}
        {section==="logs" && <>
          <Button size="sm" asChild><a href={routeHref("logs", {area: "task", job: String(job.id)})}>在日志页查看此任务</a></Button>
          <JobLogs key={`${job.id}-${logTask}`} job={job} taskId={logTask} onClear={() => setLogTask(null)} />
        </>}

        {section==="tasks" && <section>
          <div className="mb-2 flex flex-wrap items-center gap-2">
            <h4 className="text-sm font-semibold">子任务</h4>
            <Segmented size="sm" value={filter} onChange={v=>{setFilter(v);setPage(1);}} options={TASK_FILTERS} className="ml-auto flex-wrap" />
          </div>
          <Input value={target} onChange={e=>{setTarget(e.target.value);setPage(1);}} placeholder="搜影片目标或子任务 ID" aria-label="查找子任务" className="mb-2" />
          {active && !!pendingGroups.length && <div className="mb-3 space-y-2 rounded border border-line p-3">
            <p className="text-xs text-muted">取消当前待处理的抓取子任务，可按站点和类型限定范围（覆盖所有页）。</p>
            <div className="flex flex-wrap items-center gap-2">
              <Select value={cancelSite} onChange={e => setCancelSite(e.target.value)} aria-label="取消子任务的站点" className="w-36">
                <option value="*">全部站点</option>
                {[...new Set(pendingGroups.map(g => g.site))].map(site => <option key={site} value={site}>{site ? meta.label(site) : "不分站点"}</option>)}
              </Select>
              <Select value={cancelKind} onChange={e => setCancelKind(e.target.value)} aria-label="取消子任务的类型" className="w-36">
                <option value="*">全部抓取类型</option>
                {[...new Set(pendingGroups.map(g => g.kind))].map(kind => <option key={kind} value={kind}>{kindName(kind)}</option>)}
              </Select>
              <Button size="sm" variant="danger" disabled={run.busy || !cancelCount} onClick={() => cancelPending({...(cancelSite !== "*" ? {site: cancelSite} : {}), ...(cancelKind !== "*" ? {kind: cancelKind} : {})}, cancelCount, `${cancelSite === "*" ? "全部站点" : meta.label(cancelSite) || "不分站点"}的${cancelKind === "*" ? "待处理抓取子任务" : `待处理${kindName(cancelKind)}子任务`}`)}>取消待处理的 {fmtNum(cancelCount)} 个</Button>
            </div>
          </div>}
          <QueryNotice query={taskQuery} label="子任务" />
          <Table>
            <thead>
              <tr>
                <Th>ID</Th>
                <Th>目标</Th>
                <Th>状态</Th>
                <Th className="text-right">尝试</Th>
                <Th className="text-right">耗时</Th>
              </tr>
            </thead>
            <tbody>
              {tasks.map(t => (
                <tr key={t.id}>
                  <Td className="align-top text-muted">{t.id}<Button size="sm" variant="ghost" onClick={() => {setLogTask(t.id);setSection("logs");}}>日志</Button></Td>
                  <Td className="align-top">
                    <div className="text-xs text-muted">
                      {kindName(t.kind)}
                      {t.site ? ` · ${meta.label(t.site)}` : ""}
                    </div>
                    <Mono>{t.target}</Mono>
                    {t.last_error && (
                      <div className="mt-1 text-xs">
                        <ErrorText msg={t.last_error} />
                      </div>
                    )}
                  </Td>
                  <Td className="align-top">
                    <Chip tone={TASK_STATUS[t.status]?.[1]}>{TASK_STATUS[t.status]?.[0] ?? t.status}</Chip>
                    {t.status === "pending" && t.next_run_at > now && <div className="mt-1 text-xs text-muted">{fmtTime(t.next_run_at)} 重试</div>}
                    {active && t.status === "pending" && pendingGroups.some(g => g.kind === t.kind && g.site === (t.site ?? "")) && <Button size="sm" variant="ghost" disabled={run.busy} onClick={() => cancelPending({task_ids: [t.id]}, 1, `子任务 #${t.id}`)}>取消子任务</Button>}
                  </Td>
                  <Td className="text-right align-top">{t.attempts}</Td>
                  <Td className="whitespace-nowrap text-right align-top text-[13px] text-muted">{t.duration_ms != null ? `${(t.duration_ms / 1000).toFixed(1)}s` : ""}</Td>
                </tr>
              ))}
              {tasks.length === 0 && !taskQuery.error && !taskQuery.isPending && <EmptyRow cols={5}>没有{filter ? TASK_STATUS[filter][0] : ""}的子任务</EmptyRow>}
            </tbody>
          </Table>
          <Pager page={page} size={100} total={taskQuery.data?.total ?? 0} onPage={setPage} />
        </section>}
      </div>
    </>
  );
}
