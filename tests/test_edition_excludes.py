"""按番号的跨版本排除（版本排除库）：同番号的其他版本已在所列库里写出并整理好时，本库不收、已收的移出。"""

import asyncio
from pathlib import Path

import pytest

from hls2strm.sites import SourceDetail
from hls2strm.trash import TRASH_DIR

from .conftest import FakeFetcher
from .test_engine import build, wait_job
from .test_operations import prepare
from .test_trash import scraped


async def seed(db, store, key, code, uncensored=False):
    detail = SourceDetail(key=key, code=code, title=key, uncensored=uncensored,
                          categories=[{"slug": "drama", "name": "drama"}], models=[{"id": "m1", "name": "m1"}])
    return await db.upsert_detail("jable", detail, key, store.current.site_rank)


def scrape(inbox: Path, mdc: Path, code: str) -> Path:
    """模拟 mdcng：把收件目录里这部片的 strm 搬进整理目录 前缀/番号/，配上 nfo、图片。"""
    for p in list(inbox.rglob("*.strm")):
        if p.stem.upper() == code:
            d = scraped(mdc / code.split("-")[0] / code, code)
            p.rename(d / p.name)
            return d / p.name
    raise AssertionError(f"收件目录里没有 {code}")


def strm_codes(root: Path) -> set[str]:
    return {p.stem.upper() for p in root.rglob("*.strm") if TRASH_DIR not in p.parts} if root.exists() else set()


async def setup(make_store, boot, tmp_path):
    """「全部」(1) 收普通版；「asia」外部整理库，来源「全部」；「破解」外部整理库收 -U 版。
    ABC-001、ABC-002、ABC-003 的普通版都已在 asia 整理好；ABC-001-U 已在「破解」整理好，ABC-002-U 还在收件目录。"""
    db, store = await make_store()
    await store.update({"download_cover": False, "quality_capture": False, "relocate_scraped": False})
    normal = {c: await seed(db, store, c.lower(), c) for c in ("ABC-001", "ABC-002", "ABC-003")}
    u = {c: await seed(db, store, c.lower() + "-u", c, uncensored=True) for c in ("ABC-001", "ABC-002")}
    engine = build(db, store, boot, FakeFetcher("", {}))
    await engine.start()
    mdc = tmp_path / "mdc"
    (mdc / "asia").mkdir(parents=True)
    (mdc / "u").mkdir(parents=True)
    for vid in normal.values():
        await db.ensure_output(vid, 1)
        await engine._output_one(await db.get_video_by_id(vid), 1, cover=False)
    asia = (await engine.create_library("asia", "asia", external_dir=str(mdc / "asia"), sources=[1], queue=False))["id"]
    crack = (await engine.create_library("破解", "u", external_dir=str(mdc / "u")))["id"]
    await engine.settle()
    for code in normal:
        scrape(store.output_dir / "asia", mdc / "asia", code)
    await engine.strm.locate(engine._library(asia))
    await engine.add_to_library(list(u.values()), crack)
    scrape(store.output_dir / "u", mdc / "u", "ABC-001-U")
    await engine.strm.locate(engine._library(crack))
    return db, store, engine, normal, u, asia, crack, mdc


async def save_editions(engine, lib_id, editions):
    old = await engine.db.get_library(lib_id)
    values = {k: old[k] for k in ("name", "dir", "external_dir", "path_template", "versions", "rule", "sources",
                                  "excludes")}
    values["edition_excludes"] = editions
    return await prepare(engine, {"kind": "library", "payload": {"library_id": lib_id, "values": values}})


