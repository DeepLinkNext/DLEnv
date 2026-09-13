"""Internal chunk transport; authors continue to use the same ArtifactRef."""

import hashlib


def artifact_chunks(peer, method, reference):
    size = reference["size_bytes"]
    offset, hasher = 0, hashlib.sha256()
    while offset < size or offset == 0:
        data = bytes(
            peer.request(method, {"artifact_ref": reference, "offset": offset})
        )
        expected = min(256 * 1024, size - offset)
        if len(data) != expected:
            raise ValueError("ARTIFACT_STREAM_LENGTH_MISMATCH")
        hasher.update(data)
        offset += len(data)
        yield data
        if offset == size:
            break
    if "sha256:" + hasher.hexdigest() != reference["digest"]:
        raise ValueError("ARTIFACT_STREAM_DIGEST_MISMATCH")


def read_artifact(peer, method, reference):
    return b"".join(artifact_chunks(peer, method, reference))
