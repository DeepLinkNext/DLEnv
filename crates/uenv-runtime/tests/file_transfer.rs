use serde_json::json;
use uenv_common::ports::FileStore;
use uenv_common::storage::ArtifactReaders;
use uenv_common::storage::LocalFileStore;
use uenv_contracts::digest_bytes;

fn reference(bytes: &[u8]) -> serde_json::Value {
    let digest = digest_bytes(bytes);
    json!({"uri":format!("uenv-file://{digest}"),"digest":digest,"size_bytes":bytes.len(),"media_type":"application/octet-stream"})
}
#[test]
fn interrupted_and_corrupt_uploads_never_publish_objects() {
    let temp = tempfile::tempdir().unwrap();
    let files = LocalFileStore::open(temp.path()).unwrap();
    let expected = reference(b"abc");
    {
        let mut upload = files.begin_upload(&expected).unwrap();
        upload.write_chunk(b"a").unwrap();
    }
    assert!(files.read(&expected).is_err());
    let mut upload = files.begin_upload(&expected).unwrap();
    upload.write_chunk(b"bad").unwrap();
    assert_eq!(
        upload.finish().unwrap_err().code,
        "ARTIFACT_INTEGRITY_MISMATCH"
    );
    assert!(files.read(&expected).is_err());
    let mut upload = files.begin_upload(&expected).unwrap();
    assert_eq!(
        upload.write_chunk(b"abcd").unwrap_err().code,
        "INVALID_INPUT_FILE_CHUNK"
    );
    drop(upload);
    for prefix in std::fs::read_dir(temp.path().join("objects")).unwrap() {
        assert_eq!(
            std::fs::read_dir(prefix.unwrap().path()).unwrap().count(),
            0
        );
    }
}
#[test]
fn streamed_upload_is_idempotent_and_reader_checks_order_and_corruption() {
    let temp = tempfile::tempdir().unwrap();
    let files = LocalFileStore::open(temp.path()).unwrap();
    let bytes = vec![42u8; 3 * 256 * 1024 + 19];
    let expected = reference(&bytes);
    for _ in 0..2 {
        let mut upload = files.begin_upload(&expected).unwrap();
        for chunk in bytes.chunks(256 * 1024) {
            upload.write_chunk(chunk).unwrap();
        }
        assert_eq!(upload.finish().unwrap(), expected);
    }
    let mut readers = ArtifactReaders::default();
    let mut actual = Vec::new();
    while actual.len() < bytes.len() {
        let query = json!({"artifact_ref":expected,"offset":actual.len()});
        let chunk: Vec<u8> = serde_json::from_value(
            readers
                .read_chunk(&query, |r| files.open_reader(r))
                .unwrap(),
        )
        .unwrap();
        assert!(chunk.len() <= 256 * 1024);
        actual.extend(chunk);
        if actual.len() < bytes.len() {
            let error = readers
                .read_chunk(
                    &json!({"artifact_ref":expected,"offset":actual.len()+1}),
                    |r| files.open_reader(r),
                )
                .unwrap_err();
            assert_eq!(error.code, "INVALID_FILE_READ_OFFSET");
        }
    }
    assert_eq!(actual, bytes);
    let digest = expected["digest"]
        .as_str()
        .unwrap()
        .strip_prefix("sha256:")
        .unwrap();
    std::fs::write(
        temp.path().join("objects").join(&digest[..2]).join(digest),
        vec![41u8; bytes.len()],
    )
    .unwrap();
    assert!(files.open_reader(&expected).is_err());
}
#[test]
fn empty_files_and_hub_references_use_the_same_content_store() {
    let temp = tempfile::tempdir().unwrap();
    let files = LocalFileStore::open(temp.path()).unwrap();
    let mut expected = reference(b"");
    expected["uri"] = json!(format!(
        "uenv-hub-file://{}",
        expected["digest"].as_str().unwrap()
    ));
    assert_eq!(
        files.begin_upload(&expected).unwrap().finish().unwrap(),
        expected
    );
    assert_eq!(files.read(&expected).unwrap(), b"");
}