def test_preview_apply_and_no_write_back(make_store, boot, tmp_path):
    """配置后预览：只移出兄弟版本已整理的 ABC-001；执行后整理目录进回收区，影片和源保留；
    归并、手动加入、补回、重写都不会把它写回来。兄弟版本还在收件目录的 ABC-002 不动。"""
    async def run():
        db, store, engine, normal, u, asia, crack, mdc = await setup(make_store, boot, tmp_path)
        try:
            assert strm_codes(mdc / "asia") == {"ABC-001", "ABC-002", "ABC-003"}
            preview = await save_editions(engine, asia, [crack])
            result = preview["state"]["_preview"]
            counts = result["counts"]
            assert (counts["edition_groups"], counts["edition_removed"], counts["edition_dirs"], counts["edition_inbox"]) == (1, 1, 1, 0)
            assert counts["removed"] == 1 and counts["added"] == 0
            [sample] = result["edition_samples"]
            assert sample["slug"] == "abc-001" and sample["scraped"]
            assert [s["slug"] for s in sample["siblings"]] == ["abc-001-u"]
            assert any(TRASH_DIR in w for w in result["warnings"])
            # 预览只读：配置、文件都没变
            assert (await db.get_library(asia))["edition_excludes"] == []
            assert strm_codes(mdc / "asia") == {"ABC-001", "ABC-002", "ABC-003"}

            job = await engine.operations.approve(preview["id"], preview["state"]["preview_token"])
            done = await wait_job(db, job)
            assert not done["state"].get("partial_failure"), await db.list_tasks(job)
            assert (await db.get_library(asia))["edition_excludes"] == [crack]
            assert not (await db.get_library(asia))["operation_pending"]
            assert await db.get_output(normal["ABC-001"], asia) is None
            assert strm_codes(mdc / "asia") == {"ABC-002", "ABC-003"}
            trashed = list((mdc / "asia" / TRASH_DIR).rglob("ABC-001.nfo"))
            assert trashed, "独占的整理目录应该整个进回收区"
            # 影片记录、源都保留（-U 版借用普通版源的兜底还要用）
            v = await db.get_video_by_id(normal["ABC-001"])
            assert v["status"] == "active" and await db.get_sources(v["id"])
            assert (await db.get_output(normal["ABC-001"], 1))["strm_path"]

            # 不写回：归并（来源库重新拉入）、手动加入、补回、直接写
            r = await engine.settle()
            assert r.get("pulled", 0) == 0 and r.get("written", 0) == 0
            assert await engine.add_to_library([v["id"]], asia) == 0
            await db.ensure_output(v["id"], asia)  # 就算有人塞了一条记录，写出也会被挡住
            await engine._output_one(v, asia, cover=False, old_strm="", settle=True)
            assert (await db.get_output(v["id"], asia))["strm_path"] == ""
            assert await engine.restore_lost(v, engine._library(asia), force=True) == "excluded"
            assert "ABC-001" not in strm_codes(store.output_dir / "asia")
            assert await engine.excluded_from(v["id"], engine._library(asia))
            assert (await engine.settle())["removed"] == 1  # 塞进去的那条也被归并移出
            assert await db.get_output(v["id"], asia) is None
            # 兄弟版本还没整理的 ABC-002 不受影响
            assert not await engine.excluded_from(normal["ABC-002"], engine._library(asia))
            assert (await db.get_output(normal["ABC-002"], asia))["strm_path"]
        finally:
            await engine.stop()
    asyncio.run(run())


def test_shared_directory_counted_once(make_store, boot, tmp_path):
    """两部普通版放在同一个整理目录里、兄弟版本都整理好了：预览按目录算一个；执行后两个 strm 都删掉，目录整个进回收区。"""
    async def run():
        db, store, engine, normal, u, asia, crack, mdc = await setup(make_store, boot, tmp_path)
        try:
            shared = mdc / "asia" / "ABC" / "ABC-001"
            (mdc / "asia" / "ABC" / "ABC-003" / "ABC-003.strm").rename(shared / "ABC-003.strm")
            await engine.strm.locate(engine._library(asia))
            extra = await seed(db, store, "abc-003-u", "ABC-003", uncensored=True)
            await engine.add_to_library([extra], crack)
            scrape(store.output_dir / "u", mdc / "u", "ABC-003-U")
            await engine.strm.locate(engine._library(crack))
            preview = await save_editions(engine, asia, [crack])
            counts = preview["state"]["_preview"]["counts"]
            assert (counts["edition_removed"], counts["edition_dirs"], counts["edition_groups"]) == (2, 1, 2)
            job = await engine.operations.approve(preview["id"], preview["state"]["preview_token"])
            assert not (await wait_job(db, job))["state"].get("partial_failure")
            assert not shared.exists() and strm_codes(mdc / "asia") == {"ABC-002"}
            assert list((mdc / "asia" / TRASH_DIR).rglob("ABC-001.nfo"))
        finally:
            await engine.stop()
    asyncio.run(run())


