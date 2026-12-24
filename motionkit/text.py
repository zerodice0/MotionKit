"""Edit Motion text while keeping native style and paragraph ranges consistent."""

import copy
import re
from xml.etree.ElementTree import Element

from .params import GROUP, SCALAR, channel, integer, new_channel, number, scalar, write_scalar
from .xmlio import MotionError, insert, put, remove, xml_string


def text_value(node):
    return node.find('parameter[@id="2"]/parameter[@id="369"]/text')


def _length(text):
    return len(text.encode('utf-16-le')) // 2


def _read_runs(node, old):
    runs = node.findall('styleRun')
    if not runs:
        return [], 0
    styles = {style.get('id') for style in node.findall('style')}
    encoded = old.encode('utf-16-le')
    limit = len(encoded) // 2

    def boundary(offset):
        if offset >= limit:
            return limit
        return offset + (0xdc <= encoded[2 * offset + 1] <= 0xdf)

    ranges, end = [], 0
    for run in runs:
        try:
            begin, length = int(run.get('offset')), int(run.get('length'))
        except (TypeError, ValueError) as exc:
            raise MotionError('Invalid native style run') from exc
        if begin != end or length < 0 or run.get('style') not in styles:
            raise MotionError('Invalid native style run ranges')
        end = begin + length
        ranges.append((boundary(begin), boundary(end), run))
    # Some bundled templates contain a stale terminal run after a text change.
    begin, _, run = ranges[-1]
    ranges[-1] = (begin, limit, run)
    return ranges, limit


def _resize_runs(node, old, new):
    ranges, old_end = _read_runs(node, old)
    if not ranges:
        style = node.find('style')
        if style is not None:
            position = next((i for i, elem in enumerate(node) if elem.tag in ('aspectRatio', 'flags', 'timing', 'baseFlags', 'parameter')), len(node))
            insert(node, position, Element('styleRun', {'style': style.get('id'), 'offset': '0', 'length': str(_length(new))}))
        return
    prefix = 0
    while prefix < min(len(old), len(new)) and old[prefix] == new[prefix]:
        prefix += 1
    suffix = 0
    while suffix < min(len(old), len(new)) - prefix and old[-1 - suffix] == new[-1 - suffix]:
        suffix += 1
    begin = _length(old[:prefix])
    old_stop = old_end - (_length(old[-suffix:]) if suffix else 0)
    new_stop = _length(new[:len(new) - suffix])
    segments = []

    def add(run, length):
        if length <= 0:
            return
        if segments and segments[-1][0].attrib.keys() == run.attrib.keys() and (
                segments[-1][0].get('style') == run.get('style') and all(
                    segments[-1][0].get(k) == v for k, v in run.items() if k not in ('offset', 'length'))):
            segments[-1][1] += length
        else:
            segments.append([run, length])

    for left, right, run in ranges:
        add(run, min(right, begin) - left)
    inherited = next((run for left, right, run in ranges if left <= begin < right), ranges[-1][2])
    add(inherited, new_stop - begin)
    for left, right, run in ranges:
        add(run, right - max(left, old_stop))
    if not segments:
        segments = [[ranges[0][2], 0]]
    index = list(node).index(ranges[0][2])
    for _, _, run in reversed(ranges):
        remove(node, run)
    offset, seen = 0, set()
    for i, (original, size) in enumerate(segments, index):
        run = copy.copy(original) if original in seen else original
        if run is not original:
            run.attrib = dict(original.attrib)
        seen.add(original)
        run.set('offset', str(offset))
        run.set('length', str(size))
        insert(node, i, run)
        offset += size


def _resize_paragraphs(node, old, new, graph):
    old_count = len(re.split(r'\r\n|[\r\n]', old))
    new_count = len(re.split(r'\r\n|[\r\n]', new))
    if old_count == new_count:
        return
    props = node.find('parameter[@id="2"]/parameter[@id="354"]')
    styles = node.findall('paragraphStyle')
    channels = props.findall('parameter') if props is not None else []
    if not styles or not channels:
        return  # Some templates use implicit paragraph defaults.
    if [s.get('id') for s in styles] != [s.get('id') for s in channels]:
        raise MotionError('Paragraph styles do not match their channels')
    for style, param in zip(reversed(styles[new_count:]), reversed(channels[new_count:])):
        remove(node, style)
        remove(props, param)
    if new_count > len(styles):
        index = list(node).index(styles[-1]) + 1
        for i in range(new_count - len(styles)):
            ident = graph._new_id()
            style, param = copy.deepcopy(styles[-1]), copy.deepcopy(channels[-1])
            style.set('id', ident)
            param.set('id', ident)
            insert(node, index + i, style)
            insert(props, len(props), param)


def edit_text(node, value, graph):
    xml_string(value, 'text', empty=True)
    text = text_value(node)
    if text is None:
        raise MotionError('Node has no native text channel')
    old = text.text or ''
    if old != value:
        _resize_runs(node, old, value)
        _resize_paragraphs(node, old, value, graph)
        text.text = value


def _create_or_find(parent, ident, spec, order):
    elem = channel(parent, ident)
    return new_channel(parent, ident, spec, order.split()) if elem is None else elem


def _set(parent, ident, name, flags, default, value, order):
    elem = _create_or_find(parent, ident, (name, flags, default), order)
    write_scalar(elem, scalar(value))


def edit_style(node, op, graph):
    if text_value(node) is None:
        raise MotionError('Node has no native text channel')
    font = xml_string(op['font'], 'font') if 'font' in op else None
    size = number(op['size'], 'size', 0) if 'size' in op else None
    if size == 0:
        raise MotionError('size must be positive')
    color = op.get('color')
    if 'color' in op:
        if not isinstance(color, (list, tuple)) or len(color) not in (3, 4):
            raise MotionError('color must have three or four channels')
        color = [number(v, 'color', 0, 1) for v in color]
    if font is None and size is None and color is None:
        raise MotionError('Provide font, size, or color')
    runs = node.findall('styleRun')
    styles = {style.get('id'): style for style in node.findall('style')}
    if not styles:
        raise MotionError('Text has no native style to edit')
    if 'run' in op:
        if not runs:
            raise MotionError('Text has no explicit style runs')
        run = runs[integer(op['run'], 'run', 0, len(runs) - 1)]
        ident = run.get('style')
        style = styles.get(ident)
        if style is None:
            raise MotionError('Style run has no native style')
        if sum(r.get('style') == ident for r in runs) > 1:
            old = style
            style = copy.deepcopy(old)
            ident = graph._new_id()
            style.set('id', ident)
            run.set('style', ident)
            insert(node, list(node).index(old) + 1, style)
        selected = [style]
    else:
        selected = styles.values()
    for style in selected:
        order = '83 3 14'
        if font is not None:
            param = _create_or_find(style, '83', ('Font', '12884906000', None), order)
            put(param, 'font', font)
            if param.find('defaultFont') is None:
                put(param, 'defaultFont', 'Helvetica')
        if size is not None:
            _set(style, '3', 'Size', SCALAR, '48', size, order)
        if color is not None:
            face = _create_or_find(style, '14', ('Face', GROUP, None), order)
            order = '15 16 17 18 19 20 85'
            fill = channel(face, '15')
            if fill is not None:
                write_scalar(fill, '0')
            rgb = _create_or_find(face, '16', ('Color', GROUP, None), order)
            for i, (name, value) in enumerate(zip(('Red', 'Green', 'Blue'), color), 1):
                _set(rgb, str(i), name, SCALAR, '1', value, '1 2 3 11')
            if len(color) == 4:
                _set(face, '19', 'Opacity', '12901679120', '1', color[3], order)
