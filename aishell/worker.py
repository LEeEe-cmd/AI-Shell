"""固定操作命令入口。参数仅作为数据，不解释 Shell、Python 或其他代码。

独立进程以 Python -I 启动，仅支持 REGISTRY 中声明的操作。
使用目录描述符和 O_NOFOLLOW 逐层访问，禁止越界、符号链接和覆盖。
"""
import csv
import fnmatch
import hashlib
import io
import json
import os
from pathlib import PurePosixPath
import stat
import sys
import unicodedata
import uuid


REGISTRY = {
    'LIST_FILES': {'path': '.', 'description': '列出目录（不递归）'},
    'FIND_FILES': {'path': '.', 'pattern': '*.txt', 'description': '递归查找匹配文件名的普通文件'},
    'READ_TEXT': {'path': 'alpha.txt', 'lines': 20, 'description': '预览 UTF-8 文本前几行'},
    'COUNT_LINES': {'path': 'alpha.txt', 'description': '统计单个 UTF-8 文本的行数'},
    'SEARCH_TEXT': {'path': 'alpha.txt', 'keyword': '关键词',
                    'description': '在单个 UTF-8 文本中查找指定文字，返回匹配行号和总数'},
    'CREATE_DIRECTORY': {'path': 'results', 'description': '创建一个目录，父目录须已存在'},
    'CREATE_FILE': {'path': 'results/new.txt', 'description': '创建空文件，拒绝覆盖'},
    'CREATE_TEXT': {'path': 'results/notes.txt', 'text': '示例内容',
                    'description': '新建 .txt 或 .md 文件并保存文字，最多 8 KiB，拒绝覆盖'},
    'COPY_FILE': {'source': 'alpha.txt', 'destination': 'results/alpha.txt',
                  'description': '复制普通文件，拒绝覆盖；父目录须已存在'},
}
DATA_ACTIONS = frozenset(('SEARCH_FILES', 'CREATE_CSV'))
READ_ACTIONS = frozenset(('LIST_FILES', 'FIND_FILES', 'READ_TEXT', 'COUNT_LINES', 'SEARCH_TEXT', 'SEARCH_FILES'))
MAX_FILE = 1024 * 1024
MAX_NEW_TEXT = 8 * 1024
MAX_SEARCH_LINES = 200
MAX_BATCH_FILES = 24


def safe_path(value):
    if not isinstance(value, str) or not value or len(value) > 1024:
        raise ValueError('路径必须是非空相对路径，最多1024字符。')
    if any(unicodedata.category(c).startswith('C') for c in value):
        raise ValueError('路径不能包含控制字符。')
    path = PurePosixPath(value)
    if path.is_absolute() or '..' in path.parts:
        raise ValueError('拒绝绝对路径和 .. 越界路径。')
    for part in path.parts:
        if part.startswith('.') or part.endswith('.local.json') or part == 'config.local.json':
            raise ValueError('不允许访问隐藏路径或本地密钥配置。')
    return str(path)


def validate_keyword(keyword):
    if (not isinstance(keyword, str) or not keyword.strip() or len(keyword) > 256
            or keyword.splitlines() != [keyword] or '\x00' in keyword):
        raise ValueError('搜索文字必须是 1 到 256 字符的非空单行。')
    keyword.encode('utf-8')
    return keyword


def csv_path(value):
    path = safe_path(value)
    if PurePosixPath(path).suffix.lower() != '.csv':
        raise ValueError('汇总表的文件名须以 .csv 结尾。')
    return path


def validate_batch_paths(values):
    if not isinstance(values, list) or len(values) > MAX_BATCH_FILES:
        raise ValueError(f'批量处理最多支持 {MAX_BATCH_FILES} 个文件。')
    paths = [safe_path(value) for value in values]
    if '.' in paths or len(set(paths)) != len(paths):
        raise ValueError('批量处理的文件路径不可重复或指向当前目录。')
    return paths


