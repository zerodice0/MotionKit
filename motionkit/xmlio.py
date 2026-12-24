"""Keep original XML bytes around the portions edits actually change."""

import re
from contextvars import ContextVar
from weakref import WeakKeyDictionary, WeakSet
from xml.etree import ElementTree as ET
from xml.parsers import expat


class MotionError(ValueError):
    """An invalid or unsupported Motion document edit."""


_TAG = re.compile(rb'''<(?:[^<>"']+|"[^"]*"|'[^']*')*>''')
_ATTR = re.compile(rb'''(\s+)([^\s=]+)(\s*=\s*)("[^"]*"|'[^']*')''')
_BAD_XML = re.compile(r'[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]')
_ACTIVE = ContextVar('motion_xml_journal', default=None)


def xml_string(value, name, *, empty=False):
    if not isinstance(value, str) or (not empty and not value.strip()) or _BAD_XML.search(value):
        raise MotionError(f"{name} must be {'valid XML text' if empty else 'nonempty XML text'}")
    return value


def _escape(value, attr=False, quote='"'):
    value = value.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;').replace('\r', '&#13;')
    if attr:
        value = value.replace(quote, '&quot;' if quote == '"' else '&apos;')
        value = value.replace('\n', '&#10;').replace('\t', '&#9;')
    return value.encode('utf-8')


def _state(elem):
    return dict(elem.attrib), elem.text, elem.tail, tuple(elem)


class Journal:
    def __init__(self, graph):
        self.graph = graph
        self.states = {}
        self.links = {}
        self.branches = {}
        self.structural = set()

    def __enter__(self):
        self.token = _ACTIVE.set(self)
        return self

    def __exit__(self, *exc):
        _ACTIVE.reset(self.token)
        del self.token

    def path(self, elem):
        parents = self.graph.parents
        while (parent := parents.get(elem)) is not None:
            children = self.branches.setdefault(parent, set())
            if elem in children:
                break
            children.add(elem)
            elem = parent

    def touch(self, elem):
        if elem not in self.states:
            self.states[elem] = _state(elem)
            self.path(elem)

    def link(self, parent, elem):
        self.structural.add(parent)
        if parent in self.graph.parents:
            self.links.setdefault(elem, self.graph.parents.get(elem))
            return True
        return False

    def swap(self):
        graph = self.graph
        parents = graph.parents
        links = {elem: parents.get(elem) for elem in self.links}
        for elem in links:
            if elem in parents:
                graph._unregister(elem)
        for elem, saved in self.states.items():
            attrs, text, tail, children = saved
            self.states[elem] = _state(elem)
            if elem in parents:
                graph._rename_index(elem, attrs.get('name', ''))
            elem.attrib, elem.text, elem.tail = attrs.copy(), text, tail
            elem[:] = children
        for elem, parent in self.links.items():
            if parent in parents and elem not in parents and elem in parent:
                graph._register(elem, parent)
        self.links = links
        graph._finish()


def touch(elem):
    if (journal := _ACTIVE.get()) is not None:
        journal.touch(elem)


class _RootStarted(Exception):
    pass


def _check_prolog(data):
    parser = expat.ParserCreate()

    def declaration(version, encoding, standalone):
        if encoding and encoding.lower() not in ('utf-8', 'utf8', 'us-ascii'):
            raise MotionError(f'Unsupported XML encoding: {encoding}')

    def doctype(name, sysid, pubid, internal):
        if name != 'ozxmlscene' or sysid or pubid or internal:
            raise MotionError('Unsupported Motion doctype')

    def start(tag, attrs):
        opening = _TAG.match(data, parser.CurrentByteIndex)
        if opening is None or b'\0' in opening[0]:
            raise MotionError('Expected UTF-8 XML markup')
        if tag != 'ozml':
            raise MotionError('Expected an ozml root')
        raise _RootStarted

    parser.XmlDeclHandler = declaration
    parser.StartDoctypeDeclHandler = doctype
    parser.StartElementHandler = start
    try:
        for offset in range(0, len(data), 4096):
            parser.Parse(data[offset:offset + 4096], False)
        parser.Parse(b'', True)
    except _RootStarted:
        pass


