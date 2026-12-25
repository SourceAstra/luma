"""有界读取 Office Open XML；表格以保留空单元格的 TSV 输出。"""
from __future__ import annotations

import io
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from contextlib import contextmanager

from core.primitives import WorkspaceError

W = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
S = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
A = '{http://schemas.openxmlformats.org/drawingml/2006/main}'
R = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'


@contextmanager
def office_archive(source: bytes):
    try:
        with zipfile.ZipFile(io.BytesIO(source)) as archive:
            entries = archive.infolist()
            names = [entry.filename for entry in entries]
            if len(entries) > 10000 or sum(e.file_size for e in entries) > 64 * 1024 * 1024:
                raise WorkspaceError('Office 文档解压规模超过上限', 413)
            if len(names) != len(set(names)) or any(e.flag_bits & 1 for e in entries):
                raise WorkspaceError('Office 文档含重复或加密条目', 422)
            yield archive
    except WorkspaceError:
        raise
    except (KeyError, OSError, ValueError, zipfile.BadZipFile, RuntimeError, NotImplementedError) as exc:
        raise WorkspaceError('无法读取 Office 文档', 422) from exc


def read_xml(archive, name):
    info = archive.getinfo(name)
    if info.file_size > 16 * 1024 * 1024:
        raise WorkspaceError('Office XML 超过读取上限', 413)
    raw = archive.read(info)
    # XML 声明可能采用 UTF-16；解码前剔除 NUL 以阻止 DTD 和实体声明。
    declaration = raw.replace(b'\x00', b'').upper()
    if b'<!DOCTYPE' in declaration or b'<!ENTITY' in declaration:
        raise WorkspaceError('Office 文档含不支持的 XML 声明', 422)
    try:
        return ET.fromstring(raw)
    except ET.ParseError as exc:
        raise WorkspaceError('Office XML 结构无效', 422) from exc


class TextOutput:
    def __init__(self, limit):
        self.parts = []
        self.size = 0
        self.limit = limit

    def append(self, text):
        self.size += len(text.encode('utf-8')) + bool(self.parts)
        if self.size > self.limit:
            raise WorkspaceError('提取正文超过上限', 413)
        self.parts.append(text)

    def text(self):
        return '\n'.join(self.parts)


def paragraph_text(element, namespace):
    parts = []
    for node in element.iter():
        if node.tag == namespace + 't':
            parts.append(node.text or '')
        elif node.tag == namespace + 'tab':
            parts.append('\t')
        elif node.tag in (namespace + 'br', namespace + 'cr'):
            parts.append('\n')
    return ''.join(parts)


def cell_text(cell, namespace):
    return ' / '.join(paragraph_text(p, namespace) for p in cell.iter(namespace + 'p'))


def append_table(output, table, namespace):
    for row in table.findall(namespace + 'tr'):
        cells = []
        for cell in row.findall(namespace + 'tc'):
            cells.append(cell_text(cell, namespace))
            span = cell.find(namespace + 'tcPr/' + namespace + 'gridSpan')
            if span is not None:
                try:
                    width = int(span.get(namespace + 'val', '1'))
                except ValueError as exc:
                    raise WorkspaceError('Word 表格列跨度无效', 422) from exc
                if not 1 <= width <= 16384 or len(cells) + width - 1 > 16384:
                    raise WorkspaceError('Word 表格列跨度无效', 422)
                cells.extend([''] * (width - 1))
        output.append('\t'.join(cells))


def extract_docx(source: bytes, max_text_bytes: int):
    output = TextOutput(max_text_bytes)
    with office_archive(source) as archive:
        root = read_xml(archive, 'word/document.xml')
        body = root.find(W + 'body')
        if body is None:
            raise WorkspaceError('Word 文档缺少正文', 422)
        for node in body:
            if node.tag == W + 'p':
                output.append(paragraph_text(node, W))
            elif node.tag == W + 'tbl':
                append_table(output, node, W)
    return output.text()


