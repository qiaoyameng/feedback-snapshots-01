"""Synthetic DICOM files for validating the bench indexes.

Pixel regions are sparse placeholders: the pixel element is appended
after the dataset and its value is a hole in the file, so a 1 GiB batch
costs almost no disk or write time.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path

from pydicom.dataelem import DataElement
from pydicom.dataset import Dataset, FileDataset, FileMetaDataset
from pydicom.sequence import Sequence
from pydicom.uid import ExplicitVRLittleEndian, SecondaryCaptureImageStorage

MISSING = object()  # sentinel: element not written at all

PIXEL_ELEMENT_HEADER = 12  # tag (4) + VR "OB" (2) + reserved (2) + length (4)


@dataclass
class SynthFile:
    path: Path
    pixel_offset: int  # byte offset where the pixel element header starts
    pixel_size: int
    sop_instance_uid: str


def write_dicom(
    path: str | Path,
    *,
    patient_id: str = "PATIENT",
    study_date: str = "20261211",
    modality: str = "CT",
    sop_instance_uid: str,
    description=MISSING,
    long_texts: tuple[str, ...] = (),
    detail_item_texts: tuple[str, ...] | None = None,
    detail_sequence_tag: int = 0x00131010,
    detail_text_tag: int = 0x00131011,
    extra_long_text_count: int = 0,
    extra_long_text_length: int = 128,
    pixel_size: int = 0,
) -> SynthFile:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = SecondaryCaptureImageStorage
    meta.MediaStorageSOPInstanceUID = sop_instance_uid
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    meta.ImplementationClassUID = "1.2.826.0.1.3680043.8.498.1"

    ds = FileDataset(str(path), {}, file_meta=meta, preamble=b"\0" * 128)
    ds.SOPClassUID = SecondaryCaptureImageStorage
    ds.SOPInstanceUID = sop_instance_uid
    ds.Modality = modality
    ds.StudyDate = study_date
    ds.PatientID = patient_id
    if description is not MISSING:
        ds.SeriesDescription = description

    for index, text in enumerate(long_texts):
        ds.add(DataElement(0x00110010 + index, "UT", text))

    if detail_item_texts is not None:
        items = []
        for text in detail_item_texts:
            item = Dataset()
            item.add(DataElement(detail_text_tag, "UT", text))
            items.append(item)
        ds.add(DataElement(detail_sequence_tag, "SQ", Sequence(items)))

    filler = "x" * extra_long_text_length
    for index in range(extra_long_text_count):
        group = 0x0011 + 2 * (index // 0xF000)
        element = 0x1000 + index % 0xF000
        ds.add(DataElement(group << 16 | element, "UT", filler))

    ds.save_as(str(path), enforce_file_format=True)

    pixel_offset = path.stat().st_size
    if pixel_size:
        with open(path, "ab") as fp:
            fp.write(b"\xe0\x7f\x10\x00" + b"OB" + b"\x00\x00")
            fp.write(struct.pack("<I", pixel_size))
            # Sparse placeholder: logical zeros without writing them out.
            fp.seek(pixel_size - 1, 1)
            fp.write(b"\0")

    return SynthFile(
        path=path,
        pixel_offset=pixel_offset,
        pixel_size=pixel_size,
        sop_instance_uid=sop_instance_uid,
    )
