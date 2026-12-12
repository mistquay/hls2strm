"""失效下架：候选判定、两次复核、只删失效版本、拉黑后不再写出、回收区、播放时快速失败、恢复。"""

import asyncio
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hls2strm.delist import apply_plan, plan_paths
from hls2strm.errors import Deferred, FetchError, NotFound, Unplayable
from hls2strm.observability import Metrics
from hls2strm.play import Resolved, Resolver
from hls2strm.sites import SITES, SourceDetail
from hls2strm.trash import TRASH_DIR

from .conftest import FakeFetcher
from .test_auth import _client
from .test_edition_excludes import save_editions, scrape as scrape_flat, setup as edition_setup, strm_codes
from .test_engine import build, wait_job


async def seed(db, store, key, code, uncensored=False, site="jable"):
    detail = SourceDetail(key=key, code=code, title=key, uncensored=uncensored,
                          stream_url=f"https://cdn.invalid/{key}.m3u8", stream_expires=int(time.time()) + 14400)
    return await db.upsert_detail(site, detail, key, store.current.site_rank)


async def fail(db, vid, n, *, ago=0):
    await db._write("UPDATE sources SET fail_streak=?, last_fail_at=?, last_error='模拟失败' WHERE video_id=?",
                    (n, int(time.time()) - ago, vid))


def mdcng(inbox: Path, mdc: Path, slug: str, folder: str) -> Path:
    """模拟 mdcng2：收件目录里这部片的 strm 搬进 前缀/番号-破解/番号-破解.strm，配上不带前缀的图片、nfo、extrafanart。"""
    [src] = [p for p in inbox.rglob("*.strm") if p.stem.lower() == slug]
    d = mdc / folder.split("-")[0] / folder
    (d / "extrafanart").mkdir(parents=True)
    for name in (f"{folder}.nfo", "poster.jpg", "fanart.jpg", "thumb.jpg", f"{folder}.zh.srt"):
        (d / name).write_text("mdc", encoding="utf-8")
    (d / "extrafanart" / "fanart1.jpg").write_text("mdc", encoding="utf-8")
    target = d / f"{folder}.strm"
    src.rename(target)
    return target


async def setup(make_store, boot, tmp_path):
    """「全部」(1，自管库) 和「破解」(外部整理库) 都收 ABC-001-U；ABC-002-U 只在「破解」。两部都被 mdcng 整理过。
    普通版 ABC-001 在「全部」。"""
    db, store = await make_store()
    await store.update({"download_cover": False, "quality_capture": False, "relocate_scraped": False,
                        "play_discover": False, "delist_auto": True})
    normal = await seed(db, store, "abc-001", "ABC-001")
    u = await seed(db, store, "abc-001-u", "ABC-001", uncensored=True)
    other = await seed(db, store, "abc-002-u", "ABC-002", uncensored=True)
    engine = build(db, store, boot, FakeFetcher("", {}))
    await engine.start()
    mdc = tmp_path / "mdc"
    mdc.mkdir()
    crack = (await engine.create_library("破解", "u", external_dir=str(mdc)))["id"]
    await engine.add_to_library([normal, u], 1)
    await engine.add_to_library([u, other], crack)
    mdcng(store.output_dir / "u", mdc, "abc-001-u", "ABC-001-破解")
    mdcng(store.output_dir / "u", mdc, "abc-002-u", "ABC-002-破解")
    await engine.strm.locate(engine._library(crack))
    return db, store, engine, normal, u, other, crack, mdc