def validate(action, parameters):
    if not isinstance(action, str) or (action not in REGISTRY and action not in DATA_ACTIONS):
        raise ValueError('不支持的操作；没有任意命令或删除操作。')
    if not isinstance(parameters, dict):
        raise ValueError('parameters 必须为对象。')
    if action == 'SEARCH_FILES':
        if set(parameters) != {'paths', 'keyword'}:
            raise ValueError('批量统计需要文件列表及搜索文字。')
        return {'paths': validate_batch_paths(parameters['paths']), 'keyword': validate_keyword(parameters['keyword'])}
    if action == 'CREATE_CSV':
        rows = parameters.get('rows')
        if set(parameters) != {'path', 'rows'} or not isinstance(rows, list) or len(rows) > MAX_BATCH_FILES:
            raise ValueError('汇总表需要目标和统计记录。')
        if not all(isinstance(row, dict) and set(row) == {'path', 'match_count'}
                   and type(row['match_count']) is int and 0 <= row['match_count'] <= MAX_FILE for row in rows):
            raise ValueError('统计记录须包含文件路径和匹配行数。')
        paths = validate_batch_paths([row['path'] for row in rows])
        return {'path': csv_path(parameters['path']),
                'rows': [{'path': path, 'match_count': row['match_count']} for path, row in zip(paths, rows)]}
    paths = {'source', 'destination'} if action == 'COPY_FILE' else {'path'}
    required = paths | {'SEARCH_TEXT': {'keyword'}, 'CREATE_TEXT': {'text'}}.get(action, set())
    optional = {'pattern'} if action == 'FIND_FILES' else ({'lines'} if action == 'READ_TEXT' else set())
    if not required <= set(parameters) or set(parameters) - required - optional:
        raise ValueError('操作参数缺失或包含不允许的字段。')
    result = {key: safe_path(parameters[key]) for key in paths}
    if action.startswith('CREATE_') and result['path'] == '.':
        raise ValueError('创建目标不能是当前目录。')
    if action == 'COPY_FILE' and (result['source'] == '.' or result['destination'] == '.'):
        raise ValueError('复制必须明确指定源文件和目标文件名。')
    if action == 'FIND_FILES':
        pattern = parameters.get('pattern', '*')
        if (not isinstance(pattern, str) or not pattern or len(pattern) > 256 or '/' in pattern
                or any(unicodedata.category(c).startswith('C') for c in pattern)):
            raise ValueError('pattern 只能是文件名通配模式，不能包含路径。')
        result['pattern'] = pattern
    if action == 'READ_TEXT':
        lines = parameters.get('lines', 20)
        if type(lines) is not int or not 1 <= lines <= 200:
            raise ValueError('预览行数必须是1到200的整数。')
        result['lines'] = lines
    if action == 'SEARCH_TEXT':
        result['keyword'] = validate_keyword(parameters['keyword'])
    if action == 'CREATE_TEXT':
        if PurePosixPath(result['path']).suffix.lower() not in ('.txt', '.md'):
            raise ValueError('新文本的文件名须以 .txt 或 .md 结尾。')
        text = parameters['text']
        if not isinstance(text, str) or not text or '\x00' in text or len(text.encode('utf-8')) > MAX_NEW_TEXT:
            raise ValueError('待写入内容必须为不含空字符、最多 8 KiB 的非空 UTF-8 文本。')
        result['text'] = text
    return result


def open_dir(root, path):
    fd = os.dup(root)
    try:
        for part in PurePosixPath(path).parts:
            new = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = new
        return fd
    except BaseException:
        os.close(fd)
        raise


def parent(root, path):
    p = PurePosixPath(path)
    return open_dir(root, str(p.parent)), p.name


def inspect(root, path, target=False, kind=None):
    """调用前预检；实际执行进程还会再次逐层检查。"""
    if path == '.':
        if kind == 'file':
            raise ValueError('需要普通文件，当前路径是目录。')
        return
    fd, name = parent(root, path)
    try:
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            if target:
                return
            raise
        if target:
            raise FileExistsError('目标已存在，拒绝覆盖或更改。')
        if stat.S_ISLNK(info.st_mode):
            raise ValueError('不允许访问符号链接。')
        if not stat.S_ISDIR(info.st_mode) and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            raise ValueError('只允许目录和无硬链接的普通文件。')
        if kind == 'directory' and not stat.S_ISDIR(info.st_mode):
            raise ValueError('这一步需要目录。')
        if kind == 'file' and not stat.S_ISREG(info.st_mode):
            raise ValueError('这一步需要普通文件。')
    finally:
        os.close(fd)


