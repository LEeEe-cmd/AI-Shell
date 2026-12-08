"""终端的中文展示层，只整理显示，不改变模型输入和执行结果。"""
import json
import unicodedata


ACTION_NAMES = {
    'LIST_FILES': '列出目录', 'FIND_FILES': '查找文件', 'READ_TEXT': '预览文本',
    'COUNT_LINES': '统计行数', 'SEARCH_TEXT': '搜索文件内的文字', 'CREATE_DIRECTORY': '创建目录',
    'CREATE_FILE': '创建空文件', 'CREATE_TEXT': '新建文本文件', 'COPY_FILE': '复制文件',
    'SEARCH_FILES': '批量统计匹配行', 'CREATE_CSV': '保存 CSV 汇总表',
}
LABELS = {'path': '路径', 'source': '源文件', 'destination': '目标文件',
          'lines': '行数', 'bytes': '字节数', 'created': '创建类型',
          'content_verified': '内容一致', 'sha256': '内容校验值',
          'pattern': '文件名条件', 'keyword': '搜索文字'}


def visible(text):
    return ''.join(c if c in '\n\t' or not unicodedata.category(c).startswith('C')
                   else '\\u%04x' % ord(c) for c in str(text))


def show_parameters(parameters):
    for key, value in parameters.items():
        if key == 'text':
            print('----- 待写入内容开始 -----')
            print(visible(value))
            print('----- 待写入内容结束 -----')
        elif key == 'paths':
            print(f'  待统计文件（{len(value)} 个）：')
            for path in value:
                print('    ' + visible(path))
        elif key == 'rows':
            print(f'  待写入文件统计（{len(value)} 条）：')
            show_match_rows(value)
        else:
            print('  ' + LABELS.get(key, key) + '：' + visible(value))


def show_match_rows(rows):
    for row in rows:
        print(f"    {visible(row['path'])}  {visible(row['match_count'])} 行")


def show_worker_output(text):
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        print(visible(text) if text else '（无输出）')
        return
    # 未识别的结构保留完整信息，不静默遗漏新字段。
    if (not isinstance(data, dict) or set(data) != {'action', 'result', 'operation_verified'}
            or not isinstance(data['result'], dict)):
        print(visible(text))
        return
    result = data['result']
    if data['action'] == 'COUNT_LINES' and set(result) in ({'path', 'lines', 'bytes'},
                                                           {'path', 'lines', 'bytes', 'sha256'}):
        print('  ' + visible(result['path']) + ' 共 ' + visible(result['lines']) + ' 行（按换行符计）')
        result = {'bytes': result['bytes']}
    if data['action'] == 'SEARCH_TEXT' and set(result) == {'path', 'count', 'line_numbers'}:
        numbers = result['line_numbers']
        print('  ' + visible(result['path']) + ' 共匹配 ' + visible(result['count']) + ' 行')
        if numbers:
            print('  行号：' + '、'.join(visible(number) for number in numbers))
        if len(numbers) < result['count']:
            print('  已显示前 ' + str(len(numbers)) + ' 个匹配行号。')
        result = {}
    for key, value in result.items():
        if key == 'entries' and isinstance(value, list):
            if not value:
                print('  （没有匹配条目）')
            for entry in value:
                if isinstance(entry, dict) and set(entry) == {'path', 'type'}:
                    kind = {'directory': '目录', 'file': '文件'}.get(entry['type'], entry['type'])
                    print('  [' + visible(kind) + '] ' + visible(entry['path']))
                else:
                    print('  ' + visible(entry))
        elif key == 'count':
            print('  共 ' + visible(value) + ' 项')
        elif key == 'rows':
            show_match_rows(value)
        elif key == 'text':
            print('----- 文本内容开始 -----')
            print(visible(value))
            print('----- 文本内容结束 -----')
        else:
            if value is True:
                value = '是'
            elif value is False:
                value = '否'
            elif key == 'created':
                value = {'directory': '目录', 'empty_file': '空文件', 'text_file': '文本文件'}.get(value, value)
            print('  ' + LABELS.get(key, key) + '：' + visible(value))
    print('  本地操作校验：' + ('通过' if data['operation_verified'] is True else visible(data['operation_verified'])))


def show_feedback(content, *, verbose=False, confirmation='SEND'):
    print(f'\n即将分享给模型的反馈（输入 {confirmation} 才会发送）：')
    if verbose:
        print(visible(content))
        return
    data = json.loads(content)
    # 所有字段都展示，stdout 只是改成人能读懂的排版，未删减待发送内容。
    print('记录类型：' + visible(data['type']))
    print('步骤：' + visible(data['step']) + '；操作：' + visible(data['action']))
    show_parameters(data['parameters'])
    if 'cwd' in data:
        print('工作目录：' + visible(data['cwd']))
    print('执行状态：' + visible(data['status']) + '；退出码：' + visible(data['exit_code']))
    print('执行输出截断：' + str(data['execution_truncated']) + '；反馈截断：' + str(data['feedback_truncated']))
    print('将分享的正常输出：')
    stdout = data.get('stdout', '')
    if 'result' in data:
        stdout = json.dumps({key: data[key] for key in ('action', 'result', 'operation_verified')},
                            ensure_ascii=False)
    show_worker_output(stdout)
    print('将分享的错误输出：' + (visible(data['stderr']) if data.get('stderr') else '（空）'))
    if data.get('text_withheld'):
        print('正文仅在本地显示。')
    targets = data.get('pending_checks', [])
    print('尚待检查的新增目标：')
    if not targets:
        print('  无')
    for target in targets:
        print('  ' + visible(target['path']) + '（' + visible(target['type']) + '）')
    for key in sorted(set(data) - {'type', 'step', 'action', 'parameters', 'cwd', 'status', 'exit_code',
                                   'execution_truncated', 'feedback_truncated', 'stdout', 'stderr',
                                   'pending_checks', 'result', 'operation_verified', 'text_withheld'}):
        print(visible(key) + '：' + visible(json.dumps(data[key], ensure_ascii=False)))