class Source:
    def __init__(self, data):
        self.data = data
        self.view = memoryview(data)
        try:
            _check_prolog(data)
            parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True, insert_pis=True))
            self.root = ET.fromstring(data, parser=parser)
        except (expat.ExpatError, ET.ParseError) as exc:
            raise MotionError(f'Invalid Motion XML: {exc}') from exc
        if self.root.tag != 'ozml':
            raise MotionError('Expected an ozml root')
        self._positions = None
        self._original = {}
        self._branches = WeakKeyDictionary()
        self._structural = WeakSet()
        self._cache = WeakKeyDictionary()
        self._baked = WeakSet()

    def changed(self, journal, *, remember=False):
        parents = journal.graph.parents
        for elem, state in journal.states.items():
            if remember and (self._positions is None or elem in self._positions):
                self._original.setdefault(elem, state)
            self._cache.pop(elem, None)
        for parent, children in journal.branches.items():
            self._cache.pop(parent, None)
            dirty = self._branches.setdefault(parent, set())
            attached = parent in parents
            for child in children:
                present = parents.get(child) is parent if attached else child in parent
                if present:
                    dirty.add(child)
                else:
                    dirty.discard(child)
            if not dirty:
                del self._branches[parent]
        for elem in journal.structural:
            saved = self._original.get(elem)
            if saved is not None and saved[3] == tuple(elem):
                self._structural.discard(elem)
            else:
                self._structural.add(elem)

    def prepare(self):
        if self._positions is None:
            self._index()

    def _index(self):
        # Read offsets against the original child lists, even if a first edit moved or removed them.
        elements, pending = [], [self.root]
        while pending:
            elem = pending.pop()
            elements.append(elem)
            saved = self._original.get(elem)
            pending.extend(reversed(saved[3] if saved is not None else elem))
        positions = {elem: index for index, elem in enumerate(elements)}
        self._original = {elem: state for elem, state in self._original.items() if elem in positions}
        parser = expat.ParserCreate()
        starts, closes, stops, tails, previous = [], [], [], [], []
        stack, last_child = [], []

        def record(offset):
            index = len(starts)
            starts.append(offset)
            closes.append(0)
            stops.append(index + 1)
            tails.append(0)
            previous.append(last_child[-1] if stack else -1)
            if stack:
                if last_child[-1] >= 0:
                    tails[last_child[-1]] = offset
                last_child[-1] = index
            return index

        def start(tag, attrs):
            stack.append(record(parser.CurrentByteIndex))
            last_child.append(-1)

        def end(tag):
            offset = parser.CurrentByteIndex
            index = stack.pop()
            closes[index] = offset
            stops[index] = len(starts)
            child = last_child.pop()
            if child >= 0:
                tails[child] = offset

        def misc(stop):
            if stack:
                offset = parser.CurrentByteIndex
                closes[record(offset)] = self.data.index(stop, offset) + len(stop)

        parser.StartElementHandler = start
        parser.EndElementHandler = end
        parser.CommentHandler = lambda value: misc(b'-->')
        parser.ProcessingInstructionHandler = lambda target, value: misc(b'?>')
        parser.Parse(self.data, True)
        self._positions, self._elements = positions, elements
        self._starts, self._closes, self._stops, self._tails, self._previous = starts, closes, stops, tails, previous

    def _end(self, elem, index):
        data, close = self.data, self._closes[index]
        if elem.tag is ET.Comment or elem.tag is ET.ProcessingInstruction or not data.startswith(b'</', close):
            return close
        if data.startswith(b'/>', close - 2) and _TAG.match(data, self._starts[index]).end() == close:
            return close
        return data.index(b'>', close) + 1

    def _opening(self, elem, start, end, saved):
        src = self.data[start:end]
        if saved is None or saved[0] == elem.attrib:
            return src
        old, rest = saved[0], dict(elem.attrib)
        pos = re.match(rb'<[^\s/>]+', src).end()
        out = [src[:pos]]
        for match in _ATTR.finditer(src, pos):
            key = match[2].decode('utf-8')
            if key in rest:
                value = rest.pop(key)
                out.append(src[pos:match.start()])
                if value == old[key]:
                    out.append(match[0])
                else:
                    quote = match[4][:1]
                    out.extend((match[1], match[2], match[3], quote, _escape(value, True, quote.decode()), quote))
            elif key == 'xmlns' or ':' in key:
                out.append(src[pos:match.end()])
            pos = match.end()
        out.extend(b' ' + k.encode() + b'="' + _escape(v, True) + b'"'
                   for k, v in rest.items() if not k.startswith('{'))
        out.append(src[pos:])
        return b''.join(out)

    def _tail(self, elem, index):
        if index is not None:
            saved = self._original.get(elem)
            if saved is None or saved[2] == elem.tail:
                return self.view[self._end(elem, index):self._tails[index]]
        return _escape(elem.tail) if elem.tail else b''

    def _emit(self, elem, indent, index, emit, recurse):
        if elem.tag is ET.Comment or elem.tag is ET.ProcessingInstruction:
            emit(self.view[self._starts[index]:self._closes[index]] if index is not None else
                 ET.tostring(elem, encoding='utf-8'))
            return
        saved = self._original.get(elem)
        if index is None:
            attrs = b''.join(b' ' + k.encode() + b'="' + _escape(v, True) + b'"' for k, v in elem.items())
            opening = b'<' + elem.tag.encode() + attrs + (b'>' if len(elem) or elem.text else b'/>')
        else:
            start = self._starts[index]
            open_end = _TAG.match(self.data, start).end()
            close = self._closes[index]
            text_end = self._starts[index + 1] if self._stops[index] > index + 1 else close
            opening = self._opening(elem, start, open_end, saved)
        self_closing = opening.endswith(b'/>')
        if self_closing and not len(elem) and not elem.text:
            emit(opening)
            return
        emit(opening[:-2] + b'>' if self_closing else opening)
        pretty = len(elem) and elem.text is None and (index is None or self_closing) and indent is not None
        if pretty:
            emit(indent + b'\t')
        elif index is not None and (saved is None or saved[1] == elem.text):
            emit(self.view[open_end:text_end])
        elif elem.text:
            emit(_escape(elem.text))

        if index is not None and elem not in self._structural and not pretty:
            cursor = text_end
            dirty = sorted((self._positions[child], child) for child in self._branches.get(elem, ()))
            for child_index, child in dirty:
                emit(self.view[cursor:self._starts[child_index]])
                previous = self._previous[child_index]
                padding = elem.text if previous < 0 else self._elements[previous].tail
                recurse(child, _indent(padding))
                emit(self._tail(child, child_index))
                cursor = self._tails[child_index]
            emit(self.view[cursor:close])
        else:
            padding = elem.text
            for i, child in enumerate(elem):
                child_indent = indent + b'\t' if pretty else _indent(padding)
                recurse(child, child_indent)
                if pretty and child.tail is None:
                    emit(indent if i == len(elem) - 1 else child_indent)
                else:
                    emit(self._tail(child, self._positions.get(child)))
                padding = child.tail
        if index is not None and not self_closing:
            emit(self.view[close:self._end(elem, index)])
        else:
            emit(b'</' + elem.tag.encode() + b'>')

    def _raw(self, elem, index):
        saved = self._original.get(elem)
        if elem not in self._branches and elem not in self._structural and (
                saved is None or saved[0] == elem.attrib and saved[1] == elem.text):
            return self.view[self._starts[index]:self._end(elem, index)]
        return None

    def _bake(self, elem, indent):
        # Every span in a newly serialized subtree shares the same bytes, including nested spans.
        out, spans = [], []
        length = 0

        def collect(piece):
            nonlocal length
            if piece:
                out.append(piece)
                length += len(piece)

        def visit(child, child_indent):
            start = length
            index = self._positions.get(child)
            raw = self._raw(child, index) if index is not None else None
            if raw is not None:
                collect(raw)
            else:
                self._emit(child, child_indent, index, collect, visit)
            spans.append((child, child_indent, start, length))

        visit(elem, indent)
        block = memoryview(b''.join(out))
        for child, child_indent, start, end in spans:
            self._cache[child] = child_indent, block[start:end]
            if child not in self._positions:
                self._baked.add(child)
        return block

    def _render(self, elem, indent):
        if (cached := self._cache.get(elem)) is not None and cached[0] == indent:
            return cached[1]
        index = self._positions.get(elem)
        if index is not None:
            if (raw := self._raw(elem, index)) is not None:
                return raw
        elif elem not in self._baked:
            return self._bake(elem, indent)
        out = []
        self._emit(elem, indent, index, out.append, lambda child, padding: out.append(self._render(child, padding)))
        parts = tuple(piece for piece in out if piece)
        self._cache[elem] = indent, parts
        return parts

    def render(self):
        self.prepare()
        out = [self.view[:self._starts[0]]]

        def append(part):
            if isinstance(part, tuple):
                for piece in part:
                    append(piece)
            else:
                out.append(part)

        append(self._render(self.root, b'\n'))
        out.append(self.view[self._end(self.root, 0):])
        return b''.join(out)