def preflight(root_path, action, params):
    root = os.open(root_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if action == 'COPY_FILE':
            inspect(root, params['source'])
            inspect(root, params['destination'], target=True)
        elif action == 'SEARCH_FILES':
            for path in params['paths']:
                inspect(root, path, kind='file')
        else:
            inspect(root, params['path'], target=action.startswith('CREATE_'))
    finally:
        os.close(root)


def read_file(root, path):
    fd, name = parent(root, path)
    try:
        file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(file_fd, 'rb') as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_FILE:
                raise ValueError('只支持不超过1MiB、无硬链接的普通文件。')
            data = file.read(MAX_FILE + 1)
            if len(data) > MAX_FILE:
                raise ValueError('文件超过1MiB。')
            return data
    finally:
        os.close(fd)


def entries(fd):
    for name in sorted(os.listdir(fd)):
        try:
            safe_path(name)
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except (ValueError, FileNotFoundError):
            continue
        if stat.S_ISDIR(info.st_mode):
            yield name, True
        elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            yield name, False


def publish_file(fd, name, data):
    temporary = '.aishell-tmp-' + uuid.uuid4().hex
    new = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)
    try:
        with os.fdopen(new, 'wb') as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        # 目标即便在预检之后被其他进程创建，也不会被覆盖。
        os.link(temporary, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
    finally:
        os.unlink(temporary, dir_fd=fd)


def decode_text(data):
    text = data.decode('utf-8')
    if '\x00' in text:
        raise ValueError('不支持二进制文本。')
    return text


def matching_lines(text, keyword):
    return (number for number, line in enumerate(text.splitlines(), start=1) if keyword in line)


def csv_bytes(rows):
    output = io.StringIO(newline='')
    writer = csv.writer(output, lineterminator='\n')
    writer.writerow(('path', 'match_count'))
    for row in rows:
        path = row['path']
        if path.lstrip().startswith(('=', '+', '-', '@')):
            path = './' + path  # 保留可用的相对路径，避免表格将其作为公式解释。
        writer.writerow((path, row['match_count']))
    return output.getvalue().encode('utf-8')


def perform(root, action, params):
    if action in ('LIST_FILES', 'FIND_FILES'):
        fd = open_dir(root, params['path'])
        found = []
        visited = [0]

        def walk(directory, prefix, depth):
            if depth > 32:
                raise ValueError('目录深度超过32层，请缩小查找范围。')
            for name, is_dir in entries(directory):
                visited[0] += 1
                if visited[0] > 5000:
                    raise ValueError('超过5000个目录条目，请缩小范围。')
                relative = str(PurePosixPath(prefix) / name)
                if action == 'LIST_FILES':
                    found.append({'path': relative, 'type': 'directory' if is_dir else 'file'})
                elif is_dir:
                    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                    try:
                        walk(child, relative, depth + 1)
                    finally:
                        os.close(child)
                elif fnmatch.fnmatchcase(name, params['pattern']):
                    found.append(relative)
                if len(found) > 1000:
                    raise ValueError('结果超过1000项，请缩小范围。')
        try:
            walk(fd, params['path'], 0)
        finally:
            os.close(fd)
        return {'entries': found, 'count': len(found)}
    if action == 'SEARCH_FILES':
        rows = []
        for path in params['paths']:
            try:
                text = decode_text(read_file(root, path))
            except (ValueError, OSError) as exc:
                raise ValueError(f'无法统计 {path}。{exc}') from None
            count = sum(1 for _ in matching_lines(text, params['keyword']))
            rows.append({'path': path, 'match_count': count})
        return {'rows': rows, 'count': len(rows)}
    if action in ('READ_TEXT', 'COUNT_LINES', 'SEARCH_TEXT'):
        data = read_file(root, params['path'])
        text = decode_text(data)
        # 与 wc -l 一致：统计换行符；没有结尾换行的末行不计入。
        if action == 'COUNT_LINES':
            return {'path': params['path'], 'lines': data.count(b'\n'), 'bytes': len(data),
                    'sha256': hashlib.sha256(data).hexdigest()}
        if action == 'SEARCH_TEXT':
            line_numbers = []
            count = 0
            for number in matching_lines(text, params['keyword']):
                count += 1
                if len(line_numbers) < MAX_SEARCH_LINES:
                    line_numbers.append(number)
            return {'path': params['path'], 'count': count, 'line_numbers': line_numbers}
        return {'path': params['path'], 'text': ''.join(text.splitlines(keepends=True)[:params['lines']])}
    target = params['destination'] if action == 'COPY_FILE' else params['path']
    fd, name = parent(root, target)
    try:
        if action == 'CREATE_DIRECTORY':
            os.mkdir(name, mode=0o700, dir_fd=fd)
            return {'path': target, 'created': 'directory'}
        if action == 'CREATE_FILE':
            new = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
            os.close(new)
            return {'path': target, 'created': 'empty_file'}
        if action == 'CREATE_CSV':
            data = csv_bytes(params['rows'])
            publish_file(fd, name, data)
            if read_file(root, target) != data:
                raise ValueError('汇总表读回校验失败。')
            return {'path': target, 'count': len(params['rows']), 'bytes': len(data), 'content_verified': True}
        data = params['text'].encode('utf-8') if action == 'CREATE_TEXT' else read_file(root, params['source'])
        publish_file(fd, name, data)
        if read_file(root, target) != data:
            raise ValueError('写入后的内容校验失败。')
        if action == 'CREATE_TEXT':
            return {'path': target, 'created': 'text_file', 'bytes': len(data), 'content_verified': True}
        return {'source': params['source'], 'destination': target, 'bytes': len(data),
                'sha256': hashlib.sha256(data).hexdigest(), 'content_verified': True}
    finally:
        os.close(fd)


def main():
    root = None
    try:
        _, root_path, action, raw = sys.argv
        params = validate(action, json.loads(raw))
        preflight(root_path, action, params)
        root = os.open(root_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        result = perform(root, action, params)
        print(json.dumps({'action': action, 'result': result, 'operation_verified': True}, ensure_ascii=False))
        return 0
    except (ValueError, OSError) as exc:
        print('操作失败：' + str(exc), file=sys.stderr)
        return 1
    finally:
        if root is not None:
            os.close(root)


if __name__ == '__main__':
    raise SystemExit(main())
