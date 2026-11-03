//! Descriptor-relative exchange with a scoring workspace. Never follow candidate links.
use crate::{ControlError, Result};
use std::fs::{File, OpenOptions};
use std::io::{Read, Seek, SeekFrom};
use std::os::fd::AsRawFd;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Component, Path, PathBuf};

use crate::ports::WORKSPACE_CHUNK_SIZE as CHUNK_SIZE;
pub const FILE_LIMIT: u64 = 64 * 1024 * 1024;
fn io_error(error: std::io::Error) -> ControlError {
    if error.kind() != std::io::ErrorKind::NotFound {
        eprintln!(
            "Scoring workspace file I/O failed: {:?}, os_error={:?}",
            error.kind(),
            error.raw_os_error()
        );
    }
    ControlError::new(if error.kind() == std::io::ErrorKind::NotFound {
        "SCORING_FILE_NOT_FOUND"
    } else {
        "SCORING_FILE_IO_FAILED"
    })
}
fn directory(path: &Path) -> Result<File> {
    OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_DIRECTORY)
        .open(path)
        .map_err(io_error)
}
fn child(parent: &File, name: &std::ffi::OsStr) -> PathBuf {
    PathBuf::from(format!("/proc/self/fd/{}", parent.as_raw_fd())).join(name)
}
fn parent(root: &Path, name: &str) -> Result<(File, std::ffi::OsString)> {
    let path = Path::new(name);
    let path = if path.is_absolute() {
        path.strip_prefix("/workspace")
            .map_err(|_| ControlError::new("WORKSPACE_PATH_OUTSIDE_ROOT"))?
    } else {
        path
    };
    let parts: Vec<_> = path.components().collect();
    if parts.is_empty() || parts.iter().any(|p| !matches!(p, Component::Normal(_))) {
        return Err(ControlError::new("WORKSPACE_PATH_OUTSIDE_ROOT"));
    }
    let mut dir = directory(root)?;
    for part in &parts[..parts.len() - 1] {
        dir = directory(&child(&dir, part.as_os_str()))?;
    }
    Ok((dir, parts.last().unwrap().as_os_str().to_owned()))
}
fn regular(file: &File) -> Result<u64> {
    let meta = file.metadata().map_err(io_error)?;
    if !meta.is_file() || meta.nlink() != 1 {
        return Err(ControlError::new("WORKSPACE_REGULAR_FILE_REQUIRED"));
    }
    if meta.len() > FILE_LIMIT {
        return Err(ControlError::new("WORKSPACE_FILE_LIMIT"));
    }
    Ok(meta.len())
}
pub fn read_chunk(root: &Path, path: &str, offset: u64) -> Result<Vec<u8>> {
    let (parent, name) = parent(root, path)?;
    let mut file = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(child(&parent, &name))
        .map_err(io_error)?;
    let size = regular(&file)?;
    if offset > size {
        return Err(ControlError::new("WORKSPACE_REGULAR_FILE_REQUIRED_OFFSET"));
    }
    file.seek(SeekFrom::Start(offset)).map_err(io_error)?;
    let mut bytes = Vec::new();
    file.take(CHUNK_SIZE as u64)
        .read_to_end(&mut bytes)
        .map_err(io_error)?;
    Ok(bytes)
}
pub fn write_chunk(
    root: &Path,
    path: &str,
    offset: u64,
    content: &[u8],
    owner: (u32, u32),
    write: impl FnOnce(File, &[u8]) -> Result<()>,
) -> Result<()> {
    if content.len() > CHUNK_SIZE
        || offset
            .checked_add(content.len() as u64)
            .is_none_or(|n| n > FILE_LIMIT)
    {
        return Err(ControlError::new("WORKSPACE_FILE_LIMIT"));
    }
    let (parent, name) = parent(root, path)?;
    let target = child(&parent, &name);
    let mut options = OpenOptions::new();
    options
        .write(true)
        .mode(0o666)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK);
    // O_CREAT on an existing container-owned file in a sticky workspace is
    // denied by fs.protected_regular, including for the root service account.
    // Create atomically when absent; reopen without O_CREAT when present.
    // Never truncate until the descriptor's regular-file/link checks pass.
    let opened = if offset == 0 {
        match options.create_new(true).open(&target) {
            Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => {
                options.create_new(false).open(&target)
            }
            result => result,
        }
    } else {
        options.open(&target)
    };
    let mut file = opened.map_err(io_error)?;
    let size = regular(&file)?;
    if offset == 0 {
        // Ownership is selected by the backend: Process roles map their user
        // to the service account; container roles use the container UID/GID.
        let meta = file.metadata().map_err(io_error)?;
        if (meta.uid(), meta.gid()) != owner {
            std::os::unix::fs::fchown(&file, Some(owner.0), Some(owner.1)).map_err(io_error)?;
        }
        file.set_len(0).map_err(io_error)?;
    } else if offset != size {
        return Err(ControlError::new("WORKSPACE_REGULAR_FILE_REQUIRED_OFFSET"));
    }
    file.seek(SeekFrom::Start(offset)).map_err(io_error)?;
    write(file, content)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;
    fn write_chunk(
        root: &Path,
        path: &str,
        offset: u64,
        content: &[u8],
        owner: (u32, u32),
    ) -> Result<()> {
        super::write_chunk(root, path, offset, content, owner, |mut file, bytes| {
            file.write_all(bytes).map_err(io_error)
        })
    }
    use std::fs;
    use std::os::unix::fs::symlink;
    #[test]
    #[ignore = "requires root and Linux fs.protected_regular; run for container workspace changes"]
    fn container_owned_capture_can_be_rewritten_in_sticky_workspace() {
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(unsafe { libc::geteuid() }, 0);
        assert!(
            fs::read_to_string("/proc/sys/fs/protected_regular")
                .unwrap()
                .trim()
                .parse::<u32>()
                .unwrap()
                >= 1
        );
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path();
        fs::set_permissions(root, fs::Permissions::from_mode(0o1777)).unwrap();
        let owner = (65534, 65534);
        write_chunk(root, "capture", 0, b"first", owner).unwrap();
        // Demonstrate the real kernel precondition that a same-user tempdir
        // unit test misses; retain this protection in production.
        let denied = OpenOptions::new()
            .write(true)
            .create(true)
            .custom_flags(libc::O_NOFOLLOW)
            .open(root.join("capture"));
        assert_eq!(
            denied.unwrap_err().kind(),
            std::io::ErrorKind::PermissionDenied
        );
        write_chunk(root, "capture", 0, b"second", owner).unwrap();
        assert_eq!(read_chunk(root, "capture", 0).unwrap(), b"second");
        write_chunk(root, "capture", 0, b"", owner).unwrap();
        write_chunk(root, "capture", 0, b"third", owner).unwrap();
        let meta = fs::metadata(root.join("capture")).unwrap();
        assert_eq!((meta.uid(), meta.gid()), owner);
        fs::hard_link(root.join("capture"), root.join("hard")).unwrap();
        assert!(write_chunk(root, "hard", 0, b"unsafe", owner).is_err());
        assert_eq!(fs::read(root.join("capture")).unwrap(), b"third");
        symlink("capture", root.join("link")).unwrap();
        assert!(write_chunk(root, "link", 0, b"unsafe", owner).is_err());
    }

    #[test]
    fn chunk_exchange_and_links() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path();
        let owner = (unsafe { libc::geteuid() }, unsafe { libc::getegid() });
        let bytes = vec![255; CHUNK_SIZE];
        write_chunk(root, "input", 0, &bytes, owner).unwrap();
        write_chunk(root, "input", CHUNK_SIZE as u64, b"end", owner).unwrap();
        assert_eq!(read_chunk(root, "input", 0).unwrap(), bytes);
        assert_eq!(
            read_chunk(root, "input", CHUNK_SIZE as u64).unwrap(),
            b"end"
        );
        symlink("input", root.join("link")).unwrap();
        assert!(read_chunk(root, "link", 0).is_err());
        assert!(write_chunk(root, "link", 0, b"no", owner).is_err());
        fs::hard_link(root.join("input"), root.join("hard")).unwrap();
        assert!(read_chunk(root, "hard", 0).is_err());
        assert!(read_chunk(root, "../secret", 0).is_err());
        assert!(read_chunk(root, "/etc/passwd", 0).is_err());
    }
}
