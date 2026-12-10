"""m3u8 下载器：把 HLS 分片 remux 成一个 .mkv 文件（纯 Python，不用 ffmpeg）。

下载在自建线程里跑，HTTP handler 只负责启动/查询/停止并立刻返回，避开 5 秒看门狗。
分片并发下载到私有目录作为缓冲，随后按序号喂给纯 Python 的 MKV muxer：
解出 TS 里的 H.264/AAC 帧，写入带 Duration 和 Cues 索引的 Matroska 容器——
所以时长正确、可拖动，且不重新编码（remux，秒级完成）。

MKV 结构要求先写头、后写 Cues 并回填 Duration，所以先写私有临时文件（可 seek），
完成后用一个 vfs 流式句柄分块搬到 ctx.vfs 目标（一次打开文件、逐块 write）。
内存里只缓冲约 1 秒的帧。

断点续传：分片缓存在私有目录，中断后重做 mux 而不重下分片。
加密流：AES-128 / CBC / PKCS7，key 可自动取，也可在页面里手动填（hex 或 base64）。
"""

import base64
import hashlib
import json
import os
import re
import shutil
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urljoin

from . import mkv as mkvmod

_ctx = None
_lock = threading.RLock()
_jobs = OrderedDict()
_pool = None
SEG_ROOT = "segments"
MAX_JOBS = 30
KV_JOBS = "m3u8.jobs"


# ---------------------------------------------------------------- 小工具

def _log(msg):
    try:
        _ctx.log(msg)
    except Exception:
        pass


def _attrs(line):
    body = line.split(":", 1)[1] if ":" in line else ""
    out = {}
    for m in re.finditer(r"([A-Z0-9\-]+)=(\"[^\"]*\"|[^,]*)", body):
        out[m.group(1)] = m.group(2).strip().strip('"')
    return out


def _fetch_text(url):
    r = _ctx.http.get(url, timeout=(5, 20))
    r.raise_for_status()
    return r.text


def _fetch_bytes(url):
    r = _ctx.http.get(url, timeout=(5, 30))
    r.raise_for_status()
    return r.content


def _check_m3u8(text):
    """Reject HTML/JSON/other pages that happen to contain a bare .ts URL."""
    if "#EXTM3U" not in text:
        raise ValueError("这不是 m3u8 文件（缺少 #EXTM3U 头），请检查地址")


def _is_master(text):
    return "#EXT-X-STREAM-INF" in text


