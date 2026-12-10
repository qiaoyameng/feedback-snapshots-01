# -*- coding: utf-8 -*-
"""
GSB1109-PERSONAL-63015 forensic kit - byte-level BIFF8 / OLE2 helpers.

This module is deliberately dependency-free (Python stdlib only) so that the
sample workbooks can be regenerated and the record-level diagnosis replayed
without trusting any particular XLS reader implementation.

It provides:
  * minimal BIFF record framing and a minimal but standards-shaped CFB/OLE2
    writer (enough for one "Workbook" stream);
  * an independent BIFF record walker with explicit truncation detection;
  * a strict SST/CONTINUE decoder that keeps a per-fragment trace and reports
    seam anomalies;
  * a small independent CFB extractor used to cross-check xlrd's CompDoc.

The oracle constants for the case live in build_samples.py / diagnose.py.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# BIFF record codes used by this case
# ---------------------------------------------------------------------------

REC_BOF = 0x0809
REC_EOF = 0x000A
REC_CODEPAGE = 0x0042
REC_WINDOW1 = 0x003D
REC_FONT = 0x0031
REC_XF = 0x00E0
REC_SST = 0x00FC
REC_CONTINUE = 0x003C
REC_EXTSST = 0x00FF
REC_BOUNDSHEET = 0x0085
REC_DIMENSIONS = 0x0200
REC_LABELSST = 0x00FD
REC_FORMAT = 0x041E

CODE_NAMES: Dict[int, str] = {
    REC_BOF: "BOF",
    REC_EOF: "EOF",
    REC_CODEPAGE: "CODEPAGE",
    REC_WINDOW1: "WINDOW1",
    REC_FONT: "FONT",
    REC_XF: "XF",
    REC_SST: "SST",
    REC_CONTINUE: "CONTINUE",
    REC_EXTSST: "EXTSST",
    REC_BOUNDSHEET: "BOUNDSHEET",
    REC_DIMENSIONS: "DIMENSIONS",
    REC_LABELSST: "LABELSST",
    REC_FORMAT: "FORMAT",
}

# BIFF8 BOF data modelled on the bytes emitted by real BIFF8 writers:
# wVer=0x0600, wType, wBuild=0x001F, wBuildYear=0x07CD, dwHistory=0,
# dwLowestBiff=0.
def bof_record(stream_type: int) -> bytes:
    data = struct.pack("<HHHHII", 0x0600, stream_type, 0x001F, 0x07CD, 0, 0)
    return record(REC_BOF, data)


def eof_record() -> bytes:
    return record(REC_EOF, b"")


def codepage_record() -> bytes:
    # 1200 = UTF-16 (BIFF8); xlrd derives unicode anyway from BOF version.
    return record(REC_CODEPAGE, struct.pack("<H", 1200))


def window1_record() -> bytes:
    # Copied shape from a real BIFF8 sample (tests/samples/issue20.xls).
    data = bytes.fromhex("000000006054cb2538000000000001005802")
    return record(REC_WINDOW1, data)


def font_record(name: str = "Sans", bold: bool = False) -> bytes:
    # Exact BIFF8 FONT payload shape accepted by xlrd.formatting.handle_font:
    # <HHHHHBBB> fixed fields (13 bytes), one reserved byte at offset 13,
    # then XLUnicodeString with 1-byte cch + 1-byte options + compressed name.
    dy_height = 200  # 10 pt
    option_flags = 0x0001 if bold else 0x0000  # xlrd maps grbit bit0 -> bold
    icv_colour = 0x0008  # system window text
    weight = 700 if bold else 400
    fixed = struct.pack("<HHHHHBBB", dy_height, option_flags, icv_colour,
                        weight, 0, 0, 0, 0)
    name_bytes = name.encode("latin-1")
    data = fixed + b"\x00" + struct.pack("<BB", len(name_bytes), 0x00) + name_bytes
    return record(REC_FONT, data)


def default_xf_record() -> bytes:
    # A valid 20-byte BIFF8 XF copied from tests/samples/issue20.xls (XF #0).
    data = bytes.fromhex("00000000f5ff200000000000000000000000c020")
    assert len(data) == 20
    return record(REC_XF, data)


def boundsheet_record(name: str, sheet_stream_offset: int) -> bytes:
    # BIFF8 BOUNDSHEET: lbPlyPos(4) + hsState(1) + dt(1) + XLUnicodeString
    # with 1-byte cch, 1-byte flags (0 = compressed), then name bytes.
    name_bytes = name.encode("utf-16-le")
    flags = 0x01  # uncompressed UTF-16 so any CJK sheet name is exact
    payload = struct.pack("<iBB", sheet_stream_offset, 0x00, 0x00)
    payload += struct.pack("<BB", len(name), flags) + name_bytes
    return record(REC_BOUNDSHEET, payload)


def dimensions_record(n_rows: int, n_cols: int) -> bytes:
    # rwMic(4)=0, rwMac(4)=n_rows, colMic(2)=0, colMac(2)=n_cols, reserved(2)
    payload = struct.pack("<IIHHH", 0, n_rows, 0, n_cols, 0)
    assert len(payload) == 14
    return record(REC_DIMENSIONS, payload)


def labelsst_record(row: int, col: int, xf_index: int, sst_index: int) -> bytes:
    payload = struct.pack("<HHHi", row, col, xf_index, sst_index)
    assert len(payload) == 10
    return record(REC_LABELSST, payload)


def format_record(format_index: int, format_text: str) -> bytes:
    # BIFF8 FORMAT: ifmt(2) + XLUnicodeString with 1-byte cch/options.
    name_bytes = format_text.encode("latin-1")
    payload = struct.pack("<H", format_index) + struct.pack(
        "<BB", len(name_bytes), 0x00) + name_bytes
    return record(REC_FORMAT, payload)


def record(code: int, data: bytes) -> bytes:
    return struct.pack("<HH", code, len(data)) + data


# ---------------------------------------------------------------------------
# Independent BIFF record walker
# ---------------------------------------------------------------------------

@dataclass
class Record:
    code: int
    length: int
    data: bytes
    header_offset: int          # offset of the 4-byte record header in blob
    data_offset: int            # offset of payload in blob
    complete: bool               # False if declared payload runs past EOF
    header_complete: bool = True

    @property
    def name(self) -> str:
        return CODE_NAMES.get(self.code, "0x%04X" % self.code)

    @property
    def end_offset(self) -> int:
        return self.data_offset + self.length


def walk_records(blob: bytes, start: int = 0) -> Tuple[List[Record], Optional[Dict]]:
    """Walk framed BIFF records.

    Returns (records, truncation_info).  ``truncation_info`` is None when the
    whole blob is consumed by complete records; otherwise a dict describing the
    first incomplete header/record at the tail.
    """
    records: List[Record] = []
    pos = start
    trunc: Optional[Dict] = None
    n = len(blob)
    while pos < n:
        header_off = pos
        if n - pos < 4:
            trunc = {
                "kind": "short_record_header",
                "offset": header_off,
                "available": n - pos,
                "needed": 4,
                "code": None,
                "declared_length": None,
                "trailing_bytes": blob[pos:].hex(),
            }
            break
        code, length = struct.unpack_from("<HH", blob, pos)
        data_off = pos + 4
        if data_off + length > n:
            available = max(0, n - data_off)
            records.append(Record(code, length, blob[data_off:n],
                                 header_off, data_off, complete=False))
            trunc = {
                "kind": "short_record_data",
                "offset": header_off,
                "record": CODE_NAMES.get(code, "0x%04X" % code),
                "code": code,
                "declared_length": length,
                "available_payload": available,
                "missing_bytes": data_off + length - n,
                "payload_hex_prefix": blob[data_off:n].hex(),
            }
            break
        records.append(Record(code, length, blob[data_off:data_off + length],
                             header_off, data_off, complete=True))
        pos = data_off + length
    return records, trunc


def find_sheet_substreams(records: List[Record]) -> List[Dict]:
    """Group records into BIFF substreams begun by BOF (globals type 0x05 and
    worksheet type 0x10).  Returns lightweight spans with absolute offsets."""
    streams = []
    current = None
    for rec in records:
        if rec.code == REC_BOF and rec.length >= 4:
            version, stype = struct.unpack_from("<HH", rec.data, 0)
            current = {
                "bof_offset": rec.header_offset,
                "version": version,
                "type": stype,
                "records": [],
            }
            streams.append(current)
        if current is not None:
            current["records"].append(rec)
            if rec.code == REC_EOF and rec.complete:
                current = None
    return streams


# ---------------------------------------------------------------------------
# Strict SST / CONTINUE decoder with fragment trace
# ---------------------------------------------------------------------------

@dataclass
class StringFragment:
    segment_index: int          # index into datatab (0 = SST payload)
    record_code: int            # SST or CONTINUE
    payload_offset: int         # offset inside that record payload
    flags: Optional[int]         # continuation flags byte, where applicable
    encoding: str               # "utf-16-le" or "latin-1-compressed"
    nchars_taken: int
    bytes_taken: int
    text: str


@dataclass
class DecodedString:
    index: int
    declared_nchars: int
    initial_options: int
    rich_text: bool
    phonetic_ext: bool
    rt_count: int
    ext_size: int
    text: str
    fragments: List[StringFragment] = field(default_factory=list)
    anomalies: List[str] = field(default_factory=list)
    end_segment: int = 0
    end_pos: int = 0


class SSTDecodeError(Exception):
    pass


def decode_sst_table(sst_payload: bytes, continue_payloads: List[bytes],
                     expected_count: Optional[int] = None,
                     strict: bool = True) -> Tuple[List[DecodedString], List[str], List[dict]]:
    """Decode the SST string table from its physical record payloads.

    ``sst_payload`` is the SST record data (starts with the two uint32 counts).
    ``continue_payloads`` are the data of the following CONTINUE records.

    The grammar implemented here matches the BIFF8 SST layout and the
    state-dependent CONTINUE flag rule: a CONTINUE that resumes *character
    data* starts with one flags byte; runs / ExtRst are read raw across
    boundaries.  Every seam transition is recorded for the diagnosis.

    Returns (strings, global_anomalies, seam_trace).
    """
    datatab = [sst_payload] + list(continue_payloads)
    codes = [REC_SST] + [REC_CONTINUE] * len(continue_payloads)
    ndatas = len(datatab)
    global_anomalies: List[str] = []
    seam_trace: List[dict] = []

    if len(sst_payload) < 8:
        raise SSTDecodeError("SST payload shorter than 8-byte count header")
    total_refs, unique_count = struct.unpack_from("<II", sst_payload, 0)
    if expected_count is None:
        expected_count = unique_count

    strings: List[DecodedString] = []
    datainx = 0
    data = datatab[0]
    datalen = len(data)
    pos = 8  # skip cstTotal + cstUnique

    for string_index in range(expected_count):
        anomalies: List[str] = []
        if pos + 2 > datalen:
            raise SSTDecodeError(
                "string #%d: cannot read cch at segment %d pos %d (len %d)"
                % (string_index, datainx, pos, datalen))
        nchars = struct.unpack_from("<H", data, pos)[0]
        pos += 2
        if pos >= datalen:
            raise SSTDecodeError("string #%d: missing options byte" % string_index)
        options = data[pos]
        pos += 1
        rt_count = 0
        ext_size = 0
        if options & 0x08:  # fRichSt
            if pos + 2 > datalen:
                raise SSTDecodeError("string #%d: missing cRun" % string_index)
            rt_count = struct.unpack_from("<H", data, pos)[0]
            pos += 2
        if options & 0x04:  # fExtSt -> cbExtRst
            if pos + 4 > datalen:
                raise SSTDecodeError("string #%d: missing cbExtRst" % string_index)
            ext_size = struct.unpack_from("<i", data, pos)[0]
            pos += 4
            if ext_size < 0:
                anomalies.append("negative cbExtRst=%d" % ext_size)

        acc: List[str] = []
        fragments: List[StringFragment] = []
        charsgot = 0
        active_options = options
        while charsgot < nchars:
            charsneed = nchars - charsgot
            if active_options & 0x01:
                charsavail = min((datalen - pos) >> 1, charsneed)
                if charsavail <= 0:
                    anomalies.append(
                        "string #%d U16 segment %d has 0 chars available at pos %d"
                        % (string_index, datainx, pos))
                    if strict:
                        raise SSTDecodeError(anomalies[-1])
                    break
                raw = data[pos:pos + 2 * charsavail]
                try:
                    text = raw.decode("utf-16-le")
                except UnicodeDecodeError as exc:
                    anomalies.append("UTF-16 decode failure at segment %d: %s"
                                     % (datainx, exc))
                    if strict:
                        raise
                    text = raw.decode("utf-16-le", errors="replace")
                frag = StringFragment(
                    datainx, codes[datainx], pos,
                    active_options if datainx > 0 else None,
                    "utf-16-le", charsavail, 2 * charsavail, text)
                acc.append(text)
                pos += 2 * charsavail
            else:
                charsavail = min(datalen - pos, charsneed)
                if charsavail <= 0:
                    anomalies.append(
                        "string #%d compressed segment %d has 0 chars at pos %d"
                        % (string_index, datainx, pos))
                    if strict:
                        raise SSTDecodeError(anomalies[-1])
                    break
                raw = data[pos:pos + charsavail]
                text = raw.decode("latin-1")
                frag = StringFragment(
                    datainx, codes[datainx], pos,
                    active_options if datainx > 0 else None,
                    "latin-1-compressed", charsavail, charsavail, text)
                acc.append(text)
                pos += charsavail
            fragments.append(frag)
            charsgot += charsavail
            if charsgot == nchars:
                break
            # Cross into the next physical CONTINUE record.  Its first byte is
            # the encoding flags for the resumed character run.
            next_inx = datainx + 1
            seam_trace.append({
                "string_index": string_index,
                "from_segment": datainx,
                "to_segment": next_inx,
                "chars_before_seam": charsgot,
                "nchars": nchars,
                "pos_at_end_of_segment": pos,
                "segment_length": datalen,
            })
            if next_inx >= ndatas:
                msg = ("string #%d needs %d more chars but no CONTINUE record remains"
                       % (string_index, nchars - charsgot))
                anomalies.append(msg)
                if strict:
                    raise SSTDecodeError(msg)
                break
            datainx = next_inx
            data = datatab[datainx]
            datalen = len(data)
            if datalen < 1:
                raise SSTDecodeError("CONTINUE segment %d is empty" % datainx)
            active_options = data[0]
            pos = 1

        text = "".join(acc)

        # Rich-text run array: 4 bytes per run, read raw across record seams
        # (no flags prefix on these non-character bytes).
        if rt_count:
            runs = []
            for run_index in range(rt_count):
                if pos == datalen:
                    datainx += 1
                    if datainx >= ndatas:
                        raise SSTDecodeError("run %d of string #%d crosses past EOT"
                                             % (run_index, string_index))
                    data = datatab[datainx]
                    datalen = len(data)
                    pos = 0
                if pos + 4 > datalen:
                    raise SSTDecodeError(
                        "run %d of string #%d truncated at segment %d"
                        % (run_index, string_index, datainx))
                i_font, i_char_first = struct.unpack_from("<HH", data, pos)
                runs.append((i_font, i_char_first))
                pos += 4
            seam_trace.append({
                "string_index": string_index,
                "rich_runs": runs,
                "note": "run array consumed raw (state-dependent CONTINUE grammar)",
            })

        # Extended data (ExtRst / phonetic) skip.
        pos += ext_size
        if pos >= datalen:
            pos -= datalen
            datainx += 1
            if datainx < ndatas:
                data = datatab[datainx]
                datalen = len(data)
            elif string_index != expected_count - 1:
                global_anomalies.append(
                    "string #%d ExtRst runs past final segment" % string_index)

        strings.append(DecodedString(
            index=string_index,
            declared_nchars=nchars,
            initial_options=options,
            rich_text=bool(options & 0x08),
            phonetic_ext=bool(options & 0x04),
            rt_count=rt_count,
            ext_size=ext_size,
            text=text,
            fragments=fragments,
            anomalies=anomalies,
            end_segment=datainx,
            end_pos=pos,
        ))
        for anomaly in anomalies:
            global_anomalies.append("SST[%d]: %s" % (string_index, anomaly))

    return strings, global_anomalies, seam_trace


# ---------------------------------------------------------------------------
# Minimal independent CFB writer and reader
# ---------------------------------------------------------------------------

CFB_SIGNATURE = b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1"
FREESECT = 0xFFFFFFFF
ENDOFCHAIN = 0xFFFFFFFE
FATSECT = 0xFFFFFFFD
NOSTREAM = 0xFFFFFFFF
SECTOR_SIZE = 512


def write_cfb(stream_map: Dict[str, bytes]) -> bytes:
    """Write a minimal CFB v3 file containing the named streams.

    Only one stream ("Workbook") is needed by this case, but the writer accepts
    a map and places each stream in its own FAT chain after the directory
    sector.  Streams smaller than 4096 bytes would normally use the mini FAT;
    the case streams are all larger, and the tiny truncated specimen is still
    written from its full pre-truncation stream before the caller chops bytes.
    """
    names = list(stream_map.keys())
    # Layout: header(implicit) | FAT sector(s) | directory sector(s) | streams
    # With <= a handful of streams and a ~20 KB workbook, one FAT sector (128
    # entries) is ample.
    fat_sector_count = 1
    dir_sector_count = 1
    data_start_sector = fat_sector_count + dir_sector_count  # sector ids are 0-based after header

    chains: List[List[int]] = []
    next_sector = data_start_sector
    stream_sectors: List[Tuple[str, bytes, int]] = []
    fat = [FREESECT] * (SECTOR_SIZE // 4)
    fat[0] = FATSECT          # sector 0 holds the FAT itself
    fat[1] = ENDOFCHAIN       # sector 1 holds the directory (single sector)

    for name, payload in stream_map.items():
        nsec = max(1, (len(payload) + SECTOR_SIZE - 1) // SECTOR_SIZE)
        sectors = list(range(next_sector, next_sector + nsec))
        chains.append(sectors)
        for i, sid in enumerate(sectors):
            fat[sid] = sectors[i + 1] if i + 1 < len(sectors) else ENDOFCHAIN
        stream_sectors.append((name, payload, sectors[0]))
        next_sector += nsec

    # Directory entries: 0 = Root Entry, then one per stream.
    dir_entries = [_directory_entry_root()]
    for name, payload, start_sid in stream_sectors:
        dir_entries.append(_directory_entry_stream(name, start_sid, len(payload)))
    while len(dir_entries) < 4:
        dir_entries.append(b"\x00" * 128)
    directory = b"".join(dir_entries[:4])
    assert len(directory) == SECTOR_SIZE

    header = bytearray(SECTOR_SIZE)
    header[0:8] = CFB_SIGNATURE
    struct.pack_into("<H", header, 24, 0x003E)   # minor version
    struct.pack_into("<H", header, 26, 0x0003)   # major version (512B sectors)
    struct.pack_into("<H", header, 28, 0xFFFE)    # byte order
    struct.pack_into("<H", header, 30, 0x0009)    # sector shift 512
    struct.pack_into("<H", header, 32, 0x0006)    # mini sector shift 64
    struct.pack_into("<I", header, 40, dir_sector_count)
    struct.pack_into("<I", header, 44, fat_sector_count)
    struct.pack_into("<I", header, 48, 1)         # first directory sector id
    struct.pack_into("<I", header, 56, 4096)      # mini stream cutoff
    struct.pack_into("<I", header, 60, ENDOFCHAIN)  # first mini FAT sector
    struct.pack_into("<I", header, 64, 0)         # mini FAT sectors
    struct.pack_into("<I", header, 68, ENDOFCHAIN)  # first DIFAT sector
    struct.pack_into("<I", header, 72, 0)        # DIFAT sectors
    struct.pack_into("<I", header, 76, 0)        # DIFAT[0] = FAT sector 0
    for i in range(1, 109):
        struct.pack_into("<I", header, 76 + 4 * i, FREESECT)

    out = bytearray()
    out += header
    out += b"".join(struct.pack("<I", x) for x in fat)  # FAT sector 0
    out += directory
    for name, payload, start_sid in stream_sectors:
        padded = payload + b"\x00" * ((-len(payload)) % SECTOR_SIZE)
        out += padded
    return bytes(out)


def _utf16_name(name: str) -> bytes:
    raw = name.encode("utf-16-le") + b"\x00\x00"
    return raw[:64] + b"\x00" * (64 - len(raw))


def _directory_entry_root() -> bytes:
    entry = bytearray(128)
    entry[0:64] = _utf16_name("Root Entry")
    struct.pack_into("<H", entry, 64, len("Root Entry") * 2 + 2)
    entry[66] = 0x05  # root storage
    entry[67] = 0x01  # colour flag
    # Directory sibling/child IDs are signed int32; NOSTREAM is -1.
    struct.pack_into("<iii", entry, 68, -1, -1, 1)  # left/right none, child=Workbook DID 1
    struct.pack_into("<I", entry, 116, ENDOFCHAIN)               # root mini stream start
    struct.pack_into("<Q", entry, 120, 0)                       # root size
    return bytes(entry)


def _directory_entry_stream(name: str, start_sid: int, size: int) -> bytes:
    entry = bytearray(128)
    name_buf = _utf16_name(name)
    entry[0:64] = name_buf
    struct.pack_into("<H", entry, 64, len(name) * 2 + 2)
    entry[66] = 0x02  # stream
    entry[67] = 0x01
    struct.pack_into("<iii", entry, 68, -1, -1, -1)
    struct.pack_into("<I", entry, 116, start_sid)
    struct.pack_into("<Q", entry, 120, size)
    return bytes(entry)


@dataclass
class CFBExtract:
    stream: bytes
    declared_size: int
    start_sector: int
    chain: List[int]
    file_size: int
    sector_size: int
    physical_truncation: Optional[Dict] = None


def extract_workbook_cfb(blob: bytes, stream_name: str = "Workbook") -> CFBExtract:
    """Minimal independent CFB reader for the single-stream case."""
    if blob[0:8] != CFB_SIGNATURE:
        raise ValueError("not a CFB file")
    sector_shift = struct.unpack_from("<H", blob, 30)[0]
    sec = 1 << sector_shift
    fat_count = struct.unpack_from("<I", blob, 44)[0]
    dir_first = struct.unpack_from("<I", blob, 48)[0]
    difat0 = struct.unpack_from("<I", blob, 76)[0]
    fat_sectors = [difat0]
    # Our writer puts exactly one FAT sector; support the header-declared count.
    fat = []
    for fsid in fat_sectors[:max(1, fat_count)]:
        off = 512 + fsid * sec
        fat.extend(struct.unpack_from("<%dI" % (sec // 4), blob, off))
    dir_off = 512 + dir_first * sec
    directory = blob[dir_off:dir_off + sec]
    target = None
    for did in range(sec // 128):
        ent = directory[did * 128:(did + 1) * 128]
        if len(ent) < 128:
            break
        nlen = struct.unpack_from("<H", ent, 64)[0]
        etype = ent[66]
        if nlen >= 2 and etype == 0x02:
            name = ent[0:max(0, nlen - 2)].decode("utf-16-le", errors="replace")
            start = struct.unpack_from("<I", ent, 116)[0]
            size = struct.unpack_from("<Q", ent, 120)[0]
            if name == stream_name:
                target = (did, start, size)
                break
    if target is None:
        raise KeyError("stream %r not found in CFB directory" % stream_name)
    _did, start, size = target
    chain: List[int] = []
    sid = start
    seen = set()
    while sid < ENDOFCHAIN and sid not in seen:
        seen.add(sid)
        chain.append(sid)
        if sid >= len(fat):
            break
        nxt = fat[sid]
        if nxt in (ENDOFCHAIN, FATSECT, FREESECT, 0xFFFFFFFF):
            break
        sid = nxt
    pieces = []
    remaining = size
    for sid in chain:
        off = 512 + sid * sec
        chunk = blob[off:off + sec]
        take = min(len(chunk), remaining)
        pieces.append(chunk[:take])
        remaining -= take
        if remaining <= 0:
            break
    stream = b"".join(pieces)
    phys_trunc = None
    data_len = len(blob) - 512
    if data_len % sec != 0:
        phys_trunc = {
            "kind": "cfb_file_tail_not_sector_aligned",
            "file_size": len(blob),
            "sector_size": sec,
            "missing_to_next_sector_multiple": sec - (data_len % sec),
        }
    return CFBExtract(stream=stream, declared_size=size, start_sector=start,
                      chain=chain, file_size=len(blob), sector_size=sec,
                      physical_truncation=phys_trunc)


def hexdump(data: bytes, offset: int = 0, width: int = 16, max_bytes: Optional[int] = None) -> str:
    if max_bytes is not None:
        data = data[:max_bytes]
    lines = []
    for i in range(0, len(data), width):
        chunk = data[i:i + width]
        hexs = " ".join("%02X" % b for b in chunk)
        ascii_ = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        lines.append("%08X  %-47s  %s" % (offset + i, hexs, ascii_))
    return "\n".join(lines)