def test_sibling_scraped_later_then_gone(make_store, boot, tmp_path):
    """兄弟版本之后整理好：归并自动移出；兄弟版本被移出「破解」：本库按正常归并重新收回（写回收件目录）。"""
    async def run():
        db, store, engine, normal, u, asia, crack, mdc = await setup(make_store, boot, tmp_path)
        try:
            await engine.update_library(asia, "asia", "asia", external_dir=str(mdc / "asia"), sources=[1],
                                        edition_excludes=[crack], queue=False)
            assert (await engine.settle())["removed"] == 1  # ABC-001
            assert await db.get_output(normal["ABC-002"], asia)
            scrape(store.output_dir / "u", mdc / "u", "ABC-002-U")
            assert await db.get_output(normal["ABC-002"], asia)  # 「同步位置」之前还算没整理
            await engine.strm.locate(engine._library(crack))
            assert (await engine.settle())["removed"] == 1
            assert await db.get_output(normal["ABC-002"], asia) is None
            assert strm_codes(mdc / "asia") == {"ABC-003"}

            await engine.remove_from_library([u["ABC-001"]], crack)
            r = await engine.settle()
            assert (r["pulled"], r["written"]) == (1, 1)
            assert strm_codes(store.output_dir / "asia") == {"ABC-001"}  # 写回收件目录，等 mdcng 再整理

            # 兄弟版本下架（没有可用的源）也一样放回
            await db._write("UPDATE videos SET status='removed' WHERE id=?", (u["ABC-002"],))
            r = await engine.settle()
            assert (r["pulled"], r["written"]) == (1, 1)
            assert strm_codes(store.output_dir / "asia") == {"ABC-001", "ABC-002"}
        finally:
            await engine.stop()
    asyncio.run(run())


def test_missing_sibling_file_keeps_output(make_store, boot, tmp_path):
    """记录说兄弟版本已整理，磁盘上却找不到（挂载掉了、被手动删了）：先不移出，免得两边都没有。"""
    async def run():
        db, store, engine, normal, u, asia, crack, mdc = await setup(make_store, boot, tmp_path)
        try:
            sibling = Path((await db.get_output(u["ABC-001"], crack))["strm_path"])
            sibling.unlink()
            await engine.update_library(asia, "asia", "asia", external_dir=str(mdc / "asia"), sources=[1],
                                        edition_excludes=[crack], queue=False)
            assert (await engine.settle())["removed"] == 0
            assert (await db.get_output(normal["ABC-001"], asia))["strm_path"]
            assert "ABC-001" in strm_codes(mdc / "asia")
        finally:
            await engine.stop()
    asyncio.run(run())


def test_apply_skips_items_whose_sibling_left(make_store, boot, tmp_path):
    """预览后兄弟版本被移走：执行时这部跳过，不中断整个任务，也不移出。"""
    async def run():
        db, store, engine, normal, u, asia, crack, mdc = await setup(make_store, boot, tmp_path)
        try:
            preview = await save_editions(engine, asia, [crack])
            assert preview["state"]["_preview"]["counts"]["edition_removed"] == 1
            await engine.remove_from_library([u["ABC-001"]], crack)
            job = await engine.operations.approve(preview["id"], preview["state"]["preview_token"])
            done = await wait_job(db, job)
            assert not done["state"].get("partial_failure"), await db.list_tasks(job)
            assert done["state"]["edition_skipped"] == 1
            assert (await db.get_output(normal["ABC-001"], asia))["strm_path"]
            assert "ABC-001" in strm_codes(mdc / "asia")
        finally:
            await engine.stop()
    asyncio.run(run())


def test_validation_and_empty_code(make_store, boot, tmp_path):
    """版本排除库要是外部整理库、不能选自己、不能循环；番号为空的影片不互相算兄弟。"""
    async def run():
        db, store, engine, normal, u, asia, crack, mdc = await setup(make_store, boot, tmp_path)
        try:
            with pytest.raises(ValueError, match="不能选自己"):
                await engine.update_library(asia, "asia", "asia", external_dir=str(mdc / "asia"), sources=[1],
                                            edition_excludes=[asia])
            with pytest.raises(ValueError, match="不是外部整理库"):
                await engine.create_library("x", "x", edition_excludes=[1])
            with pytest.raises(ValueError, match="来源库又是版本排除库"):
                await engine.create_library("y", "y", sources=[crack], edition_excludes=[crack])
            await engine.update_library(asia, "asia", "asia", external_dir=str(mdc / "asia"), sources=[1],
                                        edition_excludes=[crack], queue=False)
            with pytest.raises(ValueError, match="循环引用"):
                await engine.update_library(crack, "破解", "u", external_dir=str(mdc / "u"), edition_excludes=[asia])
            with pytest.raises(ValueError, match="循环引用"):
                await engine.update_library(crack, "破解", "u", external_dir=str(mdc / "u"), excludes=[asia])
            with pytest.raises(ValueError, match="作为来源库或排除库"):
                await engine.delete_library(crack, delete_files=False)
            # 番号为空：不和任何影片算兄弟
            await db._write("UPDATE videos SET code_key='' WHERE id IN (?,?)", (normal["ABC-001"], u["ABC-001"]))
            assert not await engine.excluded_from(normal["ABC-001"], engine._library(asia))
            assert (await engine.settle())["removed"] == 0
        finally:
            await engine.stop()
    asyncio.run(run())
