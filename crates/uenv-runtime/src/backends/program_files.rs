//! Private grading file exchange. RPC carries names, never bulk program data.
//! Directory descriptors and no-follow opens prevent sandbox-controlled paths
//! from making the privileged Backend read or overwrite unrelated host files.
use crate::{ControlError, Result};
use serde::Deserialize;
use std::collections::BTreeSet;
use std::fs::{self, File, OpenOptions};
use std::io::{Read, Write};
use std::os::fd::AsRawFd;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};

// Independent of the log/RPC limits. Both input and output totals are bounded;
// the existing scoring workspace quota also bounds files while programs run.
const FILE_LIMIT: usize = 64 * 1024 * 1024;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Program {
    pub argv: Vec<String>,
    pub transfer: String,
    pub input_files: Vec<String>,
    pub output_files: Vec<String>,
}

fn valid_name(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= 128
        && name != "."
        && name != ".."
        && name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
}

impl Program {
    pub fn validate(&self) -> Result<()> {
        let names: Vec<_> = self.input_files.iter().chain(&self.output_files).collect();
        if self.argv.is_empty()
            || !valid_name(&self.transfer)
            || !self.transfer.starts_with("program-transfer-")
            || self.input_files.len() > 16
            || self.output_files.len() > 16
            || names.iter().any(|s| !valid_name(s))
            || names.iter().collect::<BTreeSet<_>>().len() != names.len()
        {
            return Err(ControlError::new("INVALID_GRADING_PROGRAM"));
        }
        Ok(())
    }
}

fn io_error(_: std::io::Error) -> ControlError {
    ControlError::new("GRADING_FILE_IO_FAILED")
}

fn child(directory: &File, name: &str) -> PathBuf {
    PathBuf::from(format!("/proc/self/fd/{}", directory.as_raw_fd())).join(name)
}

fn directory(path: &Path) -> Result<File> {
    OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_DIRECTORY)
        .open(path)
        .map_err(io_error)
}

fn read(directory: &File, name: &str, remaining: usize) -> Result<Option<Vec<u8>>> {
    let file = match OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(child(directory, name))
    {
        Ok(file) => file,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(io_error(e)),
    };
    let metadata = file.metadata().map_err(io_error)?;
    if !metadata.is_file() || metadata.nlink() != 1 {
        return Err(ControlError::new("INVALID_GRADING_FILE"));
    }
    if metadata.len() > remaining as u64 {
        return Err(ControlError::new("GRADING_FILE_LIMIT"));
    }
    let mut bytes = Vec::new();
    file.take(remaining as u64 + 1)
        .read_to_end(&mut bytes)
        .map_err(io_error)?;
    if bytes.len() > remaining {
        return Err(ControlError::new("GRADING_FILE_LIMIT"));
    }
    Ok(Some(bytes))
}

pub(super) struct Transfer {
    inputs: File,
    outputs: File,
}

impl Transfer {
    pub fn open(scoring: &Path, program: &Program) -> Result<Self> {
        program.validate()?;
        let root = directory(scoring)?;
        let transfer = directory(&child(&root, &program.transfer))?;
        Ok(Self {
            inputs: directory(&child(&transfer, "inputs"))?,
            outputs: directory(&child(&transfer, "outputs"))?,
        })
    }