def test_judge_counts_only_own_failing_sources(make_store, boot, tmp_path):
    """候选：本版本每个能用的源都连续失败到阈值；普通版的源不算 -U 版有源；只有停用站点的源不算失效。"""
    async def run():
        db, store, engine, normal, u, other, crack, mdc = await setup(make_store, boot, tmp_path)
        try:
            d = engine.delister
            await fail(db, u, 2)
            assert await d.evaluate(await db.get_video_by_id(u)) is None  # 2 < 3
            await fail(db, u, 3)
            ev = await d.evaluate(await db.get_video_by_id(u))
            assert ev and [s["fail_streak"] for s in ev["sources"]] == [3]
            # 普通版好好的也不影响 -U 版成为候选（不借普通版的源）
            assert (await db.get_sources(normal))[0]["fail_streak"] == 0
            # 加一个还能用（没失败）的同版本源：不是候选
            await db.upsert_detail("missav", SourceDetail(key="abc-001-uncensored-leak", code="ABC-001", title="x",
                                                          uncensored=True), "abc-001-u", store.current.site_rank, video_id=u)
            assert await d.evaluate(await db.get_video_by_id(u)) is None
            # 那个站停用了：只剩失败的 jable 源，又是候选
            await store.update({"sites": {"missav": {"enabled": False}}})
            assert await d.evaluate(await db.get_video_by_id(u))
            # 只有停用站点的源：不是失效
            await store.update({"sites": {"jable": {"enabled": False}}})
            assert await d.evaluate(await db.get_video_by_id(u)) is None
            await store.update({"sites": {"jable": {"enabled": True}}})
            items = await d.candidates(files=True)
            assert [i["slug"] for i in items] == ["abc-001-u"]
            libs = {o["name"]: o for o in items[0]["libraries"]}
            assert set(libs) == {"全部", "破解"}
            [entry] = libs["破解"]["entries"]
            assert entry["action"] == "trash_dir" and entry["path"].endswith("ABC-001-破解")
            assert any(f.endswith("poster.jpg") for f in entry["files"]) and any("extrafanart" in f for f in entry["files"])
            # 预览只读：文件都在
            assert (mdc / "ABC" / "ABC-001-破解" / "poster.jpg").exists()
        finally:
            await engine.stop()
    asyncio.run(run())


def test_two_checks_then_delist_only_that_version(make_store, boot, tmp_path, monkeypatch):
    """第一次复核失败只记下来、隔「失效复核间隔」再查；第二次还失败才下架：只删这个版本，进回收区、空目录清掉、拉黑。"""
    async def run():
        db, store, engine, normal, u, other, crack, mdc = await setup(make_store, boot, tmp_path)
        try:
            d = engine.delister
            verified = []

            async def dead(v, src):
                verified.append(v["slug"])
                return "dead", f"{src['key']}：模拟取不到"

            async def nothing(slug):
                return await db.get_video(slug), [{"site": "missav", "label": "MissAV", "status": "none", "found": 0}]
            monkeypatch.setattr(d, "verify_source", dead)
            monkeypatch.setattr(engine, "probe_video", nothing)
            await fail(db, u, 3)
            await store.update({"delist_auto": False})
            job = await d.request_check([u], stock=True)
            await asyncio.sleep(0.3)
            [task] = await db.list_tasks(job)
            assert task["status"] == "pending" and task["next_run_at"] > time.time() + 23 * 3600, task
            row = await db._one("SELECT * FROM delistings WHERE video_id=?", (u,))
            assert row["state"] == "checking" and row["checks"] == 1
            assert (mdc / "ABC" / "ABC-001-破解").exists(), "第一次复核失败不删"
            assert await db.get_output(u, crack)
            # 时间到了：再复核一次
            await db._write("UPDATE delistings SET first_failed_at=? WHERE video_id=?", (int(time.time()) - 25 * 3600, u))
            await db._write("UPDATE tasks SET next_run_at=0 WHERE id=?", (task["id"],))
            engine.notify()
            done = await wait_job(db, job)
            assert done["status"] == "done", await db.list_tasks(job)
            assert verified == ["abc-001-u", "abc-001-u"]
            row = await db._one("SELECT * FROM delistings WHERE video_id=?", (u,))
            assert row["state"] == "delisted" and "复核 2 次" in row["reason"]
            removed = json.loads(row["removed"])
            assert [o for o in await db.get_outputs(u)] == []
            assert json.loads(row["libraries"]) == [[1, "job"], [crack, "job"]]
            # 整个版本目录进回收区（nfo、图片、字幕、extrafanart），空出来的前缀目录 ABC 不删（还有 ABC-002-破解）
            assert not (mdc / "ABC" / "ABC-001-破解").exists()
            [trashed] = list((mdc / TRASH_DIR).rglob("ABC-001-破解"))
            assert {p.name for p in trashed.rglob("*")} == {"ABC-001-破解.nfo", "poster.jpg", "fanart.jpg", "thumb.jpg",
                                                            "ABC-001-破解.zh.srt", "extrafanart", "fanart1.jpg"}
            assert not list((mdc / TRASH_DIR).rglob("*.strm")), "回收区里不放 strm"
            assert (mdc / "ABC" / "ABC-002-破解" / "ABC-002-破解.strm").exists(), "别的影片不动"
            # 自管库「全部」里 -U 版的文件删了，普通版不动
            assert "ABC-001-U" not in strm_codes(store.output_dir / "全部")
            assert (await db.get_output(normal, 1))["strm_path"]
            assert any(x["action"] == "trash_dir" for x in removed) and any(x["action"] == "delete" for x in removed)
            assert json.loads(row["evidence"])["leftovers"] == []
            # 拉黑：黑名单在，影片和源的记录保留
            assert await db.collection_blocked(u)
            assert await db.get_sources(u)
        finally:
            await engine.stop()
    asyncio.run(run())


