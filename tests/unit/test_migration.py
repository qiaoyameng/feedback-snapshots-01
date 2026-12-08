# Copyright 2026 Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
# http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
import hashlib
import io
import json
import os
import shutil
import tempfile
import threading
import tracemalloc
import unittest
import uuid

from botocore.exceptions import ClientError

from s3transfer import migration as mig
from s3transfer.manager import TransferConfig, TransferManager

MB = 1024 * 1024
READ_METHODS = {
    'head_object',
    'get_object_tagging',
    'list_object_annotations',
    'get_object_annotation',
    'get_object',
}


class FakeEvents:
    def register(self, *args, **kwargs):
        return None

    def register_first(self, *args, **kwargs):
        return None

    def register_last(self, *args, **kwargs):
        return None


class FakeMeta:
    events = FakeEvents()


def _not_found(bucket, key):
    return ClientError(
        {'Error': {'Code': '404', 'Message': f'No such key {key} in {bucket}'}},
        'HeadObject',
    )


class FakeS3Client:
    """In-memory S3 stand-in recording every call.

    It implements the ordinary object/tagging/annotation surface used by the
    migration batch and faithfully models server-side copy (small copy and
    multipart copy) so the real s3transfer tasks run against it.
    """

    def __init__(
        self,
        store=None,
        *,
        divergent_keys=(),
        block_keys=(),
        gate=None,
        entered=None,
        forbid_get=False,
    ):
        self.meta = FakeMeta()
        self.calls = []
        self.store = {} if store is None else store
        self._multipart = {}
        self.divergent_keys = set(divergent_keys)
        self.block_keys = set(block_keys)
        self.gate = gate or threading.Event()
        self.entered = entered or threading.Event()
        self.forbid_get = forbid_get
        self._lock = threading.RLock()

    def _log(self, method, **kwargs):
        self.calls.append((method, kwargs))

    def _record(self, bucket, key):
        with self._lock:
            record = self.store.get((bucket, key))
            if record is None:
                record = {
                    'size': 0,
                    'etag': '"empty"',
                    'metadata': {},
                    'content_type': None,
                    'tags': {},
                    'annotations': {},
                    'body': b'',
                    'head_extra': {},
                    'version_id': None,
                }
                self.store[(bucket, key)] = record
            return record

    def _require(self, bucket, key):
        record = self.store.get((bucket, key))
        if record is None:
            raise _not_found(bucket, key)
        return record

    @staticmethod
    def _parse_source(copy_source):
        if isinstance(copy_source, dict):
            return (
                copy_source['Bucket'],
                copy_source['Key'],
                copy_source.get('VersionId'),
            )
        bucket, key = str(copy_source).split('/', 1)
        return bucket, key, None

    @staticmethod
    def _copy_record(source, destination):
        destination['size'] = source['size']
        destination['etag'] = source['etag']
        destination['metadata'] = dict(source['metadata'])
        destination['content_type'] = source['content_type']
        destination['tags'] = dict(source['tags'])
        destination['annotations'] = dict(source['annotations'])
        destination['body'] = source['body']
        destination['head_extra'] = dict(source['head_extra'])
        destination['version_id'] = source.get('version_id')

    def head_object(self, Bucket, Key, **kwargs):
        self._log('head_object', Bucket=Bucket, Key=Key, **kwargs)
        record = self._require(Bucket, Key)
        response = {'ContentLength': record['size'], 'ETag': record['etag']}
        if record['metadata']:
            response['Metadata'] = dict(record['metadata'])
        if record['content_type']:
            response['ContentType'] = record['content_type']
        response.update(record['head_extra'])
        if record.get('version_id'):
            response['VersionId'] = record['version_id']
        return response

    def copy_object(self, CopySource, Bucket, Key, **kwargs):
        self._log(
            'copy_object',
            CopySource=CopySource,
            Bucket=Bucket,
            Key=Key,
            **kwargs,
        )
        if Key in self.block_keys:
            self.entered.set()
            self.gate.wait(30)
        source_bucket, source_key, _ = self._parse_source(CopySource)
        source = self._require(source_bucket, source_key)
        destination = self._record(Bucket, Key)
        self._copy_record(source, destination)
        return {
            'CopyObjectResult': {'ETag': destination['etag']},
            'VersionId': destination.get('version_id'),
        }

    def create_multipart_upload(self, Bucket, Key, **kwargs):
        self._log(
            'create_multipart_upload', Bucket=Bucket, Key=Key, **kwargs
        )
        upload_id = f'upload-{uuid.uuid4().hex[:12]}'
        self._multipart[upload_id] = {
            'Bucket': Bucket,
            'Key': Key,
            'source': None,
            'parts': [],
        }
        return {'UploadId': upload_id}

    def abort_multipart_upload(self, Bucket, Key, UploadId, **kwargs):
        self._log(
            'abort_multipart_upload',
            Bucket=Bucket,
            Key=Key,
            UploadId=UploadId,
            **kwargs,
        )
        self._multipart.pop(UploadId, None)
        return {}

    def upload_part_copy(
        self, CopySource, Bucket, Key, UploadId, PartNumber, **kwargs
    ):
        self._log(
            'upload_part_copy',
            CopySource=CopySource,
            Bucket=Bucket,
            Key=Key,
            UploadId=UploadId,
            PartNumber=PartNumber,
            **kwargs,
        )
        multipart = self._multipart[UploadId]
        multipart['source'] = self._parse_source(CopySource)
        etag = f'"part-{UploadId}-{PartNumber}"'
        multipart['parts'].append({'ETag': etag, 'PartNumber': PartNumber})
        return {'CopyPartResult': {'ETag': etag}}

    def complete_multipart_upload(
        self, Bucket, Key, UploadId, MultipartUpload=None, **kwargs
    ):
        self._log(
            'complete_multipart_upload',
            Bucket=Bucket,
            Key=Key,
            UploadId=UploadId,
            **kwargs,
        )
        multipart = self._multipart[UploadId]
        source_bucket, source_key, _ = multipart['source']
        source = self._require(source_bucket, source_key)
        destination = self._record(Bucket, Key)
        self._copy_record(source, destination)
        destination['etag'] = (
            f'"{hashlib.md5((Bucket + Key).encode()).hexdigest()}"'
            f'-{len(multipart["parts"])}'
        )
        return {'ETag': destination['etag'], 'VersionId': destination.get('version_id')}

    def put_object_tagging(self, Bucket, Key, Tagging, **kwargs):
        self._log(
            'put_object_tagging', Bucket=Bucket, Key=Key, Tagging=Tagging, **kwargs
        )
        record = self._record(Bucket, Key)
        record['tags'] = {
            tag['Key']: tag['Value'] for tag in Tagging.get('TagSet', [])
        }
        return {}

    def get_object_tagging(self, Bucket, Key, **kwargs):
        self._log('get_object_tagging', Bucket=Bucket, Key=Key, **kwargs)
        record = self._require(Bucket, Key)
        return {
            'TagSet': [
                {'Key': key, 'Value': value}
                for key, value in record['tags'].items()
            ]
        }

    def list_object_annotations(self, Bucket, Key, **kwargs):
        self._log('list_object_annotations', Bucket=Bucket, Key=Key, **kwargs)
        record = self._require(Bucket, Key)
        return {
            'Annotations': [
                {'AnnotationName': name, 'Size': len(payload)}
                for name, payload in record['annotations'].items()
            ]
        }

    def get_object_annotation(self, Bucket, Key, AnnotationName, **kwargs):
        self._log(
            'get_object_annotation',
            Bucket=Bucket,
            Key=Key,
            AnnotationName=AnnotationName,
            **kwargs,
        )
        record = self._require(Bucket, Key)
        if AnnotationName not in record['annotations']:
            raise ClientError(
                {
                    'Error': {
                        'Code': 'NoSuchAnnotation',
                        'Message': AnnotationName,
                    }
                },
                'GetObjectAnnotation',
            )
        payload = record['annotations'][AnnotationName]
        return {
            'AnnotationPayload': (
                io.BytesIO(payload) if isinstance(payload, bytes) else payload
            )
        }

    def put_object_annotation(
        self, Bucket, Key, AnnotationName, AnnotationPayload, **kwargs
    ):
        if hasattr(AnnotationPayload, 'read'):
            AnnotationPayload = AnnotationPayload.read()
        self._log(
            'put_object_annotation',
            Bucket=Bucket,
            Key=Key,
            AnnotationName=AnnotationName,
            **kwargs,
        )
        record = self._record(Bucket, Key)
        if Key in self.divergent_keys and (
            AnnotationName == mig.REGISTRATION_ANNOTATION_NAME
        ):
            try:
                data = json.loads(bytes(AnnotationPayload).decode('utf-8'))
                data['site'] = 'site-DIVERGENT'
                data['version'] = 'v9'
                AnnotationPayload = json.dumps(data).encode('utf-8')
            except (ValueError, UnicodeDecodeError):
                pass
        record['annotations'][AnnotationName] = bytes(AnnotationPayload)
        return {}

    def get_object(self, Bucket, Key, **kwargs):
        self._log('get_object', Bucket=Bucket, Key=Key, **kwargs)
        if self.forbid_get:
            raise AssertionError('object body must not be read during migration')
        record = self._require(Bucket, Key)
        return {'Body': io.BytesIO(record.get('body', b'')),
                'ContentLength': record['size']}


