"""失效下架：一个版本（普通版或 -U 版）的源全部失效、其他站也找不到同版本的源时，删掉它的文件并拉黑。

判定分两步，避免网络抖动、站点临时故障误删：
1. 候选（只看本地记录，不联网）：本版本每个能用的源（source_policy.eligible：站点启用、有启用的线路）都已连续失败
   至少「失效判定失败次数」（delist_min_failures，默认 3）次，或者源站已下架（status=gone）。只有停用站点的源不算失效。
   只看本版本自己的源：-U 版借普通版的源能播（edition_fallback），不算 -U 版有源。
2. 复核（后台子任务 delist_check，联网）：每个源（含源站曾报下架的，重新查）的每条启用线路取地址、读 CDN 首包，
   给足时间（CHECK_TIMEOUT）；都不行再到每个启用、能按番号找的站点找同版本（Engine.probe_video，不看补源负缓存）。
   - 任何一个能播：保留，记 kept。
   - 结果不确定（被拦截、本服务连接排队、找源超时或报错、阳性对照失败：这个站最近能播的几部现在也播不了）：
     找源时站点有这部但结构上播不了（errors.Unplayable：123av 分成多集、javmost 没有能用的线路）算「这个站没有」，不算不确定。
     不算失败，一小时后再查；不确定到「最多尝试次数」就放弃、保留。
   - 确定失败：第一次记下时间，隔「失效复核间隔」（delist_min_hours，默认 24 小时）再复核一次，还失败才下架。

下架（delist）：
- 先拉黑：collection_exclusions 加一行 library_id=0（任何库都不收，outputs 上的触发器兜底，归并、规则、订阅、
  补回、重写都写不回来），播放直接失败（Resolver 查 delistings），播放失败补源、补源任务都跳过。
- 再删文件：它在每个库里的 strm（外部整理库按内容找现在的位置），外部整理目录里它独占的影片目录（mdcng 刮的 nfo、
  图片、extrafanart、字幕）整个进回收区（.hls2strm-trash/日期/，放满 trash_days 天自动删）；和别的影片共用的目录
  只移走文件名属于它的文件，认不出归属的不动、记在结果里；之后删掉空出来的上级目录（番号目录、分类目录）。
  回收区里不放 strm，媒体库扫不到。自管库（没有外部整理目录）里本程序写的 strm、nfo、封面直接删。
- 最后删 outputs，记下删了哪些路径、原来在哪些库（恢复时放回）。影片和源的记录保留（以后可以恢复、查原因）。

恢复（restore）：删掉黑名单，清零它的源的连续失败，放回原来的库（strm 写回收件目录，mdcng 重新刮）。
回收区里的旧目录不自动搬回。

存量清理：candidates() 列出全部候选（预览，含每部会删的路径），确认后 request_check(stock=True) 排复核任务，
仍要过上面两次复核才会真正下架。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path

from curl_cffi import CurlError

from .codes import edition
from .errors import Blocked, Deferred, FetchError, NotFound, ParseError, PoolBusy
from .file_changes import guarded
from .parser import VideoGone
from .runtime import attempt_wait_state
from .sites import SITES, get_site
from .source_policy import eligible
from .trash import exclusive, inside, own_files, retire, stash_files
from .writer import OUTPUT_SUFFIXES, OutputWriter

log = logging.getLogger(__name__)

REASON = "失效下架"  # collection_exclusions.reason 的前缀，认出哪些黑名单是这里加的
CHECK_TIMEOUT = 60  # 复核时取地址、读清单、读首包各最多等几秒（播放时只等「单源 / 线路尝试时限」）；
# 要比连接排队时限（30 秒）、解题服务（60 秒）长，免得本服务自己排队被当成源失败
UNSURE_RETRY = 3600  # 复核结果不确定时多久后再查
CONTROL_SAMPLES = 3  # 阳性对照：判某个源失效前，先拿这个站最近播放成功过的几部影片试，有一部能播才算站点正常
SITE_ALIVE_CACHE = 600
PRIORITY = 0
PROBE_STATUS = {"found": "找到", "none": "没有", "failed": "查找失败", "timeout": "查找超时"}


def _edition_label(v: dict) -> str:
    return "-U 版" if edition(v["code"], v["uncensored"], v["maker"]) else "普通版"


def _brief(src: dict) -> str:
    return f"{SITES[src['site']].label if src['site'] in SITES else src['site']} {src['key']}"


# ---- 文件：规划与执行（同步，放线程里跑） ----

def plan_paths(writer: OutputWriter, lib: dict, slug: str, paths: list[Path]) -> tuple[list[dict], list[str]]:
    """这部片在库 lib 里（strm 现在在 paths）下架时要删的东西。返回 (条目, 认不出归属、不动的文件)。
    条目 action：trash_dir 整个目录进回收区；trash_files 共享目录里只移走这些文件；delete 直接删（收件目录、自管库）。
    files 都是绝对路径；trash_dir 列出目录里的全部文件。"""
    ext = writer.external_root(lib)
    entries: list[dict] = []
    kept: list[str] = []
    for p in dict.fromkeys(paths):
        versions = list(OutputWriter.own_versions(p, slug))
        if ext is not None and inside(p.parent, ext):
            d = p.parent
            own = frozenset(os.path.normcase(str(f)) for f in [p, *versions])
            if exclusive(d, own):
                files = sorted(str(Path(root) / name) for root, _, names in os.walk(d) for name in names)
                entries.append({"action": "trash_dir", "path": str(d), "files": files})
                continue
            mine, unknown = own_files(d, p.stem, frozenset(v.stem for v in versions))
            files = list(dict.fromkeys(str(f) for f in [p, *versions, *mine]))
            entries.append({"action": "trash_files", "path": str(d), "files": files})
            kept += [str(f) for f in unknown]
        else:
            files = [p, *versions]
            if ext is None:  # 自管库：本程序写的 nfo、封面一起删
                base = p.name.removesuffix(".strm")
                files += [f for s in OUTPUT_SUFFIXES[1:] if (f := p.with_name(base + s)).exists()]
            entries.append({"action": "delete", "path": str(p.parent), "files": [str(f) for f in dict.fromkeys(files)]})
    return entries, kept


def apply_plan(writer: OutputWriter, lib: dict, entries: list[dict], keep: frozenset[Path], days: int) -> list[dict]:
    """按 plan_paths 的条目删文件，返回实际做了什么 [{action, path, to}]（to：回收区里的位置，直接删的为空）。
    strm 不进回收区（回收区里有 strm 媒体库会当成影片），直接删。"""
    ext = writer.external_root(lib)
    done: list[dict] = []

    def unlink(f: Path) -> None:
        try:
            f.unlink()
            done.append({"action": "delete", "path": str(f), "to": ""})
        except FileNotFoundError:
            pass

    for e in entries:
        files = [Path(f) for f in e["files"]]
        if e["action"] == "delete":
            for f in files:
                unlink(f)
            writer.remove_empty_dirs(Path(e["path"]), keep)
            continue
        for f in files:
            if f.suffix.lower() == ".strm":
                unlink(f)
        d = Path(e["path"])
        if e["action"] == "trash_dir":
            moved = retire(d, ext, days)
            if moved is not None:
                done.append({"action": "trash_dir", "path": str(d), "to": "" if days <= 0 else str(moved)})
                continue
            if not d.exists():
                continue
            # 规划之后目录里又多了别的影片文件：退回只移走属于它的
            stem = next((f.stem for f in files if f.suffix.lower() == ".strm"), "")
            files = own_files(d, stem)[0] if stem else []
        rest = [f for f in files if f.suffix.lower() != ".strm"]
        done += [{"action": "trash_file", "path": a, "to": b} for a, b in stash_files(rest, ext, days)]
    return done


def leftovers(entries: list[dict]) -> list[str]:
    """执行后还在磁盘上的：trash_dir 的目录、其他条目的文件（残留检查用）。"""
    out = []
    for e in entries:
        if e["action"] == "trash_dir":
            if os.path.lexists(e["path"]):
                out.append(e["path"])
        else:
            out += [f for f in e["files"] if os.path.lexists(f)]
    return out


class Delister:
    def __init__(self, engine) -> None:
        self.e = engine
        self.db = engine.db
        self.file_changes = engine.file_changes
        self._alive: dict[str, tuple[float, bool]] = {}

    @property
    def settings(self):
        return self.e.store.current

    # ---- 候选（只看本地记录） ----

    def judge(self, sources: list[dict], lines: dict[int, list[dict]]) -> dict | None:
        """本版本自己的源是不是都失效了：能用的源每个都连续失败到阈值，或者源站已下架。返回证据，不是候选返回 None。"""
        s = self.settings
        usable = [x for x in sources if eligible(x, s, lines.get(x["id"], []))]
        gone = [x for x in sources if x["status"] == "gone" and x["site"] in SITES]
        if not usable and not gone:
            return None  # 只有停用站点、停用线路的源：不是失效，是没开
        if any(x["fail_streak"] < s.delist_min_failures for x in usable):
            return None
        return {"sources": [{"id": x["id"], "site": x["site"], "key": x["key"], "status": x["status"],
                             "fail_streak": x["fail_streak"], "last_fail_at": x["last_fail_at"],
                             "last_ok_at": x["last_ok_at"], "error": x["last_error"]} for x in usable + gone]}

    async def evaluate(self, v: dict) -> dict | None:
        if v["status"] == "removed" or await self.db.collection_blocked(v["id"]):
            return None
        sources = await self.db.get_sources(v["id"])
        lines = await self.db.lines_for([x["id"] for x in sources])
        return self.judge(sources, lines)

    async def candidates(self, *, files: bool = False) -> list[dict]:
        """全部候选（存量预览）：没下架、没拉黑、在输出库里的影片。files：顺便列出每部现在会删的路径（读磁盘，
        按数据库记录的 strm 位置；执行时还会按内容重新找一遍）。"""
        n = self.settings.delist_min_failures
        ids = [r["video_id"] for r in await self.db._all(
            """SELECT DISTINCT video_id FROM sources WHERE (status='active' AND fail_streak>=?) OR status='gone'
               ORDER BY video_id""", (n,), bulk=True)]
        out = []
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            marks = ",".join("?" * len(chunk))
            videos = {r["id"]: dict(r) for r in await self.db._all(
                f"""SELECT id, slug, code, code_key, uncensored, maker, title, status FROM videos v WHERE id IN ({marks})
                    AND status!='removed' AND EXISTS(SELECT 1 FROM outputs o WHERE o.video_id=v.id)
                    AND NOT EXISTS(SELECT 1 FROM collection_exclusions e WHERE e.video_id=v.id AND e.library_id=0)""",
                chunk, bulk=True)}
            if not videos:
                continue
            groups = await self.db.sources_for(list(videos))
            lines = await self.db.lines_for([x["id"] for g in groups.values() for x in g])
            outputs: dict[int, list[dict]] = {}
            for r in await self.db._all(
                    f"""SELECT o.video_id, o.library_id, o.strm_path, l.name FROM outputs o JOIN libraries l ON l.id=o.library_id
                        WHERE o.video_id IN ({','.join('?' * len(videos))}) ORDER BY o.library_id""", list(videos), bulk=True):
                outputs.setdefault(r["video_id"], []).append(dict(r))
            for vid, v in videos.items():
                if (evidence := self.judge(groups.get(vid, []), lines)) is None:
                    continue
                out.append({"video_id": vid, "slug": v["slug"], "code": v["code"], "title": v["title"],
                            "edition": _edition_label(v), **evidence,
                            "libraries": [{"library_id": o["library_id"], "name": o["name"], "strm": o["strm_path"]}
                                          for o in outputs.get(vid, [])]})
        if files:
            await asyncio.to_thread(self._attach_plans, out)
        return out

    def _attach_plans(self, items: list[dict]) -> None:
        for item in items:
            for o in item["libraries"]:
                lib = self.e.libs.get(o["library_id"])
                if lib is None or not o["strm"] or not os.path.isfile(o["strm"]):
                    o["entries"], o["kept"], o["missing"] = [], [], bool(o["strm"])
                    continue
                o["entries"], o["kept"] = plan_paths(self.e.writer, lib, item["slug"], [Path(o["strm"])])
                o["missing"] = False

    # ---- 排复核 ----

    async def on_play_failure(self, slug: str) -> None:
        """播放失败后（PlaybackSelection.repair，每部每小时最多一次）：开了自动下架、而且是候选，就排复核。"""
        if not self.settings.delist_auto:
            return
        v = await self.db.get_video(slug)
        if v is None or await self.db.is_delisted(v["id"]) or await self.evaluate(v) is None:
            return
        await self.request_check([v["id"]])

    async def request_check(self, video_ids: list[int], *, stock: bool = False) -> int | None:
        """给这些影片排失效复核，返回任务 id（都已经在复核或已经下架时返回 None）。
        stock：存量清理（你在页面上确认的）；否则是播放失败触发的，并进正在跑的自动复核任务。"""
        ids = []
        for vid in dict.fromkeys(video_ids):
            if await self.db.is_delisted(vid) or await self.db._one(
                    "SELECT 1 FROM tasks WHERE kind='delist_check' AND target=? AND status IN ('pending','running')",
                    (str(vid),)):
                continue
            ids.append(vid)
        if not ids:
            return None
        job = None
        if not stock:
            row = await self.db._one("""SELECT id FROM jobs WHERE kind='delist' AND status='running'
                                        AND json_extract(params,'$.auto') ORDER BY id DESC LIMIT 1""")
            job = row["id"] if row else None
        if job is None:
            name = f"失效复核（存量）：{len(ids)} 部" if stock else "失效复核（播放失败触发）"
            job = await self.db.create_job("delist", name, {"auto": not stock, "count": len(ids)})
        t = int(time.time())
        await self.db._write_many(
            """INSERT INTO delistings(video_id, state, job_id, created_at) VALUES(?, 'checking', ?, ?)
               ON CONFLICT(video_id) DO UPDATE SET state='checking', job_id=excluded.job_id,
                 checks=CASE WHEN state='checking' THEN checks ELSE 0 END,
                 first_failed_at=CASE WHEN state='checking' THEN first_failed_at ELSE NULL END
               WHERE state!='delisted'""",
            [(vid, job, t) for vid in ids])
        await self.db.add_tasks(job, "delist_check", ids, PRIORITY)
        log.info("失效复核：排了 %d 部（任务 #%d%s）", len(ids), job, "，存量清理" if stock else "，播放失败触发")
        self.e.notify()
        return job

    # ---- 复核（联网） ----

    async def _site_alive(self, site: str, exclude: int) -> bool:
        """阳性对照：这个站现在还能不能播别的影片。拿最近播放成功过的几部（db.health_samples）按同样的方法复核，
        有一部能播就算站点正常；都不行（CDN 整体 403、整站被挡、本服务出口有问题）就不判任何一部失效。结果缓存几分钟。"""
        cached = self._alive.get(site)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        alive = False
        for src in await self.db.health_samples(site, None, CONTROL_SAMPLES + 1):
            if src["video_id"] == exclude:
                continue
            v = await self.db.get_video_by_id(src["video_id"])
            if v is not None and (await self._try_source(v, src))[0] == "ok":
                alive = True
                break
        self._alive[site] = (time.monotonic() + SITE_ALIVE_CACHE, alive)
        if not alive:
            log.info("失效复核：%s 最近能播的影片现在也播不了，可能是站点故障，这次不判失效", SITES[site].label)
        return alive

    async def _probe(self, r) -> None:
        await asyncio.wait_for(self.e.resolver.selection._probe(r, None, CHECK_TIMEOUT), CHECK_TIMEOUT * 3)

    async def _try_source(self, v: dict, src: dict) -> tuple[str, str]:
        """真去取一次这个源的地址、读 CDN 首包（多线路的每条启用线路都试）。返回 (ok / dead / unsure, 说明)。
        不改失败记录；本服务自己排队超时（连接额度、限速）算不确定。"""
        resolver = self.e.resolver
        site = get_site(src["site"])
        label = _brief(src)
        wait_state: dict = {}
        token = attempt_wait_state.set(wait_state)
        try:
            if site.multi_line:
                lines = await self.db.get_lines(src["id"])
                if not lines or src["status"] == "gone":
                    await asyncio.wait_for(resolver._refresh_detail(v, src, site), CHECK_TIMEOUT)
                    lines = await self.db.get_lines(src["id"])
                ranked = resolver.rank_lines(site, lines)
                if not ranked:
                    return "dead", f"{label}：没有启用、支持的线路"
                errors = []
                for ln in ranked:
                    try:
                        r = await asyncio.wait_for(resolver.line_stream(v, src, ln), CHECK_TIMEOUT)
                        await self._probe(r)
                    except (Blocked, PoolBusy, NotFound, VideoGone):
                        raise
                    except TimeoutError:
                        if wait_state.get("local_timeout"):
                            raise
                        errors.append(f"{ln['line']}：超时")
                        continue
                    except (FetchError, ParseError, OSError, CurlError, ValueError, KeyError) as e:
                        errors.append(f"{ln['line']}：{str(e) or type(e).__name__}")
                        continue
                    return "ok", f"{label} 线路 {ln['line']} 能播"
                return "dead", f"{label}：" + "；".join(errors)
            r = await asyncio.wait_for(resolver._ensure(v, src, 60, stale=src["stream_url"] if src["status"] == "gone" else None),
                                       CHECK_TIMEOUT)
            try:
                await self._probe(r)
            except (FetchError, ParseError, TimeoutError, OSError, CurlError):
                # 缓存的地址可能过期了：强制换新再读一次
                r = await asyncio.wait_for(resolver._ensure(v, src, 60, stale=r.url), CHECK_TIMEOUT)
                await self._probe(r)
            return "ok", f"{label} 能播"
        except Blocked as e:
            return "unsure", f"{label}：站点拦截中（{e}）"
        except PoolBusy:
            return "unsure", f"{label}：本服务连接排队超时"
        except (NotFound, VideoGone) as e:
            return "dead", f"{label}：源站页面不存在（{e}）"
        except TimeoutError:
            if wait_state.get("local_timeout"):
                return "unsure", f"{label}：本服务排队等待超时"
            return "dead", f"{label}：超过 {CHECK_TIMEOUT} 秒没有响应"
        except (FetchError, ParseError, OSError, CurlError, ValueError, KeyError) as e:
            return "dead", f"{label}：{str(e) or type(e).__name__}"
        finally:
            attempt_wait_state.reset(token)

    async def verify_source(self, v: dict, src: dict) -> tuple[str, str]:
        """复核一个源：能播就清掉它的连续失败；失败时先做阳性对照（这个站别的影片能不能播），站点有问题就算不确定。"""
        state, message = await self._try_source(v, src)
        if state == "ok":
            await self.db.source_ok(src["id"])
            return state, message
        if state == "unsure":
            return state, message
        await self.db.source_failed(src["id"], f"失效复核：{message}")
        if not await self._site_alive(src["site"], v["id"]):
            return "unsure", f"{message}（这个站最近能播的影片现在也播不了，可能是站点故障）"
        return "dead", message

    async def _verify_all(self, v: dict, skip: set[int]) -> tuple[bool, list[str], list[str]]:
        """复核本版本的源（skip 里的已经查过）：能用的源，和源站曾报下架的源（重新查一次，可能又上架了）。
        返回 (有能播的, 失败说明, 不确定说明)。"""
        sources = await self.db.get_sources(v["id"])
        lines = await self.db.lines_for([x["id"] for x in sources])
        dead, unsure = [], []
        for src in sources:
            if src["id"] in skip:
                continue
            skip.add(src["id"])
            check = {**src, "status": "active"} if src["status"] == "gone" else src
            if not eligible(check, self.settings, lines.get(src["id"], [])):
                continue
            state, message = await self.verify_source(v, src)
            if state == "ok":
                return True, dead, unsure
            (dead if state == "dead" else unsure).append(message)
        return False, dead, unsure

    async def do_check(self, job: dict, task: dict) -> dict:
        vid = int(task["target"])
        v = await self.db.get_video_by_id(vid)
        if v is None or await self.db.is_delisted(vid):
            return {"skipped": 1}
        if v["status"] == "removed" or await self.db.collection_blocked(vid):
            await self._set(vid, state="kept", reason="已经删源下架或禁收，不用再判")
            return {"skipped": 1}
        checked: set[int] = set()
        ok, dead, unsure = await self._verify_all(v, checked)
        notes = []
        if not ok and not unsure:
            _, results = await self.e.probe_video(v["slug"])
            notes = [f"{r['label']} {PROBE_STATUS.get(r['status'], r['status'])}" for r in results]
            unsure += [f"到 {r['label']} 找同版本：{PROBE_STATUS[r['status']]}（{r.get('error', '')}）"
                       for r in results if r["status"] in ("failed", "timeout")]
            if any(r["status"] == "found" for r in results):
                ok, more_dead, more_unsure = await self._verify_all(await self.db.get_video_by_id(vid) or v, checked)
                dead += more_dead
                unsure += more_unsure
        evidence = {"dead": dead, "unsure": unsure, "lookup": notes}
        if ok:
            await self._set(vid, state="kept", reason="复核时有能播的源", evidence=evidence, checked=True)
            log.info("失效复核 %s：有能播的源，保留", v["slug"])
            return {"kept": 1}
        if not dead and not unsure:
            await self._set(vid, state="kept", reason="没有能复核的源（站点或线路都停用了），不算失效", evidence=evidence,
                            checked=True)
            return {"kept": 1}
        if unsure:
            if task["attempts"] >= self.settings.max_attempts:
                await self._set(vid, state="kept", reason="多次复核结果都不确定，保留", evidence=evidence, checked=True)
                log.info("失效复核 %s：多次结果不确定，保留：%s", v["slug"], "；".join(unsure))
                return {"kept": 1}
            await self._set(vid, evidence=evidence)
            raise Deferred("结果不确定，一小时后再查：" + "；".join(unsure), time.time() + UNSURE_RETRY, count=True)
        row = await self.db._one("SELECT * FROM delistings WHERE video_id=?", (vid,))
        t = int(time.time())
        first = (row["first_failed_at"] if row and row["first_failed_at"] else None) or t
        checks = (row["checks"] if row else 0) + 1
        hours = self.settings.delist_min_hours
        await self._set(vid, state="checking", evidence=evidence, checks=checks, first_failed_at=first, checked=True)
        if checks < 2 or t - first < hours * 3600:
            until = max(first + hours * 3600, t + 60)
            log.info("失效复核 %s：第 %d 次复核没有能播的源，%d 小时后再复核：%s", v["slug"], checks, hours, "；".join(dead))
            raise Deferred(f"第 {checks} 次复核没有能播的源，到时间再复核一次", until)
        reason = f"{_edition_label(v)}的源复核 {checks} 次都不能播（相隔 {(t - first) // 3600} 小时），其他站也没有同版本"
        removed = await self.delist(v, job["id"], reason, evidence)
        return {"delisted": 1, "removed": len(removed)}

    async def _set(self, vid: int, *, state: str | None = None, reason: str | None = None, evidence: dict | None = None,
                   checks: int | None = None, first_failed_at: int | None = None, checked: bool = False) -> None:
        sets, params = [], []
        for col, value in (("state", state), ("reason", reason), ("checks", checks), ("first_failed_at", first_failed_at)):
            if value is not None:
                sets.append(f"{col}=?")
                params.append(value)
        if evidence is not None:
            sets.append("evidence=?")
            params.append(json.dumps(evidence, ensure_ascii=False))
        if checked:
            sets.append("checked_at=?")
            params.append(int(time.time()))
        if sets:
            await self.db._write(f"UPDATE delistings SET {', '.join(sets)} WHERE video_id=?", (*params, vid))

    # ---- 下架、恢复 ----

    @guarded
    async def delist(self, v: dict, job_id: int, reason: str, evidence: dict) -> list[dict]:
        """拉黑并删掉这部片在各库里的文件（见模块说明）。返回删了什么。"""
        vid = v["id"]
        async with self.e._output_locks.setdefault(vid, asyncio.Lock()):
            outputs = await self.db.get_outputs(vid)
            for out in outputs:
                if (lib := self.e.libs.get(out["library_id"])) and lib.get("operation_pending"):
                    raise ValueError(f"「{lib['name']}」有待处理的库变更，先完成或重新预览该变更")
            t = int(time.time())
            await self.db._write("INSERT OR IGNORE INTO collection_exclusions VALUES(?,?,?,?,?)",
                                 (vid, 0, job_id, f"{REASON}：{reason}"[:500], t))
            keep, days = self.e.keep_dirs(), self.settings.trash_days
            removed: list[dict] = []
            left: list[str] = []
            for out in outputs:
                lib = self.e.libs.get(out["library_id"])
                if lib is not None:
                    paths = [Path(p) for p in await self.e.strm.paths_of(lib, vid, out["strm_path"])]
                    entries, kept = await asyncio.to_thread(plan_paths, self.e.writer, lib, v["slug"], paths)
                    done = await asyncio.to_thread(apply_plan, self.e.writer, lib, entries, keep, days)
                    removed += [{"library": lib["name"], **x} for x in done]
                    removed += [{"library": lib["name"], "action": "kept", "path": f, "to": ""} for f in kept]
                    left += await asyncio.to_thread(leftovers, entries)
                    self.e.strm.forget(lib, vid)
                await self.db.delete_output(vid, out["library_id"])
            evidence = {**evidence, "leftovers": left}
            await self.db._write(
                """INSERT INTO delistings(video_id, state, job_id, reason, evidence, removed, libraries, created_at, delisted_at)
                   VALUES(?, 'delisted', ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(video_id) DO UPDATE SET state='delisted', job_id=excluded.job_id, reason=excluded.reason,
                     evidence=excluded.evidence, removed=excluded.removed, libraries=excluded.libraries,
                     delisted_at=excluded.delisted_at, restored_at=NULL""",
                (vid, job_id, reason, json.dumps(evidence, ensure_ascii=False), json.dumps(removed, ensure_ascii=False),
                 json.dumps([[o["library_id"], o["via"]] for o in outputs]), t, t))
        self.e._settle_wanted = True  # 同番号的另一版本可能因此不再被「按番号排除」挡着
        trashed = sum(x["action"] in ("trash_dir", "trash_file") for x in removed)
        log.info("失效下架 %s：%s；移出%s，%d 项进回收区、%d 个文件删除%s", v["slug"], reason,
                 "「" + "」「".join(o["library_name"] for o in outputs) + "」" if outputs else "（本来不在输出库里）",
                 trashed, sum(x["action"] == "delete" for x in removed),
                 f"；残留 {len(left)} 项：{'、'.join(left[:5])}" if left else "")
        return removed

    @guarded
    async def restore(self, video_id: int) -> int:
        """移出黑名单：放回下架前所在的库（strm 写回收件目录，外部工具重新整理）。返回放回了几个库。"""
        row = await self.db._one("SELECT * FROM delistings WHERE video_id=?", (video_id,))
        if row is None or row["state"] != "delisted":
            raise ValueError("这部影片不在失效下架的黑名单里")
        v = await self.db.get_video_by_id(video_id)
        async with self.db._tx():
            await self.db.conn.execute("DELETE FROM collection_exclusions WHERE video_id=? AND library_id=0 AND reason LIKE ?",
                                       (video_id, REASON + "%"))
            await self.db.conn.execute("UPDATE sources SET fail_streak=0 WHERE video_id=?", (video_id,))
            await self.db.conn.execute("""UPDATE delistings SET state='restored', restored_at=?, checks=0,
                                          first_failed_at=NULL WHERE video_id=?""", (int(time.time()), video_id))
        n = 0
        for lib_id, via in json.loads(row["libraries"] or "[]"):
            lib = self.e.libs.get(lib_id)
            if v is None or lib is None or await self.db.collection_blocked(video_id, lib_id) \
                    or await self.e.excluded_from(video_id, lib):
                continue
            await self.db.ensure_output(video_id, lib_id, via=via)
            await self.e._output_one(v, lib_id, cover=False)
            n += 1
        self.e._settle_wanted = True
        log.info("失效下架 %s 移出黑名单，放回 %d 个库", v["slug"] if v else video_id, n)
        return n

    async def records(self, state: str = "", offset: int = 0, limit: int = 50) -> dict:
        cond, params = ("WHERE d.state=?", [state]) if state else ("", [])
        rows = await self.db._all(
            f"""SELECT d.*, v.slug, v.code, v.title, v.uncensored, v.maker FROM delistings d JOIN videos v ON v.id=d.video_id
                {cond} ORDER BY COALESCE(d.delisted_at, d.checked_at, d.created_at) DESC, d.video_id DESC LIMIT ? OFFSET ?""",
            (*params, limit, offset))
        counts = {r["state"]: r["n"] for r in await self.db._all("SELECT state, COUNT(*) AS n FROM delistings GROUP BY state")}
        items = []
        for r in rows:
            d = dict(r)
            for k in ("evidence", "removed", "libraries"):
                d[k] = json.loads(d[k] or ("{}" if k == "evidence" else "[]"))
            d["edition"] = _edition_label(d)
            items.append(d)
        return {"items": items, "counts": counts, "total": counts.get(state, 0) if state else sum(counts.values())}