def test_blacklist_blocks_every_write_back(make_store, boot, tmp_path):
    """下架后：手动加入、写出、补回、归并、新抓到同版本的源、播放失败补源都不会把它加回来。"""
    async def run():
        db, store, engine, normal, u, other, crack, mdc = await setup(make_store, boot, tmp_path)
        try:
            v = await db.get_video_by_id(u)
            await engine.delister.delist(v, 0, "测试", {})
            assert await engine.add_to_library([u], crack) == 0
            await db.ensure_output(u, crack)  # 触发器挡住
            assert await db.get_output(u, crack) is None
            await engine._output_one(v, crack, cover=False, old_strm="", settle=True)
            assert await engine.restore_lost(v, engine._library(crack), force=True) != "written"
            await engine.settle()
            # 别的站又抓到了同版本：挂上源也不进库
            await db.upsert_detail("missav", SourceDetail(key="abc-001-uncensored-leak", code="ABC-001", title="x",
                                                          uncensored=True), "abc-001-u", store.current.site_rank)
            await engine.apply_rules(await db.get_video_by_id(u))
            assert await db.get_outputs(u) == []
            assert "ABC-001-U" not in strm_codes(store.output_dir / "u") | strm_codes(store.output_dir / "全部")
            assert not list(mdc.rglob("ABC-001-破解.strm"))
            # 播放失败补源、补源任务都跳过
            n = len(await db.list_jobs()) if hasattr(db, "list_jobs") else None
            await engine._queue_play_probe("abc-001-u")
            assert await engine.probe_work(u, "missav") == 0
            if n is not None:
                assert len(await db.list_jobs()) == n
            # 播放直接失败，不找源
            with pytest.raises(NotFound, match="失效下架"):
                await engine.resolver.resolve("abc-001-u")
        finally:
            await engine.stop()
    asyncio.run(run())