def extract_pptx(source: bytes, max_text_bytes: int):
    output = TextOutput(max_text_bytes)
    with office_archive(source) as archive:
        presentation = read_xml(archive, 'ppt/presentation.xml')
        relationships = read_xml(archive, 'ppt/_rels/presentation.xml.rels')
        targets = relationship_targets(relationships, 'ppt')
        ns = '{http://schemas.openxmlformats.org/presentationml/2006/main}'
        for number, slide in enumerate(presentation.iter(ns + 'sldId'), 1):
            root = read_xml(archive, targets[slide.get(R + 'id')])
            output.append(f'[幻灯片 {number}]')
            pending = [root]
            while pending:
                node = pending.pop()
                if node.tag == A + 'tbl':
                    append_table(output, node, A)
                elif node.tag == A + 'p':
                    output.append(paragraph_text(node, A))
                else:
                    pending.extend(reversed(list(node)))
    return output.text()


def relationship_targets(root, base):
    targets = {}
    for item in root:
        if item.get('TargetMode') == 'External':
            continue
        target = item.get('Target', '')
        path = posixpath.normpath(posixpath.join(base, target)) if not target.startswith('/') else target.lstrip('/')
        if path.startswith('../') or '\\' in path:
            raise WorkspaceError('Office 文档关系路径无效', 422)
        targets[item.get('Id')] = path
    return targets


def extract_xlsx(source: bytes, max_text_bytes: int):
    output = TextOutput(max_text_bytes)
    with office_archive(source) as archive:
        workbook = read_xml(archive, 'xl/workbook.xml')
        targets = relationship_targets(read_xml(archive, 'xl/_rels/workbook.xml.rels'), 'xl')
        strings = []
        if 'xl/sharedStrings.xml' in archive.namelist():
            strings = [''.join(n.text or '' for n in item.iter(S + 't')) for item in read_xml(archive, 'xl/sharedStrings.xml').findall(S + 'si')]
        for sheet in workbook.iter(S + 'sheet'):
            output.append('[工作表 ' + sheet.get('name', '') + ']')
            root = read_xml(archive, targets[sheet.get(R + 'id')])
            previous_row = 0
            for row in root.iter(S + 'row'):
                try:
                    row_number = int(row.get('r', previous_row + 1))
                except ValueError as exc:
                    raise WorkspaceError('Excel 行坐标无效', 422) from exc
                if row_number <= previous_row or row_number > 1048576:
                    raise WorkspaceError('Excel 行坐标无效', 422)
                for _ in range(row_number - previous_row - 1):
                    output.append('')
                previous_row = row_number
                values = []
                for cell in row.findall(S + 'c'):
                    reference = cell.get('r', '')
                    match = re.fullmatch(r'([A-Z]+)[1-9][0-9]*', reference)
                    column = len(values) + 1
                    if match:
                        if len(match.group(1)) > 3:
                            raise WorkspaceError('Excel 单元格坐标无效', 422)
                        column = 0
                        for letter in match.group(1):
                            column = column * 26 + ord(letter) - 64
                    if column > 16384 or column <= len(values):
                        raise WorkspaceError('Excel 单元格坐标无效', 422)
                    value = cell.findtext(S + 'v', '')
                    kind = cell.get('t')
                    if kind == 's':
                        try:
                            index = int(value)
                            if index < 0:
                                raise ValueError()
                            value = strings[index]
                        except (ValueError, IndexError) as exc:
                            raise WorkspaceError('Excel 共享字符串引用无效', 422) from exc
                    elif kind == 'inlineStr':
                        value = ''.join(n.text or '' for n in cell.iter(S + 't'))
                    elif kind == 'b':
                        value = 'TRUE' if value == '1' else 'FALSE'
                    formula = cell.findtext(S + 'f')
                    if formula is not None and not value:
                        value = '=' + formula
                    values.extend([''] * (column - len(values) - 1))
                    values.append(value.replace('\t', ' ').replace('\r', ' ').replace('\n', ' / '))
                output.append('\t'.join(values))
    return output.text()
