from copy import deepcopy
import hashlib
import json
import unittest
from jsonschema import ValidationError
from uenv.sdk import SchemaRegistry
from uenv.sdk.trajectory import load_trajectory


class TrajectoryReaderTests(unittest.TestCase):
    def setUp(self):
        self.registry = SchemaRegistry.bundled()
        self.files = {}
        self.identity = dict(run_id='run', episode_id='episode', attempt_id=1, sample_id='task', dataset=dict(id='example', revision='v1', split='test', subset=''))
        self.events = [dict(self.identity, schema_version='vnext.3', event_id='event-0', sequence=0,
            occurred_at_ms=1, kind='terminal', payload={'execution_status':'completed',
                'usage':dict(generation_count=0, tool_call_count=0, output_token_count=0)})]

    def put(self, data, media):
        digest = 'sha256:' + hashlib.sha256(data).hexdigest()
        self.files[digest] = data
        return dict(uri='uenv-file://'+digest, digest=digest, size_bytes=len(data), media_type=media)

    def manifest(self, events=None, **overrides):
        data = b''.join(json.dumps(e).encode()+b'\n' for e in (self.events if events is None else events))
        value = dict(self.identity, schema_version='vnext.3', event_count=1,
            event_segments=[self.put(data, 'application/x-ndjson')], trajectory_status='final_complete', created_at_ms=2)
        value.update(overrides)
        return self.put(json.dumps(value).encode(), 'application/json')

    def load(self, ref):
        return load_trajectory(ref, lambda r:self.files[r['digest']], self.registry, identity=self.identity)

    def test_final_and_partial_share_reader_without_renumbering(self):
        self.assertEqual(self.load(self.manifest())[1], self.events)
        events = deepcopy(self.events)
        events[0]['sequence'] = 3
        self.assertEqual(self.load(self.manifest(events, trajectory_status='final_partial'))[1][0]['sequence'], 3)
        with self.assertRaises(ValueError): self.load(self.manifest(events))

    def test_same_sample_number_from_another_dataset_is_rejected(self):
        for field in ('id', 'revision', 'split', 'subset'):
            with self.subTest(field=field):
                dataset = dict(self.identity['dataset'], **{field: 'other'})
                with self.assertRaisesRegex(ValueError, 'identity mismatch'):
                    self.load(self.manifest(dataset=dataset))
                events = deepcopy(self.events)
                events[0]['dataset'] = dataset
                with self.assertRaisesRegex(ValueError, 'identity mismatch'):
                    self.load(self.manifest(events))

    def test_rejects_wrong_identity_count_kind_and_terminal(self):
        for overrides in [dict(episode_id='other'), dict(event_count=2), dict(trajectory_status='scoring_checkpoint')]:
            with self.subTest(overrides=overrides), self.assertRaises(ValueError): self.load(self.manifest(**overrides))
        bad = deepcopy(self.events)
        bad[0]['kind'] = 'observation'
        with self.assertRaises(ValidationError): self.load(self.manifest(bad))
        with self.assertRaises(ValueError): self.load(self.manifest([], event_count=0))

    def test_rejects_duplicate_sequence_and_event_identity(self):
        for sequence, identifier in [(0, 'different'), (1, 'event-0')]:
            events=deepcopy(self.events)*2
            events[1]=dict(events[1], sequence=sequence, event_id=identifier)
            with self.assertRaises(ValueError): self.load(self.manifest(events,event_count=2))

    def test_rejects_corrupted_bytes(self):
        reference=self.manifest()
        self.files[reference['digest']]+=b' '
        with self.assertRaises(ValueError): self.load(reference)

    def test_extension_without_dialect_uses_system_draft(self):
        self.registry.register({'$id':'uenv://test/Value','type':'object','properties':{'value':{'type':'integer'}},'required':['value'],'additionalProperties':False})
        self.registry.validate('TypedConfig',{'schema_ref':'uenv://test/Value','data':{'value':1}})
        with self.assertRaises(ValidationError):self.registry.validate('TypedConfig',{'schema_ref':'uenv://test/Value','data':{'value':'1'}})