def test_shared_directory_removes_only_that_version(tmp_path):
    """共享目录（普通版和 -U 版放在一起）：只移走 -U 版自己的文件；认不出归属的不动、列出来；普通版的文件不碰。"""
    class Writer:
        def external_root(self, lib):
            return tmp_path / "mdc"

        def remove_empty_dirs(self, *a):
            pass

    d = tmp_path / "mdc" / "ABC" / "ABC-001"
    d.mkdir(parents=True)
    names = ["ABC-001.strm", "ABC-001.nfo", "ABC-001-poster.jpg",
             "ABC-001-破解.strm", "ABC-001-破解.nfo", "ABC-001-破解-poster.jpg", "ABC-001-破解.zh.srt", "poster.jpg"]
    for n in names:
        (d / n).write_text("http://x/play/abc-001-u.m3u8" if n == "ABC-001-破解.strm" else "x", encoding="utf-8")
    entries, kept = plan_paths(Writer(), {}, "abc-001-u", [d / "ABC-001-破解.strm"])
    [e] = entries
    assert e["action"] == "trash_files"
    assert sorted(Path(f).name for f in e["files"]) == ["ABC-001-破解-poster.jpg", "ABC-001-破解.nfo",
                                                       "ABC-001-破解.strm", "ABC-001-破解.zh.srt"]
    assert [Path(f).name for f in kept] == ["poster.jpg"]
    done = apply_plan(Writer(), {}, entries, frozenset(), 7)
    assert sorted(p.name for p in d.iterdir()) == ["ABC-001-poster.jpg", "ABC-001.nfo", "ABC-001.strm", "poster.jpg"]
    assert sum(x["action"] == "trash_file" for x in done) == 3
    assert not list((tmp_path / "mdc" / TRASH_DIR).rglob("*.strm"))
    assert list((tmp_path / "mdc" / TRASH_DIR).rglob("ABC-001-破解.nfo"))


def test_exclusive_directory_prunes_empty_parents(tmp_path):
    """独占目录整个进回收区，空出来的番号、分类目录一起删掉，整理目录本身不删。"""
    class Writer:
        def external_root(self, lib):
            return tmp_path / "mdc"

    d = tmp_path / "mdc" / "REXD" / "REXD-521-破解"
    (d / "extrafanart").mkdir(parents=True)
    for n in ("REXD-521-破解.strm", "REXD-521-破解.nfo", "poster.jpg", "extrafanart/fanart1.jpg"):
        (d / n).write_text("x", encoding="utf-8")
    entries, kept = plan_paths(Writer(), {}, "rexd-521-u", [d / "REXD-521-破解.strm"])
    assert [e["action"] for e in entries] == ["trash_dir"] and not kept
    apply_plan(Writer(), {}, entries, frozenset(), 7)
    assert not (tmp_path / "mdc" / "REXD").exists()
    assert (tmp_path / "mdc").exists()
    assert list((tmp_path / "mdc" / TRASH_DIR).rglob("poster.jpg"))


def test_unsure_and_alive_checks_do_not_delist(make_store, boot, tmp_path, monkeypatch):
    """结果不确定（被拦截、整站故障、找源失败）不算失败；有能播的源就保留。"""
    async def run():
        db, store, engine, normal, u, other, crack, mdc = await setup(make_store, boot, tmp_path)
        try:
            d = engine.delister
            states = iter([("unsure", "站点拦截中")])

            async def verify(v, src):
                return next(states, ("ok", "能播"))

            async def nothing(slug):
                raise AssertionError("不确定时不用找源")
            monkeypatch.setattr(d, "verify_source", verify)
            monkeypatch.setattr(engine, "probe_video", nothing)
            await db._write("INSERT INTO delistings(video_id,state,created_at) VALUES(?,'checking',0)", (u,))
            task = {"target": str(u), "attempts": 1}
            with pytest.raises(Deferred) as e:
                await d.do_check({"id": 0}, task)
            assert e.value.count and e.value.until > time.time() + 3000
            assert await d.do_check({"id": 0}, task) == {"kept": 1}
            assert (await db._one("SELECT state FROM delistings WHERE video_id=?", (u,)))["state"] == "kept"
            assert (mdc / "ABC" / "ABC-001-破解").exists()

        finally:
            await engine.stop()
    asyncio.run(run())


