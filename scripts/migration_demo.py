#!/usr/bin/env python
# ruff: noqa: E402, I001
"""End-to-end demonstration of the durable migration batch layer.

Runs the warehouse-relocation scenario described in the GSB task against an
in-memory S3 double that drives the *real* ``s3transfer`` copy machinery:

* a small object goes through ``CopyObject``;
* a 6 MiB object crosses the threshold and goes through multipart copy
  (create -> 2 UploadPartCopy -> complete);
* two objects with identical bodies receive different registered site
  metadata via the tag and annotation attribute lists;
* the batch state is re-opened from disk with a brand-new client and the
  verified items are skipped with zero client calls.

Run from the repository root::

    .venv/bin/python scripts/migration_demo.py
"""
import json
import os
import shutil
import sys
import tempfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

from s3transfer import migration as mig  # noqa: E402

from tests.unit.test_migration import (  # noqa: E402
    FakeS3Client,
    make_manager,
    seed_object,
)

MB = 1024 * 1024


def main():
    state_dir = tempfile.mkdtemp(prefix='gsb-migration-demo-')
    try:
        store = {}
        client = FakeS3Client(store=store)
        manager = make_manager(client)
        registry = mig.SiteRegistry(
            [('new-site-alpha', 'v1'), ('new-site-beta', 'v2')]
        )

        same_body = b'exact-same-body-for-two-targets'
        seed_object(client, 'old-warehouse', 'small-item', body=b'hello-small')
        seed_object(
            client,
            'old-warehouse',
            'large-item',
            size=6 * MB,
            multipart_etag=True,
        )
        seed_object(client, 'old-warehouse', 'twin-a', body=same_body)
        seed_object(client, 'old-warehouse', 'twin-b', body=same_body)

        items = [
            {
                'id': 'small-item',
                'source_bucket': 'old-warehouse',
                'source_key': 'small-item',
                'dest_bucket': 'new-warehouse',
                'dest_key': 'small-item',
                'size': 11,
                'site': 'new-site-alpha',
                'version': 'v1',
                'tags': {'env': 'prod'},
                'annotations': [{'name': 'migration-note', 'payload': b'ok'}],
            },
            {
                'id': 'large-item',
                'source_bucket': 'old-warehouse',
                'source_key': 'large-item',
                'dest_bucket': 'new-warehouse',
                'dest_key': 'large-item',
                'size': 6 * MB,
                'site': 'new-site-alpha',
                'version': 'v1',
                'tags': {'env': 'prod'},
            },
            {
                'id': 'twin-a',
                'source_bucket': 'old-warehouse',
                'source_key': 'twin-a',
                'dest_bucket': 'new-warehouse',
                'dest_key': 'twin-a',
                'size': len(same_body),
                'site': 'new-site-alpha',
                'version': 'v1',
                'tags': {'lane': 'a'},
            },
            {
                'id': 'twin-b',
                'source_bucket': 'old-warehouse',
                'source_key': 'twin-b',
                'dest_bucket': 'new-warehouse',
                'dest_key': 'twin-b',
                'size': len(same_body),
                'site': 'new-site-beta',
                'version': 'v2',
                'tags': {'lane': 'b'},
            },
        ]

        batch = mig.MigrationBatch.create(
            os.path.join(state_dir, 'batch'),
            items,
            manager=manager,
            registry=registry,
        )
        result = batch.run()
        print('== first run ==')
        for item_result in result.results:
            print(
                f'  {item_result.item_id:12s} {item_result.status:18s} '
                f'copy={item_result.copy_path} reads={item_result.metadata_reads}'
            )
        print('counts:', json.dumps(result.counts, sort_keys=True))

        methods = [name for name, _ in client.calls]
        print(
            'copy paths observed:',
            'copy_object' if 'copy_object' in methods else '-',
            '+ multipart'
            if 'create_multipart_upload' in methods
            and 'complete_multipart_upload' in methods
            else '',
        )
        print(
            'twin versions:',
            store[('new-warehouse', 'twin-a')]['tags'][
                mig.DEFAULT_VERSION_TAG_KEY
            ],
            '/',
            store[('new-warehouse', 'twin-b')]['tags'][
                mig.DEFAULT_VERSION_TAG_KEY
            ],
        )

        legacy = batch.build_legacy_report()
        print(
            'legacy report items:',
            len(legacy['items']),
            '(common attributes + tags only; no registry)',
        )
        manager.shutdown()

        print('== real reopen + resume ==')
        client_two = FakeS3Client(store=store)
        manager_two = make_manager(client_two)
        reopened = mig.MigrationBatch.open(
            os.path.join(state_dir, 'batch'),
            manager=manager_two,
            registry=registry,
        )
        second = reopened.resume()
        print('reopen counts:', json.dumps(second.counts, sort_keys=True))
        print('client calls during resume:', len(client_two.calls))
        manager_two.shutdown()

        report_path = os.path.join(state_dir, 'batch', mig.NEW_REPORT_FILENAME)
        print('new report:', report_path)
        print('state directory:', os.path.join(state_dir, 'batch'))

        if result.counts.get(mig.VERIFIED) != 4:
            print('DEMO FAILED: not all items verified on first run')
            return 1
        if client_two.calls:
            print('DEMO FAILED: resume touched the client for verified items')
            return 1
        print('DEMO OK')
        return 0
    finally:
        shutil.rmtree(state_dir, ignore_errors=True)


if __name__ == '__main__':
    sys.exit(main())