    pub fn copy_inputs(&self, workspace: &Path, names: &[String]) -> Result<()> {
        let mut remaining = FILE_LIMIT;
        for name in names {
            let bytes = read(&self.inputs, name, remaining)?
                .ok_or_else(|| ControlError::new("GRADING_INPUT_MISSING"))?;
            remaining -= bytes.len();
            let path = workspace.join(name);
            let mut file = OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o444)
                .open(&path)
                .map_err(io_error)?;
            file.write_all(&bytes).map_err(io_error)?;
            fs::set_permissions(path, fs::Permissions::from_mode(0o444)).map_err(io_error)?;
        }
        Ok(())
    }

    pub fn collect_outputs(&self, workspace: &Path, names: &[String]) -> Result<Vec<String>> {
        let root = directory(workspace)?;
        let mut remaining = FILE_LIMIT;
        let mut collected = Vec::new();
        for name in names {
            // A crashed program may have no output. The protected evaluator
            // receives exit_code and decides whether absence is a wrong answer.
            if let Some(bytes) = read(&root, name, remaining)? {
                remaining -= bytes.len();
                let mut file = OpenOptions::new()
                    .write(true)
                    .create_new(true)
                    .custom_flags(libc::O_NOFOLLOW)
                    .mode(0o444)
                    .open(child(&self.outputs, name))
                    .map_err(io_error)?;
                file.write_all(&bytes).map_err(io_error)?;
                collected.push(name.clone());
            }
        }
        Ok(collected)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;

    #[test]
    fn rejects_path_escape_and_duplicate_names() {
        let mut p = Program {
            argv: vec!["python3".into()],
            transfer: "program-transfer-123".into(),
            input_files: vec!["input.json".into()],
            output_files: vec!["output.json".into()],
        };
        assert!(p.validate().is_ok());
        p.output_files = vec!["../secret".into()];
        assert!(p.validate().is_err());
        p.output_files = p.input_files.clone();
        assert!(p.validate().is_err());
        p.output_files.clear();
        p.transfer = "../program-transfer-123".into();
        assert!(p.validate().is_err());
    }

    #[test]
    fn rejects_symlinks_hardlinks_directories_and_oversize_files() {
        let temp = tempfile::tempdir().unwrap();
        let root = directory(temp.path()).unwrap();
        fs::write(temp.path().join("regular"), b"content").unwrap();
        symlink("regular", temp.path().join("link")).unwrap();
        assert!(read(&root, "link", 100).is_err());
        fs::create_dir(temp.path().join("folder")).unwrap();
        assert!(read(&root, "folder", 100).is_err());
        assert_eq!(
            read(&root, "regular", 3).unwrap_err().code,
            "GRADING_FILE_LIMIT"
        );
        fs::hard_link(temp.path().join("regular"), temp.path().join("hardlink")).unwrap();
        assert!(read(&root, "hardlink", 100).is_err());
        assert!(read(&root, "missing", 100).unwrap().is_none());
        symlink(temp.path(), temp.path().join("dirlink")).unwrap();
        assert!(directory(&temp.path().join("dirlink")).is_err());
    }

    #[test]
    fn file_exchange_exceeds_rpc_limit_without_inline_bytes() {
        let temp = tempfile::tempdir().unwrap();
        let transfer = temp.path().join("program-transfer-test");
        fs::create_dir_all(transfer.join("inputs")).unwrap();
        fs::create_dir_all(transfer.join("outputs")).unwrap();
        let workspace = temp.path().join("program");
        fs::create_dir(&workspace).unwrap();
        let content = vec![b'x'; 9 * 1024 * 1024];
        fs::write(transfer.join("inputs/request.json"), &content).unwrap();
        let p = Program {
            argv: vec!["python3".into()],
            transfer: "program-transfer-test".into(),
            input_files: vec!["request.json".into()],
            output_files: vec!["result.json".into()],
        };
        let files = Transfer::open(temp.path(), &p).unwrap();
        files.copy_inputs(&workspace, &p.input_files).unwrap();
        assert_eq!(fs::read(workspace.join("request.json")).unwrap(), content);
        fs::write(workspace.join("result.json"), &content).unwrap();
        assert_eq!(
            files.collect_outputs(&workspace, &p.output_files).unwrap(),
            p.output_files
        );
        assert_eq!(
            fs::read(transfer.join("outputs/result.json")).unwrap(),
            content
        );
        // No overwrite of an existing destination, including a planted symlink.
        assert!(files.collect_outputs(&workspace, &p.output_files).is_err());
    }
}
