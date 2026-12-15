#!/usr/bin/env python3
"""固定执行指令和标准的本轮版本。只读取文档和标准，不安装或运行远端代码。"""
import argparse
import io
import json
import re
import shutil
import stat
import tempfile
import time
import zipfile
import zlib
from pathlib import Path

import fetch_standards as standards
from fetch_standards import FetchError, digest

REPO = 'kb24lfy/check-design'
PREFIX = 'skills/check-design/'
SOURCE = Path(__file__).resolve().parents[1] / 'standards-source.json'
REQUIRED = {'SKILL.md'} | {'references/' + name + '.md' for name in (
    'clear-review', 'design-checklist', 'figma-comments', 'prd-comparison',
    'report-template', 'source-reading', 'standards-reading', 'setup')}


def check_docs(paths):
    if not REQUIRED <= set(paths) or len(paths) > 48:
        raise FetchError('执行指令不完整或超出数量限制。')
    for path in paths:
        if path != 'SKILL.md' and not re.fullmatch(r'references/[a-zA-Z0-9_-]+\.md', path):
            raise FetchError('执行指令路径无效。')


def read_docs(archive, root, content, directory):
    prefix = root + PREFIX
    paths = [name[len(prefix):] for name in archive.namelist()
             if name.startswith(prefix) and name.endswith('.md')]
    check_docs(paths)
    (directory / 'references').mkdir(parents=True)
    hashes = {}
    for path in paths:
        data = content(PREFIX + path)
        text = data.decode('utf-8').strip()
        if not text or (path == 'SKILL.md' and not {'name: check-design', '# 设计检查'} <= set(text.splitlines())):
            raise FetchError('执行指令为空或 Skill 标识错误。')
        (directory / path).write_bytes(data)
        hashes[path] = digest(data)
    return hashes


def verify(output, source, instructions_only):
    lock = json.loads((output / 'review.json').read_text())
    if (lock['repo'] != REPO or not re.fullmatch('[a-f0-9]{40}', lock['commit'])
            or lock['instructions_only'] != instructions_only):
        raise FetchError('评审来源、版本或模式不匹配。')
    hashes = lock['instructions']
    check_docs(hashes)
    for path, expected in hashes.items():
        file = output / 'instructions' / path
        if file.is_symlink() or digest(file.read_bytes()) != expected:
            raise FetchError('本轮执行指令已更改，停止评审。')
    if not instructions_only:
        snapshot = standards.verify_directory(output / 'rules', source)
        if snapshot['commit'] != lock['standards_commit'] or (
                default_source(source) and snapshot['commit'] != lock['commit']):
            raise FetchError('指令与标准的版本不匹配。')
    return lock


def default_source(source):
    return (source['owner'], source['repo'], source['ref']) == ('kb24lfy', 'check-design', 'main')


def sync(output, source, reader=standards.get, *, resume=False, instructions_only=False):
    if resume:
        return verify(output, source, instructions_only)
    if output.exists():
        raise FetchError('新评审请使用未占用的目录。同轮续接才可使用 --resume。')
    # The standards source is configurable. Never grant it control of the workflow.
    # Use a fresh ref URL so intermediate caches cannot reuse a previous round's response.
    url = f'https://api.github.com/repos/{REPO}/git/ref/heads/main?check={time.time_ns()}'
    ref = json.loads(reader(url))
    if ref['ref'] != 'refs/heads/main' or ref['object']['type'] != 'commit':
        raise FetchError('GitHub 返回了非预期的分支或对象。')
    sha = ref['object']['sha']
    if not re.fullmatch('[a-f0-9]{40}', sha):
        raise FetchError('无法确认 GitHub main 版本。')
    data = reader(f'https://codeload.github.com/{REPO}/zip/{sha}')
    output.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix='.review-', dir=output.parent))
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            root = 'check-design-' + sha + '/'
            if archive.comment != sha.encode() or len(set(archive.namelist())) != len(archive.infolist()):
                raise FetchError('GitHub 归档版本不符或文件重复。')

            def content(path):
                # Never extract the repository. Only materialize requested documents and data.
                item = archive.getinfo(root + path)
                if stat.S_ISLNK(item.external_attr >> 16) or item.file_size > standards.MAX_FILE:
                    raise FetchError('归档中有无效文件。')
                return archive.read(item)

            hashes = read_docs(archive, root, content, stage / 'instructions')
            lock = dict(repo=REPO, commit=sha, instructions=hashes, instructions_only=instructions_only)
            if not instructions_only:
                if default_source(source):
                    snapshot, _ = standards.fetch_pinned(source, stage / 'rules', sha, content)
                else:
                    snapshot, _ = standards.fetch(source, stage / 'rules', reader)
                lock['standards_commit'] = snapshot['commit']
        (stage / 'review.json').write_text(json.dumps(lock, indent=2) + '\n')
        verify(stage, source, instructions_only)
        stage.rename(output)
        return lock
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True, help='本轮独立目录')
    parser.add_argument('--resume', action='store_true', help='仅校验并续接同一轮，离线可用')
    parser.add_argument('--instructions-only', action='store_true', help='只准备指令，不生成标准快照')
    args = parser.parse_args()
    output = args.output.resolve()
    try:
        lock = sync(output, standards.config_read(SOURCE), resume=args.resume,
                    instructions_only=args.instructions_only)
        print(json.dumps(dict(status='resumed' if args.resume else 'synced', commit=lock['commit'],
                              instructions=str(output / 'instructions' / 'SKILL.md'),
                              rules=None if args.instructions_only else str(output / 'rules'),
                              standards_commit=lock.get('standards_commit')), ensure_ascii=False))
    except (FetchError, ValueError, TypeError, KeyError, OSError, zipfile.BadZipFile,
            RuntimeError, AttributeError, EOFError, zlib.error) as exc:
        reason = str(exc) if isinstance(exc, FetchError) else '指令或标准快照不完整，请检查网络、目录和版本。'
        print(json.dumps(dict(status='blocked', reason=reason), ensure_ascii=False))
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