def test_verify_real_paths_and_positive_control(make_store, boot, tmp_path, monkeypatch):
    """真走取地址 + 读 CDN：能播返回 ok 并清零；失败时先拿这个站最近能播的影片做对照，对照也播不了算不确定；
    本服务自己排队超时算不确定；多线路源一条不行试下一条。"""
    from hls2strm.runtime import attempt_wait_state
    async def run():
        db, store, engine, normal, u, other, crack, mdc = await setup(make_store, boot, tmp_path)
        try:
            d = engine.delister
            await fail(db, u, 3)
            v = await db.get_video_by_id(u)
            src = (await db.get_sources(u))[0]
            assert (await d.verify_source(v, src))[0] == "ok"  # 缓存的地址、FakeFetcher 的清单和 TS 首包
            assert (await db.get_sources(u))[0]["fail_streak"] == 0

            real_ensure = engine.resolver._ensure
            async def ensure(owner, source, need, **kw):
                if owner["id"] == u:
                    raise FetchError("连不上")
                return await real_ensure(owner, source, need, **kw)
            monkeypatch.setattr(engine.resolver, "_ensure", ensure)
            await db._write("UPDATE sources SET last_ok_at=? WHERE video_id IN (?,?)", (int(time.time()), normal, other))
            state, msg = await d.verify_source(v, (await db.get_sources(u))[0])
            assert state == "dead" and "连不上" in msg  # 对照（同站别的影片）能播：是这部自己的问题
            assert (await db.get_sources(u))[0]["fail_streak"] == 1

            async def all_broken(owner, source, need, **kw):
                raise FetchError("CDN 整体 403")
            monkeypatch.setattr(engine.resolver, "_ensure", all_broken)
            d._alive.clear()
            state, msg = await d.verify_source(v, (await db.get_sources(u))[0])
            assert state == "unsure" and "站点故障" in msg

            async def queued(owner, source, need, **kw):
                attempt_wait_state.get()["local_timeout"] = True
                raise TimeoutError
            monkeypatch.setattr(engine.resolver, "_ensure", queued)
            assert (await d.verify_source(v, (await db.get_sources(u))[0]))[0] == "unsure"

            # 多线路：第一条线路不行，第二条能播
            await db.upsert_detail("javmost", SourceDetail(key="ABC-001-UNCENSORED-EDIT", code="ABC-001", title="x",
                                                           uncensored=True, lines=[("DOO", "l1"), ("DOOD", "l2")]),
                                   "abc-001-u", store.current.site_rank, video_id=u)
            jm = next(x for x in await db.get_sources(u) if x["site"] == "javmost")
            tried = []
            async def line_stream(owner, source, ln, need=60):
                tried.append(ln["line"])
                if ln["line"] == "DOO":
                    raise FetchError("线路坏了")
                return Resolved(owner, source, SITES["javmost"], ln)
            async def probe(r):
                pass
            monkeypatch.setattr(engine.resolver, "line_stream", line_stream)
            monkeypatch.setattr(d, "_probe", probe)
            assert (await d.verify_source(v, jm))[0] == "ok" and tried == ["DOO", "DOOD"]
        finally:
            await engine.stop()
    asyncio.run(run())


def test_restore_puts_back_into_libraries(make_store, boot, tmp_path):
    async def run():
        db, store, engine, normal, u, other, crack, mdc = await setup(make_store, boot, tmp_path)
        try:
            await fail(db, u, 5)
            await engine.delister.delist(await db.get_video_by_id(u), 0, "测试", {})
            assert await engine.delister.restore(u) == 2
            assert not await db.collection_blocked(u) and not await db.is_delisted(u)
            assert (await db.get_sources(u))[0]["fail_streak"] == 0
            assert (await db.get_output(u, crack))["strm_path"]
            assert "ABC-001-U" in strm_codes(store.output_dir / "u"), "写回收件目录，等 mdcng 重新整理"
            row = await db._one("SELECT state, restored_at FROM delistings WHERE video_id=?", (u,))
            assert row["state"] == "restored" and row["restored_at"]
            with pytest.raises(ValueError):
                await engine.delister.restore(u)
        finally:
            await engine.stop()
    asyncio.run(run())


