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


#[test]
fn component_diagnostic_crosses_both_rpc_directions_without_exception_text() {
    let root=std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let mut command=Command::new(std::env::var("UENV_TEST_PYTHON").unwrap_or("python3".into()));
    command.env("PYTHONPATH",format!("{}:{}",root.join("python/uenv_sdk/src").display(),root.join("python/uenv_worker/src").display()));
    command.args(["-c",r#"
import sys
from uenv.worker.rpc import RpcPeer
from uenv.sdk.errors import RpcError
reference={'uri':'file:diagnostic','digest':'sha256:'+'a'*64,'size_bytes':1,'media_type':'application/json'}
def fail(params):
    raise RpcError('REPOSITORY_PREPARATION_FAILED',diagnostic_ref=reference)
def callback(params):
    try: peer.request('worker.fail',{})
    except RpcError as error:
        assert error.code=='WORKER_FAILURE'
        assert error.diagnostic_ref==reference
        return {'verified':True}
peer=RpcPeer(sys.stdin.buffer,sys.stdout.buffer,{'fail':fail,'callback':callback,'host.close':lambda p:{}},start=False)
peer.start();peer.wait()
"#]);
    let process=RpcProcess::spawn(&mut command).unwrap();
    let reference=json!({"uri":"file:diagnostic","digest":format!("sha256:{}","a".repeat(64)),"size_bytes":1,"media_type":"application/json"});
    let error=process.call("fail",json!({}),5000).unwrap_err();
    assert_eq!(error.code,"REPOSITORY_PREPARATION_FAILED");
    assert_eq!(error.diagnostic_ref.as_ref(),Some(&reference));
    let result=process.call_with("callback",json!({}),5000,&mut |method,_| {
        if method=="__poll" {return Ok(Value::Null)}
        assert_eq!(method,"worker.fail");
        Err(uenv_runtime::ControlError::new("WORKER_FAILURE").with_diagnostic(reference.clone()))
    }).unwrap();
    assert_eq!(result["verified"],true);
    process.shutdown().unwrap();
}


#[test]
fn environment_error_diagnostic_requires_task_grant_and_existing_bytes() {
    use std::cell::RefCell;
    use std::collections::BTreeSet;
    use std::rc::Rc;
    use uenv_common::ports::FileStore;
    use uenv_common::test_support::MemoryFileStore;
    use uenv_runtime::ports::EnvironmentHost;
    use uenv_runtime::rpc::RpcEnvironmentHost;
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let mut command = Command::new(std::env::var("UENV_TEST_PYTHON").unwrap_or("python3".into()));
    command.env("PYTHONPATH", format!("{}:{}", root.join("python/uenv_sdk/src").display(), root.join("python/uenv_worker/src").display()));
    command.args(["-c", r#"
import sys
from uenv.worker.rpc import RpcPeer
from uenv.sdk.errors import RpcError
def fail(params):
    raise RpcError('REPOSITORY_PREPARATION_FAILED',diagnostic_ref=params['final_answer'])
peer=RpcPeer(sys.stdin.buffer,sys.stdout.buffer,{'environment.finalize':fail,'host.close':lambda p:{}},start=False)
peer.start();peer.wait()
"#]);
    let process = RpcProcess::spawn(&mut command).unwrap();
    let files: Rc<RefCell<dyn FileStore>> = Rc::new(RefCell::new(MemoryFileStore::default()));
    let reference = files.borrow_mut().put_bytes(b"diagnostic", "application/json").unwrap();
    let readable = Rc::new(RefCell::new(BTreeSet::new()));
    let mut environment = RpcEnvironmentHost { process: process.clone(), files, readable_artifacts: readable.clone() };
    assert_eq!(environment.finalize(&reference, 5000).unwrap_err().code, "ENVIRONMENT_ARTIFACT_ACCESS_DENIED");
    readable.borrow_mut().insert(uenv_contracts::canonical_bytes(&reference).unwrap());
    let error = environment.finalize(&reference, 5000).unwrap_err();
    assert_eq!(error.code, "REPOSITORY_PREPARATION_FAILED");
    assert_eq!(error.diagnostic_ref.as_ref(), Some(&reference));
    let mut missing = reference.clone();
    missing["digest"] = json!(format!("sha256:{}", "f".repeat(64)));
    readable.borrow_mut().insert(uenv_contracts::canonical_bytes(&missing).unwrap());
    assert_eq!(environment.finalize(&missing, 5000).unwrap_err().code, "ENVIRONMENT_ARTIFACT_ACCESS_DENIED");
    process.shutdown().unwrap();
}

#[test]
fn scorer_error_diagnostic_cannot_publish_private_input() {
    use uenv_runtime::ports::{ScorerHost, ScoringContext};
    use uenv_runtime::rpc::RpcScorerHost;
    use uenv_runtime::{ControlError, Result};
    struct Context { publish: bool, exists: bool }
    impl ScoringContext for Context {
        fn can_publish_artifact(&self, _: &Value) -> Result<bool> { Ok(self.publish) }
        fn scoring_sandbox(&mut self, _: &ScoringSandboxRequest) -> Result<Value> { Err(ControlError::new("NOT_USED")) }
        fn read_artifact(&self, _: &Value) -> Result<Vec<u8>> {
            if self.exists { Ok(vec![1]) } else { Err(ControlError::new("FILE_NOT_FOUND")) }
        }
        fn remaining_timeout_ms(&self) -> Result<u64> { Ok(5000) }
    }
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let mut command = Command::new(std::env::var("UENV_TEST_PYTHON").unwrap_or("python3".into()));
    command.env("PYTHONPATH", format!("{}:{}", root.join("python/uenv_sdk/src").display(), root.join("python/uenv_worker/src").display()));
    command.args(["-c", r#"
import sys
from uenv.worker.rpc import RpcPeer
from uenv.sdk.errors import RpcError
def fail(params):
    raise RpcError('SCORER_TIMEOUT',diagnostic_ref=params['request'])
peer=RpcPeer(sys.stdin.buffer,sys.stdout.buffer,{'scorer.score':fail,'host.close':lambda p:{}},start=False)
peer.start();peer.wait()
"#]);
    let process = RpcProcess::spawn(&mut command).unwrap();
    let mut scorer = RpcScorerHost(process.clone());
    let reference = json!({"uri":"file:private", "digest":format!("sha256:{}", "a".repeat(64)), "size_bytes":1, "media_type":"application/json"});
    for (publish, exists) in [(false,true), (true,false), (true,true)] {
        let error = scorer.score(&Value::Null, &reference, &mut Context { publish, exists }).unwrap_err();
        assert_eq!(error.code, if publish && exists { "SCORER_TIMEOUT" } else { "SCORING_ARTIFACT_ACCESS_DENIED" });
        assert_eq!(error.diagnostic_ref.is_some(), publish && exists);
    }
    process.shutdown().unwrap();
}
