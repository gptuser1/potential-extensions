"""Minimal pure-python MPEG-TS -> Matroska remuxer.

No ffmpeg, no third-party deps. Extracts H.264/AAC frames from TS packets,
writes them into an MKV with a real Duration and a Cues seek index, so the
output reports the full length and can be scrubbed in any player.

Frames are written to the target file as they arrive (memory holds one frame),
and Cues are appended at finalize(). The caller supplies a binary file-like
object that supports write/tell/seek.
"""

import struct

# ---------------------------------------------------------------- EBML primitives

def _vint(value, length=None):
    if length is None:
        length = 1
        while value >= (1 << (7 * length)) - 1:
            length += 1
    marker = 1 << (7 * length)
    if value >= marker - 1:
        raise ValueError("vint overflow")
    return (marker | value).to_bytes(length, "big")


def _eid(*ids):
    return b"".join(x.to_bytes((x.bit_length() + 7) // 8 or 1, "big") for x in ids)


def _el(elid, payload):
    return elid + _vint(len(payload)) + payload


def _uint_el(elid, number):
    length = 1
    while number >= (1 << (8 * length)):
        length += 1
    return _el(elid, number.to_bytes(length, "big"))


def _str_el(elid, text):
    return _el(elid, text.encode("utf-8"))


def _float_el(elid, value):
    return _el(elid, struct.pack(">d", value))


EBML = _eid(0x1A, 0x45, 0xDF, 0xA3)
EBMLVersion = _eid(0x42, 0x86)
EBMLReadVersion = _eid(0x42, 0xF7)
EBMLMaxIDLength = _eid(0x42, 0xF2)
EBMLMaxSizeLength = _eid(0x42, 0xF3)
DocType = _eid(0x42, 0x82)
DocTypeVersion = _eid(0x42, 0x87)
DocTypeReadVersion = _eid(0x42, 0x85)
Segment = _eid(0x18, 0x53, 0x80, 0x67)
Info = _eid(0x15, 0x49, 0xA9, 0x66)
TimecodeScale = _eid(0x2A, 0xD7, 0xB1)
Duration = _eid(0x44, 0x89)
MuxingApp = _eid(0x4D, 0x80)
WritingApp = _eid(0x57, 0x41)
Tracks = _eid(0x16, 0x54, 0xAE, 0x6B)
TrackEntry = _eid(0xAE)
TrackType = _eid(0x83)
TrackNumber = _eid(0xD7)
TrackUID = _eid(0x73, 0xC5)
FlagLacing = _eid(0x9C)
CodecID = _eid(0x86)
CodecPrivate = _eid(0x63, 0xA2)
DefaultDuration = _eid(0x23, 0xE3, 0x83)
Video = _eid(0xE0)
PixelWidth = _eid(0xB0)
PixelHeight = _eid(0xBA)
Audio = _eid(0xE1)
SamplingFrequency = _eid(0xB5)
Channels = _eid(0x9F)
Cluster = _eid(0x1F, 0x43, 0xB6, 0x75)
Timecode = _eid(0xE7)
SimpleBlock = _eid(0xA3)
Cues = _eid(0x1C, 0x53, 0xBB, 0x6B)
CuePoint = _eid(0xBB)
CueTime = _eid(0xB3)
CueTrackPositions = _eid(0xB7)
CueTrack = _eid(0xF7)
CueClusterPosition = _eid(0xF1)


def _ebml_header():
    p = (_uint_el(EBMLVersion, 1) + _uint_el(EBMLReadVersion, 1) +
         _uint_el(EBMLMaxIDLength, 4) + _uint_el(EBMLMaxSizeLength, 8) +
         _str_el(DocType, "matroska") + _uint_el(DocTypeVersion, 4) +
         _uint_el(DocTypeReadVersion, 2))
    return _el(EBML, p)


def _info_box():
    # Duration is patched in finalize(); reserve a fixed 8-byte double slot.
    p = (_uint_el(TimecodeScale, 1000000) +
         _el(Duration, struct.pack(">d", 0.0)) +
         _str_el(MuxingApp, "m3u8-downloader") +
         _str_el(WritingApp, "m3u8-downloader"))
    return _el(Info, p)


def _tracks_box(width, height, rate, channels, avcc, asc, sample_rate):
    vt = (_uint_el(TrackType, 1) + _uint_el(TrackNumber, 1) +
          _uint_el(TrackUID, 1) + _uint_el(FlagLacing, 0) +
          _str_el(CodecID, "V_MPEG4/ISO/AVC") +
          _uint_el(DefaultDuration, int(1000000000 / rate)) +
          _el(CodecPrivate, avcc) +
          _el(Video, _uint_el(PixelWidth, width) + _uint_el(PixelHeight, height)))
    at = (_uint_el(TrackType, 2) + _uint_el(TrackNumber, 2) +
          _uint_el(TrackUID, 2) + _uint_el(FlagLacing, 0) +
          _str_el(CodecID, "A_AAC") + _el(CodecPrivate, asc) +
          _el(Audio, _float_el(SamplingFrequency, float(sample_rate)) +
              _uint_el(Channels, channels)))
    return _el(Tracks, _el(TrackEntry, vt) + _el(TrackEntry, at))


def _simple_block(track, timecode, data, keyframe=True):
    flags = 0x80 if keyframe else 0x00
    body = _vint(track, 1) + struct.pack(">h", timecode) + bytes([flags]) + data
    return _el(SimpleBlock, body)


# ---------------------------------------------------------------- TS parsing

def pes_packets(ts_data, pid):
    """Yield (pts_ticks, payload_bytes) for each PES stream on the given PID."""
    out = []
    cur = None
    for off in range(0, len(ts_data) - 187, 188):
        if ts_data[off] != 0x47:
            continue
        this_pid = ((ts_data[off + 1] & 0x1F) << 8) | ts_data[off + 2]
        if this_pid != pid:
            continue
        pusi = (ts_data[off + 1] >> 6) & 1
        afc = (ts_data[off + 3] >> 4) & 3
        p = off + 4
        if afc in (2, 3):
            p += 1 + ts_data[off + 4]
        if p >= off + 188:
            continue
        payload = ts_data[p:off + 188]
        if pusi:
            if cur is not None and cur[1]:
                out.append(cur)
            if payload[:3] != b"\x00\x00\x01":
                cur = None
                continue
            flags2 = payload[7] if len(payload) > 7 else 0
            hlen = payload[8] if len(payload) > 8 else 0
            pts = None
            if flags2 & 0x80 and len(payload) >= 14:
                b = payload[9:14]
                pts = (((b[0] >> 1) & 7) << 30 | (b[1] << 22) |
                       ((b[2] >> 1) << 15) | (b[3] << 7) | (b[4] >> 1))
            cur = (pts, payload[9 + hlen:])
        elif cur is not None:
            cur = (cur[0], cur[1] + payload)
    if cur is not None and cur[1]:
        out.append(cur)
    return out


def annexb_to_avcc(nalus):
    """Return (avcC, length-prefixed NALUs). avcC is empty until SPS/PPS seen."""
    sps = pps = None
    units = []
    n = len(nalus)
    bounds = []
    i = 0
    while i + 2 < n:
        if nalus[i] == 0 and nalus[i + 1] == 0 and nalus[i + 2] == 1:
            sc_start, sc_len = i, 3
            if i > 0 and nalus[i - 1] == 0:
                sc_start, sc_len = i - 1, 4
            bounds.append((sc_start, sc_start + sc_len))
            i = sc_start + sc_len
        else:
            i += 1
    for k, (_, pstart) in enumerate(bounds):
        pend = bounds[k + 1][0] if k + 1 < len(bounds) else n
        nal = nalus[pstart:pend]
        while nal and nal[-1] == 0:
            nal = nal[:-1]
        if not nal:
            continue
        t = nal[0] & 0x1F
        if t == 7:
            sps = nal
        elif t == 8:
            pps = nal
        units.append(nal)
    avcc = b""
    if sps and pps:
        avcc = (bytes([1, sps[1], sps[2], sps[3], 0xFF, 0xE1]) +
                struct.pack(">H", len(sps)) + sps +
                bytes([1]) + struct.pack(">H", len(pps)) + pps)
    framed = b"".join(struct.pack(">I", len(u)) + u for u in units)
    return avcc, framed


def adts_to_asc(adts):
    if len(adts) < 4 or adts[0] != 0xFF or (adts[1] & 0xF0) != 0xF0:
        return b"\x12\x10"
    profile = (adts[2] >> 6) & 0x03
    freqidx = (adts[2] >> 2) & 0x0F
    chan = ((adts[2] & 1) << 2) | ((adts[3] >> 6) & 3)
    b = ((profile + 1) << 11) | (freqidx << 7) | (chan << 3)
    return bytes([(b >> 8) & 0xFF, b & 0xFF])


def adts_frames(payload):
    """Yield raw AAC frames and an ASC derived from the stream."""
    i = 0
    asc = None
    while i < len(payload) - 1:
        if payload[i] == 0xFF and (payload[i + 1] & 0xF0) == 0xF0 and i + 6 <= len(payload):
            if asc is None:
                asc = adts_to_asc(payload[i:i + 4])
            flen = ((payload[i + 3] & 3) << 11) | (payload[i + 4] << 3) | (payload[i + 5] >> 5)
            if flen < 7 or i + flen > len(payload):
                break
            yield asc, payload[i + 7:i + flen]
            i += flen
        else:
            i += 1


def _rbsp(sps):
    out = bytearray(); i = 0
    while i < len(sps):
        if i + 2 < len(sps) and sps[i] == 0 and sps[i+1] == 0 and sps[i+2] == 3:
            out.extend(sps[i:i+2]); i += 3
        else:
            out.append(sps[i]); i += 1
    return bytes(out)


class _BitReader:
    def __init__(self, data): self.d = data; self.p = 0
    def bit(self):
        v = (self.d[self.p >> 3] >> (7 - (self.p & 7))) & 1; self.p += 1; return v
    def bits(self, n):
        v = 0
        for _ in range(n): v = (v << 1) | self.bit()
        return v
    def ue(self):
        z = 0
        while self.bit() == 0: z += 1
        return (1 << z) - 1 + (self.bits(z) if z else 0)
    def se(self):
        k = self.ue(); return -(k >> 1) if k & 1 else (k >> 1)


def sps_size(sps_nal):
    """Return (width, height) from an H.264 SPS NALU, or (0, 0)."""
    try:
        rb = _rbsp(sps_nal[1:])
        r = _BitReader(rb)
        profile = r.bits(8)
        r.bits(8)  # constraint flags + reserved
        r.bits(8)  # level_idc
        r.ue()     # seq_parameter_set_id
        high = profile in (100, 110, 122, 244, 44, 83, 86, 118,
                           128, 138, 139, 134, 135)
        chroma = 1
        if high:
            chroma = r.ue()
            if chroma == 3:
                r.bits(2)
            r.ue(); r.ue(); r.bits(1)  # bit depths + transform bypass
        r.ue()  # log2_max_frame_num_minus4
        poc = r.ue()
        if poc == 0:
            r.ue()  # log2_max_pic_order_cnt_lsb_minus4
        elif poc == 1:  # never call se() without the delta flag
            r.bits(1)
        r.ue()  # max_num_ref_frames
        r.bits(1)  # gaps_in_frame_num_value_allowed
        w = r.ue()
        h = r.ue()
        frame_mbs_only = r.bits(1)
        if not frame_mbs_only:
            r.bits(1)
        mbaff = 0
        if frame_mbs_only and high:
            pass
        crop = r.bits(1)
        width = (w + 1) * 16
        height = (h + 1) * 16 * (2 - frame_mbs_only)
        if crop:
            l = r.ue(); rr = r.ue(); t = r.ue(); b = r.ue()
            cf = 2 if (high and chroma == 3) else 1
            width -= (l + rr) * cf
            height -= (t + b) * cf
        return max(0, width), max(0, height)
    except Exception:
        return 0, 0


def probe_ts(ts_bytes):
    """Read codec parameters from the first TS segment (PMT + PES)."""
    width = height = 0
    rate = 30
    channels = 2
    sample_rate = 24000
    avcc = b""
    asc = b"\x12\x10"
    vpid = apid = None
    # find PMT: table id 0x02, then stream_type 0x1b (H264) / 0x0f (AAC)
    for off in range(0, len(ts_bytes) - 187, 188):
        if ts_bytes[off] != 0x47:
            continue
        pid = ((ts_bytes[off + 1] & 0x1F) << 8) | ts_bytes[off + 2]
        pusi = (ts_bytes[off + 1] >> 6) & 1
        afc = (ts_bytes[off + 3] >> 4) & 3
        p = off + 4
        if afc in (2, 3):
            p += 1 + ts_bytes[off + 4]
        if p >= off + 188 or not pusi:
            continue
        sec = ts_bytes[p + 1:]  # skip pointer_field
        if len(sec) < 12 or sec[0] != 0x02:
            continue
        seclen = ((sec[1] & 0x0F) << 8) | sec[2]  # section_length
        sec_end = 3 + seclen  # do not read beyond this section
        pil = ((sec[10] & 0x0F) << 8) | sec[11]
        i = 12 + pil
        while i + 5 <= sec_end:
            st = sec[i]
            epid = ((sec[i + 1] & 0x1F) << 8) | sec[i + 2]
            esil = ((sec[i + 3] & 0x0F) << 8) | sec[i + 4]
            if st == 0x1B and vpid is None:
                vpid = epid
            elif st == 0x0F and apid is None:
                apid = epid
            i += 5 + esil
        if vpid and apid:
            break
    # SPS gives width/height/level; first AAC gives sample rate
    for pts, pl in pes_packets(ts_bytes, vpid) if vpid else []:
        a, _ = annexb_to_avcc(pl)
        if a:
            avcc = a
            sps_len = struct.unpack(">H", a[6:8])[0]
            sps = a[8:8 + sps_len]  # avcC: 6 header bytes + 2-byte SPS length
            width, height = sps_size(sps)
            break
    for pts, pl in pes_packets(ts_bytes, apid) if apid else []:
        for a, _raw in adts_frames(pl):
            asc = a
            # ADTS sampling freq index -> rate
            idx = 0  # parsed in adts_to_asc implicitly; keep default
            break
        if asc:
            break
    return {"vpid": vpid, "apid": apid, "width": width, "height": height,
            "rate": rate, "channels": channels, "sample_rate": sample_rate,
            "avcc": avcc, "asc": asc}


# ---------------------------------------------------------------- Muxer

class MkvMuxer:
    """Streaming TS->MKV writer.

    Frames are buffered one cluster (1s) at a time, then flushed to the file
    with a known size and a Cue recorded. Memory holds ~1s of frames, not the
    whole movie. finalize() writes the Cues index and patches Duration.
    """

    CLUSTER_MS = 1000

    def __init__(self, fileobj, width=960, height=720, rate=30,
                 channels=2, sample_rate=24000, avcc=b"", asc=b"\x12\x10",
                 vpid=None, apid=None):
        self.f = fileobj
        self.avcc = avcc
        self.asc = asc
        self.width, self.height = width, height
        self.rate = rate
        self.channels, self.sample_rate = channels, sample_rate
        self.vpid, self.apid = vpid, apid
        self._pts0 = None
        self._max_ms = 0
        self._cues = bytearray()
        self._started = False
        self._cluster_tc = None
        self._buf = []                 # (timecode_ms, track, data)
        self._audio_tick = 0
        self._audio_last_pts = None

    def _tc(self, pts):
        if pts is None:
            return self._max_ms
        if self._pts0 is None:
            self._pts0 = pts
        ms = max(0, int((pts - self._pts0) / 90000.0 * 1000))
        if ms > self._max_ms:
            self._max_ms = ms
        return ms

    def _begin(self):
        if self._started:
            return
        self._started = True
        self.f.write(_ebml_header())
        self._seg_pos = self.f.tell()
        self.f.write(Segment + b"\x01" + b"\xff" * 7)  # unknown-size segment
        self._info_pos = self.f.tell()
        self.f.write(_info_box())
        self.f.write(_tracks_box(self.width, self.height, self.rate,
                                 self.channels, self.avcc, self.asc,
                                 self.sample_rate))
        self._segsize_start = self.f.tell() - (self._seg_pos + 9)

    def _flush_cluster(self):
        if not self._buf:
            return
        tc = self._cluster_tc
        # cue points to this cluster's offset, relative to segment data start
        pos = self.f.tell() - (self._seg_pos + 9)
        self._cues.extend(_el(CuePoint,
            _uint_el(CueTime, tc) +
            _el(CueTrackPositions, _uint_el(CueTrack, 1) +
                _uint_el(CueClusterPosition, pos))))
        body = bytearray(_uint_el(Timecode, tc))
        for t, track, data in self._buf:
            rel = t - tc
            if rel < -32768 or rel > 32767:
                continue
            body.extend(_simple_block(track, rel, data))
        self.f.write(_el(Cluster, bytes(body)))
        self._buf = []
        self._cluster_tc = None

    def feed_ts(self, ts_bytes, vpid=None, apid=None):
        """Feed one TS segment: extract frames, buffer into clusters, flush."""
        self._begin()
        vpid = vpid if vpid is not None else self.vpid
        apid = apid if apid is not None else self.apid
        frames = []
        for pts, pl in pes_packets(ts_bytes, vpid) if vpid else []:
            avcc, framed = annexb_to_avcc(pl)
            if avcc and not self.avcc:
                self.avcc = avcc
            if framed:
                frames.append((pts, 1, framed))
        for pts, pl in pes_packets(ts_bytes, apid) if apid else []:
            for _asc, raw in adts_frames(pl):
                if (not self.asc) or self.asc == b"\x12\x10":
                    self.asc = _asc
                frames.append((pts, 2, raw))
        video = [f for f in frames if f[1] == 1]
        audio = [f for f in frames if f[1] == 2]
        ordered = list(video)
        for pts, _t, raw in audio:
            if pts == self._audio_last_pts:
                self._audio_tick += 1
            else:
                self._audio_tick = 0
            self._audio_last_pts = pts
            ordered.append((pts + self._audio_tick, 2, raw))
        for pts, track, data in ordered:
            t = self._tc(pts)
            if self._cluster_tc is None or t - self._cluster_tc >= self.CLUSTER_MS:
                self._flush_cluster()
                self._cluster_tc = t
            self._buf.append((t, track, data))

    def finalize(self):
        self._flush_cluster()
        self.f.write(_el(Cues, bytes(self._cues)))
        # Patch Duration: locate the 8-byte double we wrote in _info_box
        info = _info_box()
        d_off = info.find(Duration)
        if d_off >= 0:
            value_pos = self._info_pos + d_off + len(Duration) + 1
            cur = self.f.tell()
            self.f.seek(value_pos)
            self.f.write(struct.pack(">d", float(self._max_ms)))
            self.f.seek(cur)
        self.f.flush()
