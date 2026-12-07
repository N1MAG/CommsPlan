"""Bind the Windows installer to the collected payload, outside the payload tree."""
from pathlib import Path
import hashlib


def write_manifest(payload, output):
    payload, output = Path(payload), Path(output)
    if not (payload / 'CommsPlan.exe').is_file() or not (payload / '_internal').is_dir():
        raise ValueError('Complete Windows COLLECT output required')
    files = {}
    for path in sorted(payload.rglob('*')):
        if path.is_symlink():
            raise ValueError(f'Symlink in Windows payload: {path}')
        if path.is_file():
            name = path.relative_to(payload).as_posix()
            if any(c in name for c in '\r\n|'):
                raise ValueError(f'Invalid payload path: {name!r}')
            files[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    files['FreqInOut.exe'] = files['CommsPlan.exe']
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(''.join(f'{digest}|{name}\n' for name, digest in sorted(files.items())), encoding='utf-8')
    return len(files)


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--payload', type=Path, default=Path('dist/CommsPlan'))
    parser.add_argument('--output', type=Path, default=Path('dist/windows-payload.sha256'))
    args = parser.parse_args()
    print(f'Manifest: {write_manifest(args.payload, args.output)} files')
