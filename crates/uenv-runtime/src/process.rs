//! Linux process supervision. Namespace/cgroup isolation belongs to Backend;
//! a process group alone is not a sandbox.
use std::io::{Read, Write};
use std::os::fd::AsRawFd;
use std::os::unix::process::CommandExt;
use std::process::Command;
use std::process::Stdio;
use std::time::Duration;
use std::time::Instant;

use crate::ControlError;
use crate::Result;

unsafe extern "C" {
    fn kill(pid: i32, signal: i32) -> i32;
    fn fcntl(fd: i32, command: i32, ...) -> i32;
}

#[derive(Debug)]
pub struct CommandOutput {
    pub exit_code: i32,
    pub stdout: Vec<u8>,
    pub stderr: Vec<u8>,
}

/// Caller supplies a trusted executable and argv, never a string-built shell
/// command. Pipes are nonblocking, so inherited descriptors cannot hang reap.
pub fn run(command: &mut Command, timeout_ms: u64, output_limit: usize) -> Result<CommandOutput> {
    run_checked(command, timeout_ms, output_limit, || Ok(()))
}
pub fn run_checked(
    command: &mut Command,
    timeout_ms: u64,
    output_limit: usize,
    check: impl Fn() -> Result<()>,
) -> Result<CommandOutput> {
    run_io(command, timeout_ms, output_limit, check, None, None)
}

/// Supply bounded input while draining both output streams. Used by instance
/// uploads so writes execute inside the owning container/cgroup.
pub fn run_with_input(
    command: &mut Command,
    input: &[u8],
    timeout_ms: u64,
    output_limit: usize,
    check: impl Fn() -> Result<()>,
) -> Result<CommandOutput> {
    run_io(command, timeout_ms, output_limit, check, Some(input), None)
}

/// Stream bytes to an already validated destination through a supervised
/// command. The caller places that command in the owning task cgroup.
pub fn write_to_file(
    command: &mut Command,
    destination: std::fs::File,
    input: &[u8],
    timeout_ms: u64,
) -> Result<()> {
    let output = run_io(
        command,
        timeout_ms,
        4096,
        || Ok(()),
        Some(input),
        Some(destination),
    )?;
    if output.exit_code != 0 {
        return Err(ControlError::new("WORKSPACE_WRITE_FAILED"));
    }
    Ok(())
}

fn run_io(
    command: &mut Command,
    timeout_ms: u64,
    output_limit: usize,
    check: impl Fn() -> Result<()>,
    input: Option<&[u8]>,
    destination: Option<std::fs::File>,
) -> Result<CommandOutput> {
    check()?;
    if timeout_ms == 0 || output_limit == 0 {
        return Err(ControlError::new("INVALID_PROCESS_LIMIT"));
    }
    let started = Instant::now();
    let transferring = input.is_some();
    command.process_group(0).stderr(Stdio::piped());
    if let Some(destination) = destination {
        command.stdout(Stdio::from(destination));
    } else {
        command.stdout(Stdio::piped());
    }
    if input.is_some() {
        command.stdin(Stdio::piped());
    } else {
        command.stdin(Stdio::null());
    }
    let mut input = input.unwrap_or(&[]);
    let mut child = command.spawn().map_err(|error| {
        // Diagnose launch limits without logging commands, bootstrap, or secrets.
        eprintln!(
            "Process spawn failed: errno={:?} max_arg_bytes={}",
            error.raw_os_error(),
            command
                .get_args()
                .map(|arg| arg.as_encoded_bytes().len())
                .max()
                .unwrap_or(0)
        );
        ControlError::new("PROCESS_START_FAILED")
    })?;
    let mut stdin = child.stdin.take();
    let mut stdout = child.stdout.take();
    let mut stderr = child.stderr.take().expect("piped stderr");
    let mut output = CommandOutput {
        exit_code: -1,
        stdout: vec![],
        stderr: vec![],
    };
    let result = (|| {
        for fd in stdout
            .iter()
            .map(AsRawFd::as_raw_fd)
            .chain(stdin.iter().map(AsRawFd::as_raw_fd))
            .chain([stderr.as_raw_fd()])
        {
            // Linux F_SETFL / O_NONBLOCK; only these newly created pipes.
            if unsafe { fcntl(fd, 4, 2048) } < 0 {
                return Err(ControlError::new("PROCESS_PIPE_FAILED"));
            }
        }
        loop {
            check()?;
            let mut progressed = false;
            if input.is_empty() {
                stdin.take();
            } else if let Some(writer) = stdin.as_mut() {
                match writer.write(&input[..input.len().min(65536)]) {
                    Ok(0) => return Err(ControlError::new("PROCESS_PIPE_FAILED")),
                    Ok(n) => {
                        input = &input[n..];
                        progressed = true;
                    }
                    Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {}
                    Err(_) => return Err(ControlError::new("PROCESS_PIPE_FAILED")),
                }
            }
            for (reader, bytes) in stdout
                .as_mut()
                .map(|reader| (reader as &mut dyn Read, &mut output.stdout))
                .into_iter()
                .chain([(&mut stderr as &mut dyn Read, &mut output.stderr)])
            {
                for _ in 0..8 {
                    let mut chunk = [0; 8192];
                    match reader.read(&mut chunk) {
                        Ok(0) => break,
                        Ok(n) => {
                            bytes.extend_from_slice(&chunk[..n]);
                            if bytes.len() > output_limit {
                                return Err(ControlError::new("PROCESS_OUTPUT_LIMIT"));
                            }
                        }
                        Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => break,
                        Err(_) => return Err(ControlError::new("PROCESS_PIPE_FAILED")),
                    }
                }
            }
            if started.elapsed() >= Duration::from_millis(timeout_ms) {
                return Err(ControlError::new("PROCESS_TIMEOUT"));
            }
            if let Some(status) = child
                .try_wait()
                .map_err(|_| ControlError::new("PROCESS_WAIT_FAILED"))?
            {
                if !input.is_empty() {
                    return Err(ControlError::new("PROCESS_PIPE_FAILED"));
                }
                output.exit_code = status.code().unwrap_or(-1);
                // Drain already buffered output after exit, without waiting for
                // descendants that illegally retained stdout/stderr.
                for (reader, bytes) in stdout
                    .as_mut()
                    .map(|reader| (reader as &mut dyn Read, &mut output.stdout))
                    .into_iter()
                    .chain([(&mut stderr as &mut dyn Read, &mut output.stderr)])
                {
                    loop {
                        let mut chunk = [0; 8192];
                        match reader.read(&mut chunk) {
                            Ok(0) => break,
                            Ok(n) => {
                                bytes.extend_from_slice(&chunk[..n]);
                                if bytes.len() > output_limit {
                                    return Err(ControlError::new("PROCESS_OUTPUT_LIMIT"));
                                }
                            }
                            Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => break,
                            Err(_) => return Err(ControlError::new("PROCESS_PIPE_FAILED")),
                        }
                    }
                }
                return Ok(output);
            }
            if !progressed {
                std::thread::sleep(Duration::from_millis(if transferring { 1 } else { 5 }));
            }
        }
    })();
    // Also remove ordinary background descendants after a successful command.
    unsafe {
        kill(-(child.id() as i32), 9);
    }
    let _ = child.kill();
    let _ = child.wait();
    result
}