def seed_object(
    client,
    bucket,
    key,
    *,
    body=b'',
    size=None,
    etag=None,
    tags=None,
    annotations=None,
    metadata=None,
    content_type=None,
    multipart_etag=False,
):
    record = client._record(bucket, key)
    record['body'] = body if isinstance(body, bytes) else bytes(body)
    record['size'] = size if size is not None else len(record['body'])
    if etag is not None:
        record['etag'] = etag
    elif multipart_etag:
        record['etag'] = (
            f'"{hashlib.md5(key.encode("utf-8")).hexdigest()}-2'
        )
    else:
        record['etag'] = (
            f'"{hashlib.md5(record["body"]).hexdigest()}"'
        )
    if tags:
        record['tags'].update(tags)
    if annotations:
        for name, payload in annotations.items():
            record['annotations'][name] = (
                payload if isinstance(payload, bytes) else str(payload).encode()
            )
    if metadata is not None:
        record['metadata'] = dict(metadata)
    if content_type is not None:
        record['content_type'] = content_type
    return record


def make_manager(client, threshold=MB, chunksize=5 * MB, **kwargs):
    return TransferManager(
        client,
        config=TransferConfig(
            multipart_threshold=threshold,
            multipart_chunksize=chunksize,
            max_request_concurrency=kwargs.get('concurrency', 10),
            max_submission_concurrency=kwargs.get('submission', 5),
        ),
    )


class MigrationTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='gsb-migration-')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def state_dir(self, name='batch'):
        path = os.path.join(self.tmp, name)
        os.makedirs(path, exist_ok=True)
        return path

    def methods_for_key(self, client, key):
        return [
            method
            for method, kwargs in client.calls
            if kwargs.get('Key') == key
        ]


class TestSiteRegistry(MigrationTestCase):
    def test_register_and_recognize_pairs(self):
        registry = mig.SiteRegistry()
        registry.register('site-a', 'v1', region='us-east-1')
        self.assertTrue(registry.is_registered('site-a', 'v1'))
        self.assertFalse(registry.is_registered('site-a', 'v2'))
        self.assertEqual(registry.get('site-a', 'v1')['region'], 'us-east-1')
        self.assertEqual(registry.pairs(), [('site-a', 'v1')])

    def test_registry_file_shapes_roundtrip(self):
        path = os.path.join(self.tmp, 'registry.json')
        mig.SiteRegistry([('site-a', 'v1'), {'site': 'site-b', 'version': 'v2'}]).to_file(path)
        reloaded = mig.SiteRegistry.from_file(path)
        self.assertTrue(reloaded.is_registered('site-a', 'v1'))
        self.assertTrue(reloaded.is_registered('site-b', 'v2'))

        from_dict = mig.SiteRegistry.from_dict(
            {'sites': [{'site': 'site-c', 'versions': ['v1', 'v2']}]}
        )
        self.assertTrue(from_dict.is_registered('site-c', 'v2'))

        mapping = mig.SiteRegistry.from_dict({'site-d': ['v1']})
        self.assertTrue(mapping.is_registered('site-d', 'v1'))

    def test_invalid_registration_rejected(self):
        with self.assertRaises(mig.RegistryError):
            mig.SiteRegistry().register('', 'v1')


class TestAttributeManifests(MigrationTestCase):
    def test_tag_manifest_shapes_and_query_string(self):
        tags = mig.normalize_tag_set('env=prod&team=sdk')
        self.assertEqual(tags, {'env': 'prod', 'team': 'sdk'})
        self.assertEqual(
            mig.normalize_tag_set([{'Key': 'a', 'Value': '1'}]), {'a': '1'}
        )
        path = os.path.join(self.tmp, 'tags.json')
        mig.write_tags_manifest(path, {'item-1': {'site': 'new'}})
        loaded = mig.load_tags_manifest(path)
        self.assertEqual(loaded['item-1'], {'site': 'new'})

    def test_annotation_manifest_bytes_roundtrip_via_base64(self):
        path = os.path.join(self.tmp, 'ann.json')
        payload = b'\x00\x01binary-note'
        mig.write_annotations_manifest(
            path, {'item-1': [{'name': 'note', 'payload': payload}]}
        )
        loaded = mig.load_annotations_manifest(path)
        self.assertEqual(loaded['item-1'][0]['name'], 'note')
        self.assertEqual(
            mig.coerce_annotation_payload(loaded['item-1'][0]['payload']),
            payload,
        )

    def test_jsonl_plan_reader(self):
        path = os.path.join(self.tmp, 'plan.jsonl')
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write(json.dumps({'id': 'a'}) + '\n')
            handle.write('\n')
            handle.write(json.dumps({'id': 'b'}) + '\n')
        records = mig.read_jsonl_file(path)
        self.assertEqual([record['id'] for record in records], ['a', 'b'])