def test_play_failure_queues_check_only_when_auto(make_store, boot, tmp_path):
    async def run():
        db, store, engine, normal, u, other, crack, mdc = await setup(make_store, boot, tmp_path)
        try:
            engine.pause()
            await fail(db, u, 3)
            await store.update({"delist_auto": False})
            await engine._after_play_failure("abc-001-u")
            assert not await db._one("SELECT 1 FROM tasks WHERE kind='delist_check'")
            await store.update({"delist_auto": True})
            await engine._after_play_failure("abc-002-u")  # 不是候选
            await engine._after_play_failure("abc-001-u")
            await engine._after_play_failure("abc-001-u")  # 已经在复核：不重复排
            rows = await db._all("SELECT target FROM tasks WHERE kind='delist_check'")
            assert [r["target"] for r in rows] == [str(u)]
        finally:
            await engine.stop()
    asyncio.run(run())


def test_sibling_comes_back_after_u_delisted(make_store, boot, tmp_path):
    """asia 按番号排除了「破解」：-U 版整理好时普通版被移出 asia；-U 版失效下架后，普通版由归并收回 asia。"""
    async def run():
        db, store, engine, normal, u, asia, crack, mdc = await edition_setup(make_store, boot, tmp_path)
        try:
            preview = await save_editions(engine, asia, [crack])
            await wait_job(db, await engine.operations.approve(preview["id"], preview["state"]["preview_token"]))
            assert await db.get_output(normal["ABC-001"], asia) is None
            await engine.delister.delist(await db.get_video_by_id(u["ABC-001"]), 0, "测试", {})
            await engine.settle()
            assert await db.get_output(normal["ABC-001"], asia) is not None
            assert "ABC-001" in strm_codes(store.output_dir / "asia")
        finally:
            await engine.stop()
    asyncio.run(run())


# ---- 播放 ----

async def play_seed(make_store, n_sources=1):
    db, store = await make_store()
    await store.update({"edition_fallback": "off", "play_discover": False, "quality_capture": False})
    vid = await seed(db, store, "abc-001-u", "ABC-001", uncensored=True)
    if n_sources > 1:
        await db.upsert_detail("missav", SourceDetail(key="abc-001-uncensored-leak", code="ABC-001", title="x",
                                                      uncensored=True, stream_url="https://cdn.invalid/m.m3u8",
                                                      stream_expires=int(time.time()) + 14400),
                               "abc-001-u", store.current.site_rank, video_id=vid)
    return db, store, vid


def test_play_skips_recently_dead_sources(make_store, monkeypatch):
    """连续失败 ≥2 次、还在冷却里的源自动挑源时直接跳过，不再等它超时；只失败一次的照常试。"""
    async def run():
        db, store, vid = await play_seed(make_store, 2)
        resolver = Resolver(db, FakeFetcher("", {}), store, Metrics())
        tried = []

        async def ensure(owner, source, need, **options):
            tried.append(source["site"])
            if source["site"] == "jable":
                raise FetchError("模拟死源")
            return Resolved(owner, source, SITES[source["site"]])
        monkeypatch.setattr(resolver, "_ensure", ensure)
        jable = next(s for s in await db.get_sources(vid) if s["site"] == "jable")
        await db._write("UPDATE sources SET fail_streak=1, last_fail_at=? WHERE id=?", (int(time.time()), jable["id"]))
        await resolver.resolve("abc-001-u")
        assert tried == ["missav"], "冷却中的排后面"
        # 两个都连续失败了：直接失败，一个都不试
        tried.clear()
        await db._write("UPDATE sources SET fail_streak=2, last_fail_at=? WHERE video_id=?", (int(time.time()), vid))
        t0 = time.monotonic()
        with pytest.raises(FetchError, match="冷却"):
            await resolver.resolve("abc-001-u")
        assert tried == [] and time.monotonic() - t0 < 1
        assert resolver.metrics.counters["play_dead_skipped"] == 2
        # 指定站点试播不跳过
        with pytest.raises(FetchError):
            await resolver.resolve("abc-001-u", site="jable")
        assert tried == ["jable"]
        # 冷却过了再试
        tried.clear()
        await db._write("UPDATE sources SET last_fail_at=? WHERE video_id=?", (int(time.time()) - 86400, vid))
        await resolver.resolve("abc-001-u")
        assert "missav" in tried
    asyncio.run(run())