def _parse_master(text, base):
    lines = [l.strip() for l in text.splitlines()]
    out = []
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF:") and i + 1 < len(lines):
            nxt = lines[i + 1]
            if not nxt or nxt.startswith("#"):
                continue
            a = _attrs(line)
            bw = a.get("BANDWIDTH", "")
            res = a.get("RESOLUTION", "")
            kbps = str(int(bw) // 1000) if bw.isdigit() else "?"
            out.append({
                "url": urljoin(base, nxt),
                "bandwidth": int(bw) if bw.isdigit() else 0,
                "resolution": res,
                "label": (res + " · " if res else "") + kbps + " kbps",
            })
    return out


def _parse_media(text, base):
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    seq = 0
    key = None
    segs = OrderedDict()
    for line in lines:
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                seq = int(line.split(":", 1)[1].strip())
            except ValueError:
                pass
        elif line.startswith("#EXT-X-KEY:"):
            a = _attrs(line)
            if a.get("METHOD", "NONE").upper() == "AES-128" and a.get("URI"):
                key = {"uri": urljoin(base, a["URI"]), "iv": a.get("IV", "")}
            else:
                key = None
        elif line.startswith("#"):
            continue
        else:
            segs[len(segs)] = urljoin(base, line)
    return {"sequence": seq, "key": key, "segments": segs}


def _parse_custom_key(text):
    s = (text or "").strip()
    if not s:
        return None
    try:
        if s.lower().startswith("0x"):
            b = bytes.fromhex(s[2:])
        elif re.fullmatch(r"[0-9a-fA-F]{32}", s):
            b = bytes.fromhex(s)
        else:
            b = base64.b64decode(s)
        return b if len(b) == 16 else None
    except Exception:
        return None


def _decrypt(data, key_bytes, iv_hex, seq):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    if iv_hex:
        h = iv_hex[2:] if iv_hex.lower().startswith("0x") else iv_hex
        iv = bytes.fromhex(h)
    else:
        iv = seq.to_bytes(16, "big")
    dec = Cipher(algorithms.AES(key_bytes), modes.CBC(iv)).decryptor()
    out = dec.update(data) + dec.finalize()
    if out:
        pad = out[-1]
        if 1 <= pad <= 16:
            out = out[:-pad]
    return out


def _job_id(url, out):
    return hashlib.md5((url + "|" + out).encode("utf-8")).hexdigest()[:12]


def _public(job):
    return {
        "id": job["id"], "url": job["url"], "out": job["out"],
        "status": job["status"], "total": job["total"], "done": job["done"],
        "bytes": job.get("bytes", 0), "error": job.get("error", ""),
        "encrypted": bool(job.get("key_b")), "threads": job.get("threads", 4),
        "started": job.get("started", 0), "finished": job.get("finished", 0),
        "stage": job.get("stage", ""), "stage_done": job.get("stage_done", 0),
        "stage_total": job.get("stage_total", 0), "stage_unit": job.get("stage_unit", ""),
    }


# job 里这些字段是可序列化的状态，写进 kv 供重启恢复；Event / 线程池引用
# 属于运行时对象，不能序列化，必须排除。
_VOLATILE = ("stop", "pool", "exit_evt")


def _persist():
    data = []
    for j in list(_jobs.values())[-MAX_JOBS:]:
        item = {k: v for k, v in j.items() if k not in _VOLATILE}
        item["key_b"] = j["key_b"].hex() if j.get("key_b") else ""
        item["segments"] = list(j["segments"].values())
        data.append(item)
    try:
        _ctx.kv.set(KV_JOBS, data)
    except Exception as e:
        _log("persist: %s" % e)


def _restore():
    try:
        data = _ctx.kv.get(KV_JOBS, []) or []
    except Exception:
        return
    for item in data:
        try:
            kb = bytes.fromhex(item.pop("key_b", "")) if item.get("key_b") else None
            urls = item.pop("segments", [])
            segs = OrderedDict((i, u) for i, u in enumerate(urls))
            item["key_b"] = kb
            item["segments"] = segs
            item["stop"] = threading.Event()
            item["exit_evt"] = threading.Event()
            item.setdefault("committed", 0)
            item.setdefault("stage", "")
            item.setdefault("stage_done", 0)
            item.setdefault("stage_total", 0)
            item.setdefault("stage_unit", "")
            # 老版本持久化的任务没有内存计数：启动时扫一次盘重建（只此一次，
            # 不在 cache 路由里，不会撞 5s 看门狗）。新任务这边走默认值。
            if "seg_count" not in item:
                segdir = _ctx.fs.path("%s/%s" % (SEG_ROOT, item["id"]))
                cnt = size = 0
                if os.path.isdir(segdir):
                    for name in os.listdir(segdir):
                        if name.endswith(".ts") or name.endswith(".part"):
                            fp = os.path.join(segdir, name)
                            cnt += 1
                            try:
                                size += os.path.getsize(fp)
                            except OSError:
                                pass
                item["seg_count"] = cnt
                item["seg_bytes"] = size
            if item.get("status") in ("downloading", "appending", "merging", "queued"):
                item["status"] = "stopped"
            _jobs[item["id"]] = item
        except Exception as e:
            _log("restore: %s" % e)


# ---------------------------------------------------------------- 下载线程

def _seg_path(jid, seq):
    return "%s/%s/%06d.ts" % (SEG_ROOT, jid, seq)


SEG_RETRIES = 3          # 每片最多尝试次数（含首次）
RETRY_BACKOFF = (0.5, 1.0, 2.0)


def _pull_one(job, seq, url):
    """返回 (really_downloaded, size)。

    really_downloaded=False 表示分片已在缓冲里、直接跳过——调用方据此决定是否
    累加进度，否则续传时会把已存在的片重复计数，出现 done > total。
    """
    rel = _seg_path(job["id"], seq)
    disk = _ctx.fs.path(rel)
    if os.path.exists(disk) and os.path.getsize(disk) > 0:
        return False, os.path.getsize(disk)
    data = None
    last = None
    for attempt in range(SEG_RETRIES):
        if job["stop"].is_set():
            raise RuntimeError("已停止")
        try:
            data = _fetch_bytes(url)
            break
        except Exception as e:
            last = e
            if attempt < SEG_RETRIES - 1:
                __import__("time").sleep(RETRY_BACKOFF[min(attempt, len(RETRY_BACKOFF) - 1)])
    if data is None:
        raise last
    if job.get("key_b"):
        data = _decrypt(data, job["key_b"], job.get("iv", ""), seq)
    os.makedirs(os.path.dirname(disk), exist_ok=True)
    tmp = disk + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, disk)
    return True, len(data)