class TestClassification(unittest.TestCase):
    def setUp(self):
        self.registry = mig.SiteRegistry([('site-a', 'v1')])
        self.item = {'id': 'i', 'size': 10, 'common': {}}
        self.good_obs = {
            'head': {'ContentLength': 10, 'ETag': '"abc"'},
            'tags': {
                mig.DEFAULT_SITE_TAG_KEY: 'site-a',
                mig.DEFAULT_VERSION_TAG_KEY: 'v1',
                mig.DEFAULT_BATCH_TAG_KEY: 'batch-1',
            },
            'registration': {'site': 'site-a', 'version': 'v1'},
            'source': {'ContentLength': 10, 'ETag': '"abc"'},
        }

    def test_verified(self):
        status, reasons, details = mig.classify_verification(
            self.item, self.good_obs, self.registry, batch_id='batch-1'
        )
        self.assertEqual(status, mig.VERIFIED, reasons)
        self.assertTrue(details['registry_registered'])

    def test_coincidental_body_match_foreign_unregistered_target_pending(self):
        obs = dict(
            self.good_obs,
            tags={
                mig.DEFAULT_SITE_TAG_KEY: 'site-foreign',
                mig.DEFAULT_VERSION_TAG_KEY: 'v9',
                mig.DEFAULT_BATCH_TAG_KEY: 'batch-other',
            },
            registration={'site': 'site-foreign', 'version': 'v9'},
        )
        status, reasons, _ = mig.classify_verification(
            self.item, obs, self.registry, batch_id='batch-1'
        )
        self.assertEqual(status, mig.PENDING_REVIEW)
        self.assertTrue(any('not_registered' in reason for reason in reasons))

    def test_registered_pair_but_wrong_batch_marker_pending(self):
        obs = dict(
            self.good_obs,
            tags={
                mig.DEFAULT_SITE_TAG_KEY: 'site-a',
                mig.DEFAULT_VERSION_TAG_KEY: 'v1',
                mig.DEFAULT_BATCH_TAG_KEY: 'batch-OTHER',
            },
            registration={'site': 'site-a', 'version': 'v1'},
        )
        status, reasons, _ = mig.classify_verification(
            self.item, obs, self.registry, batch_id='batch-1'
        )
        self.assertEqual(status, mig.PENDING_REVIEW)
        self.assertTrue(any('batch_identity_unconfirmed' in r for r in reasons))

    def test_dual_write_channels_disagree(self):
        obs = dict(
            self.good_obs,
            registration={'site': 'site-other', 'version': 'v2'},
        )
        status, reasons, _ = mig.classify_verification(
            self.item, obs, self.registry, batch_id='batch-1'
        )
        self.assertEqual(status, mig.DUAL_WRITE_MISMATCH)
        self.assertTrue(any('channels_disagree' in r for r in reasons))

    def test_default_words_only(self):
        obs = dict(
            self.good_obs,
            tags={
                mig.DEFAULT_SITE_TAG_KEY: 'default',
                mig.DEFAULT_VERSION_TAG_KEY: '0',
                mig.DEFAULT_BATCH_TAG_KEY: 'batch-1',
            },
            registration={'site': 'default', 'version': '0'},
        )
        status, reasons, _ = mig.classify_verification(
            self.item, obs, self.registry, batch_id='batch-1'
        )
        self.assertEqual(status, mig.DEFAULT_METADATA)
        self.assertTrue(any('default_words' in r for r in reasons))

    def test_old_record_missing_items(self):
        item = dict(
            self.item,
            old_record={'Bucket': 's', 'Key': 'k'},
            old_record_required=['tags', 'owner'],
        )
        status, reasons, _ = mig.classify_verification(
            item, self.good_obs, self.registry, batch_id='batch-1'
        )
        self.assertEqual(status, mig.OLD_RECORD_INCOMPLETE)
        self.assertTrue(any('old_record.tags' in r for r in reasons))
        self.assertTrue(any('old_record.owner' in r for r in reasons))

    def test_content_mismatch(self):
        obs = dict(self.good_obs, head={'ContentLength': 99, 'ETag': '"abc"'})
        status, _, _ = mig.classify_verification(
            self.item, obs, self.registry, batch_id='batch-1'
        )
        self.assertEqual(status, mig.CONTENT_MISMATCH)