def test_play_no_fallback_to_other_edition_when_off(make_store, monkeypatch):
    """版本起播备用关闭（主人的决定）：-U 版自己没源就失败，不拿普通版冒充。"""
    async def run():
        db, store, vid = await play_seed(make_store)
        await seed(db, store, "abc-001", "ABC-001")
        resolver = Resolver(db, FakeFetcher("", {}), store, Metrics())
        served = []

        async def ensure(owner, source, need, **options):
            served.append(owner["slug"])
            if owner["id"] == vid:
                raise FetchError("模拟死源")
            return Resolved(owner, source, SITES[source["site"]])
        monkeypatch.setattr(resolver, "_ensure", ensure)
        with pytest.raises(FetchError):
            await resolver.resolve("abc-001-u")
        assert served == ["abc-001-u"]
    asyncio.run(run())


def test_api_preview_check_and_restore(tmp_path, monkeypatch):
    app = _client(tmp_path)
    with TestClient(app) as client:
        assert client.get("/api/delist/candidates").status_code == 401
        client.post("/api/login", json={"username": "admin", "password": "pw"})

        async def prepare():
            e = app.state.ctx.engine
            await e.store.update({"quality_capture": False, "play_discover": False})
            vid = await seed(e.db, e.store, "abc-001-u", "ABC-001", uncensored=True)
            await e.add_to_library([vid], 1)
            await fail(e.db, vid, 4)
            e.pause()
            return vid
        vid = client.portal.call(prepare)
        r = client.get("/api/delist/candidates?files=1").json()
        assert r["total"] == 1 and r["items"][0]["video_id"] == vid and r["settings"]["min_failures"] == 3
        assert r["items"][0]["libraries"][0]["entries"][0]["action"] == "delete"
        assert client.post("/api/delist/check", json={"video_ids": [12345]}).status_code == 409
        job = client.post("/api/delist/check", json={"all": True}).json()
        assert job["count"] == 1
        assert client.post("/api/delist/check", json={"all": True}).status_code == 409  # 已经在复核
        records = client.get("/api/delist?state=checking").json()
        assert records["counts"] == {"checking": 1} and records["items"][0]["slug"] == "abc-001-u"

        async def delist():
            e = app.state.ctx.engine
            await e.delister.delist(await e.db.get_video_by_id(vid), job["job_id"], "测试", {})
        client.portal.call(delist)
        ex = client.get("/api/maintenance/exclusions").json()["items"]
        assert ex[0]["reason"].startswith("失效下架")
        # 通用「解除禁收」也走恢复
        assert client.delete(f"/api/maintenance/exclusions/{vid}/0/{job['job_id']}").status_code == 200
        assert client.get("/api/delist?state=restored").json()["total"] == 1
        assert client.post(f"/api/delist/{vid}/restore").status_code == 409


