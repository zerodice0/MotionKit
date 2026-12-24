"""Keep original XML tokens around the portions edits actually change."""

import re
from dataclasses import dataclass
from xml.etree import ElementTree as ET
from xml.parsers import expat


class MotionError(ValueError):
    """An invalid or unsupported Motion document edit."""


_TAG = re.compile(rb'''<(?:[^<>"']+|"[^"]*"|'[^']*')*>''')
_ATTR = re.compile(rb'''(\s+)([^\s=]+)(\s*=\s*)("[^"]*"|'[^']*')''')
_BAD_XML = re.compile(r'[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]')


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


@dataclass(slots=True)
class Token:
    start: int
    open_end: int
    close: int = 0
    end: int = 0
    text_end: int = 0
    tail_end: int = 0
    attrs: dict | None = None
    text: str | None = None
    tail: str | None = None


class Source:
    def __init__(self, data):
        self.data = data
        self.tokens = {}
        parser = expat.ParserCreate()
        builder = ET.TreeBuilder(insert_comments=True, insert_pis=True)
        stack = []

        def start(tag, attrs):
            offset = parser.CurrentByteIndex
            opening = _TAG.match(data, offset)
            if opening is None:
                raise MotionError('Expected UTF-8 XML markup')
            elem = builder.start(tag, attrs)
            self.tokens[elem] = Token(offset, opening.end())
            stack.append(elem)

        def end(tag):
            elem = stack.pop()
            token = self.tokens[elem]
            if data[token.open_end - 2:token.open_end] == b'/>':
                token.close = token.end = token.open_end
            else:
                token.close = parser.CurrentByteIndex
                token.end = data.index(b'>', token.close) + 1
            builder.end(tag)

        def misc(value, stop, add):
            if stack:
                offset = parser.CurrentByteIndex
                end = data.index(stop, offset) + len(stop)
                self.tokens[add(*value)] = Token(offset, end, end, end)

        def declaration(version, encoding, standalone):
            if encoding and encoding.lower() not in ('utf-8', 'utf8', 'us-ascii'):
                raise MotionError(f'Unsupported XML encoding: {encoding}')

        def doctype(name, sysid, pubid, internal):
            if name != 'ozxmlscene' or sysid or pubid or internal:
                raise MotionError('Unsupported Motion doctype')

        parser.StartElementHandler = start
        parser.EndElementHandler = end
        parser.CharacterDataHandler = builder.data
        parser.CommentHandler = lambda value: misc((value,), b'-->', builder.comment)
        parser.ProcessingInstructionHandler = lambda target, value: misc((target, value), b'?>', builder.pi)
        parser.XmlDeclHandler = declaration
        parser.StartDoctypeDeclHandler = doctype
        try:
            parser.Parse(data, True)
            self.root = builder.close()
        except (expat.ExpatError, ET.ParseError) as exc:
            raise MotionError(f'Invalid Motion XML: {exc}') from exc
        if self.root.tag != 'ozml':
            raise MotionError('Expected an ozml root')
        self._record(self.root, self.tokens[self.root].end)

    def _record(self, elem, tail_end):
        tok = self.tokens[elem]
        tok.attrs = dict(elem.attrib) if elem.attrib else None
        tok.text, tok.tail, tok.tail_end = elem.text, elem.tail, tail_end
        boundary = tok.close
        for child in reversed(elem):
            self._record(child, boundary)
            boundary = self.tokens[child].start
        tok.text_end = boundary

    def _opening(self, elem, token):
        data = self.data
        old = token.attrs or {}
        src = data[token.start:token.open_end]
        if old == elem.attrib:
            return src
        out, rest = [], dict(elem.attrib)
        pos = re.match(rb'<[^\s/>]+', src).end()
        out.append(src[:pos])
        for match in _ATTR.finditer(src, pos):
            key = match[2].decode('utf-8')
            if key in rest:
                value = rest.pop(key)
                out.append(src[pos:match.start()])
                if value == old[key]:
                    out.append(match[0])
                else:
                    quote = match[4][:1]
                    out.extend((match[1], match[2], match[3], quote,
                                _escape(value, True, quote.decode()), quote))
            pos = match.end()
        out.extend(b' ' + k.encode() + b'="' + _escape(v, True) + b'"' for k, v in rest.items())
        out.append(src[pos:])
        return b''.join(out)

    def render(self, root, tokens):
        data = self.data
        original = self.tokens[self.root]
        out = [data[:original.start]]

        def render(elem, indent):
            tok = tokens.get(elem)
            if elem.tag is ET.Comment or elem.tag is ET.ProcessingInstruction:
                if tok:
                    out.append(data[tok.start:tok.end])
                else:
                    out.append(ET.tostring(elem, encoding='utf-8'))
                return
            if tok:
                opening = self._opening(elem, tok)
            else:
                attrs = b''.join(b' ' + k.encode() + b'="' + _escape(v, True) + b'"'
                                 for k, v in elem.items())
                opening = b'<' + elem.tag.encode() + attrs + (b'>' if len(elem) or elem.text else b'/>')
            if opening.endswith(b'/>'):
                if not len(elem) and not elem.text:
                    out.append(opening)
                    return
                opening = opening[:-2] + b'>'
            out.append(opening)
            pretty = len(elem) and elem.text is None and (tok is None or tok.open_end == tok.end) and indent is not None
            if pretty:
                out.append(indent + b'\t')
            elif tok and tok.text == elem.text:
                out.append(data[tok.open_end:tok.text_end])
            elif elem.text:
                out.append(_escape(elem.text))
            for i, child in enumerate(elem):
                padding = elem.text if i == 0 else elem[i - 1].tail
                child_indent = _indent(padding) if padding is not None else None
                if pretty:
                    child_indent = indent + b'\t'
                render(child, child_indent)
                saved = tokens.get(child)
                if pretty and child.tail is None:
                    out.append(indent if i == len(elem) - 1 else child_indent)
                elif saved and child.tail == saved.tail:
                    out.append(data[saved.end:saved.tail_end])
                elif child.tail:
                    out.append(_escape(child.tail))
            if tok and tok.close != tok.end:
                out.append(data[tok.close:tok.end])
            else:
                out.append(b'</' + elem.tag.encode() + b'>')

        render(root, b'\n')
        out.append(data[original.end:])
        return b''.join(out)


def _indent(text):
    if text and text.isspace() and '\n' in text:
        return ('\n' + text.rsplit('\n', 1)[1]).encode()
    return None


def insert(parent, index, elem):
    if index == len(parent) and index and (padding := _indent(parent.text)) is not None:
        elem.tail = parent[-1].tail
        parent[-1].tail = padding.decode()
    elif index < len(parent) and (padding := _indent(parent.text)) is not None:
        elem.tail = padding.decode()
    else:
        elem.tail = None
    parent.insert(index, elem)
    return elem


def remove(parent, elem):
    if len(parent) and parent[-1] is elem and elem.tail and elem.tail.isspace():
        if len(parent) > 1:
            parent[-2].tail = elem.tail
        elif parent.text and parent.text.isspace():
            parent.text = elem.tail
    parent.remove(elem)


def put(parent, tag, text):
    elem = parent.find(tag)
    if elem is None:
        elem = insert(parent, len(parent), ET.Element(tag))
    elem.text = str(text)
    return elem
