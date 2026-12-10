# Copyright 2026 pydicom authors. See LICENSE file for details.
"""Pydicom command line interface program for reconcile"""

import argparse

from pydicom.fileset import FileSet


def add_subparser(subparsers: argparse._SubParsersAction) -> None:
    subparser = subparsers.add_parser(
        "reconcile",
        description=(
            "Reconcile a signed-off CSV manifest with a DICOMDIR and write "
            "an inventory of the verified, index-only and conflicting "
            "instances"
        ),
    )
    subparser.add_argument(
        "dicomdir",
        help="Path to the DICOMDIR file for the File-set",
    )
    subparser.add_argument(
        "manifest",
        help="Path to the signed-off CSV manifest",
    )
    subparser.add_argument(
        "-o",
        "--output",
        help="Path to write the inventory CSV to (default: standard output)",
    )
    subparser.add_argument(
        "--device-serial-number",
        help="Device serial number to use for manifest rows without one",
    )
    subparser.add_argument(
        "--station-name",
        help="Station name to use for manifest rows without one",
    )

    subparser.set_defaults(func=do_command)


def do_command(args: argparse.Namespace) -> None:
    fs = FileSet(args.dicomdir)
    device_identity = {
        "serial_number": args.device_serial_number or "",
        "station_name": args.station_name or "",
    }
    result = fs.reconcile(
        args.manifest,
        device_identity=device_identity if any(device_identity.values()) else None,
    )

    if args.output:
        result.to_csv(args.output)
    else:
        import sys

        result.to_csv(sys.stdout)
