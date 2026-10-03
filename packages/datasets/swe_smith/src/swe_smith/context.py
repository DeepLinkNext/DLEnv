"""Bounded retrieval from the public task checkout, never history or scorer data."""
import json
import io
import keyword
import re
import subprocess
import sys
from importlib.resources import files
from pathlib import Path
from uuid import uuid4

CONTEXT_CHAR_LIMIT = 8000
SCAN_BYTE_LIMIT = 16 * 1024 * 1024
FILE_BYTE_LIMIT = 256 * 1024
SOURCE_SUFFIXES = {'.py', '.pyi', '.js', '.jsx', '.ts', '.tsx', '.go', '.rs',
                   '.java', '.c', '.cpp', '.h', '.rb', '.md', '.rst'}


def instruction_symbols(instruction):
    # Only identifiers explicitly named in the public request. Do not use sample
    # IDs (which can encode bug locations), private tests, bug patches or Git history.
    spans = re.findall(r'`([^`\n]+)`', instruction)
    spans += re.findall(r'\b[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+\b', instruction)
    excluded = set(keyword.kwlist) | {'self', 'cls', 'None', 'True', 'False', 'py'}
    symbols = []
    for span in spans:
        for name in re.findall(r'[A-Za-z_]\w*', span):
            if len(name) >= 3 and name not in excluded and name not in symbols:
                symbols.append(name)
    return symbols[:24]


def collect_context(root, instruction):
    root = Path(root).resolve()
    git = ['git', '-c', 'safe.directory=' + str(root), '-c', 'core.hooksPath=/dev/null']
    tree = subprocess.run(git + ['ls-tree', '-rz', '--full-tree', 'HEAD'], cwd=root,
                          check=True, capture_output=True, timeout=30).stdout
    candidates = []
    for record in tree.split(b'\0'):
        if not record:
            continue
        metadata, path = record.split(b'\t', 1)
        mode, kind, oid = metadata.decode().split()
        path = path.decode('utf-8', errors='strict')
        if kind != 'blob' or mode not in {'100644', '100755'}:
            continue  # No symlinks, submodules or untracked/private files.
        if Path(path).suffix not in SOURCE_SUFFIXES:
            continue
        if not (root / path).resolve().is_relative_to(root):
            continue
        mention = path in instruction or Path(path).name in instruction
        candidates.append((not mention, path, oid))
    symbols = instruction_symbols(instruction)
    pattern = re.compile(r'\b(?:' + '|'.join(map(re.escape, symbols)) + r')\b') if symbols else None
    if not candidates:
        return {'files': [], 'retrieval_limited': False, 'note': 'No tracked public source files found.'}
    ordered = sorted(candidates)
    sizes = subprocess.run(git + ['cat-file', '--batch-check=%(objectsize)'], cwd=root,
                           input=''.join(oid + '\n' for _, _, oid in ordered).encode(),
                           check=True, capture_output=True, timeout=30).stdout.splitlines()
    selected = []; scanned = 0; limited = False
    for candidate, size_line in zip(ordered, sizes, strict=True):
        size = int(size_line)
        if size > FILE_BYTE_LIMIT:
            limited = True
            continue
        if scanned + size > SCAN_BYTE_LIMIT:
            limited = True
            break
        scanned += size
        selected.append(candidate)
    # One bounded batch avoids starting a Git process for every repository file.
    blobs = subprocess.run(git + ['cat-file', '--batch'], cwd=root,
                           input=''.join(oid + '\n' for _, _, oid in selected).encode(),
                           check=True, capture_output=True, timeout=30).stdout
    stream = io.BytesIO(blobs); ranked = []
    for not_mentioned, path, oid in selected:
        actual_oid, kind, size = stream.readline().decode().split()
        if actual_oid != oid or kind != 'blob':
            raise ValueError('SWE_SMITH_PUBLIC_BLOB_MISMATCH')
        # Read the HEAD blob, not a setup script's modified file or a symlink.
        data = stream.read(int(size))
        if stream.read(1) != b'\n':
            raise ValueError('SWE_SMITH_PUBLIC_BLOB_TRUNCATED')
        try:
            text = data.decode('utf-8')
        except UnicodeDecodeError:
            continue
        if '\0' in text:
            continue
        lines = text.splitlines(keepends=True)
        matches = [(i, set(pattern.findall(line))) for i, line in enumerate(lines)] if pattern else []
        matches = [(i, names) for i, names in matches if names]
        if not_mentioned and not matches:
            continue
        def relevance(item):
            i, names = item
            definition = bool(re.search(r'\b(?:def|class|function)\s+(?:' +
                                         '|'.join(map(re.escape, names)) + r')\b', lines[i]))
            return (definition, len(names), -i)
        best = max(matches, key=relevance) if matches else None
        center = best[0] if best else 0
        score = (not not_mentioned, relevance(best)[0] if best else False,
                 len(set().union(*(names for _, names in matches))) if matches else 0)
        start = max(0, center - 20); end = min(len(lines), center + 41)
        excerpt = ''.join(lines[start:end])
        # Keep complete source lines and explicitly label every excerpt boundary.
        while len(excerpt) > 3500 and end > start:
            end -= 1; excerpt = ''.join(lines[start:end])
        if not excerpt:
            continue
        ranked.append((score, path, start + 1, end, len(lines), excerpt))
    blocks = []; used = 0
    for score, path, start, end, total, excerpt in sorted(ranked, key=lambda x: (tuple(-int(v) for v in x[0]), x[1])):
        block = f'File: {path} (lines {start}-{end} of {total}; excerpt only)\n```\n{excerpt}\n```'
        if used + len(block) > CONTEXT_CHAR_LIMIT:
            continue
        blocks.append(block); used += len(block)
        if len(blocks) == 4:
            break
    return {'files': blocks, 'retrieval_limited': limited,
            'note': 'Selected only from the public HEAD using identifiers in the issue; excerpts are not the entire repository.'}


def repository_context(task, workspace):
    # Execute in the prepared backend through its existing workspace capability.
    staging = '.uenv-context-' + uuid4().hex
    def checked(argv):
        result = workspace.run(argv)
        if result['exit_code']:
            from uenv.sdk.errors import RpcError
            raise RpcError('SWE_SMITH_PUBLIC_CONTEXT_FAILED')
        return result['stdout']
    checked(['mkdir', staging])
    try:
        workspace.write_file(staging + '/context.py', files(__package__).joinpath('context.py').read_bytes())
        workspace.write_file(staging + '/request.json', json.dumps({
            'root': task.input.workspace_path, 'instruction': task.input.instruction}).encode())
        return json.loads(checked([sys.executable, staging + '/context.py', staging + '/request.json']))
    finally:
        checked([sys.executable, '-c', 'import shutil,sys; shutil.rmtree(sys.argv[1])', staging])


if __name__ == '__main__':
    request = json.loads(Path(sys.argv[1]).read_text())
    print(json.dumps(collect_context(request['root'], request['instruction'])))
