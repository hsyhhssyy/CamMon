import hashlib
import json
import logging
import re
import shutil
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import PurePosixPath

from cammon.importer import COPY_PREFIX, RecordingImporter, copy_key
from cammon.media import MediaTools
from cammon.naming import TZ, day_slices, is_minute_recording
from cammon.ownership import PathOwnership
from cammon.storage import CHUNK, LocalBackend, file_hash

log = logging.getLogger(__name__)


def recording_slices(row):
    end = row["start"] + row["duration"] if row["duration"] is not None else row["end"]
    return day_slices(row["start"], end)


def check_duration(row, duration):
    named = row["end"] - row["start"]
    tolerance = min(10, max(5, named * 0.02))
    if abs(duration - named) > tolerance:
        raise ValueError(f"录像时长与文件名时间区间不符: {row['path']} "
                         f"（文件名 {named:.3f} 秒，视频 {duration:.3f} 秒，容差 {tolerance:.3f} 秒）")


class Archiver(MediaTools):
    def enqueue(self, now: float | None = None) -> int:
        g = self.gateway
        today = datetime.fromtimestamp(now or time.time(), TZ).date()
        groups = {}
        with g.lock:
            for device in g.devices():
                cutoff = (today - timedelta(days=device["retention_days"] - 1)).isoformat()
                rows = g.db.all("SELECT * FROM recordings WHERE device_id=? AND kind='original' AND state='stored' "
                                "AND end>start ORDER BY start,id", (device["id"],))
                for row in rows:
                    for day, offset, length in recording_slices(row):
                        if day >= cutoff or g.db.one("SELECT * FROM coverage WHERE recording_id=? AND day=?", (row["id"], day)):
                            continue
                        # A queued/failed job owns its slices until successfully committed.
                        jobs = g.db.all("SELECT sources FROM archive_jobs WHERE device_id=? AND channel=? AND day=? "
                                        "AND status!='done'", (device["id"], row["channel"], day))
                        if any(row["id"] in [s["id"] for s in json.loads(j["sources"])] for j in jobs):
                            continue
                        key = (device["id"], row["channel"], day)
                        groups.setdefault(key, []).append({"id": row["id"], "offset": offset, "length": length})
            for (device_id, channel, day), sources in groups.items():
                manifest = json.dumps(sources, sort_keys=True, separators=(",", ":"))
                job_id = hashlib.sha256(f"{device_id}/{channel}/{day}/{manifest}".encode()).hexdigest()[:32]
                now_value = time.time()
                g.db.execute("INSERT OR IGNORE INTO archive_jobs(id,device_id,channel,day,sources,created_at,updated_at) "
                             "VALUES (?,?,?,?,?,?,?)", (job_id, device_id, channel, day, manifest, now_value, now_value))
        return len(groups)

    def repair_recycled_source(self, row):
        g = self.gateway
        backend = g.backend
        importer = RecordingImporter(g)
        ownership = PathOwnership(g)
        key = PurePosixPath(row["remote_path"])
        if key.parts.count(".deleted") != 1:
            raise ValueError(f"回收目录结构不明确，请检查 {key}")
        peer_key = PurePosixPath(*(part for part in key.parts if part != ".deleted")).as_posix()
        old = ownership.path(str(backend._path(str(key))))
        peer = ownership.path(str(backend._path(peer_key)))
        importer.folder(str(peer.parent))
        if not old.is_file() or not peer.is_file():
            raise ValueError(f"回收录像缺少可核实的正常目录文件: {peer_key}")
        before = (old.stat(), peer.stat())
        if not row["size"] or before[0].st_size != row["size"] or before[1].st_size < row["size"]:
            raise ValueError(f"回收录像与正常文件大小不匹配: {peer_key}")
        candidate = importer.candidate(peer)
        fields = ("channel", "start") if is_minute_recording(peer.name) else ("channel", "start", "end")
        if any(candidate[k] != row[k] for k in fields):
            raise ValueError(f"回收录像与正常文件的通道或时间不匹配: {peer_key}")
        ownership.check(peer.parent, row["device_id"])
        original_hash = hashlib.sha256()
        with old.open("rb") as prefix, peer.open("rb") as full:
            while block := prefix.read(CHUNK):
                backend.check_cancelled()
                original_hash.update(block)
                if full.read(len(block)) != block:
                    raise ValueError(f"回收录像与正常文件的内容不匹配: {peer_key}")
        if row["sha256"] and original_hash.hexdigest() != row["sha256"]:
            raise ValueError(f"回收文件与入库时的校验和不符: {key}")
        check_duration(row, self.probe(peer)["duration"])
        self._run_process([g.settings.ffmpeg, "-nostdin", "-v", "error", "-xerror", "-err_detect", "explode",
                           "-threads", str(g.settings.ffmpeg_threads), "-i", str(peer), "-map", "0:v:0",
                           "-an", "-vsync", "0", "-f", "null", "-"], timeout=24 * 3600)
        digest = file_hash(peer, g.stopping)
        with g.lock:
            for path, prior in zip((old, peer), before, strict=True):
                current = ownership.path(str(path)).stat()
                if (current.st_dev, current.st_ino, current.st_size, current.st_ctime_ns) != (
                        prior.st_dev, prior.st_ino, prior.st_size, prior.st_ctime_ns):
                    raise ValueError(f"修复校验期间文件发生变化: {path}")
            if g.backend is not backend or g.recording(row["id"]) != row:
                raise ValueError("修复校验期间录像记录或存储发生变化")
            if g.db.one("SELECT id FROM recordings WHERE remote_path=? AND id!=?", (peer_key, row["id"])):
                raise ValueError(f"正常文件已有独立录像记录，请人工核对: {peer_key}")
            linked = g.get_setting(copy_key(peer_key))
            if linked and linked["recording_id"] != row["id"]:
                raise ValueError(f"正常文件已关联其他录像: {peer_key}")
            g.db.execute("BEGIN IMMEDIATE")
            try:
                ownership.claim(peer.parent, row["device_id"])
                g.set_setting(f"repaired-source:{row['id']}", {"previous": str(key), "verified": peer_key})
                if linked:
                    g.db.execute("DELETE FROM settings WHERE key=?", (copy_key(peer_key),))
                g.db.execute("UPDATE recordings SET remote_path=?,size=?,sha256=?,thumbnail_path=NULL,"
                             "thumbnail_error=NULL,error=NULL WHERE id=?", (peer_key, before[1].st_size, digest, row["id"]))
                g.db.execute("COMMIT")
            except BaseException:
                g.db.execute("ROLLBACK")
                raise
        return g.recording(row["id"])

    def previous_packet_failures(self):
        # Older versions reported the temporary input number in FFmpeg errors.
        jobs = self.gateway.db.all("SELECT error,sources FROM archive_jobs WHERE status='failed' "
                                   "AND error LIKE '%corrupt input packet%' ORDER BY updated_at DESC")
        ids = []
        for job in jobs:
            match = re.search(r"/input-(\d+)\.mp4: corrupt input packet", job["error"])
            sources = json.loads(job["sources"])
            if match and int(match[1]) < len(sources):
                ids.append(sources[int(match[1])]["id"])
        return deque(dict.fromkeys(ids))

    def _ffmpeg(self, arguments: list[str]):
        command = [self.gateway.settings.ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-xerror", "-y"] + arguments
        self._run_process(command, timeout=24 * 3600, check_space=True)

    def process(self, job_id: str) -> bool:
        g = self.gateway
        with g.lock:
            job = g.db.one("SELECT * FROM archive_jobs WHERE id=?", (job_id,))
            backend = g.backend
            if not job or job["status"] == "done" or not backend:
                return False
            backend.stopping = g.stopping
            g.db.execute("UPDATE archive_jobs SET status='running',error=NULL,updated_at=?,attempts=attempts+1 WHERE id=?",
                         (time.time(), job_id))
        directory = g.work / job_id
        directory.mkdir(exist_ok=True)
        output = directory / "archive.mp4"
        remote = f"archives/{job['device_id']}/{job['channel']}/{job['day']}/{job_id}.mp4"
        sources = json.loads(job["sources"])
        thumbnail_path = None
        thumbnail_error = None
        thumbnail_key = f"thumbnails/archives/{job_id}.jpg"
        try:
            already_uploaded = bool(job["output_sha"] and backend.exists(remote) and
                                    backend.stat(remote) == job["output_size"] and backend.sha256(remote) == job["output_sha"])
            if already_uploaded:
                size, digest = job["output_size"], job["output_sha"]
                duration = sum(s["length"] for s in sources) / 60
                if backend.exists(thumbnail_key):
                    thumbnail_path = thumbnail_key
            else:
                parts = []
                width = height = None
                actual_sources = []
                expected = 0
                for i, source in enumerate(sources):
                    row = g.recording(source["id"])
                    if row["duration"] and not any(day == job["day"] for day, _, _ in recording_slices(row)):
                        continue
                    if isinstance(backend, LocalBackend) and ".deleted" in PurePosixPath(row["remote_path"]).parts:
                        row = self.repair_recycled_source(row)
                    source_path = directory / f"input-{i}.mp4"
                    with backend.reader(row["remote_path"]) as stream, source_path.open("wb") as local:
                        while data := stream.read(CHUNK):
                            backend.check_cancelled()
                            with g.lock:
                                g.reserve(len(data))
                                local.write(data)
                    metadata = self.probe(source_path)
                    check_duration(row, metadata["duration"])
                    g.db.execute("UPDATE recordings SET duration=? WHERE id=?", (metadata["duration"], row["id"]))
                    slices = day_slices(row["start"], row["start"] + metadata["duration"])
                    interval = next((item for item in slices if item[0] == job["day"]), None)
                    if interval is None:
                        source_path.unlink()
                        continue
                    _, offset, length = interval
                    actual_sources.append(dict(id=row["id"], offset=offset, length=length))
                    if width is None:
                        width, height = int(metadata["width"]) // 2 * 2, int(metadata["height"]) // 2 * 2
                    part = directory / f"part-{i}.mp4"
                    filters = f"setpts=(PTS-STARTPTS)/60,fps=25,scale={width}:{height}:force_original_aspect_ratio=decrease," \
                              f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,format=yuv420p"
                    self._ffmpeg([
                        "-threads", str(g.settings.ffmpeg_threads), "-ss", str(offset),
                        "-t", str(length), "-i", str(source_path), "-map", "0:v:0", "-an", "-vf", filters,
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
                        "-threads", str(g.settings.ffmpeg_threads), "-map_metadata", "-1", str(part),
                    ])
                    self.probe(part)
                    source_path.unlink()
                    parts.append(part)
                    expected += length / 60
                if not parts:
                    # The named interval crossed midnight but the actual video ended earlier.
                    g.db.execute("DELETE FROM archive_jobs WHERE id=?", (job_id,))
                    shutil.rmtree(directory)
                    return True
                sources = actual_sources
                manifests = g.settings.data_dir / "archive-manifests"
                manifests.mkdir(mode=0o700, exist_ok=True)
                manifest = manifests / f"{job_id}.txt"
                paths = [str(part.resolve()).replace("'", "'\\''") for part in parts]
                manifest.write_text("".join(f"file '{path}'\n" for path in paths))
                try:
                    self._ffmpeg(["-f", "concat", "-safe", "0", "-i", str(manifest), "-c", "copy", "-an",
                                  "-map_metadata", "-1", "-movflags", "+faststart", str(output)])
                finally:
                    manifest.unlink(missing_ok=True)
                metadata = self.probe(output)
                duration = metadata["duration"]
                if abs(duration - expected) > max(0.2, len(parts) / 25 + 0.1):
                    raise ValueError("归档视频时长校验失败")
                if metadata["codec_name"] != "h264":
                    raise ValueError("归档视频编码校验失败")
                size, digest = output.stat().st_size, file_hash(output, g.stopping)
                g.db.execute("UPDATE archive_jobs SET sources=?,output_size=?,output_sha=? WHERE id=?",
                             (json.dumps(sources), size, digest, job_id))
                thumbnail_path, thumbnail_error = g.thumbnails.prepare_import(
                    output, backend, destination=thumbnail_key)
                g.publish(output, remote, backend)
            start = datetime.combine(datetime.fromisoformat(job["day"]).date(), datetime.min.time(), TZ).timestamp()
            with g.lock:
                g.db.execute("BEGIN IMMEDIATE")
                try:
                    cursor = g.db.execute(
                        "INSERT INTO recordings(device_id,path,channel,start,end,day,kind,state,size,created_at,last_write,"
                        "remote_path,sha256,duration,job_id,thumbnail_path,thumbnail_error) "
                        "VALUES (?,?,?,?,?,?,'archive','stored',?,?,?,?,?,?,?,?,?)",
                        (job["device_id"], f"{job['channel']}_{job['day']}_{job_id}.mp4", job["channel"], start,
                         start + 86400, job["day"], size, time.time(), time.time(), remote, digest, duration, job_id,
                         thumbnail_path, thumbnail_error),
                    )
                    archive_id = cursor.lastrowid
                    for source in sources:
                        g.db.execute("INSERT OR IGNORE INTO coverage VALUES (?,?,?)", (source["id"], job["day"], job_id))
                    g.db.execute("UPDATE archive_jobs SET status='done',archive_id=?,updated_at=?,error=NULL WHERE id=?",
                                 (archive_id, time.time(), job_id))
                    g.db.execute("COMMIT")
                except Exception:
                    g.db.execute("ROLLBACK")
                    raise
            g.thumbnails.save(archive_id, output if output.exists() else None, backend)
            shutil.rmtree(directory)
            self.collect_originals()
            return True
        except Exception as exc:
            if g.db.one("SELECT status FROM archive_jobs WHERE id=?", (job_id,))["status"] == "done":
                # Publication/coverage committed successfully; cleanup cannot invalidate it.
                log.exception("Archive %s was published, but cleanup needs a retry", job_id)
                return True
            # Keep the failure timestamp so the worker can retry on the next local day.
            g.db.execute("UPDATE archive_jobs SET status='failed',error=?,retry_at=0,updated_at=? WHERE id=?",
                         (str(exc), time.time(), job_id))
            log.exception("Archive job %s failed", job_id)
            # Keep only the verified publication candidate, not huge source downloads, on failure.
            verified = g.db.one("SELECT output_sha FROM archive_jobs WHERE id=?", (job_id,))["output_sha"]
            for path in directory.iterdir():
                if path.name != "archive.mp4" or not verified:
                    path.unlink(missing_ok=True)
            return False

    def collect_originals(self):
        g = self.gateway
        if not g.backend:
            return
        backend = g.backend
        for directory in g.work.iterdir():
            if directory.is_dir() and g.db.one("SELECT id FROM archive_jobs WHERE id=? AND status='done'", (directory.name,)):
                shutil.rmtree(directory, ignore_errors=True)
        for row in g.db.all("SELECT * FROM recordings WHERE kind='original' AND state='stored' AND end>start AND retry_at<=?",
                            (time.time(),)):
            if g.stopping.is_set():
                return
            with g.lock:
                if any(h.recording_id == row["id"] for h in g.handles.values()):
                    continue
                days = recording_slices(row)
                coverage = [g.db.one("SELECT * FROM coverage WHERE recording_id=? AND day=?", (row["id"], day))
                            for day, _, _ in days]
                if not days or not all(coverage):
                    continue
                if g.metadata.configured:
                    # A reboot may lose memory. Historical originals stay until
                    # the permanent archive and every covered day are saved in PG.
                    confirmed = not g.db.metadata_pending("recordings", [row["id"]])
                    for item in coverage:
                        job = g.db.one("SELECT * FROM archive_jobs WHERE id=?", (item["job_id"],))
                        if (not job or job["status"] != "done" or job["archive_id"] is None
                            or g.db.metadata_pending("coverage", [row["id"], item["day"]])
                            or g.db.metadata_pending("archive_jobs", [item["job_id"]])
                            or g.db.metadata_pending("recordings", [job["archive_id"]])):
                            confirmed = False
                            break
                    if not confirmed:
                        continue
                g.db.execute("UPDATE recordings SET state='deleting' WHERE id=?", (row["id"],))
            # Network I/O cannot hold the camera write/namespace lock during an outage.
            try:
                try:
                    if not g.get_setting(f"repaired-source:{row['id']}") and ".deleted" not in PurePosixPath(row["remote_path"]).parts:
                        backend.remove(row["remote_path"])
                except FileNotFoundError:
                    pass
                with g.lock:
                    # Cameras must keep seeing the original path and attributes,
                    # or they can upload the same historical recording again.
                    g.db.execute("UPDATE recordings SET state='virtual',duration=coalesce(duration,end-start),"
                                 "error=NULL,retry_at=0 WHERE id=?", (row["id"],))
            except Exception as exc:
                g.db.execute("UPDATE recordings SET state='stored',error=?,retry_at=? WHERE id=?",
                             (str(exc), time.time() + 30, row["id"]))
                continue
        self.collect_import_copies()

    def collect_import_copies(self):
        g = self.gateway
        copies = g.db.all("SELECT key,value FROM settings WHERE key LIKE ?", (COPY_PREFIX + "%",))
        if not copies:
            return
        importer = RecordingImporter(g)
        backend = importer.backend
        backend.stopping = g.stopping
        for saved in copies:
            if g.stopping.is_set():
                return
            copy = json.loads(saved["value"])
            if copy["retry_at"] > time.time():
                continue
            with g.lock:
                original = g.db.one("SELECT * FROM recordings WHERE id=? AND state='virtual'",
                                    (copy["recording_id"],))
                if not original:
                    continue
                days = recording_slices(original)
                if not days:
                    continue
                confirmed = True
                for day, _, _ in days:
                    coverage = g.db.one(
                        "SELECT c.job_id,j.archive_id FROM coverage c JOIN archive_jobs j ON j.id=c.job_id "
                        "JOIN recordings a ON a.id=j.archive_id WHERE c.recording_id=? AND c.day=? "
                        "AND j.status='done' AND a.kind='archive' AND a.state='stored'", (original["id"], day),
                    )
                    if not coverage or (g.metadata.configured and (
                        g.db.metadata_pending("coverage", [original["id"], day])
                        or g.db.metadata_pending("archive_jobs", [coverage["job_id"]])
                        or g.db.metadata_pending("recordings", [coverage["archive_id"]])
                    )):
                        confirmed = False
                        break
                if not confirmed or (g.metadata.configured and (
                    g.db.metadata_pending("settings", [saved["key"]])
                    or g.db.metadata_pending("recordings", [original["id"]])
                )):
                    continue
            try:
                source = importer.root / copy["remote_path"]
                importer.folder(str(source.parent))
                try:
                    if source.is_symlink() or not source.is_file():
                        if source.exists() or source.is_symlink():
                            raise ValueError("副本已变为符号链接或非普通文件，已保留")
                        raise FileNotFoundError(source)
                    if source.stat().st_size != copy["size"] or file_hash(source, g.stopping) != copy["sha256"]:
                        raise ValueError("副本内容已改变，已保留文件，请手工检查")
                    backend.remove(copy["remote_path"])
                except FileNotFoundError:
                    pass
                g.db.execute("DELETE FROM settings WHERE key=?", (saved["key"],))
            except (OSError, ValueError) as exc:
                copy.update(error=str(exc), retry_at=time.time() + 30)
                g.set_setting(saved["key"], copy)


class Worker:
    def __init__(self, gateway):
        self.gateway = gateway
        self.archiver = Archiver(gateway)
        self.repair_ids = self.archiver.previous_packet_failures()
        self.stopping = gateway.stopping
        self.thread = threading.Thread(target=self.run, name="retention-worker", daemon=True)

    def start(self):
        self.thread.start()

    def tick(self):
        g = self.gateway
        g.seal_candidates()
        if g.backend:
            g.backend.stopping = self.stopping
            for row in g.db.all("SELECT id FROM recordings WHERE state='pending' AND retry_at<=?", (time.time(),)):
                if self.stopping.is_set():
                    return
                g.flush_one(row["id"])
            if self.repair_ids and isinstance(g.backend, LocalBackend):
                row = g.recording(self.repair_ids.popleft())
                if row["state"] == "stored" and ".deleted" in PurePosixPath(row["remote_path"]).parts:
                    try:
                        self.archiver.repair_recycled_source(row)
                    except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
                        g.db.execute("UPDATE recordings SET error=? WHERE id=?", (str(exc), row["id"]))
                    return
            now = datetime.fromtimestamp(time.time(), TZ)
            last = g.get_setting("last_archive_enqueue")
            if now.hour >= 2 and last != now.date().isoformat():
                self.archiver.enqueue()
                g.set_setting("last_archive_enqueue", now.date().isoformat())
            # The most recent 02:00 cycle includes failures from earlier calendar days.
            cycle = now if now.hour >= 2 else now - timedelta(days=1)
            cutoff = cycle.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            job = g.db.one("SELECT id FROM archive_jobs WHERE (status='queued' AND retry_at<=?) "
                           "OR (status='failed' AND updated_at<?) "
                           "ORDER BY CASE status WHEN 'queued' THEN 0 ELSE 1 END, "
                           "CASE status WHEN 'failed' THEN updated_at ELSE created_at END,id LIMIT 1",
                           (now.timestamp(), cutoff))
            if job and not self.stopping.is_set():
                self.archiver.process(job["id"])
            self.archiver.collect_originals()

    def run(self):
        while not self.stopping.is_set():
            try:
                self.tick()
                self.gateway.worker_error = None
            except Exception as exc:
                self.gateway.worker_error = str(exc)
                log.exception("Background worker failed")
            self.stopping.wait(self.gateway.settings.worker_interval_seconds)

    def stop(self):
        self.stopping.set()
        # Finish/cancel the current bounded network operation before SQLite is closed.
        self.thread.join()