def test_gone_sources_are_rechecked(make_store, boot, tmp_path):
    """源站曾报下架（gone）的源复核时重新查一次：现在能播就保留，不直接算失效。"""
    async def run():
        db, store, engine, normal, u, other, crack, mdc = await setup(make_store, boot, tmp_path)
        try:
            await db._write("UPDATE sources SET status='gone' WHERE video_id=?", (u,))
            engine.fetcher.ids["abc-001-u"] = 4242  # 源站页面又能打开了
            assert await engine.delister.evaluate(await db.get_video_by_id(u))  # 候选
            ok, dead, unsure = await engine.delister._verify_all(await db.get_video_by_id(u), set())
            assert ok and not dead
            assert (await db.get_sources(u))[0]["status"] == "active"  # 取到地址就复活
        finally:
            await engine.stop()
    asyncio.run(run())


def test_lookup_unplayable_is_no_source_but_network_error_is_unsure(make_store, boot, tmp_path, monkeypatch):
    """自己的源都判死后到别站找同版本：站点有这部但结构上播不了（123av 分集、javmost 没有能用的线路）算「这个站没有」，
    照常走两次复核（第一次隔 24 小时）；网络错误、超时仍算不确定，一小时后再查。"""
    async def run():
        db, store, engine, normal, u, other, crack, mdc = await setup(make_store, boot, tmp_path)
        try:
            d = engine.delister

            async def dead(v, src):
                return "dead", f"{src['key']}：模拟取不到"
            monkeypatch.setattr(d, "verify_source", dead)
            errors = {"123av": Unplayable("分成 2 集，拼不成一个流"),
                      "javmost": Unplayable("详情页没有可用的播放线路（没有服务器，或者都分成了多段）")}

            async def fetch_detail_for(name):
                async def fetch_detail(sf, key, priority=False):
                    raise errors.get(name) or NotFound(key)
                return fetch_detail

            async def no_hits(sf, code, uncensored=False, priority=False):
                return [], ""
            for name, site in SITES.items():
                monkeypatch.setattr(site, "fetch_detail", await fetch_detail_for(name))
                if site.lookup_verified:
                    monkeypatch.setattr(site, "lookup", no_hits)
            await store.update({"sites": {"123av": {"enabled": True}, "javmost": {"enabled": True}}})
            await db._write("INSERT INTO delistings(video_id,state,created_at) VALUES(?,'checking',0)", (u,))

            # 结构性的「播不了」：不是不确定，第一次复核失败，隔 24 小时再查（不算一次尝试）
            with pytest.raises(Deferred) as e:
                await d.do_check({"id": 0}, {"target": str(u), "attempts": 1})
            assert not e.value.count and e.value.until > time.time() + 23 * 3600
            row = await db._one("SELECT * FROM delistings WHERE video_id=?", (u,))
            ev = json.loads(row["evidence"])
            assert row["state"] == "checking" and row["checks"] == 1 and ev["unsure"] == [], ev
            assert "123AV 没有" in ev["lookup"] and "JAVMost 没有" in ev["lookup"], ev

            # 第 5 次也照样判死，不会因「多次不确定」被保留；隔够 24 小时第二次复核就下架
            await db._write("UPDATE delistings SET first_failed_at=? WHERE video_id=?", (int(time.time()) - 25 * 3600, u))
            assert (await d.do_check({"id": 0}, {"target": str(u), "attempts": 5}))["delisted"] == 1
            assert await db.is_delisted(u)

            # 暂时性错误（网络超时）：仍算不确定，一小时后再查
            errors["123av"] = FetchError("连接超时")
            await fail(db, other, 3)
            await db._write("INSERT INTO delistings(video_id,state,created_at) VALUES(?,'checking',0)", (other,))
            with pytest.raises(Deferred) as e:
                await d.do_check({"id": 0}, {"target": str(other), "attempts": 1})
            assert e.value.count and time.time() + 3000 < e.value.until < time.time() + 7200
            ev = json.loads((await db._one("SELECT evidence FROM delistings WHERE video_id=?", (other,)))["evidence"])
            assert any("123AV" in x and "连接超时" in x for x in ev["unsure"]), ev
            assert not await db.is_delisted(other)
        finally:
            await engine.stop()
    asyncio.run(run())
