"""m3u8 下载器：把 HLS 分片 remux 成一个 .mkv 文件（纯 Python，不用 ffmpeg）。

下载在自建线程里跑，HTTP handler 只负责启动/查询/停止并立刻返回，避开 5 秒看门狗。
分片并发下载到私有目录作为缓冲，随后按序号喂给纯 Python 的 MKV muxer：
解出 TS 里的 H.264/AAC 帧，写入带 Duration 和 Cues 索引的 Matroska 容器——
所以时长正确、可拖动，且不重新编码（remux，秒级完成）。

MKV 结构要求先写头、后写 Cues 并回填 Duration，所以先写私有临时文件（可 seek），
完成后再分块流式搬到 ctx.vfs 目标。内存里只缓冲约 1 秒的帧。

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
    }


def _persist():
    data = []
    for j in list(_jobs.values())[-MAX_JOBS:]:
        item = {k: v for k, v in j.items() if k not in ("stop", "pool", "key_b")}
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
            item.setdefault("committed", 0)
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
    rel = _seg_path(job["id"], seq)
    disk = _ctx.fs.path(rel)
    if os.path.exists(disk) and os.path.getsize(disk) > 0:
        return True
    data = None
    last = None
    for attempt in range(SEG_RETRIES):
        if job["stop"].is_set():
            return False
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
    return True


def _run(job):
    jid = job["id"]
    try:
        job["started"] = int(__import__("time").time())

        # 阶段一：并发把分片拉到私有缓冲。已有文件的分片跳过（断点续传）。
        # 单片重试后仍失败不炸整个任务——记进 failed，其余照常下完，
        # 结束后若有失败片则标记 error，保留已下载缓冲供"继续下载"补片。
        job["status"] = "downloading"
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
                    fut.result()
                    with _lock:
                        job["done"] += 1
                        _persist()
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

        # 阶段二：把所有分片 remux 成 MKV。MKV 需要回填 Duration / 写 Cues，
        # 所以先写私有临时文件（可 seek），完成后再分块搬到 vfs 目标。
        job["status"] = "appending"
        _persist()
        total = len(job["segments"])

        # 从第一片探测编码参数（vpid/apid/宽高/SPS/AAC cfg）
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
        for seq in range(total):
            if job["stop"].is_set():
                mux.f.close()
                job["status"] = "stopped"
                _persist()
                return
            src = _ctx.fs.path(_seg_path(jid, seq))
            with open(src, "rb") as f:
                seg = f.read()
            # 解密后的分片已在缓冲；若原始是加密流，_pull_one 已解密写入
            mux.feed_ts(seg)
        mux.finalize()
        mux.f.close()

        # 流式搬到用户可见路径，避免整块读进内存。
        # 第一块用 write_bytes（覆盖清空旧文件），后续 append_bytes。
        size = os.path.getsize(tmp)
        first_chunk = True
        with open(tmp, "rb") as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                if first_chunk:
                    _ctx.vfs.write_bytes(job["out"], chunk)
                    first_chunk = False
                else:
                    _ctx.vfs.append_bytes(job["out"], chunk)
        os.remove(tmp)
        # MKV 已完成，分片缓冲不再需要
        for seq in range(total):
            p = _ctx.fs.path(_seg_path(jid, seq))
            if os.path.exists(p):
                os.remove(p)

        if job["stop"].is_set():
            job["status"] = "stopped"
            _persist()
            return

        job["bytes"] = size
        job["committed"] = total
        job["status"] = "done"
        job["finished"] = int(__import__("time").time())
        _persist()
        try:
            _ctx.notify("m3u8 下载完成", os.path.basename(job["out"]))
        except Exception as e:
            _log("notify: %s" % e)
    except Exception as e:
        job["status"] = "error"
        job["error"] = str(e)[:300]
        _persist()
        _log("job %s: %s" % (jid, job["error"]))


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
            if old and old["status"] in ("stopped", "error"):
                job = old
                job["status"] = "queued"
                job["error"] = ""
                job["threads"] = n
                job["stop"] = threading.Event()
                segdir = _ctx.fs.path("%s/%s" % (SEG_ROOT, jid))
                job["done"] = len([f for f in os.listdir(segdir)
                                   if f.endswith(".ts")]) if os.path.isdir(segdir) else 0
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
                    "stop": threading.Event(), "started": 0, "finished": 0,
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

    def clear(id=""):
        with _lock:
            job = _jobs.get(id)
            if not job:
                return {"ok": False, "error": "没有这个任务"}
            job["stop"].set()
            _jobs.pop(id, None)
        shutil.rmtree(_ctx.fs.path("%s/%s" % (SEG_ROOT, id)), ignore_errors=True)
        _persist()
        return {"ok": True}

    def cache():
        """列出私有目录里各任务的缓冲分片：数量、大小、时间，供排查续传。"""
        out = []
        try:
            roots = _ctx.fs.list(SEG_ROOT) or []
        except Exception:
            roots = []
        for d in roots:
            if not d.get("dir"):
                continue
            jid = d["name"]
            rel = "%s/%s" % (SEG_ROOT, jid)
            try:
                parts = _ctx.fs.list(rel) or []
            except Exception:
                parts = []
            files = [p for p in parts if not p.get("dir") and
                     (p.get("name", "").endswith(".ts") or p.get("name", "").endswith(".part"))]
            out.append({
                "id": jid,
                "count": len(files),
                "bytes": sum(int(p.get("size", 0)) for p in files),
                "mtime": max([int(p.get("mtime", 0)) for p in files] or [d.get("mtime", 0)]),
                "name": os.path.basename(_jobs[jid]["out"]) if jid in _jobs else "",
            })
        out.sort(key=lambda x: x["mtime"], reverse=True)
        return {"ok": True, "items": out, "count": len(out)}

    def clear_cache(id=""):
        if not id or "/" in id or ".." in id:
            return {"ok": False, "error": "无效的任务 id"}
        shutil.rmtree(_ctx.fs.path("%s/%s" % (SEG_ROOT, id)), ignore_errors=True)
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