def _indent(text):
    if text and text.isspace() and '\n' in text:
        return ('\n' + text.rsplit('\n', 1)[1]).encode()
    return None


def insert(parent, index, elem, *, moving=False):
    journal = _ACTIVE.get()
    if journal is not None:
        journal.touch(parent)
        journal.touch(elem)
        attached = journal.link(parent, elem)
    if index == len(parent) and index and (padding := _indent(parent.text)) is not None:
        previous = parent[-1]
        touch(previous)
        elem.tail = previous.tail
        previous.tail = padding.decode()
    elif index < len(parent) and (padding := _indent(parent.text)) is not None:
        elem.tail = padding.decode()
    else:
        elem.tail = None
    parent.insert(index, elem)
    if journal is not None and attached:
        if moving:
            journal.graph.parents[elem] = parent
        else:
            journal.graph._register(elem, parent)
        journal.path(elem)
    return elem


def remove(parent, elem, *, moving=False):
    journal = _ACTIVE.get()
    if journal is not None:
        journal.touch(parent)
        journal.touch(elem)
        attached = journal.link(parent, elem)
    if len(parent) and parent[-1] is elem and elem.tail and elem.tail.isspace():
        if len(parent) > 1:
            touch(parent[-2])
            parent[-2].tail = elem.tail
        elif parent.text and parent.text.isspace():
            parent.text = elem.tail
    parent.remove(elem)
    if journal is not None and attached and not moving:
        journal.graph._unregister(elem)


def put(parent, tag, text):
    elem = parent.find(tag)
    if elem is None:
        elem = insert(parent, len(parent), ET.Element(tag))
    touch(elem)
    elem.text = str(text)
    return elem
