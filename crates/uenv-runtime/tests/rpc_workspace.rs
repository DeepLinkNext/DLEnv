//! Exercise the author SDK through the actual duplex Rust/Python RPC boundary.
use serde_json::{Value, json};
use std::process::Command;
use uenv_runtime::ports::{ScoringFileChunk, ScoringSandboxRequest};
use uenv_runtime::rpc::RpcProcess;

#[test]
fn python_workspace_binary_roundtrip() {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let python = std::env::var("UENV_TEST_PYTHON").unwrap_or("python3".into());
    let mut command = Command::new(python);
    command.env(
        "PYTHONPATH",
        format!(
            "{}:{}",
            root.join("python/uenv_sdk/src").display(),
            root.join("python/uenv_worker/src").display()
        ),
    );
    command.args(["-c", r#"
import os,sys,time
from uenv.sdk.workspace import RemoteWorkspace
from uenv.worker.rpc import RpcPeer
peer=None
def transfer(params):
    data=bytes(range(256))*1024+b'\x00\xffend'
    rounds=params['rounds']
    start=time.monotonic()
    with RemoteWorkspace(lambda op,**kw:peer.request('scoring.sandbox',{'operation':op,**kw})) as workspace:
        for _ in range(rounds):
            workspace.write_file('data',data)
            assert workspace.read_file('data')==data
        workspace.configure_bindings([{'source':'repo','destination':'/app'}])
        workspace.write_file('empty',b'')
        assert workspace.read_file('empty')==b''
    return {'bytes':len(data)*rounds,'seconds':time.monotonic()-start}
peer=RpcPeer(sys.stdin.buffer,sys.stdout.buffer,{'transfer':transfer,'host.close':lambda p:{}},start=False)
peer.start();peer.wait()
"#]);
    let process = RpcProcess::spawn(&mut command).unwrap();
    let mut content = Vec::<u8>::new();
    let mut closed = false;
    let rounds = std::env::var("UENV_TRANSFER_ROUNDS")
        .unwrap_or("2".into())
        .parse::<usize>()
        .unwrap();
    let result = process
        .call_with(
            "transfer",
            json!({"rounds":rounds}),
            60_000,
            &mut |method, params| {
                if method == "__poll" {
                    return Ok(Value::Null);
                }
                assert_eq!(method, "scoring.sandbox");
                let request: ScoringSandboxRequest =
                    serde_json::from_value(params.clone()).unwrap();
                match request {
                    ScoringSandboxRequest::Open {} => Ok(json!({"session_id":1})),
                    ScoringSandboxRequest::Write {
                        session_id,
                        offset,
                        content: data,
                        ..
                    } => {
                        assert_eq!(session_id, 1);
                        if offset == 0 {
                            content.clear();
                        }
                        assert_eq!(offset as usize, content.len());
                        content.extend(data);
                        Ok(Value::Null)
                    }
                    ScoringSandboxRequest::Read {
                        session_id, offset, ..
                    } => {
                        assert_eq!(session_id, 1);
                        let start = offset as usize;
                        let end = (start + 256 * 1024).min(content.len());
                        Ok(serde_json::to_value(ScoringFileChunk {
                            content: content[start..end].to_vec(),
                        })
                        .unwrap())
                    }
                    ScoringSandboxRequest::ConfigureBindings {
                        session_id,
                        bindings,
                    } => {
                        assert_eq!(session_id, 1);
                        assert_eq!(bindings.len(), 1);
                        assert_eq!(bindings[0].source, "repo");
                        assert_eq!(bindings[0].destination, "/app");
                        assert!(!content.is_empty());
                        Ok(Value::Null)
                    }
                    ScoringSandboxRequest::Close { session_id } => {
                        assert_eq!(session_id, 1);
                        closed = true;
                        Ok(Value::Null)
                    }
                    _ => panic!("unexpected operation"),
                }
            },
        )
        .unwrap();
    assert!(closed);
    assert_eq!(result["bytes"], json!((256 * 1024 + 5) * rounds));
    eprintln!("WORKSPACE_RPC_MEASUREMENT={result}");
    process.shutdown().unwrap();
}