CHUNK = 1024 * 1024


class _Stopped(Exception):
    """线程内部用来跳出 remux / copy 循环；不是错误。"""


def _stage(job, name, done, total, unit):
    """更新写入阶段的进度快照。只改内存——status() 读的就是它。"""
    with _lock:
        job["stage"] = name
        job["stage_done"] = done
        job["stage_total"] = total
        job["stage_unit"] = unit


def _target_present(job):
    try:
        return _ctx.vfs.exists(job["out"])
    except Exception:
        return False


def _run(job):
    jid = job["id"]
    try:
        job["started"] = int(__import__("time").time())

        # 阶段一：并发把分片拉到私有缓冲；已有文件的分片跳过（断点续传）。
        # done / seg_count / seg_bytes 统一从 0 累加：对每片（含跳过的）都 +1，
        # 这样续传不会出现 done > total。跳过的片 _pull_one 仍返回其大小。
        job["status"] = "downloading"
        _stage(job, "downloading", 0, len(job["segments"]), "片")
        with _lock:
            job["done"] = 0
            job["seg_count"] = 0
            job["seg_bytes"] = 0
        _persist()
        failed = []
        with ThreadPoolExecutor(max_workers=job["threads"]) as ex:
            futs = {ex.submit(_pull_one, job, seq, url): (seq, url)
                    for seq, url in job["segments"].items()}
            for fut in as_completed(futs):
                if job["stop"].is_set():
                    break
                seq, _ = futs[fut]
                try:
                    _downloaded, size = fut.result()
                    with _lock:
                        job["done"] += 1
                        job["seg_count"] += 1
                        job["seg_bytes"] += size
                        _stage(job, "downloading", job["done"],
                               len(job["segments"]), "片")
                except Exception as e:
                    failed.append((seq, str(e)[:120]))

        if job["stop"].is_set():
            job["status"] = "stopped"
            _persist()
            return

        if failed:
            job["status"] = "error"
            job["error"] = "%d 片下载失败：%s" % (len(failed), failed[0][1])
            _persist()
            _log("job %s: %d segments failed, first=%s" % (jid, len(failed), failed[0]))
            return

        # 阶段二-a：remux 到私有临时文件（可 seek，供回填 Duration / Cues）
        job["status"] = "appending"
        total = len(job["segments"])
        _stage(job, "remux", 0, total, "片")
        _persist()

        first = _ctx.fs.path(_seg_path(jid, 0))
        with open(first, "rb") as f:
            probe = mkvmod.probe_ts(f.read())
        tmp = _ctx.fs.path("%s/%s/remux.mkv" % (SEG_ROOT, jid))
        os.makedirs(os.path.dirname(tmp), exist_ok=True)
        mux = mkvmod.MkvMuxer(
            open(tmp, "wb+"),
            width=probe["width"] or 960, height=probe["height"] or 720,
            rate=30, channels=2, sample_rate=24000,
            avcc=probe["avcc"], asc=probe["asc"],
            vpid=probe["vpid"], apid=probe["apid"],
        )
        try:
            for seq in range(total):
                if job["stop"].is_set():
                    raise _Stopped()
                src = _ctx.fs.path(_seg_path(jid, seq))
                with open(src, "rb") as f:
                    seg = f.read()
                mux.feed_ts(seg)
                _stage(job, "remux", seq + 1, total, "片")
            mux.finalize()
        finally:
            mux.f.close()

        # 阶段二-b：流式搬到 vfs 目标。每块前检查 stop——中途停止要删掉
        # 已写的半成品目标文件，但保留分片缓冲供续传（remux 结果可重做）。
        # 第一块 write_bytes 覆盖清空旧文件，后续 append_bytes。
        size = os.path.getsize(tmp)
        chunks = (size + CHUNK - 1) // CHUNK
        _stage(job, "copy", 0, chunks, "MB")
        written = 0
        try:
            # 一次 open_stream 持有 SAF 文档流，循环 write 分块搬运；相比原来
            # 每块一次 write_bytes/append_bytes（各开一次 OutputStream），
            # 现在只有一次 JNI 往返的开关销。stop 检查保留，半成品目标删除。
            with _ctx.vfs.open_stream(job["out"], "wb") as dst:
                with open(tmp, "rb") as f:
                    while True:
                        if job["stop"].is_set():
                            raise _Stopped()
                        chunk = f.read(CHUNK)
                        if not chunk:
                            break
                        dst.write(chunk)
                        written += 1
                        _stage(job, "copy", written, chunks, "MB")
        except _Stopped:
            # 删半成品目标文件；分片缓冲保留，tmp 也保留（下次覆盖）
            try:
                if _target_present(job):
                    _ctx.vfs.remove(job["out"])
            except Exception:
                pass
            job["status"] = "stopped"
            _stage(job, "", 0, 0, "")
            _persist()
            return
        os.remove(tmp)

        # 阶段二-c：清理已 remux 的分片缓冲
        _stage(job, "cleanup", 0, total, "片")
        for seq in range(total):
            p = _ctx.fs.path(_seg_path(jid, seq))
            if os.path.exists(p):
                os.remove(p)
            _stage(job, "cleanup", seq + 1, total, "片")
        with _lock:
            job["seg_count"] = 0
            job["seg_bytes"] = 0

        job["bytes"] = size
        job["committed"] = total
        job["status"] = "done"
        job["finished"] = int(__import__("time").time())
        _stage(job, "", 0, 0, "")
        _persist()
        try:
            _ctx.notify("m3u8 下载完成", os.path.basename(job["out"]))
        except Exception as e:
            _log("notify: %s" % e)
    except _Stopped:
        # remux 阶段被停止：分片缓冲保留（下次续传重做 remux），删 tmp 半成品
        try:
            t = _ctx.fs.path("%s/%s/remux.mkv" % (SEG_ROOT, jid))
            if os.path.exists(t):
                os.remove(t)
        except Exception:
            pass
        job["status"] = "stopped"
        _stage(job, "", 0, 0, "")
        _persist()
    except Exception as e:
        job["status"] = "error"
        job["error"] = str(e)[:300]
        _stage(job, "", 0, 0, "")
        _persist()
        _log("job %s: %s" % (jid, job["error"]))
    finally:
        # 唤醒等待线程退出的 clear/clear_cache
        try:
            job["exit_evt"].set()
        except Exception:
            pass


