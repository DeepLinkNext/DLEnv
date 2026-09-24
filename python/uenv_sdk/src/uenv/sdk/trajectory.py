"""Shared trajectory validation for scoring, collection and training readers."""
import hashlib
import json


def load_trajectory(reference, read, registry, *, identity=None):
    def checked(ref):
        registry.validate('ArtifactRef', ref)
        content = read(ref)
        if len(content) != ref['size_bytes'] or 'sha256:' + hashlib.sha256(content).hexdigest() != ref['digest']:
            raise ValueError('Trajectory artifact integrity mismatch')
        return content

    manifest = json.loads(checked(reference))
    registry.validate('TrajectoryManifest', manifest)
    keys = ('run_id', 'episode_id', 'attempt_id', 'dataset', 'sample_id')
    if any(key in (identity or {}) and identity[key] != manifest[key] for key in keys):
        raise ValueError('Trajectory identity mismatch')
    events, ids = [], set()
    previous = -1
    complete = manifest['trajectory_status'] != 'final_partial'
    for segment in manifest['event_segments']:
        for line in checked(segment).splitlines():
            event = json.loads(line)
            registry.validate('TrajectoryEvent', event)
            if any(event[key] != manifest[key] for key in keys):
                raise ValueError('Trajectory identity mismatch')
            sequence = event['sequence']
            if sequence <= previous or (complete and sequence != len(events)) or event['event_id'] in ids:
                raise ValueError('Trajectory sequence or event identity invalid')
            previous = sequence
            ids.add(event['event_id'])
            events.append(event)
    if len(events) != manifest['event_count']:
        raise ValueError('Trajectory event count mismatch')
    terminals = [i for i, event in enumerate(events) if event['kind'] == 'terminal']
    if (len(terminals) > 1 or (terminals and terminals[0] != len(events) - 1)
            or (manifest['trajectory_status'] == 'final_complete' and len(terminals) != 1)
            or (manifest['trajectory_status'] == 'scoring_checkpoint' and terminals)):
        raise ValueError('Invalid trajectory terminal')
    return manifest, events