class TestMigrationEndToEnd(MigrationTestCase):
    def _happy_items(self):
        same_body = b'exact-same-body-bytes'
        return [
            {
                'id': 'small-one',
                'source_bucket': 'src-bucket',
                'source_key': 'small-one',
                'dest_bucket': 'dst-bucket',
                'dest_key': 'small-one',
                'size': 11,
                'site': 'site-alpha',
                'version': 'v1',
                'tags': {'env': 'prod', 'team': 'migration'},
                'annotations': [{'name': 'note', 'payload': b'small-note'}],
                'common': {'Metadata': {'migrated-by': 'old-warehouse'}},
            },
            {
                'id': 'large-one',
                'source_bucket': 'src-bucket',
                'source_key': 'large-one',
                'dest_bucket': 'dst-bucket',
                'dest_key': 'large-one',
                'size': 6 * MB,
                'site': 'site-alpha',
                'version': 'v1',
                'tags': {'env': 'prod'},
            },
            {
                'id': 'dup-a',
                'source_bucket': 'src-bucket',
                'source_key': 'dup-a',
                'dest_bucket': 'dst-bucket',
                'dest_key': 'dup-a',
                'size': len(same_body),
                'site': 'site-alpha',
                'version': 'v1',
                'tags': {'env': 'prod'},
            },
            {
                'id': 'dup-b',
                'source_bucket': 'src-bucket',
                'source_key': 'dup-b',
                'dest_bucket': 'dst-bucket',
                'dest_key': 'dup-b',
                'size': len(same_body),
                'site': 'site-beta',
                'version': 'v2',
                'tags': {'env': 'dev'},
            },
        ], same_body

    def test_batch_uses_both_real_copy_paths_and_two_lists(self):
        store = {}
        client = FakeS3Client(store=store)
        manager = make_manager(client)
        registry = mig.SiteRegistry(
            [('site-alpha', 'v1'), ('site-beta', 'v2')]
        )
        items, same_body = self._happy_items()
        seed_object(
            client,
            'src-bucket',
            'small-one',
            body=b'hello-small',
            metadata={'migrated-by': 'old-warehouse'},
            tags={'old-site': 'warehouse-old'},
        )
        seed_object(
            client,
            'src-bucket',
            'large-one',
            size=6 * MB,
            multipart_etag=True,
            tags={'old-site': 'warehouse-old'},
        )
        seed_object(client, 'src-bucket', 'dup-a', body=same_body)
        seed_object(client, 'src-bucket', 'dup-b', body=same_body)

        state = self.state_dir('happy')
        batch = mig.MigrationBatch.create(
            state, items, manager=manager, registry=registry
        )
        result = batch.run()
        self.assertEqual(
            result.counts, {mig.VERIFIED: 4}, result.to_dict()
        )
        copy_paths = {item.item_id: item.copy_path for item in result.results}
        self.assertEqual(copy_paths['small-one'], 'copy_object')
        self.assertEqual(copy_paths['dup-a'], 'copy_object')
        self.assertEqual(copy_paths['large-one'], 'multipart_copy')

        # Small object went through the single CopyObject path.
        small_methods = self.methods_for_key(client, 'small-one')
        self.assertIn('copy_object', small_methods)
        self.assertNotIn('create_multipart_upload', small_methods)

        # Large object crossed the threshold and went through multipart copy.
        large_methods = self.methods_for_key(client, 'large-one')
        self.assertIn('create_multipart_upload', large_methods)
        self.assertIn('upload_part_copy', large_methods)
        self.assertIn('complete_multipart_upload', large_methods)
        part_calls = [
            kwargs
            for method, kwargs in client.calls
            if method == 'upload_part_copy' and kwargs.get('Key') == 'large-one'
        ]
        self.assertEqual(len(part_calls), 2)

        # The two identical-body targets ended with different new attributes.
        small_dest = store[('dst-bucket', 'small-one')]
        self.assertEqual(
            small_dest['tags'][mig.DEFAULT_SITE_TAG_KEY], 'site-alpha'
        )
        self.assertEqual(
            small_dest['tags'][mig.DEFAULT_VERSION_TAG_KEY], 'v1'
        )
        self.assertEqual(
            small_dest['tags'][mig.DEFAULT_BATCH_TAG_KEY], batch.batch_id
        )
        registration = json.loads(
            small_dest['annotations'][
                mig.REGISTRATION_ANNOTATION_NAME
            ].decode('utf-8')
        )
        self.assertEqual(
            (registration['site'], registration['version']),
            ('site-alpha', 'v1'),
        )
        self.assertEqual(small_dest['annotations']['note'], b'small-note')
        self.assertEqual(
            store[('dst-bucket', 'dup-a')]['tags'][
                mig.DEFAULT_VERSION_TAG_KEY
            ],
            'v1',
        )
        self.assertEqual(
            store[('dst-bucket', 'dup-b')]['tags'][
                mig.DEFAULT_VERSION_TAG_KEY
            ],
            'v2',
        )
        # Preserved common attribute (object Metadata) survived the copy.
        self.assertEqual(
            store[('dst-bucket', 'small-one')]['metadata'],
            {'migrated-by': 'old-warehouse'},
        )

        # The migration never reads object bodies; copies are server-side.
        self.assertNotIn('get_object', [method for method, _ in client.calls])

        # New report recognizes only registry pairs; legacy report reads
        # common attributes and tags without registry/annotation semantics.
        with open(os.path.join(state, mig.NEW_REPORT_FILENAME), encoding='utf-8') as handle:
            new_report = json.load(handle)
        self.assertEqual(new_report['counts'][mig.VERIFIED], 4)
        self.assertEqual(len(new_report['recognized']), 4)
        legacy = batch.build_legacy_report()
        self.assertEqual(len(legacy['items']), 4)
        for entry in legacy['items']:
            self.assertIn('common_attributes', entry)
            self.assertIn('tags', entry)
            self.assertNotIn('registry', entry)
        self.assertTrue(
            os.path.exists(os.path.join(state, mig.LEGACY_REPORT_FILENAME))
        )

        # The two attribute lists were persisted and are re-loadable.
        tags_manifest = mig.load_tags_manifest(
            os.path.join(state, mig.TAGS_MANIFEST_FILENAME)
        )
        self.assertEqual(tags_manifest['small-one']['env'], 'prod')
        ann_manifest = mig.load_annotations_manifest(
            os.path.join(state, mig.ANNOTATIONS_MANIFEST_FILENAME)
        )
        self.assertEqual(ann_manifest['small-one'][0]['name'], 'note')

        # A genuine re-open with a brand-new client/manager skips every
        # verified checkpoint and issues zero client calls.
        client_reopened = FakeS3Client(store=store)
        manager_reopened = make_manager(client_reopened)
        reopened = mig.MigrationBatch.open(
            state, manager=manager_reopened, registry=registry
        )
        second = reopened.resume()
        self.assertEqual(len(second.results), 4)
        self.assertTrue(all(result.ok for result in second.results))
        self.assertEqual(client_reopened.calls, [])
        self.assertEqual(reopened.total_metadata_reads, 0)
        manager_reopened.shutdown()
        manager.shutdown()

    def test_late_trusted_metadata_supplemented_before_real_reopen_resume(self):
        store = {}
        client = FakeS3Client(store=store)
        manager = make_manager(client)
        seed_object(client, 'src', 'late', body=b'late-body')
        items = [
            {
                'id': 'late-1',
                'source_bucket': 'src',
                'source_key': 'late',
                'dest_bucket': 'dst',
                'dest_key': 'late',
                'size': 9,
                'metadata_ready': False,
            }
        ]
        state = self.state_dir('late')
        batch = mig.MigrationBatch.create(
            state, items, manager=manager, registry=mig.SiteRegistry()
        )
        first = batch.run()
        self.assertEqual(
            first.counts.get(mig.PENDING_METADATA), 1, first.to_dict()
        )
        copy_calls = [
            call
            for call in client.calls
            if call[0] in ('copy_object', 'create_multipart_upload')
        ]
        self.assertEqual(len(copy_calls), 1)

        # Trusted source metadata arrives mid-move: refresh both lists and
        # the real migration registry on disk.
        mig.write_tags_manifest(
            os.path.join(state, mig.TAGS_MANIFEST_FILENAME),
            {'late-1': {'migration-site': 'site-late',
                        'migration-version': 'v7', 'env': 'late'}},
        )
        mig.write_annotations_manifest(
            os.path.join(state, mig.ANNOTATIONS_MANIFEST_FILENAME),
            {'late-1': [{'name': 'trusted-note', 'payload': b'from-trusted'}]},
        )
        registry = mig.SiteRegistry([('site-late', 'v7')])
        registry.to_file(os.path.join(state, mig.REGISTRY_FILENAME))

        # Real restart: new client/manager over the same server-side store.
        client_two = FakeS3Client(store=store)
        manager_two = make_manager(client_two)
        reopened = mig.MigrationBatch.open(
            state, manager=manager_two, registry=registry
        )
        second = reopened.resume()
        self.assertEqual(
            second.results[0].status, mig.VERIFIED, second.to_dict()
        )
        methods_two = [method for method, _ in client_two.calls]
        self.assertNotIn('copy_object', methods_two)
        self.assertNotIn('create_multipart_upload', methods_two)
        self.assertIn('put_object_tagging', methods_two)
        self.assertIn('put_object_annotation', methods_two)
        self.assertTrue(any(method in READ_METHODS for method in methods_two))

        # The body copy was never repeated against the original client.
        copy_calls_after = [
            call
            for call in client.calls
            if call[0] in ('copy_object', 'create_multipart_upload')
        ]
        self.assertEqual(len(copy_calls_after), 1)

        manager_two.shutdown()
        manager.shutdown()

    def test_exception_outcomes_are_classified_and_reported_separately(self):
        store = {}
        client = FakeS3Client(store=store, divergent_keys={'dual-dest'})
        manager = make_manager(client)
        registry = mig.SiteRegistry([('site-dual', 'v1')])
        seed_object(client, 'src', 'dual', body=b'dual-body')
        seed_object(client, 'src', 'old', body=b'old-body')
        seed_object(client, 'src', 'default', body=b'default-body')
        items = [
            {
                'id': 'dual-1',
                'source_bucket': 'src',
                'source_key': 'dual',
                'dest_bucket': 'dst',
                'dest_key': 'dual-dest',
                'size': 9,
                'site': 'site-dual',
                'version': 'v1',
                'tags': {'env': 'x'},
            },
            {
                'id': 'old-1',
                'source_bucket': 'src',
                'source_key': 'old',
                'dest_bucket': 'dst',
                'dest_key': 'old-dest',
                'size': 8,
                'old_record': {'Bucket': 'src', 'Key': 'old'},
                'old_record_required': ['tags', 'owner'],
            },
            {
                'id': 'default-1',
                'source_bucket': 'src',
                'source_key': 'default',
                'dest_bucket': 'dst',
                'dest_key': 'default-dest',
                'size': 12,
                'site': 'default',
                'version': '0',
                'tags': {'only': 'placeholder'},
            },
        ]
        state = self.state_dir('categories')
        batch = mig.MigrationBatch.create(
            state, items, manager=manager, registry=registry
        )
        result = batch.run()
        statuses = {item.item_id: item.status for item in result.results}
        self.assertEqual(statuses['dual-1'], mig.DUAL_WRITE_MISMATCH, result.to_dict())
        self.assertEqual(statuses['old-1'], mig.OLD_RECORD_INCOMPLETE, result.to_dict())
        self.assertEqual(statuses['default-1'], mig.DEFAULT_METADATA, result.to_dict())

        with open(os.path.join(state, mig.NEW_REPORT_FILENAME), encoding='utf-8') as handle:
            report = json.load(handle)
        self.assertIn('dual-1', report['exceptions'][mig.DUAL_WRITE_MISMATCH])
        self.assertIn('old-1', report['exceptions'][mig.OLD_RECORD_INCOMPLETE])
        self.assertIn(
            'default-1', report['exceptions'][mig.DEFAULT_METADATA]
        )
        self.assertEqual(report['recognized'], [])
        manager.shutdown()

    def test_inspect_marks_coincidental_body_match_pending_but_correct_verified(self):
        store = {}
        client = FakeS3Client(store=store)
        seed_object(client, 'src', 'review-src', body=b'coincident')
        seed_object(client, 'src', 'correct-src', body=b'coincident')
        # Foreign target: identical body/size/etag, but another batch's
        # unregistered site metadata and batch marker.
        seed_object(
            client,
            'dst',
            'review-dest',
            body=b'coincident',
            tags={
                mig.DEFAULT_SITE_TAG_KEY: 'site-foreign',
                mig.DEFAULT_VERSION_TAG_KEY: 'v9',
                mig.DEFAULT_BATCH_TAG_KEY: 'batch-OTHER',
            },
            annotations={
                mig.REGISTRATION_ANNOTATION_NAME: json.dumps(
                    {'site': 'site-foreign', 'version': 'v9'}
                ).encode('utf-8')
            },
        )
        registry = mig.SiteRegistry([('site-correct', 'v1')])
        state = self.state_dir('inspect')
        batch = mig.MigrationBatch.create(
            state,
            [
                {
                    'id': 'review-1',
                    'source_bucket': 'src',
                    'source_key': 'review-src',
                    'dest_bucket': 'dst',
                    'dest_key': 'review-dest',
                    'size': 10,
                    'site': 'site-correct',
                    'version': 'v1',
                },
                {
                    'id': 'correct-1',
                    'source_bucket': 'src',
                    'source_key': 'correct-src',
                    'dest_bucket': 'dst',
                    'dest_key': 'correct-dest',
                    'size': 10,
                    'site': 'site-correct',
                    'version': 'v1',
                },
            ],
            client=client,
            registry=registry,
        )
        # Seed the genuinely correct target after create so the batch marker
        # is known.
        seed_object(
            client,
            'dst',
            'correct-dest',
            body=b'coincident',
            tags={
                mig.DEFAULT_SITE_TAG_KEY: 'site-correct',
                mig.DEFAULT_VERSION_TAG_KEY: 'v1',
                mig.DEFAULT_BATCH_TAG_KEY: batch.batch_id,
            },
            annotations={
                mig.REGISTRATION_ANNOTATION_NAME: json.dumps(
                    {
                        'site': 'site-correct',
                        'version': 'v1',
                        'batch_id': batch.batch_id,
                    }
                ).encode('utf-8')
            },
        )
        inspected = {result.item_id: result.status for result in batch.inspect()}
        self.assertEqual(inspected['review-1'], mig.PENDING_REVIEW)
        self.assertEqual(inspected['correct-1'], mig.VERIFIED)
        batch.close()

    def test_recovery_hundreds_of_verified_objects_do_no_reads_under_48_mib(self):
        state = self.state_dir('scale')
        items = [
            {
                'id': f'verified-{index:03d}',
                'source_bucket': 'src',
                'source_key': f'source-{index}',
                'dest_bucket': 'dst',
                'dest_key': f'dest-{index}',
                'size': 10,
            }
            for index in range(300)
        ]
        batch = mig.MigrationBatch.create(state, items)
        for item in batch._plan_items:
            state_record = batch._new_state(item)
            state_record.update(
                status=mig.VERIFIED,
                copied=True,
                copy_path='copy_object',
                metadata_reads=5,
                updated_at=mig.now_iso(),
            )
            batch.store.save_state(state_record)

        client = FakeS3Client(store={})
        reopened = mig.MigrationBatch.open(state, client=client)
        tracemalloc.start()
        tracemalloc.reset_peak()
        result = reopened.resume()
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        self.assertEqual(len(result.results), 300)
        self.assertTrue(all(item.ok for item in result.results))
        self.assertEqual(client.calls, [])
        self.assertEqual(reopened.total_metadata_reads, 0)
        self.assertLess(peak, 48 * MB, f'recovery peak memory {peak} bytes')
        reopened.close()

    def test_recovery_metadata_reads_count_only_involved_unverified_item(self):
        store = {}
        client = FakeS3Client(store=store)
        registry = mig.SiteRegistry([('site-pending', 'v3')])
        state = self.state_dir('reads')
        items = [
            {
                'id': f'v-{index}',
                'source_bucket': 'src',
                'source_key': f'src-{index}',
                'dest_bucket': 'dst',
                'dest_key': f'dst-{index}',
                'size': 10,
            }
            for index in range(3)
        ]
        items.append(
            {
                'id': 'p1',
                'source_bucket': 'src',
                'source_key': 'p1',
                'dest_bucket': 'dst',
                'dest_key': 'p1',
                'size': 12,
                'site': 'site-pending',
                'version': 'v3',
            }
        )
        batch = mig.MigrationBatch.create(state, items, registry=registry)
        for item in batch._plan_items[:3]:
            record = batch._new_state(item)
            record.update(status=mig.VERIFIED, copied=True, metadata_reads=5)
            batch.store.save_state(record)
        pending_item = batch._plan_items[3]
        pending_state = batch._new_state(pending_item)
        pending_state.update(status=mig.PENDING_METADATA, copied=True)
        batch.store.save_state(pending_state)

        seed_object(client, 'src', 'p1', body=b'pending-body')
        seed_object(client, 'dst', 'p1', body=b'pending-body')

        reopened = mig.MigrationBatch.open(state, client=client, registry=registry)
        result = reopened.resume()
        pending = next(item for item in result.results if item.item_id == 'p1')
        self.assertEqual(pending.status, mig.VERIFIED, pending.reasons)
        self.assertEqual(pending.metadata_reads, 5)
        for method, kwargs in client.calls:
            self.assertEqual(kwargs.get('Key'), 'p1')
        read_calls = [
            call for call in client.calls if call[0] in READ_METHODS
        ]
        self.assertEqual(len(read_calls), 5)
        reopened.close()

    def test_online_normal_copy_continues_while_migration_copy_blocked(self):
        gate = threading.Event()
        entered = threading.Event()
        store = {}
        client = FakeS3Client(
            store=store, block_keys={'mig-dest'}, gate=gate, entered=entered
        )
        manager = make_manager(client)
        registry = mig.SiteRegistry([('site-mig', 'v1')])
        seed_object(client, 'src', 'mig-src', body=b'mig-body')
        seed_object(client, 'src', 'online-src', body=b'online-body')
        state = self.state_dir('concurrent')
        batch = mig.MigrationBatch.create(
            state,
            [
                {
                    'id': 'mig-1',
                    'source_bucket': 'src',
                    'source_key': 'mig-src',
                    'dest_bucket': 'dst',
                    'dest_key': 'mig-dest',
                    'size': 8,
                    'site': 'site-mig',
                    'version': 'v1',
                }
            ],
            manager=manager,
            registry=registry,
        )

        outcome = {}

        def run_migration():
            try:
                outcome['result'] = batch.run()
            except Exception as exc:  # pragma: no cover - failure path
                outcome['error'] = exc

        worker = threading.Thread(target=run_migration)
        worker.start()
        try:
            self.assertTrue(entered.wait(10), 'migration copy never started')

            online_future = manager.copy(
                {'Bucket': 'src', 'Key': 'online-src'},
                'dst',
                'online-dest',
            )
            online_future.result()
            self.assertIn(('dst', 'online-dest'), store)
            online_methods = [
                method
                for method, kwargs in client.calls
                if method == 'copy_object' and kwargs.get('Key') == 'online-dest'
            ]
            self.assertEqual(len(online_methods), 1)
        finally:
            gate.set()
            worker.join(20)

        self.assertFalse(worker.is_alive())
        self.assertNotIn('error', outcome, outcome.get('error'))
        self.assertEqual(
            outcome['result'].results[0].status,
            mig.VERIFIED,
            outcome['result'].to_dict(),
        )
        manager.shutdown()


if __name__ == '__main__':
    unittest.main()