# ---------------------------------------------------------------- 对外接口

def setup(ctx):
    global _ctx, _pool
    _ctx = ctx
    _pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="m3u8")
    _restore()

    def probe(url=""):
        url = (url or "").strip()
        if not url:
            return {"ok": False, "error": "请填 m3u8 地址"}
        try:
            text = _fetch_text(url)
            _check_m3u8(text)
        except Exception as e:
            return {"ok": False, "error": "拉取失败：%s" % e}
        if _is_master(text):
            variants = _parse_master(text, url)
            if not variants:
                return {"ok": False, "error": "没有解析到码率"}
            return {"ok": True, "master": True, "variants": variants}
        media = _parse_media(text, url)
        if not media["segments"]:
            return {"ok": False, "error": "没有解析到分片"}
        return {"ok": True, "master": False, "variants": [
            {"url": url, "label": "默认（%d 片）" % len(media["segments"])}],
            "count": len(media["segments"]), "encrypted": bool(media["key"])}

    def start(url="", out="", threads=4, key=""):
        url = (url or "").strip()
        out = (out or "").strip()
        if not url:
            return {"ok": False, "error": "请填 m3u8 地址"}
        if not out.startswith("/"):
            return {"ok": False, "error": "请填以 / 开头的输出路径（无默认值）"}
        try:
            if _ctx.vfs.is_dir(out):
                return {"ok": False, "error": "这是目录，请填具体文件名，例如 %s/视频名.ts" % out.rstrip("/")}
        except Exception:
            pass
        try:
            n = max(1, min(16, int(threads)))
        except (ValueError, TypeError):
            n = 4

        jid = _job_id(url, out)
        with _lock:
            old = _jobs.get(jid)
            if old and old["status"] in ("downloading", "appending", "merging", "queued"):
                return {"ok": False, "error": "这个任务正在下载中"}

            # 续传：复用旧任务的分片表/key/committed，避免站点动态列表变化时
            # 重新解析出不同的分片。缓冲目录里已下好的片会被 _pull_one 跳过。
            # done 不再扫盘预置——阶段一对每片（含跳过的）统一累加，避免翻倍。
            if old and old["status"] in ("stopped", "error"):
                job = old
                job["status"] = "queued"
                job["error"] = ""
                job["threads"] = n
                job["stop"] = threading.Event()
                job["exit_evt"] = threading.Event()
                job["done"] = 0
                _stage(job, "", 0, 0, "")
            else:
                try:
                    text = _fetch_text(url)
                    _check_m3u8(text)
                    media = _parse_media(text, url)
                except Exception as e:
                    return {"ok": False, "error": "解析失败：%s" % e}
                if not media["segments"]:
                    return {"ok": False, "error": "没有解析到分片"}

                key_b = _parse_custom_key(key)
                iv = ""
                if not key_b and media["key"]:
                    try:
                        key_b = _fetch_bytes(media["key"]["uri"])
                        iv = media["key"].get("iv", "")
                        if len(key_b) != 16:
                            return {"ok": False, "error": "自动获取的 key 不是 16 字节，请手动填写"}
                    except Exception as e:
                        return {"ok": False, "error": "获取解密 key 失败，请手动填写 key：%s" % e}
                if media["key"] and not key_b:
                    return {"ok": False, "error": "流已加密，请填 16 字节 key（hex 或 base64）"}

                job = {
                    "id": jid, "url": url, "out": out,
                    "status": "queued", "total": len(media["segments"]), "done": 0,
                    "committed": 0,
                    "bytes": 0, "error": "", "threads": n,
                    "segments": media["segments"], "sequence": media["sequence"],
                    "key_b": key_b, "iv": iv,
                    "stop": threading.Event(), "exit_evt": threading.Event(),
                    "started": 0, "finished": 0,
                    "seg_count": 0, "seg_bytes": 0,
                    "stage": "", "stage_done": 0, "stage_total": 0, "stage_unit": "",
                }
            _jobs[jid] = job
            _jobs.move_to_end(jid)
            while len(_jobs) > MAX_JOBS:
                _jobs.popitem(last=False)
            _persist()
            _pool.submit(_run, job)
        return {"ok": True, "id": jid, "count": job["total"]}

    def status():
        with _lock:
            return {"ok": True, "jobs": [_public(j) for j in reversed(_jobs.values())]}

    def stop(id=""):
        with _lock:
            job = _jobs.get(id)
            if not job:
                return {"ok": False, "error": "没有这个任务"}
            job["stop"].set()
            if job["status"] == "queued":
                job["status"] = "stopped"
            return {"ok": True}

    def _wait_exit(job, seconds=1.5):
        """等后台线程跑完退出，避免删目录时它还在读写。带超时兜底——
        clear 本身也走 5s 看门狗，不能无限等；超时后照常删，
        线程最终会因 stop 退出，最坏留一个空目录。"""
        evt = job.get("exit_evt") if job else None
        if evt is not None:
            try:
                evt.wait(timeout=seconds)
            except Exception:
                pass

    def clear(id=""):
        with _lock:
            job = _jobs.get(id)
            if not job:
                return {"ok": False, "error": "没有这个任务"}
            was_done = job["status"] == "done"
            job["stop"].set()
            _jobs.pop(id, None)
        # 先停再等，后台线程退出后才动缓冲目录和目标文件
        _wait_exit(job)
        shutil.rmtree(_ctx.fs.path("%s/%s" % (SEG_ROOT, id)), ignore_errors=True)
        # 完成的任务保留目标视频；未完成的删掉半成品（记录都没了，半成品无意义）
        if not was_done:
            try:
                if _target_present(job):
                    _ctx.vfs.remove(job["out"])
            except Exception:
                pass
        _persist()
        return {"ok": True}

    def cache():
        """各任务缓冲快照：只读内存里的 seg_count/seg_bytes，不扫盘。
        扫盘版会在写入中撞上 5s 看门狗，把整个扩展连带写入任务一起停掉。"""
        with _lock:
            out = []
            for j in _jobs.values():
                cnt = j.get("seg_count", 0)
                if not cnt:
                    continue
                out.append({
                    "id": j["id"],
                    "count": cnt,
                    "bytes": j.get("seg_bytes", 0),
                    "mtime": j.get("started", 0),
                    "name": os.path.basename(j["out"]),
                })
        out.sort(key=lambda x: x["mtime"], reverse=True)
        return {"ok": True, "items": out, "count": len(out)}

    def clear_cache(id=""):
        if not id or "/" in id or ".." in id:
            return {"ok": False, "error": "无效的任务 id"}
        with _lock:
            job = _jobs.get(id)
            running = bool(job and job["status"] in
                           ("downloading", "appending", "merging", "queued"))
            if running:
                return {"ok": False, "error": "任务正在运行，请先停止再清缓存"}
        # 运行中已拒绝；这里只处理已停止/完成的任务，等其线程收尾后删
        _wait_exit(job)
        shutil.rmtree(_ctx.fs.path("%s/%s" % (SEG_ROOT, id)), ignore_errors=True)
        with _lock:
            if job is not None:
                job["seg_count"] = 0
                job["seg_bytes"] = 0
        _persist()
        return {"ok": True}

    ctx.route.post("/probe", probe)
    ctx.route.post("/start", start)
    ctx.route.get("/status", status)
    ctx.route.post("/stop", stop)
    ctx.route.post("/clear", clear)
    ctx.route.get("/cache", cache)
    ctx.route.post("/clear_cache", clear_cache)


def teardown(ctx=None):
    global _pool
    for j in list(_jobs.values()):
        try:
            j["stop"].set()
        except Exception:
            pass
    if _pool:
        _pool.shutdown(wait=False)
        _pool = None
